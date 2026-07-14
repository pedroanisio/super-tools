"""Tests for notebook-dl's export pipeline.

notebook-dl talks to NotebookLM's private RPC endpoints, which need a real Google
session — so the network is the one thing we cannot exercise in CI. Everything
*around* it can be: a fake async client mimics the notebooklm-py surface
(``notebooks.list`` / ``sources.get_fulltext`` / ``notes.list`` / ``artifacts.*``
/ ``chat.get_history``) and the tool's real export code runs against it, writing
a real tree to a real tmpdir.

That covers the parts we actually own: the output layout, front matter, the
manifest, artifact dispatch, incremental re-runs, and error isolation.
"""

import argparse
import asyncio
import enum
import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL_MAIN = REPO / "tools" / "notebook-dl" / "main.py"


def load_tool_module():
    spec = importlib.util.spec_from_file_location("notebook_dl_main", TOOL_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_tool_module()

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# fakes mirroring notebooklm-py's public dataclasses
# --------------------------------------------------------------------------- #

@dataclass
class FakeNotebook:
    id: str
    title: str
    created_at: datetime | None = NOW
    sources_count: int = 0
    is_owner: bool = True


@dataclass
class FakeSource:
    id: str
    title: str | None
    url: str | None = None
    _type_code: int | None = 3
    created_at: datetime | None = NOW

    @property
    def kind(self) -> str:
        return "url"


@dataclass
class FakeNote:
    id: str
    notebook_id: str
    title: str
    content: str
    created_at: datetime | None = NOW


@dataclass
class FakeArtifact:
    id: str
    title: str
    _artifact_type: int = 1
    status: int = 2
    created_at: datetime | None = NOW
    url: str | None = None

    def __init__(self, id, title, kind, completed=True):  # noqa: A002
        self.id, self.title, self._kind, self._completed = id, title, kind, completed
        self.created_at, self.status, self._artifact_type, self.url = NOW, 2, 1, None

    @property
    def kind(self) -> str:
        return self._kind

    @property
    def is_completed(self) -> bool:
        return self._completed


@dataclass
class FakeFulltext:
    source_id: str
    title: str
    content: str
    url: str | None = None
    char_count: int = 0


class FakeSources:
    def __init__(self, data, fail_ids=()):
        self._data, self._fail = data, set(fail_ids)
        self.fulltext_calls = 0

    async def list(self, nb_id):
        return list(self._data.get(nb_id, []))

    async def get_fulltext(self, nb_id, src_id, *, output_format="text"):
        self.fulltext_calls += 1
        if src_id in self._fail:
            raise RuntimeError("source is still processing")
        src = next(s for s in self._data[nb_id] if s.id == src_id)
        body = f"# {src.title}\n\nbody of {src.id} as {output_format}"
        return FakeFulltext(src.id, src.title, body, src.url, len(body))


class FakeNotes:
    def __init__(self, data):
        self._data = data

    async def list(self, nb_id):
        return list(self._data.get(nb_id, []))

    async def get(self, nb_id, note_id):
        return next((n for n in self._data[nb_id] if n.id == note_id), None)


class FakeArtifacts:
    def __init__(self, data):
        self._data = data
        self.downloaded = []

    async def list(self, nb_id, artifact_type=None):
        return list(self._data.get(nb_id, []))

    async def _dl(self, kind, nb_id, path, artifact_id):
        Path(path).write_bytes(b"%s-bytes" % kind.encode())
        self.downloaded.append((kind, Path(path).name))
        return path

    def __getattr__(self, name):
        if name.startswith("download_"):
            kind = name.removeprefix("download_")
            async def call(nb_id, path, artifact_id=None, *a, **kw):
                return await self._dl(kind, nb_id, path, artifact_id)
            return call
        raise AttributeError(name)


class FakeChat:
    def __init__(self, turns):
        self._turns = turns

    async def get_history(self, nb_id, limit=100, conversation_id=None):
        return list(self._turns.get(nb_id, []))


class FakeClient:
    def __init__(self, notebooks, sources=None, notes=None, artifacts=None, chat=None,
                 fail_ids=()):
        self._notebooks = notebooks
        self.sources = FakeSources(sources or {}, fail_ids)
        self.notes = FakeNotes(notes or {})
        self.artifacts = FakeArtifacts(artifacts or {})
        self.chat = FakeChat(chat or {})

        outer = self
        class _NB:
            async def list(self):
                return list(outer._notebooks)
        self.notebooks = _NB()


def make_args(**over):
    base = dict(
        notebooks=[], output_dir=None, list=False, json=False, login=False,
        no_sources=False, no_notes=False, artifacts=False, chat=False,
        format="markdown", concurrency=4, force=False, profile=None,
    )
    base.update(over)
    return argparse.Namespace(**base)


def new_stats():
    return dict.fromkeys(
        ("sources", "notes", "artifacts", "chat", "chars", "skipped", "failed"), 0
    )


NB = FakeNotebook("abc12345def", "My Thesis", sources_count=2)


def standard_client(**kw):
    return FakeClient(
        notebooks=[NB],
        sources={NB.id: [
            FakeSource("s1", "Intro Paper", "https://example.com/a"),
            FakeSource("s2", "Second/Paper: Notes!", None),
        ]},
        notes={NB.id: [FakeNote("n1", NB.id, "My Note", "note body")]},
        artifacts={NB.id: [
            FakeArtifact("a1", "Deep Dive", "audio"),
            FakeArtifact("a2", "Briefing", "report"),
            FakeArtifact("a3", "Pending One", "video", completed=False),
        ]},
        chat={NB.id: [("What is X?", "X is Y.")]},
        **kw,
    )


# --------------------------------------------------------------------------- #

class TestExportTree(unittest.TestCase):
    def export(self, client, args, root):
        stats = new_stats()
        rec = asyncio.run(MOD.export_notebook(client, NB, root, args, stats))
        return rec, stats

    def test_writes_full_tree_with_frontmatter(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = standard_client()
            rec, stats = self.export(client, make_args(), root)

            dest = root / "my-thesis-abc12345"
            self.assertTrue(dest.is_dir(), "notebook dir is <title-slug>-<id8>")

            meta = json.loads((dest / "notebook.json").read_text())
            self.assertEqual(meta["id"], NB.id)
            self.assertEqual(meta["title"], "My Thesis")
            self.assertEqual(meta["created_at"], NOW.isoformat())

            # sources: index + one full-text file each, numbered and slugged
            index = json.loads((dest / "sources" / "_index.json").read_text())
            self.assertEqual(len(index), 2)
            self.assertEqual(index[0]["kind"], "url", "public .kind survives serialization")
            self.assertNotIn("_type_code", index[0], "private fields are not serialized")

            first = dest / "sources" / "01-intro-paper.md"
            self.assertTrue(first.is_file())
            text = first.read_text()
            self.assertTrue(text.startswith("---\n"), "source carries YAML front matter")
            self.assertIn('source_id: "s1"', text)
            self.assertIn('url: "https://example.com/a"', text)
            self.assertIn("body of s1 as markdown", text)

            # a hostile title still yields a safe filename
            self.assertTrue((dest / "sources" / "02-secondpaper-notes.md").is_file())

            # notes
            note = (dest / "notes" / "01-my-note.md").read_text()
            self.assertIn("note body", note)
            self.assertIn('note_id: "n1"', note)

            self.assertEqual(stats["sources"], 2)
            self.assertEqual(stats["notes"], 1)
            self.assertEqual(stats["failed"], 0)
            self.assertGreater(stats["chars"], 0)
            self.assertEqual(rec["sources"], 2)

    def test_artifacts_are_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = standard_client()
            _, stats = self.export(client, make_args(), root)
            # index is always written, but nothing is downloaded
            self.assertTrue((root / "my-thesis-abc12345" / "artifacts" / "_index.json").is_file())
            self.assertEqual(client.artifacts.downloaded, [])
            self.assertEqual(stats["artifacts"], 0)

    def test_artifacts_dispatch_by_kind_and_skip_incomplete(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = standard_client()
            _, stats = self.export(client, make_args(artifacts=True), root)

            arts = root / "my-thesis-abc12345" / "artifacts"
            self.assertTrue((arts / "audio-deep-dive.mp3").is_file(), "audio -> .mp3")
            self.assertTrue((arts / "report-briefing.md").is_file(), "report -> .md")
            self.assertFalse(any(p.suffix == ".mp4" for p in arts.iterdir()),
                             "an incomplete artifact is not downloaded")
            self.assertEqual(stats["artifacts"], 2)
            self.assertEqual(sorted(k for k, _ in client.artifacts.downloaded),
                             ["audio", "report"])

    def test_chat_is_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "my-thesis-abc12345"

            self.export(standard_client(), make_args(), root)
            self.assertFalse((dest / "chat.md").exists())

            _, stats = self.export(standard_client(), make_args(chat=True), root)
            self.assertIn("## What is X?", (dest / "chat.md").read_text())
            self.assertEqual(json.loads((dest / "chat.json").read_text())[0]["answer"], "X is Y.")
            self.assertEqual(stats["chat"], 1)

    def test_no_sources_still_writes_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = standard_client()
            _, stats = self.export(client, make_args(no_sources=True), root)
            dest = root / "my-thesis-abc12345"
            self.assertTrue((dest / "sources" / "_index.json").is_file())
            self.assertEqual(list((dest / "sources").glob("*.md")), [])
            self.assertEqual(client.sources.fulltext_calls, 0, "no full text fetched")
            self.assertEqual(stats["sources"], 0)


class TestIncremental(unittest.TestCase):
    def test_second_run_skips_existing_and_force_redoes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            c1 = standard_client()
            asyncio.run(MOD.export_notebook(c1, NB, root, make_args(), new_stats()))
            self.assertEqual(c1.sources.fulltext_calls, 2)

            # re-run: files are already there, so nothing is re-fetched
            c2 = standard_client()
            stats2 = new_stats()
            asyncio.run(MOD.export_notebook(c2, NB, root, make_args(), stats2))
            self.assertEqual(c2.sources.fulltext_calls, 0, "incremental: no refetch")
            self.assertEqual(stats2["sources"], 0)
            self.assertGreaterEqual(stats2["skipped"], 3, "2 sources + 1 note skipped")

            # --force ignores what's on disk
            c3 = standard_client()
            stats3 = new_stats()
            asyncio.run(MOD.export_notebook(c3, NB, root, make_args(force=True), stats3))
            self.assertEqual(c3.sources.fulltext_calls, 2, "--force refetches")
            self.assertEqual(stats3["sources"], 2)
            self.assertEqual(stats3["skipped"], 0)


class TestResilience(unittest.TestCase):
    def test_one_bad_source_does_not_sink_the_notebook(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = standard_client(fail_ids=["s1"])
            rec, stats = None, new_stats()
            rec = asyncio.run(MOD.export_notebook(client, NB, root, make_args(), stats))

            dest = root / "my-thesis-abc12345"
            self.assertFalse((dest / "sources" / "01-intro-paper.md").exists())
            self.assertTrue((dest / "sources" / "02-secondpaper-notes.md").is_file(),
                            "the healthy source still lands")
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(stats["sources"], 1)
            self.assertEqual(stats["notes"], 1, "notes still export")
            self.assertIsNotNone(rec)


class TestSelect(unittest.TestCase):
    def setUp(self):
        self.nbs = [
            FakeNotebook("abc12345", "My Thesis"),
            FakeNotebook("def67890", "Grocery Lists"),
            FakeNotebook("aaa11111", "thesis defence"),
        ]

    def test_no_patterns_selects_everything(self):
        self.assertEqual(len(MOD.select(self.nbs, [])), 3)

    def test_id_prefix_and_title_substring_match(self):
        self.assertEqual([nb.id for nb in MOD.select(self.nbs, ["abc"])], ["abc12345"])
        # case-insensitive substring hits both thesis notebooks
        self.assertEqual([nb.id for nb in MOD.select(self.nbs, ["thesis"])],
                         ["abc12345", "aaa11111"])

    def test_results_are_deduped_across_patterns(self):
        got = MOD.select(self.nbs, ["abc", "Thesis"])
        self.assertEqual([nb.id for nb in got], ["abc12345", "aaa11111"])

    def test_unmatched_pattern_yields_nothing(self):
        self.assertEqual(MOD.select(self.nbs, ["nope"]), [])


class TestRun(unittest.TestCase):
    """run() end-to-end, with a fake `notebooklm` package swapped into sys.modules.

    This is where the tool's *contracts* live: what lands on stdout, what the
    manifest says, and which exit code the caller sees.
    """

    def setUp(self):
        self.client = standard_client()
        outer = self

        class _Ctx:
            async def __aenter__(self):
                return outer.client

            async def __aexit__(self, *exc):
                return False

        class FakeAuthError(Exception):
            pass

        pkg = types.ModuleType("notebooklm")
        pkg.NotebookLMClient = types.SimpleNamespace(
            from_storage=lambda **kw: _Ctx()
        )
        exc_mod = types.ModuleType("notebooklm.exceptions")
        exc_mod.AuthError = FakeAuthError
        pkg.exceptions = exc_mod

        self._saved = {k: sys.modules.get(k) for k in ("notebooklm", "notebooklm.exceptions")}
        sys.modules["notebooklm"] = pkg
        sys.modules["notebooklm.exceptions"] = exc_mod

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def capture(self, args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = asyncio.run(MOD.run(args))
        return rc, buf.getvalue()

    def test_list_prints_one_line_per_notebook(self):
        rc, out = self.capture(make_args(list=True))
        self.assertEqual(rc, 0)
        self.assertIn("My Thesis", out)
        self.assertIn("abc12345", out)
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_list_json_is_machine_readable(self):
        rc, out = self.capture(make_args(list=True, json=True))
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data[0]["title"], "My Thesis")
        self.assertEqual(data[0]["id"], NB.id)

    def test_export_prints_path_and_writes_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc, out = self.capture(make_args(output_dir=root))
            self.assertEqual(rc, 0)
            # stdout is the path we produced, so `cd "$(notebook-dl)"` works
            self.assertEqual(out.strip(), str(root))

            manifest = json.loads((root / "manifest.json").read_text())
            self.assertEqual(manifest["root"], str(root))
            self.assertEqual(len(manifest["notebooks"]), 1)
            self.assertEqual(manifest["notebooks"][0]["title"], "My Thesis")
            self.assertEqual(manifest["stats"]["sources"], 2)
            self.assertEqual(manifest["stats"]["failed"], 0)
            self.assertIn("run_id", manifest)

    def test_export_json_puts_manifest_on_stdout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc, out = self.capture(make_args(output_dir=root, json=True))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["stats"]["sources"], 2)

    def test_unmatched_selection_is_an_error(self):
        rc, out = self.capture(make_args(notebooks=["nonexistent"]))
        self.assertEqual(rc, 1)
        self.assertEqual(out, "", "no data on stdout when nothing was exported")


class TestHelpers(unittest.TestCase):
    def test_slug_is_filesystem_safe(self):
        self.assertEqual(MOD.slug("Hello, World! / v2"), "hello-world-v2")
        self.assertEqual(MOD.slug(""), "untitled")
        self.assertEqual(MOD.slug("  ../../etc/passwd  "), "etcpasswd",
                         "no path traversal survives slugging")
        self.assertLessEqual(len(MOD.slug("x" * 200)), 60)

    def test_jsonable_unwraps_enums_to_their_value(self):
        # Regression: notebooklm's Source.kind is a SourceType enum, and a bare
        # str() of it yields "SourceType.PASTED_TEXT" instead of "pasted_text".
        class SourceType(enum.Enum):
            PASTED_TEXT = "pasted_text"

        self.assertEqual(MOD.jsonable(SourceType.PASTED_TEXT), "pasted_text")
        self.assertEqual(MOD.jsonable({"kind": SourceType.PASTED_TEXT}),
                         {"kind": "pasted_text"})
        self.assertEqual(MOD.jsonable([SourceType.PASTED_TEXT]), ["pasted_text"])

    def test_front_matter_omits_empties_and_escapes_quotes(self):
        fm = MOD.front_matter(title='He said "hi"', url=None, kind="")
        self.assertIn('title: "He said \\"hi\\""', fm)
        self.assertNotIn("url", fm)
        self.assertNotIn("kind", fm)


if __name__ == "__main__":
    unittest.main()
