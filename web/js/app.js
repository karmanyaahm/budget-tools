// Orchestrator: load DB -> colors -> tabs -> date bar -> render tree + pie.
import { METRICS, NOGROUP, OTHER, buildGroups, fmtMoney, ytd, scopeKey } from "./model.js";
import { openDatabase, fetchBucketTotals, fetchQuietData, dataYearSpan, fetchBucketTxns } from "./db.js";
import { renderStreaks } from "./streaks.js";
import { buildColorMap } from "./colors.js";
import { loadState, saveState, getScope, getOtherPct, setOtherPct, bucketEnabled } from "./state.js";
import { computeSlices, baseSlices, otherizedCount, targetForCount, PieView } from "./pie.js";
import { TreeView } from "./tree.js";
import { DateBar } from "./datebar.js";
import * as fa from "./fileaccess.js";

const $ = (id) => document.getElementById(id);

const state = loadState();
let db = null;
let colorMap = null;
let datebar = null;
let pie = null;
let tree = null;

const STREAKS_KEY = "__streaks__";
const TABS = [...METRICS, { key: STREAKS_KEY, title: "Quiet Days" }];

let activeIdx = Math.min(state.tab || 0, TABS.length - 1);
let currentRows = [];
let currentGroups = [];
let currentGrand = 1;
let spanText = "";
let currentScope = null;
let currentOtherized = new Set();
let currentDayData = null;   // {perBucketSpend, activity, dataMin, dataMax}

// ---------- data load ----------
async function useBytes(bytes, label) {
  db = await openDatabase(bytes);
  rebuildColors();
  const [lo, hi] = dataYearSpan(db);

  datebar = new DateBar($("dateBar"), {
    yearLo: lo, yearHi: hi,
    otherPct: getOtherPct(state, TABS[activeIdx].key),
    includeTransfers: state.includeTransfers,
    onRange: (s, e) => { state.range = [s, e]; saveState(state); reload(s, e); },
    onOtherTarget: (v) => { if (isStreaks()) return; setOtherPct(state, TABS[activeIdx].key, v); saveState(state); recomputeChart(); },
    onOtherStep: (dir) => { if (!isStreaks()) stepOther(dir); },
    onTransfers: (b) => { state.includeTransfers = b; saveState(state); rebuildColors(); reload(...(state.range || ytd())); },
  });

  buildTabs();
  pie = new PieView($("pie"), colorMap);
  pie.onHover = onSliceHover;
  pie.onClick = openTxns;
  $("status").textContent = label ? `Loaded ${label}` : "Loaded";
  $("app").classList.remove("hidden");
  $("dropHint").classList.add("hidden");

  const range = state.range || ytd();
  datebar.setRange(range[0], range[1]); // fires onRange -> reload
}

// Stable per-category colors (by name), built once from the all-time set.
function rebuildColors() {
  const allRows = fetchBucketTotals(db, { includeTransfers: state.includeTransfers });
  const keys = new Set(["group:" + NOGROUP]);
  for (const r of allRows) { keys.add("group:" + r.group_key); keys.add("bucket:" + r.bucket_id); }
  colorMap = buildColorMap(keys);
  if (pie) pie.colorMap = colorMap;
}

// ---------- tabs ----------
function buildTabs() {
  const tabs = $("tabs");
  tabs.innerHTML = "";
  TABS.forEach((m, i) => {
    const b = document.createElement("button");
    b.className = "tab" + (i === activeIdx ? " active" : "");
    b.textContent = m.title.split("·")[0].trim();
    b.addEventListener("click", () => {
      activeIdx = i; state.tab = i; saveState(state);
      [...tabs.children].forEach((c, j) => c.classList.toggle("active", j === i));
      renderActive();
      renderTxns(); // allocations vs bank txns follows the tab
    });
    tabs.append(b);
  });
}

// ---------- reload (DB query for a date range) ----------
function reload(start, end) {
  if (!db) return;
  currentRows = fetchBucketTotals(db, { start, end, includeTransfers: state.includeTransfers });
  currentScope = getScope(state, scopeKey([start, end]));
  spanText = (start || end) ? `${start || "…"} → ${end || "…"}` : "all time";
  if (datebar) datebar.setStatus(spanText);
  renderActive();
  renderTxns();
}

const isStreaks = () => TABS[activeIdx].key === STREAKS_KEY;

function showPanels(mode) { // 'pie' | 'streaks'
  $("chartPanel").classList.toggle("hidden", mode !== "pie");
  $("streaksPanel").classList.toggle("hidden", mode !== "streaks");
  const oc = document.querySelector(".otherctl");
  if (oc) oc.style.display = mode === "pie" ? "" : "none"; // Other ≤ is pie-only
}

// ---------- render the active tab ----------
function renderActive() {
  if (TABS[activeIdx].key === STREAKS_KEY) { renderStreaksTab(); return; }
  showPanels("pie");
  const metric = TABS[activeIdx];
  currentGroups = buildGroups(currentRows, metric.key);
  currentGrand = currentGroups.reduce((a, g) => a + g.total, 0) || 1;

  $("chartTitle").textContent = metric.title;
  $("methodology").textContent = metric.methodology;
  if (datebar) datebar.setOther(getOtherPct(state, metric.key)); // reflect this tab's threshold

  tree = new TreeView($("tree"), {
    groups: currentGroups,
    scope: currentScope,
    metricKey: metric.key,
    colorMap,
    grandTotal: currentGrand,
    onChange: (opts) => {
      saveState(state);
      if (!opts || !opts.treeOnly) recomputeChart();
    },
    onOpen: openTxns,
  });
  recomputeChart();
}

// "Quiet Days" tab: tree of spending categories on the left, no-spend /
// no-activity streak lists on the right. Unticking a bucket drops it from the
// "spend day" calculation. Tree state is per-tab (scope key __streaks__).
function renderStreaksTab() {
  showPanels("streaks");
  const [start, end] = state.range || [null, null];
  currentDayData = fetchQuietData(db, { start, end });
  // Tree of spending buckets (by gross outflow) for category selection.
  currentGroups = buildGroups(currentRows, "gross_spend");
  currentGrand = currentGroups.reduce((a, g) => a + g.total, 0) || 1;

  tree = new TreeView($("tree"), {
    groups: currentGroups,
    scope: currentScope,
    metricKey: STREAKS_KEY,
    colorMap,
    grandTotal: currentGrand,
    onChange: () => { saveState(state); recomputeStreaks(); },
  });
  recomputeStreaks();
}

function recomputeStreaks() {
  // Union the spend-days of every ticked bucket.
  const spend = new Set();
  for (const g of currentGroups) {
    for (const b of g.buckets) {
      if (!bucketEnabled(currentScope, STREAKS_KEY, b.id)) continue;
      const days = currentDayData.perBucketSpend.get(b.id);
      if (days) for (const d of days) spend.add(d);
    }
  }
  renderStreaks($("streaksPanel"), {
    spend,
    activity: currentDayData.activity,
    dataMin: currentDayData.dataMin,
    dataMax: currentDayData.dataMax,
  }, state.range);
}

function recomputeChart() {
  const metric = TABS[activeIdx];
  const { slices, otherized, visible } = computeSlices(currentGroups, currentScope, metric.key, getOtherPct(state, metric.key));
  currentOtherized = otherized;
  pie.render(slices, currentGrand);
  if (tree) tree.applyGrey(otherized);
  const shown = currentGrand ? (visible / currentGrand) * 100 : 0;
  $("totals").textContent = slices.length
    ? `${spanText} · total ${fmtMoney(currentGrand)} · showing ${shown.toFixed(0)}% (${fmtMoney(visible)})`
    : `${spanText} · nothing selected`;
}

// Highlight the hovered pie slice in the tree. A combined-group slice
// highlights the whole category (group row + its bucket rows); "Other"
// highlights every row it absorbed.
function onSliceHover(colorKey) {
  if (!tree) return;
  if (!colorKey) { tree.highlight(new Set()); return; }
  const set = new Set([colorKey]);
  if (colorKey === OTHER) {
    for (const ck of currentOtherized) set.add(ck);
  } else if (colorKey.startsWith("group:")) {
    const key = colorKey.slice("group:".length);
    const g = currentGroups.find((x) => x.key === key);
    if (g) for (const b of g.buckets) set.add("bucket:" + b.id);
  }
  tree.highlight(set);
}

// ---------- transaction list (click a tree label or pie slice) ----------
let txnKey = null;
let txnRows = [];

function bucketsFor(colorKey) {
  if (colorKey === OTHER) return [...currentOtherized].flatMap(bucketsFor);
  if (colorKey.startsWith("bucket:")) {
    for (const g of currentGroups) for (const b of g.buckets) if ("bucket:" + b.id === colorKey) return [b.id];
    return [];
  }
  const g = currentGroups.find((x) => "group:" + x.key === colorKey);
  if (!g) return [];
  // A combined group slice only counts its ticked buckets.
  const mk = TABS[activeIdx].key;
  return g.buckets.filter((b) => bucketEnabled(currentScope, mk, b.id)).map((b) => b.id);
}

function nameFor(colorKey) {
  if (colorKey === OTHER) return "Other";
  for (const g of currentGroups) {
    if ("group:" + g.key === colorKey) return g.name;
    const b = g.buckets.find((x) => "bucket:" + x.id === colorKey);
    if (b) return `${b.name} (${g.name})`;
  }
  return "";
}

const esc = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const fmtCents = (c) => (c < 0 ? "−$" : "+$") + (Math.abs(c) / 100).toFixed(2);

// Tab-separated with a header row, so it pastes straight into a spreadsheet.
async function copyTxns() {
  const clean = (t) => String(t ?? "").replace(/[\t\r\n]+/g, " ").trim();
  const lines = [["Date", "Amount", "Payee", "Bucket", "Account", "Notes"].join("\t")];
  for (const r of txnRows) {
    lines.push([r.d, (r.amount / 100).toFixed(2), r.what,
                r.bname, r.acct, r.notes].map(clean).join("\t"));
  }
  const text = lines.join("\n") + "\n";
  const btn = $("txnCopy");
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // navigator.clipboard needs a secure context (not plain-http LAN IPs)
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.append(ta); ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  btn.textContent = `Copied ${txnRows.length}`;
  setTimeout(() => { btn.textContent = "Copy"; }, 1500);
}

function openTxns(colorKey) {
  txnKey = colorKey;
  renderTxns();
}

// Columns: [key, header, default width px]. Widths are draggable and saved.
const TXN_COLS = [["d", "Date", 88], ["amt", "Amount", 82], ["what", "Payee", 220],
                  ["bname", "Bucket", 130], ["acct", "Account", 120], ["notes", "Notes", 220]];
const txnLayout = JSON.parse(localStorage.getItem("txnLayout") || "{}");
const saveLayout = () => localStorage.setItem("txnLayout", JSON.stringify(txnLayout));
txnLayout.cols ||= {};

// table-layout:fixed only honors <col> widths if the table width is their sum.
function fitTxnTable() {
  const sum = [...$("txnCols").children].reduce((a, c) => a + parseFloat(c.style.width), 0);
  $("txnCols").closest("table").style.width = sum + "px";
}

function buildTxnHead(multi) {
  const cols = TXN_COLS.filter(([k]) => multi || k !== "bname");
  $("txnCols").innerHTML = cols.map(([k, , w]) => `<col data-k="${k}" style="width:${txnLayout.cols[k] || w}px">`).join("");
  $("txnHead").innerHTML = cols.map(([k, h]) => `<th data-k="${k}">${h}<span class="colgrip"></span></th>`).join("");
  for (const th of $("txnHead").children) {
    th.querySelector(".colgrip").addEventListener("pointerdown", (e) => {
      e.preventDefault(); e.stopPropagation();
      const k = th.dataset.k, col = $("txnCols").querySelector(`[data-k="${k}"]`);
      const x0 = e.clientX, w0 = parseFloat(col.style.width);
      const move = (ev) => { col.style.width = Math.max(40, w0 + ev.clientX - x0) + "px"; fitTxnTable(); };
      const up = () => {
        txnLayout.cols[k] = parseFloat(col.style.width); saveLayout();
        removeEventListener("pointermove", move); removeEventListener("pointerup", up);
      };
      addEventListener("pointermove", move); addEventListener("pointerup", up);
    });
  }
  fitTxnTable();
  return cols;
}

function renderTxns() {
  const panel = $("txnPanel");
  if (!txnKey || !db) { panel.classList.add("hidden"); return; }
  const ids = bucketsFor(txnKey);
  const [start, end] = state.range || [null, null];
  const kind = TABS[activeIdx].key === "alloc_in" ? "alloc" : "txn";
  const rows = fetchBucketTxns(db, ids, { start, end, kind, includeTransfers: state.includeTransfers });
  txnRows = rows;
  const out = rows.reduce((a, r) => a + (r.amount < 0 ? -r.amount : 0), 0);
  const inn = rows.reduce((a, r) => a + (r.amount > 0 ? r.amount : 0), 0);
  $("txnTitle").textContent = nameFor(txnKey);
  $("txnSub").textContent = `${spanText} · ${rows.length} ${kind === "alloc" ? "allocations" : "transactions"} · out ${fmtMoney(out)} · in ${fmtMoney(inn)}`;
  const cols = buildTxnHead(ids.length > 1);
  const cell = (r, k) => {
    if (k === "amt") return `<td class="amt ${r.amount < 0 ? "neg" : "pos"}">${fmtCents(r.amount)}</td>`;
    const v = r[k] || "";
    return `<td class="${k}" title="${esc(v)}">${esc(v)}</td>`;
  };
  $("txnBody").innerHTML = rows.length
    ? rows.map((r) => `<tr>${cols.map(([k]) => cell(r, k)).join("")}</tr>`).join("")
    : `<tr><td colspan="${cols.length}" class="empty">No transactions in this range.</td></tr>`;
  if (txnLayout.width) panel.style.width = txnLayout.width + "px";
  panel.classList.remove("hidden");
}

// Drag the panel's left edge to resize it.
function wireTxnGrip() {
  $("txnGrip").addEventListener("pointerdown", (e) => {
    e.preventDefault();
    const panel = $("txnPanel");
    const move = (ev) => { panel.style.width = Math.max(320, Math.min(innerWidth, innerWidth - ev.clientX)) + "px"; };
    const up = () => {
      txnLayout.width = parseFloat(panel.style.width); saveLayout();
      removeEventListener("pointermove", move); removeEventListener("pointerup", up);
    };
    addEventListener("pointermove", move); addEventListener("pointerup", up);
  });
}

// Step the "Other" target by one category:
//  dir>0 -> absorb the smallest currently-visible category into Other
//  dir<0 -> release the largest currently-hidden category back to the pie
function stepOther(dir) {
  const metric = TABS[activeIdx];
  const base = baseSlices(currentGroups, currentScope, metric.key);
  const total = base.reduce((a, s) => a + s.val, 0);
  if (!total) return;
  const sortedAsc = [...base].sort((a, b) => a.val - b.val);
  let k = otherizedCount(sortedAsc, total, getOtherPct(state, metric.key));
  let k2 = k + (dir > 0 ? 1 : -1);
  if (k2 === 1) k2 = dir > 0 ? 2 : 0; // Other needs >=2 members to exist
  k2 = Math.max(0, Math.min(sortedAsc.length, k2));
  const target = k2 >= 2 ? targetForCount(sortedAsc, total, k2) : 0;
  setOtherPct(state, metric.key, target);
  saveState(state);
  datebar.setOther(target);
  recomputeChart();
}

// ---------- file controls ----------
async function handleFileInput(e) {
  const f = e.target.files[0];
  if (!f) return;
  const bytes = new Uint8Array(await f.arrayBuffer());
  await useBytes(bytes, f.name);
}

async function handlePick() {
  try {
    const h = await fa.pickFile();
    await fa.saveHandle(h);
    const { bytes, name } = await fa.readHandle(h);
    window._dbHandle = h;
    await useBytes(bytes, name);
  } catch (e) { if (e.name !== "AbortError") console.warn(e); }
}

async function tryReconnect() {
  const h = await fa.loadHandle();
  if (!h) return;
  const btn = $("reconnectBtn");
  btn.classList.remove("hidden");
  btn.textContent = `Reconnect ${h.name || "last file"}`;
  btn.onclick = async () => {
    if (await fa.ensurePermission(h, true)) {
      const { bytes, name } = await fa.readHandle(h);
      window._dbHandle = h;
      await useBytes(bytes, name);
      btn.classList.add("hidden");
    }
  };
}

// reload button (re-read current FS handle)
async function refreshData() {
  const h = window._dbHandle;
  if (!h) { $("status").textContent = "No persistent file; re-upload to refresh."; return; }
  if (await fa.ensurePermission(h, true)) {
    const { bytes } = await fa.readHandle(h);
    db = await openDatabase(bytes);
    rebuildColors();
    reload(...(state.range || ytd()));
  }
}

// All / Split buttons (operate on the live tree)
function wireTreeButtons() {
  $("combineAll").addEventListener("click", () => tree && tree.setAll(true));
  $("splitAll").addEventListener("click", () => tree && tree.setAll(false));
}

// Try the server-provided default file (web/default.buckets via `make FILE=...`).
async function tryAutoload() {
  try {
    const res = await fetch("default.buckets", { cache: "no-store" });
    if (!res.ok) return false;
    const bytes = new Uint8Array(await res.arrayBuffer());
    if (bytes.length < 16) return false;
    await useBytes(bytes, "default.buckets");
    return true;
  } catch { return false; }
}

function init() {
  $("fileInput").addEventListener("change", handleFileInput);
  tryAutoload();
  if (fa.supportsFS()) {
    $("pickBtn").classList.remove("hidden");
    $("pickBtn").addEventListener("click", handlePick);
    $("refreshBtn").addEventListener("click", refreshData);
    tryReconnect();
  }
  wireTreeButtons();
  $("txnClose").addEventListener("click", () => { txnKey = null; renderTxns(); });
  $("txnCopy").addEventListener("click", copyTxns);
  wireTxnGrip();
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && txnKey) { txnKey = null; renderTxns(); } });
}

init();
