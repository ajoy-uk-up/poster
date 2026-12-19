import asyncio, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

import feedparser
import requests
from pyrogram import Client, enums
from pyrogram.errors import FloodWait

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL"].strip()
TMDB = os.environ.get("TMDB_KEY", "")
QUALITY = os.environ.get("QUALITY", "720p")
MAX_MB = int(os.environ.get("MAX_MB", "900"))
SERIES = os.environ.get("SERIES", "1") == "1"
LIMIT = int(os.environ.get("LIMIT", "3"))

STATE = Path("state.json")
DL = Path("dl").absolute()
QB = "http://127.0.0.1:8080"
VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}
JUNK = re.compile(r"\[[^\]]*\]|\([^)]*\)|\.(mkv|mp4|avi|mov)$", re.I)
TAGS = re.compile(r"\b(1080p|720p|2160p|4k|x264|x265|hevc|bluray|webrip|web-dl|hdrip|brrip|aac|dts|ddp?5\.1|10bit|hindi|dual|esub|esubs|hq|proper|repack|yts|mx)\b", re.I)
BAD = re.compile(r"\b(cam|hdcam|hdts|telesync|dvdscr|predvd|sample)\b", re.I)
IH = re.compile(r"btih:([A-Fa-f0-9]{40}|[A-Za-z2-7]{32})")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}

TRACKERS = [
    "https://tracker.gbitt.info/announce",
    "https://tracker.tamersunion.org:443/announce",
    "https://tracker1.520.jp:443/announce",
    "https://tracker.imgoingto.icu:443/announce",
    "http://tracker.openbittorrent.com:80/announce",
    "http://tracker.opentrackr.org:1337/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.dstud.io:6969/announce",
]

try:
    state = json.loads(STATE.read_text())
except Exception:
    state = {"done": [], "sent": 0, "fail": {}}
state.setdefault("fail", {})
START = time.time()
ERRORS = 0
QB_OK = False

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

def magnet(ih, name):
    return "magnet:?xt=urn:btih:" + ih + "&dn=" + name + "".join("&tr=" + t for t in TRACKERS)

def score(name, seed, base=0):
    s = base + seed
    if QUALITY.lower() in name.lower():
        s += 8000
    return s

def parse(data, base):
    out = []
    for t in data:
        ih = (t.get("info_hash") or "").upper()
        if not ih or ih == "0" * 40:
            continue
        name = t.get("name") or ""
        if not name or BAD.search(name):
            continue
        size = int(t.get("size") or 0)
        seed = int(t.get("seeders") or 0)
        if seed < 40 or size < 150 * 1024 * 1024 or size > 9 * 1024 * 1024 * 1024:
            continue
        out.append({"title": name, "ih": ih, "url": magnet(ih, name),
                    "seed": seed, "score": score(name, seed, base)})
    return out

def movies():
    sources = [
        ("https://apibay.org/precompiled/data_top100_207.json", None),
        ("https://apibay.org/q.php", {"q": "", "cat": "207"}),
        ("https://apibay.org/q.php", {"q": "2026", "cat": "207"}),
    ]
    for url, params in sources:
        try:
            r = requests.get(url, params=params, headers=UA, timeout=30)
            print("source:", url.rsplit("/", 1)[-1], r.status_code, len(r.content))
            j = r.json()
            if isinstance(j, list) and j:
                out = parse(j, 6000)
                print(f"movies found: {len(out)}")
                return out
        except Exception as e:
            print("source fail:", type(e).__name__, str(e)[:80])
    print("all movie sources failed")
    return []

def series():
    if not SERIES:
        return []
    try:
        feed = feedparser.parse("https://eztvx.to/ezrss.xml", agent=UA["User-Agent"])
    except Exception as e:
        print("eztv fail:", e); return []
    out = []
    for e in feed.entries:
        name = e.get("title", "")
        url = e.get("torrent_magneturi") or ""
        if not name or not url or BAD.search(name):
            continue
        if "720p" not in name and "1080p" not in name:
            continue
        m = IH.search(url)
        out.append({"title": name, "ih": m.group(1).upper() if m else "",
                    "url": url, "seed": 100, "score": score(name, 100)})
    print(f"episodes found: {len(out)}")
    return out

def pick():
    pool = movies() + series()
    seen, out = set(), []
    for c in sorted(pool, key=lambda x: x["score"], reverse=True):
        key = clean(c["title"]).lower()
        if key in seen:
            continue
        seen.add(key)
        if c["title"] in state["done"] or state["fail"].get(c["title"], 0) >= 2:
            continue
        out.append(c)
        if len(out) >= LIMIT:
            break
    return out

def qb_start():
    global QB_OK
    conf = Path.home() / ".config/qBittorrent/qBittorrent.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(
        "[LegalNotice]\nAccepted=true\n\n"
        "[Preferences]\n"
        "WebUI\\Port=8080\n"
        "WebUI\\LocalHostAuth=false\n"
        "WebUI\\CSRFProtection=false\n"
        f"Downloads\\SavePath={DL}\n"
        "Downloads\\DiskWriteCacheSize=64\n"
        "BitTorrent\\MaxActiveDownloads=5\n"
        "BitTorrent\\MaxActiveTorrents=5\n"
        "Connection\\PortRangeMin=6881\n"
        "Connection\\UPnP=true\n")
    DL.mkdir(exist_ok=True)
    try:
        subprocess.Popen(["qbittorrent-nox", "-d"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print("qb start fail:", type(e).__name__)
        return False
    for _ in range(40):
        try:
            if requests.get(QB + "/api/v2/app/version", timeout=3).status_code == 200:
                QB_OK = True
                print("qbittorrent ready")
                return True
        except Exception:
            pass
        time.sleep(1)
    print("qbittorrent did not start")
    return False

def qb_download(item):
    print("adding torrent")
    try:
        requests.post(QB + "/api/v2/torrents/add",
                      data={"urls": item.get("url", ""), "savepath": str(DL)}, timeout=30)
    except Exception as e:
        print("qb add fail:", type(e).__name__)
        return None
    time.sleep(6)

    try:
        hashes = [t["hash"] for t in requests.get(QB + "/api/v2/torrents/info", timeout=20).json()]
        for h in hashes:
            requests.post(QB + "/api/v2/torrents/addTrackers",
                          data={"hash": h, "urls": "\n".join(TRACKERS)}, timeout=20)
        if hashes:
            requests.post(QB + "/api/v2/torrents/reannounce",
                          data={"hashes": "|".join(hashes)}, timeout=20)
        print("trackers added, reannounced")
    except Exception as e:
        print("tracker add fail:", type(e).__name__)

    t0 = time.time()
    last = -1
    stall = 0
    while time.time() - t0 < 900:
        try:
            info = requests.get(QB + "/api/v2/torrents/info", timeout=20).json()
        except Exception:
            info = []
        if info:
            t = info[0]
            pct = int(float(t.get("progress", 0)) * 100)
            if pct != last:
                print(f"{pct}% peers={t.get('num_leechs', 0)} seeds={t.get('num_seeds', 0)} "
                      f"down={int(t.get('dlspeed', 0)) // 1024}KB/s state={t.get('state')}")
                last = pct
            if float(t.get("progress", 0)) >= 1:
                print("download complete")
                return t
            if int(t.get("dlspeed", 0)) == 0:
                stall += 1
            else:
                stall = 0
            if stall > 15:
                print("stalled 150s")
                break
        time.sleep(10)
    return None

def qb_files(t):
    p = Path(t.get("content_path") or "")
    files = []
    if p.is_dir():
        files = [f for f in p.rglob("*") if f.suffix.lower() in VIDEO]
    elif p.is_file() and p.suffix.lower() in VIDEO:
        files = [p]
    if not files:
        files = [f for f in DL.rglob("*") if f.suffix.lower() in VIDEO]
    if not files:
        return None
    return max(files, key=lambda x: x.stat().st_size)

def qb_clean():
    try:
        for t in requests.get(QB + "/api/v2/torrents/info", timeout=20).json():
            requests.post(QB + "/api/v2/torrents/delete",
                          data={"hashes": t["hash"], "deleteFiles": "false"}, timeout=20)
    except Exception:
        pass

def dl_aria2(item):
    print("using aria2 fallback")
    DL.mkdir(exist_ok=True)
    cmd = ["aria2c", "-x", "16", "-s", "16", "-k", "1M", "--seed-time=0",
           "--file-allocation=none", "--bt-max-peers=100", "--bt-stop-timeout=240",
           "--enable-dht=true", "--enable-peer-exchange=true",
           "--bt-tracker-connect-timeout=15", "--bt-tracker-timeout=15",
           "-d", str(DL), item.get("url", "")]
    try:
        subprocess.run(cmd, timeout=1200)
    except subprocess.TimeoutExpired:
        print("aria2 timeout")
    if list(DL.glob("*.aria2")):
        return None
    files = [f for f in DL.rglob("*") if f.suffix.lower() in VIDEO]
    if not files:
        return None
    f = max(files, key=lambda x: x.stat().st_size)
    return f if f.stat().st_size > 100 * 1024 * 1024 else None

def download(item):
    if QB_OK:
        t = qb_download(item)
        if t:
            f = qb_files(t)
            qb_clean()
            if f:
                return f
        qb_clean()
    return dl_aria2(item)

def tmdb(name):
    if not TMDB:
        return {}
    tv = bool(re.search(r"s\d{1,2}\s?e\d{1,2}", name, re.I))
    kind = "tv" if tv else "movie"
    try:
        r = requests.get(f"https://api.themoviedb.org/3/search/{kind}",
                         params={"api_key": TMDB, "query": clean(name)},
                         headers=UA, timeout=25).json()
        if not r.get("results"):
            return {}
        d = r["results"][0]
        det = requests.get(f"https://api.themoviedb.org/3/{kind}/{d['id']}",
                           params={"api_key": TMDB}, headers=UA, timeout=25).json()
        return {"title": d.get("title") or d.get("name"),
                "year": (d.get("release_date") or d.get("first_air_date") or "")[:4],
                "rating": round(d.get("vote_average") or 0, 1),
                "genres": [g["name"] for g in det.get("genres", [])[:3]],
                "runtime": det.get("runtime") or 0,
                "poster": f"https://image.tmdb.org/t/p/w500{d['poster_path']}" if d.get("poster_path") else None}
    except Exception as e:
        print("tmdb", e); return {}

def cap(m, f, i, n):
    b = [m.get("title") or clean(f.name)]
    if m.get("year"): b[0] += f" ({m['year']})"
    if m.get("rating"): b.append(f"Rating: {m['rating']}/10")
    if m.get("genres"): b.append(" | ".join(m["genres"]))
    if m.get("runtime"): b.append(f"{m['runtime']} min")
    b.append(f"{QUALITY} | {human(f.stat().st_size)}")
    if n > 1: b.append(f"Part {i}/{n}")
    b.append(" ".join("#" + w for w in re.findall(r"\w+", m.get("title") or "movie")[:3]))
    return "\n".join(b)

def split(f):
    if f.stat().st_size <= MAX_MB * 1024 * 1024:
        return [f]
    print("splitting big file...")
    tpl = f.parent / f"{f.stem}__p%03d{f.suffix}"
    subprocess.run(["ffmpeg", "-y", "-i", str(f), "-c", "copy", "-map", "0",
                    "-f", "segment", "-segment_size", f"{MAX_MB}M",
                    "-reset_timestamps", "1", str(tpl)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    parts = sorted(f.parent.glob(f"{f.stem}__p*{f.suffix}"))
    if not parts:
        print("split failed, sending whole file")
        return [f]
    print("parts:", len(parts))
    return parts

async def send_part(app, p, m, i, n, poster):
    cap_text = cap(m, p, i, n)
    for attempt in range(6):
        kw = {"caption": cap_text, "file_name": p.name, "supports_streaming": True}
        if attempt < 2 and poster and poster.exists() and i == 1:
            kw["thumb"] = str(poster)
        if attempt >= 4:
            kw.pop("caption", None)
        try:
            await app.send_document(CHANNEL, str(p), **kw)
            print("part", i, "sent")
            return True
        except FloodWait as e:
            print("flood wait", e.value)
            await asyncio.sleep(e.value + 3)
        except Exception as e:
            print("upload", i, "attempt", attempt + 1, type(e).__name__, str(e)[:200])
            await asyncio.sleep(8)
    return False

async def main():
    global ERRORS
    forced = os.environ.get("MAGNET", "").strip()
    query = os.environ.get("QUERY", "").strip()

    print("disk free:", human(shutil.disk_usage("/").free))
    qb_start()

    app = Client("poster", api_id=API_ID, api_hash=API_HASH, bot_token=TOKEN,
                 parse_mode=enums.ParseMode.DISABLED)
    async with app:
        me = await app.get_me()
        print("bot:", me.username)
        try:
            chat = await app.get_chat(CHANNEL)
            print("target:", chat.title, "|", chat.type)
        except Exception as e:
            print("CHANNEL FAILED:", type(e).__name__, str(e)[:200])
            sys.exit(1)
        try:
            await app.send_message(CHANNEL, "setup test")
            print("test message OK")
        except Exception as e:
            print("SEND FAILED:", type(e).__name__, str(e)[:200])
            sys.exit(1)

        if forced:
            m = IH.search(forced)
            items = [{"title": forced.split("&dn=")[-1][:120] or "Manual",
                      "ih": m.group(1).upper() if m else "", "url": forced}]
        elif query:
            try:
                r = requests.get("https://apibay.org/q.php",
                                 params={"q": query, "cat": "207"},
                                 headers=UA, timeout=30).json()
            except Exception as e:
                print("search fail:", e); sys.exit(1)
            r = [x for x in r if x.get("info_hash") and x["info_hash"] != "0" * 40][:3]
            items = [{"title": x["name"], "ih": x["info_hash"].upper(),
                      "url": magnet(x["info_hash"].upper(), x["name"])} for x in r]
            if not items:
                print("nothing found for", query); return
        else:
            items = pick()
            if not items:
                print("nothing new"); return

        posted = False
        fb = False
        for it in items:
            if time.time() - START > 4.5 * 3600:
                print("time guard"); return
            print("downloading:", it["title"][:90])
            f = download(it)
            if not f:
                print("download failed:", it["title"])
                state["fail"][it["title"]] = state["fail"].get(it["title"], 0) + 1
                save(); ERRORS += 1; continue

            print("downloaded:", human(f.stat().st_size))
            m = tmdb(it["title"]) or {}
            poster = DL / "_p.jpg"
            if m.get("poster"):
                try: poster.write_bytes(requests.get(m["poster"], headers=UA, timeout=25).content)
                except Exception: pass

            parts = split(f)
            print(f"uploading {len(parts)} part(s)")
            ok = True
            for i, p in enumerate(parts, 1):
                if not await send_part(app, p, m, i, len(parts), poster):
                    ok = False
                    break
                await asyncio.sleep(2)
                p.unlink(missing_ok=True)
            f.unlink(missing_ok=True)

            if ok:
                state["done"].append(it["title"])
                state["sent"] += 1
                save()
                print("posted:", it["title"])
                posted = True
                break
            print("upload failed for this title, trying next")
            ERRORS += 1

        if not posted and items:
            first = items[0]
            try:
                await app.send_message(
                    CHANNEL,
                    f"Could not finish the download this time.\n\n"
                    f"{first['title']}\n\n{first.get('url','')}")
                print("posted magnet as fallback")
                fb = True
            except Exception as e:
                print("fallback post failed:", type(e).__name__)

    if ERRORS and not fb:
        sys.exit(1)

asyncio.run(main())
