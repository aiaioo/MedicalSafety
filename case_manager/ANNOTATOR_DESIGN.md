# Annotator (page viewer) — design notes

The annotator is a per-page document viewer for source PDFs/Word docs, used to: mark up
a page with rectangles or freehand ink, extract rectangular "snippets" (cropped raster
images of a region, optionally with the markup baked in) for reuse elsewhere, and
download an annotated copy of the whole source PDF. Snippets extracted here are what the
document editor's sidebar (`EDITOR_DESIGN.md`) lets a user insert into a report. It lives
at `/annotations` and is implemented across:

- `templates/annotations.html` — page shell/toolbar markup
- `static/viewer.js` — all client-side behavior
- `static/style.css` — shared with the rest of the app (`.topbar`, `.toolbar`,
  `.viewer-layout`, `.page-wrap`, `.context-menu`, `.sidebar`/`.snippet-*`)
- `app.py` — document resolution, page rasterization, annotation storage, snippet
  extraction, annotated-PDF download

## Document model: everything becomes a PDF page raster

There's no native Word rendering path and no client-side PDF.js/vector rendering.
Instead, every source document — PDF or Word — is normalized to a PDF (via
`resolve_pdf_path`) and then every page the browser ever sees is a **server-rendered PNG
raster** of that PDF page (`GET /api/doc/<id>/render/<page>`, via PyMuPDF's
`get_pixmap`). This is a deliberate simplicity trade-off: it means the client only ever
deals with `<img>` + `<canvas>`, with zero PDF parsing/text-layer/font logic in the
browser, and PDFs and converted Word docs are visually indistinguishable to the rest of
the app once resolved.

- **PDF source** (`storage/<owner>/documents/<id>.pdf`): used directly.
- **Word source**: no longer supported -- only PDFs can be uploaded, and Word conversion was removed.
- `doc_id` is validated everywhere via `DOC_ID_RE` (`^[A-Za-z0-9_-]+$`) before touching
  the filesystem — the main defense against path traversal through a user-controllable
  id.
- `type` (`pdf`/`docx`/`doc`/`word`, normalized to `"pdf"`/`"docx"` by `normalize_type`)
  is threaded through nearly every route/URL because the same `doc_id` could
  *theoretically* exist as both a PDF and a Word source, and because storage paths keep
  the two universes separate (`<id>__pdf` vs `<id>__docx`).

## Turning the view of a page

The two 90° buttons turn how the current page is *shown*, for sideways print. Nothing is saved or sent:
the turn lives in memory (`pageState.turn`) and is gone on reload, unlike "Rotate Page 180°", which
changes the PDF. The view is only upright or 90° either way, never 180°, so that upside down always
means the saved rotation. The page's picture, canvas and text editor sit in one `.page-sheet` that is turned with
CSS, so annotation coordinates stay those of the unturned page; only pointer positions, the hi-res clip
and the delete icon convert between the two. A text box typed while turned stores `rot` (90/180/270,
clockwise) so that it prints running the same way as the sideways print it was written beside. A snippet
(or Rectangle) cut from a turned view is saved turned the same way, so it is upright: `snippets.turn`
records it for re-rendering, and "Rotate Page 180°" adds 180 to it so that it stays upright.

## Show text

The "Show text" button draws the PDF's own text layer (for an OCR'd scan, the invisible text behind the picture)
visibly over the page, between the image and the annotation canvas; off by default, not remembered. The text comes
from `GET /api/doc/<id>/text/<page>` (PDFium, through the open-document cache) as runs with fractional boxes, and is
fetched only for pages near the viewport.
A page with the OCR engine's own blocks (see "Show blocks") shows their text in their places instead, without the
boxes, as it reads better; search marks still follow the print, not this reflowed text. Text is fetched only for
pages near the viewport, so the browser's Ctrl+F finds only those (use the search box). With the Select tool the canvas
lets the mouse through to the text except over an annotation (by hover, so a finger tap on an annotation does not
select it while text is shown). For Share-link visitors, characters under blackouts are not sent.

## Show blocks

The "Show blocks" button (when there is text; not at the same time as "Show text") draws the text in translucent
boxes under the annotations; clicking one or tabbing to it brings it to the front. `GET /api/doc/<id>/blocks/<page>`
gives the OCR engine's own blocks, kept at OCR time in the encrypted `documents/<id>.blocks.json` (turned to match
if the page has been rotated since; split with the document). Other text, and pages with blackouts seen through a
Share link, get lines grouped by closeness instead.

## Make searchable (OCR), and search

The toolbar's "OCR…" button (shown when some page has no text) and File > "Make searchable (OCR)…", both for the owner and collaborators with edit access who are AI users (not Share-link guests),
replace a scanned PDF with the same PDF plus an invisible text layer. The documents page marks each card\nwith an icon for Text, Image or Mixed (`documents.text_kind`, filled in when first listed and cleared by OCR). The owner must also be an "AI user"
(ticked on the admin page; `require_ai_user()` in app.py, for every AI feature). A document can be OCR'd once: not again
after it has a pre-OCR original, except one OCR'd before blocks were kept, which may be run once more (from
that original, turned as the pages are now). `ocr/` holds the engine interface
(`OcrEngine.recognise(file, pages)` yielding each page's words), the Datalab engine and the engine-independent
writing of the layer; `ocr_job.py` runs one job at a time in a thread, and its progress is shown in the toolbar. To
change provider, add an `OcrEngine` subclass to `ocr.ENGINES` and set `OCR_ENGINE`.

- The document is never held whole in memory: pikepdf and PDFium read it from its encrypted file as needed, and new
  files are written encrypted a chunk at a time. Only the added text is built in memory.
- If anything is blacked out, a copy with what is under the blackouts removed is what gets sent. It and the new file
  are kept, encrypted, in `ocr_tmp/` beside `documents/` until the job ends. No plaintext is written to disk.
- Datalab: the file is uploaded once and read 10 pages per request; results and upload are then deleted there.
  Engines give no writing direction, so words much taller than wide are written sideways (up or down by their order).
- The new file is checked (page count and sizes, text present) before it replaces the document. The first file
  replaced is kept as `documents/<id>.preocr.pdf` (`documents.pre_ocr_original`), downloadable by the owner from
  File. It is not split with the document.
- Everything the engine returns is kept, encrypted, in `documents/<id>.ocr/` (names listed in the blocks file), and
  the owner can download it as a zip from File. It is what was read at the time: not updated by later blackouts or
  rotation, and not split with the document.
- Rotating, splitting and deleting are refused while a job runs; a restart drops the job and leaves the document as it was.

The search box (shown when there is text) asks `GET /api/doc/<id>/search?q=`, which matches across lines, ignoring
case, and returns boxes by page; Share-link visitors' searches skip what is blacked out.

`GET /api/doc/<id>/ocr` says which pages lack text and how a job is going; `POST` starts one.

## Routes

| Route | Method | Purpose |
|---|---|---|
| `/annotations?doc=&type=&page=` | GET | Renders `annotations.html`. `page` is clamped into `[1, page_count]` and used as the initial/single page — see § Continuous view for how the client decides how many pages to actually mount. |
| `/api/doc/<id>/info` | GET | Page count + each page's PDF-point dimensions. Used by the client to pre-size every page's wrapper (from the width/height ratio) before that page's raster has even been requested — see § Continuous view. |
| `/api/doc/<id>/render/<page>?dpi=` | GET | Rasterizes that page to PNG (`dpi` clamped 50–600, default 150). `Cache-Control: private, no-cache` plus an ETag over (doc, page, dpi, annotations drawn): the browser may keep the image on the user's own disk but revalidates every time (access is re-checked; an unchanged page is a 304 with no render). Never cached by shared caches or stored server-side beyond the small in-memory LRU. |
| `/api/doc/<id>/annotations` | GET | All pages' annotation lists in one call, `{"<page>": [...]}`. One request instead of one-per-page when mounting many pages at once. |
| `/api/doc/<id>/annotations/<page>` | GET/POST | Load/save the raw annotation list for one page. |
| `/api/doc/<id>/snippet/<page>` | POST | Crop a rectangular region (fractional coords) out of the page at high DPI, optionally with the current annotation markup burned in, save it as a PNG + metadata entry. |
| `/api/doc/<id>/snippets?page=` | GET | List saved snippets (optionally filtered to one page). |
| `/api/doc/<id>/snippet/<snippet_id>` | DELETE | Delete one snippet (file + metadata entry). |
| `/api/doc/<id>/download` | GET | Whole source PDF, every page's saved annotations burned in, as an attachment. |
| `/media/snippets/<id>/<filename>` | GET | Serves a saved snippet PNG. |

## Page structure (`annotations.html`)

`#app` carries the same `data-*` URL-context pattern as the editor. Layout:

- `.topbar` — doc id/type, Prev/Next page links (plain `<a href>` navigation in
  single-page mode — see § "No SPA routing" below; repurposed to in-page scrolling in
  continuous mode), a page-number `<input>` that jumps via Enter, and a "Compile
  document »" link to `/document?source=<id>&type=<type>` (opens the editor's New
  Document modal pre-filled with this source).
- `.toolbar` — mode buttons (Rectangle / Freehand / Snippet), a color `<input
  type=color>`, Undo, Clear (two-step confirm), Save annotations, Download annotated
  PDF, a "Continuous view" checkbox (§ Continuous view), plus a live mode hint and a
  transient status message.
- `.viewer-layout` → `.viewer-container` — an empty mount point at page load;
  `viewer.js` populates it with one `.page-wrap` per mounted page, each containing a
  stacked `<img>` (the raster) and `<canvas>` (all markup, drawn in client JS) at
  identical CSS size, positioned via `position: absolute`. Single-page mode mounts
  exactly one; continuous mode mounts all of them, stacked vertically
  (`.viewer-container` is a column flexbox with a gap, so this is the same DOM shape
  either way, just with more children).
- `.sidebar` — snippets, grouped and sorted by page in continuous mode (with sticky
  "Page N" headers, one highlighted at a time to track the current page — see §
  Continuous view), or filtered to just the current page in single-page mode. Each
  snippet has an open-in-new-tab thumbnail link, a Download link, and a two-step-confirm
  Delete.

## `viewer.js` architecture

### Coordinate system: fractional (0–1), not pixels

Every annotation and every snippet rectangle is stored as fractions of the page's
width/height (`x, y, w, h ∈ [0,1]`), not absolute pixels. This is what lets the same
annotation data drive three different pixel scales without any conversion math living in
the data itself: the on-screen `<canvas>` (sized to fit the container, `canvas.width` =
`img.naturalWidth` at 150dpi), a snippet crop rendered at a much higher DPI (300 default,
up to 900), and the full-resolution annotated-PDF download (drawn directly in PDF point
space via `fitz`). `clientToFrac()` converts a raw mouse/pointer client position into
this fractional space using the canvas's *rendered* bounding rect, so it stays correct
regardless of zoom/responsive scaling.

### Layout / responsiveness

`layout(controller)` sizes one page's `.page-wrap`/`canvas` (CSS size only —
`canvas.width`/`height`, the actual bitmap resolution, are fixed to
`img.naturalWidth/Height` once at image load — see § Continuous view for why sizing
doesn't itself wait on that) to fill the available container width minus a 40px margin,
preserving the page's aspect ratio. `layoutAll()` re-runs it for every currently-mounted
page via `requestAnimationFrame` (not a fixed debounce) on `window.resize` and via
`ResizeObserver` on the container, so it tracks a live window-drag every frame instead of
snapping only once the resize settles.

### Modes

`mode` is one of `null` (select/idle), `"rect"`, `"freehand"`, `"snippet"`. Clicking an
active mode button toggles it back to `null`. Switching modes always cancels any
in-progress shape (`liveRect`/`currentStroke` cleared) so a half-drawn shape can't get
orphaned mid-mode-switch.

- **`null` (select)**: click hit-tests existing annotations (see below) and selects the
  topmost hit; the cursor becomes a pointer over a hit annotation.
- **`rect`**: drag defines a rectangle in the current color picker color. On release, the
  finished rectangle is pushed into `annotations` *and* immediately triggers an
  auto-generated snippet crop of that same region (padded 5px) — see § Auto-snippets.
- **`freehand`**: drag accumulates points (throttled — a new point is only appended once
  the pointer has moved ≥0.0015 of the page's fractional size, to avoid pathological
  point counts from a slow, jittery drag), then smoothed on release (`smoothPoints`, a
  simple centered moving-average over a window of 2) before being pushed to
  `annotations` and also auto-snippeted, using its fractional bounding box.
- **`snippet`**: drag defines a rectangle exactly like `rect` mode, but it is *not* added
  to `annotations` — it only extracts a crop. Rendered live in a fixed blue (`#2266dd`)
  rather than the color picker's color, visually distinguishing "this is a one-off crop"
  from "this is a persistent markup annotation".

### Drawing & hit-testing

All rendering is immediate-mode canvas (`redraw()` clears and redraws everything from
the `annotations` array plus whatever's mid-draw — no retained shape objects, no
incremental patching). Freehand strokes are rendered as a smoothed path using
`quadraticCurveTo` between successive midpoints (classic canvas line-smoothing idiom).

Hit-testing (`hitTestAnnotations`) is edge-only, not fill-based — a click must land near
a rectangle's border or near a freehand stroke's polyline, within a tolerance of
`max(10, canvas.width * 0.008)` px, computed via point-to-segment distance
(`distToSegment`). This means clicking *inside* a big rectangle without touching its
border does not select it — a deliberate (if perhaps surprising) choice that keeps large
annotations from blocking selection of things layered underneath/inside them.

Selection is visualized as a padded dashed blue outline (`drawSelectionHighlight`)
around the selected annotation's (or freehand stroke's bounding box's) edges.

### Deletion

Three paths, all funneling into `deleteSelectedAnnotation()`:
- **Delete/Backspace key** — only acts if something is selected and focus isn't inside
  a text input/textarea/contenteditable (so it doesn't hijack normal text editing
  elsewhere on the page).
- **Right-click context menu** — right-click always hit-tests and selects under the
  cursor first (independent of the current mode — right-click bypasses draw modes
  entirely), then shows a small custom `.context-menu` positioned at the click.
- Deleting an annotation also deletes its linked auto-snippet, if any (§ Auto-snippets).

**Undo** just pops the most recent annotation (and its linked snippet, if any) — a flat
stack, not true multi-action undo (no redo, no undo of a delete). **Clear** removes every
annotation on the page (and all their linked snippets) behind a two-step "Clear" →
"Confirm clear?" button (3s auto-revert) to guard against an accidental full wipe.

### Save flow & unsaved-changes guard

`dirty` is set on every mutation (add/delete/undo/clear). The **Save annotations**
button POSTs the entire current `annotations` array for the page to
`/api/doc/<id>/annotations/<page>`, which the server stores wholesale (§ Storage) — no
incremental diffing. `beforeunload` shows the browser's native "leave site?" prompt while
`dirty` is true (this one *can* use the blocking dialog, unlike the document editor's
`sendBeacon` approach, because annotation saves are cheap/instant and there's no
autosave to race against — see `EDITOR_DESIGN.md` for why the editor went the beacon
route instead).

### Auto-snippets (annotation ↔ snippet linkage)

Every time a `rect` or `freehand` annotation is finished, the code doesn't just save the
markup — it also immediately calls `createSnippet()` for that same region (padded 5px
via `boundsToPaddedRect`), so a raster crop of "the area you just annotated" shows up in
the sidebar automatically, without a separate manual snippet-extraction step. The link
is tracked client-side only, via `annotationSnippetIds` — an array kept strictly parallel
to `annotations` (same index ↔ same annotation), storing the resulting snippet's id (or
`null` if the snippet call failed, or hadn't resolved yet). This is why delete/undo/clear
all also delete the linked snippet: from the server's point of view a rect annotation and
its auto-crop are two unrelated records (one in `annotations/<id>__<type>.json`, one in
`snippets/<id>__<type>.json` + a PNG file) with no persisted foreign key between them —
the *only* place that link is known is this parallel array in the live page's JS state.
Reloading the page loses the linkage (loaded annotations all get `null` snippet ids in
`loadAnnotations()`), so deleting an old annotation after a reload will **not** clean up
its earlier auto-snippet; that snippet just becomes an ordinary, independently-managed
sidebar entry from then on.

Plain "Snippet" mode crops do **not** get added to `annotations` at all, so they have no
linkage to track or clean up — deleting one only ever removes the snippet itself.

### No SPA routing (single-page mode)

Prev/Next/page-jump are plain full-page navigations (`<a href="?doc=...&page=...">`, or
`window.location.href = ...` from the page-number input's Enter handler) — not
client-side page swapping. Simpler, and it means `dirty`/unsaved-annotation state is
scoped to exactly one page's lifetime by construction (no risk of stale in-memory state
from a previously-viewed page bleeding into the next). This is unchanged by continuous
view — it's still what happens when the "Continuous view" checkbox is off.

### Continuous view

A "Continuous view" checkbox (persisted in `localStorage`, key
`annotator:continuousView`, so it survives across documents/reloads) lets the whole
document be mounted at once — every page stacked vertically in `.viewer-container` —
instead of just the one page named by `?page=`, so a user can mark up a whole document
in one pass without a page-load per page.

**One code path for both modes.** Rather than maintaining a separate multi-page
implementation, single-page mode is just the N=1 case of the same machinery:
`applyMode()` computes the desired page-number list (`[currentPage]` normally, `[1..
page_count]` when the checkbox is on) and calls `mountPages()`, which tears down
whatever's currently mounted and builds a fresh `.page-wrap`/`<img>`/`<canvas>` per
desired page (`buildController()`). Every drawing/hit-testing/redraw helper
(`clientToFrac`, `hitTestAnnotations`, `drawRect`, `drawFreehand`,
`drawSelectionHighlight`, `boundsToPaddedRect`) takes its `canvas`/`ctx` as a parameter
instead of closing over a single module-level pair, so the exact same functions serve
every mounted page. Toggling the checkbox just re-runs `applyMode()` with a different
desired set — no reload.

**Annotation state outlives its DOM.** Each page's `{annotations, annotationSnippetIds,
dirty}` lives in `pageState` (`Map<pageNum, ...>`), *not* on the controller object that
`mountPages()` throws away and rebuilds on every mode switch. This is what makes
toggling cheap and lossless: an unsaved in-progress edit on some page survives a
continuous→single→continuous round trip because `buildController()` reads from
`pageState` (falling back to an empty array for a page that's never been touched),
rather than re-fetching from the server. The one piece of UI state that *doesn't*
survive a remount is `selected` (the currently-selected annotation, if any) — since it
references a specific controller instance, it's simply cleared, matching the existing
"selection is transient" precedent from delete/undo/clear.

All pages' *saved* annotations are loaded in one shot via `GET /api/doc/<id>/annotations`
(no per-page fetch) whether or not continuous mode is active, since it's one request
either way and removes the need for `mountPages()` to hand out async work per page.
**Save annotations** mirrors this on the way out: it POSTs every page currently marked
`dirty` in `pageState` (via `Promise.all`, one `POST /api/doc/<id>/annotations/<page>`
each — there's no bulk *write* endpoint, just bulk read) rather than the one page from
before. In single-page mode this is still exactly one page, so behavior there is
unchanged.

**"Active page" for Undo/Clear.** Multi-page mode has no single obvious target for
"the" page Undo/Clear should act on, so it's defined as: whichever page currently holds
`selected`, else whichever page scrollspy (below) says is `currentPage`. The current
page's `.page-wrap` gets a highlighted outline (`.current-page`, only visible when
`.continuous` is on `#app`) so this target is visible, not just implicit.

**Scrollspy.** An `IntersectionObserver` (`root: container`, i.e. `.viewer-container`
itself, not the page viewport, since that's the actual scrolling element) watches every
mounted `.page-wrap` and tracks each one's intersection ratio in `visibleRatios`; on
every callback, whichever mounted page has the highest ratio becomes `currentPage` (only
acted on when continuous mode is active — in single-page mode the observer still runs
but its result is ignored, since there's nothing to spy on). `setCurrentPage()` is the
single choke point for a `currentPage` change: it updates the page-number `<input>`, the
`.current-page` outline, and asks the sidebar to re-highlight/scroll to match (see
below) — so "the page you're looking at" stays in sync across the page indicator, the
active-page outline, and the sidebar with one code path regardless of *why* it changed
(scrolling, clicking to select an annotation on a different page, or the Prev/Next/
page-jump controls calling `scrollToPage()` directly).

**Sidebar grouping.** `GET /api/doc/<id>/snippets` (no `page` filter — the filter is
applied client-side now) is fetched once into `allSnippets` and re-rendered by
`renderSnippetSidebar()` on every mode change or list refresh. In continuous mode this
groups snippets by page (ascending) under sticky `.snippet-group-header`s; in
single-page mode it's filtered down to `currentPage` only, same flat list as before.
`updateSnippetGroupHighlight()` (called from `setCurrentPage()`) toggles a `.current`
class on the matching group and, if that group isn't already within the sidebar's own
visible scroll range, smooth-scrolls it into view — this is the "snippets for a page
appear beside the page as you scroll to it" behavior: the sidebar isn't laid out to
align pixel-for-pixel with the main column (page heights and snippet-group heights don't
match), so it's kept in sync by scrolling itself to the right group instead.

**Page sizing without waiting on images.** Each page's `<img>` is `loading="lazy"`, so
in a long document most page rasters aren't fetched until they're about to scroll into
view. If wrapper sizing depended on `img.naturalWidth` (as it does in the single-page
history of this code), every not-yet-loaded page below the fold would collapse to zero
height, breaking scrollspy geometry and causing layout jumps as images pop in. Instead
`layout()` sizes every `.page-wrap` from `pageDims` (fetched once via `/info`, in PDF
points) — available immediately at mount time regardless of image load state — and only
`canvas.width`/`height` (the actual bitmap resolution used by drawing/hit-testing) waits
for the image's `load` event, exactly as before.

### Page-image loading and caching

Page rasters are the slow part of opening a document, so three layers keep them fast. All three
are deliberately conservative about access control and server load.

**1. The browser may cache page images on the user's disk, for six months without asking.**
`/api/doc/<id>/render/<page>` sends `Cache-Control: private, max-age=15552000` (`_RENDER_MAX_AGE`)
plus an `ETag` (sha1 of `(doc_id, page, dpi, annotations drawn)`). It used to send `no-store`.
`private` keeps shared caches out. For six months Chrome reuses a page it has with no request
at all; after that it revalidates, access to the document is re-checked, and an unchanged page
costs a `304` with no render and no download. The ETag covers everything that changes the
picture: uploaded PDFs never change, and the annotations drawn into the raster are part of the
key. Cost of the `max-age`: within the six months, losing access to a document, or a guest
view's blackouts changing, is not noticed by a browser that already has the page. (The owner's
own view bakes no annotations into the raster, so annotating never makes a cached page stale.)
Nothing is stored server-side beyond the small in-memory render LRU (`_page_png_cache`, 48 MB).

**2. Foreground loading: only pages near the viewport, through a small queue.** An
`IntersectionObserver` (`imageObserver`, 100% root margin) asks for a page's image only when it
is within about two screens; `pumpImages()` runs at most `MAX_IMAGES_IN_FLIGHT` (3) requests,
always starting the pending page nearest the centre of the viewer. Leaving the margin cancels a
still-loading image (`removeAttribute("src")`). This exists because the server renders one page
at a time and *finishes renders the browser has cancelled*, so a request per page scrolled past
used to make the page you stopped on wait behind all of them.

**3. Background loading: the rest of the document, whenever the viewer has nothing of its own to load.**
Implemented in `viewer.js` beside `pumpImages()` (`bgSchedule` / `bgStep` / `bgPause`).

- It fetches the next not-yet-loaded page with `fetch()` (same URL as the viewer's own `<img>`,
  `dpi=150`) and reads the body, so Chrome stores it in its HTTP cache. In continuous view, if
  that page is mounted and nothing else has started it, the bytes are also shown on the page at
  once (`startImageFromBlob`, a blob URL, no second request), so it is already drawn when the
  reader scrolls there. In single-page view the other pages aren't mounted, so they are only cached.
- **One request at a time**, the next one starting straight after the previous finishes (no wait at
  all, so it runs as fast as the server answers), nearest page to `currentPage`
  first, preferring pages ahead of the reader. All pages are loaded, in both view modes.
- **Scrolling does not interrupt it.** It yields only when the viewer wants a page itself (one
  pending or loading in `pumpImages`): `bgStep` then does nothing, and `pumpImages()` restarts it
  when the viewer is idle again. So if you scroll only over pages already loaded, it carries on;
  scrolling to an unloaded page puts that page first. A request already in flight is never aborted
  (the server finishes the render anyway), so at most one render is ahead of the page you want.
  Pages the viewer already loaded (`bgDone`) and pages that failed (no retry loop) are skipped.
- A progress bar next to the mode hint shows `Loading n/N` until every page is in (`bgMark`).
- **It stops when the user leaves.** `pagehide` sets `bgStopped` and aborts; a hidden tab
  (`visibilitychange`) pauses it and a visible one resumes it. Navigating to another document
  is a full page load (see "No SPA routing"), so document 1's loop cannot outlive its page.

Why this is JavaScript and not an HTML/CSS attribute: `loading="lazy"` is the opposite of
background loading; `fetchpriority="low"` and `<link rel="prefetch">` only reorder requests
the browser already has, can't wait for the reader to stop scrolling, and can't be cancelled
when the reader jumps. And because the server serialises renders and completes cancelled ones,
low browser-side priority would not stop background requests from queueing in front of the page
the reader jumped to; only keeping one in flight and aborting it on activity does.

Known limits: an aborted background request's render still finishes on the server, so a jump
made just as one starts can wait for that single render. The server renders every page of every
document that is opened and left idle, which was accepted as the right trade for a small number
of users on a single CPU. Not verified in a browser at the time of writing.

## Server-side

### Annotation validation (`sanitize_annotations`)

Every annotation list — whether coming from `POST /api/doc/<id>/annotations/<page>` or
embedded in a `POST /api/doc/<id>/snippet/<page>` body — is re-validated server-side
before ever being drawn or persisted, via `sanitize_annotations`:
- Hard caps: at most 500 annotations, at most 2000 points per freehand stroke (crude
  but effective bound against a pathological/malicious payload).
- Every coordinate is clamped into `[0, 1]` (`_clamp01`), never trusted as-is.
- `color` must match `HEX_COLOR_RE` (`#rrggbb`) or falls back to
  `DEFAULT_ANNOTATION_COLOR` (`#e02424`) — no way to inject arbitrary CSS/SVG paint
  values.
- A `rect` with non-numeric or zero/negative `w`/`h` is dropped; a `freehand` with fewer
  than 2 valid points after cleaning is dropped.
- Anything that isn't a `dict` with `kind` = `"rect"` or `"freehand"` is silently
  skipped, not errored on — malformed individual entries don't fail the whole batch.

### Annotation rendering — never mutates the source file

`draw_annotations_on_page` burns sanitized annotations into a `fitz.Page`'s content
stream **entirely in memory** using `page.new_shape()` / `draw_rect` /
`draw_polyline` / `shape.commit()` — this never touches the on-disk source PDF. It's
called in exactly two places, both of which open their own `fitz.open(...)` handle and
either discard it or write to a fresh in-memory buffer:
- `/api/doc/<id>/snippet/<page>` — draws the *currently-being-saved* annotation batch
  (not necessarily what's persisted yet) onto an open page, then `get_pixmap(...,
  clip=...)` crops just the requested rectangle at the requested DPI. This is why a
  snippet extracted right when you draw a rectangle shows that rectangle's outline baked
  into the image, while a **plain "Snippet" mode** crop — where `annotations` passed
  along still contains whatever was already on the page — shows any *existing* markup
  but not a rectangle for the crop region itself (there is no annotation added for a
  pure snippet-mode drag).
- `/api/doc/<id>/download` — walks every page key in the stored annotations JSON,
  re-validates each page's list through `sanitize_annotations` again (defense in depth —
  never trust that what's on disk still satisfies today's validation rules), draws it
  onto that page, and serializes the *whole modified-in-memory* document via
  `d.tobytes(deflate=True)`. The file on disk under `storage/<owner>/documents/` is untouched; only the
  bytes returned to the client include the markup.
- `/api/doc/<id>/render/<page>` (the plain page raster used for on-screen viewing)
  deliberately does **not** call `draw_annotations_on_page` — annotation markup is drawn
  purely client-side on the `<canvas>` overlay for the live-editing view, and only
  server-baked into pixels for snippet crops and the final download.

### Storage layout

```
storage/
  cache/<id>.pdf                       — LibreOffice-converted Word source, keyed by mtime
  annotations/<id>__<type>.json        — {"<page>": [ {kind:"rect",color,x,y,w,h} | {kind:"freehand",color,points:[[x,y],...]} ]}
  snippets/<id>__<type>.json           — [ {id, page, filename, rect:{x,y,w,h}, annotated, created_at} ]
  snippets/<id>__<type>/<filename>.png — the actual cropped raster, filename = p<page>_<12-hex-id>.png
  reports/<report_id>.json             — see EDITOR_DESIGN.md
```

`annotations/<id>__<type>.json` is one JSON object per (doc, type), keyed by
page-number-as-string, holding that page's full annotation list — saving a page
overwrites just its own key (`data[str(page)] = anns`) via read-modify-write, not a
per-page file. `save_json` writes to a random `.tmp` sibling and `Path.replace()`s it
into place, so a crash mid-write can't leave a torn/partial JSON file behind.

Snippet metadata's `annotated` flag records whether the snippet was created *with* a
non-empty annotation list burned in (`bool(annotations)` at creation time) — this is
purely descriptive after the fact (e.g. so the editor sidebar could label it
"Annotation" vs "Snippet" — see `EDITOR_DESIGN.md`); it doesn't affect how the snippet
is served or stored otherwise.

## Data flow summary

```
GET /annotations?doc=&type=&page=  → resolve_pdf_path() (convert Word→PDF if needed, cached by mtime)
                                    → annotations.html + viewer.js

viewer.js on load:
  img.src = /api/doc/<id>/render/<page>?dpi=150   (raw page raster, no markup baked in)
  GET /api/doc/<id>/annotations/<page>            → draw onto <canvas> overlay client-side
  GET /api/doc/<id>/snippets?page=<page>          → sidebar thumbnails

draw rect/freehand → annotations[] (client) → auto POST /api/doc/<id>/snippet/<page>
                                                 (sanitize_annotations → draw_annotations_on_page (in-memory)
                                                  → get_pixmap(clip=..., dpi=300) → PNG saved to disk + metadata)

Save annotations  → POST /api/doc/<id>/annotations/<page> → sanitize_annotations → annotations/<id>__<type>.json

Download annotated PDF → GET /api/doc/<id>/download
                        → for each page: sanitize_annotations(stored) → draw_annotations_on_page (in-memory)
                        → d.tobytes() → application/pdf response (source file on disk never modified)
```

## Splitting a document (File > Split document...)

`static/splitter.js` draws a narrow strip down the left of the page (fixed, in front of the document and the
snippets panel; open state is remembered in `localStorage` until its x is clicked). Each page number in it is the
first page of a new document; page 1 always starts the first. Numbers can be added, edited, removed, dragged to
reorder, and clicked to go to that page (`window.AnnotatorHooks.goToPage` in `viewer.js`, which works in both
continuous and page-wise mode). The Split button turns into a red confirmation panel, then the job is started
with `POST /api/doc/<id>/split` and followed by polling `GET` on the same URL. Only the document's owner can split.

The job (`splitter.py`, journalled in `document_splits`, migration 051) is crash-recoverable:

1. `begin_split`: one transaction writes the plan (parts, their new ids and titles "<title> split N", and every
   snippet's move) and sets `documents.splitting`. That flag is the lock: annotation, snippet, title and delete
   writes check it inside their own transaction (`storage._require_unlocked`, a `FOR SHARE` row lock), so none
   can slip in after the split starts. The browser also disables the editing controls.
2. Files: each part is made by opening the source (decrypting lazily), deleting every other page and saving as a
   stream into encrypted storage (`pdf_stream.py`), so memory stays flat (about 60 MB for a 225 MB PDF).
   Snippet images are copied to their new names. Every write is atomic and skipped if already done.
3. `commit_split`: one transaction creates the new documents (same owner, sharing, causes and cases) and moves
   annotations (page renumbered), snippets (same ids, new page and file name), report bodies (every
   `/media/snippets/<doc>/...` address), report source documents, annexure entries (all pages / snippet pages /
   custom range mapped to the parts they reach) and hearing document links.
4. Old snippet image files are deleted, then the job is `done`.

Recovery: a job left `building` or `committed` is restarted by `splitter.resume_unfinished()`, on the first
request after the encryption key is entered (the key is only in memory, so it cannot run at start-up). A failure
before the commit removes the new files, unlocks the document and marks the job `cancelled`.

The original document is kept (without its annotations/snippets) and can be deleted. The finished job also maps
old addresses to new ones: the media route follows it, and `save_report` rewrites old addresses, so a report that
was open in an editor during the split still ends up pointing at the new parts. Secret share keys are not copied
to the parts. PDF bookmarks, named destinations, form fields and internal links are not carried into the parts.
