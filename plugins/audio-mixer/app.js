"use strict";

const BRIDGE = "http://127.0.0.1:18766";

const SVG_VOL = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 6h2.7L8.5 3.2v9.6L5.2 10H2.5z"/><path d="M11 5.6a3.4 3.4 0 0 1 0 4.8"/><path d="M12.9 3.8a6 6 0 0 1 0 8.4"/></svg>`;
const SVG_MUTE = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 6h2.7L8.5 3.2v9.6L5.2 10H2.5z"/><path d="M11 6l3.2 4"/><path d="M14.2 6L11 10"/></svg>`;
const SVG_JUMP = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 3.5h6v6"/><path d="M12.2 3.8L4 12"/></svg>`;
const SVG_CLOSE = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M4.2 4.2l7.6 7.6"/><path d="M11.8 4.2l-7.6 7.6"/></svg>`;

const PEAK_THRESHOLD = 0.005;

let state = null;
let online = false;
let toastTimer = null;

// 滑块防抖与防回跳状态：DOM 节点始终复用，永不在轮询时销毁重建
let isDragging = false;
let holdValue = null;      // 0..1，用户最近一次设定的目标音量
let holdUntil = 0;         // ms，锁定窗口到期时间
let holdSeq = 0;           // 用户操作时记录的桥接 seq
let lastMuteSetAt = 0;
let heldMuted = null;
let lastVolPostAt = 0;
let lastLiveSig = "";
const iconCache = new Map();       // exe_low -> dataUrl | null
const iconPending = new Set();

const $ = (id) => document.getElementById(id);

const masterRow = $("masterRow");
const masterOffline = $("masterOffline");
const masterMuteBtn = $("masterMuteBtn");
const masterLabel = $("masterLabel");
const masterDot = $("masterDot");
const masterSlider = $("masterSlider");
const masterPct = $("masterPct");

function applyTheme(t) {
  document.body.classList.toggle("light", t === "light");
  document.body.classList.toggle("dark", t !== "light");
}

function showToast(msg) {
  if (!msg) return;
  const el = $("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 1800);
}

async function apiGet(path) {
  const res = await pf.http.get(BRIDGE + path);
  if (!res || res.status !== 200) throw new Error("http " + (res ? res.status : 0));
  return JSON.parse(res.body);
}

async function apiPost(path, payload) {
  const res = await pf.http.post(BRIDGE + path, {
    body: JSON.stringify(payload || {}),
    headers: { "Content-Type": "application/json" },
  });
  if (!res || res.status !== 200) throw new Error("http " + (res ? res.status : 0));
  return JSON.parse(res.body);
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}

function fmtPct(v) {
  return Math.round(Math.max(0, Math.min(1, Number(v) || 0)) * 100);
}

function paintMasterSlider(pct, muted, hasSound) {
  masterSlider.value = String(pct);
  masterSlider.style.setProperty("--pct", pct + "%");
  masterSlider.classList.toggle("muted", muted);
  masterPct.textContent = String(pct);
  masterPct.classList.toggle("muted", muted);
  masterPct.classList.toggle("peak", !muted && hasSound);
  masterMuteBtn.innerHTML = muted ? SVG_MUTE : SVG_VOL;
  masterMuteBtn.classList.toggle("muted", muted);
  masterMuteBtn.title = muted ? "取消系统静音" : "静音系统声音";
  masterLabel.classList.toggle("muted", muted);
  masterLabel.classList.toggle("active", !muted && hasSound);
  masterDot.classList.toggle("peak", !muted && hasSound);
}

// 绑定一次性的系统主音量事件
masterMuteBtn.onclick = async () => {
  const cur = heldMuted !== null ? heldMuted : !!(state && state.master && state.master.muted);
  const next = !cur;
  heldMuted = next;
  lastMuteSetAt = Date.now();
  const pct = Number(masterSlider.value);
  const hasSound = !!(state && state.master && state.master.peak > PEAK_THRESHOLD);
  paintMasterSlider(pct, next, hasSound);
  try {
    await apiPost("/mute", { key: "MASTER", muted: next });
  } catch {
    showToast("操作失败，请检查桥接服务");
  }
  pollSoon();
};

masterLabel.onclick = () => {
  apiPost("/open-mixer", {}).catch(() => {});
};

function pushVolume(pct, force) {
  const v = Math.max(0, Math.min(1, pct / 100));
  holdValue = v;
  holdUntil = Date.now() + 1400;
  holdSeq = (state && state.seq) || 0;
  const now = Date.now();
  if (force || now - lastVolPostAt >= 40) {
    lastVolPostAt = now;
    apiPost("/volume", { key: "MASTER", value: v })
      .then((res) => {
        if (res && typeof res.seq === "number") holdSeq = Math.max(holdSeq, res.seq);
      })
      .catch(() => {});
  }
}

masterSlider.addEventListener("pointerdown", () => {
  isDragging = true;
  holdUntil = Date.now() + 5000;
});

masterSlider.addEventListener("input", () => {
  const pct = Number(masterSlider.value);
  const muted = heldMuted !== null ? heldMuted : !!(state && state.master && state.master.muted);
  const hasSound = !!(state && state.master && state.master.peak > PEAK_THRESHOLD);
  paintMasterSlider(pct, muted, hasSound);
  pushVolume(pct, false);
});

let dragFinishTimer = null;
function finishDrag() {
  const pct = Number(masterSlider.value);
  pushVolume(pct, true);
  clearTimeout(dragFinishTimer);
  dragFinishTimer = setTimeout(() => {
    isDragging = false;
  }, 60);
}

masterSlider.addEventListener("change", finishDrag);
masterSlider.addEventListener("pointerup", finishDrag);
masterSlider.addEventListener("pointercancel", finishDrag);
window.addEventListener("pointerup", () => {
  if (isDragging) finishDrag();
});

async function loadAppIcon(exe, pid, imgEl, fallbackEl) {
  const key = (exe || "").toLowerCase();
  if (!key) return;
  if (iconCache.has(key)) {
    const url = iconCache.get(key);
    if (url) {
      imgEl.src = url;
      imgEl.hidden = false;
      fallbackEl.hidden = true;
    }
    return;
  }
  if (iconPending.has(key)) return;
  iconPending.add(key);
  try {
    const q = `/icon?exe=${encodeURIComponent(key)}&pid=${encodeURIComponent(pid || 0)}`;
    const res = await apiGet(q);
    const url = res && res.ok && res.dataUrl ? res.dataUrl : null;
    iconCache.set(key, url);
    if (url) {
      // 更新所有正在等待该图标的节点
      document.querySelectorAll(`img.app-icon[data-exe="${CSS.escape(key)}"]`).forEach((node) => {
        node.src = url;
        node.hidden = false;
        const fb = node.parentElement && node.parentElement.querySelector(".eq-fallback");
        if (fb) fb.hidden = true;
      });
    }
  } catch {
    // 网络暂时失败时下次允许重试
  } finally {
    iconPending.delete(key);
  }
}

function buildIconBox(exe, pid, isPlay) {
  const key = (exe || "").toLowerCase();
  const wrap = el("div", "app-icon-wrap");
  const img = el("img", "app-icon");
  img.dataset.exe = key;
  img.alt = "";
  img.draggable = false;

  const fb = el("span", "eq eq-fallback" + (isPlay ? "" : " muted"));
  fb.append(el("i"), el("i"), el("i"));

  const badge = el("span", "eq-badge" + (isPlay ? "" : " muted"));
  badge.append(el("i"), el("i"), el("i"));

  const cached = iconCache.get(key);
  if (cached) {
    img.src = cached;
    img.hidden = false;
    fb.hidden = true;
  } else {
    img.hidden = true;
    fb.hidden = false;
    loadAppIcon(key, pid, img, fb);
  }

  wrap.append(img, fb, badge);
  return wrap;
}

function buildTabRow(t) {
  const isPlay = t.state === "playing";
  const row = el("div", "live-row " + (isPlay ? "playing" : "muted"));

  const iconBox = buildIconBox(t.exe, t.pid, isPlay);

  const info = el("div", "live-info");
  info.append(el("div", "live-title", t.title));
  const tags = [t.browser];
  if (t.winCount > 1) tags.push("窗" + t.winIndex);
  if (t.isMinimized) tags.push("最小化");
  tags.push(isPlay ? "正在播放" : "已静音");
  info.append(el("div", "live-meta", tags.join(" · ")));

  row.title = `${t.browser} · ${isPlay ? "正在播放" : "已静音"}\n${t.title}\n点击一键直达该网页标签`;
  row.onclick = async () => {
    const res = await apiPost("/tab/jump", { token: t.token }).catch(() => null);
    if (res && res.ok) showToast("已跳转到该网页标签");
    else showToast((res && res.msg) || "未能切换到该标签页");
    pollSoon();
  };

  const actions = el("div", "live-actions");

  if (t.hasMuteBtn) {
    const mBtn = el("button", "mini-btn");
    mBtn.innerHTML = isPlay ? SVG_MUTE : SVG_VOL;
    mBtn.title = isPlay ? "静音此标签页" : "取消此标签静音";
    mBtn.onclick = async (e) => {
      e.stopPropagation();
      const res = await apiPost("/tab/mute", { token: t.token }).catch(() => null);
      if (res && !res.ok && res.msg) showToast(res.msg);
      pollSoon();
    };
    actions.append(mBtn);
  }

  const jBtn = el("button", "mini-btn jump");
  jBtn.innerHTML = SVG_JUMP;
  jBtn.title = "一键直达此网页标签";
  jBtn.onclick = (e) => {
    e.stopPropagation();
    row.click();
  };
  actions.append(jBtn);

  const cBtn = el("button", "mini-btn close");
  cBtn.innerHTML = SVG_CLOSE;
  cBtn.title = "直达并安全关闭此标签页 (Ctrl+W)";
  cBtn.onclick = async (e) => {
    e.stopPropagation();
    const res = await apiPost("/tab/close", { token: t.token }).catch(() => null);
    showToast((res && res.msg) || (res && res.ok ? "已关闭该标签页" : "关闭失败"));
    pollSoon();
  };
  actions.append(cBtn);

  row.append(iconBox, info, actions);
  return row;
}

function buildAppLiveRow(a) {
  const row = el("div", "live-row playing");

  const iconBox = buildIconBox(a.exe, a.pid, true);

  const info = el("div", "live-info");
  info.append(el("div", "live-title", a.name));
  const tags = ["应用正在发声"];
  if (a.windowTitle) tags.push(a.windowTitle);
  info.append(el("div", "live-meta", tags.join(" · ")));

  row.title = `${a.name}${a.windowTitle ? "\n" + a.windowTitle : ""}${a.hwnd ? "\n点击切换到该应用窗口" : ""}`;
  row.onclick = async () => {
    if (a.hwnd) {
      await apiPost("/focus", { hwnd: a.hwnd }).catch(() => {});
    } else {
      showToast("该应用当前没有可切换的主窗口");
    }
  };

  if (a.hwnd) {
    const actions = el("div", "live-actions");
    const jBtn = el("button", "mini-btn jump");
    jBtn.innerHTML = SVG_JUMP;
    jBtn.title = "切换到该应用窗口";
    jBtn.onclick = (e) => {
      e.stopPropagation();
      row.click();
    };
    actions.append(jBtn);
    row.append(iconBox, info, actions);
  } else {
    row.append(iconBox, info);
  }
  return row;
}

function render() {
  if (!online || !state) {
    $("statusDot").className = "status-dot offline";
    $("statusText").textContent = "未连接桥接";
    $("scanMeta").textContent = "";
    masterRow.hidden = true;
    masterOffline.hidden = false;
    $("liveCountBadge").textContent = "离线";
    $("liveCountBadge").classList.remove("live");
    $("liveList").replaceChildren();
    lastLiveSig = "";
    return;
  }

  masterRow.hidden = false;
  masterOffline.hidden = true;

  const tabs = state.tabs || [];
  const apps = state.apps || [];
  const playingTabs = tabs.filter((t) => t.state === "playing");
  const playingApps = apps.filter(
    (a) => !a.isBrowser && !a.isSystem && !a.muted && a.peak > PEAK_THRESHOLD
  );
  const activeTotal = playingTabs.length + playingApps.length;

  // 系统主音量（只读输出设备音量，严格受防回跳保护）
  if (state.master) {
    const now = Date.now();
    const serverVol = Number(state.master.volume) || 0;
    const serverMuted = !!state.master.muted;
    const serverSeq = Number(state.seq) || 0;
    const hasSound = !serverMuted && (state.master.peak > PEAK_THRESHOLD || activeTotal > 0);

    if (heldMuted !== null) {
      if (serverMuted === heldMuted || now - lastMuteSetAt > 1500) heldMuted = null;
    }
    const displayMuted = heldMuted !== null ? heldMuted : serverMuted;

    if (!isDragging) {
      if (holdValue !== null) {
        const synced = serverSeq >= holdSeq && Math.abs(serverVol - holdValue) <= 0.015;
        if (synced || now > holdUntil) {
          holdValue = null;
          paintMasterSlider(fmtPct(serverVol), displayMuted, hasSound);
        } else {
          paintMasterSlider(fmtPct(holdValue), displayMuted, hasSound);
        }
      } else {
        paintMasterSlider(fmtPct(serverVol), displayMuted, hasSound);
      }
    }
  }

  $("statusDot").className = "status-dot " + (activeTotal > 0 ? "playing" : "idle");
  $("statusText").textContent = activeTotal > 0 ? `${activeTotal} 处发声` : "当前安静";
  $("scanMeta").textContent =
    state.scannedWins > 0 ? `${state.scannedWins}窗·${state.totalTabs}页` : "";

  const liveBadge = $("liveCountBadge");
  liveBadge.textContent = activeTotal > 0 ? `${activeTotal} 播放中` : "0 播放中";
  liveBadge.classList.toggle("live", activeTotal > 0);

  // 仅当列表内容真正变化时才重绘 DOM，避免动画条和悬停状态闪烁
  const sig = JSON.stringify({
    t: tabs.map((t) => [t.token, t.title, t.state, t.isMinimized, t.winIndex, t.hasMuteBtn]),
    a: playingApps.map((a) => [a.key, a.name, a.hwnd, a.windowTitle]),
    w: state.scannedWins,
    n: state.totalTabs,
  });
  if (sig === lastLiveSig) return;
  lastLiveSig = sig;

  const liveList = $("liveList");
  const nodes = [
    ...tabs.map(buildTabRow),
    ...playingApps.map(buildAppLiveRow),
  ];
  if (nodes.length > 0) {
    liveList.replaceChildren(...nodes);
  } else {
    const empty = el("div", "empty-row");
    empty.append(
      el("span", "", "暂无正在播放的音频"),
      el("span", "", state.scannedWins > 0 ? `已扫 ${state.scannedWins} 窗 · ${state.totalTabs} 标签` : "未检测到浏览器")
    );
    liveList.replaceChildren(empty);
  }
}

let polling = false;
let nextPoll = null;
let lastSeenSeq = -1;

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const data = await apiGet("/state");
    if (typeof data.seq === "number" && data.seq < lastSeenSeq) {
      // 丢弃乱序的旧响应
      return;
    }
    if (typeof data.seq === "number") lastSeenSeq = data.seq;
    state = data;
    online = true;
  } catch {
    online = false;
  } finally {
    polling = false;
    render();
  }
}

function pollSoon() {
  clearTimeout(nextPoll);
  nextPoll = setTimeout(() => {
    poll();
    loop();
  }, 150);
}

function loop() {
  clearTimeout(nextPoll);
  nextPoll = setTimeout(async () => {
    await poll();
    loop();
  }, online ? 450 : 1500);
}

$("refreshBtn").onclick = async () => {
  const btn = $("refreshBtn");
  btn.classList.remove("spin");
  void btn.offsetWidth;
  btn.classList.add("spin");
  await apiPost("/refresh", {}).catch(() => {});
  pollSoon();
};

$("openMixerBtn").onclick = () => {
  apiPost("/open-mixer", {}).catch(() => {});
};

paintMasterSlider(0, false, false);
pf.on("theme", applyTheme);
applyTheme(pf.theme);
poll().then(loop);
