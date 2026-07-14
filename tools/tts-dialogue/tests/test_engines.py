from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeEngine
from ttsdialogue.engines import (
    CHATTERBOX_PYTHON_ENV,
    ChatterboxEngine,
    Engine,
    F5Engine,
    XTTSEngine,
    available_engines,
    make_engine,
    register_engine,
)
from ttsdialogue.errors import EngineError, VoiceError


class TestRegistry:
    def test_builtins_registered(self):
        assert {"xtts", "f5", "chatterbox"} <= set(available_engines())

    def test_unknown_engine(self):
        with pytest.raises(EngineError, match="unknown engine"):
            make_engine("nope")

    def test_register_custom(self):
        register_engine("fake-reg", lambda device="auto", **_: FakeEngine(device))
        eng = make_engine("fake-reg", device="cpu")
        assert isinstance(eng, FakeEngine) and eng.device == "cpu"

    def test_make_engine_is_cheap(self):
        # No model load, no heavy imports at construction time.
        eng = make_engine("xtts")
        assert isinstance(eng, XTTSEngine)

    def test_f5_opts_passthrough(self):
        eng = make_engine("f5", f5_ckpt="/tmp/m.pt", f5_arch="F5TTS_Base")
        assert isinstance(eng, F5Engine)
        assert eng.ckpt_file == "/tmp/m.pt"
        assert eng.model_name == "F5TTS_Base"


class TestXTTSValidation:
    def test_missing_reference_rejected_any_audio_suffix(self, tmp_path: Path):
        eng = XTTSEngine()
        for suffix in (".wav", ".mp3", ".flac"):
            with pytest.raises(VoiceError, match="not found"):
                eng.validate_voice(str(tmp_path / f"absent{suffix}"))

    def test_builtin_name_accepted_preload(self):
        XTTSEngine().validate_voice("Andrew Chipper")  # no raise

    def test_existing_reference_accepted(self, tmp_path: Path):
        ref = tmp_path / "me.wav"
        ref.write_bytes(b"x")
        XTTSEngine().validate_voice(str(ref))

    def test_voice_kwargs_reference_vs_speaker(self, tmp_path: Path):
        eng = XTTSEngine()
        ref = tmp_path / "me.mp3"
        ref.write_bytes(b"x")
        assert "speaker_wav" in eng._voice_kwargs(str(ref))
        assert eng._voice_kwargs("Andrew Chipper") == {"speaker": "Andrew Chipper"}


class TestCloneOnlyValidation:
    @pytest.mark.parametrize("engine_cls", [F5Engine, ChatterboxEngine])
    def test_requires_existing_file(self, engine_cls: type[Engine], tmp_path: Path):
        eng = engine_cls()
        with pytest.raises(VoiceError, match="clone-only"):
            eng.validate_voice("Andrew Chipper")
        ref = tmp_path / "ref.wav"
        ref.write_bytes(b"x")
        eng.validate_voice(str(ref))  # no raise


class TestChatterboxPythonResolution:
    def test_explicit_wins(self, tmp_path: Path):
        py = tmp_path / "python"
        eng = ChatterboxEngine(venv_python=py)
        assert eng._py == py

    def test_env_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        py = tmp_path / "envpython"
        monkeypatch.setenv(CHATTERBOX_PYTHON_ENV, str(py))
        assert ChatterboxEngine()._py == py

    def test_default_under_cwd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv(CHATTERBOX_PYTHON_ENV, raising=False)
        monkeypatch.chdir(tmp_path)
        assert ChatterboxEngine()._py == tmp_path / ".venv-chatterbox" / "bin" / "python"

    def test_missing_interpreter_load_error(self, tmp_path: Path):
        from ttsdialogue.errors import DependencyError

        eng = ChatterboxEngine(venv_python=tmp_path / "nope")
        with pytest.raises(DependencyError, match="isolated venv"):
            eng.load()


class TestEngineBase:
    def test_context_manager_closes(self):
        eng = FakeEngine()
        with eng:
            pass
        assert eng.closed

    def test_synth_before_load_errors(self):
        with pytest.raises(EngineError, match="not loaded"):
            XTTSEngine().synth("hi", "Alpha", "en", 1.0, Path("/tmp/x.wav"))
