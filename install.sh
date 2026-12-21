#!/usr/bin/env bash
# NumberFinder — نصب و اجرای یک‌خطی در پوشهٔ دیتابیس‌ها و آرشیوهای کاربر
#
# کاربرد معمول روی VPS (پوشه‌ای که شما ساخته‌اید و فایل‌های zip / rar / 7z / دیتابیس
# را داخلش گذاشته‌اید، مثلاً /root/bot):
#   cd /path/to/bot
#   curl -fsSL https://raw.githubusercontent.com/navidhaghpanah/-numberfinder/main/install.sh -o /tmp/install_numberfinder.sh && bash /tmp/install_numberfinder.sh
#
# چه کاری انجام می‌دهد:
#   1) بسته‌های سیستمی لازم (python3-venv، ابزارهای zip / 7z / rar ...) را نصب می‌کند.
#   2) کد پروژه را در زیرپوشهٔ مخفی «.numberfinder» داخل همین پوشهٔ bot قرار می‌دهد تا
#      کد برنامه با فایل‌های دیتای شما مخلوط نشود و ایندکس داده هم روی فایل‌های کد نیفتد.
#   3) تمام فایل‌های فشرده در پوشهٔ bot (DB_DIR) استخراج می‌شود و داخل همان پوشه می‌مانند.
#   4) ربات هر موقع بالا می‌آید (یا ادمین دستور /rebuild بزند) پوشهٔ bot را می‌گردد،
#      آرشیوهای جدید را استخراج می‌کند و دیتاها را ایندکس می‌کند.

set -euo pipefail

REPO_BRANCH="${REPO_BRANCH:-main}"
REPO_TARBALL="${REPO_TARBALL:-https://codeload.github.com/navidhaghpanah/-numberfinder/tar.gz/refs/heads/${REPO_BRANCH}}"
REPO_ARCHIVE_URL="https://github.com/navidhaghpanah/-numberfinder/archive/refs/heads/${REPO_BRANCH}.tar.gz"
START_BOT="${START_BOT:-1}"

say()  { printf '%s\n' "$*"; }
warn() { printf '⚠️  %s\n' "$*" >&2; }

WANT_SERVICE=0
TARGET_DIR_ARG=""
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
    -h|--help)
      say "Usage: bash install.sh [--dir /path/to/bot] [--service] [--no-start]"
      say "بدون آرگومان، پوشهٔ فعلی‌ای که دستور را از آن اجرا می‌کنید به‌عنوان پوشهٔ دیتا (bot) در نظر گرفته می‌شود."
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

EXPLICIT_DIR=0
if [ -n "$TARGET_DIR_ARG" ] || [ "${BOT_DIR+x}" = "x" ]; then
  EXPLICIT_DIR=1
fi
BOT_DIR="${TARGET_DIR_ARG:-${BOT_DIR:-$(pwd -P)}}"
mkdir -p "$BOT_DIR"
BOT_DIR="$(cd "$BOT_DIR" && pwd -P)"

if [ -f "$BOT_DIR/bot.py" ] && [ -f "$BOT_DIR/dbsearch.py" ]; then
  # کد پروژه از قبل مستقیماً داخل همین پوشهٔ bot قرار دارد.
  CODE_DIR="$BOT_DIR"
  DATA_DIR="$BOT_DIR"
  IS_DEV_LAYOUT=1
else
  # پوشهٔ bot کاربر مال دیتاهاست: کد داخل زیرپوشهٔ مخفی .numberfinder قرار می‌گیرد
  # تا scanner ربات هم آن را نادیده بگیرد و فایل‌های استخراج‌شده مستقیم در bot/ بمانند.
  CODE_DIR="$BOT_DIR/.numberfinder"
  DATA_DIR="$BOT_DIR"
  IS_DEV_LAYOUT=0
fi
VENV_DIR="$CODE_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
mkdir -p "$CODE_DIR"

say "=============================================="
say "  نصب و راه‌اندازی ربات NumberFinder"
say "  پوشهٔ داده (داده‌های استخراج‌شده اینجا می‌مانند): $DATA_DIR"
say "  محل کد پروژه و محیط پایتون: $CODE_DIR"
say "=============================================="

# اجرای دستور با sudo اگر کاربر root نیست.
SUDO=""
if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then
  SUDO="sudo"
fi

apt_quiet() {
  if [ -n "$SUDO" ]; then
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$@" >/dev/null 2>&1
  else
    env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$@" >/dev/null 2>&1
  fi
}

say "۱) نصب ابزارهای سیستمی و ابزار استخراج (zip / rar / 7z) ..."
if command -v apt-get >/dev/null 2>&1; then
  if [ -n "$SUDO" ]; then
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update -y >/dev/null 2>&1 || warn "به مخازن apt وصل نشدیم (ادامه با موارد موجود)..."
  else
    env DEBIAN_FRONTEND=noninteractive apt-get update -y >/dev/null 2>&1 || warn "به مخازن apt وصل نشدیم (ادامه با موارد موجود)..."
  fi
  apt_quiet python3 python3-venv python3-pip curl ca-certificates tar gzip bzip2 xz-utils || \
    apt_quiet python3 python3-pip curl ca-certificates tar xz-utils || true
  apt_quiet unzip libarchive-tools || true
  apt_quiet unrar || apt_quiet unrar-free || apt_quiet unar || true
  apt_quiet p7zip-full || apt_quiet 7zip || apt_quiet p7zip || true
elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
  PM="yum"
  command -v dnf >/dev/null 2>&1 && PM="dnf"
  if [ -n "$SUDO" ]; then
    $SUDO "$PM" install -y python3 python3-pip curl tar xz bzip2 gzip unzip p7zip p7zip-plugins unrar >/dev/null 2>&1 || warn "نصب برخی بسته‌های dnf/yum انجام نشد."
  else
    "$PM" install -y python3 python3-pip curl tar xz bzip2 gzip unzip p7zip p7zip-plugins unrar >/dev/null 2>&1 || warn "نصب برخی بسته‌های dnf/yum انجام نشد."
  fi
elif command -v apk >/dev/null 2>&1; then
  if [ -n "$SUDO" ]; then
    $SUDO apk add python3 py3-pip tar xz bzip2 gzip curl unzip p7zip unrar >/dev/null 2>&1 || true
  else
    apk add python3 py3-pip tar xz bzip2 gzip curl unzip p7zip unrar >/dev/null 2>&1 || true
  fi
fi

if ! command -v python3 >/dev/null 2>&1; then
  say "❌ python3 پیدا نشد. لطفاً Python 3 (ترجیحاً 3.10 یا بالاتر) را نصب کنید و دوباره اجرا کنید."
  exit 1
fi

say "۲) دریافت / به‌روزرسانی کد پروژه در: $CODE_DIR"
if [ "$IS_DEV_LAYOUT" -eq 0 ]; then
  TMP_DL="$(mktemp -d)"
  DL_OK=0
  if command -v curl >/dev/null 2>&1; then
    if curl -fsSL --retry 2 "$REPO_TARBALL" -o "$TMP_DL/repo.tar.gz" || \
       curl -fsSL --retry 2 "$REPO_ARCHIVE_URL" -o "$TMP_DL/repo.tar.gz"; then
      if tar -xzf "$TMP_DL/repo.tar.gz" -C "$TMP_DL"; then
        SRC_SUB="$(find "$TMP_DL" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
        if [ -n "$SRC_SUB" ] && [ -f "$SRC_SUB/bot.py" ]; then
          # فقط فایل‌های کد کپی می‌شوند؛ فایل .env کاربر کپی/بازنویسی نمی‌شود چون در مخزن نیست.
          cp -rf "$SRC_SUB"/. "$CODE_DIR"/
          DL_OK=1
        fi
      fi
    fi
  fi
  rm -rf "$TMP_DL"
  if [ "$DL_OK" -ne 1 ]; then
    if [ -f "$CODE_DIR/bot.py" ]; then
      warn "دانلود نسخهٔ جدید ممکن نشد؛ از کد موجود در $CODE_DIR استفاده می‌شود."
    elif command -v git >/dev/null 2>&1; then
      TMP_GIT="$(mktemp -d)"
      if git clone --depth 1 --branch "$REPO_BRANCH" https://github.com/navidhaghpanah/-numberfinder.git "$TMP_GIT/repo"; then
        cp -rf "$TMP_GIT/repo"/. "$CODE_DIR"/
      fi
      rm -rf "$TMP_GIT"
    else
      say "❌ امکان دانلود پروژه نبود (curl/git). لطفاً اینترنت سرور و دسترسی به github.com را بررسی کنید."
      exit 1
    fi
  fi
fi

if [ ! -f "$CODE_DIR/bot.py" ] || [ ! -f "$CODE_DIR/extract_data.py" ]; then
  say "❌ فایل‌های پروژه در $CODE_DIR پیدا نشدند."
  exit 1
fi

say "۳) ساخت محیط مجازی پایتون و نصب وابستگی‌ها ..."
if [ ! -x "$VENV_PY" ]; then
  if ! python3 -m venv "$VENV_DIR" >/dev/null 2>&1; then
    python3 -m venv --without-pip "$VENV_DIR"
    curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/nf_get_pip.py && "$VENV_PY" /tmp/nf_get_pip.py >/dev/null 2>&1 || true
    rm -f /tmp/nf_get_pip.py
  fi
fi
"$VENV_PY" -m pip install --upgrade pip -q || warn "ارتقای pip انجام نشد؛ ادامه با pip فعلی."
"$VENV_PY" -m pip install -r "$CODE_DIR/requirements.txt"

say "۴) آماده‌سازی فایل تنظیمات (.env) ..."
ENV_FILE="$CODE_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  cp "$CODE_DIR/.env.example" "$ENV_FILE"
fi
chmod 600 "$ENV_FILE" 2>/dev/null || true

# نگاشت مسیرها و تنظیم DB_DIR در .env بدون تغییر بقیهٔ تنظیمات کاربر.
"$VENV_PY" - "$ENV_FILE" "$DATA_DIR" "$IS_DEV_LAYOUT" <<'PYEOF'
import os
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
data_dir = sys.argv[2]
is_dev = sys.argv[3] == "1"

lines = env_path.read_text(encoding="utf-8").splitlines()
seen = set()
out = []

def replace_key(key: str, value: str) -> None:
    global out
    newline = f"{key}={value}"
    for i, line in enumerate(out):
        s = line.strip()
        if s.startswith(f"{key}=") or s.startswith(f"#{key}=") or s.startswith(f"# {key}="):
            out[i] = newline
            seen.add(key)
            return
    out.append(newline)
    seen.add(key)

for line in list(lines):
    s = line.strip()
    matched = None
    for key in ("DB_DIR", "AUTO_EXTRACT"):
        if s.startswith(f"{key}=") or s.startswith(f"#{key}=") or s.startswith(f"# {key}="):
            matched = key
            break
    if matched == "DB_DIR":
        # همیشه پوشهٔ bot که در آن استخراج انجام شد همان پوشهٔ جستجوی ربات باشد.
        replace_key("DB_DIR", data_dir)
    elif matched == "AUTO_EXTRACT":
        out.append("AUTO_EXTRACT=true")
        seen.add("AUTO_EXTRACT")
    else:
        out.append(line)

# Apply env vars passed on command line for convenience.
for k in ("BOT_TOKEN", "ADMIN_IDS", "ARCHIVE_PASSWORD"):
    val = os.environ.get(k, "").strip()
    if val:
        replaced = False
        for i, line in enumerate(out):
            st = line.strip()
            if st.startswith(f"{k}=") or st.startswith(f"#{k}="):
                out[i] = f"{k}={val}"
                replaced = True
                break
        if not replaced:
            out.append(f"{k}={val}")

env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF

# خواندن مقادیر فعلی توکن و ادمین از .env (بدون چاپ در لاگ برای امنیت).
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

CURRENT_TOKEN="$(read_env_val BOT_TOKEN)"
if [ -z "$CURRENT_TOKEN" ] && bash -c ': </dev/tty' 2>/dev/null; then
  say ""
  say "برای روشن شدن ربات تلگرام، توکن @BotFather را وارد کنید (هنگام تایپ نمایش داده نمی‌شود)."
  printf "BOT_TOKEN (یا Enter برای وارد کردن دستی بعدی در .env): " >/dev/tty
  IFS= read -rs INPUT_BOT_TOKEN </dev/tty || INPUT_BOT_TOKEN=""
  say ""
  if [ -n "${INPUT_BOT_TOKEN:-}" ]; then
    INPUT_BOT_TOKEN="$(printf '%s' "$INPUT_BOT_TOKEN" | tr -d '\r\n')"
    "$VENV_PY" - "$ENV_FILE" "$INPUT_BOT_TOKEN" <<'PYEOF'
import sys
from pathlib import Path
p, tok = Path(sys.argv[1]), sys.argv[2]
lines = [f"BOT_TOKEN={tok}" if l.strip().startswith("BOT_TOKEN=") else l for l in p.read_text(encoding="utf-8").splitlines()]
if not any(l.startswith("BOT_TOKEN=") for l in lines):
    lines.append(f"BOT_TOKEN={tok}")
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYEOF
    unset INPUT_BOT_TOKEN
  fi
  CURRENT_TOKEN="$(read_env_val BOT_TOKEN)"
fi

say ""
say "۵) استخراج آرشیوهای فشرده (zip, rar, 7z, tar.*, gz...) و ایندکس داده‌ها در: $DATA_DIR"
(
  cd "$CODE_DIR"
  "$VENV_PY" extract_data.py --dir "$DATA_DIR"
)

if [ "$WANT_SERVICE" -eq 1 ]; then
  say "۶) نصب سرویس systemd برای اجرای دائمی ربات ..."
  if [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
    UNIT_PATH="/etc/systemd/system/numberbot.service"
    UNIT_CONTENT="[Unit]
Description=NumberFinder Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$CODE_DIR
ExecStart=$VENV_DIR/bin/python $CODE_DIR/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
"
    if [ -n "$SUDO" ]; then
      printf '%s\n' "$UNIT_CONTENT" | $SUDO tee "$UNIT_PATH" >/dev/null
      $SUDO systemctl daemon-reload
      $SUDO systemctl enable --now numberbot.service
    else
      printf '%s\n' "$UNIT_CONTENT" > "$UNIT_PATH"
      systemctl daemon-reload
      systemctl enable --now numberbot.service
    fi
    say "✅ سرویس numberbot اجرا شد! مشاهدهٔ لاگ‌ها: journalctl -u numberbot -f"
  else
    warn "برای نصب سرویس نیاز به دسترسی root/sudo است."
  fi
  exit 0
fi

if [ "$START_BOT" != "1" ]; then
  say ""
  say "✅ آماده‌سازی، نصب و استخراج کامل شد. همهٔ داده‌ها در پوشهٔ شماست: $DATA_DIR"
  say "برای اجرای ربات:"
  say "  cd \"$CODE_DIR\" && \"$VENV_PY\" bot.py"
  exit 0
fi

if [ -n "$CURRENT_TOKEN" ]; then
  say ""
  say "🤖 ربات در حال اجراست! (پوشهٔ داده: $DATA_DIR)"
  say "   آرشیوهای جدیدی که بعداً در این پوشه بگذارید با دستور /rebuild یا راه‌اندازی مجدد ربات استخراج و ایندکس می‌شوند."
  say "   برای توقف موقت Ctrl+C بزنید."
  cd "$CODE_DIR"
  exec "$VENV_PY" "$CODE_DIR/bot.py"
else
  say ""
  say "✅ نصب، استخراج آرشیوها و ایندکس دیتابیس‌ها انجام شد! داده‌ها در این پوشه‌اند: $DATA_DIR"
  say ""
  say "فقط برای روشن شدن ربات تلگرام، توکن @BotFather را در فایل زیر بگذارید (BOT_TOKEN=...):"
  say "  $ENV_FILE"
  say "سپس این دستور را بزنید تا ربات اجرا شود:"
  say "  cd \"$CODE_DIR\" && \"$VENV_PY\" bot.py"
fi
