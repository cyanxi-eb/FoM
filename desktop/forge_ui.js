/* Trusted embedded self-development UI. Data from reports is escaped, never executed. */
"use strict";
const T = {};
let forgeTick;
const _forgeDispatch = (() => {
  // Defense-in-depth: session nonce lives strictly in this IIFE closure and is never
  // attached to window, document, or DOM dataset. Because pywebview shares one document
  // context, native before_close confirmation remains the strong isolation boundary.
  const _nonce = /*FORGE_NONCE*/;
  const FForge = {
    snap: () => api("forge_snapshot"),
    call: async (name, value) => {
      const payload = (value && typeof value === "object" && !Array.isArray(value))
        ? { ...value, _nonce }
        : { value, _nonce };
      const r = await window.pywebview.api.request(name, payload);
      if (r.error) { toast(r.error); return null; }
      return r.value;
    },
  };
  async function action(a, v) {
    const map = { forgeCancel: "forge_cancel", forgeVerify: "forge_verify", forgeCancelVerify: "forge_cancel_verify", forgeAdopt: "forge_prepare_adopt", forgeRollback: "forge_prepare_rollback" };
    if (!map[a]) return;
    const ok = await FForge.call(map[a], a === "forgeCancel" ? null : v);
    if (!ok) return;
    if (a === "forgeVerify") toast("正在独立副本验证");
    if (a === "forgeAdopt") toast("已选择采用；关闭窗口并在确认框中同意后重启");
    if (a === "forgeRollback") toast("已选择回滚；关闭窗口并确认后回退");
    await forgeRefresh();
  }
  function forgeJob() {
    const s = T.forge, j = s && s.job, box = $("#forgeJob");
    if (!box) return;
    box.innerHTML = j
      ? `<div class="item"><div class="row"><b class="grow">${esc(s.candTitle || j.goal)}</b><span class="badge">${esc(j.phase || "")}</span></div><p>${esc((j.status === "running" ? (j.live || j.event || j.summary) : (j.summary || j.live)) || "正在思考如何修改源码…")}</p><small>${fmt(j.elapsed || 0)} s · ${fmt(j.events || 0)} 个操作 · ${esc(j.status)}</small>${j.status === "running" ? btn("forgeCancel", "square", "停止自改", "ghost") : ""}</div>`
      : `<div class="empty">当前没有运行中的自修改。</div>`;
  }
  function forgeCands() {
    const s = T.forge, box = $("#forgeCands");
    if (!box) return;
    const cs = s.candidates || [];
    box.innerHTML = cs.map((c) => {
      const r = c.report || {};
      return `<details class="item forge" data-key="${esc(c.id)}"><summary><b>${esc(c.title)}</b> <span class="badge">${esc(c.status)}</span><small>${esc(c.id)} · ${(c.changed || []).length} 个文件改动 · ${r.ok ? "验证通过" : "未验证通过"}</small></summary>${c.goal ? `<p>${esc(c.goal)}</p>` : ""}<div><small>改动：</small>${c.changed?.length ? c.changed.map((x) => `<span class="badge">${esc(x)}</span>`).join(" ") : '<span class="dim">尚未修改</span>'}</div><details data-key="${esc(c.id)}:diff"><summary>完整差异 diff</summary><pre style="white-space:pre-wrap;user-select:text">${esc(c.diff || "无")}</pre></details>${r.tests ? `<details data-key="${esc(c.id)}:tests"><summary>单元测试 ${r.tests.ok ? "通过" : "失败"}</summary><pre>${esc(r.tests.output || "")}</pre></details>` : ""}${r.smoke ? `<details data-key="${esc(c.id)}:smoke"><summary>独立桌面冒烟 ${r.smoke.ok ? "通过" : "失败"}</summary><pre>${esc(r.smoke.output || "")}</pre></details>` : ""}${r.page_handshake ? `<p>${r.page_handshake.ok ? "✓ 真实 WebView 桥接握手" : "✗ 页面握手失败"}：${esc(r.page_handshake.detail || "")}</p>` : ""}${r.evidence ? `<p>${r.evidence.ok ? "✓ 真实启动并操作应用取证" : "✗ 操作取证失败"}：${esc(r.evidence.error || ((r.evidence.screenshots || []).length + " 张截图"))}</p>` : ""}${c.ready ? `<div class="item danger">已选择采用此候选。关闭当前窗口后，FoM 会再次询问确认，然后退出并重启到新代。</div>` : ""}${c.rollback_ready ? `<div class="item danger">已选择回滚。关闭窗口后回退到上一代，下次启动生效。</div>` : ""}<div class="row"><small class="grow">${c.adopted ? "已采用，保存在代际历史" : "采用不会覆盖安装的 exe；查看 diff 后决定"}</small>${c.status === "verifying" ? btn("forgeCancelVerify", "square", "取消验证", "ghost", "", c.id) : c.can_adopt ? btn("forgeAdopt", "upload", "采用并重启", "primary", "", c.id) : c.adopted ? "" : btn("forgeVerify", "play", r.ok ? "重新验证" : "验证候选", "ghost", "", c.id)}${c.can_rollback ? btn("forgeRollback", "rotate-ccw", "回滚到上一代", "ghost", "", c.id) : ""}</div></details>`;
    }).join("") || '<div class="empty">还没有候选。输入目标，模型将修改一份副本并用测试和真实桌面冒烟验证。</div>';
  }
  function forgePoints() {
    const s = T.forge, box = $("#forgePoints");
    if (!box) return;
    const pts = s.points || [];
    const max = s.max_records || 3;
    box.innerHTML = `<div class="item dim"><small>当前只保留 1 份完整版本文件；回退修改点位记录 ${pts.length}/${max} 版（超出自动丢弃最旧）。</small></div>` + (pts.map((p) => `<div class="item forge point"><div class="row"><b class="grow cut">${esc(p.title || p.generation)}</b>${p.is_current ? '<span class="badge">当前版本</span>' : '<span class="badge">历史点位</span>'}</div><small>${esc(p.generation)} · ${esc(p.id)} · ${(p.changed || []).length} 个文件修改点</small><div class="row"><small class="grow">${p.can_rollback ? "可回退到此版本之前" : "仅保留记录，当前不可回退"}</small>${p.can_rollback ? btn("forgeRollback", "rotate-ccw", "回退到此版本", "ghost", "", p.id) : ""}</div></div>`).join("") || '<div class="empty">还没有回退点位记录。</div>');
  }
  function forgePaint() { forgeJob(); forgeCands(); forgePoints(); }
  let forgeFP = "";
  let forgeOpened = new Set();
  function forgeKeyOf(el) {
    return el.dataset.key || (el.closest(".item")?.querySelector("summary b")?.textContent || "");
  }
  function forgeCapture() {
    // Remember which disclosure rows the user opened; a periodic paint must not close them.
    const box = $("#content .body");
    if (!box) return;
    box.querySelectorAll("details").forEach((d) => {
      const k = forgeKeyOf(d);
      if (!k) return;
      if (d.open) forgeOpened.add(k);
      else forgeOpened.delete(k);
    });
  }
  function forgeRestore(root) {
    root.querySelectorAll("details").forEach((d) => {
      const k = forgeKeyOf(d);
      if (k && forgeOpened.has(k)) d.open = true;
    });
  }
  async function forgeRefresh(force = false) {
    if (!view || (panel(view)?.kind !== "forge" && panel(view)?.coreKind !== "forge") || !window.pywebview) return;
    const next = await FForge.snap();
    const j = next.job;
    if (j && j.candidate && !next.candTitle) { const c = next.candidates.find((x) => x.id === j.candidate); if (c) next.candTitle = c.title; }
    const fp = JSON.stringify(next);
    if (!force && fp === forgeFP) return;
    forgeFP = fp;
    T.forge = next;
    if ($("#forgeGoal")) $("#forgeGoal").disabled = Boolean(j && j.status === "running");
    forgeCapture();
    forgePaint();
    const box = $("#content .body");
    if (box) forgeRestore(box);
  }
  async function startChat(payload) { return FForge.call("forge_start", payload); }
  async function cancel() { return FForge.call("forge_cancel", null); }
  async function switchVersion(cid) { return FForge.call("forge_switch", { id: cid }); }
  async function rollbackDirect(id) { return FForge.call("forge_rollback_direct", { id }); }
  async function snap() { return FForge.snap(); }
  async function init() {
    T.forge = await FForge.snap();
    const s = T.forge;
    if (!s.available) { $("#content .body").innerHTML = '<div class="empty">当前安装缺少自修改运行文件。</div>'; return; }
    $("#content .body").innerHTML = `<div class="setting row"><span class="tile">${ico("forge", 21)}</span><div class="grow"><b>${esc(s.edition)} · 运行中：${esc(s.preview ? "候选人副本" : s.running_generation && s.running_generation !== "base" ? s.running_generation : "冻结基础版本")}</b><small>生效：${esc(s.history?.[0]?.title || s.history?.[0]?.generation || "base")} · 状态目录 ${esc(s.state)}</small></div></div>
    <p><b>让 FoM 改自己。</b>推荐回到普通对话，点输入栏的「自修改」按钮（或输入 <code>/selfmod</code>）直接描述改进，可附图片；小窗会展示进度，完成后自动真实启动应用操作取证，并弹出一次确认直接切到新版本。本面板保留高级入口、候选与回退点位记录。</p>
    <div class="row"><input class="grow" id="forgeGoal" placeholder="高级入口：例如添加更清楚的空状态或改进结果可读性"><button class="primary" id="forgeNew">在副本中开始修改</button></div><p class="dim">会调用模型并修改隔离副本，消耗额度。模型不能采用、回滚，也不能覆盖信任边界、策略、测试和验签逻辑。只保留 1 份完整当前版本，旧版本以修改点位记录保留，最多 3 版。</p>
    <h3>本轮自改</h3><div id="forgeJob"></div><h3>候选与证据</h3><div id="forgeCands"></div><h3>版本与回退点位（最多 ${s.max_records || 3} 版）</h3><div id="forgePoints"></div>
    <h3>可以改到哪里</h3><p class="dim">可改：${s.limits.map(esc).join("、")}。受保护：${s.forbidden.map(esc).join("、")}。</p><p>自修改不是操作系统沙箱；被采用的 Python 以 FoM 的正常用户权限运行。采用前请阅读改动，必要时回滚。</p>
    ${s.boot?.reason ? `<p class="danger">启动保护：${esc(s.boot.reason)}</p>` : ""}${s.error ? `<p class="danger">${esc(s.error)}</p>` : ""}`;
    $("#forgeNew").onclick = async () => {
      const goal = $("#forgeGoal").value.trim();
      if (!goal) return toast("先描述一项具体改进");
      const r = await FForge.call("forge_start", { goal });
      if (r) { toast("已在副本中开始自修改"); await init(); }
    };
    forgeFP = JSON.stringify(s); forgePaint();
    clearInterval(forgeTick); forgeTick = setInterval(() => { if (!view) clearInterval(forgeTick); else forgeRefresh(); }, 1200);
  }
  return { action, init, startChat, cancel, switchVersion, rollbackDirect, snap };
})();
async function forgeAction(a, v) { return _forgeDispatch.action(a, v); }
async function forgeInit() { return _forgeDispatch.init(); }
async function forgeChatStart(payload) { return _forgeDispatch.startChat(payload); }
async function forgeCancelRun() { return _forgeDispatch.cancel(); }
async function forgeSwitchVersion(cid) { return _forgeDispatch.switchVersion(cid); }
async function forgeRollbackVersion(id) { return _forgeDispatch.rollbackDirect(id); }
async function forgeSnapshot() { return _forgeDispatch.snap(); }
