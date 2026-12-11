"""Universal multi-provider subtitle translation service (Gemini + OpenAI-compatible APIs + Ollama)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from app.config import TRANSLATION_PROVIDER_SPECS
from app.models import SubtitleSegment, TranslationOptions
from app.services import gemini_service
from app.services.error_translator import diagnose_error
from app.services.gemini_service import GeminiServiceError, RetryCallback, UsageCallback
from app.services.proc_utils import hidden_subprocess_kwargs

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_LINE_PAIR_RE = re.compile(r"^\s*#?(\d+)\s*[|｜:\t]\s*(.+?)\s*$")
_PARTIAL_JSON_ITEM_RE = re.compile(
    r'\{\s*"(?:i|index|id)"\s*:\s*(\d+)\s*,\s*"(?:t|translation|text)"\s*:\s*"((?:\\.|[^"\\])*)"\s*\}'
)


def _ollama_origin(base_url: str) -> Optional[str]:
    parsed = urlparse((base_url or "http://127.0.0.1:11434/v1").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _find_ollama_exe() -> Optional[str]:
    found = shutil.which("ollama")
    if found:
        return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or ""
        if local_app:
            cand = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
            if cand.is_file():
                return str(cand)
    return None


async def ensure_ollama_running(base_url: str) -> bool:
    """If targeting local Ollama and it is offline, silently launch `ollama serve` and wait."""
    origin = _ollama_origin(base_url)
    if not origin:
        return False
    parsed = urlparse(origin)
    if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
        return True

    async with httpx.AsyncClient(timeout=2.0) as client:
        try:
            r = await client.get(f"{origin}/api/version")
            if r.status_code == 200:
                return True
        except Exception:
            pass

    exe = _find_ollama_exe()
    if not exe:
        return False

    try:
        subprocess.Popen(
            [exe, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **hidden_subprocess_kwargs(),
        )
    except OSError:
        return False

    async with httpx.AsyncClient(timeout=2.0) as client:
        for _ in range(25):
            await asyncio.sleep(0.4)
            try:
                r = await client.get(f"{origin}/api/version")
                if r.status_code == 200:
                    return True
            except Exception:
                continue
    return False


async def unload_ollama_model(base_url: str, model: str) -> None:
    """Immediately release VRAM on local Ollama after translation finishes (keep_alive=0)."""
    origin = _ollama_origin(base_url)
    clean_model = (model or "").strip()
    if not origin or not clean_model:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{origin}/api/generate",
                json={"model": clean_model, "keep_alive": 0},
            )
    except Exception:
        pass


def normalize_openai_base_url(raw_url: str, provider: str) -> str:
    """Normalize user-entered base URL so /chat/completions and /models resolve reliably."""
    spec = TRANSLATION_PROVIDER_SPECS.get(provider, {})
    url = (raw_url or "").strip() or str(spec.get("default_base_url") or "").strip()
    if not url:
        raise GeminiServiceError("请先在左侧填写自定义翻译 API 的接口地址（Base URL，例如 https://api.xxx.com/v1）。", abort_task=True)

    url = url.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GeminiServiceError(f"翻译接口地址格式不正确（{url}），请填写以 http:// 或 https:// 开头的完整地址。", abort_task=True)

    # Bare origin like https://api.deepseek.com or http://127.0.0.1:11434 -> append /v1
    if not parsed.path or parsed.path == "/":
        url = f"{url}/v1"

    return url


def parse_translation_response_text(raw_text: str, valid_indices: set[int]) -> dict[int, str]:
    """Resiliently parse JSON array, JSON wrapper object, or `id|translation` lines."""
    cleaned = _THINK_TAG_RE.sub("", raw_text or "").strip()
    if not cleaned:
        return {}

    candidates = [cleaned]
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        candidates.insert(0, fence_match.group(1).strip())

    # Also extract substring from first '[' to last ']' if surrounded by prose
    first_bracket = cleaned.find("[")
    last_bracket = cleaned.rfind("]")
    if 0 <= first_bracket < last_bracket:
        candidates.append(cleaned[first_bracket : last_bracket + 1])

    result: dict[int, str] = {}
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except Exception:
            continue

        items = None
        if isinstance(parsed, list):
            items = parsed
        elif isinstance(parsed, dict):
            for key in ("items", "translations", "subtitles", "data", "result"):
                if isinstance(parsed.get(key), list):
                    items = parsed[key]
                    break
            if items is None:
                # Dict mapping {"1": "译文", "2": "译文"}
                for k, v in parsed.items():
                    if str(k).isdigit() and isinstance(v, str) and v.strip():
                        idx = int(k)
                        if idx in valid_indices:
                            result[idx] = v.strip()
                if result:
                    return result

        if isinstance(items, list):
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                raw_idx = obj.get("i", obj.get("index", obj.get("id")))
                raw_trans = obj.get("t", obj.get("translation", obj.get("text")))
                if raw_idx is None or raw_trans is None:
                    continue
                try:
                    idx = int(raw_idx)
                except (TypeError, ValueError):
                    continue
                trans = str(raw_trans).strip()
                if idx in valid_indices and trans:
                    result[idx] = trans
            if result:
                return result

    # Fallback 1: recover individual valid JSON objects if array was truncated at end
    for m in _PARTIAL_JSON_ITEM_RE.finditer(cleaned):
        try:
            idx = int(m.group(1))
            trans = json.loads(f'"{m.group(2)}"').strip()
        except Exception:
            continue
        if idx in valid_indices and trans:
            result[idx] = trans
    if result:
        return result

    # Fallback 2: line-by-line `1|译文` parsing (helpful for smaller local Ollama models)
    for line in cleaned.splitlines():
        m = _LINE_PAIR_RE.match(line)
        if m:
            idx = int(m.group(1))
            trans = m.group(2).strip()
            if idx in valid_indices and trans:
                result[idx] = trans

    return result


async def list_provider_models(provider: str, api_key: str, base_url: str = "") -> list[str]:
    """Query live available models from Gemini or any OpenAI-compatible / Ollama endpoint."""
    prov = (provider or "gemini").strip().lower()
    if prov == "gemini":
        return await gemini_service.list_available_models(api_key)

    norm_base = normalize_openai_base_url(base_url, prov)
    if prov == "ollama":
        await ensure_ollama_running(norm_base)
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(f"{norm_base}/models", headers=headers)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
            payload = resp.json()
    except Exception as exc:
        diag = diagnose_error(exc)
        raise GeminiServiceError(diag.user_message, abort_task=diag.abort_task) from exc

    models: list[str] = []
    data_list = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data_list, list):
        for entry in data_list:
            if isinstance(entry, dict) and entry.get("id"):
                models.append(str(entry["id"]))
    return sorted(set(models))


async def _openai_compatible_translate_once(
    provider: str,
    api_key: str,
    base_url: str,
    segments: list[SubtitleSegment],
    options: TranslationOptions,
    on_usage: UsageCallback,
    context_pairs: Optional[list[tuple[str, str]]] = None,
) -> dict[int, str]:
    norm_base = normalize_openai_base_url(base_url, provider)
    if provider == "ollama":
        await ensure_ollama_running(norm_base)
    spec = TRANSLATION_PROVIDER_SPECS.get(provider, {})
    if spec.get("needs_api_key", True) and not api_key.strip():
        label = spec.get("label") or provider
        raise GeminiServiceError(
            f"请先在左侧配置区填写并保存「{label}」的 API Key。",
            abort_task=True,
        )

    model_id = (options.model or "").strip() or str(spec.get("default_model") or "").strip()
    if not model_id:
        raise GeminiServiceError("请先选择或输入用于翻译的模型名称（Model ID）。", abort_task=True)

    glossary = options.glossary_notes.strip()
    sys_lines = [
        f"You are an expert subtitle translator. Translate each `id|text` line into {options.target_language}.",
        f"Style: {options.translation_style}.",
        'Output ONLY a valid JSON array of objects: [{"i":1,"t":"translated line"}, ...].',
        "Keep 1-to-1 correspondence with input IDs. Do not merge or skip lines. No markdown commentary.",
    ]
    if glossary:
        sys_lines.append(f"Glossary / domain context: {glossary}")
    if context_pairs:
        ctx_block = "\n".join(f'- "{o}" => "{t}"' for o, t in context_pairs[-3:])
        sys_lines.append(
            "Previous translated lines (read-only context for consistent tone/pronouns; do NOT include in output):\n"
            + ctx_block
        )

    compact_lines = "\n".join(f"{seg.index}|{seg.original}" for seg in segments)
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    body: dict[str, object] = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": "\n".join(sys_lines)},
            {"role": "user", "content": compact_lines},
        ],
        "temperature": 0.2,
    }
    if provider == "ollama":
        # Cap output tokens & add mild frequency penalty so local models never hang in JSON repetition loops
        body["max_tokens"] = max(512, min(2200, len(segments) * 75))
        body["frequency_penalty"] = 0.15

    read_timeout = 150.0 if provider == "ollama" else 180.0
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(read_timeout, connect=20.0),
        follow_redirects=True,
    ) as client:
        resp = await client.post(f"{norm_base}/chat/completions", headers=headers, json=body)

    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:800]}")

    data = resp.json()
    if on_usage and isinstance(data, dict) and isinstance(data.get("usage"), dict):
        u = data["usage"]
        details = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
        on_usage(
            {
                "input": int(u.get("prompt_tokens", 0) or 0),
                "output": int(u.get("completion_tokens", 0) or 0),
                "thinking": int(details.get("reasoning_tokens", 0) or 0),
            }
        )

    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise ValueError("validation error: empty choices from translation API")

    msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
    content = str((msg or {}).get("content") or "")
    valid_ids = {seg.index for seg in segments}
    parsed_map = parse_translation_response_text(content, valid_ids)
    if segments and not parsed_map:
        raise ValueError("validation error: failed to parse structured translation items")
    return parsed_map


async def translate_subtitles_batch(
    provider: str,
    api_key: str,
    base_url: str,
    segments: list[SubtitleSegment],
    options: TranslationOptions,
    on_retry: Optional[RetryCallback] = None,
    on_usage: UsageCallback = None,
    context_pairs: Optional[list[tuple[str, str]]] = None,
) -> dict[int, str]:
    """Translate a batch of subtitle segments via the selected provider with backoff & humanized errors."""
    if not segments:
        return {}

    prov = (provider or "gemini").strip().lower()
    if prov == "gemini":
        if not api_key.strip():
            raise GeminiServiceError("请先在左侧配置区填写并保存 Gemini API Key。", abort_task=True)
        return await gemini_service.retranslate_subtitles_batch(
            api_key=api_key,
            segments=segments,
            options=options,
            on_retry=on_retry,
            on_usage=on_usage,
            context_pairs=context_pairs,
        )

    async def _run_batch_segments(batch_segs: list[SubtitleSegment]) -> dict[int, str]:
        async def _op() -> dict[int, str]:
            return await _openai_compatible_translate_once(
                provider=prov,
                api_key=api_key,
                base_url=base_url,
                segments=batch_segs,
                options=options,
                on_usage=on_usage,
                context_pairs=context_pairs,
            )

        max_r = 2 if prov == "ollama" else 5
        try:
            return await gemini_service.run_with_backoff(_op, on_retry=on_retry, max_retries=max_r)
        except GeminiServiceError as exc:
            # For local Ollama, if a large batch times out or fails JSON parsing, auto-split in half once/recursively
            if prov == "ollama" and not exc.abort_task and len(batch_segs) > 8:
                mid = len(batch_segs) // 2
                left = await _run_batch_segments(batch_segs[:mid])
                right = await _run_batch_segments(batch_segs[mid:])
                merged = dict(left)
                merged.update(right)
                return merged
            raise

    return await _run_batch_segments(segments)
