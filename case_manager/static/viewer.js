(function () {
  const appEl = document.getElementById("app");
  const docId = appEl.dataset.doc;
  const docType = appEl.dataset.type;
  const pageCount = parseInt(appEl.dataset.pageCount, 10);
  const initialPage = parseInt(appEl.dataset.page, 10);
  const infoUrl = appEl.dataset.infoUrl;
  const renderUrlBase = appEl.dataset.renderUrlBase; // contains literal "__PAGE__"
  const annotationsAllUrl = appEl.dataset.annotationsAllUrl;
  const annotationsUrlBase = appEl.dataset.annotationsUrlBase; // contains literal "__PAGE__"
  const snippetUrlBase = appEl.dataset.snippetUrlBase; // contains literal "__PAGE__"
  const snippetsAllUrl = appEl.dataset.snippetsAllUrl;
  const snippetDeleteBase = appEl.dataset.snippetDeleteBase; // contains literal "__ID__"
  const downloadUrl = appEl.dataset.downloadUrl;
  const downloadPagesUrl = appEl.dataset.downloadPagesUrl;
  const downloadOriginalUrl = appEl.dataset.downloadOriginalUrl;
  const titleUrl = appEl.dataset.titleUrl;
  // Viewers can look at a document and its annotations but not change them
  // (the server rejects their saves with a 403).
  const mayEdit = !!appEl.dataset.canEdit;
  // Cleared while the document is locked for splitting (see splitter.js): no change is accepted then.
  let canEdit = mayEdit;

  const container = document.getElementById("viewerContainer");
  const statusMsg = document.getElementById("statusMsg");
  const titleInput = document.getElementById("titleInput");
  const snippetListEl = document.getElementById("snippetList");
  const snippetsHeading = document.getElementById("snippetsHeading");
  const colorPicker = document.getElementById("colorPicker");
  const colorBtn = document.getElementById("colorBtn");
  const colorPopover = document.getElementById("colorPopover");
  const colorCurrent = document.getElementById("colorCurrent");
  const selectColorSwatch = PageNumberPalette.mount(
    document.getElementById("annotationColorPalette"),
    (c) => { setColor(c); setColorPopoverOpen(false); });
  function setColor(c) {
    colorPicker.value = c;
    colorCurrent.style.background = c;
    selectColorSwatch(c);
  }
  function setColorPopoverOpen(open) {
    colorPopover.hidden = !open;
    colorBtn.setAttribute("aria-expanded", open);
  }
  colorBtn.addEventListener("click", () => setColorPopoverOpen(colorPopover.hidden));
  document.addEventListener("mousedown", (e) => {
    if (!colorPopover.hidden && !colorPopover.contains(e.target) && !colorBtn.contains(e.target)) setColorPopoverOpen(false);
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") setColorPopoverOpen(false); });
  setColor(colorPicker.value);
  const pageInput = document.getElementById("pageInput");
  const modeHint = document.getElementById("modeHint");
  const prevLink = document.getElementById("prevLink");
  const nextLink = document.getElementById("nextLink");
  const continuousToggle = document.getElementById("continuousToggle");
  const textLayerBtn = document.getElementById("textLayerBtn");
  const textUrlBase = appEl.dataset.textUrlBase;
  let textShown = false; // "Show text"
  let blocksShown = false; // "Show blocks"; never both
  const blocksBtn = document.getElementById("blocksBtn");
  let hits = []; // search matches, {page, boxes}; hitIndex is the one gone to
  let hitIndex = -1;
  const measureCtx = document.createElement("canvas").getContext("2d");

  const BLACKOUT_COLOR = "#000000";
  // Page images are rendered by the server. BASE_DPI is the resolution of the whole-page picture; when the
  // pages are zoomed in far enough that it would look soft, the part of a page on screen is fetched again
  // at a higher resolution (see updateHiRes). The drawing canvas is kept at CANVAS_BASE_DPI, and raised
  // only for the pages on screen, so a long document does not hold a huge bitmap for every page.
  const BASE_DPI = 220;
  const CANVAS_BASE_DPI = 150;
  const CANVAS_MAX_DPI = 300;
  const HI_MAX_DPI = 600;
  const HI_GRID = 32; // regions are fetched on a 1/32-of-a-page grid, so nearby scrolls reuse cached ones
  const MIN_ZOOM = 0.5;
  const MAX_ZOOM = 6;
  let zoom = 1; // 1 = the page fills the width of the viewer
  let hiTimer = null; // pending updateHiRes
  const CONTINUOUS_PREF_KEY = "annotator:continuousView";

  const HINTS = {
    null: 'Click an annotation to select it, then press Delete or right-click to remove it (right-click works in any mode)',
    rect: "Drag to draw a rectangle",
    freehand: "Drag to draw a freehand line",
    blackout: "Drag to black out sensitive information",
    snippet: "Drag to extract a rectangular snippet",
    text: "Drag to draw a text box (or click to place one), then type; click a text box to edit it. Font and size: File > Page setup",
  };

  let mode = null; // null = idle/select mode; otherwise "rect" | "freehand" | "snippet" | "text" | "blackout"
  // On unless the person has switched it off before.
  let continuousMode = localStorage.getItem(CONTINUOUS_PREF_KEY) !== "0";
  let currentPage = initialPage; // "active" page: scrollspy-tracked in continuous mode
  let selected = null; // { controller, index } | null
  let allSnippets = [];
  let pageDims = []; // 0-indexed, {width, height} in PDF points, from /info

  const pageState = new Map(); // pageNum -> { annotations, annotationSnippetIds, dirty }
  const mounted = new Map(); // pageNum -> controller, only for currently-mounted pages

  function getState(pageNum) {
    if (!pageState.has(pageNum)) {
      pageState.set(pageNum, { annotations: [], annotationSnippetIds: [], dirty: false });
    }
    return pageState.get(pageNum);
  }

  function setStatus(msg, isError) {
    statusMsg.textContent = msg || "";
    statusMsg.style.color = isError ? "#c0392b" : "#2a7a2a";
    if (msg) {
      setTimeout(() => {
        if (statusMsg.textContent === msg) statusMsg.textContent = "";
      }, 3000);
    }
  }

  // ---- mode buttons (shared across all mounted pages) ----
  function setMode(newMode) {
    mode = newMode;
    document.querySelectorAll(".mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === (newMode === null ? "select" : newMode));
    });
    const cursor = newMode === null ? "default" : "crosshair";
    for (const controller of mounted.values()) {
      controller.canvas.style.cursor = cursor;
      controller.passThrough();
      // Only a page with a shape half-drawn needs resetting and repainting; redrawing every page
      // made the tool buttons take a second to respond in a long document.
      if (controller.liveRect || controller.currentStroke || controller.drawing) {
        controller.liveRect = null;
        controller.currentStroke = null;
        controller.drawing = false;
        controller.redraw();
      }
    }
    modeHint.textContent = HINTS[newMode] || "";
  }

  // ---- File menu ----
  const fileMenuBtn = document.getElementById("fileMenuBtn");
  const fileMenuDropdown = document.getElementById("fileMenuDropdown");
  fileMenuBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    fileMenuDropdown.classList.toggle("open");
  });
  document.addEventListener("click", () => fileMenuDropdown.classList.remove("open"));

  // ---- Page setup: font and size for new text boxes ----
  const pageSetupModal = document.getElementById("pageSetupModal");
  const textFontSelect = document.getElementById("textFontSelect");
  const textSizeInput = document.getElementById("textSizeInput");
  const pageSetupError = document.getElementById("pageSetupError");
  document.getElementById("pageSetupBtn").addEventListener("click", () => {
    textFontSelect.value = textSettings.font;
    textSizeInput.value = textSettings.size;
    pageSetupError.style.display = "none";
    pageSetupModal.classList.add("open");
  });
  const closePageSetup = () => pageSetupModal.classList.remove("open");
  document.getElementById("pageSetupCancel").addEventListener("click", closePageSetup);
  pageSetupModal.addEventListener("click", (e) => {
    if (e.target === pageSetupModal) closePageSetup();
  });
  document.getElementById("pageSetupApply").addEventListener("click", () => {
    const size = Number(textSizeInput.value);
    if (!Number.isFinite(size) || size < 4 || size > 72) {
      pageSetupError.textContent = "Enter a font size between 4 and 72pt.";
      pageSetupError.style.display = "block";
      return;
    }
    textSettings = { font: textFontSelect.value, size };
    try { localStorage.setItem(TEXT_SETTINGS_KEY, JSON.stringify(textSettings)); } catch (e) {}
    closePageSetup();
  });

  document.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const isActive = btn.classList.contains("active");
      // The Select (hand) tool is the idle mode, so it is what "no tool" means.
      setMode(isActive || btn.dataset.mode === "select" ? null : btn.dataset.mode);
    });
  });

  // ---- quarter turns (degrees clockwise: 0, 90, 180, 270), all on fractions of a page ----
  // A page can be turned on screen to read sideways print (see turnView). That is only a way of looking
  // at it: annotations stay in the coordinates of the page as it is, and as it prints.
  function turnPoint(x, y, deg) {
    if (deg % 360 === 90) return [1 - y, x];
    if (deg % 360 === 180) return [1 - x, 1 - y];
    if (deg % 360 === 270) return [y, 1 - x];
    return [x, y];
  }

  function turnRect(r, deg) {
    const [ax, ay] = turnPoint(r.x, r.y, deg);
    const [bx, by] = turnPoint(r.x + r.w, r.y + r.h, deg);
    const sideways = deg % 180 !== 0;
    return { x: Math.min(ax, bx), y: Math.min(ay, by), w: sideways ? r.h : r.w, h: sideways ? r.w : r.h };
  }

  function turnEdges(e, deg) {
    const sides = [e.t, e.r, e.b, e.l];
    const k = (deg % 360) / 90;
    const [t, r, b, l] = sides.map((_, i) => sides[(i + 4 - k) % 4]);
    return { t, r, b, l };
  }

  // ---- pure geometry/drawing helpers, parametrized so every page's canvas can share them ----
  function clientToFrac(canvas, clientX, clientY) {
    const rect = canvas.getBoundingClientRect(); // of the page as it looks, turned or not
    let x = (clientX - rect.left) / rect.width;
    let y = (clientY - rect.top) / rect.height;
    x = Math.min(1, Math.max(0, x));
    y = Math.min(1, Math.max(0, y));
    return turnPoint(x, y, 360 - (canvas.turn || 0));
  }

  function distToSegment(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const lenSq = dx * dx + dy * dy;
    let t = lenSq === 0 ? 0 : ((px - x1) * dx + (py - y1) * dy) / lenSq;
    t = Math.max(0, Math.min(1, t));
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
  }

  function freehandBoundsFrac(a) {
    let x0 = Infinity,
      y0 = Infinity,
      x1 = -Infinity,
      y1 = -Infinity;
    for (const [px, py] of a.points) {
      if (px < x0) x0 = px;
      if (py < y0) y0 = py;
      if (px > x1) x1 = px;
      if (py > y1) y1 = py;
    }
    return { x0, y0, x1, y1 };
  }

  // returns the index of the topmost annotation under (xFrac, yFrac), or -1
  function hitTestAnnotations(canvas, annotations, xFrac, yFrac) {
    const tol = Math.max(10, canvas.width * 0.008);
    const px = xFrac * canvas.width;
    const py = yFrac * canvas.height;
    for (let i = annotations.length - 1; i >= 0; i--) {
      const a = annotations[i];
      if (a.kind === "blackout") {
        const rx = a.x * canvas.width;
        const ry = a.y * canvas.height;
        if (px >= rx && px <= rx + a.w * canvas.width && py >= ry && py <= ry + a.h * canvas.height) return i;
      } else if (a.kind === "rect") {
        const rx = a.x * canvas.width;
        const ry = a.y * canvas.height;
        const rw = a.w * canvas.width;
        const rh = a.h * canvas.height;
        const corners = [
          [rx, ry],
          [rx + rw, ry],
          [rx + rw, ry + rh],
          [rx, ry + rh],
        ];
        let onEdge = false;
        for (let c = 0; c < 4; c++) {
          const [x1, y1] = corners[c];
          const [x2, y2] = corners[(c + 1) % 4];
          if (distToSegment(px, py, x1, y1, x2, y2) <= tol) {
            onEdge = true;
            break;
          }
        }
        if (onEdge) return i;
      } else if (a.kind === "text") {
        const rx = a.x * canvas.width;
        const ry = a.y * canvas.height;
        if (px >= rx - tol && px <= rx + a.w * canvas.width + tol && py >= ry - tol && py <= ry + a.h * canvas.height + tol) return i;
      } else if (a.kind === "freehand") {
        const pts = a.points;
        for (let j = 0; j < pts.length - 1; j++) {
          const x1 = pts[j][0] * canvas.width;
          const y1 = pts[j][1] * canvas.height;
          const x2 = pts[j + 1][0] * canvas.width;
          const y2 = pts[j + 1][1] * canvas.height;
          if (distToSegment(px, py, x1, y1, x2, y2) <= tol) return i;
        }
      }
    }
    return -1;
  }

  function drawSelectionHighlight(ctx, canvas, a) {
    ctx.save();
    ctx.strokeStyle = "#2266dd";
    ctx.setLineDash([7, 5]);
    ctx.lineWidth = 2;
    const pad = 6;
    let rect = null;
    if (a.kind === "rect" || a.kind === "text" || a.kind === "blackout") {
      const rx = a.x * canvas.width;
      const ry = a.y * canvas.height;
      rect = [rx - pad, ry - pad, a.w * canvas.width + pad * 2, a.h * canvas.height + pad * 2];
    } else if (a.kind === "freehand") {
      const b = freehandBoundsFrac(a);
      const rx = b.x0 * canvas.width;
      const ry = b.y0 * canvas.height;
      rect = [rx - pad, ry - pad, (b.x1 - b.x0) * canvas.width + pad * 2, (b.y1 - b.y0) * canvas.height + pad * 2];
    }
    if (rect) ctx.strokeRect(...rect);
    ctx.restore();
    return rect;
  }

  function drawBlackout(ctx, canvas, a) {
    ctx.fillStyle = a.color;
    ctx.fillRect(a.x * canvas.width, a.y * canvas.height, a.w * canvas.width, a.h * canvas.height);
  }

  function drawRect(ctx, canvas, a) {
    ctx.strokeStyle = a.color;
    ctx.lineWidth = Math.max(2, canvas.width * 0.0025);
    ctx.strokeRect(a.x * canvas.width, a.y * canvas.height, a.w * canvas.width, a.h * canvas.height);
  }

  function drawFreehand(ctx, canvas, a) {
    const pts = a.points;
    if (pts.length < 2) return;
    ctx.strokeStyle = a.color;
    ctx.lineWidth = Math.max(2, canvas.width * 0.0025);
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.beginPath();
    const p0x = pts[0][0] * canvas.width;
    const p0y = pts[0][1] * canvas.height;
    ctx.moveTo(p0x, p0y);
    for (let i = 1; i < pts.length - 1; i++) {
      const cx = pts[i][0] * canvas.width;
      const cy = pts[i][1] * canvas.height;
      const nx = pts[i + 1][0] * canvas.width;
      const ny = pts[i + 1][1] * canvas.height;
      const mx = (cx + nx) / 2;
      const my = (cy + ny) / 2;
      ctx.quadraticCurveTo(cx, cy, mx, my);
    }
    const last = pts[pts.length - 1];
    ctx.lineTo(last[0] * canvas.width, last[1] * canvas.height);
    ctx.stroke();
  }

  // ---- text-box annotations ----
  // Sizes are in PDF points and the box padding / line height match app.py's
  // TEXT_ANNOTATION_* constants, so the exported PDF wraps like the canvas does.
  const TEXT_FONT_STACKS = {
    Helvetica: "Helvetica, Arial, sans-serif",
    Times: '"Times New Roman", Times, serif',
    Courier: '"Courier New", Courier, monospace',
  };
  const TEXT_LINE_HEIGHT = 1.2;
  const TEXT_PAD_PT = 3;
  const TEXT_SETTINGS_KEY = "annotator:textSettings";
  let textSettings = { font: "Helvetica", size: 12 };
  try {
    const saved = JSON.parse(localStorage.getItem(TEXT_SETTINGS_KEY));
    if (saved && TEXT_FONT_STACKS[saved.font] && saved.size >= 4 && saved.size <= 72) {
      textSettings = { font: saved.font, size: saved.size };
    }
  } catch (e) {}

  function pageWidthPt(pageNum) {
    const d = pageDims[pageNum - 1];
    return d ? d.width : 595;
  }

  // A text box written while its page was turned keeps the direction it was written in: a.rot, in
  // degrees clockwise on the page. Its "frame" is the box as seen with the text upright.
  const textFrame = (a) => turnRect(a, 360 - (a.rot || 0));
  function setTextFrame(a, frame) {
    const { x, y, w, h } = turnRect(frame, a.rot || 0);
    Object.assign(a, { x, y, w, h });
  }
  // The frame's width and height in the units of a page that is width x height.
  function textBoxSize(a, width, height) {
    return (a.rot || 0) % 180 ? [a.h * height, a.w * width] : [a.w * width, a.h * height];
  }

  // Word-wraps a.text to the box width; needH is the height (fraction of the frame's page) the text needs.
  function textLayout(ctx, canvas, a, pageW) {
    const scale = canvas.width / pageW;
    const fontPx = a.size * scale;
    const pad = TEXT_PAD_PT * scale;
    ctx.font = `${fontPx}px ${TEXT_FONT_STACKS[a.font] || TEXT_FONT_STACKS.Helvetica}`;
    const maxW = Math.max(1, textBoxSize(a, canvas.width, canvas.height)[0] - 2 * pad);
    const lines = [];
    for (const para of String(a.text).split("\n")) {
      let line = "";
      for (const word of para.split(" ")) {
        const trial = line ? line + " " + word : word;
        if (ctx.measureText(trial).width <= maxW) {
          line = trial;
          continue;
        }
        if (line) lines.push(line);
        let chunk = "";
        for (const ch of word) {
          if (chunk && ctx.measureText(chunk + ch).width > maxW) {
            lines.push(chunk);
            chunk = ch;
          } else {
            chunk += ch;
          }
        }
        line = chunk;
      }
      lines.push(line);
    }
    const lineH = fontPx * TEXT_LINE_HEIGHT;
    const pageH = (a.rot || 0) % 180 ? canvas.width : canvas.height;
    return { lines, fontPx, lineH, pad, needH: (lines.length * lineH + 2 * pad) / pageH };
  }

  // Text boxes only ever grow downwards to fit their text.
  function ensureTextHeight(ctx, canvas, a, pageW) {
    const need = textLayout(ctx, canvas, a, pageW).needH;
    const frame = textFrame(a);
    if (frame.h < need) setTextFrame(a, { ...frame, h: need });
  }

  function drawText(ctx, canvas, a, pageW, skipText) {
    ctx.strokeStyle = a.color;
    ctx.lineWidth = Math.max(1, canvas.width * 0.00125);
    const rx = a.x * canvas.width;
    const ry = a.y * canvas.height;
    ctx.strokeRect(rx, ry, a.w * canvas.width, a.h * canvas.height);
    if (skipText) return;
    const L = textLayout(ctx, canvas, a, pageW);
    ctx.fillStyle = a.color;
    ctx.textBaseline = "alphabetic";
    const [boxW, boxH] = textBoxSize(a, canvas.width, canvas.height);
    ctx.save();
    ctx.translate(rx + (a.w * canvas.width) / 2, ry + (a.h * canvas.height) / 2);
    ctx.rotate(((a.rot || 0) * Math.PI) / 180);
    L.lines.forEach((line, i) => {
      ctx.fillText(line, -boxW / 2 + L.pad, -boxH / 2 + L.pad + i * L.lineH + (L.lineH - L.fontPx) / 2 + L.fontPx * 0.8);
    });
    ctx.restore();
  }

  // Which edges of a text box (in canvas px) the point is on; none set = the body.
  function textEdgeHit(canvas, a, px, py) {
    const rx = a.x * canvas.width;
    const ry = a.y * canvas.height;
    const rw = a.w * canvas.width;
    const rh = a.h * canvas.height;
    const e = Math.min(Math.max(10, canvas.width * 0.008), Math.min(rw, rh) / 3);
    return {
      l: Math.abs(px - rx) <= e,
      r: Math.abs(px - (rx + rw)) <= e,
      t: Math.abs(py - ry) <= e,
      b: Math.abs(py - (ry + rh)) <= e,
    };
  }

  function textEdgeCursor(e) {
    if ((e.l && e.t) || (e.r && e.b)) return "nwse-resize";
    if ((e.r && e.t) || (e.l && e.b)) return "nesw-resize";
    if (e.l || e.r) return "ew-resize";
    if (e.t || e.b) return "ns-resize";
    return "move";
  }

  // ---- light smoothing applied to a finished freehand stroke ----
  function smoothPoints(points, windowSize) {
    if (points.length <= 2) return points;
    const out = [];
    for (let i = 0; i < points.length; i++) {
      let sx = 0,
        sy = 0,
        n = 0;
      for (let j = Math.max(0, i - windowSize); j <= Math.min(points.length - 1, i + windowSize); j++) {
        sx += points[j][0];
        sy += points[j][1];
        n++;
      }
      out.push([sx / n, sy / n]);
    }
    return out;
  }

  function boundsToPaddedRect(canvas, x0, y0, x1, y1, padPx) {
    const padX = padPx / canvas.width;
    const padY = padPx / canvas.height;
    const x = Math.max(0, x0 - padX);
    const y = Math.max(0, y0 - padY);
    const x1c = Math.min(1, x1 + padX);
    const y1c = Math.min(1, y1 + padY);
    return { x, y, w: x1c - x, h: y1c - y };
  }

  // ---- per-page controller: owns one page's DOM (wrap/img/canvas) and drawing state ----
  function buildController(pageNum) {
    const state = getState(pageNum);

    const wrap = document.createElement("div");
    wrap.className = "page-wrap";
    wrap.dataset.page = String(pageNum);

    const label = document.createElement("div");
    label.className = "page-label";
    label.textContent = "Page " + pageNum;

    const img = document.createElement("img");
    img.alt = `Page ${pageNum} of ${docId}`;

    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d");
    canvas.turn = state.turn || 0;

    // The page itself (picture, drawing and text editor): turned as one when the view is.
    const sheet = document.createElement("div");
    sheet.className = "page-sheet";

    const deleteIcon = document.createElement("button");
    deleteIcon.type = "button";
    deleteIcon.className = "annotation-delete-icon";
    deleteIcon.title = "Delete annotation";
    deleteIcon.setAttribute("aria-label", "Delete annotation");
    deleteIcon.innerHTML = "&#10005;";
    deleteIcon.style.display = "none";
    deleteIcon.addEventListener("pointerdown", (e) => e.stopPropagation());
    deleteIcon.addEventListener("click", (e) => {
      e.stopPropagation();
      deleteSelected();
    });
    canvas.style.cursor = mode === null ? "default" : "crosshair";

    wrap.appendChild(label);
    sheet.appendChild(img);
    sheet.appendChild(canvas);
    wrap.appendChild(sheet);
    wrap.appendChild(deleteIcon);

    const controller = {
      pageNum,
      wrap,
      img,
      canvas,
      ctx,
      state,
      drawing: false,
      textLayer: null,
      blockLayer: null,
      startFrac: null,
      currentStroke: null,
      liveRect: null,
      drag: null, // move/resize of a text box: { a, edges, startX, startY, orig, moved }
      editing: null, // the text annotation being typed into, if any
    };

    function redraw() {
      // A page with nothing drawn on it (and nothing to wipe) is left alone: clearing a page-sized
      // canvas costs real time and memory, and a 500-page document has 500 of them.
      const ink = state.annotations.length > 0 || !!controller.liveRect || !!controller.currentStroke;
      if (ink || controller.inked) ctx.clearRect(0, 0, canvas.width, canvas.height);
      controller.inked = ink;
      for (const a of state.annotations) {
        if (a.kind === "rect") drawRect(ctx, canvas, a);
        else if (a.kind === "blackout") drawBlackout(ctx, canvas, a);
        else if (a.kind === "freehand") drawFreehand(ctx, canvas, a);
        else if (a.kind === "text") drawText(ctx, canvas, a, pageWidthPt(pageNum), controller.editing === a);
      }
      let selRect = null;
      if (selected && selected.controller === controller && state.annotations[selected.index]) {
        selRect = drawSelectionHighlight(ctx, canvas, state.annotations[selected.index]);
      }
      if (selRect) {
        // Floating delete icon at the dotted box's top-right corner (CSS px, not canvas px).
        const sideways = canvas.turn % 180 !== 0;
        const viewW = sideways ? canvas.clientHeight : canvas.clientWidth;
        const viewH = sideways ? canvas.clientWidth : canvas.clientHeight;
        const box = turnRect({ x: selRect[0] / canvas.width, y: selRect[1] / canvas.height,
          w: selRect[2] / canvas.width, h: selRect[3] / canvas.height }, canvas.turn);
        const size = 22;
        const left = Math.min(Math.max((box.x + box.w) * viewW - size / 2, 0), viewW - size);
        const top = Math.max(box.y * viewH - size - 2, 0);
        deleteIcon.style.left = left + "px";
        deleteIcon.style.top = top + "px";
        deleteIcon.style.display = "block";
      } else {
        deleteIcon.style.display = "none";
      }
      if (controller.liveRect) drawRect(ctx, canvas, controller.liveRect);
      if (controller.currentStroke) drawFreehand(ctx, canvas, controller.currentStroke);
      updateAnnNavButtons();
    }
    controller.redraw = redraw;

    function layout() {
      const dims = pageDims[pageNum - 1];
      if (!dims) return;
      const targetW = Math.max(100, container.clientWidth - 40) * zoom;
      const turn = canvas.turn;
      const sideways = turn % 180 !== 0;
      const targetH = targetW * (sideways ? dims.width / dims.height : dims.height / dims.width);
      wrap.style.width = targetW + "px";
      wrap.style.height = targetH + "px";
      // The sheet keeps the page's own shape and is turned about its centre to fill the wrap.
      const sheetW = sideways ? targetH : targetW;
      const sheetH = sideways ? targetW : targetH;
      sheet.style.width = canvas.style.width = sheetW + "px";
      sheet.style.height = canvas.style.height = sheetH + "px";
      sheet.style.left = (targetW - sheetW) / 2 + "px";
      sheet.style.top = (targetH - sheetH) / 2 + "px";
      sheet.style.transform = turn ? `rotate(${turn}deg)` : "";
      scaleTextLayer();
      scaleBlockLayer();
      if (controller.editing) positionEditor();
    }
    controller.layout = layout;

    // ---- the text layer ("Show text"): fetched when first wanted, shown under the annotation canvas ----
    function scaleTextLayer() {
      const d = pageDims[pageNum - 1];
      if (controller.textLayer && d) controller.textLayer.style.transform = `scale(${parseFloat(sheet.style.width) / d.width})`;
    }
    // While the text is shown, the Select tool lets the mouse through the canvas to the text, except over an annotation.
    controller.passThrough = (over) => {
      canvas.style.pointerEvents = (textShown || blocksShown) && mode === null && !over ? "none" : "";
    };
    const overAnnotation = (e) => {
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      return hitTestAnnotations(canvas, state.annotations, x, y) >= 0;
    };
    sheet.addEventListener("pointermove", (e) => {
      if ((textShown || blocksShown) && mode === null && !e.buttons) controller.passThrough(overAnnotation(e));
    });
    sheet.addEventListener("pointerdown", (e) => {
      if (!(textShown || blocksShown) || mode !== null || e.target === canvas || e.target.tagName === "TEXTAREA") return;
      setCurrentPage(pageNum);
      if (selected) { // a click beside the annotations unselects, as it does with the text hidden
        const was = selected.controller;
        selected = null;
        was.redraw();
      }
    });

    // ---- "Show blocks": the text in boxes, one of which can be brought to the front ----
    function scaleBlockLayer() {
      const d = pageDims[pageNum - 1];
      if (controller.blockLayer && d) controller.blockLayer.style.transform = `scale(${parseFloat(sheet.style.width) / d.width})`;
    }

    // The largest type, up to 12pt, at which the block's text fits its box (below 3pt it scrolls instead).
    function fitText(box) {
      let low = 3, high = 12;
      for (let i = 0; i < 7; i++) {
        const mid = (low + high) / 2;
        box.style.fontSize = mid + "px";
        if (box.scrollHeight <= box.clientHeight && box.scrollWidth <= box.clientWidth) low = mid;
        else high = mid;
      }
      box.style.fontSize = low + "px";
    }

    let blocksWanted = false;
    controller.showBlocks = async () => {
      controller.passThrough();
      if (!blocksShown) {
        if (controller.blockLayer) controller.blockLayer.hidden = true;
        return;
      }
      if (controller.blockLayer) {
        controller.blockLayer.hidden = false;
        return;
      }
      const d = pageDims[pageNum - 1];
      if (blocksWanted || !d) return;
      blocksWanted = true;
      try {
        const res = await fetch(appEl.dataset.blocksUrlBase.replace("/0?", `/${pageNum}?`));
        if (!res.ok) throw new Error(res.status);
        const blocks = await res.json();
        const layer = document.createElement("div");
        layer.className = "text-layer block-layer";
        layer.style.width = d.width + "px";
        layer.style.height = d.height + "px";
        const boxes = blocks.map((b) => {
          const box = document.createElement("div");
          box.className = "text-block";
          box.tabIndex = 0;
          box.textContent = b.text;
          box.title = b.kind.replace(/([a-z])([A-Z])/g, "$1 $2");
          Object.assign(box.style, { left: b.x * d.width + "px", top: b.y * d.height + "px", width: b.w * d.width + "px", height: b.h * d.height + "px" });
          box.addEventListener("keydown", (e) => {
            if (e.key === "Escape") box.blur();
            if (e.key === "Delete" || e.key === "Backspace") e.stopPropagation(); // not the selected annotation
          });
          layer.appendChild(box);
          return box;
        });
        sheet.insertBefore(layer, sheet.querySelector(".search-hit") || canvas);
        controller.blockLayer = layer;
        scaleBlockLayer();
        boxes.forEach(fitText); // measured while shown
        layer.hidden = !blocksShown;
        if (!blocks.length && blocksShown && pageNum === currentPage) setStatus("This page has no text to show", true);
      } catch (err) {
        setStatus("Could not load the text of page " + pageNum, true);
      }
      blocksWanted = false;
    };

    // Search matches on this page.
    controller.markHits = () => {
      sheet.querySelectorAll(".search-hit").forEach((el) => el.remove());
      hits.forEach((hit, i) => {
        if (hit.page !== pageNum) return;
        for (const box of hit.boxes) {
          const mark = document.createElement("div");
          mark.className = i === hitIndex ? "search-hit current" : "search-hit";
          Object.assign(mark.style, { left: box.x * 100 + "%", top: box.y * 100 + "%", width: box.w * 100 + "%", height: box.h * 100 + "%" });
          sheet.insertBefore(mark, canvas);
        }
      });
    };

    let textWanted = false;
    controller.showText = async () => {
      if (!textShown) {
        if (controller.textLayer) controller.textLayer.hidden = true;
        controller.passThrough();
        return;
      }
      controller.passThrough();
      if (controller.textLayer) {
        controller.textLayer.hidden = false;
        return;
      }
      const d = pageDims[pageNum - 1];
      if (textWanted || !d) return;
      textWanted = true;
      try {
        const get = async (base) => {
          const res = await fetch(base.replace("/0?", `/${pageNum}?`));
          if (!res.ok) throw new Error(res.status);
          return res.json();
        };
        // OCR's own blocks read much better than the lines of the text layer, so where a page has them their text
        // is shown, laid out as in "Show blocks" but without the boxes. (Only they have a "kind".)
        const blocks = await get(appEl.dataset.blocksUrlBase);
        const ocrBlocks = blocks.some((b) => b.kind);
        const runs = ocrBlocks ? [] : await get(textUrlBase);
        const layer = document.createElement("div");
        layer.className = "text-layer";
        layer.style.width = d.width + "px"; // one CSS px per PDF point, then scaled to the page's size on screen
        layer.style.height = d.height + "px";
        for (const r of runs) {
          const sideways = r.rot % 180 !== 0;
          const length = sideways ? r.h * d.height : r.w * d.width;
          const size = sideways ? r.w * d.width : r.h * d.height;
          measureCtx.font = "100px sans-serif";
          const natural = (measureCtx.measureText(r.t).width * size) / 100;
          const span = document.createElement("span");
          span.textContent = r.t;
          span.style.fontSize = size + "px";
          span.style.left = (r.x + r.w / 2) * d.width - natural / 2 + "px";
          span.style.top = (r.y + r.h / 2) * d.height - size / 2 + "px";
          span.style.transform = `rotate(${r.rot}deg) scaleX(${natural ? length / natural : 1})`;
          layer.appendChild(span);
        }
        const boxes = (ocrBlocks ? blocks : []).map((b) => {
          const box = document.createElement("div");
          box.className = "plain-block";
          const words = document.createElement("span"); // the white backing goes behind the words only
          words.textContent = b.text;
          box.appendChild(words);
          Object.assign(box.style, { left: b.x * d.width + "px", top: b.y * d.height + "px", width: b.w * d.width + "px", height: b.h * d.height + "px" });
          layer.appendChild(box);
          return box;
        });
        sheet.insertBefore(layer, sheet.querySelector(".search-hit") || canvas);
        controller.textLayer = layer;
        scaleTextLayer();
        boxes.forEach(fitText); // measured while shown
        layer.hidden = !textShown;
        if (!runs.length && !boxes.length && textShown && pageNum === currentPage) setStatus("This page has no text to show", true);
      } catch (err) {
        setStatus("Could not load the text of page " + pageNum, true);
      }
      textWanted = false;
    };

    // The bitmap the annotations are drawn on, sized for `dpi` (all drawing is in fractions of it).
    controller.canvasDpi = 0;
    controller.setCanvasDpi = (dpi) => {
      const d = pageDims[pageNum - 1];
      if (!d || controller.canvasDpi === dpi) return;
      controller.canvasDpi = dpi;
      canvas.width = Math.round((d.width * dpi) / 72);
      canvas.height = Math.round((d.height * dpi) / 72);
      redraw();
    };
    img.addEventListener("load", () => {
      if (pageDims[pageNum - 1]) {
        controller.setCanvasDpi(CANVAS_BASE_DPI);
      } else {
        canvas.width = Math.round((img.naturalWidth * CANVAS_BASE_DPI) / BASE_DPI);
        canvas.height = Math.round((img.naturalHeight * CANVAS_BASE_DPI) / BASE_DPI);
      }
      layout();
      redraw();
      scheduleHiRes(0);
    });

    // A sharper picture of the part of the page on screen, laid over the whole-page image while zoomed in.
    let hiImg = null;
    let hiCur = null; // { dpi, x0, y0, x1, y1 } of what hiImg shows
    let hiToken = 0;
    controller.setHiRes = (want, vis) => {
      if (!want) {
        hiToken++;
        hiCur = null;
        if (hiImg) {
          hiImg.remove();
          hiImg = null;
        }
        return;
      }
      if (hiCur && hiCur.dpi >= want.dpi && hiCur.x0 <= vis.x0 && hiCur.y0 <= vis.y0 && hiCur.x1 >= vis.x1 && hiCur.y1 >= vis.y1) return;
      const f = (v) => v.toFixed(5);
      const url = renderUrlBase.replace("__PAGE__", pageNum) +
        `&dpi=${want.dpi}&clip=${f(want.x0)},${f(want.y0)},${f(want.x1 - want.x0)},${f(want.y1 - want.y0)}`;
      const token = ++hiToken;
      const loader = new Image();
      loader.onload = () => {
        if (token !== hiToken) return; // a newer request, or back to the plain page, replaced this one
        if (!hiImg) {
          hiImg = document.createElement("img");
          hiImg.className = "hires";
          hiImg.alt = "";
          hiImg.draggable = false;
          sheet.insertBefore(hiImg, sheet.querySelector(".text-layer, .block-layer, .search-hit") || canvas);
        }
        hiImg.src = url;
        hiImg.style.left = want.x0 * 100 + "%";
        hiImg.style.top = want.y0 * 100 + "%";
        hiImg.style.width = (want.x1 - want.x0) * 100 + "%";
        hiImg.style.height = (want.y1 - want.y0) * 100 + "%";
        hiCur = want;
      };
      loader.src = url;
    };
    // The image is fetched only while the page is near the viewport (see imageObserver), and
    // through a small queue (see pumpImages): the server renders one page at a time and keeps
    // rendering requests the browser has already cancelled, so firing a request for every page
    // scrolled past made the page you stop on wait behind all of them.
    const imgUrl = renderUrlBase.replace("__PAGE__", pageNum) + "&dpi=" + BASE_DPI;
    controller.imgState = "idle"; // idle | pending | loading | done
    controller.startImage = () => {
      controller.imgState = "loading";
      img.src = imgUrl;
    };
    // Show an image the background loader has already fetched, without a second request.
    controller.startImageFromBlob = (blob) => {
      controller.imgState = "loading";
      controller.blobUrl = URL.createObjectURL(blob);
      img.src = controller.blobUrl;
    };
    controller.wantImage = (want) => {
      controller.near = want;
      if (want && textShown) controller.showText();
      if (want && blocksShown) controller.showBlocks();
      if (want && controller.imgState === "idle") {
        controller.imgState = "pending";
        pendingImages.add(controller);
        pumpImages();
      } else if (!want) {
        if (controller.imgState === "pending") {
          controller.imgState = "idle";
          pendingImages.delete(controller);
        }
        // A load already started is left to finish: cancelling it saves the server nothing (it
        // finishes the render anyway, one page at a time), so scrolling past many pages used to
        // leave it rendering hundreds of pages nobody wanted, with the page you stopped on queued
        // behind them.
      }
    };
    const imageSettled = (ok) => {
      if (controller.imgState !== "loading") return;
      controller.imgState = ok ? "done" : "idle";
      if (ok) bgMark(pageNum);
      if (controller.blobUrl) {
        URL.revokeObjectURL(controller.blobUrl);
        controller.blobUrl = null;
      }
      imagesInFlight = Math.max(0, imagesInFlight - 1); // a remount may have reset the count already
      pumpImages();
    };
    img.addEventListener("load", () => imageSettled(true));
    img.addEventListener("error", () => imageSettled(false));

    // ---- text box editing: a textarea laid over the box while typing ----
    function positionEditor() {
      const a = controller.editing;
      const ta = controller.editor;
      const scale = (canvas.clientWidth / pageWidthPt(pageNum));
      const [boxW, boxH] = textBoxSize(a, canvas.clientWidth, canvas.clientHeight);
      ta.style.left = (a.x + a.w / 2) * canvas.clientWidth - boxW / 2 + "px";
      ta.style.top = (a.y + a.h / 2) * canvas.clientHeight - boxH / 2 + "px";
      ta.style.width = boxW + "px";
      ta.style.height = boxH + "px";
      ta.style.transform = a.rot ? `rotate(${a.rot}deg)` : "";
      ta.style.padding = TEXT_PAD_PT * scale + "px";
      ta.style.fontSize = a.size * scale + "px";
      ta.style.fontFamily = TEXT_FONT_STACKS[a.font] || TEXT_FONT_STACKS.Helvetica;
      ta.style.color = a.color;
    }

    function startEdit(a, isNew) {
      if (controller.editing) commitEdit();
      const ta = document.createElement("textarea");
      ta.className = "text-annotation-editor";
      ta.value = a.text;
      ta.spellcheck = false;
      controller.editing = a;
      controller.editor = ta;
      controller.editingNew = isNew;
      controller.editOrigText = a.text;
      sheet.appendChild(ta);
      positionEditor();
      ta.addEventListener("pointerdown", (e) => e.stopPropagation());
      ta.addEventListener("input", () => {
        a.text = ta.value;
        ensureTextHeight(ctx, canvas, a, pageWidthPt(pageNum));
        positionEditor();
        redraw();
      });
      ta.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          ta.blur();
        }
      });
      ta.addEventListener("blur", commitEdit);
      redraw();
      ta.focus();
    }

    function commitEdit() {
      const a = controller.editing;
      if (!a) return;
      const ta = controller.editor;
      const isNew = controller.editingNew;
      controller.editing = null;
      controller.editor = null;
      if (ta.isConnected) ta.remove();
      if (!a.text.trim()) {
        const i = state.annotations.indexOf(a);
        if (i >= 0) {
          state.annotations.splice(i, 1);
          state.annotationSnippetIds.splice(i, 1);
        }
        selected = null;
        updateAnnotatedPagesBtn();
        redraw();
        if (!isNew) {
          state.dirty = true;
          saveAfterRemoval(controller);
        }
        return;
      }
      redraw();
      if (isNew || a.text !== controller.editOrigText) {
        state.dirty = true;
        updateAnnotatedPagesBtn();
        saveAfterAddition(controller, isNew ? undefined : "Text saved");
      }
    }

    function createTextBox(r) {
      const seen = turnRect(r, canvas.turn); // the box as it was dragged on screen
      const click = seen.w < 0.01 || seen.h < 0.01;
      const w = click ? 0.25 : seen.w;
      const a = {
        kind: "text",
        color: colorPicker.value,
        ...turnRect({ x: Math.min(seen.x, 1 - w), y: seen.y, w, h: click ? 0 : seen.h }, 360 - canvas.turn),
        ...(canvas.turn ? { rot: 360 - canvas.turn } : {}), // so that it reads upright as written
        text: "",
        font: textSettings.font,
        size: textSettings.size,
      };
      ensureTextHeight(ctx, canvas, a, pageWidthPt(pageNum));
      state.annotations.push(a);
      state.annotationSnippetIds.push(null); // text boxes never get a snippet
      selected = { controller, index: state.annotations.length - 1 };
      startEdit(a, true);
    }

    function applyTextDrag(e) {
      const d = controller.drag;
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      const dx = x - d.startX;
      const dy = y - d.startY;
      if (!d.moved && Math.hypot(dx * canvas.width, dy * canvas.height) < 3) return;
      d.moved = true;
      const a = d.a;
      const o = d.orig;
      const ed = d.edges;
      if (!(ed.l || ed.r || ed.t || ed.b)) {
        a.x = Math.min(Math.max(o.x + dx, 0), 1 - o.w);
        a.y = Math.min(Math.max(o.y + dy, 0), 1 - o.h);
      } else {
        let x0 = o.x, x1 = o.x + o.w, y0 = o.y, y1 = o.y + o.h;
        const minW = a.kind === "text" ? 0.03 : 0.005;
        if (ed.l) x0 = Math.min(o.x + dx, x1 - minW);
        if (ed.r) x1 = Math.max(o.x + o.w + dx, x0 + minW);
        if (ed.t) y0 = Math.min(o.y + dy, y1 - 0.01);
        if (ed.b) y1 = Math.max(o.y + o.h + dy, y0 + 0.01);
        x0 = Math.max(0, x0);
        x1 = Math.min(1, x1);
        y0 = Math.max(0, y0);
        y1 = Math.min(1, y1);
        a.x = x0;
        a.w = x1 - x0;
        a.y = y0;
        a.h = y1 - y0;
        // The box can't shrink below its text; dragging the top edge keeps the bottom anchored.
        if (a.kind === "text") {
          const need = textLayout(ctx, canvas, a, pageWidthPt(pageNum)).needH;
          const frame = textFrame(a);
          if (frame.h < need) {
            const e = turnEdges(ed, 360 - (a.rot || 0));
            if (e.t && !e.b) frame.y = Math.max(0, frame.y + frame.h - need);
            frame.h = need;
            setTextFrame(a, frame);
          }
        }
      }
      redraw();
    }

    async function finishRect() {
      const r = controller.liveRect;
      controller.liveRect = null;
      controller.drawing = false;
      if (mode === "text") {
        if (r) createTextBox(r);
        return;
      }
      if (mode === "blackout") {
        if (!r || r.w < 0.002 || r.h < 0.002) {
          redraw();
          return;
        }
        r.kind = "blackout";
        r.color = BLACKOUT_COLOR;
        state.annotations.push(r);
        state.annotationSnippetIds.push(null); // blackouts never get a snippet
        state.dirty = true;
        updateAnnotatedPagesBtn();
        redraw();
        await saveAfterAddition(controller);
        return;
      }
      if (!r || r.w < 0.002 || r.h < 0.002) {
        redraw();
        return;
      }
      if (mode === "rect") {
        state.annotations.push(r);
        const idx = state.annotationSnippetIds.push(null) - 1;
        state.dirty = true;
        updateAnnotatedPagesBtn();
        redraw();
        const snippet = await createSnippet(controller, boundsToPaddedRect(canvas, r.x, r.y, r.x + r.w, r.y + r.h, 5));
        if (snippet && state.annotationSnippetIds.length > idx) state.annotationSnippetIds[idx] = snippet.id;
        await saveAfterAddition(controller);
      } else if (mode === "snippet") {
        redraw();
        await createSnippet(controller, r);
      }
    }

    async function finishFreehand() {
      const s = controller.currentStroke;
      controller.currentStroke = null;
      controller.drawing = false;
      if (!s || s.points.length < 2) {
        redraw();
        return;
      }
      s.points = smoothPoints(s.points, 2);
      state.annotations.push(s);
      state.annotationSnippetIds.push(null);
      state.dirty = true;
      updateAnnotatedPagesBtn();
      redraw();
      await saveAfterAddition(controller);
    }

    // The topmost text box under the pointer, which the Text tool edits rather than drawing a new one over it.
    function textAt(e) {
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      return state.annotations.findLast((a) => a.kind === "text" && hitTestAnnotations(canvas, [a], x, y) === 0) || null;
    }

    canvas.addEventListener("pointerdown", (e) => {
      if (!canEdit || e.button !== 0) return; // left/primary button only; right-click is handled via contextmenu
      setCurrentPage(pageNum);
      if (mode === "text") {
        controller.editClick = textAt(e);
        if (controller.editClick) {
          canvas.setPointerCapture(e.pointerId);
          return; // opened on release: opened now, the press itself would take the focus off the editor
        }
      }
      if (mode === null) {
        const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
        const idx = hitTestAnnotations(canvas, state.annotations, x, y);
        selected = idx >= 0 ? { controller, index: idx } : null;
        const a = idx >= 0 ? state.annotations[idx] : null;
        const rectEdges = a && a.kind === "rect" ? textEdgeHit(canvas, a, x * canvas.width, y * canvas.height) : null;
        if (a && (a.kind === "text" || (rectEdges && (rectEdges.l || rectEdges.r || rectEdges.t || rectEdges.b)))) {
          canvas.setPointerCapture(e.pointerId);
          controller.drag = {
            a,
            index: idx,
            edges: rectEdges || textEdgeHit(canvas, a, x * canvas.width, y * canvas.height),
            startX: x,
            startY: y,
            orig: { x: a.x, y: a.y, w: a.w, h: a.h },
            moved: false,
          };
        }
        redraw();
        return;
      }
      selected = null;
      canvas.setPointerCapture(e.pointerId);
      controller.drawing = true;
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      if (mode === "rect" || mode === "snippet" || mode === "text" || mode === "blackout") {
        controller.startFrac = [x, y];
        controller.liveRect = { kind: "rect", color: mode === "snippet" ? "#2266dd" : mode === "blackout" ? BLACKOUT_COLOR : colorPicker.value, x, y, w: 0, h: 0 };
      } else if (mode === "freehand") {
        controller.currentStroke = { kind: "freehand", color: colorPicker.value, points: [[x, y]] };
      }
    });

    canvas.addEventListener("pointermove", (e) => {
      if (controller.drag) {
        applyTextDrag(e);
        return;
      }
      if (!controller.drawing) {
        if (mode === "text" && canEdit) {
          const a = textAt(e);
          // An I-beam, lying the way the writing runs on screen.
          canvas.style.cursor = !a ? "crosshair" : ((a.rot || 0) + canvas.turn) % 180 ? "vertical-text" : "text";
        }
        if (mode === null) {
          const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
          const idx = hitTestAnnotations(canvas, state.annotations, x, y);
          const a = idx >= 0 ? state.annotations[idx] : null;
          const rectEdges = a && a.kind === "rect" ? textEdgeHit(canvas, a, x * canvas.width, y * canvas.height) : null;
          canvas.style.cursor =
            a && a.kind === "text"
              ? textEdgeCursor(turnEdges(textEdgeHit(canvas, a, x * canvas.width, y * canvas.height), canvas.turn))
              : rectEdges && (rectEdges.l || rectEdges.r || rectEdges.t || rectEdges.b)
                ? textEdgeCursor(turnEdges(rectEdges, canvas.turn))
                : idx >= 0 ? "pointer" : "default";
        }
        return;
      }
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      if (controller.liveRect) {
        controller.liveRect.x = Math.min(controller.startFrac[0], x);
        controller.liveRect.y = Math.min(controller.startFrac[1], y);
        controller.liveRect.w = Math.abs(x - controller.startFrac[0]);
        controller.liveRect.h = Math.abs(y - controller.startFrac[1]);
        redraw();
      } else if (controller.currentStroke) {
        const pts = controller.currentStroke.points;
        const last = pts[pts.length - 1];
        if (Math.hypot(x - last[0], y - last[1]) > 0.0015) {
          pts.push([x, y]);
          redraw();
        }
      }
    });

    canvas.addEventListener("pointerup", () => {
      if (controller.editClick) {
        const a = controller.editClick;
        controller.editClick = null;
        const index = state.annotations.indexOf(a); // closing another box's editor may have removed one
        if (index >= 0) {
          selected = { controller, index };
          startEdit(a, false);
        }
        return;
      }
      if (controller.drag) {
        const d = controller.drag;
        controller.drag = null;
        redraw();
        if (d.moved && d.a.kind === "rect") {
          state.dirty = true;
          resizeRectSnippet(controller, d);
        } else if (d.moved) {
          state.dirty = true;
          saveAfterAddition(controller, "Text box saved");
        }
        return;
      }
      if (!controller.drawing) return;
      if (mode === "rect" || mode === "snippet" || mode === "text" || mode === "blackout") finishRect();
      else if (mode === "freehand") {
        finishFreehand(); // takes the stroke off the controller before it first waits
        if (snippetsStale) showSnippets();
      }
    });
    canvas.addEventListener("dblclick", (e) => {
      if (!canEdit || mode !== null) return;
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      const idx = hitTestAnnotations(canvas, state.annotations, x, y);
      const a = idx >= 0 ? state.annotations[idx] : null;
      if (a && a.kind === "text") {
        selected = { controller, index: idx };
        startEdit(a, false);
      }
    });
    canvas.addEventListener("pointercancel", () => {
      controller.editClick = null;
      if (controller.drag) Object.assign(controller.drag.a, controller.drag.orig);
      controller.drag = null;
      controller.liveRect = null;
      controller.currentStroke = null;
      controller.drawing = false;
      redraw();
      if (snippetsStale) showSnippets();
    });

    canvas.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      if (!canEdit) return;
      setCurrentPage(pageNum);
      const [x, y] = clientToFrac(canvas, e.clientX, e.clientY);
      const idx = hitTestAnnotations(canvas, state.annotations, x, y);
      selected = idx >= 0 ? { controller, index: idx } : null;
      redraw();
      if (idx >= 0) {
        showContextMenu(e.clientX, e.clientY);
      } else {
        hideContextMenu();
      }
    });

    controller.turnBy = (deg) => {
      canvas.turn = state.turn = (canvas.turn + deg) % 360;
      layout();
      redraw();
    };

    controller.undo = function () {
      if (!state.annotations.length) return;
      const own = state.annotations.findLastIndex((a) => !a.author || a.author === "you" || a.author === "unknown");
      if (own < 0) return;
      state.annotations.splice(own, 1);
      const [snippetId] = state.annotationSnippetIds.splice(own, 1);
      if (selected && selected.controller === controller) selected = null;
      state.dirty = true;
      updateAnnotatedPagesBtn();
      redraw();
      (async () => {
        if (snippetId) await deleteSnippet(snippetId);
        await saveAfterRemoval(controller);
      })();
    };

    controller.clearAll = async function () {
      if (!state.annotations.length) return;
      const idsToDelete = state.annotationSnippetIds.filter(Boolean);
      state.annotations = [];
      state.annotationSnippetIds = [];
      if (selected && selected.controller === controller) selected = null;
      state.dirty = true;
      updateAnnotatedPagesBtn();
      redraw();
      for (const id of idsToDelete) {
        await deleteSnippet(id);
      }
      await saveAfterRemoval(controller);
    };

    return controller;
  }

  // ---- mounting: which pages are actually rendered as DOM right now ----
  function mountPages(desiredPageNums) {
    for (const controller of mounted.values()) {
      pageObserver.unobserve(controller.wrap);
      imageObserver.unobserve(controller.wrap);
    }
    mounted.clear();
    pendingImages.clear();
    imagesInFlight = 0;
    container.innerHTML = "";
    selected = null; // ephemeral UI state; not worth preserving across a remount
    for (const p of desiredPageNums) {
      const controller = buildController(p);
      mounted.set(p, controller);
      container.appendChild(controller.wrap);
      pageObserver.observe(controller.wrap);
      imageObserver.observe(controller.wrap);
      controller.layout();
      controller.markHits();
    }
    updateCurrentPageHighlight();
  }

  function applyMode() {
    appEl.classList.toggle("continuous", continuousMode);
    const desired = continuousMode ? Array.from({ length: pageCount }, (_, i) => i + 1) : [currentPage];
    mountPages(desired);
    if (continuousMode) {
      const controller = mounted.get(currentPage);
      if (controller) controller.wrap.scrollIntoView({ block: "start" });
    }
    renderSnippetSidebar();
    snippetsHeading.textContent = continuousMode ? "Snippets" : "Snippets on this page";
  }

  // "Show text" and "Show blocks" are two views of the same text, so only one is on at a time.
  function setTextViews(text, blocks) {
    textShown = text;
    blocksShown = blocks;
    textLayerBtn.setAttribute("aria-pressed", String(text));
    textLayerBtn.textContent = text ? "Hide text" : "Show text";
    blocksBtn.setAttribute("aria-pressed", String(blocks));
    blocksBtn.textContent = blocks ? "Hide blocks" : "Show blocks";
    // Pages off screen fetch theirs when they are scrolled near (see wantImage).
    for (const controller of mounted.values()) {
      if (!text || controller.near || controller.textLayer) controller.showText();
      if (!blocks || controller.near || controller.blockLayer) controller.showBlocks();
      controller.passThrough();
    }
  }
  textLayerBtn.addEventListener("click", () => setTextViews(!textShown, false));
  blocksBtn.addEventListener("click", () => setTextViews(false, !blocksShown));

  continuousToggle.checked = continuousMode;
  continuousToggle.addEventListener("change", () => {
    continuousMode = continuousToggle.checked;
    localStorage.setItem(CONTINUOUS_PREF_KEY, continuousMode ? "1" : "0");
    applyMode();
  });

  // ---- "active page": where Undo/Clear apply, and what the sidebar/page indicator track ----
  function setCurrentPage(p) {
    if (p === currentPage) return;
    currentPage = p;
    updateCurrentPageHighlight();
  }

  function updateCurrentPageHighlight() {
    pageInput.value = currentPage;
    for (const [p, controller] of mounted) {
      controller.wrap.classList.toggle("current-page", p === currentPage);
    }
    updateSnippetGroupHighlight();
    updateTurnButtons();
  }

  // ---- Prev/Next Annotation: order = page ascending, then creation order within the page
  // (annotations are appended per page, so array order is oldest-first) ----
  const prevAnnBtn = document.getElementById("prevAnnBtn");
  const nextAnnBtn = document.getElementById("nextAnnBtn");
  let annNavKey = "";

  const authorFilter = document.getElementById("annAuthorFilter");
  const authorLabel = document.getElementById("annAuthor");
  authorFilter.addEventListener("change", () => {
    selected = null;
    for (const [, controller] of mounted) controller.redraw();
  });

  // Who made an annotation; one drawn here and not yet saved is the user's own.
  const authorOf = (a) => a.author || "you";
  const stepped = (a) => !authorFilter.value || authorOf(a) === authorFilter.value;

  function annotatedPages() {
    const pages = [];
    for (const [p, st] of pageState) if (st.annotations.some(stepped)) pages.push(p);
    return pages.sort((a, b) => a - b);
  }

  // The list of authors (shown once someone else has annotated) and who made the selected annotation.
  function updateAuthors() {
    const authors = new Set();
    for (const [, st] of pageState) for (const a of st.annotations) authors.add(authorOf(a));
    const names = [...authors].sort();
    const key = names.join("\n");
    if (authorFilter.dataset.key !== key) {
      const chosen = authorFilter.value;
      authorFilter.dataset.key = key;
      authorFilter.replaceChildren(new Option("Annotations by anyone", ""), ...names.map((n) => new Option("By " + n, n)));
      authorFilter.value = names.includes(chosen) ? chosen : "";
    }
    authorFilter.hidden = !names.some((n) => n !== "you");
    const a = selected && selected.controller.state.annotations[selected.index];
    let text = "";
    if (a) {
      const when = (t) => (t ? " on " + new Date(t).toLocaleString() : "");
      text = a.by === undefined && a.author === "unknown" ? "Author not recorded (made before this was kept)"
        : "By " + authorOf(a) + when(a.at);
      if (a.editor) text += ", changed by " + a.editor + when(a.editedAt);
      if (a.by === "ai" && a.note) text += ": “" + a.note + "”";
    }
    if (authorLabel.textContent !== text) authorLabel.textContent = text;
  }

  function updateAnnNavButtons() {
    updateAuthors();
    const any = annotatedPages().length > 0;
    const key = !any ? "none" : selected ? "sel" : "first";
    if (key === annNavKey) return;
    annNavKey = key;
    prevAnnBtn.hidden = nextAnnBtn.hidden = key === "none";
    if (key === "first") {
      prevAnnBtn.textContent = "< First annotation";
      prevAnnBtn.title = "Select the first annotation in the document";
      nextAnnBtn.textContent = "Last annotation >";
      nextAnnBtn.title = "Select the last annotation in the document";
    } else {
      prevAnnBtn.textContent = "< Prev Annotation";
      prevAnnBtn.title = "Select the previous annotation (by page, then oldest first)";
      nextAnnBtn.textContent = "Next Annotation >";
      nextAnnBtn.title = "Select the next annotation (by page, then oldest first)";
    }
  }

  // Selects the annotation `aid` on page `p`; false if it isn't there (yet: they load after the page opens).
  function showAnnotation(p, aid) {
    const index = getState(p).annotations.findIndex((a) => a.aid === aid);
    if (index < 0) return false;
    selectAnnotation(p, index);
    return true;
  }

  function selectAnnotation(p, index) {
    if (!mounted.has(p)) { // single-page mode: switch the shown page in place
      showPageInPlace(p);
    } else {
      setCurrentPage(p);
    }
    const controller = mounted.get(p);
    selected = { controller, index };
    controller.redraw();
    const icon = controller.wrap.querySelector(".annotation-delete-icon");
    (icon && icon.style.display !== "none" ? icon : controller.wrap).scrollIntoView({ block: icon ? "center" : "start" });
  }

  // Single-page mode: shows page `p` without reloading, keeping the URL and the Prev/Next links in step.
  function showPageInPlace(p) {
    currentPage = p;
    applyMode();
    const url = new URL(window.location.href);
    url.searchParams.set("page", p);
    history.replaceState(null, "", url);
    prevLink.href = `?doc=${encodeURIComponent(docId)}&type=${encodeURIComponent(docType)}&page=${Math.max(1, p - 1)}`;
    nextLink.href = `?doc=${encodeURIComponent(docId)}&type=${encodeURIComponent(docType)}&page=${Math.min(pageCount, p + 1)}`;
  }

  // Shows page `p` in whichever display mode is on: scrolls to it in continuous mode, switches to it in page-wise mode.
  function goToPage(p) {
    p = Math.min(Math.max(1, p), pageCount);
    if (continuousMode) scrollToPage(p);
    else if (p !== currentPage) showPageInPlace(p);
  }

  function stepAnnotation(dir) {
    if (authorFilter.value) return stepAuthor(dir);
    const pages = annotatedPages();
    if (!pages.length) return;
    let pi, idx;
    if (!selected) {
      pi = dir > 0 ? 0 : pages.length - 1;
      idx = dir > 0 ? 0 : getState(pages[pi]).annotations.length - 1;
    } else {
      pi = pages.indexOf(selected.controller.pageNum);
      idx = selected.index + dir;
      const n = pi >= 0 ? getState(pages[pi]).annotations.length : 0;
      if (pi < 0) { pi = 0; idx = 0; }
      else if (idx >= n) { pi = (pi + 1) % pages.length; idx = 0; }
      else if (idx < 0) { pi = (pi - 1 + pages.length) % pages.length; idx = getState(pages[pi]).annotations.length - 1; }
    }
    selectAnnotation(pages[pi], idx);
  }
  // Prev / Next among the chosen author's annotations.
  function stepAuthor(dir) {
    const all = [];
    for (const p of annotatedPages()) {
      getState(p).annotations.forEach((a, i) => { if (stepped(a)) all.push([p, i]); });
    }
    if (!all.length) return;
    let at = dir > 0 ? 0 : all.length - 1;
    if (selected) {
      const here = [selected.controller.pageNum, selected.index];
      const after = ([p, i]) => p > here[0] || (p === here[0] && i > here[1]);
      const before = ([p, i]) => p < here[0] || (p === here[0] && i < here[1]);
      at = dir > 0 ? all.findIndex(after) : all.findLastIndex(before);
      if (at < 0) at = dir > 0 ? 0 : all.length - 1;
    }
    selectAnnotation(...all[at]);
  }

  prevAnnBtn.addEventListener("click", () => stepAnnotation(selected ? -1 : 1)); // unselected: "First"
  nextAnnBtn.addEventListener("click", () => stepAnnotation(selected ? 1 : -1)); // unselected: "Last"

  function activeController() {
    if (selected) return selected.controller;
    return mounted.get(currentPage) || null;
  }

  // ---- scrollspy: track which mounted page is most visible, only matters in continuous mode ----
  const visibleRatios = new Map();
  const pageObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const p = parseInt(entry.target.dataset.page, 10);
        if (entry.isIntersecting) visibleRatios.set(p, entry.intersectionRatio);
        else visibleRatios.delete(p);
      }
      if (!continuousMode || !visibleRatios.size) return;
      let best = null,
        bestRatio = 0;
      for (const [p, ratio] of visibleRatios) {
        if (ratio > bestRatio) {
          bestRatio = ratio;
          best = p;
        }
      }
      if (best !== null) setCurrentPage(best);
    },
    { root: container, threshold: [0, 0.1, 0.25, 0.5, 0.75, 1] }
  );

  // Fetch page images only for pages within about two screens of the visible area. Created
  // with the other observers; mountPages (above) only runs after this file has finished loading.
  const pendingImages = new Set();
  let imagesInFlight = 0;
  const MAX_IMAGES_IN_FLIGHT = 3;
  // Foreground loads start only once scrolling has paused briefly, so pages flown past on the way
  // to the one you stop at are never requested at all.
  const FG_SETTLE_MS = 150;
  let lastScrollAt = 0;
  let fgTimer = null;
  function pumpImages() {
    if (pendingImages.size && performance.now() - lastScrollAt < FG_SETTLE_MS) {
      clearTimeout(fgTimer);
      fgTimer = setTimeout(pumpImages, FG_SETTLE_MS);
      return;
    }
    while (imagesInFlight < MAX_IMAGES_IN_FLIGHT && pendingImages.size) {
      const cr = container.getBoundingClientRect();
      const mid = cr.top + cr.height / 2;
      let best = null,
        bestDist = Infinity;
      for (const c of pendingImages) {
        const r = c.wrap.getBoundingClientRect();
        const d = Math.abs(r.top + r.height / 2 - mid);
        if (d < bestDist) {
          bestDist = d;
          best = c;
        }
      }
      pendingImages.delete(best);
      imagesInFlight++;
      best.startImage();
    }
    bgSchedule();
  }

  // ---- background loading of the pages nobody has asked for yet ----
  // Fetch the document's remaining page images one at a time (into the browser's HTTP cache, and
  // onto the page when it is mounted), starting as soon as the viewer has nothing of its own to
  // load. Scrolling does not interrupt it: it yields only when the viewer wants a page itself (one
  // pending or loading), so the page being looked at always goes first, and carries on once the
  // viewer is idle again. Only one request runs at a time because the server renders one page at a
  // time and finishes renders the browser has cancelled. Leaving the document (or hiding the tab)
  // stops it.
  const bgDone = new Set(); // pages already fetched (here or by the viewer) or that failed
  const loadProgress = document.getElementById("loadProgress");
  const loadProgressBar = document.getElementById("loadProgressBar");
  const loadProgressText = document.getElementById("loadProgressText");
  // Shown only while pages are still arriving; hidden once every page has been fetched.
  function bgMark(p) {
    bgDone.add(p);
    const n = bgDone.size;
    loadProgress.hidden = n >= pageCount;
    loadProgressBar.value = n / pageCount;
    loadProgressText.textContent = `Loading ${n}/${pageCount}`;
  }
  let bgTimer = null;
  let bgAbort = null;
  let bgStopped = false;
  function bgNextPage() {
    let best = null,
      bestScore = Infinity;
    for (let p = 1; p <= pageCount; p++) {
      if (bgDone.has(p)) continue;
      const mc = mounted.get(p);
      if (mc && mc.imgState !== "idle") continue; // the viewer has it, or is getting it
      const score = Math.abs(p - currentPage) + (p < currentPage ? 0.5 : 0); // nearest first, ahead of behind
      if (score < bestScore) {
        bestScore = score;
        best = p;
      }
    }
    return best;
  }
  // Activity only stops a *new* background request from starting. One already in flight is left to
  // finish: aborting it saves the server nothing (it completes the render regardless) and loses a
  // page that would otherwise be cached. At most one page's render is therefore ever ahead of you.
  function bgPause() {
    clearTimeout(bgTimer);
    bgTimer = null;
  }
  function bgAbortNow() {
    bgPause();
    if (bgAbort) {
      bgAbort.abort();
      bgAbort = null;
    }
  }
  function bgSchedule() {
    if (bgStopped || document.hidden) return;
    clearTimeout(bgTimer);
    bgTimer = setTimeout(bgStep, 0);
  }
  async function bgStep() {
    bgTimer = null;
    if (bgStopped || document.hidden || bgAbort) return;
    if (imagesInFlight || pendingImages.size) return; // the viewer is busy; pumpImages reschedules when it is done
    const p = bgNextPage();
    if (p === null) return;
    const ctrl = new AbortController();
    bgAbort = ctrl;
    try {
      const res = await fetch(renderUrlBase.replace("__PAGE__", p) + "&dpi=" + BASE_DPI, { signal: ctrl.signal });
      const blob = res.ok ? await res.blob() : null; // read it all so the browser stores it
      bgMark(p); // also on an error status: don't retry in a loop
      // If the page is mounted (continuous view) and nothing else has started it, display it now
      // from the fetched bytes, so it is already there when the reader scrolls to it.
      const mc = mounted.get(p);
      if (blob && mc && mc.imgState === "idle" && mc.startImageFromBlob) {
        imagesInFlight++;
        mc.startImageFromBlob(blob);
      }
    } catch (e) {
      if (e.name === "AbortError") return; // activity paused us; the next quiet moment resumes
      bgMark(p);
    }
    if (bgAbort === ctrl) bgAbort = null;
    bgSchedule();
  }
  container.addEventListener("scroll", () => (lastScrollAt = performance.now()), { passive: true });
  document.addEventListener("visibilitychange", () => (document.hidden ? bgPause() : bgSchedule()));
  window.addEventListener("pagehide", () => {
    bgStopped = true;
    bgAbortNow();
  });

  const imageObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const controller = mounted.get(parseInt(entry.target.dataset.page, 10));
        if (controller && controller.wantImage) controller.wantImage(entry.isIntersecting);
      }
    },
    { root: container, rootMargin: "100% 0px 100% 0px" }
  );

  function scrollToPage(p) {
    p = Math.min(Math.max(1, p), pageCount);
    const controller = mounted.get(p);
    if (controller) {
      controller.wrap.scrollIntoView({ block: "start", behavior: "smooth" });
      setCurrentPage(p);
    }
  }

  // ---- layout: always fill the available width; height follows page aspect ratio ----
  function layoutAll() {
    for (const controller of mounted.values()) controller.layout();
    scheduleHiRes();
  }

  // ---- zoom: buttons, Ctrl +/-/0, trackpad pinch (a Ctrl+wheel in Chrome and Firefox, gesture events in
  // Safari) and two-finger touch pinch. The browser's own page zoom is suppressed for these, so the
  // title bar and toolbar stay put and only the pages grow. ----
  const zoomResetBtn = document.getElementById("zoomResetBtn");
  const zoomInBtn = document.getElementById("zoomInBtn");
  const zoomOutBtn = document.getElementById("zoomOutBtn");
  let zoomAnchor = null; // where, in the viewer, the zoom is centred
  let zoomQueued = false;
  let zoomTarget = 1;

  // The page under (or nearest to) a point, and where in it the point is, as fractions of the page.
  function pageAt(clientX, clientY) {
    let best = null;
    let bestDist = Infinity;
    for (const c of mounted.values()) {
      const r = c.wrap.getBoundingClientRect();
      const dist = clientY < r.top ? r.top - clientY : clientY > r.bottom ? clientY - r.bottom : 0;
      if (dist < bestDist) {
        bestDist = dist;
        best = { c, fx: r.width ? (clientX - r.left) / r.width : 0, fy: r.height ? (clientY - r.top) / r.height : 0 };
        if (dist === 0) break;
      }
    }
    return best;
  }

  function applyZoom() {
    zoomQueued = false;
    const z = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, zoomTarget));
    zoomTarget = z;
    if (z === zoom) return;
    const cr = container.getBoundingClientRect();
    const ax = zoomAnchor ? zoomAnchor.x : cr.left + cr.width / 2;
    const ay = zoomAnchor ? zoomAnchor.y : cr.top + cr.height / 2;
    const at = pageAt(ax, ay);
    zoom = z;
    for (const c of mounted.values()) c.layout();
    if (at) { // keep the spot under the pointer where it was
      const r = at.c.wrap.getBoundingClientRect();
      container.scrollLeft += r.left + at.fx * r.width - ax;
      container.scrollTop += r.top + at.fy * r.height - ay;
    }
    zoomResetBtn.textContent = Math.round(zoom * 100) + "%";
    zoomOutBtn.disabled = zoom <= MIN_ZOOM;
    zoomInBtn.disabled = zoom >= MAX_ZOOM;
    scheduleHiRes();
  }
  function zoomTo(z, anchor) {
    zoomTarget = z;
    zoomAnchor = anchor || null;
    if (!zoomQueued) {
      zoomQueued = true;
      requestAnimationFrame(applyZoom);
    }
  }
  const ZOOM_STEP = 1.25;
  zoomInBtn.addEventListener("click", () => zoomTo(Math.round(zoom * ZOOM_STEP * 100) / 100));
  zoomOutBtn.addEventListener("click", () => zoomTo(Math.round((zoom / ZOOM_STEP) * 100) / 100));
  zoomResetBtn.addEventListener("click", () => zoomTo(1));

  window.addEventListener("keydown", (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    if (e.key === "+" || e.key === "=") zoomTo(zoomTarget * ZOOM_STEP);
    else if (e.key === "-" || e.key === "_") zoomTo(zoomTarget / ZOOM_STEP);
    else if (e.key === "0") zoomTo(1);
    else return;
    e.preventDefault();
  });
  // Pinching on a trackpad arrives as wheel events with ctrlKey set (as does Ctrl + mouse wheel).
  window.addEventListener(
    "wheel",
    (e) => {
      if (!e.ctrlKey) return;
      e.preventDefault();
      const unit = e.deltaMode === 1 ? 16 : 1; // lines to pixels
      zoomTo(zoomTarget * Math.exp((-e.deltaY * unit) / 100), { x: e.clientX, y: e.clientY });
    },
    { passive: false }
  );
  // Safari reports a trackpad pinch as gesture events instead.
  let gestureBase = 1;
  window.addEventListener("gesturestart", (e) => { e.preventDefault(); gestureBase = zoomTarget; });
  window.addEventListener("gesturechange", (e) => { e.preventDefault(); zoomTo(gestureBase * e.scale, { x: e.clientX, y: e.clientY }); });
  window.addEventListener("gestureend", (e) => e.preventDefault());
  // Two fingers on a touch screen.
  let pinch = null;
  const touchDist = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
  container.addEventListener("touchstart", (e) => {
    if (e.touches.length === 2) pinch = { dist: touchDist(e.touches), base: zoomTarget };
  }, { passive: true });
  container.addEventListener("touchmove", (e) => {
    if (!pinch || e.touches.length !== 2) return;
    e.preventDefault();
    const t = e.touches;
    zoomTo((pinch.base * touchDist(t)) / pinch.dist, { x: (t[0].clientX + t[1].clientX) / 2, y: (t[0].clientY + t[1].clientY) / 2 });
  }, { passive: false });
  container.addEventListener("touchend", (e) => { if (e.touches.length < 2) pinch = null; }, { passive: true });

  // ---- sharper pictures while zoomed in: for each page on screen that is displayed with more pixels than
  // the whole-page image has, fetch the visible part (plus half a screen around it) at the dpi needed. ----
  function scheduleHiRes(delay = 250) {
    clearTimeout(hiTimer);
    hiTimer = setTimeout(updateHiRes, delay);
  }
  function updateHiRes() {
    const cr = container.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    for (const c of mounted.values()) {
      const r = c.wrap.getBoundingClientRect();
      const visible = r.width > 0 && r.bottom > cr.top && r.top < cr.bottom && r.right > cr.left && r.left < cr.right;
      const d = pageDims[c.pageNum - 1];
      if (!visible || !d || c.imgState !== "done") {
        c.setHiRes(null);
        c.setCanvasDpi(CANVAS_BASE_DPI);
        continue;
      }
      const turn = c.canvas.turn;
      const needDpi = (r.width * dpr * 72) / (turn % 180 ? d.height : d.width);
      c.setCanvasDpi(needDpi > CANVAS_BASE_DPI ? Math.min(CANVAS_MAX_DPI, Math.ceil(needDpi / 50) * 50) : CANVAS_BASE_DPI);
      if (needDpi <= BASE_DPI * 1.15) {
        c.setHiRes(null);
        continue;
      }
      const clamp = (v) => Math.min(1, Math.max(0, v));
      const frac = (left, top, right, bottom) => {
        const x = clamp((left - r.left) / r.width), y = clamp((top - r.top) / r.height);
        const seen = { x, y, w: clamp((right - r.left) / r.width) - x, h: clamp((bottom - r.top) / r.height) - y };
        const p = turnRect(seen, 360 - turn);
        return { x0: p.x, y0: p.y, x1: p.x + p.w, y1: p.y + p.h };
      };
      const vis = frac(cr.left, cr.top, cr.right, cr.bottom);
      const want = frac(cr.left - cr.width / 2, cr.top - cr.height / 2, cr.right + cr.width / 2, cr.bottom + cr.height / 2);
      want.x0 = Math.floor(want.x0 * HI_GRID) / HI_GRID;
      want.y0 = Math.floor(want.y0 * HI_GRID) / HI_GRID;
      want.x1 = Math.ceil(want.x1 * HI_GRID) / HI_GRID;
      want.y1 = Math.ceil(want.y1 * HI_GRID) / HI_GRID;
      want.dpi = Math.min(HI_MAX_DPI, Math.ceil(needDpi / 50) * 50);
      c.setHiRes(want, vis);
    }
  }
  container.addEventListener("scroll", () => scheduleHiRes(), { passive: true });

  // requestAnimationFrame-scheduled, not a fixed debounce, so the page tracks
  // a live window-resize drag every frame instead of waiting for it to pause
  let layoutQueued = false;
  const scheduleLayout = () => {
    if (layoutQueued) return;
    layoutQueued = true;
    requestAnimationFrame(() => {
      layoutQueued = false;
      layoutAll();
    });
  };
  window.addEventListener("resize", scheduleLayout);
  if (window.ResizeObserver) {
    new ResizeObserver(scheduleLayout).observe(container);
  }

  // ---- selection deletion (Delete/Backspace key, right-click menu) ----
  function deleteSelected() {
    if (!canEdit || !selected) return;
    const { controller, index } = selected;
    if (!controller.state.annotations[index]) return;
    controller.state.annotations.splice(index, 1);
    const [snippetId] = controller.state.annotationSnippetIds.splice(index, 1);
    selected = null;
    controller.state.dirty = true;
    updateAnnotatedPagesBtn();
    controller.redraw();
    (async () => {
      if (snippetId) await deleteSnippet(snippetId);
      await saveAfterRemoval(controller);
    })();
  }

  // The snippet cut around a rectangle: the one made with it this session, else the one on that page whose
  // crop is the rectangle padded as when it was made (found by position, since the link isn't stored).
  function snippetForRect(controller, index, canvas, r) {
    const id = controller.state.annotationSnippetIds[index];
    if (id) return allSnippets.find((s) => s.id === id) || null;
    const want = boundsToPaddedRect(canvas, r.x, r.y, r.x + r.w, r.y + r.h, 5);
    let best = null;
    let bestDiff = 0.02;
    for (const s of allSnippets) {
      if (s.page !== controller.pageNum) continue;
      const diff = Math.max(Math.abs(s.rect.x - want.x), Math.abs(s.rect.y - want.y),
        Math.abs(s.rect.w - want.w), Math.abs(s.rect.h - want.h));
      if (diff < bestDiff) { best = s; bestDiff = diff; }
    }
    return best;
  }

  // A rectangle's edge was dragged: its snippet is re-cropped to the new size (the page save re-renders it).
  async function resizeRectSnippet(controller, d) {
    try {
      const snippet = snippetForRect(controller, d.index, controller.canvas, d.orig);
      if (snippet) {
        const a = d.a;
        const rect = boundsToPaddedRect(controller.canvas, a.x, a.y, a.x + a.w, a.y + a.h, 5);
        const res = await fetch(snippetDeleteBase.replace("__ID__", encodeURIComponent(snippet.id)).replace("?", "/rect?"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(rect),
        });
        // A 404 means the snippet was deleted meanwhile: the rectangle is still resized and saved.
        if (!res.ok && res.status !== 404) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      }
      await saveAfterAddition(controller, snippet ? "Rectangle and snippet resized" : "Rectangle resized");
      await loadAllSnippets();
    } catch (e) {
      setStatus("Resize failed: " + e.message, true);
    }
  }

  // Removing an annotation saves its page right away (not just on the Save
  // button), because that is what re-renders the page's other snippets --
  // otherwise a larger snippet would keep showing the deleted annotation.
  async function saveAfterRemoval(controller) {
    try {
      const refreshed = await saveOnePage(controller.pageNum);
      if (refreshed > 0) await loadAllSnippets();
      setStatus("Annotation removed and page saved");
    } catch (e) {
      setStatus("Save failed: " + e.message, true);
    }
  }

  // Adding an annotation saves its page right away, so every other snippet
  // cut from that page is re-rendered to include the new annotation.
  async function saveAfterAddition(controller, message) {
    try {
      const refreshed = await saveOnePage(controller.pageNum);
      if (refreshed > 0) await loadAllSnippets();
      setStatus(message || "Annotation added and page saved");
    } catch (e) {
      setStatus("Save failed: " + e.message, true);
    }
  }

  window.addEventListener("keydown", (e) => {
    if (e.key !== "Delete" && e.key !== "Backspace") return;
    if (!selected) return;
    const active = document.activeElement;
    if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.isContentEditable)) return;
    e.preventDefault();
    deleteSelected();
  });

  // ---- right-click context menu (shared single element; targets whatever's currently `selected`) ----
  const contextMenu = document.createElement("div");
  contextMenu.className = "context-menu";
  contextMenu.innerHTML = '<button type="button" class="context-menu-delete">Delete annotation</button>';
  document.body.appendChild(contextMenu);

  function showContextMenu(clientX, clientY) {
    contextMenu.style.left = clientX + "px";
    contextMenu.style.top = clientY + "px";
    contextMenu.classList.add("open");
  }
  function hideContextMenu() {
    contextMenu.classList.remove("open");
  }

  contextMenu.querySelector(".context-menu-delete").addEventListener("click", () => {
    deleteSelected();
    hideContextMenu();
  });
  document.addEventListener("click", (e) => {
    if (!contextMenu.contains(e.target)) hideContextMenu();
  });
  window.addEventListener("blur", hideContextMenu);
  window.addEventListener("resize", hideContextMenu);

  // "Download annotated pages only" is only meaningful when some page has
  // annotations or snippets.
  function updateAnnotatedPagesBtn() {
    const any = allSnippets.length > 0 || Array.from(pageState.values()).some((s) => s.annotations.length > 0);
    document.getElementById("downloadPagesBtn").disabled = !any;
  }

  // ---- annotations load/save ----
  async function loadAllAnnotations() {
    try {
      const res = await fetch(annotationsAllUrl);
      const data = await res.json();
      for (const [pageKey, anns] of Object.entries(data)) {
        const p = parseInt(pageKey, 10);
        if (!Number.isFinite(p)) continue;
        const state = getState(p);
        state.annotations = Array.isArray(anns) ? anns : [];
        state.base = copyOf(state.annotations);
        state.annotationSnippetIds = state.annotations.map(() => null);
        state.dirty = false;
      }
    } catch (e) {
      console.error(e);
    }
    updateAnnotatedPagesBtn();
    updateAnnNavButtons();
  }

  async function loadInfo() {
    try {
      const res = await fetch(infoUrl);
      const data = await res.json();
      pageDims = data.pages || [];
    } catch (e) {
      console.error(e);
    }
  }

  // Several tabs, people or the AI may be annotating one page. Each save says what this tab last had from the server
  // (`base`), so that the server applies only what was done here; what it sends back is then taken on.
  const copyOf = (value) => JSON.parse(JSON.stringify(value));
  const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(8)), (b) => b.toString(16).padStart(2, "0")).join("");
  let saveCount = 0;

  const busy = (pageNum) => {
    const c = mounted.get(pageNum);
    return !!c && !!(c.editing || c.drawing || c.drag);
  };

  // Makes the page's annotations those the server has, keeping the objects this tab already holds.
  function takeOn(pageNum, list) {
    const state = getState(pageNum);
    const held = new Map(state.annotations.map((a, i) => [a.aid, [a, state.annotationSnippetIds[i]]]));
    const chosen = selected && selected.controller.pageNum === pageNum ? state.annotations[selected.index] : null;
    const snippetIds = [];
    state.annotations = list.map((theirs) => {
      const [a, snippetId] = held.get(theirs.aid) || [{}, null];
      for (const k of Object.keys(a)) delete a[k];
      snippetIds.push(snippetId);
      return Object.assign(a, copyOf(theirs));
    });
    state.annotationSnippetIds = snippetIds;
    state.base = copyOf(list);
    if (chosen) {
      const index = state.annotations.indexOf(chosen);
      selected = index < 0 ? null : { controller: selected.controller, index };
    }
    mounted.get(pageNum)?.redraw();
    updateAnnotatedPagesBtn();
    updateAnnNavButtons();
  }

  // One save of a page at a time, each building on the last.
  function saveOnePage(pageNum) {
    const state = getState(pageNum);
    const next = (state.saving || Promise.resolve()).catch(() => {}).then(() => sendPage(pageNum));
    state.saving = next;
    return next;
  }

  async function sendPage(pageNum) {
    const state = getState(pageNum);
    for (const a of state.annotations) if (!a.aid) a.aid = newId();
    const sent = copyOf(state.annotations);
    const url = annotationsUrlBase.replace("__PAGE__", pageNum);
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ annotations: sent, base: state.base || [] }),
    });
    if (!res.ok) throw new Error(await res.text());
    const saved = await res.json();
    saveCount++;
    const unchanged = JSON.stringify(state.annotations) === JSON.stringify(sent);
    if (unchanged) state.dirty = false;
    if (unchanged && !busy(pageNum)) takeOn(pageNum, saved.annotations);
    else state.base = sent; // more is being done: it goes with the next save
    relabelDocOption({ annotated: saved.annotated });
    return saved.snippets_refreshed || 0;
  }

  // Coming back to the tab, show what was done elsewhere meanwhile.
  async function refreshAnnotations() {
    if (document.hidden) return;
    const before = saveCount;
    try {
      const res = await fetch(annotationsAllUrl);
      if (!res.ok) return;
      const data = await res.json();
      if (saveCount !== before) return; // saved meanwhile: what was fetched may be older
      let changed = false;
      for (const p of new Set([...Object.keys(data).map(Number), ...pageState.keys()])) {
        const state = getState(p);
        const list = data[p] || [];
        if (state.dirty || busy(p) || JSON.stringify(state.base || []) === JSON.stringify(list)) continue;
        takeOn(p, list);
        changed = true;
      }
      if (changed) await loadAllSnippets();
    } catch (e) {
      console.error(e);
    }
  }
  document.addEventListener("visibilitychange", refreshAnnotations);
  window.addEventListener("focus", refreshAnnotations);

  const descInput = document.getElementById("descInput");
  descInput.addEventListener("change", async () => {
    try {
      const res = await fetch(appEl.dataset.descriptionUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ description: descInput.value }),
      });
      if (!res.ok) throw new Error(await res.text());
      descInput.value = (await res.json()).description;
      setStatus("Saved");
      flashSaved(descInput);
    } catch (err) {
      setStatus("Save failed: " + err.message, true);
    }
  });
  // Enter, or Ctrl/Cmd+S, saves (the blur fires "change") and leaves the box looking read-only.
  descInput.addEventListener("keydown", (e) => {
    const save = e.key === "Enter" || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s");
    if (!save) return;
    e.preventDefault();
    descInput.blur();
  });

  let titleDirty = false;
  titleInput.addEventListener("input", () => {
    titleDirty = true;
  });

  async function saveTitle() {
    const res = await fetch(titleUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: titleInput.value.trim() || docId }),
    });
    if (!res.ok) throw new Error(await res.text());
    titleDirty = false;
    relabelDocOption({ name: titleInput.value.trim() || docId }); // the drop-down names this document too
  }

  // ---- switching documents: "View" opens the one picked; it is off while that is the open one ----
  const docSwitchSelect = document.getElementById("docSwitchSelect");
  const docSwitchLink = document.getElementById("docSwitchLink");
  const ownOption = Array.from(docSwitchSelect.options).find((o) => o.value.split("|")[0] === docId);
  let ownAnnotated = !!ownOption && ownOption.textContent.startsWith("\u270e ");
  // Brings the open document's option up to date after a save, labelled as templates/_source_doc_options.html does.
  function relabelDocOption({ name, annotated }) {
    if (!ownOption) return;
    if (name !== undefined) ownOption.dataset.name = name;
    if (annotated !== undefined) ownAnnotated = annotated;
    const full = ownOption.dataset.name;
    const type = ownOption.value.split("|")[1];
    const shown = ownAnnotated ? 14 : 16;
    ownOption.textContent = `${ownAnnotated ? "\u270e " : ""}${full.slice(0, shown)}${full.length > shown ? "..." : ""} (${type})`;
    ownOption.title = `${full} (${type})${ownAnnotated ? " - has annotations" : ""}`;
  }
  function updateDocSwitchLink() {
    const [id, type] = docSwitchSelect.value.split("|");
    const other = !!id && id !== docId;
    if (other) docSwitchLink.href = `/annotations?doc=${encodeURIComponent(id)}&type=${encodeURIComponent(type)}&page=1`;
    else docSwitchLink.removeAttribute("href");
    docSwitchLink.classList.toggle("disabled", !other);
    docSwitchLink.setAttribute("aria-disabled", String(!other));
  }
  docSwitchSelect.addEventListener("change", updateDocSwitchLink);
  window.addEventListener("pageshow", () => { // coming Back, the browser may restore the earlier choice
    docSwitchSelect.selectedIndex = Array.from(docSwitchSelect.options).findIndex((o) => o.defaultSelected);
    updateDocSwitchLink();
  });
  new ResizeObserver(([entry]) => {
    const height = entry.target.offsetHeight;
    if (height) appEl.style.setProperty("--doc-switcher-height", `${height}px`);
  }).observe(docSwitchSelect.closest(".doc-switcher"));

  // Briefly highlights the title field to confirm an explicit save (mirrors
  // static/cases.js's card fields).
  function flashSaved(el) {
    el.classList.remove("save-flash");
    void el.offsetWidth; // restart the animation if it's already running
    el.classList.add("save-flash");
    el.addEventListener("animationend", () => el.classList.remove("save-flash"), { once: true });
  }

  // Pressing Enter, or Ctrl/Cmd+S while the title is focused, saves it right
  // away instead of waiting for the page-level Save button.
  titleInput.addEventListener("keydown", (e) => {
    const isSaveShortcut = e.key === "Enter" || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s");
    if (!isSaveShortcut) return;
    if (e.key !== "Enter") e.preventDefault();
    setTimeout(() => {
      if (!titleDirty) {
        flashSaved(titleInput);
        return;
      }
      saveTitle()
        .then(() => {
          setStatus("Saved");
          flashSaved(titleInput);
        })
        .catch((err) => setStatus("Save failed: " + err.message, true));
    }, 0);
  });

  // Saves every page with unsaved annotations, and the title if it was edited.
  async function saveAllDirty() {
    const dirtyPages = Array.from(pageState.entries()).filter(([, s]) => s.dirty).map(([p]) => p);
    const tasks = dirtyPages.map(saveOnePage);
    if (titleDirty) tasks.push(saveTitle());
    await Promise.all(tasks);
  }

  // What the document splitter (splitter.js) uses.
  function setLocked(locked) {
    canEdit = mayEdit && !locked;
    appEl.classList.toggle("doc-readonly", !canEdit);
    titleInput.readOnly = descInput.readOnly = !canEdit;
    document.querySelectorAll(".mode-btn, #colorBtn, #undoBtn, #clearBtn, #saveBtn, #rotateBtn, #pageSetupBtn").forEach((el) => {
      el.disabled = !canEdit;
    });
    if (!canEdit) setMode(null);
  }
  window.AnnotatorHooks = {
    docId,
    pageCount,
    getCurrentPage: () => currentPage,
    goToPage,
    saveAllDirty,
    setLocked,
    hasUnsavedChanges: () => titleDirty || Array.from(pageState.values()).some((s) => s.dirty),
    showQuote: (words, page) => showQuote(words, page), // the voice assistant's
    showAnnotation: (page, aid) => showAnnotation(page, aid),
  };

  document.getElementById("saveBtn").addEventListener("click", async () => {
    const dirtyPages = Array.from(pageState.entries())
      .filter(([, s]) => s.dirty)
      .map(([p]) => p);
    if (!dirtyPages.length && !titleDirty) {
      setStatus("Nothing to save");
      return;
    }
    try {
      const tasks = dirtyPages.map(saveOnePage);
      if (titleDirty) tasks.push(saveTitle());
      const results = await Promise.all(tasks);
      // Snippet PNGs on the saved pages were re-rendered server-side.
      if (results.some((n) => n > 0)) await loadAllSnippets();
      setStatus(dirtyPages.length > 1 ? `Saved ${dirtyPages.length} pages` : "Saved");
    } catch (e) {
      setStatus("Save failed: " + e.message, true);
    }
  });

  // Turns how the current page is shown by a quarter turn, to read sideways print. Nothing is saved or
  // sent: the page prints and downloads as it was, and the turn is forgotten when the viewer is left.
  // The view is only ever upright or a quarter turn either way: upside down is "Rotate Page 180°",
  // which changes the page itself, so the two are never confused.
  const viewTurn = (p, deg) => ((getState(p).turn || 0) + deg) % 360;
  function updateTurnButtons() {
    document.getElementById("turnLeftBtn").disabled = viewTurn(currentPage, 270) === 180;
    document.getElementById("turnRightBtn").disabled = viewTurn(currentPage, 90) === 180;
  }
  function turnView(deg) {
    const controller = mounted.get(currentPage); // the page in view, even if a note elsewhere is selected
    if (!controller || viewTurn(currentPage, deg) === 180) return;
    controller.turnBy(deg);
    updateTurnButtons();
    if (continuousMode && controller.wrap.getBoundingClientRect().top < container.getBoundingClientRect().top) {
      controller.wrap.scrollIntoView({ block: "start" });
    }
    scheduleHiRes(0);
  }
  document.getElementById("turnLeftBtn").addEventListener("click", () => turnView(270));
  document.getElementById("turnRightBtn").addEventListener("click", () => turnView(90));

  // Turns the current page upside down. Unsaved annotations are saved first, since the server turns the
  // saved ones along with the page; then the viewer reloads on the same page to show the new image.
  // The first click turns the button red ("✕ Confirm rotate 180°?", like Clear Page); a second click within
  // three seconds applies the rotation.
  const rotateBtn = document.getElementById("rotateBtn");
  const rotateLbl = rotateBtn.querySelector(".lbl");
  const rotateLabel = rotateLbl.textContent;
  const cancelRotate = () => {
    clearTimeout(rotateBtn._confirmTimer);
    rotateBtn.classList.remove("confirming");
    rotateLbl.textContent = rotateLabel;
  };
  rotateBtn.addEventListener("click", async () => {
    if (!canEdit) return;
    if (!rotateBtn.classList.contains("confirming")) {
      rotateBtn.classList.add("confirming");
      rotateLbl.textContent = "✕ Confirm rotate 180°?";
      rotateBtn._confirmTimer = setTimeout(cancelRotate, 3000);
      return;
    }
    cancelRotate();
    const page = currentPage;
    try {
      const dirtyPages = Array.from(pageState.entries()).filter(([, s]) => s.dirty).map(([p]) => p);
      await Promise.all(dirtyPages.map(saveOnePage));
      if (titleDirty) await saveTitle();
      setStatus("Rotating page…");
      const res = await fetch(`/api/doc/${encodeURIComponent(docId)}/rotate/${page}?type=${encodeURIComponent(docType)}`, { method: "POST" });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      window.location.href = `?doc=${encodeURIComponent(docId)}&type=${encodeURIComponent(docType)}&page=${page}`;
    } catch (e) {
      setStatus("Rotate failed: " + e.message, true);
    }
  });

  // ---- OCR: the server does it in the background and replaces the PDF with a searchable copy ----
  const ocrBtn = document.getElementById("ocrBtn");
  const ocrMenuBtn = document.getElementById("ocrMenuBtn");
  const ocrUrl = appEl.dataset.ocrUrl;
  const searchGroup = document.getElementById("searchGroup");

  const ocrProgress = document.getElementById("ocrProgress");
  const ocrProgressBar = document.getElementById("ocrProgressBar");
  const ocrProgressText = document.getElementById("ocrProgressText");

  function showOcrProgress(job) {
    ocrProgress.hidden = !job;
    if (!job) return;
    if (job.read) {
      ocrProgressBar.max = job.total;
      ocrProgressBar.value = job.read;
    } else {
      ocrProgressBar.removeAttribute("value"); // nothing back yet: shown as busy
    }
    const time = `${Math.floor(job.seconds / 60)}:${String(job.seconds % 60).padStart(2, "0")}`;
    ocrProgressText.textContent = `OCR: ${job.message} (${time})`;
  }

  function setOcrDisabled(disabled) {
    ocrBtn.disabled = ocrMenuBtn.disabled = disabled;
  }

  const noTextTitle = "This document has no text to show";
  const textLayerTitle = textLayerBtn.title;

  function setHasText(hasText) {
    textLayerBtn.disabled = !hasText;
    textLayerBtn.title = hasText ? textLayerTitle : noTextTitle;
  }

  // Shows the OCR button if pages are only pictures, and the search box if there is text to search.
  async function checkOcr(wasRunning) {
    let info;
    try {
      const res = await fetch(ocrUrl);
      if (!res.ok) throw new Error(res.status);
      info = await res.json();
    } catch (e) {
      if (wasRunning) setTimeout(() => checkOcr(true), 5000); // a passing network fault
      else setHasText(true); // not known: leave the button usable
      return;
    }
    searchGroup.hidden = blocksBtn.hidden = !info.has_text;
    setHasText(info.has_text);
    // Once only, even if some pages came out with no text; "redo": OCR'd before blocks were kept, so once more.
    const wanted = info.redo || (info.missing > 0 && !info.done_before);
    ocrBtn.hidden = !wanted;
    ocrBtn.textContent = info.redo ? "OCR again\u2026" : "OCR\u2026";
    if (info.redo) ocrBtn.title = "Read this document with OCR once more, from its original, to get its text blocks";
    if (info.state === "running") {
      setOcrDisabled(true);
      showOcrProgress(info);
      setTimeout(() => checkOcr(true), 2000);
      return;
    }
    showOcrProgress(null);
    const blocked = ocrBtn.dataset.blocked;
    setOcrDisabled(!!blocked || !wanted);
    if (blocked) ocrBtn.title = blocked;
    else if (info.done_before) ocrMenuBtn.title = "This document has already been OCR'd";
    else if (!info.missing) ocrMenuBtn.title = "Every page of this document already has text";
    if (!wasRunning) return;
    if (info.state === "done") {
      window.alert(info.message);
      window.location.reload(); // unsaved annotations are caught by beforeunload
    } else {
      statusMsg.textContent = info.message || "OCR stopped before finishing (the server restarted). The document is unchanged.";
      statusMsg.style.color = "#c0392b";
    }
  }

  const ocrModal = document.getElementById("ocrModal");
  ocrModal.addEventListener("keydown", (e) => e.stopPropagation()); // Delete and the like are not for the page behind

  // Resolves to true if the user chooses to proceed; Cancel and Escape do not.
  function confirmOcr() {
    ocrModal.returnValue = "";
    ocrModal.showModal();
    return new Promise((resolve) => {
      ocrModal.addEventListener("close", () => resolve(ocrModal.returnValue === "proceed"), { once: true });
    });
  }

  async function startOcr() {
    if (!(await confirmOcr())) return;
    setOcrDisabled(true);
    showOcrProgress({ message: "Starting…", seconds: 0 });
    try {
      const dirtyPages = Array.from(pageState.entries()).filter(([, s]) => s.dirty).map(([p]) => p);
      await Promise.all(dirtyPages.map(saveOnePage)); // a blackout just drawn must be on the server
      const res = await fetch(ocrUrl, { method: "POST" });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      checkOcr(true);
    } catch (e) {
      showOcrProgress(null);
      setOcrDisabled(false);
      setStatus(e.message, true);
    }
  }
  ocrBtn.addEventListener("click", startOcr);
  ocrMenuBtn.addEventListener("click", startOcr);
  checkOcr(false);

  document.getElementById("downloadPreOcrBtn").addEventListener("click", () => {
    window.location.href = appEl.dataset.downloadPreOcrUrl;
  });

  document.getElementById("downloadOcrFilesBtn").addEventListener("click", () => {
    window.location.href = appEl.dataset.downloadOcrFilesUrl;
  });

  // ---- search: the server finds the matches, and they are marked on the pages ----
  const searchInput = document.getElementById("searchInput");
  const searchCount = document.getElementById("searchCount");
  const searchPrevBtn = document.getElementById("searchPrevBtn");
  const searchNextBtn = document.getElementById("searchNextBtn");
  let searchedFor = "";
  let searchSeq = 0;

  function showHit(i) {
    hitIndex = (i + hits.length) % hits.length;
    searchCount.textContent = `${hitIndex + 1} of ${hits.length}${hits.more ? "+" : ""}`;
    const page = hits[hitIndex].page;
    if (!continuousMode && page !== currentPage) showPageInPlace(page);
    else setCurrentPage(page);
    for (const controller of mounted.values()) controller.markHits();
    const mark = mounted.get(page)?.wrap.querySelector(".search-hit.current");
    if (mark) mark.scrollIntoView({ block: "center", inline: "nearest" });
  }

  async function search() {
    const q = searchInput.value.trim();
    const seq = ++searchSeq;
    searchedFor = q;
    hits = [];
    hitIndex = -1;
    searchPrevBtn.disabled = searchNextBtn.disabled = true;
    for (const controller of mounted.values()) controller.markHits();
    searchCount.textContent = q ? "Searching…" : "";
    if (!q) return;
    try {
      const res = await fetch(`${appEl.dataset.searchUrl}&q=${encodeURIComponent(q)}`);
      if (!res.ok) throw new Error(res.status);
      const found = await res.json();
      if (seq !== searchSeq) return;
      hits = found.hits;
      hits.more = found.more;
    } catch (e) {
      if (seq === searchSeq) searchCount.textContent = "Search failed";
      searchedFor = "";
      return;
    }
    if (!hits.length) {
      searchCount.textContent = "No matches";
      return;
    }
    searchPrevBtn.disabled = searchNextBtn.disabled = false;
    const first = hits.findIndex((h) => h.page >= currentPage); // from where the reader is
    showHit(first < 0 ? 0 : first);
  }

  // Searches for `words` and shows where they are on page `page` (the first place at all if not there).
  async function showQuote(words, page) {
    if (document.getElementById("searchGroup").hidden) return false;
    searchInput.value = words;
    await search();
    const at = hits.findIndex((h) => h.page === page);
    if (at >= 0) showHit(at);
    else goToPage(page);
    return at >= 0;
  }

  searchInput.addEventListener("keydown", (e) => {
    e.stopPropagation(); // Delete and the like are for the box, not the selected annotation
    if (e.key !== "Enter") return;
    e.preventDefault();
    if (searchInput.value.trim() !== searchedFor) search();
    else if (hits.length) showHit(hitIndex + (e.shiftKey ? -1 : 1));
  });
  searchInput.addEventListener("input", () => { if (!searchInput.value) search(); });
  searchPrevBtn.addEventListener("click", () => showHit(hitIndex - 1));
  searchNextBtn.addEventListener("click", () => showHit(hitIndex + 1));

  // Unsaved annotations are saved first so they appear in the download.
  function bindAnnotatedDownload(btnId, url) {
    document.getElementById(btnId).addEventListener("click", async () => {
      const dirtyPages = Array.from(pageState.entries())
        .filter(([, s]) => s.dirty)
        .map(([p]) => p);
      if (dirtyPages.length) {
        try {
          const results = await Promise.all(dirtyPages.map(saveOnePage));
          if (results.some((n) => n > 0)) await loadAllSnippets();
          setStatus(dirtyPages.length > 1 ? `Saved ${dirtyPages.length} pages` : "Saved");
        } catch (e) {
          setStatus("Save failed, download cancelled: " + e.message, true);
          return;
        }
      }
      window.downloadWithProgress(url);
    });
  }
  bindAnnotatedDownload("downloadBtn", downloadUrl);
  bindAnnotatedDownload("downloadPagesBtn", downloadPagesUrl);
  document.getElementById("downloadOriginalBtn").addEventListener("click", () => {
    window.downloadWithProgress(downloadOriginalUrl);
  });

  document.getElementById("undoBtn").addEventListener("click", () => {
    const controller = activeController();
    if (controller) controller.undo();
  });

  const clearBtn = document.getElementById("clearBtn");
  clearBtn.addEventListener("click", async () => {
    const controller = activeController();
    if (!controller || !controller.state.annotations.length) return;
    if (!clearBtn.classList.contains("confirming")) {
      clearBtn.classList.add("confirming");
      clearBtn.querySelector(".lbl").textContent = "Confirm clear?";
      clearBtn._confirmTimer = setTimeout(() => {
        clearBtn.classList.remove("confirming");
        clearBtn.querySelector(".lbl").textContent = "Clear Page";
      }, 3000);
      return;
    }
    clearTimeout(clearBtn._confirmTimer);
    clearBtn.classList.remove("confirming");
    clearBtn.querySelector(".lbl").textContent = "Clear Page";
    await controller.clearAll();
  });

  window.addEventListener("beforeunload", (e) => {
    if (Array.from(pageState.values()).some((s) => s.dirty)) {
      e.preventDefault();
      e.returnValue = "";
    }
  });

  // ---- page navigation: full reload in single-page mode, in-page scroll in continuous mode ----
  prevLink.addEventListener("click", (e) => {
    if (!continuousMode) return;
    e.preventDefault();
    scrollToPage(currentPage - 1);
  });
  nextLink.addEventListener("click", (e) => {
    if (!continuousMode) return;
    e.preventDefault();
    scrollToPage(currentPage + 1);
  });
  pageInput.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    let p = parseInt(pageInput.value, 10);
    if (Number.isNaN(p)) return;
    p = Math.min(Math.max(1, p), pageCount);
    if (continuousMode) {
      scrollToPage(p);
    } else {
      window.location.href = `?doc=${encodeURIComponent(docId)}&type=${encodeURIComponent(docType)}&page=${p}`;
    }
  });

  // ---- arriving from a report's link: ?snippet=id[,id] is centred on screen and highlighted ----
  function showCited() {
    const ids = (new URLSearchParams(location.search).get("snippet") || "").split(",");
    const cited = allSnippets.filter((s) => ids.includes(s.id) && mounted.has(s.page));
    if (!cited.length) return; // none named, or since deleted: the page itself is already shown
    cited.sort((a, b) => a.page - b.page || a.rect.y - b.rect.y);
    const marks = cited.map((s) => {
      const sheet = mounted.get(s.page).wrap.querySelector(".page-sheet");
      const mark = document.createElement("div");
      mark.className = "cited-mark";
      Object.assign(mark.style, { left: s.rect.x * 100 + "%", top: s.rect.y * 100 + "%", width: s.rect.w * 100 + "%", height: s.rect.h * 100 + "%" });
      sheet.insertBefore(mark, sheet.querySelector("canvas"));
      return mark;
    });
    setCurrentPage(cited[0].page);
    let moved = false;
    const stop = () => { moved = true; };
    ["wheel", "touchstart", "keydown", "pointerdown"].forEach((ev) => window.addEventListener(ev, stop, { once: true, capture: true, passive: true }));
    const centre = () => {
      if (moved || !marks[0].isConnected) return;
      const tall = marks[0].getBoundingClientRect().height > container.clientHeight;
      marks[0].scrollIntoView({ block: tall ? "start" : "center", inline: "nearest" });
    };
    centre();
    setTimeout(centre, 400); // the toolbar can still grow as things load, resizing the viewer
    // The highlight goes at the next click or key press, so it is not in the way of working on the page.
    const clear = () => marks.forEach((m) => m.remove());
    ["pointerdown", "keydown"].forEach((ev) => window.addEventListener(ev, clear, { once: true, capture: true }));
  }

  // ---- snippets ----
  async function createSnippet(controller, rect) {
    setStatus("Extracting snippet…");
    try {
      const url = snippetUrlBase.replace("__PAGE__", controller.pageNum);
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ x: rect.x, y: rect.y, w: rect.w, h: rect.h, annotations: controller.state.annotations,
          turn: controller.canvas.turn }),
      });
      if (!res.ok) throw new Error(await res.text());
      const result = await res.json();
      setStatus("Snippet saved");
      await loadAllSnippets();
      return result;
    } catch (e) {
      setStatus("Snippet failed: " + e.message, true);
      return null;
    }
  }

  function buildSnippetCard(s) {
    const card = document.createElement("div");
    card.className = "snippet-card";
    card.innerHTML = `
      <a href="${s.url}" target="_blank" rel="noopener"><img src="${s.url}" alt="Snippet from page ${s.page}"></a>
      <div class="snippet-actions">
        <a href="${s.url}" download>Download</a>
        <button type="button" class="del-snippet">Delete</button>
      </div>`;
    if ("created_by_email" in s) {
      const by = document.createElement("div");
      by.className = "snippet-creator";
      by.textContent = "Created by " + (s.created_by_email || "Unknown user");
      card.appendChild(by);
    }
    const delBtn = card.querySelector(".del-snippet");
    delBtn.addEventListener("click", () => {
      if (!delBtn.classList.contains("confirming")) {
        delBtn.classList.add("confirming");
        delBtn.textContent = "Confirm?";
        delBtn._confirmTimer = setTimeout(() => {
          delBtn.classList.remove("confirming");
          delBtn.textContent = "Delete";
        }, 3000);
        return;
      }
      clearTimeout(delBtn._confirmTimer);
      deleteSnippet(s.id);
    });
    return card;
  }

  function renderSnippetSidebar() {
    snippetListEl.innerHTML = "";
    if (continuousMode) {
      const byPage = new Map();
      for (const s of allSnippets) {
        if (!byPage.has(s.page)) byPage.set(s.page, []);
        byPage.get(s.page).push(s);
      }
      const pages = Array.from(byPage.keys()).sort((a, b) => a - b);
      if (!pages.length) {
        snippetListEl.innerHTML = '<p class="empty">No snippets yet. Use "Snippet" mode and drag a rectangle on any page.</p>';
        return;
      }
      for (const p of pages) {
        const group = document.createElement("div");
        group.className = "snippet-group";
        group.dataset.page = String(p);
        const header = document.createElement("div");
        header.className = "snippet-group-header";
        header.textContent = "Page " + p;
        header.addEventListener("click", () => scrollToPage(p));
        group.appendChild(header);
        const list = document.createElement("div");
        list.className = "snippet-list";
        for (const s of byPage.get(p)) list.appendChild(buildSnippetCard(s));
        group.appendChild(list);
        snippetListEl.appendChild(group);
      }
      updateSnippetGroupHighlight();
    } else {
      const pageSnippets = allSnippets.filter((s) => s.page === currentPage);
      if (!pageSnippets.length) {
        snippetListEl.innerHTML = '<p class="empty">No snippets yet. Use "Snippet" mode and drag a rectangle.</p>';
        return;
      }
      for (const s of pageSnippets) snippetListEl.appendChild(buildSnippetCard(s));
    }
  }

  function updateSnippetGroupHighlight() {
    if (!continuousMode) return;
    let matched = null;
    for (const group of snippetListEl.querySelectorAll(".snippet-group")) {
      const isCurrent = parseInt(group.dataset.page, 10) === currentPage;
      group.classList.toggle("current", isCurrent);
      if (isCurrent) matched = group;
    }
    if (matched) {
      const sidebarRect = snippetListEl.parentElement.getBoundingClientRect();
      const groupRect = matched.getBoundingClientRect();
      const inView = groupRect.top >= sidebarRect.top && groupRect.bottom <= sidebarRect.bottom;
      // the sidebar alone: scrollIntoView would move whatever else around it can scroll, the document included
      if (!inView) snippetListEl.parentElement.scrollBy({ top: groupRect.top - sidebarRect.top, behavior: "smooth" });
    }
  }

  // Not while a freehand stroke is being drawn: redrawing the list then can shift the page under the pen. A save of
  // the stroke before often finishes during the next one; its snippets are shown when that one ends.
  let snippetsStale = false;
  function showSnippets() {
    snippetsStale = [...mounted.values()].some((c) => c.currentStroke);
    if (snippetsStale) return;
    renderSnippetSidebar();
    updateAnnotatedPagesBtn();
  }

  async function loadAllSnippets() {
    try {
      const res = await fetch(snippetsAllUrl);
      allSnippets = await res.json();
      // Cache-buster: a snippet's PNG is rewritten in place when its page's annotations change.
      const bust = Date.now();
      for (const s of allSnippets) s.url += (s.url.includes("?") ? "&" : "?") + "v=" + bust;
      showSnippets();
    } catch (e) {
      console.error(e);
      setStatus("Failed to load snippets: " + e.message, true);
    }
  }

  async function deleteSnippet(id) {
    try {
      const res = await fetch(snippetDeleteBase.replace("__ID__", encodeURIComponent(id)), { method: "DELETE" });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
      setStatus("Snippet deleted");
    } catch (e) {
      setStatus("Delete failed: " + e.message, true);
    } finally {
      loadAllSnippets();
    }
  }

  // ---- boot ----
  if (!canEdit) {
    titleInput.readOnly = true;
    descInput.readOnly = true;
    document.querySelectorAll(".mode-btn, #colorBtn, #undoBtn, #clearBtn, #saveBtn, #rotateBtn, #pageSetupBtn").forEach((el) => {
      el.disabled = true;
    });
  }
  if (appEl.dataset.splitting) setLocked(true); // being split: the splitter strip says so
  setMode(null);
  (async () => {
    await Promise.all([loadInfo(), loadAllAnnotations()]);
    applyMode();
    await loadAllSnippets();
    showCited();
  })();
})();
