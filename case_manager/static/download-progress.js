// A progress bar for downloads that the server prepares. downloadWithProgress(url) fetches the file in a hidden frame,
// so the browser saves it as usual and several can be under way, and asks the server how far it has got. A link
// marked data-progress does the same when clicked.
(function () {
  "use strict";
  let box = null;

  function panel() {
    if (box) return box;
    const style = document.createElement("style");
    style.textContent =
      ".dlp{position:fixed;right:12px;bottom:12px;z-index:3000;display:flex;flex-direction:column;gap:8px;width:300px;max-width:calc(100vw - 24px)}" +
      ".dlp-one{background:#fff;color:#1c2333;border:1px solid #cfd4e0;border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,.18);padding:10px 12px;font-size:13px;line-height:1.35}" +
      ".dlp-top{display:flex;justify-content:space-between;gap:8px}.dlp-top button{border:0;background:none;cursor:pointer;font-size:16px;line-height:1;color:#6b7385}" +
      ".dlp-one progress{width:100%;height:8px;margin-top:6px}.dlp-failed .dlp-text{color:#b42318}";
    document.head.appendChild(style);
    box = document.body.appendChild(document.createElement("div"));
    box.className = "dlp";
    return box;
  }

  const size = (n) => (n < 1048576 ? Math.max(1, Math.round(n / 1024)) + " KB" : (n / 1048576).toFixed(1) + " MB");

  // What to say, and how full to show the bar (null: busy, by an unknown amount).
  function describe(p) {
    if (p.state === "done") return ["Downloaded. See your browser’s downloads.", 1];
    if (p.state === "failed") return [p.error, 0];
    if (p.sent && p.size) return [`Sending: ${size(p.sent)} of ${size(p.size)}`, p.sent / p.size];
    const counted = p.total ? `${p.stage}: ${p.done} of ${p.total}` : p.stage;
    const sent = p.sent ? ` (${size(p.sent)} sent)` : "";
    return [counted + sent, p.total ? p.done / p.total : null];
  }

  window.downloadWithProgress = function (url) {
    const token = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
    const one = document.createElement("div");
    one.className = "dlp-one";
    one.setAttribute("role", "status");
    one.innerHTML = '<div class="dlp-top"><span class="dlp-text">Starting the download…</span>' +
      '<button type="button" aria-label="Hide" title="Hide (the download carries on)">×</button></div><progress max="1"></progress>';
    panel().appendChild(one);
    const text = one.querySelector(".dlp-text");
    const bar = one.querySelector("progress");
    one.querySelector("button").addEventListener("click", () => one.remove());
    const frame = document.body.appendChild(document.createElement("iframe"));
    frame.hidden = true;
    frame.src = url + (url.includes("?") ? "&" : "?") + "progress=" + token;

    const began = Date.now();
    async function ask() {
      let p = null;
      try {
        const res = await fetch(`/api/download-progress/${token}`);
        if (res.ok) p = await res.json();
      } catch (e) { /* asked again below */ }
      // The server may take a while to get to a new request; but not this long.
      if (p && p.state === "unknown" && Date.now() - began > 120000) {
        p = { state: "failed", error: "The download did not start. Reload the page and try again." };
      }
      if (p && p.state !== "unknown") {
        const [says, fraction] = describe(p);
        text.textContent = says;
        if (fraction === null) bar.removeAttribute("value"); else bar.value = fraction;
        if (p.state === "done") {
          setTimeout(() => one.remove(), 8000);
          setTimeout(() => frame.remove(), 60000); // not at once: the browser may still be taking the file in
          return;
        }
        if (p.state === "failed") {
          one.classList.add("dlp-failed");
          bar.remove();
          return;
        }
      }
      setTimeout(ask, 1500);
    }
    setTimeout(ask, 500);
  };

  document.addEventListener("click", (e) => {
    const link = e.target.closest && e.target.closest("a[data-progress]");
    if (!link || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    window.downloadWithProgress(link.getAttribute("href"));
  });
})();
