import asyncio, json, os, re, subprocess, time
from pathlib import Path

import feedparser
import requests
from pyrogram import Client
from pyrogram.errors import FloodWait

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL"]
TMDB = os.environ.get("TMDB_KEY", "")
QUALITY = os.environ.get("QUALITY", "720p")
MAX_MB = int(os.environ.get("MAX_MB", "1850"))

FEEDS = ["https://yts.mx/rss", "https://eztvx.to/ezrss.xml"]
STATE = Path("state.json")
DL = Path("dl")
VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}
JUNK = re.compile(r"\[[^\]]*\]|\([^)]*\)|\.(mkv|mp4|avi|mov)$", re.I)
TAGS = re.compile(r"\b(1080p|720p|2160p|4k|x264|x265|hevc|bluray|webrip|web-dl|hdrip|brrip|aac|dts|ddp?5\.1|10bit|hindi|dual|esub|esubs|hq|proper|repack|yts|mx)\b", re.I)

state = json.loads(STATE.read_text()) if STATE.exists() else {"done": [], "sent": 0, "fail": {}}
state.setdefault("fail", {})
START = time.time()

def save():
    STATE.write_text(json.dumps(state, indent=2))

def clean(n):
    n = JUNK.sub(" ", n).replace(".", " ").replace("_", " ")
    n = TAGS.sub(" ", n)
    n = re.sub(r"\b(19|20)\d{2}\b", " ", n)
    return re.sub(r"\s+", " ", n).strip() or "Untitled"

def human(b):
    for u in ("B", "KB", "MB", "GB"):
        if b < 1024:
            return f"{b:.0f} {u}"
        b /= 1024
    return f"{b:.1f} TB"

def matches(name):
    n = name.lower()
    if "cam" in n or "hdts" in n:
        return False
    return QUALITY.lower() in n

def feed_titles():
    out = []
    for url in FEEDS:
        try:
            feed = feedparser.parse(url, agent="Mozilla/5.0")
        except Exception as e:
            print("feed fail", e); continue
        for e in feed.entries:
            title = e.get("title", "")
            if not title or not matches(title):
                continue
            if title in state["done"] or state["fail"].get(title, 0) >= 2:
                continue
            out.append(title)
    return out

def candidates(title):
    q = clean(title)
    try:
        r = requests.get("https://apibay.org/q.php", params={"q": q, "cat": "207"}, timeout=30).json()
    except Exception as e:
        print("search fail", e); return []
    good = []
    for t in r:
        ih = t.get("info_hash", "")
        if not ih or ih == "0" * 40:
            continue
        size = int(t.get("size") or 0)
        seed = int(t.get("seeders") or 0)
        if seed < 15 or size < 150 * 1024 * 1024 or size > 7 * 1024 * 1024 * 1024:
            continue
        good.append({"seed": seed, "title": t["name"], "size": size, "url":
                     f"magnet:?xt=urn:btih:{ih}&dn={t['name']}"
                     "&tr=udp://tracker.opentrackr.org:1337/announce"
                     "&tr=udp://open.stealth.si:80/announce"
                     "&tr=udp://tracker.torrent.eu.org:451/announce"})
    good.sort(key=lambda x: x["seed"], reverse=True)
    return good[:3]

def download(url):
    DL.mkdir(exist_ok=True)
    cmd = ["aria2c", "-x", "16", "-s", "16", "-k", "1M", "--seed-time=0",
           "--file-allocation=none", "--bt-max-peers=80", "--bt-stop-timeout=420",
           "--lowest-speed-limit=20K", "--max-tries=2", "--timeout=40",
           "--summary-interval=60", "-d", str(DL), url]
    subprocess.run(cmd, timeout=5400)
    files = [f for f in DL.rglob("*") if f.suffix.lower() in VIDEO]
    if not files:
        return None
    f = max(files, key=lambda x: x.stat().st_size)
    return f if f.stat().st_size > 100 * 1024 * 1024 else None

def tmdb(name):
    if not TMDB:
        return {}
    tv = bool(re.search(r"s\d{1,2}\s?e\d{1,2}", name, re.I))
    kind = "tv" if tv else "movie"
    try:
        r = requests.get(f"https://api.themoviedb.org/3/search/{kind}",
                         params={"api_key": TMDB, "query": clean(name)}, timeout=25).json()
        if not r.get("results"):
            return {}
        d = r["results"][0]
        det = requests.get(f"https://api.themoviedb.org/3/{kind}/{d['id']}",
                           params={"api_key": TMDB}, timeout=25).json()
        return {"title": d.get("title") or d.get("name"),
                "year": (d.get("release_date") or d.get("first_air_date") or "")[:4],
                "rating": round(d.get("vote_average") or 0, 1),
                "genres": [g["name"] for g in det.get("genres", [])][:3],
                "runtime": det.get("runtime") or 0,
                "poster": f"https://image.tmdb.org/t/p/w500{d['poster_path']}" if d.get("poster_path") else None}
    except Exception as e:
        print("tmdb", e); return {}

def cap(m, f, i, n):
    b = [f"**{m.get('title') or clean(f.name)}**" + (f" ({m['year']})" if m.get("year") else "")]
    if m.get("rating"): b.append(f"Rating {m['rating']}/10")
    if m.get("genres"): b.append(" | ".join(m["genres"]))
    if m.get("runtime"): b.append(f"{m['runtime']} min")
    b.append(f"{QUALITY} | {human(f.stat().st_size)}")
    if n > 1: b.append(f"Part {i}/{n}")
    b.append("_" + " ".join("#" + w for w in re.findall(r"\w+", m.get("title") or "movie")[:3]) + "_")
    return "\n".join(b)

def split(f):
    if f.stat().st_size <= MAX_MB * 1024 * 1024:
        return [f]
    tpl = f.parent / f"{f.stem}__p%03d{f.suffix}"
    subprocess.run(["ffmpeg", "-y", "-i", str(f), "-c", "copy", "-map", "0",
                    "-f", "segment", "-segment_size", f"{MAX_MB}M",
                    "-reset_timestamps", "1", str(tpl)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    parts = sorted(f.parent.glob(f"{f.stem}__p*{f.suffix}"))
    return parts or [f]

async def main():
    if os.environ.get("MAGNET"):
        titles = [os.environ["MAGNET"].split("&dn=")[-1][:120] or "Manual"]
        forced = os.environ["MAGNET"]
    elif os.environ.get("QUERY"):
        titles = [os.environ["QUERY"]]
        forced = None
    else:
        titles = feed_titles()[:2]
        forced = None

    if not titles:
        print("nothing new")
        return

    app = Client("poster", api_id=API_ID, api_hash=API_HASH, bot_token=TOKEN)
    async with app:
        for title in titles:
            if time.time() - START > 4.5 * 3600:
                print("time guard"); return
            cands = [{"url": forced, "title": title, "seed": 99}] if forced else candidates(title)
            if not cands:
                print("no candidates:", title)
                state["fail"][title] = state["fail"].get(title, 0) + 1
                save(); continue

            f = None
            for c in cands:
                print(f"trying ({c['seed']} seeders):", c["title"][:90])
                f = download(c["url"])
                if f:
                    break
            if not f:
                print("all copies failed:", title)
                state["fail"][title] = state["fail"].get(title, 0) + 1
                save(); continue

            m = tmdb(title) or {}
            poster = DL / "_p.jpg"
            if m.get("poster"):
                try: poster.write_bytes(requests.get(m["poster"], timeout=25).content)
                except Exception: pass

            parts = split(f)
            for i, p in enumerate(parts, 1):
                for _ in range(5):
                    try:
                        await app.send_document(
                            CHANNEL, str(p), caption=cap(m, p, i, len(parts)),
                            file_name=p.name, supports_streaming=True,
                            thumb=str(poster) if poster.exists() and i == 1 else None)
                        break
                    except FloodWait as e:
                        await asyncio.sleep(e.value + 3)
                    except Exception as e:
                        print("upload", e); await asyncio.sleep(10)
                await asyncio.sleep(2)
                p.unlink(missing_ok=True)
            f.unlink(missing_ok=True)
            state["done"].append(title)
            state["sent"] += 1
            save()
            print("posted:", title)

asyncio.run(main())
