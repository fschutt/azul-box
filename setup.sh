#!/usr/bin/env bash
# setup.sh: prepare a Debian / Ubuntu machine as the azul box. Asks nothing, prints what it does, safe to run again.
#
#   1. apt packages: what the Linux jobs of the azul CI install (layout / dll tests, clippy, the builds), plus a C toolchain,
#      python3, git, curl, tmux             (the only step that uses sudo)
#   2. the GitHub CLI (`gh`), from cli.github.com when it is not installed yet
#   3. rustup with the toolchain of the jobs (1.91.0) + clippy + rustfmt, in your home directory
#   4. the folders ~/azul-box/slot1 .. slotN (one checkout and one cargo target directory per slot)
#   5. a check that `gh` is logged in (it tells you to run `gh auth login` if not)
#
# Run it as the ordinary user that will run box_runner.py, NOT as root. BOX_SLOTS (2), BOX_HOME (~/azul-box) and
# BOX_TOOLCHAIN (1.91.0) can be set in the environment.
set -euo pipefail

SLOTS="${BOX_SLOTS:-2}"
BOX_HOME_DIR="${BOX_HOME:-$HOME/azul-box}"
TOOLCHAIN="${BOX_TOOLCHAIN:-1.91.0}"

say() { printf '\n== %s\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
  echo "setup.sh: run it as an ordinary user (it calls sudo for apt itself); the runner refuses to run as root" >&2
  exit 2
fi
if ! command -v apt-get >/dev/null 2>&1; then
  echo "setup.sh: no apt-get here: this script is for Debian / Ubuntu. Install the packages named in it by hand." >&2
  exit 2
fi
if ! command -v sudo >/dev/null 2>&1; then
  echo "setup.sh: sudo is needed for apt (install packages as root once, or install sudo)" >&2
  exit 2
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
  echo "setup.sh: python3 >= 3.8 is needed (it is installed below if missing; run this script again if this was the first run)" >&2
fi

say "1/5 apt packages (sudo): build tools, the libraries and fonts of the azul CI jobs, git, python3, tmux"
sudo apt-get update -qq || true
# build-essential pkg-config cmake clang      the C / C++ toolchain the -sys crates and the C examples need
# libv4l-dev                                  CI: dll tests, double-drop, FFI safety, builds
# libgl1-mesa-dev libx11-dev libxext-dev xvfb CI: the builds, the e2e jobs (xvfb: a virtual display), export-code e2e
# gdb lldb                                    CI: the native e2e (gdb) and FFI safety (lldb) jobs
# fonts-*                                     CI: test_lib (fonts-liberation, fonts-dejavu-core), test_heavy / reftests (fonts-noto-*);
#                                             AZ_REQUIRE_TEST_FONTS=1 makes a missing font a failure, not a skip
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y \
  build-essential pkg-config cmake clang git curl ca-certificates python3 tmux \
  libv4l-dev libgl1-mesa-dev libx11-dev libxext-dev xvfb gdb lldb \
  fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-mono

say "2/5 GitHub CLI"
if command -v gh >/dev/null 2>&1; then
  echo "gh is installed: $(gh --version | head -n 1)"
else
  echo "installing gh from the official apt repository (cli.github.com)"
  if sudo mkdir -p -m 755 /etc/apt/keyrings \
     && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null \
     && sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
     && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null \
     && sudo apt-get update -qq \
     && sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y gh; then
    :
  else
    echo "the official repository did not work; trying the distribution's gh package"
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y gh
  fi
fi

say "3/5 rust $TOOLCHAIN (rustup, clippy, rustfmt) in $HOME/.cargo"
export PATH="$HOME/.cargo/bin:$PATH"
if ! command -v rustup >/dev/null 2>&1; then
  echo "installing rustup (no default toolchain yet)"
  curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain none
fi
rustup toolchain install "$TOOLCHAIN" --profile minimal -c clippy -c rustfmt
rustup default "$TOOLCHAIN"
echo "$(rustc --version), $(cargo clippy --version), $(rustfmt --version)"
if ! grep -qs '\.cargo/bin' "$HOME/.profile" "$HOME/.bashrc" 2>/dev/null; then
  echo "note: ~/.cargo/bin is not on your PATH in new shells; the runner adds it for its jobs itself"
fi

say "4/5 folders under $BOX_HOME_DIR"
for n in $(seq 1 "$SLOTS"); do
  mkdir -p "$BOX_HOME_DIR/slot$n"
  echo "$BOX_HOME_DIR/slot$n  (the checkout src/ and the cargo target/ appear here at the first job)"
done
avail_gb="$(df -BG --output=avail "$HOME" | tail -n 1 | tr -dc '0-9')"
if [ -n "$avail_gb" ] && [ "$avail_gb" -lt 40 ]; then
  echo "WARNING: only ${avail_gb} GB free in $HOME: a warm azul target directory is 10-25 GB per slot; use BOX_SLOTS=1 or free some space"
fi

say "5/5 GitHub login"
if gh auth status >/dev/null 2>&1; then
  echo "gh is logged in as: $(gh api user --jq .login)"
  echo
  echo "Ready. Start the runner (in tmux):   python3 box_runner.py"
else
  echo "gh is NOT logged in. Run:   gh auth login"
  echo "  (GitHub.com, HTTPS, 'Login with a web browser' or paste a token; the runner pushes with this login)"
  echo "then start the runner (in tmux):   python3 box_runner.py"
fi
