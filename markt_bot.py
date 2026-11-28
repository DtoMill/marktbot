"""
Markt-Bot: prueft Kurse + News und schickt NUR bei wichtigen Bewegungen
eine Push-Nachricht ueber ntfy (https://ntfy.sh) aufs Handy.

Aufruf:
    python markt_bot.py            -> normaler Lauf (sendet Push, falls wichtig)
    python markt_bot.py --test     -> zeigt nur an, was gesendet wuerde
    python markt_bot.py --ping     -> schickt eine Test-Push, um ntfy zu pruefen

Nur Python-Standardbibliothek, keine Installation noetig.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "config.json")
STATE_FILE = os.path.join(HERE, "state.json")
LOG_FILE = os.path.join(HERE, "markt_bot.log")

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


# ---------------------------------------------------------------- Hilfen
def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def http_get(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fmt_pct(p):
    s = f"{p:+.1f}".replace(".", ",")
    return f"{s} %"


# ---------------------------------------------------------------- Kurse
def get_quote(symbol):
    """Aktueller Kurs + Veraenderung zum Vortagesschluss (Yahoo Finance)."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?range=5d&interval=1d")
    data = json.loads(http_get(url))
    meta = data["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    # Bei range=5d ist chartPreviousClose der Schluss vor 5 Tagen -> echten
    # Vortagesschluss aus den Tagesdaten holen.
    closes = data["chart"]["result"][0].get("indicators", {}).get("quote", [{}])[0].get("close") or []
    closes = [c for c in closes if c is not None]
    if len(closes) >= 2:
        prev = closes[-2]
    if price is None or not prev:
        return None
    return {
        "price": price,
        "prev": prev,
        "pct": (price - prev) / prev * 100.0,
        "time": meta.get("regularMarketTime", 0),
        "currency": meta.get("currency", ""),
    }


# ---------------------------------------------------------------- News
def get_headlines(query, max_items=2, max_age_h=18):
    """Aktuelle deutsche Schlagzeilen ueber Google News RSS."""
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(query)
           + "+when:1d&hl=de&gl=DE&ceid=DE:de")
    try:
        root = ET.fromstring(http_get(url))
    except Exception as e:  # noqa: BLE001
        log(f"News-Fehler fuer {query}: {e}")
        return []
    now = datetime.now(timezone.utc)
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        pub = item.findtext("pubDate")
        try:
            age_h = (now - parsedate_to_datetime(pub)).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            age_h = 0
        if not title or age_h > max_age_h:
            continue
        # " - Quelle" am Ende entfernen
        if " - " in title:
            title = title.rsplit(" - ", 1)[0]
        if title not in out:
            out.append(title)
        if len(out) >= max_items:
            break
    return out


# ---------------------------------------------------------------- Push
def send_push(cfg, title, message, priority=4, tags=None):
    payload = {
        # In der Cloud kommt das Thema geheim aus der Umgebungsvariable NTFY_TOPIC.
        "topic": os.environ.get("NTFY_TOPIC") or cfg["ntfy_topic"],
        "title": title,
        "message": message,
        "priority": priority,
        "tags": tags or [],
    }
    req = urllib.request.Request(
        cfg.get("ntfy_server", "https://ntfy.sh").rstrip("/") + "/",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status


# ---------------------------------------------------------------- Logik
def main():
    test_mode = "--test" in sys.argv
    cfg = load_json(CONFIG_FILE, None)
    if not cfg:
        log("config.json fehlt oder ist ungueltig.")
        return 1

    if "--ping" in sys.argv:
        source = "GitHub" if os.environ.get("GITHUB_ACTIONS") else "PC"
        send_push(cfg, f"Markt-Bot verbunden ({source})",
                  "Test: Push-Benachrichtigungen funktionieren.", 3, ["white_check_mark"])
        log("Test-Push gesendet.")
        return 0

    state = load_json(STATE_FILE, {})
    today = datetime.now().strftime("%Y-%m-%d")
    if state.get("_day") != today:
        state = {"_day": today}

    now_ts = time.time()
    max_stale = cfg.get("max_data_age_minutes", 30) * 60
    alerts = []

    for group in cfg["watchlist"]:
        threshold = group["threshold_pct"]
        for asset in group["assets"]:
            sym, name = asset["symbol"], asset["name"]
            try:
                q = get_quote(sym)
            except Exception as e:  # noqa: BLE001
                log(f"Kursfehler {sym}: {e}")
                continue
            if not q:
                continue

            fresh = (now_ts - q["time"]) <= max_stale
            level = int(abs(q["pct"]) // threshold)  # 0 = unwichtig
            last_level = state.get(sym, 0)

            if test_mode:
                log(f"{name:<22} {fmt_pct(q['pct']):>9}  Schwelle {threshold} %  "
                    f"{'frisch' if fresh else 'Markt zu'}")

            # Nur melden, wenn: Schwelle ueberschritten, Markt aktiv, und die
            # Bewegung seit der letzten Meldung um eine weitere Stufe gewachsen ist.
            if level >= 1 and fresh and level > last_level:
                alerts.append((name, sym, q, asset.get("news_query", name), level))
                state[sym] = level

    if not alerts:
        log("Nichts Wichtiges - keine Push.")
        if not test_mode:
            save_json(STATE_FILE, state)
        return 0

    for name, sym, q, news_query, level in alerts:
        up = q["pct"] > 0
        arrow = "▲" if up else "▼"
        word = "steigt" if up else "fällt"
        heads = get_headlines(news_query)
        price_de = f"{q['price']:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        lines = [f"{name} {word} um {fmt_pct(abs(q['pct']))[1:]} (Kurs {price_de} {q['currency']})"]
        if heads:
            lines += [f"• {h}" for h in heads]
        else:
            lines.append("• Keine eindeutige Schlagzeile gefunden.")
        title = f"{arrow} {name}: {fmt_pct(q['pct'])}"
        msg = "\n".join(lines)
        prio = 5 if level >= 2 else 4
        tags = ["chart_with_upwards_trend" if up else "chart_with_downwards_trend"]

        if test_mode:
            log(f"[TEST] würde senden:\n  {title}\n  " + msg.replace("\n", "\n  "))
        else:
            try:
                send_push(cfg, title, msg, prio, tags)
                log(f"Push gesendet: {title}")
            except Exception as e:  # noqa: BLE001
                log(f"Push-Fehler: {e}")
                state[sym] = level - 1  # beim naechsten Lauf erneut versuchen

    if not test_mode:
        save_json(STATE_FILE, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
