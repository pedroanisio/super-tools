"""Named profiles store connection settings, never tokens."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from .client import JiraError, validate_confluence_url, validate_url

PROFILE_KEYS = ('url', 'email', 'project', 'confluence_url')
VALIDATORS = {'url': validate_url, 'confluence_url': validate_confluence_url}


@dataclass(frozen=True)
class Settings:
    """The connection one command runs with: option, then environment, then the selected profile."""

    url: str
    email: str
    project: str | None
    token: str
    confluence_url: str | None = None


def config_path(args: argparse.Namespace) -> Path:
    """--config, else JIRA_CONFIG, else $XDG_CONFIG_HOME/jira-cli/config.json (~/.config when unset)."""
    root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return Path(args.config or os.getenv('JIRA_CONFIG') or root / 'jira-cli' / 'config.json').expanduser()


def load(path: Path) -> dict[str, Any]:
    """The configuration at `path`, or an empty one when the file does not exist."""
    if not path.exists():
        return {'profiles': {}}
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or not isinstance(value.get('profiles'), dict):
        raise JiraError('Configuration must contain a profiles object.')
    return value


def save_profile(args: argparse.Namespace) -> dict[str, Any]:
    """Merge the given url/email/project/confluence_url into the selected profile and write the file atomically."""
    path = config_path(args)
    data = load(path)
    current = data['profiles'].get(args.profile, {})
    for key in PROFILE_KEYS:
        value = getattr(args, key)
        if value is not None:
            current[key] = VALIDATORS[key](value) if key in VALIDATORS else value
    if not current.get('url') or not current.get('email'):
        raise JiraError('configure requires --url and --email for a new profile.')
    # Copy only supported, non-secret settings.
    data['profiles'][args.profile] = {k: current[k] for k in PROFILE_KEYS if k in current}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.config-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return {'profile': args.profile, 'settings': data['profiles'][args.profile], 'config': str(path), 'token_saved': False}


def resolve(args: argparse.Namespace) -> Settings:
    """The settings for this run; the token comes from JIRA_API_TOKEN (else ATLASSIAN_API_TOKEN) or a hidden prompt on a terminal."""
    stored = load(config_path(args))['profiles'].get(args.profile, {})
    env = {'url': os.getenv('JIRA_URL'), 'email': os.getenv('JIRA_EMAIL') or os.getenv('ATLASSIAN_EMAIL'),
           'project': os.getenv('JIRA_PROJECT'), 'confluence_url': os.getenv('CONFLUENCE_URL')}
    value = {k: getattr(args, k, None) or env[k] or stored.get(k) for k in PROFILE_KEYS}
    if not value['url'] or not value['email']:
        raise JiraError('Configure a profile, or set JIRA_URL and JIRA_EMAIL.')
    validate_url(value['url'])
    if value['confluence_url']:
        validate_confluence_url(value['confluence_url'])
    token = os.getenv('JIRA_API_TOKEN') or os.getenv('ATLASSIAN_API_TOKEN')
    if not token:
        if not sys.stdin.isatty():
            raise JiraError('Set JIRA_API_TOKEN (or ATLASSIAN_API_TOKEN) for non-interactive use (also required with --body-file -).')
        token = getpass.getpass('Jira API token (hidden): ')
    if not token or not token.strip():
        raise JiraError('API token is required.')
    return Settings(url=value['url'], email=value['email'], project=value['project'], token=token.strip(),
                    confluence_url=value['confluence_url'])
