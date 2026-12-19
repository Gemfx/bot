import os
import re
import uuid
import time
import asyncio
import json
from contextlib import asynccontextmanager

from dotenv import load_dotenv
import requests
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse

from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    ApplicationBuilder,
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

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ALLOWED_USERS = [x.strip() for x in os.getenv("ALLOWED_USERS", "").split(",") if x.strip()]

TELEGRAM_OWNER_IDS = set(ALLOWED_USERS)
if os.getenv("TELEGRAM_OWNER_ID", "").strip():
    TELEGRAM_OWNER_IDS.add(os.getenv("TELEGRAM_OWNER_ID").strip())

def is_telegram_owner(user_id) -> bool:
    return bool(user_id is not None and TELEGRAM_OWNER_IDS and str(user_id) in TELEGRAM_OWNER_IDS)

TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "1234567"))
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "f72565d820fde421d56172f2261dadd4")
MINING_BOT_USERNAMES = [b.strip() for b in os.getenv("MINING_BOT_USERNAME", "@UltrawalletTrade_Bot,@ATF_AIRDROP_bot").split(",") if b.strip()]

STATUS_COMMAND = "/claim"
MINING_STATUS_STORE = {}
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
    response = requests.request(method, url, headers=headers, timeout=30, **kwargs)
    response.raise_for_status()
    return response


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


def download_site_from_supabase(site_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site_id):
        raise ValueError("Invalid Mini-App site ID.")
    response = supabase_storage_request("GET", f"sites/{site_id}.html")
    # Supabase may omit a charset; requests can then decode non-ASCII HTML incorrectly.
    # The builder uploads UTF-8 bytes, so decode explicitly as UTF-8 for verification.
    return response.content.decode("utf-8")


def ensure_site_file_available(site_id: str) -> str:
    file_path = os.path.join(GENERATED_SITES_DIR, f"{site_id}.html")
    if os.path.exists(file_path):
        return file_path
    html_code = download_site_from_supabase(site_id)
    with open(file_path, "w", encoding="utf-8") as handle:
        handle.write(html_code)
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
COINGECKO_COIN_CATALOGUE = []
COINGECKO_CATALOGUE_FETCHED_AT = 0

STEP_TYPE, STEP_TITLE, STEP_DESC, STEP_ITEMS, STEP_THEME = range(5)

DYNAMIC_CONFIG = {
    "polling_interval": 900,
    "auto_claim_enabled": True,
    "active_bots": list(MINING_BOT_USERNAMES)
}

telethon_client_one = None
tg_app_global = None
discord_bot_global = None
discord_task = None

TICKER_MAP = {
    "usdt": "tether", "btc": "bitcoin", "eth": "ethereum",
    "sol": "solana", "bnb": "binancecoin", "xrp": "ripple",
    "doge": "dogecoin", "ada": "cardano"
}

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
    global tg_app_global, telethon_client_one

    if TELEGRAM_TOKEN:
        tg_app_global = ApplicationBuilder().token(TELEGRAM_TOKEN).request(HTTPXRequest(connect_timeout=30.0, read_timeout=30.0)).build()

        build_conv = ConversationHandler(
            entry_points=[CommandHandler(["build", "BUILD"], build_start)],
            states={
                STEP_TYPE:  [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_type)],
                STEP_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_title)],
                STEP_DESC:  [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_desc)],
                STEP_ITEMS: [CallbackQueryHandler(crypto_coin_callback, pattern=r"^cc:"), CallbackQueryHandler(build_item_callback, pattern=r"^bi:"), MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_items)],
                STEP_THEME: [MessageHandler(filters.TEXT & ~filters.COMMAND, build_step_theme)],
            },
            fallbacks=[CommandHandler(["cancel", "CANCEL"], build_cancel)],
        )

        tg_app_global.add_handler(build_conv)
        tg_app_global.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_order))
        tg_app_global.add_handler(CommandHandler(["help", "HELP"], tg_help))
        tg_app_global.add_handler(CommandHandler(["crypto", "CRYPTO"], tg_crypto))
        tg_app_global.add_handler(CommandHandler(["myapps", "MYAPPS"], tg_myapps))

        await tg_app_global.initialize()
        await tg_app_global.start()

        tg_menu = [
            BotCommand("build", "Interactive Mini-App Builder"),
            BotCommand("myapps", "View your saved Mini-Apps"),
            BotCommand("cancel", "Cancel Current Build"),
            BotCommand("crypto", "Crypto Price Lookup"),
            BotCommand("help", "Show Commands"),
        ]
        await tg_app_global.bot.set_my_commands(tg_menu)
        await tg_app_global.updater.start_polling(drop_pending_updates=True)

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
    if session_one:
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

    print("[+] Cloud Bot & Interactive Builder started.")
    yield

    if discord_bot_global and not discord_bot_global.is_closed():
        await discord_bot_global.close()
    if discord_task:
        try:
            await discord_task
        except Exception as e:
            print(f"[!] Discord companion stopped: {e}")

    if tg_app_global:
        await tg_app_global.updater.stop()
        await tg_app_global.stop()
        await tg_app_global.shutdown()

api_app = FastAPI(title="Cloud Bot & Interactive Web Studio API", lifespan=lifespan)

@api_app.get("/", response_class=JSONResponse)
def root():
    return {"status": "online", "service": "Cloud Bot & Interactive Builder Active"}

@api_app.get("/apps/{site_id}", response_class=HTMLResponse)
async def serve_generated_app(site_id: str):
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", site_id)
    file_path = os.path.join(GENERATED_SITES_DIR, f"{safe_id}.html")
    if os.path.exists(file_path):
        return FileResponse(file_path, media_type="text/html")
    try:
        restored_path = await asyncio.to_thread(ensure_site_file_available, safe_id)
        return FileResponse(restored_path, media_type="text/html")
    except Exception as exc:
        print(f"[!] Could not restore Mini-App {safe_id} from Supabase: {exc}")
        raise HTTPException(status_code=404, detail="Generated Web App not found in local storage or Supabase.")

@api_app.get("/api/mining-status")
async def get_mining_status():
    return {"status": "online", "accounts": MINING_STATUS_STORE}


def render_storefront(data: dict) -> str:
    """Responsive storefront with a cart and Telegram order submission."""
    from html import escape
    import json

    title_raw = str(data.get("title") or "My Store")
    desc_raw = str(data.get("desc") or "Discover our collection.")
    title = escape(title_raw)
    desc = escape(desc_raw)
    theme = data.get("theme", "emerald")
    accent = "#" + {"emerald": "10b981", "blue": "0ea5e9", "purple": "a855f7", "gold": "f59e0b"}.get(theme, "10b981")
    products = []
    for raw in str(data.get("items", "")).split(","):
        raw = raw.strip()
        if not raw:
            continue
        if "-" in raw:
            name, price = [part.strip() for part in raw.split("-", 1)]
        elif ":" in raw:
            name, price = [part.strip() for part in raw.split(":", 1)]
        else:
            name, price = raw, "Contact for price"
        products.append({"name": name, "price": price})
    if not products:
        products = [{"name": "Featured Product", "price": "Contact for price"}]
    product_json = json.dumps(products, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    title_json = json.dumps(title_raw, ensure_ascii=False).replace("<", "\\u003c")
    page = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#171717"><title>__STORE_TITLE__</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--accent:__STORE_ACCENT__;--ink:#171717;--muted:#777;--paper:#f7f6f2;--line:#e9e7e1}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font-family:Arial,sans-serif}
button{font:inherit;cursor:pointer}.announcement{background:#171717;color:white;text-align:center;padding:10px;font-size:11px;letter-spacing:1.5px;text-transform:uppercase}
header{background:white;border-bottom:1px solid var(--line)}.nav{max-width:1160px;margin:auto;padding:22px 24px;display:flex;align-items:center;justify-content:space-between}
.brand{font: bold 26px Georgia,serif}.navlinks{display:flex;gap:25px;font-size:12px;text-transform:uppercase;letter-spacing:1px;color:#555}
.cart-button{border:1px solid #ddd;background:white;border-radius:30px;padding:10px 16px;font-size:12px;font-weight:bold}
.hero{max-width:1160px;margin:auto;padding:70px 24px 60px;display:grid;grid-template-columns:1.1fr .9fr;align-items:center;gap:40px}
.eyebrow{font-size:11px;letter-spacing:2px;text-transform:uppercase;color:var(--accent);font-weight:bold}
h1{font:clamp(42px,6vw,76px)/1.02 Georgia,serif;letter-spacing:-2px;margin:16px 0}.hero p{max-width:480px;color:#666;line-height:1.8;font-size:15px}
.hero-art{min-height:300px;border-radius:4px;background:radial-gradient(circle at 70% 30%,#fff,#e9e4d9 45%,#c9c1b2);display:flex;align-items:center;justify-content:center;position:relative;overflow:hidden}
.hero-art:before{content:"";position:absolute;border:1px solid #ffffff99;border-radius:50%;width:260px;height:260px}.hero-mark{font:34px Georgia,serif;letter-spacing:4px;color:#4a463e;z-index:1;text-align:center;padding:20px}
.section{max-width:1160px;margin:auto;padding:20px 24px 75px}.section-head{margin-bottom:25px}.section h2{font:38px Georgia,serif;margin:0}.section-sub{color:var(--muted);font-size:13px;margin-top:8px}
.products{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:22px}.product{background:white;border:1px solid var(--line);padding:12px;transition:.2s}.product:hover{transform:translateY(-4px);box-shadow:0 15px 35px #0000000d}
.product-art{height:210px;background:linear-gradient(145deg,#eeece6,#d9d4ca);display:flex;align-items:center;justify-content:center;color:#8a8378;font:italic 24px Georgia,serif}
.product-info{padding:15px 4px 5px}.product-name{font:21px Georgia,serif;margin:0 0 12px}.product-bottom{display:flex;align-items:center;justify-content:space-between;gap:10px}
.price{font-size:13px;font-weight:bold}.add{border:0;background:var(--ink);color:white;padding:11px 14px;font-size:11px;text-transform:uppercase;letter-spacing:1px;font-weight:bold}.add:hover{background:var(--accent)}
.footer{background:#171717;color:white;padding:35px 24px;text-align:center}.footer strong{font:25px Georgia,serif}.footer p{font-size:12px;color:#aaa;line-height:1.7}
.overlay{display:none;position:fixed;inset:0;background:#0008;z-index:5}.overlay.open{display:block}.drawer{position:fixed;right:0;top:0;height:100%;width:min(440px,100%);background:white;z-index:6;padding:25px;transform:translateX(105%);transition:transform .25s;overflow:auto}.drawer.open{transform:translateX(0)}
.drawer-head{display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid var(--line);padding-bottom:18px}.drawer h3{font:28px Georgia,serif;margin:0}.close{border:0;background:none;font-size:25px}
.cart-line{display:grid;grid-template-columns:1fr auto;gap:10px;padding:18px 0;border-bottom:1px solid var(--line)}.cart-line small{display:block;color:var(--muted);margin-top:5px}
.qty{display:flex;align-items:center;gap:10px;margin-top:10px}.qty button{border:1px solid #ddd;background:white;width:27px;height:27px}
.total{display:flex;justify-content:space-between;font-weight:bold;padding:20px 0}.checkout{width:100%;border:0;background:var(--accent);color:white;padding:15px;font-weight:bold;text-transform:uppercase;letter-spacing:1px}
.empty{color:var(--muted);text-align:center;padding:45px 10px;font-size:14px}.checkout-note{color:#777;font-size:11px;line-height:1.6;margin-top:12px}
@media(max-width:720px){.nav{padding:17px}.navlinks{display:none}.hero{grid-template-columns:1fr;padding:50px 20px 35px;gap:25px}.hero-art{min-height:190px}.section{padding:15px 20px 55px}.products{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.product-art{height:155px}.product-name{font-size:18px}.product-bottom{align-items:flex-start;flex-direction:column}.add{width:100%}.section h2{font-size:31px}}
@media(max-width:390px){.products{grid-template-columns:1fr}.product-art{height:200px}}
</style></head><body>
<div class="announcement">A little something special, just for you</div>
<header><nav class="nav"><div class="brand">__STORE_TITLE__</div><div class="navlinks"><span>Home</span><span>Collection</span><span>About</span></div><button class="cart-button" onclick="openCart()">Bag <span id="cart-count">0</span></button></nav></header>
<main><section class="hero"><div><div class="eyebrow">Welcome to our store</div><h1>Find your<br>next favourite.</h1><p>__STORE_DESC__</p></div><div class="hero-art"><div class="hero-mark">__STORE_TITLE__</div></div></section>
<section class="section"><div class="section-head"><h2>Our Collection</h2><div class="section-sub">Thoughtfully selected. Made to be yours.</div></div><div class="products" id="products"></div></section></main>
<footer class="footer"><strong>__STORE_TITLE__</strong><p>__STORE_DESC__<br>Thank you for shopping with us.</p></footer>
<div class="overlay" id="overlay" onclick="closeCart()"></div><aside class="drawer" id="drawer"><div class="drawer-head"><h3>Your Bag</h3><button class="close" onclick="closeCart()">×</button></div><div id="cart-items"></div><div class="total"><span>Subtotal</span><span id="subtotal">—</span></div><button class="checkout" onclick="checkout()">Send order</button><p class="checkout-note">Your order request will be sent to the store owner through Telegram. Payment arrangements can be confirmed after the order is received.</p></aside>
<script>
const products = __STORE_PRODUCTS__;
const storeTitle = __STORE_TITLE_JSON__;
const cart = [];
function esc(v){return String(v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function renderProducts(){document.getElementById('products').innerHTML=products.map((p,i)=>'<article class="product"><div class="product-art">✦</div><div class="product-info"><h3 class="product-name">'+esc(p.name)+'</h3><div class="product-bottom"><span class="price">'+esc(p.price)+'</span><button class="add" onclick="addToCart('+i+')">Add to bag</button></div></div></article>').join('');}
function addToCart(i){const x=cart.find(v=>v.index===i);if(x)x.qty++;else cart.push({index:i,qty:1});renderCart();openCart();}
function changeQty(i,d){const x=cart.find(v=>v.index===i);if(!x)return;x.qty+=d;if(x.qty<1)cart.splice(cart.indexOf(x),1);renderCart();}
function renderCart(){document.getElementById('cart-count').textContent=cart.reduce((n,x)=>n+x.qty,0);const area=document.getElementById('cart-items');if(!cart.length){area.innerHTML='<div class="empty">Your bag is waiting for something lovely.</div>';document.getElementById('subtotal').textContent='—';return;}area.innerHTML=cart.map(x=>'<div class="cart-line"><div><strong>'+esc(products[x.index].name)+'</strong><small>'+esc(products[x.index].price)+'</small><div class="qty"><button onclick="changeQty('+x.index+',-1)">−</button><span>'+x.qty+'</span><button onclick="changeQty('+x.index+',1)">+</button></div></div><strong>'+x.qty+' ×</strong></div>').join('');document.getElementById('subtotal').textContent='Calculated at confirmation';}
function openCart(){document.getElementById('drawer').classList.add('open');document.getElementById('overlay').classList.add('open');}
function closeCart(){document.getElementById('drawer').classList.remove('open');document.getElementById('overlay').classList.remove('open');}
function checkout(){if(!cart.length){alert('Your bag is empty. Add a product first.');return;}const order={type:'store_order',store:storeTitle,items:cart.map(x=>({name:products[x.index].name,price:products[x.index].price,quantity:x.qty})),created_at:new Date().toISOString()};const tg=window.Telegram&&window.Telegram.WebApp;if(tg&&tg.initData){tg.sendData(JSON.stringify(order));}else{const summary=storeTitle+' order\n'+order.items.map(x=>x.quantity+' x '+x.name+' - '+x.price).join('\n');if(navigator.clipboard){navigator.clipboard.writeText(summary).then(()=>alert('Order summary copied. Open this store in Telegram to submit it.'),()=>alert(summary));}else alert(summary+'\n\nOpen this store in Telegram to submit it.');}}
renderProducts();renderCart();const tg=window.Telegram&&window.Telegram.WebApp;if(tg){tg.ready();tg.expand();}
</script></body></html>"""
    return (page.replace("__STORE_TITLE__", title)
                .replace("__STORE_DESC__", desc)
                .replace("__STORE_ACCENT__", accent)
                .replace("__STORE_PRODUCTS__", product_json)
                .replace("__STORE_TITLE_JSON__", title_json))



def render_interactive_webapp(data: dict) -> str:
    if data.get("type", "store") == "store":
        return render_storefront(data)
    app_type = data.get("type", "store")
    title = data.get("title", "My Mini-App")
    desc = data.get("desc", "Welcome to our Telegram Mini-App")
    raw_items = data.get("items", "")
    theme_key = data.get("theme", "emerald")

    palette = THEME_PALETTES.get(theme_key, THEME_PALETTES["emerald"])
    c = palette["accent"]
    rgb = palette["hex"]
    parsed_items = raw_items if isinstance(raw_items, list) else [x.strip() for x in raw_items.split(",") if x.strip()]
    crypto_script = ""
    app_copy = {
        "crypto": {"eyebrow": "DIGITAL ASSET EXPERIENCE", "headline": "Explore your crypto vault.", "section": "Your Vault & Pools", "status": "VAULT ACTIVE"},
        "booking": {"eyebrow": "SIMPLE ONLINE SCHEDULING", "headline": "Make time for what matters.", "section": "Available Services", "status": "BOOKINGS OPEN"},
        "portfolio": {"eyebrow": "PERSONAL BRAND & WORK", "headline": "Ideas, work, and impact.", "section": "What I Offer", "status": "AVAILABLE"},
    }
    copy = app_copy.get(app_type, {"eyebrow": "WELCOME", "headline": title, "section": "Explore", "status": "LIVE"})

    if app_type == "store":
        cards = []
        if not parsed_items:
            parsed_items = ["Featured Item 1 - $50", "Featured Item 2 - $75"]
        for item in parsed_items:
            if "-" in item:
                name, price = [p.strip() for p in item.split("-", 1)]
            elif ":" in item:
                name, price = [p.strip() for p in item.split(":", 1)]
            else:
                name, price = item, "$25.00"
            cards.append(f"""
            <div class="bg-gray-900 border border-{c}-500/30 rounded-xl p-3 text-left flex flex-col justify-between">
                <div>
                    <div class="text-xs text-white font-bold">{name}</div>
                    <div class="text-{c}-400 text-xs font-semibold mt-1">{price}</div>
                </div>
                <button onclick="orderItem('{name}', '{price}')" class="mt-3 w-full py-1.5 bg-{c}-500 hover:bg-{c}-400 text-gray-950 font-bold rounded-lg text-xs transition">
                    Order Now
                </button>
            </div>""")
        body_section = f'<div class="grid grid-cols-2 gap-3">{"".join(cards)}</div>'

    elif app_type == "crypto":
        if not parsed_items:
            parsed_items = [
                {"id": "bitcoin", "name": "Bitcoin", "symbol": "BTC"},
                {"id": "ethereum", "name": "Ethereum", "symbol": "ETH"},
                {"id": "solana", "name": "Solana", "symbol": "SOL"},
            ]
        coin_records = []
        for coin in parsed_items:
            if isinstance(coin, dict):
                coin_records.append({
                    "id": str(coin.get("id", "")),
                    "name": str(coin.get("name", coin.get("symbol", "Unknown"))),
                    "symbol": str(coin.get("symbol", "")).upper(),
                })
            else:
                symbol = str(coin).strip()
                coin_records.append({"id": symbol.lower(), "name": symbol.upper(), "symbol": symbol.upper()})
        crypto_data = json.dumps(coin_records, ensure_ascii=False).replace("<", "\\u003c")
        body_section = f"""
        <div class="space-y-3">
            <input id="coin-search" type="search" placeholder="Search supported coins..." class="w-full rounded-xl bg-gray-900 border border-{c}-500/30 px-4 py-3 text-sm text-white outline-none">
            <div class="flex justify-between text-[11px] text-gray-400"><span id="coin-count"></span><span>CoinGecko catalogue</span></div>
            <div id="crypto-list" class="space-y-2"></div>
            <div class="flex items-center justify-between gap-3">
                <button id="coin-prev" class="rounded-lg bg-gray-800 px-4 py-2 text-xs text-white">Previous</button>
                <span id="coin-page" class="text-xs text-gray-400"></span>
                <button id="coin-next" class="rounded-lg bg-gray-800 px-4 py-2 text-xs text-white">Next</button>
            </div>
        </div>"""
        crypto_script = """
        const allCoins = __COIN_DATA__;
        const coinSearch = document.getElementById('coin-search');
        const coinList = document.getElementById('crypto-list');
        const pageSize = 25;
        let page = 0;
        let filtered = allCoins;
        function renderCoins() {
            const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
            page = Math.min(page, pages - 1);
            coinList.innerHTML = '';
            filtered.slice(page * pageSize, (page + 1) * pageSize).forEach(coin => {
                const card = document.createElement('div');
                card.className = 'bg-gray-900 border border-__ACCENT__-500/30 rounded-xl p-3.5 flex items-center justify-between gap-3';
                const info = document.createElement('div');
                info.className = 'min-w-0 text-left';
                const name = document.createElement('div');
                name.className = 'text-sm font-bold text-white truncate';
                name.textContent = coin.name;
                const symbol = document.createElement('div');
                symbol.className = 'text-[11px] text-gray-400 uppercase';
                symbol.textContent = coin.symbol + ' · ' + coin.id;
                info.append(name, symbol);
                const button = document.createElement('button');
                button.className = 'shrink-0 rounded-lg bg-__ACCENT__-500 px-3 py-2 text-[11px] font-bold text-gray-950';
                button.textContent = 'View asset';
                button.onclick = () => alert(coin.name + ' (' + coin.symbol + ')');
                card.append(info, button);
                coinList.append(card);
            });
            document.getElementById('coin-count').textContent = filtered.length.toLocaleString() + ' supported assets';
            document.getElementById('coin-page').textContent = 'Page ' + (page + 1) + ' of ' + pages;
            document.getElementById('coin-prev').disabled = page === 0;
            document.getElementById('coin-next').disabled = page >= pages - 1;
        }
        coinSearch.addEventListener('input', () => {
            filtered = allCoins.filter(coin => (coin.name + ' ' + coin.symbol + ' ' + coin.id).toLowerCase().includes(coinSearch.value.toLowerCase()));
            page = 0;
            renderCoins();
        });
        document.getElementById('coin-prev').onclick = () => { page = Math.max(0, page - 1); renderCoins(); };
        document.getElementById('coin-next').onclick = () => { page += 1; renderCoins(); };
        renderCoins();
        """.replace("__COIN_DATA__", crypto_data).replace("__ACCENT__", c)
    elif app_type == "booking":
        if not parsed_items:
            parsed_items = ["Standard Session - $30", "VIP Consultation - $80"]
        rows = []
        for srv in parsed_items:
            if "-" in srv:
                name, price = [p.strip() for p in srv.split("-", 1)]
            else:
                name, price = srv, "Book Slot"
            rows.append(f"""
            <div class="bg-gray-900 border border-{c}-500/30 rounded-xl p-3.5 flex justify-between items-center">
                <div class="text-left">
                    <div class="text-xs font-bold text-white">{name}</div>
                    <div class="text-[11px] text-{c}-400">{price}</div>
                </div>
                <button onclick="orderItem('{name}', '{price}')" class="px-3 py-1.5 bg-{c}-500 text-gray-950 font-bold rounded-lg text-xs">
                    Book
                </button>
            </div>""")
        body_section = f'<div class="space-y-2.5">{"".join(rows)}</div>'

    else:
        if not parsed_items:
            parsed_items = ["Fast Delivery", "24/7 Support", "Verified Quality"]
        badges = "".join([
            f'<div class="bg-gray-900 border border-{c}-500/30 rounded-xl p-3 text-left text-xs text-white">✦ {feat}</div>'
            for feat in parsed_items
        ])
        body_section = f"""
        <div class="space-y-2">{badges}</div>
        <button onclick="alert('Contact request sent!')" class="w-full py-3 bg-{c}-500/20 border border-{c}-500 text-{c}-300 font-bold rounded-xl text-xs uppercase tracking-wider">
            Get In Touch
        </button>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://telegram.org/js/telegram-web-app.js"></script>
    <style>.app-glow {{ box-shadow: 0 0 22px rgba({rgb}, 0.18); }}</style>
</head>
<body class="bg-gray-950 text-{c}-400 min-h-screen font-sans p-4 flex flex-col items-center justify-between">
    <div class="max-w-md w-full space-y-4">
        <div class="bg-gray-900 border border-{c}-500/30 rounded-2xl p-4 app-glow text-left">
            <div class="text-[10px] uppercase tracking-[.22em] text-{c}-400 font-bold">{copy["eyebrow"]}</div>
            <h1 class="text-2xl font-bold text-white tracking-tight mt-2">{copy["headline"]}</h1>
            <p class="text-xs text-gray-400 mt-2">{desc}</p>
            <span class="inline-block mt-4 bg-{c}-500/10 border border-{c}-500/40 px-2.5 py-1 rounded-full text-[10px] text-{c}-400 font-bold">{copy["status"]}</span>
        </div>
        <h2 class="text-sm font-bold uppercase tracking-wider text-white pt-2">{copy["section"]}</h2>
        {body_section}
    </div>
    <div class="max-w-md w-full mt-6">
        <button onclick="Telegram.WebApp.close()" class="w-full py-3 bg-{c}-500 hover:bg-{c}-400 text-gray-950 font-bold rounded-xl transition uppercase tracking-wider text-xs">
            Close Mini-App
        </button>
    </div>
    <script>
        const tg = window.Telegram?.WebApp;
        if (tg) {{ tg.ready(); tg.expand(); }}
        function orderItem(name, price) {{ alert("✅ Selected: " + name + " (" + price + ")"); }}
        {crypto_script}
    </script>
</body>
</html>"""

def fetch_pair_price(symbol: str, asset_type: str = "crypto") -> float | None:
    symbol_clean = symbol.lower().strip()
    try:
        if asset_type == "crypto":
            symbol_clean = TICKER_MAP.get(symbol_clean, symbol_clean)
            url = f"https://api.coingecko.com/api/v3/simple/price?ids={symbol_clean}&vs_currencies=usd"
            res = requests.get(url, timeout=5).json()
            if symbol_clean in res:
                return float(res[symbol_clean]["usd"])
    except Exception as e:
        print(f"[!] Price fetch error: {e}")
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
    """Forward Mini-App order requests to the configured bot owner."""
    message = update.effective_message
    if not message or not message.web_app_data:
        return
    import json
    try:
        order = json.loads(message.web_app_data.data)
        if order.get("type") != "store_order" or not isinstance(order.get("items"), list):
            raise ValueError("Invalid order payload")
        lines = [
            "🛍️ New store order request",
            f"Store: {str(order.get('store', 'Store'))[:100]}",
            f"Customer Telegram ID: {update.effective_user.id if update.effective_user else 'Unknown'}",
            "",
        ]
        for item in order["items"][:50]:
            name = str(item.get("name", "Item"))[:100]
            price = str(item.get("price", "Price not listed"))[:50]
            quantity = max(1, min(int(item.get("quantity", 1)), 99))
            lines.append(f"• {quantity} × {name} — {price}")
        sent = False
        for owner_id in TELEGRAM_OWNER_IDS:
            try:
                await context.bot.send_message(chat_id=int(owner_id), text="\n".join(lines))
                sent = True
            except Exception as exc:
                print(f"[!] Could not forward Mini-App order to owner {owner_id}: {exc}")
        if sent:
            await message.reply_text("✅ Your order request has been sent to the store. The owner will follow up with you.")
        else:
            await message.reply_text("We couldn't deliver your order request right now. Please try again later.")
    except Exception as exc:
        print(f"[!] Invalid Mini-App order: {exc}")
        await message.reply_text("Sorry, we couldn't process that order. Please try again.")


def load_saved_projects() -> list:
    # Supabase is authoritative when configured; local JSON is only a cache/fallback.
    if supabase_storage_configured():
        try:
            data = download_projects_index()
            temp_path = PROJECTS_INDEX_PATH + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp_path, PROJECTS_INDEX_PATH)
            return data
        except requests.RequestException as exc:
            # A missing index is normal on the first build; use local cache if present.
            if getattr(exc.response, "status_code", None) != 404:
                print(f"[!] Could not load project index from Supabase: {exc}")
        except Exception as exc:
            print(f"[!] Could not load project index from Supabase: {exc}")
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

async def tg_myapps(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if not is_telegram_owner(user_id):
        return
    projects = [p for p in load_saved_projects() if str(p.get("user_id")) == str(user_id)]
    if not projects:
        await update.message.reply_text("No saved Mini-Apps found yet. Use /build to create one.")
        return
    base_url = os.getenv("RENDER_EXTERNAL_URL", "https://your-app-name.onrender.com").rstrip("/")
    lines = ["📚 Your saved Mini-Apps", ""]
    for index, project in enumerate(projects[-30:], start=max(1, len(projects) - 29)):
        site_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(project.get("site_id", "")))
        if not site_id:
            continue
        try:
            await asyncio.to_thread(ensure_site_file_available, site_id)
        except Exception as exc:
            print(f"[!] Could not restore saved Mini-App {site_id}: {exc}")
            continue
        title = str(project.get("title", "Untitled"))[:80]
        app_type = str(project.get("type", "app")).title()
        lines.append(f"{index}. {title} ({app_type})\n{base_url}/apps/{site_id}")
    if len(lines) == 2:
        await update.message.reply_text("The project list was found, but its HTML files are missing from this server. Configure a Render persistent disk to keep projects across restarts and deployments.")
        return
    await update.message.reply_text("\n\n".join(lines))


async def build_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_telegram_owner(update.effective_user.id if update.effective_user else None):
        return ConversationHandler.END

    context.user_data["build_data"] = {}
    keyboard = [
        ["🛍 E-Commerce Store", "📅 Booking Website"],
        ["🌐 Portfolio", "🏢 Business / Agency"],
        ["🍽 Restaurant / Food", "🏠 Real Estate"],
        ["🎓 Education / Courses", "🎟 Events / Tickets"],
        ["💻 SaaS / Web App", "💪 Fitness / Wellness"],
        ["📰 Blog / Magazine", "📈 Crypto / Staking"],
        ["✨ Custom Website"],
    ]
    await update.message.reply_text(
        "🛠 **Interactive Mini-App Builder (Step 1 of 5)**\n\n"
        "What kind of website or Mini-App do you want to create? Choose a category or build your own idea.\n"
        "_(Send /cancel at any time to stop)_",
        reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True),
        parse_mode="Markdown"
    )
    return STEP_TYPE

async def build_step_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.lower()
    if "store" in text or "commerce" in text:
        app_type = "store"
    elif "crypto" in text or "staking" in text:
        app_type = "crypto"
    elif "booking" in text or "service" in text:
        app_type = "booking"
    else:
        app_type = "portfolio"

    context.user_data["build_data"]["type"] = app_type
    title_labels = {"store": "Store Name", "crypto": "Vault / Crypto Platform Name", "booking": "Booking Business Name", "portfolio": "Portfolio / Brand Name"}
    title_options = {
        "store": ["Gemi Wears Store", "Urban Threads", "The Style House", "My Online Store"],
        "crypto": ["Alpha Vault", "Nova Staking Hub", "CoinSphere", "Digital Asset Hub"],
        "booking": ["Luxe Appointment Studio", "QuickBook", "Prime Services", "EasyAppointments"],
        "portfolio": ["Alex Johnson Portfolio", "Creative Studio", "My Professional Profile", "Personal Brand Hub"],
    }
    keyboard = [[name] for name in title_options[app_type]]
    keyboard.append(["✍️ Enter my own name"])
    await update.message.reply_text(
        f"✏️ **Step 2 of 5: {title_labels[app_type]}**\n\nTap a name idea, or choose to enter your own:",
        reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True),
        parse_mode="Markdown"
    )
    return STEP_TITLE

DESC_OPTIONS = {
    "store": ["Premium products made for everyday style.", "Discover quality products at great prices.", "Your destination for unique finds and essentials.", "A collection selected with care, made for you."],
    "crypto": ["Explore digital assets and staking opportunities in one place.", "Discover and track a wide range of cryptocurrencies.", "Your hub for digital assets, portfolio insights, and crypto tools.", "Explore supported tokens and learn about staking opportunities."],
    "booking": ["Book trusted services quickly and conveniently.", "Simple online booking for services that fit your schedule.", "Quality services, easy scheduling, and a smooth experience.", "Find a service, choose a time, and book with ease."],
    "portfolio": ["Creative professional turning ideas into practical results.", "A showcase of my skills, projects, and professional journey.", "Building thoughtful solutions through creativity and technology.", "Explore my work, experience, and the value I bring."],
}

ITEM_OPTIONS = {
    "store": ["T-Shirts", "Hoodies", "Sneakers", "Accessories", "Bags", "Jeans"],
    "booking": ["Consultation", "Personal Appointment", "Premium Package", "Home Service", "Express Service", "Follow-up Session"],
    "portfolio": ["Graphic Design", "Web Development", "Data Analytics", "Video Editing", "UI / UX Design", "Project Highlights"],
}

def item_selection_keyboard(context):
    app_type = context.user_data.get("build_data", {}).get("type", "store")
    options = context.user_data.get("item_option_values", ITEM_OPTIONS.get(app_type, []))
    keyboard = [options[i:i + 2] for i in range(0, len(options), 2)]
    keyboard.extend([["✍️ Add my own"], ["✅ Done selecting"]])
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=False)

async def build_step_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chosen_title = update.message.text.strip()
    if chosen_title == "✍️ Enter my own name":
        await update.message.reply_text("Type the name you want displayed on your Mini-App:", reply_markup=ReplyKeyboardRemove())
        return STEP_TITLE
    context.user_data["build_data"]["title"] = chosen_title
    app_type = context.user_data["build_data"].get("type", "store")
    keyboard = [[option] for option in DESC_OPTIONS[app_type]]
    keyboard.append(["✍️ Write my own description"])
    await update.message.reply_text(
        "📝 **Step 3 of 5: Description / Tagline**\n\nChoose a suggested description, or write your own:",
        reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True),
        parse_mode="Markdown"
    )
    return STEP_DESC

async def build_step_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chosen = update.message.text.strip()
    if chosen == "✍️ Write my own description":
        context.user_data["awaiting_custom_desc"] = True
        await update.message.reply_text("Type your own description or tagline:", reply_markup=ReplyKeyboardRemove())
        return STEP_DESC
    context.user_data["build_data"]["desc"] = chosen
    context.user_data["awaiting_custom_desc"] = False
    app_type = context.user_data["build_data"].get("type", "store")

    if app_type == "crypto":
        try:
            catalogue = await asyncio.to_thread(fetch_coingecko_coin_catalogue)
        except Exception as exc:
            print(f"[!] CoinGecko catalogue unavailable: {exc}")
            catalogue = []
        if catalogue:
            context.user_data["coin_catalogue"] = catalogue
            context.user_data["coin_selected"] = set()
            context.user_data["coin_page"] = 0
            await update.message.reply_text(
                f"🪙 **Step 4 of 5: Choose Crypto Assets**\n\nCoinGecko returned {len(catalogue):,} supported coins and tokens. Select individual assets, or choose **Select All Supported Coins**. Browse using the page buttons.",
                reply_markup=crypto_coin_keyboard(context),
                parse_mode="Markdown"
            )
            return STEP_ITEMS

    if app_type == "crypto":
        step_label = "Assets / Staking Pools"
        options = ["Bitcoin (BTC)", "Ethereum (ETH)", "Solana (SOL)", "BNB (BNB)", "XRP (XRP)", "Dogecoin (DOGE)"]
    else:
        step_label = {"store": "Products", "booking": "Bookable Services", "portfolio": "Skills / Portfolio Highlights"}[app_type]
        options = ITEM_OPTIONS[app_type]
    context.user_data["item_selected"] = []
    context.user_data["item_option_values"] = options
    await update.message.reply_text(
        f"📦 **Step 4 of 5: {step_label}**\n\nTap as many suggestions as you want. Choose **Add my own** to type your own entries, or **Done selecting** to continue.",
        reply_markup=item_selection_keyboard(context),
        parse_mode="Markdown"
    )
    return STEP_ITEMS


def fetch_coingecko_coin_catalogue():
    global COINGECKO_COIN_CATALOGUE, COINGECKO_CATALOGUE_FETCHED_AT
    if COINGECKO_COIN_CATALOGUE and time.time() - COINGECKO_CATALOGUE_FETCHED_AT < 21600:
        return COINGECKO_COIN_CATALOGUE
    response = requests.get(
        "https://api.coingecko.com/api/v3/coins/list",
        params={"include_platform": "false"},
        headers={"accept": "application/json"},
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    catalogue = [
        {"id": str(item.get("id", "")), "name": str(item.get("name", "")), "symbol": str(item.get("symbol", "")).upper()}
        for item in payload if item.get("id") and item.get("name") and item.get("symbol")
    ]
    catalogue.sort(key=lambda item: (item["name"].casefold(), item["symbol"], item["id"]))
    COINGECKO_COIN_CATALOGUE = catalogue
    COINGECKO_CATALOGUE_FETCHED_AT = time.time()
    return catalogue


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
        keyboard = [["🟢 Emerald Green", "🔵 Cyber Blue"], ["🟣 Neon Purple", "🟡 Gold Luxury"]]
        await query.message.reply_text(
            "🎨 **Step 5 of 5: Pick a Color Theme**\n\nChoose the accent style for your Mini-App:",
            reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True),
            parse_mode="Markdown"
        )
        context.user_data.pop("coin_catalogue", None)
        context.user_data.pop("coin_selected", None)
        context.user_data.pop("coin_page", None)
        return STEP_THEME
    await query.edit_message_reply_markup(reply_markup=crypto_coin_keyboard(context))
    return STEP_ITEMS


async def build_step_items(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chosen = update.message.text.strip()
    if context.user_data.get("awaiting_custom_coin"):
        additions = []
        for value in [part.strip() for part in chosen.split(",") if part.strip()]:
            if " - " in value:
                name, symbol = [part.strip() for part in value.split(" - ", 1)]
            else:
                name, symbol = value, value.upper()
            additions.append({"id": symbol.lower(), "name": name, "symbol": symbol.upper()})
        context.user_data.setdefault("build_data", {}).setdefault("items", []).extend(additions)
        context.user_data["awaiting_custom_coin"] = False
        keyboard = [["🟢 Emerald Green", "🔵 Cyber Blue"], ["🟣 Neon Purple", "🟡 Gold Luxury"]]
        await update.message.reply_text(
            "✅ Custom assets added. Choose a colour theme to finish:",
            reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        )
        return STEP_THEME
    if chosen == "✍️ Add my own":
        context.user_data["awaiting_custom_item"] = True
        await update.message.reply_text("Type your own item or entry. You can add more than one, separated by commas:", reply_markup=ReplyKeyboardRemove())
        return STEP_ITEMS
    if context.user_data.get("awaiting_custom_item"):
        values = [value.strip() for value in chosen.split(",") if value.strip()]
        context.user_data.setdefault("item_selected", []).extend(values)
        context.user_data["awaiting_custom_item"] = False
        await update.message.reply_text("Added your custom entries. Choose more suggestions or finish:", reply_markup=item_selection_keyboard(context))
        return STEP_ITEMS
    if chosen == "✅ Done selecting":
        selected = context.user_data.get("item_selected", [])
        if not selected:
            await update.message.reply_text("Please select at least one suggestion or add your own before continuing.")
            return STEP_ITEMS
        # Keep the approved storefront's original comma-separated product format.
        context.user_data["build_data"]["items"] = ", ".join(selected) if context.user_data.get("build_data", {}).get("type") == "store" else selected
        keyboard = [["🟢 Emerald Green", "🔵 Cyber Blue"], ["🟣 Neon Purple", "🟡 Gold Luxury"]]
        await update.message.reply_text(
            "🎨 **Step 5 of 5: Pick a Color Theme**\n\nChoose the accent style for your Mini-App:",
            reply_markup=ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True),
            parse_mode="Markdown"
        )
        return STEP_THEME
    options = context.user_data.get("item_option_values", [])
    if chosen in options:
        selected = context.user_data.setdefault("item_selected", [])
        if chosen in selected:
            selected.remove(chosen)
            status = "Removed"
        else:
            selected.append(chosen)
            status = "Added"
        await update.message.reply_text(
            f"{status}: {chosen}\nSelected so far: " + (", ".join(selected) if selected else "None"),
            reply_markup=item_selection_keyboard(context)
        )
        return STEP_ITEMS
    values = [value.strip() for value in chosen.split(",") if value.strip()]
    context.user_data.setdefault("item_selected", []).extend(values)
    await update.message.reply_text("Added your entries. Choose more suggestions or finish:", reply_markup=item_selection_keyboard(context))
    return STEP_ITEMS


async def build_step_theme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.lower()
    if "blue" in text:
        theme = "blue"
    elif "purple" in text:
        theme = "purple"
    elif "gold" in text or "yellow" in text:
        theme = "gold"
    else:
        theme = "emerald"

    build_data = context.user_data.get("build_data", {})
    build_data["theme"] = theme

    status_msg = await update.message.reply_text(
        "⚡ Building and deploying your custom Mini-App...",
        reply_markup=ReplyKeyboardRemove()
    )

    try:
        html_code = render_interactive_webapp(build_data)
        site_id = f"app_{uuid.uuid4().hex[:8]}"
        file_path = os.path.join(GENERATED_SITES_DIR, f"{site_id}.html")

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(html_code)

        # Upload before announcing success so every newly generated site is backed up.
        await asyncio.to_thread(upload_site_to_supabase, site_id, html_code)

        user_id = update.effective_user.id
        USER_WEB_PROJECTS.setdefault(user_id, []).append({"site_id": site_id, "title": build_data.get("title", "Untitled"), "type": build_data.get("type", "store")})
        projects = load_saved_projects()
        projects.append({"site_id": site_id, "user_id": int(user_id), "title": str(build_data.get("title", "Untitled"))[:100], "type": str(build_data.get("type", "store"))[:30], "created_at": int(time.time())})
        save_saved_projects(projects)

        base_url = os.getenv("RENDER_EXTERNAL_URL", "https://your-app-name.onrender.com").rstrip("/")
        live_url = f"{base_url}/apps/{site_id}"

        keyboard = [
            [InlineKeyboardButton("🚀 Open Live Mini-App", web_app={"url": live_url})],
            [InlineKeyboardButton("🌐 Open in External Browser", url=live_url)]
        ]
        await update.message.reply_text(
            f"✅ **{build_data.get('title')} is Live!**\n\n"
            f"🔗 **URL:** `{live_url}`\n"
            f"Want to build another? Send `/build` anytime.",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
    except Exception as e:
        print(f"[!] Mini-App build failed: {e}")
        await update.message.reply_text(f"❌ Build failed: {e}")

    return ConversationHandler.END

async def build_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("build_data", None)
    await update.message.reply_text("❌ Mini-App builder cancelled.", reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END

async def tg_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 **Cloud Bot & Interactive Web Studio**\n\n"
        "🛠 `/build` — Launch step-by-step Mini-App Builder\n"
        "📚 `/myapps` — View your saved Mini-Apps\n"
        "❌ `/cancel` — Cancel active builder wizard\n"
        "💵 `/crypto <ticker>` — Crypto Spot Price\n"
        "ℹ️ `/help` — Show commands",
        parse_mode="Markdown"
    )

async def tg_crypto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    symbol = context.args[0] if context.args else "bitcoin"
    price = fetch_pair_price(symbol, "crypto")
    if price:
        await update.message.reply_text(f"💵 **{symbol.upper()}:** ${price:,.4f}", parse_mode="Markdown")
    else:
        await update.message.reply_text("❌ Ticker not found.")

if __name__ == "__main__":
    port = int(os.getenv("PORT", 10000))
    uvicorn.run("cloud_bot:api_app", host="0.0.0.0", port=port)
