"""Translate raw Gemini API, FFmpeg, network, and file errors into natural Chinese."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Optional

import httpx
from google.genai import errors as genai_errors
from pydantic import ValidationError

_RETRY_DELAY_SEC_RE = re.compile(r"['\"]?retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s['\"]", re.IGNORECASE)
_RETRY_HMS_RE = re.compile(
    r"retry\s+(?:in|after)\s+(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s",
    re.IGNORECASE,
)
_QUOTA_VALUE_RE = re.compile(r"(?:quotaValue['\"]?\s*:\s*['\"](\d+)['\"]|limit:\s*(\d+))", re.IGNORECASE)
_MODEL_IN_ERR_RE = re.compile(
    r"(?:['\"]model['\"]\s*:\s*['\"]([^'\"]+)['\"]|models/([a-zA-Z0-9._-]+)|model:\s*([a-zA-Z0-9._-]+))",
    re.IGNORECASE,
)
_HTTP_CODE_RE = re.compile(r"\b(400|401|402|403|404|429|500|502|503|504)\b")

_RAW_TECHNICAL_MARKERS = (
    "resource_exhausted",
    "{'error':",
    '{"error":',
    "quotametric",
    "quotafailure",
    "clienterror",
    "servererror",
    "apierror",
    "traceback",
    "unavailable",
    "not_found",
    "invalid_argument",
    "permission_denied",
    "unauthenticated",
    "winerror",
    "connecterror",
    "connecttimeout",
    "readtimeout",
    "timed out",
    "does not contain any stream",
    "invalid data found",
    "insufficient_quota",
    "insufficient balance",
    "authentication_error",
    "invalid_api_key",
)


@dataclass
class ErrorDiagnosis:
    """Structured diagnosis for retry logic and natural-language display."""

    retryable: bool
    retry_delay_s: Optional[float]
    abort_task: bool
    user_message: str
    retry_message: str = ""
    max_retries_override: Optional[int] = None


def format_duration_cn(seconds: float) -> str:
    """Format seconds into natural Chinese duration text."""
    sec = max(1, int(round(seconds)))
    hours, rem = divmod(sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        if minutes > 0:
            return f"约 {hours} 小时 {minutes} 分钟"
        return f"约 {hours} 小时"
    if minutes > 0:
        if secs > 0 and minutes < 10:
            return f"约 {minutes} 分 {secs} 秒"
        return f"约 {minutes} 分钟"
    return f"约 {secs} 秒"


def _extract_wait_seconds(text: str) -> Optional[float]:
    m = _RETRY_DELAY_SEC_RE.search(text or "")
    if m:
        try:
            return max(1.0, float(m.group(1)))
        except ValueError:
            pass

    hm = _RETRY_HMS_RE.search(text or "")
    if hm:
        try:
            h = int(hm.group(1) or 0)
            mins = int(hm.group(2) or 0)
            s = float(hm.group(3) or 0.0)
            total = h * 3600 + mins * 60 + s
            if total > 0:
                return total
        except ValueError:
            pass
    return None


def _extract_quota_limit(text: str) -> Optional[int]:
    m = _QUOTA_VALUE_RE.search(text or "")
    if not m:
        return None
    raw = m.group(1) or m.group(2)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _extract_model_name(text: str) -> Optional[str]:
    m = _MODEL_IN_ERR_RE.search(text or "")
    if not m:
        return None
    name = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    if name.startswith("models/"):
        name = name[len("models/") :]
    return name or None


def diagnose_error(exc: Exception | str) -> ErrorDiagnosis:
    """Convert any exception or raw error string into natural Chinese + retry guidance."""
    raw = exc if isinstance(exc, str) else str(exc)
    low = (raw or "").lower()

    code: Optional[int] = None
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
    if code is None:
        cm = _HTTP_CODE_RE.search(raw or "")
        if cm:
            code = int(cm.group(1))

    # 1. JSON validation / truncated structured output
    if isinstance(exc, ValidationError) or "validation error" in low or "jsondecodeerror" in low or "eof while parsing" in low:
        return ErrorDiagnosis(
            retryable=True,
            retry_delay_s=2.0,
            abort_task=False,
            max_retries_override=2,
            retry_message="AI 返回的字幕数据结构偶发不完整，正在自动重新生成该片段...",
            user_message="该音频片段 AI 返回的字幕格式不完整，已保留其他已完成片段，点击「仅重试失败切片」即可重新识别该段。",
        )

    # 2. Network / proxy / socket reset / timeout
    if "11434" in low and ("connect" in low or "refused" in low or "10061" in low):
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="无法连接本地 Ollama 服务（127.0.0.1:11434）。请先启动 Ollama 软件并确认已下载对应本地翻译模型，或切换为其他在线翻译 API。",
        )

    if isinstance(exc, httpx.ReadTimeout) or "readtimeout" in low:
        return ErrorDiagnosis(
            retryable=True,
            retry_delay_s=3.0,
            abort_task=False,
            retry_message="等待 AI 模型生成译文超时（单批文本较长或模型首次加载较慢），正在自动重试...",
            user_message="等待 AI 模型生成译文超时。如果是本地 Ollama 模型，建议切换为更轻快的 qwen2.5:7b 或稍后点击「仅重新翻译」继续。",
        )

    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException, TimeoutError, ConnectionError)) or any(
        k in low
        for k in (
            "winerror 10054",
            "winerror 10060",
            "winerror 10061",
            "connection reset",
            "connecterror",
            "connecttimeout",
            "readtimeout",
            "ssl",
            "proxyerror",
            "timed out",
            "server disconnected",
            "getaddrinfo failed",
        )
    ):
        return ErrorDiagnosis(
            retryable=True,
            retry_delay_s=3.0,
            abort_task=False,
            retry_message="连接 AI 服务器时网络出现波动，正在自动重连...",
            user_message="连接 AI 服务器超时或网络中断。请检查网络连接（如访问海外 API 请确认代理节点畅通），随后点击「仅重试失败切片」即可继续。",
        )

    # 2.5 402 Insufficient Balance (DeepSeek / SiliconFlow / OpenAI paid quota empty)
    if code == 402 or "insufficient balance" in low or "insufficient_balance" in low or (
        "insufficient_quota" in low and "billing" in low
    ):
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="当前翻译 API 账号余额不足或套餐额度已用完。请前往对应平台充值，或在左侧将「翻译 API 平台」切换为其他可用接口（如 Gemini / 硅基流动 / Ollama）后重试。",
        )

    # 3. 429 Quota & Rate Limits (Daily vs Zero-Tier vs Per-Minute)
    if code == 429 or "resource_exhausted" in low or "quota exceeded" in low or "rate limit" in low:
        wait_s = _extract_wait_seconds(raw)
        limit_val = _extract_quota_limit(raw)
        model_name = _extract_model_name(raw)
        model_label = f"（{model_name}）" if model_name else ""

        if limit_val == 0 or "limit: 0" in low:
            return ErrorDiagnosis(
                retryable=False,
                retry_delay_s=None,
                abort_task=True,
                user_message=(
                    f"当前免费账号暂不支持调用该模型{model_label}（免费配额为 0）。"
                    "请在左侧将模型切换为免费可用模型（推荐 gemini-3.5-flash-lite 或 gemini-3.5-flash），"
                    "再点击「仅重试失败切片」即可。"
                ),
            )

        is_daily = (
            "perday" in low
            or "per day" in low
            or "requests per day" in low
            or (wait_s is not None and wait_s >= 300.0)
        )
        if is_daily:
            limit_text = f"（每日 {limit_val} 次）" if limit_val else ""
            wait_text = f"，预计 {format_duration_cn(wait_s)}后自动恢复" if wait_s else ""
            return ErrorDiagnosis(
                retryable=False,
                retry_delay_s=None,
                abort_task=True,
                user_message=(
                    f"当前模型{model_label}今日的免费调用次数上限{limit_text}已用完{wait_text}。"
                    "无需重新上传视频：请直接在左侧把模型切换为其他可用模型（推荐免费额度更高的 gemini-3.5-flash-lite），"
                    "然后点击「仅重试失败切片」就能立即接着处理剩余片段！"
                ),
            )

        # Short-term RPM / TPM rate limit
        hint = min(90.0, wait_s) if wait_s else None
        is_tpm = "token" in low and ("perminute" in low or "per minute" in low)
        if is_tpm:
            return ErrorDiagnosis(
                retryable=True,
                retry_delay_s=hint or 15.0,
                abort_task=False,
                retry_message="当前每分钟处理的音频用量达到免费上限，正在自动休息片刻后继续...",
                user_message="短时间内处理的音频量触发了每分钟免费限额，已保存完成的进度。建议保持「1 并发」，稍等 1 分钟后点击「仅重试失败切片」继续。",
            )
        return ErrorDiagnosis(
            retryable=True,
            retry_delay_s=hint,
            abort_task=False,
            retry_message="请求速度稍快触发了限流保护，正在自动等待片刻后继续...",
            user_message="短时间内请求过于频繁，已保存当前完成的进度。请稍等 1~2 分钟后点击「仅重试失败切片」继续处理。",
        )

    # 4. 401 / 403 API Key, Permission & Region Errors
    if code in (401, 403) or "unauthenticated" in low or "api_key_invalid" in low or "permission_denied" in low:
        if "user location is not supported" in low or ("location" in low and "not supported" in low):
            return ErrorDiagnosis(
                retryable=False,
                retry_delay_s=None,
                abort_task=True,
                user_message="当前网络所在地区暂不支持直接访问 Gemini API。请将代理节点切换至支持的地区（如美国、新加坡、日本等）后再试。",
            )
        if (
            code == 401
            or "api_key" in low
            or "api key not valid" in low
            or "invalid_api_key" in low
            or "incorrect api key" in low
            or "authentication" in low
            or "unauthenticated" in low
        ):
            return ErrorDiagnosis(
                retryable=False,
                retry_delay_s=None,
                abort_task=True,
                user_message="当前所选平台的 API 密钥无效或填写有误。请检查左侧 API Key 是否与所选平台匹配（前后不要有多余空格），点击「保存配置」后再试。",
            )
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="当前 API 密钥没有访问该模型的权限，建议在左侧切换为推荐模型（如 gemini-3.5-flash-lite）或检查账号权限。",
        )

    # 5. 404 Model Not Found / Deprecated
    if code == 404 or "not_found" in low or "is not found for api version" in low:
        model_name = _extract_model_name(raw)
        model_label = f"（{model_name}）" if model_name else ""
        if "no longer available" in low or "new users" in low:
            return ErrorDiagnosis(
                retryable=False,
                retry_delay_s=None,
                abort_task=True,
                user_message=f"所选的旧版模型{model_label}已对当前账号停用。请在左侧切换为新版模型（推荐 gemini-3.5-flash-lite 或 gemini-3.5-flash）后重试。",
            )
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message=f"找不到所选的 AI 模型{model_label}，可能是名称输入有误或已下线。请在左侧重新选择模型，或点击「从 API 刷新列表」。",
        )

    # 6. 500 / 502 / 503 / 504 Server Busy / Maintenance
    if code in (500, 502, 503, 504) or "unavailable" in low or "high demand" in low or "overloaded" in low:
        return ErrorDiagnosis(
            retryable=True,
            retry_delay_s=5.0,
            abort_task=False,
            retry_message="Google AI 服务器当前使用人数较多，正在自动排队重试...",
            user_message="Google AI 服务器当前访问高峰暂时繁忙，已为你保留完成的片段。可稍等片刻，或切换至更轻快的 gemini-3.5-flash-lite 模型后点击「仅重试失败切片」。",
        )

    # 7. 400 Invalid Argument / Context Length
    if code == 400 or "invalid_argument" in low:
        if "token" in low and ("exceed" in low or "maximum" in low or "limit" in low):
            return ErrorDiagnosis(
                retryable=False,
                retry_delay_s=None,
                abort_task=False,
                user_message="单段音频或提示文本超出了模型单次处理上限，请尝试精简自定义术语表内容后重试。",
            )
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=False,
            user_message="AI 模型无法识别本次请求参数，建议在左侧切换为推荐模型（如 gemini-3.5-flash-lite）后再试。",
        )

    # 8. Local Whisper GPU & FFmpeg & File Errors
    if "out of device memory" in low or "vk::outofdevicememoryerror" in low or "failed to allocate" in low:
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="显卡可用显存暂时不足以加载当前 Whisper 模型。建议关闭大型游戏或切换为「Large-v3 Q5 量化版」后再试。",
        )
    if "does not contain any stream" in low or "output file does not contain" in low:
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="该视频文件中没有检测到音轨（无声音通道），无法提取语音字幕。",
        )
    if "invalid data found when processing input" in low or "moov atom not found" in low:
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="该音视频文件可能已损坏或尚未下载完整，无法正常读取音轨。",
        )
    if "no space left on device" in low:
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="电脑磁盘剩余空间不足，请清理磁盘空间后再试。",
        )
    if isinstance(exc, PermissionError) or "permission denied" in low:
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=True,
            user_message="本地文件读写被拒绝，请确认目标视频或字幕文件未被播放器或其他软件占用。",
        )

    # 9. Clean already-Chinese messages or strip raw English dicts
    cleaned = (raw or "").strip()
    for prefix in ("处理失败：", "重新翻译失败：", "FFmpeg 音频提取失败："):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()

    if not cleaned:
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=False,
            user_message="处理过程中遇到未知异常，请点击「仅重试失败切片」或稍后再试。",
        )

    # If message is already clean Chinese without raw dict/technical markers, keep it
    if any("\u4e00" <= ch <= "\u9fff" for ch in cleaned) and not any(
        m in cleaned.lower() for m in _RAW_TECHNICAL_MARKERS
    ):
        return ErrorDiagnosis(
            retryable=False,
            retry_delay_s=None,
            abort_task=False,
            user_message=cleaned,
        )

    return ErrorDiagnosis(
        retryable=False,
        retry_delay_s=None,
        abort_task=False,
        user_message="AI 服务暂时返回了异常响应，已为你保留已完成的进度，请稍后点击「仅重试失败切片」或切换其他模型再试。",
    )


def humanize_error_text(raw: Optional[str]) -> Optional[str]:
    """Convert an arbitrary stored or caught error string into clean natural Chinese."""
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    low = stripped.lower()
    if any(m in low for m in _RAW_TECHNICAL_MARKERS) or not any(
        "\u4e00" <= ch <= "\u9fff" for ch in stripped
    ):
        return diagnose_error(stripped).user_message
    return stripped
