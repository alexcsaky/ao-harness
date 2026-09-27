/* Operator UI, in the browser. Everything works without it (ordinary links and posts); with it:
   1. Forms (approve, answer, true/false, resume...) are sent in the background and the page is updated in place, so
      Alex stays where he was: no reload, no jump to an anchor, no lost scroll position.
   2. Live pages check /version every 3 s and update in place when a run records something, unless Alex is typing,
      has chosen something in a list, or is selecting text (then a "New activity" button appears).
   3. The inbox: choosing an item shows it at once (every item's reading pane is already in the page), and keys
      j/k (move), a (main action), r (reply), d (deny), ? (help), Esc (close) work, never while typing.
   Also: folded sections open when a link points into them, and the colour theme button. */
(function () {
  var pill = document.querySelector(".new-activity");
  var pollUrl = document.body.dataset.poll;
  var known = null;
  setTimeout(function () { document.documentElement.classList.add("settled"); }, 2000);  // gauges fill once

  function detailsKey(d) {  // a fold's own key (data-k), else its summary text
    var s = d.querySelector(":scope > summary");
    return d.dataset.k || (s ? s.textContent.trim() : "");
  }

  function keepState() {  // folds open or closed, scroll positions, the element with focus
    var st = {open: {}, scroll: {}, y: window.scrollY, focus: document.activeElement && document.activeElement.id};
    document.querySelectorAll("main details").forEach(function (d) { st.open[detailsKey(d)] = d.open; });
    document.querySelectorAll("[data-keep-scroll]").forEach(function (el) { st.scroll[el.id] = el.scrollTop; });
    return st;
  }

  function restoreState(st) {
    document.querySelectorAll("main details").forEach(function (d) {
      var k = detailsKey(d);
      if (Object.prototype.hasOwnProperty.call(st.open, k) && !/^(deny|kill)-/.test(k)) d.open = st.open[k];
    });
    Object.keys(st.scroll).forEach(function (id) { var el = document.getElementById(id); if (el) el.scrollTop = st.scroll[id]; });
    window.scrollTo({top: st.y, left: 0, behavior: "instant"});  // the stylesheet asks for smooth scrolling
    var f = st.focus && document.getElementById(st.focus);
    if (f) f.focus({preventScroll: true});
  }

  function swap(html) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    var fresh = doc.querySelector("main");
    if (!fresh) return;
    var st = keepState();
    var old = document.querySelector("main"), wasReading = old.classList.contains("reading");
    if (fresh.classList.contains("app") && !fresh.classList.contains("is-empty")) fresh.classList.toggle("reading", wasReading);
    var banner = old.querySelector(".sent-banner");
    old.replaceWith(document.adoptNode(fresh));
    if (banner && !fresh.querySelector(".sent-banner")) fresh.appendChild(banner);  // a refresh keeps the notice
    doc.querySelectorAll("[data-live][id]").forEach(function (el) {  // e.g. the top bar outside <main>
      var old = document.getElementById(el.id);
      if (old) old.replaceWith(document.adoptNode(el));
    });
    document.body.dataset.poll = doc.body.dataset.poll || "";
    pollUrl = document.body.dataset.poll;
    document.title = doc.title;
    restoreState(st);
    var main = document.querySelector("main");
    if (main.dataset.selected !== undefined) {  // the inbox: keep the address in step with the selected item
      var sel = main.dataset.selected;
      history.replaceState(null, "", sel ? "/?item=" + encodeURIComponent(sel) : "/");
    }
    showTheme();
    pill.hidden = true;
    hideBannerLater();
  }

  function hideBannerLater() {  // the "sent" notice goes after a few seconds
    var b = document.querySelector(".sent-banner");
    if (b && !b.dataset.timer) { b.dataset.timer = "1"; setTimeout(function () { b.remove(); }, 6000); }
  }
  hideBannerLater();

  function here() {  // this page without its one-off "sent"/"after" parameters
    var u = new URL(location.href);
    u.searchParams.delete("sent"); u.searchParams.delete("after");
    return u.pathname + u.search;
  }

  function refresh() {
    return fetch(here(), {cache: "no-store"}).then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) { if (html) swap(html); });
  }

  document.addEventListener("submit", function (e) {
    var form = e.target;
    if ((form.method || "").toLowerCase() !== "post") return;
    e.preventDefault();
    var data = new FormData(form, e.submitter || undefined);
    var buttons = Array.prototype.slice.call(form.querySelectorAll("button"));
    if (form.id) buttons = buttons.concat(Array.prototype.slice.call(document.querySelectorAll('button[form="' + form.id + '"]')));
    buttons.forEach(function (b) { b.disabled = true; });
    if (e.submitter) e.submitter.dataset.label = e.submitter.textContent;
    fetch(form.action, {method: "POST", body: new URLSearchParams(data)})
      .then(function (r) {
        if (!r.ok) return r.text().then(function (t) { throw new Error(t || r.statusText); });
        return r.text();
      })
      .then(swap)  // the answer is the page itself (the post redirects to it), with the "sent" notice
      .catch(function (err) {
        buttons.forEach(function (b) { b.disabled = false; });
        var msg = document.createElement("p");
        msg.className = "bad";
        msg.setAttribute("role", "alert");
        msg.textContent = "Not sent: " + err.message;
        form.after(msg);
      });
  });

  function typing(el) {
    return el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable);
  }

  function busy() {
    if (typing(document.activeElement)) return true;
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
    if (document.querySelector("main details.deny[open], main details.kill[open], #topbar details.kill[open]")) return true;
    var sel = window.getSelection && window.getSelection();
    return !!(sel && !sel.isCollapsed);
  }

  pill.addEventListener("click", refresh);

  // A link to a section (the section nav, "Needs you") opens it if it was folded.
  function openTarget() {
    var id = decodeURIComponent(location.hash.slice(1));
    var el = id && document.getElementById(id);
    for (var n = el; n; n = n.parentElement) if (n.tagName === "DETAILS") n.open = true;
  }
  window.addEventListener("hashchange", openTarget);
  openTarget();

  // Theme: automatic (follows the system), light or dark; remembered in this browser only.
  function showTheme() {
    document.querySelectorAll("button.theme").forEach(function (b) {
      b.innerHTML = '<span class="lbl">Theme:&nbsp;</span>' + (document.documentElement.dataset.theme || "auto");
    });
  }
  function nextTheme() {
    var order = ["auto", "light", "dark"], now = document.documentElement.dataset.theme || "auto";
    var next = order[(order.indexOf(now) + 1) % order.length];
    if (next === "auto") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = next;
    try { if (next === "auto") localStorage.removeItem("ao-theme"); else localStorage.setItem("ao-theme", next); }
    catch (err) {}
    showTheme();
  }
  showTheme();

  // ------------------------------------------------------------------ the inbox
  function app() { return document.querySelector("main.app"); }
  function itemLinks() { return Array.prototype.slice.call(document.querySelectorAll(".items a.item")); }
  function currentPane() { return document.querySelector(".pane-item:not([hidden])"); }

  function select(key, opts) {
    var main = app();
    if (!main) return;
    var pane = document.getElementById("p-" + key);
    if (!pane) return;
    document.querySelectorAll(".pane-item").forEach(function (p) { p.hidden = p !== pane; });
    itemLinks().forEach(function (a) {
      var on = a.dataset.key === key;
      a.setAttribute("aria-current", on ? "true" : "false");
      if (on) a.id = "current-item"; else if (a.id === "current-item") a.removeAttribute("id");
    });
    main.dataset.selected = key;
    if (opts && opts.read) main.classList.add("reading");
    history.replaceState(null, "", "/?item=" + encodeURIComponent(key));
    var paneBox = document.getElementById("pane");
    if (paneBox) paneBox.scrollTop = 0;
    var link = document.querySelector('.items a.item[data-key="' + key + '"]');
    if (link && opts && opts.focus) { link.focus({preventScroll: true}); link.scrollIntoView({block: "nearest"}); }
  }

  function move(step) {
    var links = itemLinks();
    if (!links.length) return;
    var main = app(), i = links.findIndex(function (a) { return a.dataset.key === main.dataset.selected; });
    var next = links[Math.max(0, Math.min(links.length - 1, i + step))];
    select(next.dataset.key, {focus: true});
  }

  document.addEventListener("click", function (e) {
    var t = e.target;
    if (t.closest && t.closest("button.theme")) { nextTheme(); return; }
    var a = t.closest && t.closest("a");
    if (!a) return;
    if (a.matches(".items a.item") && !e.ctrlKey && !e.metaKey && !e.shiftKey && e.button === 0) {
      e.preventDefault();
      select(a.dataset.key, {read: true});
      return;
    }
    if (a.hasAttribute("data-back") && app()) {
      e.preventDefault();
      app().classList.remove("reading");
      history.replaceState(null, "", "/");
      var cur = document.getElementById("current-item");
      if (cur) cur.focus({preventScroll: false});
      return;
    }
    if (a.hasAttribute("data-reply")) { e.preventDefault(); reply(); return; }
    if (a.getAttribute("href") && a.getAttribute("href").charAt(0) === "#" && a.getAttribute("href") === location.hash) openTarget();
  });

  function reply() {
    var pane = currentPane();
    if (!pane) return;
    var edit = pane.querySelector("details.edit");
    if (edit) { edit.open = true; var f = edit.querySelector("textarea, input:not([type=hidden])"); if (f) f.focus(); return; }
    var r = pane.querySelector("[data-reply]:not(a)");
    if (r) r.focus();
  }

  // A deny or kill-switch box: opening it puts the cursor in its reason field.
  document.addEventListener("toggle", function (e) {
    var d = e.target;
    if (d.tagName === "DETAILS" && d.open && (d.classList.contains("deny") || d.classList.contains("kill"))) {
      var f = d.querySelector("textarea, input:not([type=hidden])");
      if (f) f.focus();
    }
    if (d.id === "keys" && d.open) { var box = d.querySelector(".box"); if (box) { box.tabIndex = -1; box.focus(); } }
  }, true);

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      var open = document.querySelectorAll("details.deny[open], details.kill[open], details.keys[open]");
      open.forEach(function (d) { d.open = false; });
      if (open.length) { var s = open[0].querySelector("summary"); if (s) s.focus(); }
      return;
    }
    if (!app() || e.ctrlKey || e.metaKey || e.altKey || typing(e.target)) return;
    var pane = currentPane();
    if (e.key === "j" || e.key === "ArrowDown" && e.target.matches && e.target.matches("a.item")) { e.preventDefault(); move(1); }
    else if (e.key === "k" || e.key === "ArrowUp" && e.target.matches && e.target.matches("a.item")) { e.preventDefault(); move(-1); }
    else if (e.key === "?") { e.preventDefault(); var k = document.getElementById("keys"); if (k) k.open = !k.open; }
    else if (e.key === "a" && pane) {
      var p = pane.querySelector("[data-primary]:not(:disabled)");
      if (p) { e.preventDefault(); p.click(); }
    }
    else if (e.key === "r" && pane) { e.preventDefault(); reply(); }
    else if (e.key === "d" && pane) {
      var d = pane.querySelector("details.deny");
      if (d) { e.preventDefault(); d.open = true; }
    }
    else if (e.key === "Enter" && e.target.matches && e.target.matches("a.item")) {
      e.preventDefault(); select(e.target.dataset.key, {read: true});
      var h = currentPane() && currentPane().querySelector("h1"); if (h) { h.tabIndex = -1; h.focus(); }
    }
  });

  (function showCurrent() {  // the selected item is visible in the list on arrival
    var cur = document.getElementById("current-item"), box = document.getElementById("list-scroll");
    if (!cur || !box) return;
    var r = cur.getBoundingClientRect(), b = box.getBoundingClientRect();
    if (r.bottom > b.bottom || r.top < b.top) box.scrollTop += r.top - b.top - 40;
  })();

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
