#!/usr/bin/env python3
"""Offline self-tests: python test_media_dl.py (stdlib + optional real yt-dlp).

Docker/ffmpeg are PATH executables, never real programs. Native downloads use
in-memory HTTP responses at the yt-dlp urlopen transport boundary. No tool
functions are mocked. Run with -m unittest for selection or with
-m trace --count --missing --summary for line coverage.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import runpy
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
spec = importlib.util.spec_from_file_location("media_dl_under_test", HERE / "main.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)
try:
    import yt_dlp
except ImportError:
    yt_dlp = None
    print("SKIP native downloads and impersonation: yt_dlp is not installed")


class MediaDLTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "commands.jsonl"
        self.out = self.base / "out"
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {
            "PATH": str(self.bin), "HOME": str(self.base),
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "ST_ROOT": str(self.base), "ST_VAR": str(self.base / "var"),
            "ST_RUN_ID": "selftest", "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "FAKE_LOG": str(self.log),
            "FAKE_CODES": "{}", "NO_PROXY": "*", "no_proxy": "*",
        }, clear=True).start()
        old_cwd = Path.cwd()
        os.chdir(self.base)
        self.addCleanup(os.chdir, old_cwd)
        # A missed transport interception must fail instead of reaching a network.
        patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")).start()
        if yt_dlp:
            from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
            patch.dict(FFmpegPostProcessor._version_cache, {}, clear=True).start()
            patch.dict(FFmpegPostProcessor._features_cache, {}, clear=True).start()
        self.fake("docker")
        self.fake("ffmpeg")

    def fake(self, name):
        path = self.bin / name
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "name = Path(sys.argv[0]).name\n"
            "with open(os.environ['FAKE_LOG'], 'a') as f:\n"
            "    f.write(json.dumps([name, *sys.argv[1:]]) + '\\n')\n"
            "if name in ('ffmpeg', 'ffprobe'): print(name + ' version 7.0')\n"
            "if name == 'ffprobe' and '-show_streams' in sys.argv: print('codec_name=aac\\ncodec_type=audio')\n"
            "if name == 'ffmpeg' and '-i' in sys.argv: Path(sys.argv[-1].removeprefix('file:')).write_bytes(b'fake encoded mp3')\n"
            "key = ' '.join(sys.argv[1:3])\n"
            "sys.exit(json.loads(os.environ['FAKE_CODES']).get(key, 0))\n",
            encoding="utf-8",
        )
        path.chmod(0o755)

    def commands(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def codes(self, **codes):
        os.environ["FAKE_CODES"] = json.dumps(codes)

    def args(self, **overrides):
        values = dict(output_dir=self.out, playlist=False, max_videos=None,
                      subs=False, subs_only=False, sub_lang="en", sub_format="vtt",
                      js_runtimes="", remote_components="ejs:github",
                      extractor_args=None, player_client=None, impersonate=None,
                      cookies_from_browser=None, cookies=None, video=False,
                      max_height=1080, bitrate="192k", update_image=False)
        values.update(overrides)
        return argparse.Namespace(**values)

    def invoke(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["media-dl", *argv]), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = M.main()
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_audio_defaults(self):
        self.assertEqual(M.build_opts(self.args()), {
            "outtmpl": str(self.out / "%(title)s [%(id)s].%(ext)s"),
            "noplaylist": True, "ignoreerrors": True, "quiet": False,
            "no_warnings": False, "writesubtitles": False,
            "writeautomaticsub": False, "subtitleslangs": [],
            "subtitlesformat": "vtt", "remote_components": {"ejs:github"},
            "format": "bestaudio/best", "postprocessors": [{
                "key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                "preferredquality": "192"}],
        })
        self.assertEqual(M.build_opts(self.args(bitrate="128k"))["postprocessors"][0]["preferredquality"], "128")
        self.assertEqual(M.build_opts(self.args(bitrate="320"))["postprocessors"][0]["preferredquality"], "320")

    def test_video_playlist_subtitles_and_runtime_options(self):
        opts = M.build_opts(self.args(video=True, max_height=720, max_videos=5,
            subs=True, subs_only=True, sub_lang=" pt-BR, ,en ", sub_format="srt",
            js_runtimes="deno,node", remote_components="ejs:github,ejs:npm",
            cookies_from_browser="chrome", cookies=self.base / "cookies.txt"))
        self.assertEqual(opts, {
            "outtmpl": str(self.out / "%(title)s [%(id)s].%(ext)s"),
            "noplaylist": False, "ignoreerrors": True, "quiet": False,
            "no_warnings": False, "writesubtitles": True, "writeautomaticsub": True,
            "subtitleslangs": ["pt-BR", "en"], "subtitlesformat": "srt",
            "skip_download": True, "js_runtimes": {"deno": {}, "node": {}},
            "remote_components": {"ejs:github", "ejs:npm"},
            "cookiesfrombrowser": ("chrome",), "cookiefile": str(self.base / "cookies.txt"),
            "playlistend": 5, "format": "bestvideo[height<=720]+bestaudio/best[height<=720]",
            "merge_output_format": "mp4",
        })
        self.assertFalse(M.build_opts(self.args(playlist=True))["noplaylist"])
        self.assertNotIn("remote_components", M.build_opts(self.args(remote_components="")))

    def test_extractor_merge_and_player_override(self):
        items = [" YouTube : player_client=web,ios; flag; token=a,,b; ;", "youtube:token=c", "vimeo:mode=x"]
        expected = {"youtube": {"player_client": ["web", "ios"], "flag": [], "token": ["c"]}, "vimeo": {"mode": ["x"]}}
        self.assertEqual(M.parse_extractor_args(items), expected)
        opts = M.build_opts(self.args(extractor_args=items, player_client="tv,,web"))
        expected["youtube"]["player_client"] = ["tv", "web"]
        self.assertEqual(opts["extractor_args"], expected)
        self.assertEqual(M.build_opts(self.args(player_client="ios"))["extractor_args"], {"youtube": {"player_client": ["ios"]}})
        self.assertEqual(M.parse_extractor_args([]), {})

    def test_invalid_extractor_form(self):
        with self.assertRaises(ValueError) as caught:
            M.parse_extractor_args(["invalid"])
        self.assertEqual(str(caught.exception), "--extractor-args needs IE:ARGS form, got: 'invalid'")

    @unittest.skipUnless(yt_dlp, "yt_dlp is not installed")
    def test_impersonation(self):
        from yt_dlp.networking.impersonate import ImpersonateTarget
        self.assertEqual(M.build_opts(self.args(impersonate="chrome"))["impersonate"], ImpersonateTarget.from_str("chrome"))

    def test_docker_probe_and_container_marker(self):
        self.assertFalse(M.in_container())
        os.environ["MEDIA_DL_IN_CONTAINER"] = "0"
        self.assertFalse(M.in_container())
        os.environ["MEDIA_DL_IN_CONTAINER"] = "1"
        self.assertTrue(M.in_container())
        self.assertTrue(M.docker_usable())
        self.codes(info=1)
        self.assertFalse(M.docker_usable())
        (self.bin / "docker").unlink()
        self.assertFalse(M.docker_usable())
        self.assertEqual(self.commands(), [["docker", "info"], ["docker", "info"]])

    def test_image_present_missing_and_forced(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            M.ensure_image()
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(self.commands(), [["docker", "image", "inspect", M.IMAGE]])
        self.log.unlink()
        self.codes(**{"image inspect": 1})
        with contextlib.redirect_stderr(stderr):
            M.ensure_image()
            M.ensure_image(force=True)
        self.assertEqual(self.commands(), [
            ["docker", "image", "inspect", M.IMAGE],
            ["docker", "build", "-t", M.IMAGE, str(M.HERE)],
            ["docker", "build", "-t", M.IMAGE, "--no-cache", "--pull", str(M.HERE)],
        ])
        self.assertEqual(stderr.getvalue(), f"media-dl: building {M.IMAGE} (latest yt-dlp)…\n" * 2)

    def test_image_build_failure(self):
        self.codes(**{"build -t": 23})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(subprocess.CalledProcessError) as caught:
            M.ensure_image(force=True)
        self.assertEqual(caught.exception.returncode, 23)
        self.assertEqual(caught.exception.cmd, ["docker", "build", "-t", M.IMAGE, "--no-cache", "--pull", str(M.HERE)])

    def expected_run(self, argv, out, cache, cookies=None):
        mounts = ["-v", f"{out}:{out}", "-v", f"{M.HERE}:/app:ro", "-v", f"{cache}:/cache"]
        overrides = ["-o", str(out)]
        if cookies:
            mounts += ["-v", f"{cookies}:{cookies}:ro"]
            overrides += ["--cookies", str(cookies)]
        return ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
                "-e", "MEDIA_DL_IN_CONTAINER=1", "-e", "HOME=/cache", *mounts,
                "-w", str(out), M.IMAGE, *argv, *overrides]

    def test_docker_cli_mounts_and_exit(self):
        cookies = self.base / "cookies with spaces.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n")
        argv = ["https://example.invalid/a", "https://example.invalid/b", "-o", "output with spaces", "--cookies", cookies.name, "--video"]
        self.codes(**{"run --rm": 7})
        self.assertEqual(self.invoke(*argv), (7, "", ""))
        out = self.base / "output with spaces"
        cache = self.base / "var/cache/media-dl"
        self.assertEqual(self.commands(), [["docker", "info"], ["docker", "image", "inspect", M.IMAGE], self.expected_run(argv, out, cache, cookies)])
        self.assertTrue(out.is_dir())
        self.assertEqual(list(out.iterdir()), [])
        self.assertTrue(cache.is_dir())

    def test_docker_default_output_and_cache_fallback(self):
        del os.environ["ST_VAR"]
        argv = ["url", "--playlist", "--subs"]
        self.assertEqual(self.invoke(*argv), (0, "", ""))
        cache = self.base / ".media-dl-cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual(self.commands(), [["docker", "info"], ["docker", "image", "inspect", M.IMAGE], self.expected_run(argv, self.base, cache)])

    def test_update_image_dispatch(self):
        argv = ["url", "--update-image", "-o", str(self.out)]
        code, stdout, stderr = self.invoke(*argv)
        self.assertEqual((code, stdout), (0, ""))
        self.assertEqual(stderr, f"media-dl: building {M.IMAGE} (latest yt-dlp)…\n")
        self.assertEqual(self.commands(), [["docker", "info"], ["docker", "build", "-t", M.IMAGE, "--no-cache", "--pull", str(M.HERE)], self.expected_run(argv, self.out, self.base / "var/cache/media-dl")])

    def test_missing_package_and_native_dispatch(self):
        message = "yt-dlp not installed and no Docker runtime available.\nInstall Docker (media-dl uses it by default) or run: uv pip install yt-dlp\n"
        for flags, marker, daemon, expected_commands, warning in [
            (["--no-docker"], "", 0, [["docker", "info"]], ""),
            (["--no-docker"], "", 1, [["docker", "info"]], "media-dl: docker requested but no usable daemon found.\n"),
            (["--cookies-from-browser", "firefox"], "", 0, [], ""),
            ([], "1", 0, [], ""),
            ([], "", 1, [["docker", "info"]], ""),
            (["--update-image"], "", 1, [["docker", "info"], ["docker", "info"]], "media-dl: docker requested but no usable daemon found.\n"),
        ]:
            with self.subTest(flags=flags, marker=marker, daemon=daemon):
                if self.log.exists():
                    self.log.unlink()
                os.environ["MEDIA_DL_IN_CONTAINER"] = marker
                self.codes(info=daemon)
                with patch.dict(sys.modules, {"yt_dlp": None}):
                    self.assertEqual(self.invoke("url", *flags), (1, "", warning + message))
                self.assertEqual(self.commands(), expected_commands)
                self.assertFalse(self.out.exists())

    @unittest.skipUnless(yt_dlp, "yt_dlp is not installed")
    def test_missing_ffmpeg(self):
        (self.bin / "ffmpeg").unlink()
        self.assertEqual(self.invoke("url", "--no-docker", "-o", str(self.out)), (1, "", "ffmpeg not found. Install it (e.g. `sudo apt install ffmpeg`).\n"))
        self.assertEqual(self.commands(), [["docker", "info"]])
        self.assertFalse(self.out.exists())

    def test_usage_errors_and_python_help(self):
        for argv, message in [([], "the following arguments are required: urls"),
                (["url", "--bogus"], "unrecognized arguments: --bogus"),
                (["url", "-n", "bad"], "argument -n/--max-videos: invalid int value: 'bad'"),
                (["url", "--max-height", "bad"], "argument --max-height: invalid int value: 'bad'")]:
            with self.subTest(argv=argv):
                code, stdout, stderr = self.invoke(*argv)
                self.assertEqual((code, stdout), (2, ""))
                self.assertTrue(stderr.startswith("usage: media-dl "))
                self.assertEqual(stderr.splitlines()[-1], "media-dl: error: " + message)
        code, stdout, stderr = self.invoke("--help")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("--subs-only", stdout)
        self.assertEqual(self.commands(), [])

    def test_python_script_entry(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["media-dl", "--help"]), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                runpy.run_path(str(HERE / "main.py"), run_name="__main__")
        self.assertEqual(caught.exception.code, 0)
        self.assertTrue(stdout.getvalue().startswith("usage: main.py "))
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(self.commands(), [])

    def test_launcher_help_and_error(self):
        env = dict(os.environ, PATH=str(self.bin) + ":/usr/bin:/bin")
        lines = (HERE / "main.py").read_text().split("# MANPAGE >>>\n", 1)[1].split("# MANPAGE <<<", 1)[0].splitlines()
        expected = "\n".join(line[2:] if line.startswith("# ") else line[1:] for line in lines) + "\n"
        for flag in ("-h", "--help"):
            result = subprocess.run([str(ROOT / "bin/media-dl"), flag], env=env, text=True, capture_output=True, check=False)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, ""))
        result = subprocess.run([str(ROOT / "bin/media-dl"), "url", "--bogus"], env=env, text=True, capture_output=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertEqual(result.stderr.splitlines()[-1], "main.py: error: unrecognized arguments: --bogus")
        self.assertEqual(self.commands(), [])

    @contextlib.contextmanager
    def transport(self):
        from yt_dlp.networking import Response
        from yt_dlp.networking.exceptions import HTTPError
        requests = []
        payload = b"offline test media bytes\n"
        origin = "https://media.invalid"

        def urlopen(ydl, request):
            url = request if isinstance(request, str) else request.url
            self.assertTrue(url.startswith(origin + "/"), url)
            path = url[len(origin):]
            requests.append(path)
            content, mime = payload, "video/mp4"
            if path.endswith(".html"):
                stem = Path(path).stem
                content = (f'<html><head><title>{stem}</title></head><body>'
                           f'<video controls><source src="/{stem}.mp4" type="video/mp4" height="720">'
                           '<track kind="subtitles" srclang="en" src="/captions.vtt">'
                           '</video></body></html>').encode()
                mime = "text/html"
            elif path.endswith(".vtt"):
                content, mime = b"WEBVTT\n\n00:00.000 --> 00:01.000\nOffline caption\n", "text/vtt"
            response = Response(io.BytesIO(content), url, {
                "Content-Type": mime, "Content-Length": str(len(content)),
            }, status=404 if path == "/missing.mp4" else 200)
            if response.status == 404:
                raise HTTPError(response)
            return response

        with patch.object(yt_dlp.YoutubeDL, "urlopen", urlopen):
            yield origin, requests, payload

    @unittest.skipUnless(yt_dlp, "yt_dlp is not installed")
    def test_native_video_download_multiple_urls_and_cache_removal(self):
        cache = self.base / "cache/yt-dlp"
        cache.mkdir(parents=True)
        (cache / "stale.json").write_text("{}")
        with self.transport() as (url, requests, payload):
            code, stdout, stderr = self.invoke(url + "/clip.html", url + "/other.html", "--no-docker", "--video", "--rm-cache-dir", "--remote-components", "", "-o", str(self.out))
        self.assertEqual(code, 0, stderr)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, {"clip (1) [clip-1].mp4": payload, "other (1) [other-1].mp4": payload})
        self.assertFalse(cache.exists())
        self.assertEqual(requests, ["/clip.html", "/clip.mp4", "/other.html", "/other.mp4"])
        self.assertIn("Removing cache dir", stdout)
        self.assertEqual(self.commands(), [["docker", "info"]])

    @unittest.skipUnless(yt_dlp, "yt_dlp is not installed")
    def test_native_audio_extraction(self):
        self.fake("ffprobe")
        with self.transport() as (url, requests, payload):
            code, stdout, stderr = self.invoke(url + "/clip.mp4", "--no-docker", "-b", "128k", "--remote-components", "", "-o", str(self.out))
        self.assertEqual(code, 0, stderr)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, {"clip [clip].mp3": b"fake encoded mp3"})
        self.assertEqual(requests, ["/clip.mp4", "/clip.mp4"])
        source = str(self.out / "clip [clip].mp4")
        target = str(self.out / "clip [clip].mp3")
        self.assertEqual(self.commands(), [
            ["docker", "info"], ["ffprobe", "-bsfs"], ["ffmpeg", "-bsfs"],
            ["ffprobe", "-show_streams", "file:" + source],
            ["ffmpeg", "-y", "-loglevel", "repeat+info", "-i", "file:" + source,
             "-vn", "-acodec", "libmp3lame", "-b:a", "128.0k", "-movflags", "+faststart", "file:" + target],
        ])

    @unittest.skipUnless(yt_dlp, "yt_dlp is not installed")
    def test_native_subs_only_implies_subs_and_skips_media(self):
        with self.transport() as (url, requests, payload):
            code, stdout, stderr = self.invoke(url + "/clip.html", "--no-docker", "--subs-only", "--remote-components", "", "-o", str(self.out))
        self.assertEqual(code, 0, stderr)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()}, {
            "clip (1) [clip-1].en.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nOffline caption\n"})
        self.assertEqual(requests, ["/clip.html", "/captions.vtt"])
        self.assertIn("Downloading subtitles: en", stdout)

    @unittest.skipUnless(yt_dlp, "yt_dlp is not installed")
    def test_native_download_error_exit(self):
        with self.transport() as (url, requests, payload):
            code, stdout, stderr = self.invoke(url + "/missing.mp4", "--no-docker", "--remote-components", "", "-o", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("HTTP Error 404: Not Found", stderr)
        self.assertEqual(requests, ["/missing.mp4"])
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(MediaDLTests)
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    failed = len(result.failures) + len(result.errors) + len(result.skipped)
    print(f"{result.testsRun - failed}/{result.testsRun} passed")
    sys.exit(0 if result.wasSuccessful() else 1)
