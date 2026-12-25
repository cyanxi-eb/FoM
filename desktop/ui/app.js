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
const ico = (k, n = 17) =>
  `<svg width="${n}" height="${n}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${Object.hasOwn(ICONS, k) ? ICONS[k] : ICONS.box}</svg>`;
const logo = `<svg class="logo" width="27" height="27" viewBox="0 0 32 32" fill="currentColor"><path d="M1 24 12 5H31L27 12H16L9 24Z"/><path opacity=".72" d="M12 24 17.5 15H24L18 25 10 30Z"/></svg>`;
const btn = (a, i, t = "", c = "icon", tip = "", v = "") =>
  `<button data-act="${a}" data-v="${esc(v)}" class="${c}" title="${esc(tip || t)}" aria-label="${esc(tip || t || a)}">${i ? ico(i) : ""}${t ? `<span class="cut">${esc(t)}</span>` : ""}</button>`;
const toggle = (a, on, v = "") =>
  btn(a, "", "", "toggle " + (on ? "on" : ""), on ? "停用" : "启用", v);
const models = {
  magpie: "跟随 Magpie",
  "gs-ds/deepseek-flash": "DeepSeek Flash",
  "gs-ds/deepseek-v4-pro": "DeepSeek V4 Pro",
  freehand: "Freehand 默认",
  dsh: "dsh 默认",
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
  model: "magpie",
  idle: 300,
  retries: 1,
  context: true,
};
let files = [],
  uploads = 0,
  gateway = { models: [] },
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
  if (P.custom) models[P.custom] = P.custom;
  if (!s.selected && P.model === "magpie") P.model = "gs-ds/deepseek-flash";
  if (!s.selected && !s.prefs.model) P.model = "gs-ds/deepseek-flash";
  render();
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
  const ok = model() === "dsh" ? S.dsh : S.freehand;
  $("#foot").innerHTML =
    `<i class="dot ${ok ? "" : "off"}"></i>${ok ? (model() === "dsh" ? "dsh" : "Freehand") + " 已检测" : "未找到宿主"}<span class="adaptive">· ${/^(gs-ds\/|magpie)/.test(model()) ? "Magpie" : "默认线路"}</span><span class="grow"></span>${enabled()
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
          `<div class="row recent ${c.id === active && !view ? "active" : ""}" data-act="chat" data-v="${c.id}" title="${esc(c.title)}">${jobs.has(c.id) ? '<i class="dot pulse" title="运行中"></i>' : unread.has(c.id) ? '<i class="dot" title="已回复"></i>' : ""}<span class="grow cut">${esc(c.title)}</span>${btn("more", "more-horizontal", "", "icon", "迁移、重命名或删除", c.id)}</div>`,
      )
      .join("") ||
    `<div class="empty">${search ? "没有匹配的对话" : "暂无桌面对话"}</div>`;
}
function thread() {
  const el = $("#content");
  if (!active) {
    el.innerHTML = `<div class="hero"><div class="eyebrow">FREEDOM OF MOVEMENT</div><h1>今天想完成什么？</h1><p>从一个想法开始，或接着上次的工作。</p></div>`;
    return;
  }
  el.innerHTML = `<div class="thread">${chat().transfer ? `<div class="item dim">${ico("folder-open", 14)} 从 ${esc(chat().transfer.from)} 迁移 · 当前目录 ${esc(S.root)}</div>` : ""}${chat()
    .messages.map((m, j) =>
      m.role === "user"
        ? `<div class="message user">${esc(m.text)}${fileList(m.files || [], false)}</div>`
        : `<div class="message"><div class="row msghead">${logo}<b>${esc(chat()?.resolved || models[model()] || model())}</b><span class="grow"></span><small>${m.elapsed ? m.elapsed + " s" : ""} ${m.usage ? " · " + fmt(m.usage.output_tokens) + " 输出" : ""}</small>${btn("copy", "copy", "", "icon", "复制回复", j)}</div><div class="prose">${md(m.text)}</div>${record(m)}${m.error ? `<div class="danger">${esc(m.error === "timeout" ? "上一轮达到总时限，已有操作可能生效。" : m.error)}</div>${!busy && j === chat().messages.length - 1 ? `<div class="row">${chat().session ? btn("continue", "arrow-right", "核对并继续", "ghost") : ""}${btn("redraft", "rotate-ccw", "恢复原稿", "ghost")}${btn("settings", "timer", "调整时限", "ghost")}</div>` : ""}` : ""}</div>`,
    )
    .join(
      "",
    )}${busy ? `<div class="message"><div class="row msghead pulse">${logo}<span id="progress" class="grow cut">${esc(progress)}</span><small id="elapsed"></small></div><details class="loglist" id="steps" open><summary id="stepcount">运行进度</summary><div id="timeline"></div></details><div class="prose working" id="stream">${esc(live)}</div></div>` : ""}</div>`;
  if (scrollToEnd) el.scrollTop = el.scrollHeight;
}
function compose() {
  const m = model();
  $("#input").innerHTML =
    `<div class="compose"><div id="attached">${fileList(files, true)}</div><textarea rows="2" id="draft" placeholder="描述任务，或输入 / 选择快捷指令…"></textarea><div class="row toolbar">${btn("attach", "paperclip", "", "icon", "添加文件或图片 · 可拖放或粘贴")}${btn("short", "command", "", "icon", "快捷指令")}<span class="grow"></span>${btn("ctx", "layers-3", "", "icon " + (P.context ? "active" : ""), P.context ? "已启用工具与偏好检索" : "启用工具与偏好检索")}${btn("mode", "sliders-horizontal", modes[P.profile] || "极简", "adaptive")}${btn("models", "cpu", chat()?.resolved || models[m] || m, "model", chat()?.resolved || models[m] || m)}${btn(busy ? "stop" : "send", busy ? "square" : "arrow-up", "", "send " + (busy ? "stop" : ""), busy ? "停止运行" : "发送并授权本轮 · Enter")}</div></div>` +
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
    if (draft === "/") popup($("[data-act=short]"), quick());
  };
  input.onkeydown = (e) => {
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
      if (!["tasks", "tools", "memory", "usage", "runs"].includes(k)) return;
      const fields = {
        tasks: "新建任务",
        tools: "搜索名称或用途",
        memory: "查找项目记忆",
      };
      block.innerHTML = `<div class="row"><b class="grow">${{ tasks: "任务列表", tools: "本地工具", memory: "偏好与事实", usage: "累计用量", runs: "最近 60 次运行" }[k]}</b>${k === "memory" ? '<button class="ghost add">添加</button>' : ""}<button class="icon reload" title="刷新">${ico("refresh-cw")}</button></div>${fields[k] ? `<form><input placeholder="${fields[k]}"><button class="ghost">${ico(k === "tasks" ? "plus" : "search")}</button></form>` : ""}<div class="items"></div>`;
      let items = block.querySelector(".items"),
        field = block.querySelector("input");
      async function load() {
        let d = await api(k, field?.value || "");
        if (k === "usage") {
          items.innerHTML =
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
            "</div>";
          return;
        }
        items.innerHTML =
          d
            .map((o) => {
              if (k === "tasks")
                return `<div class="item"><b>${esc(o.title)}</b><small>${esc(o.status)} · ${esc(o.id)}</small><p>${esc(o.handoff)}</p>${btn("insert", "arrow-up", "带入对话", "ghost", "插入任务", o.title + "\n" + o.description)}</div>`;
              if (k === "memory")
                return `<div class="item row"><div class="grow">${esc(o.content)}<small>${esc(o.scope)} · ${esc(o.origin)}</small></div><button class="toggle ${o.enabled ? "on" : ""}" data-memory="${esc(o.id)}"></button></div>`;
              if (k === "tools")
                return `<details class="item"><summary><b>${esc(o.title)}</b> <span class="badge">${o.availability.available ? "已登记" : "未探测到"}</span></summary><p>${esc(o.summary)}</p><small>${esc(o.when_to_use)}</small>${btn("insert", "arrow-up", "带入对话", "ghost", "插入工具", "请使用 " + o.name + "，")}</details>`;
              return `<details class="item"><summary>${esc(o.model || o.host)} · ${esc(o.status)}<small>${timeLabel(o.started_at)} · ${fmt(o.duration_s)} s · ${fmt(o.usage?.tool_calls)} 次工具</small></summary><pre>${esc(JSON.stringify(o, null, 2))}</pre></details>`;
            })
            .join("") || '<div class="empty">暂无记录</div>';
        for (let a of items.querySelectorAll("[data-memory]"))
          a.onclick = async () => {
            await api("disableMemory", {
              id: a.dataset.memory,
              enabled: !a.classList.contains("on"),
            });
            await load();
          };
      }
      block.querySelector(".reload").onclick = load;
      if (k === "memory")
        block.querySelector(".add").onclick = () =>
          ask(
            "新增项目偏好",
            "将作为当前工作区的偏好保存。",
            async (v) => {
              if (v) {
                await api("remember", v);
                await load();
              }
            },
            "",
          );
      if (field)
        block.querySelector("form").onsubmit = async (e) => {
          e.preventDefault();
          if (k === "tasks" && field.value.trim()) {
            await api("newTask", field.value.trim());
            field.value = "";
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
 <div class="setting"><span class="grow">工作台背景</span>${btn("backdrop", "image", "本地图片", "ghost")}${btn("clearwall", "rotate-ccw", "默认", "ghost")}</div><h3>超时与重试</h3><div class="row limits"><label>项目总时限（秒）<input type="number" id="maxsec" min="1" max="86400" value="${S.policy.max_seconds}"></label><label>无事件超时（0 关闭）<input type="number" min="0" max="86400" id="idlesec" value="${P.idle}"></label><label>自动重试次数<input type="number" id="tries" min="0" max="5" value="${P.retries}"></label>${btn("limits", "check", "保存", "ghost")}</div><small>总时限受用户策略上限约束。无输出、未调用工具的临时故障才自动重试。空闲和重试为桌面全局设置。</small><h3>运行权限</h3><p>发送即授权这一轮宿主调用及其工具操作。宿主可使用本机 Shell，当前并非系统级沙箱。Magpie 可能连接远端模型。桌面对话在本机保存。</p><p>${esc(S.policy.approval)} · ${S.policy.max_seconds} 秒 · ${esc(S.policy.hosts.join(" / "))}</p><div class="danger">${esc(S.policy.unsupported.join(" · "))}</div><div class="row">${btn("config", "settings", "项目配置", "ghost")}${btn("folder", "database", "本地数据", "ghost", "", "storage")}${btn("reload", "refresh-cw", "重载", "ghost")}</div>`,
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
        res = await api("poll");
      } catch (e) {
        toast(e.message);
        await new Promise((r) => setTimeout(r, 800));
        continue;
      }
      for (let e of res.events) {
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
        if (e.type === "model_call") {
          j.turn = e.turn || j.turn + 1;
          j.progress = "模型正在处理 · 等待下一步";
        }
        if (e.steps?.length && e.index >= 0) {
          j.steps[e.index] = e.steps[0];
          j.rev++;
        }
        if (["tool_start", "tool_call"].includes(e.type)) {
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
      paintJob();
    }
  } finally {
    polling = false;
  }
}
async function send() {
  if (uploads) return toast("附件仍在载入");
  if (launching || (!draft.trim() && !files.length) || jobs.has(active)) return;
  const req = {
    id: active,
    root: S.root,
    text: draft.trim() || "请查看并说明这些附件。",
    files: [...files],
    approved: true,
    model: model(),
    profile: P.profile,
    context: P.context,
  };
  launching = true;
  try {
    const id = await api("start", req);
    const j = {
      root: req.root,
      live: "",
      progress: "正在连接宿主…",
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
      c.messages.push({ role: "user", text: req.text, files: req.files });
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
async function action(a, v, el) {
  if (a.startsWith("forge")) { return forgeAction(a, v); }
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
  if (a === "copy") {
    let ta = document.createElement("textarea");
    ta.value = chat().messages[Number(v)].text;
    document.body.append(ta);
    ta.select();
    let ok = document.execCommand("copy");
    ta.remove();
    toast(ok ? "已复制" : "请选中文字后复制");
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
  if (a === "short") popup(el, quick());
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
    popup(target, '<div class="empty">读取 Magpie…</div>');
    await syncModels();
    popup(
      target,
      `<div class="row"><b class="grow">Magpie · ${gateway.models.length} 个模型</b>${btn("syncModels", "refresh-cw", "", "icon", "刷新")}</div><input class="wide" id="modelq" placeholder="筛选模型…">${gateway.error ? "<small>网关未连接</small>" : ""}<div id="listmodels"></div>`,
    );
    const pick = () => {
      let q = $("#modelq").value.toLowerCase();
      $("#listmodels").innerHTML =
        Object.entries(models)
          .filter(([k, l]) => [k, l].join(" ").toLowerCase().includes(q))
          .map(([k, l]) =>
            btn(
              "pickmodel",
              model() === k
                ? "check"
                : gateway.models.find((x) => "magpie:" + x.id === k)?.image
                  ? "image"
                  : "cpu",
              l,
              "",
              k,
              k,
            ),
          )
          .join("") + btn("custom", "plus", "其他 Freehand 模型", "");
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
  if (b) action(b.dataset.act, b.dataset.v, b);
});
document.onkeydown = (e) => {
  if ($("#modal").open) return;
  if (e.key === "Escape") $("#pop").hidden = true;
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
    P.model === "magpie" &&
    !$("#modal").open &&
    !$("#draft")?.value
  ) {
    await syncModels();
    if (!busy && !active && !view) compose();
  }
});
window.addEventListener("pywebviewready", async () => {
  refresh(await api("snapshot"));
  syncModels().then(() => {
    if (!busy && !$("#modal").open) render();
  });
  await background();
});

async function syncModels() {
  gateway = await api("models");
  for (let k in models) if (k.startsWith("magpie:")) delete models[k];
  models.magpie = "跟随 Magpie · " + (gateway.selected || "未连接");
  for (let m of gateway.models) {
    if (!m.id.startsWith("gs-ds/")) models["magpie:" + m.id] = m.label;
    else models[m.id] = m.label;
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
