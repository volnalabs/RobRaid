/* RobRun Raid Guard — Vanilla JS Frontend Controller */

(() => {
  "use strict";

  const state = {
    telemetry: null,
    settings: null,
    templates: [],
    logs: [],
    logFilter: "ALL",
    pairing: null,
    dirty: false,
    pollTimer: null,
    toastTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function showToast(message, type = "ok") {
    if (!message) return;
    const box = $("toastBox");
    box.textContent = message;
    box.className = `toast ${type}`;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      box.classList.add("hidden");
    }, 3400);
  }

  function escapeHtml(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ==================== NAVIGATION ====================

  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `panel-${tabName}`);
    });
    if (tabName === "logs") {
      refreshLogs();
    } else if (tabName === "settings") {
      refreshTemplates();
    }
  }

  function switchSettingsSection(sectionName) {
    document.querySelectorAll(".subnav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.section === sectionName);
    });
    document.querySelectorAll(".settings-section").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `section-${sectionName}`);
    });
  }

  // ==================== RENDERING: TELEMETRY ====================

  function renderTelemetry(t) {
    if (!t) return;
    state.telemetry = t;

    const pill = $("headerStatusPill");
    const statusText = $("headerStatusText");
    const fsmLower = String(t.state || "IDLE").toLowerCase();
    pill.className = `status-pill state-${fsmLower}`;
    statusText.textContent = t.state_label || "Ожидание";

    const btn = $("toggleGuardBtn");
    const btnLabel = $("guardBtnLabel");
    const btnIcon = $("guardBtnIcon");
    const busy = t.state === "PREPARING" || t.state === "STOPPING";
    btn.disabled = busy;

    if (t.is_active) {
      btn.classList.add("is-stop");
      btnLabel.textContent =
        t.state === "STOPPING" ? "Остановка и откат..." : "Остановить и вернуть настройки";
      btnIcon.innerHTML = '<rect x="5" y="5" width="14" height="14" rx="1.5" />';
    } else {
      btn.classList.remove("is-stop");
      btnLabel.textContent = "Запустить дежурство";
      btnIcon.innerHTML = '<polygon points="6 4 20 12 6 20 6 4" />';
    }

    const pauseBtn = $("togglePauseBtn");
    const pauseLbl = $("pauseBtnLabel");
    pauseBtn.classList.toggle("paused", Boolean(t.alerts_paused));
    pauseLbl.textContent = t.alerts_paused ? "Тревоги на паузе" : "Тревоги вкл.";

    // Tiles
    const gameEl = $("tileGameStatus");
    gameEl.textContent = t.game_status || "Не запущена";
    gameEl.className = "tile-value";
    if (t.game_status === "Активна") gameEl.classList.add("ok");
    else if (t.game_status === "Зависла" || t.game_status === "Вылет") gameEl.classList.add("danger");
    else if (String(t.game_status || "").includes("Реконнект") || t.game_status === "Разрыв связи") {
      gameEl.classList.add("warn");
    }

    $("tileAudioStatus").textContent = t.audio_muted ? "Звук игры: заглушен" : "Звук: обычный";
    $("tileUptime").textContent = t.uptime_formatted || "00:00:00";
    $("tileLastCheck").textContent = `Проверка: ${t.last_check_time || "—"}`;
    $("tileReconnects").textContent = String(t.reconnect_count ?? 0);
    $("tileChecksCount").textContent = `Сканов: ${t.total_checks ?? 0}`;

    const cfgEl = $("tileConfigStatus");
    cfgEl.textContent = t.config_status || "Оригинал";
    cfgEl.className = `tile-value ${t.config_status === "Временный" ? "warn" : "ok"}`;
    $("tilePowerStatus").textContent = t.power_awake ? "Анти-сон: активен" : "Анти-сон: выкл.";
  }

  function renderRecentEvents(entries) {
    const list = $("recentEventsList");
    if (!entries || entries.length === 0) {
      list.innerHTML = '<div class="empty-muted">Событий пока нет.</div>';
      return;
    }
    const lastFive = entries.slice(-5).reverse();
    list.innerHTML = lastFive
      .map(
        (e) => `
        <div class="event-row">
          <span class="event-time">${escapeHtml(e.timestamp)}</span>
          <span class="level-badge level-${escapeHtml(e.level)}">${escapeHtml(e.level)}</span>
          <span class="event-msg" title="${escapeHtml(e.message)}">${escapeHtml(e.message)}</span>
        </div>`
      )
      .join("");
  }

  // ==================== RENDERING: LOGS ====================

  function renderLogs() {
    const stream = $("logsStream");
    const filtered =
      state.logFilter === "ALL"
        ? state.logs
        : state.logs.filter((e) => e.level === state.logFilter);

    if (filtered.length === 0) {
      stream.innerHTML = '<div class="empty-muted">Записей по выбранному фильтру нет.</div>';
      return;
    }

    const wasAtBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 36;
    stream.innerHTML = filtered
      .map(
        (e) => `
        <div class="log-line">
          <span class="event-time">${escapeHtml(e.timestamp)}</span>
          <span class="level-badge level-${escapeHtml(e.level)}">${escapeHtml(e.level)}</span>
          <span class="log-source">[${escapeHtml(e.source)}]</span>
          <span class="log-text">${escapeHtml(e.message)}</span>
        </div>`
      )
      .join("");
    if (wasAtBottom) {
      stream.scrollTop = stream.scrollHeight;
    }
  }

  async function refreshLogs() {
    const bridge = api();
    if (!bridge) return;
    try {
      const items = await bridge.get_logs("ALL");
      state.logs = items || [];
      renderLogs();
    } catch (_err) {
      // ignore transient error
    }
  }

  // ==================== RENDERING: SETTINGS ====================

  function setDirty(isDirty) {
    state.dirty = isDirty;
    const hint = $("settingsDirtyHint");
    hint.textContent = isDirty ? "Есть несохранённые изменения" : "Все изменения сохранены";
    hint.classList.toggle("dirty", isDirty);
  }

  function populateSettingsForm(cfg) {
    if (!cfg) return;
    state.settings = cfg;

    // Telegram
    const tg = cfg.telegram || {};
    $("tgBotToken").value = tg.bot_token || "";
    $("tgSimpleStart").checked = Boolean(tg.pairing_allow_simple_start);
    $("tgOwnerId").value = tg.owner_user_id != null ? String(tg.owner_user_id) : "";
    $("tgAlertChats").value = Array.isArray(tg.alert_chat_ids) ? tg.alert_chat_ids.join(", ") : "";
    $("tgAllowSleep").checked = Boolean(tg.allow_sleep_command);
    $("tgBotMetaLabel").textContent = tg.bot_username ? `Бот: @${tg.bot_username}` : "Бот не привязан";

    // Notifications
    const nt = cfg.notifications || {};
    $("notifCooldown").value = nt.raid_cooldown_sec ?? 90;
    $("notifShotMode").value = nt.screenshot_mode || "full";
    $("notifAlarmMode").checked = Boolean(nt.alarm_mode);
    $("notifAlarmCount").value = nt.alarm_count ?? 4;
    $("notifHeartbeatHours").value = nt.heartbeat_interval_hours ?? 4;
    $("notifDisconnect").checked = Boolean(nt.notify_disconnect);
    $("notifReconnect").checked = Boolean(nt.notify_reconnect);
    $("notifHeartbeat").checked = Boolean(nt.heartbeat_enabled);

    // Vision
    const vs = cfg.vision || {};
    $("visInterval").value = vs.scan_interval_sec ?? 2.0;
    $("visThreshold").value = vs.match_threshold ?? 0.8;
    $("visDcThreshold").value = vs.disconnect_threshold ?? 0.8;
    $("visPlayThreshold").value = vs.play_btn_threshold ?? 0.8;
    $("visMonitor").value = vs.monitor_index ?? 1;
    $("visCaptureWindow").checked = Boolean(vs.capture_game_window);
    $("roiX1").value = vs.roi_x1 ?? 25;
    $("roiX2").value = vs.roi_x2 ?? 75;
    $("roiY1").value = vs.roi_y1 ?? 20;
    $("roiY2").value = vs.roi_y2 ?? 60;
    $("visHsvEnabled").checked = Boolean(vs.hsv_enabled);
    $("hsvHMin").value = vs.hsv_h_min ?? 0;
    $("hsvHMax").value = vs.hsv_h_max ?? 179;
    $("hsvSMin").value = vs.hsv_s_min ?? 80;
    $("hsvSMax").value = vs.hsv_s_max ?? 255;
    $("hsvVMin").value = vs.hsv_v_min ?? 80;
    $("hsvVMax").value = vs.hsv_v_max ?? 255;
    updateRoiPreview();
    updateHsvFieldsState();

    // Game
    const gm = cfg.game || {};
    $("gameLaunchMode").value = gm.launch_mode || "exe";
    $("gameProcessName").value = gm.process_name || "RobRun.exe";
    $("gameExePath").value = gm.exe_path || "";
    $("gameSteamUri").value = gm.steam_uri || "";
    $("gameWindowTitle").value = gm.window_title_hint || "ROB RUN";
    $("gameCfgMode").value = gm.config_guard_mode || "both";
    $("gameConfigPath").value = gm.game_config_path || "";
    $("gameCliArgs").value = gm.cli_launch_args || "";
    $("presetWidth").value = gm.preset_width ?? 1280;
    $("presetHeight").value = gm.preset_height ?? 720;
    $("presetFps").value = gm.preset_fps_limit ?? 12;
    $("gameCustomPreset").value = gm.custom_preset_path || "";
    $("presetWindowed").checked = Boolean(gm.preset_windowed);
    $("presetLowGraphics").checked = Boolean(gm.preset_low_graphics);
    $("gameMuteAudio").checked = Boolean(gm.mute_game_audio);
    $("gameCloseOnStop").checked = Boolean(gm.close_game_on_stop);
    $("gameMaxReconnects").value = gm.max_reconnect_attempts ?? 5;
    $("gameBackoff").value = gm.reconnect_base_delay_sec ?? 5;
    $("gameHangTimeout").value = gm.hang_timeout_sec ?? 15;
    $("gameAntiAfk").checked = Boolean(gm.anti_afk_enabled);
    $("gameAntiAfkInterval").value = gm.anti_afk_interval_sec ?? 240;
    $("gameAntiAfkKey").value = gm.anti_afk_key || "space";

    setDirty(false);
  }

  function collectSettingsFromForm() {
    const ownerRaw = $("tgOwnerId").value.trim();
    const chatsRaw = $("tgAlertChats").value
      .split(/[,;\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);

    return {
      telegram: {
        bot_token: $("tgBotToken").value.trim(),
        owner_user_id: ownerRaw ? ownerRaw : null,
        alert_chat_ids: chatsRaw,
        allow_sleep_command: $("tgAllowSleep").checked,
        pairing_allow_simple_start: $("tgSimpleStart").checked,
      },
      notifications: {
        raid_cooldown_sec: Number($("notifCooldown").value),
        screenshot_mode: $("notifShotMode").value,
        alarm_mode: $("notifAlarmMode").checked,
        alarm_count: Number($("notifAlarmCount").value),
        heartbeat_interval_hours: Number($("notifHeartbeatHours").value),
        notify_disconnect: $("notifDisconnect").checked,
        notify_reconnect: $("notifReconnect").checked,
        heartbeat_enabled: $("notifHeartbeat").checked,
      },
      vision: {
        scan_interval_sec: Number($("visInterval").value),
        match_threshold: Number($("visThreshold").value),
        disconnect_threshold: Number($("visDcThreshold").value),
        play_btn_threshold: Number($("visPlayThreshold").value),
        monitor_index: Number($("visMonitor").value),
        capture_game_window: $("visCaptureWindow").checked,
        roi_x1: Number($("roiX1").value),
        roi_x2: Number($("roiX2").value),
        roi_y1: Number($("roiY1").value),
        roi_y2: Number($("roiY2").value),
        hsv_enabled: $("visHsvEnabled").checked,
        hsv_h_min: Number($("hsvHMin").value),
        hsv_h_max: Number($("hsvHMax").value),
        hsv_s_min: Number($("hsvSMin").value),
        hsv_s_max: Number($("hsvSMax").value),
        hsv_v_min: Number($("hsvVMin").value),
        hsv_v_max: Number($("hsvVMax").value),
      },
      game: {
        launch_mode: $("gameLaunchMode").value,
        process_name: $("gameProcessName").value.trim(),
        exe_path: $("gameExePath").value.trim(),
        steam_uri: $("gameSteamUri").value.trim(),
        window_title_hint: $("gameWindowTitle").value.trim(),
        config_guard_mode: $("gameCfgMode").value,
        game_config_path: $("gameConfigPath").value.trim(),
        cli_launch_args: $("gameCliArgs").value.trim(),
        preset_width: Number($("presetWidth").value),
        preset_height: Number($("presetHeight").value),
        preset_fps_limit: Number($("presetFps").value),
        custom_preset_path: $("gameCustomPreset").value.trim(),
        preset_windowed: $("presetWindowed").checked,
        preset_low_graphics: $("presetLowGraphics").checked,
        mute_game_audio: $("gameMuteAudio").checked,
        close_game_on_stop: $("gameCloseOnStop").checked,
        max_reconnect_attempts: Number($("gameMaxReconnects").value),
        reconnect_base_delay_sec: Number($("gameBackoff").value),
        hang_timeout_sec: Number($("gameHangTimeout").value),
        anti_afk_enabled: $("gameAntiAfk").checked,
        anti_afk_interval_sec: Number($("gameAntiAfkInterval").value),
        anti_afk_key: $("gameAntiAfkKey").value,
      },
    };
  }

  async function saveCurrentSettings(silent = false) {
    const bridge = api();
    if (!bridge) return false;
    const payload = collectSettingsFromForm();
    const res = await bridge.save_settings(payload);
    if (res && res.ok) {
      populateSettingsForm(res.settings);
      if (!silent) showToast(res.message || "Настройки сохранены.", "ok");
      return true;
    }
    showToast((res && res.message) || "Ошибка сохранения настроек.", "error");
    return false;
  }

  function updateRoiPreview() {
    const x1 = Math.max(0, Math.min(95, Number($("roiX1").value) || 0));
    const x2 = Math.max(x1 + 2, Math.min(100, Number($("roiX2").value) || 100));
    const y1 = Math.max(0, Math.min(95, Number($("roiY1").value) || 0));
    const y2 = Math.max(y1 + 2, Math.min(100, Number($("roiY2").value) || 100));

    const rect = $("roiPreviewRect");
    rect.setAttribute("x", String((x1 / 100) * 160));
    rect.setAttribute("y", String((y1 / 100) * 90));
    rect.setAttribute("width", String(((x2 - x1) / 100) * 160));
    rect.setAttribute("height", String(((y2 - y1) / 100) * 90));
    $("roiCaption").textContent = `X: ${x1}–${x2}% · Y: ${y1}–${y2}%`;
  }

  function updateHsvFieldsState() {
    const enabled = $("visHsvEnabled").checked;
    $("hsvFieldsBlock").classList.toggle("disabled", !enabled);
  }

  // ==================== RENDERING: TEMPLATES ====================

  function renderTemplates(list) {
    state.templates = list || [];
    const container = $("templatesList");
    container.innerHTML = state.templates
      .map((tpl) => {
        const badgeCls = tpl.loaded ? "loaded" : "missing";
        const dims = tpl.loaded ? `${tpl.width}×${tpl.height} px` : "файл не выбран";
        const removeBtn =
          tpl.source === "user"
            ? `<button class="btn-danger-ghost" data-remove-tpl="${escapeHtml(tpl.key)}">Сброс</button>`
            : "";
        return `
          <div class="template-item">
            <div class="template-meta">
              <div class="template-top">
                <span class="template-name">${escapeHtml(tpl.label)}</span>
                <span class="tpl-badge ${badgeCls}">${escapeHtml(tpl.status_label)}</span>
              </div>
              <span class="template-file">${escapeHtml(tpl.filename)} · ${escapeHtml(dims)}</span>
            </div>
            <div class="template-controls">
              ${removeBtn}
              <button class="btn-secondary" data-upload-tpl="${escapeHtml(tpl.key)}">Загрузить PNG</button>
            </div>
          </div>`;
      })
      .join("");

    container.querySelectorAll("[data-upload-tpl]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const bridge = api();
        if (!bridge) return;
        const res = await bridge.browse_and_upload_template(btn.dataset.uploadTpl);
        if (res && res.cancelled) return;
        if (res && res.ok) {
          renderTemplates(res.templates);
          showToast(res.message, "ok");
        } else {
          showToast((res && res.message) || "Ошибка загрузки шаблона.", "error");
        }
      });
    });

    container.querySelectorAll("[data-remove-tpl]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const bridge = api();
        if (!bridge) return;
        const res = await bridge.remove_template(btn.dataset.removeTpl);
        if (res && res.ok) {
          renderTemplates(res.templates);
          showToast(res.message, "ok");
        }
      });
    });
  }

  async function refreshTemplates() {
    const bridge = api();
    if (!bridge) return;
    try {
      const list = await bridge.get_templates_status();
      renderTemplates(list);
    } catch (_err) {
      // ignore
    }
  }

  // ==================== RENDERING: PAIRING ====================

  function renderPairingStatus(p) {
    if (!p) return;
    const prev = state.pairing;
    state.pairing = p;
    const box = $("pairingBox");
    const pairBtn = $("pairBtn");

    if (p.active) {
      box.classList.remove("hidden");
      pairBtn.disabled = true;
      $("pairingBotName").textContent = p.bot_username ? `@${p.bot_username}` : "Telegram";
      $("pairingTimer").textContent = `${p.seconds_left} сек`;
      $("pairingCmdText").textContent = p.require_code ? `/start ${p.code}` : "/start";
    } else {
      box.classList.add("hidden");
      pairBtn.disabled = false;
      const justCompleted = p.completed && p.paired_owner_id && (!prev || !prev.completed);
      const justErrored = Boolean(p.error) && (!prev || prev.error !== p.error);
      if (justCompleted) {
        showToast(`Telegram привязан. Владелец ID: ${p.paired_owner_id}`, "ok");
      } else if (justErrored) {
        showToast(p.error, "warn");
      }
    }
  }

  // ==================== PUSH CALLBACKS FROM PYTHON ====================

  window.onGuardStateUpdate = (snapshot) => {
    renderTelemetry(snapshot);
  };

  window.onGuardLogEntry = (entry) => {
    if (!entry) return;
    state.logs.push(entry);
    if (state.logs.length > 500) {
      state.logs = state.logs.slice(-500);
    }
    if (entry.level !== "DEBUG") {
      renderRecentEvents(state.logs.filter((e) => e.level !== "DEBUG"));
    }
    if ($("panel-logs").classList.contains("active")) {
      renderLogs();
    }
  };

  window.onPairingStatusUpdate = (status) => {
    renderPairingStatus(status);
  };

  window.onSettingsRefreshed = (cfg) => {
    if (!state.dirty) {
      populateSettingsForm(cfg);
    } else if (cfg && cfg.telegram) {
      $("tgOwnerId").value = cfg.telegram.owner_user_id != null ? String(cfg.telegram.owner_user_id) : "";
      $("tgAlertChats").value = Array.isArray(cfg.telegram.alert_chat_ids)
        ? cfg.telegram.alert_chat_ids.join(", ")
        : "";
      $("tgBotMetaLabel").textContent = cfg.telegram.bot_username
        ? `Бот: @${cfg.telegram.bot_username}`
        : "Бот не привязан";
    }
  };

  // ==================== EVENT BINDINGS ====================

  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll(".subnav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchSettingsSection(btn.dataset.section));
    });

    $("openLogsFromDash").addEventListener("click", () => switchTab("logs"));

    $("dismissRecoveryBtn").addEventListener("click", async () => {
      $("recoveryBanner").classList.add("hidden");
      const bridge = api();
      if (bridge) await bridge.dismiss_recovery_notice();
    });

    // Dashboard controls
    $("toggleGuardBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      if (state.dirty) {
        await saveCurrentSettings(true);
      }
      const res = await bridge.toggle_guard();
      if (res && res.message) {
        showToast(res.message, res.ok ? "ok" : "warn");
      }
    });

    $("togglePauseBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.toggle_alerts_pause();
      if (res && res.ok) {
        showToast(res.message, "ok");
      }
    });

    $("quickTestTgBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      if (state.dirty) await saveCurrentSettings(true);
      const res = await bridge.test_telegram();
      showToast((res && res.message) || "Готово", res && res.ok ? "ok" : "error");
    });

    $("quickScreenshotBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.take_quick_screenshot();
      showToast((res && res.message) || "Готово", res && res.ok ? "ok" : "error");
    });

    const runManualRestore = async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.manual_restore_config();
      showToast((res && res.message) || "Готово", res && res.ok ? "ok" : "error");
      const dash = await bridge.get_dashboard_state();
      if (dash && dash.telemetry) renderTelemetry(dash.telemetry);
    };
    $("quickRestoreCfgBtn").addEventListener("click", runManualRestore);
    $("settingsRestoreCfgBtn").addEventListener("click", runManualRestore);

    // Settings dirty tracking
    document.querySelectorAll("#panel-settings input, #panel-settings select").forEach((el) => {
      if (el.id === "calibTemplateSelect") return;
      const evt = el.type === "checkbox" || el.tagName === "SELECT" ? "change" : "input";
      el.addEventListener(evt, () => {
        setDirty(true);
        if (["roiX1", "roiX2", "roiY1", "roiY2"].includes(el.id)) updateRoiPreview();
        if (el.id === "visHsvEnabled") updateHsvFieldsState();
      });
    });

    $("saveSettingsBtn").addEventListener("click", () => saveCurrentSettings(false));

    // Telegram settings actions
    $("toggleTokenVisBtn").addEventListener("click", () => {
      const input = $("tgBotToken");
      input.type = input.type === "password" ? "text" : "password";
    });

    $("pairBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const token = $("tgBotToken").value.trim();
      const simple = $("tgSimpleStart").checked;
      const res = await bridge.start_telegram_pairing(token, simple);
      if (res && res.ok) {
        renderPairingStatus(res);
      } else {
        showToast((res && res.error) || "Не удалось запустить привязку.", "error");
      }
    });

    $("cancelPairingBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.cancel_telegram_pairing();
      if (res && res.pairing) renderPairingStatus(res.pairing);
    });

    $("copyPairingBtn").addEventListener("click", async () => {
      const text = $("pairingCmdText").textContent;
      try {
        await navigator.clipboard.writeText(text);
        showToast("Команда скопирована в буфер обмена.", "ok");
      } catch (_err) {
        showToast("Скопируйте команду вручную.", "warn");
      }
    });

    $("settingsTestTgBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      await saveCurrentSettings(true);
      const res = await bridge.test_telegram();
      showToast((res && res.message) || "Готово", res && res.ok ? "ok" : "error");
    });

    // Calibration tests
    const showCalibResult = (res) => {
      const box = $("calibResultBox");
      if (!res || res.cancelled) return;
      box.classList.remove("hidden", "found", "miss");
      if (!res.ok) {
        box.classList.add("miss");
        box.textContent = res.message || "Ошибка проверки.";
        return;
      }
      const found = Boolean(res.result && res.result.found);
      box.classList.add(found ? "found" : "miss");
      box.textContent = res.message;
    };

    $("testScreenBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      if (state.dirty) await saveCurrentSettings(true);
      const tplKey = $("calibTemplateSelect").value;
      const res = await bridge.test_detect_screen(tplKey);
      showCalibResult(res);
    });

    $("testFileBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      if (state.dirty) await saveCurrentSettings(true);
      const tplKey = $("calibTemplateSelect").value;
      const res = await bridge.test_detect_screenshot_file(tplKey);
      showCalibResult(res);
    });

    // Game pickers
    $("browseExeBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.browse_game_exe();
      if (res && res.ok) {
        $("gameExePath").value = res.path;
        if (res.process_name) $("gameProcessName").value = res.process_name;
        setDirty(true);
      }
    });

    $("browseCfgBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.browse_game_config();
      if (res && res.ok) {
        $("gameConfigPath").value = res.path;
        setDirty(true);
      }
    });

    $("browsePresetBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.browse_custom_preset();
      if (res && res.ok) {
        $("gameCustomPreset").value = res.path;
        setDirty(true);
      }
    });

    $("autoFindCfgBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.auto_find_game_config($("gameExePath").value.trim());
      if (res && res.ok && res.selected) {
        $("gameConfigPath").value = res.selected;
        setDirty(true);
        showToast(res.message, "ok");
      } else {
        showToast((res && res.message) || "Конфиг не найден.", "warn");
      }
    });

    // Logs toolbar
    document.querySelectorAll(".filter-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.logFilter = btn.dataset.filter;
        document.querySelectorAll(".filter-btn").forEach((b) => {
          b.classList.toggle("active", b === btn);
        });
        renderLogs();
      });
    });

    $("clearLogsBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      await bridge.clear_logs();
      await refreshLogs();
    });

    $("exportLogsBtn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) return;
      const res = await bridge.export_logs(state.logFilter);
      if (res && res.cancelled) return;
      showToast((res && res.message) || "Готово", res && res.ok ? "ok" : "error");
    });
  }

  // ==================== BOOTSTRAP & SYNC POLL ====================

  async function bootstrap() {
    const bridge = api();
    if (!bridge) return;
    try {
      const init = await bridge.get_initial_state();
      if (init.version) $("appVersion").textContent = `v${init.version}`;
      renderTelemetry(init.telemetry);
      populateSettingsForm(init.settings);
      renderTemplates(init.templates);
      state.logs = init.logs || [];
      renderRecentEvents(init.recent_logs || []);
      renderLogs();
      if (init.pairing && init.pairing.active) {
        renderPairingStatus(init.pairing);
      }
      if (init.recovery_notice && (init.recovery_notice.recovered || init.recovery_notice.had_lock)) {
        $("recoveryBannerText").textContent = init.recovery_notice.message;
        $("recoveryBanner").classList.remove("hidden");
      }
    } catch (err) {
      showToast(`Ошибка инициализации: ${err}`, "error");
    }

    clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      const b = api();
      if (!b) return;
      try {
        const dash = await b.get_dashboard_state();
        if (dash.telemetry) renderTelemetry(dash.telemetry);
        if (dash.recent_logs) renderRecentEvents(dash.recent_logs);
        if (dash.pairing && (dash.pairing.active || (state.pairing && state.pairing.active))) {
          renderPairingStatus(dash.pairing);
        }
      } catch (_err) {
        // ignore poll glitch
      }
    }, 1000);
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    if (api()) {
      bootstrap();
    } else {
      window.addEventListener("pywebviewready", bootstrap, { once: true });
    }
  });
})();
