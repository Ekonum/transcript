"""Cloud transcription via the Gemini API.

Counterpart of the local MLX Whisper stack: a single ``generateContent``
call returns the transcript with timestamps, speaker attribution, a
suggested title, the technical terms and the uncertain passages — work
the local pipeline spreads over five separate phases (Whisper +
multipass + diarisation + LLM title + LLM corrections).

Design constraints, in line with ``odoo_client.py``:

* No third-party SDK — pure ``urllib.request`` + ``certifi`` so the
  PyInstaller bundle doesn't grow and there's no dependency drift.
* Every user-facing error is raised as :class:`CloudTranscriptionError`
  with a French, actionable message.
* Cost is a first-class concern: the catalogue below carries the
  official per-token prices, :func:`estimate_cloud_cost` projects a
  job's cost from the audio duration *before* anything is uploaded,
  and :func:`compute_cost_usd` converts the API's real usage counters
  into dollars after each call.

Audio handling: Gemini tokenises audio at a flat 32 tokens/second and
internally resamples to 16 kbps mono, so we upload a compact MP3
(mono / 16 kHz / 64 kbps ≈ 28 MB per hour) instead of the 115 MB/h WAV
the local pipeline uses. Long meetings are split into fixed windows so
each response stays well under the model's output-token ceiling; the
speaker map discovered in earlier windows is fed back into later ones
to keep labels consistent across the whole meeting.
"""

from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from cloud_http import direct_opener

try:
    import certifi
except ImportError:  # pragma: no cover - certifi ships with the bundle
    certifi = None  # type: ignore[assignment]


GEMINI_API_BASE = "https://generativelanguage.googleapis.com"
OPENAI_API_BASE = "https://api.openai.com"
ASSEMBLYAI_API_BASE = "https://api.assemblyai.com"
DEEPGRAM_API_BASE = "https://api.deepgram.com"
GLADIA_API_BASE = "https://api.gladia.io"

# Gemini bills audio input at a fixed rate regardless of content.
AUDIO_TOKENS_PER_SECOND = 32

# Empirical output budget: a dense one-hour French meeting renders to
# roughly 9-10k words; serialised as timestamped JSON segments that's
# ~600 tokens of JSON per minute of speech. Thinking tokens (billed as
# output on Gemini 3.x) add on top — covered by the safety margin in
# the estimate.
ESTIMATED_OUTPUT_TOKENS_PER_AUDIO_SECOND = 10

# Default window for the multimodal LLMs (Gemini): 30 minutes ≈ 57 600
# audio tokens in and ≈ 18 000 JSON tokens out — keeps each response
# under the output-token ceiling and shows per-window progress.
CLOUD_CHUNK_SECONDS = 30 * 60

# Don't bother slicing when the overshoot is marginal.
_CHUNK_TOLERANCE_SECONDS = 5 * 60

# Per-provider single-request ceiling, in minutes. Chunking is a
# technical necessity that differs by provider, NOT a quality knob —
# so the engine decides, never the user:
#   * gemini  — 30 min: output-token ceiling on long meetings.
#   * openai  — 40 min: the /v1/audio/transcriptions 25 MB request cap
#               (~52 min of our 64 kbps mono MP3; 40 leaves margin).
#   * gladia  — 120 min: 135-min hard limit; staying whole keeps the
#               native diarisation consistent across the meeting.
#   * assemblyai / deepgram — long-audio async, effectively whole-file.
# Dedicated STT (gladia/assemblyai/deepgram) therefore send the WHOLE
# meeting in one job for typical durations → coherent speaker labels,
# which per-window chunking would fragment. A model entry may override
# with its own ``max_chunk_minutes``.
_PROVIDER_CHUNK_MINUTES: dict[str, int] = {
    "gemini": 30,
    "openai": 40,
    "gladia": 120,
    "assemblyai": 180,
    "deepgram": 120,
}


def chunk_seconds_for_model(model_id: str) -> float:
    entry = cloud_model_entry(model_id)
    minutes = entry.get("max_chunk_minutes")
    if not minutes:
        minutes = _PROVIDER_CHUNK_MINUTES.get(entry.get("provider", ""), 30)
    return float(minutes) * 60.0


_CLOUD_ROLE = "cloud_transcription"

# Catalogue surfaced in the SwiftUI Models tab next to the local
# checkpoints. Two billing models live side by side:
#
#  * ``billing == "per_token"`` (the multimodal LLMs — Gemini): cost
#    is metered on the real ``usageMetadata`` counters, so the entry
#    carries ``price_in_per_1m`` (audio input) and ``price_out_per_1m``
#    (text output) in USD per million tokens.
#  * ``billing == "per_hour"`` (dedicated STT — AssemblyAI, Deepgram,
#    Gladia, OpenAI transcribe): providers bill on audio duration, so
#    the entry carries ``price_per_hour`` and we derive cost from the
#    chunk length.
#
# ``needs_enrichment`` marks the providers that return only a raw
# transcript (+ native diarisation) and therefore lean on the LLM
# post-pass for a title, speaker *names* and business-glossary
# corrections. The full-bundle providers (Gemini) return all of that
# in one call and set it to False.
#
# ``thinking`` (Gemini only) caps reasoning tokens — transcription is
# perception work, extended thinking only burns output budget.
# "level_low" is the Gemini 3.x dial, "budget_zero" the 2.5 one; the
# client retries without the knob if the API rejects it.
#
# Prices are June 2026 list rates from each vendor's pricing page.
# Per-hour figures pick the *conservative* (higher) tier when a
# vendor has volume discounts, so the budget guard never under-bills.
CLOUD_TRANSCRIPTION_MODELS: list[dict] = [
    {
        # Google's pitch: GA at launch, most intelligent Flash yet —
        # built for long-horizon engineering and autonomous agents, and
        # beating most larger frontier models on DeepSWE v1.1 at a
        # fraction of their cost. Same price as 3.7 Flash, so this is a
        # straight upgrade rather than a trade-off.
        # INTRODUCTORY PRICE — $0.75/$3.75 per 1M in/out tokens runs
        # through 2026-12-31; standard $1.50/$7.50 kicks in 2027-01-01.
        # Update these two fields then, or the budget guard will
        # under-estimate cost. (3.7 Flash below carries the same
        # deadline.)
        "id": "gemini-3.8-flash",
        "label": "Gemini 3.8 Flash",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "balanced",
        "language": ["multi"],
        "default": True,
        "billing": "per_token",
        "price_in_per_1m": 0.75,
        "price_out_per_1m": 3.75,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    {
        # Released 2026-11-12. Generation 4, mid-range: $1.50/$7.50 per 1M
        # in/out tokens (twice 3.8 Flash's introductory price, the same as
        # its standard price from 2027-01-01). On the 20/11 bench (a full
        # 8 min 45 meeting against a Gemini 4 Carbon draft), the light
        # setting cut the word gap from 20.7 % to 16.7 % and kept the three
        # speakers, at about four times Flash's cost. Offered as an admin
        # choice, not the default: the reference is not yet checked by ear.
        "id": "gemini-4-hydrogen",
        "label": "Gemini 4 Hydrogen",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "heavy",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 1.50,
        "price_out_per_1m": 7.50,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    {
        # Released ~2026-08. Google's pitch: GA (not preview, unlike 3.6
        # at its own launch) — Pro-level agentic/coding capability at
        # Flash cost, better instruction-following than 3.6 Flash.
        # INTRODUCTORY PRICE — $0.75/$3.75 per 1M in/out tokens expires
        # 2026-12-31, after which it reverts to $1.50/$7.50 (same as
        # 3.6 Flash today). Update these two fields when that lapses, or
        # the budget guard will under-estimate cost from January 2027.
        # Chosen as the new default per user's explicit call — GA status
        # lowers (doesn't eliminate) day-one capacity risk; the cloud
        # retry/fail-over machinery (backoff, cloud_fallback_models,
        # stay_cloud policy) already covers a rationed spell either way.
        "id": "gemini-3.7-flash",
        "label": "Gemini 3.7 Flash",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "balanced",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 0.75,
        "price_out_per_1m": 3.75,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    {
        # Released 2026-07-21. Google's official pitch: same 1M-token
        # context, frontier-level intelligence, lower cost than 3.5 Flash
        # (17% fewer output tokens on Artificial Analysis Index).
        "id": "gemini-3.6-flash",
        "label": "Gemini 3.6 Flash",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "balanced",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 1.50,
        "price_out_per_1m": 7.50,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    {
        "id": "gemini-3.5-flash",
        "label": "Gemini 3.5 Flash",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "balanced",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 1.50,
        "price_out_per_1m": 9.00,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    {
        "id": "gemini-3.1-pro-preview",
        "label": "Gemini 3.1 Pro (préversion)",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "heavy",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 4.00,
        "price_out_per_1m": 18.00,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    {
        "id": "gemini-2.5-flash",
        "label": "Gemini 2.5 Flash",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "light",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 1.00,
        "price_out_per_1m": 2.50,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "budget_zero",
    },
    {
        "id": "gemini-3.1-flash-lite",
        "label": "Gemini 3.1 Flash-Lite",
        "family": "Gemini",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gemini",
        "tier": "light",
        "language": ["multi"],
        "billing": "per_token",
        "price_in_per_1m": 0.50,
        "price_out_per_1m": 1.50,
        "needs_enrichment": False,
        "diarizes": True,
        "thinking": "level_low",
    },
    # --- Dedicated STT providers (transcript + native diarisation) ---
    {
        "id": "assemblyai-universal-3",
        "label": "AssemblyAI Universal-3",
        "family": "AssemblyAI",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "assemblyai",
        "tier": "balanced",
        "language": ["fr", "en", "multi"],
        "billing": "per_hour",
        "price_per_hour": 0.21,
        "needs_enrichment": True,
        "diarizes": True,
    },
    {
        "id": "gpt-4o-transcribe-diarize",
        "label": "OpenAI gpt-4o-transcribe (diarisation)",
        "family": "OpenAI",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "openai",
        "tier": "balanced",
        "language": ["multi"],
        "billing": "per_hour",
        "price_per_hour": 0.36,
        "needs_enrichment": True,
        "diarizes": True,
        # OpenAI transcription endpoint model id sent as-is.
        "api_model": "gpt-4o-transcribe-diarize",
        # The service rejects audio over 1,400 s. Our planner allows 5 min
        # of tolerance, so the largest single request is 23 minutes.
        "max_chunk_minutes": 18,
    },
    {
        # Released 2026-07-28. OpenAI recommends this model for
        # completed recordings. It accepts structured keyword and
        # language hints in addition to the free-form prompt.
        "id": "gpt-transcribe",
        "label": "OpenAI GPT Transcribe (fichier, sans diarisation)",
        "family": "OpenAI",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "openai",
        "tier": "balanced",
        "language": ["multi"],
        "billing": "per_hour",
        # Official launch price: $0.0045/minute.
        "price_per_hour": 0.27,
        "needs_enrichment": True,
        "diarizes": False,
        "api_model": "gpt-transcribe",
        "openai_context_fields": True,
    },
    {
        "id": "gpt-4o-mini-transcribe",
        "label": "OpenAI gpt-4o-mini-transcribe",
        "family": "OpenAI",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "openai",
        "tier": "light",
        "language": ["multi"],
        "billing": "per_hour",
        "price_per_hour": 0.18,
        "needs_enrichment": True,
        # No diarisation on the mini transcribe model — single speaker
        # track. Still useful for 1:1s and dictation at half the price.
        "diarizes": False,
        "api_model": "gpt-4o-mini-transcribe",
    },
    {
        "id": "gladia-solaria-3",
        "label": "Gladia (Solaria-3)",
        "family": "Gladia",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gladia",
        "tier": "balanced",
        # Solaria-3: best accuracy on real EU business audio, single
        # language (no code-switching), async only. Great for French
        # meetings. Sent as the ``model`` param — without it Gladia
        # falls back to Solaria-1.
        "language": ["fr", "en", "de", "es", "it"],
        "billing": "per_hour",
        # Starter async list price; drops to ~0.20 on the Growth plan.
        # We bill the conservative figure so the guard never under-counts.
        "price_per_hour": 0.61,
        "needs_enrichment": True,
        "diarizes": True,
        "api_model": "solaria-3",
    },
    {
        "id": "gladia-solaria-1",
        "label": "Gladia (Solaria-1, multilingue)",
        "family": "Gladia",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "gladia",
        "tier": "balanced",
        # Solaria-1: generalist, 100+ languages with code-switching —
        # keep it for multilingual recordings where Solaria-3's EU-only
        # single-language focus doesn't fit.
        "language": ["multi"],
        "billing": "per_hour",
        "price_per_hour": 0.61,
        "needs_enrichment": True,
        "diarizes": True,
        "api_model": "solaria-1",
    },
    {
        "id": "deepgram-nova-3",
        "label": "Deepgram Nova-3",
        "family": "Deepgram",
        "role": _CLOUD_ROLE,
        "kind": "cloud",
        "provider": "deepgram",
        "tier": "light",
        "language": ["multi"],
        "billing": "per_hour",
        # Pay-as-you-go pre-recorded Nova rate (~$0.0043/min).
        "price_per_hour": 0.26,
        "needs_enrichment": True,
        "diarizes": True,
        "api_model": "nova-3",
    },
]

DEFAULT_CLOUD_MODEL = CLOUD_TRANSCRIPTION_MODELS[0]["id"]

# Providers the engine knows how to drive. Surfaced to the SwiftUI
# settings so it can render one API-key field per provider.
CLOUD_PROVIDERS: list[str] = ["gemini", "openai", "assemblyai", "gladia", "deepgram"]


def cloud_models_for_provider(provider: str) -> list[dict]:
    return [m for m in CLOUD_TRANSCRIPTION_MODELS if m["provider"] == provider]


def provider_for_model(model_id: str) -> str:
    return cloud_model_entry(model_id).get("provider", "gemini")


# `promptFeedback.blockReason` de Gemini. SAFETY, PROHIBITED_CONTENT et
# BLOCKLIST sont des décisions sur le contenu : elles ne changeront pas
# d'un essai à l'autre. OTHER — et l'absence de raison — sont le
# fourre-tout d'une génération qui n'a simplement pas abouti.
# Tranches de téléversement. 8 Mo tient un aller-retour court sur une
# liaison médiocre, là où une fenêtre entière de 30 min (~14 Mo en MP3
# 64 kbps) expose l'envoi complet à la moindre coupure.
_UPLOAD_SLICE_BYTES = 8 * 1024 * 1024
_UPLOAD_RETRY_BACKOFF_SECONDS = (2, 5, 10)

_CONTENT_BLOCK_REASONS = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "IMAGE_SAFETY"}
)


class CloudTranscriptionError(RuntimeError):
    """Raised on any cloud failure, with a French user-facing message.

    ``code`` mirrors the engine's error-event codes so the SwiftUI
    layer can branch (e.g. ``cloud_budget_exceeded`` aborts the job,
    ``cloud_api`` falls back to the local pipeline).
    """

    # Transient server-side conditions worth retrying before we give up
    # and fall back to the (slower, lower-quality) local pipeline. 503 is
    # Gemini's "experiencing high demand, try again later".
    RETRYABLE_STATUSES = frozenset({500, 502, 503, 504})

    def __init__(
        self,
        message: str,
        code: str = "cloud_api",
        *,
        status: int | None = None,
        retryable: bool | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        if retryable is None:
            retryable = (
                status in self.RETRYABLE_STATUSES or code == "cloud_network"
            )
        self.retryable = bool(retryable)


def _entry_hourly_usd(entry: dict) -> float:
    """Estimated USD for one hour of audio on this model — the common
    yardstick used to compare per-token and per-hour models (e.g. to
    pick the most expensive when falling back on an unknown id)."""
    if entry.get("billing") == "per_hour":
        return float(entry.get("price_per_hour") or 0)
    seconds = 3600
    input_tokens = seconds * AUDIO_TOKENS_PER_SECOND + 400
    output_tokens = seconds * ESTIMATED_OUTPUT_TOKENS_PER_AUDIO_SECOND + 300
    return (
        input_tokens * float(entry.get("price_in_per_1m") or 0)
        + output_tokens * float(entry.get("price_out_per_1m") or 0)
    ) / 1_000_000


def cloud_model_entry(model_id: str) -> dict:
    raw = (model_id or "").strip() or DEFAULT_CLOUD_MODEL
    for entry in CLOUD_TRANSCRIPTION_MODELS:
        if entry["id"] == raw:
            return entry
    # Unknown id (user typed a fresh model before the catalogue knew
    # it): keep their choice, bill at the most expensive known rate
    # (compared on a per-hour basis across both billing models) so the
    # budget guard stays conservative.
    fallback = max(CLOUD_TRANSCRIPTION_MODELS, key=_entry_hourly_usd)
    return {**fallback, "id": raw, "label": raw, "default": False}


def canonical_cloud_model_id(model_id: str) -> str:
    return cloud_model_entry(model_id)["id"]


# Stable, high-capacity GA models to fall over to when the *chosen* model
# is being capacity-rationed (a persistent 503 that outlasts retry
# backoff — typical of preview models like Gemini 3.5 Flash, where Google
# prioritises its consumer products over the API). Keyed by provider
# family so a Gemini choice degrades to a GA Gemini — same full-bundle
# output (speakers, title, terms) — rather than to a bare STT provider.
_CLOUD_FALLBACK_BY_FAMILY: dict[str, list[str]] = {
    "Gemini": ["gemini-2.5-flash"],
}


def cloud_fallback_models(primary_model_id: str) -> list[str]:
    """Ordered, de-duplicated fallback model ids for a primary choice.

    Excludes the primary itself and any id the catalogue doesn't know.
    Empty when the chosen model is already the stable GA option (or no
    alternative is configured) — in which case the engine just retries
    then drops to local as before.
    """
    primary = canonical_cloud_model_id(primary_model_id)
    family = str(cloud_model_entry(primary).get("family") or "")
    known = {m["id"] for m in CLOUD_TRANSCRIPTION_MODELS}
    out: list[str] = []
    seen = {primary}
    for candidate in _CLOUD_FALLBACK_BY_FAMILY.get(family, []):
        cid = canonical_cloud_model_id(candidate)
        if cid in seen or cid not in known:
            continue
        out.append(cid)
        seen.add(cid)
    return out


def compute_cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """Per-token cost from real usage counters (per_token models)."""
    entry = cloud_model_entry(model_id)
    cost = (
        max(input_tokens, 0) * float(entry.get("price_in_per_1m") or 0)
        + max(output_tokens, 0) * float(entry.get("price_out_per_1m") or 0)
    ) / 1_000_000
    return round(cost, 6)


def cost_for_duration(model_id: str, duration_seconds: float) -> float:
    """Duration-based cost (per_hour models). For per_token models this
    returns the *estimate* — handy as a fallback, but real per_token
    billing should use :func:`compute_cost_usd` on the API counters."""
    entry = cloud_model_entry(model_id)
    seconds = max(float(duration_seconds or 0), 0.0)
    if entry.get("billing") == "per_hour":
        return round((seconds / 3600.0) * float(entry.get("price_per_hour") or 0), 6)
    return estimate_cloud_cost(seconds, model_id)["cost_usd"]


def estimate_cloud_cost(duration_seconds: float, model_id: str) -> dict[str, Any]:
    """Project a job's cost from its audio duration.

    Used twice: by the SwiftUI Run Setup to display "≈ 0,35 $US" next
    to the cloud engine picker, and by the engine's budget guard
    before the first byte is uploaded. Deliberately rounds *up* (the
    prompt overhead and thinking tokens are folded into the output
    estimate) — an over-estimate that blocks a borderline job beats
    an under-estimate that overshoots the user's cap.
    """
    entry = cloud_model_entry(model_id)
    seconds = max(float(duration_seconds or 0), 0.0)
    if entry.get("billing") == "per_hour":
        return {
            "model": canonical_cloud_model_id(model_id),
            "duration_seconds": seconds,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": round((seconds / 3600.0) * float(entry.get("price_per_hour") or 0), 6),
        }
    input_tokens = int(seconds * AUDIO_TOKENS_PER_SECOND) + 400  # + prompt
    output_tokens = int(seconds * ESTIMATED_OUTPUT_TOKENS_PER_AUDIO_SECOND) + 300
    return {
        "model": canonical_cloud_model_id(model_id),
        "duration_seconds": seconds,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": compute_cost_usd(model_id, input_tokens, output_tokens),
    }


def plan_audio_chunks(
    duration_seconds: float,
    chunk_seconds: float = CLOUD_CHUNK_SECONDS,
) -> list[tuple[float, float]]:
    """Split a meeting into upload windows of at most ``chunk_seconds``.

    Returns ``[(start, end), ...]`` in seconds on the source timeline.
    Meetings within the window (plus a small tolerance) stay whole;
    longer ones get equal-ish windows so there's no degenerate last
    slice (a 61-minute meeting at 30-min windows becomes 2 × 30.5,
    not 30 + 30 + 1). ``chunk_seconds`` is the per-provider ceiling
    from :func:`chunk_seconds_for_model` — STT providers pass a large
    value so a normal meeting is a single, diarisation-coherent job.
    """
    total = max(float(duration_seconds or 0), 0.0)
    window = max(float(chunk_seconds or CLOUD_CHUNK_SECONDS), 60.0)
    if total <= 0:
        return [(0.0, 0.0)]
    if total <= window + _CHUNK_TOLERANCE_SECONDS:
        return [(0.0, total)]
    count = int(total // window) + (1 if total % window else 0)
    width = total / count
    chunks: list[tuple[float, float]] = []
    for index in range(count):
        start = index * width
        end = total if index == count - 1 else (index + 1) * width
        chunks.append((round(start, 2), round(end, 2)))
    return chunks


def build_cloud_audio_cmd(
    ffmpeg_path: str,
    source_path: str,
    output_path: str,
    *,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
) -> list[str]:
    """ffmpeg command producing the compact upload artefact.

    MP3 mono / 16 kHz / 64 kbps: Gemini resamples everything to
    16 kbps mono internally, so this is transparent for accuracy
    while dividing the upload size by ~4 versus WAV.
    """
    cmd = [ffmpeg_path, "-y"]
    if start_seconds is not None and start_seconds > 0:
        cmd += ["-ss", f"{start_seconds:.2f}"]
    if end_seconds is not None and end_seconds > 0:
        cmd += ["-to", f"{end_seconds:.2f}"]
    cmd += [
        "-i", source_path,
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-codec:a", "libmp3lame",
        "-b:a", "64k",
        output_path,
    ]
    return cmd


# ---------------------------------------------------------------------------
# Prompt + response contract
# ---------------------------------------------------------------------------

# responseSchema keeps the model glued to the shape the pipeline
# expects — no markdown fences, no chatty preamble to strip.
RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING"},
        "speakers": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "label": {"type": "STRING"},
                    "name": {"type": "STRING"},
                },
                "required": ["label"],
            },
        },
        "technical_terms": {"type": "ARRAY", "items": {"type": "STRING"}},
        "segments": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "start": {"type": "STRING"},
                    "end": {"type": "STRING"},
                    "speaker": {"type": "STRING"},
                    "text": {"type": "STRING"},
                },
                "required": ["start", "speaker", "text"],
            },
        },
        "uncertain": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "timestamp": {"type": "STRING"},
                    "text": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
            },
        },
    },
    "required": ["segments"],
}


def build_cloud_prompt(
    *,
    language: str = "fr",
    glossary_terms: list[str] | None = None,
    expected_speaker_names: list[str] | None = None,
    meeting_context: str = "",
    odoo_context: str = "",
    known_speakers: dict[str, str] | None = None,
    client_company: str = "",
    chunk_index: int = 0,
    chunk_count: int = 1,
    chunk_offset_seconds: float = 0.0,
    previous_tail: str = "",
) -> str:
    """Assemble the transcription instruction for one audio window.

    Mirrors what ``structured_initial_prompt`` does for Whisper but
    leans on the cloud model's actual instruction-following: business
    vocabulary, expected participants and CRM context become explicit
    constraints instead of a decoder prior.
    """
    lang_label = "français" if (language or "fr").startswith("fr") else language
    lines = [
        "Tu es un transcripteur professionnel de réunions.",
        f"Transcris fidèlement et intégralement cet enregistrement audio en {lang_label}.",
        "Règles :",
        "- Transcription verbatim propre : garde chaque phrase, supprime "
        "uniquement les hésitations pures (euh, hum).",
        "- Découpe en segments de une à trois phrases, chacun avec son "
        "horodatage de début et de fin au format mm:ss (ou h:mm:ss).",
        "- Identifie qui parle. Utilise le prénom/nom réel quand le dialogue "
        "permet de l'identifier (salutations, interpellations), sinon "
        "« Intervenant 1 », « Intervenant 2 », etc., de manière stable.",
        "- Renseigne `speakers` avec chaque étiquette utilisée et, si connu, "
        "le nom réel correspondant.",
        "- Renseigne `technical_terms` avec les noms propres, clients, "
        "produits et termes métier entendus.",
        "- Renseigne `uncertain` avec les passages dont tu doutes "
        "(mot inaudible, terme ambigu) et la raison.",
    ]
    # Title rule: prefix with the *external* stakeholder company (client
    # or prospect), never « Ekonum » — that's the host's own company and
    # naming every meeting after itself is useless. Mirrors the code-side
    # veto in the pipeline (`_strip_ekonum_prefix` / company prefix).
    title_rule = (
        "- Propose dans `title` un titre court au format « Client - Sujet », "
        "où Client est la société de la partie prenante externe (client ou "
        "prospect) de la réunion. N'utilise JAMAIS « Ekonum » comme préfixe : "
        "c'est notre propre société, celle qui reçoit. Si aucune société "
        "cliente n'est identifiable, donne seulement le sujet, sans préfixe."
    )
    if (client_company or "").strip():
        company = client_company.strip()
        title_rule += (
            f" Ici, la société cliente est « {company} » : titre attendu "
            f"« {company} - <sujet> »."
        )
    lines.append(title_rule)
    names = [n for n in (expected_speaker_names or []) if (n or "").strip()]
    if names:
        lines.append(
            "Participants attendus (utilise ces orthographes exactes) : "
            + ", ".join(names) + "."
        )
    terms = [t for t in (glossary_terms or []) if (t or "").strip()]
    if terms:
        lines.append(
            "Vocabulaire métier attendu (orthographes exactes) : "
            + ", ".join(terms) + "."
        )
    if (meeting_context or "").strip():
        lines.append(f"Contexte de la réunion : {meeting_context.strip()}")
    if (odoo_context or "").strip():
        lines.append(
            "Contexte CRM/projet associé (pour fiabiliser noms et enjeux) :\n"
            + odoo_context.strip()
        )
    if chunk_count > 1:
        minutes = int(chunk_offset_seconds // 60)
        lines.append(
            f"Cet extrait est la partie {chunk_index + 1} sur {chunk_count} "
            f"d'une réunion plus longue ; il commence à la minute {minutes} "
            "de la réunion. Les horodatages doivent être relatifs au DÉBUT "
            "DE CET EXTRAIT (commence à 00:00)."
        )
        known = {k: v for k, v in (known_speakers or {}).items() if (v or "").strip()}
        if known:
            mapping = ", ".join(f"{k} = {v}" for k, v in sorted(known.items()))
            lines.append(
                "Intervenants déjà identifiés dans les parties précédentes "
                f"(réutilise exactement les mêmes étiquettes) : {mapping}."
            )
        if (previous_tail or "").strip():
            lines.append(
                "Fin de la partie précédente (pour assurer la continuité) :\n"
                + previous_tail.strip()
            )
    return "\n".join(lines)


_TIMESTAMP_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?\s*$")


def parse_cloud_timestamp(value: Any) -> float | None:
    """Parse ``mm:ss`` / ``h:mm:ss`` / bare seconds into float seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return max(float(value), 0.0)
    raw = str(value).strip()
    if not raw:
        return None
    match = _TIMESTAMP_RE.match(raw)
    if match:
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2))
        seconds = int(match.group(3))
        millis = int((match.group(4) or "0").ljust(3, "0"))
        return hours * 3600 + minutes * 60 + seconds + millis / 1000
    try:
        return max(float(raw.replace(",", ".")), 0.0)
    except ValueError:
        return None


@dataclass(slots=True)
class CloudUsage:
    """Token + cost counters for one API call (or an aggregate)."""

    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "CloudUsage") -> None:
        self.model = self.model or other.model
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cost_usd = round(self.cost_usd + other.cost_usd, 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CloudUsage":
        data = dict(raw or {})
        return cls(
            model=str(data.get("model") or ""),
            input_tokens=int(data.get("input_tokens") or 0),
            output_tokens=int(data.get("output_tokens") or 0),
            cost_usd=float(data.get("cost_usd") or 0.0),
        )


@dataclass(slots=True)
class CloudChunkResult:
    segments: list[dict] = field(default_factory=list)
    speakers: dict[str, str] = field(default_factory=dict)
    technical_terms: list[str] = field(default_factory=list)
    title: str = ""
    uncertain: list[dict] = field(default_factory=list)
    # Glossary corrections — empty for the raw STT providers, filled by
    # the LLM enrichment pass (or by Gemini's full-bundle response).
    corrections: list[dict] = field(default_factory=list)
    usage: CloudUsage = field(default_factory=CloudUsage)

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form for the per-chunk disk cache that lets
        a rerun resume long meetings without re-transcribing (and
        re-paying for) the chunks that already succeeded."""
        return {
            "segments": self.segments,
            "speakers": self.speakers,
            "technical_terms": self.technical_terms,
            "title": self.title,
            "uncertain": self.uncertain,
            "corrections": self.corrections,
            "usage": self.usage.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CloudChunkResult":
        data = dict(raw or {})
        return cls(
            segments=list(data.get("segments") or []),
            speakers=dict(data.get("speakers") or {}),
            technical_terms=list(data.get("technical_terms") or []),
            title=str(data.get("title") or ""),
            uncertain=list(data.get("uncertain") or []),
            corrections=list(data.get("corrections") or []),
            usage=CloudUsage.from_dict(data.get("usage")),
        )


def parse_cloud_response(
    payload: dict,
    *,
    model_id: str,
    chunk_offset_seconds: float = 0.0,
) -> CloudChunkResult:
    """Convert a raw ``generateContent`` response into pipeline shapes.

    Segments come back on the chunk-local timeline; we shift them by
    ``chunk_offset_seconds`` so the merged transcript reads on the
    source timeline, exactly like the VAD remap does locally.
    """
    candidates = payload.get("candidates") or []
    if not candidates:
        block = ((payload.get("promptFeedback") or {}).get("blockReason") or "").strip()
        detail = f" (raison : {block})" if block else ""
        raise CloudTranscriptionError(
            "Gemini n'a renvoyé aucune transcription" + detail + ".",
            # Même famille que la réponse vide et le JSON tronqué
            # ci-dessous : une génération qui n'a pas eu lieu mérite un
            # nouvel essai. Seul un refus de contenu est définitif —
            # réessayer ne ferait que repayer le même refus.
            retryable=block.upper() not in _CONTENT_BLOCK_REASONS,
        )
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "".join(str(part.get("text") or "") for part in parts).strip()
    if not text:
        finish = str(candidates[0].get("finishReason") or "").strip()
        raise CloudTranscriptionError(
            "Réponse Gemini vide"
            + (f" (finishReason : {finish})" if finish else "")
            + ".",
            # A blank / truncated generation is a transient model hiccup,
            # not a config error — worth another attempt.
            retryable=True,
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CloudTranscriptionError(
            f"Réponse Gemini illisible (JSON invalide) : {exc}",
            # Truncated/garbled JSON ("Unterminated string") is transient
            # too — retrying usually returns a clean payload.
            retryable=True,
        ) from exc

    result = CloudChunkResult()
    result.title = str(data.get("title") or "").strip()
    for entry in data.get("speakers") or []:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip()
        if label:
            result.speakers[label] = str(entry.get("name") or "").strip()
    result.technical_terms = [
        str(t).strip() for t in (data.get("technical_terms") or []) if str(t).strip()
    ]
    for entry in data.get("uncertain") or []:
        if not isinstance(entry, dict):
            continue
        text_value = str(entry.get("text") or "").strip()
        if not text_value:
            continue
        result.uncertain.append(
            {
                "timestamp": str(entry.get("timestamp") or "").strip(),
                "text": text_value,
                "reason": str(entry.get("reason") or "").strip(),
            }
        )

    previous_start = 0.0
    for entry in data.get("segments") or []:
        if not isinstance(entry, dict):
            continue
        seg_text = str(entry.get("text") or "").strip()
        if not seg_text:
            continue
        start = parse_cloud_timestamp(entry.get("start"))
        end = parse_cloud_timestamp(entry.get("end"))
        if start is None:
            start = previous_start
        if end is None or end < start:
            # ~3 words/second of French speech keeps the synthetic end
            # plausible for SRT/VTT rendering.
            end = start + max(len(seg_text.split()) / 3.0, 1.0)
        previous_start = start
        result.segments.append(
            {
                "start": round(start + chunk_offset_seconds, 2),
                "end": round(end + chunk_offset_seconds, 2),
                "speaker": str(entry.get("speaker") or "").strip(),
                "text": seg_text,
            }
        )
    if not result.segments:
        raise CloudTranscriptionError(
            "Gemini a répondu mais sans aucun segment exploitable.",
            # Un JSON valide avec zéro segment est le même raté de
            # génération qu'une réponse vide. Le cas légitime — une
            # fenêtre réellement silencieuse — coûte quelques centimes
            # de réessais, contre une relance manuelle sinon.
            retryable=True,
        )

    meta = payload.get("usageMetadata") or {}
    input_tokens = int(meta.get("promptTokenCount") or 0)
    # Gemini 3.x bills thinking tokens as output; fold them in so the
    # tracked cost matches the invoice, not just the visible text.
    output_tokens = int(meta.get("candidatesTokenCount") or 0) + int(
        meta.get("thoughtsTokenCount") or 0
    )
    result.usage = CloudUsage(
        model=model_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=compute_cost_usd(model_id, input_tokens, output_tokens),
    )
    return result


# Enrichment (post-STT) returns the same metadata Gemini's full-bundle
# transcription does, minus the segments (the STT already produced
# those). Text-only call → pennies.
ENRICH_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING"},
        "speakers": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "label": {"type": "STRING"},
                    "name": {"type": "STRING"},
                },
                "required": ["label"],
            },
        },
        "technical_terms": {"type": "ARRAY", "items": {"type": "STRING"}},
        "corrections": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "original": {"type": "STRING"},
                    "replacement": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
                "required": ["original", "replacement"],
            },
        },
        "uncertain": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "timestamp": {"type": "STRING"},
                    "text": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
            },
        },
    },
}


def build_enrich_prompt(
    transcript_text: str,
    *,
    language: str = "fr",
    glossary_terms: list[str] | None = None,
    expected_speaker_names: list[str] | None = None,
    meeting_context: str = "",
    odoo_context: str = "",
) -> str:
    lang_label = "français" if (language or "fr").startswith("fr") else language
    lines = [
        "Voici la transcription d'une réunion, déjà segmentée et "
        f"diarisée, en {lang_label}. Ne la ré-écris pas. Analyse-la pour "
        "produire uniquement des métadonnées :",
        "- `title` : titre court et professionnel résumant le sujet.",
        "- `speakers` : pour chaque étiquette de locuteur présente "
        "(« Intervenant 1 », etc.), le nom réel quand le dialogue permet "
        "de l'identifier (salutations, interpellations) ; sinon laisse "
        "le nom vide.",
        "- `technical_terms` : noms propres, clients, produits et termes "
        "métier entendus.",
        "- `corrections` : corrections de vocabulaire métier à forte "
        "confiance uniquement (mot original → correction), sans "
        "reformuler le style.",
        "- `uncertain` : passages douteux (mot ambigu/inaudible) avec "
        "horodatage et raison.",
    ]
    names = [n for n in (expected_speaker_names or []) if (n or "").strip()]
    if names:
        lines.append(
            "Participants attendus (orthographes exactes) : "
            + ", ".join(names) + "."
        )
    terms = [t for t in (glossary_terms or []) if (t or "").strip()]
    if terms:
        lines.append("Vocabulaire métier attendu : " + ", ".join(terms) + ".")
    if (meeting_context or "").strip():
        lines.append(f"Contexte de la réunion : {meeting_context.strip()}")
    if (odoo_context or "").strip():
        lines.append("Contexte CRM/projet :\n" + odoo_context.strip())
    # Cap the transcript fed in: a 2 h meeting is ~120k chars; that's
    # still cheap, but bound it so a pathological input can't blow up.
    body = (transcript_text or "").strip()
    if len(body) > 200_000:
        body = body[:200_000]
    lines.append("\nTranscription :\n" + body)
    return "\n".join(lines)


def parse_enrich_response(payload: dict, *, model_id: str) -> tuple[dict, CloudUsage]:
    """Turn an enrichment ``generateContent`` response into the shared
    ``_llm_payload`` shape + a usage record."""
    candidates = payload.get("candidates") or []
    text = ""
    if candidates:
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text") or "") for p in parts).strip()
    data: dict = {}
    if text:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {}

    speakers: dict[str, str] = {}
    for entry in data.get("speakers") or []:
        if isinstance(entry, dict):
            label = str(entry.get("label") or "").strip()
            if label:
                speakers[label] = str(entry.get("name") or "").strip()
    result = {
        "title": str(data.get("title") or "").strip(),
        "speakers": speakers,
        "technical_terms": [
            str(t).strip() for t in (data.get("technical_terms") or []) if str(t).strip()
        ],
        "corrections": [c for c in (data.get("corrections") or []) if isinstance(c, dict)],
        "uncertain_passages": [
            u for u in (data.get("uncertain") or []) if isinstance(u, dict)
        ],
    }

    meta = payload.get("usageMetadata") or {}
    input_tokens = int(meta.get("promptTokenCount") or 0)
    output_tokens = int(meta.get("candidatesTokenCount") or 0) + int(
        meta.get("thoughtsTokenCount") or 0
    )
    usage = CloudUsage(
        model=model_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=compute_cost_usd(model_id, input_tokens, output_tokens),
    )
    return result, usage


def enrich_transcript_via_gemini(
    api_key: str,
    model_id: str,
    transcript_text: str,
    *,
    language: str = "fr",
    glossary_terms: list[str] | None = None,
    expected_speaker_names: list[str] | None = None,
    meeting_context: str = "",
    odoo_context: str = "",
    opener: Callable[..., Any] | None = None,
) -> tuple[dict, CloudUsage]:
    """Cheap, text-only enrichment of a dedicated-STT transcript via a
    Gemini text model (default Flash-Lite). Returns the ``_llm_payload``
    dict + the token usage so the caller can bill it. Raises
    :class:`CloudTranscriptionError` on failure — the caller treats
    enrichment as best-effort."""
    client = GeminiClient(api_key, opener=opener)
    prompt = build_enrich_prompt(
        transcript_text,
        language=language,
        glossary_terms=glossary_terms,
        expected_speaker_names=expected_speaker_names,
        meeting_context=meeting_context,
        odoo_context=odoo_context,
    )
    raw = client.generate_text_json(
        model_id=model_id, prompt=prompt, schema=ENRICH_SCHEMA
    )
    return parse_enrich_response(raw, model_id=model_id)


def merge_chunk_results(chunks: list[CloudChunkResult]) -> CloudChunkResult:
    """Stitch per-window results into one meeting-level result."""
    merged = CloudChunkResult()
    seen_terms: set[str] = set()
    for chunk in chunks:
        merged.segments.extend(chunk.segments)
        for label, name in chunk.speakers.items():
            if name or label not in merged.speakers:
                merged.speakers[label] = name
        for term in chunk.technical_terms:
            key = term.lower()
            if key not in seen_terms:
                seen_terms.add(key)
                merged.technical_terms.append(term)
        merged.uncertain.extend(chunk.uncertain)
        merged.corrections.extend(chunk.corrections)
        if not merged.title and chunk.title:
            merged.title = chunk.title
        merged.usage.add(chunk.usage)
    merged.segments.sort(key=lambda seg: float(seg.get("start") or 0))
    return merged


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


def _read_response(response: Any, label: str) -> bytes:
    """Lit le corps d'une réponse en classant les incidents réseau.

    La lecture a lieu après la sortie de ``_open`` : une coupure ou une
    lenteur ici remonterait sinon en ``OSError`` nue, non marquée
    transitoire, donc sans réessai — l'angle mort exact d'une mauvaise
    connexion.
    """
    try:
        return response.read()
    except OSError as exc:
        raise CloudTranscriptionError(
            f"Connexion interrompue en lisant la réponse {label} : {exc}. "
            "Vérifiez la connexion internet.",
            code="cloud_network",
        ) from exc


def _ssl_context() -> ssl.SSLContext:
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def _friendly_http_error(
    exc: urllib.error.HTTPError, provider_label: str = "Gemini", *, credential: str = ""
) -> CloudTranscriptionError:
    try:
        body = exc.read().decode("utf-8", errors="replace")
    except Exception:
        body = ""
    if credential:
        body = body.replace(credential, "[masquée]")
    detail = ""
    try:
        payload = json.loads(body)
        # Providers nest the message differently: Gemini/OpenAI use
        # {"error": {"message": ...}}, AssemblyAI {"error": "..."},
        # Deepgram {"err_msg": ...}, Gladia {"message": ...}.
        err = payload.get("error")
        if isinstance(err, dict):
            detail = str(err.get("message") or "").strip()
        elif isinstance(err, str):
            detail = err.strip()
        if not detail:
            detail = str(
                payload.get("message") or payload.get("err_msg") or ""
            ).strip()
    except Exception:
        detail = body[:300].strip()
    if credential:
        detail = detail.replace(credential, "[masquée]")
    if exc.code in {401, 403}:
        return CloudTranscriptionError(
            f"Clé API {provider_label} refusée. Vérifiez la clé dans Réglages → "
            "Transcription Cloud." + (f" (Détail : {detail})" if detail else ""),
            code="cloud_auth",
        )
    if exc.code == 429:
        return CloudTranscriptionError(
            f"Quota {provider_label} atteint (HTTP 429). Réessayez dans quelques "
            "minutes ou vérifiez votre offre API."
            + (f" (Détail : {detail})" if detail else ""),
            code="cloud_quota",
        )
    return CloudTranscriptionError(
        f"Erreur API {provider_label} (HTTP {exc.code})"
        + (f" : {detail}" if detail else "."),
        status=exc.code,
    )


class GeminiClient:
    """Thin wrapper over the Files + generateContent REST endpoints.

    ``opener`` is injectable for tests — same pattern as
    ``web_context.fetch_web_context``.
    """

    def __init__(
        self,
        api_key: str,
        *,
        opener: Callable[..., Any] | None = None,
        timeout: float = 600.0,
    ):
        key = (api_key or "").strip()
        if not key:
            raise CloudTranscriptionError(
                "Aucune clé API Gemini configurée. Ajoutez-la dans "
                "Réglages → Transcription Cloud.",
                code="cloud_auth",
            )
        self.api_key = key
        self.timeout = timeout
        self._opener = opener or direct_opener(context=_ssl_context())

    # -- low-level ----------------------------------------------------

    def _open(self, request: urllib.request.Request) -> Any:
        # Upload session addresses come from a response. Both the meeting
        # audio and the key belong only at the configured Google origin.
        if not request.full_url.startswith(GEMINI_API_BASE + "/"):
            raise CloudTranscriptionError("Destination Gemini non autorisée.")
        try:
            return self._opener(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise CloudTranscriptionError("Redirection Gemini refusée.", status=exc.code) from None
            raise _friendly_http_error(exc, credential=self.api_key) from None
        except urllib.error.URLError as exc:
            raise CloudTranscriptionError(
                f"Impossible de joindre l'API Gemini : {exc.reason}. "
                "Vérifiez la connexion internet.",
                code="cloud_network",
            ) from exc
        except OSError as exc:
            # urllib n'emballe dans URLError que l'échec de connexion ;
            # une coupure ou une lenteur pendant la lecture de la réponse
            # remonte en TimeoutError/OSError nue. Sans ce cas, elle
            # sortait non classée et ne déclenchait aucun réessai — le
            # symptôme même d'une mauvaise connexion.
            raise CloudTranscriptionError(
                f"Connexion interrompue avec l'API Gemini : {exc}. "
                "Vérifiez la connexion internet.",
                code="cloud_network",
            ) from exc

    def _json_request(
        self,
        method: str,
        url: str,
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict, dict[str, str]]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("x-goog-api-key", self.api_key)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        with self._open(request) as response:
            raw = _read_response(response, "Gemini").decode("utf-8", errors="replace")
            response_headers = {k.lower(): v for k, v in response.headers.items()}
        body: dict = {}
        if raw.strip():
            try:
                body = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise CloudTranscriptionError(
                    f"Réponse Gemini illisible : {exc}"
                ) from exc
        return body, response_headers

    # -- public surface -------------------------------------------------

    def check_access(self) -> dict[str, Any]:
        """Cheap key validation: list the available models.

        Returns ``{"ok": True, "models": [ids…]}`` — the CLI surfaces
        this behind the Réglages « Vérifier la clé » button.
        """
        body, _ = self._json_request(
            "GET", f"{GEMINI_API_BASE}/v1beta/models?pageSize=50"
        )
        models = [
            str(entry.get("name") or "").removeprefix("models/")
            for entry in body.get("models") or []
        ]
        return {"ok": True, "models": [m for m in models if m]}

    def upload_audio(self, path: str, *, display_name: str = "") -> dict[str, Any]:
        """Resumable upload; returns the file resource (uri + name)."""
        from pathlib import Path as _Path

        file_path = _Path(path)
        if not file_path.exists():
            raise CloudTranscriptionError(
                f"Fichier audio à téléverser introuvable : {path}"
            )
        size = file_path.stat().st_size
        mime = "audio/mp3" if file_path.suffix.lower() == ".mp3" else "audio/wav"
        _, headers = self._json_request(
            "POST",
            f"{GEMINI_API_BASE}/upload/v1beta/files",
            payload={"file": {"display_name": display_name or file_path.name}},
            headers={
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(size),
                "X-Goog-Upload-Header-Content-Type": mime,
            },
        )
        upload_url = headers.get("x-goog-upload-url", "")
        if not upload_url:
            raise CloudTranscriptionError(
                "L'API Gemini n'a pas renvoyé d'URL de téléversement."
            )
        body = self._push_upload(upload_url, file_path.read_bytes(), mime)
        file_info = body.get("file") or {}
        if not file_info.get("uri"):
            raise CloudTranscriptionError(
                "Téléversement Gemini incomplet (pas d'URI de fichier)."
            )
        return file_info

    def _upload_offset(self, upload_url: str, *, fallback: int) -> int:
        """Demande à Google ce qu'il a réellement reçu.

        C'est tout l'intérêt du protocole résumable : après une coupure,
        on reprend où le fil s'est rompu au lieu de tout renvoyer.
        """
        request = urllib.request.Request(upload_url, data=b"", method="POST")
        request.add_header("X-Goog-Upload-Command", "query")
        try:
            with self._open(request) as response:
                _read_response(response, "Gemini")
                received = response.headers.get("x-goog-upload-size-received")
        except CloudTranscriptionError:
            # La requête d'état a échoué elle aussi : on repart de ce
            # qu'on croit avoir envoyé, ce qui reste mieux que zéro.
            return fallback
        try:
            return max(int(received), 0)
        except (TypeError, ValueError):
            return fallback

    def _push_upload(
        self,
        upload_url: str,
        data: bytes,
        mime: str,
        *,
        sleeper: Callable[[float], None] | None = None,
    ) -> dict:
        """Envoie le fichier par tranches, en reprenant après une coupure.

        Le téléversement est l'étape la plus exposée à une connexion
        capricieuse : c'est la seule qui pousse plusieurs mégaoctets. La
        version précédente postait le fichier entier en un bloc et
        abandonnait la fenêtre entière au premier hoquet réseau.
        """
        import time as _time

        sleep = sleeper or _time.sleep
        total = len(data)
        offset = 0
        attempts = 0
        raw = ""

        while offset < total:
            end = min(offset + _UPLOAD_SLICE_BYTES, total)
            last = end >= total
            request = urllib.request.Request(
                upload_url, data=data[offset:end], method="POST"
            )
            request.add_header("X-Goog-Upload-Offset", str(offset))
            request.add_header(
                "X-Goog-Upload-Command", "upload, finalize" if last else "upload"
            )
            request.add_header("Content-Type", mime)
            try:
                with self._open(request) as response:
                    raw = _read_response(response, "Gemini").decode(
                        "utf-8", errors="replace"
                    )
            except CloudTranscriptionError as exc:
                if exc.code != "cloud_network" or attempts >= len(
                    _UPLOAD_RETRY_BACKOFF_SECONDS
                ):
                    raise
                sleep(_UPLOAD_RETRY_BACKOFF_SECONDS[attempts])
                attempts += 1
                offset = self._upload_offset(upload_url, fallback=offset)
                continue
            attempts = 0
            offset = end

        try:
            return json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as exc:
            raise CloudTranscriptionError(
                f"Téléversement Gemini : réponse illisible : {exc}"
            ) from exc

    def wait_until_active(
        self,
        file_info: dict[str, Any],
        *,
        poll_seconds: float = 2.0,
        max_polls: int = 150,
        sleeper: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        """Poll the file resource until Google finishes ingesting it."""
        import time as _time

        sleep = sleeper or _time.sleep
        info = dict(file_info)
        polls = 0
        while str(info.get("state") or "").upper() == "PROCESSING":
            if polls >= max_polls:
                raise CloudTranscriptionError(
                    "Le fichier audio est resté trop longtemps en cours de "
                    "traitement côté Gemini.",
                    # Ne pas dire « Réessayez » à l'utilisateur pour une
                    # chose que le moteur sait faire lui-même.
                    retryable=True,
                )
            sleep(poll_seconds)
            polls += 1
            name = str(info.get("name") or "")
            info, _ = self._json_request(
                "GET", f"{GEMINI_API_BASE}/v1beta/{name}"
            )
        if str(info.get("state") or "").upper() == "FAILED":
            raise CloudTranscriptionError(
                "Gemini n'a pas pu ingérer le fichier audio (état FAILED).",
                # Souvent un téléversement abîmé en route plutôt qu'un
                # fichier fautif : le renvoyer suffit généralement.
                retryable=True,
            )
        return info

    def delete_file(self, file_info: dict[str, Any]) -> None:
        """Best-effort remote cleanup — meeting audio shouldn't linger
        on Google's servers longer than the API call that needed it
        (they auto-expire after 48 h, but explicit is better)."""
        name = str(file_info.get("name") or "")
        if not name:
            return
        try:
            self._json_request(
                "DELETE", f"{GEMINI_API_BASE}/v1beta/{name}"
            )
        except CloudTranscriptionError:
            pass

    def generate_transcription(
        self,
        *,
        model_id: str,
        file_uri: str,
        mime_type: str,
        prompt: str,
    ) -> dict:
        """One ``generateContent`` call; returns the raw response."""
        return self.generate_audio_json(
            model_id=model_id,
            file_uri=file_uri,
            mime_type=mime_type,
            prompt=prompt,
            schema=RESPONSE_SCHEMA,
        )

    def generate_audio_json(
        self,
        *,
        model_id: str,
        file_uri: str,
        mime_type: str,
        prompt: str,
        schema: dict,
        thinking_level: str | None = None,
    ) -> dict:
        """Audio in, JSON out, against an arbitrary schema.

        Transcription is one use; the identification probe — a short
        window read only for *who and what* — is another, and it wants
        its own, much smaller schema.
        """
        entry = cloud_model_entry(model_id)
        generation_config: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "temperature": 0.2,
        }
        thinking = entry.get("thinking")
        if thinking_level is not None:
            generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
        elif thinking == "level_low":
            generation_config["thinkingConfig"] = {"thinkingLevel": "low"}
        elif thinking == "budget_zero":
            generation_config["thinkingConfig"] = {"thinkingBudget": 0}
        payload = {
            "contents": [
                {
                    "parts": [
                        {"fileData": {"mimeType": mime_type, "fileUri": file_uri}},
                        {"text": prompt},
                    ]
                }
            ],
            "generationConfig": generation_config,
        }
        url = (
            f"{GEMINI_API_BASE}/v1beta/models/"
            f"{canonical_cloud_model_id(model_id)}:generateContent"
        )
        try:
            body, _ = self._json_request("POST", url, payload=payload)
        except CloudTranscriptionError as exc:
            # The thinking knob is the most model-version-sensitive part
            # of the request; if a future model rejects it, retry plain
            # rather than failing the meeting.
            if (
                thinking_level is not None
                or "thinking" not in str(exc).lower()
                or "thinkingConfig" not in generation_config
            ):
                raise
            generation_config.pop("thinkingConfig", None)
            body, _ = self._json_request("POST", url, payload=payload)
        return body

    def generate_with_tools(
        self,
        *,
        model_id: str,
        contents: list[dict],
        tools: list[dict],
        system: str = "",
    ) -> dict:
        """Un tour de boucle agentique : le modèle répond, ou appelle un
        outil.

        L'appelant tient la boucle — il exécute l'outil demandé, ajoute
        la réponse aux ``contents`` et rappelle. C'est lui qui décide
        quand s'arrêter, parce que c'est lui qui paie.
        """
        payload: dict[str, Any] = {
            "contents": contents,
            "tools": [{"functionDeclarations": tools}],
            "generationConfig": {"temperature": 0.1},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        url = (
            f"{GEMINI_API_BASE}/v1beta/models/"
            f"{canonical_cloud_model_id(model_id)}:generateContent"
        )
        body, _ = self._json_request("POST", url, payload=payload)
        return body

    def generate_text_json(
        self, *, model_id: str, prompt: str, schema: dict
    ) -> dict:
        """Text-only ``generateContent`` returning JSON against
        ``schema``. Used for the cheap post-transcription enrichment of
        dedicated-STT output (title, speaker names, glossary fixes)."""
        entry = cloud_model_entry(model_id)
        generation_config: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "temperature": 0.2,
        }
        thinking = entry.get("thinking")
        if thinking == "level_low":
            generation_config["thinkingConfig"] = {"thinkingLevel": "low"}
        elif thinking == "budget_zero":
            generation_config["thinkingConfig"] = {"thinkingBudget": 0}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": generation_config,
        }
        url = (
            f"{GEMINI_API_BASE}/v1beta/models/"
            f"{canonical_cloud_model_id(model_id)}:generateContent"
        )
        try:
            body, _ = self._json_request("POST", url, payload=payload)
        except CloudTranscriptionError as exc:
            if "thinking" not in str(exc).lower() or "thinkingConfig" not in str(payload):
                raise
            generation_config.pop("thinkingConfig", None)
            body, _ = self._json_request("POST", url, payload=payload)
        return body


# ---------------------------------------------------------------------------
# Provider abstraction
#
# Two paradigms behind one interface:
#
#  * Multimodal LLM (Gemini): one call returns transcript + diarisation
#    + title + speaker names + glossary corrections.
#  * Dedicated STT (OpenAI transcribe, AssemblyAI, Deepgram, Gladia):
#    returns transcript + native diarisation only. The pipeline then
#    runs the existing LLM post-pass for title / names / corrections
#    (``needs_enrichment`` on the catalogue entry).
#
# Every provider implements ``transcribe(audio_path, model_id, context)
# -> CloudChunkResult`` for one audio window, and ``check_access()`` for
# the Réglages key check. STT providers bill per audio hour, so their
# usage carries cost derived from the window duration rather than from
# token counters.
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CloudPromptContext:
    """Everything a provider needs to transcribe one window with the
    user's vocabulary, expected participants and cross-window
    continuity. Mirrors the arguments of :func:`build_cloud_prompt`."""

    language: str = "fr"
    glossary_terms: list[str] = field(default_factory=list)
    expected_speaker_names: list[str] = field(default_factory=list)
    meeting_context: str = ""
    odoo_context: str = ""
    known_speakers: dict[str, str] = field(default_factory=dict)
    # External stakeholder company (client/prospect) for the title
    # prefix — "Acritec - Sujet". Never the host's own company (Ekonum).
    client_company: str = ""
    # Expected speaker-count hints (0 = let the model decide). Forwarded
    # to each STT's native diarisation config so the provider doesn't
    # under/over-segment — the same signal the local pyannote path uses.
    expected_min_speakers: int = 0
    expected_max_speakers: int = 0
    chunk_index: int = 0
    chunk_count: int = 1
    chunk_offset_seconds: float = 0.0
    chunk_duration_seconds: float = 0.0
    previous_tail: str = ""

    def bias_terms(self, limit: int = 200) -> list[str]:
        """De-duplicated business vocabulary + expected participant
        names, capped — fed to each provider's native term-boosting
        mechanism (Gladia custom_vocabulary, Deepgram keyterm, …)."""
        seen: set[str] = set()
        out: list[str] = []
        for term in [*self.glossary_terms, *self.expected_speaker_names]:
            cleaned = (term or "").strip()
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                out.append(cleaned)
            if len(out) >= limit:
                break
        return out


def _normalized_speaker(raw: Any, label_map: dict[str, str]) -> str:
    """Map a provider's raw speaker tag ("A", 0, "speaker_1") to a
    stable, user-friendly "Intervenant N" *within one window*. Empty
    tags (no diarisation) stay empty so the renderer omits the prefix.

    Cross-window identity is intentionally not reconciled here — STT
    diarisation labels aren't speaker IDs, so window 2's "A" may be a
    different person than window 1's. The LLM enrichment pass and the
    rename sheet reconcile names across the full transcript."""
    key = str(raw).strip()
    if not key:
        return ""
    if key not in label_map:
        label_map[key] = f"Intervenant {len(label_map) + 1}"
    return label_map[key]


def _segments_from_plain_text(text: str, duration_seconds: float) -> list[dict]:
    """Fallback segmentation when a provider returns only flat text
    (e.g. OpenAI transcribe without per-segment timestamps). Splits on
    sentence boundaries and distributes timestamps proportionally to
    word count across the window so the transcript stays navigable."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    pieces = re.split(r"(?<=[.!?…])\s+", cleaned)
    pieces = [p.strip() for p in pieces if p.strip()]
    if not pieces:
        return []
    total_words = sum(len(p.split()) for p in pieces) or 1
    span = max(float(duration_seconds or 0), float(len(pieces)))
    cursor = 0.0
    out: list[dict] = []
    for piece in pieces:
        share = len(piece.split()) / total_words
        seg_len = max(span * share, 0.5)
        out.append(
            {"start": round(cursor, 2), "end": round(cursor + seg_len, 2),
             "speaker": "", "text": piece}
        )
        cursor += seg_len
    return out


def _result_from_utterances(
    utterances: list[dict],
    *,
    model_id: str,
    context: CloudPromptContext,
) -> CloudChunkResult:
    """Build a :class:`CloudChunkResult` from a provider's utterance
    list. Each utterance is ``{start, end, speaker, text}`` in
    *chunk-local seconds*; we offset to the source timeline and bill
    the window by duration (per-hour providers)."""
    offset = context.chunk_offset_seconds
    label_map: dict[str, str] = {}
    result = CloudChunkResult()
    for utt in utterances:
        text = str(utt.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(utt.get("start") or 0.0)
            end = float(utt.get("end") or 0.0)
        except (TypeError, ValueError):
            continue
        if end < start:
            end = start + max(len(text.split()) / 3.0, 1.0)
        result.segments.append(
            {
                "start": round(start + offset, 2),
                "end": round(end + offset, 2),
                "speaker": _normalized_speaker(utt.get("speaker"), label_map),
                "text": text,
            }
        )
    if not result.segments:
        raise CloudTranscriptionError(
            "Le fournisseur a répondu mais sans aucun segment exploitable."
        )
    result.usage = CloudUsage(
        model=model_id,
        input_tokens=0,
        output_tokens=0,
        cost_usd=cost_for_duration(model_id, context.chunk_duration_seconds),
    )
    return result


def _multipart_body(
    fields: dict[str, str | list[str]],
    *,
    file_field: str,
    filename: str,
    file_bytes: bytes,
    file_content_type: str,
) -> tuple[bytes, str]:
    """Hand-rolled multipart/form-data (no third-party deps). The
    boundary is fixed and improbable — deterministic for tests and not
    present in audio payloads."""
    boundary = "----EkoVideoBoundary7MA4YWxkTrZu0gW"
    crlf = b"\r\n"
    bb = boundary.encode()
    parts: list[bytes] = []
    for name, raw_value in fields.items():
        values = raw_value if isinstance(raw_value, list) else [raw_value]
        field_name = f"{name}[]" if isinstance(raw_value, list) else name
        for value in values:
            parts += [
                b"--" + bb,
                b'Content-Disposition: form-data; name="' + field_name.encode() + b'"',
                b"",
                str(value).encode("utf-8"),
            ]
    parts += [
        b"--" + bb,
        b'Content-Disposition: form-data; name="' + file_field.encode()
        + b'"; filename="' + filename.encode() + b'"',
        b"Content-Type: " + file_content_type.encode(),
        b"",
        file_bytes,
        b"--" + bb + b"--",
        b"",
    ]
    return crlf.join(parts), f"multipart/form-data; boundary={boundary}"


def _audio_mime(path: str) -> str:
    from pathlib import Path as _Path

    return "audio/mpeg" if _Path(path).suffix.lower() == ".mp3" else "audio/wav"


class CloudProvider:
    """Base class: HTTP plumbing + the two-method contract."""

    provider_id = ""
    provider_label = ""

    def __init__(
        self,
        api_key: str,
        *,
        opener: Callable[..., Any] | None = None,
        timeout: float = 600.0,
    ):
        key = (api_key or "").strip()
        if not key:
            raise CloudTranscriptionError(
                f"Aucune clé API {self.provider_label} configurée. Ajoutez-la "
                "dans Réglages → Transcription Cloud.",
                code="cloud_auth",
            )
        self.api_key = key
        self.timeout = timeout
        self._opener = opener
        self._context = None if opener else _ssl_context()

    # -- HTTP ---------------------------------------------------------

    def _open(self, request: urllib.request.Request) -> Any:
        try:
            if self._opener is not None:
                return self._opener(request, timeout=self.timeout)
            return urllib.request.urlopen(
                request, timeout=self.timeout, context=self._context
            )
        except urllib.error.HTTPError as exc:
            raise _friendly_http_error(exc, self.provider_label) from exc
        except urllib.error.URLError as exc:
            raise CloudTranscriptionError(
                f"Impossible de joindre l'API {self.provider_label} : {exc.reason}. "
                "Vérifiez la connexion internet.",
                code="cloud_network",
            ) from exc
        except OSError as exc:
            # Même angle mort que côté Gemini : voir le commentaire là-bas.
            raise CloudTranscriptionError(
                f"Connexion interrompue avec l'API {self.provider_label} : {exc}. "
                "Vérifiez la connexion internet.",
                code="cloud_network",
            ) from exc

    def _request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        request = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        with self._open(request) as response:
            raw = _read_response(response, self.provider_label)
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
        return raw, resp_headers

    def _json(
        self,
        method: str,
        url: str,
        *,
        json_body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict, dict[str, str]]:
        data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
        merged = dict(headers or {})
        if data is not None:
            merged.setdefault("Content-Type", "application/json")
        raw, resp_headers = self._request(method, url, data=data, headers=merged)
        body: dict = {}
        text = raw.decode("utf-8", errors="replace") if raw else ""
        if text.strip():
            try:
                body = json.loads(text)
            except json.JSONDecodeError as exc:
                raise CloudTranscriptionError(
                    f"Réponse {self.provider_label} illisible : {exc}"
                ) from exc
        return body, resp_headers

    def _poll(
        self,
        url: str,
        *,
        headers: dict[str, str],
        is_done: Callable[[dict], bool],
        is_failed: Callable[[dict], bool],
        poll_seconds: float = 3.0,
        max_polls: int = 200,
        sleeper: Callable[[float], None] | None = None,
    ) -> dict:
        import time as _time

        sleep = sleeper or _time.sleep
        polls = 0
        while True:
            body, _ = self._json("GET", url, headers=headers)
            if is_failed(body):
                raise CloudTranscriptionError(
                    f"{self.provider_label} a échoué à transcrire l'audio."
                )
            if is_done(body):
                return body
            if polls >= max_polls:
                raise CloudTranscriptionError(
                    f"{self.provider_label} : délai dépassé en attendant la "
                    "transcription."
                )
            polls += 1
            sleep(poll_seconds)

    # -- contract -----------------------------------------------------

    def _catalogue_models(self) -> list[str]:
        """Model ids the app actually offers for this provider — what
        the key-check surfaces, so the count/names stay in sync with
        the catalogue instead of a stale hardcoded literal."""
        return [m["id"] for m in cloud_models_for_provider(self.provider_id)]

    def check_access(self) -> dict[str, Any]:
        raise NotImplementedError

    def transcribe(
        self, audio_path: str, *, model_id: str, context: CloudPromptContext
    ) -> CloudChunkResult:
        raise NotImplementedError


class GeminiProvider(CloudProvider):
    provider_id = "gemini"
    provider_label = "Gemini"

    def __init__(self, api_key: str, **kwargs):
        super().__init__(api_key, **kwargs)
        self._client = GeminiClient(api_key, opener=self._opener, timeout=self.timeout)

    def check_access(self) -> dict[str, Any]:
        # The live call validates the key (raises on failure); we then
        # report the models the app actually offers, not the full raw
        # API list.
        self._client.check_access()
        return {"ok": True, "models": self._catalogue_models()}

    def transcribe(
        self, audio_path: str, *, model_id: str, context: CloudPromptContext
    ) -> CloudChunkResult:
        prompt = build_cloud_prompt(
            language=context.language,
            glossary_terms=context.glossary_terms,
            expected_speaker_names=context.expected_speaker_names,
            meeting_context=context.meeting_context,
            odoo_context=context.odoo_context,
            known_speakers=context.known_speakers,
            client_company=context.client_company,
            chunk_index=context.chunk_index,
            chunk_count=context.chunk_count,
            chunk_offset_seconds=context.chunk_offset_seconds,
            previous_tail=context.previous_tail,
        )
        file_info: dict = {}
        try:
            file_info = self._client.upload_audio(audio_path)
            file_info = self._client.wait_until_active(file_info)
            raw = self._client.generate_transcription(
                model_id=model_id,
                file_uri=str(file_info.get("uri") or ""),
                mime_type=str(file_info.get("mimeType") or "audio/mp3"),
                prompt=prompt,
            )
            return parse_cloud_response(
                raw, model_id=model_id, chunk_offset_seconds=context.chunk_offset_seconds
            )
        finally:
            self._client.delete_file(file_info)


class OpenAITranscribeProvider(CloudProvider):
    provider_id = "openai"
    provider_label = "OpenAI"

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def check_access(self) -> dict[str, Any]:
        # Validate the key against the live endpoint, then report the
        # transcription models the app offers (not OpenAI's full list).
        self._json("GET", f"{OPENAI_API_BASE}/v1/models", headers=self._auth())
        return {"ok": True, "models": self._catalogue_models()}

    def _post_audio(self, audio_path: str, fields: dict[str, str | list[str]]) -> dict:
        from pathlib import Path as _Path

        body_bytes = _Path(audio_path).read_bytes()
        multipart, content_type = _multipart_body(
            fields,
            file_field="file",
            filename=_Path(audio_path).name,
            file_bytes=body_bytes,
            file_content_type=_audio_mime(audio_path),
        )
        raw, _ = self._request(
            "POST",
            f"{OPENAI_API_BASE}/v1/audio/transcriptions",
            data=multipart,
            headers={**self._auth(), "Content-Type": content_type},
        )
        try:
            return json.loads(raw.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError as exc:
            raise CloudTranscriptionError(
                f"Réponse OpenAI illisible : {exc}"
            ) from exc

    def timed_reading(self, audio_path: str, context: CloudPromptContext) -> CloudChunkResult:
        """Independent word-level acoustic anchors, also for quiet or overlapping replies."""
        fields = {"model": "whisper-1", "response_format": "verbose_json",
                  "timestamp_granularities": ["word"]}
        terms = context.bias_terms(limit=50)
        if terms:
            fields["prompt"] = ", ".join(terms)
        languages = self._language_hints(context)
        if languages:
            fields["language"] = languages[0]
        payload = self._post_audio(audio_path, fields)
        words = [{"start": round(float(w["start"]) + context.chunk_offset_seconds, 3),
                  "end": round(float(w["end"]) + context.chunk_offset_seconds, 3),
                  "text": str(w["word"]).strip()} for w in payload.get("words", [])]
        if not words:
            raise CloudTranscriptionError("La relecture horodatée OpenAI est vide.")
        return CloudChunkResult(segments=words, usage=CloudUsage(
            model="whisper-1", cost_usd=round(context.chunk_duration_seconds * .006 / 60, 6)))

    @staticmethod
    def _context_prompt(context: CloudPromptContext) -> str:
        parts: list[str] = []
        if (context.meeting_context or "").strip():
            parts.append("Sujet de la réunion : " + context.meeting_context.strip() + ".")
        if (context.odoo_context or "").strip():
            parts.append("Contexte métier : " + context.odoo_context.strip() + ".")
        if context.expected_speaker_names:
            parts.append(
                "Participants attendus : "
                + ", ".join(name.strip() for name in context.expected_speaker_names if name.strip())
                + "."
            )
        if (context.previous_tail or "").strip():
            parts.append(
                "Fin de la partie précédente, uniquement pour continuité : "
                + context.previous_tail.strip()
            )
        return " ".join(parts)

    @staticmethod
    def _keyword_hints(context: CloudPromptContext) -> list[str]:
        # OpenAI rejects the complete request if one keyword contains
        # angle brackets or a line break. Drop invalid hints instead of
        # turning a harmless vocabulary entry into a failed meeting.
        return [
            term
            for term in context.bias_terms(limit=100)
            if not any(char in term for char in "<>\r\n")
        ]

    @staticmethod
    def _language_hints(context: CloudPromptContext) -> list[str]:
        raw = (context.language or "").strip().lower()
        if not raw or raw == "auto":
            return []
        return [part for part in re.split(r"[\s,;]+", raw) if part]

    def transcribe(
        self, audio_path: str, *, model_id: str, context: CloudPromptContext
    ) -> CloudChunkResult:
        entry = cloud_model_entry(model_id)
        api_model = str(entry.get("api_model") or model_id)
        prompt_terms = ", ".join(context.bias_terms(limit=100))
        fields: dict[str, str | list[str]] = {
            "model": api_model,
            "response_format": "json",
        }
        modern_context = bool(entry.get("openai_context_fields"))
        language_hints = self._language_hints(context)
        if modern_context and language_hints:
            fields["languages"] = language_hints
        elif language_hints:
            fields["language"] = language_hints[0]
        # The transcription ``prompt`` biases decoding toward our
        # vocabulary, participants and the meeting topic.
        prompt_parts: list[str] = []
        if prompt_terms and not modern_context:
            prompt_parts.append("Vocabulaire et participants attendus : " + prompt_terms + ".")
        structured_prompt = self._context_prompt(context)
        if structured_prompt:
            prompt_parts.append(structured_prompt)
        if entry.get("diarizes"):
            fields.update(response_format="diarized_json", chunking_strategy="auto")
        elif prompt_parts:
            fields["prompt"] = " ".join(prompt_parts)
        if modern_context:
            keywords = self._keyword_hints(context)
            if keywords:
                fields["keywords"] = keywords
        payload = self._post_audio(audio_path, fields)
        # gpt-4o-transcribe-diarize returns per-speaker segments; the
        # plain/mini models return flat text. Handle both, plus the
        # legacy verbose_json "segments" shape, defensively.
        raw_segments = payload.get("segments") or payload.get("utterances") or []
        utterances: list[dict] = []
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            utterances.append(
                {
                    "start": parse_cloud_timestamp(seg.get("start")) or 0.0,
                    "end": parse_cloud_timestamp(seg.get("end")) or 0.0,
                    "speaker": seg.get("speaker") or seg.get("speaker_id") or "",
                    "text": seg.get("text") or seg.get("transcript") or "",
                }
            )
        if entry.get("diarizes") and (
            not utterances or any(not u["speaker"] for u in utterances)
        ):
            raise CloudTranscriptionError("OpenAI a répondu sans diarisation exploitable.")
        if not utterances:
            text = str(payload.get("text") or "")
            utterances = _segments_from_plain_text(text, context.chunk_duration_seconds)
        return _result_from_utterances(utterances, model_id=model_id, context=context)


class AssemblyAIProvider(CloudProvider):
    provider_id = "assemblyai"
    provider_label = "AssemblyAI"

    def _auth(self) -> dict[str, str]:
        return {"authorization": self.api_key}

    def check_access(self) -> dict[str, Any]:
        # Listing transcripts is the cheapest authenticated GET.
        self._json(
            "GET",
            f"{ASSEMBLYAI_API_BASE}/v2/transcript?limit=1",
            headers=self._auth(),
        )
        return {"ok": True, "models": self._catalogue_models()}

    def transcribe(
        self, audio_path: str, *, model_id: str, context: CloudPromptContext
    ) -> CloudChunkResult:
        from pathlib import Path as _Path

        upload_body, _ = self._request(
            "POST",
            f"{ASSEMBLYAI_API_BASE}/v2/upload",
            data=_Path(audio_path).read_bytes(),
            headers={**self._auth(), "Content-Type": "application/octet-stream"},
        )
        try:
            upload_url = json.loads(upload_body.decode("utf-8")).get("upload_url")
        except (json.JSONDecodeError, AttributeError):
            upload_url = None
        if not upload_url:
            raise CloudTranscriptionError("Téléversement AssemblyAI sans URL.")
        config: dict[str, Any] = {
            "audio_url": upload_url,
            "speaker_labels": True,
            "punctuate": True,
            "format_text": True,
        }
        lang = (context.language or "").strip()
        if lang:
            config["language_code"] = lang
        else:
            config["language_detection"] = True
        # Forward the expected speaker count to the diarisation model.
        lo, hi = context.expected_min_speakers, context.expected_max_speakers
        if lo > 0 and lo == hi:
            config["speakers_expected"] = lo
        elif lo > 0 or hi > 0:
            opts: dict[str, int] = {}
            if lo > 0:
                opts["min_speakers_expected"] = lo
            if hi > 0:
                opts["max_speakers_expected"] = hi
            config["speaker_options"] = opts
        # NB: ``word_boost`` is intentionally not sent — it's absent from
        # the current transcript schema and a rejected field would 400
        # the job (and silently bounce us to the local engine). Business
        # vocabulary is restored downstream by the LLM enrichment pass.
        created, _ = self._json(
            "POST",
            f"{ASSEMBLYAI_API_BASE}/v2/transcript",
            json_body=config,
            headers=self._auth(),
        )
        transcript_id = str(created.get("id") or "")
        if not transcript_id:
            raise CloudTranscriptionError("AssemblyAI n'a pas créé de transcription.")
        done = self._poll(
            f"{ASSEMBLYAI_API_BASE}/v2/transcript/{transcript_id}",
            headers=self._auth(),
            is_done=lambda b: str(b.get("status")) == "completed",
            is_failed=lambda b: str(b.get("status")) == "error",
        )
        utterances = [
            {
                "start": float(u.get("start") or 0) / 1000.0,
                "end": float(u.get("end") or 0) / 1000.0,
                "speaker": u.get("speaker") or "",
                "text": u.get("text") or "",
            }
            for u in (done.get("utterances") or [])
            if isinstance(u, dict)
        ]
        if not utterances and done.get("text"):
            utterances = _segments_from_plain_text(
                str(done.get("text")), context.chunk_duration_seconds
            )
        return _result_from_utterances(utterances, model_id=model_id, context=context)


class DeepgramProvider(CloudProvider):
    provider_id = "deepgram"
    provider_label = "Deepgram"

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Token {self.api_key}"}

    def check_access(self) -> dict[str, Any]:
        self._json("GET", f"{DEEPGRAM_API_BASE}/v1/projects", headers=self._auth())
        return {"ok": True, "models": self._catalogue_models()}

    def transcribe(
        self, audio_path: str, *, model_id: str, context: CloudPromptContext
    ) -> CloudChunkResult:
        from pathlib import Path as _Path
        from urllib.parse import urlencode

        entry = cloud_model_entry(model_id)
        params = {
            "model": str(entry.get("api_model") or "nova-3"),
            "diarize": "true",
            "punctuate": "true",
            "utterances": "true",
            "smart_format": "true",
        }
        lang = (context.language or "").strip()
        if lang:
            params["language"] = lang
        else:
            params["detect_language"] = "true"
        query = urlencode(params)
        # Deepgram caps keyterms at 500 tokens; their docs recommend the
        # 20-50 most critical terms. Send vocabulary + expected names.
        keyterms = context.bias_terms(limit=50)
        if keyterms:
            query += "".join(
                "&keyterm=" + urllib.parse.quote(t) for t in keyterms
            )
        raw, _ = self._request(
            "POST",
            f"{DEEPGRAM_API_BASE}/v1/listen?{query}",
            data=_Path(audio_path).read_bytes(),
            headers={**self._auth(), "Content-Type": _audio_mime(audio_path)},
        )
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError as exc:
            raise CloudTranscriptionError(f"Réponse Deepgram illisible : {exc}") from exc
        results = payload.get("results") or {}
        utterances = [
            {
                "start": float(u.get("start") or 0),
                "end": float(u.get("end") or 0),
                "speaker": f"spk{u.get('speaker')}" if u.get("speaker") is not None else "",
                "text": u.get("transcript") or "",
            }
            for u in (results.get("utterances") or [])
            if isinstance(u, dict)
        ]
        if not utterances:
            # Fall back to the channel transcript when utterances are off.
            channels = results.get("channels") or []
            if channels:
                alt = ((channels[0].get("alternatives") or [{}])[0])
                text = str(alt.get("transcript") or "")
                utterances = _segments_from_plain_text(
                    text, context.chunk_duration_seconds
                )
        return _result_from_utterances(utterances, model_id=model_id, context=context)


class GladiaProvider(CloudProvider):
    provider_id = "gladia"
    provider_label = "Gladia"

    def _auth(self) -> dict[str, str]:
        return {"x-gladia-key": self.api_key}

    def check_access(self) -> dict[str, Any]:
        self._json(
            "GET",
            f"{GLADIA_API_BASE}/v2/pre-recorded?limit=1",
            headers=self._auth(),
        )
        return {"ok": True, "models": self._catalogue_models()}

    def transcribe(
        self, audio_path: str, *, model_id: str, context: CloudPromptContext
    ) -> CloudChunkResult:
        from pathlib import Path as _Path

        multipart, content_type = _multipart_body(
            {},
            file_field="audio",
            filename=_Path(audio_path).name,
            file_bytes=_Path(audio_path).read_bytes(),
            file_content_type=_audio_mime(audio_path),
        )
        # _json only sends JSON; the multipart upload goes through the
        # raw _request path.
        raw, _ = self._request(
            "POST",
            f"{GLADIA_API_BASE}/v2/upload",
            data=multipart,
            headers={**self._auth(), "Content-Type": content_type},
        )
        try:
            audio_url = json.loads(raw.decode("utf-8")).get("audio_url")
        except (json.JSONDecodeError, AttributeError):
            audio_url = None
        if not audio_url:
            raise CloudTranscriptionError("Téléversement Gladia sans URL audio.")
        config: dict[str, Any] = {"audio_url": audio_url, "diarization": True}
        api_model = str(cloud_model_entry(model_id).get("api_model") or "").strip()
        if api_model:
            # Without an explicit model Gladia defaults to Solaria-1;
            # send it so Solaria-3 (and any future model) is honoured.
            config["model"] = api_model
        lang = (context.language or "").strip()
        if lang:
            config["language"] = lang
        else:
            config["detect_language"] = True
        # Business vocabulary + expected participant names bias the model
        # toward the right spellings.
        vocab = context.bias_terms(limit=1000)
        if vocab:
            config["custom_vocabulary"] = vocab
        # Expected speaker count → diarisation config.
        lo, hi = context.expected_min_speakers, context.expected_max_speakers
        if lo > 0 and lo == hi:
            config["diarization_config"] = {"number_of_speakers": lo}
        elif lo > 0 or hi > 0:
            diar: dict[str, int] = {}
            if lo > 0:
                diar["min_speakers"] = lo
            if hi > 0:
                diar["max_speakers"] = hi
            config["diarization_config"] = diar
        created, _ = self._json(
            "POST",
            f"{GLADIA_API_BASE}/v2/pre-recorded",
            json_body=config,
            headers=self._auth(),
        )
        result_url = str(created.get("result_url") or "")
        if not result_url:
            transcript_id = str(created.get("id") or "")
            if not transcript_id:
                raise CloudTranscriptionError("Gladia n'a pas créé de transcription.")
            result_url = f"{GLADIA_API_BASE}/v2/pre-recorded/{transcript_id}"
        done = self._poll(
            result_url,
            headers=self._auth(),
            is_done=lambda b: str(b.get("status")) == "done",
            is_failed=lambda b: str(b.get("status")) == "error",
        )
        transcription = (done.get("result") or {}).get("transcription") or {}
        utterances = [
            {
                "start": float(u.get("start") or 0),
                "end": float(u.get("end") or 0),
                "speaker": f"spk{u.get('speaker')}" if u.get("speaker") is not None else "",
                "text": u.get("text") or "",
            }
            for u in (transcription.get("utterances") or [])
            if isinstance(u, dict)
        ]
        if not utterances and transcription.get("full_transcript"):
            utterances = _segments_from_plain_text(
                str(transcription.get("full_transcript")),
                context.chunk_duration_seconds,
            )
        return _result_from_utterances(utterances, model_id=model_id, context=context)


_PROVIDER_CLASSES: dict[str, type[CloudProvider]] = {
    "gemini": GeminiProvider,
    "openai": OpenAITranscribeProvider,
    "assemblyai": AssemblyAIProvider,
    "deepgram": DeepgramProvider,
    "gladia": GladiaProvider,
}


def get_cloud_provider(
    provider_id: str,
    api_key: str,
    *,
    opener: Callable[..., Any] | None = None,
    timeout: float = 600.0,
) -> CloudProvider:
    cls = _PROVIDER_CLASSES.get((provider_id or "").strip().lower())
    if cls is None:
        raise CloudTranscriptionError(
            f"Fournisseur cloud inconnu : {provider_id!r}.", code="cloud_provider"
        )
    return cls(api_key, opener=opener, timeout=timeout)
