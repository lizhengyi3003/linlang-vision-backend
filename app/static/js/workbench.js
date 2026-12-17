/* 工作台全功能前端交互（覆盖 FR-02 ~ FR-07） */
window.Workbench = (function () {
  const { apiFetch, escapeHtml, fmtTime, showToast, connectChannelWS } = window.AppUtils;

  const state = {
    tab: "home",
    wsToken: "",
    screeningMode: "static_image",
    staticFiles: [],
    activeCameraTaskId: null,
    activeFlowSessionId: null,
    agentImageFile: null,
    wsScreening: null,
    wsFlow: null,
    wsOffice: null,
    historyRequestSeq: 0,
  };

  async function init() {
    const me = await apiFetch("/api/auth/me");
    state.wsToken = me.ws_token || "";
    window.APP_CONFIG.wsPort = me.ws_port || window.APP_CONFIG.wsPort;

    // 侧边栏切换
    document.querySelectorAll("#wbNav .nav-link[data-tab]").forEach((el) => {
      el.addEventListener("click", () => switchTab(el.dataset.tab));
    });

    // 智能筛查模式切换
    document.querySelectorAll("#screeningModeTabs .nav-link").forEach((btn) => {
      btn.addEventListener("click", () => switchScreeningMode(btn.dataset.mode));
    });

    // 静态图片拖拽/点击
    const dz = document.getElementById("staticDropzone");
    const fileInput = document.getElementById("staticFileInput");
    dz.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => setStaticFiles(Array.from(fileInput.files || [])));
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      setStaticFiles(Array.from(e.dataTransfer.files || []));
    });

    // 缉私办通 Enter 发送
    document.getElementById("officeTextInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendOfficeText();
      }
    });

    // 缉私智能体 Enter 发送 / Shift+Enter 换行
    document.getElementById("agentQuestionInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        askAgent();
      }
    });

    await loadHome();
  }

  function closeChannelIf(key) {
    if (state[key]) {
      state[key].close();
      state[key] = null;
    }
  }

  function switchTab(tab) {
    if (state.tab === "history" && tab !== "history") invalidateHistoryRequests();
    state.tab = tab;
    document.querySelectorAll("#wbNav .nav-link[data-tab]").forEach((el) => {
      el.classList.toggle("active", el.dataset.tab === tab);
    });
    document.querySelectorAll(".wb-section").forEach((sec) => {
      sec.classList.toggle("d-none", sec.id !== `tab-${tab}`);
    });

    // 按 FR-03/FR-06 规范：进入对应页时加入频道在线，离开时断开
    if (tab === "screening") {
      openScreeningWS();
      loadModelStatus();
    } else {
      closeChannelIf("wsScreening");
    }

    if (tab === "office") {
      loadOfficeInitial();
      openOfficeWS();
    } else {
      closeChannelIf("wsOffice");
    }

    if (tab === "home") loadHome();
    if (tab === "flow") loadFlowStatus();
    if (tab === "history") loadHistory();
    if (tab === "agent") loadAgentHistory();
  }

  // ==================== FR-02 首页 ====================
  async function loadHome() {
    const holder = document.getElementById("homeRecentHits");
    try {
      const data = await apiFetch("/api/screening/recent-hits?limit=6");
      const items = data.items || [];
      if (!items.length) {
        holder.innerHTML = `<div class="text-center py-4 text-muted">暂无嫌疑人命中记录</div>`;
        return;
      }
      holder.innerHTML = `<div class="row g-2">${items.map((it) => `
        <div class="col-md-6">
          <div class="border rounded p-2 d-flex align-items-center gap-2 bg-light">
            ${it.annotated_url ? `<img src="${it.annotated_url}" class="thumb-img" data-app-click="Workbench.previewImage" data-app-args="${escapeHtml(JSON.stringify([it.annotated_url, it.item_label]))}" />` : `<div class="thumb-img d-flex align-items-center justify-content-center text-muted small">无图</div>`}
            <div class="flex-grow-1 small">
              <div class="fw-semibold text-danger">检出「周sir」· ${escapeHtml(it.task_type_label || it.task_type)}</div>
              <div class="text-muted">${escapeHtml(it.source_label || it.item_label)}</div>
              <div class="text-muted">${fmtTime(it.created_at)} · ${escapeHtml(it.operator_name || "")}</div>
            </div>
            <button class="btn btn-outline-primary btn-sm" data-app-click="Workbench.switchTab" data-app-args="${escapeHtml(JSON.stringify(['history']))}">详情</button>
          </div>
        </div>`).join("")}</div>`;
    } catch (err) {
      holder.innerHTML = `<div class="text-warning">摘要暂时无法获取，请稍后刷新（${escapeHtml(err.message)}）</div>`;
    }
  }

  // ==================== FR-03 智能筛查 ====================
  async function loadModelStatus() {
    const badge = document.getElementById("screeningModelBadge");
    try {
      const info = await apiFetch("/api/screening/models/status");
      const m = info.modes[state.screeningMode] || {};
      if (m.ready) {
        badge.className = "badge bg-success fs-6 fw-normal px-3 py-2";
        badge.textContent = `模型已就绪：${m.tier}（${m.version_name}）`;
      } else {
        badge.className = "badge bg-warning text-dark fs-6 fw-normal px-3 py-2";
        badge.textContent = `模型未就绪（${m.tier || "YOLO11"}）：${m.reason || "请检查权重"}`;
      }
    } catch (err) {
      badge.className = "badge bg-danger fs-6 fw-normal px-3 py-2";
      badge.textContent = "模型状态获取失败";
    }
  }

  function switchScreeningMode(mode) {
    state.screeningMode = mode;
    document.querySelectorAll("#screeningModeTabs .nav-link").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === mode);
    });
    document.querySelectorAll(".mode-panel").forEach((p) => {
      p.classList.toggle("d-none", p.id !== `modePanel-${mode}`);
    });
    loadModelStatus();
  }

  function setStaticFiles(files) {
    state.staticFiles = files;
    const summary = document.getElementById("staticFileSummary");
    summary.textContent = files.length ? `已选择 ${files.length} 张图片` : "尚未选择图片";
  }

  function clearStaticSelection() {
    state.staticFiles = [];
    document.getElementById("staticFileInput").value = "";
    document.getElementById("staticFileSummary").textContent = "尚未选择图片";
  }

  function openScreeningWS() {
    if (state.wsScreening) return;
    state.wsScreening = connectChannelWS("/ws/screening", state.wsToken, {
      onMessage(msg) {
        if (msg.type === "screening_frame" && msg.data) {
          const d = msg.data;
          if (d.frame_b64) {
            document.getElementById("screeningPreviewStage").innerHTML = `<img src="${d.frame_b64}" alt="实时画面" />`;
            document.getElementById("screeningPreviewCaption").textContent = `${d.source || ""} · ${d.model_tier || ""} · 已处理 ${d.processed_items || 0} 帧`;
            document.getElementById("screeningCountBadge").textContent = `已检测 ${d.processed_items || 0} 帧`;
          }
          if (d.hit_item) appendScreeningResult(d.hit_item);
        }
      },
    });
  }

  function appendScreeningResult(item) {
    const list = document.getElementById("screeningResultList");
    if (list.dataset.empty !== "false") {
      list.innerHTML = "";
      list.dataset.empty = "false";
    }
    const statusBadge =
      item.status === "hit"
        ? `<span class="badge bg-danger">命中 周sir</span>`
        : item.status === "failed"
          ? `<span class="badge bg-warning text-dark">失败</span>`
          : `<span class="badge bg-secondary">未命中</span>`;
    const row = document.createElement("div");
    row.className = "border rounded p-2 mb-2 d-flex justify-content-between align-items-center gap-2";
    row.innerHTML = `
      <div>
        <div class="fw-semibold">#${item.ordinal} ${escapeHtml(item.item_label)} ${statusBadge}</div>
        ${item.error_reason ? `<div class="text-danger">${escapeHtml(item.error_reason)}</div>` : ""}
      </div>
      <div class="d-flex gap-1">
        ${item.annotated_url ? `<button class="btn btn-outline-secondary btn-sm" data-app-click="Workbench.showStageImage" data-app-args="${escapeHtml(JSON.stringify([item.annotated_url, item.item_label]))}">查看</button>` : ""}
        ${item.status === "hit" ? `<button class="btn btn-outline-danger btn-sm" data-app-click="Workbench.pushToOffice" data-app-args="${escapeHtml(JSON.stringify([item.id]))}">推送办通</button>` : ""}
      </div>`;
    list.prepend(row);
  }

  function showStageImage(url, caption) {
    document.getElementById("screeningPreviewStage").innerHTML = `<img src="${url}" alt="检测画面" />`;
    document.getElementById("screeningPreviewCaption").textContent = caption || "";
  }

  async function runStaticBatch() {
    if (!state.staticFiles.length) {
      showToast("请先选择至少一张 jpg/png 图片", "warning");
      return;
    }
    if (state.staticFiles.length > 20) {
      showToast("单次最多上传 20 张图片", "danger");
      return;
    }
    const btn = document.getElementById("btnRunStatic");
    btn.disabled = true;
    const list = document.getElementById("screeningResultList");
    list.innerHTML = "";
    list.dataset.empty = "false";
    const fd = new FormData();
    state.staticFiles.forEach((f) => fd.append("files", f));
    try {
      const res = await apiFetch("/api/screening/static", { method: "POST", body: fd });
      const items = res.items || [];
      document.getElementById("screeningCountBadge").textContent = `已检测 ${res.processed_items} 张（命中 ${res.hit_count}）`;
      items.forEach((it) => {
        appendScreeningResult(it);
        if (it.annotated_url) showStageImage(it.annotated_url, `${it.item_label} · ${res.model_tier}`);
      });
      showToast(`批量比对完成：共 ${res.processed_items} 张，命中 ${res.hit_count} 张`, "success");
    } catch (err) {
      showToast(err.message, "danger");
    } finally {
      btn.disabled = false;
    }
  }

  async function runVideoScreening() {
    const input = document.getElementById("videoFileInput");
    if (!input.files || !input.files.length) {
      showToast("请先选择一个视频文件", "warning");
      return;
    }
    const btn = document.getElementById("btnRunVideo");
    btn.disabled = true;
    const list = document.getElementById("screeningResultList");
    list.innerHTML = "";
    list.dataset.empty = "false";
    const fd = new FormData();
    fd.append("file", input.files[0]);
    try {
      const res = await apiFetch("/api/screening/video", { method: "POST", body: fd });
      const items = res.items || [];
      document.getElementById("screeningCountBadge").textContent = `已抽帧 ${res.processed_items} 帧（命中 ${res.hit_count}）`;
      items.forEach((it) => {
        appendScreeningResult(it);
        if (it.annotated_url) showStageImage(it.annotated_url, `${it.item_label} · ${res.model_tier}`);
      });
      showToast(`视频抽帧比对完成：共 ${res.processed_items} 帧，命中 ${res.hit_count} 帧`, "success");
    } catch (err) {
      showToast(err.message, "danger");
    } finally {
      btn.disabled = false;
    }
  }

  async function startCameraScreening() {
    const src = document.getElementById("camSourceInput").value.trim();
    if (!src) {
      showToast("请先填写局域网摄像头来源", "warning");
      return;
    }
    try {
      const task = await apiFetch("/api/screening/camera/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ camera_source: src, open_stream: true }),
      });
      state.activeCameraTaskId = task.id;
      document.getElementById("btnStartCam").classList.add("d-none");
      document.getElementById("btnStopCam").classList.remove("d-none");
      showToast(`已启动实时比对（${task.model_tier}）`, "success");
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function stopCameraScreening() {
    if (!state.activeCameraTaskId) return;
    try {
      await apiFetch(`/api/screening/camera/${state.activeCameraTaskId}/stop`, { method: "POST" });
      state.activeCameraTaskId = null;
      document.getElementById("btnStartCam").classList.remove("d-none");
      document.getElementById("btnStopCam").classList.add("d-none");
      showToast("已停止实时摄像头比对，历史结果已保留", "info");
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  // ==================== FR-04 人流统计 ====================
  async function loadFlowStatus() {
    try {
      const data = await apiFetch("/api/flow/status");
      const yunet = data.models.yunet || {};
      const yolo = (data.models.modes || {}).flow || {};
      const yb = document.getElementById("flowYunetBadge");
      yb.className = `badge py-2 px-3 ${yunet.ready ? "bg-success" : "bg-warning text-dark"}`;
      yb.textContent = yunet.label || "YuNet 未就绪";
      const xb = document.getElementById("flowYoloBadge");
      xb.className = `badge py-2 px-3 ${yolo.ready ? "bg-primary" : "bg-warning text-dark"}`;
      xb.textContent = yolo.ready ? `嫌疑人模型：${yolo.tier}（${yolo.version_name}）` : `嫌疑人模型未就绪：${yolo.tier || "YOLO11n"}`;

      if (data.latest_session) {
        renderFlowMetrics(data.latest_session);
      }
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  function renderFlowMetrics(sess) {
    document.getElementById("flowPresent").textContent = sess.current_present ?? 0;
    document.getElementById("flow10m").textContent = sess.count_10m ?? 0;
    document.getElementById("flow30m").textContent = sess.count_30m ?? 0;
    document.getElementById("flow60m").textContent = sess.count_60m ?? 0;
    document.getElementById("flowAlertCount").textContent = `${sess.alert_count ?? 0} 次`;
    document.getElementById("flowSessionStatus").textContent =
      sess.status === "running" ? `统计中 · ${sess.camera_source}` : `上次结果（已停止）· ${sess.camera_source}`;
  }

  async function startFlow() {
    const src = document.getElementById("flowCameraSource").value.trim();
    if (!src) {
      showToast("请填写摄像头来源", "warning");
      return;
    }
    try {
      const sess = await apiFetch("/api/flow/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ camera_source: src, open_stream: true }),
      });
      state.activeFlowSessionId = sess.id;
      document.getElementById("btnStartFlow").classList.add("d-none");
      document.getElementById("btnStopFlow").classList.remove("d-none");
      renderFlowMetrics(sess);
      openFlowWS();
      showToast("已开始人流统计与嫌疑人实时监测", "success");
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function stopFlow() {
    if (!state.activeFlowSessionId) return;
    try {
      const sess = await apiFetch(`/api/flow/${state.activeFlowSessionId}/stop`, { method: "POST" });
      state.activeFlowSessionId = null;
      document.getElementById("btnStartFlow").classList.remove("d-none");
      document.getElementById("btnStopFlow").classList.add("d-none");
      closeChannelIf("wsFlow");
      renderFlowMetrics(sess);
      showToast("已停止人流统计，累计数据与告警已保留", "info");
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  function openFlowWS() {
    closeChannelIf("wsFlow");
    state.wsFlow = connectChannelWS("/ws/flow", state.wsToken, {
      onMessage(msg) {
        if (msg.type === "flow_frame" && msg.data) {
          const d = msg.data;
          if (d.session) renderFlowMetrics(d.session);
          if (d.frame_b64) {
            document.getElementById("flowPreviewStage").innerHTML = `<img src="${d.frame_b64}" alt="人流实时画面" />`;
          }
          if (d.alert_item) {
            const box = document.getElementById("flowAlertList");
            const el = document.createElement("div");
            el.className = "border border-danger rounded p-2 mb-2 d-flex align-items-center justify-content-between gap-2 bg-danger-subtle";
            el.innerHTML = `
              <div class="d-flex align-items-center gap-2">
                ${d.alert_item.annotated_url ? `<img src="${d.alert_item.annotated_url}" class="thumb-img" data-app-click="Workbench.previewImage" data-app-args="${escapeHtml(JSON.stringify([d.alert_item.annotated_url, "人流告警抓拍"]))}" />` : ""}
                <div>
                  <div class="fw-bold text-danger">检出「周sir」</div>
                  <div class="text-muted">${fmtTime(d.alert_item.created_at)}</div>
                </div>
              </div>
              <button class="btn btn-danger btn-sm" data-app-click="Workbench.pushToOffice" data-app-args="${escapeHtml(JSON.stringify([d.alert_item.id]))}">一键推送办通</button>`;
            box.prepend(el);
          }
        }
      },
    });
  }

  // ==================== FR-05 筛查历史 ====================
  function setHistoryError(message) {
    const holder = document.getElementById("historyLoadError");
    if (!holder) return;
    holder.textContent = message || "";
    holder.hidden = !message;
  }

  function clearHistoryResults() {
    const itemsBody = document.getElementById("historyItemsBody");
    const tasksBody = document.getElementById("historyTasksBody");
    if (itemsBody) {
      itemsBody.innerHTML = `<tr><td colspan="8" class="text-center text-muted py-3">历史结果不可用，已清除当前结果</td></tr>`;
    }
    if (tasksBody) {
      tasksBody.innerHTML = `<tr><td colspan="7" class="text-center text-muted py-3">历史任务不可用，已清除当前结果</td></tr>`;
    }
  }

  function getHistoryFilters() {
    const taskType = document.getElementById("histTaskType").value;
    const hitFilter = document.getElementById("histHitFilter").value;
    const startValue = document.getElementById("histStartTime").value;
    const endValue = document.getElementById("histEndTime").value;
    const startDate = startValue ? new Date(startValue) : null;
    const endDate = endValue ? new Date(endValue) : null;
    const startTs = startValue && startDate && !Number.isNaN(startDate.getTime())
      ? Math.floor(startDate.getTime() / 1000) : null;
    const endTs = endValue && endDate && !Number.isNaN(endDate.getTime())
      ? Math.floor(endDate.getTime() / 1000) : null;
    return {
      taskType,
      hitFilter,
      startValue,
      endValue,
      startTs,
      endTs,
      key: JSON.stringify([taskType, hitFilter, startValue, endValue]),
      invalidStart: Boolean(startValue) && startTs === null,
      invalidEnd: Boolean(endValue) && endTs === null,
    };
  }

  function invalidateHistoryRequests() {
    state.historyRequestSeq += 1;
  }

  function isCurrentHistoryRequest(requestSeq, filterKey, tabAtStart) {
    return state.historyRequestSeq === requestSeq
      && state.tab === tabAtStart
      && getHistoryFilters().key === filterKey;
  }

  function renderHistoryItemStatus(status) {
    if (status === "hit") return `<span class="badge bg-danger">命中 周sir</span>`;
    if (status === "miss") return `<span class="badge bg-secondary">未命中</span>`;
    if (status === "failed") return `<span class="badge bg-warning text-dark">失败</span>`;
    return `<span class="badge bg-light text-dark border">状态未知</span>`;
  }

  async function loadHistory() {
    const filters = getHistoryFilters();
    invalidateHistoryRequests();
    const requestSeq = state.historyRequestSeq;
    const filterKey = filters.key;
    const tabAtStart = state.tab;
    if (filters.invalidStart || filters.invalidEnd) {
      setHistoryError(filters.invalidStart ? "开始时间格式无效，请重新选择本地时间。" : "结束时间格式无效，请重新选择本地时间。");
      return;
    }
    if (filters.startTs !== null && filters.endTs !== null && filters.startTs > filters.endTs) {
      setHistoryError("开始时间不能晚于结束时间，请调整筛选范围后重试。");
      return;
    }
    setHistoryError("");
    const params = new URLSearchParams();
    if (filters.taskType) params.set("task_type", filters.taskType);
    if (filters.hitFilter) params.set("hit_filter", filters.hitFilter);
    if (filters.startTs !== null) params.set("start_ts", String(filters.startTs));
    if (filters.endTs !== null) params.set("end_ts", String(filters.endTs));

    try {
      const data = await apiFetch(`/api/screening/history?${params.toString()}`, {},
        () => isCurrentHistoryRequest(requestSeq, filterKey, tabAtStart));
      if (!isCurrentHistoryRequest(requestSeq, filterKey, tabAtStart)) return;

      const itemsBody = document.getElementById("historyItemsBody");
      const items = data.items || [];
      if (!items.length) {
        itemsBody.innerHTML = `<tr><td colspan="8" class="text-center text-muted py-3">暂无匹配的筛查记录</td></tr>`;
      } else {
        itemsBody.innerHTML = items.map((it) => `
        <tr>
          <td>
            ${it.capture_missing
              ? `<span class="badge bg-secondary">原图不可用</span>`
              : it.annotated_url
                ? `<img src="${it.annotated_url}" class="thumb-img" data-app-click="Workbench.previewImage" data-app-args="${escapeHtml(JSON.stringify([it.annotated_url, it.item_label]))}" />`
                : `<span class="text-muted">-</span>`}
          </td>
          <td>
            <div class="fw-semibold">${escapeHtml(it.task_type_label || it.task_type)}</div>
            <div class="text-muted">${escapeHtml(it.source_label || "")} / ${escapeHtml(it.item_label)}</div>
          </td>
          <td>
            ${renderHistoryItemStatus(it.status)}
          </td>
          <td>${escapeHtml(it.model_tier || "-")}</td>
          <td>${escapeHtml(it.operator_name || "-")}</td>
          <td>${fmtTime(it.created_at)}</td>
          <td>
            ${it.status !== "hit"
              ? `<span class="text-muted">-</span>`
              : it.pushed_to_office
                ? `<span class="badge bg-success">已推送 (${it.push_count}次)</span>`
                : `<span class="badge bg-outline-secondary text-dark border">未推送</span>`}
          </td>
          <td>
            ${it.status === "hit"
              ? `<button class="btn btn-sm ${it.pushed_to_office ? "btn-outline-danger" : "btn-danger"}" data-app-click="Workbench.pushToOffice" data-app-args="${escapeHtml(JSON.stringify([it.id]))}">${it.pushed_to_office ? "再次推送办通" : "一键推送办通"}</button>`
              : `<span class="text-muted">只读</span>`}
          </td>
        </tr>`).join("");
      }

      const tasksBody = document.getElementById("historyTasksBody");
      const tasks = data.tasks || [];
      tasksBody.innerHTML = tasks.length
        ? tasks.map((t) => `
        <tr>
          <td>${escapeHtml(t.task_type_label)}</td>
          <td>${escapeHtml(t.source_label)}</td>
          <td>${escapeHtml(t.operator_name)}</td>
          <td>${escapeHtml(t.model_tier)} / ${escapeHtml(t.model_version)}</td>
          <td>${t.processed_items} / <strong class="${t.hit_count > 0 ? "text-danger" : ""}">${t.hit_count}</strong></td>
          <td><span class="badge bg-light text-dark border">${escapeHtml(t.status || "状态未知")}</span></td>
          <td>${fmtTime(t.started_at)}</td>
        </tr>`).join("")
        : `<tr><td colspan="7" class="text-center text-muted py-3">暂无任务记录</td></tr>`;
    } catch (err) {
      if (!isCurrentHistoryRequest(requestSeq, filterKey, tabAtStart)) return;
      if (err && (err.status === 401 || err.status === 403)) {
        clearHistoryResults();
        setHistoryError(err.status === 401
          ? "登录状态已失效，历史结果已清除，请重新登录。"
          : "当前账号无权查看筛查历史，历史结果已清除。"
        );
        return;
      }
      setHistoryError(`筛查历史加载失败：${err.message || "请求异常"}。已保留上次结果（旧结果），请点击“查询”重试。`);
    }
  }

  function resetHistoryFilter() {
    document.getElementById("histTaskType").value = "";
    document.getElementById("histHitFilter").value = "";
    document.getElementById("histStartTime").value = "";
    document.getElementById("histEndTime").value = "";
    invalidateHistoryRequests();
    return loadHistory();
  }

  async function pushToOffice(itemId) {
    try {
      const res = await apiFetch(`/api/screening/items/${itemId}/push-office`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ note: "" }),
      });
      const seq = res.item.push_count;
      showToast(seq > 1 ? `已再次推送至缉私办通（第 ${seq} 次通知）` : "告警抓拍已一键推送至缉私办通全体在线用户", "success");
      if (state.tab === "history") loadHistory();
    } catch (err) {
      showToast(`推送失败：${err.message}`, "danger");
    }
  }

  // ==================== FR-06 缉私办通 ====================
  async function loadOfficeInitial() {
    const [msgData, onlineData] = await Promise.all([
      apiFetch("/api/office/messages?limit=100"),
      apiFetch("/api/office/online"),
    ]);
    const stream = document.getElementById("officeChatStream");
    stream.innerHTML = "";
    (msgData.messages || []).forEach(appendOfficeMessage);
    renderOfficeOnline(onlineData);
  }

  function openOfficeWS() {
    if (state.wsOffice) return;
    const badge = document.getElementById("officeWsBadge");
    state.wsOffice = connectChannelWS("/ws/office", state.wsToken, {
      onStatus(st) {
        badge.className = `badge ${st === "connected" ? "bg-success" : "bg-warning text-dark"}`;
        badge.textContent = st === "connected" ? "WebSocket 已连接" : "WebSocket 连接中断，重连中...";
      },
      onMessage(msg) {
        if (msg.type === "presence" && msg.data) renderOfficeOnline(msg.data);
        if (msg.type === "chat_message" && msg.data) appendOfficeMessage(msg.data);
        if (msg.type === "error") showToast(msg.detail || "发送失败", "danger");
      },
    });
  }

  function renderOfficeOnline(snap) {
    const users = (snap.channel_users && snap.channel_users.office) || [];
    document.getElementById("officeOnlineCount").textContent = users.length;
    const ul = document.getElementById("officeOnlineList");
    if (!users.length) {
      ul.innerHTML = `<li class="list-group-item text-muted">暂无在线人员</li>`;
      return;
    }
    ul.innerHTML = users.map((u) => {
      const isMe = u.id === window.APP_CONFIG.userId;
      return `<li class="list-group-item d-flex justify-content-between align-items-center px-1">
        <span>${escapeHtml(u.username)} ${isMe ? `<span class="badge bg-primary">我</span>` : ""}</span>
        <span class="badge bg-light text-dark border">${u.role === "admin" ? "管理员" : "关员"}</span>
      </li>`;
    }).join("");
  }

  function appendOfficeMessage(m) {
    const stream = document.getElementById("officeChatStream");
    if (document.getElementById(`office-msg-${m.id}`)) return;
    if (m.msg_type === "system") {
      const tip = document.createElement("div");
      tip.id = `office-msg-${m.id}`;
      tip.className = "chat-system-tip";
      tip.textContent = `${m.content} · ${fmtTime(m.created_at)}`;
      stream.appendChild(tip);
    } else {
      const mine = m.sender_id === window.APP_CONFIG.userId;
      const div = document.createElement("div");
      div.id = `office-msg-${m.id}`;
      div.className = `chat-bubble ${mine ? "mine" : ""} ${m.msg_type === "alert" ? "alert-msg" : ""}`;
      let bodyHtml = "";
      if (m.content) bodyHtml += `<div style="white-space:pre-wrap;">${escapeHtml(m.content)}</div>`;
      if (m.file_url) {
        bodyHtml += `<div class="mt-2">
          <img src="${m.file_url}" class="img-fluid rounded border" style="max-height:220px;cursor:pointer;" data-app-click="Workbench.previewImage" data-app-args="${escapeHtml(JSON.stringify([m.file_url, m.file_name || "图片"]))}" />
          <div class="small text-muted mt-1">${escapeHtml(m.file_name || "")}</div>
        </div>`;
      } else if (m.file_missing) {
        bodyHtml += `<div class="small text-danger mt-1">原图不可用（${escapeHtml(m.file_name || "")}）</div>`;
      }
      div.innerHTML = `
        <div class="d-flex justify-content-between small text-muted mb-1">
          <strong>${escapeHtml(m.sender_name)}${mine ? "（我）" : ""}</strong>
          <span>${fmtTime(m.created_at)}</span>
        </div>
        ${bodyHtml}`;
      stream.appendChild(div);
    }
    stream.scrollTop = stream.scrollHeight;
  }

  async function sendOfficeText() {
    const input = document.getElementById("officeTextInput");
    const content = input.value.trim();
    if (!content) return;
    if (state.wsOffice && state.wsOffice.send({ type: "text", content })) {
      input.value = "";
      return;
    }
    try {
      await apiFetch("/api/office/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ msg_type: "text", content }),
      });
      input.value = "";
    } catch (err) {
      showToast(`发送失败：${err.message}`, "danger");
    }
  }

  async function sendOfficeEmoji(emoji) {
    if (state.wsOffice && state.wsOffice.send({ type: "emoji", content: emoji })) return;
    try {
      await apiFetch("/api/office/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ msg_type: "emoji", content: emoji }),
      });
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function sendOfficeImage(input) {
    if (!input.files || !input.files.length) return;
    const fd = new FormData();
    fd.append("file", input.files[0]);
    try {
      await apiFetch("/api/office/messages/image", { method: "POST", body: fd });
    } catch (err) {
      showToast(`图片发送失败：${err.message}`, "danger");
    } finally {
      input.value = "";
    }
  }

  // ==================== FR-07 缉私智能体 ====================
  async function loadAgentHistory() {
    const data = await apiFetch("/api/agent/history");
    const stream = document.getElementById("agentChatStream");
    stream.innerHTML = "";
    const msgs = data.messages || [];
    if (!msgs.length) {
      stream.innerHTML = `<div class="text-center text-muted py-5 small">暂无研判对话记录。支持输入文字，或附带 1 张抓拍/照片进行缉私辅助研判。</div>`;
      return;
    }
    msgs.forEach(appendAgentMessage);
  }

  function appendAgentMessage(m) {
    const stream = document.getElementById("agentChatStream");
    if (stream.querySelector(".text-center.text-muted")) stream.innerHTML = "";
    const div = document.createElement("div");
    div.className = `chat-bubble ${m.role === "user" ? "mine" : ""}`;
    div.innerHTML = `
      <div class="d-flex justify-content-between small text-muted mb-1">
        <strong>${m.role === "user" ? "我的提问" : "缉私智能体"}</strong>
        <span>${fmtTime(m.created_at)}</span>
      </div>
      ${m.image_url ? `<img src="${m.image_url}" class="img-fluid rounded border mb-2" style="max-height:180px;" />` : ""}
      <div style="white-space:pre-wrap;">${escapeHtml(m.content)}</div>`;
    stream.appendChild(div);
    stream.scrollTop = stream.scrollHeight;
  }

  function onAgentImageSelect(input) {
    const files = Array.from(input.files || []);
    if (files.length > 1) {
      showToast("单次提问最多只能附带 1 张图片，已拒绝多余图片", "warning");
      input.value = "";
      return;
    }
    state.agentImageFile = files[0] || null;
    document.getElementById("agentImageLabel").textContent = state.agentImageFile ? state.agentImageFile.name : "未附带图片";
    document.getElementById("agentImageClear").classList.toggle("d-none", !state.agentImageFile);
  }

  function clearAgentImage() {
    state.agentImageFile = null;
    document.getElementById("agentImageInput").value = "";
    document.getElementById("agentImageLabel").textContent = "未附带图片";
    document.getElementById("agentImageClear").classList.add("d-none");
  }

  async function askAgent() {
    const input = document.getElementById("agentQuestionInput");
    const question = input.value.trim();
    if (!question && !state.agentImageFile) {
      showToast("请输入提问内容或附带 1 张图片", "warning");
      return;
    }
    const btn = document.getElementById("btnAskAgent");
    btn.disabled = true;
    const fd = new FormData();
    fd.append("question", question);
    if (state.agentImageFile) fd.append("images", state.agentImageFile);
    try {
      const res = await apiFetch("/api/agent/ask", { method: "POST", body: fd });
      appendAgentMessage(res.user_message);
      appendAgentMessage(res.assistant_message);
      input.value = "";
      clearAgentImage();
    } catch (err) {
      // FR-07 异常：失败时保留已输入内容便于重试
      showToast(`研判失败：${err.message}`, "danger");
    } finally {
      btn.disabled = false;
    }
  }

  async function clearAgentHistory() {
    await apiFetch("/api/agent/history", { method: "DELETE" });
    await loadAgentHistory();
    showToast("已清空当前账号的智能体会话（不影响办通与筛查历史）", "info");
  }

  function previewImage(url, title) {
    document.getElementById("imagePreviewTitle").textContent = title || "抓拍预览";
    document.getElementById("imagePreviewImg").src = url;
    new bootstrap.Modal(document.getElementById("imagePreviewModal")).show();
  }

  document.addEventListener("DOMContentLoaded", init);
  return {
    switchTab,
    loadHome,
    clearStaticSelection,
    runStaticBatch,
    runVideoScreening,
    startCameraScreening,
    stopCameraScreening,
    showStageImage,
    startFlow,
    stopFlow,
    loadHistory,
    resetHistoryFilter,
    pushToOffice,
    sendOfficeText,
    sendOfficeEmoji,
    sendOfficeImage,
    onAgentImageSelect,
    clearAgentImage,
    askAgent,
    clearAgentHistory,
    previewImage,
  };
})();
