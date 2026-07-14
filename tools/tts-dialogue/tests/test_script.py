from __future__ import annotations

import json
from pathlib import Path

import pytest

from ttsdialogue.errors import ScriptError
from ttsdialogue.model import PauseDirective, PausePart, SoundPart, SpeechPart
from ttsdialogue.script import (
    ACRONYMS,
    clean_text,
    load_script,
    normalize_acronyms,
    parse_dialogue,
    parse_transcript,
)


class TestParseDialogue:
    def test_basic_turns_and_speaker_normalization(self):
        parsed = parse_dialogue("[Host]: Hello there.\n\n[guest] Hi!\n")
        turns = parsed.turns
        assert [t.speaker for t in turns] == ["host", "guest"]  # lowered
        assert turns[0].text == "Hello there."
        assert turns[1].text == "Hi!"  # colon optional
        assert parsed.warnings == []

    def test_multiline_continuation_until_blank_or_tag(self):
        parsed = parse_dialogue("[host]: Line one\n   continues here\n\n[guest]: Next.\n")
        assert parsed.turns[0].text == "Line one continues here"
        assert len(parsed.turns) == 2

    def test_comments_ignored(self):
        parsed = parse_dialogue("# note\n[host]: Hi.\n  # indented comment\n")
        assert len(parsed.turns) == 1

    def test_pause_directive_variants(self):
        for src in ("[pause: 1.5]", "[PAUSE=1.5]", "[pause 1.5]"):
            parsed = parse_dialogue(f"[host]: a.\n\n{src}\n\n[host]: b.\n")
            pauses = [i for i in parsed.items if isinstance(i, PauseDirective)]
            assert len(pauses) == 1 and pauses[0].seconds == 1.5

    def test_bare_pause_warns(self):
        parsed = parse_dialogue("[pause]\n[host]: hi.\n")
        assert any("bare [pause]" in w for w in parsed.warnings)

    def test_unknown_turn_style_warns_and_is_dropped(self):
        parsed = parse_dialogue("[host|nosuch]: hi there.\n")
        assert parsed.turns[0].style is None
        assert any("unknown turn style" in w for w in parsed.warnings)

    def test_text_before_tag_warns(self):
        parsed = parse_dialogue("stray text\n[host]: hi.\n")
        assert any("text before any [speaker] tag" in w for w in parsed.warnings)

    def test_inline_span_composes_with_turn_style(self):
        parsed = parse_dialogue("[host|calm]: start {slow}middle{/slow} end.\n")
        parts = [p for p in parsed.turns[0].parts if isinstance(p, SpeechPart)]
        assert [p.styles for p in parts] == [("calm",), ("calm", "slow"), ("calm",)]

    def test_nested_spans_and_implicit_close(self):
        parsed = parse_dialogue("[a]: one {loud}two {fast}three{/loud} four.\n")
        parts = [p for p in parsed.turns[0].parts if isinstance(p, SpeechPart)]
        # {/loud} implicitly closes the inner {fast}
        assert parts[1].styles == ("loud",)
        assert parts[2].styles == ("loud", "fast")
        assert parts[3].styles == ()

    def test_close_without_open_warns(self):
        parsed = parse_dialogue("[a]: hello {/loud} world.\n")
        assert any("without opening tag" in w for w in parsed.warnings)

    def test_unclosed_span_warns(self):
        parsed = parse_dialogue("[a]: hello {loud}world.\n")
        assert any("unclosed style span" in w for w in parsed.warnings)

    def test_unknown_style_stays_literal(self):
        parsed = parse_dialogue("[a]: hello {sparkle}world{/sparkle}.\n")
        assert parsed.turns[0].text == "hello {sparkle}world{/sparkle}."
        assert any("unknown style" in w for w in parsed.warnings)

    def test_known_sound_and_occurrence_rotation(self):
        parsed = parse_dialogue("[a]: (laugh) one.\n\n[b]: (laugh) two.\n")
        sounds = [p for t in parsed.turns for p in t.parts if isinstance(p, SoundPart)]
        assert [s.occurrence for s in sounds] == [0, 1]  # global rotation

    def test_unknown_parenthetical_stays_literal(self):
        parsed = parse_dialogue("[a]: sure (nervously) yes.\n")
        assert parsed.turns[0].text == "sure (nervously) yes."

    def test_inline_pause(self):
        parsed = parse_dialogue("[a]: wait (pause:0.6) done.\n")
        pauses = [p for p in parsed.turns[0].parts if isinstance(p, PausePart)]
        assert pauses and pauses[0].seconds == 0.6

    def test_punctuation_fragment_attaches_to_previous_speech(self):
        parsed = parse_dialogue("[a]: this is {loud}big{/loud}.\n")
        parts = [p for p in parsed.turns[0].parts if isinstance(p, SpeechPart)]
        assert parts[-1].text == "big."  # trailing "." merged, not synthesized alone

    def test_warnings_deduplicated(self):
        parsed = parse_dialogue("[a]: {x}one{x} {x}two{x}.\n")
        assert len([w for w in parsed.warnings if "unknown style {x}" in w]) == 1

    def test_speakers_in_first_appearance_order(self):
        parsed = parse_dialogue("[b]: one.\n\n[a]: two.\n\n[b]: three.\n")
        assert parsed.speakers == ["b", "a"]

    def test_empty_turn_dropped(self):
        parsed = parse_dialogue("[a]:\n\n[b]: real.\n")
        assert [t.speaker for t in parsed.turns] == ["b"]


class TestParseTranscript:
    def test_merges_consecutive_same_speaker(self):
        data = {
            "segments": [
                {"speaker": "Speaker A", "text": "one."},
                {"speaker": "Speaker A", "text": "two."},
                {"speaker": "Speaker B", "text": "three."},
            ]
        }
        parsed = parse_transcript(data)
        assert [t.speaker for t in parsed.turns] == ["speaker_a", "speaker_b"]
        assert parsed.turns[0].text == "one. two."

    def test_missing_speaker_defaults(self):
        parsed = parse_transcript({"segments": [{"text": "hello"}]})
        assert parsed.turns[0].speaker == "speaker_a"

    def test_empty_segments_skipped(self):
        parsed = parse_transcript({"segments": [{"text": "  "}, {"text": "kept"}]})
        assert len(parsed.turns) == 1

    def test_no_segments_raises(self):
        with pytest.raises(ScriptError, match="segments"):
            parse_transcript({"language": "en"})


class TestLoadScript:
    def test_auto_dispatch_json(self, tmp_path: Path):
        f = tmp_path / "t.json"
        f.write_text(json.dumps({"segments": [{"text": "hi"}]}))
        assert load_script(f).turns[0].text == "hi"

    def test_auto_dispatch_dialogue(self, tmp_path: Path):
        f = tmp_path / "s.txt"
        f.write_text("[a]: hi.\n")
        assert load_script(f).turns[0].speaker == "a"

    def test_forced_dialogue_on_json_suffix(self, tmp_path: Path):
        f = tmp_path / "weird.json"
        f.write_text("[a]: hi.\n")
        assert load_script(f, input_format="dialogue").turns[0].speaker == "a"

    def test_invalid_json_raises(self, tmp_path: Path):
        f = tmp_path / "bad.json"
        f.write_text("{nope")
        with pytest.raises(ScriptError, match="invalid JSON"):
            load_script(f)

    def test_missing_file_raises(self, tmp_path: Path):
        with pytest.raises(ScriptError, match="cannot read"):
            load_script(tmp_path / "absent.txt")


class TestCleanText:
    def test_typography(self):
        assert clean_text("‘a’ “b” c… d—e") == "'a' \"b\" c... d, e"

    def test_markdown_stripped(self):
        assert clean_text("**bold** *it* _under_ `code`") == "bold it under code"

    def test_whitespace_and_punct_spacing(self):
        assert clean_text("a  b ,  c .") == "a b, c."

    def test_snake_case_not_mangled(self):
        assert clean_text("use voice_cache_key here") == "use voice_cache_key here"


class TestNormalizeAcronyms:
    def test_spells_initialisms(self):
        assert normalize_acronyms("AI is here", ACRONYMS) == "A.I. is here"

    def test_longest_key_wins(self):
        assert normalize_acronyms("OpenAI ships", ACRONYMS) == "Open A.I. ships"

    def test_plural_preserved(self):
        assert normalize_acronyms("two APIs", ACRONYMS) == "two A.P.I.s"

    def test_sentence_end_double_dot_collapsed(self):
        assert normalize_acronyms("I love AI.", ACRONYMS) == "I love A.I."

    def test_ellipsis_untouched(self):
        assert normalize_acronyms("well...", ACRONYMS) == "well..."

    def test_case_sensitive(self):
        assert normalize_acronyms("ai lowercase", ACRONYMS) == "ai lowercase"

    def test_none_mapping_passthrough(self):
        assert normalize_acronyms("AI", None) == "AI"
