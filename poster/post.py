#!/usr/bin/env python3
"""Torrent -> Telegram poster. Runs headless in CI."""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import feedparser
import requests
from pyrogram import Client
from pyrogram.errors import FloodWait

# ---------------------------------------------------------------- config
def env(key, default=None):
    val = os.environ.get(key, default)
    if val is None or val == "":
        print(f"FATAL: missing env {key}")
        sys.exit(2)
    return val.strip()

API_ID = int(env("API_ID"))
API_HASH = env("API_HASH")
TOKEN = env("BOT_TOKEN")
CHANNEL = env("CHANNEL")

TMDB = os.environ.get("TMDB_KEY", "").strip()
QUALITY = os.environ.get("QUALITY", "1080p").lower()
MAX_MB = int(os.environ.get("MAX_MB", "1900"))
SERIES = os.environ.get("SERIES", "1") == "1"
LIMIT = max(1, int(os.environ.get("LIMIT", "1")))
MIN_SEED = int(os.environ.get("MIN_SEED", "60"))
MAX_MIN = int(os.environ.get("MAX_MIN", "230"))

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state.json"
DL = ROOT / "dl"

MB = 1024 * 1024
GB = 1024 * MB
MIN_SIZE = 120 * MB
MAX_SIZE = 12 * GB
MAX_BYTES = MAX_MB * MB

VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts"}
ARCHIVE = {".rar", ".zip", ".7z"}

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}

TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://opentracker.io:6969/announce",
    "udp://explodie.org:6969/announce",
]

JUNK = re.compile(r"\[[^\]]*\]|\{[^}]*\}|\([^)]*\)|\.(mkv|mp4|avi|mov|m4v|webm|ts)$", re.I)
TAGS = re.compile(
    r"\b(480p|720p|1080p|2160p|4k|uhd|x264|x265|h264|h265|hevc|avc|bluray|blu-ray|"
    r"webrip|web-dl|webdl|web|hdrip|brrip|bdrip|dvdrip|remux|aac|ac3|eac3|dts|ddp?5\.1|"
    r"dd5\.1|atmos|truehd|flac|10bit|8bit|hdr|hdr10|dovi|hindi|dual|multi|esub|esubs|"
    r"subs|hq|proper|repack|extended|uncut|yts|yify|mx|nf|amzn|dsnp|hmax|atvp)\b", re.I)
BAD = re.compile(r"\b(cam|camrip|hdcam|hdts|telesync|ts|dvdscr|predvd|scr|sample)\b", re.I)
EP = re.compile(r"\bS\d{1,2}\s?E\d{1,2}\b", re.I)

state = {"done": [], "hashes": [], "sent": 0, "fail": {}}
if STATE.exists():
    try:
        state.update(json.loads(STATE.read_text()))
    except Exception as exc:
        print("state unreadable, starting fresh:", exc)
for k in ("done", "hashes"):
    state.setdefault(k, [])
state.setdefault("sent", 0)
state.setdefault("fail", {})

START = time.time()
ERRORS = 0


def elapsed():
    return time.time() - START


def out_of_time(need=0):
    return elapsed() + need > MAX_MIN * 60


def save():
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE)


def have(binary):
    return shutil.which(binary) is not None


def clean(name):
    name = JUNK.sub(" ", name)
    name = name.replace(".", " ").replace("_", " ")
    name = TAGS.sub(" ", name)
    name = EP.sub(" ", name)
    name = re.sub(r"\b(19|20)\d{2}\b", " ", name)
    name = re.sub(r"[^A-Za-z0-9 &'\-:,!?.]", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" -:")
    return name or "Untitled"


def human(size):
    if size < 1024:
        return f"{size:.0f} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"


def magnet(ih, name):
    base = f"magnet:?xt=urn:btih:{ih}&dn={name}"
    return base + "".join(f"&tr={t}" for t in TRACKERS)


def score(name, seed, size, base=0):
    low = name.lower()
    val = base + min(seed, 400)
    if QUALITY in low:
        val += 9000
    elif "1080p" in low:
        val += 1500
    if re.search(r"\b(2160p|4k|uhd)\b", low) and QUALITY != "2160p":
        val -= 2500
    if "remux" in low:
        val -= 1200
    if 700 * MB <= size <= 4 * GB:
        val += 3000
    elif size > 7 * GB:
        val -= 2000
    if "x265" in low or "hevc" in low:
        val += 200
    return val


# ---------------------------------------------------------------- sources
APIBAY = [
    "https://apibay.org",
    "https://apibay.eu",
    "https://apibay.pw",
    "https://thepiratebay10.org/apibay",
]

EZTV = [
    "https://eztvx.to/ezrss.xml",
    "https://eztv.re/ezrss.xml",
    "https://eztv.wf/ezrss.xml",
]


def fetch_json(path):
    for host in APIBAY:
        try:
            res = requests.get(host + path, headers=UA, timeout=30)
            if res.status_code != 200:
                continue
            data = res.json()
            if isinstance(data, list) and data:
                return data
        except Exception as exc:
            print("source", host, type(exc).__name__)
    return []


def accept(title, seed, size):
    if not title or BAD.search(title):
        return False
    if seed < MIN_SEED:
        return False
    if size < MIN_SIZE or size > MAX_SIZE:
        return False
    return True


def movies():
    out = []
    for row in fetch_json("/precompiled/data_top100_207.json"):
        ih = (row.get("info_hash") or "").strip()
        if not ih or set(ih) == {"0"}:
            continue
        name = row.get("name") or ""
        try:
            size = int(row.get("size") or 0)
            seed = int(row.get("seeders") or 0)
        except ValueError:
            continue
        if not accept(name, seed, size):
            continue
        out.append({"title": name, "ih": ih, "url": magnet(ih, name),
                    "seed": seed, "size": size,
                    "score": score(name, seed, size, base=2000)})
    print("movies:", len(out))
    return out


def series():
    if not SERIES:
        return []
    entries = []
    for feed_url in EZTV:
        try:
            feed = feedparser.parse(feed_url, agent=UA["User-Agent"])
            if feed.entries:
                entries = feed.entries
                break
        except Exception as exc:
            print("feed", feed_url, type(exc).__name__)
    out = []
    for entry in entries:
        name = entry.get("title", "")
        url = entry.get("torrent_magneturi") or entry.get("magneturi") or ""
        if not url or not accept(name, 100, 1500 * MB):
            continue
        if QUALITY not in name.lower() and "1080p" not in name.lower():
            continue
        ih = ""
        match = re.search(r"btih:([0-9a-fA-F]{40})", url)
        if match:
            ih = match.group(1).lower()
        out.append({"title": name, "ih": ih, "url": url, "seed": 100,
                    "size": 1500 * MB,
                    "score": score(name, 100, 1500 * MB, base=1000)})
    print("episodes:", len(out))
    return out


def key_of(item):
    return item["ih"].lower() if item.get("ih") else clean(item["title"]).lower()


def pick():
    seen, chosen = set(state["hashes"]), []
    for item in sorted(movies() + series(), key=lambda x: x["score"], reverse=True):
        key = key_of(item)
        if key in seen or item["title"] in state["done"]:
            continue
        if state["fail"].get(key, 0) >= 2:
            continue
        seen.add(key)
        chosen.append(item)
        if len(chosen) >= LIMIT:
            break
    return chosen


def search(term):
    out = []
    for row in fetch_json(f"/q.php?q={requests.utils.quote(term)}&cat=207"):
        ih = (row.get("info_hash") or "").strip()
        if not ih or set(ih) == {"0"}:
            continue
        name = row.get("name") or ""
        size = int(row.get("size") or 0)
        seed = int(row.get("seeders") or 0)
        out.append({"title": name, "ih": ih, "url": magnet(ih, name),
                    "seed": seed, "size": size, "score": score(name, seed, size)})
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:3]


# ---------------------------------------------------------------- transfer
def download(url, workdir):
    workdir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "aria2c",
        "-x", "16", "-s", "16", "-k", "1M",
        "--seed-time=0", "--seed-ratio=0",
        "--file-allocation=none",
        "--bt-max-peers=90",
        "--bt-stop-timeout=240",
        "--bt-tracker-connect-timeout=12",
        "--bt-tracker-timeout=12",
        "--bt-timeout=35",
        "--enable-dht=true", "--enable-peer-exchange=true", "--bt-enable-lpd=true",
        "--dht-listen-port=6881-6999",
        "--auto-file-renaming=false", "--allow-overwrite=true",
        "--lowest-speed-limit=20K",
        "--max-tries=3", "--retry-wait=5", "--timeout=40",
        "--console-log-level=warn", "--summary-interval=45",
        "-d", str(workdir), url,
    ]
    budget = min(3000, max(300, (MAX_MIN * 60) - elapsed() - 300))
    try:
        res = subprocess.run(cmd, timeout=budget)
        if res.returncode != 0:
            print("aria2 exit code", res.returncode)
    except subprocess.TimeoutExpired:
        print("aria2 timed out")
    except FileNotFoundError:
        print("aria2c not installed")
        return None
    return settle(workdir)


def settle(workdir):
    files = [f for f in workdir.rglob("*")
             if f.is_file() and f.suffix.lower() in VIDEO | ARCHIVE]
    if not files:
        return None
    archives = [f for f in files if f.suffix.lower() in ARCHIVE]
    if archives and not any(f.suffix.lower() in VIDEO for f in files):
        for arc in archives:
            extract(arc)
        files = [f for f in workdir.rglob("*") if f.is_file() and f.suffix.lower() in VIDEO]
        if not files:
            return None
    files = [f for f in files if f.suffix.lower() in VIDEO and "sample" not in f.name.lower()] or files
    biggest = max(files, key=lambda f: f.stat().st_size)
    return biggest if biggest.stat().st_size > 60 * MB else None


def extract(archive):
    suffix = archive.suffix.lower()
    if suffix == ".rar" and have("unrar"):
        cmds = [["unrar", "x", "-o+", "-idq", str(archive), str(archive.parent)]]
    elif suffix == ".rar" and have("7z"):
        cmds = [["7z", "x", "-y", f"-o{archive.parent}", str(archive)]]
    elif have("7z"):
        cmds = [["7z", "x", "-y", f"-o{archive.parent}", str(archive)]]
    else:
        cmds = []
    for cmd in cmds:
        try:
            subprocess.run(cmd, timeout=900,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception as exc:
            print("extract", type(exc).__name__)


# ---------------------------------------------------------------- metadata
def tmdb(name):
    if not TMDB:
        return {}
    is_tv = bool(EP.search(name))
    kind = "tv" if is_tv else "movie"
    query = clean(name)
    if not query:
        return {}
    try:
        found = requests.get(
            f"https://api.themoviedb.org/3/search/{kind}",
            params={"api_key": TMDB, "query": query}, timeout=25).json()
        rows = found.get("results") or []
        if not rows:
            return {}
        hit = rows[0]
        detail = requests.get(
            f"https://api.themoviedb.org/3/{kind}/{hit['id']}",
            params={"api_key": TMDB}, timeout=25).json()
        return {
            "title": hit.get("title") or hit.get("name"),
            "year": (hit.get("release_date") or hit.get("first_air_date") or "")[:4],
            "rating": round(hit.get("vote_average") or 0, 1),
            "genres": [g["name"] for g in (detail.get("genres") or [])[:3]],
            "runtime": detail.get("runtime") or 0,
            "poster": (f"https://image.tmdb.org/t/p/w500{hit['poster_path']}"
                       if hit.get("poster_path") else None),
        }
    except Exception as exc:
        print("tmdb", type(exc).__name__)
        return {}


def fetch_poster(url, dest):
    if not url:
        return None
    try:
        res = requests.get(url, headers=UA, timeout=25)
        if res.status_code != 200 or len(res.content) > 190_000:
            return None
        if not res.content.startswith(b"\xff\xd8"):
            return None
        dest.write_bytes(res.content)
        return dest
    except Exception:
        return None


def caption(meta, path, index, total):
    title = (meta.get("title") or clean(path.stem))[:180]
    lines = [title + (f" ({meta['year']})" if meta.get("year") else "")]
    if meta.get("rating"):
        lines.append(f"Rating {meta['rating']}/10")
    if meta.get("genres"):
        lines.append(" | ".join(meta["genres"]))
    if meta.get("runtime"):
        lines.append(f"{meta['runtime']} min")
    lines.append(f"{QUALITY} | {human(path.stat().st_size)}")
    if total > 1:
        lines.append(f"Part {index}/{total}")
    words = re.findall(r"[A-Za-z0-9]+", title)[:3]
    if words:
        lines.append(" ".join("#" + w for w in words))
    return "\n".join(lines)[:1024]


# ---------------------------------------------------------------- splitting
def split(path):
    if path.stat().st_size <= MAX_BYTES:
        return [path]
    fmt = "matroska" if path.suffix.lower() == ".mkv" else "mp4"
    tpl = path.parent / (path.stem + "__part%03d" + path.suffix)
    cmd = [
        "ffmpeg", "-y", "-i", str(path),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c", "copy", "-f", "segment",
        "-segment_format", fmt,
        "-segment_size", str(MAX_MB) + "M",
        "-reset_timestamps", "1", str(tpl),
    ]
    try:
        subprocess.run(cmd, timeout=2400,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        print("ffmpeg not installed")
    except subprocess.TimeoutExpired:
        print("ffmpeg timed out")
    parts = sorted(path.parent.glob(path.stem + "__part*" + path.suffix))
    parts = [p for p in parts if p.stat().st_size > 0]
    if len(parts) < 2:
        print("split produced nothing usable")
        return [path]
    if any(p.stat().st_size > MAX_BYTES for p in parts):
        print("a part still exceeds MAX_MB")
        return [path]
    return parts


def safe_name(name):
    name = re.sub(r"[^A-Za-z0-9 ._\-()\[\]]", "_", name)
    return name[:120] or "file"


# ---------------------------------------------------------------- upload
async def send_part(app, part, meta, index, total, poster):
    text = caption(meta, part, index, total)
    for attempt in range(6):
        kwargs = {
            "caption": text,
            "file_name": safe_name(part.name),
            "supports_streaming": True,
            "parse_mode": None,
        }
        if poster and index == 1 and attempt < 2:
            kwargs["thumb"] = str(poster)
        try:
            await app.send_document(CHANNEL, str(part), **kwargs)
            print(f"part {index}/{total} sent")
            return True
        except FloodWait as exc:
            print("flood wait", exc.value)
            await asyncio.sleep(exc.value + 3)
        except Exception as exc:
            print(f"upload {index} attempt {attempt + 1}:", type(exc).__name__, str(exc)[:180])
            await asyncio.sleep(6 + attempt * 4)
    return False


def cleanup(path):
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        parent = path.parent
        if parent != DL and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except Exception:
        pass


# ---------------------------------------------------------------- main
async def main():
    global ERRORS

    for binary in ("aria2c", "ffmpeg"):
        if not have(binary):
            print(f"FATAL: {binary} missing on PATH")
            sys.exit(3)

    forced = os.environ.get("MAGNET", "").strip()
    term = os.environ.get("QUERY", "").strip()

    if forced:
        match = re.search(r"btih:([0-9a-fA-F]{40})", forced)
        ih = match.group(1).lower() if match else ""
        items = [{"title": forced.split("&dn=")[-1][:140] or "Manual", "ih": ih, "url": forced}]
    elif term:
        items = search(term)
        if not items:
            print("nothing found for", term)
            return
    else:
        items = pick()
        if not items:
            print("nothing new to post")
            return

    app = Client("poster", api_id=API_ID, api_hash=API_HASH, bot_token=TOKEN)
    async with app:
        me = await app.get_me()
        print("bot:", me.username)
        try:
            chat = await app.get_chat(CHANNEL)
            print("target:", chat.title)
        except Exception as exc:
            print("CHANNEL FAILED:", type(exc).__name__, str(exc)[:200])
            sys.exit(1)
        try:
            await app.send_message(CHANNEL, "run started")
        except Exception as exc:
            print("SEND FAILED:", type(exc).__name__, str(exc)[:200])
            sys.exit(1)

        for item in items:
            if out_of_time(420):
                print("time budget reached")
                return

            key = key_of(item)
            print("downloading:", item["title"][:90])
            workdir = DL / (key[:24] or str(int(time.time())))
            file = download(item["url"], workdir)

            if not file:
                print("download failed:", item["title"])
                state["fail"][key] = state["fail"].get(key, 0) + 1
                save()
                ERRORS += 1
                cleanup(workdir)
                continue

            meta = tmdb(item["title"]) or {}
            poster = None
            if meta.get("poster"):
                poster = fetch_poster(meta["poster"], workdir / "_poster.jpg")

            parts = split(file)
            print(f"uploading {len(parts)} part(s), {human(file.stat().st_size)} total")

            ok = True
            for index, part in enumerate(parts, 1):
                if out_of_time(120):
                    print("time budget reached mid-upload")
                    ok = False
                    break
                if not await send_part(app, part, meta, index, len(parts), poster):
                    ok = False
                    break
                await asyncio.sleep(2)
                if len(parts) > 1:
                    part.unlink(missing_ok=True)

            if ok:
                state["done"].append(item["title"])
                if key not in state["hashes"]:
                    state["hashes"].append(key)
                state["fail"].pop(key, None)
                state["sent"] += 1
                save()
                print("posted:", item["title"])
            else:
                print("upload failed, retrying next run")
                state["fail"][key] = state["fail"].get(key, 0) + 1
                save()
                ERRORS += 1

            cleanup(workdir)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(130)
    if ERRORS and not state["sent"]:
        sys.exit(1)
