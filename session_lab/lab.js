const mount = new URL(document.currentScript.src).pathname.slice(0, -"/lab.js".length);
const currentPath = location.pathname.slice(mount.length);
const find = selector => document.querySelector(selector);

function node(tag, text, className) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  return el;
}

async function request(path, options) {
  const response = await fetch(mount + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data);
  return data;
}

function showError(error) {
  const alert = find("[role=alert]");
  alert.textContent = error.message;
  alert.hidden = false;
}

function renderSites(sites, runs) {
  const list = find("#sites");
  list.replaceChildren();
  for (const [site, pages] of Object.entries(sites)) {
    const row = node("article", "");
    const recorded = pages.some(page => page.recorded);
    const link = node("a", site);
    // Recorded flows open on their original replayed origin through the proxy.
    link.href = recorded ? pages[0].url : mount + pages[0].path;
    link.target = "_blank";
    link.rel = "noopener";
    const count = runs.filter(run => run.site === site).length;
    row.append(link, node("span", pages.map(page => page.category).join("  →  ")),
      node("small", (recorded ? "recorded site · " : "") +
        pages.length + (pages.length === 1 ? " step · " : " steps · ") +
        count + (count === 1 ? " session" : " sessions")));
    list.append(row);
  }
  if (!list.childElementCount) list.textContent = "No sites recorded yet.";
}

async function clearSessions(body) {
  await request("/api/clear", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body || {})
  });
  forceRefresh = true;
}

async function deleteRecording(item) {
  const name = item.site + (item.run ? " / " + item.run : "");
  if (!confirm(`Delete the recording folder "${name}" from disk? This cannot be undone.`))
    return;
  await request("/api/recordings/delete", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({path: item.path})
  });
  forceRefresh = true;
}

// Flatten runs to one record per (session, step) for analysis: the furthest
// state of each step and the first time each state was reached.
function exportRows(runs) {
  const rows = [];
  for (const run of runs) {
    run.labels.forEach((category, step) => {
      const timeOf = name => {
        const ev = run.events.find(e => e[1] === step && e[2] === name);
        return ev ? ev[0] : "";
      };
      rows.push({
        site: run.site, session: run.number, token: run.token || "",
        step: step + 1, category, state: run.states[step],
        entered_at: timeOf("Entered"), filled_at: timeOf("Filled"),
        submitted_at: timeOf("Submitted")
      });
    });
  }
  return rows;
}

function toCsv(rows) {
  const cols = ["site", "session", "token", "step", "category", "state",
                "entered_at", "filled_at", "submitted_at"];
  const cell = v => {
    const text = v === null || v === undefined ? "" : String(v);
    return /[",\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  };
  return [cols.join(","), ...rows.map(r => cols.map(c => cell(r[c])).join(","))].join("\r\n");
}

function download(name, text, type) {
  const blob = new Blob([text], {type});
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function exportSessions(format) {
  const runs = await request("/api/history");
  const stamp = new Date().toISOString().replace(/[:T]/g, "-").slice(0, 19);
  if (format === "csv") {
    download(`session-lab-${stamp}.csv`, toCsv(exportRows(runs)), "text/csv");
  } else {
    const payload = {exported_at: new Date().toISOString(), sessions: runs};
    download(`session-lab-${stamp}.json`, JSON.stringify(payload, null, 2), "application/json");
  }
}

async function deleteRuns(runs, label) {
  if (label && !confirm(label)) return;
  // One request per run keeps each body tiny and within the size limit.
  // A run with no token would otherwise clear everything, so skip it.
  for (const run of runs) if (run.token) await clearSessions({token: run.token});
}

// Group a site's runs by the exact states they reached, newest group first.
function groupRuns(runs) {
  const groups = new Map();
  for (const run of runs) {
    const key = JSON.stringify(run.states);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  }
  return [...groups.values()].map(members => {
    members.sort((a, b) => b.number - a.number);
    const latest = members[0].events.map(e => e[0]).sort().pop() || "";
    return {members, latest};
  }).sort((a, b) => b.latest.localeCompare(a.latest));
}

function delButton(text, handler) {
  const button = node("button", text, "del");
  button.type = "button";
  button.onclick = async event => {
    event.preventDefault();
    event.stopPropagation();
    button.disabled = true;
    try { await handler(); } catch (error) { showError(error); button.disabled = false; }
  };
  return button;
}

function renderRuns(runs) {
  const list = find("#runs");
  for (const id of ["clear-all", "export-csv", "export-json"]) find("#" + id).hidden = !runs.length;
  const expanded = new Set([...list.querySelectorAll("details[open]")].map(el => el.id));
  list.replaceChildren();
  // Group runs per site, then by identical outcome; expand to see each run.
  const bySite = new Map();
  for (const run of runs) {
    if (!bySite.has(run.site)) bySite.set(run.site, []);
    bySite.get(run.site).push(run);
  }
  for (const [site, siteRuns] of bySite) {
    for (const {members} of groupRuns(siteRuns)) {
      const sample = members[0];
      const details = node("details", "", "group");
      details.id = site + "::" + JSON.stringify(sample.states);
      details.open = expanded.has(details.id);
      const summary = node("summary", "");
      summary.append(node("strong", site));
      sample.labels.forEach((label, step) => {
        const state = sample.states[step];
        summary.append(node("span", label + " · " + state, state.split(" ")[0]));
      });
      if (members.length > 1) summary.append(node("span", "×" + members.length, "count"));
      summary.append(delButton("Delete",
        () => deleteRuns(members,
          members.length > 1 ? `Delete these ${members.length} sessions?` : null)));
      details.append(summary);
      for (const run of members) {
        const head = node("div", "", "subrun");
        head.append(node("time", new Date(run.events[0]?.[0] || Date.now()).toLocaleString()),
          node("strong", "#" + run.number));
        head.append(delButton("Delete", () => deleteRuns([run])));
        details.append(head);
        for (const [time, step, state] of run.events) {
          const line = node("div", "", "event");
          line.append(node("time", new Date(time).toLocaleString()),
            node("span", (step + 1) + ". " + run.labels[step]), node("strong", state));
          details.append(line);
        }
      }
      list.append(details);
    }
  }
  if (!runs.length) list.textContent = "Open a site to start a session.";
}

function recordingRow(item) {
  const row = node("article", "", "recording");
  const name = node("div", item.site, "name");
  if (item.run) name.append(node("small", item.run));
  const detail = node("div", "", "detail");
  detail.append(node("span", item.flow.length ? item.flow.join("  →  ")
                                          : "No step labels yet", item.flow.length ? "flow" : "flow none"));
  detail.append(document.createTextNode(
    item.hosts.join(", ") + " · " + item.screens + (item.screens === 1 ? " screen" : " screens")));
  const state = node("div", "", "state");
  if (item.served) {
    const link = node("a", "Open");
    link.href = item.open_url;
    link.target = "_blank";
    link.rel = "noopener";
    state.append(link);
  } else {
    state.append(node("span", "Not loaded by this proxy"));
  }
  if (item.note) state.append(node("small", item.note, "note"));
  state.append(delButton("Delete recording", () => deleteRecording(item)));
  row.append(name, detail, state);
  return row;
}

function renderRecordings(items) {
  const list = find("#recordings");
  const open = new Set([...list.querySelectorAll("details[open]")].map(el => el.dataset.site));
  list.replaceChildren();
  const bySite = new Map();
  for (const item of items) {
    if (!bySite.has(item.site)) bySite.set(item.site, []);
    bySite.get(item.site).push(item);
  }
  for (const [site, runs] of bySite) {
    // The newest run is what the all-recordings proxy serves; a single-run
    // proxy may serve an older one, so a served run is always shown.
    const main = runs.find(run => run.served) || runs[0];
    list.append(recordingRow(main));
    const rest = runs.filter(run => run !== main);
    if (rest.length) {
      const older = node("details", "", "older");
      older.dataset.site = site;
      older.open = open.has(site);
      older.append(node("summary", rest.length + (rest.length === 1 ? " other run" : " other runs")));
      rest.forEach(run => older.append(recordingRow(run)));
      list.append(older);
    }
  }
  if (!items.length) list.textContent = "No recordings found under recordings\\ yet.";
}

function paintDomainToggle(data) {
  find("#domain-overrides").checked = data.enabled;
  find("#domain-toggle-state").textContent = data.enabled
    ? `on \u00b7 ${data.count} domain${data.count === 1 ? "" : "s"} remapped`
    : "off \u00b7 showing original domains";
}

async function setupDomainToggle() {
  const wrap = find("#domain-toggle");
  const box = find("#domain-overrides");
  let info;
  try { info = await request("/api/domain-overrides"); }
  catch { return; }
  // Nothing to toggle until at least one domain is actually remapped.
  if (!info.has_overrides) { wrap.hidden = true; return; }
  paintDomainToggle(info);
  wrap.hidden = false;
  if (box.dataset.bound) return;
  box.dataset.bound = "1";
  box.addEventListener("change", async () => {
    box.disabled = true;
    try {
      const data = await request("/api/domain-overrides", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({enabled: box.checked})
      });
      paintDomainToggle(data);
      // Show the new domains in the recording list at once.
      renderRecordings(await request("/api/recordings"));
    } catch (error) { showError(error); }
    finally { box.disabled = false; }
  });
}

async function dashboard() {
  find("#dashboard").hidden = false;
  await setupDomainToggle();
  await poll((sites, runs, recordings) => {
    renderRecordings(recordings);
    renderSites(sites, runs);
    renderRuns(runs);
  }, true);
}

async function trial() {
  const sites = await request("/api/catalog");
  const site = Object.keys(sites).find(name => sites[name].some(page => page.path === currentPath));
  if (!site) throw new Error("This page has moved. Open the site again.");
  const pages = sites[site];
  const step = pages.findIndex(page => page.path === currentPath);
  const page = pages[step];
  const navigation = performance.getEntriesByType("navigation")[0]?.type;
  const key = "session-lab:" + site;
  let token = navigation === "reload" || navigation === "back_forward" ? history.state?.token : null;
  if (step > 0 && !token) {
    token = sessionStorage.getItem(key);
    if (!token) throw new Error("Open the first page to start a session.");
  }

  async function log(action) {
    const result = await request("/api/events", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({site, step, token, action})
    });
    token = result.token;
  }

  await log("Entered");
  history.replaceState({token}, "");
  sessionStorage.removeItem(key);
  find("#position").textContent = site + " / Step " + (step + 1) + " of " + pages.length;
  find("#category").textContent = page.category;
  const input = find("#sample");
  const advance = find("#advance");
  advance.textContent = step + 1 === pages.length ? "Finish" : page.button;
  let pending;
  input.oninput = () => {
    if (input.value.length && !pending) {
      pending = log("Filled").catch(error => {
        pending = null;
        showError(error);
        return false;
      });
    }
  };
  advance.onclick = async () => {
    advance.disabled = input.disabled = true;
    try {
      if ((await pending) === false) await log("Filled");
      await log("Submitted");
      if (step + 1 < pages.length) {
        sessionStorage.setItem(key, token);
        location.assign(mount + pages[step + 1].path);
      } else {
        const link = node("a", "View sessions");
        link.href = mount + "/";
        find("#trial").replaceChildren(node("h1", "Session complete"), link);
      }
    } catch (error) {
      showError(error);
      advance.disabled = input.disabled = false;
    }
  };
  find("#trial").hidden = false;
}

// Results: per site, the flow's steps as dots joined by lines, one row per
// session. Green = Submitted, orange = Filled only, red = the step where the
// session stopped, grey = not reached.
const DOT_TITLES = {Submitted: "Submitted", Filled: "Filled only (not submitted)",
                    Entered: "Stopped here (entered, nothing filled)", Not: "Not reached"};

function stateClass(state) {
  return state === "Not reached" ? "Not" : state;
}

function stopSummary(pages, siteRuns) {
  const counts = new Map();
  let complete = 0;
  for (const run of siteRuns) {
    if (run.states.every(state => state === "Submitted")) { complete += 1; continue; }
    const last = run.states.findLastIndex(state => state !== "Not reached");
    // Submitted a step but never loaded the next one: stopped between them.
    const key = last >= 0 && run.states[last] === "Submitted"
      ? "after " + pages[last].category
      : (last >= 0 ? pages[last].category + " · " + (run.states[last] === "Filled" ? "filled" : "entered") : "no step");
    counts.set(key, (counts.get(key) || 0) + 1);
  }
  return {complete, counts};
}

function renderResults(sites, runs) {
  const list = find("#result-sites");
  const openGroups = new Set([...list.querySelectorAll("details[open]")].map(el => el.id));
  for (const id of ["clear-all-results", "export-csv-results", "export-json-results"])
    find("#" + id).hidden = !runs.length;
  list.replaceChildren();
  const active = Object.entries(sites).map(([site, pages]) => {
    const siteRuns = runs.filter(run => run.site === site);
    const latest = siteRuns.flatMap(run => run.events.map(event => event[0])).sort().pop() || "";
    return {site, pages, siteRuns, latest};
  }).sort((a, b) => b.latest.localeCompare(a.latest) || a.site.localeCompare(b.site));

  for (const {site, pages, siteRuns} of active) {
    const card = node("section", "", "result");
    card.setAttribute("aria-label", site);
    const head = node("div", "", "result-head");
    const recorded = pages.some(page => page.recorded);
    head.append(node("h2", site),
      node("small", (recorded ? "recorded site · " : "") + pages.length +
        (pages.length === 1 ? " step · " : " steps · ") +
        siteRuns.length + (siteRuns.length === 1 ? " session" : " sessions")));
    if (siteRuns.length) head.append(delButton("Clear site",
      () => deleteRuns(siteRuns, `Delete all ${siteRuns.length} sessions for ${site}?`)));
    card.append(head);
    if (!siteRuns.length) {
      card.append(node("p", "No sessions yet.", "empty"));
      list.append(card);
      continue;
    }
    const {complete, counts} = stopSummary(pages, siteRuns);
    const stops = node("div", "", "stops");
    stops.append(node("span", "Completed: " + complete + " / " + siteRuns.length, "complete"));
    for (const [label, count] of counts) stops.append(node("span", "Stopped " + label + ": " + count));
    card.append(stops);

    const scroll = node("div", "", "track-scroll");
    const header = node("div", "", "track head");
    header.style.setProperty("--steps", pages.length);
    header.append(node("span", "Session", "who"));
    pages.forEach((page, step) => {
      const reached = siteRuns.filter(run => run.states[step] !== "Not reached").length;
      const submitted = siteRuns.filter(run => run.states[step] === "Submitted").length;
      const cell = node("span", page.category, "step");
      cell.append(node("small", reached + " reached · " + submitted + " submitted"));
      header.append(cell);
    });
    scroll.append(header);

    function dotsRow(run, who) {
      const row = node("div", "", "track");
      row.style.setProperty("--steps", pages.length);
      row.append(who);
      run.states.forEach((state, step) => {
        const cell = node("span", "", "cell");
        if (step > 0 && run.states[step - 1] === "Submitted") cell.classList.add("in-done");
        if (state === "Submitted" && step + 1 < run.states.length) cell.classList.add("out-done");
        const dot = node("i", "", "dot " + stateClass(state));
        const when = run.events.filter(event => event[1] === step).pop();
        dot.title = pages[step].category + ": " + DOT_TITLES[stateClass(state)] +
          (when ? " · " + new Date(when[0]).toLocaleTimeString() : "");
        dot.setAttribute("role", "img");
        dot.setAttribute("aria-label", dot.title);
        cell.append(dot);
        row.append(cell);
      });
      return row;
    }
    // Identical outcomes collapse into one row with a count; expand for each.
    for (const {members} of groupRuns(siteRuns)) {
      const sample = members[0];
      if (members.length === 1) {
        const who = node("span", "#" + sample.number, "who");
        const started = sample.events[0]?.[0];
        if (started) who.append(node("time", new Date(started).toLocaleString()));
        who.append(delButton("Delete", () => deleteRuns(members)));
        scroll.append(dotsRow(sample, who));
        continue;
      }
      const details = node("details", "", "group");
      details.id = site + "::r::" + JSON.stringify(sample.states);
      details.open = openGroups.has(details.id);
      const summary = node("summary", "");
      const who = node("span", "", "who");
      who.append(node("span", "×" + members.length, "count"));
      who.append(delButton("Delete",
        () => deleteRuns(members, `Delete these ${members.length} sessions?`)));
      summary.append(dotsRow(sample, who));
      details.append(summary);
      for (const run of members) {
        const line = node("div", "", "subrun");
        line.append(node("time", new Date(run.events[0]?.[0] || Date.now()).toLocaleString()),
          node("strong", "#" + run.number));
        line.append(delButton("Delete", () => deleteRuns([run])));
        details.append(line);
      }
      scroll.append(details);
    }
    card.append(scroll);
    list.append(card);
  }
  if (!list.childElementCount) list.textContent = "No sites yet.";
}

let forceRefresh = false;
async function poll(render, withRecordings = false) {
  let previous = "";
  while (true) {
    try {
      const [sites, runs, recordings] = await Promise.all([
        request("/api/catalog"), request("/api/history"),
        withRecordings ? request("/api/recordings") : Promise.resolve([])]);
      const signature = JSON.stringify([sites, runs, recordings]);
      if (signature !== previous || forceRefresh) {
        render(sites, runs, recordings);
        previous = signature;
        forceRefresh = false;
      }
      find("[role=alert]").hidden = true;
    } catch (error) {
      showError(error);
    }
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
}

async function results() {
  find("#results").hidden = false;
  await poll(renderResults);
}

const view = currentPath === "/" ? "dashboard" : currentPath === "/results" ? "results" : "trial";
for (const tab of document.querySelectorAll("header .tab")) {
  if (tab.dataset.view === view) tab.setAttribute("aria-current", "page");
}
if (view === "trial") find("header nav").hidden = true;
for (const id of ["clear-all", "clear-all-results"]) {
  const button = find("#" + id);
  if (button) button.onclick = async () => {
    if (!confirm("Delete every session record? This cannot be undone.")) return;
    button.disabled = true;
    try { await clearSessions({}); } catch (error) { showError(error); }
    button.disabled = false;
  };
}
for (const [id, format] of [["export-csv", "csv"], ["export-json", "json"],
                            ["export-csv-results", "csv"], ["export-json-results", "json"]]) {
  const button = find("#" + id);
  if (button) button.onclick = () => exportSessions(format).catch(showError);
}
({dashboard, results, trial})[view]().catch(showError);
