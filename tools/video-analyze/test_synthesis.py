#!/usr/bin/env python3
"""Self-test for the model-output boundary of video-analyze (va/synthesis.py).

Every model reply here is handwritten: nothing touches the network or a real
model. A valid analysis parses into the typed `Synthesis`. Malformed JSON,
incomplete objects, unknown fields, wrong types, out-of-range numbers,
references to frames or moments that do not exist, and claims about material
that was never sent each raise `SynthesisInvalid` with a problem naming the
defect. It needs only the standard library.

Run: python3 test_synthesis.py   (prints "N/M passed"; exit status 1 on failure)
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from va import rubric  # noqa: E402
from va import synthesis as S  # noqa: E402

CTX = S.SynthesisContext(duration_s=60.0, frames_sent=frozenset({"F001", "F002", "F003"}),
                         frames_known=frozenset({"F001", "F002", "F003", "F004"}),
                         transcript_sent=True, screenplay_sent=False)


def valid() -> dict:
    return {
        "summary": "A short explainer about colour.",
        "premise": "Colour changes how a scene feels.",
        "frame_notes": [{"frame_id": "F001", "note": "Warm palette, centred subject."},
                        {"frame_id": "F003", "note": "Cool palette, wide shot."}],
        "scenes": [
            {"start_s": 0.0, "end_s": 30.0, "kind": "content", "title": "Warm", "purpose": "Sets the mood.",
             "beats": ["00:02 — the subject enters", "00:29 — the light turns"]},
            {"start_s": 30.0, "end_s": 50.0, "kind": "content", "title": "Cool", "purpose": "Contrast.",
             "beats": ["00:31 — wide shot"]},
            {"start_s": 50.0, "end_s": 60.0, "kind": "credits_or_end_card", "title": "End card",
             "purpose": "Subscribe pitch.", "beats": []},
        ],
        "scores": [{"dimension": d, "score": 0 if d == "sound" else 3, "rationale": "Reason.",
                    "confidence": "low"} for d in rubric.DIMENSION_IDS],
        "findings": [
            {"dimension": "visual_style", "severity": "strength", "claim": "Palette carries the mood.",
             "evidence": "Warm then cool stills.", "when": "00:02, F001; 00:00:31.0 F003",
             "basis": "direct_frames", "confidence": "medium"},
            {"dimension": "narrative", "severity": "minor", "claim": "The premise arrives late.",
             "evidence": "First line at 00:12.", "when": "00:12", "basis": "transcript",
             "confidence": "low"},
            {"dimension": "text_graphics", "severity": "info", "claim": "Title card is legible.",
             "evidence": "OCR read it in full.", "when": "F004", "basis": "local_measurement",
             "confidence": "high"},
        ],
        "references": [{"reference": "Wes Anderson palettes", "kind": "inferred", "evidence": "Symmetry."}],
        "retention_hypotheses": [{"t_s": 12.0, "hypothesis": "A slow open may lose viewers."},
                                 {"t_s": 60, "hypothesis": "The end card is skipped."}],
        "screenplay_comparison": {"available": False, "omissions": [], "inconsistencies": [],
                                  "execution_gaps": []},
        "strengths": ["Clear palette."],
        "weaknesses": ["Slow open."],
        "reusable_techniques": [{"technique": "Palette shift", "where": "00:30", "how_to_reuse": "Mark acts."}],
        "improvements": [{"priority": 1, "change": "Open on the premise.", "why": "Hook."},
                         {"priority": 2, "change": "Shorten the end card.", "why": "Drop-off."}],
        "not_assessable": ["sound: the soundtrack was not heard"],
    }


class Valid(unittest.TestCase):
    def test_valid_output_parses_to_typed_synthesis(self):
        syn = S.parse_synthesis(json.dumps(valid()), CTX)
        self.assertIsInstance(syn, S.Synthesis)
        self.assertIsInstance(syn.scenes[0], S.Scene)
        self.assertIsInstance(syn.scores[0], S.Score)
        self.assertIsInstance(syn.screenplay_comparison, S.ScreenplayComparison)
        self.assertEqual(syn.scenes[1].kind, "content")
        self.assertEqual(syn.retention_hypotheses[1].t_s, 60)

    def test_to_dict_round_trips(self):
        syn = S.parse_synthesis(json.dumps(valid()), CTX)
        self.assertEqual(syn.to_dict(), valid())
        self.assertEqual(S.parse_synthesis(json.dumps(syn.to_dict()), CTX), syn)

    def test_schema_matches_dataclasses(self):
        self.assertEqual(S.schema_drift(), [])

    def test_screenplay_comparison_when_screenplay_sent(self):
        d = valid()
        d["screenplay_comparison"] = {"available": True, "omissions": ["Scene 4 cut."],
                                      "inconsistencies": [], "execution_gaps": []}
        d["findings"][0]["basis"] = "screenplay"
        ctx = S.SynthesisContext(**{**CTX.__dict__, "screenplay_sent": True})
        self.assertTrue(S.parse_synthesis(json.dumps(d), ctx).screenplay_comparison.available)

    def test_unknown_duration_skips_only_the_upper_bounds(self):
        d = valid()
        d["retention_hypotheses"][1]["t_s"] = 500.0
        ctx = S.SynthesisContext(**{**CTX.__dict__, "duration_s": None})
        S.parse_synthesis(json.dumps(d), ctx)
        d["retention_hypotheses"][1]["t_s"] = -1.0
        with self.assertRaises(S.SynthesisInvalid):
            S.parse_synthesis(json.dumps(d), ctx)

    def test_timestamp_tolerance_of_one_second(self):
        d = valid()
        d["scenes"][2]["end_s"] = 60.9           # clock rounding at the end of the video
        d["scenes"][1]["beats"] = ["00:29 — wide shot"]   # mm:ss truncates 29.x
        S.parse_synthesis(json.dumps(d), CTX)


class Invalid(unittest.TestCase):
    def assertInvalid(self, payload, *needles, ctx=CTX):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        with self.assertRaises(S.SynthesisInvalid) as cm:
            S.parse_synthesis(text, ctx)
        problems = "\n".join(cm.exception.problems)
        self.assertTrue(cm.exception.problems)
        for n in needles:
            self.assertIn(n, problems)
        return cm.exception

    # malformed JSON
    def test_malformed_json(self):
        self.assertInvalid('{"summary": "x", "scenes": [', "not valid JSON")

    def test_empty_text(self):
        self.assertInvalid("", "not valid JSON")

    def test_nan_rejected(self):
        self.assertInvalid(json.dumps(valid()).replace('"t_s": 12.0', '"t_s": NaN'), "not valid JSON")

    def test_overflowing_number_rejected(self):
        self.assertInvalid(json.dumps(valid()).replace('"t_s": 12.0', '"t_s": 1e400'),
                           "retention_hypotheses[0].t_s: not a finite number")

    def test_duplicate_key_rejected(self):
        self.assertInvalid(json.dumps(valid())[:-1] + ', "summary": "Again."}', "duplicate key 'summary'")

    def test_top_level_array(self):
        self.assertInvalid("[]", "expected object, got array")

    # incomplete objects
    def test_missing_field(self):
        d = valid()
        del d["scores"]
        self.assertInvalid(d, "scores: missing")

    def test_missing_nested_field(self):
        d = valid()
        del d["scenes"][0]["kind"]
        self.assertInvalid(d, "scenes[0].kind: missing")

    def test_empty_object(self):
        exc = self.assertInvalid({}, "summary: missing", "not_assessable: missing")
        self.assertEqual(len(exc.problems), 14)

    # unknown fields
    def test_unknown_top_level_field(self):
        d = valid()
        d["verdict"] = "great"
        self.assertInvalid(d, "verdict: unknown field")

    def test_unknown_nested_field(self):
        d = valid()
        d["scores"][2]["weight"] = 2
        self.assertInvalid(d, "scores[2].weight: unknown field")

    # wrong types
    def test_bool_for_integer(self):
        d = valid()
        d["scores"][0]["score"] = True
        self.assertInvalid(d, "scores[0].score: expected integer, got boolean")

    def test_float_for_integer(self):
        d = valid()
        d["improvements"][0]["priority"] = 1.5
        self.assertInvalid(d, "improvements[0].priority: expected integer, got number")

    def test_string_for_number(self):
        d = valid()
        d["scenes"][0]["start_s"] = "0"
        self.assertInvalid(d, "scenes[0].start_s: expected number, got string")

    def test_number_for_boolean(self):
        d = valid()
        d["screenplay_comparison"]["available"] = 0
        self.assertInvalid(d, "screenplay_comparison.available: expected boolean, got number")

    def test_enum_violation(self):
        d = valid()
        d["findings"][0]["severity"] = "critical"
        self.assertInvalid(d, "findings[0].severity: 'critical' is not one of")

    def test_unknown_dimension(self):
        d = valid()
        d["findings"][1]["dimension"] = "vibes"
        self.assertInvalid(d, "findings[1].dimension: 'vibes' is not one of")

    def test_null_list(self):
        d = valid()
        d["strengths"] = None
        self.assertInvalid(d, "strengths: expected array, got null")

    # ranges
    def test_score_above_scale(self):
        d = valid()
        d["scores"][4]["score"] = 6
        self.assertInvalid(d, "scores[4].score: 6 is outside 0 to 5")

    def test_negative_score(self):
        d = valid()
        d["scores"][4]["score"] = -1
        self.assertInvalid(d, "scores[4].score: -1 is outside 0 to 5")

    def test_missing_dimension_score(self):
        d = valid()
        d["scores"] = d["scores"][1:]
        self.assertInvalid(d, f"scores: no score for {rubric.DIMENSION_IDS[0]}")

    def test_duplicate_dimension_score(self):
        d = valid()
        d["scores"][1]["dimension"] = d["scores"][0]["dimension"]
        self.assertInvalid(d, "scores[1].dimension: second score for")

    def test_scene_ends_before_it_starts(self):
        d = valid()
        d["scenes"][1]["end_s"] = 30.0
        self.assertInvalid(d, "scenes[1]: end_s 30.0 is not after start_s 30.0")

    def test_scene_past_end_of_video(self):
        d = valid()
        d["scenes"][2]["end_s"] = 75.0
        self.assertInvalid(d, "scenes[2].end_s: 75.0 is past the end of the 60.0 s video")

    def test_negative_scene_start(self):
        d = valid()
        d["scenes"][0]["start_s"] = -3.0
        self.assertInvalid(d, "scenes[0].start_s: -3.0 is negative")

    def test_overlapping_scenes(self):
        d = valid()
        d["scenes"][1]["start_s"] = 20.0
        self.assertInvalid(d, "scenes[1]: starts at 20.0, before scenes[0] ends at 30.0")

    def test_no_scenes(self):
        d = valid()
        d["scenes"] = []
        self.assertInvalid(d, "scenes: 0 items, expected at least 1")

    def test_retention_past_end(self):
        d = valid()
        d["retention_hypotheses"][0]["t_s"] = 600.0
        self.assertInvalid(d, "retention_hypotheses[0].t_s: 600.0 is past the end of the 60.0 s video")

    def test_priority_below_one(self):
        d = valid()
        d["improvements"][1]["priority"] = 0
        self.assertInvalid(d, "improvements[1].priority: 0 is below 1")

    # references to frames and moments
    def test_frame_note_for_frame_not_sent(self):
        d = valid()
        d["frame_notes"][1]["frame_id"] = "F004"
        self.assertInvalid(d, "frame_notes[1].frame_id: F004 was not sent")

    def test_duplicate_frame_note(self):
        d = valid()
        d["frame_notes"][1]["frame_id"] = "F001"
        self.assertInvalid(d, "frame_notes[1].frame_id: second note for F001")

    def test_finding_cites_unknown_frame(self):
        d = valid()
        d["findings"][0]["when"] = "00:02, F099"
        self.assertInvalid(d, "findings[0].when: F099 is not a frame of this video")

    def test_finding_timestamp_past_end(self):
        d = valid()
        d["findings"][1]["when"] = "00:12–02:30"
        self.assertInvalid(d, "findings[1].when: 02:30 is past the end of the 60.0 s video")

    def test_finding_malformed_timestamp(self):
        d = valid()
        d["findings"][1]["when"] = "00:75"
        self.assertInvalid(d, "findings[1].when: 00:75 is not a valid timestamp")

    def test_beat_outside_its_scene(self):
        d = valid()
        d["scenes"][1]["beats"] = ["00:45 — wide shot", "00:10 — flashback"]
        self.assertInvalid(d, "scenes[1].beats[1]: 00:10 is outside the scene (30.0–50.0 s)")

    def test_direct_frames_basis_without_frames(self):
        ctx = S.SynthesisContext(**{**CTX.__dict__, "frames_sent": frozenset()})
        d = valid()
        d["frame_notes"] = []
        self.assertInvalid(d, "findings[0].basis: direct_frames, but no stills were sent", ctx=ctx)

    def test_transcript_basis_without_transcript(self):
        ctx = S.SynthesisContext(**{**CTX.__dict__, "transcript_sent": False})
        self.assertInvalid(valid(), "findings[1].basis: transcript, but no transcript was sent", ctx=ctx)

    def test_screenplay_basis_without_screenplay(self):
        d = valid()
        d["findings"][2]["basis"] = "screenplay"
        self.assertInvalid(d, "findings[2].basis: screenplay, but no screenplay was sent")

    def test_screenplay_comparison_claimed_without_screenplay(self):
        d = valid()
        d["screenplay_comparison"]["available"] = True
        self.assertInvalid(d, "screenplay_comparison.available: true, but no screenplay was sent")

    def test_screenplay_comparison_skipped_with_screenplay(self):
        ctx = S.SynthesisContext(**{**CTX.__dict__, "screenplay_sent": True})
        self.assertInvalid(valid(), "screenplay_comparison.available: false, but a screenplay was sent",
                           ctx=ctx)

    def test_unavailable_comparison_with_entries(self):
        d = valid()
        d["screenplay_comparison"]["omissions"] = ["Scene 2 missing."]
        self.assertInvalid(d, "screenplay_comparison.omissions: must be empty when available is false")

    # adversarial text
    def test_blank_summary(self):
        d = valid()
        d["summary"] = " \t"
        self.assertInvalid(d, "summary: blank")

    def test_blank_list_item(self):
        d = valid()
        d["strengths"] = ["Clear palette.", ""]
        self.assertInvalid(d, "strengths[1]: blank")

    def test_control_character(self):
        d = valid()
        d["premise"] = "Colour\x1b[2J changes"
        self.assertInvalid(d, "premise: control character")

    def test_every_problem_is_reported(self):
        d = copy.deepcopy(valid())
        d["summary"] = ""
        d["extra"] = []
        d["scores"][0]["score"] = 9
        exc = self.assertInvalid(d, "summary: blank", "extra: unknown field", "scores[0].score")
        self.assertEqual(len(exc.problems), 3)


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print(f"\n{total - failed}/{total} passed")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
