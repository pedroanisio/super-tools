"""deps.py reports a faster-whisper that cannot decode audio as broken, not ok.

faster-whisper 1.2.1 opens audio with ``av.open(..., metadata_errors="ignore")``;
PyAV 19 removed that argument. With av 19 installed, ``import faster_whisper``
still succeeds, so a check that only imports the module passes while every
transcription raises a TypeError, and the default ``auto`` scorer picks ASR
because the module is importable. The health check has to look at the av
version and actually decode a sample.

Nothing here depends on what av or faster-whisper is installed: the decision is
tested on injected probe results, and the probe itself runs against fake
``faster_whisper``/``av`` packages put first on PYTHONPATH.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import textwrap
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _deps() -> ModuleType:
    name = "ttsdialogue_deps_health"
    spec = importlib.util.spec_from_file_location(name, ROOT / "deps.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


deps = _deps()


def probe(fw: str | None = "1.2.1", av: str | None = "18.1.0", error: str | None = None):
    return deps.QaProbe(faster_whisper=fw, av=av, error=error)


# --- the decision, on injected probe results -------------------------------


def test_a_working_install_is_ok() -> None:
    state, detail = deps.qa_health(probe(av="18.1.0"))
    assert state == "ok"
    assert "1.2.1" in detail and "18.1.0" in detail


def test_no_faster_whisper_is_missing_not_broken() -> None:
    state, _ = deps.qa_health(probe(fw=None, av=None))
    assert state == "missing"


@pytest.mark.parametrize("version", ["19.0.0", "19.0.1", "20.1"])
def test_av_19_or_later_is_broken_even_when_the_decode_passed(version: str) -> None:
    state, detail = deps.qa_health(probe(av=version))
    assert state == "broken"
    assert f"av {version}" in detail
    assert "av>=11,<19" in detail
    assert "deps.py --qa" in detail


def test_av_older_than_11_is_broken() -> None:
    state, detail = deps.qa_health(probe(av="10.0.0"))
    assert state == "broken"
    assert "av 10.0.0" in detail


def test_faster_whisper_without_av_is_broken() -> None:
    state, detail = deps.qa_health(probe(av=None))
    assert state == "broken"
    assert "av is not installed" in detail


def test_an_import_or_decode_error_is_broken_and_quoted() -> None:
    err = "TypeError: open() got an unexpected keyword argument 'metadata_errors'"
    state, detail = deps.qa_health(probe(av="18.1.0", error=err))
    assert state == "broken"
    assert "metadata_errors" in detail


def test_an_unparseable_av_version_is_broken() -> None:
    state, detail = deps.qa_health(probe(av="not-a-version"))
    assert state == "broken"
    assert "not-a-version" in detail


# --- the probe's output is parsed strictly ---------------------------------


def test_parse_probe_reads_one_json_line() -> None:
    line = json.dumps({"faster_whisper": "1.2.1", "av": "18.1.0", "error": None})
    assert deps.parse_probe("noise from an import\n" + line + "\n") == probe()


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "not json",
        "[1, 2]",
        json.dumps({"faster_whisper": "1.2.1", "av": "18.1.0"}),
        json.dumps({"faster_whisper": "1.2.1", "av": "18.1.0", "error": None, "ok": True}),
        json.dumps({"faster_whisper": 1, "av": "18.1.0", "error": None}),
        json.dumps({"faster_whisper": "1.2.1", "av": ["18"], "error": None}),
        json.dumps({"faster_whisper": "1.2.1", "av": "18.1.0", "error": False}),
    ],
    ids=[
        "empty",
        "prose",
        "not-an-object",
        "missing-key",
        "unknown-key",
        "fw-not-str",
        "av-not-str",
        "error-not-str",
    ],
)
def test_parse_probe_rejects_malformed_output(stdout: str) -> None:
    with pytest.raises(deps.ProbeError):
        deps.parse_probe(stdout)


# --- the probe, run against fake packages ----------------------------------

FAKE_FASTER_WHISPER = """
import av

__version__ = "1.2.1"


def decode_audio(input_file, sampling_rate=16000, split_stereo=False):
    # The call faster-whisper 1.2.1 makes; a fake av 19 rejects the keyword.
    with av.open(input_file, mode="r", metadata_errors="ignore") as container:
        return container.samples()
"""

FAKE_AV_18 = """
__version__ = "18.1.0"


class _Container:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def samples(self):
        return [0.0] * 1600


def open(file, mode="r", metadata_errors="strict"):
    return _Container(file.read())
"""

FAKE_AV_19 = """
__version__ = "19.0.1"


def open(file, mode="r"):
    raise AssertionError("unreachable: faster-whisper passes metadata_errors")
"""


def _fake_site(tmp_path: Path, av_source: str | None, av_version: str | None) -> Path:
    site = tmp_path / "site"
    site.mkdir()
    (site / "faster_whisper").mkdir()
    (site / "faster_whisper" / "__init__.py").write_text(FAKE_FASTER_WHISPER)
    _dist_info(site, "faster_whisper", "1.2.1")
    if av_source is not None and av_version is not None:
        (site / "av").mkdir()
        (site / "av" / "__init__.py").write_text(textwrap.dedent(av_source))
        _dist_info(site, "av", av_version)
    return site


def _dist_info(site: Path, name: str, version: str) -> None:
    info = site / f"{name}-{version}.dist-info"
    info.mkdir()
    dist_name = name.replace("_", "-")
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
    )


def _env(site: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(site)
    env.pop("PYTHONHOME", None)
    return env


def test_probe_decodes_with_a_working_fake_install(tmp_path: Path) -> None:
    site = _fake_site(tmp_path, FAKE_AV_18, "18.1.0")
    result = deps.probe_qa(sys.executable, _env(site))
    assert result == deps.QaProbe(faster_whisper="1.2.1", av="18.1.0", error=None)
    assert deps.qa_health(result)[0] == "ok"


def test_probe_catches_the_av_19_decode_failure(tmp_path: Path) -> None:
    site = _fake_site(tmp_path, FAKE_AV_19, "19.0.1")
    result = deps.probe_qa(sys.executable, _env(site))
    assert result.faster_whisper == "1.2.1"
    assert result.av == "19.0.1"
    assert result.error is not None and "metadata_errors" in result.error
    state, detail = deps.qa_health(result)
    assert state == "broken"
    assert "metadata_errors" in detail


def test_probe_reports_faster_whisper_without_av(tmp_path: Path) -> None:
    site = _fake_site(tmp_path, None, None)
    # Hide any real av so the fake faster_whisper's import of it fails here.
    (site / "av.py").write_text("raise ImportError('av hidden by the test')\n")
    result = deps.probe_qa(sys.executable, _env(site))
    assert result.faster_whisper == "1.2.1"
    assert result.error is not None
    assert deps.qa_health(result)[0] == "broken"


def test_probe_reports_a_missing_faster_whisper(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        # Hide any real install from find_spec, as on a host without it.
        "import importlib.util as u\n"
        "_real = u.find_spec\n"
        "u.find_spec = lambda n, *a: None if n == 'faster_whisper' else _real(n, *a)\n"
    )
    result = deps.probe_qa(sys.executable, _env(site))
    assert result.faster_whisper is None
    assert deps.qa_health(result)[0] == "missing"


def test_a_probe_that_crashes_is_a_probe_error(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text("import os\nos._exit(3)\n")
    with pytest.raises(deps.ProbeError):
        deps.probe_qa(sys.executable, _env(site))


# --- what --check and the installer do with a broken install ---------------


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch):
    """A host with core and xtts present; the qa probe is set per test."""
    monkeypatch.setattr(deps, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(deps, "ffprobe_path", lambda: "/usr/bin/ffprobe")
    monkeypatch.setattr(deps, "has_module", lambda name: True)
    monkeypatch.setattr(deps, "ensure_venv", lambda: True)
    installs: list[tuple[str, ...]] = []

    def fake_install(packages: tuple[str, ...]) -> bool:
        installs.append(packages)
        return True

    monkeypatch.setattr(deps, "pip_install", fake_install)
    return installs


def _set_probe(monkeypatch: pytest.MonkeyPatch, *results) -> None:
    """probe_qa returns each result in turn, then keeps returning the last."""
    queue = list(results)

    def fake_probe(*args, **kwargs):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(deps, "probe_qa", fake_probe)


def test_check_passes_a_working_install(host, monkeypatch, capsys) -> None:
    _set_probe(monkeypatch, probe(av="18.1.0"))
    assert deps.main(["--check", "--qa"]) == 0
    out = capsys.readouterr().out
    assert "ready" in out and "broken" not in out


def test_check_fails_a_broken_install_and_says_why(host, monkeypatch, capsys) -> None:
    _set_probe(monkeypatch, probe(av="19.0.1"))
    assert deps.main(["--check", "--qa"]) == 1
    out = capsys.readouterr().out
    assert "broken" in out
    assert "av 19.0.1" in out
    assert "av>=11,<19" in out


def test_check_fails_a_broken_install_even_without_qa(host, monkeypatch, capsys) -> None:
    # The default `auto` scorer uses ASR whenever faster-whisper is importable,
    # so a broken install breaks default runs, not only --qa gate/best.
    _set_probe(monkeypatch, probe(av="19.0.1"))
    assert deps.main(["--check"]) == 1
    assert "deps.py --qa" in capsys.readouterr().out


def test_check_treats_a_failed_probe_as_broken(host, monkeypatch, capsys) -> None:
    def failing(*a, **k):
        raise deps.ProbeError("probe exited 3 with no output")

    monkeypatch.setattr(deps, "probe_qa", failing)
    assert deps.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "broken" in out and "probe exited 3" in out


def test_missing_faster_whisper_does_not_fail_check_without_qa(host, monkeypatch) -> None:
    _set_probe(monkeypatch, probe(fw=None, av=None))
    assert deps.main(["--check"]) == 0


def test_install_with_qa_reinstalls_a_broken_install(host, monkeypatch, capsys) -> None:
    _set_probe(monkeypatch, probe(av="19.0.1"), probe(av="18.1.0"))
    assert deps.main(["--qa"]) == 0
    assert host == [deps.QA_PACKAGES]
    assert "reinstall" in capsys.readouterr().out


def test_install_with_qa_fails_if_still_broken(host, monkeypatch) -> None:
    _set_probe(monkeypatch, probe(av="19.0.1"))
    assert deps.main(["--qa"]) == 1


def test_install_without_qa_leaves_it_alone_but_fails(host, monkeypatch, capsys) -> None:
    _set_probe(monkeypatch, probe(av="19.0.1"))
    assert deps.main([]) == 1
    assert host == []
    assert "deps.py --qa" in capsys.readouterr().out


def test_qa_packages_are_built_from_the_same_bounds_the_check_uses() -> None:
    assert f"av>={deps.AV_MIN},<{deps.AV_FIRST_BROKEN}" in deps.QA_PACKAGES
