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
    else if (k === "type") { this.type = v; if (v === "checkbox" && !this.value) this.value = "on"; }   // as a browser has it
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
  before(...nodes) { this.parent.put(this.parent.kids.indexOf(this), nodes); }
  after(...nodes) { this.parent.put(this.parent.kids.indexOf(this) + 1, nodes); }
  replaceChildren(...nodes) { this.kids = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.kids = this.parent.kids.filter(n => n !== this); this.parent = null; }
  get childNodes() { return this.kids; }
  get firstElementChild() { return this.kids.find(n => n.kids); }
  get nextElementSibling() { const k = this.parent.kids; return k.slice(k.indexOf(this) + 1).find(n => n.kids) || null; }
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
  focus() {}
  blur() {}
  click() { this.on.click({ target: this, currentTarget: this, preventDefault() {} }); }
  getBoundingClientRect() { return { top: 0 }; }
}

// A page opened at `host`. `routes` answers "METHOD /path", or the path for a
// GET: a value, a number for an error's status, or a function that may throw as
// fetch does.
function open(host, hash, routes, kept = {}, html = read("index.html")) {
  const document = new Node("document");
  let at = document;
  for (const [, end, tag, attrs] of html.matchAll(/<(\/?)([a-z][a-z0-9]*)([^>]*)>/g)) {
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
    if (typeof v === "number") return { ok: false, status: v, statusText: "Bad Gateway", headers: { get: () => null }, json: async () => { throw new Error("not json"); } };
    return { ok: v !== undefined, status: v === undefined ? 404 : 200, headers: { get: k => k === "content-type" ? "json" : null }, json: async () => structuredClone(v ?? {}) };
  };
  const context = vm.createContext({
    document, fetch, console, clearTimeout, AbortController, addEventListener: (type, fn) => { heard[type] = fn; }, removeEventListener() {}, setInterval() {}, clearInterval() {}, scrollTo() {},
    setTimeout: (fn, ms) => setTimeout(fn, ms / 200),
    location: Object.assign(host.endsWith(".ts.net") ? { hostname: host, protocol: "https:", origin: `https://${host}:8443`, hash } : { hostname: host, protocol: "http:", origin: `http://${host}`, hash }, { replace(url) { this.hash = url; } }), matchMedia: () => ({ matches: false }),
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
  const clicks = open("127.0.0.1", "#digests", { ...routes, ["PUT " + path]: () => { marks.push(1); return { date: "2026-02-02" }; } });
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

  // A phone's saved page from before the skip link, with today's app.js.
  const old = open("mac.example", "#digests", routes, {}, read("index.html").replace(/<a class="skip-link"[^>]*>[^<]*<\/a>/, ""));
  await wait();
  seen.oldPage = [old.one(".skip-link"), rows(old, "#digest-list").length];

  const md = text => mac.run(`markdown(${JSON.stringify(text)})`);
  seen.lists = ["Pick one:\n1. Keep it\n2. Drop it", "3. c\n4. d", "- a\n  - b\n    more\n    1. c\n- [x] d", "1. a\n- b", "- one\u2028two"].map(md);
  const hrefs = text => [...md(text).matchAll(/href="([^"]*)"/g)].map(m => m[1]);
  seen.hrefs = ["See https://a.com/job.", "https://a.com/c, or (https://a.com/d).", "https://a.com/?x=1&y=2; then", "https://a.com/?x&",
    "[x](https://a.com/foo_(bar))", "https://a.com/foo_(bar)!", "https://a.com/v1.2/x"].map(hrefs);
  seen.table = md("| a | b | \n|---|---| \n| 1 | 2 | ");
  // Two pieces of code with stars on one line, and bold around a piece of code.
  seen.code = ["Covers `profile/**` and `content/**`.", "**Use `a` now**, not `*b*` <0>"].map(md);

  // An edit that changes every place where the text stands, and one that does not.
  seen.editCards = [true, false].map(all => mac.run(`cardView("r1", { card_kind: "permission", tool: "Edit", guard: true, file: "f", input: { old_string: "x", new_string: "y", replace_all: ${all} } })`)
    .querySelectorAll(".label").map(n => n.textContent));

  // The Profile tab opened before Set up has run: then its files are written.
  let written = false;
  const fresh = open("127.0.0.1", "#profile", { ...routes, "/api/profile": () => [{ path: "a.md", exists: written, about: "facts" }] });
  await wait();
  const fileItem = () => { const b = fresh.one("#profile-list .item"); return [b.textContent, !!b.disabled]; };
  seen.written = [fileItem()];
  written = true;
  fresh.run('attachRun({ id: "r1", kind: "claude", name: "setup", status: "running", started: 1 }, true)');
  await wait();
  seen.written.push(fileItem());

  // Only the proxy answers a tick, first one made now, then one that waited here.
  const proxied = { ...routes, "/api/health": { started: 1 }, ["PUT " + path]: 502 };
  const ticked = open("mac.example", "#digests", proxied);
  await wait();
  const tickBox = ticked.one(".entry").querySelectorAll("input")[0];
  tickBox.checked = true; tickBox.onchange(); await wait();
  const queue = p => p.run("outbox.map(o => [o.path, !!o.conflict])").map(o => [...o]);
  seen.proxied = [tickBox.checked, queue(ticked), ticked.one(".entry").classList.contains("waiting")];
  const waited = open("mac.example", "#digests", proxied, { "bs-job-search.outbox": JSON.stringify([{ id: "a", ...away(1) }]) });
  await wait(100);
  seen.proxied.push(waited.asked.includes("PUT " + path), queue(waited));

  // Runs opened with one skill working, and an ended one that is read late.
  const turns = ["running", "idle", "done"].map((status, i) => ({ i, kind: "status", status }));
  let lateRun;
  const pair = open("127.0.0.1", "#runs", { ...routes,
    "/api/runs": [{ id: "new", kind: "claude", name: "scan", status: "running", started: 2 }, { id: "old", kind: "claude", name: "setup", status: "done", started: 1 }],
    "/api/runs/new": { status: "running", output: [] },
    "/api/runs/old": () => new Promise(r => { lateRun = () => r({ status: "done", output: turns }); }) });
  await wait(); lateRun(); await wait();
  const skillState = () => [(pair.one("#run-active") || { textContent: null }).textContent, !!pair.one("#run-commands .skill").disabled];
  seen.stillWorking = [skillState()];
  pair.sources.at(-1).on.done({ data: "done" }); await wait();
  seen.stillWorking.push(skillState());

  // Runs opened while the Mac is away, which then answers. Then a blip, with a
  // posting half typed in the list.
  let up = false;
  const reached = value => () => { if (!up) throw new Error("away"); return value; };
  const nap = open("mac.example", "#runs", { ...routes, "/api/health": reached({ started: 1 }), "/api/commands": reached(routes["/api/commands"]),
    "/api/skills": [{ name: "tailor", label: "Tailor", about: "", needs: "text" }], "/api/runs": [], "/api/claude/runs": [] });
  await wait();
  const list = () => nap.one("#run-commands").textContent;
  seen.napped = [list().includes("away")];
  up = true; nap.run("heartbeat()"); await wait();
  seen.napped.push(list().includes("away"), list().includes("Tailor"));
  nap.one("#run-commands .skill")?.onclick();
  const posting = nap.one("#run-commands textarea");
  if (posting) posting.value = "half a posting";
  up = false; nap.run("heartbeat()"); await wait();
  up = true; nap.run("heartbeat()"); await wait();
  seen.napped.push(nap.run("serverGone"), nap.one("#run-commands textarea")?.value);

  // A note the page could not take, on the Mac itself, and the same blip; then
  // the note is saved, and what waited is redrawn once a field is left.
  let there = true;
  const answers = value => () => { if (!there) throw new Error("away"); return value; };
  const noted = open("127.0.0.1", "#applications", { ...routes, "/api/health": answers({ started: 1 }), "/api/applications": answers(listing),
    "PUT /api/applications/status": answers({ ...listing, folders: [{ ...listing.folders[0], roles: [{ ...role, note: "call back Friday" }] }] }) });
  await wait(); noted.run("heartbeat()"); await wait();
  const noteBox = () => noted.one("#app-view .note"), reads = () => noted.asked.filter(a => a === "GET /api/applications").length;
  there = false; noted.run("heartbeat()"); await wait(100);
  noteBox().value = "call back Friday"; noteBox().onblur(); await wait();
  there = true; noted.run("heartbeat()"); await wait(100);
  seen.unsavedNote = [noted.run("serverGone"), noteBox().value, reads()];
  noteBox().onblur(); await wait();
  noted.document.on.focusout({ target: noteBox() }); await wait();
  seen.unsavedNote.push(reads());

  // Setup's copy box, filled in while the check it started is under way; then
  // Check now, whose answer is drawn.
  let checked;
  const copy = { layout: "linked", about: "", branch: "main", identity: true, checked: 0,
    backup: { remote: true, url: "x", changes: ["a"], unpushed: 0, other: [], blocked: [] } };
  const setup = open("127.0.0.1", "#setup", { ...routes, "/api/setup": { files: [], ready: false }, "/api/copy": copy,
    "POST /api/copy/check": () => new Promise(r => { checked = () => r({ ...copy, checked: Date.now() / 1000 }); }) });
  await wait();
  const label = () => setup.one("#copy input");
  label().value = "new stories";
  checked(); await wait();
  seen.copyBox = [label().value];
  setup.all("#copy button").find(b => b.textContent === "Check now").click();
  await wait(); checked(); await wait();
  seen.copyBox.push(label().value, setup.one("#copy").textContent.includes("Checked just now"));

  // Setup's gold buttons, with every one of them on the page: each step taken shows the next.
  const checks = { checks: [{ group: "latex", what: "LaTeX", status: "MISSING" }], keys: [], latex_install: true };
  const offered = { ...copy, checked: Date.now() / 1000, template: { behind: 2, unit: "updates" } };
  seen.gold = [];
  for (const [ready, available, more] of [[false, true, { restart: true }], [false, true, {}], [true, true, {}], [true, true, { branch: null }],
    [true, true, { template: { behind: 0 } }], [false, false, { template: { behind: 0 } }]]) {
    const p = open("127.0.0.1", "#setup", { ...routes, "/api/setup": { files: [], ready }, "/api/copy": { ...offered, ...more }, "/api/setup/checks": checks,
      "/api/phone": {}, "/api/claude/status": { available, install: "x" }, "/api/health": { restart: true } });
    await wait(120);
    const buttons = p.all("#setup-view button").filter(b => !b.classList.contains("small") || b.textContent === "Restart now");
    seen.gold.push([buttons.filter(b => b.classList.contains("primary")).map(b => b.textContent), buttons.length]);
  }

  // A tick, then a reason, that the page refuses.
  const full = open("127.0.0.1", "#digests", { ...routes, ["PUT " + path]: 500 });
  await wait();
  const [fullApply, fullSkip, fullWhy] = full.one(".entry").querySelectorAll("input");
  fullApply.checked = true; fullApply.onchange(); await wait();
  fullWhy.value = "too far"; fullWhy.onblur(); await wait();
  seen.notSaved = [fullApply.checked, fullSkip.checked, fullWhy.value];

  // A run ends while a digest is open: what the run wrote in it is drawn.
  full.asked.length = 0;
  full.run('attachRun({ id: "r1", kind: "claude", name: "tailor", status: "done", started: 1 }, false)'); await wait();
  seen.digestAgain = full.asked.includes("GET /api/digests/2026-02-02");

  // A status and a date changed by key: the first value on the way is not saved,
  // the one there on leaving is. A press saves at once. The focus stays in the row.
  const sent = [], steps = { ...listing, statuses: ["applied", "heard back"] };
  const moved = { ...role, status: "applied", since: "2026-02-02", history: [{ date: "2026-02-02", status: "applied" }], moves: ["heard back"] };
  const row = r => ({ ...steps, folders: [{ ...steps.folders[0], roles: [r] }] });
  let now = role;
  const keyed = open("127.0.0.1", "#applications", { ...routes, "/api/applications": () => row(now),
    "PUT /api/applications/status": body => { const { status, date, undo } = JSON.parse(body); sent.push(status || date); now = undo ? role : moved; return row(now); } });
  await wait();
  const box2 = s => keyed.one("#app-view " + s);
  const type = async (s, ...values) => {
    keyed.document.activeElement = box2(s);
    for (const v of values) { box2(s).onkeydown?.({ key: "x" }); box2(s).value = v; box2(s).onchange(); await wait(); }
  };
  const { focus, blur } = Node.prototype;
  Node.prototype.blur = function () { keyed.document.activeElement = null; };
  Node.prototype.focus = function () { keyed.document.activeElement = this; };
  await type("select", "applied", "heard back");
  seen.keyed = [[...sent]];
  box2(".note").value = "half typed";
  box2("select").onblur?.(); await wait();
  seen.keyed.push([...sent], keyed.document.activeElement === box2("select"), box2(".note").value);
  await type("[type=\"date\"]", "0001-01-05", "2026-01-15");
  box2("[type=\"date\"]").onkeydown?.({ key: "Enter" }); await wait();
  box2("select").onpointerdown?.(); box2("select").value = "heard back"; box2("select").onchange(); await wait();
  seen.keyed.push([...sent]);

  // Picked by pointer, a status or an Undo leaves the focus free, so the page
  // redraws. One changed by key is saved when the page closes.
  const redraws = async () => { keyed.asked.length = 0; keyed.run('refreshSoon("applications")'); await wait(); return keyed.asked.length; };
  box2(".note").value = ""; box2(".note").onblur();
  keyed.document.activeElement = box2("select"); box2("select").onpointerdown(); box2("select").value = "heard back"; box2("select").onchange(); await wait();
  seen.pointed = [await redraws()];
  const undo = keyed.all("#app-view button").at(-1);     // the only change: it takes its button along
  keyed.document.activeElement = undo; undo.on.click({ detail: 1 }); await wait();
  seen.pointed.push(await redraws());
  sent.length = 0;
  await type("select", "heard back");
  seen.closed = [[...sent]];
  keyed.heard.pagehide?.(); await wait();
  seen.closed.push(sent);
  Object.assign(Node.prototype, { focus, blur });

  // One application on a server that keeps its history, as the tracker does: a
  // change made on another last line than the one there is refused. `hold` keeps
  // the answers back until answer() lets the oldest one go. While `away` nothing
  // arrives or is answered, until the page gives up.
  const tracked = async (days, note = "", host = "127.0.0.1") => {
    const order = ["applied", "heard back", "interviewing", "offer"], t = { hold: false, refuse: false, asked: [], waiting: [] };
    let history = days.map((date, i) => ({ date, status: order[i] })), kept = note;
    const last = () => history.at(-1) || { date: "", status: "" };
    const state = () => ({ ...listing, statuses: order, stage: Object.fromEntries(order.map((x, i) => [x, i + 1])),
      folders: [{ ...listing.folders[0], roles: [{ ...role, history, note: kept, status: last().status || null, since: last().date || null, moves: order.slice(history.length) }] }] });
    const put = async text => {
      const c = JSON.parse(text);
      if (t.away) await new Promise(() => {});
      t.asked.push(c.undo ? "undo" : c.status || c.date || "note " + c.note);
      const refused = t.refuse || c.expect_last !== `${last().date} ${last().status}`.trim();
      if (!refused) {
        if (c.undo) history = history.slice(0, -1);
        if (c.status) history = [...history, { date: c.date || listing.today, status: c.status }];
        else if (c.date) history = [...history.slice(0, -1), { ...last(), date: c.date }];
        if ("note" in c) kept = c.note.trim();
      }
      const said = refused ? 500 : structuredClone(state());
      if (t.hold) await new Promise(r => t.waiting.push(r));
      if (t.lost) throw new Error("Failed to fetch");
      return said;
    };
    const page = open(host, "#applications", { ...routes, "/api/health": { started: 1 }, "/api/applications": state, "PUT /api/applications/status": put });
    await wait();
    const at = s => page.one("#app-view " + s);
    return Object.assign(t, { page, at, answer: async () => { t.waiting.shift()?.(); await wait(); }, held: () => history.map(h => `${h.date} ${h.status}`), note: () => kept,
      undo: () => page.all("#app-view button").find(b => b.textContent === "Undo"),
      go: s => { page.document.activeElement = at(s); },
      key: (s, value) => { const f = at(s); f.onkeydown({ key: "x" }); f.value = value; f.oninput?.(); f.onchange?.(); },
      leave: async s => { page.document.activeElement = null; at(s).onblur(); await wait(); } });
  };
  Node.prototype.blur = function () { this.onblur?.(); };
  const DATE = "[type=\"date\"]", early = ["2026-01-05", "2026-01-10", "2026-01-15", "2026-01-20"];

  // A date typed, then a click in the same field; a status by key, then the
  // same; a date by Enter and then Tab. Each is saved once.
  seen.clickedAgain = [];
  for (const [s, value] of [[DATE, "2026-01-08"], ["select", "heard back"]]) {
    const t = await tracked(early.slice(0, 1));
    t.go(s); t.key(s, value); t.at(s).onpointerdown(); await t.leave(s);
    seen.clickedAgain.push(t.asked);
  }
  const entered = await tracked(early.slice(0, 1));
  entered.hold = true; entered.go(DATE); entered.key(DATE, "2026-01-08");
  entered.at(DATE).onkeydown({ key: "Enter" }); entered.at(DATE).onkeydown({ key: "Tab" }); await entered.leave(DATE);
  seen.clickedAgain.push(entered.asked);

  // Safari says "change" for a date only after the field is left, and not at
  // all when the page closes: "input" is what tells that it was typed.
  seen.safari = [];
  for (const closes of [false, true]) {
    const t = await tracked(early.slice(0, 1)), f = t.at(DATE);
    t.go(DATE); f.onkeydown({ key: "8" }); f.value = "2026-01-08"; f.on.input();
    if (closes) t.page.heard.pagehide(); else { f.onblur(); f.onchange(); }
    await wait();
    seen.safari.push(t.asked);
  }

  // A phone whose Mac is away: the page gives up on the status, which waits on
  // the phone, just before the Mac is back. The note made on it stays behind it.
  const onPhone = await tracked(early.slice(0, 1), "", "mac.example.ts.net");
  onPhone.away = true; onPhone.go("select"); onPhone.key("select", "heard back"); onPhone.leave("select"); await wait(5);
  onPhone.at(".note").value = "call Friday"; onPhone.leave(".note"); await wait(5);
  onPhone.away = false; await wait(200); onPhone.page.run("replaySoon(0)"); await wait();
  seen.phoneOrder = [onPhone.asked, onPhone.held().map(h => h.slice(11)), onPhone.note(), onPhone.page.run("outbox.length")];

  // A status by key, then a date: the answer comes while the date is typed.
  const slowly = await tracked(early.slice(0, 1));
  slowly.hold = true; slowly.go("select"); slowly.key("select", "heard back"); await slowly.leave("select");
  const dateBox = slowly.at(DATE);
  slowly.go(DATE); slowly.key(DATE, "0002-02-01");
  await slowly.answer();
  seen.typedOn = [slowly.at(DATE) === dateBox, slowly.at(DATE).value];
  slowly.hold = false; slowly.key(DATE, "2026-02-01"); await slowly.leave(DATE);
  seen.typedOn.push(slowly.held(), slowly.at(".app-row").classList.contains("unsaved"));

  // A date only passed through on the way keeps the day the answer gives it.
  const passed = await tracked(early.slice(0, 1));
  passed.hold = true; passed.go("select"); passed.key("select", "heard back"); await passed.leave("select");
  passed.go(DATE); passed.at(DATE).onkeydown({ key: "Tab" });
  await passed.answer(); passed.hold = false; await passed.leave(DATE);
  seen.typedOn.push(passed.held().at(-1), passed.at(DATE).value);

  // The applications read again while a date is typed: the answer leaves it.
  const reread = await tracked(early.slice(0, 1));
  reread.page.run("loadApplications()"); reread.go(DATE); reread.key(DATE, "2026-01-08"); await wait();
  seen.typedOn.push(reread.at(DATE).value);

  // A status by key, then a click on Undo, answered while the button is down;
  // and one so quick that the status is not answered yet.
  seen.undone = [];
  for (const quick of [false, true]) {
    const t = await tracked(early.slice(0, 2));
    t.hold = true; t.go("select"); t.key("select", "interviewing");
    const button = t.undo();
    t.page.heard.pointerdown?.({ button: 0, target: button }); await t.leave("select");
    if (!quick) await t.answer();
    const there = t.undo() === button;
    t.page.heard.pointerup?.({}); if (there) button.on.click({ detail: 1 }); await wait();
    const once = t.asked.length;
    await t.answer(); await t.answer();
    seen.undone.push([there, once, t.held()]);
  }

  // Enter held on Undo: the browser clicks again for each repeat not prevented.
  const heldDown = await tracked(early);
  Node.prototype.focus = function () { heldDown.page.document.activeElement = this; };
  heldDown.page.document.activeElement = heldDown.undo();
  for (let i = 0; i < 6; i++) {
    const button = heldDown.page.document.activeElement;
    let stopped = false;
    button?.on?.keydown?.({ key: "Enter", repeat: i > 0, preventDefault() { stopped = true; } });
    if (!stopped && button === heldDown.undo()) button.on.click({ detail: 0 });
    await wait();
  }
  let tabStopped = false;
  heldDown.undo().on.keydown({ key: "Tab", repeat: true, preventDefault() { tabStopped = true; } });
  seen.heldUndo = [heldDown.held().length, tabStopped];
  Node.prototype.focus = focus;

  // A note with a space more at its end, then a status.
  const spaced = await tracked(early.slice(0, 1), "old");
  spaced.at(".note").value = "old "; await spaced.leave(".note");
  spaced.go("select"); spaced.key("select", "heard back"); await spaced.leave("select");
  seen.spaced = [spaced.asked, spaced.at(".app-row").classList.contains("unsaved")];

  // A first status by key opens the date, where Tab then goes.
  const firstOne = await tracked([]);
  seen.firstStatus = [!!firstOne.at(DATE).disabled];
  firstOne.go("select"); firstOne.key("select", "applied");
  seen.firstStatus.push(!!firstOne.at(DATE).disabled);
  await firstOne.leave("select"); firstOne.go(DATE); firstOne.key(DATE, "2026-01-08"); await firstOne.leave(DATE);
  seen.firstStatus.push(firstOne.held());

  // The page closes with a date typed and the status before it not answered.
  const closing = await tracked(early.slice(0, 1));
  closing.hold = true; closing.go("select"); closing.key("select", "heard back"); await closing.leave("select");
  closing.go(DATE); closing.key(DATE, "2026-02-01"); closing.page.heard.pagehide(); await wait();
  seen.closing = [closing.asked, closing.held()];
  await closing.answer(); await closing.answer(); await closing.leave(DATE);
  seen.closing.push(closing.asked.length);

  // The same where the browser first gives up on the answer to the status.
  const cut = await tracked(early.slice(0, 1));
  cut.hold = cut.lost = true; cut.go("select"); cut.key("select", "heard back"); await cut.leave("select");
  cut.go(DATE); cut.key(DATE, "2026-02-01"); await cut.answer(); cut.page.heard.pagehide(); await wait();
  seen.closing.push(cut.held());

  // A refused status: the date typed for it is not given to the one before, the
  // error is shown, and the note made after it is still saved.
  const no = await tracked(early.slice(0, 1));
  no.hold = no.refuse = true; no.go("select"); no.key("select", "heard back"); await no.leave("select");
  no.refuse = false; no.go(DATE); no.key(DATE, "2026-02-01"); await no.leave(DATE);
  no.at(".note").value = "call back"; await no.leave(".note");
  await no.answer(); await no.answer(); await no.answer();
  seen.refusedFirst = [no.asked, no.held(), no.at("select").value, no.page.one("#status").classList.contains("err")];
  Object.assign(Node.prototype, { focus, blur });

  // The Applications tab drawn again on a phone, with a PDF open and the list
  // unfolded: both stay, and a changed PDF is read again.
  const pdfs = mtime => ({ ...listing, folders: [{ ...listing.folders[0], files: [{ ...doc("cv.pdf"), mtime }] }] });
  let mtime = 1;
  const reading = open("127.0.0.1", "#applications", { ...routes, "/api/health": { started: 1 }, "/api/applications": () => pdfs(mtime) });
  await wait();
  reading.run('NARROW.matches = true; openApplication("Acme"); setSide("applications", true)');
  const frame = reading.one("#app-view iframe");
  const drawnAgain = async () => { reading.run("loadApplications()"); await wait(); return reading.one("#app-view iframe") === frame; };
  seen.redrawn = [frame.getAttribute("title"), await drawnAgain(), reading.one("#tab-applications").classList.contains("side-open"), reading.all("#app-view h2").length];
  mtime = 2;      // built again on the same day, as long as before
  seen.redrawn.push(await drawnAgain());

  // A second click on a skill, and on a past run, opens no second form.
  const twice = open("127.0.0.1", "#runs", { ...routes, "/api/runs": [], "/api/skills": [{ name: "tailor", label: "Tailor", about: "", needs: "text" }] });
  await wait();
  for (const b of [twice.one("#run-commands .skill"), twice.all("#run-commands .item").at(-1)]) { b.onclick(); b.onclick(); }
  seen.forms = twice.all(".skill-form").length;

  // A restart that takes over ten minutes, after which the page is started by hand.
  let started = 1;
  const late10 = open("127.0.0.1", "#digests", { ...routes, "/api/health": () => ({ started }), "POST /api/restart": {} });
  await wait();
  late10.run("var reloads = 0, now = Date.now; location.reload = () => { reloads++; }; restartPage()"); await wait(1);
  late10.run("Date.now = () => now() + 11 * 60 * 1000"); await wait();
  started = 2; late10.run("heartbeat()"); await wait();
  seen.lateRestart = late10.run("reloads");

  // Update by itself: a check that brought updates in restarts a page just opened, and
  // only asks on one where somebody is typing, a run is working, or that cannot restart.
  const copyAs = more => ({ layout: "clone", about: "", branch: "main", identity: true, checked: null, auto: true, auto_stopped: null, restart: false, template: { behind: 0, version: "v1.1", notes: [], blocked: [], conflicts: [] }, backup: null, ...more });
  const updated = { ok: true, message: "Brought in 1 update.", changed: ["ui/core.py"], reload: true };
  seen.byItself = [];
  for (const [health, typing, idle] of [[{ restart: true }], [{ restart: true }, true], [{ restart: true, working: true }], [{ restart: false }], [{ restart: true }, false, true]]) {
    let go;
    const p = open("127.0.0.1", "#digests", { ...routes, "/api/runs": idle ? [{ id: "k", name: "job-scan", status: "idle", started: 1 }] : [], "/api/health": { started: 1, ...health }, "/api/copy": copyAs({}), "POST /api/restart": {},
      "POST /api/copy/check": () => new Promise(r => { go = () => r(copyAs({ restart: true, updated })); }) });
    await wait();
    if (typing) { const t = new Node("textarea"); t.value = "half a sentence"; p.one("body").append(t); }
    go(); await wait();
    seen.byItself.push([p.asked.includes("POST /api/restart"), p.one("#copy-note").textContent]);
  }
  // A page opened later, on a server still running the code from before, starts it again too.
  const since = open("127.0.0.1", "#digests", { ...routes, "/api/runs": [], "/api/health": { started: 1, restart: true }, "/api/copy": copyAs({ restart: true, checked: Date.now() / 1000 }), "POST /api/restart": {} });
  await wait();
  seen.byItself.push([since.asked.includes("POST /api/restart"), since.one("#copy-note").textContent]);

  // Another tab's restart: a tab with text typed in it keeps it, one without is reloaded.
  seen.otherTab = [];
  for (const text of ["half a posting", ""]) {
    let started = 1;
    const tab = open("127.0.0.1", "#digests", { ...routes, "/api/health": () => ({ started }) });
    await wait();
    const t = new Node("textarea"); t.value = text; tab.one("body").append(t);
    tab.run("var reloads = 0; location.reload = () => { reloads++; }");
    started = 2; tab.run("heartbeat()"); await wait();
    seen.otherTab.push([tab.run("reloads"), !!tab.one("#server-banner")]);
  }
  let flipped = copyAs({});
  const flip = open("127.0.0.1", "#digests", { ...routes, "/api/health": { started: 1 }, "/api/copy": copyAs({ auto: false, checked: Date.now() / 1000 }), "PUT /api/copy/auto": body => copyAs({ auto: JSON.parse(body).on, checked: Date.now() / 1000 }), "POST /api/copy/check": () => flipped, "/api/setup": { files: [], ready: false } });
  await wait();
  const sw = flip.run(`var row = autoRow({ ...copyState }); row`).querySelector("input");
  seen.flip = [sw.checked]; sw.checked = true; sw.onchange(); await wait();
  seen.flip.push(flip.asked.filter(a => /copy\/(auto|check)/.test(a)));
  // A quiet check redraws the box although the switch is in it; Check now says what came in.
  flip.run("showTab('setup')"); await wait();
  flip.run(`showCopy(${JSON.stringify(copyAs({ auto_stopped: "README.md is in the way." }))}, true)`);
  seen.flip.push(flip.one("#copy").textContent.includes("README.md is in the way."));
  flipped = copyAs({ updated });
  flip.run('copyAct(document.querySelector("#copy button"), "/api/copy/check", "POST")'); await wait();
  seen.flip.push(flip.one("#copy .copy-result").textContent.includes("Brought in 1 update."));
  seen.flip.push(flip.run('autoRow({ auto: true, auto_stopped: "README.md is in the way.", branch: "main" })').textContent.includes("It did not finish by itself. README.md is in the way."));

  // Where to run a command, as the server says it; and by an older server.
  seen.where = [{ install: "x" }, { login: "x" }, { plan: "free", login: "x" }].flatMap(s => ["PowerShell", undefined]
    .map(where => mac.run(`claudeView(${JSON.stringify({ ...s, where })})`).map(n => n.textContent).join(" ").match(/PowerShell|Terminal on the Mac/)?.[0]));

  process.stdout.write(JSON.stringify(seen), () => process.exit());
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
