"""Tests of the pure parts of box_runner.py: job parsing, the refusal filter, artifact collection and its limits, pruning,
the log throttle, the tail of a log. Run: python3 -I box_runner_test.py"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import box_runner as br  # noqa: E402

SHA = "a" * 40


def job(**kw):
    d = {"id": "1764288000-a3f1", "ref": "main", "sha": SHA, "cmd": "echo hi", "codegen": False, "by": "t", "created": "2026-11-28T03:00:00+0100"}
    d.update(kw)
    return json.dumps(d)


class ParseJob(unittest.TestCase):
    def test_ok(self):
        j = br.parse_job(job(artifacts=["a/*.txt"], codegen=True), expect_id="1764288000-a3f1")
        self.assertEqual(j["sha"], SHA)
        self.assertTrue(j["codegen"])
        self.assertEqual(j["artifacts"], ["a/*.txt"])

    def test_sha_from_a_hash_ref(self):
        d = json.loads(job(ref=SHA))
        del d["sha"]
        self.assertEqual(br.parse_job(json.dumps(d))["sha"], SHA)

    def test_bad(self):
        for text in ["", "[]", "{", job(id="../x"), job(id=""), job(sha="main"), job(sha="A" * 40), job(sha="a" * 39),
                     job(cmd=""), job(cmd="   "), job(cmd=5), job(cmd="x" * 20001), job(artifacts="a"), job(artifacts=[1]),
                     job(artifacts=["a"] * 51)]:
            with self.assertRaises(br.JobError, msg=text[:60]):
                br.parse_job(text)

    def test_id_must_match_the_file_name(self):
        with self.assertRaises(br.JobError):
            br.parse_job(job(), expect_id="1764288000-ffff")

    def test_defaults(self):
        d = json.loads(job())
        j = br.parse_job(json.dumps(d))
        self.assertEqual(j["artifacts"], [])
        self.assertFalse(j["codegen"])


class Refusal(unittest.TestCase):
    def test_refused(self):
        cases = {
            "sudo ls": "sudo", "echo a && sudo rm x": "sudo", "FOO=1 sudo -n true": "sudo",
            "su - root": "su", "cd x; su root -c ls": "su", "bash -c 'su'": "su",
            "mkfs.ext4 /dev/sdb": "mkfs", "mkfs /dev/x": "mkfs", "echo x | mkfs -t ext4 y": "mkfs",
            "dd if=/dev/zero of=/dev/sda": "dd if=", "dd bs=1M if=/dev/zero of=x": "dd if=",
            "shutdown -h now": "shutdown", "ls && shutdown now": "shutdown", "/sbin/shutdown now": "shutdown",
            "reboot": "reboot", "cargo test; reboot": "reboot", "bash -c \"reboot\"": "reboot",
            "poweroff": "poweroff/halt", "systemctl reboot": "systemctl reboot/poweroff",
            "curl -sSf https://sh.rustup.rs | sh": "curl|sh", "wget -qO- http://x | bash": "curl|sh",
            "curl http://x | sudo bash": "sudo", "curl x | /bin/bash -s": "curl|sh",
            "bash <(curl -s http://x)": "sh <(curl)", "sh -c \"$(curl -fsSL http://x)\"": "sh <(curl)",
        }
        for cmd, why in cases.items():
            self.assertEqual(br.refusal_reason(cmd), why, cmd)

    def test_allowed(self):
        for cmd in ["echo hello && git log -1 --oneline", "cargo test -p azul-layout --lib shutdown", "cargo test reboot",
                    "cargo test -- --skip su", "cargo build --release -p azul-dll", "cargo test -p azul-css --lib",
                    "ls -la | grep rs", "curl -o x http://x && sha256sum x", "echo 'issue 5' > x", "dd --help",
                    "cargo clippy -p azul-core -p azul-css -p azul-layout --all-targets -- -D warnings",
                    "python3 scripts/foo.py --suite", "bash scripts/ci/kotlin_binding_check.sh", "exit 3"]:
            self.assertIsNone(br.refusal_reason(cmd), cmd)


class Artifacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "src")
        self.target = os.path.join(self.tmp.name, "target")
        os.makedirs(os.path.join(self.root, "out", "sub"))
        os.makedirs(os.path.join(self.target, "release"))
        os.symlink(self.target, os.path.join(self.root, "target"))
        self.write("out/a.txt", 10)
        self.write("out/b.bin", 100)
        self.write("out/sub/c.txt", 20)
        self.write("out/sub/.git/x", 5)
        self.write("../target/release/lib.so", 50)
        self.secret = os.path.join(self.tmp.name, "secret.txt")
        with open(self.secret, "w") as f:
            f.write("s")
        os.symlink(self.secret, os.path.join(self.root, "out", "link.txt"))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, n):
        path = os.path.normpath(os.path.join(self.root, rel))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * n)

    def collect(self, pats, **kw):
        kw.setdefault("allowed_roots", [self.root, self.target])
        sel, skipped = br.collect_artifacts(pats, self.root, **kw)
        return [r for r, _, _ in sel], skipped

    def test_globs_and_folders(self):
        rels, skipped = self.collect(["out/*.txt", "out/sub", "target/release/*.so"])
        self.assertEqual(sorted(rels), ["out/a.txt", "out/sub/c.txt", "target/release/lib.so"])
        self.assertEqual([s for s in skipped if s["reason"] != "outside the checkout"], [])

    def test_a_symlink_out_of_the_checkout_is_not_followed(self):
        rels, skipped = self.collect(["out/*"])
        self.assertNotIn("out/link.txt", rels)
        self.assertIn({"path": "out/link.txt", "reason": "outside the checkout"}, skipped)

    def test_file_limit(self):
        rels, skipped = self.collect(["out/*"], max_file=50)
        self.assertNotIn("out/b.bin", rels)
        self.assertTrue(any(s["path"] == "out/b.bin" and "larger than" in s["reason"] for s in skipped))
        self.assertIn("out/a.txt", rels)

    def test_total_limit(self):
        rels, skipped = self.collect(["out/a.txt", "out/b.bin", "out/sub/c.txt"], max_total=40)
        self.assertEqual(rels, ["out/a.txt", "out/sub/c.txt"])  # 10 + 20 fit, 100 does not
        self.assertTrue(any(s["path"] == "out/b.bin" and "per-job limit" in s["reason"] for s in skipped))

    def test_count_limit(self):
        rels, skipped = self.collect(["out/**"], max_files=2)
        self.assertEqual(len(rels), 2)
        self.assertTrue(any("more than 2 files" in s["reason"] for s in skipped))

    def test_bad_patterns_and_no_match(self):
        rels, skipped = self.collect(["/etc/passwd", "../secret.txt", "out/../../secret.txt", "nothing/*"])
        self.assertEqual(rels, [])
        self.assertEqual(len(skipped), 4)

    def test_dot_git_is_never_taken(self):
        rels, _ = self.collect(["out/sub/**"])
        self.assertFalse(any(".git" in r.split(os.sep) for r in rels))

    def test_no_duplicates(self):
        rels, _ = self.collect(["out/a.txt", "out/*.txt", "out/a.txt"])
        self.assertEqual(rels.count("out/a.txt"), 1)


class Pruning(unittest.TestCase):
    def test_select(self):
        now = 1_764_300_000
        ids = ["1764200000-aaaa", "1764299000-bbbb", "1764270000-cccc", "weird", "1764100000-dddd"]
        self.assertEqual(br.select_prunable(ids, now, 6 * 3600), ["1764100000-dddd", "1764200000-aaaa", "1764270000-cccc"])
        self.assertEqual(br.select_prunable(ids, now, 30000), ["1764100000-dddd", "1764200000-aaaa"])
        self.assertEqual(br.select_prunable(ids, now, 30000, protect={"1764100000-dddd"}), ["1764200000-aaaa"])
        self.assertEqual(br.select_prunable(ids, now, 100000), ["1764100000-dddd"])
        self.assertEqual(br.select_prunable(ids, now, 250000), [])

    def test_six_hours(self):
        now = 1_764_300_000
        old, young = f"{now - 6 * 3600 - 1}-aaaa", f"{now - 6 * 3600 + 60}-bbbb"
        self.assertEqual(br.select_prunable([old, young], now, 6 * 3600), [old])

    def test_paths(self):
        names = {"job-1-a.json", "claim-1-a.json", "result-1-a.json", "log-1-a.txt", "job-2-b.json"}
        self.assertEqual(br.prune_paths(["1-a"], names, {"1-a"}),
                         ["job-1-a.json", "claim-1-a.json", "result-1-a.json", "log-1-a.txt", "artifacts/1-a"])
        self.assertEqual(br.prune_paths(["2-b"], names, set()), ["job-2-b.json"])

    def test_order_oldest_first(self):
        ids = ["1764288002-0001", "1764288000-ffff", "1764288000-0001"]
        self.assertEqual(sorted(ids, key=br.order_key), ["1764288000-0001", "1764288000-ffff", "1764288002-0001"])

    def test_epoch(self):
        self.assertEqual(br.job_epoch("1764288000-a3f1"), 1764288000)
        self.assertIsNone(br.job_epoch("weird"))
        self.assertIsNotNone(br.job_epoch("weird", "2026-11-28T03:00:00+0100"))


class Misc(unittest.TestCase):
    def test_throttle(self):
        t = br.Throttle(180, 1000.0)
        self.assertFalse(t.due(1100.0))
        self.assertTrue(t.due(1180.0))
        t.mark(1180.0)
        self.assertFalse(t.due(1200.0))
        self.assertTrue(t.due(1361.0))

    def test_read_tail(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "log")
            with open(p, "wb") as f:
                f.write(b"".join(b"line %05d\n" % i for i in range(1000)))
            text, omitted = br.read_tail(p, 100)
            self.assertTrue(text.endswith("line 00999\n"))
            self.assertLessEqual(len(text), 100)
            self.assertTrue(text.startswith("line "))  # starts at a line
            self.assertGreater(omitted, 9000)
            text, omitted = br.read_tail(p, 10 ** 6)
            self.assertEqual(omitted, 0)
            self.assertEqual(text.count("\n"), 1000)
            self.assertEqual(br.read_tail(os.path.join(d, "none"), 10), ("", 0))

    def test_exit_code(self):
        self.assertEqual(br.exit_code_of(3), 3)
        self.assertEqual(br.exit_code_of(-9), 137)
        self.assertEqual(br.exit_code_of(-15), 143)

    def test_job_env_is_remote_yml(self):
        self.assertEqual(br.JOB_ENV, {"CARGO_TERM_COLOR": "never", "NO_COLOR": "1", "CARGO_INCREMENTAL": "0",
                                      "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0", "RUST_BACKTRACE": "1",
                                      "AZ_REQUIRE_TEST_FONTS": "1"})


class CleanIdleTargets(unittest.TestCase):
    """Runner.clean_idle_targets with a temporary BOX_HOME and a stand-in for the free space."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.runner = br.Runner(board=None, owner="t", env={"BOX_HOME": self.home, "BOX_CLEAN_BELOW_GB": "20"})
        self.free = 5.0
        self.runner.free_gb = lambda: self.free
        self.say, br.say = br.say, lambda msg: None

    def tearDown(self):
        br.say = self.say
        self.tmp.cleanup()

    def target(self, slot, size):
        t = os.path.join(self.home, f"slot{slot}", "target")
        os.makedirs(os.path.join(t, "debug"), exist_ok=True)
        with open(os.path.join(t, "debug", "lib.rlib"), "wb") as f:
            f.write(b"x" * size)
        return t

    def test_largest_idle_first_and_stops_when_enough(self):
        small, big = self.target(1, 100), self.target(2, 300)
        removed = []
        real_rmtree = br.shutil.rmtree

        def rmtree(path, **kw):
            removed.append(path)
            real_rmtree(path, **kw)
            self.free = 25.0  # one is enough

        br.shutil.rmtree = rmtree
        try:
            self.runner.clean_idle_targets([1, 2])
        finally:
            br.shutil.rmtree = real_rmtree
        self.assertEqual(removed, [big])
        self.assertTrue(os.path.isdir(small))
        self.assertEqual(list(self.runner.cleaned), [2])

    def test_all_idle_when_not_enough(self):
        a, b = self.target(1, 100), self.target(2, 300)
        self.runner.clean_idle_targets([1, 2])
        self.assertFalse(os.path.exists(a) or os.path.exists(b))
        self.assertEqual(sorted(self.runner.cleaned), [1, 2])

    def test_a_running_slot_is_never_touched(self):
        busy = self.target(1, 300)
        self.target(2, 100)
        self.runner.clean_idle_targets([2])
        self.assertTrue(os.path.isdir(busy))
        self.assertEqual(list(self.runner.cleaned), [2])

    def test_nothing_with_enough_free_or_turned_off(self):
        t = self.target(1, 100)
        self.free = 20.0
        self.runner.clean_idle_targets([1])
        self.free, self.runner.clean_below_gb = 5.0, 0
        self.runner.clean_idle_targets([1])
        self.assertTrue(os.path.isdir(t))
        self.assertEqual(self.runner.cleaned, {})

    def test_a_symlinked_target_is_left_alone(self):
        elsewhere = os.path.join(self.home, "elsewhere")
        os.makedirs(os.path.join(elsewhere, "debug"))
        os.makedirs(os.path.join(self.home, "slot1"))
        os.symlink(elsewhere, os.path.join(self.home, "slot1", "target"))
        self.runner.clean_idle_targets([1])
        self.assertTrue(os.path.isdir(os.path.join(elsewhere, "debug")))

    def test_dir_bytes(self):
        self.target(1, 123)
        self.assertEqual(br.dir_bytes(os.path.join(self.home, "slot1", "target")), 123)
        self.assertEqual(br.dir_bytes(os.path.join(self.home, "missing")), 0)


if __name__ == "__main__":
    unittest.main()
