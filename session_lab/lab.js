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
        pages.length + " steps · " + count + " sessions"));
    list.append(row);
  }
  if (!list.childElementCount) list.textContent = "No sites recorded yet.";
}

function renderRuns(runs) {
  const list = find("#runs");
  const expanded = new Set([...list.querySelectorAll("details[open]")].map(el => el.id));
  list.replaceChildren();
  for (const run of runs) {
    const details = node("details", "");
    details.id = run.site + "-" + run.number;
    details.open = expanded.has(details.id);
    const summary = node("summary", "");
    summary.append(node("strong", run.site + " #" + run.number));
    run.labels.forEach((label, step) => {
      const state = run.states[step];
      summary.append(node("span", label + " · " + state, state.split(" ")[0]));
    });
    details.append(summary);
    for (const [time, step, state] of run.events) {
      const line = node("div", "", "event");
      line.append(node("time", new Date(time).toLocaleString()),
        node("span", (step + 1) + ". " + run.labels[step]), node("strong", state));
      details.append(line);
    }
    list.append(details);
  }
  if (!runs.length) list.textContent = "Open a site to start a session.";
}

async function dashboard() {
  find("#dashboard").hidden = false;
  await poll((sites, runs) => {
    renderSites(sites, runs);
    renderRuns(runs);
  });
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
      node("small", (recorded ? "recorded site · " : "") + pages.length + " steps · " +
        siteRuns.length + (siteRuns.length === 1 ? " session" : " sessions")));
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

    for (const run of siteRuns) {
      const row = node("div", "", "track");
      row.style.setProperty("--steps", pages.length);
      const who = node("span", "#" + run.number, "who");
      const started = run.events[0]?.[0];
      if (started) who.append(node("time", new Date(started).toLocaleString()));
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
      scroll.append(row);
    }
    card.append(scroll);
    list.append(card);
  }
  if (!list.childElementCount) list.textContent = "No sites yet.";
}

async function poll(render) {
  let previous = "";
  while (true) {
    try {
      const [sites, runs] = await Promise.all([request("/api/catalog"), request("/api/history")]);
      const signature = JSON.stringify([sites, runs]);
      if (signature !== previous) {
        render(sites, runs);
        previous = signature;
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
({dashboard, results, trial})[view]().catch(showError);
