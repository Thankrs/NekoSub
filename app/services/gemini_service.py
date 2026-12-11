"""Native google-genai multimodal transcription/translation with token-saving defaults."""

from __future__ import annotations

import asyncio
import random
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field, TypeAdapter

from app.models import RawSubtitleItem, SubtitleSegment, TranslationOptions
from app.services.error_translator import diagnose_error

T = TypeVar("T")
INLINE_MAX_BYTES = 18 * 1024 * 1024
NO_TRANSLATE_TARGETS = {"不翻译（仅提取原文）", "仅原文", "none"}

RetryCallback = Optional[Callable[[int, float, str], Awaitable[None]]]
UsageCallback = Optional[Callable[[dict], None]]


# Compact structured-output schemas: short keys cut repeated output tokens per cue.
class CompactCue(BaseModel):
    s: int = Field(description="start ms")
    e: int = Field(description="end ms")
    o: str = Field(description="original speech")
    t: str = Field(description="translation")


class CompactSourceOnlyCue(BaseModel):
    s: int = Field(description="start ms")
    e: int = Field(description="end ms")
    o: str = Field(description="original speech")


class CompactTrans(BaseModel):
    i: int
    t: str


_CUE_ADAPTER = TypeAdapter(list[CompactCue])
_SOURCE_ONLY_ADAPTER = TypeAdapter(list[CompactSourceOnlyCue])
_TRANS_ADAPTER = TypeAdapter(list[CompactTrans])

_BLOCKED_REASONS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"}


class GeminiServiceError(RuntimeError):
    """Non-retryable or exhausted Gemini API failure with natural Chinese message."""

    def __init__(self, message: str, *, abort_task: bool = False) -> None:
        super().__init__(message)
        self.abort_task = abort_task


def is_transcribe_only(target_language: str) -> bool:
    return (target_language or "").strip() in NO_TRANSLATE_TARGETS


def classify_gemini_error(exc: Exception) -> tuple[bool, Optional[float], str]:
    """Return (is_retryable, suggested_delay_s, natural_chinese_message)."""
    diag = diagnose_error(exc)
    return diag.retryable, diag.retry_delay_s, diag.user_message


async def run_with_backoff(
    operation: Callable[[], Awaitable[T]],
    on_retry: RetryCallback = None,
    max_retries: int = 5,
    base_delay: float = 4.0,
) -> T:
    """Execute an async Gemini operation with exponential backoff + natural-language error diagnosis."""
    attempt = 0
    while True:
        try:
            return await operation()
        except GeminiServiceError:
            raise
        except Exception as exc:
            if sys.stderr is not None:
                try:
                    print(f"[GeminiError attempt={attempt}] {type(exc).__name__}: {exc}", file=sys.stderr)
                except Exception:
                    pass
            diag = diagnose_error(exc)
            effective_max = (
                min(max_retries, diag.max_retries_override)
                if diag.max_retries_override is not None
                else max_retries
            )
            if not diag.retryable or attempt >= effective_max:
                raise GeminiServiceError(diag.user_message, abort_task=diag.abort_task) from exc

            attempt += 1
            delay = max(diag.retry_delay_s or 0.0, base_delay * (2 ** (attempt - 1))) + random.uniform(0.3, 1.5)
            delay = min(delay, 90.0)
            if on_retry:
                await on_retry(attempt, delay, diag.retry_message or diag.user_message)
            await asyncio.sleep(delay)


def build_thinking_config(model: str) -> Optional[types.ThinkingConfig]:
    """Minimise hidden 'thinking' tokens (billed as output) for transcription workloads."""
    m = (model or "").lower()
    if not m.startswith("gemini"):
        return None
    if "2.5" in m or "2.0" in m:
        return types.ThinkingConfig(thinking_budget=128 if "pro" in m else 0)
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)


def _check_response_blocked(response) -> None:
    feedback = getattr(response, "prompt_feedback", None)
    block_reason = getattr(feedback, "block_reason", None)
    if block_reason:
        br_name = getattr(block_reason, "name", str(block_reason)).upper()
        if br_name and br_name != "BLOCK_REASON_UNSPECIFIED":
            raise GeminiServiceError(
                "该音频片段中的部分内容触发了 AI 平台的安全审核限制，未能生成字幕。你可以跳过该段或换用其他模型重试。"
            )

    candidates = getattr(response, "candidates", None) or []
    if candidates:
        fr = getattr(candidates[0], "finish_reason", None)
        fr_name = getattr(fr, "name", str(fr or "")).upper()
        if fr_name in _BLOCKED_REASONS:
            raise GeminiServiceError(
                "该音频片段中的部分内容触发了 AI 平台的安全审核限制，未能生成字幕。你可以跳过该段或换用其他模型重试。"
            )


def _generate(client: genai.Client, model: str, contents, schema, temperature: float):
    """generate_content with minimal thinking; retry once without it if the model rejects it."""
    thinking = build_thinking_config(model)

    def _call(with_thinking: bool):
        cfg = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=temperature,
            thinking_config=thinking if with_thinking else None,
        )
        return client.models.generate_content(model=model, contents=contents, config=cfg)

    if thinking is None:
        return _call(False)
    try:
        return _call(True)
    except genai_errors.ClientError as exc:
        if getattr(exc, "code", None) == 400 and "think" in str(exc).lower():
            return _call(False)
        raise


def _report_usage(response, on_usage: UsageCallback) -> None:
    if not on_usage:
        return
    um = getattr(response, "usage_metadata", None)
    if um is None:
        return
    on_usage(
        {
            "input": int(getattr(um, "prompt_token_count", 0) or 0),
            "output": int(getattr(um, "candidates_token_count", 0) or 0),
            "thinking": int(getattr(um, "thoughts_token_count", 0) or 0),
        }
    )


def build_chunk_prompt(chunk_duration_ms: int, options: TranslationOptions) -> str:
    """Compact prompt: minimal input tokens per request while preserving anti-drift rules."""
    glossary = options.glossary_notes.strip()
    if is_transcribe_only(options.target_language):
        lines = [
            f"Transcribe this {chunk_duration_ms / 1000:.1f}s audio verbatim in its spoken language.",
            f"Return JSON array of {{s,e,o}}. s/e = integer ms from clip start (0<=s<e<={chunk_duration_ms}; e.g. 01:23.4 -> 83400), "
            "o = punctuated speech.",
            "One sentence per item (1-8s). Return [] if no speech.",
        ]
    else:
        lines = [
            f"Transcribe this {chunk_duration_ms / 1000:.1f}s audio and translate each line into {options.target_language}.",
            f"Return JSON array of {{s,e,o,t}}. s/e = integer ms from clip start (0<=s<e<={chunk_duration_ms}; e.g. 01:23.4 -> 83400), "
            "o = verbatim original speech, t = translation.",
            "One sentence per item (1-8s). Return [] if no speech.",
            f"Style: {options.translation_style}.",
        ]
    if glossary:
        lines.append(f"Glossary/context: {glossary}")
    return "\n".join(lines)


def _sync_transcribe_chunk(
    api_key: str,
    chunk_path: Path,
    chunk_duration_ms: int,
    options: TranslationOptions,
    on_usage: UsageCallback,
) -> list[RawSubtitleItem]:
    client = genai.Client(api_key=api_key)
    uploaded = None
    source_only = is_transcribe_only(options.target_language)
    try:
        if chunk_path.stat().st_size <= INLINE_MAX_BYTES:
            audio_part = types.Part.from_bytes(data=chunk_path.read_bytes(), mime_type="audio/mp3")
        else:
            uploaded = client.files.upload(file=str(chunk_path))
            deadline = time.monotonic() + 180.0
            while True:
                state_name = getattr(getattr(uploaded, "state", None), "name", "") or ""
                if state_name.upper() == "FAILED":
                    raise GeminiServiceError("云端预处理该音频切片失败，请点击「仅重试失败切片」再试。")
                if not state_name or state_name.upper() == "ACTIVE":
                    break
                if time.monotonic() > deadline:
                    raise GeminiServiceError("等待云端读取音频文件超时，请检查网络连接后重试。")
                time.sleep(2.0)
                uploaded = client.files.get(name=uploaded.name)
            audio_part = uploaded

        schema = list[CompactSourceOnlyCue] if source_only else list[CompactCue]
        response = _generate(
            client,
            options.model,
            [audio_part, build_chunk_prompt(chunk_duration_ms, options)],
            schema,
            0.1,
        )
        _report_usage(response, on_usage)
        _check_response_blocked(response)

        parsed = getattr(response, "parsed", None)
        if source_only:
            if isinstance(parsed, list):
                src_cues = [
                    c if isinstance(c, CompactSourceOnlyCue) else CompactSourceOnlyCue.model_validate(c)
                    for c in parsed
                ]
            else:
                raw = (response.text or "").strip()
                src_cues = _SOURCE_ONLY_ADAPTER.validate_json(raw) if raw else []
            return [RawSubtitleItem(start_ms=c.s, end_ms=c.e, original=c.o, translation="") for c in src_cues]

        if isinstance(parsed, list):
            cues = [c if isinstance(c, CompactCue) else CompactCue.model_validate(c) for c in parsed]
        else:
            raw = (response.text or "").strip()
            cues = _CUE_ADAPTER.validate_json(raw) if raw else []
        return [RawSubtitleItem(start_ms=c.s, end_ms=c.e, original=c.o, translation=c.t) for c in cues]
    finally:
        if uploaded is not None and getattr(uploaded, "name", None):
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass


async def transcribe_and_translate_chunk(
    api_key: str,
    chunk_path: Path,
    chunk_duration_ms: int,
    options: TranslationOptions,
    on_retry: RetryCallback = None,
    on_usage: UsageCallback = None,
) -> list[RawSubtitleItem]:
    """Send one audio chunk to Gemini and return structured subtitle items (with backoff)."""

    async def _call() -> list[RawSubtitleItem]:
        return await asyncio.to_thread(
            _sync_transcribe_chunk, api_key, chunk_path, chunk_duration_ms, options, on_usage
        )

    return await run_with_backoff(_call, on_retry=on_retry)


def _sync_retranslate_batch(
    api_key: str,
    segments: list[SubtitleSegment],
    options: TranslationOptions,
    on_usage: UsageCallback,
    context_pairs: Optional[list[tuple[str, str]]] = None,
) -> dict[int, str]:
    client = genai.Client(api_key=api_key)
    body = "\n".join(f"{s.index}|{s.original.replace(chr(10), ' ')}" for s in segments)
    glossary = options.glossary_notes.strip()
    ctx_text = ""
    if context_pairs:
        ctx_lines = "\n".join(f'- "{o}" => "{t}"' for o, t in context_pairs[-3:])
        ctx_text = (
            "Previous translated lines (read-only context for consistent tone/pronouns; do NOT include in output):\n"
            + ctx_lines
            + "\n"
        )
    prompt = (
        f"Translate each line into {options.target_language}. Style: {options.translation_style}.\n"
        + (f"Glossary/context: {glossary}\n" if glossary else "")
        + ctx_text
        + "Input lines are 'id|text'. Return a JSON array of {i: id, t: translation}, one per input line.\n\n"
        + body
    )
    response = _generate(client, options.model, prompt, list[CompactTrans], 0.2)
    _report_usage(response, on_usage)
    _check_response_blocked(response)

    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, list):
        items = [x if isinstance(x, CompactTrans) else CompactTrans.model_validate(x) for x in parsed]
    else:
        raw = (response.text or "").strip()
        items = _TRANS_ADAPTER.validate_json(raw) if raw else []
    return {x.i: x.t.strip() for x in items}


async def retranslate_subtitles_batch(
    api_key: str,
    segments: list[SubtitleSegment],
    options: TranslationOptions,
    on_retry: RetryCallback = None,
    on_usage: UsageCallback = None,
    context_pairs: Optional[list[tuple[str, str]]] = None,
) -> dict[int, str]:
    """Re-translate existing subtitle text without re-uploading audio."""

    async def _call() -> dict[int, str]:
        return await asyncio.to_thread(
            _sync_retranslate_batch, api_key, segments, options, on_usage, context_pairs
        )

    return await run_with_backoff(_call, on_retry=on_retry)


def _sync_list_models(api_key: str) -> list[str]:
    client = genai.Client(api_key=api_key)
    names: list[str] = []
    for model in client.models.list():
        name = str(getattr(model, "name", "") or "").removeprefix("models/")
        actions = getattr(model, "supported_actions", None) or []
        if actions and "generateContent" not in actions:
            continue
        if "gemini" in name.lower():
            names.append(name)
    return sorted(set(names))


async def list_available_models(api_key: str) -> list[str]:
    """Fetch Gemini models supporting generateContent for the configured API key."""
    try:
        return await asyncio.to_thread(_sync_list_models, api_key)
    except Exception as exc:
        diag = diagnose_error(exc)
        raise GeminiServiceError(diag.user_message, abort_task=diag.abort_task) from exc
