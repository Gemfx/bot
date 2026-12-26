"""Data-driven, multi-page website renderer and pre-publish quality audit.

This renderer deliberately avoids category-specific stock templates. It turns the
approved AI blueprint into a page/section composition and uses supplied or
verified image assets only.
"""
from __future__ import annotations

import html
import json
import re
from urllib.parse import urlparse


_LAYOUTS = {"editorial", "split", "gallery", "bento", "typographic", "immersive"}
_SECTION_LAYOUTS = {"text", "image_text", "feature_list", "process", "gallery", "callout", "offerings"}
_DEFAULT_ACCENTS = {
    "emerald": "#176B55", "blue": "#315D8A", "purple": "#7651A8",
    "gold": "#A47A2C", "rose": "#A94F68", "red": "#A33D36",
    "orange": "#B66A32", "yellow": "#92751B", "teal": "#267C78",
    "cyan": "#287F9B", "indigo": "#4656A6", "pink": "#A94F87",
    "slate": "#52616B",
}


def _text(value, limit=500, fallback=""):
    if not isinstance(value, str):
        return fallback
    return re.sub(r"\s+", " ", value).strip()[:limit]


def _slug(value):
    slug = re.sub(r"[^a-z0-9]+", "-", _text(value, 80).casefold()).strip("-")
    return slug[:60] or "page"


def _safe_https(value):
    value = _text(value, 1000)
    try:
        parsed = urlparse(value)
        return value if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password else ""
    except ValueError:
        return ""


def _safe_contact_links(contact):
    links = []
    if not isinstance(contact, dict):
        return links
    email = _text(contact.get("email"), 160)
    if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        links.append(("Email", "mailto:" + email))
    phone = _text(contact.get("phone"), 60)
    if re.fullmatch(r"[+0-9(). \-]{7,30}", phone):
        links.append(("Call", "tel:" + re.sub(r"[^+0-9]", "", phone)))
    whatsapp = _text(contact.get("whatsapp"), 60)
    if re.fullmatch(r"[+0-9(). \-]{7,30}", whatsapp):
        digits = re.sub(r"\D", "", whatsapp)
        if len(digits) >= 8:
            links.append(("WhatsApp", "https://wa.me/" + digits))
    social_links = contact.get("social_links") if isinstance(contact.get("social_links"), list) else []
    for item in social_links[:12]:
        url = _safe_https(item)
        if url:
            host = urlparse(url).hostname or "Website"
            links.append((host.removeprefix("www."), url))
    return links


def _offerings_page_name(data):
    site_type = _text(data.get("type"), 40).lower()
    return {
        "store": "Products",
        "restaurant": "Menu",
        "real_estate": "Properties",
        "education": "Programmes",
        "events": "Events",
    }.get(site_type, "Services")


def _clean_page_records(data):
    raw = data.get("pages") if isinstance(data.get("pages"), list) else []
    pages = []
    seen = set()
    for index, page in enumerate(raw[:20]):
        if not isinstance(page, dict):
            continue
        name = _text(page.get("name"), 70)
        if not name:
            continue
        slug = _slug(name)
        if slug in seen:
            slug = f"{slug}-{index + 1}"
        seen.add(slug)
        blocks = page.get("content_blocks") if isinstance(page.get("content_blocks"), list) else []
        clean_blocks = []
        for block in blocks[:12]:
            if not isinstance(block, dict):
                continue
            heading = _text(block.get("heading"), 120)
            body = _text(block.get("body"), 1800)
            layout = _text(block.get("layout"), 30).lower()
            if layout not in _SECTION_LAYOUTS:
                layout = "text"
            items = []
            raw_items = block.get("items") if isinstance(block.get("items"), list) else []
            for item in raw_items[:12]:
                if isinstance(item, str):
                    item = {"title": item}
                if isinstance(item, dict):
                    item_title = _text(item.get("title") or item.get("name"), 120)
                    item_description = _text(item.get("description") or item.get("details"), 400)
                    if item_title:
                        items.append({"title": item_title, "description": item_description})
            clean_blocks.append({
                "heading": heading, "body": body, "layout": layout,
                "image_brief": _text(block.get("image_brief"), 240), "items": items,
            })
        if not clean_blocks:
            sections = page.get("sections") if isinstance(page.get("sections"), list) else []
            for section in sections[:8]:
                label = _text(section, 120)
                if label:
                    clean_blocks.append({"heading": label, "body": "", "layout": "text", "image_brief": "", "items": []})
        pages.append({"name": name, "slug": slug, "purpose": _text(page.get("purpose"), 300), "blocks": clean_blocks})
    if not pages:
        pages = [{"name": "Home", "slug": "home", "purpose": _text(data.get("primary_goal") or data.get("desc"), 300), "blocks": []}]
        if data.get("items") or data.get("services"):
            label = _offerings_page_name(data)
            pages.append({"name": label, "slug": _slug(label), "purpose": "Explore the products, programmes or services provided by the business.", "blocks": []})
        if _text(data.get("about_text"), 50000):
            pages.append({"name": "About", "slug": "about", "purpose": "Learn about the business and its approach.", "blocks": []})
    if pages[0]["slug"] != "home":
        pages.insert(0, {"name": "Home", "slug": "home", "purpose": _text(data.get("primary_goal") or data.get("desc"), 300), "blocks": []})
    if (data.get("items") or data.get("services")) and not any(page["slug"] in {"services", "offerings", "products", "menu", "programmes", "properties", "events"} for page in pages):
        label = _offerings_page_name(data)
        pages.append({"name": label, "slug": _slug(label), "purpose": "Explore the products, programmes or services provided by the business.", "blocks": []})
    if _text(data.get("about_text"), 50000) and not any(page["slug"] == "about" for page in pages):
        pages.append({"name": "About", "slug": "about", "purpose": "Learn about the business and its approach.", "blocks": []})
    if _text(data.get("type"), 40).lower() == "agency":
        if not any(page["slug"] in {"services", "offerings"} for page in pages):
            pages.append({"name": "Services", "slug": "services", "purpose": "Explore the agency's services and how each one helps clients.", "blocks": []})
        if not any(page["slug"] == "about" for page in pages):
            pages.append({"name": "About", "slug": "about", "purpose": "Learn about the agency, its approach and the people behind the work.", "blocks": []})
    return pages[:20]


def _section_html(block, index, images):
    heading = _text(block.get("heading"), 120)
    body = _text(block.get("body"), 1800)
    layout = block.get("layout", "text")
    image = images[index] if index < len(images) and block.get("image_brief") else ""
    image_html = (
        f'<figure class="section-visual"><img src="{html.escape(image, quote=True)}" alt="{html.escape(heading or "Section visual", quote=True)}" loading="lazy"></figure>'
        if image else ""
    )
    items = block.get("items") if isinstance(block.get("items"), list) else []
    item_html = ""
    if items:
        item_html = '<ul class="section-list">' + "".join(
            f'<li><strong>{html.escape(item["title"])}</strong>'
            + (f'<span>{html.escape(item["description"])}</span>' if item.get("description") else "")
            + '</li>' for item in items
        ) + '</ul>'
    heading_html = f'<h2>{html.escape(heading)}</h2>' if heading else ""
    body_html = f'<p>{html.escape(body)}</p>' if body else ""
    if not (heading_html or body_html or item_html or image_html):
        return ""
    return f'<section class="content-block layout-{layout}" data-layout="{layout}"><div class="block-copy">{heading_html}{body_html}{item_html}</div>{image_html}</section>'


def _render_blocks(blocks, images, cursor):
    rendered = []
    for block in blocks:
        assigned = []
        if block.get("image_brief") and cursor < len(images):
            assigned = [images[cursor]]
            cursor += 1
        rendered.append(_section_html(block, 0, assigned))
    return "".join(rendered), cursor


def render_designed_website(data: dict) -> str:
    """Render an original, blueprint-driven multi-page website."""
    data = data if isinstance(data, dict) else {}
    title = _text(data.get("title"), 100, "Website") or "Website"
    description = _text(data.get("desc"), 900, "A website shaped around its purpose.")
    style = _text(data.get("design_style"), 30, "modern").lower()
    design = data.get("design_system") if isinstance(data.get("design_system"), dict) else {}
    layout = _text(design.get("layout"), 30).lower()
    if layout not in _LAYOUTS:
        layout = "editorial" if style in {"luxury", "elegant"} else "split" if style in {"corporate", "minimalist"} else "bento" if style == "futuristic" else "gallery" if style == "creative" else "typographic"
    palette = design.get("palette") if isinstance(design.get("palette"), dict) else {}
    accent = _text(data.get("theme_hex") or palette.get("accent"), 7)
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        accent = _DEFAULT_ACCENTS.get(_text(data.get("theme"), 20).lower(), "#52616B")
    paper = _text(palette.get("background"), 7)
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", paper):
        paper = "#F4F2ED" if layout in {"editorial", "gallery"} else "#F5F6F4"
    ink = _text(palette.get("text"), 7)
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", ink):
        ink = "#202522"
    font_heading = _text(design.get("heading_font"), 50).lower()
    font_body = _text(design.get("body_font"), 50).lower()
    font_map = {"serif": "Georgia, 'Times New Roman', serif", "sans": "Arial, Helvetica, sans-serif", "mono": "'Courier New', monospace"}
    heading_font = font_map.get(font_heading, "Georgia, 'Times New Roman', serif" if style in {"luxury", "elegant"} else "Arial, Helvetica, sans-serif")
    body_font = font_map.get(font_body, "Arial, Helvetica, sans-serif")
    pages = _clean_page_records(data)
    items_raw = data.get("services", data.get("items", []))
    if isinstance(items_raw, list):
        offerings = []
        for item in items_raw[:60]:
            if isinstance(item, dict):
                item_title = _text(item.get("name") or item.get("title"), 120)
                item_description = _text(item.get("description") or item.get("details"), 400)
            else:
                item_title, item_description = _text(item, 120), ""
            if item_title:
                offerings.append({"title": item_title, "description": item_description})
        services_page = next((page for page in pages if page["slug"] in {"services", "offerings", "products", "menu", "programmes", "properties", "events"}), None)
        if services_page and offerings and not services_page["blocks"]:
            services_page["blocks"] = [{"heading": "What we offer", "body": "", "layout": "feature_list", "image_brief": "", "items": offerings}]
    if not any(page["slug"] == "contact" for page in pages):
        pages.append({"name": "Contact", "slug": "contact", "purpose": "Contact details and enquiries.", "blocks": []})
    images = []
    for url in data.get("images", []) if isinstance(data.get("images"), list) else []:
        safe = _safe_https(url)
        if safe and safe not in images:
            images.append(safe)
    background_image = _text(data.get("background_image"), 11_200_000)
    if not re.fullmatch(r"data:image/(?:webp|jpeg|png);base64,[A-Za-z0-9+/=]+", background_image):
        background_image = ""
    favicon = _text(data.get("favicon_image"), 250000)
    if not re.fullmatch(r"data:image/png;base64,[A-Za-z0-9+/=]+", favicon):
        favicon = ""
    favicon_html = f'<link rel="icon" type="image/png" href="{favicon}">' if favicon else ""
    logo = _text(data.get("logo_image"), 11_200_000)
    if not re.fullmatch(r"data:image/(?:webp|jpeg|png);base64,[A-Za-z0-9+/=]+", logo):
        logo = ""
    contact_links = _safe_contact_links(data.get("contact_details"))
    nav = "".join(f'<a href="/apps/__SITE_ID__/{page["slug"]}" data-page-link="{page["slug"]}">{html.escape(page["name"])}</a>' for page in pages)
    page_markup = []
    image_cursor = 1
    for page in pages:
        blocks = page["blocks"]
        if page["slug"] == "home":
            hero = (
                '<section class="page-hero"><div class="hero-copy">'
                f'<p class="eyebrow">{html.escape(_text(data.get("eyebrow"), 90, "WELCOME"))}</p>'
                f'<h1>{html.escape(_text(data.get("headline"), 180, title))}</h1>'
                f'<p class="hero-description">{html.escape(description)}</p>'
                '<a class="hero-link" href="/apps/__SITE_ID__/contact">Start a conversation <span aria-hidden="true">↗</span></a>'
                '</div>'
                + (f'<div class="hero-image"><img src="{html.escape(images[0], quote=True)}" alt="{html.escape(title, quote=True)}" fetchpriority="high"></div>' if images else (f'<div class="hero-image"><img src="{background_image}" alt="{html.escape(title, quote=True)}" fetchpriority="high"></div>' if background_image else ''))
                + '</section>'
            )
            block_markup, image_cursor = _render_blocks(blocks, images, image_cursor)
            if not block_markup:
                block_markup = '<section class="content-block"><div class="block-copy"><h2>' + html.escape(_text(data.get("primary_goal"), 160, "Explore the website")) + '</h2><p>' + html.escape(description) + '</p></div></section>'
            page_content = hero + block_markup
        else:
            intro = f'<header class="page-intro"><p class="eyebrow">{html.escape(page["name"].upper())}</p><h1>{html.escape(page["name"])}</h1><p>{html.escape(page["purpose"])}</p></header>'
            if page["slug"] == "about" and _text(data.get("about_text"), 50000):
                intro += f'<section class="content-block layout-text"><div class="block-copy"><p>{html.escape(_text(data.get("about_text"), 50000))}</p></div></section>'
            block_markup, image_cursor = _render_blocks(blocks, images, image_cursor)
            page_content = intro + block_markup
            if page["slug"] == "contact":
                contact_html = "".join(f'<a class="contact-link" href="{html.escape(url, quote=True)}">{html.escape(label)} <span aria-hidden="true">↗</span></a>' for label, url in contact_links)
                page_content += '<section class="contact-list"><h2>Contact details</h2>' + (contact_html or '<p>Contact details have not been provided yet.</p>') + '</section>'
        page_markup.append(f'<main class="site-page" data-page-slug="{page["slug"]}" data-page-title="{html.escape(page["name"], quote=True)}">{page_content}</main>')
    footer_links = "".join(f'<a href="/apps/__SITE_ID__/{page["slug"]}">{html.escape(page["name"])}</a>' for page in pages)
    logo_markup = f'<img src="{logo}" alt="{html.escape(title, quote=True)} logo">' if logo else f'<span class="wordmark">{html.escape(title)}</span>'
    route_manifest = json.dumps([{"slug": p["slug"], "name": p["name"], "purpose": p["purpose"]} for p in pages], ensure_ascii=False).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="{html.escape(description[:300], quote=True)}"><meta name="theme-color" content="{accent}">
<title>{html.escape(title)}</title>{favicon_html}
<style>
:root{{--accent:{accent};--paper:{paper};--ink:{ink};--muted:color-mix(in srgb,var(--ink) 58%,var(--paper));--line:color-mix(in srgb,var(--ink) 14%,var(--paper));--font-heading:{heading_font};--font-body:{body_font}}}
*{{box-sizing:border-box}}html{{scroll-behavior:smooth}}body{{margin:0;background:var(--paper);color:var(--ink);font-family:var(--font-body);line-height:1.65}}a{{color:inherit;text-decoration:none}}a:focus-visible{{outline:3px solid var(--accent);outline-offset:4px}}
.site-header{{position:sticky;top:0;z-index:10;background:color-mix(in srgb,var(--paper) 92%,transparent);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}}
.nav-wrap{{max-width:1280px;margin:auto;padding:17px 5vw;display:flex;align-items:center;justify-content:space-between;gap:24px}}.brand{{font-family:var(--font-heading);font-weight:700;font-size:22px;letter-spacing:-.04em}}.brand img{{display:block;max-height:48px;max-width:160px;object-fit:contain}}.nav-links{{display:flex;gap:clamp(14px,2.4vw,34px);align-items:center;flex-wrap:wrap;font-size:12px;font-weight:700}}.nav-links a:hover{{color:var(--accent)}}.menu-toggle{{display:none;border:1px solid var(--line);background:transparent;padding:9px 12px;color:var(--ink)}}
.site-page{{display:none;max-width:1280px;margin:auto;padding:0 5vw 90px}}body[data-page="home"] .site-page[data-page-slug="home"]{{display:block}}body[data-page] .site-page.active{{display:block}}
.page-hero{{display:grid;grid-template-columns:1.02fr .98fr;align-items:center;gap:clamp(28px,6vw,90px);padding:clamp(64px,10vw,140px) 0 90px;min-height:570px}}.hero-copy{{max-width:650px}}.eyebrow{{font-size:11px;letter-spacing:.2em;text-transform:uppercase;color:var(--accent);font-weight:800}}h1,h2,h3{{font-family:var(--font-heading);line-height:1.08;letter-spacing:-.04em}}h1{{font-size:clamp(42px,5.4vw,76px);margin:18px 0 22px;max-width:14ch}}.hero-description{{max-width:570px;color:var(--muted);font-size:clamp(16px,1.5vw,19px)}}.hero-link{{display:inline-flex;gap:18px;align-items:center;margin-top:24px;padding:13px 0;border-bottom:1px solid var(--accent);font-weight:800}}.hero-image,.hero-art{{height:min(60vw,600px);min-height:330px;overflow:hidden}}.hero-image img{{width:100%;height:100%;object-fit:cover;display:block}}.hero-art{{background:linear-gradient(135deg,color-mix(in srgb,var(--accent) 25%,var(--paper)),color-mix(in srgb,var(--ink) 9%,var(--paper)));position:relative}}.hero-art:after{{content:"";position:absolute;width:68%;aspect-ratio:1;border:1px solid color-mix(in srgb,var(--accent) 55%,transparent);border-radius:50%;right:-12%;top:16%;box-shadow:0 0 0 45px color-mix(in srgb,var(--accent) 7%,transparent),0 0 0 90px color-mix(in srgb,var(--accent) 4%,transparent)}}
.page-intro{{padding:clamp(70px,11vw,145px) 0 45px;max-width:850px}}.page-intro h1{{font-size:clamp(46px,6vw,82px)}}.page-intro>p:last-child{{font-size:18px;color:var(--muted);max-width:680px}}
.content-block{{display:grid;grid-template-columns:1fr 1fr;align-items:center;gap:clamp(24px,6vw,80px);padding:65px 0;border-top:1px solid var(--line)}}.content-block:nth-of-type(even){{grid-template-columns:1.15fr .85fr}}.content-block:nth-of-type(even) .section-visual{{order:-1}}.block-copy h2{{font-size:clamp(30px,4vw,52px);margin:0 0 20px}}.block-copy p{{max-width:680px;color:var(--muted);font-size:16px;white-space:pre-line}}.section-visual{{margin:0;min-height:260px;max-height:520px;overflow:hidden}}.section-visual img{{width:100%;height:100%;min-height:260px;max-height:520px;object-fit:cover;display:block}}.section-list{{list-style:none;padding:0;margin:24px 0;display:grid;gap:16px}}.section-list li{{border-top:1px solid var(--line);padding:14px 0;display:grid;gap:5px}}.section-list span{{color:var(--muted);font-size:14px}}.layout-text{{display:block;max-width:900px}}.layout-callout{{display:block;background:color-mix(in srgb,var(--accent) 8%,var(--paper));padding:clamp(24px,5vw,60px);border-left:4px solid var(--accent)}}.layout-gallery{{display:block}}.layout-gallery .section-visual{{margin-top:30px;max-height:650px}}.layout-feature_list .section-list{{grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}}.layout-process .section-list li{{border:0;border-left:2px solid var(--accent);padding:5px 20px}}
.contact-list{{padding:50px 0;border-top:1px solid var(--line)}}.contact-list h2{{font-size:36px}}.contact-link{{display:flex;justify-content:space-between;max-width:560px;padding:18px 0;border-bottom:1px solid var(--line);font-weight:700}}.contact-link:hover{{color:var(--accent)}}
.site-footer{{border-top:1px solid var(--line);padding:35px 5vw;color:var(--muted)}}.footer-inner{{max-width:1280px;margin:auto;display:flex;justify-content:space-between;gap:25px;flex-wrap:wrap}}.footer-nav{{display:flex;gap:18px;flex-wrap:wrap;font-size:12px}}
.layout-editorial .page-hero{{grid-template-columns:1.1fr .9fr}}.layout-editorial h1{{font-size:clamp(46px,6.4vw,84px)}}.layout-editorial .hero-image{{clip-path:polygon(8% 0,100% 0,100% 100%,0 88%)}}.layout-split .page-hero{{grid-template-columns:1fr 1fr}}.layout-split .hero-image{{border-radius:4px}}.layout-gallery .page-hero{{grid-template-columns:1fr;max-width:980px}}.layout-gallery .hero-image{{height:clamp(300px,52vw,620px)}}.layout-bento .page-hero{{grid-template-columns:1fr .8fr}}.layout-bento .hero-image{{border-radius:26px}}.layout-typographic .page-hero{{grid-template-columns:1fr .72fr;max-width:1180px}}.layout-typographic .hero-image{{display:block;max-height:440px}}.layout-immersive .page-hero{{position:relative;display:flex;min-height:650px;isolation:isolate}}.layout-immersive .hero-image{{position:absolute;inset:0;height:100%;z-index:-1;opacity:.3}}.layout-immersive .hero-art{{position:absolute;inset:0;z-index:-1;opacity:.4}}.layout-immersive .hero-copy{{max-width:850px}}
@media(max-width:760px){{.nav-wrap{{padding:14px 5vw}}.menu-toggle{{display:block}}.nav-links{{display:none;position:absolute;top:100%;left:5vw;right:5vw;padding:16px;background:var(--paper);border:1px solid var(--line);flex-direction:column;align-items:flex-start}}.site-header.menu-open .nav-links{{display:flex}}.page-hero,.layout-editorial .page-hero,.layout-split .page-hero,.layout-bento .page-hero{{grid-template-columns:1fr;padding:65px 0 45px;min-height:0}}.hero-image,.hero-art{{height:68vw;min-height:240px}}.layout-immersive .page-hero{{min-height:540px}}.content-block,.content-block:nth-of-type(even){{grid-template-columns:1fr;padding:42px 0}}.content-block:nth-of-type(even) .section-visual{{order:0}}.layout-feature_list .section-list{{grid-template-columns:1fr}}.page-intro{{padding-top:65px}}}}
@media(prefers-reduced-motion:reduce){{html{{scroll-behavior:auto}}}}
</style></head><body data-page="home" data-layout="{layout}">
<header class="site-header"><div class="nav-wrap"><a class="brand" href="/apps/__SITE_ID__/home">{logo_markup}</a><button class="menu-toggle" type="button" aria-expanded="false" aria-controls="site-navigation">Menu</button><nav class="nav-links" id="site-navigation" aria-label="Main navigation">{nav}</nav></div></header>
{"".join(page_markup)}
<footer class="site-footer"><div class="footer-inner"><strong class="footer-brand">{logo_markup}</strong><nav class="footer-nav" aria-label="Footer navigation">{footer_links}</nav></div></footer>
<script type="application/json" id="site-route-manifest">{route_manifest}</script>
<script>
const header=document.querySelector('.site-header'),toggle=document.querySelector('.menu-toggle');
toggle.addEventListener('click',()=>{{const open=header.classList.toggle('menu-open');toggle.setAttribute('aria-expanded',String(open));}});
document.querySelectorAll('[data-page-link]').forEach(link=>link.addEventListener('click',()=>{{header.classList.remove('menu-open');toggle.setAttribute('aria-expanded','false');}}));
</script></body></html>"""


def website_quality_audit(html_code: str, data: dict) -> dict:
    """Check structural quality and real destinations before the site is published."""
    issues = []
    warnings = []
    if not isinstance(html_code, str) or not html_code.strip():
        return {"passed": False, "issues": ["Generated HTML is empty."], "warnings": []}
    data = data if isinstance(data, dict) else {}
    pages = _clean_page_records(data)
    if not any(page["slug"] == "contact" for page in pages):
        pages.append({"name": "Contact", "slug": "contact", "purpose": "Contact details and enquiries.", "blocks": []})
    if len(pages) < 2:
        warnings.append("Only one content page was provided; the owner may want to add more pages.")
    for page in pages:
        if f'data-page-slug="{page["slug"]}"' not in html_code:
            issues.append(f"Missing rendered page: {page['name']}.")
    if '<meta name="viewport"' not in html_code:
        issues.append("Responsive viewport metadata is missing.")
    if 'aria-label="Main navigation"' not in html_code:
        issues.append("Accessible main navigation is missing.")
    if "menu-toggle" not in html_code or "aria-expanded" not in html_code:
        issues.append("Mobile navigation toggle is not implemented.")
    if 'href="#"' in html_code or 'href=""' in html_code:
        issues.append("A placeholder or empty link was found.")
    if "@media(max-width:760px)" not in html_code:
        issues.append("A mobile responsive breakpoint is missing.")
    route_slugs = {page["slug"] for page in pages}
    for route in re.findall(r'href="/apps/__SITE_ID__/([^"]+)"', html_code):
        if route not in route_slugs:
            issues.append(f"Navigation points to an unrendered page: {route}.")
            break
    if "toggle.addEventListener('click'" not in html_code:
        issues.append("The mobile navigation button has no implemented click action.")
    for button in re.findall(r"<button\\b([^>]*)>", html_code, flags=re.IGNORECASE):
        button_lower = button.lower()
        if "menu-toggle" not in button and "onclick=" not in button_lower and 'type="submit"' not in button_lower and "data-action=" not in button_lower:
            issues.append("A visible button has no implemented action.")
            break
    for match in re.finditer(r"<img\b([^>]*)>", html_code, flags=re.IGNORECASE):
        if not re.search(r'\balt=', match.group(1), flags=re.IGNORECASE):
            issues.append("An image is missing alternative text.")
            break
    site_type = _text(data.get("type"), 40).lower()
    image_required_types = {"agency", "saas", "store", "restaurant", "real_estate", "portfolio", "education", "events", "fitness", "booking"}
    hero_image_match = re.search(
        r'<div class="hero-image"><img\s+src="([^"]+)"',
        html_code,
        flags=re.IGNORECASE,
    )
    if site_type == "agency":
        home_page = next((page for page in pages if page["slug"] == "home"), None)
        home_has_why = any(
            any(term in block.get("heading", "").casefold() for term in ("why choose", "why us", "our difference", "why work with"))
            and (block.get("body") or block.get("items"))
            for block in (home_page or {}).get("blocks", [])
        )
        if not home_has_why:
            issues.append("The agency homepage needs a meaningful Why Choose Us section with supporting content.")
        services_page = next((page for page in pages if page["slug"] in {"services", "offerings"}), None)
        if not services_page or not services_page.get("blocks"):
            issues.append("The agency Services page needs individual service descriptions.")
        else:
            service_items = [
                item
                for block in services_page["blocks"]
                for item in block.get("items", [])
            ]
            descriptive_service_blocks = [
                block for block in services_page["blocks"]
                if block.get("heading") and block.get("body")
            ]
            if service_items:
                if any(not item.get("description") for item in service_items):
                    issues.append("Every listed agency service needs its own description.")
            elif len(descriptive_service_blocks) < 2:
                issues.append("Agency services must be presented individually, each with its own description.")
    if site_type in image_required_types and not hero_image_match and not data.get("skip_hero_image"):
        issues.append("A real hero image is required for this website category; publishing is blocked until a verified image is supplied or generated.")
    elif not hero_image_match and not data.get("skip_hero_image"):
        warnings.append("No real hero image is present; the site will not substitute a decorative graphic or unrelated stock photo.")
    for page in pages:
        if page["slug"] == "home":
            continue
        if page["slug"] == "contact":
            if not _safe_contact_links(data.get("contact_details")):
                issues.append("The Contact page has no verified public contact destination. Supply an email, phone, WhatsApp or social URL before publishing.")
        elif page["slug"] == "about":
            about_has_blocks = any(
                block.get("body") or block.get("items")
                or (block.get("image_brief") and len(data.get("images") if isinstance(data.get("images"), list) else []) > 1)
                for block in page.get("blocks", [])
            )
            if not _text(data.get("about_text"), 50000) and not about_has_blocks:
                issues.append('The About page has no owner-provided story or meaningful section content.')
        elif not page.get("blocks") or not any(
            block.get("body")
            or block.get("items")
            or (block.get("image_brief") and len(data.get("images") if isinstance(data.get("images"), list) else []) > 1)
            for block in page.get("blocks", [])
        ):
            issues.append(f'Page "{page["name"]}" has no meaningful section content; publishing is blocked.')
    placeholder_phrases = (
        "lorem ipsum",
        "your business here",
        "your company name",
        "insert your",
        "replace this text",
        "sample text",
        "placeholder content",
        "a website shaped around its purpose",
        "a website built around your idea",
        "a dedicated part of the website",
        "contact details have not been provided yet",
    )
    found_placeholders = [phrase for phrase in placeholder_phrases if phrase in html_code.casefold()]
    if found_placeholders:
        issues.append("Generic placeholder copy was detected: " + ", ".join(found_placeholders[:3]) + ". Replace it with approved business content before publishing.")
    for page in pages:
        for block in page.get("blocks", []):
            if block.get("heading") and not block.get("body") and not block.get("items") and not (
                block.get("image_brief") and len(data.get("images") if isinstance(data.get("images"), list) else []) > 1
            ):
                issues.append(f'Page "{page["name"]}" contains an empty section: {block["heading"]}.')
                break
    missing_content = data.get("content_requirements") if isinstance(data.get("content_requirements"), list) else []
    if missing_content:
        issues.append("Required owner content is missing: " + "; ".join(_text(item, 90) for item in missing_content[:4] if isinstance(item, str)))

    if data.get("forms_requested"):
        issues.append("A visitor form was requested, but no verified form-submission endpoint is configured. Configure the endpoint before publishing the form.")
    features = data.get("features") if isinstance(data.get("features"), list) else []
    unsupported_terms = ("checkout", "payment", "login", "registration", "authentication", "customer account", "database", "live search")
    requested = []
    for feature in features:
        value = feature if isinstance(feature, str) else " ".join(str(feature.get(k, "")) for k in ("name", "details")) if isinstance(feature, dict) else ""
        if any(term in value.casefold() for term in unsupported_terms):
            requested.append(_text(value, 120))
    if requested:
        warnings.append("Some requested features need a real integration before they can be enabled: " + "; ".join(requested[:4]))
    return {"passed": not issues, "issues": issues, "warnings": warnings}


def extract_site_route_manifest(html_code: str):
    match = re.search(
        r"<script\s+type=[\"']application/json[\"']\s+id=[\"']site-route-manifest[\"']>(.*?)</script>",
        html_code or "", flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    try:
        records = json.loads(match.group(1))
    except (TypeError, ValueError):
        return None
    if not isinstance(records, list):
        return None
    cleaned = []
    for record in records[:20]:
        if not isinstance(record, dict):
            continue
        slug = str(record.get("slug", "")).strip()
        name = str(record.get("name", "")).strip()
        purpose = str(record.get("purpose", "")).strip()
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) and name:
            cleaned.append({"slug": slug, "name": name[:70], "purpose": purpose[:300]})
    return cleaned or None


def render_blueprint_site_page(html_code: str, site_id: str, page_slug: str, canonical_url: str = ""):
    manifest = extract_site_route_manifest(html_code)
    if not manifest:
        return None
    page = next((item for item in manifest if item["slug"] == page_slug), None)
    if not page:
        raise ValueError("Website page not found.")
    html_code = html_code.replace("__SITE_ID__", site_id)
    title_match = re.search(r"<title>(.*?)</title>", html_code, flags=re.IGNORECASE | re.DOTALL)
    site_title = html.unescape(title_match.group(1)).strip() if title_match else "Website"
    page_title = site_title if page_slug == "home" else f'{page["name"]} | {site_title}'
    page_description = page["purpose"] or f'Explore {page["name"].lower()} at {site_title}.'
    escaped_title = html.escape(page_title[:160], quote=True)
    escaped_description = html.escape(page_description[:300], quote=True)
    html_code = re.sub(r"<title>.*?</title>", f"<title>{escaped_title}</title>", html_code, count=1, flags=re.IGNORECASE | re.DOTALL)
    html_code = re.sub(
        r"<meta\s+name=[\"']description[\"']\s+content=[\"'].*?[\"']\s*/?>",
        f'<meta name="description" content="{escaped_description}">',
        html_code, count=1, flags=re.IGNORECASE | re.DOTALL,
    )
    page_css = (
        f'body[data-current-page] .site-page{{display:none}}'
        f'body[data-current-page="{page_slug}"] .site-page[data-page-slug="{page_slug}"]{{display:block}}'
    )
    html_code = html_code.replace("</style>", page_css + "</style>", 1)
    html_code = re.sub(
        r"<body(?=[\s>])",
        f'<body data-site-id="{site_id}" data-current-page="{page_slug}" ',
        html_code, count=1, flags=re.IGNORECASE,
    )
    canonical = f'<link rel="canonical" href="{html.escape(canonical_url, quote=True)}">' if canonical_url else ""
    seo = canonical + f'<meta property="og:title" content="{escaped_title}"><meta property="og:description" content="{escaped_description}">'
    return re.sub(r"</head>", seo + "</head>", html_code, count=1, flags=re.IGNORECASE)
