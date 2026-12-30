/* llm-proxy 控制台 —— 原生 JS，无构建。状态集中在 S，改完统一 render()。 */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const S = { ov: null, aliasId: null, dragId: null, poll: null, editingProv: null, editingAlias: null };

/* 左侧菜单的四个页面：数据仍然一份（/api/overview），只是切显示 */
const VIEWS = {
  overview: { title: "概览", desc: "接入信息、当前状态与调用示例" },
  models: { title: "模型与上游", desc: "每个别名是一条独立上游链，按优先级从 1 往下故障转移" },
  usage: { title: "用量统计", desc: "按调用密钥归属统计 token 用量与成功率" },
  keys: { title: "调用密钥", desc: "一把密钥对应一个用途，删除后使用它的下游立即失效" },
};
S.view = (location.hash.replace(/^#\//, "") in VIEWS) ? location.hash.replace(/^#\//, "") : (localStorage.getItem("llm_view") || "overview");
if (!VIEWS[S.view]) S.view = "overview";

function setView(name, opts = {}) {
  if (!VIEWS[name]) name = "overview";
  S.view = name;
  localStorage.setItem("llm_view", name);
  if (!opts.silent) {
    const hash = "#/" + name;
    if (location.hash !== hash) history.replaceState(null, "", hash);
  }
  $$("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.view === name));
  $$(".view").forEach((v) => { v.hidden = v.dataset.view !== name; });
  $("#pageTitle").textContent = VIEWS[name].title;
  $("#pageDesc").textContent = VIEWS[name].desc;
  if (name === "usage") loadUsage();
  if (name === "keys" && S.ov) renderKeyList();
  if (name === "models" && S.ov) { renderAliases(); renderDetail(); }
  if (name === "overview" && S.ov) renderOvStats();
}

/* ------------------------------------------------------------ 基础 */
async function api(path, method = "GET", body) {
  const opt = { method, headers: {}, credentials: "same-origin" };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  let j = {};
  try { j = await r.json(); } catch (e) { /* 非 JSON */ }
  if (r.status === 401) { showLogin(); throw new Error("未登录"); }
  if (!r.ok || j.ok === false) throw new Error(j.error || `请求失败（${r.status}）`);
  return j;
}

function toast(msg, kind = "") {
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制", "ok");
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); toast("已复制", "ok"); }
    catch (x) { toast("复制失败，请手动选中", "err"); }
    ta.remove();
  }
}

function showLogin() {
  $("#splash").hidden = false;
  $("#splashTitle").textContent = "登录后管理你的模型链路";
  $("#splashText").textContent = "用统一登录账号登录，管理模型别名、上游优先级与调用密钥。";
  $("#splashLogin").hidden = false;
  const sp = $(".spinner");
  if (sp) sp.style.display = "none";
}

/* ------------------------------------------------------------ 渲染 */
function render() {
  const ov = S.ov;
  if (!ov) return;
  $("#app").hidden = false;
  $("#splash").hidden = true;

  const who = ov.user;
  $("#who").innerHTML = `
    <span class="avatar">${esc((who.name || who.login || "U").slice(0, 1).toUpperCase())}</span>
    <span>${esc(who.name || who.login || who.sub)}</span>
    <button class="mini" id="btnLogout">退出</button>`;
  $("#btnLogout").onclick = async () => {
    try {
      const j = await api("/api/logout", "POST", {});
      // 必须连 auth 的会话一起退，否则 SSO 会把人再登回来
      location.href = j.redirect || "/";
    } catch (e) {
      location.href = "/";
    }
  };

  $("#baseUrl").textContent = ov.public_base + "/v1";
  const isOwner = (ov.user.role || "") === "owner";
  const imp = $("#btnImportTpl");
  imp.hidden = !isOwner;
  if (isOwner) imp.onclick = async () => {
    if (!confirm("把系统模板里的别名与上游（含共享密钥）复制到你名下？已存在的同名别名会跳过。")) return;
    try { await api("/api/aliases/import-template", "POST", {}); toast("已导入", "ok"); await load(); }
    catch (e) { toast(e.message, "err"); }
  };
  renderKeys();
  renderAliases();
  renderDetail();
  renderUsage();
  renderOvStats();
  setView(S.view, { silent: true });
  if (S.view === "keys") renderKeyList();
  loadOvUsage();
}

/* 概览：四张状态卡，点哪张进哪页 */
S.ovUsage = null;
function renderOvStats() {
  const ov = S.ov; if (!ov) return;
  const al = ov.aliases || [];
  const provs = al.reduce((n, a) => n + (a.providers || []).length, 0);
  const flat = al.reduce((arr, a) => arr.concat(a.providers || []), []);
  const okN = flat.filter((p) => p.health && p.health.ok === true).length;
  const probedN = flat.filter((p) => p.health && (p.health.ok === true || p.health.ok === false)).length;
  const keys = (ov.keys || []).length;
  const u = S.ovUsage;
  const today = u ? u.totals : null;
  const cells = [
    ["ov-models", "模型别名", al.length, `共 ${provs} 条上游`, "models"],
    ["ov-providers", "上游通道", provs,
      !provs ? "还没有上游" : probedN ? `${okN} / ${probedN} 条探测正常` : `${provs} 条待探测`, "models"],
    ["ov-keys", "调用密钥", keys, keys ? "点击管理密钥" : "还没有密钥", "keys"],
    ["ov-today", "今日 tokens", today ? fmtNum(today.tokens) : "—",
      today ? `${fmtNum(today.requests)} 次调用 · 成功率 ${today.requests ? ((1 - (today.errors || 0) / today.requests) * 100).toFixed(0) + "%" : "—"}` : "点击查看用量", "usage"],
  ];
  const box = $("#ovStats");
  box.innerHTML = cells.map(([id, k, v, s, view]) =>
    `<div class="ov-cell" data-go="${view}"><k>${k}</k><v>${esc(v)}</v><s>${esc(s)}</s></div>`).join("");
  $$("#ovStats .ov-cell").forEach((el) => { el.onclick = () => setView(el.dataset.go); });
}

async function loadOvUsage() {
  try { S.ovUsage = await api("/api/usage?days=1"); if (S.view === "overview") renderOvStats(); }
  catch (e) { /* 概览统计失败不打扰 */ }
}

function renderKeys() {
  const ov = S.ov;
  const sel = $("#keySelect");
  const cur = sel.value;
  sel.innerHTML = (ov.keys || []).map((k) =>
    `<option value="${k.id}">${esc(k.label || "密钥")} · ${esc(k.hint)}</option>`).join("")
    || `<option value="">暂无密钥</option>`;
  if (cur && (ov.keys || []).some((k) => String(k.id) === cur)) sel.value = cur;
  $("#keyWarn").textContent = ov.keys.length
    ? "下拉里是打码值；要拿完整密钥点「复制」直接从「管理」里取，随时可再复制。"
    : "还没有调用密钥，点「管理」新建一把，下游才能调用。";
}

function aliasById(id) {
  return (S.ov.aliases || []).find((a) => a.id === id) || null;
}

function aliasStatus(a) {
  if (!a.enabled) return { cls: "off", text: "已停用" };
  const ps = a.providers || [];
  if (!ps.length) return { cls: "mute", text: "空链" };
  if (ps.some((p) => p.health.ok === true)) return { cls: "ok", text: "正常" };
  if (ps.some((p) => p.health.cooldown)) return { cls: "warn", text: "冷却中" };
  if (ps.some((p) => p.health.ok === false)) return { cls: "err", text: "异常" };
  return { cls: "mute", text: "待探测" };
}

function renderAliases() {
  const ov = S.ov;
  const box = $("#aliasList");
  if (!(ov.aliases || []).length) {
    box.innerHTML = `<div class="empty small">还没有模型别名</div>`;
    return;
  }
  if (!S.aliasId || !aliasById(S.aliasId)) S.aliasId = ov.aliases[0].id;
  box.innerHTML = ov.aliases.map((a) => {
    const st = aliasStatus(a);
    const n = (a.providers || []).length;
    const top = (a.providers || []).map((p) => p.name)[0];
    return `<div class="alias-item ${a.id === S.aliasId ? "on" : ""}" data-alias="${a.id}">
      <div style="min-width:0">
        <div class="ai-name">${esc(a.name)}</div>
        <div class="ai-sub">${n} 个上游${top ? " · " + esc(top) : ""}</div>
      </div>
      <span class="badge ${st.cls}">${st.text}</span>
    </div>`;
  }).join("");
  $$("#aliasList .alias-item").forEach((el) => {
    el.onclick = () => {
      S.aliasId = Number(el.dataset.alias);
      localStorage.setItem("llm_alias", String(S.aliasId));
      renderAliases(); renderDetail(); renderUsage();
    };
  });
}

function provState(p) {
  if (!p.enabled) return `<span class="badge off">已停用</span>`;
  if (p.health.cooldown) return `<span class="badge warn" title="${esc(p.health.last_error)}">冷却中</span>`;
  if (p.health.ok === true) return `<span class="badge ok">正常</span>`;
  if (p.health.ok === false) return `<span class="badge err" title="${esc(p.health.last_error)}">异常</span>`;
  return `<span class="badge mute">待探测</span>`;
}

function renderDetail() {
  const a = aliasById(S.aliasId);
  $("#detailEmpty").hidden = !!a;
  $("#detailBody").hidden = !a;
  if (!a) return;

  $("#aliasName").textContent = a.name;
  const st = aliasStatus(a);
  $("#aliasState").className = "badge " + st.cls;
  $("#aliasState").textContent = st.text;
  $("#chainMeta").innerHTML = `
    <span>策略 <b>优先级</b></span>
    <span>首 token <b>${a.first_token_timeout}s</b></span>
    <span>总预算 <b>${a.total_budget}s</b></span>
    <span>冷却 <b>${a.cooldown_seconds}s</b></span>
    <span>上游 <b>${a.providers.length}</b></span>`;

  const rows = a.providers.map((p, i) => `
    <tr data-id="${p.id}" draggable="true" class="${p.enabled ? "" : "off-row"}">
      <td class="col-drag"><span class="drag" title="拖动排序">⠿</span></td>
      <td data-l="优先级"><span class="pri">${p.priority}</span></td>
      <td data-l="名称">
        <div style="min-width:0">
          <div class="pn">${esc(p.name)}</div>
          <div class="pk">${p.has_key ? esc(p.api_key_hint) : "未设置密钥"}</div>
        </div>
      </td>
      <td data-l="模型"><div class="pm">${esc(p.model)}</div></td>
      <td class="col-url" data-l="地址"><div class="purl">${esc(p.base_url)}${p.path_suffix ? "/" + esc(p.path_suffix) : ""}</div></td>
      <td data-l="状态">${provState(p)}
        <div class="pk">${p.stats.req ? `${p.stats.ok}/${p.stats.req} 成功` : ""}</div>
      </td>
      <td class="col-act">
        <div class="row-act">
          <button class="mini" data-act="test" data-id="${p.id}">测试</button>
          <button class="mini" data-act="edit" data-id="${p.id}">编辑</button>
          <button class="mini" data-act="up" data-id="${p.id}" ${i === 0 ? "disabled" : ""} title="上移">↑</button>
          <button class="mini" data-act="down" data-id="${p.id}" ${i === a.providers.length - 1 ? "disabled" : ""} title="下移">↓</button>
          <button class="mini danger" data-act="del" data-id="${p.id}">删除</button>
        </div>
      </td>
    </tr>`).join("");

  $("#provBody").innerHTML = rows;
  $("#provEmpty").hidden = a.providers.length > 0;
  bindRows();
}

function bindRows() {
  const a = aliasById(S.aliasId);
  if (!a) return;

  $$("#provBody .mini").forEach((btn) => {
    btn.onclick = () => onRowAction(btn.dataset.act, Number(btn.dataset.id), btn);
  });

  let dragEl = null;
  $$("#provBody tr").forEach((tr) => {
    tr.ondragstart = (e) => {
      dragEl = tr;
      S.dragId = Number(tr.dataset.id);
      tr.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", tr.dataset.id); } catch (x) {}
    };
    tr.ondragend = () => {
      tr.classList.remove("dragging");
      $$("#provBody tr").forEach((x) => x.classList.remove("drop-target"));
      dragEl = null;
    };
    tr.ondragover = (e) => {
      if (!dragEl || dragEl === tr) return;
      e.preventDefault();
      tr.classList.add("drop-target");
    };
    tr.ondragleave = () => tr.classList.remove("drop-target");
    tr.ondrop = async (e) => {
      e.preventDefault();
      tr.classList.remove("drop-target");
      if (!dragEl || dragEl === tr) return;
      const ids = a.providers.map((p) => p.id);
      const from = ids.indexOf(Number(dragEl.dataset.id));
      const to = ids.indexOf(Number(tr.dataset.id));
      if (from < 0 || to < 0 || from === to) return;
      const dir = to < from ? "up" : "down";
      const times = Math.abs(to - from);
      try {
        const pid = ids[from];
        for (let i = 0; i < times; i++) {
          await api(`/api/providers/${pid}/move`, "POST", { direction: dir });
        }
        await load();
      } catch (err) { toast(err.message, "err"); }
    };
  });
}

async function onRowAction(act, id, btn) {
  const a = aliasById(S.aliasId);
  const p = a && a.providers.find((x) => x.id === id);
  if (!p) return;
  if (act === "up" || act === "down") {
    try { await api(`/api/providers/${id}/move`, "POST", { direction: act }); await load(); }
    catch (err) { toast(err.message, "err"); }
    return;
  }
  if (act === "del") {
    if (!confirm(`删除上游「${p.name}」？`)) return;
    try { await api(`/api/providers/${id}`, "DELETE"); toast("已删除", "ok"); await load(); }
    catch (err) { toast(err.message, "err"); }
    return;
  }
  if (act === "edit") { openProv(p); return; }
  if (act === "test") {
    btn.disabled = true; btn.textContent = "测试中";
    try {
      const j = await api(`/api/providers/${id}/test`, "POST", {});
      if (j.ok) toast(`可用 · ${j.ms} ms · ${(j.reply || "").trim() || "无回复"}`, "ok");
      else toast(`失败 ${j.status || ""} ${(j.error || "").slice(0, 90)}`, "err");
    } catch (err) { toast(err.message, "err"); }
    btn.disabled = false; btn.textContent = "测试";
    await refreshState();
  }
}

function renderUsage() {
  const a = aliasById(S.aliasId);
  const model = a ? a.name : "default";
  const base = S.ov.public_base + "/v1";
  $("#modelAlias").textContent = model;
  $("#usageCode").textContent =
`# Python（OpenAI SDK）
from openai import OpenAI
client = OpenAI(base_url="${base}", api_key="sk-llm-你的密钥")
resp = client.chat.completions.create(
    model="${model}",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)

# curl
curl ${base}/chat/completions \\
  -H "Authorization: Bearer sk-llm-你的密钥" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"${model}","messages":[{"role":"user","content":"你好"}]}'`;
}

/* ------------------------------------------------------------ 数据 */
async function load() {
  const ov = await api("/api/overview");
  S.ov = ov;
  const saved = Number(localStorage.getItem("llm_alias") || 0);
  if (!S.aliasId || !ov.aliases.some((a) => a.id === S.aliasId)) {
    S.aliasId = ov.aliases.some((a) => a.id === saved) ? saved : (ov.aliases[0] ? ov.aliases[0].id : null);
  }
  render();
}

async function refreshState() {
  if (!S.ov || document.querySelector(".modal:not([hidden])")) return;
  try {
    const j = await api("/api/state");
    let changed = false;
    (S.ov.aliases || []).forEach((a) => a.providers.forEach((p) => {
      const s = j.providers[p.id];
      if (s) { p.health = s; p.stats = s.stats; changed = true; }
    }));
    if (changed) { renderAliases(); renderDetail(); }
  } catch (e) { /* 轮询失败静默 */ }
}

/* ------------------------------------------------------------ 上游弹窗 */
function openProv(p) {
  S.editingProv = p || null;
  $("#provTitle").textContent = p ? "编辑上游" : "添加上游";
  $("#pName").value = p ? p.name : "";
  $("#pBase").value = p ? p.base_url : "";
  $("#pModel").value = p ? p.model : "";
  $("#pKey").value = "";
  $("#pKey").placeholder = p ? "留空不修改（" + p.api_key_hint + "）" : "sk-...";
  $("#pKeyReq").style.display = p ? "none" : "";
  $("#pKeyHint").textContent = p ? "留空表示不修改" : "填写该上游的密钥";
  $("#pTimeout").value = p ? p.timeout : 90;
  $("#pSuffix").value = p ? p.path_suffix || "" : "";
  $("#pEnabled").checked = p ? p.enabled : true;
  $("#provErr").textContent = "";
  $("#modalProv").hidden = false;
  setTimeout(() => $("#pName").focus(), 30);
}

async function saveProv() {
  const body = {
    name: $("#pName").value.trim(),
    base_url: $("#pBase").value.trim(),
    model: $("#pModel").value.trim(),
    api_key: $("#pKey").value.trim(),
    timeout: Number($("#pTimeout").value) || 90,
    path_suffix: $("#pSuffix").value.trim(),
    enabled: $("#pEnabled").checked,
  };
  try {
    if (S.editingProv) {
      if (!body.api_key) delete body.api_key;
      await api(`/api/providers/${S.editingProv.id}`, "PATCH", body);
    } else {
      await api(`/api/aliases/${S.aliasId}/providers`, "POST", body);
    }
    $("#modalProv").hidden = true;
    toast(S.editingProv ? "已保存" : "已添加", "ok");
    await load();
  } catch (e) { $("#provErr").textContent = e.message; }
}

/* ------------------------------------------------------------ 别名弹窗 */
function openAlias(a) {
  S.editingAlias = a || null;
  $("#aliasTitle").textContent = a ? "编辑模型别名" : "新建模型别名";
  $("#aName").value = a ? a.name : "";
  $("#aTtft").value = a ? a.first_token_timeout : 15;
  $("#aBudget").value = a ? a.total_budget : 180;
  $("#aCooldown").value = a ? a.cooldown_seconds : 60;
  $("#aliasErr").textContent = "";
  $("#modalAlias").hidden = false;
  setTimeout(() => $("#aName").focus(), 30);
}

async function saveAlias() {
  const body = {
    name: $("#aName").value.trim(),
    first_token_timeout: Number($("#aTtft").value) || 15,
    total_budget: Number($("#aBudget").value) || 180,
    cooldown_seconds: Number($("#aCooldown").value) || 60,
  };
  try {
    if (S.editingAlias) {
      await api(`/api/aliases/${S.editingAlias.id}`, "PATCH", body);
    } else {
      const j = await api("/api/aliases", "POST", body);
      S.aliasId = j.alias.id;
      localStorage.setItem("llm_alias", String(S.aliasId));
    }
    $("#modalAlias").hidden = true;
    toast("已保存", "ok");
    await load();
  } catch (e) { $("#aliasErr").textContent = e.message; }
}

/* ------------------------------------------------------------ 密钥弹窗 */
function openKeys() {
  $("#newKeyLabel").value = "";
  $("#keyErr").textContent = "";
  renderKeyList();
  setView("keys");
}

function renderKeyList() {
  const keys = S.ov.keys || [];
  $("#keyList").innerHTML = keys.length ? keys.map((k) => `
    <div class="key-item">
      <div class="ki-main">
        <div class="ki-code" data-keytext="${k.id}">${esc(k.hint)}</div>
        <div class="ki-sub">${esc(k.label || "未命名")} · 创建 ${esc(k.created_at || "")}${k.last_used_at ? " · 最近使用 " + esc(k.last_used_at) : ""}</div>
      </div>
      <div class="ki-act">
        <button class="mini" data-showkey="${k.id}">显示</button>
        <button class="mini" data-copykey="${k.id}">复制</button>
        <button class="mini danger" data-delkey="${k.id}">删除</button>
      </div>
    </div>`).join("") : `<div class="empty small">还没有密钥</div>`;
  $$("#keyList [data-copykey]").forEach((btn) => {
    btn.onclick = () => copyKey(Number(btn.dataset.copykey));
  });
  $$("#keyList [data-showkey]").forEach((btn) => {
    btn.onclick = async () => {
      const id = Number(btn.dataset.showkey);
      const el = $(`#keyList [data-keytext="${id}"]`);
      if (!el) return;
      if (el.dataset.full === "1") {           // 收起
        el.textContent = el.dataset.hint;
        el.dataset.full = "0";
        el.classList.remove("full");
        btn.textContent = "显示";
        return;
      }
      try {
        const j = await api(`/api/keys/${id}/reveal`);
        el.dataset.hint = el.dataset.hint || el.textContent;
        el.textContent = j.key;
        el.dataset.full = "1";
        el.classList.add("full");
        btn.textContent = "隐藏";
      } catch (e) { $("#keyErr").textContent = e.message; }
    };
  });
  $$("#keyList [data-delkey]").forEach((btn) => {
    btn.onclick = async () => {
      if (!confirm("删除后使用这把密钥的下游会立即失效，确认？")) return;
      try {
        await api(`/api/keys/${btn.dataset.delkey}`, "DELETE");
        toast("已删除", "ok");
        await load();
        renderKeyList();
      } catch (e) { $("#keyErr").textContent = e.message; }
    };
  });
}

async function copyKey(id) {
  try {
    const j = await api(`/api/keys/${id}/reveal`);
    await copyText(j.key);
  } catch (e) { toast(e.message, "err"); }
}

async function createKey() {
  try {
    const j = await api("/api/keys", "POST", { label: $("#newKeyLabel").value.trim() });
    $("#onceKey").textContent = j.key;
    $("#modalKeyOnce").hidden = false;
    await load();
    renderKeyList();
  } catch (e) { $("#keyErr").textContent = e.message; }
}

/* ------------------------------------------------------------ 事件绑定 */
function bindGlobal() {
  $$("#nav a").forEach((a) => {
    a.onclick = (e) => { e.preventDefault(); setView(a.dataset.view); };
  });
  window.addEventListener("hashchange", () => {
    const name = location.hash.replace(/^#\//, "");
    if (VIEWS[name] && name !== S.view) setView(name, { silent: true });
  });
  $("#btnNewAlias").onclick = () => openAlias(null);
  $("#btnAddProv").onclick = () => openProv(null);
  $("#btnAliasEdit").onclick = () => openAlias(aliasById(S.aliasId));
  $("#btnAliasDel").onclick = async () => {
    const a = aliasById(S.aliasId);
    if (!a) return;
    if (!confirm(`删除别名「${a.name}」及其 ${a.providers.length} 条上游？`)) return;
    try { await api(`/api/aliases/${a.id}`, "DELETE"); S.aliasId = null; toast("已删除", "ok"); await load(); }
    catch (e) { toast(e.message, "err"); }
  };
  $("#btnProvSave").onclick = saveProv;
  $("#btnAliasSave").onclick = saveAlias;
  $("#btnKeyManage").onclick = openKeys;
  const keyCopyBtn = $("#btnKeyCopy");
  if (keyCopyBtn) keyCopyBtn.onclick = () => {
    const id = Number($("#keySelect").value);
    if (!id) return toast("还没有密钥，先点「管理」新建", "err");
    copyKey(id);
  };
  $("#btnNewKey").onclick = createKey;

  $$("[data-close]").forEach((el) => el.onclick = () => { el.closest(".modal").hidden = true; });
  $$(".modal").forEach((m) => m.addEventListener("click", (e) => { if (e.target === m && m.id !== "modalKeyOnce") m.hidden = true; }));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") $$(".modal").forEach((m) => { if (m.id !== "modalKeyOnce") m.hidden = true; });
  });

  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-copy]");
    if (!btn) return;
    const el = document.getElementById(btn.dataset.copy);
    if (el) copyText(el.textContent.trim());
  });
}


/* ------------------------------------------------------------ 用量统计 */
S.usage = null;
S.usageDays = Number(localStorage.getItem("llm_usage_days") || 7);
S.usageGlobal = false;

function fmtNum(n) {
  n = Number(n || 0);
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e4) return (n / 1e3).toFixed(1) + "k";
  return String(n);
}

function fmtTs(ts) {
  const d = new Date(ts * 1000);
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

async function loadUsage(force) {
  if (!force && S.view !== "usage") return;   // 不在用量页就不打扰接口
  try {
    const q = `/api/usage?days=${S.usageDays}${S.usageGlobal ? "&scope=global" : ""}`;
    const j = await api(q);
    S.usage = j;
    renderUsageStats(j);
  } catch (e) { /* 轮询失败静默 */ }
}

function rankRows(list, emptyText) {
  if (!list || !list.length) return `<div class="rank-empty">${emptyText}</div>`;
  const max = Math.max(1, ...list.map((x) => x.tokens));
  return list.map((x) => {
    const w = Math.max(2, Math.round((x.tokens / max) * 100));
    return `<div class="rank-row">
      <div class="rank-name" title="${esc(x.name)}">${esc(x.name)}</div>
      <div class="rank-bar"><i style="width:${w}%"></i></div>
      <div class="rank-val">${fmtNum(x.tokens)}<span>${x.requests} 次</span></div>
    </div>`;
  }).join("");
}

function renderUsageStats(j) {
  const t = j.totals || {};
  const okRate = t.requests ? ((1 - (t.errors || 0) / t.requests) * 100).toFixed(1) + "%" : "—";
  const kpis = [
    ["请求数", fmtNum(t.requests), `${t.errors || 0} 次失败`],
    ["总 tokens", fmtNum(t.tokens), "输入 + 输出"],
    ["输入 tokens", fmtNum(t.prompt), "prompt"],
    ["输出 tokens", fmtNum(t.completion), "completion"],
    ["成功率", okRate, ""],
  ];
  $("#usageKpis").innerHTML = kpis.map(([k, v, s]) =>
    `<div class="kpi"><div class="kpi-k">${k}</div><div class="kpi-v">${v}</div><div class="kpi-s">${s || "&nbsp;"}</div></div>`).join("");

  const daily = j.daily || [];
  const max = Math.max(1, ...daily.map((d) => d.tokens));
  const step = daily.length > 10 ? Math.ceil(daily.length / 7) : 1;
  $("#usageChart").innerHTML = `<div class="bars">` + daily.map((d, i) => {
    const h = d.tokens ? Math.max(3, Math.round((d.tokens / max) * 100)) : 1;
    const lab = daily.length === 1 ? "今天" : (i % step === 0 || i === daily.length - 1 ? d.day.slice(5) : "");
    return `<div class="bar-col" title="${d.day} · ${fmtNum(d.tokens)} tokens · ${d.requests} 次">
      <div class="bar" style="height:${h}%"></div><div class="bar-x">${lab}</div></div>`;
  }).join("") + `</div>`;

  $("#usageProviders").innerHTML = rankRows(j.by_provider, "这段时间还没有调用");
  $("#usageAliases").innerHTML = rankRows(j.by_alias, "这段时间还没有调用");
  const owner = j.role === "owner";
  $("#usageGlobal").hidden = !owner;
  $("#usageGlobal").classList.toggle("on", !!S.usageGlobal);
  $("#usageGlobal").textContent = S.usageGlobal ? "全站（已开启）" : "只看全站";
  $("#usageUsersBlock").hidden = !(owner && S.usageGlobal);
  if (owner && S.usageGlobal) $("#usageUsers").innerHTML = rankRows(j.by_user, "暂无数据");

  const recent = j.recent || [];
  $("#usageRecent").innerHTML = recent.length ? recent.map((r) => `<tr>
      <td class="mono">${fmtTs(r.ts)}</td>
      <td>${esc(r.alias)}</td>
      <td>${esc(r.provider)}</td>
      <td><span class="badge ${r.status < 400 ? "ok" : "err"}">${r.status}</span></td>
      <td>${r.estimated ? "≈" : ""}${fmtNum(r.tokens)}</td>
      <td class="mono">${r.latency_ms} ms${r.stream ? " · 流" : ""}</td>
    </tr>`).join("") : `<tr><td colspan="6" class="rank-empty">还没有调用记录</td></tr>`;

  const scopeText = S.usageGlobal ? "全站" : "我的";
  $("#usageMeta").textContent = `${scopeText} · 近 ${j.days} 天 · 每 60 秒刷新`;
}

function bindUsage() {
  $$("#usageSeg button").forEach((b) => {
    b.onclick = () => {
      S.usageDays = Number(b.dataset.days);
      localStorage.setItem("llm_usage_days", String(S.usageDays));
      $$("#usageSeg button").forEach((x) => x.classList.toggle("on", x === b));
      loadUsage();
    };
  });
  $$("#usageSeg button").forEach((x) => x.classList.toggle("on", Number(x.dataset.days) === S.usageDays));
  $("#usageGlobal").onclick = () => { S.usageGlobal = !S.usageGlobal; loadUsage(); };
}

/* ------------------------------------------------------------ 启动 */
async function boot() {
  bindGlobal();
  bindUsage();
  try {
    await load();
    S.poll = setInterval(refreshState, 8000);
    setInterval(loadUsage, 60000);
    setInterval(loadOvUsage, 120000);
  } catch (e) {
    if (e.message !== "未登录") {
      $("#splashText").textContent = "加载失败：" + e.message;
      $(".spinner").style.display = "none";
    }
  }
}

boot();
