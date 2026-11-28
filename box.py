#!/usr/bin/env python3
"""box.py: run a command on the Linux box instead of a GitHub runner (the agents' side). The same words as scripts/remote.sh.

  box.py run <ref> '<command>' [--codegen] [--artifacts '<globs>']   queue a job; prints the job id.  <ref> = branch (pushed to
                                              origin), tag or commit. --artifacts: globs relative to the checkout (one string,
                                              blank separated; or the flag several times): copied into the board repo
  box.py wait <id> [--poll SECONDS]           block until the job has a result (poll 60 s); exit code = the job's exit code
  box.py log <id>                             the end of the job's output (rewritten at most every 3 minutes while it runs)
  box.py status                               the box's heartbeat and the jobs of the board

The board comes from $BOX_BOARD (git:<clone> | gist:<id> | dir:<path>) or the first line of board.id next to this file; for a
git board that is the local clone of the azul-box repository (every call pulls it, every write is a commit + push).
The command runs with bash at the repository root of the commit, as `bash -c`, in the same environment as
.github/workflows/remote.yml (Rust 1.91.0, CARGO_INCREMENTAL=0, debuginfo off, AZ_REQUIRE_TEST_FONTS=1);
--codegen runs `cargo run -r -p azul-doc codegen all` first. Artifacts (<= 90 MB per file, <= 300 MB per job) land in the
board clone under artifacts/<id>/ after the next pull (`wait` pulls). Exit codes of a result: the command's own; 124 timeout;
125 the runner could not (bad job, checkout failed, restarted); 126 refused (sudo, mkfs, curl | sh ...); 143 runner stopped.
"""
import sys

sys.dont_write_bytecode = True

import json  # noqa: E402
import os  # noqa: E402
import random  # noqa: E402
import shlex  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from box_board import Board, BoardError, now_iso  # noqa: E402

STALE_AFTER_SEC = 25 * 60  # the box writes a heartbeat every 10 minutes


def board():
    spec = os.environ.get("BOX_BOARD")
    if not spec:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.id")
        if os.path.exists(path):
            spec = open(path, encoding="utf-8").readline().strip()
    if not spec:
        sys.exit("box.py: no board (set BOX_BOARD=git:<clone of the azul-box repo> or write it into board.id next to box.py)")
    return Board(spec)


def resolve(ref):
    """The full commit hash of <ref> on origin (a 40-hex hash is taken as it is)."""
    if len(ref) == 40 and all(c in "0123456789abcdef" for c in ref):
        return ref
    for candidate in (ref, f"origin/{ref}"):
        r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", candidate + "^{commit}"], capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout.strip()
    r = subprocess.run(["git", "ls-remote", "origin", ref], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.split()[0]
    sys.exit(f"box.py: cannot resolve {ref!r} (push the branch to origin first, or give the full hash)")


def cmd_run(args):
    if len(args) < 2:
        sys.exit("usage: box.py run <ref> '<command>' [--codegen] [--artifacts '<globs>']")
    ref, command = args[0], args[1]
    rest = args[2:]
    codegen = "--codegen" in rest
    artifacts = []
    for i, a in enumerate(rest):
        if a == "--artifacts" and i + 1 < len(rest):
            artifacts.extend(shlex.split(rest[i + 1]))
    sha = resolve(ref)
    jid = f"{int(time.time())}-{random.randrange(16**4):04x}"
    job = {"id": jid, "ref": ref, "sha": sha, "cmd": command, "codegen": codegen, "artifacts": artifacts,
           "by": os.environ.get("BOX_BY", os.path.basename(os.getcwd())), "created": now_iso()}
    board().put(f"job-{jid}.json", json.dumps(job, indent=1), message=f"job {jid}: queued")
    print(f"box job {jid}  ({ref} = {sha[:10]}{', codegen' if codegen else ''})")
    print(f"  wait: python3 {os.path.abspath(__file__)} wait {jid}")


def cmd_wait(args):
    if not args:
        sys.exit("usage: box.py wait <id> [--poll SECONDS]")
    jid = args[0]
    poll = int(args[args.index("--poll") + 1]) if "--poll" in args else 60
    b = board()
    seen_claim, failures = False, 0
    while True:
        try:
            files = b.read_all(("job-", "claim-", "result-"))
            failures = 0
        except BoardError as e:  # a network blip is not a verdict
            failures += 1
            print(f"box job {jid}: board read failed ({failures}): {e}", file=sys.stderr, flush=True)
            if failures >= 20:
                sys.exit(f"box job {jid}: the board has been unreachable for {failures} polls")
            time.sleep(poll)
            continue
        if f"result-{jid}.json" in files:
            res = json.loads(files[f"result-{jid}.json"])
            print(f"box job {jid}: exit {res.get('exit')} after {res.get('seconds')} s on {res.get('box')} ({str(res.get('sha'))[:10]})")
            tail = (b.read(f"log-{jid}.txt") or "").splitlines()[-25:]
            print("\n".join(tail))
            for a in res.get("artifacts") or []:
                print(f"artifact: {os.path.join(b.rest, a['path']) if b.kind != 'gist' else a['path']}  ({a.get('bytes')} bytes)")
            for a in res.get("artifacts_skipped") or []:
                print(f"artifact skipped: {a.get('path')}: {a.get('reason')}")
            code = res.get("exit")
            sys.exit(code if isinstance(code, int) and 0 <= code <= 255 else 1)
        if f"claim-{jid}.json" in files and not seen_claim:
            seen_claim = True
            print(f"box job {jid}: running ({json.loads(files[f'claim-{jid}.json']).get('started')})", flush=True)
        if f"job-{jid}.json" not in files and f"claim-{jid}.json" not in files:
            sys.exit(f"box job {jid}: not on the board (pruned or never queued)")
        time.sleep(poll)


def cmd_log(args):
    if not args:
        sys.exit("usage: box.py log <id>")
    text = board().read(f"log-{args[0]}.txt")
    print(text if text is not None else "(no log yet)")


def cmd_status(_args):
    files = board().read_all()
    hb = files.get("heartbeat.json")
    if not hb:
        print("box: NO HEARTBEAT (is box_runner.py running on the box?)")
    else:
        try:
            h = json.loads(hb)
            age = time.time() - float(h.get("epoch", 0))
            flag = "" if age < STALE_AFTER_SEC and h.get("state") == "up" else f"  *** {'STOPPED' if h.get('state') != 'up' else 'STALE'} ***"
            print(f"box: {h.get('box')} {h.get('state')} (heartbeat {int(age // 60)} min ago), {h.get('slots')} slots, running "
                  f"{h.get('running') or 'nothing'}, load {h.get('load')}, disk free {h.get('disk_free_gb')} GB{flag}")
        except (ValueError, TypeError):
            print("box:", hb.strip())
    ids = sorted({n.split("-", 1)[1].rsplit(".", 1)[0] for n in files if n.startswith("job-")})
    for jid in ids[-30:]:
        try:
            job = json.loads(files[f"job-{jid}.json"])
        except ValueError:
            job = {}
        state = "queued"
        if f"claim-{jid}.json" in files:
            state = "running"
        if f"result-{jid}.json" in files:
            state = "exit " + str(json.loads(files[f"result-{jid}.json"]).get("exit"))
        print(f"{jid}  {state:9}  {job.get('by', '?'):14} {job.get('sha', '')[:10]}  {job.get('cmd', '')[:70]}")


def main():
    cmds = {"run": cmd_run, "wait": cmd_wait, "log": cmd_log, "status": cmd_status}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    try:
        cmds[sys.argv[1]](sys.argv[2:])
    except BoardError as e:
        sys.exit(f"box.py: {e}")


if __name__ == "__main__":
    main()
