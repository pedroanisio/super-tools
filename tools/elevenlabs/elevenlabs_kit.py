#!/usr/bin/env python3
"""elevenlabs_kit - the ElevenLabs API for the channel: speech, sound effects, music, transcription, voices.

    elevenlabs account                                  plan, characters used and left, reset date
    elevenlabs models [--language pt]                   models and the languages they speak
    elevenlabs voices [--search TEXT]                   the voices in this account
    elevenlabs library [--language pt] [--locale pt-BR] [--gender ...] [--use-case narrative_story] [--search TEXT]
                                                the shared Voice Library, with notice periods
    elevenlabs voice VOICE_ID                           one voice, with its sharing terms (disable_at_unix)
    elevenlabs add-library-voice PUBLIC_OWNER_ID VOICE_ID --name NAME --yes
                                                copy a Library voice into the account (changes the account)
    elevenlabs tts --voice ID (--text T | --file F) --out OUT.mp3 [--model eleven_v4] [--language pt] [--timestamps]
           [--stability S] [--similarity S] [--style S] [--speed S] [--seed N] [--previous-text T] [--next-text T]
           [--dict ID[:VERSION]] [--normalization auto|on|off] [--format mp3_44100_192] [--max-chars N]
    elevenlabs tts-scenes SCENES.json --voice ID --out-dir DIR [--model ...] [--timestamps]
                                                one call per scene, chained for continuity
    elevenlabs sfx --text T --out OUT.mp3 [--duration S] [--loop] [--prompt-influence P]
    elevenlabs music --prompt T --out OUT.mp3 [--length-ms N] [--instrumental] [--seed N]
    elevenlabs dict-create --name NAME --rules RULES.json   a pronunciation dictionary (alias or phoneme rules)
    elevenlabs stt FILE --out OUT.json [--language pt] [--granularity word]   transcription (Scribe), for QA
    elevenlabs history [--page-size N]                  recent generations

Every generation writes OUT plus OUT.provenance.json: tool, plan, model, voice (and its Library terms), the request
without the key, character count, request id, the output's sha256 and the terms that applied. That record is what the
publishing gate (B-RIGHTS-2) needs. A generation whose request is identical to an existing provenance record with a
matching output hash is not sent again (the characters are a monthly budget); pass --force to regenerate.

The key is read from ELEVENLABS_API_KEY, or from the KEY=VALUE file named by PALS_ENV_FILE
(default ~/.config/pals-notes/.env). It is never printed, logged or written to a record.

Before sending scripts, turn off "Data use" (training on inputs) in the ElevenLabs account; generate only while the
paid subscription is active (the commercial licence covers output generated during it). Rules:
pals-notes-channel/production/SOUND-AND-NARRATION.md, "Narration in Brazilian Portuguese", ElevenLabs.

Standard library only. Network calls are light; they are fine on the WSL.
"""
import argparse, base64, hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timezone

API = os.environ.get("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/")
DEFAULT_MODEL = "eleven_v4"
DEFAULT_FORMAT = "mp3_44100_192"           # 192 kbit/s MP3 needs Creator or above; 44.1 kHz WAV/PCM needs Pro
TERMS = {
    "terms_url": "https://elevenlabs.io/terms-of-use",
    "use_policy_url": "https://elevenlabs.io/use-policy",
    "library_terms_url": "https://elevenlabs.io/vla",
    "read": "2026-10-06 (non-EEA ToS 2026-03-31; Prohibited Use Policy 2026-08-17; VLA 2026-03-06)",
}
SECRET_KEYS = {"xi-api-key", "api_key", "key", "authorization"}


class KitError(Exception):
    pass


# ----------------------------------------------------------------------------------------------------- key and HTTP

def api_key(env_file=None):
    k = os.environ.get("ELEVENLABS_API_KEY")
    if k:
        return k.strip()
    path = os.path.expanduser(env_file or os.environ.get("PALS_ENV_FILE", "~/.config/pals-notes/.env"))
    if os.path.isfile(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("ELEVENLABS_API_KEY="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    raise KitError("no ElevenLabs key: set ELEVENLABS_API_KEY or add it to ~/.config/pals-notes/.env")


class Client:
    def __init__(self, key, base=None, timeout=300):
        self._key = key
        self.base = (base or API).rstrip("/")
        self.timeout = timeout

    def __repr__(self):
        return f"Client(base={self.base!r})"          # never show the key

    def request(self, method, path, query=None, body=None, files=None, accept="application/json"):
        url = self.base + path
        q = {k: v for k, v in (query or {}).items() if v is not None}
        if q:
            url += "?" + urllib.parse.urlencode(q, doseq=True)
        headers = {"xi-api-key": self._key, "Accept": accept}
        data = None
        if files is not None:
            boundary = uuid.uuid4().hex
            data = multipart(boundary, body or {}, files)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise KitError(f"{method} {path}: HTTP {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise KitError(f"{method} {path}: {e.reason}") from None

    def get_json(self, path, query=None):
        return json.loads(self.request("GET", path, query)[2])

    def post_json(self, path, body, query=None):
        return json.loads(self.request("POST", path, query, body)[2])

    def post_audio(self, path, body, query=None):
        st, headers, data = self.request("POST", path, query, body, accept="audio/mpeg")
        return data, {k.lower(): v for k, v in headers.items()}


def multipart(boundary, fields, files):
    out = []
    for k, v in fields.items():
        if v is None:
            continue
        out.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    for k, (name, content) in files.items():
        out.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{name}\"\r\n"
                   "Content-Type: application/octet-stream\r\n\r\n".encode() + content + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out)


# ------------------------------------------------------------------------------------------------------- utilities

def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def scrub(d):
    """A copy of a request with anything secret removed (defence in depth: the key is never put in a body)."""
    if isinstance(d, dict):
        return {k: scrub(v) for k, v in d.items() if k.lower() not in SECRET_KEYS}
    if isinstance(d, list):
        return [scrub(v) for v in d]
    return d


def request_fingerprint(kind, path, query, body):
    return sha256_bytes(json.dumps({"kind": kind, "path": path, "query": query, "body": scrub(body)}, sort_keys=True).encode())


def cached(out, fingerprint):
    """True when OUT exists, its provenance names this exact request and the file still has the recorded hash."""
    prov = out + ".provenance.json"
    if not (os.path.isfile(out) and os.path.isfile(prov)):
        return False
    with open(prov) as f:
        p = json.load(f)
    with open(out, "rb") as f:
        return p.get("request_fingerprint") == fingerprint and p.get("output", {}).get("sha256") == sha256_bytes(f.read())


def write_output(out, data, record):
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "wb") as f:
        f.write(data)
    record["output"] = {"file": os.path.basename(out), "bytes": len(data), "sha256": sha256_bytes(data)}
    with open(out + ".provenance.json", "w") as f:
        json.dump(record, f, indent=1, ensure_ascii=False)
        f.write("\n")
    return record


# ------------------------------------------------------------------------------------------------- account, voices

def subscription(c):
    return c.get_json("/v1/user/subscription")


def characters_left(sub):
    return max(0, int(sub.get("character_limit") or 0) - int(sub.get("character_count") or 0))


def budget_check(c, n_chars, max_chars):
    if max_chars is not None and n_chars > max_chars:
        raise KitError(f"{n_chars} characters exceed --max-chars {max_chars}; raise it deliberately if this is intended")
    sub = subscription(c)
    left = characters_left(sub)
    if n_chars > left:
        raise KitError(f"{n_chars} characters needed but only {left} left this period (tier {sub.get('tier')})")
    if sub.get("status") not in (None, "active", "trialing"):
        raise KitError(f"subscription status is {sub.get('status')!r}: the commercial licence covers output generated "
                       "only while a paid subscription is active")
    return sub


def voice_info(c, voice_id):
    v = c.get_json(f"/v1/voices/{voice_id}")
    sharing = v.get("sharing") or {}
    return {
        "voice_id": voice_id, "name": v.get("name"), "category": v.get("category"),
        "library": {k: sharing.get(k) for k in ("public_owner_id", "original_voice_id", "notice_period", "disable_at_unix",
                                                "status", "free_users_allowed", "live_moderation_enabled") if k in sharing} or None,
        "labels": v.get("labels"),
    }


def voice_source(info):
    # Library terms first: a voice copied from the Voice Library also has category "professional" or "cloned".
    if (info.get("library") or {}).get("public_owner_id"):
        return "library"
    cat = (info.get("category") or "").lower()
    if cat == "premade":
        return "premade"
    if cat in ("cloned", "professional"):
        return "clone"
    return cat or "unknown"


# ------------------------------------------------------------------------------------------------------ generation

def tts(c, voice, text, out, model=DEFAULT_MODEL, fmt=DEFAULT_FORMAT, language=None, settings=None, seed=None,
        previous_text=None, next_text=None, previous_request_ids=None, dicts=None, normalization=None,
        timestamps=False, max_chars=5000, force=False, log=print):
    body = {"text": text, "model_id": model}
    if language:
        body["language_code"] = language
    if settings:
        body["voice_settings"] = settings
    if seed is not None:
        body["seed"] = seed
    if previous_text:
        body["previous_text"] = previous_text
    if next_text:
        body["next_text"] = next_text
    if previous_request_ids:
        body["previous_request_ids"] = previous_request_ids[-3:]      # the API reads at most three
    if dicts:
        body["pronunciation_dictionary_locators"] = dicts
    if normalization:
        body["apply_text_normalization"] = normalization
    path = f"/v1/text-to-speech/{voice}" + ("/with-timestamps" if timestamps else "")
    query = {"output_format": fmt}
    fp = request_fingerprint("tts", path, query, body)
    if not force and cached(out, fp):
        log(f"unchanged, not sent again: {out}")
        with open(out + ".provenance.json") as f:
            return json.load(f)
    sub = budget_check(c, len(text), max_chars)
    info = voice_info(c, voice)
    if timestamps:
        st, headers, raw = c.request("POST", path, query, body)
        headers = {k.lower(): v for k, v in headers.items()}
        j = json.loads(raw)
        data = base64.b64decode(j["audio_base64"])
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(os.path.splitext(out)[0] + ".alignment.json", "w") as f:
            json.dump({"alignment": j.get("alignment"), "normalized_alignment": j.get("normalized_alignment")}, f, ensure_ascii=False)
    else:
        data, headers = c.post_audio(path, body, query)
    record = {
        "tool": "elevenlabs", "kind": "tts", "generated_utc": now(), "plan": sub.get("tier"),
        "subscription_status": sub.get("status"), "model": model, "voice": info, "voice_source": voice_source(info),
        "request": {"path": path, "query": query, "body": scrub(body)}, "characters": len(text),
        "request_id": headers.get("request-id") or headers.get("x-request-id"), "request_fingerprint": fp,
        "licence": {"status": "commercial-paid-plan" if sub.get("tier") not in (None, "free") else "free-tier-attribution-required",
                    **TERMS, "notes": "Commercial licence covers output generated while a paid subscription is active; "
                                       "not a Beta service. Training opt-out ('Data use') is an account setting: confirm it."},
    }
    write_output(out, data, record)
    log(f"wrote {out} ({len(data)} bytes, {len(text)} characters)")
    return record


def tts_scenes(c, scenes_file, voice, out_dir, model=DEFAULT_MODEL, fmt=DEFAULT_FORMAT, language=None, settings=None,
               seed=None, timestamps=False, max_chars=20000, force=False, log=print):
    """SCENES.json: [{"id": "s01", "text": "..."}, ...]. One call per scene; each call gets the neighbours' text and the
    request ids of the scenes before it, so the prosody carries across cuts."""
    with open(scenes_file) as f:
        scenes = json.load(f)
    total = sum(len(s["text"]) for s in scenes)
    if max_chars is not None and total > max_chars:
        raise KitError(f"{total} characters in all scenes exceed --max-chars {max_chars}")
    ids, records = [], []
    for i, s in enumerate(scenes):
        out = os.path.join(out_dir, f"{s['id']}.mp3")
        r = tts(c, voice, s["text"], out, model, fmt, language, settings, seed,
                previous_text=scenes[i - 1]["text"] if i else None,
                next_text=scenes[i + 1]["text"] if i + 1 < len(scenes) else None,
                previous_request_ids=[x for x in ids if x], timestamps=timestamps, max_chars=None, force=force, log=log)
        ids.append(r.get("request_id"))
        records.append({"id": s["id"], "file": os.path.basename(out), "sha256": r["output"]["sha256"], "request_id": r.get("request_id")})
    with open(os.path.join(out_dir, "scenes.provenance.json"), "w") as f:
        json.dump({"tool": "elevenlabs", "kind": "tts-scenes", "voice": voice, "model": model, "scenes": records}, f, indent=1)
    return records


def sfx(c, text, out, duration=None, loop=False, prompt_influence=None, fmt=DEFAULT_FORMAT, force=False, log=print):
    body = {"text": text}
    if duration is not None:
        body["duration_seconds"] = duration
    if loop:
        body["loop"] = True
    if prompt_influence is not None:
        body["prompt_influence"] = prompt_influence
    path, query = "/v1/sound-generation", {"output_format": fmt}
    fp = request_fingerprint("sfx", path, query, body)
    if not force and cached(out, fp):
        log(f"unchanged, not sent again: {out}")
        with open(out + ".provenance.json") as f:
            return json.load(f)
    sub = subscription(c)
    data, headers = c.post_audio(path, body, query)
    record = {"tool": "elevenlabs", "kind": "sound-effect", "generated_utc": now(), "plan": sub.get("tier"),
              "request": {"path": path, "query": query, "body": body}, "request_fingerprint": fp,
              "request_id": headers.get("request-id"), "licence": {"status": "commercial-paid-plan", **TERMS}}
    write_output(out, data, record)
    log(f"wrote {out} ({len(data)} bytes)")
    return record


def music(c, prompt, out, length_ms=None, instrumental=False, seed=None, fmt=DEFAULT_FORMAT, force=False, log=print):
    body = {"prompt": prompt}
    if length_ms is not None:
        body["music_length_ms"] = length_ms
    if instrumental:
        body["force_instrumental"] = True
    if seed is not None:
        body["seed"] = seed
    path, query = "/v1/music", {"output_format": fmt}
    fp = request_fingerprint("music", path, query, body)
    if not force and cached(out, fp):
        log(f"unchanged, not sent again: {out}")
        with open(out + ".provenance.json") as f:
            return json.load(f)
    sub = subscription(c)
    data, headers = c.post_audio(path, body, query)
    record = {"tool": "elevenlabs", "kind": "music", "generated_utc": now(), "plan": sub.get("tier"),
              "request": {"path": path, "query": query, "body": body}, "request_fingerprint": fp,
              "request_id": headers.get("request-id"),
              "licence": {"status": "commercial-paid-plan", **TERMS,
                          "notes": "Channel films use their own generated score (S2 2.1); check the music terms before use."}}
    write_output(out, data, record)
    log(f"wrote {out} ({len(data)} bytes)")
    return record


def stt(c, path, out, model="scribe_v1", language=None, granularity="word"):
    with open(path, "rb") as f:
        content = f.read()
    fields = {"model_id": model, "language_code": language, "timestamps_granularity": granularity}
    st, h, raw = c.request("POST", "/v1/speech-to-text", body=fields, files={"file": (os.path.basename(path), content)})
    j = json.loads(raw)
    with open(out, "w") as f:
        json.dump(j, f, indent=1, ensure_ascii=False)
    return j


def dict_create(c, name, rules_file):
    """RULES.json: [{"type": "alias", "string_to_replace": "TSE", "alias": "tê ésse é"},
                    {"type": "phoneme", "string_to_replace": "júdici", "phoneme": "ˈʒu.d͡ʒi.si", "alphabet": "ipa"}]"""
    with open(rules_file) as f:
        rules = json.load(f)
    for r in rules:
        if r.get("type") not in ("alias", "phoneme") or "string_to_replace" not in r:
            raise KitError(f"bad rule: {r}")
    return c.post_json("/v1/pronunciation-dictionaries/add-from-rules", {"name": name, "rules": rules})


# ------------------------------------------------------------------------------------------------------------- CLI

def settings_from(a):
    s = {k: v for k, v in (("stability", a.stability), ("similarity_boost", a.similarity), ("style", a.style),
                           ("speed", a.speed)) if v is not None}
    return s or None


def dicts_from(values):
    out = []
    for v in values or []:
        i, _, ver = v.partition(":")
        d = {"pronunciation_dictionary_id": i}
        if ver:
            d["version_id"] = ver
        out.append(d)
    return out or None


def main(argv=None):
    ap = argparse.ArgumentParser(prog="elevenlabs", description="ElevenLabs API for the channel (see the module docstring).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("account")
    m = sub.add_parser("models"); m.add_argument("--language")
    v = sub.add_parser("voices"); v.add_argument("--search")
    lb = sub.add_parser("library")
    for k in ("language", "locale", "gender", "age", "accent", "use-case", "search", "category"):
        lb.add_argument("--" + k)
    lb.add_argument("--page-size", type=int, default=30); lb.add_argument("--json", action="store_true")
    vo = sub.add_parser("voice"); vo.add_argument("voice_id")
    ad = sub.add_parser("add-library-voice"); ad.add_argument("public_owner_id"); ad.add_argument("voice_id")
    ad.add_argument("--name", required=True); ad.add_argument("--yes", action="store_true")
    for name in ("tts", "tts-scenes"):
        t = sub.add_parser(name)
        if name == "tts":
            g = t.add_mutually_exclusive_group(required=True); g.add_argument("--text"); g.add_argument("--file")
            t.add_argument("--out", required=True); t.add_argument("--previous-text"); t.add_argument("--next-text")
            t.add_argument("--max-chars", type=int, default=5000)
        else:
            t.add_argument("scenes"); t.add_argument("--out-dir", required=True); t.add_argument("--max-chars", type=int, default=20000)
        t.add_argument("--voice", required=True); t.add_argument("--model", default=DEFAULT_MODEL)
        t.add_argument("--format", default=DEFAULT_FORMAT); t.add_argument("--language")
        for k in ("stability", "similarity", "style", "speed"):
            t.add_argument("--" + k, type=float)
        t.add_argument("--seed", type=int); t.add_argument("--dict", action="append")
        t.add_argument("--normalization", choices=["auto", "on", "off"]); t.add_argument("--timestamps", action="store_true")
        t.add_argument("--force", action="store_true")
    s = sub.add_parser("sfx"); s.add_argument("--text", required=True); s.add_argument("--out", required=True)
    s.add_argument("--duration", type=float); s.add_argument("--loop", action="store_true"); s.add_argument("--prompt-influence", type=float)
    s.add_argument("--force", action="store_true")
    mu = sub.add_parser("music"); mu.add_argument("--prompt", required=True); mu.add_argument("--out", required=True)
    mu.add_argument("--length-ms", type=int); mu.add_argument("--instrumental", action="store_true"); mu.add_argument("--seed", type=int)
    mu.add_argument("--force", action="store_true")
    dc = sub.add_parser("dict-create"); dc.add_argument("--name", required=True); dc.add_argument("--rules", required=True)
    st = sub.add_parser("stt"); st.add_argument("file"); st.add_argument("--out", required=True)
    st.add_argument("--language"); st.add_argument("--granularity", default="word", choices=["none", "word", "character"])
    hi = sub.add_parser("history"); hi.add_argument("--page-size", type=int, default=20)
    a = ap.parse_args(argv)
    try:
        c = Client(api_key())
        if a.cmd == "account":
            s_ = subscription(c)
            reset = s_.get("next_character_count_reset_unix")
            print(f"tier {s_.get('tier')} ({s_.get('status')}), {s_.get('character_count')} of {s_.get('character_limit')} "
                  f"characters used, {characters_left(s_)} left; resets "
                  f"{datetime.fromtimestamp(reset, timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if reset else '?'}; "
                  f"IVC {s_.get('can_use_instant_voice_cloning')}, PVC {s_.get('can_use_professional_voice_cloning')}")
        elif a.cmd == "models":
            for mdl in c.get_json("/v1/models"):
                langs = [l.get("language_id") for l in mdl.get("languages", [])]
                if a.language and not any((l or "").startswith(a.language) for l in langs):
                    continue
                print(f"{mdl.get('model_id'):28} tts={mdl.get('can_do_text_to_speech')}  {', '.join(l for l in langs if l)[:120]}")
        elif a.cmd == "voices":
            j = c.get_json("/v2/voices", {"search": a.search, "page_size": 100})
            for vv in j.get("voices", []):
                print(f"{vv.get('voice_id')}  {vv.get('category', ''):12} {vv.get('name')}")
        elif a.cmd == "library":
            q = {"language": a.language, "locale": a.locale, "gender": a.gender, "age": a.age, "accent": a.accent,
                 "use_cases": a.use_case, "search": a.search, "category": a.category, "page_size": a.page_size}
            j = c.get_json("/v1/shared-voices", q)
            if a.json:
                print(json.dumps(j.get("voices", []), indent=1, ensure_ascii=False))
            for vv in j.get("voices", []):
                print(f"{vv.get('voice_id')}  owner {vv.get('public_owner_id')}  notice {vv.get('notice_period')} d  "
                      f"{vv.get('language')}/{vv.get('locale')} {vv.get('accent')} {vv.get('gender')} {vv.get('age')}  "
                      f"{vv.get('name')}  preview {vv.get('preview_url')}")
        elif a.cmd == "voice":
            print(json.dumps(voice_info(c, a.voice_id), indent=1, ensure_ascii=False))
        elif a.cmd == "add-library-voice":
            if not a.yes:
                raise KitError("this adds a voice to the account and uses a voice slot: repeat with --yes")
            print(json.dumps(c.post_json(f"/v1/voices/add/{a.public_owner_id}/{a.voice_id}", {"new_name": a.name})))
        elif a.cmd == "tts":
            text = a.text if a.text is not None else open(a.file).read().strip()
            tts(c, a.voice, text, a.out, a.model, a.format, a.language, settings_from(a), a.seed, a.previous_text,
                a.next_text, None, dicts_from(a.dict), a.normalization, a.timestamps, a.max_chars, a.force)
        elif a.cmd == "tts-scenes":
            tts_scenes(c, a.scenes, a.voice, a.out_dir, a.model, a.format, a.language, settings_from(a), a.seed,
                       a.timestamps, a.max_chars, a.force)
        elif a.cmd == "sfx":
            sfx(c, a.text, a.out, a.duration, a.loop, a.prompt_influence, force=a.force)
        elif a.cmd == "music":
            music(c, a.prompt, a.out, a.length_ms, a.instrumental, a.seed, force=a.force)
        elif a.cmd == "dict-create":
            print(json.dumps(dict_create(c, a.name, a.rules), indent=1))
        elif a.cmd == "stt":
            j = stt(c, a.file, a.out, language=a.language, granularity=a.granularity)
            print((j.get("text") or "")[:500])
        elif a.cmd == "history":
            for h in c.get_json("/v1/history", {"page_size": a.page_size}).get("history", []):
                print(f"{h.get('history_item_id')}  {h.get('date_unix')}  {h.get('model_id')}  {h.get('voice_name')}  "
                      f"{h.get('character_count_change_to', '')}  {(h.get('text') or '')[:60]!r}")
    except KitError as e:
        print(f"elevenlabs: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
