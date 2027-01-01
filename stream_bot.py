#!/usr/bin/env python3
"""
Veselības atgādinājumu bots Telegram.

Sūta atgādinājumus pēc Rīgas laika (Europe/Riga):
  - katru dienu 09:00 un 09:05 — asinsspiediena mērīšana;
  - katru dienu 23:00 — vakara spiediens un dienasgrāmatas aizpilde (miegs, sleep score, sāls, kustība);
  - otrdien un ceturtdien 17:50 — treniņš;
  - pirmdien 09:00 — mazāk sāls (papildus spiediena atgādinājumam);
  - svētdien 19:00 — nedēļas kopsavilkums;
  - 1. datumā mēnesī 09:10 — viduklis un svars;
  - vienreiz 2027. gada 10. janvārī 10:00 — B12 un nieru analīzes.

Lietošana:
  python3 stream_bot.py --test     # testa ziņa uz Telegram
  python3 stream_bot.py --list     # parāda šodienas atgādinājumus
  python3 stream_bot.py --loop     # darbojas nepārtraukti (noklusēti)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import gold_bot  # izmanto send_telegram un load_env

STATE_FILE = os.path.join(BASE_DIR, "atgadinajumi_state.json")

# ---------------------------------------------------------------- laiks

def _last_sunday(year: int, month: int) -> datetime:
    if month == 12:
        nxt = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        nxt = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    d = nxt - timedelta(days=1)
    while d.weekday() != 6:
        d -= timedelta(days=1)
    return d


def riga_now() -> datetime:
    """Pašreizējais laiks Rīgā (UTC+2 ziemā, UTC+3 vasarā) bez ārējām bibliotēkām."""
    now_utc = datetime.now(timezone.utc)
    y = now_utc.year
    start = _last_sunday(y, 3).replace(hour=1)   # pēdējā marta svētdiena 01:00 UTC
    end = _last_sunday(y, 10).replace(hour=1)    # pēdējā oktobra svētdiena 01:00 UTC
    offset = 3 if start <= now_utc < end else 2
    return now_utc.astimezone(timezone(timedelta(hours=offset)))


def weekday_lv(d: datetime) -> str:
    return ["Pirmdiena", "Otrdiena", "Trešdiena", "Ceturtdiena", "Piektdiena", "Sestdiena", "Svētdiena"][d.weekday()]


# ---------------------------------------------------------------- atgādinājumi

def schedule_for(d: datetime) -> list[tuple[str, str, str]]:
    """Atgriež sarakstu (hh:mm, atslēga, teksts) konkrētai dienai."""
    items: list[tuple[str, str, str]] = []

    # 09:00 spiediens (+ pirmdien sāls piezīme)
    nine = "💓 Asinsspiediens — 09:00\n5 min miera, sēdus. Mēri 2 reizes ar 1 min starpā.\nPieraksti abus skaitļus vai vidējo."
    if d.weekday() == 0:
        nine += "\n\n🧂 Šodien: mazāk sāls. Bez čipšiem, desām, siera, konserviem un mērcēm. Sāls tests turpinās."
    items.append(("09:00", "spiediens_0900", nine))
    items.append(("09:05", "spiediens_0905", "💓 Atkārtojums — 09:05\nVai izmērīji spiedienu? Ja nē, izmēri tagad. Ja jā — ieraksti Excelī."))

    if d.day == 1:
        items.append(("09:10", "menesis_0910", "📏 1. datums — viduklis un svars\nIzmēri vidukli (nabas līmenī, izelpojot) un nosveries no rīta. Ieraksti Dienasgrāmatā."))

    evening = (
        "🌙 Vakara ieraksti — 23:00\n\n"
        "💓 Asinsspiediens:\n"
        "5 min miera, sēdus. Mēri 2 reizes ar 1 min starpā.\n"
        "Ja šobrīd nevari, izmēri nedaudz agrāk vai vēlāk pēc desmitiem. Svarīgi: vismaz 30 min pēc ēšanas un bez steigas.\n\n"
        "📝 Dienasgrāmata:\n"
        "Aizpildi 1 minūtē: miega stundas, sleep score, sāls līmenis, čipsi (J/N), kafija, alkohols, kustība, stress, svars."
    )
    items.append(("23:00", "vakara_2300", evening))

    if d.weekday() in (1, 3):  # otrdiena, ceturtdiena
        items.append(("17:50", "trenins_1750", "🏋️ Treniņš — 17:50\nŠodien ir treniņš. Pēc tam pieraksti: ilgums, kalorijas (kcal), vidējais pulss treniņā un pulss 1 min pēc treniņa."))

    # katru mēnesi 6. datumā — Tele2 un NESTE rēķini
    if d.day == 6:
        items.append(("19:00", "reki_0600", "🧾 Rēķini — 6. datums\nŠodien jāapmaksā: Tele2 un NESTE (ja ir).\nPārbaudi abus un apmaksā."))

    # katru mēnesi 21. datumā — Tilderu, TET un enefit rēķini
    if d.day == 21:
        items.append(("19:00", "reki_2100", "🧾 Rēķini — 21. datums\nŠodien jāapmaksā: Tilderu, TET un enefit.\nPārbaudi visus un apmaksā."))

    # katra mēneša pēdējā datumā — skaitītāju rādījumu nodošana
    next_day = d + timedelta(days=1)
    if next_day.month != d.month:
        items.append(("19:00", "skaititaji_1900", "🔢 Skaitītāju rādījumi — mēneša pēdējā diena\nŠodien jānodod skaitītāju rādījumi.\nPieraksti un nodod, kamēr vēl šodien."))

    if d.weekday() == 6:  # svētdiena
        items.append(("19:00", "nedela_1900", "📊 Nedēļas kopsavilkums — 19:00\nSaskaiti nedēļas vidējo spiedienu (Excelī augšā), cik dienas bija sāls \"daudz\", cik treniņu un kāds vidējais sleep score. Salīdzini ar pagājušo nedēļu."))

    # vienreizējs atgādinājums
    if (d.year, d.month, d.day) == (2027, 1, 10):
        items.append(("10:00", "analizes_20270110", "🧪 Asinsspiediena analīzes\nŠodien atgādinājums: piesakies pie ārsta uz B12, kreatinīnu un eGFR (nieru darbība). Homocisteīns 24,49 bija augsts, B12 vēl nav mērīts."))

    return items


# ---------------------------------------------------------------- stāvoklis

def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"sent": []}


def save_state(state: dict) -> None:
    state["sent"] = state.get("sent", [])[-200:]
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def log_line(text: str) -> None:
    try:
        with open(os.path.join(BASE_DIR, "atgadinajumi.log"), "a", encoding="utf-8") as f:
            f.write(f"\n===== {riga_now().strftime('%Y-%m-%d %H:%M:%S')} (Rīga) =====\n{text}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- cikls

def check_and_send(window_min: int = 0) -> list[str]:
    """window_min = 0: sūta tikai precīzajā minūtē (lokālais --loop).
    window_min > 0: sūta arī vēlāk (mākoņa cron ar kavēšanos), līdz window_min minūtēm."""
    now = riga_now()
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    state = load_state()
    sent = set(state.get("sent", []))
    done: list[str] = []

    for t, key, text in schedule_for(now):
        hh, mm = map(int, t.split(":"))
        when = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        delta = (now - when).total_seconds()
        if window_min <= 0:
            if delta < 0 or delta >= 60:
                continue
        else:
            if delta < 0 or delta > window_min * 60:
                continue
        full_key = f"{today} {key}"
        if full_key in sent:
            continue
        ok = gold_bot.send_telegram(text)
        print(f"[{hhmm}] {key}: {'nosūtīts' if ok else 'nav nosūtīts (pārbaudi .env vai Telegram atslēgas)'}")
        log_line(f"{key}: {'nosūtīts' if ok else 'nav nosūtīts'}\n{text}")
        if ok:
            sent.add(full_key)
            done.append(key)
        else:
            done.append(f"{key} (kļūda)")

    if done:
        state["sent"] = sorted(sent)
        save_state(state)
    return done


def print_diagnostics() -> None:
    """Parāda, vai atslēgas ir pieejamas (pašas vērtības neparāda)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    print(f"Rīgas laiks: {riga_now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"TELEGRAM_BOT_TOKEN: {'ir, garums ' + str(len(token)) if token else 'NAV iestatīts'}")
    print(f"TELEGRAM_CHAT_ID: {'ir: ' + chat_id if chat_id else 'NAV iestatīts'}")


def main() -> None:
    gold_bot.load_env()
    p = argparse.ArgumentParser(description="Veselības atgādinājumu bots Telegram")
    p.add_argument("--test", action="store_true", help="testa ziņa uz Telegram")
    p.add_argument("--list", action="store_true", help="parāda šodienas atgādinājumus")
    p.add_argument("--loop", action="store_true", help="darbojas nepārtraukti (noklusēti)")
    p.add_argument("--once", action="store_true", help="viena pārbaude (piemērota cron)")
    p.add_argument("--window", type=int, default=int(os.environ.get("REMINDER_WINDOW_MIN", "0") or 0),
                   help="cik minūtes pēc atgādinājuma laika vēl sūtīt (mākonī: 60; lokāli: 0)")
    args = p.parse_args()

    if args.test:
        print_diagnostics()
        ok = gold_bot.send_telegram("✅ Atgādinājumu bota testa ziņa. Bots ir pieslēgts.")
        print("Telegram tests:", "OK" if ok else "neizdevās (skat. kļūdu augstāk)")
        if not ok:
            sys.exit(1)
        return

    if args.list:
        now = riga_now()
        print(f"Šodien, {weekday_lv(now)} {now.strftime('%d.%m.%Y')}:")
        for t, key, text in sorted(schedule_for(now)):
            first = text.split("\n")[0].replace("*", "")
            print(f"  {t}  {first}")
        return

    if args.once:
        print_diagnostics()
        done = check_and_send(args.window)
        print("Nosūtīts:", ", ".join(done) if done else "nekas (šajā brīdī nav atgādinājumu)")
        if any("(kļūda)" in d for d in done):
            sys.exit(1)
        return

    print("Atgādinājumu bots darbojas. Apturēt: Ctrl+C")
    while True:
        try:
            check_and_send()
        except Exception as e:
            print(f"[kļūda] {e}", file=sys.stderr)
        time.sleep(20)


if __name__ == "__main__":
    main()
