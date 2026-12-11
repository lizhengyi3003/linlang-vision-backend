/* FR-08 数智指挥大屏：WebSocket 实时指标 + 可拖拽/缩放/巡游的 3D 全息线框数字人 */
(function () {
  const { apiFetch, escapeHtml, fmtTime, connectChannelWS } = window.AppUtils;

  function renderMetrics(m) {
    if (!m) return;
    document.getElementById("bsUpdatedAt").textContent = fmtTime(m.updated_at);

    document.getElementById("bsHitsTotal").textContent = m.hits.total;
    document.getElementById("bsHits24h").textContent = m.hits.last_24h;
    document.getElementById("bsCompTaskHits").textContent = m.hits.composition.screening_task_hits;
    document.getElementById("bsCompFlowAlerts").textContent = m.hits.composition.camera_flow_alerts;
    document.getElementById("bsCompFlowEntries").textContent = m.hits.composition.flow_cumulative_entries;

    document.getElementById("bsTasksTotal").textContent = m.tasks.total;
    document.getElementById("bsTaskStatic").textContent = m.tasks.distribution.static_image;
    document.getElementById("bsTaskVideo").textContent = m.tasks.distribution.video_file;
    document.getElementById("bsTaskCamera").textContent = m.tasks.distribution.lan_camera;
    document.getElementById("bsTaskFlowAlert").textContent = m.tasks.distribution.camera_flow_alert;

    document.getElementById("bsCenterHits").textContent = m.hits.total;
    document.getElementById("bsCenterTasks").textContent = m.tasks.total;
    document.getElementById("bsCenterOnline").textContent = m.online.total_online;

    document.getElementById("bsMsg24h").textContent = m.messages.last_24h;
    document.getElementById("bsMsgTotal").textContent = m.messages.total;
    document.getElementById("bsMsgText").textContent = m.messages.composition.text;
    document.getElementById("bsMsgImage").textContent = m.messages.composition.image;
    document.getElementById("bsMsgEmoji").textContent = m.messages.composition.emoji;
    document.getElementById("bsMsgAlert").textContent = m.messages.composition.alert;

    document.getElementById("bsOnlineTotal").textContent = m.online.total_online;
    document.getElementById("bsOnlineOffice").textContent = m.online.by_channel.office;
    document.getElementById("bsOnlineScreening").textContent = m.online.by_channel.screening;
    document.getElementById("bsOnlineFlow").textContent = m.online.by_channel.flow;

    const officers = m.online.online_officers || [];
    const holder = document.getElementById("bsOnlineOfficers");
    if (!officers.length) {
      holder.textContent = "暂无在线人员";
    } else {
      holder.innerHTML = officers
        .map((o) => `<span class="badge bg-info bg-opacity-25 text-info border border-info me-1 mb-1">${escapeHtml(o.username)}</span>`)
        .join("");
    }

    document.getElementById("bsAccTotal").textContent = m.accounts.total;
    document.getElementById("bsAccEnabled").textContent = m.accounts.enabled;
    document.getElementById("bsAccDisabled").textContent = m.accounts.disabled;
    document.getElementById("bsAccAdmin").textContent = m.accounts.admin;
  }

  // 纯前端 Canvas 3D 线框数字人（拖拽旋转、滚轮缩放、自动巡游，不影响任何业务指标）
  function initDigitalHuman() {
    const canvas = document.getElementById("digitalHumanCanvas");
    const ctx = canvas.getContext("2d");
    let rotY = 0.25;
    let rotX = 0.08;
    let scale = 1.0;
    let autoTour = true;
    let dragging = false;
    let lastX = 0;
    let lastY = 0;

    // 构造 3D 人形骨架与轮廓点云
    const nodes = [
      [0, -1.35, 0],     // 0 头顶
      [0, -1.05, 0],     // 1 颈部
      [-0.42, -0.92, 0], // 2 左肩
      [0.42, -0.92, 0],  // 3 右肩
      [-0.58, -0.35, 0.1], // 4 左肘
      [0.58, -0.35, 0.1],  // 5 右肘
      [-0.62, 0.2, 0.22],  // 6 左手
      [0.62, 0.2, 0.22],   // 7 右手
      [0, -0.25, 0],     // 8 躯干中
      [-0.25, 0.22, 0],  // 9 左髋
      [0.25, 0.22, 0],   // 10 右髋
      [-0.28, 0.85, 0.05], // 11 左膝
      [0.28, 0.85, 0.05],  // 12 右膝
      [-0.3, 1.45, 0],   // 13 左脚
      [0.3, 1.45, 0],    // 14 右脚
    ];
    const edges = [
      [0, 1], [1, 2], [1, 3], [2, 4], [4, 6], [3, 5], [5, 7],
      [1, 8], [2, 8], [3, 8], [8, 9], [8, 10], [9, 10],
      [9, 11], [11, 13], [10, 12], [12, 14],
    ];

    canvas.addEventListener("mousedown", (e) => { dragging = true; lastX = e.clientX; lastY = e.clientY; });
    window.addEventListener("mouseup", () => { dragging = false; });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      rotY += (e.clientX - lastX) * 0.012;
      rotX = Math.max(-0.8, Math.min(0.8, rotX + (e.clientY - lastY) * 0.01));
      lastX = e.clientX;
      lastY = e.clientY;
    });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      scale = Math.max(0.6, Math.min(1.8, scale + (e.deltaY < 0 ? 0.08 : -0.08)));
    }, { passive: false });

    const btnTour = document.getElementById("btnToggleTour");
    btnTour.addEventListener("click", () => {
      autoTour = !autoTour;
      btnTour.textContent = autoTour ? "巡游中" : "已暂停巡游";
    });

    function project(pt) {
      let [x, y, z] = pt;
      const cy = Math.cos(rotY), sy = Math.sin(rotY);
      const x1 = x * cy - z * sy;
      const z1 = x * sy + z * cy;
      const cx = Math.cos(rotX), sx = Math.sin(rotX);
      const y2 = y * cx - z1 * sx;
      const z2 = y * sx + z1 * cx;
      const depth = 4.2 / (4.2 + z2);
      return [
        canvas.width / 2 + x1 * 105 * scale * depth,
        canvas.height / 2 + y2 * 95 * scale * depth,
        depth,
      ];
    }

    let phase = 0;
    function draw() {
      if (autoTour && !dragging) rotY += 0.008;
      phase += 0.03;
      ctx.clearRect(0, 0, canvas.width, canvas.height);

      // 底部全息扫描光环
      ctx.strokeStyle = "rgba(56, 189, 248, 0.32)";
      ctx.lineWidth = 1.5;
      for (let r = 45; r <= 125; r += 40) {
        ctx.beginPath();
        ctx.ellipse(canvas.width / 2, canvas.height - 32, r * scale, r * 0.25 * scale, 0, 0, Math.PI * 2);
        ctx.stroke();
      }

      const projected = nodes.map(project);
      // 头部光环
      const head = projected[0];
      ctx.beginPath();
      ctx.arc(head[0], head[1] + 10 * scale, 18 * scale * head[2], 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(56, 189, 248, 0.85)";
      ctx.lineWidth = 2;
      ctx.stroke();

      // 骨架连线
      ctx.strokeStyle = "rgba(14, 165, 233, 0.85)";
      ctx.lineWidth = 2.2;
      edges.forEach(([a, b]) => {
        ctx.beginPath();
        ctx.moveTo(projected[a][0], projected[a][1]);
        ctx.lineTo(projected[b][0], projected[b][1]);
        ctx.stroke();
      });

      // 关节点脉冲
      projected.forEach(([px, py, d], idx) => {
        ctx.beginPath();
        const r = (idx === 8 ? 5 + Math.sin(phase) * 1.5 : 3.5) * d;
        ctx.arc(px, py, r, 0, Math.PI * 2);
        ctx.fillStyle = idx === 8 ? "#38bdf8" : "#e0f2fe";
        ctx.fill();
      });

      requestAnimationFrame(draw);
    }
    draw();
  }

  async function init() {
    setInterval(() => {
      document.getElementById("bsClock").textContent = fmtTime(Date.now() / 1000);
    }, 1000);
    document.getElementById("bsClock").textContent = fmtTime(Date.now() / 1000);
    initDigitalHuman();

    const me = await apiFetch("/api/auth/me");
    window.APP_CONFIG.wsPort = me.ws_port || window.APP_CONFIG.wsPort;
    const initial = await apiFetch("/api/screen/metrics");
    renderMetrics(initial);

    const statusBadge = document.getElementById("bsRunStatus");
    connectChannelWS("/ws/big-screen", me.ws_token, {
      onStatus(st) {
        if (st === "connected") {
          statusBadge.className = "badge bg-success px-3 py-2";
          statusBadge.textContent = "运行正常";
        } else {
          // FR-08 异常：推送中断保留最后一次成功数据，状态改为非正常
          statusBadge.className = "badge bg-warning text-dark px-3 py-2";
          statusBadge.textContent = "推送中断（保留上次数据，重连中）";
        }
      },
      onMessage(msg) {
        if (msg.type === "metrics" && msg.data) renderMetrics(msg.data);
      },
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
