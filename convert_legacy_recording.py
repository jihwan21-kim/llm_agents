#!/usr/bin/env python3
"""Convert a legacy recording into the current replay format.

Early recordings were saved as ``bundle.json`` (steps only, no transitions) plus
``actions.json`` (a flat, timestamped action log), the step snapshots and a raw
``trace.har``. The current replay (``capture_replay.CaptureReplay``) instead
reads the forward-navigation graph from ``bundle.json["transitions"]`` and serves
static assets unpacked from a sanitised ``trace.har``.

This tool rebuilds the missing pieces offline:

* ``transitions`` are reconstructed by correlating the action log's timestamps
  with the step boundaries: for every pair of steps whose URL changes, the
  click/submit that immediately preceded the navigation becomes the forward
  edge. Same-URL "fill" frames need no edge -- the replay reaches them through
  the recorded form ``action=`` links and its same-URL sibling handling.
* ``trace.har`` is sanitised (headers, cookies and request bodies dropped) and
  its CSS/font/image responses are unpacked into ``assets/`` with a manifest.
* ``navigation-analysis.json`` and the empty event side-cars are written so the
  folder matches a freshly captured recording.

The captured JavaScript is never executed; only reviewed static snapshots are
served. Usage::

    python3 -I convert_legacy_recording.py <old-recording-dir> <output-dir> \\
        [--app APP] [--labels '{"0":["Email","Password"], ...}']
"""
import argparse
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from record_site import sanitize_har, read_json_lenient
from automatic_capture import export_static_assets
from navigation_analysis import analyze_recording
from session_lab import lab as session_lab


NAV_OUTCOME = "changed"


def _latest_step_at(steps, when):
    """Index of the last step whose timestamp is at or before ``when``."""
    chosen = 0
    for step in steps:
        if step.get("timestamp", 0) <= when:
            chosen = step["index"]
    return chosen


def reconstruct_transitions(steps, actions):
    """Rebuild forward-navigation edges from the flat action log.

    Only URL-changing navigations become edges; the click/submit recorded just
    before each navigation supplies the selector. Both the form ``submit`` and
    the button ``click`` are emitted when present, so the replay advances
    whether the page's own submit fires or the button is clicked directly.
    """
    ordered = sorted((a for a in actions if isinstance(a.get("timestamp"), int)),
                     key=lambda a: a["timestamp"])
    transitions = []
    for action in ordered:
        if action.get("type") != "navigate":
            continue
        nav_time = action["timestamp"]
        target_host = urlsplit(action.get("url", "")).hostname
        # The clicks/submits that led to this navigation, newest first.
        preceding = [a for a in ordered
                     if a["timestamp"] <= nav_time
                     and a.get("type") in ("click", "submit")]
        if not preceding:
            continue
        trigger_time = preceding[-1]["timestamp"]
        source = _latest_step_at(steps, trigger_time)
        # The destination is the first later step served on the navigated host.
        destination = None
        for step in steps:
            if step["index"] <= source:
                continue
            if urlsplit(step.get("url", "")).hostname == target_host:
                destination = step["index"]
                break
        if destination is None or destination == source:
            continue
        # Emit the submit edge and the button-click edge for this navigation.
        emitted = False
        for cand in preceding:
            if cand["timestamp"] < trigger_time - 2000:
                continue
            if cand.get("type") == "submit" or (
                    cand.get("type") == "click" and cand.get("tag") == "button"):
                edge = {
                    "kind": cand["type"],
                    "selector": cand.get("selector", ""),
                    "tag": cand.get("tag", ""),
                    "from": source,
                    "to": destination,
                    "outcome": NAV_OUTCOME,
                    "observed": True,
                }
                if edge not in transitions:
                    transitions.append(edge)
                    emitted = True
        if not emitted:
            last = preceding[-1]
            edge = {
                "kind": last.get("type", "click"),
                "selector": last.get("selector", ""),
                "tag": last.get("tag", ""),
                "from": source, "to": destination,
                "outcome": NAV_OUTCOME, "observed": True,
            }
            if edge not in transitions:
                transitions.append(edge)
    return transitions


def convert(old_dir, out_dir, app=None, name="workflow", labels=None):
    old_dir, out_dir = Path(old_dir), Path(out_dir)
    old_bundle = json.loads((old_dir / "bundle.json").read_text(encoding="utf-8"))
    actions = []
    if (old_dir / "actions.json").exists():
        actions = json.loads((old_dir / "actions.json").read_text(encoding="utf-8"))

    start_url = old_bundle.get("startUrl")
    app = app or urlsplit(start_url).hostname.replace(".", "-")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Steps: keep order and URL; point at the (already named) snapshot files.
    steps = []
    for raw in old_bundle.get("steps", []):
        index = raw["index"]
        steps.append({
            "index": index,
            "url": raw.get("url") or start_url,
            "html": f"step-{index:03d}.html",
            "screenshot": f"step-{index:03d}.png",
            "timestamp": raw.get("timestamp", 0),
        })

    transitions = reconstruct_transitions(steps, actions)

    # Copy the reviewed snapshots across.
    for index in range(len(steps)):
        for ext in ("html", "png"):
            src = old_dir / f"step-{index:03d}.{ext}"
            if src.exists():
                shutil.copy2(src, out_dir / f"step-{index:03d}.{ext}")

    # Sanitise the HAR (drop headers/cookies/bodies), then unpack static assets.
    har_entries = 0
    if (old_dir / "trace.har").exists():
        har_entries = sanitize_har(old_dir / "trace.har", out_dir / "trace.har")
    assets = 0
    if (out_dir / "trace.har").exists():
        assets = export_static_assets(out_dir / "trace.har", out_dir)

    # Drop the timestamp helper key from the stored steps.
    stored_steps = [{k: v for k, v in s.items() if k != "timestamp"} for s in steps]
    bundle = {
        "version": 2, "app": app, "id": out_dir.name, "name": name,
        "startUrl": start_url, "steps": stored_steps, "transitions": transitions,
        "livePostAllowed": False, "harFile": "trace.har",
        "harGetEntries": har_entries, "exportedAssets": assets,
        "convertedFromLegacy": True,
    }
    (out_dir / "bundle.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "transitions.json").write_text(
        json.dumps(transitions, indent=2), encoding="utf-8")

    # Session-flow labels: {state_index: [category, ...]}.
    if labels:
        session_lab.save_labels(out_dir, {int(k): v for k, v in labels.items()})

    # Empty event side-cars (the legacy log has no per-event outcomes to carry).
    for sidecar in ("action-events.json", "derived-events.json",
                    "navigation-events.json", "blocked-writes.json"):
        (out_dir / sidecar).write_text("[]", encoding="utf-8")

    try:
        report = analyze_recording(out_dir)
        (out_dir / "navigation-analysis.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:  # pragma: no cover - audit extra only
        print(f"Navigation analysis skipped ({exc!r}).")

    print(f"Converted {len(steps)} steps, {len(transitions)} transitions, "
          f"{assets} assets, {har_entries} HAR entries -> {out_dir}")
    return bundle


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("old_dir")
    parser.add_argument("out_dir")
    parser.add_argument("--app", default=None)
    parser.add_argument("--name", default="workflow")
    parser.add_argument("--labels", default=None,
                        help='JSON object: {"0": ["Email","Password"], ...}')
    args = parser.parse_args(argv)
    labels = json.loads(args.labels) if args.labels else None
    convert(args.old_dir, args.out_dir, app=args.app, name=args.name, labels=labels)


if __name__ == "__main__":
    main()
