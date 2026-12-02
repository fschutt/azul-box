#!/usr/bin/env python3
"""box_runner.py: the runner of the azul box. Runs ON the Linux machine, as an ordinary user (never root).

    python3 box_runner.py [--once] [--board git:<clone>] [--slots N]

It polls the job board (this repository, cloned on the box) every 15 s, takes the oldest queued jobs (BOX_SLOTS at a time),
checks each one out of https://github.com/<owner>/azul in its own slot (~/azul-box/slot<N>/src, with its own cargo target
directory so repeated gates on nearby commits stay warm), runs the command with `bash -c` at the checkout root, and writes
claim / log / result files (and the artifacts the job asked for) back to the board as git commits.

Environment (all optional):
  BOX_BOARD        git:<path of the board clone>            default: git:<the directory of this script>
  BOX_OWNER        the GitHub login that must own the board  default: the login of `gh`
  BOX_SLOTS        concurrent jobs (default 2)                BOX_NAME the name in claims and results (default: hostname)
  BOX_HOME         where the slots live (default ~/azul-box)  BOX_REPO the source repository (default https://github.com/<owner>/azul)
  BOX_TOOLCHAIN    the rust toolchain of the jobs (default 1.91.0)
  BOX_JOB_TIMEOUT_SEC (7200)  BOX_POLL_SEC (15)  BOX_LOG_EVERY_SEC (180)  BOX_HEARTBEAT_SEC (600)  BOX_PRUNE_AFTER_SEC (21600)
  BOX_MIN_FREE_GB  no new job below this much free disk (default 4)
  BOX_CLEAN_BELOW_GB  below this much free disk, the cargo target dirs of idle slots are emptied (what `cargo clean` does),
                   the largest first, before a job is taken (default 20; 0 turns it off). Such a job builds from scratch.

Exit codes of a job's result: the command's own; 124 timeout; 125 the runner could not do it (bad job file, checkout failed, the
runner restarted during the job); 126 refused by the sanity filter; 143 the runner was stopped (Ctrl-C / SIGTERM) during the job.
"""
import sys

sys.dont_write_bytecode = True

import glob  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from box_board import MAX_ARTIFACT_FILE, MAX_ARTIFACT_TOTAL, MAX_INLINE, Board, BoardError, Conflict, now_iso  # noqa: E402

VERSION = 1
EXIT_TIMEOUT, EXIT_RUNNER, EXIT_REFUSED, EXIT_STOPPED = 124, 125, 126, 143
MAX_ARTIFACT_FILES = 2000

# The environment of .github/workflows/remote.yml, exactly.
JOB_ENV = {
    "CARGO_TERM_COLOR": "never",
    "NO_COLOR": "1",
    "CARGO_INCREMENTAL": "0",
    "CARGO_PROFILE_DEV_DEBUG": "0",
    "CARGO_PROFILE_TEST_DEBUG": "0",
    "RUST_BACKTRACE": "1",
    "AZ_REQUIRE_TEST_FONTS": "1",
}


def say(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


# =============================================================================================================== pure parts
class JobError(ValueError):
    pass


ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_.-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def parse_job(text, expect_id=None):
    """The job file -> a clean dict, or JobError with the reason (which ends up in the job's log)."""
    try:
        d = json.loads(text)
    except ValueError as e:
        raise JobError(f"not JSON: {e}")
    if not isinstance(d, dict):
        raise JobError("the job file is not a JSON object")
    jid = d.get("id")
    if not isinstance(jid, str) or not ID_RE.match(jid):
        raise JobError("id missing or not of the form <epoch>-<hex>")
    if expect_id is not None and jid != expect_id:
        raise JobError(f"id {jid!r} does not match the file name (job-{expect_id}.json)")
    sha = d.get("sha")
    if sha is None and isinstance(d.get("ref"), str) and SHA_RE.match(d["ref"]):
        sha = d["ref"]
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        raise JobError("sha must be a full 40-digit commit hash (box.py run resolves a branch to it)")
    cmd = d.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        raise JobError("cmd is missing or empty")
    if len(cmd) > 20000:
        raise JobError("cmd is longer than 20000 characters")
    arts = d.get("artifacts") or []
    if not isinstance(arts, list) or len(arts) > 50 or not all(isinstance(a, str) and a.strip() and len(a) < 300 for a in arts):
        raise JobError("artifacts must be a list of up to 50 glob strings")
    return {"id": jid, "ref": str(d.get("ref", ""))[:200], "sha": sha, "cmd": cmd, "codegen": bool(d.get("codegen")),
            "artifacts": [a.strip() for a in arts], "by": str(d.get("by", ""))[:100], "created": str(d.get("created", ""))[:40]}


# The sanity net. NOT a security boundary (a shell has a thousand ways round any filter): it stops the obvious accident and
# the obvious paste. `sudo`, `mkfs`, `dd if=` and `curl | sh` are refused wherever they stand in the command; `su`,
# `shutdown`, `reboot`, `poweroff`, `halt` only where a command can start (so `cargo test shutdown` is not refused).
_START = r"(?:^|[;&|(){}`\n'\"]|\$\()\s*(?:(?:sudo|env|exec|nohup|time|command|xargs|doas|nice|setsid)\s+(?:-\S+\s+)*)*(?:[\w./+-]*/)?"
_SHELL = r"(?:[\w./+-]*/)?(?:ba|z|da|k)?sh"
REFUSE_PATTERNS = [
    ("sudo", re.compile(r"(?<![\w-])sudo(?![\w-])")),
    ("su", re.compile(_START + r"su(?![\w.-])")),
    ("mkfs", re.compile(r"(?<![\w-])mkfs(?:\.\w+)?(?![\w-])")),
    ("dd if=", re.compile(r"(?<![\w-])dd\s+(?:\S+\s+)*?if=")),
    ("shutdown", re.compile(_START + r"shutdown(?![\w.-])")),
    ("reboot", re.compile(_START + r"reboot(?![\w.-])")),
    ("poweroff/halt", re.compile(_START + r"(?:poweroff|halt)(?![\w.-])")),
    ("systemctl reboot/poweroff", re.compile(r"(?<![\w-])systemctl\s+(?:\S+\s+)*?(?:reboot|poweroff|halt|suspend)\b")),
    ("curl|sh", re.compile(r"(?<![\w-])(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+)?(?:-\S+\s+)*" + _SHELL + r"(?![\w-])")),
    ("sh <(curl)", re.compile(_SHELL + r"\s+(?:-\S+\s+)*(?:<\(|[\"']?\$\()\s*(?:curl|wget)\b")),
]


def refusal_reason(command):
    """None when the command may run, else the name of the pattern that refused it."""
    for name, pat in REFUSE_PATTERNS:
        if pat.search(command):
            return name
    return None


def job_epoch(jid, created=None):
    """The queue time of a job: the epoch seconds its id starts with (box.py: <epoch>-<4 hex>), else the `created` stamp."""
    m = re.match(r"^(\d{9,11})-", jid)
    if m:
        return int(m.group(1))
    if created:
        try:
            return int(time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")))
        except ValueError:
            return None
    return None


def order_key(jid):
    return (job_epoch(jid) or 0, jid)


def select_prunable(job_ids, now, max_age, protect=()):
    """The ids of jobs older than max_age seconds (not those in `protect`: running here), oldest first."""
    out = []
    for jid in job_ids:
        e = job_epoch(jid)
        if jid not in protect and e is not None and now - e > max_age:
            out.append(jid)
    return sorted(out, key=order_key)


def prune_paths(ids, names, artifact_ids):
    """The board paths to delete for the pruned job ids: its job / claim / result / log files and its artifacts folder."""
    paths = []
    for jid in ids:
        for n in (f"job-{jid}.json", f"claim-{jid}.json", f"result-{jid}.json", f"log-{jid}.txt"):
            if n in names:
                paths.append(n)
        if jid in artifact_ids:
            paths.append(f"artifacts/{jid}")
    return paths


class Throttle:
    """`due(now)` is true when `every` seconds have passed since the last mark (or since the start)."""

    def __init__(self, every, start):
        self.every, self.last = every, start

    def due(self, now):
        return now - self.last >= self.every

    def mark(self, now):
        self.last = now


def collect_artifacts(patterns, root, allowed_roots=None, max_file=MAX_ARTIFACT_FILE, max_total=MAX_ARTIFACT_TOTAL,
                      max_files=MAX_ARTIFACT_FILES):
    """Expand the globs (relative to `root`) -> ([(rel path, absolute path, bytes)], [{"path", "reason"}]).
    A file is skipped (with its reason) when it is larger than max_file, when the job's total would pass max_total, when
    it lies outside `allowed_roots` after symlinks are resolved (default: root), or is inside a .git folder. A folder
    match takes the files under it."""
    allowed = [os.path.realpath(r) for r in (allowed_roots or [root])]
    selected, skipped, seen, total = [], [], set(), 0

    def inside(path):
        real = os.path.realpath(path)
        return any(real == a or real.startswith(a + os.sep) for a in allowed)

    for pat in patterns:
        if os.path.isabs(pat) or ".." in pat.replace("\\", "/").split("/"):
            skipped.append({"path": pat, "reason": "a pattern is relative to the checkout and has no .."})
            continue
        matches = sorted(glob.glob(os.path.join(root, pat), recursive=True))
        if not matches:
            skipped.append({"path": pat, "reason": "no match"})
            continue
        for m in matches:
            if os.path.isdir(m):
                found = []
                for dirpath, dirnames, filenames in os.walk(m):
                    dirnames[:] = sorted(d for d in dirnames if d != ".git")
                    found.extend(os.path.join(dirpath, f) for f in sorted(filenames))
            else:
                found = [m]
            for f in found:
                rel = os.path.relpath(f, root)
                if rel in seen:
                    continue
                seen.add(rel)
                if ".git" in rel.split(os.sep):
                    continue
                if not inside(f):
                    skipped.append({"path": rel, "reason": "outside the checkout"})
                    continue
                if not os.path.isfile(f):
                    continue
                size = os.path.getsize(f)
                if size > max_file:
                    skipped.append({"path": rel, "reason": f"larger than {max_file // 1048576} MB ({size} bytes)"})
                elif total + size > max_total:
                    skipped.append({"path": rel, "reason": f"the per-job limit of {max_total // 1048576} MB is reached ({size} bytes)"})
                elif len(selected) >= max_files:
                    skipped.append({"path": rel, "reason": f"more than {max_files} files"})
                else:
                    selected.append((rel, f, size))
                    total += size
    return selected, skipped


def read_tail(path, limit):
    """The last `limit` bytes of a file as text (starting at a line), and how many bytes before them were left out."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return "", 0
    with open(path, "rb") as f:
        if size > limit:
            f.seek(size - limit)
        data = f.read()
    omitted = max(0, size - limit)
    if omitted:
        nl = data.find(b"\n")
        if 0 <= nl < 2000:
            omitted += nl + 1
            data = data[nl + 1:]
    return data.decode("utf-8", "replace"), omitted


def exit_code_of(returncode):
    return returncode if returncode >= 0 else 128 - returncode


def dir_bytes(path):
    """The bytes of the files under `path`, symlinks not followed; 0 when it does not exist."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for f in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


# =============================================================================================================== the runner
class Ctx:
    """Everything one running job knows."""

    def __init__(self, job, slot, home, runner):
        self.job, self.slot, self.id = job, slot, job["id"]
        self.dir = os.path.join(home, f"slot{slot}")
        self.src = os.path.join(self.dir, "src")
        self.target = os.path.join(self.dir, "target")
        self.logpath = os.path.join(self.dir, "job.log")
        self.started = time.time()
        self.started_iso = now_iso()
        self.mono = time.monotonic()
        self.deadline = self.mono + runner.job_timeout
        self.throttle = Throttle(runner.log_every, self.mono)
        self.state = "starting"


class Runner:
    def __init__(self, board, owner, env=None):
        env = os.environ if env is None else env
        self.board, self.owner = board, owner
        self.name = env.get("BOX_NAME") or socket.gethostname()
        self.home = os.path.expanduser(env.get("BOX_HOME", "~/azul-box"))
        self.slots = max(1, int(env.get("BOX_SLOTS", "2")))
        self.repo = env.get("BOX_REPO") or f"https://github.com/{owner}/azul"
        self.toolchain = env.get("BOX_TOOLCHAIN", "1.91.0")
        self.job_timeout = float(env.get("BOX_JOB_TIMEOUT_SEC", "7200"))
        self.poll = float(env.get("BOX_POLL_SEC", "15"))
        self.log_every = float(env.get("BOX_LOG_EVERY_SEC", "180"))
        self.hb_every = float(env.get("BOX_HEARTBEAT_SEC", "600"))
        self.prune_every = float(env.get("BOX_PRUNE_EVERY_SEC", "1800"))
        self.prune_after = float(env.get("BOX_PRUNE_AFTER_SEC", str(6 * 3600)))
        self.min_free_gb = float(env.get("BOX_MIN_FREE_GB", "4"))
        self.clean_below_gb = float(env.get("BOX_CLEAN_BELOW_GB", "20"))
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.running = {}  # slot -> (thread, job id)
        self.cleaned = {}  # slot -> why its target dir was emptied, for the log of the next job there
        self.ignored = set()
        self.low_disk_said = False

    # ---- small helpers -------------------------------------------------------------------------------------
    def free_gb(self):
        os.makedirs(self.home, exist_ok=True)
        return shutil.disk_usage(self.home).free / 1e9

    def running_ids(self):
        with self.lock:
            return sorted(j for _, j in self.running.values())

    def clean_idle_targets(self, idle):
        """Below BOX_CLEAN_BELOW_GB free: empty the target dirs of the `idle` slots, the largest first, until there is that much
        free again. Only the poll loop starts jobs and it is the caller, so no job starts in these slots meanwhile."""
        free = self.free_gb()
        if free >= self.clean_below_gb:
            return
        targets = {n: os.path.join(self.home, f"slot{n}", "target") for n in idle}
        sizes = {n: dir_bytes(t) for n, t in targets.items() if os.path.isdir(t) and not os.path.islink(t)}
        for n in sorted(sizes, key=lambda n: -sizes[n]):
            if free >= self.clean_below_gb or sizes[n] == 0:
                break
            shutil.rmtree(targets[n], ignore_errors=True)
            why = (f"{free:.1f} GB free (below BOX_CLEAN_BELOW_GB={self.clean_below_gb:g}): "
                   f"emptied the target dir of slot {n} ({sizes[n] / 1e9:.1f} GB)")
            say(why)
            self.cleaned[n] = why
            free = self.free_gb()

    def put_retry(self, tries, **kw):
        """board.commit with a few more tries of its own (the network may be down for a minute); True when it went through."""
        for i in range(tries):
            try:
                self.board.commit(**kw)
                return True
            except Conflict:
                raise
            except (BoardError, OSError) as e:
                say(f"board write failed ({kw.get('message')}): {e}")
                if self.stop.is_set() and i >= 1:
                    break
                time.sleep(min(60, 5 * (i + 1)))
        return False

    def heartbeat(self, state="up"):
        try:
            load = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            load = []
        hb = {"box": self.name, "time": now_iso(), "epoch": int(time.time()), "state": state, "running": self.running_ids(),
              "slots": self.slots, "load": load, "disk_free_gb": round(self.free_gb(), 1), "runner": VERSION}
        try:
            self.board.put("heartbeat.json", json.dumps(hb, indent=1), message=f"box {self.name}: heartbeat ({state})")
        except BoardError as e:
            say(f"heartbeat failed: {e}")

    # ---- the checkout of a slot ----------------------------------------------------------------------------
    def git_step(self, ctx, args, cwd=None):
        with open(ctx.logpath, "ab") as out:
            out.write(("$ git " + " ".join(args) + "\n").encode())
            env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
            r = subprocess.run(["git", *args], cwd=cwd or ctx.src, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env)
        return r.returncode

    def prepare_checkout(self, ctx):
        """~/azul-box/slot<N>/src at the job's commit: a partial clone, fetched by hash, detached, cleaned."""
        sha = ctx.job["sha"]
        os.makedirs(ctx.dir, exist_ok=True)
        os.makedirs(ctx.target, exist_ok=True)
        if not os.path.isdir(os.path.join(ctx.src, ".git")):
            if os.path.isdir(self.repo):  # a local clone (tests): share its objects instead of copying them
                clone = ["clone", "-q", "--no-checkout", "--shared", self.repo, ctx.src]
            else:
                clone = ["clone", "-q", "--filter=blob:none", "--no-checkout", self.repo, ctx.src]
            if self.git_step(ctx, clone, cwd=ctx.dir) != 0:
                return False
        have = subprocess.run(["git", "cat-file", "-e", sha + "^{commit}"], cwd=ctx.src, capture_output=True).returncode == 0
        if self.git_step(ctx, ["fetch", "-q", "origin", sha]) != 0 and not have:
            return False
        if self.git_step(ctx, ["checkout", "-q", "-f", "--detach", sha]) != 0:
            return False
        self.git_step(ctx, ["clean", "-fdxq"])  # on the box this is fine: the checkout is the runner's own
        link = os.path.join(ctx.src, "target")  # `target/...` in a command or an artifact glob is the slot's target dir
        if not os.path.lexists(link):
            try:
                os.symlink(ctx.target, link)
            except OSError:
                pass
        return True

    def job_env(self, ctx):
        env = dict(os.environ)
        env.update(JOB_ENV)
        env.update({"CARGO_TARGET_DIR": ctx.target, "RUSTUP_TOOLCHAIN": self.toolchain, "TERM": "dumb",
                    "BOX_JOB_ID": ctx.id, "BOX_SLOT": str(ctx.slot), "BOX_SHA": ctx.job["sha"]})
        cargo_bin = os.path.expanduser("~/.cargo/bin")
        if os.path.isdir(cargo_bin):
            env["PATH"] = cargo_bin + os.pathsep + env.get("PATH", "")
        return env

    # ---- running ---------------------------------------------------------------------------------------------
    def note(self, ctx, line):
        with open(ctx.logpath, "ab") as out:
            out.write((line + "\n").encode("utf-8", "replace"))

    def header(self, ctx):
        j = ctx.job
        return (f"box job {ctx.id} on {self.name} (slot {ctx.slot})\nref: {j['ref']} = {j['sha']}\n"
                f"command: {j['cmd']}\n{'codegen first: yes' + chr(10) if j['codegen'] else ''}started: {ctx.started_iso}\n\n")

    def render_log(self, ctx, footer=""):
        tail, omitted = read_tail(ctx.logpath, MAX_INLINE - 5000)
        cut = f"... ({omitted} bytes of the start of the output left out)\n" if omitted else ""
        return self.header(ctx) + cut + tail + footer

    def commit_log(self, ctx):
        try:
            self.board.put(f"log-{ctx.id}.txt", self.render_log(ctx), message=f"job {ctx.id}: log")
        except BoardError as e:
            say(f"job {ctx.id}: log commit failed: {e}")

    @staticmethod
    def kill_group(proc, grace=10):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()

    def run_step(self, ctx, argv, env):
        """Run one command with its output appended to the job log -> (exit code, None | 'timeout' | 'stopped')."""
        with open(ctx.logpath, "ab") as out:
            proc = subprocess.Popen(argv, cwd=ctx.src, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        reason = None
        while True:
            try:
                rc = proc.wait(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if self.stop.is_set():
                self.note(ctx, "=== box: the runner is stopping; the job is killed ===")
                self.kill_group(proc)
                rc, reason = EXIT_STOPPED, "stopped"
                break
            if now >= ctx.deadline:
                self.note(ctx, f"=== box: timeout after {self.job_timeout:.0f} s; the job's process group is killed ===")
                self.kill_group(proc)
                rc, reason = EXIT_TIMEOUT, "timeout"
                break
            if ctx.throttle.due(now):
                ctx.throttle.mark(now)
                self.commit_log(ctx)
        try:
            os.killpg(proc.pid, signal.SIGTERM)  # whatever the command left running
        except OSError:
            pass
        return (exit_code_of(rc) if reason is None else rc), reason

    def execute(self, ctx):
        """The whole life of one job after its claim -> (exit code, note). Never raises."""
        job = ctx.job
        os.makedirs(ctx.dir, exist_ok=True)
        open(ctx.logpath, "wb").close()
        cleaned = self.cleaned.pop(ctx.slot, None)
        if cleaned:
            self.note(ctx, f"=== box: {cleaned}; this job builds from scratch ===")
        why = refusal_reason(job["cmd"])
        if why:
            self.note(ctx, f"=== box: REFUSED: the command contains '{why}' (this runner does not run it; exit {EXIT_REFUSED}) ===")
            return EXIT_REFUSED, "refused by the sanity filter: " + why
        ctx.state = "checkout"
        self.note(ctx, "=== box: checkout ===")
        if not self.prepare_checkout(ctx):
            self.note(ctx, f"=== box: could not check out {job['sha']} from {self.repo} (is the commit pushed?) ===")
            return EXIT_RUNNER, "checkout failed"
        env = self.job_env(ctx)
        if job["codegen"]:
            ctx.state = "codegen"
            self.note(ctx, "=== box: codegen (cargo run -r -p azul-doc codegen all) ===")
            rc, reason = self.run_step(ctx, ["cargo", "run", "-r", "-p", "azul-doc", "codegen", "all"], env)
            if rc != 0:
                self.note(ctx, f"=== box: codegen finished with exit {rc}; the command is not run ===")
                return rc, reason or "codegen failed"
        ctx.state = "running"
        self.note(ctx, "=== box: begins ===")
        rc, reason = self.run_step(ctx, ["bash", "-c", job["cmd"]], env)
        self.note(ctx, f"=== box: finished with exit {rc} ===")
        return rc, reason

    def run_job(self, ctx):
        """Thread body: execute, then write result + log + artifacts in ONE commit."""
        note = None
        try:
            rc, note = self.execute(ctx)
        except Exception:  # the runner's own failure must still end in a result file
            rc, note = EXIT_RUNNER, "runner error"
            self.note(ctx, "=== box: runner error ===\n" + traceback.format_exc())
        finished = time.time()
        selected, skipped = [], []
        if ctx.job["artifacts"] and os.path.isdir(ctx.src):
            try:
                selected, skipped = collect_artifacts(ctx.job["artifacts"], ctx.src, [ctx.src, ctx.target])
            except Exception as e:
                skipped = [{"path": "*", "reason": f"artifact collection failed: {e}"}]
        result = {"id": ctx.id, "exit": rc, "started": ctx.started_iso, "finished": now_iso(), "seconds": round(finished - ctx.started),
                  "box": self.name, "sha": ctx.job["sha"], "ref": ctx.job["ref"], "slot": ctx.slot,
                  "artifacts": [{"path": f"artifacts/{ctx.id}/{rel}", "bytes": size} for rel, _, size in selected],
                  "artifacts_skipped": skipped}
        if note:
            result["note"] = note
        footer = ""
        if skipped:
            footer = "\n=== box: artifacts skipped ===\n" + "\n".join(f"{s['path']}: {s['reason']}" for s in skipped) + "\n"
        if selected:
            footer += f"=== box: {len(selected)} artifact file(s) in artifacts/{ctx.id}/ ===\n"
        common = {"puts": {f"result-{ctx.id}.json": json.dumps(result, indent=1), f"log-{ctx.id}.txt": self.render_log(ctx, footer)},
                  "message": f"job {ctx.id}: result exit {rc}"}
        files = [(f"artifacts/{ctx.id}/{rel}", path) for rel, path, _ in selected]
        ok = self.put_retry(4, files=files, **common) if files else False
        if files and not ok:
            result["artifacts"], result["artifacts_error"] = [], "the artifacts could not be pushed"
            common["puts"][f"result-{ctx.id}.json"] = json.dumps(result, indent=1)
        if not ok:
            ok = self.put_retry(60, **common)  # about an hour of network trouble; the commit stays local after that and goes with the next push
        say(f"job {ctx.id}: exit {rc} after {result['seconds']} s" + ("" if ok else " (the result could NOT be written)"))

    def fail_job(self, jid, code, reason):
        """A result for a job that never ran (a bad job file)."""
        result = {"id": jid, "exit": code, "started": now_iso(), "finished": now_iso(), "seconds": 0, "box": self.name,
                  "sha": "", "note": reason}
        self.put_retry(3, puts={f"result-{jid}.json": json.dumps(result, indent=1),
                                f"log-{jid}.txt": f"box job {jid} on {self.name}\n=== box: {reason} ===\n"},
                       message=f"job {jid}: result exit {code}")
        say(f"job {jid}: {reason}")

    # ---- the main loop ---------------------------------------------------------------------------------------
    def start_job(self, job, slot):
        ctx = Ctx(job, slot, self.home, self)
        t = threading.Thread(target=self.run_job, args=(ctx,), name=f"slot{slot}", daemon=False)
        with self.lock:
            self.running[slot] = (t, job["id"])
        t.start()
        say(f"job {job['id']} -> slot {slot}: {job['sha'][:10]}  {job['cmd'][:80]}")

    def reap(self):
        with self.lock:
            for slot in [s for s, (t, _) in self.running.items() if not t.is_alive()]:
                del self.running[slot]

    def poll_once(self):
        self.reap()
        with self.lock:
            free = [n for n in range(1, self.slots + 1) if n not in self.running]
        if not free:
            return 0  # every slot is busy: nothing to take, so no pull either
        files = self.board.read_all(("job-", "claim-", "result-"))
        ids = sorted({n[4:-5] for n in files if n.startswith("job-")}, key=order_key)
        pending = [i for i in ids if f"claim-{i}.json" not in files and f"result-{i}.json" not in files and i not in self.ignored]
        if not free or not pending:
            return len(pending)
        self.clean_idle_targets(free)
        if self.free_gb() < self.min_free_gb:
            if not self.low_disk_said:
                say(f"less than {self.min_free_gb} GB free in {self.home}: no new job is taken until there is space")
                self.low_disk_said = True
            return len(pending)
        self.low_disk_said = False
        for jid in pending:
            if not free:
                break
            content = self.board.committed_content(f"job-{jid}.json")
            if content is None:
                say(f"job {jid}: the file is not committed on main: ignored")
                self.ignored.add(jid)
                continue
            try:
                job = parse_job(content, expect_id=jid)
            except JobError as e:
                self.fail_job(jid, EXIT_RUNNER, f"bad job file: {e}")
                continue
            slot = free.pop(0)
            claim = {"id": jid, "box": self.name, "slot": slot, "started": now_iso()}
            try:
                self.board.put(f"claim-{jid}.json", json.dumps(claim), message=f"job {jid}: claimed", exclusive=True)
            except Conflict:
                free.insert(0, slot)
                continue
            except BoardError as e:
                say(f"job {jid}: the claim could not be pushed: {e}")
                free.insert(0, slot)
                break
            self.start_job(job, slot)
        return len(pending)

    def recover_orphans(self):
        """Claims of this box without a result, found at start: the runner died during them. Say so; do not re-run."""
        files = self.board.read_all(("claim-", "result-"))
        for n, text in files.items():
            if not n.startswith("claim-"):
                continue
            jid = n[6:-5]
            try:
                mine = json.loads(text).get("box") == self.name
            except ValueError:
                mine = False
            if mine and f"result-{jid}.json" not in files:
                self.fail_job(jid, EXIT_RUNNER, "the runner was restarted while this job was running; it was not run again (queue it again)")

    def prune(self):
        """One commit that deletes the jobs older than 6 h (files and artifact folders)."""
        names = set(self.board.read_all(("job-", "claim-", "result-", "log-")))
        ids = {n.split("-", 1)[1].rsplit(".", 1)[0] for n in names}
        old = select_prunable(sorted(ids), time.time(), self.prune_after, protect=set(self.running_ids()))
        old_art = [a for a in self.board.artifact_ids() if a not in ids and job_epoch(a) is not None
                   and time.time() - job_epoch(a) > self.prune_after]
        paths = prune_paths(old + old_art, names, set(self.board.artifact_ids()))
        if paths:
            self.board.delete(paths, message=f"prune {len(old) + len(old_art)} job(s) older than {self.prune_after / 3600:g} h")
            say(f"pruned {len(old) + len(old_art)} old job(s)")

    def run(self, once=False):
        say(f"box {self.name}: owner {self.owner}, board {self.board.kind}:{self.board.rest}, {self.slots} slot(s), "
            f"repo {self.repo}, home {self.home}, toolchain {self.toolchain}")
        self.heartbeat("up")
        try:
            self.recover_orphans()
        except BoardError as e:
            say(f"orphan check failed: {e}")
        next_hb = time.monotonic() + self.hb_every
        next_prune = time.monotonic() + self.prune_every
        while not self.stop.is_set():
            try:
                pending = self.poll_once()
                if once and pending == 0 and not self.running_ids():
                    break
                now = time.monotonic()
                if now >= next_hb:
                    next_hb = now + self.hb_every
                    self.heartbeat("up")
                if now >= next_prune:
                    next_prune = now + self.prune_every
                    self.prune()
            except BoardError as e:
                say(f"board error: {e}")
            except Exception:
                say("unexpected error in the poll loop:\n" + traceback.format_exc())
            self.stop.wait(self.poll)
        if self.stop.is_set():
            say("stopping: the running jobs are killed and get a result with exit 143")
        for t, _ in list(self.running.values()):
            t.join()
        self.reap()
        self.heartbeat("stopped")
        say("stopped")


def gh_login():
    r = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True)
    login = r.stdout.strip()
    if r.returncode != 0 or not login:
        sys.exit("box_runner.py: cannot read the GitHub login (run `gh auth login` first, or set BOX_OWNER)")
    return login


def main(argv):
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    if os.geteuid() == 0:
        sys.exit("box_runner.py: refusing to run as root: use an ordinary user (jobs run commands from the board)")
    spec = os.environ.get("BOX_BOARD")
    if "--board" in argv:
        spec = argv[argv.index("--board") + 1]
    if not spec:
        here = os.path.dirname(os.path.abspath(__file__))
        spec = "git:" + (here if os.path.isdir(os.path.join(here, ".git")) else os.path.expanduser("~/azul-box/board"))
    board = Board(spec)
    expected = os.environ.get("BOX_OWNER") or gh_login()
    actual = board.owner()
    if actual.lower() != expected.lower():
        sys.exit(f"box_runner.py: the board belongs to {actual!r}, expected {expected!r} (BOX_OWNER): not running")
    if board.kind != "git":
        say("warning: the board is not a git clone: 'committed on main' cannot be checked")
    else:
        url = board.remote_url()
        if url.startswith("https://github.com/"):  # push with the credentials of `gh`, in this clone only
            subprocess.run(["git", "-C", board.rest, "config", "--local", "credential.https://github.com.helper", "!gh auth git-credential"],
                           capture_output=True)
    env = dict(os.environ)
    if "--slots" in argv:
        env["BOX_SLOTS"] = argv[argv.index("--slots") + 1]
    runner = Runner(board, expected, env)

    def on_signal(signum, _frame):
        if runner.stop.is_set():
            os._exit(EXIT_STOPPED)  # a second Ctrl-C: out now
        runner.stop.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    runner.run(once="--once" in argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
