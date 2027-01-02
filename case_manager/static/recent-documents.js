// A page left open goes stale while documents are viewed in another tab (or comes back from the Back button as it was):
// on returning to it, regroup its document drop-downs as templates/_source_doc_options.html does.
(function () {
  "use strict";

  function regroup(select, recentIds) {
    const options = Array.from(select.querySelectorAll("option")).filter((o) => o.value);
    const byId = new Map(options.map((o) => [o.value.split("|")[0], o]));
    const recent = recentIds.filter((id) => byId.has(id)).slice(0, 5).map((id) => byId.get(id));
    if (!recent.length) return;
    // in the list's own order; one uploaded since the page loaded has no data-order and goes last
    const order = (o) => (o.dataset.order === undefined ? options.length : Number(o.dataset.order));
    const rest = options.filter((o) => !recent.includes(o)).sort((a, b) => order(a) - order(b));
    const chosen = select.value;
    select.querySelectorAll("optgroup").forEach((g) => g.remove());
    for (const [label, list] of [["Recently viewed", recent], ["Other documents", rest]]) {
      if (!list.length) continue;
      const group = document.createElement("optgroup");
      group.label = label;
      group.append(...list);
      select.append(group);
    }
    select.value = chosen;
  }

  async function refresh() {
    const selects = ["sourceSelect", "newDocSource", "docSwitchSelect"].map((id) => document.getElementById(id)).filter(Boolean);
    if (!selects.length) return;
    try {
      const res = await fetch("/api/recent-documents");
      if (!res.ok) return;
      const ids = await res.json();
      selects.forEach((select) => regroup(select, ids));
    } catch (e) {} // offline or signed out: the drop-downs stay as they are
  }

  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  window.addEventListener("pageshow", (e) => { if (e.persisted) refresh(); });
})();
