#!/usr/bin/env python3
"""
sports_ci.py — CI-friendly sports schedule scraper (GitHub Actions / headless).

Replaces SofaScore (blocked on datacenter IPs) with ESPN's public APIs:
  • Group 1  Football → ESPN Soccer scoreboard API   (no key)
  • Group 4  Tennis   → ESPN Tennis scoreboard API   (no key, ATP + WTA)

No external API keys required — everything runs on ESPN public endpoints
and public scraping (UFC, F1, WEC, GT World Challenge).

Usage (normally called via run_ci.py, not directly):
    python sports_ci.py [YYYY-MM-DD]
"""

import asyncio
import base64
import json
import logging
import sys
import webbrowser
from datetime import datetime, date, timezone, timedelta
from pathlib import Path
from typing import TypedDict
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# America/Santiago handles both CLT (UTC-4, winter) and CLST (UTC-3, summer)
# automatically — never hardcode the offset.
CLT = ZoneInfo("America/Santiago")
LOG = logging.getLogger("sports_ci")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "es-CL,es;q=0.9,en;q=0.8",
}

# ESPN's public site.api.espn.com started 403-ing every request once the
# 7-day x multi-group fetch pushed concurrent hits past ~250 in one burst.
# Cap simultaneous ESPN requests across the whole run and look more like a
# real browser tab (Referer/Origin) to stay under whatever triggered it.
ESPN_SEMAPHORE = asyncio.Semaphore(6)
ESPN_HEADERS = {
    **HEADERS,
    "Referer": "https://www.espn.com/",
    "Origin": "https://www.espn.com",
    "Accept": "application/json, text/plain, */*",
    # Akamai (ESPN's WAF) blocks requests missing Chrome's Client Hints /
    # Fetch Metadata headers — this, not request volume, caused the Aug 2026
    # mass-403 incident. A real browser sends these automatically; httpx doesn't.
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-site",
}

# ── ESPN Soccer API (Group 1) ─────────────────────────────────────────────────
# Same public API family as NBA/NFL/MLB (Group 2). No key required.
# slug → (display name, Chilean platform)
ESPN_SOCCER_LEAGUES: dict[str, tuple[str, str]] = {
    "uefa.champions":        ("UEFA Champions League",      "ESPN / Disney+"),
    "uefa.europa":           ("UEFA Europa League",         "ESPN / Disney+"),
    "eng.1":                 ("Premier League",             "ESPN / Disney+"),
    "ita.1":                 ("Serie A Italia",             "ESPN / Disney+"),
    "ger.1":                 ("Bundesliga",                 "ESPN / Disney+"),
    "esp.1":                 ("La Liga",                    "ESPN / Disney+"),
    "fra.1":                 ("Ligue 1",                    "ESPN / Disney+"),
    "conmebol.libertadores": ("Copa Libertadores",          "Disney+ Premium"),
    "conmebol.sudamericana": ("Copa Sudamericana",          "Disney+ Premium / DirecTV Sports"),
    "bra.1":                 ("Brasileirao Betano",         "KICK.com"),
    "arg.1":                 ("Liga Profesional Argentina", "ESPN / Disney+"),
    "chi.1":                 ("Liga de Primera Chile",      "CDF"),
    # Domestic & continental cups
    "eng.fa":                ("FA Cup",                     "ESPN / Disney+"),
    "eng.league_cup":        ("Carabao Cup",                "ESPN / Disney+"),
    "ita.coppa_italia":      ("Coppa Italia",                "DirecTV Sports"),
    "esp.copa_del_rey":      ("Copa del Rey",                "DirecTV Sports"),
    "fra.coupe_de_france":   ("Copa de Francia",             "DirecTV Sports"),
    "ger.dfb_pokal":         ("DFB-Pokal",                   "DirecTV Sports"),
    "uefa.europa.conf":      ("UEFA Conference League",      "ESPN / Disney+"),
    "bra.copa_do_brazil":    ("Copa do Brasil",              "DirecTV Sports / KICK.com"),
    "chi.copa_chi":          ("Copa Chile",                  "TNT Sports / HBO Max"),
    # National teams
    "fifa.friendly":           ("Amistoso Internacional",     "ESPN / Disney+"),
    "conmebol.qualifier":      ("Eliminatorias CONMEBOL",     "ESPN / Disney+"),
    "concacaf.nations.league": ("CONCACAF Nations League",    "ESPN / Disney+"),
    "uefa.nations":            ("UEFA Nations League",        "ESPN / Disney+"),
    "copa.america":            ("Copa América",               "ESPN / Disney+"),
    "fifa.world":              ("Copa del Mundo FIFA",        "DSports"),
}

# ── ESPN Rugby API (international men's competitions only) ───────────────────
# ESPN's rugby scoreboard uses numeric league IDs instead of slugs.
ESPN_RUGBY_LEAGUES: dict[str, tuple[str, str]] = {
    "164205": ("Rugby World Cup",             "ESPN / Disney+"),
    "180659": ("Six Nations",                 "ESPN / Disney+"),
    "244293": ("Rugby Championship",          "ESPN / Disney+"),
    "17567":  ("Nations Championship",        "ESPN / Disney+"),
    "289234": ("Test Match Internacional",    "ESPN / Disney+"),
}


# ── ESPN Tennis API (Group 4) ─────────────────────────────────────────────────
# Same public API family as football (Group 1) and US sports (Group 2). No key.
ESPN_TENNIS_BASE = "https://site.api.espn.com/apis/site/v2/sports/tennis"

# ── Broadcaster maps ──────────────────────────────────────────────────────────
BROADCASTER_MAP = {
    "NFL":               "ESPN / Disney+",
    "NBA":               "ESPN / Disney+",   # fallback — overridden per game
    "MLB":               "ESPN / Disney+",   # fallback — overridden per game
    "UFC":               "Paramount+",
    "F1":                "ESPN / Disney+ Premium",
    "WEC":               "YouTube (FIA WEC oficial)",
    "GT World Challenge": "YouTube (SRO Motorsports oficial)",
    "ATP":               "ESPN / Disney+",
    "WTA":               "ESPN / Disney+",
}

# Maps US broadcast network names (from ESPN API) to Chilean platforms.
# Warner Bros. Discovery holds NBA/LatAm rights for NBC/Peacock games.
ESPN_NETWORK_TO_CHILE: dict[str, str] = {
    # Disney / ESPN group
    "ESPN":        "ESPN / Disney+",
    "ESPN2":       "ESPN / Disney+",
    "ESPNU":       "ESPN / Disney+",
    "ABC":         "ESPN / Disney+",
    # Warner / TNT group  (NBC & Peacock → WBD holds LatAm NBA deal — NBA only,
    # see SPORTS_WITH_FULL_ESPN_LATAM_DEAL below; those sports' ESPN/Disney+
    # deal covers every US network, so this group must not apply to them)
    "NBC":         "TNT Sports / HBO Max",
    "Peacock":     "TNT Sports / HBO Max",
    "TNT":         "TNT Sports / HBO Max",
    "TBS":         "TNT Sports / HBO Max",
    "truTV":       "TNT Sports / HBO Max",
    # Amazon
    "Prime Video": "Amazon Prime Video",
    "Amazon":      "Amazon Prime Video",
    # NFL-specific national nets → ESPN LatAm carries them
    "CBS":         "ESPN / Disney+",
    "FOX":         "ESPN / Disney+",
    "FS1":         "ESPN / Disney+",
    "NFL Network": "ESPN / Disney+",
    # MLB national nets
    "MLB Network": "ESPN / Disney+",
    "MLB.TV":      "MLB.TV",
}

# The WBD/TNT Sports group above is an NBA-only LatAm deal. ESPN/Disney+ holds
# the ENTIRE LatAm package for these other sports regardless of which US
# network airs a given game — confirmed via ESPN Press Room LatAm for both:
#   NFL: SNF, MNF, RedZone, Super Bowl
#   MLB: regular season, All-Star Game, Postseason, World Series (2026-2028 deal)
WBD_TNT_NETWORKS = {"NBC", "Peacock", "TNT", "TBS", "truTV"}
SPORTS_WITH_FULL_ESPN_LATAM_DEAL = {"NFL", "MLB"}

CATEGORY_COLORS = {
    "soccer":    "#00b4d8",
    "us-sports": "#f77f00",
    "motor":     "#e63946",
    "rugby":     "#2d6a4f",
    "other":     "#9b5de5",
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class Event(TypedDict):
    competition: str
    category: str          # soccer | us-sports | motor | other
    home_team: str
    away_team: str
    time_clt: str          # "HH:MM"
    platform: str
    round: str


def _platform(competition: str) -> str:
    for key, val in BROADCASTER_MAP.items():
        if key.lower() in competition.lower():
            return val
    return "—"


def _utc_to_clt(ts: int) -> str:
    """Unix timestamp → 'HH:MM' in CLT."""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(CLT)
    return dt.strftime("%H:%M")


def _iso_to_clt(iso: str) -> str:
    """ISO-8601 string → 'HH:MM' in CLT. Falls back to '??:??'."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(CLT)
        return dt.strftime("%H:%M")
    except Exception:
        return "??:??"


def _iso_to_clt_date(iso: str) -> str:
    """ISO-8601 string → 'YYYY-MM-DD' in CLT. Falls back to ''."""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(CLT)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# GROUP 1 — Fútbol Europeo & Sudamericano  (ESPN Soccer public API)
# ---------------------------------------------------------------------------

SLUGS_FIXED_PLATFORM = {"fifa.world"}  # Chilean rights differ from US; skip network override

async def _espn_soccer(
    slug: str,
    display_name: str,
    platform: str,
    date_compact: str,
    client: httpx.AsyncClient,
) -> tuple[list[Event], str | None]:
    """Fetch one league's fixtures from ESPN's public soccer scoreboard API."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
    try:
        async with ESPN_SEMAPHORE:
            r = await client.get(url, params={"dates": date_compact}, headers=ESPN_HEADERS)
        # ESPN returns 400/404 for leagues with no coverage — treat as empty, not error
        if r.status_code in (400, 404):
            return [], None
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        LOG.error("ESPN soccer %s error: %s", slug, exc)
        return [], f"{display_name} (ESPN soccer): {exc}"

    events: list[Event] = []
    for game in data.get("events", []):
        date_iso = game.get("date", "")
        time_clt = _iso_to_clt(date_iso)
        status   = game.get("status", {}).get("type", {}).get("description", "")

        # Extract home/away from the competitors array (more reliable than splitting name)
        home_t = away_t = ""
        us_networks: list[str] = []
        for comp in game.get("competitions", []):
            for competitor in comp.get("competitors", []):
                team_name = competitor.get("team", {}).get("displayName", "")
                if competitor.get("homeAway") == "home":
                    home_t = team_name
                elif competitor.get("homeAway") == "away":
                    away_t = team_name
            for bc in comp.get("broadcasts", []):
                us_networks.extend(bc.get("names", []))

        # Resolve US broadcast network → Chilean platform.
        # Slugs in SLUGS_FIXED_PLATFORM have local rights that differ from the US
        # broadcast network, so we skip the override and keep the dict value.
        resolved_platform = platform
        if slug not in SLUGS_FIXED_PLATFORM:
            for net in us_networks:
                mapped = ESPN_NETWORK_TO_CHILE.get(net)
                if mapped:
                    resolved_platform = mapped
                    break

        # Round info lives inside league node
        round_info = (
            game.get("season", {}).get("slug", "")
            or status
        )

        events.append(Event(
            competition=display_name,
            category="soccer",
            home_team=home_t or "TBD",
            away_team=away_t or "TBD",
            time_clt=time_clt,
            platform=resolved_platform,
            round=round_info,
        ))

    return events, None


async def fetch_group1(date_str: str, client: httpx.AsyncClient) -> tuple[list[Event], list[str]]:
    """Fetch football fixtures from ESPN's public soccer API for all configured leagues."""
    date_compact = date_str.replace("-", "")
    tasks = [
        _espn_soccer(slug, name, platform, date_compact, client)
        for slug, (name, platform) in ESPN_SOCCER_LEAGUES.items()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=False)

    all_events: list[Event] = []
    errors: list[str] = []
    for evs, err in results:
        all_events.extend(evs)
        if err:
            errors.append(err)

    return all_events, errors


# ---------------------------------------------------------------------------
# GROUP 2 — Deportes USA  (ESPN + UFC)
# ---------------------------------------------------------------------------

async def _espn_sport(
    sport_key: str,
    url: str,
    competition: str,
    client: httpx.AsyncClient,
) -> tuple[list[Event], str | None]:
    """Generic ESPN scoreboard fetcher."""
    events: list[Event] = []
    try:
        async with ESPN_SEMAPHORE:
            r = await client.get(url, headers=ESPN_HEADERS)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        LOG.error("ESPN %s error: %s", sport_key, exc)
        return events, f"{competition} (ESPN): {exc}"

    for game in data.get("events", []):
        name = game.get("name", "")
        if " at " in name:
            away_t, home_t = name.split(" at ", 1)
        elif " vs " in name:
            away_t, home_t = name.split(" vs ", 1)
        else:
            away_t, home_t = name, ""

        date_iso = game.get("date", "")
        time_clt = _iso_to_clt(date_iso)
        status = game.get("status", {}).get("type", {}).get("description", "")

        # Extract US broadcast network(s) and resolve to Chilean platform
        us_networks: list[str] = []
        for comp in game.get("competitions", []):
            for bc in comp.get("broadcasts", []):
                us_networks.extend(bc.get("names", []))

        platform = _platform(competition)   # default fallback
        for net in us_networks:
            if sport_key in SPORTS_WITH_FULL_ESPN_LATAM_DEAL and net in WBD_TNT_NETWORKS:
                continue  # WBD/TNT Sports NBA deal doesn't apply to these sports
            mapped = ESPN_NETWORK_TO_CHILE.get(net)
            if mapped:
                platform = mapped
                break   # use the first recognised network

        # Annotate with US network for transparency
        if us_networks:
            known = [n for n in us_networks if n in ESPN_NETWORK_TO_CHILE]
            if known:
                platform = f"{platform} · {'/'.join(known)} US"

        events.append(Event(
            competition=competition,
            category="us-sports",
            home_team=home_t.strip(),
            away_team=away_t.strip(),
            time_clt=time_clt,
            platform=platform,
            round=status,
        ))

    return events, None


async def _fetch_ufc(target_date: datetime.date, client: httpx.AsyncClient) -> tuple[list[Event], str | None]:
    """Fetch UFC fight card from ESPN's public MMA scoreboard API.
    Works from any IP (no geo-redirect, no bot protection)."""
    url = "https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard"
    try:
        async with ESPN_SEMAPHORE:
            r = await client.get(url, params={"dates": target_date.strftime("%Y%m%d")}, headers=ESPN_HEADERS)
        if r.status_code in (400, 404):
            return [], None
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        LOG.error("UFC ESPN error: %s", exc)
        return [], f"UFC (ESPN): {exc}"

    events: list[Event] = []

    for ev in data.get("events", []):
        fights = ev.get("competitions", [])
        if not fights:
            continue

        # Infer card section from start time: latest time = main card, earlier = prelims.
        times = sorted(set(f.get("date", "") for f in fights if f.get("date")))
        if len(times) == 1:
            section_map = {times[0]: "Cartelera Estelar"}
        elif len(times) == 2:
            section_map = {times[0]: "Prelims", times[1]: "Cartelera Estelar"}
        else:
            section_map = {times[0]: "Early Prelims", times[-1]: "Cartelera Estelar"}
            for t in times[1:-1]:
                section_map[t] = "Prelims"

        for fight in fights:
            competitors = sorted(fight.get("competitors", []), key=lambda x: x.get("order", 0))
            fighter1 = competitors[0].get("athlete", {}).get("displayName", "TBD") if len(competitors) > 0 else "TBD"
            fighter2 = competitors[1].get("athlete", {}).get("displayName", "TBD") if len(competitors) > 1 else "TBD"
            weight   = fight.get("type", {}).get("abbreviation", "")
            fight_dt = fight.get("date", "")
            section  = section_map.get(fight_dt, "UFC")

            events.append(Event(
                competition="UFC",
                category="us-sports",
                home_team=fighter1,
                away_team=fighter2,
                time_clt=_iso_to_clt(fight_dt),
                platform=_platform("UFC"),
                round=f"{section} · {weight}" if weight else section,
            ))

    return events, None


async def fetch_group2(date_str: str, client: httpx.AsyncClient) -> tuple[list[Event], list[str]]:
    date_compact = date_str.replace("-", "")
    target_date  = datetime.strptime(date_str, "%Y-%m-%d").date()

    nfl_url = f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={date_compact}"
    nba_url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_compact}"
    mlb_url = f"https://site.api.espn.com/apis/site/v2/sports/baseball/mlb/scoreboard?dates={date_compact}"

    results = await asyncio.gather(
        _espn_sport("NFL", nfl_url, "NFL", client),
        _espn_sport("NBA", nba_url, "NBA", client),
        _espn_sport("MLB", mlb_url, "MLB", client),
        _fetch_ufc(target_date, client),
        return_exceptions=False,
    )

    all_events: list[Event] = []
    errors: list[str] = []
    for evs, err in results:
        all_events.extend(evs)
        if err:
            errors.append(err)

    return all_events, errors


# ---------------------------------------------------------------------------
# GROUP 3 — Motor (F1 / WEC / GT World Challenge)
# ---------------------------------------------------------------------------

# Jolpica sits behind Cloudflare, which answers our browser-style HEADERS with a bot
# challenge (403). It accepts a script that identifies itself honestly.
JOLPICA_HEADERS = {"User-Agent": "sports-chile-schedule/1.0"}
# One request per season, shared by all seven days of the window (Jolpica is rate limited).
_f1_requests: dict[int, asyncio.Future] = {}


async def _fetch_f1(year: int, target_date: datetime.date, client: httpx.AsyncClient) -> tuple[list[Event], str | None]:
    # Jolpica is the community-maintained Ergast successor
    url = f"https://api.jolpi.ca/ergast/f1/{year}.json"
    events: list[Event] = []
    try:
        if year not in _f1_requests:
            _f1_requests[year] = asyncio.ensure_future(client.get(url, headers=JOLPICA_HEADERS))
        r = await _f1_requests[year]
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        LOG.error("F1 Jolpica error: %s", exc)
        return events, f"F1 (Jolpica): {exc}"

    # Each session key in the Jolpica response → Spanish display label.
    # SprintQualifying (pre-2023 name) and SprintShootout (2023+ name) are both included.
    SESSION_KEYS: list[tuple[str, str]] = [
        ("FirstPractice",    "Práctica 1"),
        ("SecondPractice",   "Práctica 2"),
        ("ThirdPractice",    "Práctica 3"),
        ("SprintShootout",   "Sprint Clasificación"),
        ("SprintQualifying", "Sprint Clasificación"),
        ("Sprint",           "Sprint"),
        ("Qualifying",       "Clasificación"),
        # Main race is handled separately below
    ]

    def _session_time(date_s: str, time_s: str) -> str:
        """Convert Jolpica date + time strings to CLT 'HH:MM'."""
        if not time_s:
            return "TBD"
        try:
            dt = datetime.strptime(
                f"{date_s}T{time_s.rstrip('Z')}+00:00", "%Y-%m-%dT%H:%M:%S%z"
            )
            return dt.astimezone(CLT).strftime("%H:%M")
        except ValueError:
            return "TBD"

    races = data.get("MRData", {}).get("RaceTable", {}).get("Races", [])
    for race in races:
        round_num = race.get("round", "")
        race_name = race.get("raceName", "Gran Premio")
        circuit   = race.get("Circuit", {}).get("circuitName", "")

        # Build the full list of (session_date, session_time_str, label)
        sessions: list[tuple[str, str, str]] = []
        for key, label in SESSION_KEYS:
            s = race.get(key)
            if s:
                sessions.append((s.get("date", ""), s.get("time", ""), label))
        # Main race
        sessions.append((race.get("date", ""), race.get("time", ""), "Carrera"))

        for s_date, s_time, label in sessions:
            if not s_date:
                continue
            try:
                session_date = datetime.strptime(s_date, "%Y-%m-%d").date()
            except ValueError:
                continue
            if session_date != target_date:
                continue  # only show sessions that actually fall on the target day

            events.append(Event(
                competition="F1",
                category="motor",
                home_team=race_name,
                away_team="",
                time_clt=_session_time(s_date, s_time),
                platform=_platform("F1"),
                round=f"Ronda {round_num} — {label} · {circuit}",
            ))

    return events, None


# 3-letter uppercase month abbreviations used by the GT World Challenge sites
_GT_MONTH_ABBR = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

# Umbrella calendar covering all four series (Europe, America, Asia, Australia).
_GT_CALENDAR_URL = "https://www.gt-world-challenge.com/calendar"
# The calendar also lists non-racing dates (e.g. "AWARDS Banquet", "End of Year Gala").
_GT_NON_RACE_WORDS = ("banquet", "gala", "award")
# Timetable rows that aren't racing sessions: fan activities and race-progress markers
# (e.g. "Main Race after 1h 30").
_GT_NON_SESSION_WORDS = ("autograph", "fan experience", "parade", "grid walk", "pit walk", " after ")

_MONTHS_EN = {
    m: i for i, m in enumerate(
        ("january", "february", "march", "april", "may", "june", "july",
         "august", "september", "october", "november", "december"), 1)
}


def _session_label_es(label: str) -> str:
    """Translate the common leading session words to Spanish (F1/WEC/GT share this)."""
    import re as _re
    label = _re.sub(r"^(Free )?Practice", "Práctica", label)
    label = _re.sub(r"^Official Practice", "Práctica oficial", label)
    label = _re.sub(r"^Night Practice", "Práctica nocturna", label)
    label = _re.sub(r"^Pre-Qualifying", "Pre-clasificación", label)
    label = _re.sub(r"^Qualifying", "Clasificación", label)
    label = _re.sub(r"^Main Race", "Carrera principal", label)
    label = _re.sub(r"^Race", "Carrera", label)
    return label


def _hhmm_to_minutes(text: str) -> int | None:
    """'08:30' or '03:25 pm' → minutes since midnight (None if no time found)."""
    import re as _re
    m = _re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)?", text, _re.I)
    if not m:
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    return hour * 60 + minute


def _parse_gt_timetable(soup, event_start: date) -> list[tuple[datetime, str]]:
    """
    Parse an event page's timetable tables into [(utc_datetime, session_name)].

    Each table has a day caption without a year ("Friday, 30 October") and rows of
    session | local time | GMT. The circuit's UTC offset is derived from the
    local-vs-GMT difference, so a session that crosses midnight in GMT still lands
    on the right UTC date.
    """
    import re as _re
    sessions: list[tuple[datetime, str]] = []
    for table in soup.select("table.timetable__table"):
        caption = table.select_one("caption")
        m = _re.search(r"(\d{1,2})\s+([A-Za-z]+)", caption.get_text(" ", strip=True)) if caption else None
        month = _MONTHS_EN.get(m.group(2).lower()) if m else None
        if not month:
            continue
        # The caption has no year; a Dec → Jan event rolls into the next one.
        year = event_start.year + (1 if month < event_start.month else 0)
        try:
            day = datetime(year, month, int(m.group(1)))
        except ValueError:
            continue

        for tr in table.select("tbody tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(cells) < 3:
                continue
            local, gmt = _hhmm_to_minutes(cells[1]), _hhmm_to_minutes(cells[2])
            if local is None or gmt is None:
                continue
            offset = (local - gmt) % 1440           # circuit's UTC offset in minutes
            if offset > 720:
                offset -= 1440
            utc = (day + timedelta(minutes=local - offset)).replace(tzinfo=timezone.utc)
            sessions.append((utc, cells[0]))
    return sessions


async def _fetch_gt_world_challenge(
    target_date: datetime.date, client: httpx.AsyncClient
) -> tuple[list[Event], str | None]:
    """
    All GT World Challenge rounds (Europe, America, Asia, Australia) from the
    umbrella site's season calendar. For each race weekend near target_date the
    event page's timetable gives per-session rows in CLT; weekends without a
    published timetable fall back to a single "TBD" row.
    """
    events: list[Event] = []
    year = target_date.year
    try:
        r = await client.get(_GT_CALENDAR_URL, headers=HEADERS, follow_redirects=True)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")

        # The page shows the current season by default; switch if the target year differs.
        selected = soup.select_one("select#filter_season_id option[selected]")
        if selected and selected.get_text(strip=True) != str(year):
            wanted = next(
                (o for o in soup.select("select#filter_season_id option")
                 if o.get_text(strip=True) == str(year)),
                None,
            )
            if wanted is None:
                return events, None  # that season isn't published yet
            r = await client.get(
                _GT_CALENDAR_URL, params={"filter_season_id": wanted["value"]},
                headers=HEADERS, follow_redirects=True,
            )
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "lxml")
    except Exception as exc:
        LOG.error("GT World Challenge scrape error: %s", exc)
        return events, f"GT World Challenge: {exc}"

    def _parse_gt_date(container) -> date | None:
        day_el   = container.select_one(".calendar__date-number")
        month_el = container.select_one(".calendar__date-month")
        year_el  = container.select_one(".calendar__date-year")
        if not (day_el and month_el and year_el):
            return None
        try:
            day   = int(day_el.get_text(strip=True))
            month = _GT_MONTH_ABBR.get(month_el.get_text(strip=True).upper(), 0)
            year  = int(year_el.get_text(strip=True))
            return datetime(year, month, day).date() if month else None
        except (ValueError, TypeError):
            return None

    # Race weekends near target_date. Sessions carry the circuit's local clock, so one on
    # the first/last local day can fall on the neighbouring date in Chile → widen by a day.
    weekends: list[dict] = []
    for item in soup.select("li.calendar__list-item"):
        start_el = item.select_one("div.calendar__date-start")
        end_el   = item.select_one("div.calendar__date-end")
        if not start_el:
            continue
        start = _parse_gt_date(start_el)
        end   = _parse_gt_date(end_el) if end_el else start
        if not start:
            continue
        end = end or start
        if not (start - timedelta(days=1) <= target_date <= end + timedelta(days=1)):
            continue

        def _text(selector: str) -> str:
            el = item.select_one(selector)
            return el.get_text(strip=True) if el else ""

        circuit = _text("h3.calendar__race-header") or "GT World Challenge"
        if any(w in circuit.lower() for w in _GT_NON_RACE_WORDS):
            continue

        series_text = _text(".calendar__race-text")              # Europe adds "Endurance Cup" / "Sprint Cup"
        link = item.select_one("a.calendar__footer-list-link")
        weekends.append({
            "start": start,
            "end": end,
            "circuit": circuit,
            "continent": _text(".calendar__continent-tag"),      # Europe / America / Asia / Australia
            "country": _text(".calendar__race-subheading-text").replace("United States of America", "USA"),
            "cup": next((c for c in ("Endurance Cup", "Sprint Cup") if c in series_text), ""),
            "url": link["href"] if link else "",
        })

    async def _fetch_sessions(w: dict) -> list[tuple[datetime, str]]:
        """Session list from the event page; [] if unavailable or not published yet."""
        if not w["url"]:
            return []
        try:
            r2 = await client.get(w["url"], headers=HEADERS, follow_redirects=True)
            r2.raise_for_status()
            return _parse_gt_timetable(BeautifulSoup(r2.text, "lxml"), w["start"])
        except Exception as exc:
            LOG.warning("GT event page %s: %s", w["url"], exc)
            return []

    all_sessions = await asyncio.gather(*[_fetch_sessions(w) for w in weekends])

    for w, sessions in zip(weekends, all_sessions):
        competition = f"GT World Challenge {w['continent']}".strip()
        if sessions:
            for utc_dt, s_name in sessions:
                if utc_dt.astimezone(CLT).date() != target_date:
                    continue
                if any(word in f" {s_name.lower()} " for word in _GT_NON_SESSION_WORDS):
                    continue
                events.append(Event(
                    competition=competition,
                    category="motor",
                    home_team=w["circuit"],
                    away_team="",
                    time_clt=utc_dt.astimezone(CLT).strftime("%H:%M"),
                    platform=_platform("GT World Challenge"),
                    round=" · ".join(p for p in (_session_label_es(s_name), w["cup"]) if p),
                ))
        elif w["start"] <= target_date <= w["end"]:
            # No timetable published yet → one TBD row for the race weekend.
            date_range = (
                f"{w['start'].strftime('%d %b')}–{w['end'].strftime('%d %b %Y')}"
                if w["end"] != w["start"] else w["start"].strftime("%d %b %Y")
            )
            events.append(Event(
                competition=competition,
                category="motor",
                home_team=w["circuit"],
                away_team="",
                time_clt="TBD",
                platform=_platform("GT World Challenge"),
                round=" · ".join(p for p in (w["cup"], w["country"], date_range) if p),
            ))

    return events, None


def _wec_session_label(sub_event_name: str) -> str:
    """'Qualifying - HYPERCAR - 6 Hours of Monza' → 'Clasificación - HYPERCAR'."""
    # Sub-event names end with " - <race name>"; drop that suffix.
    return _session_label_es(sub_event_name.rpartition(" - ")[0] or sub_event_name)


async def _fetch_wec(
    target_date: datetime.date, client: httpx.AsyncClient
) -> tuple[list[Event], str | None]:
    """
    1. Scrape fiawec.com homepage for /en/race/...-{year} links.
    2. Fetch each race page in parallel and parse its JSON-LD.
    3. Emit one row per session (practice, qualifying, race...) whose start time,
       converted to CLT, falls on target_date. Pages without a published session
       list fall back to a single "TBD" row for the race weekend.
    """
    import json as _json
    import re as _re
    events: list[Event] = []
    year = target_date.year

    try:
        r = await client.get("https://www.fiawec.com", headers=HEADERS, follow_redirects=True)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
    except Exception as exc:
        LOG.error("WEC homepage error: %s", exc)
        return events, f"WEC: {exc}"

    race_links = list(dict.fromkeys(
        f"https://www.fiawec.com{a['href']}"
        for a in soup.find_all("a", href=True)
        if _re.search(rf"/en/race/[^\"']+{year}", a["href"])
    ))
    if not race_links:
        return events, None

    async def _fetch_race_page(url: str) -> tuple[str, str]:
        try:
            r2 = await client.get(url, headers=HEADERS, follow_redirects=True)
            return url, r2.text if r2.status_code == 200 else ""
        except Exception:
            return url, ""

    pages = await asyncio.gather(*[_fetch_race_page(u) for u in race_links])

    for url, html in pages:
        if not html:
            continue
        soup2 = BeautifulSoup(html, "lxml")
        for script in soup2.find_all("script", type="application/ld+json"):
            try:
                ld = _json.loads(script.string or "")
            except Exception:
                continue
            if not isinstance(ld, dict):
                continue
            start_raw = ld.get("startDate", "")
            end_raw   = ld.get("endDate",   "")
            if not start_raw:
                continue
            try:
                start = datetime.fromisoformat(start_raw).date()
                end   = datetime.fromisoformat(end_raw).date() if end_raw else start
            except ValueError:
                continue

            name = ld.get("name") or soup2.select_one("h1, h2")
            if hasattr(name, "get_text"):
                name = name.get_text(strip=True)
            name = str(name or "WEC Event")
            # "WEC 6 Hours of Monza 2026" → "6 Hours of Monza"
            title = _re.sub(rf"\s+{year}$", "", _re.sub(r"^WEC\s+", "", name))
            city  = (ld.get("location") or {}).get("name", "")

            sessions = [
                (s.get("startDate", ""), s.get("name", ""))
                for s in ld.get("subEvent", [])
                if isinstance(s, dict) and s.get("startDate")
            ]
            if sessions:
                # Session times carry the circuit's UTC offset; match on the CLT date,
                # not the weekend window (an early Fuji session lands the day before in Chile).
                for s_start, s_name in sessions:
                    if _iso_to_clt_date(s_start) != target_date.isoformat():
                        continue
                    events.append(Event(
                        competition="WEC",
                        category="motor",
                        home_team=title,
                        away_team="",
                        time_clt=_iso_to_clt(s_start),
                        platform=_platform("WEC"),
                        round=" · ".join(p for p in (_wec_session_label(s_name), city) if p),
                    ))
            elif start <= target_date <= end:
                events.append(Event(
                    competition="WEC",
                    category="motor",
                    home_team=title,
                    away_team="",
                    time_clt="TBD",
                    platform=_platform("WEC"),
                    round=(
                        f"{start.strftime('%d %b')}–{end.strftime('%d %b %Y')}"
                        if end != start else start.strftime("%d %b %Y")
                    ),
                ))
            break  # one entry per race page

    return events, None


async def fetch_group3(date_str: str, client: httpx.AsyncClient) -> tuple[list[Event], list[str]]:
    target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    year = target_date.year

    results = await asyncio.gather(
        _fetch_f1(year, target_date, client),
        _fetch_wec(target_date, client),
        _fetch_gt_world_challenge(target_date, client),
        return_exceptions=False,
    )

    all_events: list[Event] = []
    errors: list[str] = []
    for evs, err in results:
        all_events.extend(evs)
        if err:
            errors.append(err)

    return all_events, errors


# ---------------------------------------------------------------------------
# GROUP 5 — Rugby Internacional  (ESPN public rugby scoreboard API)
# ---------------------------------------------------------------------------

async def _espn_rugby(
    league_id: str,
    display_name: str,
    platform: str,
    date_compact: str,
    client: httpx.AsyncClient,
) -> tuple[list[Event], str | None]:
    """Fetch one international rugby competition's fixtures from ESPN's public API."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/rugby/{league_id}/scoreboard"
    try:
        async with ESPN_SEMAPHORE:
            r = await client.get(url, params={"dates": date_compact}, headers=ESPN_HEADERS)
        if r.status_code in (400, 404):
            return [], None
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        LOG.error("ESPN rugby %s error: %s", league_id, exc)
        return [], f"{display_name} (ESPN rugby): {exc}"

    events: list[Event] = []
    for game in data.get("events", []):
        time_clt = _iso_to_clt(game.get("date", ""))

        home_t = away_t = ""
        for comp in game.get("competitions", []):
            for competitor in comp.get("competitors", []):
                team_name = competitor.get("team", {}).get("displayName", "")
                if competitor.get("homeAway") == "home":
                    home_t = team_name
                elif competitor.get("homeAway") == "away":
                    away_t = team_name

        events.append(Event(
            competition=display_name,
            category="rugby",
            home_team=home_t or "TBD",
            away_team=away_t or "TBD",
            time_clt=time_clt,
            platform=platform,
            round="",
        ))

    return events, None


async def fetch_group5(date_str: str, client: httpx.AsyncClient) -> tuple[list[Event], list[str]]:
    """Fetch international men's rugby fixtures for all configured competitions."""
    date_compact = date_str.replace("-", "")
    tasks = [
        _espn_rugby(league_id, name, platform, date_compact, client)
        for league_id, (name, platform) in ESPN_RUGBY_LEAGUES.items()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=False)

    all_events: list[Event] = []
    errors: list[str] = []
    for evs, err in results:
        all_events.extend(evs)
        if err:
            errors.append(err)

    return all_events, errors


# ---------------------------------------------------------------------------
# GROUP 4 — ATP & WTA Tennis  (ESPN public tennis scoreboard API)
# ---------------------------------------------------------------------------

async def _fetch_espn_tennis(
    tour_slug: str,    # "atp" or "wta"
    label: str,        # "ATP" or "WTA"
    singles_key: str,  # "Men's Singles" or "Women's Singles"
    date_str: str,
    client: httpx.AsyncClient,
) -> tuple[list[Event], str | None]:
    """
    Fetch tennis matches for one tour from ESPN's public scoreboard API.

    ESPN returns one 'event' per tournament (e.g. Roland Garros, Hamburg Open).
    Each event contains 'groupings' split by gender/category.
    We filter to the correct singles grouping and to matches on target_date only.

    Grand Slams: shown as one summary row (100+ matches/day — individual listing is noise).
    Other tournaments: individual match rows, capped at 10 per tournament.
    """
    url = f"{ESPN_TENNIS_BASE}/{tour_slug}/scoreboard"
    try:
        async with ESPN_SEMAPHORE:
            r = await client.get(url, params={"dates": date_str.replace("-", "")}, headers=ESPN_HEADERS)
        if r.status_code in (400, 404):
            return [], None
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        LOG.error("ESPN tennis %s error: %s", label, exc)
        return [], f"Tennis {label} (ESPN): {exc}"

    platform = _platform(label)
    events: list[Event] = []

    for ev in data.get("events", []):
        tourn_name = ev.get("name", "")
        is_major   = ev.get("major", False)

        for grp in ev.get("groupings", []):
            grp_name = grp.get("grouping", {}).get("displayName", "")
            if grp_name != singles_key:
                continue  # skip doubles, mixed, opposite gender

            # Keep only matches whose CLT date matches the target
            today_comps = [
                c for c in grp.get("competitions", [])
                if _iso_to_clt_date(c.get("date", "")) == date_str
            ]
            if not today_comps:
                continue

            # Grand Slams can have 50+ matches per day in early rounds; show them all.
            # Regular tournaments capped at 10 to avoid noise.
            cap = len(today_comps) if is_major else 10
            for c in today_comps[:cap]:
                competitors = c.get("competitors", [])
                home = next(
                    (x.get("athlete", {}).get("displayName", "?")
                     for x in competitors if x.get("homeAway") == "home"), "TBD"
                )
                away = next(
                    (x.get("athlete", {}).get("displayName", "?")
                     for x in competitors if x.get("homeAway") == "away"), "TBD"
                )
                court = c.get("venue", {}).get("court", "")
                events.append(Event(
                    competition=f"{label} — {tourn_name}",
                    category="other",
                    home_team=home,
                    away_team=away,
                    time_clt=_iso_to_clt(c.get("date", "")),
                    platform=platform,
                    round=court,
                ))

    return events, None


async def fetch_group4(date_str: str, client: httpx.AsyncClient) -> tuple[list[Event], list[str]]:
    """Fetch ATP and WTA tennis from ESPN's public tennis scoreboard API. No key required."""
    results = await asyncio.gather(
        _fetch_espn_tennis("atp", "ATP", "Men's Singles",   date_str, client),
        _fetch_espn_tennis("wta", "WTA", "Women's Singles", date_str, client),
        return_exceptions=False,
    )
    all_events: list[Event] = []
    errors: list[str] = []
    for evs, err in results:
        all_events.extend(evs)
        if err:
            errors.append(err)
    return all_events, errors


# ---------------------------------------------------------------------------
# HTML Generator
# ---------------------------------------------------------------------------

MONTHS_ES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril",
    5: "mayo", 6: "junio", 7: "julio", 8: "agosto",
    9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}
DAYS_ES = {
    0: "lunes", 1: "martes", 2: "miércoles", 3: "jueves",
    4: "viernes", 5: "sábado", 6: "domingo",
}
DAYS_ES_ABBR = {
    0: "Lun", 1: "Mar", 2: "Mié", 3: "Jue",
    4: "Vie", 5: "Sáb", 6: "Dom",
}
MONTHS_ES_ABBR = {
    1: "Ene", 2: "Feb", 3: "Mar", 4: "Abr",
    5: "May", 6: "Jun", 7: "Jul", 8: "Ago",
    9: "Sep", 10: "Oct", 11: "Nov", 12: "Dic",
}


def _date_es(d: datetime.date) -> str:
    day_name   = DAYS_ES[d.weekday()]
    month_name = MONTHS_ES[d.month]
    return f"{day_name}, {d.day} de {month_name} de {d.year}"


# ---------------------------------------------------------------------------
# Competition badges
# ---------------------------------------------------------------------------
# Every competition gets a small badge next to its name so leagues are easy to tell
# apart: the league's logo when we have one, otherwise a colored text chip.
# logos/ holds ESPN's league logos resized to 64px, named by ESPN slug (eng.1.png,
# uefa.champions.png) or nfl/nba/mlb/ufc. They're embedded in the page as data URIs
# (one copy each), so the HTML stays self-contained and the publish step is unchanged.

LOGOS_DIR = Path(__file__).resolve().parent / "logos"

# Competition display name → logo file stem
_LOGO_STEM: dict[str, str] = {name: slug for slug, (name, _) in ESPN_SOCCER_LEAGUES.items()}
_LOGO_STEM.update({"NFL": "nfl", "NBA": "nba", "MLB": "mlb", "UFC": "ufc"})

# Text chips for competitions without a usable logo: (code, background color)
_CHIPS: dict[str, tuple[str, str]] = {
    "Eliminatorias CONMEBOL":       ("ELIM", "#1d4e89"),
    "Copa América":                 ("COPA", "#b3202a"),
    "F1":                           ("F1",   "#e10600"),
    "WEC":                          ("WEC",  "#1f6fd6"),
    "GT World Challenge Europe":    ("GT EU", "#c9722a"),
    "GT World Challenge America":   ("GT AM", "#2a9d8f"),
    "GT World Challenge Asia":      ("GT AS", "#c2417a"),
    "GT World Challenge Australia": ("GT AU", "#a8841c"),
    "Rugby World Cup":              ("RWC",  "#2d6a4f"),
    "Six Nations":                  ("6N",   "#2d6a4f"),
    "Rugby Championship":           ("TRC",  "#2d6a4f"),
    "Nations Championship":         ("NC",   "#2d6a4f"),
    "Test Match Internacional":     ("TEST", "#2d6a4f"),
}
# Competitions named "<prefix> — <tournament>" (tennis) or with a variable suffix
_CHIP_PREFIXES: dict[str, tuple[str, str]] = {
    "ATP": ("ATP", "#1e73be"),
    "WTA": ("WTA", "#8e44ad"),
    "GT World Challenge": ("GT", "#c9722a"),
}


def _chip_spec(competition: str) -> tuple[str, str]:
    """(code, color) for a competition's text chip."""
    import re as _re
    if competition in _CHIPS:
        return _CHIPS[competition]
    for prefix, spec in _CHIP_PREFIXES.items():
        if competition.startswith(prefix):
            return spec
    # A competition added later: initials on a color derived from its name.
    code = "".join(w[0] for w in _re.split(r"\W+", competition) if w)[:3].upper() or "?"
    return code, f"hsl({sum(map(ord, competition)) % 360}, 45%, 38%)"


def _competition_badges(competitions: set[str]) -> tuple[dict[str, str], str]:
    """({competition: badge HTML}, CSS) for the competitions shown on the page."""
    badges: dict[str, str] = {}
    css: dict[str, str] = {}   # class → rule, so each logo is embedded only once
    for comp in sorted(competitions):
        stem = _LOGO_STEM.get(comp)
        path = LOGOS_DIR / f"{stem}.png" if stem else None
        if path and path.is_file():
            cls = "lg-" + stem.replace(".", "-")
            uri = "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()
            css[cls] = f".{cls}{{background-image:url({uri})}}"
            badges[comp] = f'<span class="badge badge-logo {cls}" aria-hidden="true"></span>'
        else:
            code, color = _chip_spec(comp)
            badges[comp] = (
                f'<span class="badge badge-chip" style="background:{color}" '
                f'aria-hidden="true">{code}</span>'
            )
    return badges, "\n".join(css.values())


def generate_html(
    events_by_date: dict[str, list[Event]],
    errors_by_date: dict[str, list[str]],
    today_str: str,
) -> str:
    """Generate a single HTML page covering a 7-day window with a date selector."""
    dates       = sorted(events_by_date.keys())
    today_date  = datetime.strptime(today_str, "%Y-%m-%d").date()
    total_today = len(events_by_date.get(today_str, []))

    # ── Date selector buttons ─────────────────────────────────────────────────
    date_btns_html = ""
    for ds in dates:
        d       = datetime.strptime(ds, "%Y-%m-%d").date()
        label   = f"{DAYS_ES_ABBR[d.weekday()]} {d.day} {MONTHS_ES_ABBR[d.month]}"
        date_es = _date_es(d)
        active  = " active" if ds == today_str else ""
        date_btns_html += (
            f'<button class="date-btn{active}" data-date="{ds}" data-date-es="{date_es}">'
            f"{label}</button>\n      "
        )

    # ── Competition badges (logo or colored chip) ─────────────────────────────
    badges, logo_css = _competition_badges(
        {ev["competition"] for evs in events_by_date.values() for ev in evs}
    )
    # Escape "</" so the JSON can't close the <script> block it's embedded in.
    badge_json = json.dumps(badges, ensure_ascii=False).replace("</", "<\\/")

    # ── Table rows (all 7 days; JS controls visibility) ───────────────────────
    rows_html = ""
    for ds, events in events_by_date.items():
        for ev in events:
            c         = CATEGORY_COLORS.get(ev["category"], "#9b5de5")
            rnd       = f"<br><small style='color:#888'>{ev['round']}</small>" if ev.get("round") else ""
            comp_attr = ev["competition"].replace("&", "&amp;").replace('"', "&quot;")
            match_str = (
                f"{ev['home_team']} <span class='vs'>vs</span> {ev['away_team']}"
                if ev["away_team"] else ev["home_team"]
            )
            rows_html += f"""
        <tr data-date="{ds}" data-category="{ev['category']}" data-competition="{comp_attr}">
          <td class="bar-cell"><span class="bar" style="background:{c}"></span></td>
          <td class="comp"><div class="comp-wrap">{badges[ev['competition']]}<div class="comp-text">{ev['competition']}{rnd}</div></div></td>
          <td class="match">{match_str}</td>
          <td class="time">{ev['time_clt']}</td>
          <td class="platform">{ev['platform']}</td>
        </tr>"""

    # ── Per-date error sections ───────────────────────────────────────────────
    error_sections_html = ""
    for ds, errors in errors_by_date.items():
        if errors:
            errs_li = "".join(f"<li>{e}</li>" for e in errors)
            vis     = "" if ds == today_str else ' style="display:none"'
            error_sections_html += f"""
  <div class="errors" data-date="{ds}"{vis}>
    <strong>⚠ Fuentes con errores (datos parciales):</strong>
    <ul>{errs_li}</ul>
  </div>"""

    # ── Legend ────────────────────────────────────────────────────────────────
    labels = {"soccer": "Fútbol", "us-sports": "Deportes USA", "motor": "Motor", "rugby": "Rugby", "other": "Otros"}
    legend_html = ""
    for cat, col in CATEGORY_COLORS.items():
        legend_html += f'<span class="legend-item"><span class="dot" style="background:{col}"></span>{labels[cat]}</span>'

    today_date_es = _date_es(today_date)

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sports Schedule: Chile — {today_str}</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #08090f;
    color: #e0e0e0;
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
    min-height: 100vh;
    padding: 2rem 1rem;
  }}
  .container {{ max-width: 1100px; margin: 0 auto; }}
  header {{ margin-bottom: 2rem; }}
  header h1 {{
    font-size: 1.8rem;
    font-weight: 700;
    color: #fff;
    letter-spacing: -0.02em;
  }}
  header .date-str {{
    font-size: 1rem;
    color: #888;
    margin-top: 0.25rem;
    text-transform: capitalize;
  }}
  .meta {{
    display: flex;
    align-items: center;
    gap: 1.5rem;
    margin-bottom: 1.5rem;
    flex-wrap: wrap;
  }}
  .count {{
    background: #1a1b26;
    border: 1px solid #2a2b3a;
    border-radius: 8px;
    padding: 0.4rem 0.9rem;
    font-size: 0.85rem;
    color: #aaa;
  }}
  .count strong {{ color: #fff; }}
  .legend {{ display: flex; gap: 1rem; flex-wrap: wrap; }}
  .legend-item {{
    display: flex;
    align-items: center;
    gap: 0.35rem;
    font-size: 0.8rem;
    color: #888;
  }}
  .dot {{
    width: 10px;
    height: 10px;
    border-radius: 50%;
    display: inline-block;
  }}
  /* ── Date selector ──────────────────────────────────────── */
  .date-selector {{
    display: flex;
    gap: 0.5rem;
    flex-wrap: wrap;
    margin-bottom: 1.5rem;
  }}
  .date-btn {{
    background: #0e0f18;
    border: 1px solid #1e1f2e;
    color: #666;
    border-radius: 8px;
    padding: 0.45rem 0.85rem;
    font-size: 0.8rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.15s;
    white-space: nowrap;
  }}
  .date-btn:hover {{ border-color: #444; color: #aaa; }}
  .date-btn.active {{
    background: #00b4d8;
    border-color: #00b4d8;
    color: #000;
    font-weight: 700;
  }}
  /* ── Filter panel ──────────────────────────────────────── */
  .filter-panel {{
    background: #0e0f18;
    border: 1px solid #1e1f2e;
    border-radius: 10px;
    padding: 1rem 1.25rem;
    margin-bottom: 1.5rem;
  }}
  .filter-top {{
    display: flex;
    align-items: center;
    gap: 0.75rem;
    margin-bottom: 0.85rem;
  }}
  .filter-label {{
    font-size: 0.75rem;
    font-weight: 600;
    color: #666;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    flex: 1;
  }}
  .filter-btn {{
    font-size: 0.72rem;
    background: none;
    border: 1px solid #2a2b3a;
    color: #888;
    border-radius: 5px;
    padding: 0.2rem 0.65rem;
    cursor: pointer;
    transition: border-color 0.15s, color 0.15s;
  }}
  .filter-btn:hover {{ border-color: #555; color: #ccc; }}
  .filter-groups {{ display: flex; gap: 2rem; flex-wrap: wrap; }}
  .filter-group {{ min-width: 170px; }}
  .filter-group-head {{
    display: flex;
    align-items: center;
    margin-bottom: 0.45rem;
  }}
  .filter-group-head label {{
    font-size: 0.82rem;
    font-weight: 600;
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    user-select: none;
  }}
  .filter-comp-list {{
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
    padding-left: 1.25rem;
    border-left: 2px solid #1e1f2e;
    margin-left: 0.4rem;
  }}
  .filter-comp-list label {{
    font-size: 0.76rem;
    color: #777;
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    user-select: none;
    transition: color 0.15s;
  }}
  .filter-comp-list label:hover {{ color: #bbb; }}
  input[type="checkbox"] {{ accent-color: #00b4d8; cursor: pointer; }}
  /* ── Table ─────────────────────────────────────────────── */
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.92rem;
  }}
  thead th {{
    background: #0e0f18;
    color: #666;
    font-weight: 600;
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    padding: 0.75rem 0.75rem;
    text-align: left;
    border-bottom: 1px solid #1e1f2e;
  }}
  thead th:first-child {{ width: 6px; padding: 0; }}
  tbody tr {{
    border-bottom: 1px solid #111320;
    transition: background 0.15s;
  }}
  tbody tr:hover {{ background: #0e0f1a; }}
  .bar-cell {{ width: 6px; padding: 0; }}
  .bar {{
    display: block;
    width: 4px;
    height: 100%;
    min-height: 2.8rem;
    border-radius: 0 2px 2px 0;
  }}
  td {{ padding: 0.7rem 0.75rem; vertical-align: middle; }}
  td.comp {{ color: #aaa; font-size: 0.82rem; min-width: 160px; }}
  /* ── Competition badges: logo on a white tile, or a colored text chip ── */
  .comp-wrap {{ display: flex; align-items: center; gap: 0.6rem; }}
  .badge {{
    flex: 0 0 auto;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 36px;
    height: 24px;
    border-radius: 6px;
  }}
  .badge-logo {{
    background-color: #fff;
    background-repeat: no-repeat;
    background-position: center;
    background-size: 20px 20px;
  }}
  .badge-chip {{
    color: #fff;
    font-size: 0.62rem;
    font-weight: 800;
    letter-spacing: 0.02em;
    line-height: 1;
  }}
  .filter-comp-list .badge {{ width: 28px; height: 18px; border-radius: 4px; }}
  .filter-comp-list .badge-logo {{ background-size: 14px 14px; }}
  .filter-comp-list .badge-chip {{ font-size: 0.5rem; }}
  {logo_css}
  td.match {{ color: #eee; font-weight: 500; }}
  .vs {{ color: #555; font-weight: 400; font-size: 0.85em; margin: 0 0.3em; }}
  td.time {{
    color: #00b4d8;
    font-weight: 700;
    font-size: 1rem;
    white-space: nowrap;
    min-width: 70px;
  }}
  td.platform {{ color: #888; font-size: 0.82rem; white-space: nowrap; }}
  .errors {{
    margin-top: 2rem;
    background: #1a1010;
    border: 1px solid #3a1515;
    border-radius: 8px;
    padding: 1rem 1.25rem;
    font-size: 0.82rem;
    color: #cc6666;
  }}
  .errors ul {{ margin-top: 0.5rem; padding-left: 1.25rem; }}
  .errors li {{ margin-top: 0.25rem; }}
  footer {{
    margin-top: 2rem;
    font-size: 0.75rem;
    color: #333;
    text-align: center;
  }}
</style>
</head>
<body>
<div class="container">
  <header>
    <h1>🏟 Sports Schedule: Chile</h1>
    <div class="date-str" id="date-display">{today_date_es}</div>
  </header>
  <div class="meta">
    <div class="count"><strong id="event-count">{total_today}</strong> evento{"s" if total_today != 1 else ""}</div>
    <div class="legend">{legend_html}</div>
  </div>
  <div class="date-selector">
      {date_btns_html}
  </div>
  <div class="filter-panel">
    <div class="filter-top">
      <span class="filter-label">🔍 Filtrar eventos</span>
      <button class="filter-btn" id="btn-all">Todo</button>
      <button class="filter-btn" id="btn-none">Ninguno</button>
    </div>
    <div class="filter-groups" id="filter-groups"></div>
  </div>
  <table>
    <thead>
      <tr>
        <th></th>
        <th>Competición</th>
        <th>Partido</th>
        <th>Hora CLT</th>
        <th>Dónde ver</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
      <tr id="filter-empty" style="display:none">
        <td colspan="5" style="text-align:center;color:#666;padding:2rem">No hay eventos para mostrar.</td>
      </tr>
    </tbody>
  </table>
  {error_sections_html}
  <footer>Generado el {datetime.now(CLT).strftime("%Y-%m-%d %H:%M")} CLT · Ventana: {dates[0]} → {dates[-1]}</footer>
</div>
<script>
(function () {{
  const CAT_META = {{
    'soccer':    {{ label: '⚽ Fútbol',        color: '#00b4d8' }},
    'us-sports': {{ label: '🏀 Deportes USA',  color: '#f77f00' }},
    'motor':     {{ label: '🏎️ Motor',          color: '#e63946' }},
    'rugby':     {{ label: '🏉 Rugby',           color: '#2d6a4f' }},
    'other':     {{ label: '🎾 Otros',           color: '#9b5de5' }},
  }};

  // Competition name → badge HTML (logo or text chip), built by the scraper
  const COMP_BADGE = {badge_json};

  let activeDate = '{today_str}';
  const allRows  = Array.from(document.querySelectorAll('tbody tr[data-category]'));

  // Build/rebuild the competition filter for the currently active date
  function buildFilter() {{
    const dayRows = allRows.filter(r => r.dataset.date === activeDate);
    const catMap  = {{}};
    dayRows.forEach(r => {{
      const cat = r.dataset.category, comp = r.dataset.competition;
      if (!catMap[cat]) catMap[cat] = new Set();
      catMap[cat].add(comp);
    }});
    const container = document.getElementById('filter-groups');
    container.innerHTML = '';
    Object.entries(CAT_META).forEach(([cat, meta]) => {{
      if (!catMap[cat]) return;
      const comps = [...catMap[cat]].sort();
      const g = document.createElement('div');
      g.className = 'filter-group';
      g.innerHTML =
        '<div class="filter-group-head"><label>' +
        '<input type="checkbox" class="cat-cb" data-cat="' + cat + '" checked> ' +
        '<span style="color:' + meta.color + '">' + meta.label + '</span>' +
        '</label></div><div class="filter-comp-list"></div>';
      const list = g.querySelector('.filter-comp-list');
      comps.forEach(comp => {{
        const lbl = document.createElement('label');
        const cb  = document.createElement('input');
        cb.type = 'checkbox'; cb.className = 'comp-cb';
        cb.dataset.cat = cat; cb.dataset.comp = comp; cb.checked = true;
        lbl.appendChild(cb);
        if (COMP_BADGE[comp]) lbl.insertAdjacentHTML('beforeend', COMP_BADGE[comp]);
        lbl.appendChild(document.createTextNode(' ' + comp));
        list.appendChild(lbl);
      }});
      container.appendChild(g);
    }});
  }}

  // Show rows matching active date + checked competitions; update counter
  function applyFilter() {{
    const checked = new Set();
    document.querySelectorAll('.comp-cb:checked').forEach(cb => {{
      checked.add(cb.dataset.cat + '|||' + cb.dataset.comp);
    }});
    let visible = 0;
    allRows.forEach(r => {{
      const show = r.dataset.date === activeDate &&
                   checked.has(r.dataset.category + '|||' + r.dataset.competition);
      r.style.display = show ? '' : 'none';
      if (show) visible++;
    }});
    const ce = document.getElementById('event-count');
    if (ce) ce.textContent = visible;
    const fe = document.getElementById('filter-empty');
    if (fe) fe.style.display = (visible === 0) ? '' : 'none';
  }}

  // Sync category master checkbox state
  function syncCat(cat) {{
    const cbs   = document.querySelectorAll('.comp-cb[data-cat="' + cat + '"]');
    const n     = Array.from(cbs).filter(c => c.checked).length;
    const catCb = document.querySelector('.cat-cb[data-cat="' + cat + '"]');
    if (!catCb) return;
    catCb.checked = n > 0;
    catCb.indeterminate = n > 0 && n < cbs.length;
  }}

  // Date button clicks
  document.querySelectorAll('.date-btn').forEach(btn => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('.date-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      activeDate = btn.dataset.date;
      const dd = document.getElementById('date-display');
      if (dd) dd.textContent = btn.dataset.dateEs;
      document.querySelectorAll('.errors[data-date]').forEach(el => {{
        el.style.display = el.dataset.date === activeDate ? '' : 'none';
      }});
      buildFilter();
      applyFilter();
    }});
  }});

  // Checkbox event delegation
  document.addEventListener('change', e => {{
    const t = e.target;
    if (t.classList.contains('cat-cb')) {{
      document.querySelectorAll('.comp-cb[data-cat="' + t.dataset.cat + '"]')
        .forEach(cb => {{ cb.checked = t.checked; }});
    }} else if (t.classList.contains('comp-cb')) {{
      syncCat(t.dataset.cat);
    }}
    applyFilter();
  }});

  // "Todo" / "Ninguno" buttons
  document.getElementById('btn-all').addEventListener('click', () => {{
    document.querySelectorAll('.cat-cb,.comp-cb').forEach(cb => {{ cb.checked = true; cb.indeterminate = false; }});
    applyFilter();
  }});
  document.getElementById('btn-none').addEventListener('click', () => {{
    document.querySelectorAll('.cat-cb,.comp-cb').forEach(cb => {{ cb.checked = false; cb.indeterminate = false; }});
    applyFilter();
  }});

  // Initialise on page load
  buildFilter();
  applyFilter();
}})();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _pick_date() -> datetime.date:
    """Return the start date for the 7-day window.
    CLI arg (YYYY-MM-DD) takes priority; otherwise today in CLT."""
    today = datetime.now(CLT).date()
    if len(sys.argv) > 1:
        try:
            return datetime.strptime(sys.argv[1], "%Y-%m-%d").date()
        except ValueError:
            print(f"Formato inválido: '{sys.argv[1]}'. Usa YYYY-MM-DD.")
            sys.exit(1)
    return today


async def main() -> None:
    today     = _pick_date()
    today_str = today.strftime("%Y-%m-%d")
    dates     = [today + timedelta(days=i) for i in range(7)]

    LOG.info("Fetching 7-day window: %s → %s (CLT)", dates[0], dates[-1])

    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        # Fetch all 5 groups for all 7 days concurrently (35 tasks total)
        day_tasks = [
            asyncio.gather(
                fetch_group1(d.strftime("%Y-%m-%d"), client),
                fetch_group2(d.strftime("%Y-%m-%d"), client),
                fetch_group3(d.strftime("%Y-%m-%d"), client),
                fetch_group4(d.strftime("%Y-%m-%d"), client),
                fetch_group5(d.strftime("%Y-%m-%d"), client),
                return_exceptions=True,
            )
            for d in dates
        ]
        all_day_results = await asyncio.gather(*day_tasks)

    events_by_date: dict[str, list[Event]] = {}
    errors_by_date: dict[str, list[str]]   = {}

    def sort_key(ev: Event) -> str:
        t = ev["time_clt"]
        return "99:99" if t in ("TBD", "??:??") else t

    for day, day_results in zip(dates, all_day_results):
        ds: str = day.strftime("%Y-%m-%d")
        day_events: list[Event] = []
        day_errors: list[str]   = []
        for i, result in enumerate(day_results, 1):
            if isinstance(result, Exception):
                LOG.error("Day %s group %d crashed: %s", ds, i, result)
                day_errors.append(f"Grupo {i}: {result}")
            else:
                evs, errs = result
                day_events.extend(evs)
                day_errors.extend(errs)
        day_events.sort(key=sort_key)
        events_by_date[ds] = day_events
        errors_by_date[ds] = day_errors
        LOG.info("  %s: %d events, %d errors", ds, len(day_events), len(day_errors))

    html     = generate_html(events_by_date, errors_by_date, today_str)
    out_path = Path(f"deportes_{today_str}.html")
    out_path.write_text(html, encoding="utf-8")
    LOG.info("Saved → %s", out_path.resolve())

    webbrowser.open(out_path.resolve().as_uri())


if __name__ == "__main__":
    asyncio.run(main())
