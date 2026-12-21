#!/usr/bin/env bash
# NumberFinder - One-line installer and runner for a VPS folder.
#
# Run from inside your folder that holds databases and archives (.zip, .rar, .7z...):
#   cd /path/to/your-data-folder
#   curl -fsSL https://raw.githubusercontent.com/navidhaghpanah/-numberfinder/main/install.sh -o /tmp/install_numberfinder.sh && bash /tmp/install_numberfinder.sh
#
# Design:
# - All archives are extracted DIRECTLY INTO YOUR DATA FOLDER, and the bot searches
#   for data right there (DB_DIR is set to that folder).
# - Code, Python virtual environment, .env and index files go into a working app
#   directory. If your data folder's filesystem is mounted "noexec" (cannot run
#   programs - causes "Operation not permitted" on .venv/bin/python), the script
#   automatically detects this and puts ONLY the program/Python in an executable
#   directory, while your databases, archives and extracted files stay in your folder.
# - Works WITHOUT root too: if system package install is not permitted, it downloads
#   a static portable 7zz tool (handles .rar, multi-part .part1.rar and .7z) into a
#   working tools folder and finds it automatically.
# - Interactive terminals are asked for BOT_TOKEN, ADMIN_IDS, allowed users and
#   archive passwords during installation, then the bot starts automatically.
# - All logs and messages are plain English (LTR, ASCII).

set -euo pipefail

REPO_BRANCH="${REPO_BRANCH:-main}"
REPO_TARBALL="${REPO_TARBALL:-https://codeload.github.com/navidhaghpanah/-numberfinder/tar.gz/refs/heads/${REPO_BRANCH}}"
REPO_ARCHIVE_URL="https://github.com/navidhaghpanah/-numberfinder/archive/refs/heads/${REPO_BRANCH}.tar.gz"
START_BOT="${START_BOT:-1}"
NON_INTERACTIVE="${NON_INTERACTIVE:-0}"
VENV_TIMEOUT_SECS="${NF_VENV_TIMEOUT_SECS:-15}"

WANT_SERVICE=0
TARGET_DIR_ARG=""
CODE_DIR_ARG="${CODE_DIR_OVERRIDE:-}"

while [ $# -gt 0 ]; do
  case "$1" in
    --service)
      WANT_SERVICE=1
      shift
      ;;
    --no-start)
      START_BOT=0
      shift
      ;;
    --non-interactive)
      NON_INTERACTIVE=1
      shift
      ;;
    --dir)
      if [ $# -ge 2 ]; then
        TARGET_DIR_ARG="$2"
        shift 2
      else
        shift
      fi
      ;;
    --code-dir)
      if [ $# -ge 2 ]; then
        CODE_DIR_ARG="$2"
        shift 2
      else
        shift
      fi
      ;;
    -h|--help)
      printf '%s\n' "Usage: bash install.sh [--dir /path/to/data] [--code-dir /path/for/program] [--service] [--no-start] [--non-interactive]"
      printf '%s\n' "Data folder defaults to the current directory. All output and prompts are in English."
      printf '%s\n' "Interactive terminals are asked for BOT_TOKEN, ADMIN_IDS, allowed users and archive passwords."
      printf '%s\n' "Use --non-interactive (or NON_INTERACTIVE=1) to skip questions and use env vars / existing .env."
      printf '%s\n' "Example: BOT_TOKEN=123456789:dummy_test_token_not_a_secret ADMIN_IDS=123456 bash install.sh --non-interactive"
      exit 0
      ;;
    *)
      if [ -z "$TARGET_DIR_ARG" ]; then
        TARGET_DIR_ARG="$1"
      fi
      shift
      ;;
  esac
done

DATA_DIR="${TARGET_DIR_ARG:-${BOT_DIR:-$(pwd -P)}}"
if ! mkdir -p "$DATA_DIR" 2>/dev/null; then
  printf '[ERROR] Cannot create or access data folder: %s\n' "$DATA_DIR" >&2
  exit 1
fi
DATA_DIR="$(cd "$DATA_DIR" && pwd -P)"

printf '%s\n' "=================================================================="
printf '%s\n' "  NumberFinder - Install and Run"
printf '  Data folder (extract here, bot searches here): %s\n' "$DATA_DIR"
printf '%s\n' "=================================================================="

# Non-interactive sudo (never hangs asking for a password).
SUDO=()
if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  SUDO=(sudo -n)
fi

HAS_TIMEOUT_K=0
if command -v timeout >/dev/null 2>&1 && timeout -k 1 1 true >/dev/null 2>&1; then
  HAS_TIMEOUT_K=1
fi

# Run a real command (not a bash function) with a hard time limit. Never hangs forever.
run_timeout() {
  local secs="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    if [ "$HAS_TIMEOUT_K" -eq 1 ]; then
      # -k 2 sends SIGKILL 2s after SIGTERM so stuck processes are killed reliably.
      timeout -k 2 "$secs" "$@"
    else
      timeout "$secs" "$@"
    fi
  else
    python3 -c 'import os, signal, subprocess, sys
secs = float(sys.argv[1])
p = subprocess.Popen(sys.argv[2:], start_new_session=True)
try:
    sys.exit(p.wait(timeout=secs))
except subprocess.TimeoutExpired:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except Exception:
        pass
    sys.exit(124)' "$secs" "$@"
  fi
}

# Prefix for apt commands: works as external args to `timeout` (bash functions do not!).
APT_PREFIX=()
if [ "${#SUDO[@]}" -gt 0 ]; then
  APT_PREFIX=(sudo -n)
fi
APT_ENV=(env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none APT_LISTBUGS_FRONTEND=none)
APT_OPTS=(-y --no-install-recommends -o DPkg::Lock::Timeout=15)

printf '\n%s\n' "[1/5] Checking system tools and Python packages..."
if [ "$(id -u)" -eq 0 ] || [ "${#SUDO[@]}" -gt 0 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    printf '%s\n' "  Trying apt-get (bounded to 45s max; skips apt completely if mirrors are unreachable)..."
    APT_OK=1
    if ! run_timeout 45 "${APT_PREFIX[@]}" "${APT_ENV[@]}" apt-get -o DPkg::Lock::Timeout=15 update </dev/null >/dev/null 2>&1; then
      printf '%s\n' "  WARN: apt-get update did not succeed - skipping remaining apt installs (continuing)."
      APT_OK=0
    fi
    if [ "$APT_OK" -eq 1 ]; then
      if ! run_timeout 60 "${APT_PREFIX[@]}" "${APT_ENV[@]}" apt-get "${APT_OPTS[@]}" install python3 python3-venv python3-pip curl ca-certificates tar gzip bzip2 xz-utils </dev/null >/dev/null 2>&1; then
        printf '%s\n' "  WARN: Python system packages could not be installed via apt (continuing with local setup)."
        APT_OK=0
      fi
    fi
    if [ "$APT_OK" -eq 1 ]; then
      run_timeout 30 "${APT_PREFIX[@]}" "${APT_ENV[@]}" apt-get "${APT_OPTS[@]}" install unzip libarchive-tools unrar p7zip-full </dev/null >/dev/null 2>&1 || true
    fi
  elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
    PM="yum"
    if command -v dnf >/dev/null 2>&1; then PM="dnf"; fi
    run_timeout 60 "${APT_PREFIX[@]}" "${APT_ENV[@]}" "$PM" install -y python3 python3-pip python3-devel tar xz bzip2 gzip unzip </dev/null >/dev/null 2>&1 || \
      printf '%s\n' "  WARN: Package manager install failed (continuing)."
  elif command -v apk >/dev/null 2>&1; then
    run_timeout 60 "${APT_PREFIX[@]}" "${APT_ENV[@]}" apk add python3 py3-pip tar xz bzip2 gzip curl unzip </dev/null >/dev/null 2>&1 || true
  fi
else
  printf '%s\n' "  INFO: Running as non-root without passwordless sudo; will install portable tools locally (no root needed)."
fi

if ! command -v python3 >/dev/null 2>&1; then
  printf '[ERROR] python3 is not installed. Please install Python 3 (3.10+ recommended) and run again.\n' >&2
  exit 1
fi

# Check via /proc/self/mountinfo whether this path lives on a "noexec" mount.
is_noexec_mount() {
  run_timeout 5 python3 - "$1" <<'PYEOF'
import os
import sys

target = os.path.realpath(sys.argv[1])
best_len = -1
opts = ""
try:
    with open("/proc/self/mountinfo") as fh:
        for line in fh:
            f = line.split()
            if len(f) < 6:
                continue
            mp = f[4].replace("\\040", " ")
            if (target == mp or target.startswith(mp.rstrip("/") + "/")) and len(mp) > best_len:
                best_len = len(mp)
                opts = f[5]
except Exception:
    pass
sys.exit(0 if "noexec" in opts.split(",") else 1)
PYEOF
}

# Clean leftover broken .venv from a previous failed attempt (bounded so slow FS cannot stall us).
BROKEN_VENV="$DATA_DIR/.numberfinder/.venv"
if [ -d "$BROKEN_VENV" ] && ! run_timeout 3 "$BROKEN_VENV/bin/python" -c "import sys" >/dev/null 2>&1; then
  printf '  Cleaning up broken leftover virtual environment from a previous run...\n'
  run_timeout 15 rm -rf "$BROKEN_VENV" >/dev/null 2>&1 || true
fi

# Check that a directory can BOTH execute .venv/bin/python AND load .so extensions placed in it.
# Uses --without-pip (very fast, no ensurepip subprocesses) and hard timeouts on every step.
# Never runs long tasks silently on slow/FUSE/noexec filesystems.
try_make_venv() {
  local target="$1"
  if is_noexec_mount "$target"; then
    printf '    Mount is marked noexec - skipping immediately.\n'
    return 1
  fi
  if ! run_timeout 5 mkdir -p "$target" </dev/null >/dev/null 2>&1; then
    return 1
  fi
  if [ ! -w "$target" ]; then
    return 1
  fi

  # Reuse an existing .venv only if both its python and a .so stored inside $target run.
  if [ -e "$target/.venv/bin/python" ] && probe_venv_python "$target/.venv" "$target"; then
    return 0
  fi

  local vflags attempt=0
  for vflags in "--without-pip" "--copies --without-pip"; do
    attempt=$((attempt + 1))
    printf '    Creating Python environment (attempt %d, max %ss)...\n' "$attempt" "$VENV_TIMEOUT_SECS"
    if ! run_timeout 15 rm -rf "$target/.venv" </dev/null >/dev/null 2>&1; then
      printf '    Old .venv could not be removed quickly (slow filesystem) - trying fresh path.\n'
      return 1
    fi
    if run_timeout "$VENV_TIMEOUT_SECS" python3 -m venv $vflags "$target/.venv" </dev/null >/dev/null 2>&1; then
      if probe_venv_python "$target/.venv" "$target"; then
        return 0
      fi
    fi
  done

  run_timeout 10 rm -rf "$target/.venv" </dev/null >/dev/null 2>&1 || true
  return 1
}

probe_venv_python() {
  local venv_path="$1"
  local pybin="$venv_path/bin/python"
  run_timeout 15 python3 - "$pybin" "$venv_path" <<'PYEOF'
import os
import pathlib
import shutil
import subprocess
import sys
import sysconfig
import tempfile

pybin, venv_dir = sys.argv[1], sys.argv[2]
try:
    r = subprocess.run(
        [pybin, "-c", "import sys, ssl, sqlite3"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    if r.returncode != 0:
        sys.exit(1)
except Exception:
    sys.exit(1)

# Copy a tiny standard-library .so module into the candidate dir and load it from there via PYTHONPATH.
# (Note: .venv/bin/python is often a symlink to /usr/bin/python3 which CAN run on a noexec mount,
# while .so libraries inside .venv/site-packages on that mount still fail to load!)
stdlib_dir = pathlib.Path(sysconfig.get_path("stdlib")) / "lib-dynload"
suf = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
cands = sorted(stdlib_dir.glob("*" + suf)) or sorted(stdlib_dir.glob("*.so"))
if not cands:
    sys.exit(0)

chosen = cands[0]
for name in ("_csv", "_json", "_contextvars"):
    match = [c for c in cands if c.name.split(".")[0] == name]
    if match:
        chosen = match[0]
        break

so_file = chosen
mod_name = so_file.name.split(".")[0]
tmp_probe = tempfile.mkdtemp(prefix=".so_probe_", dir=venv_dir)
try:
    shutil.copy2(so_file, os.path.join(tmp_probe, so_file.name))
    env = dict(os.environ, PYTHONPATH=tmp_probe)
    code = (
        "import importlib.util as u, sys\n"
        f"m = u.find_spec({mod_name!r})\n"
        "assert m and m.origin and m.origin.startswith(sys.argv[1]), (m.origin if m else None)\n"
        f"__import__({mod_name!r})\n"
    )
    r2 = subprocess.run(
        [pybin, "-c", code, tmp_probe],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    sys.exit(0 if r2.returncode == 0 else 1)
except Exception:
    sys.exit(1)
finally:
    shutil.rmtree(tmp_probe, ignore_errors=True)
PYEOF
}

CANDIDATES=()
if [ -n "$CODE_DIR_ARG" ]; then
  CANDIDATES+=("$CODE_DIR_ARG")
else
  CANDIDATES+=("$DATA_DIR/.numberfinder")
  if [ "$(id -u)" -eq 0 ] || [ "${#SUDO[@]}" -gt 0 ]; then
    CANDIDATES+=("/opt/numberfinder")
  fi
  if [ -n "${HOME:-}" ]; then
    CANDIDATES+=("$HOME/.local/share/numberfinder")
  fi
  CANDIDATES+=("/var/tmp/numberfinder-${UID:-$(id -u)}" "/tmp/numberfinder-${UID:-$(id -u)}")
fi

CODE_DIR=""
for cand in "${CANDIDATES[@]}"; do
  if [ -z "$cand" ]; then
    continue
  fi
  # Make /opt/numberfinder owned by current user when we have non-interactive sudo/root.
  case "$cand" in
    /opt/*)
      if [ ! -w "$cand" ] && [ "${#SUDO[@]}" -gt 0 ]; then
        run_timeout 5 "${SUDO[@]}" mkdir -p "$cand" >/dev/null 2>&1 || true
        run_timeout 5 "${SUDO[@]}" chown -R "$(id -u):$(id -g)" "$cand" >/dev/null 2>&1 || true
      fi
      ;;
  esac
  printf '  Testing program location: %s ...\n' "$cand"
  if try_make_venv "$cand"; then
    CODE_DIR="$(cd "$cand" && pwd -P)"
    printf '  OK: Python can run here (%s).\n' "$CODE_DIR"
    break
  else
    printf '  Cannot run Python in %s (noexec/restricted filesystem - skipping).\n' "$cand"
    run_timeout 5 rmdir "$cand" >/dev/null 2>&1 || true
  fi
done

if [ -z "$CODE_DIR" ]; then
  printf '[ERROR] Could not find a directory on this machine where Python can run.\n' >&2
  printf 'All usual paths may be mounted "noexec". Please ask an admin to allow exec on /var/tmp or pass --code-dir PATH.\n' >&2
  exit 1
fi

VENV_DIR="$CODE_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"

if [ "$CODE_DIR" != "$DATA_DIR/.numberfinder" ] && [ "$CODE_DIR" != "$DATA_DIR" ]; then
  printf '%s\n' "  INFO: Your data folder cannot run programs (mounted noexec or restricted)."
  printf '        Program and Python environment will live in: %s\n' "$CODE_DIR"
  printf '        Your databases and extracted files stay in:     %s\n' "$DATA_DIR"
fi

# Carry over .env if a previous run had already created it in DATA_DIR/.numberfinder.
if [ ! -f "$CODE_DIR/.env" ] && [ -f "$DATA_DIR/.numberfinder/.env" ] && [ "$CODE_DIR" != "$DATA_DIR/.numberfinder" ]; then
  cp -p "$DATA_DIR/.numberfinder/.env" "$CODE_DIR/.env" 2>/dev/null || true
  chmod 600 "$CODE_DIR/.env" 2>/dev/null || true
fi

printf '\n%s\n' "[2/5] Installing NumberFinder code into $CODE_DIR ..."
TMP_DL="$(mktemp -d "$CODE_DIR/.download.XXXXXX")"
DL_OK=0
if [ -f "$REPO_TARBALL" ]; then
  cp "$REPO_TARBALL" "$TMP_DL/repo.tar.gz"
elif command -v curl >/dev/null 2>&1; then
  curl -fsSL --connect-timeout 15 --max-time 120 "$REPO_TARBALL" -o "$TMP_DL/repo.tar.gz" 2>/dev/null || \
    curl -fsSL --connect-timeout 15 --max-time 120 "$REPO_ARCHIVE_URL" -o "$TMP_DL/repo.tar.gz" 2>/dev/null || true
fi
if [ -f "$TMP_DL/repo.tar.gz" ] && tar -xzf "$TMP_DL/repo.tar.gz" -C "$TMP_DL" 2>/dev/null; then
  SRC_SUB="$(find "$TMP_DL" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [ -n "$SRC_SUB" ] && [ -f "$SRC_SUB/bot.py" ] && [ -f "$SRC_SUB/extract_data.py" ]; then
    # Copy code only; .env is never in the archive so existing settings are preserved.
    cp -rf "$SRC_SUB"/. "$CODE_DIR"/
    DL_OK=1
  fi
fi
rm -rf "$TMP_DL"

if [ "$DL_OK" -ne 1 ]; then
  if [ ! -f "$CODE_DIR/bot.py" ]; then
    printf '[ERROR] Could not download project code from GitHub. Check internet access to codeload.github.com.\n' >&2
    exit 1
  else
    printf 'WARN: Could not download the latest code; continuing with existing files in %s\n' "$CODE_DIR"
  fi
fi

# Make sure `pip` works inside .venv even when `python3-venv` / `ensurepip` is missing (apt failed).
printf '%s\n' "  Checking pip in virtual environment..."
run_timeout 30 "$VENV_PY" -m ensurepip --upgrade </dev/null >/dev/null 2>&1 || true

PIP_BOOTSTRAP_TRIED=0
venv_pip() {
  if run_timeout 15 "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    run_timeout 600 "$VENV_PY" -m pip "$@" --timeout 30 --retries 2 --progress-bar off </dev/null
    return $?
  fi
  local sys_pip_dir
  sys_pip_dir="$(run_timeout 10 python3 -c "import os, pip; print(os.path.dirname(os.path.dirname(os.path.abspath(pip.__file__))))" 2>/dev/null || true)"
  if [ -n "$sys_pip_dir" ] && [ -d "$sys_pip_dir" ] && \
     run_timeout 10 env "PYTHONPATH=$sys_pip_dir" "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    run_timeout 600 env "PYTHONPATH=$sys_pip_dir${PYTHONPATH:+:$PYTHONPATH}" "$VENV_PY" -m pip "$@" --timeout 30 --retries 2 --progress-bar off </dev/null
    return $?
  fi
  # No ensurepip and no system pip: bootstrap pip from official get-pip.py (once).
  if [ "$PIP_BOOTSTRAP_TRIED" -eq 0 ]; then
    PIP_BOOTSTRAP_TRIED=1
    printf '%s\n' "  System pip is missing too - downloading official get-pip.py (HTTPS, max 50s)..."
    if command -v curl >/dev/null 2>&1; then
      rm -f "$CODE_DIR/get-pip.py" >/dev/null 2>&1 || true
      run_timeout 30 curl -fsSL --connect-timeout 10 --max-time 25 https://raw.githubusercontent.com/pypa/get-pip/main/public/get-pip.py -o "$CODE_DIR/get-pip.py" </dev/null 2>/dev/null || \
        run_timeout 30 curl -fsSL --connect-timeout 10 --max-time 25 https://bootstrap.pypa.io/get-pip.py -o "$CODE_DIR/get-pip.py" </dev/null 2>/dev/null || true
      if [ -s "$CODE_DIR/get-pip.py" ]; then
        printf '%s\n' "  Running get-pip.py to install pip inside the virtual environment..."
        run_timeout 90 "$VENV_PY" "$CODE_DIR/get-pip.py" --timeout 30 </dev/null || \
          printf 'WARN: get-pip.py could not download pip (check connection to pypi.org).\n' >&2
      fi
      rm -f "$CODE_DIR/get-pip.py" >/dev/null 2>&1 || true
    fi
  fi
  run_timeout 600 "$VENV_PY" -m pip "$@" --timeout 30 --retries 2 --progress-bar off </dev/null
}

printf '%s\n' "  Installing Python packages from PyPI (this normally takes 30-120s, progress is shown below)..."
if ! venv_pip install -r "$CODE_DIR/requirements.txt"; then
  printf 'WARN: First pip attempt failed. Trying one more time (any error lines will be shown below)...\n' >&2
  venv_pip install -r "$CODE_DIR/requirements.txt"
fi

# Portable archive tools (no root needed) placed in $CODE_DIR/tools (executable filesystem!).
# Static 7zz handles .7z, .7z.001 split archives AND .rar (incl. RAR5 and passwords).
LOCAL_TOOLS_DIR="$CODE_DIR/tools"
export NF_TOOLS_DIR="$LOCAL_TOOLS_DIR"
export PATH="$LOCAL_TOOLS_DIR/bin:$LOCAL_TOOLS_DIR/usr/bin:$LOCAL_TOOLS_DIR/usr/local/bin:$PATH"

# True if binary exists and can actually be executed on this mount/OS.
can_exec_bin() {
  run_timeout 15 python3 - "$1" <<'PYEOF'
import subprocess
import sys

try:
    r = subprocess.run(
        [sys.argv[1]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
    )
except Exception:
    sys.exit(1)
sys.exit(0 if r.returncode not in (126, 127) else 1)
PYEOF
}

have_rar_tool() {
  command -v unrar >/dev/null 2>&1 || \
  command -v unar >/dev/null 2>&1 || \
  { command -v 7zz >/dev/null 2>&1 && can_exec_bin "$(command -v 7zz)"; } || \
  { [ -x "$LOCAL_TOOLS_DIR/bin/7zz" ] && can_exec_bin "$LOCAL_TOOLS_DIR/bin/7zz"; }
}

if have_rar_tool; then
  printf '  OK: Archive extraction tool available (%s).\n' "$(command -v unrar || command -v 7zz || printf '%s' "$LOCAL_TOOLS_DIR/bin/7zz")"
else
  printf '%s\n' "  Installing portable RAR/7z tool locally (no root, works on noexec data mounts)..."
  mkdir -p "$LOCAL_TOOLS_DIR/bin"
  TMP_TOOLS="$(mktemp -d "$CODE_DIR/.tooldl.XXXXXX")"
  GOT_TOOL=0

  # 1) Official 7-Zip tar.xz for this CPU (small download) from GitHub / 7-zip.org over HTTPS.
  M_ARCH="$(uname -m 2>/dev/null || echo x86_64)"
  SEVEN_ARCH="x64"
  case "$M_ARCH" in
    x86_64|amd64) SEVEN_ARCH="x64" ;;
    aarch64|arm64) SEVEN_ARCH="arm64" ;;
    i386|i686|i586) SEVEN_ARCH="x86" ;;
    arm*|armhf) SEVEN_ARCH="arm" ;;
  esac

  if [ "$SEVEN_ARCH" = "x64" ] || [ "$SEVEN_ARCH" = "arm64" ] || [ "$SEVEN_ARCH" = "x86" ]; then
    OFFICIAL_7Z_VER="26.06"
    SEVEN_VER_DIGITS="2606"
    for URL_7Z in \
      "https://github.com/ip7z/7zip/releases/download/${OFFICIAL_7Z_VER}/7z${SEVEN_VER_DIGITS}-linux-${SEVEN_ARCH}.tar.xz" \
      "https://www.7-zip.org/a/7z${SEVEN_VER_DIGITS}-linux-${SEVEN_ARCH}.tar.xz"; do
      rm -f "$TMP_TOOLS/7z.tar.xz"
      if curl -fsSL --connect-timeout 8 --max-time 60 "$URL_7Z" -o "$TMP_TOOLS/7z.tar.xz" 2>/dev/null && [ -s "$TMP_TOOLS/7z.tar.xz" ]; then
        if "$VENV_PY" - "$TMP_TOOLS/7z.tar.xz" "$LOCAL_TOOLS_DIR/bin/7zz" <<'PYEOF'
import os
import shutil
import sys
import tarfile

src_tar, dst_bin = sys.argv[1], sys.argv[2]
with tarfile.open(src_tar, "r:xz") as tf:
    for m in tf.getmembers():
        if m.isfile() and os.path.basename(m.name) == "7zz":
            src = tf.extractfile(m)
            if src is None:
                continue
            with open(dst_bin, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(dst_bin, 0o755)
            sys.exit(0)
sys.exit(1)
PYEOF
        then
          if can_exec_bin "$LOCAL_TOOLS_DIR/bin/7zz"; then
            GOT_TOOL=1
            break
          else
            rm -f "$LOCAL_TOOLS_DIR/bin/7zz"
          fi
        fi
      fi
    done
  fi

  # 2) Static 7zzs from npm registry over HTTPS (zero shared-lib dependencies, all glibc/musl).
  if [ "$GOT_TOOL" -ne 1 ]; then
    NPM_ARCH="x64"
    case "$M_ARCH" in
      x86_64|amd64) NPM_ARCH="x64" ;;
      aarch64|arm64) NPM_ARCH="arm64" ;;
      armv7*|armv8*|arm) NPM_ARCH="arm" ;;
      i386|i686|i586) NPM_ARCH="ia32" ;;
    esac
    NOM_TGZ_URL="https://registry.npmjs.org/7zip-bin-full/-/7zip-bin-full-26.6.0.tgz"
    rm -f "$TMP_TOOLS/7zip-bin-full.tgz"
    if curl -fsSL --connect-timeout 8 --max-time 120 "$NOM_TGZ_URL" -o "$TMP_TOOLS/7zip-bin-full.tgz" 2>/dev/null && [ -s "$TMP_TOOLS/7zip-bin-full.tgz" ]; then
      if "$VENV_PY" - "$TMP_TOOLS/7zip-bin-full.tgz" "$LOCAL_TOOLS_DIR/bin/7zz" "package/linux/${NPM_ARCH}/7zzs" <<'PYEOF'
import os
import shutil
import sys
import tarfile

src_tar, dst_bin, member_want = sys.argv[1], sys.argv[2], sys.argv[3]
with tarfile.open(src_tar, "r|gz") as tf:
    for m in tf:
        if m.name == member_want and m.isfile():
            src = tf.extractfile(m)
            if src is None:
                continue
            with open(dst_bin, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(dst_bin, 0o755)
            sys.exit(0)
sys.exit(1)
PYEOF
      then
        if can_exec_bin "$LOCAL_TOOLS_DIR/bin/7zz"; then
          GOT_TOOL=1
        else
          rm -f "$LOCAL_TOOLS_DIR/bin/7zz"
        fi
      fi
    fi
  fi

  # Make `7z` available too so .7z.001 and tools looking for `7z` work.
  if [ -x "$LOCAL_TOOLS_DIR/bin/7zz" ]; then
    ln -sf "$LOCAL_TOOLS_DIR/bin/7zz" "$LOCAL_TOOLS_DIR/bin/7z" 2>/dev/null || cp -f "$LOCAL_TOOLS_DIR/bin/7zz" "$LOCAL_TOOLS_DIR/bin/7z"
    chmod 755 "$LOCAL_TOOLS_DIR/bin/7zz" "$LOCAL_TOOLS_DIR/bin/7z" 2>/dev/null || true
  fi

  rm -rf "$TMP_TOOLS"
  if [ "$GOT_TOOL" -eq 1 ]; then
    printf '  OK: Portable 7zz tool installed in %s/bin (handles .rar and .7z without root).\n' "$LOCAL_TOOLS_DIR"
  else
    printf '  WARN: Could not download portable 7z tool (network filter?). ZIP, 7Z and TAR still work out of the box.\n'
    printf '        For .rar files, ask someone with sudo to run: sudo apt-get update && sudo apt-get install -y unrar\n'
  fi
fi

printf '\n%s\n' "[3/5] Preparing configuration (.env) and collecting your settings..."
ENV_FILE="$CODE_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  cp "$CODE_DIR/.env.example" "$ENV_FILE"
fi
chmod 600 "$ENV_FILE" 2>/dev/null || true

"$VENV_PY" - "$ENV_FILE" "$DATA_DIR" "$CODE_DIR" <<'PYEOF'
import os
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
data_dir = sys.argv[2]
code_dir = sys.argv[3]

result = env_path.read_text(encoding="utf-8").splitlines()

def set_key(key: str, value: str) -> None:
    global result
    out = []
    replaced = False
    for line in result:
        if line.strip().startswith(f"{key}="):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    result = out

set_key("DB_DIR", data_dir)
set_key("DB_INDEX", str(Path(code_dir) / "localindex.db"))
set_key("BOT_DB", str(Path(code_dir) / "bot.db"))
set_key("AUTO_EXTRACT", "true")
set_key("NF_TOOLS_DIR", str(Path(code_dir) / "tools"))

for k in ("BOT_TOKEN", "ADMIN_IDS", "ALLOWED_USER_IDS", "ARCHIVE_PASSWORD", "ARCHIVE_PASSWORDS"):
    val = os.environ.get(k, "").strip()
    if val:
        set_key(k, val)

env_path.write_text("\n".join(result) + "\n", encoding="utf-8")
PYEOF

read_env_val() {
  "$VENV_PY" - "$ENV_FILE" "$1" <<'PYEOF'
import sys
from pathlib import Path

p, key = Path(sys.argv[1]), sys.argv[2]
try:
    from dotenv import dotenv_values

    val = dotenv_values(str(p)).get(key)
    print("" if val is None else val)
except Exception:
    val = ""
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith(f"{key}="):
            val = s.split("=", 1)[1].strip().strip("'\"")
    print(val)
PYEOF
}

write_env_key() {
  "$VENV_PY" - "$ENV_FILE" "$1" "$2" <<'PYEOF'
import sys
from pathlib import Path

p, key, val = Path(sys.argv[1]), sys.argv[2], sys.argv[3]

def quote_env(v: str) -> str:
    if not v:
        return ""
    if all(c.isalnum() or c in "_-.,:/+@" for c in v):
        return v
    esc = v.replace("\\", "\\\\").replace("'", "\\'")
    return "'" + esc + "'"

out = []
replaced = False
for l in p.read_text(encoding="utf-8").splitlines():
    s = l.strip()
    if s.startswith(f"{key}="):
        if not replaced:
            out.append(f"{key}={quote_env(val)}")
            replaced = True
    else:
        out.append(l)
if not replaced:
    out.append(f"{key}={quote_env(val)}")
p.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
  chmod 600 "$ENV_FILE" 2>/dev/null || true
}

clean_ids() {
  "$VENV_PY" -c 'import re, sys; print(",".join(dict.fromkeys(re.findall(r"[0-9]+", sys.argv[1]))))' "$1"
}

clean_token_str() {
  "$VENV_PY" -c '
import re, sys
s = sys.argv[1]
s = re.sub(r"^(export\s+)?BOT_TOKEN\s*=\s*", "", s.strip(), flags=re.I)
s = s.strip().strip("\x27\x22").strip()
print(s)
' "$1"
}

clean_pw_str() {
  "$VENV_PY" -c '
import sys
s = sys.argv[1].strip()
if len(s) >= 2 and s[0] == s[-1] and s[0] in ("\x27", "\x22"):
    s = s[1:-1]
print(s)
' "$1"
}

CURRENT_TOKEN="$(read_env_val BOT_TOKEN)"
if [ "$NON_INTERACTIVE" -ne 1 ] && (test -t 0 </dev/tty) 2>/dev/null; then
  printf '\n' > /dev/tty
  printf '%s\n' "==================================================================" > /dev/tty
  printf '%s\n' "  Interactive Setup - enter the info below and the bot starts itself" > /dev/tty
  printf '%s\n' "  Please have these ready (open Telegram on your phone/desktop):" > /dev/tty
  printf '%s\n' "   1. BOT_TOKEN: message @BotFather -> /mybots -> your bot -> API Token" > /dev/tty
  printf '%s\n' "      (or /newbot to create a new bot)." > /dev/tty
  printf '%s\n' "   2. Numeric Telegram ID: message @userinfobot -> Start -> it sends 'Id'." > /dev/tty
  printf '%s\n' "  Press Enter to keep an existing value or accept the default." > /dev/tty
  printf '%s\n' "  Tip: to paste in an SSH terminal use Ctrl+Shift+V or right-click." > /dev/tty
  printf '%s\n' "==================================================================" > /dev/tty

  # --- Question 1: BOT_TOKEN ---
  for _attempt in 1 2 3; do
    CUR_TOKEN="$(read_env_val BOT_TOKEN)"
    printf '\n%s\n' "1) Telegram BOT_TOKEN (from @BotFather)" > /dev/tty
    if [ -n "$CUR_TOKEN" ]; then
      printf '   BOT_TOKEN is already set [hidden]. Press Enter to keep it, or paste a new one.\n' > /dev/tty
      printf '   BOT_TOKEN (input hidden): ' > /dev/tty
    else
      printf '   Paste your token below (input is hidden while typing - this is normal).\n' > /dev/tty
      printf '   BOT_TOKEN: ' > /dev/tty
    fi
    IFS= read -rs RAW_TOKEN </dev/tty || RAW_TOKEN=""
    printf '\n' > /dev/tty
    CLEAN_TOKEN="$(clean_token_str "${RAW_TOKEN:-}")"
    RAW_TOKEN=""
    LOWER_TOKEN="$(printf '%s' "$CLEAN_TOKEN" | tr '[:upper:]' '[:lower:]')"
    if [ "$LOWER_TOKEN" = "skip" ]; then
      CURRENT_TOKEN="$CUR_TOKEN"
      break
    fi
    if [ -z "$CLEAN_TOKEN" ]; then
      if [ -n "$CUR_TOKEN" ]; then
        CURRENT_TOKEN="$CUR_TOKEN"
        break
      fi
      printf '   BOT_TOKEN is needed to start the bot. Paste it now, or type "skip" to do it later.\n' > /dev/tty
      continue
    fi
    if [[ "$CLEAN_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{20,}$ ]]; then
      write_env_key BOT_TOKEN "$CLEAN_TOKEN"
      CURRENT_TOKEN="$CLEAN_TOKEN"
      CLEAN_TOKEN=""
      printf '  OK: BOT_TOKEN saved.\n'
      break
    fi
    printf '  WARN: This does not look like a BotFather token (expected like 123456789:AA...). Try again.\n'
  done

  # --- Question 2: ADMIN_IDS ---
  FINAL_ADMINS="$(read_env_val ADMIN_IDS)"
  for _attempt in 1 2 3; do
    printf '\n%s\n' "2) Your numeric Telegram ID (ADMIN_IDS)" > /dev/tty
    printf '   Send a message to @userinfobot in Telegram; it replies with your numeric Id.\n' > /dev/tty
    printf '   (Admins can use /rebuild, /stats and /dbstatus.)\n' > /dev/tty
    if [ -n "$FINAL_ADMINS" ]; then
      printf '   Current ADMIN_IDS: %s\n' "$FINAL_ADMINS" > /dev/tty
      printf '   Enter ID(s) separated by commas, or press Enter to keep current: ' > /dev/tty
    else
      printf '   Enter your numeric ID (digits, e.g. 123456789; several separated by commas): ' > /dev/tty
    fi
    IFS= read -r RAW_ADMINS </dev/tty || RAW_ADMINS=""
    if [ -z "${RAW_ADMINS//[[:space:]]/}" ]; then
      RAW_ADMINS=""
      break
    fi
    CLEAN_ADMINS="$(clean_ids "$RAW_ADMINS")"
    RAW_ADMINS=""
    if [ -n "$CLEAN_ADMINS" ]; then
      write_env_key ADMIN_IDS "$CLEAN_ADMINS"
      FINAL_ADMINS="$CLEAN_ADMINS"
      printf '  OK: ADMIN_IDS saved (%s).\n' "$FINAL_ADMINS"
      break
    fi
    printf '  WARN: Please type numbers (digits only) for Telegram ID(s).\n'
  done

  # --- Question 3: ALLOWED_USER_IDS (privacy) ---
  CUR_ALLOWED="$(read_env_val ALLOWED_USER_IDS)"
  printf '\n%s\n' "3) Who is allowed to search your database in private chat? (ALLOWED_USER_IDS)" > /dev/tty
  if [ -n "$CUR_ALLOWED" ]; then
    printf '   Current ALLOWED_USER_IDS: %s\n' "$CUR_ALLOWED" > /dev/tty
    printf '   Press Enter to keep it, or type numeric IDs, or "ADMIN" (only admins), or "ALL" (everyone): ' > /dev/tty
  elif [ -n "$FINAL_ADMINS" ]; then
    printf '   Press Enter to allow ONLY your ADMIN_IDS (%s) [recommended].\n' "$FINAL_ADMINS" > /dev/tty
    printf '   Or type numeric IDs (comma-separated), or "ALL" to allow everyone (private chat): ' > /dev/tty
  else
    printf '   Press Enter to keep current setting, or type numeric user IDs to allow: ' > /dev/tty
  fi
  IFS= read -r RAW_ALLOWED </dev/tty || RAW_ALLOWED=""
  LOWER_ALLOWED="$(printf '%s' "$RAW_ALLOWED" | tr '[:upper:]' '[:lower:]')"
  if [ "$LOWER_ALLOWED" = "all" ] || [ "$RAW_ALLOWED" = "*" ]; then
    write_env_key ALLOWED_USER_IDS ""
    printf '  OK: ALLOWED_USER_IDS left empty - anyone messaging the bot in private can search (daily limit applies).\n'
  elif [ "$LOWER_ALLOWED" = "admin" ]; then
    if [ -n "$FINAL_ADMINS" ]; then
      write_env_key ALLOWED_USER_IDS "$FINAL_ADMINS"
      printf '  OK: Only ADMIN_IDS (%s) can search.\n' "$FINAL_ADMINS"
    else
      printf '  WARN: ADMIN_IDS is empty, so ALLOWED_USER_IDS was not changed.\n'
    fi
  elif [ -n "${RAW_ALLOWED//[[:space:]]/}" ]; then
    CLEAN_ALLOWED="$(clean_ids "$RAW_ALLOWED")"
    if [ -n "$CLEAN_ALLOWED" ]; then
      write_env_key ALLOWED_USER_IDS "$CLEAN_ALLOWED"
      printf '  OK: ALLOWED_USER_IDS set to: %s\n' "$CLEAN_ALLOWED"
    fi
  elif [ -z "$CUR_ALLOWED" ] && [ -n "$FINAL_ADMINS" ]; then
    write_env_key ALLOWED_USER_IDS "$FINAL_ADMINS"
    printf '  OK: ALLOWED_USER_IDS set to your ADMIN_IDS (%s) for privacy.\n' "$FINAL_ADMINS"
  fi
  RAW_ALLOWED=""

  # --- Question 4: Archive passwords (optional) ---
  CUR_PW="$(read_env_val ARCHIVE_PASSWORD)"
  CUR_PWS="$(read_env_val ARCHIVE_PASSWORDS)"
  printf '\n%s\n' "4) Archive passwords (optional - only for encrypted .zip / .rar / .7z)" > /dev/tty
  if [ -n "$CUR_PW" ] || [ -n "$CUR_PWS" ]; then
    printf '   Archive password(s) are already set in .env [hidden]. Press Enter to keep them, or enter new one(s).\n' > /dev/tty
  fi
  printf '   Enter ONE password, or SEVERAL separated by commas (e.g. pass1,pass2).\n' > /dev/tty
  printf '   Press Enter to skip if your archives have no password (input hidden): ' > /dev/tty
  IFS= read -rs RAW_ARC_PW </dev/tty || RAW_ARC_PW=""
  printf '\n' > /dev/tty
  CLEAN_ARC_PW="$(clean_pw_str "${RAW_ARC_PW:-}")"
  RAW_ARC_PW=""
  if [ -n "$CLEAN_ARC_PW" ]; then
    if [[ "$CLEAN_ARC_PW" == *,* ]]; then
      write_env_key ARCHIVE_PASSWORDS "$CLEAN_ARC_PW"
      write_env_key ARCHIVE_PASSWORD ""
      printf '  OK: Archive passwords saved (they will be tried in order on encrypted archives).\n'
    else
      write_env_key ARCHIVE_PASSWORD "$CLEAN_ARC_PW"
      write_env_key ARCHIVE_PASSWORDS ""
      printf '  OK: Archive password saved.\n'
    fi
  fi
  CLEAN_ARC_PW=""

  printf '\n%s\n' "  Settings saved to .env (no manual editing needed)." > /dev/tty
fi

CURRENT_TOKEN="$(read_env_val BOT_TOKEN)"
FINAL_DB_TOKEN_OK="$([ -n "$CURRENT_TOKEN" ] && printf yes || printf no)"
printf '%s\n' "  Configuration in $ENV_FILE:"
printf '    BOT_TOKEN:     %s\n' "$([ "$FINAL_DB_TOKEN_OK" = yes ] && printf 'set (hidden)' || printf 'NOT set')"
printf '    ADMIN_IDS:     %s\n' "$(A="$(read_env_val ADMIN_IDS)"; printf '%s' "${A:-not set}")"
printf '    ALLOWED_USERS: %s\n' "$(A="$(read_env_val ALLOWED_USER_IDS)"; if [ -n "$A" ]; then printf '%s' "$A"; else printf 'everyone in private chat (quota applies)'; fi)"

# Convenient launcher script for starting the bot later.
cat > "$CODE_DIR/run_bot.sh" <<RUNEOF
#!/usr/bin/env bash
cd "$CODE_DIR"
export PATH="$LOCAL_TOOLS_DIR/bin:$LOCAL_TOOLS_DIR/usr/bin:\$PATH"
export NF_TOOLS_DIR="$LOCAL_TOOLS_DIR"
exec "$VENV_PY" "$CODE_DIR/bot.py"
RUNEOF
chmod +x "$CODE_DIR/run_bot.sh"

printf '\n%s\n' "[4/5] Extracting archives into your data folder and building the search index..."
(
  cd "$CODE_DIR"
  "$VENV_PY" extract_data.py --dir "$DATA_DIR"
)

printf '\n%s\n' "=================================================================="
printf '%s\n' "  Installation & extraction finished"
printf '  Data folder (extracted here & bot searches here): %s\n' "$DATA_DIR"
printf '  App folder (code, .venv, index):                  %s\n' "$CODE_DIR"
printf '  Settings file (.env):                             %s\n' "$ENV_FILE"
printf '  Start script:                                     %s\n' "$CODE_DIR/run_bot.sh"
printf '%s\n' "=================================================================="

if [ "$WANT_SERVICE" -eq 1 ]; then
  printf '\n%s\n' "Setting up systemd service 'numberbot' for 24/7 background run..."
  if [ "$(id -u)" -eq 0 ] || [ "${#SUDO[@]}" -gt 0 ]; then
    UNIT_CONTENT="[Unit]
Description=NumberFinder Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$CODE_DIR
Environment=PYTHONUNBUFFERED=1
Environment=PATH=$LOCAL_TOOLS_DIR/bin:$LOCAL_TOOLS_DIR/usr/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$VENV_PY $CODE_DIR/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target"
    if [ "${#SUDO[@]}" -gt 0 ]; then
      printf '%s\n' "$UNIT_CONTENT" | "${SUDO[@]}" tee /etc/systemd/system/numberbot.service >/dev/null
      "${SUDO[@]}" systemctl daemon-reload
      "${SUDO[@]}" systemctl enable --now numberbot.service
    else
      printf '%s\n' "$UNIT_CONTENT" > /etc/systemd/system/numberbot.service
      systemctl daemon-reload
      systemctl enable --now numberbot.service
    fi
    printf '%s\n' "Service started. View live logs with: journalctl -u numberbot -f"
  else
    printf 'WARN: systemd service needs root/sudo. Start manually with: bash "%s/run_bot.sh"\n' "$CODE_DIR"
  fi
  exit 0
fi

if [ "$START_BOT" != "1" ]; then
  printf '\n%s\n' "To start the bot later, run:"
  printf '  bash "%s/run_bot.sh"\n' "$CODE_DIR"
  exit 0
fi

if [ -n "$CURRENT_TOKEN" ]; then
  printf '\n%s\n' "Starting the Telegram bot now... (Press Ctrl+C to stop)"
  printf 'Tip: New archives dropped in %s are extracted and indexed on startup or with /rebuild in Telegram.\n' "$DATA_DIR"
  cd "$CODE_DIR"
  exec "$VENV_PY" "$CODE_DIR/bot.py"
else
  printf '\n%s\n' "BOT_TOKEN is not set yet."
  printf 'Put your @BotFather token in BOT_TOKEN inside:\n  %s\n' "$ENV_FILE"
  printf 'Then start the bot with:\n  bash "%s/run_bot.sh"\n' "$CODE_DIR"
fi
