"""Download TikTok / X / Instagram posts into Telegram-ready files.

yt-dlp handles videos (best for format selection and merging). gallery-dl
handles what yt-dlp can't: photo posts, TikTok slideshows, mixed carousels.
Everything here is blocking; the bot calls it via asyncio.to_thread.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp

log = logging.getLogger("downloader")

URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*"
    r"(?:tiktok\.com|twitter\.com|x\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|instagram\.com)"
    r"/[^\s<>\"']+",
    re.IGNORECASE,
)

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
VIDEO_EXT = {".mp4", ".mov", ".webm", ".m4v", ".mkv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus"}
MAX_ITEMS = 20


# ---- links ---------------------------------------------------------------

def find_urls(text: str) -> list[str]:
    """Supported URLs in the text, de-duplicated, in order."""
    seen: dict[str, None] = {}
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(").,!?]")
        # fxtwitter & co. are embed mirrors of X: fetch from X itself.
        url = re.sub(r"//(?:www\.)?(?:fxtwitter|vxtwitter|fixupx)\.com", "//x.com", url, flags=re.I)
        seen.setdefault(url, None)
    return list(seen)


def platform(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    if "tiktok" in host:
        return "tiktok"
    if "instagram" in host:
        return "instagram"
    return "x"


def cache_key(url: str) -> str:
    """Stable key so different spellings of one post share a cache entry."""
    parts = urlsplit(url)
    host = re.sub(r"^(www|m|mobile)\.", "", parts.netloc.lower())
    path = parts.path.rstrip("/")
    if host in ("twitter.com", "x.com"):
        m = re.search(r"/status(?:es)?/(\d+)", path)
        if m:
            return f"x:{m.group(1)}"
    if host == "instagram.com":
        m = re.search(r"/(?:p|reels?|tv)/([\w-]+)", path)
        if m:
            return f"ig:{m.group(1)}"
    if "tiktok.com" in host:
        m = re.search(r"/(?:video|photo)/(\d+)", path)
        if m:
            return f"tt:{m.group(1)}"
    return f"{host}{path}"  # short links (vm.tiktok.com/xyz) etc.


# ---- results -------------------------------------------------------------

@dataclass
class Media:
    path: Path
    kind: str  # video | photo | audio
    width: int | None = None
    height: int | None = None
    duration: int | None = None


@dataclass
class Result:
    items: list[Media]
    tmp: tempfile.TemporaryDirectory
    title: str = ""
    uploader: str | None = None
    webpage_url: str = ""
    skipped_large: int = 0
    notes: list[str] = field(default_factory=list)

    def cleanup(self) -> None:
        self.tmp.cleanup()


class DownloadFailed(Exception):
    """reason is one of: login, notfound, too_large, nomedia, unsupported, error"""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def _classify(msg: str) -> str:
    m = msg.lower()
    if any(s in m for s in ("login", "log in", "cookies", "private", "rate-limit", "rate limit",
                            "age-restricted", "sensitive", "authenticat", "401", "403")):
        return "login"
    if any(s in m for s in ("404", "not found", "does not exist", "deleted", "unavailable",
                            "removed")):
        return "notfound"
    if any(s in m for s in ("no video", "no media", "empty media", "nothing to download")):
        return "nomedia"
    if "unsupported url" in m:
        return "unsupported"
    return "error"


# ---- helpers ------------------------------------------------------------

def _probe(path: Path) -> tuple[int | None, int | None, int | None]:
    """(width, height, duration) via ffprobe; Nones if unavailable."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, None, None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout
        data = json.loads(out or "{}")
        s = (data.get("streams") or [{}])[0]
        dur = (data.get("format") or {}).get("duration")
        return s.get("width"), s.get("height"), int(float(dur)) if dur else None
    except Exception:
        return None, None, None


def _to_jpeg(path: Path) -> Path:
    """Telegram photos must be JPEG/PNG; convert webp/heic where ffmpeg can."""
    if path.suffix.lower() in (".jpg", ".jpeg", ".png"):
        return path
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return path
    out = path.with_suffix(".jpg")
    r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(path), str(out)],
                       capture_output=True, timeout=60)
    return out if r.returncode == 0 and out.exists() else path


def _private_cookies(cookies: str | None, workdir: Path) -> str | None:
    """Per-job writable copy: yt-dlp/gallery-dl write cookies back on exit, the
    original may be read-only (Render secret files, :ro mounts), and parallel
    jobs must not write the same file."""
    if not cookies or not Path(cookies).is_file():
        return None
    dst = workdir / "cookies.txt"
    shutil.copyfile(cookies, dst)
    return str(dst)


# ---- yt-dlp -------------------------------------------------------------

class _QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): log.debug("yt-dlp: %s", msg)
    def error(self, msg): log.debug("yt-dlp: %s", msg)


def _ytdlp_opts(workdir: Path, cookies: str | None, max_bytes: int, max_height: int) -> dict:
    limit = f"{max_bytes // (1024 * 1024)}M"
    opts = {
        "outtmpl": str(workdir / "%(playlist_index)s_%(id)s.%(ext)s"),
        "format": (
            f"bv*[height<={max_height}][filesize<{limit}]+ba/b[height<={max_height}][filesize<{limit}]"
            f"/bv*[height<={max_height}][filesize_approx<{limit}]+ba"
            f"/b[height<={max_height}][filesize_approx<{limit}]"
            f"/bv*[height<={max_height}]+ba/b[height<={max_height}]/bv*+ba/b"
        ),
        # H.264 + MP4 plays inline on every Telegram client.
        "format_sort": [f"res:{max_height}", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "merge_output_format": "mp4",
        "playlist_items": f"1-{MAX_ITEMS}",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QuietLogger(),
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
    }
    if cookies and Path(cookies).is_file():
        opts["cookiefile"] = cookies
    return opts


def _ytdlp(url: str, workdir: Path, cookies: str | None, max_bytes: int,
           max_height: int = 1080) -> Result | None:
    with yt_dlp.YoutubeDL(_ytdlp_opts(workdir, cookies, max_bytes, max_height)) as ydl:
        info = ydl.extract_info(url, download=True)
    if not info:
        return None
    entries = [e for e in (info.get("entries") or [info]) if e]

    items: list[Media] = []
    skipped = 0
    for e in entries:
        for d in e.get("requested_downloads") or []:
            p = Path(d.get("filepath") or "")
            if not p.is_file():
                continue
            if p.stat().st_size > max_bytes:
                skipped += 1
                p.unlink(missing_ok=True)
                continue
            vcodec = d.get("vcodec") or e.get("vcodec")
            kind = "audio" if vcodec == "none" else "video"
            if p.suffix.lower() in PHOTO_EXT:
                kind = "photo"
            items.append(Media(p, kind, e.get("width"), e.get("height"),
                               int(e["duration"]) if e.get("duration") else None))

    first = entries[0] if entries else info
    res = Result(
        items=items,
        tmp=None,  # set by caller
        title=(info.get("title") or first.get("title") or info.get("description") or "")[:200],
        uploader=info.get("uploader") or first.get("uploader") or info.get("channel"),
        webpage_url=info.get("webpage_url") or url,
        skipped_large=skipped,
    )
    # A single video that came out too big: try again smaller.
    if not items and skipped and len(entries) == 1 and max_height > 480:
        log.info("retrying %s at 480p (too large)", url)
        return _ytdlp(url, workdir, cookies, max_bytes, max_height=480)
    return res


# ---- gallery-dl ---------------------------------------------------------

def _gallery(url: str, workdir: Path, cookies: str | None, max_bytes: int) -> Result | None:
    out = workdir / "g"
    out.mkdir()
    cmd = [sys.executable, "-m", "gallery_dl", "-D", str(out), "--range", f"1-{MAX_ITEMS}",
           "--filesize-max", f"{max_bytes // (1024 * 1024)}M", "-q"]
    if cookies and Path(cookies).is_file():
        cmd += ["--cookies", cookies]
    proc = subprocess.run(cmd + ["--", url], capture_output=True, text=True, timeout=300)

    files = sorted(p for p in out.iterdir() if p.is_file() and not p.name.endswith(".part"))
    if not files:
        if proc.returncode != 0:
            raise DownloadFailed(_classify(proc.stderr), proc.stderr.strip()[-500:])
        return None

    items: list[Media] = []
    for i, p in enumerate(files):
        # gallery-dl names files after the post text; shorten to avoid path issues.
        short = p.with_name(f"{i:02d}{p.suffix.lower()}")
        p.rename(short)
        ext = short.suffix
        if ext in PHOTO_EXT:
            items.append(Media(_to_jpeg(short), "photo"))
        elif ext in VIDEO_EXT:
            items.append(Media(short, "video", *_probe(short)))
        elif ext in AUDIO_EXT:
            items.append(Media(short, "audio"))
    return Result(items=items, tmp=None, webpage_url=url)


# ---- public API ---------------------------------------------------------

def _gallery_first(url: str) -> bool:
    """Posts that are often photos / carousels: gallery-dl gets everything."""
    path = urlsplit(url).path
    return bool(re.search(r"/photo/", path) or re.match(r"/p/", path))


def fetch(url: str, workroot: Path, cookies: str | None, max_bytes: int) -> Result:
    """Download all media of a post. Raises DownloadFailed. Caller must cleanup()."""
    workroot.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.TemporaryDirectory(prefix="dl-", dir=workroot)
    workdir = Path(tmp.name)
    cookies = _private_cookies(cookies, workdir)

    def try_ytdlp() -> Result | None:
        return _ytdlp(url, workdir / "y", cookies, max_bytes)

    def try_gallery() -> Result | None:
        return _gallery(url, workdir, cookies, max_bytes)

    order = [try_gallery, try_ytdlp] if _gallery_first(url) else [try_ytdlp, try_gallery]
    errors: list[DownloadFailed] = []
    try:
        for attempt in order:
            try:
                res = attempt()
            except DownloadFailed as e:
                errors.append(e)
                continue
            except yt_dlp.utils.DownloadError as e:
                errors.append(DownloadFailed(_classify(str(e)), str(e)[-500:]))
                continue
            except subprocess.TimeoutExpired:
                errors.append(DownloadFailed("error", "timed out"))
                continue
            if res and res.items:
                res.tmp = tmp
                return res
            if res and res.skipped_large:
                errors.append(DownloadFailed("too_large"))

        # Prefer the most informative reason.
        for reason in ("too_large", "login", "notfound", "nomedia", "unsupported"):
            for e in errors:
                if e.reason == reason:
                    raise e
        raise errors[0] if errors else DownloadFailed("nomedia")
    except BaseException:
        tmp.cleanup()
        raise


def fetch_audio(url: str, workroot: Path, cookies: str | None, max_bytes: int) -> Result:
    """Extract the soundtrack of a video post as MP3."""
    workroot.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.TemporaryDirectory(prefix="au-", dir=workroot)
    workdir = Path(tmp.name)
    cookies = _private_cookies(cookies, workdir)
    opts = {
        "outtmpl": str(workdir / "%(id)s.%(ext)s"),
        "format": "ba/b",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QuietLogger(),
        "socket_timeout": 30,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                            "preferredquality": "192"}],
    }
    if cookies and Path(cookies).is_file():
        opts["cookiefile"] = cookies
    try:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except yt_dlp.utils.DownloadError as e:
            raise DownloadFailed(_classify(str(e)), str(e)[-500:]) from e
        files = [p for p in workdir.glob("*.mp3")]
        if not files:
            raise DownloadFailed("nomedia")
        if files[0].stat().st_size > max_bytes:
            raise DownloadFailed("too_large")
        return Result(
            items=[Media(files[0], "audio", duration=int(info["duration"]) if info.get("duration") else None)],
            tmp=tmp,
            title=(info.get("title") or "")[:100],
            uploader=info.get("uploader") or info.get("channel"),
            webpage_url=info.get("webpage_url") or url,
        )
    except BaseException:
        tmp.cleanup()
        raise


# ---- GIF (Telegram "animation": a silent MP4) ---------------------------

def _video_codec(path: Path) -> str | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, timeout=30,
    ).stdout.strip()
    return out or None


def make_gif(src: Path, outdir: Path, max_seconds: int) -> Media:
    """Turn a video into a Telegram GIF: no audio track, H.264 MP4.

    H.264 input (almost everything yt-dlp gives us) is stream-copied: no
    re-encode, instant even on a tiny CPU. Anything else is re-encoded at
    ≤480p. Raises DownloadFailed("too_long") past max_seconds."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise DownloadFailed("error", "ffmpeg not installed")
    width, height, duration = _probe(src)
    if duration and duration > max_seconds + 1:
        raise DownloadFailed("too_long", f"{duration}s")
    out = outdir / "gif.mp4"
    base = [ffmpeg, "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-an",
            "-t", str(max_seconds)]
    copy = base + ["-c:v", "copy", "-movflags", "+faststart", str(out)]
    encode = base + ["-vf", "scale='min(480,iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
                     "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    attempts = [copy, encode] if _video_codec(src) == "h264" else [encode]
    for cmd in attempts:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            w, h, d = _probe(out)
            return Media(out, "anim", w or width, h or height, d or duration)
        log.info("gif attempt failed: %s", r.stderr.strip()[-300:])
    raise DownloadFailed("error", "ffmpeg could not convert the video")
