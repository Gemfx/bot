import os
import asyncio
import time
import uuid
from dotenv import load_dotenv
from PIL import ImageGrab
import psutil
import cv2

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_USERS_RAW = os.getenv("ALLOWED_USERS", "")
ALLOWED_USERS = [x.strip() for x in ALLOWED_USERS_RAW.split(",") if x.strip()]

TELEGRAM_OWNER_IDS = set(ALLOWED_USERS)
if os.getenv("TELEGRAM_OWNER_ID", "").strip():
    TELEGRAM_OWNER_IDS.add(os.getenv("TELEGRAM_OWNER_ID").strip())

# Pending commands are process-local, short-lived, and single-use. A restart
# invalidates all pending approvals rather than executing stale commands.
PENDING_SYSTEM_COMMANDS = {}
APPROVAL_TTL_SECONDS = 120
MAX_PENDING_COMMANDS = 20
SYSTEM_COMMAND_TIMEOUT_SECONDS = 60


def is_telegram_owner(user_id) -> bool:
    return bool(user_id is not None and TELEGRAM_OWNER_IDS and str(user_id) in TELEGRAM_OWNER_IDS)


def prune_pending_system_commands(now=None):
    current = time.monotonic() if now is None else now
    for token, item in list(PENDING_SYSTEM_COMMANDS.items()):
        if item["expires_at"] <= current:
            PENDING_SYSTEM_COMMANDS.pop(token, None)
    if len(PENDING_SYSTEM_COMMANDS) > MAX_PENDING_COMMANDS:
        oldest = sorted(PENDING_SYSTEM_COMMANDS.items(), key=lambda pair: pair[1]["created_at"])
        for token, _ in oldest[:len(PENDING_SYSTEM_COMMANDS) - MAX_PENDING_COMMANDS]:
            PENDING_SYSTEM_COMMANDS.pop(token, None)


async def execute_system_command(cmd: str) -> str:
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=SYSTEM_COMMAND_TIMEOUT_SECONDS
        )
        output = stdout.decode("utf-8", errors="ignore").strip()
        error = stderr.decode("utf-8", errors="ignore").strip()
        return output or error or "Command executed successfully with no output."
    except asyncio.TimeoutError:
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        return f"Execution timed out after {SYSTEM_COMMAND_TIMEOUT_SECONDS} seconds."
    except Exception as exc:
        return f"Execution Error: {str(exc)}"


async def pc_shot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_telegram_owner(update.effective_user.id if update.effective_user else None):
        return await update.effective_message.reply_text("⛔ Owner-only command.")
    img_path = "screen.png"
    try:
        ImageGrab.grab(all_screens=True).save(img_path, "PNG")
        with open(img_path, "rb") as photo:
            await update.effective_message.reply_photo(photo=photo, caption="🖥️ Desktop Screenshot")
    finally:
        if os.path.exists(img_path):
            os.remove(img_path)


async def pc_cam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_telegram_owner(update.effective_user.id if update.effective_user else None):
        return await update.effective_message.reply_text("⛔ Owner-only command.")
    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        cap.release()
        return await update.effective_message.reply_text("Webcam unavailable.")
    try:
        ret, frame = cap.read()
        if ret:
            img_path = "webcam.jpg"
            cv2.imwrite(img_path, frame)
            try:
                with open(img_path, "rb") as photo:
                    await update.effective_message.reply_photo(photo=photo, caption="📷 Webcam Snapshot")
            finally:
                if os.path.exists(img_path):
                    os.remove(img_path)
        else:
            await update.effective_message.reply_text("Could not capture a webcam image.")
    finally:
        cap.release()


async def pc_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if not is_telegram_owner(user_id):
        return await update.effective_message.reply_text("⛔ Owner-only command.")
    cmd = " ".join(context.args).strip()
    if not cmd:
        return await update.effective_message.reply_text("Usage: /run <command>")
    if len(cmd) > 3000:
        return await update.effective_message.reply_text("Command is too long. Keep it under 3,000 characters.")
    prune_pending_system_commands()
    token = uuid.uuid4().hex
    now = time.monotonic()
    PENDING_SYSTEM_COMMANDS[token] = {
        "user_id": str(user_id),
        "command": cmd,
        "created_at": now,
        "expires_at": now + APPROVAL_TTL_SECONDS,
    }
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Approve and execute", callback_data=f"sysapprove:{token}"),
        InlineKeyboardButton("Reject", callback_data=f"sysreject:{token}"),
    ]])
    return await update.effective_message.reply_text(
        "⚠️ **System command approval required**\n\n"
        "Review the exact command below. It will not run unless you approve it. "
        "This approval expires in 2 minutes.\n\n"
        f"Command:\n{cmd}",
        reply_markup=keyboard,
    )


async def pc_command_approval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    user_id = query.from_user.id if query.from_user else None
    if not is_telegram_owner(user_id):
        return await query.answer("Owner-only action.", show_alert=True)

    action, _, token = (query.data or "").partition(":")
    item = PENDING_SYSTEM_COMMANDS.get(token)
    if not token or not item or item["user_id"] != str(user_id):
        return await query.answer("This approval is invalid or has expired.", show_alert=True)
    if item["expires_at"] <= time.monotonic():
        PENDING_SYSTEM_COMMANDS.pop(token, None)
        return await query.answer("This approval has expired. Submit the command again.", show_alert=True)

    if action == "sysreject":
        PENDING_SYSTEM_COMMANDS.pop(token, None)
        await query.answer("Command rejected.")
        return await query.edit_message_text("❎ System command rejected. Nothing was executed.")

    if action != "sysapprove":
        return await query.answer("Unknown approval action.", show_alert=True)

    # Remove before execution to prevent replay or duplicate callback execution.
    PENDING_SYSTEM_COMMANDS.pop(token, None)
    await query.answer("Approved. Executing command…")
    await query.edit_message_text("⏳ Approved. Executing the reviewed system command…")
    result = await execute_system_command(item["command"])
    return await query.message.reply_text(f"System command result:\n{result[:3500]}")


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required to start the local agent.")
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("shot", pc_shot))
    app.add_handler(CommandHandler("cam", pc_cam))
    app.add_handler(CommandHandler("run", pc_run))
    app.add_handler(CallbackQueryHandler(pc_command_approval, pattern=r"^sys(?:approve|reject):"))
    print("[+] Local PC Remote Agent active...")
    # python-telegram-bot's run_polling() manages its own event loop and is synchronous.
    app.run_polling()


if __name__ == "__main__":
    main()
