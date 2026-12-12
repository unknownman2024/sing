#!/usr/bin/env python3
"""
Singapore Indian-movie tracker with Cloudscraper + optional FlareSolverr fallback.
Outputs compact FLAT day-wise JSON under data/advance/ and data/boxoffice/.
"""

import json, os, re, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cloudscraper
import requests

TARGET_DATE = os.getenv("TARGET_DATE")          # YYYY-MM-DD or None → today SGT
FS_URL      = os.getenv("FLARESOLVERR_URL", "http://localhost:8191/v1")
DATA_ROOT   = Path("data")
ADVANCE_DIR = DATA_ROOT / "advance"
BOXOFFICE_DIR = DATA_ROOT / "boxoffice"
SGT = timezone(timedelta(hours=8))

INDIAN_AUDIO_CODES = {"hin","tam","mal","tel","pun","kan","ben","mar","guj","urd"}
INDIAN_TITLE_RE = re.compile(
    r"\[(tam|hin|hindi|mal|tel|pun|kan|ben|mar)\]|\((tamil|hindi|malayalam|telugu|punjabi|kannada|bengali|marathi)\)"
    r"|\b(ramayana|mayan|train\s*\[tam\]|jana\s*nayagan|eetha|udhiram|yeh\s*prem|maatrubhumi|gunmaaster|bhaarath|annamalai|arivu|makkal\s*kaavalan)\b",
    re.I,
)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SHAW_HEADERS = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                "x-api-forward-to": "internal", "x-app": "PWSM"}
CARNIVAL_BASE = "https://www.carnivalcinemas.sg"
CARNIVAL_API  = f"{CARNIVAL_BASE}/api/movie/playing-now"


def sgt_today() -> str:
    return datetime.now(SGT).strftime("%Y-%m-%d")

def normalize(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\*$", "", t).lower()).strip()

def hall_profile(screen_name, features, chain):
    text = f"{screen_name} {' '.join(features)}".lower()
    if chain == "Carnival Cinemas": return 350, 14.0
    if "gold class" in text or "dining" in text: return 32, 42.0
    if "gvmax" in text: return 602, 19.5
    if "imax" in text:  return 360, 24.0
    if any(k in text for k in ("deluxe plus","lumiere","dreamers","infinity")): return 56, 26.0
    return 185, 15.5

def fetch_json(url, headers=None, timeout=10):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ── Carnival: Cloudscraper warm-up + FlareSolverr fallback ────────────────
def build_carnival_session() -> cloudscraper.CloudScraper:
    scraper = cloudscraper.create_scraper(
        browser={"browser":"chrome","platform":"windows","mobile":False}, delay=5,
    )
    scraper.headers.update({"User-Agent": UA,
        "Accept":"application/json, text/plain, */*",
        "Accept-Language":"en-US,en;q=0.9",
        "Referer": CARNIVAL_BASE + "/"})
    try:
        scraper.get(CARNIVAL_BASE, timeout=30); time.sleep(1)
    except Exception as exc:
        print(f"[carnival] warm-up warning: {exc}", file=sys.stderr)
    return scraper

def fetch_carnival_via_flaresolverr():
    resp = requests.post(FS_URL, json={"cmd":"request.get","url":CARNIVAL_BASE+"/",
                                       "maxTimeout":60000,"returnOnlyCookies":False}, timeout=90)
    resp.raise_for_status()
    sol = resp.json()["solution"]
    s = cloudscraper.create_scraper()
    for c in sol.get("cookies", []):
        s.cookies.set(c["name"], c["value"], domain=c.get("domain", ".carnivalcinemas.sg"))
    s.headers["User-Agent"] = sol.get("userAgent", UA)
    s.headers["Referer"]    = CARNIVAL_BASE + "/"
    r = s.get(CARNIVAL_API, timeout=30); r.raise_for_status()
    return r.json()

def fetch_carnival_movies(scraper):
    try:
        r = scraper.get(CARNIVAL_API, timeout=30)
        if r.status_code == 200 and r.text.strip().startswith(("{","[")):
            return r.json()
        print(f"[carnival] API {r.status_code} → FlareSolverr", file=sys.stderr)
    except Exception as exc:
        print(f"[carnival] cloudscraper err: {exc} → FlareSolverr", file=sys.stderr)
    return fetch_carnival_via_flaresolverr()


# ── flat JSON store + merge ───────────────────────────────────────────────
def _load_raw(p: Path):
    if p.exists():
        try: return json.loads(p.read_text(encoding="utf-8"))
        except Exception: return None
    return None

def _save_raw(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, separators=(",",":"), ensure_ascii=False), encoding="utf-8")

def load_store(p: Path, date_str: str) -> dict:
    data = _load_raw(p); shows = {}
    if data:
        raw = data.get("shows", [])
        if isinstance(raw, dict):          # legacy dict form
            shows = dict(raw)
        else:
            for s in raw:
                shows[f'{s["c"]}|{s["n"]}|{s["m"]}|{s["t"]}'] = s
    return {"date": (data or {}).get("date", date_str), "shows": shows}

def save_store(p: Path, store: dict) -> None:
    shows = sorted(store["shows"].values(), key=lambda s:(s["c"],s["n"],s["m"],s["t"]))
    m = [s for s in shows if s.get("sold") is not None]
    totals = {"shows":len(shows),
              "cap":sum(s["cap"] for s in m), "sold":sum(s["sold"] for s in m),
              "avail":sum(s["avail"] for s in m), "gross":sum(s["g"] for s in m),
              "ff":sum(1 for s in m if s["occ"]>=50), "hf":sum(1 for s in m if s["occ"]>=98)}
    _save_raw(p, {"date":store["date"], "totals":totals, "shows":shows})

def upsert_show(store: dict, sh: dict) -> None:
    k = f'{sh["chain"]}|{sh["cinema"]}|{sh["movie"]}|{sh["time"]}'
    store["shows"][k] = {"c":sh["chain"],"n":sh["cinema"],"m":sh["movie"],"t":sh["time"],
                         "cap":sh["total"],"sold":sh["sold"],"avail":sh["avail"],
                         "occ":sh["occ"],"g":sh["gross_sgd"]}


# ── collector (GV + Shaw + Carnival) ──────────────────────────────────────
def collect(date_str: str):
    we = fetch_json("https://www.wecinemas.com.sg/api/data")
    indian_indices = {s[0] for s in we["shows"] if (s[7] or "").strip().lower() in INDIAN_AUDIO_CODES}
    indian_norms   = {normalize(we["movies"][i]["en"]) for i in indian_indices}

    shows = []
    for s in we["shows"]:
        m_idx,c_idx,d_str,t_str,_,feat_ids,subs,audio,_,full_frac,screen,_,sid = s
        title = we["movies"][m_idx]["en"].rstrip(" *")
        cinema = we["cinemas"][c_idx]; chain = cinema.get("circuit_en","Singapore Cinema")
        if d_str != date_str or chain == "Shaw Theatres": continue
        if m_idx not in indian_indices and not INDIAN_TITLE_RE.search(title): continue
        feats = [we["features"][f]["en"] for f in (feat_ids or []) if f < len(we["features"])]
        cap, price = hall_profile(screen or "", feats, chain)
        occ  = round(full_frac*100,1) if full_frac is not None else None
        sold = round(cap*occ/100) if occ is not None else None
        shows.append({"chain":chain,"cinema":cinema["en"],"movie":title,"date":d_str,"time":t_str,
                      "total":cap,"sold":sold,"avail":cap-sold if sold is not None else None,
                      "occ":occ,"gross_sgd":round(sold*price) if sold is not None else 0})

    # Shaw
    sh = {**SHAW_HEADERS, "Referer": f"https://shaw.sg/showtimes?date={date_str}"}
    sm = fetch_json(f"https://shaw.sg/internal/get_show_times?date={urllib.parse.quote(date_str)}&movieId=0&locationId=0&promotionId=0", headers=sh)
    targets = [(mv.get("primaryTitle",""), st) for mv in sm
               if INDIAN_TITLE_RE.search(mv.get("primaryTitle","")) or normalize(mv.get("primaryTitle","")) in indian_norms
               for st in (mv.get("showTimes") or [])]
    def scan(item):
        title, st = item; pid = st["performanceId"]
        layout = fetch_json(f"https://shaw.sg/internal/get_layouts?performanceId={pid}", headers=sh)
        seats = [e for e in layout if e.get("elementCategoryCode")=="SEAT"]
        tot = len(seats); av = sum(1 for e in seats if e.get("elementStatusCodeCurrent")=="AV")
        sold = max(0, tot-av); occ = round(sold/tot*100,1) if tot else 0.0
        venue = st.get("locationVenueName","Shaw Hall"); _, price = hall_profile(venue,[],"Shaw Theatres")
        return {"chain":"Shaw Theatres","cinema":venue,"movie":title,"date":st.get("displayDate",date_str),
                "time":st.get("displayTime",""),"total":tot,"sold":sold,"avail":av,"occ":occ,
                "gross_sgd":round(sold*price)}
    with ThreadPoolExecutor(max_workers=12) as pool:
        for fut in as_completed([pool.submit(scan, t) for t in targets]):
            try: shows.append(fut.result())
            except Exception as exc: print("shaw layout warn:", exc)

    # Carnival
    try:
        scraper = build_carnival_session()
        cms = fetch_carnival_movies(scraper)
    except Exception as exc:
        print(f"[carnival] fatal: {exc}", file=sys.stderr); cms = []
    for mv in cms:
        title = (mv.get("title") or "").strip()
        if not (INDIAN_TITLE_RE.search(title) or normalize(title) in indian_norms): continue
        for slot in mv.get("sessionTimes") or []:
            if slot.get("date") != date_str: continue
            cap, price = hall_profile("Golden Mile Tower", [], "Carnival Cinemas")
            so = bool(slot.get("isSoldOut"))
            shows.append({"chain":"Carnival Cinemas","cinema":"Carnival Cinemas Golden Mile Tower",
                          "movie":title,"date":date_str,"time":slot.get("time",""),
                          "total":cap,"sold":cap if so else None,"avail":0 if so else None,
                          "occ":100.0 if so else None,
                          "gross_sgd":round(cap*price) if so else 0})
    return shows


# ── entry-point ───────────────────────────────────────────────────────────
def main():
    today = sgt_today()
    date_str = TARGET_DATE or today
    target_dir = ADVANCE_DIR if date_str > today else BOXOFFICE_DIR

    shows = collect(date_str)
    out = target_dir / f"{date_str.replace('-','')}.json"
    store = load_store(out, date_str)
    for s in shows: upsert_show(store, s)
    save_store(out, store)
    print(f"Wrote {out} — {len(store['shows'])} shows, {out.stat().st_size} bytes")


if __name__ == "__main__":
    main()
