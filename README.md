# azul-box

A job board for the azul release: agents on one machine queue shell commands as small files in this git repository, a runner on
a Linux machine (the "box") pulls them, runs them on a checkout of the azul repository, and commits the log, the result and
the files the job asked for back here. It takes build and test jobs off the overloaded GitHub runners.

- The repository is **public** and holds no secret. **Do not put one here**: every command, log and artifact is readable by anybody.
- Only commits on `main` of this repository, by its owner, are executed. The box is **not a sandbox** (see "Trust" below).
- Queued by `box.py` (Mac side), executed by `box_runner.py` (box side), set up by `setup.sh`. Python 3.8+, standard library only.

## Bring the box up (Debian / Ubuntu, ordinary user, not root)

```
git clone https://github.com/fschutt/azul-box ~/azul-box/board && cd ~/azul-box/board    # 1. this repository
./setup.sh                                                                                # 2. packages (sudo for apt only), gh, rust 1.91.0, folders
gh auth login                                                                             # 3. GitHub.com, HTTPS, browser or token (the owner's login)
tmux new -s box                                                                           # 4. so the runner survives a closed terminal
python3 box_runner.py                                                                     # 5. that is all: no variables needed
python3 box.py status                                                                     # 6. (in another tmux window) the heartbeat should say "up"
```

Step 5 needs no setting: the board is the clone the script sits in, the expected owner is the login of `gh`, 2 slots, folders under
`~/azul-box`. It prints one line per event (job taken, finished). `python3 box_runner.py --once` runs what is queued and exits.
The first job of a slot clones azul (`--filter=blob:none`) and builds from scratch; later jobs reuse the slot's cargo target
directory (`~/azul-box/slot<N>/target`), so gates on nearby commits are warm. Plan 10 to 25 GB of disk per slot.

If you are a **Claude Code session** started on the box: read this file, run `./setup.sh` if `cargo --version` or `gh --version` fail,
check `gh auth status` (if it fails, ask the user to run `gh auth login`: you cannot), start `python3 box_runner.py` in tmux,
and stay out of the way: never edit `job-*.json` or `box_runner.py` while it runs, never run it as root, never put a secret in a command.

## How the agents queue jobs

On the Mac the board is a clone of this repository at `/private/tmp/claude-501/azul-box-board`; `box.py` finds it through `board.id`
next to the script (`git:/private/tmp/claude-501/azul-box-board`) or `$BOX_BOARD`. Every call pulls it, every write is a commit
and push.

```
box.py run <branch|tag|sha> '<command>' [--codegen] [--artifacts 'glob glob']   queue a job, prints its id
box.py wait <id> [--poll SECONDS]    blocks (polls every 60 s) until there is a result; exits with the job's exit code
box.py log <id>                      the end of the output (updated at most every 3 minutes while the job runs)
box.py status                        the heartbeat of the box (age, running jobs, load, disk) and the last 30 jobs
```

The commit must be **pushed to github.com/fschutt/azul** (the box fetches it by hash). The command runs as `bash -c "<command>"` at the
checkout root, with the environment of `.github/workflows/remote.yml`: Rust 1.91.0, `CARGO_TERM_COLOR=never`, `NO_COLOR=1`,
`CARGO_INCREMENTAL=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `RUST_BACKTRACE=1`, `AZ_REQUIRE_TEST_FONTS=1`, and
`CARGO_TARGET_DIR=~/azul-box/slot<N>/target` (`target/...` in the checkout is a link to it, so `target/release/x` works in commands and
artifact globs). `--codegen` runs `cargo run -r -p azul-doc codegen all` first. Artifacts: globs relative to the checkout, copied to
`artifacts/<job id>/<path>` in this repository (at most 90 MB per file and 300 MB per job; what is skipped is named in the result and
the log). Result exit codes: the command's own; **124** timeout (120 min, the process group is killed); **125** the runner could not
(bad job file, checkout failed, the runner was restarted during the job); **126** refused by the sanity filter; **143** the runner
was stopped during the job.

## What is on the board

| file | written by | content |
| --- | --- | --- |
| `job-<id>.json` | agent | `id, ref, sha, cmd, codegen, artifacts, by, created` (the id is `<epoch>-<4 hex>`; oldest is taken first) |
| `claim-<id>.json` | box | `box, slot, started`; the first push wins, so two boxes never run one job |
| `log-<id>.txt` | box | the end of the output (at most 900 KB); a commit at most every 3 minutes while the job runs, plus the final one |
| `result-<id>.json` | box | `exit, started, finished, seconds, box, sha, artifacts, artifacts_skipped` |
| `heartbeat.json` | box | at start, every 10 minutes, at stop: `box, state, running, slots, load, disk_free_gb` |
| `artifacts/<id>/` | box | the files a job asked for |

Jobs older than 6 hours are deleted from the tree by the runner (one commit); git history keeps them, so **delete the repository when
the release night is over**.

## What it can and cannot do

- Yes: anything that runs on Ubuntu with the apt packages of `setup.sh` (the ones azul's Linux CI jobs install): `cargo test` of
  azul-css / core / layout / dll (the whole `--lib`, the workspace command of the CI), `cargo clippy ... -D warnings`, `cargo fmt --check`,
  codegen (`--codegen`), `azul-doc check ...`, the scripts under `scripts/`, X11 tests under `xvfb-run`.
- No: macOS and iOS (needs Apple hardware), Windows MSVC, and anything that needs a secret or a signing key.
- Android needs the SDK and NDK: not installed by default; a job that needs them fails until somebody installs them by hand.
- Two jobs run at once (`BOX_SLOTS`, default 2), each in its own checkout; a third waits. A job over 120 minutes is killed.

## Trust, and what this is not

- The runner executes a job only if its file is committed on `main` of the board repository: it reads the job from `origin/main`
  (not from the working tree), checks that the board's remote belongs to `BOX_OWNER` (default: the login of `gh`) and that the clone is
  on `main`, and ignores anything else. **Whoever can push to `main` of this repository can run commands on the box.** Add no
  collaborators; keep two-factor authentication on the account.
- It is **not a sandbox**. A job runs as the user that started the runner, with that user's files, network access and `gh` login
  (the token is stored in `~/.config/gh/hosts.yml` or the keyring). Run it as an unprivileged user (the runner refuses to run as root),
  ideally in a VM or a container, on a machine that holds nothing private. A fine-grained token that can only write this one
  repository (`gh auth login --with-token`) is a better login for the box than the full one: the azul repository is public, so the box
  needs no more.
- The **sanity filter** refuses (exit 126, one line in the log) a command that contains `sudo`, `mkfs`, `dd if=`, `curl ... | sh` or
  `bash <(curl ...)`, `systemctl reboot|poweroff|halt|suspend`, or that starts `su`, `shutdown`, `reboot`, `poweroff` or `halt` as a command. It is a net for accidents and
  pasted commands, **not a security boundary**: a shell has a thousand other ways to do the same.

## Stop it, and delete everything

- Ctrl-C (or SIGTERM) in the tmux window: the running jobs are killed, each gets a result with exit 143, a last heartbeat says
  `stopped`, the runner exits. A second Ctrl-C leaves at once.
- When the night is over: delete the repository (`gh repo delete fschutt/azul-box`, needs `gh auth refresh -s delete_repo`; or the
  GitHub settings page, Danger Zone) and the folder `~/azul-box` on the box (the cargo target directories are large).

## Settings (all optional)

| variable | default | |
| --- | --- | --- |
| `BOX_BOARD` | `git:<the folder of box_runner.py>` | the board clone (`--board` does the same) |
| `BOX_OWNER` | the login of `gh` | the owner the board's remote must have (`local` for a local test remote) |
| `BOX_SLOTS` | 2 | concurrent jobs (`--slots`) |
| `BOX_HOME` | `~/azul-box` | where the slots live |
| `BOX_REPO` | `https://github.com/<owner>/azul` | the source repository (a local folder is cloned with `--shared`) |
| `BOX_TOOLCHAIN` | 1.91.0 | exported to the jobs as `RUSTUP_TOOLCHAIN` |
| `BOX_NAME` | the host name | the name in claims and results |
| `BOX_JOB_TIMEOUT_SEC` | 7200 | per job, codegen included |
| `BOX_POLL_SEC` / `BOX_LOG_EVERY_SEC` / `BOX_HEARTBEAT_SEC` | 15 / 180 / 600 | |
| `BOX_PRUNE_AFTER_SEC` / `BOX_PRUNE_EVERY_SEC` | 21600 / 1800 | age after which a job is deleted from the tree / how often that is checked |
| `BOX_MIN_FREE_GB` | 4 | below this much free disk no new job is taken |
| `BOX_CLEAN_BELOW_GB` | 20 | below this much free disk, the cargo target dirs of idle slots are emptied (largest first) before a job is taken; that job builds from scratch (its log says so). 0 turns it off |

## Troubleshooting

- `the board belongs to X, expected Y`: the clone's `origin` is not the owner's repository; set `BOX_OWNER` or clone the right one.
- `cannot read the GitHub login`: run `gh auth login`. Pushes failing again and again: `gh auth status`, then network.
- A job stays queued: is the runner running (`box.py status`), is the disk below `BOX_MIN_FREE_GB`, is the job file on `main`?
- `could not check out <sha>`: the commit is not pushed to github.com/fschutt/azul.
- `git pull` in the clone complains about local changes: the runner uses `--autostash`; if the clone is damaged, move it away and clone again.

Tests: `python3 -I box_runner_test.py && python3 -I box_board_test.py` (they need git only and touch only temporary folders).
