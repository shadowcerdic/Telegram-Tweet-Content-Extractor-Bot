import contextlib
import json
import os
import sys
import unittest
from unittest import mock

import requests

import constants
import downloader
import helpers
import main
import pinterest_client
import reddit_client
from main import Ctx
from models import MediaItem
from pinterest_client import (
    PinterestError,
    PinterestPin,
    PinterestOversizedError,
    build_pin_caption,
    fetch_pin,
    pin_photo_items,
    pin_url,
)
from reddit_client import (
    RedditNotVideoError,
    RedditVideo,
    build_post_caption,
    direct_image,
    direct_video,
    fetch_post_video,
    is_share_link,
    resolve_share_link,
)


def _response(status=200, body=None, url="", text=None, location=None):
    response = mock.Mock()
    response.status_code = status
    response.url = url
    response.text = text if text is not None else (json.dumps(body) if body is not None else "")
    response.json.return_value = body
    response.headers = {"Location": location} if location else {}
    return response


def _pin_resource(data, error=None):
    return {"resource_response": {"data": data, "error": error}}


PHOTO_PIN = _pin_resource({
    "title": "Origami crane",
    "description": "Paper folding tutorial",
    "is_video": False,
    "images": {"orig": {"url": "https://i.pinimg.com/originals/aa/bb/cc/abc.jpg", "width": 1000, "height": 1500}},
    "carousel_slots": [
        {"id": 1, "images": {"orig": {"url": "https://i.pinimg.com/originals/aa/bb/cc/abc.jpg"}}},
        {"id": 2, "images": {"orig": {"url": "https://i.pinimg.com/originals/dd/ee/ffd/def.jpg"}}},
    ],
    "pinner": {"username": "folder", "full_name": "Fold Er"},
    "board": {"name": "Paper"},
    "repin_count": 12,
})
VIDEO_PIN = _pin_resource({
    "title": "Origami",
    "is_video": True,
    "videos": {"video_list": {"V_720P": {"url": "https://v1.pinimg.com/videos/mc/720p/x.mp4"}}},
    "images": {"orig": {"url": "https://i.pinimg.com/originals/51/22/2f/cover.jpg"}},
    "pinner": {"username": "folder", "full_name": "Fold Er"},
    "board": {"name": "Paper"},
})
STORY_PIN = _pin_resource({
    "title": "Idea pin",
    "is_video": False,
    "story_pin_data": {"pages": [{"image": {"images": {"orig": {"url": "https://i.pinimg.com/originals/st/ory/p1.jpg"}}}}]},
    "pinner": {"username": "maker"},
})
OEMBED = {
    "title": "That small heart attack.",
    "author_name": "Antw87",
    "html": '<blockquote><a href="https://www.reddit.com/r/videos/comments/6rrwyj/">r/videos</a></blockquote>',
}
EMBED_VIDEO = '<html><script>src="https://v.redd.it/zv89llsvexdz/DASHPlaylist.mpd"</script></html>'


class LinkExtraction(unittest.TestCase):
    def test_pinterest_pin_urls_are_canonical_and_deduped(self):
        text = ("see https://www.pinterest.com/pin/664281013778109217/ and "
                "https://in.pinterest.com/pin/664281013778109217/sent/?x=1 plus "
                "https://pin.it/1I8EjfvXA")
        self.assertEqual(
            helpers.extract_pinterest_links(text),
            ["https://www.pinterest.com/pin/664281013778109217/", "https://pin.it/1I8EjfvXA"],
        )

    def test_pinterest_board_and_profile_links_do_not_match(self):
        text = "https://www.pinterest.com/someone/boardname/ https://pinterest.com/hello/"
        self.assertEqual(helpers.extract_pinterest_links(text), [])

    def test_reddit_post_links_keep_subreddit_and_dedupe_by_id(self):
        text = ("https://www.reddit.com/r/videos/comments/6rrwyj/that_small_heart_attack/ "
                "https://old.reddit.com/r/videos/comments/6rrwyj/ "
                "https://www.reddit.com/comments/124pp33 "
                "https://www.reddit.com/user/creepyt0es/comments/nip71r/x/")
        self.assertEqual(
            helpers.extract_reddit_links(text),
            [
                "https://www.reddit.com/r/videos/comments/6rrwyj/",
                "https://www.reddit.com/comments/124pp33/",
                "https://www.reddit.com/u/creepyt0es/comments/nip71r/",
            ],
        )

    def test_reddit_subreddit_and_direct_media_links(self):
        text = ("https://www.reddit.com/r/videos/ https://i.redd.it/abc123.jpg "
                "https://v.redd.it/fvd5ww17x1s91/DASHPlaylist.mpd")
        self.assertEqual(
            helpers.extract_reddit_links(text),
            ["https://i.redd.it/abc123.jpg", "https://v.redd.it/fvd5ww17x1s91/"],
        )

    def test_empty_and_unrelated_text(self):
        self.assertEqual(helpers.extract_pinterest_links(""), [])
        self.assertEqual(helpers.extract_reddit_links("hello https://x.com/a/status/1"), [])

    def test_app_share_links_are_recognised_and_ordered(self):
        share = "https://www.reddit.com/r/PERSIAN/s/MzsFYUgJM8"
        self.assertEqual(helpers.extract_reddit_links(share), [share + "/"])
        self.assertEqual(helpers.extract_reddit_links("see https://www.reddit.com/s/ab12cd34 now"),
                         ["https://www.reddit.com/s/ab12cd34/"])
        # dedupe by code, text order with a regular post link, share link first
        text = f"{share} https://www.reddit.com/r/videos/comments/6rrwyj/ {share}?x=1"
        self.assertEqual(helpers.extract_reddit_links(text),
                         [share + "/", "https://www.reddit.com/r/videos/comments/6rrwyj/"])
        self.assertTrue(is_share_link(share + "/"))
        self.assertFalse(is_share_link("https://www.reddit.com/r/videos/comments/6rrwyj/"))
        self.assertFalse(is_share_link("https://www.reddit.com/r/videos/s/"))


class PinterestClient(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(pinterest_client, "_session")
        self.session = patcher.start()
        self.addCleanup(patcher.stop)

    def test_short_link_expands_to_canonical_pin(self):
        self.session.get.return_value = _response(
            200, url="https://www.pinterest.com/pin/597571444322585367/sent/?invite=1")
        self.assertEqual(pin_url("https://pin.it/1I8EjfvXA"), "https://www.pinterest.com/pin/597571444322585367/")
        self.session.get.assert_called_once_with(
            "https://pin.it/1I8EjfvXA", timeout=constants.REQUEST_TIMEOUT, allow_redirects=True)

    def test_short_link_that_is_not_a_pin_is_an_error(self):
        self.session.get.return_value = _response(200, url="https://www.pinterest.com/board/x/")
        with self.assertRaises(PinterestError):
            pin_url("https://pin.it/nope")

    def test_long_link_needs_no_request(self):
        self.assertEqual(pin_url("https://www.pinterest.com/pin/123/"), "https://www.pinterest.com/pin/123/")
        self.session.get.assert_not_called()

    def test_photo_pin_parses_images_author_and_board(self):
        self.session.get.return_value = _response(200, body=PHOTO_PIN)
        pin = fetch_pin("https://www.pinterest.com/pin/664281013778109217/")
        self.assertFalse(pin.is_video)
        self.assertEqual(pin.kind, "photo")
        self.assertEqual(pin.title, "Origami crane")
        self.assertEqual(pin.author, "folder")
        self.assertEqual(pin.author_name, "Fold Er")
        self.assertEqual(pin.board, "Paper")
        self.assertEqual(pin.image_url, "https://i.pinimg.com/originals/aa/bb/cc/abc.jpg")
        # the slot repeating the cover image is dropped, the second slot stays
        self.assertEqual(pin.extra_images, ("https://i.pinimg.com/originals/dd/ee/ffd/def.jpg",))
        self.assertEqual(
            pin_photo_items(pin),
            [MediaItem("photo", "https://i.pinimg.com/originals/aa/bb/cc/abc.jpg"),
             MediaItem("photo", "https://i.pinimg.com/originals/dd/ee/ffd/def.jpg")],
        )
        call = self.session.get.call_args
        self.assertEqual(call.args[0], constants.PINTEREST_API_URL)
        query = json.loads(call.kwargs["params"]["data"])
        self.assertEqual(query["options"]["id"], "664281013778109217")

    def test_video_and_story_pins_take_the_video_path(self):
        self.session.get.return_value = _response(200, body=VIDEO_PIN)
        video = fetch_pin("https://www.pinterest.com/pin/664281013778109217/")
        self.assertTrue(video.is_video)
        self.assertIsNone(video.image_url)
        self.assertEqual(video.extra_images, ())
        self.session.get.return_value = _response(200, body=STORY_PIN)
        story = fetch_pin("https://www.pinterest.com/pin/1084663891475263837/")
        self.assertTrue(story.is_video)
        self.assertEqual(story.author, "maker")

    def test_missing_or_private_pin_is_a_persian_error(self):
        self.session.get.return_value = _response(200, body=_pin_resource(None))
        with self.assertRaises(PinterestError) as ctx:
            fetch_pin("https://www.pinterest.com/pin/1/")
        self.assertIn("پیدا نشد", str(ctx.exception))
        self.session.get.return_value = _response(200, body=_pin_resource({"x": 1}, error={"message": "nope"}))
        with self.assertRaises(PinterestError):
            fetch_pin("https://www.pinterest.com/pin/1/")
        self.session.get.return_value = _response(404)
        with self.assertRaises(PinterestError):
            fetch_pin("https://www.pinterest.com/pin/1/")
        self.session.get.return_value = _response(429)
        with self.assertRaises(PinterestError) as ctx:
            fetch_pin("https://www.pinterest.com/pin/1/")
        self.assertIn("محدود", str(ctx.exception))

    def test_caption_is_persian_labelled_with_visible_link(self):
        pin = PinterestPin(pin_id="1", url="https://www.pinterest.com/pin/1/", title="T",
                           description="D", author="folder", author_name="Fold Er", board="Paper")
        caption = build_pin_caption(pin)
        self.assertTrue(caption.startswith("T\n\nD\n"))
        self.assertIn("✍️ Fold Er (@folder) — Paper", caption)
        self.assertTrue(caption.endswith("🔗 https://www.pinterest.com/pin/1/"))
        self.assertNotIn("http", caption.replace("https://www.pinterest.com/pin/1/", ""))
        for word in ("Original", "Profile", "Board:", "Pinner"):
            self.assertNotIn(word, caption)

    def test_caption_truncates_long_text_to_the_caption_limit(self):
        pin = PinterestPin(pin_id="1", url="https://www.pinterest.com/pin/1/", title="T",
                           description="x" * 3000)
        caption = build_pin_caption(pin)
        self.assertLessEqual(len(caption), constants.CAPTION_LIMIT)
        self.assertTrue(caption.endswith("🔗 https://www.pinterest.com/pin/1/"))
        self.assertIn("…", caption)

    def test_description_starting_with_title_is_not_repeated(self):
        pin = PinterestPin(pin_id="1", url="https://www.pinterest.com/pin/1/", title="Hello",
                           description="Hello world")
        self.assertEqual(build_pin_caption(pin).splitlines()[0:3], ["Hello", "", "world"])


class RedditClient(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(reddit_client, "_session")
        self.session = patcher.start()
        self.addCleanup(patcher.stop)
        self.post = "https://www.reddit.com/r/videos/comments/6rrwyj/"

    def test_video_post_resolves_title_author_and_video_id(self):
        self.session.get.side_effect = [_response(200, body=OEMBED), _response(200, text=EMBED_VIDEO)]
        video = fetch_post_video(self.post)
        self.assertEqual(
            video,
            RedditVideo(post_id="6rrwyj", url=self.post, video_id="zv89llsvexdz",
                        title="That small heart attack.", author="Antw87", subreddit="videos"),
        )
        self.assertEqual(self.session.get.call_args_list[0].args[0], constants.REDDIT_OEMBED_URL)
        self.assertEqual(
            self.session.get.call_args_list[1].args[0], constants.REDDIT_MEDIAEMBED_URL + "6rrwyj")

    def test_subreddit_is_read_from_oembed_when_the_link_has_none(self):
        self.session.get.side_effect = [_response(200, body=OEMBED), _response(200, text=EMBED_VIDEO)]
        video = fetch_post_video("https://www.reddit.com/comments/6rrwyj/")
        self.assertEqual(video.subreddit, "videos")

    def test_oembed_failure_is_tolerated(self):
        self.session.get.side_effect = [_response(403), _response(200, text=EMBED_VIDEO)]
        video = fetch_post_video(self.post)
        self.assertEqual(video.title, "")
        self.assertEqual(build_post_caption(video).splitlines()[0], "ویدیوی ردیت")

    def test_non_video_post_is_a_persian_single_line(self):
        self.session.get.side_effect = [_response(200, body=OEMBED), _response(404, text="<title>404")]
        with self.assertRaises(RedditNotVideoError) as ctx:
            fetch_post_video(self.post)
        self.assertEqual(len(str(ctx.exception).splitlines()), 1)
        self.assertIn("ویدیو نیست", str(ctx.exception))
        self.session.get.side_effect = [_response(200, body=OEMBED), _response(200, text="<html></html>")]
        with self.assertRaises(RedditNotVideoError):
            fetch_post_video(self.post)

    def test_caption_is_persian_labelled_with_visible_link(self):
        video = RedditVideo(post_id="6rrwyj", url=self.post, video_id="zv89llsvexdz",
                            title="That small heart attack.", author="Antw87", subreddit="videos")
        caption = build_post_caption(video)
        self.assertEqual(
            caption, f"That small heart attack.\n✍️ u/Antw87 — r/videos\n🔗 {self.post}")
        long = build_post_caption(RedditVideo(post_id="1", url=self.post, video_id="x" * 10, title="t" * 3000))
        self.assertLessEqual(len(long), constants.CAPTION_LIMIT)
        self.assertTrue(long.endswith(f"🔗 {self.post}"))

    def test_direct_media_links(self):
        self.assertEqual(direct_video("https://v.redd.it/fvd5ww17x1s91/").video_id, "fvd5ww17x1s91")
        self.assertIsNone(direct_video(self.post))
        self.assertEqual(direct_image("https://i.redd.it/abc123.jpg"), MediaItem("photo", "https://i.redd.it/abc123.jpg"))
        self.assertIsNone(direct_image("https://i.redd.it/abc123.exe"))
        self.session.get.assert_not_called()

    SHARE = "https://www.reddit.com/r/PERSIAN/s/MzsFYUgJM8/"
    TARGET = ("https://www.reddit.com/r/PERSIAN/comments/1y68wuh/in_other_words_x/"
              "?share_id=zhzJLO1qdxOVYpJPMLHZ0&utm_content=1&utm_medium=ios_app")
    CANONICAL = "https://www.reddit.com/r/PERSIAN/comments/1y68wuh/"

    def test_share_link_resolves_through_the_proxy_first(self):
        self.session.get.return_value = _response(301, location=self.TARGET)
        self.assertEqual(resolve_share_link(self.SHARE), self.CANONICAL)
        call = self.session.get.call_args
        self.assertEqual(call.args[0], self.SHARE)
        self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(call.kwargs["proxies"], {"http": constants.REDDIT_SHARE_PROXY,
                                                  "https": constants.REDDIT_SHARE_PROXY})

    def test_share_link_falls_back_to_direct_when_the_proxy_is_unusable(self):
        self.session.get.side_effect = [
            requests.exceptions.InvalidSchema("Missing dependencies for SOCKS support."),
            _response(301, location=self.TARGET),
        ]
        self.assertEqual(resolve_share_link(self.SHARE), self.CANONICAL)
        self.assertIsNone(self.session.get.call_args_list[1].kwargs["proxies"])

    def test_share_link_off_never_touches_the_proxy(self):
        self.session.get.return_value = _response(301, location=self.TARGET)
        with mock.patch.object(constants, "REDDIT_SHARE_PROXY", "off"):
            # the subreddit comes from the redirect target, not from the share link
            self.assertEqual(resolve_share_link("https://www.reddit.com/s/ab12cd34/"), self.CANONICAL)
        self.assertEqual(self.session.get.call_count, 1)
        self.assertIsNone(self.session.get.call_args.kwargs["proxies"])

    def test_share_link_blocked_everywhere_is_a_persian_single_line(self):
        self.session.get.side_effect = [_response(403), _response(403)]
        with self.assertRaises(reddit_client.RedditError) as ctx:
            resolve_share_link(self.SHARE)
        self.assertEqual(len(str(ctx.exception).splitlines()), 1)
        self.session.get.side_effect = [_response(301, location="https://www.reddit.com/user/someone/"),
                                        _response(301, location="https://www.reddit.com/user/someone/")]
        with self.assertRaises(reddit_client.RedditError) as ctx:
            resolve_share_link(self.SHARE)
        self.assertIn("پست", str(ctx.exception))

    def test_share_link_to_a_user_post_keeps_the_u_prefix(self):
        self.session.get.side_effect = [_response(403), _response(
            302, location="https://www.reddit.com/user/Someone/comments/abc123/x/?x=1")]
        self.assertEqual(resolve_share_link("https://www.reddit.com/s/ab12cd34/"),
                         "https://www.reddit.com/u/Someone/comments/abc123/")


class _FakeYDL:
    """Stands in for yt_dlp.YoutubeDL: records opts and writes one output file."""
    last_opts: dict = {}

    def __init__(self, opts):
        _FakeYDL.last_opts = dict(opts)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        _FakeYDL.last_url = url
        out = _FakeYDL.last_opts["outtmpl"]
        folder = os.path.dirname(out)
        if "%(id)s" in out:
            with open(os.path.join(folder, "pin1.mp4"), "wb") as handle:
                handle.write(b"0" * 16)
        else:  # reddit: a pre-merge part plus the merged file
            with open(os.path.join(folder, "reddit.f123.mp4"), "wb") as handle:
                handle.write(b"0" * 1024)
            with open(os.path.join(folder, "reddit.f140.m4a"), "wb") as handle:
                handle.write(b"0" * 512)
            with open(os.path.join(folder, "reddit.mp4"), "wb") as handle:
                handle.write(b"0" * 2048)


class Downloads(unittest.TestCase):
    def test_pin_video_prefers_progressive_mp4_and_cleans_up(self):
        pin = PinterestPin(pin_id="pin1", url="https://www.pinterest.com/pin/pin1/", is_video=True)
        with mock.patch.object(pinterest_client.yt_dlp, "YoutubeDL", _FakeYDL), \
             mock.patch.object(pinterest_client, "ffmpeg_location", return_value="/x/ffmpeg"):
            with pinterest_client.downloaded_pin_video(pin) as item:
                self.assertEqual(item.kind, "video")
                self.assertEqual(os.path.basename(item.source), "pin1.mp4")
                folder = os.path.dirname(item.source)
                self.assertEqual(
                    _FakeYDL.last_opts["format"],
                    "bestvideo[width<=720]+bestaudio/bestvideo[height<=720]+bestaudio/"
                    "best[width<=720]/best[height<=720]/best")
                self.assertEqual(_FakeYDL.last_opts["ffmpeg_location"], "/x/ffmpeg")
                self.assertEqual(_FakeYDL.last_url, pin.url)
                self.assertNotIn("proxy", _FakeYDL.last_opts)
            self.assertFalse(os.path.exists(folder))

    def test_reddit_video_merges_dash_and_skips_part_files(self):
        with mock.patch.object(reddit_client.yt_dlp, "YoutubeDL", _FakeYDL):
            with reddit_client.downloaded_reddit_video("fvd5ww17x1s91") as item:
                self.assertEqual(os.path.basename(item.source), "reddit.mp4")
                self.assertEqual(_FakeYDL.last_url, "https://v.redd.it/fvd5ww17x1s91/DASHPlaylist.mpd")
                self.assertEqual(_FakeYDL.last_opts["merge_output_format"], "mp4")
                self.assertTrue(_FakeYDL.last_opts["format"].startswith("bestvideo[height<=720]+bestaudio"))
            self.assertFalse(os.path.exists(os.path.dirname(item.source)))

    def test_oversized_download_is_refused(self):
        with mock.patch.object(reddit_client, "MAX_UPLOAD_BYTES", 1000), \
             mock.patch.object(reddit_client.yt_dlp, "YoutubeDL", _FakeYDL):
            with self.assertRaises(reddit_client.RedditOversizedError):
                with reddit_client.downloaded_reddit_video("fvd5ww17x1s91"):
                    self.fail("oversized file was yielded")
        with mock.patch.object(pinterest_client, "MAX_UPLOAD_BYTES", 8), \
             mock.patch.object(pinterest_client.yt_dlp, "YoutubeDL", _FakeYDL):
            pin = PinterestPin(pin_id="pin1", url="https://www.pinterest.com/pin/pin1/", is_video=True)
            with self.assertRaises(PinterestOversizedError):
                with pinterest_client.downloaded_pin_video(pin):
                    self.fail("oversized file was yielded")

    def test_ffmpeg_location_falls_back_to_path_lookup(self):
        with mock.patch.object(downloader, "_ffmpeg_checked", False), \
             mock.patch.dict(sys.modules, {"imageio_ffmpeg": None}):
            self.assertIsNone(downloader.ffmpeg_location())
        fake = mock.Mock()
        fake.get_ffmpeg_exe.return_value = "/venv/site-packages/imageio_ffmpeg/binaries/ffmpeg"
        with mock.patch.object(downloader, "_ffmpeg_checked", False), \
             mock.patch.dict(sys.modules, {"imageio_ffmpeg": fake}):
            self.assertEqual(downloader.ffmpeg_location(), "/venv/site-packages/imageio_ffmpeg/binaries/ffmpeg")
            downloader.ffmpeg_location()
            self.assertEqual(fake.get_ffmpeg_exe.call_count, 1)  # looked up once


class Handlers(unittest.TestCase):
    def setUp(self):
        self.ctx = Ctx(chat_id=10, message_id=99, thread_id=None)
        patches = {
            "send_message": mock.patch.object(main, "send_message", return_value={"message_id": 5}),
            "edit_message_text": mock.patch.object(main, "edit_message_text"),
            "delete_message": mock.patch.object(main, "delete_message"),
            "send_media": mock.patch.object(main, "send_media"),
            "send_media_group": mock.patch.object(main, "send_media_group"),
            "send_chat_action": mock.patch.object(main, "send_chat_action"),
        }
        self.m = {k: p.start() for k, p in patches.items()}
        self.addCleanup(mock.patch.stopall)

    def _photo_pin(self):
        return PinterestPin(pin_id="1", url="https://www.pinterest.com/pin/1/", title="T",
                            author="a", image_url="https://i.pinimg.com/originals/a.jpg")

    def test_pinterest_photo_pin_goes_out_by_url_with_caption(self):
        pin = self._photo_pin()
        with mock.patch.object(main, "fetch_pin", return_value=pin):
            self.assertTrue(main.handle_pinterest(self.ctx, pin.url))
        self.m["send_media"].assert_called_once_with(
            10, MediaItem("photo", "https://i.pinimg.com/originals/a.jpg"),
            caption=build_pin_caption(pin), reply_to_message_id=99)
        self.assertEqual(self.m["send_message"].call_args.args[1], "⏳ در حال بررسی لینک پینترست...")
        self.m["delete_message"].assert_called_once_with(10, 5)

    def test_pinterest_carousel_goes_out_as_one_album(self):
        pin = PinterestPin(pin_id="1", url="https://www.pinterest.com/pin/1/",
                           image_url="https://i.pinimg.com/1.jpg",
                           extra_images=("https://i.pinimg.com/2.jpg", "https://i.pinimg.com/3.jpg"))
        with mock.patch.object(main, "fetch_pin", return_value=pin):
            self.assertTrue(main.handle_pinterest(self.ctx, pin.url))
        self.m["send_media"].assert_not_called()
        self.assertEqual(len(self.m["send_media_group"].call_args.args[1]), 3)

    def test_pinterest_video_pin_is_downloaded_then_sent(self):
        pin = PinterestPin(pin_id="1", url="https://www.pinterest.com/pin/1/", is_video=True, title="V")

        @contextlib.contextmanager
        def fake_download(pin_arg):
            yield MediaItem("video", "/tmp/x/pin.mp4")

        with mock.patch.object(main, "fetch_pin", return_value=pin), \
             mock.patch.object(main, "downloaded_pin_video", fake_download):
            self.assertTrue(main.handle_pinterest(self.ctx, pin.url))
        self.m["send_media"].assert_called_once_with(
            10, MediaItem("video", "/tmp/x/pin.mp4"), caption=build_pin_caption(pin), reply_to_message_id=99)

    def test_pinterest_errors_are_single_persian_lines(self):
        with mock.patch.object(main, "fetch_pin", side_effect=PinterestError("این پین پیدا نشد.")):
            self.assertFalse(main.handle_pinterest(self.ctx, "https://www.pinterest.com/pin/1/"))
        self.assertEqual(self.m["edit_message_text"].call_args.args[2], "❌ این پین پیدا نشد.")
        self.m["send_media"].assert_not_called()
        self.m["edit_message_text"].reset_mock()
        with mock.patch.object(main, "fetch_pin", side_effect=PinterestOversizedError("بزرگ است")):
            self.assertFalse(main.handle_pinterest(self.ctx, "https://www.pinterest.com/pin/1/"))
        self.assertEqual(self.m["edit_message_text"].call_args.args[2], "⚠️ بزرگ است")
        self.m["edit_message_text"].reset_mock()
        with mock.patch.object(main, "fetch_pin", side_effect=RuntimeError("boom")):
            self.assertFalse(main.handle_pinterest(self.ctx, "https://www.pinterest.com/pin/1/"))
        self.assertEqual(self.m["edit_message_text"].call_args.args[2], "❌ خطا در پردازش لینک پینترست.")

    def test_reddit_video_post_is_downloaded_then_sent(self):
        video = RedditVideo(post_id="6rrwyj", url="https://www.reddit.com/r/videos/comments/6rrwyj/",
                            video_id="zv89llsvexdz", title="T", author="A", subreddit="videos")

        @contextlib.contextmanager
        def fake_download(video_id):
            self.assertEqual(video_id, "zv89llsvexdz")
            yield MediaItem("video", "/tmp/x/reddit.mp4")

        with mock.patch.object(main, "fetch_post_video", return_value=video), \
             mock.patch.object(main, "downloaded_reddit_video", fake_download):
            self.assertTrue(main.handle_reddit(self.ctx, video.url))
        self.m["send_media"].assert_called_once_with(
            10, MediaItem("video", "/tmp/x/reddit.mp4"), caption=build_post_caption(video), reply_to_message_id=99)
        self.assertEqual(self.m["send_message"].call_args.args[1], "⏳ در حال بررسی لینک ردیت...")

    def test_reddit_direct_image_and_video_links(self):
        self.assertTrue(main.handle_reddit(self.ctx, "https://i.redd.it/abc123.jpg"))
        self.m["send_media"].assert_called_with(
            10, MediaItem("photo", "https://i.redd.it/abc123.jpg"),
            caption="🔗 https://i.redd.it/abc123.jpg", reply_to_message_id=99)

        @contextlib.contextmanager
        def fake_download(video_id):
            self.assertEqual(video_id, "fvd5ww17x1s91")
            yield MediaItem("video", "/tmp/x/reddit.mp4")

        self.m["send_media"].reset_mock()
        with mock.patch.object(main, "fetch_post_video") as fetch, \
             mock.patch.object(main, "downloaded_reddit_video", fake_download):
            self.assertTrue(main.handle_reddit(self.ctx, "https://v.redd.it/fvd5ww17x1s91/"))
        fetch.assert_not_called()
        self.assertEqual(self.m["send_media"].call_args.kwargs["caption"], "🔗 https://v.redd.it/fvd5ww17x1s91/")

    def test_reddit_non_video_post_gets_the_single_line(self):
        message = "این پست ردیت ویدیو نیست."
        with mock.patch.object(main, "fetch_post_video", side_effect=RedditNotVideoError(message)):
            self.assertFalse(main.handle_reddit(self.ctx, "https://www.reddit.com/r/aww/comments/90bu6w/"))
        self.assertEqual(self.m["edit_message_text"].call_args.args[2], f"❌ {message}")
        self.m["send_media"].assert_not_called()

    def test_reddit_share_link_is_resolved_then_treated_as_a_post(self):
        share = "https://www.reddit.com/r/PERSIAN/s/MzsFYUgJM8/"
        canonical = "https://www.reddit.com/r/PERSIAN/comments/1y68wuh/"
        video = RedditVideo(post_id="1y68wuh", url=canonical, video_id="fvd5ww17x1s91", title="T")

        @contextlib.contextmanager
        def fake_download(video_id):
            yield MediaItem("video", "/tmp/x/reddit.mp4")

        with mock.patch.object(main, "resolve_share_link", return_value=canonical) as resolve, \
             mock.patch.object(main, "fetch_post_video", return_value=video) as fetch, \
             mock.patch.object(main, "downloaded_reddit_video", fake_download):
            self.assertTrue(main.handle_reddit(self.ctx, share))
        resolve.assert_called_once_with(share)
        fetch.assert_called_once_with(canonical)
        self.assertEqual(self.m["send_media"].call_args.kwargs["caption"], build_post_caption(video))
        self.assertIn("بازکردن لینک اشتراک",
                      " | ".join(str(c.args[2]) for c in self.m["edit_message_text"].call_args_list))

    def test_reddit_and_pinterest_errors_leave_a_journal_line(self):
        # "Nothing happened" must be diagnosable from the journal: a chat-level
        # error (no traceback) is still logged with the offending link.
        with mock.patch.object(main, "resolve_share_link", side_effect=reddit_client.RedditError("❌ x")):
            with self.assertLogs(main.log, level="WARNING") as logs:
                self.assertFalse(main.handle_reddit(self.ctx, "https://www.reddit.com/s/ab12cd34/"))
        self.assertIn("ab12cd34", logs.output[0])
        with mock.patch.object(main, "fetch_pin", side_effect=pinterest_client.PinterestError("❌ y")):
            with self.assertLogs(main.log, level="WARNING") as logs:
                self.assertFalse(main.handle_pinterest(self.ctx, "https://www.pinterest.com/pin/1/"))
        self.assertIn("pin/1", logs.output[0])

    def test_status_failure_never_aborts_delivery(self):
        pin = self._photo_pin()
        self.m["send_message"].side_effect = main.TelegramError("send", "boom", 400)
        with mock.patch.object(main, "fetch_pin", return_value=pin):
            self.assertTrue(main.handle_pinterest(self.ctx, pin.url))
        self.m["send_media"].assert_called_once()


class Dispatch(unittest.TestCase):
    def setUp(self):
        for name in ("handle_instagram", "handle_tweet", "handle_youtube_prompt",
                     "handle_pinterest", "handle_reddit"):
            patcher = mock.patch.object(main, name, return_value=False)
            setattr(self, name.replace("handle_", "h_"), patcher.start())
            self.addCleanup(patcher.stop)
        self.addCleanup(mock.patch.stopall)
        self.saved = (constants.PINTEREST_FETCH, constants.REDDIT_FETCH)
        self.addCleanup(setattr, constants, "PINTEREST_FETCH", self.saved[0])
        self.addCleanup(setattr, constants, "REDDIT_FETCH", self.saved[1])

    def _message(self, text):
        return {"chat": {"id": 1, "type": "private"}, "from": {"is_bot": False},
                "message_id": 2, "text": text}

    def test_links_are_routed_to_the_new_handlers(self):
        constants.PINTEREST_FETCH = constants.REDDIT_FETCH = "on"
        text = ("https://pin.it/1I8EjfvXA https://www.reddit.com/r/videos/comments/6rrwyj/x/ "
                "https://i.redd.it/abc123.jpg https://www.pinterest.com/pin/555/")
        main.process_message(self._message(text))
        self.h_pinterest.assert_has_calls([mock.call(mock.ANY, "https://pin.it/1I8EjfvXA", frozenset()),
                                           mock.call(mock.ANY, "https://www.pinterest.com/pin/555/", frozenset())])
        self.h_reddit.assert_has_calls([mock.call(mock.ANY, "https://www.reddit.com/r/videos/comments/6rrwyj/", frozenset()),
                                        mock.call(mock.ANY, "https://i.redd.it/abc123.jpg", frozenset())])
        self.h_instagram.assert_not_called()
        self.h_tweet.assert_not_called()

    def test_kill_switches_restore_the_pre_feature_behaviour(self):
        constants.PINTEREST_FETCH = constants.REDDIT_FETCH = "off"
        main.process_message(self._message(
            "https://pin.it/1I8EjfvXA https://www.reddit.com/r/videos/comments/6rrwyj/x/"))
        self.h_pinterest.assert_not_called()
        self.h_reddit.assert_not_called()
        self.h_instagram.assert_not_called()
        self.h_tweet.assert_not_called()

    def test_each_knob_is_independent(self):
        constants.PINTEREST_FETCH, constants.REDDIT_FETCH = "off", "on"
        main.process_message(self._message("https://pin.it/1I8EjfvXA https://www.reddit.com/r/x/comments/abc/"))
        self.h_pinterest.assert_not_called()
        self.h_reddit.assert_called_once()

    def test_existing_sites_are_unaffected(self):
        constants.PINTEREST_FETCH = constants.REDDIT_FETCH = "on"
        main.process_message(self._message(
            "https://x.com/a/status/1 https://www.instagram.com/p/ABC/ https://youtu.be/kJQP7kiw5Fk"))
        self.h_tweet.assert_called_once()
        self.h_instagram.assert_called_once()
        self.h_youtube_prompt.assert_called_once()
        self.h_pinterest.assert_not_called()
        self.h_reddit.assert_not_called()

    def test_app_share_link_is_routed_to_reddit(self):
        constants.PINTEREST_FETCH = constants.REDDIT_FETCH = "on"
        main.process_message(self._message("https://www.reddit.com/r/PERSIAN/s/MzsFYUgJM8"))
        self.h_reddit.assert_called_once()
        self.assertEqual(self.h_reddit.call_args.args[1], "https://www.reddit.com/r/PERSIAN/s/MzsFYUgJM8/")
        self.h_pinterest.assert_not_called()

    def test_unrecognised_link_text_leaves_a_journal_line(self):
        # A Pinterest/Reddit URL shape no pattern knows is logged, not dropped
        # silently; unrelated text stays out of the journal.
        with self.assertLogs(main.log, level="INFO") as logs:
            main.process_message(self._message("https://www.pinterest.com/ideas/"))
        self.assertIn("matched no handler", logs.output[0])
        self.assertIn("pinterest.com/ideas", logs.output[0])
        self.h_pinterest.assert_not_called()
        self.h_reddit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
