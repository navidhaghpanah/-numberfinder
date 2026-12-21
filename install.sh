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
# - All logs and messages are plain English (LTR, ASCII).

set -euo pipefail

REPO_BRANCH="${REPO_BRANCH:-main}"
REPO_TARBALL="${REPO_TARBALL:-https://codeload.github.com/navidhaghpanah/-numberfinder/tar.gz/refs/heads/${REPO_BRANCH}}"
REPO_ARCHIVE_URL="https://github.com/navidhaghpanah/-numberfinder/archive/refs/heads/${REPO_BRANCH}.tar.gz"
START_BOT="${START_BOT:-1}"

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
      printf '%s\n' "Usage: bash install.sh [--dir /path/to/data] [--code-dir /path/for/program] [--service] [--no-start]"
      printf '%s\n' "Data folder defaults to the current directory. All output is in English."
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

run_timeout() {
  if command -v timeout >/dev/null 2>&1; then
    timeout "$1" "${@:2}"
  else
    "${@:2}"
  fi
}

pkg_run() {
  if [ "${#SUDO[@]}" -gt 0 ]; then
    "${SUDO[@]}" env DEBIAN_FRONTEND=noninteractive "$@"
  else
    env DEBIAN_FRONTEND=noninteractive "$@"
  fi
}

printf '\n%s\n' "[1/5] Checking system tools and Python packages..."
if [ "$(id -u)" -eq 0 ] || [ "${#SUDO[@]}" -gt 0 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    run_timeout 180 pkg_run apt-get update -y >/dev/null 2>&1 || printf '%s\n' "  WARN: apt-get update did not succeed (continuing)."
    run_timeout 180 pkg_run apt-get install -y --no-install-recommends python3 python3-venv python3-pip curl ca-certificates tar gzip bzip2 xz-utils >/dev/null 2>&1 || \
      run_timeout 120 pkg_run apt-get install -y python3 python3-pip curl ca-certificates tar >/dev/null 2>&1 || \
      printf '%s\n' "  WARN: Some Python system packages could not be installed via apt."
    pkg_run apt-get install -y unzip libarchive-tools >/dev/null 2>&1 || true
    pkg_run apt-get install -y unrar >/dev/null 2>&1 || pkg_run apt-get install -y unar >/dev/null 2>&1 || true
    pkg_run apt-get install -y p7zip-full >/dev/null 2>&1 || pkg_run apt-get install -y 7zip >/dev/null 2>&1 || pkg_run apt-get install -y p7zip >/dev/null 2>&1 || true
  elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
    PM="yum"
    if command -v dnf >/dev/null 2>&1; then PM="dnf"; fi
    if [ "${#SUDO[@]}" -gt 0 ]; then
      run_timeout 180 "${SUDO[@]}" "$PM" install -y python3 python3-pip curl tar xz bzip2 gzip unzip p7zip p7zip-plugins unrar >/dev/null 2>&1 || true
    else
      run_timeout 180 "$PM" install -y python3 python3-pip curl tar xz bzip2 gzip unzip p7zip p7zip-plugins unrar >/dev/null 2>&1 || true
    fi
  elif command -v apk >/dev/null 2>&1; then
    if [ "${#SUDO[@]}" -gt 0 ]; then
      run_timeout 120 "${SUDO[@]}" apk add python3 py3-pip tar xz bzip2 gzip curl unzip p7zip unrar >/dev/null 2>&1 || true
    else
      run_timeout 120 apk add python3 py3-pip tar xz bzip2 gzip curl unzip p7zip unrar >/dev/null 2>&1 || true
    fi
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
  python3 - "$1" <<'PYEOF'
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

# Clean leftover broken .venv from a previous failed attempt (only our .venv dir).
BROKEN_VENV="$DATA_DIR/.numberfinder/.venv"
if [ -d "$BROKEN_VENV" ] && ! "$BROKEN_VENV/bin/python" -c "import sys" >/dev/null 2>&1; then
  rm -rf "$BROKEN_VENV" 2>/dev/null || true
fi

# Try to create a working Python venv inside a candidate dir.
# Reuses an already-working venv. Tries normal, --copies, and --without-pip variants.
try_make_venv() {
  local target="$1"
  if is_noexec_mount "$target"; then
    # On a noexec mount both executing python and loading .so modules fail.
    return 1
  fi
  if ! mkdir -p "$target" 2>/dev/null; then
    return 1
  fi
  if [ -e "$target/.venv/bin/python" ] && "$target/.venv/bin/python" -c "import sys" >/dev/null 2>&1; then
    return 0
  fi

  local venv_flags
  for venv_flags in "" "--copies" "--without-pip" "--copies --without-pip"; do
    rm -rf "$target/.venv" 2>/dev/null || true
    if python3 -m venv $venv_flags "$target/.venv" >/dev/null 2>&1 && \
       "$target/.venv/bin/python" -c "import sys" >/dev/null 2>&1; then
      return 0
    fi
  done

  rm -rf "$target/.venv" 2>/dev/null || true
  return 1
}

CANDIDATES=()
if [ -n "$CODE_DIR_ARG" ]; then
  CANDIDATES+=("$CODE_DIR_ARG")
else
  CANDIDATES+=("$DATA_DIR/.numberfinder")
  if [ -n "${HOME:-}" ]; then
    CANDIDATES+=("$HOME/.local/share/numberfinder")
  fi
  CANDIDATES+=("/var/tmp/numberfinder-${UID:-$(id -u)}" "/tmp/numberfinder-${UID:-$(id -u)}")
  if [ "$(id -u)" -eq 0 ] || [ "${#SUDO[@]}" -gt 0 ]; then
    CANDIDATES+=("/opt/numberfinder")
  fi
fi

CODE_DIR=""
for cand in "${CANDIDATES[@]}"; do
  if [ -z "$cand" ]; then
    continue
  fi
  printf '  Testing program location: %s ...\n' "$cand"
  if try_make_venv "$cand"; then
    CODE_DIR="$(cd "$cand" && pwd -P)"
    break
  else
    printf '  Cannot run Python in %s (noexec or restricted filesystem - skipping).\n' "$cand"
    rmdir "$cand" 2>/dev/null || true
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

# Make sure `pip` works inside .venv even when created with --without-pip.
venv_pip() {
  if "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    "$VENV_PY" -m pip "$@"
    return $?
  fi
  local sys_pip_dir
  sys_pip_dir="$(python3 -c "import os, pip; print(os.path.dirname(os.path.abspath(pip.__file__)))" 2>/dev/null || true)"
  if [ -n "$sys_pip_dir" ] && [ -d "$sys_pip_dir" ]; then
    PYTHONPATH="$sys_pip_dir${PYTHONPATH:+:$PYTHONPATH}" "$VENV_PY" -m pip "$@"
    return $?
  fi
  # Last resort: download official get-pip.py into CODE_DIR (not /tmp) and run it.
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 15 --max-time 90 https://bootstrap.pypa.io/get-pip.py -o "$CODE_DIR/get-pip.py" 2>/dev/null || true
    if [ -f "$CODE_DIR/get-pip.py" ]; then
      "$VENV_PY" "$CODE_DIR/get-pip.py" >/dev/null 2>&1 || true
      rm -f "$CODE_DIR/get-pip.py" 2>/dev/null || true
    fi
  fi
  "$VENV_PY" -m pip "$@"
}

printf '%s\n' "  Installing Python packages with pip..."
"$VENV_PY" -m pip install --upgrade pip -q >/dev/null 2>&1 || venv_pip install --upgrade pip -q >/dev/null 2>&1 || true
if ! venv_pip install -q -r "$CODE_DIR/requirements.txt"; then
  venv_pip install -r "$CODE_DIR/requirements.txt"
fi

# Portable archive tools (no root needed) placed in $CODE_DIR/tools (executable filesystem!).
# Static 7zz handles .7z, .7z.001 split archives AND .rar (incl. RAR5 and passwords).
LOCAL_TOOLS_DIR="$CODE_DIR/tools"
export NF_TOOLS_DIR="$LOCAL_TOOLS_DIR"
export PATH="$LOCAL_TOOLS_DIR/bin:$LOCAL_TOOLS_DIR/usr/bin:$LOCAL_TOOLS_DIR/usr/local/bin:$PATH"

# True if binary exists and can actually be executed on this mount/OS.
can_exec_bin() {
  python3 - "$1" <<'PYEOF'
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

printf '\n%s\n' "[3/5] Preparing configuration (.env)..."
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

out = env_path.read_text(encoding="utf-8").splitlines()
seen = set()
result = []

def set_key(key: str, value: str) -> None:
    for i, line in enumerate(result):
        s = line.strip()
        if s.startswith(f"{key}=") or s.startswith(f"#{key}=") or s.startswith(f"# {key}="):
            result[i] = f"{key}={value}"
            seen.add(key)
            return
    result.append(f"{key}={value}")
    seen.add(key)

for line in list(out):
    s = line.strip()
    if s.startswith("DB_DIR=") or s.startswith("#DB_DIR=") or s.startswith("# DB_DIR="):
        set_key("DB_DIR", data_dir)
    elif s.startswith("DB_INDEX=") or s.startswith("#DB_INDEX="):
        set_key("DB_INDEX", str(Path(code_dir) / "localindex.db"))
    elif s.startswith("BOT_DB=") or s.startswith("#BOT_DB="):
        set_key("BOT_DB", str(Path(code_dir) / "bot.db"))
    elif s.startswith("AUTO_EXTRACT=") or s.startswith("#AUTO_EXTRACT="):
        set_key("AUTO_EXTRACT", "true")
    elif s.startswith("NF_TOOLS_DIR="):
        set_key("NF_TOOLS_DIR", str(Path(code_dir) / "tools"))
    else:
        result.append(line)

if "DB_DIR" not in seen:
    result.append(f"DB_DIR={data_dir}")
if "DB_INDEX" not in seen:
    result.append(f"DB_INDEX={code_dir}/localindex.db")
if "BOT_DB" not in seen:
    result.append(f"BOT_DB={code_dir}/bot.db")
if "AUTO_EXTRACT" not in seen:
    result.append("AUTO_EXTRACT=true")
if "NF_TOOLS_DIR" not in seen:
    result.append(f"NF_TOOLS_DIR={code_dir}/tools")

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
val = ""
for line in p.read_text(encoding="utf-8").splitlines():
    s = line.strip()
    if s.startswith(f"{key}="):
        val = s.split("=", 1)[1].strip()
print(val)
PYEOF
}

write_env_key() {
  "$VENV_PY" - "$ENV_FILE" "$1" "$2" <<'PYEOF'
import sys
from pathlib import Path
p, key, val = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
out = []
replaced = False
for l in p.read_text(encoding="utf-8").splitlines():
    s = l.strip()
    if not replaced and (s.startswith(f"{key}=") or s.startswith(f"#{key}=") or s.startswith(f"# {key}=")):
        out.append(f"{key}={val}")
        replaced = True
    else:
        out.append(l)
if not replaced:
    out.append(f"{key}={val}")
p.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
}

CURRENT_TOKEN="$(read_env_val BOT_TOKEN)"
if [ -z "$CURRENT_TOKEN" ] && bash -c ': </dev/tty' 2>/dev/null; then
  printf '\n%s\n' "Interactive setup (press Enter to skip any question):"
  printf 'BOT_TOKEN (from @BotFather, hidden input): ' >/dev/tty
  IFS= read -rs INPUT_BOT_TOKEN </dev/tty || INPUT_BOT_TOKEN=""
  printf '\n' >/dev/tty
  INPUT_BOT_TOKEN="$(printf '%s' "${INPUT_BOT_TOKEN:-}" | tr -d '\r\n')"
  if [ -n "$INPUT_BOT_TOKEN" ]; then
    write_env_key BOT_TOKEN "$INPUT_BOT_TOKEN"
    CURRENT_TOKEN="$INPUT_BOT_TOKEN"
    unset INPUT_BOT_TOKEN
  fi

  printf 'ADMIN_IDS (numeric Telegram ID, e.g. from @userinfobot): ' >/dev/tty
  IFS= read -r INPUT_ADMIN </dev/tty || INPUT_ADMIN=""
  INPUT_ADMIN="$(printf '%s' "${INPUT_ADMIN:-}" | tr -d '\r\n')"
  if [ -n "$INPUT_ADMIN" ]; then
    write_env_key ADMIN_IDS "$INPUT_ADMIN"
    unset INPUT_ADMIN
  fi

  printf 'ARCHIVE_PASSWORD (optional, for password-protected archives; Enter to skip): ' >/dev/tty
  IFS= read -r INPUT_ARC_PW </dev/tty || INPUT_ARC_PW=""
  INPUT_ARC_PW="$(printf '%s' "${INPUT_ARC_PW:-}" | tr -d '\r\n')"
  if [ -n "$INPUT_ARC_PW" ]; then
    write_env_key ARCHIVE_PASSWORD "$INPUT_ARC_PW"
    unset INPUT_ARC_PW
  fi
  printf '\n' >/dev/tty
fi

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
