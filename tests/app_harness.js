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
  const asked = [], streams = [], posted = [];
  const fetch = async (path, { method = "GET" } = {}) => {
    asked.push(`${method} ${path}`);
    let v = routes[`${method} ${path}`] ?? routes[path];
    if (typeof v === "function") v = await v();
    return { ok: v !== undefined, status: v === undefined ? 404 : 200, headers: { get: k => k === "content-type" ? "json" : null }, json: async () => structuredClone(v ?? {}) };
  };
  const context = vm.createContext({
    document, fetch, console, clearTimeout, AbortController, addEventListener() {}, removeEventListener() {}, setInterval() {}, scrollTo() {},
    setTimeout: (fn, ms) => setTimeout(fn, ms / 200),
    location: { hostname: host, protocol: "http:", hash }, matchMedia: () => ({ matches: false }),
    localStorage: { getItem: k => kept[k] || null, setItem() {} },
    navigator: { serviceWorker: { register: async () => {}, addEventListener() {}, controller: { postMessage: m => posted.push(m) } } },
    EventSource: class { constructor(url) { streams.push(url); } addEventListener() {} close() {} },
  });
  context.window = context;
  vm.runInContext(read("app.js"), context);
  return { run: code => vm.runInContext(code, context), all: s => document.querySelectorAll(s), one: s => document.querySelector(s), asked, streams, posted };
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
    JSON.stringify([{ kind: "mark", at: 0, path, label: "", body: { apply: true }, conflict: { message: "", current: {} } }]) });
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
    JSON.stringify([{ kind: "mark", at: 0, path, label: "", body: { apply: true } }]) });
  await wait(150);
  seen.sent = [back.asked.includes("PUT " + path), back.posted.at(-1)];

  process.stdout.write(JSON.stringify(seen), () => process.exit());
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
