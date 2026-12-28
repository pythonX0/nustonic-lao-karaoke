import asyncio
import json
import os
import secrets
import psycopg
from psycopg.rows import dict_row
import string
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import qrcode
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, StreamingResponse, Response
from pydantic import BaseModel, Field
from admin import router as admin_router

DATABASE_URL = os.getenv("DATABASE_URL", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is required")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS rooms (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, host_token TEXT NOT NULL,
            created DOUBLE PRECISION NOT NULL, active BOOLEAN NOT NULL DEFAULT TRUE)""")
        c.execute("""CREATE TABLE IF NOT EXISTS songs (
            id BIGSERIAL PRIMARY KEY, room_code TEXT NOT NULL,
            title TEXT NOT NULL, video_id TEXT NOT NULL, guest TEXT NOT NULL,
            created DOUBLE PRECISION NOT NULL, status TEXT NOT NULL DEFAULT 'queued')""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_songs_room_status_id ON songs(room_code, status, id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_rooms_active_created ON rooms(active, created DESC)")

@asynccontextmanager
async def lifespan(app):
    init_db()
    yield

app = FastAPI(title="Nustonic Lao Karaoke", lifespan=lifespan)
app.include_router(admin_router)

def room_or_404(code):
    with db() as c:
        r = c.execute("SELECT * FROM rooms WHERE code=%s AND active=TRUE", (code,)).fetchone()
    if not r:
        raise HTTPException(404, "ບໍ່ພົບຫ້ອງ ຫຼື ຫ້ອງຖືກປິດແລ້ວ")
    return r

def song_rows(code):
    with db() as c:
        rows = c.execute("SELECT id,title,video_id,guest,status FROM songs WHERE room_code=%s AND status IN ('queued','playing') ORDER BY CASE status WHEN 'playing' THEN 0 ELSE 1 END, id", (code,)).fetchall()
    return [dict(x) for x in rows]

def host_check(code, token):
    r = room_or_404(code)
    if not token or not secrets.compare_digest(r["host_token"], token):
        raise HTTPException(403, "ສິດ Host ບໍ່ຖືກຕ້ອງ")
    return r

def advance_queue(code):
    # Serialize host skip/start actions per room to avoid two songs becoming "playing".
    with db() as c:
        c.execute("SELECT code FROM rooms WHERE code=%s AND active=TRUE FOR UPDATE", (code,))
        c.execute("UPDATE songs SET status='done' WHERE room_code=%s AND status='playing'", (code,))
        nxt = c.execute(
            "SELECT id FROM songs WHERE room_code=%s AND status='queued' ORDER BY id LIMIT 1",
            (code,)
        ).fetchone()
        if nxt:
            c.execute("UPDATE songs SET status='playing' WHERE id=%s", (nxt["id"],))
    return song_rows(code)

def youtube_id(url: str) -> Optional[str]:
    import re
    value = url.strip()
    patterns = [r"(?:youtube\.com/watch\?v=)([A-Za-z0-9_-]{11})",
                r"(?:youtu\.be/)([A-Za-z0-9_-]{11})",
                r"(?:youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
                r"(?:youtube\.com/embed/)([A-Za-z0-9_-]{11})"]
    for p in patterns:
        m = re.search(p, value)
        if m: return m.group(1)
    return None

class CreateRoom(BaseModel):
    name: str = Field(default="ງານປີໃໝ່ Nustonic", min_length=2, max_length=60)

class JoinRoom(BaseModel):
    nickname: str = Field(min_length=1, max_length=24)

class AddSong(BaseModel):
    nickname: str = Field(min_length=1, max_length=24)
    url: str = Field(min_length=8, max_length=500)

class HostAction(BaseModel):
    token: str
    song_id: Optional[int] = None

@app.get("/health")
async def health():
    try:
        with db() as c:
            c.execute("SELECT 1")
        return {"status": "ok", "database": "connected"}
    except Exception:
        raise HTTPException(503, "Database unavailable")

@app.get("/", response_class=HTMLResponse)
async def home():
    return HOME

@app.get("/r/{code}", response_class=HTMLResponse)
async def guest_page(code: str):
    room_or_404(code)
    return GUEST.replace("__ROOM__", code)

@app.get("/host/{code}", response_class=HTMLResponse)
async def host_page(code: str):
    room_or_404(code)
    return HOST.replace("__ROOM__", code)

@app.post("/api/rooms")
async def create_room(data: CreateRoom, request: Request):
    alphabet = string.ascii_uppercase + string.digits
    code = ''.join(secrets.choice(alphabet) for _ in range(6))
    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("INSERT INTO rooms(code,name,host_token,created) VALUES(%s,%s,%s,%s)", (code,data.name.strip(),token,time.time()))
    base = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return {"code":code,"name":data.name,"host_token":token,"guest_url":f"{base}/r/{code}","host_url":f"{base}/host/{code}?token={token}"}

@app.get("/api/rooms/{code}")
async def room_info(code: str):
    r = room_or_404(code)
    return {"code":code,"name":r["name"],"songs":song_rows(code)}

@app.get("/api/rooms/{code}/qr")
async def room_qr(code: str, request: Request):
    room_or_404(code)
    base = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    import io
    img = qrcode.make(f"{base}/r/{code}")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png")

@app.post("/api/rooms/{code}/join")
async def join_room(code: str, data: JoinRoom):
    room_or_404(code)
    return {"ok":True,"nickname":data.nickname.strip()}

@app.post("/api/rooms/{code}/songs")
async def add_song(code: str, data: AddSong):
    room_or_404(code)
    vid = youtube_id(data.url)
    if not vid: raise HTTPException(400, "ລິ້ງ YouTube ບໍ່ຖືກຕ້ອງ")
    with db() as c:
        duplicate = c.execute("SELECT id FROM songs WHERE room_code=%s AND video_id=%s AND status IN ('queued','playing') LIMIT 1", (code, vid)).fetchone()
        if duplicate:
            raise HTTPException(409, "ເພງນີ້ມີຢູ່ໃນຄິວແລ້ວ")
        count = c.execute("SELECT COUNT(*) AS count FROM songs WHERE room_code=%s AND status IN ('queued','playing')", (code,)).fetchone()["count"]
        if count >= 300: raise HTTPException(429, "ຄິວເພງເຕັມແລ້ວ")
        cur = c.execute("INSERT INTO songs(room_code,title,video_id,guest,created) VALUES(%s,%s,%s,%s,%s) RETURNING id",
                        (code, f"YouTube • {vid}", vid, data.nickname.strip(), time.time()))
        song_id = cur.fetchone()["id"]
    return {"ok":True,"id":song_id}

@app.get("/api/rooms/{code}/events")
async def events(code: str):
    room_or_404(code)
    async def stream():
        previous = None
        while True:
            try:
                current = json.dumps({"type":"queue","songs":song_rows(code)}, ensure_ascii=False)
                if current != previous:
                    yield "data: " + current + "\n\n"
                    previous = current
                else:
                    yield 'data: {"type":"ping"}\n\n'
            except HTTPException:
                yield 'event: room_closed\ndata: {}\n\n'
                break
            await asyncio.sleep(3)
    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no","Connection":"keep-alive"}
    )

@app.post("/api/rooms/{code}/skip")
async def skip_song(code: str, data: HostAction):
    host_check(code, data.token)
    return {"songs": advance_queue(code)}

@app.post("/api/rooms/{code}/start-next")
async def start_next(code: str, data: HostAction):
    host_check(code, data.token)
    return {"songs": advance_queue(code)}

@app.post("/api/rooms/{code}/remove")
async def remove_song(code: str, data: HostAction):
    host_check(code,data.token)
    if data.song_id is None: raise HTTPException(400,"song_id required")
    with db() as c: c.execute("DELETE FROM songs WHERE id=%s AND room_code=%s",(data.song_id,code))
    return {"songs":song_rows(code)}

@app.post("/api/rooms/{code}/close")
async def close_room(code: str, data: HostAction):
    host_check(code,data.token)
    with db() as c: c.execute("UPDATE rooms SET active=FALSE WHERE code=%s",(code,))
    return {"ok":True}

@app.post("/api/rooms/{code}/clear-queue")
async def clear_queue(code: str, data: HostAction):
    host_check(code, data.token)
    with db() as c:
        c.execute(
            "DELETE FROM songs WHERE room_code=%s AND status IN ('queued','playing')",
            (code,)
        )
    return {"songs": song_rows(code)}

@app.post("/api/rooms/{code}/history")
async def room_history(code: str, data: HostAction):
    host_check(code, data.token)
    with db() as c:
        total = c.execute(
            "SELECT COUNT(*) AS total FROM songs WHERE room_code=%s",
            (code,)
        ).fetchone()["total"]
        completed = c.execute(
            "SELECT COUNT(*) AS total FROM songs WHERE room_code=%s AND status='done'",
            (code,)
        ).fetchone()["total"]
        guests = c.execute(
            """SELECT guest, COUNT(*) AS requests
               FROM songs WHERE room_code=%s
               GROUP BY guest ORDER BY requests DESC, guest ASC LIMIT 10""",
            (code,)
        ).fetchall()
        history = c.execute(
            """SELECT id, title, video_id, guest, status, created
               FROM songs WHERE room_code=%s AND status='done'
               ORDER BY id DESC LIMIT 100""",
            (code,)
        ).fetchall()
    return {
        "total_songs": total,
        "completed_songs": completed,
        "guest_stats": [dict(x) for x in guests],
        "history": [dict(x) for x in history]
    }

HOME = r"""<!doctype html><html lang="lo"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Nustonic Lao Karaoke</title><link rel="stylesheet" href="/style.css"></head><body><main class="landing"><div class="brand">NUSTONIC <span>♫</span></div><div class="eyebrow">NEW YEAR • MUSIC • FRIENDS</div><h1>ຄືນນີ້…<br><em>ຮ້ອງໃຫ້ສຸດສຽງ!</em></h1><p class="lead">ສ້າງຫ້ອງ Karaoke ແລ້ວແບ່ງ QR Code ໃຫ້ໝູ່ໆ ເພີ່ມເພງຈາກ YouTube ໄດ້ທັນທີ.</p><section class="panel"><label>ຊື່ງານ / ຊື່ຫ້ອງ</label><input id="roomName" value="ງານປີໃໝ່ Nustonic"><button id="create">✦ ສ້າງຫ້ອງ Karaoke</button><div id="msg" class="muted"></div></section><footer>Scan, Add, Sing, Enjoy! · Powered by Nustonic</footer></main><script>document.querySelector('#create').onclick=async()=>{let b=document.querySelector('#create'),m=document.querySelector('#msg');b.disabled=true;m.textContent='ກຳລັງສ້າງຫ້ອງ…';try{let r=await fetch('/api/rooms',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:document.querySelector('#roomName').value})});let d=await r.json();if(!r.ok)throw Error(d.detail||'Error');location.href=d.host_url}catch(e){m.textContent=e.message;b.disabled=false}}</script></body></html>"""

GUEST = r"""<!doctype html><html lang="lo"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Join Karaoke</title><link rel="stylesheet" href="/style.css"></head><body><main class="guest"><div class="brand">NUSTONIC <span>♫</span></div><h1>ເພີ່ມເພງທີ່ທ່ານມັກ</h1><p class="muted">ຫ້ອງ <b id="roomCode">__ROOM__</b> · ສົ່ງເພງເຂົ້າຄິວກາງໄດ້ເລີຍ</p><section class="panel"><label>ຊື່ຫຼິ້ນຂອງທ່ານ</label><input id="nick" maxlength="24" placeholder="ຕົວຢ່າງ: ນ້ອຍ"><label>ວາງລິ້ງ YouTube</label><input id="url" placeholder="https://youtu.be/..."><button id="add">＋ ເພີ່ມເພງເຂົ້າຄິວ</button><div id="msg" class="muted"></div></section><section class="panel"><h2>🎶 ຄິວເພງຕອນນີ້</h2><div id="queue"></div></section><footer>Powered by Nustonic</footer></main><script>
const room='__ROOM__';const nick=document.querySelector('#nick');nick.value=localStorage.getItem('nustonicNick')||'';async function load(s){document.querySelector('#queue').innerHTML=s.length?s.map((x,i)=>'<div class="song"><span>'+(i+1)+'. '+esc(x.title)+'</span><small>'+esc(x.guest)+(x.status==='playing'?' · ກຳລັງຫຼິ້ນ':'')+'</small></div>').join(''):'<p class="muted">ຍັງບໍ່ມີເພງ — ເປັນຄົນທຳອິດເລີຍ!</p>'}function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}fetch('/api/rooms/'+room).then(r=>r.json()).then(d=>load(d.songs));new EventSource('/api/rooms/'+room+'/events').onmessage=e=>{let d=JSON.parse(e.data);if(d.songs)load(d.songs)};document.querySelector('#add').onclick=async()=>{let m=document.querySelector('#msg'),n=nick.value.trim(),u=document.querySelector('#url').value.trim();if(!n||!u){m.textContent='ກະລຸນາໃສ່ຊື່ ແລະ YouTube URL';return}let b=document.querySelector('#add');b.disabled=true;try{let r=await fetch('/api/rooms/'+room+'/songs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({nickname:n,url:u})}),d=await r.json();if(!r.ok)throw Error(d.detail);localStorage.setItem('nustonicNick',n);document.querySelector('#url').value='';m.textContent='ເພີ່ມເພງສຳເລັດ!';}catch(e){m.textContent=e.message}b.disabled=false}</script></body></html>"""

HOST = r"""<!doctype html><html lang="lo"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Karaoke Host</title><link rel="stylesheet" href="/style.css"><script src="https://www.youtube.com/iframe_api"></script></head><body><main class="host"><header class="hosthead"><div><div class="brand">NUSTONIC <span>♫</span></div><h1 id="roomName">ຫ້ອງ Karaoke</h1><p class="muted">ລະຫັດຫ້ອງ: __ROOM__</p><button class="secondary" id="copyGuest">🔗 ຄັດລອກລິ້ງແຂກ</button></div><div class="qrbox"><img src="/api/rooms/__ROOM__/qr" alt="QR Code"><small>ສະແກນເພື່ອເພີ່ມເພງ</small></div></header><section class="playerbox"><div id="player"></div><div id="empty" class="empty">🎤<br>ພ້ອມຮ້ອງເພງແລ້ວບໍ?</div><div class="controls"><button id="play">▶ ຫຼິ້ນ</button><button class="secondary" id="pause">Ⅱ ພັກ</button><button class="secondary" id="skip">⏭ ຂ້າມເພງ</button></div></section><section class="panel"><div class="row"><h2>🎵 ລາຍການເພງ</h2><span id="count" class="pill">0 ເພງ</span></div><div id="queue"></div><div class="controls"><button class="secondary" id="clearQueue">🗑 ລ້າງຄິວທັງໝົດ</button><button class="secondary" id="closeRoom">🔒 ປິດຫ້ອງ</button></div><p id="hostMsg" class="muted"></p></section><section class="panel"><div class="row"><h2>📊 ສະຖິຕິ & ປະຫວັດເພງ</h2><button class="secondary" id="loadHistory">ເບິ່ງປະຫວັດ</button></div><div class="stats"><div class="stat"><strong id="totalSongs">—</strong><small>ເພງທັງໝົດ</small></div><div class="stat"><strong id="completedSongs">—</strong><small>ເພງຈົບແລ້ວ</small></div></div><h3>🏆 ຜູ້ຂໍເພງຫຼາຍສຸດ</h3><div id="guestStats" class="muted">ກົດ “ເບິ່ງປະຫວັດ” ເພື່ອໂຫຼດຂໍ້ມູນ</div><h3>🕘 ເພງທີ່ຫຼິ້ນຈົບ</h3><div id="historyList" class="muted"></div></section><footer>Powered by Nustonic</footer></main><script>
const room='__ROOM__',token=new URLSearchParams(location.search).get('token');let player,ready=false,current=null,songs=[];function api(path,body={}){return fetch('/api/rooms/'+room+'/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...body,token})}).then(async r=>{let d=await r.json();if(!r.ok)throw Error(d.detail);return d})}function render(){document.querySelector('#count').textContent=songs.length+' ເພງ';document.querySelector('#queue').innerHTML=songs.length?songs.map((s,i)=>'<div class="song"><span>'+(i+1)+'. '+esc(s.title)+'</span><small>'+esc(s.guest)+' <button class="tiny" onclick="removeSong('+s.id+')">ລຶບ</button></small></div>').join(''):'<p class="muted">ລໍຖ້າແຂກເພີ່ມເພງ…</p>';let now=songs.find(x=>x.status==='playing');if(now&&now.id!==current){current=now.id;if(ready){document.querySelector('#empty').style.display='none';player.loadVideoById(now.video_id)}}if(!now){current=null;document.querySelector('#empty').style.display='grid'}}function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}window.removeSong=id=>api('remove',{song_id:id}).catch(alert);function onYouTubeIframeAPIReady(){player=new YT.Player('player',{height:'100%',width:'100%',videoId:'',playerVars:{autoplay:1,controls:1,rel:0},events:{onReady:()=>{ready=true;let now=songs.find(x=>x.status==='playing');if(now){current=now.id;document.querySelector('#empty').style.display='none';player.cueVideoById(now.video_id)}},onStateChange:e=>{if(e.data===YT.PlayerState.ENDED)api('start-next').catch(console.error)},onError:e=>{console.warn('YouTube player error',e.data);document.querySelector('#empty').textContent='ວິດີໂອນີ້ບໍ່ສາມາດຫຼິ້ນໄດ້ — ກະລຸນາຂ້າມເພງ'}}})}window.onYouTubeIframeAPIReady=onYouTubeIframeAPIReady;fetch('/api/rooms/'+room).then(r=>r.json()).then(d=>{document.querySelector('#roomName').textContent=d.name;songs=d.songs;render()});new EventSource('/api/rooms/'+room+'/events').onmessage=e=>{let d=JSON.parse(e.data);if(d.songs){songs=d.songs;render()}};document.querySelector('#play').onclick=()=>{let now=songs.find(x=>x.status==='playing');if(now){if(ready)player.playVideo();return}api('start-next').catch(alert)};document.querySelector('#pause').onclick=()=>{if(ready)player.pauseVideo()};document.querySelector('#skip').onclick=()=>api('skip').catch(alert);document.querySelector('#copyGuest').onclick=async()=>{let url=location.origin+'/r/'+room;try{await navigator.clipboard.writeText(url);document.querySelector('#hostMsg').textContent='ຄັດລອກລິ້ງແຂກແລ້ວ: '+url}catch(e){prompt('ຄັດລອກລິ້ງນີ້',url)}};document.querySelector('#clearQueue').onclick=async()=>{if(!confirm('ຕ້ອງການລ້າງເພງທີ່ຄ້າງຢູ່ໃນຄິວທັງໝົດບໍ?'))return;try{let d=await api('clear-queue');songs=d.songs;current=null;if(ready)player.stopVideo();render();document.querySelector('#hostMsg').textContent='ລ້າງຄິວສຳເລັດ'}catch(e){alert(e.message)}};document.querySelector('#closeRoom').onclick=async()=>{if(!confirm('ປິດຫ້ອງ Karaoke ນີ້ບໍ? ແຂກຈະເຂົ້າຫ້ອງບໍ່ໄດ້ອີກ.'))return;try{await api('close');document.querySelector('main').innerHTML='<section class="panel"><h1>ປິດຫ້ອງແລ້ວ</h1><p class="muted">ຫ້ອງ Karaoke ນີ້ຖືກປິດສຳເລັດ.</p><a href="/">ກັບໜ້າຫຼັກ</a></section>'}catch(e){alert(e.message)}};document.querySelector('#loadHistory').onclick=async()=>{let b=document.querySelector('#loadHistory');b.disabled=true;try{let d=await api('history');document.querySelector('#totalSongs').textContent=d.total_songs;document.querySelector('#completedSongs').textContent=d.completed_songs;document.querySelector('#guestStats').innerHTML=d.guest_stats.length?d.guest_stats.map((x,i)=>'<div class="history-item">'+(i+1)+'. '+esc(x.guest)+' <small>'+x.requests+' ເພງ</small></div>').join(''):'ຍັງບໍ່ມີຂໍ້ມູນ';document.querySelector('#historyList').innerHTML=d.history.length?d.history.map(x=>'<div class="history-item">'+esc(x.title)+'<small>ຜູ້ຂໍ: '+esc(x.guest)+'</small></div>').join(''):'ຍັງບໍ່ມີເພງທີ່ຫຼິ້ນຈົບ'}catch(e){alert(e.message)}b.disabled=false};</script></body></html>"""

@app.get("/style.css")
async def style():
    return Response(CSS, media_type="text/css")

CSS = """@import url('https://fonts.googleapis.com/css2?family=Noto+Sans+Lao:wght@400;500;600;700;800&display=swap');:root{color-scheme:dark;--bg:#090713;--panel:#171329;--muted:#aaa4c4;--pink:#ff4bd8;--blue:#5ce1ff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 80% 0%,#32124d 0,transparent 42%),radial-gradient(ellipse at 0% 80%,#101d48 0,transparent 40%),var(--bg);color:#fff;font-family:'Noto Sans Lao',sans-serif;min-height:100vh}main{width:min(100% - 32px,1000px);margin:auto;padding:42px 0}.landing{max-width:720px;text-align:center;padding-top:9vh}.brand{font-weight:800;letter-spacing:3px;color:#fff}.brand span{color:var(--pink);font-size:1.5em}.eyebrow{margin-top:55px;color:var(--blue);letter-spacing:4px;font-size:12px}h1{font-size:clamp(32px,7vw,64px);line-height:1.25;margin:16px 0}h1 em{font-style:normal;background:linear-gradient(90deg,var(--pink),var(--blue));-webkit-background-clip:text;color:transparent}.lead,.muted{color:var(--muted);line-height:1.8}.panel,.playerbox{background:#171329dd;border:1px solid #51416d;border-radius:22px;padding:24px;margin:24px 0;box-shadow:0 16px 50px #0005}label{display:block;text-align:left;color:#d9d3ee;margin:12px 0 8px}input{width:100%;padding:15px;border-radius:12px;border:1px solid #51416d;background:#0e0b1a;color:white;font:inherit;margin-bottom:12px}button{background:linear-gradient(100deg,#d82fc0,#6d63ff);border:0;border-radius:12px;padding:14px 20px;color:white;font:700 15px inherit;cursor:pointer}button:disabled{opacity:.5}.panel>button{width:100%}.secondary{background:#342d4e}.tiny{padding:5px 10px;font-size:12px;background:#45375e;margin-left:8px}.song{display:flex;justify-content:space-between;gap:10px;padding:13px 0;border-bottom:1px solid #39314f}.song small{color:var(--muted);white-space:nowrap}.guest{max-width:650px}.hosthead{display:flex;justify-content:space-between;gap:20px;align-items:center}.qrbox{background:white;color:#151122;border-radius:16px;padding:12px;text-align:center}.qrbox img{width:145px;display:block}.qrbox small{display:block;margin-top:6px}.playerbox{padding:14px}.playerbox #player{width:100%;aspect-ratio:16/9}.empty{min-height:240px;display:grid;place-content:center;text-align:center;font-size:32px;color:var(--blue)}.controls{display:flex;gap:10px;flex-wrap:wrap;padding:10px 0}.row{display:flex;align-items:center;justify-content:space-between}.pill{color:var(--blue)}footer{text-align:center;color:#77718f;padding:30px;font-size:13px}.stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:18px 0}.stat{background:#0e0b1a;border:1px solid #51416d;border-radius:14px;padding:16px}.stat strong{display:block;font-size:28px;color:var(--blue)}.stat small{color:var(--muted)}h3{font-size:15px;color:#ded8f2;margin-top:22px}.history-item{padding:10px 0;border-bottom:1px solid #39314f}.history-item small{display:block;color:var(--muted)}@media(max-width:560px){main{padding-top:24px}.hosthead{align-items:flex-start}.qrbox img{width:105px}.panel{padding:18px}.song{display:block}.song small{display:block;margin-top:5px}}"""
