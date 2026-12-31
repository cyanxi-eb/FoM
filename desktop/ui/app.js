"use strict";
const $ = (q) => document.querySelector(q),
  esc = (x) =>
    String(x ?? "").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    );
const EXTRA_ICONS = {
  "minimize-2":
    '<polyline points="4 14 10 14 10 20" /><polyline points="20 10 14 10 14 4" /><line x1="14" x2="21" y1="10" y2="3" /><line x1="3" x2="10" y1="21" y2="14" />',
  clock:
    '<circle cx="12" cy="12" r="10" /><polyline points="12 6 12 12 16 14" />',
  lightbulb:
    '<path d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5" /><path d="M9 18h6" /><path d="M10 22h4" />',
  bug: '<path d="m8 2 1.88 1.88" /><path d="M14.12 3.88 16 2" /><path d="M9 7.13v-1a3.003 3.003 0 1 1 6 0v1" /><path d="M12 20c-3.3 0-6-2.7-6-6v-3a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v3c0 3.3-2.7 6-6 6" /><path d="M12 20v-9" /><path d="M6.53 9C4.6 8.8 3 7.1 3 5" /><path d="M6 13H2" /><path d="M3 21c0-2.1 1.7-3.9 3.8-4" /><path d="M20.97 5c0 2.1-1.6 3.8-3.5 4" /><path d="M22 13h-4" /><path d="M17.2 17c2.1.1 3.8 1.9 3.8 4" />',
  "git-branch":
    '<line x1="6" x2="6" y1="3" y2="15" /><circle cx="18" cy="6" r="3" /><circle cx="6" cy="18" r="3" /><path d="M18 9a9 9 0 0 1-9 9" />',
  languages:
    '<path d="m5 8 6 6" /><path d="m4 14 6-6 2-3" /><path d="M2 5h12" /><path d="M7 2h1" /><path d="m22 22-5-10-5 10" /><path d="M14 18h6" />',
  "file-diff":
    '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" /><path d="M9 10h6" /><path d="M12 13V7" /><path d="M9 17h6" />',
  "arrow-up-right":
    '<path d="M7 7h10v10" /><path d="M7 17 17 7" />',
};
const ico = (k, n = 17) =>
  `<svg width="${n}" height="${n}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${Object.hasOwn(ICONS, k) ? ICONS[k] : Object.hasOwn(EXTRA_ICONS, k) ? EXTRA_ICONS[k] : ICONS.box}</svg>`;
const logo = `<svg class="logo" width="27" height="27" viewBox="0 0 32 32" fill="currentColor"><path d="M1 24 12 5H31L27 12H16L9 24Z"/><path opacity=".72" d="M12 24 17.5 15H24L18 25 10 30Z"/></svg>`;
const btn = (a, i, t = "", c = "icon", tip = "", v = "") =>
  `<button data-act="${a}" data-v="${esc(v)}" class="${c}" title="${esc(tip || t)}" aria-label="${esc(tip || t || a)}">${i ? ico(i) : ""}${t ? `<span class="cut">${esc(t)}</span>` : ""}</button>`;
const toggle = (a, on, v = "") =>
  btn(a, "", "", "toggle " + (on ? "on" : ""), on ? "停用" : "启用", v);
const models = {
  native: "FoM 原生 · 跟随 Magpie",
  magpie: "Freehand · 跟随 Magpie",
  "gs-ds/deepseek-flash": "DeepSeek Flash",
  "gs-ds/deepseek-v4-pro": "DeepSeek V4 Pro",
  freehand: "Freehand 默认",
  dsh: "dsh 默认",
};
const isNativeModel = (m) => m === "native" || String(m || "").startsWith("native:");
const fmtCtx = (n) => {
  if (!n || n <= 0) return "";
  if (n >= 1000000) return Math.round((n / 1000000) * 10) / 10 + "M";
  if (n >= 1000) return Math.round(n / 1000) + "K";
  return String(n);
};
const fmtUsd = (n) => (n == null || Number.isNaN(Number(n)) ? "—" : "$" + Number(n).toFixed(4));
const modelBadges = (meta) => {
  if (!meta) return "";
  const tags = [];
  if (meta.is_group) tags.push('<span class="mtag reason">路由组</span>');
  if (meta.local) tags.push('<span class="mtag local">本地</span>');
  if (meta.image) tags.push('<span class="mtag vision">视觉</span>');
  if (meta.reasoning) tags.push('<span class="mtag reason">推理</span>');
  const cw = fmtCtx(meta.context_window);
  if (cw) tags.push(`<span class="mtag ctx">${esc(cw)}</span>`);
  return tags.join("");
};
const modes = {
  "": "跟随工作区",
  minimal: "极简",
  engineering: "工程",
  data: "数据",
  aesthetic: "审美",
};
const defaults = {
  layout: {},
  disabled: [],
  order: [],
  profile: "",
  model: "native",
  idle: 300,
  retries: 1,
  context: true,
};
let files = [],
  uploads = 0,
  gateway = { models: [] },
  modelMeta = {},
  pendingApprovals = [],
  walCursor = 0,
  staging = Promise.resolve();
let S,
  P,
  active = null,
  view = "",
  busy = false,
  live = "",
  progress = "",
  draft = "",
  search = "",
  saving = Promise.resolve(),
  timer,
  modalTab = "extensions",
  popTarget,
  scrollToEnd = true;
let selfmodMode = false,
  forgeData = null,
  selfmodTimer = null,
  selfmodTicking = false,
  selfmodPrompts = new Set(),
  selfmodDismissed = new Set(),
  selfmodRefreshed = new Set(),
  evidenceCache = new Map();
let spineUsageWin = "30d",
  spineNewGateToken = null,
  spineRedactSample =
    "Authorization: Bearer sk-demoSecretKey1234567890 · alice@example.com · C:\\Users\\alice\\notes.md",
  spineRedactResult = null,
  spineRouteDetail = null,
  spineSessionQuery = "",
  spineSessionAgent = "",
  spineSessionView = null,
  spineProbeNotes = {};
const FALLBACK_SLASH_COMMANDS = [
  { name: "btw", icon: "message-square-plus", description: "提出快速问题，而不打扰主对话。", source: "builtin" },
  { name: "goal", icon: "timer", description: "持续运行，直到指定的目标完全完成。", source: "builtin" },
  { name: "compact", icon: "minimize-2", description: "立即压缩当前对话（总结历史记录以释放上下文窗口）。", source: "builtin" },
  { name: "schedule", icon: "clock", description: "按周期计划或作为一次性定时器运行指令。", source: "builtin" },
  { name: "browser", icon: "globe", description: "调用浏览器代理执行网页任务。", source: "builtin" },
  { name: "plan", icon: "list-todo", description: "在执行任务前仔细制定计划。", source: "builtin" },
  { name: "grill-me", icon: "messages-square", description: "通过访谈与我对齐方案。", source: "builtin" },
  { name: "teamwork", icon: "network", description: "调用智能体团队自主应对大型项目。", source: "builtin" },
  { name: "learn", icon: "lightbulb", description: "反思近期成功的解决经验或用户的纠正提示，将其总结为可复用的技能或规则。", source: "builtin" },
  { name: "boost", icon: "zap", description: "调用 Boost 多智能体编排器以应对复杂任务。", source: "builtin" },
  { name: "migrate-agent-settings", icon: "code-xml", description: "将用户在其他编程助手中的 MCP 服务器、技能、斜杠命令、子智能体和指令迁移为独立 FoM 插件。", source: "builtin" },
  { name: "migrate-workflows", icon: "code-xml", description: "在全局和工作区配置中自动将旧版工作流（Workflows）迁移为现代技能（Skills）并安全归档。", source: "builtin" },
  { name: "plugin", icon: "code-xml", description: "管理和创建插件——将技能、智能体、规则、MCP 服务器和钩子打包为带命名空间的独立单元。", source: "builtin" },
  { name: "run-workflow", icon: "code-xml", description: "使用动态工作流脚本：通过 agent、parallel、pipeline 与 phase 编排多智能体并行与流水线。", source: "builtin" },
  { name: "swarm", icon: "bug", description: "（预览版·较高配额消耗）启动 Swarm 协作群：多个智能体在各自会话中并行处理同一任务。", source: "builtin" },
];
let slashCommands = [...FALLBACK_SLASH_COMMANDS],
  slashFiltered = [],
  slashIdx = 0,
  slashOpen = false,
  btwState = null,
  memoryTab = "workspace",
  translationCfg = {
    service: "bing",
    target_lang: "auto",
    model_choice: "aux",
    aux_model: "",
    reasoning_effort: "default",
    translator_enabled: true,
    auto_translate_replies: false,
    cot_translation_enabled: true,
  },
  translationModels = [],
  msgTranslations = new Map(),
  cotTranslations = new Map();
const relTime = (sec) => {
  if (!sec) return "";
  const ms = sec > 1e12 ? sec : sec * 1000;
  const diff = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diff < 45) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}小时前`;
  return timeLabel(ms);
};
const needsAutoZhTranslate = (text) => {
  const s = String(text || "").replace(/```[\s\S]*?```/g, " ").replace(/`[^`\n]+`/g, " ");
  const cjk = (s.match(/[\u4e00-\u9fff]/g) || []).length;
  const latin = (s.match(/[A-Za-z]/g) || []).length;
  if (cjk + latin < 6) return false;
  const tgt = String(translationCfg.target_lang || "auto").toLowerCase();
  if (tgt === "auto" || tgt.startsWith("zh")) return cjk * 3 < latin;
  if (tgt.startsWith("en")) return cjk * 3 >= latin;
  return true;
};
async function loadSlashCommands() {
  try {
    const list = await api("list_slash_commands");
    if (Array.isArray(list) && list.length) slashCommands = list;
  } catch {}
}
async function loadTranslationState() {
  try {
    const [cfg, mods] = await Promise.all([
      api("translation_config_get"),
      api("translation_models_list").catch(() => []),
    ]);
    if (cfg && typeof cfg === "object") translationCfg = { ...translationCfg, ...cfg };
    if (Array.isArray(mods)) translationModels = mods;
  } catch {}
}
const chat = () => S.chats.find((c) => c.id === active),
  model = () => chat()?.model || P.model;
const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString()),
  timeLabel = (t) =>
    new Date(t).toLocaleString("zh-CN", {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
const md = (t) =>
  DOMPurify.sanitize(marked.parse(String(t), { breaks: true }), {
    ALLOWED_TAGS:
      "p br em strong i b del pre code ul ol li blockquote hr h1 h2 h3 h4 h5 table thead tbody tr th td a".split(
        " ",
      ),
    ALLOWED_ATTR: [],
  });
async function api(name, arg = null) {
  const r = await window.pywebview.api.request(name, arg);
  if (r.error) throw Error(r.error);
  return r.value;
}
function toast(s) {
  const el = $("#toast");
  ($("#modal").open ? $("#modal") : document.body).append(el);
  el.textContent = s;
  el.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => {
    el.hidden = true;
    document.body.append(el);
  }, 4500);
}
window.onunhandledrejection = (e) =>
  toast(e.reason?.message || String(e.reason));
const persist = (patch) => {
  Object.assign(P, patch);
  saving = saving
    .then(() => api("prefs", patch))
    .catch((e) => toast(e.message));
  return saving;
};
function refresh(s) {
  S = s;
  P = { ...structuredClone(defaults), ...s.prefs };
  if (s.translation && typeof s.translation === "object") {
    translationCfg = { ...translationCfg, ...s.translation };
  }
  if (P.custom) models[P.custom] = P.custom;
  if (!s.selected && P.model === "magpie") P.model = "native";
  if (!s.prefs.model) P.model = "native";
  render();
  loadSlashCommands().catch(() => {});
}
const enabled = () => S.plugins.filter((x) => !P.disabled.includes(x.id));
function panels(all = false) {
  return (all ? S.plugins : enabled())
    .flatMap((p) =>
      (p.panels || []).map((b) => {
        const id = p.id + ":" + b.id;
        return {
          ...b,
          kind: b.type,
          coreKind: b.type === "forge" ? "forge" : b.type,
          id,
          plugin: p.id,
          icon: b.icon || p.icon,
          name: p.name,
          slot: P.layout[id] || b.slot || "left",
        };
      }),
    )
    .sort(
      (a, b) =>
        (P.order.includes(a.id) ? P.order.indexOf(a.id) : 999) -
        (P.order.includes(b.id) ? P.order.indexOf(b.id) : 999),
    );
}
const panel = (id) => panels().find((x) => x.id === id);
const prompts = () => enabled().flatMap((p) => p.prompts || []);
function render() {
  syncRun();
  if (view && panel(view)?.slot !== "left") view = "";
  if (P.right && panel(P.right)?.slot !== "right") P.right = "";
  const css = document.documentElement.style;
  for (let k of ["accent", "rail", "surface", "card", "muted", "ink"])
    css.removeProperty("--" + k);
  for (let p of enabled())
    for (let [k, v] of Object.entries(p.colors || {}))
      css.setProperty("--" + k, v);
  if (P.accent) css.setProperty("--accent", P.accent);
  css.setProperty("--left", (P.leftWidth || 232) + "px");
  css.setProperty("--right", (P.rightWidth || 292) + "px");
  const dock = panel(P.right);
  $("#shell").className =
    (P.collapsed ? "collapsed " : "") + (dock ? "" : "nodock");
  if (dock && innerWidth - (P.rightWidth || 292) - (P.leftWidth || 232) < 450)
    $("#shell").classList.add("collapsed");
  $("#rail").innerHTML =
    `<div class="brand">${logo}<b>FoM</b><small>Desktop</small><span class="grow"></span>${btn("collapse", "panel-left-close", "", "icon", "折叠侧栏")}</div>
 <button class="new primary" data-act="new">${ico("square-pen")} 新建对话 <span class="grow"></span><kbd>Ctrl N</kbd></button>
 <div class="scroll" style="max-height:35%">${panels()
   .filter((p) => p.slot === "left")
   .map((p) =>
     btn(
       "panel",
       p.icon,
       p.title,
       "nav " + (p.id === view ? "active" : ""),
       p.title,
       p.id,
     ),
   )
   .join("")}</div>
 <hr style="flex:none"><div class="section">最近对话 <button id="jobbadge" data-act="jobs" class="active"></button>${btn("filter", "search", "", "icon", "搜索对话 · Ctrl K")}</div><input id="query" class="wide ${search ? "" : "hide"}" placeholder="搜索对话" value="${esc(search)}"><div id="recent" class="scroll grow"></div>
 ${btn("extensions", "puzzle", "扩展工坊", "nav")}${btn("settings", "settings-2", "工作区设置", "nav")}
 <button class="workspace" data-act="projects" title="${esc(S.root)}">${ico("folder-open")}<span class="cut grow">${esc(S.root.split("\\").pop() || S.root)}</span>${ico("chevrons-up-down", 14)}</button>`;
  renderRecent();
  $("#query").oninput = (e) => {
    search = e.target.value;
    renderRecent();
  };
  const current = panel(view);
  $("main").className = !view && !active ? "home" : "";
  $("#top").innerHTML =
    `${$("#shell").classList.contains("collapsed") ? btn("collapse", "panel-left-open", "", "icon", "展开侧栏") : ""}<span class="cut grow row">${ico(current?.icon || "message-square", 16)}<b class="cut">${esc(current?.title || chat()?.title || "新对话")}</b></span>${view ? btn("back", "message-square", "回到对话", "ghost") : ""}${btn("folder", "folder-open", "", "icon", "打开工作目录", "project")}${btn("layout", "panels-top-left", "", "icon", "自定义布局")}${btn("right", "panel-right", "", "icon " + (dock ? "active" : ""), "右侧面板")}`;
  $("#dock").innerHTML = dock
    ? `<div class="panelhead row">${ico(dock.icon)}<b class="grow cut">${esc(dock.title)}</b>${btn("right", "chevron-down", "", "icon", "切换面板")}${btn("closedock", "x", "", "icon", "关闭面板")}</div><div class="panelbody scroll grow"></div>`
    : "";
  if (dock) hydrate($("#dock .panelbody"), dock);
  $("#input").hidden = !!view;
  if (current && (current.kind === "forge" || current.coreKind === "forge")) {
    $("#content").innerHTML =
      `<div class="page"><h2>${esc(current.title)}</h2><div class="body"></div></div>`;
    forgeInit();
  } else if (current) {
    $("#content").innerHTML =
      `<div class="page"><h2>${esc(current.title)}</h2><div class="body"></div></div>`;
    hydrate($("#content .body"), current);
  } else {
    thread();
    compose();
    paintJob();
  }
  const curModel = model();
  const isNative = isNativeModel(curModel);
  const ok = isNative ? true : curModel === "dsh" ? S.dsh : S.freehand;
  const hostLabel = isNative
    ? "FoM 原生引擎"
    : ok
      ? (curModel === "dsh" ? "dsh" : "Freehand") + " 已检测"
      : "未找到宿主";
  const spineActive = !!(gateway.native_count || gateway.spine_gateway?.running);
  const footRoute =
    spineActive && isNative
      ? gateway.spine_gateway?.running
        ? `模型中枢 (${gateway.spine_gateway.host || "127.0.0.1"}:${gateway.spine_gateway.port})`
        : "模型中枢"
      : isNative || /^(gs-ds\/|magpie)/.test(curModel)
        ? "Magpie"
        : "默认线路";
  $("#foot").innerHTML =
    `<i class="dot ${ok ? "" : "off"}"></i>${hostLabel}<span class="adaptive">· ${esc(footRoute)}</span><span class="grow"></span>${enabled()
      .filter((p) => p.status)
      .map((p) => `<span class="adaptive">${esc(p.status)}</span>`)
      .join(
        "",
      )}<span>${ico("shield-check", 14)} 发送即授权本轮</span><span class="adaptive">· ${S.policy.max_seconds}s 总时限</span>`;
}
function renderRecent() {
  const badge = $("#jobbadge");
  if (badge) {
    badge.textContent = jobs.size ? jobs.size + " 个运行中" : "";
    badge.hidden = !jobs.size;
  }

  const list = S.chats.filter((c) =>
    c.title.toLowerCase().includes(search.toLowerCase()),
  );
  $("#recent").innerHTML =
    list
      .map(
        (c) =>
          `<div class="row recent ${c.id === active && !view ? "active" : ""}" data-act="chat" data-v="${c.id}" title="${esc(c.title)}">${jobs.has(c.id) ? '<i class="dot pulse" title="运行中"></i>' : unread.has(c.id) ? '<i class="dot" title="已回复"></i>' : c.forked_from ? `<span title="分支对话" style="color:var(--accent)">${ico("git-branch", 12)}</span>` : ""}<span class="grow cut">${esc(c.title)}</span>${btn("more", "more-horizontal", "", "icon", "迁移、重命名或删除", c.id)}</div>`,
      )
      .join("") ||
    `<div class="empty">${search ? "没有匹配的对话" : "暂无桌面对话"}</div>`;
}
function whyThisPill(m) {
  const list = m.why_this;
  if (!Array.isArray(list) || !list.length) return "";
  return `<details class="why-pill"><summary>${ico("info", 12)} 溯源 · ${list.length} 次检索</summary><div class="why-body">${list
    .map(
      (w) =>
        `<div class="why-row"><b>${esc(w.query || w.kind || "retrieve")}</b> <span class="badge">${esc(w.kind || "all")}</span> <small>命中 ${fmt(w.matched ?? (w.selected?.length || 0))}</small>${(w.selected || []).length ? `<div class="why-chips">${w.selected.map((it) => `<span class="mtag">${esc(it.kind || "")} ${esc(it.name || "")}${it.origin ? " · " + esc(it.origin) : ""}</span>`).join("")}</div>` : ""}</div>`,
    )
    .join("")}</div></details>`;
}
function approvalBarHtml() {
  const c = chat();
  const sid = c?.engine_session_id;
  const relevant = pendingApprovals.filter(
    (a) =>
      a.status === "pending" &&
      ((sid && a.session_id === sid) ||
        (active && a.chat_id === active) ||
        (!a.chat_id && !sid && busy && isNativeModel(model()))),
  );
  if (!relevant.length) return "";
  return relevant
    .map(
      (a) => `<div class="approval-bar" data-approval="${esc(a.id || a.approval_id)}">
  <div class="row">${ico("shield-check", 15)}<b>工具执行审批</b><span class="badge">${esc(a.tool_name || "tool")}</span><span class="grow cut dim">${esc(a.summary || "")}</span></div>
  ${a.command_preview ? `<pre class="approval-cmd">${esc(a.command_preview)}</pre>` : ""}
  <div class="row approval-actions">
    <button class="primary sm" data-act="approve" data-decision="allow" data-v="${esc(a.id || a.approval_id)}">${ico("check", 13)} 允许本次</button>
    <button class="ghost sm" data-act="approve" data-decision="allow_session" data-v="${esc(a.id || a.approval_id)}">${ico("lock-keyhole", 13)} 本会话允许</button>
    <button class="ghost sm danger" data-act="approve" data-decision="deny" data-v="${esc(a.id || a.approval_id)}">${ico("x", 13)} 拒绝</button>
  </div>
</div>`,
    )
    .join("");
}
function usageMetaLine(m) {
  const parts = [];
  if (m.elapsed) parts.push(m.elapsed + " s");
  if (m.usage) {
    if (m.usage.output_tokens != null) parts.push(fmt(m.usage.output_tokens) + " 输出");
    if (m.usage.cached_tokens) {
      const inp = Number(m.usage.input_tokens || 0);
      const rate = inp > 0 ? Math.round((Number(m.usage.cached_tokens) / inp) * 100) + "%" : "";
      parts.push("缓存 " + fmt(m.usage.cached_tokens) + (rate ? " (" + rate + ")" : ""));
    }
    if (m.usage.cost_usd != null) parts.push(fmtUsd(m.usage.cost_usd));
  }
  return parts.join(" · ");
}
function cotBoxHtml(m, j) {
  if (!m.reasoning_text) return "";
  const key = `${active}:${j}`;
  const tr = cotTranslations.get(key);
  const mode = tr?.mode || "both";
  const badge = tr?.loading
    ? '<span class="mtag pulse">翻译中…</span>'
    : tr?.text
      ? `<span class="mtag local">已译 · ${esc(tr.service || translationCfg.service)}</span>`
      : tr?.error
        ? `<span class="badge warn" title="${esc(tr.error)}">译失败</span>`
        : "";
  let body = "";
  if (tr?.text) {
    body = `<div class="cot-toolbar"><button class="ghost sm" data-act="cotMode" data-v="${esc(key)}|both">对照</button><button class="ghost sm" data-act="cotMode" data-v="${esc(key)}|translated">仅译文</button><button class="ghost sm" data-act="cotMode" data-v="${esc(key)}|original">仅原文</button><span class="grow"></span><small>${esc(tr.target_lang || "")}</small></div>`;
    if (mode !== "translated") body += `<div class="cot-text">${esc(m.reasoning_text)}</div>`;
    if (mode !== "original") body += `<div class="cot-text cot-translated">${esc(tr.text)}</div>`;
  } else {
    body = `<div class="cot-toolbar"><button class="ghost sm" data-act="translateCot" data-v="${j}">${ico("languages", 12)} 翻译思考过程</button>${tr?.error ? `<small class="danger">${esc(tr.error)}</small>` : ""}</div><div class="cot-text">${esc(m.reasoning_text)}</div>`;
  }
  return `<details class="cot-box" data-cot-idx="${j}" data-cot-key="${esc(key)}" ${tr?.open ? "open" : ""}><summary>${ico("brain", 14)}<span>思考过程</span>${badge}<span class="grow"></span><small>${fmt(m.reasoning_text.length)} 字</small></summary>${body}</details>`;
}
function msgTranslationHtml(j) {
  const key = `${active}:${j}`;
  const tr = msgTranslations.get(key);
  if (!tr || !tr.open) return "";
  if (tr.loading) {
    return `<div class="msg-translation"><div class="msg-translation-head">${ico("languages", 13)}<span class="pulse">正在翻译回复…</span></div></div>`;
  }
  if (tr.error) {
    return `<div class="msg-translation"><div class="msg-translation-head">${ico("languages", 13)}<span class="danger">${esc(tr.error)}</span><span class="grow"></span><button class="ghost sm" data-act="hideTrans" data-v="${esc(key)}">收起</button></div></div>`;
  }
  return `<div class="msg-translation"><div class="msg-translation-head">${ico("languages", 13)}<span>译文 · ${esc(tr.service || translationCfg.service)} → ${esc(tr.target_lang || "")}</span><span class="grow"></span><button class="ghost sm" data-act="copyTrans" data-v="${esc(key)}">复制译文</button><button class="ghost sm" data-act="hideTrans" data-v="${esc(key)}">收起</button></div><div class="prose">${md(tr.text || "")}</div></div>`;
}
function changesBannerHtml(m, j) {
  const ch = m.changes;
  if (!ch || !ch.file_count) return "";
  return `<div class="changes-bar"><span class="changes-summary" data-act="reviewChanges" data-v="${j}">${ico("file-diff", 14)} 已更改 <b>${fmt(ch.file_count)}</b> 个文件 <span class="diff-add">+${fmt(ch.added)}</span> <span class="diff-del">-${fmt(ch.removed)}</span> ›</span><button class="ghost sm" data-act="reviewChanges" data-v="${j}">审查</button></div>`;
}
function planApprovalHtml(m, j) {
  if (m.slash_mode !== "plan" || m.error || busy) return "";
  return `<div class="plan-approve-bar">${ico("list-todo", 15)}<span class="grow">只读规划已完成，可批准后按计划实施。</span><button class="primary sm" data-act="approvePlan" data-v="${j}">${ico("check", 13)} 批准并执行计划</button></div>`;
}
function msgActionBarHtml(m, j) {
  return `<div class="msg-actions"><button data-act="copy" data-v="${j}" title="复制 Markdown">${ico("copy", 13)} <span>复制</span></button><button data-act="forkChat" data-v="${j}" title="从此处创建独立分支对话">${ico("git-branch", 13)} <span>分支</span></button><button data-act="reviewChanges" data-v="${j}" title="审查文件变更差异">${ico("file-diff", 13)} <span>审查</span></button><button data-act="translateMsg" data-v="${j}" title="翻译此条回复">${ico("languages", 13)} <span>译</span></button><span class="msg-reltime">${esc(relTime(m.created_at || chat()?.time))}</span></div>`;
}
async function translateCotAt(j, force = false) {
  const c = chat();
  const m = c?.messages?.[Number(j)];
  if (!m?.reasoning_text) return;
  const key = `${active}:${j}`;
  const prev = cotTranslations.get(key);
  if (!force && prev && (prev.loading || prev.text)) return;
  cotTranslations.set(key, { ...(prev || {}), loading: true, error: null, open: true });
  thread();
  try {
    const res = await api("translate_text", {
      text: m.reasoning_text,
      kind: "cot",
      main_model: c.resolved || null,
    });
    cotTranslations.set(key, {
      text: res.translated_text,
      service: res.service,
      target_lang: res.target_lang,
      loading: false,
      error: null,
      open: true,
      mode: prev?.mode || "both",
    });
  } catch (err) {
    cotTranslations.set(key, {
      ...(prev || {}),
      loading: false,
      error: err.message || String(err),
      open: true,
    });
  }
  thread();
}
async function translateMessageAt(j, auto = false) {
  const c = chat();
  const m = c?.messages?.[Number(j)];
  if (!m?.text) return;
  const key = `${active}:${j}`;
  const prev = msgTranslations.get(key);
  if (!auto && prev?.text) {
    prev.open = !prev.open;
    thread();
    return;
  }
  if (prev?.loading) return;
  msgTranslations.set(key, { loading: true, open: true, error: null });
  thread();
  try {
    const res = await api("translate_text", {
      text: m.text,
      kind: "text",
      main_model: c.resolved || null,
    });
    msgTranslations.set(key, {
      text: res.translated_text,
      service: res.service,
      target_lang: res.target_lang,
      loading: false,
      error: null,
      open: true,
    });
  } catch (err) {
    msgTranslations.set(key, {
      loading: false,
      error: err.message || String(err),
      open: true,
    });
  }
  thread();
}
function thread() {
  const el = $("#content");
  if (!active) {
    el.innerHTML = `<div class="hero"><div class="eyebrow">FREEDOM OF MOVEMENT</div><h1>今天想完成什么？</h1><p>从一个想法开始，或接着上次的工作。</p></div>`;
    return;
  }
  const c = chat();
  el.innerHTML = `<div class="thread">${c.forked_from ? `<div class="fork-banner">${ico("git-branch", 14)}<span>⑂ 分支自 <b>${esc(c.forked_from.title || "原会话")}</b></span></div>` : ""}${c.transfer ? `<div class="item dim">${ico("folder-open", 14)} 从 ${esc(c.transfer.from)} 迁移 · 当前目录 ${esc(S.root)}</div>` : ""}${c.messages
    .map((m, j) =>
      m.role === "user"
        ? `<div class="message user">${esc(m.text)}${fileList(m.files || [], false)}</div>`
        : m.kind === "selfmod"
          ? selfmodMessageHtml(m, j)
          : `<div class="message"><div class="row msghead">${logo}<b>${esc(c?.resolved || models[model()] || model())}</b>${isNativeModel(model()) ? '<span class="mtag local">原生</span>' : ""}${m.slash_mode ? `<span class="mtag reason">/${esc(m.slash_mode)}</span>` : ""}<span class="grow"></span><small>${esc(usageMetaLine(m))}</small></div>${cotBoxHtml(m, j)}<div class="prose">${md(m.text)}</div>${msgTranslationHtml(j)}${planApprovalHtml(m, j)}${changesBannerHtml(m, j)}${whyThisPill(m)}${record(m)}${m.error ? `<div class="danger">${esc(m.error === "timeout" ? "上一轮达到总时限，已有操作可能生效。" : m.error)}</div>${!busy && j === c.messages.length - 1 ? `<div class="row">${c.session || c.engine_session_id ? btn("continue", "arrow-right", "核对并继续", "ghost") : ""}${btn("redraft", "rotate-ccw", "恢复原稿", "ghost")}${btn("settings", "timer", "调整时限", "ghost")}</div>` : ""}` : ""}${msgActionBarHtml(m, j)}</div>`,
    )
    .join(
      "",
    )}${busy ? `<div class="message"><div class="row msghead pulse">${logo}<span id="progress" class="grow cut">${esc(progress)}</span><small id="elapsed"></small></div><div id="approval-slot">${approvalBarHtml()}</div><details class="cot-box" id="live-cot" hidden><summary>${ico("brain", 14)}<span>思考过程（实时）</span></summary><div class="cot-text" id="live-cot-text"></div></details><details class="loglist" id="steps" open><summary id="stepcount">运行进度</summary><div id="timeline"></div></details><div class="prose working" id="stream">${esc(live)}</div></div>` : `<div id="approval-slot">${approvalBarHtml()}</div>`}</div>`;
  hydrateEvidence(el);
  for (const det of el.querySelectorAll(".cot-box[data-cot-idx]")) {
    det.addEventListener("toggle", () => {
      const idx = Number(det.dataset.cotIdx);
      const key = det.dataset.cotKey;
      const cur = cotTranslations.get(key);
      if (det.open) {
        if (cur) cur.open = true;
        else cotTranslations.set(key, { open: true });
        const msg = chat()?.messages?.[idx];
        if (
          translationCfg.cot_translation_enabled &&
          msg?.reasoning_text &&
          !cur?.text &&
          !cur?.loading &&
          needsAutoZhTranslate(msg.reasoning_text)
        ) {
          translateCotAt(idx, false);
        }
      } else if (cur) {
        cur.open = false;
      }
    });
  }
  if (scrollToEnd) el.scrollTop = el.scrollHeight;
}
const IMMEDIATE_SLASH_CMDS = new Set([
  "compact",
  "plugin",
  "migrate-agent-settings",
  "migrate-workflows",
  "schedule",
  "swarm",
]);
function hideSlashMenu() {
  slashOpen = false;
  const box = $("#slash-pop");
  if (box) box.hidden = true;
}
function renderSlashMenu(prefix = "") {
  const box = $("#slash-pop");
  const comp = $(".compose");
  if (!box || !comp) return;
  const q = String(prefix || "").trim().toLowerCase();
  slashFiltered = slashCommands.filter(
    (c) =>
      !q ||
      c.name.toLowerCase().includes(q) ||
      String(c.description || "").toLowerCase().includes(q),
  );
  if (slashIdx >= slashFiltered.length) slashIdx = 0;
  if (slashIdx < 0) slashIdx = Math.max(0, slashFiltered.length - 1);
  box.innerHTML =
    slashFiltered
      .map(
        (c, i) =>
          `<button type="button" class="slash-item ${i === slashIdx ? "sel" : ""}" data-act="slashPick" data-v="${esc(c.name)}">${ico(c.icon || "code-xml", 16)}<span class="slash-name">${esc(c.name)}</span><span class="slash-desc">${esc(c.description || "")}</span>${c.source === "skill" ? '<span class="mtag local">skill</span>' : ""}</button>`,
      )
      .join("") || '<div class="slash-empty">没有匹配的斜杠命令</div>';
  box.hidden = false;
  slashOpen = true;
  const rect = comp.getBoundingClientRect();
  box.style.width = Math.min(Math.max(rect.width, 360), innerWidth - 28) + "px";
  box.style.left = Math.max(10, Math.min(rect.left, innerWidth - box.offsetWidth - 10)) + "px";
  box.style.top = Math.max(8, rect.top - box.offsetHeight - 8) + "px";
  const selEl = box.querySelector(".slash-item.sel");
  if (selEl) selEl.scrollIntoView({ block: "nearest" });
}
function selectSlashItem(name, completeOnly = false) {
  hideSlashMenu();
  const input = $("#draft");
  if (!completeOnly && IMMEDIATE_SLASH_CMDS.has(name)) {
    draft = "";
    if (input) {
      input.value = "";
      input.style.height = "auto";
    }
    runSlashCommand(`/${name}`);
    return;
  }
  draft = `/${name} `;
  if (input) {
    input.value = draft;
    input.focus();
    input.setSelectionRange(draft.length, draft.length);
    input.style.height = "auto";
    input.style.height = input.scrollHeight + "px";
  }
}
function paintBtwCard() {
  const box = $("#btw-card");
  if (!box) return;
  if (!btwState) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  box.innerHTML = `<div class="row">${ico("message-square-plus", 15)}<b class="grow">/btw 快速问答（不打扰主对话）</b>${btwState.model ? `<span class="mtag">${esc(btwState.model)}</span>` : ""}${btwState.answer ? btn("copyBtw", "copy", "", "icon", "复制回答") : ""}${btn("closeBtw", "x", "", "icon", "关闭")}</div><div class="btw-q">${esc(btwState.question)}</div><div class="btw-body">${btwState.loading ? '<div class="pulse dim">正在快速解答…</div>' : btwState.error ? `<div class="danger">${esc(btwState.error)}</div>` : `<div class="prose">${md(btwState.answer || "（无回答内容）")}</div>`}</div>`;
}
function compose() {
  const m = model();
  const isNative = isNativeModel(m);
  const metaKey = m.startsWith("native:") ? m.slice(7) : m.startsWith("magpie:") ? m.slice(7) : m;
  const curMeta = modelMeta[metaKey];
  const steerBtn =
    busy && isNative
      ? btn("steer", "send-horizontal", "插话纠偏", "steer-btn", "实时注入当前原生循环 · Ctrl+Enter")
      : "";
  const selfmodBusy = !!(forgeData?.job?.in_chat && ["running", "verifying"].includes(forgeData.job.status));
  $("#input").innerHTML =
    `<div class="compose ${selfmodMode ? "selfmod-compose" : ""}"><div id="attached">${fileList(files, true)}</div><textarea rows="2" id="draft" placeholder="${selfmodMode ? "自修改模式：描述要让 FoM 自己改进什么，可附图片；完成后会真实启动应用取证并弹出切换选项…" : busy && isNative ? "运行中可输入纠偏指令，点击「插话纠偏」或 Ctrl+Enter 实时注入…" : "描述任务，或输入 / 选择快捷指令…"}"></textarea><div class="row toolbar">${btn("attach", "paperclip", "", "icon", "添加文件或图片 · 可拖放或粘贴")}${btn("short", "command", "", "icon", "斜杠命令与快捷指令")}${btn("selfmode", "refresh-cw", "自修改", "adaptive selfmode-btn " + (selfmodMode ? "active" : ""), "在当前对话中让 FoM 修改自己 · 支持图片附件")}${selfmodBusy ? '<span class="mtag local">自修改进行中</span>' : ""}<span class="grow"></span>${btn("ctx", "layers-3", "", "icon " + (P.context ? "active" : ""), P.context ? "已启用工具与偏好检索" : "启用工具与偏好检索")}${btn("mode", "sliders-horizontal", modes[P.profile] || "极简", "adaptive")}${btn("models", "cpu", chat()?.resolved || models[m] || m, "model", chat()?.resolved || models[m] || m)}${curMeta ? `<span class="adaptive model-inline-tags">${modelBadges(curMeta)}</span>` : ""}${steerBtn}${btn(busy ? "stop" : "send", busy ? "square" : "arrow-up", "", "send " + (busy ? "stop" : "") + (selfmodMode ? " selfmod-send" : ""), busy ? "停止运行" : selfmodMode ? "发送自修改目标 · Enter" : "发送并授权本轮 · Enter")}</div></div>` +
    (!active
      ? `<div class="suggest">${
          [
            ["folder-code", "梳理项目"],
            ["monitor", "电脑操作"],
            ["table-2", "分析数据"],
          ]
            .map(([i, t], k) => btn("hint", i, t, "", t, k))
            .join("") +
          enabled()
            .flatMap((p) => p.home || [])
            .map((b) => btn("insert", "zap", b.label, "", b.label, b.text))
            .join("")
        }</div>`
      : "");
  const input = $("#draft");
  input.value = draft;
  input.oninput = () => {
    draft = input.value;
    input.style.height = "auto";
    input.style.height = input.scrollHeight + "px";
    const mSlash = draft.match(/^\/([A-Za-z0-9_-]*)$/);
    if (mSlash) {
      slashIdx = 0;
      renderSlashMenu(mSlash[1]);
    } else {
      hideSlashMenu();
    }
  };
  input.onkeydown = (e) => {
    if (slashOpen) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (slashFiltered.length) {
          slashIdx = (slashIdx + 1) % slashFiltered.length;
          renderSlashMenu((draft.match(/^\/([A-Za-z0-9_-]*)$/) || ["", ""])[1]);
        }
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        if (slashFiltered.length) {
          slashIdx = (slashIdx - 1 + slashFiltered.length) % slashFiltered.length;
          renderSlashMenu((draft.match(/^\/([A-Za-z0-9_-]*)$/) || ["", ""])[1]);
        }
        return;
      }
      if (e.key === "Tab" && slashFiltered.length) {
        e.preventDefault();
        selectSlashItem(slashFiltered[slashIdx].name, true);
        return;
      }
      if (e.key === "Enter" && !e.isComposing && !e.shiftKey && slashFiltered.length) {
        e.preventDefault();
        selectSlashItem(slashFiltered[slashIdx].name, false);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        hideSlashMenu();
        return;
      }
    }
    if (e.key === "Enter" && !e.isComposing && e.ctrlKey && busy && isNative) {
      e.preventDefault();
      sendSteer();
      return;
    }
    if (e.key === "Enter" && !e.isComposing && !e.shiftKey) {
      e.preventDefault();
      if (!busy) send();
    }
  };
  if (draft) input.oninput();
}
function insert(text) {
  if (view) {
    view = "";
    render();
  }
  const el = $("#draft");
  draft = (draft === "/" ? "" : draft) + text;
  el.value = draft;
  el.oninput();
  el.focus();
  $("#pop").hidden = true;
}
const hints = [
  "请查看当前工作区，概括项目结构、进度和建议的下一步。",
  "请帮我操作电脑，具体任务是：",
  "请分析下列文件的数据结构、异常和主要结论：",
];
function quick() {
  return (
    prompts()
      .map((p) => btn("insert", "zap", p.label, "", p.label, p.text))
      .join("") +
    btn("hint", "folder-code", "梳理项目", "", "", 0) +
    btn("hint", "monitor", "电脑操作", "", "", 1) +
    btn("hint", "table-2", "分析数据", "", "", 2)
  );
}
function popup(el, html) {
  let o = $("#pop");
  o.innerHTML = html;
  o.hidden = false;
  let r = el.getBoundingClientRect();
  o.style.left =
    Math.max(5, Math.min(r.left, innerWidth - o.offsetWidth - 10)) + "px";
  o.style.top =
    Math.max(
      5,
      r.bottom + o.offsetHeight + 12 < innerHeight
        ? r.bottom + 5
        : r.top - o.offsetHeight - 6,
    ) + "px";
}
function modal(title, html, compact = false) {
  let d = $("#modal");
  document.body.append($("#toast"));
  d.className = compact ? "compact" : "";
  d.innerHTML = `<header><b class="grow">${esc(title)}</b>${btn("close", "x", "", "icon", "关闭")}</header><section class="scroll">${html}</section>`;
  if (!d.open) d.showModal();
}
function ask(title, text, callback, value = null) {
  modal(
    title,
    `<p>${esc(text)}</p>${value === null ? "" : `<input id="answer" class="wide" value="${esc(value)}">`}<div class="row end">${btn("close", "", "取消", "ghost")}<button class="primary" id="yes">确认</button></div>`,
    true,
  );
  $("#answer")?.focus();
  $("#yes").onclick = () => {
    let val = $("#answer")?.value.trim();
    $("#modal").close();
    callback(val);
  };
}
function copyText(text, okMsg = "已复制") {
  let ta = document.createElement("textarea");
  ta.value = String(text ?? "");
  document.body.append(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {}
  ta.remove();
  if (!ok && navigator.clipboard?.writeText) {
    navigator.clipboard
      .writeText(String(text ?? ""))
      .then(() => toast(okMsg))
      .catch(() => toast("请选中文字后复制"));
    return;
  }
  toast(ok ? okMsg : "请选中文字后复制");
}
async function loadSpinePanel(items, reloadFn) {
  const [st, tCfg, tModels] = await Promise.all([
    api("spine_status"),
    api("translation_config_get").catch(() => translationCfg),
    api("translation_models_list").catch(() => []),
  ]);
  if (tCfg && typeof tCfg === "object") translationCfg = { ...translationCfg, ...tCfg };
  if (Array.isArray(tModels)) translationModels = tModels;
  const red = st.redaction || {};
  const eff = red.effective || {};
  const floor = red.policy_floor || {};
  const locked = !!red.locked_by_policy;
  const gw = st.gateway || {};
  const gwRunning = !!gw.running;
  const gwKeys = st.gateway_keys || [];
  const presets = st.presets || [];
  const providers = st.providers || [];
  const groups = st.groups || [];
  const routes = st.recent_routes || [];
  const perms = st.session_permissions || { fom: true };
  const extAgents = ["claude", "codex", "gemini", "opencode", "dsh", "freehand"];
  let sessData;
  if (spineSessionQuery.trim()) {
    sessData = await api("spine_action", {
      action: "sessions_search",
      query: spineSessionQuery.trim(),
      agent: spineSessionAgent || null,
      limit: 20,
    }).catch((e) => ({ error: e.message, hits: [] }));
  } else {
    sessData = await api("spine_action", {
      action: "sessions_list",
      agent: spineSessionAgent || null,
      limit: 15,
    }).catch((e) => ({ error: e.message, sessions: [] }));
  }

  const modeRank = { off: 0, secrets: 1, strict: 2 };
  const floorRank = floor.mode in modeRank ? modeRank[floor.mode] : -1;
  const modeLabel =
    eff.mode === "strict"
      ? "严格脱敏 (strict)"
      : eff.mode === "secrets"
        ? "凭证脱敏 (secrets)"
        : "已关闭 (off)";

  const redactSec = `<div class="item spine-sec">
    <div class="row spine-head">${ico("shield-check", 16)}<b class="grow">可开关与可逆隐私脱敏</b><span class="badge ${eff.mode === "off" ? "" : "ok"}">${esc(modeLabel)}</span>${locked ? `<span class="badge warn" title="受 policy.toml [privacy] 单向收紧约束，不可降级">策略下限锁定${floor.mode ? " · " + esc(floor.mode) : ""}</span>` : ""}</div>
    <small class="dim">出境报文发送前自动替换为内存占位符 <code>⟦FOM:KIND:N⟧</code>，模型流式增量与工具参数返回本地时无损还原。</small>
    <div class="row spine-form-row">
      <label class="dim">脱敏级别</label>
      <select class="spine-redact-mode grow">
        <option value="off" ${eff.mode === "off" ? "selected" : ""} ${floorRank > 0 ? "disabled" : ""}>off · 关闭出境脱敏</option>
        <option value="secrets" ${eff.mode === "secrets" ? "selected" : ""} ${floorRank > 1 ? "disabled" : ""}>secrets · 凭证与 API Key 脱敏</option>
        <option value="strict" ${eff.mode === "strict" ? "selected" : ""}>strict · 严格 PII + 本机路径 + 词表</option>
      </select>
    </div>
    <div class="spine-switches">
      <div class="spine-switch-item"><span class="grow">个人信息 PII（邮箱 / 手机 / 公网 IP）</span><button class="toggle ${eff.redact_personal || eff.mode === "strict" ? "on" : ""} spine-redact-toggle" data-field="redact_personal" ${eff.mode === "strict" || floor.redact_personal ? 'disabled title="严格模式或策略已强制开启"' : ""}></button></div>
      <div class="spine-switch-item"><span class="grow">本机用户主目录路径</span><button class="toggle ${eff.redact_paths || eff.mode === "strict" ? "on" : ""} spine-redact-toggle" data-field="redact_paths" ${eff.mode === "strict" || floor.redact_paths ? 'disabled title="严格模式或策略已强制开启"' : ""}></button></div>
      <div class="spine-switch-item"><span class="grow">可逆占位符 <code>⟦FOM:...⟧</code> 本地无损还原</span><button class="toggle ${eff.reversible ? "on" : ""} spine-redact-toggle" data-field="reversible" ${floor.reversible === false ? 'disabled title="策略已禁止可逆还原"' : ""}></button></div>
      <div class="spine-switch-item"><span class="grow">落盘日志与跨端会话展示脱敏</span><button class="toggle ${eff.redact_storage ? "on" : ""} spine-redact-toggle" data-field="redact_storage" ${floor.redact_storage ? 'disabled title="策略已强制开启落盘脱敏"' : ""}></button></div>
    </div>
    <div class="row spine-form-row">
      <input class="spine-redact-input grow" placeholder="输入含 API Key / 邮箱 / 路径的样本文本测试脱敏与还原…" value="${esc(spineRedactSample)}">
      <button type="button" class="ghost sm redact-preview-btn">${ico("scan-text", 13)} 脱敏实时预览测试</button>
    </div>
    ${
      spineRedactResult
        ? `<div class="spine-redact-grid">
            <div class="spine-preview-col"><div class="row"><b>出境报文 (Redacted)</b><span class="grow"></span><span class="mtag">脱敏 ${fmt(spineRedactResult.count)} 处</span></div><pre>${esc(spineRedactResult.redacted)}</pre></div>
            <div class="spine-preview-col"><div class="row"><b>本地还原 (Restored)</b><span class="grow"></span><span class="badge ${spineRedactResult.restored_matches_original ? "ok" : ""}">${spineRedactResult.restored_matches_original ? "无损还原 ✓" : spineRedactResult.reversible ? "已还原" : "单向脱敏"}</span></div><pre>${esc(spineRedactResult.restored)}</pre></div>
          </div>`
        : ""
    }
  </div>`;

  const gatewaySec = `<div class="item spine-sec">
    <div class="row spine-head">${ico("network", 16)}<b class="grow">内置多协议回环网关</b><span class="badge ${gwRunning ? "ok" : ""}">${gwRunning ? `运行中 ${esc((gw.host || "127.0.0.1") + ":" + gw.port + "/v1")}` : "未启动"}</span></div>
    <small class="dim">同时暴露 <code>/v1/chat/completions</code> · <code>/v1/responses</code> · <code>/v1/messages</code> · <code>/v1/models</code>，自动跨协议互转、故障切换与记账。</small>
    <div class="row spine-form-row">
      <label class="dim">端口</label>
      <input type="number" class="spine-gw-port" min="0" max="65535" value="${esc(gw.port || 3426)}" ${gwRunning ? "disabled" : ""} style="width:92px">
      <label class="spine-check dim"><input type="checkbox" class="spine-gw-auth" ${gw.require_auth || gw.auth_required ? "checked" : ""} ${gwRunning ? "disabled" : ""}> 要求访问密钥</label>
      <span class="grow"></span>
      ${gwRunning && gw.api_base ? `<button type="button" class="ghost sm spine-gw-copy" data-url="${esc(gw.api_base)}">${ico("copy", 12)} 复制地址</button>` : ""}
      <button type="button" class="${gwRunning ? "ghost danger" : "primary"} sm spine-gw-toggle">${ico("power", 13)} ${gwRunning ? "停止网关" : "启动内置网关"}</button>
    </div>
    ${
      spineNewGateToken
        ? `<div class="spine-token-box"><div class="row"><b class="grow">一次性访问密钥（仅显示本次，磁盘仅存 SHA-256）</b><button type="button" class="primary sm spine-token-copy">${ico("copy", 12)} 复制</button><button type="button" class="ghost sm spine-token-hide">关闭</button></div><code>${esc(spineNewGateToken.token)}</code></div>`
        : ""
    }
    <div class="subhead"><b>作用域访问密钥 (${gwKeys.length})</b></div>
    ${
      gwKeys.length
        ? `<div class="spine-list">${gwKeys
            .map(
              (gk) =>
                `<div class="spine-row row"><div class="grow cut"><b>${esc(gk.name)}</b> <code>${esc(gk.masked)}</code><div class="why-chips"><span class="badge ${gk.access === "full" ? "ok" : ""}">${esc(gk.access)}</span><span class="mtag">模型: ${esc((gk.allowed_models || ["all"]).join(", "))}</span>${gk.max_usd != null ? `<span class="mtag">限额 ${fmtUsd(gk.max_usd)}</span>` : ""}</div></div><button type="button" class="icon danger spine-gk-rm" title="吊销密钥" data-id="${esc(gk.id)}">${ico("trash-2", 14)}</button></div>`,
            )
            .join("")}</div>`
        : '<div class="empty">暂无访问密钥（本机回环默认免密，签发后可按客户端限权记账）</div>'
    }
    <div class="row spine-form-row wrap">
      <input class="spine-gk-name grow" placeholder="密钥名称（如 local-cli）">
      <select class="spine-gk-access"><option value="full">full（推理+查询）</option><option value="read-only">read-only（仅只读）</option></select>
      <input class="spine-gk-models grow" placeholder="允许模型 glob（默认 all，如 deepseek/*,group/*）">
      <button type="button" class="ghost sm spine-gk-add">${ico("plus", 12)} 签发访问密钥</button>
    </div>
  </div>`;

  const providersSec = `<div class="item spine-sec">
    <div class="row spine-head">${ico("plug", 16)}<b class="grow">供应商与预设 (${providers.length} 已配置 / ${presets.length} 预设)</b></div>
    ${
      providers.length
        ? `<div class="spine-list">${providers
            .map((pv) => {
              const maskedStr = (pv.masked_keys || []).map((k) => k.masked).join(", ");
              const credInfo = maskedStr
                ? `密钥: ${maskedStr}`
                : pv.api_key_env
                  ? `环境变量: ${pv.api_key_env}${pv.env_has_value ? " (已就绪)" : " (未设置)"}`
                  : pv.local
                    ? "本地免密端点"
                    : "未配置凭证";
              const note = spineProbeNotes[pv.id] || "";
              return `<div class="spine-row"><div class="row"><div class="grow cut"><b>${esc(pv.label)}</b> <small class="dim" style="display:inline">${esc(pv.id)}</small><div class="why-chips"><span class="mtag ${pv.protocol === "gemini" ? "vision" : pv.protocol === "anthropic" ? "reason" : ""}">${esc(pv.protocol)}</span>${pv.local ? '<span class="mtag local">本地</span>' : ""}${pv.free ? '<span class="mtag">免费</span>' : ""}${pv.unmasked ? (red.locked_by_policy ? '<span class="badge warn" title="已被用户级 policy.toml 隐私锁覆盖强制脱敏">unmasked 已受策略锁定</span>' : '<span class="badge warn">跳过脱敏</span>') : ""}${pv.resting_until ? '<span class="badge warn">冷却中</span>' : ""}<span class="mtag">${(pv.models || []).length} 模型</span></div></div><button type="button" class="ghost sm spine-prov-test" data-id="${esc(pv.id)}">探测连通</button><button type="button" class="ghost sm spine-prov-sync" data-id="${esc(pv.id)}" title="从上游 /models 同步模型清单">同步</button><button type="button" class="toggle ${pv.enabled ? "on" : ""} spine-prov-toggle" data-id="${esc(pv.id)}" title="${pv.enabled ? "停用" : "启用"}"></button><button type="button" class="icon danger spine-prov-rm" data-id="${esc(pv.id)}" title="移除供应商">${ico("trash-2", 14)}</button></div><small class="dim">${esc(pv.api_base)} · ${esc(credInfo)}</small>${note ? `<small class="spine-probe-note">${esc(note)}</small>` : ""}</div>`;
            })
            .join("")}</div>`
        : '<div class="empty">尚未配置原生供应商，从下方 18 个开箱即用预设一键添加。</div>'
    }
    <form class="spine-prov-form">
      <div class="subhead"><b>添加供应商预设</b></div>
      <div class="row spine-form-row wrap">
        <select class="spine-preset-sel grow">${presets
          .map(
            (pr) =>
              `<option value="${esc(pr.id)}" data-env="${esc(pr.api_key_env || "")}" data-base="${esc(pr.api_base || "")}">${esc(pr.label)} (${esc(pr.id)} · ${esc(pr.protocol)}${pr.local ? " · 本地" : ""})</option>`,
          )
          .join("")}</select>
        <input type="password" class="spine-prov-key grow" placeholder="API Key（可选，磁盘与界面全程掩码）" autocomplete="off">
      </div>
      <div class="row spine-form-row wrap">
        <input class="spine-prov-env grow" placeholder="或绑定环境变量名（如 ${esc(presets[0]?.api_key_env || "OPENAI_API_KEY")}）" value="${esc(presets[0]?.api_key_env || "")}">
        <input class="spine-prov-base grow" placeholder="自定义 api_base（留空用预设 ${esc(presets[0]?.api_base || "")}）">
        <button type="submit" class="primary sm">${ico("plus", 12)} 添加供应商</button>
      </div>
    </form>
  </div>`;

  const strategies = [
    ["order", "order · 顺序容灾"],
    ["fast", "fast · 最低延迟 EWMA"],
    ["cheap", "cheap · 最低单价优先"],
    ["free-cheap", "free-cheap · 本地/免费优先"],
    ["fit", "fit · 最小够用窗口"],
    ["weight", "weight · 平滑加权轮询"],
    ["rotate", "rotate · 均匀轮询"],
  ];
  const groupsSec = `<div class="item spine-sec">
    <div class="row spine-head">${ico("workflow", 16)}<b class="grow">智能路由组与决策溯源 (${groups.length} 组)</b></div>
    ${
      groups.length
        ? `<div class="spine-list">${groups
            .map(
              (g) =>
                `<div class="spine-row"><div class="row"><div class="grow cut"><b>group/${esc(g.id)}</b>${g.name && g.name !== g.id ? ` <small class="dim" style="display:inline">${esc(g.name)}</small>` : ""}<div class="why-chips"><span class="badge ok">${esc(g.routing)}</span><span class="mtag">粘性: ${esc(g.stays || "session")}</span>${(g.models || []).map((m) => `<span class="mtag">${esc(m)}</span>`).join("")}</div></div><button type="button" class="ghost sm spine-grp-use" data-id="native:group/${esc(g.id)}">选用</button><button type="button" class="icon danger spine-grp-rm" data-id="${esc(g.id)}" title="删除路由组">${ico("trash-2", 14)}</button></div></div>`,
            )
            .join("")}</div>`
        : '<div class="empty">暂无自定义路由组，可组合多供应商模型实现自动故障切换与会话粘性。</div>'
    }
    <form class="spine-grp-form">
      <div class="subhead"><b>新建路由组</b></div>
      <div class="row spine-form-row wrap">
        <input class="spine-grp-name" placeholder="路由组 ID（如 fast）" style="width:150px">
        <select class="spine-grp-routing">${strategies.map(([k, l]) => `<option value="${k}">${esc(l)}</option>`).join("")}</select>
        <input class="spine-grp-models grow" placeholder="成员 provider/model（逗号分隔，如 ollama/qwen2.5-coder:7b,deepseek/deepseek-chat）">
        <button type="submit" class="primary sm">${ico("plus", 12)} 新建路由组</button>
      </div>
    </form>
    <div class="subhead row"><b class="grow">最近路由请求与 route_id 溯源 (${routes.length})</b></div>
    ${
      routes.length
        ? `<div class="spine-list">${routes
            .slice(0, 8)
            .map(
              (rt) =>
                `<div class="spine-row row"><div class="grow cut"><code>${esc(rt.route_id)}</code> <small style="display:inline">${esc(rt.requested_model || "—")} → <b>${esc(rt.served_provider ? rt.served_provider + "/" + rt.served_model : rt.served_model || "—")}</b></small><small>${esc(rt.status)} · ${rt.latency_ms != null ? fmt(Math.round(rt.latency_ms)) + "ms" : "—"} · ${fmtUsd(rt.cost_usd)}${rt.redactions_count ? " · 脱敏 " + rt.redactions_count : ""}</small></div><button type="button" class="ghost sm spine-route-btn" data-route="${esc(rt.route_id)}">溯源</button></div>`,
            )
            .join("")}</div>`
        : '<div class="empty">暂无最近 7 天请求路由记录</div>'
    }
    ${
      spineRouteDetail
        ? `<div class="spine-trace-box">
            <div class="row"><b>路由决策解释 · <code>${esc(spineRouteDetail.route_id)}</code></b><span class="badge">${esc(spineRouteDetail.strategy || "order")}</span><span class="grow"></span><button type="button" class="ghost sm spine-trace-close">收起</button></div>
            <small>请求模型: <b>${esc(spineRouteDetail.requested_model || "—")}</b>${spineRouteDetail.resolved_group ? ` (路由组 group/${esc(spineRouteDetail.resolved_group)})` : ""}${spineRouteDetail.total_ms != null ? ` · 总耗时 ${fmt(Math.round(spineRouteDetail.total_ms))}ms` : ""}</small>
            ${
              spineRouteDetail.winner
                ? `<div class="spine-trace-win">✓ 胜出线路: <b>${esc(spineRouteDetail.winner.candidate_id)}</b> (${esc(spineRouteDetail.winner.protocol)} · ${esc(spineRouteDetail.winner.api_base)})${spineRouteDetail.winner.reason ? " · " + esc(spineRouteDetail.winner.reason) : ""}</div>`
                : ""
            }
            ${
              (spineRouteDetail.attempts || []).length
                ? `<div class="why-chips">${spineRouteDetail.attempts.map((a) => `<span class="mtag">${esc(a.candidate_id || a.provider_id || "attempt")}: ${esc(a.status || (a.ok ? "ok" : "failed"))}${a.latency_ms != null ? " " + Math.round(a.latency_ms) + "ms" : ""}${a.error ? " · " + esc(a.error) : ""}</span>`).join("")}</div>`
                : ""
            }
            ${
              (spineRouteDetail.skipped || []).length
                ? `<div class="why-chips">${spineRouteDetail.skipped.map((sk) => `<span class="badge warn">跳过 ${esc(sk.candidate_id || sk.provider_id || "?")}: ${esc(sk.reason)}${sk.detail ? " (" + esc(sk.detail) + ")" : ""}</span>`).join("")}</div>`
                : '<small class="dim">无被跳过或冷却的候选节点</small>'
            }
          </div>`
        : ""
    }
  </div>`;

  const sessHits = sessData?.hits || null;
  const sessList = sessData?.sessions || [];
  const sessionsSec = `<div class="item spine-sec">
    <div class="row spine-head">${ico("messages-square", 16)}<b class="grow">跨端会话中枢</b><span class="badge ok">fom · 始终开启</span></div>
    <small class="dim">外部 Agent 默认关闭，开启后仅本机只读检索（绝不自动扫描未授权目录）。</small>
    <div class="spine-perm-grid">
      ${extAgents
        .map(
          (ag) =>
            `<div class="spine-perm-chip"><span>${esc(ag)}</span><button type="button" class="toggle ${perms[ag] ? "on" : ""} spine-sess-perm" data-agent="${esc(ag)}"></button></div>`,
        )
        .join("")}
    </div>
    <form class="spine-sess-form row spine-form-row">
      <select class="spine-sess-agent">
        <option value="" ${!spineSessionAgent ? "selected" : ""}>全部已授权源</option>
        <option value="fom" ${spineSessionAgent === "fom" ? "selected" : ""}>fom</option>
        ${extAgents
          .filter((ag) => perms[ag])
          .map((ag) => `<option value="${esc(ag)}" ${spineSessionAgent === ag ? "selected" : ""}>${esc(ag)}</option>`)
          .join("")}
      </select>
      <input class="spine-sess-q grow" placeholder="输入关键词跨会话全文检索（留空列出最近会话）…" value="${esc(spineSessionQuery)}">
      <button type="submit" class="ghost sm">${ico("search", 13)} 检索</button>
    </form>
    ${sessData?.error ? `<small class="danger">${esc(sessData.error)}</small>` : ""}
    <div class="spine-list">
      ${
        sessHits
          ? sessHits
              .map(
                (h) =>
                  `<div class="spine-row spine-sess-open" data-ref="${esc(h.ref)}"><div class="row"><span class="mtag local">${esc(h.session?.agent || "")}</span><b class="grow cut">${esc(h.session?.title || h.ref)}</b><small>${esc((h.session?.updated_at || "").slice(0, 16).replace("T", " "))}</small></div><small class="dim">${esc(h.hit?.before || "")}<mark>${esc(h.hit?.match || "")}</mark>${esc(h.hit?.after || "")}</small></div>`,
              )
              .join("") || '<div class="empty">没有匹配的会话记录</div>'
          : sessList
              .map(
                (s) =>
                  `<div class="spine-row spine-sess-open" data-ref="${esc(s.ref)}"><div class="row"><span class="mtag local">${esc(s.agent)}</span><b class="grow cut">${esc(s.title || s.id)}</b><small>${esc((s.updated_at || "").slice(0, 16).replace("T", " "))}</small></div><small class="dim">${esc(s.cwd || "")}${s.model ? " · " + esc(s.model) : ""}${s.cost_usd != null ? " · " + fmtUsd(s.cost_usd) : ""}</small></div>`,
              )
              .join("") || '<div class="empty">暂无已授权会话记录</div>'
      }
    </div>
    ${
      spineSessionView
        ? `<div class="spine-sess-reader">
            <div class="row"><span class="badge ok">${esc(spineSessionView.ref)}</span><b class="grow cut">${esc(spineSessionView.session?.title || "")}</b><small>${fmt(spineSessionView.returned_messages)}/${fmt(spineSessionView.total_messages)} 条</small><button type="button" class="ghost sm spine-sess-close">关闭阅读</button></div>
            <pre>${esc(spineSessionView.formatted || "（空会话）")}</pre>
          </div>`
        : ""
    }
  </div>`;

  const modelOptGroups = (translationModels || [])
    .map(
      (grp) =>
        `<optgroup label="${esc(grp.group || grp.group_id || "")}">${(grp.items || [])
          .map(
            (it) =>
              `<option value="${esc(it.value)}" ${translationCfg.model_choice === it.value ? "selected" : ""}>${esc(it.label)}${it.detail ? " · " + esc(it.detail) : ""}</option>`,
          )
          .join("")}</optgroup>`,
    )
    .join("");
  const transSec = `<div class="item spine-sec">
    <div class="row spine-head">${ico("languages", 16)}<b class="grow">翻译服务</b><span class="status-pill ${translationCfg.translator_enabled ? "running" : "stopped"}">${translationCfg.translator_enabled ? "运行中" : "已停用"}</span></div>
    <small class="dim">多源机器翻译与思考过程（CoT）自动翻译。支持代码块与行内代码无损保护；<code>remote_data=false</code> 时自动拦截远端服务。</small>
    <div class="row spine-form-row wrap">
      <label class="dim">翻译服务</label>
      <select class="tr-service-sel">
        <option value="bing" ${translationCfg.service === "bing" ? "selected" : ""}>Bing</option>
        <option value="google" ${translationCfg.service === "google" ? "selected" : ""}>Google</option>
        <option value="model" ${translationCfg.service === "model" ? "selected" : ""}>所选模型</option>
      </select>
      <label class="dim">目标语言</label>
      <input class="tr-lang-inp" value="${esc(translationCfg.target_lang || "auto")}" placeholder="auto / zh-CN / en / ja" style="width:110px">
      <button type="button" class="primary sm tr-save-btn">${ico("check", 12)} 保存</button>
    </div>
    <div class="row spine-form-row wrap">
      <label class="dim">模型选择</label>
      <select class="tr-model-sel grow">${modelOptGroups || '<option value="aux">使用辅助模型</option><option value="main">使用主模型</option>'}</select>
      <label class="dim">推理等级</label>
      <select class="tr-effort-sel">
        <option value="default" ${translationCfg.reasoning_effort === "default" ? "selected" : ""}>默认</option>
        <option value="low" ${translationCfg.reasoning_effort === "low" ? "selected" : ""}>低</option>
        <option value="medium" ${translationCfg.reasoning_effort === "medium" ? "selected" : ""}>中</option>
        <option value="high" ${translationCfg.reasoning_effort === "high" ? "selected" : ""}>高</option>
      </select>
    </div>
    <div class="subhead"><b>包含的组件</b></div>
    <div class="spine-switches">
      <div class="spine-switch-item">
        <div class="grow">
          <div><b>翻译服务</b> <small class="dim" style="display:inline">(translator)</small></div>
          <label class="spine-check dim" style="margin-top:3px"><input type="checkbox" class="tr-auto-replies" ${translationCfg.auto_translate_replies ? "checked" : ""}> 外文回复自动附带译文</label>
        </div>
        <span class="status-pill ${translationCfg.translator_enabled ? "running" : "stopped"}">${translationCfg.translator_enabled ? "运行中" : "已停用"}</span>
        <button type="button" class="toggle ${translationCfg.translator_enabled ? "on" : ""} tr-comp-toggle" data-field="translator_enabled"></button>
      </div>
      <div class="spine-switch-item">
        <div class="grow">
          <div><b>思考过程机器翻译</b> <small class="dim" style="display:inline">(cot-translation)</small></div>
          <small class="dim">展开模型思考过程时自动翻译</small>
        </div>
        <span class="status-pill ${translationCfg.cot_translation_enabled ? "running" : "stopped"}">${translationCfg.cot_translation_enabled ? "运行中" : "已停用"}</span>
        <button type="button" class="toggle ${translationCfg.cot_translation_enabled ? "on" : ""} tr-comp-toggle" data-field="cot_translation_enabled"></button>
      </div>
    </div>
  </div>`;

  items.innerHTML = transSec + redactSec + gatewaySec + providersSec + groupsSec + sessionsSec;

  const saveTransPatch = async (patch, msg = "翻译配置已保存") => {
    try {
      const saved = await api("translation_config_set", patch);
      if (saved) translationCfg = { ...translationCfg, ...saved };
      toast(msg);
      await reloadFn();
    } catch (err) {
      toast(err.message);
    }
  };
  const trSaveBtn = items.querySelector(".tr-save-btn");
  if (trSaveBtn)
    trSaveBtn.onclick = () =>
      saveTransPatch({
        service: items.querySelector(".tr-service-sel")?.value || "bing",
        target_lang: items.querySelector(".tr-lang-inp")?.value.trim() || "auto",
        model_choice: items.querySelector(".tr-model-sel")?.value || "aux",
        reasoning_effort: items.querySelector(".tr-effort-sel")?.value || "default",
      });
  const trSvcSel = items.querySelector(".tr-service-sel");
  if (trSvcSel) trSvcSel.onchange = () => saveTransPatch({ service: trSvcSel.value }, `翻译服务已切换为 ${trSvcSel.value}`);
  const trModelSel = items.querySelector(".tr-model-sel");
  if (trModelSel) trModelSel.onchange = () => saveTransPatch({ model_choice: trModelSel.value });
  const trEffortSel = items.querySelector(".tr-effort-sel");
  if (trEffortSel) trEffortSel.onchange = () => saveTransPatch({ reasoning_effort: trEffortSel.value });
  const trAutoRep = items.querySelector(".tr-auto-replies");
  if (trAutoRep) trAutoRep.onchange = () => saveTransPatch({ auto_translate_replies: !!trAutoRep.checked });
  for (const tb of items.querySelectorAll(".tr-comp-toggle"))
    tb.onclick = () => {
      const fieldName = tb.dataset.field;
      saveTransPatch({ [fieldName]: !tb.classList.contains("on") });
    };

  const modeSel = items.querySelector(".spine-redact-mode");
  if (modeSel)
    modeSel.onchange = async () => {
      try {
        await api("spine_action", { action: "redaction_save", patch: { mode: modeSel.value } });
        toast(`隐私脱敏模式已设为 ${modeSel.value}`);
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  for (const tb of items.querySelectorAll(".spine-redact-toggle"))
    tb.onclick = async () => {
      try {
        const fieldName = tb.dataset.field;
        await api("spine_action", {
          action: "redaction_save",
          patch: { [fieldName]: !tb.classList.contains("on") },
        });
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  const prevBtn = items.querySelector(".redact-preview-btn");
  if (prevBtn)
    prevBtn.onclick = async () => {
      const inp = items.querySelector(".spine-redact-input");
      spineRedactSample = inp?.value || "";
      prevBtn.disabled = true;
      try {
        spineRedactResult = await api("spine_action", {
          action: "redaction_preview",
          text: spineRedactSample,
          config: eff,
        });
        await reloadFn();
      } catch (err) {
        toast(err.message);
        prevBtn.disabled = false;
      }
    };

  const gwToggle = items.querySelector(".spine-gw-toggle");
  if (gwToggle)
    gwToggle.onclick = async () => {
      gwToggle.disabled = true;
      try {
        if (gwRunning) {
          await api("spine_action", { action: "gateway_stop" });
          toast("内置网关已停止");
        } else {
          const portVal = items.querySelector(".spine-gw-port")?.value;
          const reqAuth = !!items.querySelector(".spine-gw-auth")?.checked;
          const info = await api("spine_action", {
            action: "gateway_start",
            port: portVal === "" ? 3426 : Number(portVal),
            require_auth: reqAuth,
          });
          toast(`内置网关已启动：${info.api_base || "127.0.0.1:" + info.port}`);
        }
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
        gwToggle.disabled = false;
      }
    };
  const gwCopy = items.querySelector(".spine-gw-copy");
  if (gwCopy) gwCopy.onclick = () => copyText(gwCopy.dataset.url, "已复制网关地址");
  const tokCopy = items.querySelector(".spine-token-copy");
  if (tokCopy && spineNewGateToken)
    tokCopy.onclick = () => copyText(spineNewGateToken.token, "已复制一次性访问密钥");
  const tokHide = items.querySelector(".spine-token-hide");
  if (tokHide)
    tokHide.onclick = async () => {
      spineNewGateToken = null;
      await reloadFn();
    };
  const gkAdd = items.querySelector(".spine-gk-add");
  if (gkAdd)
    gkAdd.onclick = async () => {
      gkAdd.disabled = true;
      try {
        const name = items.querySelector(".spine-gk-name")?.value.trim() || "local-client";
        const access = items.querySelector(".spine-gk-access")?.value || "full";
        const allowedRaw = items.querySelector(".spine-gk-models")?.value.trim() || "";
        const created = await api("spine_action", {
          action: "gateway_key_add",
          name,
          access,
          allowed_models: allowedRaw || null,
        });
        spineNewGateToken = created;
        toast(`已签发访问密钥 ${created.masked}`);
        await reloadFn();
      } catch (err) {
        toast(err.message);
        gkAdd.disabled = false;
      }
    };
  for (const rm of items.querySelectorAll(".spine-gk-rm"))
    rm.onclick = async () => {
      try {
        await api("spine_action", { action: "gateway_key_remove", id: rm.dataset.id });
        if (spineNewGateToken?.id === rm.dataset.id) spineNewGateToken = null;
        toast("已吊销访问密钥");
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };

  const presetSel = items.querySelector(".spine-preset-sel");
  if (presetSel)
    presetSel.onchange = () => {
      const opt = presetSel.selectedOptions[0];
      const envInp = items.querySelector(".spine-prov-env");
      const baseInp = items.querySelector(".spine-prov-base");
      if (envInp) envInp.value = opt?.dataset.env || "";
      if (baseInp) baseInp.placeholder = `自定义 api_base（留空用预设 ${opt?.dataset.base || ""}）`;
    };
  const provForm = items.querySelector(".spine-prov-form");
  if (provForm)
    provForm.onsubmit = async (e) => {
      e.preventDefault();
      try {
        const presetId = presetSel?.value || "openai";
        const apiKey = items.querySelector(".spine-prov-key")?.value.trim() || "";
        const keyEnv = items.querySelector(".spine-prov-env")?.value.trim() || "";
        const apiBase = items.querySelector(".spine-prov-base")?.value.trim() || "";
        const added = await api("spine_action", {
          action: "provider_add",
          preset_or_id: presetId,
          api_key: apiKey,
          api_key_env: keyEnv,
          api_base: apiBase,
        });
        toast(`已配置供应商 ${added.label}`);
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  for (const pt of items.querySelectorAll(".spine-prov-toggle"))
    pt.onclick = async () => {
      try {
        await api("spine_action", {
          action: "provider_toggle",
          id: pt.dataset.id,
          enabled: !pt.classList.contains("on"),
        });
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  for (const pb of items.querySelectorAll(".spine-prov-test"))
    pb.onclick = async () => {
      pb.disabled = true;
      try {
        const res = await api("spine_action", { action: "provider_test", id: pb.dataset.id });
        spineProbeNotes[pb.dataset.id] = res.ok
          ? `✓ 连通正常 · ${res.latency_ms}ms · 发现 ${res.models_found} 个模型`
          : `✗ 探测失败 (${res.latency_ms}ms)：${res.error || "未知错误"}`;
        toast(spineProbeNotes[pb.dataset.id]);
        await reloadFn();
      } catch (err) {
        toast(err.message);
        pb.disabled = false;
      }
    };
  for (const sb of items.querySelectorAll(".spine-prov-sync"))
    sb.onclick = async () => {
      sb.disabled = true;
      try {
        const res = await api("spine_action", { action: "provider_sync", id: sb.dataset.id });
        spineProbeNotes[sb.dataset.id] = `✓ 已同步 ${res.models_found} 个上游模型 (${res.latency_ms}ms)`;
        toast(spineProbeNotes[sb.dataset.id]);
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
        sb.disabled = false;
      }
    };
  for (const prm of items.querySelectorAll(".spine-prov-rm"))
    prm.onclick = async () => {
      try {
        await api("spine_action", { action: "provider_remove", id: prm.dataset.id });
        delete spineProbeNotes[prm.dataset.id];
        toast(`已移除供应商 ${prm.dataset.id}`);
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };

  const grpForm = items.querySelector(".spine-grp-form");
  if (grpForm)
    grpForm.onsubmit = async (e) => {
      e.preventDefault();
      try {
        const name = items.querySelector(".spine-grp-name")?.value.trim() || "";
        const routing = items.querySelector(".spine-grp-routing")?.value || "order";
        const modelsRaw = items.querySelector(".spine-grp-models")?.value.trim() || "";
        if (!name || !modelsRaw) return toast("请填写路由组 ID 与至少一个成员模型");
        const g = await api("spine_action", {
          action: "group_add",
          name,
          routing,
          models: modelsRaw.split(",").map((s) => s.trim()).filter(Boolean),
        });
        toast(`已创建路由组 ${g.ref}`);
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  for (const gu of items.querySelectorAll(".spine-grp-use"))
    gu.onclick = () => action("pickmodel", gu.dataset.id);
  for (const grm of items.querySelectorAll(".spine-grp-rm"))
    grm.onclick = async () => {
      try {
        await api("spine_action", { action: "group_remove", id: grm.dataset.id });
        toast(`已移除路由组 group/${grm.dataset.id}`);
        await syncModels().catch(() => {});
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  for (const rb of items.querySelectorAll(".spine-route-btn"))
    rb.onclick = async () => {
      rb.disabled = true;
      try {
        const detail = await api("spine_action", {
          action: "route_inspect",
          route_id: rb.dataset.route,
        });
        if (!detail) toast("该请求未记录多候选路由轨迹");
        spineRouteDetail = detail;
        await reloadFn();
      } catch (err) {
        toast(err.message);
        rb.disabled = false;
      }
    };
  const traceClose = items.querySelector(".spine-trace-close");
  if (traceClose)
    traceClose.onclick = async () => {
      spineRouteDetail = null;
      await reloadFn();
    };

  for (const sp of items.querySelectorAll(".spine-sess-perm"))
    sp.onclick = async () => {
      try {
        const ag = sp.dataset.agent;
        const nextOn = !sp.classList.contains("on");
        await api("spine_action", {
          action: "sessions_permission",
          agents: [ag],
          enabled: nextOn,
        });
        if (!nextOn && spineSessionAgent === ag) spineSessionAgent = "";
        toast(`${ag} 本机只读检索已${nextOn ? "开启" : "关闭"}`);
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  const sessForm = items.querySelector(".spine-sess-form");
  if (sessForm)
    sessForm.onsubmit = async (e) => {
      e.preventDefault();
      spineSessionAgent = items.querySelector(".spine-sess-agent")?.value || "";
      spineSessionQuery = items.querySelector(".spine-sess-q")?.value || "";
      await reloadFn();
    };
  for (const row of items.querySelectorAll(".spine-sess-open"))
    row.onclick = async () => {
      try {
        spineSessionView = await api("spine_action", {
          action: "sessions_show",
          ref: row.dataset.ref,
          find: spineSessionQuery.trim() || null,
          max_chars: 12000,
        });
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  const sessClose = items.querySelector(".spine-sess-close");
  if (sessClose)
    sessClose.onclick = async () => {
      spineSessionView = null;
      await reloadFn();
    };
}
async function hydrate(el, p) {
  el.innerHTML = p.blocks
    .map((b, i) => `<div class="block" data-index="${i}"></div>`)
    .join("");
  await Promise.all(
    [...el.children].map(async (block, i) => {
      let b = p.blocks[i],
        k = b.type,
        key = p.id + "/" + b.key;
      if (k === "feed") {
        async function feed() {
          let info = await api("feed", { id: p.plugin, key: b.key });
          block.innerHTML =
            `<div class="row"><b class="grow">${esc(b.title || b.key)}</b><button class="icon" title="刷新外部数据">${ico("refresh-cw")}</button></div>` +
            (info.rows
              .map(
                (r) =>
                  `<div class="item"><b>${esc(r.title)}</b><p>${esc(r.text)}</p>${r.prompt ? btn("insert", "arrow-up", "插入草稿", "ghost", "插入草稿", r.prompt) : ""}</div>`,
              )
              .join("") ||
              `<div class="item">等待本地数据<small>${esc(info.path)}</small></div>`);
          block.querySelector("button").onclick = feed;
        }
        await feed();
      }
      if (k === "text") block.innerHTML = `<p>${esc(b.text)}</p>`;
      if (k === "title") block.innerHTML = `<h3>${esc(b.text)}</h3>`;
      if (k === "clock")
        block.innerHTML = `<div class="clock">${new Date().toLocaleTimeString()}</div>`;
      if (k === "prompt")
        block.innerHTML = btn(
          "insert",
          "arrow-up",
          b.label,
          "wide ghost",
          b.label,
          b.text,
        );
      if (k === "note") {
        block.innerHTML = `<textarea class="note" placeholder="${esc(b.placeholder)}"></textarea><div class="row"><small class="grow">本地保存</small><button class="ghost">插入草稿</button></div>`;
        let note = block.querySelector("textarea");
        note.value = S.notes[key] || "";
        block.querySelector("button").onclick = () => insert(note.value);
        note.oninput = () => {
          S.notes[key] = note.value;
          let info = block.querySelector("small");
          info.textContent = "保存中";
          const arg = { key, root: S.root, value: note.value };
          saving = saving
            .then(() => api("note", arg))
            .then(() => (info.textContent = "已保存"))
            .catch((e) => toast(e.message));
        };
      }
      if (!["tasks", "tools", "memory", "usage", "runs", "spine"].includes(k)) return;
      const fields = {
        tasks: "新建任务标题",
        tools: "搜索工具 / MCP / Skill",
        memory: "查找全局或项目记忆",
      };
      const panelTitles = {
        tasks: "任务 DAG 与验证",
        tools: "能力中心",
        memory: "知识库与记忆",
        usage: "上下文、快照与基准",
        runs: "最近 60 次运行",
        spine: "模型中枢 · 供应商 / 路由 / 网关 / 脱敏 / 会话",
      };
      block.innerHTML = `<div class="row"><b class="grow">${panelTitles[k]}</b>${k === "memory" ? '<button class="ghost sm add">添加</button>' : ""}${k === "usage" ? `<button class="ghost sm snap-btn">${ico("bookmark", 13)} 快照</button>` : ""}<button class="icon reload" title="刷新">${ico("refresh-cw")}</button></div>${
        fields[k]
          ? `<form class="block-form"><input placeholder="${fields[k]}"><button class="ghost">${ico(k === "tasks" ? "plus" : "search")}</button></form>${
              k === "tasks"
                ? `<details class="dag-extra"><summary class="dim">可选：依赖任务与验证命令</summary><input class="dag-deps wide" placeholder="depends_on 任务 ID（逗号分隔）"><input class="dag-verify wide" placeholder="verifier 命令（如 python -m unittest）"></details>`
                : ""
            }`
          : ""
      }<div class="items"></div>`;
      let items = block.querySelector(".items"),
        field = block.querySelector("form input");
      async function load() {
        if (k === "spine") {
          await loadSpinePanel(items, load);
          return;
        }
        if (k === "usage") {
          const [d, meter, cpData, gcData, limb, spineUsage] = await Promise.all([
            api("usage", ""),
            api("context_meter", { chat_id: active }).catch(() => null),
            api("checkpoints").catch(() => ({ checkpoints: [], side_effects: [] })),
            api("epoch_gc_status").catch(() => ({ active_count: 0, total_count: 0, by_category: {} })),
            api("limb_status").catch(() => null),
            api("spine_usage", { window: spineUsageWin }).catch(() => null),
          ]);
          const utilPct =
            meter && meter.utilization != null
              ? Math.min(100, Math.round(meter.utilization * 100))
              : 0;
          const hitPct =
            meter && meter.cache_hit_rate != null
              ? Math.round(meter.cache_hit_rate * 100) + "%"
              : "—";
          const meterHtml = meter
            ? `<div class="item meter-card"><div class="row"><b class="grow">当前会话上下文</b><small>${esc(meter.model || "空闲")}</small></div><div class="meter-bar"><i style="width:${utilPct}%"></i></div><div class="row meter-stats"><small>${fmt(meter.context_tokens)} / ${fmt(meter.context_window)} tok${meter.utilization != null ? " (" + utilPct + "%)" : ""}</small><span class="grow"></span><small>缓存命中 ${hitPct}</small></div><div class="row meter-stats"><small>费用 ${fmtUsd(meter.cost_usd)}</small><span class="grow"></span><small>输入 ${fmt(meter.input_tokens)} · 输出 ${fmt(meter.output_tokens)}</small></div></div>`
            : "";
          const cps = cpData.checkpoints || [];
          const ses = cpData.side_effects || [];
          const cpHtml = `<div class="subhead row"><b class="grow">文件快照 (${cps.length})</b><button class="ghost sm cp-create">${ico("plus", 12)} 创建快照</button></div>${
            cps
              .slice(0, 8)
              .map(
                (cp) =>
                  `<div class="item cp-row row"><div class="grow cut"><b>${esc(cp.label)}</b><small>${esc(cp.id)} · ${fmt(cp.file_count)} 文件</small></div><button class="ghost sm cp-rollback" data-cp="${esc(cp.id)}">${ico("rotate-ccw", 12)} 回滚</button></div>`,
              )
              .join("") || '<div class="empty">暂无文件快照</div>'
          }`;
          const irrev = ses.filter((s) => !s.reversible);
          const seHtml = `<div class="subhead row"><b class="grow">外部副作用账本 (${ses.length})</b>${irrev.length ? `<span class="badge warn">${irrev.length} 不可逆</span>` : ""}</div>${
            ses
              .slice(-8)
              .reverse()
              .map(
                (se) =>
                  `<div class="item se-row"><div class="row"><span class="badge ${se.reversible ? "" : "warn"}">${se.reversible ? "可逆" : "不可逆"}</span><b class="cut grow">${esc(se.kind)}</b></div><small>${esc(se.target)}${se.detail ? " · " + esc(se.detail) : ""}</small></div>`,
              )
              .join("") || '<div class="empty">暂无副作用记录</div>'
          }`;
          const frictions = (limb && limb.frictions) || [];
          const gcArchives = ((limb && limb.epoch_gc && limb.epoch_gc.archives) || []).filter((a) => !a.restored_at);
          const evalHtml = `<div class="subhead row"><b class="grow">Eval 与 Regret 台账</b><button class="ghost sm run-eval-btn">${ico("flask-conical", 12)} 运行离线基准</button></div><div class="item"><div class="row"><small class="grow">活跃 Regret：${fmt(gcData.active_count)} / ${fmt(gcData.total_count)}</small>${Object.entries(gcData.by_category || {}).map(([cat, stat]) => `<span class="mtag">${esc(cat)} ${stat.active}</span>`).join("")}</div><div class="row limb-actions"><small class="grow">运行摩擦聚类：${fmt(frictions.length)}</small><button class="ghost sm limb-reflect-btn">${ico("brain", 12)} 自省诊断</button><button class="ghost sm limb-gc-btn">${ico("refresh-cw", 12)} 换模减法审计</button></div><div class="limb-out"></div>${gcArchives.length ? `<div class="limb-archives">${gcArchives.slice(-4).reverse().map((a) => `<div class="row"><small class="grow cut">${esc(a.archive_id)} · ${(a.patch_ids || []).length} 项</small><button class="ghost sm limb-gc-restore" data-archive="${esc(a.archive_id)}">恢复</button></div>`).join("")}</div>` : ""}<div class="eval-out"></div></div>`;
          const suTot = spineUsage?.totals || {};
          const suWins = [
            ["today", "今日"],
            ["7d", "7天"],
            ["30d", "30天"],
            ["all", "全部"],
          ];
          const spineLedgerHtml = spineUsage
            ? `<div class="subhead row"><b class="grow">请求级用量台账 (Spine Usage Ledger)</b><button class="ghost sm spine-csv-btn">${ico("copy", 12)} 复制 CSV</button></div><div class="item spine-usage-card"><div class="row spine-win-tabs">${suWins.map(([wk, wl]) => `<button type="button" class="ghost sm spine-win-btn ${spineUsageWin === wk ? "active" : ""}" data-win="${wk}">${wl}</button>`).join("")}</div><div class="row meter-stats"><small>请求 ${fmt(spineUsage.requests)}（成功 ${fmt(spineUsage.succeeded)}）</small><span class="grow"></span><small>费用 ${fmtUsd(suTot.cost_usd)}</small></div><div class="row meter-stats"><small>输入 ${fmt(suTot.input_tokens)} · 缓存 ${fmt(suTot.cached_tokens)} · 输出 ${fmt(suTot.output_tokens)}</small></div><div class="row meter-stats"><small>出境脱敏 ${fmt(suTot.redactions_count)} 处</small><span class="grow"></span><small>均延 ${spineUsage.avg_latency_ms != null ? fmt(Math.round(spineUsage.avg_latency_ms)) + "ms" : "—"}</small></div>${
                (spineUsage.by_provider || []).length
                  ? `<div class="spine-breakdown">${(spineUsage.by_provider || []).slice(0, 5).map((bp) => `<div class="row"><small class="grow cut">供应商 · <b>${esc(bp.provider || "direct")}</b> (${fmt(bp.requests)})</small><small>${fmtUsd(bp.cost_usd)}</small></div>`).join("")}${(spineUsage.by_model || []).slice(0, 5).map((bm) => `<div class="row"><small class="grow cut">${esc(bm.model || "unknown")} (${fmt(bm.requests)})</small><small>${fmt((bm.input_tokens || 0) + (bm.output_tokens || 0))} tok</small></div>`).join("")}</div>`
                  : '<small class="dim">当前时间窗口暂无请求记录</small>'
              }</div>`
            : "";
          items.innerHTML =
            meterHtml +
            spineLedgerHtml +
            '<div class="metric">' +
            [
              ["运行次数", d.runs],
              ["工具调用", d.totals?.tool_calls],
              ["输入 Token", d.totals?.input_tokens],
              ["输出 Token", d.totals?.output_tokens],
              ["缓存 Token", d.totals?.cached_tokens],
              ["有用量记录", d.with_usage],
            ]
              .map(
                ([l, v]) =>
                  `<div class="item"><small>${l}</small><b>${fmt(v)}</b></div>`,
              )
              .join("") +
            "</div>" +
            cpHtml +
            seHtml +
            evalHtml;
          const createBtn = items.querySelector(".cp-create");
          for (const wb of items.querySelectorAll(".spine-win-btn"))
            wb.onclick = async () => {
              spineUsageWin = wb.dataset.win;
              await load();
            };
          const csvBtn = items.querySelector(".spine-csv-btn");
          if (csvBtn)
            csvBtn.onclick = async () => {
              csvBtn.disabled = true;
              try {
                const res = await api("spine_usage", { window: spineUsageWin, csv: true });
                copyText(res.csv || "", `已复制 CSV（${fmt(res.requests)} 条请求记录）`);
              } catch (err) {
                toast(err.message);
              } finally {
                csvBtn.disabled = false;
              }
            };
          if (createBtn)
            createBtn.onclick = () =>
              ask(
                "创建文件快照",
                "为当前工作区创建一个内容寻址快照（不包含 .fom / .git）。",
                async (label) => {
                  await api("checkpoint_create", { label: label || "manual snapshot" });
                  toast("已创建文件快照");
                  await load();
                },
                "manual snapshot",
              );
          for (const rb of items.querySelectorAll(".cp-rollback"))
            rb.onclick = () =>
              ask(
                "回滚文件快照",
                `确定将工作区文件回滚到快照 ${rb.dataset.cp}？此操作会覆盖后续改动。`,
                async () => {
                  const res = await api("checkpoint_rollback", { id: rb.dataset.cp });
                  toast(
                    `已回滚：恢复 ${res.result.restored.length} 个，移除 ${res.result.removed.length} 个`,
                  );
                  await load();
                },
                null,
              );
          const evalBtn = items.querySelector(".run-eval-btn");
          if (evalBtn)
            evalBtn.onclick = async () => {
              evalBtn.disabled = true;
              const out = items.querySelector(".eval-out");
              out.innerHTML = '<small class="pulse">正在运行离线基准…</small>';
              try {
                const res = await api("run_evals", { suite: "all", save_report: true });
                out.innerHTML = `<div class="eval-res"><div class="row"><b>均分 ${fmt(res.avg_score)}</b><span class="badge ${res.passed ? "ok" : "warn"}">${res.passed_suites}/${res.suite_count} 通过</span><small>${fmt(res.elapsed_s)}s</small></div>${(res.suites || []).map((st) => `<div class="row"><small class="grow">${esc(st.suite)}</small><span class="badge ${st.passed ? "ok" : "warn"}">${st.score}</span></div>`).join("")}</div>`;
                toast(`离线基准完成：均分 ${res.avg_score}`);
              } catch (err) {
                out.innerHTML = `<small class="danger">${esc(err.message)}</small>`;
              } finally {
                evalBtn.disabled = false;
              }
            };
          const limbOut = items.querySelector(".limb-out");
          const reflectBtn = items.querySelector(".limb-reflect-btn");
          if (reflectBtn && limbOut)
            reflectBtn.onclick = async () => {
              reflectBtn.disabled = true;
              limbOut.innerHTML = '<small class="pulse">正在诊断运行摩擦…</small>';
              try {
                const res = await api("limb_action", { action: "reflect" });
                const list = res.proposals || res.candidates || res.suggestions || [];
                limbOut.innerHTML = list.length
                  ? `<div class="limb-list">${list.slice(0, 6).map((p) => `<div class="row"><span class="mtag">${esc(p.kind || p.action || p.type || "提案")}</span><small class="grow">${esc(p.title || p.reason || (p.diagnosis && (p.diagnosis.explanation || p.diagnosis.stage)) || p.target || p.id || "")}</small></div>`).join("")}</div>`
                  : `<small>未发现需要新增改进的摩擦候选（聚类 ${fmt((res.frictions || frictions).length)}）。</small>`;
                toast(`自省诊断完成：${list.length} 条建议`);
              } catch (err) {
                limbOut.innerHTML = `<small class="danger">${esc(err.message)}</small>`;
              } finally {
                reflectBtn.disabled = false;
              }
            };
          const gcBtn = items.querySelector(".limb-gc-btn");
          if (gcBtn && limbOut)
            gcBtn.onclick = async () => {
              gcBtn.disabled = true;
              limbOut.innerHTML = '<small class="pulse">正在执行换模减法审计…</small>';
              try {
                const res = await api("limb_action", { action: "epoch_gc_audit" });
                const rc = res.retire_candidates || [];
                const kp = res.keep || [];
                const pr = res.protected || [];
                const ids = rc.map((r) => r.id).filter(Boolean);
                limbOut.innerHTML = `<div class="limb-list"><div class="row"><span class="badge ${rc.length ? "warn" : "ok"}">可停用 ${rc.length}</span><span class="badge">保留 ${kp.length}</span><span class="badge">保护 ${pr.length}</span>${ids.length ? `<button class="ghost sm limb-gc-retire">归档停用</button>` : ""}</div></div>`;
                const retireBtn = limbOut.querySelector(".limb-gc-retire");
                if (retireBtn)
                  retireBtn.onclick = async () => {
                    retireBtn.disabled = true;
                    try {
                      const out = await api("limb_action", { action: "epoch_gc_retire", patch_ids: ids, reason: "desktop epoch gc" });
                      toast(`已归档停用 ${(out.retired_ids || []).length} 项`);
                      await load();
                    } catch (err) {
                      toast(err.message);
                      retireBtn.disabled = false;
                    }
                  };
              } catch (err) {
                limbOut.innerHTML = `<small class="danger">${esc(err.message)}</small>`;
              } finally {
                gcBtn.disabled = false;
              }
            };
          for (const rb of items.querySelectorAll(".limb-gc-restore"))
            rb.onclick = async () => {
              rb.disabled = true;
              try {
                await api("limb_action", { action: "epoch_gc_restore", archive_id: rb.dataset.archive });
                toast(`已恢复归档 ${rb.dataset.archive}`);
                await load();
              } catch (err) {
                toast(err.message);
                rb.disabled = false;
              }
            };
          return;
        }
        if (k === "tasks") {
          const graph = await api("task_graph", {});
          const sum = graph.summary || {};
          const readySet = new Set(graph.ready || []);
          const list = graph.tasks || [];
          const bar = `<div class="row dag-summary"><span class="badge">总计 ${fmt(sum.total || list.length)}</span><span class="badge ok">就绪 ${fmt(sum.ready_count ?? readySet.size)}</span><span class="badge">已验证 ${fmt(sum.counts?.verified || 0)}</span>${(sum.blocked_edges || []).length ? `<span class="badge warn">阻塞 ${sum.blocked_edges.length}</span>` : ""}</div>`;
          items.innerHTML =
            bar +
            (list
              .map((o) => {
                const deps = o.depends_on || [];
                const vs = o.verifier_spec || {};
                const hasSpec = vs && Object.keys(vs).length > 0;
                const statusCls =
                  o.status === "verified"
                    ? "ok"
                    : o.status === "needs_revision"
                      ? "warn"
                      : "";
                return `<div class="item task-card"><div class="row"><b class="grow cut">${esc(o.title)}</b><span class="badge ${statusCls}">${esc(o.status)}</span>${readySet.has(o.id) ? '<span class="mtag local">就绪</span>' : ""}</div><small>${esc(o.id)}</small>${deps.length ? `<div class="why-chips">${deps.map((dep) => `<span class="mtag">依赖 ${esc(dep)}</span>`).join("")}</div>` : ""}${hasSpec ? `<small class="verify-preview">${ico("badge-check", 12)} 验证：${esc(vs.type || "command")} ${esc(vs.command || vs.path || "")}</small>` : ""}${o.handoff ? `<p>${esc(o.handoff)}</p>` : ""}<div class="row task-actions">${btn("insert", "arrow-up", "带入对话", "ghost sm", "插入任务", o.title + "\n" + (o.description || ""))}<button class="ghost sm bind-verify" data-task="${esc(o.id)}" data-cmd="${esc(vs.command || "")}">${ico("workflow", 12)} 绑定验证</button>${hasSpec ? `<button class="primary sm run-verify" data-task="${esc(o.id)}" ${o.status === "submitted" ? "" : 'disabled title="任务提交（submitted）后可运行验证"'}>${ico("check", 12)} 运行验证</button>` : ""}</div></div>`;
              })
              .join("") || '<div class="empty">暂无记录</div>');
          for (const bv of items.querySelectorAll(".bind-verify"))
            bv.onclick = () =>
              ask(
                "绑定验证命令",
                `为任务 ${bv.dataset.task} 设置 command 类型 verifier_spec。`,
                async (cmd) => {
                  if (!cmd) return;
                  await api("set_verifier", {
                    task_id: bv.dataset.task,
                    verifier_spec: { type: "command", command: cmd },
                  });
                  toast("已绑定验证命令");
                  await load();
                },
                bv.dataset.cmd || "",
              );
          for (const rv of items.querySelectorAll(".run-verify"))
            rv.onclick = async () => {
              rv.disabled = true;
              try {
                const res = await api("run_verify", { task_id: rv.dataset.task });
                toast(
                  `${res.passed ? "验证通过" : "验证未通过"} · ${res.evidence || ""}`,
                );
                await load();
              } catch (err) {
                toast(err.message);
              } finally {
                rv.disabled = false;
              }
            };
          return;
        }
        if (k === "tools") {
          const [cap, limb] = await Promise.all([
            api("capabilities", { query: field?.value || "" }),
            api("limb_status").catch(() => null),
          ]);
          const toolsHtml =
            `<div class="subhead"><b>内置与项目工具 (${(cap.tools || []).length})</b></div>` +
            ((cap.tools || [])
              .map(
                (o) =>
                  `<details class="item"><summary><b>${esc(o.title)}</b> <span class="badge ${o.availability?.available ? "ok" : ""}">${o.availability?.available ? "已登记" : "未探测到"}</span></summary><p>${esc(o.summary)}</p><small>${esc(o.when_to_use)}</small>${btn("insert", "arrow-up", "带入对话", "ghost sm", "插入工具", "请使用 " + o.name + "，")}</details>`,
              )
              .join("") || '<div class="empty">暂无工具</div>');
          const artTools = (limb && limb.artifact_tools) || [];
          const toolStats = (limb && limb.tool_stats) || {};
          const hasTableOutline = artTools.some((a) => a.name === "table-outline");
          const artToolsHtml =
            `<div class="subhead row"><b class="grow">自锻可执行工具 (${artTools.length})</b>${hasTableOutline ? "" : `<button class="ghost sm limb-forge-table">${ico("plus", 12)} 生成表格结构分析器</button>`}</div>` +
            (artTools
              .map((a) => {
                const vers = a.versions || [];
                const latest = vers[vers.length - 1] || {};
                const activeVer = a.adopted ? vers.find((v) => v.version === a.adopted) || latest : latest;
                const spec = activeVer.tool_spec || {};
                const verOk = !!(activeVer.verification && activeVer.verification.ok);
                const isStale = !!(a.adopted_stale || latest.stale);
                const stat = toolStats["tool:" + a.name];
                const latestVerOk = !!(latest.verification && latest.verification.ok);
                const canAdopt = !!(latest.version && !latest.stale && latestVerOk && latest.version !== a.adopted);
                const canRollback = !!(a.adopted && vers.some((v) => v.version !== a.adopted && v.ever_adopted && !v.stale));
                const rateTxt = stat && stat.calls ? `${stat.calls} 次 · ${Math.round((stat.success_rate || 0) * 100)}%` : "未调用";
                return `<div class="item limb-card"><div class="row"><b class="grow cut">${esc(a.name)}</b><span class="mtag">${esc(a.adopted || latest.version || "—")}</span></div><div class="why-chips">${verOk ? '<span class="badge ok">已验证</span>' : ""}${spec.readonly ? '<span class="badge">只读</span>' : ""}${isStale ? '<span class="badge warn">已过期</span>' : ""}<span class="mtag">${esc(rateTxt)}</span></div>${activeVer.summary ? `<small>${esc(activeVer.summary)}</small>` : ""}<div class="row limb-btn-row"><button class="ghost sm limb-art-act" data-act-name="verify_artifact" data-name="${esc(a.name)}" data-ver="${esc(latest.version || "")}">验证</button><button class="ghost sm limb-art-act" data-act-name="adopt_artifact" data-name="${esc(a.name)}" data-ver="${esc(latest.version || "")}" ${canAdopt ? "" : "disabled"}>采用</button><button class="ghost sm limb-art-act" data-act-name="rollback_artifact" data-name="${esc(a.name)}" ${canRollback ? "" : "disabled"}>回退</button></div></div>`;
              })
              .join("") || '<div class="empty">暂无自锻工具制品</div>');
          const reflexes = (limb && limb.reflexes) || [];
          const reflexHtml =
            `<div class="subhead"><b>条件反射 (${reflexes.length})</b></div>` +
            (reflexes
              .map(
                (r) =>
                  `<div class="item limb-card"><div class="row"><div class="grow cut"><b>${esc(r.title || r.id)}</b><div class="why-chips"><span class="mtag">${esc(r.event)}</span><span class="mtag">${esc(r.effect)}</span><span class="badge">${esc(r.category || "env_fact")}</span><span class="badge ${Number(r.trust_level || 0) >= 3 ? "ok" : ""}">${esc(r.origin || "user")}</span></div></div><button class="toggle ${r.enabled ? "on" : ""} limb-reflex-toggle" data-id="${esc(r.id)}"></button></div></div>`,
              )
              .join("") || '<div class="empty">暂无条件反射</div>');
          const reranker = limb && limb.reranker;
          const rerankerHtml = reranker
            ? `<div class="subhead"><b>排序覆盖层</b></div><div class="item limb-card"><div class="row"><div class="grow cut"><b>Catalog Reranker</b><small>${esc(reranker.category || "model_workaround")} · ${esc(reranker.trained_at || "")}</small></div><span class="badge ${reranker.enabled ? "ok" : ""}">${reranker.enabled ? "已启用" : "已停用"}</span><button class="toggle ${reranker.enabled ? "on" : ""} limb-reranker-toggle"></button></div></div>`
            : "";
          const mcpServers = cap.mcp_servers || [];
          const mcpTools = cap.mcp_tools || [];
          const mcpHtml =
            `<div class="subhead"><b>MCP Servers (${mcpServers.length})</b></div>` +
            ((cap.mcp_errors || []).map((e) => `<div class="item danger"><small>${esc(e)}</small></div>`).join("")) +
            (mcpServers
              .map(
                (sv) =>
                  `<div class="item row"><div class="grow"><b>${esc(sv.name)}</b><small>${esc(sv.transport)} · ${esc(sv.scope)}</small></div><span class="badge">${mcpTools.filter((t) => t.server === sv.name).length} 工具</span></div>`,
              )
              .join("") || '<div class="empty">未配置 MCP Server</div>') +
            mcpTools
              .map(
                (t) =>
                  `<details class="item"><summary><b>${esc(t.server)}/${esc(t.name)}</b> <span class="mtag">${esc(t.transport)}</span></summary><p>${esc(t.description || "")}</p>${(t.arg_names || []).length ? `<small>参数：${esc(t.arg_names.join(", "))}</small>` : ""}</details>`,
              )
              .join("");
          const skills = cap.skills || [];
          const skillsHtml =
            `<div class="subhead"><b>Skills 与预设 (${skills.length})</b></div>` +
            (skills
              .map(
                (sk) =>
                  `<div class="item"><div class="row"><b class="grow cut">${esc(sk.name)}</b><span class="mtag">${esc(sk.scope)}</span></div><small>${esc(sk.description || sk.path)}</small></div>`,
              )
              .join("") || '<div class="empty">暂无 Skills</div>');
          items.innerHTML = toolsHtml + artToolsHtml + reflexHtml + rerankerHtml + mcpHtml + skillsHtml;
          const forgeBtn = items.querySelector(".limb-forge-table");
          if (forgeBtn)
            forgeBtn.onclick = async () => {
              forgeBtn.disabled = true;
              try {
                await api("limb_action", { action: "forge_table", name: "table-outline" });
                toast("已生成 table-outline 候选工具");
                await load();
              } catch (err) {
                toast(err.message);
                forgeBtn.disabled = false;
              }
            };
          for (const ab of items.querySelectorAll(".limb-art-act"))
            ab.onclick = async () => {
              ab.disabled = true;
              try {
                const payload = { action: ab.dataset.actName, name: ab.dataset.name };
                if (ab.dataset.ver) payload.version = ab.dataset.ver;
                const res = await api("limb_action", payload);
                if (ab.dataset.actName === "verify_artifact") toast(res.ok ? "探针验证通过" : "探针验证未通过");
                else if (ab.dataset.actName === "adopt_artifact") toast(`已采用 ${res.version || ab.dataset.name}`);
                else toast(`已回退 ${ab.dataset.name}`);
                await load();
              } catch (err) {
                toast(err.message);
                ab.disabled = false;
              }
            };
          for (const rt of items.querySelectorAll(".limb-reflex-toggle"))
            rt.onclick = async () => {
              try {
                await api("limb_action", { action: "toggle_reflex", id: rt.dataset.id, enabled: !rt.classList.contains("on") });
                await load();
              } catch (err) {
                toast(err.message);
              }
            };
          const rrBtn = items.querySelector(".limb-reranker-toggle");
          if (rrBtn)
            rrBtn.onclick = async () => {
              try {
                await api("limb_action", { action: "toggle_reranker", enabled: !rrBtn.classList.contains("on") });
                await load();
              } catch (err) {
                toast(err.message);
              }
            };
          return;
        }
        if (k === "memory") {
          const tabBar = `<div class="kb-tabs"><button type="button" class="${memoryTab === "workspace" ? "active" : ""}" data-kb-tab="workspace">工作区向量库</button><button type="button" class="${memoryTab === "global" ? "active" : ""}" data-kb-tab="global">全局总向量库</button><button type="button" class="${memoryTab === "layered" ? "active" : ""}" data-kb-tab="layered">分层记忆</button></div>`;
          if (memoryTab === "layered") {
            const res = await api("layered_memory", { query: field?.value || "" });
            const memItems = res.items || [];
            const aesItems = res.aesthetics || [];
            items.innerHTML =
              tabBar +
              (memItems
                .map((o) => {
                  const isProj = !String(o.id || "").startsWith("gmem:") && !String(o.id || "").startsWith("device:");
                  const tCls = o.tainted
                    ? "warn"
                    : (o.trust_level || 0) >= 3
                      ? "ok"
                      : "";
                  return `<div class="item"><div class="row"><div class="grow">${esc(o.content)}<div class="why-chips"><span class="mtag ${o.layer === "global" ? "reason" : "local"}">${esc(o.layer || "project")}</span><span class="mtag">${esc(o.scope)}</span><span class="badge ${tCls}">${esc(o.trust_name || o.origin)}</span>${o.tainted ? '<span class="badge warn">已污染</span>' : ""}</div>${o.why_this ? `<small>${esc(o.why_this)}</small>` : ""}</div>${isProj ? `<button class="toggle ${o.enabled ? "on" : ""}" data-memory="${esc(o.id)}"></button>` : ""}</div></div>`;
                })
                .join("") || '<div class="empty">暂无分层记忆</div>') +
              (aesItems.length
                ? `<div class="subhead"><b>审美参考样本 (${aesItems.length})</b></div>` +
                  aesItems
                    .map(
                      (a) =>
                        `<div class="item"><div class="row"><span class="badge ${a.polarity === "positive" ? "ok" : "warn"}">${a.polarity === "positive" ? "正例" : "反例"}</span><b class="grow cut">${esc(a.title)}</b></div>${a.reason ? `<small>${esc(a.reason)}</small>` : ""}</div>`,
                    )
                    .join("")
                : "");
            for (const tb of items.querySelectorAll("[data-kb-tab]"))
              tb.onclick = async () => {
                memoryTab = tb.dataset.kbTab;
                await load();
              };
            for (let a of items.querySelectorAll("[data-memory]"))
              a.onclick = async () => {
                await api("disableMemory", {
                  id: a.dataset.memory,
                  enabled: !a.classList.contains("on"),
                });
                await load();
              };
            return;
          }
          const scope = memoryTab;
          const q = (field?.value || "").trim();
          const [vStats, vList] = await Promise.all([
            api("vector_stats", { scope: "both" }).catch(() => null),
            q
              ? api("vector_search", { query: q, scope, top_k: 20 })
              : api("vector_list", { scope, limit: 60 }),
          ]);
          const wsCnt = vStats?.tiers?.workspace?.items_enabled ?? 0;
          const glCnt = vStats?.tiers?.global?.items_enabled ?? 0;
          const embCfg = vStats?.config || {};
          const statsBar = `<div class="kb-toolbar"><span class="badge">工作区 ${fmt(wsCnt)}</span><span class="badge">总库 ${fmt(glCnt)}</span><span class="mtag">${esc(embCfg.embedding_mode || "auto")}${embCfg.embedding_model ? " · " + esc(embCfg.embedding_model) : ""}</span><span class="grow"></span><button type="button" class="ghost sm vec-new-btn">${ico("plus", 12)} 新建</button><button type="button" class="ghost sm vec-imp-btn">${ico("upload", 12)} 导入文件</button><button type="button" class="ghost sm vec-cfg-btn">${ico("settings-2", 12)} Embedding</button><button type="button" class="ghost sm vec-reidx-btn">${ico("refresh-cw", 12)} 重建索引</button></div>`;
          const cards = (vList || [])
            .map((v) => {
              const isHuman = String(v.author || "").toLowerCase().startsWith("human") || v.origin === "user";
              const authorLabel = v.author || (isHuman ? "human" : "ai");
              const tCls = v.tainted ? "warn" : (v.trust_level || 0) >= 3 ? "ok" : "";
              const scoreTag = v.score != null ? `<span class="badge ok">匹配 ${Number(v.score).toFixed(4)}</span>` : "";
              return `<div class="item vec-card"><div class="row"><b class="grow cut">${esc(v.title || "(无标题)")}</b>${scoreTag}<span class="mtag ${isHuman ? "local" : "reason"}">${esc(authorLabel)}</span><span class="badge ${tCls}">${esc(v.trust_name || v.origin)}</span>${v.tainted ? '<span class="badge warn">已污染</span>' : ""}</div><div class="vec-content">${esc(v.content || "")}</div><div class="why-chips"><span class="mtag">${esc(v.namespace || "default")}</span><span class="mtag">v${fmt(v.version || 1)}</span>${(v.tags || []).map((t) => `<span class="mtag">#${esc(t)}</span>`).join("")}</div><div class="vec-actions"><button type="button" class="ghost sm vec-edit-btn" data-id="${esc(v.id)}">${ico("pencil", 12)} 编辑</button><button type="button" class="ghost sm vec-hist-btn" data-id="${esc(v.id)}" data-scope="${esc(v.scope || scope)}">${ico("history", 12)} 历史</button>${scope === "workspace" ? `<button type="button" class="ghost sm vec-prom-btn" data-id="${esc(v.id)}">${ico("arrow-up-right", 12)} 晋升至总向量库</button>` : ""}<button type="button" class="ghost sm danger vec-del-btn" data-id="${esc(v.id)}" data-scope="${esc(v.scope || scope)}">${ico("trash-2", 12)} 删除</button></div></div>`;
            })
            .join("");
          items.innerHTML = tabBar + statsBar + (cards || `<div class="empty">${q ? "未命中相关向量词条" : scope === "workspace" ? "工作区向量库为空，点击「新建」或「导入文件」添加知识。" : "全局总向量库为空，可新建词条或从工作区晋升可信知识。"}</div>`);
          for (const tb of items.querySelectorAll("[data-kb-tab]"))
            tb.onclick = async () => {
              memoryTab = tb.dataset.kbTab;
              await load();
            };
          const newBtn = items.querySelector(".vec-new-btn");
          if (newBtn) newBtn.onclick = () => openVectorEditModal(null, scope, load);
          const impBtn = items.querySelector(".vec-imp-btn");
          if (impBtn) impBtn.onclick = () => openVectorImportModal(scope, load);
          const cfgBtn = items.querySelector(".vec-cfg-btn");
          if (cfgBtn) cfgBtn.onclick = () => openVectorConfigModal(load);
          const reidxBtn = items.querySelector(".vec-reidx-btn");
          if (reidxBtn)
            reidxBtn.onclick = async () => {
              reidxBtn.disabled = true;
              try {
                const res = await api("vector_reindex", { scope });
                toast(`重建索引完成：${fmt(res.reindexed)} 条 · ${res.embedding_model}`);
                await load();
              } catch (err) {
                toast(err.message);
                reidxBtn.disabled = false;
              }
            };
          const byId = new Map((vList || []).map((v) => [v.id, v]));
          for (const eb of items.querySelectorAll(".vec-edit-btn"))
            eb.onclick = () => openVectorEditModal(byId.get(eb.dataset.id), scope, load);
          for (const hb of items.querySelectorAll(".vec-hist-btn"))
            hb.onclick = () => openVectorHistoryModal(hb.dataset.id, hb.dataset.scope, load);
          for (const pb of items.querySelectorAll(".vec-prom-btn"))
            pb.onclick = async () => {
              pb.disabled = true;
              try {
                const res = await api("vector_promote", { item_id: pb.dataset.id, actor: "human" });
                toast(`已晋升至全局总向量库：${res.id || ""}`);
                await load();
              } catch (err) {
                toast(`晋升被拒绝：${err.message}`);
                pb.disabled = false;
              }
            };
          for (const db of items.querySelectorAll(".vec-del-btn"))
            db.onclick = () =>
              ask("删除向量词条", `确认软删除词条 ${db.dataset.id}？（可在修订历史中回滚恢复）`, async () => {
                await api("vector_delete", { item_id: db.dataset.id, scope: db.dataset.scope, hard: false, actor: "human" });
                toast("已删除词条");
                await load();
              });
          return;
        }
        let d = await api(k, field?.value || "");
        items.innerHTML =
          d
            .map(
              (o) =>
                `<details class="item"><summary>${esc(o.model || o.host)} · ${esc(o.status)}<small>${timeLabel(o.started_at)} · ${fmt(o.duration_s)} s · ${fmt(o.usage?.tool_calls)} 次工具</small></summary><pre>${esc(JSON.stringify(o, null, 2))}</pre></details>`,
            )
            .join("") || '<div class="empty">暂无记录</div>';
      }
      block.querySelector(".reload").onclick = load;
      const snapBtn = block.querySelector(".snap-btn");
      if (snapBtn)
        snapBtn.onclick = () =>
          ask(
            "创建文件快照",
            "为当前工作区创建一个内容寻址快照。",
            async (label) => {
              await api("checkpoint_create", { label: label || "manual snapshot" });
              toast("已创建文件快照");
              await load();
            },
            "manual snapshot",
          );
      if (k === "memory")
        block.querySelector(".add").onclick = () => {
          modal(
            "新增分层记忆",
            `<label>记忆作用域</label><select id="memscope" class="wide"><option value="project">project（项目级）</option><option value="user">user（全局用户偏好）</option><option value="device">device（全局设备事实）</option></select><label>记忆内容</label><input id="memtext" class="wide" placeholder="例如：测试统一使用 unittest"><div class="row end">${btn("close", "", "取消", "ghost")}<button class="primary" id="memyes">保存</button></div>`,
            true,
          );
          $("#memtext")?.focus();
          $("#memyes").onclick = async () => {
            const val = $("#memtext")?.value.trim();
            const scope = $("#memscope")?.value || "project";
            if (!val) return;
            $("#modal").close();
            await api("layered_memory", { action: "add", content: val, scope, origin: "user" });
            toast("已保存记忆");
            await load();
          };
        };
      if (field)
        block.querySelector("form").onsubmit = async (e) => {
          e.preventDefault();
          if (k === "tasks" && field.value.trim()) {
            const deps = block.querySelector(".dag-deps")?.value.trim() || "";
            const verifyCmd = block.querySelector(".dag-verify")?.value.trim() || "";
            await api("new_dag_task", {
              title: field.value.trim(),
              depends_on: deps,
              verifier_spec: verifyCmd ? { type: "command", command: verifyCmd } : null,
            });
            field.value = "";
            if (block.querySelector(".dag-deps")) block.querySelector(".dag-deps").value = "";
            if (block.querySelector(".dag-verify")) block.querySelector(".dag-verify").value = "";
          }
          await load();
        };
      await load();
    }),
  );
}
function settings(tab) {
  modalTab = tab;
  const extra = S.plugins.some((p) => p.id === "sample.review");
  let body = {
    extensions: () =>
      `<div class="row">${btn("import", "package-plus", "安装扩展", "primary")}${btn("folder", "folder-open", "扩展目录", "ghost", "", "plugins")}${btn("reload", "refresh-cw", "重新加载", "ghost")}<span class="grow"></span><small>${enabled().length} / ${S.plugins.length} 已启用</small></div><p>通过本地 JSON 扩展侧栏、快捷指令和状态栏。安装后无需重启。</p>${S.errors.map((e) => `<p class="danger">${esc(e)}</p>`).join("")}${!extra ? `<div class="item row"><div class="tile">${ico("code-xml", 21)}</div><div class="grow"><b>工程复核</b><small>示例扩展 · 添加侧栏、复核指令和状态标记</small></div>${btn("sample", "plus", "安装示例", "ghost")}</div>` : ""}` +
      S.plugins
        .map(
          (p) =>
            `<div class="item row"><div class="tile">${ico(p.icon, 21)}</div><div class="grow"><b>${esc(p.name)}</b> <small style="display:inline">${esc(p.version)} · ${p.builtin ? "内置" : "本地"}</small><small>${esc(p.description || p.id)}</small></div>${!p.builtin ? btn("remove", "trash-2", "", "icon", "卸载", p.id) : ""}${toggle("enable", !P.disabled.includes(p.id), p.id)}</div>`,
        )
        .join(""),
    layout: () =>
      `<div class="row"><span class="grow dim">拖动条目排序，可切换所在区域或单独隐藏。</span>${btn("reset", "rotate-ccw", "重置布局", "ghost")}</div>${panels()
        .map(
          (p, i) =>
            `<div draggable="true" data-drag="${p.id}" class="setting row drag">${ico("grip-vertical")}${ico(p.icon)}<span class="grow cut">${esc(p.title)}</span>${btn("up", "arrow-up", "", "icon", "上移", p.id)}${btn("down", "arrow-down", "", "icon", "下移", p.id)}<select data-slot="${p.id}">${[
              ["left", "左侧导航"],
              ["right", "右侧面板"],
              ["hidden", "隐藏"],
            ]
              .map(
                ([k, l]) =>
                  `<option value="${k}" ${p.slot === k ? "selected" : ""}>${l}</option>`,
              )
              .join("")}</select></div>`,
        )
        .join("")}<p>拖动主窗口的栏间分隔线可调整宽度。布局将自动保存。</p>`,
    settings:
      () => `<div class="setting"><div class="grow"><b>工作区</b><small>${esc(S.root)}</small></div>${btn("choose", "folder-open", "更换目录", "ghost")}</div><div class="setting"><div class="grow"><b>默认模型</b><small>更改后用于新对话</small></div><select id="defaultmodel">${Object.entries(
        models,
      )
        .map(
          ([k, v]) =>
            `<option value="${esc(k)}" ${P.model === k ? "selected" : ""}>${esc(v)}</option>`,
        )
        .join(
          "",
        )}</select></div><div class="setting"><div class="grow"><b>检索工具与偏好</b><small>自动匹配当前工作区的能力目录</small></div>${toggle("ctx", P.context)}</div>
 <div class="setting"><div class="grow"><b>界面强调色</b></div>${["#83e6ce", "#9ec8ff", "#c3acf9", "#edb37c", "#eca0ae"].map((v) => `<button class="swatch ${(P.accent || "#83e6ce") === v ? "chosen" : ""}" style="background:${v}" data-act="color" data-v="${v}"></button>`).join("")}</div>
 <div class="setting"><span class="grow">工作台背景</span>${btn("backdrop", "image", "本地图片", "ghost")}${btn("clearwall", "rotate-ccw", "默认", "ghost")}</div><h3>翻译服务</h3><div class="setting"><div class="grow"><b>翻译引擎与目标语言</b><small>支持 Bing / Google / 所选模型，并在模型中枢配置分组模型与推理等级</small></div><select id="setTrSvc"><option value="bing" ${translationCfg.service === "bing" ? "selected" : ""}>Bing</option><option value="google" ${translationCfg.service === "google" ? "selected" : ""}>Google</option><option value="model" ${translationCfg.service === "model" ? "selected" : ""}>所选模型</option></select><input id="setTrLang" value="${esc(translationCfg.target_lang || "auto")}" style="width:92px" placeholder="auto"><button type="button" class="ghost sm" id="setTrSave">保存</button></div><div class="setting"><div class="grow"><b>翻译服务 (translator)</b><small>启用回复手动/自动翻译</small></div><span class="status-pill ${translationCfg.translator_enabled ? "running" : "stopped"}">${translationCfg.translator_enabled ? "运行中" : "已停用"}</span><button type="button" class="toggle ${translationCfg.translator_enabled ? "on" : ""}" id="setTrEn"></button></div><div class="setting"><div class="grow"><b>思考过程机器翻译 (cot-translation)</b><small>展开 CoT 思考过程时自动翻译</small></div><span class="status-pill ${translationCfg.cot_translation_enabled ? "running" : "stopped"}">${translationCfg.cot_translation_enabled ? "运行中" : "已停用"}</span><button type="button" class="toggle ${translationCfg.cot_translation_enabled ? "on" : ""}" id="setTrCot"></button></div><h3>超时与重试</h3><div class="row limits"><label>项目总时限（秒）<input type="number" id="maxsec" min="1" max="86400" value="${S.policy.max_seconds}"></label><label>无事件超时（0 关闭）<input type="number" min="0" max="86400" id="idlesec" value="${P.idle}"></label><label>自动重试次数<input type="number" id="tries" min="0" max="5" value="${P.retries}"></label>${btn("limits", "check", "保存", "ghost")}</div><small>总时限受用户策略上限约束。无输出、未调用工具的临时故障才自动重试。空闲和重试为桌面全局设置。</small><h3>运行权限</h3><p>发送即授权这一轮宿主调用及其工具操作。宿主可使用本机 Shell，当前并非系统级沙箱。Magpie 可能连接远端模型。桌面对话在本机保存。</p><p>${esc(S.policy.approval)} · ${S.policy.max_seconds} 秒 · ${esc(S.policy.hosts.join(" / "))}</p><div class="danger">${esc(S.policy.unsupported.join(" · "))}</div><div class="row">${btn("config", "settings", "项目配置", "ghost")}${btn("folder", "database", "本地数据", "ghost", "", "storage")}${btn("reload", "refresh-cw", "重载", "ghost")}</div>`,
  };
  let old = $("#modal section")?.scrollTop || 0;
  modal(
    "工作台设置",
    `<div class="tabs">${[
      ["extensions", "扩展工坊"],
      ["layout", "界面布局"],
      ["settings", "通用设置"],
    ]
      .map(([k, t]) => btn(k, "", t, tab === k ? "active" : ""))
      .join("")}</div>${body[tab]()}`,
  );
  $("#modal section").scrollTop = old;
  let drag = "";
  for (let el of document.querySelectorAll("[data-drag]")) {
    el.ondragstart = (e) => {
      drag = el.dataset.drag;
      e.dataTransfer.setData("text/plain", drag);
    };
    el.ondragover = (e) => {
      e.preventDefault();
      el.classList.add("dragover");
    };
    el.ondragleave = () => el.classList.remove("dragover");
    el.ondrop = (e) => {
      e.preventDefault();
      if (drag) move(drag, el.dataset.drag);
    };
  }
  for (let select of document.querySelectorAll("[data-slot]"))
    select.onchange = () => {
      const id = select.dataset.slot;
      if (view === id) view = "";
      persist({
        layout: { ...P.layout, [id]: select.value },
        right: select.value === "right" ? id : P.right === id ? "" : P.right,
      });
      render();
      settings("layout");
    };
  if ($("#defaultmodel"))
    $("#defaultmodel").onchange = (e) => {
      persist({ model: e.target.value });
      render();
    };
  if ($("#setTrSave"))
    $("#setTrSave").onclick = async () => {
      try {
        const saved = await api("translation_config_set", {
          service: $("#setTrSvc")?.value || "bing",
          target_lang: $("#setTrLang")?.value.trim() || "auto",
        });
        if (saved) translationCfg = { ...translationCfg, ...saved };
        toast("翻译设置已保存");
        settings("settings");
      } catch (err) {
        toast(err.message);
      }
    };
  if ($("#setTrEn"))
    $("#setTrEn").onclick = async () => {
      const saved = await api("translation_config_set", {
        translator_enabled: !translationCfg.translator_enabled,
      });
      if (saved) translationCfg = { ...translationCfg, ...saved };
      settings("settings");
    };
  if ($("#setTrCot"))
    $("#setTrCot").onclick = async () => {
      const saved = await api("translation_config_set", {
        cot_translation_enabled: !translationCfg.cot_translation_enabled,
      });
      if (saved) translationCfg = { ...translationCfg, ...saved };
      settings("settings");
    };
}
function move(id, to) {
  const order = panels(true).map((p) => p.id),
    from = order.indexOf(id),
    end = typeof to === "number" ? from + to : order.indexOf(to);
  if (from < 0 || end < 0 || end >= order.length) return;
  order.splice(from, 1);
  order.splice(end, 0, id);
  persist({ order });
  render();
  settings("layout");
}
const jobs = new Map(),
  drafts = new Map(),
  unread = new Set();
let polling = false,
  launching = false;
function stash() {
  drafts.set(active || S.root, { draft, files });
}
function restore(id) {
  active = id;
  view = "";
  scrollToEnd = true;
  ({ draft, files } = drafts.get(id || S.root) || { draft: "", files: [] });
  syncRun();
}
function syncRun() {
  const j = jobs.get(active);
  busy = !!j;
  live = j?.live || "";
  progress = j?.progress || "";
  if (active) unread.delete(active);
}
function timeline(steps, liveMode = false) {
  return steps
    .map(
      (s, i) =>
        `<details class="step" data-step="${i}" ${liveMode && s.state === "执行中" ? "open" : ""}><summary><span class="when">${esc(s.at)}s</span><span class="stepname">${esc(s.label)}</span><span class="${s.state === "失败" ? "danger" : "outcome"}">${esc(s.state)}${s.seconds != null ? " · " + esc(s.seconds) + "s" : ""}</span></summary>${s.paths?.length ? `<small>命令涉及 · ${s.paths.map(esc).join(" · ")}</small>` : ""}${s.command ? `<pre>${esc(s.command)}</pre>` : ""}${s.output ? `<small>返回预览 ${s.code != null ? " · 退出码 " + esc(s.code) : ""}</small><pre>${esc(s.output)}</pre>` : ""}</details>`,
    )
    .join("");
}
function record(m) {
  if (m.steps?.length)
    return `<details class="loglist"><summary>${m.calls} 次工具调用 · ${m.attempts?.length || 1} 次尝试 · 执行过程</summary>${timeline(m.steps)}</details>`;
  if (m.run && (m.trace?.length || m.error || m.usage?.tool_calls))
    return `<details class="loglist"><summary>${m.calls || m.usage?.tool_calls || "历史"} 次工具调用 · 执行过程</summary><div>${btn("archive", "history", "读取本机命令和返回预览", "ghost", "从 Freehand 的历史日志读取", m.run)}</div></details>`;
  return m.trace?.length
    ? `<details class="loglist"><summary>旧版工具记录</summary>${m.trace.map(esc).join("<br>")}</details>`
    : "";
}
function paintJob() {
  const j = jobs.get(active);
  if (!j || !$("#progress")) return;
  const elapsed = Math.floor((Date.now() - j.started) / 1000);
  $("#elapsed").textContent = `${elapsed}s`;
  $("#progress").textContent = j.progress;
  $("#stepcount").textContent =
    `第 ${j.turn || 1} 轮 · ${j.calls} 次工具调用 · ${j.steps.length ? "执行过程" : "等待模型回复"}`;
  if ($("#timeline").dataset.rev !== String(j.rev)) {
    const box = $("#timeline");
    let open = [...box.querySelectorAll("details[open]")].map(
      (x) => x.dataset.step,
    );
    let pinned = box.scrollHeight - box.clientHeight - box.scrollTop < 42;
    let y = box.scrollTop;
    box.innerHTML = timeline(j.steps, true);
    for (const i of open) {
      let prev = box.querySelector(`[data-step="${i}"]`);
      if (prev) prev.open = true;
    }
    box.scrollTop = pinned ? box.scrollHeight : y;
    box.dataset.rev = j.rev;
  }
  if ($("#stream").textContent !== j.live) $("#stream").textContent = j.live;
  const liveCot = $("#live-cot");
  const liveCotText = $("#live-cot-text");
  if (liveCot && liveCotText) {
    if (j.reasoning) {
      liveCot.hidden = false;
      if (liveCotText.textContent !== j.reasoning) liveCotText.textContent = j.reasoning;
    } else {
      liveCot.hidden = true;
    }
  }
  const apSlot = $("#approval-slot");
  if (apSlot) {
    const nextHtml = approvalBarHtml();
    if (apSlot.dataset.sig !== nextHtml) {
      apSlot.innerHTML = nextHtml;
      apSlot.dataset.sig = nextHtml;
    }
  }
  if (scrollToEnd) $("#content").scrollTop = $("#content").scrollHeight;
}
async function pollJobs() {
  if (polling) return;
  polling = true;
  try {
    while (jobs.size) {
      await new Promise((r) => setTimeout(r, 160));
      let res;
      try {
        res = await api("poll", { cursor: walCursor });
      } catch (e) {
        toast(e.message);
        await new Promise((r) => setTimeout(r, 800));
        continue;
      }
      if (typeof res.cursor === "number") walCursor = res.cursor;
      for (let e of res.events) {
        if (e.type === "approval_resolved" && e.approval_id) {
          pendingApprovals = pendingApprovals.filter(
            (a) => (a.id || a.approval_id) !== e.approval_id,
          );
        }
        const j = jobs.get(e.id);
        if (!j) continue;
        if (e.type === "finished") {
          jobs.delete(e.id);
          if (S.root === e.root) {
            const idx = S.chats.findIndex((x) => x.id === e.id);
            if (idx >= 0) S.chats[idx] = e.chat;
            else S.chats.unshift(e.chat);
          }
          if (active === e.id && !view) {
            syncRun();
            thread();
            compose();
            const lastIdx = (e.chat.messages || []).length - 1;
            const lastMsg = e.chat.messages?.[lastIdx];
            if (
              lastMsg?.role === "assistant" &&
              lastMsg.text &&
              !lastMsg.error &&
              translationCfg.translator_enabled &&
              translationCfg.auto_translate_replies &&
              needsAutoZhTranslate(lastMsg.text)
            ) {
              translateMessageAt(lastIdx, true);
            }
          } else {
            unread.add(e.id);
            if (active === e.id) syncRun();
            toast(
              `${e.chat.title.slice(0, 17)} · ${e.chat.messages.at(-1).error ? "已停止或出错" : "回复完成"}`,
            );
          }
          renderRecent();
          continue;
        }
        if (e.type === "text") {
          j.live += e.delta;
          j.progress = "正在回复";
        }
        if (e.type === "reasoning_delta" && e.delta) {
          j.reasoning = (j.reasoning || "") + e.delta;
          j.progress = "正在思考…";
        }
        if (e.type === "model_call") {
          j.turn = e.turn || j.turn + 1;
          j.progress = "模型正在处理 · 等待下一步";
        }
        if (e.steps?.length && e.index >= 0) {
          j.steps[e.index] = e.steps[0];
          j.rev++;
        }
        if (["approval_requested", "approval_required"].includes(e.type)) {
          const aid = e.approval_id || e.id;
          if (!pendingApprovals.some((a) => (a.id || a.approval_id) === aid)) {
            pendingApprovals.push({
              id: aid,
              approval_id: aid,
              chat_id: e.id,
              session_id: e.session_id,
              tool_name: e.tool_name,
              summary: e.summary,
              command_preview: e.command_preview,
              status: "pending",
            });
          }
          j.progress = "等待工具执行审批 · " + (e.tool_name || "");
        } else if (e.type === "steering_queued" || e.type === "steering_injected") {
          j.progress = "已注入纠偏指令 · 等待下一轮响应";
        } else if (e.type === "budget_exceeded" || e.type === "doom_loop") {
          j.progress = e.message || e.type;
        } else if (["tool_start", "tool_call"].includes(e.type)) {
          j.calls++;
          j.progress = "执行中 · " + (e.label || e.name || e.tool);
        } else if (["tool_end", "tool_result"].includes(e.type))
          j.progress = e.failed
            ? "工具报错 · 等待模型处理"
            : "已收到工具结果 · 等待模型处理";
        else if (["retry", "transport_fallback"].includes(e.type))
          j.progress = e.attempt
            ? `第 ${e.attempt} 次重试 · ${e.wait} 秒后`
            : "宿主正在重连";
        if (active === e.id) {
          live = j.live;
          progress = j.progress;
        }
      }
      if (jobs.size && pendingApprovals.length === 0 && [...jobs.values()].some((x) => x.native)) {
        try {
          const fetched = await api("pending_approvals");
          if (Array.isArray(fetched) && fetched.length) pendingApprovals = fetched;
        } catch {}
      }
      paintJob();
    }
  } finally {
    polling = false;
  }
}
async function sendSteer() {
  const text = ($("#draft")?.value || draft).trim();
  if (!text || !active || !jobs.has(active)) return;
  try {
    await api("steer", { id: active, text });
    draft = "";
    if ($("#draft")) {
      $("#draft").value = "";
      $("#draft").style.height = "auto";
    }
    toast("已实时注入纠偏指令");
  } catch (e) {
    toast(e.message);
  }
}
function formatUnifiedDiffHtml(diffText) {
  if (!diffText) return '<div class="empty">无文本差异</div>';
  return `<pre class="diff-code">${String(diffText)
    .split("\n")
    .map((line) => {
      if (line.startsWith("+") && !line.startsWith("+++"))
        return `<span class="diff-line-add">${esc(line)}</span>`;
      if (line.startsWith("-") && !line.startsWith("---"))
        return `<span class="diff-line-del">${esc(line)}</span>`;
      if (line.startsWith("@@"))
        return `<span class="diff-line-hunk">${esc(line)}</span>`;
      return esc(line) + "\n";
    })
    .join("")}</pre>`;
}
async function openReviewModal(msgIndex = null) {
  modal("代码变更审查", '<div class="empty pulse">正在计算 Unified Diff…</div>');
  try {
    const req = active ? { chat_id: active } : {};
    if (msgIndex != null && !Number.isNaN(Number(msgIndex))) req.msg_index = Number(msgIndex);
    const diff = await api("review_changes", req);
    const filesList = diff.files || [];
    const headerBar = `<div class="row" style="margin-bottom:10px;flex-wrap:wrap"><span class="badge">${fmt(diff.file_count || 0)} 个文件</span><span class="diff-add">+${fmt(diff.added || 0)}</span><span class="diff-del">-${fmt(diff.removed || 0)}</span>${diff.base_checkpoint_id ? `<small class="dim">基线快照 ${esc(diff.base_checkpoint_id)}</small>` : ""}<span class="grow"></span>${filesList.length ? `<button type="button" class="primary sm" id="aiReviewBtn">${ico("sparkles", 13)} AI 独立审查</button>` : ""}</div><div id="aiReviewSlot"></div>`;
    const body = filesList.length
      ? filesList
          .map(
            (f) =>
              `<div class="diff-file-card"><div class="diff-file-head"><span class="badge ${f.status === "deleted" ? "warn" : "ok"}">${esc(f.status)}</span><b class="grow cut">${esc(f.path)}</b><span class="diff-add">+${fmt(f.added)}</span><span class="diff-del">-${fmt(f.removed)}</span>${diff.base_checkpoint_id && f.status !== "added" ? `<button type="button" class="ghost sm restore-file-btn" data-cp="${esc(diff.base_checkpoint_id)}" data-path="${esc(f.path)}">${ico("rotate-ccw", 12)} 还原此文件</button>` : ""}</div>${f.binary ? '<div class="empty">二进制文件差异不可预览</div>' : formatUnifiedDiffHtml(f.diff)}</div>`,
          )
          .join("")
      : '<div class="empty">当前未检测到工作区文件变更。</div>';
    modal("代码变更审查", headerBar + body);
    const aiBtn = $("#aiReviewBtn");
    if (aiBtn)
      aiBtn.onclick = async () => {
        aiBtn.disabled = true;
        const slot = $("#aiReviewSlot");
        if (slot) slot.innerHTML = '<div class="ai-review-box pulse dim">AI 正在以只读模式审查变更…</div>';
        try {
          const res = await api("ai_review_changes", {
            ...req,
            base_checkpoint_id: diff.base_checkpoint_id,
            post_checkpoint_id: diff.target_checkpoint_id,
            model: model(),
          });
          if (slot)
            slot.innerHTML = `<div class="ai-review-box"><div class="row" style="margin-bottom:6px">${ico("sparkles", 14)}<b>AI 独立代码审查结论</b><span class="grow"></span>${res.model ? `<span class="mtag">${esc(res.model)}</span>` : ""}</div>${res.error ? `<div class="danger">${esc(res.error)}</div>` : `<div class="prose">${md(res.review || "（无输出）")}</div>`}</div>`;
        } catch (err) {
          if (slot) slot.innerHTML = `<div class="ai-review-box danger">${esc(err.message)}</div>`;
        } finally {
          aiBtn.disabled = false;
        }
      };
    for (const rb of $("#modal").querySelectorAll(".restore-file-btn"))
      rb.onclick = async () => {
        if (!confirm(`确定将 ${rb.dataset.path} 还原到快照 ${rb.dataset.cp}？`)) return;
        rb.disabled = true;
        try {
          await api("restore_file_from_checkpoint", {
            checkpoint_id: rb.dataset.cp,
            rel_path: rb.dataset.path,
          });
          toast(`已还原文件：${rb.dataset.path}`);
          await openReviewModal(msgIndex);
        } catch (err) {
          toast(err.message);
          rb.disabled = false;
        }
      };
  } catch (err) {
    modal("代码变更审查", `<p class="danger">${esc(err.message)}</p>`);
  }
}
async function openPluginModal() {
  modal("插件管理 (/plugin)", '<div class="empty pulse">加载插件列表…</div>');
  try {
    const list = await api("plugin_list", { scope: "both" });
    const html = `<div class="row" style="margin-bottom:10px;flex-wrap:wrap"><button type="button" class="ghost sm" id="pmMigAgent">${ico("code-xml", 13)} 迁移外部助手配置</button><button type="button" class="ghost sm" id="pmMigWf">${ico("code-xml", 13)} 迁移旧版工作流</button><span class="grow"></span><small>${fmt(list.length)} 个插件</small></div>
      <div class="spine-list" style="margin-bottom:12px">${
        list
          .map(
            (p) =>
              `<div class="spine-row row"><div class="grow cut"><b>${esc(p.displayName || p.name)}</b> <span class="mtag">${esc(p.scope)}</span> <span class="mtag">${esc(p.version)}</span><small>${esc(p.description || p.path)} · Skills ${fmt(p.skills_count)} · Rules ${fmt(p.rules_count)}${p.has_mcp ? " · MCP" : ""}</small></div><button type="button" class="toggle ${p.enabled ? "on" : ""} pm-toggle" data-name="${esc(p.name)}" data-scope="${esc(p.scope)}"></button><button type="button" class="icon danger pm-del" data-name="${esc(p.name)}" data-scope="${esc(p.scope)}" title="卸载">${ico("trash-2", 14)}</button></div>`,
          )
          .join("") || '<div class="empty">暂无已安装的 FoM 插件</div>'
      }</div>
      <h3>创建新插件</h3>
      <div class="row spine-form-row wrap"><input id="pmName" placeholder="插件名称（如 team-kit）"><select id="pmScope"><option value="workspace">workspace</option><option value="global">global</option></select><input id="pmDesc" class="grow" placeholder="简短描述"><button type="button" class="primary sm" id="pmCreate">${ico("plus", 12)} 创建</button></div>`;
    modal("插件管理 (/plugin)", html);
    $("#pmMigAgent").onclick = () => openMigrateAgentModal();
    $("#pmMigWf").onclick = () => openMigrateWorkflowsModal();
    $("#pmCreate").onclick = async () => {
      const name = $("#pmName")?.value.trim();
      if (!name) return toast("请输入插件名称");
      try {
        await api("plugin_create", {
          name,
          scope: $("#pmScope")?.value || "workspace",
          description: $("#pmDesc")?.value.trim() || "",
        });
        toast(`已创建插件 ${name}`);
        loadSlashCommands().catch(() => {});
        await openPluginModal();
      } catch (err) {
        toast(err.message);
      }
    };
    for (const tb of $("#modal").querySelectorAll(".pm-toggle"))
      tb.onclick = async () => {
        try {
          await api("plugin_toggle", {
            name: tb.dataset.name,
            scope: tb.dataset.scope,
            enabled: !tb.classList.contains("on"),
          });
          loadSlashCommands().catch(() => {});
          await openPluginModal();
        } catch (err) {
          toast(err.message);
        }
      };
    for (const db of $("#modal").querySelectorAll(".pm-del"))
      db.onclick = async () => {
        if (!confirm(`确认卸载插件 ${db.dataset.name}？`)) return;
        try {
          await api("plugin_uninstall", { name: db.dataset.name, scope: db.dataset.scope });
          toast(`已卸载插件 ${db.dataset.name}`);
          loadSlashCommands().catch(() => {});
          await openPluginModal();
        } catch (err) {
          toast(err.message);
        }
      };
  } catch (err) {
    modal("插件管理 (/plugin)", `<p class="danger">${esc(err.message)}</p>`);
  }
}
async function openMigrateAgentModal() {
  modal("迁移外部编程助手配置 (/migrate-agent-settings)", '<div class="empty pulse">正在只读扫描 Claude Code / Codex / Cursor / Gemini CLI…</div>');
  try {
    const disc = await api("migrate_agent_settings_discover", {});
    const cnt = disc.counts || {};
    const srcs = disc.sources || {};
    const html = `<p>只读扫描本机外部编程助手配置。所有密钥字段均自动替换为 <code>\${VAR}</code> 占位符，绝不修改源文件或输出明文密钥。</p>
      <div class="why-chips" style="margin-bottom:10px"><span class="badge ok">MCP ${fmt(cnt.mcp_servers)}</span><span class="badge ok">Skills ${fmt(cnt.skills)}</span><span class="badge ok">Rules ${fmt(cnt.rules)}</span><span class="badge warn">已脱敏密钥 ${fmt(cnt.redacted_secrets)}</span></div>
      <div class="spine-list">${Object.entries(srcs)
        .map(
          ([k, v]) =>
            `<div class="spine-row row"><b style="width:76px">${esc(k)}</b><span class="badge ${v.detected ? "ok" : ""}">${v.detected ? "已发现" : "未检测到"}</span><small class="grow">MCP ${fmt(v.mcp_servers)} · Skills ${fmt(v.skills)} · Rules ${fmt(v.rules)}</small></div>`,
        )
        .join("")}</div>
      ${(disc.redacted_env_vars || []).length ? `<small class="dim" style="display:block;margin-top:8px">已替换的环境变量占位符：${disc.redacted_env_vars.map((v) => `<code>\${${esc(v)}}</code>`).join(" ")}</small>` : ""}
      <div class="row spine-form-row" style="margin-top:12px"><input id="migPlugName" class="grow" value="migrated-settings" placeholder="目标插件名"><select id="migScope"><option value="global">global</option><option value="workspace">workspace</option></select><button type="button" class="primary" id="migApplyBtn">${ico("check", 13)} 确认应用迁移</button></div>`;
    modal("迁移外部编程助手配置 (/migrate-agent-settings)", html);
    $("#migApplyBtn").onclick = async () => {
      const btnEl = $("#migApplyBtn");
      btnEl.disabled = true;
      try {
        const res = await api("migrate_agent_settings_apply", {
          plugin_name: $("#migPlugName")?.value.trim() || "migrated-settings",
          scope: $("#migScope")?.value || "global",
          apply: true,
        });
        toast(`迁移完成：已生成插件 ${res.plugin_name}`);
        loadSlashCommands().catch(() => {});
        await openPluginModal();
      } catch (err) {
        toast(err.message);
        btnEl.disabled = false;
      }
    };
  } catch (err) {
    modal("迁移外部编程助手配置", `<p class="danger">${esc(err.message)}</p>`);
  }
}
async function openMigrateWorkflowsModal() {
  modal("旧版工作流迁移 (/migrate-workflows)", '<div class="empty pulse">正在扫描全局与工作区旧版 workflows…</div>');
  try {
    const preview = await api("migrate_workflows", { apply: false });
    const list = preview.items || [];
    const html = `<p>将旧版 <code>workflows/*.md</code> 转换为现代 <code>skills/&lt;slug&gt;/SKILL.md</code>，不会覆盖已存在技能，并将原文件归档至 <code>_archived_workflows/</code>。</p>
      <div class="spine-list">${
        list
          .map(
            (it) =>
              `<div class="spine-row row"><span class="mtag">${esc(it.scope)}</span><b class="grow cut">${esc(it.slug)}</b><span class="badge ${it.status === "would_migrate" ? "ok" : ""}">${esc(it.status)}</span></div>`,
          )
          .join("") || '<div class="empty">未发现待迁移的旧版工作流文件</div>'
      }</div>
      <div class="row end">${btn("close", "", "关闭", "ghost")}${list.some((x) => x.status === "would_migrate") ? `<button type="button" class="primary" id="wfMigApply">${ico("check", 13)} 确认迁移并归档</button>` : ""}</div>`;
    modal("旧版工作流迁移 (/migrate-workflows)", html);
    const applyBtn = $("#wfMigApply");
    if (applyBtn)
      applyBtn.onclick = async () => {
        applyBtn.disabled = true;
        try {
          const res = await api("migrate_workflows", { apply: true });
          toast(`已迁移 ${fmt(res.migrated_count)} 个工作流，跳过 ${fmt(res.skipped_count)} 个`);
          loadSlashCommands().catch(() => {});
          $("#modal").close();
        } catch (err) {
          toast(err.message);
          applyBtn.disabled = false;
        }
      };
  } catch (err) {
    modal("旧版工作流迁移", `<p class="danger">${esc(err.message)}</p>`);
  }
}
async function openScheduleModal() {
  modal("定时计划管理器 (/schedule)", '<div class="empty pulse">加载计划任务…</div>');
  try {
    const jobsList = await api("schedule_list", { include_inactive: true });
    const html = `<p>支持一次性（<code>in 5m</code>、<code>at 14:30</code>）与周期性（<code>every 10m</code>、5 字段 cron <code>*/5 * * * *</code>）。</p>
      <div class="row spine-form-row wrap" style="margin-bottom:12px"><input id="schedSpec" placeholder="如 in 5m / every 10m / */5 * * * *" style="width:210px"><input id="schedPrompt" class="grow" placeholder="要执行的指令或提示词"><button type="button" class="primary sm" id="schedAddBtn">${ico("plus", 12)} 添加计划</button></div>
      <div class="spine-list">${
        jobsList
          .map(
            (j) =>
              `<div class="spine-row row"><div class="grow cut"><b>${esc(j.spec)}</b> <span class="badge ${j.status === "active" ? "ok" : ""}">${esc(j.status)}</span><small>${esc(j.prompt)}</small><small class="dim">ID: ${esc(j.id)} · 下次运行: ${esc(j.next_run_at || "—")} · 已执行 ${fmt(j.run_count)} 次</small></div>${j.status === "active" ? `<button type="button" class="ghost sm danger sched-cancel-btn" data-id="${esc(j.id)}">取消</button>` : ""}</div>`,
          )
          .join("") || '<div class="empty">当前工作区暂无计划任务</div>'
      }</div>`;
    modal("定时计划管理器 (/schedule)", html);
    $("#schedAddBtn").onclick = async () => {
      const spec = $("#schedSpec")?.value.trim();
      const prompt = $("#schedPrompt")?.value.trim();
      if (!spec || !prompt) return toast("请填写时间表达式与指令内容");
      try {
        await api("schedule_add", { spec, prompt, session_id: chat()?.engine_session_id || "" });
        toast("已添加定时计划");
        await openScheduleModal();
      } catch (err) {
        toast(err.message);
      }
    };
    for (const cb of $("#modal").querySelectorAll(".sched-cancel-btn"))
      cb.onclick = async () => {
        try {
          await api("schedule_cancel", { id: cb.dataset.id });
          toast("已取消计划任务");
          await openScheduleModal();
        } catch (err) {
          toast(err.message);
        }
      };
  } catch (err) {
    modal("定时计划管理器", `<p class="danger">${esc(err.message)}</p>`);
  }
}
async function openSwarmModal(swarmId = null) {
  modal("Swarm 协作看板 (/swarm)", '<div class="empty pulse">加载协作看板…</div>');
  try {
    const st = await api("swarm_status", swarmId ? { swarm_id: swarmId } : {});
    const swarms = st.swarms || [];
    const cur = st.swarm;
    const members = st.members || [];
    const posts = st.posts || [];
    const highlightMentions = (txt) =>
      esc(txt).replace(/@([A-Za-z0-9][A-Za-z0-9_-]{0,31})/g, '<span class="swarm-mention">@$1</span>');
    const html = `<div class="row spine-form-row wrap" style="margin-bottom:10px">
        <select id="swSel" class="grow">${swarms.map((s) => `<option value="${esc(s.id)}" ${cur && cur.id === s.id ? "selected" : ""}>${esc(s.title)} (${esc(s.id)} · ${fmt(s.member_count)} 成员)</option>`).join("") || '<option value="">暂无 Swarm</option>'}</select>
        <input id="swNewTitle" placeholder="新 Swarm 标题" style="width:160px">
        <button type="button" class="primary sm" id="swCreateBtn">${ico("plus", 12)} 新建 Swarm</button>
      </div>
      ${
        cur
          ? `<div class="why-chips" style="margin-bottom:10px"><span class="badge ok">${esc(cur.status)}</span><span class="mtag">成员 ${fmt(members.length)}</span><span class="mtag">消息 ${fmt(st.post_count)}</span>${members.map((m) => `<span class="mtag ${m.state === "working" ? "local" : ""}">@${esc(m.name)} (${esc(m.state)})</span>`).join("")}</div>
            <div style="max-height:36vh;overflow:auto;margin-bottom:10px">${
              posts
                .map(
                  (p) =>
                    `<div class="swarm-post"><div class="row"><b>#${fmt(p.seq)} ${esc(p.sender)}</b><span class="grow"></span><small>${esc((p.created_at || "").slice(0, 19).replace("T", " "))}</small></div><div style="margin-top:4px;white-space:pre-wrap">${highlightMentions(p.text)}</div></div>`,
                )
                .join("") || '<div class="empty">看板暂无消息</div>'
            }</div>
            <div class="row spine-form-row"><input id="swPostText" class="grow" placeholder="发送看板消息（支持 @worker 或 @all）…"><button type="button" class="primary sm" id="swPostBtn">${ico("send-horizontal", 12)} 发送</button></div>`
          : '<div class="empty">尚无协作 Swarm，在上方输入标题创建一个新协作看板。</div>'
      }`;
    modal("Swarm 协作看板 (/swarm)", html);
    const swSel = $("#swSel");
    if (swSel && swarms.length) swSel.onchange = () => openSwarmModal(swSel.value);
    $("#swCreateBtn").onclick = async () => {
      const title = $("#swNewTitle")?.value.trim() || "FoM Swarm";
      try {
        const res = await api("swarm_create", { title });
        toast(`已创建 Swarm：${res.swarm.title}`);
        await openSwarmModal(res.swarm.id);
      } catch (err) {
        toast(err.message);
      }
    };
    const postBtn = $("#swPostBtn");
    if (postBtn && cur)
      postBtn.onclick = async () => {
        const text = $("#swPostText")?.value.trim();
        if (!text) return;
        try {
          await api("swarm_post", { swarm_id: cur.id, sender: "user", text });
          await openSwarmModal(cur.id);
        } catch (err) {
          toast(err.message);
        }
      };
  } catch (err) {
    modal("Swarm 协作看板", `<p class="danger">${esc(err.message)}</p>`);
  }
}
function openVectorEditModal(item, scope, reloadFn) {
  const isEdit = !!item;
  modal(
    isEdit ? `编辑向量词条 · ${item.id}` : `新建向量词条 (${scope === "global" ? "全局总库" : "工作区库"})`,
    `<label>标题</label><input id="vecTitle" class="wide" value="${esc(item?.title || "")}" placeholder="简洁标题">
     <label>正文内容</label><textarea id="vecContent" rows="5" placeholder="输入知识条目、约定或结论…">${esc(item?.content || "")}</textarea>
     <div class="row spine-form-row"><div class="grow"><label>标签（逗号分隔）</label><input id="vecTags" class="wide" value="${esc((item?.tags || []).join(", "))}" placeholder="architecture, auth"></div><div style="width:150px"><label>命名空间</label><input id="vecNs" class="wide" value="${esc(item?.namespace || "default")}"></div></div>
     <div class="row end">${btn("close", "", "取消", "ghost")}<button type="button" class="primary" id="vecSaveBtn">${ico("check", 13)} 保存</button></div>`,
  );
  $("#vecTitle")?.focus();
  $("#vecSaveBtn").onclick = async () => {
    const title = $("#vecTitle")?.value.trim() || "";
    const content = $("#vecContent")?.value.trim() || "";
    if (!title && !content) return toast("标题和正文不能同时为空");
    const tags = ($("#vecTags")?.value || "").split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    const namespace = $("#vecNs")?.value.trim() || "default";
    try {
      if (isEdit) {
        await api("vector_update", { item_id: item.id, scope: item.scope || scope, title, content, tags, namespace, actor: "human" });
        toast("已更新向量词条");
      } else {
        await api("vector_upsert", { scope, title, content, tags, namespace, origin: "user", author: "human", actor: "human" });
        toast("已新增向量词条");
      }
      $("#modal").close();
      await reloadFn();
    } catch (err) {
      toast(err.message);
    }
  };
}
async function openVectorHistoryModal(itemId, scope, reloadFn) {
  modal(`修订历史 · ${itemId}`, '<div class="empty pulse">加载修订记录…</div>');
  try {
    const revs = await api("vector_history", { item_id: itemId, scope, limit: 30 });
    modal(
      `修订历史 · ${itemId}`,
      revs.length
        ? `<div class="spine-list">${revs
            .map(
              (r) =>
                `<div class="spine-row"><div class="row"><span class="badge">v${fmt(r.version)}</span><span class="mtag">${esc(r.action)}</span><span class="mtag local">${esc(r.actor)}</span><small class="grow">${esc((r.created_at || "").slice(0, 19).replace("T", " "))}</small><button type="button" class="ghost sm vec-restore-btn" data-rev="${esc(r.rev_id)}">${ico("rotate-ccw", 12)} 回滚此版本</button></div><div style="margin-top:5px"><b>${esc(r.prev_title)}</b><div class="vec-content">${esc(r.prev_content)}</div></div></div>`,
            )
            .join("")}</div>`
        : '<div class="empty">该词条尚无历史修订版本</div>',
    );
    for (const rb of $("#modal").querySelectorAll(".vec-restore-btn"))
      rb.onclick = async () => {
        rb.disabled = true;
        try {
          await api("vector_restore", { item_id: itemId, rev_id: rb.dataset.rev, scope, actor: "human" });
          toast("已回滚到所选修订版本");
          $("#modal").close();
          await reloadFn();
        } catch (err) {
          toast(err.message);
          rb.disabled = false;
        }
      };
  } catch (err) {
    modal("修订历史", `<p class="danger">${esc(err.message)}</p>`);
  }
}
function openVectorImportModal(scope, reloadFn) {
  modal(
    `导入本地文件至${scope === "global" ? "全局总向量库" : "工作区向量库"}`,
    `<label>文件路径</label><div class="row"><input id="vImpPath" class="grow" placeholder="选择或输入本地文本 / Markdown / 代码文件路径"><button type="button" class="ghost" id="vImpPick">浏览</button></div>
     <div class="row spine-form-row"><div class="grow"><label>标签（逗号分隔）</label><input id="vImpTags" class="wide" placeholder="docs, imported"></div><div style="width:120px"><label>分块字符数</label><input id="vImpChunk" type="number" class="wide" value="900"></div><div style="width:120px"><label>命名空间</label><input id="vImpNs" class="wide" value="default"></div></div>
     <div class="row end">${btn("close", "", "取消", "ghost")}<button type="button" class="primary" id="vImpGo">${ico("upload", 13)} 开始切分导入</button></div>`,
    true,
  );
  $("#vImpPick").onclick = async () => {
    const p = await api("file");
    if (p) $("#vImpPath").value = p;
  };
  $("#vImpGo").onclick = async () => {
    const fp = $("#vImpPath")?.value.trim();
    if (!fp) return toast("请选择要导入的文件");
    const btnEl = $("#vImpGo");
    btnEl.disabled = true;
    try {
      const res = await api("vector_import_file", {
        file_path: fp,
        scope,
        chunk_chars: Number($("#vImpChunk")?.value || 900),
        namespace: $("#vImpNs")?.value.trim() || "default",
        tags: ($("#vImpTags")?.value || "").split(/[,，]/).map((s) => s.trim()).filter(Boolean),
      });
      toast(`已切分导入 ${fmt(res.chunks)} 条向量知识`);
      $("#modal").close();
      await reloadFn();
    } catch (err) {
      toast(err.message);
      btnEl.disabled = false;
    }
  };
}
async function openVectorConfigModal(reloadFn) {
  modal("Embedding 配置", '<div class="empty pulse">读取配置…</div>', true);
  try {
    const cfg = await api("vector_config_get");
    modal(
      "Embedding 向量化配置",
      `<label>向量化模式</label><select id="vcMode" class="wide"><option value="auto" ${cfg.embedding_mode === "auto" ? "selected" : ""}>auto（优先已配置供应商，离线回退本地特征哈希）</option><option value="local" ${cfg.embedding_mode === "local" ? "selected" : ""}>local（纯本地离线 0 依赖特征哈希）</option><option value="provider" ${cfg.embedding_mode === "provider" ? "selected" : ""}>provider（强制使用模型供应商 Embedding）</option></select>
       <label>供应商 Embedding 模型（可选，如 openai/text-embedding-3-small 或 ollama/nomic-embed-text）</label><input id="vcModel" class="wide" value="${esc(cfg.embedding_model || "")}">
       <label>本地特征维度</label><input id="vcDim" type="number" class="wide" value="${esc(cfg.local_dim || 384)}">
       <small class="dim" style="display:block;margin-top:8px">当前 remote_data 策略：${cfg.remote_data ? "允许远端" : "仅限本机回环 (fail-closed)"}</small>
       <div class="row end">${btn("close", "", "取消", "ghost")}<button type="button" class="primary" id="vcSave">${ico("check", 13)} 保存配置</button></div>`,
      true,
    );
    $("#vcSave").onclick = async () => {
      try {
        await api("vector_config_set", {
          scope: "workspace",
          embedding_mode: $("#vcMode")?.value || "auto",
          embedding_model: $("#vcModel")?.value.trim() || "",
          local_dim: Number($("#vcDim")?.value || 384),
        });
        toast("Embedding 配置已保存（可点击「重建索引」应用到已有词条）");
        $("#modal").close();
        await reloadFn();
      } catch (err) {
        toast(err.message);
      }
    };
  } catch (err) {
    modal("Embedding 配置", `<p class="danger">${esc(err.message)}</p>`, true);
  }
}
async function runSlashCommand(rawText) {
  const m = String(rawText || "").trim().match(/^\/([A-Za-z0-9][A-Za-z0-9_-]*)(?:\s+([\s\S]*))?$/);
  if (!m) return false;
  const cmd = m[1].toLowerCase();
  const argText = (m[2] || "").trim();
  if (cmd === "selfmod") return false;
  if (cmd === "plugin" && !argText) {
    openPluginModal();
    return true;
  }
  if (cmd === "migrate-agent-settings" && !/--apply\b/i.test(argText)) {
    openMigrateAgentModal();
    return true;
  }
  if (cmd === "migrate-workflows" && !/--apply\b/i.test(argText)) {
    openMigrateWorkflowsModal();
    return true;
  }
  if (cmd === "schedule" && (!argText || /^list$/i.test(argText))) {
    openScheduleModal();
    return true;
  }
  if (cmd === "swarm" && (!argText || /^(status|list)$/i.test(argText))) {
    openSwarmModal();
    return true;
  }
  if (cmd === "btw") {
    if (!argText) {
      toast("请在 /btw 后输入快速问题，例如：/btw 这个正则怎么写？");
      return true;
    }
    btwState = { question: argText, answer: "", loading: true, error: null, model: "" };
    paintBtwCard();
    try {
      const res = await api("exec_slash_command", { text: rawText, chat_id: active, model: model() });
      btwState = {
        question: argText,
        answer: res.answer || "",
        reasoning: res.reasoning_text || "",
        model: res.model || "",
        loading: false,
        error: res.error || null,
      };
    } catch (err) {
      btwState = { question: argText, answer: "", loading: false, error: err.message || String(err), model: "" };
    }
    paintBtwCard();
    return true;
  }
  if (cmd === "compact") {
    try {
      const res = await api("exec_slash_command", { text: rawText, chat_id: active });
      const info = res.result || {};
      toast(info.compacted ? `上下文已压缩（释放 ${fmt(info.compacted_count || 0)} 条历史消息）` : info.reason || "已完成上下文压缩检查");
    } catch (err) {
      toast(err.message);
    }
    return true;
  }
  if (["plugin", "schedule", "migrate-agent-settings", "migrate-workflows"].includes(cmd)) {
    try {
      const res = await api("exec_slash_command", { text: rawText, chat_id: active });
      if (res.error) toast(res.error);
      else toast(`/${cmd} 执行完成`);
      if (cmd === "plugin") openPluginModal();
      else if (cmd === "schedule") openScheduleModal();
      loadSlashCommands().catch(() => {});
    } catch (err) {
      toast(err.message);
    }
    return true;
  }
  const resolved = await api("exec_slash_command", { text: rawText, chat_id: active });
  if (cmd === "run-workflow" && resolved.result && resolved.result.ok !== undefined) {
    modal("工作流执行结果", `<pre>${esc(JSON.stringify(resolved.result, null, 2))}</pre>`);
    return true;
  }
  if (cmd === "swarm" && resolved.swarm && !resolved.resolved) {
    openSwarmModal(resolved.swarm.id);
    return true;
  }
  const dir = resolved.resolved || resolved;
  return {
    slash_mode: dir.mode || cmd,
    read_only: !!dir.read_only,
    system_directive: dir.system_directive || "",
    max_turns_override: dir.max_turns_override ?? null,
    effective_prompt: dir.effective_prompt || rawText,
  };
}
async function send(overrideReq = null) {
  hideSlashMenu();
  if (!overrideReq && /^\/selfmod(?:\s|$)/i.test(draft.trim())) {
    selfmodMode = true;
    draft = draft.trim().replace(/^\/selfmod\s*/i, "");
    if ($("#draft")) {
      $("#draft").value = draft;
      $("#draft").style.height = "auto";
    }
  }
  if (!overrideReq && selfmodMode) return sendSelfmod();
  if (uploads) return toast("附件仍在载入");
  const rawInput = overrideReq ? overrideReq.text : draft.trim();
  if (launching || (!rawInput && !files.length) || jobs.has(active)) return;
  let slashMeta = null;
  if (!overrideReq && rawInput.startsWith("/")) {
    const handled = await runSlashCommand(rawInput);
    if (handled === true) {
      draft = "";
      if ($("#draft")) {
        $("#draft").value = "";
        $("#draft").style.height = "auto";
      }
      return;
    }
    if (handled && typeof handled === "object") slashMeta = handled;
  }
  const req = {
    id: active,
    root: S.root,
    text: rawInput || "请查看并说明这些附件。",
    files: overrideReq ? [] : [...files],
    approved: true,
    model: model(),
    profile: P.profile,
    context: P.context,
    ...(slashMeta
      ? {
          slash_mode: slashMeta.slash_mode,
          read_only: slashMeta.read_only,
          system_directive: slashMeta.system_directive,
          max_turns_override: slashMeta.max_turns_override,
        }
      : {}),
    ...(overrideReq || {}),
  };
  launching = true;
  try {
    const id = await api("start", req);
    const j = {
      root: req.root,
      native: isNativeModel(req.model),
      live: "",
      reasoning: "",
      progress: isNativeModel(req.model) ? "正在启动原生引擎…" : "正在连接宿主…",
      started: Date.now(),
      turn: 0,
      calls: 0,
      steps: [],
      rev: 0,
      title: req.text.slice(0, 42),
    };
    jobs.set(id, j);
    drafts.delete(req.id || req.root);
    if (req.root === S.root) {
      let c = S.chats.find((x) => x.id === id);
      if (!c) {
        c = { id, title: j.title, model: req.model, messages: [] };
        S.chats.unshift(c);
      }
      c.messages.push({ role: "user", text: req.text, files: req.files, created_at: Date.now() / 1000 });
      if (active === req.id) {
        files = [];
        draft = "";
        restore(id);
        render();
      } else renderRecent();
    }
    pollJobs();
  } finally {
    launching = false;
  }
}
function openProject(s, id = null) {
  stash();
  S = s;
  restore(id);
  search = "";
  refresh(s);
}
function transferDialog(id) {
  if (jobs.has(id))
    return toast("请等该会话完成或停止后再迁移。其他会话无需停止。");
  const c = S.chats.find((x) => x.id === id);
  let dest = "";
  modal(
    "迁移会话",
    `<b>${esc(c.title)}</b><p>${c.messages.length} 条消息 · ${c.messages.reduce((n, m) => n + (m.files || []).length, 0)} 个附件</p><label>当前工作区</label><p>${esc(S.root)}</p><label>目标工作区</label><div class="row"><input id="target" class="grow" placeholder="选择或输入绝对路径" list="roots"><datalist id="roots">${(
      P.roots || []
    )
      .filter((r) => r !== S.root)
      .map((r) => `<option value="${esc(r)}">`)
      .join(
        "",
      )}</datalist><button class="ghost" id="browse">选择目录</button></div><label class="row"><input type="checkbox" id="keep" checked> 保留当前工作区的对话副本</label><p>将完整消息和附件复制到目标工作区。下次发送会用新宿主会话接手，带入历史正文（最多 48,000 字符）和附件位置。不会执行旧指令或搬动项目文件、宿主日志、记忆库。未发送的草稿不迁移。</p><div class="row end">${btn("close", "", "取消", "ghost")}<button class="primary" id="goMove">复制并打开</button></div>`,
  );
  $("#browse").onclick = async () => {
    dest = await api("target");
    if (dest) $("#target").value = dest;
  };
  $("#keep").onchange = () =>
    ($("#goMove").textContent = $("#keep").checked
      ? "复制并打开"
      : "移动并打开");
  $("#goMove").onclick = async () => {
    dest = $("#target").value.trim();
    if (!dest) return toast("请先选择目标目录");
    let move = !$("#keep").checked;
    let go = $("#goMove");
    go.disabled = true;
    try {
      await saving;
      const r = await api("transfer", { id, dest, move });
      $("#modal").close();
      openProject(r.snapshot, r.id);
      toast(move ? "会话已移动" : "已在目标工作区打开副本");
    } finally {
      go.disabled = false;
    }
  };
}
async function background() {
  const css = document.documentElement.style;
  if (!P.wallpaper) {
    css.removeProperty("--picture");
    css.removeProperty("--alpha");
    return;
  }
  css.setProperty("--picture", `url('${await api("image", P.wallpaper)}')`);
  css.setProperty("--alpha", ".46");
}
function newChat() {
  if (active) stash();
  restore(null);
  search = "";
  render();
  $("#draft").focus();
}
function selfmodStatusInfo(status, job) {
  const phase = job?.phase || "";
  return (
    {
      running: phase === "verifying" ? "正在验证并取证" : "正在修改源码",
      verifying: "正在验证并取证",
      verified: "验证通过 · 可切换",
      rejected: "验证未通过",
      error: "出错",
      cancelled: "已停止",
      adopted: "已切换",
      rolled_back: "已回退",
    }[status] ||
    status ||
    ""
  );
}
function evKey(cid, name) {
  return cid + "|" + name;
}
function hydrateEvidence(root = document) {
  root.querySelectorAll("img[data-ev-cid]").forEach(async (img) => {
    if (img.dataset.loading || img.getAttribute("src")) return;
    img.dataset.loading = "1";
    const cid = img.dataset.evCid,
      name = img.dataset.evName,
      key = evKey(cid, name);
    try {
      let url = evidenceCache.get(key);
      if (!url) {
        url = await api("forge_evidence", { candidate: cid, name });
        evidenceCache.set(key, url);
      }
      img.src = url;
    } catch (e) {
      img.replaceWith(
        Object.assign(document.createElement("span"), {
          className: "dim",
          textContent: "截图 " + name + " 不可用",
        }),
      );
    }
  });
}
function selfmodEvidenceHtml(sm) {
  const cid = sm.candidate,
    r = sm.report || {},
    ev = r.evidence || {};
  let h = "";
  const shots = ev.screenshots || [];
  if (shots.length || ev.recording) {
    h += `<div class="sm-evidence"><div class="sm-sub">${ico("monitor", 14)} 真实启动并操作应用取证${ev.elapsed_s ? " · " + esc(ev.elapsed_s) + "s" : ""}</div><div class="sm-shots">`;
    for (const name of shots)
      h += `<img class="ev-shot" data-ev-cid="${esc(cid)}" data-ev-name="${esc(name)}" data-act="evView" data-v="${esc(cid)}|${esc(name)}" alt="${esc(name)}" title="点击放大 · ${esc(name)}">`;
    if (ev.recording)
      h += `<div class="ev-rec"><img class="ev-shot" data-ev-cid="${esc(cid)}" data-ev-name="${esc(ev.recording)}" data-act="evView" data-v="${esc(cid)}|${esc(ev.recording)}" alt="操作录屏" title="点击放大 · 操作录屏"><small>${ico("play", 12)} 操作录屏</small></div>`;
    h += `</div>`;
    const steps = ev.steps || [];
    if (steps.length)
      h += `<details><summary>操作步骤 ${steps.filter((x) => x.ok).length}/${steps.length}</summary><ul class="sm-steps-list">${steps.map((x) => `<li class="${x.ok ? "" : "danger"}">${x.ok ? "✓" : "✗"} ${esc(x.name)} <small>${esc(x.detail || "")}</small></li>`).join("")}</ul></details>`;
    if (ev.error) h += `<p class="danger">${esc(ev.error)}</p>`;
    h += `</div>`;
  }
  const logs = [];
  if (ev.candidate_log)
    logs.push(
      `<details><summary>候选应用真实运行日志</summary><pre>${esc(ev.candidate_log)}</pre></details>`,
    );
  if (r.tests)
    logs.push(
      `<details><summary>单元测试 ${r.tests.ok ? "通过" : "失败"}</summary><pre>${esc(r.tests.output || "")}</pre></details>`,
    );
  if (r.smoke)
    logs.push(
      `<details><summary>独立桌面冒烟 ${r.smoke.ok ? "通过" : "失败"}</summary><pre>${esc(r.smoke.output || "")}</pre></details>`,
    );
  if (r.page_handshake)
    logs.push(
      `<p class="${r.page_handshake.ok ? "" : "danger"}">${r.page_handshake.ok ? "✓ 真实 WebView 桥接握手" : "✗ 页面握手失败"}：${esc(r.page_handshake.detail || "")}</p>`,
    );
  return h + logs.join("");
}
function selfmodCardHtml(sm, inline = false) {
  const st = sm.status || "",
    job = forgeData?.job?.candidate === sm.candidate ? forgeData.job : null;
  const active = ["running", "verifying"].includes(st) || (st === "done" && sm.phase === "verifying");
  const statusText = selfmodStatusInfo(st, job || (active ? { phase: "verifying" } : null));
  let h = `<div class="selfmod-card ${esc(st)}"><div class="row sm-head"><span class="sm-badge">${ico("refresh-cw", 14)}</span><b class="grow cut">${esc(sm.title || "自修改")}</b><span class="badge sm-status">${esc(statusText)}</span></div>`;
  if (sm.goal) h += `<p class="sm-goal">${esc(sm.goal)}</p>`;
  if (active) {
    const j = job || {};
    const stage = /取证/.test(j.live || "")
      ? 3
      : /测试/.test(j.live || "") || j.phase === "verifying"
        ? 2
        : 1;
    h += `<div class="sm-stage">${["修改源码", "运行完整测试", "启动应用取证", "等待确认"].map((t, i) => `<span class="${i + 1 < stage ? "done" : i + 1 === stage ? "on" : ""}">${i + 1 < stage ? "✓" : i + 1}.${esc(t)}</span>`).join("")}</div><div class="sm-progress"><div class="sm-bar"><i></i></div><p>${esc(j.live || j.event || (j.phase === "verifying" ? "正在验证候选版本…" : "模型正在修改源码…"))}</p><small><span class="sm-elapsed">${esc(j.elapsed ?? 0)}s</span> · ${fmt(j.events || 0)} 个操作 · ${esc(j.phase || "")}</small>${(j.trace || []).length ? `<div class="sm-trace">${j.trace.slice(-6).map((x) => `<span class="mtag">${esc(x)}</span>`).join("")}</div>` : ""}</div>`;
  } else {
    if (sm.adopted)
      h += `<p class="sm-done">${ico("check", 14)} 已切换到新版本 ${esc(sm.generation || "")}，旧版本保留为回退点位记录。</p>`;
    else if (sm.rolled_back)
      h += `<p class="sm-done">${ico("rotate-ccw", 14)} 已回退此版本。</p>`;
    else if (st === "verified" && sm.adoptable)
      h += `<p class="sm-done">${ico("check", 14)} 测试、真实启动与操作取证均已通过。</p>`;
    if (sm.error) h += `<p class="danger">${esc(sm.error)}</p>`;
    if ((sm.changed || []).length)
      h += `<div class="sm-changed"><small>改动文件：</small>${sm.changed.map((x) => `<span class="badge">${esc(x)}</span>`).join(" ")}</div>`;
    h += selfmodEvidenceHtml(sm);
    if (sm.diff)
      h += `<details class="sm-diff"><summary>完整差异 diff</summary><pre>${esc(sm.diff)}</pre></details>`;
    if (st === "verified" && sm.adoptable && !sm.adopted && !sm.rolled_back)
      h += `<div class="row sm-actions"><button class="primary" data-act="selfSwitch" data-v="${esc(sm.candidate)}">${ico("check", 14)} 确定，切换到新版本</button>${!inline ? btn("selfDismiss", "x", "稍后", "ghost", "", sm.candidate) : ""}</div>`;
    if (sm.adopted && !sm.rolled_back && (!forgeData || forgeData.active?.at(-1) === sm.generation))
      h += `<div class="row sm-actions"><button class="ghost" data-act="selfRollback" data-v="${esc(sm.candidate)}">${ico("rotate-ccw", 14)} 回退到上一版</button></div>`;
  }
  h += `</div>`;
  return h;
}
function selfmodMessageHtml(m, j) {
  const sm = m.selfmod || {};
  return `<div class="message selfmod-msg"><div class="row msghead">${logo}<b>FoM 自修改</b><span class="mtag local">自修改</span><span class="grow"></span><small>${esc(selfmodStatusInfo(sm.status, forgeData?.job))}</small></div>${m.text ? `<div class="prose">${md(m.text)}</div>` : ""}${selfmodCardHtml(sm, true)}${!sm.candidate && m.error ? `<div class="danger">${esc(m.error)}</div>` : ""}</div>`;
}
function selfmodHudHtml() {
  const j = forgeData?.job;
  if (!j || !j.in_chat) return "";
  const cid = j.candidate,
    st = j.status || "running";
  const active = ["running", "verifying", "done"].includes(st);
  if (!active && selfmodDismissed.has(cid)) return "";
  const l = forgeData.latest || {};
  if (l.adopted_generation || l.status === "adopted" || l.status === "rolled_back") return "";
  const sm = {
    candidate: cid,
    status: st,
    phase: j.phase,
    title: j.title || l.title || j.goal,
    goal: j.goal,
    changed: l.changed || [],
    diff: l.diff || "",
    report: l.report || {},
    adoptable: !!(l.report?.ok && st === "verified" && !l.adopted_generation),
    adopted: !!l.adopted_generation,
    generation: l.adopted_generation,
    error: j.error || "",
  };
  if (active) {
    return `<div class="selfmod-hud running"><div class="row sm-head"><span class="sm-badge">${ico("refresh-cw", 15)}</span><div class="grow"><b>自修改小窗 · ${esc(sm.title || "")}</b><small><span class="sm-elapsed">${esc(j.elapsed ?? 0)}s</span> · ${esc(j.phase === "verifying" ? "正在验证并取证" : "正在修改源码")}</small></div><span class="badge">${esc(selfmodStatusInfo(st, j))}</span>${btn("selfCancel", "square", "停止", "ghost", "停止自修改")}</div><div class="sm-progress"><div class="sm-bar"><i></i></div><p>${esc(j.live || j.event || "模型正在思考如何修改源码…")}</p>${(j.trace || []).length ? `<div class="sm-trace">${j.trace.slice(-6).map((x) => `<span class="mtag">${esc(x)}</span>`).join("")}</div>` : ""}</div></div>`;
  }
  let h = `<div class="selfmod-hud done">${selfmodCardHtml(sm, false)}`;
  if (!(st === "verified" && sm.adoptable))
    h += `<div class="row end">${btn("selfDismiss", "x", "关闭小窗", "ghost", "", cid)}</div>`;
  return h + `</div>`;
}
function paintSelfmod() {
  let box = $("#selfmod-hud");
  if (!box) {
    box = document.createElement("div");
    box.id = "selfmod-hud";
    document.body.append(box);
  }
  const html = selfmodHudHtml();
  if (!html) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  document.body.append($("#toast"));
  box.innerHTML = html;
  hydrateEvidence(box);
}
async function fetchForgeState() {
  if (typeof forgeSnapshot !== "function" || !window.pywebview) return null;
  try {
    const s = await forgeSnapshot();
    if (s && !s.error) {
      forgeData = s;
      return s;
    }
  } catch (e) {}
  return null;
}
async function reloadChatSnapshot() {
  try {
    const s = await api("snapshot");
    const keep = active;
    S = s;
    P = { ...structuredClone(defaults), ...s.prefs };
    if (keep && S.chats.some((c) => c.id === keep)) active = keep;
    render();
    paintSelfmod();
  } catch (e) {}
}
async function selfmodTick() {
  if (selfmodTicking) return;
  selfmodTicking = true;
  try {
    const prev = forgeData?.job
      ? `${forgeData.job.candidate}:${forgeData.job.status}:${forgeData.job.phase}:${forgeData.job.events}`
      : "";
    const s = await fetchForgeState();
    if (!s) return;
    const j = s.job || {};
    if (!j.in_chat) {
      if (selfmodTimer) {
        clearInterval(selfmodTimer);
        selfmodTimer = null;
      }
      return;
    }
    const now = `${j.candidate}:${j.status}:${j.phase}:${j.events}`;
    const terminal = ["verified", "rejected", "error", "cancelled"].includes(j.status);
    if (prev !== now || terminal) {
      if (terminal) {
        const fkey = j.candidate + ":" + j.status + ":" + (s.forge_running ? "1" : "0");
        if (!selfmodRefreshed.has(fkey)) {
          selfmodRefreshed.add(fkey);
          await reloadChatSnapshot();
        }
        if (j.status === "verified" && !s.forge_running && j.chat_id === active && !selfmodPrompts.has(j.candidate)) {
          selfmodPrompts.add(j.candidate);
          await promptSelfmodSwitch(j.candidate);
        }
      }
    }
    paintSelfmod();
    if (terminal && !s.forge_running && selfmodTimer) {
      clearInterval(selfmodTimer);
      selfmodTimer = null;
    }
  } finally {
    selfmodTicking = false;
  }
}
function startSelfmodWatch() {
  if (!selfmodTimer) selfmodTimer = setInterval(selfmodTick, 800);
  selfmodTick();
}
async function promptSelfmodSwitch(cid) {
  if (typeof forgeSwitchVersion !== "function") return;
  try {
    const r = await forgeSwitchVersion(cid);
    if (r && r.switched) toast("已切换到新版本，正在重启 FoM…");
    else if (r && r.cancelled) toast("已取消切换，可稍后在自修改小窗中点击切换");
  } catch (e) {
    toast(e.message || String(e));
  }
}
async function bootstrapSelfmod() {
  const s = await fetchForgeState();
  if (!s) return;
  paintSelfmod();
  const j = s.job || {};
  if (j.in_chat && ["running", "verifying", "done"].includes(j.status)) startSelfmodWatch();
}
async function sendSelfmod() {
  if (uploads) return toast("附件仍在载入");
  if (launching) return;
  if (forgeData?.job?.in_chat && ["running", "verifying", "done"].includes(forgeData.job.status))
    return toast("已有自修改在运行，请等待完成或先停止");
  const goal = draft.trim();
  if (!goal) return toast("先描述一项要 FoM 自己改进的目标");
  if (typeof forgeChatStart !== "function") return toast("自修改功能不可用");
  const req = {
    goal,
    files: [...files],
    approved: true,
    in_chat: true,
    chat_id: active,
    root: S.root,
    model: model(),
    resolved: chat()?.resolved || null,
    profile: P.profile,
    context: P.context,
  };
  launching = true;
  try {
    const r = await forgeChatStart(req);
    if (!r) return;
    drafts.delete(active || S.root);
    files = [];
    draft = "";
    selfmodMode = false;
    if (r.chat_id) active = r.chat_id;
    view = "";
    selfmodPrompts.delete(r.candidate);
    selfmodDismissed.delete(r.candidate);
    selfmodRefreshed.delete(r.candidate + ":verified");
    await reloadChatSnapshot();
    startSelfmodWatch();
    paintSelfmod();
  } catch (e) {
    toast(e.message || String(e));
  } finally {
    launching = false;
  }
}
async function action(a, v, el) {
  if (a.startsWith("forge")) { return forgeAction(a, v); }
  if (a === "selfmode") {
    selfmodMode = !selfmodMode;
    compose();
    if (selfmodMode) {
      $("#draft")?.focus();
      toast("已进入自修改模式：可在当前对话中描述目标并附加图片");
    }
    return;
  }
  if (a === "selfCancel") {
    try {
      await forgeCancelRun();
      toast("正在停止自修改…");
      await selfmodTick();
    } catch (e) {
      toast(e.message || String(e));
    }
    return;
  }
  if (a === "selfSwitch") return promptSelfmodSwitch(v);
  if (a === "selfRollback") {
    try {
      const r = await forgeRollbackVersion(v);
      if (r && r.rolled_back) toast("已回退版本，正在重启 FoM…");
      else if (r && r.cancelled) toast("已取消回退");
    } catch (e) {
      toast(e.message || String(e));
    }
    return;
  }
  if (a === "selfDismiss") {
    selfmodDismissed.add(v);
    paintSelfmod();
    return;
  }
  if (a === "evView") {
    const [cid, ...rest] = String(v || "").split("|");
    const name = rest.join("|");
    const key = evKey(cid, name);
    try {
      let url = evidenceCache.get(key);
      if (!url) {
        url = await api("forge_evidence", { candidate: cid, name });
        evidenceCache.set(key, url);
      }
      modal("取证截图", `<img class="ev-big" src="${esc(url)}" alt="${esc(name)}"><p class="dim">${esc(cid)} · ${esc(name)}</p>`, true);
    } catch (e) {
      toast(e.message || String(e));
    }
    return;
  }
  if (
    (uploads || launching) &&
    [
      "new",
      "chat",
      "choose",
      "visit",
      "pickmodel",
      "transfer",
      "jump",
    ].includes(a)
  )
    return toast("正在载入，请稍候");
  if (a === "more")
    return popup(
      el,
      btn("transfer", "folder-open", "迁移到工作区", "", "", v) +
        btn("rename", "pencil", "重命名", "", "", v) +
        btn("delete", "trash-2", "删除对话", "danger", "", v),
    );
  if (a === "transfer") return transferDialog(v);
  if (a === "projects")
    return popup(
      el,
      btn("choose", "folder-open", "选择工作目录", "") +
        (P.roots || [])
          .filter((x) => x !== S.root)
          .map((r) => btn("visit", "folder-closed", r, "", r, r))
          .join(""),
    );
  if (a === "visit") {
    await saving;
    openProject(await api("visit", v));
    return;
  }
  if (a === "jobs")
    return popup(
      el,
      [...jobs]
        .map(([id, j]) => btn("jump", "activity", j.title, "", j.root, id))
        .join(""),
    );
  if (a === "jump") {
    let j = jobs.get(v);
    if (!j) return;
    if (j.root !== S.root) {
      await saving;
      openProject(await api("visit", j.root), v);
    } else action("chat", v);
    return;
  }
  if (a === "archive") {
    let data = await api("steps", v);
    el.parentElement.innerHTML = timeline(data) || "未找到对应工具记录";
    return;
  }
  if (["extensions", "layout", "settings"].includes(a)) {
    settings(a);
    return;
  }
  if (a === "close") $("#modal").close();
  if (a === "collapse") {
    if ($("#shell").classList.contains("collapsed"))
      persist({
        collapsed: false,
        right:
          innerWidth - (P.leftWidth || 232) - (P.rightWidth || 292) < 450
            ? ""
            : P.right,
      });
    else persist({ collapsed: true });
    render();
  }
  if (a === "new") newChat();
  if (a === "rmFile") {
    files.splice(Number(v), 1);
    paintFiles();
  }
  if (a === "viewFile") {
    let file = JSON.parse(v);
    let url = await api("preview", file);
    modal(
      file.name,
      file.image
        ? `<img style="width:100%;max-height:65vh;object-fit:contain" src="${esc(url)}">`
        : `<p style="user-select:text">${esc(url)}</p>`,
    );
  }
  if (a === "redraft") {
    let last = chat()
      .messages.filter((x) => x.role === "user")
      .at(-1);
    draft = last.text;
    files = [...(last.files || [])];
    compose();
    toast("已恢复草稿，核对已执行的操作后再发送");
  }
  if (a === "continue") {
    files = [];
    draft =
      "请从上一次中断的位置继续。先只读核对已完成的操作和当前状态，避免重复写入、提交或发送。若无法判断上次操作是否成功，请先向我确认。";
    compose();
    $("#draft").focus();
    toast("已准备续接指令，确认后发送");
  }
  if (a === "limits") {
    await saving;
    let s = await api("limits", {
      total: +$("#maxsec").value,
      idle: +$("#idlesec").value,
      retries: +$("#tries").value,
    });
    refresh(s);
    settings("settings");
    toast("运行设置已保存，下轮生效");
  }
  if (a === "send") return send();
  if (a === "steer") return sendSteer();
  if (a === "approve") {
    const decision = el?.dataset?.decision || "deny";
    await api("approve_tool", { approval_id: v, decision });
    pendingApprovals = pendingApprovals.filter(
      (x) => (x.id || x.approval_id) !== v,
    );
    const apSlot = $("#approval-slot");
    if (apSlot) {
      apSlot.innerHTML = approvalBarHtml();
      apSlot.dataset.sig = apSlot.innerHTML;
    }
    toast(
      decision === "deny"
        ? "已拒绝工具调用"
        : decision === "allow_session"
          ? "已允许（本会话自动放行）"
          : "已允许本次工具调用",
    );
    return;
  }
  if (a === "stop") {
    if (jobs.has(active)) jobs.get(active).progress = "正在停止…";
    await api("stop", active);
  }
  if (a === "panel") {
    view = v;
    render();
  }
  if (a === "back") {
    view = "";
    render();
  }
  if (a === "filter") {
    $("#query").classList.toggle("hide");
    if (!$("#query").classList.contains("hide")) $("#query").focus();
    else {
      search = "";
      $("#query").value = "";
      renderRecent();
    }
  }
  if (a === "chat") {
    stash();
    restore(v);
    render();
    return;
  }
  if (a === "rename" || a === "delete") {
    const c = S.chats.find((o) => o.id === v);
    ask(
      a === "rename" ? "重命名对话" : "删除本地对话",
      a === "rename" ? "对话名称" : "删除桌面副本，宿主的原始会话仍会保留。",
      async (val) => {
        if (a === "rename" && !val) return;
        S.chats = await api("edit", {
          id: v,
          delete: a === "delete",
          title: val,
        });
        if (a === "delete") {
          drafts.delete(v);
          if (active === v) restore(null);
        }
        render();
      },
      a === "rename" ? c.title : null,
    );
  }
  if (a === "slashPick") {
    selectSlashItem(v, false);
    return;
  }
  if (a === "closeBtw") {
    btwState = null;
    paintBtwCard();
    return;
  }
  if (a === "copyBtw") {
    if (btwState?.answer) copyText(btwState.answer, "已复制快速回答");
    return;
  }
  if (a === "forkChat") {
    if (!active) return;
    try {
      const r = await api("fork_chat", { chat_id: active, msg_index: Number(v) });
      if (r?.snapshot) {
        openProject(r.snapshot, r.id);
        toast("已从该回复创建独立分支对话");
      }
    } catch (err) {
      toast(err.message);
    }
    return;
  }
  if (a === "reviewChanges") {
    await openReviewModal(v === "" ? null : Number(v));
    return;
  }
  if (a === "approvePlan") {
    await send({
      text: "我已批准上述计划，请立即开始按步骤实施并完成实证验证。",
      read_only: false,
      slash_mode: "",
    });
    return;
  }
  if (a === "translateMsg") {
    await translateMessageAt(Number(v), false);
    return;
  }
  if (a === "translateCot") {
    await translateCotAt(Number(v), true);
    return;
  }
  if (a === "cotMode") {
    const [key, modeVal] = String(v || "").split("|");
    const cur = cotTranslations.get(key);
    if (cur) {
      cur.mode = modeVal || "both";
      cur.open = true;
      thread();
    }
    return;
  }
  if (a === "hideTrans") {
    const cur = msgTranslations.get(v);
    if (cur) {
      cur.open = false;
      thread();
    }
    return;
  }
  if (a === "copyTrans") {
    const cur = msgTranslations.get(v);
    if (cur?.text) copyText(cur.text, "已复制译文");
    return;
  }
  if (a === "copy") {
    const msg = chat()?.messages?.[Number(v)];
    if (!msg) return;
    copyText(msg.text || "", "已复制");
    if (el) {
      el.classList.add("copied");
      const sp = el.querySelector("span");
      const prevTxt = sp ? sp.textContent : "";
      if (sp) sp.textContent = "已复制";
      setTimeout(() => {
        el.classList.remove("copied");
        if (sp) sp.textContent = prevTxt || "复制";
      }, 1500);
    }
    return;
  }
  if (a === "folder" || a === "config") await api(a, v);
  if (a === "choose") {
    await saving;
    let s = await api(a);
    if (s) {
      $("#modal").close();
      openProject(s);
    }
  }
  if (a === "short") {
    if ($(".compose")) {
      slashIdx = 0;
      renderSlashMenu("");
    } else popup(el, quick());
  }
  if (a === "insert") insert(v);
  if (a === "hint") insert(hints[Number(v)]);
  if (a === "attach") {
    $("#picker").click();
  }
  if (a === "ctx") {
    persist({ context: !P.context });
    render();
    if ($("#modal").open) settings(modalTab);
    else toast(P.context ? "工具与偏好检索已开启" : "已关闭附加检索");
  }
  if (a === "mode")
    popup(
      el,
      Object.entries(modes)
        .map(([k, l]) =>
          btn(
            "pickmode",
            P.profile === k ? "check" : "sliders-horizontal",
            l,
            "",
            l,
            k,
          ),
        )
        .join(""),
    );
  if (a === "pickmode") {
    persist({ profile: v });
    compose();
  }
  if (a === "models" || a === "syncModels") {
    let target = a === "models" ? el : $("[data-act=models]");
    popup(target, '<div class="empty">读取模型列表…</div>');
    await syncModels();
    const hasSpine = !!(
      gateway.native_count ||
      gateway.spine_gateway?.running ||
      (!gateway.error && gateway.models.some((m) => m.native_only || m.is_group))
    );
    const pickerHeader = hasSpine
      ? `模型中枢 · ${gateway.models.length} 个可用模型`
      : `Magpie · ${gateway.models.length} 个模型`;
    popup(
      target,
      `<div class="row"><b class="grow">${esc(pickerHeader)}</b>${btn("syncModels", "refresh-cw", "", "icon", "刷新")}</div><input class="wide" id="modelq" placeholder="筛选模型…">${gateway.error ? "<small>网关未连接</small>" : ""}<div id="listmodels"></div>`,
    );
    const pick = () => {
      let q = $("#modelq").value.toLowerCase();
      const entries = Object.entries(models).filter(([k, l]) =>
        [k, l].join(" ").toLowerCase().includes(q),
      );
      const nativeEntries = entries.filter(([k]) => isNativeModel(k));
      const compatEntries = entries.filter(([k]) => !isNativeModel(k));
      const renderOpt = ([k, l]) => {
        const metaKey = k.startsWith("native:")
          ? k.slice(7)
          : k.startsWith("magpie:")
            ? k.slice(7)
            : k;
        const meta = modelMeta[metaKey];
        const badges = modelBadges(meta);
        const iconName =
          model() === k ? "check" : meta?.image ? "image" : "cpu";
        return `<button data-act="pickmodel" data-v="${esc(k)}" class="model-opt" title="${esc(k)}">${ico(iconName)}<span class="cut grow">${esc(l)}</span><span class="model-tags">${badges}</span></button>`;
      };
      $("#listmodels").innerHTML =
        (nativeEntries.length
          ? `<div class="model-group">FoM 原生引擎</div>${nativeEntries.map(renderOpt).join("")}`
          : "") +
        (compatEntries.length
          ? `<div class="model-group">兼容宿主 / 对照</div>${compatEntries.map(renderOpt).join("")}`
          : "") +
        btn("custom", "plus", "其他 Freehand 模型", "");
    };
    $("#modelq").oninput = pick;
    pick();
    $("#modelq").focus();
    let o = $("#pop");
    o.style.top =
      Math.max(
        8,
        Math.min(
          innerHeight - o.offsetHeight - 12,
          target.getBoundingClientRect().top - o.offsetHeight - 6,
        ),
      ) + "px";
    o.style.left =
      Math.max(
        5,
        Math.min(
          innerWidth - o.offsetWidth - 12,
          target.getBoundingClientRect().left,
        ),
      ) + "px";
  }
  if (a === "custom")
    ask(
      "指定模型",
      "使用 Freehand 当前提供商的模型 ID。gs-ds/ 前缀使用 Magpie。",
      (value) => {
        if (
          value &&
          /^[\w.:/-]{1,100}$/.test(value) &&
          !value.startsWith("-")
        ) {
          models[value] = value;
          persist({ custom: value });
          action("pickmodel", value);
        } else toast("模型 ID 格式不正确");
      },
      P.custom || "",
    );
  if (a === "pickmodel") {
    if (v !== model()) {
      let text = draft;
      if (active) stash();
      persist({ model: v });
      active = null;
      draft = text;
      files = [...files];
      drafts.delete(S.root);
      render();
      toast("已切换至新对话，原会话已保留");
    }
  }
  if (a === "right")
    popup(
      el,
      panels()
        .filter((p) => p.slot === "right")
        .map((p) => btn("dock", p.icon, p.title, "", p.title, p.id))
        .join("") +
        "<hr>" +
        btn("layout", "panels-top-left", "管理面板", ""),
    );
  if (a === "dock" || a === "closedock") {
    persist({ right: a === "dock" ? v : "" });
    render();
  }
  if (a === "enable") {
    persist({
      disabled: P.disabled.includes(v)
        ? P.disabled.filter((k) => k !== v)
        : [...P.disabled, v],
    });
    render();
    settings(modalTab);
  }
  if (a === "up" || a === "down") move(v, a === "up" ? -1 : 1);
  if (a === "reset") {
    persist({
      layout: {},
      order: [],
      right: "",
      collapsed: false,
      rightWidth: 292,
      leftWidth: 232,
    });
    view = "";
    render();
    settings(modalTab);
  }
  if (a === "color") {
    persist({ accent: v });
    render();
    settings(modalTab);
  }
  if (a === "backdrop" || a === "clearwall") {
    const f = a === "backdrop" ? await api("backdrop") : "";
    if (f === null) return;
    persist({ wallpaper: f });
    await background();
  }
  if (["import", "sample", "reload", "remove"].includes(a)) {
    if (a === "remove" && !confirm("移除该扩展清单？已保存的笔记不会删除。"))
      return;
    await saving;
    let s = await api(a === "reload" ? "snapshot" : a, v);
    if (s) {
      refresh(s);
      if (a === "remove")
        persist({
          right: P.right || "",
          disabled: P.disabled.filter((k) => k !== v),
          layout: Object.fromEntries(
            Object.entries(P.layout).filter(([k]) => !k.startsWith(v + ":")),
          ),
          order: P.order.filter((k) => !k.startsWith(v + ":")),
        });
      settings(modalTab);
      toast("扩展与配置已更新");
    }
  }
}
document.addEventListener("click", (e) => {
  let b = e.target.closest("[data-act]");
  if (!e.target.closest("#pop") || b) $("#pop").hidden = true;
  if (!e.target.closest("#slash-pop") && !e.target.closest("#draft") && b?.dataset?.act !== "short") {
    hideSlashMenu();
  }
  if (b) action(b.dataset.act, b.dataset.v, b);
});
document.onkeydown = (e) => {
  if ($("#modal").open) return;
  if (e.key === "Escape") {
    $("#pop").hidden = true;
    hideSlashMenu();
  }
  if (e.ctrlKey && ["k", "n"].includes(e.key)) {
    e.preventDefault();
    if (e.key === "k" && $("#shell").classList.contains("collapsed"))
      action("collapse");
    action(e.key === "k" ? "filter" : "new");
  }
};
$("#content").onscroll = (e) => {
  const t = e.target;
  scrollToEnd = t.scrollHeight - t.scrollTop - t.clientHeight < 90;
};
for (let dir of ["l", "r"])
  $("#" + dir + "resize").onpointerdown = (e) => {
    const el = e.target;
    el.setPointerCapture(e.pointerId);
    const key = dir === "l" ? "left" : "right";
    el.onpointermove = (x) => {
      let v = dir === "l" ? x.clientX : innerWidth - x.clientX;
      v = Math.min(
        dir === "l" ? 360 : 480,
        Math.max(dir === "l" ? 180 : 230, v),
      );
      P[key + "Width"] = v;
      document.documentElement.style.setProperty("--" + key, v + "px");
    };
    el.onpointerup = () => {
      el.onpointermove = null;
      persist({ [key + "Width"]: P[key + "Width"] });
      render();
    };
  };
let debounce;
window.onresize = () => {
  clearTimeout(debounce);
  debounce = setTimeout(() => {
    if (S) render();
  }, 160);
};
setInterval(
  () =>
    document
      .querySelectorAll(".clock")
      .forEach((x) => (x.textContent = new Date().toLocaleTimeString())),
  1000,
);
window.addEventListener("focus", async () => {
  if (
    S &&
    !busy &&
    !active &&
    (P.model === "magpie" || P.model === "native") &&
    !$("#modal").open &&
    !$("#draft")?.value
  ) {
    await syncModels();
    if (!busy && !active && !view) compose();
  }
});
window.addEventListener("pywebviewready", async () => {
  refresh(await api("snapshot"));
  loadSlashCommands().catch(() => {});
  loadTranslationState().catch(() => {});
  syncModels().then(() => {
    if (!busy && !$("#modal").open) render();
  });
  await background();
  bootstrapSelfmod().catch(() => {});
});

async function syncModels() {
  gateway = await api("models");
  modelMeta = {};
  for (let k in models)
    if (k.startsWith("magpie:") || k.startsWith("native:")) delete models[k];
  const hasSpine = !!(gateway.native_count || gateway.spine_gateway?.running);
  models.native =
    "FoM 原生 · " + (gateway.selected || (hasSpine ? "模型中枢" : "跟随 Magpie"));
  models.magpie = "Freehand · " + (gateway.selected || (gateway.error ? "未连接" : "跟随网关"));
  for (let m of gateway.models) {
    modelMeta[m.id] = m;
    models["native:" + m.id] = m.label;
    if (!m.id.startsWith("gs-ds/") && !m.native_only && !m.is_group)
      models["magpie:" + m.id] = m.label;
    else if (m.id.startsWith("gs-ds/")) models[m.id] = m.label;
  }
}
function fileList(items, removable) {
  return items.length
    ? `<div class="chips">${items.map((f, i) => `<div class="chip"><button data-act="viewFile" data-v="${esc(JSON.stringify(f))}" title="${esc(f.name)}">${f.thumb && /^data:image\/jpeg;base64,/.test(f.thumb) ? `<img src="${esc(f.thumb)}">` : ico(f.image ? "image" : "file-text")}<span class="cut">${esc(f.name)}</span><small>${Math.ceil(f.size / 1024)}K</small></button>${removable ? btn("rmFile", "x", "", "icon", "移除", i) : ""}</div>`).join("")}</div>`
    : "";
}
function paintFiles() {
  if ($("#attached"))
    $("#attached").innerHTML =
      fileList(files, true) + (uploads ? "<small>正在载入附件…</small>" : "");
}
const picker = document.createElement("input");
picker.id = "picker";
picker.type = "file";
picker.hidden = true;
picker.multiple = true;
document.body.append(picker);
function addFiles(list) {
  if (!list.length || view || $("#modal").open) return;
  let root = S.root;
  for (let f of Array.from(list)) {
    uploads++;
    paintFiles();
    staging = staging
      .then(async () => {
        if (files.length >= 12 || f.size > 32 * 1024 * 1024)
          throw Error("每次最多 12 个文件，单个不超过 32 MB");
        let data = await new Promise((ok, no) => {
          let fr = new FileReader();
          fr.onload = () => ok(fr.result);
          fr.onerror = () => no(Error("无法读取附件"));
          fr.readAsDataURL(f);
        });
        let item = await api("stage", {
          root,
          name: f.name,
          data: data.split(",")[1],
        });
        if (item.image) {
          try {
            let img = await createImageBitmap(f);
            let c = document.createElement("canvas");
            c.width = c.height = 72;
            c.getContext("2d").drawImage(img, 0, 0, 72, 72);
            item.thumb = c.toDataURL("image/jpeg", 0.75);
            img.close();
          } catch {}
        }
        if (root === S.root) files.push(item);
      })
      .catch((e) => toast(e.message))
      .finally(() => {
        uploads--;
        paintFiles();
      });
  }
}
picker.onchange = () => {
  addFiles(picker.files);
  picker.value = "";
};
document.addEventListener("paste", (e) => {
  if (e.clipboardData.files.length && !view && !$("#modal").open) {
    e.preventDefault();
    addFiles(e.clipboardData.files);
  }
});
for (let t of ["dragover", "drop"])
  window.addEventListener(t, (e) => {
    if (e.dataTransfer.types.includes("Files")) {
      e.preventDefault();
      if (t === "drop") addFiles(e.dataTransfer.files);
    }
  });
