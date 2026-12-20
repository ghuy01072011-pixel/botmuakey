import os
import re
import json
import asyncio
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PhoneNumberInvalidError,
    PhoneCodeHashEmptyError,
    FloodWaitError
)

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9282620871:AAHHNc4nVBVgkOGYKS__T4hSlc0Qw-wUkqY")
ADMIN_ID = 8363711905
PORT = int(os.getenv("PORT", "10000"))

DATA_FILE = Path("data.json")
SESSION_FILE = Path("user.session")

API_ID_STATE = 1
API_HASH_STATE = 2
PHONE_STATE = 3
OTP_STATE = 4
PASSWORD_STATE = 5

tg = None
pending_send = False
bot_app = None


# ======================================
# DATABASE
# ======================================

def load_data():
    default = {
        "api_id": 0,
        "api_hash": "",
        "groups": [],
        "links": [],
        "draft": "",
        "sent": 0,
        # NEW: lưu phiên đăng nhập để /resend hoạt động sau restart
        "login_phone": "",
        "login_code_hash": "",
    }
    if not DATA_FILE.exists():
        return default
    try:
        old = json.loads(DATA_FILE.read_text("utf-8"))
        default.update(old)
        return default
    except Exception:
        return default


db = load_data()


def save_data():
    DATA_FILE.write_text(
        json.dumps(db, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def clear_login_state():
    db["login_phone"] = ""
    db["login_code_hash"] = ""
    save_data()


# ======================================
# SECURITY
# ======================================

def is_admin(update):
    user = update.effective_user
    chat = update.effective_chat
    return bool(
        user and user.id == ADMIN_ID
        and chat and chat.type == "private"
    )


async def guard(update):
    if not is_admin(update):
        if update.effective_message:
            await update.effective_message.reply_text(
                "Bạn không có quyền sử dụng bot."
            )
        return False
    return True


async def delete_input(update):
    try:
        await update.effective_message.delete()
    except Exception:
        pass


# ======================================
# WEB SERVER
# ======================================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_response(404)
            self.end_headers()
            return
        result = {
            "name": "HuyDaiXu Telegram Manager",
            "status": "online",
            "telegram": bool(tg and tg.is_connected()),
            "groups": len(db["groups"]),
            "links": len(db["links"]),
            "sent": db["sent"]
        }
        content = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


def start_web():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    server.serve_forever()


# ======================================
# TELETHON CLIENT
# ======================================

async def get_client():
    global tg

    if not db["api_id"] or not db["api_hash"]:
        raise RuntimeError("Chưa cấu hình API. Dùng /setapi.")

    if tg is None:
        session = ""
        if SESSION_FILE.exists():
            session = SESSION_FILE.read_text(encoding="utf-8").strip()
        tg = TelegramClient(
            StringSession(session),
            int(db["api_id"]),
            db["api_hash"],
            request_retries=2,
            connection_retries=2,
            retry_delay=2
        )

    if not tg.is_connected():
        await tg.connect()

    return tg


async def save_session():
    if tg and await tg.is_user_authorized():
        SESSION_FILE.write_text(tg.session.save(), encoding="utf-8")


# ======================================
# API CONFIGURATION
# ======================================

async def setapi(update, context):
    if not await guard(update):
        return ConversationHandler.END
    await update.message.reply_text("Nhập API ID Telegram:")
    return API_ID_STATE


async def api_id_step(update, context):
    raw = update.message.text.strip()
    await delete_input(update)
    try:
        api_id = int(raw)
        if api_id <= 0:
            raise ValueError
        context.user_data["new_api_id"] = api_id
    except ValueError:
        await update.effective_chat.send_message(
            "API ID không hợp lệ. Nhập lại:"
        )
        return API_ID_STATE
    await update.effective_chat.send_message("Nhập API HASH:")
    return API_HASH_STATE


async def api_hash_step(update, context):
    api_hash = update.message.text.strip()
    await delete_input(update)

    if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        await update.effective_chat.send_message(
            "API HASH không hợp lệ. Nhập lại:"
        )
        return API_HASH_STATE

    if (
        db["api_id"] != context.user_data["new_api_id"]
        or db["api_hash"] != api_hash
    ):
        global tg
        if tg and tg.is_connected():
            await tg.disconnect()
        tg = None
        if SESSION_FILE.exists():
            SESSION_FILE.unlink()

    db["api_id"] = context.user_data["new_api_id"]
    db["api_hash"] = api_hash
    save_data()

    await update.effective_chat.send_message(
        "Đã lưu API thành công. Dùng /login để đăng nhập."
    )
    return ConversationHandler.END


# ======================================
# LOGIN
# ======================================

async def login_start(update, context):
    if not await guard(update):
        return ConversationHandler.END

    if not db["api_id"] or not db["api_hash"]:
        await update.message.reply_text(
            "Bạn chưa cấu hình API.\nDùng /setapi trước."
        )
        return ConversationHandler.END

    try:
        client = await get_client()

        if await client.is_user_authorized():
            await update.message.reply_text("Tài khoản đã đăng nhập rồi.")
            return ConversationHandler.END

        await update.message.reply_text(
            "Nhập số điện thoại Telegram.\nVí dụ: +84901234567"
        )
        return PHONE_STATE
    except Exception as e:
        await update.message.reply_text(
            f"Lỗi khởi tạo Telegram: {type(e).__name__}: {e}"
        )
        return ConversationHandler.END


async def phone_step(update, context):
    phone = update.message.text.strip()
    await delete_input(update)

    if not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
        await update.effective_chat.send_message(
            "Số điện thoại không hợp lệ. Ví dụ +84901234567"
        )
        return PHONE_STATE

    try:
        client = await get_client()
        sent = await client.send_code_request(phone)

        # Lưu cả user_data và db (bền vững qua restart)
        context.user_data["phone"] = phone
        context.user_data["phone_code_hash"] = sent.phone_code_hash
        db["login_phone"] = phone
        db["login_code_hash"] = sent.phone_code_hash
        save_data()

        await update.effective_chat.send_message(
            "Đã gửi mã OTP.\n"
            "Nhập mã mới nhất Telegram gửi cho bạn.\n"
            "Dùng /resend nếu hết hạn, /cancel để hủy."
        )
        return OTP_STATE

    except FloodWaitError as e:
        await update.effective_chat.send_message(
            f"Telegram yêu cầu chờ {e.seconds} giây trước khi gửi mã mới."
        )
        return ConversationHandler.END

    except PhoneNumberInvalidError:
        await update.effective_chat.send_message(
            "Số điện thoại Telegram không hợp lệ."
        )
        return PHONE_STATE

    except Exception as e:
        await update.effective_chat.send_message(
            f"Lỗi gửi OTP: {type(e).__name__}: {e}"
        )
        return PHONE_STATE


async def resend_otp(update, context):
    """Dùng được cả khi entry point (mất state) và state handler."""
    if not await guard(update):
        return ConversationHandler.END

    if not db["api_id"] or not db["api_hash"]:
        await update.effective_message.reply_text(
            "Chưa cấu hình API. Dùng /setapi."
        )
        return ConversationHandler.END

    try:
        client = await get_client()

        if await client.is_user_authorized():
            await update.effective_message.reply_text(
                "Tài khoản đã đăng nhập rồi."
            )
            clear_login_state()
            return ConversationHandler.END

        # Ưu tiên user_data, fallback db (sau restart)
        phone = (
            context.user_data.get("phone")
            or db.get("login_phone")
        )

        if not phone:
            await update.effective_message.reply_text(
                "Không có phiên đăng nhập nào đang chờ.\n"
                "Dùng /login để bắt đầu."
            )
            return ConversationHandler.END

        try:
            sent = await client.send_code_request(phone)
        except FloodWaitError as e:
            await update.effective_message.reply_text(
                f"Hãy chờ {e.seconds} giây rồi thử lại."
            )
            # Vẫn trả OTP_STATE nếu đang trong conversation
            return OTP_STATE

        # Cập nhật cả 2 nơi
        context.user_data["phone"] = phone
        context.user_data["phone_code_hash"] = sent.phone_code_hash
        db["login_phone"] = phone
        db["login_code_hash"] = sent.phone_code_hash
        save_data()

        await update.effective_message.reply_text(
            f"Đã gửi mã OTP mới đến {phone}.\n"
            "Nhập mã mới nhất (dùng /cancel để hủy):"
        )
        return OTP_STATE

    except Exception as e:
        await update.effective_message.reply_text(
            f"Lỗi gửi lại OTP: {type(e).__name__}: {e}"
        )
        return OTP_STATE


async def otp_step(update, context):
    code = update.message.text.strip().replace(" ", "")
    await delete_input(update)

    if not code.isdigit():
        await update.effective_chat.send_message(
            "Mã OTP chỉ được chứa chữ số. Nhập lại:"
        )
        return OTP_STATE

    # Đọc phone + hash: ưu tiên user_data, fallback db
    phone = context.user_data.get("phone") or db.get("login_phone")
    phone_code_hash = (
        context.user_data.get("phone_code_hash")
        or db.get("login_code_hash")
    )

    if not phone or not phone_code_hash:
        await update.effective_chat.send_message(
            "Phiên đăng nhập đã mất.\n"
            "Dùng /resend hoặc /login để bắt đầu lại."
        )
        return ConversationHandler.END

    try:
        client = await get_client()

        await client.sign_in(
            phone=phone,
            code=code,
            phone_code_hash=phone_code_hash
        )

        await save_session()
        clear_login_state()

        await update.effective_chat.send_message(
            "ĐĂNG NHẬP THÀNH CÔNG!\nSession đã được lưu."
        )
        context.user_data.clear()
        return ConversationHandler.END

    except SessionPasswordNeededError:
        context.user_data["phone"] = phone
        await update.effective_chat.send_message(
            "Tài khoản đang bật xác minh 2 bước.\n"
            "Nhập mật khẩu 2FA:"
        )
        return PASSWORD_STATE

    except PhoneCodeInvalidError:
        await update.effective_chat.send_message(
            "OTP không chính xác.\n"
            "Kiểm tra mã mới nhất và nhập lại.\n"
            "Không cần /login lại."
        )
        return OTP_STATE

    except PhoneCodeExpiredError:
        await update.effective_chat.send_message(
            "OTP đã hết hạn.\nGửi /resend để yêu cầu mã mới."
        )
        return OTP_STATE

    except PhoneCodeHashEmptyError:
        await update.effective_chat.send_message(
            "Thiếu mã xác thực của lần gửi OTP.\n"
            "Gửi /resend để lấy mã mới."
        )
        return OTP_STATE

    except FloodWaitError as e:
        await update.effective_chat.send_message(
            f"Telegram giới hạn xác thực. Chờ {e.seconds} giây."
        )
        return OTP_STATE

    except Exception as e:
        await update.effective_chat.send_message(
            f"Lỗi xác thực: {type(e).__name__}: {e}"
        )
        return OTP_STATE


async def password_step(update, context):
    password = update.message.text.strip()
    await delete_input(update)

    try:
        client = await get_client()
        await client.sign_in(password=password)
        await save_session()
        clear_login_state()

        await update.effective_chat.send_message(
            "ĐĂNG NHẬP THÀNH CÔNG!\nSession đã được lưu."
        )
        context.user_data.clear()
        return ConversationHandler.END

    except Exception as e:
        await update.effective_chat.send_message(
            f"Xác minh thất bại: {type(e).__name__}.\n"
            "Kiểm tra mật khẩu 2FA và thử lại."
        )
        return PASSWORD_STATE


async def cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text("Đã hủy thao tác.")
    return ConversationHandler.END


# ======================================
# GROUP MANAGEMENT
# ======================================

async def groups(update, context):
    if not await guard(update):
        return
    try:
        client = await get_client()
        if not await client.is_user_authorized():
            await update.message.reply_text("Hãy đăng nhập bằng /login.")
            return
        result = []
        async for dialog in client.iter_dialogs():
            if not dialog.is_group:
                continue
            try:
                participant = await client.get_participant(dialog.entity, "me")
                role = type(participant).__name__
                if role in (
                    "ChannelParticipantAdmin",
                    "ChannelParticipantCreator",
                    "ChatParticipantAdmin",
                    "ChatParticipantCreator"
                ):
                    result.append(f"{dialog.name}\nID: {dialog.id}")
            except Exception:
                continue
        if not result:
            await update.message.reply_text("Không tìm thấy nhóm quản trị.")
            return
        await update.message.reply_text(
            "DANH SÁCH NHÓM ADMIN\n\n" + "\n\n".join(result[:40])
        )
    except Exception as e:
        await update.message.reply_text(
            f"Lỗi lấy nhóm: {type(e).__name__}: {e}"
        )


async def setgroup(update, context):
    if not await guard(update):
        return
    if not context.args:
        await update.message.reply_text("Cách dùng: /setgroup ID_NHOM")
        return
    try:
        group_id = int(context.args[0])
        client = await get_client()
        if not await client.is_user_authorized():
            await update.message.reply_text("Bạn chưa đăng nhập.")
            return
        entity = await client.get_entity(group_id)
        participant = await client.get_participant(entity, "me")
        role = type(participant).__name__
        if role not in (
            "ChannelParticipantAdmin",
            "ChannelParticipantCreator",
            "ChatParticipantAdmin",
            "ChatParticipantCreator"
        ):
            await update.message.reply_text("Bạn không phải admin nhóm này.")
            return
        db["groups"] = [group_id]
        save_data()
        await update.message.reply_text(
            f"Đã chọn nhóm: {entity.title}\nID: {group_id}"
        )
    except Exception as e:
        await update.message.reply_text(f"Lỗi: {type(e).__name__}: {e}")


# ======================================
# LINKS
# ======================================

async def addlink(update, context):
    if not await guard(update):
        return
    if not context.args:
        await update.message.reply_text("Dùng: /addlink https://example.com")
        return
    link = context.args[0].strip()
    if not re.match(r"^https?://", link):
        await update.message.reply_text("Link không hợp lệ.")
        return
    db["links"].append(link)
    save_data()
    await update.message.reply_text(
        f"Đã thêm link.\nTổng link: {len(db['links'])}"
    )


async def links(update, context):
    if not await guard(update):
        return
    if not db["links"]:
        await update.message.reply_text("Chưa có link.")
        return
    text = "\n".join(f"{i + 1}. {link}" for i, link in enumerate(db["links"]))
    await update.message.reply_text(text[:4000])


async def clearlinks(update, context):
    if not await guard(update):
        return
    db["links"] = []
    save_data()
    await update.message.reply_text("Đã xóa danh sách link.")


# ======================================
# DRAFT / FORWARD
# ======================================

async def receive_draft(update, context):
    if not await guard(update):
        return
    message = update.effective_message
    content = message.text or message.caption
    if not content:
        await message.reply_text(
            "Hiện bản này lưu văn bản và caption. Media chưa được hỗ trợ."
        )
        return
    context.user_data["draft_pending"] = content
    await message.reply_text(
        "Đã nhận nội dung.\nGõ /set để lưu làm nội dung mẫu."
    )


async def set_draft(update, context):
    if not await guard(update):
        return
    content = context.user_data.get("draft_pending")
    if not content:
        await update.message.reply_text(
            "Hãy gửi hoặc forward một tin nhắn văn bản trước."
        )
        return
    db["draft"] = content
    save_data()
    context.user_data.pop("draft_pending", None)
    await update.message.reply_text("Đã lưu nội dung mẫu.")


async def preview(update, context):
    if not await guard(update):
        return
    text = db["draft"] or "(Chưa có nội dung)"
    if db["links"]:
        text += "\n\n" + "\n".join(db["links"])
    await update.message.reply_text("NỘI DUNG XEM TRƯỚC\n\n" + text[:4000])


# ======================================
# MANUAL SEND
# ======================================

async def send_command(update, context):
    global pending_send
    if not await guard(update):
        return
    if pending_send:
        await update.message.reply_text("Đang có yêu cầu gửi chờ xác nhận.")
        return
    if not db["groups"]:
        await update.message.reply_text("Chưa chọn nhóm bằng /setgroup.")
        return
    if not db["draft"] and not db["links"]:
        await update.message.reply_text("Chưa có nội dung gửi.")
        return

    content = db["draft"]
    if db["links"]:
        content += "\n\n" + "\n".join(db["links"])

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("XÁC NHẬN", callback_data="send_confirm"),
        InlineKeyboardButton("HỦY", callback_data="send_cancel")
    ]])
    pending_send = True
    await update.message.reply_text(
        "XÁC NHẬN GỬI\n\n"
        f"Nhóm: {db['groups'][0]}\n\n"
        f"{content[:2500]}",
        reply_markup=keyboard
    )


async def send_callback(update, context):
    global pending_send
    query = update.callback_query
    if query.from_user.id != ADMIN_ID:
        await query.answer("Không có quyền.", show_alert=True)
        return
    await query.answer()

    if query.data == "send_cancel":
        pending_send = False
        await query.edit_message_text("Đã hủy.")
        return

    if query.data != "send_confirm" or not pending_send:
        return
    pending_send = False

    try:
        client = await get_client()
        if not await client.is_user_authorized():
            await query.edit_message_text("Tài khoản chưa đăng nhập.")
            return

        group_id = db["groups"][0]
        entity = await client.get_entity(group_id)

        content = db["draft"]
        if db["links"]:
            content += "\n\n" + "\n".join(db["links"])
        if not content.strip():
            await query.edit_message_text("Không có nội dung.")
            return

        await client.send_message(entity, content, link_preview=False)

        db["sent"] += 1
        save_data()
        await query.edit_message_text("Đã gửi thành công đến nhóm đã chọn.")
    except Exception as e:
        await query.edit_message_text(
            f"Gửi thất bại: {type(e).__name__}: {e}"
        )


# ======================================
# STOP / STATUS / START
# ======================================

async def stop(update, context):
    global pending_send
    if not await guard(update):
        return
    pending_send = False
    await update.message.reply_text(
        "Đã hủy yêu cầu gửi đang chờ xác nhận."
    )


async def status(update, context):
    if not await guard(update):
        return
    await update.message.reply_text(
        "HUYDAIXUVN MANAGER\n\n"
        f"Web: ONLINE\n"
        f"Telegram: {'CONNECTED' if tg and tg.is_connected() else 'DISCONNECTED'}\n"
        f"API: {'CONFIGURED' if db['api_id'] else 'NOT CONFIGURED'}\n"
        f"Nhóm: {len(db['groups'])}\n"
        f"Link: {len(db['links'])}\n"
        f"Đã gửi: {db['sent']}\n"
        f"Chờ xác nhận: {pending_send}"
    )


async def start(update, context):
    if not await guard(update):
        return
    await update.message.reply_text(
        "HUYDAIXUVN TELEGRAM MANAGER\n\n"
        "/setapi - Cấu hình API\n"
        "/login - Đăng nhập Telegram\n"
        "/resend - Gửi lại OTP\n"
        "/groups - Xem nhóm admin\n"
        "/setgroup ID - Chọn nhóm\n"
        "/addlink URL - Thêm link\n"
        "/links - Xem danh sách link\n"
        "/clearlinks - Xóa link\n"
        "/set - Lưu nội dung forward\n"
        "/preview - Xem nội dung\n"
        "/send - Gửi có xác nhận\n"
        "/stop - Hủy yêu cầu\n"
        "/status - Trạng thái\n"
        "/cancel - Hủy thao tác"
    )


# ======================================
# MAIN
# ======================================

def main():
    global bot_app

    if not BOT_TOKEN:
        raise RuntimeError("Thiếu BOT_TOKEN trong Render Environment.")

    threading.Thread(target=start_web, daemon=True).start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(False)
        .build()
    )

    api_handler = ConversationHandler(
        entry_points=[CommandHandler("setapi", setapi)],
        states={
            API_ID_STATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, api_id_step)
            ],
            API_HASH_STATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, api_hash_step)
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True
    )

    # FIX: /resend vừa là entry point vừa là state handler
    # → hoạt động cả sau khi bot restart (mất state)
    login_handler = ConversationHandler(
        entry_points=[
            CommandHandler("login", login_start),
            CommandHandler("resend", resend_otp),
        ],
        states={
            PHONE_STATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, phone_step)
            ],
            OTP_STATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, otp_step),
                CommandHandler("resend", resend_otp),
            ],
            PASSWORD_STATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, password_step)
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True
    )

    app.add_handler(api_handler)
    app.add_handler(login_handler)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("groups", groups))
    app.add_handler(CommandHandler("setgroup", setgroup))

    app.add_handler(CommandHandler("addlink", addlink))
    app.add_handler(CommandHandler("links", links))
    app.add_handler(CommandHandler("clearlinks", clearlinks))

    app.add_handler(CommandHandler("set", set_draft))
    app.add_handler(CommandHandler("preview", preview))

    app.add_handler(CommandHandler("send", send_command))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("status", status))

    app.add_handler(
        CallbackQueryHandler(send_callback, pattern=r"^send_(confirm|cancel)$")
    )

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, receive_draft)
    )

    bot_app = app
    print("HUYDAIXUVN MANAGER STARTED")

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()