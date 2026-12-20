import os
import re
import json
import asyncio
import random
from datetime import datetime
from collections import deque
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat
from telethon.errors import FloodWaitError, SessionPasswordNeededError

# ============================================================
# GLOBAL STATE
# ============================================================
LOGS = deque(maxlen=300)
SESSION_FILE = "session.txt"
CONFIG_FILE = "config.json"
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "")
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")

STATE = {
    "client": None,
    "me": None,
    "connected": False,
    "forwarding": False,
    "stop_flag": False,
    "schedule_stop": False,
    "chats": [],
    "posts": [],
    "next_post_index": 0,
    "config": {
        "api_id": "",
        "api_hash": "",
        "phone": "",
        "delay_min": 30,
        "delay_max": 90,
        "seq_delay": 15,
        "mode": "blast",
        "drop_author": True,
        "schedule_enabled": False,
        "schedule_interval": 15,
        "selected_chats": [],
    },
}


def log(msg: str):
    t = datetime.now().strftime("%H:%M:%S")
    line = f"[{t}] {msg}"
    LOGS.append(line)
    try:
        print(line, flush=True)
    except Exception:
        pass


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "config" in data:
                STATE["config"].update(data["config"])
            STATE["posts"] = data.get("posts", [])
            STATE["next_post_index"] = data.get("next_post_index", 0)
        except Exception as e:
            log(f"config load error: {e}")


def save_config():
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "config": STATE["config"],
                "posts": STATE["posts"],
                "next_post_index": STATE["next_post_index"],
            }, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"config save error: {e}")


def load_session_string() -> str:
    env_s = os.environ.get("TG_SESSION", "").strip()
    if env_s:
        return env_s
    if os.path.exists(SESSION_FILE):
        try:
            return open(SESSION_FILE, "r", encoding="utf-8").read().strip()
        except Exception:
            pass
    return ""


def save_session_string(s: str):
    try:
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            f.write(s)
    except Exception as e:
        log(f"session save error: {e}")


# ============================================================
# AUTO PING — giữ Render không sleep
# ============================================================
async def auto_ping_loop():
    if not RENDER_URL:
        log("ℹ️ RENDER_EXTERNAL_URL không có → bỏ qua self-ping (local mode)")
        return
    url = RENDER_URL.rstrip("/") + "/ping"
    log(f"🔁 Self-ping bắt đầu → {url}")
    async with httpx.AsyncClient(timeout=20) as client:
        while True:
            try:
                r = await client.get(url)
                if r.status_code != 200:
                    log(f"ping → HTTP {r.status_code}")
            except Exception as e:
                log(f"ping error: {e}")
            await asyncio.sleep(60)


# ============================================================
# LIFESPAN
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    load_config()
    log("🟢 App khởi động")
    s = load_session_string()
    if s:
        log(f"📌 Tìm thấy session ({len(s)} chars)")
    ping_task = asyncio.create_task(auto_ping_loop())
    try:
        yield
    finally:
        ping_task.cancel()
        STATE["stop_flag"] = True
        STATE["schedule_stop"] = True
        if STATE["client"]:
            try:
                await STATE["client"].disconnect()
            except Exception:
                pass


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if WEB_PASSWORD and request.url.path.startswith("/api"):
        if request.headers.get("X-Password", "") != WEB_PASSWORD:
            return JSONResponse({"detail": "Sai mật khẩu"}, status_code=401)
    return await call_next(request)


# ============================================================
# HELPERS
# ============================================================
def parse_post_link(link: str):
    m = re.match(r'https?://t\.me/(?:c/)?([^/]+)/(\d+)', link.strip())
    if not m:
        raise ValueError(f"Link không hợp lệ: {link}")
    chat_part, msg_id = m.group(1), int(m.group(2))
    chat_id = int(f"-100{chat_part}") if chat_part.isdigit() else chat_part
    return chat_id, msg_id


async def ensure_connected() -> bool:
    if not STATE["client"]:
        return False
    if not STATE["client"].is_connected():
        try:
            await STATE["client"].connect()
            log("🔄 Đã reconnect")
        except Exception as e:
            log(f"❌ Reconnect lỗi: {e}")
            return False
    return True


async def forward_one(link: str, target_id: int, drop_author: bool):
    try:
        await ensure_connected()
        src_chat, msg_id = parse_post_link(link)
        src = await STATE["client"].get_entity(src_chat)
        tgt = await STATE["client"].get_entity(target_id)
        await STATE["client"].forward_messages(
            entity=tgt, messages=msg_id,
            from_peer=src, drop_author=drop_author,
        )
        return True, "OK"
    except FloodWaitError as e:
        return False, f"Flood wait {e.seconds}s"
    except Exception as e:
        return False, str(e)


async def get_chats_list():
    dialogs = await STATE["client"].get_dialogs(limit=200)
    result = []
    for d in dialogs:
        e = d.entity
        if isinstance(e, (Channel, Chat)):
            kind = "Nhóm"
            if isinstance(e, Channel):
                if getattr(e, "broadcast", False):
                    kind = "Kênh"
                elif getattr(e, "megagroup", False):
                    kind = "Super Group"
                else:
                    kind = "Kênh"
            result.append({
                "id": d.id,
                "title": d.name or "Không tên",
                "username": getattr(e, "username", None),
                "kind": kind,
            })
    return result


# ============================================================
# MODELS
# ============================================================
class LoginReq(BaseModel):
    api_id: str
    api_hash: str
    phone: str


class CodeReq(BaseModel):
    code: str


class PasswordReq(BaseModel):
    password: str


class PostReq(BaseModel):
    link: str


class StartReq(BaseModel):
    mode: str = "blast"
    seq_delay: int = 15
    drop_author: bool = True
    schedule_enabled: bool = False
    schedule_interval: int = 15


# ============================================================
# API: AUTH
# ============================================================
@app.post("/api/login")
async def api_login(req: LoginReq):
    try:
        api_id = int(req.api_id)
    except ValueError:
        raise HTTPException(400, "api_id phải là số")

    session_str = load_session_string()
    STATE["client"] = TelegramClient(
        StringSession(session_str) if session_str else StringSession(),
        api_id, req.api_hash,
        device_model="WebForwarder", system_version="Linux", app_version="3.0",
    )
    await STATE["client"].connect()

    if await STATE["client"].is_user_authorized():
        STATE["me"] = await STATE["client"].get_me()
        STATE["connected"] = True
        STATE["config"]["api_id"] = req.api_id
        STATE["config"]["api_hash"] = req.api_hash
        STATE["config"]["phone"] = req.phone
        save_session_string(STATE["client"].session.save())
        save_config()
        log(f"✅ Đăng nhập: {STATE['me'].first_name or ''}")
        return {"status": "logged_in", "name": STATE["me"].first_name or ""}

    await STATE["client"].send_code_request(req.phone)
    STATE["config"]["api_id"] = req.api_id
    STATE["config"]["api_hash"] = req.api_hash
    STATE["config"]["phone"] = req.phone
    log("📱 Đã gửi OTP")
    return {"status": "need_code"}


@app.post("/api/verify")
async def api_verify(req: CodeReq):
    if not STATE["client"]:
        raise HTTPException(400, "Chưa gọi /api/login")
    try:
        await STATE["client"].sign_in(STATE["config"]["phone"], req.code.strip())
    except SessionPasswordNeededError:
        return {"status": "need_2fa"}
    except Exception as e:
        raise HTTPException(400, str(e))
    STATE["me"] = await STATE["client"].get_me()
    STATE["connected"] = True
    save_session_string(STATE["client"].session.save())
    log(f"✅ Đăng nhập: {STATE['me'].first_name or ''}")
    return {"status": "logged_in", "name": STATE["me"].first_name or ""}


@app.post("/api/verify-2fa")
async def api_verify_2fa(req: PasswordReq):
    if not STATE["client"]:
        raise HTTPException(400, "Chưa login")
    try:
        await STATE["client"].sign_in(password=req.password)
    except Exception as e:
        raise HTTPException(400, str(e))
    STATE["me"] = await STATE["client"].get_me()
    STATE["connected"] = True
    save_session_string(STATE["client"].session.save())
    log(f"✅ Đăng nhập (2FA): {STATE['me'].first_name or ''}")
    return {"status": "logged_in", "name": STATE["me"].first_name or ""}


# ============================================================
# API: CHATS
# ============================================================
@app.get("/api/chats")
async def api_chats():
    if not STATE["connected"]:
        raise HTTPException(400, "Chưa đăng nhập")
    STATE["chats"] = await get_chats_list()
    log(f"📂 Load {len(STATE['chats'])} chat")
    return {"chats": STATE["chats"]}


# ============================================================
# API: POSTS
# ============================================================
@app.get("/api/posts")
async def api_posts():
    return {"posts": STATE["posts"], "next_index": STATE["next_post_index"]}


@app.post("/api/posts")
async def api_add_post(req: PostReq):
    link = req.link.strip()
    if not re.match(r'https?://t\.me/(?:c/)?([^/]+)/(\d+)', link):
        raise HTTPException(400, "Link không hợp lệ")
    for p in STATE["posts"]:
        if p["link"] == link:
            raise HTTPException(400, "Link đã tồn tại")
    STATE["posts"].append({"link": link, "text": "", "cached": False})
    save_config()
    log(f"➕ Thêm link: {link}")
    return {"posts": STATE["posts"]}


@app.delete("/api/posts/{idx}")
async def api_del_post(idx: int):
    if idx < 0 or idx >= len(STATE["posts"]):
        raise HTTPException(400, "Index không hợp lệ")
    removed = STATE["posts"].pop(idx)
    if STATE["next_post_index"] >= len(STATE["posts"]):
        STATE["next_post_index"] = 0
    save_config()
    log(f"🗑️ Xoá: {removed['link']}")
    return {"posts": STATE["posts"]}


@app.post("/api/posts/{idx}/up")
async def api_move_up(idx: int):
    if idx <= 0 or idx >= len(STATE["posts"]):
        raise HTTPException(400, "Không thể di chuyển")
    STATE["posts"][idx], STATE["posts"][idx-1] = STATE["posts"][idx-1], STATE["posts"][idx]
    save_config()
    return {"posts": STATE["posts"]}


@app.post("/api/posts/{idx}/down")
async def api_move_down(idx: int):
    if idx < 0 or idx >= len(STATE["posts"]) - 1:
        raise HTTPException(400, "Không thể di chuyển")
    STATE["posts"][idx], STATE["posts"][idx+1] = STATE["posts"][idx+1], STATE["posts"][idx]
    save_config()
    return {"posts": STATE["posts"]}


@app.post("/api/posts/clear")
async def api_clear_posts():
    STATE["posts"] = []
    STATE["next_post_index"] = 0
    save_config()
    log("🧹 Đã xoá toàn bộ bài")
    return {"ok": True}


@app.post("/api/posts/verify-all")
async def api_verify_all():
    if not STATE["connected"]:
        raise HTTPException(400, "Chưa đăng nhập")
    count = 0
    for p in STATE["posts"]:
        if p.get("cached"):
            continue
        try:
            chat_id, msg_id = parse_post_link(p["link"])
            entity = await STATE["client"].get_entity(chat_id)
            msg = await STATE["client"].get_messages(entity, ids=msg_id)
            if msg:
                preview = (msg.message or "").replace("\n", " ").strip()[:80]
                p["text"] = preview or "(media)"
                p["cached"] = True
                count += 1
        except Exception as e:
            p["text"] = f"Lỗi: {e}"
            p["cached"] = False
    save_config()
    log(f"🔍 Đã kiểm tra {count} bài")
    return {"posts": STATE["posts"]}


# ============================================================
# API: CONFIG
# ============================================================
@app.get("/api/config")
async def api_get_config():
    c = STATE["config"].copy()
    c.pop("api_hash", None)
    return {"config": c}


@app.post("/api/config")
async def api_set_config(req: dict):
    allowed = {"delay_min", "delay_max", "seq_delay", "mode",
               "drop_author", "schedule_enabled", "schedule_interval",
               "selected_chats"}
    for k, v in req.items():
        if k in allowed:
            STATE["config"][k] = v
    save_config()
    return {"ok": True}


# ============================================================
# API: START / STOP
# ============================================================
@app.post("/api/start")
async def api_start(req: StartReq):
    if not STATE["connected"]:
        raise HTTPException(400, "Chưa đăng nhập")
    if STATE["forwarding"]:
        raise HTTPException(400, "Đang chạy rồi")
    selected = STATE["config"].get("selected_chats", [])
    if not selected:
        raise HTTPException(400, "Chưa chọn kênh đích")
    if not STATE["posts"]:
        raise HTTPException(400, "Chưa có bài viết")

    STATE["config"]["mode"] = req.mode
    STATE["config"]["seq_delay"] = req.seq_delay
    STATE["config"]["drop_author"] = req.drop_author
    STATE["config"]["schedule_enabled"] = req.schedule_enabled
    STATE["config"]["schedule_interval"] = req.schedule_interval
    save_config()

    STATE["forwarding"] = True
    STATE["stop_flag"] = False
    STATE["schedule_stop"] = False

    if req.schedule_enabled:
        asyncio.create_task(scheduler_loop())
        log(f"⏰ BẬT hẹn giờ: mỗi {req.schedule_interval} phút → 1 bài")
    else:
        asyncio.create_task(single_run())
        log(f"🚀 BẮT ĐẦU: {len(STATE['posts'])} bài × {len(selected)} box")

    return {"status": "started"}


@app.post("/api/stop")
async def api_stop():
    STATE["stop_flag"] = True
    STATE["schedule_stop"] = True
    log("⏹️ Yêu cầu dừng")
    return {"status": "stopping"}


# ============================================================
# BACKGROUND: FORWARD
# ============================================================
async def single_run():
    chats = STATE["config"].get("selected_chats", [])
    posts = STATE["posts"]
    delay_min = STATE["config"].get("delay_min", 30)
    delay_max = STATE["config"].get("delay_max", 90)
    drop = STATE["config"].get("drop_author", True)
    mode = STATE["config"].get("mode", "blast")
    seq = STATE["config"].get("seq_delay", 15)

    success = failed = 0
    for chat_idx, cid in enumerate(chats):
        if STATE["stop_flag"]:
            break
        for post_idx, post in enumerate(posts):
            if STATE["stop_flag"]:
                break
            ok, msg = await forward_one(post["link"], cid, drop)
            if ok:
                success += 1
                log(f"✅ [{chat_idx+1}/{len(chats)}] box {cid} — bài #{post_idx+1}")
            else:
                failed += 1
                log(f"❌ box {cid} — bài #{post_idx+1} → {msg}")
            if post_idx < len(posts) - 1:
                await asyncio.sleep(random.randint(delay_min, delay_max))
        if mode == "sequential" and chat_idx < len(chats) - 1:
            await asyncio.sleep(seq)

    log(f"🏁 HOÀN THÀNH: ✅ {success} | ❌ {failed}")
    STATE["forwarding"] = False


async def scheduler_loop():
    interval = STATE["config"].get("schedule_interval", 15) * 60
    drop = STATE["config"].get("drop_author", True)
    chats = STATE["config"].get("selected_chats", [])

    while not STATE["schedule_stop"]:
        total = len(STATE["posts"])
        if total == 0:
            log("⚠️ Không có bài — dừng scheduler")
            break
        idx = STATE["next_post_index"] % total
        post = STATE["posts"][idx]
        log(f"⏰ Forward bài #{idx+1}/{total}")

        ok_c = 0
        for cid in chats:
            if STATE["schedule_stop"]:
                break
            ok, msg = await forward_one(post["link"], cid, drop)
            if ok:
                ok_c += 1
            else:
                log(f"   ❌ box {cid} → {msg}")

        log(f"   📊 {ok_c}/{len(chats)} box OK")
        STATE["next_post_index"] = (idx + 1) % total
        save_config()

        for _ in range(int(interval)):
            if STATE["schedule_stop"]:
                break
            await asyncio.sleep(1)

    log("⏹️ Scheduler DỪNG")
    STATE["forwarding"] = False


# ============================================================
# API: STATUS / SESSION
# ============================================================
@app.get("/api/status")
async def api_status():
    return {
        "connected": STATE["connected"],
        "forwarding": STATE["forwarding"],
        "logs": list(LOGS),
        "next_post_index": STATE["next_post_index"],
        "posts_count": len(STATE["posts"]),
        "chats_count": len(STATE["chats"]),
        "selected_count": len(STATE["config"].get("selected_chats", [])),
        "user_name": STATE["me"].first_name if STATE["me"] else "",
    }


@app.get("/api/session")
async def api_session():
    if not STATE["client"]:
        raise HTTPException(400, "Chưa login")
    return {"session": STATE["client"].session.save()}


# ============================================================
# PING (health check cho Render + external cron)
# ============================================================
@app.get("/ping")
async def ping():
    return {"status": "awake", "time": datetime.now().isoformat()}


# ============================================================
# FRONTEND — HTML/JS nhúng sẵn
# ============================================================
HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>🚀 Telegram Forwarder Web</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: system-ui, -apple-system, sans-serif;
    background: #0f172a; color: #e2e8f0;
    min-height: 100vh; padding: 20px;
  }
  .container { max-width: 1200px; margin: 0 auto; }
  h1 { text-align: center; margin-bottom: 20px; font-size: 22px; }
  .grid { display: grid; grid-template-columns: 360px 1fr; gap: 20px; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
  .card {
    background: #1e293b; border-radius: 12px; padding: 16px;
    margin-bottom: 14px; border: 1px solid #334155;
  }
  .card h2 { font-size: 14px; margin-bottom: 10px; color: #94a3b8; text-transform: uppercase; letter-spacing: .5px; }
  label { display: block; font-size: 12px; margin-bottom: 4px; color: #94a3b8; }
  input, select, textarea {
    width: 100%; padding: 8px 10px; border-radius: 8px;
    border: 1px solid #334155; background: #0f172a; color: #e2e8f0;
    font-size: 13px; margin-bottom: 8px;
  }
  input[type="checkbox"] { width: auto; margin-right: 6px; vertical-align: middle; }
  button {
    padding: 9px 12px; border: none; border-radius: 8px;
    background: #2563eb; color: #fff; font-weight: 600;
    font-size: 13px; cursor: pointer; margin-bottom: 6px;
  }
  button:hover { background: #1d4ed8; }
  button.green { background: #16a34a; } button.green:hover { background: #15803d; }
  button.red { background: #dc2626; } button.red:hover { background: #b91c1c; }
  button.gray { background: #475569; } button.gray:hover { background: #334155; }
  button:disabled { opacity: .5; cursor: not-allowed; }
  button.full { width: 100%; }
  .row { display: flex; gap: 6px; }
  .row > * { flex: 1; }
  .list { max-height: 340px; overflow-y: auto; margin-top: 8px; }
  .item {
    display: flex; align-items: center; gap: 6px;
    padding: 7px 9px; border-radius: 8px;
    background: #0f172a; margin-bottom: 5px; font-size: 12px;
  }
  .item .name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .item .tag { font-size: 10px; color: #64748b; }
  .item .btn-s { width: 26px; padding: 3px; font-size: 11px; margin: 0; flex-shrink: 0; }
  .item.next { border-left: 3px solid #f59e0b; }
  .item .num { width: 36px; color: #94a3b8; font-weight: 700; flex-shrink: 0; }
  .item.next .num { color: #f59e0b; }
  .status {
    font-size: 13px; padding: 8px 12px; border-radius: 8px;
    margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center;
  }
  .status.ok { background: #14532d; color: #86efac; }
  .status.err { background: #7f1d1d; color: #fca5a5; }
  .status.wait { background: #713f12; color: #fde047; }
  .status.info { background: #1e3a8a; color: #93c5fd; }
  #log {
    background: #0f172a; border-radius: 8px; padding: 10px;
    height: 200px; overflow-y: auto; font-family: Consolas, monospace;
    font-size: 11px; white-space: pre-wrap; color: #94a3b8; line-height: 1.5;
  }
  .hidden { display: none; }
  .hint { font-size: 11px; color: #64748b; margin-bottom: 8px; }
</style>
</head>
<body>
<div class="container">
  <h1>🚀 Telegram Auto Forwarder — Web</h1>
  <div id="statusBar" class="status wait">
    <span id="statusText">Chưa kết nối</span>
    <span id="statusExtra" style="font-size:11px"></span>
  </div>

  <div class="grid">
    <div>
      <div class="card">
        <h2>🔑 Bảo vệ (nếu có)</h2>
        <label>Password (tuỳ chọn)</label>
        <input id="webPassword" type="password" placeholder="để trống nếu không set">
        <div class="hint">Chỉ cần nếu bạn set biến WEB_PASSWORD trên Render</div>
      </div>

      <div class="card">
        <h2>🔐 Đăng nhập Telegram</h2>
        <label>API ID</label><input id="apiId" placeholder="1234567">
        <label>API HASH</label><input id="apiHash" placeholder="abcdef...">
        <label>SĐT</label><input id="phone" placeholder="+84901234567">
        <button id="btnLogin" class="green full">ĐĂNG NHẬP</button>
        <div id="otpBox" class="hidden">
          <label>Mã OTP</label><input id="otp" placeholder="12345">
          <button id="btnVerify" class="full">XÁC THỰC OTP</button>
        </div>
        <div id="tfaBox" class="hidden">
          <label>Mật khẩu 2FA</label><input id="tfa" type="password">
          <button id="btnVerify2fa" class="full">XÁC THỰC 2FA</button>
        </div>
      </div>

      <div class="card">
        <h2>⚙️ Cấu hình</h2>
        <div class="row">
          <div><label>Delay min (s)</label><input id="dMin" type="number" value="30"></div>
          <div><label>Delay max (s)</label><input id="dMax" type="number" value="90"></div>
        </div>
        <label>Chế độ</label>
        <select id="mode">
          <option value="blast">⚡ Blast — gửi liên tục</option>
          <option value="sequential">⏱️ Sequential — cách N giây/box</option>
        </select>
        <label>Seq delay (s)</label><input id="seqDelay" type="number" value="15">
        <label><input id="dropAuthor" type="checkbox" checked> 🕵️ Ẩn tên kênh nguồn</label>
        <label><input id="scheduleOn" type="checkbox"> ⏰ Bật hẹn giờ</label>
        <label>Hẹn giờ mỗi (phút)</label><input id="scheduleInterval" type="number" value="15">
        <button id="btnSaveCfg" class="gray full">LƯU CẤU HÌNH</button>
      </div>

      <div class="card">
        <h2>📋 Chat đích</h2>
        <button id="btnLoadChats" class="gray full">LẤY DANH SÁCH CHAT</button>
        <div class="row">
          <button class="gray" onclick="toggleAll(true)">Chọn tất cả</button>
          <button class="gray" onclick="toggleAll(false)">Bỏ chọn</button>
        </div>
        <div id="chatList" class="list"></div>
      </div>
    </div>

    <div>
      <div class="card">
        <h2>📝 Bài viết cần forward</h2>
        <div class="row">
          <input id="newLink" placeholder="https://t.me/kenh_nguon/123" style="flex:3">
          <button class="green" style="flex:1;margin-bottom:0" onclick="addPost()">➕</button>
        </div>
        <div class="row" style="margin-top:8px">
          <button class="gray" onclick="verifyAll()">🔍 Kiểm tra</button>
          <button class="red" onclick="clearPosts()">🧹 Xoá hết</button>
        </div>
        <div id="postList" class="list"></div>
      </div>

      <div class="card">
        <h2>▶️ Điều khiển</h2>
        <div class="row">
          <button id="btnStart" class="green" style="flex:2;margin:0">▶️ BẮT ĐẦU FORWARD</button>
          <button id="btnStop" class="red" style="flex:1;margin:0" disabled>⏹️ DỪNG</button>
        </div>
      </div>

      <div class="card">
        <h2>📜 Log</h2>
        <div id="log">(chưa có log)</div>
      </div>

      <div class="card">
        <h2>💾 Session (backup)</h2>
        <div class="hint">Copy session string để paste vào biến TG_SESSION trên Render → không mất login khi restart</div>
        <button id="btnGetSession" class="gray full">LẤY SESSION STRING</button>
        <textarea id="sessionOut" rows="3" style="margin-top:8px;font-family:monospace;font-size:11px"></textarea>
      </div>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
let lastLogCount = 0;
let lastNextIdx = -1;

function getPassword() { return $('webPassword').value.trim(); }

async function api(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json' };
  const pw = getPassword();
  if (pw) headers['X-Password'] = pw;
  const res = await fetch(path, { ...opts, headers: { ...headers, ...(opts.headers || {}) } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
  return data;
}

function setStatus(text, cls, extra) {
  $('statusBar').className = 'status ' + cls;
  $('statusText').textContent = text;
  $('statusExtra').textContent = extra || '';
}

function renderLogs(logs) {
  if (logs.length === lastLogCount) return;
  lastLogCount = logs.length;
  const el = $('log');
  el.textContent = logs.join('\n') || '(chưa có log)';
  el.scrollTop = el.scrollHeight;
}

async function pollStatus() {
  try {
    const s = await api('/api/status');
    if (s.connected) {
      setStatus('✅ ' + (s.user_name || 'Đã đăng nhập'), 'ok',
        s.posts_count + ' bài · ' + s.selected_count + ' box');
    } else {
      setStatus('Chưa đăng nhập', 'wait');
    }
    renderLogs(s.logs || []);
    if (s.forwarding) {
      $('btnStart').disabled = true;
      $('btnStop').disabled = false;
      if (s.connected) setStatus('⏳ Đang forward...', 'info', s.posts_count + ' bài');
    } else {
      $('btnStart').disabled = false;
      $('btnStop').disabled = true;
    }
    if (s.next_post_index !== lastNextIdx) {
      lastNextIdx = s.next_post_index;
      try { await refreshPosts(); } catch(e) {}
    }
  } catch (e) {}
  setTimeout(pollStatus, 2000);
}

$('btnLogin').onclick = async () => {
  try {
    setStatus('⏳ Đang kết nối...', 'wait');
    const r = await api('/api/login', {
      method: 'POST',
      body: JSON.stringify({
        api_id: $('apiId').value.trim(),
        api_hash: $('apiHash').value.trim(),
        phone: $('phone').value.trim(),
      }),
    });
    if (r.status === 'need_code') {
      $('otpBox').classList.remove('hidden');
      setStatus('📱 Nhập OTP', 'wait');
    } else {
      onLoggedIn(r.name);
    }
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

$('btnVerify').onclick = async () => {
  try {
    const r = await api('/api/verify', {
      method: 'POST', body: JSON.stringify({ code: $('otp').value.trim() }),
    });
    if (r.status === 'need_2fa') {
      $('tfaBox').classList.remove('hidden');
      setStatus('🔐 Nhập 2FA', 'wait');
    } else onLoggedIn(r.name);
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

$('btnVerify2fa').onclick = async () => {
  try {
    const r = await api('/api/verify-2fa', {
      method: 'POST', body: JSON.stringify({ password: $('tfa').value }),
    });
    onLoggedIn(r.name);
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

function onLoggedIn(name) {
  $('otpBox').classList.add('hidden');
  $('tfaBox').classList.add('hidden');
  setStatus('✅ ' + (name || 'Đã đăng nhập'), 'ok');
  loadChats();
}

$('btnLoadChats').onclick = loadChats;

async function loadChats() {
  try {
    const r = await api('/api/chats');
    renderChats(r.chats);
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
}

async function renderChats(chats) {
  let selected = new Set();
  try {
    const cfg = await api('/api/config');
    selected = new Set(cfg.config.selected_chats || []);
  } catch (e) {}
  const box = $('chatList');
  box.innerHTML = '';
  chats.forEach(c => {
    const div = document.createElement('div');
    div.className = 'item';
    const checked = selected.has(c.id) ? 'checked' : '';
    const uname = c.username ? ('<span class="tag">@' + c.username + '</span>') : '';
    div.innerHTML =
      '<input type="checkbox" data-id="' + c.id + '" ' + checked + ' onchange="saveSelected()">' +
      '<span class="name">[' + c.kind + '] ' + c.title + '</span>' + uname;
    box.appendChild(div);
  });
}

function getSelected() {
  return [...document.querySelectorAll('#chatList input:checked')].map(x => +x.dataset.id);
}

async function saveSelected() {
  try {
    await api('/api/config', {
      method: 'POST', body: JSON.stringify({ selected_chats: getSelected() }),
    });
  } catch (e) {}
}

function toggleAll(v) {
  document.querySelectorAll('#chatList input[type="checkbox"]').forEach(x => x.checked = v);
  saveSelected();
}

async function refreshPosts() {
  const r = await api('/api/posts');
  renderPosts(r.posts, r.next_index);
}

function renderPosts(posts, nextIdx) {
  const box = $('postList');
  box.innerHTML = '';
  if (!posts.length) {
    box.innerHTML = '<div style="color:#64748b;font-size:12px;padding:8px">(chưa có bài)</div>';
    return;
  }
  posts.forEach((p, i) => {
    const isNext = i === nextIdx;
    const div = document.createElement('div');
    div.className = 'item' + (isNext ? ' next' : '');
    const preview = p.cached ? (p.text || '(media)') : '⏳ Chưa kiểm tra';
    const target = isNext ? '🎯' : '';
    div.innerHTML =
      '<span class="num">' + target + (i+1) + '.</span>' +
      '<span class="name">' + preview +
      '<br><span style="color:#64748b;font-size:10px">' + p.link + '</span></span>' +
      '<button class="btn-s gray" onclick="movePost(' + i + ',-1)">▲</button>' +
      '<button class="btn-s gray" onclick="movePost(' + i + ',1)">▼</button>' +
      '<button class="btn-s red" onclick="delPost(' + i + ')">✕</button>';
    box.appendChild(div);
  });
}

async function addPost() {
  try {
    await api('/api/posts', {
      method: 'POST', body: JSON.stringify({ link: $('newLink').value.trim() }),
    });
    $('newLink').value = '';
    refreshPosts();
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
}

async function delPost(i) {
  try {
    await api('/api/posts/' + i, { method: 'DELETE' });
    refreshPosts();
  } catch (e) {}
}

async function movePost(i, dir) {
  try {
    await api('/api/posts/' + i + '/' + (dir < 0 ? 'up' : 'down'), { method: 'POST' });
    refreshPosts();
  } catch (e) {}
}

async function clearPosts() {
  if (!confirm('Xoá toàn bộ bài?')) return;
  try {
    await api('/api/posts/clear', { method: 'POST' });
    refreshPosts();
  } catch (e) {}
}

async function verifyAll() {
  try {
    setStatus('🔍 Đang kiểm tra bài...', 'wait');
    await api('/api/posts/verify-all', { method: 'POST' });
    refreshPosts();
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
}

$('btnSaveCfg').onclick = async () => {
  try {
    await api('/api/config', {
      method: 'POST', body: JSON.stringify({
        delay_min: +$('dMin').value,
        delay_max: +$('dMax').value,
        mode: $('mode').value,
        seq_delay: +$('seqDelay').value,
        drop_author: $('dropAuthor').checked,
        schedule_enabled: $('scheduleOn').checked,
        schedule_interval: +$('scheduleInterval').value,
      }),
    });
    setStatus('💾 Đã lưu cấu hình', 'ok');
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

$('btnStart').onclick = async () => {
  try {
    await api('/api/start', {
      method: 'POST', body: JSON.stringify({
        mode: $('mode').value,
        seq_delay: +$('seqDelay').value,
        drop_author: $('dropAuthor').checked,
        schedule_enabled: $('scheduleOn').checked,
        schedule_interval: +$('scheduleInterval').value,
      }),
    });
    pollStatus();
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

$('btnStop').onclick = async () => {
  try {
    await api('/api/stop', { method: 'POST' });
    pollStatus();
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

$('btnGetSession').onclick = async () => {
  try {
    const r = await api('/api/session');
    $('sessionOut').value = r.session;
    $('sessionOut').select();
  } catch (e) { setStatus('❌ ' + e.message, 'err'); }
};

(async () => {
  try {
    const cfg = await api('/api/config');
    const c = cfg.config;
    $('dMin').value = c.delay_min != null ? c.delay_min : 30;
    $('dMax').value = c.delay_max != null ? c.delay_max : 90;
    $('mode').value = c.mode || 'blast';
    $('seqDelay').value = c.seq_delay != null ? c.seq_delay : 15;
    $('dropAuthor').checked = c.drop_author !== false;
    $('scheduleOn').checked = !!c.schedule_enabled;
    $('scheduleInterval').value = c.schedule_interval != null ? c.schedule_interval : 15;
    if (c.api_id) $('apiId').value = c.api_id;
    if (c.phone) $('phone').value = c.phone;
    refreshPosts();
  } catch (e) {}
  pollStatus();
})();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTML


# ============================================================
# RUN
# ============================================================
if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)