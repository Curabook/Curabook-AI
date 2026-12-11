/**
 * wearable.js — "Sync from watch": read up to 4 health-app screenshots, let the user review
 * the numbers, save them to the Shield, and show a personalised take.
 *
 * Replaces the older processWatchScreenshot() in phi_fixes.js. Backend: POST /api/wearable/read
 * (one vision call, saves nothing). Saving happens here, only after the user confirms.
 */
(function () {
  "use strict";

  var API = ["localhost", "127.0.0.1", "0.0.0.0"].indexOf(location.hostname) >= 0
    ? "http://localhost:5000" : "https://api.curabook.com";
  var MAX = 4;

  var files = [];          // accumulated screenshots for this sync
  var result = null;       // last /api/wearable/read response
  var picker = null;

  var META = {
    steps:          { label: "Steps",              icon: "fa-shoe-prints", step: 1,   shield: "inputSteps" },
    sleep:          { label: "Sleep",              icon: "fa-moon",        step: 0.1, shield: "inputSleep" },
    protein:        { label: "Protein",            icon: "fa-drumstick-bite", step: 1, shield: "inputProtein" },
    weight:         { label: "Weight",             icon: "fa-weight-scale", step: 0.1 },
    resting_hr:     { label: "Resting heart rate", icon: "fa-heart-pulse", step: 1 },
    active_minutes: { label: "Active minutes",     icon: "fa-person-running", step: 1 }
  };
  var ORDER = ["steps", "sleep", "protein", "weight", "resting_hr", "active_minutes"];

  function $(id) { return document.getElementById(id); }
  function esc(s) { var d = document.createElement("div"); d.textContent = s == null ? "" : String(s); return d.innerHTML; }
  function say(msg, kind) { if (typeof window.toast === "function") window.toast(msg, kind || "info"); }
  function localDate() {
    var d = new Date(), m = String(d.getMonth() + 1).padStart(2, "0"), day = String(d.getDate()).padStart(2, "0");
    return d.getFullYear() + "-" + m + "-" + day;
  }
  function fmt(name, v) {
    if (name === "steps") return Number(v).toLocaleString();
    return String(v);
  }
  async function authHeaders(json) {
    var sb = window._sb; if (!sb) return null;
    var r = await sb.auth.getSession(), s = r && r.data && r.data.session;
    if (!s) return null;
    var h = { "Authorization": "Bearer " + s.access_token };
    if (json) h["Content-Type"] = "application/json";
    return h;
  }

  // ── styles ────────────────────────────────────────────────────────────────
  function injectCss() {
    if ($("wearableCss")) return;
    var st = document.createElement("style");
    st.id = "wearableCss";
    st.textContent =
      "#wsOverlay{position:fixed;inset:0;background:rgba(0,0,0,.72);z-index:10000;display:flex;align-items:flex-end;justify-content:center;animation:wsFade .2s ease}" +
      "@media(min-width:700px){#wsOverlay{align-items:center}}" +
      "#wsSheet{background:var(--surface,#111318);border:1px solid var(--border-2,rgba(255,255,255,.13));border-radius:22px 22px 0 0;width:100%;max-width:460px;max-height:92vh;overflow-y:auto;padding:20px 18px calc(20px + env(safe-area-inset-bottom));animation:wsUp .28s cubic-bezier(.2,.8,.2,1);color:var(--text,#f0f2f5)}" +
      "@media(min-width:700px){#wsSheet{border-radius:22px}}" +
      "@keyframes wsFade{from{opacity:0}to{opacity:1}}@keyframes wsUp{from{transform:translateY(30px);opacity:0}to{transform:none;opacity:1}}" +
      ".ws-hd{display:flex;align-items:center;justify-content:space-between;margin-bottom:4px}" +
      ".ws-title{font-size:1.05rem;font-weight:700}" +
      ".ws-x{width:30px;height:30px;border-radius:8px;border:none;background:var(--surface-3,#23272f);color:var(--text-2,#9aa3b0);cursor:pointer}" +
      ".ws-sub{font-size:.76rem;color:var(--text-3,#9aa3b0);margin-bottom:14px}" +
      ".ws-thumbs{display:flex;gap:8px;margin-bottom:14px;overflow-x:auto}" +
      ".ws-thumb{position:relative;width:74px;height:130px;flex:0 0 auto;border-radius:10px;overflow:hidden;border:1px solid var(--border-2,rgba(255,255,255,.13));background:#000}" +
      ".ws-thumb img{width:100%;height:100%;object-fit:cover;display:block;opacity:.85}" +
      ".ws-scan .ws-thumb::after{content:'';position:absolute;left:0;right:0;height:34%;background:linear-gradient(180deg,transparent,rgba(0,212,200,.45),transparent);animation:wsScan 1.5s linear infinite}" +
      "@keyframes wsScan{from{top:-34%}to{top:100%}}" +
      ".ws-stage{font-size:.84rem;color:var(--signal,#00d4c8);display:flex;align-items:center;gap:8px;min-height:22px}" +
      ".ws-dot{width:8px;height:8px;border-radius:50%;background:var(--signal,#00d4c8);animation:wsPulse 1s ease-in-out infinite}" +
      "@keyframes wsPulse{50%{opacity:.25;transform:scale(.7)}}" +
      ".ws-src{display:inline-flex;align-items:center;gap:6px;font-size:.72rem;color:var(--signal,#00d4c8);background:rgba(0,212,200,.1);border:1px solid rgba(0,212,200,.25);padding:3px 10px;border-radius:20px;margin-bottom:12px}" +
      ".ws-row{display:flex;align-items:center;gap:12px;padding:11px 12px;border:1px solid var(--border,rgba(255,255,255,.07));background:var(--surface-2,#1a1d24);border-radius:12px;margin-bottom:8px}" +
      ".ws-row i.ws-ic{color:var(--signal,#00d4c8);width:18px;text-align:center}" +
      ".ws-lbl{flex:1;min-width:0}.ws-lbl b{display:block;font-size:.84rem;font-weight:600}" +
      ".ws-ctx{display:block;font-size:.68rem;color:var(--text-3,#9aa3b0);margin-top:2px;line-height:1.35}" +
      ".ws-low{color:var(--amber,#fbbf24)}" +
      ".ws-in{width:84px;padding:8px 10px;border-radius:9px;border:1px solid var(--border-2,rgba(255,255,255,.13));background:var(--surface,#111318);color:var(--text,#f0f2f5);font-size:.95rem;font-weight:600;text-align:right}" +
      ".ws-unit{font-size:.68rem;color:var(--text-3,#9aa3b0);width:34px}" +
      ".ws-insight{margin:14px 0;padding:13px 14px;border-radius:12px;border:1px solid rgba(0,212,200,.28);background:linear-gradient(135deg,rgba(0,212,200,.09),rgba(0,212,200,.02))}" +
      ".ws-insight .ws-eb{font-size:.6rem;letter-spacing:.12em;font-weight:700;color:var(--signal,#00d4c8);text-transform:uppercase;margin-bottom:6px}" +
      ".ws-insight .ws-hl{font-size:.92rem;font-weight:600;margin-bottom:6px;line-height:1.35}" +
      ".ws-insight p{font-size:.78rem;color:var(--text-2,#9aa3b0);line-height:1.55;margin:0 0 4px}" +
      ".ws-chip{margin-top:8px;font-size:.76rem;font-weight:600;color:var(--signal,#00d4c8);background:transparent;border:1px solid var(--signal,#00d4c8);border-radius:20px;padding:6px 12px;cursor:pointer}" +
      ".ws-btns{display:flex;gap:8px;margin-top:6px}" +
      ".ws-btn{flex:1;padding:13px;border-radius:12px;font-size:.9rem;font-weight:700;cursor:pointer;border:none;font-family:inherit}" +
      ".ws-pri{background:var(--signal,#00d4c8);color:#0a0b0e}" +
      ".ws-sec{background:var(--surface-3,#23272f);color:var(--text,#f0f2f5);border:1px solid var(--border-2,rgba(255,255,255,.13))}" +
      ".ws-link{display:block;text-align:center;margin-top:10px;font-size:.76rem;color:var(--text-3,#9aa3b0);background:none;border:none;cursor:pointer;width:100%}" +
      ".ws-err{font-size:.84rem;color:var(--text-2,#9aa3b0);line-height:1.6;margin:6px 0 14px}" +
      ".ws-tip{font-size:.72rem;color:var(--text-3,#9aa3b0);line-height:1.6;margin-bottom:14px}";
    document.head.appendChild(st);
  }

  // ── sheet plumbing ──────────────────────────────────────────────────────
  function close() { var o = $("wsOverlay"); if (o) o.remove(); files = []; result = null; }
  function mount(inner) {
    injectCss();
    var o = $("wsOverlay");
    if (!o) {
      o = document.createElement("div"); o.id = "wsOverlay";
      o.innerHTML = '<div id="wsSheet" role="dialog" aria-modal="true" aria-label="Sync from watch"></div>';
      o.addEventListener("click", function (e) { if (e.target === o) close(); });
      document.body.appendChild(o);
    }
    $("wsSheet").innerHTML = inner;
    var x = $("wsClose"); if (x) x.onclick = close;
  }
  function header(sub) {
    return '<div class="ws-hd"><div class="ws-title">Sync from your watch</div>' +
      '<button class="ws-x" id="wsClose" aria-label="Close">✕</button></div><div class="ws-sub">' + sub + '</div>';
  }
  function thumbs(scanning) {
    return '<div class="ws-thumbs' + (scanning ? ' ws-scan' : '') + '">' +
      files.map(function (f) { return '<div class="ws-thumb"><img alt="" src="' + URL.createObjectURL(f) + '"></div>'; }).join("") + '</div>';
  }

  // ── step 1: pick ──────────────────────────────────────────────────────────
  function openPicker() {
    if (!picker) {
      picker = document.createElement("input");
      picker.type = "file"; picker.accept = "image/*"; picker.multiple = true; picker.style.display = "none";
      document.body.appendChild(picker);
      picker.addEventListener("change", function () {
        var chosen = Array.prototype.slice.call(picker.files || []).filter(function (f) { return /^image\//.test(f.type); });
        picker.value = "";
        if (!chosen.length) return;
        files = files.concat(chosen).slice(0, MAX);
        read();
      });
    }
    picker.click();
  }

  // ── step 2: read ──────────────────────────────────────────────────────────
  var STAGES = ["Reading your screenshot…", "Finding steps, sleep and more…", "Comparing with your last 7 days…"];

  async function read() {
    mount(header("Reading " + files.length + " screenshot" + (files.length > 1 ? "s" : "")) + thumbs(true) +
      '<div class="ws-stage"><span class="ws-dot"></span><span id="wsStage">' + STAGES[0] + '</span></div>');
    var i = 0, t = setInterval(function () { i = Math.min(i + 1, STAGES.length - 1); var s = $("wsStage"); if (s) s.textContent = STAGES[i]; }, 1400);
    try {
      var h = await authHeaders(false);
      if (!h) throw new Error("Please sign in first.");
      var fd = new FormData();
      files.forEach(function (f) { fd.append("files", f, f.name || "screenshot.png"); });
      fd.append("local_date", localDate());
      fd.append("local_hour", String(new Date().getHours()));
      var r = await fetch(API + "/api/wearable/read", { method: "POST", headers: h, body: fd });
      var d = await r.json().catch(function () { return {}; });
      clearInterval(t);
      if (!d.success) return showError(d.error || "I couldn't read that. Please try again.");
      result = d;
      review();
    } catch (e) {
      clearInterval(t);
      showError(e.message || "Something went wrong. Please try again.");
    }
  }

  function showError(msg) {
    mount(header("Sync from your watch") +
      '<div class="ws-err">' + esc(msg) + '</div>' +
      '<div class="ws-tip">Tip: screenshot the daily summary screen (steps) and the sleep screen. You can add up to ' + MAX + ' at once.</div>' +
      '<div class="ws-btns"><button class="ws-btn ws-sec" id="wsCancel">Close</button>' +
      '<button class="ws-btn ws-pri" id="wsRetry">Try another</button></div>');
    $("wsCancel").onclick = close;
    $("wsRetry").onclick = function () { files = []; openPicker(); };
  }

  // ── step 3: review ────────────────────────────────────────────────────────
  function review() {
    var m = result.metrics || {}, today = localDate();
    var rows = ORDER.filter(function (k) { return m[k]; }).map(function (k) {
      var it = m[k], meta = META[k], ctx = [];
      var val = it.value;
      // today's step total can only grow: never replace a higher total with an older screenshot
      if (k === "steps" && it.date === today && it.existing && it.existing > val) {
        val = it.existing;
        ctx.push("Kept your higher total — you'd already logged " + Number(it.existing).toLocaleString());
      } else if (it.existing != null && it.date === today && it.existing !== val) {
        ctx.push("Replaces today's " + fmt(k, it.existing));
      }
      if (it.avg7 != null) ctx.push("your 7-day average " + fmt(k, it.avg7));
      if (it.date !== today) ctx.push("for " + it.date);
      if (it.confidence === "low") ctx.push('<span class="ws-low">double-check this one</span>');
      return '<div class="ws-row"><i class="fa-solid ' + meta.icon + ' ws-ic"></i>' +
        '<div class="ws-lbl"><b>' + meta.label + '</b>' + (ctx.length ? '<span class="ws-ctx">' + ctx.join(" · ") + '</span>' : '') + '</div>' +
        '<input class="ws-in" data-k="' + k + '" type="number" inputmode="decimal" step="' + meta.step + '" value="' + val + '">' +
        '<span class="ws-unit">' + esc(it.unit) + '</span></div>';
    }).join("");

    var ins = result.insight || {};
    var insight = ins.headline
      ? '<div class="ws-insight"><div class="ws-eb">PHI</div><div class="ws-hl">' + esc(ins.headline) + '</div>' +
        (ins.lines || []).map(function (l) { return "<p>" + esc(l) + "</p>"; }).join("") +
        (ins.action ? '<button class="ws-chip" id="wsAction">' + esc(ins.action.label) + ' →</button>' : '') + '</div>'
      : "";

    mount(header("Check the numbers, then save") +
      (result.source_app ? '<div class="ws-src"><i class="fa-solid fa-circle-check"></i> Read from ' + esc(result.source_app) + '</div>' : '') +
      rows + insight +
      '<div class="ws-btns"><button class="ws-btn ws-sec" id="wsCancel">Cancel</button>' +
      '<button class="ws-btn ws-pri" id="wsSave">Save to Shield</button></div>' +
      (files.length < MAX ? '<button class="ws-link" id="wsMore">+ Add another screenshot (sleep, activity…)</button>' : ''));
    $("wsCancel").onclick = close;
    $("wsSave").onclick = save;
    var more = $("wsMore"); if (more) more.onclick = openPicker;
    var act = $("wsAction");
    if (act) act.onclick = function () {
      var prompt = ins.action.prompt; close();
      if (typeof window.switchView === "function") window.switchView("chat");
      setTimeout(function () { var ta = $("chatInput"); if (ta) { ta.value = prompt; ta.dispatchEvent(new Event("input")); ta.focus(); } }, 350);
    };
  }

  // ── step 4: save ──────────────────────────────────────────────────────────
  async function save() {
    var btn = $("wsSave"); if (btn) { btn.disabled = true; btn.textContent = "Saving…"; }
    var m = result.metrics || {}, today = localDate(), vals = {};
    document.querySelectorAll("#wsSheet .ws-in").forEach(function (inp) {
      var v = parseFloat(inp.value);
      if (!isNaN(v) && v >= 0) vals[inp.dataset.k] = v;
    });
    var h = await authHeaders(true);
    if (!h) { say("Please sign in first.", "err"); return; }

    var shieldChanged = false, saved = [], failed = 0;
    for (var k in vals) {
      var it = m[k]; if (!it) continue;
      var meta = META[k];
      if (meta.shield && it.date === today && $(meta.shield)) {
        $(meta.shield).value = vals[k];                 // today's Shield value — saved once, below
        shieldChanged = true; saved.push(k);
      } else {
        try {                                           // other days, or metrics the Shield doesn't show
          var r = await fetch(API + "/api/behavioral-logs", { method: "POST", headers: h, body: JSON.stringify({
            date: it.date, metric_name: k, value: vals[k], unit: it.unit, notes: "wearable_screenshot" }) });
          if (r.ok) saved.push(k); else failed++;
        } catch (e) { failed++; }
      }
    }
    try {
      if (shieldChanged && typeof window.updateShield === "function") await window.updateShield();
    } catch (e) { failed++; }
    window.dispatchEvent(new CustomEvent("phi:logged", { detail: { metric: "wearable" } }));

    var n = saved.length;
    if (!n) { say("Couldn't save. Please try again.", "err"); if (btn) { btn.disabled = false; btn.textContent = "Save to Shield"; } return; }
    var lastEl = $("shieldLastLogged");
    if (lastEl) lastEl.textContent = "Synced from watch: " + new Date().toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
    say("✓ Synced " + n + " metric" + (n > 1 ? "s" : "") + (failed ? " (" + failed + " didn't save)" : ""), failed ? "info" : "ok");
    close();
  }

  // ── entry points ──────────────────────────────────────────────────────────
  window.openWearableSync = function () { files = []; result = null; openPicker(); };
  window.processWatchScreenshot = function (file) { files = file ? [file] : []; if (files.length) read(); };  // legacy callers

  function wire() {
    document.querySelectorAll("#syncWearableBtn, [data-wearable-sync]").forEach(function (btn) {
      if (btn.dataset.wsWired === "1") return;
      btn.dataset.wsWired = "1";
      btn.onclick = function (e) { e.preventDefault(); e.stopPropagation(); window.openWearableSync(); };
    });
  }
  // phi_fixes.js also wires #syncWearableBtn; run after it and keep ours on top
  [300, 1200, 3000].forEach(function (ms) { setTimeout(function () {
    var b = $("syncWearableBtn"); if (b) { b.dataset.wsWired = ""; }
    wire();
  }, ms); });
  document.addEventListener("DOMContentLoaded", wire);
})();
