from __future__ import annotations

import contextlib
import json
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
from models import MediaItem

log = logging.getLogger(__name__)

# Keyless, direct from the server IP (no proxy): Pinterest's anonymous
# PinResource endpoint answers a browser-like UA plus this handler header.
_session = requests.Session()
_session.headers["User-Agent"] = constants.BROWSER_USER_AGENT
_session.headers["X-Pinterest-PWS-Handler"] = "www/[username].js"

_PIN_ID_RE = re.compile(r"/pin/(\d+)")
_FIELD_SET = "unauth_react_main_pin"
_PART_RE = re.compile(r"\.f\d+\.[a-z0-9]+$")  # yt-dlp pre-merge part files


class PinterestError(Exception):
    """A failure already phrased for the chat (Persian, single line)."""


class PinterestOversizedError(PinterestError):
    """The media exceeds Telegram's upload limit."""


@dataclass(frozen=True)
class PinterestPin:
    pin_id: str
    url: str
    title: str = ""
    description: str = ""
    author: str = ""  # @username
    author_name: str = ""  # display name
    board: str = ""
    is_video: bool = False
    image_url: str | None = None  # the full-resolution original
    extra_images: tuple[str, ...] = ()  # carousel slots / story pages

    @property
    def kind(self) -> str:
        return "video" if self.is_video else "photo"


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _orig_image(node: Any) -> str | None:
    """``images.orig.url`` of a pin, a carousel slot or a story page."""
    if not isinstance(node, dict):
        return None
    holder = node.get("image") if isinstance(node.get("image"), dict) else node
    orig = ((holder.get("images") or {}).get("orig")) or {}
    return _text(orig.get("url")) or None


def pin_url(link: str) -> str:
    """Canonical ``https://www.pinterest.com/pin/<id>/`` for a pin or pin.it link."""
    match = _PIN_ID_RE.search(link)
    if match:
        return f"https://www.pinterest.com/pin/{match.group(1)}/"
    try:
        response = _session.get(link, timeout=REQUEST_TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        log.warning("Pinterest short link %s did not open: %s", link, exc)
        raise PinterestError("باز کردن لینک کوتاه پینترست ممکن نشد؛ کمی بعد دوباره تلاش کنید.") from exc
    match = _PIN_ID_RE.search(response.url or "")
    if response.status_code != 200 or not match:
        raise PinterestError("این لینک کوتاه به یک پین پینترست ختم نمی‌شود.")
    return f"https://www.pinterest.com/pin/{match.group(1)}/"


def fetch_pin(url: str) -> PinterestPin:
    """Pin metadata through the anonymous PinResource endpoint."""
    match = _PIN_ID_RE.search(url)
    if not match:
        raise PinterestError("این لینک پینترست معتبر نیست.")
    pin_id = match.group(1)
    query = {"options": {"field_set_key": _FIELD_SET, "id": pin_id}, "context": {}}
    try:
        response = _session.get(
            constants.PINTEREST_API_URL, params={"data": json.dumps(query)},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        log.warning("Pinterest %s: PinResource request failed: %s", pin_id, exc)
        raise PinterestError("اتصال به پینترست برقرار نشد؛ کمی بعد دوباره تلاش کنید.") from exc
    if response.status_code != 200:
        log.warning("Pinterest %s: PinResource HTTP %s", pin_id, response.status_code)
        if response.status_code == 404:
            raise PinterestError("این پین پیدا نشد یا حذف شده است.")
        raise PinterestError("پینترست درخواست سرور را محدود کرده است؛ کمی بعد دوباره تلاش کنید.")
    try:
        resource = (response.json() or {}).get("resource_response") or {}
    except ValueError as exc:
        raise PinterestError("پاسخ پینترست قابل خواندن نبود؛ دوباره تلاش کنید.") from exc
    data = resource.get("data")
    if resource.get("error") or not isinstance(data, dict) or not data:
        raise PinterestError("این پین پیدا نشد، خصوصی است یا حذف شده است.")

    extra: list[str] = []
    for slot in data.get("carousel_slots") or []:
        image = _orig_image(slot)
        if image:
            extra.append(image)
    story = data.get("story_pin_data")
    for page in (story or {}).get("pages") or []:
        image = _orig_image(page)
        if image:
            extra.append(image)

    videos = data.get("videos") or {}
    # Idea (story) pins come back as mp4 slideshows from yt-dlp, exactly like
    # video pins, so they take the video path too.
    is_video = bool(videos.get("video_list")) or bool(story) or bool(data.get("is_video"))
    pinner = data.get("pinner") or data.get("creator") or {}
    board = data.get("board") or {}
    cover = None if is_video else _orig_image(data)
    # A carousel's first slot usually repeats the cover image.
    extra_images = tuple(dict.fromkeys(u for u in extra if u != cover)) if not is_video else ()

    return PinterestPin(
        pin_id=pin_id,
        url=f"https://www.pinterest.com/pin/{pin_id}/",
        title=_text(data.get("title")),
        description=_text(data.get("description")),
        author=_text(pinner.get("username")),
        author_name=_text(pinner.get("full_name")),
        board=_text(board.get("name")),
        is_video=is_video,
        image_url=cover,
        extra_images=extra_images,
    )


def build_pin_caption(pin: PinterestPin, max_length: int = CAPTION_LIMIT) -> str:
    """Plain-text caption: text, author line, visible source link.

    DELETE_SOURCE_LINK removes the message that carried the link, so the
    source URL stays visible (and copyable) in the caption itself.
    """
    lines: list[str] = []
    if pin.title:
        lines.append(pin.title)
    description = pin.description
    if pin.title and description.startswith(pin.title):
        description = description[len(pin.title):].strip()
    if description:
        lines.append(description)
    author = pin.author_name or (f"@{pin.author}" if pin.author else "")
    if pin.author and pin.author_name and pin.author_name != pin.author:
        author = f"{pin.author_name} (@{pin.author})"
    byline = " — ".join(part for part in (author, pin.board) if part)
    tail = [line for line in (f"✍️ {byline}" if byline else "", f"🔗 {pin.url}") if line]

    body = "\n\n".join(lines).strip()
    budget = max_length - sum(len(line) + 1 for line in tail) - 2
    if len(body) > budget:
        body = body[: max(0, budget - 1)].rstrip() + "…"
    return "\n".join(part for part in (body, *tail) if part)


def pin_photo_items(pin: PinterestPin) -> list[MediaItem]:
    """Photo items by URL: the original plus any carousel/story images."""
    urls = [u for u in (pin.image_url, *pin.extra_images) if u]
    return [MediaItem("photo", u) for u in dict.fromkeys(urls)]


@contextlib.contextmanager
def downloaded_pin_video(pin: PinterestPin) -> Iterator[MediaItem]:
    """Download a video/idea pin to a temp directory; zero residue on exit.

    Measured format ladders: a video pin lists muxed HLS rungs (240p-720p)
    plus a progressive 1080x1920 mp4; an idea (story) pin lists video-only HLS
    rungs plus a separate audio track. Pins are portrait, so the "720p" rung is
    720x1280 and a ``height<=720`` filter would drop it; width and height are
    therefore tried in turn (landscape or portrait). ``bestvideo+bestaudio``
    merges only when a pin really has separate tracks, and the 1080p
    progressive file is the last resort.
    """
    tmp_dir = tempfile.mkdtemp(prefix="tweetbot_pin_")
    ydl_opts: dict[str, Any] = {
        "format": (
            "bestvideo[width<=720]+bestaudio/bestvideo[height<=720]+bestaudio/"
            "best[width<=720]/best[height<=720]/best"
        ),
        "outtmpl": os.path.join(tmp_dir, "%(id)s.%(ext)s"),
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
            ydl.extract_info(pin.url, download=True)
        files = [
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if not f.endswith((".part", ".ytdl")) and not _PART_RE.search(f)
        ]
        if not files:
            raise PinterestError("ویدیوی این پین قابل دریافت نیست.")
        chosen = max(files, key=os.path.getsize)
        size = os.path.getsize(chosen)
        if size > MAX_UPLOAD_BYTES:
            raise PinterestOversizedError(
                f"حجم ویدیوی این پین ({size // (1024 * 1024)} مگابایت) بیشتر از سقف ۵۰ مگابایت تلگرام است."
            )
        yield MediaItem("video", chosen)
    except DownloadError as exc:
        message = str(exc)
        log.warning("yt-dlp Pinterest DownloadError for %s: %s", pin.pin_id, message)
        low = message.lower()
        if "max-filesize" in low or "file is larger than" in low:
            raise PinterestOversizedError("حجم ویدیوی این پین بیشتر از سقف ۵۰ مگابایت تلگرام است.") from exc
        raise PinterestError("دریافت ویدیوی این پین از پینترست ممکن نشد.") from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
