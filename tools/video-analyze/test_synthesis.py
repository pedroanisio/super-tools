#!/usr/bin/env python3
"""Self-test for the model-output boundary of video-analyze (va/synthesis.py).

Every model reply here is handwritten: nothing touches the network or a real
model. A valid analysis parses into the typed `Synthesis`. Malformed JSON,
incomplete objects, unknown fields, wrong types, out-of-range numbers,
references to frames or moments that do not exist, and claims about material
that was never sent each raise `SynthesisInvalid` with a problem naming the
defect. The economy caps and formats the prompt asks for are checked by
`form_departures`, which reports each departure without rejecting the reply.
It needs only the standard library.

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
                        {"frame_id": "F003", "note": "Cool palette, wide shot."},
                        {"frame_id": "F002", "note": "Subject at the window."}],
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


class FormDepartures(unittest.TestCase):
    """The prompt's caps and formats: reported by form_departures, never a reason to reject."""

    def departures(self, d: dict, ctx: S.SynthesisContext = CTX) -> list[str]:
        return S.form_departures(S.parse_synthesis(json.dumps(d), ctx), ctx)

    def assertDeparts(self, d: dict, *needles: str, ctx: S.SynthesisContext = CTX) -> list[str]:
        got = self.departures(d, ctx)
        text = "\n".join(got)
        for n in needles:
            self.assertIn(n, text)
        return got

    def test_valid_fixture_has_none(self):
        self.assertEqual(self.departures(valid()), [])

    def test_scene_cap(self):
        d = valid()
        d["scenes"] = [{"start_s": float(i * 4), "end_s": float(i * 4 + 4), "kind": "content",
                        "title": f"S{i}", "purpose": "P.", "beats": []} for i in range(S.MAX_SCENES)]
        self.assertEqual(self.departures(d), [])
        d["scenes"].append({"start_s": 48.0, "end_s": 52.0, "kind": "content", "title": "Extra",
                            "purpose": "P.", "beats": []})
        self.assertEqual(self.departures(d), [f"scenes: 13 scenes, at most {S.MAX_SCENES}"])

    def test_beat_cap(self):
        d = valid()
        d["scenes"][0]["beats"] = [f"00:{i:02d} — beat {i}" for i in range(1, S.MAX_BEATS + 1)]
        self.assertEqual(self.departures(d), [])
        d["scenes"][0]["beats"].append("00:20 — one too many")
        self.assertEqual(self.departures(d), [f"scenes[0].beats: 6 beats, at most {S.MAX_BEATS}"])

    def test_findings_per_dimension_cap(self):
        d = valid()
        one = d["findings"][1]
        d["findings"] += [dict(one) for _ in range(S.MAX_FINDINGS_PER_DIMENSION - 1)]
        self.assertEqual(self.departures(d), [])
        d["findings"].append(dict(one))
        self.assertEqual(self.departures(d), [
            f"findings: 6 for narrative, at most {S.MAX_FINDINGS_PER_DIMENSION}"])

    def test_closing_list_caps(self):
        d = valid()
        for name in S.CLOSING_LISTS:
            d[name] = [d[name][0]] * S.MAX_CLOSING
        d["improvements"] = [dict(d["improvements"][0], priority=i + 1) for i in range(S.MAX_CLOSING)]
        self.assertEqual(self.departures(d), [])
        for name in S.CLOSING_LISTS:
            d[name] = d[name] + [d[name][-1]]
        got = self.departures(d)
        self.assertEqual(got, [f"{n}: 7 entries, at most {S.MAX_CLOSING}" for n in S.CLOSING_LISTS])

    def test_closing_lists_are_the_four_the_prompt_names(self):
        self.assertEqual(S.CLOSING_LISTS, ("strengths", "weaknesses", "reusable_techniques", "improvements"))

    def test_note_word_limit(self):
        d = valid()
        d["frame_notes"][0]["note"] = " ".join(["word"] * (S.NOTE_WORDS_UNDER - 1))
        self.assertEqual(self.departures(d), [])
        d["frame_notes"][0]["note"] = " ".join(["word"] * S.NOTE_WORDS_UNDER)
        self.assertEqual(self.departures(d), [
            f"frame_notes[0].note: 25 words, the limit is under {S.NOTE_WORDS_UNDER}"])

    def test_still_without_a_note(self):
        d = valid()
        del d["frame_notes"][2]
        self.assertEqual(self.departures(d), ["frame_notes: no note for F002"])

    def test_beat_without_leading_timestamp(self):
        d = valid()
        d["scenes"][1]["beats"] = ["wide shot at 00:31"]
        self.assertEqual(self.departures(d), [
            "scenes[1].beats[0]: does not start with a mm:ss timestamp"])

    def test_beat_with_wrong_separator(self):
        d = valid()
        d["scenes"][1]["beats"] = ["00:31 - wide shot", "00:32 wide shot", "00:33 —"]
        got = self.departures(d)
        self.assertEqual(len(got), 3)
        for j in range(3):
            self.assertIn(f"scenes[1].beats[{j}]: not in the form \"mm:ss \u2014 what happens\"", got[j])

    def test_long_timestamp_beat_is_in_form(self):
        d = valid()
        d["scenes"][1]["beats"] = ["00:00:31.5 — wide shot"]
        self.assertEqual(self.departures(d), [])

    def test_evidence_of_two_sentences(self):
        d = valid()
        d["findings"][0]["evidence"] = "Warm stills open it. Cool stills close it."
        d["references"][0]["evidence"] = "Symmetry! Pastels."
        self.assertEqual(self.departures(d), ["findings[0].evidence: more than one sentence",
                                              "references[0].evidence: more than one sentence"])

    def test_evidence_with_abbreviation_and_decimal_is_one_sentence(self):
        d = valid()
        d["findings"][0]["evidence"] = "Contrast rises 2.5 times, e.g. in the wide shot."
        self.assertEqual(self.departures(d), [])

    def test_evidence_with_title_before_a_name_is_one_sentence(self):
        cases = [
            "Dr. Lee holds the sign at 0:12 in frame F001.",
            "Mr. Smith and Mrs. Jones enter; Ms. Park follows.",
            "St. Paul's dome fills the frame, Prof. Hale says.",
            "The red team plays vs. Blue in the final shot.",
            "Props, signage, etc. Remain in focus.",
            "Cool tones, i.e. Teal and slate, dominate.",
        ]
        for evidence in cases:
            with self.subTest(evidence=evidence):
                d = valid()
                d["findings"][0]["evidence"] = evidence
                self.assertEqual(self.departures(d), [])

    def test_evidence_of_two_sentences_after_a_title(self):
        d = valid()
        d["findings"][0]["evidence"] = "Dr. Lee holds the sign. The crowd cheers."
        self.assertEqual(self.departures(d), ["findings[0].evidence: more than one sentence"])

    def test_when_without_a_moment(self):
        d = valid()
        d["findings"][2]["when"] = "throughout"
        self.assertEqual(self.departures(d), [
            "findings[2].when: cites no timestamp or frame id"])

    def test_over_cap_reply_still_parses(self):
        d = valid()
        d["scenes"][0]["beats"] = ["00:01 — x"] * 9
        self.assertIsInstance(S.parse_synthesis(json.dumps(d), CTX), S.Synthesis)

    def test_adversarial_flood_is_one_message(self):
        d = valid()
        d["scenes"] = [{"start_s": i * 0.05, "end_s": i * 0.05 + 0.05, "kind": "content",
                        "title": "t", "purpose": "p", "beats": []} for i in range(1000)]
        self.assertEqual(self.departures(d), ["scenes: 1000 scenes, at most 12"])

    def test_departures_do_not_mask_rejections(self):
        d = valid()
        d["scenes"][1]["beats"] = ["00:10 — flashback"] * 9
        with self.assertRaises(S.SynthesisInvalid) as cm:
            S.parse_synthesis(json.dumps(d), CTX)
        self.assertIn("scenes[1].beats[0]: 00:10 is outside the scene", "\n".join(cm.exception.problems))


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

    def test_deeply_nested_array(self):
        self.assertInvalid("[" * 20000 + "]" * 20000, "the reply is nested too deeply to decode")

    def test_deeply_nested_object(self):
        self.assertInvalid('{"a": ' * 20000 + "1" + "}" * 20000, "the reply is nested too deeply to decode")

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
