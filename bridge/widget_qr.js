  // A QR code (ISO/IEC 18004) of a short text, drawn here so that the text
  // isn't given to a website that draws them. Byte mode, error correction
  // level L: it's read off a screen, so smaller is better than sturdier.
  const qrCode = (function () {
    // For versions 1 to 40 at level L: error correction codewords in each
    // block, and how many blocks.
    const ECC = [7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30];
    const BLOCKS = [1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25];

    // Multiplication in GF(2^8), modulo x^8 + x^4 + x^3 + x^2 + 1.
    function times(a, b) {
      let out = 0;
      for (let i = 7; i >= 0; i--) out = (out << 1) ^ ((out >>> 7) * 0x11D) ^ (((b >>> i) & 1) * a);
      return out;
    }
    function divisor(degree) {
      const out = new Array(degree - 1).fill(0).concat(1);
      for (let i = 0, root = 1; i < degree; i++, root = times(root, 2)) {
        for (let j = 0; j < degree; j++) out[j] = times(out[j], root) ^ (j + 1 < degree ? out[j + 1] : 0);
      }
      return out;
    }
    function remainder(data, by) {
      const out = new Array(by.length).fill(0);
      data.forEach((b) => {
        const factor = b ^ out.shift();
        out.push(0);
        by.forEach((c, i) => { out[i] ^= times(c, factor); });
      });
      return out;
    }
    // Where the small squares' centers are, along each side.
    function alignments(version) {
      if (version === 1) return [];
      const count = Math.floor(version / 7) + 2, step = Math.floor((version * 8 + count * 3 + 5) / (count * 4 - 4)) * 2;
      const out = [6];
      for (let at = version * 4 + 10; out.length < count; at -= step) out.splice(1, 0, at);
      return out;
    }
    // Codewords a version has room for, error correction included.
    function codewords(version) {
      let bits = (16 * version + 128) * version + 64;
      if (version >= 2) {
        const n = Math.floor(version / 7) + 2;
        bits -= (25 * n - 10) * n - 55;
        if (version >= 7) bits -= 36;
      }
      return bits >>> 3;
    }
    function encode(bytes) {
      let version = 1, room = 0;
      for (; ; version++) {
        if (version > 40) throw new Error("Too long for a QR code");
        room = codewords(version) - ECC[version - 1] * BLOCKS[version - 1];
        if (4 + (version < 10 ? 8 : 16) + bytes.length * 8 <= room * 8) break;
      }
      const bits = [];
      const put = (value, length) => { for (let i = length - 1; i >= 0; i--) bits.push((value >>> i) & 1); };
      put(4, 4);
      put(bytes.length, version < 10 ? 8 : 16);
      bytes.forEach((b) => put(b, 8));
      put(0, Math.min(4, room * 8 - bits.length));
      put(0, (8 - bits.length % 8) % 8);
      const data = [];
      for (let i = 0; i < bits.length; i += 8) data.push(parseInt(bits.slice(i, i + 8).join(""), 2));
      for (let pad = 0xEC; data.length < room; pad ^= 0xEC ^ 0x11) data.push(pad);
      // Split in blocks, the longer ones last, then taken in turns.
      const count = BLOCKS[version - 1], ecc = ECC[version - 1], short = count - codewords(version) % count;
      const size = Math.floor(codewords(version) / count) - ecc, by = divisor(ecc), blocks = [], checks = [];
      for (let i = 0, at = 0; i < count; i++) {
        const block = data.slice(at, at + size + (i < short ? 0 : 1));
        at += block.length;
        blocks.push(block);
        checks.push(remainder(block, by));
      }
      const out = [];
      for (let i = 0; i <= size; i++) blocks.forEach((b) => { if (i < b.length) out.push(b[i]); });
      for (let i = 0; i < ecc; i++) checks.forEach((c) => out.push(c[i]));
      return { version: version, codewords: out };
    }

    const MASKS = [
      (x, y) => (x + y) % 2 === 0, (x, y) => y % 2 === 0, (x) => x % 3 === 0, (x, y) => (x + y) % 3 === 0,
      (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0, (x, y) => x * y % 2 + x * y % 3 === 0,
      (x, y) => (x * y % 2 + x * y % 3) % 2 === 0, (x, y) => ((x + y) % 2 + x * y % 3) % 2 === 0,
    ];
    // How hard a pattern is to read: long runs, squares, look-alikes of the
    // corner marks, and much more of one color than the other.
    function penalty(rows) {
      const size = rows.length;
      let score = 0, dark = 0;
      const lines = rows.concat(rows.map((_, x) => rows.map((row) => row[x]))).map((l) => l.map(Number).join(""));
      lines.forEach((l) => {
        (l.match(/0{5,}|1{5,}/g) || []).forEach((run) => { score += run.length - 2; });
        for (let i = 0; i + 11 <= size; i++) { const part = l.slice(i, i + 11); if (part === "10111010000" || part === "00001011101") score += 40; }
      });
      for (let y = 0; y < size; y++) {
        for (let x = 0; x < size; x++) {
          if (rows[y][x]) dark++;
          if (x && y && rows[y][x] === rows[y - 1][x] && rows[y][x] === rows[y][x - 1] && rows[y][x] === rows[y - 1][x - 1]) score += 3;
        }
      }
      return score + Math.floor(Math.abs(dark * 20 - size * size * 10) / (size * size)) * 10;
    }

    // The code's squares: rows of booleans, true for dark.
    function squares(text) {
      const made = encode(Array.from(new TextEncoder().encode(text))), version = made.version, size = version * 4 + 17;
      const rows = Array.from({ length: size }, () => new Array(size).fill(false));
      const fixed = Array.from({ length: size }, () => new Array(size).fill(false));
      const set = (x, y, dark) => { if (x >= 0 && y >= 0 && x < size && y < size) { rows[y][x] = !!dark; fixed[y][x] = true; } };
      for (let i = 0; i < size; i++) { set(6, i, i % 2 === 0); set(i, 6, i % 2 === 0); }
      [[3, 3], [size - 4, 3], [3, size - 4]].forEach(([cx, cy]) => {
        for (let dy = -4; dy <= 4; dy++) {
          for (let dx = -4; dx <= 4; dx++) { const far = Math.max(Math.abs(dx), Math.abs(dy)); set(cx + dx, cy + dy, far !== 2 && far !== 4); }
        }
      });
      const centers = alignments(version), last = centers.length - 1;
      centers.forEach((cx, i) => centers.forEach((cy, j) => {
        if ((!i && !j) || (!i && j === last) || (i === last && !j)) return;
        for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) set(cx + dx, cy + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
      }));
      if (version >= 7) {
        let rest = version;
        for (let i = 0; i < 12; i++) rest = (rest << 1) ^ ((rest >>> 11) * 0x1F25);
        const info = version << 12 | rest;
        for (let i = 0; i < 18; i++) {
          const a = size - 11 + i % 3, b = Math.floor(i / 3);
          set(a, b, (info >>> i) & 1);
          set(b, a, (info >>> i) & 1);
        }
      }
      function format(mask) {
        const data = 1 << 3 | mask; // 1: level L
        let rest = data;
        for (let i = 0; i < 10; i++) rest = (rest << 1) ^ ((rest >>> 9) * 0x537);
        const info = (data << 10 | rest) ^ 0x5412, bit = (i) => (info >>> i) & 1;
        for (let i = 0; i < 6; i++) set(8, i, bit(i));
        set(8, 7, bit(6)); set(8, 8, bit(7)); set(7, 8, bit(8));
        for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
        for (let i = 0; i < 8; i++) set(size - 1 - i, 8, bit(i));
        for (let i = 8; i < 15; i++) set(8, size - 15 + i, bit(i));
        set(8, size - 8, true);
      }
      format(0);
      // The data, in columns of two from the right, up and down in turns.
      let at = 0;
      for (let right = size - 1; right >= 1; right -= 2) {
        if (right === 6) right = 5;
        for (let step = 0; step < size; step++) {
          const y = ((right + 1) & 2) === 0 ? size - 1 - step : step;
          for (let x = right; x > right - 2; x--) {
            if (fixed[y][x]) continue;
            rows[y][x] = at < made.codewords.length * 8 && !!((made.codewords[at >>> 3] >>> (7 - (at & 7))) & 1);
            at++;
          }
        }
      }
      const flip = (mask) => { for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) if (!fixed[y][x] && MASKS[mask](x, y)) rows[y][x] = !rows[y][x]; };
      let best = 0, least = Infinity;
      for (let mask = 0; mask < 8; mask++) {
        format(mask);
        flip(mask);
        const score = penalty(rows);
        if (score < least) { least = score; best = mask; }
        flip(mask);
      }
      format(best);
      flip(best);
      return rows;
    }

    // As a picture: dark on white whatever the theme, with the empty border
    // readers need.
    function picture(text, label) {
      const rows = squares(text), side = rows.length + 8, NS = "http://www.w3.org/2000/svg";
      const svg = document.createElementNS(NS, "svg");
      const set = (node, attributes) => { Object.keys(attributes).forEach((k) => node.setAttribute(k, attributes[k])); return node; };
      set(svg, { viewBox: "0 0 " + side + " " + side, width: "280", height: "280", role: "img", "aria-label": label, "shape-rendering": "crispEdges", style: "max-width: 100%; height: auto; border-radius: 8px;" });
      svg.appendChild(set(document.createElementNS(NS, "rect"), { width: side, height: side, fill: "#fff" }));
      let path = "";
      rows.forEach((row, y) => row.forEach((dark, x) => { if (dark) path += "M" + (x + 4) + " " + (y + 4) + "h1v1h-1z"; }));
      svg.appendChild(set(document.createElementNS(NS, "path"), { d: path, fill: "#000" }));
      return svg;
    }
    return { squares: squares, picture: picture };
  })();
