"""The Chatterbox v3 registry: model choice, pins, and the torch-free checkpoint check."""
from __future__ import annotations

import json
import re
import struct
from pathlib import Path

import pytest

from ttsdialogue import chatterbox_models as M
from ttsdialogue.errors import EngineError


def write_safetensors(path: Path, shapes: dict[str, list[int]], metadata: dict[str, str] | None = None) -> Path:
    """A real .safetensors header (no tensor data needed: the check reads the header only)."""
    header: dict[str, object] = {n: {"dtype": "F32", "shape": s, "data_offsets": [0, 0]} for n, s in shapes.items()}
    if metadata:
        header["__metadata__"] = metadata
    body = json.dumps(header).encode()
    path.write_bytes(struct.pack("<Q", len(body)) + body)
    return path


GOOD = {"text_emb.weight": [2454, 1024], "text_head.weight": [2454, 1024], "speech_emb.weight": [8194, 1024], "speech_head.weight": [8194, 1024]}


class TestRegistry:
    def test_two_models(self):
        assert set(M.MODELS) == {"pt-br", "base-v3"}
        assert M.MODEL_CHOICES == ("auto", "pt-br", "base-v3")

    def test_pt_br_files_come_from_the_finetune_repo_and_v3_s3gen(self):
        m = M.MODELS["pt-br"]
        assert m.t3.repo == "ResembleAI/Chatterbox-Multilingual-pt-br"
        assert (m.t3.filename, m.s3gen.filename) == ("t3_pt_br.safetensors", "s3gen_v3.pt")
        assert m.tokenizer.filename == "grapheme_mtl_merged_expanded_v1.json"
        assert m.text_vocab == 2454

    def test_base_model_uses_the_v3_checkpoint(self):
        m = M.MODELS["base-v3"]
        assert m.t3.repo == "ResembleAI/chatterbox"
        assert (m.t3.filename, m.s3gen.filename) == ("t3_mtl23ls_v3.safetensors", "s3gen_v3.pt")
        assert "v2" not in m.t3.filename and m.s3gen.filename != "s3gen.pt"

    def test_every_download_is_pinned_to_a_full_commit(self):
        for m in M.MODELS.values():
            for f in m.files():
                assert re.fullmatch(r"[0-9a-f]{40}", f.revision), (m.key, f)
        assert re.fullmatch(r"[0-9a-f]{40}", M.CODE_REVISION)

    def test_voice_encoder_and_conds_come_from_the_base_repo(self):
        for m in M.MODELS.values():
            assert (m.voice_encoder.repo, m.conds.repo) == ("ResembleAI/chatterbox",) * 2

    def test_files_listing(self):
        names = [f.local_name for f in M.MODELS["pt-br"].files()]
        assert names == ["t3_pt_br.safetensors", "s3gen_v3.pt", "grapheme_mtl_merged_expanded_v1.json", "ve.pt", "conds.pt"]


class TestResolve:
    @pytest.mark.parametrize("lang", ["pt", "pt-BR", "pt_br", "PT"])
    def test_auto_picks_the_finetune_for_portuguese(self, lang: str):
        assert M.resolve_model("auto", lang).key == "pt-br"

    @pytest.mark.parametrize("lang", ["en", "fr", "ja"])
    def test_auto_picks_base_otherwise(self, lang: str):
        assert M.resolve_model("auto", lang).key == "base-v3"

    def test_explicit_base_speaks_portuguese_too(self):
        assert M.resolve_model("base-v3", "pt").supports("pt")

    def test_explicit_finetune_refuses_another_language(self):
        with pytest.raises(EngineError, match="speaks only"):
            M.resolve_model("pt-br", "en")

    def test_unknown_choice(self):
        with pytest.raises(EngineError, match="unknown chatterbox model"):
            M.resolve_model("v9", "pt")

    def test_language_support(self):
        assert M.MODELS["pt-br"].supports("pt-BR") and not M.MODELS["pt-br"].supports("es")
        assert M.MODELS["base-v3"].supports("anything")


class TestCheckpointHeader:
    def test_reads_a_header(self, tmp_path: Path):
        h = M.read_safetensors_header(write_safetensors(tmp_path / "t.safetensors", GOOD, {"label": "pt_br"}))
        assert h["text_emb.weight"]["shape"] == [2454, 1024]  # type: ignore[index]
        assert h["__metadata__"] == {"label": "pt_br"}

    def test_good_t3_passes_and_returns_evidence(self, tmp_path: Path):
        ev = M.check_t3_header(write_safetensors(tmp_path / "t.safetensors", GOOD, {"source_step": "137400"}), M.MODELS["pt-br"])
        assert ev["shapes"]["text_emb.weight"] == [2454, 1024]  # type: ignore[index]
        assert ev["metadata"] == {"source_step": "137400"}

    def test_the_old_704_token_english_vocabulary_is_refused(self, tmp_path: Path):
        shapes = {**GOOD, "text_emb.weight": [704, 1024], "text_head.weight": [704, 1024]}
        p = write_safetensors(tmp_path / "t3_cfg.safetensors", shapes)
        with pytest.raises(EngineError, match=r"t3_cfg\.safetensors does not match model 'pt-br'.*704.*2454"):
            M.check_t3_header(p, M.MODELS["pt-br"])

    def test_wrong_speech_vocabulary(self, tmp_path: Path):
        p = write_safetensors(tmp_path / "t.safetensors", {**GOOD, "speech_emb.weight": [6561, 1024]})
        with pytest.raises(EngineError, match="speech_emb.weight has 6561"):
            M.check_t3_header(p, M.MODELS["base-v3"])

    def test_not_a_t3_checkpoint(self, tmp_path: Path):
        p = write_safetensors(tmp_path / "x.safetensors", {"foo": [1]})
        with pytest.raises(EngineError, match="not a Chatterbox T3"):
            M.check_t3_header(p, M.MODELS["pt-br"])

    def test_truncated_and_garbage_files(self, tmp_path: Path):
        short = tmp_path / "short"
        short.write_bytes(b"abc")
        with pytest.raises(EngineError, match="too short"):
            M.read_safetensors_header(short)
        cut = tmp_path / "cut"
        cut.write_bytes(struct.pack("<Q", 500) + b"{}")
        with pytest.raises(EngineError, match="truncated"):
            M.read_safetensors_header(cut)
        huge = tmp_path / "huge"
        huge.write_bytes(struct.pack("<Q", 1 << 40))
        with pytest.raises(EngineError, match="implausible"):
            M.read_safetensors_header(huge)
        junk = tmp_path / "junk"
        junk.write_bytes(struct.pack("<Q", 4) + b"nope")
        with pytest.raises(EngineError, match="not JSON"):
            M.read_safetensors_header(junk)
