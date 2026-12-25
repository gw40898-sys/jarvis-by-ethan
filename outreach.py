"""Local barbershop outreach for JARVIS: find, build a demo site, draft, send.

Part 1 — `find_leads`: look up an area on OpenStreetMap (Nominatim + Overpass,
free, no API key) and keep the barbershops that have no website listed.  The
shops are saved to `<data>/jarvis/outreach/leads.json`.

Part 3 — `build_demo_site`: write a one-page demo website for one shop into
`<data>/jarvis/outreach/demo-sites/<shop>/index.html`.  Every shop gets a
different look: there are eight hand-built themes and each shop is given a
theme no other shop has yet, plus one of the theme's accent colours picked
from the shop's own id.  The page is one self-contained HTML file (no
external fonts, scripts or images), so it opens offline and publishes as-is.

Part 4 — `draft_outreach`, `approve_outreach`, `send_outreach`, `mark_lead`:
write a short, honest email from a fixed template, wait for an explicit
approval, then send through the owner's own SMTP server (`JARVIS_SMTP_*` in
`.env`).  Nothing sends without approval, nothing sends twice to the same
shop, and the email always carries the sender's name, business, mailing
address and a clear opt-out line (US CAN-SPAM).  It never mentions what other
companies charge: it states the owner's own price line only.

No new dependencies: urllib, smtplib, json, html, hashlib and friends.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

import data_paths

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
USER_AGENT = "JARVIS-Outreach/1.0 (personal assistant on the owner's Mac)"
_HTTP_TIMEOUT = 30.0

DEFAULT_RADIUS_M = 8000
MAX_RADIUS_M = 40000
DEFAULT_LIMIT = 25
MAX_LIMIT = 30
DEFAULT_DAILY_CAP = 10
MAX_DAILY_CAP = 50

# Any of these tags means the shop already has a website, so it is skipped.
WEBSITE_KEYS = ("website", "contact:website", "url", "contact:url")

# Every field a draft needs before it can be written.  `demo_base_url` is
# optional: the brain can pass `demo_url` for one shop instead.
CONFIG_KEYS = ("sender_name", "business_name", "price_line", "mailing_address",
               "sender_email", "demo_base_url")
REQUIRED_FIELDS = (
    ("sender_name", "your name (sender_name)"),
    ("business_name", "your business name (business_name)"),
    ("price_line", "your price line, for example '$150 flat' (price_line)"),
    ("mailing_address", "your mailing address (mailing_address)"),
    ("sender_email", "your sending email address (sender_email)"),
)
ENV_KEYS = {
    "sender_name": "JARVIS_OUTREACH_SENDER_NAME",
    "business_name": "JARVIS_OUTREACH_BUSINESS_NAME",
    "price_line": "JARVIS_OUTREACH_PRICE_LINE",
    "mailing_address": "JARVIS_OUTREACH_MAILING_ADDRESS",
    "sender_email": "JARVIS_OUTREACH_SENDER_EMAIL",
    "demo_base_url": "JARVIS_OUTREACH_DEMO_BASE_URL",
}
SMTP_KEYS = ("host", "port", "user", "password", "from")
SMTP_ENV = {
    "host": "JARVIS_SMTP_HOST",
    "port": "JARVIS_SMTP_PORT",
    "user": "JARVIS_SMTP_USER",
    "password": "JARVIS_SMTP_PASSWORD",
    "from": "JARVIS_SMTP_FROM",
}
SMTP_REQUIRED = (
    ("host", "JARVIS_SMTP_HOST"),
    ("user", "JARVIS_SMTP_USER"),
    ("password", "JARVIS_SMTP_PASSWORD"),
    ("from", "JARVIS_SMTP_FROM (or sender_email)"),
)

_CONTACT_STATUSES = ("replied", "not_interested", "opted_out")
_DONE_STATUSES = ("drafted", "approved", "sent") + _CONTACT_STATUSES
_STATUS_LABELS = {
    "new": "new lead",
    "demo_built": "demo built",
    "drafted": "email drafted",
    "approved": "email approved",
    "sent": "email sent",
    "replied": "replied",
    "not_interested": "not interested",
    "opted_out": "opted out",
}

_lock = threading.RLock()

_SAFE_LABEL = re.compile(r"[^\w \-'&.,()/+]")
_EMAIL_RE = re.compile(r"[^@\s,;<>]{1,64}@[^@\s,;<>]+\.[A-Za-z]{2,}")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _clean(text, limit: int = 60) -> str:
    """One safe line for text that came from outside (a shop name, an area)."""
    value = " ".join(str(text or "").split())
    value = _SAFE_LABEL.sub("", value).strip()
    return value[:limit] + ("…" if len(value) > limit else "")


def _one_line(text) -> str:
    return " ".join(str(text or "").split())


def _tel(phone: str) -> str:
    return re.sub(r"[^0-9+]", "", str(phone or ""))


def _valid_email(value) -> bool:
    return bool(_EMAIL_RE.fullmatch(str(value or "").strip()))


def _valid_url(value) -> bool:
    text = str(value or "").strip()
    if not text or any(c in text for c in ' \t\r\n"<>'):
        return False
    parsed = urllib.parse.urlparse(text)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _int_arg(value, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _home() -> Path:
    home = Path(data_paths.brain_home()) / "outreach"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _load() -> dict:
    try:
        raw = json.loads((_home() / "leads.json").read_text())
    except (OSError, ValueError):
        raw = {}
    leads = raw.get("leads") if isinstance(raw, dict) else None
    if not isinstance(leads, list):
        leads = []
    return {"leads": [item for item in leads if isinstance(item, dict)]}


def _save(state: dict) -> None:
    path = _home() / "leads.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, path)


def _config() -> dict:
    cfg = {key: "" for key in CONFIG_KEYS}
    cfg["daily_cap"] = DEFAULT_DAILY_CAP
    path = _home() / "config.json"
    if not path.exists():
        template = {
            "_help": ("Fill in the fields below (or set the matching "
                      "JARVIS_OUTREACH_* values in .env). price_line is your "
                      "own price, in your own words; never a claim about "
                      "other companies. mailing_address and the opt-out "
                      "line are required by US email law."),
            **{key: "" for key in CONFIG_KEYS},
            "daily_cap": DEFAULT_DAILY_CAP,
        }
        try:
            path.write_text(json.dumps(template, indent=2))
        except OSError:
            pass
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        for key in CONFIG_KEYS:
            if isinstance(raw.get(key), str):
                cfg[key] = raw[key]
        if "daily_cap" in raw:
            cfg["daily_cap"] = raw["daily_cap"]
    for key, env in ENV_KEYS.items():
        value = os.getenv(env, "").strip()
        if value:
            cfg[key] = value
    cfg["daily_cap"] = _int_arg(os.getenv("JARVIS_OUTREACH_DAILY_CAP")
                                or cfg.get("daily_cap"),
                                DEFAULT_DAILY_CAP, 1, MAX_DAILY_CAP)
    return cfg


def _smtp_config(cfg: dict) -> dict:
    port_raw = os.getenv(SMTP_ENV["port"], "").strip()
    try:
        port = int(port_raw) if port_raw else 587
    except ValueError:
        port = 587
    return {
        "host": os.getenv(SMTP_ENV["host"], "").strip(),
        "port": max(1, min(65535, port)),
        "user": os.getenv(SMTP_ENV["user"], "").strip(),
        "password": os.getenv(SMTP_ENV["password"], ""),
        "from": (os.getenv(SMTP_ENV["from"], "").strip()
                 or cfg.get("sender_email", "").strip()),
    }


def _resolve(state: dict, ref) -> dict | None:
    """Find a saved lead by list number, id, exact name or unique prefix."""
    key = str(ref or "").strip()
    if not key:
        return None
    leads = state["leads"]
    if key.isdigit():
        index = int(key) - 1
        return leads[index] if 0 <= index < len(leads) else None
    low = key.lower()
    for lead in leads:
        if str(lead.get("id") or "").lower() == low:
            return lead
    for lead in leads:
        if str(lead.get("name") or "").lower() == low:
            return lead
    hits = [lead for lead in leads
            if str(lead.get("name") or "").lower().startswith(low)
            or str(lead.get("id") or "").lower().startswith(low)]
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# Part 1 — find barbershops with no website
# ---------------------------------------------------------------------------

def _http_json(url: str, params: dict | None = None,
               data: bytes | None = None):
    """GET (or POST when `data` is given) JSON.  The one network seam."""
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _geocode(area: str) -> tuple[float, float]:
    data = _http_json(NOMINATIM_URL, params={
        "q": area, "format": "json", "limit": 1})
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise ValueError("area not found")
    return float(data[0]["lat"]), float(data[0]["lon"])


def _overpass(lat: float, lon: float, radius_m: int) -> list[dict]:
    query = (
        "[out:json][timeout:25];"
        "("
        f'node["shop"="barber"](around:{radius_m},{lat},{lon});'
        f'way["shop"="barber"](around:{radius_m},{lat},{lon});'
        f'relation["shop"="barber"](around:{radius_m},{lat},{lon});'
        ");"
        "out center tags;"
    )
    body = urllib.parse.urlencode({"data": query}).encode("utf-8")
    data = _http_json(OVERPASS_URL, data=body)
    elements = data.get("elements") if isinstance(data, dict) else None
    return [item for item in elements if isinstance(item, dict)] \
        if isinstance(elements, list) else []


def _has_website(tags: dict) -> bool:
    return any(str(tags.get(key) or "").strip() for key in WEBSITE_KEYS)


def _lead_from_element(element: dict, area: str) -> dict | None:
    """One Overpass element -> a lead, or None if it is not a usable lead."""
    tags = element.get("tags")
    if not isinstance(tags, dict):
        return None
    if _has_website(tags):
        return None
    name = " ".join(str(tags.get("name") or "").split())
    etype = element.get("type")
    eid = element.get("id")
    if not name or etype not in ("node", "way", "relation") \
            or not isinstance(eid, int):
        return None
    center = element.get("center") if isinstance(element.get("center"), dict) \
        else {}
    lat = element.get("lat", center.get("lat"))
    lon = element.get("lon", center.get("lon"))
    try:
        lat = round(float(lat), 6)
        lon = round(float(lon), 6)
    except (TypeError, ValueError):
        lat = lon = 0.0

    street = " ".join(part for part in (
        str(tags.get("addr:housenumber") or "").strip(),
        str(tags.get("addr:street") or "").strip()) if part)
    city = str(tags.get("addr:city") or "").strip()
    region = str(tags.get("addr:state") or "").strip()
    postcode = str(tags.get("addr:postcode") or "").strip()
    state_line = " ".join(part for part in (region, postcode) if part)
    address = ", ".join(part for part in (street, city, state_line) if part)

    email = str(tags.get("email") or tags.get("contact:email") or "").strip()
    if email.lower().startswith("mailto:"):
        email = email[7:].strip()
    phone = str(tags.get("phone") or tags.get("contact:phone") or "").strip()

    def _link(*keys) -> str:
        for key in keys:
            value = str(tags.get(key) or "").strip()
            if _valid_url(value):
                return value[:200]
        return ""

    return {
        "id": f"osm-{etype}-{eid}",
        "name": name[:120],
        "address": address[:200],
        "city": city[:80],
        "phone": phone[:60],
        "email": email[:120] if _valid_email(email) else "",
        "hours": str(tags.get("opening_hours") or "").strip()[:120],
        "facebook": _link("contact:facebook", "facebook"),
        "instagram": _link("contact:instagram", "instagram"),
        "lat": lat,
        "lon": lon,
        "area": area[:80],
        "status": "new",
        "demo_rel": "",
        "demo_theme": "",
        "demo_built_at": 0.0,
        "subject": "",
        "body": "",
        "drafted_at": 0.0,
        "approved_at": 0.0,
        "sent_at": 0.0,
        "send_error": "",
        "found_at": time.time(),
    }


def find_leads(args: dict) -> str:
    area = " ".join(str(args.get("area") or "").split())
    if not area:
        return "Tell me the city or ZIP code to scan, sir."
    if len(area) > 80:
        return "That area name is too long. Give me a city or ZIP code."
    radius = _int_arg(args.get("radius_m"), DEFAULT_RADIUS_M, 500, MAX_RADIUS_M)
    limit = _int_arg(args.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT)
    try:
        lat, lon = _geocode(area)
    except Exception:
        return (f"I could not look up {_clean(area)} on OpenStreetMap. "
                "Check the spelling or the connection, then try again.")
    try:
        elements = _overpass(lat, lon, radius)
    except Exception:
        return "OpenStreetMap did not answer. Try the scan again in a moment."

    found: list[dict] = []
    for element in elements:
        lead = _lead_from_element(element, area)
        if lead is not None:
            found.append(lead)
        if len(found) >= limit:
            break

    if not found:
        return (f"No barbershops without a website came up near "
                f"{_clean(area)}. Try a bigger radius, sir.")

    with _lock:
        state = _load()
        by_id = {str(l.get("id")): l for l in state["leads"]}
        new_count = 0
        for lead in found:
            existing = by_id.get(lead["id"])
            if existing is None:
                state["leads"].append(lead)
                by_id[lead["id"]] = lead
                new_count += 1
            else:
                # Refresh what the map knows; keep our own notes and status.
                for key in ("name", "address", "city", "phone", "email",
                            "hours", "facebook", "instagram", "lat", "lon",
                            "area"):
                    if lead[key]:
                        existing[key] = lead[key]
        _save(state)

    parts = []
    for lead in found[:6]:
        phone = _clean(lead["phone"], 24) if lead["phone"] else "no phone"
        email = "has email" if lead["email"] else "no email"
        parts.append(f"{_clean(lead['name'])} ({phone}, {email})")
    more = len(found) - 6
    tail = f"; and {more} more" if more > 0 else ""
    return (f"Found {len(found)} barbershops with no website near "
            f"{_clean(area)}, {new_count} new: " + "; ".join(parts) + tail + ".")


def list_leads(args: dict) -> str:
    wanted = str(args.get("status") or "").strip().lower()
    with _lock:
        state = _load()
    leads = state["leads"]
    if not leads:
        return "No leads are saved yet. Ask me to scan an area first."
    lines = []
    for index, lead in enumerate(leads, 1):
        status = str(lead.get("status") or "new")
        if wanted and status != wanted:
            continue
        bits = [_STATUS_LABELS.get(status, status)]
        if lead.get("phone"):
            bits.append("phone")
        if lead.get("email"):
            bits.append("email")
        if lead.get("demo_rel"):
            bits.append("demo ready")
        lines.append(f"{index}. {_clean(lead.get('name'))} — "
                     + ", ".join(bits))
    if not lines:
        return f"No leads are marked {_clean(wanted)}."
    shown = lines[:12]
    more = len(lines) - len(shown)
    tail = f"; and {more} more" if more > 0 else ""
    return f"{len(lines)} leads: " + "; ".join(shown) + tail + "."


# ---------------------------------------------------------------------------
# Part 3 — demo sites, one look per shop
# ---------------------------------------------------------------------------

THEMES: list[dict] = [
    {
        "key": "midnight", "label": "Midnight Fade", "hero": "split",
        "bg": "#0b1120", "panel": "#141d33", "text": "#f2f5ff",
        "muted": "#98a4c2", "line": "rgba(255,255,255,.12)",
        "accents": ["#3d8bff", "#38d6c0"], "btn": "#06101f",
        "heading": "'Arial Black', Impact, 'Helvetica Neue', sans-serif",
        "body": "system-ui, 'Segoe UI', Arial, sans-serif",
        "radius": "16px", "caps": "uppercase",
        "tagline": "Sharp cuts. Clean lines. No fuss.",
        "extra": (
            "body{background:radial-gradient(900px 520px at 85% -10%,"
            "rgba(61,139,255,.30),transparent 62%),var(--bg)}"
            ".hero-split .art{height:300px;border-radius:calc(var(--radius)*2);"
            "background:linear-gradient(160deg,var(--accent) -10%,#0b1120 72%),"
            "repeating-linear-gradient(45deg,rgba(255,255,255,.10) 0 3px,"
            "transparent 3px 12px);background-blend-mode:screen}"
        ),
    },
    {
        "key": "pole", "label": "Barber Pole Classic", "hero": "center",
        "bg": "#fbf4e6", "panel": "#ffffff", "text": "#1d2433",
        "muted": "#5c6474", "line": "rgba(29,36,51,.14)",
        "accents": ["#d62828", "#1d3557"], "btn": "#ffffff",
        "heading": "Georgia, 'Times New Roman', serif",
        "body": "Georgia, 'Times New Roman', serif",
        "radius": "6px", "caps": "uppercase",
        "tagline": "A classic barbershop in your neighbourhood.",
        "extra": (
            ".pole{height:12px;background:repeating-linear-gradient(135deg,"
            "#d62828 0 14px,#ffffff 14px 28px,#1d3557 28px 42px)}"
            ".hero-center .art{width:100%;max-width:420px;height:26px;"
            "border-radius:99px;margin-top:30px;background:repeating-linear-gradient("
            "115deg,#d62828 0 12px,#fff 12px 24px,#1d3557 24px 36px)}"
        ),
    },
    {
        "key": "copper", "label": "Copper Shop", "hero": "editorial",
        "bg": "#f5e9dc", "panel": "#fffaf3", "text": "#2b1d14",
        "muted": "#6d5847", "line": "rgba(43,29,20,.16)",
        "accents": ["#b5622a", "#8c3b2e"], "btn": "#fffaf3",
        "heading": "Palatino, 'Palatino Linotype', 'Book Antiqua', serif",
        "body": "'Trebuchet MS', Verdana, sans-serif",
        "radius": "4px", "caps": "uppercase",
        "tagline": "Good cuts, honest prices, straight talk.",
        "extra": (
            "body{background-image:repeating-linear-gradient(0deg,"
            "rgba(43,29,20,.035) 0 1px,transparent 1px 5px)}"
            ".hero-editorial .art{height:280px;border-radius:50%;"
            "background:radial-gradient(circle at 35% 30%,#e0a06c,var(--accent) 55%,"
            "#2b1d14 100%);box-shadow:0 18px 40px rgba(43,29,20,.25)}"
            ".hero-editorial .hero-copy{border-left:5px solid var(--accent);"
            "padding-left:26px}"
        ),
    },
    {
        "key": "slate", "label": "Clean Slate", "hero": "banner",
        "bg": "#ffffff", "panel": "#f4f5f6", "text": "#101114",
        "muted": "#5b6068", "line": "rgba(16,17,20,.12)",
        "accents": ["#1f6f5c", "#111114"], "btn": "#ffffff",
        "heading": "'Helvetica Neue', Arial, sans-serif",
        "body": "'Helvetica Neue', Arial, sans-serif",
        "radius": "2px", "caps": "none",
        "tagline": "Your neighbourhood barber.",
        "extra": (
            ".pole{height:0}"
            ".hero-banner{padding:88px 0 64px;border-bottom:1px solid var(--line)}"
            ".hero-banner h1{font-size:clamp(3rem,10vw,6.4rem);letter-spacing:-.04em;"
            "font-weight:800;text-transform:none}"
            ".hero-banner .lede{font-size:1.3rem}"
            ".cards li{border-color:transparent}"
            ".cards strong{font-family:var(--body);font-weight:700}"
        ),
    },
    {
        "key": "botanical", "label": "Botanical Room", "hero": "frame",
        "bg": "#10261f", "panel": "#16352b", "text": "#f3f7f0",
        "muted": "#a8c2b4", "line": "rgba(243,247,240,.14)",
        "accents": ["#f0c86a", "#8fd3a8"], "btn": "#10261f",
        "heading": "'Trebuchet MS', 'Gill Sans', sans-serif",
        "body": "system-ui, 'Segoe UI', Arial, sans-serif",
        "radius": "22px", "caps": "uppercase",
        "tagline": "Fresh looks, calm space.",
        "extra": (
            "body{background:radial-gradient(700px 500px at 10% 100%,"
            "rgba(143,211,168,.16),transparent 60%),var(--bg)}"
            ".hero-frame .hero-card{display:grid;grid-template-columns:1.1fr .9fr;"
            "gap:30px;align-items:center;background:var(--panel);border:1px solid "
            "var(--line);border-radius:calc(var(--radius)*1.4);padding:44px}"
            ".hero-frame .art{height:260px;border-radius:999px 999px 26px 26px;"
            "background:linear-gradient(180deg,var(--accent),#2e7d5b)}"
            "@media(max-width:720px){.hero-frame .hero-card{grid-template-columns:1fr}}"
        ),
    },
    {
        "key": "sunset", "label": "Sunset Studio", "hero": "banner",
        "bg": "#fff4ec", "panel": "#ffffff", "text": "#2a1410",
        "muted": "#7a564c", "line": "rgba(42,20,16,.14)",
        "accents": ["#e2574c", "#c2410c"], "btn": "#2a1410",
        "heading": "'Arial Rounded MT Bold', 'Trebuchet MS', sans-serif",
        "body": "system-ui, 'Segoe UI', Arial, sans-serif",
        "radius": "26px", "caps": "uppercase",
        "tagline": "Walk in. Leave sharper.",
        "extra": (
            ".pole{height:0}"
            ".hero-banner{background:linear-gradient(120deg,#ff8f6b,#ffb84d 48%,"
            "#e2574c);border-radius:0 0 40px 40px;color:#2a1410}"
            ".hero-banner .eyebrow{color:#7a1f13}"
            ".hero-banner .lede{color:#44221a}"
            ".hero-banner .btn{background:#2a1410;color:#fff;border-color:#2a1410}"
            ".hero-banner .btn.ghost{background:transparent;color:#2a1410;"
            "border-color:#2a1410}"
            ".cards li{box-shadow:0 10px 24px rgba(226,87,76,.12);"
            "border-color:transparent}"
        ),
    },
    {
        "key": "blueprint", "label": "Blueprint", "hero": "editorial",
        "bg": "#0d2b52", "panel": "#0f3260", "text": "#eaf4ff",
        "muted": "#9db8d8", "line": "rgba(234,244,255,.25)",
        "accents": ["#62c6ff", "#ffd166"], "btn": "#0d2b52",
        "heading": "'Courier New', Courier, monospace",
        "body": "'Courier New', Courier, monospace",
        "radius": "0px", "caps": "uppercase",
        "tagline": "Precision fades and classic cuts.",
        "extra": (
            "body{background-color:#0d2b52;background-image:"
            "linear-gradient(rgba(255,255,255,.08) 1px,transparent 1px),"
            "linear-gradient(90deg,rgba(255,255,255,.08) 1px,transparent 1px);"
            "background-size:28px 28px}"
            ".cards li,.box{border-style:dashed}"
            ".hero-editorial .art{height:260px;border:2px solid var(--accent);"
            "background:repeating-linear-gradient(90deg,transparent 0 22px,"
            "rgba(98,198,255,.22) 22px 24px),repeating-linear-gradient(0deg,"
            "transparent 0 22px,rgba(98,198,255,.22) 22px 24px)}"
            ".hero-editorial .hero-copy{border-left:3px dashed var(--accent);"
            "padding-left:24px}"
            "h1{letter-spacing:-.02em}"
        ),
    },
    {
        "key": "noir", "label": "Noir & Gold", "hero": "center",
        "bg": "#0a0a0a", "panel": "#141210", "text": "#f4efe4",
        "muted": "#b9ad97", "line": "rgba(212,175,55,.30)",
        "accents": ["#d4af37", "#c9a227"], "btn": "#0a0a0a",
        "heading": "Georgia, 'Times New Roman', serif",
        "body": "system-ui, 'Segoe UI', Arial, sans-serif",
        "radius": "0px", "caps": "uppercase",
        "tagline": "The fine art of the cut.",
        "extra": (
            ".pole{height:2px;background:linear-gradient(90deg,transparent,"
            "var(--accent),transparent)}"
            ".hero-center h1{text-transform:uppercase;letter-spacing:.08em;"
            "font-size:clamp(2rem,6vw,4rem);font-weight:400}"
            ".hero-center .eyebrow{display:flex;align-items:center;gap:14px;"
            "justify-content:center}"
            ".hero-center .eyebrow::before,.hero-center .eyebrow::after{"
            "content:'';height:1px;width:56px;background:var(--accent)}"
            ".hero-center .art{width:64px;height:64px;margin:30px auto 0;"
            "transform:rotate(45deg);border:1px solid var(--accent);"
            "background:radial-gradient(circle,var(--accent) 0 6px,transparent 7px)}"
            ".cards li{background:transparent}"
        ),
    },
]
THEME_BY_KEY = {theme["key"]: theme for theme in THEMES}

SERVICES = (
    ("Haircut", "A classic cut, shaped to suit you."),
    ("Skin fade", "A clean fade from skin to the top."),
    ("Beard trim", "Shape, tidy and line up."),
    ("Line up", "Sharp edges around the hairline."),
    ("Kids cut", "Patient, quick cuts for children."),
    ("Hot towel shave", "A close shave with a hot towel."),
)

_BASE_CSS = """
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--body);line-height:1.6;font-size:17px}
a{color:inherit}
.wrap{width:min(1080px,92vw);margin:0 auto}
.pole{height:6px;background:var(--accent)}
header.top{padding:18px 0;border-bottom:1px solid var(--line)}
header.top .wrap{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between}
.brand{font-family:var(--heading);font-size:1.15rem;letter-spacing:.06em;text-decoration:none;text-transform:var(--caps)}
nav{display:flex;flex-wrap:wrap;gap:16px;font-size:.92rem}
nav a{text-decoration:none;opacity:.85}
nav a:hover{text-decoration:underline;opacity:1}
.hero{padding:64px 0}
.hero .wrap{display:grid;gap:34px;align-items:center}
.hero-copy .lede{font-size:1.18rem}
h1{font-family:var(--heading);font-size:clamp(2.4rem,7vw,4.6rem);line-height:1.04;margin:.25em 0 .3em;text-transform:var(--caps)}
h2{font-family:var(--heading);font-size:clamp(1.5rem,3.2vw,2.1rem);margin:0 0 8px}
.eyebrow{margin:0;font-size:.8rem;letter-spacing:.18em;text-transform:uppercase;color:var(--accent);font-weight:700}
.lede{font-size:1.15rem;color:var(--muted);max-width:48ch;margin:0}
.cta{display:flex;flex-wrap:wrap;gap:12px;margin-top:26px}
.btn{display:inline-block;padding:12px 20px;border-radius:var(--radius);background:var(--accent);color:var(--btn);font-weight:700;text-decoration:none;border:1px solid var(--accent)}
.btn.ghost{background:transparent;color:var(--text);border-color:var(--line)}
.hero-split .wrap,.hero-editorial .wrap{grid-template-columns:1.15fr .85fr}
.hero-split .art,.hero-editorial .art{width:100%;min-height:120px}
.hero-center{padding:76px 0}
.hero-center .wrap{display:block;text-align:center}
.hero-center .lede{margin:0 auto}
.hero-center .cta{justify-content:center}
.hero-center .art{width:min(320px,70vw);height:70px;margin:30px auto 0;border-radius:99px;background:var(--accent);opacity:.9}
.hero-frame .hero-card h1{margin-top:.3em}
section{padding:60px 0}
.note{color:var(--muted);font-size:.92rem;margin:0}
.cards{list-style:none;padding:0;margin:24px 0 0;display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}
.cards li{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:20px}
.cards strong{display:block;font-family:var(--heading);font-size:1.08rem;margin-bottom:4px}
.cards span{color:var(--muted);font-size:.95rem}
.two{display:grid;gap:24px;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));margin-top:20px}
.box{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:24px}
.box h3{margin:0 0 8px;font-family:var(--heading);font-size:1.05rem;letter-spacing:.04em;text-transform:var(--caps)}
.box p{margin:0 0 6px}
.box a{color:var(--accent)}
.socials{display:flex;gap:16px;margin-top:10px}
footer{padding:34px 0 46px;border-top:1px solid var(--line);color:var(--muted);font-size:.85rem}
footer .demo{max-width:74ch;margin:0}
@media(max-width:720px){
.hero-split .wrap,.hero-editorial .wrap{grid-template-columns:1fr}
.hero-split .art,.hero-editorial .art{height:170px}
}
"""


def _slug(lead: dict) -> str:
    base = _SLUG_RE.sub("-", str(lead.get("name") or "").lower()).strip("-")
    if not base:
        base = "shop"
    digest = hashlib.sha1(str(lead.get("id") or "").encode("utf-8")).hexdigest()[:6]
    return f"{base[:40]}-{digest}"


def _pick_theme(state: dict, lead: dict) -> dict:
    """Give this shop a theme no other saved shop has used yet, if possible."""
    current = THEME_BY_KEY.get(str(lead.get("demo_theme") or ""))
    if current is not None:
        return current
    counts = {t["key"]: 0 for t in THEMES}
    for other in state["leads"]:
        if other is lead:
            continue
        key = str(other.get("demo_theme") or "")
        if key in counts:
            counts[key] += 1
    fewest = min(counts.values())
    candidates = [t for t in THEMES if counts[t["key"]] == fewest]
    digest = hashlib.sha1(str(lead.get("id") or lead.get("name") or "")
                          .encode("utf-8")).hexdigest()
    return candidates[int(digest, 16) % len(candidates)]


def _pick_accent(theme: dict, lead: dict) -> str:
    digest = hashlib.sha1(str(lead.get("id") or "").encode("utf-8")).hexdigest()
    return theme["accents"][int(digest, 16) % len(theme["accents"])]


def _map_link(lead: dict) -> str:
    lat, lon = lead.get("lat"), lead.get("lon")
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return ""
    if lat == 0.0 and lon == 0.0:
        return ""
    return (f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}"
            f"#map=17/{lat}/{lon}")


def _site_css(theme: dict, accent: str) -> str:
    return (
        ":root{"
        f"--bg:{theme['bg']};--panel:{theme['panel']};--text:{theme['text']};"
        f"--muted:{theme['muted']};--line:{theme['line']};--accent:{accent};"
        f"--btn:{theme['btn']};--heading:{theme['heading']};--body:{theme['body']};"
        f"--radius:{theme['radius']};--caps:{theme['caps']};"
        "}\n" + _BASE_CSS + theme["extra"]
    )


def render_site(lead: dict, theme: dict, accent: str, owner: str = "") -> str:
    """One self-contained HTML page for one shop, in the chosen theme."""
    e = html.escape
    name = e(str(lead.get("name") or "Barbershop"))
    name_text = str(lead.get("name") or "Barbershop")
    city = e(str(lead.get("city") or ""))
    address = e(str(lead.get("address") or ""))
    hours_raw = str(lead.get("hours") or "").strip()
    phone_raw = str(lead.get("phone") or "").strip()
    tel = _tel(phone_raw)
    directions = _map_link(lead)
    owner_text = _one_line(owner)

    title = f"{name_text} | Barbershop" + (f" in {lead.get('city')}" if city else "")
    description = (f"{name_text} is a barbershop"
                   + (f" in {lead.get('city')}" if city else "")
                   + ". Services, hours, phone and directions.")

    eyebrow = "Barbershop" + (f" · {city}" if city else "")
    cta = []
    if tel:
        cta.append(f'<a class="btn" href="tel:{e(tel, quote=True)}">'
                   f'Call {e(phone_raw)}</a>')
    else:
        cta.append('<span class="btn">Call the shop to book</span>')
    if directions:
        cta.append(f'<a class="btn ghost" href="{e(directions, quote=True)}" '
                   'target="_blank" rel="noopener">Get directions</a>')

    services = "".join(
        f"<li><strong>{e(title_)}</strong><span>{e(blurb)}</span></li>"
        for title_, blurb in SERVICES)

    hours_html = (e(hours_raw) if hours_raw
                  else "Call the shop for current hours.")
    hours_note = ("Hours can change on holidays. "
                  "Call ahead to be sure." if hours_raw else "")

    visit_bits = []
    if address:
        visit_bits.append(f"<p>{address}</p>")
    if tel:
        visit_bits.append(f'<p><a href="tel:{e(tel, quote=True)}">'
                          f'{e(phone_raw)}</a></p>')
    if directions:
        visit_bits.append(f'<p><a href="{e(directions, quote=True)}" '
                          'target="_blank" rel="noopener">Find us on the map</a></p>')
    socials = []
    for label, key in (("Facebook", "facebook"), ("Instagram", "instagram")):
        url = str(lead.get(key) or "")
        if _valid_url(url):
            socials.append(f'<a href="{e(url, quote=True)}" target="_blank" '
                           f'rel="noopener">{label}</a>')
    if socials:
        visit_bits.append('<div class="socials">' + "".join(socials) + "</div>")
    if not visit_bits:
        visit_bits.append("<p>Call the shop for the address.</p>")

    hero_copy = (
        f'<div class="hero-copy">'
        f'<p class="eyebrow">{eyebrow}</p>'
        f"<h1>{name}</h1>"
        f'<p class="lede">{e(theme["tagline"])}</p>'
        f'<div class="cta">{"".join(cta)}</div>'
        "</div>"
    )
    art = '<div class="art" aria-hidden="true"></div>'
    hero = theme["hero"]
    if hero in ("split", "editorial"):
        hero_inner = f'<div class="wrap">{hero_copy}{art}</div>'
    elif hero == "frame":
        hero_inner = (f'<div class="wrap"><div class="hero-card">'
                      f"{hero_copy}{art}</div></div>")
    elif hero == "banner":
        hero_inner = f'<div class="wrap">{hero_copy}</div>'
    else:  # center
        hero_inner = (f'<div class="wrap">{hero_copy}{art}</div>')

    demo_by = (f" Sample website made for {name} by {e(owner_text)} "
               "as a demo. This is not the shop's official site."
               if owner_text else
               f" Sample website made for {name} as a demo. "
               "This is not the shop's official site.")

    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{e(title)}</title>\n"
        f'<meta name="description" content="{e(description, quote=True)}">\n'
        f"<style>{_site_css(theme, accent)}</style>\n"
        f'</head>\n<body class="hero-{e(hero)}">\n'
        '<div class="pole" aria-hidden="true"></div>\n'
        '<header class="top"><div class="wrap">'
        f'<a class="brand" href="#top">{name}</a>'
        '<nav><a href="#services">Services</a><a href="#hours">Hours</a>'
        '<a href="#visit">Visit</a></nav></div></header>\n'
        f'<main><section class="hero" id="top">{hero_inner}</section>\n'
        '<section id="services"><div class="wrap"><h2>Services</h2>'
        '<p class="note">Prices: call or ask in the shop.</p>'
        f'<ul class="cards">{services}</ul></div></section>\n'
        '<section id="hours"><div class="wrap"><h2>Hours</h2>'
        f'<div class="box"><p>{hours_html}</p>'
        + (f'<p class="note">{hours_note}</p>' if hours_note else "")
        + "</div></div></section>\n"
        '<section id="visit"><div class="wrap"><h2>Visit</h2>'
        '<div class="box"><h3>Find us</h3>' + "".join(visit_bits)
        + "</div></div></section>\n</main>\n"
        f'<footer><div class="wrap"><p class="demo">{demo_by}</p></div></footer>\n'
        "</body>\n</html>\n"
    )


def build_demo_site(args: dict) -> str:
    with _lock:
        state = _load()
        lead = _resolve(state, args.get("lead"))
        if lead is None:
            return ("I could not find that lead. Ask me to list the leads "
                    "first, then give me the shop name.")
        theme = _pick_theme(state, lead)
        accent = _pick_accent(theme, lead)
        slug = _slug(lead)
        folder = _home() / "demo-sites" / slug
        folder.mkdir(parents=True, exist_ok=True)
        page = folder / "index.html"
        owner = _config().get("business_name", "")
        page.write_text(render_site(lead, theme, accent, owner=owner),
                        encoding="utf-8")
        lead["demo_rel"] = f"demo-sites/{slug}/index.html"
        lead["demo_theme"] = theme["key"]
        lead["demo_built_at"] = time.time()
        if lead.get("status") in ("new", None, ""):
            lead["status"] = "demo_built"
        _save(state)
    return (f"Built the demo site for {_clean(lead.get('name'))} in the "
            f"{theme['label']} style. It is saved at {page}. "
            "Open it to look at it, or tell me to publish it.")


# ---------------------------------------------------------------------------
# Part 4 — draft, approval, send
# ---------------------------------------------------------------------------

def _compose_email(lead: dict, cfg: dict, demo_url: str) -> tuple[str, str]:
    name = _one_line(lead.get("name"))[:80]
    sender = _one_line(cfg.get("sender_name"))[:80]
    business = _one_line(cfg.get("business_name"))[:80]
    price = _one_line(cfg.get("price_line"))[:160]
    address = _one_line(cfg.get("mailing_address"))[:160]
    subject = f"A website demo for {name}"[:120]
    body = (
        f"Hi {name} team,\n\n"
        f"I'm {sender} with {business}. I made a sample website for {name} "
        "so you can see what one would look like for your shop:\n\n"
        f"{demo_url}\n\n"
        "It shows your address, phone, hours and services. If you like it, "
        f"I can set up a real site for you. {price}\n\n"
        "Just reply to this email if you want to talk. If you would rather "
        "not hear from me again, reply STOP and I will not contact you "
        "again.\n\n"
        f"Thanks,\n{sender}\n{business}\n{address}\n"
    )
    return subject, body


def draft_outreach(args: dict) -> str:
    with _lock:
        state = _load()
        lead = _resolve(state, args.get("lead"))
        if lead is None:
            return ("I could not find that lead. Ask me to list the leads "
                    "first, then give me the shop name.")
        name = _clean(lead.get("name"))
        status = str(lead.get("status") or "new")
        if status in _DONE_STATUSES:
            return (f"{name} is already marked "
                    f"{_STATUS_LABELS.get(status, status)}. "
                    "I will not write a second email.")
        if not lead.get("demo_rel"):
            return (f"No demo site is built for {name} yet. "
                    "Ask me to build the demo first.")
        cfg = _config()
        missing = [label for key, label in REQUIRED_FIELDS if not cfg.get(key)]
        if missing:
            return ("Before I write it, fill in " + "; ".join(missing)
                    + " in " + str(_home() / "config.json")
                    + " (or the JARVIS_OUTREACH_* values in .env).")
        demo_url = str(args.get("demo_url") or "").strip() \
            or str(cfg.get("demo_base_url") or "").strip()
        if not _valid_url(demo_url):
            return ("I need a web link to the demo site before I write the "
                    "email. Publish the demo page and give me its link, or "
                    "set demo_base_url in the outreach config.")
        subject, body = _compose_email(lead, cfg, demo_url)
        lead.update(subject=subject, body=body, drafted_at=time.time(),
                    approved_at=0.0, sent_at=0.0, send_error="",
                    status="drafted")
        _save(state)
    note = ""
    if not lead.get("email"):
        note = (f" No email address is saved for {name}, so add one before "
                "sending; the Outreach agent can write a phone script too.")
    return (f"Draft saved for {name}. Subject: {_clean(subject, 100)}." + note +
            " Read it to the user and ask if they approve it before I send.")


def approve_outreach(args: dict) -> str:
    with _lock:
        state = _load()
        lead = _resolve(state, args.get("lead"))
        if lead is None:
            return ("I could not find that lead. Ask me to list the leads "
                    "first, then give me the shop name.")
        name = _clean(lead.get("name"))
        status = str(lead.get("status") or "new")
        if status == "approved":
            return f"The email to {name} is already approved and waiting to be sent."
        if status == "sent":
            return f"The email to {name} was already sent. I will not send it twice."
        if status in _CONTACT_STATUSES:
            return (f"{name} is marked {_STATUS_LABELS.get(status, status)}. "
                    "No email will go out.")
        if status != "drafted":
            return (f"There is no draft for {name} yet. "
                    "Ask me to draft the email first.")
        lead["approved_at"] = time.time()
        lead["status"] = "approved"
        _save(state)
    return (f"Approved the email to {name}. Nothing has gone out yet; "
            "say send it when you want it sent.")


def _build_message(cfg: dict, smtp: dict, to_addr: str, subject: str,
                   body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((_one_line(cfg.get("sender_name")), smtp["from"]))
    msg["To"] = to_addr
    msg["Subject"] = _one_line(subject)
    msg["Reply-To"] = smtp["from"]
    msg["List-Unsubscribe"] = f"<mailto:{smtp['from']}?subject=STOP>"
    msg.set_content(body)
    return msg


def _smtp_send(smtp: dict, msg: EmailMessage) -> None:
    """The one SMTP seam.  Port 465 is implicit TLS; anything else uses
    STARTTLS unless the port is 25."""
    port = smtp["port"]
    if port == 465:
        server = smtplib.SMTP_SSL(smtp["host"], port, timeout=30,
                                  context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(smtp["host"], port, timeout=30)
        if port != 25:
            server.starttls(context=ssl.create_default_context())
    try:
        if smtp["user"] and smtp["password"]:
            server.login(smtp["user"], smtp["password"])
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def send_outreach(args: dict) -> str:
    with _lock:
        state = _load()
        lead = _resolve(state, args.get("lead"))
        if lead is None:
            return ("I could not find that lead. Ask me to list the leads "
                    "first, then give me the shop name.")
        name = _clean(lead.get("name"))
        status = str(lead.get("status") or "new")
        if status == "sent":
            return f"The email to {name} was already sent. I will not send it twice."
        if status in _CONTACT_STATUSES:
            return (f"{name} is marked {_STATUS_LABELS.get(status, status)}. "
                    "No email will go out.")
        if status != "approved":
            return (f"The draft for {name} is not approved yet. "
                    "Ask the user first, then approve it.")
        to_addr = str(lead.get("email") or "").strip()
        if not _valid_email(to_addr):
            return (f"No usable email address is saved for {name}. "
                    "Add one before sending.")
        cfg = _config()
        smtp = _smtp_config(cfg)
        missing = [label for key, label in SMTP_REQUIRED if not smtp.get(key)]
        if missing:
            return ("No email sender is set up yet. Add "
                    + ", ".join(missing)
                    + " to .env, then ask me to send it again. "
                    "The approved draft is saved.")
        today = date.today()
        sent_today = sum(
            1 for item in state["leads"]
            if item.get("sent_at")
            and date.fromtimestamp(float(item["sent_at"])) == today)
        if sent_today >= cfg["daily_cap"]:
            return (f"The daily limit of {cfg['daily_cap']} emails is reached. "
                    "Try again tomorrow.")
        subject = str(lead.get("subject") or "").strip()
        body = str(lead.get("body") or "").strip()
        if not subject or not body:
            return (f"The saved draft for {name} is empty. "
                    "Ask me to draft it again.")
        msg = _build_message(cfg, smtp, to_addr, subject, body)
        try:
            _smtp_send(smtp, msg)
        except Exception as exc:
            lead["send_error"] = _one_line(exc)[:200]
            _save(state)
            return (f"The email to {name} did not go out: "
                    f"{_clean(exc, 100)}. The draft is still approved.")
        lead.update(status="sent", sent_at=time.time(), send_error="")
        _save(state)
    return f"Sent the email to {name}."


def mark_lead(args: dict) -> str:
    status = str(args.get("status") or "").strip().lower()
    if status not in _CONTACT_STATUSES:
        return "Use one of: replied, not_interested, opted_out."
    with _lock:
        state = _load()
        lead = _resolve(state, args.get("lead"))
        if lead is None:
            return ("I could not find that lead. Ask me to list the leads "
                    "first, then give me the shop name.")
        lead["status"] = status
        _save(state)
    name = _clean(lead.get("name"))
    if status == "replied":
        return f"Marked {name} as replied. No more emails will go out to them."
    if status == "not_interested":
        return f"Marked {name} as not interested. No more emails will go out."
    return f"Marked {name} as opted out. They will not be contacted again."
