/* Web QQBot 控制台前端 (零依赖 ES6) */
"use strict";

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

let TAB = "status";
let _sbxTimer = null;
let _psTab = "persona";
let _plTab = "installed";
let _setTab = "general";

const TITLES = {
  status: "状态总览",
  sandbox: "沙盒试聊（免 QQ 在线调试）",
  runlog: "运行日志",
  models: "模型管理",
  persona: "人设与风格",
  groups: "群聊触发规则",
  gadmin: "群管理",
  private: "私聊消息",
  memory: "长期记忆",
  stickers: "表情包",
  voice: "语音消息",
  plugins: "插件市场",
  mcp: "MCP 服务",
  zcode: "Agent 联动",
  devctrl: "设备操控",
  platform: "实例与容器",
  backend: "协议接入",
  settings: "设置",
  about: "关于",
};

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function head(sub) {
  return `<h2>${esc(TITLES[TAB] || TAB)}</h2>` + (sub ? `<div class="sub">${sub}</div>` : "");
}

function toast(msg, ok = true) {
  const el = $("#toast");
  el.textContent = String(msg || "");
  el.style.borderLeftColor = ok ? "var(--ok)" : "var(--err)";
  el.style.display = "block";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = "none"; }, 2800);
}

function _dlgBuild(title, body, withInput, okText, danger) {
  const m = document.createElement("div");
  m.className = "dlg-mask";
  m.innerHTML =
    `<div class="dlg" role="dialog" aria-modal="true"><h3></h3><div class="dlg-body"></div>` +
    (withInput ? "<input />" : "") +
    `<div class="dlg-btns"><button class="act ghost">取消</button>` +
    `<button class="act${danger ? " dlg-danger" : ""}">${esc(okText || "确定")}</button></div></div>`;
  m.querySelector("h3").textContent = title || "";
  m.querySelector(".dlg-body").textContent = body || "";
  document.body.appendChild(m);
  return m;
}

function dlgConfirm(opts) {
  const o = typeof opts === "string" ? { body: opts } : (opts || {});
  return new Promise((res) => {
    const m = _dlgBuild(o.title || "确认操作", o.body || "", false, o.okText || "确定", !!o.danger);
    const [bCancel, bOk] = m.querySelectorAll(".dlg-btns button");
    const done = (v) => {
      document.removeEventListener("keydown", onKey);
      m.remove();
      res(v);
    };
    const onKey = (e) => {
      if (e.key === "Escape") done(false);
      else if (e.key === "Enter") done(true);
    };
    bCancel.onclick = () => done(false);
    bOk.onclick = () => done(true);
    m.onclick = (e) => { if (e.target === m) done(false); };
    document.addEventListener("keydown", onKey);
    bOk.focus();
  });
}

function dlgPrompt(opts) {
  const o = typeof opts === "string" ? { body: opts } : (opts || {});
  return new Promise((res) => {
    const m = _dlgBuild(o.title || "输入", o.body || "", true, o.okText || "确定", false);
    const inp = m.querySelector("input");
    inp.value = o.default || "";
    inp.placeholder = o.placeholder || "";
    const [bCancel, bOk] = m.querySelectorAll(".dlg-btns button");
    const done = (v) => {
      document.removeEventListener("keydown", onKey);
      m.remove();
      res(v);
    };
    const onKey = (e) => {
      if (e.key === "Escape") done(null);
      else if (e.key === "Enter") done(inp.value);
    };
    bCancel.onclick = () => done(null);
    bOk.onclick = () => done(inp.value);
    m.onclick = (e) => { if (e.target === m) done(null); };
    document.addEventListener("keydown", onKey);
    inp.focus();
  });
}

async function api(url, opts = {}) {
  const base = window.__BASE__ || "";
  const full = url.startsWith("http") ? url : base + url;
  const headers = Object.assign({}, opts.headers || {});
  if (window.QQBOT_UI_TOKEN) headers["X-UI-Token"] = window.QQBOT_UI_TOKEN;
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    opts = { ...opts, method: opts.method || "POST", body: JSON.stringify(opts.json) };
    delete opts.json;
  }
  const r = await fetch(full, { ...opts, headers, credentials: "same-origin" });
  if (r.status === 401 && window.QQBOT_PLATFORM_MODE) {
    location.reload();
    throw new Error("未登录或会话已过期");
  }
  const txt = await r.text();
  let data = {};
  try { data = txt ? JSON.parse(txt) : {}; } catch { data = { ok: r.ok, raw: txt }; }
  if (!r.ok && data.ok === undefined) data.ok = false;
  return data;
}

async function apiPost(url, body, okMsg) {
  const r = await api(url, { json: body || {} });
  if (r.ok === false) toast(r.error || "操作失败", false);
  else if (okMsg) toast(okMsg, true);
  return r;
}

async function runTask(label, url, body) {
  let st = document.getElementById("taskbox");
  if (!st) {
    st = document.createElement("div");
    st.id = "taskbox";
    st.style.cssText = "position:fixed;right:18px;bottom:64px;z-index:9997;width:320px";
    document.body.appendChild(st);
  }
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<div class="row" style="justify-content:space-between"><b>${esc(label)}</b><span class="k taskphase">准备中</span></div>` +
    `<div style="height:6px;border-radius:3px;background:var(--line);margin-top:8px;overflow:hidden"><div class="taskbar" style="height:100%;width:0%;background:var(--accent);transition:width .2s"></div></div>` +
    `<div class="k taskmsg" style="margin-top:6px;font-size:12px"></div>`;
  st.appendChild(card);
  const r = await api(url, { json: body || {} }).catch((e) => ({ ok: false, error: String(e) }));
  if (r.ok === false || !r.task) {
    card.remove();
    toast(r.error || "任务启动失败", false);
    return r;
  }
  const tid = r.task;
  return new Promise((res) => {
    const iv = setInterval(async () => {
      const s = await api("/api/task/status?id=" + encodeURIComponent(tid)).catch(() => null);
      if (!s) return;
      card.querySelector(".taskbar").style.width = (s.pct || 0) + "%";
      card.querySelector(".taskphase").textContent = `${s.phase || ""} ${s.pct || 0}%`;
      if (s.msg) card.querySelector(".taskmsg").textContent = s.msg;
      if (s.done) {
        clearInterval(iv);
        setTimeout(() => card.remove(), s.ok ? 3000 : 7000);
        res(s.result || { ok: s.ok });
      }
    }, 1100);
  });
}

function goTab(t) {
  const b = document.querySelector(`#nav button[data-t="${t}"]`);
  if (b) b.click();
}

function toggleMobileNav() {
  $("#nav").classList.toggle("open");
}

/* ---- 主题 ---- */
function applyTheme(mode) {
  const dark = mode === "dark" || (mode === "auto" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
  const txt = { auto: "自动", light: "浅色", dark: "深色" }[mode] || "自动";
  const ico = { auto: "◐", light: "☀", dark: "☾" }[mode] || "◐";
  if ($("#themetxt")) $("#themetxt").textContent = txt;
  if ($("#themeico")) $("#themeico").textContent = ico;
}

function cycleTheme() {
  const order = ["auto", "light", "dark"];
  const cur = localStorage.getItem("qqbot_theme") || "auto";
  const nxt = order[(order.indexOf(cur) + 1) % order.length];
  localStorage.setItem("qqbot_theme", nxt);
  applyTheme(nxt);
}

/* ---- 顶部状态胶囊 ---- */
function snowlumaStatusLabel(protocol) {
  return ({
    waiting_qq_login: "等待 QQ 登录",
    connecting: "正在连接 SnowLuma",
    authentication_error: "OneBot 鉴权失败",
    protocol_error: "OneBot 握手失败",
    protocol_unavailable: "SnowLuma 的 OneBot 暂不可用",
    snowluma_unreachable: "无法连接 SnowLuma",
  })[protocol?.state] || "";
}

function updateTopPill(dm, ag, backend, protocol) {
  const pill = $("#top-pill");
  const txt = $("#top-pill-txt");
  if (!pill || !txt) return;
  const ob = (dm && dm.onebot) || {};
  const online = protocol ? protocol.state === "online" : ob.connected;
  pill.className = "status-pill " + (ag && ag.online && dm && dm.online ? (online ? "ok" : "warn") : "err");
  if (!dm?.online && !ag?.online) txt.textContent = "机器人未启动";
  else if (!online) txt.textContent = `核心在线 · ${snowlumaStatusLabel(protocol) || "等待协议连接"} (${backend || "-"})`;
  else txt.textContent = `已连线 · ${ob.nickname || ob.self_id || "QQ"} (${backend || "-"})`;
}

async function platformLogout() {
  await apiPost("/api/v1/platform/logout", {});
  location.reload();
}

/* ======================== 页面渲染器 ======================== */

async function vStatus() {
  const [dm, ag, bk, appCfg, keysRes] = await Promise.all([
    api("/api/daemon-status").catch(() => ({ ok: false })),
    api("/api/agent-status").catch(() => ({ ok: false })),
    api("/api/backends").catch(() => ({})),
    api("/api/app-config").catch(() => ({})),
    api("/api/keys").catch(() => ({ keys: [] })),
  ]);
  if (TAB !== "status") return;
  const dmOn = !!dm.ok;
  const agOn = !!ag.ok;
  const ob = dm.onebot || {
    connected: !!dm.ws_connected,
    nickname: dm.login?.nickname || dm.nickname,
    self_id: dm.login?.user_id || dm.self_id,
  };
  const protocol = dm.protocol;
  const backend = protocol?.backend || bk.current || "-";
  updateTopPill({ online: dmOn, onebot: ob }, { online: agOn }, backend, protocol);

  const cfg = appCfg.config || appCfg || {};
  const keys = keysRes.keys || [];
  const hasKey = keys.length > 0 || !!ag.ready;
  const hasOwner = !!(cfg.owner_qq && String(cfg.owner_qq).trim());
  const isOnline = dmOn && agOn && (!protocol || protocol.state === "online");

  let html = head("查看机器人核心、协议连接与快速上手进度");

  if (!hasKey || !hasOwner) {
    html += `<div class="card hero">
      <div class="row" style="justify-content:space-between">
        <div><b>快速上手引导</b><div class="k">完成以下 3 步即可开始对话调试或接入真实 QQ</div></div>
        <span class="badge warn">待配置</span>
      </div>
      <div class="onboard-steps">
        <div class="onboard-step ${hasKey ? "done" : ""}">
          <b>1. 配置模型 API Key ${hasKey ? "✓" : ""}</b>
          <span class="k">支持 Google AI Studio 原生、Anthropic Messages 与 OpenAI 兼容网关</span>
          <button class="act mini" onclick="goTab('models')">前往模型管理</button>
        </div>
        <div class="onboard-step ${hasOwner ? "done" : ""}">
          <b>2. 设置主人 QQ 号 ${hasOwner ? "✓" : ""}</b>
          <span class="k">沙盒测试可填 10001；真实使用请填你的 QQ 号</span>
          <button class="act mini" onclick="goTab('settings')">前往通用设置</button>
        </div>
        <div class="onboard-step ${isOnline ? "done" : ""}">
          <b>3. 沙盒试聊或接入 QQ ${isOnline ? "✓" : ""}</b>
          <span class="k">免 QQ 可在「沙盒试聊」直接对话；真实 QQ 请到「协议接入」</span>
          <div class="row"><button class="act mini" onclick="goTab('sandbox')">沙盒试聊</button><button class="act ghost mini" onclick="goTab('backend')">协议接入</button></div>
        </div>
      </div>
    </div>`;
  }

  html += `<div class="card">
    <div class="row" style="justify-content:space-between">
      <div>
        <h3>电源与运行控制</h3>
        <div class="k">协议后端：<b class="mono">${esc(backend)}</b> · 账号：<span class="mono">${esc(ob.nickname || ob.self_id || "未登录")}</span></div>
      </div>
      <div class="row">
        <button class="act" onclick="powerAct('on')">启动 / 重连</button>
        <button class="act ghost danger" onclick="powerAct('off')">停止机器人</button>
        <button class="act ghost" onclick="togglePause(${!ag.paused})">${ag.paused ? "恢复发言" : "暂停发言"}</button>
      </div>
    </div>
  </div>`;

  html += `<div class="grid">
    <div class="card">
      <div class="k">消息管道 (Daemon)</div>
      <div style="margin:6px 0"><span class="badge ${dmOn ? "ok" : "err"}">${dmOn ? "在线" : "离线"}</span></div>
      ${dm.error_code === "port_conflict" ? `<div class="k">${esc(dm.error)}</div>` : ""}
      <div class="k">OneBot：${snowlumaStatusLabel(protocol) || (ob.connected ? `已连接 (${esc(ob.nickname || ob.self_id || "")})` : "未连接")}</div>
      ${protocol?.state === "waiting_qq_login" ? '<div class="k">请在 noVNC 扫码。已登录时，请检查 SnowLuma 的 OneBot 服务是否启用。</div>' : ""}
    </div>
    <div class="card">
      <div class="k">自治大脑 (Agent)</div>
      <div style="margin:6px 0"><span class="badge ${agOn ? (ag.paused ? "warn" : "ok") : "err"}">${agOn ? (ag.paused ? "已暂停" : "运行中") : "离线"}</span></div>
      ${ag.error_code === "port_conflict" ? `<div class="k">${esc(ag.error)}</div>` : ""}
      <div class="k">当前模型：${esc(ag.active_model || "-")}</div>
    </div>
    <div class="card">
      <div class="k">消息与健康度</div>
      <div style="margin:6px 0">已处理 <b>${ag.processed ?? 0}</b> · 异常 <b>${ag.errors ?? 0}</b></div>
      <div class="k">活跃人设：${esc(ag.active_persona || "默认")}</div>
    </div>
  </div>`;

  if (agOn && (ag.health || {}).degraded) {
    html += `<div class="card" style="border-color:var(--warn)"><b>模型链路告警</b><div class="k" style="margin-top:4px">${esc((ag.health || {}).last_error || "连续调用失败，请检查 Key 或切换备用模型")}</div></div>`;
  }

  $("#view").innerHTML = html;
}

async function powerAct(act) {
  const r = await apiPost(`/api/power/${act}`, {}, act === "on" ? "已执行启动" : "已停止");
  if (r) setTimeout(load, 600);
}

async function togglePause(paused) {
  await apiPost("/api/pause", { paused }, paused ? "已暂停主动发言" : "已恢复发言");
  load();
}

/* ---- 沙盒试聊 ---- */
async function vSandbox() {
  const cfgRes = await api("/api/app-config").catch(() => ({ config: {} }));
  const owner = (cfgRes.config || cfgRes || {}).owner_qq || "10001";
  $("#view").innerHTML = head("无需真实 QQ，直接在浏览器测试私聊、群聊 @ 与主人指令") +
    `<div class="card">
      <div class="row" style="margin-bottom:10px">
        <select id="sbx-type" onchange="sbxRefresh()">
          <option value="private">私聊模式</option>
          <option value="group">群聊模式</option>
        </select>
        <input id="sbx-uid" value="${esc(owner)}" placeholder="发送者 QQ" style="width:130px" />
        <input id="sbx-gid" value="999001" placeholder="群号 (群聊有效)" style="width:130px" />
        <label class="k"><input type="checkbox" id="sbx-at" checked /> @机器人</label>
        <button class="act ghost mini" onclick="sbxQuick('状态')">查状态</button>
        <button class="act ghost mini" onclick="sbxQuick('你好呀，自我介绍一下')">打招呼</button>
        <button class="act ghost mini" style="margin-left:auto" onclick="sbxRefresh()">刷新记录</button>
      </div>
      <div id="sbx-chat" class="chat-wrap"><div class="k">加载对话中…</div></div>
      <div class="row">
        <input id="sbx-text" placeholder="输入测试消息，按 Enter 发送…" style="flex:1;min-width:200px" onkeydown="if(event.key==='Enter'&&!event.shiftKey){event.preventDefault();sbxSend()}" />
        <button class="act" onclick="sbxSend()">发送</button>
      </div>
    </div>`;
  await sbxRefresh();
  clearInterval(_sbxTimer);
  _sbxTimer = setInterval(() => { if (TAB === "sandbox") sbxRefresh(true); }, 2500);
}

async function sbxRefresh(quiet = false) {
  const ct = ($("#sbx-type") || {}).value || "private";
  const cid = ct === "group" ? (($("#sbx-gid") || {}).value || "999001") : (($("#sbx-uid") || {}).value || "10001");
  const r = await api(`/api/sandbox/history?chat_type=${encodeURIComponent(ct)}&chat_id=${encodeURIComponent(cid)}`).catch(() => null);
  const box = $("#sbx-chat");
  if (!box || !r) return;
  const items = r.items || [];
  if (!items.length) {
    if (!quiet) box.innerHTML = `<div class="k">暂无消息，在下方输入内容开始沙盒试聊（建议先在「设置」中把主人 QQ 设为 ${esc(($("#sbx-uid") || {}).value || "10001")}）。</div>`;
    return;
  }
  box.innerHTML = items.map((m) => {
    const isBot = !!m.is_bot;
    return `<div class="msg-row ${isBot ? "bot" : "user"}">
      <div class="msg-meta">${esc(isBot ? "机器人" : (m.sender_name || m.sender_id || "测试用户"))}</div>
      <div class="msg-bubble">${esc(m.text || "")}</div>
    </div>`;
  }).join("");
  box.scrollTop = box.scrollHeight;
}

async function sbxSend(overrideText) {
  const inp = $("#sbx-text");
  const text = (overrideText !== undefined ? overrideText : (inp ? inp.value : "")).trim();
  if (!text) return;
  if (overrideText === undefined && inp) inp.value = "";
  const ct = ($("#sbx-type") || {}).value || "private";
  const uid = ($("#sbx-uid") || {}).value || "10001";
  const gid = ($("#sbx-gid") || {}).value || "999001";
  const cid = ct === "group" ? gid : uid;
  const atMe = !!($("#sbx-at") && $("#sbx-at").checked);
  await apiPost("/api/sandbox/send", { chat_type: ct, chat_id: cid, user_id: uid, text, at_bot: atMe });
  setTimeout(sbxRefresh, 350);
}

function sbxQuick(txt) {
  sbxSend(txt);
}

/* ---- 运行日志 ---- */
async function vRunlog() {
  const src = window.__LOG_SRC || "all";
  const r = await api(`/api/runlog?src=${encodeURIComponent(src)}&tail=220`);
  if (TAB !== "runlog") return;
  const lines = (r.lines || []).map((x) => typeof x === "string" ? x : `[${x.ts || ""}] [${x.src || ""}] ${x.msg || ""}`).join("\n");
  $("#view").innerHTML = head("查看 daemon / agent / 协议实时日志") +
    `<div class="card">
      <div class="row" style="margin-bottom:10px">
        <select onchange="window.__LOG_SRC=this.value;vRunlog()">
          ${["all", "agent", "daemon", "ui", "mock"].map((s) => `<option value="${s}" ${src === s ? "selected" : ""}>${s}</option>`).join("")}
        </select>
        <button class="act ghost mini" onclick="vRunlog()">刷新日志</button>
      </div>
      <pre class="logbox">${esc(lines || "（暂无日志）")}</pre>
    </div>`;
}

/* ---- 模型管理 ---- */
const _FALLBACK_PROVIDERS = [
  { id: "aistudio", label: "Google AI Studio（原生 Gemini API）" },
  { id: "gemini", label: "Google AI Studio（OpenAI 兼容格式）" },
  { id: "anthropic", label: "Anthropic Messages" },
  { id: "openai", label: "OpenAI" },
  { id: "deepseek", label: "DeepSeek" },
  { id: "siliconflow", label: "硅基流动 SiliconFlow" },
  { id: "openrouter", label: "OpenRouter" },
  { id: "zhipu", label: "智谱 BigModel" },
  { id: "kimi", label: "Kimi 月之暗面" },
  { id: "grok", label: "xAI Grok" },
  { id: "opencode", label: "OpenCode（Go / Go Plus / Go Teams）" },
  { id: "commandcode", label: "CommandCode" },
  { id: "custom", label: "自定义 OpenAI 兼容" },
];

async function vModels() {
  const [cfg, keysRes] = await Promise.all([api("/api/config"), api("/api/keys")]);
  if (TAB !== "models") return;
  window._MOD_CFG = cfg;
  window._KEYS = keysRes.keys || [];
  const models = cfg.models || [];
  const keys = window._KEYS;
  const keyIds = new Set(keys.map((k) => k.id));
  const providers = (Array.isArray(keysRes.providers) && keysRes.providers.length) ? keysRes.providers : _FALLBACK_PROVIDERS;
  const sugg = cfg.model_suggestions || {};
  const thDef = ((cfg.thinking || {})._default) || { enabled: false, level: "medium" };

  const keyCards = keys.map((k) => `<div class="card" style="margin-bottom:8px">
    <div class="row" style="justify-content:space-between">
      <div>
        <b>${esc(k.label || k.id)}</b>
        <span class="badge mono">${esc(k.id)}</span>
        <span class="badge">${esc(k.provider_label || k.provider || "openai")}</span>
        ${k.primary ? '<span class="badge ok">主 Key</span>' : ""}
        <span class="k mono">${esc(k.mask || "***")}</span>
      </div>
      <div class="row">
        ${k.primary ? "" : `<button class="act ghost mini" onclick="setPrimaryKey('${esc(k.id)}')">设为主 Key</button>`}
        <button class="act ghost mini" onclick="openAddModelFor('${esc(k.id)}','${esc(k.provider || "aistudio")}')">+ 添加模型</button>
        <button class="act ghost danger mini" onclick="delKey('${esc(k.id)}')">删除</button>
      </div>
    </div>
    ${k.base_url ? `<div class="k mono" style="margin-top:4px">${esc(k.base_url)}</div>` : ""}
  </div>`).join("") || `<div class="card k">尚未添加任何 API Key，请先在下方添加。</div>`;

  const modelRows = models.map((m, idx) => {
    const mid = typeof m === "string" ? m : (m.model || "");
    const kid = typeof m === "string" ? "main" : (m.key || "main");
    const orphan = kid !== "main" && !keyIds.has(kid);
    const ctx = typeof m === "object" ? (m.ctx || "") : "";
    const mo = typeof m === "object" ? (m.max_out || "") : "";
    return `<tr>
      <td class="mono">${esc(mid)}</td>
      <td class="mono">${esc(kid)} ${orphan ? '<span class="badge err">凭据已删除</span>' : ""}</td>
      <td>${ctx ? esc(ctx) + "k" : "默认"} / ${mo || "默认"}</td>
      <td class="row">
        <button class="act ghost mini" onclick="moveModel(${idx},-1)">↑</button>
        <button class="act ghost mini" onclick="moveModel(${idx},1)">↓</button>
        <button class="act ghost mini" onclick="pinModel('${esc(mid)}','${esc(kid)}')">置顶</button>
        <button class="act ghost danger mini" onclick="delModel(${idx})">删</button>
      </td>
    </tr>`;
  }).join("");

  $("#view").innerHTML = head("管理 API Key 凭据、模型降级链与推理参数") +
    `<div class="card">
      <h3>1. API Key 凭据</h3>
      ${keyCards}
      <div class="form-grid" style="margin-top:12px" onkeydown="if(event.key==='Enter'){event.preventDefault();addKey()}">
        <select id="k-prov" onchange="onProvChange()">
          ${providers.map((p) => `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("")}
        </select>
        <input id="k-label" placeholder="备注名 (如 main)" />
        <input id="k-val" type="password" placeholder="粘贴 API Key" />
        <input id="k-url" placeholder="自定义反代 Base URL（可选）" />
        <div class="row full" style="justify-content:space-between">
          <span class="k" id="k-err" style="color:var(--err)"></span>
          <button class="act" onclick="addKey()">添加 Key</button>
        </div>
      </div>
    </div>
    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <h3>2. 模型降级链（自上而下依次尝试）</h3>
        <div class="row">
          <button class="act ghost mini" onclick="openAddModelFor('','aistudio')">+ 手动添加模型</button>
          <button class="act ghost mini" onclick="pinModel('','',true)">取消置顶</button>
        </div>
      </div>
      <table><thead><tr><th>模型 ID</th><th>Key ID</th><th>上下文 / 最大输出</th><th>操作</th></tr></thead>
      <tbody>${modelRows || '<tr><td colspan="4" class="k">暂无模型条目</td></tr>'}</tbody></table>
      <div class="row" style="margin-top:10px">
        <label class="k">专用识图模型 <input id="m-vis" value="${esc(cfg.vision_model || "")}" placeholder="留空按模型链自动选择" style="min-width:220px" /></label>
        <button class="act ghost mini" onclick="apiPost('/api/config',{vision_model:$('#m-vis').value.trim()},'识图模型已保存')">保存识图模型</button>
      </div>
      <div class="k" style="margin-top:8px">建议模型参考：${esc(Object.keys(sugg).slice(0, 6).join(" / "))}</div>
    </div>
    <div class="card">
      <h3>3. 默认推理参数（Thinking）</h3>
      <div class="row">
        <label class="k"><input type="checkbox" id="th-en" ${thDef.enabled ? "checked" : ""} /> 启用默认深度推理</label>
        <label class="k">强度 <select id="th-lv">${["low", "medium", "high"].map((lv) => `<option value="${lv}" ${(thDef.level || "medium") === lv ? "selected" : ""}>${lv}</option>`).join("")}</select></label>
        <button class="act ghost mini" onclick="saveThinking()">保存推理设置</button>
      </div>
    </div>`;
  onProvChange();
}

function onProvChange() {
  const prov = ($("#k-prov") || {}).value;
  const urlEl = $("#k-url");
  if (urlEl) urlEl.placeholder = prov === "custom" ? "必填：如 https://api.example.com/v1" : "自定义反代 Base URL（可选）";
}

async function addKey() {
  const provider = $("#k-prov").value;
  const label = $("#k-label").value.trim() || provider;
  const key = $("#k-val").value.trim();
  const base_url = $("#k-url").value.trim();
  const errEl = $("#k-err");
  if (errEl) errEl.textContent = "";
  if (!key) {
    if (errEl) errEl.textContent = "请先粘贴 API Key";
    return toast("请输入 API Key", false);
  }
  if (provider === "custom" && !base_url) {
    if (errEl) errEl.textContent = "自定义供应商必须填写 Base URL";
    return toast("自定义供应商需填 Base URL", false);
  }
  const r = await apiPost("/api/keys/add", { provider, label, key, base_url }, "Key 已添加");
  if (r && r.ok !== false) vModels();
  else if (errEl) errEl.textContent = (r && r.error) || "添加失败";
}

async function setPrimaryKey(id) {
  await apiPost("/api/keys/primary", { id }, `已将 ${id} 设为主 Key`);
  vModels();
}

async function saveThinking() {
  const th = Object.assign({}, ((window._MOD_CFG || {}).thinking || {}), {
    _default: { enabled: !!$("#th-en").checked, level: $("#th-lv").value || "medium" },
  });
  await apiPost("/api/config", { thinking: th }, "推理参数已保存");
  vModels();
}

async function delKey(id) {
  if (!await dlgConfirm({ title: "删除 Key", body: `确定删除凭据 ${id} 吗？`, danger: true })) return;
  await apiPost("/api/keys/del", { id }, "已删除");
  vModels();
}

async function openAddModelFor(kid, prov) {
  const sugg = ((window._MOD_CFG || {}).model_suggestions || {})[prov] || [];
  const hint = sugg.length ? `推荐：${sugg.slice(0, 3).join(", ")}` : "输入完整模型 ID";
  const mid = await dlgPrompt({ title: "添加模型到降级链", body: hint, default: sugg[0] || "" });
  if (!mid || !mid.trim()) return;
  const useKid = kid || ((window._KEYS || [])[0] || {}).id || "main";
  const models = [...((window._MOD_CFG || {}).models || []), { model: mid.trim(), key: useKid }];
  await apiPost("/api/config", { models }, "已添加到模型链");
  vModels();
}

async function moveModel(idx, dir) {
  const models = [...((window._MOD_CFG || {}).models || [])];
  const j = idx + dir;
  if (j < 0 || j >= models.length) return;
  [models[idx], models[j]] = [models[j], models[idx]];
  await apiPost("/api/config", { models }, "顺序已更新");
  vModels();
}

async function delModel(idx) {
  const models = [...((window._MOD_CFG || {}).models || [])];
  models.splice(idx, 1);
  await apiPost("/api/config", { models }, "已移除");
  vModels();
}

async function pinModel(model, kid, clear = false) {
  await apiPost("/api/pin-model", clear ? { clear: true } : { model, kid }, clear ? "已取消置顶" : `已置顶 ${model}`);
}

/* ---- 人设与风格 ---- */
async function vPersonas() {
  const [ps, routes] = await Promise.all([api("/api/personas"), api("/api/persona-routes").catch(() => ({}))]);
  if (TAB !== "persona") return;
  window._PS_DATA = ps;
  const names = ps.names || Object.keys(ps.personas || {});
  const active = ps.active || "";
  const cards = names.map((n) => `<div class="card" style="margin-bottom:8px">
    <div class="row" style="justify-content:space-between">
      <div><b>${esc(n)}</b> ${n === active ? '<span class="badge ok">当前启用</span>' : ""}</div>
      <div class="row">
        <button class="act mini" onclick="psSwitch('${esc(n)}')">启用</button>
        <button class="act ghost mini" onclick="psEdit('${esc(n)}')">编辑</button>
        <button class="act ghost danger mini" onclick="psDel('${esc(n)}')">删除</button>
      </div>
    </div>
  </div>`).join("");

  $("#view").innerHTML = head("管理机器人人设卡片、全局通用设定与群/好友独立人设路由") +
    `<div class="row" style="margin-bottom:12px">
      <button class="act ${_psTab === "persona" ? "" : "ghost"}" onclick="_psTab='persona';vPersonas()">人设卡片</button>
      <button class="act ${_psTab === "style" ? "" : "ghost"}" onclick="_psTab='style';vPersonas()">群/好友路由与全局设定</button>
      <button class="act ghost" style="margin-left:auto" onclick="psNew()">+ 新建人设</button>
    </div>` +
    (_psTab === "persona"
      ? (cards || '<div class="card k">暂无人设卡片</div>') +
        `<div class="card" id="ps-editor" style="display:none">
          <h3 id="ps-ed-title">编辑人设</h3>
          <textarea id="ps-ed-body" style="min-height:220px"></textarea>
          <div class="row" style="margin-top:8px"><button class="act" onclick="psSave()">保存人设</button></div>
        </div>`
      : `<div class="card">
          <h3>全局通用设定（附加到所有人设前）</h3>
          <textarea id="ps-global">${esc(ps.global || "")}</textarea>
          <div class="row" style="margin-top:8px"><button class="act" onclick="apiPost('/api/personas/global',{text:$('#ps-global').value},'全局设定已保存')">保存全局设定</button></div>
        </div>
        <div class="card">
          <h3>当前分群 / 好友独立人设路由</h3>
          <pre class="logbox" style="max-height:260px">${esc(JSON.stringify(routes.routes || routes, null, 2))}</pre>
        </div>`);
}

async function psSwitch(name) { await apiPost("/api/personas/switch", { name }, `已切换至 ${name}`); vPersonas(); }
async function psEdit(name) {
  const r = await api(`/api/personas/detail?name=${encodeURIComponent(name)}`);
  $("#ps-editor").style.display = "block";
  $("#ps-ed-title").textContent = `编辑人设：${name}`;
  $("#ps-ed-title").dataset.name = name;
  $("#ps-ed-body").value = r.text || ((window._PS_DATA || {}).personas || {})[name] || "";
}
async function psSave() {
  const name = $("#ps-ed-title").dataset.name;
  await apiPost("/api/personas/save", { name, text: $("#ps-ed-body").value }, "人设已保存");
  vPersonas();
}
async function psNew() {
  const name = await dlgPrompt({ title: "新建人设", body: "请输入人设名称：" });
  if (!name || !name.trim()) return;
  await apiPost("/api/personas/save", { name: name.trim(), text: "你是一个友善、自然、有个性特征的 AI 助手。" }, "已创建");
  vPersonas();
}
async function psDel(name) {
  if (!await dlgConfirm({ title: "删除人设", body: `确定删除「${name}」吗？`, danger: true })) return;
  await apiPost("/api/personas/delete", { name }, "已删除");
  vPersonas();
}

/* ---- 群聊触发规则 / 私聊消息 / 群管理 ---- */
const GROUP_REPLY_MODES = {
  standard: ["标准", "@机器人或引用回复机器人"],
  keyword: ["关键词", "标准触发，加上消息包含关键词"],
  chat: ["闲聊", "关键词触发，加上按概率参与群聊"],
};
const GROUP_REPLY_FIELDS = ["reply_mode", "keywords", "chat_probability", "chat_min_interval_sec"];

function groupReplyForm(id, config, saveLabel, canInherit = false) {
  const options = Object.entries(GROUP_REPLY_MODES).map(([mode, [label]]) =>
    `<option value="${mode}" ${mode === config.reply_mode ? "selected" : ""}>${label}</option>`).join("");
  const probability = Number((Number(config.chat_probability ?? 0.15) * 100).toFixed(10));
  const keywords = Array.isArray(config.keywords) ? config.keywords.join("\n") : "";
  return `<form id="${id}-form">
    <div class="row" style="margin-top:10px">
      <label for="${id}-mode">触发模式</label>
      <select id="${id}-mode" name="reply_mode" aria-describedby="${id}-hint" ${config.paused ? "disabled" : ""}>${options}</select>
      <span class="k" id="${id}-hint"></span>
    </div>
    <div id="${id}-keyword-fields" style="margin-top:10px">
      <label for="${id}-keywords">关键词（每行一个，最多 50 个）</label>
      <textarea id="${id}-keywords" name="keywords" rows="3">${esc(keywords)}</textarea>
    </div>
    <div id="${id}-chat-fields" style="margin-top:10px">
      <div class="row">
        <label for="${id}-probability">闲聊触发概率（%）</label>
        <input id="${id}-probability" name="chat_probability" type="number" min="0" max="100" step="any" value="${esc(probability)}" style="width:95px" />
        <label for="${id}-interval">最短闲聊间隔（秒）</label>
        <input id="${id}-interval" name="chat_min_interval_sec" type="number" min="0" max="3600" step="1" value="${esc(config.chat_min_interval_sec ?? 45)}" style="width:95px" />
      </div>
    </div>
    <div class="row" style="margin-top:10px">
      <button class="act" type="submit">${saveLabel}</button>
      ${canInherit ? '<button class="act ghost" type="button" id="grp-inherit">恢复跟随全局</button>' : ""}
    </div>
  </form>`;
}

function bindGroupReplyForm(id, save) {
  const form = $(`#${id}-form`);
  const fields = form.elements;
  const mode = fields.namedItem("reply_mode");
  const keywords = fields.namedItem("keywords");
  const probability = fields.namedItem("chat_probability");
  const interval = fields.namedItem("chat_min_interval_sec");
  const submit = form.querySelector('[type="submit"]');
  const values = () => ({
    reply_mode: mode.value,
    keywords: keywords.value.split("\n").map((word) => word.trim()).filter(Boolean),
    chat_probability: probability.valueAsNumber / 100,
    chat_min_interval_sec: interval.valueAsNumber,
  });
  const changed = (current, initial) => GROUP_REPLY_FIELDS.filter((key) =>
    JSON.stringify(current[key]) !== JSON.stringify(initial[key]));
  let baseline = values();
  const sync = () => {
    const canUseKeywords = mode.value !== "standard";
    const canUseChat = mode.value === "chat";
    $(`#${id}-hint`).textContent = GROUP_REPLY_MODES[mode.value][1];
    $(`#${id}-keyword-fields`).hidden = keywords.disabled = !canUseKeywords;
    $(`#${id}-chat-fields`).hidden = probability.disabled = interval.disabled = !canUseChat;
    probability.required = interval.required = canUseChat;
  };
  mode.onchange = sync;
  sync();
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const config = values();
    const patch = Object.fromEntries(changed(config, baseline)
      .filter((key) => !fields.namedItem(key).disabled)
      .map((key) => [key, config[key]]));
    if (!Object.keys(patch).length) return toast("没有需要保存的更改");
    if (patch.keywords?.length > 50) return toast("最多填写 50 个关键词", false);
    if (id === "grp-default" && patch.keywords?.some((word) => Array.from(word).length > 30)) {
      return toast("全局关键词每个最多 30 个字符", false);
    }
    submit.disabled = true;
    try {
      if (await save(patch)) Object.assign(baseline, patch);
    } catch (e) {
      toast(`保存失败：${e.message}`, false);
    } finally {
      submit.disabled = false;
    }
  };
  return { hasChanges: () => submit.disabled || changed(values(), baseline).length > 0 };
}

async function vGroups() {
  const [g, defaults, rules] = await Promise.all([
    api("/api/groups"), api("/api/reply-config"), api("/api/group-modes"),
  ]);
  if (TAB !== "groups") return;
  const modes = rules.modes || {};
  let whitelist = g.groups || [];
  let names = {};
  $("#view").innerHTML = head("为允许响应的群设置默认触发方式，也可以按群单独配置。") +
    `<div class="card">
      <h3>全局默认规则</h3>
      ${defaults.ok ? groupReplyForm("grp-default", defaults, "保存全局规则") : `<div class="k">${esc(defaults.error || "无法加载全局规则")}</div>`}
    </div>
    <div class="card">
      <h3>单群规则</h3>
      ${defaults.ok && rules.ok ? `<form id="grp-select-form" class="row">
        <label for="grp-id">群号</label>
        <input id="grp-id" type="text" inputmode="numeric" pattern="[0-9]{1,12}" maxlength="12" required list="grp-known" placeholder="输入群号或从列表选择" />
        <datalist id="grp-known"></datalist>
        <button class="act ghost" type="submit">查看规则</button>
      </form><div id="grp-selected"></div>` : `<div class="k">${esc(rules.error || "无法加载单群规则")}</div>`}
    </div>
    <div class="card">
      <h3><label for="grp-wl">群白名单（每行一个群号）</label></h3>
      ${g.ok ? `<textarea id="grp-wl">${esc(whitelist.join("\n"))}</textarea>
      <div class="row" style="margin-top:10px">
        <button class="act" id="grp-save-wl" type="button">保存白名单</button>
      </div>` : `<div class="k">${esc(g.error || "无法加载白名单")}</div>`}
    </div>`;

  const picker = $("#grp-select-form");
  const known = $("#grp-known");
  const selected = $("#grp-selected");
  const updateKnown = () => {
    if (!known) return;
    const ids = new Set([...Object.keys(modes), ...whitelist, ...Object.keys(names)]);
    known.innerHTML = Array.from(ids, (gid) => {
      const overridden = GROUP_REPLY_FIELDS.some((key) => Object.hasOwn(modes[gid] || {}, key));
      const label = [names[gid], overridden ? "已设单群规则" : ""].filter(Boolean).join(" · ");
      return `<option value="${esc(gid)}" label="${esc(label)}"></option>`;
    }).join("");
  };
  updateKnown();
  api("/api/group-names").then((r) => {
    names = r.names || {};
    if (known?.isConnected) updateKnown();
  }).catch(() => {});

  let activeGroup;
  let groupForm;
  let savingGroup = false;
  const renderGroup = (gid) => {
    activeGroup = gid;
    const override = modes[gid] || {};
    const hasOverride = GROUP_REPLY_FIELDS.some((key) => Object.hasOwn(override, key));
    const status = hasOverride ? "已设置单群规则，未覆盖的字段沿用全局默认" : "跟随全局默认";
    selected.innerHTML = `<div class="k" style="margin-top:10px">群 ${esc(gid)} · ${status}${override.paused ? " · 已暂停回应" : ""}</div>` +
      groupReplyForm("grp-rule", { ...defaults, ...override }, "保存单群规则", hasOverride);

    const saveGroup = async (patch, message) => {
      if (savingGroup) return false;
      savingGroup = selected.inert = true;
      try {
        const r = await apiPost("/api/group-modes", { chat_id: gid, override: patch, preserve_paused: true }, message);
        if (!r.ok) return false;
        modes[gid] = r.saved || {};
        if (Object.keys(modes[gid]).length === 0) delete modes[gid];
        updateKnown();
        if (selected.isConnected && activeGroup === gid) renderGroup(gid);
        return true;
      } finally {
        savingGroup = selected.inert = false;
      }
    };
    groupForm = bindGroupReplyForm("grp-rule", (patch) => saveGroup(patch, "已保存单群规则"));
    const inherit = $("#grp-inherit");
    if (inherit) inherit.onclick = async () => {
      inherit.disabled = true;
      try {
        await saveGroup({ inherit_reply: true }, "已恢复跟随全局");
      } catch (e) {
        toast(`保存失败：${e.message}`, false);
      } finally {
        inherit.disabled = false;
      }
    };
  };
  if (picker) picker.onsubmit = (event) => {
    event.preventDefault();
    if (savingGroup) return;
    renderGroup($("#grp-id").value.trim());
  };
  if (defaults.ok) bindGroupReplyForm("grp-default", async (patch) => {
    const r = await apiPost("/api/reply-config", patch, "已保存全局规则");
    if (!r.ok) return false;
    Object.assign(defaults, patch);
    if (selected?.isConnected && activeGroup && !savingGroup && !groupForm.hasChanges()) renderGroup(activeGroup);
    return true;
  });
  const saveWhitelist = $("#grp-save-wl");
  if (saveWhitelist) saveWhitelist.onclick = async () => {
    const groups = $("#grp-wl").value.split(/[\s,，]+/).filter((gid) => /^\d+$/.test(gid));
    saveWhitelist.disabled = true;
    try {
      const r = await apiPost("/api/groups", { groups }, `已保存 ${groups.length} 个群`);
      if (r.ok) {
        whitelist = groups;
        updateKnown();
      }
    } catch (e) {
      toast(`保存失败：${e.message}`, false);
    } finally {
      saveWhitelist.disabled = false;
    }
  };
}

async function vGroupAdmin() {
  const r = await api("/api/gadmin");
  if (TAB !== "gadmin") return;
  $("#view").innerHTML = head("群管策略（定时全员禁言、关键词撤回/禁言、对话群管开关）") +
    `<div class="card">
      <label class="master"><input type="checkbox" id="ga-chat" ${r.chat_enabled ? "checked" : ""} onchange="apiPost('/api/gadmin-chat',{enabled:this.checked},'已更新对话群管开关')" /> <b>允许主人在对话中下达自然语言群管指令</b></label>
    </div>
    <div class="card">
      <h3>快速群管操作</h3>
      <div class="row">
        <input id="ga-gid" placeholder="群号" style="width:130px" />
        <input id="ga-uid" placeholder="目标 QQ (禁言用)" style="width:140px" />
        <input id="ga-min" type="number" value="10" style="width:80px" />
        <button class="act mini" onclick="apiPost('/api/member-ban',{group_id:$('#ga-gid').value,user_id:$('#ga-uid').value,minutes:parseInt($('#ga-min').value)||10},'已执行禁言')">禁言成员</button>
        <button class="act ghost mini" onclick="apiPost('/api/whole-ban',{group_id:$('#ga-gid').value,on:true},'已开启全员禁言')">全员禁言</button>
        <button class="act ghost mini" onclick="apiPost('/api/whole-ban',{group_id:$('#ga-gid').value,on:false},'已关闭全员禁言')">解除全员禁言</button>
      </div>
    </div>`;
}

async function vPrivate() {
  const r = await api("/api/private-config");
  if (TAB !== "private") return;
  const wl = r.qq_whitelist || r.whitelist || [];
  $("#view").innerHTML = head("配置允许私聊的 QQ 白名单") +
    `<div class="card">
      <label class="master" style="margin-bottom:10px"><input type="checkbox" id="pv-all" ${r.allow_all ? "checked" : ""} /> <b>允许所有好友私聊</b>（关闭时仅白名单与主人可私聊）</label>
      <textarea id="pv-wl">${esc(wl.join("\n"))}</textarea>
      <div class="row" style="margin-top:10px">
        <button class="act" onclick="apiPost('/api/private-config',{allow_all:$('#pv-all').checked,qq_whitelist:$('#pv-wl').value.split(/[\\s,，]+/).map(x=>x.trim()).filter(x=>/^\\d+$/.test(x))},'私聊配置已保存')">保存设置</button>
      </div>
    </div>`;
}

/* ---- 长期记忆 ---- */
async function vMemory() {
  const r = await api("/api/memory?limit=80");
  if (TAB !== "memory") return;
  const items = r.items || [];
  $("#view").innerHTML = head("查看与管理按话题检索的长期记忆流") +
    `<div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <span>共 ${items.length} 条记录</span>
        <button class="act ghost danger mini" onclick="memClear()">清空记忆</button>
      </div>
      <table><thead><tr><th>作用域</th><th>内容</th><th>操作</th></tr></thead><tbody>` +
    (items.map((it) => `<tr>
      <td class="mono">${esc(it.scope || "")}:${esc(it.target_id || "")}</td>
      <td>${esc(it.text || "")}</td>
      <td><button class="act ghost danger mini" onclick="apiPost('/api/memory/delete',{id:'${esc(it.id)}'},'已删除').then(vMemory)">删</button></td>
    </tr>`).join("") || '<tr><td colspan="3" class="k">暂无记忆</td></tr>') +
    "</tbody></table></div>";
}

async function memClear() {
  if (!await dlgConfirm({ title: "清空记忆", body: "确定清空全部长期记忆吗？此操作不可撤销。", danger: true })) return;
  await apiPost("/api/memory/clear", {}, "已清空");
  vMemory();
}

/* ---- 表情包 ---- */
async function vStickers() {
  const curPool = window._STK_POOL || "_global";
  const r = await api(`/api/stickers?pool=${encodeURIComponent(curPool)}`);
  if (TAB !== "stickers") return;
  const pools = Array.isArray(r.pools) ? r.pools : [];
  const activePool = r.pool || curPool;
  window._STK_POOL = activePool;
  const items = r.items || [];
  $("#view").innerHTML = head("三层表情包库（通用池 / 人设池 / 收藏池）") +
    `<div class="card">
      <div class="row" style="margin-bottom:10px">
        ${pools.map((p) => `<button class="act ${p.id === activePool ? "" : "ghost"} mini" onclick="window._STK_POOL='${esc(p.id)}';vStickers()">${esc(p.label || p.id)}</button>`).join("")}
        <button class="act ghost mini" style="margin-left:auto" onclick="apiPost('/api/stickers/sync-qq',{pool:'${esc(activePool)}',count:20},'已同步 QQ 收藏表情').then(vStickers)">从 QQ 同步收藏</button>
      </div>
      <div class="stk-grid">${items.slice(0, 60).map((it) => `<div class="stk-item">
        <img src="/api/stickers/thumb?pool=${encodeURIComponent(activePool)}&id=${encodeURIComponent(it.id)}" loading="lazy" />
        <div class="k">${esc(it.desc || it.tag || it.id)}</div>
        <button class="act ghost danger mini" onclick="apiPost('/api/stickers/delete',{pool:'${esc(activePool)}',id:'${esc(it.id)}'},'已删除').then(vStickers)">删除</button>
      </div>`).join("") || '<div class="k">该表情池暂无表情</div>'}</div>
    </div>`;
}

/* ---- 语音消息 ---- */
async function vVoice() {
  const r = await api("/api/voice/meta");
  if (TAB !== "voice") return;
  const c = r.config || r || {};
  $("#view").innerHTML = head("配置语音合成引擎（Gemini 3.8 TTS / OpenAI / Edge TTS / GPT-SoVITS）") +
    `<div class="card">
      <label class="master" style="margin-bottom:10px"><input type="checkbox" id="vc-on" ${c.enabled ? "checked" : ""} /> <b>启用语音回复</b></label>
      <div class="row" style="margin-bottom:10px">
        <label class="k">引擎 <select id="vc-eng">${["gemini", "openai", "edge", "gsv"].map((e) => `<option value="${e}" ${c.engine === e ? "selected" : ""}>${e}</option>`).join("")}</select></label>
        <label class="k">音色 <input id="vc-voice" value="${esc(c.voice || "Kore")}" /></label>
        <button class="act" onclick="apiPost('/api/voice/config',{enabled:$('#vc-on').checked,engine:$('#vc-eng').value,voice:$('#vc-voice').value},'语音配置已保存')">保存配置</button>
      </div>
    </div>`;
}

/* ---- 设备操控 / MCP / Agent 联动 ---- */
async function vDevCtrl() {
  const [rc, code] = await Promise.all([api("/api/reply-config"), api("/api/devctrl-code").catch(() => ({}))]);
  if (TAB !== "devctrl") return;
  $("#view").innerHTML = head("设备操控开关与动态 2FA 授权码") +
    `<div class="card">
      <label class="master" style="margin-bottom:10px"><input type="checkbox" id="dc-on" ${rc.remote_control ? "checked" : ""} onchange="apiPost('/api/reply-config',{remote_control:this.checked},'已保存')" /> <b>启用设备操控（仅限主人私聊触发）</b></label>
      <div class="k">当前动态授权码：<b class="mono" style="font-size:18px">${esc(code.code || "未启用或无需授权码")}</b></div>
    </div>`;
}

async function vMcp() {
  const r = await api("/api/mcp/meta", { json: {} }).catch(() => ({ servers: [] }));
  if (TAB !== "mcp") return;
  const rows = (r.servers || []).map((s) => `<div class="card">
    <div class="row" style="justify-content:space-between">
      <div><b>${esc(s.name)}</b> <span class="badge ${s.enabled ? "ok" : ""}">${s.enabled ? "已启用" : "未启用"}</span></div>
      <button class="act ghost mini" onclick="apiPost('/api/mcp/toggle',{name:'${esc(s.name)}',enabled:${!s.enabled}},'已更新').then(vMcp)">${s.enabled ? "停用" : "启用"}</button>
    </div>
  </div>`).join("");
  $("#view").innerHTML = head("管理外部 MCP 服务连接") + (rows || '<div class="card k">未发现已配置的 MCP 服务</div>');
}

async function vZcode() {
  const r = await api("/api/app-config");
  if (TAB !== "zcode") return;
  const c = r.config || r || {};
  $("#view").innerHTML = head("与 Google Antigravity / Codex / Claude Code 的任务协同配置") +
    `<div class="card">
      <div class="k">在主人私聊发送 <code class="mono">转交 Codex &lt;工作区&gt;：&lt;任务内容&gt;</code> 即可创建协同任务，并在「实例与容器」页审批执行。</div>
      <div class="row" style="margin-top:10px">
        <label class="k"><input type="checkbox" id="zc-on" ${c.zcode_enabled ? "checked" : ""} onchange="apiPost('/api/app-config',{zcode_enabled:this.checked},'已更新')" /> 启用任务联动桥</label>
      </div>
    </div>`;
}

// ---- 插件市场与 iframe 沙箱桥（100% 兼容 market/*/page.js 与 scripts/plugins/*/page.js） ----
const _SB_BRIDGE = [
  "(function(){",
  "var _CH=__CH__,_NM=__NAME__,_FN=__FN__,_sq=0,_pd={},_pc={},_done=false;",
  "function _post(m){try{parent.postMessage(m,'*')}catch(e){}}",
  "window.api=function(p,o){return new Promise(function(res,rej){var id=++_sq;_pd[id]={res:res,rej:rej};_post({__sb:'api',ch:_CH,id:id,path:p,opts:o||{}})})};",
  "window.esc=function(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;').replace(/\\x27/g,'&#39;')};",
  "window.head=function(sub){return '<h2>插件</h2>'+(sub?'<div class=\"sub\">'+sub+'</div>':'')};",
  "window.toast=function(m,ok){_post({__sb:'toast',ch:_CH,msg:m,ok:ok!==false})};",
  "window.dlgConfirm=function(o){return new Promise(function(res){var id=++_sq;_pc[id]=res;_post({__sb:'confirm',ch:_CH,id:id,opts:o||{}})})};",
  "window.plPage=function(n){_post({__sb:'plPage',ch:_CH,target:String(n||'')})};",
  "window.addEventListener('message',function(ev){if(ev.source!==parent)return;var d=ev.data;if(!d||typeof d!=='object'||d.ch!==_CH)return;",
  "if(d.__sb==='api_resp'&&_pd[d.id]){var q=_pd[d.id];delete _pd[d.id];if(d.err)q.rej(new Error(String(d.err)));else q.res(d.res)}",
  "else if(d.__sb==='confirm_resp'&&_pc[d.id]){var f=_pc[d.id];delete _pc[d.id];f(d.v)}",
  "else if(d.__sb==='init'&&!_done){_done=true;_boot(d)}});",
  "function _boot(d){var fn=window[_FN],args=d.args||[],el=document.getElementById('plpage');",
  "try{if(typeof fn!=='function'){if(el)el.innerHTML='<div class=\"card\">缺少 '+_FN+'()</div>';return}",
  "var r=fn.apply(null,args);Promise.resolve(r).then(function(h){if(el&&typeof h==='string')el.innerHTML=h;",
  "var init=window[_FN+'Init'];if(typeof init==='function')init.apply(null,args);_post({__sb:'height',ch:_CH,h:document.body.scrollHeight})})}",
  "catch(e){if(el)el.innerHTML='<div class=\"card\">插件页异常: '+window.esc(String(e))+'</div>'}}",
  "_post({__sb:'ready',ch:_CH});",
  "})();",
].join("\n");

function _sbEmbed(s, tag) {
  return String(s || "").replace(new RegExp("</" + tag, "gi"), "<\\/" + tag);
}

async function _getStyleText() {
  if (window.__STYLE_TEXT__ !== undefined) return window.__STYLE_TEXT__;
  try {
    const r = await fetch((window.__BASE__ || "") + "/style.css");
    window.__STYLE_TEXT__ = await r.text();
  } catch { window.__STYLE_TEXT__ = ""; }
  return window.__STYLE_TEXT__;
}

window.addEventListener("message", async (ev) => {
  const d = ev.data;
  if (!d || typeof d !== "object" || !d.__sb || !window.__SB_FRAMES) return;
  const f = window.__SB_FRAMES[d.ch];
  if (!f || ev.source !== f.win) return;
  if (d.__sb === "ready") {
    f.win.postMessage({ __sb: "init", ch: d.ch, args: f.args }, "*");
  } else if (d.__sb === "height" && f.el) {
    f.el.style.height = Math.max(240, (d.h || 400) + 24) + "px";
  } else if (d.__sb === "toast") {
    toast(d.msg, d.ok);
  } else if (d.__sb === "plPage") {
    plPage(d.target);
  } else if (d.__sb === "confirm") {
    const v = await dlgConfirm(d.opts);
    f.win.postMessage({ __sb: "confirm_resp", ch: d.ch, id: d.id, v }, "*");
  } else if (d.__sb === "api") {
    try {
      const res = await api(d.path, d.opts || {});
      f.win.postMessage({ __sb: "api_resp", ch: d.ch, id: d.id, res }, "*");
    } catch (e) {
      f.win.postMessage({ __sb: "api_resp", ch: d.ch, id: d.id, err: String(e) }, "*");
    }
  }
});

async function vPlugins() {
  const [r, mk] = await Promise.all([api("/api/plugins"), api("/api/plugins/market").catch(() => ({ plugins: [] }))]);
  if (TAB !== "plugins") return;
  const installed = r.plugins || [];
  const market = mk.plugins || [];
  const instMap = Object.fromEntries(installed.map((p) => [p.name, p]));

  let html = head("管理已安装插件与内置插件市场") +
    `<div class="row" style="margin-bottom:12px">
      <button class="act ${_plTab === "installed" ? "" : "ghost"}" onclick="_plTab='installed';vPlugins()">已安装 (${installed.length})</button>
      <button class="act ${_plTab === "market" ? "" : "ghost"}" onclick="_plTab='market';vPlugins()">插件市场 (${market.length})</button>
    </div>`;

  if (_plTab === "installed") {
    html += installed.map((p) => `<div class="card">
      <div class="row" style="justify-content:space-between">
        <div><b>${esc(p.title || p.name)}</b> <span class="badge">v${esc(p.version || "1.0")}</span> <span class="k">${esc(p.desc || "")}</span></div>
        <div class="row">
          <label class="k"><input type="checkbox" ${p.enabled ? "checked" : ""} onchange="apiPost('/api/plugins/toggle',{name:'${esc(p.name)}',enabled:this.checked},'已更新').then(vPlugins)" /> 启用</label>
          ${p.enabled && p.page ? `<button class="act mini" onclick="plPage('${esc(p.name)}')">打开页面</button>` : ""}
          <button class="act ghost danger mini" onclick="apiPost('/api/plugins/uninstall',{name:'${esc(p.name)}'},'已卸载').then(vPlugins)">卸载</button>
        </div>
      </div>
    </div>`).join("") || '<div class="card k">暂无已安装插件</div>';
  } else {
    html += market.map((m) => {
      const ins = instMap[m.name];
      return `<div class="card">
        <div class="row" style="justify-content:space-between">
          <div><b>${esc(m.title || m.name)}</b> <span class="badge">v${esc(m.version || "")}</span> <span class="k">${esc(m.desc || "")}</span></div>
          <button class="act mini" onclick="runTask('安装插件 ${esc(m.title || m.name)}','/api/plugins/market-install',{name:'${esc(m.name)}'}).then(vPlugins)">${ins ? "重新安装" : "安装"}</button>
        </div>
      </div>`;
    }).join("") || '<div class="card k">市场目录为空</div>';
  }
  $("#view").innerHTML = html;
}

async function plPage(name) {
  const r = await api("/api/plugins");
  const p = (r.plugins || []).find((x) => x.name === name);
  if (!p || !p.enabled || !p.page) return toast("插件未启用或无独立页面", false);
  const pj = await api("/api/plugins/pagejs?name=" + encodeURIComponent(name)).catch(() => ({ ok: false }));
  const data = p.page.data ? await api(p.page.data).catch(() => ({})) : {};
  const css = await _getStyleText();
  const ch = "ch_" + Math.random().toString(36).slice(2);
  const bridge = _SB_BRIDGE.replace("__CH__", JSON.stringify(ch)).replace("__NAME__", JSON.stringify(p.name)).replace("__FN__", JSON.stringify(p.page.js || ""));
  const srcdoc = `<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">` +
    `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: https:; connect-src 'none';">` +
    `<style>${_sbEmbed(css, "style")}</style></head><body><div id="view"><div id="plpage"></div></div>` +
    `<scr` + `ipt>${bridge}</scr` + `ipt><scr` + `ipt>${_sbEmbed(pj.js || "", "script")}</scr` + `ipt></body></html>`;

  $("#view").innerHTML = `<div class="row" style="margin-bottom:10px"><button class="act ghost mini" onclick="vPlugins()">← 返回插件列表</button><b>${esc(p.title || p.name)}</b></div>` +
    `<iframe id="pl-sb" sandbox="allow-scripts" style="width:100%;min-height:420px;border:0;background:transparent"></iframe>`;
  const fr = $("#pl-sb");
  window.__SB_FRAMES = window.__SB_FRAMES || {};
  window.__SB_FRAMES[ch] = { el: fr, win: fr.contentWindow, args: [data, p] };
  fr.srcdoc = srcdoc;
  fr.onload = () => { if (window.__SB_FRAMES[ch]) window.__SB_FRAMES[ch].win = fr.contentWindow; };
}

/* ---- 实例与容器 (Platform) ---- */
async function vPlatform() {
  const [instance, runtime, queue] = await Promise.all([
    api("/api/v1/platform/instance"),
    api("/api/v1/platform/runtime"),
    api("/api/v1/platform/tasks"),
  ]);
  if (TAB !== "platform") return;
  const protocolLabel = snowlumaStatusLabel(instance.protocol);
  const serviceStatus = instance.desired_running === false
    ? (instance.ok ? "机器人已停止，管理台运行中" : "正在停止机器人")
    : (instance.ok ? (protocolLabel ? `核心服务就绪 · ${protocolLabel}` : "机器人服务就绪") : "等待机器人服务就绪");
  $("#headline").textContent = serviceStatus;

  const rows = Object.entries(instance.components || {}).map(([name, info]) =>
    `<tr><td class="mono">${esc(name)}</td><td><span class="badge ${info.state === "ready" ? "ok" : "warn"}">${esc(info.state)}</span></td></tr>`
  ).join("");

  const tasks = (queue.tasks || []).map((task) => {
    const id = esc(task.id);
    const approve = task.status === "pending_approval" ? `<button class="act mini" data-task="${id}" data-action="approve">批准</button>` : "";
    const cancel = ["pending_approval", "queued", "claimed", "running"].includes(task.status)
      ? `<button class="act ghost mini" data-task="${id}" data-action="cancel">取消</button>` : "";
    return `<details style="margin-bottom:8px;border:1px solid var(--line);border-radius:8px;padding:8px 10px">
      <summary><b>${esc(task.agent)}</b> / <span class="mono">${esc(task.workspace_id)}</span> · <span class="badge">${esc(task.status)}</span></summary>
      <p class="k">提交者 ${esc(task.requester)} · ${esc(task.payload || "")}</p>
      ${task.result ? `<pre class="logbox" style="max-height:140px">${esc(task.result)}</pre>` : ""}
      <div class="row" style="margin-top:6px">${approve} ${cancel}</div>
    </details>`;
  }).join("");

  const rtBtn = runtime.enabled ? `<div class="row" style="margin-top:8px">
    <button class="act mini" onclick="apiPost('/api/v1/platform/runtime',{action:'start'},'已请求启动协议容器').then(vPlatform)">启动协议容器</button>
    <button class="act ghost mini" onclick="apiPost('/api/v1/platform/runtime',{action:'stop'},'已请求停止协议容器').then(vPlatform)">停止协议容器</button>
  </div>` : "";

  $("#view").innerHTML = head("实例组件监督、运行时容器控制与外部 Agent 任务审批") +
    `<div class="card">
      <div class="row" style="justify-content:space-between">
        <div><b>实例 ID：<span class="mono">${esc(instance.instance_id || "default")}</span></b> · <span class="k">${esc(serviceStatus)}</span></div>
        <div class="row">
          <button class="act mini" onclick="apiPost('/api/v1/platform/instance',{action:'start'},'已请求启动').then(vPlatform)">启动实例</button>
          <button class="act ghost danger mini" onclick="apiPost('/api/v1/platform/instance',{action:'stop'},'已请求停止').then(vPlatform)">停止实例</button>
        </div>
      </div>
      <table style="margin-top:10px"><thead><tr><th>组件</th><th>状态</th></tr></thead><tbody>${rows || '<tr><td colspan="2" class="k">暂无监督数据</td></tr>'}</tbody></table>
    </div>
    <div class="card">
      <h3>协议运行时控制器</h3>
      <div class="k">${runtime.enabled ? `状态：${esc(runtime.state || "未知")}` : esc(runtime.error || "未启用运行时控制器（使用 Compose 管理协议容器）")}</div>
      ${rtBtn}
    </div>
    <div class="card">
      <h3>Agent 任务队列</h3>
      <div id="platform-tasks">${tasks || '<div class="k">暂无转交任务</div>'}</div>
    </div>`;

  $$("#platform-tasks button[data-task]").forEach((b) => {
    b.onclick = async () => {
      await apiPost("/api/v1/platform/tasks", { task_id: b.dataset.task, action: b.dataset.action }, "已更新任务");
      vPlatform();
    };
  });
}

/* ---- 协议接入 ---- */
async function vBackend() {
  const [b, sl, appCfg] = await Promise.all([
    api("/api/backends"),
    api("/api/snowluma/status").catch(() => ({})),
    api("/api/app-config").catch(() => ({})),
  ]);
  if (TAB !== "backend") return;
  const cur = b.current || "mock";
  const c = b.config || appCfg.config || appCfg || {};
  const list = b.backends || {};
  const cards = Object.entries(list).map(([id, m]) => `<div class="card" style="${id === cur ? "border-color:var(--accent)" : ""}">
    <div class="row" style="justify-content:space-between">
      <div><b>${esc(m.title || id)}</b> ${id === cur ? '<span class="badge ok">当前使用</span>' : ""}</div>
      <button class="act ${id === cur ? "ghost" : ""} mini" onclick="switchBackend('${esc(id)}')">${id === cur ? "已选中" : "切换到此框架"}</button>
    </div>
    <div class="k" style="margin-top:4px">${esc(m.mechanism || "")}</div>
  </div>`).join("");

  const slCard = cur === "snowluma" ? `<div class="card">
    <h3>VNC + SnowLuma 控制台</h3>
    <div class="k">容器状态：<b>${esc(sl.container_state || "-")}</b> · WS：<span class="mono">${esc(sl.ws_url || "")}</span> · VNC 密码：<code class="mono">${esc(sl.vnc_passwd || "")}</code></div>
    <div class="row" style="margin-top:10px">
      <a class="act mini" style="text-decoration:none" href="${esc(sl.novnc_url || "#")}" target="_blank">打开 noVNC 远程桌面</a>
      <a class="act ghost mini" style="text-decoration:none" href="${esc(sl.webui_url || "#")}" target="_blank">打开 SnowLuma WebUI</a>
      <button class="act ghost mini" onclick="apiPost('/api/snowluma/action',{action:'up'},'容器启动请求已执行').then(vBackend)">拉起容器</button>
      <button class="act ghost danger mini" onclick="apiPost('/api/snowluma/action',{action:'stop'},'容器已停止').then(vBackend)">停止容器</button>
    </div>
    <div class="form-grid" style="margin-top:10px">
      <label class="k">镜像 <input id="sl-img" value="${esc(c.snowluma_image || "motricseven7/snowluma:latest")}" /></label>
      <label class="k">noVNC 端口 <input id="sl-novnc" type="number" value="${esc(c.snowluma_novnc_port || 6081)}" /></label>
      <label class="k">WebUI 端口 <input id="sl-webui" type="number" value="${esc(c.snowluma_webui_port || 5099)}" /></label>
      <label class="k">WS 端口 <input id="sl-ws" type="number" value="${esc(c.snowluma_ws_port || 3001)}" /></label>
    </div>
    <div class="row" style="margin-top:8px">
      <button class="act ghost mini" onclick="apiPost('/api/app-config',{snowluma_image:$('#sl-img').value.trim(),snowluma_novnc_port:parseInt($('#sl-novnc').value)||6081,snowluma_webui_port:parseInt($('#sl-webui').value)||5099,snowluma_ws_port:parseInt($('#sl-ws').value)||3001},'SnowLuma 配置已保存').then(vBackend)">保存 SnowLuma 配置</button>
    </div>
  </div>` : "";

  $("#view").innerHTML = head("选择与配置 QQ 协议后端（Mock 沙盒 / VNC + SnowLuma / 外部 OneBot v11）") +
    cards + slCard +
    `<div class="card">
      <h3>外部 OneBot v11 WebSocket 地址</h3>
      <div class="row">
        <input id="be-ws" value="${esc(c.onebot_ws_url || "")}" placeholder="ws://127.0.0.1:3001" style="flex:1;min-width:220px" />
        <button class="act" onclick="apiPost('/api/app-config',{onebot_ws_url:$('#be-ws').value.trim()},'已保存 WebSocket 地址')">保存地址</button>
      </div>
    </div>`;
}

async function switchBackend(backend) {
  await apiPost("/api/backend-switch", { backend }, `已切换至 ${backend}`);
  vBackend();
}

/* ---- 设置 & 关于 ---- */
async function vSettings() {
  const [app, rep, backups] = await Promise.all([
    api("/api/app-config"),
    api("/api/reply-config").catch(() => ({})),
    api("/api/backups").catch(() => ({ items: [] })),
  ]);
  if (TAB !== "settings") return;
  const c = app.config || app || {};
  $("#view").innerHTML = head("全局运行参数、回复策略与数据备份") +
    `<div class="card">
      <h3>通用设置</h3>
      <div class="row" style="margin-bottom:10px">
        <label class="k">主人 QQ <input id="st-owner" value="${esc(c.owner_qq || "")}" placeholder="例：10001" /></label>
        <label class="k">闲聊长度上限 <input id="st-maxlen" type="number" value="${esc(rep.chat_max_len ?? 80)}" style="width:90px" /></label>
        <button class="act" onclick="saveSettings()">保存设置</button>
      </div>
      <div class="row">
        <label class="k"><input type="checkbox" id="st-ws" ${rep.web_search_enabled ? "checked" : ""} /> 启用联网搜索</label>
        <label class="k"><input type="checkbox" id="st-vis" ${rep.vision_enabled ? "checked" : ""} /> 启用图片理解</label>
        <label class="k"><input type="checkbox" id="st-guard" ${rep.abuse_guard_enabled !== false ? "checked" : ""} /> 人设防篡改保护</label>
      </div>
    </div>
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div><h3>配置与数据备份</h3><div class="k">现有备份：${(backups.items || []).length} 份</div></div>
        <div class="row">
          <button class="act mini" onclick="apiPost('/api/backup-now',{},'备份已创建').then(vSettings)">立即备份</button>
          <button class="act ghost mini" onclick="apiPost('/api/cache/clean',{keys:['material','media_tmp','diag']},'缓存已清理')">清理临时缓存</button>
        </div>
      </div>
    </div>`;
}

async function saveSettings() {
  await Promise.all([
    apiPost("/api/app-config", { owner_qq: $("#st-owner").value.trim() }),
    apiPost("/api/reply-config", {
      chat_max_len: parseInt($("#st-maxlen").value, 10) || 80,
      web_search_enabled: $("#st-ws").checked,
      vision_enabled: $("#st-vis").checked,
      abuse_guard_enabled: $("#st-guard").checked,
    }),
  ]);
  toast("设置已保存");
}

async function vAbout() {
  const info = await api("/api/app-info");
  if (TAB !== "about") return;
  $("#view").innerHTML = head("版本与运行环境信息") +
    `<div class="card">
      <div><b>Web QQBot</b> <span class="badge ok">v${esc(info.version || "-")}</span></div>
      <div class="k" style="margin-top:8px">数据目录：<span class="mono">${esc(info.data_dir || "-")}</span></div>
      <div class="k">Python：<span class="mono">${esc(info.python || "-")}</span> · 平台：<span class="mono">${esc(info.platform || "-")}</span></div>
    </div>`;
}

/* ---- 路由与初始化 ---- */
const VIEWS = {
  status: vStatus,
  sandbox: vSandbox,
  runlog: vRunlog,
  models: vModels,
  persona: vPersonas,
  groups: vGroups,
  gadmin: vGroupAdmin,
  private: vPrivate,
  memory: vMemory,
  stickers: vStickers,
  voice: vVoice,
  plugins: vPlugins,
  mcp: vMcp,
  zcode: vZcode,
  devctrl: vDevCtrl,
  platform: vPlatform,
  backend: vBackend,
  settings: vSettings,
  about: vAbout,
};

async function load() {
  clearInterval(_sbxTimer);
  _sbxTimer = null;
  const fn = VIEWS[TAB] || vStatus;
  $("#view").innerHTML = head() + `<div class="card k">加载中…</div>`;
  try {
    await fn();
  } catch (e) {
    $("#view").innerHTML = `<div class="card">加载失败：${esc(e)}</div>`;
  }
}

$$("#nav button[data-t]").forEach((btn) => {
  btn.onclick = () => {
    TAB = btn.dataset.t;
    $$("#nav button").forEach((b) => b.classList.toggle("on", b === btn));
    $("#nav").classList.remove("open");
    load();
  };
});

(function init() {
  applyTheme(localStorage.getItem("qqbot_theme") || "auto");
  if (window.QQBOT_PLATFORM_MODE) {
    const tr = $(".topbar-r");
    if (tr) {
      const btn = document.createElement("button");
      btn.className = "act ghost danger mini";
      btn.type = "button";
      btn.textContent = "退出登录";
      btn.onclick = platformLogout;
      tr.appendChild(btn);
    }
  }
  const q = new URLSearchParams(location.search);
  const initTab = q.get("tab");
  if (initTab && VIEWS[initTab]) {
    TAB = initTab;
    $$("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.t === TAB));
  }
  load();
  setInterval(() => { if (TAB === "status") load(); }, 10000);
})();
