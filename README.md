# 🌸 喵音字幕工坊 (NekoSub)

轻量级、本地运行的 **音视频字幕提取与 AI 双语翻译桌面/Web 工具**。  
支持 **本地显卡 Vulkan 加速 `Whisper Large-v3` + Silero VAD 离线听写** 与 **Google Gemini 原生多模态听写** 双引擎，翻译端自由切换 **8 大云端与本地大模型 API**（包括 100% 离线的 Ollama），自带二次元可视化工作台、原视频双语同步预览、软/硬字幕一键封装与批量队列处理。

---

## ✨ 核心特性

### 1. 双听写引擎 + 防漂移防幻觉
- **🎮 本地显卡 `Whisper Large-v3`（默认推荐 · 免费无限次）**
  - 基于 Vulkan 加速版 `whisper.cpp`，无需安装臃肿的 PyTorch / CUDA / ROCm，原生支持 **AMD / NVIDIA / Intel 显卡**及 CPU。
  - 内置 **Silero VAD 人声检测** + 关闭跨窗口上下文（`-mc 0`）+ 后置复读熔断，彻底告别背景音乐导致的 Whisper 复读机幻觉。
  - 界面内支持 `Large-v3 (Q5)`、`Large-v3 (FP16)`、`Large-v3-Turbo` 一键切换与断点续传自动下载（内置 HuggingFace 镜像兜底）。
- **☁️ Google Gemini 原生多模态（免本地模型）**
  - 使用官方最新 Python SDK `google-genai`（`from google import genai`），配合紧凑结构化输出 `{s, e, o, t}` 与最低 Thinking 开销，大幅节省 Token。
- **⚡ 智能长静音裁剪 & 字幕防拖尾**
  - 自动检测并剔除 ≥2 秒无声段再分段映射回原视频毫秒级时间轴，既防长视频时间轴漂移，又可节省 **35%~85% 音频 Token**。
  - 自动钳制超长静音拖尾字幕停留时长，并在导出 `.srt/.vtt` 时按标点智能断行。

### 2. 多平台 AI 翻译引擎（支持 100% 离线）
各平台 API Key、接口地址与默认模型**独立保存**，支持随时切换并用已提取原文一键 **「仅重新翻译（免传音频）」**：

| 翻译平台 | 说明 | 是否需要 API Key |
|---|---|---|
| **Ollama 本地大模型** | `127.0.0.1:11434`，支持 `qwen2.5:14b` / `7b` / `gemma2` / `llama3.1`；**自动拉起服务并在翻完后立即释放显存** | 免 Key（100% 离线） |
| **Google Gemini** | 官方 `google-genai` SDK，高免费额度推荐 `gemini-3.5-flash-lite` | 需要 |
| **DeepSeek 深度求索** | 官方 API，支持 `deepseek-chat` / `deepseek-reasoner`（自动过滤 `<think>`） | 需要 |
| **硅基流动 SiliconFlow** | 国内直连，支持 Qwen2.5 / DeepSeek-V3 等多模型 | 需要 |
| **阿里通义千问 DashScope** | `qwen-plus` / `qwen-turbo` / `qwen-max` | 需要 |
| **OpenAI / ChatGPT** | `gpt-4o-mini` / `gpt-4o` / `gpt-4.1-mini` | 需要 |
| **Groq 极速云** | `llama-3.3-70b-versatile` 等 | 需要 |
| **自定义 OpenAI 兼容接口** | 兼容豆包、Kimi、智谱 GLM、OpenRouter、OneAPI / NewAPI 等任意中转站 | 按接口要求 |

- 支持 **跨批次 3 句只读上下文衔接**，保持长视频人称与语气一致。
- 支持 **自定义术语表 / 背景说明**、**「不翻译（仅提取原文）」** 单语模式。
- 所有报错（额度用尽、余额不足、网络超时、无音轨、显存不足等）均自动翻译为**友好中文自然语言与操作建议**。

### 3. 可视化校对、视频预览与批量导出
- **🎬 原视频画面同步预览**：支持展开原视频并实时叠加双语浮层字幕，点击任意字幕条跳转对应画面，字幕列表独立内部滚动不拉动外层页面。
- **🔍 校对与批量替换**：支持实时搜索、逐条编辑自动保存、以及按译文/原文一键批量查找替换。
- **📦 批量处理队列**：支持多文件拖拽上传、本地文件夹**零拷贝扫描导入**（完成后自动在原视频旁生成同名侧边字幕）、队列暂停/继续与一键重试失败任务。
- **🎞️ 多格式导出 & 视频合成**：
  - 支持 `.SRT` / `.VTT` / `.TXT`（双语译文在上、双语原文在上、仅译文、仅原文），以及一键打包 `.ZIP` / 批量导出到本地文件夹。
  - 支持 **🎬 封装软字幕（`.MKV` 秒级无损）** 与 **🔥 压制硬字幕（`.MP4` 永久烧录）**。
- **🧹 空间管理与个性化**：一键清理已完成任务的临时音视频缓存（完整保留字幕记录）；内置樱花甜心 / 蔚蓝星梦双主题与自定义看板娘立绘（IndexedDB 本地保存）。

---

## 🚀 快速开始（Windows）

### 前置依赖
1. **Python 3.10+**（若直接下载打包好的 Release `.exe` 则无需安装 Python）
2. **FFmpeg**（用于音轨提取、静音分析与视频封装）：
   ```powershell
   winget install Gyan.FFmpeg
   ```
3. *（可选，100% 离线翻译用）* 安装 [Ollama](https://ollama.com/) 并拉取模型：
   ```powershell
   winget install Ollama.Ollama
   ollama pull qwen2.5:14b
   ```

### 方式一：源码一键启动（Web 模式）
双击根目录的 **`start.bat`**（自动创建 `.venv`、安装依赖、启动 FastAPI 并打开浏览器），或手动运行：
```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```
打开浏览器访问 `http://127.0.0.1:8000`。

### 方式二：打包独立桌面版 `.exe`
双击 **`build_exe.bat`**，或运行：
```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean nekosub.spec
```
生成的原生桌面程序位于 `dist\喵音字幕工坊\喵音字幕工坊.exe`（支持 `--browser` 参数切换浏览器模式，支持 `--smoke-test` 启动自检）。

---

## 🧪 运行自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -v tests
```

---

## 📁 项目结构

```text
├── app/
│   ├── main.py                      # FastAPI 入口、防缓存静态资源托管
│   ├── config.py                    # 多平台独立配置与 .env / JSON 持久化
│   ├── models.py                    # Pydantic v2 数据模型
│   ├── api/routes.py                # REST API、SSE 实时推送、视频流与导出接口
│   ├── services/
│   │   ├── whisper_service.py       # 本地 Vulkan Whisper Large-v3 + Silero VAD 服务
│   │   ├── translation_service.py   # 多平台 OpenAI 兼容翻译 + Ollama 自动拉起/释放显存
│   │   ├── gemini_service.py        # 原生 google-genai 多模态听写与纯文本重译
│   │   ├── ffmpeg_service.py        # 抽音轨、静音裁剪打包、软/硬字幕视频封装
│   │   ├── timeline_service.py      # 分段时间轴还原、重叠清洗、防拖尾钳制
│   │   ├── exporter.py              # SRT / VTT / TXT 导出与长句标点断行
│   │   ├── error_translator.py      # 全链路技术报错转自然语言中文诊断
│   │   └── task_manager.py          # 异步任务生命周期、切片缓存、批量队列与 SSE
│   └── static/                      # 二次元单页前端 (HTML / CSS / JS / 看板娘立绘)
├── tests/                           # 31 项单元与集成测试
├── desktop_app.py                   # PyWebView 原生 Windows 桌面壳
├── nekosub.spec                     # PyInstaller 打包配置
├── start.bat / build_exe.bat        # Windows 一键启动 / 打包脚本
└── requirements.txt
```

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
