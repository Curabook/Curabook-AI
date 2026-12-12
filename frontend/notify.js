/* Curabook — in-app notifications (bell), browser push, and Add-to-Home-Screen.
   Self-contained. Uses window._sb (Supabase) for auth, like the rest of the app. */
(function () {
  'use strict';
  var API = 'https://api.curabook.com';
  var panelOpen = false, items = [], pollTimer = null, deferredInstall = null;

  function $(id) { return document.getElementById(id); }
  function esc(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }

  function api(path, opts) {
    opts = opts || {};
    var sb = window._sb;
    if (!sb) return Promise.reject(new Error('not ready'));
    return sb.auth.getSession().then(function (r) {
      var s = r && r.data && r.data.session;
      if (!s) throw new Error('Not signed in');
      return fetch(API + path, {
        method: opts.method || 'GET',
        headers: { 'Authorization': 'Bearer ' + s.access_token, 'Content-Type': 'application/json' },
        body: opts.body ? JSON.stringify(opts.body) : undefined
      });
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (d) {
        if (!res.ok) throw new Error(d.error || 'Request failed');
        return d;
      });
    });
  }

  /* ── Environment helpers ─────────────────────────────────────────────── */
  var ua = navigator.userAgent || '';
  var isIOS = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  var isStandalone = (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) || window.navigator.standalone === true;
  var pushSupported = ('serviceWorker' in navigator) && ('PushManager' in window) && ('Notification' in window);

  function urlB64ToUint8(b64) {
    var pad = '='.repeat((4 - b64.length % 4) % 4);
    var raw = atob((b64 + pad).replace(/-/g, '+').replace(/_/g, '/'));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  function ago(iso) {
    var t = new Date(iso).getTime(); if (isNaN(t)) return '';
    var m = Math.round((Date.now() - t) / 60000);
    if (m < 1) return 'just now'; if (m < 60) return m + ' min ago';
    var h = Math.round(m / 60); if (h < 24) return h + ' h ago';
    var d = Math.round(h / 24); return d + (d === 1 ? ' day ago' : ' days ago');
  }

  /* ── Service worker ──────────────────────────────────────────────────── */
  function registerSW() {
    if (!('serviceWorker' in navigator)) return Promise.resolve(null);
    return navigator.serviceWorker.register('/sw.js').catch(function () { return null; });
  }

  /* ── Bell ────────────────────────────────────────────────────────────── */
  function injectStyles() {
    if ($('phiNotifCss')) return;
    var st = document.createElement('style'); st.id = 'phiNotifCss';
    st.textContent =
      '.phi-bell{position:relative}' +
      '.phi-bell-badge{position:absolute;top:2px;right:2px;min-width:16px;height:16px;padding:0 4px;border-radius:8px;background:#ef4444;color:#fff;font-size:.62rem;font-weight:700;line-height:16px;text-align:center;display:none}' +
      '.phi-np{position:fixed;top:56px;right:12px;width:min(360px,calc(100vw - 24px));max-height:70vh;overflow:auto;background:var(--surface,#11161d);color:var(--text,#e8edf3);border:1px solid var(--border,rgba(255,255,255,.12));border-radius:14px;box-shadow:0 12px 40px rgba(0,0,0,.45);z-index:9999;display:none}' +
      '.phi-np.open{display:block}' +
      '.phi-np-h{display:flex;justify-content:space-between;align-items:center;padding:12px 14px;border-bottom:1px solid var(--border,rgba(255,255,255,.1));font-weight:700;font-size:.9rem}' +
      '.phi-np-h button{background:none;border:0;color:var(--signal,#4ade80);font-size:.75rem;cursor:pointer}' +
      '.phi-np-i{padding:12px 14px;border-bottom:1px solid var(--border,rgba(255,255,255,.07));cursor:pointer}' +
      '.phi-np-i:last-child{border-bottom:0}' +
      '.phi-np-i.unread{background:rgba(74,222,128,.07)}' +
      '.phi-np-t{font-weight:600;font-size:.84rem;margin-bottom:3px}' +
      '.phi-np-b{font-size:.8rem;line-height:1.45;color:var(--text-2,#aab4c0)}' +
      '.phi-np-m{font-size:.68rem;color:var(--text-3,#7a8694);margin-top:5px}' +
      '.phi-np-e{padding:26px 16px;text-align:center;font-size:.82rem;color:var(--text-3,#7a8694)}' +
      '.phi-banner{position:fixed;left:12px;right:12px;bottom:calc(12px + env(safe-area-inset-bottom));max-width:440px;margin:0 auto;background:var(--surface,#11161d);color:var(--text,#e8edf3);border:1px solid var(--border,rgba(255,255,255,.14));border-radius:14px;padding:14px;z-index:9998;box-shadow:0 12px 40px rgba(0,0,0,.5);font-size:.82rem;line-height:1.5}' +
      '.phi-banner b{display:block;font-size:.9rem;margin-bottom:4px}' +
      '.phi-banner .row{display:flex;gap:8px;margin-top:10px}' +
      '.phi-banner button{flex:1;padding:9px 10px;border-radius:9px;border:1px solid var(--border,rgba(255,255,255,.14));background:transparent;color:inherit;font-size:.8rem;cursor:pointer}' +
      '.phi-banner button.go{background:var(--signal,#4ade80);color:#06210f;border-color:transparent;font-weight:700}';
    document.head.appendChild(st);
  }

  function ensureBell() {
    if ($('phiBell')) return;
    var host = document.querySelector('.topbar-right');
    if (!host) return;
    var b = document.createElement('button');
    b.id = 'phiBell'; b.className = 'topbar-icon-btn phi-bell'; b.setAttribute('aria-label', 'Notifications'); b.title = 'Notifications';
    b.innerHTML = '<i class="fa-solid fa-bell"></i><span class="phi-bell-badge" id="phiBellBadge"></span>';
    b.addEventListener('click', function (e) { e.stopPropagation(); togglePanel(); });
    host.insertBefore(b, host.firstChild);
    var p = document.createElement('div'); p.className = 'phi-np'; p.id = 'phiNp';
    p.addEventListener('click', function (e) { e.stopPropagation(); });
    document.body.appendChild(p);
    document.addEventListener('click', function () { if (panelOpen) togglePanel(false); });
  }

  function setBadge(n) {
    var el = $('phiBellBadge'); if (!el) return;
    el.textContent = n > 9 ? '9+' : String(n);
    el.style.display = n > 0 ? 'block' : 'none';
    try { if (navigator.setAppBadge) { n > 0 ? navigator.setAppBadge(n) : navigator.clearAppBadge(); } } catch (e) {}
  }

  function renderPanel() {
    var p = $('phiNp'); if (!p) return;
    var unread = items.filter(function (i) { return !i.read_at; }).length;
    var html = '<div class="phi-np-h"><span>Notifications</span>' + (unread ? '<button id="phiMarkAll">Mark all read</button>' : '') + '</div>';
    if (!items.length) {
      html += '<div class="phi-np-e">Nothing yet. Your daily check-ins will show up here.</div>';
    } else {
      html += items.map(function (i, idx) {
        return '<div class="phi-np-i' + (i.read_at ? '' : ' unread') + '" data-i="' + idx + '">' +
          '<div class="phi-np-t">' + esc(i.title) + '</div><div class="phi-np-b">' + esc(i.body) + '</div>' +
          '<div class="phi-np-m">' + esc(ago(i.created_at)) + '</div></div>';
      }).join('');
    }
    p.innerHTML = html;
    var ma = $('phiMarkAll'); if (ma) ma.addEventListener('click', markAllRead);
    Array.prototype.forEach.call(p.querySelectorAll('.phi-np-i'), function (el) {
      el.addEventListener('click', function () {
        var it = items[parseInt(el.getAttribute('data-i'), 10)];
        togglePanel(false);
        if (it && it.url && it.url.indexOf('/app') === 0 && typeof window.fillChat === 'function') { /* already in app */ }
      });
    });
  }

  function togglePanel(force) {
    panelOpen = typeof force === 'boolean' ? force : !panelOpen;
    var p = $('phiNp'); if (!p) return;
    p.classList.toggle('open', panelOpen);
    if (panelOpen) { renderPanel(); refresh().then(function () { if (panelOpen) renderPanel(); }); }
  }

  function markAllRead() {
    api('/api/notifications/read', { method: 'POST', body: {} }).then(function () {
      var now = new Date().toISOString();
      items.forEach(function (i) { if (!i.read_at) i.read_at = now; });
      setBadge(0); renderPanel();
    }).catch(function () {});
  }

  function refresh() {
    return api('/api/notifications').then(function (d) {
      items = d.notifications || []; setBadge(d.unread || 0);
    }).catch(function () {});
  }

  function startPolling() {
    if (pollTimer) return;
    refresh();
    pollTimer = setInterval(function () { if (!document.hidden) refresh(); }, 60000);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) refresh(); });
  }

  /* ── Push ────────────────────────────────────────────────────────────── */
  function pushState() {
    // 'unsupported' | 'needs-install' (iOS, not on Home Screen) | 'blocked' | 'on' | 'off'
    if (isIOS && !isStandalone) return Promise.resolve('needs-install');
    if (!pushSupported) return Promise.resolve('unsupported');
    if (Notification.permission === 'denied') return Promise.resolve('blocked');
    return navigator.serviceWorker.getRegistration('/sw.js').then(function (reg) {
      if (!reg) return 'off';
      return reg.pushManager.getSubscription().then(function (s) { return (s && Notification.permission === 'granted') ? 'on' : 'off'; });
    }).catch(function () { return 'off'; });
  }

  function enablePush() {
    if (!pushSupported) return Promise.reject(new Error('This browser does not support notifications.'));
    return Notification.requestPermission().then(function (perm) {
      if (perm !== 'granted') throw new Error('Notifications were not allowed in your browser.');
      return Promise.all([registerSW(), api('/api/push/key')]);
    }).then(function (r) {
      var key = r[1] && r[1].key;
      if (!key) throw new Error('Notifications are not switched on yet.');
      return navigator.serviceWorker.ready.then(function (reg) {
        return reg.pushManager.getSubscription().then(function (existing) {
          return existing || reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlB64ToUint8(key) });
        });
      });
    }).then(function (sub) {
      return api('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
    });
  }

  function disablePush() {
    return navigator.serviceWorker.getRegistration('/sw.js').then(function (reg) {
      return reg ? reg.pushManager.getSubscription() : null;
    }).then(function (sub) {
      var p = sub ? sub.unsubscribe().catch(function () {}) : Promise.resolve();
      return p.then(function () { return api('/api/push/unsubscribe', { method: 'POST', body: { endpoint: sub ? sub.endpoint : '' } }); });
    });
  }

  /* Renders the push section inside Notification settings */
  window.renderPushSettings = function (el, prefs) {
    if (!el) return;
    prefs = prefs || {};
    if (prefs.push_available === false) { el.innerHTML = ''; return; }
    pushState().then(function (st) {
      var h = '<div style="font-size:.72rem;font-weight:700;color:var(--text-3);text-transform:uppercase;letter-spacing:.08em;margin:6px 0 2px;">Phone &amp; browser alerts</div>';
      var msg = '<div id="npPushMsg" style="font-size:.74rem;line-height:1.5;min-height:16px;margin-top:6px;"></div>';
      if (st === 'needs-install') {
        h += '<div class="np-sub" style="margin:6px 0;line-height:1.5;">To get alerts on iPhone, first add Curabook to your Home Screen: tap <b>Share</b>, then <b>Add to Home Screen</b>, and open Curabook from there.</div>' +
             '<button class="sms-modal-cancel" id="npInstall" style="width:100%;">Show me how</button>';
      } else if (st === 'unsupported') {
        h += '<div class="np-sub" style="margin:6px 0;">This browser doesn\'t support alerts. The bell in the app still shows everything.</div>';
      } else if (st === 'blocked') {
        h += '<div class="np-sub" style="margin:6px 0;line-height:1.5;">Alerts are blocked for this site. Allow notifications in your browser\'s site settings, then come back here.</div>';
      } else {
        h += '<div class="np-row"><div><b>Alerts on this device</b><div class="np-sub">One a day, at the time you pick. Wording stays generic on your lock screen.</div></div>' +
             '<input type="checkbox" id="npPushOn" ' + (st === 'on' ? 'checked' : '') + ' style="width:20px;height:20px;accent-color:var(--signal);"></div>';
      }
      h += msg;
      el.innerHTML = h;
      var inst = $('npInstall'); if (inst) inst.addEventListener('click', function () { showInstallGuide(); });
      var cb = $('npPushOn');
      if (cb) cb.addEventListener('change', function () {
        var m = $('npPushMsg'); cb.disabled = true;
        var job = cb.checked ? enablePush() : disablePush();
        job.then(function () {
          if (m) { m.style.color = 'var(--signal)'; m.textContent = cb.checked ? 'Alerts are on for this device.' : 'Alerts are off for this device.'; }
        }).catch(function (e) {
          cb.checked = !cb.checked;
          if (m) { m.style.color = '#ef4444'; m.textContent = e.message || 'Something went wrong.'; }
        }).then(function () { cb.disabled = false; });
      });
    });
  };

  /* ── Add to Home Screen ──────────────────────────────────────────────── */
  window.addEventListener('beforeinstallprompt', function (e) { e.preventDefault(); deferredInstall = e; maybeShowBanner(); });
  window.addEventListener('appinstalled', function () { deferredInstall = null; removeBanner(); try { localStorage.setItem('phi_a2hs_done', '1'); } catch (e) {} });

  function removeBanner() { var b = $('phiBanner'); if (b) b.remove(); }

  function showBanner(html, onGo, goLabel) {
    removeBanner();
    var b = document.createElement('div'); b.className = 'phi-banner'; b.id = 'phiBanner';
    b.innerHTML = html + '<div class="row"><button id="phiBannerNo">Not now</button><button class="go" id="phiBannerGo">' + esc(goLabel) + '</button></div>';
    document.body.appendChild(b);
    $('phiBannerNo').addEventListener('click', function () { try { localStorage.setItem('phi_a2hs_dismiss', String(Date.now())); } catch (e) {} removeBanner(); });
    $('phiBannerGo').addEventListener('click', function () { removeBanner(); onGo(); });
  }

  function showInstallGuide() {
    removeBanner();
    var b = document.createElement('div'); b.className = 'phi-banner'; b.id = 'phiBanner';
    var steps = isIOS
      ? '1. Tap the <b style="display:inline">Share</b> button in Safari (the square with an arrow).<br>2. Scroll and tap <b style="display:inline">Add to Home Screen</b>.<br>3. Tap <b style="display:inline">Add</b>, then open Curabook from your Home Screen.'
      : 'Open your browser menu and choose <b style="display:inline">Install app</b> or <b style="display:inline">Add to Home screen</b>.';
    b.innerHTML = '<b>Add Curabook to your Home Screen</b>It opens like an app, full screen, straight from curabook.com. Nothing to download from a store.<div style="margin-top:8px;">' + steps + '</div><div class="row"><button class="go" id="phiBannerNo">Got it</button></div>';
    document.body.appendChild(b);
    $('phiBannerNo').addEventListener('click', removeBanner);
  }

  function maybeShowBanner() {
    if (isStandalone) return;
    try {
      if (localStorage.getItem('phi_a2hs_done')) return;
      var d = parseInt(localStorage.getItem('phi_a2hs_dismiss') || '0', 10);
      if (d && Date.now() - d < 14 * 86400000) return;
      // let people settle in first: only after their 3rd visit
      var v = parseInt(localStorage.getItem('phi_visits') || '0', 10);
      if (v < 3) return;
    } catch (e) { return; }
    var intro = '<b>Keep Curabook one tap away</b>Add it to your Home Screen. It opens full screen like an app, and it is the same secure site, with no app store in between.';
    if (deferredInstall) {
      showBanner(intro, function () { deferredInstall.prompt(); deferredInstall = null; }, 'Add');
    } else if (isIOS) {
      showBanner(intro, showInstallGuide, 'Show me how');
    }
  }

  function countVisit() {
    try {
      var last = sessionStorage.getItem('phi_visit_counted');
      if (last) return;
      sessionStorage.setItem('phi_visit_counted', '1');
      localStorage.setItem('phi_visits', String(parseInt(localStorage.getItem('phi_visits') || '0', 10) + 1));
    } catch (e) {}
  }

  window.phiNotify = { refresh: refresh, enablePush: enablePush, disablePush: disablePush, pushState: pushState, installGuide: showInstallGuide };

  /* ── Boot ────────────────────────────────────────────────────────────── */
  function boot() {
    injectStyles(); ensureBell(); countVisit(); registerSW();
    var tries = 0;
    (function waitAuth() {
      if (window._sb) {
        window._sb.auth.getSession().then(function (r) {
          if (r && r.data && r.data.session) { startPolling(); setTimeout(maybeShowBanner, 4000); }
          else if (++tries < 20) setTimeout(waitAuth, 1500);
        });
      } else if (++tries < 20) setTimeout(waitAuth, 1000);
    })();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
