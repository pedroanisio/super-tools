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
from ttsdialogue.errors import EngineError, SynthesisError, VoiceError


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

    def test_missing_interpreter_error_names_the_v3_stack(self, tmp_path: Path):
        # The chatterbox-tts wheel cannot load the v3 checkpoints the worker uses,
        # so the remedy must point at the pinned v3 stack, not at that wheel.
        from ttsdialogue.errors import DependencyError

        eng = ChatterboxEngine(venv_python=tmp_path / "nope")
        with pytest.raises(DependencyError) as exc:
            eng.load()
        msg = str(exc.value)
        assert "chatterbox-v3-requirements.txt" in msg
        assert "--python 3.11" in msg
        assert "pip install --python .venv-chatterbox/bin/python chatterbox-tts" not in msg
        assert "--python 3.12" not in msg

    def test_missing_interpreter_remedy_works_from_any_cwd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        # The default lookup is under the cwd, but the requirements file lives next
        # to the tool: the remedy names both absolutely, so following it from the
        # invoking directory creates the venv the lookup will then find.
        from ttsdialogue import engines
        from ttsdialogue.errors import DependencyError

        monkeypatch.delenv(CHATTERBOX_PYTHON_ENV, raising=False)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(DependencyError) as exc:
            ChatterboxEngine().load()
        msg = str(exc.value)
        venv = tmp_path / ".venv-chatterbox"
        reqs = Path(engines.__file__).resolve().parents[2] / "chatterbox-v3-requirements.txt"
        assert reqs.is_file()
        assert f"uv venv {venv} --python 3.11" in msg
        assert f"--python {venv / 'bin' / 'python'} " in msg
        assert f"-r {reqs}" in msg


class TestEngineBase:
    def test_context_manager_closes(self):
        eng = FakeEngine()
        with eng:
            pass
        assert eng.closed

    def test_synth_before_load_errors(self):
        with pytest.raises(EngineError, match="not loaded"):
            XTTSEngine().synth("hi", "Alpha", "en", 1.0, Path("/tmp/x.wav"))


FAKE_WORKER = """
import json, sys
argv_log = sys.argv[1:]
mode = [a for a in argv_log if a.startswith("--fail=")]
report = {"model": argv_log[argv_log.index("--model") + 1], "argv": argv_log, "watermarker": "PerthImplicitWatermarker"}
if mode and mode[0] == "--fail=load":
    print("ERR the real watermarker is not available", flush=True)
    sys.exit(3)
print("READY " + json.dumps(report), flush=True)
import wave
log = open(sys.argv[0] + ".requests", "a")
for line in sys.stdin:
    req = json.loads(line)
    if req.get("cmd") == "quit":
        break
    log.write(json.dumps(req["text"]) + "\\n"); log.flush()
    if req["text"].startswith("FAIL"):
        print("ERR boom", flush=True)
        continue
    n = 2400 * max(1, len(req["text"]) // 10)          # 0.1 s per ten characters at 24 kHz
    with wave.open(req["out"], "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b"\\x01\\x00" * n)
    print("OK", flush=True)
"""


@pytest.fixture
def fake_worker(tmp_path: Path) -> Path:
    p = tmp_path / "fake_worker.py"
    p.write_text(FAKE_WORKER)
    return p


def engine_with_fake_worker(tmp_path: Path, fake: Path, **kw):
    import sys

    eng = ChatterboxEngine(venv_python=sys.executable, **kw)
    eng._worker = fake
    return eng


class TestChatterboxModelSelection:
    def test_portuguese_auto_selects_the_brazilian_finetune(self):
        eng = ChatterboxEngine(language="pt")
        assert eng.model.key == "pt-br" and eng.languages == {"pt"}

    def test_english_auto_selects_base_v3_with_all_languages(self):
        eng = ChatterboxEngine(language="en")
        assert eng.model.key == "base-v3" and {"pt", "en", "fr"} <= eng.languages

    def test_explicit_model_wins_over_auto(self):
        assert ChatterboxEngine(model="base-v3", language="pt").model.key == "base-v3"

    def test_finetune_with_another_language_is_refused_at_construction(self):
        with pytest.raises(EngineError, match="speaks only"):
            ChatterboxEngine(model="pt-br", language="en")

    def test_make_engine_passes_the_options(self):
        eng = make_engine("chatterbox", chatterbox_model="base-v3", language="pt", chatterbox_allow_dummy_watermark=True)
        assert (eng.model.key, eng.allow_dummy_watermark) == ("base-v3", True)  # type: ignore[attr-defined]

    def test_the_watermark_is_on_by_default(self):
        eng = ChatterboxEngine(language="pt")
        assert eng.allow_dummy_watermark is False
        assert "--allow-dummy-watermark" not in eng._worker_command("cpu")
        assert make_engine("chatterbox", language="pt").allow_dummy_watermark is False  # type: ignore[attr-defined]

    def test_worker_command(self):
        cmd = ChatterboxEngine(language="pt", allow_dummy_watermark=True)._worker_command("cpu")
        assert cmd[2:] == ["cpu", "--model", "pt-br", "--allow-dummy-watermark"]


class TestChatterboxWorkerProtocol:
    def test_load_reads_the_report_and_synth_round_trips(self, tmp_path: Path, fake_worker: Path):
        eng = engine_with_fake_worker(tmp_path, fake_worker, language="pt", device="cpu")
        try:
            eng.load()
            assert eng.load_report["model"] == "pt-br"
            assert eng.load_report["argv"][1:3] == ["cpu", "--model"] or "--model" in eng.load_report["argv"]  # type: ignore[operator]
            ref = tmp_path / "ref.wav"
            ref.write_bytes(b"x")
            eng.synth("Olá", str(ref), "pt", 1.0, tmp_path / "o.wav")
            with pytest.raises(SynthesisError, match="boom"):
                eng.synth("FAIL here", str(ref), "pt", 1.0, tmp_path / "o2.wav")
        finally:
            eng.close()

    def test_a_worker_that_refuses_to_load_is_an_engine_error_with_its_reason(self, tmp_path: Path, fake_worker: Path):
        import sys

        eng = ChatterboxEngine(venv_python=sys.executable, language="pt", device="cpu")
        eng._worker = fake_worker
        eng._worker_command = lambda dev: [sys.executable, str(fake_worker), dev, "--model", "pt-br", "--fail=load"]  # type: ignore[method-assign]
        with pytest.raises(EngineError, match="real watermarker is not available"):
            eng.load()


class TestChatterboxChunking:
    LONG = ("Na Câmara, o PL elegeu 121 de 513 deputados. A federação PT, PCdoB e PV tem 88. A federação União e PP tem 87. "
            "No Senado, 54 cadeiras foram decididas agora e 27 seguem até 2031. Somando, o PL fica com 28, o PT com 9 e o MDB com 8. "
            "Para emendar a Constituição são necessários 308 deputados e 49 senadores.")

    def test_a_long_turn_goes_in_chunks_and_comes_back_as_one_wav(self, tmp_path: Path, fake_worker: Path):
        import json as _json
        import wave

        eng = engine_with_fake_worker(tmp_path, fake_worker, language="pt", device="cpu")
        ref = tmp_path / "ref.wav"
        ref.write_bytes(b"x")
        out = tmp_path / "turn.wav"
        try:
            eng.load()
            eng.synth(self.LONG, str(ref), "pt", 1.0, out)
        finally:
            eng.close()
        sent = [_json.loads(l) for l in Path(str(fake_worker) + ".requests").read_text().splitlines()]
        assert len(sent) == 2 and all(len(t) <= 300 for t in sent)
        assert " ".join(sent).replace("..", ".") .startswith("Na Câmara") and "121 de 513" in sent[0]
        with wave.open(str(out), "rb") as w:
            n = w.getnframes()
        per = [2400 * max(1, len(t) // 10) for t in sent]
        assert n == sum(per) + int(round(0.18 * 24000))        # both chunks plus one 0.18 s pause

    def test_a_short_turn_is_one_request(self, tmp_path: Path, fake_worker: Path):
        eng = engine_with_fake_worker(tmp_path, fake_worker, language="pt", device="cpu")
        ref = tmp_path / "ref.wav"
        ref.write_bytes(b"x")
        try:
            eng.load()
            eng.synth("Olá, mundo", str(ref), "pt", 1.0, tmp_path / "o.wav")
        finally:
            eng.close()
        assert len(Path(str(fake_worker) + ".requests").read_text().splitlines()) == 1

    def test_a_failing_chunk_fails_the_turn(self, tmp_path: Path, fake_worker: Path):
        eng = engine_with_fake_worker(tmp_path, fake_worker, language="pt", device="cpu")
        ref = tmp_path / "ref.wav"
        ref.write_bytes(b"x")
        try:
            eng.load()
            with pytest.raises(SynthesisError, match="boom"):
                eng.synth("FAIL " + self.LONG, str(ref), "pt", 1.0, tmp_path / "o.wav")
        finally:
            eng.close()


class TestJoinWavs:
    def test_format_mismatch_is_an_error(self, tmp_path: Path):
        import wave

        from ttsdialogue.engines import join_wavs

        for name, rate in (("a.wav", 24000), ("b.wav", 16000)):
            with wave.open(str(tmp_path / name), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(b"\x00\x00" * 100)
        with pytest.raises(SynthesisError, match="different wav format"):
            join_wavs([tmp_path / "a.wav", tmp_path / "b.wav"], tmp_path / "o.wav", 0.1)
