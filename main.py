from __future__ import annotations

import html
import logging
import re
import signal
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

import requests

import constants
from constants import (
    ALLOWED_CHAT_TYPES,
    CAPTION_LIMIT,
    LOG_LEVEL,
    MAX_LINKS_PER_MESSAGE,
    OFFSET_FILE,
    POLL_INTERVAL,
    PROCESS_EDITED_MESSAGES,
    TRANSLATE_TO,
    WORKER_THREADS,
)
from downloader import download_media
from helpers import (
    build_quote_section,
    build_reply_text,
    build_thread_text,
    chunk_media_items,
    chunk_text,
    extract_instagram_shortcodes,
    extract_pinterest_links,
    extract_reddit_links,
    extract_tweet_ids,
    extract_youtube_ids,
    fa_number,
    load_last_update_id,
    quote_author_label,
    rich_byline,
    save_last_update_id,
    source_link_tail,
    unavailable_label,
)
from instagram_client import MediaFetchError, downloaded_instagram_media, purge_temp_dir
from models import MediaItem
from pinterest_client import (
    PinterestError,
    PinterestOversizedError,
    build_pin_caption,
    downloaded_pin_video,
    fetch_pin,
    pin_photo_items,
    pin_url,
)
from reddit_client import (
    RedditError,
    RedditOversizedError,
    build_post_caption,
    direct_image,
    direct_video,
    downloaded_reddit_video,
    fetch_post_video,
    is_share_link,
    resolve_share_link,
)
from telegram_api import (
    TelegramError,
    answer_callback_query,
    delete_message,
    edit_message_text,
    get_me,
    get_updates,
    send_audio,
    send_chat_action,
    send_media,
    send_media_group,
    send_message,
)
from x_client import TweetPayload, ThreadResult, get_thread_result, get_tweet_payload
from youtube_client import (
    YoutubeError,
    YoutubeOversizedError,
    download_youtube_media,
    get_video_info,
)

log = logging.getLogger("bot")

_stop = False


# ---------------------------------------------------------------------------
# Per-message context and status message
# ---------------------------------------------------------------------------


@dataclass
class Ctx:
    """Where to send replies for one incoming message."""

    chat_id: int
    message_id: int | None
    thread_id: int | None = None  # only set for forum topics
    # With DELETE_SOURCE_LINK the message a reply would quote is deleted, and a
    # reply to a deleted message renders as "↩ پیام حذف‌شده" on every delivery.
    reply_enabled: bool = True

    def target(self, reply: bool = True) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if reply and self.message_id is not None and self.reply_enabled:
            kwargs["reply_to_message_id"] = self.message_id
        if self.thread_id is not None:
            kwargs["message_thread_id"] = self.thread_id
        return kwargs

    def action(self, name: str) -> None:
        """Send a 'typing' / 'uploading' indicator. Purely cosmetic."""
        try:
            send_chat_action(self.chat_id, name, self.thread_id)
        except TelegramError as exc:
            log.debug("chat action failed: %s", exc)


class Status:
    """A progress message that edits itself. All failures are non-fatal:
    a status message that can't be edited must never abort the real work."""

    def __init__(self, ctx: Ctx, text: str) -> None:
        self.ctx = ctx
        self.message_id: int | None = None
        self._text: str | None = None
        try:
            message = send_message(ctx.chat_id, text, **ctx.target())
            self.message_id = message["message_id"]
            self._text = text
        except (TelegramError, KeyError, TypeError) as exc:
            log.warning("could not send status message: %s", exc)

    def update(self, text: str) -> None:
        if self.message_id is None or text == self._text:
            return
        try:
            edit_message_text(self.ctx.chat_id, self.message_id, text)
            self._text = text
        except TelegramError as exc:
            log.debug("status update failed: %s", exc)

    def finish(self) -> None:
        if self.message_id is None:
            return
        try:
            delete_message(self.ctx.chat_id, self.message_id)
        except TelegramError:
            self.update("Done.")

    def error(self, text: str) -> None:
        if self.message_id is not None:
            try:
                edit_message_text(self.ctx.chat_id, self.message_id, text)
                return
            except TelegramError:
                pass
        try:
            send_message(self.ctx.chat_id, text, **self.ctx.target())
        except TelegramError as exc:
            log.warning("could not report error to chat: %s", exc)


# ---------------------------------------------------------------------------
# Sending text + media
# ---------------------------------------------------------------------------


def send_text(ctx: Ctx, text: str, reply: bool = True,
              parse_mode: str | None = None) -> None:
    for index, part in enumerate(chunk_text(text)):
        kwargs = ctx.target(reply and index == 0)
        # Only pass the mode when it is set, so the plain path sends exactly the
        # same call it always did.
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        send_message(ctx.chat_id, part, **kwargs)


def _parse_mode() -> str | None:
    """HTML only for text this bot renders itself (RICH_LAYOUT); None = plain."""
    return "HTML" if constants.RICH_LAYOUT else None


def _send_chunk_once(
    ctx: Ctx, chunk: list[MediaItem], caption: str | None, reply: bool,
    parse_mode: str | None = None,
) -> None:
    kwargs = ctx.target(reply)
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    if len(chunk) == 1:
        send_media(ctx.chat_id, chunk[0], caption=caption, **kwargs)
    else:
        send_media_group(ctx.chat_id, chunk, caption=caption, **kwargs)


def _needs_local_upload(item: MediaItem, force_local: bool) -> bool:
    """Videos or forced-fallback items are downloaded locally; small photos stay URLs."""
    return item.is_url and (force_local or item.kind == "video")


def send_chunk(
    ctx: Ctx,
    chunk: list[MediaItem],
    caption: str | None,
    reply: bool,
    force_local: bool = False,
    parse_mode: str | None = None,
) -> bool:
    """Send one chunk of media; returns True if URL delivery fell back to local upload."""
    ctx.action("upload_video" if any(i.kind == "video" for i in chunk) else "upload_photo")

    if force_local and any(item.is_url for item in chunk):
        with tempfile.TemporaryDirectory(prefix="tgbot_") as tmp:
            local = [download_media(i, tmp) if i.is_url else i for i in chunk]
            _send_chunk_once(ctx, local, caption, reply, parse_mode)
        return True

    try:
        _send_chunk_once(ctx, chunk, caption, reply, parse_mode)
        return force_local
    except TelegramError as exc:
        # 400 = Telegram couldn't fetch the URL itself (too large, blocked, ...).
        # Download videos first (Telegram caps URL videos at 20 MB while photos
        # rarely fail); if that wasn't the culprit or still 400s, download all URLs.
        if exc.error_code != 400 or not any(item.is_url for item in chunk):
            raise
        log.info("Telegram rejected media URL (%s); retrying as upload", exc.description)
        with tempfile.TemporaryDirectory(prefix="tgbot_") as tmp:
            has_url_video = any(i.is_url and i.kind == "video" for i in chunk)
            has_url_photo = any(i.is_url and i.kind == "photo" for i in chunk)
            if len(chunk) > 1 and has_url_video and has_url_photo:
                partial = [
                    download_media(i, tmp) if _needs_local_upload(i, False) else i
                    for i in chunk
                ]
                try:
                    _send_chunk_once(ctx, partial, caption, reply, parse_mode)
                    return True
                except TelegramError as exc2:
                    if exc2.error_code != 400:
                        raise
            local = [
                download_media(i, tmp) if i.is_url else i
                for i in chunk
            ]
            _send_chunk_once(ctx, local, caption, reply, parse_mode)
        return True


def deliver(
    ctx: Ctx,
    items: list[MediaItem],
    text: str | None,
    extra_items: list[MediaItem] | None = None,
    extra_caption: str | None = None,
    trailing_caption: str | None = None,
    parse_mode: str | None = None,
) -> None:
    """Send ``items`` with ``text``.

    The text is used as the caption when it fits Telegram's limit; otherwise it
    is sent first as normal message(s) and the media follows.

    ``extra_items`` is the media of a quoted post: it goes out after the outer
    tweet's media and wears ``extra_caption`` (the quoted author) on its first
    chunk, so it is always obvious which file came from which tweet. When the
    outer tweet has no media of its own, the full text rides on the first quote
    chunk instead — same single-message feel as Twitter.

    ``trailing_caption`` labels the LAST media chunk when the text could not ride
    as a caption (a thread body is far over the caption limit). Left at None, every
    existing caller behaves exactly as before.
    """
    text = (text or "").strip()
    items = list(items or [])
    extra_items = list(extra_items or [])

    if not items and not extra_items:
        if text:
            send_text(ctx, text, parse_mode=parse_mode)
        return

    reply_to_original = True
    text_caption = text if (text and len(text) <= CAPTION_LIMIT) else None
    if text and text_caption is None:
        send_text(ctx, text, parse_mode=parse_mode)
        reply_to_original = False

    pending_extra_caption = extra_caption
    chunks = [(c, False) for c in chunk_media_items(items)] + [
        (c, True) for c in chunk_media_items(extra_items)
    ]
    force_local = False
    for position, (chunk, is_quote) in enumerate(chunks):
        if not is_quote:
            caption, text_caption = text_caption, None
        else:
            caption, text_caption, pending_extra_caption = (
                text_caption or pending_extra_caption,
                None,
                None,
            )
        if caption is None and trailing_caption and position == len(chunks) - 1:
            caption = trailing_caption
        force_local = send_chunk(
            ctx, chunk, caption=caption, reply=reply_to_original, force_local=force_local,
            parse_mode=parse_mode,
        )
        reply_to_original = False


# ---------------------------------------------------------------------------
# Link handlers
# ---------------------------------------------------------------------------


def _oversized_note(url: Any, label: str) -> str:
    link = str(url or "")
    if constants.RICH_LAYOUT and link.startswith("https://"):
        # In HTML mode a bare URL is not auto-linked, so the link rides on the word.
        return (
            f"⚠️ {label} <a href=\"{html.escape(link, quote=True)}\">بزرگ‌تر</a> از سقف "
            "۵۰ مگابایت تلگرام است و مستقیماً ارسال نشد."
        )
    return f"⚠️ {label} ({url}) بزرگتر از سقف ۵۰ مگابایت تلگرام است و مستقیماً ارسال نشد."


def _quote_caption(quote_tweet: Any) -> str:
    """The label worn by a quoted post's own files (rich: linked handle)."""
    if constants.RICH_LAYOUT:
        author = quote_tweet.get("author") if isinstance(quote_tweet, dict) else None
        byline = rich_byline(author)
        return f"📎 پیوست توییت نقل‌قول‌شده — {byline}" if byline else "📎 پیوست توییت نقل‌قول‌شده"
    return f"📎 پیوست توییت نقل‌قول‌شده — {quote_author_label(quote_tweet)}"


def handle_instagram(ctx: Ctx, shortcode: str, _siblings: frozenset[str] = frozenset()) -> bool:
    """Deliver an Instagram post. True only when files actually went out."""
    status = Status(ctx, "⏳ در حال بررسی لینک اینستاگرام...")
    try:
        status.update("📥 در حال دانلود مدیا از اینستاگرام...")
        ctx.action("upload_document")

        with downloaded_instagram_media(shortcode) as (items, caption):
            if not items:
                log.warning("Instagram %s: download finished with zero media items", shortcode)
                status.error("❌ مدیای قابل ارسالی در این پست اینستاگرام یافت نشد.")
                return False
            log.info("Instagram %s: delivering %d item(s)", shortcode, len(items))
            status.update("📤 در حال ارسال مدیا...")
            deliver(ctx, items, caption)

        status.finish()
        return True
    except MediaFetchError as exc:
        status.error(str(exc))
        return False
    except Exception:  # noqa: BLE001 - one bad link must not stop the bot
        log.exception("Instagram link failed: %s", shortcode)
        status.error("❌ خطا در پردازش لینک اینستاگرام.")
        return False


def handle_pinterest(ctx: Ctx, link: str, _siblings: frozenset[str] = frozenset()) -> bool:
    """Deliver a Pinterest pin: photo(s) by URL, or a video/idea pin as a file.

    True only when media actually went out.
    """
    status = Status(ctx, "⏳ در حال بررسی لینک پینترست...")
    try:
        pin = fetch_pin(pin_url(link))
        caption = build_pin_caption(pin)
        if pin.is_video:
            status.update("📥 در حال دانلود ویدیو از پینترست...")
            with downloaded_pin_video(pin) as item:
                log.info("Pinterest %s: kind=video file=%s", pin.pin_id, item.source.rsplit("/", 1)[-1])
                status.update("📤 در حال ارسال مدیا...")
                deliver(ctx, [item], caption)
        else:
            items = pin_photo_items(pin)
            if not items:
                log.warning("Pinterest %s: photo pin carries no image url", pin.pin_id)
                status.error("❌ تصویری برای این پین پینترست پیدا نشد.")
                return False
            log.info("Pinterest %s: kind=photo items=%d", pin.pin_id, len(items))
            status.update("📤 در حال ارسال مدیا...")
            deliver(ctx, items, caption)
        status.finish()
        return True
    except PinterestOversizedError as exc:
        log.warning("Pinterest %s: %s", link, exc)
        status.error(f"⚠️ {exc}")
        return False
    except PinterestError as exc:
        log.warning("Pinterest %s: %s", link, exc)
        status.error(f"❌ {exc}")
        return False
    except Exception:  # noqa: BLE001 - one bad link must not stop the bot
        log.exception("Pinterest link failed: %s", link)
        status.error("❌ خطا در پردازش لینک پینترست.")
        return False


def handle_reddit(ctx: Ctx, link: str, _siblings: frozenset[str] = frozenset()) -> bool:
    """Deliver a Reddit video post, or a pasted direct i.redd.it / v.redd.it link.

    Image posts and galleries have no keyless path from this server; the user
    gets a single Persian line saying so. True only when media went out.
    """
    status = Status(ctx, "⏳ در حال بررسی لینک ردیت...")
    try:
        if is_share_link(link):
            # An app share link hides the real post behind a 301 that only the
            # WARP proxy gets from this server; resolve it, then treat it as a post.
            status.update("🔗 در حال بازکردن لینک اشتراک ردیت...")
            link = resolve_share_link(link)
            log.info("Reddit share link -> %s", link)
        image = direct_image(link)
        if image is not None:
            log.info("Reddit direct image: %s", link)
            status.update("📤 در حال ارسال مدیا...")
            deliver(ctx, [image], f"🔗 {link}")
            status.finish()
            return True
        video = direct_video(link)
        if video is not None:
            caption = f"🔗 {link}"  # a bare CDN link carries no post metadata
        else:
            video = fetch_post_video(link)
            caption = build_post_caption(video)
        status.update("📥 در حال دانلود ویدیو از ردیت...")
        with downloaded_reddit_video(video.video_id) as item:
            log.info("Reddit %s: video_id=%s file=%s", video.post_id, video.video_id,
                     item.source.rsplit("/", 1)[-1])
            status.update("📤 در حال ارسال مدیا...")
            deliver(ctx, [item], caption)
        status.finish()
        return True
    except RedditOversizedError as exc:
        log.warning("Reddit %s: %s", link, exc)
        status.error(f"⚠️ {exc}")
        return False
    except RedditError as exc:
        log.warning("Reddit %s: %s", link, exc)
        status.error(f"❌ {exc}")
        return False
    except Exception:  # noqa: BLE001 - one bad link must not stop the bot
        log.exception("Reddit link failed: %s", link)
        status.error("❌ خطا در پردازش لینک ردیت.")
        return False


def _thread_caption(thread: ThreadResult) -> str:
    """Short byline for the first album (Telegram caps captions at 1024 chars)."""
    from_ = _thread_author_name(thread)
    if thread.total > len(thread.items):
        label = f"🧵 ترد {fa_number(len(thread.items))} از {fa_number(thread.total)} توییت"
    else:
        label = f"🧵 ترد {fa_number(len(thread.items))} توییت"
    if constants.RICH_LAYOUT:
        title = label.split(" ", 1)[1].strip() if label.startswith("🧵") else label
        handle = f"@{html.escape(from_)}" if from_ else ""
        url = _thread_author_url(thread)
        if handle and url.startswith("https://"):
            handle = f'<a href="{html.escape(url, quote=True)}">{handle}</a>'
        return f"🧵 <b>{title}</b> {handle}".rstrip()
    return f"{label} — @{from_}" if from_ else label


def _thread_author_url(thread: ThreadResult) -> str:
    for item in thread.items:
        if item.payload is None:
            continue
        author = item.payload.tweet.get("author")
        if isinstance(author, dict) and (author.get("url") or "").strip():
            return str(author["url"]).strip()
    return ""


def _thread_author_name(thread: ThreadResult) -> str:
    for item in thread.items:
        if item.payload is None:
            continue
        author = item.payload.tweet.get("author")
        if isinstance(author, dict) and (author.get("screen_name") or "").strip():
            return str(author["screen_name"]).strip()
    return ""


def _deliver_thread(ctx: Ctx, status: Status, thread: ThreadResult, payload: TweetPayload) -> bool:
    """Deliver a whole thread. Returns False when there is nothing to deliver.

    Layout chosen for this feature: one continuous text message (chunked by
    ``deliver``/``chunk_text`` when it is long), then every media file of the
    delivered slice as albums. The full thread text is almost always over the
    1024-char caption limit, so the albums wear a short byline instead of the
    body — that is a visible difference from the single-tweet path, where the
    text rides as the caption.
    """
    text = build_thread_text(thread)
    if not text:
        return False

    items = list(thread.media_items())
    notes: list[str] = []

    # A quoted post inside the thread travels as EXTRA media with its own 📎 label,
    # exactly like the single-tweet path, so it can never be mistaken for the
    # thread's own files. The focal item is skipped in the loop: its payload was
    # fetched separately and is handled below with the same 📎 treatment.
    focal_id = thread.requested_id
    extra_items: list[MediaItem] = []
    extra_caption: str | None = None
    for item in thread.items:
        if item.payload is None or item.item_id == focal_id:
            continue
        quote = item.payload.quote
        if quote is not None:
            extra_items.extend(quote.media_items())
            if extra_caption is None:
                extra_caption = _quote_caption(quote.tweet)
            notes += [
                _oversized_note(ov.get("url", ""), f"ویدیوی توییت {fa_number(item.item_id)} نقل‌قول‌شده")
                for ov in quote.oversized_videos
            ]
        notes += [
            _oversized_note(ov.get("url", ""), f"ویدیوی توییت {item.item_id}")
            for ov in item.payload.oversized_videos
        ]

    # The focal tweet, wherever its link pointed inside the chain: as a thread item
    # when it is inside the delivered slice, else from the separately fetched payload
    # (the same post, never a different one).
    focal_payload = next(
        (i.payload for i in thread.items if i.item_id == focal_id and i.payload is not None),
        None,
    ) or payload
    if focal_payload.quote is not None:
        extra_items = list(focal_payload.quote.media_items()) + extra_items
        if extra_caption is None:
            extra_caption = _quote_caption(focal_payload.quote.tweet)
        notes += [
            _oversized_note(ov.get("url", ""), "ویدیوی توییت نقل‌قول‌شده")
            for ov in focal_payload.quote.oversized_videos
        ]
    notes += [
        _oversized_note(ov.get("url", ""), "ویدیو") for ov in focal_payload.oversized_videos
    ]
    if notes:
        text = (text + "\n\n" + "\n".join(notes)).strip()

    # Same delivery-level tail as the single-tweet path: the linked (focal)
    # tweet's own url, deduped against the per-item links of the plain layout.
    tail = source_link_tail(focal_payload.tweet, text)
    if tail:
        text = (text + "\n\n" + tail).strip()

    if not items and not extra_items:
        send_text(ctx, text, parse_mode=_parse_mode())
        status.finish()
        return True

    status.update("📤 در حال ارسال به تلگرام...")
    # deliver() spends the text as a caption when it fits and as message(s) when it
    # does not. When the body had to go out as messages, the last media chunk wears
    # the short thread byline instead, so the albums are still labelled.
    deliver(
        ctx, items, text,
        extra_items=extra_items,
        extra_caption=extra_caption,
        trailing_caption=None if len(text) <= CAPTION_LIMIT else _thread_caption(thread),
        parse_mode=_parse_mode(),
    )
    status.finish()
    return True


def handle_tweet(
    ctx: Ctx,
    tweet_id: str,
    siblings: frozenset[str] = frozenset(),
    delivered_roots: set[str] | None = None,
) -> bool:
    """Deliver a tweet: the whole thread it belongs to when it is part of one.

    The single-tweet fetch still runs first and its answer is the plain failure
    message the user expects when the post is gone. The thread probe only replaces
    that delivery when FxTwitter reports a chain of two or more tweets, so a lone
    tweet is served byte-for-byte as before.

    True only when something reached the chat: the caller uses it to decide whether
    the message that carried the link may be deleted.
    """
    status = Status(ctx, "⏳ در حال بررسی لینک X...")
    try:
        status.update("📥 در حال دریافت محتوای توییت...")
        ctx.action("typing")

        payload = get_tweet_payload(tweet_id, translate_to=TRANSLATE_TO or None)
        if payload is None:
            log.info("Tweet %s: fetch returned nothing", tweet_id)
            status.error("❌ دریافت این توییت ممکن نشد (حذف شده یا حساب خصوصی است).")
            return False

        thread = get_thread_result(tweet_id, translate_to=TRANSLATE_TO or None)
        if thread is not None:
            root_id = thread.root.item_id or thread.requested_id
            if delivered_roots is not None and root_id in delivered_roots:
                # Another link in this same message already delivered this thread;
                # posting it twice would be noise, not completeness.
                log.info(
                    "Tweet %s: thread root %s already delivered from this message; "
                    "skipping the whole-thread copy",
                    tweet_id,
                    root_id,
                )
            elif _deliver_thread(ctx, status, thread, payload):
                if delivered_roots is not None:
                    delivered_roots.add(root_id)
                log.info(
                    "Tweet %s: thread delivered items=%s total=%s truncated=%s media=%s "
                    "translated=%s",
                    tweet_id,
                    len(thread.items),
                    thread.total,
                    thread.truncated,
                    len(thread.media_items()),
                    bool((thread.focal.tweet.get("translation") or {}).get("text")),
                )
                return True

        # Translation gaps (transient AND the deterministic per-language ones) are
        # recovered inside x_client._ensure_translation, for this tweet and for a
        # quoted one; if it still comes back empty the card says so explicitly.

        quote = payload.quote
        if quote is not None and str(quote.tweet.get("id") or "") in siblings:
            # The quoted post was pasted as its own link too, so it already gets a
            # full delivery of its own; rendering the card here would post it twice.
            log.info(
                "Tweet %s: quoted tweet %s is also linked directly; skipping inline card",
                tweet_id,
                quote.tweet.get("id"),
            )
            quote = None
            payload.quote_unavailable = None

        text = build_reply_text(payload.tweet) or ""
        text = (
            text
            + build_quote_section(quote.tweet if quote is not None else None, payload.quote_unavailable)
        ).strip()

        notes = [_oversized_note(ov.get("url", ""), "ویدیو") for ov in payload.oversized_videos]
        if quote is not None:
            notes += [
                _oversized_note(ov.get("url", ""), "ویدیوی توییت نقل‌قول‌شده")
                for ov in quote.oversized_videos
            ]
        if notes:
            text = (text + "\n\n" + "\n".join(notes)).strip()

        items = payload.media_items()
        quote_items = quote.media_items() if quote is not None else []
        quote_caption = _quote_caption(quote.tweet) if quote is not None else None
        # The source link rides at the very end, after ALL composition; the
        # message that carried the link is deleted on success, so the delivery
        # itself must keep the source reachable.
        tail = source_link_tail(payload.tweet, text)
        log.info(
            "Tweet %s: lang=%r translated=%r same_as_original=%r reply_has_translation=%r quote=%r source_tail=%r",
            tweet_id,
            payload.tweet.get("lang"),
            (payload.tweet.get("translation") or {}).get("text", "")[:50],
            (payload.tweet.get("translation") or {}).get("text", "") == payload.tweet.get("text"),
            "ترجمه" in text,
            quote.tweet.get("id") if quote is not None else payload.quote_unavailable,
            bool(tail),
        )
        if not items and not quote_items and not text:
            status.error("❌ محتوای این توییت خالی است.")
            return False
        if tail:
            text = (text + "\n\n" + tail).strip()

        status.update("📤 در حال ارسال به تلگرام...")
        deliver(ctx, items, text, extra_items=quote_items, extra_caption=quote_caption,
                parse_mode=_parse_mode())
        status.finish()
        return True
    except (requests.RequestException, TelegramError) as exc:
        log.warning("X link failed (%s): %s", tweet_id, exc)
        status.error("❌ خطا در پردازش لینک X.")
        return False
    except Exception:  # noqa: BLE001
        log.exception("X link failed: %s", tweet_id)
        status.error("❌ خطا در پردازش لینک X.")
        return False


def handle_youtube_prompt(
    ctx: Ctx, video_id: str, _siblings: frozenset[str] = frozenset()
) -> bool:
    """Prompt the user with format choices when a YouTube link is detected.

    Always False: the file goes out later, from the callback, so the link message
    is not the thing that has been answered yet and DELETE_SOURCE_LINK leaves it.
    """
    ctx.action("typing")
    info = get_video_info(video_id)
    title = html.escape(info.title if info else "YouTube Video")

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "🎬 ویدیو باکیفیت (1080p/720p)", "callback_data": f"yt:{video_id}:high"},
            ],
            [
                {"text": "📱 ویدیو کم‌حجم (480p/360p)", "callback_data": f"yt:{video_id}:low"},
            ],
            [
                {"text": "🎵 فقط صوت (MP3/M4A)", "callback_data": f"yt:{video_id}:audio"},
            ],
            [
                {"text": "❌ انصراف", "callback_data": f"yt:{video_id}:cancel"},
            ],
        ]
    }
    text = (
        f"📹 <b>{title}</b>\n\n"
        "لطفاً کیفیت یا فرمت مورد نظر برای دانلود را انتخاب کنید:"
    )
    send_message(
        ctx.chat_id,
        text,
        reply_to_message_id=ctx.message_id,
        message_thread_id=ctx.thread_id,
        reply_markup=keyboard,
        parse_mode="HTML",
    )
    return False


def handle_youtube_callback(callback_query: dict[str, Any]) -> None:
    cq_id = callback_query["id"]
    data = callback_query.get("data") or ""
    message = callback_query.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    message_id = message.get("message_id")
    thread_id = message.get("message_thread_id") if message.get("is_topic_message") else None

    if not isinstance(chat_id, int) or not message_id:
        answer_callback_query(cq_id)
        return

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "yt":
        answer_callback_query(cq_id)
        return

    _, video_id, fmt_key = parts

    if fmt_key == "cancel":
        answer_callback_query(cq_id, "عملیات لغو شد.")
        delete_message(chat_id, message_id)
        return

    answer_callback_query(cq_id, "در حال شروع دانلود...")
    edit_message_text(chat_id, message_id, "⏳ در حال دانلود از یوتیوب... لطفاً شکیبا باشید.")

    ctx = Ctx(chat_id=chat_id, message_id=message_id, thread_id=thread_id)
    try:
        if fmt_key == "audio":
            ctx.action("upload_voice")
        else:
            ctx.action("upload_video")

        with download_youtube_media(video_id, fmt_key) as (file_path, title, media_type):
            edit_message_text(chat_id, message_id, "📤 در حال ارسال به تلگرام...")
            if media_type == "audio":
                send_audio(
                    chat_id,
                    file_path=file_path,
                    title=title,
                    caption=f"🎵 {title}",
                    message_thread_id=thread_id,
                )
            else:
                item = MediaItem(kind="video", source=file_path)
                send_media(
                    chat_id,
                    item=item,
                    caption=f"🎬 {title}",
                    message_thread_id=thread_id,
                )
        delete_message(chat_id, message_id)
    except YoutubeOversizedError as exc:
        edit_message_text(chat_id, message_id, f"⚠️ {exc}")
    except YoutubeError as exc:
        edit_message_text(chat_id, message_id, f"❌ {exc}")
    except Exception:  # noqa: BLE001
        log.exception("YouTube download failed for %s (%s)", video_id, fmt_key)
        edit_message_text(chat_id, message_id, "❌ خطا در پردازش لینک یوتیوب.")


# ---------------------------------------------------------------------------
# Update handling
# ---------------------------------------------------------------------------


def get_message_text(message: dict[str, Any]) -> str:
    """Message text/caption, plus the targets of hidden links ("text_link")."""
    if message.get("text"):
        text, entities = message["text"], message.get("entities")
    else:
        text, entities = message.get("caption") or "", message.get("caption_entities")

    hidden = [
        e["url"] for e in entities or [] if e.get("type") == "text_link" and e.get("url")
    ]
    return "\n".join([text.strip(), *hidden]).strip()


def should_process_chat(chat_type: str | None) -> bool:
    return chat_type in ALLOWED_CHAT_TYPES


def process_message(message: dict[str, Any]) -> None:
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if not isinstance(chat_id, int) or not should_process_chat(chat.get("type")):
        return
    if (message.get("from") or {}).get("is_bot"):
        return  # avoid bot-to-bot loops

    text = get_message_text(message)
    if not text:
        return

    ctx = Ctx(
        chat_id=chat_id,
        message_id=message.get("message_id"),
        thread_id=message.get("message_thread_id") if message.get("is_topic_message") else None,
        # A reply to a deleted message reads as "↩ پیام حذف‌شده", so the anchor is
        # dropped together with the link it quotes.
        reply_enabled=not constants.DELETE_SOURCE_LINK,
    )

    tweet_ids = extract_tweet_ids(text)
    # Every tweet id in this message, so a handler can tell that a quoted post is
    # already being delivered on its own instead of posting it a second time.
    siblings = frozenset(tweet_ids)

    # Thread roots already delivered by this message: several links from one
    # thread must not paste the same thread once per link.
    delivered_roots: set[str] = set()

    jobs: list[tuple[Callable[..., bool], str]] = [
        (handle_instagram, code) for code in extract_instagram_shortcodes(text)
    ] + [
        (handle_tweet, tweet_id) for tweet_id in tweet_ids
    ] + [
        (handle_youtube_prompt, yt_id) for yt_id in extract_youtube_ids(text)
    ]
    # Newer sites are appended behind the kill switches, so the pre-feature
    # job list above stays byte-identical when both knobs are "off".
    if constants.PINTEREST_FETCH != "off":
        jobs += [(handle_pinterest, link) for link in extract_pinterest_links(text)]
    if constants.REDDIT_FETCH != "off":
        jobs += [(handle_reddit, link) for link in extract_reddit_links(text)]
    if not jobs and re.search(r"pinterest|pin\.it|reddit|redd\.it", text, re.IGNORECASE):
        # "Nothing happened" must leave a trace: a link to a new site that no
        # pattern recognised is logged (first 120 chars) instead of dropped.
        log.info("link text matched no handler: %r", text[:120])

    delivered = False
    for handler, link_id in jobs[:MAX_LINKS_PER_MESSAGE]:
        if handler is handle_tweet:
            ok = handler(ctx, link_id, siblings, delivered_roots=delivered_roots)
        else:
            ok = handler(ctx, link_id, siblings)
        delivered = delivered or bool(ok)

    # The link the user sent is only spent once its content is actually in the
    # chat; a failed link stays visible so it can be retried by re-sending.
    if delivered and constants.DELETE_SOURCE_LINK:
        delete_source_message(ctx, message.get("date"))


def delete_source_message(ctx: Ctx, sent_at: Any) -> None:
    """Delete the message that carried the link (Bot API: allowed in private chats).

    A group needs the can_delete_messages right; whatever Telegram refuses is
    logged and changes nothing about the delivery that already happened.
    """
    if ctx.message_id is None:
        return
    age = time.time() - int(sent_at or 0)
    if sent_at and age > constants.DELETE_SOURCE_LINK_MAX_AGE_S:
        log.info("keeping source message %s: %ds old, past the delete window",
                 ctx.message_id, int(age))
        return
    try:
        delete_message(ctx.chat_id, ctx.message_id)
        log.info("deleted source message %s in chat %s (age %ds)",
                 ctx.message_id, ctx.chat_id, int(age))
    except TelegramError as exc:
        log.info("could not delete source message %s: %s", ctx.message_id, exc)


def process_update(update: dict[str, Any]) -> None:
    cq = update.get("callback_query")
    if cq:
        handle_youtube_callback(cq)
        return

    message = update.get("message")
    if message is None and PROCESS_EDITED_MESSAGES:
        message = update.get("edited_message")
    if message:
        process_message(message)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


class _RedactingFormatter(logging.Formatter):
    """Safety net: never let the bot token reach the logs."""

    def format(self, record: logging.LogRecord) -> str:
        output = super().format(record)
        token = constants.BOT_TOKEN
        return output.replace(token, "***") if token else output


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        _RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), handlers=[handler])
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _request_stop(signum: int, _frame: Any) -> None:
    global _stop
    _stop = True
    log.info("Signal %s received, shutting down after the current poll...", signum)


def main() -> None:
    configure_logging()

    if not constants.BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is missing in .env")

    # SIGTERM (systemd / Docker) stops gracefully; Ctrl+C interrupts immediately.
    signal.signal(signal.SIGTERM, _request_stop)

    purge_temp_dir()

    try:
        me = get_me()
    except TelegramError as exc:
        raise SystemExit(f"Cannot connect to Telegram: {exc}")
    log.info("Bot is running as @%s", me.get("username", "unknown"))

    try:
        run_loop()
    except KeyboardInterrupt:
        pass
    log.info("Bye.")


def _run_update_safely(update: dict[str, Any]) -> None:
    update_id = update.get("update_id")
    try:
        process_update(update)
    except Exception:  # noqa: BLE001
        # Log and move on. The offset is advanced regardless, otherwise
        # one failing update would be re-fetched and re-fail forever.
        log.exception("Update %s failed", update_id)


def run_loop() -> None:
    offset = load_last_update_id(OFFSET_FILE)
    failures = 0
    inflight: set[Future[None]] = set()

    with ThreadPoolExecutor(max_workers=WORKER_THREADS, thread_name_prefix="tgworker") as pool:
        while not _stop:
            inflight = {f for f in inflight if not f.done()}

            try:
                updates = get_updates(offset, allow_edited=PROCESS_EDITED_MESSAGES)
                failures = 0
            except Exception as exc:  # noqa: BLE001 - network hiccups, 409 conflicts, ...
                failures += 1
                delay = min(3 * 2 ** (failures - 1), 60)  # 3s, 6s, 12s ... max 60s
                log.warning("getUpdates failed (%s); retrying in %ss", exc, delay)
                time.sleep(delay)
                continue

            for update in updates:
                update_id = update["update_id"]
                log.info("Processing update_id=%s", update_id)
                offset = update_id + 1
                save_last_update_id(OFFSET_FILE, offset)
                inflight.add(pool.submit(_run_update_safely, update))

            if not updates:
                time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
