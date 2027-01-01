#!/usr/bin/env python3
"""
Zelta tirgus uzraudzības bots (XAUUSD / GC=F).

Ko dara:
  - lejupielādē zelta 15m un 1h sveces no Yahoo Finance (GC=F);
  - aprēķina likviditātes līmeņus: vakardienas un pagājušās nedēļas augstāko/zemāko,
    sesiju (Āzija/Londona/Ņujorka) augstākos/zemākos, 1h svingus, apaļos līmeņus;
  - meklē absorbeju: svece pieskaras līmenim ar lielu apjomu, bet neiziet tam cauri;
  - meklē likviditātes grābšanu (sweep): cena izsit līmeni ar ēnu un atgriežas atpakaļ;
  - aprēķina "Zelta režīma kompasu" (H1): vai tirgus ir tendencē vai diapazonā,
    un vai ir PIRKT/PĀRDOT signāls ar vismaz 4 no 5 punktiem;
  - piesaista USD augsta riska ekonomiskos notikumus (Forex Factory kalendārs);
  - sūta paziņojumu uz Telegram (ja iestatīts TELEGRAM_BOT_TOKEN un TELEGRAM_CHAT_ID)
    un vienmēr raksta alerts.log failā;
  - pēc izvēles zīmē charta attēlu ar līmeņiem (ja ir matplotlib).

Lietošana:
  python3 gold_bot.py --once            # viena pārbaude (piemērota cron)
  python3 gold_bot.py --once --force    # viena pārbaude, vienmēr sūta apskatu
  python3 gold_bot.py --loop 15         # pārbaude ik pēc 15 minūtēm
  python3 gold_bot.py --test            # nosūta testa ziņu uz Telegram
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "state.json")
LOG_FILE = os.path.join(BASE_DIR, "alerts.log")
CHART_DIR = os.path.join(BASE_DIR, "charts")

SYMBOL = "GC=F"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval={interval}&range={range}"
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; GoldWatchBot/1.0)"}

# Sesiju robežas UTC stundās: [sākums, beigas)
SESSIONS = [
    ("Āzijas", 0, 7),
    ("Londonas", 7, 12),
    ("Ņujorkas", 12, 21),
]


# ---------------------------------------------------------------- .env / iestatījumi

def load_env() -> None:
    path = os.path.join(BASE_DIR, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass


# ---------------------------------------------------------------- dati

def http_get_json(url: str, timeout: int = 25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_yahoo(interval: str, rng: str) -> list[dict]:
    """Atgriež sveces: [{t, o, h, l, c, v}] ar UTC timestamp sekundēs."""
    data = http_get_json(YAHOO_URL.format(symbol=urllib.parse.quote(SYMBOL), interval=interval, range=rng))
    res = data["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    bars = []
    for i, t in enumerate(ts):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        v = q["volume"][i] or 0
        bars.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v)})
    return bars


# ---------------------------------------------------------------- indikatori

def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    g = sum(gains[-period:]) / period
    l_ = sum(losses[-period:]) / period
    if l_ == 0:
        return 100.0 if g > 0 else 50.0
    rs = g / l_
    return 100.0 - 100.0 / (1.0 + rs)


def atr(bars: list[dict], period: int = 14) -> float:
    if len(bars) < 2:
        return 0.0
    trs = []
    prev_close = bars[0]["c"]
    for b in bars[1:]:
        trs.append(max(b["h"] - b["l"], abs(b["h"] - prev_close), abs(b["l"] - prev_close)))
        prev_close = b["c"]
    if not trs:
        return 0.0
    n = min(period, len(trs))
    return sum(trs[-n:]) / n


# ---------------------------------------------------------------- likviditātes līmeņi

def day_of(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_hour(ts: int) -> int:
    return datetime.fromtimestamp(ts, tz=timezone.utc).hour


def build_levels(bars15: list[dict], bars1h: list[dict], price: float, atr15: float, atr1h: float) -> list[dict]:
    """Atgriež likviditātes līmeņus: [{price, name, kind}] kur kind = 'support' vai 'resistance'."""
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    raw: list[tuple[float, str]] = []  # (cena, nosaukums)

    closed1h = bars1h[:-1] if len(bars1h) > 2 else bars1h
    # --- vakardiena un pagājušā nedēļa
    by_day: dict[str, list[dict]] = {}
    for b in closed1h:
        by_day.setdefault(day_of(b["t"]), []).append(b)
    past_days = sorted(d for d in by_day if d < today)
    if past_days:
        pd = by_day[past_days[-1]]
        raw.append((max(b["h"] for b in pd), "Vakardienas augstākais"))
        raw.append((min(b["l"] for b in pd), "Vakardienas zemākais"))
    today_bars = by_day.get(today, [])
    if len(today_bars) >= 4:
        raw.append((max(b["h"] for b in today_bars), "Šodienas augstākais"))
        raw.append((min(b["l"] for b in today_bars), "Šodienas zemākais"))

    def iso_week(d: str) -> str:
        dt = datetime.strptime(d, "%Y-%m-%d").date()
        y, w, _ = dt.isocalendar()
        return f"{y}-{w:02d}"

    this_week = iso_week(today)
    prev_week_bars = [b for b in closed1h if iso_week(day_of(b["t"])) < this_week]
    if prev_week_bars:
        last_week = max(iso_week(day_of(b["t"])) for b in prev_week_bars)
        pw = [b for b in prev_week_bars if iso_week(day_of(b["t"])) == last_week]
        if pw:
            raw.append((max(b["h"] for b in pw), "Pagājušās nedēļas augstākais"))
            raw.append((min(b["l"] for b in pw), "Pagājušās nedēļas zemākais"))

    # --- sesiju augstākais / zemākais (tikai pabeigtās sesijas šodien)
    for name, start_h, end_h in SESSIONS:
        sess_bars = [b for b in bars15[:-1] if day_of(b["t"]) == today and start_h <= utc_hour(b["t"]) < end_h]
        if len(sess_bars) >= 4 and now.hour >= end_h:
            raw.append((max(b["h"] for b in sess_bars), f"{name} sesijas augstākais"))
            raw.append((min(b["l"] for b in sess_bars), f"{name} sesijas zemākais"))
        elif len(sess_bars) >= 8 and now.hour < end_h:
            raw.append((max(b["h"] for b in sess_bars), f"{name} sesijas augstākais (veidojas)"))
            raw.append((min(b["l"] for b in sess_bars), f"{name} sesijas zemākais (veidojas)"))

    # --- apaļie līmeņi (ik 50 $ un 100 $)
    step = 50.0
    below = math.floor(price / step) * step
    if below >= price - 0.01:
        below -= step
    raw.append((below, "Apaļais 50 $ līmenis"))
    raw.append((below - step, "Apaļais 50 $ līmenis"))
    above = math.ceil(price / step) * step
    if above <= price + 0.01:
        above += step
    raw.append((above, "Apaļais 50 $ līmenis"))
    raw.append((above + step, "Apaļais 50 $ līmenis"))
    round100 = round(price / 100.0) * 100.0
    if abs(round100 - price) > 1.0:
        raw.append((round100, "Apaļais 100 $ līmenis"))

    # --- 1h svingi (fractal, logs 2) — tikai neskarti
    w = 2
    tol = max(1.0, 0.5 * atr1h)
    swing_hi, swing_lo = [], []
    for i in range(w, len(closed1h) - w):
        seg = closed1h[i - w:i + w + 1]
        b = closed1h[i]
        if b["h"] >= max(x["h"] for x in seg) and sum(1 for x in seg if x["h"] == b["h"]) == 1:
            after = closed1h[i + 1:]
            if after and max(x["h"] for x in after) < b["h"] + tol:
                swing_hi.append(b["h"])
        if b["l"] <= min(x["l"] for x in seg) and sum(1 for x in seg if x["l"] == b["l"]) == 1:
            after = closed1h[i + 1:]
            if after and min(x["l"] for x in after) > b["l"] - tol:
                swing_lo.append(b["l"])
    swing_hi = sorted([x for x in swing_hi if x > price + tol], key=lambda x: x - price)[:3]
    swing_lo = sorted([x for x in swing_lo if x < price - tol], key=lambda x: price - x)[:3]
    for x in swing_hi:
        raw.append((x, "1h svinga augstums"))
    for x in swing_lo:
        raw.append((x, "1h svinga zemums"))

    # --- dedupe pēc tuvuma un sagatavo rezultātu
    levels: list[dict] = []
    for p, name in raw:
        if any(abs(p - lv["price"]) < 1.2 for lv in levels):
            continue
        if abs(p - price) < 0.3 * max(atr15, 1.0):
            # līmenis tieši pie cenas — atstājam kā tuvāko pēc virziena
            kind = "support" if p <= price else "resistance"
        else:
            kind = "support" if p < price else "resistance"
        levels.append({"price": round(p, 2), "name": name, "kind": kind})
    return levels


# ---------------------------------------------------------------- notikumu kalendārs

def fetch_events(now: datetime) -> list[dict]:
    """USD augsta riska notikumi no šodienas līdz +24h."""
    try:
        data = http_get_json(CALENDAR_URL)
    except Exception as e:  # kalendārs nav kritisks
        print(f"[brīdinājums] kalendārs nav pieejams: {e}", file=sys.stderr)
        return []
    out = []
    for ev in data:
        if ev.get("country") != "USD" or ev.get("impact") != "High":
            continue
        try:
            t = datetime.fromisoformat(ev["date"]).astimezone(timezone.utc)
        except Exception:
            continue
        if now - timedelta(minutes=5) <= t <= now + timedelta(hours=24):
            out.append({"time": t, "title": ev.get("title", "?"), "forecast": ev.get("forecast") or "", "previous": ev.get("previous") or ""})
    out.sort(key=lambda e: e["time"])
    return out


# ---------------------------------------------------------------- absorbeja un sweep

def detect_events(bars15: list[dict], levels: list[dict], atr15: float) -> list[dict]:
    """Meklē absorbeju un likviditātes grābšanu pēdējās 3 aizvērtajās 15m svecēs."""
    closed = bars15[:-1]
    if len(closed) < 22 or not levels:
        return []
    vols = [b["v"] for b in closed]
    tol = max(0.4, 0.3 * atr15)
    found: list[dict] = []
    start = max(20, len(closed) - 3)
    for idx in range(start, len(closed)):
        b = closed[idx]
        avgv = sum(vols[idx - 20:idx]) / 20.0
        if avgv <= 0:
            continue
        vr = b["v"] / avgv
        rng_ = b["h"] - b["l"]
        if rng_ <= 0:
            continue
        for lv in levels:
            L = lv["price"]
            kind = lv["kind"]
            if kind == "support":
                touched = b["l"] <= L + tol
                deep = b["l"] < L - 1.5 * tol and b["c"] > L + 0.2 * tol
                held = b["l"] >= L - 1.5 * tol and (b["c"] - b["l"]) / rng_ >= 0.6 and b["c"] > L
                if touched and deep and vr >= 1.4:
                    found.append({
                        "key": f"{b['t']}:sweep:{L:.1f}:{kind}",
                        "type": "sweep_low",
                        "level": lv,
                        "msg": (f"Likviditātes grābšana zem līmeņa: cena izsita {L:.1f} $ līmeni "
                                f"(\"{lv['name']}\") līdz {b['l']:.1f} $, bet aizvērās atpakaļ virs tā ({b['c']:.1f} $). "
                                f"Apjoms {vr:.1f}x virs vidējā. Zem līmeņa savākti pārdevēju stopi — "
                                f"pircēji tos absorbēja."),
                    })
                elif touched and held and vr >= 1.5:
                    pos = (b["c"] - b["l"]) / rng_ * 100
                    found.append({
                        "key": f"{b['t']}:absorb:{L:.1f}:{kind}",
                        "type": "absorb_buy",
                        "level": lv,
                        "msg": (f"Pircēji absorbē pārdevējus pie atbalsta {L:.1f} $ (\"{lv['name']}\"). "
                                f"15m svece: zemākais {b['l']:.1f} $, aizvērās {b['c']:.1f} $ "
                                f"(augšpusē {pos:.0f}% no sveces), apjoms {vr:.1f}x virs vidējā."),
                    })
            else:  # resistance
                touched = b["h"] >= L - tol
                deep = b["h"] > L + 1.5 * tol and b["c"] < L - 0.2 * tol
                held = b["h"] <= L + 1.5 * tol and (b["h"] - b["c"]) / rng_ >= 0.6 and b["c"] < L
                if touched and deep and vr >= 1.4:
                    found.append({
                        "key": f"{b['t']}:sweep:{L:.1f}:{kind}",
                        "type": "sweep_high",
                        "level": lv,
                        "msg": (f"Likviditātes grābšana virs līmeņa: cena izsita {L:.1f} $ līmeni "
                                f"(\"{lv['name']}\") līdz {b['h']:.1f} $, bet aizvērās atpakaļ zem tā ({b['c']:.1f} $). "
                                f"Apjoms {vr:.1f}x virs vidējā. Virs līmeņa savākti pircēju stopi — "
                                f"pārdevēji tos absorbēja."),
                    })
                elif touched and held and vr >= 1.5:
                    pos = (b["h"] - b["c"]) / rng_ * 100
                    found.append({
                        "key": f"{b['t']}:absorb:{L:.1f}:{kind}",
                        "type": "absorb_sell",
                        "level": lv,
                        "msg": (f"Pārdevēji absorbē pircējus pie pretestības {L:.1f} $ (\"{lv['name']}\"). "
                                f"15m svece: augstākais {b['h']:.1f} $, aizvērās {b['c']:.1f} $ "
                                f"(lejā {pos:.0f}% no sveces), apjoms {vr:.1f}x virs vidējā."),
                    })
    return found


# ---------------------------------------------------------------- režīma kompass

COMPASS_TREND_K = 0.6      # |EMA20 - EMA50| > 0.6 * ATR -> tendence
COMPASS_RANGE_K = 0.3      # |EMA20 - EMA50| < 0.3 * ATR -> diapazons
COMPASS_ZONE_K = 0.5       # cena šajā attālumā (× ATR) no EMA20/VWAP -> atvilkuma zona
COMPASS_MIN_SCORE = 4      # no 5 punktiem
COMPASS_WINDOWS = [((10, 0), (13, 0)), ((15, 30), (19, 0))]  # Rīgas vietējais laiks


def _last_sunday_utc(year: int, month: int) -> datetime:
    d = datetime(year, month, 31, 1, 0, tzinfo=timezone.utc)
    d -= timedelta(days=(d.weekday() + 1) % 7)
    return d


def riga_hour_minute(now_utc: datetime) -> tuple[int, int]:
    """Rīgas vietējais laiks bez ārējām bibliotēkām (EET UTC+2 / EEST UTC+3)."""
    y = now_utc.year
    dst_start = _last_sunday_utc(y, 3)
    dst_end = _last_sunday_utc(y, 10)
    offset = 3 if dst_start <= now_utc < dst_end else 2
    loc = now_utc + timedelta(hours=offset)
    return loc.hour, loc.minute


def vwap_last(bars: list[dict], n: int = 24) -> float | None:
    """VWAP (cena pēc apjoma) pēdējās n svecēm."""
    seg = bars[-n:]
    v = sum(b["v"] for b in seg)
    if v <= 0:
        return None
    return sum(((b["h"] + b["l"] + b["c"]) / 3.0) * b["v"] for b in seg) / v


def compass_time_ok(now: datetime, events: list[dict]) -> tuple[bool, str]:
    """Vai tagad ir Londonas/Ņujorkas logs un nav ±30 min ap augsta riska notikumu."""
    hh, mm = riga_hour_minute(now)
    cur = hh * 60 + mm
    in_win = any(a * 60 + b <= cur < c * 60 + d for (a, b), (c, d) in COMPASS_WINDOWS)
    if not in_win:
        return False, "nav Londonas/Ņujorkas laika loga"
    for ev in events:
        if abs((ev["time"] - now).total_seconds()) <= 30 * 60:
            return False, f"±30 min ap notikumu: {ev['title']}"
    return True, ""


def compass_signal(bars1h: list[dict], events: list[dict], now: datetime) -> dict | None:
    """Zelta režīma kompass uz aizvērtām H1 svecēm.

    Punkti (maksimums 5):
      1) režīms skaidrs (tendence vai diapazons);
      2) cena pareizajā vietā (tendencē atvilkums pie EMA20/VWAP, diapazonā mala);
      3) apstiprinājums (tendencē svece atpakaļ virs/zem EMA20 ar lielāku apjomu;
         diapazonā 3h moments mainījis virzienu);
      4) laika logs (Rīga 10:00–13:00 vai 15:30–19:00, bez augsta riska notikuma tuvumā);
      5) R:R >= 1.5.
    Signāls: vismaz COMPASS_MIN_SCORE punkti un 2., 3., 5. punkts obligāti.
    """
    closed = bars1h[:-1] if len(bars1h) > 2 else bars1h
    if len(closed) < 60:
        return None
    closes = [b["c"] for b in closed]
    e20 = ema(closes, 20)
    e50 = ema(closes, 50)
    a = atr(closed, 14)
    if a <= 0:
        return None

    diff = abs(e20[-1] - e50[-1])
    if diff > COMPASS_TREND_K * a:
        regime = "tendence"
    elif diff < COMPASS_RANGE_K * a:
        regime = "diapazons"
    else:
        regime = "neskaidrs"

    last = closed[-1]
    entry = last["c"]
    vw = vwap_last(closed, 24)
    in_win, time_note = compass_time_ok(now, events)
    trend_word = "uz augšu" if e20[-1] > e50[-1] else ("uz leju" if e20[-1] < e50[-1] else "sāniska")

    side = None
    loc = conf = False
    stop = target = None
    rr = 0.0

    if regime == "tendence":
        buy = e20[-1] >= e50[-1]
        side = "PIRKT" if buy else "PĀRDOT"
        avg5 = sum(b["v"] for b in closed[-6:-1]) / 5.0 if len(closed) >= 6 else 0.0
        if buy:
            loc = abs(last["l"] - e20[-1]) <= COMPASS_ZONE_K * a or (
                vw is not None and abs(last["l"] - vw) <= COMPASS_ZONE_K * a)
            conf = last["c"] > e20[-1] and last["c"] > last["o"] and avg5 > 0 and last["v"] > avg5
            stop = min(b["l"] for b in closed[-5:]) - 0.5 * a
            prev_high = max(b["h"] for b in closed[-21:-1]) if len(closed) >= 21 else None
            # mērķa kandidāti: 2 x ATR un iepriekšējais augstums; ņemam tuvāko, kas dod R:R >= 1,5
            cands = [entry + 2.0 * a]
            if prev_high is not None and prev_high > entry + 0.2 * a:
                cands.append(prev_high)
            risk0 = entry - stop
            valid = [t for t in cands if risk0 > 0 and (t - entry) / risk0 >= 1.5]
            target = min(valid) if valid else min(cands)
        else:
            loc = abs(last["h"] - e20[-1]) <= COMPASS_ZONE_K * a or (
                vw is not None and abs(last["h"] - vw) <= COMPASS_ZONE_K * a)
            conf = last["c"] < e20[-1] and last["c"] < last["o"] and avg5 > 0 and last["v"] > avg5
            stop = max(b["h"] for b in closed[-5:]) + 0.5 * a
            prev_low = min(b["l"] for b in closed[-21:-1]) if len(closed) >= 21 else None
            cands = [entry - 2.0 * a]
            if prev_low is not None and prev_low < entry - 0.2 * a:
                cands.append(prev_low)
            risk0 = stop - entry
            valid = [t for t in cands if risk0 > 0 and (entry - t) / risk0 >= 1.5]
            target = max(valid) if valid else max(cands)
        pts = [("režīms skaidrs", True), ("cena atvilkuma zonā", loc),
               ("apstiprinoša svece", conf), ("laika logs", in_win), ("R:R ≥ 1,5", False)]
    elif regime == "diapazons":
        hi = max(b["h"] for b in closed[-20:])
        lo = min(b["l"] for b in closed[-20:])
        rng = hi - lo
        pos = (entry - lo) / rng if rng > 0 else 0.5
        chg3 = closes[-1] - closes[-4] if len(closes) >= 4 else 0.0
        if pos <= 0.15:
            side = "PIRKT"
            loc, conf = True, chg3 > 0
            stop = lo - 0.5 * a
            target = (hi + lo) / 2.0
        elif pos >= 0.85:
            side = "PĀRDOT"
            loc, conf = True, chg3 < 0
            stop = hi + 0.5 * a
            target = (hi + lo) / 2.0
        pts = [("režīms skaidrs", True), ("cena diapazona malā", loc),
               ("moments mainījies", conf), ("laika logs", in_win), ("R:R ≥ 1,5", False)]
    else:
        pts = [("režīms skaidrs", False), ("cena pareizajā vietā", False),
               ("apstiprinājums", False), ("laika logs", in_win), ("R:R ≥ 1,5", False)]

    if side and stop is not None and target is not None:
        risk = (entry - stop) if side == "PIRKT" else (stop - entry)
        reward = (target - entry) if side == "PIRKT" else (entry - target)
        rr = reward / risk if risk > 0 else 0.0
    pts[-1] = ("R:R ≥ 1,5", rr >= 1.5)

    score = sum(1 for _, ok in pts if ok)
    missing = [name for name, ok in pts if not ok]
    signal = bool(side and loc and conf and rr >= 1.5 and score >= COMPASS_MIN_SCORE)
    return {
        "regime": regime,
        "trend_word": trend_word,
        "side": side,
        "score": score,
        "max": 5,
        "entry": round(entry, 2),
        "stop": round(stop, 2) if stop is not None else None,
        "target": round(target, 2) if target is not None else None,
        "rr": rr,
        "missing": missing,
        "signal": signal,
        "bar_t": last["t"],
        "time_note": time_note,
    }


def compass_lines(c: dict | None) -> list[str]:
    if not c:
        return []
    if c["regime"] == "tendence":
        reg = f"tendence {c['trend_word']}"
    elif c["regime"] == "diapazons":
        reg = "diapazons (sāniskums)"
    else:
        reg = "neskaidrs (ne tendence, ne diapazons)"
    out = ["", f"🧭 Režīma kompass (H1): {reg} · punkti {c['score']}/{c['max']}"]
    if c["side"] and c["stop"] is not None and c["target"] is not None:
        out.append(f"{c['side']}: ieeja {c['entry']:.1f} $ · stop {c['stop']:.1f} $ · "
                   f"mērķis {c['target']:.1f} $ · R:R {c['rr']:.2f}")
        if c["missing"]:
            extra = f" (iemesls: {c['time_note']})" if c["time_note"] and "laika logs" in c["missing"] else ""
            out.append(f"Trūkst: {', '.join(c['missing'])}{extra}")
        if c["signal"]:
            out.append("→ Signāls apstiprināts: ≥4/5 punkti, cena pareizajā vietā, apstiprinājums un R:R ≥ 1,5.")
    else:
        out.append("Signāla nav: ne tendence, ne diapazons.")
    return out


# ---------------------------------------------------------------- konteksts un ziņa

def trend_text(bars1h: list[dict]) -> str:
    closed = bars1h[:-1] if len(bars1h) > 2 else bars1h
    closes = [b["c"] for b in closed]
    if len(closes) < 60:
        return "nav datu"
    e50 = ema(closes, 50)
    e200 = ema(closes, 200) if len(closes) >= 200 else ema(closes, 60)
    up = closes[-1] > e50[-1] and e50[-1] > e50[-6]
    down = closes[-1] < e50[-1] and e50[-1] < e50[-6]
    slope = (e50[-1] - e50[-6]) / e50[-1] * 100
    base = "augšupejoša" if up else ("lejupejoša" if down else "sāniska")
    return f"{base} (EMA50 {e50[-1]:.1f}, EMA200 {e200[-1]:.1f}, slīpums {slope:+.2f}%)"


def fmt_event(ev: dict, now: datetime) -> str:
    t = ev["time"]
    mins = int((t - now).total_seconds() // 60)
    if mins < 0:
        return f"tikko / norisinās — {ev['title']}"
    if mins < 60:
        return f"pēc {mins} min — {ev['title']}"
    return f"{t.strftime('%d.%m %H:%M')} UTC — {ev['title']}"


def build_message(now: datetime, price: float, bars15: list[dict], bars1h: list[dict],
                  levels: list[dict], events: list[dict], alerts: list[dict], atr15: float,
                  compass: dict | None = None) -> str:
    lines = []
    lines.append(f"📊 ZELTS (GC=F) — tirgus apskats ({now.strftime('%d.%m.%Y %H:%M')} UTC)")
    lines.append(f"Cena: {price:.1f} $")
    lines.append(f"Tendence 1h: {trend_text(bars1h)}")
    r = rsi([b["c"] for b in bars15[:-1]])
    rsi_s = f"{r:.0f}" if r is not None else "n/a"
    lines.append(f"RSI(15m): {rsi_s} · ATR(15m): {atr15:.1f} $")
    lines.extend(compass_lines(compass))

    # līmeņi
    res = sorted([l for l in levels if l["kind"] == "resistance"], key=lambda l: l["price"])
    sup = sorted([l for l in levels if l["kind"] == "support"], key=lambda l: -l["price"])
    lines.append("")
    lines.append("🔴 Likviditāte/pārdevēji VIRS cenas (pretestība):")
    for l in res[:4]:
        lines.append(f"• {l['price']:.1f} $ — {l['name']} (+{l['price'] - price:.1f} $)")
    if not res:
        lines.append("• nav datu")
    lines.append("")
    lines.append("🟢 Likviditāte/pircēji ZEM cenas (atbalsts):")
    for l in sup[:4]:
        lines.append(f"• {l['price']:.1f} $ — {l['name']} (−{price - l['price']:.1f} $)")
    if not sup:
        lines.append("• nav datu")

    if events:
        lines.append("")
        lines.append("📅 USD notikumi ar augstu risku (24h):")
        for ev in events[:5]:
            extra = f" (prognoze {ev['forecast']}, iepr. {ev['previous']})" if ev["forecast"] or ev["previous"] else ""
            lines.append(f"• {fmt_event(ev, now)}{extra}")

    if alerts:
        lines.append("")
        lines.append(f"🔔 SIGNĀLI ({len(alerts)}):")
        for a in alerts:
            lines.append(f"• {a['msg']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- chart attēls

def make_chart(bars15: list[dict], levels: list[dict], price: float, path: str) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return False
    try:
        bars = bars15[-120:]
        n = len(bars)
        if n < 5:
            return False
        fig, ax = plt.subplots(figsize=(12, 6), dpi=110)
        xs = list(range(n))
        for i, b in enumerate(bars):
            up = b["c"] >= b["o"]
            col = "#1a9850" if up else "#d73027"
            ax.plot([i, i], [b["l"], b["h"]], color=col, linewidth=0.9, zorder=2)
            lo, hi = min(b["o"], b["c"]), max(b["o"], b["c"])
            ax.add_patch(plt.Rectangle((i - 0.32, lo), 0.64, max(hi - lo, 0.05), color=col, zorder=3))
        for lv in levels:
            L = lv["price"]
            if L < min(b["l"] for b in bars) * 0.985 or L > max(b["h"] for b in bars) * 1.015:
                continue
            col = "#d73027" if lv["kind"] == "resistance" else "#1a9850"
            ax.axhline(L, color=col, linestyle="--", linewidth=1.0, alpha=0.8)
            ax.text(n - 0.5, L, f" {L:.1f} {lv['name']}", color=col, fontsize=7, va="center")
        ax.axhline(price, color="#555555", linewidth=0.8, linestyle=":")
        ax.set_title(f"ZELTS GC=F 15m — cena {price:.1f} $", fontsize=12)
        step = max(1, n // 8)
        ticks = xs[::step]
        ax.set_xticks(ticks)
        ax.set_xticklabels([datetime.fromtimestamp(bars[i]["t"], tz=timezone.utc).strftime("%d.%m %H:%M") for i in ticks], fontsize=7)
        ax.set_xlim(-1, n + 14)
        ax.grid(alpha=0.2)
        ax.set_ylabel("Cena, $")
        fig.tight_layout()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fig.savefig(path)
        plt.close(fig)
        return True
    except Exception as e:
        print(f"[brīdinājums] chartu neizdevās uzzīmēt: {e}", file=sys.stderr)
        return False


# ---------------------------------------------------------------- sūtīšana

def _telegram_send_text(token: str, chat_id: str, text: str) -> None:
    """Nosūta tekstu; garu tekstu sadala daļās, jo Telegram pieņem līdz 4096 rakstiem."""
    while text:
        if len(text) <= 4000:
            chunk, text = text, ""
        else:
            cut = text.rfind("\n", 0, 4000)
            if cut < 2000:
                cut = 4000
            chunk, text = text[:cut], text[cut:].lstrip("\n")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=urllib.parse.urlencode({"chat_id": chat_id, "text": chunk}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        urllib.request.urlopen(req, timeout=30).read()


def send_telegram(text: str, photo: str | None = None) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    try:
        if photo and os.path.exists(photo):
            # Telegram ļauj parakstam pie bildes tikai 1024 rakstus.
            # Īsu tekstu liekam pie bildes; garu sūtām vienu reizi kā atsevišķu ziņu.
            if len(text) <= 1024:
                caption, rest = text, ""
            else:
                caption, rest = "📊 Zelta kopsavilkums — viss teksts nākamajā ziņā", text
            boundary = "----GoldWatchBotBoundary"
            parts = []
            for k, v in (("chat_id", chat_id), ("caption", caption)):
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
            with open(photo, "rb") as f:
                img = f.read()
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"gold.png\"\r\n"
                f"Content-Type: image/png\r\n\r\n".encode("utf-8") + img + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            urllib.request.urlopen(req, timeout=30).read()
            if rest:
                _telegram_send_text(token, chat_id, rest)
        else:
            _telegram_send_text(token, chat_id, text)
        return True
    except Exception as e:
        body = ""
        if hasattr(e, "read"):
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
        print(f"[kļūda] Telegram: {e} {body}".strip(), file=sys.stderr)
        return False


def log_alert(text: str) -> None:
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC =====\n{text}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- stāvoklis

def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"sent": [], "first_run_done": False}


def save_state(state: dict) -> None:
    state["sent"] = state.get("sent", [])[-400:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- galvenā pārbaude

def run_once(force: bool = False, with_chart: bool = True) -> None:
    now = datetime.now(timezone.utc)
    bars15 = fetch_yahoo("15m", "5d")
    bars1h = fetch_yahoo("1h", "1mo")
    if len(bars15) < 25 or len(bars1h) < 30:
        print("Nav pietiekami datu no Yahoo Finance.", file=sys.stderr)
        return
    price = bars15[-1]["c"]
    atr15 = atr(bars15[:-1], 14)
    atr1h = atr(bars1h[:-1], 14)
    levels = build_levels(bars15, bars1h, price, atr15, atr1h)
    events = fetch_events(now)
    found = detect_events(bars15, levels, atr15)
    compass = compass_signal(bars1h, events, now)

    state = load_state()
    sent = set(state.get("sent", []))
    new_alerts = [a for a in found if a["key"] not in sent]

    # tuvojas notikums (60 min laikā) — sūta atsevišķu brīdinājumu
    event_keys = []
    for ev in events:
        mins = (ev["time"] - now).total_seconds() / 60.0
        if 0 <= mins <= 60:
            k = f"event:{ev['time'].isoformat()}:{ev['title']}"
            if k not in sent:
                new_alerts.append({"key": k, "msg": f"Gaidāms svarīgs USD notikums: {ev['title']} — {fmt_event(ev, now)}. Iespējama paaugstināta svārstība zeltā."})
                event_keys.append(k)

    if compass and compass["signal"]:
        ck = f"compass:{compass['bar_t']}:{compass['side']}"
        if ck not in sent:
            reg = "tendence" if compass["regime"] == "tendence" else "diapazons"
            new_alerts.append({
                "key": ck,
                "msg": (f"Režīma kompass: {compass['side']} signāls ({compass['score']}/5 punkti, {reg}). "
                        f"Ieeja {compass['entry']:.1f} $, stop {compass['stop']:.1f} $, "
                        f"mērķis {compass['target']:.1f} $, R:R {compass['rr']:.2f}."),
            })

    should_send = force or new_alerts or not state.get("first_run_done")
    if not should_send:
        print(f"[{now.strftime('%H:%M')}] Cena {price:.1f} $ — jaunu signālu nav.")
        return

    msg = build_message(now, price, bars15, bars1h, levels, events, new_alerts, atr15, compass)
    chart_path = os.path.join(CHART_DIR, f"gold_{now.strftime('%Y%m%d_%H%M')}.png")
    photo = None
    if with_chart and make_chart(bars15, levels, price, chart_path):
        photo = chart_path
    ok = send_telegram(msg, photo)
    log_alert(msg + (f"\n[chart: {chart_path}]" if photo else "") + ("\n[Telegram: nosūtīts]" if ok else "\n[Telegram: nav nosūtīts — skat. .env]"))
    print(msg)
    print("\n---")
    print("Telegram:", "nosūtīts" if ok else "nav nosūtīts (nav iestatīts .env) — ziņa ierakstīta alerts.log")
    if photo:
        print("Chart:", chart_path)

    for a in new_alerts:
        sent.add(a["key"])
    state["sent"] = list(sent)
    state["first_run_done"] = True
    save_state(state)


def main() -> None:
    load_env()
    p = argparse.ArgumentParser(description="Zelta tirgus uzraudzības bots")
    p.add_argument("--once", action="store_true", help="viena pārbaude un paziņojums")
    p.add_argument("--force", action="store_true", help="vienmēr sūtīt apskatu (kopā ar --once)")
    p.add_argument("--loop", type=int, metavar="MIN", help="pārbaudīt ik pēc MIN minūtēm")
    p.add_argument("--no-chart", action="store_true", help="nezīmēt charta attēlu")
    p.add_argument("--test", action="store_true", help="nosūtīt testa ziņu uz Telegram")
    args = p.parse_args()

    if args.test:
        ok = send_telegram("✅ Zelta bota testa ziņa. Bots ir pieslēgts un sūtīs tirgus paziņojumus.")
        print("Telegram tests:", "OK" if ok else "neizdevās (pārbaudi .env)")
        return

    if args.loop:
        if args.loop < 1:
            p.error("--loop jābūt vismaz 1")
        print(f"Bots darbojas — pārbaude ik pēc {args.loop} min. Apturēt: Ctrl+C")
        while True:
            try:
                run_once(force=args.force, with_chart=not args.no_chart)
            except Exception as e:
                print(f"[kļūda] {e}", file=sys.stderr)
            time.sleep(args.loop * 60)
    else:
        run_once(force=args.force, with_chart=not args.no_chart)


if __name__ == "__main__":
    main()
