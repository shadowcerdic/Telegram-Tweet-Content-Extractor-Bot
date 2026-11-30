from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any, Iterator

import requests
import yt_dlp
from yt_dlp.utils import DownloadError

import constants
from constants import CAPTION_LIMIT, MAX_UPLOAD_BYTES, REQUEST_TIMEOUT
from downloader import ffmpeg_location
from helpers import REDDIT_IMAGE_RE, REDDIT_SHARE_RE, REDDIT_VIDEO_RE
from models import MediaItem

log = logging.getLogger(__name__)

# Reddit's JSON/HTML API blocks this server on every path (www/old/oauth, with
# or without the proxy). What still answers, keyless and direct: the oembed
# endpoint (title + author), the redditmedia embed page (carries the v.redd.it
# id of a VIDEO post; 404 for anything else) and the v.redd.it CDN itself.
_session = requests.Session()
_session.headers["User-Agent"] = constants.BROWSER_USER_AGENT

_POST_RE = re.compile(r"reddit\.com/(?:(r|u|user)/([^/\s]+)/)?comments/([a-z0-9]+)", re.IGNORECASE)
_VREDDIT_RE = re.compile(r"v\.redd\.it/([a-z0-9]{8,16})")
_PART_RE = re.compile(r"\.f\d+\.[a-z0-9]+$")  # yt-dlp pre-merge part files


class RedditError(Exception):
    """A failure already phrased for the chat (Persian, single line)."""


class RedditOversizedError(RedditError):
    """The media exceeds Telegram's upload limit."""


class RedditNotVideoError(RedditError):
    """Image posts and galleries have no keyless path from this server."""


@dataclass(frozen=True)
class RedditVideo:
    post_id: str  # /comments/<id> for posts, the v.redd.it id for direct links
    url: str  # the link shown in the caption
    video_id: str  # v.redd.it/<id>
    title: str = ""
    author: str = ""
    subreddit: str = ""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def fetch_post_video(url: str) -> RedditVideo:
    """Resolve a Reddit post link to its v.redd.it video (keyless)."""
    match = _POST_RE.search(url)
    if not match:
        raise RedditError("این لینک ردیت معتبر نیست.")
    post_id, subreddit = match.group(3), (match.group(2) or "")
    title = author = ""
    try:
        response = _session.get(
            constants.REDDIT_OEMBED_URL, params={"url": url}, timeout=REQUEST_TIMEOUT
        )
        if response.status_code == 200:
            data = response.json()
            title, author = _text(data.get("title")), _text(data.get("author_name"))
            if not subreddit:
                found = re.search(r"reddit\.com/r/([^/\s\"']+)/", _text(data.get("html")))
                subreddit = found.group(1) if found else ""
        else:
            log.warning("Reddit %s: oembed HTTP %s", post_id, response.status_code)
    except (requests.RequestException, ValueError) as exc:
        log.warning("Reddit %s: oembed failed: %s", post_id, exc)

    try:
        response = _session.get(
            constants.REDDIT_MEDIAEMBED_URL + post_id, timeout=REQUEST_TIMEOUT
        )
    except requests.RequestException as exc:
        log.warning("Reddit %s: mediaembed failed: %s", post_id, exc)
        raise RedditError("اتصال به ردیت برقرار نشد؛ کمی بعد دوباره تلاش کنید.") from exc
    found = _VREDDIT_RE.search(response.text or "") if response.status_code == 200 else None
    if not found:
        log.info("Reddit %s: mediaembed HTTP %s, no v.redd.it id (not a video post)",
                 post_id, response.status_code)
        raise RedditNotVideoError(
            "این پست ردیت ویدیو نیست؛ فعلاً فقط پست‌های ویدیویی ردیت قابل دانلود هستند."
        )
    return RedditVideo(
        post_id=post_id, url=url, video_id=found.group(1),
        title=title, author=author, subreddit=subreddit,
    )


def direct_video(url: str) -> RedditVideo | None:
    """A pasted ``v.redd.it/<id>`` link: no metadata, just the file."""
    found = REDDIT_VIDEO_RE.search(url)
    if not found:
        return None
    return RedditVideo(post_id=found.group(1), url=url, video_id=found.group(1))


def direct_image(url: str) -> MediaItem | None:
    """A pasted ``i.redd.it/<file>`` link: a plain CDN photo."""
    if not REDDIT_IMAGE_RE.match(url):
        return None
    return MediaItem("photo", url)


def is_share_link(link: str) -> bool:
    """An app share link (``reddit.com/[r/<sub>/]s/<code>``) rather than a post URL."""
    return bool(REDDIT_SHARE_RE.match(link))


def resolve_share_link(link: str) -> str:
    """Canonical post URL behind an app share link.

    The 301 is served by Reddit's edge, which answers 403 to this server's
    own IP; the WARP socks proxy (``REDDIT_SHARE_PROXY``, needs PySocks) is
    tried first and a direct request second.
    """
    attempts: list[dict[str, str] | None] = []
    proxy = constants.REDDIT_SHARE_PROXY
    if proxy and proxy.lower() != "off":
        attempts.append({"http": proxy, "https": proxy})
    attempts.append(None)
    location = ""
    for proxies in attempts:
        route = "proxy" if proxies else "direct"
        try:
            response = _session.get(
                link, timeout=REQUEST_TIMEOUT, allow_redirects=False, proxies=proxies,
            )
        except requests.RequestException as exc:
            log.warning("Reddit share link via %s failed: %s", route, exc)
            continue
        location = response.headers.get("Location", "") if response.status_code in (301, 302, 303, 307, 308) else ""
        if location:
            log.info("Reddit share link resolved via %s", route)
            break
        log.warning("Reddit share link via %s: http %s", route, response.status_code)
    if not location:
        raise RedditError("باز کردن لینک اشتراک ردیت ممکن نشد؛ کمی بعد دوباره تلاش کنید.")
    post = _POST_RE.search(location.split("?", 1)[0])
    if not post:
        raise RedditError("این لینک اشتراک ردیت به یک پست ختم نمی‌شود.")
    prefix = ""
    if post.group(1) and post.group(2):
        kind = "u" if post.group(1).lower() in {"u", "user"} else "r"
        prefix = f"{kind}/{post.group(2)}/"
    return f"https://www.reddit.com/{prefix}comments/{post.group(3)}/"


def build_post_caption(video: RedditVideo, max_length: int = CAPTION_LIMIT) -> str:
    """Plain-text caption: title, author line, visible source link."""
    byline = " — ".join(
        part for part in (f"u/{video.author}" if video.author else "",
                          f"r/{video.subreddit}" if video.subreddit else "")
        if part
    )
    tail = [line for line in (f"✍️ {byline}" if byline else "", f"🔗 {video.url}") if line]
    body = video.title or "ویدیوی ردیت"
    budget = max_length - sum(len(line) + 1 for line in tail) - 2
    if len(body) > budget:
        body = body[: max(0, budget - 1)].rstrip() + "…"
    return "\n".join([body, *tail])


@contextlib.contextmanager
def downloaded_reddit_video(video_id: str) -> Iterator[MediaItem]:
    """Download and mux a v.redd.it video (DASH: video and audio are separate).

    yt-dlp's generic extractor reads the DASH manifest; ffmpeg merges the best
    video rung (<=720p) with the audio track, so the result is never silent.
    Zero residue: the directory is deleted on exit.
    """
    tmp_dir = tempfile.mkdtemp(prefix="tweetbot_reddit_")
    ydl_opts: dict[str, Any] = {
        "format": "bestvideo[height<=720]+bestaudio/bestvideo+bestaudio/best",
        "outtmpl": os.path.join(tmp_dir, "reddit.%(ext)s"),
        "max_filesize": MAX_UPLOAD_BYTES,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
    }
    location = ffmpeg_location()
    if location:
        ydl_opts["ffmpeg_location"] = location
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(f"https://v.redd.it/{video_id}/DASHPlaylist.mpd", download=True)
        # Only the merged output counts; a leftover .f<id>. part is one track.
        files = [
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if not f.endswith((".part", ".ytdl", ".temp")) and not _PART_RE.search(f)
        ]
        if not files:
            raise RedditError("ویدیوی این پست ردیت قابل دریافت نیست.")
        chosen = max(files, key=os.path.getsize)
        size = os.path.getsize(chosen)
        if size > MAX_UPLOAD_BYTES:
            raise RedditOversizedError(
                f"حجم ویدیوی این پست ردیت ({size // (1024 * 1024)} مگابایت) بیشتر از سقف ۵۰ مگابایت تلگرام است."
            )
        yield MediaItem("video", chosen)
    except DownloadError as exc:
        message = str(exc)
        log.warning("yt-dlp Reddit DownloadError for %s: %s", video_id, message)
        low = message.lower()
        if "max-filesize" in low or "file is larger than" in low:
            raise RedditOversizedError("حجم ویدیوی این پست ردیت بیشتر از سقف ۵۰ مگابایت تلگرام است.") from exc
        raise RedditError("دریافت ویدیوی این پست از ردیت ممکن نشد.") from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
