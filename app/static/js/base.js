/* 通用工具、HTTP 请求封装与 Tornado WebSocket 重连管理 */
(function (global) {
  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "-";
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function showToast(message, type = "info") {
    let holder = document.getElementById("globalToastBox");
    if (!holder) {
      holder = document.createElement("div");
      holder.id = "globalToastBox";
      holder.className = "toast-box";
      document.body.appendChild(holder);
    }
    const cls = type === "danger" ? "alert-danger" : type === "success" ? "alert-success" : type === "warning" ? "alert-warning" : "alert-primary";
    const el = document.createElement("div");
    el.className = `alert ${cls} shadow-sm py-2 px-3 mb-2`;
    el.textContent = message;
    holder.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function apiFetch(url, options = {}, isCurrentRequest = () => true) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...options,
    });
    if (resp.status === 401) {
      // Scoped readers must guard global effects as well as their DOM writes.
      // Recheck when the timer runs: another query may have succeeded meanwhile.
      if (isCurrentRequest()) {
        showToast("会话已失效或账号已禁用，请重新登录", "warning");
        setTimeout(() => { if (isCurrentRequest()) window.location.href = "/login"; }, 600);
      }
      const error = new Error("未登录或会话已失效");
      error.status = resp.status;
      throw error;
    }
    const contentType = resp.headers.get("content-type") || "";
    if (!resp.ok) {
      let detail = `请求失败 (${resp.status})`;
      if (contentType.includes("application/json")) {
        try {
          const data = await resp.json();
          detail = data.detail || detail;
        } catch (_) {}
      }
      const error = new Error(detail);
      error.status = resp.status;
      throw error;
    }
    if (contentType.includes("application/json")) {
      return await resp.json();
    }
    return resp;
  }

  function buildWsUrl(path, token) {
    const cfg = global.APP_CONFIG || {};
    const publicBase = String(cfg.wsPublicBase || "").trim().replace(/\/+$/, "");
    if (publicBase) {
      try {
        const configured = new URL(publicBase + path);
        if (configured.protocol === "ws:" || configured.protocol === "wss:") {
          // The HttpOnly session cookie authenticates the same-origin socket;
          // never put a session token in a URL that a proxy may log.
          const configuredOrigin = `${configured.protocol === "wss:" ? "https:" : "http:"}//${configured.host}`;
          if (configuredOrigin === window.location.origin) return configured.toString();
        }
      } catch (_) {}
      throw new Error("WebSocket public base must match the page origin");
    }
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const host = window.location.hostname || "127.0.0.1";
    const wsPort = cfg.wsPort || 8001;
    const hostname = host.includes(":") ? `[${host.replace(/^\[|\]$/g, "")}]` : host;
    const qs = token && cfg.wsTokenQueryEnabled ? `?token=${encodeURIComponent(token)}` : "";
    return `${proto}//${hostname}:${wsPort}${path}${qs}`;
  }

  function connectChannelWS(path, token, handlers = {}) {
    let ws = null;
    let closedByUser = false;
    let retryTimer = null;

    function open() {
      if (closedByUser) return;
      const url = buildWsUrl(path, token);
      try {
        ws = new WebSocket(url);
      } catch (err) {
        if (handlers.onStatus) handlers.onStatus("disconnected");
        scheduleRetry();
        return;
      }
      ws.onopen = () => {
        if (handlers.onStatus) handlers.onStatus("connected");
        if (handlers.onOpen) handlers.onOpen(ws);
      };
      ws.onmessage = (ev) => {
        let msg = null;
        try { msg = JSON.parse(ev.data); } catch (_) { return; }
        if (msg.type === "force_logout") {
          closedByUser = true;
          showToast(msg.reason || "账号已被禁用，会话已结束", "danger");
          setTimeout(() => { window.location.href = "/login"; }, 800);
          return;
        }
        if (handlers.onMessage) handlers.onMessage(msg);
      };
      ws.onclose = (ev) => {
        if (handlers.onStatus) handlers.onStatus("disconnected");
        if (ev.code === 4001 || ev.code === 4003) {
          closedByUser = true;
          showToast("会话已失效或账号已禁用，请重新登录", "danger");
          setTimeout(() => { window.location.href = "/login"; }, 800);
          return;
        }
        if (!closedByUser) scheduleRetry();
      };
      ws.onerror = () => {
        if (handlers.onStatus) handlers.onStatus("disconnected");
      };
    }

    function scheduleRetry() {
      if (retryTimer || closedByUser) return;
      retryTimer = setTimeout(() => {
        retryTimer = null;
        open();
      }, 3000);
    }

    open();
    return {
      send(obj) {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify(obj));
          return true;
        }
        return false;
      },
      close() {
        closedByUser = true;
        if (retryTimer) clearTimeout(retryTimer);
        if (ws) {
          try { ws.close(); } catch (_) {}
        }
      },
    };
  }

  function installCspActionDelegates() {
    const actionAllowlist = {
      AppUtils: new Set(["doLogout"]),
      Workbench: new Set([
        "switchTab", "loadHome", "clearStaticSelection", "runStaticBatch", "runVideoScreening",
        "startCameraScreening", "stopCameraScreening", "showStageImage", "startFlow", "stopFlow",
        "loadHistory", "resetHistoryFilter", "pushToOffice", "sendOfficeText", "sendOfficeEmoji",
        "sendOfficeImage", "onAgentImageSelect", "clearAgentImage", "askAgent", "clearAgentHistory",
        "previewImage",
      ]),
      AdminApp: new Set([
        "loadOverview", "loadUsers", "resetUserFilter", "createUser", "resetPassword",
        "toggleUserStatus", "queryChatAudit", "initLlmConfig", "initAnnotationsPage",
        "activateModel", "annotateItem", "exportDataset",
      ]),
    };
    const invoke = (eventName, event) => {
      const target = event.target && typeof event.target.closest === "function"
        ? event.target.closest(`[data-app-${eventName}]`) : null;
      if (!target || target.disabled) return;
      const binding = target.getAttribute(`data-app-${eventName}`) || "";
      const split = binding.indexOf(".");
      if (split < 1) return;
      const namespace = binding.slice(0, split);
      const method = binding.slice(split + 1);
      if (!Object.hasOwn(actionAllowlist, namespace) || !actionAllowlist[namespace].has(method)) return;
      const allowed = namespace === "AppUtils" ? global.AppUtils
        : namespace === "Workbench" ? global.Workbench
          : namespace === "AdminApp" ? global.AdminApp : null;
      if (!allowed || !/^[A-Za-z][A-Za-z0-9]*$/.test(method) || typeof allowed[method] !== "function") return;
      let args = [];
      try {
        const parsed = JSON.parse(target.getAttribute("data-app-args") || "[]");
        if (!Array.isArray(parsed) || parsed.length > 4
            || parsed.some((value) => !["string", "number", "boolean"].includes(typeof value))) return;
        args = parsed;
      } catch (_) { return; }
      if (eventName === "change" && target.dataset.appElement === "true") {
        if (args.length !== 0 || !["onAgentImageSelect", "sendOfficeImage"].includes(method)) return;
        args.push(target);
      }
      allowed[method](...args);
    };
    document.addEventListener("click", (event) => invoke("click", event));
    document.addEventListener("change", (event) => invoke("change", event));
  }

  async function doLogout() {
    try {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
    } catch (_) {}
    window.location.href = "/login";
  }

  global.AppUtils = {
    escapeHtml,
    fmtTime,
    showToast,
    apiFetch,
    buildWsUrl,
    connectChannelWS,
    doLogout,
  };
  installCspActionDelegates();
})(window);
