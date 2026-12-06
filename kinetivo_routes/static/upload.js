// Resumable chunked upload for the admin "new route" page.
(function () {
  "use strict";
  const form = document.getElementById("upload-form");
  if (!form) return;
  const csrf = form.dataset.csrf;
  // Chunk size adapts so one request takes about 10 s: well below the
  // 60 s read timeout of a default Traefik v3 entrypoint, even on slow lines.
  const maxChunk = parseInt(form.dataset.chunk, 10);
  const minChunk = 256 * 1024;
  let chunkSize = Math.min(maxChunk, 4 * 1024 * 1024);
  const maxSize = parseInt(form.dataset.max, 10);
  const progressBox = document.getElementById("upload-progress");
  const errorBox = document.getElementById("upload-error");
  const button = document.getElementById("upload-button");

  function mode() { return form.querySelector("input[name=mode]:checked").value; }
  form.querySelectorAll("input[name=mode]").forEach(function (r) {
    r.addEventListener("change", function () {
      form.querySelectorAll("fieldset[data-mode]").forEach(function (fs) {
        fs.hidden = fs.dataset.mode !== mode();
      });
    });
  });

  function showError(msg) { errorBox.textContent = msg; errorBox.hidden = false; }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function fmt(n) { return (n / 1048576).toFixed(1).replace(".", ",") + " MB"; }

  async function api(method, url, body, isJson) {
    const headers = { "X-CSRF-Token": csrf };
    if (isJson) headers["Content-Type"] = "application/json";
    else if (body) headers["Content-Type"] = "application/octet-stream";
    const res = await fetch(url, { method: method, headers: headers, body: body, credentials: "same-origin" });
    let data = {};
    try { data = await res.json(); } catch (e) { /* not json */ }
    return { status: res.status, data: data };
  }

  function resumeKey(file) { return "kr-upload:" + file.name + ":" + file.size + ":" + file.lastModified; }

  async function uploadFile(file, bar, label) {
    if (file.size > maxSize) throw new Error(file.name + " ist zu groß.");
    const key = resumeKey(file);
    let id = localStorage.getItem(key);
    let offset = 0;
    if (id) {
      const st = await api("GET", "/admin/uploads/" + id);
      if (st.status === 200 && st.data.size === file.size) offset = st.data.received;
      else id = null;
    }
    if (!id) {
      const cr = await api("POST", "/admin/uploads", JSON.stringify({ filename: file.name, size: file.size }), true);
      if (cr.status !== 201) throw new Error(cr.data.error || ("Upload konnte nicht angelegt werden (" + cr.status + ")."));
      id = cr.data.id;
      localStorage.setItem(key, id);
    }
    let failures = 0;
    while (offset < file.size) {
      const end = Math.min(offset + chunkSize, file.size);
      let res;
      const started = Date.now();
      try {
        res = await api("PUT", "/admin/uploads/" + id + "?offset=" + offset, file.slice(offset, end));
      } catch (e) {
        res = { status: 0, data: {} };
      }
      if (res.status === 200) {
        const seconds = Math.max(0.05, (Date.now() - started) / 1000);
        const rate = (res.data.received - offset) / seconds;
        chunkSize = Math.max(minChunk, Math.min(maxChunk, Math.round(rate * 10)));
        offset = res.data.received;
        failures = 0;
      } else if (res.status === 409 && typeof res.data.received === "number") {
        offset = res.data.received;
        await sleep(500);
      } else if (res.status === 0 || res.status >= 500 || res.status === 429) {
        failures += 1;
        chunkSize = Math.max(minChunk, Math.floor(chunkSize / 2));
        if (failures > 10) throw new Error("Verbindung zu instabil. Bitte erneut auf „Hochladen“ klicken.");
        label.textContent = file.name + ": Verbindungsfehler, neuer Versuch " + failures + " …";
        await sleep(Math.min(30000, 1000 * Math.pow(2, failures)));
        const st = await api("GET", "/admin/uploads/" + id);
        if (st.status === 200) offset = st.data.received;
        continue;
      } else {
        if (res.status === 404) localStorage.removeItem(key);
        throw new Error(file.name + ": " + (res.data.error || ("Fehler " + res.status)));
      }
      bar.value = offset / file.size;
      label.textContent = file.name + ": " + fmt(offset) + " von " + fmt(file.size);
    }
    return { id: id, key: key };
  }

  form.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    errorBox.hidden = true;
    const names = mode() === "zip" ? ["zip"] : ["xml", "gpx", "video"];
    const files = {};
    for (const n of names) {
      const input = form.querySelector("input[name=" + n + "]");
      if (!input.files.length) { showError("Bitte alle Dateien auswählen."); return; }
      files[n] = input.files[0];
    }
    button.disabled = true;
    progressBox.textContent = "";
    const done = {};
    try {
      for (const n of names) {
        const row = document.createElement("div");
        const label = document.createElement("div");
        const bar = document.createElement("progress");
        bar.max = 1; bar.value = 0;
        label.textContent = files[n].name;
        row.appendChild(label); row.appendChild(bar);
        progressBox.appendChild(row);
        done[n] = await uploadFile(files[n], bar, label);
      }
      const body = new URLSearchParams();
      body.set("csrf_token", csrf);
      body.set("mode", mode());
      for (const n of names) body.set(n + "_upload", done[n].id);
      const res = await fetch("/admin/routes", { method: "POST", body: body, credentials: "same-origin" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || ("Fehler " + res.status));
      for (const n of names) localStorage.removeItem(done[n].key);
      window.location.href = data.url;
    } catch (e) {
      showError(e.message);
      button.disabled = false;
    }
  });
})();
