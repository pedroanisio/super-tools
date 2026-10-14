"""Run options for the vaults frontend, read from the environment.

Kept free of Flask imports so the parsing rules can be exercised without the
frontend's requirements installed.

    VAULTS_DEBUG   Flask/Werkzeug debug mode (default: off). Accepts
                   1/true/yes/on or 0/false/no/off, case-insensitive; unset
                   or empty means off. Any other value raises ConfigError.
    PORT           port for `python -m frontend.app` (default: 5000), an
                   integer in 1..65535.

Debug mode turns on the Werkzeug interactive debugger, which executes
arbitrary Python for anyone who can reach the port. Enable it only on a
loopback-bound development server.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypedDict

DEBUG_VAR = "VAULTS_DEBUG"
PORT_VAR = "PORT"
DEFAULT_PORT = 5000

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """An environment variable holds a value the frontend cannot interpret."""


class RunOptions(TypedDict):
    debug: bool
    port: int


def debug_enabled(environ: Mapping[str, str]) -> bool:
    """Return the debug flag from VAULTS_DEBUG; unset or empty means off."""
    raw = environ.get(DEBUG_VAR)
    if raw is None:
        return False
    value = raw.strip().lower()
    if value == "" or value in _FALSE:
        return False
    if value in _TRUE:
        return True
    raise ConfigError(
        f"{DEBUG_VAR}={raw!r} is not a recognized boolean; "
        f"use one of {sorted(_TRUE)} to enable or {sorted(_FALSE)} to disable"
    )


def _port(environ: Mapping[str, str]) -> int:
    raw = environ.get(PORT_VAR)
    if raw is None:
        return DEFAULT_PORT
    try:
        port = int(raw.strip())
    except ValueError:
        raise ConfigError(f"{PORT_VAR}={raw!r} is not an integer") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"{PORT_VAR}={raw!r} is outside 1..65535")
    return port


def run_options(environ: Mapping[str, str]) -> RunOptions:
    """Keyword arguments for `Flask.run` when the app is launched directly."""
    return {"debug": debug_enabled(environ), "port": _port(environ)}
