#!/usr/bin/env bash
# muse-sdk installer: the SDK + CLI, via uv. Installs uv if missing,
# then muse-sdk, verifies it runs, and offers the guided login.
# macOS, Linux, WSL, and Git Bash on Windows (hands off to install.ps1):
#   curl -fsSL https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.sh | bash
# Windows PowerShell:
#   irm https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.ps1 | iex
# Set MUSE_SDK_NO_LOGIN=1 to skip the login step (CI, repairs, upgrades).
set -u

REPO_URL="${MUSE_SDK_REPO:-https://github.com/blhsing/muse-sdk.git}"
RAW_URL="${MUSE_SDK_RAW:-https://raw.githubusercontent.com/blhsing/muse-sdk/main}"
PACKAGE="${MUSE_SDK_PACKAGE:-git+$REPO_URL}"
BIN_NAME="muse-sdk"

fail() { echo "install failed: $1" >&2; exit 1; }

case "$(uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*)
    command -v powershell.exe >/dev/null || fail "powershell.exe not found"
    src="${BASH_SOURCE[0]:-}"
    tmp=""
    if [ -n "$src" ] && [ -f "$(dirname "$src")/install.ps1" ]; then
      ps1="$(dirname "$src")/install.ps1"
    else
      tmp="$(mktemp -d)" || fail "could not create a temporary directory"
      ps1="$tmp/install.ps1"
      curl -fsSL "$RAW_URL/install.ps1" -o "$ps1" || { rm -rf "$tmp"; fail "could not download install.ps1"; }
    fi
    echo "Windows detected; running install.ps1 in PowerShell"
    MUSE_SDK_NO_LOGIN="${MUSE_SDK_NO_LOGIN:-}" powershell.exe -NoProfile \
      -ExecutionPolicy Bypass -File "$(cygpath -w "$ps1" 2>/dev/null || echo "$ps1")"
    code=$?
    [ -n "$tmp" ] && rm -rf "$tmp"
    exit "$code"
    ;;
esac

command -v curl >/dev/null || fail "curl not found; install curl with your package manager and rerun"

command -v uv >/dev/null || [ ! -x "$HOME/.local/bin/uv" ] || export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null; then
  echo "installing uv..."
  curl -fsSL https://astral.sh/uv/install.sh | sh || fail "uv install failed"
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v uv >/dev/null || fail "uv not found after install"
echo "uv: $(uv --version 2>/dev/null)"

echo "installing $BIN_NAME..."
uv tool install --upgrade "$PACKAGE" || fail "uv tool install failed"

BIN_DIR="$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")"
[ -d "$BIN_DIR" ] && BIN_DIR="$(cd "$BIN_DIR" && pwd)"
MUSE="$BIN_DIR/$BIN_NAME"
version="$("$MUSE" --version 2>/dev/null)" || fail "$MUSE does not run"
echo "$BIN_NAME: $version"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "note: $BIN_DIR is not on your PATH; add it or run $MUSE directly" ;;
esac

if [ "${MUSE_SDK_NO_LOGIN:-}" = "1" ] || [ ! -t 0 ]; then
  echo "done. Next: $BIN_NAME auth login"
  exit 0
fi

echo
echo "Now let's log in to muse.ai (a dedicated Chrome window will open;"
echo "if Firefox already has your muse.ai login, that is used instead)."
"$MUSE" auth login || fail "login did not complete; rerun: $BIN_NAME auth login"
echo
echo "done. Try: $BIN_NAME status"
