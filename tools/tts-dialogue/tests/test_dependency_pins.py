"""Every declaration that installs faster-whisper also keeps PyAV below 19.

faster-whisper 1.2.1 opens audio with ``av.open(..., metadata_errors="ignore")``
and declares only ``av>=11``. PyAV 19.0.0 removed the ``metadata_errors``
argument, so with it every transcription fails with a TypeError before the model
runs, and --qa gate/best cannot score a single take. Whatever installs
faster-whisper for this tool has to cap av itself.
"""

from __future__ import annotations

import importlib.util
import shlex
import sys
from pathlib import Path
from types import ModuleType

import pytest
from packaging.requirements import Requirement

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest itself depends on tomli below 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]

FIRST_BROKEN_AV = "19.0.0"
KNOWN_GOOD_AV = ("11.0.0", "13.1.0", "18.1.0")


def _deps() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ttsdialogue_deps", ROOT / "deps.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["ttsdialogue_deps"] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


def _assert_av_capped(requirements: list[str], where: str) -> None:
    parsed = {Requirement(r).name.lower(): Requirement(r) for r in requirements}
    assert "faster-whisper" in parsed, f"{where}: no faster-whisper in {requirements}"
    av = parsed.get("av")
    assert av is not None, f"{where}: installs faster-whisper with no cap on av"
    assert not av.specifier.contains(FIRST_BROKEN_AV), (
        f"{where}: av{av.specifier} admits {FIRST_BROKEN_AV}, which faster-whisper "
        "cannot open audio with"
    )
    for good in KNOWN_GOOD_AV:
        assert av.specifier.contains(good), f"{where}: av{av.specifier} excludes {good}"


def _extras_with_whisper() -> dict[str, list[str]]:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        extras = tomllib.load(fh)["project"]["optional-dependencies"]
    return {
        name: reqs
        for name, reqs in extras.items()
        if any(Requirement(r).name.lower() == "faster-whisper" for r in reqs)
    }


def test_the_extras_that_install_faster_whisper_are_found() -> None:
    # Guards the parametrization below from silently running over nothing.
    assert set(_extras_with_whisper()) >= {"f5", "qa"}


@pytest.mark.parametrize("extra", ["f5", "qa"])
def test_pyproject_extra_caps_av(extra: str) -> None:
    _assert_av_capped(_extras_with_whisper()[extra], f"pyproject [{extra}]")


def test_deps_qa_install_caps_av() -> None:
    _assert_av_capped(list(_deps().QA_PACKAGES), "deps.py QA_PACKAGES")


def test_requirements_install_line_caps_av() -> None:
    lines = [
        ln
        for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if "faster-whisper" in ln and "pip install" in ln
    ]
    assert lines, "requirements.txt no longer documents the faster-whisper install"
    for line in lines:
        words = shlex.split(line.split("pip install", 1)[1])
        _assert_av_capped([w for w in words if not w.startswith("-")], "requirements.txt")


def test_the_check_rejects_an_uncapped_declaration() -> None:
    # The helper above can fail: the declarations as they were before the cap.
    with pytest.raises(AssertionError, match="no cap on av"):
        _assert_av_capped(["f5-tts>=1.0", "faster-whisper>=1.0"], "old")
    with pytest.raises(AssertionError, match=r"admits 19\.0\.0"):
        _assert_av_capped(["faster-whisper>=1.0", "av>=11"], "old")
