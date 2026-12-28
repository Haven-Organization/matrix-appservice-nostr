"""The widget's page (``GET /widget``): one HTML document, whose CSS and
script are served as files of their own by ``bridge.widget``.

Its shell, components, styles and helpers are ``bridge.widget_ui``, the
same files as in the sibling bridges, so the three widgets look and behave
alike; only the accent color (purple here) and the sections that depend on
the network differ. It imports only the standard library, so that
``bridge.widget_export`` runs without the bridge's dependencies.
"""

import json
from pathlib import Path

from bridge.defaults import (
    DEFAULT_DISCOVERY_RELAYS,
    DEFAULT_FALLBACK_RELAYS,
    DEFAULT_PUBLISH_RELAYS,
    DEFAULT_SEARCH_RELAYS,
    DEFAULT_WEB_VIEWER_URL,
)
from bridge.widget_ui import Page, build_page

# Where the page reads from without a bridge, unless a bundled copy's
# config.json says otherwise: as a bridge with nothing configured would.
DEFAULT_SOURCES = {
    "relays": list(dict.fromkeys(DEFAULT_PUBLISH_RELAYS + DEFAULT_FALLBACK_RELAYS)),
    "discovery_relays": list(DEFAULT_DISCOVERY_RELAYS),
    "search_relays": list(DEFAULT_SEARCH_RELAYS),
    "web_viewer_url": DEFAULT_WEB_VIEWER_URL,
}

PAGE = Page(build_page(r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nostr</title>
<link rel="icon" href="/widget/icon">
<style>
/*UI_CSS*/
  /* Nostr: purple where Haven is green. */
  :root { --accent: #662482; --accent-hover: #57206f; --accent-pressed: #491a5e; --accent-subtle: #f1e6f6; --accent-line: #cfa9e0; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) { --accent: #9171f9; --accent-hover: #9e87fc; --accent-pressed: #ad9cfe; --accent-subtle: #2c0080; --accent-line: #3d0c9c; }
  }
  :root[data-theme="dark"] { --accent: #9171f9; --accent-hover: #9e87fc; --accent-pressed: #ad9cfe; --accent-subtle: #2c0080; --accent-line: #3d0c9c; }
</style>
</head>
<body>
  <div id="shell">
    <nav id="sidebar"><div id="sidebar-nav"></div></nav>
    <main id="content"><div id="app"></div></main>
  </div>
  <div id="toast" class="toast" role="status"></div>
  <button id="scroll-top-btn" class="round-btn scroll-top-btn" type="button" title="Scroll to top" aria-label="Scroll to top"></button>
  <button id="mobile-menu-btn" class="round-btn mobile-menu-btn" type="button" title="Menu" aria-label="Menu"></button>

<script>
(function () {
  "use strict";
  const params = pageParams();
  const widgetId = params.get("widgetId") || "";
  const theme = params.get("theme") || "";
  if (theme.indexOf("dark") !== -1) document.documentElement.setAttribute("data-theme", "dark");
  else if (theme.indexOf("light") !== -1) document.documentElement.setAttribute("data-theme", "light");

  // Which bridge this is, as server well-knowns and manifests name it.
  const BRIDGE_KIND = "nostr";

/*UI_JS*/

/*DIRECT_JS*/

/*SIGNER_JS*/

  // -- Matrix Widget API (postMessage) ---------------------------------------
  // Every bridge action goes through the bridge's own API, signed in with the verified OpenID identity. The one
  // capability asked for, MSC2931 navigate, only lets the client jump to a
  // matrix.to link for the user. Signing in needs the client around the
  // widget, so it also asks not to be popped out.
  const NAVIGATE_CAPABILITY = "org.matrix.msc2931.navigate";
  let reqCounter = 0;
  const pending = {};

  onClient((event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.widgetId && widgetId && msg.widgetId !== widgetId) return;
    if (widgetHost.handle(msg)) return;

    if (msg.api === "fromWidget" && msg.requestId && pending[msg.requestId] && "response" in msg) {
      const resolve = pending[msg.requestId];
      delete pending[msg.requestId];
      resolve(msg.response);
      return;
    }
    if (msg.api === "toWidget" && msg.action === "capabilities") {
      toClient(Object.assign({}, msg, { response: { capabilities: widgetHost.capabilities(["io.element.requires_client", NAVIGATE_CAPABILITY]) } }));
      return;
    }
    if (msg.api === "toWidget" && msg.action === "openid_credentials") {
      toClient(Object.assign({}, msg, { response: {} }));
      if (openIdResolve) {
        const resolve = openIdResolve;
        openIdResolve = null;
        resolve(msg.data);
      }
      return;
    }
    if (msg.api === "toWidget" && msg.requestId) {
      toClient(Object.assign({}, msg, { response: {} }));
    }
  });

  // Resolves null on timeout, so a client that never answers can't leave
  // the widget waiting forever.
  function sendFromWidget(action, data, timeoutMs) {
    return new Promise((resolve) => {
      const requestId = "req-" + (reqCounter++) + "-" + Date.now();
      let settled = false;
      pending[requestId] = (response) => {
        if (settled) return;
        settled = true;
        resolve(response);
      };
      toClient({ api: "fromWidget", widgetId, requestId, action, data: data || {} });
      if (timeoutMs) {
        setTimeout(() => {
          if (settled) return;
          settled = true;
          delete pending[requestId];
          resolve(null);
        }, timeoutMs);
      }
    });
  }

  function navigateViaWidgetApi(uri) {
    return sendFromWidget(NAVIGATE_CAPABILITY, { uri }, 2000);
  }

  // Every matrix.to link asks the client to jump there (MSC2931), falling
  // back to a new tab. Mentions and post references in post text open in
  // the widget instead.
  document.addEventListener("click", (e) => {
    const inWidget = e.target.closest("a[data-pubkey], a[data-ref]");
    if (inWidget) {
      e.preventDefault();
      e.stopPropagation();
      if (inWidget.dataset.pubkey) openAccountProfile(inWidget.dataset.pubkey);
      else openThreadView(inWidget.dataset.ref);
      return;
    }
    const anchor = e.target.closest('a[href^="https://matrix.to/#"]');
    if (!anchor) return;
    e.preventDefault();
    const uri = anchor.href;
    navigateViaWidgetApi(uri).then((response) => {
      if (!response || response.error) window.open(uri, "_blank", "noopener");
    });
  }, true);

  let openIdResolve = null;

  async function getOpenIdToken() {
    const first = await sendFromWidget("get_openid", {}, 15000);
    if (first === null) throw new Error("Timed out waiting for the client to respond. Try Cancel below, or closing and reopening this widget.");
    if (first.state === "allowed") return first;
    if (first.state === "blocked") throw new Error("Your client refused to tell the widget who you are.");
    return new Promise((resolve, reject) => {
      openIdResolve = resolve;
      setTimeout(() => {
        if (openIdResolve) { openIdResolve = null; reject(new Error("Timed out waiting for approval.")); }
      }, 60000);
    });
  }

  sendFromWidget("content_loaded", {});
  widgetHost.attach(sendFromWidget);

  // -- bridge API -----------------------------------------------------------

  let sessionId = null;
  // Someone of another homeserver without a grant here: the bridge loads
  // nothing for them, so only these are asked of it.
  let outsider = false;
  const FOR_OUTSIDERS = /^\/widget\/api\/(session|context|ping|my_avatar$|prefs$|direct_login\/)/;
  // Matrix-only access (a grant with no Nostr identity): signed in to browse,
  // but the bridge refuses every action, so they aren't sent.
  let readOnly = false;
  const READ_ONLY = "Your access to this bridge is Matrix-only: you can join its rooms, but nothing you do is bridged.";
  const FOR_READ_ONLY = /^\/widget\/api\/(session|prefs$|known\/|browse\/|delete_profile$)/;

  async function establishSession() {
    const creds = await getOpenIdToken();
    const session = await api("/widget/api/session", {
      method: "POST",
      body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
    });
    if (tooOld(session) || !acceptSession(session)) throw new Error(NO_BRIDGE);
    sessionId = session.session_id; outsider = !!session.outsider; readOnly = !!session.read_only;
  }

  // A session with the bridge the user's own homeserver lists (ui.js
  // homeBridgeOf), which then answers everything this page asks; null, and
  // this bridge kept, if there is none or it won't have them.
  async function signInAtHome(creds) {
    const base = await homeBridgeOf(creds.matrix_server_name);
    if (!base) return null;
    const before = bridge.base;
    bridge.base = base;
    try {
      const session = await api("/widget/api/session", {
        method: "POST",
        body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
      });
      if (!session.outsider && speaksOurApi(session)) return session;
    } catch (e) {}
    bridge.base = before;
    return null;
  }

  // A bundled copy older than its bridge has to do without it.
  function tooOld(session) {
    if (!(session.api_min > WIDGET_API)) return false;
    bridge.absent = true;
    bridge.why = "old";
    sessionId = null;
    return true;
  }

  // One re-sign-in shared by every call that finds the session gone.
  let sessionRefreshPromise = null;
  function refreshSession() {
    if (!sessionRefreshPromise) {
      sessionRefreshPromise = establishSession().finally(() => { sessionRefreshPromise = null; });
    }
    return sessionRefreshPromise;
  }

  // Requests made before sign-in finishes wait for it, so the page can be
  // drawn meanwhile. Set by start().
  let signIn = null;

  async function api(path, opts, _isRetry) {
    opts = opts || {};
    if (!sessionId && signIn && path !== "/widget/api/session") await signIn.done;
    if (bridge.absent) throw new Error(NO_BRIDGE);
    if (outsider && !FOR_OUTSIDERS.test(path)) throw new Error("That needs a profile.");
    if (readOnly && opts.method && opts.method !== "GET" && !FOR_READ_ONLY.test(path)) throw new Error(READ_ONLY);
    const headers = Object.assign(opts.raw ? {} : { "Content-Type": "application/json" }, opts.headers || {});
    if (sessionId) headers["Authorization"] = "Bearer " + sessionId;
    let body;
    if (opts.raw) body = opts.raw;
    else if (opts.body) body = JSON.stringify(opts.body);
    const res = await fetch(bridge.url(path), { method: opts.method || "GET", headers, body });
    if (res.status === 401 && !_isRetry && path !== "/widget/api/session") {
      try {
        await refreshSession();
        return api(path, opts, true);
      } catch (e) { /* the error below says what's wrong */ }
    }
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw Object.assign(new Error(errorMessage(data, res.status)), { status: res.status });
    // What the bot says of it, after any "Done."
    if (Array.isArray(data.messages)) setTimeout(() => toast(data.messages.join("\n\n"), true), 50);
    return data;
  }

  function errorMessage(data, status) {
    const detail = data && data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail.map((d) => (d && typeof d === "object" && d.msg) ? d.msg : JSON.stringify(d)).join("; ");
    }
    if (detail && typeof detail === "object") {
      if (typeof detail.message === "string" && detail.message) return detail.message;
      try { return JSON.stringify(detail); } catch (e) {}
    }
    return "Request failed (" + status + ")";
  }

  // Runs an action, then reloads the context.
  async function doAction(path, body, busyBtn) {
    if (busyBtn) busyBtn.disabled = true;
    try {
      const data = await api(path, { method: "POST", body: body || {} });
      toast((data && data.message) || "Done.", true);
      await loadContext();
      return data;
    } catch (e) {
      toast(e.message, false);
    } finally {
      if (busyBtn) busyBtn.disabled = false;
    }
  }

  function matrixToUrl(roomId, eventId) {
    let url = "https://matrix.to/#/" + encodeURIComponent(roomId);
    if (eventId) url += "/" + encodeURIComponent(eventId);
    return url;
  }

  function copyText(text) {
    try { navigator.clipboard.writeText(text); toast("Copied.", true); } catch (e) { toast("Couldn't copy.", false); }
  }

  let ctx = null;
  // Until ctx arrives, the parts of the last visit's that the page is drawn with.
  const HINTS_STORAGE_KEY = "nostr-bridge-hints";
  const hints = recall(HINTS_STORAGE_KEY);
  function known() { return ctx || hints; }

  const NO_BRIDGE = "That needs a Nostr bridge, and there's none for your homeserver here.";
  // The bridge's own defaults (bridge.config), for where there is no bridge;
  // a bundled copy's config.json can name others.
  const DEFAULT_SOURCES = /*DEFAULT_SOURCES*/null;
  // What the bridge would say of someone it doesn't serve, said by the page
  // itself where there is no bridge.
  function localContext() {
    const user = userFromAddress(params);
    const localpart = user.slice(1, user.indexOf(":"));
    const or = (key, fallback) => { const named = bundleList(key); return named.length ? named : fallback; };
    return {
      user: user, domain: "", prefix: "[", ids: [], admin: false, is_admin: false, has_profile: false, can_import: false,
      profile: { access: "none", handle: user ? localpart + "@" + user.slice(user.indexOf(":") + 1) : "", display_name: localpart, custom: false }, max_ids: 0,
      web_viewer_url: typeof bundle.web_viewer_url === "string" && /^https:\/\//.test(bundle.web_viewer_url) ? bundle.web_viewer_url : DEFAULT_SOURCES.web_viewer_url,
      relays: or("relays", DEFAULT_SOURCES.relays), discovery_relays: or("discovery_relays", DEFAULT_SOURCES.discovery_relays),
      search_relays: or("search_relays", DEFAULT_SOURCES.search_relays), backfill_default: 0, no_bridge: bridge.why || "none",
    };
  }
  function rememberHints() {
    remember(HINTS_STORAGE_KEY, { is_admin: ctx.is_admin, has_profile: ctx.has_profile, can_import: ctx.can_import, relays: ctx.relays, discovery_relays: ctx.discovery_relays, search_relays: ctx.search_relays, web_viewer_url: ctx.web_viewer_url });
  }
  const NAV_ITEMS = [
    { id: "home", label: "Home", icon: "public" },
    { id: "communities", label: "Communities", icon: "group" },
    { id: "profile", label: "Profile", icon: "user-profile-solid" },
    { id: "settings", label: "Settings", icon: "settings" },
    { id: "admin", label: "Admin", icon: "admin" },
  ];
  let currentTab = "home";
  // Pages opened over a section; "Back" returns to the section as it was.
  let profileView = null;
  let threadView = null;
  let createIdentityView = false;
  let communityView = null;
  let adminSubTab = "access";
  let settingsSubTab = "general";
  let mobileMenuOpen = false;

  function clearOverlays() {
    profileView = null; threadView = null; createIdentityView = false; communityView = null;
  }

  // -- identity (sidebar card) ------------------------------------------------

  function activeId() {
    return (ctx && ctx.ids.find((i) => i.active)) || (ctx && ctx.ids[0]) || null;
  }

  function canCreateMore() {
    return ctx.is_admin || ctx.ids.length < ctx.max_ids;
  }

  // Who the post buttons act as: an identity of the bridge's, or the user's
  // own account. Click for the others, and for adding one.
  function renderIdentityCard(bar) {
    if (!ctx) return;
    const remote = actingRemote();
    if (remote) {
      const p = remoteProfile(remote);
      bar.appendChild(identityCard(avatarEl(p.avatar, p.name), p.name, p.handle, openAccounts));
      return;
    }
    if (!ctx.has_profile) {
      bar.appendChild(identityCard(icon("plus"), ctx.profile.access === "eligible" ? "Create profile" : "Sign in", "", openAccounts));
      return;
    }
    const active = activeId();
    const name = active ? (active.display_name || active.handle) : "\u2026";
    bar.appendChild(identityCard(avatarEl(active && active.avatar_url, name), name, active ? active.handle : "", openAccounts));
  }

  // body: what the bridge is asked to switch to; null when it's on it already.
  function switchIdentity(body) {
    (body ? api("/widget/api/switch", { method: "POST", body: body }) : Promise.resolve())
      .then(() => { setActing("bridge"); return body ? loadContext() : render(); })
      .catch((e) => toast(e.message, false));
  }

  function openAccounts() {
    const remote = actingRemote();
    const accounts = !ctx.has_profile ? [] : ctx.ids.map((i) => ({
      avatar: i.avatar_url, name: i.display_name || i.name, handle: i.handle, current: !remote && i === activeId(),
      pick: () => switchIdentity(i.active ? null : { id: String(i.number) }),
    }));
    // Without a profile the bridge can still act, as an identity it makes.
    if (!ctx.has_profile && bridgeUsable()) accounts.push({ avatar: "", name: "My bridge identity", handle: "", current: !remote, pick: () => { setActing("bridge"); render(); } });
    const usable = ownKeys.posting().map((a) => a.pubkey);
    ownKeys.all().forEach((a) => accounts.push(Object.assign(remoteProfile(a), {
      current: !!remote && remote.pubkey === a.pubkey,
      // An extension's key, where the page has no extension.
      pick: usable.includes(a.pubkey) ? () => { setActing(a.pubkey); render(); } : null,
      leave: { label: "Forget", run: () => { ownKeys.drop(a.pubkey); leftAccount(a.pubkey); } },
    })));
    const add = [];
    if (ctx.has_profile ? canCreateMore() : ctx.profile.access === "eligible") add.push({ label: ctx.has_profile ? "New bridge identity" : "Create bridge profile", run: ctx.has_profile ? openCreateIdentity : openProfileTab });
    if (bridge.offer) add.push({ label: "Sign in to the bridge", run: () => signInToBridge("Nostr") });
    add.push({ label: "Use your own Nostr key", run: () => signInToPost() });
    accountSwitcher({ text: "Who Reply, Repost, Quote and Like act as here. Your own Nostr key acts from this browser through its signer: the key stays in the signer, and the bridge never sees any of it.", accounts: accounts, add: add });
  }
  // One of the user's own accounts was signed out of here.
  function leftAccount(id) {
    remoteProfiles.drop(id);
    remoteFound.clear();
    render();
    openAccounts();
  }
  const remoteProfiles = accountProfiles("nostr-bridge-account-profiles", async (pubkey) => {
    await relaysKnown();
    const a = await direct.account(pubkey, allowedOf(relayList.enabled()), directConfig());
    return a.found ? { name: a.display_name, handle: a.handle, avatar: a.avatar_url || "" } : null;
  }, () => { renderSidebar(); if (document.querySelector(".modal .account-row")) openAccounts(); });
  // How one of the user's own keys shows: {name, handle, avatar}.
  function remoteProfile(login) {
    return Object.assign({ name: keyLabel(login), handle: direct.npubOf(login.pubkey).slice(0, 20) + "\u2026", avatar: "" }, remoteProfiles.of(login.pubkey));
  }

  function openCreateIdentity() {
    clearOverlays();
    createIdentityView = true;
    mobileMenuOpen = false;
    render();
  }

  function renderCreateIdentityPage(app) {
    const page = bleedPage(() => { createIdentityView = false; render(); });
    const error = errorBox();
    const input = el("input", { type: "text", onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); submitBtn.click(); } } });
    const submitBtn = primaryButton("Create", () => {
      error.hide();
      if (ctx.has_profile && !input.value.trim()) { error.show("Choose a name first."); return; }
      submitBtn.disabled = true;
      const before = ctx.ids.length;
      api("/widget/api/create", { method: "POST", body: { name: input.value.trim() } })
        .then(() => loadContext())
        .then(() => {
          if (ctx.ids.length > before) { toast("Identity created.", true); createIdentityView = false; steps.closing(); render(); }
          else error.show("It wasn't created: the bot says why in the room.");
        })
        .catch((e) => error.show(e.message))
        .finally(() => { submitBtn.disabled = false; });
    });
    page.appendChild(el("div", { class: "pad" }, [
      el("h2", { text: ctx.has_profile ? "New identity" : "Create your Nostr identity" }),
      el("div", { class: "sub", text: "Pick a name: it becomes your Nostr handle, name@" + ctx.domain + ". " +
        (ctx.has_profile ? "" : "Leave it empty to use your Matrix username. ") +
        "To bring a key you already have, use Profile, Keys instead." }),
      el("div", { class: "row" }, [field(ctx.has_profile ? "name" : "name (optional)", input), submitBtn]),
      error,
    ]));
    app.appendChild(page);
    setTimeout(() => input.focus(), 0);
  }

  function renderSidebar() {
    document.getElementById("shell").classList.toggle("mobile-menu-open", mobileMenuOpen);
    const bar = document.getElementById("sidebar-nav");
    bar.innerHTML = "";
    bar.appendChild(navItem("close", "Close", false, () => { mobileMenuOpen = false; render(); }, "menu-close"));
    const anyOverlayShowing = !!(profileView || threadView || createIdentityView || communityView);
    NAV_ITEMS.forEach((t) => {
      if (t.id === "admin" && !known().is_admin) return;
      bar.appendChild(navItem(t.icon, t.label, !anyOverlayShowing && t.id === currentTab,
        () => { currentTab = t.id; clearOverlays(); mobileMenuOpen = false; render(); }));
    });
    renderIdentityCard(bar);
  }

  function render() {
    steps.leaving();
    drawPage();
    steps.arrived();
  }

  function drawPage() {
    renderSidebar();
    const app = document.getElementById("app");
    app.innerHTML = "";
    if (connectError) { renderConnectError(app); return; }
    const goingToHome = !profileView && !threadView && !createIdentityView && !communityView && currentTab === "home";
    if (!goingToHome && window.__homeScrollHandler) {
      window.removeEventListener("scroll", window.__homeScrollHandler);
      window.__homeScrollHandler = null;
    }
    if (goingToHome && homeReady()) { renderHomeTimeline(app); return; }
    if (!ctx) { app.appendChild(connectingNode()); return; }
    if (createIdentityView) { renderCreateIdentityPage(app); return; }
    if (profileView) { renderProfilePage(app, profileView); return; }
    if (threadView) { renderThreadPage(app, threadView); return; }
    if (communityView) { renderCommunityPage(app, communityView); return; }
    if (currentTab === "communities") renderCommunitiesTab(app);
    else if (currentTab === "profile") renderOwnProfileTab(app);
    else if (currentTab === "settings") renderSettingsTab(app);
    else if (currentTab === "admin") renderAdminTab(app);
  }

  // -- Home: browsing Nostr -----------------------------------------------------

  function importPost(post, btn, onDone) {
    postActionBusy(btn, true);
    api("/widget/api/import", { method: "POST", body: { reference: post.nevent || post.id } })
      .then((data) => {
        toast(data.already ? "Already in Matrix." : "Imported.", true);
        post.already_imported = true;
        post.just_imported = true;
        post.matrix_room_id = data.room_id;
        post.matrix_event_id = data.event_id;
        if (onDone) onDone();
      })
      .catch((e) => { toast(e.message, false); })
      .finally(() => postActionBusy(btn, false));
  }

  // A card that redraws itself when it changes (an import).
  function renderLiveCard(post, opts) {
    let node = null;
    function onChange() {
      const now = renderPostCard(post, onChange, opts, node);
      if (now !== node) node.replaceWith(now);
      node = now;
    }
    node = renderPostCard(post, onChange, opts);
    return node;
  }

  // -- post buttons (shared: ui.js postButtons) -------------------------------------------------------

  // What the user already did to posts, asked of the bridge in batches as
  // cards are drawn; each card is drawn again once it knows.
  const mineWaiting = new Map();
  let mineTimer = null;
  // What the user did here, by post: {mine, at}. An answer asked for before
  // then, or a fresh copy of the post from a feed refresh, doesn't undo it.
  const myActs = new Map();
  function acted(post) {
    myActs.set(post.uri, { mine: post.mine, at: performance.now() });
    if (myActs.size > 500) myActs.delete(myActs.keys().next().value);
  }
  function wantMine(post, onChange) {
    if (post.mine !== undefined || !actingViaBridge()) return;
    // A fresh copy of a post just acted on starts out as the user left it.
    const act = myActs.get(post.uri);
    post.mine = act && performance.now() - act.at < 120000 ? Object.assign({}, act.mine) : null;
    if (!mineWaiting.has(post.uri)) mineWaiting.set(post.uri, []);
    mineWaiting.get(post.uri).push({ post: post, onChange: onChange });
    clearTimeout(mineTimer);
    mineTimer = setTimeout(askMine, 60);
  }
  function askMine() {
    const batch = new Map(mineWaiting);
    mineWaiting.clear();
    const uris = [...batch.keys()];
    const askedAt = performance.now();
    for (let i = 0; i < uris.length; i += 100) {
      const part = uris.slice(i, i + 100);
      api("/widget/api/post/mine", { method: "POST", body: { uris: part } }).then((data) => {
        part.forEach((uri) => (batch.get(uri) || []).forEach((w) => {
          let m = data.posts[uri] || null;
          const act = myActs.get(uri);
          // Also for a while after: a Matrix reaction reaches the bridge's
          // records only once the homeserver has passed it on.
          if (act && (act.at >= askedAt || performance.now() - act.at < 120000)) m = Object.assign({}, m, { like: act.mine.like, repost: act.mine.repost, reactions: act.mine.reactions });
          w.post.mine = m;
          if (m && m.room_id) Object.assign(w.post, { already_imported: true, matrix_room_id: m.room_id, matrix_event_id: m.event_id });
          w.onChange();
        }));
      }).catch(() => part.forEach((uri) => (batch.get(uri) || []).forEach((w) => { w.post.mine = undefined; })));
    }
  }
  // Acting through the bridge, as one of the user's Nostr IDs (a shadow one
  // made for a reply or like if they have none), unless the user picked
  // their own Nostr key to act as (actingRemote).
  function bridgeUsable() { return !!(ctx && sessionId && !outsider && !readOnly && !bridge.absent); }
  function actingViaBridge() { return bridgeUsable() && !actingRemote(); }
  // The user's own Nostr keys, each through its signer (widget_signer.js),
  // kept in this browser by pubkey: {type ("nip46", "nip07" or "nsec"),
  // pubkey, name, and for a remote signer its address and the page's own
  // key to ask it with}. A pasted nsec has the key itself (secret), and is
  // kept only until the client is closed unless the user said to stay
  // signed in (stay).
  const OWN_KEYS_KEY = "nostr-bridge-own-keys";
  const ownKeys = {
    all() {
      return Object.values(Object.assign({}, recall(OWN_KEYS_KEY), this.passing()))
        .filter((l) => l && typeof l.pubkey === "string" && (l.type === "nip46" || l.type === "nip07" || (l.type === "nsec" && typeof l.secret === "string")));
    },
    passing() { try { return JSON.parse(sessionStorage.getItem(OWN_KEYS_KEY)) || {}; } catch (e) { return {}; } },
    pass(kept) { try { sessionStorage.setItem(OWN_KEYS_KEY, JSON.stringify(kept)); } catch (e) {} },
    // Those that can sign here: an extension's only where the page has it.
    posting() { return this.all().filter((l) => l.type !== "nip07" || ownKey.hasExtension()); },
    keep(login) {
      // One way to sign for each key: the last one picked.
      this.drop(login.pubkey);
      if (login.type === "nsec" && !login.stay) {
        this.pass(Object.assign(this.passing(), { [login.pubkey]: login }));
        return;
      }
      const kept = recall(OWN_KEYS_KEY);
      kept[login.pubkey] = login;
      remember(OWN_KEYS_KEY, kept);
    },
    drop(pubkey) {
      const kept = recall(OWN_KEYS_KEY);
      delete kept[pubkey];
      remember(OWN_KEYS_KEY, kept);
      const passing = this.passing();
      if (passing[pubkey]) { delete passing[pubkey]; this.pass(passing); }
    },
  };
  function keyLabel(login) { return login.name || direct.npubOf(login.pubkey).slice(0, 14) + "\u2026"; }
  // Who the post buttons act as, kept in this browser by Matrix user
  // (separate from the bridge's own Active identity): "bridge", or the
  // pubkey of one of the user's own keys. Unset: the bridge where it can,
  // else the first such key.
  const ACTING_KEY = "nostr-bridge-acting-as";
  function actingChoice() { return recall(ACTING_KEY)[(ctx && ctx.user) || ""] || ""; }
  function setActing(choice) {
    const all = recall(ACTING_KEY);
    all[(ctx && ctx.user) || ""] = choice;
    remember(ACTING_KEY, all);
    // What the buttons show is for whoever acted before.
    myActs.clear();
    if (homeState) homeState.posts.forEach((p) => { p.mine = undefined; });
    steps.forgetFeeds();
  }
  // The user's own key the buttons act as; null for the bridge (or nobody).
  function actingRemote() {
    const accounts = ownKeys.posting();
    if (!accounts.length) return null;
    const choice = actingChoice();
    if (choice === "bridge" && bridgeUsable()) return null;
    return accounts.find((a) => a.pubkey === choice) || (bridgeUsable() ? null : accounts[0]);
  }
  let postCapsAsked = null;
  function askPostCaps() {
    if (!postCapsAsked) postCapsAsked = widgetHost.request(postCapabilities(ctx.user)).catch(() => widgetHost.approved);
    return postCapsAsked;
  }
  let packsLoaded = null;
  function myPacks() {
    if (!packsLoaded) packsLoaded = askPostCaps().then(imagePacks).catch(() => []);
    return packsLoaded;
  }
  function needSignIn(what) {
    const choices = [{ label: "Cancel" }, { label: "Use my Nostr key", primary: !bridge.offer, run: () => signInToPost() }];
    if (bridge.offer) choices.push({ label: "Sign In to the Bridge", primary: true, run: () => signInToBridge("Nostr") });
    choiceModal("Sign in to " + what, (readOnly ? READ_ONLY + " " : "") + "To " + what + ", sign in to a Nostr bridge with a Nostr ID, or use your own Nostr key through a signer (a remote signer like nsec.app or Amber, or a browser extension) or by pasting your nsec. It then acts for you from this browser.", choices);
  }
  // The user's own Nostr key, through a signer, made the key the buttons
  // act as. The key stays in the signer; the page keeps only how to reach
  // it.
  function signInToPost(then) {
    let waiting = null; // a nostrconnect:// address waited on
    const body = modalBody("Your Nostr key");
    const status = el("div");
    let closed = false;
    const form = el("div");
    const stop = modalActions([plainButton("Cancel", closeModal)]);
    stop.classList.add("hidden");
    // While the signer is waited on, only that is shown.
    const busy = (on) => { form.classList.toggle("hidden", on); stop.classList.toggle("hidden", !on); };
    async function finish(login) {
      waiting = null;
      await relaysKnown();
      try {
        const a = await direct.account(login.pubkey, allowedOf(relayList.enabled()), directConfig());
        if (a.found) login.name = a.display_name;
      } catch (e) { /* named by its npub, then */ }
      ownKeys.keep(login);
      setActing(login.pubkey);
      closeModal();
      // Which of its relays it posts to is asked now, not halfway through a post.
      await keyRelays(login, true).catch(() => null);
      toast("Signed in. The buttons now act as your Nostr key, " + keyLabel(login) + ".", true);
      if (then) then(); else render();
    }
    function run(connect) {
      busy(true);
      status.replaceChildren(el("div", { class: "sub", role: "status", text: "Waiting for your signer to approve this page\u2026" }));
      connect().then((login) => { if (!closed) return finish(login); }, (e) => {
        busy(false);
        status.replaceChildren(el("div", { class: "warn", text: e.message || String(e) }));
      });
    }
    // A signer that wants the user to approve the page on its own site first.
    const onAuthUrl = (url) => {
      status.replaceChildren(el("div", { class: "warn" }, [
        el("span", { text: "Approve this page in your signer: " }), el("a", { href: url, target: "_blank", rel: "noopener", text: url }),
      ]));
      try { window.open(url, "nostr-bridge-signer", "width=500,height=700"); } catch (e) { /* the link is there */ }
    };
    const bunker = el("input", { type: "text", placeholder: "bunker://\u2026", autocomplete: "off" });
    const relay = el("input", { type: "text", value: "wss://relay.primal.net", autocomplete: "off" });
    const shown = el("div");
    form.appendChild(el("div", { class: "sub", text: "A signer holds your key and signs what this page asks it to, so your key never comes here. The bridge never sees any of it." }));
    form.appendChild(el("div", { class: "sub" }, [el("strong", { text: "Remote signer (NIP-46)" })]));
    form.appendChild(el("div", { class: "sub", text: "Paste the bunker:// address your signer (nsec.app, Amber, \u2026) gives you." }));
    form.appendChild(el("div", { class: "row" }, [field("Signer address", bunker), primaryButton("Connect", () => run(() => ownKey.connectBunker(bunker.value, { onAuthUrl: onAuthUrl })))]));
    form.appendChild(el("div", { class: "sub", text: "Or scan a QR code with your signer (Amber, \u2026), which then connects through this relay:" }));
    form.appendChild(el("div", { class: "row" }, [field("Relay", relay), plainButton("Show QR Code", () => {
      const url = direct.normal(normalizeRelay(relay.value));
      if (!url) { status.replaceChildren(el("div", { class: "warn", text: "That isn't a relay address (wss://\u2026)." })); return; }
      if (waiting) waiting.cancel();
      waiting = ownKey.connectFromSigner([url], (uri) => {
        shown.replaceChildren(
          el("div", { class: "row" }, [qrCode.picture(uri, "QR code of the address below, for your signer to scan")]),
          el("div", { class: "sub", text: "Can't scan it? Give your signer this address instead:" }),
          el("div", { class: "secret", text: uri }),
          el("div", { class: "row" }, [copyButton(uri, "Copy address"), el("a", { href: uri, target: "_blank", rel: "noopener", text: "Open in your signer app" })]),
          el("div", { class: "muted", text: "Waiting for your signer to connect\u2026" }),
        );
        shown.firstChild.scrollIntoView({ block: "nearest" });
      }, { onAuthUrl: onAuthUrl, onConnected: () => {
        const hint = el("div", { class: "sub" });
        shown.replaceChildren(el("div", { class: "sub", role: "status", text: "Your signer connected. Asking it who you are\u2026" }), hint);
        setTimeout(() => { hint.textContent = "No answer yet. Look for a notification from your signer on your phone. Nothing there? In your phone's settings, allow the signer's notifications and let it run in the background: Amber needs both to answer. This page keeps asking."; }, 6000);
      } });
      waiting.promise.then(finish, (e) => { if (waiting) shown.replaceChildren(el("div", { class: "warn", text: e.message || String(e) })); });
    })]));
    form.appendChild(shown);
    if (ownKey.hasExtension()) {
      form.appendChild(el("div", { class: "sub" }, [el("strong", { text: "Browser extension (NIP-07)" })]));
      form.appendChild(el("div", { class: "row" }, [plainButton("Use My Extension", () => run(() => ownKey.connectExtension()))]));
    }
    form.appendChild(el("div", { class: "sub small", text: "Amber on Android connects with either address. Signing through Amber straight from Haven isn't available yet." }));
    const nsec = el("input", { type: "password", placeholder: "nsec1\u2026", autocomplete: "off", spellcheck: "false" });
    let stay = false;
    form.appendChild(el("details", {}, [
      el("summary", { text: "Paste your nsec instead (least secure)" }),
      el("div", { class: "warn", text: "Only if no signer works for you. Your key is then in this app, which signs with it here and doesn't send it anywhere. Anyone who gets it can post as you for good: a Nostr key can't be changed." }),
      el("div", { class: "row" }, [field("Your nsec", nsec), plainButton("Use This Key", () => {
        let login;
        try { login = ownKey.connectNsec(nsec.value); } catch (e) { status.replaceChildren(el("div", { class: "warn", text: e.message })); status.scrollIntoView({ block: "nearest" }); return; }
        nsec.value = "";
        if (waiting) { const w = waiting; waiting = null; w.cancel(); }
        login.stay = stay;
        busy(true);
        status.replaceChildren(el("div", { class: "sub", role: "status", text: "Signing in\u2026" }));
        finish(login).catch((e) => { busy(false); status.replaceChildren(el("div", { class: "warn", text: e.message || String(e) })); });
      })]),
      checkRow("Stay signed in on this device (the key is stored here)", false, (on) => { stay = on; }),
      el("div", { class: "sub small", text: "Otherwise it's forgotten when you close your Matrix client. Closing only this page doesn't forget it." }),
    ]));
    body.append(form, status, stop);
    openModal(body, () => { closed = true; if (waiting) { const w = waiting; waiting = null; w.cancel(); } });
    setTimeout(() => bunker.focus(), 0);
  }
  // Without the bridge (signed out, or a user it doesn't serve), what can
  // still be done is in Matrix, through the client: reposts and quotes as
  // cards of their own (ui.js linkCardContent), never tied to a Matrix copy
  // of the post. Which of them the user made, to undo, is kept in this
  // browser.
  function inMatrixOnly() { return !actingViaBridge() && !!(ctx && ctx.user) && widgetHost.present(); }
  const MATRIX_REPOSTS_KEY = "nostr-bridge-matrix-reposts";
  function matrixRepostOf(uri) {
    const events = recall(MATRIX_REPOSTS_KEY)[uri];
    return Array.isArray(events) && events.length ? { events: events } : null;
  }
  function keepMatrixRepost(uri, events) {
    const all = recall(MATRIX_REPOSTS_KEY);
    delete all[uri];
    if (events) all[uri] = events;
    const uris = Object.keys(all);
    uris.slice(0, Math.max(0, uris.length - 500)).forEach((u) => { delete all[u]; });
    remember(MATRIX_REPOSTS_KEY, all);
  }
  function externalPost(post) {
    // As plain text: the post's HTML isn't fit for an event as it is.
    const html = (post.content_html || "").replace(/<br\s*\/?>/gi, "\n").replace(/<\/p>\s*<p[^>]*>/gi, "\n\n");
    const text = (setHtml(el("div"), html).textContent || "").trim();
    return { name: post.author.display_name || post.author.handle, url: post.url || "", text: text };
  }
  // The room reposts go to without a bridge when the user has no profile
  // room, or prefers another (needProfileToRepost): kept in this browser,
  // by Matrix user.
  const REPOST_ROOM_KEY = "nostr-bridge-repost-room";
  function repostRoomId() { return recall(REPOST_ROOM_KEY)[ctx.user] || ""; }
  function setRepostRoom(roomId) {
    const all = recall(REPOST_ROOM_KEY);
    if (roomId) all[ctx.user] = roomId; else delete all[ctx.user];
    remember(REPOST_ROOM_KEY, all);
  }
  // Where a repost goes without a bridge: the chosen repost room while the
  // user can still post there, else their profile room. null: neither.
  async function matrixRepostRoom() {
    await askPostCaps();
    const rooms = await postableRooms(ctx.user).catch(() => []);
    const chosen = repostRoomId();
    return (chosen && rooms.find((r) => r.room_id === chosen)) || ownProfileRoom(rooms, ctx.user);
  }
  async function chooseRepostRoom(then) {
    await askPostCaps();
    const rooms = await postableRooms(ctx.user, repostRoomId()).catch(() => []);
    const r = await pickPostRoom(rooms, "Repost to", true);
    if (!r) return null;
    setRepostRoom(r.room_id);
    toast("Reposts now go to " + r.name + ". Change it in Settings.", true);
    if (then) then(r);
    return r;
  }
  // Haven's own Create Profile; elsewhere, what to use instead.
  async function createMatrixProfile(post, onChange) {
    const r = await widgetHost.openHavenCreateProfile();
    if (r && !r.error) {
      ownProfileFound = null;
      toast("Finish making your profile in Haven, then repost again.", true);
      return;
    }
    choiceModal("Can't create a profile here", "Creating a profile room needs an MSC4501 client like Haven.", [
      { label: "Back", primary: true, run: () => needProfileToRepost(post, onChange) },
    ]);
  }
  let ownProfileFound = null;
  function myMatrixProfile() {
    if (!ownProfileFound) {
      ownProfileFound = askPostCaps().then(() => postableRooms(ctx.user)).then((rooms) => ownProfileRoom(rooms, ctx.user), () => null);
      ownProfileFound.then((r) => { if (!r) ownProfileFound = null; });
    }
    return ownProfileFound;
  }

  // Acting as the user's own Nostr key (actingRemote).

  // The key's relays (NIP-65): {write, read}, those this page may use.
  // ask: whether to ask about the ones not answered for yet.
  const keyRelaysFound = new Map();
  async function keyRelays(login, ask) {
    await relaysKnown();
    if (!keyRelaysFound.has(login.pubkey)) {
      const base = allowedOf(relayList.enabled());
      const found = Promise.all([direct.writeRelays(login.pubkey, base, directConfig()), direct.readRelays(login.pubkey, base, directConfig())]);
      keyRelaysFound.set(login.pubkey, found);
      found.then(([w, r]) => { if (!w.length && !r.length) keyRelaysFound.delete(login.pubkey); }, () => keyRelaysFound.delete(login.pubkey));
    }
    const [write, read] = await keyRelaysFound.get(login.pubkey);
    if (ask) await askFor(write.concat(read));
    return { write: allowedOf(write), read: allowedOf(read) };
  }
  // A relay the post was seen on, for the tags that point at it.
  function hintOf(post) {
    try { return direct.decode(post.nevent || "").relays.map(direct.normal).filter(Boolean)[0] || ""; } catch (e) { return ""; }
  }
  // A signer that wants the user to approve something on its own page.
  function signerApproval(url) {
    let opened = null;
    try { opened = window.open(url, "nostr-bridge-signer", "width=500,height=700"); } catch (e) { /* shown instead */ }
    if (!opened) toast("Approve this in your signer: " + url, false);
  }
  // Signed by the user's key and sent to their write relays, and for one
  // about a post, to its author's read relays this page may use (NIP-65).
  // Without relays of their own, to those ticked on Home.
  async function publishAs(login, unsigned, post) {
    const mine = await keyRelays(login, true);
    let relays = mine.write.length ? mine.write : await askFor(relayList.enabled());
    if (post && post.author && post.author.pubkey) {
      const theirs = await direct.readRelays(post.author.pubkey, allowedOf(relayList.enabled()), directConfig()).catch(() => []);
      relays = direct.relays(relays, allowedOf(theirs).slice(0, 3));
    }
    if (!relays.length) throw new Error("None of your relays may be used here. Allow them in Settings, Where posts come from.");
    const signed = await ownKey.sign(login, unsigned, { onAuthUrl: signerApproval });
    const sent = await direct.publish(relays.slice(0, 10), signed);
    if (!sent.accepted.length) {
      const said = sent.refused.find((r) => r[1] && r[1] !== "no answer" && r[1] !== "unreachable");
      throw new Error(said ? "Your relays refused it: " + said[1] : "None of your relays took it.");
    }
    return signed;
  }
  // The post as a raw event, for a reply's tags.
  async function rawPost(login, post) {
    const mine = await keyRelays(login, false).catch(() => ({ write: [], read: [] }));
    let hints = [];
    try { hints = direct.decode(post.nevent || "").relays; } catch (e) { /* none */ }
    const relays = direct.relays(allowedOf(hints), allowedOf(relayList.enabled()), mine.read, mine.write).slice(0, 10);
    const event = relays.length ? await direct.event(post.id, relays) : null;
    if (!event) throw new Error("Can't find this post on the relays this page may use.");
    return event;
  }

  // What the user's own key did to posts (its kinds 7, 6 and 16 naming
  // them, less those it took back with a kind 5), asked of its relays in
  // batches as cards are drawn: {like, repost, reactions}, each event as
  // {id, kind}, by pubkey and post id.
  const remoteFound = new Map();
  const remoteWaiting = new Map();
  let remoteTimer = null;
  function remoteMine(post, login) {
    const found = remoteFound.get(login.pubkey + " " + post.id);
    const local = matrixRepostOf(post.uri);
    const network = found && found.repost;
    return {
      like: found && found.like ? { network: found.like } : null,
      repost: network || local ? Object.assign({}, network ? { network: network } : {}, local) : null,
      reactions: found ? found.reactions.map((r) => ({ key: r.key, network: r.network })) : [],
    };
  }
  function keepRemoteMine(login, post) {
    const m = post.mine || {};
    remoteFound.set(login.pubkey + " " + post.id, {
      like: m.like ? m.like.network : null, repost: m.repost && m.repost.network ? m.repost.network : null,
      reactions: (m.reactions || []).filter((r) => r.network).map((r) => ({ key: r.key, network: r.network })),
    });
    if (remoteFound.size > 2000) remoteFound.delete(remoteFound.keys().next().value);
  }
  function wantRemoteMine(post, login, onChange) {
    if (remoteFound.has(login.pubkey + " " + post.id)) return;
    if (!remoteWaiting.has(post.id)) remoteWaiting.set(post.id, []);
    remoteWaiting.get(post.id).push({ post: post, onChange: onChange });
    clearTimeout(remoteTimer);
    remoteTimer = setTimeout(() => askRemoteMine(login), 60);
  }
  async function askRemoteMine(login) {
    const batch = new Map(remoteWaiting);
    remoteWaiting.clear();
    const askedAt = performance.now();
    let relays = [];
    try {
      const mine = await keyRelays(login, false);
      relays = direct.relays(mine.write, allowedOf(relayList.enabled())).slice(0, 10);
    } catch (e) { return; }
    if (!relays.length) return;
    const ids = [...batch.keys()];
    for (let i = 0; i < ids.length; i += 100) {
      const part = ids.slice(i, i + 100);
      const events = await direct.verified(await direct.softQuery(relays, [{ kinds: [6, 7, 16], authors: [login.pubkey], "#e": part, limit: 1000 }]));
      const taken = new Set();
      if (events.length) {
        const deletions = await direct.verified(await direct.softQuery(relays, [{ kinds: [5], authors: [login.pubkey], "#e": events.map((e) => e.id).slice(0, 500) }]));
        deletions.forEach((d) => direct.tagsOf(d, "e").forEach((t) => taken.add(t[1])));
      }
      const by = new Map(part.map((id) => [id, { like: null, repost: null, reactions: [] }]));
      events.filter((e) => !taken.has(e.id) && e.pubkey === login.pubkey).sort((a, b) => a.created_at - b.created_at).forEach((e) => {
        const es = direct.tagsOf(e, "e").map((t) => t[1]);
        // NIP-25: a reaction's post is its last e tag; NIP-18: a repost's first.
        const found = by.get(e.kind === 7 ? es[es.length - 1] : es[0]);
        if (!found) return;
        const made = { id: e.id, kind: e.kind };
        if (e.kind !== 7) found.repost = made;
        else if (e.content === "+" || e.content === "" || e.content === LIKE_KEY) found.like = made;
        else if (e.content !== "-" && !found.reactions.some((r) => r.key === e.content)) found.reactions.push({ key: e.content, network: made });
      });
      by.forEach((found, id) => {
        remoteFound.set(login.pubkey + " " + id, found);
        (batch.get(id) || []).forEach((w) => {
          // What the user did meanwhile stands.
          const act = myActs.get(w.post.uri);
          if (act && (act.at >= askedAt || performance.now() - act.at < 120000)) return;
          if (actingRemote() !== null && actingRemote().pubkey === login.pubkey) w.post.mine = remoteMine(w.post, login);
          w.onChange();
        });
      });
    }
  }
  // Where a repost or quote goes when acting as one's own key: Nostr,
  // Matrix (as a card, see linkCardContent) or both. Asked each time
  // unless the user said not to (kept in this browser, changed in
  // Settings). Only Nostr outside a Matrix client.
  const SHARE_TARGET_KEY = "nostr-bridge-share-target";
  function shareTarget() { return recall(SHARE_TARGET_KEY)[(ctx && ctx.user) || ""] || ""; }
  function setShareTarget(value) {
    const all = recall(SHARE_TARGET_KEY);
    if (value) all[(ctx && ctx.user) || ""] = value; else delete all[(ctx && ctx.user) || ""];
    remember(SHARE_TARGET_KEY, all);
  }
  const SHARE_TARGETS = { matrix: { matrix: true }, network: { network: true }, both: { matrix: true, network: true } };
  function askShareTarget(verb, login) {
    if (!inMatrixOnly()) return Promise.resolve(SHARE_TARGETS.network);
    const kept = SHARE_TARGETS[shareTarget()];
    if (kept) return Promise.resolve(kept);
    return new Promise((resolve) => {
      let remembered = false, answer = null;
      const body = modalBody(verb + " where?");
      body.appendChild(el("div", { class: "sub", text: "On Nostr as " + keyLabel(login) + ", in Matrix as a card in your rooms, or both." }));
      body.appendChild(checkRow("Don't ask again (change it in Settings)", false, (on) => { remembered = on; }));
      const pick = (value) => () => {
        answer = value;
        if (remembered) setShareTarget(value);
        closeModal();
      };
      body.appendChild(modalActions([
        plainButton("Matrix", pick("matrix")),
        plainButton("Nostr", pick("network")),
        primaryButton("Both", pick("both")),
      ]));
      openModal(body, () => resolve(answer ? SHARE_TARGETS[answer] : null));
    });
  }
  // The composer's file, put on one of the key's own media servers (its
  // Blossom list, kind 10063), with an upload authorization the key signs
  // (BUD-02, kind 24242): [{url, mime, sha256, size}]. Without a server
  // the file can't go, and the post isn't sent.
  async function remoteMedia(login, composed) {
    const file = composed.file;
    return file ? uploadOnce(file, "nostr", () => uploadMedia(login, file)) : [];
  }
  async function uploadMedia(login, file) {
    const mine = await keyRelays(login, false);
    const listed = await direct.newestOf(login.pubkey, 10063, direct.relays(mine.write, allowedOf(relayList.enabled())), directConfig());
    const servers = listed ? direct.tagsOf(listed, "server").map((t) => t[1]).filter((u) => /^https:\/\//.test(u)) : [];
    if (!servers.length) throw new Error("Your Nostr account names no media server (a Blossom server list, kind 10063), so the file can't go with it. Add one in your Nostr app, or post without the file.");
    const sha256 = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", await file.arrayBuffer())), (b) => b.toString(16).padStart(2, "0")).join("");
    const auth = await ownKey.sign(login, ownEvents.uploadAuth(sha256, file.name), { onAuthUrl: signerApproval });
    const header = "Nostr " + ownKey.b64(new TextEncoder().encode(JSON.stringify(auth)));
    let problem = "";
    for (const server of servers.slice(0, 3)) {
      try {
        const res = await fetch(server.replace(/\/+$/, "") + "/upload", {
          method: "PUT", headers: { Authorization: header, "Content-Type": file.type }, body: file, credentials: "omit", referrerPolicy: "no-referrer",
        });
        if (!res.ok) { problem = hostOf(server) + " answered " + (res.headers.get("X-Reason") || res.status); continue; }
        const d = await res.json();
        if (!d || typeof d.url !== "string" || !/^https:\/\//.test(d.url)) { problem = hostOf(server) + " didn't say where the file is"; continue; }
        return [{ url: d.url, mime: file.type, sha256: sha256, size: file.size }];
      } catch (e) { problem = "couldn't reach " + hostOf(server); }
    }
    throw new Error("The file couldn't be uploaded to your media server (" + problem + ").");
  }
  // A content warning ahead of a reply (NIP-36), as Nostr apps offer.
  function remoteReplyOptions() {
    const cw = el("input", { type: "text", placeholder: "Content warning (optional)", maxlength: "500", "aria-label": "Content warning" });
    return { node: el("div", { class: "row remote-reply-options" }, [cw]), cw: () => cw.value.trim() };
  }

  function sent(r) {
    const problem = widgetError(r);
    if (problem) throw new Error(problem);
    return r.event_id;
  }
  async function redactAll(events) {
    if (events.length && !canSend("m.room.redaction")) throw new Error("Your Matrix client didn't allow this widget to undo it.");
    for (const e of events) sent(await widgetHost.redact(e.room_id, e.event_id));
  }
  // A slow homeserver (504) partway through bringing a post in: the work
  // done so far stays done, so asking again finishes it.
  async function patiently(call) {
    for (let tries = 1; ; tries++) {
      try { return await call(); } catch (e) { if (e.status !== 504 || tries >= 3) throw e; }
    }
  }
  function preparePost(post, purpose) {
    return patiently(() => api("/widget/api/post/prepare", { method: "POST", body: { uri: post.uri, purpose: purpose, nevent: post.nevent || undefined } })).then((p) => {
      Object.assign(post, { already_imported: true, matrix_room_id: p.room_id, matrix_event_id: p.event_id });
      if (post.mine) post.mine.member = p.member;
      return p;
    });
  }
  function bump(post, field, by) {
    post.counts = post.counts || { replies: 0, reposts: 0, reactions: 0 };
    post.counts[field] = Math.max(0, (post.counts[field] || 0) + by);
  }
  function previewOf(post) {
    return postPreview({ avatar: post.author.avatar_url, name: post.author.display_name, nameHtml: post.author.display_name_html, html: post.content_html, media: post.media });
  }

  // A like (👍) or reaction: in Matrix when the post is in a room the user
  // is in, otherwise straight to Nostr. Again: undone.
  // A key may also be another app's custom emoji by its image (https://,
  // with its shortcode), from the reactions under the post.
  async function react(post, btn, onChange, key, shortcode) {
    const login = actingRemote();
    if (login) { await remoteReact(login, post, btn, onChange, key, shortcode); return; }
    if (!actingViaBridge()) { needSignIn("like posts"); return; }
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    const isLike = key === LIKE_KEY;
    const current = isLike ? mine.like : (mine.reactions || []).find((r) => r.key === key);
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (current) {
        if (current.events && current.events.length) await redactAll(current.events);
        else await api("/widget/api/post/react", { method: "POST", body: { uri: post.uri, key: key, undo: true } });
        if (isLike) mine.like = null;
        else mine.reactions = mine.reactions.filter((r) => r.key !== key);
        bump(post, "reactions", -1);
      } else {
        let events = [];
        // Another app's emoji by its address isn't a Matrix reaction's key.
        if (post.matrix_room_id && post.matrix_event_id && mine.member && canSend("m.reaction") && !/^https?:/.test(key)) {
          const content = { "m.relates_to": { rel_type: "m.annotation", event_id: post.matrix_event_id, key: key } };
          if (shortcode) content.shortcode = shortcode;
          events = [{ room_id: post.matrix_room_id, event_id: sent(await widgetHost.sendEvent(post.matrix_room_id, "m.reaction", content)) }];
        } else {
          await api("/widget/api/post/react", { method: "POST", body: { uri: post.uri, key: key, shortcode: shortcode || undefined, nevent: post.nevent || undefined } });
        }
        if (isLike) mine.like = { events: events };
        else (mine.reactions = mine.reactions || []).push({ key: key, events: events });
        bump(post, "reactions", 1);
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A like or reaction as the user's own key: a kind 7 ("+" for a like),
  // taken back with a kind 5.
  async function remoteReact(login, post, btn, onChange, key, shortcode) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    const isLike = key === LIKE_KEY;
    const current = isLike ? mine.like : (mine.reactions || []).find((r) => r.key === key);
    postActionBusy(btn, true);
    try {
      if (current) {
        if (current.network) await publishAs(login, ownEvents.deletion(current.network), null);
        if (isLike) mine.like = null;
        else mine.reactions = mine.reactions.filter((r) => r.key !== key);
        bump(post, "reactions", -1);
      } else {
        const custom = /^https:\/\//.test(key) && shortcode ? [shortcode.replace(/^:+|:+$/g, ""), key] : null;
        const signed = await publishAs(login, ownEvents.reaction(post, isLike ? "+" : custom ? ":" + custom[0] + ":" : key, hintOf(post), custom), post);
        const made = { network: { id: signed.id, kind: signed.kind } };
        if (isLike) mine.like = made;
        else (mine.reactions = mine.reactions || []).push(Object.assign({ key: key }, made));
        bump(post, "reactions", 1);
      }
      keepRemoteMine(login, post);
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  function needProfileToRepost(post, onChange) {
    const p = known().profile || {};
    const choices = [{ label: "Quote Post", run: () => openQuote(post, onChange) }];
    if (!actingViaBridge()) {
      choices.push({ label: "Choose a Repost Room", run: () => chooseRepostRoom(() => matrixRepost(post, null, onChange)) });
      if (bridge.offer) choices.push({ label: "Sign In", run: () => signInToBridge("Nostr") });
      choices.push({ label: "Create Profile", primary: true, run: () => createMatrixProfile(post, onChange) });
      choiceModal("You need a profile to repost",
        "Reposts go to your profile room, and none of your rooms is one. You can create one, pick any room of yours for reposts instead, or quote the post in one of your rooms.", choices);
      return;
    }
    if (p.access === "eligible") choices.push({ label: "Create Profile", primary: true, run: () => { openProfileTab(); if (p.create_v2) openCreateProfile(); } });
    choiceModal("You need a profile to repost", "Reposts go to your profile, which you don't have yet. You can quote the post in one of your rooms instead.", choices);
  }

  // A repost: a record of the post in the user's Profile Room (and a 🔁 on
  // it where they can react), which the bridge sends out as a repost.
  async function repost(post, btn, onChange) {
    const login = actingRemote();
    if (login) { remoteRepost(login, post, btn, onChange); return; }
    if (inMatrixOnly()) { matrixRepost(post, btn, onChange); return; }
    if (!actingViaBridge()) { needSignIn("repost"); return; }
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    if (!mine.repost && !ctx.profile_room) { needProfileToRepost(post, onChange); return; }
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (mine.repost) {
        await redactAll(mine.repost.events || []);
        mine.repost = null;
        bump(post, "reposts", -1);
      } else {
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const p = await preparePost(post, "repost");
        const room = p.profile_room || ctx.profile_room;
        const events = [{ room_id: room, event_id: sent(await widgetHost.sendEvent(room, "m.room.message", repostContent(p))) }];
        if (p.member && canSend("m.reaction")) {
          const r = await widgetHost.sendEvent(p.room_id, "m.reaction", { "m.relates_to": { rel_type: "m.annotation", event_id: p.event_id, key: REPOST_KEY } });
          if (!widgetError(r)) events.push({ room_id: p.room_id, event_id: r.event_id });
        }
        mine.repost = { events: events };
        bump(post, "reposts", 1);
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A repost as the user's own key: a Nostr repost (kind 6, or 16 of
  // anything but a note), a card in Matrix (see matrixRepost), or both, as
  // askShareTarget says. Again: all of it is undone (a kind 5, and the
  // card redacted).
  async function remoteRepost(login, post, btn, onChange) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    if (mine.repost) {
      postActionBusy(btn, true);
      try {
        if (mine.repost.events) await askPostCaps();
        if (mine.repost.network) await publishAs(login, ownEvents.deletion(mine.repost.network), null);
        if (mine.repost.events) { await redactAll(mine.repost.events); keepMatrixRepost(post.uri, null); }
        mine.repost = null;
        bump(post, "reposts", -1);
        keepRemoteMine(login, post);
        acted(post);
        onChange();
      } catch (e) {
        toast(e.message || String(e), false);
      } finally {
        postActionBusy(btn, false);
      }
      return;
    }
    const where = await askShareTarget("Repost", login);
    if (!where) return;
    postActionBusy(btn, true);
    try {
      let room = null;
      if (where.matrix) {
        room = await matrixRepostRoom();
        if (!room) { needProfileToRepost(post, onChange); return; }
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
      }
      const done = {};
      if (where.network) {
        const signed = await publishAs(login, ownEvents.repost(post, hintOf(post)), post);
        done.network = { id: signed.id, kind: signed.kind };
      }
      if (room) {
        done.events = [{ room_id: room.room_id, event_id: sent(await widgetHost.sendEvent(room.room_id, "m.room.message", linkCardContent({ body: "" }, externalPost(post)))) }];
        keepMatrixRepost(post.uri, done.events);
      }
      mine.repost = done;
      bump(post, "reposts", 1);
      keepRemoteMine(login, post);
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }
  // A Nostr repost as the user's own key, unless it has one already.
  async function remoteRepostOnce(login, post) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    if (mine.repost && mine.repost.network) return;
    const signed = await publishAs(login, ownEvents.repost(post, hintOf(post)), post);
    if (!mine.repost) bump(post, "reposts", 1);
    mine.repost = Object.assign({}, mine.repost, { network: { id: signed.id, kind: signed.kind } });
    keepRemoteMine(login, post);
    acted(post);
  }

  // A quote as the user's own key (NIP-18): a note with a q tag and the
  // post's nevent, and the composer's file on the key's media server.
  async function remoteQuote(login, post, composed) {
    const media = await remoteMedia(login, composed);
    return publishAs(login, ownEvents.quote(post, composed.body, hintOf(post), media), post);
  }

  // A repost without the bridge: a card in the user's profile room.
  async function matrixRepost(post, btn, onChange) {
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (mine.repost) {
        await redactAll(mine.repost.events || []);
        mine.repost = null;
        keepMatrixRepost(post.uri, null);
        bump(post, "reposts", -1);
      } else {
        const room = await matrixRepostRoom();
        if (!room) { needProfileToRepost(post, onChange); return; }
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const events = [{ room_id: room.room_id, event_id: sent(await widgetHost.sendEvent(room.room_id, "m.room.message", linkCardContent({ body: "" }, externalPost(post)))) }];
        mine.repost = { events: events };
        keepMatrixRepost(post.uri, events);
        bump(post, "reposts", 1);
      }
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A quote, to a room the user picks ("Your Profile" first). Without words
  // it's a plain repost there.
  async function openQuote(post, onChange, initial) {
    const viaBridge = actingViaBridge();
    const login = actingRemote();
    if (!viaBridge && !login && !inMatrixOnly()) { needSignIn("quote posts"); return; }
    // As the user's own key: on Nostr, in Matrix, or both.
    const where = login ? await askShareTarget("Quote", login) : { matrix: true };
    if (!where) return;
    if (!where.matrix) { openNetworkQuote(login, post, onChange, initial); return; }
    await askPostCaps();
    const me = ctx.user;
    const profileRoom = viaBridge ? ctx.profile_room : ((await myMatrixProfile()) || {}).room_id;
    const roomsLoaded = postableRooms(me, profileRoom).catch(() => []);
    let target = null;
    const label = el("span", { class: "text", text: "Select a room" });
    const pic = el("span", {}, [avatarEl("", "?", "")]);
    function setTarget(r) {
      target = r;
      label.textContent = r.room_id === profileRoom ? "Your Profile" : r.name;
      pic.replaceChildren(mxcAvatar(r.avatar, r.name, ""));
    }
    let composer = null;
    const postTo = el("button", { type: "button", class: "post-to-btn", onclick: async () => {
      composer.suspend();
      const r = await pickPostRoom(await roomsLoaded);
      composer.resume();
      if (r) setTarget(r);
    } }, [pic, label, icon("chevron-down")]);
    roomsLoaded.then((rooms) => {
      if (target) return;
      const first = rooms.find((r) => r.room_id === profileRoom) || rooms.find((r) => r.social) || rooms[0];
      if (first) setTarget(first);
    });
    // Already posted there by a send that then failed in Matrix.
    let onNetwork = false;
    composer = composerModal({
      failed: (problem) => onNetwork ? "Posted on Nostr, but not in Matrix (" + problem + "). Send again to post it there only." : problem,
      title: "Quote post", placeholder: "Add your comment…", rows: 3, preview: previewOf(post), allowEmpty: true, initial: initial,
      footer: el("div", { class: "post-to" }, [el("span", { text: "Post to:" }), postTo]),
      // Custom emoji are Matrix pictures, which Nostr can't show.
      sendLabel: (text, hasFile) => text.trim() || hasFile ? "Quote Post" : "Repost", packs: where.network ? undefined : myPacks(), attach: (file) => widgetHost.upload(file),
      onSend: async (composed) => {
        if (!target) throw new Error("Choose a room to post to.");
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
        // On Nostr first: if that fails, nothing went to Matrix.
        if (where.network && !onNetwork) {
          if (saysSomething(composed)) await remoteQuote(login, post, composed);
          else await remoteRepostOnce(login, post);
          onNetwork = true;
        }
        if (!viaBridge) {
          const id = sent(await widgetHost.sendEvent(target.room_id, "m.room.message", linkCardContent(composed, externalPost(post))));
          if (!saysSomething(composed) && !(mine.repost && mine.repost.events)) {
            const had = !!mine.repost;
            mine.repost = Object.assign({}, mine.repost, { events: [{ room_id: target.room_id, event_id: id }] });
            keepMatrixRepost(post.uri, mine.repost.events);
            if (!had) bump(post, "reposts", 1);
            acted(post);
          }
          toast(saysSomething(composed) ? "Quoted." : "Reposted.", true);
          onChange();
          return;
        }
        const p = await preparePost(post, "quote");
        const content = saysSomething(composed) ? quoteContent(composed, p) : repostContent(p);
        const id = sent(await widgetHost.sendEvent(target.room_id, "m.room.message", content));
        const events = [{ room_id: target.room_id, event_id: id }];
        if (p.member && canSend("m.reaction")) {
          const r = await widgetHost.sendEvent(p.room_id, "m.reaction", { "m.relates_to": { rel_type: "m.annotation", event_id: p.event_id, key: REPOST_KEY } });
          if (!widgetError(r)) events.push({ room_id: p.room_id, event_id: r.event_id });
        }
        if (!saysSomething(composed) && !mine.repost) { mine.repost = { events: events }; bump(post, "reposts", 1); acted(post); }
        toast(saysSomething(composed) ? "Quoted." : "Reposted.", true);
        onChange();
      },
    });
    composer.open();
  }

  // A reply: sent by the user in the post's thread when they are in its
  // room, otherwise by the bridge for them (with their name and picture).
  // With a Profile Room, optionally also cross-posted there (Haven's
  // crossPostReplies), only once the reply itself has gone out.
  // A quote on Nostr only, as the user's own key: no room to pick.
  function openNetworkQuote(login, post, onChange, initial) {
    composerModal({
      title: "Quote post", placeholder: "Add your comment\u2026", rows: 3, preview: previewOf(post), allowEmpty: true, initial: initial,
      footer: el("span", { class: "muted small", text: "As " + keyLabel(login) + " on Nostr" }),
      sendLabel: (text, hasFile) => text.trim() || hasFile ? "Quote Post" : "Repost", attach: () => null,
      onSend: async (composed) => {
        if (saysSomething(composed)) {
          await remoteQuote(login, post, composed);
          toast("Quoted.", true);
        } else {
          await remoteRepostOnce(login, post);
          toast("Reposted.", true);
        }
        onChange();
      },
    }).open();
  }

  // Who a reply sent from here shows as until the thread has it: the
  // account acting (login: the user's own network account).
  function sentAs(login) {
    if (login) return { name: login.name || login.handle || "You", handle: login.handle || "" };
    const a = activeId() || (ctx && ctx.profile) || {};
    return { name: a.display_name || a.handle, handle: a.handle, avatar: a.avatar_url };
  }
  // A reply sent: shown at once under the post in its open thread.
  function replySent(post, composed, login) {
    keepSentReply(post.uri, composed, sentAs(login));
    if (threadView) render();
  }

  // A reply as the user's own key, on Nostr only: a note with NIP-10's
  // marked e tags to a note, a NIP-22 comment to anything else, tagging
  // whom the post did, with an optional content warning.
  function openNetworkReply(login, post, onChange) {
    const options = remoteReplyOptions();
    composerModal({
      title: "Reply to " + (post.author.display_name || post.author.handle), placeholder: "Write a reply\u2026", rows: 4,
      preview: previewOf(post), previewFirst: true, extra: options.node,
      footer: el("span", { class: "muted small", text: "As " + keyLabel(login) + " on Nostr" }),
      sendLabel: () => "Reply", attach: () => null,
      onSend: async (composed) => {
        const event = await rawPost(login, post);
        const media = await remoteMedia(login, composed);
        await publishAs(login, ownEvents.reply(event, composed.body, hintOf(post), media, options.cw(), login.pubkey), post);
        bump(post, "replies", 1);
        replySent(post, composed, login);
        toast("Replied.", true);
        onChange();
      },
    }).open();
  }

  const CROSS_POST_KEY = "nostr-bridge-cross-post-replies";
  function openReply(post, onChange) {
    const login = actingRemote();
    if (login) { openNetworkReply(login, post, onChange); return; }
    if (!actingViaBridge()) { needSignIn("reply"); return; }
    askPostCaps();
    let crossPost = !!recall(CROSS_POST_KEY).on;
    const extra = ctx.profile_room
      ? checkRow("Also post this reply to your profile", crossPost, (on) => { crossPost = on; remember(CROSS_POST_KEY, { on: on }); })
      : null;
    composerModal({
      title: "Reply to " + (post.author.display_name || post.author.handle), placeholder: "Write a reply…", rows: 4,
      preview: previewOf(post), previewFirst: true, extra: extra, sendLabel: () => "Reply", packs: myPacks(), attach: (file) => widgetHost.upload(file),
      onSend: async (composed) => {
        await askPostCaps();
        const p = await preparePost(post, "reply");
        if (p.member && canSend("m.room.message")) {
          sent(await widgetHost.sendEvent(p.room_id, "m.room.message", replyContent(composed, p.thread_root, p.event_id)));
        } else {
          await patiently(() => api("/widget/api/post/reply", { method: "POST", body: { uri: post.uri, content: composed, nevent: post.nevent || undefined } }));
        }
        bump(post, "replies", 1);
        replySent(post, composed, null);
        if (crossPost && ctx.profile_room && canSend("m.room.message")) {
          const r = await widgetHost.sendEvent(ctx.profile_room, "m.room.message", replyRecordContent(composed, p));
          if (widgetError(r)) toast("Replied, but it couldn't be posted to your profile: " + widgetError(r), false);
          else toast("Replied, and posted to your profile.", true);
        } else {
          toast("Replied.", true);
        }
        onChange();
      },
    }).open();
  }

  // The user's own posts: Edit and Delete. Through the bridge, a post the
  // user sent in Matrix is changed by their client through the widget API;
  // a reply the bridge sent for them (post/reply), by the bridge. As their
  // own key, Delete only: a kind 5 to their relays (Nostr has no edits).
  function ownMenu(post, onChange) {
    const login = actingRemote();
    const mine = post.mine || {};
    if (login) {
      if (!post.author || post.author.pubkey !== login.pubkey) return null;
      return moreMenu([
        { label: "Delete", danger: true, confirm: { title: "Delete this post?", text: "A deletion goes to your relays; Nostr apps that honor it stop showing the post.", button: "Delete", danger: true },
          run: () => deleteOnNetwork(login, post, onChange).catch((e) => toast(e.message || String(e), false)) },
      ], "Your post");
    }
    if (!(actingViaBridge() && mine.own)) return null;
    return moreMenu([
      { label: "Edit", run: () => editOwn(post, onChange) },
      { label: "Delete", danger: true, confirm: { title: "Delete this post?", text: "It's deleted on Nostr and in Matrix.", button: "Delete", danger: true },
        run: () => deleteOwn(post, onChange).catch((e) => toast(e.message || String(e), false)) },
    ], "Your post");
  }
  // The post by its Matrix event where known: an edited post is a new event
  // on Nostr, but the same one in Matrix.
  function ownNamed(post) {
    const mine = post.mine || {};
    return mine.room_id && mine.event_id ? { uri: post.uri, room_id: mine.room_id, event_id: mine.event_id } : { uri: post.uri };
  }
  function ownAsked(post) {
    return api("/widget/api/post/own", { method: "POST", body: ownNamed(post) });
  }
  async function editOwn(post, onChange) {
    let own;
    try { own = await ownAsked(post); } catch (e) { toast(e.message, false); return; }
    if (!own.editable) { toast("Edit this one in your Matrix client.", false); return; }
    composerModal({
      title: "Edit your post", placeholder: own.media ? "Caption (optional)" : "Write something…", rows: 4,
      initial: own.body, packs: myPacks(), sendLabel: () => "Save",
      onSend: async (composed) => {
        if (!own.media && !composed.body) throw new Error("Write something first.");
        if (own.by === "user") {
          await askPostCaps();
          if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to edit it.");
          sent(await widgetHost.sendEvent(own.room_id, "m.room.message", editContent(composed, own.event_id, own.media)));
        } else {
          await patiently(() => api("/widget/api/post/edit", { method: "POST", body: Object.assign(ownNamed(post), { content: composed }) }));
        }
        post.content_html = composed.format ? composed.formatted_body : textHtml(composed.body);
        toast("Edited. Nostr sees it in a moment.", true);
        onChange();
      },
    }).open();
  }
  async function deleteOwn(post, onChange) {
    const own = await ownAsked(post);
    if (own.by === "user") {
      await askPostCaps();
      if (!canSend("m.room.redaction")) throw new Error("Your Matrix client didn't allow this widget to delete it.");
      sent(await widgetHost.redact(own.room_id, own.event_id));
    } else {
      await patiently(() => api("/widget/api/post/delete", { method: "POST", body: ownNamed(post) }));
    }
    post.deleted = true;
    toast("Deleted.", true);
    onChange();
  }
  async function deleteOnNetwork(login, post, onChange) {
    await publishAs(login, ownEvents.deletion({ id: post.id, kind: post.kind || 1 }), null);
    post.deleted = true;
    toast("Deleted.", true);
    onChange();
  }

  // -- the reactions under a post, which add one or take the user's back --

  // The user's reaction a pill stands for, if any.
  function ownReaction(post, r) {
    const mine = post.mine || {};
    return (mine.reactions || []).find((m) => r.url ? m.key === r.url : m.key === r.name) || null;
  }
  // One more or one fewer on a pill, gone at none.
  function countPill(post, r, mine) {
    r.count = Math.max(0, (r.count || 0) + (mine ? 1 : -1));
    const all = post.reactions || (post.reactions = []);
    if (mine && !all.includes(r)) all.push(r);
    if (!r.count) post.reactions = all.filter((x) => x !== r);
  }
  async function pillReact(post, r, btn, onChange) {
    const had = !!ownReaction(post, r);
    await react(post, btn, onChange, r.url || r.name, r.url ? ":" + r.name + ":" : null);
    const has = !!ownReaction(post, r);
    if (has !== had) { countPill(post, r, has); onChange(); }
  }

  function buttonsFor(post, onChange) {
    wantMine(post, onChange);
    const login = actingRemote();
    if (post.mine === undefined && login) {
      const act = myActs.get(post.uri);
      post.mine = act && performance.now() - act.at < 120000 ? Object.assign({}, act.mine) : remoteMine(post, login);
      wantRemoteMine(post, login, onChange);
    }
    if (post.mine === undefined && inMatrixOnly()) post.mine = { like: null, repost: matrixRepostOf(post.uri), reactions: [] };
    const counts = post.counts || { replies: 0, reposts: 0, reactions: 0 };
    const mine = post.mine || {};
    // The reaction picker only where a reaction can land: the post's room in
    // Matrix, or Nostr itself, which takes any emoji. As the user's own key,
    // without the room packs: their pictures are Matrix ones (mxc), which
    // Nostr apps can't show.
    const picker = login || (actingViaBridge() && (mine.member || mine.reacts)) ? () => ({
      packs: login ? Promise.resolve([]) : myPacks(),
      chosen: new Set((mine.reactions || []).map((r) => r.key).concat(mine.like ? [LIKE_KEY] : [])),
      onPick: (choice) => react(post, null, onChange, choice.key, choice.shortcode),
    }) : null;
    // Otherwise React is grayed, saying why.
    const reactOff = picker ? null
      : actingViaBridge() ? (post.mine === undefined ? "Loading\u2026" : "A reaction can't be sent to this post from here.")
      : "Sign in, with the bridge or your own key, to react.";
    post.reacting = { usable: !!picker, off: reactOff };
    return postButtons({
      replies: counts.replies, reposts: counts.reposts, likes: counts.reactions,
      liked: !!mine.like, reposted: !!mine.repost, picker: picker, reactOff: reactOff,
      onReply: () => openReply(post, onChange),
      onRepost: (btn) => repost(post, btn, onChange),
      onQuote: () => openQuote(post, onChange),
      onLike: (btn) => react(post, btn, onChange, LIKE_KEY),
    });
  }

  // Cards drawn before the context came, which says who may import.
  let drawnEarly = [];
  function contextKnown() {
    contextLoaded();
    const early = drawnEarly;
    drawnEarly = [];
    if (ctx.can_import !== hints.can_import) early.forEach((redraw) => redraw());
  }
  // old: the post's card so far, changed in place where possible (postCard).
  function renderPostCard(post, onChange, opts, old) {
    if (post.deleted) return el("div", { class: "post-card post-gone muted", text: "You deleted this post." });
    if (!ctx) drawnEarly.push(onChange);
    if (post.lookup) {
      const lookup = post.lookup;
      post.lookup = null;
      lookup.then((found) => { if (found && onChange) onChange(); });
    }
    const relations = [];
    // Not in a thread where the post it answers shows just above.
    if (post.in_reply_to && !(opts && opts.inThread)) {
      const hint = post.reply_hint_display_name;
      relations.push(relationLine("↩", "reply to", hint || "", post.reply_hint_display_name_html, hint ? "'s post" : " a post", () => openThreadView(post.in_reply_to)));
    }
    const b = post.boosted_by;
    const buttons = buttonsFor(post, onChange), reacting = post.reacting || {};
    // Likes ("+") are the Like button's; the rest show under the post.
    const pills = (post.reactions || []).map((r) => Object.assign({}, r, { me: !!ownReaction(post, r) }));
    return postCard({
      avatar: post.author.avatar_url, name: post.author.display_name, nameHtml: post.author.display_name_html, handle: post.author.handle,
      onAuthor: () => openAccountProfile(post.author.pubkey),
      repostedBy: b ? { avatar: b.avatar_url, name: b.display_name || b.handle, nameHtml: b.display_name_html, handle: b.handle, onclick: () => openAccountProfile(b.pubkey) } : null,
      time: post.created_at, url: post.url, openTitle: "Open on the web",
      relations: relations, html: post.content_html, focused: !!(opts && opts.focused),
      onOpen: () => openThreadView(post.nevent || post.id, (post.counts && post.counts.replies) || 0),
      media: (post.media || []).map((m) => ({ type: m.type, url: m.url, full: m.full_url, description: m.description, poster: m.thumb })),
      reactions: pills,
      onReactPill: reacting.usable ? (r, btn) => pillReact(post, (post.reactions || []).find((x) => x.name === r.name && x.url === r.url) || r, btn, onChange) : null,
      reactOff: reacting.off,
      // A real link: the matrix.to click listener (MSC2931 navigate) only
      // handles those.
      actions: buttons.concat([ownMenu(post, onChange)]),
      // Import, or Open in Matrix once it's there: by the time.
      topActions: [post.already_imported && !outsider && !bridge.absent
        ? postOpenInMatrix(matrixToUrl(post.matrix_room_id, post.matrix_event_id), post.just_imported)
        : known().can_import
          ? postAction("download", "Import to Matrix", (e) => importPost(post, e.currentTarget, onChange)) : null],
    }, old);
  }

  let homeState = null;
  let refreshHome = null; // redraws the Home feed on screen
  let refreshHomeMenu = null; // and its menu, once ctx is there

  // The relay picker: the bridge's relays and the ones the user added,
  // kept in this browser and, for the user, on the bridge (syncPrefs), so
  // they come along to any app or device.
  const BROWSE_RELAYS_STORAGE_KEY = "nostr-bridge-browse-relays";
  const BROWSE_CHOICE_STORAGE_KEY = "nostr-bridge-browse-source";

  const relayList = sourceList(BROWSE_RELAYS_STORAGE_KEY, "nostr-bridge-relay-state", () => known().relays || [], "relays");
  let refreshHomeList = null; // Home, after the list changed elsewhere
  // The list as the bridge keeps it, drawn wherever it shows.
  function relaysSynced() {
    if (profileView || threadView || createIdentityView || communityView) return;
    if (currentTab === "home") { if (homeState && refreshHomeList) refreshHomeList(); }
    else if (currentTab === "settings") render();
  }
  function normalizeRelay(raw) {
    let url = (raw || "").trim();
    if (!url) return "";
    if (!/^wss?:\/\//i.test(url)) url = "wss://" + url.replace(/^https?:\/\//i, "");
    return url.replace(/\/+$/, "");
  }
  function loadBrowseChoice() {
    try { return localStorage.getItem(BROWSE_CHOICE_STORAGE_KEY) || ""; } catch (e) { return ""; }
  }
  function saveBrowseChoice(value) {
    try { localStorage.setItem(BROWSE_CHOICE_STORAGE_KEY, value); } catch (e) {}
  }

  // -- where posts come from: relays themselves if the user allows it, or else the bridge --

  const permission = sourcePermission("nostr-bridge-sources", "Load posts straight from these relays?",
    () => "Posts, threads and profiles can come straight from the relays below. Each then sees your IP address. " + (outsider ? "They can't be shown here otherwise." : "Otherwise this bridge's server loads them for you."),
    () => outsider ? "Don't load" : "Use this server",
    (skipped) => {
      skipped.forEach((url) => {
        const listed = relayList.all().filter((r) => direct.normal(r) === url);
        listed.forEach((r) => relayList.set(r, false));
        if (!listed.length) permission.choose([url], false); // only for names and pictures, or search
      });
      if (refreshHomeMenu) refreshHomeMenu();
    },
    { title: "Continue without any?", text: "None of these relays will be used. You can switch them back on in the list on Home, or add the ones you want there with Add relay." });

  // Which relays there are is in the context, or what the last visit left.
  let contextLoaded;
  const contextReady = new Promise((resolve) => { contextLoaded = resolve; });
  async function relaysKnown() { if (!Array.isArray(known().discovery_relays)) await contextReady; }
  async function signedIn() { if (!sessionId && signIn) await signIn.done.catch(() => {}); }
  function allowedOf(urls) { return direct.relays(urls).filter((r) => permission.choice([r]) === true); }
  // Those of urls the page may use, asking about new ones.
  async function askFor(urls) {
    const unanswered = direct.relays(urls).filter((r) => permission.choice([r]) === null);
    if (unanswered.length) {
      await signedIn(); // what is asked depends on who they are
      await permission.ask(unanswered);
    }
    return allowedOf(urls);
  }
  function directConfig() {
    return { viewer: known().web_viewer_url || "https://njump.me/", discovery: allowedOf(known().discovery_relays), search: allowedOf(known().search_relays) };
  }
  // For reading one post or account; none means through the bridge.
  async function readingRelays() {
    await relaysKnown();
    const own = allowedOf(relayList.enabled());
    if (own.length) return own;
    await signedIn();
    const wanted = direct.relays(relayList.enabled());
    const usable = wanted.length ? (await askFor(wanted.concat(known().discovery_relays))).filter((r) => wanted.includes(r)) : [];
    if (!usable.length && outsider) throw new Error(NOT_ALLOWED);
    return usable;
  }
  const NOT_ALLOWED = "Posts load straight from the relays you allow. Allow some in Settings to see them.";

  // Which of posts are in Matrix isn't waited for: each card is told
  // (renderPostCard) if its post turns out to be.
  // Only for those signed in to the bridge: a post's Matrix copy is theirs
  // to act on, never shown to anyone else (the bridge refuses them anyway).
  function lookUpInMatrix(posts) {
    if (!posts.length || outsider || bridge.absent) return;
    const answer = api("/widget/api/known/posts", { method: "POST", body: { uris: posts.map((p) => p.id).slice(0, 200) } })
      .then((data) => data.known, () => ({}));
    posts.forEach((post) => {
      post.lookup = answer.then((found) => {
        const there = Object.prototype.hasOwnProperty.call(found, post.id) ? found[post.id] : null;
        if (there) Object.assign(post, { already_imported: true, matrix_room_id: there.room_id, matrix_event_id: there.event_id });
        return !!there;
      });
    });
  }

  // Following as the user's own key: whom its follow list (kind 3) names,
  // read from its relays (NIP-65), or else those ticked on Home.
  function ownFeedKey() { return actingRemote() || ownKeys.posting()[0] || null; }
  async function loadOwnFollowing(until) {
    const login = ownFeedKey();
    if (!login) throw new Error("Use your own Nostr key first (at the bottom of the menu).");
    const mine = await keyRelays(login, true);
    const relays = direct.relays(mine.read.length ? mine.read : await askFor(relayList.enabled()), mine.write).slice(0, 10);
    if (!relays.length) throw new Error(NOT_ALLOWED);
    const data = await direct.followingFeed(login.pubkey, relays, until, directConfig());
    lookUpInMatrix(data.posts);
    return data;
  }

  // relays: what to read, or null for Following.
  async function loadFeed(source, relaysNow, until, viaBridge) {
    await relaysKnown();
    if (source === "following") return viaBridge();
    if (source === "own") return loadOwnFollowing(until);
    await askFor(direct.relays(relaysNow()).length ? relaysNow().concat(known().discovery_relays) : []);
    const wanted = relaysNow(); // less any just switched off
    if (!wanted.length) return { posts: [], next_until: null, none: true };
    const usable = allowedOf(wanted);
    await (usable.length === wanted.length ? null : signedIn());
    if (usable.length && (outsider || usable.length === wanted.length)) {
      try {
        const data = await direct.feed(usable, until, directConfig());
        if (data.posts.length || until || outsider) { lookUpInMatrix(data.posts); return data; }
      } catch (e) { await signedIn(); if (outsider) throw e; } // or else the bridge may do better: it can sign in to relays
    }
    if (outsider) throw new Error(NOT_ALLOWED);
    return viaBridge();
  }
  async function loadThread(ref, knownReplies) {
    const viaBridge = () => api("/widget/api/browse/thread?ref=" + encodeURIComponent(ref));
    const relays = await readingRelays();
    if (!relays.length) return viaBridge();
    let data;
    try { data = await direct.thread(ref, relays, allowedOf, directConfig()); } catch (e) { await signedIn(); if (outsider) throw e; return viaBridge(); }
    const top = data.ancestors[0] || data.post;
    // Not all of it was there: the bridge knows more relays.
    if (top && top.in_reply_to && data.ancestors.length < 10) {
      await signedIn();
      if (!outsider) { try { return await viaBridge(); } catch (e) { /* better than nothing */ } }
    }
    // Fewer replies than the card counted (through the bridge, or from
    // other relays): the bridge asks more relays, the author's included.
    if (knownReplies > (data.replies || []).length && !bridge.absent) {
      await signedIn();
      if (!outsider) {
        try {
          const fuller = await viaBridge();
          if (fuller.post && (fuller.replies || []).length > (data.replies || []).length) return fuller;
        } catch (e) { /* what the relays here had */ }
      }
    }
    lookUpInMatrix(data.ancestors.concat([data.post], data.replies).filter(Boolean));
    return data;
  }
  async function loadAccount(pubkey) {
    const viaBridge = () => api("/widget/api/browse/account?pubkey=" + encodeURIComponent(pubkey));
    const relays = await readingRelays();
    if (!relays.length) return viaBridge();
    const account = await direct.account(pubkey, relays, directConfig());
    await signedIn();
    if (outsider) return account;
    return account.found ? Object.assign(account, await api("/widget/api/known/account?pubkey=" + encodeURIComponent(pubkey))) : viaBridge();
  }
  async function loadAccountPosts(pubkey, until) {
    const viaBridge = () => api("/widget/api/browse/account/posts?pubkey=" + encodeURIComponent(pubkey) + (until ? "&until=" + until : ""));
    const relays = await readingRelays();
    if (!relays.length) return viaBridge();
    const theirs = allowedOf(await direct.writeRelays(pubkey, relays, directConfig()));
    await signedIn();
    if (!theirs.length && !outsider) return viaBridge(); // on relays the page doesn't use
    try {
      const data = await direct.accountPosts(pubkey, direct.relays(theirs, relays), until, directConfig());
      lookUpInMatrix(data.posts);
      return data;
    } catch (e) { if (outsider) throw e; return viaBridge(); }
  }
  async function loadSearch(q) {
    const viaBridge = () => api("/widget/api/browse/search?q=" + encodeURIComponent(q));
    await signedIn();
    // Looking up a handle contacts its domain, which isn't asked about.
    if (!outsider && /@|:\/\//.test(q)) return viaBridge();
    const relays = await readingRelays();
    if (outsider) await askFor(known().search_relays);
    else if (!relays.length || !directConfig().search.length) return viaBridge();
    try {
      const data = await direct.search(q, relays, directConfig());
      lookUpInMatrix(data.posts);
      return data;
    } catch (e) { if (outsider) throw e; return viaBridge(); }
  }

  function renderSourcesCard(app) {
    const urls = direct.relays(relayList.all(), known().discovery_relays, known().search_relays, Object.keys(permission.answered()));
    if (!urls.length) return;
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Where posts come from" }),
      el("div", { class: "sub", text: "Relays this page loads from itself: faster, and they see your IP address. " + (outsider ? "The others aren't used." : "The bridge's server loads the others for you, and Following.") }),
      ...urls.map((r) => toggleRow("Load straight from " + r.replace(/^wss:\/\//, ""), "", permission.choice([r]) === true, (on) => permission.choose([r], on))),
    ]));
  }

  // Ticked relays are in Global.
  let relaysChanged = false;
  function browseOptions(selected, onAdded, onRemoved) {
    const options = outsider ? [] : [{ value: "following", label: "Following" }];
    const own = ownFeedKey();
    if (own) options.push({ value: "own", label: "Following as " + keyLabel(own) });
    options.push({ value: "global", label: "Global" });
    const listed = relayList.all();
    const shown = (url) => url.replace(/^wss:\/\//, "");
    listed.forEach((url, i) => options.push({
      value: "relay:" + url, label: shown(url), separated: i === 0, checked: relayList.isOn(url),
      oncheck: (on) => { relayList.set(url, on); relaysChanged = true; },
      ondelete: () => { relayList.remove(url); onRemoved(url); },
    }));
    const chosen = selected && selected.indexOf("relay:") === 0 ? selected.slice(6) : "";
    if (chosen && !listed.includes(chosen)) options.push({ value: selected, label: shown(chosen) });
    options.push({ value: "__add__", label: "Add relay…", separated: true, action: () => openAddRelayModal((url) => onAdded("relay:" + url)) });
    options.push({ value: "__reset__", label: "Reset to default…", action: () => openResetRelaysModal(() => onAdded("global")) });
    return options;
  }

  function openResetRelaysModal(onReset) {
    const own = relayList.own();
    const body = modalBody("Reset to default?");
    body.appendChild(el("div", { class: "sub", text: "Your list goes back to this bridge's own: those you deleted come back, all are switched on, and those you added are removed" + (own.length ? " (" + own.join(", ") + ")." : ".") }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Reset", () => { relayList.reset(); closeModal(); onReset(); }),
    ]));
    openModal(body);
  }

  function openAddRelayModal(onAdded) {
    const body = modalBody("Add a relay to browse");
    const input = el("input", { type: "text", placeholder: "wss://relay.example.org" });
    body.appendChild(el("div", { class: "row" }, [field("Relay", input)]));
    function submit() {
      const url = normalizeRelay(input.value);
      if (!url) return;
      relayList.add(url);
      closeModal();
      onAdded(url);
    }
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
    body.appendChild(modalActions([primaryButton("Add", submit)]));
    openModal(body);
    setTimeout(() => input.focus(), 0);
  }

  // Without a remembered choice, what Home opens on depends on ctx.
  function homeReady() { return !!(homeState || loadBrowseChoice() || typeof known().has_profile === "boolean"); }

  function newHomeState(source) {
    return { source: source, until: null, posts: [], loading: false, done: false, failed: null, notice: "", scrollY: 0 };
  }

  function renderHomeTimeline(app) {
    if (!homeState) {
      const initial = loadBrowseChoice() || (outsider ? "global" : "") || (known().has_profile ? "following" : "global");
      homeState = newHomeState(initial);
    }
    // Following as one's own key, once there's none.
    if (homeState.source === "own" && !ownFeedKey()) homeState = newHomeState("global");
    const state = homeState;

    const search = searchField("Search people or posts, or paste an npub, name@domain or post link", () => runSearch());
    const searchInput = search.input;
    const searchResults = el("div");
    function switchTo(value) {
      // A new state, so a page of the old feed still loading goes nowhere.
      homeState = newHomeState(value);
      saveBrowseChoice(value);
      render();
    }
    // Deleting the one on screen leaves it; deleting another redraws the menu.
    function removed(url) {
      if (state.source === "relay:" + url) { switchTo("global"); return; }
      relaysChanged = true;
      refreshHomeMenu();
    }
    const sourceSelect = dropdown(browseOptions(state.source, switchTo, removed), state.source, switchTo, "What to browse");
    function applyChanges() {
      if (!relaysChanged) return;
      relaysChanged = false;
      if (state.source === "global") switchTo("global");
    }
    sourceSelect.addEventListener("close", applyChanges);
    refreshHomeMenu = () => sourceSelect.setOptions(browseOptions(state.source, switchTo, removed));
    refreshHomeList = () => {
      relaysChanged = true;
      refreshHomeMenu();
      if (!document.querySelector(".dropdown-menu")) applyChanges();
    };

    function accountRow(a) {
      return el("div", { class: "list-item clickable", onclick: () => openAccountProfile(a.pubkey) }, [
        avatarEl(a.avatar_url, a.display_name),
        el("div", { class: "meta" }, [
          nameNode("div", "name", a.display_name, a.display_name_html),
          el("div", { class: "handle", text: a.handle }),
        ]),
      ]);
    }

    async function runSearch() {
      const q = searchInput.value.trim();
      if (!q) return;
      searchResults.innerHTML = "";
      searchResults.appendChild(el("div", { class: "muted", text: "Searching…" }));
      try {
        const data = await loadSearch(q);
        searchResults.innerHTML = "";
        if (data.open) { searchInput.value = ""; openThreadView(data.open); return; }
        if (!data.accounts.length && !data.posts.length) { searchResults.appendChild(el("div", { class: "muted", text: "Nothing found." })); return; }
        data.accounts.forEach((a) => searchResults.appendChild(accountRow(a)));
        if (data.posts.length) {
          const postsBox = el("div", { class: "feed section" });
          data.posts.forEach((p) => postsBox.appendChild(renderLiveCard(p)));
          searchResults.appendChild(postsBox);
        }
      } catch (err) {
        searchResults.innerHTML = "";
        if (err.undecided) searchResults.appendChild(loadFailed(err, runSearch)); else toast(err.message, false);
      }
    }

    const browseRow = [sourceSelect];
    if (state.source.indexOf("relay:") === 0 && relayList.all().includes(state.source.slice(6))) {
      browseRow.push(dangerButton("Remove", () => { relayList.remove(state.source.slice(6)); switchTo("global"); }));
    }
    const description = state.source === "following"
      ? "Posts from the accounts your Active identity follows."
      : state.source === "own" ? "Posts from the accounts your own Nostr key follows, from its relays."
      : state.source === "global" ? "Recent posts on the relays ticked in the list."
      : "Recent posts on " + state.source.slice(6) + ".";
    app.appendChild(el("div", { class: "row" }, [search, primaryButton("Go", runSearch)]));
    app.appendChild(searchResults);
    app.appendChild(el("div", { class: "row" }, browseRow));
    app.appendChild(el("div", { class: "sub small", text: description }));

    const feed = el("div", { class: "feed" });
    app.appendChild(feed);
    const sentinel = el("div");
    app.appendChild(sentinel);

    const cards = new Map();
    function feedNodes() {
      const nodes = [];
      if (state.notice && !state.posts.length && !state.loading) {
        nodes.push(el("div", { class: "placeholder" }, [el("div", { text: state.notice })]));
        return nodes;
      }
      if (!state.posts.length && !state.loading && !state.failed) {
        nodes.push(el("div", { class: "placeholder", text: "Nothing to show yet." }));
        return nodes;
      }
      state.posts.forEach((p) => {
        const onChange = () => { cards.set(p, renderPostCard(p, onChange, null, cards.get(p))); renderFeedList(); };
        if (!cards.has(p)) cards.set(p, renderPostCard(p, onChange));
        nodes.push(cards.get(p));
      });
      if (state.loading && !sessionId && !bridge.absent) nodes.push(connectingNode());
      else if (state.loading) { for (let i = 0; i < 3; i++) nodes.push(skeletonCard()); }
      else if (state.failed) nodes.push(loadFailed(state.failed, retryLoad));
      return nodes;
    }
    function renderFeedList() { syncChildren(feed, feedNodes()); }
    refreshHome = renderFeedList;
    function retryLoad() { state.failed = null; loadMore(); }
    // Answered meanwhile, in Settings.
    if (state.failed && state.failed.undecided && state.failed.answered()) state.failed = null;

    async function loadMore() {
      if (state.loading || state.done || state.failed) return;
      state.loading = true;
      renderFeedList();
      try {
        const NO_RELAYS = "No relays are switched on. Tick some in the list above, or add one with Add relay.";
        const relaysNow = () => state.source.indexOf("relay:") === 0 ? [state.source.slice(6)] : relayList.enabled();
        let path = "/widget/api/browse/feed?source=";
        if (state.source.indexOf("relay:") === 0) path += "relay&relay=" + encodeURIComponent(state.source.slice(6));
        else path += encodeURIComponent(state.source);
        if (state.source === "global" && known().relays) {
          const ticked = relayList.enabled(), own = known().relays;
          if (!ticked.length) {
            state.notice = NO_RELAYS;
            state.done = true;
            return;
          }
          // The bridge's own list is one everybody shares.
          if (ticked.length !== own.length || ticked.some((r) => !own.includes(r))) path += "&relays=" + encodeURIComponent(ticked.join(","));
        }
        if (state.until) path += "&until=" + state.until;
        const data = await loadPage(() => loadFeed(state.source, relaysNow, state.until, () => api(path)));
        if (data.none) { state.notice = NO_RELAYS; state.done = true; return; }
        if (data.needs_id) state.notice = "Create a Nostr identity to see the accounts you follow.";
        else if (data.no_follows) state.notice = state.source === "own" ? "Your Nostr key doesn't follow anyone yet, or its follow list isn't on the relays this page may use."
          : "Your Active identity doesn't follow anyone yet. Search for people above.";
        state.until = data.next_until || null;
        state.done = !data.next_until;
        const seen = new Set(state.posts.map((p) => p.id));
        state.posts = state.posts.concat(data.posts.filter((p) => !seen.has(p.id)));
      } catch (e) {
        state.failed = e;
      } finally {
        state.loading = false;
        if (state === homeState) refreshHome();
      }
    }

    renderFeedList();
    function restoreScroll() {
      if (!state.scrollY) return;
      requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, state.scrollY)));
    }
    if (!state.posts.length) loadMore().then(restoreScroll);
    else restoreScroll();

    if (window.__homeScrollHandler) window.removeEventListener("scroll", window.__homeScrollHandler);
    window.__homeScrollHandler = () => { if (!mobileMenuOpen) state.scrollY = window.scrollY; }; // the phone menu hides the page
    window.addEventListener("scroll", window.__homeScrollHandler);

    if (window.__timelineObserver) window.__timelineObserver.disconnect();
    window.__timelineObserver = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMore(); });
    window.__timelineObserver.observe(sentinel);
  }

  // -- profiles (own, or any account) -----------------------------------------

  function renderProfilePostFeed(page, pubkey) {
    const feed = el("div", { class: "feed" }, [el("div", { class: "spinner", role: "status", "aria-label": "Loading posts" })]);
    const sentinel = el("div");
    page.appendChild(el("div", { class: "profile-body" }, [feed, sentinel]));
    let until = null, loading = false, done = false, failure = null, first = true;
    function loadMorePosts(retry) {
      if (loading || done || (failure && !retry)) return;
      loading = true;
      if (failure) { failure.remove(); failure = null; }
      loadPage(() => loadAccountPosts(pubkey, until))
        .then((data) => {
          if (first) { feed.innerHTML = ""; first = false; }
          if (!data.posts.length && !feed.children.length) feed.appendChild(el("div", { class: "placeholder", text: "No posts found." }));
          data.posts.forEach((post) => feed.appendChild(renderLiveCard(post)));
          until = data.next_until || null;
          done = !until;
        })
        .catch((e) => {
          if (first) { feed.innerHTML = ""; first = false; }
          failure = loadFailed(e, () => loadMorePosts(true));
          feed.appendChild(failure);
        })
        .finally(() => { loading = false; });
    }
    loadMorePosts();
    const observer = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMorePosts(); });
    observer.observe(sentinel);
  }

  function openAccountProfile(pubkey) {
    if (!pubkey) return;
    clearOverlays();
    profileView = { pubkey: pubkey };
    mobileMenuOpen = false;
    render();
  }

  // knownReplies: how many replies the card it was opened from counted.
  function openThreadView(ref, knownReplies) {
    if (!ref) return;
    clearOverlays();
    threadView = { ref: ref, knownReplies: knownReplies || 0 };
    render();
  }

  function renderProfilePage(app, view) {
    const page = bleedPage(() => { profileView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    function act(path, body, btn) {
      if (btn) btn.disabled = true;
      api(path, { method: "POST", body: body })
        .then(() => { toast("Done.", true); return refresh(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { if (btn) btn.disabled = false; });
    }
    function renderAccount(p) {
      content.innerHTML = "";
      const top = [];
      if (p.is_local) {
        if (p.room_id) top.push(small(linkButton("Open Profile Room", matrixToUrl(p.room_id))));
      } else if (activeId()) {
        if (p.room_id) top.push(small(linkButton("Open room", matrixToUrl(p.room_id))));
        top.push(small(plainButton("DM", (e) => act("/widget/api/dm", { account: p.npub }, e.currentTarget))));
        top.push(small(p.is_following
          ? dangerButton("Unfollow", (e) => act("/widget/api/unfollow", { account: p.npub }, e.currentTarget))
          : primaryButton("Follow", (e) => act("/widget/api/follow", { account: p.npub }, e.currentTarget))));
      }
      const extra = [];
      if (p.website) extra.push(el("div", { class: "sub" }, [el("a", { href: p.website, target: "_blank", rel: "noopener", text: p.website })]));
      if (!p.is_local && activeId() && p.room_id && (p.is_following || ctx.is_admin)) {
        extra.push(el("div", { class: "row" }, [small(plainButton("Bring in older posts", (e) => backfill(p.room_id, e.currentTarget)))]));
      }
      if (!p.is_local && activeId()) {
        extra.push(el("div", { class: "row" }, [
          small(p.is_blocked
            ? plainButton("Unblock", (e) => act("/widget/api/block", { account: p.npub, block: false }, e.currentTarget))
            : dangerButton("Block", withConfirm("Block this account? This also unfollows it.",
                (btn) => act("/widget/api/block", { account: p.npub, block: true }, btn)))),
        ]));
      }
      extra.push(el("a", { href: p.url, target: "_blank", rel: "noopener", text: "View on the web" }));
      content.appendChild(profileHeader({
        banner: p.banner_url, avatar: p.avatar_url, name: p.display_name, nameHtml: p.display_name_html, handle: p.handle, id: p.npub, bio: p.bio_html, top: top, extra: extra,
      }));
      renderProfilePostFeed(content, p.pubkey);
    }
    function refresh() {
      return loadAccount(view.pubkey).then(renderAccount);
    }
    refresh().catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that profile.", render));
    });
  }

  function renderThreadPage(app, view) {
    const page = bleedPage(() => { threadView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    loadThread(view.ref, view.knownReplies).then((data) => {
      content.innerHTML = "";
      if (!data.post) { content.appendChild(loadingNote("Couldn't load that post.")); return; }
      const ancestors = (data.ancestors || []).map((p, i) => {
        // The next post down this chain is a reply to it.
        if (p.counts && (p.counts.replies || 0) < 1) p.counts = Object.assign({}, p.counts, { replies: 1 });
        return renderLiveCard(p, { inThread: i > 0 });
      });
      content.appendChild(threadLayout(ancestors, renderLiveCard(data.post, { focused: true, inThread: ancestors.length > 0 }),
        sentReplyCards(data.post.uri, data.replies).concat((data.replies || []).map((reply) => ({ post: renderLiveCard(reply, { inThread: true }) })))));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that thread.", render));
    });
  }

  // -- Profile section --------------------------------------------------------

  // -- without a profile -----------------------------------------------------------

  const REPOSITORY = "https://github.com/Haven-Organization/matrix-appservice-nostr";
  function openProfileTab() { currentTab = "profile"; clearOverlays(); mobileMenuOpen = false; render(); }
  let myAvatar = null;
  function loadMyAvatar() {
    if (!myAvatar) {
      myAvatar = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_avatar"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myAvatar;
  }
  let myBanner = null;
  function loadMyBanner() {
    if (!myBanner) {
      myBanner = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_banner"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myBanner;
  }
  function renderNoProfile(app, options) {
    const p = ctx.profile;
    app.appendChild(profileAd(Object.assign({
      network: "Nostr", name: p.display_name, handle: p.handle, avatar: loadMyAvatar(), access: p.access, problem: p.problem, custom: p.custom,
      domain: ctx.domain, server: (ctx.matrix_user_id || ctx.user || "").replace(/^[^:]*:/, ""), pitch: "With a Nostr bridge, you can post to Matrix and Nostr all with one account.", repository: REPOSITORY,
    }, options)));
  }
  function renderSectionAd(app, p) {
    app.appendChild(sectionAd(Object.assign({
      action: primaryButton(ctx.profile.access === "eligible" ? "Create your profile first" : "How to get a profile", openProfileTab),
    }, p)));
  }

  function openCustomProfile() {
    const body = modalBody("Choose another name");
    const error = errorBox();
    const input = el("input", { type: "text", placeholder: "name" });
    const create = primaryButton("Create Profile", (e) => {
      if (!input.value.trim()) { error.show("Choose a name first."); return; }
      error.hide();
      const btn = e.currentTarget;
      btn.disabled = true;
      const before = (ctx.ids || []).length;
      api("/widget/api/create", { method: "POST", body: { name: input.value.trim() } })
        .then(() => loadContext())
        .then(() => {
          if ((ctx.ids || []).length > before) { toast("Profile created.", true); closeModal(); }
          else error.show("It wasn't created: the bot says why in the room.");
        })
        .catch((err) => error.show(err.message))
        .finally(() => { btn.disabled = false; });
    });
    body.appendChild(el("div", { class: "sub", text: "Lowercase letters, digits, dashes, underscores and dots. Your handle will be name@" + ctx.domain + "." }));
    body.appendChild(el("div", { class: "row" }, [input]));
    body.appendChild(error);
    body.appendChild(modalActions([plainButton("Cancel", closeModal), create]));
    openModal(body);
    setTimeout(() => input.focus(), 0);
  }

  // A bridge new enough for it (ctx.profile.create_v2): name, room, sync and
  // looks in one dialog.
  function openCreateProfile() {
    createProfileModal({
      network: "Nostr", ctx: ctx, custom: !!ctx.profile.custom, api: api, myAvatar: loadMyAvatar(), myBanner: loadMyBanner(), done: loadContext,
      placeholder: "name", hint: "Lowercase letters, digits, dashes, underscores and dots. Your handle will be {name}@" + ctx.domain + ".",
    });
  }

  function renderOwnProfileTab(app) {
    if (!ctx.can_import && !(ctx.ids || []).some((i) => i.profile_room)) {
      renderNoProfile(app, ctx.profile.create_v2 ? { onCreate: openCreateProfile } : {
        onDefault: (e) => doAction("/widget/api/create", { name: "" }, e.currentTarget),
        onCustom: openCustomProfile,
      });
      if (ctx.profile.access === "eligible") renderKeysCards(app);
      return;
    }
    const page = bleedPage(null);
    page.appendChild(loadingNote());
    app.appendChild(page);
    const active = activeId();

    function upload(which, file) {
      api("/widget/api/profile/image?which=" + which + "&id=" + active.number, {
        method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, raw: file,
      }).then(() => { toast(which === "avatar" ? "Avatar updated." : "Banner updated.", true); return loadContext(); })
        .catch((err) => toast(err.message, false));
    }

    function renderOwn(s) {
      page.innerHTML = "";
      const extra = [];
      if (s.website) extra.push(el("div", { class: "sub" }, [el("a", { href: s.website, target: "_blank", rel: "noopener", text: s.website })]));
      if (s.lud16) extra.push(el("div", { class: "sub", text: "\u{26A1} " + s.lud16 }));
      if (!s.editable) extra.push(el("div", { class: "sub", text: "This identity has no Profile Room: its profile follows your Matrix name and avatar." }));
      extra.push(el("div", { class: "row" }, [
        s.editable ? small(primaryButton("Edit profile", () => openEditProfile(s))) : null,
        small(plainButton("Import follows", (e) => doAction("/widget/api/import_follows", { id: String(s.number) }, e.currentTarget))),
        s.room_id ? small(linkButton("Open Profile Room", matrixToUrl(s.room_id))) : null,
      ]));
      if (s.room_id) extra.push(profileSyncRow(api, s.room_id, s.profile_sync, () => watchProfile(
        () => api("/widget/api/profile?id=" + s.number), (x) => [x.avatar_url, x.banner_url, x.display_name].join("\n"), s,
        (x) => { const fresh = headerOf(x); header.replaceWith(fresh); header = fresh; }, () => header.isConnected)));
      extra.push(el("a", { href: s.public_url, target: "_blank", rel: "noopener", text: "View on the web" }));
      const headerOf = (s) => profileHeader({
        banner: s.banner_url, onBanner: s.editable ? (file) => upload("banner", file) : null,
        avatar: s.avatar_url, onAvatar: s.editable ? (file) => upload("avatar", file) : null,
        name: s.display_name || s.handle, handle: s.handle, id: s.npub, bioText: s.about, extra: extra,
        top: [el("div", { class: "profile-stats" }, [
          el("div", { class: "profile-stat", text: "Known followers: " + s.followers_count }),
          el("div", { class: "profile-stat clickable", text: "Following: " + s.following_count, title: "Following", onclick: () => openFollowingList(s) }),
        ])],
      });
      let header = headerOf(s);
      page.appendChild(header);
      const more = el("div", { class: "profile-body" });
      renderIdentitiesCard(more);
      renderKeysCards(more);
      page.appendChild(more);
      renderProfilePostFeed(page, s.pubkey);
    }
    api("/widget/api/profile?id=" + active.number).then(renderOwn).catch((e) => {
      page.innerHTML = "";
      page.appendChild(loadingNote(e.message || "Couldn't load your profile."));
    });
  }

  function openEditProfile(s) {
    const f = s.fields || {};
    const name = el("input", { type: "text", value: f.name || "" });
    const about = el("textarea", { rows: "4" });
    about.value = f.about || "";
    const website = el("input", { type: "text", value: f.website || "", placeholder: "https://example.org" });
    const lud16 = el("input", { type: "text", value: f.lud16 || "", placeholder: "name@example.org" });
    const body = modalBody("Edit profile");
    [
      el("div", { class: "sub", text: "This is your Profile Room's name and topic too. Changes are published to Nostr." }),
      el("div", { class: "row" }, [field("Display name", name)]),
      el("div", { class: "row" }, [field("About you", about)]),
      el("div", { class: "row" }, [field("Website", website)]),
      el("div", { class: "row" }, [field("Lightning address", lud16)]),
      modalActions([
        plainButton("Cancel", closeModal),
        primaryButton("Save", (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          api("/widget/api/profile/update", { method: "POST", body: {
            id: String(s.number), name: name.value, about: about.value, website: website.value, lud16: lud16.value,
          } }).then(() => { toast("Profile updated.", true); closeModal(); return loadContext(); })
            .catch((err) => toast(err.message, false))
            .finally(() => { btn.disabled = false; });
        }),
      ]),
    ].forEach((node) => body.appendChild(node));
    openModal(body);
  }

  function openFollowingList(s) {
    const body = modalBody("Following");
    const content = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    body.appendChild(content);
    openModal(body);
    function load() {
      api("/widget/api/following?id=" + s.number).then((data) => {
        content.innerHTML = "";
        content.appendChild(el("div", { class: "row" }, [
          small(plainButton("Import follows", (e) => doAction("/widget/api/import_follows", { id: String(s.number) }, e.currentTarget))),
        ]));
        if (!data.following.length) { content.appendChild(el("div", { class: "muted", text: "Not following anyone yet." })); return; }
        content.appendChild(el("div", { class: "list" }, data.following.map((f) => {
          const open = () => { closeModal(); openAccountProfile(f.pubkey); };
          return el("div", { class: "list-item" }, [
            avatarEl(f.avatar_url, f.display_name, "clickable", open),
            el("span", { class: "grow name clickable", text: f.display_name, onclick: open }),
            small(plainButton("Unfollow", (e) => doAction("/widget/api/unfollow", { account: f.npub }, e.currentTarget).then(load))),
          ]);
        })));
      }).catch(() => { content.innerHTML = ""; content.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  function renderIdentitiesCard(page) {
    const list = el("div", { class: "list" });
    ctx.ids.forEach((i) => {
      list.appendChild(el("div", { class: "list-item" }, [
        el("div", { class: "meta" }, [
          el("div", { class: "name wrap" }, [
            el("span", { text: i.handle }),
            i.active ? badge("active", true) : null,
            i.tier === "shadow" ? badge("shadow") : null,
          ]),
          el("div", { class: "note", text: "key " + i.key + " · " + i.followers + " known followers" }),
        ]),
        i.active ? null : small(plainButton("Switch", (e) => doAction("/widget/api/switch", { id: String(i.number) }, e.currentTarget))),
      ]));
    });
    const children = [el("div", { class: "sub", text: "Your Active identity is the one that posts, follows and replies for you." }), list];
    if (canCreateMore()) children.push(el("div", { class: "row" }, [plainButton("New identity", openCreateIdentity)]));
    page.appendChild(section("Your identities", children));
  }

  // Bringing your own key, a remote signer, and exporting a key. Keys go
  // only to the bridge, over HTTPS, never into a room message.
  function renderKeysCards(page) {
    function modeFields() {
      const name = el("input", { type: "text" });
      const idSelect = dropdown(ctx.ids.map((i) => ({ value: String(i.number), label: i.handle })), ctx.ids.length ? String(ctx.ids[0].number) : "", null, "Identity");
      const confirm = el("input", { type: "text" });
      const warn = el("div", { class: "warn hidden", text: "Replacing a key loses the followers of the old key: they follow the key, not the handle." });
      const newRow = el("div", { class: "row" }, [field("Name for the new identity", name)]);
      const replaceRow = el("div", { class: "row hidden" }, [idSelect, field("Type the identity's name to confirm", confirm)]);
      const follows = checkRow("bring in who this key follows", true);
      const posts = checkRow("bring in its latest posts", true);
      const mode = dropdown([{ value: "new", label: "as a new identity" }].concat(
        ctx.ids.length ? [{ value: "replace", label: "replacing an identity's key" }] : []), "new", (value) => {
        const replacing = value === "replace";
        newRow.classList.toggle("hidden", replacing);
        replaceRow.classList.toggle("hidden", !replacing);
        warn.classList.toggle("hidden", !replacing);
      }, "How to use this key");
      return {
        nodes: [el("div", { class: "row" }, [mode]), newRow, replaceRow, warn, follows, posts],
        body: () => {
          const b = { mode: mode.value, import_follows: follows.input.checked, import_posts: posts.input.checked ? 20 : 0 };
          if (mode.value === "new") b.name = name.value; else { b.id = idSelect.value; b.confirm = confirm.value; }
          return b;
        },
      };
    }
    const imp = modeFields();
    const keyInput = el("input", { type: "password", autocomplete: "off" });
    const pwInput = el("input", { type: "password", autocomplete: "off" });
    const sig = modeFields();
    const uriInput = el("input", { type: "text", placeholder: "bunker://…", autocomplete: "off" });
    const authBox = el("div");
    page.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Bring your own key" }),
      el("div", { class: "sub", text: "Use a Nostr key you already have, so your existing followers come with you. Keys go straight to the bridge over HTTPS and are stored encrypted; never paste one into a chat message." }),
      el("details", {}, [el("summary", { text: "Import an nsec or ncryptsec" }),
        el("div", { class: "row" }, [field("nsec1… or ncryptsec1… or hex", keyInput)]), el("div", { class: "row" }, [field("Password (only for ncryptsec)", pwInput)])].concat(imp.nodes).concat([
        el("div", { class: "row" }, [primaryButton("Import key", (e) => {
          const body = Object.assign(imp.body(), { key: keyInput.value, password: pwInput.value });
          doAction("/widget/api/key/import", body, e.target).then(() => { keyInput.value = ""; pwInput.value = ""; });
        })]),
      ])),
      el("details", {}, [el("summary", { text: "Connect a remote signer (NIP-46)" }),
        el("div", { class: "sub", text: "Your key stays in your signer app (nsec.app, Amber, …). Paste its bunker:// address. Posting and DMs need the signer to be online." }),
        el("div", { class: "row" }, [field("Signer address", uriInput)])].concat(sig.nodes).concat([
        el("div", { class: "row" }, [primaryButton("Connect signer", (e) => {
          e.target.disabled = true;
          api("/widget/api/key/import", { method: "POST", body: Object.assign(sig.body(), { uri: uriInput.value }) })
            .then((r) => {
              authBox.innerHTML = "";
              if (r.auth_url) {
                authBox.appendChild(el("div", { class: "warn" }, [
                  el("span", { text: "Approve the bridge in your signer: " }),
                  el("a", { href: r.auth_url, target: "_blank", rel: "noopener", text: r.auth_url }),
                  el("span", { text: ", then press Connect again." }),
                ]));
              } else { toast(r.message || "Done.", true); return loadContext(); }
            })
            .catch((err) => toast(err.message, false))
            .finally(() => { e.target.disabled = false; });
        })]),
        authBox,
      ])),
    ]));
    const exportable = ctx.ids.filter((i) => i.exportable);
    if (!exportable.length) return;
    const exportSelect = dropdown(exportable.map((i) => ({ value: String(i.number), label: i.handle })), String(exportable[0].number), null, "Identity");
    const exportPw = el("input", { type: "password", autocomplete: "off" });
    const exported = el("div");
    page.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Export a key" }),
      el("div", { class: "warn", text: "Anyone with this key is that Nostr identity. Only export it to put it in your own Nostr app or signer." }),
      el("div", { class: "row" }, [exportSelect]),
      el("div", { class: "row" }, [field("Password to protect it (recommended)", exportPw)]),
      el("div", { class: "row" }, [dangerButton("Show key", (e) => {
        e.target.disabled = true;
        api("/widget/api/key/export", { method: "POST", body: { id: exportSelect.value, password: exportPw.value } })
          .then((r) => {
            exported.innerHTML = "";
            exported.appendChild(el("div", { class: "sub", text: r.encrypted ? "Protected with your password (NIP-49):" : "Unprotected secret key:" }));
            exported.appendChild(el("div", { class: "secret", text: r.key }));
          })
          .catch((err) => toast(err.message, false))
          .finally(() => { e.target.disabled = false; });
      })]),
      exported,
    ]));
  }

  // -- Communities -------------------------------------------------------------

  let communitiesCache = null;

  // A community's images may be sealed for its members, so they're fetched
  // with the session. Each is fetched once while the widget is open.
  const communityImages = {};
  function communityImage(id, which) {
    const key = id + " " + which;
    if (!communityImages[key]) {
      const path = "/widget/api/communities/image?community=" + encodeURIComponent(id) + "&which=" + which;
      communityImages[key] = fetch(bridge.url(path), { headers: { "Authorization": "Bearer " + sessionId } })
        .then((res) => {
          if (res.ok) return res.blob().then((data) => URL.createObjectURL(data));
          if (res.status !== 404) delete communityImages[key];
          return null;
        })
        .catch(() => { delete communityImages[key]; return null; });
    }
    return communityImages[key];
  }

  function renderCommunitiesTab(app) {
    if (!ctx.has_profile) {
      renderSectionAd(app, { icon: "group", title: "Communities", text: "Create or join communities and groups on Nostr.", points: ["Concord communities, with channels and roles", "NIP-29 groups, each on its own relay", "Every channel is a Matrix room"] });
      return;
    }
    const linkInput = el("input", { type: "text", placeholder: "Concord invite link, or a NIP-29 group (naddr1… or relay.example'group)" });
    const nameInput = el("input", { type: "text", placeholder: "name of a new community" });
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Join or create" }),
      el("div", { class: "sub", text: "Concord communities (Armada, Vector, …) are encrypted on Nostr, but stored readable on this homeserver once bridged. NIP-29 groups (Flotilla, Chachi, 0xchat, …) live on one relay." }),
      el("div", { class: "row" }, [linkInput, primaryButton("Join", (e) => {
        if (!linkInput.value.trim()) return;
        doAction("/widget/api/communities/join", { link: linkInput.value.trim() }, e.target).then(() => { linkInput.value = ""; communitiesCache = null; render(); });
      })]),
      el("div", { class: "row" }, [nameInput, plainButton("Create community", (e) => {
        if (!nameInput.value.trim()) return;
        doAction("/widget/api/communities/create", { name: nameInput.value.trim() }, e.target).then(() => { nameInput.value = ""; communitiesCache = null; render(); });
      })]),
    ]));
    const concordList = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    const groupList = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [el("h2", { text: "Concord communities" }), concordList]));
    app.appendChild(el("div", { class: "section" }, [el("h2", { text: "NIP-29 groups" }), groupList]));
    api("/widget/api/communities").then((data) => {
      communitiesCache = data;
      concordList.innerHTML = "";
      if (!data.concord.length) concordList.appendChild(el("div", { class: "muted", text: "None yet." }));
      data.concord.forEach((c) => {
        const node = tile({
          name: c.name, handle: "as " + c.as.join(", "),
          foot: c.role + " · " + c.channels.length + " channel" + (c.channels.length === 1 ? "" : "s"),
          action: c.space_id ? small(linkButton("Open", matrixToUrl(c.space_id))) : null,
        }, () => { clearOverlays(); communityView = { id: c.id }; render(); });
        concordList.appendChild(node);
        communityImage(c.id, "icon").then((url) => { if (url) node.querySelector(".avatar").replaceWith(avatarEl(url, c.name)); });
        communityImage(c.id, "banner").then((url) => { if (url) node.querySelector(".tile-banner").style.backgroundImage = 'url("' + url + '")'; });
      });
      groupList.innerHTML = "";
      if (!data.groups.length) groupList.appendChild(el("div", { class: "muted", text: "None yet." }));
      data.groups.forEach((g) => {
        groupList.appendChild(el("div", { class: "list-item stack" }, [
          avatarEl(g.avatar_url, g.name),
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [
              el("span", { text: g.name }), badge(g.role, g.role !== "member"), g.private ? badge("private") : null,
            ]),
            el("div", { class: "note", text: "on " + g.host + " · as " + g.as.join(", ") }),
          ]),
          el("div", { class: "actions" }, [
            g.room_id ? small(linkButton("Open", matrixToUrl(g.room_id))) : null,
            small(dangerButton("Leave", withConfirm("Leave " + g.name + "?", (btn) => leaveCommunity("group", g.key, btn)))),
          ]),
        ]));
      });
    }).catch(() => {
      concordList.innerHTML = ""; groupList.innerHTML = "";
      concordList.appendChild(el("div", { class: "muted", text: "Couldn't load." }));
    });
  }

  function leaveCommunity(type, id, btn) {
    return api("/widget/api/communities/leave", { method: "POST", body: { type: type, id: id } })
      .then((data) => { toast(data.message || "Left.", true); communityView = null; communitiesCache = null; steps.closing(); render(); })
      .catch((e) => { toast(e.message, false); if (btn) btn.disabled = false; });
  }

  function renderCommunityPage(app, view) {
    const page = bleedPage(() => { communityView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    function draw(data) {
      const c = data.concord.find((x) => x.id === view.id);
      content.innerHTML = "";
      if (!c) { content.appendChild(loadingNote("You're not in that community any more.")); return; }
      const top = [
        c.space_id ? small(linkButton("Open space", matrixToUrl(c.space_id))) : null,
        c.can_leave ? small(dangerButton("Leave", withConfirm("Leave " + c.name + "? You'll be taken out of its rooms.", (btn) => leaveCommunity("concord", c.id, btn)))) : null,
      ];
      const extra = [
        el("div", { class: "row" }, [badge(c.role, c.role !== "member")]),
        el("div", { class: "sub", text: c.members + " members · you're in as " + c.as.join(", ") }),
      ];
      const header = (icon, banner) => profileHeader({ avatar: icon, banner: banner, name: c.name, bioText: c.description, top: top, extra: extra });
      let head = header(null, null);
      content.appendChild(head);
      Promise.all([communityImage(c.id, "icon"), communityImage(c.id, "banner")]).then((urls) => {
        if (!urls[0] && !urls[1]) return;
        const shown = header(urls[0], urls[1]);
        head.replaceWith(shown);
        head = shown;
      });
      const page = el("div", { class: "pad" });
      content.appendChild(page);
      page.appendChild(el("div", { class: "section" }, [
        el("h2", { text: "Channels" }),
        el("div", { class: "list" }, c.channels.length ? c.channels.map((ch) => el("div", { class: "list-item" }, [
          el("span", { class: "grow name", text: "#" + ch.name + (ch.private ? " (private)" : "") }),
          ch.room_id ? small(linkButton("Open", matrixToUrl(ch.room_id))) : null,
        ])) : [el("div", { class: "muted", text: "No channels you can read." })]),
      ]));
      if (c.can_add_channels) {
        const channelName = el("input", { type: "text", placeholder: "channel name" });
        page.appendChild(el("div", { class: "section" }, [
          el("h2", { text: "Add a channel" }),
          el("div", { class: "sub", text: "Makes a room you choose a channel of " + c.name + ". It keeps its name, avatar and members." }),
          el("div", { class: "row" }, [channelName, primaryButton("Choose a room", (e) => {
            const name = channelName.value.trim();
            if (!name) { toast("Give the channel a name first.", false); return; }
            const button = e.target;
            rooms.pick("Make a room a channel", "The room becomes the channel #" + name + " of " + c.name + ": what is said in it is published there. You have to be able to change its settings.").then((room) => {
              if (room) doAction("/widget/api/communities/concord/channel", { community: c.id, name: name, room_id: room.room_id }, button).then(() => render());
            });
          })]),
        ]));
      }
      if (c.can_invite) {
        const who = el("input", { type: "text", placeholder: "npub, name@domain or a Matrix ghost's ID" });
        page.appendChild(el("div", { class: "section" }, [
          el("h2", { text: "Invite someone" }),
          el("div", { class: "sub", text: "A direct invite, sent over Nostr to their Concord app. Someone with an identity here is invited to the space instead." }),
          el("div", { class: "row" }, [who, primaryButton("Invite", (e) => {
            if (!who.value.trim()) return;
            doAction("/widget/api/communities/concord/invite", { community: c.id, who: who.value.trim() }, e.target).then(() => { who.value = ""; });
          })]),
        ]));
      }
      if (c.can_manage_links) {
        const label = el("input", { type: "text", placeholder: "label (optional)" });
        page.appendChild(el("div", { class: "section" }, [
          el("h2", { text: "Invite links" }),
          el("div", { class: "sub", text: "Anyone with a link can join, in Armada, Vector or here." }),
          el("div", { class: "list" }, c.links.length ? c.links.map((l) => el("div", { class: "list-item stack" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: l.label || "(no label)" }),
              el("div", { class: "mono muted", text: l.url }),
            ]),
            el("div", { class: "actions" }, [
              small(plainButton("Copy", () => copyText(l.url))),
              small(dangerButton("Revoke", withConfirm("Retire this link? People who joined with it stay members.", (btn) =>
                doAction("/widget/api/communities/concord/revoke", { community: c.id, number: String(l.number) }, btn).then(() => render())))),
            ]),
          ])) : [el("div", { class: "muted", text: "No links yet." })]),
          el("div", { class: "row" }, [label, primaryButton("Make a link", (e) =>
            doAction("/widget/api/communities/concord/link", { community: c.id, label: label.value.trim() }, e.target).then(() => render()))]),
        ]));
      }
    }
    api("/widget/api/communities").then(draw).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load."));
    });
  }

  // -- Settings -----------------------------------------------------------------

  const RECOVERY_ROWS = [
    { kind: "profile", label: "Profile Room" },
    { kind: "notifications", label: "Notifications Room" },
    { kind: "space", label: "Space" },
  ];

  function renderRoomRecoveryCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Room recovery" }),
      el("div", { class: "sub", text: "Locked out of one of these? Re-invite yourself. Each one's … menu has advanced options for managing it." }),
      list,
    ]));
    function load() {
      api("/widget/api/recovery_rooms").then((data) => {
        list.innerHTML = "";
        RECOVERY_ROWS.forEach((row) => {
          const info = data[row.kind] || { room_id: null, status: "not_created" };
          const meta = el("div", { class: "meta" }, [
            el("div", { class: "name", text: row.label }),
            info.identity ? el("div", { class: "note", text: "For " + info.identity }) : null,
            info.room_id ? el("div", { class: "mono muted", text: info.room_id }) : null,
          ]);
          let actionBtn;
          if (info.status === "open") actionBtn = linkButton("Open", matrixToUrl(info.room_id, null));
          else if (info.status === "not_created") { actionBtn = plainButton("Not Created"); actionBtn.disabled = true; }
          else {
            actionBtn = plainButton("Rejoin", (e) => {
              e.target.disabled = true;
              api("/widget/api/rejoin_room", { method: "POST", body: { kind: row.kind } })
                .then(() => { toast("Invited, check your rooms.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            });
          }
          const own = row.kind === "profile" && info.status === "open" ? ctx.ids.find((i) => i.profile_room === info.room_id) : null;
          const menu = own ? moreMenu(identityItems(own, info.room_id, () => loadContext().then(load)), row.label + " actions")
            : row.kind === "space" && info.room_id ? moreMenu([replaceSpace("/widget/api/replace_space", {}, load)], row.label + " actions")
            : row.kind === "notifications" && info.room_id ? moreMenu([replaceNotifications("/widget/api/replace_notifications", {}, load)], row.label + " actions") : null;
          list.appendChild(el("div", { class: "list-item" }, [meta, small(actionBtn), menu]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  function renderDmFiltersCard(app) {
    const keywords = el("textarea", { rows: "3", placeholder: "one word or phrase per line" });
    const languages = el("input", { type: "text", placeholder: "e.g. en de (empty: any)" });
    const noNameRow = toggleRow("Filter senders whose profile has no name", "", false);
    const noName = noNameRow.input;
    const domains = el("textarea", { rows: "2", placeholder: "one domain per line" });
    const status = el("div", { class: "sub", text: "Loading…" });
    const lines = (node) => node.value.split("\n").map((s) => s.trim()).filter((s) => s.length);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "DM request filters" }),
      el("div", { class: "sub", text: "Messages from accounts you don't follow, that would open a new DM room, are dropped quietly when they match. For all your identities; open conversations are never filtered." }),
      status,
      el("div", { class: "row" }, [field("Keywords", keywords)]),
      el("div", { class: "row" }, [field("Allowed languages", languages)]),
      noNameRow,
      el("div", { class: "row" }, [field("NIP-05 domains", domains)]),
      el("div", { class: "row" }, [primaryButton("Save filters", (e) => {
        doAction("/widget/api/dm_filters", {
          keywords: lines(keywords), domains: lines(domains), require_name: noName.checked,
          languages: languages.value.split(/[\s,]+/).filter((s) => s.length),
        }, e.target);
      })]),
    ]));
    api("/widget/api/dm_filters").then((f) => {
      keywords.value = f.keywords.join("\n");
      languages.value = f.languages.join(" ");
      noName.checked = !!f.require_name;
      domains.value = f.domains.join("\n");
      status.textContent = "Requests filtered so far: " + f.filtered + ".";
    }).catch(() => { status.textContent = "Couldn't load."; });
  }

  function renderSettingsTab(app) {
    if (!ctx.has_profile) { // nothing else in it for someone browsing
      renderShareTargetCard(app);
      if (inMatrixOnly()) renderRepostRoomCard(app);
      renderSourcesCard(app);
      return;
    }
    app.appendChild(pillTabs([
      { label: "General", icon: "settings", active: settingsSubTab === "general", onclick: () => { settingsSubTab = "general"; render(); } },
      { label: "Notifications", icon: "notifications", active: settingsSubTab === "notifications", onclick: () => { settingsSubTab = "notifications"; render(); } },
    ]));
    if (settingsSubTab === "notifications") renderNotificationSettings(app);
    else renderGeneralSettings(app);
  }

  // Settings: where reposts and quotes go when the post buttons act as the
  // user's own account (picked from the sidebar, openAccounts).
  function renderShareTargetCard(app) {
    const current = actingRemote();
    if (!current || !inMatrixOnly()) return;
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Reposts and quotes" }),
      el("div", { class: "sub", text: "Where they go when you post as " + remoteProfile(current).handle + "." }),
      el("div", { class: "row" }, [dropdown([
        { value: "", label: "Ask each time" },
        { value: "network", label: "Nostr only" },
        { value: "matrix", label: "Matrix only" },
        { value: "both", label: "Both" },
      ], shareTarget(), (v) => setShareTarget(v), "Reposts and quotes go to")]),
    ]));
  }

  // Settings, without a bridge: the room the Repost button posts to, the
  // profile room unless another is picked (repostRoomId). With a bridge
  // it's always the Profile Room, whose reposts the bridge sends out.
  function renderRepostRoomCard(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Default Repost Room" }),
      el("div", { class: "sub", text: "Reposts go to your profile room, or to the room you pick here instead." }),
    ]);
    const line = el("div", { class: "muted", text: "Loading\u2026" });
    const buttons = el("div", { class: "row" });
    card.appendChild(line);
    card.appendChild(buttons);
    app.appendChild(card);
    async function fill() {
      await askPostCaps();
      const rooms = await postableRooms(ctx.user).catch(() => []);
      const chosen = repostRoomId() && rooms.find((r) => r.room_id === repostRoomId());
      const profile = ownProfileRoom(rooms, ctx.user);
      line.textContent = chosen ? "Reposting to " + chosen.name + "."
        : profile ? "Reposting to your profile room, " + profile.name + " (the default)."
        : "You have no profile room: pick a room for reposts.";
      buttons.replaceChildren(...[
        plainButton(chosen ? "Change room" : "Choose a room", () => chooseRepostRoom(() => fill())),
        chosen ? plainButton("Reset to default", () => { setRepostRoom(""); toast("Reposts go to your profile room again.", true); fill(); }) : null,
      ].filter(Boolean));
    }
    fill();
  }

  // Settings > Notifications: which of the bot's notifications you get,
  // and whether they mention you. One toggle per preference, as "[set".
  function renderNotificationSettings(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Notifications" }),
      el("div", { class: "sub", text: "What the bot tells you about in your notifications room. The same settings as \"" + (ctx.prefix || "[") + "set\"." }),
      el("div", { class: "muted", text: "Loading…" }),
    ]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/notification_settings", 2, "Couldn't load your notification settings.");
  }

  // Settings > General: preferences that aren't about notifications.
  function renderPreferencesCard(app) {
    const card = el("div", { class: "section" }, [el("h2", { text: "Posting" })]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/general_settings", 1, "Couldn't load your settings.");
  }

  // One toggle per preference, below the card's first ``keep`` nodes.
  function renderToggles(card, path, keep, failed) {
    function clear() { while (card.childNodes.length > keep) card.removeChild(card.lastChild); }
    function load() {
      api(path).then((data) => {
        clear();
        for (const s of data.settings) {
          card.appendChild(toggleRow(s.label, s.description, s.value, (on, input) => {
            input.disabled = true;
            api(path, { method: "POST", body: { key: s.key, value: on } })
              .then(() => toast("Done.", true))
              .catch((err) => { toast(err.message, false); input.checked = !on; })
              .finally(() => { input.disabled = false; });
          }));
        }
      }).catch((e) => {
        clear();
        card.appendChild(el("div", { class: "muted", text: e.message || failed }));
      });
    }
    load();
  }

  function renderGeneralSettings(app) {
    renderShareTargetCard(app);
    if (actingRemote() && inMatrixOnly()) renderRepostRoomCard(app);
    renderSourcesCard(app);
    renderPreferencesCard(app);
    renderRoomRecoveryCard(app);
    renderDmFiltersCard(app);
  }

  // What is about a room, in one the user chooses: everything else is the
  // same wherever the widget is opened.
  const rooms = roomChooser({ api: api });

  // What is about a room runs in it: the bot asks and answers there.
  function roomAction(path, roomId, body, btn, after) {
    if (btn) btn.disabled = true;
    return api(path, { method: "POST", body: Object.assign({ room_id: roomId }, body || {}) })
      .then(() => { toast("Done. The bot's answer is in that room.", true); if (after) after(); })
      .catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }
  function backfill(roomId, btn) {
    return askNumber("Bring in older posts", "Number of posts", "Up to 100.").then((n) => { if (n) roomAction("/widget/api/backfill", roomId, { count: String(n) }, btn); });
  }
  // A space has no timeline for the bot to ask in, so this asks here.
  function replaceSpace(path, body, after) {
    return { label: "Replace space", confirm: { title: "Replace this space?", button: "Replace space", points: [
      "A new space is made, and every room in this one is moved into it, in the same order.",
      "This space is emptied and marked as replaced. The rooms themselves don't change.",
      "You're invited to the new space: accept the invite to see it.",
    ] }, run: (btn) => {
      btn.disabled = true;
      return api(path, { method: "POST", body: body })
        .then(() => { toast("Done. Accept the invite to the new space.", true); if (after) after(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } };
  }
  function replaceNotifications(path, body, after) {
    return { label: "Replace room", danger: true, confirm: { title: "Replace your notifications room?", button: "Replace room", danger: true, points: [
      "A new notifications room is made, and the bot's notifications go there from then on.",
      "This one is closed off (tombstoned), told where the new one is, and taken out of your space. Its history stays.",
      "You're invited to the new room: accept the invite to see it.",
    ] }, run: (btn) => {
      btn.disabled = true;
      return api(path, { method: "POST", body: body })
        .then(() => { toast("Done. Accept the invite to the new room.", true); if (after) after(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } };
  }
  // Renaming, unlinking or deleting one of the user's own identities, from
  // its Profile Room.
  const ASKS_IN_ROOM = "The bot then asks you to confirm in the room. Nothing happens until you do.";
  function identityItems(id, roomId, after) {
    const number = { id: String(id.number) };
    const handle = id.handle || id.name;
    return [
      { label: "Rename identity…", run: (btn) => askText("Rename " + handle, "New name, without spaces")
        .then((name) => name && confirmDialog({ title: "Rename " + handle + " to " + name + "@" + ctx.domain + "?", button: "Rename", points: [
          "The identity keeps its key, so its followers, posts and Profile Room all stay.",
          "The old handle keeps working for a while, and after that stays reserved for you.",
          "An identity can only be renamed once a week or so.",
          ASKS_IN_ROOM,
        ] }).then((yes) => { if (yes) roomAction("/widget/api/rename", roomId, { id: String(id.number), new_name: name }, btn, after); })) },
      { label: "Unlink room", danger: true, confirm: { title: "Unlink " + handle + " from its Profile Room?", button: "Unlink", danger: true, points: [
        "The room and its history stay, but nothing said there is published any more. Posts already published stay on Nostr.",
        "The identity keeps its key, handle, followers and Nostr profile.",
        "It has no Profile Room until you give it one again. None is made for it automatically.",
        ASKS_IN_ROOM,
      ] }, run: (btn) => roomAction("/widget/api/unlink", roomId, number, btn, after) },
      { label: "Delete identity", danger: true, confirm: { title: "Delete " + handle + "?", button: "Delete identity", danger: true, text: "This can't be undone. Nostr keys can't be revoked, so this does everything the protocol allows.", points: [
        "Every relay the bridge knows is asked to delete everything the identity ever posted. Relays that don't support that may keep copies, and people who saved posts still have them.",
        "A last profile marked deleted and an empty follow list are published, so apps show the account as gone.",
        "The bridge destroys its copy of the key. A key you brought yourself (or a remote signer's) still exists wherever you keep it.",
        "The handle stops answering and is never given to anyone else. Its followers, follows, blocks and DM rooms are forgotten.",
        "The Profile Room stays, with its history, but nothing said there is published any more.",
        "The bot lists all of this in the room and asks you to confirm there within 10 minutes. Nothing happens until you do.",
      ] }, run: (btn) => roomAction("/widget/api/delete_profile", roomId, number, btn, after) },
    ];
  }

  // -- Admin ------------------------------------------------------------------------

  function renderAdminTab(app) {
    const tab = (id, label, iconName) => ({ label: label, icon: iconName, active: adminSubTab === id, onclick: () => { adminSubTab = id; render(); } });
    app.appendChild(pillTabs([
      tab("access", "Access", "key"), tab("identities", "Identities", "user-profile"), tab("rooms", "Rooms", "room"), tab("settings", "Settings", "settings"),
    ]));
    if (adminSubTab === "identities") renderAdminIdentitiesSubTab(app);
    else if (adminSubTab === "rooms") renderAdminRoomsSubTab(app);
    else if (adminSubTab === "settings") renderAdminSettingsSubTab(app);
    else renderAdminAccessSubTab(app);
  }

  function renderAdminAccessSubTab(app) {
    const RULE_TYPES = ["mxid", "homeserver", "room"];
    const typeSelect = dropdown(RULE_TYPES, "mxid", () => syncTierVisibility(), "Rule type");
    const tierSelect = dropdown(["shadow", "full", "matrix-only"], "shadow", null, "Tier");
    const valueInput = el("input", { type: "text", placeholder: "@user:example.org, example.org, !room:example.org, or #alias:example.org" });
    // Filled in once the grants load, and only when the bridge has more than one domain.
    const domainSlot = el("span", {});
    let domainSelect = null;
    function syncTierVisibility() {
      tierSelect.classList.toggle("hidden", typeSelect.value === "room");
      domainSlot.classList.toggle("hidden", typeSelect.value === "room");
    }
    syncTierVisibility();
    const statusLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function loadGrants() {
      api("/widget/api/admin/grants").then((data) => {
        statusLine.textContent = "Third-party access is currently " + (data.third_party_access ? "ON" : "OFF") + ".";
        if (!domainSelect && (data.domains || []).length > 1) {
          domainSelect = dropdown([{ value: "", label: "Domain: keep" }].concat(
            data.domains.map((d) => ({ value: d, label: d }))), "", null, "Domain");
          domainSlot.appendChild(domainSelect);
        }
        list.innerHTML = "";
        if (!data.grants.length) { list.appendChild(el("div", { class: "muted", text: "No grants yet." })); return; }
        data.grants.forEach((g) => {
          const banned = g.tier === "banned";
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: g.rule_type + ": " + g.value }),
              el("div", { class: "note", text: "tier: " + g.tier + (g.domain ? " · on " + g.domain : "") + " · granted by " + g.granted_by }),
            ]),
            // Revoke (Unban on a ban) deletes the row outright; Disallow below is what bans.
            small((banned ? plainButton : dangerButton)(banned ? "Unban" : "Revoke",
              (e) => doAction("/widget/api/admin/revoke", { rule_type: g.rule_type, value: g.value }, e.currentTarget).then(loadGrants))),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Third-party access" }),
      el("div", { class: "sub", text: "Let a user, a homeserver, or a single already-bridged room's replies and reactions use this bridge. Mxid and homeserver grants are shadow (an identity made for them, mirroring their Matrix name and avatar), full (their own profiles) or matrix-only (they can join the bridge's rooms, but get no identity and nothing they do is bridged); a room is always shadow. A homeserver grant asks for a confirm reply in the room." }),
      statusLine,
      el("div", { class: "row" }, [typeSelect, tierSelect, domainSlot]),
      el("div", { class: "row" }, [
        valueInput,
        primaryButton("Grant", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim() };
          if (typeSelect.value !== "room") body.tier = tierSelect.value;
          if (typeSelect.value !== "room" && domainSelect && domainSelect.value) body.domain = domainSelect.value;
          doAction("/widget/api/admin/allow", body, e.target).then(() => { valueInput.value = ""; loadGrants(); });
        }),
        dangerButton("Disallow", (e) => {
          if (!valueInput.value.trim()) return;
          doAction("/widget/api/admin/disallow", { rule_type: typeSelect.value, value: valueInput.value.trim() }, e.target)
            .then(() => { valueInput.value = ""; loadGrants(); });
        }),
      ]),
      list,
    ]));
    loadGrants();

    const banKind = dropdown([{ value: "pubkey", label: "account" }, { value: "ip", label: "IP" }], "pubkey", null, "What to ban");
    const banKey = el("input", { type: "text", placeholder: "npub, hex key or IP address" });
    const banDuration = dropdown(["1h", "6h", "1d", "7d", "30d", "forever"], "7d", null, "How long");
    const banReason = el("input", { type: "text", placeholder: "reason (optional)" });
    const banList = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);
    function loadBans() {
      api("/widget/api/admin/bans").then((data) => {
        banList.innerHTML = "";
        if (!data.bans.length) { banList.appendChild(el("div", { class: "muted", text: "No bans." })); return; }
        data.bans.forEach((b) => {
          banList.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: (b.kind === "pubkey" ? (b.npub || b.key) : b.kind + " " + b.key) }),
              el("div", { class: "note", text: "until " + (b.until || "forever") + " · " + b.reason }),
            ]),
            (b.kind === "pubkey" || b.kind === "ip")
              ? small(plainButton("Unban", (e) => doAction("/widget/api/admin/unban", { kind: b.kind, key: b.key }, e.currentTarget).then(loadBans)))
              : null,
          ]));
        });
      }).catch(() => { banList.innerHTML = ""; banList.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Relay bans" }),
      el("div", { class: "sub", text: "Accounts and IPs the bridge's relay refuses, set by hand or automatically by the spam guard." }),
      el("div", { class: "row" }, [banKind, banDuration]),
      el("div", { class: "row" }, [banKey]),
      el("div", { class: "row" }, [banReason, dangerButton("Ban", (e) => {
        if (!banKey.value.trim()) return;
        doAction("/widget/api/admin/ban", { kind: banKind.value, key: banKey.value.trim(), duration: banDuration.value, reason: banReason.value.trim() }, e.target)
          .then(() => { banKey.value = ""; banReason.value = ""; loadBans(); });
      })]),
      banList,
    ]));
    loadBans();
  }

  function renderAdminIdentitiesSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by name, owner, npub…" });
    const kindSelect = dropdown(["all", "profile", "shadow"].map((k) => ({ value: k, label: k === "all" ? "All kinds" : k })), "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.handle + " " + it.npub + " " + it.owner_matrix_id + " " + (it.room_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " identities.";
      if (!filtered.length) { list.appendChild(el("div", { class: "muted", text: "No matching identities." })); return; }
      filtered.forEach((it) => {
        const badges = [badge(it.kind, true)];
        if (it.tier) badges.push(badge(it.tier, it.tier !== "shadow"));
        if (it.key_origin === "bunker") badges.push(badge("remote signer"));
        if (it.is_third_party) badges.push(badge("third-party"));
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, badges.concat([el("span", { text: it.handle })])),
            el("div", { class: "note", text: "owner: " + it.owner_matrix_id + (it.room_id ? " · room: " + it.room_id : " · no Profile Room") }),
            el("div", { class: "mono muted", text: it.npub }),
          ]),
        ]));
      });
    }
    filterInput.addEventListener("input", renderList);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Identities" }),
      el("div", { class: "sub", text: "Every Nostr identity this bridge holds: profiles, and shadow identities made automatically." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));
    api("/widget/api/admin/identities").then((data) => { allItems = data.identities; renderList(); })
      .catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // An admin's actions on one of the bridge's rooms. Those the bot asks
  // about in the room need them in it: "Invite me" gets them there.
  function adminRoomMenu(it) {
    const id = it.room_id;
    let items = [];
    const own = it.kind === "Profile" ? ctx.ids.find((i) => i.profile_room === id) : null;
    if (own) items = identityItems(own, id, loadContext);
    else if (it.kind === "Remote User") items = [{ label: "Bring in older posts…", run: (btn) => backfill(id, btn) }];
    else if (it.kind === "Space" && it.owner_matrix_id) items = [replaceSpace("/widget/api/admin/replace_space", { user: it.owner_matrix_id })];
    else if (it.kind === "Notifications" && it.owner_matrix_id) items = [replaceNotifications("/widget/api/admin/replace_notifications", { user: it.owner_matrix_id })];
    return moreMenu([{ label: "Invite me", run: (btn) => {
      btn.disabled = true;
      api("/widget/api/admin/room_invite", { method: "POST", body: { room: id } })
        .then(() => toast("Invited, check your invites.", true))
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } }].concat(items), "Room actions");
  }

  function renderAdminRoomsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by room id, maps to, owner…" });
    const kindSelect = dropdown([{ value: "all", label: "All kinds" }], "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.room_id + " " + it.kind + " " + it.maps_to + " " + (it.owner_matrix_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " rooms.";
      if (!filtered.length) { list.appendChild(el("div", { class: "muted", text: "No matching rooms." })); return; }
      filtered.forEach((it) => {
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [badge(it.kind, true), el("span", { text: it.room_id })]),
            el("div", { class: "note", text: "maps to: " + it.maps_to + " · owner: " + (it.owner_matrix_id || "shared, no single owner") }),
          ]),
          adminRoomMenu(it),
        ]));
      });
    }
    filterInput.addEventListener("input", renderList);

    const backstageBody = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Backstage space" }),
      el("div", { class: "sub", text: "A single shared space every ghost joins once, so the rooms ghosts are added to (Remote User Rooms, groups, community channels, ...) can let them join by themselves instead of being invited every time." }),
      backstageBody,
    ]));
    api("/widget/api/admin/backstage_space").then((data) => {
      backstageBody.innerHTML = "";
      if (!data.enabled) {
        backstageBody.appendChild(el("div", { class: "muted", text: "Disabled (bridge.backstage_space_enabled is off)." + (data.room_id ? " Room ID from before it was disabled: " + data.room_id : "") }));
        return;
      }
      backstageBody.appendChild(el("div", { class: "row" }, [
        el("span", { class: "mono grow", text: data.room_id || "(not created yet)" }),
        plainButton("Receive Invite",
          withConfirm("Receive an invite to the backstage space?", (btn) => {
            return api("/widget/api/admin/backstage_space/invite", { method: "POST", body: {} })
              .then(() => toast("Invited, check your invites.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; });
          })),
      ]));
    }).catch(() => { backstageBody.innerHTML = ""; backstageBody.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Mapped rooms" }),
      el("div", { class: "sub", text: "Every Matrix room this bridge keeps for something on Nostr." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));
    api("/widget/api/admin/rooms").then((data) => {
      allItems = data.rooms;
      const kinds = Array.from(new Set(allItems.map((it) => it.kind))).sort();
      kindSelect.setOptions([{ value: "all", label: "All kinds" }].concat(kinds));
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderAdminSettingsSubTab(app) {
    // Every setting is listed, editable or not, so this page also documents
    // them. A secret's value never reaches the page.
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by key, label, description…" });
    const sectionSelect = dropdown([{ value: "all", label: "All sections" }], "all", () => renderList(), "Section");
    const countLine = el("div", { class: "sub", text: "" });
    const banner = el("div", { class: "source-notice hidden" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function valueControl(item) {
      if (item.sensitive) {
        return el("div", { class: "row note" }, [icon("lock"), el("span", { text: "Set in config.yaml, not shown here." })]);
      }
      if (item.type === "bool") return toggleRow("", "", item.value, null, !item.editable);
      if (item.type === "enum") {
        const choice = dropdown(item.enum_choices || [], item.value, null, item.label);
        choice.disabled = !item.editable;
        return choice;
      }
      if (item.type === "list_str") {
        return el("textarea", { rows: "3", disabled: item.editable ? null : "disabled", text: (item.value || []).join("\n") });
      }
      const inputType = (item.type === "int" || item.type === "float") ? "number" : "text";
      return el("input", Object.assign(
        { type: inputType, value: item.value === null || item.value === undefined ? "" : String(item.value) },
        item.type === "float" ? { step: "any" } : {},
        item.editable ? {} : { disabled: "disabled" },
      ));
    }

    function coerceValue(item, control) {
      if (item.type === "bool") return control.input.checked;
      if (item.type === "int") {
        const n = parseInt(control.value, 10);
        if (Number.isNaN(n)) throw new Error("Enter a whole number.");
        return n;
      }
      if (item.type === "float") {
        const n = parseFloat(control.value);
        if (Number.isNaN(n)) throw new Error("Enter a number.");
        return n;
      }
      if (item.type === "list_str") {
        return control.value.split("\n").map((s) => s.trim()).filter((s) => s.length);
      }
      return control.value;
    }

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const section = sectionSelect.value;
      const filtered = allItems.filter((it) => {
        if (section !== "all" && it.section !== section) return false;
        if (!q) return true;
        return (it.key + " " + it.label + " " + it.description).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " settings.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching settings." }));
        return;
      }
      filtered.forEach((it) => {
        const control = valueControl(it);
        const badges = [badge(it.section, true), badge(
          it.sensitive ? "secret" : !it.editable ? "config.yaml only" : it.source === "database" ? "database override" : "config.yaml")];

        const actions = [];
        if (it.editable) {
          actions.push(small(primaryButton("Save", (e) => {
            let value;
            try { value = coerceValue(it, control); } catch (err) { toast(err.message, false); return; }
            doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key), { value: value }, e.currentTarget).then(loadSettings);
          })));
          if (it.source === "database") {
            actions.push(small(plainButton("Reset to config.yaml value", (e) =>
              doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key) + "/reset", {}, e.currentTarget).then(loadSettings))));
          }
        }

        list.appendChild(el("div", { class: "list-item stack" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [el("span", { text: it.label })].concat(badges)),
            el("div", { class: "mono muted", text: it.key }),
            el("div", { class: "note", text: it.description }),
            el("div", { class: "value" }, [control]),
          ]),
          el("div", { class: "actions" }, actions),
        ]));
      });
    }

    function loadSettings() {
      api("/widget/api/admin/settings").then((data) => {
        allItems = data.settings;
        banner.classList.toggle("hidden", !!data.overrides_enabled);
        banner.textContent = data.overrides_enabled ? "" :
          "Changing settings here is turned off for this bridge (bridge.allow_db_setting_overrides: false), so every setting below is config.yaml only.";
        const sections = Array.from(new Set(allItems.map((it) => it.section))).sort();
        sectionSelect.setOptions([{ value: "all", label: "All sections" }].concat(sections));
        renderList();
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Settings" }),
      el("div", { class: "sub", text: "Every bridge setting, documented here whether or not it can be changed from this page. Changes apply straight away." }),
      banner,
      el("div", { class: "row" }, [filterInput, sectionSelect]),
      countLine,
      list,
    ]));

    loadSettings();
  }

  async function loadContext() {
    const first = !ctx;
    ctx = bridge.absent ? localContext() : await api("/widget/api/context");
    contextKnown();
    rememberHints();
    // Home is drawn already: leave its feed and search box alone.
    if (first && homeState && currentTab === "home" && !(profileView || threadView || createIdentityView || communityView)) { renderSidebar(); refreshHomeMenu(); }
    else render();
  }

  // -- the client's Back (shared: ui.js steps) ------------------------------------

  function stepNow() {
    return {
      tab: currentTab,
      sub: currentTab === "settings" ? settingsSubTab : currentTab === "admin" ? adminSubTab : undefined,
      feed: currentTab === "home" && homeState ? homeState.source : null,
      view: createIdentityView ? { name: "new-identity", data: createIdentityView } : profileView ? { name: "account", data: profileView } : threadView ? { name: "thread", data: threadView } : communityView ? { name: "community", data: communityView } : null,
    };
  }
  function showStep(step) {
    const open = (name) => (step.view && step.view.name === name ? step.view.data : null);
    currentTab = step.tab;
    if (step.tab === "settings") settingsSubTab = step.sub || "general";
    if (step.tab === "admin") adminSubTab = step.sub || "access";
    createIdentityView = open("new-identity");
    profileView = open("account");
    threadView = open("thread");
    communityView = open("community");
    mobileMenuOpen = false;
    if (step.tab === "home" && step.live) homeState = step.live;
    else if (step.tab === "home" && step.feed && !(homeState && homeState.source === step.feed)) homeState = newHomeState(step.feed);
    if (step.tab === "home" && step.feed) saveBrowseChoice(step.feed);
    render();
  }

  // Bumped on every start() and on Cancel, so a late answer to an
  // abandoned attempt never replaces a newer one.
  let startGeneration = 0;
  let connectError = "";
  let connecting = null;

  function failConnecting(message) {
    startGeneration++;
    connectError = message;
    if (signIn) signIn.fail(new Error(message));
    render();
  }

  function renderConnectError(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Couldn't connect" }),
      el("div", { class: "sub", text: connectError }),
      el("div", { class: "row" }, [primaryButton("Retry", () => start()), connectOptions()]),
    ]));
  }

  // "Connecting…", in place of whatever needs the sign-in.
  function connectingNode() {
    if (!connecting) {
      const cancelBtn = plainButton("Cancel", () => failConnecting("Cancelled."));
      cancelBtn.classList.add("hidden");
      connecting = el("div", { class: "spinner" }, [el("div", { text: "Connecting…" }), cancelBtn]);
      setTimeout(() => { cancelBtn.classList.remove("hidden"); }, 3000);
    }
    return connecting;
  }

  async function start() {
    const myGeneration = ++startGeneration;
    sessionId = null;
    homeState = null;
    steps.forgetFeeds();
    connecting = null;
    connectError = "";
    bridge.restart = start; // the Sign In button starts again
    await findBridge(params);
    if (myGeneration !== startGeneration) return;
    if (!bridge.absent && window.parent === window) {
      failConnecting("Open this from its room in your Matrix client: it signs in through the client, so it can't work in a window of its own.");
      return;
    }
    signIn = {};
    signIn.done = new Promise((resolve, reject) => { signIn.ok = resolve; signIn.fail = reject; });
    signIn.done.catch(() => {});
    render();
    try {
      if (!bridge.absent) {
        const creds = await getOpenIdToken();
        if (myGeneration !== startGeneration) return; // cancelled, or superseded by a newer attempt
        let session = null, refused = null;
        try {
          session = await api("/widget/api/session", {
            method: "POST",
            body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
          });
        } catch (e) { refused = e; }
        if (myGeneration !== startGeneration) return;
        // Not one of this bridge's users: their own homeserver's bridge,
        // if it has one, so its posts and rooms are theirs.
        if (refused || session.outsider) {
          const home = await signInAtHome(creds);
          if (myGeneration !== startGeneration) return;
          if (home) { session = home; refused = null; }
        }
        if (refused) throw refused;
        if (!tooOld(session) && acceptSession(session)) { sessionId = session.session_id; outsider = !!session.outsider; readOnly = !!session.read_only; }
      }
      if (bridge.absent) outsider = true;
      signIn.ok();
      syncPrefs(bridge.absent ? null : api, relaysSynced);
      if (refreshHome) refreshHome();
      await loadContext();
    } catch (e) {
      if (myGeneration !== startGeneration) return;
      failConnecting(e.message);
    }
  }

  // Checking in, so the session lasts while the widget is open.
  setInterval(() => { if (sessionId) api("/widget/api/ping").catch(() => {}); }, 5 * 60 * 1000);

  let collapsedBefore = false;
  try { collapsedBefore = localStorage.getItem("nostr-bridge-sidebar-collapsed") === "1"; } catch (e) {}
  initSidebar("nostr-bridge-sidebar-width", collapsedBefore);
  initFloatingButtons(() => { mobileMenuOpen = true; render(); });

  steps.begin({ now: stepNow, live: () => (currentTab === "home" ? homeState : null), show: showStep });
  start();
})();
</script>
</body>
</html>
""").replace("/*DIRECT_JS*/", (Path(__file__).parent / "widget_direct.js").read_text(encoding="utf-8"))
    .replace("/*SIGNER_JS*/", "\n".join((Path(__file__).parent / name).read_text(encoding="utf-8") for name in ("widget_signer.js", "widget_qr.js")))
    .replace("/*DEFAULT_SOURCES*/null", json.dumps(DEFAULT_SOURCES)),
            nav=[("public", "Home"), ("group", "Communities"), ("user-profile-solid", "Profile"), ("settings", "Settings")])
