  // Acting as the user's own Nostr key.
  //
  // The post buttons may act as the user's own Nostr account instead of a
  // bridge identity. The bridge never sees any of it: a signer holds the
  // secret key and signs what the page asks it to. Either a remote signer
  // (NIP-46, reached through relays, from a bunker:// address or a
  // nostrconnect:// one the signer scans), or the browser's own extension
  // (NIP-07, window.nostr), which only a browser has, not an app. Amber on
  // Android (NIP-55) would need a Haven widget action of its own, and there
  // is none yet. Last, for those no signer works for, the user's nsec
  // itself, pasted: only then does the page have the key, and it signs with
  // it here.
  //
  // NIP-46 needs a key of the page's own to talk to the signer with: a
  // throwaway one, made here and kept in this browser, which can do nothing
  // but ask. Its signing (BIP-340) and the messages' encryption (NIP-44,
  // with NIP-04 understood from older signers) are below, on the curve
  // arithmetic widget_direct.js checks signatures with. The signer's relays
  // are ones the user named (in its bunker:// address, or the relay picked
  // for a nostrconnect:// one), so they aren't asked about again.

  const ownKey = (function () {
    const { P, N, G, NOWHERE, combine, power, sha256, hex, unhex, serialize, genuine } = direct.curve;
    const HEX64 = /^[0-9a-f]{64}$/;
    const REQUEST_KIND = 24133;
    // How far behind this clock the signer's may be, in seconds.
    const CLOCKS_APART = 600;
    // What the page asks a remote signer to let it do: the events the post
    // buttons make, and an upload's authorization.
    const PERMS = "get_public_key,sign_event:1,sign_event:5,sign_event:6,sign_event:7,sign_event:16,sign_event:1111,sign_event:24242";
    const APP_NAME = "Nostr Bridge Widget";

    function concat() {
      const parts = Array.from(arguments), out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
      let at = 0;
      parts.forEach((p) => { out.set(p, at); at += p.length; });
      return out;
    }
    function utf8(text) { return new TextEncoder().encode(text); }
    function bytes32(n) { return unhex(n.toString(16).padStart(64, "0")); }
    function toInt(bytes) { return BigInt("0x" + (hex(bytes) || "0")); }
    function randomBytes(n) { return crypto.getRandomValues(new Uint8Array(n)); }
    function b64(bytes) { let s = ""; for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000)); return btoa(s); }
    function unb64(text) { return Uint8Array.from(atob(text), (c) => c.charCodeAt(0)); }

    // The curve: points as affine [x, y].
    function affine(p) {
      if (!p[2]) throw new Error("Point at infinity");
      const zi = power(p[2], P - 2n), zz = zi * zi % P;
      return [p[0] * zz % P, p[1] * zz % P * zi % P];
    }
    function times(k, point) { return affine(point ? combine(0n, k, [point[0], point[1], 1n]) : combine(k, 0n, G)); }
    function secretOf(secretHex) {
      if (typeof secretHex !== "string" || !HEX64.test(secretHex)) throw new Error("Invalid secret key");
      const d = BigInt("0x" + secretHex);
      if (!d || d >= N) throw new Error("Invalid secret key");
      return d;
    }
    function liftX(pubkeyHex) {
      if (typeof pubkeyHex !== "string" || !HEX64.test(pubkeyHex)) throw new Error("Invalid public key");
      const x = BigInt("0x" + pubkeyHex);
      if (x >= P) throw new Error("Invalid public key");
      const square = (x * x % P * x + 7n) % P;
      let y = power(square, (P + 1n) / 4n);
      if (y * y % P !== square) throw new Error("Invalid public key");
      if (y & 1n) y = P - y;
      return [x, y];
    }
    function publicKey(secretHex) { return hex(bytes32(times(secretOf(secretHex))[0])); }

    // BIP-340 signing.
    async function taggedHash(tag, ...parts) {
      const t = await sha256(utf8(tag));
      return sha256(concat(t, t, ...parts));
    }
    // aux: 32 random bytes (given only by the tests).
    async function schnorrSign(secretHex, messageHex, aux) {
      const d0 = secretOf(secretHex);
      const [px, py] = times(d0);
      const d = py & 1n ? N - d0 : d0;
      const masked = await taggedHash("BIP0340/aux", aux || randomBytes(32));
      const t = bytes32(d).map((b, i) => b ^ masked[i]);
      const message = unhex(messageHex);
      const k0 = toInt(await taggedHash("BIP0340/nonce", t, bytes32(px), message)) % N;
      if (!k0) throw new Error("Signing failed");
      const [rx, ry] = times(k0);
      const k = ry & 1n ? N - k0 : k0;
      const e = toInt(await taggedHash("BIP0340/challenge", bytes32(rx), bytes32(px), message)) % N;
      return hex(bytes32(rx)) + hex(bytes32((k + e * d) % N));
    }
    // An event signed with a key of the page's own (only the NIP-46 one).
    async function signWith(secretHex, unsigned) {
      const e = Object.assign({}, unsigned, { pubkey: publicKey(secretHex) });
      e.id = hex(await sha256(utf8(serialize(e))));
      e.sig = await schnorrSign(secretHex, e.id);
      return e;
    }

    // NIP-44 v2.
    async function hmac(key, data) {
      const k = await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
      return new Uint8Array(await crypto.subtle.sign("HMAC", k, data));
    }
    function sharedX(secretHex, pubkeyHex) { return bytes32(times(secretOf(secretHex), liftX(pubkeyHex))[0]); }
    function conversationKey(secretHex, pubkeyHex) { return hmac(utf8("nip44-v2"), sharedX(secretHex, pubkeyHex)); }
    async function messageKeys(key, nonce) {
      let out = new Uint8Array(0), block = new Uint8Array(0);
      for (let i = 1; out.length < 76; i++) {
        block = await hmac(key, concat(block, nonce, Uint8Array.of(i)));
        out = concat(out, block);
      }
      return { chacha: out.slice(0, 32), nonce: out.slice(32, 44), mac: out.slice(44, 76) };
    }
    // RFC 8439 ChaCha20, from block counter 0.
    function chacha20(key, nonce, data) {
      const words = (bytes) => Array.from({ length: bytes.length / 4 }, (_, i) => new DataView(bytes.buffer, bytes.byteOffset).getUint32(i * 4, true));
      const start = [0x61707865, 0x3320646e, 0x79622d32, 0x6b206574, ...words(key), 0, ...words(nonce)];
      const out = new Uint8Array(data.length), block = new Uint32Array(16);
      const rotl = (v, n) => (v << n) | (v >>> (32 - n));
      function quarter(x, a, b, c, d) {
        x[a] = (x[a] + x[b]) | 0; x[d] = rotl(x[d] ^ x[a], 16);
        x[c] = (x[c] + x[d]) | 0; x[b] = rotl(x[b] ^ x[c], 12);
        x[a] = (x[a] + x[b]) | 0; x[d] = rotl(x[d] ^ x[a], 8);
        x[c] = (x[c] + x[d]) | 0; x[b] = rotl(x[b] ^ x[c], 7);
      }
      for (let at = 0, counter = 0; at < data.length; at += 64, counter++) {
        const x = Int32Array.from(start);
        x[12] = counter;
        for (let i = 0; i < 10; i++) {
          quarter(x, 0, 4, 8, 12); quarter(x, 1, 5, 9, 13); quarter(x, 2, 6, 10, 14); quarter(x, 3, 7, 11, 15);
          quarter(x, 0, 5, 10, 15); quarter(x, 1, 6, 11, 12); quarter(x, 2, 7, 8, 13); quarter(x, 3, 4, 9, 14);
        }
        for (let i = 0; i < 16; i++) block[i] = x[i] + (i === 12 ? counter : start[i]);
        const stream = new Uint8Array(block.buffer);
        for (let i = 0; i < 64 && at + i < data.length; i++) out[at + i] = data[at + i] ^ stream[i];
      }
      return out;
    }
    function paddedLength(n) {
      if (n <= 32) return 32;
      const next = 1 << (32 - Math.clz32(n - 1)), chunk = next <= 256 ? 32 : next / 8;
      return chunk * (Math.floor((n - 1) / chunk) + 1);
    }
    function same(a, b) { let d = a.length ^ b.length; for (let i = 0; i < a.length && i < b.length; i++) d |= a[i] ^ b[i]; return !d; }
    // nonce: given only by the tests.
    async function encrypt(text, key, nonce) {
      const plain = utf8(text);
      if (plain.length < 1 || plain.length > 65535) throw new Error("Message too long or empty");
      const padded = new Uint8Array(2 + paddedLength(plain.length));
      padded[0] = plain.length >> 8;
      padded[1] = plain.length & 255;
      padded.set(plain, 2);
      nonce = nonce || randomBytes(32);
      const keys = await messageKeys(key, nonce);
      const sealed = chacha20(keys.chacha, keys.nonce, padded);
      return b64(concat(Uint8Array.of(2), nonce, sealed, await hmac(keys.mac, concat(nonce, sealed))));
    }
    async function decrypt(payload, key) {
      if (typeof payload !== "string" || payload.length < 132 || payload.length > 87472 || payload[0] === "#") throw new Error("Not a NIP-44 message");
      const data = unb64(payload);
      if (data.length < 99 || data.length > 65603 || data[0] !== 2) throw new Error("Not a NIP-44 v2 message");
      const nonce = data.slice(1, 33), sealed = data.slice(33, -32), keys = await messageKeys(key, nonce);
      if (!same(await hmac(keys.mac, concat(nonce, sealed)), data.slice(-32))) throw new Error("Invalid MAC");
      const padded = chacha20(keys.chacha, keys.nonce, sealed), length = padded[0] * 256 + padded[1];
      if (!length || padded.length !== 2 + paddedLength(length)) throw new Error("Invalid padding");
      return new TextDecoder("utf-8", { fatal: true }).decode(padded.slice(2, 2 + length));
    }
    // NIP-04 (AES-CBC under the shared x), which older signers answer in.
    async function decrypt04(payload, secretHex, pubkeyHex) {
      const [sealed, iv] = String(payload).split("?iv=");
      if (!iv) throw new Error("Not a NIP-04 message");
      const key = await crypto.subtle.importKey("raw", sharedX(secretHex, pubkeyHex), { name: "AES-CBC" }, false, ["decrypt"]);
      return new TextDecoder().decode(await crypto.subtle.decrypt({ name: "AES-CBC", iv: unb64(iv) }, key, unb64(sealed)));
    }

    // NIP-46.

    class SignerError extends Error {}
    // {signer, relays, secret} of a bunker:// address; throws SignerError.
    function parseBunker(text) {
      const uri = String(text || "").trim();
      if (!/^bunker:\/\//i.test(uri)) throw new SignerError("That isn't a bunker:// address.");
      const rest = uri.slice(9), at = rest.indexOf("?");
      const signer = (at < 0 ? rest : rest.slice(0, at)).replace(/\/+$/, "").toLowerCase();
      if (!HEX64.test(signer)) throw new SignerError("The bunker address doesn't name a valid signer key.");
      const query = new URLSearchParams(at < 0 ? "" : rest.slice(at + 1));
      const relays = direct.relays(query.getAll("relay")).slice(0, 4);
      if (!relays.length) throw new SignerError("The bunker address names no relay (wss://) to reach the signer on.");
      return { signer: signer, relays: relays, secret: query.get("secret") || null };
    }
    function nostrConnectUri(clientPubkey, relays, secret) {
      return "nostrconnect://" + clientPubkey + "?" + relays.map((r) => "relay=" + encodeURIComponent(r)).join("&")
        + "&secret=" + secret + "&perms=" + encodeURIComponent(PERMS) + "&name=" + encodeURIComponent(APP_NAME);
    }
    function now() { return Math.floor(Date.now() / 1000); }
    // A message from the signer, to this page's key: {id, result, error}, or
    // null if it isn't one.
    async function readMessage(event, client) {
      let text;
      try { text = await decrypt(event.content, await conversationKey(client, event.pubkey)); } catch (e) {
        try { text = await decrypt04(event.content, client, event.pubkey); } catch (e2) { return null; }
      }
      try { const m = JSON.parse(text); return m && typeof m === "object" && typeof m.id === "string" ? m : null; } catch (e) { return null; }
    }
    // Asks the signer: its answer's result. A signer that wants the user to
    // approve first answers "auth_url" with a page to open (onAuthUrl), and
    // the real answer later, which is waited for.
    // session: {signer, relays, client (the page's secret key)}.
    // opts.again: keep asking, under the same id, until it answers. Relays
    // don't store these messages, and a signer that has only just connected
    // may miss one: Amber listens for those sent after it connected by the
    // phone's clock, which can be ahead of this one.
    function request(session, method, params, opts) {
      opts = opts || {};
      return new Promise((resolve, reject) => {
        const client = session.client, clientPubkey = publicKey(client), id = hex(randomBytes(8));
        let timer = null, next = null, over = false, asks = 0, taken = 0;
        const done = (error, result) => {
          if (over) return;
          over = true;
          clearTimeout(timer);
          clearTimeout(next);
          sub.stop();
          if (error) reject(error); else resolve(result);
        };
        const wait = (ms) => { clearTimeout(timer); timer = setTimeout(() => done(new SignerError(unanswered())), ms); };
        // Which part failed, as far as this side can tell.
        const unanswered = () => {
          if (!taken) return "Couldn't reach your signer's relays.";
          if (!sub.listening()) return "The connection to your signer's relay was lost. Try again, or with another relay.";
          return (opts.silent || "Your signer didn't answer. Is it online? On a phone, it needs its notifications allowed and to run in the background.") + (asks > 1 ? " (Asked " + asks + " times; the relay took " + taken + ".)" : "");
        };
        const sub = direct.listen(session.relays, [{ kinds: [REQUEST_KIND], authors: [session.signer], "#p": [clientPubkey], since: now() - CLOCKS_APART }], async (event) => {
          const m = await readMessage(event, client);
          if (!m || m.id !== id) return;
          clearTimeout(next); // it has the question
          opts = Object.assign({}, opts, { again: false });
          if (m.result === "auth_url" && typeof m.error === "string") {
            if (opts.onAuthUrl) opts.onAuthUrl(m.error);
            wait(300000); // the user is approving it there
            return;
          }
          if (m.error) done(new SignerError("Your signer refused: " + m.error));
          else if (typeof m.result !== "string") done(new SignerError("Your signer sent an unexpected answer."));
          else done(null, m.result);
        });
        wait(opts.timeout || 60000);
        (async () => {
          const key = await conversationKey(client, session.signer);
          const ask = async () => {
            const event = await signWith(client, {
              kind: REQUEST_KIND, created_at: now(), tags: [["p", session.signer]],
              content: await encrypt(JSON.stringify({ id: id, method: method, params: params }), key),
            });
            asks++;
            const sent = await direct.publish(session.relays, event);
            if (sent.accepted.length) taken++;
            else if (!opts.again) done(new SignerError("Couldn't reach your signer's relays."));
          };
          await sub.ready;
          let pause = 2000;
          const askAgain = () => {
            if (over || !opts.again) return;
            next = setTimeout(() => { if (!over && opts.again) ask().catch(() => {}).then(askAgain); }, pause);
            pause = Math.min(pause * 1.25, 10000);
          };
          await ask();
          askAgain();
        })().catch((e) => done(e instanceof SignerError ? e : new SignerError(e.message || String(e))));
      });
    }
    async function askPublicKey(session, opts) {
      const pubkey = (await request(session, "get_public_key", [], Object.assign({
        again: true, timeout: 90000,
        silent: "Your signer connected, but then didn't answer. In your phone's settings, allow its notifications and let it run in the background, then try again.",
      }, opts))).toLowerCase();
      if (!HEX64.test(pubkey)) throw new SignerError("Your signer gave an invalid public key.");
      return pubkey;
    }
    // A bunker:// address: the login (see sign), once the signer agreed.
    async function connectBunker(text, opts) {
      const b = parseBunker(text);
      const session = { signer: b.signer, relays: b.relays, client: hex(randomBytes(32)) };
      secretOf(session.client);
      const answer = await request(session, "connect", [b.signer, b.secret || "", PERMS], Object.assign({ timeout: 120000 }, opts));
      if (b.secret && answer !== "ack" && answer !== b.secret) throw new SignerError("Your signer's answer didn't match the address's secret.");
      return Object.assign({ type: "nip46", pubkey: await askPublicKey(session, opts) }, session);
    }
    // A nostrconnect:// address for the signer to open: shown with show(uri),
    // then waited for. {promise, cancel}.
    function connectFromSigner(relays, show, opts) {
      const client = hex(randomBytes(32)), clientPubkey = publicKey(client), secret = hex(randomBytes(8));
      let cancel = () => {};
      const promise = new Promise((resolve, reject) => {
        let over = false;
        const sub = direct.listen(relays, [{ kinds: [REQUEST_KIND], "#p": [clientPubkey], since: now() - CLOCKS_APART }], async (event) => {
          const m = await readMessage(event, client);
          // The secret says it's the signer the address was given to.
          if (over || !m || m.result !== secret) return;
          over = true;
          clearTimeout(timer);
          sub.stop();
          if (opts && opts.onConnected) opts.onConnected();
          const session = { signer: event.pubkey, relays: relays, client: client };
          try { resolve(Object.assign({ type: "nip46", pubkey: await askPublicKey(session, opts) }, session)); } catch (e) { reject(e); }
        });
        const timer = setTimeout(() => cancel(new SignerError("No signer connected in time.")), 600000);
        cancel = (error) => { if (over) return; over = true; clearTimeout(timer); sub.stop(); reject(error || new SignerError("Cancelled.")); };
        sub.ready.then(() => show(nostrConnectUri(clientPubkey, relays, secret)));
      });
      return { promise: promise, cancel: (e) => cancel(e) };
    }

    // Signing as the user.

    // In a frame an app sandboxes, the page's origin is "null". Extensions
    // (nos2x) answer a message to the origin it came from, and nothing can be
    // posted to "null": the answer is lost. So what the page posts to itself
    // arrives as coming from "*", which can be answered.
    if (typeof window !== "undefined" && window.origin === "null") {
      const post = window.postMessage.bind(window);
      window.postMessage = function (data, to, ...rest) {
        if (to !== "*" || rest.length) { post(data, to, ...rest); return; }
        setTimeout(() => window.dispatchEvent(new MessageEvent("message", { data: data, origin: "*", source: window })), 0);
      };
    }
    // The browser's extension, where the page has one (NIP-07).
    function extension() { return typeof window !== "undefined" && window.nostr && typeof window.nostr.signEvent === "function" ? window.nostr : null; }
    async function connectExtension() {
      const ext = extension();
      if (!ext) throw new SignerError("There's no Nostr extension here.");
      const pubkey = String(await ext.getPublicKey()).toLowerCase();
      if (!HEX64.test(pubkey)) throw new SignerError("The extension gave an invalid public key.");
      return { type: "nip07", pubkey: pubkey };
    }
    // The user's own nsec. What's wrong with it is said without repeating it.
    function connectNsec(text) {
      const typed = String(text || "").trim().replace(/^nostr:/i, "");
      if (/^ncryptsec1/i.test(typed)) throw new SignerError("That's an encrypted key (ncryptsec). Paste the nsec itself.");
      if (/^npub1/i.test(typed)) throw new SignerError("That's your public key (npub). To post, the app needs the nsec.");
      let secret = "", pubkey = "";
      try {
        const [hrp, data] = direct.curve.unbech32(typed);
        if (hrp === "nsec" && data.length === 32) { secret = hex(data); pubkey = publicKey(secret); }
      } catch (e) { pubkey = ""; }
      if (!pubkey) throw new SignerError("That isn't a valid nsec. It starts with nsec1; check that all of it was copied.");
      return { type: "nsec", pubkey: pubkey, secret: secret };
    }
    // unsigned: {kind, content, tags, created_at}; the event signed by the
    // user's key, checked to be just that. login: from connectBunker,
    // connectFromSigner, connectExtension or connectNsec.
    async function sign(login, unsigned, opts) {
      const asked = { kind: unsigned.kind, content: unsigned.content, tags: unsigned.tags, created_at: unsigned.created_at || now() };
      let signed;
      if (login.type === "nip07") {
        const ext = extension();
        if (!ext) throw new SignerError("Your Nostr extension isn't available here.");
        signed = await ext.signEvent(Object.assign({ pubkey: login.pubkey }, asked));
      } else if (login.type === "nsec") {
        signed = await signWith(login.secret, asked);
      } else {
        const result = await request(login, "sign_event", [JSON.stringify(Object.assign({ pubkey: login.pubkey }, asked))], opts);
        try { signed = JSON.parse(result); } catch (e) { throw new SignerError("Your signer sent back something that isn't an event."); }
      }
      if (!signed || !(await genuine(signed))) throw new SignerError("Your signer sent back an event that doesn't check out.");
      if (signed.pubkey !== login.pubkey) throw new SignerError("Your signer signed with another key.");
      if (signed.kind !== asked.kind || signed.content !== asked.content || signed.created_at !== asked.created_at || JSON.stringify(signed.tags) !== JSON.stringify(asked.tags)) {
        throw new SignerError("Your signer changed the event it was asked to sign.");
      }
      return signed;
    }

    return {
      sign: sign, connectBunker: connectBunker, connectFromSigner: connectFromSigner, connectExtension: connectExtension, connectNsec: connectNsec,
      hasExtension: () => !!extension(), parseBunker: parseBunker, SignerError: SignerError, b64: b64,
      // for the tests
      parts: { publicKey, schnorrSign, signWith, conversationKey, messageKeys, encrypt, decrypt, decrypt04, chacha20, paddedLength, nostrConnectUri, readMessage, request },
    };
  })();

  // The events the post buttons make, as the user's own key.
  //
  // post: a card as the feeds give it ({id, kind, author.pubkey}); event: a
  // raw Nostr event. hint: a relay the post was seen on, or "".

  const ownEvents = (function () {
    const NOSTR_ACCOUNT = /nostr:((?:npub|nprofile)1[02-9ac-hj-np-z]+)/g;
    function now() { return Math.floor(Date.now() / 1000); }
    function unsigned(kind, content, tags) { return { kind: kind, content: content, tags: tags, created_at: now() }; }
    // p tags for the accounts content mentions as nostr:npub1… or nprofile1….
    function mentionTags(content, skip) {
      const out = [], seen = new Set(skip || []);
      for (const m of String(content || "").matchAll(NOSTR_ACCOUNT)) {
        let d = null;
        try { d = direct.decode(m[1]); } catch (e) { continue; }
        if (d.type === "account" && !seen.has(d.pubkey)) { seen.add(d.pubkey); out.push(["p", d.pubkey]); }
      }
      return out;
    }
    // media: [{url, mime, sha256, size}], put on the end of the words, with
    // an imeta tag each (NIP-92). cw: a content warning (NIP-36), or "".
    function withExtras(content, tags, media, cw) {
      (media || []).forEach((m) => {
        content = content ? content + "\n" + m.url : m.url;
        tags.push(["imeta", "url " + m.url].concat(m.mime ? ["m " + m.mime] : [], m.sha256 ? ["x " + m.sha256] : [], m.size ? ["size " + m.size] : []));
      });
      if (cw) tags.push(["content-warning", cw]);
      return content;
    }
    // A like ("+") or an emoji reaction (NIP-25). emoji: [shortcode, url]
    // for a custom one (NIP-30).
    function reaction(post, content, hint, emoji) {
      const tags = [["e", post.id, hint || "", post.author.pubkey], ["p", post.author.pubkey], ["k", String(post.kind || 1)]];
      if (emoji) tags.push(["emoji", emoji[0], emoji[1]]);
      return unsigned(7, content, tags);
    }
    // A repost (NIP-18): kind 6 of a note, kind 16 of anything else.
    function repost(post, hint) {
      const kind = post.kind || 1;
      const tags = [["e", post.id, hint || ""], ["p", post.author.pubkey]];
      if (kind !== 1) tags.push(["k", String(kind)]);
      return unsigned(kind === 1 ? 6 : 16, "", tags);
    }
    // Taking back one's own event (NIP-09). target: {id, kind}.
    function deletion(target) { return unsigned(5, "", [["e", target.id], ["k", String(target.kind)]]); }
    // A quote (NIP-18): a note with the post's nevent and a q tag.
    function quote(post, words, hint, media) {
      const tags = [["q", post.id, hint || "", post.author.pubkey], ["p", post.author.pubkey]];
      tags.push(...mentionTags(words, [post.author.pubkey]));
      const content = withExtras(words, tags, media, "");
      const ref = "nostr:" + direct.neventOf({ id: post.id, pubkey: post.author.pubkey, kind: post.kind || 1 }, hint ? [hint] : []);
      return unsigned(1, content ? content + "\n\n" + ref : ref, tags);
    }
    // A reply to event (the raw post): a note with NIP-10's marked e tags
    // when it's a note, otherwise a comment (NIP-22, kind 1111). self: the
    // user's own pubkey, not tagged.
    function reply(event, words, hint, media, cw, self) {
      const tags = [];
      const author = event.pubkey;
      if (event.kind === 1) {
        const es = direct.tagsOf(event, "e").filter((t) => t[3] !== "mention");
        const root = es.find((t) => t[3] === "root") || (es.length && !es.some((t) => t[3]) ? es[0] : null);
        if (root) {
          tags.push(["e", root[1], root[2] || ""].concat(["root"], root[4] ? [root[4]] : []));
          tags.push(["e", event.id, hint || "", "reply", author]);
        } else {
          tags.push(["e", event.id, hint || "", "root", author]);
        }
      } else {
        const address = event.kind >= 30000 && event.kind < 40000 ? (direct.tagsOf(event, "d")[0] || [])[1] : undefined;
        const coordinate = address !== undefined ? event.kind + ":" + author + ":" + address : null;
        if (event.kind === 1111) {
          // Its own root scope, as it has it.
          event.tags.filter((t) => Array.isArray(t) && ["E", "A", "I", "K", "P"].includes(t[0])).forEach((t) => tags.push(t.slice()));
        } else {
          tags.push(["E", event.id, hint || "", author]);
          if (coordinate) tags.push(["A", coordinate, hint || ""]);
          tags.push(["K", String(event.kind)], ["P", author]);
        }
        tags.push(["e", event.id, hint || "", author]);
        if (coordinate) tags.push(["a", coordinate, hint || ""]);
        tags.push(["k", String(event.kind)]);
      }
      // Who is in the thread: the author, and whom the post tagged.
      const people = [author].concat(direct.tagsOf(event, "p").map((t) => t[1]));
      const seen = new Set([self]);
      people.forEach((p) => { if (/^[0-9a-f]{64}$/.test(p) && !seen.has(p)) { seen.add(p); tags.push(["p", p]); } });
      tags.push(...mentionTags(words, [...seen]));
      const content = withExtras(words, tags, media, cw);
      return unsigned(event.kind === 1 ? 1 : 1111, content, tags);
    }
    // A Blossom upload's authorization (BUD-02, kind 24242) for a file of
    // this hash, good for five minutes.
    function uploadAuth(sha256, name) {
      return unsigned(24242, "Upload " + (name || "a file"), [["t", "upload"], ["x", sha256], ["expiration", String(now() + 300)]]);
    }
    return { reaction: reaction, repost: repost, deletion: deletion, quote: quote, reply: reply, uploadAuth: uploadAuth, mentionTags: mentionTags };
  })();
