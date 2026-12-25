// DataCheckup frontend: vanilla JS, no build step.

const SUPPORTED = [".csv", ".tsv", ".xlsx", ".json", ".parquet"];
const SEVERITIES = { fix: "Fix first", check: "Check", info: "Good to know" };
const EXPIRED = "Your data is no longer on the server. Please upload the file again.";
const HEADINGS = {
  column: "Column",
  type: "Type",
  value: "Value",
  count: "Rows",
  missing_count: "Empty cells",
  missing_pct: "Share of the column",
  lowest: "Lowest",
  highest: "Highest",
  usual: "Usual value",
  usual_range: "Most values are between",
  extreme_row: "Most unusual, in data row",
  col_a: "Column",
  col_b: "Moves with",
  correlation: "Strength (-1 to 1)",
};

const limits = { maxUploadMb: 5 };
const state = { file: null, data: null };

// Every upload, sheet switch and reset gets a new number. A reply that belongs
// to an older number is out of date and must not touch the page.
let session = 0;
let columnRequest = 0;

const el = (id) => document.getElementById(id);

// ---------- motion ----------

// The style sheet always describes the finished page. An entrance exists only
// while a box has the class "play", so nothing can stay hidden if it is cut short.
const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches || document.hidden;

function play(node, ms = 1600) {
  if (still()) return;
  node.classList.remove("play");
  node.getBoundingClientRect(); // so that the same entrance can start again
  node.classList.add("play");
  clearTimeout(node.playTimer);
  node.playTimer = setTimeout(() => node.classList.remove("play"), ms);
}

document.addEventListener("visibilitychange", () =>
  document.querySelectorAll(".play").forEach((node) => node.classList.remove("play"))
);

function playChart(id) {
  const box = el(id);
  if (box.closest("[aria-busy]")) return; // its own entrance follows when the column arrives
  box.querySelectorAll(".barlayer .point").forEach((bar, i) => bar.style.setProperty("--i", Math.min(i, 16)));
  play(box);
}

// Counts a number up to the value that is already on the page.
function roll(node, value, write) {
  if (still() || !value) return;
  const start = performance.now();
  const step = (now) => {
    const t = Math.min(Math.max(now - start, 0) / 700, 1);
    node.textContent = write(value * (1 - (1 - t) ** 3));
    if (t < 1) requestAnimationFrame(step);
  };
  const finish = () => { node.textContent = write(value); };
  requestAnimationFrame(step);
  setTimeout(finish, 900);
}

// ---------- talking to the server ----------

class ExpiredError extends Error {}

async function request(url, options) {
  let res;
  try {
    res = await fetch(url, options);
  } catch {
    throw new Error("Could not reach the server. Check your connection and try again.");
  }
  if (res.ok) return res;
  if (res.status === 404) throw new ExpiredError(EXPIRED);
  const body = await res.json().catch(() => ({})); // a proxy may answer with HTML
  const detail = typeof body.detail === "string" ? body.detail : "Something went wrong. Please try again.";
  throw new Error(detail);
}

async function sendFile(file, sheet) {
  const form = new FormData();
  form.append("file", file);
  if (sheet) form.append("sheet", sheet);
  return (await request("/api/upload", { method: "POST", body: form })).json();
}

function deleteDataset(id) {
  return request(`/api/dataset/${id}`, { method: "DELETE" });
}

// For clean-up behind the scenes. If it fails, the data still expires by itself.
function discard(id) {
  if (id) deleteDataset(id).catch(() => {});
}

fetch("/api/config")
  .then((res) => res.json())
  .then((config) => {
    limits.maxUploadMb = config.max_upload_mb;
    el("maxUpload").textContent = config.max_upload_mb;
    el("retention").textContent = config.retention_minutes;
  })
  .catch(() => {}); // the page already shows the defaults

// ---------- messages and busy state ----------

function showError(message) {
  el("errorBanner").textContent = message;
  el("errorBanner").hidden = false;
  el("errorBanner").scrollIntoView({ block: "nearest" });
}

function clearMessages() {
  el("errorBanner").hidden = true;
  el("deletedNotice").hidden = true;
}

function setBusy(message) {
  el("statusLine").textContent = message;
  const busy = message !== "";
  document.body.classList.toggle("busy", busy);
  ["browseBtn", "sampleBtn", "sheetSelect", "downloadCleanedBtn", "downloadReportBtn"].forEach((id) => {
    el(id).disabled = busy;
  });
}

const isBusy = () => el("statusLine").textContent !== "";

function handleFailure(err) {
  if (err instanceof ExpiredError) {
    showUploadScreen();
  }
  showError(err.message);
}

// ---------- choosing a file ----------

const dropzone = el("dropzone");
const fileInput = el("fileInput");

el("browseBtn").addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", () => {
  const file = fileInput.files[0];
  fileInput.value = ""; // so that choosing the same file again works
  if (file) handleFile(file);
});

// Also stops the browser from opening a file dropped beside the box.
["dragover", "drop"].forEach((evt) => document.addEventListener(evt, (e) => e.preventDefault()));
dropzone.addEventListener("dragover", () => dropzone.classList.add("dragover"));
["dragleave", "drop"].forEach((evt) =>
  dropzone.addEventListener(evt, () => dropzone.classList.remove("dragover"))
);
dropzone.addEventListener("drop", (e) => {
  if (e.dataTransfer.files[0]) handleFile(e.dataTransfer.files[0]);
});

el("sampleBtn").addEventListener("click", async () => {
  if (isBusy()) return;
  clearMessages();
  setBusy("Loading the sample…");
  try {
    const blob = await (await request("sample/sample_sales.csv")).blob();
    setBusy("");
    await handleFile(new File([blob], "sample_sales.csv", { type: "text/csv" }));
  } catch {
    setBusy("");
    showError("Could not load the sample data. Please try again.");
  }
});

async function handleFile(file) {
  if (isBusy()) return;
  clearMessages();
  if (!SUPPORTED.some((ext) => file.name.toLowerCase().endsWith(ext))) {
    showError("Please choose a CSV, TSV, Excel (.xlsx), JSON or Parquet file.");
    return;
  }
  if (file.size > limits.maxUploadMb * 1024 * 1024) {
    showError(`This file is larger than the ${limits.maxUploadMb} MB limit.`);
    return;
  }
  if (await analyze(file, null, `Checking ${file.name}…`)) {
    selectTab(el("btnFindings"));
    el("dashboardTitle").focus();
  }
}

// Uploads a file (or another sheet of it) and shows the result. Returns whether it was shown.
async function analyze(file, sheet, message) {
  const mine = ++session;
  setBusy(message);
  try {
    const data = await sendFile(file, sheet);
    if (mine !== session) {
      discard(data.upload_id); // the visitor moved on, or deleted their data, meanwhile
      return false;
    }
    discard(state.data?.upload_id); // only the table on screen stays on the server
    state.file = file;
    state.data = data;
    showDashboard(data);
    return true;
  } catch (err) {
    if (mine === session) handleFailure(err);
    return false;
  } finally {
    if (mine === session) setBusy("");
  }
}

el("sheetSelect").addEventListener("change", async (e) => {
  clearMessages();
  const shown = await analyze(state.file, e.target.value, `Opening ${e.target.value}…`);
  if (!shown && state.data) el("sheetSelect").value = state.data.sheet;
});

// ---------- leaving the results ----------

function showUploadScreen() {
  session++;
  columnRequest++;
  state.file = null;
  state.data = null;
  setBusy("");
  document.title = "DataCheckup: find problems in CSV and Excel files";
  el("topbarActions").hidden = true;
  el("screenDashboard").hidden = true;
  el("screenUpload").hidden = false;
  el("browseBtn").focus();
  play(el("plate"), 2600);
}

el("newDatasetBtn").addEventListener("click", () => {
  const id = state.data?.upload_id;
  clearMessages();
  showUploadScreen();
  discard(id);
});

el("deleteDataBtn").addEventListener("click", async (e) => {
  const button = e.currentTarget; // the target may be the icon inside it
  clearMessages();
  session++; // a sheet still loading will be discarded when it arrives
  setBusy("");
  button.disabled = true;
  try {
    await deleteDataset(state.data.upload_id);
    showUploadScreen();
    el("deletedNotice").textContent = "Your data has been deleted from the server.";
    el("deletedNotice").hidden = false;
  } catch {
    if (state.data) el("sheetSelect").value = state.data.sheet;
    showError("Your data could not be deleted. Please try again.");
  } finally {
    button.disabled = false;
  }
});

// ---------- tabs ----------

// How to draw each chart: when its tab opens.
const redraw = new Map();
const tabs = [...document.querySelectorAll(".tab-btn")];
const ink = document.querySelector(".tab-ink");

function placeInk(glide) {
  const tab = tabs.find((t) => t.tabIndex === 0);
  ink.style.transition = glide ? "" : "none";
  ink.style.transform = `translateX(${tab.offsetLeft}px) scaleX(${tab.offsetWidth})`;
}
window.addEventListener("resize", () => placeInk(false));

// The findings arrive one by one only the first time they are seen.
let findingsSeen = true;

function showFindings() {
  findingsSeen = !el("tabFindings").hidden;
  if (findingsSeen) play(el("findings"));
}

// Marks the column that is open on the Explore tab in the overview above it.
function markOpenColumn() {
  const open = el("tabExplore").hidden ? null : el("columnSelect").value;
  document.querySelectorAll(".strip").forEach((strip) => {
    if (strip.dataset.column === open) strip.setAttribute("aria-current", "true");
    else strip.removeAttribute("aria-current");
  });
}

function selectTab(tab, byVisitor = false) {
  const moved = byVisitor && tab.tabIndex !== 0;
  tabs.forEach((t) => {
    const selected = t === tab;
    t.setAttribute("aria-selected", selected);
    t.tabIndex = selected ? 0 : -1;
    el(t.getAttribute("aria-controls")).hidden = !selected;
  });
  // Charts wait until their tab is open, because a hidden box has no width.
  const panel = el(tab.getAttribute("aria-controls"));
  redraw.forEach((draw, id) => panel.contains(el(id)) && draw());

  placeInk(moved);
  markOpenColumn();
  if (!findingsSeen) showFindings();
  if (!moved) return;
  // The tabs stay in view, so a new panel must start below them, not half-way down.
  const bar = tab.parentElement.getBoundingClientRect().bottom;
  if (panel.getBoundingClientRect().top < bar) panel.scrollIntoView({ block: "start" });
  play(panel);
  redraw.forEach((_, id) => panel.contains(el(id)) && playChart(id));
}

tabs.forEach((tab, i) => {
  tab.addEventListener("click", () => selectTab(tab, true));
  tab.addEventListener("keydown", (e) => {
    const target = {
      ArrowRight: tabs[(i + 1) % tabs.length],
      ArrowLeft: tabs[(i + tabs.length - 1) % tabs.length],
      Home: tabs[0],
      End: tabs[tabs.length - 1],
    }[e.key];
    if (!target) return;
    e.preventDefault();
    selectTab(target, true);
    target.focus();
  });
});
selectTab(tabs[0]);

// ---------- results ----------

const plural = (n, one) => `${n.toLocaleString()} ${one}${n === 1 ? "" : "s"}`;

function showDashboard(data) {
  document.title = `${data.filename} – DataCheckup`;
  el("dashboardTitle").textContent = data.filename;
  const o = data.overview;
  el("datasetSize").textContent = `${plural(o.n_rows, "row")}, ${plural(o.n_cols, "column")}`;

  const sheetSelect = el("sheetSelect");
  sheetSelect.hidden = data.sheets.length < 2;
  setOptions(sheetSelect, data.sheets);
  if (data.sheet) sheetSelect.value = data.sheet;

  // Visible first, so that charts can measure the space they have.
  el("screenUpload").hidden = true;
  el("topbarActions").hidden = false;
  el("screenDashboard").hidden = false;

  renderStats(data);
  renderMap(data);
  renderFindings(data);
  renderQuality(data);
  renderExplore(data);

  placeInk(false);
  play(document.querySelector(".results-head"));
  play(el("statTiles"));
  play(el("columnMap"), 2000);
}

const countOf = (data, severity) => data.findings.filter((f) => f.severity === severity).length;

function renderStats(data) {
  const o = data.overview;
  const empty = data.quality.missing_by_col.reduce((sum, r) => sum + r.missing_count, 0);
  const share = empty ? (empty / (o.n_rows * o.n_cols)) * 100 : 0;
  const whole = (n) => Math.round(n).toLocaleString();
  const percent = (n) => `${n.toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
  const writeShare = share && share < 0.1 ? () => "<0.1%" : share > 99.9 && share < 100 ? () => ">99.9%" : percent;
  const stats = [
    [SEVERITIES.fix, countOf(data, "fix"), whole, "fix"],
    [SEVERITIES.check, countOf(data, "check"), whole, "check"],
    ["Empty cells", share, writeShare],
    ["Duplicate rows", data.quality.duplicate_rows, whole],
  ];
  // Screen readers get the real value; only the visible copy counts up.
  el("statTiles").innerHTML = stats.map(([label, value, write, severity]) => {
    const text = escapeHtml(write(value));
    return `<div class="stat ${severity ? (value ? severity : "none") : ""}"><dt>${label}</dt>` +
      `<dd><span class="sr-only">${text}</span><span aria-hidden="true">${text}</span></dd></div>`;
  }).join("");
  el("statTiles").querySelectorAll("[aria-hidden]").forEach((node, i) => roll(node, stats[i][1], stats[i][2]));
}

function setOptions(select, names) {
  select.replaceChildren(...names.map((name) => new Option(name, name)));
}

const MAP_LIMIT = 100;

// The table seen from above: how full each column is, and what was found in it.
function renderMap(data) {
  const [fix, check] = [countOf(data, "fix"), countOf(data, "check")];
  el("verdict").textContent =
    [fix && `${plural(fix, "thing")} to fix first`, check && `${plural(check, "thing")} to check`]
      .filter(Boolean).join(", ") || "No obvious problems found";

  const missing = new Map(data.quality.missing_by_col.map((r) => [r.column, r.missing_pct]));
  const flags = new Map();
  for (const severity of ["check", "fix"]) {
    data.findings.filter((f) => f.severity === severity)
      .forEach((f) => f.columns.forEach((column) => flags.set(column, severity)));
  }
  el("columnMap").innerHTML = data.columns.slice(0, MAP_LIMIT).map((column, i) => {
    const type = data.overview.types[column];
    const pct = missing.get(column);
    const flag = flags.get(column);
    const label = [column, type, flag && SEVERITIES[flag], pct ? `${pct}% empty` : "no empty cells"].filter(Boolean).join(", ");
    // A sliver stays visible however few cells are empty.
    const gap = pct ? `<span class="strip-gap" style="height:${Math.max(pct, 5)}%"></span>` : "";
    return `<button class="strip ${flag || ""}" style="--i:${Math.min(i, 20)}" data-column="${escapeAttribute(column)}" aria-label="${escapeAttribute(label)}" title="${escapeAttribute(label)}">` +
      `<span class="strip-name">${escapeHtml(column)}</span><span class="strip-body">${gap}<span class="strip-fill"></span></span>` +
      `<span class="strip-type">${escapeHtml(type)}</span>` +
      `<span class="strip-flag">${flag ? SEVERITIES[flag] : ""}</span></button>`;
  }).join("");
  el("mapKey").textContent =
    (data.columns.length > MAP_LIMIT ? `The first ${MAP_LIMIT} of ${data.columns.length} columns. ` : "") +
    "Striped areas show the share of empty cells. Choose a column to look inside it.";
}

document.addEventListener("click", (e) => {
  const button = e.target.closest("[data-column]");
  if (!button) return;
  el("columnSelect").value = button.dataset.column;
  loadColumn();
  selectTab(el("btnExplore"), true);
  el("columnSelect").focus();
});

const SEVERITY_NOTES = {
  fix: (n) => `${plural(n, "problem")} likely to give wrong answers`,
  check: (n) => `${plural(n, "thing")} that may be right or a mistake`,
  info: (n) => `${plural(n, "note")} for background`,
};

function renderFindings(data) {
  let shown = 0;
  el("findings").innerHTML = Object.entries(SEVERITIES)
    .map(([severity, label]) => {
      const items = data.findings.filter((f) => f.severity === severity);
      if (!items.length) return "";
      const rows = items.map((f) => {
        const title = escapeHtml(f.title);
        const look = f.columns.length === 1
          ? `<button class="link" data-column="${escapeAttribute(f.columns[0])}">Look at ${escapeHtml(shorten(f.columns[0], 40))}</button>`
          : "";
        return `<li class="finding" style="--i:${Math.min(shown++, 6)}"><h3>${severity === "fix" ? `<mark>${title}</mark>` : `<span>${title}</span>`}</h3>` +
          `<p>${escapeHtml(f.detail)}</p>${f.action ? `<p class="do">${escapeHtml(f.action)}</p>` : ""}${look}</li>`;
      });
      return `<section class="finding-group ${severity}"><h2>${label}<span>${SEVERITY_NOTES[severity](items.length)}</span></h2><ul>${rows.join("")}</ul></section>`;
    })
    .join("");
  showFindings();

  renderTable("previewTable", data.preview, { columns: data.columns, headings: {} });
}

function renderQuality(data) {
  const q = data.quality;

  const removable = q.constant_cols.length + q.empty_cols.length;
  setOption("dropDuplicates", q.duplicate_rows, `Leave out ${plural(q.duplicate_rows, "duplicate row")}`, "No duplicate rows to leave out");
  setOption("dropConstant", removable, `Leave out ${plural(removable, "column")} that ${removable === 1 ? "is" : "are"} empty or always the same`, "No empty or unchanging columns to leave out");

  labelDownload();

  const missing = q.missing_by_col.filter((r) => r.missing_count > 0);
  renderTable("missingTable", missing, { empty: "No empty cells were found." });

  renderTable(
    "outliersTable",
    q.outliers.map((o) => ({
      column: o.column,
      count: o.count,
      lowest: o.lowest === null ? "–" : o.lowest,
      highest: o.highest === null ? "–" : o.highest,
      usual_range: `${format(o.usual_low)} and ${format(o.usual_high)}`,
      extreme_row: o.extreme_row,
    })),
    {
      empty: "None were found by this check.",
      headings: { ...HEADINGS, count: "Unusual values", lowest: "Lowest unusual", highest: "Highest unusual" },
    }
  );
  el("mostlySameBlock").hidden = !q.mostly_same.length;
  renderTable("mostlySameTable", q.mostly_same);

  showList("constantCols", q.constant_cols);
  showList("emptyCols", q.empty_cols);
  showList("codes", q.high_cardinality_cols);
}

function setOption(prefix, count, text, noneText) {
  el(`${prefix}Check`).checked = false;
  el(`${prefix}Check`).disabled = !count;
  el(`${prefix}Text`).textContent = count ? text : noneText;
}

function labelDownload() {
  const cleaned = el("dropDuplicatesCheck").checked || el("dropConstantCheck").checked;
  el("downloadCleanedText").textContent = cleaned ? "Download cleaned CSV" : "Download CSV";
}
["dropDuplicatesCheck", "dropConstantCheck"].forEach((id) => el(id).addEventListener("change", labelDownload));

function showList(prefix, names) {
  el(`${prefix}Block`).hidden = !names.length;
  el(`${prefix}List`).textContent = names.join(", ");
}

function renderExplore(data) {
  const o = data.overview;
  const select = el("columnSelect");
  setOptions(select, data.columns);
  const firstUseful = data.columns.find((c) => o.numeric_cols.includes(c));
  const notId = data.columns.find((c) => !o.id_cols.includes(c) && !data.quality.empty_cols.includes(c));
  select.value = firstUseful ?? notId ?? data.columns[0];
  loadColumn();

  const pairs = data.top_correlated_pairs;
  el("correlationBlock").hidden = !pairs.length;
  if (pairs.length) {
    el("correlationNote").textContent =
      "1 means two columns rise together exactly, -1 means one falls as the other rises, and 0 means no link. " +
      "This doesn't show that one causes the other." +
      (o.n_rows < 20 ? " With so few rows, these may be chance." : "");
    drawHeatmap("correlationChart", data.correlations);
    renderTable("topPairsTable", pairs);
  }

  renderTable("typesTable", Object.entries(o.types).map(([column, type]) => ({ column, type })));
  renderTable("numericSummaryTable", data.numeric_summary, {
    empty: "There are no number columns.",
    headings: {
      column: "Column", count: "Values", mean: "Average", std: "Standard deviation", min: "Lowest",
      "25%": "25th percentile", "50%": "Median", "75%": "75th percentile", max: "Highest",
      skew: "Skew", missing: "Empty",
    },
  });
}

el("columnSelect").addEventListener("change", () => {
  clearMessages();
  loadColumn();
});

async function loadColumn() {
  const mine = ++columnRequest;
  const column = el("columnSelect").value;
  el("columnPanel").setAttribute("aria-busy", "true"); // hides the previous column until this one arrives
  markOpenColumn();
  let profile;
  try {
    const res = await request(`/api/column/${state.data.upload_id}?${new URLSearchParams({ name: column })}`);
    profile = await res.json();
  } catch (err) {
    if (mine !== columnRequest) return;
    // Never leave the previous column's numbers under the new name.
    el("columnMetrics").replaceChildren();
    el("columnDescription").textContent = "This column could not be loaded.";
    drawChart("columnChart", null);
    el("columnTableWrap").hidden = true;
    el("spaceKey").hidden = true;
    el("columnPanel").removeAttribute("aria-busy");
    handleFailure(err);
    return;
  }
  if (mine !== columnRequest) return; // another column was chosen meanwhile

  el("columnMetrics").innerHTML = [
    metric("Type", profile.type),
    metric("Empty cells", profile.missing_count ? `${format(profile.missing_count)} (${profile.missing_pct}%)` : "None"),
    metric("Different values", format(profile.unique_count)),
    profile.infinite_count ? metric("Infinite, left out", format(profile.infinite_count)) : "",
  ].join("");
  el("columnDescription").textContent = profile.description;
  el("columnTableWrap").hidden = !profile.top_values; // first, because it shares the row with the chart
  drawChart("columnChart", profile.chart && { ...profile.chart, title: `${column}: ${profile.chart.title.toLowerCase()}`, label: profile.description });
  const values = profile.top_values || [];
  renderTable("columnTopValuesTable", values, { showSpaces: true });
  el("spaceKey").hidden = !values.some((r) => typeof r.value === "string" && r.value !== r.value.trim());
  el("columnPanel").removeAttribute("aria-busy");
  play(el("columnMetrics"));
  playChart("columnChart");
}

const metric = (label, value) =>
  `<div class="metric"><div class="label">${label}</div><div class="value">${escapeHtml(value)}</div></div>`;

// ---------- downloads ----------

async function download(url, message) {
  if (isBusy()) return;
  const mine = session;
  clearMessages();
  setBusy(message);
  try {
    const res = await request(url);
    const name = /filename\*=UTF-8''(\S+)/.exec(res.headers.get("Content-Disposition") || "");
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await res.blob());
    link.download = name ? decodeURIComponent(name[1]) : "datacheckup";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
  } catch (err) {
    if (mine === session) handleFailure(err);
  } finally {
    if (mine === session) setBusy("");
  }
}

el("downloadCleanedBtn").addEventListener("click", () => {
  const query = new URLSearchParams({
    drop_duplicates: el("dropDuplicatesCheck").checked,
    drop_constant_cols: el("dropConstantCheck").checked,
  });
  download(`/api/download/cleaned/${state.data.upload_id}?${query}`, "Preparing your file…");
});

el("downloadReportBtn").addEventListener("click", () =>
  download(`/api/download/report/${state.data.upload_id}`, "Preparing your report…")
);

// ---------- charts ----------

const cssColor = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const shorten = (text, max = 24) => (text.length > max ? `${text.slice(0, max - 1)}…` : text);
// Plotly reads some HTML in its labels, and names in people's data are only text.
const chartText = (value) => String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;");

// "Delhi" and "Delhi " look the same until the space is drawn.
const dotSpaces = (text) => text.replace(/^\s+|\s+$/g, (spaces) => "·".repeat(spaces.length));

const inOpenTab = (box) => !box.closest(".tab-panel").hidden;

function plot(id, traces, layout, label) {
  if (!window.Plotly) return;
  const box = el(id);
  box.setAttribute("role", "img");
  box.setAttribute("aria-label", label);
  // Plotly keeps its old width when the box changed while its tab was closed, or
  // when a table joined it in the row.
  if (box._fullLayout && Math.abs(box._fullLayout.width - box.clientWidth) > 1) Plotly.purge(id);
  const axis = { automargin: true, fixedrange: true, gridcolor: cssColor("--rule"), zeroline: false };
  Plotly.react(
    id,
    traces,
    {
      paper_bgcolor: "transparent",
      plot_bgcolor: "transparent",
      font: { family: "Archivo, Segoe UI, sans-serif", size: 13, color: cssColor("--muted") },
      hoverlabel: { bgcolor: cssColor("--ink"), bordercolor: cssColor("--ink"), font: { family: "Archivo, sans-serif", size: 14, color: cssColor("--bg") } },
      margin: { t: 56, l: 72, r: 20, b: 44 },
      ...layout,
      title: {
        text: chartText(shorten(layout.title, box.offsetWidth < 500 ? 36 : 80)),
        font: { size: 15, color: cssColor("--ink"), weight: 650 },
        x: 0, xref: "container", xanchor: "left", pad: { l: 18, t: 16 }, y: 1, yanchor: "top", yref: "container",
      },
      xaxis: { ...axis, ...layout.xaxis },
      yaxis: { ...axis, ...layout.yaxis },
    },
    { responsive: true, displayModeBar: false }
  );
}

function drawChart(id, chart) {
  const box = el(id);
  redraw.set(id, () => drawChart(id, chart));
  if (!inOpenTab(box)) return;
  if (!chart) {
    if (window.Plotly) Plotly.purge(id);
    box.hidden = true;
    return;
  }
  box.hidden = !window.Plotly; // the tables still tell the story without charts
  const names = chart.x.map((v) => (v === null ? "(empty)" : dotSpaces(String(v))));
  const trace = { type: "bar", y: chart.y, marker: { color: cssColor("--bar"), cornerradius: 0 } };
  const layout = { title: chart.title, yaxis: { title: { text: chart.yTitle || "Rows" }, rangemode: "tozero" }, xaxis: { showgrid: false }, bargap: 0.06 };
  if (chart.axis === "linear") {
    trace.x = chart.x;
    trace.hovertemplate = "around %{x}: %{y} rows<extra></extra>";
  } else {
    // Placed by position, so that long names can be shortened without merging bars.
    const step = Math.ceil(names.length / (box.offsetWidth && box.offsetWidth < 500 ? 8 : 16));
    trace.x = names.map((_, i) => i);
    trace.hovertext = names.map((n) => chartText(shorten(n, 80)));
    trace.hovertemplate = "%{hovertext}: %{y}<extra></extra>";
    const shown = trace.x.filter((i) => i % step === 0);
    layout.bargap = Math.max(0.25, 1 - names.length * 0.11); // few bars should not become slabs
    layout.xaxis = { showgrid: false, tickvals: shown, ticktext: shown.map((i) => chartText(shorten(names[i], 16)).replace(/^·+|·+$/g, "<b>$&</b>")) };
  }
  plot(id, [trace], layout, chart.label || chart.title);
}

function drawHeatmap(id, corr) {
  // Beyond this a heatmap is unreadable; the table lists the strongest pairs.
  if (corr.columns.length > 40) {
    drawChart(id, null);
    return;
  }
  redraw.set(id, () => drawHeatmap(id, corr));
  if (!inOpenTab(el(id))) return;
  el(id).hidden = !window.Plotly;
  const positions = corr.columns.map((_, i) => i);
  const labels = corr.columns.map((c) => chartText(shorten(c, 14)));
  const axis = { tickvals: positions, ticktext: labels, showgrid: false, zeroline: false };
  plot(
    id,
    [{
      type: "heatmap", z: corr.matrix.map((row, r) => row.map((v, c) => (r === c ? null : v))), x: positions, y: positions, xgap: 2, ygap: 2,
      colorscale: [[0, cssColor("--low")], [0.5, cssColor("--mid")], [1, cssColor("--high")]],
      // Numbers in the cells while they fit, so that colour is not the only clue.
      texttemplate: corr.columns.length <= (el(id).offsetWidth < 500 ? 5 : 12) ? "%{z}" : "",
      textfont: { size: el(id).offsetWidth < 500 ? 12 : 14, weight: 600, color: "#ffffff" },
      colorbar: { thickness: 10, outlinewidth: 0, tickvals: [-1, 0, 1] },
      zmin: -1, zmax: 1, hovertemplate: "%{z}<extra></extra>",
    }],
    { title: "All pairs of number columns", xaxis: axis, yaxis: { ...axis, autorange: "reversed" } },
    "Heatmap of how strongly number columns move together. The table of pairs lists the strongest ones."
  );
}

// ---------- tables ----------

const format = (v) =>
  typeof v === "number" ? v.toLocaleString(undefined, { maximumSignificantDigits: 12 }) : String(v);

function renderTable(id, rows, { empty = "Nothing to show.", headings = HEADINGS, columns, showSpaces = false } = {}) {
  const table = el(id);
  if (!rows.length) {
    table.innerHTML = `<tbody><tr><td class="empty">${escapeHtml(empty)}</td></tr></tbody>`;
    return;
  }
  const isData = Boolean(columns); // the visitor's own values are shown exactly as they are
  const keys = columns || Object.keys(rows[0]);
  // Calculated numbers line up on the right. The visitor's own values are left as they came.
  const numeric = new Set(isData ? [] : keys.filter((k) => k !== "missing_pct" &&
    rows.some((r) => r[k] !== null) && rows.every((r) => typeof r[k] === "number" || r[k] === null || r[k] === "–")));
  const num = (key) => (numeric.has(key) ? ` class="num"` : "");
  const text = (v) => (showSpaces && typeof v === "string" ? spacesToHtml(v) : escapeHtml(isData ? String(v) : format(v)));
  const head = keys.map((k) => `<th scope="col"${num(k)}>${escapeHtml(Object.hasOwn(headings, k) ? headings[k] : k)}</th>`);
  const cell = (v, key) =>
    key === "missing_pct" && !isData
      ? `<td><span class="meter"><i style="width:${v}%"></i></span>${v}%</td>`
      : v === null || v === undefined || v === ""
      ? `<td class="empty${numeric.has(key) ? " num" : ""}">(empty)</td>`
      : `<td${num(key)}>${text(v)}</td>`;
  const body = rows.map((row) => `<tr>${keys.map((k) => cell(row[k], k)).join("")}</tr>`);
  table.innerHTML = `<thead><tr>${head.join("")}</tr></thead><tbody>${body.join("")}</tbody>`;
}

function escapeHtml(value) {
  const div = document.createElement("div");
  div.textContent = value;
  return div.innerHTML;
}

// Escapes a value and draws the spaces around it, with words for screen readers.
function spacesToHtml(value) {
  const [, before, middle, after] = /^(\s*)([^]*?)(\s*)$/.exec(value);
  const dots = (s) => (s ? `<span class="space" role="img" aria-label="${plural(s.length, "space")}">${"·".repeat(s.length)}</span>` : "");
  return dots(before) + escapeHtml(middle) + dots(after);
}

const escapeAttribute = (value) => escapeHtml(value).replace(/"/g, "&quot;");

play(el("plate"), 2600);
