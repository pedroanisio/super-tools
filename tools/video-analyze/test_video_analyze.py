#!/usr/bin/env python3
"""Self-test for video-analyze — run: python3 test_video_analyze.py

Offline. Pure logic is tested directly; the measurement pipeline runs end to
end on a six-second clip synthesised with ffmpeg (skipped if ffmpeg is absent);
the model stage runs against a fake client, so no key and no network are used.

The tool's dependencies live in its own venv, so when they are not importable
this script re-runs itself under tools/video-analyze/.venv, or skips.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
try:
    import numpy as np
    import PIL  # noqa: F401
    import anthropic  # noqa: F401
except ImportError:
    venv_py = HERE / ".venv" / "bin" / "python"
    # Compare prefixes, not resolved interpreters: two venvs can share one base python.
    if venv_py.is_file() and Path(sys.prefix) != HERE / ".venv" \
            and not os.environ.get("VA_TEST_REEXEC"):
        os.environ["VA_TEST_REEXEC"] = "1"
        os.execv(str(venv_py), [str(venv_py), str(Path(__file__).resolve())])
    print("SKIP video-analyze self-test: numpy/Pillow/anthropic not installed "
          "(uv pip install -r requirements.txt into tools/video-analyze/.venv)")
    print("\n0/0 passed")
    sys.exit(0)

import contextlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
from types import SimpleNamespace  # noqa: E402

sys.path.insert(0, str(HERE))

import main as M  # noqa: E402
from va import llm, media, report, rubric, speech, synthesis, text as textlib  # noqa: E402

OK: list[tuple[str, bool]] = []


def check(name: str, cond: object) -> None:
    OK.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


# ── shots from scene scores ──────────────────────────────────────────
times = np.arange(0, 10, 0.1)
scores = np.full(len(times), 0.001, dtype=np.float32)
scores[30], scores[31], scores[70] = 0.8, 0.9, 0.5        # cut at 3.0s (3.1 is too close), cut at 7.0s
scores[40:50] = 0.05                                      # ten moderate frames: a gradual transition
shots, gradual = media.shots_from_scores(times, scores, 10.0, threshold=0.30)
check("shots: hard cuts split the timeline", [s["start"] for s in shots] == [0.0, 3.0, 7.0])
check("shots: a cut within min_len of the last is ignored", len(shots) == 3)
check("shots: durations sum to the runtime", abs(sum(s["duration"] for s in shots) - 10.0) < 1e-6)
check("shots: gradual transition is flagged, not cut", len(gradual) == 1 and 3.9 < gradual[0]["start"] < 4.1)
check("shots: no cuts gives one shot",
      len(media.shots_from_scores(times, np.zeros(len(times)), 10.0)[0]) == 1)

plan = media.plan_frames([{"id": 1, "start": 0, "duration": 2}, {"id": 2, "start": 2, "duration": 12}], 5, 99)
check("plan_frames: one still per short shot, several in a long one",
      [f["shot"] for f in plan] == [1, 2, 2, 2] and plan[0]["t"] == 1.0 and plan[0]["id"] == "F001")
check("plan_frames: cap thins evenly", len(media.plan_frames(
    [{"id": i, "start": i, "duration": 1} for i in range(50)], 5, 10)) == 10)

# ── transcript parsing and speech metrics ────────────────────────────
with tempfile.TemporaryDirectory() as _td:
    srt = Path(_td) / "t.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello there <i>world</i>.\n\n"
                   "2\n00:00:05,500 --> 00:00:07,500\nSecond line here.\nStill second.\n", encoding="utf-8")
    tr = speech.load_transcript(srt)
    check("load_transcript: srt cues, tags stripped, lines joined",
          [s["text"] for s in tr["segments"]] == ["Hello there world.", "Second line here. Still second."]
          and tr["segments"][1]["start"] == 5.5)
    vtt = Path(_td) / "t.vtt"
    vtt.write_text("WEBVTT\n\n00:01.000 --> 00:02.000\nShort form cue\n", encoding="utf-8")
    check("load_transcript: vtt short timestamps", speech.load_transcript(vtt)["segments"][0]["end"] == 2.0)
    empty = Path(_td) / "e.srt"
    empty.write_text("nothing here", encoding="utf-8")
    try:
        speech.load_transcript(empty)
        check("load_transcript: file without cues raises", False)
    except ValueError:
        check("load_transcript: file without cues raises", True)

words = [{"start": i * 0.4, "end": i * 0.4 + 0.3, "word": f"w{i}", "p": 0.9 if i else 0.2} for i in range(10)]
words.append({"start": 6.0, "end": 6.3, "word": "late", "p": 0.95})
sm = speech.metrics({"segments": [{"start": 0.0, "end": 6.3, "text": " ".join(w["word"] for w in words) + ".",
                                   "words": words}]}, 60.0)
check("speech.metrics: words per minute over speech time", sm["words"] == 11 and sm["words_per_minute"] == round(11 / 6.3 * 60, 1))
check("speech.metrics: long pause found", sm["pauses_over_0_5s"] == 1 and len(sm["pauses_over_1_5s"]) == 1)
check("speech.metrics: low-confidence words listed", sm["low_confidence_words"][0]["word"] == "w0")
promo = speech.promo_candidates({"segments": [
    {"start": 0.0, "end": 5.0, "text": "The sun is a star."},
    {"start": 60.0, "end": 66.0, "text": "This episode was made possible by Acme."},
    {"start": 66.0, "end": 72.0, "text": "Use code SUN for 20% off."},
    {"start": 300.0, "end": 305.0, "text": "Subscribe for the next video."}]})
check("promo_candidates: adjacent sponsor lines merge; CTA is separate; content is untouched",
      [(c["kind"], c["start"], c["end"]) for c in promo] == [("sponsor_or_ad", 60.0, 72.0), ("call_to_action", 300.0, 305.0)])
check("promo_candidates: no transcript gives none", speech.promo_candidates(None) == [])
check("clock formats h:m:s", speech.clock(3725.34) == "01:02:05.3")

# ── screenplay text coverage ─────────────────────────────────────────
with tempfile.TemporaryDirectory() as _td:
    xml = Path(_td) / "s.scene.xml"
    xml.write_text('<scene><say text="The crab walks alone across the sand"/>'
                   '<caption>A radio signal from far away</caption><x id="a1"/>'
                   '<note>This line never made it into the film</note></scene>', encoding="utf-8")
    lines = textlib.script_lines(xml)
    check("script_lines: text nodes and attributes, short tokens dropped", len(lines) == 3)
    cov = textlib.script_coverage(lines, "the crab walks alone across the sand today", "A radio signal from far away")
    by = {r["line"][:8]: r for r in cov["rows"]}
    check("script_coverage: spoken line matched", by["The crab"]["status"] == "matched" and by["The crab"]["where"] == "speech")
    check("script_coverage: on-screen line matched", by["A radio "]["where"] == "on-screen")
    check("script_coverage: absent line reported missing", by["This lin"]["status"] == "missing" and cov["missing"] == 1)

# ── rubric rules on a synthetic analysis ─────────────────────────────
A = {
    "probe": {"duration_s": 60.0, "av_start_offset_ms": 80.0,
              "video": {"width": 854, "height": 480, "fps": 15.0, "nominal_fps": 15.0,
                        "variable_frame_rate": False, "bits_per_pixel": 0.01, "codec": "h264",
                        "field_order": "progressive", "aspect_ratio": 1.779},
              "audio": {"sample_rate": 48000}},
    "audio": {"integrated_lufs": -24.0, "true_peak_dbtp": 0.2, "loudness_range_lu": 5.0,
              "silences": [{"start": 20.0, "end": 24.0, "duration": 4.0}],
              "voice": {"speech_over_bed_db": 6.0, "bed_level_db": -30.0, "f0_spread_semitones": 3.0}},
    "speech": {"words_per_minute": 210.0, "first_word_s": 8.0, "wpm_by_30s": [{"start": 0, "wpm": 220}]},
    "transcript": {"segments": []}, "text": {}, "frames": [], "black": [], "freezes": [], "quality": {},
    "shots": [{"id": i + 1, "start": i * 15.0, "duration": 15.0, "motion": m} for i, m in enumerate((0.001, 0.02, 0.03, 0.04))],
}
F = rubric.local_findings(A)
claims = " | ".join(f["claim"] for f in F)
check("rubric: low resolution is major", any(f["severity"] == "major" and "below HD" in f["claim"] for f in F))
check("rubric: quiet audio and clipping are major", "far below" in claims and "clipping" in claims)
check("rubric: fast speech, stream offset, low bitrate flagged", "is fast" in claims and "80 ms" in claims and "bits per pixel" in claims)
check("rubric: every finding has basis and confidence", all(f["basis"] and f["confidence"] for f in F))
S = {s["id"]: s for s in rubric.local_scores(A, F)}
check("rubric: local scores only for measurable dimensions",
      S["narrative"]["score"] is None and S["visual_style"]["score"] is None and S["sound"]["score"] is not None)
check("rubric: deductions applied and floored", S["sound"]["score"] == 2.5 and 1.0 <= S["technical_quality"]["score"] < 5)
check("rubric: text unscored when OCR did not run", S["text_graphics"]["score"] is None)
H = rubric.drop_off_hypotheses(A)
check("rubric: hypotheses for slow open, silence, static shot, fast speech",
      len(H) == 4 and all(h["confidence"] == "low" for h in H))
check("platform_fit: 16:9", rubric.platform_fit(A["probe"])["shape"] == "16:9 landscape")

# ── model layer against a fake client ────────────────────────────────
check("image_tokens follows the 28 px patch rule", llm.image_tokens(1000, 1000) == 1296 and llm.image_tokens(1024, 576) == 37 * 21)


def closed(schema) -> bool:
    if isinstance(schema, dict):
        if schema.get("type") == "object" and (schema.get("additionalProperties") is not False
                                               or set(schema["required"]) != set(schema["properties"])):
            return False
        return all(closed(v) for v in schema.values())
    return all(closed(v) for v in schema) if isinstance(schema, list) else True


check("schemas: every object is closed with all properties required",
      closed(llm.SYNTH_SCHEMA))

NUMBER_WORDS = {5: "five", 6: "six", 12: "twelve"}
check("prompt: the caps the prompt states are the caps the code checks",
      f"at most {NUMBER_WORDS[synthesis.MAX_FINDINGS_PER_DIMENSION]} findings per dimension" in llm.SYSTEM
      and f"at most {NUMBER_WORDS[synthesis.MAX_SCENES]} scenes with up to "
          f"{NUMBER_WORDS[synthesis.MAX_BEATS]} beats each" in llm.SYSTEM
      and "(each beat written as `mm:ss \u2014 what happens`)" in llm.SYSTEM
      and f"at most {NUMBER_WORDS[synthesis.MAX_CLOSING]} entries in each closing list" in llm.SYSTEM
      and f"one note of under {synthesis.NOTE_WORDS_UNDER} words per still" in llm.SYSTEM
      and "Keep each evidence string to one sentence" in llm.SYSTEM
      and "what works, what does not, techniques worth reusing, and improvements" in llm.SYSTEM
      and len(synthesis.CLOSING_LISTS) == 4)

SYNTH = {"summary": "A test.", "premise": "Bars and tone.",
         "frame_notes": [{"frame_id": "F001", "note": "colour bars"},
                         {"frame_id": "F002", "note": "tone card"}],
         "scenes": [{"start_s": 0.0, "end_s": 3.0, "kind": "content", "title": "Open", "purpose": "Sets up.", "beats": ["00:01 — bars appear"]},
                    {"start_s": 3.0, "end_s": 6.0, "kind": "sponsor_or_ad", "title": "Sponsor read", "purpose": "Ad.", "beats": []}],
         "scores": [{"dimension": d, "score": 0 if d == "sound" else 3, "rationale": "why", "confidence": "low"}
                    for d in rubric.DIMENSION_IDS],
         "findings": [{"dimension": "visual_style", "severity": "info", "claim": "c", "evidence": "e",
                       "when": "00:01, F001", "basis": "direct_frames", "confidence": "low"}],
         "references": [{"reference": "SMPTE bars", "kind": "inferred", "evidence": "look"}],
         "retention_hypotheses": [{"t_s": 2.0, "hypothesis": "static"}],
         "screenplay_comparison": {"available": False, "omissions": [], "inconsistencies": [], "execution_gaps": []},
         "strengths": ["s"], "weaknesses": ["w"],
         "reusable_techniques": [{"technique": "t", "where": "0s", "how_to_reuse": "h"}],
         "improvements": [{"priority": 1, "change": "c", "why": "y"}],
         "not_assessable": ["music: not heard"]}


class FakeClient:
    """Stands in for anthropic.Anthropic: records requests, returns canned structured output."""

    def __init__(self, beta_error=None, stop_reason="end_turn", image_input=True, texts=None, replies=None):
        self.sent: list[dict] = []
        # `replies`: one list of text blocks per request, in order (overrides `texts`).
        self.replies = list(replies) if replies else None
        self.beta_error, self.stop_reason, self.image_input = beta_error, stop_reason, image_input
        # The text blocks of the reply; by default one block holding SYNTH.
        self.texts = [json.dumps(SYNTH)] if texts is None else texts
        self.messages = SimpleNamespace(stream=lambda **kw: self._stream(kw, beta=False))
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: self._stream(kw, beta=True)))
        self.models = SimpleNamespace(retrieve=lambda model: SimpleNamespace(
            id=model, max_input_tokens=1_000_000, max_tokens=128_000,
            capabilities={"image_input": {"supported": self.image_input},
                          "structured_outputs": {"supported": True},
                          "thinking": {"types": {"adaptive": {"supported": True}}},
                          "effort": {"supported": True, "medium": {"supported": True}}}))

    def _message(self, kw):
        texts = self.replies.pop(0) if self.replies else self.texts
        return SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking="")]
            + [SimpleNamespace(type="text", text=t) for t in texts],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=500, cache_creation_input_tokens=0,
                                  cache_read_input_tokens=0),
            stop_reason=self.stop_reason, model=kw["model"], _request_id="req_test")

    def _stream(self, kw, beta):
        if beta and self.beta_error:
            raise self.beta_error
        self.sent.append({"beta": beta, **kw})
        msg = self._message(kw)

        @contextlib.contextmanager
        def cm():
            yield SimpleNamespace(get_final_message=lambda: msg)
        return cm()


class FakeBatches:
    """Message Batches stand-in: `ready_after` retrieve calls report 'in_progress' first."""

    def __init__(self, client, ready_after=0):
        self.client, self.ready_after, self.created, self.polls = client, ready_after, [], 0

    def create(self, requests):
        self.created.append(requests)
        return SimpleNamespace(id="msgbatch_test")

    def retrieve(self, batch_id):
        self.polls += 1
        return SimpleNamespace(processing_status="ended" if self.polls > self.ready_after else "in_progress")

    def results(self, batch_id):
        params = self.created[-1][0]["params"] if self.created else {"model": "claude-opus-5-5"}
        return [SimpleNamespace(custom_id="analysis", result=SimpleNamespace(
            type="succeeded", message=self.client._message(params)))]


os.environ.pop("ANTROPIC_API_KEY", None)
try:
    llm.Analyst(llm.Config())
    check("Analyst: missing key raises LLMUnavailable", False)
except llm.LLMUnavailable as e:
    check("Analyst: missing key raises LLMUnavailable naming the variable", "ANTROPIC_API_KEY" in str(e))
check("Analyst: unknown model needs explicit prices", _raises := True)
try:
    llm.Analyst(llm.Config(model="some-new-model"), client=FakeClient())._price("some-new-model")
    OK[-1] = (OK[-1][0], False)
except llm.LLMUnavailable:
    pass
check("Analyst: --price-in/--price-out cover unknown models",
      llm.Analyst(llm.Config(model="x", price_in=1.0, price_out=2.0), client=FakeClient())._price("x") == (1.0, 2.0))

# ── end to end on a synthetic clip ───────────────────────────────────
if shutil.which("ffmpeg") and shutil.which("ffprobe"):
    with tempfile.TemporaryDirectory() as _td, contextlib.redirect_stderr(io.StringIO()):
        tmp = Path(_td)
        clip = tmp / "clip.mp4"
        # Three seconds of test bars, a hard cut, three seconds of a flat colour; a 440 Hz tone throughout.
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=size=640x360:rate=24:duration=3",
             "-f", "lavfi", "-i", "color=c=0x224466:size=640x360:rate=24:duration=3",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
             "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)],
            check=True)
        out = tmp / "out"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = M.main([str(clip), "-o", str(out), "--llm", "off", "--no-asr", "--no-ocr"])
        a = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
        check("e2e: exit 0 and report path on stdout", rc == 0 and buf.getvalue().strip() == str(out / "report.md"))
        check("e2e: probe facts", a["probe"]["video"]["width"] == 640 and a["probe"]["video"]["fps"] == 24.0
              and a["probe"]["audio"]["codec"] == "aac")
        check("e2e: the one hard cut is found near 3.0s", len(a["shots"]) == 2 and abs(a["shots"][1]["start"] - 3.0) < 0.1)
        check("e2e: low resolution finding raised", any("below HD" in f["claim"] for f in a["findings"]))
        check("e2e: loudness measured", isinstance(a["audio"]["integrated_lufs"], float))
        check("e2e: outputs written", all((out / f).is_file() for f in (
            "report.md", "shots.csv", "rubric.json", "contact_sheet.jpg", "timeline.png"))
            and len(list((out / "annotated").glob("*.jpg"))) == len(a["frames"]) >= 2)
        check("e2e: report.pdf is a PDF", (out / "report.pdf").read_bytes()[:5] == b"%PDF-")
        check("e2e: frame paths in analysis.json are relative", a["frames"][0]["path"].startswith("frames/"))
        rep = (out / "report.md").read_text(encoding="utf-8")
        check("e2e: report states coverage and that nothing was sent",
              "## What was inspected" in rep and "Not assessed:" in rep and "Nothing was sent anywhere" in rep)
        check("e2e: creative dimensions are unscored locally",
              "| Screenplay and narrative | — | — | — |" in rep)
        check("e2e: no transmission files without the model stage",
              not (out / "transmission.json").exists() and not (out / "usage.json").exists())

        with contextlib.redirect_stdout(io.StringIO()):
            check("main: missing video exits 2", M.main([str(tmp / "nope.mp4")]) == 2)
            check("main: --llm on without a key exits 3", M.main([str(clip), "--llm", "on", "-o", str(tmp / "o2")]) == 3)
            bad = tmp / "bad.mp4"
            bad.write_bytes(b"not a video")
            check("main: unreadable video exits 1", M.main([str(bad), "--llm", "off", "-o", str(tmp / "o3")]) == 1)
            rc = M.main([str(clip), "-o", str(tmp / "dry"), "--dry-run-llm", "--no-asr", "--no-ocr"])
        dry = json.loads((tmp / "dry" / "analysis.json").read_text(encoding="utf-8"))["llm"]
        check("dry run: reports what would be sent and a cost ceiling under the limit",
              rc == 0 and dry["dry_run"] and dry["would_send"]["frames"] == 2 and dry["would_send"]["requests"] == 1
              and 0 < dry["would_send"]["cost_ceiling_usd"] < 2)
        prev = M.load_previous(SimpleNamespace(video=clip), out)
        check("reuse: saved measurements load for the same file, with absolute frame paths",
              prev is not None and Path(prev["frames"][0]["path"]).is_file() and "llm" not in prev)
        check("reuse: a different file is not reused", M.load_previous(SimpleNamespace(video=bad), out) is None)

        # Model stage with the fake client, using the real analysis and frames.
        for f in a["frames"]:
            f["path"] = str(out / f["path"])
        cache = tmp / "cache"
        fake = FakeClient()
        an = llm.Analyst(llm.Config(cache_dir=cache), client=fake)
        caps = an.verify_model()
        res = an.run(a, "[00:00:00.0–00:00:01.0] hello", None)
        check("model: capability check read from the Models API", caps["image_input"] and caps["structured_outputs"]
              and caps["audio_input"] is False)
        check("model: the whole analysis is one request", len(fake.sent) == 1 and res["synthesis"]["summary"] == "A test."
              and res["frames_sent"] == len(a["frames"]))
        check("model: a reply in the requested form has no departures and no departure note",
              res["form_departures"] == [] and not any("departs" in n for n in res["notes"]))
        first = fake.sent[0]
        imgs = [b for b in first["messages"][0]["content"] if b["type"] == "image"]
        check("model: request uses fallback beta, adaptive thinking, effort and a JSON schema",
              first["beta"] and first["fallbacks"] == "default" and first["thinking"] == {"type": "adaptive"}
              and first["output_config"]["effort"] == "medium"
              and first["output_config"]["format"]["type"] == "json_schema")
        check("model: stills go as base64 JPEG with no private keys on the wire",
              len(imgs) == len(a["frames"]) and all(set(b) == {"type", "source"} and b["source"]["media_type"] == "image/jpeg" for b in imgs))
        check("model: each still is labelled with id and timestamp",
              first["messages"][0]["content"][0]["text"].startswith("Frame F001 | t=00:00:"))
        check("model: cost from usage at list price", abs(an.ledger.spent - (1000 * 4 + 500 * 20) / 1e6) < 1e-9)
        check("model: manifest lists stills and text sizes, not the file path",
              len(an.manifest["frames"]) == len(a["frames"]) and an.manifest["text_chars"]["transcript"] > 0
              and str(clip) not in json.dumps(an.manifest))
        body = json.dumps([{k: v for k, v in s.items() if k != "messages"} for s in fake.sent]) + \
            json.dumps([[b.get("text", "") for b in s["messages"][0]["content"]] for s in fake.sent])
        check("model: the video path is not in any request", str(clip) not in body and str(out) not in body)

        fake2 = FakeClient()
        an2 = llm.Analyst(llm.Config(cache_dir=cache), client=fake2)
        an2.verify_model()
        res2 = an2.run(a, "[00:00:00.0–00:00:01.0] hello", None)
        check("cache: identical run makes no request and costs nothing",
              fake2.sent == [] and an2.ledger.spent == 0 and res2["synthesis"]["summary"] == "A test.")

        an3 = llm.Analyst(llm.Config(cache_dir=tmp / "c3", max_usd=0.01), client=FakeClient())
        an3.verify_model()
        res3 = an3.run(a, None, None)
        check("budget: a run that could exceed the limit sends nothing and says why",
              an3.client.sent == [] and res3["stopped"] and "limit" in res3["stopped"])

        fb = FakeClient(beta_error=TypeError("unexpected keyword 'fallbacks'"))
        an4 = llm.Analyst(llm.Config(cache_dir=tmp / "c4"), client=fb)
        an4.verify_model()
        res4 = an4.run(a, None, None)
        check("fallback: rejected parameter is dropped and the request still completes",
              res4["synthesis"] and all(not s["beta"] and "fallbacks" not in s for s in fb.sent)
              and any("fallback" in n for n in res4["notes"]))

        class Boom(anthropic.APIStatusError):
            def __init__(self):
                self.status_code, self.message = 413, "request too large"

        an7 = llm.Analyst(llm.Config(cache_dir=tmp / "c7", fallback=False), client=FakeClient())
        an7.verify_model()
        an7.client.messages = SimpleNamespace(stream=lambda **kw: (_ for _ in ()).throw(Boom()))
        res7 = an7.run(a, None, None)
        check("errors: an API error is reported in the notes, not raised",
              res7["synthesis"] is None and any("HTTP 413" in n for n in res7["notes"]))

        # Near-identical stills are paid for once.
        dup = [dict(a["frames"][0], id="F900"), dict(a["frames"][0], id="F901"), a["frames"][1]]
        kept, dropped = an.select_frames(dup)
        check("frames: a near-duplicate of the previous still is skipped", [f["id"] for f in kept] == ["F900", a["frames"][1]["id"]] and dropped == 1)
        an_cap = llm.Analyst(llm.Config(max_frames=1), client=FakeClient())
        an_cap.verify_model()
        check("frames: --max-frames caps what is sent", len(an_cap.select_frames(a["frames"])[0]) == 1)
        small = json.dumps(llm.compact(a), separators=(",", ":"))
        check("input: measurements carry no file paths or per-still measures", "frames/" not in small and '"measure"' not in small)

        # Batch mode: half price, no fallback, resumable.
        fb_client = FakeClient()
        fb_client.messages.batches = FakeBatches(fb_client)
        an8 = llm.Analyst(llm.Config(cache_dir=tmp / "c8", batch=True, batch_poll_s=0), client=fb_client)
        an8.verify_model()
        res8 = an8.run(a, None, None)
        req = fb_client.messages.batches.created[0][0]
        check("batch: one batch request, no streaming or fallback, billed at half price",
              res8["synthesis"] and fb_client.sent == [] and "fallbacks" not in req["params"]
              and abs(an8.ledger.spent - 0.5 * (1000 * 4 + 500 * 20) / 1e6) < 1e-9
              and not list((tmp / "c8").glob("*.batch")))
        slow = FakeClient()
        slow.messages.batches = FakeBatches(slow, ready_after=10**9)
        an9 = llm.Analyst(llm.Config(cache_dir=tmp / "c9", batch=True, batch_poll_s=0, batch_wait_s=0), client=slow)
        an9.verify_model()
        res9 = an9.run(a, None, None)
        check("batch: a batch still processing is left pending, not resubmitted",
              res9["synthesis"] is None and len(list((tmp / "c9").glob("*.batch"))) == 1
              and any("again" in n for n in res9["notes"]))
        late = FakeClient()
        late.messages.batches = FakeBatches(late)
        an10 = llm.Analyst(llm.Config(cache_dir=tmp / "c9", batch=True, batch_poll_s=0), client=late)
        an10.verify_model()
        res10 = an10.run(a, None, None)
        check("batch: the next run collects the pending batch without creating another",
              res10["synthesis"] and late.messages.batches.created == [] and not list((tmp / "c9").glob("*.batch")))

        an5 = llm.Analyst(llm.Config(cache_dir=tmp / "c5"), client=FakeClient(stop_reason="refusal"))
        an5.verify_model()
        res5 = an5.run(a, None, None)
        check("refusal: no content is read, nothing cached, a note explains",
              res5["synthesis"] is None and not list((tmp / "c5").glob("*.json")) and any("declined" in n for n in res5["notes"]))

        an6 = llm.Analyst(llm.Config(cache_dir=tmp / "c6"), client=FakeClient(image_input=False))
        an6.verify_model()
        res6 = an6.run(a, None, None)
        check("capabilities: a model without image input gets no stills",
              res6["frames_sent"] == 0 and not any(b["type"] == "image" for s in an6.client.sent for b in s["messages"][0]["content"]))
        check("validation: notes on stills and frame-based findings are rejected when no stills were sent",
              res6["synthesis"] is None and any("F001 was not sent" in n and "no stills were sent" in n
                                                for n in res6["notes"]))

        # Model output is validated before it is used or cached; one request, no retry.
        def model_run(tag, texts=None, transcript=None, screenplay=None, image_input=True):
            client = FakeClient(texts=texts, image_input=image_input)
            analyst = llm.Analyst(llm.Config(cache_dir=tmp / tag, corrections=0), client=client)
            analyst.verify_model()
            return analyst, client, analyst.run(a, transcript, screenplay)

        def rejected(res, client, tag, *needles):
            return (res["synthesis"] is None and len(client.sent) == 1 and not list((tmp / tag).glob("*.json"))
                    and any("failed validation" in n and all(x in n for x in needles) for n in res["notes"]))

        bad = dict(SYNTH, verdict="great", scores=SYNTH["scores"][1:])
        an11, c11, res11 = model_run("c11", texts=[json.dumps(bad)])
        check("validation: unknown field and missing score are rejected, nothing cached, the cost still counted",
              rejected(res11, c11, "c11", "verdict: unknown field", f"no score for {rubric.DIMENSION_IDS[0]}")
              and an11.ledger.spent > 0)
        _, c12, res12 = model_run("c12", texts=['{"summary": "A test.", "scenes": ['])
        check("validation: malformed JSON is rejected", rejected(res12, c12, "c12", "not valid JSON"))
        _, c13, res13 = model_run("c13", texts=[json.dumps({"summary": "A test."})])
        check("validation: an incomplete object is rejected", rejected(res13, c13, "c13", "premise: missing"))
        far = dict(SYNTH, scenes=[dict(SYNTH["scenes"][0], end_s=600.0)],
                   findings=[dict(SYNTH["findings"][0], when="00:01, F777")])
        _, c14, res14 = model_run("c14", texts=[json.dumps(far)])
        check("validation: a scene past the end of the video and an unknown frame id are rejected",
              rejected(res14, c14, "c14", "600.0 is past the end of the", "F777 is not a frame of this video"))
        adv = dict(SYNTH, summary="\x1b[2J", scores=[dict(sc, score=9) for sc in SYNTH["scores"]])
        _, c15, res15 = model_run("c15", texts=[json.dumps(adv)])
        check("validation: control characters and out-of-scale scores are rejected; the note is bounded",
              rejected(res15, c15, "c15", "summary: control character", "9 is outside 0 to 5", "and 3 more"))
        _, c16, res16 = model_run("c16", texts=[])
        check("validation: a reply without a text block is rejected", rejected(res16, c16, "c16", "no text block"))
        _, c17, res17 = model_run("c17", texts=[json.dumps(SYNTH)] * 2)
        check("validation: a reply with two text blocks is rejected", rejected(res17, c17, "c17", "2 text blocks"))
        heard = dict(SYNTH, findings=[dict(SYNTH["findings"][0], basis="transcript")])
        _, c18, res18 = model_run("c18", texts=[json.dumps(heard)])
        check("validation: a transcript-based finding is rejected when no transcript was sent",
              rejected(res18, c18, "c18", "no transcript was sent"))
        _, _, res19 = model_run("c19", texts=[json.dumps(heard)], transcript="[00:00:00.0–00:00:01.0] hello")
        check("validation: the same finding is accepted when the transcript was sent",
              res19["synthesis"]["findings"][0]["basis"] == "transcript")
        _, c20, res20 = model_run("c20", screenplay="INT. LAB - DAY. Bars appear.")
        check("validation: skipping the comparison when a screenplay was sent is rejected",
              rejected(res20, c20, "c20", "a screenplay was sent"))

        # Caps and form the prompt asks for: a departure is kept as returned and reported, never cut.
        over = dict(SYNTH, scenes=[dict(SYNTH["scenes"][0], beats=["00:01 \u2014 bars appear"] * 6),
                                   SYNTH["scenes"][1]],
                    strengths=["s"] * 7)
        want = ["scenes[0].beats: 6 beats, at most 5", "strengths: 7 entries, at most 6"]
        _, c24, res24 = model_run("c24", texts=[json.dumps(over)])
        check("form: an over-cap reply is kept whole, cached, and its departures listed and noted",
              res24["synthesis"] is not None and len(res24["synthesis"]["scenes"][0]["beats"]) == 6
              and len(res24["synthesis"]["strengths"]) == 7 and res24["form_departures"] == want
              and len(list((tmp / "c24").glob("*.json"))) == 1
              and any("departs from the requested form in 2 places and was kept as returned" in n
                      and all(w in n for w in want) for n in res24["notes"]))
        _, c25, res25 = model_run("c24", texts=[json.dumps(over)])
        check("form: a cached over-cap reply is reported the same way",
              c25.sent == [] and res25["form_departures"] == want)
        flood = dict(SYNTH, strengths=["s"] * 7,
                     frame_notes=[dict(SYNTH["frame_notes"][0], note="word " * 30), SYNTH["frame_notes"][1]],
                     scenes=[dict(SYNTH["scenes"][0], beats=["bars"] * 12), SYNTH["scenes"][1]])
        _, _, res26 = model_run("c26", texts=[json.dumps(flood)])
        check("form: the departure note is bounded; every departure is still in the result",
              len(res26["form_departures"]) == 15
              and any("in 15 places" in n and "and 7 more" in n for n in res26["notes"]))

        # frames_sent counts the stills actually sent, not the ones selected.
        first_bytes = llm.prepare_image(Path(a["frames"][0]["path"]), llm.Config().frame_max_edge)["bytes"]
        saved_payload = llm.MAX_IMAGE_PAYLOAD
        llm.MAX_IMAGE_PAYLOAD = first_bytes          # the first still fits, the second does not
        try:
            _, c_part, res_part = model_run("c27")
        finally:
            llm.MAX_IMAGE_PAYLOAD = saved_payload
        part = c_part.sent[0]["messages"][0]["content"]
        check("frames: a still dropped for size is not counted as sent, in the result or the prompt",
              len(a["frames"]) == 2 and res_part["frames_sent"] == 1
              and sum(b["type"] == "image" for b in part) == 1
              and "The stills above show 1 moment of a " in part[-1]["text"]
              and any("not sent" in n and a["frames"][1]["id"] in n for n in res_part["notes"]))
        check("frames: the reply is checked against the stills actually sent",
              rejected(res_part, c_part, "c27", f"{a['frames'][1]['id']} was not sent"))
        _, c_none, res_none = model_run("c28", texts=[json.dumps(dict(SYNTH, frame_notes=[], findings=[]))],
                                        image_input=False)
        check("frames: with no stills the prompt says none were included",
              res_none["frames_sent"] == 0
              and "No stills are included" in c_none.sent[0]["messages"][0]["content"][-1]["text"])

        # A cache entry is model output too: one that no longer validates is ignored and replaced.
        model_run("c21")
        entry = next((tmp / "c21").glob("*.json"))
        entry.write_text(json.dumps(dict(SYNTH, summary="", extra=1)), encoding="utf-8")
        _, c22, res22 = model_run("c21")
        check("cache: an entry that fails validation is not used; the request is made again and the entry replaced",
              len(c22.sent) == 1 and res22["synthesis"]["summary"] == "A test."
              and any("cache" in n and "failed validation" in n for n in res22["notes"])
              and json.loads(entry.read_text(encoding="utf-8")) == SYNTH)
        entry.write_bytes(b"\xff\xfe not json")
        _, c23, res23 = model_run("c21")
        check("cache: an unreadable entry is not used either",
              len(c23.sent) == 1 and res23["synthesis"]["summary"] == "A test.")

        # A reply nested past the decoder's recursion limit is invalid output, not a crash:
        # the run finishes with a note and the paid call stays in the ledger.
        deep = "[" * 20000 + "]" * 20000
        an29, c29, res29 = model_run("c29", texts=[deep])
        check("validation: a reply nested too deeply to decode is rejected with a note; its cost stays counted",
              rejected(res29, c29, "c29", "the reply is nested too deeply to decode")
              and len(an29.ledger.calls) == 1 and not an29.ledger.calls[0]["cached"]
              and an29.ledger.spent > 0)
        model_run("c30")
        entry30 = next((tmp / "c30").glob("*.json"))
        entry30.write_text(deep, encoding="utf-8")
        _, c31, res31 = model_run("c30")
        check("cache: an entry nested too deeply to decode is not used; the request is made again",
              len(c31.sent) == 1 and res31["synthesis"]["summary"] == "A test."
              and any("cache" in n and "nested too deeply" in n for n in res31["notes"]))

        # Correction turns: a rejected reply goes back to the model with its problems; the
        # corrected reply passes the same validation; nothing is patched locally.
        bad_json = json.dumps(dict(SYNTH, scores=SYNTH["scores"][1:]))
        good_json = json.dumps(SYNTH)

        def corr_run(tag, replies, **cfg):
            client = FakeClient(replies=replies)
            analyst = llm.Analyst(llm.Config(cache_dir=tmp / tag, **cfg), client=client)
            analyst.verify_model()
            return analyst, client, analyst.run(a, None, None)

        an40, c40, res40 = corr_run("c40", [[bad_json], [good_json]])
        msgs40 = c40.sent[1]["messages"] if len(c40.sent) == 2 else []
        check("correction: a rejected reply is sent back with its problems and the corrected reply is used",
              res40["synthesis"] is not None and len(c40.sent) == 2 and len(msgs40) == 3
              and msgs40[1] == {"role": "assistant", "content": bad_json}
              and f"no score for {rubric.DIMENSION_IDS[0]}" in msgs40[2]["content"]
              and [c["call"] for c in an40.ledger.calls] == ["analysis", "analysis correction 1"]
              and any("after 1 correction turn" in n for n in res40["notes"])
              and len(list((tmp / "c40").glob("*.json"))) == 1)
        an41, c41, res41 = corr_run("c41", [[bad_json], ['{"summary": "half']])
        check("correction: a corrected reply that still fails is discarded, nothing cached, both calls billed",
              res41["synthesis"] is None and len(c41.sent) == 2 and len(an41.ledger.calls) == 2
              and not list((tmp / "c41").glob("*.json"))
              and any("asked to correct" in n for n in res41["notes"])
              and any("correction 1 response failed validation and was discarded" in n and "not valid JSON" in n
                      for n in res41["notes"]))
        _, c42, res42 = corr_run("c42", [[bad_json]] * 9, corrections=99)
        check(f"correction: turns are capped at MAX_CORRECTIONS ({llm.MAX_CORRECTIONS}) whatever the config says",
              res42["synthesis"] is None and len(c42.sent) == llm.MAX_CORRECTIONS + 1)
        _, c43, res43 = corr_run("c43", [[bad_json], [good_json]], corrections=0)
        check("correction: 0 turns means a rejected reply is discarded after one request",
              res43["synthesis"] is None and len(c43.sent) == 1)
        _, c44, res44 = corr_run("c44", [[good_json, good_json]] * 3)
        check("correction: a reply without exactly one text block is not echoed back",
              res44["synthesis"] is None and len(c44.sent) == 1)
        # price_out=1 USD/Mtok: each request is estimated at $0.032 and billed at $0.0005,
        # so the first fits a $0.0322 limit and the correction does not.
        an45, c45, res45 = corr_run("c45", [[bad_json], [good_json]], price_in=0.0, price_out=1.0, max_usd=0.0322)
        check("correction: a correction past the spending limit is not sent and the note says so truthfully",
              res45["synthesis"] is None and len(c45.sent) == 1 and res45["stopped"] is None
              and any("no correction was requested" in n for n in res45["notes"])
              and not any(n.startswith("Nothing was sent") for n in res45["notes"]))
        many = [f"problem {i}" for i in range(100)]
        cp = llm.correction_prompt(many)
        check("correction: the prompt quotes a bounded number of problems",
              "- problem 39" in cp and "- problem 40" not in cp and "60 more" in cp)

        a["llm"] = {**res, "usage": an.ledger.to_dict(), "transmission": an.manifest}
        for f in a["frames"]:
            f["path"] = str(Path(f["path"]).relative_to(out))
        rep = report.render(a)
        check("report: model sections, scores and transmission summary rendered",
              all(x in rep for x in ("## Summary", "### Scenes", "## Prioritised improvements", "not assessable", "Model, from this still: colour bars",
                                     "| inferred |", "[sponsor / ad — not scored]", "### Sponsor, ad and packaging segments",
                                     "Content runs 00:00:03.0 of 00:00:06.0", "Sent to the Anthropic API", "The video file, its audio and its path were not sent")))
else:
    print("SKIP end-to-end and model tests: ffmpeg/ffprobe not on PATH")

n_fail = sum(1 for _, c in OK if not c)
print(f"\n{len(OK) - n_fail}/{len(OK)} passed")
sys.exit(1 if n_fail else 0)
