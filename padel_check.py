#!/usr/bin/env python3
"""
Checkt bij padelclubs rond Soest of er een indoor dubbelbaan (geen single court)
vrij is op de ingestelde dagen en starttijden (config.json, in te stellen via de app:
een vaste week met starttijden per weekdag, plus per datum een afwijking).
Nieuwe vrije banen worden gemeld via Slack (Incoming Webhook) en als pushmelding
via ntfy (app op je telefoon, geheim topic in NTFY_TOPIC), en
docs/slots.json wordt bijgewerkt voor de PWA.

Automatisch gecheckt:
  - Racketcentrum De Geeren, Baarn   (KNLTB Meet & Play)
  - Peakz Padel Amersfoort           (Foys, openbare API)
  - Sportcentrum Kees, Bilthoven     (Bookaball)
Alleen als snelkoppeling in de app (Playtomic blokkeert geautomatiseerde toegang):
  - Plaza Padel Amersfoort, Plaza Padel Laren, The Bubble Club Blaricum

Gebruik:
  python3 padel_check.py              # check en meld nieuwe vrije banen in Slack
  python3 padel_check.py --dry-run    # check en print alleen, geen Slack, niets opslaan
  python3 padel_check.py --test-slack # stuur een testbericht naar Slack
  python3 padel_check.py --test-ntfy  # stuur een testpush naar de ntfy-app
  python3 padel_check.py --test-reminder  # voorbeeld van een herinnering (eerstvolgende opening)

Herinneringen (per club aan/uit in de app): vlak voordat boeken voor een gekozen avond
opengaat een push, en overdag één overzicht van wat er vandaag/vannacht opengaat.

Configuratie: SLACK_WEBHOOK_URL en NTFY_TOPIC in .env naast dit script (of als omgevingsvariabelen).
Alleen standaardbibliotheek, geen pip install nodig.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ---- Instellingen ---------------------------------------------------------
HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"               # dagen + starttijden; aanpasbaar via de app
WEEKDAY_NAMES = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
# Vaste week (ma=0 ... zo=6 -> starttijden) plus per datum een afwijking ([] = die dag niet).
DEFAULT_CONFIG = {"pattern": {"2": ["20:00", "20:30", "21:00"], "3": ["20:00", "20:30", "21:00"]},
                  "dates": {}}
TIME_RE = re.compile(r"([01]\d|2[0-3]):[03]0")
FAILURES_BEFORE_ALERT = 3                        # na zoveel mislukte runs op rij: melding
PRE_REMINDER = (dt.timedelta(minutes=25), dt.timedelta(minutes=5))  # push vanaf 25 min voor tot 5 min na opening
DIGEST_HOURS = range(9, 19)                     # dagoverzicht: eerste run tussen 09:00 en 19:00


CLUBS = [
    {   # reserveren kan 10 dagen vooruit
        "key": "degeeren", "name": "De Geeren Baarn", "short": "Geeren", "provider": "meetandplay",
        "days_ahead": 10, "club_url": "https://meetandplay.nl/club/88192",
        "opens": {"rolling_days": 10},     # elk tijdslot precies 10x24 uur vooraf
    },
    {   # Peakz Padel CUPRA Padel Dome, Middelhoefseweg 10; 28 dagen vooruit boekbaar
        "key": "peakz-amersfoort", "name": "Peakz Amersfoort", "short": "Peakz", "provider": "foys",
        "days_ahead": 28, "opens": {"days": 28, "at": "00:00"},
        "organisation_id": "df82f4dd-fd87-4af5-9c2f-656fe1a44357",
        "location_id": "527bd7b9-d8d3-4c43-a2cb-997e5baa0527",
        "location_slug": "cupra-padel-dome",
        "reservation_type_id": 6,   # "Baanreservering"
    },
    {   # Sportcentrum Kees, Kees Boekelaan 3; 3 weken vooruit boekbaar
        "key": "kees-bilthoven", "name": "Kees Bilthoven", "short": "Kees", "provider": "bookaball",
        "days_ahead": 21, "base_url": "https://sportcentrumkees.bookaball.com", "location_id": 195,
        "opens": {"days": 21, "at": "00:00"},   # nieuwe dag om middernacht
    },
    {   # PadelClub Bussum (S&W), Struikheiweg 16; alleen zichtbaar na inloggen (eigen account
        # van de gebruiker, als GitHub-secret). 2 indoor + 5 outdoor; "14 dagen vooruit" (dag +15 zichtbaar).
        "key": "bussum", "name": "PadelClub Bussum", "short": "Bussum", "provider": "baanreserveren",
        "days_ahead": 15, "base_url": "https://bussum.baanreserveren.nl", "sport_id": 984,
        "env": ("BUSSUM_USERNAME", "BUSSUM_PASSWORD"),
        "opens": {"days": 15, "at": "00:00"},   # tijdstip aangenomen
    },
]
# Niet automatisch te checken; wel een snelkoppeling in de app.
# Boekvenster aangenomen: 14 dagen, nieuwe dag om 00:00 (niet te controleren).
LINK_ONLY_CLUBS = [
    {"key": "plaza-amersfoort", "name": "Plaza Padel Amersfoort", "short": "Plaza Amersfoort",
     "url": "https://playtomic.com/clubs/plaza-padel-amersfoort", "opens": {"days": 14, "at": "00:00"}},
    {"key": "plaza-laren", "name": "Plaza Padel Laren", "short": "Plaza Laren",
     "url": "https://playtomic.com/clubs/plaza-padel-laren", "opens": {"days": 14, "at": "00:00"}},
    {"key": "bubble-blaricum", "name": "The Bubble Club Blaricum", "short": "Bubble",
     "url": "https://playtomic.com/clubs/the-bubble-club-blaricum-premium-sports-and-social-club",
     "opens": {"days": 14, "at": "00:00"}},
]
ALL_CLUBS = CLUBS + LINK_ONLY_CLUBS


def _times(raw, where: str) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(f"{where}: lijst met tijden verwacht")
    times = sorted({str(t).strip() for t in raw})
    if len(times) > 40 or any(not TIME_RE.fullmatch(t) for t in times):
        raise ValueError(f"{where}: ongeldige starttijden {times}")
    return times


def validate_config(cfg: dict, today: dt.date | None = None) -> dict:
    """Controleer en normaliseer de instellingen; gooit ValueError bij iets ongeldigs.
    Oud formaat (weekdays + start_times) wordt omgezet naar een vaste week."""
    today = today or dt.date.today()
    if "pattern" not in cfg and "weekdays" in cfg:
        cfg = {**cfg, "pattern": {str(d): cfg.get("start_times", []) for d in cfg["weekdays"]}}
    pattern = {}
    for d, times in (cfg.get("pattern") or {}).items():
        if str(d) not in {str(i) for i in range(7)}:
            raise ValueError(f"ongeldige weekdag: {d}")
        if t := _times(times, WEEKDAY_NAMES[int(d)]):
            pattern[str(int(d))] = t
    dates = {}
    for iso, times in (cfg.get("dates") or {}).items():
        try:
            day = dt.date.fromisoformat(str(iso))
        except ValueError:
            raise ValueError(f"ongeldige datum: {iso}") from None
        if day < today:
            continue                                # voorbij: opruimen
        if day > today + dt.timedelta(days=120):
            raise ValueError(f"datum te ver vooruit: {iso}")
        dates[day.isoformat()] = _times(times, day.isoformat())
    if len(dates) > 150:
        raise ValueError("te veel datums")
    keys = [c["key"] for c in ALL_CLUBS]
    wanted = cfg.get("reminders", keys)            # ontbreekt: alle clubs aan
    unknown = set(wanted) - set(keys)
    if unknown:
        raise ValueError(f"onbekende clubs voor herinneringen: {sorted(unknown)}")
    return {"pattern": dict(sorted(pattern.items())), "dates": dict(sorted(dates.items())),
            "reminders": [k for k in keys if k in wanted]}


def load_config() -> dict:
    try:
        return validate_config(json.loads(CONFIG_FILE.read_text()))
    except FileNotFoundError:
        return validate_config(DEFAULT_CONFIG)


CONFIG = load_config()


def times_for(day: dt.date) -> list[str]:
    """Gezochte starttijden op een dag: afwijking voor die datum, anders de vaste week."""
    iso = day.isoformat()
    if iso in CONFIG["dates"]:
        return CONFIG["dates"][iso]
    return CONFIG["pattern"].get(str(day.weekday()), [])


def weekday_name(day: dt.date) -> str:
    return WEEKDAY_NAMES[day.weekday()]

STATE_FILE = HERE / "state.json"
SLOTS_FILE = HERE / "docs" / "slots.json"       # gelezen door de PWA
PWA_URL = "https://robigoal.github.io/padelbaan-scraper/"
ENV_FILE = HERE / ".env"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh) padel-check/1.0"}
NL_MONTHS = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_env() -> None:
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def candidate_days(days_ahead: int) -> list[dt.date]:
    today = dt.date.today()
    return [d for d in (today + dt.timedelta(days=i) for i in range(days_ahead + 1)) if times_for(d)]


def euro(amount: float) -> str:
    return f"€ {amount:.2f}".replace(".", ",")


def meetandplay_daypart(day: dt.date) -> str:
    """Filter 'avond' alleen als alle gekozen tijden die dag 's avonds vallen; anders alles."""
    times = times_for(day)
    return "evening" if times and all(t >= "18:00" for t in times) else ""


def booking_url(club: dict, day: dt.date) -> str:
    if club["provider"] == "meetandplay":
        # opent Meet & Play op Padel, juiste datum (en dagdeel avond als dat past)
        dp = meetandplay_daypart(day)
        return f'{club["club_url"]}?date={day:%d-%m-%Y}&sport=padel' + (f"&dayPart={dp}" if dp else "")
    if club["provider"] == "bookaball":
        return f'{club["base_url"]}/nl/bookings/create?club={club["location_id"]}'   # slaat clubkeuze over
    if club["provider"] == "baanreserveren":
        return f'{club["base_url"]}/reservations/{day.year}-{day.month}-{day.day}/sport/{club["sport_id"]}'
    if club["provider"] == "foys":
        return ("https://www.peakzpadel.nl/reserveren/court-booking/reservation?"
                + urllib.parse.urlencode({"daypart": "---", "date": day.isoformat(),
                                          "location": club["location_slug"]}))
    raise ValueError(club["provider"])


def club_link(club: dict, day: dt.date) -> str:
    return booking_url(club, day) if "provider" in club else club["url"]


def opening_time(club: dict, day: dt.date) -> dt.datetime:
    """Moment waarop de (eerste gekozen starttijd van de) avond boekbaar wordt."""
    o = club["opens"]
    if "rolling_days" in o:
        return (dt.datetime.combine(day, dt.time.fromisoformat(min(times_for(day) or ["23:30"])))
                - dt.timedelta(days=o["rolling_days"]))
    return dt.datetime.combine(day - dt.timedelta(days=o["days"]), dt.time.fromisoformat(o["at"]))


def openings(start: dt.datetime, end: dt.datetime, keys) -> list[dict]:
    """Openingen in [start, end) van gekozen dagen bij de clubs in keys, op tijd gesorteerd."""
    out = []
    for club in ALL_CLUBS:
        if club["key"] not in keys:
            continue
        for i in range(60):
            day = start.date() + dt.timedelta(days=i)
            if times_for(day) and start <= (at := opening_time(club, day)) < end:
                out.append({"at": at, "club": club, "day": day, "url": club_link(club, day)})
    return sorted(out, key=lambda o: (o["at"], ALL_CLUBS.index(o["club"]), o["day"]))


# ---- Meet & Play (Livewire) ----------------------------------------------
class MeetAndPlay:
    """Praat met de Livewire-component 'club.v2.court-show' op de clubpagina."""
    UPDATE_URL = "https://meetandplay.nl/livewire/update"

    def __init__(self, club_url: str) -> None:
        self.club_url = club_url
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        with self.opener.open(urllib.request.Request(club_url, headers=UA), timeout=30) as r:
            page = r.read().decode("utf-8")
        m = re.search(r'data-csrf="([^"]+)"', page)
        if not m:
            raise RuntimeError("CSRF-token niet gevonden op clubpagina")
        self.csrf = m.group(1)
        snaps = [html.unescape(s) for s in re.findall(r'wire:snapshot="([^"]*)"', page)]
        snaps = [s for s in snaps if '"club.v2.court-show"' in s]
        if not snaps:
            raise RuntimeError("Livewire-component 'club.v2.court-show' niet gevonden")
        self.snapshot = snaps[0]

    def update(self, updates: dict) -> str:
        body = {"_token": self.csrf,
                "components": [{"snapshot": self.snapshot, "updates": updates, "calls": []}]}
        req = urllib.request.Request(
            self.UPDATE_URL, data=json.dumps(body).encode(),
            headers={**UA, "Content-Type": "application/json", "X-Livewire": "true",
                     "X-CSRF-TOKEN": self.csrf, "Referer": self.club_url})
        with self.opener.open(req, timeout=30) as r:
            comp = json.loads(r.read())["components"][0]
        self.snapshot = comp["snapshot"]
        return comp["effects"].get("html", "")

    @property
    def state(self) -> dict:
        return json.loads(self.snapshot)["data"]


def parse_meetandplay_slots(fragment: str) -> list[dict]:
    """Haal de getoonde tijdsloten uit de HTML, met baantype (bv. 'Binnen • Dubbelspel')."""
    slots = []
    for block in re.split(r'(?=<div class="mp-court-type")', fragment)[1:]:
        tm = re.search(r"<b>(.*?)</b>", block, re.S)
        court_type = html.unescape(tm.group(1)).strip() if tm else ""
        for m in re.finditer(
                r'selectSlot\((\d+)\).*?timeslot-time">\s*([^<]+?)\s*<small>([^<]+)</small>'
                r'.*?timeslot-name">\s*([^<]+?)\s*<.*?timeslot-price">(.*?)</div>',
                block, re.S):
            price = re.sub(r"<[^>]+>|\s+", " ", m.group(5)).strip()
            slots.append({
                "time": m.group(2).strip(),
                "duration": int(re.sub(r"\D", "", m.group(3)) or 0),
                "court": html.unescape(m.group(4)).strip(),
                "type": court_type,
                "price": html.unescape(price),
            })
    return slots


def is_double_meetandplay(slot: dict) -> bool:
    t, c = slot["type"].lower(), slot["court"].lower()
    return "dubbel" in t and "enkel" not in t and "single" not in c and "enkel" not in c


def check_meetandplay(club: dict) -> list[dict]:
    mp = MeetAndPlay(club["club_url"])
    found = []
    for day in candidate_days(club["days_ahead"]):
        date_str = day.strftime("%d-%m-%Y")
        frag = mp.update({"tenantSportId": 2, "roofType": "INDOOR",   # 2 = padel
                          "dayPart": meetandplay_daypart(day), "date": date_str})
        if mp.state.get("date") != date_str:
            log(f"  {date_str}: datum niet geaccepteerd (buiten boekingsvenster?)")
            continue
        offered = re.findall(r'wire:key="start-time-([\d:]+)"', frag)
        wanted = [t for t in times_for(day) if t in offered]
        log(f"  {date_str}: starttijden {offered or '-'}; relevant {wanted or '-'}")
        for t in wanted:
            frag = mp.update({"time": t})
            if mp.state.get("time") != t:   # site valt terug op eerste tijd als t niet kan
                continue
            for s in parse_meetandplay_slots(frag):
                if s["time"].startswith(t) and is_double_meetandplay(s):
                    found.append({"day": day, "start": t, "time": s["time"], "court": s["court"],
                                  "duration": s["duration"], "price": s["price"]})
    return found


# ---- Foys (Peakz) ---------------------------------------------------------
def check_foys(club: dict) -> list[dict]:
    base = "https://api.foys.io/court-booking/public/api/v1/locations/search"
    headers = {**UA, "Accept": "application/json",
               "X-FederationID": club["organisation_id"],
               "X-OrganisationId": club["organisation_id"]}
    found = []
    for day in candidate_days(club["days_ahead"]):
        qs = urllib.parse.urlencode([
            ("reservationTypeId", club["reservation_type_id"]),
            ("locationId", club["location_id"]),
            ("playingTimes[]", 60), ("playingTimes[]", 90), ("playingTimes[]", 120),
            ("date", f"{day.isoformat()}T00:00:00.000Z"),
        ])
        with urllib.request.urlopen(urllib.request.Request(f"{base}?{qs}", headers=headers),
                                    timeout=30) as r:
            locations = json.loads(r.read())
        n_courts = n_free = 0
        for loc in locations:
            for court in loc.get("inventoryItemsTimeSlots", []):
                ctype = (court.get("type") or court.get("inventoryItemType", {}).get("name") or "").lower()
                if "double" not in ctype or "indoor" not in ctype:
                    continue
                n_courts += 1
                for ts in court.get("timeSlots", []):
                    start = ts["startTime"][11:16]
                    if ts["startTime"][:10] != day.isoformat() or start not in times_for(day) \
                            or not ts.get("isAvailable"):
                        continue
                    n_free += 1
                    found.append({"day": day, "start": start,
                                  "time": f'{start} - {ts["endTime"][11:16]}',
                                  "court": court["name"], "duration": ts["duration"],
                                  "price": euro(ts["price"])})
        log(f"  {day:%d-%m-%Y}: {n_courts} dubbelbanen, {n_free} vrije slot(s) op relevante tijden")
    return found


# ---- Bookaball (Sportcentrum Kees) ----------------------------------------
def check_bookaball(club: dict) -> list[dict]:
    """Doorloopt de boekwizard als gast (club -> padel/dubbel/indoor) en vraagt per datum de
    starttijden op. Er wordt niets gereserveerd; de wizard houdt alleen sessiestatus bij."""
    base = club["base_url"]
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

    def call(method: str, path: str, body: dict | None = None):
        xsrf = next((urllib.parse.unquote(c.value) for c in cj if c.name == "XSRF-TOKEN"), "")
        headers = {**UA, "Accept": "application/json", "X-XSRF-TOKEN": xsrf,
                   "X-Requested-With": "XMLHttpRequest", "Referer": f"{base}/nl/bookings/create"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        with opener.open(urllib.request.Request(base + path, data=data, headers=headers, method=method),
                         timeout=30) as r:
            return json.loads(r.read() or b"null")

    opener.open(urllib.request.Request(f"{base}/nl/bookings/create", headers=UA), timeout=30).read()
    call("GET", "/api/bookings/reset")
    call("POST", "/api/bookings/create", {"step": "STEP_LOCATION", "location_id": club["location_id"]})
    call("POST", "/api/bookings/create", {"step": "STEP_SIZE", "sport_type": "padel",
                                          "court_size": "double", "court_count": 1, "court_type": "indoor"})
    found = []
    for day in candidate_days(club["days_ahead"]):
        n_free = 0
        for duration in (60, 90):
            times = call("POST", "/api/bookings/times", {"date": day.isoformat(), "duration": duration}) or []
            for t in times:
                if t.get("time") in times_for(day) and t.get("available") and not t.get("disabled"):
                    n_free += 1
                    end = (dt.datetime.combine(day, dt.time.fromisoformat(t["time"]))
                           + dt.timedelta(minutes=duration)).strftime("%H:%M")
                    found.append({"day": day, "start": t["time"], "time": f'{t["time"]} - {end}',
                                  "court": "Dubbelbaan indoor", "duration": duration,
                                  "price": euro(t.get("price", 0) / 100)})
        log(f"  {day:%d-%m-%Y}: {n_free} vrije slot(s) op relevante tijden")
    return found


# ---- BaanReserveren / i-Reservations (PadelClub Bussum) ---------------------
class NotConfigured(Exception):
    """Club heeft inloggegevens nodig die (nog) niet zijn ingesteld: overslaan, geen fout."""


def parse_baanreserveren(page: str, times: list[str]) -> list[dict]:
    """Vrije indoorbanen uit de reserveringsmatrix. Elke rij is 15 min; een vrij blok van 30 min
    staat als <td type="free"> in de rij van zijn begintijd. 60 min = blok op t en t+30, 90 min = t, t+30, t+60."""
    names = dict(re.findall(r'<th class="header-name r-(\d+)[^"]*">([^<]+)<', page))
    indoor = {r for r, info in re.findall(r'<th class="header-info r-(\d+)[^"]*">([^<]+)<', page)
              if "indoor" in info.lower()}
    free: set[tuple[str, str]] = set()          # (baan-id, begintijd van vrij half uur)
    for t, row in re.findall(r'<tr[^>]*data-time="(\d\d:\d\d)"[^>]*>(.*?)</tr>', page, re.S):
        for attrs in re.findall(r"<td([^>]*)>", row):
            a = dict(re.findall(r'([\w-]+)="([^"]*)"', attrs))
            r = re.search(r"\br-(\d+)", a.get("class", ""))
            if a.get("type") == "free" and r and r.group(1) in indoor:
                free.add((r.group(1), t))

    def plus(t: str, minutes: int) -> str:
        return (dt.datetime.strptime(t, "%H:%M") + dt.timedelta(minutes=minutes)).strftime("%H:%M")

    found = []
    for r in sorted(indoor):
        for t in times:
            for duration in (60, 90):
                if all((r, plus(t, m)) in free for m in range(0, duration, 30)):
                    found.append({"start": t, "time": f"{t} - {plus(t, duration)}", "court": names.get(r, f"Baan {r}").strip(),
                                  "duration": duration, "price": "prijs op site"})
    return found


def check_baanreserveren(club: dict) -> list[dict]:
    user, pwd = (os.environ.get(k, "") for k in club["env"])
    if not user or not pwd:
        raise NotConfigured(f"{' en '.join(club['env'])} niet ingesteld")
    base = club["base_url"]
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.open(urllib.request.Request(base + "/", headers=UA), timeout=30).read()
    data = urllib.parse.urlencode({"username": user, "password": pwd}).encode()
    with opener.open(urllib.request.Request(base + "/auth/login", data=data, headers={**UA, "Referer": base + "/"}),
                     timeout=30) as r:
        page = r.read().decode("utf-8", "replace")
    if "/auth/logout" not in page and "Uitloggen" not in page:
        raise RuntimeError("inloggen mislukt (klopt het wachtwoord in de GitHub-secrets?)")
    found = []
    for day in candidate_days(club["days_ahead"]):
        url = booking_url(club, day)
        with opener.open(urllib.request.Request(url, headers=UA), timeout=30) as r:
            if "reason=" in r.geturl():
                raise RuntimeError("sessie verlopen of niet ingelogd")
            page = r.read().decode("utf-8", "replace")
        slots = parse_baanreserveren(page, times_for(day))
        log(f"  {day:%d-%m-%Y}: {len(slots)} vrije slot(s) op relevante tijden"
            + ("" if 'data-time="' in page else " (geen baanoverzicht: buiten venster of gesloten)"))
        found += [{"day": day, **s} for s in slots]
    return found


PROVIDERS = {"meetandplay": check_meetandplay, "foys": check_foys, "bookaball": check_bookaball,
             "baanreserveren": check_baanreserveren}


def merge_durations(raw: list[dict], club: dict) -> list[dict]:
    """Zelfde baan + starttijd met verschillende duur samenvoegen tot één slot."""
    grouped: dict[tuple, list[dict]] = {}
    for s in raw:
        grouped.setdefault((s["day"], s["start"], s["court"]), []).append(s)
    out = []
    for (day, start, court), items in grouped.items():
        items.sort(key=lambda s: s["duration"])
        first = items[0]
        out.append({
            "club": club["name"], "club_key": club["key"], "club_short": club["short"],
            "date": day.strftime("%d-%m-%Y"), "iso": day.isoformat(),
            "weekday": weekday_name(day), "start": start,
            "time": first["time"], "court": court,
            "durations": "/".join(str(s["duration"]) for s in items) + " min",
            "price": first["price"] + (f' ({first["duration"]} min)' if len(items) > 1 else ""),
            "booking_url": booking_url(club, day),
        })
    return out


# ---- State, Slack en slots.json ------------------------------------------
def slot_key(s: dict) -> str:
    return f'{s["club_key"]} {s["date"]} {s["start"]} {s["court"]}'


def sort_key(s: dict):
    return (s["iso"], s["start"], s["club"], s["court"])


def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    if not isinstance(state.get("failures"), dict):   # oud formaat (één teller)
        state["failures"] = {}
    # Oud formaat (alleen De Geeren): "25-11-2026 21:00 Baan 60 minuten" -> "degeeren 25-11-2026 21:00 Baan"
    keys = {c["key"] for c in CLUBS}
    state["available"] = [
        k if k.split(" ", 1)[0] in keys else "degeeren " + re.sub(r" \d+ minuten$", "", k)
        for k in state.get("available", [])]
    return state


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def send_slack(text: str) -> None:
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        raise RuntimeError("SLACK_WEBHOOK_URL ontbreekt (zet hem in .env)")
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status != 200:
            raise RuntimeError(f"Slack gaf status {r.status}")


def send_ntfy(title: str, message: str, click: str | None = None,
              actions: list[dict] | None = None, priority: int = 4, tags: list[str] | None = None) -> bool:
    """Pushmelding via ntfy.sh naar het geheime topic in NTFY_TOPIC. Geeft False als niet ingesteld."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    body = {"topic": topic, "title": title, "message": message, "priority": priority,
            "tags": tags or ["tennis"]}
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions[:3]          # ntfy staat max. 3 knoppen toe
    data = json.dumps(body).encode()
    # ntfy.sh beperkt berichten per IP; GitHub-runners delen IP's, dus bij 429/5xx even wachten.
    for attempt, wait in enumerate([5, 15, 30, None]):
        try:
            req = urllib.request.Request("https://ntfy.sh/", data=data,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status == 200:
                    return True
                raise RuntimeError(f"ntfy gaf status {r.status}")
        except urllib.error.HTTPError as e:
            if wait is None or (e.code != 429 and e.code < 500):
                raise
            log(f"  ntfy gaf {e.code}, nieuwe poging over {wait}s")
            time.sleep(wait)
    return False


def ntfy_new_slots(slots: list[dict], send=None, title_prefix: str = "") -> None:
    slots = sorted(slots, key=sort_key)
    lines = [f'{s["weekday"][:2]} {nice_date(s["iso"])} {s["start"]} · {s["club"]} · {s["court"]}'
             for s in slots]
    clubs = sorted({s["club"] for s in slots})
    # één club en één dag: direct naar de boekpagina; anders naar de app met het overzicht
    same_page = len({s["booking_url"] for s in slots}) == 1
    click = slots[0]["booking_url"] if same_page else PWA_URL
    actions = []
    for s in slots:
        if all(a["url"] != s["booking_url"] for a in actions):
            actions.append({"action": "view", "label": f'Boek {s["club_short"]} {nice_date(s["iso"])}',
                            "url": s["booking_url"], "clear": True})
    actions = actions[:2] + [{"action": "view", "label": "Open app", "url": PWA_URL}]
    title = (f"Padelbaan vrij bij {clubs[0]}" if len(clubs) == 1 else "Padelbanen vrij") \
        + (f" ({len(slots)})" if len(slots) > 1 else "")
    (send or send_ntfy)(title_prefix + title, "\n".join(lines), click=click, actions=actions)


def nice_date(iso: str) -> str:
    d = dt.date.fromisoformat(iso)
    return f"{d.day} {NL_MONTHS[d.month - 1]}"


def format_message(slots: list[dict]) -> str:
    lines = [":tennis: *Padelbaan vrij!*"]
    for club in [c["name"] for c in CLUBS]:
        club_slots = sorted((s for s in slots if s["club"] == club), key=sort_key)
        if not club_slots:
            continue
        lines.append(f"*{club}*")
        for s in club_slots:
            lines.append(f'• {s["weekday"].capitalize()} {nice_date(s["iso"])} {s["time"]} '
                         f'({s["durations"]}) – {s["court"]} – {s["price"]} – <{s["booking_url"]}|boek>')
    lines.append(f"<{PWA_URL}|Open de padel-app>")
    return "\n".join(lines)


# ---- Herinneringen: wanneer gaat boeken open? -----------------------------
def opening_line(o: dict) -> str:
    times = times_for(o["day"])
    line = f'{o["club"]["name"]} · {weekday_name(o["day"])[:2]} {nice_date(o["day"].isoformat())}'
    if "rolling_days" in o["club"]["opens"] and len(times) > 1:
        line += f' (elke starttijd {o["club"]["opens"]["rolling_days"]} dagen vooraf: {", ".join(times)})'
    return line


def due_reminders(now: dt.datetime, sent: set[str]) -> list[dict]:
    """Herinneringen die deze run verstuurd moeten worden: vlak voor een opening, en
    één keer per dag een overzicht van wat er vandaag (en vannacht) opengaat."""
    keys = set(CONFIG["reminders"])
    out = []
    groups: dict[dt.datetime, list[dict]] = {}
    for o in openings(now - PRE_REMINDER[1], now + PRE_REMINDER[0], keys):
        groups.setdefault(o["at"], []).append(o)
    for at, items in sorted(groups.items()):
        key = f"pre {at:%Y-%m-%d %H:%M}"
        if key in sent:
            continue
        what = items[0]["club"]["name"] if len(items) == 1 else f"{len(items)} clubs"
        actions = []
        for o in items:
            if len(actions) < 2 and all(a["url"] != o["url"] for a in actions):
                actions.append({"action": "view", "label": f'Boek {o["club"]["short"]} {nice_date(o["day"].isoformat())}',
                                "url": o["url"]})
        out.append({"key": key, "slack": False, "priority": 4, "tags": ["alarm_clock"],
                    "title": f"Om {at:%H:%M} gaat boeken open bij {what}",
                    "message": "\n".join(opening_line(o) for o in items),
                    "click": items[0]["url"],
                    "actions": actions + [{"action": "view", "label": "Open app", "url": PWA_URL}]})
    day_key = f"day {now:%Y-%m-%d}"
    if now.hour in DIGEST_HOURS and day_key not in sent:
        until = dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(6))
        items = openings(now, until, keys)
        lines = [f'{o["at"]:%H:%M}{" (nacht)" if o["at"].date() > now.date() else ""} · {opening_line(o)}'
                 for o in items]
        out.append({"key": day_key, "slack": True, "priority": 3, "tags": ["calendar"],
                    "title": "Vandaag gaat boeken open", "message": "\n".join(lines),
                    "click": PWA_URL, "actions": [{"action": "view", "label": "Open app", "url": PWA_URL}],
                    "empty": not items})
    return out


def send_reminder(r: dict, title_prefix: str = "") -> None:
    if r.get("empty"):
        return                                   # niets dat vandaag opengaat: geen bericht
    send_ntfy(title_prefix + r["title"], r["message"], click=r["click"], actions=r["actions"],
              priority=r["priority"], tags=r["tags"])
    if r["slack"] and os.environ.get("SLACK_WEBHOOK_URL"):
        try:
            send_slack(f':alarm_clock: *{r["title"]}*\n' + "\n".join(f"• {l}" for l in r["message"].splitlines())
                       + f"\n<{PWA_URL}|Open de padel-app>")
        except Exception as e:
            log(f"Slack-herinnering mislukt: {e!r}")


def handle_reminders(state: dict, now: dt.datetime) -> None:
    sent = set(state.get("reminders_sent", []))
    for r in due_reminders(now, sent):
        try:
            send_reminder(r)
            sent.add(r["key"])
            log(f"Herinnering verstuurd: {r['key']}{' (niets vandaag)' if r.get('empty') else ''}")
        except Exception as e:                   # volgende run (nog binnen het venster) opnieuw
            log(f"Herinnering {r['key']} mislukt: {e!r}")
    yesterday = (now.date() - dt.timedelta(days=1)).isoformat()
    sent = sorted(k for k in sent if k.split(" ")[1] >= yesterday)
    if sent:
        state["reminders_sent"] = sent
    else:
        state.pop("reminders_sent", None)


def write_slots_file(slots: list[dict], failed: list[str]) -> None:
    """Schrijf docs/slots.json voor de PWA (alleen als de inhoud verandert)."""
    max_ahead = max(c["days_ahead"] for c in CLUBS)
    now = dt.datetime.now().replace(second=0, microsecond=0)
    out = {"pattern": CONFIG["pattern"], "dates": CONFIG["dates"], "errors": failed,
           "reminders": [{"key": c["key"], "club": c["name"], "on": c["key"] in CONFIG["reminders"]}
                         for c in ALL_CLUBS],
           "days": []}
    for day in candidate_days(max_ahead):
        is_open = {c["key"]: opening_time(c, day) <= now for c in ALL_CLUBS}
        links = [{"club": c["name"], "url": booking_url(c, day), "auto": True}
                 for c in CLUBS if day in candidate_days(c["days_ahead"])]
        links += [{"club": c["name"], "url": c["url"], "auto": False}
                  for c in LINK_ONLY_CLUBS if is_open[c["key"]]]
        out["days"].append({
            "date": day.strftime("%d-%m-%Y"), "iso": day.isoformat(),
            "weekday": weekday_name(day), "times": times_for(day),
            "slots": [{k: s[k] for k in ("club", "start", "time", "durations", "court", "price",
                                         "booking_url")}
                      for s in sorted(slots, key=sort_key) if s["iso"] == day.isoformat()],
            "links": links,
            # clubs waar deze avond nog niet boekbaar is, en wanneer dat wel kan
            "opens": [{"club": c["name"], "at": f"{opening_time(c, day):%Y-%m-%dT%H:%M}",
                       "auto": "provider" in c, "reminder": c["key"] in CONFIG["reminders"]}
                      for c in ALL_CLUBS if not is_open[c["key"]]],
        })
    text = json.dumps(out, indent=2, ensure_ascii=False) + "\n"
    if not SLOTS_FILE.exists() or SLOTS_FILE.read_text() != text:
        SLOTS_FILE.parent.mkdir(exist_ok=True)
        SLOTS_FILE.write_text(text)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="niet naar Slack sturen, niets opslaan")
    ap.add_argument("--test-slack", action="store_true", help="stuur een testbericht naar Slack")
    ap.add_argument("--test-ntfy", action="store_true", help="stuur een testpush via ntfy")
    ap.add_argument("--test-reminder", action="store_true",
                    help="stuur een voorbeeldherinnering voor de eerstvolgende opening")
    args = ap.parse_args()
    load_env()
    now = dt.datetime.now().replace(second=0, microsecond=0)

    if args.test_reminder:
        nxt = openings(now, now + dt.timedelta(days=3), set(CONFIG["reminders"]))
        if not nxt:
            log("Geen opening in de komende 3 dagen (staan de herinneringen uit?)")
            return 1
        # doe alsof het nu 10 minuten voor die opening is
        r = next(r for r in due_reminders(nxt[0]["at"] - dt.timedelta(minutes=10), set())
                 if r["key"].startswith("pre "))
        send_reminder(r, title_prefix="TEST · ")
        log(f"Testherinnering verstuurd: {r['title']}")
        return 0

    if args.test_slack:
        send_slack(":white_check_mark: Testbericht van de padelbaan-checker.")
        log("Testbericht verstuurd")
        return 0
    if args.test_ntfy:
        # Testpush in het echte formaat, met de banen die nu vrij zijn (zonder state aan te passen).
        if not os.environ.get("NTFY_TOPIC"):
            log("NTFY_TOPIC ontbreekt (zet hem in .env of als secret)")
            return 1
        current = []
        for club in CLUBS:
            try:
                current += merge_durations(PROVIDERS[club["provider"]](club), club)
            except Exception as e:
                log(f"  {club['name']}: FOUT {e!r}")
        if current:
            ntfy_new_slots(current, title_prefix="TEST · ")
        else:
            send_ntfy("TEST · Padel-checker werkt", "Er is nu geen geschikte baan vrij; zo komt een push binnen.",
                      click=PWA_URL, actions=[{"action": "view", "label": "Open app", "url": PWA_URL}],
                      tags=["white_check_mark"])
        log(f"Testpush verstuurd ({len(current)} vrije baan/banen)")
        return 0

    state = load_state()
    seen = set(state.get("available", []))
    slots: list[dict] = []
    failed: list[str] = []
    keep: set[str] = set()     # bekende vrije banen van clubs die nu faalden
    alerts: list[str] = []
    for club in CLUBS:
        log(f"{club['name']}:")
        try:
            club_slots = merge_durations(PROVIDERS[club["provider"]](club), club)
        except NotConfigured as e:
            log(f"  overgeslagen: {e}")
            continue
        except Exception as e:  # netwerk- of site-wijziging; andere clubs gaan gewoon door
            log(f"  FOUT: {e!r}")
            failed.append(club["name"])
            n = state["failures"].get(club["key"], 0) + 1
            state["failures"][club["key"]] = n
            if n == FAILURES_BEFORE_ALERT:
                alerts.append(f":warning: Check bij {club['name']} faalt al {n}x op rij: `{e!r}`")
            keep |= {k for k in seen if k.startswith(club["key"] + " ")}
            continue
        state["failures"].pop(club["key"], None)
        slots.extend(club_slots)

    current = {slot_key(s): s for s in slots}
    new_keys = set(current) - seen
    new = [current[k] for k in new_keys]
    log(f"Totaal {len(current)} geschikte baan/banen vrij, waarvan {len(new)} nieuw")
    for s in sorted(slots, key=sort_key):
        log(f"  {s['club']}: {s['weekday']} {s['date']} {s['time']} {s['court']} "
            f"({s['durations']}, {s['price']}){'  [NIEUW]' if slot_key(s) in new_keys else ''}")

    if args.dry_run:
        print("\n--- Openingen komende 48 uur (herinneringen aan: "
              + ", ".join(CONFIG["reminders"]) + ") ---")
        for o in openings(now, now + dt.timedelta(hours=48), {c["key"] for c in ALL_CLUBS}):
            print(f'{o["at"]:%a %d-%m %H:%M}  {opening_line(o)}')
        for r in due_reminders(now, set(state.get("reminders_sent", []))):
            print("\n--- Herinnering nu (niet verstuurd) ---\n"
                  + json.dumps({k: r[k] for k in ("title", "message", "click")}, indent=1, ensure_ascii=False))
        if new:
            print("\n--- Slack-bericht (niet verstuurd) ---\n" + format_message(new))
            ntfy_new_slots(new, send=lambda title, message, **kw: print(
                "\n--- Push (niet verstuurd) ---\n"
                + json.dumps({"title": title, "message": message, **kw}, indent=1, ensure_ascii=False)))
        for a in alerts:
            print(a)
        return 0

    write_slots_file(slots, failed)
    handle_reminders(state, now)
    # Push: nieuwe banen + banen waarvan de push eerder mislukte (als ze nog vrij zijn).
    pending = [k for k in state.get("push_pending", []) if k in current and k not in new_keys]
    to_push = new + [current[k] for k in pending]
    if to_push and os.environ.get("NTFY_TOPIC"):
        try:
            ntfy_new_slots(to_push)
            log(f"Pushmelding (ntfy) verstuurd ({len(to_push)} baan/banen)")
            state.pop("push_pending", None)
        except Exception as e:  # een mislukte push mag de Slack-melding niet tegenhouden
            log(f"Pushmelding mislukt, volgende run opnieuw: {e!r}")
            state["push_pending"] = sorted(slot_key(s) for s in to_push)
    elif not to_push:
        state.pop("push_pending", None)
    if new:
        send_slack(format_message(new))
        log("Slack-melding verstuurd")
    for a in alerts:
        try:
            send_slack(a)
        except Exception as e:
            log(f"Slack-waarschuwing mislukt: {e!r}")
        try:
            send_ntfy("Padel-checker: probleem", a.replace(":warning: ", "").replace("`", ""),
                      priority=3, tags=["warning"])
        except Exception as e:
            log(f"Push-waarschuwing mislukt: {e!r}")
    # Onthoud wat nu vrij is; een baan die weer bezet raakt en later vrijkomt wordt opnieuw gemeld.
    state["available"] = sorted(set(current) | keep)
    state.pop("last_run", None)
    save_state(state)
    return 1 if len(failed) == len(CLUBS) else 0


if __name__ == "__main__":
    sys.exit(main())
