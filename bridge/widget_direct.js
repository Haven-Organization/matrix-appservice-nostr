  // -- reading Nostr from the page itself ------------------------------------------
  //
  // Feeds, threads, accounts and search, asked of relays straight from here
  // instead of by the bridge, as the same objects bridge.widget_browse
  // answers with (cards, content_html and the rest there are the originals:
  // keep the two alike). Every event's signature is checked, and only
  // relays the user allowed are ever connected to: ask() gives those.

  // Nothing came of asking; the bridge may do better.
  class DirectFailure extends Error {}

  const direct = (function () {
    const FEED_KINDS = [1, 6], PAGE = 30, MAX_RELAYS = 10, MAX_AUTHORS = 500, MAX_ANCESTORS = 10, FEED_ROUNDS = 4;
    const TIMEOUT = 8000, COUNT_TIMEOUT = 4000, PATIENCE = 1000, IDLE = 60000, PROFILE_MS = 600000;
    const MAX_EVENTS = 2000; // per relay and question
    const HEX64 = /^[0-9a-f]{64}$/, HEX128 = /^[0-9a-f]{128}$/;

    function isObject(v) { return !!v && typeof v === "object" && !Array.isArray(v); }
    function list(v) { return Array.isArray(v) ? v : []; }
    function escapeHtml(text) {
      return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
    }
    function hex(bytes) { return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join(""); }
    function unhex(text) { return Uint8Array.from(text.match(/../g) || [], (b) => parseInt(b, 16)); }
    function https(url) { return typeof url === "string" && url.startsWith("https://") ? url : null; }

    // -- signatures (BIP-340, checking only) --

    const P = 2n ** 256n - 2n ** 32n - 977n, N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
    const G = [0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798n, 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8n, 1n];
    const NOWHERE = [0n, 1n, 0n];
    function mod(a, m) { const r = a % m; return r < 0n ? r + m : r; }
    function power(base, exponent) {
      let out = 1n;
      for (base = mod(base, P); exponent > 0n; exponent >>= 1n) {
        if (exponent & 1n) out = out * base % P;
        base = base * base % P;
      }
      return out;
    }
    function double(p) {
      const [x, y, z] = p;
      if (!z) return NOWHERE;
      const a = x * x % P, b = y * y % P, c = b * b % P;
      const d = 2n * ((x + b) * (x + b) - a - c) % P, e = 3n * a;
      const x3 = mod(e * e - 2n * d, P);
      return [x3, mod(e * (d - x3) - 8n * c, P), 2n * y * z % P];
    }
    function add(p, q) {
      if (!p[2]) return q;
      if (!q[2]) return p;
      const zp = p[2] * p[2] % P, zq = q[2] * q[2] % P;
      const u1 = p[0] * zq % P, u2 = q[0] * zp % P, s1 = p[1] * q[2] % P * zq % P, s2 = q[1] * p[2] % P * zp % P;
      if (u1 === u2) return s1 === s2 ? double(p) : NOWHERE;
      const h = mod(u2 - u1, P), r = mod(s2 - s1, P), hh = h * h % P, hhh = h * hh % P, v = u1 * hh % P;
      const x3 = mod(r * r - hhh - 2n * v, P);
      return [x3, mod(r * (v - x3) - s1 * hhh, P), p[2] * q[2] % P * h % P];
    }
    function multiples(p) {
      const out = [NOWHERE, p];
      for (let i = 2; i < 16; i++) out.push(add(out[i - 1], p));
      return out;
    }
    const OF_G = multiples(G);
    // a*G + b*Q
    function combine(a, b, q) {
      const ofQ = multiples(q);
      const as = a.toString(16).padStart(64, "0"), bs = b.toString(16).padStart(64, "0");
      let out = NOWHERE;
      for (let i = 0; i < 64; i++) {
        if (out[2]) out = double(double(double(double(out))));
        out = add(out, OF_G[parseInt(as[i], 16)]);
        out = add(out, ofQ[parseInt(bs[i], 16)]);
      }
      return out;
    }
    async function sha256(bytes) { return new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)); }
    let challengeTag = null;
    async function signatureOk(id, pubkey, sig) {
      const px = BigInt("0x" + pubkey), r = BigInt("0x" + sig.slice(0, 64)), s = BigInt("0x" + sig.slice(64));
      if (px >= P || r >= P || s >= N) return false;
      const square = (px * px % P * px + 7n) % P;
      let py = power(square, (P + 1n) / 4n);
      if (py * py % P !== square) return false;
      if (py & 1n) py = P - py;
      if (!challengeTag) { const t = await sha256(new TextEncoder().encode("BIP0340/challenge")); challengeTag = hex(t) + hex(t); }
      const e = BigInt("0x" + hex(await sha256(unhex(challengeTag + sig.slice(0, 64) + pubkey + id)))) % N;
      const [x, y, z] = combine(s, e ? N - e : 0n, [px, py, 1n]);
      if (!z) return false;
      const zz = z * z % P;
      if (x !== r * zz % P) return false; // no inverse needed for x
      return !(y * power(zz * z, P - 2n) % P & 1n);
    }

    // NIP-01's own escapes, and every other character as it is.
    const ESCAPES = { "\n": "\\n", '"': '\\"', "\\": "\\\\", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f" };
    function quoted(text) { return '"' + text.replace(/[\n"\\\r\t\b\f]/g, (c) => ESCAPES[c]) + '"'; }
    function serialize(e) {
      const tags = "[" + e.tags.map((t) => "[" + t.map(quoted).join(",") + "]").join(",") + "]";
      return "[0," + quoted(e.pubkey) + "," + e.created_at + "," + e.kind + "," + tags + "," + quoted(e.content) + "]";
    }
    function shapely(e) {
      return isObject(e) && typeof e.id === "string" && HEX64.test(e.id) && typeof e.pubkey === "string" && HEX64.test(e.pubkey)
        && typeof e.sig === "string" && HEX128.test(e.sig) && Number.isSafeInteger(e.created_at) && e.created_at >= 0
        && Number.isInteger(e.kind) && e.kind >= 0 && e.kind <= 65535 && typeof e.content === "string"
        && Array.isArray(e.tags) && e.tags.every((t) => Array.isArray(t) && t.every((i) => typeof i === "string"));
    }
    const checked = new Map(); // id + sig -> whether it's good
    let rested = 0;
    async function genuine(e) {
      if (!shapely(e)) return false;
      const key = e.id + e.sig;
      // The same id with other content isn't the event that was checked.
      if (hex(await sha256(new TextEncoder().encode(serialize(e)))) !== e.id) return false;
      if (checked.has(key)) return checked.get(key);
      if (performance.now() - rested > 12) { await new Promise((resolve) => setTimeout(resolve)); rested = performance.now(); }
      const ok = await signatureOk(e.id, e.pubkey, e.sig);
      checked.set(key, ok);
      if (checked.size > 5000) checked.delete(checked.keys().next().value);
      return ok;
    }
    async function verified(events) {
      const out = new Map();
      for (const e of events) if (isObject(e) && !out.has(e.id) && await genuine(e)) out.set(e.id, e);
      return [...out.values()];
    }

    // -- NIP-19 --

    const CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l", GENERATOR = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
    function polymod(values) {
      let check = 1;
      for (const v of values) {
        const top = check >>> 25;
        check = ((check & 0x1ffffff) << 5) ^ v;
        for (let i = 0; i < 5; i++) if ((top >>> i) & 1) check ^= GENERATOR[i];
      }
      return check >>> 0;
    }
    function expand(hrp) { const codes = Array.from(hrp, (c) => c.charCodeAt(0)); return codes.map((c) => c >> 5).concat([0], codes.map((c) => c & 31)); }
    function regroup(data, from, to, pad) {
      let acc = 0, bits = 0;
      const out = [], max = (1 << to) - 1;
      for (const v of data) {
        acc = ((acc << from) | v) & 0xffff;
        bits += from;
        while (bits >= to) { bits -= to; out.push((acc >> bits) & max); }
      }
      if (pad) { if (bits) out.push((acc << (to - bits)) & max); }
      else if (bits >= from || ((acc << (to - bits)) & max)) throw new Error("Invalid padding");
      return out;
    }
    function bech32(hrp, bytes) {
      const values = regroup(bytes, 8, 5, true);
      const check = polymod(expand(hrp).concat(values, [0, 0, 0, 0, 0, 0])) ^ 1;
      return hrp + "1" + values.concat([0, 1, 2, 3, 4, 5].map((i) => (check >>> (5 * (5 - i))) & 31)).map((v) => CHARSET[v]).join("");
    }
    function unbech32(text) {
      if (text.length > 5000) throw new Error("Too long");
      if (text.toLowerCase() !== text && text.toUpperCase() !== text) throw new Error("Mixed case");
      text = text.toLowerCase();
      const at = text.lastIndexOf("1");
      if (at < 1 || at + 7 > text.length) throw new Error("Not a bech32 string");
      const hrp = text.slice(0, at), values = Array.from(text.slice(at + 1), (c) => CHARSET.indexOf(c));
      if (values.includes(-1)) throw new Error("Invalid character");
      if (polymod(expand(hrp).concat(values)) !== 1) throw new Error("Bad checksum");
      return [hrp, Uint8Array.from(regroup(values.slice(0, -6), 5, 8, false))];
    }
    function npubOf(pubkey) { return bech32("npub", unhex(pubkey)); }
    function neventOf(event, relays) {
      const bytes = [0, 32, ...unhex(event.id)];
      relays.forEach((r) => { const raw = new TextEncoder().encode(r); bytes.push(1, raw.length, ...raw); });
      bytes.push(2, 32, ...unhex(event.pubkey), 3, 4, 0, 0, event.kind >> 8, event.kind & 255);
      return bech32("nevent", bytes);
    }
    // {type, pubkey | id | address fields, relays}; throws if it's none.
    function decode(text) {
      const [hrp, data] = unbech32(text.trim());
      if (hrp === "npub" || hrp === "note") {
        if (data.length !== 32) throw new Error("Expected 32 bytes");
        return hrp === "npub" ? { type: "account", pubkey: hex(data), relays: [] } : { type: "event", id: hex(data), relays: [], author: null };
      }
      const tlv = [[], [], [], []];
      for (let i = 0; i < data.length;) {
        const value = data.slice(i + 2, i + 2 + data[i + 1]);
        if (i + 2 > data.length || value.length !== data[i + 1]) throw new Error("Truncated TLV");
        if (data[i] < 4) tlv[data[i]].push(value);
        i += 2 + value.length;
      }
      const one32 = (values) => { if (!values.length || values[0].length !== 32) throw new Error("Missing or invalid value"); return hex(values[0]); };
      const text8 = (value) => new TextDecoder("utf-8", { ignoreBOM: true }).decode(value);
      const relays = tlv[1].map(text8);
      const kind = () => {
        if (!tlv[3].length) return null;
        if (tlv[3][0].length !== 4) throw new Error("Invalid kind");
        return new DataView(tlv[3][0].buffer).getUint32(0);
      };
      if (hrp === "nprofile") return { type: "account", pubkey: one32(tlv[0]), relays: relays };
      if (hrp === "nevent") {
        const author = tlv[2].length && tlv[2][0].length === 32 ? hex(tlv[2][0]) : null;
        return { type: "event", id: one32(tlv[0]), relays: relays, author: author, kind: kind() };
      }
      if (hrp === "naddr") {
        if (!tlv[0].length || kind() === null) throw new Error("Missing value");
        return { type: "address", identifier: text8(tlv[0][0]), pubkey: one32(tlv[2]), kind: kind(), relays: relays };
      }
      throw new Error("Unsupported NIP-19 type");
    }

    // -- relays --

    function normal(url) {
      try {
        const u = new URL(url.trim());
        // Others can't be reached from a page served over HTTPS.
        if (u.protocol !== "wss:" || u.username || u.password) return null;
        return "wss://" + u.host + (u.pathname === "/" ? "" : u.pathname) + u.search;
      } catch (e) { return null; }
    }
    function relaysOf() {
      const out = new Set();
      for (const group of arguments) list(group).forEach((url) => { const r = typeof url === "string" ? normal(url) : null; if (r) out.add(r); });
      return [...out];
    }

    const connections = new Map(); // relay -> {socket, open, questions}
    let asked = 0;
    function connect(relay) {
      const existing = connections.get(relay);
      if (existing) return existing;
      const c = { questions: new Map(), sent: new Map(), idle: null, socket: new WebSocket(relay) };
      connections.set(relay, c);
      c.open = new Promise((resolve, reject) => {
        c.socket.onopen = resolve;
        c.closed = () => {
          if (connections.get(relay) === c) connections.delete(relay);
          clearTimeout(c.idle);
          reject(new Error("closed"));
          [...c.questions.values()].forEach((q) => q.end(false));
          [...c.sent.values()].forEach((answer) => answer(false, "closed"));
        };
        c.socket.onerror = c.closed;
        c.socket.onclose = c.closed;
      });
      c.open.catch(() => {});
      c.socket.onmessage = (message) => {
        if (typeof message.data !== "string" || message.data.length > 1000000) return;
        let data;
        try { data = JSON.parse(message.data); } catch (e) { return; }
        // A relay's answer to an event sent to it (publish).
        if (Array.isArray(data) && data[0] === "OK" && c.sent.has(data[1])) { c.sent.get(data[1])(data[2] === true, typeof data[3] === "string" ? data[3] : ""); return; }
        const q = Array.isArray(data) ? c.questions.get(data[1]) : null;
        if (!q) return;
        if (data[0] === "EVENT") { q.got(data[2]); }
        else if (data[0] === "EOSE") { if (!q.lasting) q.end(true); }
        else if (data[0] === "CLOSED") q.end(false);
      };
      return c;
    }
    function send(c, message) { try { c.socket.send(JSON.stringify(message)); } catch (e) { /* it is closing */ } }
    function matches(e, f) {
      return isObject(e) && (!f.ids || f.ids.includes(e.id)) && (!f.kinds || f.kinds.includes(e.kind)) && (!f.authors || f.authors.includes(e.pubkey))
        && (!f.until || e.created_at <= f.until)
        && (!f.since || e.created_at >= f.since)
        && ["e", "d", "p"].every((name) => !f["#" + name] || list(e.tags).some((t) => Array.isArray(t) && t[0] === name && f["#" + name].includes(t[1])));
    }
    // What one relay has: {events, answered}. stop(end) is given a way to
    // end it early.
    function askOne(relay, filters, timeout, stop) {
      return new Promise((resolve) => {
        let c;
        try { c = connect(relay); } catch (e) { resolve({ events: [], answered: false }); return; }
        const id = "w" + (++asked), events = [];
        let over = false;
        function end(answered) {
          if (over) return;
          over = true;
          clearTimeout(timer);
          c.questions.delete(id);
          if (c.socket.readyState === 1) send(c, ["CLOSE", id]);
          if (!c.questions.size) { clearTimeout(c.idle); c.idle = setTimeout(() => { if (!c.questions.size) c.socket.close(); }, IDLE); }
          resolve({ events: events, answered: answered });
        }
        const timer = setTimeout(() => end(false), timeout);
        clearTimeout(c.idle);
        c.questions.set(id, { end: end, got: (e) => { if (events.length < MAX_EVENTS && filters.some((f) => matches(e, f))) events.push(e); } });
        stop(end);
        c.open.then(() => { if (!over) send(c, ["REQ", id].concat(filters)); }, () => end(false));
      });
    }
    // Asks every relay, waiting only so long for the slower half. Throws
    // DirectFailure if none answered.
    async function query(relays, filters, timeout) {
      if (!relays.length) return [];
      const stops = [];
      let answered = 0, failed = 0, hurry = null;
      const results = await Promise.all(relays.map((relay) => askOne(relay, filters, timeout || TIMEOUT, (end) => stops.push(end)).then((result) => {
        if (result.answered) answered++; else failed++;
        if (answered && !hurry && (answered + failed) * 2 >= relays.length) hurry = setTimeout(() => stops.forEach((end) => end(false)), PATIENCE);
        return result;
      })));
      clearTimeout(hurry);
      const events = [].concat(...results.map((r) => r.events));
      if (!answered && !events.length) throw new DirectFailure("None of the relays answered.");
      const unique = new Map();
      events.forEach((e) => { if (!unique.has(e.id + e.sig)) unique.set(e.id + e.sig, e); });
      return [...unique.values()];
    }
    async function softQuery(relays, filters, timeout) {
      try { return await query(relays, filters, timeout); } catch (e) { return []; }
    }

    // Sends a signed event to relays: {accepted: [relay], refused: [[relay,
    // reason]]}, once each has answered or the time is up. Once one took it,
    // the others are waited for only PATIENCE longer: they still get it, but
    // are in neither list.
    async function publish(relays, event, timeout) {
      const results = [];
      let enough = null, hurry = null;
      const soon = new Promise((resolve) => { enough = resolve; });
      const all = Promise.all(relays.map((relay) => new Promise((resolve) => {
        let c;
        try { c = connect(relay); } catch (e) { resolve([relay, false, "unreachable"]); return; }
        let timer = null;
        const answer = (ok, reason) => {
          clearTimeout(timer);
          if (c.sent.get(event.id) === answer) c.sent.delete(event.id);
          resolve([relay, ok, reason]);
        };
        timer = setTimeout(() => answer(false, "no answer"), timeout || TIMEOUT);
        c.sent.set(event.id, answer);
        c.open.then(() => send(c, ["EVENT", event]), () => answer(false, "unreachable"));
      }).then((result) => {
        results.push(result);
        if (result[1] && !hurry) hurry = setTimeout(enough, PATIENCE);
      })));
      await Promise.race([all, soon]);
      clearTimeout(hurry);
      return {
        accepted: results.filter((r) => r[1]).map((r) => r[0]),
        refused: results.filter((r) => !r[1]).map((r) => [r[0], r[2]]),
      };
    }
    // Keeps asking relays for events as they come (onEvent(event), each
    // checked), until stop(), again after a connection drops. ready: once
    // asked on every relay that opened, so an answer to something sent after
    // can't be missed. listening(): whether any relay is being asked now.
    function listen(relays, filters, onEvent) {
      const seen = new Set(), asking = new Map();
      let stopped = false;
      const begin = (relay, pause) => {
        let c;
        try { c = connect(relay); } catch (e) { return Promise.resolve(); }
        const id = "w" + (++asked);
        let over = false;
        const end = () => {
          if (over) return;
          over = true;
          c.questions.delete(id);
          if (c.socket.readyState === 1) send(c, ["CLOSE", id]);
          if (!c.questions.size) { clearTimeout(c.idle); c.idle = setTimeout(() => { if (!c.questions.size) c.socket.close(); }, IDLE); }
          asking.delete(relay);
          if (!stopped) setTimeout(() => { if (!stopped) begin(relay, Math.min(pause * 2, 15000)); }, pause);
        };
        asking.set(relay, { end: end, sent: false });
        clearTimeout(c.idle);
        c.questions.set(id, { end: end, lasting: true, got: (e) => {
          if (!filters.some((f) => matches(e, f)) || seen.has(e.id)) return;
          seen.add(e.id);
          genuine(e).then((ok) => { if (ok && !stopped) onEvent(e); });
        } });
        return c.open.then(() => { if (!over) { send(c, ["REQ", id].concat(filters)); asking.get(relay).sent = true; } }, () => end());
      };
      return {
        ready: Promise.all(relays.map((relay) => begin(relay, 1000))),
        listening: () => [...asking.values()].some((a) => a.sent),
        stop: () => { stopped = true; [...asking.values()].forEach((a) => a.end()); },
      };
    }

    // -- profiles --

    function parseProfile(event) {
      let data;
      try { data = JSON.parse((event && event.content) || "{}"); } catch (e) { return {}; }
      if (!isObject(data)) return {};
      const out = {};
      [["name", ["display_name", "displayName", "name"]], ["about", ["about"]], ["picture", ["picture", "image"]], ["banner", ["banner"]],
        ["nip05", ["nip05"]], ["lud16", ["lud16"]], ["website", ["website"]]].forEach(([key, sources]) => {
        const source = sources.find((s) => typeof data[s] === "string" && data[s].trim());
        if (source) out[key] = data[source].trim();
      });
      if (out.name) out.name = Array.from(out.name).slice(0, 100).join("");
      if (out.about) out.about = Array.from(out.about).slice(0, 2000).join("");
      // The profile's NIP-30 custom emoji that its name or about uses.
      const text = (out.name || "") + " " + (out.about || ""), emoji = {};
      list(event && event.tags).forEach((t) => {
        if (Array.isArray(t) && t.length >= 3 && t[0] === "emoji" && https(t[2]) && text.includes(":" + t[1] + ":")) emoji[t[1]] = t[2];
      });
      if (Object.keys(emoji).length) out.emoji = emoji;
      return out;
    }
    const profileCache = new Map(); // pubkey -> [until, fields]
    async function profiles(pubkeys, relays, config) {
      const out = {}, missing = [];
      new Set(pubkeys).forEach((pubkey) => {
        const kept = profileCache.get(pubkey);
        if (kept && kept[0] > Date.now()) out[pubkey] = kept[1];
        else missing.push(pubkey);
      });
      if (!missing.length) return out;
      const found = await verified(newestPer(await softQuery(relaysOf(config.discovery, relays).slice(0, MAX_RELAYS),
        [{ kinds: [0], authors: missing.slice(0, MAX_AUTHORS) }])));
      const newest = {};
      found.forEach((e) => { if (e.kind === 0 && (!newest[e.pubkey] || e.created_at > newest[e.pubkey].created_at)) newest[e.pubkey] = e; });
      missing.forEach((pubkey) => {
        const fields = parseProfile(newest[pubkey]);
        profileCache.set(pubkey, [Date.now() + (Object.keys(fields).length ? PROFILE_MS : 60000), fields]);
        out[pubkey] = fields;
      });
      while (profileCache.size > 2000) profileCache.delete(profileCache.keys().next().value);
      return out;
    }
    // Relays keep different versions of a profile: only the newest few of
    // each are worth checking.
    function newestPer(events) {
      const by = new Map();
      events.forEach((e) => { const k = e.pubkey; by.set(k, (by.get(k) || []).concat([e])); });
      return [].concat(...[...by.values()].map((all) => all.sort((a, b) => b.created_at - a.created_at).slice(0, 3)));
    }
    function short(pubkey) { const npub = npubOf(pubkey); return npub.slice(0, 12) + "…" + npub.slice(-6); }
    // A name as HTML with its custom emoji as images, or null if it has none.
    function nameHtml(name, emoji) {
      if (!emoji || !Object.keys(emoji).some((code) => name.includes(":" + code + ":"))) return null;
      return name.replace(/:([a-zA-Z0-9_-]+):|[^:]+|:/g, (token, code) => {
        const e = escapeHtml(token);
        return code && Object.prototype.hasOwnProperty.call(emoji, code)
          ? '<img class="emoji" src="' + escapeHtml(emoji[code]) + '" alt="' + e + '" title="' + e + '">' : e;
      });
    }
    function author(pubkey, fields) {
      const name = fields.name || fields.nip05 || short(pubkey);
      return {
        pubkey: pubkey, npub: npubOf(pubkey), display_name: name, display_name_html: nameHtml(name, fields.emoji),
        handle: fields.nip05 || short(pubkey), avatar_url: https(fields.picture),
      };
    }

    // -- rendering --

    const URL_PART = "https?:\\/\\/[^\\s<>\"']+";
    const NOSTR_PART = "(?:nostr:)?((?:npub|nprofile|note|nevent|naddr)1[02-9ac-hj-np-z]{20,})";
    const TOKEN_RE = new RegExp(URL_PART + "|" + NOSTR_PART + "|:([a-zA-Z0-9_-]+):|(?<![\\p{L}\\p{N}_&/])#([\\p{L}\\p{N}_]{1,64})", "gu");
    const NOSTR_RE = new RegExp(NOSTR_PART, "g");
    const EVENT_REF_RE = /\b((?:nevent|note|naddr)1[02-9ac-hj-np-z]+)/i;
    function trimUrl(url) { return url.replace(/[.,;:!?)\]}'"]+$/, ""); }
    function tagsOf(event, name) { return list(event.tags).filter((t) => Array.isArray(t) && t.length >= 2 && t[0] === name); }

    function mentioned(event) {
      const out = [];
      for (const match of (event.content || "").matchAll(NOSTR_RE)) {
        try { const d = decode(match[1]); if (d.type === "account") out.push(d.pubkey); } catch (e) { /* not one */ }
      }
      return out;
    }
    function contentHtml(event, names, skip, viewer) {
      let text = event.content || "";
      if (event.kind === 30023) {
        const title = tagsOf(event, "title")[0];
        text = (title && title[1] ? title[1] + "\n\n" : "") + Array.from(text).slice(0, 1000).join("");
      }
      const emoji = {};
      list(event.tags).forEach((t) => { if (Array.isArray(t) && t.length >= 3 && t[0] === "emoji" && https(t[2])) emoji[t[1]] = t[2]; });
      const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
      let out = "", last = 0;
      for (const match of text.matchAll(TOKEN_RE)) {
        const token = match[0];
        out += escapeHtml(text.slice(last, match.index));
        last = match.index + token.length;
        if (/^https?:\/\//.test(token)) {
          const url = trimUrl(token);
          if (!skip.has(url)) out += '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener">' + escapeHtml(url) + "</a>";
          out += escapeHtml(token.slice(url.length));
        } else if (match[2] !== undefined) {
          const e = escapeHtml(token);
          out += own(emoji, match[2]) ? '<img class="emoji" src="' + escapeHtml(emoji[match[2]]) + '" alt="' + e + '" title="' + e + '">' : e;
        } else if (match[3] !== undefined) {
          out += '<span class="hashtag">' + escapeHtml(token) + "</span>";
        } else {
          let d = null;
          try { d = decode(match[1]); } catch (e) { out += escapeHtml(token); continue; }
          if (d.type === "account") {
            const label = (names[d.pubkey] || {}).name || short(d.pubkey);
            out += '<a href="' + escapeHtml(viewer + npubOf(d.pubkey)) + '" target="_blank" rel="noopener" data-pubkey="' + d.pubkey + '">@' + escapeHtml(label) + "</a>";
          } else {
            out += '<a href="' + escapeHtml(viewer + match[1]) + '" target="_blank" rel="noopener" data-ref="' + escapeHtml(match[1]) + '">' + escapeHtml(match[1].slice(0, 16)) + "…</a>";
          }
        }
      }
      out += escapeHtml(text.slice(last));
      return "<p>" + out.trim().replace(/\n\n/g, "</p><p>").replace(/\n/g, "<br>") + "</p>";
    }

    const MEDIA = {
      ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif",
      ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".wav": "audio/wav",
    };
    function byExtension(url) {
      const path = url.toLowerCase().split("?")[0], ext = Object.keys(MEDIA).find((e) => path.endsWith(e));
      return ext ? MEDIA[ext] : null;
    }
    function mediaType(declared, url) {
      declared = (declared || "").trim().toLowerCase();
      if (declared.includes("/")) return declared;
      const named = declared && Object.values(MEDIA).find((m) => m.split("/")[1] === declared);
      return named || byExtension(url);
    }
    function family(mime) { return (mime || "").split("/")[0]; }
    function web(url) { return /^https?:\/\//.test(url); }
    function mediaOf(event) {
      const found = [], seen = new Set();
      function put(url, mime, alt, thumb) { seen.add(url); found.push({ url: url, mime: mime, alt: alt, thumb: thumb || null }); }
      if (event.kind === 1063) {
        const flat = {};
        list(event.tags).forEach((t) => { if (t.length >= 2 && !(t[0] in flat)) flat[t[0]] = t[1].trim(); });
        const url = flat.url || "", preview = flat.image || flat.thumb || "";
        if (web(url)) {
          const mime = mediaType(flat.m, url) || flat.m || null, kind = family(mime);
          if (kind !== "image" && kind !== "video" && web(preview)) {
            put(preview, "image/" + (preview.slice(-6).includes(".") ? preview.slice(preview.lastIndexOf(".") + 1).toLowerCase() : "png"));
          }
          put(url, mime, flat.alt, kind === "video" && web(preview) ? preview : null);
        }
      }
      tagsOf({ tags: list(event.tags).filter((t) => t[0] === "imeta").map((t) => ["imeta", ...t.slice(1), ""]) }, "imeta").forEach((tag) => {
        const fields = {};
        tag.slice(1).forEach((item) => { const at = item.indexOf(" "); if (at >= 0 && !(item.slice(0, at) in fields)) fields[item.slice(0, at)] = item.slice(at + 1); });
        const url = fields.url, preview = fields.image || fields.thumb || "";
        if (!url || !web(url) || seen.has(url)) return;
        const mime = mediaType(fields.m, url);
        put(url, mime, fields.alt, family(mime) === "video" && web(preview) ? preview : null);
      });
      for (const match of (event.content || "").matchAll(new RegExp(URL_PART, "g"))) {
        const url = trimUrl(match[0]), mime = byExtension(url);
        if (mime && !seen.has(url)) put(url, mime);
      }
      return found.filter((a) => ["image", "video", "audio"].includes(family(a.mime)) && https(a.url))
        .map((a) => ({ type: family(a.mime), url: a.url, full_url: a.url, description: a.alt || "", thumb: a.thumb }));
    }
    function iso(seconds) {
      const at = new Date(seconds * 1000);
      return isNaN(at) || at.getUTCFullYear() > 9999 ? null : at.toISOString().replace(".000Z", "+00:00");
    }
    function replyParent(event) {
      if (event.kind === 1111) { const e = tagsOf(event, "e")[0]; return e ? e[1] : null; }
      if (event.kind !== 1) return null;
      const es = tagsOf(event, "e").filter((t) => t[3] !== "mention");
      if (!es.length) return null;
      const marked = es.find((t) => t[3] === "reply" && t[1]) || es.find((t) => t[3] === "root" && t[1]);
      return (marked || es[es.length - 1])[1];
    }
    async function embedded(event) {
      let inner;
      try { inner = JSON.parse(event.content || ""); } catch (e) { return null; }
      return isObject(inner) ? (await verified([inner]))[0] || null : null;
    }

    async function counts(ids, relays) {
      const tallies = {};
      ids.forEach((id) => { tallies[id] = { replies: 0, reposts: 0, reactions: 0 }; });
      // Emoji reactions by kind, and custom ones' images (NIP-30), as the
      // bridge's reaction_pills; one per author and emoji.
      const kinds = {}, images = {}, acted = new Set();
      const found = await softQuery(relays, [{ kinds: [1, 6, 7], "#e": ids, limit: 1000 }], COUNT_TIMEOUT);
      const seen = new Set();
      found.forEach((e) => {
        if (seen.has(e.id)) return;
        seen.add(e.id);
        const es = tagsOf(e, "e").map((t) => t[1]);
        const target = e.kind === 1 ? replyParent(e) : e.kind === 7 ? es[es.length - 1] : es[0];
        if (!Object.prototype.hasOwnProperty.call(tallies, target)) return;
        tallies[target][e.kind === 1 ? "replies" : e.kind === 6 ? "reposts" : "reactions"]++;
        const key = e.kind === 7 ? String(e.content || "").trim().slice(0, 64) : "";
        if (!key || key === "+" || key === "-" || acted.has(target + " " + e.pubkey + " " + key)) return;
        acted.add(target + " " + e.pubkey + " " + key);
        const custom = /^:[^:\s]+:$/.test(key);
        if (custom) {
          const tag = tagsOf(e, "emoji").find((t) => t[1] === key.slice(1, -1) && typeof t[2] === "string" && t[2].startsWith("https://"));
          if (!tag) return;
          (images[target] = images[target] || {})[key] = images[target][key] || tag[2];
        }
        (kinds[target] = kinds[target] || {})[key] = (kinds[target][key] || 0) + 1;
      });
      Object.keys(kinds).forEach((id) => {
        tallies[id].shown = Object.entries(kinds[id]).map(([key, count]) => /^:[^:\s]+:$/.test(key)
          ? { name: key.slice(1, -1), url: images[id][key], count: count } : { name: key, url: null, count: count })
          .sort((a, b) => b.count - a.count).slice(0, 20);
      });
      return tallies;
    }

    async function cards(events, relays, config, counted) {
      let shown = [];
      const want = [];
      for (const e of events) {
        if (e.kind !== 6) { shown.push([e, null]); continue; }
        const inner = await embedded(e);
        if (inner) { shown.push([inner, e]); continue; }
        const target = (tagsOf(e, "e")[0] || [])[1];
        if (target) { want.push(target); shown.push([target, e]); }
      }
      if (want.length) {
        const fetched = new Map((await verified(await softQuery(relays, [{ ids: want }]))).map((e) => [e.id, e]));
        shown = shown.map(([post, by]) => [typeof post === "string" ? fetched.get(post) : post, by]).filter(([post]) => post);
      }
      const seen = new Set();
      shown = shown.filter(([post]) => !seen.has(post.id) && seen.add(post.id));
      const pubkeys = [].concat(...shown.map(([post, by]) => [post.pubkey, ...mentioned(post), ...(by ? [by.pubkey] : [])]));
      const ids = shown.map(([post]) => post.id);
      const [names, tallies] = await Promise.all([profiles(pubkeys, relays, config), counted && ids.length ? counts(ids, relays) : {}]);
      const authors = {};
      shown.forEach(([post]) => { authors[post.id] = post.pubkey; });
      return shown.map(([post, by]) => {
        const media = mediaOf(post), parent = replyParent(post);
        const nevent = neventOf(post, relays.slice(0, 2));
        const hint = (tagsOf(post, "p")[0] || [])[1];
        const hinted = parent ? names[authors[parent] || hint || ""] || {} : {};
        return {
          id: post.id, uri: post.id, nevent: nevent, kind: post.kind, url: config.viewer + nevent, instance: "the web",
          created_at: iso(post.created_at), author: author(post.pubkey, names[post.pubkey] || {}),
          content_html: contentHtml(post, names, new Set(media.map((m) => m.url)), config.viewer), media: media,
          counts: (({ shown, ...n }) => n)(tallies[post.id] || { replies: 0, reposts: 0, reactions: 0 }), reactions: (tallies[post.id] || {}).shown || [], in_reply_to: parent,
          reply_hint_display_name: hinted.name || null, reply_hint_display_name_html: nameHtml(hinted.name || "", hinted.emoji),
          boosted_by: by ? author(by.pubkey, names[by.pubkey] || {}) : null,
          already_imported: false, matrix_room_id: null, matrix_event_id: null,
        };
      });
    }
    function newestFirst(events) { return events.sort((a, b) => b.created_at - a.created_at); }
    function page(events, posts, enough) {
      const oldest = events.length ? Math.min(...events.map((e) => e.created_at)) : 0;
      return { posts: posts, next_until: oldest && events.length >= enough ? oldest - 1 : null };
    }

    // -- what the page asks for. config: {viewer, discovery, search}, whose
    // relays, like the relays given, are ones the user allowed --

    // Whether a text is data rather than a post: nearly all of it long
    // random-looking words (base64, hex), as programs that use relays to
    // pass encrypted messages post it, or JSON of such ({"iv": ..., "ct":
    // ...}). widget_browse.py has the same.
    function jsonStrings(text) {
      text = String(text || "").trim();
      if (!/^[[{]/.test(text)) return null;
      let value;
      try { value = JSON.parse(text); } catch (e) { return null; }
      if (!value || typeof value !== "object") return null;
      const found = [];
      const walk = (v) => {
        if (typeof v === "string") found.push(v);
        else if (Array.isArray(v)) v.forEach(walk);
        else if (v && typeof v === "object") Object.values(v).forEach(walk);
      };
      walk(value);
      return found;
    }
    function jumbled(text) {
      const data = jsonStrings(text);
      if (data) return data.length > 0 && jumbled(data.join(" "));
      let odd = 0, total = 0;
      String(text || "").split(/\s+/).forEach((word) => {
        total += word.length;
        if (word.length < 40 || !/^[A-Za-z0-9+/_=?-]+$/.test(word) || /^(npub|nsec|note|nevent|nprofile|naddr|nrelay|lnbc|lnurl|cashu|creq|bc1)/i.test(word)) return;
        if (!/[0-9]/.test(word) || !/[a-z]/i.test(word)) return;
        if ((/[a-z]/.test(word) && /[A-Z]/.test(word)) || (word.length >= 128 && /^[0-9a-f]+$/i.test(word))) odd += word.length;
      });
      return total > 0 && odd >= total * 0.8;
    }
    function readable(event) {
      let text = event.content;
      if (event.kind === 6) { try { text = JSON.parse(text).content; } catch (e) { return true; } }
      return !jumbled(text);
    }

    // authors: only theirs (a follow list), else everyone's. Jumbled posts
    // are left out, asking further back when they fill a page.
    async function feed(relays, until, config, authors) {
      relays = relays.slice(0, MAX_RELAYS);
      let events = [], next = until || null;
      for (let round = 0; round < FEED_ROUNDS && events.length < PAGE / 2; round++) {
        const size = round ? 100 : PAGE;
        const filter = Object.assign({ kinds: FEED_KINDS, limit: size }, next ? { until: next } : {}, authors ? { authors: authors } : {});
        let asked;
        try { asked = await query(relays, [filter]); } catch (e) { if (!round) throw e; break; }
        const found = (await verified(newestFirst(asked).slice(0, size * 2))).slice(0, size);
        next = found.length >= PAGE / 2 ? found[found.length - 1].created_at - 1 : null;
        events = events.concat(found.filter(readable));
        if (!next) break;
      }
      if (events.length > PAGE) { events = events.slice(0, PAGE); next = events[PAGE - 1].created_at - 1; }
      return { posts: await cards(events, relays, config, true), next_until: next };
    }
    async function find(id, relays) {
      return (await verified(await softQuery(relays, [{ ids: [id] }]))).find((e) => e.id === id) || null;
    }
    // allowed(urls): those of urls the user allowed.
    async function thread(reference, relays, allowed, config) {
      reference = reference.trim();
      let post = null;
      if (HEX64.test(reference)) post = await find(reference, relays);
      else {
        const match = EVENT_REF_RE.exec(reference);
        if (!match) throw new Error("Give a link to a Nostr post, or its nevent, note or naddr.");
        let d;
        try { d = decode(match[1].toLowerCase()); } catch (e) { throw new Error("That post reference isn't valid (" + e.message + ")."); }
        relays = relaysOf(allowed(relaysOf(d.relays)), relays).slice(0, MAX_RELAYS);
        if (d.type === "event") post = await find(d.id, relays);
        else if (d.type === "address") {
          post = newestFirst(await verified(await softQuery(relays, [{ kinds: [d.kind], authors: [d.pubkey], "#d": [d.identifier] }])))[0] || null;
        }
      }
      if (!post) throw new DirectFailure("That post isn't on any of the relays you use.");
      const asking = softQuery(relays, [{ kinds: [1, 1111], "#e": [post.id], limit: 100 }]);
      const ancestors = [];
      for (let current = post; ancestors.length < MAX_ANCESTORS;) {
        const parentId = replyParent(current);
        if (!parentId || !HEX64.test(parentId) || parentId === post.id || ancestors.some((a) => a.id === parentId)) break;
        const hints = tagsOf(current, "e").filter((t) => t[1] === parentId && t[2]).map((t) => t[2]);
        const parent = await find(parentId, relaysOf(allowed(relaysOf(hints)), relays).slice(0, MAX_RELAYS));
        if (!parent) break;
        ancestors.unshift(parent);
        current = parent;
      }
      const replies = newestFirst((await verified((await asking).filter((e) => replyParent(e) === post.id)))).reverse();
      const rendered = new Map((await cards([...ancestors, post, ...replies], relays, config, true)).map((c) => [c.id, c]));
      const pick = (events) => events.map((e) => rendered.get(e.id)).filter(Boolean);
      return { ancestors: pick(ancestors), post: rendered.get(post.id) || null, replies: pick(replies) };
    }
    // An account's NIP-65 relays (kind 10002): where it posts ("write"),
    // or where it reads what is meant for it ("read").
    const outboxCache = new Map();
    async function listedRelays(pubkey, relays, config, use) {
      const key = use + " " + pubkey, kept = outboxCache.get(key);
      if (kept && kept[0] > Date.now()) return kept[1];
      const found = newestFirst(await verified(newestPer(await softQuery(relaysOf(config.discovery, relays).slice(0, MAX_RELAYS), [{ kinds: [10002], authors: [pubkey] }]))));
      const urls = found.length ? tagsOf(found[0], "r").filter((t) => t.length < 3 || t[2] === use).map((t) => t[1]) : [];
      const out = relaysOf(urls).slice(0, 6);
      outboxCache.set(key, [Date.now() + (out.length ? PROFILE_MS : 60000), out]);
      while (outboxCache.size > 500) outboxCache.delete(outboxCache.keys().next().value);
      return out;
    }
    function writeRelays(pubkey, relays, config) { return listedRelays(pubkey, relays, config, "write"); }
    function readRelays(pubkey, relays, config) { return listedRelays(pubkey, relays, config, "read"); }
    // The newest of an account's replaceable events of a kind (its follow
    // list, its media servers), or null.
    async function newestOf(pubkey, kind, relays, config) {
      return newestFirst(await verified(newestPer(await softQuery(relaysOf(config.discovery, relays).slice(0, MAX_RELAYS), [{ kinds: [kind], authors: [pubkey] }]))))[0] || null;
    }
    // Posts from whom an account follows (its kind 3), read from relays.
    // {posts, next_until}, or {no_follows: true}.
    async function followingFeed(pubkey, relays, until, config) {
      const list3 = await newestOf(pubkey, 3, relays, config);
      const follows = [...new Set((list3 ? tagsOf(list3, "p") : []).map((t) => t[1]).filter((p) => HEX64.test(p)))];
      if (!follows.length) return { posts: [], next_until: null, no_follows: true };
      return feed(relays, until, config, follows.slice(0, MAX_AUTHORS));
    }
    async function account(pubkey, relays, config) {
      const fields = (await profiles([pubkey], relays, config))[pubkey] || {};
      return Object.assign(author(pubkey, fields), {
        banner_url: https(fields.banner),
        bio_html: fields.about ? contentHtml({ content: fields.about, tags: Object.entries(fields.emoji || {}).map(([code, url]) => ["emoji", code, url]), kind: 0 },
          {}, new Set(), config.viewer) : "",
        website: fields.website || "", lud16: fields.lud16 || "", url: config.viewer + npubOf(pubkey),
        is_following: false, is_blocked: false, is_local: false, room_id: null, relays: relays, found: Object.keys(fields).length > 0,
      });
    }
    async function accountPosts(pubkey, relays, until, config) {
      const filter = Object.assign({ kinds: FEED_KINDS, authors: [pubkey], limit: 20 }, until ? { until: until } : {});
      const events = (await verified(newestFirst(await query(relays.slice(0, MAX_RELAYS), [filter])).slice(0, 40))).slice(0, 20);
      return page(events, await cards(events, relays.slice(0, MAX_RELAYS), config, true), 10);
    }

    // The account text names: {pubkey, relays}, or null. lookUp(name,
    // domain) asks a domain about a handle of its.
    async function reference(text, lookUp) {
      text = text.trim().replace(/^[<>]+|[<>]+$/g, "").replace(/^nostr:/, "");
      let lowered = text.toLowerCase();
      if (HEX64.test(lowered)) return { pubkey: lowered, relays: [] };
      const match = /(npub1[02-9ac-hj-np-z]+|nprofile1[02-9ac-hj-np-z]+)/.exec(text);
      if (match) { try { const d = decode(match[1]); return { pubkey: d.pubkey, relays: relaysOf(d.relays) }; } catch (e) { return null; } }
      if (/^https?:\/\//.test(lowered)) {
        const last = lowered.split("://")[1].split("?")[0].replace(/\/+$/, "").split("/").pop();
        if (last.includes("@")) lowered = last;
      }
      const handle = /^@?([a-z0-9._-]+)@((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*)$/.exec(lowered);
      return handle ? lookUp(handle[1], handle[2]) : null;
    }
    async function nip05(name, domain) {
      const abort = new AbortController();
      const timer = setTimeout(() => abort.abort(), TIMEOUT);
      try {
        const res = await fetch("https://" + domain + "/.well-known/nostr.json?name=" + encodeURIComponent(name),
          { signal: abort.signal, credentials: "omit", referrerPolicy: "no-referrer", redirect: "error" });
        const data = res.ok ? await res.json() : null, names = isObject(data) && isObject(data.names) ? data.names : {};
        const pubkey = Object.prototype.hasOwnProperty.call(names, name) ? names[name] : null;
        return typeof pubkey === "string" && HEX64.test(pubkey) ? { pubkey: pubkey, relays: [] } : null;
      } catch (e) { return null; } finally { clearTimeout(timer); }
    }
    async function search(q, relays, config, lookUp) {
      q = q.trim();
      if (!q) return { accounts: [], posts: [] };
      const post = EVENT_REF_RE.exec(q);
      if (post) return { open: post[1], accounts: [], posts: [] };
      if (!/\s/.test(q)) {
        const who = await reference(q, lookUp || nip05);
        if (who) return { accounts: [author(who.pubkey, (await profiles([who.pubkey], relays, config))[who.pubkey] || {})], posts: [] };
      }
      if (!config.search.length) return { accounts: [], posts: [], unsearched: true };
      const found = await verified(await query(config.search, [{ kinds: [0], search: q, limit: 20 }, { kinds: [1], search: q, limit: 20 }]));
      const accounts = [];
      newestFirst(found.filter((e) => e.kind === 0)).forEach((e) => {
        if (!accounts.some((a) => a.pubkey === e.pubkey)) accounts.push(author(e.pubkey, parseProfile(e)));
      });
      return { accounts: accounts, posts: await cards(newestFirst(found.filter((e) => e.kind === 1 && readable(e))), config.search, config, false) };
    }

    return {
      feed: feed, thread: thread, account: account, accountPosts: accountPosts, writeRelays: writeRelays, search: search, relays: relaysOf, normal: normal,
      // for acting as the user's own key (widget_signer.js)
      readRelays: readRelays, followingFeed: followingFeed, newestOf: newestOf, event: find, publish: publish, listen: listen, decode: decode, npubOf: npubOf, neventOf: neventOf,
      verified: verified, softQuery: softQuery, tagsOf: tagsOf,
      curve: { P: P, N: N, G: G, NOWHERE: NOWHERE, combine: combine, power: power, sha256: sha256, hex: hex, unhex: unhex, serialize: serialize, genuine: genuine, unbech32: unbech32 },
      // for the tests
      parts: { contentHtml, mediaOf, replyParent, parseProfile, author, neventOf, decode, genuine, signatureOk, serialize, iso, cards, profileCache, matches, query, jumbled },
    };
  })();
