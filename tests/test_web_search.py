"""Behaviour tests for web-search parsing, requests, errors, lists and downloads.

Run copied bin/web-search and lib/common.sh in a TemporaryDirectory with our own
.env. A fake curl first on PATH records argv and returns canned JSON or writes
small downloaded assets; no request reaches the network or the repository .env.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

FAKE_CURL = r'''
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["CURL_CALLS"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if "-o" in args:
    if args[-1] == os.environ.get("CURL_FAIL_URL"):
        sys.exit(22)
    Path(args[args.index("-o") + 1]).write_bytes(b"fake asset\n")
else:
    if os.environ.get("CURL_FAIL_REQUEST") == "1":
        print("simulated curl failure", file=sys.stderr)
        sys.exit(22)
    sys.stdout.write(Path(os.environ["CURL_RESPONSE"]).read_text(encoding="utf-8"))
'''


@unittest.skipUnless(shutil.which("jq"), "jq is not installed (web-search needs it)")
class WebSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "root"
        for folder in ("bin", "lib"):
            (self.root / folder).mkdir(parents=True)
        for name in ("bin/web-search", "lib/common.sh"):
            shutil.copy2(REPO / name, self.root / name)
        self.dotenv = self.root / ".env"
        self.dotenv.write_text("# intentionally empty test configuration\n", encoding="utf-8")
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        curl = self.fakebin / "curl"
        curl.write_text(f"#!{sys.executable}\n" + FAKE_CURL, encoding="utf-8")
        curl.chmod(0o755)
        self.calls_file = self.tmp / "calls.jsonl"
        self.response_file = self.tmp / "response.json"
        self.response({"web": {"results": []}})
        self.env = {
            "PATH": str(self.fakebin) + os.pathsep + os.defpath,
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "ST_RUN_ID": "test-run",
            "CURL_CALLS": str(self.calls_file),
            "CURL_RESPONSE": str(self.response_file),
        }
        # Construct the child environment from scratch: no inherited API key,
        # ST_ROOT, ST_VAR, log files, or shell startup hooks can escape isolation.

    def response(self, value):
        self.response_file.write_text(json.dumps(value), encoding="utf-8")

    def run_tool(self, *args, key="test-key", **env):
        child_env = dict(self.env, **env)
        if key is not None:
            child_env["BRAVE_API_KEY"] = key
        return subprocess.run(
            [str(self.root / "bin/web-search"), *args],
            cwd=self.tmp, env=child_env, capture_output=True, text=True, timeout=10,
        )

    def calls(self):
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def assert_success(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def assert_rejected(self, args, message, **kwargs):
        proc = self.run_tool(*args, **kwargs)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn(message, proc.stderr)
        self.assertEqual(self.calls(), [])

    def assert_usage_error(self, args, message, **kwargs):
        proc = self.run_tool(*args, **kwargs)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn(message, proc.stderr)
        self.assertEqual(self.calls(), [])

    def test_invalid_counts_are_rejected_before_request(self):
        for count in ("0", "21", "-1", "1.5", "abc", "01", ""):
            with self.subTest(count=count):
                message = "--count must be an integer 1-20" if count else "--count requires an argument"
                self.assert_usage_error(["--count", count, "query"], message)

    def test_invalid_type_is_rejected_before_request(self):
        self.assert_usage_error(["--type", "books", "query"], "--type must be one of")

    def test_invalid_safesearch_is_rejected_for_each_endpoint(self):
        for kind in ("web", "images", "news", "videos"):
            with self.subTest(kind=kind):
                self.assert_usage_error(["-t", kind, "--safe", "invalid", "query"], "--safe")

    def test_unknown_flag_is_rejected(self):
        self.assert_usage_error(["--bogus", "query"], "unknown flag: --bogus")

    def test_missing_query_is_rejected(self):
        for args in ([], ["--"], ["--json"], [""]):
            with self.subTest(args=args):
                self.assert_usage_error(args, "missing query")

    def test_missing_option_arguments_are_rejected_before_request(self):
        for flag in ("-t", "--type", "-n", "--count", "-o", "--out", "--country", "--safe"):
            for args in ([flag], [flag, ""]):
                with self.subTest(args=args):
                    self.assert_usage_error(args, f"{flag} requires an argument")

    def test_double_dash_keeps_flags_as_query_words(self):
        self.assert_success(self.run_tool("--", "--type", "images", "-n", "2"))
        args = self.calls()[0]
        self.assertIn("q=--type images -n 2", args)
        self.assertIn("https://api.search.brave.com/res/v1/web/search", args)
        self.assertIn("count=10", args)

    def test_default_request_uses_encoded_get_and_environment_key(self):
        self.dotenv.write_text("BRAVE_API_KEY=dotenv-key\n", encoding="utf-8")
        self.assert_success(self.run_tool("red panda", "a&b/é?", key="environment-key"))
        self.assertEqual(self.calls(), [[
            "-fsS", "-G", "https://api.search.brave.com/res/v1/web/search",
            "-H", "Accept: application/json", "-H", "X-Subscription-Token: environment-key",
            "--compressed", "--data-urlencode", "q=red panda a&b/é?",
            "--data-urlencode", "count=10", "--data-urlencode", "safesearch=moderate",
        ]])

    def test_each_endpoint_accepts_count_country_and_safesearch(self):
        for index, kind in enumerate(("web", "images", "news", "videos")):
            with self.subTest(kind=kind):
                args = ["--type", kind, "--count", "20", "--country", "br", "--safe", "off", "query"]
                self.assert_success(self.run_tool(*args))
                self.assertEqual(self.calls()[index], [
                    "-fsS", "-G", f"https://api.search.brave.com/res/v1/{kind}/search",
                    "-H", "Accept: application/json", "-H", "X-Subscription-Token: test-key",
                    "--compressed", "--data-urlencode", "q=query", "--data-urlencode", "count=20",
                    "--data-urlencode", "safesearch=off", "--data-urlencode", "country=br",
                ])

    def test_short_options_and_image_safesearch_normalization(self):
        for index, safe in enumerate(("moderate", "strict", "off")):
            with self.subTest(safe=safe):
                self.assert_success(self.run_tool("-t", "images", "-n", "1", "--safe", safe, "query"))
                self.assertIn("count=1", self.calls()[index])
                expected = "off" if safe == "off" else "strict"
                self.assertIn(f"safesearch={expected}", self.calls()[index])

    def test_dotenv_key_is_used_without_sourcing_other_lines(self):
        marker = self.tmp / "must-not-exist"
        self.dotenv.write_text(
            f"UNRELATED=$(touch '{marker}')\nBRAVE_API_KEY='local=key'\nBRAVE_API_KEY=second\n",
            encoding="utf-8",
        )
        self.assert_success(self.run_tool("query", key=None))
        self.assertIn("X-Subscription-Token: local=key", self.calls()[0])
        self.assertFalse(marker.exists())

    def test_missing_key_is_rejected_with_empty_or_absent_dotenv(self):
        self.assert_rejected(["query"], "BRAVE_API_KEY not set", key=None)
        self.dotenv.unlink()
        self.assert_rejected(["query"], "BRAVE_API_KEY not set", key=None)

    def test_request_failure_is_reported(self):
        proc = self.run_tool("query", CURL_FAIL_REQUEST="1")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Brave API request failed", proc.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_api_error_body_is_reported(self):
        for body, message in (({"error": {"detail": "quota exhausted"}}, "quota exhausted"),
                              ({"error": {"meta": "bad token"}}, "bad token"),
                              ({"message": "service unavailable"}, "service unavailable")):
            with self.subTest(body=body):
                self.response(body)
                proc = self.run_tool("query")
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn(f"Brave API: {message}", proc.stderr)

    def test_empty_results_warn_and_succeed_without_download_directory(self):
        for kind in ("web", "images", "news", "videos"):
            with self.subTest(kind=kind):
                self.response({"web": {"results": []}, "results": []})
                proc = self.run_tool("-t", kind, "--download", "nothing")
                self.assert_success(proc)
                self.assertEqual(proc.stdout, "")
                self.assertIn("no results for: nothing", proc.stderr)
                self.assertFalse((self.root / "var").exists())
        self.assertEqual(len(self.calls()), 4)

    def test_json_prints_response_without_listing_or_download(self):
        raw = '{ "web": {"results": [{"title": "Example", "url": "https://example.test/"}]} }'
        self.response_file.write_text(raw + "\n", encoding="utf-8")
        proc = self.run_tool("--json", "--download", "query")
        self.assert_success(proc)
        self.assertEqual(proc.stdout, raw + "\n")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(len(self.calls()), 1)
        self.assertFalse((self.root / "var").exists())

    def test_web_listing_numbers_results_and_strips_description_html(self):
        self.response({"web": {"results": [
            {"title": "First", "url": "https://example.test/1", "description": "A <b>bold</b> & useful result"},
            {"title": "Second", "url": "https://example.test/2"},
        ]}})
        proc = self.run_tool("query")
        self.assert_success(proc)
        self.assertEqual(proc.stdout, "1. First\n  https://example.test/1\n  A bold & useful result\n\n2. Second\n  https://example.test/2\n  \n\n")
        self.assertEqual(proc.stderr, "")

    def test_images_listing_shows_asset_dimensions_source_and_fallbacks(self):
        self.response({"results": [
            {"title": "Panda", "url": "https://example.test/page", "properties": {"url": "https://img.test/panda.jpg", "width": 640, "height": 480}},
            {"title": "", "source": "Fallback", "url": "https://example.test/fallback"},
            {"url": "https://example.test/untitled"},
        ]})
        proc = self.run_tool("-t", "images", "query")
        self.assert_success(proc)
        self.assertEqual(proc.stdout, "1. Panda\n  https://img.test/panda.jpg  [640x480]\n  https://example.test/page\n\n2. Fallback\n  https://example.test/fallback  [?x?]\n  https://example.test/fallback\n\n3. image\n  https://example.test/untitled  [?x?]\n  https://example.test/untitled\n\n")

    def test_news_listing_shows_age_and_clean_description(self):
        self.response({"results": [
            {"title": "Headline", "url": "https://news.test/1", "age": "2 hours ago", "description": "<b>Breaking</b> story"},
            {"title": "Brief", "url": "https://news.test/2", "age": "", "description": "Update"},
        ]})
        proc = self.run_tool("--type", "news", "query")
        self.assert_success(proc)
        self.assertEqual(proc.stdout, "1. Headline\n  https://news.test/1\n  2 hours ago · Breaking story\n\n2. Brief\n  https://news.test/2\n  Update\n\n")

    def test_videos_listing_shows_metadata_and_omits_missing_fields(self):
        self.response({"results": [
            {"title": "Clip", "url": "https://video.test/1", "video": {"duration": "03:12", "creator": "Ada", "publisher": "Channel"}},
            {"title": "Short", "url": "https://video.test/2", "video": {"creator": "", "publisher": "Other"}},
        ]})
        proc = self.run_tool("-t", "videos", "query")
        self.assert_success(proc)
        self.assertEqual(proc.stdout, "1. Clip\n  https://video.test/1\n  03:12 · Ada · Channel\n\n2. Short\n  https://video.test/2\n  Other\n\n")

    def test_download_images_uses_assets_names_files_and_reports_failure(self):
        urls = ["https://img.test/panda.jpg?size=large#view", "https://img.test/", "https://img.test/bad.png"]
        self.response({"results": [
            {"url": "https://example.test/page", "properties": {"url": urls[0]}},
            {"url": urls[1]}, {"url": urls[2]},
        ]})
        dest = self.tmp / "downloads with spaces"
        proc = self.run_tool("-t", "images", "-d", "-o", str(dest), "query", CURL_FAIL_URL=urls[2])
        self.assert_success(proc)
        files = [dest / "001-panda.jpg", dest / "002-item.bin"]
        self.assertEqual(proc.stdout, "".join(f"{file}\n" for file in files))
        self.assertEqual(sorted(p.name for p in dest.iterdir()), [p.name for p in files])
        for file in files:
            self.assertEqual(file.read_bytes(), b"fake asset\n")
        self.assertIn(f"failed to download: {urls[2]}", proc.stderr)
        self.assertIn(f"downloaded 2/3 to {dest}", proc.stderr)
        self.assertEqual(self.calls()[1:], [
            ["-fsSL", "--max-time", "60", "-o", str(dest / name), url]
            for name, url in zip(("001-panda.jpg", "002-item.bin", "003-bad.png"), urls)
        ])

    def test_download_pages_use_default_directory_for_web_news_and_videos(self):
        dest = self.root / "var/out/web-search/test-run"
        for index, kind in enumerate(("web", "news", "videos")):
            with self.subTest(kind=kind):
                url = f"https://example.test/{kind}#section"
                result = [{"url": url, "properties": {"url": "https://wrong.test/image.jpg"}}]
                self.response({"web": {"results": result}} if kind == "web" else {"results": result})
                proc = self.run_tool("--type", kind, "--download", "query")
                self.assert_success(proc)
                file = dest / f"001-{kind}.bin"
                self.assertEqual(proc.stdout, f"{file}\n")
                self.assertEqual(file.read_bytes(), b"fake asset\n")
                self.assertEqual(self.calls()[2 * index + 1], ["-fsSL", "--max-time", "60", "-o", str(file), url])
                self.assertIn(f"downloaded 1/1 to {dest}", proc.stderr)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["001-news.bin", "001-videos.bin", "001-web.bin"])


if __name__ == "__main__":
    unittest.main()
