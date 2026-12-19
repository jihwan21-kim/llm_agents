# Local session lab

Run from the repository root with Python 3.10 or later.

## Use the existing experiment manager

Start the updated project proxy with `start-proxy-windows.bat`. Open the dedicated browser with `open-chrome-windows.bat --manager` and click **Session lab** at http://mock.test/. The manager serves the dashboard, simulation steps and event API directly under `/session-lab/`.

After installing Playwright as described below, record a new synthetic flow with the proxy running.

```sh
python session_lab/lab.py --record asdf --manager
```

This mode loads the built-in preview through the project proxy on 127.0.0.1:8080. Follow the terminal steps below. In this mode, changing the value of "/demo/email" to "/demo/start" moves the demo entry to http://mock.test/session-lab/demo/start. The host stays fixed to the manager. The two modes share local site definitions and run history.

## Standalone dashboard

```sh
python session_lab/lab.py
```

Open http://127.0.0.1:8765/ and click **demo**. Leave the dashboard open to see updates every 1.5 seconds. Expand a session for timestamps. Use the exact loopback address shown by the server. Use `--port 8766` if the default port is occupied.

## Record a synthetic flow

```sh
python -m pip install playwright
python -m playwright install chromium
python session_lab/lab.py --record asdf
```

1. Enter a category number in the terminal. The local preview shows its label.
2. Enter `n` or `next` to save the step.
3. Click **Next** or **Continue** in the preview, then select the next category in the terminal. Saving the next step records the chosen transition.
4. Enter `q` or `quit` after the last save. The last step always uses **Finish**.

Use a new name per site. Run one recorder at a time. If a recorder was killed, remove the leftover .record.lock only after it exits.

Edit categories.json for future labels. Each sites/<name>/metadata.json contains ordered step definitions for the shared local template. In urls.json each key is the original local path and each value is its current route. Change the value of "/demo/email" to "/demo/start" to move that page. Use unique paths with letters, digits, underscores or hyphens in each segment. Make changes between runs. The dashboard picks them up automatically.

## Session semantics

- Opening the first path starts a run, including from a direct link. Reload and history navigation reuse the current history entry. Later pages require a transition in the same tab.
- Entered marks page initialization. Filled marks the first nonempty input. Submitted marks the navigation click. A step may skip Filled. The database retains the first timestamp per event per step and the dashboard shows the furthest state reached.
- Use dummy text only. Input contents stay in the browser. Session numbers, labels, paths, event types and UTC timestamps persist locally in sessions.sqlite3, ignored by Git.
- The recorder saves a sequence of local simulation steps using the bundled preview. The session list covers these simulations only.

## Recorded sites

Real-site recordings made with `record-site-windows.bat` can be tracked here
too: label their screens with categories while recording or with
`label-recording-windows.bat`, then replay them with the mock proxy. They are
listed as "recorded site" in the dashboard and open on their original
replayed origin. See "Session tracking on recorded sites" in the main README.

## Results view

`http://mock.test/session-lab/results` (the **Results** tab at the top) shows
each site's steps as dots joined by lines, one row per session, newest
first: green = Submitted, orange = Filled only, red = the step where the
session stopped, grey = not reached. Each site card also counts completed
sessions and where the others stopped. Hover a dot for its time.

## Deleting and grouping sessions

On the dashboard, sessions with the identical outcome are grouped into one
row with a count (e.g. ×3); expand it to see each run. This applies to both
the Sessions tab and the Results tab. Each group, each single run, each site
(Results) and a "Clear all sessions" button can delete records. Deletion
removes rows from sessions.sqlite3 only; recordings and labels are untouched.

## Deleting recordings

Each recording in the dashboard's Recordings list has a **Delete recording**
button that removes its folder from `recordings/` on disk (after a confirm).
The path is validated to stay strictly inside `recordings/` — nothing outside
it can be removed — and an emptied site folder is cleaned up. Deleting a
recording the running proxy is serving is fine; it keeps serving from memory
until the proxy restarts.

## Exporting results

The Sessions and Results tabs have **Export CSV** and **Export JSON** buttons.
- CSV is one row per (session, step): site, session, token, step, category,
  furthest state, and the first Entered/Filled/Submitted timestamps — ready
  for a spreadsheet or pandas.
- JSON holds each session with its labels, per-step states and full event log.
Both download locally from the page; nothing is sent anywhere.

## Live-POST recording and multi-label screens

- `record-live-windows.bat --url "https://site/"` records with `--allow-live-post`,
  so a POST-driven login/flow reaches the real site and the next screen is
  captured. Use synthetic values only (e.g. `asdf@asdf.com` / `12341234`); the
  POST reaches the real server at record time. PUT/PATCH/DELETE stay blocked and
  POST bodies are dropped from the saved HAR. Replay never contacts the real site.
- A screen can carry several categories (a form asking for more than one thing).
  While recording, each number toggles a category; with `label-recording-windows.bat`
  use commas: `--set 3=1,2`. Category 10 is "Security Info".
