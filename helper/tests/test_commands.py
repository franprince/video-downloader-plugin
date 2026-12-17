import unittest
from pathlib import Path

from bvd.commands import (
    ALLOWED_PROTOCOLS_FILTER,
    DONE_PRINT,
    FFMPEG_PROTOCOL_WHITELIST,
    PARTS_PRINT,
    PROBE_PLAYLIST_PRINT,
    PROBE_PRINT,
    PROGRESS_TEMPLATE,
    build_download_cmd,
    build_probe_cmd,
    decode_json_value,
    parse_json_values,
    sanitize_headers_for_target,
    sanitize_referer,
    validate_headers,
)
from bvd.probe import _parse_probe_stdout, parse_probe
from bvd.ytdlp_plugins import PLUGIN_DIR

URL = "https://vimeo.com/76979871"


def site(**kw):
    return {"url": URL, "kind": "site", "streamKind": None, "extractor": "Vimeo", "referer": None,
            "headers": {}, "height": None, **kw}


def adjacent(cmd, a, b):
    return any(cmd[i] == a and cmd[i + 1] == b for i in range(len(cmd) - 1))


class ProbeCmdTest(unittest.TestCase):
    def test_probe_site_no_cookies(self):
        cmd = build_probe_cmd(site(), None)
        self.assertEqual(cmd[:4], ["yt-dlp", "--ignore-config", "--js-runtimes", "node"])
        self.assertNotIn("-J", cmd)
        for flag in ("--skip-download", "--quiet", "--flat-playlist", "--no-playlist"):
            self.assertIn(flag, cmd)
        # DRM and sign-in failures must stay errors (non-zero exit), not warnings.
        self.assertNotIn("--ignore-no-formats-error", cmd)
        self.assertTrue(adjacent(cmd, "--playlist-end", "1"))
        self.assertTrue(adjacent(cmd, "--print", PROBE_PRINT))
        self.assertTrue(adjacent(cmd, "--print", PROBE_PLAYLIST_PRINT))
        self.assertEqual(cmd[-2:], ["--", URL])
        self.assertNotIn("--cookies", cmd)
        self.assertNotIn("--force-generic-extractor", cmd)

    def test_probe_stream_headers(self):
        req = site(kind="stream", streamKind="hls", url="https://cdn/master.m3u8", headers={
            "Referer": "https://bitfan.net/live/1", "Origin": "https://bitfan.net", "User-Agent": "UA"})
        cmd = build_probe_cmd(req, None)
        # The browser's own Referer for this request is replayed as sent.
        self.assertTrue(adjacent(cmd, "--referer", "https://bitfan.net/live/1"))
        self.assertTrue(adjacent(cmd, "--add-headers", "Origin:https://bitfan.net"))
        self.assertTrue(adjacent(cmd, "--add-headers", "User-Agent:UA"))
        self.assertIn("--force-generic-extractor", cmd)

    def test_embed_referer(self):
        cmd = build_probe_cmd(site(referer="https://blog.example/post"), None)
        self.assertTrue(adjacent(cmd, "--referer", "https://blog.example/"))

    def test_cookies(self):
        cmd = build_probe_cmd(site(), Path("/w/c.txt"))
        self.assertTrue(adjacent(cmd, "--cookies", "/w/c.txt"))

    def test_custom_ytdlp_cmd(self):
        self.assertEqual(build_probe_cmd(site(), None, ["python3", "fake.py"])[:3],
                         ["python3", "fake.py", "--ignore-config"])

    def test_probe_and_download_load_the_same_compatibility_plugins(self):
        probe = build_probe_cmd(site(), None)
        download = build_download_cmd(site(), None, Path("/tmp/x"), False)
        for command in (probe, download):
            self.assertTrue(adjacent(command, "--plugin-dirs", str(PLUGIN_DIR)))

    def test_probe_and_download_omit_proxy_flag_and_include_protocol_restrictions(self):
        probe = build_probe_cmd(site(), None)
        download = build_download_cmd(site(), None, Path("/tmp/x"), False)
        for command in (probe, download):
            self.assertIn("--ignore-config", command)
            self.assertNotIn("--proxy", command)
            self.assertFalse(any(arg.startswith("--proxy") for arg in command))
            self.assertIn("--hls-prefer-native", command)
            self.assertTrue(adjacent(command, "--match-filters", ALLOWED_PROTOCOLS_FILTER))
            self.assertTrue(adjacent(command, "--downloader-args", FFMPEG_PROTOCOL_WHITELIST))
        whitelist_tokens = set(FFMPEG_PROTOCOL_WHITELIST.split()[-1].split(","))
        self.assertIn("file", whitelist_tokens)
        for forbidden in ("tcp", "tls", "http", "https", "httpproxy"):
            self.assertNotIn(forbidden, whitelist_tokens)

    def test_protocol_filter_is_valid_ytdlp_syntax_and_filters_protocols(self):
        from yt_dlp.utils import match_filter_func

        matcher = match_filter_func([ALLOWED_PROTOCOLS_FILTER])

        def rejected(info):
            return matcher({"id": "x", "title": "T", **info}, incomplete=False) is not None

        for protocol in ("https", "http", "m3u8_native", "https+https", "m3u8_native+https",
                         "http_dash_segments+http_dash_segments", "bvd_http_ranges+bvd_http_ranges"):
            with self.subTest(protocol=protocol):
                self.assertFalse(rejected({"protocol": protocol}))
        # Entries without a protocol (flat playlist entries) are not filtered out.
        self.assertFalse(rejected({}))
        for protocol in ("m3u8", "m3u8+https", "https+m3u8", "rtmp", "file", "https+rtmp",
                         "ftp", "mms", "rtsp", "xhttps", "https+"):
            with self.subTest(protocol=protocol):
                self.assertTrue(rejected({"protocol": protocol}))

    def test_probe_print_templates_match_full_payload_parse_probe(self):
        from yt_dlp import YoutubeDL

        full_video = {
            "id": "abc123",
            "title": "Sample Video",
            "thumbnail": "https://i.ytimg.com/vi/abc123/maxresdefault.jpg",
            "duration": 3725,
            "extractor_key": "Youtube",
            "extractor": "youtube",
            "is_live": False,
            "live_status": "not_live",
            "description": "Huge description " * 200,
            "automatic_captions": {"en": [{"url": "https://example.com/cap.vtt", "ext": "vtt"}] * 50},
            "subtitles": {"es": [{"url": "https://example.com/es.vtt", "ext": "vtt"}] * 10},
            "thumbnails": [{"url": f"https://i.ytimg.com/{i}.jpg", "width": 1280} for i in range(40)],
            "heatmap": [{"start_time": i, "end_time": i + 1, "value": 0.5} for i in range(100)],
            "formats": [
                {"format_id": "315", "height": 2160, "vcodec": "vp9", "protocol": "https",
                 "url": "https://cdn/2160.webm", "tbr": 15000, "http_headers": {"User-Agent": "UA"}},
                {"format_id": "299", "height": 1080, "vcodec": "avc1", "protocol": "m3u8_native",
                 "url": "https://cdn/1080.m3u8", "has_drm": False, "filesize": 50_000_000},
                {"format_id": "drm-1080", "height": 1080, "vcodec": "avc1", "protocol": "https",
                 "url": "https://cdn/drm.mp4", "has_drm": True},
                {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "protocol": "https",
                 "url": "https://cdn/audio.m4a"},
            ],
        }
        full_playlist = {
            "_type": "playlist",
            "id": "PL123",
            "title": "My Playlist",
            "extractor_key": "YoutubeTab",
            "extractor": "youtube:tab",
            "entries": [{"id": "e1", "title": "Entry 1"}],
        }

        video_tmpl = PROBE_PRINT.split(":", 1)[1]
        playlist_tmpl = PROBE_PLAYLIST_PRINT.split(":", 1)[1]
        with YoutubeDL({"quiet": True}) as ydl:
            video_line = ydl.evaluate_outtmpl(video_tmpl, full_video)
            playlist_line = ydl.evaluate_outtmpl(playlist_tmpl, full_playlist)

        projected_video = _parse_probe_stdout(video_line)
        self.assertIsNotNone(projected_video)
        self.assertEqual(parse_probe(projected_video, "site"), parse_probe(full_video, "site"))

        projected_playlist = _parse_probe_stdout(f"{video_line}\n{playlist_line}\n")
        self.assertIsNotNone(projected_playlist)
        self.assertEqual(parse_probe(projected_playlist, "site"), parse_probe(full_playlist, "site"))


class DownloadCmdTest(unittest.TestCase):
    def cmd(self, req=None, subs=True):
        return build_download_cmd(req or site(), None, Path("/tmp/x"), subs)

    def test_output_never_contains_the_title(self):
        # yt-dlp expands $VARS and ~ in -o, and its temp names add long format ids; so the
        # title never goes to yt-dlp. Checked with yt-dlp's real filename logic.
        from yt_dlp import YoutubeDL

        cmd = build_download_cmd(site(title="$HOME ${USER} ~ 100%"), None, Path("/tmp/x"), True)
        outtmpl = cmd[cmd.index("-o") + 1]
        paths = dict(cmd[i + 1].split(":", 1) for i, a in enumerate(cmd) if a == "-P")
        with YoutubeDL({"outtmpl": outtmpl, "paths": paths, "quiet": True}) as ydl:
            name = ydl.prepare_filename({"id": "x", "ext": "mp4", "title": "$HOME"})
        self.assertEqual(name, "/tmp/x/video.mp4")

    def test_download_best(self):
        cmd = self.cmd()
        self.assertTrue(adjacent(cmd, "-S", "res,fps,vcodec:h264,acodec:aac"))
        self.assertTrue(adjacent(cmd, "-f", "bv*+ba/b"))
        self.assertTrue(adjacent(cmd, "--merge-output-format", "mp4"))
        self.assertTrue(adjacent(cmd, "--remux-video", "mp4"))
        self.assertTrue(adjacent(cmd, "-N", "8"))
        for flag in ("--no-overwrites", "--no-mtime", "--embed-metadata", "--no-simulate", "--newline"):
            self.assertIn(flag, cmd)
        self.assertTrue(adjacent(cmd, "-P", "home:/tmp/x"))
        self.assertTrue(adjacent(cmd, "-P", "temp:/tmp/x/parts"))
        self.assertTrue(adjacent(cmd, "-o", "video.%(ext)s"))
        self.assertTrue(adjacent(cmd, "--progress-template", PROGRESS_TEMPLATE))
        self.assertTrue(adjacent(cmd, "--print", PARTS_PRINT))
        self.assertTrue(adjacent(cmd, "--print", DONE_PRINT))
        self.assertEqual(cmd[-2:], ["--", URL])

    def test_download_height(self):
        self.assertTrue(adjacent(self.cmd(site(height=1080)), "-S", "res:1080,fps,vcodec:h264,acodec:aac"))

    def test_download_subs_toggle(self):
        on = self.cmd(subs=True)
        self.assertIn("--embed-subs", on)
        self.assertTrue(adjacent(on, "--sub-langs", "all,-live_chat,-danmaku"))
        self.assertNotIn("--write-auto-subs", on)
        off = self.cmd(subs=False)
        self.assertNotIn("--embed-subs", off)
        self.assertNotIn("--sub-langs", off)

    def test_bilibili_comments_are_not_embedded_as_subtitles(self):
        from yt_dlp import YoutubeDL, parse_options

        options = parse_options(self.cmd(subs=True)[1:]).ydl_opts
        subtitles = {
            "en": [{"ext": "srt", "url": "https://example.com/captions.srt"}],
            "danmaku": [{"ext": "xml", "url": "https://example.com/comments.xml"}],
        }
        with YoutubeDL(options) as ydl:
            selected = ydl.process_subtitles("bilibili", subtitles, {})
        self.assertEqual(set(selected), {"en"})


class ValidationTest(unittest.TestCase):
    def test_canonicalizes_allowlisted_headers_case_insensitively(self):
        req = site(headers={
            "referer": "https://bitfan.net/live/1",
            "ORIGIN": "https://bitfan.net",
            "user-agent": "CustomUA/1.0",
        })
        for cmd in (build_probe_cmd(req, None), build_download_cmd(req, None, Path("/tmp/x"), False)):
            self.assertTrue(adjacent(cmd, "--referer", "https://bitfan.net/live/1"))
            self.assertTrue(adjacent(cmd, "--add-headers", "Origin:https://bitfan.net"))
            self.assertTrue(adjacent(cmd, "--add-headers", "User-Agent:CustomUA/1.0"))

    def test_allows_none_or_empty_headers_and_referer(self):
        for req in (site(headers=None, referer=None), site(headers={}, referer=None)):
            cmd = build_probe_cmd(req, None)
            self.assertNotIn("--add-headers", cmd)
            self.assertNotIn("--referer", cmd)

    def test_rejects_disallowed_header_names(self):
        for bad_name in ("X-Injected", "Authorization", "Cookie", "Host", "X-Forwarded-For"):
            req = site(headers={bad_name: "val"})
            with self.subTest(header=bad_name):
                with self.assertRaises(ValueError):
                    build_probe_cmd(req, None)
                with self.assertRaises(ValueError):
                    build_download_cmd(req, None, Path("/tmp/x"), False)

    def test_rejects_control_chars_in_headers_and_referer(self):
        cases = (
            site(headers={"Origin": "https://example.com\r\nX-Extra: 1"}),
            site(headers={"Origin": "https://example.com\nX-Extra: 1"}),
            site(headers={"Origin": "https://example.com\rX-Extra: 1"}),
            site(headers={"User-Agent": "UA\x00evil"}),
            site(headers={"Referer": "https://example.com/page\r\nX-Ref: 1"}),
            site(headers={"Origin\r\n": "https://example.com"}),
            site(referer="https://example.com/page\r\nX-Ref: 1"),
            site(referer="https://example.com/page\nX-Ref: 1"),
            site(referer="https://example.com/page\x00"),
            # Malformed referer is still rejected even when headers supplies a valid Referer.
            site(headers={"Referer": "https://example.com/ok"}, referer="https://example.com/bad\r\n"),
        )
        for req in cases:
            with self.subTest(req=req):
                with self.assertRaises(ValueError):
                    build_probe_cmd(req, None)
                with self.assertRaises(ValueError):
                    build_download_cmd(req, None, Path("/tmp/x"), False)

    def test_rejects_non_string_or_non_mapping_headers_and_referer(self):
        cases = (
            site(headers=["Origin:https://example.com"]),
            site(headers="Origin:https://example.com"),
            site(headers={123: "https://example.com"}),
            site(headers={"Origin": 123}),
            site(headers={"Origin": None}),
            site(referer=123),
            site(referer=["https://example.com"]),
        )
        for req in cases:
            with self.subTest(req=req):
                with self.assertRaises(ValueError):
                    build_probe_cmd(req, None)
                with self.assertRaises(ValueError):
                    build_download_cmd(req, None, Path("/tmp/x"), False)

    def test_rejects_invalid_height_values(self):
        invalid_heights = (True, False, 0, -1, -1080, "1080", "1080,ext:webm", 1080.5, [1080], {"height": 1080})
        for bad_height in invalid_heights:
            with self.subTest(height=bad_height):
                with self.assertRaises(ValueError):
                    build_download_cmd(site(height=bad_height), None, Path("/tmp/x"), False)

    def test_accepts_positive_integer_and_none_height(self):
        cmd_none = build_download_cmd(site(height=None), None, Path("/tmp/x"), False)
        self.assertTrue(adjacent(cmd_none, "-S", "res,fps,vcodec:h264,acodec:aac"))
        cmd_pos = build_download_cmd(site(height=720), None, Path("/tmp/x"), False)
        self.assertTrue(adjacent(cmd_pos, "-S", "res:720,fps,vcodec:h264,acodec:aac"))

    def test_sanitize_referer_enforces_strict_origin_when_cross_origin(self):
        # Same-origin keeps path/query, normalizes default ports, strips userinfo and fragment.
        self.assertEqual(
            sanitize_referer("https://user:pass@vimeo.com:443/76979871?share=copy#top", "https://vimeo.com/76979871"),
            "https://vimeo.com/76979871?share=copy",
        )
        self.assertEqual(
            sanitize_referer("http://example.com:80/watch?a=1#frag", "http://example.com/stream.m3u8"),
            "http://example.com/watch?a=1",
        )
        # Cross-origin reduces to origin + trailing slash (preserving non-default port).
        self.assertEqual(
            sanitize_referer("https://user:pass@blog.example.com/post?token=secret#hash", "https://player.vimeo.com/video/1"),
            "https://blog.example.com/",
        )
        self.assertEqual(
            sanitize_referer("https://blog.example.com:8443/post?a=1", "https://blog.example.com/video.mp4"),
            "https://blog.example.com:8443/",
        )
        # HTTP -> HTTPS upgrade is cross-origin, not a downgrade.
        self.assertEqual(
            sanitize_referer("http://example.com/page?a=1#frag", "https://example.com/video.mp4"),
            "http://example.com/",
        )
        # HTTPS -> HTTP downgrade is dropped.
        self.assertIsNone(sanitize_referer("https://example.com/page", "http://example.com/video.mp4"))
        self.assertIsNone(sanitize_referer("https://example.com/page", "http://cdn.example.net/video.mp4"))
        # Non-HTTP, localhost/.localhost, and non-public IP literals are dropped.
        for bad in (
            "file:///etc/passwd",
            "chrome://settings",
            "ftp://example.com/file",
            "http://localhost/page",
            "https://sub.localhost:3000/page",
            "http://localhost./page",
            "http://127.0.0.1:8080/page",
            "http://10.0.0.1/page",
            "http://192.168.1.10/page",
            "http://[::1]/page",
            "http://[::ffff:127.0.0.1]/page",
            "http://2130706433/page",
            "not-a-url",
            "",
        ):
            with self.subTest(referer=bad):
                self.assertIsNone(sanitize_referer(bad, "https://vimeo.com/76979871"))

    def test_validate_headers_and_commands_sanitize_or_drop_referer(self):
        extra, ref = validate_headers(
            {"Origin": "https://blog.example.com"},
            "https://user:pass@blog.example.com/post?secret=1#frag",
            target_url="https://vimeo.com/76979871",
        )
        self.assertEqual(extra, {"Origin": "https://blog.example.com"})
        self.assertEqual(ref, "https://blog.example.com/")

        # A local or HTTPS->HTTP downgraded embed Referer is omitted from yt-dlp args.
        for bad_req in (
            site(referer="http://127.0.0.1:8080/private"),
            site(url="http://cdn.example.net/stream.m3u8", referer="https://example.com/private"),
        ):
            with self.subTest(req=bad_req):
                for cmd in (build_probe_cmd(bad_req, None), build_download_cmd(bad_req, None, Path("/tmp/x"), False)):
                    self.assertNotIn("--referer", cmd)


    def test_captured_referer_header_is_replayed_unchanged(self):
        extra, ref = validate_headers(
            {"Referer": "https://blog.example.com/watch/1?t=x"},
            "https://blog.example.com/other",
            target_url="https://cdn.example.net/master.m3u8",
        )
        self.assertEqual(ref, "https://blog.example.com/watch/1?t=x")

    def test_sanitize_headers_for_target_handles_same_origin_cross_origin_and_downgrade(self):
        marker_referer = "https://origin-a.test/private/watch?token=INERT_MARKER_TOKEN"
        marker_origin = "https://origin-a.test"
        base = {"Referer": marker_referer, "Origin": marker_origin, "User-Agent": "UA/1"}

        # Same-origin preserves Referer and Origin verbatim.
        same = sanitize_headers_for_target(
            base, "https://origin-a.test/master.m3u8", "https://origin-a.test:443/child.m3u8",
        )
        self.assertEqual(same, base)

        # HTTPS -> HTTPS cross-origin reduces Referer to origin+slash and drops Origin.
        cross_https = sanitize_headers_for_target(
            base, "https://origin-a.test/master.m3u8", "https://origin-b.test/child.m3u8",
        )
        self.assertEqual(cross_https, {"Referer": "https://origin-a.test/", "User-Agent": "UA/1"})

        # HTTPS -> HTTP downgrade drops both Referer and Origin (even on same host).
        for to_url in ("http://origin-b.test/child.m3u8", "http://origin-a.test/child.m3u8"):
            with self.subTest(to_url=to_url):
                downgraded = sanitize_headers_for_target(
                    base, "https://origin-a.test/master.m3u8", to_url,
                )
                self.assertEqual(downgraded, {"User-Agent": "UA/1"})

        # Case-insensitive header keys and non-public/malformed Referer values are handled.
        lower_cross = sanitize_headers_for_target(
            {"referer": marker_referer, "origin": marker_origin, "User-Agent": "UA/1"},
            "https://origin-a.test/a",
            "https://origin-b.test/b",
        )
        self.assertEqual(lower_cross, {"referer": "https://origin-a.test/", "User-Agent": "UA/1"})

        local_ref = sanitize_headers_for_target(
            {"referer": "http://127.0.0.1:8080/secret", "origin": "http://127.0.0.1:8080"},
            "http://origin-a.test/a",
            "http://origin-b.test/b",
        )
        self.assertEqual(local_ref, {})

    def test_validate_headers_with_source_url_enforces_cross_origin_sanitization(self):
        marker_referer = "https://origin-a.test/private/watch?token=INERT_MARKER_TOKEN"
        marker_origin = "https://origin-a.test"
        captured = {"Referer": marker_referer, "Origin": marker_origin, "User-Agent": "UA/1"}

        # Same origin preserves captured Referer and Origin verbatim.
        extra, ref = validate_headers(
            captured,
            target_url="https://origin-a.test/child.m3u8",
            source_url="https://origin-a.test/master.m3u8",
        )
        self.assertEqual(extra, {"Origin": marker_origin, "User-Agent": "UA/1"})
        self.assertEqual(ref, marker_referer)

        # Cross-origin HTTPS reduces Referer to origin-only and drops Origin.
        extra, ref = validate_headers(
            captured,
            target_url="https://origin-b.test/child.m3u8",
            source_url="https://origin-a.test/master.m3u8",
        )
        self.assertEqual(extra, {"User-Agent": "UA/1"})
        self.assertEqual(ref, "https://origin-a.test/")

        # Cross-origin HTTPS->HTTP downgrade drops both Referer and Origin.
        extra, ref = validate_headers(
            captured,
            target_url="http://origin-b.test/child.m3u8",
            source_url="https://origin-a.test/master.m3u8",
        )
        self.assertEqual(extra, {"User-Agent": "UA/1"})
        self.assertIsNone(ref)

    def test_sanitize_referer_handles_none_and_invalid_target_urls(self):
        # target_url=None skips target checks and preserves path/query while stripping userinfo/fragment.
        self.assertEqual(
            sanitize_referer("https://user:pass@example.com:443/watch?v=1#frag", None),
            "https://example.com/watch?v=1",
        )
        # Empty, non-string, malformed, or non-HTTP(S) target_url values return None.
        for bad_target in (
            "",
            123,
            "not-a-url",
            "http://[::1",
            "https://example.com:badport/video.mp4",
            "file:///etc/passwd",
            "ftp://example.com/video.mp4",
            "javascript:alert(1)",
        ):
            with self.subTest(target_url=bad_target):
                self.assertIsNone(sanitize_referer("https://example.com/page?a=1", bad_target))

    def test_dual_invalid_urls_never_match_as_same_origin(self):
        captured = {
            "Referer": "https://origin-a.test/private/watch?token=secret",
            "Origin": "https://origin-a.test",
            "User-Agent": "UA/1",
        }
        invalid_pairs = (
            ("", ""),
            ("not-a-url", "not-a-url"),
            ("http://[::1", "http://[::1"),
            ("file:///tmp/a.m3u8", "file:///tmp/a.m3u8"),
            ("ftp://example.com/a", "ftp://example.com/a"),
        )
        for first_url, second_url in invalid_pairs:
            with self.subTest(first_url=first_url, second_url=second_url):
                self.assertEqual(
                    sanitize_headers_for_target(captured, first_url, second_url),
                    {"User-Agent": "UA/1"},
                )
                extra, ref = validate_headers(
                    captured,
                    target_url=second_url,
                    source_url=first_url,
                )
                self.assertEqual(extra, {"User-Agent": "UA/1"})
                self.assertIsNone(ref)


class FfmpegGuardPluginTest(unittest.TestCase):
    def setUp(self):
        from bvd.ytdlp_plugins import load_plugins
        load_plugins()

    def test_ffmpeg_fd_blocks_network_inputs(self):
        from unittest import mock
        from yt_dlp import YoutubeDL
        from yt_dlp.downloader.external import FFmpegFD
        from yt_dlp.utils import DownloadError

        cases = (
            {"url": "https://cdn.example/playlist.m3u8", "protocol": "m3u8_native", "ext": "mp4"},
            {"url": "http://cdn.example/playlist.m3u8", "protocol": "m3u8", "ext": "mp4"},
            {"url": "tcp://127.0.0.1:9999/canary", "ext": "mp4"},
            {"url": "tls://127.0.0.1:9999/canary", "ext": "mp4"},
            {"url": "crypto:http://127.0.0.1:9999/seg.ts", "ext": "mp4"},
            {"url": "subfile,,start,0,end,100,,:http://127.0.0.1:9999/seg.ts", "ext": "mp4"},
            {"url": "file:///etc/passwd", "ext": "mp4"},
            {"url": "//127.0.0.1/stream.m3u8", "ext": "mp4"},
            {"url": "/tmp/local.ts", "protocol": "https", "ext": "mp4"},
            {
                "url": "/tmp/local.ts",
                "ext": "mp4",
                "requested_formats": [
                    {"url": "/tmp/local.ts"},
                    {"url": "https://cdn.example/audio.m4a", "protocol": "https"},
                ],
            },
        )
        with YoutubeDL({"quiet": True}) as ydl:
            fd = FFmpegFD(ydl, ydl.params)
            with mock.patch("yt_dlp.downloader.external.Popen", side_effect=AssertionError("ffmpeg spawned")):
                for info in cases:
                    with self.subTest(info=info):
                        with self.assertRaises(DownloadError):
                            fd.real_download("/tmp/out.mp4", info)
                        with self.assertRaises(DownloadError):
                            fd._call_downloader("/tmp/out.mp4.part", info)

    def test_hls_fallback_fails_closed_without_connecting_to_loopback_canary(self):
        import socket
        import tempfile
        import threading
        from unittest import mock
        from yt_dlp import YoutubeDL
        from yt_dlp.downloader.hls import HlsFD
        from yt_dlp.utils import DownloadError

        canary_hits = []
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.settimeout(0.05)
        canary_port = listener.getsockname()[1]
        stop_event = threading.Event()

        def accept_loop():
            while not stop_event.is_set():
                try:
                    conn, addr = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                canary_hits.append(addr)
                conn.close()

        thread = threading.Thread(target=accept_loop, daemon=True)
        thread.start()
        self.addCleanup(listener.close)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(stop_event.set)

        manifests = (
            (
                "aes128_tcp_key",
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                "#EXT-X-TARGETDURATION:6\n"
                f'#EXT-X-KEY:METHOD=AES-128,URI="tcp://127.0.0.1:{canary_port}/canary"\n'
                "#EXTINF:6.0,\n"
                "https://cdn.example/seg0.ts\n"
                "#EXT-X-ENDLIST\n",
                {"is_live": False},
            ),
            (
                "sample_aes",
                "#EXTM3U\n"
                "#EXT-X-VERSION:5\n"
                "#EXT-X-TARGETDURATION:6\n"
                f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="tcp://127.0.0.1:{canary_port}/canary"\n'
                "#EXTINF:6.0,\n"
                "https://cdn.example/seg0.ts\n"
                "#EXT-X-ENDLIST\n",
                {"is_live": False},
            ),
            (
                "live_hls",
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                "#EXT-X-TARGETDURATION:6\n"
                "#EXTINF:6.0,\n"
                "https://cdn.example/seg0.ts\n",
                {"is_live": True},
            ),
        )

        with tempfile.TemporaryDirectory() as tmp, YoutubeDL({"quiet": True, "hls_prefer_native": True}) as ydl:
            hls_fd = HlsFD(ydl, ydl.params)
            with mock.patch("yt_dlp.downloader.external.FFmpegFD.available", return_value=True), \
                 mock.patch("yt_dlp.downloader.external.Popen", side_effect=AssertionError("ffmpeg spawned")):
                for name, manifest, extra in manifests:
                    with self.subTest(case=name):
                        out = str(Path(tmp) / f"{name}.mp4")
                        if name == "aes128_tcp_key":
                            # Without hls_media_playlist_data and without pycryptodomex, HlsFD
                            # delegates AES-128 playlists to FFmpegFD; our guard must fail closed.
                            info = {
                                "id": name,
                                "title": name,
                                "url": "https://cdn.example/playlist.m3u8",
                                "protocol": "m3u8_native",
                                "ext": "mp4",
                                **extra,
                            }
                            fake_resp = mock.Mock()
                            fake_resp.url = info["url"]
                            fake_resp.read.return_value = manifest.encode("utf-8")
                            with mock.patch("yt_dlp.downloader.hls.Cryptodome.AES", None), \
                                 mock.patch.object(ydl, "urlopen", return_value=fake_resp):
                                with self.assertRaisesRegex(DownloadError, "Refusing to download network media with ffmpeg"):
                                    hls_fd.real_download(out, info)
                        else:
                            info = {
                                "id": name,
                                "title": name,
                                "url": "https://cdn.example/playlist.m3u8",
                                "protocol": "m3u8_native",
                                "ext": "mp4",
                                "hls_media_playlist_data": manifest,
                                **extra,
                            }
                            with self.assertRaisesRegex(DownloadError, "Refusing to download network media with ffmpeg"):
                                hls_fd.real_download(out, info)

        self.assertEqual(canary_hits, [])

    def test_ffmpeg_guard_allows_local_pipe_and_path_inputs(self):
        from yt_dlp_plugins.postprocessor import ffmpeg_guard

        for info in (
            {"url": "-"},
            {"url": "pipe:"},
            {"url": "pipe:0"},
            {"url": "/tmp/work/video.ts"},
        ):
            with self.subTest(info=info):
                ffmpeg_guard._reject_network_inputs(info)


class JsonParsingTest(unittest.TestCase):
    def test_parse_json_values_single_and_multiple(self):
        self.assertEqual(parse_json_values('"/tmp/out.mp4"'), ["/tmp/out.mp4"])
        self.assertEqual(
            parse_json_values('"133" {"status": "downloading", "downloaded_bytes": 10}'),
            ["133", {"status": "downloading", "downloaded_bytes": 10}],
        )
        self.assertEqual(
            parse_json_values('  {"title": "A"}\t[{"height": 720}]  \n'),
            [{"title": "A"}, [{"height": 720}]],
        )

    def test_parse_json_values_empty_or_whitespace(self):
        self.assertEqual(parse_json_values(""), [])
        self.assertEqual(parse_json_values("   \t\n "), [])

    def test_parse_json_values_raises_value_error_on_malformed_or_trailing_token(self):
        for bad in ("not json", "{broken", '{"title": "C"} NA'):
            with self.subTest(text=bad):
                with self.assertRaises(ValueError):
                    parse_json_values(bad)

    def test_decode_json_value_decodes_prefix_and_returns_end_index(self):
        payload = '{"title": "C"} NA'
        value, end = decode_json_value(payload)
        self.assertEqual(value, {"title": "C"})
        self.assertEqual(payload[end:], " NA")

    def test_decode_json_value_raises_value_error_on_invalid_input(self):
        for bad in ("", "   {}", "{broken", "NA"):
            with self.subTest(text=bad):
                with self.assertRaises(ValueError):
                    decode_json_value(bad)


if __name__ == "__main__":
    unittest.main()
