(() => {
  "use strict";

  const state = {
    config: null,
    whisperStatus: null,
    whisperPollTimer: null,
    glossaryPresets: [],
    models: [],
    pendingFiles: [],
    scannedFiles: [],
    queueStatus: null,
    queuePollTimer: null,
    queuePollInFlight: false,
    batchRoutesSupported: true,
    selectedExportTaskIds: new Set(),
    lastTasksList: [],
    lastHistorySig: "",
    lastChunksSig: "",
    lastSubtitlesRenderKey: "",
    lastSubtitlesContentHash: "",
    subtitleRowRefs: new Map(),
    defaultExportDir: "D:\\AG\\exports",
    lastExportedDir: "",
    currentTaskId: null,
    currentTask: null,
    audioLoadedTaskId: null,
    videoLoadedTaskId: null,
    currentTaskHasVideo: false,
    videoPreviewOpen: false,
    lastVideoExportDir: "",
    eventSource: null,
    activeCueIndex: null,
    saveTimers: new Map(),
    searchQuery: "",
  };

  const el = (id) => document.getElementById(id);

  const POKE_LINES = [
    "喵呜~ 别戳猫耳朵啦，痒痒喵 (*/ω＼*)",
    "今天也要元气满满地做字幕哟！🌸",
    "点右上角可以在【🌸 樱花甜心】和【💎 蔚蓝星梦】之间切换主题喵~ ✨",
    "点击任意字幕的时间戳，就能直接跳过去试听啦 🎧",
  ];
  let pokeIndex = 0;
  const DEFAULT_MASCOT_URL = "/static/img/mascot.png?v=2";
  let customMascotObjectUrl = null;

  function openMascotDb() {
    return new Promise((resolve, reject) => {
      if (!window.indexedDB) {
        reject(new Error("IndexedDB unavailable"));
        return;
      }
      const req = indexedDB.open("nekosub_ui_db", 1);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains("assets")) {
          db.createObjectStore("assets");
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function idbGetCustomMascot() {
    try {
      const db = await openMascotDb();
      return await new Promise((resolve, reject) => {
        const tx = db.transaction("assets", "readonly");
        const req = tx.objectStore("assets").get("custom_mascot");
        req.onsuccess = () => resolve(req.result || null);
        req.onerror = () => reject(req.error);
      });
    } catch (_) {
      return null;
    }
  }

  async function idbSetCustomMascot(blob) {
    const db = await openMascotDb();
    return await new Promise((resolve, reject) => {
      const tx = db.transaction("assets", "readwrite");
      tx.objectStore("assets").put(blob, "custom_mascot");
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  }

  async function idbDeleteCustomMascot() {
    try {
      const db = await openMascotDb();
      await new Promise((resolve, reject) => {
        const tx = db.transaction("assets", "readwrite");
        tx.objectStore("assets").delete("custom_mascot");
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
    } catch (_) {}
  }

  function applyMascotUrl(url, isCustom) {
    if (customMascotObjectUrl && customMascotObjectUrl !== url) {
      URL.revokeObjectURL(customMascotObjectUrl);
      customMascotObjectUrl = null;
    }
    if (isCustom) {
      customMascotObjectUrl = url;
    }
    const avatar = el("mascotAvatar");
    const mini = el("brandMiniAvatar");
    if (avatar) avatar.src = url;
    if (mini) mini.src = url;
    const resetBtn = el("resetMascotBtn");
    if (resetBtn) resetBtn.classList.toggle("hidden", !isCustom);
  }

  async function loadCustomMascot() {
    const blob = await idbGetCustomMascot();
    if (blob) {
      applyMascotUrl(URL.createObjectURL(blob), true);
    } else {
      applyMascotUrl(DEFAULT_MASCOT_URL, false);
    }
  }

  function applyTheme(theme) {
    const t = theme === "sora" ? "sora" : "sakura";
    if (t === "sora") {
      document.documentElement.dataset.theme = "sora";
    } else {
      delete document.documentElement.dataset.theme;
    }
    const btn = el("themeToggleBtn");
    if (btn) {
      btn.textContent = t === "sora" ? "💎 蔚蓝星梦" : "🌸 樱花甜心";
    }
    try {
      localStorage.setItem("nekosub_theme", t);
    } catch (_) {}
  }

  function initTheme() {
    let saved = "sakura";
    try {
      saved = localStorage.getItem("nekosub_theme") || "sakura";
    } catch (_) {}
    applyTheme(saved);
  }

  function toggleTheme() {
    const isSora = document.documentElement.dataset.theme === "sora";
    const next = isSora ? "sakura" : "sora";
    applyTheme(next);
    setMascotSpeech(
      next === "sora"
        ? "✨ 切换成【💎 蔚蓝星梦】配色啦，清爽又治愈喵~"
        : "🌸 换回【🌸 樱花甜心】配色啦，甜甜的元气满满~"
    );
  }

  function setMascotSpeech(text) {
    const box = el("mascotSpeech");
    if (box && text) box.textContent = text;
  }

  function updateMascotForTask(task) {
    if (!task) return;
    const count = (task.subtitles || []).length;
    if ((task.stage === "failed" || task.stage === "partial_failed") && task.error) {
      if (task.error.includes("每日免费调用次数") || task.error.includes("额度")) {
        setMascotSpeech("💡 这个模型今天的免费次数用完啦~ 可以在左侧切换成 flash-lite，再点「仅重试失败切片」接着跑喵！");
        return;
      }
      if (task.error.includes("网络") || task.error.includes("超时")) {
        setMascotSpeech("🌐 刚才网络打了个盹~ 检查下网络或代理，点「仅重试失败切片」就能继续啦！");
        return;
      }
    }
    const map = {
      queued: "⏳ 任务已经乖乖排进队列啦，马上就轮到它喵~",
      downloading_model: "📥 正在首次下载本地 Whisper Large-v3 模型，支持断点续传哟~",
      extracting_audio: "🎧 本喵正在帮忙把音轨抽出来并压缩瘦身中...",
      detecting_silence: "✂️ 正在智能剔除长静音段，既防幻觉又帮主人省下大把 Token 哟~",
      transcribing:
        task.options && task.options.asr_engine === "local_whisper"
          ? `🎮 你的显卡正在火力全开跑 Whisper Large-v3 听写中（${Math.round(task.progress_pct || 0)}%）♪`
          : `🔮 Gemini 正在努力听写与翻译中（${Math.round(task.progress_pct || 0)}%）♪`,
      translating: `🌐 原文时间轴已搞定！正在调用翻译 API 批量出双语译文中（${Math.round(task.progress_pct || 0)}%）✨`,
      retranslating: "✨ 正在免传音频纯文本重译中，马上变出新译文~",
      merging: "🧩 马上就要把各段精准还原回原视频时间轴啦！",
      completed: `🎉 搞定啦！一共整理出 ${count} 条字幕，点击时间戳就能试听哟 ♪`,
      partial_failed: "💡 已提取的进度都安全存好啦，随时可切换翻译 API 点「仅重新翻译」或「仅重试失败切片」接着跑！",
      failed: "💡 这次处理停下来了，我已经把原因翻译成白话写在下方提示框里啦~",
    };
    if (map[task.stage]) {
      setMascotSpeech(map[task.stage]);
    }
  }

  function showToast(message, type = "info") {
    const container = el("toastContainer");
    const node = document.createElement("div");
    node.className = `toast ${type}`;
    node.textContent = message;
    container.appendChild(node);
    setTimeout(() => {
      node.remove();
    }, 3600);
  }

  function formatMs(ms) {
    const clamped = Math.max(0, Math.floor(ms || 0));
    const totalSec = Math.floor(clamped / 1000);
    const hours = Math.floor(totalSec / 3600);
    const minutes = Math.floor((totalSec % 3600) / 60);
    const seconds = totalSec % 60;
    const millis = clamped % 1000;
    return (
      String(hours).padStart(2, "0") +
      ":" +
      String(minutes).padStart(2, "0") +
      ":" +
      String(seconds).padStart(2, "0") +
      "." +
      String(millis).padStart(3, "0")
    );
  }

  function formatShortMs(ms) {
    const clamped = Math.max(0, Math.floor(ms || 0));
    const totalSec = Math.floor(clamped / 1000);
    const hours = Math.floor(totalSec / 3600);
    const minutes = Math.floor((totalSec % 3600) / 60);
    const seconds = totalSec % 60;
    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
    }
    return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
  }

  function formatTokenUsageBadge(tu) {
    if (!tu) return "";
    const parts = [];
    if ((tu.saved_audio_ms || 0) >= 1000) {
      parts.push(`⚡ 省静音 ${formatShortMs(tu.saved_audio_ms)}`);
    }
    const totalTokens =
      (tu.input_tokens || 0) + (tu.output_tokens || 0) + (tu.thinking_tokens || 0);
    if (totalTokens > 0) {
      parts.push(`🪙 ${totalTokens.toLocaleString()} Tokens`);
    }
    return parts.join(" · ");
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let idx = 0;
    let val = bytes;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, options);
    if (!resp.ok) {
      let detail = `请求失败 (${resp.status})`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = body.detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return resp.json();
  }

  // ---- System / FFmpeg Check ----
  async function checkSystemStatus() {
    const badge = el("ffmpegBadge");
    const banner = el("ffmpegBanner");
    try {
      const status = await apiJson("/api/system/status");
      if (status.ffmpeg_installed) {
        badge.className = "status-pill status-ok";
        badge.textContent = "FFmpeg 已就绪";
        badge.title = status.ffmpeg_path || "";
        banner.classList.add("hidden");
      } else {
        badge.className = "status-pill status-err";
        badge.textContent = "未检测到 FFmpeg";
        banner.classList.remove("hidden");
      }
    } catch (err) {
      badge.className = "status-pill status-warn";
      badge.textContent = "环境检测失败";
    }
  }

  // ---- Local Vulkan Whisper Status & Model Downloader ----
  function renderWhisperModelState() {
    const ws = state.whisperStatus;
    const gpuBadge = el("gpuWhisperBadge");
    const gpuHint = el("whisperGpuHint");
    const statusText = el("whisperModelStatusText");
    const dlBtn = el("downloadWhisperModelBtn");
    const dlWrap = el("whisperDlBarWrap");
    const dlFill = el("whisperDlBarFill");
    if (!ws) return;

    if (ws.engine_installed && ws.vulkan_enabled) {
      const shortGpu = ws.gpu_name || "Vulkan GPU";
      if (gpuBadge) {
        gpuBadge.className = "status-pill status-ok";
        gpuBadge.textContent = `🎮 ${shortGpu}`;
        gpuBadge.title = ws.binary_path || "";
      }
      if (gpuHint) gpuHint.textContent = `⚡ ${shortGpu}`;
    } else if (ws.engine_installed) {
      if (gpuBadge) {
        gpuBadge.className = "status-pill status-ok";
        gpuBadge.textContent = "Whisper 本地引擎就绪";
      }
      if (gpuHint) gpuHint.textContent = "CPU 推理可用";
    } else {
      if (gpuBadge) {
        gpuBadge.className = "status-pill status-warn";
        gpuBadge.textContent = "Whisper 引擎待首次自动部署";
      }
      if (gpuHint) gpuHint.textContent = "首次运行自动部署";
    }

    const selEl = el("whisperModelSelect");
    if (!selEl || !statusText || !dlBtn || !dlWrap || !dlFill) return;
    const selectedId = selEl.value || "large-v3-q5_0";
    const info = (ws.models || []).find((m) => m.id === selectedId);
    if (!info) return;

    if (info.installed) {
      statusText.textContent = `✅ 已就绪 (${info.filename})`;
      statusText.style.color = "var(--success)";
      dlBtn.classList.add("hidden");
      dlWrap.classList.add("hidden");
    } else if (info.downloading) {
      const pct = Math.max(0, Math.min(100, info.download_pct || 0));
      statusText.textContent = `📥 下载中 ${info.downloaded_mb.toFixed(0)}/${info.size_mb} MB (${pct.toFixed(0)}% · ${info.speed_mb_s.toFixed(1)} MB/s)`;
      statusText.style.color = "var(--primary)";
      dlBtn.classList.add("hidden");
      dlWrap.classList.remove("hidden");
      dlFill.style.width = `${pct}%`;
    } else {
      statusText.textContent = `⬇ 本地尚未下载（约 ${info.size_mb} MB，点右侧下载或开始任务时自动下载）`;
      statusText.style.color = "var(--text-muted)";
      dlBtn.classList.remove("hidden");
      dlWrap.classList.add("hidden");
    }
  }

  async function checkWhisperStatus() {
    try {
      const ws = await apiJson("/api/whisper/status");
      state.whisperStatus = ws;
      renderWhisperModelState();
      const anyDownloading = (ws.models || []).some((m) => m.downloading);
      if (anyDownloading && !state.whisperPollTimer) {
        state.whisperPollTimer = setInterval(checkWhisperStatus, 1200);
      } else if (!anyDownloading && state.whisperPollTimer) {
        clearInterval(state.whisperPollTimer);
        state.whisperPollTimer = null;
      }
    } catch (_) {}
  }

  async function triggerWhisperModelDownload() {
    const selEl = el("whisperModelSelect");
    const modelId = selEl ? selEl.value : "large-v3-q5_0";
    try {
      const ws = await apiJson("/api/whisper/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model_id: modelId }),
      });
      state.whisperStatus = ws;
      renderWhisperModelState();
      if (!state.whisperPollTimer) {
        state.whisperPollTimer = setInterval(checkWhisperStatus, 1200);
      }
      showToast(`已开始在后台下载 ${modelId}（支持断点续传）`, "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---- Models & Config ----
  function syncSelectWithCustom(selectEl, customInputEl, value) {
    const options = Array.from(selectEl.options).map((o) => o.value);
    if (options.includes(value)) {
      selectEl.value = value;
      customInputEl.classList.add("hidden");
      customInputEl.value = "";
    } else {
      selectEl.value = "__custom__";
      customInputEl.classList.remove("hidden");
      customInputEl.value = value || "";
    }
  }

  function readSelectOrCustom(selectEl, customInputEl, fallback) {
    if (selectEl.value === "__custom__") {
      return (customInputEl.value || "").trim() || fallback;
    }
    return selectEl.value || fallback;
  }

  function populateModelOptions(presets, liveModels = []) {
    const modelSelect = el("modelSelect");
    const currentModel = (el("modelCustomInput").value || "").trim() || "gemini-3.5-flash";
    modelSelect.innerHTML = "";

    const seen = new Set();
    for (const item of presets) {
      if (seen.has(item.id)) continue;
      seen.add(item.id);
      const opt = document.createElement("option");
      opt.value = item.id;
      opt.textContent = item.label || item.id;
      modelSelect.appendChild(opt);
    }
    for (const id of liveModels) {
      if (seen.has(id)) continue;
      seen.add(id);
      const opt = document.createElement("option");
      opt.value = id;
      opt.textContent = id;
      modelSelect.appendChild(opt);
    }

    const customOpt = document.createElement("option");
    customOpt.value = "__custom__";
    customOpt.textContent = "自定义模型 ID...";
    modelSelect.appendChild(customOpt);

    if (seen.has(currentModel)) {
      modelSelect.value = currentModel;
    } else {
      modelSelect.value = "__custom__";
    }
    el("modelCustomInput").value = currentModel;
  }

  function getEffectiveProvider() {
    const engine = el("asrEngineSelect") ? el("asrEngineSelect").value : "local_whisper";
    if (engine === "gemini_audio") return "gemini";
    return el("translationProviderSelect") ? el("translationProviderSelect").value : "gemini";
  }

  function updateProviderBadgeAndHints(provId) {
    const cfg = state.config;
    if (!cfg) return;
    const pMap = cfg.providers_status || {};
    const pInfo = pMap[provId];
    const apiBadge = el("apiKeyBadge");
    const hint = el("apiKeyHint");
    const keyLabel = el("apiKeyLabel");
    const shortName = pInfo ? pInfo.label.split("(")[0].trim() : provId;

    if (keyLabel) {
      keyLabel.textContent = pInfo && !pInfo.needs_api_key ? `${shortName} API Key（免填）` : `${shortName} API Key`;
    }

    if (pInfo && !pInfo.needs_api_key && !pInfo.has_api_key) {
      apiBadge.className = "status-pill status-ok";
      apiBadge.textContent = `${shortName}: 免密钥就绪`;
      hint.textContent =
        provId === "ollama"
          ? "本地 Ollama 默认无需填写 API Key，确保本机 Ollama 已启动即可。"
          : "若你的自定义接口需要鉴权，可填写 API Key 并点击“保存配置”。";
    } else if (pInfo && pInfo.has_api_key) {
      apiBadge.className = "status-pill status-ok";
      apiBadge.textContent = `${shortName}: ${pInfo.masked_api_key}`;
      hint.textContent = `已保存「${shortName}」密钥 (${pInfo.masked_api_key})，留空保存则保持不变。`;
    } else if (cfg.has_api_key && provId === "gemini") {
      apiBadge.className = "status-pill status-ok";
      apiBadge.textContent = `Gemini: ${cfg.masked_api_key}`;
      hint.textContent = `已保存本地密钥 (${cfg.masked_api_key})，留空保存则保持不变。`;
    } else {
      apiBadge.className = "status-pill status-warn";
      apiBadge.textContent = `${shortName}: 未配置 Key`;
      hint.textContent = `请填写「${shortName}」的 API Key 并点击右上角“保存配置”。`;
    }
  }

  async function syncEngineAndProviderUi(switchModelToProviderDefault = false) {
    const engineEl = el("asrEngineSelect");
    const engine = engineEl ? engineEl.value : "local_whisper";
    const isLocal = engine === "local_whisper";

    const whisperPane = el("localWhisperPane");
    if (whisperPane) whisperPane.classList.toggle("hidden", !isLocal);

    const provGroup = el("translationProviderGroup");
    if (provGroup) provGroup.classList.toggle("hidden", !isLocal);

    const provId = getEffectiveProvider();
    const baseGroup = el("baseUrlGroup");
    if (baseGroup) {
      baseGroup.classList.toggle("hidden", !isLocal || provId === "gemini");
    }

    const modelLabel = el("modelSelectLabel");
    if (modelLabel) {
      modelLabel.textContent = isLocal ? "字幕翻译模型" : "Gemini 多模态听写+翻译模型";
    }

    const cfg = state.config;
    const pInfo = cfg && cfg.providers_status ? cfg.providers_status[provId] : null;
    if (pInfo) {
      const baseInput = el("translationBaseUrlInput");
      if (baseInput && (switchModelToProviderDefault || !baseInput.value.trim())) {
        baseInput.value = pInfo.base_url || pInfo.default_base_url || "";
      }
      if (switchModelToProviderDefault) {
        el("modelCustomInput").value = pInfo.model || "";
      }
    }

    updateProviderBadgeAndHints(provId);
    renderWhisperModelState();
    await loadModels(false);
  }

  async function loadModels(refresh = false) {
    const provId = getEffectiveProvider();
    const baseInput = el("translationBaseUrlInput");
    const baseUrl = baseInput ? baseInput.value.trim() : "";
    try {
      const qs = new URLSearchParams({
        provider: provId,
        refresh: refresh ? "true" : "false",
      });
      if (baseUrl) qs.set("base_url", baseUrl);
      const data = await apiJson(`/api/models?${qs.toString()}`);
      populateModelOptions(data.presets || [], data.live_models || []);
      if (refresh) {
        if (data.error) {
          showToast(data.error, "error");
        } else {
          showToast(`已从接口刷新模型列表（共 ${(data.live_models || []).length} 个可用模型）`, "success");
        }
      }
    } catch (err) {
      if (refresh) showToast(err.message, "error");
    }
  }

  async function loadConfig() {
    const cfg = await apiJson("/api/config");
    state.config = cfg;

    if (el("asrEngineSelect")) el("asrEngineSelect").value = cfg.asr_engine || "local_whisper";
    if (el("whisperModelSelect")) el("whisperModelSelect").value = cfg.whisper_model || "large-v3-q5_0";
    if (el("whisperLangSelect")) el("whisperLangSelect").value = cfg.whisper_language || "auto";
    if (el("whisperDeviceSelect")) el("whisperDeviceSelect").value = cfg.whisper_device || "gpu";
    if (el("gpuLoadModeSelect")) el("gpuLoadModeSelect").value = cfg.gpu_load_mode || "performance";
    if (el("translationProviderSelect")) {
      el("translationProviderSelect").value = cfg.translation_provider || "gemini";
    }
    if (el("translationBaseUrlInput")) {
      el("translationBaseUrlInput").value = cfg.translation_base_url || "";
    }

    el("modelCustomInput").value = cfg.default_model || "gemini-3.5-flash-lite";
    syncSelectWithCustom(el("targetLangSelect"), el("targetLangCustom"), cfg.target_language);
    syncSelectWithCustom(el("styleSelect"), el("styleCustom"), cfg.translation_style);
    el("concurrencySelect").value = String(cfg.concurrency || 1);
    el("glossaryInput").value = cfg.glossary_notes || "";
    const trimEl = el("smartSilenceTrimCheck");
    if (trimEl) {
      trimEl.checked = cfg.smart_silence_trim !== false;
    }
    const cleanEl = el("autoCleanupCacheCheck");
    if (cleanEl) {
      cleanEl.checked = Boolean(cfg.auto_cleanup_cache);
    }

    await syncEngineAndProviderUi(false);
  }

  function gatherTranslationOptions() {
    const trimEl = el("smartSilenceTrimCheck");
    const cleanEl = el("autoCleanupCacheCheck");
    const engine = el("asrEngineSelect") ? el("asrEngineSelect").value : "local_whisper";
    const prov = getEffectiveProvider();
    return {
      asr_engine: engine,
      whisper_model: el("whisperModelSelect") ? el("whisperModelSelect").value : "large-v3-q5_0",
      whisper_language: el("whisperLangSelect") ? el("whisperLangSelect").value : "auto",
      whisper_device: el("whisperDeviceSelect") ? el("whisperDeviceSelect").value : "gpu",
      gpu_load_mode: el("gpuLoadModeSelect") ? el("gpuLoadModeSelect").value : "performance",
      translation_provider: prov,
      translation_base_url: el("translationBaseUrlInput") ? el("translationBaseUrlInput").value.trim() : "",
      model: (el("modelCustomInput").value || "").trim() || "gemini-3.5-flash-lite",
      target_language: readSelectOrCustom(el("targetLangSelect"), el("targetLangCustom"), "简体中文"),
      translation_style: readSelectOrCustom(el("styleSelect"), el("styleCustom"), "口语自然"),
      glossary_notes: el("glossaryInput").value || "",
      concurrency: Number(el("concurrencySelect").value || 1),
      smart_silence_trim: trimEl ? Boolean(trimEl.checked) : true,
      auto_cleanup_cache: cleanEl ? Boolean(cleanEl.checked) : false,
    };
  }

  async function saveConfig() {
    const opts = gatherTranslationOptions();
    const rawKey = (el("apiKeyInput").value || "").trim();
    const payload = {
      api_key: rawKey || null,
      asr_engine: opts.asr_engine,
      whisper_model: opts.whisper_model,
      whisper_language: opts.whisper_language,
      whisper_device: opts.whisper_device,
      gpu_load_mode: opts.gpu_load_mode,
      translation_provider: opts.translation_provider,
      translation_base_url: opts.translation_base_url,
      default_model: opts.model,
      target_language: opts.target_language,
      translation_style: opts.translation_style,
      glossary_notes: opts.glossary_notes,
      concurrency: opts.concurrency,
      smart_silence_trim: opts.smart_silence_trim,
      auto_cleanup_cache: opts.auto_cleanup_cache,
    };

    try {
      const cfg = await apiJson("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.config = cfg;
      if (rawKey) el("apiKeyInput").value = "";
      await loadConfig();
      showToast("配置已保存到本地 (.env 与 settings.json)", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---- Multi-file Upload & Local Batch Import ----
  function switchImportMode(mode) {
    document.querySelectorAll(".mode-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === mode);
    });
    el("uploadModePane").classList.toggle("hidden", mode !== "upload");
    el("localModePane").classList.toggle("hidden", mode !== "local");
  }

  function renderPendingFiles() {
    const wrap = el("pendingFilesWrap");
    const list = el("pendingFilesList");
    const summary = el("pendingFilesSummary");
    const btn = el("startTaskBtn");

    if (!state.pendingFiles.length) {
      wrap.classList.add("hidden");
      list.innerHTML = "";
      btn.disabled = true;
      btn.textContent = "开始批量提取并翻译";
      return;
    }

    const totalSize = state.pendingFiles.reduce((acc, f) => acc + (f.size || 0), 0);
    summary.textContent = `已选 ${state.pendingFiles.length} 个文件 · 共 ${formatBytes(totalSize)}`;
    btn.disabled = false;
    btn.textContent =
      state.pendingFiles.length === 1
        ? "开始提取字幕并翻译"
        : `开始批量提取并翻译（共 ${state.pendingFiles.length} 个）`;

    wrap.classList.remove("hidden");
    list.innerHTML = "";

    state.pendingFiles.forEach((file, idx) => {
      const row = document.createElement("div");
      row.className = "pending-file-item";

      const label = document.createElement("div");
      label.className = "pending-file-label";
      const nameSpan = document.createElement("span");
      nameSpan.className = "pending-file-name";
      nameSpan.textContent = file.name;
      nameSpan.title = file.name;
      const sizeSpan = document.createElement("span");
      sizeSpan.className = "pending-file-size";
      sizeSpan.textContent = formatBytes(file.size);
      label.appendChild(nameSpan);
      label.appendChild(sizeSpan);

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "history-del";
      rmBtn.textContent = "✕";
      rmBtn.title = "移除";
      rmBtn.addEventListener("click", () => {
        state.pendingFiles.splice(idx, 1);
        renderPendingFiles();
      });

      row.appendChild(label);
      row.appendChild(rmBtn);
      list.appendChild(row);
    });
  }

  function addPendingLocalItems(items) {
    if (!items || !items.length) return;
    for (const item of items) {
      if (!item || !item.path) continue;
      const existingIdx = state.pendingFiles.findIndex(
        (f) => f.path === item.path || (!f.path && f.name === item.name && f.size === item.size_bytes)
      );
      const localObj = {
        name: item.name,
        size: item.size_bytes || 0,
        path: item.path,
        isLocalPath: true,
      };
      if (existingIdx >= 0) {
        state.pendingFiles[existingIdx] = localObj;
      } else {
        state.pendingFiles.push(localObj);
      }
    }
    renderPendingFiles();
  }

  window.__onPyWebViewFilesDropped = async (paths) => {
    if (!Array.isArray(paths) || !paths.length) return;
    try {
      const res = await apiJson("/api/system/resolve-dropped-paths", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paths }),
      });
      if (res.files && res.files.length) {
        addPendingLocalItems(res.files);
      }
    } catch (_) {}
  };

  async function pickMultiFilesNative() {
    try {
      const res = await apiJson("/api/system/pick-files", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: "选择音视频文件（可按住 Ctrl / Shift 多选）" }),
      });
      if (!res.cancelled && res.files && res.files.length) {
        addPendingLocalItems(res.files);
        return;
      }
      if (res.cancelled) return;
    } catch (_) {}
    el("fileInput").click();
  }

  function addPendingFiles(fileList) {
    if (!fileList || !fileList.length) return;
    const seen = new Set(
      state.pendingFiles.map((f) => (f.path ? `path:${f.name}:${f.size}` : `${f.name}:${f.size}:${f.lastModified}`))
    );
    for (const file of Array.from(fileList)) {
      const localSig = `path:${file.name}:${file.size}`;
      const sig = `${file.name}:${file.size}:${file.lastModified}`;
      if (!seen.has(localSig) && !seen.has(sig)) {
        seen.add(sig);
        state.pendingFiles.push(file);
      }
    }
    renderPendingFiles();
  }

  function uploadSingleFile(file, opts, idx, total) {
    return new Promise((resolve, reject) => {
      const form = new FormData();
      form.append("file", file);
      form.append("asr_engine", opts.asr_engine);
      form.append("whisper_model", opts.whisper_model);
      form.append("whisper_language", opts.whisper_language);
      form.append("whisper_device", opts.whisper_device);
      form.append("gpu_load_mode", opts.gpu_load_mode);
      form.append("translation_provider", opts.translation_provider);
      form.append("translation_base_url", opts.translation_base_url);
      form.append("model", opts.model);
      form.append("target_language", opts.target_language);
      form.append("translation_style", opts.translation_style);
      form.append("glossary_notes", opts.glossary_notes);
      form.append("concurrency", String(opts.concurrency));
      form.append("smart_silence_trim", String(opts.smart_silence_trim !== false));
      form.append("auto_cleanup_cache", String(Boolean(opts.auto_cleanup_cache)));
      const sidecarCheck = el("uploadAutoSidecarCheck");
      const sidecarFmt = el("uploadSidecarFormatSelect");
      form.append("auto_export_sidecar", String(sidecarCheck ? Boolean(sidecarCheck.checked) : false));
      form.append("sidecar_format", sidecarFmt ? sidecarFmt.value || "srt" : "srt");
      form.append("sidecar_mode", el("exportModeSelect").value || "bilingual_trans_first");

      const bar = el("uploadProgressBar");
      const text = el("uploadProgressText");

      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/tasks", true);

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable) {
          const pct = Math.round((ev.loaded / ev.total) * 100);
          bar.style.width = `${pct}%`;
          text.textContent = `正在上传第 ${idx + 1}/${total} 个文件：${file.name} (${pct}%)`;
        }
      };

      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(JSON.parse(xhr.responseText));
        } else {
          let msg = `上传 ${file.name} 失败 (${xhr.status})`;
          try {
            const parsed = JSON.parse(xhr.responseText);
            if (parsed && parsed.detail) msg = parsed.detail;
          } catch (_) {}
          reject(new Error(msg));
        }
      };

      xhr.onerror = () => reject(new Error(`网络错误：${file.name} 上传失败`));
      xhr.send(form);
    });
  }

  async function uploadAndStartTask() {
    if (!state.pendingFiles.length) return;

    const files = [...state.pendingFiles];
    const opts = gatherTranslationOptions();
    const wrap = el("uploadProgressWrap");
    const bar = el("uploadProgressBar");
    const text = el("uploadProgressText");
    const btn = el("startTaskBtn");
    const sidecarCheck = el("uploadAutoSidecarCheck");
    const sidecarFmt = el("uploadSidecarFormatSelect");
    const wantSidecar = sidecarCheck ? Boolean(sidecarCheck.checked) : true;
    const fmt = sidecarFmt ? sidecarFmt.value || "srt" : "srt";

    const localItems = files.filter((f) => f && f.isLocalPath && f.path);
    const uploadItems = files.filter((f) => !(f && f.isLocalPath && f.path));

    if (uploadItems.length) {
      wrap.classList.remove("hidden");
      bar.style.width = "0%";
      text.textContent = `准备上传 ${uploadItems.length} 个文件...`;
    }
    btn.disabled = true;

    let firstCreated = null;
    let successCount = 0;

    try {
      if (localItems.length) {
        const createdLocal = await apiJson("/api/batch/import-local", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            file_paths: localItems.map((x) => x.path),
            auto_export_sidecar: wantSidecar,
            sidecar_format: fmt,
            sidecar_mode: el("exportModeSelect").value || "bilingual_trans_first",
            asr_engine: opts.asr_engine,
            whisper_model: opts.whisper_model,
            whisper_language: opts.whisper_language,
            whisper_device: opts.whisper_device,
            gpu_load_mode: opts.gpu_load_mode,
            translation_provider: opts.translation_provider,
            translation_base_url: opts.translation_base_url,
            model: opts.model,
            target_language: opts.target_language,
            translation_style: opts.translation_style,
            glossary_notes: opts.glossary_notes,
            concurrency: opts.concurrency,
            smart_silence_trim: opts.smart_silence_trim,
            auto_cleanup_cache: opts.auto_cleanup_cache,
          }),
        });
        successCount += createdLocal.length;
        if (!firstCreated && createdLocal.length) {
          firstCreated = createdLocal[0];
          openTask(firstCreated.task_id, firstCreated);
        }
      }

      for (let i = 0; i < uploadItems.length; i++) {
        const task = await uploadSingleFile(uploadItems[i], opts, i, uploadItems.length);
        successCount += 1;
        if (!firstCreated) {
          firstCreated = task;
          openTask(task.task_id, task);
        }
      }
      state.pendingFiles = [];
      el("fileInput").value = "";
      renderPendingFiles();
      showToast(
        successCount === 1
          ? "已开始处理任务"
          : `已成功将 ${successCount} 个文件加入顺序处理队列`,
        "success"
      );
      await Promise.all([refreshTaskHistory(), refreshQueueStatus()]);
    } catch (err) {
      showToast(err.message, "error");
      if (successCount > 0) {
        await Promise.all([refreshTaskHistory(), refreshQueueStatus()]);
      }
    } finally {
      wrap.classList.add("hidden");
      btn.disabled = state.pendingFiles.length === 0;
    }
  }

  function updateLocalImportBtn() {
    const checked = el("scannedFilesList").querySelectorAll("input[type='checkbox']:checked");
    const btn = el("importLocalBtn");
    btn.disabled = checked.length === 0;
    btn.textContent =
      checked.length > 0 ? `加入批量队列（已选 ${checked.length} 个）` : "加入批量队列";
  }

  async function pickFolderViaDialog(title, initialDir = "") {
    const res = await apiJson("/api/system/pick-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, initial_dir: initialDir || "" }),
    });
    if (res.cancelled || !res.path) return null;
    return res.path;
  }

  async function pickAndScanLocalFolder() {
    const btn = el("pickLocalFolderBtn");
    const orig = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "等待选择...";
    }
    try {
      const current = (el("localPathInput").value || "").trim();
      const chosen = await pickFolderViaDialog("选择要批量导入的音视频文件夹", current);
      if (chosen) {
        el("localPathInput").value = chosen;
        await scanLocalFolder();
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  }

  async function pickBatchExportFolder() {
    const btn = el("pickExportDirBtn");
    const orig = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "选择中...";
    }
    try {
      const current = (el("modalExportDirInput").value || "").trim() || state.defaultExportDir;
      const chosen = await pickFolderViaDialog("选择批量导出字幕的目标文件夹", current);
      if (chosen) {
        el("modalExportDirInput").value = chosen;
        state.defaultExportDir = chosen;
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  }

  // ---- Glossary Presets ----
  function renderGlossaryPresets(selectId = null) {
    const sel = el("glossaryPresetSelect");
    const delBtn = el("deleteGlossaryPresetBtn");
    if (!sel) return;
    const prevVal = selectId !== null ? selectId : sel.value;
    sel.innerHTML = '<option value="">— 选择术语预设（不同视频类型一键切换）—</option>';

    const customs = state.glossaryPresets.filter((p) => !p.builtin);
    const builtins = state.glossaryPresets.filter((p) => p.builtin);

    if (customs.length) {
      const grp = document.createElement("optgroup");
      grp.label = "⭐ 我的自定义预设";
      for (const p of customs) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = `⭐ ${p.name}`;
        grp.appendChild(opt);
      }
      sel.appendChild(grp);
    }

    if (builtins.length) {
      const grp = document.createElement("optgroup");
      grp.label = "📚 内置常用预设";
      for (const p of builtins) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = p.name;
        grp.appendChild(opt);
      }
      sel.appendChild(grp);
    }

    if (prevVal && state.glossaryPresets.some((p) => p.id === prevVal)) {
      sel.value = prevVal;
    } else {
      sel.value = "";
    }
    updateDeletePresetBtnState();
  }

  function updateDeletePresetBtnState() {
    const sel = el("glossaryPresetSelect");
    const delBtn = el("deleteGlossaryPresetBtn");
    if (!sel || !delBtn) return;
    const found = state.glossaryPresets.find((p) => p.id === sel.value);
    delBtn.classList.toggle("hidden", !found || found.builtin);
  }

  async function loadGlossaryPresets() {
    try {
      const list = await apiJson("/api/glossary-presets");
      state.glossaryPresets = Array.isArray(list) ? list : [];
      renderGlossaryPresets();
    } catch (_) {}
  }

  function applySelectedGlossaryPreset() {
    const sel = el("glossaryPresetSelect");
    if (!sel) return;
    updateDeletePresetBtnState();
    const found = state.glossaryPresets.find((p) => p.id === sel.value);
    if (!found) return;
    el("glossaryInput").value = found.content || "";
    showToast(`已切换术语预设「${found.name}」`, "info");
  }

  async function saveCurrentGlossaryAsPreset() {
    const nameInput = el("presetNameInput");
    const name = (nameInput.value || "").trim();
    const content = (el("glossaryInput").value || "").trim();
    if (!name) {
      showToast("请先输入预设名称", "error");
      nameInput.focus();
      return;
    }
    if (!content) {
      showToast("请先在下方术语表框里填写内容再保存为预设", "error");
      el("glossaryInput").focus();
      return;
    }
    try {
      const list = await apiJson("/api/glossary-presets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, content }),
      });
      state.glossaryPresets = Array.isArray(list) ? list : [];
      const saved = state.glossaryPresets.find((p) => !p.builtin && p.name === name);
      renderGlossaryPresets(saved ? saved.id : "");
      nameInput.value = "";
      el("savePresetBar").classList.add("hidden");
      showToast(`已保存自定义术语预设「${name}」`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function deleteSelectedGlossaryPreset() {
    const sel = el("glossaryPresetSelect");
    if (!sel || !sel.value) return;
    const found = state.glossaryPresets.find((p) => p.id === sel.value);
    if (!found || found.builtin) return;
    try {
      const list = await apiJson(`/api/glossary-presets/${encodeURIComponent(found.id)}`, {
        method: "DELETE",
      });
      state.glossaryPresets = Array.isArray(list) ? list : [];
      renderGlossaryPresets("");
      showToast(`已删除预设「${found.name}」`, "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function scanLocalFolder() {
    const rawPath = (el("localPathInput").value || "").trim();
    if (!rawPath) {
      showToast("请先输入本地文件夹或音视频路径", "error");
      return;
    }
    const scanBtn = el("scanLocalBtn");
    scanBtn.disabled = true;
    scanBtn.textContent = "扫描中...";

    try {
      const res = await apiJson("/api/batch/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          path: rawPath,
          recursive: el("scanRecursiveCheck").checked,
        }),
      });
      state.scannedFiles = res.files || [];
      const wrap = el("scannedFilesWrap");
      const list = el("scannedFilesList");
      const summary = el("scannedFilesSummary");

      if (!state.scannedFiles.length) {
        wrap.classList.add("hidden");
        list.innerHTML = "";
        updateLocalImportBtn();
        showToast("该目录下未找到支持的音视频文件", "info");
        return;
      }

      summary.textContent = res.truncated
        ? `找到前 ${state.scannedFiles.length} 个文件（已截断）`
        : `共找到 ${state.scannedFiles.length} 个文件`;
      wrap.classList.remove("hidden");
      list.innerHTML = "";

      for (const item of state.scannedFiles) {
        const row = document.createElement("div");
        row.className = "pending-file-item";

        const label = document.createElement("label");
        label.className = "pending-file-label";

        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = true;
        cb.value = item.path;
        cb.addEventListener("change", updateLocalImportBtn);

        const nameSpan = document.createElement("span");
        nameSpan.className = "pending-file-name";
        nameSpan.textContent = item.name;
        nameSpan.title = item.path;

        const sizeSpan = document.createElement("span");
        sizeSpan.className = "pending-file-size";
        sizeSpan.textContent = formatBytes(item.size_bytes);

        label.appendChild(cb);
        label.appendChild(nameSpan);
        label.appendChild(sizeSpan);
        row.appendChild(label);
        list.appendChild(row);
      }
      updateLocalImportBtn();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      scanBtn.disabled = false;
      scanBtn.textContent = "扫描";
    }
  }

  async function importLocalBatch() {
    const selectedPaths = Array.from(
      el("scannedFilesList").querySelectorAll("input[type='checkbox']:checked")
    ).map((cb) => cb.value);

    if (!selectedPaths.length) return;
    const opts = gatherTranslationOptions();
    const btn = el("importLocalBtn");
    btn.disabled = true;

    try {
      const created = await apiJson("/api/batch/import-local", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          file_paths: selectedPaths,
          auto_export_sidecar: el("autoSidecarCheck").checked,
          sidecar_format: el("sidecarFormatSelect").value || "srt",
          sidecar_mode: el("exportModeSelect").value || "bilingual_trans_first",
          asr_engine: opts.asr_engine,
          whisper_model: opts.whisper_model,
          whisper_language: opts.whisper_language,
          whisper_device: opts.whisper_device,
          gpu_load_mode: opts.gpu_load_mode,
          translation_provider: opts.translation_provider,
          translation_base_url: opts.translation_base_url,
          model: opts.model,
          target_language: opts.target_language,
          translation_style: opts.translation_style,
          glossary_notes: opts.glossary_notes,
          concurrency: opts.concurrency,
          smart_silence_trim: opts.smart_silence_trim,
          auto_cleanup_cache: opts.auto_cleanup_cache,
        }),
      });
      showToast(`已免复制导入 ${created.length} 个文件并加入顺序队列`, "success");
      if (created.length) {
        openTask(created[0].task_id, created[0]);
      }
      await Promise.all([refreshTaskHistory(), refreshQueueStatus()]);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      updateLocalImportBtn();
    }
  }

  // ---- Task History & Batch Queue Polling ----
  function stageBadgeText(stage) {
    const map = {
      queued: "排队中",
      downloading_model: "下载本地模型",
      extracting_audio: "提取音频",
      detecting_silence: "静音切片",
      transcribing: "语音听写中",
      translating: "AI 翻译中",
      retranslating: "纯文本重译中",
      merging: "合并时间轴",
      completed: "已完成",
      partial_failed: "部分完成",
      failed: "失败",
    };
    return map[stage] || stage;
  }

  function stageTagClass(stage) {
    if (stage === "completed") return "completed";
    if (stage === "queued") return "queued";
    if (stage === "failed" || stage === "partial_failed") return "failed";
    return "running";
  }

  function ensureQueuePolling(shouldPoll) {
    if (shouldPoll && !state.queuePollTimer) {
      state.queuePollTimer = setInterval(async () => {
        if (state.queuePollInFlight) return;
        state.queuePollInFlight = true;
        try {
          await Promise.all([refreshQueueStatus(), refreshTaskHistory()]);
        } finally {
          state.queuePollInFlight = false;
        }
      }, 2500);
    } else if (!shouldPoll && state.queuePollTimer) {
      clearInterval(state.queuePollTimer);
      state.queuePollTimer = null;
    }
  }

  async function refreshQueueStatus() {
    if (!state.batchRoutesSupported) return;
    try {
      const resp = await fetch("/api/batch/status");
      if (resp.status === 404) {
        state.batchRoutesSupported = false;
        el("queueSummaryText").textContent = "请重启一次 start.bat 以启用批量队列后端";
        return;
      }
      if (!resp.ok) return;
      const qs = await resp.json();
      state.queueStatus = qs;

      const summaryEl = el("queueSummaryText");
      if (qs.running_count === 0 && qs.queued_count === 0) {
        summaryEl.textContent = qs.total_count
          ? `队列空闲 · 已完成 ${qs.completed_count}/${qs.total_count}`
          : "队列空闲";
      } else {
        const pausedFlag = qs.paused ? "（已暂停）" : "";
        summaryEl.textContent = `运行中 ${qs.running_count} · 排队中 ${qs.queued_count} · 已完成 ${qs.completed_count}${pausedFlag}`;
      }

      const pauseBtn = el("pauseResumeQueueBtn");
      const showPause = qs.running_count > 0 || qs.queued_count > 0 || qs.paused;
      pauseBtn.classList.toggle("hidden", !showPause);
      pauseBtn.textContent = qs.paused ? "继续队列" : "暂停队列";

      el("retryAllFailedBtn").classList.toggle("hidden", qs.failed_count === 0);
      ensureQueuePolling(qs.running_count > 0 || qs.queued_count > 0);
    } catch (_) {}
  }

  async function togglePauseQueue() {
    if (!state.queueStatus) return;
    const endpoint = state.queueStatus.paused ? "/api/batch/resume" : "/api/batch/pause";
    try {
      await apiJson(endpoint, { method: "POST" });
      await Promise.all([refreshQueueStatus(), refreshTaskHistory()]);
      showToast(state.queueStatus.paused ? "已恢复批量队列" : "已暂停批量队列（当前运行任务完成后停止）", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function retryAllFailed() {
    try {
      const res = await apiJson("/api/batch/retry-failed", { method: "POST" });
      showToast(`已将 ${res.retried_count} 个失败任务重新加入队列`, "info");
      await Promise.all([refreshQueueStatus(), refreshTaskHistory()]);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function updateSelectionCounters() {
    const exportable = state.lastTasksList.filter((t) => t.subtitle_count > 0);
    const validIds = new Set(exportable.map((t) => t.task_id));
    for (const id of Array.from(state.selectedExportTaskIds)) {
      if (!validIds.has(id)) state.selectedExportTaskIds.delete(id);
    }
    const selCount = state.selectedExportTaskIds.size;

    const topBtn = el("openBatchExportTopBtn");
    if (topBtn) {
      topBtn.textContent = exportable.length > 0 ? `批量导出字幕 (${exportable.length})` : "批量导出字幕";
    }

    const selectBar = el("historySelectBar");
    if (selectBar) {
      selectBar.classList.toggle("hidden", exportable.length === 0);
      el("historySelectedCount").textContent =
        selCount > 0 ? `已选 ${selCount} / ${exportable.length} 个` : `共 ${exportable.length} 个可导出（默认全部）`;
    }

    const modalCount = el("modalTaskSelectionCount");
    if (modalCount) {
      modalCount.textContent = `已选 ${selCount} / ${exportable.length} 个任务`;
    }
  }

  async function refreshTaskHistory() {
    const listEl = el("taskHistoryList");
    try {
      const items = await apiJson("/api/tasks");
      state.lastTasksList = items || [];
      updateSelectionCounters();

      const selSig = Array.from(state.selectedExportTaskIds).sort().join(",");
      const histSig =
        `${state.currentTaskId || ""}|${selSig}|` +
        state.lastTasksList
          .map((it) => {
            const tu = it.token_usage || {};
            const tok = (tu.input_tokens || 0) + (tu.output_tokens || 0) + (tu.thinking_tokens || 0);
            return `${it.task_id}:${it.stage}:${it.subtitle_count}:${it.duration_ms || 0}:${it.sidecar_exported_path || ""}:${tok}:${tu.saved_audio_ms || 0}`;
          })
          .join(";");
      if (histSig === state.lastHistorySig) {
        return;
      }
      state.lastHistorySig = histSig;

      if (!items.length) {
        listEl.innerHTML = '<div class="empty-muted">暂无历史任务</div>';
        return;
      }
      listEl.innerHTML = "";
      for (const item of items) {
        const row = document.createElement("div");
        row.className = `history-item ${item.task_id === state.currentTaskId ? "active" : ""}`;

        const leftWrap = document.createElement("div");
        leftWrap.className = "history-item-left";

        if (item.subtitle_count > 0) {
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.className = "history-check";
          cb.title = "勾选用于批量导出";
          cb.checked = state.selectedExportTaskIds.has(item.task_id);
          cb.addEventListener("click", (ev) => ev.stopPropagation());
          cb.addEventListener("change", () => {
            if (cb.checked) {
              state.selectedExportTaskIds.add(item.task_id);
            } else {
              state.selectedExportTaskIds.delete(item.task_id);
            }
            updateSelectionCounters();
          });
          leftWrap.appendChild(cb);
        }

        const info = document.createElement("div");
        info.style.minWidth = "0";
        const name = document.createElement("div");
        name.className = "history-name";
        name.textContent = item.original_filename;
        name.title = item.original_filename;

        const metaRow = document.createElement("div");
        metaRow.className = "history-meta-row";

        const badge = document.createElement("span");
        badge.className = `stage-tag ${stageTagClass(item.stage)}`;
        badge.textContent = stageBadgeText(item.stage);

        const sub = document.createElement("span");
        sub.className = "history-sub";
        const dur = item.duration_ms ? `${formatShortMs(item.duration_ms)} · ` : "";
        const sidecarTag = item.sidecar_exported_path ? " · 已落盘字幕" : "";
        const usageTag = formatTokenUsageBadge(item.token_usage);
        const usageSuffix = usageTag ? ` · ${usageTag}` : "";
        sub.textContent = `${dur}${item.subtitle_count} 条${sidecarTag}${usageSuffix}`;

        metaRow.appendChild(badge);
        metaRow.appendChild(sub);

        info.appendChild(name);
        info.appendChild(metaRow);
        leftWrap.appendChild(info);

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "history-del";
        delBtn.title = "删除任务";
        delBtn.textContent = "✕";
        delBtn.addEventListener("click", async (ev) => {
          ev.stopPropagation();
          try {
            await apiJson(`/api/tasks/${item.task_id}`, { method: "DELETE" });
            state.selectedExportTaskIds.delete(item.task_id);
            if (state.currentTaskId === item.task_id) {
              closeEventSource();
              state.currentTaskId = null;
              state.currentTask = null;
              el("taskPanel").classList.add("hidden");
              el("welcomeCard").classList.remove("hidden");
            }
            await Promise.all([refreshTaskHistory(), refreshQueueStatus()]);
          } catch (err) {
            showToast(err.message, "error");
          }
        });

        row.appendChild(leftWrap);
        row.appendChild(delBtn);
        row.addEventListener("click", () => openTask(item.task_id));
        listEl.appendChild(row);
      }
    } catch (err) {
      listEl.innerHTML = `<div class="empty-muted">加载历史失败</div>`;
    }
  }

  // ---- Active Task & SSE ----
  function closeEventSource() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  async function openTask(taskId, initialTask = null) {
    closeEventSource();
    state.currentTaskId = taskId;
    state.activeCueIndex = null;
    state.lastChunksSig = "";
    state.lastSubtitlesRenderKey = "";
    state.lastSubtitlesContentHash = "";
    state.subtitleRowRefs.clear();

    el("welcomeCard").classList.add("hidden");
    el("taskPanel").classList.remove("hidden");

    if (initialTask) {
      renderTask(initialTask);
    } else {
      try {
        const task = await apiJson(`/api/tasks/${taskId}`);
        renderTask(task);
      } catch (err) {
        showToast(err.message, "error");
        return;
      }
    }

    const resBar = el("videoExportResultBar");
    if (resBar) resBar.classList.add("hidden");
    loadTaskMediaInfo(taskId);
    refreshTaskHistory();
    subscribeTaskEvents(taskId);
  }

  function subscribeTaskEvents(taskId) {
    closeEventSource();
    const es = new EventSource(`/api/tasks/${taskId}/events`);
    state.eventSource = es;

    es.onmessage = (ev) => {
      if (!ev.data) return;
      try {
        const task = JSON.parse(ev.data);
        if (task.task_id !== state.currentTaskId) return;
        renderTask(task);
        if (["completed", "partial_failed", "failed"].includes(task.stage)) {
          refreshTaskHistory();
          refreshCacheStats();
        }
      } catch (_) {}
    };

    es.onerror = () => {
      // Browser auto-reconnects; close silently if task switched
      if (state.currentTaskId !== taskId) {
        es.close();
      }
    };
  }

  function updateStepper(stage, chunks) {
    const order = ["extracting_audio", "detecting_silence", "transcribing", "completed"];
    const stepMap = {
      queued: -1,
      downloading_model: 0,
      extracting_audio: 0,
      detecting_silence: 1,
      transcribing: 2,
      translating: 2,
      retranslating: 2,
      merging: 3,
      completed: 4,
      partial_failed: 2,
      failed: -1,
    };
    const activeIdx = stepMap[stage] ?? -1;

    const doneChunks = (chunks || []).filter((c) => c.status === "completed").length;
    const totalChunks = (chunks || []).length;
    if (stage === "retranslating") {
      el("stepChunkLabel").textContent = "纯文本重译";
    } else if (stage === "translating") {
      el("stepChunkLabel").textContent = "AI 字幕翻译";
    } else if (totalChunks > 0) {
      el("stepChunkLabel").textContent = `分段听写 (${doneChunks}/${totalChunks})`;
    } else {
      el("stepChunkLabel").textContent = "分段处理";
    }

    el("stageStepper")
      .querySelectorAll(".step")
      .forEach((stepNode, idx) => {
        stepNode.classList.remove("active", "done");
        if (stage === "completed") {
          stepNode.classList.add("done");
        } else if (idx < activeIdx) {
          stepNode.classList.add("done");
        } else if (idx === activeIdx) {
          stepNode.classList.add("active");
        }
      });
  }

  function renderTask(task) {
    state.currentTask = task;

    el("taskFilename").textContent = task.original_filename;
    const durText = task.duration_ms ? `总时长 ${formatShortMs(task.duration_ms)}` : "时长探测中";
    const usageText = formatTokenUsageBadge(task.token_usage);
    const usagePart = usageText ? ` · ${usageText}` : "";
    const sidecarText = task.sidecar_exported_path ? ` · 已生成 ${task.sidecar_exported_path}` : "";
    const enginePart =
      task.options.asr_engine === "local_whisper"
        ? `听写 Whisper (${task.options.whisper_model || "large-v3"}) · 翻译 ${task.options.translation_provider || "gemini"}/${task.options.model}`
        : `云端模型 ${task.options.model}`;
    el("taskMetaLine").textContent = `${durText} · ${enginePart} · 目标 ${task.options.target_language} (${task.options.translation_style})${usagePart}${sidecarText}`;

    updateStepper(task.stage, task.chunks);

    const pct = Math.max(0, Math.min(100, Number(task.progress_pct || 0)));
    el("taskProgressBar").style.width = `${pct}%`;
    el("taskProgressPct").textContent = `${Math.round(pct)}%`;
    el("taskStatusMsg").textContent = task.status_message || "";

    const errBox = el("taskErrorBox");
    if (task.error) {
      const cleanText = String(task.error).trim();
      errBox.textContent = cleanText.startsWith("💡") ? cleanText : `💡 温馨提示：${cleanText}`;
      errBox.classList.remove("hidden");
    } else {
      errBox.classList.add("hidden");
      errBox.textContent = "";
    }

    // Cancel, Retry & Retranslate buttons
    const isActiveStage = [
      "queued",
      "downloading_model",
      "extracting_audio",
      "detecting_silence",
      "transcribing",
      "translating",
      "retranslating",
      "merging",
    ].includes(task.stage);
    el("cancelTaskBtn").classList.toggle("hidden", !isActiveStage);

    const canRetry =
      ["partial_failed", "failed"].includes(task.stage) && (task.chunks || []).length > 0;
    el("retryFailedBtn").classList.toggle("hidden", !canRetry);

    const retranscribeBtn = el("retranscribeBtn");
    if (retranscribeBtn) {
      retranscribeBtn.classList.toggle("hidden", isActiveStage);
    }

    const hasAudio = task.duration_ms > 0;
    const hasSubtitles = (task.subtitles || []).length > 0;

    const canRetranslate =
      hasSubtitles &&
      ["completed", "partial_failed", "failed"].includes(task.stage);
    el("retranslateBtn").classList.toggle("hidden", !canRetranslate);

    const canExportVideo = state.currentTaskHasVideo && hasSubtitles;
    if (el("exportSoftVideoBtn")) el("exportSoftVideoBtn").classList.toggle("hidden", !canExportVideo);
    if (el("exportHardVideoBtn")) el("exportHardVideoBtn").classList.toggle("hidden", !canExportVideo);

    // Chunks grid (skip rebuild if unchanged)
    const chunksEl = el("chunksContainer");
    const chunksArr = task.chunks || [];
    if (chunksArr.length > 0) {
      chunksEl.classList.remove("hidden");
      const chunksSig =
        `${task.task_id}|` +
        chunksArr.map((c) => `${c.index}:${c.status}:${c.offset_ms}:${c.end_ms}:${c.error || ""}`).join(";");
      if (chunksSig !== state.lastChunksSig) {
        state.lastChunksSig = chunksSig;
        chunksEl.innerHTML = "";
        for (const c of chunksArr) {
          const pill = document.createElement("div");
          pill.className = `chunk-pill ${c.status}`;
          const label = c.status === "completed" ? "完成" : c.status === "processing" ? "处理中" : c.status === "failed" ? "失败" : "等待";
          pill.textContent = `切片 ${c.index + 1} (${formatShortMs(c.offset_ms)}-${formatShortMs(c.end_ms)}) · ${label}`;
          if (c.error) pill.title = c.error;
          chunksEl.appendChild(pill);
        }
      }
    } else {
      state.lastChunksSig = "";
      chunksEl.classList.add("hidden");
    }

    // Audio player loading (load once audio.mp3 exists)
    el("playerExportCard").classList.toggle("hidden", !(hasAudio || hasSubtitles));
    el("editorCard").classList.toggle("hidden", !hasSubtitles);

    if (hasAudio && state.audioLoadedTaskId !== task.task_id) {
      state.audioLoadedTaskId = task.task_id;
      const audio = el("audioPlayer");
      audio.src = `/api/tasks/${task.task_id}/audio`;
      audio.playbackRate = Number(el("playbackRateSelect").value || 1);
    }

    renderSubtitlesList();
    updateMascotForTask(task);
  }

  function computeSubtitlesHash(list) {
    let h = 2166136261;
    for (let i = 0; i < list.length; i++) {
      const s = list[i];
      const str = `${s.index}|${s.start_ms}|${s.end_ms}|${s.original || ""}|${s.translation || ""}`;
      for (let j = 0; j < str.length; j++) {
        h ^= str.charCodeAt(j);
        h = Math.imul(h, 16777619);
      }
    }
    return `${list.length}:${h >>> 0}`;
  }

  function renderSubtitlesList() {
    const task = state.currentTask;
    const listEl = el("subtitleList");
    const countBadge = el("subtitleCountBadge");
    if (!task || !task.subtitles || !task.subtitles.length) {
      if (state.lastSubtitlesRenderKey !== "__empty__") {
        state.lastSubtitlesRenderKey = "__empty__";
        state.lastSubtitlesContentHash = "";
        state.subtitleRowRefs.clear();
        listEl.innerHTML = "";
        countBadge.textContent = "0 条";
      }
      return;
    }

    const q = (state.searchQuery || "").trim().toLowerCase();
    const filtered = q
      ? task.subtitles.filter(
          (s) =>
            (s.original || "").toLowerCase().includes(q) ||
            (s.translation || "").toLowerCase().includes(q)
        )
      : task.subtitles;

    countBadge.textContent = q
      ? `${filtered.length} / ${task.subtitles.length} 条`
      : `${task.subtitles.length} 条`;

    const firstIdx = filtered.length ? filtered[0].index : "";
    const lastIdx = filtered.length ? filtered[filtered.length - 1].index : "";
    const renderKey = `${task.task_id}|${q}|${filtered.length}|${firstIdx}|${lastIdx}`;
    const contentHash = computeSubtitlesHash(filtered);

    // Nothing changed at all -> skip DOM work completely (0ms)
    if (renderKey === state.lastSubtitlesRenderKey && contentHash === state.lastSubtitlesContentHash) {
      return;
    }

    // Same structure (e.g. batch translation filling in translations) -> update values in-place without rebuilding DOM
    if (
      renderKey === state.lastSubtitlesRenderKey &&
      state.subtitleRowRefs.size === filtered.length
    ) {
      const activeEl = document.activeElement;
      for (const seg of filtered) {
        const ref = state.subtitleRowRefs.get(seg.index);
        if (!ref) continue;
        const origVal = seg.original || "";
        const transVal = seg.translation || "";
        if (ref.origInput !== activeEl && ref.origInput.value !== origVal) {
          ref.origInput.value = origVal;
        }
        if (ref.transInput !== activeEl && ref.transInput.value !== transVal) {
          ref.transInput.value = transVal;
        }
      }
      state.lastSubtitlesContentHash = contentHash;
      return;
    }

    state.lastSubtitlesRenderKey = renderKey;
    state.lastSubtitlesContentHash = contentHash;
    state.subtitleRowRefs.clear();
    listEl.innerHTML = "";
    const frag = document.createDocumentFragment();

    for (const seg of filtered) {
      const row = document.createElement("div");
      row.className = `subtitle-row ${state.activeCueIndex === seg.index ? "playing" : ""}`;
      row.dataset.index = String(seg.index);
      row.dataset.startMs = String(seg.start_ms);
      row.dataset.endMs = String(seg.end_ms);

      const head = document.createElement("div");
      head.className = "subtitle-row-head";

      const idxSpan = document.createElement("span");
      idxSpan.className = "cue-index";
      idxSpan.textContent = `#${seg.index}`;

      const timeBtn = document.createElement("button");
      timeBtn.type = "button";
      timeBtn.className = "time-jump-btn";
      timeBtn.title = "点击跳转到此时间点试听";
      timeBtn.textContent = `▶ ${formatMs(seg.start_ms)} → ${formatMs(seg.end_ms)}`;
      timeBtn.addEventListener("click", () => jumpAndPlay(seg.start_ms, seg.index));

      head.appendChild(idxSpan);
      head.appendChild(timeBtn);

      const fields = document.createElement("div");
      fields.className = "cue-fields";

      const origWrap = document.createElement("div");
      origWrap.className = "cue-field";
      const origLabel = document.createElement("label");
      origLabel.textContent = "原文";
      const origInput = document.createElement("textarea");
      origInput.className = "cue-textarea";
      origInput.value = seg.original || "";
      origInput.addEventListener("input", () => {
        seg.original = origInput.value;
        scheduleSaveCue(task.task_id, seg);
      });
      origWrap.appendChild(origLabel);
      origWrap.appendChild(origInput);

      const transWrap = document.createElement("div");
      transWrap.className = "cue-field";
      const transLabel = document.createElement("label");
      transLabel.textContent = "译文";
      const transInput = document.createElement("textarea");
      transInput.className = "cue-textarea";
      transInput.value = seg.translation || "";
      transInput.addEventListener("input", () => {
        seg.translation = transInput.value;
        scheduleSaveCue(task.task_id, seg);
      });
      transWrap.appendChild(transLabel);
      transWrap.appendChild(transInput);

      state.subtitleRowRefs.set(seg.index, { origInput, transInput });

      fields.appendChild(origWrap);
      fields.appendChild(transWrap);

      row.appendChild(head);
      row.appendChild(fields);
      frag.appendChild(row);
    }

    listEl.appendChild(frag);
  }

  function scheduleSaveCue(taskId, seg) {
    const key = `${taskId}:${seg.index}`;
    const indicator = el("saveIndicator");
    indicator.textContent = "保存中...";

    if (state.saveTimers.has(key)) {
      clearTimeout(state.saveTimers.get(key));
    }
    const timer = setTimeout(async () => {
      state.saveTimers.delete(key);
      try {
        await apiJson(`/api/tasks/${taskId}/subtitles/${seg.index}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            original: seg.original,
            translation: seg.translation,
          }),
        });
        indicator.textContent = "已保存";
        setTimeout(() => {
          if (indicator.textContent === "已保存") indicator.textContent = "";
        }, 1800);
      } catch (err) {
        indicator.textContent = "保存失败";
        showToast(err.message, "error");
      }
    }, 500);

    state.saveTimers.set(key, timer);
  }

  function jumpAndPlay(startMs, cueIndex) {
    const targetSec = Math.max(0, startMs / 1000);
    if (state.videoPreviewOpen && state.currentTaskHasVideo) {
      const video = el("videoPlayer");
      const audio = el("audioPlayer");
      if (audio && !audio.paused) audio.pause();
      if (video && video.src) {
        video.currentTime = targetSec;
        video.play().catch(() => {});
        updateVideoSubtitleOverlay(startMs);
      }
      highlightCue(cueIndex, false);
      return;
    }
    const audio = el("audioPlayer");
    if (!audio.src) return;
    audio.currentTime = targetSec;
    audio.play().catch(() => {});
    highlightCue(cueIndex, false);
  }

  function updateVideoSubtitleOverlay(nowMs) {
    const overlay = el("videoSubtitleOverlay");
    const transEl = el("videoOverlayTrans");
    const origEl = el("videoOverlayOrig");
    const task = state.currentTask;
    if (!overlay || !transEl || !origEl || !task || !task.subtitles) return;
    const hit = task.subtitles.find((s) => nowMs >= s.start_ms && nowMs <= s.end_ms);
    if (!hit) {
      overlay.classList.add("hidden");
      return;
    }
    const t = (hit.translation || "").trim();
    const o = (hit.original || "").trim();
    transEl.textContent = t || o;
    transEl.classList.toggle("hidden", !(t || o));
    origEl.textContent = t && o ? o : "";
    origEl.classList.toggle("hidden", !(t && o));
    overlay.classList.remove("hidden");
  }

  async function loadTaskMediaInfo(taskId) {
    state.currentTaskHasVideo = false;
    state.videoPreviewOpen = false;
    const wrap = el("videoPreviewWrap");
    const btn = el("toggleVideoPreviewBtn");
    const video = el("videoPlayer");
    if (wrap) wrap.classList.add("hidden");
    if (video) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
    state.videoLoadedTaskId = null;

    try {
      const info = await apiJson(`/api/tasks/${taskId}/media-info`);
      if (state.currentTaskId !== taskId) return;
      state.currentTaskHasVideo = Boolean(info.has_video);
      if (btn) {
        btn.classList.toggle("hidden", !state.currentTaskHasVideo);
        btn.textContent = "🎬 视频预览";
      }
      const hasSubs = Boolean(state.currentTask && (state.currentTask.subtitles || []).length > 0);
      if (el("exportSoftVideoBtn")) el("exportSoftVideoBtn").classList.toggle("hidden", !(state.currentTaskHasVideo && hasSubs));
      if (el("exportHardVideoBtn")) el("exportHardVideoBtn").classList.toggle("hidden", !(state.currentTaskHasVideo && hasSubs));
    } catch (_) {
      if (btn) btn.classList.add("hidden");
    }
  }

  function toggleVideoPreview() {
    if (!state.currentTaskId || !state.currentTaskHasVideo) return;
    const wrap = el("videoPreviewWrap");
    const btn = el("toggleVideoPreviewBtn");
    const video = el("videoPlayer");
    const audio = el("audioPlayer");
    if (!wrap || !video) return;

    state.videoPreviewOpen = !state.videoPreviewOpen;
    wrap.classList.toggle("hidden", !state.videoPreviewOpen);
    if (btn) btn.textContent = state.videoPreviewOpen ? "🔼 收起视频" : "🎬 视频预览";

    if (state.videoPreviewOpen) {
      if (audio && !audio.paused) audio.pause();
      if (state.videoLoadedTaskId !== state.currentTaskId) {
        state.videoLoadedTaskId = state.currentTaskId;
        video.src = `/api/tasks/${state.currentTaskId}/media`;
        video.playbackRate = Number(el("playbackRateSelect").value || 1);
      }
    } else {
      video.pause();
    }
  }

  async function retranscribeCurrentTask() {
    if (!state.currentTaskId) return;
    const opts = gatherTranslationOptions();
    try {
      const updated = await apiJson(`/api/tasks/${state.currentTaskId}/retranscribe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          asr_engine: opts.asr_engine,
          whisper_model: opts.whisper_model,
          whisper_language: opts.whisper_language,
          whisper_device: opts.whisper_device,
          translation_provider: opts.translation_provider,
          translation_base_url: opts.translation_base_url,
          model: opts.model,
          concurrency: opts.concurrency,
        }),
      });
      renderTask(updated);
      subscribeTaskEvents(updated.task_id);
      showToast("已清空旧听写缓存，开始使用当前设置重新听写", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function execFindReplace() {
    if (!state.currentTaskId) return;
    const findVal = (el("findInput").value || "").trim();
    if (!findVal) {
      showToast("请输入要查找的关键词", "error");
      return;
    }
    const replaceVal = el("replaceInput").value || "";
    const field = el("replaceFieldSelect").value || "translation";
    try {
      const res = await apiJson(`/api/tasks/${state.currentTaskId}/subtitles/replace`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          find: findVal,
          replace: replaceVal,
          field,
          case_sensitive: false,
        }),
      });
      renderTask(res.task);
      showToast(
        res.replaced_count > 0
          ? `已完成批量替换，共替换 ${res.replaced_count} 处`
          : `未找到包含「${findVal}」的字幕`,
        res.replaced_count > 0 ? "success" : "info"
      );
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function exportVideoWithSubtitles(burnMode) {
    if (!state.currentTaskId) return;
    const btn = el(burnMode === "hard" ? "exportHardVideoBtn" : "exportSoftVideoBtn");
    const origText = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = burnMode === "hard" ? "🔥 压制中..." : "🎬 封装中...";
    }
    try {
      const res = await apiJson(`/api/tasks/${state.currentTaskId}/export-video`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          burn_mode: burnMode,
          container: burnMode === "hard" ? "mp4" : "mkv",
          mode: el("exportModeSelect").value || "bilingual_trans_first",
        }),
      });
      state.lastVideoExportDir = res.output_dir;
      const bar = el("videoExportResultBar");
      const txt = el("videoExportResultText");
      if (bar && txt) {
        txt.textContent = `✅ 已生成带字幕视频：${res.output_path} (${formatBytes(res.size_bytes)})`;
        bar.classList.remove("hidden");
      }
      showToast(`已生成带字幕视频：${res.filename}`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = origText;
      }
    }
  }

  async function refreshCacheStats() {
    const btn = el("cleanupCacheBtn");
    if (!btn) return;
    try {
      const stats = await apiJson("/api/system/cache-stats");
      if (stats.cleanable_bytes > 1024 * 1024) {
        btn.textContent = `🧹 清理缓存 (${formatBytes(stats.cleanable_bytes)})`;
      } else {
        btn.textContent = "🧹 清理缓存";
      }
    } catch (_) {}
  }

  async function cleanupMediaCache() {
    try {
      const res = await apiJson("/api/system/cleanup-cache", { method: "POST" });
      if (res.freed_bytes > 0) {
        showToast(
          `已清理 ${res.cleaned_tasks} 个已完成任务的临时音视频，释放 ${formatBytes(res.freed_bytes)}（所有字幕记录已完整保留）`,
          "success"
        );
      } else {
        showToast("当前没有可清理的已完成任务临时媒体缓存", "info");
      }
      await refreshCacheStats();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function highlightCue(cueIndex, autoScroll = true) {
    if (state.activeCueIndex === cueIndex) return;
    state.activeCueIndex = cueIndex;

    const listEl = el("subtitleList");
    listEl.querySelectorAll(".subtitle-row.playing").forEach((n) => n.classList.remove("playing"));
    if (cueIndex === null) return;

    const target = listEl.querySelector(`.subtitle-row[data-index="${cueIndex}"]`);
    if (target) {
      target.classList.add("playing");
      if (autoScroll && el("followPlayCheck").checked) {
        // Scroll ONLY inside #subtitleList; never hijack outer page/window scroll
        const targetTop = target.offsetTop;
        const targetBottom = targetTop + target.offsetHeight;
        const viewTop = listEl.scrollTop;
        const viewBottom = viewTop + listEl.clientHeight;
        if (targetTop < viewTop || targetBottom > viewBottom) {
          const centered = Math.max(0, targetTop - Math.floor((listEl.clientHeight - target.offsetHeight) / 2));
          listEl.scrollTo({ top: centered, behavior: "smooth" });
        }
      }
    }
  }

  // ---- Retry & Retranslate & Export ----
  async function retryFailedChunks() {
    if (!state.currentTaskId) return;
    const opts = gatherTranslationOptions();
    try {
      const updated = await apiJson(`/api/tasks/${state.currentTaskId}/retry`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          asr_engine: opts.asr_engine,
          whisper_model: opts.whisper_model,
          whisper_language: opts.whisper_language,
          whisper_device: opts.whisper_device,
          translation_provider: opts.translation_provider,
          translation_base_url: opts.translation_base_url,
          model: opts.model,
          concurrency: opts.concurrency,
        }),
      });
      renderTask(updated);
      subscribeTaskEvents(updated.task_id);
      showToast("已开始继续处理未完成部分（已完成的听写与译文直接复用本地缓存）", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function retranslateSubtitles() {
    if (!state.currentTaskId) return;
    const opts = gatherTranslationOptions();
    try {
      const updated = await apiJson(`/api/tasks/${state.currentTaskId}/retranslate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(opts),
      });
      renderTask(updated);
      subscribeTaskEvents(updated.task_id);
      showToast(`已启动纯文本重译（目标：${opts.target_language} / ${opts.translation_style}）`, "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function triggerExport(format) {
    if (!state.currentTaskId) return;
    const mode = el("exportModeSelect").value || "bilingual_trans_first";
    const url = `/api/tasks/${state.currentTaskId}/export?format=${encodeURIComponent(format)}&mode=${encodeURIComponent(mode)}`;
    const link = document.createElement("a");
    link.href = url;
    link.download = "";
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  function exportBatchZip() {
    const exportable = state.lastTasksList.filter((t) => t.subtitle_count > 0);
    if (!exportable.length) {
      showToast("暂无可导出的已完成字幕任务", "info");
      return;
    }
    const format = el("batchZipFormatSelect").value || "srt";
    const mode = el("exportModeSelect").value || "bilingual_trans_first";
    let url = `/api/batch/export-zip?format=${encodeURIComponent(format)}&mode=${encodeURIComponent(mode)}`;
    if (state.selectedExportTaskIds.size > 0) {
      url += `&task_ids=${encodeURIComponent(Array.from(state.selectedExportTaskIds).join(","))}`;
    }
    const link = document.createElement("a");
    link.href = url;
    link.download = "";
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  // ---- Batch Export Modal ----
  function renderModalTaskList() {
    const listEl = el("modalExportTaskList");
    const exportable = state.lastTasksList.filter((t) => t.subtitle_count > 0);
    updateSelectionCounters();

    if (!exportable.length) {
      listEl.innerHTML = '<div class="empty-muted">暂无可导出的已完成字幕任务</div>';
      return;
    }

    listEl.innerHTML = "";
    for (const item of exportable) {
      const row = document.createElement("div");
      row.className = "pending-file-item";

      const label = document.createElement("label");
      label.className = "pending-file-label";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = state.selectedExportTaskIds.has(item.task_id);
      cb.addEventListener("change", () => {
        if (cb.checked) {
          state.selectedExportTaskIds.add(item.task_id);
        } else {
          state.selectedExportTaskIds.delete(item.task_id);
        }
        updateSelectionCounters();
        syncHistoryCheckboxes();
      });

      const nameSpan = document.createElement("span");
      nameSpan.className = "pending-file-name";
      nameSpan.textContent = item.original_filename;
      nameSpan.title = item.original_filename;

      const metaSpan = document.createElement("span");
      metaSpan.className = "pending-file-size";
      const dur = item.duration_ms ? `${formatShortMs(item.duration_ms)} · ` : "";
      metaSpan.textContent = `${dur}${item.subtitle_count} 条`;

      label.appendChild(cb);
      label.appendChild(nameSpan);
      label.appendChild(metaSpan);
      row.appendChild(label);
      listEl.appendChild(row);
    }
  }

  function syncHistoryCheckboxes() {
    refreshTaskHistory();
  }

  async function openBatchExportModal() {
    await refreshTaskHistory();
    const exportable = state.lastTasksList.filter((t) => t.subtitle_count > 0);
    if (state.selectedExportTaskIds.size === 0 && exportable.length > 0) {
      for (const t of exportable) {
        state.selectedExportTaskIds.add(t.task_id);
      }
      refreshTaskHistory();
    }

    try {
      const resp = await fetch("/api/batch/default-export-dir");
      if (resp.ok) {
        const data = await resp.json();
        if (data && data.default_output_dir) {
          state.defaultExportDir = data.default_output_dir;
        }
      }
    } catch (_) {}

    if (!el("modalExportDirInput").value.trim()) {
      el("modalExportDirInput").value = state.defaultExportDir;
    }
    el("modalExportModeSelect").value = el("exportModeSelect").value || "bilingual_trans_first";
    el("modalExportResultBar").classList.add("hidden");

    renderModalTaskList();
    el("batchExportModal").classList.remove("hidden");
  }

  function closeBatchExportModal() {
    el("batchExportModal").classList.add("hidden");
  }

  function getModalSelectedFormats() {
    return Array.from(document.querySelectorAll(".modal-fmt-check:checked")).map((c) => c.value);
  }

  function downloadBatchZipFromModal() {
    const taskIds = Array.from(state.selectedExportTaskIds);
    if (!taskIds.length) {
      showToast("请至少选择一个要导出的任务", "error");
      return;
    }
    const formats = getModalSelectedFormats();
    if (!formats.length) {
      showToast("请至少选择一种字幕格式", "error");
      return;
    }

    const mode = el("modalExportModeSelect").value || "bilingual_trans_first";
    let url = `/api/batch/export-zip?format=${encodeURIComponent(formats[0])}&mode=${encodeURIComponent(mode)}&task_ids=${encodeURIComponent(taskIds.join(","))}`;
    if (formats.length > 1) {
      url += `&formats=${encodeURIComponent(formats.join(","))}`;
    }

    const link = document.createElement("a");
    link.href = url;
    link.download = "";
    document.body.appendChild(link);
    link.click();
    link.remove();
    showToast(`正在下载 ${taskIds.length} 个任务的字幕压缩包`, "success");
  }

  async function exportBatchToLocalFolder() {
    const taskIds = Array.from(state.selectedExportTaskIds);
    if (!taskIds.length) {
      showToast("请至少选择一个要导出的任务", "error");
      return;
    }
    const formats = getModalSelectedFormats();
    if (!formats.length) {
      showToast("请至少选择一种字幕格式", "error");
      return;
    }

    const outputDir = (el("modalExportDirInput").value || "").trim() || state.defaultExportDir;
    const mode = el("modalExportModeSelect").value || "bilingual_trans_first";
    const btn = el("modalExportFolderBtn");
    btn.disabled = true;
    btn.textContent = "导出中...";

    try {
      const resp = await fetch("/api/batch/export-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          task_ids: taskIds,
          formats,
          mode,
          output_dir: outputDir,
        }),
      });
      if (resp.status === 404) {
        throw new Error("请先重启一次 start.bat 以启用直接导出文件夹接口（或点击上方“打包下载 .ZIP”）");
      }
      if (!resp.ok) {
        let msg = `导出失败 (${resp.status})`;
        try {
          const body = await resp.json();
          if (body && body.detail) msg = body.detail;
        } catch (_) {}
        throw new Error(msg);
      }

      const data = await resp.json();
      state.lastExportedDir = data.output_dir;
      el("modalExportDirInput").value = data.output_dir;
      el("modalExportResultText").textContent = `已导出 ${data.file_count} 个字幕文件到：${data.output_dir}`;
      el("modalExportResultBar").classList.remove("hidden");
      showToast(`已成功导出 ${data.file_count} 个字幕文件到本地目录`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "导出到文件夹";
    }
  }

  async function openExportedLocalFolder() {
    const targetDir = state.lastExportedDir || (el("modalExportDirInput").value || "").trim();
    if (!targetDir) return;
    try {
      await apiJson("/api/batch/open-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: targetDir }),
      });
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function cancelCurrentTask() {
    if (!state.currentTaskId) return;
    try {
      const updated = await apiJson(`/api/tasks/${state.currentTaskId}/cancel`, {
        method: "POST",
      });
      renderTask(updated);
      await Promise.all([refreshTaskHistory(), refreshQueueStatus()]);
      showToast("任务已取消", "info");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---- Event Bindings ----
  function bindEvents() {
    el("copyWingetBtn").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText("winget install Gyan.FFmpeg");
        showToast("已复制安装命令：winget install Gyan.FFmpeg", "success");
      } catch (_) {
        showToast("请手动复制：winget install Gyan.FFmpeg", "info");
      }
    });

    el("recheckFfmpegBtn").addEventListener("click", async () => {
      await checkSystemStatus();
      showToast("已完成 FFmpeg 状态检测", "info");
    });

    el("toggleKeyBtn").addEventListener("click", () => {
      const input = el("apiKeyInput");
      const isPwd = input.type === "password";
      input.type = isPwd ? "text" : "password";
      el("toggleKeyBtn").textContent = isPwd ? "隐藏" : "显示";
    });

    el("saveConfigBtn").addEventListener("click", saveConfig);
    el("refreshModelsBtn").addEventListener("click", () => loadModels(true));

    if (el("asrEngineSelect")) {
      el("asrEngineSelect").addEventListener("change", () => {
        syncEngineAndProviderUi(false);
      });
    }
    if (el("whisperModelSelect")) {
      el("whisperModelSelect").addEventListener("change", renderWhisperModelState);
    }
    if (el("downloadWhisperModelBtn")) {
      el("downloadWhisperModelBtn").addEventListener("click", triggerWhisperModelDownload);
    }
    if (el("translationProviderSelect")) {
      el("translationProviderSelect").addEventListener("change", () => {
        el("apiKeyInput").value = "";
        if (el("translationBaseUrlInput")) el("translationBaseUrlInput").value = "";
        syncEngineAndProviderUi(true);
      });
    }

    el("modelSelect").addEventListener("change", () => {
      const val = el("modelSelect").value;
      if (val !== "__custom__") {
        el("modelCustomInput").value = val;
      } else {
        el("modelCustomInput").focus();
      }
    });

    el("modelCustomInput").addEventListener("input", () => {
      const val = el("modelCustomInput").value.trim();
      const opts = Array.from(el("modelSelect").options).map((o) => o.value);
      el("modelSelect").value = opts.includes(val) ? val : "__custom__";
    });

    el("targetLangSelect").addEventListener("change", () => {
      el("targetLangCustom").classList.toggle("hidden", el("targetLangSelect").value !== "__custom__");
    });

    el("styleSelect").addEventListener("change", () => {
      el("styleCustom").classList.toggle("hidden", el("styleSelect").value !== "__custom__");
    });

    // Mode tabs
    document.querySelectorAll(".mode-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchImportMode(btn.dataset.mode));
    });

    // Drop zone (Multi-file)
    const dropZone = el("dropZone");
    const fileInput = el("fileInput");

    dropZone.addEventListener("click", () => pickMultiFilesNative());
    dropZone.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        pickMultiFilesNative();
      }
    });
    dropZone.addEventListener("dragover", (ev) => {
      ev.preventDefault();
      dropZone.classList.add("drag-over");
    });
    dropZone.addEventListener("dragleave", () => {
      dropZone.classList.remove("drag-over");
    });
    dropZone.addEventListener("drop", (ev) => {
      ev.preventDefault();
      dropZone.classList.remove("drag-over");
      const files = ev.dataTransfer && ev.dataTransfer.files;
      if (files && files.length) addPendingFiles(files);
    });

    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files.length) {
        addPendingFiles(fileInput.files);
        fileInput.value = "";
      }
    });

    el("clearPendingFilesBtn").addEventListener("click", () => {
      state.pendingFiles = [];
      renderPendingFiles();
    });

    if (el("pickLocalFolderBtn")) {
      el("pickLocalFolderBtn").addEventListener("click", pickAndScanLocalFolder);
    }
    if (el("pickExportDirBtn")) {
      el("pickExportDirBtn").addEventListener("click", pickBatchExportFolder);
    }
    if (el("glossaryPresetSelect")) {
      el("glossaryPresetSelect").addEventListener("change", applySelectedGlossaryPreset);
    }
    if (el("toggleSavePresetBtn")) {
      el("toggleSavePresetBtn").addEventListener("click", () => {
        const bar = el("savePresetBar");
        bar.classList.toggle("hidden");
        if (!bar.classList.contains("hidden")) {
          el("presetNameInput").focus();
        }
      });
    }
    if (el("cancelSavePresetBtn")) {
      el("cancelSavePresetBtn").addEventListener("click", () => {
        el("savePresetBar").classList.add("hidden");
      });
    }
    if (el("confirmSavePresetBtn")) {
      el("confirmSavePresetBtn").addEventListener("click", saveCurrentGlossaryAsPreset);
    }
    if (el("presetNameInput")) {
      el("presetNameInput").addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          saveCurrentGlossaryAsPreset();
        }
      });
    }
    if (el("deleteGlossaryPresetBtn")) {
      el("deleteGlossaryPresetBtn").addEventListener("click", deleteSelectedGlossaryPreset);
    }

    el("scanLocalBtn").addEventListener("click", scanLocalFolder);
    el("localPathInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        scanLocalFolder();
      }
    });
    el("selectAllScannedBtn").addEventListener("click", () => {
      el("scannedFilesList").querySelectorAll("input[type='checkbox']").forEach((cb) => {
        cb.checked = true;
      });
      updateLocalImportBtn();
    });
    el("unselectAllScannedBtn").addEventListener("click", () => {
      el("scannedFilesList").querySelectorAll("input[type='checkbox']").forEach((cb) => {
        cb.checked = false;
      });
      updateLocalImportBtn();
    });
    el("importLocalBtn").addEventListener("click", importLocalBatch);

    el("startTaskBtn").addEventListener("click", uploadAndStartTask);
    el("refreshTasksBtn").addEventListener("click", () => {
      refreshTaskHistory();
      refreshQueueStatus();
    });
    el("pauseResumeQueueBtn").addEventListener("click", togglePauseQueue);
    el("retryAllFailedBtn").addEventListener("click", retryAllFailed);
    el("exportBatchZipBtn").addEventListener("click", exportBatchZip);

    // Batch Export Selection & Modal
    el("historySelectAllBtn").addEventListener("click", () => {
      for (const t of state.lastTasksList) {
        if (t.subtitle_count > 0) state.selectedExportTaskIds.add(t.task_id);
      }
      refreshTaskHistory();
    });
    el("historyClearSelectBtn").addEventListener("click", () => {
      state.selectedExportTaskIds.clear();
      refreshTaskHistory();
    });
    el("openBatchExportTopBtn").addEventListener("click", openBatchExportModal);
    el("openBatchExportSidebarBtn").addEventListener("click", openBatchExportModal);
    el("openBatchExportToolbarBtn").addEventListener("click", openBatchExportModal);
    el("closeBatchModalBtn").addEventListener("click", closeBatchExportModal);
    el("batchExportModal").addEventListener("click", (ev) => {
      if (ev.target === el("batchExportModal")) closeBatchExportModal();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !el("batchExportModal").classList.contains("hidden")) {
        closeBatchExportModal();
      }
    });

    el("modalSelectAllBtn").addEventListener("click", () => {
      for (const t of state.lastTasksList) {
        if (t.subtitle_count > 0) state.selectedExportTaskIds.add(t.task_id);
      }
      renderModalTaskList();
      refreshTaskHistory();
    });
    el("modalInvertSelectBtn").addEventListener("click", () => {
      for (const t of state.lastTasksList) {
        if (t.subtitle_count <= 0) continue;
        if (state.selectedExportTaskIds.has(t.task_id)) {
          state.selectedExportTaskIds.delete(t.task_id);
        } else {
          state.selectedExportTaskIds.add(t.task_id);
        }
      }
      renderModalTaskList();
      refreshTaskHistory();
    });
    el("modalSelectNoneBtn").addEventListener("click", () => {
      state.selectedExportTaskIds.clear();
      renderModalTaskList();
      refreshTaskHistory();
    });
    el("modalDownloadZipBtn").addEventListener("click", downloadBatchZipFromModal);
    el("modalExportFolderBtn").addEventListener("click", exportBatchToLocalFolder);
    el("modalOpenFolderBtn").addEventListener("click", openExportedLocalFolder);
    el("cancelTaskBtn").addEventListener("click", cancelCurrentTask);
    el("retryFailedBtn").addEventListener("click", retryFailedChunks);
    if (el("retranscribeBtn")) el("retranscribeBtn").addEventListener("click", retranscribeCurrentTask);
    el("retranslateBtn").addEventListener("click", retranslateSubtitles);

    if (el("cleanupCacheBtn")) el("cleanupCacheBtn").addEventListener("click", cleanupMediaCache);
    if (el("toggleVideoPreviewBtn")) el("toggleVideoPreviewBtn").addEventListener("click", toggleVideoPreview);
    if (el("toggleFindReplaceBtn")) {
      el("toggleFindReplaceBtn").addEventListener("click", () => {
        el("findReplaceBar").classList.toggle("hidden");
        if (!el("findReplaceBar").classList.contains("hidden")) {
          el("findInput").focus();
        }
      });
    }
    if (el("execFindReplaceBtn")) el("execFindReplaceBtn").addEventListener("click", execFindReplace);
    if (el("exportSoftVideoBtn")) {
      el("exportSoftVideoBtn").addEventListener("click", () => exportVideoWithSubtitles("soft"));
    }
    if (el("exportHardVideoBtn")) {
      el("exportHardVideoBtn").addEventListener("click", () => exportVideoWithSubtitles("hard"));
    }
    if (el("openVideoExportDirBtn")) {
      el("openVideoExportDirBtn").addEventListener("click", async () => {
        if (!state.lastVideoExportDir) return;
        try {
          await apiJson("/api/batch/open-folder", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: state.lastVideoExportDir }),
          });
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    }

    el("playbackRateSelect").addEventListener("change", () => {
      const rate = Number(el("playbackRateSelect").value || 1);
      el("audioPlayer").playbackRate = rate;
      if (el("videoPlayer")) el("videoPlayer").playbackRate = rate;
    });

    el("audioPlayer").addEventListener("timeupdate", () => {
      const task = state.currentTask;
      if (!task || !task.subtitles || !task.subtitles.length) return;
      const nowMs = el("audioPlayer").currentTime * 1000;
      const hit = task.subtitles.find((s) => nowMs >= s.start_ms && nowMs <= s.end_ms);
      highlightCue(hit ? hit.index : null, true);
    });

    if (el("videoPlayer")) {
      el("videoPlayer").addEventListener("timeupdate", () => {
        const task = state.currentTask;
        if (!task || !task.subtitles || !task.subtitles.length) return;
        const nowMs = el("videoPlayer").currentTime * 1000;
        const hit = task.subtitles.find((s) => nowMs >= s.start_ms && nowMs <= s.end_ms);
        highlightCue(hit ? hit.index : null, true);
        updateVideoSubtitleOverlay(nowMs);
      });
    }

    el("subtitleSearchInput").addEventListener("input", () => {
      state.searchQuery = el("subtitleSearchInput").value;
      renderSubtitlesList();
    });

    document.querySelectorAll(".export-btn").forEach((btn) => {
      btn.addEventListener("click", () => triggerExport(btn.dataset.format));
    });

    const themeBtn = el("themeToggleBtn");
    if (themeBtn) {
      themeBtn.addEventListener("click", toggleTheme);
    }

    const openBrowserBtn = el("openInBrowserBtn");
    if (openBrowserBtn) {
      openBrowserBtn.addEventListener("click", async () => {
        try {
          await apiJson("/api/system/open-browser", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url: window.location.origin }),
          });
          showToast("已在系统默认浏览器中打开", "info");
        } catch (err) {
          window.open(window.location.href, "_blank");
        }
      });
    }

    const avatar = el("mascotAvatar");
    if (avatar) {
      avatar.addEventListener("click", () => {
        avatar.classList.remove("wiggle");
        void avatar.offsetWidth;
        avatar.classList.add("wiggle");
        setMascotSpeech(POKE_LINES[pokeIndex % POKE_LINES.length]);
        pokeIndex += 1;
      });
    }

    const changeMascotBtn = el("changeMascotBtn");
    const customMascotInput = el("customMascotInput");
    const resetMascotBtn = el("resetMascotBtn");
    if (changeMascotBtn && customMascotInput) {
      changeMascotBtn.addEventListener("click", () => customMascotInput.click());
      customMascotInput.addEventListener("change", async () => {
        const file = customMascotInput.files && customMascotInput.files[0];
        if (!file) return;
        try {
          await idbSetCustomMascot(file);
          applyMascotUrl(URL.createObjectURL(file), true);
          setMascotSpeech("哇~ 换上新立绘啦！好看吗？✨");
          showToast("已更换本地看板娘立绘", "success");
        } catch (err) {
          showToast("保存立绘失败：" + err.message, "error");
        } finally {
          customMascotInput.value = "";
        }
      });
    }
    if (resetMascotBtn) {
      resetMascotBtn.addEventListener("click", async () => {
        await idbDeleteCustomMascot();
        applyMascotUrl(DEFAULT_MASCOT_URL, false);
        setMascotSpeech("🌸 已恢复默认猫耳看板娘喵~");
        showToast("已恢复默认看板娘", "info");
      });
    }
  }

  async function init() {
    initTheme();
    bindEvents();
    await loadCustomMascot();
    await Promise.all([
      checkSystemStatus(),
      checkWhisperStatus(),
      refreshCacheStats(),
      loadConfig(),
      loadGlossaryPresets(),
      refreshTaskHistory(),
      refreshQueueStatus(),
    ]);
  }

  init();
})();
