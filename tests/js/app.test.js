// Node tests for the pure helpers of the web UI (run by tests/test_web_js.py).
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const ui = require(path.join(__dirname, "..", "..", "src", "dispatchboard", "web", "app.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("diff of small inputs is a line diff", () => {
  assert.deepEqual(ui.diffLines("a\nb\nc", "a\nx\nc"), [["same", "a"], ["del", "b"], ["add", "x"], ["same", "c"]]);
});

test("diff refuses inputs whose LCS table would be too large", () => {
  const big = "\n".repeat(50000); // 50,001 lines: a full table would need ~10 GB
  assert.equal(ui.diffLines(big, big), null);
  const wide = Array.from({ length: 600 }, (_, i) => `line ${i}`).join("\n");
  assert.equal(ui.diffLines(wide, wide), null); // 601 x 601 cells > the 250,000 cell bound
  assert.notEqual(ui.diffLines("a", "b"), null);
});

test("throttle refreshes under a continuous event stream", () => {
  let now = 0;
  const timers = [];
  const clock = { now: () => now, setTimeout: (f, ms) => { timers.push([now + ms, f]); return timers.length; } };
  let runs = 0;
  const trigger = ui.makeThrottle(() => { runs += 1; }, 3000, clock);
  // one event every 100 ms for 10 s: a debounce would never fire; the throttle fires every 3 s
  for (let t = 0; t <= 10000; t += 100) {
    now = t;
    trigger();
    while (timers.length && timers[0][0] <= now) timers.shift()[1]();
  }
  assert.ok(runs >= 3, `expected at least 3 refreshes, got ${runs}`);
  assert.ok(runs <= 4, `expected at most 4 refreshes, got ${runs}`);
});

test("throttle fires once for a burst", () => {
  let now = 0;
  const timers = [];
  const clock = { now: () => now, setTimeout: (f, ms) => { timers.push([now + ms, f]); return 1; } };
  let runs = 0;
  const trigger = ui.makeThrottle(() => { runs += 1; }, 400, clock);
  trigger(); trigger(); trigger();
  assert.equal(timers.length, 1);
  timers.shift()[1]();
  assert.equal(runs, 1);
});

test("stream URL keeps cursor 0 and never carries a token", () => {
  assert.equal(ui.streamUrl(0), "/events/stream?after=0");
  assert.equal(ui.streamUrl(42), "/events/stream?after=42");
  assert.equal(ui.streamUrl(null), "/events/stream");
  assert.ok(!ui.streamUrl(5).includes("token"));
});

test("SSE parser handles split chunks, ids, comments and retry", () => {
  const seen = [];
  let retry = null;
  const feed = ui.makeSseParser((m) => seen.push(m), (ms) => { retry = ms; });
  feed("retry: 2000\nid: 0\n\n: keep-alive\n\nid: 7\nevent: crea");
  feed("ted\ndata: {\"id\":7}\r\n\r\n");
  assert.equal(retry, 2000);
  assert.deepEqual(seen, [
    { id: "0", event: "cursor", data: "" },
    { id: "7", event: "created", data: "{\"id\":7}" },
  ]);
});

test("the token is not stored in localStorage or sent in URLs", () => {
  const source = require("node:fs").readFileSync(
    path.join(__dirname, "..", "..", "src", "dispatchboard", "web", "app.js"), "utf8");
  assert.ok(!/localStorage\.setItem\("dispatch\.token"/.test(source));
  assert.ok(!/access_token/.test(source));
  assert.ok(!/EventSource/.test(source.replace(/\/\*[\s\S]*?\*\//g, "")));
});

test("SSE parser gives the same events for every chunk boundary (CRLF, CR and LF)", () => {
  const frames = [
    "retry: 2000\r\nid: 9\r\n\r\n",
    "id: 10\r\nevent: created\r\ndata: {}\r\n\r\n",
    "id: 11\revent: note\rdata: a\rdata: b\r\r",
    ": keep-alive\n\nid: 12\nevent: status\ndata: {\"to\":\"done\"}\n\n",
  ];
  const text = frames.join("");
  const run = (chunks) => {
    const seen = [];
    const feed = ui.makeSseParser((m) => seen.push(m), () => {});
    for (const chunk of chunks) feed(chunk);
    return seen;
  };
  const whole = run([text]);
  assert.deepEqual(whole, [
    { id: "9", event: "cursor", data: "" },
    { id: "10", event: "created", data: "{}" },
    { id: "11", event: "note", data: "a\nb" },
    { id: "12", event: "status", data: "{\"to\":\"done\"}" },
  ]);
  for (let i = 1; i < text.length; i++) {
    assert.deepEqual(run([text.slice(0, i), text.slice(i)]), whole, `split at ${i}`);
  }
  assert.deepEqual(run([...text]), whole, "one character per chunk");
  // the reviewer's case: CRLF split between chunks must not end the event early
  assert.deepEqual(run(["id: 9\r", "\nevent: created\r\ndata: {}\r\n\r\n"]),
    [{ id: "9", event: "created", data: "{}" }]);
});

test("a view gate drops responses of an older load or another route", () => {
  const aborted = [];
  const gate = ui.makeViewGate(() => {
    const c = { signal: {}, abort: () => aborted.push(c) };
    return c;
  });
  const task1 = gate.begin("task:1");
  const task2 = gate.begin("task:2"); // the user navigated before task 1 answered
  assert.equal(gate.isCurrent(task1), false);
  assert.equal(gate.isCurrent(task2), true);
  assert.equal(aborted.length, 1);
  const refreshA = gate.begin("board");
  const refreshB = gate.begin("board"); // a newer refresh of the same view
  assert.equal(gate.isCurrent(refreshA), false);
  assert.equal(gate.isCurrent(refreshB), true);
});

test("the lease bar keeps one denominator per lease across re-renders", () => {
  const totals = new Map();
  assert.equal(ui.leaseFraction(totals, "7|a|t1", 60), 1);
  assert.equal(ui.leaseFraction(totals, "7|a|t1", 30), 0.5); // a re-render later: still 60
  assert.equal(ui.leaseFraction(totals, "7|a|t1", 0), 0);
  assert.equal(ui.leaseFraction(totals, "7|a|t2", 120), 1); // renewed: a new lease, new total
  const small = new Map();
  for (let i = 0; i < 10; i++) ui.leaseFraction(small, `k${i}`, 5, 4);
  assert.equal(small.size, 4); // bounded
});

const evs = (lo, hi) => Array.from({ length: hi - lo + 1 }, (_, i) => ({ id: lo + i }));

test("the event cache keeps every event across a shifted latest page (the 201st event)", () => {
  const cache = ui.makeEventCache();
  cache.add(evs(101, 200), { limit: 100, cursor: 200 }); // latest page of a 200-event task
  assert.equal(cache.olderBefore(200), 101);
  cache.add(evs(1, 100), { limit: 100, before: 101 }); // "load older"
  assert.equal(cache.size(), 200);
  assert.equal(cache.olderBefore(200), null); // complete
  cache.add(evs(102, 201), { limit: 100, cursor: 201 }); // event 201 arrives: 101 leaves the page
  assert.equal(cache.size(), 201);
  assert.deepEqual(cache.events().map((e) => e.id), evs(1, 201).map((e) => e.id));
  assert.equal(cache.olderBefore(201), null);
});

test("the event cache only merges ranges that touch", () => {
  const cache = ui.makeEventCache();
  cache.add(evs(301, 400), { limit: 100, cursor: 400 });
  cache.add(evs(101, 200), { limit: 100, before: 201 }); // ids 201..300 are unknown
  assert.deepEqual(cache.ranges(), [[101, 200], [301, 400]]);
  assert.equal(cache.olderBefore(400), 301); // the gap below the newest range is loaded next
  cache.add(evs(201, 300), { limit: 100, before: 301 });
  assert.deepEqual(cache.ranges(), [[101, 400]]);
  cache.add(evs(1, 50), { limit: 100, before: 101 }); // a short page reaches the first event
  assert.deepEqual(cache.ranges(), [[0, 400]]);
  assert.equal(cache.olderBefore(1000), null);
});

test("the board badge tells verified, override, evidence only and legacy apart", () => {
  const done = { status: "done", acceptance_state: "pending", review_state: null, verified: false };
  assert.equal(ui.acceptanceBadge({ ...done, review_state: "accepted", verified: true }), "verified");
  assert.equal(ui.acceptanceBadge({ ...done, review_state: "accepted", review_method: "manager_override" }), "override");
  assert.equal(ui.acceptanceBadge({ ...done, evidence_state: "accepted" }), "evidence");
  assert.equal(ui.acceptanceBadge({ ...done, review_state: "accepted", verified: false, completion_attribution: "legacy" }), "legacy");
  assert.equal(ui.acceptanceBadge({ ...done, review_state: "rejected" }), "rejected");
  assert.equal(ui.acceptanceBadge({ ...done, acceptance_state: "unreviewed" }), null);
  assert.equal(ui.acceptanceBadge({ ...done, status: "running" }), null);
});

let failed = 0;
for (const [name, fn] of tests) {
  try { fn(); console.log(`ok   ${name}`); }
  catch (err) { failed += 1; console.log(`FAIL ${name}\n${err.stack}`); }
}
console.log(`${tests.length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
