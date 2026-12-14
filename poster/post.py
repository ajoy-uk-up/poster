import asyncio, json, os, re, subprocess, sys, time
from pathlib import Path

import feedparser
import requests
from pyrogram import Client
from pyrogram.errors import FloodWait

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL"].strip()
TMDB = os.environ.get("TMDB_KEY", "")
QUALITY = os.environ.get("QUALITY", "1080p")
MAX_MB = int(os.environ.get("MAX_MB", "1850"))
SERIES = os.environ.get("SERIES", "1") == "1"
LIMIT = int(os.environ.get("LIMIT", "1"))
MIN_SEED = int(os.environ.get("MIN_SEED", "60"))
MIN_MB = int(os.environ.get("MIN_MB", "700"))
MAX_GB = int(os.environ.get("MAX_GB", "8"))
BUDGET = float(os.environ.get("TIME_BUDGET_H", "4.5")) * 3600

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state.json"
DL = ROOT / "dl"
SESSION = ROOT / "session"

VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts", ".m2ts"}
ARCHIVE = {".rar", ".zip", ".7z", ".r00"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
JUNK = re.compile(r"\[[^\]]*\]|\([^)]*\)|\.(mkv|mp4|avi|mov|m4v|webm|ts|rar|zip|7z)$", re.I)
TAGS = re.compile(
    r"\b(1080p|720p|2160p|480p|4k|uhd|x264|x265|h\.?264|h\.?265|hevc|avc|bluray|blu-ray|"
    r"webrip|web-dl|webdl|hdrip|brrip|dvdrip|remux|aac|ac3|eac3|dts(-hd)?|truehd|atmos|"
    r"ddp?5\.1|dd\+?5\.1|ddp?7\.1|10bit|8bit|hindi|dual|esub|esubs|hq|proper|repack|"
    r"extended|unrated|internal|yts|yify|mx|psa|rarbg)\b", re.I)
BAD = re.compile(r"\b(cam|hdcam|hdts|telesync|tsrip|dvdscr|predvd|sample|screener)\b", re.I)

TRACKERS = ",".join([
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.dler.org:6969/announce",
])

DL.mkdir(exist_ok=True)
SESSION.mkdir(exist_ok=True)

if STATE.exists():
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
else:
    state = {}
state.setdefault("done", [])
state.setdefault("hashes", [])
state.setdefault("sent", 0)
state.setdefault("fail", {})

START = time.time()
ERRORS = 0


def save():
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE)


def clean(n):
    n = JUNK.sub(" ", n).replace(".", " ").replace("_", " ").replace("-", " ")
    n = TAGS.sub(" ", n)
    n = re.sub(r"\b(19|20)\d{2}\b", " ", n)
    return re.sub(r"\s+", " ", n).strip() or "Untitled"


def human(b):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return f"{b:.1f} {u}" if u in ("KB", "MB", "GB", "TB") else f"{b:.0f} {u}"
        b /= 1024
    return f"{b:.1f} PB"


def magnet(ih, name):
    return f"magnet:?xt=urn:btih:{ih}&dn={requests.utils.quote(name)}&tr={TRACKERS.replace(',', '&tr=')}"


def score(name, seed, base=0):
    s = base + min(seed, 600) * 4
    if QUALITY.lower() in name.lower():
        s += 8000
    if re.search(r"\b(bluray|remux)\b", name, re.I):
        s += 300
    return s


def biggest_video(root):
    files = [f for f in root.rglob("*") if f.is_file() and f.suffix.lower() in VIDEO]
    return max(files, key=lambda x: x.stat().st_size) if files else None


def movies():
    out = []
    try:
        r = requests.get("https://apibay.org/precompiled/data_top100_207.json",
                         timeout=30, headers=UA)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, list):
            raise ValueError("not a list")
    except Exception as e:
        print("apibay fail:", type(e).__name__, str(e)[:120])
        return []
    for t in data:
        ih = (t.get("info_hash") or "").lower()
        if not ih or ih == "0" * 40:
            continue
        name = t.get("name") or ""
        if not name or BAD.search(name):
            continue
        try:
            size = int(t.get("size") or 0)
            seed = int(t.get("seeders") or 0)
        except ValueError:
            continue
        if seed < MIN_SEED or size < MIN_MB * 1024 * 1024 or size > MAX_GB * 1024 ** 3:
            continue
        pen = int(max(0.0, size / 1024 ** 3 - 2.5) * 400)
        out.append({"title": name, "hash": ih, "url": magnet(ih, name), "seed": seed,
                    "score": score(name, seed, 3000) - pen})
    print("movies found:", len(out))
    return out


def series():
    if not SERIES:
        return []
    feed = None
    for host in ("eztvx.to", "eztv.re", "eztv.wf"):
        try:
            f = feedparser.parse(f"https://{host}/ezrss.xml", agent=UA["User-Agent"])
            if f.entries:
                feed = f
                break
        except Exception as e:
            print("eztv", host, type(e).__name__)
    if not feed:
        print("eztv fail: no entries")
        return []
    out = []
    for e in feed.entries:
        name = e.get("title") or ""
        url = e.get("torrent_magneturi") or ""
        if not name or not url or BAD.search(name):
            continue
        if "720p" not in name and "1080p" not in name and "2160p" not in name:
            continue
        ih = ""
        m = re.search(r"btih:([0-9a-fA-F]{40})", url)
        if m:
            ih = m.group(1).lower()
        out.append({"title": name, "hash": ih, "url": url, "seed": 100, "score": score(name, 100)})
    print("episodes found:", len(out))
    return out


def pick():
    pool = movies() + series()
    if not pool:
        return []
    done = set(state["done"])
    hashes = set(state["hashes"])
    seen, out = set(), []
    for c in sorted(pool, key=lambda x: x["score"], reverse=True):
        key = clean(c["title"]).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        if c["title"] in done or c.get("hash") in hashes:
            continue
        if state["fail"].get(c["title"], 0) >= 2:
            continue
        out.append(c)
        if len(out) >= LIMIT:
            break
    return out


def extract(f):
    out = f.parent / (f.stem + "_x")
    out.mkdir(exist_ok=True)
    for cmd in (["7z", "x", "-y", f"-o{out}", str(f)],
                ["unrar", "x", "-y", str(f), str(out) + "/"]):
        try:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)
            if r.returncode == 0 and biggest_video(out):
                return out
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return None


def download(url):
    for old in DL.glob("*"):
        if old.is_file():
            old.unlink(missing_ok=True)
    cmd = ["aria2c", "-x", "16", "-s", "16", "-k", "1M", "--seed-time=0",
           "--file-allocation=none", "--bt-max-peers=80", "--bt-stop-timeout=300",
           "--bt-tracker-connect-timeout=10", "--bt-timeout=30",
           "--enable-dht=true", "--bt-enable-lpd=true", f"--bt-tracker={TRACKERS}",
           "--lowest-speed-limit=20K", "--max-tries=2", "--timeout=40",
           "--summary-interval=60", "--console-log-level=warn",
           "-d", str(DL), url]
    try:
        r = subprocess.run(cmd, timeout=3600)
        if r.returncode != 0:
            print("aria2 exit:", r.returncode)
    except subprocess.TimeoutExpired:
        print("aria2 timeout")
    except FileNotFoundError:
        print("aria2 NOT INSTALLED")
        return None

    f = biggest_video(DL)
    if not f:
        arch = [x for x in DL.rglob("*") if x.is_file() and x.suffix.lower() in ARCHIVE]
        if arch:
            src = max(arch, key=lambda x: x.stat().st_size)
            d = extract(src)
            if d:
                src.unlink(missing_ok=True)
                f = biggest_video(d)
    if not f:
        print("no video file after download")
        return None
    if f.stat().st_size < 100 * 1024 * 1024:
        print("too small:", human(f.stat().st_size))
        return None
    return f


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
                "genres": [g["name"] for g in det.get("genres", [])[:3]],
                "runtime": det.get("runtime") or 0,
                "poster": f"https://image.tmdb.org/t/p/w500{d['poster_path']}" if d.get("poster_path") else None}
    except Exception as e:
        print("tmdb:", type(e).__name__)
        return {}


def fetch_poster(url):
    p = DL / "_p.jpg"
    if not url:
        return None
    try:
        r = requests.get(url, timeout=25, headers=UA)
        if r.status_code != 200 or len(r.content) < 2000 or not r.content[:3] == b"\xff\xd8\xff":
            return None
        if len(r.content) > 195_000:
            return None
        p.write_bytes(r.content)
        return p
    except Exception:
        return None


def cap(m, f, i, n):
    title = m.get("title") or clean(f.name)
    b = [title + (f" ({m['year']})" if m.get("year") else "")]
    if m.get("rating"):
        b.append(f"Rating {m['rating']}/10")
    if m.get("genres"):
        b.append(" | ".join(m["genres"]))
    if m.get("runtime"):
        b.append(f"{m['runtime']} min")
    b.append(f"{QUALITY} | {human(f.stat().st_size)}")
    if n > 1:
        b.append(f"Part {i}/{n}")
    tags = re.findall(r"[A-Za-z0-9]+", title)[:3]
    if tags:
        b.append(" ".join("#" + w for w in tags))
    return "\n".join(b)[:1024]


def split(f):
    limit = MAX_MB * 1024 * 1024
    if f.stat().st_size <= limit:
        return [f]
    tpl = f.parent / f"{f.stem}__p%03d{f.suffix}"
    try:
        subprocess.run(["ffmpeg", "-y", "-i", str(f), "-map", "0:v:0", "-map", "0:a:0?",
                        "-c", "copy", "-f", "segment", "-segment_size", f"{MAX_MB}M",
                        "-reset_timestamps", "1", str(tpl)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3600)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        print("ffmpeg:", type(e).__name__)
    parts = sorted(f.parent.glob(f"{f.stem}__p*{
