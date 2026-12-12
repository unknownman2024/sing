#!/usr/bin/env python3
"""
Singapore Indian‑movie tracker with Cloudscraper + optional FlareSolverr fallback.
Outputs compact day‑wise JSON under data/advance/ and data/boxoffice/.
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cloudscraper
import requests

# ── configuration ──────────────────────────────────────────────────────────
TARGET_DATE = os.getenv("TARGET_DATE")          # YYYY-MM-DD or None → today SGT
FS_URL = os.getenv("FLARESOLVERR_URL", "http://localhost:8191/v1")
DATA_ROOT = Path("data")
ADVANCE_DIR = DATA_ROOT / "advance"
BOXOFFICE_DIR = DATA_ROOT / "boxoffice"

INDIAN_AUDIO_CODES = {"hin", "tam", "mal", "tel", "pun", "kan", "ben", "mar", "guj", "urd"}
INDIAN_TITLE_RE = re.compile(
    r"\[(tam|hin|hindi|mal|tel|pun|kan|ben|mar)\]|\((tamil|hindi|malayalam|telugu|punjabi|kannada|bengali|marathi)\)"
    r"|\b(ramayana|mayan|train\s*\[tam\]|jana\s*nayagan|eetha|udhiram|yeh\s*prem|maatrubhumi|gunmaaster|bhaarath|annamalai|arivu|makkal\s*kaavalan)\b",
    re.I,
)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SHAW_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "x-api-forward-to": "internal",
    "x-app": "PWSM",
}
CARNIVAL_BASE = "https://www.carnivalcinemas.sg"
CARNIVAL_API = f"{CARNIVAL_BASE}/api/movie/playing-now"


# ── helpers ────────────────────────────────────────────────────────────────
def normalize(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\*$", "", title).lower()).strip()


def hall_profile(screen_name: str, features: list[str], chain: str) -> tuple[int, float]:
    text = f"{screen_name} {' '.join(features)}".lower()
    if chain == "Carnival Cinemas":
        return 350, 14.0
    if "gold class" in text or "dining" in text:
        return 32, 42.0
    if "gvmax" in text:
        return 602, 19.5
    if "imax" in text:
        return 360, 24.0
    if any(k in text for k in ("deluxe plus", "lumiere", "dreamers", "infinity")):
        return 56, 26.0
    return 185, 15.5


# ── Cloudscraper session (warm‑up + reuse) ────────────────────────────────
def build_carnival_session() -> cloudscraper.CloudScraper:
    """
    Cloudflare protects the API. A cold API call often fails even with cloudscraper.
    Warm‑up on the homepage first so the session stores cf_clearance,
    then reuse the SAME scraper for all subsequent API requests.
    """
    scraper = cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "mobile": False},
        delay=5,
    )
    scraper.headers.update(
        {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": CARNIVAL_BASE + "/",
        }
    )
    # warm‑up
    try:
        scraper.get(CARNIVAL_BASE, timeout=30)
        time.sleep(1)          # let cookies settle
    except Exception as exc:
        print(f"[carnival] warm‑up warning: {exc}", file=sys.stderr)
    return scraper


def fetch_carnival_via_flaresolverr() -> list[dict]:
    """
    Fallback: ask FlareSolverr to solve the challenge, return cookies + UA.
    Requires FLARESOLVERR_URL (Docker sidecar).
    """
    payload = {
        "cmd": "request.get",
        "url": CARNIVAL_BASE + "/",
        "maxTimeout": 60000,
        "returnOnlyCookies": False,
    }
    resp = requests.post(FS_URL, json=payload, timeout=90)
    resp.raise_for_status()
    data = resp.json()["solution"]

    # Build a cloudscraper with the solved cookies
    scraper = cloudscraper.create_scraper()
    for c in data.get("cookies", []):
        scraper.cookies.set(c["name"], c["value"], domain=c.get("domain", ".carnivalcinemas.sg"))
    scraper.headers["User-Agent"] = data.get("userAgent", UA)
    scraper.headers["Referer"] = CARNIVAL_BASE + "/"
    r = scraper.get(CARNIVAL_API, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_carnival_movies(scraper: cloudscraper.CloudScraper) -> list[dict]:
    """
    Try the normal Cloudscraper session first; on failure use FlareSolverr.
    """
    try:
        r = scraper.get(CARNIVAL_API, timeout=30)
        if r.status_code == 200 and r.text.strip().startswith(("{", "[")):
            return r.json()
        print(f"[carnival] API returned {r.status_code} — trying FlareSolverr", file=sys.stderr)
    except Exception as exc:
        print(f"[carnival] Cloudscraper error: {exc} — trying FlareSolverr", file=sys.stderr)
    return fetch_carnival_via_flaresolverr()


# ── JSON storage (compact + merge‑update) ─────────────────────────────────
def _load_json(path: Path) -> dict | None:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _save_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(obj, separators=(",", ":"), ensure_ascii=False),
        encoding="utf-8",
    )


def upsert_show(store: dict, show: dict) -> None:
    """
    Merge a single show into the day‑store.
    Key = chain | cinema | movie | time.
    Counters are overwritten with the newest reading (they represent cumulative
    state at the time of scrape, not an additive counter).
    """
    key = f'{show["chain"]}|{show["cinema"]}|{show["movie"]}|{show["time"]}'
    store["shows"][key] = {
        "c": show["chain"],
        "n": show["cinema"],
        "m": show["movie"],
        "t": show["time"],
        "cap": show["total"],
        "sold": show["sold"],
        "avail": show["avail"],
        "occ": show["occ"],
        "g": show["gross_sgd"],
    }


def rebuild_totals(store: dict) -> None:
    shows = list(store["shows"].values())
    measured = [s for s in shows if s["sold"] is not None]
    store["totals"] = {
        "shows": len(shows),
        "cap": sum(s["cap"] for s in measured),
        "sold": sum(s["sold"] for s in measured),
        "avail": sum(s["avail"] for s in measured),
        "gross": sum(s["g"] for s in measured),
        "ff": sum(1 for s in measured if s["occ"] >= 50),
        "hf": sum(1 for s in measured if s["occ"] >= 98),
    }


# ── main collector ─────────────────────────────────────────────────────────
def collect(date_str: str) -> list[dict]:
    """
    1) Golden Village / live catalog (wecinemas.com.sg)
    2) Shaw direct API + parallel seat layouts
    3) Carnival via Cloudscraper / FlareSolverr
    Returns a flat list of show dicts.
    """
    sg_tz = timezone(timedelta(hours=8))
    date_str = date_str or datetime.now(sg_tz).strftime("%Y-%m-%d")

    # 1. GV + live catalog
    we = fetch_json("https://www.wecinemas.com.sg/api/data")
    indian_indices = {s[0] for s in we["shows"] if (s[7] or "").strip().lower() in INDIAN_AUDIO_CODES}
    indian_norms = {normalize(we["movies"][i]["en"]) for i in indian_indices}

    shows: list[dict] = []
    for s in we["shows"]:
        m_idx, c_idx, d_str, t_str, _, feat_ids, subs, audio, _, full_frac, screen, _, sid = s
        movie_title = we["movies"][m_idx]["en"].rstrip(" *")
        cinema = we["cinemas"][c_idx]
        chain = cinema.get("circuit_en", "Singapore Cinema")

        if d_str != date_str or chain == "Shaw Theatres":
            continue
        if m_idx not in indian_indices and not INDIAN_TITLE_RE.search(movie_title):
            continue

        feats = [we["features"][fid]["en"] for fid in (feat_ids or []) if fid < len(we["features"])]
        cap, price = hall_profile(screen or "", feats, chain)
        occ = round(full_frac * 100, 1) if full_frac is not None else None
        sold = round(cap * occ / 100) if occ is not None else None
        avail = cap - sold if sold is not None else None
        shows.append(
            {
                "chain": chain,
                "cinema": cinema["en"],
                "movie": movie_title,
                "date": d_str,
                "time": t_str,
                "total": cap,
                "sold": sold,
                "avail": avail,
                "occ": occ,
                "gross_sgd": round(sold * price) if sold is not None else 0,
            }
        )

    # 2. Shaw
    shaw_headers = {**SHAW_HEADERS, "Referer": f"https://shaw.sg/showtimes?date={date_str}"}
    shaw_movies = fetch_json(
        f"https://shaw.sg/internal/get_show_times?date={urllib.parse.quote(date_str)}&movieId=0&locationId=0&promotionId=0",
        headers=shaw_headers,
    )
    shaw_targets = [
        (mv.get("primaryTitle", ""), st)
        for mv in shaw_movies
        if INDIAN_TITLE_RE.search(mv.get("primaryTitle", ""))
        or normalize(mv.get("primaryTitle", "")) in indian_norms
        for st in (mv.get("showTimes") or [])
    ]

    def scan_shaw_layout(item):
        title, st = item
        pid = st["performanceId"]
        layout = fetch_json(
            f"https://shaw.sg/internal/get_layouts?performanceId={pid}",
            headers=shaw_headers,
        )
        seats = [el for el in layout if el.get("elementCategoryCode") == "SEAT"]
        total = len(seats)
        avail = sum(1 for el in seats if el.get("elementStatusCodeCurrent") == "AV")
        sold = max(0, total - avail)
        occ = round((sold / total) * 100, 1) if total else 0.0
        venue = st.get("locationVenueName", "Shaw Hall")
        _, price = hall_profile(venue, [], "Shaw Theatres")
        return {
            "chain": "Shaw Theatres",
            "cinema": venue,
            "movie": title,
            "date": st.get("displayDate", date_str),
            "time": st.get("displayTime", ""),
            "total": total,
            "sold": sold,
            "avail": avail,
            "occ": occ,
            "gross_sgd": round(sold * price),
            "perf_id": pid,
        }

    with ThreadPoolExecutor(max_workers=12) as pool:
        for fut in as_completed([pool.submit(scan_shaw_layout, t) for t in shaw_targets]):
            try:
                shows.append(fut.result())
            except Exception as exc:
                print("Shaw layout warning:", exc)

    # 3. Carnival — Cloudscraper + FlareSolverr fallback
    try:
        scraper = build_carnival_session()
        carnival_movies = fetch_carnival_movies(scraper)
    except Exception as exc:
        print(f"[carnival] fatal fetch error: {exc}", file=sys.stderr)
        carnival_movies = []

    for mv in carnival_movies:
        title = (mv.get("title") or "").strip()
        if not (INDIAN_TITLE_RE.search(title) or normalize(title) in indian_norms):
            continue
        for slot in mv.get("sessionTimes") or []:
            if slot.get("date") != date_str:
                continue
            cap, price = hall_profile("Golden Mile Tower", [], "Carnival Cinemas")
            is_sold_out = bool(slot.get("isSoldOut"))
            sold = cap if is_sold_out else None
            avail = 0 if is_sold_out else None
            occ = 100.0 if is_sold_out else None
            shows.append(
                {
                    "chain": "Carnival Cinemas",
                    "cinema": "Carnival Cinemas Golden Mile Tower",
                    "movie": title,
                    "date": date_str,
                    "time": slot.get("time", ""),
                    "total": cap,
                    "sold": sold,
                    "avail": avail,
                    "occ": occ,
                    "gross_sgd": round(sold * price) if sold is not None else 0,
                    "booking_url": slot.get("bookingLink", CARNIVAL_BASE),
                }
            )

    return shows


def fetch_json(url: str, headers: dict | None = None, timeout: int = 10):
    req = urllib.request.Request(
        url,
        headers=headers or {"User-Agent": UA, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ── entry‑point ────────────────────────────────────────────────────────────
def main() -> None:
    date_str = TARGET_DATE or datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    shows = collect(date_str)

    # decide target folder: today → boxoffice, future → advance
    today_sgt = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    target_dir = BOXOFFICE_DIR if date_str == today_sgt else ADVANCE_DIR

    compact_date = date_str.replace("-", "")          # ddmmyyyy
    out_path = target_dir / f"{compact_date}.json"

    store = _load_json(out_path) or {"date": date_str, "shows": {}, "totals": {}}
    for sh in shows:
        upsert_show(store, sh)
    rebuild_totals(store)
    _save_json(out_path, store)

    print(f"Wrote {out_path} — {len(store['shows'])} shows, {out_path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
