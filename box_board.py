"""The job board of the azul box: a git repository (the normal case), a secret gist, or a plain directory (tests).

One small file per fact, so two writers that add jobs at the same moment never overwrite each other:

    job-<id>.json      {"id", "ref", "sha", "cmd", "codegen", "artifacts", "by", "created"}   written by an agent (box.py run)
    claim-<id>.json    {"id", "box", "started"}                                   written by the box when it takes the job
    result-<id>.json   {"id", "exit", "started", "finished", "seconds", "box", "sha", ...}    written by the box
    log-<id>.txt       the end of the job's output (at most ~900 KB), rewritten at most every 3 minutes while the job runs
    heartbeat.json     {"box", "time", "running", "slots", "load", "disk_free_gb"}     written by the box every 10 minutes
    artifacts/<id>/..  the files a job asked for (each <= 90 MB, <= 300 MB per job)

Board names: `git:<path of a local clone>` | `gist:<gist id>` | `dir:<path>`. Standard library, git and (gist only) gh.

The git board: every machine has its own clone. Reading is `git pull --rebase`; writing is write + add + commit + push, with a
retry loop (pull --rebase when the push is rejected). All git operations of one machine are serialised by an flock on
`<clone>/.git/azul-box.lock`, so several agents or threads can share one clone. A claim is a write that fails when the file
already exists on the remote: whoever pushes first owns the job.
"""
import fcntl
import json
import os
import random
import re
import shutil
import subprocess
import time

MAX_INLINE = 900_000  # bytes of one file: the gist API returns at most ~1 MB per file inline; also the cap of a log
MAX_ARTIFACT_FILE = 90 * 1024 * 1024
MAX_ARTIFACT_TOTAL = 300 * 1024 * 1024
PUSH_TRIES = 6
BRANCH = "main"

BOARD_NAME = re.compile(r"^(?:(?:job|claim|result)-[A-Za-z0-9_.-]+\.json|log-[A-Za-z0-9_.-]+\.txt|heartbeat\.json)$")
_GITHUB_URL = re.compile(r"github\.com[:/]+([^/\s:]+)/([^/\s]+?)(?:\.git)?/?$")


class BoardError(RuntimeError):
    pass


class Conflict(BoardError):
    """An exclusive write (a claim) lost: the file is already there."""


def _gh(args, payload=None):
    r = subprocess.run(["gh", *args], input=payload, capture_output=True, text=True)
    if r.returncode != 0:
        raise BoardError(f"gh {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


class _FileLock:
    """flock on a file; every use opens its own descriptor, so threads of one process exclude each other too."""

    def __init__(self, path, timeout=600.0):
        self.path, self.timeout, self.fd = path, timeout, None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    os.close(self.fd)
                    raise BoardError(f"the board lock {self.path} was busy for {self.timeout:.0f} s")
                time.sleep(0.05)

    def __exit__(self, *_):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def safe_relpath(name):
    """A name inside the board: relative, no '..', no '.git' part. Returns it normalised or raises BoardError."""
    norm = os.path.normpath(name)
    parts = norm.split(os.sep)
    if os.path.isabs(norm) or ".." in parts or ".git" in parts or norm in (".", ""):
        raise BoardError("unsafe board path " + repr(name))
    return norm


class Board:
    def __init__(self, spec):
        kind, _, rest = spec.partition(":")
        if kind not in ("gist", "dir", "git") or not rest:
            raise BoardError("the board is git:<clone path> | gist:<id> | dir:<path>, not " + repr(spec))
        self.kind, self.rest = kind, os.path.expanduser(rest) if kind != "gist" else rest
        self._ident = None
        if kind == "dir":
            os.makedirs(self.rest, exist_ok=True)
        if kind == "git":
            if not os.path.isdir(os.path.join(self.rest, ".git")):
                raise BoardError(f"{self.rest} is not a git clone (git clone <the azul-box repo> there first)")
            self.lock_path = os.path.join(self.rest, ".git", "azul-box.lock")
            branch = self._git("rev-parse", "--abbrev-ref", "HEAD").strip()
            if branch != BRANCH:
                raise BoardError(f"the board clone {self.rest} is on branch {branch!r}, not {BRANCH!r}")

    # ---- git plumbing --------------------------------------------------------------------------------------
    def remote_url(self):
        return self._git("config", "--get", "remote.origin.url", check=False).strip()

    def identity(self):
        """(name, email) of the commits: the login of the repository's owner, never a personal name or e-mail."""
        if self._ident is None:
            name = os.environ.get("BOX_GIT_USER") or (self.owner() if self.owner() != "local" else "azul-box")
            self._ident = (name, f"{name}@users.noreply.github.com")
        return self._ident

    def _git(self, *args, check=True, timeout=900):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", GIT_EDITOR="true", GIT_MERGE_AUTOEDIT="no")
        if self.kind == "git" and getattr(self, "_ident", None):
            name, email = self._ident
            env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
        elif self.kind == "git":
            # identity not known yet (the first calls only read): keep a personal git config out of any commit
            env.update(GIT_AUTHOR_NAME="azul-box", GIT_AUTHOR_EMAIL="azul-box@users.noreply.github.com",
                       GIT_COMMITTER_NAME="azul-box", GIT_COMMITTER_EMAIL="azul-box@users.noreply.github.com")
        try:
            r = subprocess.run(["git", "-C", self.rest, *args], capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise BoardError(f"git {args[0]} timed out after {timeout} s")
        if check and r.returncode != 0:
            raise BoardError(f"git {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[:400]}")
        if not check:
            self.last_returncode, self.last_stderr = r.returncode, r.stderr
        return r.stdout

    def _lock(self):
        return _FileLock(self.lock_path)

    def _pull(self):
        """git pull --rebase (quiet). An empty remote is fine; a rebase that cannot be done is undone and reported."""
        self._git("pull", "--rebase", "--autostash", "--quiet", "origin", BRANCH, check=False)
        if self.last_returncode != 0:
            err = self.last_stderr.strip()
            if "couldn't find remote ref" in err:
                return
            self._git("rebase", "--abort", check=False)
            raise BoardError("git pull --rebase: " + err[:300])

    def _drop_local_and_match_remote(self):
        self._git("rebase", "--abort", check=False)
        self._git("fetch", "--quiet", "origin", BRANCH)
        self._git("reset", "--keep", "origin/" + BRANCH)

    def _exists_on_remote(self, name):
        self._git("cat-file", "-e", f"origin/{BRANCH}:{name}", check=False)
        return self.last_returncode == 0

    def _ahead(self):
        out = self._git("rev-list", "--count", f"origin/{BRANCH}..HEAD", check=False).strip()
        return int(out) if self.last_returncode == 0 and out.isdigit() else 1

    def _commit_push(self, apply, add_paths, message, exclusive=None):
        """apply() writes/removes the files (idempotent); add_paths are staged; commit; push with retries (pull --rebase
        when the push is rejected). exclusive=<name>: raise Conflict when that file is already on the remote. True if a
        commit was pushed."""
        last = ""
        for attempt in range(PUSH_TRIES):
            if attempt == 0:
                self._pull()
                if exclusive and (self._exists_on_remote(exclusive) or os.path.exists(os.path.join(self.rest, exclusive))):
                    raise Conflict(f"{exclusive} exists already")
            apply()
            if add_paths:
                self._git("add", "-A", "--", *add_paths)
            self._git("diff", "--cached", "--quiet", check=False)
            if self.last_returncode != 0:  # something staged
                self.identity()
                self._git("commit", "-q", "-m", message)
            if self._ahead() == 0:
                return False  # nothing changed
            self._git("push", "--quiet", "origin", f"HEAD:{BRANCH}", check=False)
            if self.last_returncode == 0:
                return True
            last = self.last_stderr.strip()[:300]
            if any(w in last for w in ("rejected", "non-fast-forward", "fetch first", "stale info", "cannot lock ref")):
                self._git("pull", "--rebase", "--autostash", "--quiet", "origin", BRANCH, check=False)
                if self.last_returncode == 0:
                    self._git("push", "--quiet", "origin", f"HEAD:{BRANCH}", check=False)
                    if self.last_returncode == 0:
                        return True
                    last = self.last_stderr.strip()[:300]
                else:
                    # both sides added the same path (a lost claim) or the like: take the remote's tree, then either
                    # report the conflict (claim) or write our change again on top of it
                    self._drop_local_and_match_remote()
                    if exclusive and self._exists_on_remote(exclusive):
                        raise Conflict(f"{exclusive} was claimed by another box")
            time.sleep(random.uniform(0.3, 1.2) * (attempt + 1))
        raise BoardError(f"git push failed {PUSH_TRIES} times: {last}")

    # ---- reading -------------------------------------------------------------------------------------------
    def owner(self):
        """The login that owns the board (git: the owner in the remote's github.com URL, 'local' for any other remote;
        a gist: its owner; a directory: whoever runs this)."""
        if self.kind == "gist":
            return json.loads(_gh(["api", f"gists/{self.rest}", "--jq", "{o: .owner.login}"]))["o"]
        if self.kind == "git":
            m = _GITHUB_URL.search(self.remote_url())
            return m.group(1) if m else "local"
        return os.environ.get("USER", "local")

    def current_branch_ok(self):
        return self.kind != "git" or self._git("rev-parse", "--abbrev-ref", "HEAD").strip() == BRANCH

    def read_all(self, prefixes=None):
        """{name: content} of every file of the board (a git board is pulled first). prefixes: only names starting with one."""
        want = (lambda n: True) if not prefixes else (lambda n: n.startswith(tuple(prefixes)))
        if self.kind == "gist":
            data = json.loads(_gh(["api", f"gists/{self.rest}"]))
            out = {}
            for name, meta in (data.get("files") or {}).items():
                if not want(name):
                    continue
                content = meta.get("content")
                if meta.get("truncated") and meta.get("raw_url"):
                    content = subprocess.run(["curl", "-sfL", meta["raw_url"]], capture_output=True, text=True).stdout
                out[name] = content or ""
            return out
        if self.kind == "git":
            with self._lock():
                self._pull()
                return self._read_dir(want)
        return self._read_dir(want)

    def _read_dir(self, want):
        out = {}
        for name in os.listdir(self.rest):
            path = os.path.join(self.rest, name)
            if os.path.isfile(path) and want(name) and (self.kind != "git" or BOARD_NAME.match(name)):
                with open(path, encoding="utf-8", errors="replace") as f:
                    out[name] = f.read()
        return out

    def read(self, name):
        return self.read_all().get(name)

    def committed_content(self, name):
        """The content of `name` as it is committed on origin's main (git board; the other boards: as it is), or None.
        This is what the runner executes: a file that is not committed on main never runs."""
        if self.kind != "git":
            return self.read(name)
        with self._lock():
            self._pull()
            if self._git("rev-parse", "--abbrev-ref", "HEAD").strip() != BRANCH or not self._exists_on_remote(name):
                return None
            return self._git("show", f"origin/{BRANCH}:{name}")

    def artifact_ids(self):
        """Job ids that have an artifacts/<id>/ folder."""
        root = os.path.join(self.rest, "artifacts")
        if self.kind == "gist" or not os.path.isdir(root):
            return []
        return sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)))

    # ---- writing -------------------------------------------------------------------------------------------
    def put(self, name, content, message=None, exclusive=False):
        """Write one board file. Git board: a commit + push; exclusive=True raises Conflict if the file is already there."""
        return self.commit(puts={name: content}, message=message or f"{name}", exclusive=name if exclusive else None)

    def put_file(self, name_in_repo, local_path, message=None):
        """Binary-safe copy of a local file into the board (artifacts/<job id>/...)."""
        return self.commit(files=[(name_in_repo, local_path)], message=message or f"file {name_in_repo}")

    def delete(self, names, message=None):
        """Delete board files or whole folders (artifacts/<id>)."""
        return self.commit(deletes=list(names), message=message or "delete")

    def commit(self, puts=None, files=None, deletes=None, message="update", exclusive=None):
        """Write text files, copy binary files, delete paths: ONE commit and push on the git board."""
        puts, files, deletes = dict(puts or {}), list(files or []), list(deletes or [])
        if self.kind == "gist":
            if files:
                raise BoardError("a gist board holds no binary files")
            payload = {n: {"content": self._cap(c)} for n, c in puts.items()}
            payload.update({n: None for n in deletes})
            if payload:
                _gh(["api", "-X", "PATCH", f"gists/{self.rest}", "--input", "-"], json.dumps({"files": payload}))
            return True
        for n in list(puts) + [n for n, _ in files] + deletes:
            safe_relpath(n)

        def apply():
            for n in deletes:
                self._remove(n)
            for n, c in puts.items():
                self._write_text(n, self._cap(c))
            for n, src in files:
                dst = os.path.join(self.rest, safe_relpath(n))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copyfile(src, dst)

        if self.kind == "dir":
            apply()
            return True
        add_paths = [safe_relpath(n) for n in list(puts) + [n for n, _ in files]]
        with self._lock():
            return self._commit_push(apply, add_paths, message, exclusive=exclusive)

    @staticmethod
    def _cap(content):
        raw = content.encode("utf-8", "replace")
        return content if len(raw) <= MAX_INLINE else raw[-MAX_INLINE:].decode("utf-8", "replace")

    def _write_text(self, name, content):
        path = os.path.join(self.rest, safe_relpath(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)

    def _remove(self, name):
        path = os.path.join(self.rest, safe_relpath(name))
        if self.kind == "git":
            self._git("rm", "-r", "-q", "--ignore-unmatch", "--", name)
        elif os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
