const $ = (id) => document.getElementById(id);
const SWITCHES = {
  privacy: "Privacy (obiettivo oscurato)",
  motion: "Rilevamento movimento della telecamera",
  autotrack: "Segui chi si muove",
  alarm: "Allarme automatico",
  led: "Luce di stato",
};
const LABELS = {person: "Persona", car: "Auto", dog: "Cane", cat: "Gatto", manuale: "Registrazione manuale"};
const CAPTURE = {both: "Foto e video", photo: "Solo foto", video: "Solo video"};
let cameras = [], current = null, editing = null, quality = "", tab = "cameras";

/* --- Base --- */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

let toastTimer;
function toast(text) {
  // Un dialog modale copre il resto della pagina: il messaggio va dentro.
  const open = [...document.querySelectorAll("dialog[open]")].pop();
  (open || document.body).append($("toast"));
  $("toast").textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("toast").textContent = ""), 5000);
}

async function api(path, method = "GET", body) {
  let r;
  try {
    r = await fetch("/api/" + path, {
      method,
      headers: {"X-C210": "1", ...(body && !(body instanceof Blob) && {"Content-Type": "application/json"})},
      body: body instanceof Blob ? body : body && JSON.stringify(body),
    });
  } catch {
    throw new Error("Raspberry non raggiungibile. Controlla la connessione e Tailscale.");
  }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "login") showLogin();
  if (!r.ok) {
    const d = data.detail;
    throw new Error(typeof d === "string" ? d : Array.isArray(d) ? "Controlla i dati: " + d.map((e) => e.loc.at(-1)).join(", ") : "Errore " + r.status);
  }
  return data;
}

/** Collega un'azione a un pulsante: lo blocca mentre lavora e mostra gli errori. */
function onClick(node, fn) {
  node.addEventListener("click", async () => {
    node.disabled = true;
    try { await fn(); } catch (e) { toast(e.message); } finally { node.disabled = false; }
  });
}
function onSubmit(form, fn) {
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const button = form.querySelector("button.primary, button:not([type])");
    const error = form.querySelector(".error");
    if (error) error.textContent = "";
    button.disabled = true;
    try { await fn(Object.fromEntries(new FormData(form))); }
    catch (e) { error ? (error.textContent = e.message) : toast(e.message); }
    finally { button.disabled = false; }
  });
}
const afterRestart = (r, text) =>
  toast(r.restarted ? text + " Frigate si riavvia: circa un minuto." : text + " Frigate non ha risposto: riavvialo da Sistema.");

/* --- Accesso --- */
function showLogin() {
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  $("app").hidden = true;
  $("login").hidden = false;
}
onSubmit($("login"), async ({password}) => {
  await api("login", "POST", {password});
  $("login").reset();
  await start();
});
onClick($("logout"), async () => { await api("logout", "POST"); showLogin(); });

/* --- Sezioni --- */
document.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => openTab(b.dataset.tab)));
function openTab(name) {
  tab = name;
  document.querySelectorAll("[data-tab]").forEach((b) =>
    b.dataset.tab === name ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current"));
  for (const id of ["cameras", "events", "system"]) $(id).hidden = id !== name;
  if (name === "events") loadEvents(true).catch((e) => toast(e.message));
  if (name === "system") loadSystem(true).catch((e) => toast(e.message));
}

/* --- Telecamere --- */
async function loadCameras() {
  cameras = await api("cameras");
  $("grid").replaceChildren(...cameras.map((cam) => {
    const status = el("span", {textContent: "In attesa dell'immagine…"});
    const img = el("img", {alt: "", hidden: true});
    img.dataset.cam = cam.id;
    img.onload = () => { img.hidden = false; status.hidden = true; };
    img.onerror = () => { img.hidden = true; status.hidden = false; status.textContent = "Nessuna immagine"; };
    const tile = el("button", {className: "tile"},
      el("span", {className: "shot"}, img, status),
      el("span", {className: "caption"}, cam.name, el("small", {textContent: "Apri diretta"})));
    tile.addEventListener("click", () => openViewer(cam));
    return el("div", {className: cam.active ? "card" : "card off"}, tile, ...cameraControls(cam));
  }));
  if (!cameras.length)
    $("grid").append(el("p", {className: "empty", textContent: "Nessuna telecamera. Premi «Aggiungi telecamera»: le Tapo accese nella tua rete vengono cercate in automatico."}));
  $("event-camera").replaceChildren(el("option", {value: "", textContent: "Tutte"}),
    ...cameras.map((c) => el("option", {value: c.id, textContent: c.name})));
  refreshShots();
}
function cameraControls(cam) {
  const box = el("input", {type: "checkbox", checked: cam.active});
  box.setAttribute("role", "switch");
  box.addEventListener("change", async () => {
    box.disabled = true;
    try { activeResult(await api(`cameras/${cam.id}/active`, "POST", {value: box.checked}), box.checked, cam.name); }
    catch (e) { toast(e.message); }
    await loadCameras().catch(() => {});
  });
  const mode = el("select", {}, ...Object.entries(CAPTURE).map(([value, textContent]) => el("option", {value, textContent})));
  mode.value = cam.capture;
  mode.addEventListener("change", async () => {
    mode.disabled = true;
    try {
      const r = await api(`cameras/${cam.id}/capture`, "POST", {mode: mode.value});
      cam.capture = mode.value;
      toast(`${cam.name}: ${CAPTURE[mode.value].toLowerCase()}.` + (r.synced ? "" : LATER));
    } catch (e) { mode.value = cam.capture; toast(e.message); }
    mode.disabled = false;
  });
  return [
    el("label", {className: "row"}, cam.active ? "Attiva" : "Disattivata", box),
    el("label", {className: "row"}, "Quando vede qualcosa", mode),
  ];
}
const LATER = " Frigate non risponde: sarà applicato appena torna attivo.";
function activeResult({synced, lens_failed}, value, who) {
  let text = `${who}: ${value ? "attivazione" : "disattivazione"} ${synced ? "eseguita." : "salvata."}`;
  if (!synced) text += LATER;
  if (lens_failed.length)
    text += ` Obiettivo ${value ? "non scoperto" : "non coperto"} su: ${lens_failed.join(", ")}.`;
  toast(text);
}
function refreshShots() {
  if (document.hidden || tab !== "cameras" || document.querySelector("dialog[open]") || $("app").hidden) return;
  document.querySelectorAll("img[data-cam]").forEach((img) => (img.src = `/api/cameras/${img.dataset.cam}/latest.jpg?t=${Date.now()}`));
}
setInterval(refreshShots, 5000);

async function setAll(value) {
  activeResult(await api("active", "POST", {value}), value, "Tutte le telecamere");
  await loadCameras();
}
onClick($("all-on"), () => setAll(true));
onClick($("all-off"), () => setAll(false));

/* --- Diretta e comandi --- */
let playerClass;
async function startVideo() {
  $("v-video").replaceChildren();
  const cam = current;
  try {
    playerClass ??= (await import("/live/video-rtc.js")).VideoRTC;
    if (!customElements.get("live-video")) customElements.define("live-video", class extends playerClass {});
  } catch {
    playerClass = undefined;
    $("v-error").textContent = "Diretta non disponibile: Frigate potrebbe essere in riavvio.";
    return;
  }
  if (current !== cam || !cam) return;
  const player = document.createElement("live-video");
  player.mode = "mse,hls,mjpeg";
  player.src = new URL(`/live/api/ws?src=${cam.id}${quality}`, location.href).href;
  $("v-video").replaceChildren(player);
}

function openViewer(cam) {
  current = cam;
  quality = "";
  $("v-quality").textContent = "Passa a bassa qualità";
  $("v-name").textContent = cam.name;
  $("v-error").textContent = "";
  $("v-photo").href = `/api/cameras/${cam.id}/snapshot.jpg`;
  $("v-switches").replaceChildren();
  $("v-presets").replaceChildren();
  $("viewer").showModal();
  startVideo();
  loadState();
}
async function loadState() {
  const cam = current;
  let s;
  try { s = await api(`cameras/${cam.id}/state`); }
  catch (e) { if (current === cam) $("v-error").textContent = e.message; return; }
  if (current !== cam) return;
  $("v-switches").replaceChildren(...Object.entries(SWITCHES).filter(([k]) => s[k] !== null).map(([key, label]) => {
    const box = el("input", {type: "checkbox", checked: s[key]});
    box.setAttribute("role", "switch");
    box.addEventListener("change", async () => {
      box.disabled = true;
      try { await command(`switch/${key}`, {value: box.checked}); }
      catch (e) { box.checked = !box.checked; toast(e.message); }
      box.disabled = false;
    });
    return el("label", {className: "row"}, label, box);
  }));
  $("v-night").parentElement.hidden = s.night === null;
  if (s.night) $("v-night").value = s.night;
  const presets = Object.entries(s.presets || {});
  $("v-presets").replaceChildren(...presets.map(([id, name]) => {
    const go = el("button", {textContent: name});
    const del = el("button", {textContent: "✕", ariaLabel: `Elimina posizione ${name}`});
    onClick(go, () => command("preset", {op: "go", value: id}));
    onClick(del, async () => {
      if (!confirm(`Eliminare la posizione «${name}»?`)) return;
      await command("preset", {op: "delete", value: id});
      await loadState();
    });
    return el("span", {className: "preset"}, go, del);
  }));
  if (!presets.length) $("v-presets").append(el("span", {className: "hint", textContent: "Nessuna posizione salvata."}));
}
const command = (path, body) => api(`cameras/${current.id}/${path}`, "POST", body);

document.querySelectorAll("[data-move]").forEach((b) =>
  onClick(b, () => command("move", {direction: b.dataset.move, degrees: +$("v-step").value})));
$("v-night").addEventListener("change", () => command("night", {mode: $("v-night").value}).catch((e) => toast(e.message)));
onClick($("v-quality"), async () => {
  quality = quality ? "" : "_sub";
  $("v-quality").textContent = quality ? "Passa ad alta qualità" : "Passa a bassa qualità";
  await startVideo();
});
onClick($("v-record"), async () => { await command("record"); toast("Registrazione avviata: tra un minuto la trovi in Eventi."); });
onClick($("v-siren"), async () => {
  if (confirm("Far suonare la sirena adesso?")) { await command("action/siren_on"); toast("Sirena attivata."); }
});
onClick($("v-siren-off"), async () => { await command("action/siren_off"); toast("Sirena fermata."); });
onClick($("v-calibrate"), async () => { await command("action/calibrate"); toast("Ricalibrazione avviata."); });
onClick($("v-reboot"), async () => {
  if (confirm(`Riavviare «${current.name}»? Resterà offline per circa un minuto.`)) { await command("action/reboot"); toast("Riavvio inviato."); }
});
onClick($("v-delete"), async () => {
  if (!confirm(`Rimuovere «${current.name}» dalla dashboard?`)) return;
  const r = await api(`cameras/${current.id}`, "DELETE");
  $("viewer").close();
  await loadCameras();
  afterRestart(r, "Telecamera rimossa.");
});
onSubmit($("v-preset-form"), async ({name}) => {
  await command("preset", {op: "save", value: name});
  $("v-preset-form").reset();
  await loadState();
});
$("v-close").addEventListener("click", () => $("viewer").close());
$("viewer").addEventListener("close", () => { current = null; $("v-video").replaceChildren(); loadCameras().catch(() => {}); });

/* --- Aggiungi / modifica --- */
function openEditor(cam) {
  editing = cam;
  const form = $("camera-form");
  form.reset();
  form.querySelector(".error").textContent = "";
  $("e-title").textContent = cam ? "Modifica telecamera" : "Aggiungi telecamera";
  $("e-discover").hidden = !!cam;
  $("found").replaceChildren();
  form.password.required = !cam;
  form.password.placeholder = cam ? "Lascia vuoto per non cambiarla" : "";
  form.cloud_password.placeholder = cam?.has_cloud_password ? "Salvata: lascia vuoto per non cambiarla" : "";
  if (cam) for (const k of ["name", "host", "user"]) form[k].value = cam[k];
  $("editor").showModal();
  if (!cam) $("scan").click();
}
onClick($("add"), () => openEditor(null));
$("v-edit").addEventListener("click", () => { const cam = current; $("viewer").close(); openEditor(cam); });
$("e-cancel").addEventListener("click", () => $("editor").close());
onClick($("scan"), async () => {
  $("found").textContent = "Ricerca in corso…";
  let result;
  try { result = await api("discover"); } catch (e) { $("found").textContent = e.message; return; }
  const {found, subnet} = result;
  if (!found.length) { $("found").textContent = `Nessuna nuova telecamera in ${subnet}. Scrivi l'IP a mano.`; return; }
  const form = $("camera-form");
  $("found").replaceChildren(...found.map((ip) => {
    const b = el("button", {type: "button", textContent: ip});
    b.addEventListener("click", () => { form.host.value = ip; form.name.focus(); });
    return b;
  }));
  if (!form.host.value) form.host.value = found[0];
});
onSubmit($("camera-form"), async (data) => {
  const r = editing ? await api(`cameras/${editing.id}`, "PATCH", data) : await api("cameras", "POST", data);
  $("editor").close();
  await loadCameras();
  afterRestart(r, "Telecamera salvata.");
});

/* --- Eventi --- */
let oldest = null;
async function loadEvents(reset) {
  const params = new URLSearchParams({limit: 24, camera: $("event-camera").value});
  if (!reset && oldest) params.set("before", oldest);
  const list = await api("events?" + params);
  const names = Object.fromEntries(cameras.map((c) => [c.id, c.name]));
  // Con end_time nel futuro la registrazione manuale è ancora in corso.
  const done = (ev) => ev.end_time && ev.end_time + 15 < Date.now() / 1000;
  const tiles = list.filter((ev) => ev.has_clip || ev.has_snapshot || !ev.end_time).map((ev) => {
    const when = new Date(ev.start_time * 1000).toLocaleString("it-IT", {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"});
    const title = `${ev.sub_label || LABELS[ev.label] || ev.label}, ${names[ev.camera] || ev.camera}`;
    const tile = el("button", {className: "tile", disabled: !done(ev)},
      el("span", {className: "shot"}, el("img", {src: `/api/events/${ev.id}/thumbnail.jpg`, alt: "", loading: "lazy"})),
      el("span", {className: "caption"}, title, el("small", {textContent: done(ev) ? `${when} · ${ev.has_clip ? "video" : "foto"}` : "In corso"})));
    tile.addEventListener("click", () => {
      $("p-title").textContent = `${title}, ${when}`;
      $("player").querySelector(".error").textContent = "";
      const photo = `/api/events/${ev.id}/photo.jpg`;
      $("p-video").hidden = $("p-download").hidden = !ev.has_clip;
      $("p-photo").hidden = ev.has_clip;
      $("p-photo-download").hidden = !ev.has_snapshot;
      if (ev.has_clip) $("p-video").src = `/api/events/${ev.id}/clip.mp4`;
      else $("p-photo").src = photo;
      $("p-photo-download").href = photo;
      $("p-photo-download").download = `${ev.id}.jpg`;
      $("p-download").href = `/api/events/${ev.id}/clip.mp4?download=true`;
      $("player").showModal();
    });
    return tile;
  });
  if (reset) $("event-list").replaceChildren();
  $("event-list").append(...tiles);
  if (reset && !list.length) $("event-list").append(el("p", {className: "empty", textContent: "Nessun evento registrato."}));
  if (list.length) oldest = list.at(-1).start_time;
  $("more").hidden = list.length < 24;
}
$("event-camera").addEventListener("change", () => loadEvents(true).catch((e) => toast(e.message)));
onClick($("more"), () => loadEvents(false));
$("p-video").addEventListener("error", () => {
  if ($("player").open) $("player").querySelector(".error").textContent = "Clip non disponibile.";
});
$("p-close").addEventListener("click", () => $("player").close());
$("player").addEventListener("close", () => { $("p-video").removeAttribute("src"); $("p-video").load(); $("p-photo").removeAttribute("src"); });

/* --- Sistema --- */
async function loadSystem(fillForm) {
  const s = await api("system");
  const gb = (mb) => (mb / 1024).toFixed(0) + " GB";
  const rows = [["Frigate", s.online ? "Attivo, versione " + s.version : "Non risponde (forse in riavvio)"]];
  if (s.disk_total) rows.push(["Spazio registrazioni", `${gb(s.disk_used)} usati su ${gb(s.disk_total)}`]);
  if (s.cpu) rows.push(["Processore", s.cpu + "%"], ["Memoria", s.memory + "%"]);
  for (const c of cameras) if (s.fps) rows.push([c.name, s.fps[c.id] > 0 ? "Video in arrivo" : "Nessun video"]);
  $("stats").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", {textContent: k}), el("dd", {textContent: v})]));
  if (fillForm) for (const k of ["event_days", "continuous_days"]) $("settings")[k].value = s.settings[k];
  if (!fillForm) return;
  const box = $("settings").faces;
  box.checked = s.settings.faces;
  box.disabled = s.faces_support === "no";
  $("faces-hint").textContent = {
    yes: "Riconosce le persone vicine di cui hai caricato le foto.",
    experimental: "Sperimentale sul Raspberry: se dopo il riavvio Frigate non torna attivo, spegnilo e salva di nuovo.",
    no: "Non disponibile: questo processore non ha le istruzioni AVX2.",
  }[s.faces_support];
  $("faces").hidden = !s.settings.faces;
  if (s.settings.faces) await loadFaces();
}
async function loadFaces() {
  let list;
  try { list = await api("faces"); } catch (e) { $("face-list").textContent = e.message; return; }
  $("face-list").replaceChildren(...list.map(({name, photos}) => {
    const del = el("button", {textContent: `Elimina ${name} (${photos} foto)`});
    onClick(del, async () => {
      if (!confirm(`Eliminare «${name}» e le sue foto?`)) return;
      await api(`faces/${encodeURIComponent(name)}`, "DELETE");
      await loadFaces();
    });
    return del;
  }));
  if (!list.length) $("face-list").textContent = "Nessuna persona aggiunta.";
}
onSubmit($("face-form"), async ({name}) => {
  const files = [...$("face-form").photos.files], failed = [];
  for (const [i, file] of files.entries()) {
    toast(`Carico la foto ${i + 1} di ${files.length}…`);
    try { await api(`faces/${encodeURIComponent(name.trim())}`, "POST", file); }
    catch (e) { failed.push(`${file.name}: ${e.message}`); }
  }
  await loadFaces();
  toast(`Foto aggiunte: ${files.length - failed.length} su ${files.length}.`);
  if (failed.length) throw new Error(failed.join(" "));
  $("face-form").reset();
});
setInterval(() => { if (tab === "system" && !document.hidden && !$("app").hidden) loadSystem(false).catch(() => {}); }, 10000);
onSubmit($("settings"), async (d) => {
  const faces = $("settings").faces.checked;
  const r = await api("settings", "PUT", {event_days: +d.event_days, continuous_days: +d.continuous_days, faces});
  $("faces").hidden = !faces;
  if (faces) $("face-list").textContent = "Disponibile appena Frigate è tornato attivo.";
  afterRestart(r, "Impostazioni salvate.");
});
onClick($("restart"), async () => {
  if (confirm("Riavviare Frigate? La registrazione si ferma per circa un minuto.")) afterRestart(await api("restart", "POST"), "Richiesta inviata.");
});
// In https (Tailscale) Frigate è sulla 8443, in casa direttamente sulla 8971.
$("frigate-link").href = `https://${location.hostname}:${location.protocol === "https:" ? 8443 : 8971}`;

/* --- Avvio --- */
async function start() {
  await loadCameras();
  $("login").hidden = true;
  $("app").hidden = false;
  openTab("cameras");
  refreshShots();
}
start().catch((e) => { showLogin(); if (e.message !== "Accesso richiesto") $("login").querySelector(".error").textContent = e.message; });
