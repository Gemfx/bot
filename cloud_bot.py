import os
import html as html_lib
import re
import uuid
import time
import asyncio
import json
import base64
import io
import hmac
from urllib.parse import urlparse
from contextlib import asynccontextmanager

from dotenv import load_dotenv
import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, Response

from telegram import Update, BotCommand, BotCommandScopeChat, MenuButtonCommands, WebAppInfo, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    ConversationHandler,
    filters,
)
from telegram.request import HTTPXRequest

from telethon import TelegramClient
from telethon.sessions import StringSession
from website_image_generation import generate_hero_image_data_uri, generate_logo_data_uri, generate_logo_asset
import social_media_manager as social_manager
import access_control
from website_prompt_builder import parse_website_prompt
from website_design_engine import extract_site_route_manifest, render_blueprint_site_page, render_designed_website, website_quality_audit

load_dotenv()

COMMAND_RATE_LIMITS = {}


def allow_command_request(platform: str, user_id, command: str, limit: int = 5, window: int = 60) -> bool:
    """Limit costly public commands per user and command, using a monotonic clock."""
    if user_id is None:
        return False
    now = time.monotonic()
    key = (platform, str(user_id), command)
    recent = [stamp for stamp in COMMAND_RATE_LIMITS.get(key, []) if now - stamp < window]
    if len(recent) >= limit:
        COMMAND_RATE_LIMITS[key] = recent
        return False
    recent.append(now)
    COMMAND_RATE_LIMITS[key] = recent
    return True


def resolve_telegram_bot_token(environ=None):
    """Read the canonical bot token name, retaining the legacy name for compatibility."""
    source = os.environ if environ is None else environ
    return (source.get("TELEGRAM_BOT_TOKEN") or source.get("TELEGRAM_TOKEN") or "").strip()


TELEGRAM_TOKEN = resolve_telegram_bot_token()
TELEGRAM_UPDATE_MODE = os.getenv("TELEGRAM_UPDATE_MODE", "polling").strip().lower()
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
TELEGRAM_WEBHOOK_PATH = "/telegram/webhook"
TELEGRAM_BOT_USERNAME = ""
ALLOWED_USERS = [x.strip() for x in os.getenv("ALLOWED_USERS", "").split(",") if x.strip()]

TELEGRAM_OWNER_IDS = set(ALLOWED_USERS)
if os.getenv("TELEGRAM_OWNER_ID", "").strip():
    TELEGRAM_OWNER_IDS.add(os.getenv("TELEGRAM_OWNER_ID").strip())

def is_telegram_owner(user_id) -> bool:
    return bool(user_id is not None and TELEGRAM_OWNER_IDS and str(user_id) in TELEGRAM_OWNER_IDS)

async def is_telegram_user_allowed(user_id) -> bool:
    if is_telegram_owner(user_id):
        return True
    if user_id is None:
        return False
    try:
        return await asyncio.to_thread(access_control.is_approved, "telegram", user_id)
    except Exception as exc:
        print(f"[!] Telegram user access lookup failed closed: {exc}")
        return False

async def access_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Block every unapproved Telegram interaction before feature handlers run."""
    user = update.effective_user
    if not user or is_telegram_owner(user.id):
        return
    message = update.effective_message
    text = (message.text or "").strip() if message else ""
    is_start_command = bool(text and text.split(maxsplit=1)[0].split("@", 1)[0].lower() == "/start")
    if is_start_command:
        try:
            record, created = await asyncio.to_thread(
                access_control.request_access, "telegram", user.id,
                user.full_name, user.username or ""
            )
            if record.get("status") == "approved":
                await message.reply_text("Your access is already approved. Send /help to get started.")
            else:
                await message.reply_text("🔐 Your access request is pending owner approval. I'll let you know when it is approved.")
                if created:
                    keyboard = InlineKeyboardMarkup([[
                        InlineKeyboardButton("Approve", callback_data=f"access:approve:{record['request_id']}"),
                        InlineKeyboardButton("Reject", callback_data=f"access:reject:{record['request_id']}"),
                    ]])
                    notice = (
                        "🔔 NEW BOT ACCESS REQUEST\\n"
                        f"Name: {user.full_name}\\nUsername: @{user.username or 'not set'}\\n"
                        f"Telegram ID: {user.id}\\nRequest: {record['request_id']}"
                    )
                    for owner_id in TELEGRAM_OWNER_IDS:
                        try:
                            await context.bot.send_message(chat_id=int(owner_id), text=notice, reply_markup=keyboard)
                        except Exception as exc:
                            print(f"[!] Access request notification failed for Telegram owner {owner_id}: {exc}")
        except Exception as exc:
            print(f"[!] Telegram access request could not be saved: {exc}")
            await message.reply_text("Access requests are temporarily unavailable. Please try again later.")
        raise ApplicationHandlerStop
    try:
        record = await asyncio.to_thread(access_control.get_access, "telegram", user.id)
    except Exception as exc:
        print(f"[!] Telegram access check failed closed: {exc}")
        if message:
            await message.reply_text("Access verification is temporarily unavailable. Please try again later.")
        elif update.callback_query:
            await update.callback_query.answer("Access verification unavailable.", show_alert=True)
        raise ApplicationHandlerStop
    if record.get("status") != "approved":
        if message:
            await message.reply_text("🔒 This bot is invite-only. Send /start to request access.")
        elif update.callback_query:
            await update.callback_query.answer("Access pending approval.", show_alert=True)
        raise ApplicationHandlerStop


async def access_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if not is_telegram_owner(user_id):
        return await update.effective_message.reply_text("Owner-only command.")
    try:
        pending = await asyncio.to_thread(access_control.list_pending)
    except Exception as exc:
        print(f"[!] Could not list access requests: {exc}")
        return await update.effective_message.reply_text("Access store unavailable. Check Supabase Storage configuration.")
    if not pending:
        return await update.effective_message.reply_text("There are no pending access requests.")
    lines = ["PENDING ACCESS REQUESTS"]
    for item in pending[:30]:
        lines.append(f"• {item.get('request_id')} | {item.get('platform')} | {item.get('display_name') or 'User'} | ID: {item.get('user_id')}")
    await update.effective_message.reply_text("\\n".join(lines))


async def access_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_telegram_owner(update.effective_user.id if update.effective_user else None):
        await query.answer("Owner-only action.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("approve", "reject"):
        await query.answer("Invalid request.", show_alert=True)
        return

    decision = "approved" if parts[1] == "approve" else "rejected"
    # Acknowledge immediately so Telegram does not leave the button spinning
    # while Supabase performs its read/update/write operations.
    await query.answer("Processing approval..." if decision == "approved" else "Processing rejection...")

    try:
        record = await asyncio.to_thread(
            access_control.decide_access, parts[2], decision, query.from_user.id
        )
    except Exception as exc:
        print(f"[!] Access decision could not be saved: {type(exc).__name__}: {exc}")
        try:
            await query.edit_message_text(
                "⚠️ Could not save this access decision. Please check the Render logs and try again."
            )
        except Exception as edit_exc:
            print(f"[!] Could not update access decision message: {type(edit_exc).__name__}: {edit_exc}")
        return

    if not record:
        await query.edit_message_text("⚠️ This access request was not found or has already been handled.")
        return

    await query.edit_message_text(
        f"Access {decision}: {record.get('display_name') or 'User'} "
        f"({record.get('platform')} ID {record.get('user_id')})."
    )
    if record.get("platform") == "telegram" and tg_app_global:
        try:
            await tg_app_global.bot.send_message(
                chat_id=int(record["user_id"]),
                text=(
                    "👋 Welcome to Shadowsmeinbot!\\n\\n"
                    "Your access is approved. Your all-in-one AI assistant is ready to help you create, explore and build.\\n\\n"
                    "🤖 AI chat and assistance\\n"
                    "🎨 Image and logo generation\\n"
                    "🌐 Website and web-app creation\\n"
                    "💹 Cryptocurrency price lookups\\n"
                    "📱 Social media tools\\n\\n"
                    "Get started with /help to see the available commands.\\n"
                    "🚀 Welcome aboard!"
                    if decision == "approved" else
                    "Your access request was not approved. Contact the bot owner if you think this is a mistake."
                )
            )
        except Exception as exc:
            print(f"[!] Could not notify Telegram user about access decision: {type(exc).__name__}: {exc}")
    elif record.get("platform") == "discord" and discord_bot_global:
        try:
            target = await discord_bot_global.fetch_user(int(record["user_id"]))
            await target.send(
                "✅ Your access has been approved. You can now use the bot."
                if decision == "approved" else
                "Your access request was not approved. Contact the bot owner if you think this is a mistake."
            )
        except Exception as exc:
            print(f"[!] Could not notify Discord user about access decision: {type(exc).__name__}: {exc}")

try:
    TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "0").strip() or "0")
except ValueError:
    TELEGRAM_API_ID = 0
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "").strip()


def telegram_session_credentials_configured() -> bool:
    return TELEGRAM_API_ID > 0 and bool(TELEGRAM_API_HASH)
MINING_BOT_USERNAMES = [b.strip() for b in os.getenv("MINING_BOT_USERNAME", "@UltrawalletTrade_Bot,@ATF_AIRDROP_bot").split(",") if b.strip()]

STATUS_COMMAND = "/claim"
MINING_STATUS_STORE = {}
EDIT_PREVIEW_DRAFTS = {}


def prune_edit_preview_drafts(now: float | None = None, max_entries: int = 100) -> None:
    """Remove expired previews and bound memory used by abandoned edit drafts."""
    current_time = time.time() if now is None else now
    for token, draft in list(EDIT_PREVIEW_DRAFTS.items()):
        if not draft.get("saving") and draft.get("expires_at", 0) < current_time:
            EDIT_PREVIEW_DRAFTS.pop(token, None)
    excess = len(EDIT_PREVIEW_DRAFTS) - max(1, int(max_entries))
    if excess > 0:
        removable = sorted(
            ((draft.get("expires_at", 0), token) for token, draft in EDIT_PREVIEW_DRAFTS.items()
             if not draft.get("saving")),
            key=lambda item: item[0],
        )
        for _, token in removable[:excess]:
            EDIT_PREVIEW_DRAFTS.pop(token, None)

GENERATED_SITES_DIR = os.getenv("GENERATED_SITES_DIR", "generated_sites")
os.makedirs(GENERATED_SITES_DIR, exist_ok=True)
PROJECTS_INDEX_PATH = os.path.join(GENERATED_SITES_DIR, "projects.json")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SUPABASE_BUCKET = os.getenv("SUPABASE_STORAGE_BUCKET", "generated-websites").strip()


def supabase_storage_configured() -> bool:
    return bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY and SUPABASE_BUCKET)


def supabase_storage_request(method: str, object_path: str, **kwargs):
    if not supabase_storage_configured():
        raise RuntimeError("Supabase Storage is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.")
    safe_path = "/".join(requests.utils.quote(part, safe="") for part in object_path.strip("/").split("/"))
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{safe_path}"
    headers = {"apikey": SUPABASE_SERVICE_ROLE_KEY}
    # New Supabase secret keys (sb_secret_...) are API keys, not JWTs.
    # Legacy service_role JWTs are also accepted as Bearer tokens.
    if not SUPABASE_SERVICE_ROLE_KEY.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {SUPABASE_SERVICE_ROLE_KEY}"
    headers.update(kwargs.pop("headers", {}))
    # Retry transient network errors and Supabase throttling/server failures.
    last_error = None
    for attempt in range(3):
        try:
            response = requests.request(method, url, headers=headers, timeout=30, **kwargs)
            if response.status_code == 429 or response.status_code >= 500:
                response.raise_for_status()
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last_error = exc
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code is not None and status_code != 429 and status_code < 500:
                raise
            if attempt < 2:
                time.sleep(0.8 * (2 ** attempt))
    raise RuntimeError(f"Supabase Storage request failed after 3 attempts: {last_error}") from last_error


def upload_site_to_supabase(site_id: str, html_code: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise ValueError("Invalid Mini-App site ID.")
    supabase_storage_request(
        "POST", f"sites/{site_id}.html",
        data=html_code.encode("utf-8"),
        headers={"Content-Type": "text/html; charset=utf-8", "x-upsert": "true"},
    )
    # Confirm the object is readable before the builder reports success.
    saved_html = download_site_from_supabase(site_id)
    if saved_html != html_code:
        raise RuntimeError(f"Supabase verification failed for Mini-App {site_id}.")


def cleanup_site_image(site_id: str) -> None:
    """Best-effort removal of an optional image that could not be published."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(site_id)):
        raise ValueError("Invalid Mini-App site ID.")
    try:
        supabase_storage_request("DELETE", f"sites/{site_id}.jpg")
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code != 404:
            print(f"[!] Could not clean up unpublished site image: {type(exc).__name__}")
    except Exception as exc:
        print(f"[!] Could not clean up unpublished site image: {type(exc).__name__}")


def cleanup_failed_site_build(site_id: str) -> None:
    """Best-effort removal of cloud and local artifacts from an unpublished build."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(site_id)):
        raise ValueError("Invalid Mini-App site ID.")
    for object_path in (f"sites/{site_id}.html", f"sites/{site_id}.jpg"):
        try:
            supabase_storage_request("DELETE", object_path)
        except requests.RequestException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code != 404:
                print(f"[!] Could not clean up unpublished site object {object_path}: {type(exc).__name__}")
        except Exception as exc:
            print(f"[!] Could not clean up unpublished site object {object_path}: {type(exc).__name__}")
    local_path = os.path.join(GENERATED_SITES_DIR, f"{site_id}.html")
    try:
        if os.path.exists(local_path):
            os.remove(local_path)
    except OSError as exc:
        print(f"[!] Could not remove unpublished local site file: {type(exc).__name__}")


def download_site_from_supabase(site_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise ValueError("Invalid Mini-App site ID.")
    response = supabase_storage_request("GET", f"sites/{site_id}.html")
    # Supabase may omit a charset; requests can then decode non-ASCII HTML incorrectly.
    # The builder uploads UTF-8 bytes, so decode explicitly as UTF-8 for verification.
    return response.content.decode("utf-8")


def ensure_site_file_available(site_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise ValueError("Invalid Mini-App site ID.")
    file_path = os.path.join(GENERATED_SITES_DIR, f"{site_id}.html")
    if os.path.exists(file_path):
        return file_path
    html_code = download_site_from_supabase(site_id)
    temp_path = file_path + ".restore.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(html_code)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, file_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return file_path


def upload_projects_index(projects: list) -> None:
    payload = json.dumps(projects, ensure_ascii=False, indent=2).encode("utf-8")
    supabase_storage_request(
        "POST", "metadata/projects.json",
        data=payload,
        headers={"Content-Type": "application/json", "x-upsert": "true"},
    )
    # Read-after-write verification prevents silently claiming a backup succeeded.
    saved_projects = download_projects_index()
    if saved_projects != projects:
        raise RuntimeError("Supabase verification failed for the saved Mini-App index.")


def download_projects_index() -> list:
    response = supabase_storage_request("GET", "metadata/projects.json")
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("The Supabase Mini-App index has an invalid format.")
    return payload


USER_WEB_PROJECTS = {}
SITE_REQUEST_RATE_LIMIT = {}
SITE_REQUEST_IDEMPOTENCY = {}
# Crypto provider caches are process-local and deliberately short-lived.
COINGECKO_COIN_CATALOGUE = []  # legacy variable name retained for builder compatibility
COINGECKO_CATALOGUE_FETCHED_AT = 0
CRYPTO_SEARCH_CACHE = {}
CRYPTO_PRICE_CACHE = {}
BINANCE_SYMBOLS_CACHE = {"fetched_at": 0, "symbols": set()}
CRYPTO_SEARCH_TTL = 15 * 60
CRYPTO_PRICE_TTL = 60
CRYPTO_CATALOGUE_TTL = 6 * 60 * 60

STEP_TYPE, STEP_TITLE, STEP_DESC, STEP_ITEMS, STEP_THEME, STEP_STYLE, STEP_PROMPT, STEP_PROMPT_REVIEW, STEP_PROMPT_DETAILS, STEP_ASSETS, STEP_GUIDED_DETAILS = range(11)

DYNAMIC_CONFIG = {
    "polling_interval": 900,
    "auto_claim_enabled": True,
    "active_bots": list(MINING_BOT_USERNAMES)
}

telethon_client_one = None
tg_app_global = None
telegram_service_ready = False
discord_bot_global = None
discord_task = None

TICKER_MAP = {
    "usdt": "tether", "btc": "bitcoin", "eth": "ethereum",
    "sol": "solana", "bnb": "binancecoin", "xrp": "ripple",
    "doge": "dogecoin", "ada": "cardano"
}

async def telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log Telegram handler failures with the associated update ID."""
    update_id = getattr(update, "update_id", None)
    error = context.error
    print(f"[!] Telegram update handler failed: update_id={update_id}, error_type={type(error).__name__}, error={error!r}")


THEME_PALETTES = {
    "emerald": {"label": "Emerald", "hex": "#10b981"},
    "blue": {"label": "Ocean Blue", "hex": "#0ea5e9"},
    "purple": {"label": "Royal Purple", "hex": "#a855f7"},
    "gold": {"label": "Luxury Gold", "hex": "#f59e0b"},
    "rose": {"label": "Rose", "hex": "#f43f5e"},
    "red": {"label": "Crimson", "hex": "#ef4444"},
    "orange": {"label": "Sunset Orange", "hex": "#f97316"},
    "yellow": {"label": "Solar Yellow", "hex": "#eab308"},
    "teal": {"label": "Teal", "hex": "#14b8a6"},
    "cyan": {"label": "Electric Cyan", "hex": "#06b6d4"},
    "indigo": {"label": "Indigo", "hex": "#6366f1"},
    "pink": {"label": "Pink", "hex": "#ec4899"},
    "slate": {"label": "Slate", "hex": "#64748b"},
}

@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_app_global, telethon_client_one, telegram_service_ready, TELEGRAM_BOT_USERNAME
    telegram_service_ready = False

    if TELEGRAM_TOKEN:
        tg_app_global = ApplicationBuilder().token(TELEGRAM_TOKEN).request(HTTPXRequest(connect_timeout=30.0, read_timeout=30.0)).build()

        build_conv = ConversationHandler(
            entry_points=[CommandHandler(["build", "BUILD"], build_start), CallbackQueryHandler(miniapp_build_start, pattern=r"^miniapp:build$")],
            states={
                STEP_TYPE:  [CallbackQueryHandler(build_step_type, pattern=r"^builder:type:"), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_type)],
                STEP_TITLE: [CallbackQueryHandler(build_step_title, pattern=r"^builder:title:"), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_title)],
                STEP_DESC:  [CallbackQueryHandler(build_step_desc, pattern=r"^builder:desc:"), MessageHandler(filters.Document.ALL, build_step_desc_document), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_desc)],
                STEP_ITEMS: [CallbackQueryHandler(build_item_callback, pattern=r"^bi:"), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_items)],
                STEP_THEME: [CallbackQueryHandler(build_step_theme, pattern=r"^builder:theme:"), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_theme)],
                STEP_STYLE: [CallbackQueryHandler(build_step_style, pattern=r"^builder:style:"), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_style)],
                STEP_PROMPT: [MessageHandler(filters.Document.ALL, build_step_prompt_document), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_prompt)],
                STEP_PROMPT_REVIEW: [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_prompt_review)],
                STEP_PROMPT_DETAILS: [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_prompt_details)],
                STEP_ASSETS: [CallbackQueryHandler(build_logo_callback, pattern=r"^logo:"), MessageHandler(filters.PHOTO, build_step_asset_photo), MessageHandler(filters.Document.IMAGE, build_step_asset_document), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_assets)],
                STEP_GUIDED_DETAILS: [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_guided_details)],
            },
            fallbacks=[CommandHandler(["cancel", "CANCEL"], build_cancel)],
        )

        # Run the access gate before all feature handlers; owner accounts pass through.
        tg_app_global.add_handler(MessageHandler(filters.ALL, access_gate), group=-1)
        tg_app_global.add_handler(CommandHandler("access", access_list))
        tg_app_global.add_handler(CallbackQueryHandler(access_decision_callback, pattern=r"^access:"))
        tg_app_global.add_handler(build_conv)
        # Keep /cancel available even if the conversation state is missing or stale.
        tg_app_global.add_handler(CommandHandler(["cancel", "CANCEL"], build_cancel))
        # Route inline-keyboard callbacks globally. ConversationHandler can otherwise
        # swallow callback updates when its current state is out of sync.
        tg_app_global.add_handler(CallbackQueryHandler(crypto_coin_callback, pattern=r"^cc:"))
        tg_app_global.add_handler(CallbackQueryHandler(crypto_menu_callback, pattern=r"^crypto:"))
        tg_app_global.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_order))
        tg_app_global.add_handler(CommandHandler(["start", "START"], tg_start))
        tg_app_global.add_handler(CommandHandler(["miniapp", "MINIAPP"], tg_miniapp))
        tg_app_global.add_handler(CommandHandler(["help", "HELP"], tg_help))
        tg_app_global.add_handler(CommandHandler(["sm", "SM"], tg_social_media))
        tg_app_global.add_handler(CommandHandler(["crypto", "CRYPTO"], tg_crypto))
        tg_app_global.add_handler(CommandHandler(["myapps", "MYAPPS"], tg_myapps))
        tg_app_global.add_handler(CommandHandler(["edit", "EDIT"], tg_edit))
        tg_app_global.add_handler(CallbackQueryHandler(tg_edit_callback, pattern=r"^edit(f)?:"))
        tg_app_global.add_handler(CallbackQueryHandler(tg_edit_preview_callback, pattern=r'^editpreview:'))
        tg_app_global.add_handler(CallbackQueryHandler(tg_app_dashboard_callback, pattern="^appdash:"))
        tg_app_global.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, tg_edit_value))
        tg_app_global.add_error_handler(telegram_error_handler)

        await tg_app_global.initialize()
        await tg_app_global.start()

        tg_menu = [
            BotCommand("start", "Open Shadowsmeinbot"),
            BotCommand("miniapp", "Open Mini App dashboard"),
            BotCommand("build", "Interactive Mini-App Builder"),
            BotCommand("myapps", "View your saved Mini-Apps"),
            BotCommand("edit", "Update an existing Mini-App"),
            BotCommand("cancel", "Cancel Current Build"),
            BotCommand("crypto", "Crypto Price Lookup"),
            BotCommand("sm", "Social Media Manager"),
            BotCommand("help", "Show Commands"),
        ]
        # Regular users receive the standard feature menu. Owner-only commands
        # are added only to each configured owner's private command scope.
        await tg_app_global.bot.set_my_commands(tg_menu)
        try:
            bot_identity = await tg_app_global.bot.get_me()
            TELEGRAM_BOT_USERNAME = (bot_identity.username or "").strip()
        except Exception as exc:
            print(f"[!] Could not resolve Telegram bot username for Mini App shortcuts: {type(exc).__name__}")
        # Keep Telegram's menu button on the bot command list instead of replacing it
        # with the Mini App launcher. The Mini App remains available from its own
        # welcome/dashboard entry points and the /miniapp route.
        try:
            await tg_app_global.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
            print("[+] Telegram command menu button configured.")
        except Exception as exc:
            print(f"[!] Could not configure Telegram command menu button: {type(exc).__name__}: {exc}")
        owner_menu = [*tg_menu, BotCommand("access", "Manage pending access requests")]
        for owner_id in TELEGRAM_OWNER_IDS:
            try:
                await tg_app_global.bot.set_my_commands(
                    owner_menu,
                    scope=BotCommandScopeChat(chat_id=int(owner_id)),
                )
            except (TypeError, ValueError) as exc:
                print(f"[!] Could not register owner Telegram command menu for configured owner: {type(exc).__name__}")

        if TELEGRAM_UPDATE_MODE == "webhook":
            webhook_base = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
            parsed_webhook_base = urlparse(webhook_base)
            if (
                parsed_webhook_base.scheme.lower() != "https"
                or not parsed_webhook_base.hostname
                or parsed_webhook_base.username
                or parsed_webhook_base.password
                or parsed_webhook_base.query
                or parsed_webhook_base.fragment
            ):
                raise RuntimeError("TELEGRAM_UPDATE_MODE=webhook requires a valid HTTPS RENDER_EXTERNAL_URL.")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", TELEGRAM_WEBHOOK_SECRET):
                raise RuntimeError("TELEGRAM_WEBHOOK_SECRET must contain 1-256 letters, numbers, underscores or hyphens.")
            webhook_url = f"{webhook_base}{TELEGRAM_WEBHOOK_PATH}"
            # Re-register and verify on every process start; retry transient API/network failures.
            last_webhook_error = None
            for attempt in range(1, 4):
                try:
                    await tg_app_global.bot.set_webhook(
                        url=webhook_url,
                        secret_token=TELEGRAM_WEBHOOK_SECRET,
                        allowed_updates=Update.ALL_TYPES,
                        drop_pending_updates=False,
                        max_connections=10,
                    )
                    webhook_info = await tg_app_global.bot.get_webhook_info()
                    if webhook_info.url != webhook_url:
                        raise RuntimeError("Telegram webhook URL verification failed.")
                    print(f"[+] Telegram webhook verified: pending_updates={webhook_info.pending_update_count}, max_connections={webhook_info.max_connections}.")
                    if webhook_info.last_error_message:
                        print(f"[!] Telegram reports a previous webhook delivery error: {webhook_info.last_error_message}")
                    last_webhook_error = None
                    break
                except Exception as exc:
                    last_webhook_error = exc
                    print(f"[!] Telegram webhook setup attempt {attempt}/3 failed: {type(exc).__name__}: {exc}")
                    if attempt < 3:
                        await asyncio.sleep(2 ** attempt)
            if last_webhook_error is not None:
                raise RuntimeError("Telegram webhook could not be configured after 3 attempts.") from last_webhook_error
        elif TELEGRAM_UPDATE_MODE == "polling":
            # Webhooks and getUpdates are mutually exclusive. Remove any
            # previously registered webhook while preserving pending updates.
            await tg_app_global.bot.delete_webhook(drop_pending_updates=False)
            await tg_app_global.updater.start_polling(drop_pending_updates=False)
            print("[+] Telegram long polling started.")
        else:
            raise RuntimeError("TELEGRAM_UPDATE_MODE must be either 'polling' or 'webhook'.")

    # Optional Discord companion. It shares this service process; on Render Free,
    # the web service may sleep, so Discord availability is not guaranteed.
    global discord_bot_global, discord_task
    discord_token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if discord_token:
        import bot_core as bot_core_module

        discord_bot_global = bot_core_module.discord_bot

        # Cloud-hosted services have no access to the owner's local desktop.
        # Remove commands that inspect/control the host machine.
        for command_name in (
            "run", "shot", "cam", "inspect", "download",
            "specs", "uptime", "processes",
        ):
            discord_bot_global.remove_command(command_name)

        discord_task = asyncio.create_task(discord_bot_global.start(discord_token))
        print("[+] Discord companion startup requested.")

    session_one = os.getenv("SESSION_STRING_ONE", "").strip()
    if session_one and not telegram_session_credentials_configured():
        print("[!] SESSION_STRING_ONE is set but TELEGRAM_API_ID or TELEGRAM_API_HASH is missing/invalid. Skipping the auto-claimer.")
    elif session_one:
        try:
            telethon_client_one = TelegramClient(StringSession(session_one), TELEGRAM_API_ID, TELEGRAM_API_HASH)
            await telethon_client_one.connect()
            if await telethon_client_one.is_user_authorized():
                asyncio.create_task(auto_claimer_loop(telethon_client_one, "Account-1"))
            else:
                print("[!] Account-1 session is not authorized. Skipping auto-claimer; no interactive login will be attempted.")
                await telethon_client_one.disconnect()
        except Exception as e:
            print(f"[!] Failed Account-1: {e}")

    telegram_service_ready = bool(tg_app_global is not None and TELEGRAM_UPDATE_MODE in {"webhook", "polling"})
    print("[+] Cloud Bot & Interactive Builder started.")
    yield

    telegram_service_ready = False
    if discord_bot_global and not discord_bot_global.is_closed():
        await discord_bot_global.close()
    if discord_task:
        try:
            await discord_task
        except Exception as e:
            print(f"[!] Discord companion stopped: {e}")
    if tg_app_global:
        # A webhook is deliberately left registered during shutdown so Telegram
        # can deliver updates again when the sleeping service wakes.
        if tg_app_global.updater and tg_app_global.updater.running:
            await tg_app_global.updater.stop()
        await tg_app_global.stop()
        await tg_app_global.shutdown()

api_app = FastAPI(title="Cloud Bot & Interactive Web Studio API", lifespan=lifespan)


@api_app.get("/miniapp", response_class=HTMLResponse)
async def serve_telegram_miniapp():
    """Serve the Shadowsmeinbot launch hub opened from Telegram's Mini App button."""
    if not get_public_site_base_url():
        raise HTTPException(status_code=503, detail="Mini App public URL is not configured.")
    bot_username = re.sub(r"[^A-Za-z0-9_]", "", TELEGRAM_BOT_USERNAME)
    if not bot_username:
        raise HTTPException(status_code=503, detail="Telegram bot identity is not ready.")
    safe_username = html_lib.escape(bot_username, quote=True)
    page = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#101713"><title>Shadowsmeinbot</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:dark;--bg:#101713;--line:#2b3b31;--text:#f4f7f4;--muted:#a8b5ac;--accent:#39d69a}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 85% 0%,#1d4434 0,transparent 42%),var(--bg);color:var(--text);font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;padding:calc(24px + env(safe-area-inset-top)) 18px calc(24px + env(safe-area-inset-bottom))}
main{max-width:680px;margin:0 auto}.eyebrow{color:var(--accent);font-size:11px;font-weight:800;letter-spacing:2px;text-transform:uppercase}h1{font-size:clamp(30px,7vw,46px);line-height:1.05;letter-spacing:-1.5px;margin:10px 0}.intro{color:var(--muted);margin:0 0 26px}.section{font-size:12px;color:var(--muted);font-weight:800;letter-spacing:1.5px;text-transform:uppercase;margin:24px 0 12px}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.tile{min-height:126px;text-align:left;padding:17px;border:1px solid var(--line);border-radius:18px;background:linear-gradient(145deg,#1b2921,#151e19);color:var(--text);text-decoration:none;display:flex;flex-direction:column;justify-content:space-between;gap:10px}.tile:active{transform:scale(.985)}.emoji{font-size:24px}.tile strong{display:block;font-size:15px}.tile small{display:block;color:var(--muted);font-size:12px;margin-top:3px}.wide{grid-column:1/-1;min-height:92px;background:#1b3428;border-color:#32634a}footer{color:var(--muted);font-size:11px;text-align:center;margin-top:28px}
@media(max-width:360px){.grid{grid-template-columns:1fr}.wide{grid-column:auto}}
</style></head><body><main>
<div class="eyebrow">Your AI workspace</div><h1>Shadowsmeinbot</h1><p class="intro">Create, manage and explore from one place. Choose what you want to do next.</p>
<div class="section">Get started</div><div class="grid">
<a class="tile wide" href="#" data-action="build"><span class="emoji">🌐</span><span><strong>Build a Website</strong><small>Create a new website or Mini-App with the guided builder.</small></span></a>
<a class="tile" href="#" data-action="myapps"><span class="emoji">📚</span><span><strong>My Mini-Apps</strong><small>View your saved projects.</small></span></a>
<a class="tile" href="#" data-action="edit"><span class="emoji">✏️</span><span><strong>Edit a Project</strong><small>Update an existing Mini-App.</small></span></a>
<a class="tile" href="#" data-action="crypto"><span class="emoji">💹</span><span><strong>Crypto Prices</strong><small>Look up supported coins.</small></span></a>
<a class="tile" href="#" data-action="social"><span class="emoji">📱</span><span><strong>Social Media Tools</strong><small>Open your social workspace.</small></span></a>
<a class="tile" href="#" data-action="help"><span class="emoji">❔</span><span><strong>Help & Commands</strong><small>See how to use the bot.</small></span></a>
</div><footer>Secure access is managed by Shadowsmeinbot.</footer></main>
<script>
const tg=window.Telegram?.WebApp;if(tg){tg.ready();tg.expand();}
const bot="__BOT_USERNAME__";document.querySelectorAll("[data-action]").forEach(el=>el.addEventListener("click",e=>{e.preventDefault();const action=el.dataset.action;const url="https://t.me/"+bot+"?start="+encodeURIComponent(action);if(tg?.openTelegramLink)tg.openTelegramLink(url);else window.location.href=url;}));
</script></body></html>"""
    return HTMLResponse(page.replace("__BOT_USERNAME__", safe_username))


@api_app.post(TELEGRAM_WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    """Receive Telegram updates when webhook mode is explicitly enabled."""
    if TELEGRAM_UPDATE_MODE != "webhook":
        raise HTTPException(status_code=404, detail="Telegram webhook mode is not enabled.")
    if tg_app_global is None or not telegram_service_ready:
        raise HTTPException(status_code=503, detail="Telegram bot is not ready.")

    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not supplied_secret or not hmac.compare_digest(supplied_secret, TELEGRAM_WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Invalid webhook secret.")

    # Read incrementally so oversized requests are rejected before the full
    # payload is buffered in application memory.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 1_048_576:
            raise HTTPException(status_code=413, detail="Telegram update is too large.")
    try:
        payload = json.loads(bytes(body))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid Telegram update payload.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid Telegram update payload.")

    try:
        update = Update.de_json(payload, tg_app_global.bot)
    except (KeyError, TypeError, ValueError):
        # Telegram update objects require fields such as update_id. Treat
        # structurally incomplete payloads as client errors, not server errors.
        raise HTTPException(status_code=400, detail="Invalid Telegram update payload.")

    # Queue the update so long-running handlers (for example website generation)
    # do not hold Telegram's webhook request open until they finish.
    await tg_app_global.update_queue.put(update)
    print(f"[+] Telegram webhook update accepted: update_id={update.update_id}, queue_size={tg_app_global.update_queue.qsize()}.")
    return {"ok": True}


@api_app.get("/health/live", response_class=JSONResponse)
def health_live():
    """Liveness probe for the HTTP process."""
    return {"status": "alive"}


@api_app.get("/health/ready", response_class=JSONResponse)
def health_ready():
    """Readiness probe for completed Telegram startup."""
    if TELEGRAM_TOKEN and not telegram_service_ready:
        raise HTTPException(status_code=503, detail="Telegram service is starting or unavailable.")
    return {"status": "ready", "telegram": "ready" if telegram_service_ready else "not_configured"}


@api_app.get("/", response_class=JSONResponse)
def root():
    return {"status": "online", "service": "Cloud Bot & Interactive Builder Active"}

@api_app.get("/assets/{site_id}.jpg")
async def generated_site_image(site_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise HTTPException(status_code=404, detail="Image not found.")
    try:
        response = supabase_storage_request("GET", f"sites/{site_id}.jpg")
        from fastapi.responses import Response
        return Response(content=response.content, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable"})
    except Exception:
        raise HTTPException(status_code=404, detail="Image not found.")


@api_app.get("/assets/{site_id}/{asset_name}.jpg")
async def generated_site_section_image(site_id: str, asset_name: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", asset_name):
        raise HTTPException(status_code=404, detail="Image not found.")
    try:
        response = supabase_storage_request("GET", f"sites/{site_id}-{asset_name}.jpg")
        return Response(content=response.content, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable"})
    except Exception:
        raise HTTPException(status_code=404, detail="Image not found.")


SITE_PAGE_SLUGS = frozenset({"home", "services", "about", "contact"})


def generated_site_page_slugs(html_code: str):
    manifest = extract_site_route_manifest(html_code)
    return {page["slug"] for page in manifest} if manifest else set(SITE_PAGE_SLUGS)


def render_site_page(html_code: str, site_id: str, page_slug: str, canonical_url: str = "") -> str:
    """Render a page-specific view and page-level search metadata."""
    blueprint_page = render_blueprint_site_page(html_code, site_id, page_slug, canonical_url)
    if blueprint_page is not None:
        return blueprint_page
    if page_slug not in SITE_PAGE_SLUGS:
        raise ValueError("Unsupported website page.")

    title_match = re.search(r"<title>(.*?)</title>", html_code, flags=re.IGNORECASE | re.DOTALL)
    site_title = html_lib.unescape(title_match.group(1)).strip() if title_match else "Website"
    description_match = re.search(
        r"""<meta\s+name=[\"']description[\"']\s+content=[\"'](.*?)[\"']""",
        html_code,
        flags=re.IGNORECASE | re.DOTALL,
    )
    site_description = html_lib.unescape(description_match.group(1)).strip() if description_match else ""
    page_meta = {
        "home": ("", site_description or f"Welcome to {site_title}."),
        "services": ("Services", f"Explore the services offered by {site_title}. {site_description}"),
        "about": ("About", f"Learn more about {site_title}, our story and what we do. {site_description}"),
        "contact": ("Contact", f"Get in touch with {site_title}. {site_description}"),
    }
    page_label, page_description = page_meta[page_slug]
    page_title = f"{page_label} | {site_title}" if page_label else site_title
    page_title = page_title[:160]
    page_description = page_description[:300]
    escaped_title = html_lib.escape(page_title, quote=True)
    escaped_description = html_lib.escape(page_description, quote=True)
    escaped_canonical = html_lib.escape(canonical_url, quote=True)
    hero_image_match = re.search(r"""<img\s+class=["']hero-photo["'][^>]*?src=["']([^"']+)["']""", html_code, flags=re.IGNORECASE)
    hero_image_url = html_lib.unescape(hero_image_match.group(1)).strip() if hero_image_match else ""
    if not re.match(r"^https://", hero_image_url, flags=re.IGNORECASE):
        hero_image_url = ""
    escaped_hero_image = html_lib.escape(hero_image_url, quote=True)
    html_code = re.sub(r"<title>.*?</title>", f"<title>{escaped_title}</title>", html_code, count=1, flags=re.IGNORECASE | re.DOTALL)
    html_code = re.sub(
        r"""<meta\s+name=[\"']description[\"']\s+content=[\"'].*?[\"']\s*/?>""",
        f'<meta name="description" content="{escaped_description}">',
        html_code,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    page_schema = json.dumps({
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": page_title,
        "description": page_description,
        **({"url": canonical_url} if canonical_url else {}),
    }, ensure_ascii=False).replace("<", "\\u003c")
    breadcrumb_labels = {"home": "Home", "services": "Services", "about": "About", "contact": "Contact"}
    home_canonical_url = (canonical_url.rsplit("/", 1)[0] if page_slug != "home" else canonical_url) if canonical_url else ""
    breadcrumb_items = [
        {"@type": "ListItem", "position": 1, "name": "Home", **({"item": home_canonical_url} if home_canonical_url else {})}
    ]
    if page_slug != "home":
        breadcrumb_items.append({"@type": "ListItem", "position": 2, "name": breadcrumb_labels[page_slug], **({"item": canonical_url} if canonical_url else {})})
    breadcrumb_schema = json.dumps({
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": breadcrumb_items,
    }, ensure_ascii=False).replace("<", "\\u003c")
    seo_tags = (
        (f'<link rel="canonical" href="{escaped_canonical}">' if canonical_url else "")
        + f'<meta property="og:title" content="{escaped_title}">'
        + f'<meta property="og:description" content="{escaped_description}">'
        + (f'<meta property="og:url" content="{escaped_canonical}">' if canonical_url else "")
        + (f'<meta property="og:image" content="{escaped_hero_image}">' if escaped_hero_image else "")
        + f'<meta name="twitter:card" content="{"summary_large_image" if escaped_hero_image else "summary"}">'
        + f'<meta name="twitter:title" content="{escaped_title}">'
        + f'<meta name="twitter:description" content="{escaped_description}">'
        + (f'<meta name="twitter:image" content="{escaped_hero_image}">' if escaped_hero_image else "")
        + f'<script type="application/ld+json">{page_schema}</script>'
        + f'<script type="application/ld+json">{breadcrumb_schema}</script>'
    )
    html_code = re.sub(r"</head>", seo_tags + "</head>", html_code, count=1, flags=re.IGNORECASE)

    page_css = """
#contact-page{display:none}
.page-breadcrumb{padding:12px clamp(20px,6vw,90px);font-size:12px;color:var(--muted);border-bottom:1px solid var(--line)}
.page-breadcrumb a{color:inherit;text-decoration:none}
.page-breadcrumb a:hover{text-decoration:underline}
.page-breadcrumb [aria-current="page"]{color:var(--ink);font-weight:700}
body[data-current-page="home"] .page-breadcrumb{display:none}
body[data-current-page="home"] #offerings,body[data-current-page="home"] #about,body[data-current-page="home"] footer{display:none}
body[data-current-page="services"] #home>.hero,body[data-current-page="services"] #home>.trust,body[data-current-page="services"] #about,body[data-current-page="services"] footer{display:none}
body[data-current-page="about"] #home>.hero,body[data-current-page="about"] #home>.trust,body[data-current-page="about"] #offerings,body[data-current-page="about"] footer{display:none}
body[data-current-page="contact"] #home>.hero,body[data-current-page="contact"] #home>.trust,body[data-current-page="contact"] #offerings,body[data-current-page="contact"] #about{display:none}
body[data-current-page="contact"] #contact-page{display:block}
"""
    html_code = re.sub(r"<body(?=[\s>])", f'<body data-site-id="{site_id}" data-current-page="{page_slug}" ', html_code, count=1)
    html_code = html_code.replace("</style>", page_css + "</style>", 1)
    breadcrumb_html = (
        f'<nav class="page-breadcrumb" aria-label="Breadcrumb"><a href="/apps/{site_id}">Home</a>'
        + (f' / <span aria-current="page">{html_lib.escape(breadcrumb_labels[page_slug])}</span>' if page_slug != "home" else "")
        + '</nav>'
    )
    html_code = html_code.replace('<main id="home">', breadcrumb_html + '<main id="home">', 1)
    base = f"/apps/{site_id}"
    nav_links = (
        f'<a href="{base}">Home</a>'
        f'<a href="{base}/services">Services</a>'
        f'<a href="{base}/about">About</a>'
        f'<a href="{base}/contact">Contact</a>'
    )
    html_code = re.sub(
        r'<div class="navlinks">.*?</div>',
        '<div class="navlinks">' + nav_links + '</div>',
        html_code,
        count=1,
        flags=re.DOTALL,
    )
    html_code = html_code.replace('href="#home"', f'href="{base}"', 1)
    html_code = html_code.replace('href="#offerings"', f'href="{base}/services"')
    html_code = html_code.replace('href="#about"', f'href="{base}/about"')
    contact_panel = (
        '<section class="section" id="contact-page"><div class="section-head"><div>'
        '<div class="eyebrow">GET IN TOUCH</div><h2>Let’s start a conversation</h2>'
        '<p class="section-sub">Tell us what you need and our team will get back to you.</p>'
        '</div></div><button class="primary" id="contactPageBtn" type="button">Send an enquiry</button></section>'
    )
    html_code = html_code.replace('<footer id="contact">', contact_panel + '<footer id="contact">', 1)
    html_code = html_code.replace("$('contactBtn').onclick=()=>openModal(null);", "$('contactBtn').onclick=()=>openModal(null);if($('contactPageBtn'))$('contactPageBtn').onclick=()=>openModal(null);")
    return html_code


async def get_generated_site_html(site_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise HTTPException(status_code=404, detail="Generated Web App not found.")
    try:
        path = await asyncio.to_thread(ensure_site_file_available, site_id)
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except Exception as exc:
        print(f"[!] Could not restore Mini-App {site_id} from Supabase: {exc}")
        raise HTTPException(status_code=404, detail="Generated Web App not found in local storage or Supabase.")


def get_public_site_base_url() -> str:
    """Return the configured public HTTPS origin, never a client-supplied Host value."""
    configured_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    parsed = urlparse(configured_url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return ""
    return f"https://{parsed.netloc}"


def build_site_sitemap(site_id: str, base_url: str, page_slugs=None) -> str:
    """Build a sitemap for all supported public pages of a generated website."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise HTTPException(status_code=404, detail="Generated Web App not found.")
    origin = base_url.rstrip("/")
    slugs = set(page_slugs) if page_slugs else set(SITE_PAGE_SLUGS)
    urls = [f"{origin}/apps/{site_id}" if page == "home" else f"{origin}/apps/{site_id}/{page}" for page in sorted(slugs)]
    entries = "".join(f"<url><loc>{html_lib.escape(url, quote=True)}</loc></url>" for url in urls)
    return '<?xml version="1.0" encoding="UTF-8"?>' + '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + entries + "</urlset>"


def build_site_robots(site_id: str, base_url: str) -> str:
    """Return crawler instructions and the generated site's sitemap location."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise HTTPException(status_code=404, detail="Generated Web App not found.")
    sitemap_url = f"{base_url.rstrip('/')}/apps/{site_id}/sitemap.xml"
    return f"User-agent: *\nAllow: /apps/{site_id}\nSitemap: {sitemap_url}\n"


@api_app.get("/apps/{site_id}/sitemap.xml")
async def serve_generated_site_sitemap(site_id: str, request: Request):
    html_code = await get_generated_site_html(site_id)
    public_base_url = get_public_site_base_url()
    if not public_base_url:
        raise HTTPException(status_code=503, detail="Public website URL is not configured.")
    return Response(build_site_sitemap(site_id, public_base_url, {p["slug"] for p in (extract_site_route_manifest(html_code) or [])} or None), media_type="application/xml")


@api_app.get("/apps/{site_id}/robots.txt")
async def serve_generated_site_robots(site_id: str, request: Request):
    await get_generated_site_html(site_id)
    public_base_url = get_public_site_base_url()
    if not public_base_url:
        raise HTTPException(status_code=503, detail="Public website URL is not configured.")
    return Response(build_site_robots(site_id, public_base_url), media_type="text/plain")


def generated_site_response(html_code: str) -> HTMLResponse:
    """Return public generated-site HTML with conservative browser security headers."""
    response = HTMLResponse(html_code)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


@api_app.get("/apps/{site_id}", response_class=HTMLResponse)
async def serve_generated_app(site_id: str, request: Request = None):
    html_code = await get_generated_site_html(site_id)
    public_base_url = get_public_site_base_url()
    canonical_url = f"{public_base_url}/apps/{site_id}" if public_base_url else ""
    return generated_site_response(render_site_page(html_code, site_id, "home", canonical_url))


@api_app.get("/apps/{site_id}/{page_slug}", response_class=HTMLResponse)
async def serve_generated_app_page(site_id: str, page_slug: str, request: Request = None):
    html_code = await get_generated_site_html(site_id)
    allowed_pages = generated_site_page_slugs(html_code)
    if page_slug not in allowed_pages:
        raise HTTPException(status_code=404, detail="Website page not found.")
    public_base_url = get_public_site_base_url()
    canonical_url = (f"{public_base_url}/apps/{site_id}" if page_slug == "home" else f"{public_base_url}/apps/{site_id}/{page_slug}") if public_base_url else ""
    return generated_site_response(render_site_page(html_code, site_id, page_slug, canonical_url))

def get_active_edit_preview(token: str):
    draft = EDIT_PREVIEW_DRAFTS.get(token)
    if not draft or draft.get("expires_at", 0) < time.time():
        EDIT_PREVIEW_DRAFTS.pop(token, None)
        raise HTTPException(status_code=404, detail="This preview has expired. Please create a new preview from /edit.")
    return draft


@api_app.get("/preview/{token}", response_class=HTMLResponse)
async def serve_edit_preview(token: str):
    get_active_edit_preview(token)
    page = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Website preview</title><style>
*{box-sizing:border-box}body{margin:0;background:#eef1ef;color:#17201d;font-family:Inter,system-ui,sans-serif}.bar{position:sticky;top:0;z-index:2;background:#fff;border-bottom:1px solid #dce3de;padding:12px 16px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.brand{font-weight:800}.controls{display:flex;gap:8px;flex-wrap:wrap}button{border:1px solid #d4ddd6;background:#fff;border-radius:9px;padding:9px 13px;font-weight:700;cursor:pointer}button[aria-pressed=true]{background:#17201d;color:#fff;border-color:#17201d}.stage{padding:22px 12px;display:flex;justify-content:center;min-height:calc(100vh - 58px)}iframe{display:block;width:100%;height:calc(100vh - 104px);min-height:600px;border:1px solid #d6ddd7;border-radius:14px;background:#fff;box-shadow:0 12px 40px #17201d18;transition:width .2s;max-width:100%}@media(max-width:600px){.stage{padding:10px 0}iframe{height:calc(100vh - 120px);border-radius:0}}</style></head><body><header class="bar"><div class="brand">Website preview</div><div class="controls" aria-label="Preview size"><button type="button" data-width="100%" aria-pressed="true">Desktop</button><button type="button" data-width="768px" aria-pressed="false">Tablet</button><button type="button" data-width="390px" aria-pressed="false">Mobile</button></div></header><main class="stage"><iframe title="Responsive website preview" sandbox="allow-scripts allow-forms" referrerpolicy="no-referrer" src="/preview-content/""" + token + """"></iframe></main><script>const frame=document.querySelector('iframe');document.querySelectorAll('[data-width]').forEach(button=>button.addEventListener('click',()=>{frame.style.width=button.dataset.width;document.querySelectorAll('[data-width]').forEach(item=>item.setAttribute('aria-pressed',String(item===button)));}));</script></body></html>"""
    return HTMLResponse(page)


@api_app.get("/preview-content/{token}", response_class=HTMLResponse)
async def serve_edit_preview_content(token: str):
    draft = get_active_edit_preview(token)
    return HTMLResponse(draft["html"])


@api_app.get("/api/mining-status")
async def get_mining_status():
    # This endpoint is public; never expose private account names or bot replies.
    return {"status": "online"}


def is_valid_contact(value: str) -> bool:
    """Accept a conventional email address or an international phone number."""
    if not isinstance(value, str):
        return False
    value = value.strip()
    email_pattern = r"[A-Za-z0-9.!#$%&'*+/=?^_\`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    if re.fullmatch(email_pattern, value):
        return True
    phone_pattern = r"\+?(?:[0-9]|\([0-9]{1,4}\))[0-9\s().-]{4,17}"
    if not re.fullmatch(phone_pattern, value):
        return False
    digit_count = len(re.sub(r"\D", "", value))
    return 7 <= digit_count <= 15


@api_app.post("/api/site-request")
async def submit_site_request(payload: dict, request: Request):
    """Receive validated website requests submitted from an external browser."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid website request.")
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 16384:
                raise HTTPException(status_code=413, detail="Request is too large.")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid request size.")

    customer = payload.get("customer", {})
    if not isinstance(customer, dict):
        raise HTTPException(status_code=400, detail="Customer details must be an object.")
    items = payload.get("items", [])
    if not isinstance(items, list) or len(items) > 30:
        raise HTTPException(status_code=400, detail="Items must be a list containing no more than 30 entries.")

    def clean_text(value, field, maximum, default=""):
        if value is None:
            return default
        if not isinstance(value, (str, int, float)):
            raise HTTPException(status_code=400, detail=f"Invalid {field}.")
        result = str(value).strip()
        if len(result) > maximum:
            raise HTTPException(status_code=400, detail=f"{field.title()} is too long.")
        return result

    customer_name = clean_text(customer.get("name"), "customer name", 100)
    customer_contact = clean_text(customer.get("contact"), "customer contact", 120)
    if customer_contact and not is_valid_contact(customer_contact):
        raise HTTPException(status_code=400, detail="Please provide a valid email address or phone number.")
    customer_when = clean_text(customer.get("when"), "preferred date/details", 120)
    customer_message = clean_text(customer.get("message"), "message", 500)
    title = clean_text(payload.get("title", payload.get("store", "Website")), "website title", 100, "Website")
    request_type = clean_text(payload.get("type", "contact_request"), "request type", 60, "contact_request")
    selected_item = clean_text(payload.get("item"), "selected item", 150)
    if not customer_name and not customer_contact and not items:
        raise HTTPException(status_code=400, detail="Please include your name or contact details.")

    normalized_items = []
    for item in items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Each item must be an object.")
        name = clean_text(item.get("name", "Item"), "item name", 100, "Item")
        price = clean_text(item.get("price", "Price on request"), "item price", 50, "Price on request")
        quantity = item.get("quantity", 1)
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
            raise HTTPException(status_code=400, detail="Item quantity must be a whole number from 1 to 99.")
        normalized_items.append((name or "Item", quantity, price or "Price on request"))

    if not TELEGRAM_OWNER_IDS or tg_app_global is None:
        raise HTTPException(status_code=503, detail="Website request delivery is not configured.")
    now = time.time()
    client_ip = request.client.host if request.client else "unknown"
    idempotency_key = request.headers.get("idempotency-key", "").strip()
    request_key = f"{client_ip}:{idempotency_key}" if idempotency_key else None
    # Expire old entries without clearing active limits for every other client.
    for ip, stamps in list(SITE_REQUEST_RATE_LIMIT.items()):
        active = [stamp for stamp in stamps if now - stamp < 600]
        if active:
            SITE_REQUEST_RATE_LIMIT[ip] = active
        else:
            SITE_REQUEST_RATE_LIMIT.pop(ip, None)
    if client_ip not in SITE_REQUEST_RATE_LIMIT and len(SITE_REQUEST_RATE_LIMIT) >= 5000:
        raise HTTPException(status_code=503, detail="Request service is temporarily busy.")
    recent = SITE_REQUEST_RATE_LIMIT.get(client_ip, [])
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Too many requests. Please try again later.")
    SITE_REQUEST_RATE_LIMIT[client_ip] = recent + [now]

    if idempotency_key:
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", idempotency_key):
            raise HTTPException(status_code=400, detail="Invalid request reference.")
        for key, entry in list(SITE_REQUEST_IDEMPOTENCY.items()):
            if entry["expires_at"] <= now:
                SITE_REQUEST_IDEMPOTENCY.pop(key, None)
        existing = SITE_REQUEST_IDEMPOTENCY.get(request_key)
        if existing:
            if existing["status"] == "sent":
                return {"ok": True, "duplicate": True}
            raise HTTPException(status_code=409, detail="This request is already being processed.")
        if len(SITE_REQUEST_IDEMPOTENCY) >= 10000:
            raise HTTPException(status_code=503, detail="Request service is temporarily busy.")
        SITE_REQUEST_IDEMPOTENCY[request_key] = {"status": "sending", "expires_at": now + 600}

    lines = [
        "📩 NEW WEBSITE REQUEST",
        f"Website: {title}",
        f"Request: {request_type.replace('_', ' ').title()}",
        "Source: External browser",
        f"Name: {customer_name or 'Not provided'}",
        f"Contact: {customer_contact or 'Not provided'}",
        f"Preferred date/details: {customer_when or 'Not provided'}",
        f"Message: {customer_message}",
    ]
    if selected_item:
        lines.append(f"Selected: {selected_item}")
    if normalized_items:
        lines.append("Items:")
        for name, quantity, price in normalized_items:
            lines.append(f"• {quantity} × {name} — {price}")

    sent = False
    for owner_id in TELEGRAM_OWNER_IDS:
        try:
            await tg_app_global.bot.send_message(chat_id=int(owner_id), text="\n".join(lines))
            sent = True
        except Exception as exc:
            print(f"[!] Could not forward external website request to owner {owner_id}: {exc}")
    if not sent:
        if request_key:
            SITE_REQUEST_IDEMPOTENCY.pop(request_key, None)
        raise HTTPException(status_code=502, detail="We couldn't deliver your request right now.")
    if request_key:
        SITE_REQUEST_IDEMPOTENCY[request_key]["status"] = "sent"
    return {"ok": True}





ALLOWED_MINIAPP_TYPES = frozenset({
    "store", "booking", "crypto", "portfolio", "agency", "restaurant",
    "real_estate", "education", "events", "saas", "fitness", "blog", "custom",
})


def write_site_file_atomic(site_id: str, html_code: str) -> str:
    """Atomically replace a local Mini-App file after validating its identifier."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(site_id)):
        raise ValueError("Invalid Mini-App site ID.")
    file_path = os.path.join(GENERATED_SITES_DIR, f"{site_id}.html")
    temp_path = f"{file_path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(html_code)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, file_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return file_path

def render_storefront(data: dict) -> str:
    return render_interactive_webapp(data)


def render_interactive_webapp(data: dict) -> str:
    """Render a polished, responsive Mini-App with working Telegram actions."""
    import html as html_lib

    if not isinstance(data, dict):
        data = {}
    requested_type = data.get("type", "store")
    app_type = requested_type if isinstance(requested_type, str) and requested_type in ALLOWED_MINIAPP_TYPES else "custom"
    allowed_design_styles = {"minimalist", "luxury", "modern", "corporate", "creative", "futuristic", "elegant"}
    design_style = data.get("design_style", "modern")
    if not isinstance(design_style, str) or design_style not in allowed_design_styles:
        design_style = "modern"
    animations_enabled = data.get("animations", True) is not False

    def safe_text(value, default="", maximum=500):
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            value = default
        return str(value).replace("\x00", "")[:maximum]

    title = safe_text(data.get("title"), "My Website", 100).strip() or "My Website"
    desc = safe_text(data.get("desc"), "A better experience starts here.", 50000)
    service_types = {"booking", "agency", "fitness"}
    raw_items = data.get("services", data.get("items", [])) if app_type in service_types else data.get("items", [])
    if isinstance(raw_items, str):
        raw_items = [x.strip() for x in raw_items.split(",") if x.strip()]
    if not isinstance(raw_items, list):
        raw_items = []
    theme = data.get("theme", "emerald")
    if not isinstance(theme, str) or (theme not in THEME_PALETTES and theme != "custom"):
        theme = "emerald"
    palette = THEME_PALETTES.get(theme, THEME_PALETTES["emerald"])
    accent = str(data.get("theme_hex") or palette["hex"])
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        accent = palette["hex"]
    extra_colours = data.get("theme_colours", [])
    if not isinstance(extra_colours, list):
        extra_colours = []
    extra_colours = [
        colour for colour in extra_colours
        if isinstance(colour, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", colour)
    ][:2]
    accent_secondary = extra_colours[0] if extra_colours else accent
    accent_tertiary = extra_colours[1] if len(extra_colours) > 1 else accent

    labels = {
        "store": ("CURATED COLLECTION", "Find something you'll love.", "Shop the collection", "Explore pieces selected with care."),
        "booking": ("BOOK WITH CONFIDENCE", "Make time for what matters.", "Our services", "Choose a service and send a booking request."),
        "crypto": ("DIGITAL ASSET HUB", "Your crypto journey, made clearer.", "Explore digital assets", "Explore assets and useful market resources."),
        "portfolio": ("SELECTED WORK & EXPERTISE", "Ideas brought to life.", "What I do", "Discover the work, skills and experience behind the brand."),
        "agency": ("CREATIVE BUSINESS STUDIO", "Good ideas deserve great execution.", "Our services", "Explore our services and tell us what you need."),
        "restaurant": ("FRESH FROM OUR KITCHEN", "Good food. Great moments.", "Our menu", "Explore the menu and send us your order enquiry."),
        "real_estate": ("PROPERTY COLLECTION", "Find a place to call yours.", "Featured properties", "Explore available properties and request a viewing."),
        "education": ("LEARN SOMETHING NEW", "Build skills for what comes next.", "Courses & programmes", "Explore learning options and request enrolment details."),
        "events": ("EXPERIENCES WORTH SHARING", "Be part of something memorable.", "Upcoming experiences", "Explore events and request your place."),
        "saas": ("TOOLS FOR BETTER WORK", "Work smarter. Move forward.", "Platform features", "Explore the platform and request early access."),
        "fitness": ("YOUR WELLNESS JOURNEY", "Small steps. Stronger you.", "Plans & services", "Choose a plan or service and request a consultation."),
        "blog": ("STORIES, IDEAS & INSIGHTS", "A fresh perspective starts here.", "Latest topics", "Explore the topics and stories we care about."),
        "custom": ("MADE AROUND YOUR IDEA", "A digital experience built for you.", "Explore", str(data.get("custom_type", "Your idea"))[:120]),
    }
    eyebrow, headline, section_title, section_subtitle = labels.get(app_type, labels["custom"])
    eyebrow = safe_text(data.get("eyebrow") or eyebrow, eyebrow, 100)
    headline = safe_text(data.get("headline") or headline, headline, 180)
    section_title = safe_text(data.get("section_title") or section_title, section_title, 100)
    section_subtitle = safe_text(data.get("section_subtitle") or section_subtitle, section_subtitle, 240)
    primary_cta = safe_text(data.get("primary_cta") or "Explore now", "Explore now", 40)
    secondary_cta = safe_text(data.get("secondary_cta") or "Discover more", "Discover more", 40)
    about_title = safe_text(data.get("about_title") or title, title, 100)
    about_text = safe_text(data.get("about_text") or desc, desc, 1200)
    contact_details = data.get("contact_details") if isinstance(data.get("contact_details"), dict) else {}
    contact_rows = []
    for label, key in (("Email", "email"), ("Phone", "phone"), ("WhatsApp", "whatsapp"), ("Address", "address"), ("Website", "website")):
        value = safe_text(contact_details.get(key), "", 240).strip()
        if not value:
            continue
        escaped_value = html_lib.escape(value)
        href = ""
        if key == "email" and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            href = "mailto:" + value
        elif key == "phone" and re.fullmatch(r"[+0-9(). \-]{7,30}", value):
            href = "tel:" + re.sub(r"[^+0-9]", "", value)
        elif key == "whatsapp" and re.fullmatch(r"[+0-9(). \-]{7,30}", value):
            digits = re.sub(r"\D", "", value)
            if len(digits) >= 8:
                href = "https://wa.me/" + digits
        elif key == "website":
            try:
                parsed = urlparse(value)
                if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
                    href = value
            except ValueError:
                pass
        display = f'<a href="{html_lib.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer">{escaped_value}</a>' if href else escaped_value
        contact_rows.append(f"<p><strong>{html_lib.escape(label)}:</strong> {display}</p>")
    social_links = contact_details.get("social_links") if isinstance(contact_details.get("social_links"), list) else []
    for link in social_links[:12]:
        value = safe_text(link, "", 240).strip()
        if value:
            try:
                parsed = urlparse(value)
                if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
                    contact_rows.append(f'<p><a href="{html_lib.escape(value, quote=True)}" target="_blank" rel="noopener noreferrer">{html_lib.escape(value)}</a></p>')
            except ValueError:
                continue
    contact_html = "".join(contact_rows)
    forms_requested = data.get("forms_requested") is True
    safe_primary_cta = html_lib.escape(primary_cta)
    safe_secondary_cta = html_lib.escape(secondary_cta)
    safe_about_title = html_lib.escape(about_title)
    safe_about_text = html_lib.escape(about_text)
    safe_title = html_lib.escape(title)
    logo_image = safe_text(data.get("logo_image"), "", 11200000)
    background_image = safe_text(data.get("background_image"), "", 700000)
    def safe_image_data_uri(value):
        return value if re.fullmatch(r"data:image/(?:webp|jpeg|png);base64,[A-Za-z0-9+/=]+", value or "") else ""
    logo_image = safe_image_data_uri(logo_image)
    background_image = safe_image_data_uri(background_image)
    logo_html = f'<img class="brand-logo" src="{logo_image}" alt="{safe_title} logo">' if logo_image else '<span class="brand-mark" aria-hidden="true"></span>'
    favicon_image = safe_text(data.get("favicon_image"), "", 250000)
    favicon_image = safe_image_data_uri(favicon_image)
    favicon_html = f'<link rel="icon" type="image/png" href="{favicon_image}">' if favicon_image.startswith("data:image/png;") else ""
    site_background_style = f"--site-background-image:url('{background_image}')" if background_image else "--site-background-image:none"
    safe_desc = html_lib.escape(desc)
    safe_eyebrow = html_lib.escape(eyebrow)
    safe_headline = html_lib.escape(headline)
    safe_section = html_lib.escape(section_title)
    safe_subtitle = html_lib.escape(section_subtitle)
    items = []
    for item in raw_items[:60]:
        if isinstance(item, dict):
            name = safe_text(item.get("name", item.get("symbol", "Item")), "Item", 100)
            price = safe_text(item.get("price", "Explore"), "Explore", 50)
            symbol = safe_text(item.get("symbol", ""), "", 20)
            asset_id = safe_text(item.get("id", ""), "", 100)
            category = safe_text(item.get("category", ""), "", 60).strip() or "Other"
        else:
            raw = safe_text(item, "Item", 50000)
            if " - " in raw:
                name, price = [part.strip() for part in raw.split(" - ", 1)]
            elif ":" in raw:
                name, price = [part.strip() for part in raw.split(":", 1)]
            else:
                name, price = raw, ("View details" if app_type != "store" else "Price on request")
            symbol, asset_id, category = "", "", "Other"
        if name.strip():
            items.append({"name": safe_text(name, "Item", 50000), "price": safe_text(price, "Explore", 50), "symbol": symbol, "id": asset_id, "category": category})
    if not items:
        # Never present invented products, services, properties or events as real listings.
        # An empty listing is preferable to fabricated business content.
        items = []
    # Never substitute generic stock photos; only owner-supplied verified HTTPS images are accepted.
    custom_images = data.get("images")
    image_urls = []
    if isinstance(custom_images, list):
        for image_url in custom_images[:3]:
            if not isinstance(image_url, str) or len(image_url) > 1000:
                continue
            try:
                candidate = image_url.strip()
                parsed_image = urlparse(candidate)
                if (parsed_image.scheme == "https" and parsed_image.hostname
                        and not parsed_image.username and not parsed_image.password
                        and not any(ord(char) < 32 for char in candidate)):
                    parsed_image.port
                    image_urls.append(candidate)
            except (TypeError, ValueError):
                continue
    config = json.dumps({"type": app_type, "title": title, "items": items, "images": image_urls, "forms_requested": forms_requested}, ensure_ascii=False).replace("<", "\\u003c").replace("</", "<\\/")
    seo_description = html_lib.escape(desc[:300])
    seo_schema = json.dumps({"@context": "https://schema.org", "@type": "WebSite", "name": title, "description": desc[:300]}, ensure_ascii=False).replace("<", "\\u003c")
    cta = {"store":"Add to bag","booking":"Book now","restaurant":"Order enquiry","real_estate":"Request viewing","education":"Enquire now","events":"Reserve interest","fitness":"Choose plan","crypto":"View asset","portfolio":"Learn more","blog":"Read more","saas":"Explore feature","agency":"Request service"}.get(app_type,"Learn more")
    raw_pages = data.get("pages") if isinstance(data.get("pages"), list) else []
    raw_features = data.get("features") if isinstance(data.get("features"), list) else []
    def escaped(value, maximum=180):
        return html_lib.escape(safe_text(value, "", maximum).strip())
    page_cards = []
    for page in raw_pages[:12]:
        if isinstance(page, dict):
            page_name = escaped(page.get("name"), 70)
            page_purpose = escaped(page.get("purpose"), 200)
            if page_name:
                page_cards.append(f'<article class="experience-card"><span class="experience-index">PAGE</span><h3>{page_name}</h3><p>{page_purpose or "A dedicated part of the website."}</p></article>')
    feature_cards = []
    for feature in raw_features[:12]:
        if isinstance(feature, dict):
            feature_name = escaped(feature.get("name"), 100)
            feature_details = escaped(feature.get("details"), 200)
            feature_kind = escaped(feature.get("kind") or "feature", 30).upper()
            if feature_name:
                feature_cards.append(f'<article class="experience-card"><span class="experience-index">{feature_kind}</span><h3>{feature_name}</h3><p>{feature_details or "Included in the proposed website experience."}</p></article>')
    category_content = {
        "store": ("THE COLLECTION", "Browse, compare and discover", "A product-first layout for exploring the collection.", ["Product discovery", "Collection details", "Order journey"]),
        "booking": ("THE BOOKING EXPERIENCE", "From choosing a service to making a request", "A service-led path that helps visitors understand the options before contacting you.", ["Explore services", "Review what is included", "Request a booking"]),
        "crypto": ("DIGITAL ASSET OVERVIEW", "Explore the assets and resources", "An informational layout for learning about the listed digital assets. It does not execute trades.", ["Asset directory", "Asset information", "Independent research"]),
        "portfolio": ("SELECTED WORK", "A closer look at the work", "A portfolio-led presentation for projects, capabilities and professional background.", ["Selected projects", "Skills and expertise", "Experience"]),
        "agency": ("HOW THE WORK COMES TOGETHER", "Services shaped around the brief", "A business-focused presentation for services, approach and project enquiries.", ["What is offered", "How projects are approached", "Next steps"]),
        "restaurant": ("MENU & EXPERIENCE", "Discover what is on offer", "A menu-led layout for exploring dishes or services supplied by the owner.", ["Menu discovery", "Item details", "Order enquiry"]),
        "real_estate": ("PROPERTY DISCOVERY", "Explore the available properties", "A property-focused experience with room for listing details and viewing requests.", ["Property listings", "Listing details", "Viewing enquiry"]),
        "education": ("LEARNING PATHWAYS", "Find a programme that fits", "A learning-focused structure for courses, programmes and enrolment information.", ["Programmes", "Learning details", "Enrolment enquiry"]),
        "events": ("EVENT GUIDE", "Explore the experience", "An event-focused structure for programme information and attendance enquiries.", ["Event overview", "Programme details", "Attendance information"]),
        "saas": ("PLATFORM OVERVIEW", "Understand the product", "A product-led layout for explaining capabilities, workflows and access requirements.", ["Product capabilities", "How it works", "Access information"]),
        "fitness": ("PROGRAMMES & SERVICES", "Choose your next step", "A wellness and fitness structure for programmes, services and consultation details.", ["Programmes", "Service details", "Consultation"]),
        "blog": ("THE EDITORIAL", "Stories and ideas worth exploring", "An editorial structure for topics, articles and featured reading.", ["Featured stories", "Topics", "Latest articles"]),
        "custom": ("SITE OVERVIEW", "Explore the experience", "A structure shaped around the pages and features in the approved website blueprint.", ["Purpose-built pages", "Requested features", "Visitor journey"]),
    }
    exp_kicker, exp_heading, exp_intro, exp_labels = category_content.get(app_type, category_content["custom"])
    cards = feature_cards or page_cards
    if cards:
        experience_cards_html = "".join(cards[:6])
    else:
        experience_cards_html = "".join(f'<article class="experience-card"><span class="experience-index">0{index + 1}</span><h3>{html_lib.escape(label)}</h3><p>{html_lib.escape(exp_intro)}</p></article>' for index, label in enumerate(exp_labels))
    page_map_html = '<div class="experience-page-map">' + "".join(page_cards[:8]) + '</div>' if page_cards and app_type == "custom" else ""
    experience_html = f'<section class="experience experience-{app_type}" id="experience"><div class="experience-heading"><div><div class="eyebrow">{html_lib.escape(exp_kicker)}</div><h2>{html_lib.escape(exp_heading)}</h2><p class="section-sub">{html_lib.escape(exp_intro)}</p></div><span class="experience-type">{html_lib.escape(app_type.replace("_", " ").upper())}</span></div><div class="experience-grid">{experience_cards_html}</div>{page_map_html}</section>'
    if image_urls:
        hero_visual_html = f'<div class="hero-art"><img class="hero-photo" src="{html_lib.escape(image_urls[0], quote=True)}" alt="{safe_title} featured image" fetchpriority="high" referrerpolicy="no-referrer"><div class="hero-art-label">{safe_title}</div></div>'
    elif background_image:
        hero_visual_html = f'<div class="hero-art"><div class="hero-art-label">{safe_title}</div></div>'
    else:
        hero_visual_html = ""
    hero_class = "hero has-hero-image" if hero_visual_html else "hero no-hero-image"

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="{accent}"><meta name="description" content="{seo_description}"><meta property="og:type" content="website"><meta property="og:title" content="{safe_title}"><meta property="og:description" content="{seo_description}"><meta name="twitter:card" content="summary_large_image"><meta name="twitter:title" content="{safe_title}"><meta name="twitter:description" content="{seo_description}"><title>{safe_title}</title>{favicon_html}<script type="application/ld+json">{seo_schema}</script>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{{--accent:{accent};--accent-secondary:{accent_secondary};--accent-tertiary:{accent_tertiary};--ink:#17201d;--muted:#69736e;--paper:#f6f7f4;--surface:#fff;--line:#e6eae6}}
*{{box-sizing:border-box}}html{{scroll-behavior:smooth}}body{{margin:0;background-color:var(--paper);background-image:linear-gradient(180deg,color-mix(in srgb,var(--paper) 84%,transparent),color-mix(in srgb,var(--paper) 94%,transparent)),var(--site-background-image);background-size:cover;background-position:center;background-attachment:fixed;color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif}}
button,a{{font:inherit}}a{{color:inherit;text-decoration:none}}button{{cursor:pointer}}
.announcement{{background:#17201d;color:#fff;text-align:center;padding:10px 16px;font-size:11px;letter-spacing:1.6px;text-transform:uppercase}}
header{{background:#ffffffed;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:4;backdrop-filter:blur(14px)}}
.nav{{max-width:1160px;margin:auto;padding:17px 24px;display:flex;align-items:center;justify-content:space-between;gap:20px;position:relative}}.mobile-menu-toggle{{display:none;border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:10px;padding:9px 12px;font:inherit;font-weight:750;cursor:pointer}}
.brand{{font-size:20px;font-weight:850;letter-spacing:-.7px;display:inline-flex;align-items:center;gap:10px}}.brand-mark{{display:inline-block;width:9px;height:9px;border-radius:50%;background:linear-gradient(135deg,var(--accent),var(--accent-secondary),var(--accent-tertiary));margin-right:0}}.brand-logo{{width:auto;height:42px;max-width:150px;object-fit:contain;display:block}}
.navlinks{{display:flex;gap:25px;font-size:12px;font-weight:700;color:#59635e}}.navlinks a:hover{{color:var(--accent)}}
.nav-cta,.primary{{border:0;background:linear-gradient(110deg,var(--accent),var(--accent-secondary),var(--accent-tertiary));color:#fff;padding:12px 18px;border-radius:999px;font-weight:800;font-size:12px;box-shadow:0 8px 22px color-mix(in srgb,var(--accent) 22%,transparent)}}
.hero{{max-width:1160px;margin:auto;padding:76px 24px 58px;display:grid;grid-template-columns:1.05fr .95fr;gap:42px;align-items:center}}.hero.no-hero-image{{grid-template-columns:1fr;max-width:920px}}
.eyebrow{{color:var(--accent);font-size:11px;letter-spacing:2px;font-weight:900;text-transform:uppercase}}
h1{{font-size:clamp(42px,6.4vw,76px);line-height:1.02;letter-spacing:-3px;margin:17px 0 20px;max-width:700px}}
.hero-copy{{color:var(--muted);font-size:16px;line-height:1.85;max-width:510px}}
.hero-actions{{display:flex;gap:12px;flex-wrap:wrap;margin-top:28px}}.secondary{{display:inline-flex;align-items:center;justify-content:center;border:1px solid #dce2dc;padding:12px 18px;border-radius:999px;font-size:12px;font-weight:800;background:white}}
.hero-art{{min-height:360px;border-radius:28px;position:relative;overflow:hidden;background:radial-gradient(circle at 72% 25%,color-mix(in srgb,var(--accent-secondary) 45%,transparent) 0,transparent 34%),linear-gradient(125deg,color-mix(in srgb,var(--accent) 34%,#fff),color-mix(in srgb,var(--accent-secondary) 30%,#fff) 52%,color-mix(in srgb,var(--accent-tertiary) 28%,#fff));box-shadow:0 24px 60px #17201d12}}
.hero-photo{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;opacity:.88;z-index:0}}
.hero-art:has(.hero-photo:not([src])){{background:linear-gradient(140deg,color-mix(in srgb,var(--accent) 24%,#fff),#dfe7e0 54%,#cbd6cd)}}
.hero-art-label{{text-shadow:0 1px 16px #ffffffaa;background:#ffffffa8;padding:12px 16px;border-radius:14px;backdrop-filter:blur(8px)}}
.card-art{{position:relative;overflow:hidden}}
.card-photo{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block}}
.card-art.has-photo{{background:#e9eee9}}
.card-art.has-photo:before{{content:"";position:absolute;inset:0;background:linear-gradient(180deg,transparent 45%,#101a1680);z-index:1}}

.hero-art:before,.hero-art:after{{content:"";position:absolute;border:1px solid #ffffffb0;border-radius:50%;width:300px;height:300px;right:-35px;top:35px}}
.hero-art:after{{width:210px;height:210px;right:55px;top:80px}}
.hero-art-label{{position:absolute;left:30px;bottom:28px;z-index:1;font-size:clamp(23px,3vw,38px);font-weight:900;letter-spacing:-1.5px;max-width:75%;color:#26342d}}
.trust{{max-width:1160px;margin:0 auto;padding:0 24px 38px;display:grid;grid-template-columns:repeat(3,1fr);gap:12px}}
.trust div{{background:#fff;border:1px solid var(--line);border-radius:15px;padding:17px;font-size:12px;font-weight:800}}.trust span{{display:block;color:var(--muted);font-weight:500;margin-top:5px;line-height:1.5}}
.section{{max-width:1160px;margin:auto;padding:36px 24px 82px}}.section-head{{display:flex;align-items:end;justify-content:space-between;gap:18px;margin-bottom:26px}}
h2{{font-size:clamp(28px,4vw,40px);letter-spacing:-1.5px;margin:0}}.section-sub{{color:var(--muted);font-size:13px;margin-top:8px;line-height:1.6}}
.listing-tools{{display:flex;align-items:center;justify-content:space-between;gap:14px;margin:22px 0 18px}}.listing-controls{{display:flex;align-items:center;gap:10px;flex:1;flex-wrap:wrap}}.listing-search,.listing-sort{{border:1px solid var(--line);border-radius:12px;padding:13px 15px;background:white;color:var(--ink);font:inherit;outline:none;transition:border-color .2s,box-shadow .2s}}.listing-search{{width:min(420px,100%);flex:1}}.listing-sort{{min-width:145px;cursor:pointer}}.listing-search:focus,.listing-sort:focus{{border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 16%,transparent)}}.listing-count{{font-size:12px;color:var(--muted);white-space:nowrap}}.empty-results{{display:none;padding:35px 20px;text-align:center;border:1px dashed var(--line);border-radius:16px;color:var(--muted);grid-column:1/-1}}.empty-results.show{{display:block}}
.experience{{max-width:1160px;margin:0 auto;padding:54px 24px 76px}}.experience-heading{{display:flex;align-items:end;justify-content:space-between;gap:20px;margin-bottom:25px}}.experience-type{{font-size:10px;letter-spacing:1.5px;font-weight:850;color:var(--accent);border:1px solid color-mix(in srgb,var(--accent) 28%,white);padding:9px 12px;border-radius:999px}}.experience-grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}.experience-card{{min-height:170px;padding:23px;border:1px solid var(--line);border-radius:18px;background:var(--surface);display:flex;flex-direction:column;gap:12px}}.experience-card h3{{font-size:19px;letter-spacing:-.5px;margin:0}}.experience-card p{{font-size:13px;line-height:1.7;color:var(--muted);margin:0}}.experience-index{{font-size:10px;letter-spacing:1.5px;font-weight:900;color:var(--accent)}}.experience-page-map{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-top:14px}}.experience-page-map .experience-card{{min-height:130px}}.experience-store .experience-card{{border-radius:6px 22px 6px 22px}}.experience-portfolio .experience-card{{border-radius:4px;min-height:210px;justify-content:end}}.experience-restaurant .experience-card{{border-radius:4px 4px 22px 4px}}.experience-real_estate .experience-card{{box-shadow:0 12px 35px #17201d0a}}.experience-education .experience-card{{border-top:4px solid var(--accent-secondary)}}.experience-events .experience-card{{border-left:4px solid var(--accent)}}.experience-saas .experience-card{{background:linear-gradient(145deg,var(--surface),color-mix(in srgb,var(--accent) 5%,white))}}.experience-blog .experience-card:nth-child(2n){{transform:translateY(12px)}}.experience-custom .experience-card{{border-style:dashed}}.grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px}}
.card{{background:var(--surface);border:1px solid var(--line);border-radius:20px;overflow:hidden;box-shadow:0 8px 26px #17201d08;display:flex;flex-direction:column;transition:transform .2s,box-shadow .2s}}
.card:hover{{transform:translateY(-4px);box-shadow:0 18px 40px #17201d12}}
.card-art{{height:155px;background:linear-gradient(135deg,color-mix(in srgb,var(--accent) 20%,white),#e9eee9);display:flex;align-items:center;justify-content:center;color:var(--accent);font-size:40px;font-weight:900}}.card-art[hidden]{{display:none!important}}
.card-body{{padding:19px;display:flex;flex-direction:column;flex:1}}.card h3{{font-size:17px;letter-spacing:-.4px;margin:0 0 8px}}.card p{{font-size:12px;color:var(--muted);line-height:1.65;margin:0 0 18px;flex:1}}
.card-foot{{display:flex;align-items:center;justify-content:space-between;gap:12px}}.price{{font-size:12px;font-weight:850}}.item-btn{{border:0;background:#17201d;color:#fff;padding:10px 14px;border-radius:999px;font-size:11px;font-weight:850}}
.about{{max-width:1160px;margin:0 auto 70px;padding:0 24px}}.about-inner{{background-color:#17201d;background-image:linear-gradient(115deg,#17201deF,#17201db8),var(--site-background-image);background-size:cover;background-position:center;color:#fff;border-radius:24px;padding:32px;display:grid;grid-template-columns:1fr auto;gap:25px;align-items:center}}
.about p{{color:#c3cec6;line-height:1.7;font-size:13px;max-width:700px}}.about .primary{{white-space:nowrap}}
footer{{background-color:#121a16;background-image:linear-gradient(115deg,#121a16ed,#121a1699),var(--site-background-image);background-size:cover;background-position:center;color:white;padding:35px 24px}}.footer-inner{{max-width:1160px;margin:auto;display:flex;justify-content:space-between;gap:20px;align-items:center}}footer p{{color:#aeb9b1;font-size:12px;line-height:1.7;max-width:580px}}
.overlay{{display:none;position:fixed;inset:0;background:#0008;z-index:8}}.overlay.open{{display:block}}.drawer{{position:fixed;right:0;top:0;height:100%;width:min(440px,100%);background:white;z-index:9;padding:25px;transform:translateX(105%);transition:transform .25s;overflow:auto}}.drawer.open{{transform:translateX(0)}}
.drawer-head{{display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid var(--line);padding-bottom:18px}}.drawer h3{{font-size:26px;margin:0}}.close{{border:0;background:none;font-size:26px}}
.cart-line{{display:flex;justify-content:space-between;gap:10px;padding:16px 0;border-bottom:1px solid var(--line)}}.qty{{display:flex;align-items:center;gap:9px;margin-top:10px;flex-wrap:wrap}}.qty button{{border:1px solid var(--line);background:white;color:var(--ink);min-width:32px;height:32px;padding:0 9px;border-radius:9px;font-weight:800;cursor:pointer;transition:background .2s,border-color .2s}}.qty button:hover{{border-color:var(--accent);background:color-mix(in srgb,var(--accent) 9%,white)}}.qty button:disabled{{opacity:.55;cursor:not-allowed}}.qty span{{min-width:20px;text-align:center;font-weight:800;font-variant-numeric:tabular-nums}}.qty .secondary{{font-size:11px;font-weight:700;padding:0 10px;color:var(--muted)}}.checkout:disabled{{cursor:not-allowed;opacity:.55}}.checkout[aria-busy="true"]{{opacity:.75;cursor:wait}}.form-feedback{{min-height:1.4em;margin:8px 0;color:var(--muted);font-size:13px}}.form-feedback[data-state="error"]{{color:#b42318}}.form-feedback[data-state="success"]{{color:#16803c}}
.total{{display:flex;justify-content:space-between;font-weight:900;padding:20px 0}}.checkout{{width:100%;border:0;background:var(--accent);color:white;padding:15px;border-radius:12px;font-weight:900}}
.modal{{display:none;position:fixed;inset:0;background:#0009;z-index:12;align-items:center;justify-content:center;padding:18px}}.modal.open{{display:flex}}.modal-card{{background:#fff;border-radius:20px;padding:24px;width:min(460px,100%);max-height:90vh;overflow:auto}}.detail-modal{{display:none;position:fixed;inset:0;background:#0009;z-index:13;align-items:center;justify-content:center;padding:18px}}.detail-modal.open{{display:flex}}.detail-card{{position:relative;background:var(--surface);color:var(--ink);border:1px solid var(--line);border-radius:22px;padding:30px;width:min(500px,100%);max-height:90vh;overflow:auto;box-shadow:0 24px 80px #0003}}.detail-close{{position:absolute;right:18px;top:12px;color:var(--ink)}}.detail-card h3{{font-size:28px;letter-spacing:-.8px;margin:12px 0}}.detail-card p{{font-size:14px;color:var(--muted);line-height:1.8;margin:16px 0 24px}}.detail-price{{font-size:16px;font-weight:850;color:var(--accent);margin-top:14px}}.modal-card p{{font-size:13px;color:var(--muted);line-height:1.6}}.field{{display:grid;gap:6px;margin:13px 0;font-size:12px;font-weight:800}}.field input,.field textarea,.field select{{width:100%;border:1px solid var(--line);border-radius:10px;padding:12px;font:inherit;font-weight:500}}.field textarea{{min-height:85px;resize:vertical}}
.toast{{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);z-index:20;background:#17201d;color:white;padding:12px 18px;border-radius:999px;font-size:12px;max-width:90%;display:none}}.toast.show{{display:block}}
@media(max-width:760px){{.experience-grid{{grid-template-columns:1fr}}.experience-page-map{{grid-template-columns:repeat(2,minmax(0,1fr))}}.experience-heading{{align-items:start;flex-direction:column}}.nav{{padding:15px 18px}}.mobile-menu-toggle{{display:inline-flex;align-items:center;justify-content:center}}.navlinks{{display:none;position:absolute;top:calc(100% - 2px);left:12px;right:12px;z-index:30;flex-direction:column;align-items:stretch;gap:0;padding:8px;background:var(--surface);border:1px solid var(--line);border-radius:14px;box-shadow:0 16px 40px #17201d20}}.nav.menu-open .navlinks{{display:flex}}.navlinks a{{padding:13px 14px;border-radius:9px}}.navlinks a:hover{{background:color-mix(in srgb,var(--accent) 9%,var(--surface))}}.hero{{grid-template-columns:1fr;padding:48px 20px 35px;gap:25px}}.hero-art{{min-height:220px}}.trust{{padding:0 20px 20px;grid-template-columns:1fr}}.section{{padding:25px 20px 55px}}.listing-tools{{align-items:stretch;flex-direction:column;gap:8px}}.listing-controls{{width:100%;flex-direction:column;align-items:stretch}}.listing-search,.listing-sort{{width:100%}}.grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}}.card-art{{height:125px}}.card-body{{padding:14px}}.card-foot{{align-items:flex-start;flex-direction:column}}.item-btn{{width:100%}}.about{{padding:0 20px;margin-bottom:45px}}.about-inner{{grid-template-columns:1fr;padding:24px}}.footer-inner{{align-items:flex-start;flex-direction:column}}}}
@media(max-width:420px){{.grid{{grid-template-columns:1fr}}h1{{letter-spacing:-2px}}.nav-cta{{padding:10px 13px}}}}

/* Phase 1 visual design system: distinct art direction by website category */
:root{{--radius-card:22px;--shadow-soft:0 16px 42px #17201d0d}}
body{{letter-spacing:-.01em}}
::selection{{background:color-mix(in srgb,var(--accent) 24%,white);color:var(--ink)}}
:focus-visible{{outline:3px solid color-mix(in srgb,var(--accent) 65%,white);outline-offset:3px}}
.hero{{min-height:510px}}
.hero-art{{isolation:isolate;transition:transform .35s ease,box-shadow .35s ease}}
.hero-art:hover{{transform:translateY(-3px);box-shadow:0 30px 70px #17201d18}}
.hero-art:before{{z-index:-1;box-shadow:0 0 0 28px #ffffff20,0 0 0 58px #ffffff12}}
.card{{border-radius:var(--radius-card);box-shadow:var(--shadow-soft)}}
.card-art{{position:relative;overflow:hidden}}
.card-art:after{{content:"";width:112px;height:112px;border:1px solid #ffffff99;border-radius:32px;position:absolute;right:-25px;bottom:-55px;transform:rotate(28deg)}}
.card:nth-child(3n+2) .card-art:after{{transform:rotate(48deg);border-radius:50%}}
.card:nth-child(3n) .card-art:after{{transform:rotate(-18deg);border-radius:18px}}
.section{{padding-top:54px}}
.section-head{{padding-bottom:4px}}
.about-inner{{position:relative;overflow:hidden}}
.about-inner:after{{content:"";position:absolute;width:230px;height:230px;border:1px solid #ffffff20;border-radius:50%;right:8%;top:-145px;pointer-events:none}}
.primary,.nav-cta,.item-btn,.checkout{{transition:transform .18s ease,filter .18s ease,box-shadow .18s ease}}
.primary:hover,.nav-cta:hover,.item-btn:hover,.checkout:hover{{filter:brightness(1.06);transform:translateY(-2px)}}
.secondary:hover{{border-color:var(--accent);color:var(--accent)}}
.card{{animation:card-rise .55s both;animation-delay:calc(var(--card-index,0)*55ms)}}
@keyframes card-rise{{from{{opacity:0;transform:translateY(12px)}}to{{opacity:1;transform:translateY(0)}}}}
/* Store: editorial product studio */
body[data-site-type="store"] .hero-art{{background:radial-gradient(ellipse at 72% 24%,#fff 0 8%,transparent 38%),linear-gradient(135deg,color-mix(in srgb,var(--accent) 28%,#fff),#f2eee7 58%,#d9e0d8)}}
body[data-site-type="store"] .card-art{{background:linear-gradient(145deg,color-mix(in srgb,var(--accent) 24%,#fff),#f4f0e9)}}
/* Restaurant: warm hospitality palette */
body[data-site-type="restaurant"]{{--paper:#faf5ef;--ink:#30251f;--muted:#78675d;--line:#eee2d7}}
body[data-site-type="restaurant"] .announcement,body[data-site-type="restaurant"] .about-inner,body[data-site-type="restaurant"] footer{{background:#30251f}}
body[data-site-type="restaurant"] .hero-art{{background:radial-gradient(circle at 72% 30%,#fff9e9 0 9%,transparent 34%),linear-gradient(135deg,#e9c9a4,#bd7958 58%,#6f4939)}}
body[data-site-type="restaurant"] .card-art{{background:linear-gradient(145deg,#f1dfc9,#d6a47c)}}
/* Crypto: confident dark technology look */
body[data-site-type="crypto"]{{--paper:#0c1422;--ink:#f2f6ff;--muted:#aab6ca;--surface:#131f32;--line:#26364c}}
body[data-site-type="crypto"] header{{background:#101b2bed;border-color:#26364c}}
body[data-site-type="crypto"] .navlinks{{color:#bdc9dc}}
body[data-site-type="crypto"] .secondary{{background:#17263b;color:#f2f6ff;border-color:#34445b}}
body[data-site-type="crypto"] .hero-art{{background:radial-gradient(circle at 50% 45%,color-mix(in srgb,var(--accent) 42%,#13233c),transparent 45%),linear-gradient(145deg,#172a46,#0d1728)}}
body[data-site-type="crypto"] .card-art{{background:linear-gradient(145deg,#1c3555,#142239)}}
body[data-site-type="crypto"] .about-inner{{background:#172a46}}
body[data-site-type="crypto"] .announcement,body[data-site-type="crypto"] footer{{background:#080f1b}}
/* Real estate: architectural, calm and spacious */
body[data-site-type="real_estate"] .hero{{padding-top:88px;padding-bottom:72px}}
body[data-site-type="real_estate"] .hero-art{{min-height:410px;border-radius:8px;background:linear-gradient(125deg,#e7e1d6,#c6b9a5 52%,#8f9a8c)}}
body[data-site-type="real_estate"] .card{{border-radius:10px}}
body[data-site-type="real_estate"] .card-art{{height:190px;background:linear-gradient(145deg,#e9e3d9,#c9c1b3)}}
/* Portfolio: expressive creative studio */
body[data-site-type="portfolio"] .hero-art{{background:radial-gradient(circle at 25% 25%,#fff 0 7%,transparent 28%),linear-gradient(135deg,color-mix(in srgb,var(--accent) 36%,#fff),#d9d4ec 52%,#f1d8c9)}}
body[data-site-type="portfolio"] .card:nth-child(odd){{transform:translateY(5px)}}
body[data-site-type="portfolio"] .card-art{{background:linear-gradient(135deg,color-mix(in srgb,var(--accent) 25%,#fff),#e9e4f1)}}
/* SaaS and education: crisp product-led layouts */
body[data-site-type="saas"] .hero-art,body[data-site-type="education"] .hero-art{{background:linear-gradient(145deg,color-mix(in srgb,var(--accent) 22%,#fff),#e7edf5 55%,#d5e3e0)}}
body[data-site-type="saas"] .card,body[data-site-type="education"] .card{{border-radius:16px}}
body[data-site-type="saas"] .card-art,body[data-site-type="education"] .card-art{{background:linear-gradient(145deg,color-mix(in srgb,var(--accent) 18%,#fff),#e8eef4)}}
/* Booking, agency, events and fitness: energetic but uncluttered */
body[data-site-type="booking"] .hero-art,body[data-site-type="agency"] .hero-art,body[data-site-type="events"] .hero-art,body[data-site-type="fitness"] .hero-art{{background:radial-gradient(circle at 75% 22%,#fff 0 8%,transparent 30%),linear-gradient(135deg,color-mix(in srgb,var(--accent) 30%,#fff),#e8e9e3 58%,#d4ddd5)}}
@media(max-width:760px){{.hero{{min-height:0}}.hero-art{{min-height:245px}}.section{{padding-top:34px}}}}
@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important}}}}

/* Phase 3: category-specific page composition */
body[data-site-type="restaurant"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}}
body[data-site-type="restaurant"] .card{{display:grid;grid-template-columns:38% 1fr;min-height:190px}}
body[data-site-type="restaurant"] .card-art{{height:100%;min-height:190px}}
body[data-site-type="restaurant"] .card-body{{justify-content:center}}
body[data-site-type="real_estate"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:24px}}
body[data-site-type="real_estate"] .card-art{{height:230px}}
body[data-site-type="real_estate"] .card-body{{padding:23px}}
body[data-site-type="portfolio"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}}
body[data-site-type="portfolio"] .card:nth-child(4n+1){{grid-row:span 2}}
body[data-site-type="portfolio"] .card:nth-child(4n+1) .card-art{{height:100%;min-height:330px}}
body[data-site-type="portfolio"] .card:not(:nth-child(4n+1)) .card-art{{height:155px}}
body[data-site-type="education"] .grid,body[data-site-type="saas"] .grid{{grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}
body[data-site-type="education"] .card,body[data-site-type="saas"] .card{{border-top:3px solid var(--accent)}}
body[data-site-type="education"] .card-art,body[data-site-type="saas"] .card-art{{height:125px}}
body[data-site-type="events"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}}
body[data-site-type="events"] .card{{display:grid;grid-template-columns:42% 1fr}}
body[data-site-type="events"] .card-art{{height:100%;min-height:205px}}
body[data-site-type="fitness"] .grid{{grid-template-columns:repeat(3,minmax(0,1fr));align-items:stretch}}
body[data-site-type="fitness"] .card{{border-radius:26px}}
body[data-site-type="fitness"] .card:nth-child(2){{outline:2px solid var(--accent);outline-offset:3px}}
body[data-site-type="booking"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}}
body[data-site-type="booking"] .card{{display:grid;grid-template-columns:105px 1fr;min-height:150px}}
body[data-site-type="booking"] .card-art{{height:100%;min-height:150px}}
body[data-site-type="booking"] .card-body{{padding:16px}}
body[data-site-type="agency"] .grid{{grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}
body[data-site-type="agency"] .card{{border-radius:8px;box-shadow:none}}
body[data-site-type="agency"] .card-art{{height:115px}}
body[data-site-type="blog"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:24px}}
body[data-site-type="blog"] .card{{border:0;border-radius:4px;box-shadow:none;background:transparent}}
body[data-site-type="blog"] .card-art{{height:220px;border-radius:4px}}
body[data-site-type="blog"] .card-body{{padding:16px 0}}
body[data-site-type="crypto"] .grid{{grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}}
body[data-site-type="crypto"] .card{{border-radius:14px}}
body[data-site-type="crypto"] .card-art{{height:100px}}
body[data-site-type="store"] .grid{{grid-template-columns:repeat(3,minmax(0,1fr));gap:22px}}
body[data-site-type="store"] .card-art{{height:205px}}
body[data-site-type="custom"] .card:nth-child(even){{transform:translateY(12px)}}
@media(max-width:760px){{
 body[data-site-type="restaurant"] .grid,body[data-site-type="real_estate"] .grid,body[data-site-type="portfolio"] .grid,body[data-site-type="events"] .grid,body[data-site-type="blog"] .grid{{grid-template-columns:1fr}}
 body[data-site-type="restaurant"] .card,body[data-site-type="events"] .card{{grid-template-columns:36% 1fr}}
 body[data-site-type="portfolio"] .card:nth-child(4n+1){{grid-row:auto}}
 body[data-site-type="portfolio"] .card:nth-child(4n+1) .card-art{{height:190px;min-height:190px}}
 body[data-site-type="education"] .grid,body[data-site-type="saas"] .grid,body[data-site-type="fitness"] .grid,body[data-site-type="agency"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}
 body[data-site-type="booking"] .grid{{grid-template-columns:1fr}}
 body[data-site-type="crypto"] .grid,body[data-site-type="store"] .grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}
}}
@media(max-width:420px){{
 body[data-site-type="restaurant"] .card,body[data-site-type="events"] .card,body[data-site-type="booking"] .card{{grid-template-columns:1fr}}
 body[data-site-type="restaurant"] .card-art,body[data-site-type="events"] .card-art,body[data-site-type="booking"] .card-art{{height:145px;min-height:145px}}
 body[data-site-type="education"] .grid,body[data-site-type="saas"] .grid,body[data-site-type="fitness"] .grid,body[data-site-type="agency"] .grid,body[data-site-type="crypto"] .grid,body[data-site-type="store"] .grid{{grid-template-columns:1fr}}
}}


/* Optional design-system presets and visitor appearance controls. */
body[data-design-style="minimalist"]{{--paper:#ffffff;--surface:#ffffff;--line:#ececec;--ink:#171717}}
body[data-design-style="minimalist"] .hero{{padding-top:96px}}
body[data-design-style="minimalist"] .hero-art{{border-radius:8px;box-shadow:none}}
body[data-design-style="minimalist"] .card{{border-radius:8px;box-shadow:none}}
body[data-design-style="luxury"]{{--paper:#f4efe5;--ink:#282116;--muted:#74664f}}
body[data-design-style="luxury"] .announcement{{background:#211b12;letter-spacing:2.5px}}
body[data-design-style="luxury"] h1,body[data-design-style="luxury"] h2{{font-family:Georgia,serif;font-weight:500;letter-spacing:-1.4px}}
body[data-design-style="luxury"] .hero-art,body[data-design-style="luxury"] .card{{border-radius:4px}}
body[data-design-style="corporate"]{{--paper:#f3f6fa;--ink:#172b45;--muted:#607086}}
body[data-design-style="corporate"] .announcement{{background:#142b49}}
body[data-design-style="corporate"] .primary,body[data-design-style="corporate"] .nav-cta{{border-radius:8px}}
body[data-design-style="creative"]{{--paper:#fff8f1;--ink:#28203a}}
body[data-design-style="creative"] .hero-art{{transform:rotate(1deg);border-radius:34px 8px 34px 8px}}
body[data-design-style="creative"] .card{{border-radius:24px 8px 24px 8px}}
body[data-design-style="futuristic"]{{--paper:#101827;--ink:#e8f2ff;--muted:#9aacc4;--surface:#172337;--line:#2c405b}}
body[data-design-style="futuristic"] .announcement{{background:#080f1b;color:#9ee8ff}}
body[data-design-style="futuristic"] header{{background:#101827ed;border-color:#2c405b}}
body[data-design-style="futuristic"] .navlinks{{color:#b7c7dc}}
body[data-design-style="futuristic"] .trust div,body[data-design-style="futuristic"] .card,body[data-design-style="futuristic"] .secondary{{background:#172337;color:#e8f2ff;border-color:#2c405b}}
body[data-design-style="futuristic"] .about{{background:#172337}}
body[data-design-style="futuristic"] footer{{background:#080f1b}}
body[data-design-style="elegant"]{{--paper:#f8f6f2;--ink:#302c29;--muted:#77716b}}
body[data-design-style="elegant"] h1,body[data-design-style="elegant"] h2{{font-family:Georgia,serif;font-weight:500;letter-spacing:-1.5px}}
body[data-design-style="elegant"] .hero-art,body[data-design-style="elegant"] .card{{border-radius:20px}}
body[data-design-style="modern"] .hero-art{{border-radius:28px}}
body[data-theme="dark"]{{--paper:#10151d;--surface:#19212c;--ink:#edf2f8;--muted:#aab6c5;--line:#2b3645}}
body[data-theme="dark"] .announcement{{background:#080c12;color:#dbe7f4}}
body[data-theme="dark"] header{{background:#10151ded;border-color:var(--line)}}
body[data-theme="dark"] .navlinks{{color:#c0cada}}
body[data-theme="dark"] .trust div,body[data-theme="dark"] .card,body[data-theme="dark"] .secondary,body[data-theme="dark"] .listing-search,body[data-theme="dark"] .listing-sort{{background:var(--surface);color:var(--ink);border-color:var(--line)}}
body[data-theme="dark"] .about{{background:#19212c}}
body[data-theme="dark"] footer{{background:#080c12}}
body[data-theme="dark"] .hero-art-label{{color:#17201d}}
body[data-theme="dark"] .listing-count,body[data-theme="dark"] .empty-results{{color:var(--muted)}}
.theme-toggle{{border:1px solid var(--line);background:var(--surface);color:var(--ink);padding:10px 13px;border-radius:999px;font-size:11px;font-weight:800}}
.nav-tools{{display:flex;align-items:center;gap:9px}}
body[data-animations="on"] .card{{animation:siteFadeUp .55s both;animation-delay:calc(var(--card-index,0)*35ms)}}
body[data-animations="on"] .primary,body[data-animations="on"] .nav-cta,body[data-animations="on"] .item-btn{{transition:transform .2s ease,box-shadow .2s ease}}
body[data-animations="on"] .primary:hover,body[data-animations="on"] .nav-cta:hover,body[data-animations="on"] .item-btn:hover{{transform:translateY(-2px)}}
@keyframes siteFadeUp{{from{{opacity:0;transform:translateY(12px)}}to{{opacity:1;transform:translateY(0)}}}}
@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important}}}}
@media(max-width:640px){{.nav-tools{{gap:6px}}.theme-toggle{{padding:9px 10px}}.nav{{gap:10px}}.navlinks{{gap:12px}}}}
.skip-link{{position:absolute;left:12px;top:-60px;z-index:1000;padding:12px 16px;background:var(--ink);color:var(--paper);border-radius:8px;font-weight:700}}
.skip-link:focus{{top:12px}}
:focus-visible{{outline:3px solid var(--accent);outline-offset:3px}}

/* Selected art direction governs the complete page, not only listing cards. */
:root{{--surface-raised:color-mix(in srgb,var(--surface) 94%,var(--accent));--section-space:clamp(54px,8vw,104px)}}
body[data-design-style="minimalist"]{{--radius-card:8px;--shadow-soft:none}}
body[data-design-style="minimalist"] .card,body[data-design-style="minimalist"] .experience-card{{box-shadow:none;border-radius:8px}}
body[data-design-style="luxury"]{{--radius-card:5px;--shadow-soft:0 22px 65px #1b17120f}}
body[data-design-style="luxury"] h1,body[data-design-style="luxury"] h2,body[data-design-style="luxury"] .brand{{font-family:Georgia,"Times New Roman",serif;font-weight:500;letter-spacing:-.035em}}
body[data-design-style="luxury"] .primary,body[data-design-style="luxury"] .nav-cta{{border-radius:3px;letter-spacing:.08em;text-transform:uppercase}}
body[data-design-style="corporate"]{{--radius-card:14px;--shadow-soft:0 12px 32px #17201d0a}}
body[data-design-style="corporate"] h1,body[data-design-style="corporate"] h2{{letter-spacing:-.045em}}
body[data-design-style="creative"]{{--radius-card:28px;--shadow-soft:0 20px 55px color-mix(in srgb,var(--accent) 12%,transparent)}}
body[data-design-style="creative"] .hero-art,body[data-design-style="creative"] .about-inner{{border-radius:34px}}
body[data-design-style="futuristic"]{{--paper:#0b1220;--ink:#edf5ff;--muted:#a5b6cb;--surface:#111d30;--line:#2a3d58;--radius-card:16px}}
body[data-design-style="futuristic"] header{{background:#0d1728ed;border-color:#2a3d58}}
body[data-design-style="futuristic"] .navlinks{{color:#c3d1e4}}
body[data-design-style="futuristic"] .secondary{{background:#14233a;color:#edf5ff;border-color:#334963}}
body[data-design-style="futuristic"] .announcement,body[data-design-style="futuristic"] footer{{background:#070d18}}
body[data-design-style="elegant"]{{--radius-card:18px;--shadow-soft:0 18px 50px #17201d10}}
body[data-design-style="elegant"] h1,body[data-design-style="elegant"] h2{{font-family:Georgia,"Times New Roman",serif;font-weight:500}}
.hero-art{{background-image:linear-gradient(115deg,color-mix(in srgb,var(--accent) 24%,transparent),color-mix(in srgb,var(--accent-secondary) 18%,transparent) 52%,color-mix(in srgb,var(--accent-tertiary) 22%,transparent)),var(--site-background-image)}}
.about-inner,footer{{background-image:linear-gradient(115deg,#17201ded,#17201d9c),var(--site-background-image)}}
@media(prefers-reduced-motion:reduce){{*,*::before,*::after{{scroll-behavior:auto!important;animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important}}}}

</style></head><body style="{site_background_style}" data-site-type="{app_type}" data-design-style="{design_style}" data-animations="{"on" if animations_enabled else "off"}">
<a class="skip-link" href="#home">Skip to main content</a>
<div class="announcement">A considered experience, made around you</div>
<header><nav class="nav" id="siteNav" aria-label="Main navigation"><a class="brand" href="#home">{logo_html}<span>{safe_title}</span></a><div class="navlinks" id="siteNavLinks"><a href="#home">Home</a><a href="#offerings">{safe_section}</a><a href="#about">About</a><a href="#contact">Contact</a></div><div class="nav-tools"><button class="mobile-menu-toggle" id="mobileMenuToggle" type="button" aria-expanded="false" aria-controls="siteNavLinks" aria-label="Open navigation menu">☰ Menu</button><button class="theme-toggle" id="themeToggle" type="button" aria-label="Switch colour theme">☾ Dark</button><button class="nav-cta" id="navAction">{'View bag' if app_type == 'store' else 'Get started'}</button></div></nav></header>
<main id="home"><section class="{hero_class}"><div><div class="eyebrow">{safe_eyebrow}</div><h1>{safe_headline}</h1><p class="hero-copy">{safe_desc}</p><div class="hero-actions"><a class="primary" href="#offerings">{safe_primary_cta}</a><a class="secondary" href="#about">{safe_secondary_cta}</a></div></div>{hero_visual_html}</section>
<section class="trust"><div>✦ Thoughtfully curated<span>Clear information and an easy experience.</span></div><div>◎ Made for people<span>Designed to work beautifully on mobile.</span></div><div>↗ Easy next steps<span>Send enquiries and requests directly.</span></div></section>
{experience_html}
 <section class="section" id="offerings"><div class="section-head"><div><div class="eyebrow">DISCOVER</div><h2>{safe_section}</h2><p class="section-sub">{safe_subtitle}</p></div></div><div class="listing-tools"><div class="listing-controls"><input class="listing-search" id="itemSearch" type="search" placeholder="Search {safe_section.lower()}..." aria-label="Search listings" autocomplete="off"><select class="listing-sort" id="itemCategory" aria-label="Filter by category"><option value="all">All categories</option></select><select class="listing-sort" id="itemSort" aria-label="Sort listings"><option value="featured">Featured order</option><option value="az">Name: A to Z</option><option value="za">Name: Z to A</option><option value="price_low">Price: Low to high</option><option value="price_high">Price: High to low</option></select><button class="listing-sort" id="clearListingFilters" type="button">Clear filters</button></div><span class="listing-count" id="listingCount" aria-live="polite"></span></div><div class="grid" id="items"></div><div class="empty-results" id="emptyResults" role="status">No matching results. Try a different search.</div></section>
<section class="about" id="about"><div class="about-inner"><div><div class="eyebrow" style="color:var(--accent)">A LITTLE ABOUT US</div><h2>{safe_about_title}</h2><p>{safe_about_text}</p></div><button class="primary" id="contactBtn">Let's talk</button></div></section></main>
<footer id="contact"><div class="footer-inner"><div><div class="footer-brand" style="display:flex;align-items:center;gap:10px">{logo_html}<strong style="font-size:20px">{safe_title}</strong></div><p>{safe_desc}<br>Thank you for stopping by.</p>{contact_html}</div><div style="font-size:11px;color:#b7c2ba">A better experience, one step at a time.</div></div></footer>
<div class="overlay" id="overlay" aria-hidden="true"></div><aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-label="Shopping bag" aria-hidden="true" tabindex="-1"><div class="drawer-head"><h3>Your bag</h3><button class="close" id="closeCart" type="button" aria-label="Close shopping bag">×</button></div><div id="cartItems"></div><div class="total"><span>Items</span><span id="cartCount">0</span></div><button class="checkout" id="checkout">Send order request</button><p class="section-sub">The store will receive your request in Telegram and can confirm payment and delivery details with you.</p></aside>
<div class="modal" id="modal" aria-hidden="true"><div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="modalTitle" aria-describedby="modalIntro" tabindex="-1"><div style="display:flex;justify-content:space-between;gap:12px"><h3 id="modalTitle">Send a request</h3><button class="close" id="modalClose" type="button" aria-label="Close request form">×</button></div><p id="modalIntro">Complete the details below.</p><form id="requestForm" novalidate><label class="field">Your name<input name="name" autocomplete="name" required minlength="2" maxlength="100" placeholder="Your name"></label><label class="field">Phone or email<input name="contact" autocomplete="email" required minlength="5" maxlength="120" placeholder="How can we reach you?"></label><label class="field">Preferred date / details<input name="when" maxlength="120" placeholder="Optional"></label><label class="field">Message<textarea name="message" maxlength="1000" placeholder="Tell us a little more"></textarea></label><p id="requestFeedback" class="form-feedback" role="status" aria-live="polite"></p><button class="checkout" type="submit">Submit request</button></form></div></div><div class="detail-modal" id="detailModal" aria-hidden="true"><div class="detail-card" role="dialog" aria-modal="true" aria-labelledby="detailTitle" aria-describedby="detailDescription" tabindex="-1"><button class="close detail-close" id="detailClose" type="button" aria-label="Close details">×</button><div class="eyebrow" id="detailCategory">DETAILS</div><h3 id="detailTitle">Listing details</h3><div class="detail-price" id="detailPrice"></div><p id="detailDescription">Contact us for more information.</p><button class="checkout" id="detailEnquire" type="button">Enquire about this</button></div></div><div class="toast" id="toast"></div>
<script>
const APP = __APP_CONFIG__;
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) {{ tg.ready(); tg.expand(); }}
const cartStorageKey = 'website-cart:' + (document.body.dataset.siteId || APP.title);
function loadSavedCart() {{
  try {{
    const saved = JSON.parse(localStorage.getItem(cartStorageKey) || '[]');
    if (!Array.isArray(saved)) return [];
    return saved.filter(item => item && typeof item.name === 'string' && typeof item.price === 'string' && Number.isInteger(item.quantity) && item.quantity >= 1 && item.quantity <= 99).slice(0, 30);
  }} catch (_) {{ return []; }}
}}
const cart = loadSavedCart();
function persistCart() {{ try {{ localStorage.setItem(cartStorageKey, JSON.stringify(cart)); }} catch (_) {{}} }}
const $ = id => document.getElementById(id);
const themeToggle=$('themeToggle');
if(themeToggle){{themeToggle.addEventListener('click',()=>{{const dark=document.body.dataset.theme!=='dark';document.body.dataset.theme=dark?'dark':'light';themeToggle.textContent=dark?'☀ Light':'☾ Dark';themeToggle.setAttribute('aria-label',dark?'Switch to light theme':'Switch to dark theme');}});}}
function toast(message) {{ $('toast').textContent=message; $('toast').classList.add('show'); setTimeout(()=>$('toast').classList.remove('show'),3000); }}
let requestInFlight = false;
function isValidContact(value) {{
  const emailPattern=/^[A-Za-z0-9.!#$%&'*+\/=?^_\`{{|}}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{{0,61}}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{{0,61}}[A-Za-z0-9])?)+$/;
  const phonePattern=/^\+?(?:[0-9]|\([0-9]{{1,4}}\))[0-9\s().-]{{4,17}}$/;
  const digits=value.replace(/\D/g,'').length;
  return emailPattern.test(value) || (phonePattern.test(value) && digits>=7 && digits<=15);
}}
async function sendRequest(payload, button) {{
  if (requestInFlight) {{ toast('Your request is already being sent. Please wait.'); return false; }}
  requestInFlight = true;
  const originalLabel = button ? button.textContent : '';
  if (button) {{ button.disabled = true; button.textContent = 'Sending…'; button.setAttribute('aria-busy','true'); }}
  try {{
    if (tg && tg.initData) {{ tg.sendData(JSON.stringify(payload)); return true; }}
    const requestReference = (window.crypto && crypto.randomUUID) ? crypto.randomUUID().replaceAll('-','') : (Date.now().toString(36)+Math.random().toString(36).slice(2)+Math.random().toString(36).slice(2));
    const response = await fetch('/api/site-request', {{method:'POST',headers:{{'Content-Type':'application/json','Idempotency-Key':requestReference}},body:JSON.stringify(payload)}});
    if (!response.ok) {{
      let message = 'We could not send your request. Please try again.';
      try {{ const result = await response.json(); if (result.detail) message = result.detail; }} catch (_) {{}}
      throw new Error(message);
    }}
    toast('Your request has been sent successfully.');
    return true;
  }} catch (error) {{
    toast(error.message || 'Request failed. Please try again.');
    return false;
  }} finally {{
    requestInFlight = false;
    if (button) {{ button.disabled = false; button.textContent = originalLabel; button.removeAttribute('aria-busy'); }}
  }}
}}
let lastFocusedElement = null;
function syncPageLock() {{ document.body.style.overflow = ($('modal').classList.contains('open') || $('drawer').classList.contains('open') || $('detailModal').classList.contains('open')) ? 'hidden' : ''; }}
function openModal(item) {{ if(!APP.forms_requested){{toast("This website has not enabled an enquiry form. Please use the contact details below.");document.getElementById("contact").scrollIntoView({{behavior:"smooth"}});return;}} lastFocusedElement=document.activeElement; $('modalTitle').textContent = item ? 'Request: '+item.name : 'Contact '+APP.title; $('modalIntro').textContent=item ? 'Share your details and we will follow up about '+item.name+'.' : 'Send a message and we will get back to you.'; $('modal').classList.add('open'); $('modal').setAttribute('aria-hidden','false'); $('requestForm').dataset.item=item?item.name:''; syncPageLock(); setTimeout(()=>$('requestForm').querySelector('input').focus(),0); }}
function closeModal() {{ if(!$('modal').classList.contains('open'))return; $('modal').classList.remove('open'); $('modal').setAttribute('aria-hidden','true'); syncPageLock(); if(lastFocusedElement&&lastFocusedElement.focus)lastFocusedElement.focus(); }}$('modalClose').onclick=closeModal; $('modal').addEventListener('click',e=>{{if(e.target===$('modal'))closeModal();}});
function openDetails(item) {{lastFocusedElement=document.activeElement;$('detailCategory').textContent=APP.type.replaceAll('_',' ').toUpperCase()+' DETAILS';$('detailTitle').textContent=item.name;$('detailPrice').textContent=item.price||'Contact for details';$('detailDescription').textContent=item.symbol?'Asset symbol: '+item.symbol+'. Asset reference: '+(item.id||'Not provided')+'.':'Contact '+APP.title+' for complete information, availability and any specific requirements for this listing.';$('detailModal').classList.add('open');$('detailModal').setAttribute('aria-hidden','false');syncPageLock();$('detailClose').focus();}}
function closeDetails() {{if(!$('detailModal').classList.contains('open'))return;$('detailModal').classList.remove('open');$('detailModal').setAttribute('aria-hidden','true');syncPageLock();if(lastFocusedElement&&lastFocusedElement.focus)lastFocusedElement.focus();}}
$('detailClose').onclick=closeDetails;$('detailModal').addEventListener('click',e=>{{if(e.target===$('detailModal'))closeDetails();}});
$('detailEnquire').onclick=()=>{{const item={{name:$('detailTitle').textContent,price:$('detailPrice').textContent}};closeDetails();openModal(item);}};
$('detailModal').querySelector('.detail-card').addEventListener('keydown',e=>{{if(e.key!=='Tab')return;const nodes=[...$('detailModal').querySelectorAll('button,input,textarea,select,[href],[tabindex]:not([tabindex="-1"])')].filter(node=>!node.disabled);if(!nodes.length)return;const first=nodes[0],last=nodes[nodes.length-1];if(e.shiftKey&&document.activeElement===first){{e.preventDefault();last.focus();}}else if(!e.shiftKey&&document.activeElement===last){{e.preventDefault();first.focus();}}}});
$('modal').querySelector('.modal-card').addEventListener('keydown',e=>{{if(e.key!=='Tab')return;const nodes=[...$('modal').querySelectorAll('button,input,textarea,select,[href],[tabindex]:not([tabindex="-1"])')].filter(node=>!node.disabled);if(!nodes.length)return;const first=nodes[0],last=nodes[nodes.length-1];if(e.shiftKey&&document.activeElement===first){{e.preventDefault();last.focus();}}else if(!e.shiftKey&&document.activeElement===last){{e.preventDefault();first.focus();}}}});
$('requestForm').addEventListener('submit',async e=>{{e.preventDefault();if(requestInFlight)return;const form=e.target,feedback=$('requestFeedback'),name=form.elements.name.value.trim(),contact=form.elements.contact.value.trim();feedback.textContent='';feedback.dataset.state='';if(name.length<2){{feedback.textContent='Please enter your name (at least 2 characters).';feedback.dataset.state='error';form.elements.name.focus();return;}}if(!isValidContact(contact)){{feedback.textContent='Please enter a valid phone number or email address.';feedback.dataset.state='error';form.elements.contact.focus();return;}}const f=new FormData(form);const sent=await sendRequest({{type:APP.type==='booking'?'booking_request':APP.type==='store'?'store_enquiry':APP.type==='restaurant'?'food_order_enquiry':'contact_request',title:APP.title,item:form.dataset.item||'',customer:{{name,contact,when:String(f.get('when')||'').trim(),message:String(f.get('message')||'').trim()}}}},e.submitter);if(sent){{feedback.textContent='Your request was sent successfully. We will be in touch.';feedback.dataset.state='success';form.reset();closeModal();}}else{{feedback.textContent='We could not send your request. Please check your connection and try again.';feedback.dataset.state='error';}}}});

function renderItems(){{ $('items').innerHTML=''; const photos=Array.isArray(APP.images)?APP.images:[]; const hero=$('home').querySelector('.hero-photo'); if(hero&&photos[0]){{hero.src=photos[0];hero.onerror=()=>hero.remove();}} APP.items.forEach((item,index)=>{{const card=document.createElement('article');card.className='card';card.dataset.category=item.category||'Other';card.dataset.price=item.price||'';card.style.setProperty('--card-index',index%12);const art=document.createElement('div');art.className='card-art';const photo=photos[index%Math.max(1,photos.length)];if(photo){{const img=document.createElement('img');img.className='card-photo';img.src=photo;img.alt=item.name;img.loading='lazy';img.decoding='async';img.referrerPolicy='no-referrer';img.onerror=()=>{{img.remove();art.classList.remove('has-photo');}};art.classList.add('has-photo');art.append(img);}}else{{art.hidden=true;}}const body=document.createElement('div');body.className='card-body';const h=document.createElement('h3');h.textContent=item.name;const p=document.createElement('p');p.textContent=item.symbol ? item.symbol+' · '+(item.id||'Digital asset') : 'Discover more about '+item.name+'. Contact us for details and availability.';const foot=document.createElement('div');foot.className='card-foot';const price=document.createElement('span');price.className='price';price.textContent=item.price;const btn=document.createElement('button');btn.className='item-btn';btn.textContent=APP.type==='store'?'Add to bag':APP.type==='crypto'?'View asset':APP.type==='blog'?'Read more':APP.type==='portfolio'?'Enquire':' '+({{booking:'Book now',restaurant:'Order enquiry',real_estate:'Request viewing',education:'Enquire now',events:'Reserve interest',fitness:'Choose plan',saas:'Get access',agency:'Request service'}}[APP.type]||'Get details');btn.onclick=()=>{{if(APP.type==='store'){{const existing=cart.find(x=>x.name===item.name&&x.price===item.price);if(existing)existing.quantity=Math.min(99,(existing.quantity||1)+1);else cart.push({{...item,quantity:1}});renderCart();openCart();}}else if(APP.type==='crypto'){{const url='https://www.coingecko.com/en/coins/'+encodeURIComponent(item.id||item.name.toLowerCase());if(tg)tg.openLink(url);else window.open(url,'_blank','noopener');}}else{{openDetails(item);}}}};foot.append(price,btn);body.append(h,p,foot);card.append(art,body);$('items').append(card);}});}}
function renderCart(){{ $('cartItems').innerHTML='';let total=0;cart.forEach((item,i)=>{{const row=document.createElement('div');row.className='cart-line';const details=document.createElement('div');const name=document.createElement('strong');name.textContent=item.name+' · '+item.price;const qty=document.createElement('div');qty.className='qty';const minus=document.createElement('button');minus.type='button';minus.textContent='−';minus.setAttribute('aria-label','Decrease '+item.name+' quantity');minus.onclick=()=>{{item.quantity=Math.max(1,(item.quantity||1)-1);renderCart();}};const count=document.createElement('span');count.textContent=String(item.quantity||1);const plus=document.createElement('button');plus.type='button';plus.textContent='+';plus.setAttribute('aria-label','Increase '+item.name+' quantity');plus.onclick=()=>{{item.quantity=Math.min(99,(item.quantity||1)+1);renderCart();}};const remove=document.createElement('button');remove.type='button';remove.textContent='Remove';remove.className='secondary';remove.onclick=()=>{{cart.splice(i,1);renderCart();}};qty.append(minus,count,plus,remove);details.append(name,qty);row.append(details);$('cartItems').append(row);total+=item.quantity||1;}});$('cartCount').textContent=String(total);$('checkout').disabled=cart.length===0;$('checkout').style.opacity=cart.length===0?'.55':'1';persistCart();}}
function openCart(){{lastFocusedElement=document.activeElement;$('drawer').classList.add('open');$('drawer').setAttribute('aria-hidden','false');$('overlay').classList.add('open');$('overlay').setAttribute('aria-hidden','false');syncPageLock();$('closeCart').focus();}}function closeCart(){{if(!$('drawer').classList.contains('open'))return;$('drawer').classList.remove('open');$('drawer').setAttribute('aria-hidden','true');$('overlay').classList.remove('open');$('overlay').setAttribute('aria-hidden','true');syncPageLock();if(lastFocusedElement&&lastFocusedElement.focus)lastFocusedElement.focus();}}
$('overlay').onclick=closeCart;$('closeCart').onclick=closeCart;
document.addEventListener('keydown',e=>{{if(e.key==='Escape'){{if($('detailModal').classList.contains('open'))closeDetails();else if($('modal').classList.contains('open'))closeModal();else if($('drawer').classList.contains('open'))closeCart();}}}});
$('drawer').addEventListener('keydown',e=>{{if(e.key!=='Tab')return;const nodes=[...$('drawer').querySelectorAll('button,input,textarea,select,[href],[tabindex]:not([tabindex="-1"])')].filter(node=>!node.disabled);if(!nodes.length)return;const first=nodes[0],last=nodes[nodes.length-1];if(e.shiftKey&&document.activeElement===first){{e.preventDefault();last.focus();}}else if(!e.shiftKey&&document.activeElement===last){{e.preventDefault();first.focus();}}}});
const mobileMenu=$('mobileMenuToggle'),siteNav=$('siteNavLinks');function closeMobileMenu(){{$('siteNav').classList.remove('menu-open');mobileMenu.setAttribute('aria-expanded','false');mobileMenu.setAttribute('aria-label','Open navigation menu');mobileMenu.textContent='☰ Menu';}}mobileMenu.onclick=()=>{{const opening=!$('siteNav').classList.contains('menu-open');$('siteNav').classList.toggle('menu-open',opening);mobileMenu.setAttribute('aria-expanded',String(opening));mobileMenu.setAttribute('aria-label',opening?'Close navigation menu':'Open navigation menu');mobileMenu.textContent=opening?'× Close':'☰ Menu';}};siteNav.querySelectorAll('a').forEach(link=>link.addEventListener('click',closeMobileMenu));document.addEventListener('click',event=>{{if(!$('siteNav').contains(event.target)&&!mobileMenu.contains(event.target))closeMobileMenu();}});$('navAction').onclick=()=>APP.type==='store'?openCart():openModal(null);$('contactBtn').onclick=()=>openModal(null);
$('checkout').onclick=async()=>{{if(!cart.length){{toast('Add something to your bag first.');return;}}if(requestInFlight)return;const sent=await sendRequest({{type:'store_order',title:APP.title,store:APP.title,items:cart.map(x=>({{name:x.name,price:x.price,quantity:x.quantity||1}}))}},$('checkout'));if(sent){{cart.length=0;renderCart();closeCart();}}}};

renderItems();renderCart();
const originalListingOrder=[...$('items').children];
const categoryFilter=$('itemCategory');
[...new Set(APP.items.map(item=>(item.category||'Other').trim()||'Other'))].sort((a,b)=>a.localeCompare(b,undefined,{{sensitivity:'base'}})).forEach(category=>{{const option=document.createElement('option');option.value=category;option.textContent=category;categoryFilter.append(option);}});
function numericPrice(value){{const match=String(value||'').replace(/,/g,'').match(/-?\d+(?:\.\d+)?/);return match?Number(match[0]):Number.POSITIVE_INFINITY;}}
function filterListings(){{const query=$('itemSearch').value.trim().toLocaleLowerCase();const category=categoryFilter.value;const sort=$('itemSort').value;const cards=[...$('items').children];cards.sort((a,b)=>{{if(sort==='az'||sort==='za')return a.querySelector('h3').textContent.localeCompare(b.querySelector('h3').textContent,undefined,{{sensitivity:'base'}})*(sort==='az'?1:-1);if(sort==='price_low'||sort==='price_high'){{const delta=numericPrice(a.dataset.price)-numericPrice(b.dataset.price);return (sort==='price_low'?delta:-delta)||originalListingOrder.indexOf(a)-originalListingOrder.indexOf(b);}}return originalListingOrder.indexOf(a)-originalListingOrder.indexOf(b);}});cards.forEach(card=>{{const matchesText=card.textContent.toLocaleLowerCase().includes(query);const matchesCategory=category==='all'||card.dataset.category===category;card.hidden=!(matchesText&&matchesCategory);$('items').append(card);}});const visible=cards.filter(card=>!card.hidden).length;const filtered=query||category!=='all';$('listingCount').textContent=filtered?visible+' of '+cards.length+' shown':cards.length+' available';$('emptyResults').classList.toggle('show',visible===0);}}
$('itemSearch').addEventListener('input',filterListings);$('itemCategory').addEventListener('change',filterListings);$('itemSort').addEventListener('change',filterListings);$('clearListingFilters').addEventListener('click',()=>{{$('itemSearch').value='';categoryFilter.value='all';$('itemSort').value='featured';filterListings();}});
filterListings();
</script></body></html>""".replace("__APP_CONFIG__", config)


def get_coinpaprika_coin_catalogue():
    """Return CoinPaprika's available coin catalogue, cached for six hours."""
    global COINGECKO_COIN_CATALOGUE, COINGECKO_CATALOGUE_FETCHED_AT
    now = time.time()
    if COINGECKO_COIN_CATALOGUE and now - COINGECKO_CATALOGUE_FETCHED_AT < CRYPTO_CATALOGUE_TTL:
        return COINGECKO_COIN_CATALOGUE
    response = requests.get("https://api.coinpaprika.com/v1/coins", timeout=10)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("CoinPaprika returned an invalid coin catalogue.")
    catalogue = [
        {"id": str(item.get("id", "")), "name": str(item.get("name", "")),
         "symbol": str(item.get("symbol", "")).upper()}
        for item in payload
        if item.get("id") and item.get("name") and item.get("symbol")
        and item.get("is_active", True)
    ]
    catalogue.sort(key=lambda item: (item["name"].casefold(), item["symbol"], item["id"]))
    COINGECKO_COIN_CATALOGUE = catalogue
    COINGECKO_CATALOGUE_FETCHED_AT = now
    return catalogue


def _binance_trading_symbols():
    """Cache Binance spot trading pairs used only as a price fallback."""
    cached = BINANCE_SYMBOLS_CACHE
    if cached["symbols"] and time.time() - cached["fetched_at"] < CRYPTO_CATALOGUE_TTL:
        return cached["symbols"]
    response = requests.get("https://api.binance.com/api/v3/exchangeInfo", timeout=10)
    response.raise_for_status()
    payload = response.json()
    symbols = {
        item.get("symbol", "")
        for item in payload.get("symbols", [])
        if item.get("status") == "TRADING" and item.get("isSpotTradingAllowed", True)
    }
    cached["symbols"] = symbols
    cached["fetched_at"] = time.time()
    return symbols


def _resolve_binance_symbol(term: str):
    """Resolve an exact Binance base-asset ticker when CoinPaprika search is unavailable."""
    clean = re.sub(r"[^A-Za-z0-9]", "", (term or "")).upper()
    if not clean:
        return None
    symbols = _binance_trading_symbols()
    for quote in ("USDT", "USDC", "FDUSD"):
        pair = clean + quote
        if pair in symbols:
            return {"id": "binance:" + clean, "name": clean, "symbol": clean, "binance_pair": pair}
    return None


def resolve_crypto_coin(query: str):
    """Resolve a coin name, ticker, or provider ID using CoinPaprika, with Binance search fallback."""
    term = (query or "").strip()
    if not term:
        return {"status": "missing"}
    cache_key = term.casefold()
    cached = CRYPTO_SEARCH_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < CRYPTO_SEARCH_TTL:
        return cached[1]
    try:
        response = requests.get(
            "https://api.coinpaprika.com/v1/search",
            params={"q": term, "c": "currencies", "limit": 8},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        currencies = payload.get("currencies", []) if isinstance(payload, dict) else []
        matches = [
            {"id": str(item.get("id", "")), "name": str(item.get("name", "")),
             "symbol": str(item.get("symbol", "")).upper()}
            for item in currencies if item.get("id") and item.get("name") and item.get("symbol")
        ]
        exact_id = [coin for coin in matches if coin["id"].casefold() == cache_key]
        exact_name = [coin for coin in matches if coin["name"].casefold() == cache_key]
        exact_symbol = [coin for coin in matches if coin["symbol"].casefold() == cache_key]
        matches = exact_id or exact_name or exact_symbol or matches
        unique = {coin["id"]: coin for coin in matches}
        matches = list(unique.values())[:8]
        if len(matches) == 1:
            result = {"status": "ok", "coin": matches[0]}
        elif len(matches) > 1:
            result = {"status": "ambiguous", "matches": matches}
        else:
            result = {"status": "not_found"}
    except requests.RequestException as exc:
        print(f"[!] CoinPaprika search unavailable ({type(exc).__name__}); trying Binance symbol search.")
        try:
            fallback = _resolve_binance_symbol(term)
        except requests.RequestException as fallback_exc:
            print(f"[!] Binance symbol search unavailable: {type(fallback_exc).__name__}")
            raise
        result = {"status": "ok", "coin": fallback} if fallback else {"status": "not_found"}
    CRYPTO_SEARCH_CACHE[cache_key] = (time.time(), result)
    return result


def _fetch_binance_usd_price(symbol: str) -> float | None:
    """Get a public Binance spot price, preferring stablecoin-quoted pairs."""
    clean = re.sub(r"[^A-Za-z0-9]", "", (symbol or "")).upper()
    if not clean:
        return None
    symbols = _binance_trading_symbols()
    for quote in ("USDT", "USDC", "FDUSD"):
        pair = clean + quote
        if pair not in symbols:
            continue
        response = requests.get(
            "https://api.binance.com/api/v3/ticker/price",
            params={"symbol": pair},
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        value = payload.get("price") if isinstance(payload, dict) else None
        if value is not None:
            return float(value)
    return None


def fetch_crypto_price_by_id(coin_id: str) -> float | None:
    """Fetch a USD price from CoinPaprika, falling back to Binance spot markets."""
    now = time.time()
    cached = CRYPTO_PRICE_CACHE.get(str(coin_id))
    if cached and now - cached[0] < CRYPTO_PRICE_TTL:
        return cached[1]
    if str(coin_id).startswith("binance:"):
        price = _fetch_binance_usd_price(str(coin_id).split(":", 1)[1])
        if price is not None:
            CRYPTO_PRICE_CACHE[str(coin_id)] = (now, price)
        return price
    primary_error = None
    try:
        response = requests.get(
            f"https://api.coinpaprika.com/v1/tickers/{coin_id}",
            params={"quotes": "USD"},
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        price = payload.get("quotes", {}).get("USD", {}).get("price") if isinstance(payload, dict) else None
        if price is not None:
            value = float(price)
            CRYPTO_PRICE_CACHE[str(coin_id)] = (now, value)
            return value
    except (requests.RequestException, ValueError, TypeError) as exc:
        primary_error = exc
        print(f"[!] CoinPaprika price unavailable for {coin_id}: {type(exc).__name__}")
    symbol = str(coin_id).split("-", 1)[0]
    try:
        price = _fetch_binance_usd_price(symbol)
        if price is not None:
            CRYPTO_PRICE_CACHE[str(coin_id)] = (now, price)
            return price
    except requests.RequestException as exc:
        print(f"[!] Binance price fallback unavailable for {symbol}: {type(exc).__name__}")
        if primary_error is None:
            raise
    if primary_error and not isinstance(primary_error, requests.HTTPError):
        raise primary_error
    return None


def fetch_pair_price(symbol: str, asset_type: str = "crypto") -> float | None:
    """Backward-compatible price lookup; crypto inputs may be tickers, names, or IDs."""
    try:
        if asset_type == "crypto":
            resolved = resolve_crypto_coin(symbol)
            if resolved.get("status") != "ok":
                return None
            return fetch_crypto_price_by_id(resolved["coin"]["id"])
        symbol_clean = symbol.lower().strip()
    except Exception as e:
        print(f"[!] Price fetch error: {type(e).__name__}: {e}")
    return None

async def auto_claimer_loop(telethon_client, account_label="Account-1"):
    print(f"[+] Autonomous Mini-App Radar started for [{account_label}]")
    await asyncio.sleep(10)
    last_known_state = {}

    while True:
        current_bots = DYNAMIC_CONFIG.get("active_bots", MINING_BOT_USERNAMES)
        for bot_username in current_bots:
            try:
                bot_entity = await telethon_client.get_entity(bot_username)
                await telethon_client.send_message(bot_entity, STATUS_COMMAND)
                await asyncio.sleep(6)

                messages = await telethon_client.get_messages(bot_entity, limit=2)
                for latest_msg in messages:
                    if not latest_msg.message:
                        continue
                    message_text = latest_msg.message.lower()
                    is_ready = any(k in message_text for k in ["ready", "complete", "harvest", "claim available", "limit reached", "balance: 0"])
                    if any(w in message_text for w in ["remaining", "hrs", "mins", "sec"]):
                        is_ready = False

                    if account_label not in MINING_STATUS_STORE:
                        MINING_STATUS_STORE[account_label] = {}
                    MINING_STATUS_STORE[account_label][bot_username] = {
                        "status": "READY TO CLAIM" if is_ready else "MINING IN PROGRESS",
                        "last_response": latest_msg.message,
                        "timestamp": time.time()
                    }

                    if is_ready and last_known_state.get(bot_username) != "ready":
                        alert_msg = (
                            f"🚨 **MINING REWARD READY! [{account_label}]** 🚨\n\n"
                            f"🤖 **Mini-App Bot:** `{bot_username}`\n"
                            f"⚡ Cycle complete! Tap below to open the Mini-App and claim."
                        )
                        keyboard = [[InlineKeyboardButton("🎯 OPEN MINI-APP", url=f"https://t.me/{bot_username.lstrip('@')}")]]
                        me = await telethon_client.get_me()
                        await telethon_client.send_message(me, alert_msg, reply_markup=InlineKeyboardMarkup(keyboard))
                        last_known_state[bot_username] = "ready"
                    elif not is_ready:
                        last_known_state[bot_username] = "active"
                    break
                await asyncio.sleep(5)
            except Exception as e:
                print(f"[-] [{account_label}] Error checking {bot_username}: {e}")

        await asyncio.sleep(DYNAMIC_CONFIG.get("polling_interval", 900))


async def handle_webapp_order(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Forward Mini-App orders, bookings and contact requests to the configured owner."""
    message = update.effective_message
    if not message or not message.web_app_data:
        return
    try:
        payload = json.loads(message.web_app_data.data)
        request_type = str(payload.get("type", "contact_request"))[:50]
        customer = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
        lines = [
            "📩 NEW WEBSITE REQUEST",
            f"Website: {str(payload.get('title', payload.get('store', 'Website')))[:100]}",
            f"Request: {request_type.replace('_', ' ').title()}",
            f"Customer Telegram ID: {update.effective_user.id if update.effective_user else 'Unknown'}",
        ]
        if customer:
            lines.extend([
                f"Name: {str(customer.get('name', 'Not provided'))[:100]}",
                f"Contact: {str(customer.get('contact', 'Not provided'))[:120]}",
                f"Preferred date/details: {str(customer.get('when', 'Not provided'))[:120]}",
                f"Message: {str(customer.get('message', ''))[:500]}",
            ])
        if payload.get("item"):
            lines.append(f"Selected: {str(payload.get('item'))[:150]}")
        order_items = payload.get("items", [])
        if isinstance(order_items, list):
            lines.append("Items:")
            for item in order_items[:50]:
                if isinstance(item, dict):
                    lines.append(f"• {max(1, min(int(item.get('quantity', 1)), 99))} × {str(item.get('name', 'Item'))[:100]} — {str(item.get('price', 'Price on request'))[:50]}")
        sent = False
        for owner_id in TELEGRAM_OWNER_IDS:
            try:
                await context.bot.send_message(chat_id=int(owner_id), text="\n".join(lines))
                sent = True
            except Exception as exc:
                print(f"[!] Could not forward website request to owner {owner_id}: {exc}")
        if sent:
            await message.reply_text("✅ Your request has been sent. The website owner will follow up with you.")
        else:
            await message.reply_text("We couldn't deliver your request right now. Please try again later.")
    except Exception as exc:
        print(f"[!] Invalid Mini-App request: {exc}")
        await message.reply_text("Sorry, we couldn't process that request. Please try again.")


def load_saved_projects() -> list:
    # Supabase is authoritative when configured; local JSON is only a cache/fallback.
    # Never serve stale metadata after a storage outage: a later edit could overwrite
    # newer cloud data with this stale cache.
    if supabase_storage_configured():
        try:
            data = download_projects_index()
            temp_path = PROJECTS_INDEX_PATH + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp_path, PROJECTS_INDEX_PATH)
            return data
        except requests.RequestException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code != 404:
                raise RuntimeError(
                    "The saved website index is temporarily unavailable. Please try again; no cached data was used."
                ) from exc
            # A 404 means the index has not been created yet; local cache is safe to use.
        except Exception as exc:
            raise RuntimeError(
                "The saved website index could not be verified. Please try again; no cached data was used."
            ) from exc
    try:
        with open(PROJECTS_INDEX_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def save_saved_projects(projects: list) -> None:
    # Persist to Supabase first. Local disk is only a cache on Render.
    if supabase_storage_configured():
        upload_projects_index(projects)
    temp_path = PROJECTS_INDEX_PATH + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(projects, f, ensure_ascii=False, indent=2)
    os.replace(temp_path, PROJECTS_INDEX_PATH)

async def tg_edit_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pending = context.user_data.get('pending_site_edit')
    if not pending or not update.message: return
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_telegram_user_allowed(user_id):
        context.user_data.pop('pending_site_edit', None); return
    value = update.message.text.strip(); field = pending.get('field')
    if field == 'title' and value and len(value) <= 100: pass
    elif field == 'desc' and value and len(value) <= 50000: pass
    elif field == 'items':
        items = [x.strip() for x in value.split(',') if x.strip()]
        if not items or len(items) > 200 or any(len(item) > 50000 for item in items):
            await update.message.reply_text('Please provide between 1 and 200 listing names separated by commas.'); return
    elif field == 'images':
        images = [x.strip() for x in value.splitlines() if x.strip()]
        if len(images) == 1 and ',' in images[0]:
            images = [x.strip() for x in images[0].split(',') if x.strip()]
        if not images or len(images) > 3 or any(len(x) > 1000 or urlparse(x).scheme != 'https' or not urlparse(x).hostname or urlparse(x).username or urlparse(x).password for x in images):
            await update.message.reply_text('Send 1 to 3 public HTTPS image links. Put each link on a new line (or separate them with commas).'); return
    elif field in ('headline', 'eyebrow', 'section_title', 'section_subtitle', 'primary_cta', 'secondary_cta', 'about_title', 'about_text') and value and len(value) <= {'headline':180, 'eyebrow':100, 'section_title':100, 'section_subtitle':240, 'primary_cta':40, 'secondary_cta':40, 'about_title':100, 'about_text':50000}[field]: pass
    elif field == 'color' and re.fullmatch(r'#[0-9a-fA-F]{6}', value): pass
    else:
        await update.message.reply_text('That value is invalid or too long. Please try again.'); return
    site_id = pending.get('site_id')
    project = next((p for p in load_saved_projects() if str(p.get('user_id')) == str(user_id) and p.get('site_id') == site_id), None)
    if not project:
        context.user_data.pop('pending_site_edit', None); await update.message.reply_text('Saved Mini-App not found. Start again with /edit.'); return
    data = project.get('build_data')
    if not isinstance(data, dict):
        data = {'type': project.get('type', 'store'), 'title': project.get('title', 'Untitled'), 'desc': 'A better experience starts here.', 'items': []}
        try:
            path = await asyncio.to_thread(ensure_site_file_available, site_id)
            with open(path, 'r', encoding='utf-8') as handle: html_code = handle.read()
            match = re.search(r'const APP = (\{.*?\});', html_code, re.S)
            if match:
                saved = json.loads(match.group(1)); data['items'] = saved.get('items', []); data['images'] = saved.get('images', [])
        except Exception as exc: print(f'[!] Could not load edit data for {site_id}: {exc}')
    if field == 'title': data['title'] = value
    elif field == 'desc': data['desc'] = value
    elif field in ('headline', 'eyebrow', 'section_title', 'section_subtitle', 'primary_cta', 'secondary_cta', 'about_title', 'about_text'): data[field] = value
    elif field == 'items': data['items'] = items
    elif field == 'images': data['images'] = images
    elif field == 'color': data['theme_hex'] = value; data['theme'] = 'custom'
    html_code = render_interactive_webapp(data)
    prune_edit_preview_drafts()
    token = uuid.uuid4().hex
    EDIT_PREVIEW_DRAFTS[token] = {'html': html_code, 'data': data, 'site_id': site_id, 'user_id': int(user_id), 'base_updated_at': project.get('updated_at'), 'saving': False, 'expires_at': time.time() + 900}
    base_url = os.getenv('RENDER_EXTERNAL_URL', 'https://your-app-name.onrender.com').rstrip('/')
    preview_url = f'{base_url}/preview/{token}'
    keyboard = [[InlineKeyboardButton('👀 Open preview', url=preview_url)], [InlineKeyboardButton('✅ Save changes', callback_data=f'editpreview:save:{token}')], [InlineKeyboardButton('Discard changes', callback_data=f'editpreview:discard:{token}')]]
    await update.message.reply_text('Your preview is ready. Open it to review the website. The saved website has not changed yet. This preview expires in 15 minutes.', reply_markup=InlineKeyboardMarkup(keyboard))
    context.user_data.pop('pending_site_edit', None)

async def tg_edit_preview_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id if query and query.from_user else None
    if not await is_telegram_user_allowed(user_id):
        await query.answer('Not authorized.', show_alert=True); return
    parts = query.data.split(':')
    if len(parts) != 3 or parts[1] not in ('save', 'discard'):
        await query.answer('Invalid preview action.', show_alert=True); return
    token = parts[2]; draft = EDIT_PREVIEW_DRAFTS.get(token)
    if not draft or draft.get('expires_at', 0) < time.time():
        EDIT_PREVIEW_DRAFTS.pop(token, None); await query.answer('Preview expired. Please create a new one.', show_alert=True); return
    if str(draft.get('user_id')) != str(user_id):
        await query.answer('Not authorized.', show_alert=True); return
    if draft.get('saving'):
        await query.answer('This preview is already being saved.', show_alert=True); return
    if parts[1] == 'discard':
        EDIT_PREVIEW_DRAFTS.pop(token, None); await query.answer('Changes discarded.')
        await query.edit_message_text('Preview discarded. Your saved website was not changed.'); return
    # Claim the preview synchronously before the first await so two rapid
    # callbacks cannot both pass the saving check and write the same draft.
    draft['saving'] = True
    await query.answer('Saving your changes...')
    project_list = load_saved_projects()
    project = next((p for p in project_list if str(p.get('user_id')) == str(user_id) and p.get('site_id') == draft['site_id']), None)
    if project and project.get('updated_at') != draft.get('base_updated_at'):
        EDIT_PREVIEW_DRAFTS.pop(token, None)
        await query.edit_message_text('This Mini-App changed after the preview was created. Nothing was overwritten. Please create a fresh preview.')
        return
    if not project:
        EDIT_PREVIEW_DRAFTS.pop(token, None); await query.edit_message_text('Saved Mini-App not found. Nothing was changed.'); return
    old_project_list = json.loads(json.dumps(project_list, ensure_ascii=False))
    old_html = None
    remote_html_updated = False
    metadata_updated = False
    try:
        # Capture the current published HTML before changing either durable object.
        old_html = await asyncio.to_thread(download_site_from_supabase, draft['site_id'])
        await asyncio.to_thread(upload_site_to_supabase, draft['site_id'], draft['html'])
        remote_html_updated = True
        project['title'] = str(draft['data'].get('title', 'Untitled'))[:100]
        project['type'] = str(draft['data'].get('type', 'store'))[:30]
        project['build_data'] = draft['data']
        project['updated_at'] = int(time.time())
        # Mark the attempt before persistence: cloud metadata may be written even if
        # the subsequent local-cache write fails inside save_saved_projects().
        metadata_updated = True
        save_saved_projects(project_list)
        await asyncio.to_thread(write_site_file_atomic, draft['site_id'], draft['html'])
        EDIT_PREVIEW_DRAFTS.pop(token, None)
        live_url = os.getenv('RENDER_EXTERNAL_URL', 'https://your-app-name.onrender.com').rstrip('/') + f"/apps/{draft['site_id']}"
        await query.edit_message_text(f"Changes saved successfully. Your existing website URL is unchanged:\\n{live_url}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('Open updated Mini-App', web_app={'url': live_url})], [InlineKeyboardButton('Open in browser', url=live_url)]]))
    except Exception as exc:
        rollback_errors = []
        if remote_html_updated and old_html is not None:
            try:
                await asyncio.to_thread(upload_site_to_supabase, draft['site_id'], old_html)
            except Exception as rollback_exc:
                rollback_errors.append(f"HTML rollback: {type(rollback_exc).__name__}")
        if metadata_updated:
            try:
                save_saved_projects(old_project_list)
            except Exception as rollback_exc:
                rollback_errors.append(f"metadata rollback: {type(rollback_exc).__name__}")
        if old_html is not None:
            try:
                await asyncio.to_thread(write_site_file_atomic, draft['site_id'], old_html)
            except Exception as rollback_exc:
                rollback_errors.append(f"local cache rollback: {type(rollback_exc).__name__}")
        draft['saving'] = False
        print(f"[!] Mini-App preview save failed for {draft['site_id']}: {type(exc).__name__}; rollback issues: {', '.join(rollback_errors) or 'none'}")
        await query.edit_message_text('Could not complete the update. The previous website and project data were restored where possible. You can try saving again from this preview.')

async def tg_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id if query and query.from_user else None
    if not await is_telegram_user_allowed(user_id):
        await query.answer('Not authorized.', show_alert=True); return
    await query.answer()
    parts = query.data.split(':')
    if len(parts) == 2 and parts[0] == 'edit':
        site_id = parts[1]
        if site_id == 'cancel':
            context.user_data.pop('pending_site_edit', None)
            await query.edit_message_text('Editing cancelled.')
            return
        project = next((p for p in load_saved_projects() if str(p.get('user_id')) == str(user_id) and p.get('site_id') == site_id), None)
        if not project:
            await query.edit_message_text('Saved Mini-App not found. Send /edit to refresh the list.'); return
        context.user_data['pending_site_edit'] = {'site_id': site_id, 'title': project.get('title', 'Untitled')}
        keyboard = [[InlineKeyboardButton('Website name', callback_data='editf:title'), InlineKeyboardButton('Description', callback_data='editf:desc')], [InlineKeyboardButton('Hero headline', callback_data='editf:headline'), InlineKeyboardButton('Top label', callback_data='editf:eyebrow')], [InlineKeyboardButton('Main button', callback_data='editf:primary_cta'), InlineKeyboardButton('Second button', callback_data='editf:secondary_cta')], [InlineKeyboardButton('Section heading', callback_data='editf:section_title'), InlineKeyboardButton('Section subtitle', callback_data='editf:section_subtitle')], [InlineKeyboardButton('About heading', callback_data='editf:about_title'), InlineKeyboardButton('About text', callback_data='editf:about_text')], [InlineKeyboardButton('Listings', callback_data='editf:items'), InlineKeyboardButton('Photos / images', callback_data='editf:images')], [InlineKeyboardButton('Theme colour', callback_data='editf:color')]]
        await query.edit_message_text(f"What would you like to update in {project.get('title', 'Untitled')}?", reply_markup=InlineKeyboardMarkup(keyboard)); return
    if len(parts) == 2 and parts[0] == 'editf':
        pending = context.user_data.get('pending_site_edit')
        if not pending:
            await query.edit_message_text('Please start again with /edit.'); return
        field = parts[1]
        if field not in ('title', 'desc', 'items', 'color', 'headline', 'eyebrow', 'section_title', 'section_subtitle', 'images', 'primary_cta', 'secondary_cta', 'about_title', 'about_text'):
            await query.edit_message_text('Invalid edit option.'); return
        pending['field'] = field
        prompts = {'title':'Send the new website name (max 100 characters).', 'desc':'Send the new description (max 50,000 characters). (For longer text, send a .txt file.)', 'headline':'Send the new hero headline (max 180 characters).', 'eyebrow':'Send the new small top label (max 100 characters).', 'section_title':'Send the new section heading (max 100 characters).', 'section_subtitle':'Send the new section subtitle (max 240 characters).', 'primary_cta':'Send the text for the main hero button (max 40 characters).', 'secondary_cta':'Send the text for the second hero button (max 40 characters).', 'about_title':'Send the heading for the About section (max 100 characters).', 'about_text':'Send the About section text (max 50,000 characters). (For longer text, send a .txt file.)', 'items':'Send the complete listing names, separated by commas (1–200 items).', 'images':'Send 1 to 3 public HTTPS image links. Put each link on a new line (or separate them with commas). These will replace the current website photos.', 'color':'Send a HEX colour, for example #16A34A.'}
        await query.edit_message_text(prompts[field] + '\n\nSend /cancel to stop.')

async def tg_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_telegram_user_allowed(user_id):
        await update.effective_message.reply_text("This command is available to the bot owner only.")
        return
    args = list(context.args or [])
    if args == ["edit"]:
        args = []
    projects = [p for p in load_saved_projects() if str(p.get('user_id')) == str(user_id)]
    if not args:
        if not projects:
            await update.message.reply_text('You have no saved Mini-Apps yet. Create one with /build.')
            return
        visible = projects[-20:]
        keyboard = [[InlineKeyboardButton(str(p.get('title', 'Untitled'))[:55], callback_data=f"edit:{p.get('site_id')}")] for p in reversed(visible)]
        keyboard.append([InlineKeyboardButton('Cancel', callback_data='edit:cancel')])
        await update.message.reply_text('Select the saved Mini-App you want to update:', reply_markup=InlineKeyboardMarkup(keyboard))
        return
    if len(args) < 3:
        await update.message.reply_text('Usage: /edit SITE_ID title New name (or desc, items, color). Use /edit to see your saved app IDs.')
        return
    site_id = args[0]
    if not re.fullmatch(r'app_[A-Za-z0-9_-]{1,100}', site_id):
        await update.message.reply_text('That Mini-App ID is invalid. Use /edit to see your saved app IDs.')
        return
    project = next((p for p in projects if p.get('site_id') == site_id), None)
    if not project:
        await update.message.reply_text('That saved Mini-App was not found in your account.')
        return
    field = args[1].lower(); value = ' '.join(args[2:]).strip()
    data = project.get('build_data')
    if not isinstance(data, dict):
        data = {'type': project.get('type', 'store'), 'title': project.get('title', 'Untitled'), 'desc': 'A better experience starts here.', 'items': []}
        try:
            file_path = await asyncio.to_thread(ensure_site_file_available, site_id)
            with open(file_path, 'r', encoding='utf-8') as handle: html_code = handle.read()
            match = re.search(r'const APP = (\{.*?\});', html_code, re.S)
            if match:
                saved = json.loads(match.group(1)); data['items'] = saved.get('items', []); data['images'] = saved.get('images', [])
        except Exception as exc:
            print(f'[!] Could not load edit data for {site_id}: {exc}')
    if field == 'title' and value and len(value) <= 100:
        data['title'] = value
    elif field in ('desc', 'description') and value and len(value) <= 50000:
        data['desc'] = value
    elif field == 'items':
        values = [part.strip() for part in value.split(',') if part.strip()]
        if not values or len(values) > 200 or any(len(item) > 50000 for item in values):
            await update.message.reply_text('Provide between 1 and 200 listing names, separated by commas.')
            return
        data['items'] = values
    elif field in ('color', 'theme') and re.fullmatch(r'#[0-9a-fA-F]{6}', value):
        data['theme_hex'] = value; data['theme'] = 'custom'
    else:
        await update.message.reply_text('Invalid update. Use title (max 100 chars), desc (max 50,000 chars), items (comma-separated) or color (#RRGGBB).')
        return
    status = await update.message.reply_text('Updating your existing Mini-App...')
    try:
        html_code = render_interactive_webapp(data)
        await asyncio.to_thread(upload_site_to_supabase, site_id, html_code)
        await asyncio.to_thread(write_site_file_atomic, site_id, html_code)
        project['title'] = str(data.get('title', 'Untitled'))[:100]; project['type'] = str(data.get('type', 'store'))[:30]
        project['build_data'] = data; project['updated_at'] = int(time.time())
        save_saved_projects(projects)
        live_url = os.getenv('RENDER_EXTERNAL_URL', 'https://your-app-name.onrender.com').rstrip('/') + f'/apps/{site_id}'
        await status.edit_text(f"Updated successfully! Your existing website link is unchanged:\n{live_url}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('Open updated Mini-App', web_app={'url': live_url})], [InlineKeyboardButton('Open in browser', url=live_url)]]))
    except Exception as exc:
        print(f'[!] Mini-App update failed for {site_id}: {exc}')
        await status.edit_text('Update failed. The previous saved website has been kept.')

async def tg_myapps(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_telegram_user_allowed(user_id):
        await update.effective_message.reply_text("This command is available to the bot owner only.")
        return
    projects = [p for p in load_saved_projects() if str(p.get('user_id')) == str(user_id)]
    if not projects:
        await update.message.reply_text('No saved Mini-Apps found yet. Use /build to create one.'); return
    keyboard = []
    for project in reversed(projects[-30:]):
        site_id = re.sub(r'[^a-zA-Z0-9_-]', '', str(project.get('site_id', '')))
        if not site_id: continue
        title = str(project.get('title', 'Untitled'))[:42]
        kind = str(project.get('type', 'app')).title()[:18]
        keyboard.append([InlineKeyboardButton(f'🌐 {title} · {kind}', callback_data=f'appdash:open:{site_id}')])
        keyboard.append([InlineKeyboardButton('✏️ Edit', callback_data=f'appdash:edit:{site_id}'), InlineKeyboardButton('🗑 Delete', callback_data=f'appdash:confirm:{site_id}')])
    await update.message.reply_text('📚 Your Mini-App dashboard\nChoose a website to open, edit, or delete:', reply_markup=InlineKeyboardMarkup(keyboard))

async def tg_app_dashboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id if update.effective_user else None
    if not await is_telegram_user_allowed(user_id):
        await query.answer('Not authorized.', show_alert=True); return
    await query.answer()
    parts = (query.data or '').split(':')
    if len(parts) != 3: return
    action, site_id = parts[1], parts[2]
    if action == 'cancel':
        await query.edit_message_text('Deletion cancelled. Send /myapps to return.'); return
    projects = load_saved_projects()
    project = next((p for p in projects if str(p.get('user_id')) == str(user_id) and p.get('site_id') == site_id), None)
    if not re.fullmatch(r'app_[A-Za-z0-9_-]{1,100}', site_id) or not project:
        await query.edit_message_text('Mini-App not found. Send /myapps to refresh.'); return
    if action == 'open':
        base = os.getenv('RENDER_EXTERNAL_URL', 'https://your-app-name.onrender.com').rstrip('/')
        url = f'{base}/apps/{site_id}'
        await query.edit_message_text(f"{str(project.get('title', 'Untitled'))[:100]}\n{url}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('Open Mini-App', web_app={'url': url})], [InlineKeyboardButton('Open in browser', url=url)]])); return
    if action == 'edit':
        context.user_data['pending_site_edit'] = {'site_id': site_id, 'title': project.get('title', 'Untitled')}
        keyboard = [[InlineKeyboardButton('Website name', callback_data='editf:title'), InlineKeyboardButton('Description', callback_data='editf:desc')], [InlineKeyboardButton('Hero headline', callback_data='editf:headline'), InlineKeyboardButton('Top label', callback_data='editf:eyebrow')], [InlineKeyboardButton('Main button', callback_data='editf:primary_cta'), InlineKeyboardButton('Second button', callback_data='editf:secondary_cta')], [InlineKeyboardButton('Section heading', callback_data='editf:section_title'), InlineKeyboardButton('Section subtitle', callback_data='editf:section_subtitle')], [InlineKeyboardButton('About heading', callback_data='editf:about_title'), InlineKeyboardButton('About text', callback_data='editf:about_text')], [InlineKeyboardButton('Listings', callback_data='editf:items'), InlineKeyboardButton('Photos / images', callback_data='editf:images')], [InlineKeyboardButton('Theme colour', callback_data='editf:color')]]
        await query.edit_message_text('Choose what to update:', reply_markup=InlineKeyboardMarkup(keyboard)); return
    if action == 'confirm':
        buttons = [[InlineKeyboardButton('Yes, delete permanently', callback_data=f'appdash:delete:{site_id}'), InlineKeyboardButton('Cancel', callback_data=f'appdash:cancel:{site_id}')]]
        await query.edit_message_text('Delete this Mini-App permanently? This cannot be undone.', reply_markup=InlineKeyboardMarkup(buttons)); return
    if action == 'delete':
        try:
            if supabase_storage_configured(): await asyncio.to_thread(supabase_storage_request, 'DELETE', f'sites/{site_id}.html')
            projects = [p for p in projects if not (str(p.get('user_id')) == str(user_id) and p.get('site_id') == site_id)]
            await asyncio.to_thread(save_saved_projects, projects)
            local = os.path.join(GENERATED_SITES_DIR, f'{site_id}.html')
            if os.path.exists(local): os.remove(local)
            await query.edit_message_text('Mini-App deleted. Send /myapps to refresh.')
        except Exception as exc:
            print(f'[!] Could not delete Mini-App {site_id}: {exc}')
            await query.edit_message_text('Deletion failed. Your saved Mini-App has been kept.')

async def build_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("The Mini-App Builder is available to the bot owner only.")
        return ConversationHandler.END

    context.user_data["build_data"] = {}
    context.user_data.pop("website_details_intake_done", None)
    context.user_data.pop("website_original_prompt", None)
    type_options = [
        ("🛍 Online Store", "store"), ("📅 Booking & Services", "booking"),
        ("🌐 Portfolio", "portfolio"), ("🏢 Business / Agency", "agency"),
        ("🍽 Restaurant", "restaurant"), ("🏠 Real Estate", "real_estate"),
        ("🎓 Education", "education"), ("🎟 Events", "events"),
        ("💻 SaaS / Web App", "saas"), ("💪 Fitness / Wellness", "fitness"),
        ("📰 Blog / Magazine", "blog"), ("📈 Crypto", "crypto"),
    ]
    keyboard = [
        [InlineKeyboardButton(label, callback_data=f"builder:type:{kind}") for label, kind in type_options[index:index + 2]]
        for index in range(0, len(type_options), 2)
    ]
    keyboard.extend([
        [InlineKeyboardButton("✨ Create something custom", callback_data="builder:type:custom")],
        [InlineKeyboardButton("📋 Paste a website prompt", callback_data="builder:type:prompt")],
    ])
    await update.effective_message.reply_text(
        "✦ **WEBSITE STUDIO**\\n\\n"
        "Let's create a complete digital experience. First, choose the kind of website you want. "
        "Your design system, backgrounds, logo and page layouts will be applied across the entire website.\\n\\n"
        "You can also paste a prompt prepared in ChatGPT, Claude, Gemini or another tool.\\n"
        "_Owner workspace · Send /cancel at any time._",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )
    return STEP_TYPE

async def _process_website_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, prompt: str):
    prompt = (prompt or "").strip()
    if len(prompt) < 20 or len(prompt) > 50000:
        await update.effective_message.reply_text("Please provide a website prompt between 20 and 50,000 characters. Telegram limits a single message to about 4,096 characters; attach a .txt or .md file for longer prompts.")
        return STEP_PROMPT
    status = await update.effective_message.reply_text("🧠 Reading your prompt and preparing the website plan...")
    try:
        build_data = await asyncio.to_thread(parse_website_prompt, prompt)
    except Exception as exc:
        print(f"[!] Website prompt parsing failed: {type(exc).__name__}")
        await status.edit_text(
            "I couldn't interpret that prompt. Please check that Gemini is configured, then try again or use the guided builder."
        )
        return STEP_PROMPT
    context.user_data["build_data"] = build_data
    if not context.user_data.get("website_details_intake_done"):
        context.user_data["website_original_prompt"] = prompt
        await status.edit_text("I’ve mapped the website structure. Before the final review, I need your real About and Contact details so I don’t make anything up.")
        await update.effective_message.reply_text(
            "📝 A few details from you\n\n"
            "What should the About section say? Share your story, what you do, your mission, experience or background.\n\n"
            "What public contact details should appear? Share any you want displayed: email, phone/WhatsApp, office address and social links.\n\n"
            "Reply naturally in one message. Type skip for anything you don’t want included. I won’t invent missing details.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return STEP_PROMPT_DETAILS
    items = build_data.get("items", [])
    if isinstance(items, str):
        item_summary = items or "Not specified"
    else:
        item_summary = ", ".join(items[:12]) if items else "Not specified"
    if len(item_summary) > 500:
        item_summary = item_summary[:497] + "..."
    def preview_lines(label, values, limit=8):
        if not values:
            return f"{label}: To be provided / decided during refinement"
        if isinstance(values[0], dict):
            rendered = []
            for entry in values[:limit]:
                name = str(entry.get("name", "Untitled"))[:70]
                purpose = str(entry.get("purpose") or entry.get("details") or "").strip()[:110]
                rendered.append(f"• {name}" + (f" — {purpose}" if purpose else ""))
        else:
            rendered = [f"• {str(value)[:150]}" for value in values[:limit]]
        suffix = f"\n• +{len(values) - limit} more" if len(values) > limit else ""
        return label + ":\n" + "\n".join(rendered) + suffix

    page_lines = preview_lines("Pages", build_data.get("pages", []), 10)
    feature_lines = preview_lines("Features", build_data.get("features", []), 12)
    asset_lines = preview_lines("Uploads needed", build_data.get("assets_needed", []), 8)
    content_lines = preview_lines("Content to prepare", build_data.get("content_requirements", []), 8)
    flow_lines = preview_lines("User journeys", build_data.get("user_flows", []), 5)
    interaction_records = build_data.get("interaction_map", [])
    interaction_lines = "Interaction plan: To be confirmed during implementation"
    if interaction_records:
        interaction_lines = "Interaction plan:\\n" + "\\n".join(
            f"• {str(item.get('element') or 'Control')[:70]} — "
            f"{str(item.get('action') or 'Action to define')[:100]} "
            f"[{str(item.get('status') or 'review')[:30]}]"
            for item in interaction_records[:8]
        )
    setup_records = build_data.get("setup_requirements", [])
    setup_lines = "External setup: None identified at blueprint stage"
    if setup_records:
        setup_lines = "What I need from you / external setup:\\n" + "\\n".join(
            f"• {str(item.get('needed') or 'Setup detail')[:100]} — "
            f"{str(item.get('feature') or 'Feature')[:70]}. "
            f"Why: {str(item.get('reason') or 'Required for implementation')[:110]}. "
            f"How: {str(item.get('how_to_provide') or 'Details to be confirmed')[:110]}. "
            f"Can continue: {str(item.get('can_continue_without') or 'To be assessed')[:90]}"
            for item in setup_records[:6]
        )
    summary = (
        "🧠 WEBSITE BLUEPRINT — REVIEW BEFORE BUILDING\n\n"
        f"Name: {build_data['title']}\n"
        f"Website type: {build_data.get('custom_type') if build_data['type'] == 'custom' else build_data['type'].replace('_', ' ').title()}\n"
        f"Purpose: {build_data.get('primary_goal') or build_data['desc']}\n"
        f"Target audience: {build_data.get('audience') or 'Not specified'}\n\n"
        f"{page_lines}\n\n{feature_lines}\n\n"
        f"{flow_lines}\\n\\n{interaction_lines}\\n\\n{setup_lines}\\n\\n{content_lines}\\n\\n{asset_lines}\\n\\n"
        f"Items / offerings: {item_summary}\n"
        f"Design: {build_data['design_style'].title()} — {build_data.get('design_direction') or 'AI-selected direction'}\n"
        f"Theme: {build_data['theme']}\n\n"
        "Review the proposed structure and functionality. If anything is missing or wrong, paste a revised prompt. "
        "The blueprint is saved with this project and will guide generation."
    )
    keyboard = [
        ["🚀 Generate website"],
        ["📋 Paste a revised prompt", "🧭 Use guided builder"],
        ["❌ Cancel"],
    ]
    await status.edit_text(summary)
    await update.effective_message.reply_text(
        "Choose what you want to do next:",
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True),
    )
    return STEP_PROMPT_REVIEW


async def build_step_prompt_details(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("The prompt-based Website Builder is available to the bot owner only.")
        return ConversationHandler.END
    owner_notes = (update.effective_message.text or "").strip()
    if not owner_notes:
        await update.effective_message.reply_text("Please share the details or type skip.")
        return STEP_PROMPT_DETAILS
    original_prompt = context.user_data.get("website_original_prompt", "")
    context.user_data["website_details_intake_done"] = True
    if owner_notes.casefold() in {"skip", "skip both", "none", "no"}:
        return await _process_website_prompt(update, context, original_prompt)
    combined_prompt = (
        original_prompt
        + "\\n\\nOWNER-PROVIDED WEBSITE CONTENT (use only these facts; do not invent anything):\\n"
        + owner_notes
    )
    return await _process_website_prompt(update, context, combined_prompt)


async def build_step_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("The prompt-based Website Builder is available to the bot owner only.")
        return ConversationHandler.END
    return await _process_website_prompt(update, context, update.message.text or "")


async def build_step_prompt_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("The prompt-based Website Builder is available to the bot owner only.")
        return ConversationHandler.END
    document = update.message.document
    filename = (document.file_name or "").lower()
    if not filename.endswith((".txt", ".md")):
        await update.effective_message.reply_text("Please attach your long prompt as a .txt or .md text file.")
        return STEP_PROMPT
    if document.file_size and document.file_size > 75000:
        await update.effective_message.reply_text("That file is too large. Please keep it under 75 KB so the decoded text stays within 50,000 characters.")
        return STEP_PROMPT
    try:
        telegram_file = await document.get_file()
        content = await telegram_file.download_as_bytearray()
        prompt = bytes(content).decode("utf-8")
    except (UnicodeDecodeError, Exception) as exc:
        await update.effective_message.reply_text("I couldn't read that text file. Please save it as UTF-8 .txt or .md and try again.")
        return STEP_PROMPT
    return await _process_website_prompt(update, context, prompt)


async def build_step_prompt_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("The prompt-based Website Builder is available to the bot owner only.")
        return ConversationHandler.END
    choice = (update.message.text or "").strip()
    if choice == "🚀 Generate website":
        build_data = context.user_data.get("build_data")
        if not isinstance(build_data, dict) or not build_data.get("title") or not build_data.get("desc"):
            await update.message.reply_text("Your website plan is missing required details. Please paste the prompt again.")
            return STEP_PROMPT
        context.user_data["awaiting_asset_kind"] = "logo"
        await update.message.reply_text(
            "🖼️ Before building, upload your logo, generate one with AI, or skip it.",
            reply_markup=ReplyKeyboardMarkup([["📤 Upload logo"], ["✨ Generate AI logo", "Skip logo"]], resize_keyboard=True, one_time_keyboard=True),
        )
        return STEP_ASSETS
    if choice == "📋 Paste a revised prompt":
        context.user_data["build_data"] = {}
        context.user_data.pop("website_details_intake_done", None)
        context.user_data.pop("website_original_prompt", None)
        await update.message.reply_text(
            "Paste your revised website prompt (20–50,000 characters), or attach a .txt/.md file:",
            reply_markup=ReplyKeyboardRemove(),
        )
        return STEP_PROMPT
    if choice == "🧭 Use guided builder":
        return await build_start(update, context)
    if choice == "❌ Cancel":
        return await build_cancel(update, context)
    await update.message.reply_text(
        "Please choose Generate website, Paste a revised prompt, Use guided builder, or Cancel."
    )
    return STEP_PROMPT_REVIEW


async def build_step_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        raw_choice = (update.callback_query.data or "").rsplit(":", 1)[-1]
        choice_labels = {
            "store": "🛍 Online Store", "booking": "📅 Booking & Services",
            "portfolio": "🌐 Portfolio", "agency": "🏢 Business / Agency",
            "restaurant": "🍽 Restaurant", "real_estate": "🏠 Real Estate",
            "education": "🎓 Education", "events": "🎟 Events",
            "saas": "💻 SaaS / Web App", "fitness": "💪 Fitness / Wellness",
            "blog": "📰 Blog / Magazine", "crypto": "📈 Crypto",
            "custom": "✨ Custom Website", "prompt": "📋 Paste a Website Prompt",
        }
        chosen = choice_labels.get(raw_choice, "")
        await update.callback_query.edit_message_text(f"Selected: {chosen}. Let's configure your website.")
    else:
        chosen = (update.effective_message.text or "").strip()
    if chosen == "📋 Paste a Website Prompt":
        await update.effective_message.reply_text(
            "📋 Paste your complete website prompt here. It can come from ChatGPT, Claude, Gemini, or anywhere else.\n\n"
            "I’ll turn it into a website plan for you to review before building.\n"
            "Please keep it between 20 and 50,000 characters. Telegram limits one message to about 4,096 characters, so attach a .txt or .md file for longer prompts. Send /cancel to stop.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return STEP_PROMPT
    if not chosen or len(chosen) > 80:
        await update.effective_message.reply_text("Please enter a website category or idea using no more than 80 characters.")
        return STEP_TYPE
    if context.user_data.get("awaiting_custom_type"):
        context.user_data["build_data"]["type"] = "custom"
        context.user_data["build_data"]["custom_type"] = chosen[:80]
        context.user_data["awaiting_custom_type"] = False
        app_type = "custom"
    else:
        text = chosen.lower()
        mapping = [
            ("store", ("store", "commerce", "shop")),
            ("crypto", ("crypto", "staking")),
            ("booking", ("booking",)),
            ("portfolio", ("portfolio",)),
            ("agency", ("agency", "business")),
            ("restaurant", ("restaurant", "food")),
            ("real_estate", ("real estate", "property")),
            ("education", ("education", "course")),
            ("events", ("event", "ticket")),
            ("saas", ("saas", "web app")),
            ("fitness", ("fitness", "wellness")),
            ("blog", ("blog", "magazine")),
        ]
        app_type = next((kind for kind, words in mapping if any(word in text for word in words)), None)
        if "custom" in text:
            context.user_data["awaiting_custom_type"] = True
            await update.effective_message.reply_text("Describe your website idea (for example: travel platform, online community, job board, NGO, marketplace):", reply_markup=ReplyKeyboardRemove())
            return STEP_TYPE
        if not app_type:
            app_type = "custom"
            context.user_data["build_data"]["custom_type"] = chosen[:80]
        context.user_data["build_data"]["type"] = app_type

    title_labels = {"store":"Store Name","crypto":"Crypto Platform Name","booking":"Booking Business Name","portfolio":"Portfolio Name"}
    label = title_labels.get(app_type, (context.user_data["build_data"].get("custom_type") or app_type.replace("_"," ").title()) + " Name")
    title_options = {
        "store":["Gemi Wears Store","Urban Threads","The Style House","Everyday Finds"],
        "crypto":["Alpha Vault","NovaChain","CoinSphere","Digital Asset Hub"],
        "booking":["Luxe Appointment Studio","Prime Appointments","QuickBook Studio","The Booking Desk"],
        "portfolio":["Creative Studio","The Workfolio","Pixel & Proof","My Professional Profile"],
        "agency":["Northstar Creative","Mosaic Media House","The Growth Studio","Brightline Agency"],
        "restaurant":["Savor & Co.","The Olive Table","Ember Kitchen","Fork & Flame"],
        "real_estate":["Haven Properties","KeyStone Realty","UrbanNest Homes","The Property Collective"],
        "education":["BrightPath Academy","SkillSpring","The Learning Hub","NextStep Institute"],
        "events":["Gather & Glow","The Event Edit","Moments Collective","Elevate Experiences"],
        "saas":["Orbit Workspace","FlowPilot","Nexa Suite","Workwise"],
        "fitness":["Pulse Fitness Studio","Form & Function","Peak Performance Club","Stronger Everyday"],
        "blog":["The Daily Edit","Open Notebook","The Perspective Journal","Modern Dispatch"],
        "custom":["The Foundry","Northstar Studio","Mosaic Collective","Goodroot"],
    }
    title_values = title_options.get(app_type, title_options["custom"])
    context.user_data["title_option_values"] = title_values
    keyboard = [
        [InlineKeyboardButton(name, callback_data=f"builder:title:{index}")]
        for index, name in enumerate(title_values)
    ]
    keyboard.append([InlineKeyboardButton("✍️ Enter my own name", callback_data="builder:title:custom")])
    await update.effective_message.reply_text(
        f"✏️ **Step 2 of 7: {label}**\n\nChoose a name direction or enter your own:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
    )
    return STEP_TITLE
DESC_OPTIONS = {
    "store": [
        "Premium products made for everyday style.",
        "Discover quality products at great prices.",
        "Your destination for unique finds and everyday essentials.",
        "A carefully curated collection, made for you.",
        "Shop the latest trends and timeless favourites.",
        "Quality, value and style come together here.",
        "Find products that fit your lifestyle.",
        "Thoughtful choices. Great products. Better shopping.",
        "Explore our collection and discover something special.",
        "Everything you need, all in one place."
    ],
    "crypto": [
        "Explore digital assets and staking opportunities in one place.",
        "Discover and track a wide range of cryptocurrencies.",
        "Your hub for digital assets, portfolio insights and crypto tools.",
        "Stay informed and explore the evolving world of digital finance.",
        "A smarter starting point for your crypto journey.",
        "Explore market opportunities across the digital asset space.",
        "Discover crypto projects and keep your portfolio in view.",
        "Your gateway to cryptocurrency information and insights.",
        "Navigate digital assets with useful tools and clear information.",
        "Explore the possibilities of blockchain and digital currencies."
    ],
    "booking": [
        "Book trusted services quickly and conveniently.",
        "Simple online booking for services that fit your schedule.",
        "Quality services, easy scheduling and a smooth experience.",
        "Making it easier to plan, book and enjoy your appointments.",
        "Reliable service, convenient booking and personal attention.",
        "Find the right service and request an appointment with ease.",
        "Your time matters. Booking your next appointment should be simple.",
        "Professional services, organised around your schedule.",
        "A convenient way to connect with the services you need.",
        "Book with confidence and let us take care of the details."
    ],
    "portfolio": [
        "A showcase of my skills, projects and professional journey.",
        "Building thoughtful solutions through creativity and technology.",
        "Explore my work, experience and the value I bring.",
        "Creative thinking and practical skills, brought together.",
        "Selected projects that reflect my passion and expertise.",
        "Turning ideas into meaningful work and measurable results.",
        "A closer look at what I do and how I approach every project.",
        "Driven by curiosity, creativity and continuous improvement.",
        "Explore the experience, skills and projects behind my work.",
        "Thoughtful work. Real skills. A commitment to doing better."
    ],
    "agency": [
        "We help ambitious brands turn ideas into meaningful results.",
        "Creative strategy, thoughtful design and digital solutions.",
        "Helping businesses grow through ideas that make an impact.",
        "Your partner for creative thinking and smarter brand growth.",
        "We build digital experiences that move businesses forward.",
        "Strategy and creativity working together for your brand.",
        "Practical solutions for brands ready for their next chapter.",
        "From bold ideas to clear execution, we help make it happen.",
        "Helping businesses connect with people and stand out.",
        "Creative solutions shaped around your business goals."
    ],
    "restaurant": [
        "Freshly prepared favourites, made for good moments.",
        "Discover our menu and enjoy something delicious.",
        "Good food, warm hospitality and moments worth sharing.",
        "Bringing flavour and freshness to every table.",
        "Your next favourite meal is waiting to be discovered.",
        "Made with care, served with love and enjoyed together.",
        "A welcoming place for great food and memorable experiences.",
        "Explore delicious choices for every craving.",
        "Quality ingredients and satisfying flavours, every day.",
        "Come hungry. Leave happy."
    ],
    "real_estate": [
        "Find spaces that fit your lifestyle and goals.",
        "Explore properties and arrange a viewing with our team.",
        "Helping you find the right place to call home.",
        "Discover property opportunities with confidence.",
        "Your next home or investment starts with the right choice.",
        "Connecting people with spaces and opportunities.",
        "Explore homes, land and commercial spaces in one place.",
        "Making your property search clearer and easier.",
        "Find a space that feels right for your next chapter.",
        "Property solutions shaped around your needs."
    ],
    "education": [
        "Practical learning for your next big step.",
        "Build useful skills with flexible learning experiences.",
        "Learn with purpose and prepare for new opportunities.",
        "Knowledge and practical skills for a changing world.",
        "Take the next step in your personal and professional growth.",
        "Learn at your pace and put new skills into practice.",
        "Learning experiences designed to help you move forward.",
        "Unlock your potential through accessible education.",
        "Build confidence, develop skills and achieve more.",
        "Your journey to new knowledge and opportunities starts here."
    ],
    "events": [
        "Discover experiences, connect with people and make memories.",
        "Find your next event and reserve your interest.",
        "Bringing people together for moments that matter.",
        "Discover what's happening and be part of the experience.",
        "Great experiences start with being in the right place.",
        "Connect, celebrate and create memories with us.",
        "Your place for exciting events and shared experiences.",
        "Find events that inspire, entertain and bring people together.",
        "Make room for new connections and unforgettable moments.",
        "Be there when something memorable happens."
    ],
    "saas": [
        "Simple digital tools designed to help you work smarter.",
        "Explore features built around your workflow.",
        "A better way to organise work and move ideas forward.",
        "Powerful tools that make everyday tasks easier.",
        "Helping teams save time and get more done.",
        "Bring your workflow, tools and team into one place.",
        "Less busywork. More focus on what matters.",
        "Flexible technology designed for the way you work.",
        "Make your processes simpler, clearer and more productive.",
        "Smart digital solutions for modern teams and businesses."
    ],
    "fitness": [
        "Personalised support for a stronger, healthier routine.",
        "Find a plan that fits your goals and lifestyle.",
        "Build strength, improve your wellbeing and keep moving.",
        "Helping you make progress, one step at a time.",
        "Training and support to help you become your strongest self.",
        "Move with purpose and build habits that last.",
        "Your fitness journey, supported every step of the way.",
        "Feel stronger, move better and stay consistent.",
        "Practical fitness support for real-life goals.",
        "Start where you are. Keep improving. Feel the difference."
    ],
    "blog": [
        "Ideas, stories and perspectives worth your time.",
        "Explore fresh insights across topics that matter.",
        "Curious minds, thoughtful stories and useful perspectives.",
        "A place for ideas, conversations and discoveries.",
        "Fresh perspectives on the things shaping our world.",
        "Stories that inform, inspire and make you think.",
        "Explore conversations and insights worth sharing.",
        "Your regular dose of ideas, knowledge and inspiration.",
        "Thoughtful content for curious readers.",
        "Discover new viewpoints and stay in the conversation."
    ],
    "custom": [
        "A digital experience designed around your idea.",
        "Tell your story and help visitors take the next step.",
        "A clear online home for your brand, project or community.",
        "Built to introduce your idea and connect with your audience.",
        "Bring your vision online with a website made for your goals.",
        "A welcoming space to showcase what makes your idea unique.",
        "Share what you do, what you offer and why it matters.",
        "A digital platform shaped around your needs.",
        "Make it easy for people to discover and connect with you.",
        "Your idea deserves a clear and engaging online presence."
    ]
}

ITEM_OPTIONS = {
    "store":["T-Shirts","Hoodies","Sneakers","Accessories","Bags","Jeans","Watches","Beauty","Home essentials","New arrivals"],
    "booking":["Consultation","Personal Appointment","Premium Package","Home Service","Express Service","Follow-up Session","Virtual Session","Group Session"],
    "portfolio":["Graphic Design","Web Development","Data Analytics","Video Editing","UI / UX Design","Project Highlights","Brand Strategy","Photography"],
    "agency":["Brand Identity","Website Design","Social Media","Digital Marketing","Consulting","Content Production"],
    "restaurant":["Starters","Main Dishes","Specials","Drinks","Desserts","Family Combos"],
    "real_estate":["Apartments","Houses","Land","Commercial Property","Short-let","Property Management"],
    "education":["Beginner Course","Professional Course","Live Classes","Mentorship","Study Materials","Certification"],
    "events":["Conference","Workshop","Networking","Concert","VIP Access","General Admission"],
    "saas":["Dashboard","Analytics","Team Workspace","Automation","Integrations","Premium Plan"],
    "fitness":["Personal Training","Group Classes","Nutrition Coaching","Fitness Assessment","Online Coaching"],
    "blog":["Featured Stories","Technology","Business","Lifestyle","Interviews","Guides"],
    "custom":["Our Services","What We Offer","Featured Work","Why Choose Us","About Us","Contact"]
}

def item_selection_keyboard(context):
    app_type = context.user_data.get("build_data", {}).get("type", "store")
    options = context.user_data.get("item_option_values", ITEM_OPTIONS.get(app_type, []))
    selected = set(context.user_data.get("item_selected", []))
    keyboard = []
    for index in range(0, len(options), 2):
        row = []
        for option_index in range(index, min(index + 2, len(options))):
            option = options[option_index]
            mark = "☑️" if option in selected else "＋"
            row.append(InlineKeyboardButton(f"{mark} {option}", callback_data=f"bi:toggle:{option_index}"))
        keyboard.append(row)
    keyboard.append([
        InlineKeyboardButton("✍️ Add my own", callback_data="bi:custom"),
        InlineKeyboardButton(f"✅ Done selecting ({len(selected)})", callback_data="bi:done"),
    ])
    return InlineKeyboardMarkup(keyboard)

async def build_item_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action = query.data or ""
    if action == "bi:custom":
        await query.answer()
        context.user_data["awaiting_custom_item"] = True
        prompt = "Add the entries you want to add. Separate multiple entries with commas."
        await query.message.reply_text(prompt)
        return STEP_ITEMS
    if action == "bi:done":
        selected = context.user_data.get("item_selected", [])
        if not selected:
            await query.answer("Please select at least one option first.", show_alert=True)
            return STEP_ITEMS
        app_type = context.user_data.get("build_data", {}).get("type", "store")
        if app_type in {"booking", "agency", "fitness"}:
            context.user_data["build_data"]["services"] = selected.copy()
            context.user_data["build_data"].pop("items", None)
        else:
            context.user_data["build_data"]["items"] = ", ".join(selected) if app_type == "store" else selected
        await query.answer("Your selections are saved.")
        await query.edit_message_text("✅ Selection complete: " + ", ".join(selected[:12]))
        await query.message.reply_text("🎨 Step 5: Choose a colour or type the name of your own colour.", reply_markup=theme_keyboard())
        return STEP_THEME

    if action.startswith("bi:toggle:") or action.startswith("bi:"):
        try:
            index = int(action.rsplit(":", 1)[1])
            options = context.user_data.get("item_option_values", [])
            if not 0 <= index < len(options):
                await query.answer("That option is no longer available. Please restart this step.", show_alert=True)
                return STEP_ITEMS
            value = options[index]
        except (ValueError, IndexError):
            await query.answer("Please choose one of the displayed options.", show_alert=True)
            return STEP_ITEMS

        selected = context.user_data.setdefault("item_selected", [])
        if value in selected:
            selected.remove(value)
            response = f"Removed {value}"
        else:
            selected.append(value)
            response = f"Selected {value}"
        await query.answer(response)
        await query.edit_message_reply_markup(reply_markup=item_selection_keyboard(context))
        return STEP_ITEMS

    await query.answer()
    return STEP_ITEMS


def resolve_colour_name(value: str) -> str | None:
    """Convert a plain-language colour name into a safe CSS hex value."""
    name = " ".join(str(value or "").strip().lower().split())
    aliases = {
        "electric purple": "#BF00FF", "neon purple": "#BF00FF",
        "wine": "#722F37", "wine red": "#722F37", "burgundy": "#800020",
        "maroon": "#800000", "royal blue": "#4169E1", "navy blue": "#000080",
        "midnight blue": "#191970", "sky blue": "#87CEEB", "baby blue": "#89CFF0",
        "forest green": "#228B22", "emerald green": "#50C878", "sage green": "#9CAF88",
        "olive green": "#808000", "mint green": "#98FF98", "champagne gold": "#F7E7CE",
        "rose gold": "#B76E79", "mustard yellow": "#D4A017", "dusty pink": "#DCAE96",
        "hot pink": "#FF69B4", "blush pink": "#DE5D83", "charcoal": "#36454F",
        "off white": "#F8F8F0", "cream": "#FFFDD0", "ivory": "#FFFFF0",
        "lilac": "#C8A2C8", "lavender": "#E6E6FA", "turquoise": "#40E0D0",
        "coral": "#FF7F50", "terracotta": "#E2725B",
    }
    if name in aliases:
        return aliases[name]
    try:
        from PIL import ImageColor
        rgb = ImageColor.getrgb(name)
        if len(rgb) >= 3:
            return "#{:02X}{:02X}{:02X}".format(*rgb[:3])
    except (ImportError, ValueError, TypeError):
        pass
    return None


def theme_keyboard():
    names = list(THEME_PALETTES)
    keyboard = []
    for index in range(0, len(names), 2):
        keyboard.append([
            InlineKeyboardButton(f"🎨 {THEME_PALETTES[name]['label']}", callback_data=f"builder:theme:{name}")
            for name in names[index:index + 2]
        ])
    keyboard.append([InlineKeyboardButton("✍️ Type my own colour", callback_data="builder:theme:custom")])
    return InlineKeyboardMarkup(keyboard)

async def build_step_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        raw = (update.callback_query.data or "").rsplit(":", 1)[-1]
        if raw == "custom":
            await update.callback_query.edit_message_text("Enter your website name.")
            await update.effective_message.reply_text("Type the name you want displayed on your website:")
            return STEP_TITLE
        try:
            index = int(raw)
            options = context.user_data.get("title_option_values", [])
            chosen_title = options[index] if 0 <= index < len(options) else ""
        except (ValueError, IndexError):
            chosen_title = ""
        await update.callback_query.edit_message_text(f"Website name selected: {chosen_title}")
    else:
        chosen_title = (update.effective_message.text or "").strip()
        if chosen_title == "✍️ Enter my own name":
            await update.effective_message.reply_text("Type the name you want displayed on your website:", reply_markup=ReplyKeyboardRemove())
            return STEP_TITLE
    if not chosen_title or len(chosen_title) > 100:
        await update.effective_message.reply_text("Please enter a website name between 1 and 100 characters.")
        return STEP_TITLE
    context.user_data["build_data"]["title"] = chosen_title
    app_type = context.user_data["build_data"].get("type", "store")
    desc_values = DESC_OPTIONS.get(app_type, DESC_OPTIONS["custom"])
    context.user_data["desc_option_values"] = desc_values
    keyboard = [
        [InlineKeyboardButton(value[:58], callback_data=f"builder:desc:{index}")]
        for index, value in enumerate(desc_values)
    ]
    keyboard.append([InlineKeyboardButton("✍️ Write my own description", callback_data="builder:desc:custom")])
    await update.effective_message.reply_text(
        "📝 **Step 3 of 7: Description / Tagline**\n\nChoose a direction or write your own:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
    )
    return STEP_DESC


async def build_step_desc_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    document = update.effective_message.document
    filename = (document.file_name or "").lower()
    if not filename.endswith((".txt", ".md")):
        await update.effective_message.reply_text("Please attach a .txt or .md file for a long description.")
        return STEP_DESC
    if document.file_size and document.file_size > 75000:
        await update.effective_message.reply_text("That file is too large. Please keep it under 75 KB so the decoded text stays within 50,000 characters.")
        return STEP_DESC
    try:
        telegram_file = await document.get_file()
        content = await telegram_file.download_as_bytearray()
        description = bytes(content).decode("utf-8").strip()
    except Exception:
        await update.effective_message.reply_text("I couldn't read that file. Please use a UTF-8 .txt or .md file.")
        return STEP_DESC
    if not description or len(description) > 50000:
        await update.effective_message.reply_text("Your description must contain 1 to 50,000 characters.")
        return STEP_DESC
    context.user_data["uploaded_custom_desc"] = description
    return await build_step_desc(update, context)


async def build_step_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        raw = (update.callback_query.data or "").rsplit(":", 1)[-1]
        if raw == "custom":
            await update.callback_query.edit_message_text("Write your website description.")
            await update.effective_message.reply_text("Type your own description or tagline (up to 50,000 characters). For more than Telegram’s 4,096-character message limit, attach a .txt or .md file.")
            return STEP_DESC
        try:
            index = int(raw)
            options = context.user_data.get("desc_option_values", [])
            chosen = options[index] if 0 <= index < len(options) else ""
        except (ValueError, IndexError):
            chosen = ""
        await update.callback_query.edit_message_text("Website description selected.")
    else:
        chosen = context.user_data.pop("uploaded_custom_desc", None) or (update.effective_message.text or "").strip()
        if chosen == "✍️ Write my own description":
            context.user_data["awaiting_custom_desc"] = True
            await update.effective_message.reply_text("Type your own description or tagline (up to 50,000 characters). For more than Telegram’s 4,096-character message limit, attach a .txt or .md file:", reply_markup=ReplyKeyboardRemove())
            return STEP_DESC
    if not chosen or len(chosen) > 50000:
        await update.effective_message.reply_text("Please enter a description between 1 and 50,000 characters. For text longer than Telegram's message limit, send it as a .txt file.")
        return STEP_DESC
    context.user_data["build_data"]["desc"] = chosen
    context.user_data["awaiting_custom_desc"] = False
    app_type = context.user_data["build_data"].get("type", "store")

    if app_type == "crypto":
        try:
            catalogue = await asyncio.to_thread(fetch_coingecko_coin_catalogue)
        except Exception as exc:
            print(f"[!] coin catalogue unavailable: {exc}")
            catalogue = []
        if catalogue:
            context.user_data["coin_catalogue"] = catalogue
            context.user_data["coin_selected"] = set()
            context.user_data["coin_page"] = 0
            await update.effective_message.reply_text(
                f"🪙 **Step 4 of 5: Choose Crypto Assets**\n\nCoinPaprika returned {len(catalogue):,} supported coins and tokens. Select individual assets, or choose **Select All Supported Coins**. Browse using the page buttons.",
                reply_markup=crypto_coin_keyboard(context),
                parse_mode="Markdown"
            )
            return STEP_ITEMS

    if app_type == "crypto":
        step_label = "Crypto Assets"
        step_instruction = "Select the coins or tokens you want to include."
        options = ["Bitcoin (BTC)", "Ethereum (ETH)", "Solana (SOL)", "BNB (BNB)", "XRP (XRP)", "Dogecoin (DOGE)"]
    else:
        step_labels = {
            "store": ("Products", "Select the products you want to display."),
            "booking": ("Services", "Select the services customers can book."),
            "agency": ("Services", "Select the services your agency provides."),
            "fitness": ("Fitness Services", "Select the training and coaching services you offer."),
            "portfolio": ("Portfolio Highlights", "Select the skills and work you want to showcase."),
            "restaurant": ("Menu Items", "Select the food and drink categories you want to display."),
            "real_estate": ("Property Listings", "Select the types of properties you want to showcase."),
            "education": ("Courses", "Select the courses and learning options you offer."),
            "events": ("Events", "Select the event types or ticket options you offer."),
            "saas": ("Product Features", "Select the features or plans your software provides."),
            "blog": ("Content Categories", "Select the topics your website will cover."),
            "custom": ("Services or Offerings", "Select what your business offers."),
        }
        step_label, step_instruction = ("Services, features or content", "Select the options that best describe what you offer or want to include.")
        options = ITEM_OPTIONS.get(app_type, ["Featured service", "About us", "Contact", "Our story", "Why choose us", "Get started"])
    context.user_data["item_selected"] = []
    context.user_data["item_option_values"] = options
    await update.effective_message.reply_text(
        f"📦 **Step 4 of 5: {step_label}**\n\n{step_instruction} Tap the suggestions that apply. Choose **Add my own** to enter your own items, or **Done selecting** to continue.",
        reply_markup=item_selection_keyboard(context),
        parse_mode="Markdown"
    )
    return STEP_ITEMS


def fetch_coingecko_coin_catalogue():
    """Backward-compatible name; the builder now loads its assets from CoinPaprika."""
    return get_coinpaprika_coin_catalogue()


def crypto_coin_keyboard(context: ContextTypes.DEFAULT_TYPE):
    catalogue = context.user_data.get("coin_catalogue", [])
    selected = context.user_data.get("coin_selected", set())
    page = context.user_data.get("coin_page", 0)
    page_size = 12
    start = page * page_size
    keyboard = []
    for index in range(start, min(start + page_size, len(catalogue))):
        coin = catalogue[index]
        mark = "☑️" if index in selected else "▫️"
        keyboard.append([InlineKeyboardButton(
            f"{mark} {coin['name'][:22]} ({coin['symbol'][:8]})",
            callback_data=f"cc:t:{index}"
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Previous", callback_data="cc:p:prev"))
    if start + page_size < len(catalogue):
        nav.append(InlineKeyboardButton("Next ➡️", callback_data="cc:p:next"))
    if nav:
        keyboard.append(nav)
    keyboard.append([InlineKeyboardButton("✅ Select All Supported Coins", callback_data="cc:all")])
    keyboard.append([InlineKeyboardButton("✍️ Add a custom asset", callback_data="cc:custom")])
    keyboard.append([
        InlineKeyboardButton("Clear", callback_data="cc:clear"),
        InlineKeyboardButton(f"Done ({len(selected):,})", callback_data="cc:done")
    ])
    return InlineKeyboardMarkup(keyboard)


async def crypto_coin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    catalogue = context.user_data.get("coin_catalogue", [])
    if not catalogue:
        await query.answer("Coin catalogue unavailable. Restart /build.", show_alert=True)
        return ConversationHandler.END
    selected = context.user_data.setdefault("coin_selected", set())
    action = query.data
    if action == "cc:done" and not selected:
        await query.answer("Select at least one coin, or use Select All.", show_alert=True)
        return STEP_ITEMS
    await query.answer()
    if action.startswith("cc:t:"):
        index = int(action.rsplit(":", 1)[1])
        if 0 <= index < len(catalogue):
            if index in selected:
                selected.remove(index)
            else:
                selected.add(index)
    elif action == "cc:all":
        selected.clear()
        selected.update(range(len(catalogue)))
    elif action == "cc:clear":
        selected.clear()
    elif action == "cc:p:prev":
        context.user_data["coin_page"] = max(0, context.user_data.get("coin_page", 0) - 1)
    elif action == "cc:p:next":
        max_page = max(0, (len(catalogue) - 1) // 12)
        context.user_data["coin_page"] = min(max_page, context.user_data.get("coin_page", 0) + 1)
    elif action == "cc:custom":
        context.user_data["awaiting_custom_coin"] = True
        await query.message.reply_text("Type a coin or token name and symbol (for example: MyToken - MTK). You can add more than one, separated by commas.")
        return STEP_ITEMS
    elif action == "cc:done":
        context.user_data["build_data"]["items"] = [catalogue[i] for i in sorted(selected)]
        await query.edit_message_text(f"✅ Selected {len(selected):,} supported crypto assets.")
        await query.message.reply_text("🎨 Choose a colour or type the name of your own colour:", reply_markup=theme_keyboard())
        context.user_data.pop("coin_catalogue", None)
        context.user_data.pop("coin_selected", None)
        context.user_data.pop("coin_page", None)
        return STEP_THEME
    await query.edit_message_reply_markup(reply_markup=crypto_coin_keyboard(context))
    return STEP_ITEMS


async def build_step_items(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chosen = (update.message.text or "").strip()
    if not chosen or len(chosen) > 50000:
        await update.message.reply_text("Please enter a valid selection using no more than 50,000 characters.")
        return STEP_ITEMS

    if context.user_data.get("awaiting_custom_coin"):
        additions = []
        for value in [part.strip() for part in chosen.split(",") if part.strip()]:
            if " - " in value:
                name, symbol = [part.strip() for part in value.split(" - ", 1)]
            else:
                name, symbol = value, value.upper()
            if name and symbol and len(name) <= 100 and len(symbol) <= 20:
                additions.append({"id": symbol.lower(), "name": name, "symbol": symbol.upper()})
        current = context.user_data.setdefault("build_data", {}).setdefault("items", [])
        if len(current) + len(additions) > 200:
            await update.message.reply_text("A Mini-App can contain up to 200 listings. Remove some entries and try again.")
            return STEP_ITEMS
        current.extend(additions)
        context.user_data["awaiting_custom_coin"] = False
        await update.message.reply_text("🎨 Choose a colour or type the name of your own colour:", reply_markup=theme_keyboard())
        return STEP_THEME

    if context.user_data.get("awaiting_custom_item"):
        values = [value.strip() for value in chosen.split(",") if value.strip()]
        if any(len(value) > 50000 for value in values) or len(values) + len(context.user_data.get("item_selected", [])) > 200:
            await update.message.reply_text("Each entry can contain up to 50,000 characters, with no more than 200 entries in total.")
            return STEP_ITEMS
        selected = context.user_data.setdefault("item_selected", [])
        for value in values:
            if value not in selected:
                selected.append(value)
        context.user_data["awaiting_custom_item"] = False
        await update.message.reply_text(
            "✅ Your custom entries have been added. You can add more entries or press Done selecting when you're ready.",
            reply_markup=item_selection_keyboard(context)
        )
        return STEP_ITEMS

    if chosen == "✍️ Add my own":
        context.user_data["awaiting_custom_item"] = True
        prompt = "Add the entries you want to add, separated by commas:"
        await update.message.reply_text(prompt, reply_markup=ReplyKeyboardRemove())
        return STEP_ITEMS

    if chosen.startswith("✅ Done selecting"):
        selected = context.user_data.get("item_selected", [])
        if not selected:
            await update.message.reply_text(
                "Please select at least one option before continuing.",
                reply_markup=item_selection_keyboard(context)
            )
            return STEP_ITEMS
        app_type = context.user_data.get("build_data", {}).get("type", "store")
        if app_type in {"booking", "agency", "fitness"}:
            context.user_data["build_data"]["services"] = selected.copy()
            context.user_data["build_data"].pop("items", None)
        else:
            context.user_data["build_data"]["items"] = ", ".join(selected) if app_type == "store" else selected
        await update.message.reply_text(
            "✅ Selection complete: " + ", ".join(selected[:12]),
            reply_markup=ReplyKeyboardRemove()
        )
        await update.message.reply_text(
            "🎨 Step 5: Choose a colour or type your own colour name.",
            reply_markup=theme_keyboard()
        )
        return STEP_THEME

    options = context.user_data.get("item_option_values", [])
    matched = None
    for option in options:
        if chosen == f"☑️ {option}" or chosen == f"▫️ {option}":
            matched = option
            break

    if matched is not None:
        selected = context.user_data.setdefault("item_selected", [])
        if matched in selected:
            selected.remove(matched)
        else:
            selected.append(matched)
        await update.message.reply_text(
            f"{'Selected' if matched in selected else 'Removed'}: {matched}",
            reply_markup=item_selection_keyboard(context)
        )
        return STEP_ITEMS

    values = [value.strip() for value in chosen.split(",") if value.strip()]
    selected = context.user_data.setdefault("item_selected", [])
    if any(len(value) > 50000 for value in values) or len(set(selected).union(values)) > 200:
        await update.message.reply_text("Each entry can contain up to 50,000 characters, with no more than 200 entries in total.")
        return STEP_ITEMS
    for value in values:
        if value not in selected:
            selected.append(value)
    await update.message.reply_text(
        "Added your custom entries. Tap more options or press Done selecting.",
        reply_markup=item_selection_keyboard(context)
    )
    return STEP_ITEMS


def design_style_keyboard():
    labels = [
        ("minimalist", "Minimalist"), ("luxury", "Luxury"),
        ("modern", "Modern"), ("corporate", "Corporate"),
        ("creative", "Creative"), ("futuristic", "Futuristic"),
        ("elegant", "Elegant"),
    ]
    keyboard = [
        [InlineKeyboardButton(f"✨ {label}", callback_data=f"builder:style:{value}") for value, label in labels[index:index + 2]]
        for index in range(0, len(labels), 2)
    ]
    return InlineKeyboardMarkup(keyboard)


async def build_step_theme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    build_data = context.user_data.get("build_data", {})
    if update.callback_query:
        await update.callback_query.answer()
        action = (update.callback_query.data or "").rsplit(":", 1)[-1]
        await update.callback_query.edit_message_text("Colour selection")
        if action == "custom":
            context.user_data["awaiting_custom_colour_name"] = True
            await update.effective_message.reply_text(
                "Type the colour you want in ordinary words. For example: wine red, navy blue, champagne gold, dusty pink or forest green. No HEX code needed."
            )
            return STEP_THEME
        if action not in THEME_PALETTES:
            await update.effective_message.reply_text("Please choose one of the available colour options.")
            return STEP_THEME
        build_data["theme"] = action
        build_data.pop("theme_hex", None)
        build_data.pop("theme_colours", None)
        context.user_data["awaiting_custom_colour_name"] = False
    else:
        chosen = (update.effective_message.text or "").strip()
        if context.user_data.get("awaiting_custom_colour_name"):
            colour_names = [part.strip() for part in re.split(r",|;|\s+and\s+", chosen, flags=re.IGNORECASE) if part.strip()]
            colour_hexes = [name.upper() if re.fullmatch(r"#[0-9a-fA-F]{6}", name) else resolve_colour_name(name) for name in colour_names]
            if not colour_names or len(colour_names) > 3 or any(not colour for colour in colour_hexes):
                await update.effective_message.reply_text(
                    "I couldn't identify all those colours. Enter up to 3 colour names or HEX codes, separated by commas or 'and'. Example: navy blue, electric purple and white."
                )
                return STEP_THEME
            build_data["theme_hex"] = colour_hexes[0]
            build_data["theme_colours"] = colour_hexes[1:]
            build_data["theme"] = "custom"
            context.user_data["awaiting_custom_colour_name"] = False
        else:
            theme = next((key for key, value in THEME_PALETTES.items() if value["label"].lower() in chosen.lower()), None)
            if not theme:
                await update.effective_message.reply_text("Please choose one of the displayed colours or select 'Type my own colour' and enter a colour name.")
                return STEP_THEME
            build_data["theme"] = theme
            build_data.pop("theme_hex", None)
            build_data.pop("theme_colours", None)
    await update.effective_message.reply_text(
        "✨ Step 6 of 7: Choose the overall visual direction. This applies across the whole website—not only the cards.",
        reply_markup=design_style_keyboard(),
    )
    return STEP_STYLE


async def publish_built_site(update: Update, context: ContextTypes.DEFAULT_TYPE):
    build_data = context.user_data.get("build_data", {})
    status_msg = await update.message.reply_text(
        "⚡ Building and deploying your custom Mini-App...",
        reply_markup=ReplyKeyboardRemove()
    )
    site_id = None
    project_saved = False
    user_id = update.effective_user.id
    try:
        site_id = f"app_{uuid.uuid4().hex[:8]}"
        if build_data.get("generate_logo") and not build_data.get("logo_image"):
            await status_msg.edit_text(
                "❌ No logo image was generated. Return to the asset step, complete AI Logo Studio and select a real logo, or choose Skip logo."
            )
            return ConversationHandler.END
        # Never overwrite owner-supplied images or backgrounds with an automatically generated hero.
        image_warnings = []
        if build_data.get("hero_image_upload"):
            try:
                image_bytes = base64.b64decode(build_data["hero_image_upload"].split(",", 1)[1], validate=True)
                await asyncio.to_thread(supabase_storage_request, "POST", f"sites/{site_id}.jpg", data=image_bytes, headers={"Content-Type": "image/jpeg", "x-upsert": "true"})
                saved_image = await asyncio.to_thread(supabase_storage_request, "GET", f"sites/{site_id}.jpg")
                if saved_image.content != image_bytes:
                    raise RuntimeError("Uploaded hero image could not be verified in cloud storage.")
                asset_base_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
                parsed_asset_base = urlparse(asset_base_url)
                if parsed_asset_base.scheme != "https" or not parsed_asset_base.hostname:
                    raise RuntimeError("A public HTTPS service URL is unavailable for uploaded hero images.")
                public_image_url = f"{asset_base_url}/assets/{site_id}.jpg"
                public_response = await asyncio.to_thread(requests.get, public_image_url, timeout=20)
                public_response.raise_for_status()
                if not public_response.headers.get("Content-Type", "").lower().startswith("image/jpeg") or public_response.content != image_bytes:
                    raise RuntimeError("Uploaded hero image public URL verification failed.")
                existing_site_images = build_data.get("images") if isinstance(build_data.get("images"), list) else []
                build_data["images"] = [public_image_url] + [url for url in existing_site_images if url != public_image_url]
            except Exception:
                await asyncio.to_thread(cleanup_site_image, site_id)
                raise
        if not build_data.get("images") and not build_data.get("skip_hero_image") and build_data.get("hero_image_mode", "generate") == "generate":
            generated_image = await asyncio.to_thread(
                generate_hero_image_data_uri,
                build_data.get("title", "Business website"),
                build_data.get("desc", ""),
                build_data.get("type", "custom"),
                build_data.get("design_style", "modern"),
                build_data.get("design_direction", ""),
                build_data.get("hero_image_brief", ""),
            )
            if generated_image:
                try:
                    image_bytes = base64.b64decode(generated_image.split(",", 1)[1], validate=True)
                    await asyncio.to_thread(
                        supabase_storage_request,
                        "POST", f"sites/{site_id}.jpg",
                        data=image_bytes,
                        headers={"Content-Type": "image/jpeg", "x-upsert": "true"},
                    )
                    saved_image = await asyncio.to_thread(supabase_storage_request, "GET", f"sites/{site_id}.jpg")
                    if saved_image.content != image_bytes:
                        raise RuntimeError("Generated website image could not be verified in cloud storage.")
                    asset_base_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
                    parsed_asset_base = urlparse(asset_base_url)
                    if parsed_asset_base.scheme != "https" or not parsed_asset_base.hostname:
                        raise RuntimeError("A public HTTPS service URL is unavailable for generated images.")
                    public_image_url = f"{asset_base_url}/assets/{site_id}.jpg"
                    public_response = await asyncio.to_thread(requests.get, public_image_url, timeout=20)
                    public_response.raise_for_status()
                    if not public_response.headers.get("Content-Type", "").lower().startswith("image/jpeg"):
                        raise RuntimeError("The public hero image endpoint did not return image/jpeg.")
                    if public_response.content != image_bytes:
                        raise RuntimeError("The public hero image URL returned different or incomplete image bytes.")
                    build_data["images"] = [public_image_url]
                except Exception as image_error:
                    await asyncio.to_thread(cleanup_site_image, site_id)
                    image_warnings.append("The AI hero image could not be published; no unrelated stock image was substituted.")
                    print(f"[!] Generated website image could not be published: {type(image_error).__name__}: {str(image_error)[:500]}")
            else:
                raise RuntimeError("A required hero image was not generated. Check GEMINI_API_KEY, Gemini image quota/model access, and Supabase/Render asset configuration.")
        # Verify every remote image URL before it is embedded in the published HTML.
        for image_url in (build_data.get("images") if isinstance(build_data.get("images"), list) else [])[:8]:
            parsed_image_url = urlparse(str(image_url))
            if parsed_image_url.scheme != "https" or not parsed_image_url.hostname:
                raise RuntimeError("A supplied website image does not use a valid public HTTPS URL.")
            image_response = await asyncio.to_thread(requests.get, image_url, timeout=20)
            image_response.raise_for_status()
            if not image_response.headers.get("Content-Type", "").lower().startswith("image/"):
                raise RuntimeError("A supplied website image URL did not return an image content type.")
            if not image_response.content:
                raise RuntimeError("A supplied website image URL returned an empty file.")

        # Generate up to three distinct section visuals only where the AI blueprint asks for them.
        if build_data.get("images") and os.getenv("GEMINI_API_KEY", "").strip():
            image_requests = []
            for page in build_data.get("pages", []) if isinstance(build_data.get("pages"), list) else []:
                if not isinstance(page, dict):
                    continue
                for block in page.get("content_blocks", []) if isinstance(page.get("content_blocks"), list) else []:
                    if isinstance(block, dict) and str(block.get("image_brief", "")).strip():
                        image_requests.append(str(block.get("image_brief", "")).strip())
            existing_images = list(build_data.get("images", [])) if isinstance(build_data.get("images"), list) else []
            for image_index, image_brief in enumerate(image_requests[len(existing_images) - 1:len(existing_images) + 2], start=len(existing_images)):
                try:
                    section_image = await asyncio.to_thread(
                        generate_hero_image_data_uri,
                        build_data.get("title", "Business website"),
                        build_data.get("desc", ""),
                        build_data.get("type", "custom"),
                        build_data.get("design_style", "modern"),
                        build_data.get("design_direction", ""),
                        image_brief,
                    )
                    if not section_image:
                        image_warnings.append("One requested section image could not be generated; no unrelated image was substituted.")
                        continue
                    section_bytes = base64.b64decode(section_image.split(",", 1)[1], validate=True)
                    asset_name = f"section-{image_index}"
                    storage_path = f"sites/{site_id}-{asset_name}.jpg"
                    await asyncio.to_thread(
                        supabase_storage_request,
                        "POST", storage_path,
                        data=section_bytes,
                        headers={"Content-Type": "image/jpeg", "x-upsert": "true"},
                    )
                    verified = await asyncio.to_thread(supabase_storage_request, "GET", storage_path)
                    if verified.content != section_bytes:
                        raise RuntimeError("Section image storage verification failed.")
                    asset_base_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
                    parsed_asset_base = urlparse(asset_base_url)
                    if parsed_asset_base.scheme != "https" or not parsed_asset_base.hostname:
                        raise RuntimeError("A public HTTPS service URL is unavailable for section images.")
                    section_public_url = f"{asset_base_url}/assets/{site_id}/{asset_name}.jpg"
                    section_public_response = await asyncio.to_thread(requests.get, section_public_url, timeout=20)
                    section_public_response.raise_for_status()
                    if not section_public_response.headers.get("Content-Type", "").lower().startswith("image/jpeg"):
                        raise RuntimeError("The public section image endpoint did not return image/jpeg.")
                    if section_public_response.content != section_bytes:
                        raise RuntimeError("The public section image URL returned different or incomplete image bytes.")
                    existing_images.append(section_public_url)
                except Exception as section_error:
                    image_warnings.append("One requested section image could not be published; no unrelated image was substituted.")
                    print(f"[!] Section image {image_index} failed: {type(section_error).__name__}")
            build_data["images"] = existing_images
        html_code = render_designed_website(build_data)
        quality_report = website_quality_audit(html_code, build_data)
        if not quality_report["passed"]:
            raise RuntimeError("Pre-publish website quality checks failed: " + "; ".join(quality_report["issues"][:5]))
        image_warnings.extend(quality_report.get("warnings", []))
        await asyncio.to_thread(upload_site_to_supabase, site_id, html_code)
        await asyncio.to_thread(write_site_file_atomic, site_id, html_code)
        projects = load_saved_projects()
        projects.append({
            "site_id": site_id,
            "user_id": int(user_id),
            "title": str(build_data.get("title", "Untitled"))[:100],
            "type": str(build_data.get("type", "store"))[:30],
            "build_data": build_data,
            "created_at": int(time.time())
        })
        save_saved_projects(projects)
        project_saved = True
        USER_WEB_PROJECTS.setdefault(user_id, []).append({
            "site_id": site_id,
            "title": build_data.get("title", "Untitled"),
            "type": build_data.get("type", "store")
        })
        base_url = get_public_site_base_url() or os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        if not base_url:
            raise RuntimeError("The public website URL is not configured.")
        live_url = f"{base_url}/apps/{site_id}"
        keyboard = [
            [InlineKeyboardButton("🚀 Open Live Mini-App", web_app={"url": live_url})],
            [InlineKeyboardButton("🌐 Open in External Browser", url=live_url)]
        ]
        await update.message.reply_text(
            f"✅ **{build_data.get('title')} is Live!**\\n\\n"
            f"🔗 **URL:** `{live_url}`\\n"
            + ("\\n⚠️ Quality notes: " + " ".join(image_warnings[:3]) if image_warnings else "")
            + "\\nWant to build another? Send `/build` anytime.",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        if image_warnings:
            await update.message.reply_text("⚠️ Website quality notes:\n" + "\n".join("• " + note for note in image_warnings[:6]))
    except Exception as exc:
        print(f"[!] Mini-App build failed: {type(exc).__name__}: {str(exc)[:900]}")
        if site_id and not project_saved:
            try:
                await asyncio.to_thread(cleanup_failed_site_build, site_id)
            except Exception as cleanup_error:
                print(f"[!] Failed-build cleanup did not complete: {type(cleanup_error).__name__}")
            if user_id in USER_WEB_PROJECTS:
                USER_WEB_PROJECTS[user_id] = [
                    project for project in USER_WEB_PROJECTS[user_id]
                    if project.get("site_id") != site_id
                ]
        error_text = str(exc).lower()
        if "gemini_api_key" in error_text:
            failure_message = "❌ AI image generation is not configured. Add a valid GEMINI_API_KEY in Render Environment, confirm image-model access/quota, then redeploy."
        elif "quota" in error_text or "rate limit" in error_text:
            failure_message = "❌ Gemini image quota/rate limit was reached. Check Google AI Studio usage or billing before retrying."
        elif "hero image" in error_text or "image url" in error_text or "image endpoint" in error_text:
            failure_message = "❌ The required website imagery could not be generated or verified. Check the Render logs and image-storage configuration before retrying."
        else:
            failure_message = "❌ We couldn’t complete your Mini-App build. Please try again. If the problem continues, contact the administrator."
        await update.message.reply_text(failure_message)
    return ConversationHandler.END

async def build_step_style(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        chosen = (update.callback_query.data or "").rsplit(":", 1)[-1].lower()
        await update.callback_query.edit_message_text("Design direction selected: " + chosen.title())
        style = chosen
    else:
        chosen = (update.effective_message.text or "").strip().lower()
        labels = {
            "✨ minimalist": "minimalist", "✨ luxury": "luxury",
            "✨ modern": "modern", "✨ corporate": "corporate",
            "✨ creative": "creative", "✨ futuristic": "futuristic",
            "✨ elegant": "elegant", "use default motion effects": "modern",
        }
        style = labels.get(chosen)
    if style not in {"minimalist", "luxury", "modern", "corporate", "creative", "futuristic", "elegant"}:
        await update.effective_message.reply_text("Please select one of the seven design directions.")
        return STEP_STYLE
    context.user_data["build_data"]["design_style"] = style
    context.user_data["build_data"]["animations"] = True
    await update.effective_message.reply_text(
        "📝 **Your website content**\\n\\nBefore the visual assets, share what should appear in the About section and any public contact details you want displayed. You can write naturally, or use labels such as About:, Email:, Phone/WhatsApp:, Address:, Website: and Social links:. Type skip if you do not want to add these now.",
        reply_markup=ReplyKeyboardRemove(),
        parse_mode="Markdown",
    )
    return STEP_GUIDED_DETAILS


async def build_step_guided_details(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("Website content intake is available to the bot owner only.")
        return ConversationHandler.END
    notes = (update.effective_message.text or "").strip()
    if not notes:
        await update.effective_message.reply_text("Please share the About/contact details or type skip.")
        return STEP_GUIDED_DETAILS
    build_data = context.user_data.setdefault("build_data", {})
    if notes.casefold() not in {"skip", "none", "no"}:
        import re
        lines = [line.strip() for line in notes.splitlines() if line.strip()]
        about_lines = []
        contact = {}
        social_links = []
        for line in lines:
            label, sep, value = line.partition(":")
            key = label.strip().lower()
            value = value.strip()
            if not sep:
                about_lines.append(line)
            elif key in {"about", "about us", "our story", "mission", "background"}:
                about_lines.append(value)
            elif key in {"email", "e-mail"} and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
                contact["email"] = value[:240]
            elif key in {"phone", "telephone", "whatsapp", "phone/whatsapp"} and re.search(r"\+?[0-9][0-9\s().-]{6,}[0-9]", value):
                contact["whatsapp" if "whatsapp" in key else "phone"] = value[:240]
            elif key in {"address", "office address", "location"} and value:
                contact["address"] = value[:240]
            elif key in {"website", "url"} and value.startswith(("https://", "http://")):
                contact["website"] = value[:240]
            elif key in {"social", "social links", "instagram", "facebook", "linkedin", "tiktok", "x"} and value:
                social_links.extend(re.findall(r"https?://[^\s,]+", value)[:8])
            else:
                about_lines.append(line)
        if not about_lines:
            # If the owner wrote a free-form response, preserve it as About copy.
            about_lines = [line for line in lines if not re.match(r"^(email|e-mail|phone|telephone|whatsapp|address|office address|location|website|url|social links?)\s*:", line, re.I)]
        build_data["about_text"] = " ".join(about_lines)[:1200]
        if social_links:
            contact["social_links"] = social_links[:12]
        build_data["contact_details"] = contact
    context.user_data["awaiting_asset_kind"] = "logo"
    await update.effective_message.reply_text(
        "🖼️ **Brand assets — optional**\\n\\nUpload a logo, generate one with AI, or skip it. You can then choose how to handle the website hero image.",
        reply_markup=ReplyKeyboardMarkup([["📤 Upload logo"], ["✨ Generate AI logo", "Skip logo"]], resize_keyboard=True, one_time_keyboard=True),
        parse_mode="Markdown",
    )
    return STEP_ASSETS


async def _finish_builder_assets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = context.user_data.setdefault("build_data", {})
    data.setdefault("hero_image_mode", "generate")
    await update.effective_message.reply_text(
        "🖼️ **Website hero image**\\n\\nBy default, Gemini will generate a relevant hero image. You can upload your own image or skip the hero image. You may also add a full-site background image.",
        reply_markup=ReplyKeyboardMarkup([
            ["✨ Generate hero image", "📤 Upload hero image"],
            ["Skip hero image", "📤 Upload background"],
            ["Skip background", "🚀 Build website"],
        ], resize_keyboard=True, one_time_keyboard=True),
        parse_mode="Markdown",
    )
    context.user_data["awaiting_asset_kind"] = "hero"
    return STEP_ASSETS


async def _save_builder_image(update: Update, context: ContextTypes.DEFAULT_TYPE, telegram_file):
    if not await is_telegram_user_allowed(update.effective_user.id if update.effective_user else None):
        await update.effective_message.reply_text("Website assets can only be uploaded by the bot owner.")
        return ConversationHandler.END
    if telegram_file.file_size and telegram_file.file_size > 8 * 1024 * 1024:
        await update.effective_message.reply_text("Please upload an image smaller than 8 MB.")
        return STEP_ASSETS
    kind = context.user_data.get("awaiting_asset_kind", "logo")
    try:
        raw = await telegram_file.download_as_bytearray()
        from PIL import Image
        import io
        with Image.open(io.BytesIO(bytes(raw))) as source:
            source.load()
            if source.width < 64 or source.height < 64:
                raise ValueError("Image is too small")
            image = source.copy()
        image.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        if kind == "logo":
            image = image.convert("RGBA")
            image.save(output, format="WEBP", quality=88, method=6)
            mime = "image/webp"
        else:
            image = image.convert("RGB")
            image.save(output, format="JPEG", quality=82, optimize=True, progressive=True)
            mime = "image/jpeg"
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        if len(encoded) > 650000:
            raise ValueError("Image remains too large after compression")
        data = context.user_data.setdefault("build_data", {})
        if kind == "logo":
            data["logo_image"] = f"data:{mime};base64,{encoded}"
            data["generate_logo"] = False
            data["logo_source"] = "uploaded"
        elif kind == "hero":
            data["hero_image_upload"] = f"data:{mime};base64,{encoded}"
            data["hero_image_mode"] = "uploaded"
            data["skip_hero_image"] = False
        else:
            data["background_image"] = f"data:{mime};base64,{encoded}"
    except Exception as exc:
        print(f"[!] Website {kind} upload rejected: {type(exc).__name__}")
        await update.effective_message.reply_text("I couldn't use that image. Please try a JPG, PNG or WEBP image.")
        return STEP_ASSETS

    if kind == "logo":
        await update.effective_message.reply_text("✅ Logo uploaded.")
        return await _finish_builder_assets(update, context)
    if kind == "hero":
        await update.effective_message.reply_text(
            "✅ Hero image uploaded. It will be used as the website's main hero visual.",
            reply_markup=ReplyKeyboardMarkup([["📤 Upload background"], ["Skip background", "🚀 Build website"]], resize_keyboard=True, one_time_keyboard=True),
        )
        context.user_data["awaiting_asset_kind"] = "background"
        return STEP_ASSETS
    await update.effective_message.reply_text(
        "✅ Website background uploaded. It will be applied across the site, including About and Contact.",
        reply_markup=ReplyKeyboardMarkup([["🚀 Build website"]], resize_keyboard=True, one_time_keyboard=True),
    )
    context.user_data["awaiting_asset_kind"] = "done"
    return STEP_ASSETS


async def build_step_asset_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photos = update.effective_message.photo or []
    if not photos:
        await update.effective_message.reply_text("Please upload an image.")
        return STEP_ASSETS
    return await _save_builder_image(update, context, await photos[-1].get_file())


async def build_step_asset_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    document = update.effective_message.document
    if not document or not (document.mime_type or "").startswith("image/"):
        await update.effective_message.reply_text("Please upload an image file (JPG, PNG or WEBP).")
        return STEP_ASSETS
    return await _save_builder_image(update, context, await document.get_file())



def logo_skip_keyboard(include_retry=False, include_send=False):
    buttons = []
    if include_send:
        buttons.append(InlineKeyboardButton("📨 Send", callback_data="logo:send"))
    buttons.append(InlineKeyboardButton("⏭️ Skip logo", callback_data="logo:skip"))
    if include_retry:
        buttons.append(InlineKeyboardButton("🔄 Try again", callback_data="logo:retry"))
    return InlineKeyboardMarkup([buttons])

async def _generate_logo_preview(update: Update, context: ContextTypes.DEFAULT_TYPE, revision: str = "", continue_previous: bool = False):
    brief = context.user_data.setdefault("logo_brief", {})
    if not os.getenv("GEMINI_API_KEY", "").strip():
        await update.effective_message.reply_text("AI logo generation is not configured right now. You can continue building without a logo.", reply_markup=logo_skip_keyboard())
        return STEP_ASSETS
    status = await update.effective_message.reply_text("🎨 Creating your logo concept with Gemini…")
    try:
        candidates = context.user_data.setdefault("logo_candidates", [])
        previous_id = candidates[-1].get("interaction_id", "") if continue_previous and candidates else ""
        result = await asyncio.wait_for(
            asyncio.to_thread(
                generate_logo_asset,
                brand_name=brief.get("brand_name", ""),
                tagline=brief.get("tagline", ""),
                industry=brief.get("industry", ""),
                description=brief.get("description", ""),
                style=brief.get("style", "modern"),
                colours=brief.get("colours", ""),
                symbol_preferences=brief.get("symbol_preferences", ""),
                instructions=brief.get("instructions", ""),
                revision=revision,
                previous_interaction_id=previous_id,
            ),
            timeout=120,
        )
        candidates.append(result)
        context.user_data["logo_candidates"] = candidates[-6:]
        index = len(context.user_data["logo_candidates"]) - 1
        try:
            await status.delete()
        except Exception:
            pass
        filename = re.sub(r"[^A-Za-z0-9_-]+", "-", brief.get("brand_name", "brand")).strip("-") or "brand"
        photo = io.BytesIO(result["png_bytes"])
        photo.name = filename + "-logo-concept-" + str(index + 1) + ".png"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📨 Send", callback_data="logo:select:" + str(index)),
             InlineKeyboardButton("⏭️ Skip logo", callback_data="logo:skip")],
            [InlineKeyboardButton("🔄 Generate another concept", callback_data="logo:variation"),
             InlineKeyboardButton("✏️ Revise this design", callback_data="logo:revise")],
        ])
        await update.effective_message.reply_photo(
            photo=photo,
            caption="Logo concept " + str(index + 1) + " for " + brief.get("brand_name", "your brand") + ". Choose it, generate another concept, or request a revision.",
            reply_markup=keyboard,
        )
        document = io.BytesIO(result["png_bytes"])
        document.name = photo.name
        caption = "Original PNG download. "
        caption += "Transparent background verified." if result.get("has_transparency") else "Transparency was not present in the provider image."
        await update.effective_message.reply_document(document=document, caption=caption)
        return STEP_ASSETS
    except Exception as exc:
        try:
            await status.delete()
        except Exception:
            pass
        if isinstance(exc, asyncio.TimeoutError):
            message = "Gemini took too long to generate the logo (over 2 minutes). Please try again. If this keeps happening, check the Render logs and Gemini service status."
        else:
            message = str(exc)[:450] if isinstance(exc, (RuntimeError, ValueError)) else "Unexpected image-provider error. Check the Render logs."
        await update.effective_message.reply_text(
            "❌ " + message + "\\n\\nYou can skip the logo and continue building your website, or try again later.",
            reply_markup=logo_skip_keyboard(include_retry=True),
        )
        return STEP_ASSETS


async def build_logo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = (query.data or "").split(":")
    if len(parts) == 2 and parts[1] == "skip":
        context.user_data.pop("logo_stage", None)
        context.user_data.pop("logo_candidates", None)
        data = context.user_data.setdefault("build_data", {})
        data.pop("logo_image", None)
        data.pop("favicon_image", None)
        data["generate_logo"] = False
        data["logo_source"] = "skipped"
        try:
            await query.edit_message_text("⏭️ Logo skipped. You can continue building your website without one.")
        except Exception:
            pass
        return await _finish_builder_assets(update, context)
    if len(parts) == 2 and parts[1] == "retry":
        context.user_data.pop("logo_stage", None)
        return await _generate_logo_preview(update, context)
    if len(parts) >= 3 and parts[1] == "style":
        context.user_data.setdefault("logo_brief", {})["style"] = parts[2]
        context.user_data["logo_stage"] = "colours"
        await query.edit_message_text("Style selected: " + parts[2].title() + ". Enter preferred colours, e.g. navy blue, electric purple and white. You can also type 'Any suitable colours'.")
        return STEP_ASSETS
    if len(parts) == 2 and parts[1] == "send":
        stage = context.user_data.get("logo_stage")
        if stage == "brief":
            build_data = context.user_data.setdefault("build_data", {})
            context.user_data["logo_brief"] = {
                "brand_name": str(build_data.get("title", "Your brand"))[:120],
                "tagline": "",
                "industry": str(build_data.get("type", "Business"))[:120],
                "description": str(build_data.get("desc", ""))[:900],
            }
            context.user_data["logo_stage"] = "style"
            styles = ["minimalist", "luxury", "modern", "abstract", "emblem", "wordmark", "lettermark", "mascot", "geometric", "vintage", "corporate", "creative"]
            rows = [[InlineKeyboardButton(s.title(), callback_data="logo:style:" + s) for s in styles[i:i + 3]] for i in range(0, len(styles), 3)]
            await query.message.reply_text("Choose the logo style:", reply_markup=InlineKeyboardMarkup(rows))
            return STEP_ASSETS
        if stage != "confirmation":
            await query.message.reply_text("This logo step has expired. Please start AI Logo Studio again.")
            return STEP_ASSETS
        context.user_data.pop("logo_stage", None)
        return await _generate_logo_preview(update, context)
    if len(parts) == 2 and parts[1] == "edit":
        if context.user_data.get("logo_stage") != "confirmation":
            await query.message.reply_text("This logo confirmation has expired. Please start AI Logo Studio again.")
            return STEP_ASSETS
        context.user_data["logo_stage"] = "logo_edit"
        await query.message.reply_text(
            "✏️ Tell me what you want to change in the logo. You can adjust the colours, style, symbol, typography, layout, or add anything you want me to avoid."
        )
        return STEP_ASSETS
    candidates = context.user_data.get("logo_candidates", [])
    if len(parts) >= 3 and parts[1] == "select":
        try:
            selected = candidates[int(parts[2])]
        except (ValueError, IndexError, TypeError):
            await query.message.reply_text("That logo option is no longer available. Generate another concept.")
            return STEP_ASSETS
        data = context.user_data.setdefault("build_data", {})
        data["logo_image"] = selected["data_uri"]
        data["favicon_image"] = selected.get("favicon_data_uri", selected["data_uri"])
        data["generate_logo"] = False
        data["logo_source"] = "gemini"
        context.user_data["selected_logo_png"] = selected["png_bytes"]
        context.user_data.pop("logo_stage", None)
        await query.edit_message_caption(caption="✅ Logo selected. It will be applied to your website branding.")
        return await _finish_builder_assets(update, context)
    if len(parts) >= 2 and parts[1] == "variation":
        return await _generate_logo_preview(update, context, revision="Create a clearly different original alternative concept for this same brand. Explore a new visual direction.")
    if len(parts) >= 2 and parts[1] == "revise":
        context.user_data["logo_stage"] = "revision"
        await query.message.reply_text("Describe the changes you want. For example: simplify the symbol, use more elegant typography, or change the palette to navy and gold.")
        return STEP_ASSETS
    await query.message.reply_text("Choose one of the logo actions shown.")
    return STEP_ASSETS


async def build_step_assets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    choice = (update.effective_message.text or "").strip()
    build_data = context.user_data.setdefault("build_data", {})
    stage = context.user_data.get("logo_stage")
    if stage == "brief":
        fields = {}
        for line in choice.splitlines():
            label, sep, value = line.partition(":")
            if sep:
                fields[label.strip().casefold()] = value.strip()
        brand = fields.get("brand name") or fields.get("brand") or build_data.get("title", "")
        if not brand:
            await update.effective_message.reply_text("Brand name is required. Please enter it in the Brand name field.")
            return STEP_ASSETS
        context.user_data["logo_brief"] = {
            "brand_name": brand[:120],
            "tagline": fields.get("tagline", "")[:180],
            "industry": fields.get("industry", build_data.get("type", "Business"))[:120],
            "description": fields.get("brand description", fields.get("description", build_data.get("desc", "")))[:900],
        }
        styles = ["minimalist", "luxury", "modern", "abstract", "emblem", "wordmark", "lettermark", "mascot", "geometric", "vintage", "corporate", "creative"]
        rows = [[InlineKeyboardButton(s.title(), callback_data="logo:style:" + s) for s in styles[i:i + 3]] for i in range(0, len(styles), 3)]
        context.user_data["logo_stage"] = "style"
        await update.effective_message.reply_text("Choose the logo style:", reply_markup=InlineKeyboardMarkup(rows))
        return STEP_ASSETS
    if stage == "colours":
        context.user_data.setdefault("logo_brief", {})["colours"] = choice[:180]
        context.user_data["logo_stage"] = "symbol"
        await update.effective_message.reply_text("Describe the symbol or icon you prefer, or type 'Use your judgement'.")
        return STEP_ASSETS
    if stage == "symbol":
        context.user_data.setdefault("logo_brief", {})["symbol_preferences"] = choice[:300]
        context.user_data["logo_stage"] = "instructions"
        await update.effective_message.reply_text("Add any extra design instructions about typography, mood, layout or what to avoid. Type 'None' if there are none.")
        return STEP_ASSETS
    if stage == "instructions":
        context.user_data.setdefault("logo_brief", {})["instructions"] = "" if choice.casefold() in {"none", "skip", "no"} else choice[:700]
        context.user_data["logo_stage"] = "confirmation"
        brief = context.user_data["logo_brief"]
        summary = (
            "📝 **Review your AI logo details**\n\n"
            f"**Brand:** {brief.get('brand_name', '')}\n"
            f"**Tagline:** {brief.get('tagline') or 'Not provided'}\n"
            f"**Industry:** {brief.get('industry', '')}\n"
            f"**Style:** {brief.get('style', 'modern').title()}\n"
            f"**Colours:** {brief.get('colours') or 'AI to choose'}\n"
            f"**Symbol:** {brief.get('symbol_preferences') or 'AI to decide'}\n"
            f"**Extra instructions:** {brief.get('instructions') or 'None'}\n\n"
            "Choose **Send** to generate your logo, **Edit** to add changes, or **Skip logo** to continue without one."
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("📨 Send", callback_data="logo:send"),
            InlineKeyboardButton("✏️ Edit", callback_data="logo:edit"),
        ], [InlineKeyboardButton("⏭️ Skip logo", callback_data="logo:skip")]])
        await update.effective_message.reply_text(summary, reply_markup=keyboard, parse_mode="Markdown")
        return STEP_ASSETS
    if stage == "logo_edit":
        brief = context.user_data.setdefault("logo_brief", {})
        extra = choice[:700]
        existing = brief.get("instructions", "")
        brief["instructions"] = (existing + "\nAdditional requested changes: " + extra).strip() if existing else "Additional requested changes: " + extra
        context.user_data["logo_stage"] = "confirmation"
        summary = (
            "📝 **Updated logo instructions**\n\n"
            f"**Brand:** {brief.get('brand_name', '')}\n"
            f"**Tagline:** {brief.get('tagline') or 'Not provided'}\n"
            f"**Industry:** {brief.get('industry', '')}\n"
            f"**Style:** {brief.get('style', 'modern').title()}\n"
            f"**Colours:** {brief.get('colours') or 'AI to choose'}\n"
            f"**Symbol:** {brief.get('symbol_preferences') or 'AI to decide'}\n"
            f"**Extra instructions:** {brief.get('instructions') or 'None'}\n\n"
            "Choose **Send** to generate your logo, **Edit** to add more changes, or **Skip logo** to continue without one."
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("📨 Send", callback_data="logo:send"),
            InlineKeyboardButton("✏️ Edit", callback_data="logo:edit"),
        ], [InlineKeyboardButton("⏭️ Skip logo", callback_data="logo:skip")]])
        await update.effective_message.reply_text(summary, reply_markup=keyboard, parse_mode="Markdown")
        return STEP_ASSETS
    if stage == "revision":
        context.user_data.pop("logo_stage", None)
        return await _generate_logo_preview(update, context, revision=choice, continue_previous=True)
    if choice == "✨ Generate AI logo":
        if not os.getenv("GEMINI_API_KEY", "").strip():
            await update.effective_message.reply_text("AI logo generation needs a Gemini API key. Add GEMINI_API_KEY to Render's environment variables and redeploy.")
            return STEP_ASSETS
        context.user_data["logo_stage"] = "brief"
        context.user_data["logo_candidates"] = []
        context.user_data["logo_brief"] = {}
        await update.effective_message.reply_text(
            "✨ AI LOGO STUDIO\n\nFill in the brand details below. Tagline is optional.\n\n"
            "Brand name: " + str(build_data.get("title", "")) + "\n"
            "Tagline: \nIndustry: " + str(build_data.get("type", "")) + "\n"
            "Brand description: " + str(build_data.get("desc", "")) + "\n\n"
            "You can edit any of these before sending, or skip the logo at any point.",
            reply_markup=logo_skip_keyboard(include_send=True),
        )
        return STEP_ASSETS
    if choice == "Skip logo":
        context.user_data.pop("logo_stage", None)
        return await _finish_builder_assets(update, context)
    if choice == "📤 Upload logo":
        context.user_data["awaiting_asset_kind"] = "logo"
        await update.effective_message.reply_text("📤 Send your logo now as a photo or image file (PNG, JPG or WEBP). Maximum size: 8 MB.")
        return STEP_ASSETS
    if choice == "✨ Generate hero image":
        data = context.user_data.setdefault("build_data", {})
        data["hero_image_mode"] = "generate"
        data["skip_hero_image"] = False
        data.pop("hero_image_upload", None)
        context.user_data["awaiting_asset_kind"] = "background"
        await update.effective_message.reply_text(
            "Gemini will generate a relevant hero image during the website build. You can still upload a full-site background or build now.",
            reply_markup=ReplyKeyboardMarkup([["📤 Upload background"], ["Skip background", "🚀 Build website"]], resize_keyboard=True, one_time_keyboard=True),
        )
        return STEP_ASSETS
    if choice == "📤 Upload hero image":
        context.user_data["awaiting_asset_kind"] = "hero"
        await update.effective_message.reply_text("📤 Send your hero image now as a photo or image file (JPG, PNG or WEBP). Maximum size: 8 MB.")
        return STEP_ASSETS
    if choice == "Skip hero image":
        data = context.user_data.setdefault("build_data", {})
        data["skip_hero_image"] = True
        data["hero_image_mode"] = "skip"
        data.pop("hero_image_upload", None)
        context.user_data["awaiting_asset_kind"] = "background"
        await update.effective_message.reply_text(
            "⏭️ Hero image skipped. The website will use its design and content without a hero photograph.",
            reply_markup=ReplyKeyboardMarkup([["📤 Upload background"], ["Skip background", "🚀 Build website"]], resize_keyboard=True, one_time_keyboard=True),
        )
        return STEP_ASSETS
    if choice == "📤 Upload background":
        context.user_data["awaiting_asset_kind"] = "background"
        await update.effective_message.reply_text(
            "📤 Send your background image now as a photo or as an image file (JPG, PNG or WEBP). Maximum size: 8 MB."
        )
        return STEP_ASSETS
    if choice == "Skip background":
        context.user_data["awaiting_asset_kind"] = "done"
        await update.effective_message.reply_text("No background image selected. Your colour and design system will still apply throughout the site.", reply_markup=ReplyKeyboardMarkup([["🚀 Build website"]], resize_keyboard=True, one_time_keyboard=True))
        return STEP_ASSETS
    if choice == "🚀 Build website":
        return await publish_built_site(update, context)
    await update.effective_message.reply_text("Upload an image, or choose Generate AI logo, Skip logo, Skip background or Build website.")
    return STEP_ASSETS


async def build_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Clear the active wizard data so the next /build starts cleanly.
    for key in ("build_data", "awaiting_custom_type", "awaiting_custom_items",
                "awaiting_custom_theme", "selected_build_items", "website_details_intake_done", "website_original_prompt"):
        context.user_data.pop(key, None)
    message = update.effective_message
    if message:
        await message.reply_text(
            "❌ Mini-App builder cancelled. You can start again with /build.",
            reply_markup=ReplyKeyboardRemove()
        )
    return ConversationHandler.END

async def miniapp_build_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start the existing builder conversation from a Mini App launch action."""
    if update.callback_query:
        await update.callback_query.answer()
    return await build_start(update, context)


async def tg_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Open the Mini App dashboard from the Telegram command menu."""
    message = update.effective_message
    base_url = get_public_site_base_url()
    if not base_url:
        await message.reply_text("The Mini App is temporarily unavailable because its public URL is not configured.")
        return
    miniapp_url = f"{base_url.rstrip('/')}/miniapp"
    await message.reply_text(
        "🚀 Open your Shadowsmeinbot Mini App dashboard:",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🚀 Open Mini App", web_app=WebAppInfo(url=miniapp_url))
        ]]),
    )


async def tg_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    launch_action = context.args[0].lower() if context.args else ""
    if launch_action == "build":
        await message.reply_text(
            "Ready to create something? Tap below to launch the website builder.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🚀 Start building", callback_data="miniapp:build")
            ]]),
        )
        return
    if launch_action == "myapps":
        return await tg_myapps(update, context)
    if launch_action == "edit":
        return await tg_edit(update, context)
    if launch_action == "crypto":
        return await tg_crypto(update, context)
    if launch_action == "social":
        return await tg_social_media(update, context)
    if launch_action == "help":
        return await tg_help(update, context)

    miniapp_url = f"{get_public_site_base_url()}/miniapp" if get_public_site_base_url() else ""
    keyboard = []
    if miniapp_url:
        keyboard.append([InlineKeyboardButton("🚀 Open Mini App", web_app=WebAppInfo(url=miniapp_url))])
    keyboard.append([InlineKeyboardButton("🌐 Build a Website", callback_data="miniapp:build")])
    await message.reply_text(
        "👋 Welcome to Shadowsmeinbot!\\n\\n"
        "Your all-in-one AI assistant is ready to help you create, explore and build.\\n\\n"
        "🤖 AI chat and assistance\\n"
        "🎨 Image and logo generation\\n"
        "🌐 Website and web-app creation\\n"
        "💹 Cryptocurrency price lookups\\n"
        "📱 Social media tools\\n\\n"
        "Type /help to see the available commands.\\n"
        "🚀 Welcome aboard!",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def tg_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 **Cloud Bot & Interactive Web Studio**\n\n"
        "🔒 **Owner-only commands**\n"
        "🧭 `/miniapp` — Open the Mini App dashboard\n"
        "🛠 /build — Launch the Mini-App Builder (guided or paste a prompt)\n"
        "📚 `/myapps` — View your saved Mini-Apps\n"
        "✏️ `/edit` — Edit a saved Mini-App\n"
        "❌ `/cancel` — Cancel your active builder wizard\n\n"
        "🌍 **Available commands**\n"
        "💵 `/crypto <ticker>` — Crypto spot price\n"
        "ℹ️ `/help` — Show commands",
        parse_mode="Markdown"
    )

async def tg_social_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return await update.effective_message.reply_text("Unable to identify your Telegram account.")
    args = list(context.args or [])
    if args == ["social"]:
        args = []
    if args and args[0].lower() == "idea":
        raw = " ".join(args[1:])
        parts = raw.split("|", 1)
        head = parts[0].strip().split() if parts else []
        if len(head) != 2 or len(parts) != 2:
            return await update.effective_message.reply_text("Usage: /sm idea <brand_id> <platform> | <topic>")
        brands = social_manager.list_brands("telegram", user.id)
        brand = next((item for item in brands if item["id"] == head[0]), None)
        if not brand:
            return await update.effective_message.reply_text("Brand not found in your workspace.")
        try:
            from bot_core import generate_ai_response
            prompt = (
                "Write a natural, platform-appropriate social media caption. Avoid invented claims. "
                f"Brand: {brand['name']}; niche: {brand['niche']}; audience: {brand['audience']}; "
                f"platform: {head[1]}; topic: {parts[1].strip()}. Return only the caption."
            )
            caption = await asyncio.to_thread(generate_ai_response, prompt)
            if caption.startswith(("AI Error:", "Error:")):
                return await update.effective_message.reply_text(caption[:3500])
            draft_id = social_manager.create_draft("telegram", user.id, head[0], head[1], caption)
            return await update.effective_message.reply_text(f"AI draft saved: {draft_id}. Review it with /sm drafts. It has not been published.")
        except Exception as exc:
            return await update.effective_message.reply_text(f"AI draft failed: {type(exc).__name__}. Check the AI configuration.")
    result = social_manager.handle_command("telegram", user.id, args)
    await update.effective_message.reply_text(result[:4000])


CRYPTO_POPULAR_COINS = [
    ("Bitcoin", "btc-bitcoin", "BTC"), ("Ethereum", "eth-ethereum", "ETH"),
    ("Tether", "usdt-tether", "USDT"), ("BNB", "bnb-binance-coin", "BNB"),
    ("XRP", "xrp-xrp", "XRP"), ("Solana", "sol-solana", "SOL"),
    ("Dogecoin", "doge-dogecoin", "DOGE"), ("Cardano", "ada-cardano", "ADA"),
    ("TRON", "trx-tron", "TRX"), ("Shiba Inu", "shib-shiba-inu", "SHIB"),
]


def crypto_menu_keyboard():
    rows = []
    for i in range(0, len(CRYPTO_POPULAR_COINS), 2):
        rows.append([
            InlineKeyboardButton(f"{name} ({symbol})", callback_data=f"crypto:coin:{coin_id}")
            for name, coin_id, symbol in CRYPTO_POPULAR_COINS[i:i + 2]
        ])
    rows.append([InlineKeyboardButton("🔎 Search any other coin", callback_data="crypto:search")])
    return InlineKeyboardMarkup(rows)


def crypto_price_text(coin, price):
    symbol = str(coin.get("symbol", "")).upper()
    value = f"{price:,.10f}".rstrip("0").rstrip(".")
    if "." not in value:
        value += ".00"
    return f"💵 {coin.get('name', 'Coin')} ({symbol}): ${value} USD"


async def send_crypto_price(message, coin_id, coin_name="this coin", coin_symbol=""):
    try:
        price = await asyncio.to_thread(fetch_crypto_price_by_id, coin_id)
        if price is None:
            await message.edit_text(f"⚠️ {coin_name} was found, but its USD price is currently unavailable.")
            return
        await message.edit_text(crypto_price_text({"name": coin_name, "symbol": coin_symbol}, price),
                                reply_markup=InlineKeyboardMarkup([[
                                    InlineKeyboardButton("⬅️ Back to coins", callback_data="crypto:menu")
                                ]]))
    except requests.RequestException as exc:
        print(f"[!] Crypto provider request failed: {type(exc).__name__}: {exc}")
        await message.edit_text("⚠️ The crypto price service is temporarily unavailable. Please try again shortly.")
    except Exception as exc:
        print(f"[!] Crypto lookup failed: {type(exc).__name__}: {exc}")
        await message.edit_text("⚠️ I couldn't complete that crypto lookup. Please try again shortly.")


async def crypto_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = (query.data or "").split(":")
    if len(action) == 2 and action[1] == "menu":
        return await query.edit_message_text("💹 Choose a cryptocurrency:", reply_markup=crypto_menu_keyboard())
    if len(action) == 2 and action[1] == "search":
        return await query.edit_message_text(
            "🔎 To search the full supported coin catalogue, send the coin name, ticker or ID with the command.\n"
            "Example: /crypto pepe"
        )
    if len(action) == 3 and action[1] == "coin":
        coin_id = action[2]
        coin = next((item for item in CRYPTO_POPULAR_COINS if item[1] == coin_id), None)
        if not coin:
            return await query.edit_message_text("That coin option is no longer available.")
        status = await query.edit_message_text(f"🔎 Fetching {coin[0]} price…")
        return await send_crypto_price(status, coin_id, coin[0], coin[2])


async def tg_crypto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allow_command_request("telegram", update.effective_user.id if update.effective_user else None, "crypto"):
        return await update.effective_message.reply_text("Please slow down and try again in a minute.")
    launch_args = list(context.args or [])
    if launch_args == ["crypto"]:
        launch_args = []
    query = " ".join(launch_args).strip()
    if not query:
        return await update.effective_message.reply_text(
            "💹 Choose a coin below, or search the full catalogue.",
            reply_markup=crypto_menu_keyboard()
        )
    status = await update.effective_message.reply_text("🔎 Searching the cryptocurrency catalogue…")
    try:
        resolved = await asyncio.to_thread(resolve_crypto_coin, query)
        if resolved["status"] == "ambiguous":
            keyboard = [[InlineKeyboardButton(
                f"{coin.get('name', 'Unknown')} ({str(coin.get('symbol', '')).upper()})",
                callback_data=f"crypto:coin:{coin['id']}"
            )] for coin in resolved["matches"] if coin.get("id")]
            return await status.edit_text(
                "I found several matching assets. Choose the correct one:",
                reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None
            )
        if resolved["status"] == "not_found":
            return await status.edit_text(
                f"❌ I couldn't find “{query}” in the supported coin catalogue. Try the full coin name or ticker."
            )
        if resolved["status"] != "ok":
            return await status.edit_text("Please enter a cryptocurrency name, ticker or coin ID.")
        coin = resolved["coin"]
        price = await asyncio.to_thread(fetch_crypto_price_by_id, coin["id"])
        if price is None:
            return await status.edit_text(
                f"⚠️ {coin.get('name', query)} was found, but its USD price is currently unavailable."
            )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ Back to coins", callback_data="crypto:menu")
        ]])
        await status.edit_text(crypto_price_text(coin, price), reply_markup=keyboard)
    except requests.RequestException as exc:
        print(f"[!] Crypto provider request failed: {type(exc).__name__}: {exc}")
        await status.edit_text("⚠️ The crypto price service is temporarily unavailable. Please try again shortly.")
    except Exception as exc:
        print(f"[!] Crypto lookup failed: {type(exc).__name__}: {exc}")
        await status.edit_text("⚠️ I couldn't complete that crypto lookup. Please try again shortly.")

if __name__ == "__main__":
    port = int(os.getenv("PORT", 10000))
    uvicorn.run("cloud_bot:api_app", host="0.0.0.0", port=port)