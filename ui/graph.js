/* graph.js — force-directed canvas graph.
 *
 * Canvas (not SVG): no DOM node per element, stays fast past thousands of
 * nodes. Repulsion uses a spatial grid with a distance cutoff so the cost
 * stays near-linear. Labels are drawn most-connected first and rejected on
 * overlap so hub clusters don't turn to mush.
 */

(function () {
  "use strict";

  const TYPE_COLORS = {
    people: "#4da3ff",
    courses: "#ff9f43",
    projects: "#b06cf5",
    inbox: "#ffd166",
    notes: "#35d07f",
    pdf: "#f26fa0",
    folder: "#4da3ff",
    folderSys: "#5c6672",
    game: "#1b9eee",
    app: "#c77dff",
    uncategorized: "#c9d1d9",
  };

  const REPULSION_RADIUS = 130;   // grid cell size == repulsion cutoff
  const LINK_LENGTH = 115;
  const GRAVITY = 0.0035;
  const DAMPING = 0.84;
  const BREATHE_AMPLITUDE = 0.06; // px of idle "breathing" drift
  const PULSE_INTERVAL_MS = 4200; // idle link-pulse every ~4s
  const MAX_LABELS = 16;
  const FOLDER_ANCHOR_Y = 300;    // drive folders float below the reactor
  const REACTOR_KEEP = 285;       // vault nodes are kept OUTSIDE the reactor's
                                  // orbit ring so games/apps never collide with
                                  // contacts, notes and the rest of the vault

  class Graph {
    constructor(canvas, opts) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.opts = opts || {};
      this.nodes = [];
      this.links = [];
      this.byId = new Map();
      this.adj = new Map();
      this.camera = { x: 0, y: 0, k: 1 };
      this.hover = null;        // node id under cursor
      this.drag = null;         // { id, dx, dy, moved }
      this.focus = null;        // focused node id
      this.path = null;         // array of node ids on the highlighted path
      this.labelOn = true;
      this.pulse = null;        // { a, b, t }
      this.sims = [];           // spatial grid
      this.cell = REPULSION_RADIUS;
      this.time = 0;
      this.dpr = window.devicePixelRatio || 1;
      this.reactorMode = "idle";
      this._modeC = { r: 0, g: 175, b: 255 };
      this._bootT = 1;
      this.sprites = this._makeSprites();
      this._pointer = { x: 0, y: 0, down: false, moved: false };
      this._bind();
      this.resize();
      this._loop();
      this._startPulse();
    }

    /* ------------------------------------------------------------ sprites */
    _makeSprites() {
      const out = {};
      for (const [type, color] of Object.entries(TYPE_COLORS)) {
        const s = document.createElement("canvas");
        s.width = s.height = 64;
        const c = s.getContext("2d");
        const g = c.createRadialGradient(32, 32, 2, 32, 32, 30);
        g.addColorStop(0, color + "55");
        g.addColorStop(0.5, color + "22");
        g.addColorStop(1, "rgba(0,0,0,0)");
        c.fillStyle = g;
        c.fillRect(0, 0, 64, 64);
        out[type] = s;
      }
      out["_"] = out["uncategorized"];
      return out;
    }

    /* ------------------------------------------------------------ data */
    setData(data) {
      const keep = new Map();
      for (const n of this.nodes) keep.set(n.id, { x: n.x, y: n.y, vx: n.vx, vy: n.vy });
      this.nodes = data.nodes.map((n) => {
        const old = keep.get(n.id);
        const rad = 3 + Math.min(11, Math.sqrt(n.conns + 1) * 1.6);
        return {
          id: n.id, name: n.name, type: n.type, conns: n.conns, r: rad,
          x: old ? old.x : (Math.random() - 0.5) * 800,
          y: old ? old.y : (Math.random() - 0.5) * 500,
          vx: old ? old.vx : 0, vy: old ? old.vy : 0,
          phase: Math.random() * Math.PI * 2,
          orbit: n.type === "game" || n.type === "app",
          orbitA: Math.random() * Math.PI * 2,
          orbitR: 365 + Math.random() * 105,
          orbitS: (0.00055 + Math.random() * 0.0009) * (Math.random() < 0.5 ? 1 : -1),
        };
      });
      if (this.folders) this.nodes = this.nodes.concat(this.folders);
      this.links = data.links;
      this.byId = new Map(this.nodes.map((n) => [n.id, n]));
      this.adj = new Map(this.nodes.map((n) => [n.id, new Set()]));
      for (const l of this.links) {
        if (!this.adj.has(l.source)) continue;
        if (!this.adj.has(l.target)) continue;
        this.adj.get(l.source).add(l.target);
        this.adj.get(l.target).add(l.source);
      }
      if (this.focus && !this.byId.has(this.focus)) this.focus = null;
      if (this.drag && !this.byId.has(this.drag.id)) this.drag = null;
      this._rebuildGrid();
      if (this.opts.onReady) this.opts.onReady();
    }

    /* C-drive folders float below the reactor: same nodes, own anchor. */
    setFolders(list) {
      if (!list || !list.length) { this.folders = null; return; }
      const keep = new Map(this.nodes.map((n) => [n.id, n]));
      this.folders = list.map((f, i) => {
        const old = keep.get(f.id);
        return {
          id: f.id, name: f.name, type: f.system ? "folderSys" : "folder",
          conns: 0, r: 6 + Math.min(5, f.items * 0.015), items: f.items,
          isFolder: true,
          x: old ? old.x : (i - (list.length - 1) / 2) * 120 + (Math.random() - 0.5) * 40,
          y: old ? old.y : FOLDER_ANCHOR_Y + (Math.random() - 0.5) * 50,
          vx: old ? old.vx : 0, vy: old ? old.vy : 0,
          phase: Math.random() * Math.PI * 2,
        };
      });
      const vault = this.nodes.filter((n) => !n.isFolder);
      this.nodes = vault.concat(this.folders);
      this.byId = new Map(this.nodes.map((n) => [n.id, n]));
      this._rebuildGrid();
    }

    /* ------------------------------------------------------------- grid */
    _rebuildGrid() {
      this.sims = [];
      const cols = Math.ceil((this.camera.k === 1 ? 2000 : 2000) / this.cell) + 2;
      this.gridCols = Math.max(8, Math.ceil((Math.abs(this.camera.x) * 2 + 2600) / this.cell));
      for (const n of this.nodes) {
        const gx = Math.floor(n.x / this.cell), gy = Math.floor(n.y / this.cell);
        const key = gx + "," + gy;
        if (!this.sims[key]) this.sims[key] = [];
        this.sims[key].push(n);
      }
      this._gridIndex = new Map(this.nodes.map((n) => [n, {
        gx: Math.floor(n.x / this.cell), gy: Math.floor(n.y / this.cell),
      }]));
    }

    _neighbours(n) {
      const out = [];
      const c = this._gridIndex.get(n);
      for (let gx = c.gx - 1; gx <= c.gx + 1; gx++) {
        for (let gy = c.gy - 1; gy <= c.gy + 1; gy++) {
          const bucket = this.sims[gx + "," + gy];
          if (bucket) for (const m of bucket) if (m !== n) out.push(m);
        }
      }
      return out;
    }

    /* -------------------------------------------------------- physics */
    _step(dt) {
      const CELL = this.cell;
      const step = Math.min(2.5, Math.max(0.5, dt / 16.7));
      // repulsion, spatial-hash bounded, linear falloff (stable, settles).
      // Orbit nodes (games/apps) are immune — they'd shove the vault cluster
      // every frame as they sweep past.
      for (const n of this.nodes) {
        if (n.orbit) continue;
        let fx = 0, fy = 0;
        for (const m of this._neighbours(n)) {
          if (m.orbit) continue;
          const dx = n.x - m.x, dy = n.y - m.y;
          const d2 = dx * dx + dy * dy;
          if (d2 > CELL * CELL || d2 < 0.01) continue;
          const d = Math.sqrt(d2);
          const f = (1 - d / CELL) * 0.45;
          fx += (dx / d) * f;
          fy += (dy / d) * f;
        }
        // gravity: vault nodes to centre, folders to their own anchor below
        if (n.isFolder) {
          fx -= n.x * 0.0015;
          fy -= (n.y - FOLDER_ANCHOR_Y) * 0.004;
        } else {
          fx -= n.x * 0.003;
          fy -= n.y * 0.003;
        }
        n.vx += fx * step;
        n.vy += fy * step;
      }
      // springs, force capped so far-apart pairs never explode
      for (const l of this.links) {
        const a = this.byId.get(l.source), b = this.byId.get(l.target);
        if (!a || !b) continue;
        const dx = b.x - a.x, dy = b.y - a.y;
        const d = Math.sqrt(dx * dx + dy * dy) || 1;
        const f = Math.max(-0.6, Math.min(0.6, (d - LINK_LENGTH) * 0.01));
        const fx = (dx / d) * f, fy = (dy / d) * f;
        a.vx += fx * step; a.vy += fy * step;
        b.vx -= fx * step; b.vy -= fy * step;
      }
      // integrate + damp + gentle idle breathing once settled
      const breathe = this.time > 9000 ? BREATHE_AMPLITUDE : 0;
      for (const n of this.nodes) {
        if (this.drag && this.drag.id === n.id) continue;
        if (n.orbit) {
          n.orbitA += n.orbitS * step;
          n.x = Math.cos(n.orbitA) * n.orbitR;
          n.y = Math.sin(n.orbitA) * n.orbitR * 0.8;
          continue;
        }
        n.vx *= DAMPING; n.vy *= DAMPING;
        n.x += n.vx * step;
        n.y += n.vy * step;
        // keep-out ring: nothing from the vault may drift into the reactor
        // core or the orbit lanes — soft push back to REACTOR_KEEP
        const kd = Math.hypot(n.x, n.y);
        if (kd < REACTOR_KEEP && kd > 0.01) {
          const push = (REACTOR_KEEP - kd) * 0.08;
          n.x += (n.x / kd) * push;
          n.y += (n.y / kd) * push;
        }
        if (breathe) {
          n.x += Math.sin(this.time * 0.0012 + n.phase) * breathe * 0.02;
          n.y += Math.cos(this.time * 0.0011 + n.phase * 1.7) * breathe * 0.02;
        }
      }
      this._rebuildGrid();
    }

    /* -------------------------------------------------------- input */
    _bind() {
      const c = this.canvas;
      c.addEventListener("pointerdown", (e) => this._down(e));
      window.addEventListener("pointermove", (e) => this._move(e));
      window.addEventListener("pointerup", () => this._up());
      c.addEventListener("wheel", (e) => this._wheel(e), { passive: false });
      c.addEventListener("dblclick", (e) => {
        const n = this._nodeAt(e);
        if (!n) return;
        if ((n.type === "game" || n.type === "app") && this.opts.onGameOpen) { this.opts.onGameOpen(n); return; }
        this._setFocus(n.id);
      });
      window.addEventListener("resize", () => this.resize());
    }

    _screen(e) { const r = this.canvas.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; }

    _world(p) { return { x: (p.x - this.camera.x) / this.camera.k, y: (p.y - this.camera.y) / this.camera.k }; }

    _nodeAt(e) {
      const s = this._screen(e), w = this._world(s);
      const hit = Math.max(24, 14 / this.camera.k);
      let best = null, bestD = Infinity;
      for (const n of this.nodes) {
        const d = (n.x - w.x) ** 2 + (n.y - w.y) ** 2;
        const rr = (n.r + hit) ** 2;
        if (d < rr && d < bestD) { bestD = d; best = n; }
      }
      return best;
    }

    _down(e) {
      if (e.button !== 0) return;
      const n = this._nodeAt(e);
      this._pointer = { x: e.clientX, y: e.clientY, sx: e.clientX, sy: e.clientY, down: true, moved: false, node: n ? n.id : null };
      if (n) {
        const w = this._world(this._screen(e));
        this.drag = { id: n.id, dx: n.x - w.x, dy: n.y - w.y, moved: false };
        this.canvas.classList.add("dragging");
      }
    }

    _move(e) {
      if (!this._pointer.down) {
        const n = this._nodeAt(e);
        this.hover = n ? n.id : null;
        return;
      }
      this._pointer.moved = true;
      if (this.drag) {
        const p = this._screen(e);
        const w = this._world(p);
        const n = this.byId.get(this.drag.id);
        if (n) {
          if (Math.hypot(n.x - (w.x + this.drag.dx), n.y - (w.y + this.drag.dy)) > 2) this.drag.moved = true;
          n.x = w.x + this.drag.dx;
          n.y = w.y + this.drag.dy;
        }
      } else {
        const dx = e.clientX - this._pointer.x, dy = e.clientY - this._pointer.y;
        if (Math.hypot(e.clientX - this._pointer.sx, e.clientY - this._pointer.sy) > 3) this.canvas.classList.add("dragging");
        this.camera.x += dx;
        this.camera.y += dy;
        if (dx || dy) this._rebuildGrid();
      }
      this._pointer.x = e.clientX;
      this._pointer.y = e.clientY;
    }

    _up(e) {
      const wasDrag = this.drag && this.drag.moved;
      const clicked = this.drag && !this.drag.moved;
      const nodeId = this.drag ? this.drag.id : null;
      this.drag = null;
      this.canvas.classList.remove("dragging");
      this._pointer.down = false;
      if (wasDrag) return;
      if (clicked && nodeId) {
        if (e.shiftKey) {
          if (this.opts.onShiftClick) this.opts.onShiftClick(nodeId);
        } else if (this.opts.onFocus) {
          this.opts.onFocus(nodeId);
        }
      }
    }

    _wheel(e) {
      e.preventDefault();
      const p = this._screen(e);
      const w = this._world(p);
      const factor = Math.exp(-e.deltaY * 0.0011);
      const k2 = Math.max(0.15, Math.min(4, this.camera.k * factor));
      this.camera.k = k2;
      this.camera.x = p.x - w.x * k2;
      this.camera.y = p.y - w.y * k2;
      this._rebuildGrid();
    }

    /* ---------------------------------------------------------- public */
    resize() {
      const w = this.canvas.clientWidth, h = this.canvas.clientHeight;
      if (w === 0 || h === 0) return;
      this.canvas.width = w * this.dpr;
      this.canvas.height = h * this.dpr;
      this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      this.viewW = w; this.viewH = h;
    }

    fit() {
      if (!this.nodes.length) return;
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const n of this.nodes) {
        x0 = Math.min(x0, n.x); y0 = Math.min(y0, n.y);
        x1 = Math.max(x1, n.x); y1 = Math.max(y1, n.y);
      }
      const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
      const k = Math.min(this.viewW / (x1 - x0 + 320), this.viewH / (y1 - y0 + 320), 1.6);
      this.camera.k = Math.max(0.15, k);
      this.camera.x = this.viewW / 2 - cx * this.camera.k;
      this.camera.y = this.viewH / 2 - cy * this.camera.k;
      this._rebuildGrid();
    }

    setLabels(on) { this.labelOn = on; }

    /* boot view: put the arc reactor dead-centre immediately — no manual
       dragging to find the heart of the machine */
    centerOnReactor() {
      this.camera.k = 1.0;
      this.camera.x = this.viewW / 2;
      this.camera.y = this.viewH / 2;
      this._rebuildGrid();
    }

    /* reactor glow state — mirrors the assistant mode (listening/thinking/
       speaking) so the machine's heart changes colour like the movie suit */
    setReactorMode(mode) { this.reactorMode = mode || "idle"; }

    /* boot-up: the reactor powers on from nothing (~2.4s ease-out) */
    startReactorBoot() { this._bootT = 0; }

    setFocus(id) { this._setFocus(id); }

    _setFocus(id) {
      this.focus = id;
      if (this.opts.onFocus) this.opts.onFocus(id);
    }

    setPath(ids) { this.path = ids; }

    /* ------------------------------------------------------------ pulse */
    _startPulse() {
      setInterval(() => {
        if (this.links.length && !this.pulse) {
          const l = this.links[(Math.random() * this.links.length) | 0];
          this.pulse = { a: l.source, b: l.target, t: 0 };
        }
      }, PULSE_INTERVAL_MS);
    }

    /* ---------------------------------------------------- arc reactor */
    _drawReactor() {
      const ctx = this.ctx, t = this.time;
      const R0 = 92;
      const pulse = 0.5 + 0.5 * Math.sin(t * 0.0021);

      // boot-up easing: everything unfolds from the core on power-on
      const ease = 1 - Math.pow(1 - this._bootT, 3);
      const bS = 0.15 + 0.85 * ease;
      const bA = 0.25 + 0.75 * ease;

      // mode colour, eased so state changes glow rather than snap
      const targets = {
        idle: { r: 0, g: 175, b: 255 },
        listening: { r: 70, g: 120, b: 255 },
        thinking: { r: 255, g: 190, b: 80 },
        speaking: { r: 55, g: 215, b: 135 },
      };
      const want = targets[this.reactorMode] || targets.idle;
      const c = this._modeC;
      c.r += (want.r - c.r) * 0.06;
      c.g += (want.g - c.g) * 0.06;
      c.b += (want.b - c.b) * 0.06;
      const cr = c.r | 0, cg = c.g | 0, cb = c.b | 0;
      const rgba = (a) => "rgba(" + cr + "," + cg + "," + cb + "," + a + ")";

      // energy halo
      const halo = ctx.createRadialGradient(0, 0, 18, 0, 0, R0 * 2.2);
      halo.addColorStop(0, rgba(0.16 + 0.07 * pulse));
      halo.addColorStop(0.6, rgba(0.05));
      halo.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(0, 0, R0 * 2.2 * bS, 0, Math.PI * 2);
      ctx.fill();

      // the chest-reactor signature: three layered triangles, counter-
      // rotating like the Mark III reactor, with corner energy nodes
      const tri = (R, rot, dir, alpha, lw) => {
        ctx.save();
        ctx.rotate(rot + dir * t * 0.0005);
        ctx.beginPath();
        for (let i = 0; i < 3; i++) {
          const a = (i * Math.PI * 2) / 3 - Math.PI / 2;
          const x = Math.cos(a) * R, y = Math.sin(a) * R;
          if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.closePath();
        ctx.strokeStyle = rgba(alpha);
        ctx.lineWidth = lw;
        ctx.lineJoin = "round";
        ctx.stroke();
        for (let i = 0; i < 3; i++) {
          const a = (i * Math.PI * 2) / 3 - Math.PI / 2;
          const x = Math.cos(a) * R, y = Math.sin(a) * R;
          ctx.beginPath();
          ctx.arc(x, y, 2.6 + 0.8 * pulse, 0, Math.PI * 2);
          ctx.fillStyle = rgba(0.85 + 0.15 * pulse);
          ctx.fill();
        }
        ctx.restore();
      };
      tri((R0 + 50) * bS, 0, 1, (0.55 + 0.12 * pulse) * bA, 3);
      tri((R0 + 34) * bS, Math.PI / 3, -1, (0.4 + 0.1 * pulse) * bA, 2.4);
      tri((R0 + 18) * bS, (2 * Math.PI) / 3, 1, (0.3 + 0.08 * pulse) * bA, 2);

      // orbiting energy packets on a tilted ellipse
      for (let i = 0; i < 3; i++) {
        const a = t * 0.0016 * (i % 2 ? 1 : -1) + (i * Math.PI * 2) / 3;
        const ox = Math.cos(a) * (R0 - 14) * bS;
        const oy = Math.sin(a) * (R0 - 14) * 0.5 * bS;
        ctx.beginPath();
        ctx.arc(ox, oy, 2.8, 0, Math.PI * 2);
        ctx.fillStyle = "rgba(170,230,255,0.95)";
        ctx.fill();
      }

      // pulsing core — breathes faster while working
      const rate = this.reactorMode === "thinking" || this.reactorMode === "speaking" ? 0.0042 : 0.0021;
      const corePulse = 0.5 + 0.5 * Math.sin(t * rate);
      const Cr = (26 + 4 * corePulse) * bS;
      const core = ctx.createRadialGradient(0, 0, 2, 0, 0, Cr);
      core.addColorStop(0, "rgba(255,255,255,0.95)");
      core.addColorStop(0.35, rgba(0.9));
      core.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = core;
      ctx.beginPath();
      ctx.arc(0, 0, Cr, 0, Math.PI * 2);
      ctx.fill();
      // ignition flash while powering up
      if (this._bootT < 1) {
        ctx.beginPath();
        ctx.arc(0, 0, 30 + 24 * (1 - this._bootT), 0, Math.PI * 2);
        ctx.fillStyle = "rgba(255,255,255," + (0.35 * (1 - this._bootT)) + ")";
        ctx.fill();
      }

      // inner ring, breathing with the core
      ctx.beginPath();
      ctx.arc(0, 0, Cr + 10 + 2 * Math.sin(t * 0.003), 0, Math.PI * 2);
      ctx.strokeStyle = rgba(0.25);
      ctx.lineWidth = 1.2;
      ctx.stroke();
    }

    /* ------------------------------------------------ HUD backdrop */
    _drawScanlines() {
      const ctx = this.ctx;
      ctx.save();
      ctx.globalAlpha = 0.05;
      ctx.fillStyle = "#04121f";
      for (let y = 0; y < this.viewH; y += 3) ctx.fillRect(0, y, this.viewW, 1);
      ctx.restore();
    }

    /* ------------------------------------------------------------ loop */
    _loop() {
      const now = performance.now();
      const dt = this._last ? Math.min(50, now - this._last) : 16.7;
      this._last = now;
      this.time += dt;
      if (this._bootT < 1) this._bootT = Math.min(1, this._bootT + dt * 0.00042);
      this._step(dt);
      this._draw();
      requestAnimationFrame(() => this._loop());
    }

    _draw() {
      const ctx = this.ctx, k = this.camera.k;
      ctx.clearRect(0, 0, this.viewW, this.viewH);
      ctx.save();
      ctx.translate(this.camera.x, this.camera.y);
      ctx.scale(k, k);

      const hovered = this.hover ? this.byId.get(this.hover) : null;
      const dimOthers = !!hovered;
      const pathSet = this.path ? new Set(this.path) : null;

      // arc reactor at the heart of the view
      this._drawReactor();

      // links
      for (const l of this.links) {
        const a = this.byId.get(l.source), b = this.byId.get(l.target);
        if (!a || !b) continue;
        const lit = hovered && (a === hovered || b === hovered);
        let alpha = dimOthers ? 0.10 : 0.22;
        if (lit) alpha = 0.85;
        if (pathSet && pathSet.has(l.source) && pathSet.has(l.target)) alpha = 0.95;
        ctx.strokeStyle = lit ? "#9cc6ff" : "rgba(139,152,171," + alpha + ")";
        ctx.lineWidth = (lit ? 1.6 : 1) / Math.max(1, k * 0.6);
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
      }

      // path nodes
      if (pathSet) {
        for (const id of pathSet) {
          const n = this.byId.get(id);
          if (!n) continue;
          ctx.beginPath();
          ctx.arc(n.x, n.y, n.r + 6 / k, 0, Math.PI * 2);
          ctx.strokeStyle = "rgba(255,209,102,0.9)";
          ctx.lineWidth = 1.4 / Math.max(1, k * 0.6);
          ctx.stroke();
        }
      }

      // nodes
      for (const n of this.nodes) {
        const sprite = this.sprites[n.type] || this.sprites["_"];
        let alpha = 1;
        if (dimOthers && n !== hovered && n.id !== this.focus) alpha = 0.10;
        ctx.globalAlpha = alpha;
        const spr = Math.min(3.2, n.r * 1.5 + 5);
        ctx.drawImage(sprite, n.x - spr, n.y - spr, spr * 2, spr * 2);
        ctx.globalAlpha = alpha * 0.95;
        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
        ctx.fillStyle = TYPE_COLORS[n.type] || TYPE_COLORS["uncategorized"];
        ctx.shadowBlur = 0;
        ctx.fill();
        ctx.globalAlpha = 1;
      }

      // pulse on a random link
      if (this.pulse) {
        const a = this.byId.get(this.pulse.a), b = this.byId.get(this.pulse.b);
        this.pulse.t += 0.02;
        if (this.pulse.t >= 1) { this.pulse = null; }
        else if (a && b) {
          const ease = this.pulse.t;
          const x = a.x + (b.x - a.x) * ease, y = a.y + (b.y - a.y) * ease;
          ctx.beginPath();
          ctx.arc(x, y, 4, 0, Math.PI * 2);
          ctx.fillStyle = "rgba(255,255,255,0.85)";
          ctx.fill();
          ctx.beginPath();
          ctx.arc(x, y, 8, 0, Math.PI * 2);
          ctx.strokeStyle = "rgba(255,255,255,0.35)";
          ctx.stroke();
        }
      }

      // labels: top-connected first, reject colliding boxes
      if (this.labelOn) {
        const folders = this.nodes.filter((n) => n.isFolder);
        const ranked = folders.concat(
          this.nodes.filter((n) => !n.isFolder).sort((a, b) => b.conns - a.conns)
        ).slice(0, MAX_LABELS);
        const placed = [];
        ctx.font = "600 11px Segoe UI, sans-serif";
        ctx.textBaseline = "middle";
        for (const n of ranked) {
          if (dimOthers && n !== hovered && n.id !== this.focus) continue;
          const raw = n.name.replace(/[-_]+/g, " ");
          const text = raw.length > 30 ? raw.slice(0, 28) + "…" : raw;
          const w = ctx.measureText(text).width + 10;
          const h = 16;
          const lx = n.x + n.r + 6, ly = n.y - h / 2;
          let ok = true;
          for (const p of placed) {
            if (lx < p.x + p.w && lx + w > p.x && ly < p.y + p.h && ly + h > p.y) { ok = false; break; }
          }
          if (!ok) continue;
          placed.push({ x: lx, y: ly, w, h });
          ctx.lineWidth = 3;
          ctx.strokeStyle = "rgba(5,8,12,0.65)";
          ctx.strokeText(text, lx, ly + h / 2);
          ctx.fillStyle = "#ffffff";
          ctx.fillText(text, lx, ly + h / 2);
        }
      }

      ctx.restore();
      this._drawScanlines();
    }
  }

  window.JARVISGraph = Graph;
  window.TYPE_COLORS = TYPE_COLORS;
})();
