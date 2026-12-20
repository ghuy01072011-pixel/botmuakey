
import os
import re
import json
import asyncio
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ConversationHandler, CallbackQueryHandler,
    ContextTypes, filters
)

# ==========================================
# HUYDAIXUVN TELEGRAM MANAGER
# ==========================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "9282620871:AAHHNc4nVBVgkOGYKS__T4hSlc0Qw-wUkqY")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8363711905"))
PORT = int(os.getenv("PORT", "10000"))

DATA_FILE = Path("data.json")
SESSION_FILE = Path("user.session")

PHONE, OTP, PASSWORD = range(3)
API_ID_STEP, API_HASH_STEP = range(3, 5)

tg = None
bot_app = None
pending_send = False


def load_data():
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass

    return {
        "api_id": 0,
        "api_hash": "",
        "groups": [],
        "links": [],
        "draft": "",
        "sent": 0
    }


db = load_data()


def save_data():
    DATA_FILE.write_text(
        json.dumps(db, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def is_admin(update):
    user = update.effective_user
    chat = update.effective_chat

    return (
        user is not None
        and user.id == ADMIN_ID
        and chat is not None
        and chat.type == "private"
    )


async def guard(update):
    if not is_admin(update):
        if update.effective_message:
            await update.effective_message.reply_text(
                "Bạn không có quyền sử dụng."
            )
        return False
    return True


# ==========================================
# WEB HEALTH CHECK
# ==========================================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health"):
            self.send_response(404)
            self.end_headers()
            return

        content = json.dumps({
            "name": "HuyDaiXu Telegram Manager",
            "status": "online",
            "telegram_connected": bool(
                tg and tg.is_connected()
            ),
            "selected_groups": len(db["groups"]),
            "links": len(db["links"])
        }).encode()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


def start_web():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    server.serve_forever()


# ==========================================
# TELEGRAM USER ACCOUNT
# ==========================================

async def get_client():
    global tg

    if not db["api_id"] or not db["api_hash"]:
        raise RuntimeError(
            "Chưa cài API. Sử dụng /setapi."
        )

    if tg is None:
        session = (
            SESSION_FILE.read_text(encoding="utf-8").strip()
            if SESSION_FILE.exists()
            else ""
        )

        tg = TelegramClient(
            StringSession(session),
            int(db["api_id"]),
            db["api_hash"]
        )

    if not tg.is_connected():
        await tg.connect()

    return tg


async def save_session():
    if tg and await tg.is_user_authorized():
        SESSION_FILE.write_text(
            tg.session.save(),
            encoding="utf-8"
        )


# ==========================================
# API CONFIGURATION
# ==========================================

async def setapi(update, context):
    if not await guard(update):
        return ConversationHandler.END

    await update.message.reply_text(
        "Nhập API ID của Telegram:"
    )
    return API_ID_STEP


async def api_id_step(update, context):
    try:
        value = int(update.message.text.strip())
        if value <= 0:
            raise ValueError
        context.user_data["api_id"] = value
    except ValueError:
        await update.message.reply_text("API ID không hợp lệ.")
        return API_ID_STEP

    await update.message.reply_text(
        "Nhập API HASH trong tin nhắn riêng này:"
    )
    return API_HASH_STEP


async def api_hash_step(update, context):
    value = update.message.text.strip()

    if not re.fullmatch(r"[a-fA-F0-9]{32}", value):
        await update.message.reply_text("API HASH không hợp lệ.")
        return API_HASH_STEP

    db["api_id"] = context.user_data["api_id"]
    db["api_hash"] = value
    save_data()

    await update.message.reply_text(
        "Đã lưu API configuration. Bây giờ sử dụng /login."
    )
    return ConversationHandler.END


# ==========================================
# LOGIN
# ==========================================

async def login_start(update, context):
    if not await guard(update):
        return ConversationHandler.END

    if not db["api_id"] or not db["api_hash"]:
        await update.message.reply_text(
            "Hãy cấu hình API trước bằng /setapi."
        )
        return ConversationHandler.END

    await update.message.reply_text(
        "Nhập số điện thoại Telegram.\n"
        "Ví dụ: +84901234567"
    )
    return PHONE


async def phone_step(update, context):
    phone = update.message.text.strip()

    if not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
        await update.message.reply_text("Số điện thoại không hợp lệ.")
        return PHONE

    try:
        client = await get_client()
        context.user_data["phone"] = phone

        sent = await client.send_code_request(phone)
        context.user_data["phone_code_hash"] = sent.phone_code_hash

        await update.message.reply_text(
            "Đã gửi OTP. Nhập mã đăng nhập Telegram."
        )
        return OTP

    except Exception as e:
        await update.message.reply_text(f"Lỗi: {e}")
        return ConversationHandler.END


async def otp_step(update, context):
    code = update.message.text.strip()

    try:
        await tg.sign_in(
            phone=context.user_data["phone"],
            code=code,
            phone_code_hash=context.user_data["phone_code_hash"]
        )

        await save_session()

        await update.message.reply_text(
            "Đăng nhập tài khoản thành công!"
        )
        return ConversationHandler.END

    except SessionPasswordNeededError:
        await update.message.reply_text(
            "Tài khoản bật 2FA. Nhập mật khẩu 2FA."
        )
        return PASSWORD

    except Exception:
        await update.message.reply_text(
            "OTP không hợp lệ hoặc hết hạn. Hãy /login lại."
        )
        return ConversationHandler.END


async def password_step(update, context):
    try:
        await tg.sign_in(password=update.message.text.strip())
        await save_session()

        await update.message.reply_text(
            "Đăng nhập và lưu session thành công!"
        )
    except Exception:
        await update.message.reply_text(
            "Mật khẩu 2FA không đúng."
        )

    return ConversationHandler.END


async def cancel(update, context):
    await update.message.reply_text("Đã hủy.")
    return ConversationHandler.END


# ==========================================
# GROUPS
# ==========================================

async def groups(update, context):
    if not await guard(update):
        return

    try:
        client = await get_client()

        if not await client.is_user_authorized():
            await update.message.reply_text("Hãy /login trước.")
            return

        result = []

        async for dialog in client.iter_dialogs():
            if not dialog.is_group:
                continue

            try:
                participant = await client.get_participant(
                    dialog.entity, "me"
                )

                role = type(participant).__name__

                if role in (
                    "ChannelParticipantAdmin",
                    "ChannelParticipantCreator",
                    "ChatParticipantAdmin",
                    "ChatParticipantCreator"
                ):
                    result.append(
                        f"{dialog.name}\nID: {dialog.id}"
                    )
            except Exception:
                continue

        if not result:
            await update.message.reply_text(
                "Không tìm thấy nhóm bạn quản trị."
            )
            return

        await update.message.reply_text(
            "NHÓM BẠN QUẢN TRỊ\n\n" +
            "\n\n".join(result[:40])
        )

    except Exception as e:
        await update.message.reply_text(f"Lỗi: {e}")


async def setgroup(update, context):
    if not await guard(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Dùng: /setgroup ID_NHOM"
        )
        return

    try:
        group_id = int(context.args[0])
        client = await get_client()
        entity = await client.get_entity(group_id)

        participant = await client.get_participant(
            entity, "me"
        )

        role = type(participant).__name__

        if role not in (
            "ChannelParticipantAdmin",
            "ChannelParticipantCreator",
            "ChatParticipantAdmin",
            "ChatParticipantCreator"
        ):
            await update.message.reply_text(
                "Bạn không có quyền admin trong nhóm."
            )
            return

        db["groups"] = [group_id]
        save_data()

        await update.message.reply_text(
            f"Đã chọn nhóm: {entity.title}\n"
            f"ID: {group_id}"
        )

    except Exception as e:
        await update.message.reply_text(f"Lỗi: {e}")


# ==========================================
# LINKS - APPEND, NEVER OVERWRITE
# ==========================================

async def addlink(update, context):
    if not await guard(update):
        return

    if not context.args:
        await update.message.reply_text(
            "Dùng: /addlink https://example.com"
        )
        return

    link = context.args[0].strip()

    if not re.match(r"^https?://", link):
        await update.message.reply_text("Link không hợp lệ.")
        return

    db["links"].append(link)
    save_data()

    await update.message.reply_text(
        f"Đã thêm link!\n"
        f"Tổng link hiện tại: {len(db['links'])}"
    )


async def links(update, context):
    if not await guard(update):
        return

    if not db["links"]:
        await update.message.reply_text("Chưa có link.")
        return

    result = "\n".join(
        f"{i + 1}. {link}"
        for i, link in enumerate(db["links"])
    )

    await update.message.reply_text(result[:4000])


async def clearlinks(update, context):
    if not await guard(update):
        return

    db["links"] = []
    save_data()

    await update.message.reply_text("Đã xóa toàn bộ link.")


# ==========================================
# FORWARDED TEXT DRAFT
# ==========================================

async def receive_draft(update, context):
    if not await guard(update):
        return

    message = update.effective_message
    content = message.text or message.caption

    if not content:
        await message.reply_text(
            "Bản này lưu văn bản hoặc caption. "
            "Ảnh/video chưa được sao chép."
        )
        return

    context.user_data["draft_pending"] = content

    await message.reply_text(
        "Đã nhận nội dung tạm.\n"
        "Gõ /set để lưu làm nội dung gửi."
    )


async def set_draft(update, context):
    if not await guard(update):
        return

    content = context.user_data.get("draft_pending")

    if not content:
        await update.message.reply_text(
            "Hãy forward hoặc gửi tin nhắn văn bản trước."
        )
        return

    db["draft"] = content
    save_data()

    context.user_data.pop("draft_pending", None)

    await update.message.reply_text(
        "Đã lưu nội dung mẫu thành công."
    )


async def preview(update, context):
    if not await guard(update):
        return

    message = db["draft"] or "(Chưa có nội dung mẫu)"
    all_links = "\n".join(db["links"])

    await update.message.reply_text(
        "NỘI DUNG CHUẨN BỊ\n\n"
        + message
        + ("\n\n" + all_links if all_links else "")
    )


# ==========================================
# MANUAL SEND - ONE SELECTED GROUP
# ==========================================

async def send_command(update, context):
    global pending_send

    if not await guard(update):
        return

    if not db["groups"]:
        await update.message.reply_text(
            "Chưa chọn nhóm bằng /setgroup."
        )
        return

    if not db["draft"] and not db["links"]:
        await update.message.reply_text(
            "Chưa có nội dung hoặc link."
        )
        return

    if pending_send:
        await update.message.reply_text(
            "Đang có yêu cầu gửi chờ xác nhận."
        )
        return

    preview_text = db["draft"]

    if db["links"]:
        preview_text += "\n\n" + "\n".join(db["links"])

    if len(preview_text) > 4000:
        await update.message.reply_text(
            "Nội dung quá dài. Hãy giảm số lượng link."
        )
        return

    pending_send = True

    keyboard = [[
        InlineKeyboardButton("XÁC NHẬN GỬI", callback_data="confirm_send"),
        InlineKeyboardButton("HỦY", callback_data="cancel_send")
    ]]

    await update.message.reply_text(
        "KIỂM TRA TRƯỚC KHI GỬI\n\n"
        f"Nhóm đã chọn: {db['groups'][0]}\n\n"
        f"{preview_text[:2500]}\n\n"
        "Chỉ gửi khi bạn xác nhận bên dưới.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def send_callback(update, context):
    global pending_send

    query = update.callback_query

    if query.from_user.id != ADMIN_ID:
        await query.answer("Không có quyền.", show_alert=True)
        return

    await query.answer()

    if query.data == "cancel_send":
        pending_send = False
        await query.edit_message_text("Đã hủy gửi.")
        return

    if query.data != "confirm_send" or not pending_send:
        return

    pending_send = False

    try:
        client = await get_client()

        if not await client.is_user_authorized():
            await query.edit_message_text(
                "Tài khoản chưa đăng nhập. Dùng /login."
            )
            return

        group_id = db["groups"][0]
        entity = await client.get_entity(group_id)

        message = db["draft"]

        if db["links"]:
            message += "\n\n" + "\n".join(db["links"])

        if not message.strip():
            await query.edit_message_text("Không có nội dung.")
            return

        await client.send_message(
            entity,
            message,
            link_preview=False
        )

        db["sent"] += 1
        save_data()

        await query.edit_message_text(
            "Đã gửi thành công đến nhóm được chọn."
        )

    except Exception as e:
        await query.edit_message_text(
            f"Gửi thất bại: {str(e)[:500]}"
        )


# ==========================================
# STOP / STATUS / START
# ==========================================

async def stop(update, context):
    global pending_send

    if not await guard(update):
        return

    pending_send = False
    await update.message.reply_text(
        "Đã hủy các yêu cầu gửi đang chờ xác nhận."
    )


async def status(update, context):
    if not await guard(update):
        return

    connected = bool(tg and tg.is_connected())

    await update.message.reply_text(
        "HUYDAIXU MANAGER\n\n"
        f"Web: ONLINE\n"
        f"Userbot: {'CONNECTED' if connected else 'DISCONNECTED'}\n"
        f"API: {'CONFIGURED' if db['api_id'] else 'NOT SET'}\n"
        f"Nhóm đang chọn: {len(db['groups'])}\n"
        f"Link: {len(db['links'])}\n"
        f"Đã gửi: {db['sent']}\n"
        f"Đang chờ xác nhận: {pending_send}"
    )


async def start(update, context):
    if not await guard(update):
        return

    await update.message.reply_text(
        "HUYDAIXUVN TELEGRAM MANAGER\n\n"
        "/setapi - Cấu hình API ID và HASH\n"
        "/login - Đăng nhập Telegram\n"
        "/groups - Xem nhóm admin\n"
        "/setgroup ID - Chọn một nhóm\n"
        "/addlink URL - Thêm link cộng dồn\n"
        "/links - Xem link\n"
        "/clearlinks - Xóa link\n"
        "/set - Lưu nội dung đã gửi vào bot\n"
        "/preview - Xem nội dung\n"
        "/send - Gửi và xác nhận\n"
        "/stop - Hủy xác nhận\n"
        "/status - Trạng thái\n"
        "/cancel - Hủy đăng nhập/cấu hình"
    )


# ==========================================
# MAIN
# ==========================================

def main():
    if not BOT_TOKEN or not ADMIN_ID:
        raise RuntimeError(
            "Hãy cấu hình BOT_TOKEN và ADMIN_ID trên Render."
        )

    threading.Thread(
        target=start_web,
        daemon=True
    ).start()

    app = Application.builder().token(BOT_TOKEN).build()

    api_handler = ConversationHandler(
        entry_points=[CommandHandler("setapi", setapi)],
        states={
            API_ID_STEP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, api_id_step)
            ],
            API_HASH_STEP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, api_hash_step)
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel)]
    )

    login_handler = ConversationHandler(
        entry_points=[CommandHandler("login", login_start)],
        states={
            PHONE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, phone_step)
            ],
            OTP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, otp_step)
            ],
            PASSWORD: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, password_step)
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel)]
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

    app.add_handler(CallbackQueryHandler(send_callback))

    # Nhận nội dung mẫu được gửi hoặc forward trong private chat.
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_draft
        )
    )

    print("HuyDaiXu Manager started.")
    app.run_polling()


if __name__ == "__main__":
    main()
