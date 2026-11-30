"use strict";

// --- helpers ---------------------------------------------------------------
const $ = (id) => document.getElementById(id);
const DETAILS = ["full", "half", "quick"];
const DETAIL_NAMES = { quick: "Quick look", half: "Half resolution", full: "Full resolution" };

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "class") node.className = v;
    else if (k in node) node[k] = v;
    else node.setAttribute(k, v);
  }
  node.append(...children.filter((c) => c != null));
  return node;
}

function bytes(n) {
  if (n == null) return "size unknown";
  return n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(n / 1e6))} MB`;
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

let toastTimer;
function toast(message) {
  // A modal dialog covers everything outside it, so show the message inside
  ($("add-dialog").open ? $("add-dialog") : document.body).append($("toast"));
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("toast").hidden = true), 7000);
}

async function request(path, body) {
  let res;
  try {
    res = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: { "X-JWST-App": "1", "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new Error("The app isn't responding. Check that its window is still open.");
  }
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.error || `The app returned an error (${res.status}).`);
  }
  return res;
}
const api = async (path, body) => (await request(path, body)).json();

// --- state -----------------------------------------------------------------
let datasets = [];
let current = null; // the open dataset
let detail = null; // which build is showing
let look = null;
const build = () => current?.builds[detail];
const isOn = () => build().filters.filter((f) => look.channels[f].on);

// --- library ---------------------------------------------------------------
async function loadDatasets() {
  datasets = (await api("/api/datasets")).datasets;
  drawLibrary();
}

function drawLibrary() {
  $("datasets").replaceChildren(...datasets.map((d) => el("li", {},
    el("button", {
      onclick: () => openDataset(d.id).catch((e) => toast(e.message)),
      "aria-current": String(current?.id === d.id),
    },
      el("strong", { textContent: d.name }),
      el("span", { class: "bands" }, ...d.filters.map((f) => {
        const i = el("i", { title: f });
        i.style.background = (current?.id === d.id && look?.channels[f] || d.look.channels[f])?.colour || "#888";
        return i;
      })),
      el("small", { textContent: `${plural(d.filters.length, "filter")}, ${bytes(d.size)}${Object.keys(d.builds).length ? "" : ", not built"}` }),
    ))));
  if (!datasets.length) $("datasets").append(el("li", { class: "muted", textContent: "No data yet. Choose Add data to find a target." }));
}

async function openDataset(id, wantDetail) {
  await saveLook();
  const d = datasets.find((x) => x.id === id);
  if (!d) return;
  const changed = current?.id !== id;
  current = d;
  look = structuredClone(d.look);
  detail = wantDetail && d.builds[wantDetail] ? wantDetail
    : !changed && d.builds[detail] ? detail
    : DETAILS.find((x) => d.builds[x]) || null;
  history.replaceState(null, "", "#" + encodeURIComponent(id));
  drawLibrary();
  drawPanel();
  drawSpectrum();
  clearImages();
  if (detail) {
    $("viewer-note").textContent = "";
    fit();
    renderSoon();
  } else {
    $("viewer-note").textContent = "Choose a detail level and build the image to see it here.";
  }
  $("zoom").hidden = !detail;
}

// --- look: save and render -------------------------------------------------
let saveTimer = null;
function saveLook() {
  if (!saveTimer) return Promise.resolve();
  clearTimeout(saveTimer);
  saveTimer = null;
  current.look = structuredClone(look);
  return api("/api/look", { dataset: current.id, detail, look }).catch((e) => toast(e.message));
}

function lookChanged() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(saveLook, 800);
  $("detail").style.display = "none";
  renderSoon();
}

// One render at a time; if more changes arrive meanwhile, only the newest runs next.
let rendering = false, again = false, generation = 0;
async function renderSoon() {
  generation++;
  if (rendering) { again = true; return; }
  rendering = true;
  $("rendering").hidden = false;
  do {
    again = false;
    const ds = current, dt = detail;
    if (!build()) break;
    if (!isOn().length) {
      clearImages();
      $("viewer-note").textContent = "Turn on at least one filter.";
      continue;
    }
    try {
      const img = await fetchImage({ dataset: ds.id, detail: dt, look });
      if (current === ds && detail === dt) {
        show($("base"), img);
        $("viewer-note").textContent = "";
      } else URL.revokeObjectURL(img.url);
    } catch (e) { if (!again) toast(e.message); }
  } while (again);
  rendering = false;
  $("rendering").hidden = true;
  detailSoon();
}

async function fetchImage(body) {
  const res = await request("/api/render", body);
  const [x, y, w, h] = res.headers.get("X-Area").split(" ").map(Number);
  return { url: URL.createObjectURL(await res.blob()), x, y, w, h };
}

function show(img, pic) {
  if (img.pic) URL.revokeObjectURL(img.pic.url);
  img.pic = pic;
  img.onload = () => { if (img.pic === pic) { img.style.display = "block"; place(); } };
  img.src = pic.url;
}

function clearImages() {
  generation++;
  for (const img of [$("base"), $("detail")]) {
    if (img.pic) URL.revokeObjectURL(img.pic.url);
    img.pic = null;
    img.style.display = "none";
    img.removeAttribute("src");
  }
}

// --- viewer: zoom and pan (view = screen px per mosaic px, plus offset) ------
const view = { s: 1, x: 0, y: 0 };
const box = () => $("viewer").getBoundingClientRect();

function fit() {
  if (!build()) return;
  const b = box(), { width: w, height: h } = build();
  view.s = Math.min(b.width / w, b.height / h) * 0.97;
  view.x = (b.width - w * view.s) / 2;
  view.y = (b.height - h * view.s) / 2;
  place();
}

function place() {
  for (const img of [$("base"), $("detail")]) {
    const p = img.pic;
    if (!p || !img.naturalWidth) continue;
    const k = (p.w / img.naturalWidth) * view.s;
    img.style.transform = `translate(${view.x + p.x * view.s}px, ${view.y + p.y * view.s}px) scale(${k})`;
    img.classList.toggle("sharp", k > 2.5);
  }
  const pct = view.s * 100;
  $("zoom-level").textContent = `${pct < 10 ? pct.toFixed(1) : Math.round(pct)}%`;
}

function zoomAt(factor, cx, cy) {
  if (!build()) return;
  const s = Math.min(Math.max(view.s * factor, 0.01), 16);
  view.x = cx - (cx - view.x) * (s / view.s);
  view.y = cy - (cy - view.y) * (s / view.s);
  view.s = s;
  place();
  detailSoon();
}
const zoomCentre = (f) => zoomAt(f, box().width / 2, box().height / 2);

let detailTimer;
function detailSoon() {
  clearTimeout(detailTimer);
  detailTimer = setTimeout(loadDetail, 220);
}

// Once zoomed past the preview's resolution, fetch the visible part from the full mosaic
async function loadDetail() {
  const b = build();
  if (!b || rendering || !isOn().length) return;
  if (view.s * devicePixelRatio * b.preview_step <= 1.15 || b.preview_step === 1) {
    $("detail").style.display = "none";
    return;
  }
  const v = box();
  const x = Math.max(0, Math.floor(-view.x / view.s)), y = Math.max(0, Math.floor(-view.y / view.s));
  const r = Math.min(b.width, Math.ceil((v.width - view.x) / view.s));
  const bot = Math.min(b.height, Math.ceil((v.height - view.y) / view.s));
  if (r <= x || bot <= y || (r - x) * (bot - y) > 15e6) return;
  const g = ++generation;
  try {
    const pic = await fetchImage({ dataset: current.id, detail, look, region: { x, y, w: r - x, h: bot - y } });
    if (g === generation) show($("detail"), pic);
    else URL.revokeObjectURL(pic.url);
  } catch { /* the preview underneath is still showing */ }
}

$("viewer").addEventListener("wheel", (e) => {
  e.preventDefault();
  const b = box();
  zoomAt(Math.exp(-e.deltaY * (e.deltaMode ? 0.05 : 0.0016)), e.clientX - b.left, e.clientY - b.top);
}, { passive: false });
$("viewer").addEventListener("pointerdown", (e) => {
  if (e.button !== 0 || e.target.closest("#zoom")) return;
  const start = { x: e.clientX - view.x, y: e.clientY - view.y };
  const v = $("viewer");
  v.setPointerCapture(e.pointerId);
  v.classList.add("moving");
  const move = (m) => { view.x = m.clientX - start.x; view.y = m.clientY - start.y; place(); };
  const stop = () => {
    v.removeEventListener("pointermove", move);
    v.classList.remove("moving");
    detailSoon();
  };
  v.addEventListener("pointermove", move);
  v.addEventListener("lostpointercapture", stop, { once: true });
});
$("viewer").addEventListener("keydown", (e) => {
  if (e.target !== $("viewer")) return;
  const pan = { ArrowLeft: [60, 0], ArrowRight: [-60, 0], ArrowUp: [0, 60], ArrowDown: [0, -60] }[e.key];
  if (pan) { view.x += pan[0]; view.y += pan[1]; place(); detailSoon(); }
  else if (e.key === "+" || e.key === "=") zoomCentre(1.3);
  else if (e.key === "-") zoomCentre(1 / 1.3);
  else if (e.key === "0") { fit(); detailSoon(); }
  else return;
  e.preventDefault();
});
$("zoom-in").onclick = () => zoomCentre(1.5);
$("zoom-out").onclick = () => zoomCentre(1 / 1.5);
$("zoom-fit").onclick = () => { fit(); detailSoon(); };
$("zoom-full").onclick = () => zoomCentre(1 / view.s);
new ResizeObserver(() => { if (build()) { fit(); detailSoon(); drawSpectrum(); } }).observe($("viewer"));

// --- spectrum ---------------------------------------------------------------
function drawSpectrum() {
  const host = $("spectrum");
  host.hidden = !build();
  if (!build()) return;
  const filters = build().filters;
  const waves = filters.map((f) => current.wavelengths[f] ?? +f.match(/\d+/) / 100);
  const gap = 56, side = 40;
  const width = Math.max(host.clientWidth, filters.length * gap + side * 2);
  const lo = Math.log(Math.min(...waves) * 0.93), hi = Math.log(Math.max(...waves) * 1.07);
  const at = (um) => side + ((Math.log(um) - lo) / (hi - lo)) * (width - side * 2);

  // True positions, nudged apart where labels would collide; a line joins each to its true spot
  const xs = waves.map(at);
  for (let i = 1; i < xs.length; i++) xs[i] = Math.max(xs[i], xs[i - 1] + gap);
  let limit = width - side;
  for (let i = xs.length - 1; i >= 0; i--) { xs[i] = Math.min(xs[i], limit); limit = xs[i] - gap; }

  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("width", width);
  svg.setAttribute("height", 196);
  const add = (tag, attrs, text) => {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    if (text) n.textContent = text;
    svg.append(n);
  };
  const axis = 170;
  add("line", { x1: 12, x2: width - 12, y1: axis, y2: axis, stroke: "#544a6e" });
  let lastTick = -99;
  for (const um of [0.7, 0.8, 0.9, 1, 1.2, 1.5, 1.8, 2, 2.2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 8, 10, 12, 15, 20, 25]) {
    const x = at(um);
    if (x < 24 || x > width - 24 || x - lastTick < 52) continue;
    lastTick = x;
    add("line", { x1: x, x2: x, y1: axis, y2: axis + 5, stroke: "#544a6e" });
    add("text", { x, y: axis + 19, "text-anchor": "middle" }, `${um} µm`);
  }
  waves.forEach((um, i) => {
    add("line", { x1: xs[i], y1: 152, x2: at(um), y2: axis, stroke: look.channels[filters[i]].colour, "stroke-width": 1.5 });
    add("circle", { cx: at(um), cy: axis, r: 3, fill: look.channels[filters[i]].colour });
  });

  const focus = document.activeElement?.closest?.(".filter") && [document.activeElement.dataset.f, document.activeElement.dataset.role];
  host.replaceChildren(svg, ...filters.map((f, i) => filterControl(f, xs[i])));
  if (focus) host.querySelector(`[data-f="${focus[0]}"][data-role="${focus[1]}"]`)?.focus();
}

function filterControl(f, x) {
  const c = look.channels[f];
  const fill = el("i");
  const bar = el("div", { class: "bar", tabIndex: 0, role: "slider", "aria-label": `${f} strength`, "aria-valuemin": 0, "aria-valuemax": 200, title: `${f} strength. Drag up or down.` }, fill);
  const toggle = el("button", { textContent: f });
  const colour = el("input", { type: "color", value: c.colour, "aria-label": `${f} colour`, title: "Change colour" });
  for (const [n, role] of [[bar, "bar"], [toggle, "toggle"], [colour, "colour"]]) { n.dataset.f = f; n.dataset.role = role; }
  const box = el("div", { class: "filter" }, bar, toggle, colour);
  box.style.left = `${x}px`;
  const draw = () => {
    box.classList.toggle("off", !c.on);
    fill.style.height = `${c.strength * 50}%`;
    fill.style.width = `${{ W: 30, M: 17, N: 7 }[f.at(-1)] || 20}px`; // wide, medium, narrow band
    fill.style.background = c.colour;
    bar.setAttribute("aria-valuenow", Math.round(c.strength * 100));
    bar.setAttribute("aria-valuetext", `${Math.round(c.strength * 100)}%`);
    toggle.setAttribute("aria-pressed", String(c.on));
    toggle.title = c.on ? `Turn ${f} off` : `Turn ${f} on`;
  };
  const set = (v) => {
    c.strength = Math.round(Math.min(2, Math.max(0, v)) * 100) / 100;
    draw();
    lookChanged();
  };
  bar.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    bar.setPointerCapture(e.pointerId);
    const r = bar.getBoundingClientRect();
    const move = (m) => set(((r.bottom - m.clientY) / r.height) * 2);
    move(e);
    bar.addEventListener("pointermove", move);
    bar.addEventListener("lostpointercapture", () => bar.removeEventListener("pointermove", move), { once: true });
  });
  bar.addEventListener("dblclick", () => set(1));
  bar.addEventListener("keydown", (e) => {
    const step = { ArrowUp: 0.05, ArrowRight: 0.05, ArrowDown: -0.05, ArrowLeft: -0.05, PageUp: 0.25, PageDown: -0.25 }[e.key];
    if (step) set(c.strength + step);
    else if (e.key === "Home") set(0);
    else if (e.key === "End") set(2);
    else return;
    e.preventDefault();
  });
  toggle.onclick = () => { c.on = !c.on; draw(); lookChanged(); };
  colour.oninput = () => { c.colour = colour.value; draw(); lookChanged(); };
  colour.onchange = () => { drawSpectrum(); drawLibrary(); };
  draw();
  return box;
}

// --- settings panel ----------------------------------------------------------
function slider(label, key, min, max, step, toPos, fromPos, text) {
  const out = el("output", { textContent: text(look[key]) });
  const input = el("input", { type: "range", min, max, step, value: toPos(look[key]) });
  input.oninput = () => {
    look[key] = fromPos(+input.value);
    out.textContent = text(look[key]);
    lookChanged();
  };
  return el("label", { class: "range" }, label, out, input);
}

function check(label, key) {
  return el("label", { class: "check" },
    el("input", { type: "checkbox", checked: look[key], onchange: (e) => { look[key] = e.target.checked; lookChanged(); } }), label);
}

function drawPanel() {
  const panel = $("panel");
  if (!current) { panel.replaceChildren(); return; }
  const parts = [el("div", {},
    el("div", { class: "name-row" }, el("h2", { textContent: current.name }),
      el("button", { class: "link", textContent: "Rename", onclick: rename })),
    el("small", { textContent: current.folder }))];

  if (build()) {
    const id = (v) => v;
    parts.push(el("section", {}, el("h3", { textContent: "Tone" }),
      slider("Black point", "black", 0, 60, 0.5, id, id, (v) => `${v.toFixed(1)}%`),
      slider("White point", "white", -3, 0.7, 0.02, (v) => Math.log10(Math.max(100 - v, 1e-3)), (p) => 100 - 10 ** p, (v) => `${v.toFixed(v > 99.9 ? 3 : 2)}%`),
      slider("Faint detail", "asinh", 0, 3, 0.02, (v) => -Math.log10(v), (p) => 10 ** -p, (v) => (1 / v).toFixed(v < 0.1 ? 0 : 1)),
      slider("Colour strength", "saturation", 0, 3, 0.05, id, id, (v) => `${Math.round(v * 100)}%`),
      check("Neutral sky", "neutral_sky"),
      check("Black out areas any filter misses", "require_all"),
      el("div", {}, el("button", { textContent: "Reset look", onclick: resetLook }))));
    const built = DETAILS.filter((x) => current.builds[x]);
    parts.push(el("section", {}, el("h3", { textContent: "Export" }),
      built.length > 1 ? el("label", { class: "range" }, "Showing", null,
        el("select", { onchange: (e) => openDataset(current.id, e.target.value).catch((x) => toast(x.message)) },
          ...built.map((x) => el("option", { value: x, textContent: DETAIL_NAMES[x], selected: x === detail })))) : null,
      el("small", { textContent: `${DETAIL_NAMES[detail]}, ${build().width} × ${build().height} pixels` }),
      el("div", {}, el("button", { class: "primary", textContent: "Export PNG", onclick: exportPng }))));
    parts.push(el("details", {}, el("summary", { textContent: "Rebuild" }), buildForm()));
  } else {
    parts.push(el("section", {}, el("h3", { textContent: "Build image" }), buildForm()));
  }
  panel.replaceChildren(...parts);
}

async function rename() {
  const row = $("panel").querySelector(".name-row");
  const input = el("input", { value: current.name, maxLength: 80, "aria-label": "Dataset name" });
  const d = current;
  row.replaceChildren(el("form", {
    class: "buttons", onsubmit: async (e) => {
      e.preventDefault();
      try {
        await api("/api/name", { dataset: d.id, name: input.value });
        await refresh();
      } catch (x) { toast(x.message); }
    },
  }, input, el("button", { textContent: "Save name" })));
  input.select();
}

function resetLook() {
  look = structuredClone(current.default_look);
  drawPanel();
  drawSpectrum();
  drawLibrary();
  lookChanged();
}

function exportPng() {
  saveLook();
  api("/api/export", { dataset: current.id, detail, look, name: current.name }).then(pollJobs).catch((e) => toast(e.message));
}

function buildForm() {
  const ds = current;
  const used = build() ? new Set(build().files) : null;
  const boxes = ds.files.map((f) => {
    const input = el("input", { type: "checkbox", disabled: !!f.error, checked: !f.error && (!used || used.has(f.name)) });
    input.file = f;
    input.onchange = () => updatePlan();
    return el("label", { class: "check" }, input, el("span", {},
      f.filter || "Unreadable", el("small", { class: f.error ? "error" : "", textContent: f.error || `${f.name}, ${bytes(f.size)}` })));
  });
  const inputs = () => boxes.map((b) => b.firstChild).filter((i) => i.checked);
  const radios = ["quick", "half", "full"].map((x) => el("label", { class: "check" },
    el("input", { type: "radio", name: "detail", value: x, checked: x === (detail || "half") }),
    el("span", {}, DETAIL_NAMES[x], el("small", {}))));
  const note = el("small", { class: "error" });
  const go = el("button", { class: "primary", textContent: "Build image" });
  let ticket = 0;
  async function updatePlan() {
    const mine = ++ticket;
    const files = inputs().map((i) => i.file.name);
    note.textContent = files.length ? "" : "Choose at least one file.";
    go.disabled = !files.length;
    if (!files.length) return;
    try {
      const p = await api("/api/plan", { dataset: ds.id, files });
      if (mine !== ticket) return;
      radios.forEach((r) => {
        const l = p.levels[r.querySelector("input").value];
        r.querySelector("small").textContent = `${l.width} × ${l.height} pixels, about ${bytes(l.memory)} memory`;
        r.querySelector("small").style.display = "block";
      });
      if (p.too_big) {
        note.textContent = "These files cover places too far apart on the sky for one image. Choose files from a single target.";
        go.disabled = true;
      }
    } catch (e) {
      if (mine !== ticket) return;
      note.textContent = e.message;
      go.disabled = true;
    }
  }
  go.onclick = async () => {
    go.disabled = true;
    try {
      await saveLook();
      await api("/api/build", {
        dataset: ds.id, name: ds.name, files: inputs().map((i) => i.file.name),
        detail: radios.map((r) => r.querySelector("input")).find((i) => i.checked).value,
      });
      pollJobs();
    } catch (e) { toast(e.message); }
    go.disabled = false;
  };
  updatePlan();
  return el("div", {},
    el("div", { class: "files" }, ...boxes),
    el("fieldset", { class: "choices" }, el("legend", { textContent: "Detail" }), ...radios),
    note, el("div", {}, go));
}

// --- jobs --------------------------------------------------------------------
let pollTimer = null, seen = new Map();
async function pollJobs() {
  clearTimeout(pollTimer);
  let jobs;
  try { jobs = (await api("/api/jobs")).jobs; }
  catch { pollTimer = setTimeout(pollJobs, 4000); return; }
  drawJobs(jobs);
  const finished = jobs.filter((j) => j.state === "done" && seen.has(j.id) && seen.get(j.id) !== "done");
  seen = new Map(jobs.map((j) => [j.id, j.state]));
  for (const j of finished) {
    if (j.kind === "export") continue;
    await refresh(j.kind === "build" && j.dataset === current?.id ? j.result.detail : undefined);
    if (j.kind === "download" && !current) await openDataset(j.result.dataset);
  }
  if (jobs.some((j) => j.state === "running" || j.state === "waiting")) pollTimer = setTimeout(pollJobs, 800);
}

async function refresh(wantDetail) {
  try {
    await saveLook();
    await loadDatasets();
    if (!current) return;
    const same = datasets.find((d) => d.id === current.id);
    const before = JSON.stringify([current.builds, current.files, current.name]);
    if (!same) { current = null; clearImages(); drawPanel(); drawSpectrum(); return; }
    if (JSON.stringify([same.builds, same.files, same.name]) !== before) await openDataset(same.id, wantDetail);
    else { current = same; drawLibrary(); }
  } catch (e) { toast(e.message); }
}

const jobAction = (id, action) => api("/api/jobs", { id, action }).then(pollJobs).catch((e) => toast(e.message));

function drawJobs(jobs) {
  $("jobs").replaceChildren(...jobs.slice().reverse().map((j) => {
    const active = j.state === "running" || j.state === "waiting";
    return el("div", { class: "job" },
      el("div", { class: "row" }, el("strong", { textContent: j.title }),
        el("button", { class: "link", textContent: active ? "Cancel" : "Dismiss", onclick: () => jobAction(j.id, active ? "cancel" : "dismiss") })),
      active ? el("progress", { max: 1, value: j.progress }) : null,
      j.error ? el("p", { class: "error", textContent: j.error }) : el("span", { class: "muted", textContent: j.message }),
      j.kind === "export" && j.state === "done" ? el("div", {}, el("a", {
        href: `/api/export?${new URLSearchParams({ dataset: j.dataset, file: j.result.file })}`, textContent: "Save PNG", download: j.result.file,
      }), el("small", { textContent: ` Also in ${j.result.path}` })) : null);
  }));
}

// --- add data: MAST ------------------------------------------------------------
$("add").onclick = () => $("add-dialog").showModal();
$("add-close").onclick = () => $("add-dialog").close();

$("search-form").onsubmit = async (e) => {
  e.preventDefault();
  const button = e.target.querySelector("button");
  const target = $("search-target").value.trim();
  button.disabled = true;
  $("results").replaceChildren();
  $("search-status").className = "muted";
  $("search-status").textContent = `Searching MAST for ${target}. This usually takes about 30 seconds.`;
  try {
    const { groups } = await api("/api/search", { target, radius: +$("search-radius").value });
    $("search-status").textContent = groups.length
      ? `${plural(groups.length, "observation")} found. Those with the most filters come first.`
      : `No public JWST images within that distance of ${target}. Try a wider search.`;
    $("results").replaceChildren(...groups.map(resultCard));
  } catch (x) {
    $("search-status").className = "error";
    $("search-status").textContent = x.message;
  }
  button.disabled = false;
};

function resultCard(g) {
  const picks = g.files.map((f) => {
    const input = el("input", { type: "checkbox", checked: !f.have, disabled: f.have });
    const size = el("small", { textContent: f.have ? "already here" : "" });
    return { f, input, size, node: el("label", { class: "check" }, input, el("span", {}, `${f.filter} `, size)) };
  });
  const go = el("button", { class: "primary", textContent: "Check sizes" });
  const note = el("small", {});
  let known = false;
  const chosen = () => picks.filter((p) => p.input.checked);
  const update = () => {
    const c = chosen();
    const total = c.reduce((t, p) => t + (p.f.size || 0), 0);
    go.disabled = !c.length;
    if (known) go.textContent = c.length ? `Download ${plural(c.length, "file")} (${bytes(total)})` : "Download";
    else if (picks.every((p) => p.f.have)) go.textContent = "Already downloaded";
  };
  picks.forEach((p) => (p.input.onchange = update));
  go.onclick = async () => {
    go.disabled = true;
    try {
      if (!known) {
        note.textContent = "Asking MAST for file sizes";
        const { sizes } = await api("/api/sizes", { uris: picks.filter((p) => !p.f.have).map((p) => p.f.uri) });
        picks.forEach((p) => { if (!p.f.have) { p.f.size = sizes[p.f.uri]; p.size.textContent = bytes(p.f.size); } });
        known = true;
        note.textContent = "";
      } else {
        await api("/api/download", { uris: chosen().map((p) => p.f.uri), folder: g.folder, title: g.target });
        note.textContent = "Download started. Follow it under the dataset list.";
        picks.forEach((p) => { if (p.input.checked) { p.input.checked = false; p.input.disabled = true; p.size.textContent = "downloading"; } });
        pollJobs();
      }
    } catch (x) { note.textContent = ""; toast(x.message); }
    update();
  };
  update();
  return el("div", { class: "result" },
    el("div", {}, el("strong", { textContent: `${g.target}, ${g.instrument}` }),
      el("div", {}, el("small", { textContent: `Program ${g.program}: ${g.title}` }))),
    el("div", { class: "picks" }, ...picks.map((p) => p.node)),
    el("div", { class: "row" }, note, go));
}

// --- add data: this computer ---------------------------------------------------
$("pick-files").onclick = () => $("file-input").click();
$("pick-folder").onclick = () => $("folder-input").click();
for (const id of ["file-input", "folder-input"]) {
  $(id).onchange = (e) => { addFiles([...e.target.files]); e.target.value = ""; };
}
for (const type of ["dragover", "drop"]) addEventListener(type, (e) => e.preventDefault());
$("drop").addEventListener("dragover", () => $("drop").classList.add("over"));
$("drop").addEventListener("dragleave", () => $("drop").classList.remove("over"));
$("drop").addEventListener("drop", async (e) => {
  $("drop").classList.remove("over");
  const entries = [...e.dataTransfer.items].map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  const files = [];
  async function walk(entry) {
    if (entry.isFile) files.push(await new Promise((ok, no) => entry.file(ok, no)));
    else {
      const reader = entry.createReader();
      for (;;) { // readEntries hands back at most 100 at a time
        const batch = await new Promise((ok, no) => reader.readEntries(ok, no));
        if (!batch.length) break;
        for (const child of batch) await walk(child);
      }
    }
  }
  try {
    for (const entry of entries) await walk(entry);
    addFiles(files);
  } catch { toast("Couldn't read what was dropped. Use Choose files instead."); }
});

let uploading = Promise.resolve();
function addFiles(files) {
  const good = files.filter((f) => /_i2d\.fits$/.test(f.name) || /\.zip$/i.test(f.name));
  const skipped = files.length - good.length;
  if (!good.length) { toast("None of those are *_i2d.fits files or a MAST zip."); return; }
  const folder = $("upload-name").value.trim() || good[0].name.replace(/(_nircam|_miri)?(_[^_]*)?_i2d\.fits$|\.zip$/i, "");
  const rows = good.map((f) => {
    const bar = el("progress", { max: 1, value: 0 }), note = el("span", { class: "muted", textContent: "Waiting" });
    const li = el("li", {}, `${f.name} `, note, bar);
    $("uploads").append(li);
    return { f, bar, note };
  });
  if (skipped) $("uploads").append(el("li", { class: "muted", textContent: `Skipped ${plural(skipped, "file")} that aren't i2d images.` }));
  uploading = uploading.then(async () => {
    for (const r of rows) {
      try {
        const { added } = await upload(r.f, folder, (p) => { r.bar.value = p; r.note.textContent = p < 1 ? `${Math.round(p * 100)}%` : "Checking"; });
        r.note.textContent = r.f.name === added[0] ? "Added" : `Added ${plural(added.length, "image")}`;
      } catch (e) { r.note.className = "error"; r.note.textContent = e.message; }
      r.bar.remove();
    }
    await refresh();
  });
}

function upload(file, folder, onProgress) {
  return new Promise((ok, no) => {
    const x = new XMLHttpRequest();
    x.open("PUT", `/api/upload?${new URLSearchParams({ name: file.name, folder })}`);
    x.setRequestHeader("X-JWST-App", "1");
    x.responseType = "json";
    x.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    x.onload = () => (x.status === 200 ? ok(x.response) : no(new Error(x.response?.error || "Couldn't add this file.")));
    x.onerror = () => no(new Error("The upload was interrupted. Add it again."));
    x.send(file);
  });
}

// --- start -----------------------------------------------------------------
addEventListener("beforeunload", () => { saveLook(); });
addEventListener("focus", () => { if (!$("add-dialog").open) refresh(); }); // picks up files copied in by hand
(async () => {
  try {
    await loadDatasets();
    const wanted = decodeURIComponent(location.hash.slice(1));
    const first = datasets.find((d) => d.id === wanted) || datasets.find((d) => Object.keys(d.builds).length) || datasets[0];
    if (first) await openDataset(first.id);
    else $("viewer-note").textContent = "Choose Add data to find a target.";
    const { jobs } = await api("/api/jobs");
    seen = new Map(jobs.map((j) => [j.id, j.state]));
    pollJobs();
  } catch (e) { toast(e.message); }
})();
