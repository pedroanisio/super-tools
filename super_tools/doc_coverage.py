"""Env-var and flag coverage of tool manpages.

Two checks, both static (no tool is ever executed):

* env   — every environment variable a tool's code reads is named in the
          ENVIRONMENT section of its MANPAGE, or carries an explicit allowance
          (with a reason) in the policy.
* flags — every command-line flag a tool's code defines is named in its
          SYNOPSIS, or in an OPTIONS or COMMANDS section of its MANPAGE.

A tool is an executable in bin/; its code is bin/<tool> plus every source file
under tools/<tool>/ except tests, dependency and build directories, and the
paths the policy excludes with a reason. A file the policy assigns to another
tool (ForeignSource: a second launcher whose entry point lives in this tool's
directory) is scanned for that tool instead.

Reads are collected per language:

* Python  — AST: os.getenv, os.environ.get/.setdefault, os.environ[...] (load),
            `... in os.environ`, including aliased imports; module-level string
            constants are resolved.
* Shell   — an uppercase $NAME / ${NAME...} whose first event in the file is a
            reference, not an assignment (single quotes, quoted heredocs and
            comments are skipped).
* Rust    — env::var / env::var_os with a literal or a `const &str`, and clap's
            `env = "NAME"`; #[cfg(test)] modules are skipped.
* TS/JS   — process.env.NAME, process.env["NAME"] and destructuring from
            process.env, also through a file-level alias of it
            (`const env = o.env ?? process.env;`); a bracket key that is a
            same-file string constant is resolved. Assignments and deletes are
            writes, not reads.

Scope: the env check inventories READS only. Variables a tool sets or removes
for the processes it starts are not collected here; a tool documents those in
its own ENVIRONMENT section and its own tests hold them there (govern's
manpage test checks every name its code reads or sets).

A read whose name cannot be resolved statically is a *dynamic* read. It fails
unless the policy declares it (DynamicEnvRead) together with the names it can
take; those names are then checked like literal reads.

Flags are collected from argparse add_argument calls, clap #[arg(...)]
attributes, hand-rolled Rust `"--flag" =>` match arms, and shell `case` arms.
When a flag has a long form, the long form must be documented; a short-only
flag must be documented as itself. An argparse spelling built from a loop over
a literal list (`for k in ("a", "b"): add_argument("--" + k)`) is resolved to
each value; any other computed spelling is a `flag-dynamic` finding, never
dropped.

Allowances, dynamic declarations, flag exemptions and excluded paths that no
longer match anything are reported as stale, so the policy cannot rot.

Usage: python -m super_tools.doc_coverage {env,flags} [--root DIR] [TOOL...]
Exit status: 0 no findings, 1 findings, 2 usage error.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .registry import _find_manpage, _manpage_text, _parse_sections, default_root

# --------------------------------------------------------------------------- types


@dataclass(frozen=True)
class EnvAllowance:
    """An env var a tool may read without naming it in its ENVIRONMENT section."""

    name: str
    reason: str
    tools: tuple[str, ...] = ()  # empty = applies to every tool
    doc: str | None = None  # repo-relative file that must document the name


@dataclass(frozen=True)
class DynamicEnvRead:
    """A read whose name is computed; `names` are the values it can take."""

    tool: str
    path: str  # repo-relative file holding the read
    expr: str  # the name expression, as the checker prints it
    names: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class FlagExemption:
    """A source file whose flags are not part of the tool's command line."""

    path: str  # repo-relative
    reason: str


@dataclass(frozen=True)
class ForeignSource:
    """A file under tools/<owner>/ that is the entry point of another launcher,
    TOOL: it is scanned for TOOL and against TOOL's manpage, not the owner's."""

    tool: str
    path: str  # repo-relative file
    reason: str


@dataclass(frozen=True)
class Policy:
    allowances: tuple[EnvAllowance, ...]
    dynamic: tuple[DynamicEnvRead, ...]
    flag_exemptions: tuple[FlagExemption, ...]
    excluded_paths: tuple[tuple[str, str], ...]  # (repo-relative prefix, reason)
    foreign_sources: tuple[ForeignSource, ...] = ()


@dataclass(frozen=True)
class EnvRead:
    tool: str
    name: str | None  # None = dynamic read
    path: str
    line: int
    expr: str


@dataclass(frozen=True)
class FlagDef:
    tool: str
    flag: str | None  # None = a spelling the checker cannot resolve
    path: str
    line: int
    expr: str = ""


@dataclass(frozen=True)
class Finding:
    tool: str
    kind: str  # env-undocumented | env-dynamic | flag-undocumented | flag-dynamic
    #            | allowlist-stale | allowlist-undocumented | no-manpage
    subject: str
    location: str


class UnknownToolError(KeyError):
    """A tool named on the command line has no executable in bin/."""


# ----------------------------------------------------------------- source discovery

SKIP_DIRS = frozenset({
    "tests", "test", "node_modules", "target", "vendor", ".venv", "venv",
    "__pycache__", "dist", "build", "examples", ".git",
})
TEST_FILE_RE = re.compile(r"^(test_.*\.py|.*_test\.py|conftest\.py|.*\.(test|spec)\.[cm]?[jt]s)$")
SUFFIX_LANG = {
    ".py": "py", ".rs": "rust", ".sh": "sh", ".bash": "sh",
    ".ts": "ts", ".mts": "ts", ".cts": "ts", ".js": "ts", ".mjs": "ts", ".cjs": "ts",
}


def _tools(root: Path) -> list[str]:
    bin_dir = root / "bin"
    if not bin_dir.is_dir():
        return []
    return sorted(p.name for p in bin_dir.iterdir() if p.is_file() and os.access(p, os.X_OK))


def _language(path: Path) -> str | None:
    if path.name.endswith(".d.ts"):
        return None
    lang = SUFFIX_LANG.get(path.suffix)
    if lang or path.suffix:
        return lang
    try:
        first = path.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
    except OSError:
        return None
    if not first.startswith("#!"):
        return None
    if "python" in first:
        return "py"
    if "node" in first:
        return "ts"
    if re.search(r"\b(ba|da|k)?sh\b", first):
        return "sh"
    return None


def _excluded(rel: str, policy: Policy) -> bool:
    return any(rel == p or rel.startswith(p.rstrip("/") + "/") for p, _ in policy.excluded_paths)


def source_files(root: Path, tool: str, policy: Policy) -> list[tuple[str, Path, str]]:
    """(repo-relative path, path, language) for every scanned file of TOOL."""
    out: list[tuple[str, Path, str]] = []
    launcher = root / "bin" / tool
    lang = _language(launcher)
    if lang:
        out.append((f"bin/{tool}", launcher, lang))
    claimed = {f.path for f in policy.foreign_sources}
    for f in policy.foreign_sources:
        path = root / f.path
        lang = _language(path) if f.tool == tool and path.is_file() else None
        if lang:
            out.append((f.path, path, lang))
    tool_dir = root / "tools" / tool
    if tool_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(tool_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fname in sorted(filenames):
                path = Path(dirpath) / fname
                rel = path.relative_to(root).as_posix()
                if (TEST_FILE_RE.match(fname) or _excluded(rel, policy) or rel in claimed
                        or not path.is_file()):
                    continue
                lang = _language(path)
                if lang:
                    out.append((rel, path, lang))
    return out


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


# ------------------------------------------------------------------- python (AST)


class _PyEnvVisitor(ast.NodeVisitor):
    def __init__(self, consts: dict[str, str]):
        self.consts = consts
        self.os_names: set[str] = set()
        self.environ_names: set[str] = set()
        self.getenv_names: set[str] = set()
        self.reads: list[tuple[str | None, int, str]] = []

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "os":
                self.os_names.add(alias.asname or "os")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "os":
            for alias in node.names:
                if alias.name == "environ":
                    self.environ_names.add(alias.asname or "environ")
                elif alias.name == "getenv":
                    self.getenv_names.add(alias.asname or "getenv")

    def _is_environ(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == "environ":
            return isinstance(node.value, ast.Name) and node.value.id in self.os_names
        return isinstance(node, ast.Name) and node.id in self.environ_names

    def _record(self, arg: ast.AST, line: int) -> None:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            self.reads.append((arg.value, line, repr(arg.value)))
        elif isinstance(arg, ast.Name) and arg.id in self.consts:
            self.reads.append((self.consts[arg.id], line, arg.id))
        else:
            self.reads.append((None, line, ast.unparse(arg)))

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        is_read = (
            (isinstance(func, ast.Attribute) and func.attr in ("get", "setdefault")
             and self._is_environ(func.value))
            or (isinstance(func, ast.Attribute) and func.attr == "getenv"
                and isinstance(func.value, ast.Name) and func.value.id in self.os_names)
            or (isinstance(func, ast.Name) and func.id in self.getenv_names)
        )
        if is_read and node.args:
            self._record(node.args[0], node.lineno)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Load) and self._is_environ(node.value):
            self._record(node.slice, node.lineno)
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        if (len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn))
                and self._is_environ(node.comparators[0])):
            self._record(node.left, node.lineno)
        self.generic_visit(node)


def _py_module_consts(tree: ast.Module) -> dict[str, str]:
    consts: dict[str, str] = {}
    for stmt in tree.body:
        target: ast.AST | None = None
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            target, value = stmt.target, stmt.value
        if (isinstance(target, ast.Name) and isinstance(value, ast.Constant)
                and isinstance(value.value, str)):
            consts[target.id] = value.value
    return consts


def _py_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))


def _py_env(path: Path) -> list[tuple[str | None, int, str]]:
    tree = _py_tree(path)
    visitor = _PyEnvVisitor(_py_module_consts(tree))
    # Imports first, so aliases are known wherever they are used.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            visitor.visit_Import(node)
        elif isinstance(node, ast.ImportFrom):
            visitor.visit_ImportFrom(node)
    visitor.visit(tree)
    return visitor.reads


class _PyFlagVisitor(ast.NodeVisitor):
    """add_argument spellings, resolving loop variables bound to literal lists.

    `for k in ("a", "b"): p.add_argument("--" + k)` defines --a and --b. A
    positional argument that is not a string literal, a loop variable over a
    literal list, or a `+` / f-string of those is collected as unresolved."""

    def __init__(self) -> None:
        self.bindings: list[dict[str, list[str]]] = [{}]
        self.flags: list[tuple[str | None, int, str]] = []

    def visit_For(self, node: ast.For) -> None:
        bound: dict[str, list[str]] = {}
        if (isinstance(node.target, ast.Name) and isinstance(node.iter, (ast.Tuple, ast.List))
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str)
                        for e in node.iter.elts)):
            bound[node.target.id] = [e.value for e in node.iter.elts]  # type: ignore[attr-defined]
        elif isinstance(node.target, ast.Name):
            bound[node.target.id] = []  # shadows an outer binding: unresolved here
        self.visit(node.iter)
        self.bindings.append(bound)
        for stmt in node.body:
            self.visit(stmt)
        self.bindings.pop()
        for stmt in node.orelse:
            self.visit(stmt)

    def _lookup(self, name: str) -> list[str] | None:
        for scope in reversed(self.bindings):
            if name in scope:
                return scope[name] or None
        return None

    def _values(self, node: ast.AST) -> list[str] | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = [node.left, node.right]
        elif isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.FormattedValue):
                    if v.conversion != -1 or v.format_spec is not None:
                        return None
                    parts.append(v.value)
                else:
                    parts.append(v)
        else:
            return None
        out = [""]
        for part in parts:
            vals = self._values(part)
            if vals is None:
                return None
            out = [a + b for a in out for b in vals]
        return out

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument":
            opts: list[str] = []
            for arg in node.args:
                vals = self._values(arg)
                if vals is None:
                    self.flags.append((None, node.lineno, ast.unparse(arg)))
                else:
                    opts.extend(vals)
            self.flags.extend((flag, node.lineno, flag) for flag in _required(opts))
        self.generic_visit(node)


def _py_flags(path: Path) -> list[tuple[str | None, int, str]]:
    """(flag, line, expr) per add_argument spelling; flag is None when the
    spelling cannot be resolved statically (expr is then its source)."""
    visitor = _PyFlagVisitor()
    visitor.visit(_py_tree(path))
    return visitor.flags


# --------------------------------------------------------------------------- shell

_SH_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SH_ASSIGN = re.compile(r"(?:^|[\s;&|(])(?:export\s+|readonly\s+|local\s+)?([A-Za-z_][A-Za-z0-9_]*)\+?=")
_SH_FOR = re.compile(r"\bfor\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\b")
_SH_READ = re.compile(r"\bread\s+((?:-[A-Za-z]+\s+(?:\S+\s+)?)*)([A-Za-z_][A-Za-z0-9_ ]*)")
_SH_GETOPTS = re.compile(r"\bgetopts\s+\S+\s+([A-Za-z_][A-Za-z0-9_]*)")
_SH_HEREDOC = re.compile(r"<<-?\s*(\\?)(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
# Variables bash sets itself (bash(1), Shell Variables); a script reading them
# reads the shell's state, not its caller's environment.
_SH_BUILTIN_VARS = frozenset({
    "BASH", "BASHPID", "BASH_ALIASES", "BASH_ARGC", "BASH_ARGV", "BASH_ARGV0", "BASH_CMDS",
    "BASH_COMMAND", "BASH_EXECUTION_STRING", "BASH_LINENO", "BASH_REMATCH", "BASH_SOURCE",
    "BASH_SUBSHELL", "BASH_VERSINFO", "BASH_VERSION", "DIRSTACK", "EPOCHREALTIME", "EPOCHSECONDS",
    "EUID", "FUNCNAME", "GROUPS", "HISTCMD", "HOSTNAME", "HOSTTYPE", "LINENO", "MACHTYPE", "MAPFILE",
    "OLDPWD", "OPTARG", "OPTIND", "OSTYPE", "PIPESTATUS", "PPID", "PWD", "RANDOM", "REPLY", "SECONDS",
    "SHELLOPTS", "SHLVL", "SRANDOM", "UID",
})


def _is_env_name(name: str) -> bool:
    return name == name.upper() and any(c.isalpha() for c in name)


def _sh_code_lines(text: str) -> list[tuple[int, str, str]]:
    """(line number, masked code, raw code) for lines outside comments and quoted
    heredocs. Masked code blanks single-quoted text and escaped characters (so `$`
    refs inside double quotes survive); raw code is the line up to its comment."""
    out: list[tuple[int, str, str]] = []
    heredoc: tuple[str, bool, bool] | None = None  # (delimiter, quoted, strip tabs)
    pending: list[tuple[str, bool, bool]] = []
    in_sq = in_dq = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        if heredoc is not None:
            delim, quoted, strip = heredoc
            if (raw.lstrip("\t") if strip else raw) == delim:
                heredoc = pending.pop(0) if pending else None
                continue
            if not quoted:
                out.append((lineno, raw.replace("\\$", "  "), ""))
            continue
        masked: list[str] = []
        i = 0
        cut = len(raw)
        while i < len(raw):
            c = raw[i]
            if in_sq:
                if c == "'":
                    in_sq = False
                masked.append(" " if c != "'" else c)
                i += 1
                continue
            if c == "\\" and i + 1 < len(raw):
                masked.append("  ")
                i += 2
                continue
            if c == "'" and not in_dq:
                in_sq = True
            elif c == '"':
                in_dq = not in_dq
            elif (c == "#" and not in_dq
                  and (i == 0 or raw[i - 1] in " \t;&|(")):
                cut = i
                break
            masked.append(c)
            i += 1
        code = "".join(masked)
        if not in_sq:
            for m in _SH_HEREDOC.finditer(raw[:cut]):
                pending.append((m.group(3), bool(m.group(1) or m.group(2)), "<<-" in m.group(0)))
            if pending and heredoc is None:
                heredoc = pending.pop(0)
        out.append((lineno, code, raw[:cut]))
    return out


def _sh_env(path: Path) -> list[tuple[str | None, int, str]]:
    first: dict[str, tuple[str, int]] = {}
    for lineno, code, _ in _sh_code_lines(path.read_text(encoding="utf-8", errors="replace")):
        # (position, kind, name) in line order. An assignment takes effect after
        # its value, so it is placed at the end of its command (`X=${X:-d}` reads X).
        events = [(m.start(), "ref", m.group(1))
                  for m in re.finditer(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", code)]
        for m in _SH_ASSIGN.finditer(code):
            end = code.find(";", m.end())
            events.append((len(code) if end < 0 else end, "assign", m.group(1)))
        for rx in (_SH_FOR, _SH_GETOPTS):
            events += [(m.start(), "assign", m.group(1)) for m in rx.finditer(code)]
        for m in _SH_READ.finditer(code):
            events += [(m.start(), "assign", n) for n in m.group(2).split()]
        for _, kind, name in sorted(events, key=lambda e: (e[0], e[1] == "ref")):
            first.setdefault(name, (kind, lineno))
    return sorted(((name, line, "$" + name) for name, (kind, line) in first.items()
                   if kind == "ref" and _is_env_name(name) and name not in _SH_BUILTIN_VARS),
                  key=lambda r: (r[1], r[0]))


_SH_CASE_START = re.compile(r"\bcase\b.*\bin\s*$")
_FLAG_RE = re.compile(r"^--?[A-Za-z][A-Za-z0-9_-]*$")


def _sh_flags(path: Path) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    depth = 0
    for lineno, code, raw in _sh_code_lines(path.read_text(encoding="utf-8", errors="replace")):
        stripped = raw.strip()
        if _SH_CASE_START.search(code):
            depth += 1
            continue
        if re.search(r"\besac\b", code):
            depth = max(0, depth - 1)
        if depth == 0:
            continue
        m = re.match(r"^\(?\s*([^()]+?)\)", stripped)
        if not m:
            continue
        alts = [a.strip().strip("'\"") for a in m.group(1).split("|")]
        out.extend((flag, lineno) for flag in _required(alts))
    return out


def _required(spellings: Iterable[str]) -> list[str]:
    """The spellings of one option that must be documented: its long forms, or
    its short forms when it has no long form."""
    flags = [s for s in spellings if _FLAG_RE.match(s)]
    longs = [f for f in flags if f.startswith("--")]
    return longs or flags


# ---------------------------------------------------------------------------- rust

_RS_CONST = re.compile(r"\b(?:const|static)\s+([A-Za-z_]\w*)\s*:\s*&(?:'static\s+)?str\s*=\s*\"([^\"]*)\"")
_RS_ENV = re.compile(r"\benv::var(?:_os)?\s*\(\s*([^()]*(?:\([^()]*\)[^()]*)*)\)")
_RS_CLAP_ATTR = re.compile(
    r"#\[(?:arg|clap)\((.*?)\)\]\s*"
    r"(?:(?:///[^\n]*|#\[[^\]]*\])\s*)*"
    r"(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_]\w*)\s*:", re.DOTALL)
_RS_MATCH_ARM = re.compile(r'^\s*((?:"[^"]*"\s*\|\s*)*"[^"]*")\s*(?:if\b[^\n]*?)?=>')


def _rust_text(path: Path) -> str:
    """Source with line comments and #[cfg(test)] modules blanked (newlines kept)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"(?m)^[ \t]*//.*$", "", text)
    for m in reversed(list(re.finditer(r"#\[cfg\(test\)\]\s*(?:pub\s+)?mod\s+\w+\s*\{", text))):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        text = text[:m.start()] + re.sub(r"[^\n]", " ", text[m.start():i]) + text[i:]
    return text


def _rust_env(path: Path) -> list[tuple[str | None, int, str]]:
    text = _rust_text(path)
    consts = {m.group(1): m.group(2) for m in _RS_CONST.finditer(text)}
    out: list[tuple[str | None, int, str]] = []
    for m in _RS_ENV.finditer(text):
        arg = m.group(1).strip().lstrip("&").strip()
        lit = re.fullmatch(r'"([^"]*)"', arg)
        line = _line_of(text, m.start())
        if lit:
            out.append((lit.group(1), line, arg))
        elif arg in consts:
            out.append((consts[arg], line, arg))
        else:
            out.append((None, line, arg))
    for m in _RS_CLAP_ATTR.finditer(text):
        env = re.search(r'\benv\s*=\s*"([^"]+)"', m.group(1))
        if env:
            out.append((env.group(1), _line_of(text, m.start()), f'env = "{env.group(1)}"'))
        elif re.search(r"(?:^|,)\s*env\s*(?:,|$)", m.group(1)):
            name = m.group(2).upper()
            out.append((name, _line_of(text, m.start()), "env"))
    return out


def _rust_flags(path: Path) -> list[tuple[str, int]]:
    text = _rust_text(path)
    out: list[tuple[str, int]] = []
    for m in _RS_CLAP_ATTR.finditer(text):
        attrs, field = m.group(1), m.group(2)
        line = _line_of(text, m.start())
        long_eq = re.search(r'\blong\s*=\s*"([^"]+)"', attrs)
        short_eq = re.search(r"\bshort\s*=\s*'(.)'", attrs)
        if long_eq:
            out.append(("--" + long_eq.group(1), line))
        elif re.search(r"(?:^|,)\s*long\s*(?:,|$)", attrs):
            out.append(("--" + field.replace("_", "-"), line))
        elif short_eq:
            out.append(("-" + short_eq.group(1), line))
        elif re.search(r"(?:^|,)\s*short\s*(?:,|$)", attrs):
            out.append(("-" + field[0], line))
    for lineno, raw in enumerate(text.splitlines(), 1):
        m = _RS_MATCH_ARM.match(raw)
        if m:
            out.extend((flag, lineno) for flag in _required(re.findall(r'"([^"]*)"', m.group(1))))
    return out


# ------------------------------------------------------------------------- ts / js

_TS_ALIAS = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=;\n]*)?="
    r"\s*(?:[^;\n]*?(?:\?\?|\|\|)\s*)?process\.env\s*;")
_TS_CONST = re.compile(r"""\b(?:const|let)\s+([A-Za-z_$][\w$]*)\s*(?::\s*string\s*)?=\s*(['"])([^'"\n]+)\2\s*;""")
_TS_DESTRUCT = re.compile(r"\b(?:const|let|var)\s*\{([^}]*)\}\s*=\s*process\.env\b")


def _ts_text(path: Path) -> str:
    """Source with comments blanked (newlines kept, so line numbers hold)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"(?ms)^[ \t]*/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
    return re.sub(r"(?m)^[ \t]*//.*$", "", text)


def _ts_is_write(text: str, start: int, end: int) -> bool:
    if re.search(r"\bdelete\s+$", text[max(0, start - 16):start]):
        return True
    return re.match(r"\s*(?:\?\?|\|\||&&)?=(?!=)", text[end:]) is not None


def _ts_env(path: Path) -> list[tuple[str | None, int, str]]:
    """Reads through `process.env` and through file-level aliases of it
    (`const env = opts.env ?? process.env;`). String constants declared in the
    same file resolve bracket reads such as `process.env[VAR]`."""
    text = _ts_text(path)
    consts = {m.group(1): m.group(3) for m in _TS_CONST.finditer(text)}
    receivers = [r"process\.env"] + [re.escape(m.group(1)) for m in _TS_ALIAS.finditer(text)]
    recv = rf"(?<![\w$.])(?:{'|'.join(receivers)})"
    out: list[tuple[str | None, int, str]] = []
    for m in re.finditer(rf"{recv}\??\.([A-Za-z_$][\w$]*)", text):
        if not _ts_is_write(text, m.start(), m.end()):
            out.append((m.group(1), _line_of(text, m.start()), m.group(0)))
    for m in re.finditer(rf"{recv}(?:\?\.)?\[", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"[": 1, "]": -1}.get(text[i], 0)
            i += 1
        expr = text[m.end():i - 1].strip()
        if _ts_is_write(text, m.start(), i):
            continue
        lit = re.fullmatch(r"""(['"])([^'"]+)\1""", expr)
        line = _line_of(text, m.start())
        if lit:
            out.append((lit.group(2), line, expr))
        elif expr in consts:
            out.append((consts[expr], line, expr))
        else:
            out.append((None, line, expr))
    for m in _TS_DESTRUCT.finditer(text):
        for entry in m.group(1).split(","):
            key = re.match(r"\s*([A-Za-z_$][\w$]*)", entry)
            if key and not entry.strip().startswith("..."):
                out.append((key.group(1), _line_of(text, m.start()), "{ ... } = process.env"))
    return out


# ------------------------------------------------------------------------ collect

_ENV_READERS = {"py": _py_env, "sh": _sh_env, "rust": _rust_env, "ts": _ts_env}
FlagReader = Callable[[Path], list[tuple[str | None, int, str]]]


def _literal_flags(reader: Callable[[Path], list[tuple[str, int]]]) -> FlagReader:
    """Adapt a reader whose flags are always literal to the (flag, line, expr) shape."""
    return lambda path: [(flag, line, flag) for flag, line in reader(path)]


_FLAG_READERS: dict[str, FlagReader] = {
    "py": _py_flags, "sh": _literal_flags(_sh_flags), "rust": _literal_flags(_rust_flags)}

# Every launcher intercepts -h/--help and execs st-man, and `st-man --check`
# (run by `make conform`) fails any tool whose --help does not render its page.
UNIVERSAL_FLAGS = {
    "-h": "every launcher answers -h by rendering the manpage (st-man --check gates it)",
    "--help": "every launcher answers --help by rendering the manpage (st-man --check gates it)",
}


def env_reads(root: Path, tool: str, policy: Policy) -> list[EnvRead]:
    root = Path(root)
    reads: list[EnvRead] = []
    for rel, path, lang in source_files(root, tool, policy):
        for name, line, expr in _ENV_READERS[lang](path):
            reads.append(EnvRead(tool, name, rel, line, expr))
    return reads


def flag_defs(root: Path, tool: str, policy: Policy) -> list[FlagDef]:
    root = Path(root)
    exempt = {e.path for e in policy.flag_exemptions}
    defs: list[FlagDef] = []
    for rel, path, lang in source_files(root, tool, policy):
        reader = _FLAG_READERS.get(lang)
        if reader is None or rel in exempt:
            continue
        defs.extend(FlagDef(tool, flag, rel, line, expr) for flag, line, expr in reader(path))
    return defs


# An extension's part of the manpage (tools/<tool>/ext/<name>/manpage.ts), which
# the tool appends to its help; only a literal without `${...}` can be read here.
_EXT_MANPAGE = re.compile(r"export const MANPAGE = `((?:[^`$]|\$(?!\{))*)`;")


def _sections(root: Path, tool: str) -> dict[str, list[str]] | None:
    """The launcher manpage's sections, each extended by the same section of every
    extension manpage; None when the tool has no launcher manpage."""
    path = _find_manpage(root, tool)
    if path is None:
        return None
    sections = _parse_sections(_manpage_text(path))
    for ext in sorted((Path(root) / "tools" / tool / "ext").glob("*/manpage.ts")):
        m = _EXT_MANPAGE.search(ext.read_text(encoding="utf-8", errors="replace"))
        if m is None:
            continue
        for name, body in _parse_sections(m.group(1).splitlines()).items():
            sections.setdefault(name, []).extend(body)
    return sections


def _word_in(name: str, text: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text) is not None


def _flag_in(flag: str, text: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", text) is not None


def _select(root: Path, tools: Sequence[str] | None) -> list[str]:
    known = _tools(root)
    if tools is None:
        return known
    unknown = [t for t in tools if t not in known]
    if unknown:
        raise UnknownToolError(", ".join(unknown))
    return list(tools)


def _sort(findings: Iterable[Finding]) -> list[Finding]:
    return sorted(set(findings), key=lambda f: (f.tool, f.kind, f.subject, f.location))


def check_env(root: Path, tools: Sequence[str] | None = None,
              policy: Policy | None = None) -> list[Finding]:
    """Findings for env reads not named in ENVIRONMENT and not allowed by POLICY.
    Stale-policy findings are reported only when every tool is checked."""
    root = Path(root)
    policy = DEFAULT_POLICY if policy is None else policy
    selected = _select(root, tools)
    findings: list[Finding] = []
    used_allowances: set[EnvAllowance] = set()
    used_dynamic: set[DynamicEnvRead] = set()

    for tool in selected:
        sections = _sections(root, tool)
        if sections is None:
            findings.append(Finding(tool, "no-manpage", tool, f"bin/{tool}"))
            continue
        env_text = "\n".join(line for name, body in sections.items()
                             if "ENVIRONMENT" in name for line in body)
        named: list[tuple[str, str]] = []
        for read in env_reads(root, tool, policy):
            loc = f"{read.path}:{read.line}"
            if read.name is not None:
                named.append((read.name, loc))
                continue
            decl = next((d for d in policy.dynamic if d.tool == tool and d.path == read.path
                         and d.expr == read.expr), None)
            if decl is None:
                findings.append(Finding(tool, "env-dynamic", read.expr, loc))
            else:
                used_dynamic.add(decl)
                named.extend((n, loc) for n in decl.names)
        for name, loc in named:
            if _word_in(name, env_text):
                continue
            allowance = next((a for a in policy.allowances if a.name == name
                              and (not a.tools or tool in a.tools)), None)
            if allowance is None:
                findings.append(Finding(tool, "env-undocumented", name, loc))
            else:
                used_allowances.add(allowance)

    for a in policy.allowances:
        if a.doc is None or (a.tools and not set(a.tools) & set(selected)):
            continue
        doc = root / a.doc
        if not (doc.is_file() and _word_in(a.name, doc.read_text(encoding="utf-8", errors="replace"))):
            findings.append(Finding("(policy)", "allowlist-undocumented", a.name, a.doc))

    if tools is None:
        findings += [Finding("(policy)", "allowlist-stale", a.name, "EnvAllowance")
                     for a in policy.allowances if a not in used_allowances]
        findings += [Finding(d.tool, "allowlist-stale", f"{d.path}: {d.expr}", "DynamicEnvRead")
                     for d in policy.dynamic if d not in used_dynamic]
        findings += [Finding("(policy)", "allowlist-stale", p, "excluded_paths")
                     for p, _ in policy.excluded_paths if not (root / p).exists()]
        findings += [Finding(f.tool, "allowlist-stale", f.path, "ForeignSource")
                     for f in policy.foreign_sources
                     if not ((root / f.path).is_file() and (root / "bin" / f.tool).is_file())]
    return _sort(findings)


def _flag_sections(sections: dict[str, list[str]]) -> str:
    return "\n".join(line for name, body in sections.items()
                     if name == "SYNOPSIS" or "OPTIONS" in name or "COMMANDS" in name
                     for line in body)


def check_flags(root: Path, tools: Sequence[str] | None = None,
                policy: Policy | None = None) -> list[Finding]:
    """Findings for flags not named in SYNOPSIS / OPTIONS / COMMANDS sections."""
    root = Path(root)
    policy = DEFAULT_POLICY if policy is None else policy
    selected = _select(root, tools)
    findings: list[Finding] = []
    for tool in selected:
        sections = _sections(root, tool)
        if sections is None:
            findings.append(Finding(tool, "no-manpage", tool, f"bin/{tool}"))
            continue
        doc_text = _flag_sections(sections)
        for d in flag_defs(root, tool, policy):
            if d.flag is None:
                findings.append(Finding(tool, "flag-dynamic", d.expr, f"{d.path}:{d.line}"))
                continue
            if d.flag in UNIVERSAL_FLAGS or _flag_in(d.flag, doc_text):
                continue
            findings.append(Finding(tool, "flag-undocumented", d.flag, f"{d.path}:{d.line}"))
    if tools is None:
        for e in policy.flag_exemptions:
            path = root / e.path
            lang = _language(path) if path.is_file() else None
            reader = _FLAG_READERS.get(lang) if lang else None
            if reader is None or not reader(path):
                findings.append(Finding("(policy)", "allowlist-stale", e.path, "FlagExemption"))
    return _sort(findings)


# ------------------------------------------------------------------------- policy
# The repository's policy. Every entry states why the check does not apply.

_CONVENTION = "super-tools runtime convention, documented once in README.md"

_DEPS = ("dependency installer run directly as `python3 {}` (the tool's errors and "
         "manpage point to it); its flags are its own argparse --help, not the tool's")

DEFAULT_POLICY = Policy(
    allowances=(
        EnvAllowance("ST_VAR", _CONVENTION + " (where every tool keeps its output; set by the launcher)",
                     doc="README.md"),
        EnvAllowance("ST_RUN_ID", _CONVENTION + " (one id per run, exported to correlate a pipeline)",
                     doc="README.md"),
        EnvAllowance("ST_ROOT", _CONVENTION + " (the repository root every run receives)",
                     doc="README.md"),
        EnvAllowance("PATH", "read only to extend the search path of a child process (st-man's --help "
                     "shim, tts-dialogue's vendored ffmpeg); the variable keeps its standard meaning",
                     tools=("st-man", "tts-dialogue")),
        EnvAllowance("TMPDIR", "the standard POSIX temp-dir fallback `${TMPDIR:-/tmp}` for a mktemp "
                     "scratch folder that st-man removes itself", tools=("st-man",)),
        *(EnvAllowance(n, "read only to copy it, unchanged, into the environment of the TypeSafe call "
                       "decide() starts (ext/decide/decide.ts CHILD_ENV); the variable keeps its standard meaning",
                       tools=("govern",))
          for n in ("SystemRoot", "NODE_EXTRA_CA_CERTS", "NODE_USE_ENV_PROXY", "HTTPS_PROXY", "https_proxy",
                    "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")),
    ),
    dynamic=(
        DynamicEnvRead("govern", "tools/govern/govern.ts", "`GOVERN_${engine.toUpperCase()}_BIN`",
                       ("GOVERN_CLAUDE_BIN", "GOVERN_CODEX_BIN", "GOVERN_GROK_BIN"),
                       "engine is the Engine type, \"claude\" | \"codex\" | \"grok\" (govern.ts)"),
        DynamicEnvRead("govern", "tools/govern/govern.ts", "k", ("GOVERN_STATE", "GOVERN_PROJECTS"),
                       "serviceUnit copies the folders of this literal list into the systemd unit"),
        DynamicEnvRead("govern", "tools/govern/lib/workspace.ts", "env",
                       ("GOVERN_PROJECTS", "GOVERN_QUEUE", "GOVERN_TUNING_LOG", "GOVERN_PROCESSES",
                        "GOVERN_WORKFLOW", "GOVERN_PROMPTS", "GOVERN_CAPABILITIES", "GOVERN_STATE"),
                       "required()/optional() take the override's name as a literal at every call site"),
        DynamicEnvRead("govern", "tools/govern/ext/decide/decide.ts", "k",
                       ("PATH", "HOME", "SystemRoot", "NODE_EXTRA_CA_CERTS", "NODE_USE_ENV_PROXY", "HTTPS_PROXY",
                        "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"),
                       "k ranges over the literal CHILD_ENV array, the names decide() passes to its child"),
        DynamicEnvRead("govern", "tools/govern/lib/util.ts", "name",
                       ("GOVERN_MAX_INLINE", "GOVERN_QUEUE_MAX_INLINE"),
                       "charLimit() takes the limit's name as a literal at every call site"),
        DynamicEnvRead("govern", "tools/govern/lib/resources.ts", "envVar",
                       ("GOVERN_RESOURCES", "GOVERN_ALLOWANCES"),
                       "readDeclared() takes the override's name as a literal at its two call sites"),
        DynamicEnvRead("govern", "tools/govern/ext/slack/secrets.ts", "variable",
                       ("SLACK_BOT_TOKEN",),
                       "slack.botTokenVar selects the user's token variable; the default is checked here, "
                       "any other name is the user's own (as with video-analyze --api-key-env)"),
        DynamicEnvRead("govern", "tools/govern/ext/slack/doctor.ts", "variable",
                       ("SLACK_BOT_TOKEN",),
                       "botTokenVar(cfg), the same variable secrets.ts reads: SLACK_BOT_TOKEN or the user's slack.botTokenVar"),
        DynamicEnvRead("govern", "tools/govern/ext/slack/slack.ts", "v",
                       ("GOVERN_PROJECTS", "GOVERN_QUEUE", "GOVERN_TUNING_LOG", "GOVERN_PROCESSES",
                        "GOVERN_WORKFLOW", "GOVERN_PROMPTS", "GOVERN_CAPABILITIES", "GOVERN_STATE"),
                       "v ranges over the literal FOLDER_OVERRIDES array (lib/workspace.ts) that slack serve refuses"),
        DynamicEnvRead("govern", "tools/govern/lib/doctor.ts", "v",
                       ("GOVERN_PROJECTS", "GOVERN_QUEUE", "GOVERN_TUNING_LOG", "GOVERN_PROCESSES",
                        "GOVERN_WORKFLOW", "GOVERN_PROMPTS", "GOVERN_CAPABILITIES", "GOVERN_STATE"),
                       "v ranges over the literal FOLDER_OVERRIDES array (lib/workspace.ts) that a multi-workspace doctor refuses"),
        DynamicEnvRead("govern", "tools/govern/lib/approval.ts", "k",
                       ("GROK_AGENT", "GROK_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
                        "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_SANDBOX", "CLAUDECODE",
                        "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT"),
                       "k ranges over the literal GROK_, CODEX_ and CLAUDE_MARKERS arrays"),
        DynamicEnvRead("video-analyze", "tools/video-analyze/main.py", "ns.api_key_env",
                       ("ANTROPIC_API_KEY",),
                       "--api-key-env NAME; the default is checked here, any other name is the user's own"),
        DynamicEnvRead("video-analyze", "tools/video-analyze/va/llm.py", "cfg.api_key_env",
                       ("ANTROPIC_API_KEY",),
                       "LLMConfig.api_key_env, filled from --api-key-env (default checked here)"),
        DynamicEnvRead("channel-study", "tools/video-analyze/study.py", "ns.api_key_env",
                       ("ANTROPIC_API_KEY",),
                       "channel-study --api-key-env NAME; the default is checked here, any other name is the user's own"),
    ),
    flag_exemptions=(
        FlagExemption("tools/notebook-dl/deps.py", _DEPS.format("tools/notebook-dl/deps.py")),
        FlagExemption("tools/tts-dialogue/deps.py", _DEPS.format("tools/tts-dialogue/deps.py")),
        FlagExemption("tools/upscale-video/deps.py", _DEPS.format("tools/upscale-video/deps.py")),
        FlagExemption("tools/tts-dialogue/src/ttsdialogue/chatterbox_worker.py",
                      "internal worker process engines.py starts with its own argv; not a user command"),
        FlagExemption("tools/deep-dive/evidence_layer.py",
                      "sidecar module main.py imports for --evidence; its own CLI is a developer entry "
                      "point documented in its usage docstring"),
        FlagExemption("tools/govern/press/render.py",
                      "press-release PDF build script the site image runs (site/Dockerfile); its flags "
                      "are documented in tools/govern/press/README.md, not the govern command line"),
        FlagExemption("tools/deep-dive/scorecard.py",
                      "standalone measurement script with its own usage docstring; deep-dive never runs it"),
    ),
    excluded_paths=(
        ("tools/govern/android", ("the Android remote-control app, a separate Gradle project; its gradlew is "
                                  "Gradle's generated wrapper and nothing under it runs as the govern command")),
        ("tools/repo/defaults", ("content repo embeds with include_str! and writes out (docs, prompts, "
                                 "templates, skill scripts such as treemeta.sh); none of it runs as the repo command")),
    ),
    foreign_sources=(
        ForeignSource("channel-study", "tools/video-analyze/study.py",
                      "bin/channel-study execs it; it lives beside video-analyze to share the va package and venv"),
    ),
)


# ---------------------------------------------------------------------------- CLI


def main(argv: Sequence[str] | None = None, policy: Policy | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m super_tools.doc_coverage",
        description="Check that tool manpages document every env var read and flag defined.")
    parser.add_argument("check", choices=("env", "flags"))
    parser.add_argument("--root", type=Path, default=default_root())
    parser.add_argument("tools", nargs="*", metavar="TOOL")
    # Intermixed: st-man passes `CHECK --root DIR TOOL...`, and plain parse_args binds the empty
    # TOOL list to the first positional run, refusing the tools after --root.
    args = parser.parse_intermixed_args(argv)
    run = check_env if args.check == "env" else check_flags
    try:
        selected = _select(args.root, args.tools or None)
        findings = run(args.root, args.tools or None, policy)
    except UnknownToolError as exc:
        print(f"doc-coverage: unknown tool: {exc.args[0]}", file=sys.stderr)
        return 2
    for f in findings:
        print(f"  {f.tool}: {f.kind} {f.subject} ({f.location})")
    if findings:
        print(f"doc-coverage {args.check}: {len(findings)} finding(s) across "
              f"{len(selected)} tool(s)")
        return 1
    print(f"doc-coverage {args.check}: ok — {len(selected)} tool(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
