"""Vietnam gold buy-signal watcher.

Fetches domestic gold prices (SJC bars + 9999 rings from major brands), the
world spot price and the USD/VND rate, scores how attractive buying is right
now, and sends a Telegram alert when the signal level changes (plus a weekly
digest). Standard library only so it runs on a bare GitHub Actions runner.

Usage:
    python gold_watch.py            # normal run: alert only on change / weekly digest
    python gold_watch.py --force    # always send the report
    python gold_watch.py --dry-run  # print the report, never send, never save state
"""

import datetime as dt
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
HISTORY_FILE = HERE / "history.csv"

UA = {"User-Agent": "Mozilla/5.0 (gold-watch)"}
OZ_PER_LUONG = 37.5 / 31.1034768  # 1 luong = 37.5 g, 1 troy oz = 31.1035 g
WORLD_ATH_USD = 5594.82  # all-time high, Jan 2026
VN_TZ = dt.timezone(dt.timedelta(hours=7))

# vang.today product codes -> (brand, product kind)
VANGTODAY_PRODUCTS = {
    "SJL1L10": ("SJC", "bar"),
    "SJ9999": ("SJC", "ring"),
    "DOHNL": ("DOJI Hà Nội", "bar"),
    "DOHCML": ("DOJI HCM", "bar"),
    "BTSJC": ("Bảo Tín Minh Châu", "bar"),
    "BT9999NTT": ("Bảo Tín Minh Châu", "ring"),
    "PQHNVM": ("Phú Quý", "bar"),
    "PQHN24NTT": ("Phú Quý", "ring"),
    "VIETTINMSJC": ("Viettin", "bar"),
}

# Scoring thresholds (see README for the rationale)
LEVELS = [
    (70, "BUY", "🟢 MUA", "Điều kiện tốt: có thể giải ngân phần lớn kế hoạch (vẫn nên chia 2-3 lần)."),
    (50, "ACCUMULATE", "🟡 MUA DẦN", "Chấp nhận được: mua dần từng phần nhỏ, không dồn tiền."),
    (0, "WAIT", "🔴 CHỜ", "Chưa nên mua: giá trong nước còn đắt so với thế giới hoặc xu hướng còn giảm."),
]


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


# ---------------------------------------------------------------- data fetch

def fetch_vangtoday():
    data = json.loads(http_get("https://www.vang.today/api/prices"))
    if not data.get("success"):
        raise RuntimeError("vang.today returned success=false")
    prices = data["prices"]
    products = []
    for code, (brand, kind) in VANGTODAY_PRODUCTS.items():
        p = prices.get(code)
        if p and p.get("buy") and p.get("sell"):
            products.append({"brand": brand, "kind": kind, "buy": float(p["buy"]),
                             "sell": float(p["sell"]), "source": "vang.today"})
    xau = prices.get("XAUUSD", {}).get("sell")
    return products, float(xau) if xau else None


def fetch_pnj():
    data = json.loads(http_get("https://edge-api.pnj.io/ecom-frontend/v1/get-gold-price?zone=00"))
    products = []
    for item in data.get("data", []):
        # PNJ quotes in thousand VND per chi; x10 chi per luong -> x10,000
        kind = {"SJC": "bar", "N24K": "ring"}.get(item.get("masp"))
        if kind:
            products.append({"brand": "PNJ", "kind": kind, "buy": item["giamua"] * 10_000,
                             "sell": item["giaban"] * 10_000, "source": "pnj.io"})
    return products


def fetch_world_xau():
    data = json.loads(http_get("https://api.gold-api.com/price/XAU"))
    return float(data["price"])


def fetch_usdvnd():
    """Vietcombank USD selling rate (what a VN buyer effectively pays)."""
    try:
        xml = http_get("https://portal.vietcombank.com.vn/Usercontrols/TVPortal.TyGia/pXML.aspx")
        m = re.search(r'CurrencyCode="USD"[^>]*Sell="([\d,\.]+)"', xml)
        if m:
            return float(m.group(1).replace(",", "")), "Vietcombank"
    except Exception as e:  # noqa: BLE001 - fall back to a market rate
        print(f"WARN Vietcombank FX failed: {e}")
    data = json.loads(http_get("https://open.er-api.com/v6/latest/USD"))
    return float(data["rates"]["VND"]), "open.er-api"


def fetch_xau_history(days=90):
    """Daily world close history from vang.today, oldest first."""
    data = json.loads(http_get(f"https://www.vang.today/api/prices?type=XAUUSD&days={days}"))
    rows = []
    for h in data.get("history", []):
        p = h.get("prices", {}).get("XAUUSD", {})
        px = p.get("buy") or p.get("sell")  # vang.today keeps only "buy" for past days
        if px:
            rows.append((h["date"], float(px)))
    rows.sort()
    return rows


# ---------------------------------------------------------------- analysis

def moving_average(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def score(snapshot):
    """Return (total, breakdown list of (label, points, max, detail))."""
    parts = []

    prem = snapshot["ring_premium"]
    pts = 40 if prem <= 5 else 30 if prem <= 8 else 15 if prem <= 12 else 0
    parts.append(("Chênh nhẫn 9999 vs thế giới", pts, 40, f"{prem:.1f}%"))

    spread = snapshot["ring_spread"]
    pts = 20 if spread <= 2 else 12 if spread <= 3 else 5 if spread <= 4 else 0
    parts.append(("Chênh mua-bán (nhẫn rẻ nhất)", pts, 20, f"{spread:.1f}%"))

    dd = snapshot["drawdown"]
    pts = 20 if dd >= 30 else 12 if dd >= 20 else 6 if dd >= 10 else 0
    parts.append(("Giảm từ đỉnh thế giới", pts, 20, f"-{dd:.1f}%"))

    ma20, ma20_prev, xau = snapshot["ma20"], snapshot["ma20_prev"], snapshot["xau"]
    if ma20 is None:
        pts, detail = 10, "chưa đủ dữ liệu"
    elif xau > ma20 and ma20_prev is not None and ma20 >= ma20_prev:
        pts, detail = 20, f"trên MA20 ({ma20:,.0f}) và MA20 đi lên: đà giảm đã dừng"
    elif xau > ma20:
        pts, detail = 10, f"trên MA20 ({ma20:,.0f}) nhưng MA20 còn đi xuống"
    else:
        pts, detail = 0, f"dưới MA20 ({ma20:,.0f}): vẫn đang giảm"
    parts.append(("Xu hướng thế giới", pts, 20, detail))

    return sum(p[1] for p in parts), parts


def level_for(total):
    for threshold, code, label, advice in LEVELS:
        if total >= threshold:
            return code, label, advice
    raise AssertionError


def build_snapshot():
    products, xau = [], None
    errors = []
    try:
        vt_products, xau = fetch_vangtoday()
        products += vt_products
    except Exception as e:  # noqa: BLE001
        errors.append(f"vang.today: {e}")
    try:
        products += fetch_pnj()
    except Exception as e:  # noqa: BLE001
        errors.append(f"PNJ: {e}")
    if xau is None:
        xau = fetch_world_xau()
    if not products:
        raise RuntimeError("no domestic price source available: " + "; ".join(errors))

    usdvnd, fx_src = fetch_usdvnd()
    world_vnd = xau * OZ_PER_LUONG * usdvnd

    for p in products:
        p["spread"] = (p["sell"] - p["buy"]) / p["sell"] * 100
        p["premium"] = (p["sell"] / world_vnd - 1) * 100

    rings = sorted((p for p in products if p["kind"] == "ring"), key=lambda p: p["sell"])
    bars = sorted((p for p in products if p["kind"] == "bar"), key=lambda p: p["sell"])
    best_ring = rings[0] if rings else bars[0]

    try:
        hist = fetch_xau_history()
        closes = [c for _, c in hist]
    except Exception as e:  # noqa: BLE001
        errors.append(f"history: {e}")
        closes = []
    if not closes or abs(closes[-1] - xau) / xau > 0.002:
        closes.append(xau)  # today's live price

    return {
        "time": dt.datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M"),
        "xau": xau,
        "usdvnd": usdvnd,
        "fx_source": fx_src,
        "world_vnd": world_vnd,
        "drawdown": (1 - xau / WORLD_ATH_USD) * 100,
        "ma20": moving_average(closes, 20),
        "ma20_prev": moving_average(closes[:-5], 20) if len(closes) >= 25 else None,
        "rings": rings,
        "bars": bars,
        "best_ring": best_ring,
        "ring_premium": best_ring["premium"],
        "ring_spread": best_ring["spread"],
        "bar_premium": bars[0]["premium"] if bars else None,
        "errors": errors,
    }


# ---------------------------------------------------------------- report

def m(v):
    """VND -> 'xxx.x tr' (million)."""
    return f"{v / 1e6:,.1f}tr"


def render(snap, total, parts, level, prev_level):
    code, label, advice = level
    lines = [f"🪙 Gold Watch VN: {snap['time']}", ""]
    if prev_level and prev_level != code:
        lines += [f"⚡ TÍN HIỆU ĐỔI: {prev_level} → {code}", ""]
    lines += [f"{label}  (điểm {total}/100)", advice, ""]

    lines.append("📊 Chấm điểm:")
    for name, pts, mx, detail in parts:
        lines.append(f"  • {name}: {detail} → {pts}/{mx}")
    lines.append("")

    lines.append(f"🌍 Thế giới: ${snap['xau']:,.0f}/oz × {snap['usdvnd']:,.0f} ({snap['fx_source']})"
                 f" ≈ {m(snap['world_vnd'])}/lượng")
    lines.append("")

    if code != "WAIT":
        lines.append("🛒 MUA Ở ĐÂU (rẻ nhất trước):")
    else:
        lines.append("🛒 Nếu vẫn muốn mua (rẻ nhất trước):")
    for p in snap["rings"][:4]:
        lines.append(f"  • Nhẫn 9999 {p['brand']}: {m(p['buy'])} / {m(p['sell'])}"
                     f" (chênh MB {p['spread']:.1f}%, +{p['premium']:.1f}% vs TG)")
    for p in snap["bars"][:2]:
        lines.append(f"  • Miếng SJC @ {p['brand']}: {m(p['buy'])} / {m(p['sell'])}"
                     f" (chênh MB {p['spread']:.1f}%, +{p['premium']:.1f}% vs TG)")
    lines += ["",
              "💡 Tích lũy nhỏ → nhẫn 9999 hãng rẻ nhất ở trên, bán lại đúng hãng đó.",
              "   Số lượng lớn / cần dễ bán → vàng miếng SJC.",
              "   Giá mua vào / bán ra, đơn vị triệu đồng/lượng."]
    if snap["errors"]:
        lines += ["", "⚠️ Nguồn lỗi: " + "; ".join(snap["errors"])]
    lines += ["", "Không phải tư vấn tài chính. Quy tắc chấm điểm: gold-watch/README.md"]
    return "\n".join(lines)


def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("WARN TELEGRAM_TOKEN/TELEGRAM_CHAT_ID not set; skip sending")
        return
    for i in range(0, len(text), 4000):
        body = json.dumps({"chat_id": chat, "text": text[i:i + 4000],
                           "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as r:
            print("telegram ok=", json.loads(r.read()).get("ok"))


def append_history(snap, total, code):
    new = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", encoding="utf-8") as f:
        if new:
            f.write("time,xau_usd,usdvnd,world_vnd,best_ring_brand,best_ring_buy,best_ring_sell,"
                    "ring_premium_pct,ring_spread_pct,bar_premium_pct,score,level\n")
        r = snap["best_ring"]
        bp = f"{snap['bar_premium']:.2f}" if snap["bar_premium"] is not None else ""
        f.write(f"{snap['time']},{snap['xau']:.2f},{snap['usdvnd']:.0f},{snap['world_vnd']:.0f},"
                f"{r['brand']},{r['buy']:.0f},{r['sell']:.0f},{snap['ring_premium']:.2f},"
                f"{snap['ring_spread']:.2f},{bp},{total},{code}\n")


def main():
    force = "--force" in sys.argv
    dry = "--dry-run" in sys.argv

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    snap = build_snapshot()
    total, parts = score(snap)
    level = level_for(total)
    prev = state.get("level")

    text = render(snap, total, parts, level, prev)
    print(text)
    if dry:
        return

    now = dt.datetime.now(VN_TZ)
    week = now.strftime("%G-W%V")
    weekly_due = now.weekday() == 0 and state.get("last_digest_week") != week
    changed = prev is not None and prev != level[0]
    first_run = prev is None

    if force or changed or weekly_due or first_run:
        send_telegram(text)
        if weekly_due or force or first_run:
            state["last_digest_week"] = week

    state.update({"level": level[0], "score": total, "updated": snap["time"]})
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")
    append_history(snap, total, level[0])


if __name__ == "__main__":
    main()
