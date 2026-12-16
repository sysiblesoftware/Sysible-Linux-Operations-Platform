// Sysible Linux Operations Platform — portal behaviour: wire each app card to its
// subdomain, poll live health through the gateway, and remember the theme.
(function () {
  "use strict";

  // SLOP is one origin, addressed by PATH: the portal is served at / and each app
  // lives at /<sub>/ on the SAME host. Same-origin relative links, so this works by
  // raw IP or any hostname with no build-time config and no subdomains.
  document.querySelectorAll(".card[data-sub]").forEach(function (card) {
    var sub = card.getAttribute("data-sub");
    card.href = "/" + sub + "/";
    // Open each app in a new tab, keeping the portal open behind it. rel guards the
    // new tab from reaching back through window.opener.
    card.target = "_blank";
    card.rel = "noopener";
  });

  // Sign out: the IdP verifies the double-submit CSRF token when one is supplied.
  // This page is STATIC (served by Caddy), so there is no server-rendered token to
  // embed in the form — read it from the JS-readable 'sysible_csrf' cookie (which is
  // non-HttpOnly for exactly this purpose) and post it as a hidden field.
  (function wireLogout() {
    var form = document.querySelector("form.logout");
    if (!form) return;
    var m = document.cookie.match(/(?:^|;\s*)sysible_csrf=([^;]*)/);
    if (!m) return;                       // no token → the IdP's origin check still gates it
    var f = document.createElement("input");
    f.type = "hidden"; f.name = "csrf"; f.value = decodeURIComponent(m[1]);
    form.appendChild(f);
  })();

  // Health: the gateway proxies /healthz/<app> to each app's own health endpoint,
  // so this stays same-origin (no CORS) and works even if the app subdomains
  // aren't reachable from the browser directly.
  function setDot(app, state) {
    var dot = document.querySelector('.dot[data-health="' + app + '"]');
    if (!dot) return;
    dot.classList.remove("up", "down", "unknown");
    dot.classList.add(state);
    dot.title = state === "up" ? "online" : state === "down" ? "not reachable" : "unknown";
  }

  // A probe that never settles leaves the dot GREY — the colour that means
  // "still checking" — for as long as the tab is open. That is not hypothetical:
  // an app whose container is up but wedged accepts the connection and never
  // answers, and the gateway had no response timeout, so every dot on the portal
  // sat grey while the platform was in trouble. The page is a status board; it
  // has to reach a verdict, and "not reachable" IS a verdict. The gateway now
  // bounds these too, but the page must not depend on the gateway's version to
  // tell the truth about it.
  var PROBE_MS = 8000;
  function poll(app) {
    var ctl = ("AbortController" in window) ? new AbortController() : null;
    var timer = setTimeout(function () { if (ctl) ctl.abort(); }, PROBE_MS);
    var done = false;
    function settle(state) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      setDot(app, state);
    }
    // Without AbortController the fetch itself cannot be cancelled, so fall back
    // to deciding without it rather than waiting forever.
    if (!ctl) setTimeout(function () { settle("down"); }, PROBE_MS);
    fetch("/healthz/" + app, { cache: "no-store", signal: ctl ? ctl.signal : undefined })
      .then(function (r) { settle(r.ok ? "up" : "down"); })
      .catch(function () { settle("down"); });
  }
  // Which apps to poll comes from the dots the page actually renders, not from a
  // second hard-coded list: a card added here and forgotten there shows a dot that
  // is never polled (stuck on "checking…") or polls an app with nowhere to report.
  function healthApps() {
    return Array.prototype.map.call(
      document.querySelectorAll(".dot[data-health]"),
      function (d) { return d.getAttribute("data-health"); });
  }
  function pollAll() { healthApps().forEach(poll); }
  pollAll();
  // Only while the portal is actually on screen. Each sweep is one proxied request
  // per app, and a tab left open all day polled every 15s forever — work the gateway
  // and every app did for nobody. Resume with an immediate sweep so coming back to
  // the tab shows current state rather than a quarter-minute-old one.
  var timer = null;
  function startPolling() {
    if (timer === null) timer = setInterval(pollAll, 15000);
  }
  function stopPolling() {
    if (timer !== null) { clearInterval(timer); timer = null; }
  }
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { stopPolling(); } else { pollAll(); startPolling(); }
  });
  if (!document.hidden) startPolling();

  // Who's signed in — the portal sits behind SLOP single sign-on, so show the
  // current user with links to manage their password (/account) and, for a
  // superuser, everyone's accounts (/admin). Best-effort: if /auth/me isn't
  // reachable the chip just stays hidden.
  fetch("/auth/me", { cache: "no-store" })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (me) {
      if (!me || !me.authenticated) return;
      var who = document.getElementById("who");
      if (who) who.textContent = me.user + (me.role ? " · " + me.role : "");
      // The build the platform is running. The portal is static files on a bind
      // mount with no image of its own, so it asks the IdP — which is stamped
      // at build time — rather than having nothing to say.
      var rev = document.getElementById("rev");
      if (rev && me.rev) rev.textContent = "build " + me.rev;
      // Administration (accounts + all SLOP configuration) is the superuser
      // entry point to /admin, and the only link to it on this page. It is
      // rendered VISIBLE and hidden here — only when /auth/me has actually
      // answered and the answer is a role that is not superuser.
      //
      // Hiding by default and revealing on success is what left this portal
      // with no way into Administration: an /auth/me that failed, answered
      // without a role, or answered "Superuser" instead of "superuser" all
      // produced the same silent nothing. Compare case-insensitively for the
      // same reason.
      // Hide only when the answer POSITIVELY says they are not a superuser.
      // An answer with no role at all is not that — it is another way of not
      // knowing, and treating it as "no" puts us straight back to a portal
      // with no way into Administration.
      var role = String(me.role || "").toLowerCase();
      var isSuper = role === "superuser";
      var admTab = document.getElementById("admtab");
      if (admTab && role && !isSuper) admTab.hidden = true;
      if (isSuper) {
        // Only now: /admin/updates/status answers 403 to anyone else, and the
        // tab the badge lives on is superuser-only anyway.
        checkUpdates();
        // Hourly, so a portal left open overnight notices a release without a
        // reload. NOT on the 15s health cadence: an update is not a heartbeat,
        // and this reads git state for every product.
        setInterval(checkUpdates, 3600000);
      }
      var box = document.getElementById("userbox");
      if (box) box.hidden = false;
    })
    .catch(function () { /* not signed in / IdP unreachable — leave chip hidden */ });

  // How many products have an update waiting, shown on the Administration tab.
  // Without this the only way to find out was to open Administration and look —
  // so the one screen everybody lands on said nothing, and an update sat unseen.
  // Deliberately NOT a refresh=1 call: that forces a git fetch per product, and
  // the portal is loaded far too often to pay for that. The cached answer is the
  // same answer a moment later.
  function checkUpdates() {
    fetch("/admin/updates/status", { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        var el = document.getElementById("upd-admin");
        if (!el) return;
        // An error payload carries no apps, so this reads as "nothing to say"
        // rather than as zero updates — the badge simply stays hidden.
        var n = (d && d.apps ? d.apps : []).filter(function (a) {
          return a && a.available;
        }).length;
        el.textContent = n === 1 ? "1 update" : n + " updates";
        el.hidden = n === 0;
      })
      .catch(function () { /* best effort, exactly like the health dots */ });
  }

  // ---- is this page's stylesheet the one it was written for? --------------
  // index.html, style.css and app.js are three files with three cache entries.
  // The gateway now sends no-cache for all three, but a browser that cached one
  // of them BEFORE that header existed keeps serving it from heuristic
  // freshness — and the result is a page that renders with the wrong rules and
  // gives no sign of it. The Administration tab arrived that way: new markup,
  // old stylesheet, so it rendered as underlined visited-purple at the
  // inherited size, which is just what an <a> looks like unstyled.
  //
  // Reading it from a custom property rather than probing a specific rule means
  // the check keeps working as the CSS changes, and costs one getComputedStyle.
  var WANT_ASSETS = 2;

  function assetsAreCurrent() {
    try {
      var got = getComputedStyle(document.documentElement)
        .getPropertyValue("--portal-assets").trim();
      // No value at all = a stylesheet from before this marker existed.
      return got !== "" && Number(got) >= WANT_ASSETS;
    } catch (e) {
      return true;   // cannot tell; never cry wolf
    }
  }

  function warnStale() {
    if (document.getElementById("stale")) return;
    var b = document.createElement("div");
    b.id = "stale";
    b.setAttribute("role", "status");
    // Styled INLINE on purpose: the whole point is that this page's stylesheet
    // is the thing that is out of date, so a class would be the one rule that
    // cannot be relied on.
    b.style.cssText = "position:fixed;left:0;right:0;top:0;z-index:99;padding:10px 16px;" +
      "background:#e0a83b;color:#1b2431;font:600 13px/1.4 system-ui,sans-serif;" +
      "text-align:center";
    b.textContent = "Your browser is showing an older copy of this page's " +
      "stylesheet, so parts of it will look wrong. Reload with Ctrl-Shift-R " +
      "(\u2318-Shift-R on a Mac) to update.";
    document.body.appendChild(b);
  }

  if (!assetsAreCurrent()) warnStale();

  // The theme toggle. The setting itself is applied before first paint by the
  // shared script in index.html, and written by window.sysibleTheme.set -- the
  // ONE key every Sysible console reads.
  //
  // This used to keep its own "slop-theme" key. Every other console had moved
  // to "sysible-theme", so the front door and the apps behind it disagreed:
  // choosing dark here left the Controller light, and choosing dark there left
  // the portal light. Writing storage directly from here is exactly how that
  // happened, so it does not any more.
  var root = document.documentElement;
  var btn = document.getElementById("theme");
  function icon() {
    if (btn) btn.textContent = root.getAttribute("data-theme") === "light" ? "\u263e" : "\u2600";
  }
  icon();
  if (btn) btn.addEventListener("click", function () {
    window.sysibleTheme.set(root.getAttribute("data-theme") === "light" ? "dark" : "light");
    icon();
  });
  // Changed in another tab: the shared script has already repainted <html>, so
  // the icon is the only thing left to catch up.
  try {
    window.addEventListener("storage", function (e) {
      if (e.key === "sysible-theme") icon();
    });
  } catch (e) { /* */ }
})();
