import hashlib
import hmac
import html
import os
import secrets
import time
from urllib.parse import parse_qs

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()
COOKIE_NAME = "nustonic_admin"
SESSION_TTL = 8 * 60 * 60


def _db():
    url = os.getenv("DATABASE_URL", "")
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(url, row_factory=dict_row)


def _secret():
    value = os.getenv("ADMIN_SESSION_SECRET", "")
    if len(value) < 32:
        raise HTTPException(503, "Admin session is not configured")
    return value.encode("utf-8")


def _make_session():
    payload = f"{int(time.time())}.{secrets.token_urlsafe(32)}"
    signature = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def _valid_session(request: Request):
    value = request.cookies.get(COOKIE_NAME, "")
    try:
        timestamp, nonce, signature = value.split(".", 2)
        payload = f"{timestamp}.{nonce}"
        expected = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
        age = int(time.time()) - int(timestamp)
        return 0 <= age <= SESSION_TTL and hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, HTTPException):
        return False


def _require_admin(request: Request):
    if not _valid_session(request):
        raise HTTPException(401, "Admin login required")


def _page(title, body):
    return f"""<!doctype html><html lang="lo"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · Nustonic Admin</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#090713;color:#fff;font-family:Arial,'Noto Sans Lao',sans-serif}}
main{{width:min(1100px,calc(100% - 28px));margin:30px auto}}.brand{{font-weight:800;letter-spacing:2px;color:#ff4bd8}}
.panel,.stat{{background:#171329;border:1px solid #51416d;border-radius:16px;padding:18px;margin:16px 0}}
h1{{font-size:28px}}h2{{font-size:19px}}.muted,small{{color:#aaa4c4}}input{{width:100%;padding:14px;border-radius:10px;border:1px solid #51416d;background:#0e0b1a;color:#fff;margin:8px 0 14px}}
button{{padding:10px 14px;border:0;border-radius:9px;background:linear-gradient(100deg,#d82fc0,#6d63ff);color:white;font-weight:bold;cursor:pointer}}
.secondary{{background:#342d4e}}.danger{{background:#9c315f}}.grid{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}}
.stat strong{{display:block;font-size:28px;color:#5ce1ff}}.stat span{{font-size:13px;color:#aaa4c4}}
table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{padding:11px 8px;border-bottom:1px solid #39314f;text-align:left;vertical-align:middle}}
td form{{display:inline-block;margin:2px}}.status{{color:#5ce1ff}}.actions{{white-space:nowrap}}
a{{color:#5ce1ff}}.login{{max-width:440px;margin:12vh auto}}.notice{{color:#ff9bcf}}
@media(max-width:700px){{.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}table{{font-size:12px}}th,td{{padding:8px 5px}}.actions button{{padding:7px;font-size:11px}}}}
</style></head><body><main><div class="brand">NUSTONIC ♫ · ADMIN</div>{body}</main></body></html>"""


@router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    if _valid_session(request):
        return RedirectResponse("/admin", status_code=303)
    body = """<section class="panel login"><h1>Admin Login</h1>
<p class="muted">ເຂົ້າສູ່ລະບົບຈັດການ Nustonic Lao Karaoke</p>
<form method="post" action="/admin/login">
<label>Admin Password</label><input type="password" name="password" required autocomplete="current-password">
<button type="submit">Login</button></form></section>"""
    return HTMLResponse(_page("Admin Login", body))


@router.post("/admin/login")
async def admin_login(request: Request):
    configured = os.getenv("ADMIN_PASSWORD", "")
    if not configured or len(_secret()) < 32:
        raise HTTPException(503, "Set ADMIN_PASSWORD and ADMIN_SESSION_SECRET in hosting environment")
    raw = (await request.body()).decode("utf-8", errors="replace")
    password = parse_qs(raw).get("password", [""])[0]
    if not hmac.compare_digest(password.encode("utf-8"), configured.encode("utf-8")):
        body = """<section class="panel login"><h1>Login failed</h1><p class="notice">ລະຫັດຜ່ານບໍ່ຖືກຕ້ອງ</p><a href="/admin/login">ລອງໃໝ່</a></section>"""
        return HTMLResponse(_page("Login failed", body), status_code=401)
    response = RedirectResponse("/admin", status_code=303)
    response.set_cookie(
        COOKIE_NAME, _make_session(), max_age=SESSION_TTL, httponly=True,
        secure=request.url.scheme == "https", samesite="strict", path="/admin"
    )
    return response


@router.post("/admin/logout")
async def admin_logout():
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/admin")
    return response


@router.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    _require_admin(request)
    with _db() as conn:
        stats = conn.execute("""SELECT
            (SELECT COUNT(*) FROM rooms) AS total_rooms,
            (SELECT COUNT(*) FROM rooms WHERE active=TRUE) AS active_rooms,
            (SELECT COUNT(*) FROM rooms WHERE active=FALSE) AS closed_rooms,
            (SELECT COUNT(*) FROM songs) AS total_songs,
            (SELECT COUNT(*) FROM songs WHERE status='queued') AS queued_songs,
            (SELECT COUNT(*) FROM songs WHERE status='playing') AS playing_songs,
            (SELECT COUNT(*) FROM songs WHERE status='done') AS done_songs""").fetchone()
        rooms = conn.execute("""SELECT r.code,r.name,r.created,r.active,
            COUNT(s.id) AS song_count
            FROM rooms r LEFT JOIN songs s ON s.room_code=r.code
            GROUP BY r.code ORDER BY r.created DESC LIMIT 50""").fetchall()

    labels = [
        ("ຫ້ອງທັງໝົດ", "total_rooms"),
        ("ຫ້ອງເປີດ", "active_rooms"),
        ("ຫ້ອງປິດ", "closed_rooms"),
        ("ເພງທັງໝົດ", "total_songs"),
        ("ລໍຖ້າ", "queued_songs"),
        ("ກຳລັງຫຼິ້ນ", "playing_songs"),
        ("ສິ້ນສຸດແລ້ວ", "done_songs"),
    ]
    cards = "".join(
        f'<div class="stat"><strong>{int(stats[key])}</strong><span>{label}</span></div>'
        for label, key in labels
    )
    rows = []
    for room in rooms:
        code = html.escape(room["code"])
        name = html.escape(room["name"])
        status = "ເປີດ" if room["active"] else "ປິດ"
        action = "close" if room["active"] else "reopen"
        action_label = "ປິດຫ້ອງ" if room["active"] else "ເປີດຄືນ"
        action_class = "danger" if room["active"] else "secondary"
        rows.append(
            f'<tr><td>{code}</td><td>{name}</td><td class="status">{status}</td>'
            f'<td>{int(room["song_count"])}</td><td class="actions">'
            f'<form method="post" action="/admin/rooms/{code}/{action}">'
            f'<button class="{action_class}" type="submit">{action_label}</button></form></td></tr>'
        )
    table_rows = "".join(rows) or '<tr><td colspan="5">ຍັງບໍ່ມີຫ້ອງ</td></tr>'
    body = f"""<header style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
<div><h1>Admin Dashboard</h1><p class="muted">ສະຖິຕິລວມຂອງ Nustonic Lao Karaoke</p></div>
<form method="post" action="/admin/logout"><button class="secondary">Logout</button></form></header>
<section class="grid">{cards}</section>
<section class="panel"><h2>Room Management</h2><p class="muted">ສະແດງ 50 ຫ້ອງລ່າສຸດ · ບໍ່ສະແດງ Host Token</p>
<div style="overflow-x:auto"><table><thead><tr><th>Code</th><th>Room</th><th>Status</th><th>Songs</th><th>Action</th></tr></thead>
<tbody>{table_rows}</tbody></table></div></section>
<p class="muted">Phase 7 · Admin foundation · Powered by Nustonic</p>"""
    return HTMLResponse(_page("Dashboard", body))


@router.post("/admin/rooms/{code}/close")
async def admin_close_room(code: str, request: Request):
    _require_admin(request)
    with _db() as conn:
        result = conn.execute("UPDATE rooms SET active=FALSE WHERE code=%s", (code,))
        if result.rowcount == 0:
            raise HTTPException(404, "Room not found")
    return RedirectResponse("/admin", status_code=303)


@router.post("/admin/rooms/{code}/reopen")
async def admin_reopen_room(code: str, request: Request):
    _require_admin(request)
    with _db() as conn:
        result = conn.execute("UPDATE rooms SET active=TRUE WHERE code=%s", (code,))
        if result.rowcount == 0:
            raise HTTPException(404, "Room not found")
    return RedirectResponse("/admin", status_code=303)
