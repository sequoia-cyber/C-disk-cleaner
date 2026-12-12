/* ═══════════════════════════════════════
   磁盘清理 — 交互逻辑
   ═══════════════════════════════════════ */

const TOKEN = document.body.dataset.token;
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

const state = {
  results: [],
  selected: new Set(),
  pending: new Set(),
  ai: {},
  aiInfo: null,
  aiDone: false,
  appliedScanId: -1,
  config: null,
  tab: "clean",
  spacePath: "C:\\",
  spaceData: null,
  files: [],
  pendingClean: null,   // 空间地图里待清理的目录
};

/* ───────── 基础 ───────── */
function api(path, body) {
  const opt = {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Token": TOKEN, "Content-Type": "application/json" },
  };
  if (body !== undefined) opt.body = JSON.stringify(body);
  return fetch(path, opt).then(async (r) => {
    const j = await r.json().catch(() => ({}));
    setOffline(false);
    if (!r.ok) throw new Error(j.error || `请求失败 (${r.status})`);
    return j;
  }).catch((e) => {
    if (e instanceof TypeError || /fetch/i.test(e.message)) {
      setOffline(true);
      throw new Error("服务已断开，请重新启动程序后刷新页面");
    }
    throw e;
  });
}

/* 服务断线提示：页面能打开但后台没了，是最容易误判成「按钮坏了」的情况 */
let offlineShown = false;
function setOffline(on) {
  const bar = $("#offlineBar");
  if (!bar) return;
  bar.classList.toggle("is-hidden", !on);
  if (on && !offlineShown) {
    offlineShown = true;
    toast("服务已断开，重新启动程序后刷新页面", true);
  }
  if (!on) offlineShown = false;
}

function fmtSize(bytes) {
  if (!bytes || bytes < 0) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, n = bytes;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  const d = i >= 3 ? (n >= 100 ? 0 : 1) : (n >= 100 || i === 0 ? 0 : 1);
  return n.toFixed(d) + " " + u[i];
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

let toastTimer;
function toast(msg, isError) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast show" + (isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast" + (isError ? " error" : ""); }, 3400);
}

/* 数字滚动 */
function countUp(el, to, dur = 1000) {
  const from = parseFloat(el.dataset.v || "0") || 0;
  if (Math.abs(to - from) < 0.05) { el.textContent = to.toFixed(1); el.dataset.v = to; return; }
  const t0 = performance.now();
  function step(t) {
    const p = Math.min(1, (t - t0) / dur);
    const e = 1 - Math.pow(1 - p, 3);
    el.textContent = (from + (to - from) * e).toFixed(1);
    if (p < 1) requestAnimationFrame(step);
    else { el.dataset.v = to; el.textContent = to.toFixed(1); }
  }
  requestAnimationFrame(step);
}

/* ───────── 磁盘 ───────── */
function renderDisk(disk) {
  if (!disk || !disk.total) return;
  countUp($("#heroNum"), disk.free / 1073741824);
  $("#heroTotal").textContent = (disk.total / 1073741824).toFixed(0) + " GB";
  $("#heroUsed").textContent = disk.percent;

  const fill = $("#gaugeFill");
  fill.style.width = Math.min(100, disk.percent) + "%";
  fill.className = "gauge-fill" + (disk.percent > 96 ? " danger" : disk.percent > 90 ? " warn" : "");
}

/* ───────── Tab ───────── */
function moveInk() {
  const active = $(".tab.is-active");
  const ink = $("#tabInk");
  if (!active) return;
  ink.style.width = active.offsetWidth + "px";
  ink.style.transform = `translateX(${active.offsetLeft}px)`;
}

function initTabs() {
  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const name = tab.dataset.tab;
      if (state.tab === name) return;
      state.tab = name;
      $$(".tab").forEach((t) => t.classList.toggle("is-active", t === tab));
      $$(".panel").forEach((p) => p.classList.toggle("is-active", p.dataset.panel === name));
      moveInk();

      if (name === "space" && !state.spaceData) loadSpace(state.spacePath);
      if (name === "files" && !state.files.length) { /* 等用户点扫描 */ }
      $("#hero").classList.toggle("is-compact", name !== "clean");
      try { history.replaceState(null, "", "#" + name); } catch (e) { /* ignore */ }
    });
  });
  window.addEventListener("resize", moveInk);
  setTimeout(moveInk, 120);
}

/* ───────── 风险合并 ───────── */
const RANK = { safe: 0, caution: 1, report: 2, keep: 2 };

function effRisk(item) {
  if (item.risk === "report") return "report";
  const ai = state.ai[item.id];
  if (!ai) return item.risk;
  return RANK[ai.risk] > RANK[item.risk] ? ai.risk : item.risk;
}

function riskLabel(r) {
  return r === "safe" ? "安全" : r === "keep" ? "保留" : r === "caution" ? "需确认" : "仅看";
}

function aiTag(ai) {
  if (!ai) return "";
  const label = ai.risk === "safe" ? "可删" : ai.risk === "keep" ? "保留" : "谨慎";
  if (ai.source === "ai") return `<span class="tag ai" title="本地 AI 判断">AI · ${label}</span>`;
  if (ai.source === "rule_guarded") {
    return `<span class="tag ai guarded" title="AI 判断偏宽松，已按保守策略处理">规则 · ${label}</span>`;
  }
  return `<span class="tag ai rule" title="规则引擎判断">规则 · ${label}</span>`;
}

function aiReason(ai, item) {
  if (!ai || !ai.reason) return "";
  const norm = (s) => String(s || "").trim().replace(/[。.，,\s]+$/g, "");
  const r = norm(ai.reason), d = norm(item && item.desc), n = norm(item && item.name);
  if (!r) return "";
  if ((d && (r === d || d.includes(r) || r.includes(d))) || (n && n.includes(r))) return "";
  const note = ai.source === "rule_guarded"
    ? `　<span style="opacity:.7">AI 原判「${esc(ai.ai_hint || "更宽松")}」，已按保守策略处理</span>`
    : "";
  return `<div class="row-ai ${ai.risk}">${esc(ai.reason)}${note}</div>`;
}

/* ───────── 清理页 ───────── */
const GROUPS = {
  safe: { title: "可安全清理", hint: "纯缓存与临时文件" },
  caution: { title: "需要你确认", hint: "可能含个人数据" },
  report: { title: "仅统计", hint: "不会删除" },
};

function groupOf(r) {
  if (r.risk === "report") return "report";
  return effRisk(r) === "safe" ? "safe" : "caution";
}

function groupItems(key) {
  return state.results.filter((r) => r.deletable && groupOf(r) === key);
}

function renderClean() {
  const wrap = $("#cleanList");
  if (!state.results.length) {
    wrap.innerHTML = `<div class="placeholder">没有扫描到可清理的内容</div>`;
    updateDock();
    return;
  }

  const groups = { safe: [], caution: [], report: [] };
  state.results.forEach((r) => { groups[groupOf(r)].push(r); });

  let html = "";
  let counter = 0;
  ["safe", "caution", "report"].forEach((key) => {
    const items = groups[key];
    if (!items.length) return;
    const sum = items.reduce((a, b) => a + b.size, 0);
    const def = GROUPS[key];

    html += `<section class="group">
      <div class="group-head">
        <span class="group-title">${def.title}</span>
        <span class="group-count">${items.length}</span>
        <span class="group-hint">${def.hint}</span>
        ${key === "report" ? "" : (() => {
          const list = groupItems(key);
          const all = list.length > 0 && list.every((x) => state.selected.has(x.id));
          return `<button class="group-all" data-select-all="${key}">${all ? "取消全选" : "全选"}</button>`;
        })()}
        <span class="group-sum">${fmtSize(sum)}</span>
      </div>
      <div class="rows">`;

    items.forEach((it) => {
      const isSel = state.selected.has(it.id);
      const isPend = state.pending.has(it.id);
      const locked = !it.deletable;
      const ai = state.ai[it.id];
      const er = effRisk(it);
      const i = counter++;

      const boxCls = locked ? "box locked" : isSel ? "box on" : isPend ? "box pending" : "box";
      const checkSvg = isPend
        ? `<svg viewBox="0 0 24 24"><path d="M12 7v6" stroke-linecap="round"/><circle cx="12" cy="16.5" r=".6" fill="#fff" stroke="none"/></svg>`
        : `<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>`;

      html += `<div class="row ${locked ? "is-locked" : ""}" style="--i:${Math.min(i, 12)}" data-id="${esc(it.id)}">
        <div class="${boxCls}" data-check="${esc(it.id)}">${checkSvg}</div>
        <div class="row-main">
          <div class="row-line">
            <span class="row-name">${esc(it.name)}</span>
            <span class="tag ${er === "keep" ? "caution" : er}">${riskLabel(er)}</span>
            ${ai ? aiTag(ai) : ""}
          </div>
          <div class="row-path" title="${esc(it.path)}">${esc(it.path)}</div>
          <div class="row-note">${esc(it.desc)}</div>
          ${ai ? aiReason(ai, it) : ""}
          ${isPend ? `<div class="inline-confirm">
            <span>这一项可能含个人数据，确认删除？</span>
            <button class="mini-btn" data-cancel-pend="${esc(it.id)}">算了</button>
            <button class="mini-btn danger" data-ok-pend="${esc(it.id)}">确认</button>
          </div>` : ""}
        </div>
        <div class="row-side">
          <div class="row-size">${fmtSize(it.size)}</div>
          <div class="row-files">${it.count ? it.count.toLocaleString() + " 文件" : "—"}</div>
          ${it.kind === "recyclebin" ? `<button class="mini-btn danger" data-empty-bin="1">清空</button>` : ""}
        </div>
      </div>`;
    });
    html += `</div></section>`;
  });

  wrap.innerHTML = html;
  bindRows();
  updateDock();
}

function toggleSelect(id) {
  const item = state.results.find((r) => r.id === id);
  if (!item) return;
  if (!item.deletable) { toast("这一项只做统计，不提供删除"); return; }

  if (state.pending.has(id)) {
    state.pending.delete(id); state.selected.add(id);
  } else if (state.selected.has(id)) {
    state.selected.delete(id);
  } else if (effRisk(item) !== "safe") {
    state.pending.add(id);
  } else {
    state.selected.add(id);
  }
  renderClean();
}

function bindRows() {
  $$("[data-empty-bin]").forEach((el) => {
    el.addEventListener("click", (e) => { e.stopPropagation(); askEmptyBin(); });
  });

  // 整行可点：不必精准点到那个小方块
  $$("#cleanList .row").forEach((row) => {
    row.addEventListener("click", (e) => {
      if (e.target.closest("button, .inline-confirm, .mini-btn")) return;
      toggleSelect(row.dataset.id);
    });
  });

  $$("[data-select-all]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const key = btn.dataset.selectAll;
      const list = groupItems(key);
      if (!list.length) return;
      const all = list.every((x) => state.selected.has(x.id));
      list.forEach((x) => {
        if (all) { state.selected.delete(x.id); state.pending.delete(x.id); }
        else { state.pending.delete(x.id); state.selected.add(x.id); }
      });
      if (!all && key === "caution") {
        toast(`${list.length} 项已选，确认时需要输入「确认清理」`);
      }
      renderClean();
    });
  });

  $$("[data-check]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleSelect(el.dataset.check);
    });
  });

  $$("[data-ok-pend]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      const id = el.dataset.okPend;
      state.pending.delete(id); state.selected.add(id);
      renderClean();
    });
  });

  $$("[data-cancel-pend]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      state.pending.delete(el.dataset.cancelPend);
      renderClean();
    });
  });
}

function updateDock() {
  const sel = state.results.filter((r) => state.selected.has(r.id));
  const bytes = sel.reduce((a, b) => a + b.size, 0);

  const delItems = state.results.filter((r) => r.deletable);
  const delSum = delItems.reduce((a, b) => a + b.size, 0);
  const safeSum = delItems.filter((r) => effRisk(r) === "safe").reduce((a, b) => a + b.size, 0);

  $("#mReclaim").textContent = fmtSize(delSum);
  $("#mSafe").textContent = fmtSize(safeSum);
  $("#mSelected").textContent = fmtSize(bytes);

  $("#dockCount").textContent = sel.length;
  $("#dockSize").textContent = fmtSize(bytes);
  $("#dock").classList.toggle("show", sel.length > 0);
  $("#btnClean").disabled = sel.length === 0;
  $("#btnClean").textContent = sel.length ? `清理 ${sel.length} 项` : "清理选中";
}

/* ───────── 扫描 ───────── */
function startScan() {
  state.ai = {}; state.aiDone = false;
  api("/api/scan", {}).then(() => poll()).catch((e) => toast(e.message, true));
}

function poll() {
  api("/api/scan/state").then(({ state: s }) => {
    renderDisk(s.disk);

    if (s.scanning) {
      $("#scanProgress").classList.remove("is-hidden");
      const pct = s.total ? Math.round((s.done / s.total) * 100) : 0;
      $("#scanText").textContent = `正在扫描 · ${s.current || "准备"}`;
      $("#scanPct").textContent = pct + "%";
      setTimeout(poll, 500);
      return;
    }

    $("#scanProgress").classList.add("is-hidden");

    if (s.error) { toast("扫描出错：" + s.error, true); return; }

    const sid = s.scan_id || 0;
    if (sid !== state.appliedScanId && s.finished_at) {
      state.appliedScanId = sid;
      state.results = s.results || [];
      state.ai = {}; state.aiDone = false;
      const alive = new Set(state.results.map((r) => r.id));
      state.selected = new Set([...state.selected].filter((id) => alive.has(id)));
      state.pending = new Set([...state.pending].filter((id) => alive.has(id)));
      renderClean();
      analyzeTargets();
    }
  }).catch(() => setTimeout(poll, 1500));
}

function analyzeTargets() {
  const items = state.results
    .filter((r) => r.deletable && r.size > 0)
    .map((r) => ({ id: r.id, name: r.name, path: r.path, size: r.size,
                   desc: r.desc, risk: r.risk }));

  if (!items.length || state.aiDone) return;

  if (!state.aiInfo) {
    api("/api/ai/status").then((r) => { renderAI(r.ai); analyzeTargets(); }).catch(() => {});
    return;
  }
  if (!state.aiInfo.available) return;

  state.aiDone = true;
  $("#aiBadge").className = "ai-pill loading";
  $("#aiText").textContent = `分析中 ${items.length} 项`;

  api("/api/ai/analyze", { items }).then((res) => {
    if (res.results) {
      state.ai = res.results;
      renderClean();
    }
  }).catch(() => { state.aiDone = false; })
    .finally(() => renderAI(state.aiInfo));
}

function renderAI(ai) {
  if (!ai) return;
  state.aiInfo = ai;
  const badge = $("#aiBadge");
  if (ai.available) {
    badge.className = "ai-pill ok";
    $("#aiText").textContent = String(ai.model || "").split("/").pop();
    badge.title = `${ai.provider} @ ${ai.endpoint}\n模型: ${ai.model}`
      + (ai.vision ? "\n\n当前是视觉模型，文本判断能力有限，建议装 qwen2.5:7b 这类文本模型" : "");
  } else {
    badge.className = "ai-pill off";
    $("#aiText").textContent = "规则模式";
    badge.title = ai.error || "未检测到本地 AI";
  }
  if (ai.available && state.results.length && !state.aiDone) setTimeout(analyzeTargets, 0);
}

/* ───────── 空间地图 ───────── */
function crumbsHtml(path) {
  const drive = (String(path).match(/^[A-Za-z]:/) || ["C:"])[0];
  const rest = String(path).slice(drive.length).replace(/^\\+/, "");
  const parts = rest ? rest.split("\\").filter(Boolean) : [];

  let html = `<span class="crumb${parts.length === 0 ? " is-last" : ""}" data-goto="${esc(drive)}\\">${esc(drive)}</span>`;
  let acc = drive + "\\";
  parts.forEach((p, i) => {
    acc = acc.replace(/\\+$/, "") + "\\" + p;
    const last = i === parts.length - 1;
    html += `<span class="crumb-sep">›</span>
      <span class="crumb${last ? " is-last" : ""}" data-goto="${esc(acc)}">${esc(p)}</span>`;
  });
  return html;
}

async function loadSpace(path) {
  state.spacePath = path;
  $("#crumbs").innerHTML = crumbsHtml(path);
  $$("#crumbs [data-goto]").forEach((el) => {
    el.addEventListener("click", () => loadSpace(el.dataset.goto));
  });
  $("#spaceSum").textContent = "";
  $("#spaceList").innerHTML = `<div class="placeholder">正在分析，目录越大耗时越久…</div>`;

  try {
    const res = await api("/api/space?path=" + encodeURIComponent(path));
    if (!res.ok) throw new Error(res.error || "读取失败");
    state.spaceData = res;
    renderSpace(res);
  } catch (e) {
    $("#spaceList").innerHTML = `<div class="placeholder">${esc(e.message)}</div>`;
  }
}

function renderSpace(res) {
  $("#spaceSum").textContent = `合计 ${fmtSize(res.total)}`;
  const max = res.children.length ? res.children[0].size : 1;

  if (!res.children.length) {
    $("#spaceList").innerHTML = `<div class="placeholder">这个目录是空的</div>`;
    return;
  }

  $("#spaceList").innerHTML = res.children.map((c, i) => {
    const w = Math.max(1.5, (c.size / max) * 100);
    const icon = c.is_dir
      ? `<svg class="srow-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h4l2 2.5h9A1.5 1.5 0 0 1 21 10v8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18z" stroke-linejoin="round"/></svg>`
      : `<svg class="srow-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M14 3H7a1.5 1.5 0 0 0-1.5 1.5v15A1.5 1.5 0 0 0 7 21h10a1.5 1.5 0 0 0 1.5-1.5V7.5z" stroke-linejoin="round"/><path d="M14 3v4.5h4.5"/></svg>`;

    const acts = c.is_dir
      ? `<button class="mini-btn" data-enter="${esc(c.path)}">进入</button>
         <button class="mini-btn danger" data-clean-path="${esc(c.path)}"
           ${c.deletable && c.size > 0 ? "" : "disabled"}>清理</button>`
      : `<button class="mini-btn" data-reveal="${esc(c.path)}">定位</button>`;

    return `<div class="srow ${c.is_dir ? "" : "is-file"}" style="--i:${Math.min(i, 14)}" data-row="${esc(c.path)}">
      <div class="srow-main">${icon}<span class="srow-name">${esc(c.name)}</span></div>
      <div class="sbar ${c.deletable ? "" : "muted"}"><i style="width:${w}%"></i></div>
      <div class="srow-size">${fmtSize(c.size)}<em>${c.pct}%</em></div>
      <div class="srow-act">${acts}</div>
    </div>`;
  }).join("");

  $$("#spaceList [data-enter]").forEach((el) => {
    el.addEventListener("click", (e) => { e.stopPropagation(); loadSpace(el.dataset.enter); });
  });
  $$("#spaceList [data-clean-path]").forEach((el) => {
    el.addEventListener("click", (e) => { e.stopPropagation(); askCleanPath(el.dataset.cleanPath); });
  });
  $$("#spaceList [data-reveal]").forEach((el) => {
    el.addEventListener("click", (e) => { e.stopPropagation(); reveal(el.dataset.reveal); });
  });
  // 点整行 = 进入
  $$("#spaceList .srow:not(.is-file)").forEach((row) => {
    row.addEventListener("click", () => loadSpace(row.dataset.row));
  });
}

function askCleanPath(path) {
  const name = path.split("\\").filter(Boolean).pop();
  $("#confirmModal").querySelector("h2").textContent = "清理整个目录";
  $("#confirmSub").textContent = path;
  $("#confirmList").innerHTML = `<li class="ticket">
      <span class="tag caution">目录</span>
      <span class="ticket-name">${esc(name)}</span>
      <span class="ticket-size">全部内容</span>
    </li>`;
  $("#cautionWarn").classList.remove("is-hidden");
  $("#cautionWarn").querySelector("p").textContent =
    "该目录下的所有文件都会被删除。删错了只能从回收站恢复。";
  $("#typeWrap").classList.remove("is-hidden");
  $("#typeConfirm").value = "";
  $("#btnDoClean").disabled = true;
  state.pendingClean = { type: "path", path };
  $("#confirmModal").classList.remove("is-hidden");
  bindTypeConfirm();
}

async function doCleanPath(path) {
  $("#confirmModal").classList.add("is-hidden");
  showProgress("正在清理目录", path);
  try {
    await api("/api/space/clean", { path, confirm: "CONFIRM-CLEAN" });
    const s = await waitClean();
    $("#progressModal").classList.add("is-hidden");
    showResult(s);
    renderDisk(s.disk);
    if (state.tab === "space") loadSpace(state.spacePath);
  } catch (e) {
    $("#progressModal").classList.add("is-hidden");
    toast(e.message, true);
  }
}

function fmtEta(sec) {
  if (sec == null) return "估算中…";
  if (sec <= 3) return "马上完成";
  if (sec < 60) return `预计还需 ${Math.ceil(sec / 5) * 5} 秒`;
  const m = Math.floor(sec / 60), r = Math.round((sec % 60) / 10) * 10;
  if (m >= 30) return `预计还需 ${Math.round(m / 10) * 10} 分钟`;
  return r ? `预计还需 ${m} 分 ${r} 秒` : `预计还需 ${m} 分钟`;
}

/* 清理是后台任务：轮询进度，避免长时间「处理中…」看着像没反应 */
function waitClean() {
  return new Promise((resolve, reject) => {
    const tick = () => {
      api("/api/clean/state").then(({ state: s }) => {
        const pct = typeof s.pct === "number" && s.pct > 0
          ? Math.min(100, Math.round(s.pct))
          : (s.total ? Math.round((s.done / s.total) * 100) : 0);
        $("#progFill").style.width = Math.max(3, pct) + "%";
        $("#progPct").textContent = pct + "%";
        $("#progNow").textContent = s.current || "处理中";
        $("#progEta").textContent = s.eta != null ? fmtEta(s.eta) : "估算中…";
        if (s.running) { setTimeout(tick, 320); return; }
        if (s.error) { reject(new Error(s.error)); return; }
        resolve(s);
      }).catch(reject);
    };
    tick();
  });
}

function showProgress(title, sub) {
  $("#progTitle").textContent = title;
  $("#progSub").textContent = sub || "";
  $("#progFill").style.width = "3%";
  $("#progPct").textContent = "0%";
  $("#progNow").textContent = "准备中";
  $("#progressModal").classList.remove("is-hidden");
}

/* ───────── 大文件 ───────── */
async function scanFiles() {
  const btn = $("#btnScanFiles");
  btn.disabled = true; btn.textContent = "扫描中…";
  $("#fileList").innerHTML = `<div class="placeholder">正在遍历用户目录…</div>`;
  try {
    const res = await api("/api/large-files", {});
    state.files = res.files || [];
    renderFiles();
    if (state.files.length) analyzeFiles();
  } catch (e) {
    $("#fileList").innerHTML = `<div class="placeholder">${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false; btn.textContent = "重新扫描";
  }
}

function renderFiles() {
  if (!state.files.length) {
    $("#fileList").innerHTML = `<div class="placeholder">没有找到 200 MB 以上的文件</div>`;
    return;
  }
  const max = state.files[0].size;
  $("#fileList").innerHTML = state.files.map((f, i) => {
    const ai = state.ai[f.id];
    const w = Math.max(1.5, (f.size / max) * 100);
    return `<div class="srow is-file" style="--i:${Math.min(i, 14)}">
      <div class="srow-main">
        <svg class="srow-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6">
          <path d="M14 3H7a1.5 1.5 0 0 0-1.5 1.5v15A1.5 1.5 0 0 0 7 21h10a1.5 1.5 0 0 0 1.5-1.5V7.5z" stroke-linejoin="round"/>
          <path d="M14 3v4.5h4.5"/></svg>
        <div style="min-width:0">
          <div class="srow-name">${esc(f.name)} ${ai ? aiTag(ai) : ""}</div>
          <div class="row-path" title="${esc(f.path)}">${esc(f.path)}</div>
          ${ai ? aiReason(ai, f) : ""}
        </div>
      </div>
      <div class="sbar muted"><i style="width:${w}%"></i></div>
      <div class="srow-size">${fmtSize(f.size)}</div>
      <div class="srow-act"><button class="mini-btn" data-reveal="${esc(f.path)}">定位</button></div>
    </div>`;
  }).join("");

  $$("#fileList [data-reveal]").forEach((el) => {
    el.addEventListener("click", () => reveal(el.dataset.reveal));
  });
}

function analyzeFiles() {
  if (!state.files.length || !state.aiInfo || !state.aiInfo.available) return;
  api("/api/ai/analyze", { items: state.files.slice(0, 14) }).then((res) => {
    if (res.results) { state.ai = { ...state.ai, ...res.results }; renderFiles(); }
  }).catch(() => {});
}

function reveal(path) {
  api("/api/reveal", { path }).catch((e) => toast(e.message, true));
}

/* ───────── 系统占用 ───────── */
async function loadHogs() {
  try {
    const res = await api("/api/system-hogs");
    if (!res.items || !res.items.length) return;
    $("#sysBlock").innerHTML = `
      <div class="sys-head">
        <span class="sys-title">系统级占用</span>
        <span class="sys-sub">这些需要命令行或系统设置处理，工具不会擅自动手</span>
      </div>
      ${res.items.map((it) => `<div class="sys-row">
        <span class="sys-name">${esc(it.name)}</span>
        <span class="sys-hint" title="${esc(it.hint)}">${esc(it.hint)}</span>
        <span class="sys-size">${fmtSize(it.size)}</span>
      </div>`).join("")}`;
  } catch (e) { /* 忽略 */ }
}

function friendly(msg) {
  if (/SystemExit|PermissionError|WinError 5/i.test(msg)) {
    return "系统拦截了本次删除（权限或安全策略），换个小一点的目标再试";
  }
  return msg;
}

/* ───────── 确认弹窗 ───────── */
function bindTypeConfirm() {
  const inp = $("#typeConfirm");
  inp.oninput = () => {
    $("#btnDoClean").disabled = inp.value.trim() !== "确认清理";
  };
  setTimeout(() => inp.focus(), 80);
}

function askEmptyBin() {
  $("#confirmModal").querySelector("h2").textContent = "清空回收站";
  $("#confirmSub").textContent = "回收站里的文件将永久删除，无法恢复";
  $("#confirmList").innerHTML = `<li class="ticket">
      <span class="tag caution">回收站</span>
      <span class="ticket-name">全部内容</span>
      <span class="ticket-size">${fmtSize((state.results.find((r) => r.kind === "recyclebin") || {}).size || 0)}</span>
    </li>`;
  $("#cautionWarn").classList.remove("is-hidden");
  $("#cautionWarn").querySelector("p").textContent =
    "清空后这部分空间会立刻回到 C 盘，但文件无法再恢复。";
  $("#typeWrap").classList.remove("is-hidden");
  $("#typeConfirm").value = "";
  $("#btnDoClean").disabled = true;
  state.pendingClean = { type: "recyclebin" };
  $("#confirmModal").classList.remove("is-hidden");
  bindTypeConfirm();
}

function openConfirm() {
  const sel = state.results.filter((r) => state.selected.has(r.id));
  if (!sel.length) {
    toast("请先勾选要清理的项目", true);
    return;
  }

  const hasCaution = sel.some((r) => {
    const e = effRisk(r);
    return e === "caution" || e === "keep";
  });

  $("#confirmModal").querySelector("h2").textContent = "确认清理";
  $("#confirmSub").textContent = `${sel.length} 项 · 预计释放 ${fmtSize(sel.reduce((a, b) => a + b.size, 0))}`;
  $("#confirmList").innerHTML = sel.map((r) => {
    const e = effRisk(r);
    return `<li class="ticket">
      <span class="tag ${e === "keep" ? "caution" : e}">${riskLabel(e)}</span>
      <span class="ticket-name">${esc(r.name)}</span>
      <span class="ticket-size">${fmtSize(r.size)}</span>
    </li>`;
  }).join("");

  $("#cautionWarn").classList.toggle("is-hidden", !hasCaution);
  $("#typeWrap").classList.toggle("is-hidden", !hasCaution);
  $("#typeConfirm").value = "";
  $("#btnDoClean").disabled = hasCaution;
  state.pendingClean = { type: "targets", ids: [...state.selected] };
  $("#confirmModal").classList.remove("is-hidden");
  if (hasCaution) bindTypeConfirm();
}

async function doClean() {
  const act = state.pendingClean;
  if (!act) { toast("没有待处理的内容", true); return; }
  $("#btnDoClean").disabled = true;
  $("#btnDoClean").textContent = "处理中…";

  try {
    if (act.type === "recyclebin") {
      $("#confirmModal").classList.add("is-hidden");
      showProgress("正在清空回收站", "把空间还给 C 盘");
      const r = await api("/api/recyclebin/empty", { confirm: "CONFIRM-CLEAN" });
      $("#progressModal").classList.add("is-hidden");
      showResult({
        results: [{ id: "recyclebin", label: "回收站", ok: r.ok, deleted: r.items || 0,
                    failed: 0, released: r.released || 0, mode: "purge",
                    details: `清空 ${(r.items || 0).toLocaleString()} 项，释放 ${fmtSize(r.released || 0)}` }],
        total_released: r.released || 0,
      });
      renderDisk(r.disk);
      startScan();
    } else if (act.type === "path") {
      await doCleanPath(act.path);
    } else {
      $("#confirmModal").classList.add("is-hidden");
      showProgress("正在清理", `共 ${act.ids.length} 项`);
      await api("/api/clean", { ids: act.ids, confirm: "CONFIRM-CLEAN" });
      const s = await waitClean();
      $("#progressModal").classList.add("is-hidden");
      showResult(s);
      renderDisk(s.disk);
      state.selected.clear(); state.pending.clear();
      startScan();
    }
  } catch (e) {
    $("#progressModal").classList.add("is-hidden");
    toast(friendly(e.message), true);
  } finally {
    $("#btnDoClean").textContent = "删除";
    if (!$("#confirmModal").classList.contains("is-hidden")) $("#btnDoClean").disabled = false;
  }
}

function showResult(res) {
  const list = res.results || [];
  const del = list.reduce((a, r) => a + (r.deleted || 0), 0);
  const fail = list.reduce((a, r) => a + (r.failed || 0), 0);
  const total = res.total_released || 0;
  const inBin = list.some((r) => r.mode === "recyclebin" && (r.deleted || 0) > 0);

  $("#resultTitle").textContent = del > 0 ? "清理完成" : fail > 0 ? "没能删除" : "没有可删的内容";
  $("#resultSub").textContent = total > 0
    ? `删除 ${del} 个文件 · 释放 ${fmtSize(total)}`
    : (del > 0 ? `删除 ${del} 个文件 · 空间将在清空回收站后释放` : "未释放空间");

  $("#resultList").innerHTML = list.map((r) => {
    const item = state.results.find((x) => x.id === r.id);
    const name = r.label || (item ? item.name : (r.id === "_path" ? String(state.spacePath).split("\\").pop() : r.id));
    if (!r.ok) {
      return `<li class="ticket"><span class="ticket-name">${esc(name)}</span>
        <span class="ticket-note fail">${esc(r.reason || "失败")}</span></li>`;
    }
    return `<li class="ticket"><span class="ticket-name">${esc(name)}</span>
      <span class="ticket-note ${r.released ? "ok" : ""}">${esc(r.details || "")}</span>
      <span class="ticket-size">${r.released ? fmtSize(r.released) : "—"}</span></li>`;
  }).join("") || `<li class="ticket"><span class="ticket-name">没有需要处理的内容</span></li>`;

  const tip = $("#resultTip");
  if (fail > 0) {
    tip.className = "alert warn";
    tip.innerHTML = `<strong>${fail} 个文件正被程序占用</strong>
      <p>关掉浏览器、编辑器或聊天软件后，重新扫描再试一次。</p>`;
  } else {
    tip.className = "alert is-hidden";
  }

  $("#btnEmptyBin").classList.toggle("is-hidden", !inBin);
  $("#btnEmptyBin").textContent = "清空回收站，释放空间";
  $("#resultModal").classList.remove("is-hidden");
}

async function emptyBin() {
  const btn = $("#btnEmptyBin");
  btn.disabled = true; btn.textContent = "清空中…";
  try {
    const r = await api("/api/recyclebin/empty", { confirm: "CONFIRM-CLEAN" });
    toast(`已释放 ${fmtSize(r.released)}`);
    renderDisk(r.disk);
    $("#resultModal").classList.add("is-hidden");
    state.selected.clear(); state.pending.clear();
    startScan();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.textContent = "清空回收站，释放空间";
  }
}

/* ───────── 设置 ───────── */
function openSettings() {
  const c = state.config || {};
  const ai = c.ai || {}, safety = c.safety || {};
  $("#cfgEndpoint").value = ai.endpoint || "";
  $("#cfgModel").value = ai.model || "";
  $("#cfgRecycle").checked = safety.use_recycle_bin !== false;
  $("#cfgMax").value = safety.max_files_per_task || 20000;
  $("#settingsModal").classList.remove("is-hidden");
}

function saveSettings() {
  const cfg = {
    ai: { endpoint: $("#cfgEndpoint").value.trim(), model: $("#cfgModel").value.trim() },
    safety: {
      use_recycle_bin: $("#cfgRecycle").checked,
      max_files_per_task: Math.max(100, parseInt($("#cfgMax").value, 10) || 20000),
    },
  };
  api("/api/config", { config: cfg }).then((res) => {
    state.config = res.config;
    $("#settingsModal").classList.add("is-hidden");
    toast("设置已保存");
    api("/api/ai/status").then((r) => { renderAI(r.ai); if (r.ai.available) { state.aiDone = false; analyzeTargets(); } });
  }).catch((e) => toast(e.message, true));
}

/* ───────── 事件 ───────── */
function bind() {
  $("#btnSettings").addEventListener("click", openSettings);
  $("#btnSaveSettings").addEventListener("click", saveSettings);
  $("#btnCancelSettings").addEventListener("click", () => $("#settingsModal").classList.add("is-hidden"));

  $("#btnClean").addEventListener("click", openConfirm);
  $("#btnCancelClean").addEventListener("click", () => $("#confirmModal").classList.add("is-hidden"));
  $("#btnDoClean").addEventListener("click", doClean);
  $("#btnCloseResult").addEventListener("click", () => $("#resultModal").classList.add("is-hidden"));
  $("#btnEmptyBin").addEventListener("click", emptyBin);
  $("#btnClearSel").addEventListener("click", () => {
    state.selected.clear(); state.pending.clear(); renderClean();
  });

  $("#btnScanFiles").addEventListener("click", scanFiles);

  $$(".veil").forEach((v) => {
    v.addEventListener("click", (e) => { if (e.target === v) v.classList.add("is-hidden"); });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") $$(".veil").forEach((v) => v.classList.add("is-hidden"));
  });

  window.addEventListener("scroll", () => {
    $(".bar").classList.toggle("scrolled", window.scrollY > 8);
  }, { passive: true });
}



/* ───────── 启动 ───────── */
function boot() {
  bind();
  initTabs();

  const hash = (location.hash || "").replace("#", "");
  if (hash) {
    const t = $(`.tab[data-tab="${hash}"]`);
    if (t) t.click();
  }

  api("/api/config").then((r) => { state.config = r.config; }).catch(() => {});
  api("/api/env").then((r) => {
    $("#adminHint").classList.toggle("is-hidden", !!r.admin);
  }).catch(() => {});
  api("/api/ai/status").then((r) => renderAI(r.ai)).catch(() => {});
  loadHogs();
  poll();
}

boot();
