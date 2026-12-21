"""Optional local web panel for NumberFinder (upload, search, rebuild, CSV export).

Built on aiohttp (already a dependency of aiogram) and protected by a login token
that is never exposed in pages.  Safe by default:
- All users of the panel must authenticate with WEB_TOKEN.
- Non-loopback bind is allowed only because a token (random if not set) is enforced.
- Uploads accept only known data extensions, write to temporary .part files and are
  atomically renamed into DB_DIR after size checks (no path traversal).
- HTML output is escaped, CSP/security headers and no-store caching are applied.
"""

from __future__ import annotations

import asyncio
import codecs
import csv
import hashlib
import hmac
import html
import io
import logging
import os
import secrets
import signal
import time
from pathlib import Path
from urllib.parse import urlencode

from aiohttp import web

import config
import dbsearch
import extract_data
import phoneinfo

logger = logging.getLogger(__name__)

COOKIE_NAME = "nb_session"
SESSION_TTL = 12 * 60 * 60
MAX_UPLOAD_FILES = 20

# Typed aiohttp AppKeys (avoids NotAppKeyWarning and improves typing).
KEY_WEB_TOKEN = web.AppKey("web_token", str)
KEY_CSRF_SECRET = web.AppKey("csrf_secret", bytes)
KEY_SESSIONS = web.AppKey("sessions", dict)
KEY_LOGIN_ATTEMPTS = web.AppKey("login_attempts", dict)
KEY_REBUILD_TASKS = web.AppKey("rebuild_tasks", set)
KEY_REBUILD_STATE = web.AppKey("rebuild_state", dict)
KEY_ALLOW_FRAMING = web.AppKey("allow_framing", bool)

_CSS = """
:root{color-scheme:light;--bg:#f4f6fb;--card:#fff;--ink:#172033;--muted:#667085;--line:#e4e7ec;--brand:#275efe;--ok:#087443;--warn:#b54708}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Vazirmatn,Tahoma,"Segoe UI",sans-serif;line-height:1.75}
a{color:var(--brand);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1060px;margin:0 auto;padding:24px 16px 56px}
.top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:20px}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:0 0 12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:16px;box-shadow:0 2px 10px rgba(20,30,60,.04)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.stat b{display:block;font-size:22px}.stat span{color:var(--muted);font-size:13px}
input[type=text],input[type=password],select{font:inherit;width:100%;padding:10px 12px;border:1px solid #cfd5e1;border-radius:9px;background:#fff;color:var(--ink)}
input[type=file]{max-width:100%;font:inherit}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}.row>*{flex:1;min-width:180px}.row .btn{flex:0 0 auto}
button,.btn{cursor:pointer;border:0;border-radius:9px;padding:10px 18px;font:inherit;font-weight:600;background:var(--brand);color:#fff;display:inline-block}
button.secondary,.btn.secondary{background:#eef2f6;color:#24304a}.small{font-size:13px;color:var(--muted)}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;background:#e8f7ee;color:var(--ok);font-weight:600}
.badge.approx{background:#fff3e0;color:var(--warn)}.badge.muted{background:#eef2f6;color:var(--muted)}
.notice{padding:12px 14px;border-radius:10px;background:#eef4ff;border:1px solid #d4e2ff;margin:12px 0}
.notice.err{background:#fff1f0;border-color:#ffd3ce;color:#a11812}
.result{border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0;background:#fff}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:right;padding:6px 8px;border-bottom:1px solid #f0f2f5;vertical-align:top}th{color:var(--muted);width:150px;font-weight:600}
.filetable th,.filetable td{width:auto}
code,.ltr{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;direction:ltr;unicode-bidi:isolate}
.muted{color:var(--muted)}footer{margin-top:24px;color:var(--muted);font-size:12px;text-align:center}
"""

_JS = """
(function(){
  const box = document.getElementById('rebuild-status');
  if (!box) return;
  async function tick(){
    try {
      const r = await fetch('/api/status', {credentials:'same-origin'});
      if (!r.ok) return;
      const d = await r.json();
      const prefix = d.rebuild.running ? '⏳ در حال اجرا: ' : 'وضعیت ایندکس: ';
      box.textContent = prefix + d.rebuild.last_message;
      const rows = document.getElementById('stat-rows');
      if (rows) rows.textContent = Number(d.index.total_rows).toLocaleString('en-US');
    } catch(e){}
  }
  setInterval(tick, 2500);
})();
"""


def _e(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _page(title: str, body: str, *, scripts: bool = False) -> bytes:
    script = f"<script>{_JS}</script>" if scripts else ""
    doc = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)} — پنل NumberFinder</title>
<style>{_CSS}</style>
</head>
<body><main class="wrap">{body}</main>{script}</body></html>"""
    return doc.encode("utf-8")


def _redirect(path: str, **params: str) -> web.Response:
    url = path
    if params:
        url = f"{path}?{urlencode(params)}"
    return web.Response(status=303, headers={"Location": url})


def _is_https(request: web.Request) -> bool:
    fwd = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    return fwd == "https" or request.url.scheme == "https"


def _csrf_token(app: web.Application, session_id: str) -> str:
    return hmac.new(app[KEY_CSRF_SECRET], session_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _session_valid(app: web.Application, session_id: str | None) -> bool:
    if not session_id:
        return False
    expires = app[KEY_SESSIONS].get(session_id)
    if not expires or expires < time.time():
        app[KEY_SESSIONS].pop(session_id, None)
        return False
    return True


def _secure(resp: web.Response, allow_framing: bool = False) -> web.Response:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    if not allow_framing:
        resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Cache-Control", "no-store")
    csp = (
        "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' data:"
    )
    if not allow_framing:
        csp += "; frame-ancestors 'none'"
    resp.headers.setdefault("Content-Security-Policy", csp)
    return resp


@web.middleware
async def _auth_middleware(request: web.Request, handler):
    path = request.path
    public = path in {"/login", "/health", "/favicon.ico"}
    app = request.app
    allow_framing = app[KEY_ALLOW_FRAMING]
    sid = request.cookies.get(COOKIE_NAME)
    if public:
        return _secure(await handler(request), allow_framing)
    if not _session_valid(app, sid):
        if request.method != "GET" or path.startswith("/api/"):
            return _secure(web.Response(status=401, text="Unauthorized", content_type="text/plain"), allow_framing)
        return _secure(_redirect("/login"), allow_framing)
    request["session_id"] = sid
    try:
        return _secure(await handler(request), allow_framing)
    except web.HTTPException as exc:
        _secure(exc, allow_framing)
        raise


@web.middleware
async def _error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPRequestEntityTooLarge:
        mb = config.get_config().web_max_upload_mb
        return _secure(
            web.Response(
                status=413,
                text=f"حجم درخواست بیشتر از حد مجاز است (حداکثر حدود {mb} مگابایت در هر بار).",
                content_type="text/plain",
            ),
            request.app[KEY_ALLOW_FRAMING],
        )


def _check_form_csrf(request: web.Request, form) -> None:
    sid = request.get("session_id") or request.cookies.get(COOKIE_NAME)
    token = str(form.get("csrf") or "")
    expected = _csrf_token(request.app, sid or "")
    if not sid or not token or not hmac.compare_digest(token, expected):
        raise web.HTTPForbidden(text="توکن امنیتی فرم نامعتبر است؛ صفحه را تازه کنید.")


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def _health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def _favicon(request: web.Request) -> web.Response:
    return web.Response(status=204)


async def _login_page(request: web.Request) -> web.Response:
    sid = request.cookies.get(COOKIE_NAME)
    if _session_valid(request.app, sid):
        return _redirect("/")
    err = request.query.get("err")
    err_html = '<div class="notice err">رمز ورود اشتباه است.</div>' if err else ""
    body = f"""
<div class="card" style="max-width:430px;margin:10vh auto">
  <h1>🔐 ورود به پنل NumberFinder</h1>
  <p class="small">برای مشاهدهٔ دیتابیس و آپلود فایل، رمز پنل (<code>WEB_TOKEN</code>) را وارد کنید.</p>
  {err_html}
  <form method="post" action="/login">
    <p><input type="password" name="token" placeholder="رمز پنل" required autofocus autocomplete="current-password"></p>
    <button type="submit" style="width:100%">ورود</button>
  </form>
</div>"""
    return web.Response(body=_page("ورود", body), content_type="text/html", charset="utf-8")


async def _login_post(request: web.Request) -> web.Response:
    now = time.time()
    ip = request.remote or "local"
    attempts = [t for t in request.app[KEY_LOGIN_ATTEMPTS].get(ip, []) if now - t < 60]
    if len(attempts) >= 20:
        return web.Response(status=429, text="Too many attempts", content_type="text/plain")
    form = await request.post()
    supplied = str(form.get("token") or "")
    expected = request.app[KEY_WEB_TOKEN]
    if not supplied or not hmac.compare_digest(supplied, expected):
        attempts.append(now)
        request.app[KEY_LOGIN_ATTEMPTS][ip] = attempts
        return _redirect("/login", err="1")

    request.app[KEY_LOGIN_ATTEMPTS].pop(ip, None)
    sid = secrets.token_urlsafe(32)
    request.app[KEY_SESSIONS][sid] = now + SESSION_TTL
    resp = _redirect("/")
    secure_flag = _is_https(request)
    # HTTPS (cloud preview / reverse proxy): SameSite=None; Secure also works inside a
    # cross-site preview iframe, while CSRF tokens protect every POST form.
    # Plain local HTTP: SameSite=Lax (SameSite=None is rejected by browsers without Secure).
    resp.set_cookie(
        COOKIE_NAME,
        sid,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="None" if secure_flag else "Lax",
        secure=secure_flag,
        path="/",
    )
    return resp


async def _logout(request: web.Request) -> web.Response:
    form = await request.post()
    _check_form_csrf(request, form)
    sid = request.cookies.get(COOKIE_NAME)
    request.app[KEY_SESSIONS].pop(sid, None)
    resp = _redirect("/login")
    resp.del_cookie(COOKIE_NAME, path="/")
    return resp


def _do_search(query: str, limit: int) -> list[dict]:
    q = (query or "").strip()
    if not q:
        return []
    # Phone-like strings (0912..., +98..., 0098..., Persian digits or 9-digit tail).
    if phoneinfo.looks_like_phone(q, min_digits=7) or dbsearch.normalize_phone(q):
        return dbsearch.search_phone(q, limit)
    return dbsearch.search_text(q, limit)


def _start_rebuild(app: web.Application, full: bool = False) -> bool:
    state = app[KEY_REBUILD_STATE]
    if state["running"]:
        return False
    state["running"] = True
    state["last_message"] = "شروع بازسازی کامل..." if full else "در حال بررسی تغییرات فایل‌ها..."
    state["error"] = ""

    def _progress(msg: str) -> None:
        state["last_message"] = str(msg)[:500]

    async def _runner() -> None:
        try:
            if getattr(config.get_config(), "auto_extract", False):
                try:
                    ex_sum = await asyncio.to_thread(
                        extract_data.extract_all, progress=_progress
                    )
                    if ex_sum.get("extracted"):
                        _progress(
                            f"{ex_sum.get('extracted')} آرشیو ({ex_sum.get('files_extracted', 0)} فایل) استخراج شد؛ در حال ایندکس..."
                        )
                except Exception as exc:
                    logger.warning("Web auto-extract failed (continuing): %s", exc)
            summary = await asyncio.to_thread(
                dbsearch.rebuild, full=full, progress=_progress
            )
            state["last_summary"] = summary
            st = dbsearch.status()
            state["last_message"] = (
                f"آماده ({summary.get('total_rows', 0):,} ردیف در {st.get('files', 0)} فایل — "
                f"{summary.get('files_indexed', 0)} فایل به‌روز شد، {summary.get('duration', 0)} ثانیه)"
            )
        except Exception as exc:
            logger.exception("Web rebuild failed")
            state["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
            state["last_message"] = f"خطا در ساخت ایندکس: {type(exc).__name__}"
        finally:
            state["running"] = False

    task = asyncio.create_task(_runner())
    app[KEY_REBUILD_TASKS].add(task)
    task.add_done_callback(app[KEY_REBUILD_TASKS].discard)
    return True


def _render_results(results: list[dict]) -> str:
    if not results:
        return '<p class="muted">موردی پیدا نشد.</p>'
    out = []
    for item in results:
        fields = item.get("fields") if isinstance(item.get("fields"), dict) else {
            k: v for k, v in item.items()
            if k not in {"file", "row", "match_label", "match_type", "approximate", "phone", "name", "email", "fields", "phone2", "source_table"}
        }
        badge_cls = "badge approx" if item.get("approximate") else "badge"
        label = _e(item.get("match_label") or ("تطابق" if not item.get("approximate") else "تطابق تقریبی"))
        rows_html = []
        for k, v in list(fields.items())[:30]:
            rows_html.append(
                f"<tr><th>{_e(k)}</th><td dir=\"auto\">{_e(v)}</td></tr>"
            )
        table = "<table>" + "".join(rows_html) + "</table>" if rows_html else ""
        src = _e(item.get("file") or "")
        rn = item.get("row")
        src_meta = f" • ردیف {int(rn)}" if isinstance(rn, int) and rn > 0 else ""
        table_label = item.get("source_table") or ""
        extra_label = f" • {_e(table_label)}" if table_label and str(table_label) != str(item.get("file")) else ""
        out.append(
            f'<div class="result"><div class="row" style="justify-content:space-between">'
            f'<span class="{badge_cls}">{label}</span><span class="small ltr">{src}</span></div>'
            f'<div class="small muted">{src_meta}{extra_label}</div>{table}</div>'
        )
    return "".join(out)


async def _dashboard(request: web.Request) -> web.Response:
    q = (request.query.get("q") or "").strip()
    msg = (request.query.get("msg") or "").strip()
    limit = 30
    try:
        if request.query.get("limit"):
            limit = min(500, max(1, int(request.query["limit"])))
    except ValueError:
        limit = 30

    st = await asyncio.to_thread(dbsearch.status)
    csrf = _csrf_token(request.app, request["session_id"])

    search_block = ""
    if q:
        results = await asyncio.to_thread(_do_search, q, limit)
        export_url = "/export.csv?" + urlencode({"q": q, "limit": min(1000, limit * 10)})
        search_block = f"""
<div class="card">
  <div class="row" style="justify-content:space-between">
    <h2>نتایج جستجو ({len(results)} مورد)</h2>
    <a class="btn secondary" href="{_e(export_url)}">⬇ دانلود CSV (تا ۱۰۰۰ مورد)</a>
  </div>
  {_render_results(results)}
</div>"""

    source_map = await asyncio.to_thread(dbsearch.list_sources)
    indexed_details = {d["file"]: d for d in st.get("file_details", [])}
    file_rows = []
    for rel in sorted(set(source_map) | set(indexed_details)):
        info = indexed_details.get(rel)
        try:
            size_kb = round(source_map[rel].stat().st_size / 1024, 1) if rel in source_map else 0
        except OSError:
            size_kb = 0
        if info:
            rows_cell = f"{info['rows']:,}"
            state_badge = '<span class="badge">ایندکس شده</span>'
        else:
            rows_cell = "—"
            state_badge = '<span class="badge approx">نیاز به rebuild</span>'
        file_rows.append(
            f"<tr><td dir=\"ltr\">{_e(rel)}</td><td>{size_kb}</td><td>{rows_cell}</td><td>{state_badge}</td></tr>"
        )
    files_table = (
        '<table class="filetable"><thead><tr><th>فایل در data/</th><th>حجم (KB)</th><th>ردیف ایندکس‌شده</th><th>وضعیت</th></tr></thead>'
        "<tbody>" + "".join(file_rows) + "</tbody></table>"
        if file_rows
        else '<p class="muted">هنوز فایلی در پوشه داده نیست. فایل CSV/TXT/JSONL/XLSX/SQLite را از بخش آپلود اضافه کنید.</p>'
    )

    ready_badge = (
        '<span class="badge">آماده</span>' if st.get("ready") else '<span class="badge approx">نیاز به ساخت</span>'
    )
    msg_html = f'<div class="notice">{_e(msg)}</div>' if msg else ""
    rb_state = request.app[KEY_REBUILD_STATE]
    rebuild_text = _e(rb_state["last_message"])
    folder_name = _e(Path(st.get("db_dir") or "data").name or "data")
    index_name = _e(Path(st.get("index_path") or "localindex.db").name)

    body = f"""
<div class="top">
  <div><h1>📇 پنل NumberFinder</h1><div class="small muted">جستجو و مدیریت دیتابیس‌های محلی (فایل‌های واقعی شما در پوشه {folder_name})</div></div>
  <form method="post" action="/logout" style="margin:0"><input type="hidden" name="csrf" value="{csrf}"><button class="secondary" type="submit">خروج</button></form>
</div>
{msg_html}
<div class="grid">
  <div class="stat"><b id="stat-rows">{int(st.get('total_rows', 0)):,}</b><span>ردیف در ایندکس</span></div>
  <div class="stat"><b>{st.get('files', 0)}</b><span>فایل ایندکس‌شده (از {st.get('source_files', 0)} فایل موجود)</span></div>
  <div class="stat"><b>{_e(st.get('size_mb', 0))} MB</b><span>حجم ایندکس ({index_name})</span></div>
  <div class="stat"><b>{ready_badge}</b><span>وضعیت</span></div>
</div>

<div class="card" style="margin-top:16px">
  <h2>🔎 جستجو در دیتابیس محلی</h2>
  <form method="get" action="/">
    <div class="row">
      <input type="text" name="q" value="{_e(q)}" placeholder="شماره (0912... / +98...)، نام یا ایمیل ..." dir="auto">
      <button type="submit">جستجو</button>
    </div>
  </form>
  <p class="small muted">ارقام فارسی و انگلیسی هر دو پشتیبانی می‌شوند. تطابق تقریبی فقط وقتی نمایش داده می‌شود که تطابق دقیق شماره پیدا نشده باشد.</p>
</div>
{search_block}

<div class="card">
  <h2>📤 آپلود فایل دیتابیس به پوشه data</h2>
  <form method="post" action="/upload" enctype="multipart/form-data">
    <input type="hidden" name="csrf" value="{csrf}">
    <p><input type="file" name="files" multiple required accept=".csv,.tsv,.txt,.jsonl,.ndjson,.xlsx,.db,.sqlite,.sqlite3,.zip,.rar,.7z,.tar,.gz,.tgz,.bz2,.xz,.zst"></p>
    <label class="small"><input type="checkbox" name="auto_rebuild" value="1" checked> بلافاصله بعد از آپلود، استخراج (اگر فشرده باشد) و به‌روزرسانی ایندکس انجام شود</label>
    <p><button type="submit">آپلود فایل</button></p>
  </form>
  <p class="small muted">فرمت‌ها: CSV، TSV، TXT، JSONL، XLSX و SQLite (.db/.sqlite/.sqlite3) — و همچنین آرشیوهای ZIP و RAR و 7Z و tar.* (فایل‌های فشرده در همین پوشه استخراج می‌شوند و برای آرشیوهای رمزدار رمز در <code>ARCHIVE_PASSWORD</code> بگذارید). حداکثر حجم هر فایل: {config.get_config().web_max_upload_mb} مگابایت. فرمت قدیمی .xls پشتیبانی نمی‌شود.</p>
  <p class="small" style="color:#b42318"><b>هشدار:</b> این پنل را روی داده‌های واقعی و حساس بدون رمز قوی و دسترسی خصوصی به اینترنت باز نکنید.</p>
</div>

<div class="card">
  <h2>⚙️ ساخت / به‌روزرسانی ایندکس</h2>
  <form method="post" action="/rebuild">
    <input type="hidden" name="csrf" value="{csrf}">
    <label class="small"><input type="checkbox" name="full" value="1"> بازسازی کامل از صفر (<code>full</code>) — در حالت عادی نیازی نیست</label>
    <p><button type="submit">شروع به‌روزرسانی ایندکس</button></p>
  </form>
  <div class="notice" id="rebuild-status">{rebuild_text}</div>
</div>

<div class="card">
  <h2>📁 فایل‌های داخل پوشه داده</h2>
  {files_table}
</div>
<footer>داده‌ها فقط روی همین سرور ذخیره و ایندکس می‌شوند؛ فایل ایندکس و فایل‌های data در Git قرار نمی‌گیرند.</footer>
"""
    return web.Response(body=_page("داشبورد", body, scripts=True), content_type="text/html", charset="utf-8")


async def _upload_post(request: web.Request) -> web.Response:
    form = await request.post()
    _check_form_csrf(request, form)

    try:
        items = list(form.getall("files", []))
    except AttributeError:
        items = [form.get("files")] if form.get("files") is not None else []

    if len(items) > MAX_UPLOAD_FILES:
        return _redirect("/", msg=f"در هر بار حداکثر {MAX_UPLOAD_FILES} فایل می‌توانید آپلود کنید.")

    cfg = config.get_config()
    data_dir = cfg.db_dir_path().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    max_file_bytes = cfg.web_max_upload_mb * 1024 * 1024
    forbidden_paths = {cfg.db_index_path().resolve(), cfg.bot_db_path().resolve()}

    saved: list[str] = []
    rejected: list[str] = []

    for item in items:
        raw_name = str(getattr(item, "filename", "") or "")
        fileobj = getattr(item, "file", None)
        if not raw_name or fileobj is None:
            continue
        # Basename only — strips Windows and POSIX directory paths.
        base = raw_name.replace("\\", "/").split("/")[-1].lstrip(".").strip()
        base = base[:150]
        dest = (data_dir / base).resolve() if base else data_dir
        inside_data = data_dir in dest.parents

        if (
            not base
            or base.startswith(".")
            or not inside_data
            or not extract_data.is_supported_upload_name(base)
            or dest in forbidden_paths
        ):
            shown = Path(raw_name).name[:40] or "(بدون نام)"
            rejected.append(f"{shown}: فرمت مجاز نیست")
            continue

        tmp_path = data_dir / f".upload-{secrets.token_hex(8)}.part"
        ok = False
        try:
            written = 0
            with open(tmp_path, "wb") as out:
                while True:
                    chunk = fileobj.read(131072)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_file_bytes:
                        raise ValueError("حجم فایل از حد مجاز بیشتر است")
                    out.write(chunk)
            if written == 0:
                raise ValueError("فایل خالی است")
            # Atomic move after full successful write — indexer never sees half files.
            os.replace(tmp_path, dest)
            ok = True
        except Exception as exc:
            rejected.append(f"{base}: {str(exc)[:80]}")
            logger.info("Upload rejected for %s: %s", base, type(exc).__name__)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        if ok:
            saved.append(base)

    notes = []
    if saved:
        notes.append(f"{len(saved)} فایل ذخیره شد ({'، '.join(saved[:4])})")
    if rejected:
        notes.append(f"{len(rejected)} فایل رد شد: {' | '.join(rejected[:3])}")
    message = " — ".join(notes) if notes else "فایلی برای آپلود انتخاب نشد."

    auto = str(form.get("auto_rebuild") or "") == "1"
    if saved and auto:
        started = _start_rebuild(request.app, full=False)
        message += " — به‌روزرسانی ایندکس شروع شد." if started else " — یک ایندکس‌سازی دیگر در حال اجراست."
    return _redirect("/", msg=message)


async def _rebuild_post(request: web.Request) -> web.Response:
    form = await request.post()
    _check_form_csrf(request, form)
    full = str(form.get("full") or "") == "1"
    started = _start_rebuild(request.app, full=full)
    msg = "ساخت ایندکس در پس‌زمینه شروع شد؛ پیشرفت پایین صفحه به‌روز می‌شود." if started else "یک ساخت ایندکس از قبل در حال اجراست."
    return _redirect("/", msg=msg)


async def _api_status(request: web.Request) -> web.Response:
    st = await asyncio.to_thread(dbsearch.status)
    rb = request.app[KEY_REBUILD_STATE]
    return web.json_response(
        {
            "index": {
                "ready": bool(st.get("ready")),
                "files": int(st.get("files") or 0),
                "source_files": int(st.get("source_files") or 0),
                "total_rows": int(st.get("total_rows") or 0),
                "size_mb": st.get("size_mb") or 0,
                "last_build": st.get("last_build"),
            },
            "rebuild": {
                "running": bool(rb["running"]),
                "last_message": rb["last_message"],
                "error": rb["error"],
            },
        }
    )


def _csv_safe(value: object) -> str:
    s = "" if value is None else str(value).replace("\x00", "")
    if s.lstrip()[:1] in {"=", "+", "-", "@"}:
        s = "'" + s
    return s


async def _export_csv(request: web.Request) -> web.Response:
    q = (request.query.get("q") or "").strip()
    try:
        limit = min(5000, max(1, int(request.query.get("limit") or "1000")))
    except ValueError:
        limit = 1000
    results = await asyncio.to_thread(_do_search, q, limit) if q else []

    headers: list[str] = []
    field_maps: list[dict] = []
    for item in results:
        f = item.get("fields") if isinstance(item.get("fields"), dict) else {}
        field_maps.append(f)
        for k in f.keys():
            ks = str(k)
            if ks not in headers:
                headers.append(ks)

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["source_file", "row_number"] + headers)
    for item, f in zip(results, field_maps):
        row_num = item.get("row") if isinstance(item.get("row"), int) else ""
        writer.writerow(
            [_csv_safe(item.get("file", "")), _csv_safe(row_num)]
            + [_csv_safe(f.get(k, "")) for k in headers]
        )
    body = codecs.BOM_UTF8 + buf.getvalue().encode("utf-8")
    return web.Response(
        body=body,
        content_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="numberfinder-results.csv"'},
    )


def create_app(
    *,
    token: str | None = None,
    web_token: str | None = None,
    allow_framing: bool | None = None,
) -> web.Application:
    cfg = config.get_config()
    effective_token = web_token if web_token is not None else token
    if effective_token is None or effective_token == "":
        effective_token = cfg.web_token or secrets.token_urlsafe(18)
    max_bytes = cfg.web_max_upload_mb * 1024 * 1024 + 512 * 1024

    app = web.Application(
        client_max_size=max_bytes,
        middlewares=[_error_middleware, _auth_middleware],
    )
    app[KEY_WEB_TOKEN] = effective_token
    app[KEY_CSRF_SECRET] = secrets.token_bytes(32)
    app[KEY_SESSIONS] = {}
    app[KEY_LOGIN_ATTEMPTS] = {}
    app[KEY_REBUILD_TASKS] = set()
    app[KEY_ALLOW_FRAMING] = (
        cfg.web_allow_framing if allow_framing is None else bool(allow_framing)
    )
    app[KEY_REBUILD_STATE] = {
        "running": False,
        "last_message": "آماده",
        "last_summary": None,
        "error": "",
    }

    async def _cleanup(a: web.Application) -> None:
        tasks = list(a[KEY_REBUILD_TASKS])
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    app.on_cleanup.append(_cleanup)

    app.router.add_get("/health", _health)
    app.router.add_get("/favicon.ico", _favicon)
    app.router.add_get("/login", _login_page)
    app.router.add_post("/login", _login_post)
    app.router.add_post("/logout", _logout)
    app.router.add_get("/", _dashboard)
    app.router.add_post("/upload", _upload_post)
    app.router.add_post("/rebuild", _rebuild_post)
    app.router.add_get("/api/status", _api_status)
    app.router.add_get("/export.csv", _export_csv)
    return app


async def _serve(host: str, port: int, token: str, allow_framing: bool = False) -> None:
    app = create_app(token=token, allow_framing=allow_framing)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()

    display_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    logger.info("پنل وب آماده است و روی %s:%s در حال شنود می‌باشد.", display_host, port)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        await stop.wait()
    finally:
        await runner.cleanup()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="پنل وب محلی NumberFinder")
    parser.add_argument("--host", default=None, help="مثلاً 127.0.0.1 یا 0.0.0.0")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--token", default=None, help="رمز ورود (یا متغیر WEB_TOKEN در .env)")
    parser.add_argument("--db-dir", default=None, help="مسیر پوشه داده (پیش‌فرض data)")
    parser.add_argument("--index", default=None, help="مسیر فایل ایندکس")
    parser.add_argument("--no-index", action="store_true", help="هنگام شروع ایندکس نساز")
    parser.add_argument("--allow-framing", action="store_true", help="اجازه به نمایش داخل iframe پیش‌نمایش")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    cfg = config.get_config()
    host = args.host or cfg.web_host
    port = args.port or cfg.web_port
    token = args.token or cfg.web_token or secrets.token_urlsafe(16)

    if args.db_dir:
        cfg.db_dir = args.db_dir
    if args.index:
        cfg.db_index = args.index

    data_dir = cfg.db_dir_path()
    data_dir.mkdir(parents=True, exist_ok=True)
    if not args.no_index:
        print("در حال بررسی آرشیوها و ساخت ایندکس دیتابیس محلی...", flush=True)
        if getattr(cfg, "auto_extract", False):
            try:
                extract_data.extract_all(progress=lambda m: print(m, flush=True))
            except Exception as exc:
                logger.warning("Auto-extract at startup failed: %s", exc)
        summary = dbsearch.rebuild(full=False)
        print(
            f"ایندکس آماده است: {summary.get('total_rows', 0)} ردیف "
            f"({summary.get('files_indexed', 0)} فایل ایندکس شد، {summary.get('files_skipped', 0)} رد شد).",
            flush=True,
        )

    print(f"آدرس پنل: http://{host}:{port}/", flush=True)
    print(f"رمز ورود به پنل (WEB_TOKEN): {token}", flush=True)
    try:
        asyncio.run(
            _serve(
                host,
                port,
                token,
                allow_framing=bool(args.allow_framing or cfg.web_allow_framing),
            )
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
