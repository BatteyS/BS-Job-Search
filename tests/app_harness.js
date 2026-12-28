// Runs ui/app.js in Node on ui/index.html's own elements, in a stand-in DOM
// that does only what these stories need, against a stand-in server, and
// prints what it saw as JSON for test_app_js.py. Nothing touches the network.
//
//     node tests/app_harness.js ui

"use strict";

const fs = require("fs");
const vm = require("vm");
const read = name => fs.readFileSync(`${process.argv[2]}/${name}`, "utf-8");
const wait = (ms = 60) => new Promise(r => setTimeout(r, ms));

class Node {
  constructor(tag) { Object.assign(this, { tagName: tag.toUpperCase(), attrs: {}, dataset: {}, kids: [], on: {}, className: "", value: "", style: { setProperty() {} } }); }
  setAttribute(k, v) {
    this.attrs[k] = v;
    if (k === "class") this.className = v;
    else if (k.startsWith("data-")) this.dataset[k.slice(5)] = v;
    else if (k === "hidden" || k === "disabled") this[k] = true;
    else if (k === "value") this.value = v;
  }
  get id() { return this.attrs.id; }
  getAttribute(k) { return this.attrs[k]; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  get classList() {
    const has = c => this.className.split(" ").includes(c);
    const toggle = (c, on = !has(c)) => { this.className = this.className.split(" ").filter(x => x && x !== c).concat(on ? c : []).join(" "); };
    return { contains: has, toggle, add: c => toggle(c, true), remove: c => toggle(c, false) };
  }
  put(at, nodes) {
    for (const n of nodes) if (n.remove) n.remove();
    this.kids.splice(at, 0, ...nodes);
    for (const n of nodes) if (n.kids) n.parent = this;
  }
  append(...nodes) { this.put(this.kids.length, nodes); }
  prepend(...nodes) { this.put(0, nodes); }
  after(...nodes) { this.parent.put(this.parent.kids.indexOf(this) + 1, nodes); }
  replaceChildren(...nodes) { this.kids = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.kids = this.parent.kids.filter(n => n !== this); this.parent = null; }
  get firstElementChild() { return this.kids.find(n => n.kids); }
  get childElementCount() { return this.kids.filter(n => n.kids).length; }
  get textContent() { return this.kids.map(n => n.kids ? n.textContent : n).join(""); }
  set textContent(t) { this.kids = [t]; }
  is(sel) {
    return sel.match(/[#.]?[\w-]+|\[.+?\]/g).every(p => p[0] === "#" ? this.attrs.id === p.slice(1)
      : p[0] === "." ? this.classList.contains(p.slice(1))
      : p[0] === "[" ? this.attrs[p.slice(1, p.indexOf("="))] === p.split('"')[1] : this.tagName === p.toUpperCase());
  }
  closest(sel) { return this.is(sel) ? this : this.parent && this.parent.closest(sel); }
  querySelectorAll(sel) {
    const [last, up] = sel.split(" ").reverse();
    return this.kids.filter(n => n.kids).flatMap(n => [...(n.is(last) && (!up || (n.parent && n.parent.closest(up))) ? [n] : []), ...n.querySelectorAll(sel)]);
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn) { this.on[type] = fn; }
  removeEventListener() {}
  click() { this.on.click({ target: this, currentTarget: this, preventDefault() {} }); }
  getBoundingClientRect() { return { top: 0 }; }
}

// A page opened at `host`. `routes` answers "METHOD /path", or the path for a
// GET: a value, or a function that may throw as fetch does.
function open(host, hash, routes, kept = {}) {
  const document = new Node("document");
  let at = document;
  for (const [, end, tag, attrs] of read("index.html").matchAll(/<(\/?)([a-z][a-z0-9]*)([^>]*)>/g)) {
    if (end) { at = at.parent; continue; }
    const n = new Node(tag);
    for (const [, k, v] of attrs.matchAll(/([\w-]+)="([^"]*)"/g)) n.setAttribute(k, v);
    at.append(n);
    if (!attrs.endsWith("/") && !["meta", "link", "input", "br", "img"].includes(tag)) at = n;
  }
  Object.assign(document, { documentElement: document.querySelector("html"), body: document.querySelector("body"), createElement: t => new Node(t) });
  const asked = [], streams = [], sources = [], posted = [], heard = {};
  const fetch = async (path, { method = "GET", signal, body } = {}) => {
    asked.push(`${method} ${path}`);
    let v = routes[`${method} ${path}`] ?? routes[path];
    if (typeof v === "function") v = await Promise.race([v(body), new Promise((_, no) => { if (signal) signal.addEventListener("abort", () => no(new Error("aborted"))); })]);
    return { ok: v !== undefined, status: v === undefined ? 404 : 200, headers: { get: k => k === "content-type" ? "json" : null }, json: async () => structuredClone(v ?? {}) };
  };
  const context = vm.createContext({
    document, fetch, console, clearTimeout, AbortController, addEventListener: (type, fn) => { heard[type] = fn; }, removeEventListener() {}, setInterval() {}, scrollTo() {},
    setTimeout: (fn, ms) => setTimeout(fn, ms / 200),
    location: host.endsWith(".ts.net") ? { hostname: host, protocol: "https:", origin: `https://${host}:8443`, hash } : { hostname: host, protocol: "http:", origin: `http://${host}`, hash }, matchMedia: () => ({ matches: false }),
    localStorage: { getItem: k => kept[k] || null, setItem: (k, v) => { kept[k] = v; }, removeItem: k => { delete kept[k]; } },
    navigator: { serviceWorker: { register: async () => {}, addEventListener() {}, controller: { postMessage: m => posted.push(m) } } },
    EventSource: class { constructor(url) { this.on = {}; streams.push(url); sources.push(this); } addEventListener(type, fn) { this.on[type] = fn; } close() {} },
  });
  context.window = context;
  vm.runInContext(read("app.js"), context);
  return { run: code => vm.runInContext(code, context), all: s => document.querySelectorAll(s), one: s => document.querySelector(s), document, asked, streams, sources, posted, heard };
}

const entry = (n, more) => ({ n, company: "Acme", title: "Engineer", body: "", marked_apply: false, marked_skip: false, marked_letter: false, ...more });
const digest = (date, ...entries) => ({ date, preamble: "digest " + date, entries });
const files = ["a.md", "b.md"].map(path => ({ path, exists: true, about: "" }));
const rows = (p, list) => p.all(list + " .item").map(b => [b.kids[0], b.getAttribute("aria-current") === "true"]);
const bad = card => card.querySelectorAll(".bad").filter(c => !c.hidden).map(c => c.textContent);

(async () => {
  const seen = {};
  let release;
  const held = value => () => new Promise(r => { release = () => r(value); });
  const routes = {
    "/api/digests": [{ date: "2026-02-02" }, { date: "2026-01-01" }],
    "/api/digests/2026-02-02": digest("2026-02-02", entry(1), entry(2, { marked_apply: true, marked_skip: true })),
    "/api/digests/2026-01-01": held(digest("2026-01-01")),
    "/api/profile": files, "/api/profile/a.md": held("file a"), "/api/profile/b.md": "file b",
    "/api/commands": [{ name: "fetch", label: "Fetch", about: "" }], "/api/claude/status": { available: true },
    "/api/skills": [{ name: "setup", label: "Set up", about: "" }],
    "/api/claude/runs": [null, "s"].map((session_id, i) => ({ id: "p" + i, skill: "scan" + i, status: "failed", session_id, started: 1 })),
    "/api/runs": [{ id: "s1", name: "fetch", status: "running", started: 1 }],
    "POST /api/skills/setup": { id: "r1", kind: "claude", name: "setup", status: "running", started: 1 },
    "/api/runs/r1": { status: "done", output: ["running", "idle", "done"].map((status, i) => ({ i, kind: "status", status })) },
    "PUT /api/digests/2026-02-02/entries/1": () => { throw new Error("Failed to fetch"); },
    "PUT /api/digests/2026-02-02/entries/2": { date: "2026-02-02" },
  };
  const mac = open("127.0.0.1", "#digests", routes);
  await wait();

  // A skill started from another tab, before Runs was opened, that has ended.
  mac.run('startSkill("setup", {})');
  await wait();
  seen.runsList = mac.all("#run-commands .item").map(b => b.kids[0]);
  seen.streams = mac.streams;
  seen.digests = rows(mac, "#digest-list");

  // The older digest's answer, and a file's, come after a newer one was opened.
  mac.run('openDigest("2026-01-01"); openDigest("2026-02-02")');
  await wait(); release(); await wait();
  seen.shown = mac.one("#digest-view .md").innerHTML;
  routes["/api/digests/2026-01-01"] = () => new Promise((_, no) => { release = () => no(new Error("late")); });
  mac.run('openDigest("2026-01-01"); openDigest("2026-02-02")');
  await wait(); release(); await wait();
  seen.stillShown = mac.one("#digest-view .md") !== null;
  mac.run("loadRuns(); loadRuns()");
  await wait();
  seen.runsTwice = mac.all("#run-commands .item").map(b => b.kids[0]);
  mac.run("showTab('profile')");
  await wait();
  for (const b of mac.all("#profile-list .item")) b.click();
  await wait(); release(); await wait();
  seen.file = mac.one("#profile-view .md").innerHTML;
  mac.run("loadProfile(); loadProfile()");
  await wait();
  seen.files = rows(mac, "#profile-list");

  // The same reason typed again after a save that failed.
  mac.run('openDigest("2026-02-02")');
  await wait();
  const [one, two] = mac.all(".entry");
  for (let i = 0; i < 2; i++) { const r = one.querySelectorAll("input")[2]; r.value = "too far"; r.onblur(); await wait(); }
  seen.reasonSent = mac.asked.filter(a => a.endsWith("entries/1")).length;

  // A conflict settled, then made again.
  const skip = two.querySelectorAll("input")[1];
  seen.chips = [bad(two)];
  for (const on of [false, true]) { skip.checked = on; skip.onchange(); await wait(); seen.chips.push(bad(two)); }

  seen.link = mac.run('markdown("[t](https://a/(https://b/onclick=alert) and (https://c)")');

  // A script started from another tab before Runs was opened.
  const other = open("127.0.0.1", "#digests", { ...routes, "POST /api/runs/fetch": { id: "s2", name: "fetch", status: "done", started: 1 }, "/api/runs/s2": { status: "done", output: [] } });
  await wait();
  other.run('startRun("fetch", {})');
  await wait();
  seen.scriptList = other.all("#run-commands .item").map(b => b.kids[0]);

  // A phone with one change the Mac refused: Keep the Mac's. Then two ticks.
  const path = "/api/digests/2026-02-02/entries/1";
  const phone = open("mac.example", "#digests", { ...routes, "/api/health": { started: 1 }, ["PUT " + path]: { date: "2026-02-02" } }, { "bs-job-search.outbox":
    JSON.stringify([{ id: "a", kind: "mark", at: 0, path, label: "", body: { apply: true }, conflict: { message: "", current: {} } }]) });
  await wait();
  const card = () => { const c = phone.one(".entry"); return [c.querySelector("input").checked, c.classList.contains("waiting")]; };
  seen.refused = card();
  phone.all("#outbox-panel button").find(b => b.textContent === "Keep the Mac's").click();
  await wait();
  seen.kept = card();
  for (const i of [0, 1]) phone.one(".entry").querySelectorAll("input")[i].onchange();
  await wait(100);
  seen.posted = phone.posted;

  // A change that waited on the phone, sent once the Mac answers.
  const back = open("mac.example", "#digests", { ...routes, "/api/health": { started: 1 }, ["PUT " + path]: { date: "2026-02-02" } }, { "bs-job-search.outbox":
    JSON.stringify([{ id: "a", kind: "mark", at: 0, path, label: "", body: { apply: true } }]) });
  await wait(150);
  seen.sent = [back.asked.includes("PUT " + path), back.posted.at(-1)];

  // A reason typed, then a click on the skip box: the press, the field left,
  // the save answered, and the click. Then a second click, and one by keyboard.
  const marks = [];
  const put = "/api/digests/2026-02-02/entries/1";
  const clicks = open("127.0.0.1", "#digests", { ...routes, ["PUT " + put]: () => { marks.push(1); return { date: "2026-02-02" }; } });
  await wait();
  const [, box, why] = clicks.one(".entry").querySelectorAll("input");
  const click = async () => { box.checked = !box.checked; box.onchange(); await wait(); return [box.checked, marks.length]; };
  why.value = "too far";
  box.parent.onpointerdown?.();
  why.onblur(); await wait();
  seen.skipClicks = [await click()];
  box.parent.onpointerdown?.();
  seen.skipClicks.push(await click());
  why.value = "too far away"; why.onblur(); await wait();
  box.onkeydown?.();
  seen.skipClicks.push(await click());

  // Off the Mac, an update and a tick that each take 20 s: only the tick is cut off.
  const slow = () => wait(100).then(() => ({ ok: true }));   // the page's own waits run 200 times as fast
  const far = open("mac.example", "#digests", { ...routes, "/api/health": { started: 1 }, "POST /api/copy/update": slow, "POST /api/usage/check": slow, "PUT /slow": slow });
  await wait();
  const tried = (path, method) => far.run(`api(${JSON.stringify(path)}, { method: "${method}" }).then(() => "done", e => e.message)`);
  seen.slow = await Promise.all([tried("/api/copy/update", "POST"), tried("/api/usage/check", "POST"), tried("/slow", "PUT")]);

  // The Mac falls asleep while an update runs: given up long before its ten minutes.
  let asleep = false;
  const never = () => new Promise(() => {});
  const dozing = open("mac.example", "#digests", { ...routes, "/api/health": () => asleep ? never() : { started: 1 }, "POST /api/copy/update": never });
  await wait();
  asleep = true;
  const update = dozing.run('api("/api/copy/update", { method: "POST" }).then(() => "done", e => e.message)');
  dozing.run("heartbeat()");
  seen.asleep = await Promise.race([update, wait(1500).then(() => "still waiting")]);

  // The SB mark on a phone, also where the choice of an earlier version was on.
  const mark = open("mac.example.ts.net", "", {}, { "bs-job-search.mark": "1" }).one(".brand-mark-link");
  seen.mark = mark.href || mark.getAttribute("href");       // set by a script, or as in the page

  // A command that names a ground-truth file, and one that names nothing special.
  seen.commandCards = [true, false].map(guard => mac.run(`cardView("r1", { card_kind: "permission", tool: "Bash", guard: ${guard}, code: false, input: { command: "x", ${guard ? `description: "y"` : ""} } })`).textContent);

  // A run ends while a note, then a skip reason, is being typed.
  const role = { company: "Acme", role: "Engineer", history: [], moves: [], note: "" };
  const doc = name => ({ name, viewable: true, modified: "2026-02-02", size: 1 });
  const listing = { file: "applications.yaml", statuses: ["applied"], meaning: {}, stage: {}, ended: [], today: "2026-02-02",
    folders: [{ company: "Acme", employer: true, on_disk: true, files: ["slow.txt", "fast.txt"].map(doc), roles: [role] }] };
  let late;
  const busy = open("127.0.0.1", "#applications", { ...routes, "/api/applications": listing,
    "/api/applications/Acme/slow.txt": () => new Promise(r => { late = () => r("SLOW"); }), "/api/applications/Acme/fast.txt": "FAST",
    "POST /api/runs/fetch": { id: "s3", name: "fetch", status: "running", started: 1 } });
  await wait();
  const field = async (find, end) => {
    const typed = find();
    typed.value = "half typed"; busy.document.activeElement = typed;
    await end(); await wait();
    const during = find() === typed;
    busy.document.activeElement = null; busy.document.on.focusout({ target: typed }); await wait();
    return [during, find() === typed];
  };
  seen.typedNote = await field(() => busy.one("#app-view .note"), async () => busy.run('attachRun({ id: "r1", kind: "claude", name: "setup", status: "done", started: 1 }, false)'));

  // A document that loads late, after another was opened; then a redraw.
  busy.run('openApplication("Acme")');
  await wait();
  const first = late;
  busy.all("#app-view a").find(a => a.textContent === "fast.txt").on.click({ preventDefault() {} });
  await wait(); first(); await wait();
  seen.document = [busy.one("#app-view pre").textContent];
  busy.run("loadApplications()");
  await wait();
  seen.document.push((busy.one("#app-view pre") || { textContent: "another" }).textContent);

  busy.run('showTab("digests")');
  await wait();
  seen.typedReason = await field(() => busy.all("#digest-view .entry input")[2], async () => {
    busy.run('startRun("fetch", {})'); await wait();
    busy.sources.at(-1).on.done({ data: "done" });
  });

  // Two tabs of a phone sharing one storage, with the Mac away.
  const shared = {};
  const waits = () => JSON.parse(shared["bs-job-search.outbox"]).map(o => o.path.slice(-1));
  const away = n => ({ kind: "mark", at: 0, path: "/api/digests/2026-02-02/entries/" + n, label: "", body: { apply: true } });
  const gone = { ...routes, "/api/health": () => { throw new Error("away"); }, "PUT /api/digests/2026-02-02/entries/2": () => { throw new Error("away"); } };
  const tabs = [open("mac.example", "#digests", gone, shared), open("mac.example", "#digests", gone, shared)];
  await wait();
  tabs.forEach((t, i) => t.run(`enqueue(${JSON.stringify({ id: "t" + i, ...away(i + 1) })})`));
  seen.twoTabs = [waits()];
  tabs[0].heard.storage?.({ key: "bs-job-search.outbox" });
  seen.twoTabs.push(tabs[0].run("outbox.length"));
  tabs[1].run("drop(outbox.find(o => o.id === 't0'))");     // sent by the second tab
  tabs[0].run(`enqueue(${JSON.stringify({ id: "t2", ...away(3) })})`);
  seen.twoTabs.push(waits());

  // The first tab sends a tick; before the Mac answers, the second, which still
  // thinks the Mac away, ticks cover letter on the same entry.
  const both = {}, bodies = [], none = { apply: false, skip: false, letter: false, skip_reason: "" };
  const tick = (id, marks) => `enqueue(${JSON.stringify({ ...away(1), id, body: { ...marks, expect: none } })})`;
  const second = open("mac.example", "#digests", gone, both);
  await wait();
  second.run(tick("a", { apply: true }));
  let answer;
  const sending = open("mac.example", "#digests", { ...routes, "/api/health": { started: 1 },
    ["PUT " + path]: body => { bodies.push(JSON.parse(body)); return bodies.length > 1 ? {} : new Promise(r => { answer = () => r({}); }); } }, both);
  await wait();
  second.run(tick("b", { letter: true }));
  sending.heard.storage({ key: "bs-job-search.outbox" });
  answer(); await wait(150);
  seen.addedMeanwhile = [bodies, JSON.parse(both["bs-job-search.outbox"])];

  const md = text => mac.run(`markdown(${JSON.stringify(text)})`);
  seen.lists = ["Pick one:\n1. Keep it\n2. Drop it", "3. c\n4. d", "- a\n  - b\n    more\n    1. c\n- [x] d", "1. a\n- b"].map(md);
  const hrefs = text => [...md(text).matchAll(/href="([^"]*)"/g)].map(m => m[1]);
  seen.hrefs = ["See https://a.com/job.", "https://a.com/c, or (https://a.com/d).", "https://a.com/?x=1&y=2; then", "https://a.com/?x&",
    "[x](https://a.com/foo_(bar))", "https://a.com/foo_(bar)!", "https://a.com/v1.2/x"].map(hrefs);
  seen.table = md("| a | b | \n|---|---| \n| 1 | 2 | ");

  process.stdout.write(JSON.stringify(seen), () => process.exit());
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
