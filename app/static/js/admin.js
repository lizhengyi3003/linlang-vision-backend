/* 合规管理端前端交互（FR-09 ~ FR-13 + 动态系统配置） */
window.AdminApp = (function () {
  const { apiFetch, escapeHtml, fmtTime, showToast } = window.AppUtils;

  // ==================== FR-09 概览 ====================
  async function loadOverview() {
    try {
      const data = await apiFetch("/api/admin/overview");
      document.getElementById("ovAccTotal").textContent = data.accounts.total;
      document.getElementById("ovAccEnabled").textContent = data.accounts.enabled;
      document.getElementById("ovAccDisabled").textContent = data.accounts.disabled;
      document.getElementById("ovAccAdmin").textContent = data.accounts.admin;
      document.getElementById("ovAccOfficer").textContent = data.accounts.officer;
      document.getElementById("ovOnOffice").textContent = data.online.by_channel.office;
      document.getElementById("ovOnScreening").textContent = data.online.by_channel.screening;
      document.getElementById("ovOnFlow").textContent = data.online.by_channel.flow;
    } catch (err) {
      showToast(`无法刷新统计：${err.message}`, "warning");
    }
  }

  // ==================== FR-10 用户管理 ====================
  async function loadUsers() {
    const kw = document.getElementById("filterKeyword").value.trim();
    const role = document.getElementById("filterRole").value;
    const status = document.getElementById("filterStatus").value;
    const qs = new URLSearchParams();
    if (kw) qs.set("keyword", kw);
    if (role) qs.set("role", role);
    if (status) qs.set("status", status);

    const data = await apiFetch(`/api/admin/users?${qs.toString()}`);
    const tbody = document.getElementById("usersTableBody");
    const users = data.users || [];
    if (!users.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="text-center text-muted py-3">无匹配账号</td></tr>`;
      return;
    }
    tbody.innerHTML = users.map((u) => {
      const actions = u.is_current
        ? `<span class="badge bg-info text-dark">当前账号</span>
           <button class="btn btn-outline-secondary btn-sm ms-1" disabled>重置密码</button>
           <button class="btn btn-outline-danger btn-sm ms-1" disabled>禁用</button>`
        : `<button class="btn btn-outline-primary btn-sm" data-app-click="AdminApp.resetPassword" data-app-args="${escapeHtml(JSON.stringify([u.id, u.username]))}">重置密码</button>
           <button class="btn btn-sm ms-1 ${u.enabled ? "btn-outline-danger" : "btn-outline-success"}" data-app-click="AdminApp.toggleUserStatus" data-app-args="${escapeHtml(JSON.stringify([u.id, !u.enabled]))}">${u.enabled ? "禁用" : "启用"}</button>`;
      return `<tr>
        <td>${u.id}</td>
        <td><strong>${escapeHtml(u.username)}</strong></td>
        <td><span class="badge ${u.role === "admin" ? "bg-warning text-dark" : "bg-light text-dark border"}">${escapeHtml(u.role_label)}</span></td>
        <td>${fmtTime(u.created_at)}</td>
        <td><span class="badge ${u.enabled ? "bg-success" : "bg-secondary"}">${escapeHtml(u.status_label)}</span></td>
        <td>${actions}</td>
      </tr>`;
    }).join("");
  }

  function resetUserFilter() {
    document.getElementById("filterKeyword").value = "";
    document.getElementById("filterRole").value = "";
    document.getElementById("filterStatus").value = "";
    loadUsers();
  }

  async function createUser() {
    const username = document.getElementById("newUsername").value.trim();
    const role = document.getElementById("newUserRole").value;
    const password = document.getElementById("newUserPassword").value;
    try {
      await apiFetch("/api/admin/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, role, password }),
      });
      bootstrap.Modal.getInstance(document.getElementById("createUserModal")).hide();
      document.getElementById("newUsername").value = "";
      document.getElementById("newUserPassword").value = "";
      showToast("新增账号成功（默认已启用）", "success");
      loadUsers();
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function resetPassword(userId, username) {
    const pwd = window.prompt(`请输入账号「${username}」的新密码（至少 6 位）：`);
    if (!pwd) return;
    try {
      await apiFetch(`/api/admin/users/${userId}/reset-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pwd }),
      });
      showToast(`已重置「${username}」的密码`, "success");
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function toggleUserStatus(userId, enabled) {
    try {
      await apiFetch(`/api/admin/users/${userId}/status`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      showToast(enabled ? "账号已重新启用" : "账号已禁用并即时强制下线", "success");
      loadUsers();
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  // ==================== FR-11 聊天审计 ====================
  async function queryChatAudit() {
    const qs = new URLSearchParams();
    const sender = document.getElementById("auditSender").value.trim();
    const msgType = document.getElementById("auditType").value;
    const kw = document.getElementById("auditKeyword").value.trim();
    const startRaw = document.getElementById("auditStart").value;
    const endRaw = document.getElementById("auditEnd").value;
    if (sender) qs.set("sender", sender);
    if (msgType) qs.set("msg_type", msgType);
    if (kw) qs.set("keyword", kw);
    if (startRaw) qs.set("start_ts", String(new Date(startRaw).getTime() / 1000));
    if (endRaw) qs.set("end_ts", String(new Date(endRaw).getTime() / 1000));

    const data = await apiFetch(`/api/admin/chat-audit?${qs.toString()}`);
    const tbody = document.getElementById("chatAuditBody");
    const msgs = data.messages || [];
    if (!msgs.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="text-center text-muted py-3">无匹配消息记录</td></tr>`;
      return;
    }
    const typeLabels = { text: "文本", image: "图片", emoji: "表情", alert: "告警抓拍", system: "系统提示" };
    tbody.innerHTML = msgs.map((m) => `
      <tr>
        <td>${fmtTime(m.created_at)}</td>
        <td><strong>${escapeHtml(m.sender_name)}</strong></td>
        <td><span class="badge bg-light text-dark border">${typeLabels[m.msg_type] || m.msg_type}</span></td>
        <td>
          ${m.content ? `<div>${escapeHtml(m.content)}</div>` : ""}
          ${m.file_url ? `<a href="${m.file_url}" target="_blank" class="small">查看图片：${escapeHtml(m.file_name || "附件")}</a>` : m.file_missing ? `<span class="text-danger small">原图不可用（${escapeHtml(m.file_name)}）</span>` : ""}
        </td>
        <td>${m.msg_type === "alert" ? `<span class="badge bg-danger">告警抓拍 #${m.alert_push_seq || 1}</span>` : `<span class="text-muted">-</span>`}</td>
      </tr>`).join("");
  }

  // ==================== FR-12 大模型配置 ====================
  async function initLlmConfig() {
    const cfg = await apiFetch("/api/admin/llm-config");
    document.getElementById("llmApiBase").value = cfg.api_base || "";
    document.getElementById("llmModelName").value = cfg.model_name || "";
    document.getElementById("llmSystemPrompt").value = cfg.system_prompt || "";
    document.getElementById("llmKeyMaskHint").textContent = cfg.has_api_key
      ? `当前已保存密钥（掩码）：${cfg.api_key_masked}；留空表示不修改原密钥`
      : "首次配置必须填写 API Key";
    if (cfg.updated_at) {
      document.getElementById("llmUpdatedHint").textContent = `最近保存：${fmtTime(cfg.updated_at)}（${cfg.updated_by}）`;
    }

    document.getElementById("llmConfigForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const saved = await apiFetch("/api/admin/llm-config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            api_base: document.getElementById("llmApiBase").value,
            api_key: document.getElementById("llmApiKey").value,
            model_name: document.getElementById("llmModelName").value,
            system_prompt: document.getElementById("llmSystemPrompt").value,
          }),
        });
        document.getElementById("llmApiKey").value = "";
        document.getElementById("llmKeyMaskHint").textContent = `当前已保存密钥（掩码）：${saved.api_key_masked}；留空表示不修改原密钥`;
        document.getElementById("llmUpdatedHint").textContent = `最近保存：${fmtTime(saved.updated_at)}（${saved.updated_by}）`;
        showToast("大模型配置已保存并立即生效", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
  }

  // ==================== FR-13 标注、模型版本与系统配置 ====================
  const modelModes = {
    YOLO11n: [["lan_camera", "摄像头实时比对"], ["flow", "人流统计"]],
    YOLO11l: [["static_image", "静态图片"], ["video_file", "视频抽帧"]],
  };
  const modelPicker = {context: null, rows: new Map(), generation: 0, read: null, busy: null,
    stale: true, authRequest: null};

  function modelActor() {
    const cfg = window.APP_CONFIG || {};
    return cfg.isAdmin === true && (typeof cfg.userId === "number" || typeof cfg.userId === "string")
      && String(cfg.userId) ? JSON.stringify([cfg.userId, cfg.username || ""]) : null;
  }

  function modelMessage(message) {
    document.getElementById("modelVersionStatus").textContent = message;
  }

  function resetModelContext(actor) {
    modelPicker.context = actor ? {actor} : null;
    modelPicker.generation += 1;
    modelPicker.rows.clear();
    modelPicker.read = null;
    modelPicker.busy = null;
    modelPicker.authRequest = null;
    modelPicker.stale = true;
    document.getElementById("modelVersionsBody").innerHTML = "";
  }

  function ownsModelContext(context) {
    if (!context || modelPicker.context !== context) return false;
    if (modelActor() !== context.actor) {
      resetModelContext(modelActor());
      modelMessage("账号或管理员权限已变化，旧版本列表已清除，请刷新核对。");
      updateModelControls();
      return false;
    }
    return true;
  }

  function currentModelRequest(request) {
    if (!ownsModelContext(request.context)) return false;
    if (modelPicker.authRequest) return modelPicker.authRequest === request;
    return request.kind === "read" ? modelPicker.read === request : modelPicker.busy === request;
  }

  function updateModelControls() {
    const blocked = !modelPicker.context || Boolean(modelPicker.authRequest);
    const pending = Boolean(modelPicker.read || modelPicker.busy);
    const controls = document.getElementById("modelVersionsBody").querySelectorAll("input, button");
    for (const control of controls) {
      const row = modelPicker.rows.get(control.getAttribute("data-model-version"));
      control.disabled = blocked || pending || modelPicker.stale || !row?.available;
    }
    document.getElementById("reloadModelVersions").disabled = blocked || pending;
  }

  function rejectModelAccess(error, request) {
    if (error.status !== 401 && error.status !== 403) return false;
    // Preserve the current 401's delayed login fallback, while retiring all
    // other requests, selections and version identities for this account.
    modelPicker.authRequest = request;
    modelPicker.generation += 1;
    modelPicker.rows.clear();
    modelPicker.read = null;
    modelPicker.busy = null;
    modelPicker.stale = true;
    document.getElementById("modelVersionsBody").innerHTML = "";
    modelMessage(error.status === 401 ? "登录状态已失效，版本信息已清除，请重新登录。"
      : "当前账号无权管理模型，版本信息已清除。");
    updateModelControls();
    return true;
  }

  async function initAnnotationsPage() {
    document.getElementById("reloadModelVersions").addEventListener("click", () => loadModelVersions());
    await Promise.all([loadModelVersions(), loadSystemConfigForm(), loadAnnotationsAndCandidates()]);

    document.getElementById("registerModelForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData();
      fd.append("tier", document.getElementById("modelTier").value);
      fd.append("version_name", document.getElementById("modelVerName").value.trim());
      fd.append("file_path", document.getElementById("modelFilePath").value.trim());
      const fInput = document.getElementById("modelFileInput");
      if (fInput.files && fInput.files.length) fd.append("file", fInput.files[0]);
      try {
        await apiFetch("/api/admin/models", { method: "POST", body: fd });
        document.getElementById("modelVerName").value = "";
        document.getElementById("modelFilePath").value = "";
        fInput.value = "";
        showToast("权重版本登记成功", "success");
        loadModelVersions();
      } catch (err) {
        showToast(err.message, "danger");
      }
    });

    document.getElementById("systemConfigForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData();
      fd.append("system_name", document.getElementById("sysNameInput").value.trim());
      fd.append("workbench_footer", document.getElementById("sysWbFooter").value.trim());
      fd.append("admin_footer", document.getElementById("sysAdminFooter").value.trim());
      const iconInput = document.getElementById("sysIconInput");
      if (iconInput.files && iconInput.files.length) fd.append("icon", iconInput.files[0]);
      try {
        await apiFetch("/api/admin/system-config", { method: "POST", body: fd });
        showToast("系统名称与图标配置已更新，刷新页面可见最新外观", "success");
      } catch (err) {
        showToast(err.message, "danger");
      }
    });
  }

  async function loadSystemConfigForm() {
    const cfg = await apiFetch("/api/admin/system-config");
    document.getElementById("sysNameInput").value = cfg.system_name || "";
    document.getElementById("sysWbFooter").value = cfg.workbench_footer || "";
    document.getElementById("sysAdminFooter").value = cfg.admin_footer || "";
  }

  async function loadModelVersions(operation = null) {
    const actor = modelActor();
    if (modelPicker.context?.actor !== actor) resetModelContext(actor);
    if (!actor || modelPicker.authRequest) {
      modelMessage("管理员权限不可用，请重新登录核对权限。");
      updateModelControls();
      return false;
    }
    if (modelPicker.busy && modelPicker.busy !== operation) return false;
    const request = {kind: "read", context: modelPicker.context};
    modelPicker.read = request;
    modelPicker.stale = true;
    modelMessage("正在读取服务端绑定，当前显示未确认，请稍候。");
    updateModelControls();
    try {
      const data = await apiFetch("/api/admin/models", {}, () => currentModelRequest(request));
      if (!currentModelRequest(request)) return false;
      if (!Array.isArray(data?.versions) || data.versions.some(v => !v || typeof v.id !== "string"
          || !v.id || !Array.isArray(v.active_modes) || v.active_modes.some(m => typeof m !== "string"))
          || new Set(data.versions.map(v => v.id)).size !== data.versions.length) {
        throw new Error("版本列表响应无效");
      }
      renderModelVersions(data.versions);
      modelPicker.stale = false;
      modelMessage("已读取服务端实际绑定。仅切换勾选模式，未选模式保持原绑定；只影响新发起的任务。");
      return true;
    } catch (err) {
      if (!currentModelRequest(request)) return false;
      if (!rejectModelAccess(err, request)) {
        modelMessage(`版本读取失败：${err.message || "请求异常"}。已有显示为旧绑定，请刷新后再操作。`);
      }
      return false;
    } finally {
      if (ownsModelContext(request.context) && modelPicker.read === request) {
        modelPicker.read = null;
        updateModelControls();
      }
    }
  }

  function renderModelVersions(list) {
    const tbody = document.getElementById("modelVersionsBody");
    modelPicker.generation += 1;
    modelPicker.rows.clear();
    const generation = modelPicker.generation;
    tbody.innerHTML = list.length ? list.map((v, index) => {
      const options = Object.hasOwn(modelModes, v.tier) ? modelModes[v.tier] : [];
      const allowed = options.map(([mode]) => mode);
      const available = options.length > 0 && v.file_exists === true
        && v.active_modes.every(mode => allowed.includes(mode));
      modelPicker.rows.set(v.id, {version: v, allowed, available, generation});
      const names = v.active_modes.map(mode => options.find(([value]) => mode === value)?.[1] || "未知模式");
      return `
      <tr>
        <td><strong>${escapeHtml(v.tier)}</strong> · ${escapeHtml(v.version_name)}</td>
        <td>${v.file_exists === true ? `<span class="badge bg-success">可用</span>`
          : `<span class="badge bg-warning text-dark">${v.file_exists === false ? "缺失" : "状态未知"}</span>`}</td>
        <td>${names.length ? escapeHtml(names.join("、")) : `<span class="text-muted">未绑定</span>`}</td>
        <td>
          <fieldset class="mb-2 position-relative"><legend class="visually-hidden">为 ${escapeHtml(v.version_name)} 选择生效模式</legend>
            ${options.map(([mode, name], optionIndex) => {
              const id = `model-mode-${generation}-${index}-${optionIndex}`;
              return `<div class="form-check"><input type="checkbox" class="form-check-input" id="${id}" value="${mode}" data-model-version="${escapeHtml(v.id)}"${available ? "" : " disabled"} />
                <label class="form-check-label" for="${id}">${name}</label></div>`;
            }).join("")}
          </fieldset>
          ${available ? "" : `<div class="small text-warning mb-1">${!options.length ? "档位未知，不能启用" : "文件或模式信息不可用，不能启用"}</div>`}
          <button type="button" class="btn btn-outline-primary btn-sm" data-model-version="${escapeHtml(v.id)}" data-app-click="AdminApp.activateModel" data-app-args="${escapeHtml(JSON.stringify([v.id, generation]))}"${available ? "" : " disabled"}>切换所选模式</button>
        </td>
      </tr>`;
    }).join("") : `<tr><td colspan="4" class="text-center text-muted py-3">暂无已登记权重版本</td></tr>`;
  }

  async function activateModel(versionId, generation) {
    const context = modelPicker.context;
    if (!ownsModelContext(context) || modelPicker.authRequest || modelPicker.busy || modelPicker.read || modelPicker.stale) return;
    const row = modelPicker.rows.get(versionId);
    if (!row?.available || generation !== row.generation) return;
    const selected = [...document.getElementById("modelVersionsBody").querySelectorAll('input[type="checkbox"]:checked')]
      .filter(el => el.getAttribute("data-model-version") === versionId).map(el => el.value);
    if (!selected.length || selected.some(mode => !row.allowed.includes(mode))) {
      modelMessage("请选择当前档位支持的至少一个生效模式，不能跨档；未选模式保持原绑定。");
      return;
    }
    const modes = row.allowed.filter(mode => selected.includes(mode));
    const request = {kind: "activate", context};
    modelPicker.busy = request;
    modelMessage("正在提交所选模式，请勿重复操作；实际绑定将在提交后重新读取。");
    updateModelControls();
    try {
      await apiFetch(`/api/admin/models/${encodeURIComponent(versionId)}/activate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({modes}),
      }, () => currentModelRequest(request));
      if (!currentModelRequest(request)) return;
      const refreshed = await loadModelVersions(request);
      if (!currentModelRequest(request)) return;
      const current = modelPicker.rows.get(versionId);
      if (!refreshed || !current || !modes.every(mode => current.version.active_modes.includes(mode))) {
        modelMessage("切换请求已提交，但未能确认所选模式的当前绑定，请刷新核对，勿重复提交。");
        return;
      }
      showToast("所选模式绑定已由服务端确认，新发起任务使用当前绑定", "success");
    } catch (err) {
      if (!currentModelRequest(request)) return;
      if (!rejectModelAccess(err, request)) {
        modelPicker.stale = true;
        modelMessage(`模式切换失败：${err.message || "请求异常"}。已保留选择，请刷新服务端绑定后再操作。`);
      }
    } finally {
      if (ownsModelContext(context) && modelPicker.busy === request) {
        modelPicker.busy = null;
        updateModelControls();
      }
    }
  }

  async function loadAnnotationsAndCandidates() {
    const [hist, anns] = await Promise.all([
      apiFetch("/api/screening/history?limit=30"),
      apiFetch("/api/admin/annotations"),
    ]);
    const cBody = document.getElementById("annotateCandidatesBody");
    const items = (hist.items || []).filter((i) => i.status === "hit" || i.status === "miss").slice(0, 15);
    cBody.innerHTML = items.length
      ? items.map((it) => `
        <tr>
          <td>${it.annotated_url ? `<img src="${it.annotated_url}" class="thumb-img" />` : "-"}</td>
          <td>${escapeHtml(it.task_type_label || "")} / ${escapeHtml(it.item_label)}</td>
          <td>${it.status === "hit" ? `<span class="badge bg-danger">命中</span>` : `<span class="badge bg-secondary">未命中</span>`}</td>
          <td>${escapeHtml(it.operator_name || "")}</td>
          <td class="d-flex gap-1">
            <button class="btn btn-outline-danger btn-sm" data-app-click="AdminApp.annotateItem" data-app-args="${escapeHtml(JSON.stringify([it.id, "周sir"]))}">标为周sir</button>
            <button class="btn btn-outline-secondary btn-sm" data-app-click="AdminApp.annotateItem" data-app-args="${escapeHtml(JSON.stringify([it.id, "false_positive"]))}">确认误报</button>
          </td>
        </tr>`).join("")
      : `<tr><td colspan="5" class="text-center text-muted py-2">暂无可标注的历史抓拍</td></tr>`;

    const aBody = document.getElementById("annotatedSamplesBody");
    const samples = anns.samples || [];
    aBody.innerHTML = samples.length
      ? samples.map((s) => `
        <tr>
          <td>${escapeHtml(s.source_label)} / ${escapeHtml(s.item_label)}</td>
          <td><span class="badge ${s.label === "周sir" ? "bg-danger" : "bg-secondary"}">${escapeHtml(s.label_display)}</span></td>
          <td>${escapeHtml(s.annotator_name)}</td>
          <td>${s.exported ? `<span class="badge bg-success">已导出</span>` : `<span class="badge bg-light text-dark border">待导出</span>`}</td>
          <td>${fmtTime(s.created_at)}</td>
        </tr>`).join("")
      : `<tr><td colspan="5" class="text-center text-muted py-2">尚无已标注样本</td></tr>`;
  }

  async function annotateItem(itemId, label) {
    try {
      await apiFetch("/api/admin/annotations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ screening_item_id: itemId, label }),
      });
      showToast(`已保存标注：${label === "周sir" ? "嫌疑人周sir" : "确认误报"}`, "success");
      loadAnnotationsAndCandidates();
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  async function exportDataset() {
    try {
      const resp = await apiFetch("/api/admin/annotations/export", { method: "POST" });
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "yolo_training_dataset.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showToast("YOLO 训练集 ZIP 已导出", "success");
      loadAnnotationsAndCandidates();
    } catch (err) {
      showToast(err.message, "danger");
    }
  }

  return {
    loadOverview,
    loadUsers,
    resetUserFilter,
    createUser,
    resetPassword,
    toggleUserStatus,
    queryChatAudit,
    initLlmConfig,
    initAnnotationsPage,
    activateModel,
    annotateItem,
    exportDataset,
  };
})();
