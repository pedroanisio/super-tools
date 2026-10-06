#!/usr/bin/env python3
"""Tests for elevenlabs_kit against a local fake API (no network, no key, no characters spent).
Run: python3 -m unittest test_elevenlabs_kit"""
import base64, http.server, json, os, shutil, sys, tempfile, threading, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import elevenlabs_kit as xk

KEY = "sk_test_SECRET_do_not_leak"


def rb(path):
    with open(path, "rb") as f:
        return f.read()


def jload(path):
    with open(path) as f:
        return json.load(f)


def write(path, data):
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


def jdump(obj, path):
    write(path, json.dumps(obj))


class Fake(http.server.BaseHTTPRequestHandler):
    calls = []
    sub = {"tier": "creator", "status": "active", "character_count": 100, "character_limit": 1000,
           "next_character_count_reset_unix": 1793929865}

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self):
        if self.headers.get("xi-api-key") != KEY:
            self._send(401, {"detail": "bad key"})
            return False
        return True

    def do_GET(self):
        Fake.calls.append(("GET", self.path, None))
        if not self._auth():
            return
        p = self.path.split("?")[0]
        if p == "/v1/user/subscription":
            self._send(200, Fake.sub)
        elif p.startswith("/v1/voices/"):
            vid = p.rsplit("/", 1)[1]
            if vid == "lib1":
                self._send(200, {"name": "Lib Voice", "category": "professional",
                                 "sharing": {"public_owner_id": "own1", "notice_period": 90, "disable_at_unix": None}})
            else:
                self._send(200, {"name": "Premade", "category": "premade"})
        elif p == "/v1/models":
            self._send(200, [{"model_id": "eleven_v4", "can_do_text_to_speech": True, "languages": [{"language_id": "pt"}]}])
        elif p == "/v1/shared-voices":
            self._send(200, {"voices": [{"voice_id": "lib1", "public_owner_id": "own1", "notice_period": 90, "locale": "pt-BR"}]})
        else:
            self._send(404, {"detail": "no"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        body = json.loads(raw) if self.headers.get("Content-Type", "").startswith("application/json") else raw
        Fake.calls.append(("POST", self.path, body))
        if not self._auth():
            return
        p = self.path.split("?")[0]
        if p.startswith("/v1/text-to-speech/") and p.endswith("/with-timestamps"):
            audio = b"ID3fake-ts:" + body["text"].encode()
            self._send(200, {"audio_base64": base64.b64encode(audio).decode(),
                             "alignment": {"characters": list(body["text"]), "character_start_times_seconds": [0.0] * len(body["text"]),
                                           "character_end_times_seconds": [0.1] * len(body["text"])}},
                       headers={"request-id": f"req-{len(Fake.calls)}"})
        elif p.startswith("/v1/text-to-speech/"):
            self._send(200, b"ID3fake:" + body["text"].encode(), "audio/mpeg", {"request-id": f"req-{len(Fake.calls)}"})
        elif p == "/v1/sound-generation":
            self._send(200, b"ID3sfx", "audio/mpeg", {"request-id": "sfx-1"})
        elif p == "/v1/music":
            self._send(200, b"ID3music", "audio/mpeg", {"request-id": "mus-1"})
        elif p == "/v1/speech-to-text":
            self._send(200, {"text": "ninguém foi eleito", "words": []})
        elif p == "/v1/pronunciation-dictionaries/add-from-rules":
            self._send(200, {"id": "dict1", "version_id": "v1"})
        else:
            self._send(404, {"detail": "no"})


class Kit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        Fake.calls.clear()
        Fake.sub = dict(Fake.sub, character_count=100, status="active")
        self.dir = tempfile.mkdtemp(prefix="xi-")
        self.c = xk.Client(KEY, base=self.base)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def all_text(self):
        out = []
        for root, _, files in os.walk(self.dir):
            for f in files:
                out.append(rb(os.path.join(root, f)).decode(errors="replace"))
        return "\n".join(out)

    def test_tts_writes_audio_and_a_provenance_record_without_the_key(self):
        out = os.path.join(self.dir, "s01.mp3")
        r = xk.tts(self.c, "pre1", "Ninguém foi eleito.", out, language="pt", log=lambda *_: None)
        self.assertEqual(rb(out), "ID3fake:Ninguém foi eleito.".encode())
        p = jload(out + ".provenance.json")
        self.assertEqual(p["model"], "eleven_v4")
        self.assertEqual(p["plan"], "creator")
        self.assertEqual(p["voice_source"], "premade")
        self.assertEqual(p["characters"], len("Ninguém foi eleito."))
        self.assertTrue(p["request_id"].startswith("req-"))
        self.assertEqual(p["output"]["sha256"], r["output"]["sha256"])
        self.assertEqual(p["licence"]["status"], "commercial-paid-plan")
        self.assertNotIn(KEY, self.all_text())
        self.assertNotIn(KEY, repr(self.c))

    def test_an_identical_request_is_not_sent_twice(self):
        out = os.path.join(self.dir, "s.mp3")
        xk.tts(self.c, "pre1", "Olá.", out, log=lambda *_: None)
        posts = [c for c in Fake.calls if c[0] == "POST"]
        xk.tts(self.c, "pre1", "Olá.", out, log=lambda *_: None)
        self.assertEqual(len([c for c in Fake.calls if c[0] == "POST"]), len(posts))
        xk.tts(self.c, "pre1", "Olá.", out, force=True, log=lambda *_: None)
        self.assertEqual(len([c for c in Fake.calls if c[0] == "POST"]), len(posts) + 1)

    def test_a_changed_file_is_regenerated(self):
        out = os.path.join(self.dir, "s.mp3")
        xk.tts(self.c, "pre1", "Olá.", out, log=lambda *_: None)
        write(out, b"tampered")
        n = len(Fake.calls)
        xk.tts(self.c, "pre1", "Olá.", out, log=lambda *_: None)
        self.assertGreater(len(Fake.calls), n)

    def test_budget_and_subscription_guards(self):
        out = os.path.join(self.dir, "s.mp3")
        with self.assertRaises(xk.KitError):
            xk.tts(self.c, "pre1", "x" * 50, out, max_chars=10, log=lambda *_: None)
        Fake.sub = dict(Fake.sub, character_count=995)
        with self.assertRaises(xk.KitError):
            xk.tts(self.c, "pre1", "x" * 50, out, log=lambda *_: None)
        Fake.sub = dict(Fake.sub, character_count=0, status="past_due")
        with self.assertRaises(xk.KitError):
            xk.tts(self.c, "pre1", "x", out, log=lambda *_: None)
        self.assertFalse(os.path.exists(out))

    def test_library_voice_terms_go_into_the_record(self):
        out = os.path.join(self.dir, "s.mp3")
        xk.tts(self.c, "lib1", "Olá.", out, log=lambda *_: None)
        p = jload(out + ".provenance.json")
        self.assertEqual(p["voice"]["library"]["notice_period"], 90)
        self.assertEqual(p["voice"]["library"]["public_owner_id"], "own1")
        self.assertEqual(p["voice_source"], "library")

    def test_timestamps_write_an_alignment_file(self):
        out = os.path.join(self.dir, "s.mp3")
        xk.tts(self.c, "pre1", "Oi.", out, timestamps=True, log=lambda *_: None)
        self.assertEqual(rb(out), b"ID3fake-ts:Oi.")
        al = jload(os.path.join(self.dir, "s.alignment.json"))
        self.assertEqual(al["alignment"]["characters"], list("Oi."))

    def test_timestamps_into_a_missing_directory(self):
        out = os.path.join(self.dir, "new", "deeper", "s.mp3")
        xk.tts(self.c, "pre1", "Oi.", out, timestamps=True, log=lambda *_: None)
        self.assertEqual(rb(out), b"ID3fake-ts:Oi.")
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "new", "deeper", "s.alignment.json")))

    def test_scenes_carry_neighbour_text_and_previous_request_ids(self):
        sc = os.path.join(self.dir, "scenes.json")
        jdump([{"id": "a", "text": "Um."}, {"id": "b", "text": "Dois."}, {"id": "c", "text": "Três."}], sc)
        recs = xk.tts_scenes(self.c, sc, "pre1", os.path.join(self.dir, "out"), log=lambda *_: None)
        self.assertEqual([r["id"] for r in recs], ["a", "b", "c"])
        posts = [b for m, p, b in Fake.calls if m == "POST" and "/text-to-speech/" in p]
        self.assertNotIn("previous_text", posts[0])
        self.assertEqual(posts[1]["previous_text"], "Um.")
        self.assertEqual(posts[1]["next_text"], "Três.")
        self.assertEqual(len(posts[2]["previous_request_ids"]), 2)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "out", "scenes.provenance.json")))

    def test_sfx_music_stt_and_dictionary(self):
        r = xk.sfx(self.c, "door slam", os.path.join(self.dir, "d.mp3"), duration=2, log=lambda *_: None)
        self.assertEqual(r["kind"], "sound-effect")
        r = xk.music(self.c, "calm piano", os.path.join(self.dir, "m.mp3"), length_ms=10000, instrumental=True, log=lambda *_: None)
        self.assertEqual(r["request"]["body"]["force_instrumental"], True)
        wav = os.path.join(self.dir, "a.wav"); write(wav, b"RIFFfake")
        j = xk.stt(self.c, wav, os.path.join(self.dir, "a.json"), language="pt")
        self.assertEqual(j["text"], "ninguém foi eleito")
        rules = os.path.join(self.dir, "r.json")
        jdump([{"type": "alias", "string_to_replace": "TSE", "alias": "tê ésse é"}], rules)
        self.assertEqual(xk.dict_create(self.c, "pt", rules)["id"], "dict1")
        jdump([{"type": "nonsense"}], rules)
        with self.assertRaises(xk.KitError):
            xk.dict_create(self.c, "pt", rules)

    def test_key_resolution_from_env_file(self):
        f = os.path.join(self.dir, ".env")
        write(f, "OTHER=1\nELEVENLABS_API_KEY='abc123'\n")
        old = os.environ.pop("ELEVENLABS_API_KEY", None)
        try:
            self.assertEqual(xk.api_key(f), "abc123")
            with self.assertRaises(xk.KitError):
                xk.api_key(os.path.join(self.dir, "missing.env"))
        finally:
            if old is not None:
                os.environ["ELEVENLABS_API_KEY"] = old

    def test_a_wrong_key_is_an_error_not_a_crash(self):
        with self.assertRaises(xk.KitError):
            xk.subscription(xk.Client("wrong", base=self.base))


if __name__ == "__main__":
    unittest.main()
