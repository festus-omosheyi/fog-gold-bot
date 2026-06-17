"""
╔══════════════════════════════════════════════════════════════╗
║          FOG GOLD INTELLIGENCE BOT  — v4.0                  ║
║          XAUUSD Macroeconomic Event Engine                   ║
║          Built for: Godstime / FOG Trading                   ║
╚══════════════════════════════════════════════════════════════╝

HOW IT WORKS:
  • Fetches the FULL week calendar once per day from jblanked.com
    (free tier = 1 req/day — so we cache smartly)
  • Filters for HIGH + MEDIUM impact USD events relevant to XAUUSD
  • Sends a Daily Briefing every morning (05:00 UTC)
  • Sends a 30-min PRE-EVENT alert before each event
  • Sends a POST-EVENT alert with Actual vs Forecast + XAUUSD bias
  • Sends a Weekly Preview every Sunday (18:00 UTC)
  • Auto-deletes post-event messages after 10 minutes
  • All messages formatted cleanly for mobile Telegram

DEPLOY ON RENDER / RAILWAY / VPS:
  Set environment variables:
    BOT_TOKEN     = your Telegram bot token
    GROUP_ID      = your Telegram group/channel chat ID
    NEWS_API_KEY  = your jblanked.com API key
"""

import os
import time
import json
import threading
import requests
from datetime import datetime, timezone, timedelta
from flask import Flask, jsonify

app = Flask(__name__)

# ──────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────
BOT_TOKEN    = os.environ.get("BOT_TOKEN", "")
GROUP_ID     = os.environ.get("GROUP_ID", "")
NEWS_API_KEY = os.environ.get("NEWS_API_KEY", "")

# Timing
PRE_ALERT_MINUTES   = 30        # warn X mins before event
POST_POLL_INTERVAL  = 60        # seconds between checking if event released
MAIN_LOOP_INTERVAL  = 45        # seconds between main scheduler ticks
CACHE_FILE          = "fog_calendar_cache.json"

# ──────────────────────────────────────────────
# XAUUSD-RELEVANT EVENTS (USD only)
# These are the ONLY events that move gold significantly
# ──────────────────────────────────────────────
XAUUSD_HIGH_IMPACT = [
    # FED / MONETARY POLICY
    "federal funds rate", "interest rate decision", "rate decision",
    "fomc statement", "fomc minutes", "fomc meeting minutes",
    "fed chair powell", "powell", "fed speech", "warsh",
    "monetary policy statement", "monetary policy",

    # INFLATION
    "cpi", "consumer price index", "core cpi",
    "ppi", "producer price index", "core pce",
    "pce price index", "personal consumption expenditures",
    "inflation", "trimmed mean pce",

    # EMPLOYMENT
    "nfp", "non-farm payrolls", "nonfarm payrolls",
    "unemployment rate", "initial jobless claims",
    "adp non-farm", "adp nonfarm", "average hourly earnings",
    "labor market", "jolts",

    # GDP / GROWTH
    "gdp", "gross domestic product", "prelim gdp", "final gdp",

    # RETAIL / CONSUMER
    "retail sales", "core retail sales",
    "consumer confidence", "consumer sentiment",
    "michigan sentiment", "ism manufacturing",
    "ism non-manufacturing", "ism services",

    # TRADE / DEBT
    "trade balance", "current account",
    "government shutdown", "debt ceiling",
    "treasury", "bond auction", "10-year",

    # GEOPOLITICAL (gold safe-haven movers)
    "war", "conflict", "sanction", "ceasefire", "peace deal",
    "nuclear", "missile", "airstrike", "invasion",
    "china tariff", "trade war", "tariff",
]

XAUUSD_MEDIUM_IMPACT = [
    "building permits", "housing starts", "existing home sales",
    "new home sales", "durable goods", "factory orders",
    "industrial production", "capacity utilization",
    "philly fed", "empire state", "chicago pmi",
    "flash pmi", "manufacturing pmi", "services pmi",
    "crude oil inventories",   # oil/dollar correlation
    "fed balance sheet",
]

# Currencies that directly affect XAUUSD
XAUUSD_CURRENCIES = ["USD", "XAU"]

# ──────────────────────────────────────────────
# XAUUSD BIAS ENGINE
# Determines gold direction based on event outcome
# ──────────────────────────────────────────────
def get_xauusd_bias(event_name: str, actual, forecast, previous, currency: str) -> dict:
    """
    Returns dict: { direction, emoji, reasoning, strength }
    Logic: Strong USD data → bearish gold. Weak USD data → bullish gold.
    Exception: Geopolitical events → always bullish gold (safe-haven).
    """
    name_lower = event_name.lower()

    # GEOPOLITICAL — always gold positive
    geo_keywords = ["war", "conflict", "sanction", "missile", "nuclear", "airstrike", "invasion", "ceasefire"]
    if any(k in name_lower for k in geo_keywords):
        return {
            "direction": "BULLISH",
            "emoji": "🟢",
            "reasoning": "Safe-haven demand surge expected",
            "strength": "STRONG"
        }

    # If no actual data yet
    if actual is None or actual == 0.0:
        return {
            "direction": "PENDING",
            "emoji": "⏳",
            "reasoning": "Awaiting actual release",
            "strength": "—"
        }

    try:
        actual_f   = float(actual)
        forecast_f = float(forecast) if forecast else None
        previous_f = float(previous) if previous else None
    except (TypeError, ValueError):
        return {"direction": "NEUTRAL", "emoji": "⚪", "reasoning": "Could not parse values", "strength": "WEAK"}

    # INFLATION events (CPI, PPI, PCE) → high = USD strong = gold bearish
    inflation_keywords = ["cpi", "ppi", "pce", "inflation", "price index"]
    if any(k in name_lower for k in inflation_keywords):
        if forecast_f and actual_f > forecast_f:
            return {"direction": "BEARISH", "emoji": "🔴", "reasoning": f"Hotter inflation than expected → USD strength → Gold pressure", "strength": "STRONG"}
        elif forecast_f and actual_f < forecast_f:
            return {"direction": "BULLISH", "emoji": "🟢", "reasoning": f"Cooler inflation than expected → Fed dovish → Gold upside", "strength": "STRONG"}
        else:
            return {"direction": "NEUTRAL", "emoji": "⚪", "reasoning": "Inline with expectations", "strength": "WEAK"}

    # EMPLOYMENT (NFP, Unemployment) → strong jobs = USD up = gold down
    jobs_keywords = ["payroll", "nfp", "employment", "unemployment", "jobless", "adp"]
    if any(k in name_lower for k in jobs_keywords):
        if "unemployment" in name_lower:
            # Lower unemployment = stronger USD = bearish gold
            if forecast_f and actual_f < forecast_f:
                return {"direction": "BEARISH", "emoji": "🔴", "reasoning": "Unemployment fell below forecast → USD strength → Gold bearish", "strength": "STRONG"}
            elif forecast_f and actual_f > forecast_f:
                return {"direction": "BULLISH", "emoji": "🟢", "reasoning": "Unemployment rose above forecast → Risk-off → Gold bullish", "strength": "STRONG"}
        else:
            # Higher payrolls = stronger USD = bearish gold
            if forecast_f and actual_f > forecast_f:
                return {"direction": "BEARISH", "emoji": "🔴", "reasoning": "Jobs beat forecast → USD strength → Gold pressure", "strength": "STRONG"}
            elif forecast_f and actual_f < forecast_f:
                return {"direction": "BULLISH", "emoji": "🟢", "reasoning": "Jobs missed forecast → Weak USD → Gold upside", "strength": "STRONG"}

    # GDP → strong growth = USD up = gold down (typically)
    if "gdp" in name_lower:
        if forecast_f and actual_f > forecast_f:
            return {"direction": "BEARISH", "emoji": "🔴", "reasoning": "GDP beat forecast → USD strengthens → Gold headwinds", "strength": "MODERATE"}
        elif forecast_f and actual_f < forecast_f:
            return {"direction": "BULLISH", "emoji": "🟢", "reasoning": "GDP missed → Economic concern → Gold safe-haven demand", "strength": "MODERATE"}

    # FED RATE DECISION
    rate_keywords = ["rate decision", "federal funds", "fomc"]
    if any(k in name_lower for k in rate_keywords):
        if forecast_f and actual_f > forecast_f:
            return {"direction": "BEARISH", "emoji": "🔴", "reasoning": "Rate hike surprise → USD surge → Gold sell-off risk", "strength": "STRONG"}
        elif forecast_f and actual_f < forecast_f:
            return {"direction": "BULLISH", "emoji": "🟢", "reasoning": "Dovish surprise → Rate cut expectations → Gold rally", "strength": "STRONG"}
        else:
            return {"direction": "NEUTRAL", "emoji": "⚪", "reasoning": "Rate held as expected — watch statement/presser", "strength": "MODERATE"}

    # RETAIL / ISM — general risk sentiment
    if actual_f and forecast_f:
        if actual_f > forecast_f:
            return {"direction": "BEARISH", "emoji": "🔴", "reasoning": "Better-than-expected data → USD strength → Gold mild pressure", "strength": "MODERATE"}
        elif actual_f < forecast_f:
            return {"direction": "BULLISH", "emoji": "🟢", "reasoning": "Weak data → USD softens → Mild gold upside", "strength": "MODERATE"}

    return {"direction": "NEUTRAL", "emoji": "⚪", "reasoning": "No clear directional edge", "strength": "WEAK"}


# ──────────────────────────────────────────────
# TELEGRAM
# ──────────────────────────────────────────────
def send_telegram(text: str, pin: bool = False) -> dict | None:
    if not BOT_TOKEN or not GROUP_ID:
        print("❌ Missing Telegram config (BOT_TOKEN or GROUP_ID)")
        return None

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": GROUP_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }

    try:
        r = requests.post(url, data=payload, timeout=10)
        data = r.json()
        if data.get("ok"):
            msg_id = data["result"]["message_id"]
            print(f"✅ Telegram sent → msg_id={msg_id}")
            return data
        else:
            print(f"⚠️ Telegram error: {data}")
            return data
    except Exception as e:
        print(f"Telegram exception: {e}")
        return None


def delete_telegram(message_id: int):
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/deleteMessage"
        requests.post(url, data={"chat_id": GROUP_ID, "message_id": message_id}, timeout=10)
        print(f"🗑 Deleted message {message_id}")
    except Exception as e:
        print(f"Delete error: {e}")


def send_and_autodelete(text: str, delete_after_seconds: int = 600):
    """Send message, then auto-delete after N seconds."""
    result = send_telegram(text)
    if result and result.get("ok"):
        msg_id = result["result"]["message_id"]
        threading.Timer(delete_after_seconds, delete_telegram, args=[msg_id]).start()


# ──────────────────────────────────────────────
# CALENDAR FETCH + CACHE
# ──────────────────────────────────────────────
def fetch_week_calendar() -> list:
    """
    Fetch this week's USD High + Medium impact events from jblanked.
    Tries Forex Factory first, falls back to MQL5, then FxStreet.
    Returns a unified list of event dicts.
    """
    sources = [
        "https://www.jblanked.com/news/api/forex-factory/calendar/week/",
        "https://www.jblanked.com/news/api/mql5/calendar/week/",
        "https://www.jblanked.com/news/api/fxstreet/calendar/week/",
    ]

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Api-Key {NEWS_API_KEY}"
    }

    all_events = []

    for source_url in sources:
        try:
            # Fetch High impact
            for impact in ["High", "Medium"]:
                params = {"currency": "USD", "impact": impact}
                r = requests.get(source_url, headers=headers, params=params, timeout=15)

                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list):
                        for event in data:
                            event["_source"] = source_url.split("/api/")[1].split("/")[0]
                            event["_impact_level"] = impact
                        all_events.extend(data)
                        print(f"✅ {source_url} [{impact}]: {len(data)} events")
                    time.sleep(1.2)  # respect rate limit
                else:
                    print(f"⚠️ {source_url} returned {r.status_code}")

            break  # success — no need for fallback

        except Exception as e:
            print(f"⚠️ Fetch error for {source_url}: {e}")
            continue

    # Deduplicate by event name + date
    seen = set()
    unique_events = []
    for ev in all_events:
        key = f"{ev.get('Name','')}|{ev.get('Date','')}"
        if key not in seen:
            seen.add(key)
            unique_events.append(ev)

    return unique_events


def save_cache(events: list):
    try:
        cache = {
            "fetched_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "events": events
        }
        with open(CACHE_FILE, "w") as f:
            json.dump(cache, f)
        print(f"💾 Cached {len(events)} events")
    except Exception as e:
        print(f"Cache save error: {e}")


def load_cache() -> list:
    try:
        if not os.path.exists(CACHE_FILE):
            return []
        with open(CACHE_FILE, "r") as f:
            cache = json.load(f)
        # Return only if cached today
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if cache.get("fetched_date") == today:
            print(f"📦 Loaded {len(cache['events'])} events from cache")
            return cache.get("events", [])
        return []
    except Exception as e:
        print(f"Cache load error: {e}")
        return []


def get_calendar() -> list:
    """Get calendar — from cache if available, else fetch fresh."""
    events = load_cache()
    if events:
        return events
    print("🔄 Cache miss — fetching fresh calendar...")
    events = fetch_week_calendar()
    if events:
        save_cache(events)
    return events


def parse_event_time(date_str: str) -> datetime | None:
    """Parse jblanked date format: '2024.02.08 15:30:00' → UTC datetime"""
    for fmt in ["%Y.%m.%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"]:
        try:
            dt = datetime.strptime(date_str, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def is_xauusd_relevant(event: dict) -> bool:
    """Check if this event is relevant to XAUUSD."""
    name = event.get("Name", "").lower()
    currency = event.get("Currency", "").upper()

    if currency not in XAUUSD_CURRENCIES:
        return False

    all_keywords = XAUUSD_HIGH_IMPACT + XAUUSD_MEDIUM_IMPACT
    return any(k.lower() in name for k in all_keywords)


# ──────────────────────────────────────────────
# MESSAGE FORMATTERS
# ──────────────────────────────────────────────
def format_pre_alert(event: dict) -> str:
    name     = event.get("Name", "Unknown Event")
    impact   = event.get("Impact", event.get("_impact_level", "—"))
    forecast = event.get("Forecast", "—")
    previous = event.get("Previous", "—")
    date_str = event.get("Date", "")
    category = event.get("Category", "—")
    source   = event.get("_source", "").upper()

    impact_emoji = "🔴" if str(impact).lower() == "high" else "🟡"

    event_dt = parse_event_time(date_str)
    time_str = event_dt.strftime("%H:%M UTC") if event_dt else date_str

    return (
        f"⚡ <b>UPCOMING EVENT — 30 MIN ALERT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>{name}</b>\n"
        f"{impact_emoji} Impact: <b>{impact}</b>  |  🏷 {category}\n"
        f"🕐 Time: <b>{time_str}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 Forecast:  <b>{forecast}</b>\n"
        f"📉 Previous:  <b>{previous}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ <i>Expect volatility on XAUUSD at release.</i>\n"
        f"🤖 FOG Gold Intel  |  src: {source}"
    )


def format_post_event(event: dict) -> str:
    name     = event.get("Name", "Unknown Event")
    impact   = event.get("Impact", event.get("_impact_level", "—"))
    actual   = event.get("Actual", None)
    forecast = event.get("Forecast", "—")
    previous = event.get("Previous", "—")
    outcome  = event.get("Outcome", "—")
    strength = event.get("Strength", "—")
    quality  = event.get("Quality", "—")
    source   = event.get("_source", "").upper()

    bias = get_xauusd_bias(name, actual, forecast, previous, event.get("Currency", "USD"))

    impact_emoji = "🔴" if str(impact).lower() == "high" else "🟡"

    # Format actual value display
    actual_display = str(actual) if actual not in [None, 0.0, ""] else "Pending..."
    if actual not in [None, 0.0, ""]:
        try:
            f_val = float(forecast) if forecast not in ["—", None, ""] else None
            a_val = float(actual)
            if f_val is not None:
                diff = a_val - f_val
                sign = "+" if diff > 0 else ""
                actual_display = f"{actual} ({sign}{diff:.2f} vs forecast)"
        except Exception:
            pass

    return (
        f"📢 <b>EVENT RELEASED — XAUUSD UPDATE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>{name}</b>\n"
        f"{impact_emoji} Impact: <b>{impact}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Actual:    <b>{actual_display}</b>\n"
        f"📊 Forecast:  <b>{forecast}</b>\n"
        f"📉 Previous:  <b>{previous}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>XAUUSD BIAS:</b>  {bias['emoji']} <b>{bias['direction']}</b> ({bias['strength']})\n"
        f"💬 {bias['reasoning']}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📈 Outcome: {outcome}\n"
        f"💪 Strength: {strength}  |  📋 Quality: {quality}\n"
        f"🤖 FOG Gold Intel  |  src: {source}"
    )


def format_daily_briefing(events: list) -> str:
    today = datetime.now(timezone.utc).strftime("%A, %d %b %Y")

    relevant = []
    for ev in events:
        ev_dt = parse_event_time(ev.get("Date", ""))
        if not ev_dt:
            continue
        if ev_dt.date() == datetime.now(timezone.utc).date():
            if is_xauusd_relevant(ev):
                relevant.append(ev)

    if not relevant:
        return (
            f"☀️ <b>DAILY BRIEFING — {today}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ No high/medium impact USD events today.\n"
            f"📌 Low volatility session expected for XAUUSD.\n"
            f"🤖 FOG Gold Intel"
        )

    lines = [f"☀️ <b>DAILY BRIEFING — {today}</b>",
             f"━━━━━━━━━━━━━━━━━━━━",
             f"📋 <b>{len(relevant)} XAUUSD-relevant events today:</b>\n"]

    for ev in relevant:
        ev_dt = parse_event_time(ev.get("Date", ""))
        time_str = ev_dt.strftime("%H:%M UTC") if ev_dt else "??"
        impact = ev.get("Impact", ev.get("_impact_level", ""))
        emoji = "🔴" if str(impact).lower() == "high" else "🟡"
        name = ev.get("Name", "")
        forecast = ev.get("Forecast", "—")
        lines.append(f"{emoji} <b>{time_str}</b>  {name}  (Fcst: {forecast})")

    lines.append(f"\n⚠️ <i>Stay alert. Volatility windows will be flagged 30 mins early.</i>")
    lines.append(f"🤖 FOG Gold Intel")
    return "\n".join(lines)


def format_weekly_preview(events: list) -> str:
    week_start = datetime.now(timezone.utc)
    week_end   = week_start + timedelta(days=7)

    relevant = []
    for ev in events:
        ev_dt = parse_event_time(ev.get("Date", ""))
        if not ev_dt:
            continue
        if week_start <= ev_dt <= week_end and is_xauusd_relevant(ev):
            relevant.append((ev_dt, ev))

    relevant.sort(key=lambda x: x[0])

    header = (
        f"📅 <b>WEEKLY XAUUSD EVENT PREVIEW</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Week of {week_start.strftime('%d %b')} – {week_end.strftime('%d %b %Y')}\n\n"
    )

    if not relevant:
        return header + "✅ No major events this week. Expect range-bound XAUUSD.\n🤖 FOG Gold Intel"

    # Group by day
    by_day = {}
    for ev_dt, ev in relevant:
        day_key = ev_dt.strftime("%A %d %b")
        by_day.setdefault(day_key, []).append((ev_dt, ev))

    lines = [header]
    for day, day_events in by_day.items():
        lines.append(f"📆 <b>{day}</b>")
        for ev_dt, ev in day_events:
            impact = ev.get("Impact", ev.get("_impact_level", ""))
            emoji = "🔴" if str(impact).lower() == "high" else "🟡"
            name = ev.get("Name", "")
            time_str = ev_dt.strftime("%H:%M UTC")
            forecast = ev.get("Forecast", "—")
            lines.append(f"  {emoji} {time_str}  {name}  (Fcst: {forecast})")
        lines.append("")

    lines.append("🤖 FOG Gold Intel  |  Trade safe. Manage your risk.")
    return "\n".join(lines)


# ──────────────────────────────────────────────
# SCHEDULER STATE
# ──────────────────────────────────────────────
state = {
    "pre_alert_sent":   set(),   # event keys already pre-alerted
    "post_alert_sent":  set(),   # event keys already post-alerted
    "daily_briefing_sent": None, # date string of last briefing
    "weekly_preview_sent": None, # week string of last preview
    "last_cache_refresh": None,  # date string of last cache refresh
}


# ──────────────────────────────────────────────
# MAIN BOT LOOP
# ──────────────────────────────────────────────
def bot_loop():
    time.sleep(5)

    # Startup message
    send_telegram(
        "🤖 <b>FOG GOLD INTELLIGENCE — ONLINE</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "✅ XAUUSD Macro Event Engine active\n"
        "📡 Sources: Forex Factory / MQL5 / FxStreet\n"
        "🔴 High impact + 🟡 Medium impact USD events\n"
        "⚡ 30-min pre-alerts  |  📢 Post-release bias\n"
        "☀️ Daily briefings  |  📅 Weekly previews\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Monitoring XAUUSD for you 24/5. 🧠 FOG Trading"
    )

    print("🚀 FOG Bot started")

    # Initial calendar load
    events = get_calendar()
    print(f"📦 Loaded {len(events)} events on startup")

    while True:
        try:
            now_utc = datetime.now(timezone.utc)
            today_str = now_utc.strftime("%Y-%m-%d")
            week_str  = now_utc.strftime("%Y-W%W")

            # ── REFRESH CACHE ONCE PER DAY (at 04:00 UTC) ──
            if (now_utc.hour == 4 and now_utc.minute < 1 and
                    state["last_cache_refresh"] != today_str):
                print("🔄 Daily cache refresh...")
                fresh = fetch_week_calendar()
                if fresh:
                    save_cache(fresh)
                    events = fresh
                state["last_cache_refresh"] = today_str

            # ── WEEKLY PREVIEW (Sunday 18:00 UTC) ──
            if (now_utc.weekday() == 6 and now_utc.hour == 18 and
                    now_utc.minute < 1 and state["weekly_preview_sent"] != week_str):
                # Fetch next week's events fresh
                next_events = fetch_week_calendar()
                if next_events:
                    save_cache(next_events)
                    events = next_events
                msg = format_weekly_preview(events)
                send_telegram(msg)
                state["weekly_preview_sent"] = week_str
                print("📅 Weekly preview sent")

            # ── DAILY BRIEFING (05:00 UTC) ──
            if (now_utc.hour == 5 and now_utc.minute < 1 and
                    state["daily_briefing_sent"] != today_str):
                msg = format_daily_briefing(events)
                send_telegram(msg)
                state["daily_briefing_sent"] = today_str
                print("☀️ Daily briefing sent")

            # ── EVENT ALERTS ──
            for ev in events:
                if not is_xauusd_relevant(ev):
                    continue

                ev_dt = parse_event_time(ev.get("Date", ""))
                if not ev_dt:
                    continue

                # Unique key for this event
                ev_key = f"{ev.get('Name','')}|{ev.get('Date','')}"

                minutes_to_event = (ev_dt - now_utc).total_seconds() / 60

                # ── PRE-ALERT: 30 mins before ──
                if (25 <= minutes_to_event <= 31 and
                        ev_key not in state["pre_alert_sent"]):
                    msg = format_pre_alert(ev)
                    send_telegram(msg)
                    state["pre_alert_sent"].add(ev_key)
                    print(f"⚡ Pre-alert sent: {ev.get('Name')}")

                # ── POST-EVENT: check up to 15 mins after release ──
                mins_after_event = -minutes_to_event
                if (0 <= mins_after_event <= 15 and
                        ev_key not in state["post_alert_sent"]):
                    # Check if actual data has arrived
                    actual = ev.get("Actual", None)
                    if actual not in [None, 0.0, ""]:
                        msg = format_post_event(ev)
                        send_and_autodelete(msg, delete_after_seconds=600)
                        state["post_alert_sent"].add(ev_key)
                        print(f"📢 Post-event alert sent: {ev.get('Name')}")
                    else:
                        # Actual not published yet — poll fresh data to catch it
                        if mins_after_event > 2:
                            print(f"🔄 Polling for actual data: {ev.get('Name')}")
                            fresh_events = fetch_week_calendar()
                            if fresh_events:
                                save_cache(fresh_events)
                                events = fresh_events
                            time.sleep(2)

        except Exception as e:
            print(f"❌ Bot loop error: {e}")

        time.sleep(MAIN_LOOP_INTERVAL)


# ──────────────────────────────────────────────
# FLASK ROUTES (Render / Railway keep-alive)
# ──────────────────────────────────────────────
@app.route("/", methods=["GET"])
def home():
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return jsonify({
        "bot":    "FOG GOLD INTELLIGENCE v4.0",
        "status": "running",
        "mode":   "XAUUSD HIGH + MEDIUM IMPACT",
        "pre_alerts_sent":  len(state["pre_alert_sent"]),
        "post_alerts_sent": len(state["post_alert_sent"]),
        "time_utc": now_str
    })

@app.route("/ping")
def ping():
    return "pong"

@app.route("/status")
def status():
    events = load_cache()
    today  = datetime.now(timezone.utc).date()
    today_events = []
    for ev in events:
        ev_dt = parse_event_time(ev.get("Date", ""))
        if ev_dt and ev_dt.date() == today and is_xauusd_relevant(ev):
            today_events.append({
                "name":     ev.get("Name"),
                "time":     ev_dt.strftime("%H:%M UTC"),
                "impact":   ev.get("Impact", ev.get("_impact_level")),
                "forecast": ev.get("Forecast"),
                "actual":   ev.get("Actual"),
            })
    return jsonify({
        "today_events": today_events,
        "total_cached": len(events),
        "pre_alerts_sent":  list(state["pre_alert_sent"]),
        "post_alerts_sent": list(state["post_alert_sent"]),
    })

@app.route("/test-alert")
def test_alert():
    """Test endpoint — sends a mock alert to your Telegram."""
    mock_event = {
        "Name": "TEST: Non-Farm Payrolls",
        "Impact": "High",
        "Category": "Employment",
        "Date": datetime.now(timezone.utc).strftime("%Y.%m.%d %H:%M:%S"),
        "Forecast": "180K",
        "Previous": "175K",
        "Actual": "210K",
        "Outcome": "Actual > Forecast > Previous",
        "Strength": "Strong Data",
        "Quality": "Good Data",
        "_source": "TEST",
        "_impact_level": "High",
        "Currency": "USD",
    }
    msg = format_post_event(mock_event)
    send_telegram(msg)
    return jsonify({"status": "test alert sent"})


# ──────────────────────────────────────────────
# ENTRY POINT
# ──────────────────────────────────────────────
def start():
    t = threading.Thread(target=bot_loop, daemon=True)
    t.start()
    print("🚀 FOG Gold Intelligence Bot — background thread started")

start()
