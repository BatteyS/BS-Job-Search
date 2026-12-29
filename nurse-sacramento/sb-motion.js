// SB motion: what sb.css cannot do alone when a page changes. Every page links it in <head>, after the
// stylesheets and without defer or async, so that it runs before the page is drawn:
//   <script src="sb-motion.js"></script>
// - Arriving: a page that no view transition brings in fades in by itself. From another address, a sign-in or a
//   new tab the whole page fades; from this address only <main> rises.
// - Leaving for another address: the page fades out, then goes. A link or form of this address that ends elsewhere
//   (sign-in, sign-out) says so with data-leaves. In a script: sbMotion.leave(url).
// - Pages that are tabs: between two links of .site-nav, <main> slides the way the tabs run. The page says where it
//   is with aria-current="page" there.
// - Tabs inside one page: sbMotion.slideTo(back, draw), below.
// - A page that its own script fills has <html data-late> too and calls sbMotion.drawn() when the content is there:
//   the arrival waits for that, 1.5 seconds at most, so that it does not play on an empty page.
// A page without <html data-motion> (seanbattey.com, which has page changes of its own) gets the first two only.
// Needs no inline script or style. If it does not load, every link still works. A tap always counts, a reload plays
// nothing, and nothing moves under prefers-reduced-motion or in a frame (a split view).
(() => {
  const root = document.documentElement;
  const kit = root.hasAttribute("data-motion");
  const less = matchMedia("(prefers-reduced-motion: reduce)");
  const touch = matchMedia("(pointer: coarse)");
  const calm = () => less.matches || window !== window.top;
  const clear = () => root.classList.remove("slide-forward", "slide-back", "slide-live", "sb-arrive", "sb-enter", "sb-late", "sb-late-all");
  // The kit's timings; the numbers here count only where a page has an older tokens.css.
  const times = { short: "200ms", long: "380ms", wait: "80ms", ease: "cubic-bezier(0.2, 0.8, 0.2, 1)" };
  const motion = (name) => getComputedStyle(root).getPropertyValue(`--motion-${name}`).trim() || times[name];
  const time = (name) => parseFloat(motion(name)) * (motion(name).endsWith("ms") ? 1 : 1000);

  // The two arrivals without a view transition, in sb.css's layer, so that an app's own CSS wins here too. The slides
  // are sb.css's own; like them, <main> may not make the page scroll.
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(`@layer sb { @media (prefers-reduced-motion: no-preference) {
    .sb-late-all, .sb-late main { opacity: 0; }
    .sb-enter { animation: sb-enter var(--motion-long, ${times.long}) var(--motion-ease, ${times.ease}) backwards; }
    .sb-arrive { overflow: auto; scroll-padding-top: 12px; overflow-anchor: none; }
    .sb-arrive body { overflow: clip; }
    .sb-arrive:not(.slide-forward, .slide-back) main { animation: sb-arrive var(--motion-long, ${times.long}) var(--motion-ease, ${times.ease}) backwards; }
    @keyframes sb-enter { from { opacity: 0; } }
    @keyframes sb-arrive { from { opacity: 0; transform: translateY(12px); } }
  } }`);
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];

  // ---------- pages that are tabs ----------
  const NOTE = "sb-motion"; // left by the page that goes, read by the page that comes
  const path = (url) => { const u = new URL(url, location.href); return u.origin === location.origin ? u.pathname : null; };

  function wayTo(url, type) {
    const tabs = [...document.querySelectorAll(".site-nav a[href]")];
    const order = [...new Set(tabs.map((a) => path(a.href)))];
    const current = tabs.find((a) => a.getAttribute("aria-current") === "page");
    // Back and Forward slide only between the tabs' own pages: a page below a tab may have been opened from another one.
    const from = type === "traverse" ? order.indexOf(location.pathname) : current ? order.indexOf(path(current.href)) : -1;
    const to = order.indexOf(path(url));
    return from < 0 || to < 0 || from === to ? "" : to < from ? "slide-back" : "slide-forward";
  }
  // `unseen`: a page that sends the visitor on before they saw it hands its arrival on to the next one.
  const unseen = (type) => !shown || (type === "replace" && (root.classList.contains("sb-enter") || root.classList.contains("sb-late-all")));
  function leaveNote(url, type, unseen) {
    const way = kit ? wayTo(url, type) : "";
    try { sessionStorage.setItem(NOTE, JSON.stringify({ way, at: Date.now(), unseen })); } catch {}
    return way;
  }
  function takeNote() {
    try {
      const note = JSON.parse(sessionStorage.getItem(NOTE));
      sessionStorage.removeItem(NOTE);
      return note && Date.now() - note.at < 10000 ? note : null;
    } catch { return null; }
  }

  const quiet = (transition) => { for (const end of ["ready", "finished"]) transition[end].catch(() => {}); }; // cut short: no fault

  let going = 0; // the timer of a leaving fade, below

  // ---------- arriving ----------
  let change = null; // the view transition that slides this page in
  let last = null;   // the newest slide inside this page
  let shown = false;
  let kept = false;  // the browser kept this page in memory and shows it again
  let late = root.hasAttribute("data-late");
  let land = null;   // the arrival that waits for the content

  function arrive(transition) {
    clear();
    change = null;
    shown = true;
    if (transition) quiet(transition);
    const back = kept;
    kept = false;
    const note = takeNote();
    if (calm()) return;
    const came = window.navigation && navigation.activation;
    if (transition && (late || (note && note.unseen))) transition.skipTransition();
    else if (transition) {
      if (!kit || !note || !note.way) return; // sb.css, or the site's own styles, bring the page in
      root.classList.add(note.way, "slide-live");
      change = transition;
      transition.finished.catch(() => {}).then(() => { if (change === transition) { change = null; clear(); } });
      return;
    }
    const how = came ? came.navigationType : performance.getEntriesByType("navigation")[0]?.type;
    if (how === "reload") return;
    // The browser knows best whether the last page was of this address; a note may be older than a visit elsewhere.
    const inside = (!came || came.from) && (note ? !note.unseen : came && how !== "replace");
    // Back or Forward without a view transition is most likely a swipe: the browser has moved the page already. From
    // another address nothing tells a swipe from the button, so there a touch screen counts as a swipe.
    const again = back || how === "traverse" || how === "back_forward";
    if (again && !transition && !late && "onpagereveal" in window && (inside || touch.matches)) return;
    if (!kit || !inside) play("sb-enter");
    else if (note && note.way) play("sb-arrive", note.way, "slide-live");
    else play("sb-arrive");
  }
  function play(...classes) {
    const start = (land = () => {
      land = null;
      clear();
      root.classList.add(...classes);
      // From the first frame on: a tab opened in the background waits, and plays when it is looked at.
      requestAnimationFrame(() => setTimeout(() => { if (!change && !last) clear(); }, time("wait") + time("long") + 100));
    });
    if (!late) return start();
    root.classList.add(classes[0] === "sb-enter" ? "sb-late-all" : "sb-late");
    setTimeout(() => { if (land === start) start(); }, 1500);
  }
  function drawn() {
    late = false;
    if (land) land();
  }

  if ("onpagereveal" in window) {
    addEventListener("pageshow", (event) => { kept = event.persisted; });
    addEventListener("pagereveal", (event) => arrive(event.viewTransition));
    addEventListener("pageswap", (event) => {
      const type = event.activation && event.activation.navigationType;
      const early = unseen(type);
      clear();
      if (event.viewTransition) quiet(event.viewTransition);
      const to = event.activation && event.activation.entry && event.activation.entry.url;
      if (!to) return; // another address
      const way = leaveNote(to, type, early);
      if (event.viewTransition && way && !calm()) root.classList.add(way); // <main> is captured, to be seen leaving
    });
  } else {
    arrive(null);
    addEventListener("pageshow", (event) => { if (event.persisted) arrive(null); });
    if (window.navigation) navigation.addEventListener("navigate", (event) => {
      const to = event.destination;
      if (!going && !event.hashChange && !to.sameDocument && path(to.url)) leaveNote(to.url, event.navigationType, unseen(event.navigationType));
    });
  }

  // ---------- leaving for another address ----------
  const PATIENCE = 3000; // still here by then: it was a download, or the other side is slow. Show the page again.
  const OPEN = CSS.supports("selector(:popover-open)") ? ":modal, :popover-open" : ":modal"; // an older browser throws
  let gone = false;
  let fades = [];

  function stay() {
    clearTimeout(going);
    going = 0;
    gone = false;
    fades.forEach((fade) => fade.cancel());
    fades = [];
  }
  function fadeThen(go) {
    clearTimeout(going);
    gone = false;
    const length = time("short");
    if (!fades.length) {
      // An open menu or dialog lies above the page, so it does not fade with it.
      const above = [...document.querySelectorAll("[popover], dialog")].filter((box) => box.matches(OPEN));
      fades = [root, ...above].map((box) => box.animate({ opacity: 0 }, { duration: length, easing: "ease-in", fill: "forwards" }));
    }
    going = setTimeout(() => {
      gone = true;
      going = setTimeout(stay, PATIENCE);
      go();
    }, length);
  }
  addEventListener("pagehide", stay); // so that Back finds the page as it was
  addEventListener("pageshow", (event) => { if (event.persisted) stay(); });
  document.addEventListener("visibilitychange", () => { if (gone && !document.hidden) stay(); }); // an app of the phone took the link

  const web = (url) => url.protocol === "http:" || url.protocol === "https:";
  const here = (target) => !target || target === "_self";

  addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest && event.target.closest("a[href]");
    if (!link || !web(link) || link.hasAttribute("download") || !here(link.target)) return;
    if (link.origin === location.origin && !link.hasAttribute("data-leaves")) return stay(); // the last tap counts
    if (calm()) return;
    event.preventDefault();
    // A copy outside the page: a click on it goes where the link goes, with its rel and referrer rules, and meets no listener.
    const copy = link.cloneNode(false);
    fadeThen(() => copy.click());
  });

  let sent = null; // the form this script sends on: its page's own listeners have had that submit already
  addEventListener("submit", (event) => { if (event.target === sent) event.stopImmediatePropagation(); }, true);
  addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || calm()) return;
    const button = event.submitter;
    const said = (name) => (button && button.getAttribute("form" + name)) || form.getAttribute(name) || "";
    const to = new URL(said("action"), location.href);
    if (!web(to) || !here(said("target")) || said("method") === "dialog") return;
    if (to.origin === location.origin && !form.hasAttribute("data-leaves")) return stay();
    event.preventDefault();
    fadeThen(() => {
      sent = form;
      try { form.requestSubmit(button && button.form === form ? button : null); } finally { sent = null; }
    });
  });

  // ---------- tabs inside one page ----------
  // The tabs' content is in <main>. Where the app switches tabs:
  //   if (next === current) return;
  //   const back = tabs.indexOf(next) < tabs.indexOf(current);
  //   current = next;   // now, not inside draw: draw runs a moment later, and a hashchange may come first
  //   sbMotion.slideTo(back, () => { ...show the tab `current` names... });
  // `draw` must do the whole change at once (no await). It runs without the slide when the browser cannot animate or
  // the person asks for less motion. Leave the slide out on the first load, for a live update, and when the tab stays.
  function slideTo(back, draw) {
    stay(); // a page on its way out stays: the last tap counts
    if (land) land();
    if (calm() || change || !document.startViewTransition) return draw(); // `change`: this page is still sliding in itself
    clear();
    root.classList.add(back ? "slide-back" : "slide-forward");
    const slide = (last = document.startViewTransition(() => {
      draw();
      if (last === slide) root.classList.add("slide-live"); // from here the new content moves, and takes taps
    }));
    quiet(slide); // a newer tap may cut it short: the tab still changes
    slide.finished.catch(() => {}).then(() => { if (last === slide) { last = null; clear(); } });
  }

  window.sbMotion = {
    slideTo,
    drawn,
    leave(url) {
      const go = () => location.assign(url);
      if (calm()) go(); else fadeThen(go);
    },
  };
})();
