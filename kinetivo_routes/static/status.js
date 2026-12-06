// Polls the job status on the route page while import/transcode runs.
(function () {
  "use strict";
  const box = document.getElementById("status-box");
  if (!box) return;
  const status = box.dataset.status;
  if (status !== "importing" && status !== "transcoding") return;
  const bar = document.getElementById("status-bar");
  const pct = document.getElementById("status-progress");
  bar.hidden = false;
  async function poll() {
    try {
      const res = await fetch("/admin/routes/" + box.dataset.route + "/status", { headers: { Accept: "application/json" } });
      const data = await res.json();
      if (data.status !== status) { window.location.reload(); return; }
      if (data.job) {
        bar.value = data.job.progress;
        pct.textContent = Math.round(data.job.progress * 100) + " %";
      }
    } catch (e) { /* try again */ }
    setTimeout(poll, 3000);
  }
  poll();
})();
