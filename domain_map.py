"""One editable document that maps each recording to the domain it is served on.

``recordings/domain-map.json`` lists every captured host. Edit a value to serve
that recording under a different domain -- every path under it (``/login``,
``/card`` ...) then appears under the new domain, so ``aaa.com`` -> ``bbb.com``
turns ``aaa.com/login`` into ``bbb.com/login`` without re-recording. The
left-hand key is the original captured host and stays fixed; a value equal to
its key serves the recording unchanged.

The document is data, never code: the proxy reads hostnames from it and nothing
else, so an edited value can only redirect a recording to another hostname.
"""
import json
import re
from pathlib import Path

# A conservative hostname check: 1-253 chars, dot-separated labels of letters,
# digits and hyphens (so example.com, sub.vercel.app, xn--... all pass). It
# keeps a typo or a pasted URL from being used as a domain.
_HOST_RE = re.compile(
    r"^(?=.{1,253}$)"
    r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)

COMMENT_KEY = "//"
_COMMENT = (
    "Edit a value to serve that recording under a different domain, e.g. "
    "\"aaa.com\": \"bbb.com\" makes aaa.com/login show as bbb.com/login. Keep "
    "each left-hand key (the original captured host) unchanged; a value equal "
    "to its key serves the recording unchanged. Restart the proxy after editing."
)


def _norm(host):
    return (host or "").strip().lower().rstrip(".")


def ensure_domain_map(hosts, path):
    """Create or refresh the map document so it lists every current host.

    Values already in the file (the user's edits) are preserved; any newly
    seen host is added mapped to itself. Returns the merged
    ``{original: served}`` dict actually written.
    """
    path = Path(path)
    existing = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            raw = None
        if isinstance(raw, dict):
            existing = {
                _norm(k): _norm(v)
                for k, v in raw.items()
                if k != COMMENT_KEY and isinstance(v, str)
            }
    merged = {}
    for host in sorted({_norm(h) for h in hosts if _norm(h)}):
        served = existing.get(host)
        merged[host] = served if served else host
    document = {COMMENT_KEY: _COMMENT}
    document.update(merged)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    return merged


def load_domain_map(path):
    """Load ``{original: served}``, skipping the comment, identity and junk.

    An entry is kept only when the served value is a different, well-formed
    hostname, so a recording with no override simply does not appear here.
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        if key == COMMENT_KEY or not isinstance(value, str):
            continue
        original, served = _norm(key), _norm(value)
        if not original or not served or served == original:
            continue
        if not _HOST_RE.match(served):
            continue
        out[original] = served
    return out


def build_reverse(domain_map):
    """Return ``{served: original}``, dropping any served host two recordings
    both claim -- an ambiguous target is routed to neither rather than silently
    to one."""
    counts = {}
    for served in domain_map.values():
        counts[served] = counts.get(served, 0) + 1
    return {
        served: original
        for original, served in domain_map.items()
        if counts[served] == 1
    }
