/* Dispatch board web UI. Plain JavaScript, no build step.
 *
 * Live updates: every view is loaded from one server-side snapshot that also returns the event
 * cursor of that snapshot (/api/board, /api/tasks/{id}, /api/metrics). The first cursor starts
 * the stream (/events/stream?after=<cursor>, including 0), so no event between "loaded" and
 * "subscribed" can be missed. The stream is read with fetch() and an Authorization header: the
 * token never appears in a URL, and it is kept in sessionStorage (this tab) only.
 *
 * Every load belongs to one view ticket (route + sequence number, with an AbortController): a
 * response that arrives after the user navigated or a newer refresh started is dropped. A failed
 * refresh keeps the last good view and shows a banner; the next successful one clears it.
 */
"use strict";

const STATUSES = ["queued", "running", "blocked", "done", "failed"];
const COLUMN_LIMIT = 40;
const MAX_COLUMN_LIMIT = 200; // the API's maximum page per column
const MAX_QUERY = 200; // the API's maximum search length
const MAX_FLASH = 200;
const EVENTS_PAGE = 100;
const RETRY_AFTER_ERROR = 3000;
const MAX_DIFF_LINES = 2000;
const MAX_DIFF_CELLS = 250000; // LCS table size; above this the UI shows a side-by-side view
const REFRESH_INTERVAL = { board: 400, task: 400, agents: 3000 };
const EVENT_TYPES = ["created", "revised", "claimed", "renewed", "progress", "status", "note",
  "artifact", "released", "lease_expired", "claim_rejected", "fence_rejected", "force_takeover",
  "acknowledged", "revoked", "reviewed"];

const I18N = {
  en: {
    brand: "Dispatch board",
    "nav.board": "Board", "nav.agents": "Agents", "nav.api": "API",
    "live.connecting": "connecting", "live.on": "live", "live.off": "offline",
    "token.button": "Token", "token.title": "API token",
    "token.help": "Paste a token. It is kept for this browser tab only.",
    "token.save": "Save", "token.clear": "Clear",
    "board.title": "Board", "board.search": "Search titles…", "board.hideSim": "hide simulator tasks",
    "board.more": "+{n} more", "board.showMore": "show {n} more", "board.narrow": "narrow it down with search",
    "board.empty": "No tasks",
    "board.summary": "{tasks} tasks · {events} events · expiry policy: {policy}",
    "agents.summary": "{tasks} tasks · last event #{id}",
    "status.queued": "queued", "status.running": "running", "status.blocked": "blocked",
    "status.done": "done", "status.failed": "failed",
    "lease.left": "{s}s left", "lease.expired": "lease expired", "lease.none": "no lease",
    "task.back": "← Board", "task.status": "Status", "task.generation": "Generation",
    "task.holder": "Lease holder", "task.expires": "Lease expires", "task.progress": "Progress",
    "task.created": "Created", "task.updated": "Updated", "task.labels": "Labels",
    "task.priority": "Priority", "task.brief": "Brief", "task.revision": "revision {n}",
    "task.revisions": "Brief revisions", "task.compare": "Compare", "task.with": "with",
    "task.single": "Only one revision so far.", "task.timeline": "Event timeline",
    "task.events": "{n} events", "task.genHolder": "Holder of newest generation",
    "task.bound": "Grant bound to", "task.needsAck": "holder must acknowledge the new brief",
    "task.acceptance": "Acceptance", "task.shown": "newest {n} of {total}",
    "task.completion": "Completion", "task.verdict": "Verdict", "task.verified": "verified",
    "task.unverified": "not verified", "task.older": "Load older events",
    "task.revShown": "newest {n} of {total} revisions", "task.allRevisions": "Load all revisions",
    "task.diffTooBig": "The revisions are too large to diff here; shown side by side.",
    "task.attribution": "Attribution",
    "badge.verified": "verified", "badge.override": "override", "badge.evidence": "evidence only",
    "badge.legacy": "legacy", "badge.accepted": "accepted", "badge.rejected": "rejected",
    "badge.pending": "pending",
    "acc.not_done": "not done", "acc.unreviewed": "unreviewed", "acc.pending": "pending review",
    "acc.accepted": "accepted", "acc.rejected": "rejected",
    "method.review": "manager review", "method.trusted_check": "trusted check",
    "method.evidence_check": "evidence check", "method.manager_override": "manager override",
    "attr.recorded": "recorded", "attr.legacy": "legacy (before completion records; unverifiable)",
    "evidence.label": "evidence {v}",
    "policy.requeue": "requeue", "policy.block": "block",
    "agents.title": "Agents", "agents.subtitle": "Computed from the event log only",
    "agents.operational": "Operational metrics (as reported by the workers)",
    "agents.verified": "Verified quality (manager reviews and trusted checks)",
    "agents.noReviews": "No reviews recorded yet: nothing here has been independently verified.",
    "agents.agent": "Agent", "agents.claimed": "Claimed", "agents.completed": "Completed",
    "agents.completion": "Completion", "agents.firstPass": "First pass", "agents.rework": "Rework",
    "agents.blocked": "Blocked", "agents.median": "Median min→done", "agents.p90": "P90 min→done",
    "agents.conflicts": "Claim conflicts", "agents.fenced": "Fenced writes",
    "agents.expiries": "Lease expiries", "agents.done": "Done", "agents.reviewed": "Reviewed",
    "agents.accepted": "Accepted", "agents.rejected": "Rejected at review",
    "agents.acceptedRate": "Accepted rate", "agents.rejectedRate": "Rejected rate",
    "agents.reworkAfter": "Rework after acceptance",
    "agents.evidence": "Evidence-presence checks (not verification)",
    "agents.evidenceChecked": "Checked", "agents.evidencePassed": "Passed", "agents.evidenceRate": "Pass rate",
    "agents.reaper": "Reaper: {passes} passes, {failures} failures, {failing} tasks failing now",
    "chart.rates": "Completion and first-pass rate", "chart.time": "Minutes from creation to done",
    "chart.safety": "Safety events", "chart.events": "Event totals",
    "chart.verified": "Accepted rate at review",
    "error.auth": "This board needs a token. Use the Token button.",
    "error.load": "Could not load data",
    "error.stale": "Could not refresh ({msg}); showing the last loaded data. Retrying…",
  },
  zh: {
    brand: "任务调度看板",
    "nav.board": "看板", "nav.agents": "智能体", "nav.api": "接口",
    "live.connecting": "连接中", "live.on": "实时", "live.off": "已断开",
    "token.button": "令牌", "token.title": "API 令牌",
    "token.help": "粘贴令牌。令牌只保存在当前浏览器标签页。",
    "token.save": "保存", "token.clear": "清除",
    "board.title": "看板", "board.search": "搜索标题…", "board.hideSim": "隐藏模拟器任务",
    "board.more": "还有 {n} 个", "board.showMore": "再显示 {n} 个", "board.narrow": "请用搜索缩小范围",
    "board.empty": "暂无任务",
    "board.summary": "{tasks} 个任务 · {events} 条事件 · 过期策略：{policy}",
    "agents.summary": "{tasks} 个任务 · 最新事件 #{id}",
    "status.queued": "排队中", "status.running": "进行中", "status.blocked": "受阻",
    "status.done": "已完成", "status.failed": "失败",
    "lease.left": "剩余 {s} 秒", "lease.expired": "租约已过期", "lease.none": "无租约",
    "task.back": "← 返回看板", "task.status": "状态", "task.generation": "代数（栅栏令牌）",
    "task.holder": "租约持有者", "task.expires": "租约到期", "task.progress": "进度",
    "task.created": "创建时间", "task.updated": "更新时间", "task.labels": "标签",
    "task.priority": "优先级", "task.brief": "任务说明", "task.revision": "第 {n} 版",
    "task.revisions": "说明修订历史", "task.compare": "对比", "task.with": "与",
    "task.single": "目前只有一个版本。", "task.timeline": "事件时间线",
    "task.events": "{n} 条事件", "task.genHolder": "最新代数持有者",
    "task.bound": "授权绑定版本", "task.needsAck": "持有者须确认新版说明",
    "task.acceptance": "验收", "task.shown": "最新 {n} 条，共 {total} 条",
    "task.completion": "完成记录", "task.verdict": "验收结论", "task.verified": "已核验",
    "task.unverified": "未核验", "task.older": "加载更早的事件",
    "task.revShown": "最新 {n} 版，共 {total} 版", "task.allRevisions": "加载全部版本",
    "task.diffTooBig": "修订内容过大，无法在此比较，改为并排显示。",
    "task.attribution": "完成归属",
    "badge.verified": "已核验", "badge.override": "人工放行", "badge.evidence": "仅有证据",
    "badge.legacy": "旧版记录", "badge.accepted": "已通过", "badge.rejected": "已驳回",
    "badge.pending": "待评审",
    "acc.not_done": "未完成", "acc.unreviewed": "未评审", "acc.pending": "待评审",
    "acc.accepted": "已通过", "acc.rejected": "已驳回",
    "method.review": "管理者评审", "method.trusted_check": "可信检查",
    "method.evidence_check": "证据检查", "method.manager_override": "人工放行",
    "attr.recorded": "已记录", "attr.legacy": "旧版（早于完成记录，无法核验）",
    "evidence.label": "证据检查：{v}",
    "policy.requeue": "重新排队", "policy.block": "标记受阻",
    "agents.title": "智能体", "agents.subtitle": "完全由事件日志计算",
    "agents.operational": "运行指标（以执行者自报为准）",
    "agents.verified": "核验质量（管理者评审与可信检查）",
    "agents.noReviews": "尚无评审记录：这里的结果都还没有经过独立核验。",
    "agents.agent": "智能体", "agents.claimed": "认领", "agents.completed": "完成",
    "agents.completion": "完成率", "agents.firstPass": "一次通过率", "agents.rework": "返工率",
    "agents.blocked": "受阻率", "agents.median": "完成耗时中位数（分）", "agents.p90": "完成耗时 P90（分）",
    "agents.conflicts": "认领冲突", "agents.fenced": "被栅栏拒绝的写入",
    "agents.expiries": "租约过期", "agents.done": "自报完成", "agents.reviewed": "已评审",
    "agents.accepted": "验收通过", "agents.rejected": "评审驳回",
    "agents.acceptedRate": "通过率", "agents.rejectedRate": "驳回率",
    "agents.reworkAfter": "通过后返工",
    "agents.evidence": "证据存在性检查（不算核验）",
    "agents.evidenceChecked": "已检查", "agents.evidencePassed": "通过", "agents.evidenceRate": "通过率",
    "agents.reaper": "回收器：{passes} 轮，失败 {failures} 次，当前 {failing} 个任务持续失败",
    "chart.rates": "完成率与一次通过率", "chart.time": "从创建到完成的分钟数",
    "chart.safety": "安全相关事件", "chart.events": "事件总数",
    "chart.verified": "评审通过率",
    "error.auth": "此看板需要令牌，请点击“令牌”按钮。",
    "error.load": "数据加载失败",
    "error.stale": "刷新失败（{msg}），仍显示上次加载的数据，正在重试…",
  },
};

/* ---------------------------------------------------------------- pure helpers (tested in node) */

/** Line diff via LCS, or null when the inputs are too large to diff in the browser. */
function diffLines(a, b, limits = { lines: MAX_DIFF_LINES, cells: MAX_DIFF_CELLS }) {
  const x = a.split("\n"), y = b.split("\n");
  const n = x.length, m = y.length;
  if (n > limits.lines || m > limits.lines || (n + 1) * (m + 1) > limits.cells) return null;
  const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--)
    for (let j = m - 1; j >= 0; j--)
      dp[i][j] = x[i] === y[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (x[i] === y[j]) { out.push(["same", x[i]]); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) out.push(["del", x[i++]]);
    else out.push(["add", y[j++]]);
  }
  while (i < n) out.push(["del", x[i++]]);
  while (j < m) out.push(["add", y[j++]]);
  return out;
}

/**
 * Throttle with a maximum refresh interval: after a trigger, `fn` runs within `interval` ms,
 * and at most once per `interval` ms however many triggers arrive (unlike a debounce, a steady
 * stream of events cannot postpone it forever).
 */
function makeThrottle(fn, interval, clock = { now: () => Date.now(), setTimeout: (f, ms) => setTimeout(f, ms) }) {
  let timer = null;
  let last = -Infinity;
  return function trigger() {
    if (timer !== null) return;
    const wait = Math.max(0, last + interval - clock.now());
    timer = clock.setTimeout(() => {
      timer = null;
      last = clock.now();
      fn();
    }, wait);
  };
}

/** Stream URL for a cursor. Never contains a credential; a known cursor 0 is kept. */
function streamUrl(cursor) {
  const params = new URLSearchParams();
  if (cursor !== null && cursor !== undefined) params.set("after", String(cursor));
  const q = params.toString();
  return q ? `/events/stream?${q}` : "/events/stream";
}

/**
 * Incremental text/event-stream parser. Calls onEvent({id, event, data}) per message.
 * Lines end with CRLF, LF or CR; a CR at the end of a chunk is held back until the next chunk
 * shows whether it is half of a CRLF, so a pair split across chunks is one line end, not two.
 */
function makeSseParser(onEvent, onRetry) {
  let buffer = "";
  let pendingCr = false;
  let id = null, event = "message", data = [];
  return function feed(chunk) {
    let text = (pendingCr ? "\r" : "") + chunk;
    pendingCr = text.endsWith("\r");
    if (pendingCr) text = text.slice(0, -1);
    buffer += text.replace(/\r\n?/g, "\n");
    let nl;
    while ((nl = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, nl);
      buffer = buffer.slice(nl + 1);
      if (line === "") {
        if (data.length) onEvent({ id, event, data: data.join("\n") });
        else if (id !== null) onEvent({ id, event: "cursor", data: "" });
        id = null; event = "message"; data = [];
        continue;
      }
      if (line.startsWith(":")) continue;
      const colon = line.indexOf(":");
      const field = colon < 0 ? line : line.slice(0, colon);
      let value = colon < 0 ? "" : line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "id") id = value;
      else if (field === "event") event = value;
      else if (field === "data") data.push(value);
      else if (field === "retry" && onRetry && /^\d+$/.test(value)) onRetry(Number(value));
    }
  };
}

/**
 * View tickets: begin(key) starts a load for a view (aborting the previous one) and returns a
 * ticket; isCurrent(ticket) is false once another load began, so late responses are dropped.
 */
function makeViewGate(makeController = () => new AbortController()) {
  let seq = 0;
  let active = null;
  return {
    begin(key) {
      if (active && active.controller) active.controller.abort();
      seq += 1;
      active = { key, seq, controller: makeController() };
      return { key, seq, signal: active.controller ? active.controller.signal : undefined };
    },
    isCurrent(ticket) {
      return active !== null && ticket.seq === active.seq && ticket.key === active.key;
    },
  };
}

/**
 * Fraction of a lease still left, against a denominator that stays fixed for one lease (owner
 * and deadline) across re-renders, so the bar does not jump back to full on every refresh.
 */
function leaseFraction(totals, key, left, maxEntries = 500) {
  let total = totals.get(key);
  if (total === undefined || left > total) {
    total = Math.max(left, 1);
    if (totals.size >= maxEntries) totals.delete(totals.keys().next().value);
    totals.set(key, total);
  }
  return Math.min(1, Math.max(0, left / total));
}

/**
 * The events of one task, indexed by id, with the id ranges known to be complete. Every page
 * the UI loads is merged in, so a newer "latest" page never drops an event an older one showed
 * (the 201st event shifts the latest page but event 101 stays). A range [lo, hi] means every
 * event of this task with lo <= id <= hi is in the cache: the latest page covers up to the
 * snapshot cursor, a page before X up to X - 1, and a page shorter than its limit reaches the
 * task's first event (lo = 0). Ranges merge only when they touch, never across an unknown id.
 */
function makeEventCache() {
  const byId = new Map();
  let ranges = [];
  function cover(lo, hi) {
    if (hi < lo) return;
    const all = [...ranges, [lo, hi]].sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const r of all) {
      const last = merged[merged.length - 1];
      if (last && r[0] <= last[1] + 1) last[1] = Math.max(last[1], r[1]);
      else merged.push([r[0], r[1]]);
    }
    ranges = merged;
  }
  return {
    add(events, { limit, before = null, cursor = null }) {
      for (const e of events) byId.set(e.id, e);
      const top = before !== null ? before - 1 : cursor;
      if (top === null || top === undefined) return;
      const lo = events.length < limit ? 0 : Math.min(...events.map((e) => e.id));
      cover(lo, top);
    },
    events() { return [...byId.values()].sort((a, b) => a.id - b.id); },
    size() { return byId.size; },
    ranges() { return ranges.map((r) => [...r]); },
    /** The id to load older events before, or null when everything up to the first is here. */
    olderBefore(total) {
      if (byId.size >= total || !ranges.length) return null;
      const newest = ranges[ranges.length - 1];
      return newest[0] === 0 ? null : newest[0];
    },
  };
}

/** The board badge of a finished task: what its verdict really is. */
function acceptanceBadge(task) {
  if (task.status !== "done") return null;
  if (task.completion_attribution === "legacy") return "legacy";
  if (task.review_state === "accepted") return task.verified ? "verified" : (task.review_method === "manager_override" ? "override" : "accepted");
  if (task.review_state === "rejected") return "rejected";
  if (task.evidence_state) return "evidence";
  return task.acceptance_state === "unreviewed" ? null : task.acceptance_state;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    diffLines, makeThrottle, streamUrl, makeSseParser, makeViewGate, leaseFraction, MAX_DIFF_CELLS,
    makeEventCache, acceptanceBadge,
  };
}

/* ---------------------------------------------------------------- browser app */

if (typeof document !== "undefined") {
  const store = window.sessionStorage;
  // Tokens used to live in localStorage; drop any left over from an older version.
  window.localStorage.removeItem("dispatch.token");

  const state = {
    lang: window.localStorage.getItem("dispatch.lang") || "en",
    token: store.getItem("dispatch.token") || "",
    hideSim: window.localStorage.getItem("dispatch.hideSim") === "1",
    query: "",
    offset: 0, // server time minus local time, in ms
    route: null,
    cursor: null, // newest event id this page has seen (null until the first snapshot)
    stream: null, // AbortController of the running stream
    retry: 2000,
    flash: new Set(),
    refreshers: {},
    gate: makeViewGate(),
    columnLimit: COLUMN_LIMIT,
    leaseTotals: new Map(),
    diffChoice: new Map(), // task id -> [left revision, right revision] picked by the user
    events: new Map(), // task id -> makeEventCache() of every event page loaded (current task only)
    shownTask: null, // the task id whose detail is on screen
    allRevisions: new Map(), // task id -> every revision, once loaded
    retryTimer: null,
    live: null,
  };

  const t = (key, vars) => {
    let text = (I18N[state.lang] && I18N[state.lang][key]) || I18N.en[key] || key;
    if (vars) for (const [k, v] of Object.entries(vars)) text = text.replace(`{${k}}`, v);
    return text;
  };

  /* tiny DOM helper: h("div", {class: "x"}, child, "text") */
  const h = (tag, attrs, ...children) => {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  };

  const svg = (tag, attrs, ...children) => {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    for (const child of children.flat()) {
      if (child === null || child === undefined) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  };

  const authHeaders = (extra) => {
    const headers = { ...(extra || {}) };
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    return headers;
  };

  async function api(path, signal) {
    const res = await fetch(path, { headers: authHeaders({ Accept: "application/json" }), signal });
    if (res.status === 401) throw Object.assign(new Error("auth"), { auth: true });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    return res.json();
  }

  const serverNow = () => Date.now() + state.offset;
  const syncClock = (serverTime) => {
    if (serverTime) state.offset = new Date(serverTime).getTime() - Date.now();
  };
  const fmtTime = (iso) => {
    if (!iso) return "–";
    return new Date(iso).toLocaleString(state.lang === "zh" ? "zh-CN" : "en-GB", { hour12: false });
  };
  const rel = (iso) => {
    const s = Math.round((serverNow() - new Date(iso).getTime()) / 1000);
    if (Math.abs(s) < 60) return `${s}s`;
    if (Math.abs(s) < 3600) return `${Math.round(s / 60)}m`;
    if (Math.abs(s) < 86400) return `${Math.round(s / 3600)}h`;
    return `${Math.round(s / 86400)}d`;
  };
  const pct = (v) => (v === null || v === undefined ? "–" : `${(v * 100).toFixed(1)}%`);
  const num = (v) => (v === null || v === undefined ? "–" : Number(v).toLocaleString());

  /** A view was loaded from a snapshot taken at event `cursor`: start the stream from there. */
  function noteCursor(cursor) {
    if (typeof cursor !== "number") return;
    if (state.cursor === null) {
      state.cursor = cursor;
      connectStream();
    }
  }

  /* -------------------------------------------------------------- lease widget */

  function leaseWidget(task) {
    const lease = task.lease;
    if (!lease) return null;
    const el = h("div", { class: "lease", "data-expires": lease.expires_at, "data-key": `${task.id}|${lease.owner}|${lease.expires_at}` });
    el.append(
      h("div", { class: "lease-row" }, h("span", {}, lease.owner), h("span", { class: "mono countdown" }, "")),
      h("div", { class: "bar" }, h("span", { style: "width:100%" })));
    updateLease(el);
    return el;
  }

  function updateLease(el) {
    const expires = new Date(el.dataset.expires).getTime();
    const left = Math.max(0, (expires - serverNow()) / 1000);
    const fraction = leaseFraction(state.leaseTotals, el.dataset.key, left);
    const bar = el.querySelector(".bar");
    const fill = bar.querySelector("span");
    const label = el.querySelector(".countdown");
    fill.style.width = `${fraction * 100}%`;
    bar.classList.toggle("warn", left > 0 && fraction < 0.25);
    bar.classList.toggle("dead", left <= 0);
    label.textContent = left > 0 ? t("lease.left", { s: left.toFixed(left < 10 ? 1 : 0) }) : t("lease.expired");
  }

  setInterval(() => document.querySelectorAll(".lease[data-expires]").forEach(updateLease), 250);

  /* -------------------------------------------------------------- board */

  function badgePill(task) {
    const badge = acceptanceBadge(task);
    return badge ? h("span", { class: `pill badge-${badge}`, "data-badge": badge }, t(`badge.${badge}`)) : null;
  }

  const routeIs = (id) => state.route && state.route.name === "task" && state.route.id === id;

  function card(task) {
    const flash = state.flash.has(task.id) ? " flash" : "";
    return h("a", { class: `card s-${task.status}${flash}`, href: `#/task/${task.id}` },
      h("div", { class: "card-top" },
        h("span", { class: "mono" }, `#${task.id}`),
        task.priority > 0 ? h("span", { class: "pill prio" }, `P${task.priority}`) : null,
        h("span", { class: "pill gen", title: t("task.generation") }, `gen ${task.generation}`),
        task.needs_ack ? h("span", { class: "pill warn", title: t("task.needsAck") }, `rev ${task.revision}`) : null,
        badgePill(task),
        h("span", { style: "margin-left:auto" }, rel(task.updated_at))),
      h("div", { class: "card-title" }, task.title),
      task.labels.length ? h("div", { class: "labels" }, task.labels.slice(0, 4).map((l) => h("span", { class: "pill" }, l))) : null,
      task.status === "running" && task.progress !== null
        ? h("div", { class: "bar progress" }, h("span", { style: `width:${task.progress}%` }))
        : null,
      leaseWidget(task));
  }

  function banner(err) {
    let el = document.getElementById("banner");
    if (!err) { if (el) el.remove(); return; }
    if (!el) {
      el = h("div", { id: "banner", class: "banner", role: "status" });
      document.getElementById("app").prepend(el);
    }
    el.textContent = err.auth ? t("error.auth") : t("error.stale", { msg: err.message });
    if (state.retryTimer === null) {
      state.retryTimer = setTimeout(() => { state.retryTimer = null; refreshSoon(); }, RETRY_AFTER_ERROR);
    }
  }

  function boardShell() {
    const search = h("input", {
      type: "search", placeholder: t("board.search"), value: state.query, maxlength: String(MAX_QUERY),
      oninput: (e) => { state.query = e.target.value.slice(0, MAX_QUERY); refreshSoon(); },
    });
    const hide = h("label", { class: "stat" },
      h("input", {
        type: "checkbox", checked: state.hideSim,
        onchange: (e) => {
          state.hideSim = e.target.checked;
          window.localStorage.setItem("dispatch.hideSim", state.hideSim ? "1" : "0");
          refreshBoard();
        },
      }), " ", t("board.hideSim"));
    const summary = h("span", { class: "stat", id: "board-summary" });
    const columns = STATUSES.map((s) =>
      h("section", { class: "column", "data-status": s },
        h("div", { class: "column-head" },
          h("span", { class: "swatch", style: `background:var(--${s})` }),
          t(`status.${s}`),
          h("span", { class: "count" }, "…")),
        h("div", { class: "cards" })));
    return [
      h("div", { class: "toolbar" }, h("h2", {}, t("board.title")), search, hide, h("span", { class: "spacer" }), summary),
      h("div", { class: "board" }, columns)];
  }

  async function renderBoard() {
    document.getElementById("app").replaceChildren(...boardShell());
    await refreshBoard();
  }

  async function refreshBoard() {
    if (state.route.name !== "board") return;
    const ticket = state.gate.begin("board");
    try {
      const p = new URLSearchParams({ limit: state.columnLimit });
      if (state.query) p.set("q", state.query.slice(0, MAX_QUERY));
      if (state.hideSim) p.set("exclude_label", "sim");
      const snap = await api(`/api/board?${p}`, ticket.signal); // one snapshot: columns, counts and cursor agree
      if (!state.gate.isCurrent(ticket)) return; // navigated away, or a newer refresh started
      if (!document.querySelector(".board")) document.getElementById("app").replaceChildren(...boardShell());
      banner(null);
      syncClock(snap.server_time);
      const total = Object.values(snap.counts).reduce((a, b) => a + b, 0);
      const sumEl = document.getElementById("board-summary");
      if (sumEl) sumEl.textContent = t("board.summary", { tasks: num(total), events: num(snap.cursor), policy: t(`policy.${snap.expiry_policy}`) });
      for (const column of snap.columns) {
        const col = document.querySelector(`.column[data-status="${column.status}"]`);
        if (!col) continue;
        col.querySelector(".count").textContent = num(column.total);
        const cards = column.items.map(card);
        if (!cards.length) cards.push(h("div", { class: "more" }, t("board.empty")));
        const hidden = column.total - column.items.length;
        if (hidden > 0) {
          const more = state.columnLimit < MAX_COLUMN_LIMIT
            ? h("button", {
              type: "button", class: "more ghost",
              onclick: () => { state.columnLimit = Math.min(MAX_COLUMN_LIMIT, state.columnLimit + COLUMN_LIMIT); refreshBoard(); },
            }, `${t("board.more", { n: num(hidden) })} · ${t("board.showMore", { n: Math.min(COLUMN_LIMIT, hidden) })}`)
            : h("div", { class: "more" }, `${t("board.more", { n: num(hidden) })} · ${t("board.narrow")}`);
          cards.push(more);
        }
        col.querySelector(".cards").replaceChildren(...cards);
      }
      state.flash.clear();
      noteCursor(snap.cursor);
    } catch (err) {
      if (err.name === "AbortError" || !state.gate.isCurrent(ticket)) return;
      if (document.querySelector(".board")) banner(err); // keep the last good board
      else showError(err, true);
    }
  }

  /* -------------------------------------------------------------- task detail */

  function eventSummary(ev) {
    const d = ev.data || {};
    switch (ev.type) {
      case "created": return `revision ${d.revision} · sha256 ${String(d.sha256).slice(0, 12)}…${d.acceptance ? ` · acceptance ${d.acceptance}` : ""}`;
      case "revised": return `revision ${d.previous_revision} → ${d.revision} · sha256 ${String(d.sha256).slice(0, 12)}…${d.holder_must_ack ? ` · ${d.holder} must acknowledge` : ""}`;
      case "claimed": return `gen ${d.generation} · revision ${d.revision} · ttl ${d.ttl_seconds}s${d.forced ? " · forced" : ""}`;
      case "renewed": return `gen ${d.generation} · until ${fmtTime(d.expires_at)}`;
      case "acknowledged": return `gen ${d.previous_generation ?? d.generation} → ${d.generation} · now on revision ${d.revision} (was ${d.previous_revision})`;
      case "progress": return `gen ${d.generation ?? "–"} · ${d.percent ?? "–"}% ${d.message ?? ""}`;
      case "status": return `${d.from} → ${d.to} (${d.cause}${d.generation ? `, gen ${d.generation}` : ""}${d.presented_revision ? `, revision ${d.presented_revision}` : ""})${d.message ? ` · ${d.message}` : ""}`;
      case "note": return d.text;
      case "artifact": return `${d.name} · ${d.uri}${d.sha256 ? ` · sha256 ${String(d.sha256).slice(0, 12)}…` : ""}${d.revision ? ` · revision ${d.revision}` : ""}`;
      case "released": return `gen ${d.generation} · ${d.reason}`;
      case "revoked": return `${d.holder} lost gen ${d.generation} (${d.reason})`;
      case "reviewed": return `${d.verdict} (${d.method || (d.checker ? "evidence_check" : "review")}${d.checker ? `: ${d.checker}` : ""}) · completion #${d.completion_event_id ?? "?"} · revision ${d.revision ?? "?"} · ${d.reason}`;
      case "lease_expired": return `${d.holder} lost gen ${d.generation} (expired ${fmtTime(d.expired_at)}, policy ${d.policy})`;
      case "claim_rejected": return `${d.reason}${d.holder ? ` · held by ${d.holder}` : ""}`;
      case "fence_rejected": return `${d.op}: ${d.reason} · presented gen ${d.presented_generation ?? "none"}, current ${d.current_generation}`;
      case "force_takeover": return `${d.evicted ?? "nobody"} → ${d.new_owner} · gen ${d.generation} · ${d.reason}`;
      default: return JSON.stringify(d);
    }
  }

  function renderDiff(box, a, b) {
    const left = `${a.title}\n\n${a.body}`, right = `${b.title}\n\n${b.body}`;
    const lines = diffLines(left, right);
    if (lines === null) {
      box.replaceChildren(
        h("p", { class: "muted" }, t("task.diffTooBig")),
        h("div", { class: "side-by-side" }, h("pre", { class: "brief" }, left), h("pre", { class: "brief" }, right)));
      return;
    }
    box.replaceChildren(...lines.map(([kind, text]) =>
      h("div", { class: kind }, `${kind === "add" ? "+ " : kind === "del" ? "- " : "  "}${text}`)));
  }

  async function renderTask(id) {
    const app = document.getElementById("app");
    const ticket = state.gate.begin(`task:${id}`);
    try {
      const task = await api(`/api/tasks/${id}?events_limit=${EVENTS_PAGE}`, ticket.signal);
      if (!state.gate.isCurrent(ticket)) return; // the user is looking at another page now
      syncClock(task.server_time);
      for (const other of state.events.keys()) if (other !== id) state.events.delete(other);
      if (!state.events.has(id)) state.events.set(id, makeEventCache());
      const cache = state.events.get(id);
      cache.add(task.events, { limit: EVENTS_PAGE, cursor: task.cursor });
      const revs = state.allRevisions.get(id) && state.allRevisions.get(id).length >= task.revisions_total
        ? state.allRevisions.get(id) : task.revisions;
      const option = (r) => h("option", { value: r.revision }, t("task.revision", { n: r.revision }));
      const leftSel = h("select", {}, revs.map(option));
      const rightSel = h("select", {}, revs.map(option));
      const has = (n) => revs.some((r) => r.revision === n);
      const chosen = state.diffChoice.get(id);
      if (chosen && has(chosen[0]) && has(chosen[1])) {
        [leftSel.value, rightSel.value] = chosen.map(String); // keep the user's pick across refreshes
      } else {
        leftSel.value = String(revs.length > 1 ? revs[revs.length - 2].revision : revs[0].revision);
        rightSel.value = String(revs[revs.length - 1].revision);
      }
      const diffBox = h("div", { class: "diff" });
      const drawDiff = () => {
        const a = revs.find((r) => r.revision === Number(leftSel.value));
        const b = revs.find((r) => r.revision === Number(rightSel.value));
        renderDiff(diffBox, a, b);
      };
      const pick = () => { state.diffChoice.set(id, [Number(leftSel.value), Number(rightSel.value)]); drawDiff(); };
      leftSel.onchange = pick; rightSel.onchange = pick;
      const current = revs[revs.length - 1];
      const shown = cache.events();
      const events = [...shown].reverse();
      const bound = task.claimed_revision === null ? "–" : t("task.revision", { n: task.claimed_revision });
      const completion = task.completion_event_id === null ? "–"
        : `#${task.completion_event_id} · ${t("task.revision", { n: task.completed_revision })} · sha256 ${String(task.completed_sha256 || "").slice(0, 12)}…`;
      const verdict = [
        task.review_state === null ? t(`acc.${task.acceptance_state}`) : `${t(`acc.${task.review_state}`)} (${t(`method.${task.review_method}`)})`,
        task.review_state === "accepted" ? ` · ${task.verified ? t("task.verified") : t("task.unverified")}` : "",
        task.evidence_state ? ` · ${t("evidence.label", { v: t(`acc.${task.evidence_state}`) })}` : "",
      ].join("");
      const attribution = task.completion_attribution ? t(`attr.${task.completion_attribution}`) : "–";
      // Pagination belongs to this task's view: a response that arrives after the user went
      // elsewhere is merged into the cache but never renders, and a failure shows the banner.
      const later = (load) => async () => {
        try {
          await load();
          if (routeIs(id)) renderTask(id);
        } catch (err) {
          if (routeIs(id)) banner(err);
        }
      };
      const before = cache.olderBefore(task.events_total);
      const loadOlder = before !== null
        ? h("button", {
          type: "button", class: "ghost", id: "load-older",
          onclick: later(async () => {
            const page = await api(`/api/tasks/${id}?events_limit=${EVENTS_PAGE}&events_before=${before}`);
            cache.add(page.events, { limit: EVENTS_PAGE, before });
          }),
        }, t("task.older"))
        : null;
      const loadRevisions = revs.length < task.revisions_total
        ? h("button", {
          type: "button", class: "ghost",
          onclick: later(async () => {
            let after = 0;
            const all = [];
            for (;;) {
              const page = await api(`/api/tasks/${id}/revisions?after=${after}&limit=500`);
              all.push(...page.items);
              if (page.next_after === null) break;
              after = page.next_after;
            }
            state.allRevisions.set(id, all);
          }),
        }, t("task.allRevisions"))
        : null;
      app.replaceChildren(
        h("div", { class: "toolbar" },
          h("a", { href: "#/board" }, t("task.back")),
          h("h2", {}, `#${task.id} ${task.title}`)),
        h("div", { class: "detail-grid" },
          h("div", {},
            h("section", { class: "panel" },
              h("dl", { class: "kv" },
                h("dt", {}, t("task.status")), h("dd", {}, h("span", { class: `status-badge ${task.status}` }, t(`status.${task.status}`))),
                h("dt", {}, t("task.generation")), h("dd", { class: "mono" }, String(task.generation)),
                h("dt", {}, t("task.genHolder")), h("dd", {}, task.generation_holder || "–"),
                h("dt", {}, t("task.bound")), h("dd", {}, bound, task.needs_ack ? h("span", { class: "pill warn" }, t("task.needsAck")) : null),
                h("dt", {}, t("task.holder")), h("dd", {}, task.lease ? leaseWidget(task) : t("lease.none")),
                h("dt", {}, t("task.progress")), h("dd", {}, task.progress === null ? "–" : `${task.progress}%`),
                h("dt", {}, t("task.acceptance")), h("dd", {}, task.acceptance || "–"),
                h("dt", {}, t("task.completion")), h("dd", { class: "mono" }, completion),
                h("dt", {}, t("task.verdict")), h("dd", {}, verdict, " ", badgePill(task)),
                h("dt", {}, t("task.attribution")), h("dd", {}, attribution),
                h("dt", {}, t("task.priority")), h("dd", {}, String(task.priority)),
                h("dt", {}, t("task.labels")), h("dd", { class: "labels" }, task.labels.map((l) => h("span", { class: "pill" }, l))),
                h("dt", {}, t("task.created")), h("dd", {}, `${fmtTime(task.created_at)} · ${task.created_by}`),
                h("dt", {}, t("task.updated")), h("dd", {}, fmtTime(task.updated_at)))),
            h("section", { class: "panel" },
              h("h3", {}, `${t("task.brief")} · ${t("task.revision", { n: current.revision })}`),
              h("p", { class: "muted mono" }, `sha256 ${current.sha256}`),
              h("pre", { class: "brief" }, current.body || "")),
            h("section", { class: "panel" },
              h("h3", {}, t("task.revisions")),
              revs.length < task.revisions_total
                ? h("p", { class: "muted" }, t("task.revShown", { n: revs.length, total: num(task.revisions_total) }), " ", loadRevisions)
                : null,
              revs.length > 1
                ? [h("div", { class: "revisions" }, t("task.compare"), leftSel, t("task.with"), rightSel), diffBox]
                : h("p", { class: "muted" }, t("task.single")),
              h("ul", { class: "timeline", style: "margin-top:12px" }, revs.map((r) =>
                h("li", { class: "t-revised" },
                  h("div", { class: "ev-head" }, h("span", { class: "ev-type" }, t("task.revision", { n: r.revision })),
                    h("span", { class: "muted" }, `${fmtTime(r.created_at)} · ${r.created_by}`)),
                  h("div", { class: "ev-data mono" }, r.sha256)))))),
          h("section", { class: "panel" },
            h("h3", { id: "timeline-head" }, `${t("task.timeline")} · ${t("task.shown", { n: shown.length, total: num(task.events_total) })}`),
            loadOlder,
            h("ul", { class: "timeline" }, events.map((ev) =>
              h("li", { class: `t-${ev.type}` },
                h("div", { class: "ev-head" },
                  h("span", { class: "ev-type" }, ev.type),
                  h("span", {}, ev.actor),
                  h("span", { class: "muted mono" }, `#${ev.id} · ${fmtTime(ev.ts)}`)),
                h("div", { class: "ev-data" }, eventSummary(ev))))))));
      if (revs.length > 1) drawDiff();
      state.shownTask = id;
      noteCursor(task.cursor);
    } catch (err) {
      if (err.name === "AbortError" || !state.gate.isCurrent(ticket)) return;
      // keep the last good view only if it is this task's: never show another task's detail
      // under this task's address
      if (document.querySelector(".detail-grid") && state.shownTask === id) banner(err);
      else { state.shownTask = null; showError(err, true); }
    }
  }

  /* -------------------------------------------------------------- agents */

  const PALETTE = ["#6366f1", "#22c55e", "#f59e0b", "#ef4444", "#06b6d4", "#a855f7", "#84cc16", "#ec4899"];

  function barChart({ categories, series, max, format, width = 520 }) {
    const rowH = 14 * series.length + 10;
    const left = 92, right = 56, top = 6;
    const height = top + categories.length * rowH + 8;
    const plot = width - left - right;
    const top_ = max || Math.max(1, ...series.flatMap((s) => s.values.map((v) => v || 0)));
    const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img" });
    categories.forEach((cat, ci) => {
      const y0 = top + ci * rowH;
      root.append(svg("text", { x: left - 8, y: y0 + rowH / 2 + 3, "text-anchor": "end" }, cat));
      series.forEach((s, si) => {
        const v = s.values[ci];
        const w = v ? (v / top_) * plot : 0;
        const y = y0 + 4 + si * 14;
        root.append(svg("rect", { x: left, y, width: Math.max(0, w), height: 11, rx: 2, fill: s.color }));
        root.append(svg("text", { x: left + w + 4, y: y + 9, class: "axis" }, v === null || v === undefined ? "–" : format(v)));
      });
    });
    return root;
  }

  function chartPanel(title, chart, series) {
    return h("section", { class: "panel chart" }, h("h3", {}, title), chart,
      series && series.length > 1
        ? h("div", { class: "legend" }, series.map((s) => h("span", {}, h("i", { style: `background:${s.color}` }), s.name)))
        : null);
  }

  const table = (head, rows) => h("section", { class: "panel", style: "overflow-x:auto" },
    h("table", { class: "metrics" },
      h("thead", {}, h("tr", {}, head.map((k) => h("th", {}, t(`agents.${k}`))))),
      h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, c)))))));

  async function renderAgents() {
    const app = document.getElementById("app");
    const ticket = state.gate.begin("agents");
    try {
      const m = await api("/api/metrics", ticket.signal);
      if (!state.gate.isCurrent(ticket)) return;
      const agents = m.agents;
      const names = agents.map((a) => a.agent);
      const opHead = ["agent", "claimed", "completed", "completion", "firstPass", "rework", "blocked", "median", "p90", "conflicts", "fenced", "expiries"];
      const opRows = agents.map((a) => [a.agent, num(a.claimed), num(a.completed), pct(a.completion_rate), pct(a.first_pass_rate),
        pct(a.rework_rate), pct(a.blocked_rate), num(a.median_minutes_to_done), num(a.p90_minutes_to_done),
        num(a.claim_conflicts), num(a.fenced_writes), num(a.lease_expiries)]);
      const reviewed = Object.keys(m.reviews || {}).length > 0;
      const vHead = ["agent", "done", "reviewed", "accepted", "rejected", "acceptedRate", "rejectedRate", "reworkAfter"];
      const vRows = agents.filter((a) => a.done || a.reviewed).map((a) => [a.agent, num(a.done), num(a.reviewed), num(a.accepted),
        num(a.rejected_at_review), pct(a.accepted_rate), pct(a.rejected_at_review_rate), pct(a.rework_after_acceptance_rate)]);
      const rates = [
        { name: t("agents.completion"), color: PALETTE[0], values: agents.map((a) => a.completion_rate) },
        { name: t("agents.firstPass"), color: PALETTE[1], values: agents.map((a) => a.first_pass_rate) },
      ];
      const verified = [{ name: t("agents.acceptedRate"), color: PALETTE[6], values: agents.map((a) => a.accepted_rate) }];
      const times = [
        { name: t("agents.median"), color: PALETTE[4], values: agents.map((a) => a.median_minutes_to_done) },
        { name: t("agents.p90"), color: PALETTE[5], values: agents.map((a) => a.p90_minutes_to_done) },
      ];
      const safety = [
        { name: t("agents.conflicts"), color: PALETTE[2], values: agents.map((a) => a.claim_conflicts) },
        { name: t("agents.fenced"), color: PALETTE[3], values: agents.map((a) => a.fenced_writes) },
        { name: t("agents.expiries"), color: PALETTE[5], values: agents.map((a) => a.lease_expiries) },
      ];
      const totals = Object.entries(m.event_totals).sort((a, b) => b[1] - a[1]);
      const evidenced = agents.filter((a) => a.evidence_checked);
      const eHead = ["agent", "evidenceChecked", "evidencePassed", "evidenceRate"];
      const eRows = evidenced.map((a) => [a.agent, num(a.evidence_checked), num(a.evidence_passed), pct(a.evidence_pass_rate)]);
      const reaper = (m.operations || {}).reaper;
      app.replaceChildren(
        h("div", { class: "toolbar" }, h("h2", {}, t("agents.title")),
          h("span", { class: "stat" }, `${t("agents.subtitle")} · ${t("agents.summary", { tasks: num(m.tasks), id: num(m.last_event_id) })}`)),
        h("h3", { class: "section-title" }, t("agents.operational")),
        table(opHead, opRows),
        h("h3", { class: "section-title" }, t("agents.verified")),
        reviewed ? table(vHead, vRows) : h("p", { class: "muted" }, t("agents.noReviews")),
        ...(evidenced.length ? [h("h3", { class: "section-title" }, t("agents.evidence")), table(eHead, eRows)] : []),
        ...(reaper ? [h("p", { class: "muted" }, t("agents.reaper", {
          passes: num(reaper.passes), failures: num(reaper.failures_total), failing: num(Object.keys(reaper.failing_tasks).length),
        }))] : []),
        h("div", { class: "charts" },
          chartPanel(t("chart.rates"), barChart({ categories: names, series: rates, max: 1, format: (v) => pct(v) }), rates),
          reviewed ? chartPanel(t("chart.verified"), barChart({ categories: names, series: verified, max: 1, format: (v) => pct(v) }), verified) : null,
          chartPanel(t("chart.time"), barChart({ categories: names, series: times, format: (v) => num(v) }), times),
          chartPanel(t("chart.safety"), barChart({ categories: names, series: safety, format: (v) => num(v) }), safety),
          chartPanel(t("chart.events"), barChart({
            categories: totals.map(([k]) => k), series: [{ name: "", color: PALETTE[0], values: totals.map(([, v]) => v) }],
            format: (v) => num(v),
          }))));
      noteCursor(m.last_event_id);
    } catch (err) {
      if (err.name === "AbortError" || !state.gate.isCurrent(ticket)) return;
      if (document.querySelector(".charts")) banner(err);
      else showError(err, true);
    }
  }

  /* -------------------------------------------------------------- shell */

  /** Nothing loaded yet: show the error in place of the view (and retry unless it is auth). */
  function showError(err, retry = false) {
    const app = document.getElementById("app");
    app.replaceChildren(h("div", { class: "empty" + (err.auth ? "" : " error") }, err.auth ? t("error.auth") : `${t("error.load")}: ${err.message}`));
    if (retry && !err.auth && state.retryTimer === null) {
      state.retryTimer = setTimeout(() => { state.retryTimer = null; refreshSoon(); }, RETRY_AFTER_ERROR);
    }
  }

  function parseRoute() {
    const hash = location.hash || "#/board";
    const m = hash.match(/^#\/task\/(\d+)/);
    if (m) return { name: "task", id: Number(m[1]) };
    if (hash.startsWith("#/agents")) return { name: "agents" };
    return { name: "board" };
  }

  function render() {
    const previous = state.route;
    state.route = parseRoute();
    if (previous && previous.name !== state.route.name) state.flash.clear();
    document.querySelectorAll(".nav a[data-route]").forEach((a) =>
      a.classList.toggle("active", a.dataset.route === state.route.name || (state.route.name === "task" && a.dataset.route === "board")));
    if (state.route.name === "task") return renderTask(state.route.id);
    if (state.route.name === "agents") return renderAgents();
    return renderBoard();
  }

  function refreshCurrent() {
    if (state.route.name === "board") refreshBoard();
    else if (state.route.name === "task") renderTask(state.route.id);
    else if (state.route.name === "agents") renderAgents();
  }

  function refreshSoon() {
    const name = state.route.name;
    if (!state.refreshers[name]) state.refreshers[name] = makeThrottle(() => { if (state.route.name === name) refreshCurrent(); }, REFRESH_INTERVAL[name]);
    state.refreshers[name]();
  }

  function setLive(mode) {
    state.live = mode;
    const el = document.getElementById("live");
    el.className = `live ${mode === "on" ? "on" : mode === "off" ? "off" : ""}`;
    document.getElementById("live-label").textContent = t(`live.${mode}`);
  }

  function onStreamEvent(msg) {
    const id = Number(msg.id);
    if (Number.isFinite(id) && msg.id !== null) state.cursor = Math.max(state.cursor ?? 0, id);
    if (!EVENT_TYPES.includes(msg.event)) return;
    const ev = JSON.parse(msg.data);
    // only the board highlights changed cards, and it clears the set on every refresh
    if (state.route.name === "board" && state.flash.size < MAX_FLASH) state.flash.add(ev.task_id);
    if (state.route.name === "task" && state.route.id !== ev.task_id) return;
    refreshSoon();
  }

  /** Read /events/stream with fetch (Authorization header) and reconnect from the cursor. */
  function connectStream() {
    if (state.stream) state.stream.abort();
    const controller = new AbortController();
    state.stream = controller;
    setLive("connecting");
    (async () => {
      while (!controller.signal.aborted) {
        try {
          const headers = authHeaders({ Accept: "text/event-stream" });
          if (state.cursor !== null) headers["Last-Event-ID"] = String(state.cursor);
          const res = await fetch(streamUrl(state.cursor), { headers, signal: controller.signal, cache: "no-store" });
          if (!res.ok || !res.body) throw new Error(`${res.status}`);
          setLive("on");
          const feed = makeSseParser(onStreamEvent, (ms) => { state.retry = ms; });
          const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            feed(value);
          }
        } catch (err) {
          if (controller.signal.aborted) return;
        }
        setLive("off");
        await new Promise((resolve) => setTimeout(resolve, state.retry));
      }
    })();
  }

  function applyLanguage() {
    document.documentElement.lang = state.lang === "zh" ? "zh-CN" : "en";
    document.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = t(el.dataset.i18n); });
    document.getElementById("lang-btn").textContent = state.lang === "zh" ? "EN" : "中文";
    document.title = t("brand");
    if (state.live) setLive(state.live); // the label is translated, not reset to "connecting"
  }

  function init() {
    applyLanguage();
    document.getElementById("lang-btn").addEventListener("click", () => {
      state.lang = state.lang === "zh" ? "en" : "zh";
      window.localStorage.setItem("dispatch.lang", state.lang);
      applyLanguage();
      render();
    });
    const dialog = document.getElementById("token-dialog");
    document.getElementById("token-btn").addEventListener("click", () => {
      document.getElementById("token-input").value = state.token;
      dialog.showModal();
    });
    dialog.addEventListener("close", () => {
      if (dialog.returnValue === "save") state.token = document.getElementById("token-input").value.trim();
      if (dialog.returnValue === "clear") state.token = "";
      if (state.token) store.setItem("dispatch.token", state.token);
      else store.removeItem("dispatch.token");
      // what was loaded with the previous credential is not shown with the new one
      state.events.clear();
      state.allRevisions.clear();
      state.shownTask = null;

      if (state.cursor !== null) connectStream();
      render();
    });
    window.addEventListener("hashchange", render);
    render();
  }

  document.addEventListener("DOMContentLoaded", init);
}
