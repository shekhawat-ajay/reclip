import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app  # noqa: E402


class ReClipBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_config = app.CONFIG_PATH
        self._orig_app_data = app.APP_DATA_DIR
        self._orig_default_dl = app.DEFAULT_DOWNLOADS
        app.APP_DATA_DIR = self.tmp.name
        app.CONFIG_PATH = os.path.join(self.tmp.name, "config.json")
        app.DEFAULT_DOWNLOADS = os.path.join(self.tmp.name, "default_downloads")
        os.makedirs(app.DEFAULT_DOWNLOADS, exist_ok=True)
        with app._lock:
            app._info_cache.clear()
        self.client = app.app.test_client()

    def tearDown(self):
        app.CONFIG_PATH = self._orig_config
        app.APP_DATA_DIR = self._orig_app_data
        app.DEFAULT_DOWNLOADS = self._orig_default_dl
        self.tmp.cleanup()

    def test_trim_section_validation(self):
        self.assertIsNone(app._build_trim_section("", ""))
        self.assertEqual(app._build_trim_section("0:05", "1:30"), "*0:05-1:30")
        self.assertEqual(app._build_trim_section("10", ""), "*10-inf")
        self.assertEqual(app._build_trim_section("", "45"), "*0-45")
        self.assertEqual(app._build_trim_section("01:02:03", "01:02:10"), "*01:02:03-01:02:10")
        for start, end in [("abc", ""), ("1:75", ""), ("1:00", "0:30"), ("0:30", "0:30")]:
            with self.assertRaises(ValueError):
                app._build_trim_section(start, end)

    def test_filename_templates_and_sanitization(self):
        self.assertEqual(app._format_output_stem("title", "My: Video!", "Creator", "20261226"), "My Video")
        self.assertEqual(app._format_output_stem("uploader_title", "My Video", "Creator/One", "20261226"), "CreatorOne - My Video")
        self.assertEqual(app._format_output_stem("title_date", "My Video", "Creator", "20261226"), "My Video (2026-12-26)")
        self.assertEqual(app._format_output_stem("title_date", "My Video", "Creator", ""), "My Video")
        self.assertEqual(app._sanitize_component("!!!", "fallback"), "fallback")

    def test_subtitle_language_regex(self):
        self.assertTrue(app._SUB_LANG_RE.match("en"))
        self.assertTrue(app._SUB_LANG_RE.match("en-US"))
        self.assertTrue(app._SUB_LANG_RE.match("all"))
        self.assertFalse(app._SUB_LANG_RE.match("en;rm -rf /"))
        self.assertFalse(app._SUB_LANG_RE.match("en.*"))

    def test_playlist_url_detection(self):
        self.assertTrue(app._is_playlist_url("https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(app._is_playlist_url("https://music.youtube.com/playlist?list=OLAK5uy_abc&si=xyz"))
        self.assertTrue(app._is_playlist_url("https://www.youtube.com/@mkbhd/videos"))
        self.assertFalse(app._is_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertFalse(app._is_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123"))
        self.assertFalse(app._is_playlist_url("https://www.youtube.com/shorts/abc123"))

    def test_build_format_list_prefers_direct_with_distinct_sizes(self):
        sample = {
            "duration": 100,
            "formats": [
                {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "protocol": "https", "tbr": 128, "filesize": 1600000},
                {"format_id": "270", "height": 1080, "vcodec": "avc1", "acodec": "none", "protocol": "m3u8_native", "tbr": 4500},
                {"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none", "protocol": "https", "tbr": 3000, "filesize": 37500000},
                {"format_id": "232", "height": 720, "vcodec": "avc1", "acodec": "none", "protocol": "m3u8_native", "tbr": 1500},
                {"format_id": "136", "height": 720, "vcodec": "avc1", "acodec": "none", "protocol": "https", "tbr": 1000, "filesize": 12500000},
                {"format_id": "999", "height": 480, "vcodec": "avc1", "acodec": "none", "protocol": "m3u8_native", "tbr": 800},
            ],
        }
        vid = app.build_format_list(sample, "video")
        self.assertEqual([f["id"] for f in vid], ["137", "136", "999"])
        self.assertEqual(len({f["size"] for f in vid}), 3)
        self.assertTrue(vid[2]["size"].startswith("~"))

        aud = app.build_format_list(sample, "audio")
        self.assertEqual([f["label"] for f in aud], ["320kbps", "256kbps", "192kbps", "128kbps"])

    def test_info_cache_and_routes(self):
        sample = {
            "title": "Demo Video",
            "duration": 60,
            "uploader": "Alice",
            "upload_date": "20261226",
            "webpage_url": "https://example.com/demo",
            "formats": [{"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none", "protocol": "https", "tbr": 2000, "filesize": 10000000}],
        }
        app._set_cached_info("https://example.com/demo", None, sample)

        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)

        r_vid = self.client.post("/api/info", json={"url": "https://example.com/demo", "format": "video"})
        self.assertEqual(r_vid.status_code, 200)
        self.assertEqual(r_vid.get_json()["upload_date"], "20261226")
        self.assertEqual(r_vid.get_json()["formats"][0]["label"], "1080p")

        r_aud = self.client.post("/api/info", json={"url": "https://example.com/demo", "format": "audio"})
        self.assertEqual(r_aud.status_code, 200)
        self.assertEqual(r_aud.get_json()["formats"][0]["label"], "320kbps")

    def test_settings_and_download_validation(self):
        custom = os.path.join(self.tmp.name, "custom_out")
        r_get = self.client.get("/api/settings")
        self.assertEqual(r_get.status_code, 200)
        self.assertIn("ffmpeg_available", r_get.get_json())

        r_set = self.client.post("/api/settings", json={"download_dir": custom})
        self.assertEqual(r_set.status_code, 200)
        self.assertTrue(os.path.isdir(custom))
        self.assertEqual(app.get_download_dir(), custom)

        r_reset = self.client.post("/api/settings", json={"download_dir": ""})
        self.assertEqual(r_reset.status_code, 200)
        self.assertEqual(app.get_download_dir(), app.DEFAULT_DOWNLOADS)

        self.assertEqual(self.client.post("/api/download", json={}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/download", json={"url": "https://example.com", "trim_start": "2:00", "trim_end": "1:00"}).status_code,
            400,
        )


if __name__ == "__main__":
    unittest.main()
