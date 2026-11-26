"""Optional Anthropic-model analysis: capability check, budget, cache, usage ledger.

ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
Absence of output verification is a design defect, not a runtime bug.
All LLM output must be treated as untrusted and validated explicitly.

The model's reply, and every cache entry (a stored reply), is parsed and
validated by `synthesis.parse_synthesis` against what the request carried
before anything uses it. A fresh reply that fails is never cached and never
patched locally: the model is shown its own reply and every problem the
validator found and asked once (`Config.corrections`, at most
MAX_CORRECTIONS) for a complete corrected reply, which goes through the same
parse and the same spending check. A reply that still fails is discarded and
the run's notes list its problems; every call's cost stays in the ledger. A valid
reply that departs from the caps and form the prompt asks for (too many
scenes, beats, findings or closing entries, long frame notes, beats not in
`mm:ss — what happens` form; see `synthesis.form_departures`) is kept as
returned: the result lists every departure in `form_departures`, the notes
say so, and the log has a warning. There is one request per run plus at most
`corrections` correction turns (none in batch mode); the batch wait is
bounded by `batch_wait_s` and SDK retries by `retries`.

Claude accepts text and still images (JPEG, PNG, GIF, WebP) — not audio or
video. So what leaves this machine is: downscaled JPEG stills, the transcript
text, the numeric measurements, and the screenplay text if one was given. The
model never hears the soundtrack or sees motion; the prompts say so, and every
finding it returns must name what it is based on.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

from .rubric import DIMENSIONS, SCALE
from .speech import clock
from .synthesis import SYNTH_SCHEMA, SynthesisContext, SynthesisInvalid, form_departures, parse_synthesis

LOG = logging.getLogger("video-analyze")

# USD per million tokens (input, output). Anthropic first-party list prices as
# of 2026-09-25; override with --price-in/--price-out when they change.
PRICES = {
    "claude-fable-5-1": (10.0, 50.0), "claude-fable-5": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0), "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0), "claude-opus-4-7": (5.0, 25.0), "claude-opus-4-6": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0), "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
}

# Vision limits (platform.claude.com/docs/en/build-with-claude/vision, read 2026-10-01).
IMAGE_PATCH = 28                 # an image costs ceil(w/28) * ceil(h/28) tokens
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MANY_IMAGE_THRESHOLD = 20        # above this, every image must be <= 2000 px per side
MANY_IMAGE_MAX_EDGE = 2000
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PAYLOAD = 20 * 1024 * 1024   # stay well under the 32 MB request limit
MAX_OUTPUT_TOKENS = 32000
BATCH_DISCOUNT = 0.5                   # Message Batches are billed at half price
NOTE_PROBLEMS = 8                      # validation problems quoted in a note; the log has them all
MAX_CORRECTIONS = 2                    # hard ceiling on correction turns per request
CORRECTION_PROBLEMS = 40               # validation problems quoted back to the model

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMUnavailable(Exception):
    """The model stage cannot run (no key, bad model, rejected key). Message is safe to print."""


class BudgetExceeded(Exception):
    pass


@dataclass
class Config:
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    api_key_env: str = "ANTROPIC_API_KEY"
    max_usd: float = 2.0
    max_frames: int = 40
    frame_max_edge: int = 1024
    retries: int = 4
    timeout_s: float = 600.0
    use_cache: bool = True
    fallback: bool = True
    send_frames: bool = True
    send_transcript: bool = True
    price_in: float | None = None
    price_out: float | None = None
    cache_dir: Path | None = None
    screenplay_max_chars: int = 60000
    batch: bool = False
    batch_wait_s: float = 3600.0
    batch_poll_s: float = 30.0
    corrections: int = 1


def correction_prompt(problems: list[str]) -> str:
    """The follow-up turn after a reply failed validation: the problems, verbatim, and what to return."""
    shown = problems[:CORRECTION_PROBLEMS]
    more = (f"\n(and {len(problems) - CORRECTION_PROBLEMS} more of the same kinds)"
            if len(problems) > CORRECTION_PROBLEMS else "")
    return ("Your reply failed validation and cannot be used. The validator found:\n"
            + "\n".join(f"- {p}" for p in shown) + more
            + "\n\nReturn the complete analysis again, in the same schema, with every one of these "
            "problems corrected. Change only what the problems require; keep everything else as it was. "
            "A beat outside its scene means either the beat's timestamp or the scene's start_s/end_s is "
            "wrong: fix whichever disagrees with the stills and the transcript, and keep scenes in order "
            "without overlap.")


@dataclass
class Ledger:
    limit_usd: float
    calls: list[dict] = field(default_factory=list)

    @property
    def spent(self) -> float:
        return sum(c["cost_usd"] for c in self.calls)

    def to_dict(self) -> dict:
        return {"limit_usd": self.limit_usd, "spent_usd": round(self.spent, 4),
                "input_tokens": sum(c["input_tokens"] for c in self.calls),
                "output_tokens": sum(c["output_tokens"] for c in self.calls),
                "calls": self.calls}


def image_tokens(width: int, height: int) -> int:
    return math.ceil(width / IMAGE_PATCH) * math.ceil(height / IMAGE_PATCH)


def prepare_image(path: Path, max_edge: int) -> dict:
    """Downscale to `max_edge` and encode as JPEG; returns bytes plus what the manifest records."""
    with Image.open(path) as img:
        img = img.convert("RGB")
        scale = min(1.0, max_edge / max(img.size))
        if scale < 1:
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        data = buf.getvalue()
        return {"data": data, "width": img.width, "height": img.height, "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "tokens": image_tokens(img.width, img.height)}


SYSTEM = """\
You are analysing how a video was made — its creative construction and its technical execution — for the person who made it, so they can learn from it and improve the next one.

What you have, and what you do not. You cannot watch or listen to the video. You are given still frames sampled from it (each labelled with a frame id, a timestamp and the shot it belongs to), a timestamped transcript produced by speech recognition, numeric measurements made locally (cut detection over every frame, loudness, pitch, on-screen text read by OCR, and so on), and sometimes the screenplay or storyboard. You never see motion between frames and you never hear the soundtrack. Anything about movement, easing, music, sound effects or vocal delivery can only be reasoned from the measurements and the transcript, and you should say so each time.

Why the evidence labels matter. The reader will act on this analysis, and a confident claim built on a single still does more harm than an honest "could not tell". So every finding names its basis: `direct_frames` for what is visible in the stills you were shown, `transcript` for what the recognised speech says, `local_measurement` for what the numbers show, `screenplay` for what the supplied script says, and `inference` for a conclusion that goes beyond those. In each finding's `when`, give the timestamps (mm:ss) and frame ids that support it, and set confidence by how directly the evidence shows it: high when you can point at it, low when you are extrapolating from sparse samples. The stills cover only a fraction of the frames, so do not describe the whole video as if you had seen all of it.

Scoring. Give one score entry for each rubric dimension, from 1 to 5 using the anchors supplied, and use 0 when the material you were given cannot support a score at all (for example, music quality with no way to hear it). A low-confidence score with a clear rationale is more useful than a guess presented as fact.

Keep promotion apart from the work. Sponsor reads, ads, brand idents and title cards, subscribe or membership pitches, patron credits and end cards are packaging, not the piece being studied, and judging them together would blur both. Give every scene a `kind`, and put a boundary wherever the video moves between content and one of the other kinds, even mid-shot (the measurements list transcript passages that sound promotional as candidates; confirm or reject them from the stills and transcript). Base the scores, findings, strengths, weaknesses, reusable techniques and improvements on `content` scenes only. If something about a non-content scene is worth saying, say it in that scene's purpose or beats, or in a finding that states plainly it concerns the sponsor segment or the end card.

Retention and audience claims are hypotheses, because no audience analytics were supplied; phrase them that way. For references and influences, mark one `verified` only when the video itself credits or names it (in the transcript, on-screen text or screenplay); stylistic resemblances are `inferred`. Do not identify real people from their appearance.

Finish with what the maker can use: what works, what does not, techniques worth reusing, and improvements ordered by how much they would help.

Be economical with words: the reader wants the points, and every output token costs money. Keep each evidence string to one sentence, give at most five findings per dimension (the ones that matter most), at most twelve scenes with up to five beats each (each beat written as `mm:ss — what happens`), at most six entries in each closing list, and one note of under 25 words per still in frame_notes. Every beat's timestamp must fall inside its own scene's start_s–end_s, so set a scene's start_s no later than its first beat.
"""


class Analyst:
    """Runs the model stage. `client` may be injected for tests."""

    def __init__(self, cfg: Config, client=None):
        self.cfg = cfg
        self.ledger = Ledger(cfg.max_usd)
        self.caps: dict = {}
        self.manifest: dict = {"destination": "Anthropic API (api.anthropic.com)", "model": cfg.model,
                               "frames": [], "text_chars": {}, "requests": 0}
        self.notes: list[str] = []
        self._fallback = cfg.fallback
        if client is None:
            key = os.environ.get(cfg.api_key_env, "").strip()
            if not key:
                raise LLMUnavailable(f"environment variable {cfg.api_key_env} is not set")
            import anthropic
            client = anthropic.Anthropic(api_key=key, max_retries=cfg.retries, timeout=cfg.timeout_s)
        self.client = client

    # ── capability check ──
    def verify_model(self) -> dict:
        """Ask the Models API what the chosen model accepts before sending anything to it."""
        import anthropic
        try:
            m = self.client.models.retrieve(self.cfg.model)
        except anthropic.AuthenticationError:
            raise LLMUnavailable(f"the key in {self.cfg.api_key_env} was rejected by the API") from None
        except anthropic.NotFoundError:
            raise LLMUnavailable(f"model {self.cfg.model!r} is not available to this key") from None
        except anthropic.APIConnectionError:
            raise LLMUnavailable("could not reach the Anthropic API") from None
        caps = getattr(m, "capabilities", None) or {}
        if not isinstance(caps, dict):   # the SDK returns a typed object; older versions a dict
            caps = caps.to_dict() if hasattr(caps, "to_dict") else dict(caps)

        def sup(*path) -> bool:
            node = caps
            for p in path:
                node = node.get(p, {}) if isinstance(node, dict) else {}
            return bool(node.get("supported")) if isinstance(node, dict) else False

        self.caps = {
            "model": getattr(m, "id", self.cfg.model),
            "max_input_tokens": getattr(m, "max_input_tokens", None),
            "max_output_tokens": getattr(m, "max_tokens", None),
            "image_input": sup("image_input"),
            "structured_outputs": sup("structured_outputs"),
            "adaptive_thinking": sup("thinking", "types", "adaptive"),
            "effort": sup("effort", self.cfg.effort),
            "audio_input": False, "video_input": False,
            "max_images_per_request": 100 if (getattr(m, "max_input_tokens", 0) or 0) <= 200_000 else 600,
        }
        if not self.caps["structured_outputs"]:
            raise LLMUnavailable(f"model {self.cfg.model!r} does not support structured outputs")
        if not self.caps["image_input"]:
            self.notes.append("The model does not accept images; no frames were sent.")
        return self.caps

    # ── pricing and budget ──
    def _price(self, model: str) -> tuple[float, float]:
        if self.cfg.price_in is not None and self.cfg.price_out is not None:
            return self.cfg.price_in, self.cfg.price_out
        for name, price in PRICES.items():
            if model == name or model.startswith(name + "-"):
                return price
        raise LLMUnavailable(f"no price known for model {model!r}; pass --price-in and --price-out "
                             "so the spending limit can be enforced")

    def estimate(self, content: list[dict], system: str, max_tokens: int) -> tuple[int, float]:
        """Upper-bound input tokens and cost of a request (text at 2.5 chars/token, full output)."""
        tokens = len(system) * 2 // 5
        for block in content:
            tokens += block["_tokens"] if block["type"] == "image" else len(block["text"]) * 2 // 5 + 4
        pin, pout = self._price(self.cfg.model)
        cost = (tokens * pin + max_tokens * pout) / 1e6
        return tokens, cost * (BATCH_DISCOUNT if self.cfg.batch else 1.0)

    # ── one request ──
    def _reject(self, what: str, problems: list[str]) -> None:
        """Record why model output was not used: a bounded note, and every problem in the log."""
        self._record(f"{what} ({len(problems)} problem{'' if len(problems) == 1 else 's'})", problems)

    def _record(self, what: str, problems: list[str]) -> None:
        """A note naming at most NOTE_PROBLEMS of `problems`; the log gets them all."""
        shown = "; ".join(problems[:NOTE_PROBLEMS])
        more = f"; and {len(problems) - NOTE_PROBLEMS} more" if len(problems) > NOTE_PROBLEMS else ""
        self.notes.append(f"{what}: {shown}{more}.")
        LOG.warning("model: %s: %s", what, "; ".join(problems))

    def call(self, name: str, content: list[dict], schema: dict, max_tokens: int,
             parse: Callable[[str], Any]) -> Any | None:
        """Send one structured request; return `parse(reply text)`, or None if it cannot be used.

        ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
        Absence of output verification is a design defect, not a runtime bug.
        All LLM output must be treated as untrusted and validated explicitly.

        `parse` must raise SynthesisInvalid on any defect. A cached reply goes
        through `parse` too and is ignored if it fails. A fresh reply rejected
        by `parse` is never cached or patched: the model gets its reply and the
        problems back and is asked for a complete corrected reply, at most
        `corrections` times (never in batch mode), each turn passing the same
        spending check and the same `parse`. A reply that is refused, cut off,
        without exactly one text block, or still rejected after the last turn
        is discarded with a note. Every call's cost stays in the ledger.
        """
        wire = [{k: v for k, v in b.items() if not k.startswith("_")} for b in content]
        key = hashlib.sha256(json.dumps(
            {"model": self.cfg.model, "effort": self.cfg.effort, "system": SYSTEM, "schema": schema,
             "content": [b.get("_sha", b.get("text")) for b in content]},
            sort_keys=True).encode()).hexdigest()
        cache_file = self.cfg.cache_dir / f"{key}.json" if self.cfg.cache_dir else None
        if self.cfg.use_cache and cache_file and cache_file.is_file():
            try:
                cached = parse(cache_file.read_text(encoding="utf-8"))
            except SynthesisInvalid as e:
                self._reject(f"The cached {name} response failed validation and was ignored", e.problems)
            except UnicodeDecodeError:
                self._reject(f"The cached {name} response failed validation and was ignored",
                             ["the cache entry is not UTF-8 text"])
            else:
                LOG.info("model: %s served from local cache", name)
                self.ledger.calls.append({"call": name, "cached": True, "model": self.cfg.model,
                                          "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
                return cached

        messages: list[dict] = [{"role": "user", "content": wire}]
        est_tokens, _ = self.estimate(content, SYSTEM, max_tokens)
        corrections = 0 if self.cfg.batch else max(0, min(self.cfg.corrections, MAX_CORRECTIONS))
        for turn in range(corrections + 1):
            label = name if turn == 0 else f"{name} correction {turn}"
            try:
                self._check_budget(label, messages, max_tokens, est_tokens)
            except BudgetExceeded as e:
                if turn == 0:
                    raise
                self.notes.append(f"The {name} response was discarded and no correction was requested: {e}.")
                LOG.warning("model: %s", e)
                return None
            message = self._request(label, messages, schema, max_tokens, cache_file)
            if message is None:
                return None
            if message.stop_reason == "refusal":
                self.notes.append(f"The model declined the {label} request.")
                return None
            if message.stop_reason == "max_tokens":
                self.notes.append(f"The {label} response hit the {max_tokens}-token output cap and was discarded.")
                return None
            texts = [b.text for b in message.content if b.type == "text"]
            try:
                if len(texts) != 1:
                    raise SynthesisInvalid(["the reply has no text block"] if not texts
                                           else [f"the reply has {len(texts)} text blocks, expected 1"])
                parsed = parse(texts[0])
            except SynthesisInvalid as e:
                if turn < corrections and len(texts) == 1:
                    self._reject(f"The {label} response failed validation; the model was asked to correct it",
                                 e.problems)
                    prompt = correction_prompt(e.problems)
                    messages = messages + [{"role": "assistant", "content": texts[0]},
                                           {"role": "user", "content": prompt}]
                    est_tokens += (len(texts[0]) + len(prompt)) * 2 // 5 + 8
                    continue
                self._reject(f"The {label} response failed validation and was discarded", e.problems)
                return None
            if turn:
                self.notes.append(f"The {name} response passed validation after {turn} correction "
                                  f"turn{'' if turn == 1 else 's'}.")
            if self.cfg.use_cache and cache_file:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(parsed.to_dict()), encoding="utf-8")
            return parsed
        return None

    def _check_budget(self, name: str, messages: list[dict], max_tokens: int, est_tokens: int) -> None:
        """Raise BudgetExceeded if this request could push spending past the limit or the context window."""
        pin, pout = self._price(self.cfg.model)
        scale = BATCH_DISCOUNT if self.cfg.batch else 1.0
        est_cost = (est_tokens * pin + max_tokens * pout) / 1e6 * scale
        # The local estimate is rough; the token-counting endpoint is exact and free,
        # so use it for the spending check whenever it answers.
        try:
            exact = self.client.messages.count_tokens(
                model=self.cfg.model, system=SYSTEM, messages=messages).input_tokens
            est_tokens = exact
            est_cost = (exact * pin + max_tokens * pout) / 1e6 * scale
        except Exception as e:  # counting is an optimisation; any failure falls back to the estimate
            LOG.debug("model: token count unavailable (%s); using the local estimate", type(e).__name__)
        if self.ledger.spent + est_cost > self.ledger.limit_usd:
            raise BudgetExceeded(
                f"{name} could cost up to ${est_cost:.2f}; ${self.ledger.spent:.2f} of the "
                f"${self.ledger.limit_usd:.2f} limit is already spent")
        limit = self.caps.get("max_input_tokens")
        if limit and est_tokens > limit:
            raise BudgetExceeded(f"{name} needs about {est_tokens:,} input tokens; the model accepts {limit:,}")

    def _request(self, name: str, messages: list[dict], schema: dict, max_tokens: int,
                 cache_file: Path | None):
        """Send one request and record its cost; None (with a note) when no reply came back."""
        import anthropic
        try:
            message = self._send(messages, schema, max_tokens, cache_file)
            if message is None:      # a batch that is still processing, or one that failed
                return None
        except anthropic.AuthenticationError:
            raise LLMUnavailable(f"the key in {self.cfg.api_key_env} was rejected by the API") from None
        except anthropic.RateLimitError:
            self.notes.append(f"The {name} request was rate-limited after {self.cfg.retries} retries and was skipped.")
            return None
        except anthropic.APIStatusError as e:
            self.notes.append(f"The {name} request failed with HTTP {e.status_code}: {e.message}")
            LOG.warning("model: %s failed with HTTP %s: %s", name, e.status_code, e.message)
            return None
        except anthropic.APIConnectionError:
            self.notes.append(f"The {name} request could not reach the API and was skipped.")
            return None
        self.manifest["requests"] += 1
        usage = message.usage
        served = getattr(message, "model", self.cfg.model) or self.cfg.model
        tokens_in = (usage.input_tokens + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
                     + (getattr(usage, "cache_read_input_tokens", 0) or 0))
        try:
            pin, pout = self._price(served)
        except LLMUnavailable:
            pin, pout = self._price(self.cfg.model)
        cost = (tokens_in * pin + usage.output_tokens * pout) / 1e6
        if self.cfg.batch:
            cost *= BATCH_DISCOUNT
        self.ledger.calls.append({
            "call": name, "cached": False, "batch": self.cfg.batch, "model": served, "input_tokens": tokens_in,
            "output_tokens": usage.output_tokens, "cost_usd": round(cost, 5),
            "stop_reason": message.stop_reason, "request_id": getattr(message, "_request_id", None)})
        LOG.info("model: %s — %s in / %s out tokens, $%.3f (total $%.2f of $%.2f)", name,
                 f"{tokens_in:,}", f"{usage.output_tokens:,}", cost, self.ledger.spent, self.ledger.limit_usd)
        return message

    def _send(self, messages: list[dict], schema: dict, max_tokens: int, cache_file: Path | None = None):
        import anthropic
        kwargs: dict = {
            "model": self.cfg.model, "max_tokens": max_tokens, "system": SYSTEM,
            "messages": messages,
            "output_config": {"format": {"type": "json_schema", "schema": schema}},
        }
        if self.caps.get("effort"):
            kwargs["output_config"]["effort"] = self.cfg.effort
        if self.caps.get("adaptive_thinking"):
            kwargs["thinking"] = {"type": "adaptive"}
        if self.cfg.batch:
            return self._send_batch(kwargs, cache_file)
        # Server-side fallback re-runs a request another model's safety classifier
        # declined; if this account or SDK rejects the parameter, carry on without it.
        if self._fallback:
            try:
                with self.client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default",
                                                      **kwargs) as stream:
                    return stream.get_final_message()
            except (anthropic.BadRequestError, TypeError) as e:
                if "fallback" not in str(e).lower() and "beta" not in str(e).lower():
                    raise
                LOG.warning("model: server-side fallback not accepted (%s); retrying without it",
                            getattr(e, "message", type(e).__name__))
                self._fallback = False
                self.notes.append("Server-side refusal fallback was not accepted and was switched off.")
        with self.client.messages.stream(**kwargs) as stream:
            return stream.get_final_message()

    def _send_batch(self, params: dict, cache_file: Path | None):
        """Submit through the Message Batches API (half price, asynchronous) and wait for it.

        The batch id is written next to the cache entry before waiting, so an
        interrupted or timed-out run collects the same batch on the next run
        instead of paying for a second one. Fallbacks are not available on batches.
        """
        pending = cache_file.with_suffix(".batch") if cache_file else None
        batch_id = pending.read_text(encoding="utf-8").strip() if pending and pending.is_file() else None
        if batch_id:
            LOG.info("model: collecting batch %s submitted by an earlier run", batch_id)
        else:
            batch = self.client.messages.batches.create(requests=[{"custom_id": "analysis", "params": params}])
            batch_id = batch.id
            if pending:
                pending.parent.mkdir(parents=True, exist_ok=True)
                pending.write_text(batch_id, encoding="utf-8")
            LOG.info("model: submitted batch %s (half price; usually done within minutes, up to an hour)", batch_id)
        deadline = time.monotonic() + self.cfg.batch_wait_s
        while True:
            batch = self.client.messages.batches.retrieve(batch_id)
            if batch.processing_status == "ended":
                break
            if time.monotonic() >= deadline:
                self.notes.append(f"Batch {batch_id} was still processing after {self.cfg.batch_wait_s:.0f}s; "
                                  "run the same command again to collect it at no extra cost.")
                return None
            time.sleep(self.cfg.batch_poll_s)
        if pending:
            pending.unlink(missing_ok=True)
        for item in self.client.messages.batches.results(batch_id):
            if item.result.type == "succeeded":
                return item.result.message
            self.notes.append(f"Batch {batch_id} ended without a result ({item.result.type}).")
        return None

    def select_frames(self, frames: list[dict]) -> tuple[list[dict], int]:
        """Stills worth paying for: drop near-duplicates of the previous kept still, then thin evenly."""
        kept, last, dropped = [], None, 0
        for f in frames:
            with Image.open(f["path"]) as img:
                thumb = np.asarray(img.convert("L").resize((16, 16)), dtype=np.float32)
            if last is not None and float(np.abs(thumb - last).mean()) < 4.0:
                dropped += 1
                continue
            kept.append(f)
            last = thumb
        cap = min(self.cfg.max_frames, self.caps.get("max_images_per_request") or 100)
        if len(kept) > cap:
            step = len(kept) / cap
            kept = [kept[int(i * step)] for i in range(cap)]
        return kept, dropped

    # ── content builders ──
    def _frame_blocks(self, frames: list[dict], shots: dict[int, dict]) -> tuple[list[dict], list[str]]:
        """Image blocks for the stills that fit, and the ids of the stills actually included."""
        blocks, sent = [], []
        edge = self.cfg.frame_max_edge
        if len(frames) > MANY_IMAGE_THRESHOLD:
            edge = min(edge, MANY_IMAGE_MAX_EDGE)
        payload = 0
        for f in frames:
            img = prepare_image(Path(f["path"]), edge)
            payload += img["bytes"]
            if payload > MAX_IMAGE_PAYLOAD:
                self.notes.append(f"Stills from {f['id']} onward were not sent: the request would exceed the size limit.")
                break
            if img["bytes"] > MAX_IMAGE_BYTES:
                self.notes.append(f"Frame {f['id']} exceeded the 10 MB image limit and was not sent.")
                continue
            shot = shots.get(f["shot"])
            label = f"Frame {f['id']} | t={clock(f['t'])}"
            if shot:
                label += f" | shot {shot['id']} ({clock(shot['start'])}–{clock(shot['end'])})"
            blocks.append({"type": "text", "text": label})
            sent.append(f["id"])
            blocks.append({"type": "image", "_tokens": img["tokens"], "_sha": img["sha256"],
                           "source": {"type": "base64", "media_type": "image/jpeg",
                                      "data": base64.standard_b64encode(img["data"]).decode()}})
            if not any(m["id"] == f["id"] and m["sha256"] == img["sha256"] for m in self.manifest["frames"]):
                self.manifest["frames"].append({"id": f["id"], "t": f["t"], "width": img["width"],
                                                "height": img["height"], "bytes": img["bytes"],
                                                "sha256": img["sha256"]})
        return blocks, sent

    def build(self, analysis: dict, transcript_text: str | None, screenplay_text: str | None) -> dict:
        """Assemble the single request: the selected stills that fit, plus all text. Sends nothing.

        `frames` is the number of stills in the request, which can be fewer
        than were selected when the size limits drop some.
        """
        shots = {s["id"]: s for s in analysis["shots"]}
        frames, dropped = [], 0
        if self.cfg.send_frames and self.caps.get("image_input"):
            frames, dropped = self.select_frames([f for f in analysis["frames"] if f.get("path")])
        parts = [
            "RUBRIC\n" + rubric_text(),
            "LOCAL MEASUREMENTS (JSON)\n" + json.dumps(compact(analysis), ensure_ascii=False,
                                                       separators=(",", ":")),
            "SHOTS (id, start, end, seconds, motion)\n" + "\n".join(
                f"{s['id']}\t{clock(s['start'])}\t{clock(s['end'])}\t{s['duration']}\t{s['motion']}"
                for s in analysis["shots"]),
        ]
        transcript_sent = bool(transcript_text and self.cfg.send_transcript)
        if transcript_sent:
            parts.append("TRANSCRIPT (speech recognition; may contain errors)\n" + transcript_text)
            self.manifest["text_chars"]["transcript"] = len(transcript_text)
        if screenplay_text:
            parts.append("SCREENPLAY / STORYBOARD (as supplied)\n" + screenplay_text)
            self.manifest["text_chars"]["screenplay"] = len(screenplay_text)
        blocks, sent = self._frame_blocks(frames, shots)
        length = clock(analysis["probe"].get("duration_s") or 0)
        if sent:
            stills = (f"The stills above show {len(sent)} moment{'' if len(sent) == 1 else 's'} "
                      f"of a {length} video.")
        else:
            stills = f"No stills are included; the video runs {length}."
        parts.append(
            "Analyse this video against every rubric dimension. Build the scene breakdown from the "
            "shots, the stills and the transcript; give each scene its time range, its purpose and its "
            "beats. If a screenplay is included, compare it with what was rendered and list omissions, "
            "inconsistencies and execution gaps; otherwise set screenplay_comparison.available to false "
            "and leave its lists empty. " + stills)
        self.manifest["text_chars"]["measurements"] = len(parts[1])
        content = blocks + [{"type": "text", "text": "\n\n".join(parts)}]
        tokens, ceiling = self.estimate(content, SYSTEM, MAX_OUTPUT_TOKENS)
        return {"content": content, "frames": len(sent), "near_duplicates_skipped": dropped,
                "input_tokens_estimate": tokens, "cost_ceiling_usd": round(ceiling, 2),
                "context": SynthesisContext(
                    duration_s=analysis["probe"].get("duration_s") or None,
                    frames_sent=frozenset(sent),
                    frames_known=frozenset(f["id"] for f in analysis.get("frames", [])),
                    transcript_sent=transcript_sent, screenplay_sent=bool(screenplay_text))}

    def run(self, analysis: dict, transcript_text: str | None, screenplay_text: str | None) -> dict:
        """One request for the whole analysis. Refuses to send past the spending limit.

        ARCHITECTURAL REQUIREMENT: LLMs will always produce some form of error.
        Absence of output verification is a design defect, not a runtime bug.
        All LLM output must be treated as untrusted and validated explicitly.

        Everything goes in a single request so each still is paid for once and
        the model judges the stills, transcript and measurements together.
        `synthesis` is the validated reply as plain data, or None with the
        reason in `notes`. `form_departures` lists where a kept reply departs
        from the caps and form the prompt asks for; nothing is cut to fit.
        """
        plan = self.build(analysis, transcript_text, screenplay_text)
        result: dict = {"model": self.cfg.model, "capabilities": self.caps, "frames_sent": plan["frames"],
                        "near_duplicate_stills_skipped": plan["near_duplicates_skipped"],
                        "batch": self.cfg.batch, "synthesis": None, "form_departures": [], "stopped": None}
        try:
            ctx = plan["context"]
            synth = self.call("analysis", plan["content"], SYNTH_SCHEMA, MAX_OUTPUT_TOKENS,
                              parse=lambda text: parse_synthesis(text, ctx))
            if synth is not None:
                result["synthesis"] = synth.to_dict()
                result["form_departures"] = departures = form_departures(synth, ctx)
                if departures:
                    n = len(departures)
                    self._record(f"The analysis departs from the requested form in {n} "
                                 f"place{'' if n == 1 else 's'} and was kept as returned", departures)
        except BudgetExceeded as e:
            result["stopped"] = str(e)
            self.notes.append(f"Nothing was sent: {e}.")
            LOG.warning("model: %s", e)
        result["notes"] = self.notes
        return result


def rubric_text() -> str:
    lines = ["Scale: " + " ".join(f"{k} = {v}" for k, v in sorted(SCALE.items(), reverse=True)),
             "0 = cannot be assessed from the material supplied."]
    for d in DIMENSIONS:
        lines.append(f"- {d['id']} ({d['name']}): " + "; ".join(d["criteria"]))
    return "\n".join(lines)


def compact(analysis: dict) -> dict:
    """The measurements worth paying to send: summaries, no raw series, no file paths.

    On-screen text is listed once per change, not once per still, and long
    lists are trimmed to their most informative entries.
    """
    audio = {k: v for k, v in (analysis.get("audio") or {}).items() if k not in ("momentary", "onsets")}
    if "silences" in audio:
        audio["silences"] = sorted((s for s in audio["silences"] if s["duration"] >= 1.5),
                                   key=lambda s: -s["duration"])[:20]
    speech = dict(analysis.get("speech") or {})
    speech["low_confidence_words"] = (speech.get("low_confidence_words") or [])[:8]
    speech["pauses_over_1_5s"] = (speech.get("pauses_over_1_5s") or [])[:20]
    on_screen, previous = [], None
    for f in analysis.get("frames", []):
        lines = [l["text"] for l in (f.get("text") or {}).get("lines", [])]
        if lines and lines != previous:
            on_screen.append({"frame": f["id"], "t": f["t"], "text": lines})
        previous = lines
    quality = {k: (v[:8] if isinstance(v, list) else v) for k, v in (analysis.get("quality") or {}).items()}
    return {
        "probe": analysis["probe"], "pacing": analysis.get("pacing"), "visual": analysis.get("visual"),
        "quality": quality, "audio": audio, "speech": speech, "text": analysis.get("text"),
        "on_screen_text_by_still": on_screen,
        "gradual_transitions": analysis.get("gradual_transitions", [])[:20],
        "black": (analysis.get("black") or [])[:20], "freezes": (analysis.get("freezes") or [])[:20],
        "platform": analysis.get("platform"),
        "promotional_candidates_from_transcript": analysis.get("promo_candidates", []),
        "screenplay_text_coverage": {k: v for k, v in (analysis.get("screenplay") or {}).items() if k != "rows"},
        "local_findings": [{k: f[k] for k in ("dimension", "severity", "claim", "confidence")}
                           for f in analysis.get("findings", [])],
        "drop_off_hypotheses": [h["hypothesis"] for h in analysis.get("hypotheses", [])][:20],
        "coverage": analysis.get("coverage"),
    }
