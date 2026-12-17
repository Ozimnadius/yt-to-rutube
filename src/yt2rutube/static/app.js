"use strict";

const state = {
  categories: [],
  previewVideos: [],
  queueItems: [],
  playlists: [],
  historyEntries: [],
  settings: {},
  worker: {},
  addMode: "single",
  pendingQueueRefresh: false,
  gitSyncAvailable: false,
  appVersion: "",
  isFrozen: false,
  dataDir: "",
  dataDirOverride: null,
  updates: null,
  cloudSync: null,
  yandexAuthUrl: "",
};

function isEditingQueue() {
  const container = $("queue-list");
  if (!container) return false;
  const active = document.activeElement;
  if (
    active &&
    container.contains(active) &&
    (active.tagName === "INPUT" || active.tagName === "SELECT" || active.tagName === "TEXTAREA")
  ) {
    return true;
  }
  return Boolean(container.querySelector(".js-queue-save:not([hidden])"));
}

function $(id) {
  return document.getElementById(id);
}

function showToast(text, isError = false) {
  const region = $("toast-region");
  const el = document.createElement("div");
  el.className = isError ? "toast is-err" : "toast";
  el.textContent = text;
  region.appendChild(el);
  setTimeout(() => {
    el.remove();
  }, 4200);
}

async function apiFetch(url, options = {}) {
  const opts = {
    headers: { "Content-Type": "application/json" },
    ...options,
  };
  const resp = await fetch(url, opts);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `Ошибка запроса (${resp.status})`);
  }
  return data;
}

function formatDuration(sec) {
  if (!sec && sec !== 0) return "";
  const total = Number(sec);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = Math.floor(total % 60);
  const mm = String(m).padStart(h > 0 ? 2 : 1, "0");
  const ss = String(s).padStart(2, "0");
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function formatIsoDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function statusLabel(st) {
  const map = {
    pending: ["В очереди", ""],
    running: ["Выполняется", "is-running"],
    processing: ["Обработка на RUTUBE", "is-running"],
    moderation: ["Модерация на RUTUBE", "is-warn"],
    awaiting_series: ["Ждёт модерации (Сериал)", "is-warn"],
    published: ["Опубликовано", "is-ok"],
    rejected: ["Отклонено модерацией", "is-err"],
    paused_auth: ["Нужен вход / капча", "is-warn"],
    failed: ["Ошибка", "is-err"],
    deleted: ["Удалено", ""],
    draft: ["Черновик", ""],
  };
  return map[st] || [st, ""];
}

function initTheme() {
  const saved = localStorage.getItem("yt2rutube-theme");
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  document.documentElement.setAttribute("data-theme", theme);
  $("btn-theme").textContent = theme === "dark" ? "Светлая" : "Тёмная";

  $("btn-theme").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", cur);
    localStorage.setItem("yt2rutube-theme", cur);
    $("btn-theme").textContent = cur === "dark" ? "Светлая" : "Тёмная";
  });
}

function switchToTab(target) {
  document.querySelectorAll(".tab").forEach((b) => {
    const active = b.dataset.tab === target;
    b.classList.toggle("is-active", active);
    b.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.hidden = panel.id !== `panel-${target}`;
  });
}

function openExternalUrl(url) {
  if (!url) return;
  const pywebviewApi = window.pywebview && window.pywebview.api;
  if (pywebviewApi && typeof pywebviewApi.open_external === "function") {
    Promise.resolve(pywebviewApi.open_external(url))
      .then((opened) => {
        if (opened === false) {
          window.open(url, "_blank", "noopener");
        }
      })
      .catch(() => {
        window.open(url, "_blank", "noopener");
      });
    return;
  }
  window.open(url, "_blank", "noopener");
}

function initTabs() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchToTab(btn.dataset.tab);
    });
  });

  document.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.addMode = btn.dataset.mode;
      document.querySelectorAll(".mode-btn").forEach((b) => {
        b.classList.toggle("is-active", b.dataset.mode === state.addMode);
      });
      const isPlaylist = state.addMode === "playlist";
      $("add-videos-block").hidden = isPlaylist;
      $("add-playlist-block").hidden = !isPlaylist;
      $("series-title-row").hidden = state.addMode !== "series";
    });
  });
}

function populateCategorySelects() {
  const selects = [$("preview-cat-override"), $("select-playlist-category")];
  selects.forEach((sel) => {
    const firstOpt = sel.options[0];
    sel.innerHTML = "";
    sel.appendChild(firstOpt);
    state.categories.forEach((cat) => {
      const opt = document.createElement("option");
      opt.value = cat;
      opt.textContent = cat;
      sel.appendChild(opt);
    });
  });
}

function buildCategorySelect(selectedValue, onChange) {
  const sel = document.createElement("select");
  sel.className = "select-input";
  sel.style.width = "auto";
  sel.style.minWidth = "190px";
  state.categories.forEach((cat) => {
    const opt = document.createElement("option");
    opt.value = cat;
    opt.textContent = cat;
    if (cat === selectedValue) opt.selected = true;
    sel.appendChild(opt);
  });
  sel.addEventListener("change", () => onChange(sel.value));
  return sel;
}

function updateDynamicFavicon(workerState) {
  const link = $("favicon-link");
  if (!link) return;
  const colors = {
    idle: "#3862e0",
    running: "#16a34a",
    paused_auth: "#d97706",
    git_conflict: "#dc2626",
  };
  const fill = colors[workerState] || colors.idle;
  if (workerState === "idle" || !workerState) {
    link.href = "/static/favicon.svg";
    return;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect x="4" y="4" width="56" height="56" rx="15" fill="${fill}"/><polygon points="25,18 25,46 45,32" fill="#fafcff"/></svg>`;
  link.href = `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

function renderWorkerSnapshot(snap) {
  state.worker = snap;
  updateDynamicFavicon(snap.state);
  const bar = $("worker-bar");
  bar.classList.toggle("is-paused", snap.state === "paused_auth");
  bar.classList.toggle("is-conflict", snap.state === "git_conflict");

  const badge = $("worker-badge");
  const stateMap = {
    idle: ["Ожидание", ""],
    running: ["В работе", "is-running"],
    paused_auth: ["Пауза: вход / капча", "is-warn"],
    git_conflict: ["Конфликт Git", "is-err"],
  };
  const [label, cls] = stateMap[snap.state] || [snap.state, ""];
  badge.textContent = label;
  badge.className = `state-badge ${cls}`.trim();

  $("worker-message").textContent = snap.message || "Ожидание задач";
  $("worker-next").textContent = snap.next_scheduled_at ? `Автозапуск: ${snap.next_scheduled_at}` : "";

  const progWrap = $("worker-progress-wrap");
  const showProg = snap.state === "running";
  progWrap.hidden = !showProg;
  if (showProg) {
    const pct = Math.max(0, Math.min(100, Number(snap.progress_pct || 0)));
    $("worker-progress-fill").style.width = `${pct}%`;
    $("worker-progress-num").textContent = `${Math.round(pct)}%`;
  }

  $("worker-auth-action").hidden = snap.state !== "paused_auth";
  $("slot-counter").textContent = `Слоты: ${snap.today_scheduled_count ?? 0} / ${snap.daily_limit ?? 1}`;
  $("quick-schedule-toggle").checked = Boolean(snap.schedule_enabled);

  const authDot = $("auth-dot");
  if (snap.authorized === true) {
    authDot.className = "pill-dot is-ok";
    $("auth-label").textContent = "RUTUBE: активна";
  } else if (snap.authorized === false) {
    authDot.className = "pill-dot is-err";
    $("auth-label").textContent = "RUTUBE: нужен вход";
  } else {
    authDot.className = "pill-dot";
    $("auth-label").textContent = "RUTUBE: профиль готов";
  }

  const gitLabel = $("git-label");
  if (gitLabel) {
    if (snap.last_git_status) {
      const gitNames = {
        synced: "синхронизировано",
        committed: "сохранено локально",
        pulled: "обновлено",
        up_to_date: "актуально",
        noop: "актуально",
        diverged: "ветки разошлись",
        dirty: "есть локальные правки",
        push_failed: "ошибка отправки",
      };
      gitLabel.textContent = `Git: ${gitNames[snap.last_git_status] || snap.last_git_status}`;
    } else {
      gitLabel.textContent = "Git: готов";
    }
  }

  if (snap.update_available !== undefined) {
    const ver = snap.latest_version || state.updates?.latest?.version || "";
    renderUpdatePill(Boolean(snap.update_available), ver);
  }
  if (snap.update_in_progress !== undefined) {
    renderUpdateOperation(
      Boolean(snap.update_in_progress),
      snap.update_op_progress_pct ?? 0,
      snap.update_op_message || ""
    );
  }
  if (snap.cloud_sync_enabled !== undefined) {
    renderCloudSync({
      ...(state.cloudSync || {}),
      enabled: Boolean(snap.cloud_sync_enabled),
      status: snap.cloud_sync_status ?? null,
      login: snap.cloud_sync_login ?? null,
      last_synced_at: snap.cloud_sync_last_at ?? state.cloudSync?.last_synced_at ?? null,
      message: snap.cloud_sync_message ?? "",
    });
  }
  syncUpdateButtonsDisabled();
  syncCloudButtonsDisabled();
}

function renderPreview() {
  const wrap = $("preview-container");
  const list = $("preview-list");
  list.innerHTML = "";

  if (!state.previewVideos.length) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  $("preview-summary").textContent = `Роликов: ${state.previewVideos.length}`;

  if (state.addMode === "series" && !$("input-series-title").value.trim()) {
    $("input-series-title").value = state.previewVideos[0].title;
  }

  state.previewVideos.forEach((vid, idx) => {
    const row = document.createElement("div");
    row.className = "video-row";

    const num = document.createElement("div");
    num.className = "row-index";
    num.textContent = String(idx + 1);

    const thumb = document.createElement("div");
    thumb.className = "thumb-box";
    if (vid.thumbnail_url) {
      const img = document.createElement("img");
      img.src = vid.thumbnail_url;
      img.alt = "";
      img.loading = "lazy";
      thumb.appendChild(img);
    }
    if (vid.duration_sec) {
      const dur = document.createElement("span");
      dur.className = "duration-tag";
      dur.textContent = formatDuration(vid.duration_sec);
      thumb.appendChild(dur);
    }

    const fields = document.createElement("div");
    fields.className = "row-fields";

    const titleInput = document.createElement("input");
    titleInput.type = "text";
    titleInput.className = "text-input";
    titleInput.maxLength = 100;
    titleInput.value = vid.title;

    const metaLine = document.createElement("div");
    metaLine.className = "row-meta-line";

    const counter = document.createElement("span");
    counter.className = "char-counter";
    counter.textContent = `${vid.title.length}/100`;

    titleInput.addEventListener("input", () => {
      vid.title = titleInput.value;
      counter.textContent = `${vid.title.length}/100`;
    });

    const catSelect = buildCategorySelect(vid.category, (newCat) => {
      vid.category = newCat;
    });

    metaLine.appendChild(catSelect);
    metaLine.appendChild(counter);

    if (vid.already_published) {
      const dupBadge = document.createElement("span");
      dupBadge.className = "state-badge is-warn";
      dupBadge.textContent = "Уже на канале";
      metaLine.appendChild(dupBadge);
    }

    fields.appendChild(titleInput);
    fields.appendChild(metaLine);

    const controls = document.createElement("div");
    controls.className = "row-controls";

    const upBtn = document.createElement("button");
    upBtn.type = "button";
    upBtn.className = "btn-ghost btn-sm";
    upBtn.textContent = "Вверх";
    upBtn.disabled = idx === 0;
    upBtn.addEventListener("click", () => {
      const tmp = state.previewVideos[idx - 1];
      state.previewVideos[idx - 1] = state.previewVideos[idx];
      state.previewVideos[idx] = tmp;
      renderPreview();
    });

    const downBtn = document.createElement("button");
    downBtn.type = "button";
    downBtn.className = "btn-ghost btn-sm";
    downBtn.textContent = "Вниз";
    downBtn.disabled = idx === state.previewVideos.length - 1;
    downBtn.addEventListener("click", () => {
      const tmp = state.previewVideos[idx + 1];
      state.previewVideos[idx + 1] = state.previewVideos[idx];
      state.previewVideos[idx] = tmp;
      renderPreview();
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-danger btn-sm";
    delBtn.textContent = "Убрать";
    delBtn.addEventListener("click", () => {
      state.previewVideos.splice(idx, 1);
      renderPreview();
    });

    controls.append(upBtn, downBtn, delBtn);
    row.append(num, thumb, fields, controls);
    list.appendChild(row);
  });
}

function renderQueue() {
  const pendingCount = state.queueItems.filter((i) => i.status !== "published").length;
  $("queue-count").textContent = String(pendingCount);
  const container = $("queue-list");
  container.innerHTML = "";

  if (!state.queueItems.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = "<p>Очередь пуста. Добавьте одиночные ролики или сериал на вкладке «+ Добавить», чтобы выложить их сразу или по расписанию.</p>";
    container.appendChild(empty);
    return;
  }

  state.queueItems.forEach((item, itemIdx) => {
    const box = document.createElement("article");
    box.className = "queue-item";

    const head = document.createElement("div");
    head.className = "queue-item-head";

    const titleGroup = document.createElement("div");
    titleGroup.className = "queue-title-group";

    const kindBadge = document.createElement("span");
    kindBadge.className = "state-badge";
    kindBadge.textContent = item.kind === "series" ? `Сериал (${item.videos.length} ч.)` : "Одиночное видео";

    const [stText, stCls] = statusLabel(item.status);
    const stBadge = document.createElement("span");
    stBadge.className = `state-badge ${stCls}`.trim();
    stBadge.textContent = stText;

    titleGroup.append(kindBadge, stBadge);

    let seriesTitleInput = null;
    if (item.kind === "series") {
      seriesTitleInput = document.createElement("input");
      seriesTitleInput.type = "text";
      seriesTitleInput.className = "text-input series-inline-input";
      seriesTitleInput.value = item.series_title || "";
      seriesTitleInput.maxLength = 100;
      titleGroup.appendChild(seriesTitleInput);
    } else {
      const strong = document.createElement("strong");
      strong.textContent = item.videos[0]?.title || item.id;
      titleGroup.appendChild(strong);
    }

    if (item.rutube_playlist_url) {
      const plLink = document.createElement("a");
      plLink.href = item.rutube_playlist_url;
      plLink.target = "_blank";
      plLink.rel = "noopener";
      plLink.textContent = "Плейлист на RUTUBE";
      titleGroup.appendChild(plLink);
    }

    const actions = document.createElement("div");
    actions.className = "toolbar-actions";

    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "btn-secondary btn-sm js-queue-save";
    saveBtn.textContent = "Сохранить правки";
    saveBtn.hidden = true;

    const markDirty = () => {
      saveBtn.hidden = false;
    };
    if (seriesTitleInput) {
      seriesTitleInput.addEventListener("input", markDirty);
    }

    saveBtn.addEventListener("click", async () => {
      try {
        await apiFetch(`/api/queue/${item.id}`, {
          method: "PATCH",
          body: JSON.stringify({
            series_title: seriesTitleInput ? seriesTitleInput.value : null,
            video_updates: item.videos.map((v) => ({
              youtube_id: v.youtube_id,
              title: v.title,
              category: v.category,
            })),
            reorder_video_ids: item.videos.map((v) => v.youtube_id),
          }),
        });
        showToast("Изменения карточки сохранены");
        await refreshQueue();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    const isItemRunning = item.status === "running";
    const isStatusCheck =
      item.status === "processing" ||
      item.status === "moderation" ||
      item.status === "awaiting_series";

    if (item.status !== "published") {
      const runBtn = document.createElement("button");
      runBtn.type = "button";
      runBtn.className = "btn-primary btn-sm";
      runBtn.disabled = isItemRunning;
      const defaultRunLabel = isStatusCheck
        ? "Проверить статус сейчас"
        : item.status === "paused_auth" || item.status === "failed" || item.status === "rejected"
          ? "Продолжить догрузку"
          : "Выложить сейчас";
      if (isItemRunning) {
        runBtn.textContent = "Выполняется...";
      } else {
        runBtn.textContent = defaultRunLabel;
      }
      runBtn.addEventListener("click", async () => {
        runBtn.disabled = true;
        runBtn.textContent = isStatusCheck ? "Проверка..." : "Запуск...";
        try {
          await apiFetch("/api/run", {
            method: "POST",
            body: JSON.stringify({ item_id: item.id }),
          });
          showToast(isStatusCheck ? "Проверка статуса на RUTUBE запущена" : "Задача поставлена на выполнение");
          setTimeout(() => {
            if (!isEditingQueue()) refreshQueue();
          }, isStatusCheck ? 1200 : 250);
        } catch (err) {
          runBtn.disabled = false;
          runBtn.textContent = defaultRunLabel;
          showToast(err.message, true);
        }
      });
      actions.appendChild(runBtn);
    }

    const upItemBtn = document.createElement("button");
    upItemBtn.type = "button";
    upItemBtn.className = "btn-ghost btn-sm";
    upItemBtn.textContent = "Вверх";
    upItemBtn.disabled = itemIdx === 0 || isItemRunning;
    upItemBtn.addEventListener("click", () => moveQueueItem(itemIdx, -1));

    const downItemBtn = document.createElement("button");
    downItemBtn.type = "button";
    downItemBtn.className = "btn-ghost btn-sm";
    downItemBtn.textContent = "Вниз";
    downItemBtn.disabled = itemIdx === state.queueItems.length - 1 || isItemRunning;
    downItemBtn.addEventListener("click", () => moveQueueItem(itemIdx, 1));

    const delItemBtn = document.createElement("button");
    delItemBtn.type = "button";
    delItemBtn.className = "btn-danger btn-sm";
    delItemBtn.textContent = "Удалить";
    delItemBtn.disabled = isItemRunning;
    delItemBtn.addEventListener("click", async () => {
      try {
        await apiFetch(`/api/queue/${item.id}`, { method: "DELETE" });
        await refreshQueue();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    actions.prepend(saveBtn);
    actions.append(upItemBtn, downItemBtn, delItemBtn);
    head.append(titleGroup, actions);
    box.appendChild(head);

    const rows = document.createElement("div");
    rows.className = "video-rows";

    item.videos.forEach((vid, vIdx) => {
      const vRow = document.createElement("div");
      vRow.className = "video-row";

      const num = document.createElement("div");
      num.className = "row-index";
      num.textContent = String(vIdx + 1);

      const thumb = document.createElement("div");
      thumb.className = "thumb-box";
      if (vid.thumbnail_url) {
        const img = document.createElement("img");
        img.src = vid.thumbnail_url;
        img.alt = "";
        img.loading = "lazy";
        thumb.appendChild(img);
      }
      if (vid.duration_sec) {
        const dTag = document.createElement("span");
        dTag.className = "duration-tag";
        dTag.textContent = formatDuration(vid.duration_sec);
        thumb.appendChild(dTag);
      }

      const fields = document.createElement("div");
      fields.className = "row-fields";

      const tInput = document.createElement("input");
      tInput.type = "text";
      tInput.className = "text-input";
      tInput.value = vid.title;
      tInput.maxLength = 100;
      const isVidLocked =
        vid.status === "published" ||
        vid.status === "running" ||
        vid.status === "processing" ||
        vid.status === "moderation";
      tInput.disabled = isVidLocked;
      tInput.addEventListener("input", () => {
        vid.title = tInput.value;
        markDirty();
      });

      const metaLine = document.createElement("div");
      metaLine.className = "row-meta-line";

      const catSel = buildCategorySelect(vid.category, (newCat) => {
        vid.category = newCat;
        markDirty();
      });
      catSel.disabled = isVidLocked;

      let [vStText, vStCls] = statusLabel(vid.status);
      if (vid.status === "processing" && vid.processing_pct != null) {
        vStText = `Обработка (${Math.round(vid.processing_pct)}%)`;
      }
      const vBadge = document.createElement("span");
      vBadge.className = `state-badge ${vStCls}`.trim();
      vBadge.textContent = vStText;

      metaLine.append(catSel, vBadge);

      const ytLink = document.createElement("a");
      ytLink.href = vid.youtube_url;
      ytLink.target = "_blank";
      ytLink.rel = "noopener";
      ytLink.textContent = `YouTube (${vid.youtube_id})`;
      metaLine.appendChild(ytLink);

      if (vid.rutube_url) {
        const rtLink = document.createElement("a");
        rtLink.href = vid.rutube_url;
        rtLink.target = "_blank";
        rtLink.rel = "noopener";
        rtLink.textContent = "Открыть на RUTUBE";
        metaLine.appendChild(rtLink);
      }

      if (vid.error) {
        const errSpan = document.createElement("span");
        errSpan.style.color = "var(--err)";
        errSpan.textContent = vid.error;
        metaLine.appendChild(errSpan);
      }

      fields.append(tInput, metaLine);

      const vControls = document.createElement("div");
      vControls.className = "row-controls";
      if (item.videos.length > 1 && item.status !== "published") {
        const vUp = document.createElement("button");
        vUp.type = "button";
        vUp.className = "btn-ghost btn-sm";
        vUp.textContent = "Вверх";
        vUp.disabled = vIdx === 0;
        vUp.addEventListener("click", () => {
          const t = item.videos[vIdx - 1];
          item.videos[vIdx - 1] = item.videos[vIdx];
          item.videos[vIdx] = t;
          renderQueue();
          showToast("Порядок серий изменён - нажмите «Сохранить правки»");
        });

        const vDown = document.createElement("button");
        vDown.type = "button";
        vDown.className = "btn-ghost btn-sm";
        vDown.textContent = "Вниз";
        vDown.disabled = vIdx === item.videos.length - 1;
        vDown.addEventListener("click", () => {
          const t = item.videos[vIdx + 1];
          item.videos[vIdx + 1] = item.videos[vIdx];
          item.videos[vIdx] = t;
          renderQueue();
          showToast("Порядок серий изменён - нажмите «Сохранить правки»");
        });
        vControls.append(vUp, vDown);
      }

      vRow.append(num, thumb, fields, vControls);
      rows.appendChild(vRow);
    });

    box.appendChild(rows);
    container.appendChild(box);
  });
}

async function moveQueueItem(index, delta) {
  const nextIndex = index + delta;
  if (nextIndex < 0 || nextIndex >= state.queueItems.length) return;
  const ids = state.queueItems.map((it) => it.id);
  const tmp = ids[index];
  ids[index] = ids[nextIndex];
  ids[nextIndex] = tmp;
  try {
    const res = await apiFetch("/api/queue/reorder", {
      method: "POST",
      body: JSON.stringify({ ordered_ids: ids }),
    });
    state.queueItems = res.items;
    renderQueue();
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderPlaylists() {
  $("playlists-count").textContent = String(state.playlists.length);
  const container = $("playlists-list");
  container.innerHTML = "";

  if (!state.playlists.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = "<p>Подписок пока нет. Подключите YouTube-плейлист на вкладке «+ Добавить», чтобы приложение автоматически брало из него по одному новому ролику по расписанию.</p>";
    container.appendChild(empty);
    return;
  }

  state.playlists.forEach((pl) => {
    const card = document.createElement("article");
    card.className = "queue-item";

    const head = document.createElement("div");
    head.className = "queue-item-head";

    const info = document.createElement("div");
    info.className = "queue-title-group";

    const toggleLabel = document.createElement("label");
    toggleLabel.className = "check-row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = Boolean(pl.enabled);
    cb.addEventListener("change", async () => {
      try {
        await apiFetch(`/api/playlists/${pl.id}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: cb.checked }),
        });
        await refreshPlaylists();
      } catch (err) {
        showToast(err.message, true);
      }
    });
    const strong = document.createElement("strong");
    strong.textContent = pl.title;
    toggleLabel.append(cb, strong);

    const catTag = document.createElement("span");
    catTag.className = "state-badge";
    catTag.textContent = pl.category_override ? `Категория: ${pl.category_override}` : "Автоподбор категории";

    const link = document.createElement("a");
    link.href = pl.playlist_url;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = "Открыть на YouTube";

    info.append(toggleLabel, catTag, link);

    const actions = document.createElement("div");
    actions.className = "toolbar-actions";
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-danger btn-sm";
    delBtn.textContent = "Удалить";
    delBtn.addEventListener("click", async () => {
      try {
        await apiFetch(`/api/playlists/${pl.id}`, { method: "DELETE" });
        await refreshPlaylists();
      } catch (err) {
        showToast(err.message, true);
      }
    });
    actions.appendChild(delBtn);

    head.append(info, actions);
    card.appendChild(head);
    container.appendChild(card);
  });
}

function renderDataDirAndMeta(settings, meta = {}, forceInputSync = false) {
  const s = settings || {};
  const appVersion = meta.app_version ?? s.app_version ?? state.appVersion ?? "";
  const gitAvailable = Boolean(
    meta.git_sync_available !== undefined
      ? meta.git_sync_available
      : s.git_sync_available !== undefined
        ? s.git_sync_available
        : state.gitSyncAvailable
  );
  const dataDir = meta.data_dir ?? s.data_dir ?? state.dataDir ?? "";
  const dataDirOverride =
    meta.data_dir_override !== undefined
      ? meta.data_dir_override
      : s.data_dir_override !== undefined
        ? s.data_dir_override
        : state.dataDirOverride;

  state.appVersion = appVersion;
  state.isFrozen = Boolean(
    meta.is_frozen !== undefined
      ? meta.is_frozen
      : s.is_frozen !== undefined
        ? s.is_frozen
        : state.isFrozen
  );
  state.gitSyncAvailable = gitAvailable;
  state.dataDir = dataDir;
  state.dataDirOverride = dataDirOverride;

  const gitPill = $("git-pill");
  if (gitPill) {
    gitPill.hidden = !gitAvailable;
  }

  const versionBadge = $("app-version");
  if (versionBadge) {
    if (appVersion) {
      versionBadge.textContent = `v${appVersion}`;
      versionBadge.hidden = false;
    } else {
      versionBadge.hidden = true;
    }
  }

  const settingsVersion = $("settings-app-version");
  if (settingsVersion) {
    settingsVersion.textContent = appVersion ? `Версия v${appVersion}` : "";
  }

  const modeBadge = $("data-dir-mode-badge");
  if (modeBadge) {
    if (gitAvailable) {
      modeBadge.textContent = "Git-синхронизация активна";
      modeBadge.className = "state-badge is-ok";
    } else if (dataDirOverride) {
      modeBadge.textContent = "Внешняя папка (облачный диск)";
      modeBadge.className = "state-badge is-running";
    } else {
      modeBadge.textContent = "Локально на этом ПК";
      modeBadge.className = "state-badge";
    }
  }

  const currentPathEl = $("data-dir-current-path");
  if (currentPathEl) {
    currentPathEl.textContent = dataDir || "";
  }

  const inputEl = $("input-data-dir");
  if (inputEl && (forceInputSync || document.activeElement !== inputEl)) {
    inputEl.value = dataDirOverride || dataDir || "";
  }

  const resetBtn = $("btn-reset-data-dir");
  if (resetBtn) {
    resetBtn.disabled = !dataDirOverride;
  }
}

function formatMigrationToast(migration, prefix) {
  const report = migration || {};
  const values = Object.values(report);
  const copied = values.filter((v) => v === "copied").length;
  const kept = values.filter((v) => v === "kept_existing").length;
  const parts = [];
  if (kept > 0) {
    parts.push("существующие файлы сохранены");
  }
  if (copied > 0) {
    parts.push(`скопировано: ${copied}`);
  }
  if (!parts.length) {
    return prefix;
  }
  const summary = parts.join(", ");
  return `${prefix}. ${summary.charAt(0).toUpperCase()}${summary.slice(1)}`;
}

function renderSettings(s, meta = {}, forceInputSync = false) {
  state.settings = s;
  $("set-schedule-enabled").checked = Boolean(s.schedule_enabled);
  $("quick-schedule-toggle").checked = Boolean(s.schedule_enabled);
  $("set-catch-up").checked = Boolean(s.catch_up_enabled);
  $("set-headless").checked = Boolean(s.headless);
  $("set-autostart").checked = Boolean(s.autostart_windows);
  $("set-schedule-time").value = s.schedule_time || "18:00";
  $("set-daily-limit").value = String(s.daily_limit ?? 1);
  $("set-max-height").value = String(s.max_height ?? 1080);
  if ($("set-upload-engine")) {
    $("set-upload-engine").value = s.upload_engine || "auto";
  }
  if ($("set-auto-check-updates") && s.auto_check_updates !== undefined) {
    $("set-auto-check-updates").checked = Boolean(s.auto_check_updates);
  }
  renderDataDirAndMeta(s, meta, forceInputSync);
}

function renderUpdatePill(updateAvailable, latestVersion) {
  const pill = $("update-pill");
  const label = $("update-pill-label");
  if (!pill || !label) return;
  if (updateAvailable && latestVersion) {
    label.textContent = `Обновление ${latestVersion}`;
    pill.hidden = false;
  } else {
    pill.hidden = true;
  }
}

function syncUpdateButtonsDisabled() {
  const workerBusy = state.worker.state === "running";
  const opBusy = Boolean(state.worker.update_in_progress || state.updates?.update_in_progress);
  const installBtn = $("btn-install-update");
  if (installBtn && !installBtn.dataset.busy) {
    installBtn.disabled = workerBusy || opBusy;
  }
  const ytdlpBtn = $("btn-update-yt-dlp");
  if (ytdlpBtn && !ytdlpBtn.dataset.busy) {
    ytdlpBtn.disabled = workerBusy || opBusy;
  }
}

function syncCloudButtonsDisabled() {
  const workerBusy = state.worker.state === "running";
  for (const id of ["btn-cloud-sync", "btn-yandex-sync", "btn-yandex-confirm"]) {
    const btn = $(id);
    if (btn && !btn.dataset.busy) {
      btn.disabled = workerBusy;
    }
  }
}

function renderCloudSync(cloud) {
  const info = cloud || { enabled: false, status: "disabled", login: null, last_synced_at: null, message: "" };
  state.cloudSync = info;
  const enabled = Boolean(info.enabled);
  const status = info.status || (enabled ? "noop" : "disabled");
  const login = info.login || info.display_name || "";

  const pill = $("cloud-pill");
  const dot = $("cloud-dot");
  const pillLabel = $("cloud-label");
  if (pill) {
    pill.hidden = !enabled;
  }
  if (dot && pillLabel) {
    if (status === "auth_required") {
      dot.className = "pill-dot is-warn";
      pillLabel.textContent = "Яндекс Диск: нужен вход";
    } else if (status === "error") {
      dot.className = "pill-dot is-err";
      pillLabel.textContent = "Яндекс Диск: ошибка сети";
    } else {
      dot.className = "pill-dot is-ok";
      pillLabel.textContent = "Яндекс Диск";
    }
  }

  const badge = $("yandex-status-badge");
  const statusText = $("yandex-status-text");
  if (badge) {
    if (!enabled) {
      badge.textContent = "Не подключён";
      badge.className = "state-badge";
    } else if (status === "auth_required") {
      badge.textContent = "Требуется повторный вход";
      badge.className = "state-badge is-warn";
    } else if (status === "error") {
      badge.textContent = "Ошибка сети";
      badge.className = "state-badge is-err";
    } else {
      badge.textContent = login ? `Подключён: ${login}` : "Подключён";
      badge.className = "state-badge is-ok";
    }
  }

  if (statusText) {
    if (enabled && (status === "auth_required" || status === "error") && info.message) {
      statusText.textContent = info.message;
    } else {
      statusText.textContent =
        "Автоматически синхронизирует и объединяет историю, очередь и подписки между вашими ПК через приватную папку приложения на Яндекс Диске.";
    }
  }

  const discActions = $("yandex-disconnected-actions");
  if (discActions) {
    discActions.hidden = enabled;
  }

  const connBox = $("yandex-connected-box");
  if (connBox) {
    connBox.hidden = !enabled;
  }

  const codeBox = $("yandex-code-box");
  if (codeBox && enabled && status !== "auth_required") {
    codeBox.hidden = true;
  }

  const loginEl = $("yandex-account-login");
  if (loginEl) {
    loginEl.textContent = login || "Яндекс Диск";
  }

  const lastSyncedEl = $("yandex-last-synced");
  if (lastSyncedEl) {
    lastSyncedEl.textContent = info.last_synced_at
      ? `Последняя синхронизация: ${formatIsoDate(info.last_synced_at)}`
      : "Синхронизация ещё не выполнялась";
  }

  const reconnectBtn = $("btn-yandex-reconnect");
  if (reconnectBtn) {
    reconnectBtn.hidden = !(enabled && status === "auth_required");
  }

  syncCloudButtonsDisabled();
}

async function refreshCloudStatus() {
  try {
    const data = await apiFetch("/api/cloud/yandex/status");
    renderCloudSync(data);
  } catch (_err) {
    // Ошибку статуса облака не делаем критичной
  }
}

function renderUpdateOperation(inProgress, progressPct, message) {
  const wrap = $("update-op-progress-wrap");
  if (!wrap) return;
  wrap.hidden = !inProgress;
  if (inProgress) {
    const rawPct = Number(progressPct);
    const pct = Number.isFinite(rawPct) ? Math.max(0, Math.min(100, rawPct)) : 0;
    const fill = $("update-op-progress-fill");
    const num = $("update-op-progress-num");
    const msg = $("update-op-message");
    if (fill) fill.style.width = `${pct}%`;
    if (num) num.textContent = `${Math.round(pct)}%`;
    if (msg) msg.textContent = message || "Выполняется обновление...";
  }
  syncUpdateButtonsDisabled();
}

function renderUpdates(upd) {
  if (!upd) return;
  state.updates = upd;
  if (upd.is_frozen !== undefined) {
    state.isFrozen = Boolean(upd.is_frozen);
  }

  const curVerEl = $("update-current-version");
  if (curVerEl) {
    const ver = upd.current_version || state.appVersion || "";
    curVerEl.textContent = ver ? `v${ver}` : "";
  }

  const lastCheckedEl = $("update-last-checked");
  if (lastCheckedEl) {
    lastCheckedEl.textContent = upd.checked_at
      ? `Последняя проверка: ${formatIsoDate(upd.checked_at)}`
      : "Проверка ещё не выполнялась";
  }

  const badge = $("update-status-badge");
  const statusText = $("update-status-text");
  const notesWrap = $("update-release-notes-wrap");
  const notesTitle = $("update-release-notes-title");
  const notesEl = $("update-release-notes");
  const installBtn = $("btn-install-update");
  const autoCb = $("set-auto-check-updates");

  if (autoCb && upd.auto_check_updates !== undefined) {
    autoCb.checked = Boolean(upd.auto_check_updates);
  }

  const latest = upd.latest || null;
  const available = Boolean(upd.update_available && latest);

  if (badge && statusText) {
    if (upd.error) {
      badge.textContent = "Ошибка проверки";
      badge.className = "state-badge is-err";
      statusText.textContent = upd.error;
    } else if (available) {
      badge.textContent = `Доступна v${latest.version}`;
      badge.className = "state-badge is-warn";
      statusText.textContent = upd.is_frozen
        ? "Найдена новая версия. Установщик будет скачан с GitHub и проверен по SHA-256."
        : "Найдена новая версия. Приложение запущено из исходников - откройте релиз на GitHub.";
    } else if (upd.checked_at) {
      badge.textContent = "Актуальная версия";
      badge.className = "state-badge is-ok";
      statusText.textContent = "Установлена последняя доступная версия программы.";
    } else {
      badge.textContent = "Не проверялось";
      badge.className = "state-badge";
      statusText.textContent =
        "Обновления загружаются с GitHub Releases с обязательной проверкой контрольной суммы SHA-256.";
    }
  }

  if (notesWrap && notesEl) {
    if (available && latest.notes) {
      if (notesTitle) {
        notesTitle.textContent = `Что нового в v${latest.version}`;
      }
      notesEl.textContent = latest.notes;
      notesWrap.hidden = false;
    } else {
      notesEl.textContent = "";
      notesWrap.hidden = true;
    }
  }

  if (installBtn) {
    if (available) {
      installBtn.hidden = false;
      if (!installBtn.dataset.busy) {
        installBtn.textContent = upd.is_frozen
          ? `Установить обновление ${latest.version}`
          : `Открыть релиз ${latest.version} на GitHub`;
      }
    } else {
      installBtn.hidden = true;
    }
  }

  const ytdlpVer = $("yt-dlp-version");
  if (ytdlpVer) {
    ytdlpVer.textContent = upd.yt_dlp_version || "не определена";
    ytdlpVer.className = upd.yt_dlp_version ? "state-badge is-ok" : "state-badge";
  }

  const ytdlpPath = $("yt-dlp-path");
  if (ytdlpPath) {
    ytdlpPath.textContent = upd.yt_dlp_path || "";
  }

  renderUpdatePill(available, latest ? latest.version : "");
  const op = upd.operation || {};
  renderUpdateOperation(Boolean(upd.update_in_progress), op.progress_pct ?? 0, op.message || "");
}

async function refreshUpdates() {
  try {
    const data = await apiFetch("/api/updates/status");
    renderUpdates(data);
  } catch (_err) {
    // Ошибку статуса обновлений не делаем критичной при открытии панели
  }
}

function renderHistory() {
  $("history-count").textContent = String(state.historyEntries.filter((e) => e.status === "published").length);
  const tbody = $("history-tbody");
  tbody.innerHTML = "";

  const q = ($("history-search").value || "").trim().toLowerCase();
  const filter = $("history-filter").value;

  const filtered = state.historyEntries.filter((e) => {
    if (filter !== "all" && e.status !== filter) return false;
    if (!q) return true;
    return (
      (e.title || "").toLowerCase().includes(q) ||
      (e.youtube_id || "").toLowerCase().includes(q) ||
      (e.category || "").toLowerCase().includes(q)
    );
  });

  if (!filtered.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "num-cell";
    td.textContent = "Записей по выбранному фильтру нет.";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  filtered.forEach((e) => {
    const tr = document.createElement("tr");

    const tdDate = document.createElement("td");
    tdDate.className = "num-cell";
    tdDate.textContent = formatIsoDate(e.uploaded_at);

    const tdTitle = document.createElement("td");
    tdTitle.textContent = e.title || e.youtube_id;

    const tdCat = document.createElement("td");
    tdCat.textContent = e.category || "";

    const tdTrig = document.createElement("td");
    tdTrig.textContent = e.trigger === "scheduled" ? "По расписанию" : "Вручную";

    const tdStatus = document.createElement("td");
    const [stText, stCls] = statusLabel(e.status);
    const badge = document.createElement("span");
    badge.className = `state-badge ${stCls}`.trim();
    badge.textContent = stText;
    if (e.error) {
      badge.title = e.error;
    }
    tdStatus.appendChild(badge);

    const tdLinks = document.createElement("td");
    const yt = document.createElement("a");
    yt.href = e.youtube_url;
    yt.target = "_blank";
    yt.rel = "noopener";
    yt.textContent = "YouTube";
    tdLinks.appendChild(yt);

    if (e.rutube_url) {
      tdLinks.append(" · ");
      const rt = document.createElement("a");
      rt.href = e.rutube_url;
      rt.target = "_blank";
      rt.rel = "noopener";
      rt.textContent = "RUTUBE";
      tdLinks.appendChild(rt);
    }

    if (e.playlist_url) {
      tdLinks.append(" · ");
      const pl = document.createElement("a");
      pl.href = e.playlist_url;
      pl.target = "_blank";
      pl.rel = "noopener";
      pl.textContent = "Сериал";
      tdLinks.appendChild(pl);
    }

    tr.append(tdDate, tdTitle, tdCat, tdTrig, tdStatus, tdLinks);
    tbody.appendChild(tr);
  });
}

async function refreshQueue() {
  const data = await apiFetch("/api/queue");
  state.queueItems = data.items || [];
  renderQueue();
}

async function refreshPlaylists() {
  const data = await apiFetch("/api/playlists");
  state.playlists = data.playlists || [];
  renderPlaylists();
}

async function refreshHistory() {
  const data = await apiFetch("/api/history");
  state.historyEntries = data.entries || [];
  renderHistory();
}

async function refreshAll() {
  const [cats, st] = await Promise.all([apiFetch("/api/categories"), apiFetch("/api/state")]);
  state.categories = cats.categories || [];
  populateCategorySelects();
  renderSettings(st.settings || {}, st);
  if (st.cloud_sync) {
    renderCloudSync(st.cloud_sync);
  }
  renderWorkerSnapshot(st.worker || {});
  await Promise.all([refreshQueue(), refreshPlaylists(), refreshHistory(), refreshUpdates()]);
}

function connectSse() {
  const dot = $("sse-indicator");
  const es = new EventSource("/api/events");
  es.onopen = () => {
    dot.classList.add("is-live");
  };
  es.onmessage = (ev) => {
    try {
      const prevState = state.worker.state;
      const prevItemId = state.worker.current_item_id;
      const prevVideoId = state.worker.current_video_id;
      const prevStage = state.worker.stage;
      const prevUpdateAvail = state.worker.update_available;
      const prevLatestVer = state.worker.latest_version;
      const prevUpdateBusy = state.worker.update_in_progress;
      const prevCloudLastAt = state.worker.cloud_sync_last_at;
      const prevCloudStatus = state.worker.cloud_sync_status;
      const snap = JSON.parse(ev.data);
      renderWorkerSnapshot(snap);

      const stateChanged = prevState !== undefined && prevState !== snap.state;
      const itemChanged = prevItemId !== undefined && prevItemId !== snap.current_item_id;
      const videoChanged = prevVideoId !== undefined && prevVideoId !== snap.current_video_id;
      const stageChanged = prevStage !== undefined && prevStage !== snap.stage;
      const updateChanged =
        (prevUpdateAvail !== undefined && prevUpdateAvail !== snap.update_available) ||
        (prevLatestVer !== undefined && prevLatestVer !== snap.latest_version) ||
        (prevUpdateBusy === true && snap.update_in_progress === false);
      const cloudSyncedNow =
        snap.cloud_sync_status === "synced" &&
        (prevCloudLastAt !== snap.cloud_sync_last_at || prevCloudStatus !== snap.cloud_sync_status);

      if (updateChanged) {
        refreshUpdates();
      }
      if (cloudSyncedNow) {
        if (isEditingQueue()) {
          state.pendingQueueRefresh = true;
        } else {
          refreshQueue();
        }
        refreshPlaylists();
        refreshHistory();
      }

      const syncStages = new Set([
        "uploading",
        "moderation_check",
        "history_sync",
        "series_done",
        "series_check",
      ]);

      if (stateChanged || itemChanged || videoChanged || stageChanged) {
        if (isEditingQueue()) {
          state.pendingQueueRefresh = true;
        } else {
          state.pendingQueueRefresh = false;
          refreshQueue();
        }
        if (
          stateChanged ||
          videoChanged ||
          syncStages.has(prevStage) ||
          syncStages.has(snap.stage)
        ) {
          refreshHistory();
        }
      }
    } catch (_e) {
      // Игнорируем некорректный пакет
    }
  };
  es.onerror = () => {
    dot.classList.remove("is-live");
  };
}

function bindActions() {
  $("btn-fetch-preview").addEventListener("click", async () => {
    const raw = $("input-urls").value || "";
    const urls = raw
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter((s) => s && !s.startsWith("#"));
    if (!urls.length) {
      showToast("Вставьте хотя бы одну ссылку YouTube", true);
      return;
    }
    const btn = $("btn-fetch-preview");
    btn.disabled = true;
    btn.textContent = "Загрузка метаданных...";
    try {
      const override = $("preview-cat-override").value || null;
      const res = await apiFetch("/api/preview", {
        method: "POST",
        body: JSON.stringify({ urls, category_override: override }),
      });
      state.previewVideos = res.videos || [];
      renderPreview();
      if (res.errors && res.errors.length) {
        showToast(`Не удалось разобрать ссылок: ${res.errors.length}`, true);
      }
    } catch (err) {
      showToast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "Подтянуть превью";
    }
  });

  $("btn-clear-preview").addEventListener("click", () => {
    $("input-urls").value = "";
    $("input-series-title").value = "";
    state.previewVideos = [];
    renderPreview();
  });

  async function submitPreviewToQueue(runImmediately) {
    if (!state.previewVideos.length) return;
    const kind = state.addMode === "series" ? "series" : "single";
    const seriesTitle = $("input-series-title").value.trim() || state.previewVideos[0].title;
    try {
      await apiFetch("/api/queue", {
        method: "POST",
        body: JSON.stringify({
          kind,
          series_title: kind === "series" ? seriesTitle : null,
          videos: state.previewVideos,
          run_immediately: runImmediately,
        }),
      });
      state.previewVideos = [];
      $("input-urls").value = "";
      $("input-series-title").value = "";
      renderPreview();
      await refreshQueue();
      showToast(runImmediately ? "Добавлено и запущено" : "Добавлено в очередь");
      document.querySelector('.tab[data-tab="queue"]').click();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  $("btn-enqueue-only").addEventListener("click", () => submitPreviewToQueue(false));
  $("btn-enqueue-and-run").addEventListener("click", () => submitPreviewToQueue(true));

  $("btn-add-playlist").addEventListener("click", async () => {
    const url = $("input-playlist-url").value.trim();
    if (!url) {
      showToast("Введите ссылку на YouTube-плейлист", true);
      return;
    }
    const btn = $("btn-add-playlist");
    btn.disabled = true;
    btn.textContent = "Проверка плейлиста...";
    try {
      const res = await apiFetch("/api/playlists", {
        method: "POST",
        body: JSON.stringify({
          playlist_url: url,
          title: $("input-playlist-title").value.trim() || null,
          category_override: $("select-playlist-category").value || null,
        }),
      });
      $("input-playlist-url").value = "";
      $("input-playlist-title").value = "";
      await refreshPlaylists();
      const countNote = res.entries_count != null ? ` (роликов: ${res.entries_count})` : "";
      showToast(`Плейлист подключён${countNote}`);
      document.querySelector('.tab[data-tab="playlists"]').click();
    } catch (err) {
      showToast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "Подключить плейлист";
    }
  });

  $("btn-run-all-queue").addEventListener("click", async () => {
    try {
      await apiFetch("/api/run", { method: "POST", body: JSON.stringify({}) });
      showToast("Очередь запущена");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  const runNextSlot = async () => {
    try {
      await apiFetch("/api/run", { method: "POST", body: JSON.stringify({ next_slot_only: true }) });
      showToast("Запущен следующий слот");
    } catch (err) {
      showToast(err.message, true);
    }
  };
  $("btn-run-next-slot").addEventListener("click", runNextSlot);
  $("btn-run-playlist-slot").addEventListener("click", runNextSlot);

  $("btn-check-auth").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/auth/check", { method: "POST" });
      showToast(res.authorized ? "Сессия Студии RUTUBE активна" : "Требуется вход в Студию RUTUBE", !res.authorized);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  const openLogin = async () => {
    try {
      await apiFetch("/api/auth/login", { method: "POST" });
      showToast("Окно браузера открыто. Войдите в аккаунт и закройте окно.");
    } catch (err) {
      showToast(err.message, true);
    }
  };
  $("btn-open-login").addEventListener("click", openLogin);
  $("btn-banner-login").addEventListener("click", openLogin);

  $("btn-git-pull").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/git/pull", { method: "POST" });
      await Promise.all([refreshQueue(), refreshPlaylists(), refreshHistory()]);
      showToast(res.git_sync.message || "Синхронизация выполнена", res.git_sync.status === "diverged");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  async function startYandexAuthFlow(triggerBtn) {
    if (triggerBtn) {
      triggerBtn.disabled = true;
    }
    try {
      const res = await apiFetch("/api/cloud/yandex/start", { method: "POST" });
      state.yandexAuthUrl = res.auth_url || "";
      if (state.yandexAuthUrl) {
        openExternalUrl(state.yandexAuthUrl);
      }
      const codeBox = $("yandex-code-box");
      if (codeBox) {
        codeBox.hidden = false;
      }
      const codeInput = $("input-yandex-code");
      if (codeInput) {
        codeInput.value = "";
        codeInput.focus();
      }
      showToast("Открыта страница Яндекса. Подтвердите доступ и вставьте код ниже");
    } catch (err) {
      showToast(err.message, true);
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
      }
    }
  }

  const yandexConnectBtn = $("btn-yandex-connect");
  if (yandexConnectBtn) {
    yandexConnectBtn.addEventListener("click", () => startYandexAuthFlow(yandexConnectBtn));
  }

  const yandexReconnectBtn = $("btn-yandex-reconnect");
  if (yandexReconnectBtn) {
    yandexReconnectBtn.addEventListener("click", () => startYandexAuthFlow(yandexReconnectBtn));
  }

  const yandexReopenBtn = $("btn-yandex-reopen");
  if (yandexReopenBtn) {
    yandexReopenBtn.addEventListener("click", () => {
      if (state.yandexAuthUrl) {
        openExternalUrl(state.yandexAuthUrl);
      } else {
        startYandexAuthFlow(yandexReopenBtn);
      }
    });
  }

  async function confirmYandexCode() {
    const codeInput = $("input-yandex-code");
    const confirmBtn = $("btn-yandex-confirm");
    const code = (codeInput?.value || "").trim();
    if (!code) {
      showToast("Вставьте 7-значный код подтверждения со страницы Яндекса", true);
      if (codeInput) codeInput.focus();
      return;
    }
    if (confirmBtn) {
      confirmBtn.dataset.busy = "1";
      confirmBtn.disabled = true;
      confirmBtn.textContent = "Подключение...";
    }
    try {
      const res = await apiFetch("/api/cloud/yandex/complete", {
        method: "POST",
        body: JSON.stringify({ code }),
      });
      if (codeInput) codeInput.value = "";
      const codeBox = $("yandex-code-box");
      if (codeBox) codeBox.hidden = true;
      state.yandexAuthUrl = "";
      if (res.cloud_sync) renderCloudSync(res.cloud_sync);
      if (res.worker) renderWorkerSnapshot(res.worker);
      await Promise.all([refreshQueue(), refreshPlaylists(), refreshHistory()]);
      const loginName = res.cloud_sync?.login ? ` (${res.cloud_sync.login})` : "";
      const syncMsg = res.sync?.message ? `. ${res.sync.message}` : "";
      showToast(`Яндекс Диск подключён${loginName}${syncMsg}`);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      if (confirmBtn) {
        delete confirmBtn.dataset.busy;
        confirmBtn.textContent = "Подтвердить код";
      }
      syncCloudButtonsDisabled();
    }
  }

  const yandexConfirmBtn = $("btn-yandex-confirm");
  if (yandexConfirmBtn) {
    yandexConfirmBtn.addEventListener("click", confirmYandexCode);
  }
  const yandexCodeInput = $("input-yandex-code");
  if (yandexCodeInput) {
    yandexCodeInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        confirmYandexCode();
      }
    });
  }

  async function triggerYandexSync(triggerBtn) {
    const prevText = triggerBtn ? triggerBtn.textContent : "";
    if (triggerBtn) {
      triggerBtn.dataset.busy = "1";
      triggerBtn.disabled = true;
      triggerBtn.textContent = "Синхронизация...";
    }
    try {
      const res = await apiFetch("/api/cloud/yandex/sync", { method: "POST" });
      if (res.cloud_sync) renderCloudSync(res.cloud_sync);
      if (res.worker) renderWorkerSnapshot(res.worker);
      await Promise.all([refreshQueue(), refreshPlaylists(), refreshHistory()]);
      showToast(res.sync?.message || "Синхронизация с Яндекс Диском выполнена");
    } catch (err) {
      showToast(err.message, true);
      await refreshCloudStatus();
    } finally {
      if (triggerBtn) {
        delete triggerBtn.dataset.busy;
        triggerBtn.textContent = prevText;
      }
      syncCloudButtonsDisabled();
    }
  }

  const cloudPillSyncBtn = $("btn-cloud-sync");
  if (cloudPillSyncBtn) {
    cloudPillSyncBtn.addEventListener("click", () => triggerYandexSync(cloudPillSyncBtn));
  }
  const yandexCardSyncBtn = $("btn-yandex-sync");
  if (yandexCardSyncBtn) {
    yandexCardSyncBtn.addEventListener("click", () => triggerYandexSync(yandexCardSyncBtn));
  }

  const yandexDisconnectBtn = $("btn-yandex-disconnect");
  if (yandexDisconnectBtn) {
    yandexDisconnectBtn.addEventListener("click", async () => {
      yandexDisconnectBtn.disabled = true;
      try {
        const res = await apiFetch("/api/cloud/yandex/disconnect", { method: "POST" });
        state.yandexAuthUrl = "";
        const codeBox = $("yandex-code-box");
        if (codeBox) codeBox.hidden = true;
        if (res.cloud_sync) renderCloudSync(res.cloud_sync);
        if (res.worker) renderWorkerSnapshot(res.worker);
        showToast("Яндекс Диск отключён. Локальные файлы базы сохранены");
      } catch (err) {
        showToast(err.message, true);
      } finally {
        yandexDisconnectBtn.disabled = false;
      }
    });
  }

  $("quick-schedule-toggle").addEventListener("change", async (ev) => {
    const enabled = ev.target.checked;
    try {
      const res = await apiFetch("/api/settings", {
        method: "PATCH",
        body: JSON.stringify({ schedule_enabled: enabled }),
      });
      renderSettings(res.settings);
      renderWorkerSnapshot(res.worker);
      showToast(enabled ? "Автопостинг на этом ПК включён" : "Автопостинг на этом ПК выключен");
    } catch (err) {
      ev.target.checked = !enabled;
      showToast(err.message, true);
    }
  });

  $("btn-save-settings").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/settings", {
        method: "PATCH",
        body: JSON.stringify({
          schedule_enabled: $("set-schedule-enabled").checked,
          catch_up_enabled: $("set-catch-up").checked,
          headless: $("set-headless").checked,
          autostart_windows: $("set-autostart").checked,
          schedule_time: $("set-schedule-time").value || "18:00",
          daily_limit: Number($("set-daily-limit").value || 1),
          max_height: Number($("set-max-height").value || 1080),
          upload_engine: $("set-upload-engine") ? $("set-upload-engine").value : "auto",
          auto_check_updates: $("set-auto-check-updates")
            ? $("set-auto-check-updates").checked
            : undefined,
        }),
      });
      renderSettings(res.settings);
      renderWorkerSnapshot(res.worker);
      showToast("Настройки сохранены");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  const chooseDataDirBtn = $("btn-choose-data-dir");
  if (chooseDataDirBtn) {
    chooseDataDirBtn.addEventListener("click", async () => {
      const pywebviewApi = window.pywebview && window.pywebview.api;
      if (pywebviewApi && typeof pywebviewApi.choose_data_dir === "function") {
        try {
          const picked = await pywebviewApi.choose_data_dir();
          if (picked && String(picked).trim()) {
            $("input-data-dir").value = String(picked).trim();
            showToast("Папка выбрана. Нажмите «Сохранить папку базы» для применения");
          }
        } catch (err) {
          showToast(err.message || "Не удалось открыть диалог выбора папки", true);
        }
        return;
      }
      const inputEl = $("input-data-dir");
      if (inputEl) {
        inputEl.focus();
        inputEl.select();
      }
      showToast("Вставьте путь к папке вручную (выбор через Проводник доступен в окне приложения)");
    });
  }

  async function applyDataDirChange(targetPath, isReset) {
    const saveBtn = $("btn-save-data-dir");
    const resetBtn = $("btn-reset-data-dir");
    const copyMissing = $("set-copy-missing-data") ? $("set-copy-missing-data").checked : true;
    if (saveBtn) saveBtn.disabled = true;
    if (resetBtn) resetBtn.disabled = true;
    try {
      const res = await apiFetch("/api/settings/data-dir", {
        method: "POST",
        body: JSON.stringify({
          data_dir: targetPath,
          copy_missing: copyMissing,
        }),
      });
      renderSettings(res.settings || {}, res, true);
      if (res.worker) {
        renderWorkerSnapshot(res.worker);
      }
      await Promise.all([refreshQueue(), refreshPlaylists(), refreshHistory()]);
      const prefix = isReset
        ? "База данных возвращена в локальную папку"
        : "Папка базы изменена";
      showToast(formatMigrationToast(res.migration, prefix));
    } catch (err) {
      showToast(err.message, true);
    } finally {
      if (saveBtn) saveBtn.disabled = false;
      if (resetBtn) resetBtn.disabled = !state.dataDirOverride;
    }
  }

  const saveDataDirBtn = $("btn-save-data-dir");
  if (saveDataDirBtn) {
    saveDataDirBtn.addEventListener("click", async () => {
      const rawPath = ($("input-data-dir")?.value || "").trim();
      if (!rawPath) {
        showToast("Укажите путь к папке базы данных или нажмите «Сбросить на локальную»", true);
        return;
      }
      await applyDataDirChange(rawPath, false);
    });
  }

  const resetDataDirBtn = $("btn-reset-data-dir");
  if (resetDataDirBtn) {
    resetDataDirBtn.addEventListener("click", async () => {
      await applyDataDirChange(null, true);
    });
  }

  const updatePill = $("update-pill");
  if (updatePill) {
    updatePill.addEventListener("click", () => {
      switchToTab("settings");
      const card = $("updates-card");
      if (card && typeof card.scrollIntoView === "function") {
        card.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
  }

  const autoUpdatesCb = $("set-auto-check-updates");
  if (autoUpdatesCb) {
    autoUpdatesCb.addEventListener("change", async (ev) => {
      const enabled = ev.target.checked;
      try {
        const res = await apiFetch("/api/settings", {
          method: "PATCH",
          body: JSON.stringify({ auto_check_updates: enabled }),
        });
        renderSettings(res.settings);
        showToast(
          enabled
            ? "Автоматическая проверка обновлений включена"
            : "Автоматическая проверка обновлений выключена"
        );
      } catch (err) {
        ev.target.checked = !enabled;
        showToast(err.message, true);
      }
    });
  }

  const checkUpdatesBtn = $("btn-check-updates");
  if (checkUpdatesBtn) {
    checkUpdatesBtn.addEventListener("click", async () => {
      checkUpdatesBtn.disabled = true;
      const prevText = checkUpdatesBtn.textContent;
      checkUpdatesBtn.textContent = "Проверка...";
      try {
        const res = await apiFetch("/api/updates/check", { method: "POST" });
        renderUpdates(res);
        if (res.error) {
          showToast(res.error, true);
        } else if (res.update_available && res.latest) {
          showToast(`Доступна новая версия ${res.latest.version}`);
        } else {
          showToast(`Установлена актуальная версия v${res.current_version}`);
        }
      } catch (err) {
        showToast(err.message, true);
      } finally {
        checkUpdatesBtn.disabled = false;
        checkUpdatesBtn.textContent = prevText;
      }
    });
  }

  const installUpdateBtn = $("btn-install-update");
  if (installUpdateBtn) {
    installUpdateBtn.addEventListener("click", async () => {
      installUpdateBtn.dataset.busy = "1";
      installUpdateBtn.disabled = true;
      const prevText = installUpdateBtn.textContent;
      installUpdateBtn.textContent = state.isFrozen ? "Скачивание..." : "Открытие...";
      try {
        const res = await apiFetch("/api/updates/install", { method: "POST" });
        if (res.mode === "dev" && res.release_url) {
          openExternalUrl(res.release_url);
          showToast(res.message || "Открыта страница релиза на GitHub");
        } else if (res.started) {
          showToast(res.message || "Установщик запущен, приложение закрывается для обновления");
        }
      } catch (err) {
        showToast(err.message, true);
      } finally {
        delete installUpdateBtn.dataset.busy;
        installUpdateBtn.textContent = prevText;
        syncUpdateButtonsDisabled();
      }
    });
  }

  const updateYtDlpBtn = $("btn-update-yt-dlp");
  if (updateYtDlpBtn) {
    updateYtDlpBtn.addEventListener("click", async () => {
      updateYtDlpBtn.dataset.busy = "1";
      updateYtDlpBtn.disabled = true;
      const prevText = updateYtDlpBtn.textContent;
      updateYtDlpBtn.textContent = "Обновление yt-dlp...";
      try {
        const res = await apiFetch("/api/updates/yt-dlp", { method: "POST" });
        await refreshUpdates();
        showToast(`yt-dlp обновлён до версии ${res.version || res.release_tag || ""}`.trim());
      } catch (err) {
        showToast(err.message, true);
      } finally {
        delete updateYtDlpBtn.dataset.busy;
        updateYtDlpBtn.textContent = prevText;
        syncUpdateButtonsDisabled();
      }
    });
  }

  $("history-search").addEventListener("input", renderHistory);
  $("history-filter").addEventListener("change", renderHistory);

  const syncRutubeBtn = $("btn-sync-rutube");
  if (syncRutubeBtn) {
    syncRutubeBtn.addEventListener("click", async () => {
      syncRutubeBtn.disabled = true;
      const prevText = syncRutubeBtn.textContent;
      syncRutubeBtn.textContent = "Сверка...";
      try {
        const res = await apiFetch("/api/history/sync-rutube", { method: "POST" });
        state.historyEntries = res.entries || [];
        renderHistory();
        if (res.worker) {
          renderWorkerSnapshot(res.worker);
        }
        await refreshQueue();
        const s = res.sync || {};
        const details = [];
        if (s.published) details.push(`опубликовано: ${s.published}`);
        if (s.deleted) details.push(`удалено: ${s.deleted}`);
        if (s.rejected) details.push(`отклонено: ${s.rejected}`);
        const suffix = details.length ? ` (${details.join(", ")})` : "";
        showToast(`Проверено: ${s.checked ?? 0}, обновлено: ${s.updated ?? 0}${suffix}`);
      } catch (err) {
        showToast(err.message, true);
      } finally {
        syncRutubeBtn.disabled = false;
        syncRutubeBtn.textContent = prevText;
      }
    });
  }

  $("queue-list").addEventListener("focusout", () => {
    setTimeout(() => {
      if (state.pendingQueueRefresh && !isEditingQueue()) {
        state.pendingQueueRefresh = false;
        refreshQueue();
      }
    }, 150);
  });
}

function initExternalLinks() {
  document.addEventListener("click", (ev) => {
    const target = ev.target;
    if (!target || typeof target.closest !== "function") return;
    const link = target.closest('a[target="_blank"][href]');
    if (!link) return;

    const pywebviewApi = window.pywebview && window.pywebview.api;
    if (!pywebviewApi || typeof pywebviewApi.open_external !== "function") {
      return;
    }

    let parsed;
    try {
      parsed = new URL(link.href, window.location.href);
    } catch (_e) {
      return;
    }

    if (
      (parsed.protocol === "http:" || parsed.protocol === "https:") &&
      parsed.origin !== window.location.origin
    ) {
      ev.preventDefault();
      Promise.resolve(pywebviewApi.open_external(parsed.href))
        .then((opened) => {
          if (opened === false) {
            window.open(parsed.href, "_blank", "noopener");
          }
        })
        .catch(() => {
          // При сбое JS-моста открываем через window.open, который WebView2 перенаправит в системный браузер
          window.open(parsed.href, "_blank", "noopener");
        });
    }
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  initTheme();
  initTabs();
  initExternalLinks();
  bindActions();
  try {
    await refreshAll();
  } catch (err) {
    showToast(err.message, true);
  }
  connectSse();
});
