"""Still frames from a video, captured without downloading the whole file.

ffmpeg seeks to a timestamp and decodes one frame, so a grab transfers a few MB
rather than the tens of MB of the full video. It cannot read YouTube's stream
directly: googlevideo answers ffmpeg's open-ended `Range: bytes=0-` with 403 and
only honors bounded ranges, so a localhost proxy sits in between and rewrites
each request into bounded chunks. Which player client the URL comes from also
matters — see `_PLAYER_CLIENTS`.

Frames are a nice-to-have: every entry point here degrades to an empty result
rather than raising into the ingest pipeline.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from . import config

# A speaker usually introduces a diagram before showing it, so a frame taken a
# few seconds past the section heading is more likely to hold the visual.
_HEADING_OFFSET = 6

# Matches `### [12:34](url&t=754s) Title`. The note prompt asks for a double-bracket
# label (`[[12:34]]`), and the model writes either form, so both are accepted.
_HEADING_RE = re.compile(r"^###\s+\[?\[[\d:]+\]\]?\([^)]*[?&]t=(\d+)s?\)\s*(.*)$")

# Keep the source resolution up to 720p: legible on-screen text is the whole
# point of the screenshot, and downscaling is what makes slide labels mushy.
_SCALE = "scale='min(1280,iw)':-2"

# Bounded window per upstream request. Large enough that seeking to a frame
# rarely needs more than a couple of round trips.
_CHUNK = 4 * 1024 * 1024


@dataclass
class Moment:
    seconds: int
    title: str


@dataclass
class Candidate:
    seconds: int
    title: str
    path: Path


def ffmpeg_exe() -> str | None:
    """The pip-installed ffmpeg, falling back to one on PATH."""
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def section_moments(note_markdown: str) -> list[Moment]:
    """Timestamps of the note's walkthrough sections, in order."""
    moments: list[Moment] = []
    for line in note_markdown.splitlines():
        match = _HEADING_RE.match(line.strip())
        if match:
            moments.append(Moment(seconds=int(match.group(1)), title=match.group(2).strip()))
    return moments


@dataclass
class Source:
    url: str
    headers: dict
    total: int
    height: int = 0
    format_id: str = ""
    progressive: bool = False
    is_hls: bool = False


# Getting a high-resolution still is limited by YouTube, not by us. Its adaptive
# (DASH) streams serve only an initial buffer of roughly the first minute and
# answer 403 beyond it unless the request carries a GVS PO token, which needs an
# external token provider. The legacy progressive formats carry no such
# restriction but top out at 360p for most videos. So rather than assume a
# ceiling, every format is probed from the highest resolution down and the first
# one that allows a deep read wins: videos that do offer an unrestricted
# high-resolution stream are captured at that resolution automatically.
# The primary two cover what is reachable without a PO token: android_vr
# exposes the high-resolution DASH formats, android the legacy progressive one.
# The rest are fallbacks for when those return nothing.
_PRIMARY_CLIENTS = ("android_vr", "android")
_PLAYER_CLIENTS = (*_PRIMARY_CLIENTS, "tv_simply", "mweb", "web_safari", "ios", "web")

# Probing costs one range request per format, so only one candidate per
# resolution is kept and the list is capped.
_MAX_FORMAT_PROBES = 8

# Clients that can serve HLS once a PO token is available. These give 720p,
# where the tokenless clients top out at 360p.
# web_safari is the only one observed to actually return HLS playlists; the
# others answer with SABR-only formats that carry no URL.
_POT_CLIENTS = ("web_safari",)
_HLS_ATTEMPTS = 2
_HLS_RETRY_DELAY = 15  # seconds; YouTube relents when requests are spaced out

# Enabling a JS runtime lets yt-dlp solve YouTube's "n" challenge; without it
# some clients return no usable formats at all.
_JS_RUNTIMES = {"node": {}, "deno": {}}


_source_cache: dict[str, Source | None] = {}


def stream_source(video_id: str) -> Source | None:
    """The best stream we can seek into, preferring HLS for its higher resolution."""
    if video_id not in _source_cache:
        _source_cache[video_id] = _hls_source(video_id) or _byte_range_source(video_id)
    return _source_cache[video_id]


def _hls_source(video_id: str) -> Source | None:
    """A 720p-capable HLS playlist, if YouTube will serve one right now.

    These come from the web-family clients, which need a GVS PO token (supplied
    by the bgutil provider plugin, if installed). YouTube hands them out
    inconsistently — it often answers a burst of requests by forcing SABR
    streaming, which strips the format URLs — so a few spaced attempts are made
    before falling back to the lower-resolution byte-range path.
    """
    for attempt in range(_HLS_ATTEMPTS):
        for client in _POT_CLIENTS:
            info = _extract(video_id, client)
            playlists = [
                f for f in (info or {}).get("formats") or []
                if f.get("url") and f.get("height")
                and "m3u8" in str(f.get("protocol"))
                and f.get("vcodec") not in (None, "none")
            ]
            if playlists:
                best = max(playlists, key=lambda f: f["height"])
                return Source(
                    best["url"], dict(best.get("http_headers") or {}), 0,
                    best.get("height") or 0, str(best.get("format_id") or ""),
                    False, True,
                )
        if attempt + 1 < _HLS_ATTEMPTS:
            time.sleep(_HLS_RETRY_DELAY)
    return None


def _byte_range_source(video_id: str) -> Source | None:
    """The best-resolution downloadable stream that can be seeked anywhere.

    Candidates from every client are pooled and sorted before probing, so the
    winner is chosen by resolution rather than by which client answered first.
    """
    pool: list[Source] = []
    for index, client in enumerate(_PLAYER_CLIENTS):
        pool.extend(_candidates(video_id, client))
        if pool and index + 1 >= len(_PRIMARY_CLIENTS):
            break  # the primary clients already cover DASH and progressive

    seen: set[str] = set()
    unique = [s for s in pool if not (s.format_id in seen or seen.add(s.format_id))]
    # Best resolution first; at equal resolution the legacy progressive format
    # goes first, since those carry no initial-buffer restriction.
    unique.sort(key=lambda s: (-s.height, 0 if s.progressive else 1, s.total))
    for source in unique[:_MAX_FORMAT_PROBES]:
        if _supports_deep_range(source):
            return source
    return None


def _extract(video_id: str, client: str) -> dict | None:
    from yt_dlp import YoutubeDL

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "js_runtimes": _JS_RUNTIMES,
        "extractor_args": {"youtube": {"player_client": [client]}},
    }
    try:
        with YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    except Exception:
        return None


def _candidates(video_id: str, client: str) -> list[Source]:
    """Downloadable video formats for one client, best resolution first."""
    info = _extract(video_id, client)
    if not info:
        return []

    formats = [
        f for f in (info.get("formats") or [])
        if "m3u8" not in str(f.get("protocol"))
        if f.get("url") and f.get("vcodec") not in (None, "none") and f.get("height")
    ]
    # Among equal heights prefer H.264, which every ffmpeg build decodes, and
    # then the smaller file, which seeks in fewer bytes.
    formats.sort(
        key=lambda f: (
            -f["height"],
            0 if str(f.get("vcodec", "")).startswith("avc1") else 1,
            f.get("filesize") or f.get("filesize_approx") or 0,
        )
    )

    sources: list[Source] = []
    seen_heights: set[int] = set()
    for fmt in formats:
        height = fmt.get("height") or 0
        if height in seen_heights:
            continue  # same resolution, different codec: probing it adds nothing
        seen_heights.add(height)
        headers = dict(fmt.get("http_headers") or {})
        total = _content_length(fmt["url"], headers)
        if total:
            sources.append(
                Source(fmt["url"], headers, total, height, str(fmt.get("format_id") or ""),
                       fmt.get("acodec") not in (None, "none"))
            )
    return sources


def _content_length(url: str, headers: dict) -> int | None:
    try:
        probe = requests.get(url, headers={**headers, "Range": "bytes=0-1"}, timeout=20)
        probe.close()
        content_range = probe.headers.get("Content-Range", "")
        return int(content_range.rsplit("/", 1)[1]) if "/" in content_range else None
    except Exception:
        return None


def _supports_deep_range(source: Source) -> bool:
    """Can we read from the middle of the file, not just the opening bytes?"""
    offset = int(source.total * 0.6)
    try:
        resp = requests.get(
            source.url,
            headers={**source.headers, "Range": f"bytes={offset}-{offset + 65535}"},
            stream=True,
            timeout=25,
        )
        resp.close()
        return resp.status_code == 206
    except Exception:
        return False


# ---------------------------------------------------------------- range proxy

class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # keep the Streamlit console clean
        pass

    def do_GET(self) -> None:
        total = self.server.total  # type: ignore[attr-defined]
        start, end = _parse_range(self.headers.get("Range"), total)
        partial = self.headers.get("Range") is not None

        # One request per connection: ffmpeg abandons a response mid-body when it
        # seeks, which would leave a reused connection out of sync.
        self.close_connection = True

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Connection", "close")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()

        # Pull upstream in bounded windows, stopping as soon as ffmpeg has read
        # its fill and dropped the connection.
        pos = start
        while pos <= end:
            stop = min(pos + _CHUNK - 1, end)
            try:
                upstream = requests.get(
                    self.server.url,  # type: ignore[attr-defined]
                    headers={**self.server.headers_, "Range": f"bytes={pos}-{stop}"},  # type: ignore[attr-defined]
                    stream=True,
                    timeout=30,
                )
                for block in upstream.iter_content(65536):
                    self.wfile.write(block)
                upstream.close()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:
                return
            pos = stop + 1


def _parse_range(header: str | None, total: int) -> tuple[int, int]:
    if not header:
        return 0, total - 1
    match = re.match(r"bytes=(\d*)-(\d*)", header.strip())
    if not match:
        return 0, total - 1
    start = int(match.group(1)) if match.group(1) else 0
    end = int(match.group(2)) if match.group(2) else total - 1
    return start, min(end, total - 1)


@contextmanager
def _range_proxy(source: Source):
    """Serve the remote stream on localhost, translating to bounded ranges."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    server.daemon_threads = True
    server.url = source.url          # type: ignore[attr-defined]
    server.headers_ = source.headers  # type: ignore[attr-defined]
    server.total = source.total       # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/video.mp4"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- capture

def frames_dir(video_id: str) -> Path:
    return config.FRAMES_DIR / video_id


def grab_frame(url: str, seconds: int, dest: Path, headers: dict | None = None) -> bool:
    """Decode a single frame at `seconds` into `dest`. True if it landed."""
    exe = ffmpeg_exe()
    if not exe:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    header_args = []
    if headers:
        header_args = ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    cmd = [
        exe, "-nostdin", "-loglevel", "error",
        *header_args,
        "-ss", str(seconds),        # before -i: input seeking, so only nearby data is read
        "-i", url,
        "-frames:v", "1", "-vf", _SCALE, "-q:v", "2", "-y", str(dest),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    except Exception:
        dest.unlink(missing_ok=True)
        return False
    return dest.exists() and dest.stat().st_size > 0


def capture(video_id: str, moments: list[Moment], limit: int | None = None) -> list[Candidate]:
    """Grab one candidate frame per moment. Returns only the grabs that worked."""
    limit = limit or config.MAX_CANDIDATE_FRAMES
    if not moments:
        return []
    source = stream_source(video_id)
    if source is None:
        return []

    picked = _spread(moments, limit)
    dest_dir = frames_dir(video_id)
    shutil.rmtree(dest_dir, ignore_errors=True)  # never accumulate stills from an earlier run

    if source.is_hls:
        # ffmpeg fetches whole HLS segments, so there is nothing to translate.
        return _grab_all(source.url, source.headers, picked, dest_dir)
    with _range_proxy(source) as local_url:
        return _grab_all(local_url, {}, picked, dest_dir)


def _grab_all(url: str, headers: dict, moments: list[Moment], dest_dir: Path) -> list[Candidate]:
    candidates: list[Candidate] = []
    for moment in moments:
        dest = dest_dir / f"{_stamp(moment.seconds)}.jpg"
        if grab_frame(url, moment.seconds + _HEADING_OFFSET, dest, headers):
            candidates.append(Candidate(moment.seconds, moment.title, dest))
    return candidates


def encode(path: Path) -> str:
    return base64.standard_b64encode(path.read_bytes()).decode("ascii")


def insert_into_note(note_markdown: str, captions: dict[int, str], candidates: list[Candidate]) -> str:
    """Place each kept frame directly under the walkthrough heading it came from.

    The caption rides in the image's alt text: Obsidian renders the image, and
    the Streamlit note page lifts the alt text into a caption below it.
    """
    by_seconds = {c.seconds: c for c in candidates}
    out: list[str] = []
    for line in note_markdown.splitlines():
        out.append(line)
        match = _HEADING_RE.match(line.strip())
        if not match:
            continue
        seconds = int(match.group(1))
        candidate, caption = by_seconds.get(seconds), captions.get(seconds)
        if candidate and caption:
            rel = os.path.relpath(candidate.path, config.NOTES_DIR)
            out.append("")
            out.append(f"![{caption}]({rel})")
    return "\n".join(out) + ("\n" if note_markdown.endswith("\n") else "")


def discard_unused(candidates: list[Candidate], keep_seconds: set[int]) -> None:
    for candidate in candidates:
        if candidate.seconds not in keep_seconds:
            candidate.path.unlink(missing_ok=True)


def delete_for_video(video_id: str) -> None:
    shutil.rmtree(frames_dir(video_id), ignore_errors=True)


def _spread(moments: list[Moment], limit: int) -> list[Moment]:
    """Evenly sample `limit` moments so coverage spans the whole video."""
    if len(moments) <= limit:
        return moments
    step = len(moments) / limit
    return [moments[int(i * step)] for i in range(limit)]


def _stamp(seconds: int) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m:02d}-{s:02d}"
