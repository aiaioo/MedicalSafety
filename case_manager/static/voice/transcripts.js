// The AI page's list of what was said to the voice assistant about the chosen cause, and on a question started by
// voice, the way to the conversation it came from.
(function () {
  "use strict";
  const section = document.getElementById("voiceTalks");
  const list = document.getElementById("voiceList");
  const cause = document.getElementById("cause");
  const jobs = document.getElementById("jobs");
  if (!section) return;
  let shownKey = "", runs = {};

  const el = (tag, text, attrs = {}) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    return node;
  };
  const when = (iso) => new Date(iso).toLocaleString([], { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
  const WHO = { you: "You", assistant: "Assistant", opened: "Opened", run: "Started" };
  const job = (id) => document.querySelector(`.ai-card[data-job="${id}"]`);

  function line(turn) {
    const row = el("div", "", { class: "ai-exchange" });
    row.appendChild(el("strong", `${WHO[turn.who] || turn.who}: `));
    if (turn.job_id) {
      const link = el("a", turn.text, { href: `/ai/?cause=${encodeURIComponent(cause.value)}&job=${turn.job_id}` });
      link.addEventListener("click", (e) => {
        if (!job(turn.job_id)) return;
        e.preventDefault();
        job(turn.job_id).scrollIntoView({ block: "start", behavior: "smooth" });
      });
      row.appendChild(link);
    } else if (turn.link) {
      row.appendChild(el("a", turn.text, { href: turn.link }));
    } else {
      row.appendChild(document.createTextNode(turn.text));
    }
    return row;
  }

  function markRuns() {
    for (const card of jobs.querySelectorAll(".ai-card[data-job]")) {
      const talk = runs[card.dataset.job];
      if (!talk || card.querySelector(".voice-from")) continue;
      const button = el("button", "Asked by voice: see the conversation", { type: "button", class: "btn voice-from" });
      button.addEventListener("click", () => {
        const found = list.querySelector(`[data-talk="${talk}"]`);
        if (!found) return;
        section.querySelector("details").open = found.open = true;
        found.scrollIntoView({ block: "start", behavior: "smooth" });
      });
      card.appendChild(button);
    }
  }

  async function load() {
    const chosen = cause.value;
    if (!chosen) { section.hidden = true; return; }
    const res = await fetch(`/api/voice/transcripts?cause=${encodeURIComponent(chosen)}`);
    if (!res.ok || chosen !== cause.value) return;
    const { conversations } = await res.json();
    const key = JSON.stringify([chosen, conversations.map((c) => [c.id, c.turns.length])]);
    if (key === shownKey) return markRuns();
    shownKey = key;
    const open = new Set([...list.querySelectorAll("details[open]")].map((d) => d.dataset.talk));
    runs = {};
    list.textContent = "";
    section.hidden = !conversations.length;
    document.getElementById("voiceCount").textContent = `(${conversations.length})`;
    for (const talk of conversations) {
      const box = el("details", "", { class: "ai-part", "data-talk": talk.id });
      box.open = open.has(talk.id);
      const first = talk.turns.find((t) => t.who === "you");
      box.appendChild(el("summary", `${when(talk.started)}${first ? ": " + first.text.slice(0, 80) : ""}`));
      for (const turn of talk.turns) {
        if (turn.job_id) runs[turn.job_id] = talk.id;
        box.appendChild(line(turn));
      }
      const remove = el("button", "Delete this conversation", { type: "button", class: "btn" });
      remove.addEventListener("click", async () => {
        if (!window.confirm("Delete this conversation? The assistant will no longer be told what was said in it.")) return;
        await fetch(`/api/voice/transcript/${talk.id}?cause=${encodeURIComponent(chosen)}`, { method: "DELETE" });
        // Google must not take the conversation up again either
        for (const name of Object.keys(sessionStorage)) if (name.startsWith("cmVoice")) sessionStorage.removeItem(name);
        load();
      });
      box.appendChild(remove);
      list.appendChild(box);
    }
    markRuns();
  }

  cause.addEventListener("change", load);
  new MutationObserver(markRuns).observe(jobs, { childList: true, subtree: true });
  let tries = 0;
  const first = setInterval(() => { if (cause.value || ++tries > 40) { clearInterval(first); load(); } }, 250);
  setInterval(() => { if (!document.hidden) load(); }, 10000);
})();
