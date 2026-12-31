(function () {
  const uploadInput = document.getElementById("uploadInput");
  const uploadSubmit = document.getElementById("uploadSubmit");
  const uploadStatus = document.getElementById("uploadStatus");
  let addToSection = null; // set up with the sections, below

  // Uploads one file, giving the new document's id.
  async function uploadFile(file) {
    const body = new FormData();
    body.append("file", file);
    const res = await fetch("/api/documents/upload", { method: "POST", body });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || (res.status === 413 ? "The file is too large" : "Upload failed"));
    return data.id;
  }

  // Uploads files one after another, counting them off beside the buttons, into the section named (null: General),
  // then reloads the page to show them. Files of other kinds, or that fail, are listed at the end.
  async function uploadFiles(files, sectionId) {
    const pdfs = files.filter((f) => /\.(pdf|docx|xlsx|xlsm|xls)$/i.test(f.name));
    const problems = files.filter((f) => !pdfs.includes(f)).map((f) => `${f.name}: skipped, as it is not a PDF, Word (.docx) or Excel file`);
    // Neither way of adding documents is open meanwhile: the reload at the end would cut it off.
    const buttons = [uploadSubmit, document.getElementById("imagesOpen")];
    let uploaded = 0;
    buttons.forEach((btn) => { btn.disabled = true; });
    for (const [i, file] of pdfs.entries()) {
      uploadStatus.textContent = `Uploading ${i + 1} of ${pdfs.length}: ${file.name}…`;
      let docId;
      try {
        docId = await uploadFile(file);
      } catch (err) {
        problems.push(`${file.name}: ${err.message}`);
        continue;
      }
      uploaded++;
      if (!sectionId) continue;
      try {
        await addToSection(docId, sectionId);
      } catch (err) {
        problems.push(`${file.name}: uploaded, but into General (${err.message})`);
      }
    }
    uploadStatus.textContent = uploaded ? `Uploaded ${uploaded} of ${files.length}. Reloading…` : "";
    if (problems.length) window.alert(problems.join("\n"));
    if (uploaded) setTimeout(() => location.reload(), 600);
    else buttons.forEach((btn) => { btn.disabled = false; });
  }

  if (uploadSubmit && uploadInput) {
    uploadSubmit.addEventListener("click", () => uploadInput.click());

    uploadInput.addEventListener("change", () => {
      const files = Array.from(uploadInput.files);
      uploadInput.value = ""; // so that choosing the same files again counts as a change
      if (files.length) uploadFiles(files, null);
    });
  }

  // Same click-to-arm confirmation as the reports/allegations cards: first
  // click shows a red "Confirm?" for 3s, second click within that window
  // actually deletes.
  function wireConfirmDelete(btn, onConfirm) {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!btn.classList.contains("confirming")) {
        btn.classList.add("confirming");
        btn.textContent = "Confirm?";
        btn._confirmTimer = setTimeout(() => {
          btn.classList.remove("confirming");
          btn.textContent = "✕";
        }, 3000);
        return;
      }
      clearTimeout(btn._confirmTimer);
      onConfirm();
    });
  }


  // ---- Landing page sections ----
  // Same idea as the reports page: users organise document cards into named, draggable sections. "General" is
  // implicit and holds every document not assigned elsewhere. The layout belongs to the workspace, and is stored on
  // its owner's account (users.document_sections): [{id, name, documents: [...]}]. The cards are rendered by the
  // server into #docCardPool and moved into their sections here.
  const sectionsEl = document.getElementById("docSections");
  const pool = document.getElementById("docCardPool");
  const addSectionBtn = document.getElementById("addSectionBtn");
  if (sectionsEl && pool) {
    const sectionsUrl = sectionsEl.dataset.sectionsUrl;
    const cards = new Map(Array.from(pool.querySelectorAll(".report-card")).map((c) => [c.dataset.docId, c]));
    let sections = [];
    // General isn't a bucket, but the order its cards are dragged into is saved beside them, under this id.
    const GENERAL = "_general";
    let generalOrder = [];
    const layout = () => (generalOrder.length
      ? sections.concat({ id: GENERAL, name: "General", documents: generalOrder }) : sections);
    function takeLayout(server) {
      const general = server.find((s) => s.id === GENERAL);
      generalOrder = general ? general.documents : [];
      sections = server.filter((s) => s.id !== GENERAL);
    }
    let dragDocId = null;
    let dragSectionId = null;
    let orderBeforeDrag = "";
    let saveTimer = null;
    let canArrange = false; // set once the layout has loaded, so that a change can't overwrite it unseen
    const sectionOrder = () => sections.map((s) => s.id).join();

    async function putSections() {
      const res = await fetch(sectionsUrl, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(layout()),
      });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
    }

    function saveSections() {
      clearTimeout(saveTimer);
      saveTimer = setTimeout(() => {
        saveTimer = null;
        putSections().catch((e) => window.alert("Could not save buckets: " + e.message));
      }, 200);
    }

    // Puts a newly uploaded document in a section. The layout is read afresh first, as others working in the
    // workspace may have changed it during a long upload.
    addToSection = async (docId, sectionId) => {
      if (saveTimer) { // a change made here that is still waiting to be saved goes first
        clearTimeout(saveTimer);
        saveTimer = null;
        await putSections();
      }
      const res = await fetch(sectionsUrl);
      if (!res.ok) throw new Error(res.statusText);
      const latest = await res.json();
      const section = latest.find((s) => s.id === sectionId);
      if (!section) throw new Error("the bucket no longer exists");
      section.documents.push(docId);
      takeLayout(latest);
      await putSections();
    };

    function moveDocToSection(docId, sectionId) {
      for (const sec of sections) sec.documents = sec.documents.filter((id) => id !== docId);
      generalOrder = generalOrder.filter((id) => id !== docId);
      if (sectionId) sections.find((s) => s.id === sectionId).documents.push(docId);
      saveSections();
      render();
    }

    // Puts a card just before or after another one, in whichever bucket that one is.
    function placeDoc(docId, targetId, after) {
      const wrap = cards.get(targetId).closest(".report-section");
      const sectionId = wrap.dataset.sectionId || null;
      const shown = Array.from(wrap.querySelectorAll(".report-card"), (c) => c.dataset.docId);
      const order = window.placeBeside(shown, docId, targetId, after);
      for (const sec of sections) sec.documents = sec.documents.filter((id) => id !== docId);
      generalOrder = generalOrder.filter((id) => id !== docId);
      // Anything listed there that this page isn't showing stays listed, after the rest.
      const sec = sections.find((s) => s.id === sectionId);
      if (sec) sec.documents = order.concat(sec.documents.filter((id) => !order.includes(id)));
      else generalOrder = order;
      saveSections();
      render();
    }

    // The arrows: one place up or down among the named sections (General always stays first).
    function moveSection(sectionId, step) {
      const from = sections.findIndex((s) => s.id === sectionId);
      const to = from + step;
      if (from < 0 || to < 0 || to >= sections.length) return; // already first or last
      [sections[from], sections[to]] = [sections[to], sections[from]];
      saveSections();
      render();
      // Keep hold of the arrow (the other one, at either end), which also keeps the section in view.
      const arrows = [...sectionsEl.querySelectorAll(`.report-section[data-section-id="${CSS.escape(sectionId)}"] .section-move`)];
      const used = arrows[step < 0 ? 0 : 1];
      const next = used.disabled ? arrows.find((b) => !b.disabled) : used;
      if (next) next.focus();
    }

    // Jumps to a bucket, listed by name.
    function bucketIndex() {
      const nav = document.createElement("nav");
      nav.className = "bucket-index";
      nav.setAttribute("aria-label", "Buckets");
      for (const sec of sections) {
        const link = document.createElement("button");
        link.type = "button";
        link.textContent = sec.name;
        link.addEventListener("click", () => sectionsEl.querySelector(`.report-section[data-section-id="${CSS.escape(sec.id)}"]`)
          .scrollIntoView({ behavior: "smooth", block: "start" }));
        nav.appendChild(link);
      }
      return nav;
    }

    function buildSection(title, sectionId) {
      const wrap = document.createElement("section");
      wrap.className = "report-section";
      if (sectionId) wrap.dataset.sectionId = sectionId;
      const head = document.createElement("div");
      head.className = "report-section-head";
      head.innerHTML = sectionId && canArrange
        ? '<span class="section-handle" title="Drag to reorder">&#8942;&#8942;</span><h3 class="section-title"></h3><button type="button" class="section-move" data-step="-1" title="Move bucket up" aria-label="Move bucket up">&#9650;</button><button type="button" class="section-move" data-step="1" title="Move bucket down" aria-label="Move bucket down">&#9660;</button><button type="button" class="section-rename" title="Rename bucket">Rename</button><button type="button" class="section-delete card-delete-btn" title="Delete bucket (documents move to General)">✕</button>'
        : '<h3 class="section-title"></h3>';
      head.querySelector(".section-title").textContent = title;
      const grid = document.createElement("div");
      grid.className = "report-grid report-section-grid";
      wrap.append(head, grid);

      // Drop zone for document cards.
      wrap.addEventListener("dragover", (e) => {
        if (!dragDocId) return;
        e.preventDefault();
        wrap.classList.add("drop-target");
      });
      wrap.addEventListener("dragleave", (e) => {
        if (!wrap.contains(e.relatedTarget)) wrap.classList.remove("drop-target");
      });
      wrap.addEventListener("drop", (e) => {
        if (!dragDocId) return;
        e.preventDefault();
        wrap.classList.remove("drop-target");
        if (cards.get(dragDocId).closest(".report-section") === wrap) return; // let go between its own neighbours
        moveDocToSection(dragDocId, sectionId || null);
      });

      if (sectionId && canArrange) {
        const sec = sections.find((s) => s.id === sectionId);
        const handle = head.querySelector(".section-handle");
        handle.addEventListener("mousedown", () => { wrap.draggable = true; });
        handle.addEventListener("mouseup", () => { wrap.draggable = false; });
        // Saved when the drag ends, wherever that is: by then the section being dragged is usually under the pointer
        // itself, so no "drop" can be counted on.
        wrap.addEventListener("dragend", () => {
          wrap.draggable = false;
          wrap.classList.remove("dragging");
          if (dragSectionId !== sectionId) return; // a card's drag ending
          dragSectionId = null;
          if (sectionOrder() !== orderBeforeDrag) { saveSections(); render(); }
        });
        wrap.addEventListener("dragstart", (e) => {
          if (!wrap.draggable || dragDocId) return;
          dragSectionId = sectionId;
          orderBeforeDrag = sectionOrder();
          wrap.classList.add("dragging");
          e.dataTransfer.effectAllowed = "move";
          e.dataTransfer.setData("text/plain", sectionId);
        });
        wrap.addEventListener("dragover", (e) => {
          if (!dragSectionId || dragSectionId === sectionId) return;
          e.preventDefault();
          const rect = wrap.getBoundingClientRect();
          const before = e.clientY < rect.top + rect.height / 2;
          const from = sections.findIndex((s) => s.id === dragSectionId);
          let to = sections.findIndex((s) => s.id === sectionId) + (before ? 0 : 1);
          if (from < to) to--;
          if (from === to) return;
          const [moved] = sections.splice(from, 1);
          sections.splice(to, 0, moved);
          const dragged = sectionsEl.querySelector(".report-section.dragging");
          sectionsEl.insertBefore(dragged, before ? wrap : wrap.nextSibling);
        });
        head.querySelectorAll(".section-move").forEach((btn) => {
          const step = Number(btn.dataset.step);
          const to = sections.indexOf(sec) + step;
          btn.disabled = to < 0 || to >= sections.length;
          btn.addEventListener("click", () => moveSection(sectionId, step));
        });
        head.querySelector(".section-rename").addEventListener("click", () => {
          const name = window.prompt("Bucket name", sec.name);
          if (name && name.trim()) { sec.name = name.trim().slice(0, 80); saveSections(); render(); }
        });
        wireConfirmDelete(head.querySelector(".section-delete"), () => {
          sections = sections.filter((s) => s.id !== sectionId);
          saveSections();
          render();
        });
      }
      sectionsEl.appendChild(wrap);
      return grid;
    }

    function render() {
      // Park the cards back in the pool so clearing the sections doesn't discard them.
      cards.forEach((card) => pool.appendChild(card));
      sectionsEl.innerHTML = "";
      const placed = new Set();
      const cardsFor = (ids) => ids.filter((id) => cards.has(id) && !placed.has(id) && placed.add(id));
      const sectionIds = sections.map((sec) => cardsFor(sec.documents));
      const general = cardsFor(generalOrder);
      general.push(...Array.from(cards.keys()).filter((id) => !placed.has(id)));
      const fill = (grid, ids) => {
        for (const id of ids) {
          const card = cards.get(id);
          grid.appendChild(card);
          card.draggable = canArrange;
        }
      };
      // General is only titled when buckets exist, but is always a valid drop target for moving cards back.
      fill(buildSection("General", null), general);
      if (!sections.length) sectionsEl.firstChild.querySelector(".report-section-head").style.display = "none";
      if (sections.length > 1) sectionsEl.appendChild(bucketIndex());
      sections.forEach((sec, i) => fill(buildSection(sec.name, sec.id), sectionIds[i]));
    }

    cards.forEach((card, id) => {
      card.addEventListener("dragstart", (e) => {
        dragDocId = id;
        card.classList.add("dragging");
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", id);
        e.stopPropagation();
      });
      card.addEventListener("dragend", () => { dragDocId = null; card.classList.remove("dragging"); });
      window.cardDropTarget(card, () => dragDocId && dragDocId !== id && canArrange,
        (after) => { placeDoc(dragDocId, id, after); dragDocId = null; });
    });

    // A section may be let go anywhere among the sections (without this the browser animates it "snapping back").
    sectionsEl.addEventListener("dragover", (e) => { if (dragSectionId) e.preventDefault(); });
    sectionsEl.addEventListener("drop", (e) => { if (dragSectionId) e.preventDefault(); });

    if (addSectionBtn) {
      addSectionBtn.disabled = true;
      addSectionBtn.addEventListener("click", () => {
        const name = window.prompt("New bucket name");
        if (!name || !name.trim()) return;
        sections.unshift({ id: "s" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6), name: name.trim().slice(0, 80), documents: [] });
        saveSections();
        render();
      });
    }

    render();
    fetch(sectionsUrl)
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(res.statusText))))
      .then((server) => {
        takeLayout(server);
        canArrange = Boolean(sectionsEl.dataset.canArrange);
        if (addSectionBtn) addSectionBtn.disabled = false;
        render();
      })
      .catch((e) => console.error("Could not load buckets", e));
  }

  // ---- Files dragged in from the computer ----
  // Let go on a named section, they are uploaded into it; anywhere else on the page, into General.
  if (uploadSubmit) {
    const landing = document.querySelector(".doc-landing");
    let dropZone = null; // what is highlighted as the place the files would go
    const hasFiles = (e) => Array.from(e.dataTransfer.types).includes("Files");
    // Not while an upload is under way or a dialog is open, nor for someone who may not add documents here.
    const canDrop = () => !uploadSubmit.disabled && !uploadSubmit.hidden && !document.querySelector(".modal-overlay.open");
    const zoneAt = (target) => (target.closest && target.closest(".report-section[data-section-id]"))
      || document.querySelector(".report-section:not([data-section-id])") || landing;

    function highlight(zone) {
      if (dropZone && dropZone !== zone) dropZone.classList.remove("drop-target");
      if (zone) zone.classList.add("drop-target");
      dropZone = zone;
    }

    document.addEventListener("dragover", (e) => {
      if (!hasFiles(e)) return; // a card or section being moved
      e.preventDefault(); // otherwise letting go opens the file in place of this page
      const allowed = canDrop();
      e.dataTransfer.dropEffect = allowed ? "copy" : "none";
      highlight(allowed ? zoneAt(e.target) : null);
    });
    document.addEventListener("dragleave", (e) => { if (!e.relatedTarget) highlight(null); }); // left the window
    document.addEventListener("drop", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      highlight(null);
      if (canDrop()) uploadFiles(Array.from(e.dataTransfer.files), zoneAt(e.target).dataset.sectionId || null);
    });
  }

  // Text or image PDF, on each card: an "A", a landscape, or both, as on a paint program's tools. The server works it
  // out the first time (one at a time: it reads the file).
  const icon = (shapes) => `<svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">${shapes}</svg>`;
  const TEXT_KINDS = {
    text: [icon('<path d="M4 17 10 3l6 14M6.5 12h7M2.5 17h3.5M14 17h3.5"/>'),
      "Text PDF: every page has text that can be searched and selected"],
    image: [icon('<rect x="2" y="3" width="16" height="14" rx="1.5"/><circle cx="13.5" cy="7.5" r="1.6"/><path d="m2.5 15 5-6 4 5 2-2 4 4"/>'),
      "Image PDF: the pages are pictures, with no text to search"],
    mixed: [icon('<path d="M10 14H2.5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1H13a1 1 0 0 1 1 1v4.5"/><circle cx="10" cy="5.3" r="1.2"/><path d="m2 12 3.5-4.5 3.5 4"/><path d="M10.5 18.5 14.5 9.5l4 9M12 15.5h5"/>'),
      "Mixed PDF: some pages have text; others are only pictures"],
  };
  const showKind = (el, kind) => {
    const [svg, title] = TEXT_KINDS[kind] || ["", ""];
    el.dataset.kind = kind;
    el.innerHTML = svg; // one of the fixed drawings above
    el.title = title;
    if (svg) {
      el.setAttribute("role", "img");
      el.setAttribute("aria-label", title);
    }
  };
  const kindEls = Array.from(document.querySelectorAll(".text-kind"));
  kindEls.forEach((el) => showKind(el, el.dataset.kind));
  (async () => {
    for (const el of kindEls.filter((e) => !e.dataset.kind)) {
      try {
        const res = await fetch(el.dataset.url);
        if (res.ok) showKind(el, (await res.json()).kind);
      } catch (e) { /* left unmarked */ }
    }
  })();

  document.querySelectorAll(".doc-card-delete").forEach((btn) => {
    wireConfirmDelete(btn, async () => {
      const docId = btn.dataset.docId;
      try {
        const res = await fetch(`/api/document/${encodeURIComponent(docId)}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || "Delete failed");
        location.reload();
      } catch (err) {
        window.alert("Could not delete document: " + err.message);
        clearTimeout(btn._confirmTimer);
        btn.classList.remove("confirming");
        btn.textContent = "✕";
      }
    });
  });
})();

// Edit a document's case associations from its card.
document.querySelectorAll(".card-cases-btn").forEach((btn) => {
  btn.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const split = (v) => (v ? v.split(",") : []);
    window.openCaseLinks({
      kind: "doc",
      id: btn.dataset.docId,
      causeIds: split(btn.dataset.causeIds),
      caseIds: split(btn.dataset.caseIds),
      onChange: (ids) => { btn.dataset.caseIds = ids.join(","); },
    });
  });
});
