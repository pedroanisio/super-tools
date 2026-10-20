#!/usr/bin/env python3
"""Tests for confluence-export against a local fake Confluence Cloud API (no network, no credentials).
Run: python3 -m unittest test_confluence_export"""
import base64, http.server, io, json, os, shutil, stat, sys, tempfile, threading, unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import main as cx

EMAIL = "bot@example.com"
TOKEN = "ATATT_test_SECRET_do_not_leak"
AUTH = "Basic " + base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode()
PNG = b"\x89PNG fake attachment bytes"


def page(pid, title, space_id, version=1, parent=None):
    return {"id": pid, "status": "current", "title": title, "spaceId": space_id, "parentId": parent,
            "version": {"number": version}, "body": {"storage": {"value": f"<p>{title}</p>", "representation": "storage"}}}


class State:
    """What the fake server serves and what it saw."""

    def __init__(self):
        self.calls = []            # (path, query dict, Authorization header or None, Host header)
        self.page10_version = 1
        self.fail = {}             # path -> list of status codes to return before succeeding
        self.retry_after = None
        self.self_loop = False
        self.reject_as_404 = False  # Confluence Cloud answers unaccepted credentials with 404, not 401

    def lists(self, port):
        spaces_p1 = {"results": [{"id": "1", "key": "ENG", "name": "Engineering", "type": "global", "status": "current"}],
                     "_links": {"next": "/wiki/api/v2/spaces?cursor=c2&limit=250", "base": f"http://127.0.0.1:{port}/wiki"}}
        spaces_p2 = {"results": [{"id": "2", "key": "OPS", "name": "Operations", "type": "global", "status": "current"}],
                     "_links": {}}
        return {
            "/wiki/api/v2/spaces/1/pages": [page("10", "Home", "1", self.page10_version), page("11", "Child", "1", 1, "10")],
            "/wiki/api/v2/spaces/1/blogposts": [page("20", "News", "1")],
            "/wiki/api/v2/pages/10/attachments": [{"id": "att100", "title": "../diagram (v2).png", "mediaType": "image/png",
                                                   "fileSize": len(PNG), "pageId": "10",
                                                   "downloadLink": "/download/attachments/10/diagram.png?version=1"}],
            "/wiki/api/v2/pages/10/labels": [{"id": "l1", "name": "runbook", "prefix": "global"}],
            "/wiki/api/v2/pages/10/footer-comments": [{"id": "500", "body": {"storage": {"value": "<p>ok?</p>"}}}],
            "/wiki/api/v2/footer-comments/500/children": [{"id": "501", "body": {"storage": {"value": "<p>yes</p>"}}}],
            "/wiki/api/v2/pages/10/inline-comments": [{"id": "600", "body": {"storage": {"value": "<p>typo</p>"}}}],
        }, spaces_p1, spaces_p2


def make_handler(state):
    class Fake(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", headers=None):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            port = self.server.server_address[1]
            state.calls.append((u.path, q, self.headers.get("Authorization"), self.headers.get("Host")))
            pending = state.fail.get(u.path)
            if pending:
                code = pending.pop(0)
                hdrs = {"Retry-After": state.retry_after} if state.retry_after else {}
                return self._send(code, {"message": "busy"}, headers=hdrs)
            if u.path == "/media/abc":
                return self._send(200, PNG, "image/png")
            if u.path.startswith("/wiki/download/attachments/"):
                if self.headers.get("Authorization") != AUTH:
                    return self._send(401, {"message": "no auth"})
                return self._send(302, b"", headers={"Location": f"http://localhost:{port}/media/abc"})
            if self.headers.get("Authorization") != AUTH:
                if state.reject_as_404:
                    return self._send(404, {"errors": [{"status": 404, "code": "NOT_FOUND"}]})
                return self._send(401, {"message": "Unauthorized"})
            lists, sp1, sp2 = state.lists(port)
            if u.path == "/wiki/api/v2/spaces":
                if state.self_loop:
                    return self._send(200, {"results": [], "_links": {"next": "/wiki/api/v2/spaces?cursor=same"}})
                if "keys" in q:
                    wanted = set(q["keys"][0].split(","))
                    res = [s for s in sp1["results"] + sp2["results"] if s["key"] in wanted]
                    return self._send(200, {"results": res, "_links": {}})
                return self._send(200, sp2 if q.get("cursor") == ["c2"] else sp1)
            if u.path in lists:
                return self._send(200, {"results": lists[u.path], "_links": {}})
            known_child = any(u.path.endswith(s) for s in
                              ("/pages", "/blogposts", "/attachments", "/labels", "/footer-comments",
                               "/inline-comments", "/children"))
            if known_child:
                return self._send(200, {"results": [], "_links": {}})
            return self._send(404, {"message": "not found"})
    return Fake


class Base(unittest.TestCase):
    def setUp(self):
        self.state = State()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.mkdtemp()
        self.out = Path(self.tmp) / "export"
        self.sleeps = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp)

    def site(self):
        return f"http://127.0.0.1:{self.port}"

    def run_cli(self, *args, env=None):
        env = {"ATLASSIAN_EMAIL": EMAIL, "ATLASSIAN_API_TOKEN": TOKEN} if env is None else env
        argv = ["--site", self.site() + "/wiki/spaces", "--out", str(self.out), *args]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = cx.main(argv, sleep=self.sleeps.append)
        return code, out.getvalue(), err.getvalue()

    def jl(self, *parts):
        return json.loads(self.out.joinpath(*parts).read_text())

    def all_output_bytes(self):
        return b"".join(p.read_bytes() for p in self.out.rglob("*") if p.is_file())


class FullExport(Base):
    def test_exports_every_space_page_blogpost_comment_label_and_attachment(self):
        code, stdout, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), str(self.out))
        self.assertEqual([s["key"] for s in self.jl("spaces.json")], ["ENG", "OPS"])
        self.assertEqual(self.jl("ENG", "space.json")["name"], "Engineering")
        self.assertTrue(self.out.joinpath("OPS", "space.json").is_file())

        home = self.jl("ENG", "pages", "10.json")
        self.assertEqual(home["content"]["title"], "Home")
        self.assertEqual(home["content"]["body"]["storage"]["value"], "<p>Home</p>")
        self.assertEqual([lbl["name"] for lbl in home["labels"]], ["runbook"])
        self.assertEqual(home["footerComments"][0]["id"], "500")
        self.assertEqual([r["id"] for r in home["footerComments"][0]["replies"]], ["501"])
        self.assertEqual(home["inlineComments"][0]["id"], "600")
        self.assertTrue(home["export"]["complete"])
        self.assertEqual(self.jl("ENG", "pages", "11.json")["content"]["parentId"], "10")
        self.assertEqual(self.jl("ENG", "blogposts", "20.json")["content"]["title"], "News")

        att = home["attachments"][0]
        self.assertEqual(att["localFile"], "attachments/att100-diagram_v2_.png")
        self.assertEqual(self.out.joinpath("ENG", att["localFile"]).read_bytes(), PNG)

        m = self.jl("manifest.json")
        self.assertEqual(m["counts"], {"spaces": 2, "pages": 2, "blogposts": 1, "comments": 3, "labels": 1,
                                       "attachments": 1, "attachmentBytes": len(PNG), "unchanged": 0})
        self.assertEqual(m["errors"], [])
        self.assertEqual(m["site"], self.site())

    def test_requests_bodies_in_storage_format_and_current_plus_archived_status(self):
        self.run_cli()
        q = next(q for p, q, *_ in self.state.calls if p == "/wiki/api/v2/spaces/1/pages")
        self.assertEqual(q["body-format"], ["storage"])
        self.assertEqual(q["status"], ["current", "archived"])
        self.assertEqual(q["limit"], ["250"])

    def test_token_is_never_written_and_files_are_private(self):
        self.run_cli()
        self.assertNotIn(TOKEN.encode(), self.all_output_bytes())
        for p in [self.out, *self.out.rglob("*")]:
            mode = stat.S_IMODE(p.stat().st_mode)
            self.assertEqual(mode, 0o700 if p.is_dir() else 0o600, p)

    def test_credentials_are_not_forwarded_to_another_host_on_redirect(self):
        self.run_cli()
        media = [c for c in self.state.calls if c[0] == "/media/abc"]
        self.assertEqual(len(media), 1)
        self.assertIsNone(media[0][2])
        self.assertTrue(media[0][3].startswith("localhost"))

    def test_space_filter_uses_keys(self):
        code, _, _ = self.run_cli("--space", "OPS")
        self.assertEqual(code, 0)
        self.assertEqual([s["key"] for s in self.jl("spaces.json")], ["OPS"])
        self.assertFalse(self.out.joinpath("ENG").exists())

    def test_unknown_space_is_reported_as_an_error(self):
        code, _, err = self.run_cli("--space", "OPS", "--space", "NOPE")
        self.assertEqual(code, 1)
        self.assertIn("NOPE", json.dumps(self.jl("manifest.json")["errors"]))
        self.assertIn("1 error", err)

    def test_skip_flags_avoid_the_child_endpoints(self):
        self.run_cli("--no-attachments", "--no-comments", "--no-labels")
        paths = {c[0] for c in self.state.calls}
        self.assertFalse(any(p.endswith(("/attachments", "/labels", "-comments", "/children")) for p in paths))
        home = self.jl("ENG", "pages", "10.json")
        self.assertNotIn("attachments", home)
        self.assertTrue(home["export"]["complete"])

    def test_metadata_only_keeps_attachment_records_without_downloading(self):
        self.run_cli("--no-download")
        self.assertFalse(any(c[0].startswith("/wiki/download") for c in self.state.calls))
        att = self.jl("ENG", "pages", "10.json")["attachments"][0]
        self.assertNotIn("localFile", att)
        self.assertEqual(att["id"], "att100")

    def test_max_items_caps_each_listing(self):
        self.run_cli("--max-items", "1")
        self.assertTrue(self.out.joinpath("ENG", "pages", "10.json").exists())
        self.assertFalse(self.out.joinpath("ENG", "pages", "11.json").exists())

    def test_atlas_doc_format_is_passed_through(self):
        self.run_cli("--body-format", "atlas_doc_format", "--status", "current")
        q = next(q for p, q, *_ in self.state.calls if p == "/wiki/api/v2/spaces/1/pages")
        self.assertEqual(q["body-format"], ["atlas_doc_format"])
        self.assertEqual(q["status"], ["current"])


class Resume(Base):
    def test_unchanged_items_are_not_fetched_again_and_changed_ones_are(self):
        self.run_cli()
        first = len(self.state.calls)
        self.state.calls.clear()
        code, _, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertLess(len(self.state.calls), first)
        self.assertFalse(any("/pages/10/" in c[0] or c[0].startswith("/wiki/download") for c in self.state.calls))
        self.assertEqual(self.jl("manifest.json")["counts"]["unchanged"], 3)

        self.state.page10_version = 2
        self.state.calls.clear()
        self.run_cli()
        self.assertTrue(any(c[0] == "/wiki/api/v2/pages/10/labels" for c in self.state.calls))
        self.assertEqual(self.jl("ENG", "pages", "10.json")["content"]["version"]["number"], 2)
        # the attachment on disk already has the right size, so it is not downloaded again
        self.assertFalse(any(c[0].startswith("/wiki/download") for c in self.state.calls))

    def test_incomplete_items_are_retried_on_the_next_run(self):
        self.state.fail["/wiki/api/v2/pages/10/labels"] = [404]
        code, _, _ = self.run_cli()
        self.assertEqual(code, 1)
        self.assertFalse(self.jl("ENG", "pages", "10.json")["export"]["complete"])
        self.state.calls.clear()
        code, _, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertTrue(self.jl("ENG", "pages", "10.json")["export"]["complete"])


class Failures(Base):
    def test_429_waits_for_retry_after_then_succeeds(self):
        self.state.fail["/wiki/api/v2/spaces"] = [429]
        self.state.retry_after = "7"
        code, _, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, [7.0])

    def test_5xx_backs_off_and_gives_up_after_the_attempt_limit(self):
        self.state.fail["/wiki/api/v2/spaces/1/blogposts"] = [503] * 20
        code, _, _ = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.sleeps), cx.MAX_ATTEMPTS - 1)
        self.assertTrue(all(s <= cx.MAX_WAIT for s in self.sleeps))
        errs = self.jl("manifest.json")["errors"]
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["status"], 503)
        self.assertTrue(self.out.joinpath("ENG", "pages", "10.json").exists())

    def test_retry_after_is_capped(self):
        self.state.fail["/wiki/api/v2/spaces"] = [429]
        self.state.retry_after = "99999"
        self.run_cli()
        self.assertEqual(self.sleeps, [cx.MAX_WAIT])

    def test_bad_credentials_stop_with_exit_3_and_no_token_in_messages(self):
        code, _, err = self.run_cli(env={"ATLASSIAN_EMAIL": EMAIL, "ATLASSIAN_API_TOKEN": "wrong"})
        self.assertEqual(code, 3)
        self.assertIn("401", err)
        self.assertNotIn("wrong", err)

    def test_env_file_fills_values_the_environment_does_not_set(self):
        f = Path(self.tmp) / ".env"
        f.write_text(f"ATLASSIAN_EMAIL=someone-else@example.com\nATLASSIAN_API_TOKEN={TOKEN}\n")
        code, _, _ = self.run_cli("--env-file", str(f), "--space", "OPS", env={"ATLASSIAN_EMAIL": EMAIL})
        self.assertEqual(code, 0)

    def test_unreadable_env_file_exit_3(self):
        code, _, err = self.run_cli("--env-file", str(Path(self.tmp) / "missing.env"))
        self.assertEqual(code, 3)
        self.assertIn("--env-file", err)

    def test_bad_status_and_max_items_exit_2(self):
        for args in (("--status", "current,draft"), ("--max-items", "0")):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.run_cli(*args)
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.state.calls, [])
        self.assertFalse(self.out.exists())

    def test_space_listing_404_points_at_the_credentials(self):
        self.state.reject_as_404 = True
        code, _, err = self.run_cli(env={"ATLASSIAN_EMAIL": EMAIL, "ATLASSIAN_API_TOKEN": "wrong"})
        self.assertEqual(code, 3)
        self.assertIn("ATLASSIAN_API_TOKEN", err)
        self.assertIn("404", err)

    def test_missing_credentials_exit_3(self):
        code, _, err = self.run_cli(env={})
        self.assertEqual(code, 3)
        self.assertIn("ATLASSIAN_API_TOKEN", err)

    def test_cursor_that_repeats_is_an_error_not_a_loop(self):
        self.state.self_loop = True
        code, _, err = self.run_cli()
        self.assertEqual(code, 3)
        self.assertIn("cursor", err)

    def test_malformed_listing_is_rejected(self):
        client = cx.Client(self.site(), EMAIL, TOKEN, sleep=self.sleeps.append)
        with mock.patch.object(client, "get_json", return_value={"results": "nope"}):
            with self.assertRaises(cx.ProtocolError):
                list(client.paginate("/wiki/api/v2/spaces", {}))
        with mock.patch.object(client, "get_json", return_value=["not", "an", "object"]):
            with self.assertRaises(cx.ProtocolError):
                list(client.paginate("/wiki/api/v2/spaces", {}))

    def test_non_json_body_is_a_protocol_error(self):
        client = cx.Client(self.site(), EMAIL, TOKEN, sleep=self.sleeps.append)
        with mock.patch.object(client, "_retrying", return_value=b"<html>login</html>"):
            with self.assertRaises(cx.ProtocolError):
                client.get_json("/wiki/api/v2/spaces")

    def test_network_errors_are_retried(self):
        client = cx.Client("http://127.0.0.1:9", EMAIL, TOKEN, sleep=self.sleeps.append, timeout=1)
        with self.assertRaises(cx.HttpError) as ctx:
            client.get_json("/wiki/api/v2/spaces")
        self.assertIsNone(ctx.exception.status)
        self.assertEqual(len(self.sleeps), cx.MAX_ATTEMPTS - 1)


class UsageErrors(unittest.TestCase):
    def test_usage_errors_exit_two_without_io(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "unused"
            for args in (["--unknown"], ["--out"], ["--body-format", "wrong"],
                         ["--max-items", "bad"], ["--max-items", "0"],
                         ["--status", "current,draft"], ["--site", "bad-url"]):
                with self.subTest(args=args), mock.patch.object(cx, "load_env_file") as env_file, \
                        mock.patch.object(cx, "Client") as client, \
                        mock.patch.object(cx, "Exporter") as exporter, \
                        mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        cx.main(["--out", str(destination), *args])
                    self.assertEqual(raised.exception.code, 2)
                    client.assert_not_called()
                    exporter.assert_not_called()
                    env_file.assert_not_called()
                    self.assertFalse(destination.exists())


class Units(unittest.TestCase):
    def test_site_normalisation(self):
        self.assertEqual(cx.normalise_site("https://gingapay.atlassian.net/wiki/spaces"), "https://gingapay.atlassian.net")
        self.assertEqual(cx.normalise_site("https://gingapay.atlassian.net/"), "https://gingapay.atlassian.net")
        self.assertEqual(cx.normalise_site("https://api.atlassian.com/ex/confluence/abc/wiki/api/v2"),
                         "https://api.atlassian.com/ex/confluence/abc")
        for bad in ("gingapay.atlassian.net", "ftp://x", ""):
            with self.assertRaises(cx.ConfigError):
                cx.normalise_site(bad)

    def test_safe_name(self):
        self.assertEqual(cx.safe_name("../../etc/passwd"), "etc_passwd")
        self.assertEqual(cx.safe_name("..."), "file")
        self.assertEqual(cx.safe_name("relatório final.pdf"), "relat_rio_final.pdf")
        self.assertLessEqual(len(cx.safe_name("a" * 500)), 120)

    def test_env_file_parsing(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / ".env"
            f.write_text("# comment\nexport ATLASSIAN_EMAIL=file@example.com\nATLASSIAN_API_TOKEN='tok'\nJUNK\n\n")
            self.assertEqual(cx.load_env_file(f),
                             {"ATLASSIAN_EMAIL": "file@example.com", "ATLASSIAN_API_TOKEN": "tok"})

    def test_missing_site_is_a_config_error(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"ATLASSIAN_EMAIL": EMAIL, "ATLASSIAN_API_TOKEN": TOKEN}, clear=True), \
                redirect_stderr(err):
            self.assertEqual(cx.main(["--out", "x"]), 3)
        self.assertIn("--site", err.getvalue())


if __name__ == "__main__":
    unittest.main()
