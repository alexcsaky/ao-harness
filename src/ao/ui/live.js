/* Operator UI, in the browser. Two jobs, both without moving the page:
   1. Forms (approve, answer, true/false, pause...) are sent in the background; the page is then updated in place,
      so Alex stays where he was (a full reload used to jump to the anchor and back).
   2. Live runs: the page checks /version every 3 s and updates in place when the run records something, unless
      Alex is typing, has chosen something in a list, or is selecting text (then a "New activity" button appears).
   Also: folded sections open when a link points into them, and the colour theme button.
   Without JavaScript every form still works as an ordinary post. */
(function () {
  var pill = document.querySelector(".new-activity");
  var pollUrl = document.body.dataset.poll;
  var known = null;

  function detailsKey(d) {  // a section's own key (data-k), else its summary text
    var s = d.querySelector(":scope > summary");
    return d.dataset.k || (s ? s.textContent.trim() : "");
  }

  function detailsState() {  // which <details> are open or closed now, to keep them so after an update
    var st = {};
    document.querySelectorAll("main details").forEach(function (d) { st[detailsKey(d)] = d.open; });
    return st;
  }

  function swap(html) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    var fresh = doc.querySelector("main");
    if (!fresh) return;
    var y = window.scrollY, st = detailsState();
    document.querySelector("main").replaceWith(document.adoptNode(fresh));
    document.querySelectorAll("main details").forEach(function (d) {
      var k = detailsKey(d);
      if (Object.prototype.hasOwnProperty.call(st, k)) d.open = st[k];
    });
    // the nav's "Needs you (n)" count lives outside <main>
    var nav = doc.querySelector(".top nav"), oldNav = document.querySelector(".top nav");
    if (nav && oldNav) oldNav.replaceWith(document.adoptNode(nav));
    document.body.dataset.poll = doc.body.dataset.poll || "";
    pollUrl = document.body.dataset.poll;
    window.scrollTo({top: y, left: 0, behavior: "instant"});  // the stylesheet asks for smooth scrolling
    pill.hidden = true;
    hideBannerLater();
  }

  function hideBannerLater() {  // the "sent" notice goes after a few seconds
    var b = document.querySelector(".sent-banner");
    if (b) setTimeout(function () { b.remove(); }, 6000);
  }
  hideBannerLater();

  function refresh() {
    return fetch(location.pathname, {cache: "no-store"}).then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) { if (html) swap(html); });
  }

  document.addEventListener("submit", function (e) {
    var form = e.target;
    if ((form.method || "").toLowerCase() !== "post") return;
    e.preventDefault();
    var data = new FormData(form, e.submitter || undefined);
    var buttons = form.querySelectorAll("button");
    buttons.forEach(function (b) { b.disabled = true; });
    fetch(form.action, {method: "POST", body: new URLSearchParams(data)})
      .then(function (r) {
        if (!r.ok) return r.text().then(function (t) { throw new Error(t || r.statusText); });
        return r.text();
      })
      .then(swap)  // the answer is the page itself (the post redirects to it), with the "sent" banner
      .catch(function (err) {
        buttons.forEach(function (b) { b.disabled = false; });
        var msg = document.createElement("p");
        msg.className = "bad";
        msg.textContent = "Not sent: " + err.message;
        form.after(msg);
      });
  });

  function busy() {
    var a = document.activeElement;
    if (a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return true;
    var fields = document.querySelectorAll("main input:not([type=hidden]), main textarea");
    for (var i = 0; i < fields.length; i++) {
      var f = fields[i];
      if (f.type === "checkbox" || f.type === "radio") { if (f.checked !== f.defaultChecked) return true; }
      else if (f.value !== f.defaultValue) return true;
    }
    var lists = document.querySelectorAll("main select");
    for (var j = 0; j < lists.length; j++) {
      var o = lists[j].options[lists[j].selectedIndex];
      if (o && !o.defaultSelected && lists[j].selectedIndex !== 0) return true;
    }
    var sel = window.getSelection && window.getSelection();
    return !!(sel && !sel.isCollapsed);
  }

  pill.addEventListener("click", refresh);

  // A link to a section (the top bar, "Needs you") opens it if it was folded.
  function openTarget() {
    var id = decodeURIComponent(location.hash.slice(1));
    var el = id && document.getElementById(id);
    for (var n = el; n; n = n.parentElement) if (n.tagName === "DETAILS") n.open = true;
  }
  window.addEventListener("hashchange", openTarget);
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest('a[href^="#"]');
    if (a && a.getAttribute("href") === location.hash) openTarget();  // same hash again: no hashchange event
  });
  openTarget();

  // Theme: automatic (follows the system), light or dark; remembered in this browser only.
  var themeBtn = document.querySelector("button.theme");
  function showTheme() {
    if (themeBtn) themeBtn.textContent = "Theme: " + (document.documentElement.dataset.theme || "auto");
  }
  if (themeBtn) themeBtn.addEventListener("click", function () {
    var order = ["auto", "light", "dark"], now = document.documentElement.dataset.theme || "auto";
    var next = order[(order.indexOf(now) + 1) % order.length];
    if (next === "auto") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = next;
    try { if (next === "auto") localStorage.removeItem("ao-theme"); else localStorage.setItem("ao-theme", next); }
    catch (err) {}
    showTheme();
  });
  showTheme();

  function tick() {
    if (!pollUrl) return;
    fetch(pollUrl, {cache: "no-store"}).then(function (r) { return r.ok ? r.text() : null; }).then(function (v) {
      if (v === null) return;
      if (known === null) { known = v; return; }
      if (v !== known) {
        if (busy()) { pill.hidden = false; } else { known = v; refresh(); }
      }
    }).catch(function () {});
  }
  tick();
  setInterval(tick, 3000);
})();
