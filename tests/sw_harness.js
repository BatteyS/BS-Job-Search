// Runs ui/sw.js, the phone's copy of the page, in Node against a stand-in Mac
// and a stand-in Cache API, and prints what it saw as JSON for test_ui.py.
// Nothing here touches the network.
//
//     node tests/sw_harness.js ui/sw.js

"use strict";

const fs = require("fs");
const vm = require("vm");

const SOURCE = fs.readFileSync(process.argv[2], "utf-8");
const ORIGIN = "https://mac.example.ts.net:8443";

// ------------------------------------------------------- the Cache API, kept in memory

const stores = new Map();   // cache name -> Map(url -> {body, status, headers})

function key(r) { return typeof r === "string" ? r : r.url; }

class Cache {
  constructor(entries) { this.entries = entries; }
  async match(r) {
    const e = this.entries.get(key(r));
    return e && new Response(e.body, { status: e.status, headers: e.headers });
  }
  async put(r, response) {
    const body = Buffer.from(await response.arrayBuffer());
    this.entries.set(key(r), { body, status: response.status, headers: [...response.headers] });
  }
  async delete(r) { return this.entries.delete(key(r)); }
  async keys() { return [...this.entries.keys()].map(url => ({ url })); }
}

const caches = {
  async open(name) { if (!stores.has(name)) stores.set(name, new Map()); return new Cache(stores.get(name)); },
  async keys() { return [...stores.keys()]; },
  async has(name) { return stores.has(name); },
  async delete(name) { return stores.delete(name); },
};

// ------------------------------------------------------------------ the Mac

const DOC_PATH = /^\/api\/applications\/.+/;
const mac = { drawing: "a1", page: "<title>BS Job Search v1.90</title><body>Job Search</body>", asked: [], down: 0, snapshot: { etag: "s1", answers: { "/api/digests": [] } } };

async function macFetch(input, init = {}) {
  const url = new URL(key(input));
  mac.asked.push(url.pathname + url.search);
  if (mac.down) return new Response("bad gateway", { status: mac.down });
  const p = url.pathname;
  const answer = (body, type, headers = {}) =>
    new Response(body, { status: 200, headers: { "Content-Type": type, ...headers } });
  if (p === "/") return answer(mac.page, "text/html", { ETag: `"${mac.page.length}"` });
  if (p === "/app.js" || p === "/sb-motion.js" || p === "/tokens.css" || p === "/style.css") return answer("code", "text/javascript", { ETag: '"1"' });
  if (p === "/manifest.webmanifest") return answer(`{"drawing": "${mac.drawing}"}`, "application/manifest+json");
  if (p.endsWith(".png")) return answer(`${p.slice(1)} drawn as ${mac.drawing}`, "image/png");
  if (p === "/api/skills") return new Response('{"detail": "not set up"}', { status: 503 });
  if (p === "/api/digests" && mac.digests) return answer(JSON.stringify(mac.digests), "application/json");
  if (DOC_PATH.test(p)) { if (mac.held) await mac.held; return answer("a resume", "text/plain"); }
  if (p === "/api/snapshot" && new Headers(init.headers).get("If-None-Match") === `"${mac.snapshot.etag}"`) return new Response(null, { status: 304 });
  if (p === "/api/snapshot") return answer(JSON.stringify(mac.snapshot), "application/json");
  return new Response("not found", { status: 404 });
}

// --------------------------------------------------------------- a worker

function worker(icons) {
  const listeners = {};
  const told = [];
  const state = { unregistered: false };
  const self = {
    location: { href: ORIGIN + "/sw.js" },
    addEventListener: (type, fn) => { listeners[type] = fn; },
    skipWaiting: async () => {},
    registration: { unregister: async () => { state.unregistered = true; return true; } },
    clients: { claim: async () => {}, matchAll: async () => [{ postMessage: m => told.push(m) }] },
  };
  const script = SOURCE.replace('const ICONS = "";', `const ICONS = "${icons}";`);
  vm.runInContext(script, vm.createContext({
    self, caches, fetch: macFetch, Response, Headers, Request, URL, AbortController,
    setTimeout, clearTimeout, console,
  }));

  async function lifecycle(type, data) {
    const waits = [];
    const event = { data, source: { postMessage: m => told.push(m) }, waitUntil: p => waits.push(p) };
    listeners[type](event);
    await Promise.all(waits);
  }

  // A GET through the worker: what answered, its text, and whether it was the copy's.
  async function get(path) {
    const waits = [];
    let answer = null;
    const event = { request: new Request(ORIGIN + path), waitUntil: p => waits.push(p), respondWith: p => { answer = p; } };
    const before = mac.asked.length;
    listeners.fetch(event);
    if (!answer) return { path, intercepted: false };
    const r = await answer;
    const text = await r.text();
    await Promise.all(waits);
    return { path, intercepted: true, status: r.status, text, asked: mac.asked.slice(before) };
  }

  return { lifecycle, get, told, state };
}

function stored() {
  const out = {};
  for (const [name, entries] of stores) out[name] = [...entries.keys()].map(u => u.slice(ORIGIN.length));
  return out;
}

// ---------------------------------------------------------------- the story

(async () => {
  const seen = {};

  // A phone installs the worker while the icon is drawing a1.
  const first = worker("a1");
  await first.lifecycle("install");
  await first.lifecycle("activate");
  await first.lifecycle("message", { type: "settings", profile: false, documents: false });
  seen.installed = stored();
  seen.icon = await first.get("/favicon.png?v=a1");
  seen.older = await first.get("/favicon.png?v=0ld");
  seen.bare = await first.get("/favicon.png");
  seen.fromIcon = await first.get("/?from=icon");
  seen.wrong = await first.get("/no/such/page");

  // The drawing changes: the server stamps a new worker, which the phone installs.
  mac.drawing = "b2";
  const second = worker("b2");
  await second.lifecycle("install");
  await second.lifecycle("activate");
  seen.redrawn = stored();
  seen.newIcon = await second.get("/favicon.png?v=b2");
  seen.touchIcon = await second.get("/apple-touch-icon.png?v=b2");
  seen.oldIcon = await second.get("/favicon.png?v=a1");
  seen.settings = await (await (await caches.open("bs-job-search-1")).match(ORIGIN + "/__settings")).json();

  // A tick saved on the Mac: the page asks for a fresh copy, which says nothing back.
  mac.snapshot = { etag: "s2", answers: { "/api/digests": [1] } };
  const third = worker("b2");
  await third.lifecycle("message", { type: "refresh", quiet: true });
  seen.afterWrite = { digests: await (await (await caches.open("bs-job-search-1")).match(ORIGIN + "/api/digests")).json(), told: third.told };

  // The Mac is awake but the page on it is not: the proxy in front answers.
  // The first worker saw the Mac answer just now; the second starts afresh.
  seen.ownError = await third.get("/api/skills");
  mac.down = 502;
  seen.proxy = [];
  for (const w of [third, worker("b2")]) {
    for (let i = 0; i < 2; i++) seen.proxy.push(await w.get("/api/digests"));
  }
  seen.proxyNoCopy = await third.get("/api/runs");
  mac.down = 0;

  // Another app is set up at this address: its page, not Job Search's.
  mac.page = "<title>Personal Finance</title>";
  seen.takenOver = await second.get("/");
  seen.afterTakeover = await second.get("/favicon.png?v=b2");
  seen.unregistered = second.state.unregistered;
  seen.told = second.told.map(m => m.type);
  seen.left = stored();

  // The icon opened after a while: the copy answers at once, and the Mac, asked
  // behind it, has something newer.
  stores.clear();
  mac.page = "<title>BS Job Search v1.90</title>";
  mac.snapshot = { etag: "s3", answers: { "/api/digests": [1] } };
  await worker("b2").lifecycle("message", { type: "refresh" });
  mac.digests = [1, 2];
  const opened = worker("b2");
  const copied = await opened.get("/api/digests").catch(e => ({ text: e.message }));
  const held = async url => { const r = await (await caches.open("bs-job-search-1")).match(ORIGIN + url); return r ? r.text() : null; };
  seen.newer = { shown: copied.text, kept: await held("/api/digests"), told: opened.told };

  // Documents are switched on, and while they download the profile files off.
  const PROFILE = "/api/profile/content/master.md";
  mac.snapshot = { etag: "s4", answers: { [PROFILE]: "made-up facts", "/api/applications": { folders: [
    { company: "Acme", files: [{ name: "a.txt", viewable: true, modified: new Date().toISOString().slice(0, 10), size: 1 }] }] } } };
  let letGo;
  mac.held = new Promise(r => { letGo = r; });
  const switched = worker("b2");
  const on = switched.lifecycle("message", { type: "settings", profile: true, documents: true });
  await new Promise(r => setTimeout(r, 30));
  const off = switched.lifecycle("message", { type: "settings", profile: false, documents: true });
  await new Promise(r => setTimeout(r, 30));
  letGo();
  await Promise.all([on, off]);
  seen.switchedOff = { settings: JSON.parse(await held("/__settings")), profile: await held(PROFILE), applications: await held("/api/applications") !== null };

  // Documents on, with one filed today and one long ago; then off; then forget.
  const listed = (name, modified) => ({ name, viewable: true, modified, size: 1 });
  mac.held = null;
  mac.snapshot = { etag: "s5", answers: { "/api/applications": { folders: [
    { company: "Acme", files: [listed("new.pdf", new Date().toISOString().slice(0, 10)), listed("old.pdf", "2020-01-01")] }] } } };
  const keeper = worker("b2");
  seen.documents = [];
  for (const m of [{ type: "settings", documents: true }, { type: "settings", documents: false }, { type: "settings", documents: true }, { type: "forget" }]) {
    await keeper.lifecycle("message", m);
    seen.documents.push(stored()["bs-job-search-docs"] || null);
  }
  seen.forgotten = [stored(), keeper.state.unregistered];

  process.stdout.write(JSON.stringify(seen));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
