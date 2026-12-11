/**
 * pricing.js — single source of truth for the upgrade paywall, prices and partner codes.
 * Loaded LAST in app.html, so it replaces the older showUpgradeModal / initiatePayPalCheckout
 * copies in script.js and phi_fixes.js.
 *
 *   Shield Monthly  $24.99 / month
 *   Shield Annual   $249 / year  (2 months free)
 *   Partner code    first payment: $10 off monthly, $20 off annual (server decides; this file only displays)
 */
(function () {
  "use strict";

  var API = ["localhost", "127.0.0.1", "0.0.0.0"].indexOf(location.hostname) >= 0
    ? "http://localhost:5000" : "https://api.curabook.com";
  var CODE_KEY = "phi_partner_code";

  var PRICES = { monthly: 24.99, annual: 249 };
  window.CURABOOK_PRICING = PRICES;

  // state for the open modal
  var S = { code: "", partner: "", discounts: null };

  function money(n) { return "$" + (Math.round(n * 100) % 100 === 0 ? String(Math.round(n)) : n.toFixed(2)); }
  function $(id) { return document.getElementById(id); }
  function store(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) {} }
  function load(k) { try { return localStorage.getItem(k) || ""; } catch (e) { return ""; } }

  async function authHeaders() {
    var sb = window._sb;
    if (!sb) return null;
    var r = await sb.auth.getSession();
    var s = r && r.data && r.data.session;
    return s ? { "Authorization": "Bearer " + s.access_token, "Content-Type": "application/json" } : null;
  }

  // What does the user pay for the first payment, given the current code state?
  function firstPay(plan) {
    var d = S.discounts && S.discounts[plan];
    if (S.code && d && d.available) return { amount: d.first_payment, off: d.off, discounted: true };
    return { amount: PRICES[plan], off: 0, discounted: false };
  }

  function priceHtml(plan) {
    var f = firstPay(plan), unit = plan === "annual" ? "/yr" : "/mo";
    if (!f.discounted) return money(f.amount) + '<span class="pw-unit">' + unit + "</span>";
    return '<s class="pw-was">' + money(PRICES[plan]) + "</s> " + money(f.amount);
  }

  function paintPrices() {
    var a = $("ppAnnualPrice"), m = $("ppMonthlyPrice");
    if (a) a.innerHTML = priceHtml("annual");
    if (m) m.innerHTML = priceHtml("monthly");
    var mn = $("ppMonthlyNote");
    if (mn) mn.textContent = firstPay("monthly").discounted
      ? "First month " + money(firstPay("monthly").amount) + ", then " + money(PRICES.monthly) + "/mo" : "";
    var note = $("ppAnnualNote");
    if (note) note.textContent = S.code && firstPay("annual").discounted
      ? "First year " + money(firstPay("annual").amount) + ", then " + money(PRICES.annual) + "/yr · cancel anytime"
      : "That's $20.75/month · 2 months free";
  }

  function setCodeStatus(msg, kind) {
    var el = $("ppCodeStatus");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = kind === "ok" ? "var(--signal,#00d4c8)" : kind === "err" ? "var(--danger,#f87171)" : "var(--text-3,#9aa3b0)";
  }

  async function applyCode(raw, silent) {
    var code = String(raw || "").replace(/[^A-Za-z0-9]/g, "").toUpperCase();
    if (!code) { setCodeStatus("Enter your code first.", "err"); return false; }
    try {
      var r = await fetch(API + "/api/partner/validate", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: code })
      });
      var d = await r.json().catch(function () { return {}; });
      if (!d.valid) {
        if (!silent) setCodeStatus(d.error || "That code isn't valid.", "err");
        return false;
      }
      S.code = d.code; S.partner = d.partner_name || ""; S.discounts = d.discounts || null;
      store(CODE_KEY, d.code);
      paintPrices();
      var live = S.discounts && (S.discounts.annual.available || S.discounts.monthly.available);
      if (live) {
        setCodeStatus("✓ Code " + d.code + (S.partner ? " (" + S.partner + ")" : "") +
          " applied — $20 off annual or $10 off monthly, first payment only.", "ok");
      } else {
        setCodeStatus("✓ Code " + d.code + " saved. Your discount will show at checkout.", "ok");
      }
      return true;
    } catch (e) {
      if (!silent) setCodeStatus("Couldn't check the code. Please try again.", "err");
      return false;
    }
  }

  async function loadExistingCode() {
    // 1) a code already attached to this account (works on any device)
    try {
      var h = await authHeaders();
      if (h) {
        var r = await fetch(API + "/api/partner/mine", { headers: h });
        if (r.ok) {
          var d = await r.json();
          if (d.code) {
            S.code = d.code; S.partner = d.partner_name || ""; S.discounts = d.discounts || null;
            store(CODE_KEY, d.code);
            var inp = $("ppCodeInput"); if (inp) inp.value = d.code;
            var row = $("ppCodeRow"); if (row) row.style.display = "block";
            paintPrices();
            setCodeStatus("✓ Code " + d.code + " applied — discount on your first payment.", "ok");
            return;
          }
        }
      }
    } catch (e) {}
    // 2) a code this browser saw earlier (e.g. from a dietitian's link)
    var saved = load(CODE_KEY);
    if (saved) {
      var inp2 = $("ppCodeInput"); if (inp2) inp2.value = saved;
      var row2 = $("ppCodeRow"); if (row2) row2.style.display = "block";
      await applyCode(saved, true);
    }
  }

  window.closeUpgradeModal = function () { var m = $("upgradeModal"); if (m) m.remove(); };

  window.showUpgradeModal = function (reason) {
    var old = $("upgradeModal"); if (old) old.remove();
    S = { code: "", partner: "", discounts: null };

    var features = [
      ["fa-syringe", "Live drug level tracker"], ["fa-file-medical", "Unlimited lab uploads"],
      ["fa-brain", "Full AI health memory"], ["fa-shield-halved", "PA appeal generator"],
      ["fa-chart-line", "Cliff signal detection"], ["fa-stethoscope", "Doctor visit prep"]
    ];
    var notice = reason === "upload"
      ? '<div class="pw-notice"><i class="fa-solid fa-triangle-exclamation"></i><span><strong>You\'ve used your 3 free lab reports.</strong> Upgrade for unlimited uploads and full cliff detection.</span></div>'
      : "";

    var modal = document.createElement("div");
    modal.id = "upgradeModal";
    modal.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.78);z-index:9999;display:flex;align-items:center;justify-content:center;padding:16px;overflow-y:auto;";
    modal.innerHTML =
      '<style>' +
      '#upgradeModal .pw-card{background:var(--surface,#111318);border:1px solid var(--border-2,rgba(255,255,255,.13));border-radius:20px;padding:26px 22px 22px;max-width:420px;width:100%;box-shadow:0 32px 80px rgba(0,0,0,.6);position:relative;max-height:94vh;overflow-y:auto}' +
      '#upgradeModal .pw-notice{background:rgba(251,191,36,.12);border:1px solid rgba(251,191,36,.3);border-radius:10px;padding:10px 13px;margin-bottom:14px;font-size:.8rem;color:var(--amber,#fbbf24);display:flex;gap:8px;align-items:flex-start}' +
      '#upgradeModal .pw-btn{width:100%;padding:13px 16px;border-radius:12px;font-size:.9rem;cursor:pointer;font-family:inherit;display:flex;align-items:center;justify-content:space-between;gap:8px}' +
      '#upgradeModal .pw-btn span{white-space:nowrap}' +
      '#upgradeModal .pw-unit{font-size:.72rem;font-weight:500;opacity:.8}' +
      '#upgradeModal .pw-was{opacity:.55;font-weight:400;font-size:.8rem}' +
      '</style>' +
      '<div class="pw-card">' +
        '<div style="position:absolute;top:0;left:0;right:0;height:3px;background:linear-gradient(90deg,var(--signal,#00d4c8),#00a89e);border-radius:20px 20px 0 0"></div>' +
        '<button onclick="closeUpgradeModal()" aria-label="Close" style="position:absolute;top:14px;right:14px;width:30px;height:30px;border-radius:8px;border:none;background:var(--surface-3,#23272f);color:var(--text-2,#9aa3b0);cursor:pointer">✕</button>' +
        '<h2 style="font-size:1.15rem;font-weight:700;color:var(--text,#f0f2f5);margin:0 36px 4px 0">Upgrade to Shield</h2>' +
        '<p style="font-size:.76rem;color:var(--text-3,#9aa3b0);margin:0 0 16px">Full access · HSA/FSA eligible · cancel anytime</p>' +
        notice +
        '<div style="background:var(--surface-2,#1a1d24);border:1px solid var(--border,rgba(255,255,255,.07));border-radius:12px;padding:13px 14px;margin-bottom:16px">' +
          '<div style="display:grid;grid-template-columns:1fr 1fr;gap:7px 12px">' +
          features.map(function (f) {
            return '<div style="display:flex;align-items:center;gap:7px;font-size:.78rem;color:var(--text-2,#9aa3b0)"><i class="fa-solid ' + f[0] + '" style="color:var(--signal,#00d4c8);font-size:.7rem;width:14px;text-align:center"></i>' + f[1] + '</div>';
          }).join("") +
          '</div></div>' +
        '<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:12px">' +
          '<button id="ppAnnualBtn" class="pw-btn" onclick="initiatePayPalCheckout(\'annual\')" style="background:var(--signal,#00d4c8);color:#0a0b0e;border:none;font-weight:700;box-shadow:0 4px 20px var(--signal-glow,rgba(0,212,200,.25))">' +
            '<span style="display:flex;align-items:center;gap:8px">Shield Annual <span style="font-size:.58rem;font-weight:700;background:rgba(0,0,0,.2);padding:2px 7px;border-radius:20px">2 MONTHS FREE</span></span>' +
            '<span id="ppAnnualPrice" style="font-size:1rem"></span></button>' +
          '<div id="ppAnnualNote" style="font-size:.68rem;color:var(--text-3,#9aa3b0);text-align:center;margin-bottom:4px"></div>' +
          '<button id="ppMonthlyBtn" class="pw-btn" onclick="initiatePayPalCheckout(\'monthly\')" style="background:var(--surface-3,#23272f);color:var(--text,#f0f2f5);border:2px solid var(--border-2,rgba(255,255,255,.13));font-weight:600">' +
            '<span>Shield Monthly</span><span id="ppMonthlyPrice" style="font-size:1rem"></span></button>' +
          '<div id="ppMonthlyNote" style="font-size:.68rem;color:var(--text-3,#9aa3b0);text-align:center"></div>' +
        '</div>' +
        '<div style="text-align:center;margin-bottom:10px">' +
          '<a href="#" id="ppCodeToggle" style="font-size:.74rem;color:var(--signal,#00d4c8);text-decoration:none">Have a partner or dietitian code?</a>' +
          '<div id="ppCodeRow" style="display:none;margin-top:8px">' +
            '<div style="display:flex;gap:6px">' +
              '<input id="ppCodeInput" type="text" placeholder="Enter code" autocomplete="off" autocapitalize="characters" maxlength="24" style="flex:1;min-width:0;padding:10px 12px;border-radius:10px;border:1px solid var(--border-2,rgba(255,255,255,.13));background:var(--surface-2,#1a1d24);color:var(--text,#f0f2f5);font-size:.85rem;text-transform:uppercase;letter-spacing:.06em">' +
              '<button id="ppCodeApply" style="padding:0 16px;border-radius:10px;border:1px solid var(--signal,#00d4c8);background:transparent;color:var(--signal,#00d4c8);font-weight:600;font-size:.82rem;cursor:pointer">Apply</button>' +
            '</div>' +
            '<div id="ppCodeStatus" style="font-size:.72rem;margin-top:6px;min-height:16px;line-height:1.4"></div>' +
          '</div>' +
        '</div>' +
        '<div id="upgradeStatus" style="text-align:center;font-size:.78rem;color:var(--text-3,#9aa3b0);min-height:18px;margin-bottom:6px"></div>' +
        '<p style="font-size:.67rem;color:var(--text-3,#9aa3b0);text-align:center;line-height:1.6;margin:0"><i class="fa-solid fa-lock" style="font-size:.6rem;margin-right:3px"></i>Secure via PayPal · No card stored · Cancel anytime</p>' +
      '</div>';

    modal.addEventListener("click", function (e) { if (e.target === modal) window.closeUpgradeModal(); });
    document.body.appendChild(modal);

    paintPrices();
    $("ppCodeToggle").onclick = function (e) {
      e.preventDefault();
      $("ppCodeRow").style.display = "block";
      $("ppCodeInput").focus();
    };
    $("ppCodeApply").onclick = function () { applyCode($("ppCodeInput").value, false); };
    $("ppCodeInput").addEventListener("keydown", function (e) { if (e.key === "Enter") applyCode(this.value, false); });
    loadExistingCode();
  };

  window.initiatePayPalCheckout = async function (plan) {
    plan = plan === "annual" ? "annual" : "monthly";
    var btn = $(plan === "annual" ? "ppAnnualBtn" : "ppMonthlyBtn");
    var status = $("upgradeStatus");
    var label = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner" style="animation:spin .7s linear infinite"></i> Connecting…'; }
    if (status) { status.style.color = "var(--text-3,#9aa3b0)"; status.textContent = "Setting up your subscription…"; }
    try {
      var h = await authHeaders();
      if (!h) throw new Error("Please sign in first.");
      // a code typed in the box but not yet applied still counts
      var typed = $("ppCodeInput") && $("ppCodeInput").value;
      var code = S.code || String(typed || load(CODE_KEY) || "").replace(/[^A-Za-z0-9]/g, "").toUpperCase();
      var res = await fetch(API + "/api/payment/paypal/create-subscription", {
        method: "POST", headers: h, body: JSON.stringify({ plan: plan, code: code || undefined })
      });
      var data = await res.json().catch(function () { return {}; });
      if (!res.ok) throw new Error(data.error || "Payment setup failed. Please try again.");
      if (!data.approve_url) throw new Error("PayPal did not return a checkout URL.");
      if (status) status.textContent = "Redirecting to PayPal…";
      window.location.href = data.approve_url;
    } catch (e) {
      if (status) { status.textContent = e.message; status.style.color = "var(--danger,#f87171)"; }
      if (btn) { btn.disabled = false; btn.innerHTML = label; }
    }
  };
  window.initUpgrade = window.initiatePayPalCheckout;
})();
