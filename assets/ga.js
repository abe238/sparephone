/* Visit counting for this website (Google Analytics). This file is only on the website: the sparephone package
   and its command line tool do not contain it and send nothing.
   It loads Google's script only on the live site, and not at all when the browser asks not to be tracked
   (Global Privacy Control or Do Not Track) or is driven by automation. */
(function () {
  var ID = "G-ZT9HN8XRBM";
  var LIVE_HOST = "sparephone.abediaz.ai";
  if (location.hostname !== LIVE_HOST) return;
  if (navigator.webdriver === true) return;
  if (navigator.globalPrivacyControl === true) return;
  if (navigator.doNotTrack === "1" || window.doNotTrack === "1") return;

  window.dataLayer = window.dataLayer || [];
  window.gtag = function () { window.dataLayer.push(arguments); };
  window.gtag("js", new Date());
  window.gtag("config", ID);
  var s = document.createElement("script");
  s.async = true;
  s.src = "https://www.googletagmanager.com/gtag/js?id=" + ID;
  document.head.appendChild(s);

  function send(name, params) { try { window.gtag("event", name, params || {}); } catch (e) {} }

  /* Where on the page a click happened: the nearest section, or the header, footer or nav. */
  function place(el) {
    var sec = el.closest("section[id], header, footer, nav");
    if (!sec) return "page";
    return sec.id || sec.tagName.toLowerCase();
  }

  /* Fixed names only: never the text of a command or a link. */
  var COPY = { c1: "demo", c3: "clone" };
  var REPO = "https://github.com/abe238/sparephone";
  var SHOPS = { "www.ebay.com": "ebay", "www.amazon.com": "amazon" };

  function start() {
    document.addEventListener("click", function (ev) {
      var t = ev.target;
      if (!t || !t.closest) return;
      var copy = t.closest("[data-copy]");
      if (copy) { send("copy_install", { command: COPY[copy.getAttribute("data-copy")] || "other", location: place(copy) }); return; }
      var a = t.closest("a[href]");
      if (!a) return;
      var href = a.href;
      if (href === REPO || href === REPO + "/") send("repo_click", { location: place(a) });
      else if (href.indexOf(REPO + "/blob/") === 0) send("docs_click", { dest: href.split("/").pop().replace(/\.md$/i, "").toLowerCase(), location: place(a) });
      else if (a.hostname === "pypi.org") send("pypi_click", { location: place(a) });
      else if (SHOPS[a.hostname]) send("hardware_click", { dest: SHOPS[a.hostname], location: place(a) });
      else if (/(^|\/)story\.html$/.test(a.pathname)) send("story_open", { location: place(a) });
    });

    /* Which sections people reach on the home page: each one is reported once per visit. */
    if ("IntersectionObserver" in window) {
      var seen = {};
      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (e) {
          if (!e.isIntersecting || seen[e.target.id]) return;
          seen[e.target.id] = true;
          send("section_view", { section: e.target.id });
        });
      }, { threshold: 0.3 });
      Array.prototype.forEach.call(document.querySelectorAll("main section[id]"), function (el) { io.observe(el); });
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
