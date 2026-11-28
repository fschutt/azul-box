"""Tests of box_board.py: the git board against a local bare repository (two clones = the agents' Mac and the box), the dir board.
Needs git only. Run: python3 -I box_board_test.py"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import box_board as bb  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout


class GitBoard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.remote = os.path.join(t, "remote.git")
        git(t, "init", "-q", "--bare", "-b", "main", self.remote)
        seed = os.path.join(t, "seed")
        git(t, "clone", "-q", self.remote, seed)
        with open(os.path.join(seed, "README.md"), "w") as f:
            f.write("seed\n")
        git(seed, "add", "README.md")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.a_path, self.b_path = os.path.join(t, "agents"), os.path.join(t, "box")
        git(t, "clone", "-q", self.remote, self.a_path)
        git(t, "clone", "-q", self.remote, self.b_path)
        self.a, self.b = bb.Board("git:" + self.a_path), bb.Board("git:" + self.b_path)

    def tearDown(self):
        self.tmp.cleanup()

    def remote_log(self):
        return git(self.remote, "log", "--format=%s", "main").splitlines()

    def test_put_then_read_in_the_other_clone(self):
        self.a.put("job-1-aaaa.json", '{"x": 1}', message="job 1-aaaa: queued")
        self.assertEqual(self.b.read_all()["job-1-aaaa.json"], '{"x": 1}')
        self.assertEqual(self.remote_log()[0], "job 1-aaaa: queued")
        self.assertNotIn("README.md", self.b.read_all())  # only the board's own files

    def test_commits_carry_the_owner_login_only(self):
        git(self.a_path, "config", "url." + self.remote + ".insteadOf", "https://github.com/someone/azul-box.git")  # no network
        git(self.a_path, "remote", "set-url", "origin", "https://github.com/someone/azul-box.git")
        a = bb.Board("git:" + self.a_path)
        self.assertEqual(a.owner(), "someone")
        a.put("heartbeat.json", "{}", message="hb")
        who = git(self.remote, "log", "-1", "--format=%an <%ae> / %cn <%ce>", "main").strip()
        self.assertEqual(who, "someone <someone@users.noreply.github.com> / someone <someone@users.noreply.github.com>")

    def test_owner_parsing(self):
        for url, owner in [("https://github.com/Foo/azul-box.git", "Foo"), ("git@github.com:foo/azul-box.git", "foo"),
                           ("https://github.com/foo/azul-box", "foo"), ("ssh://git@github.com/foo/azul-box.git", "foo"),
                           ("/tmp/some/remote.git", "local"), ("https://example.org/foo/bar.git", "local")]:
            git(self.a_path, "remote", "set-url", "origin", url)
            self.assertEqual(bb.Board("git:" + self.a_path).owner(), owner, url)

    def test_a_claim_is_exclusive(self):
        self.a.put("claim-1-aaaa.json", '{"box": "a"}', message="claim a", exclusive=True)
        with self.assertRaises(bb.Conflict):
            self.b.put("claim-1-aaaa.json", '{"box": "b"}', message="claim b", exclusive=True)
        self.assertEqual(json.loads(self.b.read("claim-1-aaaa.json"))["box"], "a")

    def test_a_claim_that_loses_the_push_race_is_undone(self):
        # B does not know yet (its pull is blind once): its push is rejected, the rebase conflicts, the claim is Conflict
        self.a.put("claim-2-bbbb.json", '{"box": "a"}', message="claim a", exclusive=True)
        real, calls = self.b._pull, []

        def blind_once():
            if not calls:
                calls.append(1)
                return
            real()

        self.b._pull = blind_once
        with self.assertRaises(bb.Conflict):
            self.b.put("claim-2-bbbb.json", '{"box": "b"}', message="claim b", exclusive=True)
        self.assertEqual(git(self.b_path, "status", "--porcelain").strip(), "")
        self.assertEqual(json.loads(self.b.read("claim-2-bbbb.json"))["box"], "a")
        self.assertEqual(self.remote_log().count("claim b"), 0)

    def test_a_push_rejected_by_a_newer_remote_is_rebased(self):
        self.b.read_all()
        self.a.put("job-3-cccc.json", "{}", message="job c")
        real, calls = self.b._pull, []
        self.b._pull = lambda: calls.append(1)  # the first pull of put() is blind: the push is rejected, then rebased
        self.b.put("heartbeat.json", "{}", message="hb")
        self.b._pull = real
        names = set(self.a.read_all())
        self.assertEqual(names, {"job-3-cccc.json", "heartbeat.json"})
        self.assertEqual(self.remote_log()[:2], ["hb", "job c"])

    def test_binary_files_survive_and_are_skipped_by_read_all(self):
        data = bytes(range(256)) * 4000 + b"\x00\xff\r\n\x00"
        src = os.path.join(self.tmp.name, "blob.bin")
        with open(src, "wb") as f:
            f.write(data)
        self.a.put_file("artifacts/1-aaaa/out/blob.bin", src)
        self.b.read_all()
        with open(os.path.join(self.b_path, "artifacts/1-aaaa/out/blob.bin"), "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(self.b.artifact_ids(), ["1-aaaa"])
        self.assertNotIn("artifacts", " ".join(self.b.read_all()))

    def test_one_commit_for_result_log_and_artifacts(self):
        src = os.path.join(self.tmp.name, "x.txt")
        with open(src, "w") as f:
            f.write("hello")
        before = len(self.remote_log())
        self.a.commit(puts={"result-9-aaaa.json": "{}", "log-9-aaaa.txt": "log"}, files=[("artifacts/9-aaaa/x.txt", src)], message="job 9-aaaa: result exit 0")
        self.assertEqual(len(self.remote_log()), before + 1)

    def test_delete_files_and_folders(self):
        src = os.path.join(self.tmp.name, "x.txt")
        with open(src, "w") as f:
            f.write("hello")
        self.a.commit(puts={"job-5-aaaa.json": "{}", "log-5-aaaa.txt": "l"}, files=[("artifacts/5-aaaa/d/x.txt", src)], message="m")
        self.a.delete(["job-5-aaaa.json", "log-5-aaaa.txt", "artifacts/5-aaaa"], message="prune")
        self.b.read_all()
        self.assertEqual(self.b.artifact_ids(), [])
        self.assertEqual({n for n in os.listdir(self.b_path) if n != ".git"}, {"README.md"})
        self.assertEqual(self.remote_log()[0], "prune")

    def test_unchanged_content_is_no_commit(self):
        self.a.put("heartbeat.json", "{}", message="hb")
        n = len(self.remote_log())
        self.assertFalse(self.a.put("heartbeat.json", "{}", message="hb again"))
        self.assertEqual(len(self.remote_log()), n)

    def test_threads_of_one_clone_and_two_clones_at_once(self):
        errors = []

        def work(board, k):
            try:
                for i in range(4):
                    board.put(f"job-{k}{i}-aaaa.json", "{}", message=f"job {k}{i}")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        ts = [threading.Thread(target=work, args=(self.a if k < 3 else self.b, k)) for k in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.a.read_all()), 24)
        self.assertEqual(len(self.b.read_all()), 24)
        self.assertEqual(git(self.a_path, "status", "--porcelain").strip(), "")

    def test_only_what_is_committed_on_main_is_trusted(self):
        self.a.put("job-7-aaaa.json", '{"cmd": "x"}', message="job")
        self.assertEqual(self.b.committed_content("job-7-aaaa.json"), '{"cmd": "x"}')
        with open(os.path.join(self.b_path, "job-8-aaaa.json"), "w") as f:  # a file somebody dropped into the box's clone
            f.write('{"cmd": "evil"}')
        self.assertIn("job-8-aaaa.json", self.b.read_all())
        self.assertIsNone(self.b.committed_content("job-8-aaaa.json"))
        with open(os.path.join(self.b_path, "job-7-aaaa.json"), "w") as f:  # an edited copy of a real job
            f.write('{"cmd": "edited"}')
        self.assertEqual(self.b.committed_content("job-7-aaaa.json"), '{"cmd": "x"}')

    def test_not_on_main_is_an_error(self):
        git(self.a_path, "checkout", "-q", "-b", "side")
        with self.assertRaises(bb.BoardError):
            bb.Board("git:" + self.a_path)

    def test_not_a_clone_is_an_error(self):
        with self.assertRaises(bb.BoardError):
            bb.Board("git:" + self.tmp.name)

    def test_unsafe_paths_are_refused(self):
        for name in ["../x", "/etc/x", ".git/config", "a/../../x", ""]:
            with self.assertRaises(bb.BoardError, msg=name):
                self.a.put(name, "x")

    def test_a_log_is_capped(self):
        self.a.put("log-1-aaaa.txt", "x" * (bb.MAX_INLINE + 5000) + "END")
        text = self.b.read_all()["log-1-aaaa.txt"]
        self.assertLessEqual(len(text), bb.MAX_INLINE)
        self.assertTrue(text.endswith("END"))


class DirBoard(unittest.TestCase):
    def test_dir_board(self):
        with tempfile.TemporaryDirectory() as d:
            b = bb.Board("dir:" + os.path.join(d, "board"))
            b.put("job-1-aaaa.json", "{}")
            b.put("log-1-aaaa.txt", "l")
            self.assertEqual(set(b.read_all()), {"job-1-aaaa.json", "log-1-aaaa.txt"})
            self.assertEqual(set(b.read_all(("job-",))), {"job-1-aaaa.json"})
            with self.assertRaises(bb.Conflict if False else bb.BoardError):
                b.put("../x", "x")
            src = os.path.join(d, "f.bin")
            with open(src, "wb") as f:
                f.write(b"\x00\x01")
            b.put_file("artifacts/1-aaaa/f.bin", src)
            self.assertEqual(b.artifact_ids(), ["1-aaaa"])
            b.delete(["job-1-aaaa.json", "artifacts/1-aaaa"])
            self.assertEqual(set(b.read_all()), {"log-1-aaaa.txt"})
            self.assertEqual(b.artifact_ids(), [])

    def test_bad_spec(self):
        for spec in ["", "x", "ftp:foo", "git:", "dir:"]:
            with self.assertRaises(bb.BoardError):
                bb.Board(spec)


if __name__ == "__main__":
    unittest.main()
