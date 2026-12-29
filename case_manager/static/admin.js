// Admin page: role toggles on the Users tab, cause title templates. Plain
// fetch() calls against /api/admin/* -- no build step, unlike the Tiptap-based editors.
(function () {
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  async function api(url, method, body) {
    const opts = { method: method || "GET" };
    if (body !== undefined) {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || res.statusText);
    return data;
  }

  function show(el, msg) {
    el.textContent = msg || "";
    el.style.display = msg ? "" : "none";
  }

  // Same click-to-arm delete confirmation used on the reports/allegations pages.
  function wireConfirmDelete(btn, onConfirm) {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      if (!btn.classList.contains("confirming")) {
        btn.classList.add("confirming");
        btn.dataset.label = btn.textContent;
        btn.textContent = "Confirm?";
        btn._confirmTimer = setTimeout(() => {
          btn.classList.remove("confirming");
          btn.textContent = btn.dataset.label;
        }, 3000);
        return;
      }
      clearTimeout(btn._confirmTimer);
      onConfirm();
    });
  }

  // ---------------------------------------------------------------------
  // Tabs
  // ---------------------------------------------------------------------
  // The URL hash (e.g. /admin#titles) selects a tab, so other pages can link
  // straight to one; clicking a tab keeps the hash in step.
  function showTab(name) {
    const tab = $('.admin-tab[data-tab="' + name + '"]');
    if (!tab) return false;
    $$(".admin-tab").forEach((t) => t.classList.remove("active"));
    $$(".admin-panel").forEach((p) => p.classList.remove("active"));
    tab.classList.add("active");
    $("#tab-" + name).classList.add("active");
    return true;
  }
  // ---------------------------------------------------------------------
  // Agentic runs: fetched while the tab is open, again every 15 seconds while one is under way
  // ---------------------------------------------------------------------
  let runsTimer = null;
  const when = (iso) => (iso ? new Date(iso).toLocaleString([], { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }) : "\u2014");
  function lasted(seconds) {
    const m = Math.round(seconds / 60);
    return m < 60 ? m + " min" : Math.floor(m / 60) + " h " + (m % 60) + " min";
  }
  const openRuns = new Set();  // whose details are showing, kept across refreshes
  function runDetails(run) {
    const s = run.stats, t = s.tokens;
    const elapsed = (new Date(run.ended_at || Date.now()) - new Date(run.started_at)) / 1000;
    const thousands = (n) => Math.round(n / 1000) + "k";
    const lines = [
      "Setup: " + (s.merged ? "one Reviewer" : "separate Questioner and Checker") + (s.ended_early ? "; reports asked for early" : ""),
      "Time: Claude working " + lasted(s.worked) + "; queued, paused or waiting " + lasted(Math.max(elapsed - s.worked, 0)),
      "Material: " + s.documents + " documents, " + s.pages_total + " pages (" + s.not_relevant + " not relevant), " +
        s.sections_done + " of " + s.sections_total + " report sections read",
      "Findings: " + s.statuses.proved + " proved, " + s.statuses.arguable + " arguable, " + s.statuses.not_borne_out +
        " not borne out, " + s.statuses.cannot_be_tested + " cannot be tested; " + s.unchecked + " unchecked",
      "Reports: " + s.reports + " current, " + s.rewrites + " rewrites, " + s.out_of_date + " out of date",
      "Research: " + s.literature_searches + " literature searches, " + s.web_searches + " web searches, " + s.web_pages +
        " web pages read, " + s.papers + " papers saved",
      s.window ? "Context: at most " + thousands(s.context_peak) + " tokens of " + thousands(s.window) + "; condensed " +
                 s.condensed + " times" : null,
      "Interruptions: " + s.limit_pauses + " usage-limit pauses, " + s.errors + " session errors, " + s.asked_user +
        " times it asked the user",
      t ? "Tokens: " + thousands(t["new"] + t.written) + " read fresh, " + thousands(t.cached) + " re-read from cache, " +
          thousands(t.output) + " written; about $" + s.cost.toFixed(2) + " at API prices" : null,
      "", "By agent:",
      ...Object.entries(s.by_agent).map(([name, a]) =>
        "  " + name + ": " + a.sessions + " sessions, " + lasted(a.seconds) + ", " + thousands(a.tokens) + " tokens"),
      "", "Rounds:",
      ...s.rounds.map((r) => "  " + r.round + ": " + r.questions + " questions (" + r.answered + " answered), " +
                             r.upheld + " upheld, " + r.challenged + " challenged"),
      "", "Sessions (pages read and findings are the totals when each ended):",
      ...s.log.map((e, i) => "  " + (i + 1) + ". " + e.agent + (e.round ? ", round " + e.round : "") + ": " +
                             lasted(e.seconds) + ", " + e.pages + " pages, " + e.findings + " findings" +
                             (e.context ? ", context " + thousands(e.context) : ""))];
    return lines.filter((l) => l !== null).join("\n");
  }
  async function loadRuns() {
    clearTimeout(runsTimer);
    if (!$("#tab-runs").classList.contains("active")) return;
    let runs;
    try {
      runs = (await api("/api/admin/ai-runs")).runs;
    } catch (e) {
      $("#runsNote").textContent = e.message;
      return;
    }
    const body = $("#runsTableBody");
    body.textContent = "";
    runs.forEach((run) => {
      const s = run.stats, over = ["done", "failed", "stopped"].includes(run.state), t = s.tokens;
      const cells = [run.user, when(run.started_at), run.state,
        over ? "\u2014" : s.agent + (s.round ? ", round " + s.round : ""),
        s.sessions + " of " + s.limit, s.pages_done + " of " + s.pages_total,
        s.findings + " (" + s.upheld + " upheld, " + s.disputed + " disputed)", s.reports,
        lasted((new Date(run.ended_at || Date.now()) - new Date(run.started_at)) / 1000), lasted(s.worked),
        t ? Math.round((t["new"] + t.written + t.cached + t.output) / 1000) + "k" : "\u2014",
        !over && s.ends ? when(s.ends) : "\u2014"];
      const row = body.appendChild(document.createElement("tr"));
      cells.forEach((c) => { row.appendChild(document.createElement("td")).textContent = c; });
      const more = body.appendChild(document.createElement("tr"));
      const cell = more.appendChild(document.createElement("td"));
      cell.colSpan = cells.length;
      cell.style.whiteSpace = "pre-wrap";
      cell.textContent = runDetails(run);
      more.hidden = !openRuns.has(run.id);
      const toggle = row.firstChild.appendChild(document.createElement("button"));
      toggle.type = "button";
      toggle.className = "btn";
      toggle.style.marginLeft = "8px";
      toggle.textContent = "Details";
      toggle.addEventListener("click", () => {
        more.hidden = !more.hidden;
        if (more.hidden) openRuns.delete(run.id); else openRuns.add(run.id);
      });
    });
    $("#runsNote").textContent = runs.length ? "" : "No full agentic analysis has been run since this record began.";
    if (runs.some((r) => ["queued", "running", "paused"].includes(r.state))) runsTimer = setTimeout(loadRuns, 15000);
  }

  $$(".admin-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      showTab(tab.dataset.tab);
      history.replaceState(null, "", "#" + tab.dataset.tab);
      loadRuns();
    });
  });
  showTab(location.hash.slice(1));
  loadRuns();
  window.addEventListener("hashchange", () => { showTab(location.hash.slice(1)); loadRuns(); });

  // ---------------------------------------------------------------------
  // Users: last-active and disk usage formatting + role toggles
  // ---------------------------------------------------------------------
  function fmtBytes(n) {
    if (n === 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) {
      n /= 1024;
      i++;
    }
    return n.toFixed(i === 0 ? 0 : 1) + " " + units[i];
  }

  // "Active now" allows for the server noting activity only once a minute.
  function fmtLastActive(when) {
    const minutes = Math.floor((Date.now() - when) / 60000);
    const ago = (n, unit) => n + " " + unit + (n === 1 ? "" : "s") + " ago";
    if (minutes < 5) return "Active now";
    if (minutes < 60) return ago(minutes, "minute");
    if (minutes < 24 * 60) return ago(Math.floor(minutes / 60), "hour");
    return ago(Math.floor(minutes / (24 * 60)), "day");
  }

  $$("#usersTableBody td[data-last-active]").forEach((cell) => {
    if (!cell.dataset.lastActive) {
      cell.textContent = "not recorded";
      return;
    }
    const when = new Date(cell.dataset.lastActive);
    cell.textContent = fmtLastActive(when);
    cell.title = when.toLocaleString();
  });

  $$("#usersTableBody tr").forEach((row) => {
    const cell = $("td[data-disk-bytes]", row);
    const raw = cell.dataset.diskBytes;
    cell.textContent = raw === "" ? "n/a" : fmtBytes(Number(raw));
  });

  const rolesError = $("#rolesError");
  $$("#usersTableBody tr").forEach((row) => {
    const userId = row.dataset.userId;
    const adminBox = $(".role-admin", row);
    const ccBox = $(".role-content-creator", row);
    const aiBox = $(".role-ai-user", row);
    const agentBox = $(".role-agent-user", row);
    [adminBox, ccBox, aiBox, agentBox].forEach((box) => {
      box.addEventListener("change", async () => {
        show(rolesError, "");
        try {
          await api(`/api/admin/user/${encodeURIComponent(userId)}/roles`, "PUT", {
            is_admin: adminBox.checked,
            is_content_creator: ccBox.checked,
            ai_user: aiBox.checked,
            agent_user: agentBox.checked,
          });
        } catch (e) {
          box.checked = !box.checked; // put back the one that was just clicked
          show(rolesError, e.message);
        }
      });
    });
  });

  // ---------------------------------------------------------------------
  // Cause title templates
  // ---------------------------------------------------------------------
  const templateListEl = $("#titleTemplateList");
  if (templateListEl) {
    const editors = new Map(); // template card -> rich-text editor
    $$(".template-body", templateListEl).forEach((el) => {
      const card = el.closest("[data-template-id]");
      editors.set(card, window.createTitleTemplateEditor(el, el.dataset.body, () => saveTemplate(card)));
    });
    const newEditor = window.createTitleTemplateEditor($("#newTemplateBody"), "", () => $("#addTemplateBtn").click());
    async function saveTemplate(card) {
      const status = $(".role-save-status", card);
      try {
        await api("/api/cause-title-template/" + encodeURIComponent(card.dataset.templateId), "PUT",
          { name: $(".template-name", card).value, body: editors.get(card).getBody() });
        status.textContent = "Saved";
      } catch (err) {
        status.textContent = err.message;
      }
    }
    templateListEl.addEventListener("click", (e) => {
      const card = e.target.closest("[data-template-id]");
      if (card && e.target.classList.contains("template-save")) saveTemplate(card);
    });
    $$(".template-delete", templateListEl).forEach((btn) => {
      wireConfirmDelete(btn, async () => {
        const card = btn.closest("[data-template-id]");
        try {
          await api("/api/cause-title-template/" + encodeURIComponent(card.dataset.templateId), "DELETE");
          card.remove();
        } catch (err) {
          $(".role-save-status", card).textContent = err.message;
        }
      });
    });
    $("#addTemplateBtn").addEventListener("click", async () => {
      const errEl = $("#templateError");
      try {
        await api("/api/cause-title-templates", "POST",
          { name: $("#newTemplateName").value, body: newEditor.getBody() });
        show(errEl, "");
        location.reload();
      } catch (err) {
        show(errEl, err.message);
      }
    });
  }
})();
