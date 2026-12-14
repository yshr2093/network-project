// 스마트 캠퍼스 대시보드 — 같은 origin 의 REST + SSE 만 쓴다 (브라우저는 브로커에 붙지 않는다)
"use strict";

const API = "/api/v1";
const KIND_LABEL = { env: "온습도", co2: "CO2", occupancy: "재실", door: "출입문", power: "전력", imu: "IMU", vent: "환기장치" };
const HISTORY = 60;                 // 스파크라인 점 개수

const S = {
  token: sessionStorage.getItem("token"),
  role: sessionStorage.getItem("role"),
  devices: new Map(),               // device_id → {info, data, ts, recv, hist: []}
  alerts: [],
  alertingDevices: new Map(),       // device_id → 마지막 경보 시각 (카드 강조용)
  es: null,
  msgCount: 0,
  dirty: new Set(),
  roomsDirty: true,
  room: sessionStorage.getItem("room") || "",   // 보고 있는 방 ("" = 전체)
};

const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (ms) => ms ? new Date(ms).toLocaleTimeString("ko-KR", { hour12: false }) : "-";
function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), 4000);
}

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (S.token) headers.Authorization = `Bearer ${S.token}`;
  const r = await fetch(API + path, { ...opts, headers });
  if (r.status === 401 && path !== "/auth/login") { logout(); throw new Error("로그인이 만료되었습니다"); }
  const body = await r.json().catch(() => null);
  if (!r.ok) { const e = new Error((body && body.detail) || r.statusText); e.status = r.status; throw e; }
  return body;
}

// ───────────── 로그인 ─────────────
$("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = new FormData(ev.target);
  $("login-error").hidden = true;
  try {
    const r = await api("/auth/login", { method: "POST", body: JSON.stringify({ username: f.get("username"), password: f.get("password") }) });
    S.token = r.access_token; S.role = r.role;
    sessionStorage.setItem("token", S.token); sessionStorage.setItem("role", S.role);
    start();
  } catch (e) {
    $("login-error").textContent = e.status === 401 ? "아이디 또는 비밀번호가 틀렸습니다" : e.message;
    $("login-error").hidden = false;
  }
});
$("logout").addEventListener("click", logout);
function logout() {
  sessionStorage.clear(); S.token = null;
  if (S.es) S.es.close();
  location.reload();
}

// ───────────── 시작 ─────────────
async function start() {
  $("login-view").hidden = true; $("main-view").hidden = false;
  $("role").textContent = S.role;
  const info = await api("/info");
  $("prefix").textContent = "prefix " + (info.prefixes.join(", ") || "(수신 대기)");
  $("student").textContent = "학번 " + (info.student_id || "-");
  const latest = await api("/latest");
  for (const d of latest) upsert(d, d.data, d.ts, d.last_seen);
  const al = await api("/alerts");
  S.alerts = al.items.slice(-200);
  renderAlerts();
  await loadHistory();
  connectSSE();
  setInterval(refreshDevices, 5000);
  setInterval(() => { $("rate").textContent = `${S.msgCount} msg/s`; S.msgCount = 0; $("clock").textContent = new Date().toLocaleTimeString("ko-KR", { hour12: false }); }, 1000);
  requestAnimationFrame(frame);
}

async function loadHistory() {
  const since = Date.now() - 5 * 60 * 1000;
  await Promise.all([...S.devices.values()].filter((d) => !["imu", "door"].includes(d.info.type)).map(async (d) => {
    try {
      const r = await api(`/readings?device_id=${encodeURIComponent(d.info.device_id)}&from=${since}&limit=10000`);
      d.hist = r.items.slice(-HISTORY).map((i) => primary(d.info.type, i.data)).filter((v) => v != null);
      S.dirty.add(d.info.device_id);
    } catch (_) { /* 기록이 없어도 화면은 뜬다 */ }
  }));
}

async function refreshDevices() {
  try {
    const list = await api("/devices");
    for (const d of list) upsert(d);
  } catch (_) { /* 다음 주기에 다시 */ }
}

function upsert(info, data, ts, recv) {
  let d = S.devices.get(info.device_id);
  if (!d) { d = { info: {}, data: null, ts: null, recv: null, hist: [] }; S.devices.set(info.device_id, d); S.roomsDirty = true; }
  if (d.info.room !== info.room) S.roomsDirty = true;
  Object.assign(d.info, { device_id: info.device_id, type: info.type, room: info.room });
  if (info.status) d.info.status = info.status;
  if (info.last_seen !== undefined) d.info.last_seen = info.last_seen;
  if (data) { d.data = data; d.ts = ts; d.recv = recv; }
  S.dirty.add(info.device_id);
  return d;
}

// ───────────── SSE (?token= 로 인증) ─────────────
function connectSSE() {
  const es = new EventSource(`${API}/events?token=${encodeURIComponent(S.token)}`);
  S.es = es;
  es.onopen = () => $("sse-state").classList.add("on");
  es.onerror = () => { $("sse-state").classList.remove("on"); };
  es.addEventListener("hello", (e) => {
    const h = JSON.parse(e.data);
    if (h.prefixes && h.prefixes.length) $("prefix").textContent = "prefix " + h.prefixes.join(", ");
  });
  es.addEventListener("reading", (e) => {
    const m = JSON.parse(e.data);
    S.msgCount++;
    const d = upsert({ device_id: m.device_id, type: m.type, room: m.room, last_seen: m.received_at }, m.data, m.ts, m.received_at);
    if (d.info.status !== "offline") d.info.status = "online";
    const v = primary(m.type, m.data);
    if (v != null) { d.hist.push(v); if (d.hist.length > HISTORY) d.hist.shift(); }
  });
  es.addEventListener("status", (e) => {
    const m = JSON.parse(e.data);
    const d = S.devices.get(m.device_id);
    if (d) { d.info.status = m.status; S.dirty.add(m.device_id); } else refreshDevices();
  });
  es.addEventListener("alert", (e) => {
    const a = JSON.parse(e.data);
    S.alerts.push(a); if (S.alerts.length > 200) S.alerts.shift();
    S.alertingDevices.set(a.device_id, Date.now());
    S.dirty.add(a.device_id);
    renderAlerts(a.alert_id);
    toast(`경보 ${a.type} · ${a.device_id} (${a.room}) · ${a.message}`);
  });
}

// ───────────── 값 표시 ─────────────
function primary(type, data) {
  if (!data) return null;
  switch (type) {
    case "env": return data.temperature;
    case "co2": return data.co2;
    case "occupancy": return data.count;
    case "power": return data.power;
    case "imu": return data.peak_g ?? null;
    case "vent": return data.power;
    default: return null;
  }
}
function valueText(type, data) {
  if (!data) return "–";
  switch (type) {
    case "env": return `${data.temperature}°C · ${data.humidity}%`;
    case "co2": return `${data.co2} ppm`;
    case "occupancy": return `${data.count} / ${data.capacity}명`;
    case "door": return data.state === "open" ? "열림" : "닫힘";
    case "power": return `${data.power} W`;
    case "imu": return data.peak_g != null ? `최대 ${data.peak_g} g` : `${(data.samples || []).length} 샘플`;
    case "vent": return data.state === "on" ? `켜짐 · ${data.power} W` : "꺼짐";
    default: return JSON.stringify(data);
  }
}

// ───────────── 렌더링 (requestAnimationFrame 으로 모아서 → 메시지가 몰려도 화면이 버틴다) ─────────────
function frame() {
  if (S.roomsDirty) { renderRooms(); S.roomsDirty = false; S.dirty = new Set(S.devices.keys()); }
  for (const id of S.dirty) renderDevice(id);
  if (S.dirty.size) renderSummary();
  S.dirty.clear();
  requestAnimationFrame(frame);
}

function renderRooms() {
  const byRoom = new Map();
  for (const d of S.devices.values()) {
    if (!byRoom.has(d.info.room)) byRoom.set(d.info.room, []);
    byRoom.get(d.info.room).push(d);
  }
  const root = $("rooms");
  root.innerHTML = "";
  for (const room of [...byRoom.keys()].sort()) {
    const sec = document.createElement("div");
    sec.className = "card room";
    sec.dataset.room = room;
    sec.innerHTML = `<h3><span>방 ${esc(room)}</span><span class="muted">${byRoom.get(room).length}대</span></h3><div class="devices"></div>`;
    const grid = sec.querySelector(".devices");
    for (const d of byRoom.get(room).sort((a, b) => a.info.device_id.localeCompare(b.info.device_id))) {
      const el = document.createElement("div");
      el.className = "dev"; el.id = "dev-" + d.info.device_id;
      el.innerHTML = `<div class="head"><span><span class="id">${esc(d.info.device_id)}</span> <span class="kind">${esc(KIND_LABEL[d.info.type] || d.info.type)}</span></span><span class="badge"></span></div>
        <div class="val"></div><div class="sub"></div><canvas width="230" height="34"></canvas>`;
      if (d.info.type === "vent") el.appendChild(ventControls(d.info.device_id));
      grid.appendChild(el);
    }
    root.appendChild(sec);
  }
  showRoom(S.room);
}

// ───────────── 방 탭: 전체 / 방 하나만 보기. 탭마다 방의 기기 상태를 같이 보여 준다 ─────────────
function rooms() {
  return [...new Set([...S.devices.values()].map((d) => d.info.room))].sort();
}
function showRoom(room) {
  if (room && S.devices.size && !rooms().includes(room)) room = "";   // 방 이름은 실행마다 바뀔 수 있다
  S.room = room; sessionStorage.setItem("room", room);
  for (const sec of $("rooms").children) sec.hidden = !!room && sec.dataset.room !== room;
  renderTabs();
}
function renderTabs() {
  const tabs = $("room-tabs");
  const count = (room) => {
    const c = { n: 0, bad: 0 };
    for (const d of S.devices.values()) {
      if (room && d.info.room !== room) continue;
      c.n++; if ((d.info.status || "online") !== "online") c.bad++;
    }
    return c;
  };
  const list = ["", ...rooms()].map((room) => [room, count(room)]);
  // 숫자가 바뀔 때만 다시 그린다 (매 프레임 버튼을 갈아 끼우면 누르는 도중 클릭이 사라진다)
  const sig = S.room + "|" + list.map(([r, c]) => `${r}:${c.n}:${c.bad}`).join(",");
  if (tabs.dataset.sig === sig) return;
  tabs.dataset.sig = sig;
  tabs.innerHTML = "";
  for (const [room, c] of list) {
    const b = document.createElement("button");
    b.className = "tab" + (room === S.room ? " active" : "");
    b.setAttribute("role", "tab"); b.setAttribute("aria-selected", room === S.room);
    b.innerHTML = `${room ? "방 " + esc(room) : "전체"} <span class="cnt${c.bad ? " bad" : ""}">${c.n - c.bad}/${c.n}</span>`;
    b.title = c.bad ? `online 아님 ${c.bad}대` : "모두 online";
    b.addEventListener("click", () => showRoom(room));
    tabs.appendChild(b);
  }
}

function ventControls(id) {
  const box = document.createElement("div");
  box.className = "ctrl";
  if (S.role !== "manager") {
    box.innerHTML = `<span class="muted">조회 전용 (viewer) — 제어는 manager 만</span>`;
    return box;
  }
  for (const action of ["on", "off"]) {
    const b = document.createElement("button");
    b.textContent = action === "on" ? "켜기" : "끄기";
    if (action === "off") b.className = "off-btn";
    b.addEventListener("click", () => sendCommand(id, action, box));
    box.appendChild(b);
  }
  return box;
}

async function sendCommand(id, action, box) {
  const key = crypto.randomUUID();        // 버튼 한 번 = 키 하나. 재시도는 같은 키로 → 서버가 명령을 두 번 보내지 않는다
  box.querySelectorAll("button").forEach((b) => (b.disabled = true));
  const t0 = performance.now();
  try {
    const r = await api(`/devices/${encodeURIComponent(id)}/commands`, { method: "POST", headers: { "Idempotency-Key": key }, body: JSON.stringify({ action }) });
    logCmd(`${fmtTime(Date.now())} ${id} ${action} → ${r.result} (state ${r.state}, ${((performance.now() - t0) / 1000).toFixed(1)}초)`);
  } catch (e) {
    logCmd(`${fmtTime(Date.now())} ${id} ${action} → 오류 ${e.status || ""} ${e.message}`);
  } finally {
    box.querySelectorAll("button").forEach((b) => (b.disabled = false));
  }
}
function logCmd(text) {
  const ul = $("cmd-log");
  if (ul.firstElementChild && ul.firstElementChild.classList.contains("muted")) ul.innerHTML = "";
  const li = document.createElement("li"); li.textContent = text; ul.prepend(li);
}

function renderDevice(id) {
  const d = S.devices.get(id);
  const el = document.getElementById("dev-" + id);
  if (!d || !el) return;
  const st = d.info.status || "online";
  el.className = `dev ${st}` + (Date.now() - (S.alertingDevices.get(id) || 0) < 60000 ? " alerting" : "");
  const badge = el.querySelector(".badge");
  badge.className = "badge " + st; badge.textContent = st;
  el.querySelector(".val").textContent = valueText(d.info.type, d.data);
  el.querySelector(".sub").textContent = `마지막 수신 ${fmtTime(d.info.last_seen)}`;
  drawSpark(el.querySelector("canvas"), d.hist);
}

function drawSpark(cv, hist) {
  const ctx = cv.getContext("2d");
  ctx.clearRect(0, 0, cv.width, cv.height);
  if (!hist || hist.length < 2) return;
  const lo = Math.min(...hist), hi = Math.max(...hist), span = hi - lo || 1;
  ctx.strokeStyle = "#2b6cb0"; ctx.lineWidth = 1.5; ctx.beginPath();
  hist.forEach((v, i) => {
    const x = (i / (HISTORY - 1)) * (cv.width - 2) + 1;
    const y = cv.height - 3 - ((v - lo) / span) * (cv.height - 6);
    i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  });
  ctx.stroke();
}

function renderSummary() {
  const c = { online: 0, stale: 0, offline: 0 };
  for (const d of S.devices.values()) c[d.info.status || "online"]++;
  $("summary").innerHTML =
    `<div class="pill"><b>${S.devices.size}</b>기기</div>` +
    `<div class="pill"><b style="color:var(--ok)">${c.online}</b>online</div>` +
    `<div class="pill"><b style="color:var(--stale)">${c.stale}</b>stale</div>` +
    `<div class="pill"><b style="color:var(--off)">${c.offline}</b>offline</div>` +
    `<div class="pill"><b style="color:var(--alert)">${S.alerts.length}</b>경보</div>`;
  renderTabs();
}

function renderAlerts(newId) {
  const ul = $("alerts");
  $("alert-count").textContent = `(${S.alerts.length})`;
  ul.innerHTML = "";
  for (const a of [...S.alerts].reverse().slice(0, 100)) {
    const li = document.createElement("li");
    if (a.alert_id === newId) li.className = "new";
    li.innerHTML = `<div><span class="t">${esc(a.type)}</span> · ${esc(a.device_id)} <span class="muted">(${esc(a.room)})</span></div>
      <div class="muted">시작 ${fmtTime(a.started_at)} · 생성 ${fmtTime(a.created_at)} · ${esc(a.alert_id)}</div><div>${esc(a.message)}</div>`;
    ul.appendChild(li);
  }
  if (!S.alerts.length) ul.innerHTML = `<li class="muted">경보 없음</li>`;
}

if (S.token) start().catch(() => logout());
