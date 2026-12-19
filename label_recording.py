"""Label recorded screens with session-flow categories (Email, Password, ...).

Labels are written to session-labels.json next to bundle.json. The recorded
evidence (bundle.json, HTML snapshots, HAR) is not modified. When replayed
through the mock proxy, labelled states are tracked as session steps.

Examples:
  python label_recording.py recordings/app/run-id --list
  python label_recording.py recordings/app/run-id --set 2=1 --set 5=Password
  python label_recording.py recordings/app/run-id          (interactive)
"""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from session_lab import lab


def load_steps(directory):
    bundle = json.loads((directory / "bundle.json").read_text(encoding="utf-8"))
    steps = bundle.get("steps") or []
    if not steps:
        raise ValueError("No recorded states in bundle.json")
    return bundle, steps


def describe(steps, labels):
    lines = []
    for index, step in enumerate(steps):
        url = urlsplit(step.get("url") or "")
        where = (url.hostname or "") + (url.path or "/")
        label = ", ".join(labels.get(index, [])) or "-"
        shot = step.get("screenshot") or ""
        lines.append(f"{index:>4}  {label:<28} {where}  {shot}")
    return "\n".join(lines)


def apply(steps, labels, assignment):
    """Apply "STATE=CAT" or "STATE=CAT1,CAT2" (sets the screen's labels), or
    "STATE=-" (clear). Several categories separate a screen that collects more
    than one thing."""
    state, sep, value = assignment.partition("=")
    if not sep or not state.strip().isdecimal():
        raise ValueError(f"Use STATE=CATEGORY, not {assignment!r}")
    index = int(state)
    if index >= len(steps):
        raise ValueError(f"State {index} does not exist (0-{len(steps) - 1})")
    if value.strip() == "-":
        labels.pop(index, None)
    else:
        categories = lab.normalize_labels([v.strip() for v in value.split(",") if v.strip()])
        if categories:
            labels[index] = categories
        else:
            labels.pop(index, None)


def interactive(directory, steps, labels):
    table = lab.categories()
    print(" | ".join(f"{k} {v}" for k, v in table.items()))
    print("Enter STATE CATEGORY (e.g. 3 1), several with commas (3 1,2), "
          "STATE - to clear, l to list, w to save and quit, x to quit without saving.")
    print(describe(steps, labels))
    while True:
        try:
            command = input("label> ").strip()
        except EOFError:
            command = "x"
        if command == "l":
            print(describe(steps, labels))
        elif command == "w":
            lab.save_labels(directory, labels)
            print(f"Saved {len(labels)} labels to {directory / lab.LABELS_FILE}")
            return
        elif command == "x":
            print("Not saved.")
            return
        else:
            parts = command.split(None, 1)
            try:
                if len(parts) != 2:
                    raise ValueError("Enter STATE CATEGORY")
                apply(steps, labels, parts[0] + "=" + parts[1].replace(" ", ""))
                print(f"State {parts[0]}: {', '.join(labels.get(int(parts[0]), [])) or '-'}")
            except ValueError as error:
                print(error)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("recording", help="Recording folder containing bundle.json")
    parser.add_argument("--list", action="store_true", help="Show states and labels, then exit")
    parser.add_argument("--set", action="append", default=[], metavar="STATE=CATEGORY",
                        help="Set a label (category number or name); STATE=- removes it")
    parser.add_argument("--clear", action="store_true", help="Remove every label first")
    args = parser.parse_args(argv)
    directory = Path(args.recording).expanduser().resolve(strict=True)
    _, steps = load_steps(directory)
    labels = {} if args.clear else lab.load_labels(directory)
    if args.list:
        print(describe(steps, labels))
        return 0
    if args.set or args.clear:
        try:
            for assignment in args.set:
                apply(steps, labels, assignment)
        except ValueError as error:
            parser.error(str(error))
        lab.save_labels(directory, labels)
        print(describe(steps, labels))
        return 0
    interactive(directory, steps, labels)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
