// PecoFence 音频总控 v3.10.0 — 原生轻量层 (Direct2D / QuickJS，约 100 KB 内存，零 WebView2)
// 特性：
//   - 与图标组展开面板同款纯白底，原生标题栏与内容无缝一体
//   - 真实应用图标右下角带无缝挖空动态 3 柱音频波形角标（播放中翠绿 / 已静音灰色静止）
//   - 浏览器标签上方大标题显示网站小图标 + 网站名，下方显示网页标题
//   - 右侧简洁操作：静音/取消静音 + 最右端直达按钮
//   - 系统主音量滑块（Windows 11 质感圆柄 + 防回跳锁定）与一键静音

"use strict";

const BRIDGE = "http://127.0.0.1:18766";
const PEAK_THRESHOLD = 0.005;

// Segoe Fluent Icons / MDL2 字形
const ICON_VOL = "\uE994";
const ICON_MUTE = "\uE74F";
const ICON_REFRESH = "\uE72C";
const ICON_JUMP = "\uE8A7";
const ICON_MIXER = "\uE9E9";
const ICON_MOON = "\uE708";
const ICON_SUN = "\uE706";
const ICON_DOT = "\u25CF";

// 卡片主题：纯白 ("white") ↔ 不透明雾感灰 ("mist")，通过 pf.show({ surface }) 原子切换并持久化
let cardTheme = (pf.fence && pf.fence.surface === "mistGray") ? "mist" : "white";

function currentSurface() {
  return cardTheme === "mist" ? "mistGray" : "pureWhite";
}

function muteIconFile() {
  return "ui_muted.png";
}

let state = null;
let online = false;
let lastSeenSeq = -1;
let polling = false;
let theme = pf.theme || "light";

// 主音量滑块防回跳保护
let holdVol = null;
let holdVolUntil = 0;
let holdSeq = 0;
let holdMuted = null;
let holdMutedUntil = 0;
let lastVolPostAt = 0;

// 真实应用图标与网站 favicon 本地缓存，动态波形角标由原生 Direct2D 实时动画绘制
const iconFiles = {};
const iconBusy = {};
const siteIconFiles = {};
const siteIconBusy = {};

// 操作反馈短提示
let toast = "";
let toastUntil = 0;
let lastRenderSig = "";

function buildRenderSig(data, isOnline) {
  if (!isOnline || !data) return "offline:" + cardTheme;
  const tabs = (data.tabs || []).map((t) => `${t.token}|${t.state}|${t.title}|${t.siteName || ""}|${t.siteDomain || ""}|${t.hasMuteBtn ? 1 : 0}`).join(";");
  const apps = (data.apps || [])
    .filter((a) => !a.isBrowser && !a.isSystem && (((!a.muted || a.masterMuted) && a.peak > PEAK_THRESHOLD) || a.pinnedMuted))
    .map((a) => `${a.key}|${a.muted ? 1 : 0}|${a.masterMuted ? 1 : 0}|${a.pinnedMuted ? 1 : 0}|${a.windowTitle || ""}`)
    .join(";");
  const m = data.master
    ? `${Math.round(clamp01(data.master.volume) * 100)}|${data.master.muted ? 1 : 0}|${data.master.peak > PEAK_THRESHOLD ? 1 : 0}|${holdMuted === null ? "" : (holdMuted ? 1 : 0)}`
    : "";
  const t = toast && Date.now() < toastUntil ? toast : "";
  return `${cardTheme}#${m}#${tabs}#${apps}#${t}`;
}

function palette() {
  if (cardTheme === "white") {
    return {
      fg: "#0f172a",
      sub: "#475569",
      dim: "#64748b",
      accent: "#005fb8",
      green: "#15803d",
      red: "#c42b1c",
    };
  }
  return {
    fg: "#f1f5f9",
    sub: "#cbd5e1",
    dim: "#9aa5b4",
    accent: "#5ec8ff",
    green: "#4ade80",
    red: "#ff808e",
  };
}

function showToast(msg) {
  toast = msg || "";
  toastUntil = Date.now() + 2000;
  render();
}

function safeIconName(exe) {
  const clean = String(exe || "")
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!clean) return "";
  return ("ic_" + clean).slice(0, 56) + ".png";
}

function safeSiteIconName(site) {
  let h = 0;
  const s = String(site || "").toLowerCase();
  for (let i = 0; i < s.length; i++) {
    h = ((h << 5) - h + s.charCodeAt(i)) | 0;
  }
  return "fav_" + (h >>> 0).toString(16) + ".png";
}

function ensureSiteIcon(site, domain, url, exe) {
  const dom = String(domain || "").trim().toLowerCase();
  const s = String(site || "").trim().toLowerCase();
  const key = dom || s;
  if (!key || (!dom && (s === "chrome" || s === "edge" || s === "firefox"))) return null;
  if (Object.prototype.hasOwnProperty.call(siteIconFiles, key)) return siteIconFiles[key];
  if (siteIconBusy[key]) return null;
  const file = safeSiteIconName(key);
  siteIconBusy[key] = true;
  let qs = `site=${encodeURIComponent(site || "")}`;
  if (dom) qs += `&domain=${encodeURIComponent(dom)}`;
  if (url) qs += `&url=${encodeURIComponent(url)}`;
  if (exe) qs += `&exe=${encodeURIComponent(exe)}`;
  const reqUrl = `${BRIDGE}/site-icon.png?${qs}`;
  pf.http
    .save(reqUrl, file)
    .then(() => {
      siteIconFiles[key] = file;
      delete siteIconBusy[key];
      render();
    })
    .catch(() => {
      siteIconFiles[key] = null;
      delete siteIconBusy[key];
    });
  return null;
}

function ensureAppIcon(exe, pid) {
  const key = String(exe || "").toLowerCase();
  if (!key || key === "system") return null;
  if (Object.prototype.hasOwnProperty.call(iconFiles, key)) return iconFiles[key];
  if (iconBusy[key]) return null;
  const file = safeIconName(key);
  if (!file) return null;
  iconBusy[key] = true;
  const url = `${BRIDGE}/icon.png?exe=${encodeURIComponent(key)}&pid=${encodeURIComponent(pid || 0)}`;
  pf.http
    .save(url, file)
    .then(() => {
      iconFiles[key] = file;
      delete iconBusy[key];
      render();
    })
    .catch(() => {
      iconFiles[key] = null;
      delete iconBusy[key];
    });
  return null;
}

function apiGet(path) {
  return pf.http.get(BRIDGE + path).then((res) => {
    if (!res || res.status !== 200) throw new Error("http " + (res ? res.status : 0));
    return JSON.parse(res.body);
  });
}

function apiPost(path, payload) {
  return pf.http
    .post(BRIDGE + path, {
      body: JSON.stringify(payload || {}),
      headers: { "Content-Type": "application/json" },
    })
    .then((res) => {
      if (!res || res.status !== 200) throw new Error("http " + (res ? res.status : 0));
      return JSON.parse(res.body);
    });
}

function clamp01(v) {
  v = Number(v);
  if (!isFinite(v)) return 0;
  return Math.max(0, Math.min(1, v));
}

// 智能拆分浏览器标签标题 -> { site: 上方大标题(网站名), page: 下方副标题(网页标题) }
// 同时支持后缀、前缀、中间段与包含关键词匹配，避免显示 "Chrome" / "Edge"
const SITE_RULES = [
  { name: "哔哩哔哩", keys: ["哔哩哔哩", "bilibili", "b站"], kw: /(?:哔哩哔哩[_·\-\s]*bilibili|bilibili[_·\-\s]*哔哩哔哩|哔哩哔哩|bilibili)/i },
  { name: "QQ音乐", keys: ["qq音乐", "y.qq.com"], kw: /qq音乐|y\.qq\.com/i },
  { name: "网易云音乐", keys: ["网易云音乐", "music.163"], kw: /网易云音乐|music\.163\.com/i },
  { name: "汽水音乐", keys: ["汽水音乐"], kw: /汽水音乐/i },
  { name: "酷狗音乐", keys: ["酷狗音乐", "酷狗"], kw: /酷狗音乐|酷狗/i },
  { name: "酷我音乐", keys: ["酷我音乐", "酷我"], kw: /酷我音乐|酷我/i },
  { name: "咪咕音乐", keys: ["咪咕音乐"], kw: /咪咕音乐/i },
  { name: "千千音乐", keys: ["千千音乐"], kw: /千千音乐/i },
  { name: "喜马拉雅", keys: ["喜马拉雅"], kw: /喜马拉雅/i },
  { name: "蜻蜓FM", keys: ["蜻蜓fm"], kw: /蜻蜓fm/i },
  { name: "荔枝FM", keys: ["荔枝fm"], kw: /荔枝fm/i },
  { name: "猫耳FM", keys: ["猫耳fm", "missevan"], kw: /猫耳fm|missevan/i },
  { name: "小宇宙", keys: ["小宇宙"], kw: /小宇宙/i },
  { name: "YouTube Music", keys: ["youtube music"], kw: /youtube\s*music/i },
  { name: "YouTube", keys: ["youtube"], kw: /\byoutube\b/i },
  { name: "Spotify", keys: ["spotify"], kw: /\bspotify\b/i },
  { name: "Apple Music", keys: ["apple music"], kw: /apple\s*music/i },
  { name: "SoundCloud", keys: ["soundcloud"], kw: /\bsoundcloud\b/i },
  { name: "Suno", keys: ["suno"], kw: /\bsuno\b/i },
  { name: "Udio", keys: ["udio"], kw: /\budio\b/i },
  { name: "TikTok", keys: ["tiktok"], kw: /\btiktok\b/i },
  { name: "抖音", keys: ["抖音", "douyin"], kw: /抖音|douyin/i },
  { name: "快手", keys: ["快手", "kuaishou"], kw: /快手|kuaishou/i },
  { name: "西瓜视频", keys: ["西瓜视频"], kw: /西瓜视频/i },
  { name: "腾讯视频", keys: ["腾讯视频"], kw: /腾讯视频/i },
  { name: "爱奇艺", keys: ["爱奇艺", "iqiyi"], kw: /爱奇艺|iqiyi/i },
  { name: "优酷", keys: ["优酷", "youku"], kw: /优酷|youku/i },
  { name: "芒果TV", keys: ["芒果tv", "mgtv"], kw: /芒果tv|mgtv/i },
  { name: "搜狐视频", keys: ["搜狐视频"], kw: /搜狐视频/i },
  { name: "央视网", keys: ["央视网", "cctv"], kw: /央视网/i },
  { name: "斗鱼", keys: ["斗鱼", "douyu"], kw: /斗鱼|douyu/i },
  { name: "虎牙", keys: ["虎牙", "huya"], kw: /虎牙|huya/i },
  { name: "AcFun", keys: ["acfun", "a站"], kw: /\bacfun\b/i },
  { name: "Netflix", keys: ["netflix"], kw: /\bnetflix\b/i },
  { name: "Disney+", keys: ["disney+"], kw: /disney\+/i },
  { name: "Prime Video", keys: ["prime video"], kw: /prime\s*video/i },
  { name: "Twitch", keys: ["twitch"], kw: /\btwitch\b/i },
  { name: "Niconico", keys: ["niconico", "ニコニコ"], kw: /niconico|ニコニコ/i },
  { name: "Vimeo", keys: ["vimeo"], kw: /\bvimeo\b/i },
  { name: "Dailymotion", keys: ["dailymotion"], kw: /\bdailymotion\b/i },
  { name: "知乎", keys: ["知乎"], kw: /知乎/i },
  { name: "小红书", keys: ["小红书"], kw: /小红书/i },
  { name: "微博", keys: ["微博", "weibo"], kw: /微博|weibo/i },
  { name: "豆瓣", keys: ["豆瓣"], kw: /豆瓣/i },
  { name: "百度贴吧", keys: ["百度贴吧", "贴吧"], kw: /百度贴吧/i },
  { name: "Discord", keys: ["discord"], kw: /\bdiscord\b/i },
  { name: "Telegram", keys: ["telegram"], kw: /\btelegram\b/i },
  { name: "Reddit", keys: ["reddit"], kw: /\breddit\b/i },
  { name: "X", keys: ["twitter"], kw: /(?:^|[\s\-—–|_·])(?:x|twitter)(?:$|[\s\-—–|_·])/i },
  { name: "ChatGPT", keys: ["chatgpt"], kw: /\bchatgpt\b/i },
  { name: "Gemini", keys: ["gemini"], kw: /\bgemini\b/i },
  { name: "Claude", keys: ["claude"], kw: /\bclaude\b/i },
  { name: "Kimi", keys: ["kimi"], kw: /\bkimi\b/i },
  { name: "百度网盘", keys: ["百度网盘"], kw: /百度网盘/i },
  { name: "阿里云盘", keys: ["阿里云盘"], kw: /阿里云盘/i },
  { name: "夸克网盘", keys: ["夸克网盘"], kw: /夸克网盘/i },
  { name: "微云", keys: ["腾讯微云"], kw: /腾讯微云/i },
  { name: "Steam", keys: ["steam"], kw: /\bsteam\b/i },
  { name: "小黑盒", keys: ["小黑盒"], kw: /小黑盒/i },
  { name: "TapTap", keys: ["taptap"], kw: /\btaptap\b/i },
];

function stripEdgeSeparators(s) {
  return String(s || "")
    .replace(/^[\s\-—–|_｜:：·,，]+/, "")
    .replace(/[\s\-—–|_｜:：·,，]+$/, "")
    .trim();
}

function splitSiteAndTitle(rawTitle, browser) {
  const full = String(rawTitle || "").trim();
  if (!full) return { site: browser || "浏览器", page: "(无标题)" };

  // 1. 优先用已知站点规则做后缀 / 前缀 / 片段精确匹配
  for (let i = 0; i < SITE_RULES.length; i++) {
    const rule = SITE_RULES[i];
    if (!rule.kw.test(full)) continue;
    const parts = full.split(/\s*(?:[-—–|_｜]+)\s*/).map((s) => s.trim()).filter(Boolean);
    // 找出不是站点名本身的片段作为副标题
    const kept = [];
    for (let j = 0; j < parts.length; j++) {
      const seg = parts[j];
      const segLow = seg.toLowerCase();
      const isSiteSeg =
        rule.keys.some((k) => segLow === k || segLow === k + "_bilibili" || segLow === "bilibili_" + k) ||
        (rule.kw.test(seg) && seg.length <= 20 && stripEdgeSeparators(seg.replace(rule.kw, "")).length === 0);
      if (isSiteSeg) continue;
      // 过滤 QQ音乐 等站点的冗余宣传语段（当已有歌名/页面标题时）
      if (rule.name === "QQ音乐" && /^千万正版音乐/.test(seg) && parts.length > 2) continue;
      if (rule.kw.test(seg) && parts.length >= 2) {
        const rest = stripEdgeSeparators(seg.replace(rule.kw, ""));
        if (rest && !/^千万正版音乐/.test(rest)) kept.push(rest);
        continue;
      }
      kept.push(seg);
    }
    if (kept.length > 0) {
      return { site: rule.name, page: kept.join(" - ") };
    }
    // 整个标题就是站点名，尝试移除站点词后看是否还有描述
    const cleaned = stripEdgeSeparators(full.replace(rule.kw, ""));
    return { site: rule.name, page: cleaned || full };
  }

  // 2. 通用分隔符兜底：支持 "标题 - 网站名" / "标题 | 网站名" / "网站名 - 标题"
  const mTail = full.match(/^(.+?)(?:\s+[-—–|｜]\s+|_)([^_\-—–|｜]{2,18})$/);
  if (mTail && mTail[1].trim().length >= 3) {
    return { site: mTail[2].trim(), page: mTail[1].trim() };
  }
  const mHead = full.match(/^([^\s\-—–|｜_]{2,16})\s*[-—–|｜_]\s*(.{4,})$/);
  if (mHead) {
    return { site: mHead[1].trim(), page: mHead[2].trim() };
  }
  return { site: browser || "浏览器", page: full };
}

function strongDivider(p) {
  const fw = (pf.fence && Number(pf.fence.width)) || 280;
  const lineColor = cardTheme === "white" ? "#b8c4d4" : "#505866";
  return {
    canvas: {
      height: 10,
      draw: [
        {
          rect: [12, 4.5, Math.max(40, fw - 24), 1.5],
          fill: lineColor,
          radius: 0.75,
        },
      ],
    },
  };
}

function themeToggleCell(p) {
  const isWhite = cardTheme === "white";
  return {
    id: "theme:toggle",
    icon: isWhite ? ICON_MOON : ICON_SUN,
    color: p.sub,
    width: 22,
    gap: 0,
    align: "center",
    tip: isWhite ? "切换到雾感灰主题" : "切换到纯白主题",
    hover: { color: p.accent },
  };
}

function render() {
  const p = palette();
  const now = Date.now();
  const rows = [];
  // 无标题栏模式下补充顶部留白，与底部对称
  rows.push({ canvas: { height: 1, draw: [] } });
  const menu = [
    { id: "theme:toggle", title: cardTheme === "white" ? "切换到雾感灰主题" : "切换到纯白主题" },
    { id: "refresh", title: "立即刷新发声列表" },
    { id: "mixer", title: "打开系统音量合成器" },
  ];

  // ---------- 离线态 ----------
  if (!online || !state) {
    rows.push({
      cells: [
        { text: ICON_DOT, color: p.red, width: 12, align: "center" },
        { text: "未连接桥接服务", bold: true, color: p.fg, fill: true },
        {
          id: "refresh",
          icon: ICON_REFRESH,
          color: p.sub,
          width: 24,
          align: "center",
          tip: "重试连接",
        },
      ],
    });
    rows.push({
      text: "等待 127.0.0.1:18766 启动…",
      size: "small",
      color: p.dim,
    });
    rows.push({ separator: true });
    rows.push({
      cells: [
        { text: "", fill: true },
        {
          id: "mixer",
          icon: ICON_MIXER,
          color: p.sub,
          width: 18,
          align: "center",
        },
        {
          id: "mixer",
          text: "系统音量合成器",
          color: p.sub,
          tip: "打开 Windows 音量合成器",
        },
      ],
    });
    pf.show({ caption: "离线", rows, menu, surface: currentSurface() });
    return;
  }

  const serverMuted = !!(state.master && state.master.muted);
  if (holdMuted !== null) {
    if (serverMuted === holdMuted || now > holdMutedUntil) holdMuted = null;
  }
  const displayMuted = holdMuted !== null ? holdMuted : serverMuted;

  const tabs = state.tabs || [];
  const apps = state.apps || [];
  const playingTabs = tabs.filter((t) => t.state === "playing");
  const playingApps = apps.filter(
    (a) =>
      !a.isBrowser &&
      !a.isSystem &&
      (((!a.muted || a.masterMuted) && a.peak > PEAK_THRESHOLD) || a.pinnedMuted)
  );
  const liveAppsCount = playingApps.filter((a) => (!a.muted || a.masterMuted) && a.peak > PEAK_THRESHOLD).length;
  const activeTotal = playingTabs.length + liveAppsCount;
  const hasAnyLive = tabs.length > 0 || playingApps.length > 0;

  if (hasAnyLive) {
  // ---------- 1. 正在播放区标题 ----------
  const headerCells = [
    { text: "正在播放", bold: true, color: p.sub, fill: true },
  ];
  if (toast && now < toastUntil) {
    headerCells.push({ text: toast, color: p.accent, align: "right" });
  } else if (displayMuted) {
    headerCells.push({
      text: "已静音",
      bold: false,
      color: p.dim,
      align: "right",
    });
  } else {
    headerCells.push({
      text: activeTotal > 0 ? `${activeTotal} 播放中` : "0 播放中",
      bold: activeTotal > 0,
      color: activeTotal > 0 ? p.green : p.dim,
      align: "right",
    });
  }
  headerCells.push(themeToggleCell(p));
  rows.push({ cells: headerCells });

  // ---------- 4. 浏览器发声标签 ----------
  let renderedLive = 0;
  for (let i = 0; i < tabs.length; i++) {
    const t = tabs[i];
    const tabOwnPlay = t.state === "playing";
    const isPlay = tabOwnPlay && !displayMuted;
    const iconFile = ensureAppIcon(t.exe, t.pid);
    const parsed = splitSiteAndTitle(t.title, t.browser);
    // 任意小网站自动兜底：若规则未命中或标题未带站名，自动使用桥接层从浏览器历史解析的站点名/域名
    const isFallbackBrowser = parsed.site === t.browser || parsed.site === "Chrome" || parsed.site === "Edge";
    const siteLabel = (isFallbackBrowser && t.siteName) ? t.siteName : parsed.site;
    const pageLabel = parsed.page || t.title;
    const favFile = ensureSiteIcon(siteLabel, t.siteDomain, t.siteUrl, t.exe);
    const statusLabel = !tabOwnPlay ? "已静音" : displayMuted ? "系统已静音" : "正在播放";
    const tipTags = [t.browser];
    if (t.siteDomain) tipTags.push(t.siteDomain);
    if (t.winCount > 1) tipTags.push("窗" + t.winIndex);
    if (t.isMinimized) tipTags.push("最小化");
    tipTags.push(statusLabel);

    const cells = [];
    if (iconFile) {
      cells.push({
        id: "tjump:" + t.token,
        image: iconFile,
        eq: isPlay ? "playing" : "muted",
        width: 38,
        height: 38,
        gap: 12,
        align: "center",
        tip: `${siteLabel} (${tipTags.join(" · ")})\n${pageLabel}\n点击直达此标签页`,
      });
    } else {
      cells.push({
        text: ICON_DOT,
        color: isPlay ? p.green : p.dim,
        width: 38,
        gap: 12,
        align: "center",
      });
    }

    const titleCell = {
      id: "tjump:" + t.token,
      text: siteLabel,
      bold: true,
      color: isPlay ? p.fg : p.sub,
      fill: true,
      gap: 6,
      tip: `${siteLabel} (${tipTags.join(" · ")})\n${pageLabel}\n点击一键直达该网页标签`,
      hover: { color: p.accent },
    };
    if (favFile) {
      titleCell.image = favFile;
    }
    cells.push(titleCell);
    cells.push({
      id: "tjump:" + t.token,
      text: pageLabel,
      color: p.dim,
      under: true,
      tip: `${siteLabel} (${tipTags.join(" · ")})\n${pageLabel}\n点击一键直达该网页标签`,
    });

    if (t.hasMuteBtn) {
      if (isPlay) {
        cells.push({
          id: "tmute:" + t.token,
          icon: ICON_VOL,
          color: p.sub,
          width: 22,
          gap: 6,
          align: "center",
          tip: "静音此标签页",
          hover: { color: p.accent },
        });
      } else {
        cells.push({
          id: "tmute:" + t.token,
          image: muteIconFile(),
          width: 22,
          height: 18,
          gap: 6,
          align: "center",
          tip: tabOwnPlay ? "系统已静音（点击静音此标签页）" : "取消此标签静音",
        });
      }
    }
    cells.push({
      id: "tjump:" + t.token,
      icon: ICON_JUMP,
      color: p.sub,
      width: 22,
      align: "center",
      tip: "一键直达此网页标签",
      hover: { color: p.accent },
    });

    rows.push({ cells });
  }

  // ---------- 5. 正在发声的桌面应用 ----------
  for (let i = 0; i < playingApps.length; i++) {
    const a = playingApps[i];
    const appOwnPlay = !a.muted || !!a.masterMuted;
    const isAppPlay = appOwnPlay && !displayMuted;
    const iconFile = ensureAppIcon(a.exe, a.pid);
    const subtitle = a.windowTitle || (isAppPlay ? "应用正在发声" : displayMuted && appOwnPlay ? "系统已静音" : "已静音");

    const cells = [];
    if (iconFile) {
      cells.push({
        id: a.hwnd ? "focus:" + a.hwnd : "noop",
        image: iconFile,
        eq: isAppPlay ? "playing" : "muted",
        width: 38,
        height: 38,
        gap: 12,
        align: "center",
        tip: a.name,
      });
    } else {
      cells.push({
        text: ICON_DOT,
        color: isAppPlay ? p.green : p.dim,
        width: 38,
        gap: 12,
        align: "center",
      });
    }

    cells.push({
      id: a.hwnd ? "focus:" + a.hwnd : undefined,
      text: a.name,
      bold: true,
      color: isAppPlay ? p.fg : p.sub,
      fill: true,
      gap: 6,
      tip: `${a.name}${a.windowTitle ? "\n" + a.windowTitle : ""}${a.hwnd ? "\n点击切换到该应用窗口" : ""}`,
      hover: a.hwnd ? { color: p.accent } : undefined,
    });
    cells.push({
      id: a.hwnd ? "focus:" + a.hwnd : undefined,
      text: subtitle,
      color: p.dim,
      under: true,
      tip: `${a.name}${a.windowTitle ? "\n" + a.windowTitle : ""}${a.hwnd ? "\n点击切换到该应用窗口" : ""}`,
    });

    if (isAppPlay) {
      cells.push({
        id: "amute:" + a.key,
        icon: ICON_VOL,
        color: p.sub,
        width: 22,
        gap: 6,
        align: "center",
        tip: `静音 ${a.name}`,
        hover: { color: p.accent },
      });
    } else {
      cells.push({
        id: (appOwnPlay ? "amute:" : "aunmute:") + a.key,
        image: muteIconFile(),
        width: 22,
        height: 18,
        gap: 6,
        align: "center",
        tip: appOwnPlay ? `系统已静音（点击静音 ${a.name}）` : `取消静音 ${a.name}`,
      });
    }

    if (a.hwnd) {
      cells.push({
        id: "focus:" + a.hwnd,
        icon: ICON_JUMP,
        color: p.sub,
        width: 22,
        align: "center",
        tip: "切换到该应用窗口",
        hover: { color: p.accent },
      });
    }

    rows.push({ cells });
  }

  rows.push(strongDivider(p));
  }

  // ---------- 2. 空闲态状态栏（仅无音频时显示） ----------
  if (!hasAnyLive) {
    const statusCells = [
      {
        text: ICON_DOT,
        color: p.dim,
        width: 12,
        align: "center",
      },
      {
        text: "当前安静",
        bold: true,
        color: p.fg,
        fill: true,
      },
    ];
    if (toast && now < toastUntil) {
      statusCells.push({ text: toast, color: p.accent, align: "right" });
    }
    statusCells.push(themeToggleCell(p));
    rows.push({ cells: statusCells });
  }

  // ---------- 2. 系统主音量控制（固定） ----------
  if (state.master) {
    const serverVol = clamp01(state.master.volume);
    const serverSeq = Number(state.seq) || 0;

    let displayVol = serverVol;
    if (holdVol !== null) {
      const synced = serverSeq >= holdSeq && Math.abs(serverVol - holdVol) <= 0.015;
      if (synced || now > holdVolUntil) holdVol = null;
      else displayVol = holdVol;
    }

    const pct = Math.round(displayVol * 100);
    const hasSound =
      !displayMuted && (state.master.peak > PEAK_THRESHOLD || activeTotal > 0);

    rows.push({
      cells: [
        displayMuted
          ? {
              id: "master:mute",
              image: muteIconFile(),
              width: 24,
              height: 18,
              align: "center",
              tip: "取消系统静音",
            }
          : {
              id: "master:mute",
              icon: ICON_VOL,
              color: p.sub,
              width: 24,
              align: "center",
              tip: "静音系统声音",
            },
        {
          id: "mixer",
          text: "系统声音",
          bold: true,
          color: displayMuted ? p.dim : hasSound ? p.green : p.fg,
          width: 58,
          tip: "点击打开 Windows 音量合成器",
          hover: { color: p.accent },
        },
        {
          id: "master:vol",
          slider: displayVol,
          color: displayMuted ? p.dim : undefined,
          tip: displayMuted
            ? `系统已静音 (${pct}%)，拖动调节音量`
            : `拖动调节系统声音 (${pct}%)`,
        },
        {
          text: String(pct),
          bold: !displayMuted && hasSound,
          color: displayMuted ? p.dim : hasSound ? p.green : p.sub,
          width: 26,
          align: "right",
        },
      ],
    });
  }

  const caption = displayMuted ? "已静音" : activeTotal > 0 ? `${activeTotal} 处发声` : "安静";
  pf.show({ caption, rows, menu, surface: currentSurface() });
}

function poll() {
  if (polling) return;
  polling = true;
  apiGet("/state")
    .then((data) => {
      if (typeof data.seq === "number") {
        // 桥接服务重启后 seq 会从 0 重新计数；离线重连或 seq 大幅回退时重置基线
        if (!online || lastSeenSeq - data.seq > 50) {
          lastSeenSeq = data.seq;
        } else if (data.seq < lastSeenSeq) {
          return;
        } else {
          lastSeenSeq = data.seq;
        }
      }
      state = data;
      online = true;
    })
    .catch(() => {
      online = false;
    })
    .then(() => {
      polling = false;
      const sig = buildRenderSig(state, online);
      if (sig !== lastRenderSig) {
        lastRenderSig = sig;
        render();
      }
    });
}

function pushMasterVol(val, force) {
  const v = clamp01(val);
  holdVol = v;
  holdVolUntil = Date.now() + 1400;
  holdSeq = (state && state.seq) || 0;
  const now = Date.now();
  if (!force && now - lastVolPostAt < 45) {
    render();
    return;
  }
  lastVolPostAt = now;
  render();
  apiPost("/volume", { key: "MASTER", value: v })
    .then((res) => {
      if (res && typeof res.seq === "number") holdSeq = Math.max(holdSeq, res.seq);
    })
    .catch(() => showToast("调节失败"));
}

function handleAction(id) {
  if (!id || id === "noop") return;
  if (id === "theme:toggle") {
    cardTheme = cardTheme === "white" ? "mist" : "white";
    lastRenderSig = "";
    render();
    return;
  }
  if (id === "refresh") {
    apiPost("/refresh", {})
      .then(() => poll())
      .catch(() => poll());
    return;
  }
  if (id === "mixer") {
    apiPost("/open-mixer", {}).catch(() => showToast("无法打开音量合成器"));
    return;
  }
  if (id === "master:mute") {
    const cur = holdMuted !== null ? holdMuted : !!(state && state.master && state.master.muted);
    const next = !cur;
    holdMuted = next;
    holdMutedUntil = Date.now() + 1600;
    lastRenderSig = "";
    render();
    apiPost("/mute", { key: "MASTER", muted: next })
      .then((res) => {
        if (res && !res.ok) {
          holdMuted = null;
          lastRenderSig = "";
          showToast("静音失败");
        }
        poll();
      })
      .catch(() => {
        holdMuted = null;
        lastRenderSig = "";
        showToast("操作失败");
      });
    return;
  }
  if (id.indexOf("tjump:") === 0) {
    const token = id.slice(6);
    apiPost("/tab/jump", { token })
      .then((res) => {
        showToast(res && res.ok ? "已跳转" : "切换失败");
        poll();
      })
      .catch(() => showToast("切换失败"));
    return;
  }
  if (id.indexOf("tmute:") === 0) {
    const token = id.slice(6);
    apiPost("/tab/mute", { token })
      .then((res) => {
        if (res && res.msg) showToast(res.msg);
        poll();
      })
      .catch(() => showToast("静音失败"));
    return;
  }
  if (id.indexOf("amute:") === 0 || id.indexOf("aunmute:") === 0) {
    const mute = id.indexOf("amute:") === 0;
    const key = id.slice(mute ? 6 : 8);
    apiPost("/mute", { key, muted: mute })
      .then((res) => {
        showToast(res && res.ok ? (mute ? "已静音" : "已取消静音") : "操作失败");
        poll();
      })
      .catch(() => showToast("操作失败"));
    return;
  }
  if (id.indexOf("focus:") === 0) {
    const hwnd = Number(id.slice(6)) || 0;
    if (hwnd) {
      apiPost("/focus", { hwnd }).catch(() => showToast("切换窗口失败"));
    }
  }
}

pf.on("click", (e) => handleAction(e && e.id));
pf.on("command", (e) => handleAction(e && e.id));
pf.on("change", (e) => {
  if (!e) return;
  if (e.id === "master:vol") {
    pushMasterVol(e.value, true);
  }
});
pf.on("theme", (t) => {
  theme = t || "light";
  render();
});
pf.on("show", () => poll());

render();
poll();
pf.every(0.25, () => {
  if (toast && Date.now() >= toastUntil) {
    toast = "";
    lastRenderSig = "";
  }
  poll();
});
