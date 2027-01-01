(() => {
  "use strict";

  const PROFILE_MODELS = {
    fast: {
      label: "⚡ Быстро",
      models: ["bs_roformer_instrumental_resurrection_unwa.ckpt"],
      overlap: null,
    },
    balanced: {
      label: "⚖️ Баланс",
      models: ["bs_roformer_vocals_gabox.ckpt"],
      overlap: 2,
    },
    quality: {
      label: "💎 Качество",
      models: ["mel_band_roformer_instrumental_becruily.ckpt"],
      overlap: null,
    },
  };

  const MAX_FILE_BYTES = 300 * 1024 * 1024;
  const YT_HOSTS = new Set([
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
  ]);
  const DEFAULT_API_URL =
    (window.VR_CONFIG && window.VR_CONFIG.apiUrl) || "";

  const $ = (id) => document.getElementById(id);

  const telegramWebApp =
    window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const telegramInitData =
    telegramWebApp && typeof telegramWebApp.initData === "string"
      ? telegramWebApp.initData
      : "";
  const isTelegramWebApp = Boolean(telegramInitData);

  const state = {
    source: "file",
    profile: "fast",
    file: null,
    jobId: null,
    jobActive: false,
    pollToken: 0,
    wantVocals: false,
    resultUrls: {},
    lastJob: null,
    resultLoading: false,
    resultAbort: null,
    activeStem: "minus",
    vocalsKind: null,
    vocalsPromise: null,
    vocalsAbort: null,
    vocalsFlacAbort: null,
    vocalsLoading: false,
    vocalsFlacLoading: false,
  };

  const RECENT_JOB_KEY = "vr_recent_job";

  function readRememberedJob() {
    try {
      const raw = localStorage.getItem(RECENT_JOB_KEY);
      if (!raw) return null;
      const data = JSON.parse(raw);
      if (!data || typeof data.id !== "string" || !/^[0-9a-f]{8,32}$/.test(data.id)) {
        return null;
      }
      return data;
    } catch {
      return null;
    }
  }

  function rememberJob(job) {
    try {
      const prev = readRememberedJob() || {};
      const data = {
        id: job.id || prev.id,
        title: job.title || prev.title || "track",
        wantVocals:
          job.wantVocals !== undefined ? Boolean(job.wantVocals) : Boolean(prev.wantVocals),
        ts: job.ts || Date.now(),
      };
      if (data.id) localStorage.setItem(RECENT_JOB_KEY, JSON.stringify(data));
    } catch {
      /* localStorage недоступен */
    }
  }

  function clearRememberedJob() {
    try {
      localStorage.removeItem(RECENT_JOB_KEY);
    } catch {
      /* ignore */
    }
  }

  // ---------- хранилище настроек ----------

  function getApiUrl() {
    try {
      return (localStorage.getItem("vr_api_url") || DEFAULT_API_URL).replace(/\/+$/, "");
    } catch {
      return DEFAULT_API_URL.replace(/\/+$/, "");
    }
  }

  function getToken() {
    try {
      return localStorage.getItem("vr_api_token") || "";
    } catch {
      return "";
    }
  }

  function saveSettings(url, token) {
    try {
      localStorage.setItem("vr_api_url", url);
      localStorage.setItem("vr_api_token", token);
    } catch {
      /* приватный режим — работаем без сохранения */
    }
  }

  function hasAuth() {
    return Boolean(getToken() || telegramInitData);
  }

  function authErrorText() {
    if (isTelegramWebApp) {
      return (
        "Не удалось подтвердить вход через Telegram. " +
        "Закройте и откройте приложение заново из бота."
      );
    }
    return "Требуется токен доступа (не указан или неверный).";
  }

  // ---------- сеть ----------

  async function apiFetch(path, options = {}, overrides = {}) {
    const base = (overrides.apiUrl || getApiUrl()).replace(/\/+$/, "");
    const token = overrides.token !== undefined ? overrides.token : getToken();
    const headers = new Headers(options.headers || {});
    if (token && !headers.has("X-Web-Token")) headers.set("X-Web-Token", token);
    if (telegramInitData && !headers.has("X-Telegram-Init-Data")) {
      headers.set("X-Telegram-Init-Data", telegramInitData);
    }

    let resp;
    const { timeoutMs, ...fetchOptions } = options;
    const externalSignal = fetchOptions.signal || null;
    const controller = externalSignal ? null : new AbortController();
    const timeout = controller
      ? setTimeout(() => controller.abort(), Number(timeoutMs) || 20000)
      : null;
    try {
      resp = await fetch(base + path, {
        ...fetchOptions,
        headers,
        signal: externalSignal || (controller ? controller.signal : undefined),
      });
    } catch (e) {
      if (e && e.name === "AbortError") {
        const err = new Error(
          externalSignal
            ? "Загрузка отменена"
            : "Превышено время ожидания ответа сервера"
        );
        err.name = "AbortError";
        throw err;
      }
      throw new Error("Сервер недоступен. Проверьте подключение к интернету и адрес API.");
    } finally {
      if (timeout) clearTimeout(timeout);
    }

    const ct = resp.headers.get("content-type") || "";
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      if (ct.includes("application/json")) {
        try {
          const payload = await resp.json();
          if (payload && payload.error) msg = payload.error;
        } catch {
          /* ignore */
        }
      }
      if (resp.status === 401) {
        msg = telegramInitData && !token
          ? authErrorText()
          : "Требуется токен доступа (не указан или неверный).";
      } else if (resp.status === 403) {
        msg = "Доступ запрещён: проверьте токен доступа.";
      }
      const err = new Error(msg);
      err.status = resp.status;
      throw err;
    }

    if (ct.includes("application/json")) {
      try {
        return { resp, data: await resp.json() };
      } catch {
        return { resp, data: null };
      }
    }
    return { resp, data: null };
  }

  async function ping(silent = false) {
    if (!hasAuth()) {
      setConn("warn", "Нужен токен");
      return false;
    }
    if (!silent) setConn("", "Проверка…");
    try {
      const { data } = await apiFetch("/api/web/ping");
      const text = data && data.worker_online ? "GPU на связи" : "Сервер на связи";
      setConn("ok", text);
      const pill = $("openSettings");
      if (pill && data) {
        pill.title = `Очередь: ${data.pending || 0} · в работе: ${data.running || 0} · нажмите для настроек`;
      }
      return true;
    } catch (e) {
      const badToken = e.status === 401 || e.status === 403;
      setConn("err", badToken ? "Неверный токен" : "Сервер недоступен");
      if (!silent) setSettingsStatus(e.message, "err");
      return false;
    }
  }

  function setConn(kind, text) {
    const dot = $("connDot");
    dot.className = "dot" + (kind ? " " + kind : "");
    $("connText").textContent = text;
  }

  async function responseToBlobWithProgress(resp, onProgress) {
    const total = Number(resp.headers.get("content-length")) || 0;
    if (!resp.body || typeof resp.body.getReader !== "function") {
      const blob = await resp.blob();
      if (onProgress) onProgress(blob.size, blob.size || total);
      return blob;
    }
    const reader = resp.body.getReader();
    const chunks = [];
    let loaded = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value && value.byteLength) {
        chunks.push(value);
        loaded += value.byteLength;
        if (onProgress) onProgress(loaded, total);
      }
    }
    const type = resp.headers.get("content-type") || "application/octet-stream";
    return new Blob(chunks, { type });
  }

  async function fetchResultBlobWithProgress(jobId, kind, options = {}) {
    const { onProgress, onRetry, signal, attempts = 3 } = options;
    let lastErr = null;
    for (let attempt = 1; attempt <= attempts; attempt += 1) {
      if (signal && signal.aborted) {
        const err = new Error("Загрузка отменена");
        err.name = "AbortError";
        throw err;
      }
      const ctrl = new AbortController();
      let abortedByExternal = false;
      let idleTimer = null;
      const externalAbort = () => {
        abortedByExternal = true;
        ctrl.abort();
      };
      if (signal) signal.addEventListener("abort", externalAbort, { once: true });
      const keepAlive = () => {
        if (idleTimer) clearTimeout(idleTimer);
        idleTimer = setTimeout(() => ctrl.abort(), 45000);
      };
      keepAlive();
      try {
        const { resp } = await apiFetch(`/api/web/jobs/${jobId}/result/${kind}`, {
          signal: ctrl.signal,
        });
        return await responseToBlobWithProgress(resp, (loaded, total) => {
          keepAlive();
          if (onProgress) onProgress(loaded, total);
        });
      } catch (e) {
        if (abortedByExternal) {
          const err = new Error("Загрузка отменена");
          err.name = "AbortError";
          throw err;
        }
        if (e && e.name === "AbortError") {
          lastErr = new Error("превышено время ожидания загрузки");
        } else {
          lastErr = e || new Error("Не удалось загрузить файл");
        }
        const status = lastErr && lastErr.status;
        if (status === 401 || status === 403 || status === 404) throw lastErr;
        if (attempt < attempts) {
          if (onRetry) onRetry(attempt, lastErr);
          await sleep(1500 * attempt);
          continue;
        }
        throw lastErr;
      } finally {
        if (idleTimer) clearTimeout(idleTimer);
        if (signal) signal.removeEventListener("abort", externalAbort);
      }
    }
    throw lastErr || new Error("Не удалось загрузить файл");
  }

  function uploadInput(jobId, file, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", `${getApiUrl()}/api/web/jobs/${jobId}/input`);
      const token = getToken();
      if (token) xhr.setRequestHeader("X-Web-Token", token);
      if (telegramInitData) xhr.setRequestHeader("X-Telegram-Init-Data", telegramInitData);
      const asciiName = file.name.replace(/[^\x20-\x7e]/g, "_") || "input.wav";
      xhr.setRequestHeader("X-Filename", asciiName);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable && typeof onProgress === "function") {
          onProgress(e.loaded, e.total);
        }
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve();
          return;
        }
        let msg = `HTTP ${xhr.status}`;
        try {
          const data = JSON.parse(xhr.responseText);
          if (data && data.error) msg = data.error;
        } catch {
          /* ignore */
        }
        if (xhr.status === 401) {
          msg = telegramInitData && !token ? authErrorText() : "Требуется токен доступа (не указан или неверный).";
        } else if (xhr.status === 403) {
          msg = "Доступ запрещён: проверьте токен доступа.";
        }
        const err = new Error(msg);
        err.status = xhr.status;
        reject(err);
      };
      xhr.onerror = () => reject(new Error("Сеть: не удалось загрузить файл на сервер."));
      xhr.onabort = () => reject(new Error("Загрузка файла отменена."));
      xhr.ontimeout = () => reject(new Error("Превышено время загрузки файла на сервер."));
      xhr.timeout = 30 * 60 * 1000;
      xhr.send(file);
    });
  }

  // ---------- утилиты ----------

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 Б";
    if (bytes < 1024) return `${bytes} Б`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`;
  }

  function formatDuration(totalSeconds) {
    const s = Math.max(0, Math.round(totalSeconds));
    if (s < 60) return `${s} с`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return rem ? `${m} мин ${rem} с` : `${m} мин`;
  }

  function safeFileName(name) {
    const cleaned = String(name || "track")
      .replace(/[\\/:*?"<>|]+/g, "_")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 80);
    return cleaned || "track";
  }

  function triggerDownload(url, filename) {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function normalizeUrl(value) {
    let v = String(value || "").trim();
    if (!v) return "";
    if (!/^https?:\/\//i.test(v)) v = "https://" + v;
    try {
      const u = new URL(v);
      if (u.protocol !== "http:" && u.protocol !== "https:") return "";
      return u.origin + u.pathname.replace(/\/+$/, "");
    } catch {
      return "";
    }
  }

  function validateYouTubeUrl(value) {
    try {
      const u = new URL(value.trim());
      if (u.protocol !== "http:" && u.protocol !== "https:") return false;
      return YT_HOSTS.has(u.hostname.toLowerCase());
    } catch {
      return false;
    }
  }

  function showFormError(text) {
    const el = $("formError");
    if (!text) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.textContent = text;
    el.hidden = false;
  }

  function cleanError(text) {
    return String(text || "Неизвестная ошибка")
      .replace(/<[^>]+>/g, " ")
      .replace(/[ \t]+/g, " ")
      .replace(/\n\s*\n+/g, "\n\n")
      .trim()
      .slice(0, 2000);
  }

  function formatJobError(raw) {
    const message = cleanError(raw);
    const low = message.toLowerCase();
    if (
      (low.includes("403") &&
        (low.includes("youtube") ||
          low.includes("download video") ||
          low.includes("forbidden"))) ||
      low.includes("sign in to confirm")
    ) {
      return (
        `${message}\n\n` +
        "YouTube заблокировал скачивание (403). Надёжнее скачать трек файлом и " +
        "загрузить во вкладке «Аудиофайл» — тогда GPU не запустится впустую."
      );
    }
    if (low.includes("ffmpeg") || low.includes("invalid data")) {
      return `${message}\n\nПроверьте, что файл действительно аудио и не повреждён.`;
    }
    return message;
  }

  // ---------- настройки (модалка) ----------

  function openSettings() {
    $("apiUrlInput").value = getApiUrl();
    $("apiTokenInput").value = getToken();
    $("apiTokenInput").type = "password";
    $("toggleTokenBtn").textContent = "Показать";
    $("settingsStatus").hidden = true;
    $("settingsModal").hidden = false;
    $("telegramHint").hidden = !isTelegramWebApp;
    if (!isTelegramWebApp) $("apiTokenInput").focus();
    if (!getToken() && !telegramInitData) {
      setSettingsStatus(
        "Вставьте токен доступа с сервера: data/web_token",
        ""
      );
    }
  }

  function closeSettings() {
    $("settingsModal").hidden = true;
  }

  function setSettingsStatus(text, kind) {
    const el = $("settingsStatus");
    el.textContent = text;
    el.className = "settings-status" + (kind ? " " + kind : "");
    el.hidden = false;
  }

  async function testConnectionDraft() {
    const url = normalizeUrl($("apiUrlInput").value);
    const token = $("apiTokenInput").value.trim();
    if (!url) {
      setSettingsStatus("Укажите корректный адрес API (http или https).", "err");
      return;
    }
    if (!token && !telegramInitData) {
      setSettingsStatus("Укажите токен доступа.", "err");
      return;
    }
    setSettingsStatus("Проверяю связь…", "");
    try {
      const { data } = await apiFetch("/api/web/ping", {}, { apiUrl: url, token });
      setSettingsStatus(
        `Связь есть · очередь: ${data.pending || 0}, в работе: ${data.running || 0}, ` +
          `воркер: ${data.worker_online ? "онлайн" : "не запущен"}.`,
        "ok"
      );
    } catch (e) {
      setSettingsStatus(e.message, "err");
    }
  }

  async function saveSettingsFromModal() {
    const url = normalizeUrl($("apiUrlInput").value);
    const token = $("apiTokenInput").value.trim();
    if (!url) {
      setSettingsStatus("Укажите корректный адрес API (http или https).", "err");
      return;
    }
    if (!token && !telegramInitData) {
      setSettingsStatus("Укажите токен доступа.", "err");
      return;
    }
    saveSettings(url, token);
    closeSettings();
    const ok = await ping();
    if (!ok) {
      openSettings();
      setSettingsStatus($("connText").textContent, "err");
    }
  }

  // ---------- форма ----------

  function setSource(src) {
    state.source = src;
    const isFile = src === "file";
    $("tabFile").classList.toggle("active", isFile);
    $("tabUrl").classList.toggle("active", !isFile);
    $("tabFile").setAttribute("aria-selected", String(isFile));
    $("tabUrl").setAttribute("aria-selected", String(!isFile));
    $("sourceFile").hidden = !isFile;
    $("sourceUrl").hidden = isFile;
    showFormError("");
  }

  function setProfile(name) {
    if (!PROFILE_MODELS[name]) return;
    state.profile = name;
    document.querySelectorAll("#profiles .profile").forEach((btn) => {
      const active = btn.dataset.profile === name;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", String(active));
    });
    $("infoProfile").textContent = PROFILE_MODELS[name].label;
  }

  function setFile(file) {
    if (!file) {
      state.file = null;
      $("fileChosen").hidden = true;
      $("dropzone").classList.remove("has-file");
      return;
    }
    if (file.size > MAX_FILE_BYTES) {
      state.file = null;
      $("fileChosen").hidden = true;
      $("dropzone").classList.remove("has-file");
      showFormError(`Файл больше ${Math.round(MAX_FILE_BYTES / (1024 * 1024))} МБ. Сожмите его или загрузите ссылку.`);
      return;
    }
    if (file.size <= 0) {
      showFormError("Файл пустой.");
      return;
    }
    state.file = file;
    showFormError("");
    const chosen = $("fileChosen");
    chosen.textContent = `${file.name} · ${formatBytes(file.size)}`;
    chosen.hidden = false;
    $("dropzone").classList.add("has-file");
  }

  function resetForm() {
    state.file = null;
    $("fileInput").value = "";
    $("fileChosen").hidden = true;
    $("dropzone").classList.remove("has-file");
    $("urlInput").value = "";
    $("bleed").value = "0";
    $("bleedOut").textContent = "0%";
    $("gain").value = "0";
    $("gainOut").textContent = "0 dB";
    $("bitrate").value = "320k";
    $("customModel").value = "";
    setProfile("fast");
    setSource("file");
    showFormError("");
  }

  function updateSliders() {
    const bleed = Number($("bleed").value) || 0;
    $("bleedOut").textContent = `${bleed}%`;
    const gain = Number($("gain").value) || 0;
    $("gainOut").textContent = gain > 0 ? `+${gain} dB` : `${gain} dB`;
  }

  function buildSettings() {
    const profile = PROFILE_MODELS[state.profile] || PROFILE_MODELS.fast;
    const custom = $("customModel").value.trim();
    return {
      profile: state.profile,
      model: custom ? [custom] : [...profile.models],
      ensemble_preset: null,
      ensemble_algorithm: null,
      overlap: profile.overlap,
      segment_size: null,
      batch_size: null,
      pitch_shift: 0,
      precision: "fp32",
      torch_compile: false,
      chunk_duration: null,
      normalization: 1.0,
      amplification: 0.0,
      invert_spect: false,
      vocal_bleed: Number($("bleed").value) || 0,
      gain_db: Number($("gain").value) || 0,
      bitrate: $("bitrate").value,
      format: "mp3",
    };
  }

  // ---------- отображение статуса/результата ----------

  function setResultUrls(next) {
    Object.values(state.resultUrls).forEach((url) => {
      try {
        URL.revokeObjectURL(url);
      } catch {
        /* ignore */
      }
    });
    state.resultUrls = next || {};
  }

  function abortResultLoad() {
    for (const key of ["resultAbort", "vocalsAbort", "vocalsFlacAbort"]) {
      const ctrl = state[key];
      if (ctrl) {
        try {
          ctrl.abort();
        } catch {
          /* ignore */
        }
        state[key] = null;
      }
    }
    state.vocalsPromise = null;
    state.vocalsLoading = false;
    state.vocalsFlacLoading = false;
    state.resultLoading = false;
  }

  function setActiveStemTab(stem) {
    document.querySelectorAll(".stem-tab").forEach((btn) => {
      const active = btn.dataset.stem === stem;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    state.activeStem = stem;
  }

  function applyAudioSource(stem) {
    const url = state.resultUrls[stem];
    if (!url) return false;
    setActiveStemTab(stem);
    const audio = $("audioPlayer");
    if (audio.getAttribute("src") !== url) audio.src = url;
    audio.hidden = false;
    $("playerHint").textContent =
      stem === "original"
        ? "Оригинал (исходный файл)"
        : stem === "vocals"
          ? "Вокал (акапелла)"
          : "Минус (инструментал без вокала)";
    return true;
  }

  function resetStemUi() {
    state.activeStem = "minus";
    state.vocalsKind = null;
    setActiveStemTab("minus");
    $("stemOriginalBtn").hidden = true;
    $("stemVocalsBtn").hidden = false;
    $("stemVocalsBtn").textContent = "Вокал";
    $("playerHint").textContent = "Минус (инструментал без вокала)";
    $("downloadVocalsFlacBtn").hidden = true;
    $("downloadVocalsFlacBtn").disabled = false;
    $("downloadVocalsFlacBtn").textContent = "Вокал FLAC";
  }

  function resetJobView(keepStatus = false) {
    abortResultLoad();
    state.pollToken++;
    state.jobId = null;
    state.jobActive = false;
    state.lastJob = null;
    state.wantVocals = true;
    resetStemUi();
    setResultUrls({});
    $("audioPlayer").pause();
    $("audioPlayer").removeAttribute("src");
    $("audioPlayer").hidden = true;
    $("downloadMinusBtn").disabled = false;
    $("downloadMinusLabel").textContent = "Скачать минус MP3";
    $("downloadVocalsBtn").hidden = false;
    $("downloadVocalsBtn").disabled = false;
    $("progressWrap").hidden = true;
    $("resultWrap").hidden = true;
    $("errorWrap").hidden = true;
    $("idleInfo").hidden = false;
    $("cancelBtn").disabled = false;
    $("submitBtn").disabled = false;
    $("submitLabel").textContent = "Сделать минус";
    if (!keepStatus) {
      $("statusTitle").textContent = "Готово к работе";
      $("statusSubtitle").textContent =
        "Выберите файл или вставьте ссылку и нажмите «Сделать минус».";
    }
  }

  function beginJobView() {
    abortResultLoad();
    state.lastJob = null;
    state.pollToken++;
    resetStemUi();
    setResultUrls({});
    $("audioPlayer").pause();
    $("audioPlayer").removeAttribute("src");
    $("audioPlayer").hidden = true;
    $("downloadMinusLabel").textContent = "Скачать минус MP3";
    $("downloadVocalsBtn").hidden = false;
    $("downloadVocalsBtn").disabled = false;
    $("resultWrap").hidden = true;
    $("errorWrap").hidden = true;
    $("idleInfo").hidden = true;
    $("progressWrap").hidden = false;
    $("progressStage").textContent = "Отправляю задачу…";
    $("progressPercent").textContent = "0%";
    $("progressBar").classList.remove("indeterminate");
    $("progressBar").style.width = "0%";
    $("progressDetail").textContent = "";
    $("cancelBtn").disabled = false;
    $("submitBtn").disabled = true;
    $("submitLabel").textContent = "В работе…";
    $("statusTitle").textContent = "Отправляю…";
    $("statusSubtitle").textContent = "Отправляю задачу в очередь обработки.";
  }

  function launcherHint(phase) {
    switch (phase) {
      case "opening_notebook":
        return "Открываю ноутбук Colab…";
      case "selecting_gpu":
        return "Подключаю облачный GPU…";
      case "running_notebook":
        return "Запускаю обработку…";
      case "launching":
        return "Поднимаю воркер…";
      case "running":
        return "Воркер обрабатывает задачу…";
      case "login_required":
        return "Нужна авторизация сервиса";
      case "error":
        return "Ошибка запуска воркера";
      case "disconnecting":
        return "Завершаю обработку…";
      case "idle":
        return "Ожидаю обработку…";
      default:
        return "";
    }
  }

  function renderProgress(job) {
    const status = job.status;
    const title = job.title ? `«${job.title}»` : "";
    if (status === "queued") {
      const hint = launcherHint(job.launcher_phase);
      $("statusTitle").textContent = "В очереди";
      $("statusSubtitle").textContent =
        `${title}${title ? " · " : ""}${hint || job.message || "Ждёт свободный воркер"}`;
      $("progressStage").textContent = hint || job.message || "Ожидание GPU";
      $("progressPercent").textContent = "…";
      $("progressBar").classList.add("indeterminate");
      $("progressDetail").textContent =
        "Задача ждёт воркер MVSEP; обычно старт занимает несколько секунд.";
      return;
    }

    const stageLabels = {
      claimed: "Задача получена",
      preparing: "Подготовка аудио",
      downloading: "Скачивание из YouTube",
      uploading: "Отправка в MVSEP",
      queue: "Очередь MVSEP",
      processing: "Разделение вокала на GPU MVSEP",
      separating: "Разделение вокала",
      fetching: "Скачивание стемов",
      rendering: "Сборка MP3 и FLAC",
    };
    const pct = Math.min(99, Math.max(1, Number(job.percent) || 0));
    $("statusTitle").textContent = "Обрабатываю";
    $("statusSubtitle").textContent = title ? `${title} · ${job.message || job.stage || ""}` : job.message || "";
    $("progressStage").textContent = stageLabels[job.stage] || job.message || "Обработка";
    $("progressPercent").textContent = `${Math.round(pct)}%`;
    $("progressBar").classList.remove("indeterminate");
    $("progressBar").style.width = `${pct}%`;
    $("progressDetail").textContent = job.message || "";
  }

  function renderResultStats(job, minusSize) {
    const chips = [];
    if (job.title) chips.push(job.title);
    const profile = job.settings && job.settings.profile;
    if (profile && PROFILE_MODELS[profile]) chips.push(PROFILE_MODELS[profile].label);
    if (job.model_summary) chips.push(job.model_summary);
    if (job.settings && job.settings.bitrate) {
      chips.push(`${String(job.settings.bitrate).replace(/k$/i, "")} kbps`);
    }
    if (minusSize) chips.push(formatBytes(minusSize));
    if (job.started_at && job.finished_at && job.finished_at >= job.started_at) {
      chips.push(`обработка ${formatDuration(job.finished_at - job.started_at)}`);
    }
    const wrap = $("resultStats");
    wrap.replaceChildren();
    chips.forEach((text) => {
      const span = document.createElement("span");
      span.className = "stat-chip";
      span.textContent = text;
      wrap.appendChild(span);
    });
  }

  async function loadMinusResult(job, token) {
    if (!job) return;
    abortResultLoad();
    const hasVocals = Boolean(job.has_vocals || job.has_vocals_mp3);
    const hasVocalsMp3 = Boolean(job.has_vocals_mp3);
    state.resultLoading = true;
    state.jobActive = true;
    state.vocalsKind = hasVocalsMp3 ? "vocals_mp3" : "vocals";
    $("submitBtn").disabled = true;
    $("submitLabel").textContent = "Загружаю результат…";
    $("statusTitle").textContent = "Готово";
    $("statusSubtitle").textContent = job.title
      ? `«${job.title}» — загружаю минус…`
      : "Загружаю минус…";
    $("downloadMinusBtn").disabled = true;
    $("downloadMinusLabel").textContent = "Загрузка…";
    $("downloadVocalsBtn").hidden = !hasVocals;
    $("downloadVocalsBtn").disabled = true;
    $("downloadVocalsBtn").textContent = hasVocalsMp3
      ? "Скачать вокал MP3"
      : "Скачать вокал FLAC";
    $("downloadVocalsFlacBtn").hidden = !(hasVocals && hasVocalsMp3);
    $("downloadVocalsFlacBtn").disabled = true;
    $("stemVocalsBtn").hidden = !hasVocals;
    $("stemVocalsBtn").disabled = true;
    $("stemVocalsBtn").textContent = "Вокал";
    $("stemOriginalBtn").hidden = !state.resultUrls.original;
    $("playerHint").textContent = "Минус (инструментал без вокала)";
    if (state.activeStem !== "original" || !state.resultUrls.original) {
      setActiveStemTab("minus");
    }
    $("audioPlayer").hidden = true;
    $("audioPlayer").removeAttribute("src");
    renderResultStats(job, 0);

    const ctrl = new AbortController();
    state.resultAbort = ctrl;
    const prefix = job.title ? `«${job.title}» — ` : "";
    try {
      const blob = await fetchResultBlobWithProgress(job.id, "minus", {
        signal: ctrl.signal,
        onProgress: (loaded, total) => {
          if (state.pollToken !== token) return;
          const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : null;
          $("downloadMinusLabel").textContent =
            pct !== null ? `Загрузка ${pct}%` : `Загрузка ${formatBytes(loaded)}`;
          $("statusSubtitle").textContent =
            pct !== null
              ? `${prefix}скачиваю минус… ${pct}%`
              : `${prefix}скачиваю минус… ${formatBytes(loaded)}`;
        },
        onRetry: (attempt, err) => {
          if (state.pollToken !== token) return;
          $("statusSubtitle").textContent =
            `Сбой загрузки (${cleanError(err.message)}) — повтор ${attempt}/3…`;
        },
      });
      if (state.pollToken !== token) return;
      const url = URL.createObjectURL(blob);
      state.resultUrls = { ...state.resultUrls, minus: url };
      if ($("audioPlayer").hidden || state.activeStem === "minus") {
        applyAudioSource("minus");
      }
      $("downloadMinusBtn").disabled = false;
      $("downloadMinusLabel").textContent = "Скачать минус MP3";
      $("downloadVocalsBtn").disabled = false;
      $("downloadVocalsFlacBtn").disabled = false;
      $("stemVocalsBtn").disabled = false;
      $("statusSubtitle").textContent = job.title
        ? `«${job.title}» — минус готов; вкладка «Вокал» — акапелла.`
        : "Минус готов; вкладка «Вокал» — акапелла.";
      renderResultStats(job, blob.size);
    } catch (e) {
      if (state.pollToken !== token) return;
      if (e && e.name === "AbortError") return;
      // Результат не теряем: кнопка остаётся активной для повтора загрузки.
      $("downloadMinusBtn").disabled = false;
      $("downloadMinusLabel").textContent = "Повторить загрузку минуса";
      $("downloadVocalsBtn").disabled = false;
      $("downloadVocalsFlacBtn").disabled = false;
      $("stemVocalsBtn").disabled = false;
      $("statusSubtitle").textContent =
        `Минус готов, но скачать его не удалось: ${cleanError(e.message)}. ` +
        "Нажмите «Повторить загрузку минуса».";
    } finally {
      if (state.resultAbort === ctrl) state.resultAbort = null;
      if (state.pollToken === token) {
        state.resultLoading = false;
        state.jobActive = false;
        $("submitBtn").disabled = false;
        $("submitLabel").textContent = "Сделать минус";
        $("stemVocalsBtn").disabled = false;
        $("downloadVocalsBtn").disabled = state.vocalsLoading;
        $("downloadVocalsFlacBtn").disabled = state.vocalsFlacLoading;
      }
    }
  }

  function ensureVocalsBlob(job, token, onProgress) {
    if (state.resultUrls.vocals) {
      return Promise.resolve({
        url: state.resultUrls.vocals,
        kind:
          state.vocalsKind || (job.has_vocals_mp3 ? "vocals_mp3" : "vocals"),
      });
    }
    if (state.vocalsPromise) return state.vocalsPromise;
    const kind = job.has_vocals_mp3 ? "vocals_mp3" : "vocals";
    const ctrl = new AbortController();
    state.vocalsAbort = ctrl;
    const promise = (async () => {
      try {
        const blob = await fetchResultBlobWithProgress(job.id, kind, {
          signal: ctrl.signal,
          onProgress: (loaded, total) => {
            if (state.pollToken === token && typeof onProgress === "function") {
              onProgress(loaded, total);
            }
          },
          onRetry: (attempt, err) => {
            if (state.pollToken !== token) return;
            const what = kind === "vocals_mp3" ? "вокала MP3" : "вокала FLAC";
            $("statusSubtitle").textContent =
              `Сбой загрузки ${what} (${cleanError(err.message)}) — повтор ${attempt}/3…`;
          },
        });
        if (state.pollToken !== token) {
          const err = new Error("Загрузка отменена");
          err.name = "AbortError";
          throw err;
        }
        const url = URL.createObjectURL(blob);
        state.resultUrls = { ...state.resultUrls, vocals: url };
        state.vocalsKind = kind;
        return { url, kind, size: blob.size };
      } finally {
        if (state.vocalsAbort === ctrl) state.vocalsAbort = null;
      }
    })();
    state.vocalsPromise = promise;
    promise.finally(() => {
      if (state.vocalsPromise === promise) state.vocalsPromise = null;
    }).catch(() => {});
    return promise;
  }

  async function selectStem(stem) {
    const job = state.lastJob;
    if (!job) return;
    if (stem === "original") {
      if (state.resultUrls.original) applyAudioSource("original");
      return;
    }
    if (stem === "minus") {
      if (state.resultUrls.minus) applyAudioSource("minus");
      return;
    }
    if (stem === "vocals") {
      if (state.resultUrls.vocals) {
        applyAudioSource("vocals");
        return;
      }
      if (state.resultLoading || state.vocalsLoading) return;
      state.vocalsLoading = true;
      const token = state.pollToken;
      const tab = $("stemVocalsBtn");
      const dlBtn = $("downloadVocalsBtn");
      const flacBtn = $("downloadVocalsFlacBtn");
      tab.textContent = "Вокал…";
      dlBtn.disabled = true;
      flacBtn.disabled = true;
      const kindLabel = job.has_vocals_mp3 ? "вокал" : "вокал FLAC";
      try {
        const res = await ensureVocalsBlob(job, token, (loaded, total) => {
          if (state.pollToken !== token) return;
          const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : null;
          tab.textContent =
            pct !== null ? `Вокал ${pct}%` : `Вокал ${formatBytes(loaded)}`;
          $("statusSubtitle").textContent =
            pct !== null
              ? `Скачиваю ${kindLabel} для прослушивания… ${pct}%`
              : `Скачиваю ${kindLabel}… ${formatBytes(loaded)}`;
        });
        if (state.pollToken !== token) return;
        tab.textContent = "Вокал";
        applyAudioSource("vocals");
        $("statusSubtitle").textContent = job.title
          ? `«${job.title}» — вокал готов к прослушиванию (${res.kind === "vocals_mp3" ? "MP3" : "FLAC"}).`
          : "Вокал готов к прослушиванию.";
      } catch (e) {
        if (state.pollToken !== token) return;
        tab.textContent = "Вокал";
        if (!(e && e.name === "AbortError")) {
          $("statusSubtitle").textContent =
            `Не удалось загрузить вокал: ${cleanError(e.message)}`;
        }
      } finally {
        if (state.pollToken === token) {
          state.vocalsLoading = false;
          tab.textContent = "Вокал";
          dlBtn.disabled = false;
          flacBtn.disabled = state.vocalsFlacLoading;
        }
      }
    }
  }

  async function showResult(job, token) {
    state.jobId = null;
    state.lastJob = job;
    rememberJob({
      id: job.id,
      title: job.title,
      wantVocals: true,
      ts: Date.now(),
    });
    $("progressWrap").hidden = true;
    $("errorWrap").hidden = true;
    $("idleInfo").hidden = true;
    $("resultWrap").hidden = false;
    setActiveStemTab("minus");
    await loadMinusResult(job, token);
  }

  function showError(message, title) {
    abortResultLoad();
    state.pollToken++;
    state.jobActive = false;
    state.jobId = null;
    state.lastJob = null;
    resetStemUi();
    setResultUrls({});
    $("audioPlayer").pause();
    $("audioPlayer").removeAttribute("src");
    $("audioPlayer").hidden = true;
    $("downloadMinusBtn").disabled = false;
    $("downloadMinusLabel").textContent = "Скачать минус MP3";
    $("downloadVocalsBtn").disabled = false;
    $("progressWrap").hidden = true;
    $("resultWrap").hidden = true;
    $("idleInfo").hidden = true;
    $("errorWrap").hidden = false;
    $("errorTitle").textContent = title || "Обработка не удалась";
    $("errorText").textContent = cleanError(message);
    $("statusTitle").textContent = "Ошибка";
    $("statusSubtitle").textContent = "Задача не выполнена. Подробности справа.";
    $("submitBtn").disabled = false;
    $("submitLabel").textContent = "Сделать минус";
    $("cancelBtn").disabled = false;
  }

  function showCanceled() {
    clearRememberedJob();
    resetJobView(true);
    $("statusTitle").textContent = "Отменено";
    $("statusSubtitle").textContent = "Задача отменена. Можно отправить новый трек.";
  }

  // ---------- запуск и опрос ----------

  async function startJob() {
    if (state.jobActive) {
      showFormError(
        state.resultLoading
          ? "Сначала дождитесь загрузки готового минуса."
          : "Дождитесь завершения текущей задачи или отмените её."
      );
      return;
    }
    showFormError("");

    if (!hasAuth()) {
      openSettings();
      setSettingsStatus("Сначала укажите токен доступа.", "err");
      return;
    }

    let payload;
    let file = null;
    if (state.source === "file") {
      if (!state.file) {
        showFormError("Выберите аудиофайл или перетащите его в окно загрузки.");
        return;
      }
      file = state.file;
      const title = file.name.replace(/\.[^.]+$/, "") || "track";
      payload = {
        source_type: "file",
        title: title.slice(0, 120),
        settings: buildSettings(),
      };
    } else {
      const url = $("urlInput").value.trim();
      if (!url) {
        showFormError("Вставьте ссылку на YouTube.");
        return;
      }
      if (!validateYouTubeUrl(url)) {
        showFormError("Нужна ссылка на YouTube (youtube.com или youtu.be).");
        return;
      }
      payload = {
        source_type: "url",
        url,
        title: "YouTube",
        settings: buildSettings(),
      };
    }

    state.jobActive = true;
    state.wantVocals = true;
    beginJobView();
    if (file) {
      try {
        // Локальный исходник можно будет сравнить на вкладке «Оригинал».
        state.resultUrls = { original: URL.createObjectURL(file) };
      } catch {
        /* ignore */
      }
    }
    const token = state.pollToken;
    let jobId = null;

    try {
      const { data } = await apiFetch("/api/web/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        timeoutMs: 30000,
      });
      jobId = data && data.job_id;
      if (!jobId) throw new Error("Сервер не вернул ID задачи.");
      state.jobId = jobId;
      rememberJob({
        id: jobId,
        title: payload.title || "track",
        wantVocals: state.wantVocals,
        ts: Date.now(),
      });

      if (file) {
        $("statusTitle").textContent = "Загружаю файл";
        $("statusSubtitle").textContent = `${file.name} · ${formatBytes(file.size)}`;
        $("progressStage").textContent = "Загрузка файла на сервер";
        $("progressPercent").textContent = "0%";
        await uploadInput(jobId, file, (loaded, total) => {
          const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0;
          $("progressPercent").textContent = `${pct}%`;
          $("progressBar").classList.remove("indeterminate");
          $("progressBar").style.width = `${pct}%`;
          $("progressDetail").textContent = `${formatBytes(loaded)} из ${formatBytes(total)}`;
        });
      }

      if (state.pollToken !== token) return;
      await pollJob(jobId, token);
    } catch (e) {
      if (jobId) {
        // не оставляем в очереди задачу без входа / после сбоя отправки
        apiFetch(`/api/web/jobs/${jobId}/cancel`, { method: "POST" }, {}).catch(() => {});
        clearRememberedJob();
      }
      if (state.pollToken === token) {
        showError(e.message, "Не удалось отправить задачу");
        if (e.status === 401 || e.status === 403) {
          if (isTelegramWebApp) {
            setConn("err", "Ошибка входа");
          } else {
            openSettings();
            setSettingsStatus(e.message, "err");
          }
        }
      }
    }
  }

  async function pollJob(jobId, token) {
    let networkErrors = 0;
    while (state.pollToken === token && state.jobId === jobId) {
      let data;
      try {
        ({ data } = await apiFetch(`/api/web/jobs/${jobId}`, { timeoutMs: 20000 }));
        networkErrors = 0;
      } catch (e) {
        if (state.pollToken !== token) return;
        if (e.status === 401 || e.status === 403) {
          showError(e.message, "Доступ запрещён");
          if (isTelegramWebApp) {
            setConn("err", "Ошибка входа");
          } else {
            openSettings();
            setSettingsStatus(e.message, "err");
          }
          return;
        }
        networkErrors += 1;
        const delay = Math.min(5000, 1500 + networkErrors * 500);
        $("statusSubtitle").textContent =
          `Связь с сервером потеряна (${cleanError(e.message)}). ` +
          `Переподключаюсь… попытка ${networkErrors}`;
        if (networkErrors >= 40) {
          showError(
            `Связь с сервером потеряна: ${e.message}. Задача осталась на сервере — ` +
              "откройте приложение заново, чтобы продолжить отслеживание.",
            "Нет связи с сервером"
          );
          return;
        }
        await sleep(delay);
        continue;
      }
      if (!data) {
        showError("Сервер вернул пустой ответ.", "Ошибка сервера");
        return;
      }
      if (state.pollToken !== token) return;

      if (data.status === "done") {
        rememberJob({
          id: data.id || jobId,
          title: data.title,
          wantVocals: true,
          ts: Date.now(),
        });
        await showResult(data, token);
        return;
      }
      if (data.status === "error") {
        clearRememberedJob();
        showError(
          formatJobError(data.error || data.message || "Неизвестная ошибка"),
          "Обработка не удалась"
        );
        return;
      }
      if (data.status === "canceled") {
        showCanceled();
        return;
      }

      renderProgress(data);
      await sleep(1600);
    }
  }

  async function cancelCurrentJob() {
    if (!state.jobId || $("cancelBtn").disabled) return;
    const id = state.jobId;
    $("cancelBtn").disabled = true;
    try {
      await apiFetch(`/api/web/jobs/${id}/cancel`, { method: "POST" });
    } catch (e) {
      if (e.status !== 409) {
        $("cancelBtn").disabled = false;
        $("statusSubtitle").textContent = `Не удалось отменить: ${e.message}`;
        return;
      }
    }
    showCanceled();
  }

  async function downloadVocals() {
    const job = state.lastJob;
    if (!job) return;
    const btn = $("downloadVocalsBtn");
    const flacBtn = $("downloadVocalsFlacBtn");
    if (state.resultUrls.vocals) {
      const isMp3 = (state.vocalsKind || "vocals") === "vocals_mp3";
      triggerDownload(
        state.resultUrls.vocals,
        `${safeFileName(job.title)}-vocals.${isMp3 ? "mp3" : "flac"}`
      );
      return;
    }
    if (state.vocalsLoading) return;
    state.vocalsLoading = true;
    const token = state.pollToken;
    const oldText = btn.textContent;
    const isMp3 = Boolean(job.has_vocals_mp3);
    const label = isMp3 ? "вокал MP3" : "вокал FLAC";
    btn.disabled = true;
    flacBtn.disabled = true;
    btn.textContent = "Загрузка…";
    try {
      const res = await ensureVocalsBlob(job, token, (loaded, total) => {
        if (state.pollToken !== token) return;
        const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : null;
        btn.textContent =
          pct !== null ? `Загрузка ${label} ${pct}%` : `Загрузка ${formatBytes(loaded)}`;
        $("statusSubtitle").textContent =
          pct !== null
            ? `Скачиваю ${label}… ${pct}%`
            : `Скачиваю ${label}… ${formatBytes(loaded)}`;
      });
      if (state.pollToken !== token) return;
      const ext = res.kind === "vocals_mp3" ? "mp3" : "flac";
      triggerDownload(res.url, `${safeFileName(job.title)}-vocals.${ext}`);
      $("statusSubtitle").textContent = job.title
        ? `«${job.title}» — вокал ${ext.toUpperCase()} загружен.`
        : `Вокал ${ext.toUpperCase()} загружен.`;
    } catch (e) {
      if (state.pollToken !== token) return;
      if (!(e && e.name === "AbortError")) {
        $("statusSubtitle").textContent = `Не удалось скачать вокал: ${cleanError(e.message)}`;
      }
    } finally {
      if (state.pollToken === token) {
        state.vocalsLoading = false;
        btn.disabled = false;
        btn.textContent = oldText;
        flacBtn.disabled = state.vocalsFlacLoading;
      }
    }
  }

  async function downloadVocalsFlac() {
    const job = state.lastJob;
    if (!job) return;
    const btn = $("downloadVocalsFlacBtn");
    if (state.resultUrls.vocalsFlac) {
      triggerDownload(state.resultUrls.vocalsFlac, `${safeFileName(job.title)}-vocals.flac`);
      return;
    }
    if (state.vocalsFlacLoading) return;
    state.vocalsFlacLoading = true;
    const token = state.pollToken;
    const ctrl = new AbortController();
    state.vocalsFlacAbort = ctrl;
    btn.disabled = true;
    btn.textContent = "Загрузка FLAC…";
    try {
      const blob = await fetchResultBlobWithProgress(job.id, "vocals", {
        signal: ctrl.signal,
        onProgress: (loaded, total) => {
          if (state.pollToken !== token) return;
          const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : null;
          btn.textContent =
            pct !== null ? `FLAC ${pct}%` : `FLAC ${formatBytes(loaded)}`;
          $("statusSubtitle").textContent =
            pct !== null
              ? `Скачиваю вокал FLAC… ${pct}%`
              : `Скачиваю вокал FLAC… ${formatBytes(loaded)}`;
        },
        onRetry: (attempt, err) => {
          if (state.pollToken !== token) return;
          $("statusSubtitle").textContent =
            `Сбой загрузки FLAC (${cleanError(err.message)}) — повтор ${attempt}/3…`;
        },
      });
      if (state.pollToken !== token) return;
      const url = URL.createObjectURL(blob);
      state.resultUrls = { ...state.resultUrls, vocalsFlac: url };
      triggerDownload(url, `${safeFileName(job.title)}-vocals.flac`);
      $("statusSubtitle").textContent = job.title
        ? `«${job.title}» — вокал FLAC загружен.`
        : "Вокал FLAC загружен.";
    } catch (e) {
      if (state.pollToken !== token) return;
      if (!(e && e.name === "AbortError")) {
        $("statusSubtitle").textContent =
          `Не удалось скачать вокал FLAC: ${cleanError(e.message)}`;
      }
    } finally {
      if (state.vocalsFlacAbort === ctrl) state.vocalsFlacAbort = null;
      if (state.pollToken === token) {
        state.vocalsFlacLoading = false;
        btn.disabled = false;
        btn.textContent = "Вокал FLAC";
      }
    }
  }

  // ---------- восстановление последней задачи ----------

  async function resumeJob(jobId, wantVocals) {
    let data;
    try {
      ({ data } = await apiFetch(`/api/web/jobs/${jobId}`, { timeoutMs: 20000 }));
    } catch (e) {
      if (e.status === 404 || e.status === 400) clearRememberedJob();
      return false;
    }
    if (!data) return false;
    const stored = readRememberedJob();
    const voc =
      wantVocals !== undefined
        ? Boolean(wantVocals)
        : Boolean(stored && stored.wantVocals);
    if (data.status === "done") {
      state.wantVocals = voc;
      const token = ++state.pollToken;
      await showResult(data, token);
      return true;
    }
    if (data.status === "queued" || data.status === "running") {
      state.jobActive = true;
      state.wantVocals = voc;
      beginJobView();
      const token = state.pollToken;
      state.jobId = data.id || jobId;
      rememberJob({
        id: state.jobId,
        title: data.title || (stored && stored.title) || "track",
        wantVocals: voc,
        ts: Date.now(),
      });
      renderProgress(data);
      await pollJob(state.jobId, token);
      return true;
    }
    clearRememberedJob();
    return false;
  }

  async function resumeRecentJob() {
    const params = new URLSearchParams(window.location.search);
    const queryJob = (params.get("job") || "").trim();
    const recent = readRememberedJob();
    if (/^[0-9a-f]{8,32}$/.test(queryJob)) {
      const same = Boolean(recent && recent.id === queryJob);
      const want = same ? Boolean(recent.wantVocals) : true;
      rememberJob({
        id: queryJob,
        title: same && recent.title ? recent.title : "track",
        wantVocals: want,
        ts: Date.now(),
      });
      return resumeJob(queryJob, want);
    }
    if (!recent) return false;
    if (Date.now() - Number(recent.ts || 0) > 24 * 3600 * 1000) {
      clearRememberedJob();
      return false;
    }
    return resumeJob(recent.id, recent.wantVocals);
  }

  // ---------- инициализация ----------

  function init() {
    if (telegramWebApp) {
      try {
        telegramWebApp.ready();
      } catch {
        /* вне Telegram */
      }
      if (isTelegramWebApp) {
        try {
          telegramWebApp.expand();
        } catch {
          /* ignore */
        }
        try {
          if (typeof telegramWebApp.setHeaderColor === "function") {
            telegramWebApp.setHeaderColor("#080c11");
          }
        } catch {
          /* ignore */
        }
        try {
          if (typeof telegramWebApp.setBackgroundColor === "function") {
            telegramWebApp.setBackgroundColor("#080c11");
          }
        } catch {
          /* ignore */
        }
      }
    }

    // вкладки источника
    $("tabFile").addEventListener("click", () => setSource("file"));
    $("tabUrl").addEventListener("click", () => setSource("url"));

    // файл / drag&drop
    $("fileInput").addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      setFile(file || null);
    });
    const dropzone = $("dropzone");
    ["dragenter", "dragover"].forEach((ev) => {
      dropzone.addEventListener(ev, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((ev) => {
      dropzone.addEventListener(ev, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.remove("dragover");
      });
    });
    dropzone.addEventListener("drop", (e) => {
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) setFile(file);
    });
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("drop", (e) => e.preventDefault());

    // профили
    document.querySelectorAll("#profiles .profile").forEach((btn) => {
      btn.addEventListener("click", () => setProfile(btn.dataset.profile));
    });

    // слайдеры
    $("bleed").addEventListener("input", updateSliders);
    $("gain").addEventListener("input", updateSliders);

    // кнопки формы
    $("submitBtn").addEventListener("click", startJob);
    $("resetFormBtn").addEventListener("click", () => {
      resetForm();
      showFormError("");
    });
    $("urlInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        startJob();
      }
    });

    // статус/результат
    $("cancelBtn").addEventListener("click", cancelCurrentJob);
    $("newJobBtn").addEventListener("click", () => {
      // Старый результат не стираем до отправки новой задачи — его можно
      // докачать/послушать, даже если пользователь передумал.
      resetForm();
      setSource("file");
      window.scrollTo({ top: 0, behavior: "smooth" });
      $("fileInput").click();
    });
    $("retryBtn").addEventListener("click", () => {
      $("errorWrap").hidden = true;
      $("idleInfo").hidden = false;
      $("statusTitle").textContent = "Готово к работе";
      $("statusSubtitle").textContent =
        "Проверьте ссылку/файл и нажмите «Сделать минус».";
    });
    $("downloadMinusBtn").addEventListener("click", async () => {
      if (!state.lastJob) return;
      if (state.resultUrls.minus) {
        triggerDownload(
          state.resultUrls.minus,
          `${safeFileName(state.lastJob.title)}-minus.mp3`
        );
        return;
      }
      if (state.resultLoading) return;
      await loadMinusResult(state.lastJob, state.pollToken);
    });
    $("downloadVocalsBtn").addEventListener("click", downloadVocals);
    $("downloadVocalsFlacBtn").addEventListener("click", downloadVocalsFlac);
    document.querySelectorAll(".stem-tab").forEach((btn) => {
      btn.addEventListener("click", () => selectStem(btn.dataset.stem));
    });

    // настройки
    $("openSettings").addEventListener("click", openSettings);
    document.querySelectorAll("[data-close-settings]").forEach((el) => {
      el.addEventListener("click", closeSettings);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("settingsModal").hidden) closeSettings();
    });
    $("toggleTokenBtn").addEventListener("click", () => {
      const input = $("apiTokenInput");
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      $("toggleTokenBtn").textContent = show ? "Скрыть" : "Показать";
    });
    $("testConnBtn").addEventListener("click", testConnectionDraft);
    $("saveSettingsBtn").addEventListener("click", saveSettingsFromModal);

    // старт
    updateSliders();
    setProfile("fast");
    setSource("file");
    if (!hasAuth()) {
      setConn("warn", "Нужен токен");
      openSettings();
      setSettingsStatus(
        "Вставьте токен доступа с сервера: data/web_token",
        ""
      );
    } else {
      ping(true).then((ok) => {
        if (ok) {
          resumeRecentJob().catch(() => {
            /* восстановление не критично */
          });
        }
      });
    }
    setInterval(() => {
      if (!document.hidden) ping(true);
    }, 45000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
