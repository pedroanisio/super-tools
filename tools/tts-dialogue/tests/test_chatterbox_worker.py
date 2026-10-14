"""The Chatterbox worker, tested without torch, perth or any model: a fake model and a fake perth stand in."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from ttsdialogue import chatterbox_models as M

WORKER_PATH = Path(__file__).resolve().parent.parent / "src" / "ttsdialogue" / "chatterbox_worker.py"


class Real:
    """stand-in for perth.PerthImplicitWatermarker"""


class Dummy:
    """stand-in for perth.DummyWatermarker"""


def fake_perth(real: object = Real, dummy: object = Dummy) -> types.ModuleType:
    mod = types.ModuleType("perth")
    mod.PerthImplicitWatermarker = real  # type: ignore[attr-defined]
    mod.DummyWatermarker = dummy  # type: ignore[attr-defined]
    return mod


def load_worker(perth_mod: types.ModuleType | None) -> Any:
    """Import the worker as a bare script would, with ``perth`` replaced by ``perth_mod``."""
    saved = sys.modules.get("perth")
    if perth_mod is None:
        sys.modules.pop("perth", None)
    else:
        sys.modules["perth"] = perth_mod
    try:
        spec = importlib.util.spec_from_file_location("chatterbox_worker_under_test", WORKER_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is None:
            sys.modules.pop("perth", None)
        else:
            sys.modules["perth"] = saved


@pytest.fixture
def worker() -> Any:
    return load_worker(fake_perth())


class FakeModel:
    sr = 24000

    def __init__(self, fail: str | None = None):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail = fail

    def generate(self, text: str, **kw: Any) -> str:
        if self.fail:
            raise RuntimeError(self.fail)
        self.calls.append((text, kw))
        return "WAV:" + text


class TestWatermarkStaysOn:
    def test_importing_the_worker_does_not_swap_in_the_dummy(self):
        p = fake_perth()
        load_worker(p)
        assert p.PerthImplicitWatermarker is Real  # the old worker replaced it at import time

    def test_real_watermarker_is_accepted(self, worker: Any):
        assert worker.ensure_real_watermarker(fake_perth()) == "Real"

    def test_missing_real_watermarker_is_an_error_by_default(self, worker: Any):
        p = fake_perth(real=None)
        with pytest.raises(worker.WatermarkError, match="not available"):
            worker.ensure_real_watermarker(p)
        assert p.PerthImplicitWatermarker is None  # nothing was swapped behind the caller's back

    def test_dummy_in_the_real_slot_is_an_error_by_default(self, worker: Any):
        p = fake_perth(real=Dummy)
        with pytest.raises(worker.WatermarkError):
            worker.ensure_real_watermarker(p)

    def test_no_perth_package(self, worker: Any):
        with pytest.raises(worker.WatermarkError, match="not importable"):
            worker.ensure_real_watermarker(None)

    def test_the_dummy_is_installed_only_on_the_explicit_flag(self, worker: Any):
        p = fake_perth(real=None)
        assert worker.ensure_real_watermarker(p, allow_dummy=True) == "Dummy"
        assert p.PerthImplicitWatermarker is Dummy

    def test_the_flag_does_not_replace_a_working_real_watermarker(self, worker: Any):
        p = fake_perth()
        assert worker.ensure_real_watermarker(p, allow_dummy=True) == "Real"
        assert p.PerthImplicitWatermarker is Real

    def test_default_is_off_everywhere(self, worker: Any):
        import inspect

        assert inspect.signature(worker.ensure_real_watermarker).parameters["allow_dummy"].default is False
        assert worker.parse_args([]).allow_dummy_watermark is False
        assert worker.parse_args(["--allow-dummy-watermark"]).allow_dummy_watermark is True


class TestArgs:
    def test_defaults(self, worker: Any):
        a = worker.parse_args([])
        assert (a.device, a.model, a.load_only) == ("cuda", "pt-br", False)

    def test_model_and_load_only(self, worker: Any):
        a = worker.parse_args(["cpu", "--model", "base-v3", "--load-only"])
        assert (a.device, a.model, a.load_only) == ("cpu", "base-v3", True)

    def test_unknown_model_is_a_usage_error(self, worker: Any):
        with pytest.raises(SystemExit):
            worker.parse_args(["--model", "v2"])

    def test_models_module_is_loaded_by_path_not_through_the_package(self, worker: Any):
        assert worker.M.__name__ == "chatterbox_models"  # the isolated venv cannot import ttsdialogue
        assert worker.M.MODELS.keys() == M.MODELS.keys()


def run(worker: Any, lines: list[str], model: FakeModel, spec_key: str = "pt-br") -> tuple[list[str], list[tuple[Any, Any, str]]]:
    out = io.StringIO()
    written: list[tuple[Any, Any, str]] = []
    worker.serve(lines, out, model, worker.M.MODELS[spec_key], lambda wav, sr, path: written.append((wav, sr, path)))
    return out.getvalue().splitlines(), written


def req(**kw: Any) -> str:
    base = {"text": "Olá, mundo.", "language_id": "pt", "ref": "ref.wav", "out": "o.wav"}
    return json.dumps({**base, **kw})


class TestServe:
    def test_one_turn(self, worker: Any):
        m = FakeModel()
        replies, written = run(worker, [req()], m)
        assert replies == ["OK"]
        assert written == [("WAV:Olá, mundo.", 24000, "o.wav")]
        assert m.calls == [("Olá, mundo.", {"language_id": "pt", "audio_prompt_path": "ref.wav"})]

    def test_language_tag_is_normalised(self, worker: Any):
        m = FakeModel()
        assert run(worker, [req(language_id="pt-BR")], m)[0] == ["OK"]
        assert m.calls[0][1]["language_id"] == "pt"

    def test_optional_sampling_parameters_pass_through_as_floats(self, worker: Any):
        m = FakeModel()
        run(worker, [req(exaggeration=0.6, temperature="0.7", cfg_weight=0.4)], m)
        kw = m.calls[0][1]
        assert (kw["exaggeration"], kw["temperature"], kw["cfg_weight"]) == (0.6, 0.7, 0.4)

    def test_finetune_refuses_another_language_and_keeps_serving(self, worker: Any):
        m = FakeModel()
        replies, written = run(worker, [req(language_id="en"), req()], m)
        assert replies[0].startswith("ERR") and "speaks only" in replies[0]
        assert replies[1] == "OK" and len(written) == 1

    def test_base_model_accepts_other_languages(self, worker: Any):
        assert run(worker, [req(language_id="fr")], FakeModel(), "base-v3")[0] == ["OK"]

    def test_model_errors_become_one_err_line(self, worker: Any):
        replies, _ = run(worker, [req()], FakeModel(fail="max(): reduction dim 1\nboom" + "x" * 800))
        assert len(replies) == 1 and replies[0].startswith("ERR max(): reduction dim 1 boom")
        assert len(replies[0]) <= 504 and "\n" not in replies[0]

    def test_bad_json_and_missing_keys_do_not_kill_the_worker(self, worker: Any):
        replies, _ = run(worker, ["{not json", json.dumps({"text": "x"}), req()], FakeModel())
        assert [r.split()[0] for r in replies] == ["ERR", "ERR", "OK"]

    def test_blank_lines_are_skipped_and_quit_stops(self, worker: Any):
        m = FakeModel()
        replies, written = run(worker, ["", "  ", req(), json.dumps({"cmd": "quit"}), req()], m)
        assert replies == ["OK"] and len(written) == 1


class TestWatermarkApplied:
    def test_identical_output_means_no_watermark(self, worker: Any):
        tone = [0.1, -0.2, 0.3, 0.0] * 100
        r = worker.watermark_applied(tone, list(tone))
        assert r["max_abs_diff"] == 0.0 and r["snr_db"] == float("inf")

    def test_any_residual_is_reported_not_judged(self, worker: Any):
        tone = [0.2 * ((-1) ** i) for i in range(1000)]
        marked = [x + 0.0005 * ((-1) ** (i // 3)) for i, x in enumerate(tone)]
        r = worker.watermark_applied(tone, marked)
        assert r["max_abs_diff"] == pytest.approx(0.0005) and 40 < r["snr_db"] < 60
        loud = worker.watermark_applied(tone, [x + 0.05 for x in tone])      # a tone carries a loud residual: still "applied"
        assert loud["max_abs_diff"] > 0 and loud["snr_db"] < 20

    def test_empty_signal(self, worker: Any):
        with pytest.raises(worker.WatermarkError, match="empty"):
            worker.watermark_applied([], [])


class TestFetchFilesCacheLayout:
    """Downloads go to the Hugging Face hub cache; only the per-model link tree lives under the worker's cache."""

    def test_downloads_use_the_hub_cache_and_link_into_the_model_dir(
        self, worker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        hub_cache = tmp_path / "hf-hub"
        calls: list[dict[str, Any]] = []

        def hf_hub_download(**kw: Any) -> str:
            calls.append(kw)
            blob = hub_cache / kw["repo_id"] / kw["filename"]
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(b"w")
            return str(blob)

        def snapshot_download(**kw: Any) -> str:
            calls.append(kw)
            return str(hub_cache / "space")

        hub = types.ModuleType("huggingface_hub")
        hub.hf_hub_download = hf_hub_download  # type: ignore[attr-defined]
        hub.snapshot_download = snapshot_download  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "huggingface_hub", hub)

        spec = M.MODELS["pt-br"]
        ckpt, code_src = worker.fetch_files(spec, tmp_path / "worker-cache")

        assert calls and all("cache_dir" not in kw for kw in calls)
        assert ckpt == tmp_path / "worker-cache" / spec.key
        for f in spec.files():
            link = ckpt / f.local_name
            assert link.is_symlink() and link.resolve().is_relative_to(hub_cache)
        assert code_src == hub_cache / "space" / "chatterbox" / "src"

    def test_library_doc_names_the_hub_cache(self):
        library = (Path(__file__).resolve().parents[1] / "LIBRARY.md").read_text(encoding="utf-8")
        assert "Hugging Face hub cache" in library
        assert "caches downloads under `~/.cache/ttsdialogue/chatterbox`" not in library
