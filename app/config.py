"""Local configuration & .env / JSON persistence manager."""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

from dotenv import dotenv_values, load_dotenv

from app.models import (
    AsrEngine,
    ConfigPayload,
    ConfigResponse,
    GlossaryPreset,
    GpuLoadMode,
    ProviderPublicInfo,
    TranslationProvider,
    WhisperDevice,
)


def _resolve_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "data").exists() or (exe_dir / ".env").exists():
            return exe_dir
        # Support launching from <repo>\dist\<app_name>\*.exe while sharing <repo>\data
        repo_root = exe_dir.parent.parent
        if (repo_root / "data").exists() or (repo_root / ".env").exists():
            return repo_root
        return exe_dir
    return Path(__file__).resolve().parent.parent


BASE_DIR = _resolve_base_dir()
DATA_DIR = BASE_DIR / "data"
TASKS_DIR = DATA_DIR / "tasks"
SETTINGS_FILE = DATA_DIR / "settings.json"
ENV_FILE = BASE_DIR / ".env"

PRESET_MODELS: list[dict[str, str]] = [
    {"id": "gemini-3.5-flash-lite", "label": "gemini-3.5-flash-lite (高免费额度 · 省流极速推荐)"},
    {"id": "gemini-3.5-flash", "label": "gemini-3.5-flash (均衡高精度推荐)"},
    {"id": "gemini-3.8-flash", "label": "gemini-3.8-flash (新一代 Flash)"},
    {"id": "gemini-4-hydrogen", "label": "gemini-4-hydrogen (Gemini 4 高效多模态)"},
    {"id": "gemini-4-neon", "label": "gemini-4-neon (Gemini 4 深度推理)"},
    {"id": "gemini-4-carbon", "label": "gemini-4-carbon (Gemini 4 旗舰推理)"},
    {"id": "gemini-2.5-pro", "label": "gemini-2.5-pro (旧版兼容 Pro)"},
]

TRANSLATION_PROVIDER_SPECS: dict[str, dict[str, Any]] = {
    "gemini": {
        "label": "Google Gemini (原生接口 · 高免费额度)",
        "needs_api_key": True,
        "default_base_url": "",
        "default_model": "gemini-3.5-flash-lite",
        "preset_models": [m["id"] for m in PRESET_MODELS],
        "env_key": "GEMINI_API_KEY",
    },
    "deepseek": {
        "label": "DeepSeek 深度求索 (官方 API)",
        "needs_api_key": True,
        "default_base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "preset_models": ["deepseek-chat", "deepseek-reasoner"],
        "env_key": "DEEPSEEK_API_KEY",
    },
    "siliconflow": {
        "label": "硅基流动 SiliconFlow (国内直连 · 多模型)",
        "needs_api_key": True,
        "default_base_url": "https://api.siliconflow.cn/v1",
        "default_model": "Qwen/Qwen2.5-72B-Instruct",
        "preset_models": [
            "Qwen/Qwen2.5-72B-Instruct",
            "deepseek-ai/DeepSeek-V3",
            "Qwen/Qwen2.5-32B-Instruct",
            "Qwen/Qwen2.5-7B-Instruct",
        ],
        "env_key": "SILICONFLOW_API_KEY",
    },
    "dashscope": {
        "label": "阿里通义千问 (百炼 DashScope)",
        "needs_api_key": True,
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "preset_models": ["qwen-plus", "qwen-turbo", "qwen-max"],
        "env_key": "DASHSCOPE_API_KEY",
    },
    "openai": {
        "label": "OpenAI / ChatGPT",
        "needs_api_key": True,
        "default_base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "preset_models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
        "env_key": "OPENAI_API_KEY",
    },
    "groq": {
        "label": "Groq 极速云",
        "needs_api_key": True,
        "default_base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "preset_models": ["llama-3.3-70b-versatile", "qwen-qwq-32b", "gemma2-9b-it"],
        "env_key": "GROQ_API_KEY",
    },
    "ollama": {
        "label": "Ollama 本地大模型 (免 Key · 100% 离线)",
        "needs_api_key": False,
        "default_base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:7b",
        "preset_models": ["qwen2.5:7b", "qwen2.5:14b", "gemma2:9b", "llama3.1:8b"],
        "env_key": "",
    },
    "openai_compatible": {
        "label": "自定义 OpenAI 兼容 API / 中转站 (豆包/Kimi/智谱/NewAPI)",
        "needs_api_key": False,
        "default_base_url": "",
        "default_model": "",
        "preset_models": [],
        "env_key": "CUSTOM_OPENAI_API_KEY",
    },
}

BUILTIN_GLOSSARY_PRESETS: list[dict[str, str]] = [
    {
        "id": "builtin_tech_ai",
        "name": "🤖 AI / 编程技术课程",
        "content": (
            "本视频为计算机与 AI 技术课程；LLM、Agent、Transformer、API、Token、Git、Docker、GPU、Prompt 等术语保留英文或规范译法；"
            "Attention -> 注意力机制；RAG -> 检索增强生成；Fine-tuning -> 微调。"
        ),
    },
    {
        "id": "builtin_anime_game",
        "name": "🎮 二次元 / 游戏实况",
        "content": (
            "本视频为二次元动漫或游戏实况；译文风格轻松自然、贴近玩家与二次元社区习惯，"
            "保留常见游戏术语（Buff、Debuff、Boss、DPS、CD、抽卡、立绘、声优），避免生硬书面语。"
        ),
    },
    {
        "id": "builtin_movie_vlog",
        "name": "🎬 影视剧 / 生活 Vlog",
        "content": (
            "本视频为生活 Vlog 或影视对话；字幕力求简短口语化、自然顺口，注意保持上下文人物称呼与语气一致，避免直译腔。"
        ),
    },
    {
        "id": "builtin_finance_talk",
        "name": "📊 财经 / 访谈播客",
        "content": (
            "本视频为商业财经或深度访谈播客；表达专业准确，保留公司及产品原名；"
            "Fed -> 美联储；CPI -> 消费者物价指数；IPO -> 首次公开募股；ROI -> 投资回报率。"
        ),
    },
]


def mask_api_key(key: str) -> str:
    """Return a safely masked representation of an API key."""
    clean = (key or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "*" * len(clean)
    return f"{clean[:4]}...{clean[-4:]}"


def _read_env_file(env_path: Path) -> dict[str, str]:
    if not env_path.exists():
        return {}
    raw = dotenv_values(env_path)
    return {k: str(v) for k, v in raw.items() if k and v is not None}


def _write_env_key(env_path: Path, key: str, value: str) -> None:
    """Update or insert a single key in a .env file while preserving other entries."""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    updated = False
    new_lines: list[str] = []
    prefix = f"{key}="
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(prefix) or stripped.startswith(f"export {prefix}"):
            if not updated:
                new_lines.append(f"{key}={value}")
                updated = True
        else:
            new_lines.append(line)

    if not updated:
        new_lines.append(f"{key}={value}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


class SettingsManager:
    """Manages local user configuration persisted in data/settings.json and .env."""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        env_file: Optional[Path] = None,
    ) -> None:
        self.data_dir = data_dir or DATA_DIR
        self.tasks_dir = self.data_dir / "tasks"
        self.settings_file = self.data_dir / "settings.json"
        self.env_file = env_file or ENV_FILE
        self.ensure_dirs()
        if self.env_file.exists():
            load_dotenv(self.env_file, override=False)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)

    def _read_json(self) -> dict[str, Any]:
        if not self.settings_file.exists():
            return {}
        try:
            data = json.loads(self.settings_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_json(self, data: dict[str, Any]) -> None:
        self.ensure_dirs()
        self.settings_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_api_key(self, provider: str = "gemini") -> str:
        prov = (provider or "gemini").strip().lower()
        saved = self._read_json()
        providers_map = saved.get("providers") if isinstance(saved.get("providers"), dict) else {}
        prov_entry = providers_map.get(prov) if isinstance(providers_map.get(prov), dict) else {}

        key = str(prov_entry.get("api_key") or "").strip()
        if key:
            return key

        if prov == "gemini":
            legacy_key = str(saved.get("api_key") or "").strip()
            if legacy_key:
                return legacy_key

        spec = TRANSLATION_PROVIDER_SPECS.get(prov, {})
        env_key = str(spec.get("env_key") or "")
        if env_key:
            env_vals = _read_env_file(self.env_file)
            key = str(env_vals.get(env_key) or "").strip()
            if key:
                return key
            return str(os.environ.get(env_key) or "").strip()
        return ""

    def get_provider_base_url(self, provider: str) -> str:
        prov = (provider or "gemini").strip().lower()
        saved = self._read_json()
        providers_map = saved.get("providers") if isinstance(saved.get("providers"), dict) else {}
        prov_entry = providers_map.get(prov) if isinstance(providers_map.get(prov), dict) else {}
        spec = TRANSLATION_PROVIDER_SPECS.get(prov, {})
        custom_url = str(prov_entry.get("base_url") or "").strip()
        return custom_url or str(spec.get("default_base_url") or "")

    def _default_asr_engine(self, saved: dict[str, Any]) -> AsrEngine:
        raw_engine = str(saved.get("asr_engine") or "").strip()
        if raw_engine in ("local_whisper", "gemini_audio"):
            return raw_engine  # type: ignore[return-value]
        if (self.data_dir / "whisper" / "bin" / "whisper-cli.exe").is_file():
            return "local_whisper"
        return "gemini_audio"

    def get_config(self) -> ConfigResponse:
        saved = self._read_json()
        env_vals = _read_env_file(self.env_file)

        asr_engine = self._default_asr_engine(saved)
        whisper_model = str(saved.get("whisper_model") or "large-v3-q5_0").strip() or "large-v3-q5_0"
        whisper_language = str(saved.get("whisper_language") or "auto").strip() or "auto"
        raw_dev = str(saved.get("whisper_device") or "gpu").strip().lower()
        whisper_device: WhisperDevice = "cpu" if raw_dev == "cpu" else "gpu"
        raw_load = str(saved.get("gpu_load_mode") or "performance").strip().lower()
        gpu_load_mode: GpuLoadMode = (
            raw_load if raw_load in ("performance", "balanced", "quiet") else "performance"  # type: ignore[assignment]
        )

        raw_prov = str(saved.get("translation_provider") or "gemini").strip().lower()
        translation_provider: TranslationProvider = (
            raw_prov if raw_prov in TRANSLATION_PROVIDER_SPECS else "gemini"  # type: ignore[assignment]
        )

        providers_map = saved.get("providers") if isinstance(saved.get("providers"), dict) else {}
        providers_status: dict[str, ProviderPublicInfo] = {}
        for pid, spec in TRANSLATION_PROVIDER_SPECS.items():
            p_entry = providers_map.get(pid) if isinstance(providers_map.get(pid), dict) else {}
            p_key = self.get_api_key(pid)
            p_base = str(p_entry.get("base_url") or "").strip() or str(spec.get("default_base_url") or "")
            p_model = str(p_entry.get("model") or "").strip() or str(spec.get("default_model") or "")
            if pid == "gemini" and not str(p_entry.get("model") or "").strip():
                p_model = (
                    str(saved.get("default_model") or "").strip()
                    or str(env_vals.get("DEFAULT_MODEL") or "").strip()
                    or p_model
                )
            providers_status[pid] = ProviderPublicInfo(
                id=pid,
                label=str(spec["label"]),
                has_api_key=bool(p_key),
                masked_api_key=mask_api_key(p_key),
                needs_api_key=bool(spec.get("needs_api_key", True)),
                base_url=p_base,
                default_base_url=str(spec.get("default_base_url") or ""),
                model=p_model,
                preset_models=list(spec.get("preset_models") or []),
            )

        active_info = providers_status[translation_provider]
        active_key = self.get_api_key(translation_provider)
        default_model = (
            str(saved.get("default_model") or "").strip()
            or active_info.model
            or str(env_vals.get("DEFAULT_MODEL") or "").strip()
            or "gemini-3.5-flash"
        )
        translation_base_url = (
            str(saved.get("translation_base_url") or "").strip()
            or active_info.base_url
        )

        target_language = str(saved.get("target_language") or "简体中文").strip() or "简体中文"
        translation_style = str(saved.get("translation_style") or "口语自然").strip() or "口语自然"
        glossary_notes = str(saved.get("glossary_notes") or "")
        try:
            concurrency = int(saved.get("concurrency", 1))
        except (TypeError, ValueError):
            concurrency = 1
        concurrency = max(1, min(3, concurrency))
        smart_silence_trim = bool(saved.get("smart_silence_trim", True))
        auto_cleanup_cache = bool(saved.get("auto_cleanup_cache", False))

        return ConfigResponse(
            has_api_key=bool(active_key) or not active_info.needs_api_key,
            masked_api_key=mask_api_key(active_key),
            asr_engine=asr_engine,
            whisper_model=whisper_model,
            whisper_language=whisper_language,
            whisper_device=whisper_device,
            gpu_load_mode=gpu_load_mode,
            translation_provider=translation_provider,
            translation_base_url=translation_base_url,
            default_model=default_model,
            target_language=target_language,
            translation_style=translation_style,
            glossary_notes=glossary_notes,
            concurrency=concurrency,
            smart_silence_trim=smart_silence_trim,
            auto_cleanup_cache=auto_cleanup_cache,
            providers_status=providers_status,
        )

    def update_config(self, payload: ConfigPayload) -> ConfigResponse:
        saved = self._read_json()
        providers_map = saved.get("providers") if isinstance(saved.get("providers"), dict) else {}
        prov = (
            payload.translation_provider
            if payload.translation_provider in TRANSLATION_PROVIDER_SPECS
            else "gemini"
        )
        spec = TRANSLATION_PROVIDER_SPECS[prov]
        prov_entry = dict(providers_map.get(prov)) if isinstance(providers_map.get(prov), dict) else {}
        env_key = str(spec.get("env_key") or "")

        if payload.clear_api_key:
            prov_entry["api_key"] = ""
            if prov == "gemini":
                saved["api_key"] = ""
            if env_key:
                _write_env_key(self.env_file, env_key, "")
                os.environ.pop(env_key, None)
        elif payload.api_key is not None and payload.api_key.strip():
            clean_key = payload.api_key.strip()
            prov_entry["api_key"] = clean_key
            if prov == "gemini":
                saved["api_key"] = clean_key
            if env_key:
                _write_env_key(self.env_file, env_key, clean_key)
                os.environ[env_key] = clean_key

        clean_model = payload.default_model.strip() or str(spec.get("default_model") or "gemini-3.5-flash")
        clean_base_url = payload.translation_base_url.strip() or str(spec.get("default_base_url") or "")
        prov_entry["model"] = clean_model
        prov_entry["base_url"] = clean_base_url
        providers_map[prov] = prov_entry
        saved["providers"] = providers_map

        if payload.asr_engine in ("local_whisper", "gemini_audio"):
            saved["asr_engine"] = payload.asr_engine
        saved["whisper_model"] = payload.whisper_model.strip() or "large-v3-q5_0"
        saved["whisper_language"] = payload.whisper_language.strip() or "auto"
        saved["whisper_device"] = "cpu" if payload.whisper_device == "cpu" else "gpu"
        saved["gpu_load_mode"] = (
            payload.gpu_load_mode
            if payload.gpu_load_mode in ("performance", "balanced", "quiet")
            else "performance"
        )
        saved["translation_provider"] = prov
        saved["translation_base_url"] = clean_base_url
        saved["default_model"] = clean_model
        saved["target_language"] = payload.target_language.strip() or "简体中文"
        saved["translation_style"] = payload.translation_style.strip() or "口语自然"
        saved["glossary_notes"] = payload.glossary_notes or ""
        saved["concurrency"] = max(1, min(3, int(payload.concurrency)))
        saved["smart_silence_trim"] = bool(payload.smart_silence_trim)
        saved["auto_cleanup_cache"] = bool(payload.auto_cleanup_cache)

        if prov == "gemini":
            _write_env_key(self.env_file, "DEFAULT_MODEL", clean_model)
        self._write_json(saved)
        return self.get_config()

    def get_last_export_dir(self) -> str:
        saved = self._read_json()
        return str(saved.get("last_export_dir") or "").strip()

    def set_last_export_dir(self, path_str: str) -> None:
        clean = (path_str or "").strip()
        if not clean:
            return
        saved = self._read_json()
        saved["last_export_dir"] = clean
        self._write_json(saved)

    def list_glossary_presets(self) -> list[GlossaryPreset]:
        saved = self._read_json()
        raw_custom = saved.get("glossary_presets")
        custom_list: list[GlossaryPreset] = []
        if isinstance(raw_custom, list):
            for entry in raw_custom:
                if not isinstance(entry, dict):
                    continue
                pid = str(entry.get("id") or "").strip()
                name = str(entry.get("name") or "").strip()
                content = str(entry.get("content") or "")
                if pid and name:
                    custom_list.append(
                        GlossaryPreset(id=pid, name=name, content=content, builtin=False)
                    )
        builtins = [
            GlossaryPreset(
                id=item["id"],
                name=item["name"],
                content=item["content"],
                builtin=True,
            )
            for item in BUILTIN_GLOSSARY_PRESETS
        ]
        return [*custom_list, *builtins]

    def save_glossary_preset(
        self,
        name: str,
        content: str,
        preset_id: Optional[str] = None,
    ) -> list[GlossaryPreset]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("请输入预设名称")
        saved = self._read_json()
        raw_custom = saved.get("glossary_presets")
        entries: list[dict[str, str]] = (
            [dict(e) for e in raw_custom if isinstance(e, dict)]
            if isinstance(raw_custom, list)
            else []
        )

        updated = False
        if preset_id and not preset_id.startswith("builtin_"):
            for e in entries:
                if e.get("id") == preset_id:
                    e["name"] = clean_name
                    e["content"] = content
                    updated = True
                    break
        if not updated:
            # Update by matching name if custom preset with same name exists
            for e in entries:
                if e.get("name") == clean_name:
                    e["content"] = content
                    updated = True
                    break
        if not updated:
            entries.insert(
                0,
                {
                    "id": f"custom_{uuid.uuid4().hex[:8]}",
                    "name": clean_name,
                    "content": content,
                },
            )

        saved["glossary_presets"] = entries
        self._write_json(saved)
        return self.list_glossary_presets()

    def delete_glossary_preset(self, preset_id: str) -> list[GlossaryPreset]:
        if not preset_id or preset_id.startswith("builtin_"):
            raise ValueError("内置预设不可删除")
        saved = self._read_json()
        raw_custom = saved.get("glossary_presets")
        entries: list[dict[str, str]] = (
            [dict(e) for e in raw_custom if isinstance(e, dict) and e.get("id") != preset_id]
            if isinstance(raw_custom, list)
            else []
        )
        saved["glossary_presets"] = entries
        self._write_json(saved)
        return self.list_glossary_presets()
