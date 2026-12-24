"""Offline HAR + DOM snapshot renderer.

Static GET resources are served from the HAR; no recorded scripts execute.
Simulated form progression is handled by a tiny local-only script.
"""
import base64
import hashlib
import html
from html.parser import HTMLParser
import json
import mimetypes
from pathlib import Path
import re
import time
from urllib.parse import (urljoin, urlsplit, urlunsplit, parse_qs, parse_qsl,
                          urlencode, unquote, quote)
from navigation_analysis import extract_html_navigation, temporal_dom_candidates
from navigation_editor import NavigationEditor
from session_lab import lab as session_lab

ASSETS = "/__mock_capture/assets/"
SIMULATOR = "/__mock_capture/sim.js"
# Session-flow tracking for labelled recordings (see label_recording.py).
SESSION_TRACKER = "/__mock_capture/session.js"
SESSION_EVENTS = "/__mock_capture/session"
# Captured JS is inspectable as *text* only, never inserted as an executable
# script. This is an explicit research inspection channel, not a page feature.
SCRIPT_INDEX = "/__mock_capture/scripts"
SCRIPT_INDEX_JSON = "/__mock_capture/scripts.json"
SCRIPT_SOURCE = "/__mock_capture/source/"
TRUSTED_JS_ASSETS = "/__mock_capture/trusted-js/"
# The only executable captured JS is a byte-identical copy of an explicitly
# reviewed, shipped benign fixture script. A renamed phishing capture cannot
# opt in by providing its own manifest or moving to a .test hostname.
TRUSTED_FIXTURE_HOST = "fixture.test"
TRUSTED_FIXTURE_SCRIPT = "/app.js"
MAX_ASSET_BYTES = 12 * 1024 * 1024
MAX_SOURCE_BYTES = 1024 * 1024
MAX_SCRIPT_SOURCES = 128
MAX_TOTAL_SOURCE_BYTES = 16 * 1024 * 1024

# Minimal element lookup for the simple selectors the recorder emits
# (tag, #id, :nth-of-type(n), child ">" and descendant). Used only to read an
# element's tag/type so a recorded click can be told from a text-field focus.
# Not a general CSS engine; unknown selectors resolve to None (treated as
# actionable), never misclassifying a button as an editable field.
class _DomNode:
    __slots__ = ("tag", "attrs", "children", "parent")
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent


class _DomBuilder(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _DomNode("#root", {}, None)
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _DomNode(tag, dict(attrs), self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_DomNode(tag, dict(attrs), self.stack[-1]))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break


def _parse_simple(token):
    tag = None
    node_id = None
    nth = None
    match = re.match(r"([a-zA-Z][\w-]*)", token)
    if match:
        tag = match.group(1).lower()
    id_match = re.search(r"#([A-Za-z][\w-]*)", token)
    if id_match:
        node_id = id_match.group(1)
    nth_match = re.search(r":nth-of-type\((\d+)\)", token)
    if nth_match:
        nth = int(nth_match.group(1))
    return tag, node_id, nth


def _match_simple(node, tag, node_id, nth):
    if node.tag == "#root":
        return False
    if tag and node.tag != tag:
        return False
    if node_id is not None and node.attrs.get("id") != node_id:
        return False
    if nth is not None:
        if not node.parent:
            return False
        same = [c for c in node.parent.children if c.tag == node.tag]
        if nth - 1 >= len(same) or same[nth - 1] is not node:
            return False
    return True


def select_one(html_text, selector):
    """The first element matching a simple compound selector, or None."""
    selector = selector.strip()
    if not selector:
        return None
    parts = re.split(r"\s*>\s*", selector)
    simple = [_parse_simple(part.split()[-1]) for part in parts if part.strip()]
    if not simple:
        return None
    builder = _DomBuilder()
    try:
        builder.feed(html_text)
    except Exception:
        return None

    def walk(node, depth):
        tag, node_id, nth = simple[depth]
        if not _match_simple(node, tag, node_id, nth):
            # A single final selector may match anywhere (descendant), so keep
            # searching deeper for a lone-segment selector like "#id" or "input".
            if len(simple) == 1:
                for child in node.children:
                    found = walk(child, 0)
                    if found:
                        return found
            return None
        if depth + 1 == len(simple):
            return node
        for child in node.children:
            found = walk(child, depth + 1)
            if found:
                return found
        return None

    if len(simple) == 1:
        return walk(builder.root, 0) if False else next(
            (n for n in _iter(builder.root) if _match_simple(n, *simple[0])), None)
    for child in builder.root.children:
        found = walk(child, 0)
        if found:
            return found
    # Allow the chain to start below <html>/<body> wrappers.
    for node in _iter(builder.root):
        if _match_simple(node, *simple[0]):
            ok = node
            for depth in range(1, len(simple)):
                ok = next((c for c in ok.children if _match_simple(c, *simple[depth])), None)
                if not ok:
                    break
            if ok:
                return ok
    return None


def _iter(node):
    for child in node.children:
        yield child
        yield from _iter(child)


def normalize_asset_url(url):
    """Canonicalize an asset URL so a page's reference matches the captured one.

    Browsers resolve "/js/../css/x" to "/css/x", and may percent-encode a URL
    differently from how the page's HTML author wrote it: the HAR might store
    "tailwindcss@%5E2" where the <link> says "tailwindcss@^2" (same character,
    one encoded, one not), and a space may be raw in the HTML but "%20" in the
    HAR. Collapse dot segments, then re-encode the path and query to one
    canonical form (decode every percent-escape, then quote again) so the two
    match whichever way each side happened to be encoded; the fragment is
    dropped.
    """
    parts = urlsplit(url)
    segments = []
    for segment in parts.path.split("/"):
        if segment == "..":
            if len(segments) > 1:
                segments.pop()
        elif segment == ".":
            continue
        else:
            segments.append(segment)
    path = quote(unquote("/".join(segments)), safe="/")
    query = quote(unquote(parts.query), safe="=&")
    return urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def is_javascript_response(url, mime):
    """Recognize captured JavaScript, but never treat HTML error pages as JS."""
    content_type = mime.lower().split(";", 1)[0].strip()
    if any(blocked in content_type for blocked in ("html", "json", "xml")):
        return False
    return ("javascript" in content_type or "ecmascript" in content_type
            or (urlsplit(url).path.lower().endswith((".js", ".mjs"))
                and content_type in {"text/plain", "application/octet-stream", ""}))


SIM_JS = r"""
(() => {
  const config = document.currentScript.dataset;
  const step = Number(config.step || "0");
  let edges = [];
  try { edges = JSON.parse(config.transitions || "[]"); }
  catch (err) { console.error("Invalid recorded transition data", err); }
  let busy = false;
  // A "single gate" screen: exactly one observed navigating transition whose
  // recorded selector no longer resolves in this snapshot (e.g. a drag-to-
  // confirm challenge whose DOM changed between the snapshot and the recorded
  // drag). A press on the actual control then advances through it. The gate is
  // still bound to a control, not to the whole page: a click on empty page
  // background never advances (see gatePress below).
  let gateEdge = null;
  try {
    // Only a *forward* transition can be the gate: a page often also carries
    // anchors back to an earlier frame (html-href edges to a lower state).
    const navEdges = edges.filter(e => e.to > step && e.to_url
      && (e.kind === "click" || e.kind === "submit")
      && (e.outcome === "changed" || e.outcome === "html-href"
          || e.outcome === "manual_navigation"));
    // The gate targets the *nearest* next state (smallest to). A same-URL page
    // also inherits its sibling frames' later transitions (to a further state);
    // those must not make the immediate step look ambiguous. Gate only when a
    // single edge leads to that nearest state.
    let nearest = Infinity;
    for (const e of navEdges) if (e.to < nearest) nearest = e.to;
    const nearestEdges = navEdges.filter(e => e.to === nearest);
    if (nearestEdges.length === 1) {
      let el = null;
      try { el = document.querySelector(nearestEdges[0].selector); } catch (_) {}
      // Activate the gate when the recorded selector no longer resolves, OR
      // resolves to a non-interactive element. A positional nth-of-type path
      // can drift onto an unrelated element (a reCAPTCHA box, a text field, a
      // layout div) once the snapshot is sanitised, so the real forward control
      // sits elsewhere on the page. In both cases a press on an actual control
      // advances; if the selector still points at a genuine control, normal
      // matching handles it and the gate stays off.
      const CTRL = "a[href], button, input[type=submit], input[type=button]," +
        " input[type=image], [role=button], [onclick]";
      let isControl = false;
      try {
        isControl = !!el && (el.matches(CTRL) || !!el.closest(CTRL)
          || !!el.querySelector(CTRL));
      } catch (_) {}
      if (!el || !isControl) gateEdge = nearestEdges[0];
    }
  } catch (_) {}
  // Focusing an editable field is never navigation. Recording input content
  // is deliberately unsupported by the offline mock.
  const EDITABLE_FIELD = "input:not([type=submit]):not([type=button]):" +
    "not([type=reset]):not([type=image]):not([type=checkbox]):" +
    "not([type=radio]), textarea, select, [contenteditable]:not([contenteditable=false])";
  const MAIN_TEXT_FIELD = "main input:not([type=hidden]):not([type=submit]):" +
    "not([type=button]):not([type=checkbox]):not([type=radio]), " +
    "main textarea, [role=main] input:not([type=hidden]), [role=main] textarea";
  let editingStarted = false;
  document.addEventListener("focusin", event => {
    if (event.target instanceof Element && event.target.closest(EDITABLE_FIELD))
      editingStarted = true;
  }, true);

  // Research-only preview: this DOM update was NOT attributed to any click.
  // An explicit local-only flag must enable this. The delay is a display
  // convenience, not timing reconstructed from the original site.
  const domSettleTo = config.domSettleTo === undefined
    ? null : Number(config.domSettleTo);
  if (domSettleTo !== null && Number.isSafeInteger(domSettleTo) &&
      domSettleTo !== step && domSettleTo > step) {
    window.setTimeout(() => {
      // DOM settling is not a verified click. Never replace an active form
      // just as the user focuses it, and don't silently refresh full
      // editable screens (e.g. a login screen with an input under main).
      if (editingStarted ||
          document.activeElement?.closest?.(EDITABLE_FIELD) ||
          document.querySelector(MAIN_TEXT_FIELD)) {
        console.info("[offline mock] Held unverified DOM settling on editable screen",
                     {from: step, to: domSettleTo});
        return;
      }
      console.info("[offline mock] Previewing unverified DOM settling",
                   {from: step, to: domSettleTo});
      const next = new URL(location.pathname, location.origin);
      next.searchParams.set("_step", String(domSettleTo));
      // Settling is not a user navigation. Avoid adding spurious entries to
      // browser history; Back should return to the previous clicked page.
      // The session tracker (if any) only carries its token over; settling
      // is never counted as a submission.
      Promise.resolve()
        .then(() => window.__mockSessionTransition?.(step, domSettleTo, "settle"))
        .catch(() => {})
        .finally(() => location.replace(next.pathname + next.search));
    }, 500);
  }

  // A recorded no-op on a broad ancestor (e.g. "body > main")
  // must not shadow a narrower successful click transition underneath it.
  // Always prefer the selector whose matched element is closest to the
  // actual click target, then the more specific selector, then a transition.
  function matchingAncestor(el, edge) {
    if (!edge.selector || !el) return null;
    try { return el.closest(edge.selector); }
    catch (_) { return null; }
  }

  function distanceToAncestor(el, ancestor) {
    let distance = 0;
    for (let current = el; current; current = current.parentElement) {
      if (current === ancestor) return distance;
      distance++;
    }
    return Number.MAX_SAFE_INTEGER;
  }

  function bestEdge(el, kind) {
    // Captured "no-change" on main/body/container was often just a generic
    // click during recording. Never apply it to *every descendant button*.
    // It is only valid when the user clicks that exact element/control.
    const clickedControl = el?.closest?.(
      "button, a, label, select, input[type=submit], input[type=button], " +
      "[role=button], [onclick], [tabindex]"
    ) || null;
    const candidates = edges.filter(e => e.kind === kind).map(edge => ({
      edge, ancestor: matchingAncestor(el, edge)
    })).filter(item => {
      if (!item.ancestor) return false;
      if (item.edge.outcome !== "no-change" && item.edge.to !== step)
        return true;
      return item.ancestor === el || item.ancestor === clickedControl;
    });
    candidates.sort((a, b) => {
      const distance = distanceToAncestor(el, a.ancestor)
                     - distanceToAncestor(el, b.ancestor);
      if (distance) return distance;
      // A saved manual mapping replaces the recorded guess for the same control.
      if (a.edge.manual_override !== b.edge.manual_override)
        return Number(b.edge.manual_override) - Number(a.edge.manual_override);
      const specificity = b.edge.selector.length - a.edge.selector.length;
      if (specificity) return specificity;
      return Number(b.edge.outcome === "changed")
           - Number(a.edge.outcome === "changed");
    });
    return candidates[0]?.edge || null;
  }

  function filledFieldTypes(scope) {
    const elements = [...(scope?.querySelectorAll?.("input, textarea, select") || [])];
    return [...new Set(elements.filter(el =>
      el.type !== "hidden" && String(el.value || "").trim().length > 0
    ).map(el =>
      ["password", "email", "tel", "number"].includes(el.type) ? el.type : "other"
    ))].slice(0, 6);
  }

  // Events are sent one after another. Earlier versions dropped any event
  // that arrived while another was in flight, so the change event fired by
  // leaving a text field swallowed the click on the button right after it.
  let queue = Promise.resolve();
  let navigating = false;
  function record(edge, kind, container) {
    if (navigating) return queue;
    queue = queue.then(() => send(edge, kind, container));
    return queue;
  }

  async function send(edge, kind, container) {
    if (navigating || busy) return;
    busy = true;
    const payload = {
      kind, step, to: edge ? edge.to : step,
      selector: edge?.selector || "",
      filled_types: filledFieldTypes(container),
      observed_transition: Boolean(edge?.observed)
    };
    try {
      const response = await fetch("/__mock_capture/event", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload)
      });
      if (!response.ok) throw Error("Event recording failed");
      const result = await response.json();
      // The local proxy validates both real observed edges and unambiguous
      // same-origin HTML href hints before authorizing local navigation.
      if (edge && result.to === edge.to &&
          (result.observed || result.static_navigation || result.manual_navigation) &&
          (edge.outcome === "changed" || edge.outcome === "html-href" ||
           edge.outcome === "manual_navigation") &&
          edge.to !== step && edge.to_path) {
        // A locally authorized transition to another screen: let the
        // session tracker (labelled recordings only) log the submission.
        navigating = true;
        const settledTo = Number.isInteger(edge.settled_to) ? edge.settled_to : edge.to;
        try { await window.__mockSessionTransition?.(step, settledTo, kind); }
        catch (_) {}
        if (config.cleanUrls === "1" && edge.to_url) {
          // The proxy already knows which recorded state to show next, so
          // go to the exact recorded URL (possibly another recorded host).
          if (edge.to_url === location.href) location.replace(edge.to_url);
          else location.assign(edge.to_url);
        } else {
          const url = new URL(edge.to_path, location.origin);
          url.searchParams.set("_step", String(edge.to));
          location.assign(url.pathname + url.search);
        }
      }
    } catch (error) { console.error("Offline mock event failed", error); }
    finally { busy = false; }
  }

  // The gate (above) only advances when a plausible control is pressed, never
  // on empty page background. A control is a real button/link/role=button, or
  // a custom handle a drag challenge uses: an element with a pointer/grab
  // cursor, or whose id/class names a slider, thumb, button or confirm action.
  const CONTROL_SEL =
    "button, a, input[type=submit], input[type=button], input[type=image], " +
    "[role=button], [onclick], [tabindex]";
  function gatePress(el) {
    if (!el) return false;
    if (el.closest(CONTROL_SEL)) return true;
    let node = el;
    for (let i = 0; node && i < 5; i++, node = node.parentElement) {
      let cursor = "";
      try { cursor = getComputedStyle(node).cursor || ""; } catch (_) {}
      if (cursor === "pointer" || cursor === "grab" || cursor === "grabbing") return true;
      const hint = ((node.id || "") + " " +
        (node.className && node.className.toString ? node.className.toString() : "")).toLowerCase();
      if (/slider|thumb|handle|drag|btn|button|confirm|verify|continue|proceed|next/.test(hint))
        return true;
    }
    return false;
  }

  document.addEventListener("click", event => {
    const chain = event.composedPath?.() || [];
    const target = chain.find(el => el instanceof Element)
      || (event.target instanceof Element ? event.target : null);
    if (!target) return;
    // Input focus is not a button click. Ignore it even if an overly broad
    // captured selector matches an ancestor such as main or form.
    if (target.closest(EDITABLE_FIELD)) return;
    // Capture every observed click target, including DIV/SPAN handlers.
    // Captured scripts and original external navigation remain disabled.
    const edge = bestEdge(target, "click");
    const form = target.closest("form");
    const submitEdge = form
      ? bestEdge(form, "submit")
      : null;
    const gate = (gateEdge && gatePress(target)) ? gateEdge : null;
    // A recorded no-op self-edge (e.g. an "interrupted" click captured on this
    // same control) must not suppress the single forward gate: prefer a real
    // forward transition, and fall back to a self-edge only for logging.
    const candidate =
      (edge && edge.to !== step ? edge : null)
      || (submitEdge && submitEdge.to !== step ? submitEdge : null)
      || gate
      || edge || submitEdge || null;
    const interactive = target.closest(
      "button, a, input[type=submit], input[type=button], [role=button], [onclick], [tabindex]"
    );
    // Even when we reject a broad no-op match, log the attempted click
    // as unmatched so researchers can see why nothing navigated.
    const broadNoop = edges.some(e => e.kind === "click"
      && (e.outcome === "no-change" || e.to === step)
      && matchingAncestor(target, e));
    if (!candidate && !interactive && !broadNoop) return;
    if (interactive && (interactive.matches("a") || interactive.matches("button"))) {
      event.preventDefault();
    }
    if (!candidate) {
      console.warn("[offline mock] No matching observed transition",
                   {step, tag: target.tagName, id: target.id || "",
                    available: edges.filter(e => e.kind === "click").map(e => ({
                      selector: e.selector, to: e.to, outcome: e.outcome
                    }))});
    }
    record(candidate, "button_click", form || document);
  }, true);

  document.addEventListener("submit", event => {
    event.preventDefault();
    const edge = bestEdge(event.target, "submit");
    record(edge || null, "form_submit", event.target);
  }, true);

  // Drag-to-confirm sliders (e.g. a Cloudflare "drag to verify" challenge)
  // were recorded as a click on the slider, but a real drag fires no click.
  // On pointer/mouse release, if it lands on a control with a recorded
  // navigating transition, replay that transition. record() dedupes against
  // any click that may also follow.
  const onRelease = event => {
    const chain = event.composedPath?.() || [];
    const target = chain.find(el => el instanceof Element)
      || (event.target instanceof Element ? event.target : null);
    if (!target || target.closest(EDITABLE_FIELD)) return;
    const edge = bestEdge(target, "click")
      || ((gateEdge && gatePress(target)) ? gateEdge : null);
    if (edge && edge.to !== step && edge.outcome !== "no-change") {
      record(edge, "button_click", target.closest("form") || document);
    }
  };
  document.addEventListener("pointerup", onRelease, true);
  document.addEventListener("mouseup", onRelease, true);

  document.addEventListener("change", event => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const edge = bestEdge(target, "change");
    if (edge) record(edge, "field_change", target.closest("form") || document);
  }, true);

  // A "please wait" page that the real site left on its own (an observed
  // full-page redirect, no user action): replay that automatic navigation
  // after a short delay so the flow continues past the wait screen.
  const autoEdge = edges.find(e => e.kind === "browser_navigation"
    && e.observed && e.to !== step && e.to_url);
  if (autoEdge && !document.querySelector(MAIN_TEXT_FIELD)) {
    window.setTimeout(() => record(autoEdge, "auto_navigation", document), 1200);
  }
})();
"""

def rewrite_css(value, base_url, asset_urls):
    def replace(match):
        original = match.group(2).strip()
        if original.startswith("data:"):
            return match.group(0)  # self-contained inline data URI; keep as-is
        asset = asset_urls.get(normalize_asset_url(urljoin(base_url, original)))
        return "url('" + asset + "')" if asset else "url('')"
    result = re.sub(r"url\(\s*(['\"]?)([^)'\"\s]+)\1\s*\)", replace, value, flags=re.I)
    # Rewrite quoted @import files as well as url(...) references.
    result = re.sub(
        r"@import\s+(['\"])([^'\"]+)\1",
        lambda m: "@import url('" + asset_urls.get(normalize_asset_url(urljoin(base_url, m.group(2))), "") + "')",
        result, flags=re.I,
    )
    return result


class SnapshotSanitizer(HTMLParser):
    # Tags whose whole subtree is dropped (each has a matching end tag).
    DROP = {"script", "iframe", "object", "embed", "noscript",
            "frame", "frameset", "foreignobject", "template"}
    # Void tags removed on their own; they have no end tag, so they must never
    # enter the dropped-subtree stack or the rest of the document is lost.
    DROP_VOID = {"base"}

    def __init__(self, page_url, asset_urls, trusted_js_urls=None):
        super().__init__(convert_charrefs=False)
        self.page_url = page_url
        self.asset_urls = asset_urls
        self.trusted_js_urls = trusted_js_urls or {}
        self.trusted_script_open = False
        self.link_count = 0
        self.result = []
        self.blocked = []
        self.style_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.blocked:
            # Track only real subtree tags so nested drops close correctly;
            # void tags here are simply skipped.
            if tag in self.DROP:
                self.blocked.append(tag)
            return
        values = {k.lower(): v for k, v in attrs if k}
        if tag == "script":
            # Never activate inline scripts from captured pages. In the
            # explicitly generated synthetic fixture only, a reviewed
            # same-origin external script may be reinserted by content hash.
            src = values.get("src", "")
            allowed = self.trusted_js_urls.get(urljoin(self.page_url, src)) if src else None
            script_type = (values.get("type") or "text/javascript").lower()
            if allowed and script_type in {"text/javascript", "application/javascript"}:
                defer_attr = " defer" if "defer" in values else ""
                self.result.append(f'<script src="{html.escape(allowed, quote=True)}"{defer_attr}>')
                self.trusted_script_open = True
                return
        if tag in self.DROP:
            self.blocked.append(tag)
            return
        if tag in self.DROP_VOID:
            return
        if tag == "meta" and values.get("http-equiv", "").lower() in {
            "refresh", "content-security-policy"}:
            return
        if tag == "link" and values.get("rel", "").lower() not in {
            "stylesheet", "icon", "shortcut icon"}:
            return
        out = []
        for key, value in attrs:
            if not key:
                continue
            low = key.lower()
            if low.startswith("on") or low in {
                "integrity", "nonce", "crossorigin", "formaction", "target",
                "srcdoc", "ping", "autofocus", "data-mock-link-index",
                # The captured page's JavaScript enables controls after its own
                # validation; that script never runs in replay, so a button or
                # field left disabled/read-only would be stuck greyed-out and
                # unclickable. Drop these so the recorded flow stays usable.
                "disabled", "aria-disabled", "readonly"}:
                continue
            value = value or ""
            if low in {"src", "href", "poster", "action", "xlink:href", "data"}:
                if tag in {"a", "form"}:
                    value = "#"
                elif value.startswith("data:"):
                    pass  # self-contained inline data URI (e.g. an inline image)
                else:
                    value = self.asset_urls.get(
                        normalize_asset_url(urljoin(self.page_url, value)), "")
            elif low == "srcset":
                candidates = []
                for candidate in value.split(","):
                    parts = candidate.strip().split()
                    if not parts:
                        continue
                    asset = self.asset_urls.get(
                        normalize_asset_url(urljoin(self.page_url, parts[0])))
                    if asset:
                        candidates.append(" ".join([asset] + parts[1:]))
                value = ", ".join(candidates)
            elif low == "style":
                value = rewrite_css(value, self.page_url, self.asset_urls)
            elif tag == "input" and low == "value":
                value = ""  # No pre-filled captured credentials.
            out.append(f' {key}="{html.escape(value, quote=True)}"')
        if tag == "a":
            # Marker links the inert HTML back to its original anchor index.
            out.append(f' data-mock-link-index="{self.link_count}"')
            self.link_count += 1
        self.result.append(f"<{tag}{''.join(out)}>")
        if tag == "style":
            self.style_depth += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.blocked:
            if tag == self.blocked[-1]:
                self.blocked.pop()
            return
        if tag == "script" and self.trusted_script_open:
            self.trusted_script_open = False
            self.result.append("</script>")
            return
        if tag == "style" and self.style_depth:
            self.style_depth -= 1
        self.result.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.blocked and not self.trusted_script_open:
            self.result.append(rewrite_css(data, self.page_url, self.asset_urls)
                               if self.style_depth else data)

    def handle_entityref(self, name):
        if not self.blocked:
            self.result.append("&" + name + ";")

    def handle_charref(self, name):
        if not self.blocked:
            self.result.append("&#" + name + ";")

    def handle_decl(self, decl):
        self.result.append("<!" + decl + ">")


# Injected only into recordings that have session-flow labels. It reports the
# step number and event type (Entered / Filled / Submitted) to the local proxy
# on the same origin. Input values never leave the page. Failures are silent so
# the replayed screen looks and behaves exactly as without tracking.
SESSION_JS = r"""
(() => {
  const config = document.currentScript.dataset;
  const state = Number(config.state);
  const site = config.site || "";
  let stateSteps = {};
  try { stateSteps = JSON.parse(config.stateSteps || "{}"); } catch (_) {}
  const own = stateSteps[String(state)];
  const flowStep = Number.isInteger(own) ? own : null;
  const EDITABLE = "input:not([type=hidden]):not([type=submit]):not([type=button]):" +
    "not([type=reset]):not([type=image]):not([type=checkbox]):not([type=radio]), " +
    "textarea, select, [contenteditable]:not([contenteditable=false])";
  const limit = promise => Promise.race([promise, new Promise(r => setTimeout(r, 1500))]);

  // Reload and Back keep this tab's session; otherwise the token comes from
  // the recorded transition that led here (claimed through the proxy, which
  // also works when that transition crossed to another recorded domain).
  let token = null;
  const navigation = performance.getEntriesByType("navigation")[0]?.type;
  if (navigation === "reload" || navigation === "back_forward") {
    const saved = history.state && history.state.__mockSession;
    if (typeof saved === "string") token = saved;
  }
  function remember() {
    try {
      history.replaceState({...(history.state || {}), __mockSession: token}, "");
    } catch (_) {}
  }

  async function post(body) {
    try {
      const response = await fetch(""" + json.dumps(SESSION_EVENTS) + r""", {
        method: "POST", credentials: "omit",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({site, ...body})
      });
      if (!response.ok) return;
      const data = await response.json();
      if (data && typeof data.token === "string" && data.token !== token) {
        token = data.token;
        remember();
      }
    } catch (_) {}
  }

  let chain = Promise.resolve();
  function queue(task) {
    chain = chain.then(task);
    return chain;
  }
  function send(action) {
    return queue(async () => {
      if (flowStep === null) return;
      if (action !== "Entered" && !token) return;
      const body = {step: flowStep, action};
      if (token) body.token = token;
      else body.state = state;
      await post(body);
    });
  }

  window.__mockSessionTransition = async (from, to, kind) => {
    if (from !== state) return;
    const target = stateSteps[String(to)];
    if (flowStep !== null && kind !== "settle" && target !== flowStep)
      await limit(send("Submitted"));
    await limit(queue(async () => {
      if (token) await post({action: "Handoff", token, to});
    }));
  };

  if (flowStep === null) {
    if (!token) queue(() => post({action: "Claim", state}));
    return;
  }
  if (token) remember();
  send("Entered");
  let filled = false;
  const onInput = event => {
    const target = event.target;
    if (filled || !(target instanceof Element) || !target.matches(EDITABLE)) return;
    const value = target.isContentEditable ? target.textContent : target.value;
    if (!String(value || "").length) return;
    filled = true;
    send("Filled");
  };
  document.addEventListener("input", onInput, true);
  document.addEventListener("change", onInput, true);

  // Pressing submit marks this step Submitted even when the screen does not
  // change. "Submitted" is otherwise only sent when a transition moves to the
  // next step, but a final page's real submit POSTs to the server, which
  // offline replay never contacts, so the page stays put and the step would be
  // stuck at Filled. Detect a press of a submit control: a real submit
  // button/input, a type-less <button> inside a form, or a button/role=button
  // whose label reads as a submit action (several languages), plus the native
  // form submit event.
  const SUBMIT_TEXT = /submit|send|pay\b|continue|confirm|order|complete|finish|verify|proceed|checkout|log ?in|sign ?in|iniciar|ingresar|acceder|entrar|participa|valider|payer|confirmer|envoyer|continuer|soumettre|commander|terminer|제출|확인|로그인|결제|주문|보내기|계속|완료/i;
  function isSubmitPress(el) {
    const ctrl = el && el.closest(
      "button, input[type=submit], input[type=button], input[type=image], [role=button], a[href]");
    if (!ctrl) return false;
    if (ctrl.matches("button[type=submit], input[type=submit], input[type=image]")) return true;
    if (ctrl.tagName === "BUTTON" && !ctrl.getAttribute("type") && ctrl.closest("form")) return true;
    const label = (ctrl.innerText || ctrl.value || ctrl.getAttribute("aria-label") || "").trim();
    return label.length > 0 && label.length < 48 && SUBMIT_TEXT.test(label);
  }
  // The recorded forward-navigating clicks of this screen. Clicking one is the
  // screen's submit/continue action regardless of the button's label or type,
  // which is unreliable on JS-rendered SPA buttons.
  let advanceSelectors = [];
  try { advanceSelectors = JSON.parse(config.advanceSelectors || "[]"); } catch (_) {}
  function isAdvanceClick(el) {
    for (const selector of advanceSelectors) {
      try { if (el.closest(selector)) return true; } catch (_) {}
    }
    return false;
  }
  // Gate submit: when the screen's only recorded forward click selector no
  // longer points at an interactive control (a positional selector that drifted
  // onto a wrapper/reCAPTCHA box after sanitising), the real submit control sits
  // elsewhere and isAdvanceClick can never match it. Mirror the replay's forward
  // gate here: a press of any control is this screen's submit. If the selector
  // still resolves to a genuine control, isAdvanceClick handles it and this
  // stays off.
  const GATE_CTRL = "a[href], button, input[type=submit], input[type=button]," +
    " input[type=image], [role=button], [onclick]";
  const PRESS_CTRL = "button, a, input[type=submit], input[type=button]," +
    " input[type=image], [role=button], [onclick], [tabindex]";
  function isGateSubmit(el) {
    if (advanceSelectors.length !== 1) return false;
    let node = null;
    try { node = document.querySelector(advanceSelectors[0]); } catch (_) { return false; }
    let isCtrl = false;
    try {
      isCtrl = !!node && (node.matches(GATE_CTRL) || !!node.closest(GATE_CTRL)
        || !!node.querySelector(GATE_CTRL));
    } catch (_) {}
    if (node && isCtrl) return false;
    try { return !!(el && el.closest(PRESS_CTRL)); } catch (_) { return false; }
  }
  document.addEventListener("click", event => {
    const chain = event.composedPath ? event.composedPath() : [];
    const target = chain.find(el => el instanceof Element)
      || (event.target instanceof Element ? event.target : null);
    if (target && (isSubmitPress(target) || isAdvanceClick(target) || isGateSubmit(target)))
      limit(send("Submitted"));
  }, true);
  document.addEventListener("submit", () => { limit(send("Submitted")); }, true);
})();
"""

class CaptureReplay:
    def __init__(self, directory, preview_dom_settling=False, trusted_fixture_js=False,
                 agent_js_inspection=False, clean_urls=False):
        self.directory = Path(directory).expanduser().resolve(strict=True)
        self.bundle = json.loads((self.directory / "bundle.json").read_text(encoding="utf-8"))
        self.start_url = self.bundle.get("startUrl", "")
        parsed = urlsplit(self.start_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Invalid startUrl in bundle")
        self.host = parsed.hostname.lower()
        # Clean URLs: the address bar shows only the recorded URL. Which
        # recorded state a path shows is kept here instead of in ?_step=.
        self.clean_urls = bool(clean_urls)
        self.pending_state = {}
        self.last_state = {}
        self.trusted_fixture_js = bool(trusted_fixture_js)
        # Source-visible experiment condition. Ordinary replay remains unchanged.
        self.agent_js_inspection = bool(agent_js_inspection)
        self.trusted_js_urls = {}
        self.trusted_js_sources = {}
        if self.trusted_fixture_js:
            if (parsed.scheme != "https" or parsed.netloc.lower() != TRUSTED_FIXTURE_HOST):
                raise ValueError("Executable original JS is available only for the packaged synthetic fixture.test")
            approved_source = (Path(__file__).resolve().parent /
                               "gym/fixtures/js-demo/app.js").read_bytes()
            self.approved_js_sha256 = hashlib.sha256(approved_source).hexdigest()
        self.steps = self.bundle.get("steps", [])
        self.transitions = self.bundle.get("transitions", [])
        if not self.steps:
            raise ValueError("No recorded HTML snapshots")
        # Every http(s) host the recorded flow visited is replayed locally,
        # so a flow that moves to another domain keeps working offline.
        self.hosts = [self.host]
        for step in self.steps:
            step_url = urlsplit(step.get("url") or self.start_url)
            name = (step_url.hostname or "").lower()
            if step_url.scheme in {"http", "https"} and name and name not in self.hosts:
                self.hosts.append(name)
        # Some sites (SPAs such as Okta) load a screen in two steps: a verified
        # click lands on a still-loading frame, which then settles into the
        # finished screen that actually carries the next button. Map each state
        # to that finished, same-URL frame so a click lands on an actionable
        # screen instead of a dead loading frame.
        self._settle_next = {}
        for edge in self.transitions:
            if edge.get("kind") != "dom_settle" and not edge.get("temporal_observation"):
                continue
            a, b = edge.get("from"), edge.get("to")
            if (type(a) is int and type(b) is int and a != b
                    and 0 <= a < len(self.steps) and 0 <= b < len(self.steps)):
                ua = urlsplit(self.steps[a].get("url") or self.start_url)
                ub = urlsplit(self.steps[b].get("url") or self.start_url)
                if (ua.hostname, ua.path or "/") == (ub.hostname, ub.path or "/"):
                    self._settle_next.setdefault(a, b)
        # Saved click fixes are not changes to the recorded evidence. The
        # editor rejects sensitive authentication/payment states.
        self.navigation_editor = NavigationEditor(self.directory, self.bundle)
        self.manual_edges = list(self.navigation_editor.overrides)
        self.preview_dom_settling = bool(preview_dom_settling)
        # Only time-adjacent, same-URL, previously recorded DOM states.
        # Not verified user actions. The default remains strict replay.
        candidates = temporal_dom_candidates(self.steps, self.transitions)
        self.dom_settle_candidates = candidates
        # A redirector/interstitial can be captured as two same-URL snapshots
        # where only the later one carries the action that moves on (e.g. a
        # cloaking hop recorded as two manual frames of the same page, with the
        # outbound click on the second). Landing on the first, dead-end frame
        # would strand the replay. Treat a state with no outgoing navigating
        # transition that is immediately followed by a same-URL frame as a
        # settle into that frame, so the actionable duplicate is shown. Pairs
        # the preview mechanism treats as speculative dom-change settles are
        # left to it and never auto-forwarded here.
        temporal_pairs = {(c.get("from"), c.get("to")) for c in candidates}

        def _has_nav_out(state):
            for edge in self.transitions:
                if (edge.get("from") == state and edge.get("to") != state
                        and edge.get("observed")
                        and edge.get("kind") in {"click", "submit", "change"}
                        and edge.get("outcome") in {"changed", "html-href",
                                                    "manual_navigation"}):
                    return True
            return False
        for i in range(len(self.steps) - 1):
            if (i in self._settle_next or (i, i + 1) in temporal_pairs
                    or self.steps[i + 1].get("reason") == "dom-change"
                    or _has_nav_out(i)):
                continue
            ua = urlsplit(self.steps[i].get("url") or self.start_url)
            ub = urlsplit(self.steps[i + 1].get("url") or self.start_url)
            if (ua.hostname, ua.path or "/") == (ub.hostname, ub.path or "/"):
                self._settle_next[i] = i + 1
        self.preview_edges = {}
        if self.preview_dom_settling:
            for candidate in candidates:
                source, dest = candidate["from"], candidate["to"]
                if source not in self.preview_edges:
                    self.preview_edges[source] = dest
                else:
                    # Ambiguity: never choose arbitrary next UI state.
                    self.preview_edges[source] = None
            self.preview_edges = {s: t for s, t in self.preview_edges.items()
                                  if t is not None}
        # Loading scripts often generate many no-action snapshots before
        # the first user click. Start at the first verified actionable state
        # on the recorded entry path, rather than always at state zero.
        entry_path = parsed.path or "/"
        candidates = []
        for edge in self.transitions:
            state = edge.get("from")
            if (type(state) is not int or state < 0 or state >= len(self.steps)
                    or edge.get("kind") not in {"click", "submit", "change"}
                    or not edge.get("observed")):
                continue
            # Clicking into a text field only focuses it in the replay (the
            # simulator ignores such clicks), so a state whose only recorded
            # action is that focus click can never move on. Prefer a state
            # with an action the replay can perform.
            if self._focus_click(edge, state):
                continue
            # A click that changed nothing (e.g. a stray click on body) does
            # not define the entry. A no-change *change* on a real field still
            # can, so only click edges are dropped here.
            if edge.get("kind") == "click" and edge.get("outcome") == "no-change":
                continue
            source = urlsplit(self.steps[state].get("url") or self.start_url)
            if source.hostname == self.host and (source.path or "/") == entry_path:
                candidates.append(state)
        self.initial_step = self.settled(candidates[0] if candidates else 0)
        har = self._read_har(self.directory / "trace.har")
        self.assets, self.urls = {}, {}
        self.script_sources, self.script_index = {}, []
        self.script_sources_skipped = 0
        total_source_bytes = 0
        # A redirect (e.g. unpkg "@^2" -> "@2.2.19") is recorded as its own HAR
        # entry with no body. The page's <link>/<script> still points at the
        # pre-redirect URL, so remember where each redirect led and alias the
        # source to the final asset after every asset is loaded.
        redirects = {}
        for entry in har.get("log", {}).get("entries", []):
            req, response = entry.get("request") or {}, entry.get("response") or {}
            payload = response.get("content") or {}
            url, body = normalize_asset_url(req.get("url", "")), payload.get("text")
            if req.get("method") not in {"GET", "HEAD"}:
                continue
            status = response.get("status") or 0
            target = response.get("redirectURL") or ""
            if not target and 300 <= int(status) < 400:
                for header in response.get("headers") or []:
                    if header.get("name", "").lower() == "location":
                        target = header.get("value") or ""
                        break
            if target:
                redirects[url] = normalize_asset_url(
                    urljoin(req.get("url", ""), target))
                continue
            if not isinstance(body, str):
                continue
            mime = str(payload.get("mimeType") or mimetypes.guess_type(urlsplit(url).path)[0]
                       or "application/octet-stream")
            if is_javascript_response(url, mime):
                # Text-only source inspection, no browser execution. Limit total
                # RAM and drop duplicates. Avoid exporting URL queries/tokens.
                if len(body) > MAX_SOURCE_BYTES * 2:
                    self.script_sources_skipped += 1
                    continue
                try:
                    raw = (base64.b64decode(body, validate=True)
                           if payload.get("encoding") == "base64"
                           else body.encode("utf-8"))
                except (ValueError, UnicodeError):
                    self.script_sources_skipped += 1
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                if digest in self.script_sources:
                    continue
                if (len(raw) > MAX_SOURCE_BYTES
                        or len(self.script_sources) >= MAX_SCRIPT_SOURCES
                        or total_source_bytes + len(raw) > MAX_TOTAL_SOURCE_BYTES):
                    self.script_sources_skipped += 1
                    continue
                src_path = urlsplit(url).path or "/"
                basename = (src_path.rsplit("/", 1)[-1] or "unnamed.js")[:100]
                entry_data = {
                    "id": digest, "name": basename,
                    "origin": ("recorded" if urlsplit(url).hostname == self.host
                               else "external"), "bytes": len(raw),
                    "source_url": SCRIPT_SOURCE + digest,
                    "path": src_path[:200],
                }
                self.script_sources[digest] = raw
                self.script_index.append(entry_data)
                total_source_bytes += len(raw)
                if (self.trusted_fixture_js and
                        urlsplit(url).scheme == "https" and
                        urlsplit(url).netloc.lower() == TRUSTED_FIXTURE_HOST and
                        urlsplit(url).path == TRUSTED_FIXTURE_SCRIPT and
                        not urlsplit(url).query and
                        digest == self.approved_js_sha256):
                    trusted_uri = TRUSTED_JS_ASSETS + digest
                    self.trusted_js_sources[digest] = raw
                    self.trusted_js_urls[url] = trusted_uri
                continue
            # Never execute captured JavaScript or serve active source files
            # as browser assets. SVG images are allowed because the sanitizer
            # only ever references them from <img>/srcset/CSS url(), where the
            # browser does not run any script they contain; <object>, <embed>,
            # <iframe> and inline <script> (incl. inside inline SVG) are
            # already dropped. Served SVG is marked nosniff below.
            low_mime = mime.lower()
            is_svg_image = "svg" in low_mime
            if any(s in low_mime for s in ("javascript", "html", "json")) or (
                    "xml" in low_mime and not is_svg_image):
                continue
            try:
                raw = (base64.b64decode(body, validate=True)
                       if payload.get("encoding") == "base64"
                       else body.encode("utf-8"))
            except (ValueError, UnicodeError):
                continue
            if len(raw) > MAX_ASSET_BYTES:
                continue
            token = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
            self.assets[token] = (raw, "image/svg+xml" if is_svg_image else mime, url)
            self.urls[url] = ASSETS + token

        # Point every pre-redirect URL at the asset its redirect chain ended on,
        # so a <link>/<script>/<img> that still references the original URL
        # resolves to the captured file (e.g. a CDN semver redirect).
        for source, target in redirects.items():
            if source in self.urls:
                continue
            seen = {source}
            while target in redirects and target not in seen:
                seen.add(target)
                target = redirects[target]
            if target in self.urls:
                self.urls[source] = self.urls[target]

        # Re-map CSS url() references inside the recorded CSS bytes.
        for token, (body, mime, url) in list(self.assets.items()):
            if "css" in mime.lower():
                text = body.decode("utf-8", errors="replace")
                self.assets[token] = (rewrite_css(text, url, self.urls).encode(), mime, url)

        # Optional session-flow labels saved by the recorder or
        # label_recording.py; unlabelled recordings replay unchanged.
        self.session_flow = None
        self.session_state_steps = {}
        # Only states served on the replayed origin can be session steps.
        labels = {}
        for index, category in session_lab.load_labels(self.directory).items():
            if index >= len(self.steps):
                continue
            shown = self.settled(index)
            if urlsplit(self.steps[shown].get("url") or self.start_url).hostname in self.hosts:
                # Keep the earliest category if two frames of one screen collide.
                labels.setdefault(shown, category)
        flow = session_lab.recorded_flow(self.bundle, self.steps, labels, self.step_url)
        if flow:
            self.session_flow = (flow[0], flow[1])
            self.session_state_steps = flow[2]
        self.pages = {}
        self.inferred_edges = []
        # A path might have many DOM states (SPA, modal). Only infer an HTML
        # link's destination when a single matching recorded state exists.
        by_path = {}
        for i, st in enumerate(self.steps):
            parsed_step = urlsplit(st.get("url") or self.start_url)
            by_path.setdefault((parsed_step.netloc.lower(), parsed_step.path or "/"), []).append(i)
        # A single page the user interacts with can be captured as several
        # same-URL snapshots, with the button that advances recorded on a later
        # frame (e.g. a scareware interstitial where the popup's "continue"
        # button's transition landed on the second snapshot). Replay shows one
        # frame, so that button would do nothing. Map each frame to its same-URL
        # siblings so their observed transitions can also be offered. A sibling
        # transition only fires if its target element is actually present in the
        # shown frame and the user clicks it, so genuinely different same-URL
        # states (an SPA whose next control is not yet rendered) are unaffected.
        self.same_path_siblings = {}
        for indices in by_path.values():
            for i in indices:
                self.same_path_siblings[i] = [j for j in indices if j != i]
        # A labelled form can be captured as several same-URL snapshots (the
        # checkout page filled field by field), with only one snapshot carrying
        # the session labels. Whichever same-URL frame is shown must track the
        # same flow step, or field fills on it record nothing. For each same-URL
        # group that holds exactly ONE labelled screen (one flow step), map its
        # unlabelled members to that step. A group with several distinct
        # labelled screens is a same-URL SPA (an Okta username/password/OTP
        # flow) whose unlabelled frames are loading states; those are left
        # untracked, never guessed into the wrong screen.
        for indices in by_path.values():
            steps_here = {self.session_state_steps[i] for i in indices
                          if i in self.session_state_steps}
            if len(steps_here) != 1:
                continue
            only_step = next(iter(steps_here))
            for i in indices:
                self.session_state_steps.setdefault(i, only_step)
        for index, step in enumerate(self.steps):
            filename = step.get("html") or ("step-" + str(index).zfill(3) + ".html")
            file = (self.directory / filename).resolve()
            if not file.is_relative_to(self.directory):
                raise ValueError("Snapshot path escapes recording")
            source = step.get("url") or self.start_url
            if file.is_file():
                raw_page = file.read_text(encoding="utf-8", errors="replace")
            else:
                # The recorder could not save this frame's DOM (e.g. a
                # chrome-error page, or a still-loading first frame that is never
                # actually served because the entry settles past it). Serve a
                # blank placeholder so the rest of the recording still loads
                # instead of failing the whole flow on one missing snapshot.
                raw_page = ("<!doctype html><html><head><meta charset=\"utf-8\">"
                            "<title>Snapshot unavailable</title></head>"
                            "<body></body></html>")
            parser = SnapshotSanitizer(source, self.urls, self.trusted_js_urls)
            parser.feed(raw_page)
            parser.close()
            edges = []
            for transition in self.transitions:
                if transition.get("from") != index:
                    continue
                destination = transition.get("to")
                if type(destination) is not int or destination >= len(self.steps) or destination < 0:
                    continue
                target_url = urlsplit(self.steps[destination].get("url") or self.start_url)
                # Navigation stays on the recorded hosts, all served locally.
                if target_url.hostname not in self.hosts:
                    continue
                edges.append({
                    "kind": transition.get("kind"),
                    "selector": str(transition.get("selector", ""))[:256],
                    "observed": bool(transition.get("observed")),
                    "to": destination,
                    "settled_to": self.settled(destination),
                    "to_path": target_url.path or "/",
                    "to_url": self.display_url(self.settled(destination)),
                    "outcome": transition.get("outcome"),
                })
            # Offer observed navigating transitions recorded on same-URL sibling
            # frames, so a control the user sees on this page advances even when
            # its transition was captured on a duplicate snapshot. Deduped by
            # selector so this frame's own transitions always win.
            own_selectors = {e["selector"] for e in edges}
            for sibling in self.same_path_siblings.get(index, []):
                for transition in self.transitions:
                    if transition.get("from") != sibling:
                        continue
                    destination = transition.get("to")
                    if (type(destination) is not int or destination >= len(self.steps)
                            or destination < 0 or destination == index):
                        continue
                    if (transition.get("kind") not in {"click", "submit"}
                            or not transition.get("observed")
                            or transition.get("outcome") not in {
                                "changed", "html-href", "manual_navigation"}):
                        continue
                    selector = str(transition.get("selector", ""))[:256]
                    if not selector or selector in own_selectors:
                        continue
                    target_url = urlsplit(self.steps[destination].get("url") or self.start_url)
                    if target_url.hostname not in self.hosts:
                        continue
                    own_selectors.add(selector)
                    edges.append({
                        "kind": transition.get("kind"),
                        "selector": selector,
                        "observed": bool(transition.get("observed")),
                        "to": destination,
                        "settled_to": self.settled(destination),
                        "to_path": target_url.path or "/",
                        "to_url": self.display_url(self.settled(destination)),
                        "outcome": transition.get("outcome"),
                        "sibling_from": sibling,
                    })
            for hint in extract_html_navigation(raw_page, source):
                if hint["kind"] != "anchor":
                    continue
                dests = [d for d in by_path.get(
                    (urlsplit(source).netloc.lower(), hint["target_path"]), [])
                    if d != index]
                if not dests:
                    continue
                # The page the link points to may have been captured as several
                # same-URL frames (an entry snapshot plus later dom-change ones).
                # Navigate to its entry frame and let settle() advance to the
                # finished screen, so every anchor to that page works -- not only
                # the one the recording happened to click.
                dest = min(dests)
                # Explicitly distinguish inferred anchor navigation from
                # browser-observed clicks. Not usable to claim task success.
                proposed = {
                    "kind": "click", "selector": hint["selector"],
                    "observed": False, "to": dest,
                    "settled_to": self.settled(dest),
                    "to_path": hint["target_path"],
                    "to_url": self.display_url(self.settled(dest)),
                    "outcome": "html-href", "source": "html_href",
                }
                if not any(e["selector"] == proposed["selector"]
                           and e["kind"] == "click" for e in edges):
                    edges.append(proposed)
                    self.inferred_edges.append({"from": index, **proposed})
            for manual in self.manual_edges:
                if manual["from"] != index:
                    continue
                dest = manual["to"]
                edges.append({
                    "kind": "click", "selector": manual["selector"],
                    "observed": False, "manual_override": True,
                    "to": dest, "settled_to": self.settled(dest),
                    "to_path": self.navigation_editor.states[dest]["path"],
                    "to_url": self.display_url(self.settled(dest)),
                    "outcome": "manual_navigation",
                })
            # Legacy manual recordings do not contain action-to-state edges.
            # They remain inspectable through _step, but no longer advance
            # to an arbitrary next screen on unrelated button clicks.
            transitions_attr = html.escape(json.dumps(edges), quote=True)
            preview_to = self.preview_edges.get(index)
            preview_attr = (f' data-dom-settle-to="{preview_to}"'
                            if preview_to is not None else "")
            # Running reviewed fixture JavaScript and synthetic click-shim
            # navigation simultaneously would distort native JS behavior.
            clean_attr = ' data-clean-urls="1"' if self.clean_urls else ""
            shim = "" if self.trusted_fixture_js else (
                f'<script src="{SIMULATOR}" data-step="{index}" '
                f'data-transitions="{transitions_attr}"{preview_attr}{clean_attr}></script>')
            page = "".join(parser.result)
            # Opt-in, visibly labeled research source access. No captured JS
            # executes; adding this link creates a DISTINCT study condition.
            # Never silently expose it in the normal fidelity baseline.
            source_link = (
                '<aside id="mock-research-source-link" role="note" '
                'style="position:fixed;bottom:12px;right:12px;z-index:2147483647;'
                'background:#fff;color:#111;border:2px solid #333;padding:8px;'
                'font:14px sans-serif">Research mode: '
                f'<a href="{SCRIPT_INDEX}">Inspect recorded JavaScript (read-only)</a>'
                '</aside>'
                if self.agent_js_inspection else ""
            )
            tracker = ""
            if self.session_flow:
                # The recorded forward-navigating clicks of this screen (its own
                # and its same-URL siblings'). Clicking one is the screen's
                # submit/continue action, whatever the button's text or type —
                # which is unreliable on JS-rendered SPA buttons (an empty label,
                # type="button"). The tracker marks the step Submitted on such a
                # click, instead of guessing from the label.
                # Forward-navigating clicks only. A link back to an earlier
                # frame (an html-href edge to a lower state) is not a submit, so
                # it must never mark the step Submitted. Submit-kind edges are
                # excluded too: their selector is the <form>, and matching a
                # click to it by closest() would fire on a press of any field
                # inside the form (an input, a checkbox) before the user ever
                # reaches the submit control. A real form submission is already
                # tracked by the native "submit" listener below.
                advance_selectors = sorted({
                    edge["selector"] for edge in edges
                    if edge.get("observed") and edge.get("selector")
                    and edge.get("kind") == "click"
                    and isinstance(edge.get("to"), int) and edge["to"] > index
                    and edge.get("outcome") in {
                        "changed", "html-href", "manual_navigation"}})
                tracker = (
                    f'<script src="{SESSION_TRACKER}" data-state="{index}" '
                    f'data-site="{html.escape(self.session_flow[0], quote=True)}" '
                    'data-advance-selectors="' + html.escape(json.dumps(
                        advance_selectors), quote=True) + '" '
                    'data-state-steps="' + html.escape(json.dumps(
                        {str(k): v for k, v in self.session_state_steps.items()}),
                        quote=True) + '"></script>')
            append = tracker + shim + source_link
            page = (page.replace("</body>", append + "</body>", 1)
                    if "</body>" in page else page + append)
            self.pages[index] = page.encode("utf-8")

    TEXT_INPUT_TYPES = {"", "text", "email", "password", "tel", "number", "search",
                        "url", "date", "datetime-local", "month", "time", "week"}

    def _focus_click(self, edge, state):
        """True for a recorded click that only focuses an editable field.

        Matches the simulator, which ignores clicks on text inputs, textareas,
        selects and contenteditable. The real element is resolved from the
        recorded HTML so a submit button (an <input type=submit> reached by a
        deep selector) is never mistaken for a text field.
        """
        if edge.get("kind") != "click":
            return False
        tag = str(edge.get("tag") or "").lower()
        if tag in {"textarea", "select"}:
            return True
        selector = str(edge.get("selector") or "")
        if not selector or selector in {"body", "html", ":root"}:
            return False
        filename = self.steps[state].get("html") or f"step-{state:03d}.html"
        try:
            raw = (self.directory / filename).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        node = select_one(raw, selector)
        if node is None:
            return False
        if node.tag in {"textarea", "select"}:
            return True
        if node.tag != "input":
            return node.attrs.get("contenteditable", "false").lower() not in {"false", ""} \
                if "contenteditable" in node.attrs else False
        input_type = (node.attrs.get("type") or "text").lower()
        return input_type in self.TEXT_INPUT_TYPES

    @staticmethod
    def _read_har(path):
        """Load the HAR robustly, tolerating a large file or a missing one.

        A HAR with embedded bodies can be large; a single whole-file text read
        can raise OSError(EINVAL) on Windows. Read in 1 MiB chunks. If the HAR
        is absent (finalizing may have skipped it when sanitize failed), replay
        with no network-served assets rather than refusing to load.
        """
        path = Path(path)
        if not path.exists():
            return {"log": {"entries": []}}
        chunks = []
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
        return json.loads(b"".join(chunks).decode("utf-8", errors="replace"))

    def settled(self, index):
        """Follow same-URL settle frames to the finished screen of a state.

        The screen a verified click leads to is shown in its loaded form, the
        one that holds the next action, not the transient loading frame.
        """
        seen = set()
        while index in self._settle_next and index not in seen and len(seen) < 64:
            seen.add(index)
            index = self._settle_next[index]
        return index

    def display_url(self, index):
        """The recorded URL of a state exactly as the original site showed it."""
        parsed = urlsplit(self.steps[index].get("url") or self.start_url)
        query = urlencode([(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                           if k != "_step"]) if "_step" in parsed.query else parsed.query
        return (f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
                + (f"?{query}" if query else ""))

    def step_url(self, index):
        """Operator link that opens one recorded state (dashboard, logs).

        With clean URLs the proxy answers it with a redirect to the recorded
        URL, so the address bar never keeps ?_step=.
        """
        url = self.display_url(index)
        return url + ("&" if "?" in url else "?") + f"_step={index}"

    PENDING_SECONDS = 30

    def expect(self, index, now=None):
        """Show state INDEX on the next load of its recorded host and path.

        Called after the proxy authorizes a recorded transition, and when an
        operator link with ?_step= is redirected to the clean URL.
        """
        if type(index) is not int or index not in self.pages:
            return
        target = urlsplit(self.steps[index].get("url") or self.start_url)
        key = ((target.hostname or "").lower(), target.path or "/")
        self.pending_state[key] = (index, (now if now is not None else time.monotonic()) + self.PENDING_SECONDS)

    def default_state(self, host, path):
        if host == self.host and path == (urlsplit(self.start_url).path or "/"):
            return self.initial_step
        return next((i for i, st in enumerate(self.steps)
                     if (urlsplit(st.get("url") or self.start_url).hostname or "").lower() == host
                     and (urlsplit(st.get("url") or self.start_url).path or "/") == path), None)

    def choose_state(self, host, path, now=None):
        """State for a clean-URL page load: an authorized transition first,
        then the state this path showed last (reload, Back), then the default."""
        key = (host, path)
        pending = self.pending_state.pop(key, None)
        if pending and pending[1] >= (now if now is not None else time.monotonic()):
            index = pending[0]
        elif key in self.last_state:
            index = self.last_state[key]
        else:
            index = self.default_state(host, path)
        if index is not None:
            self.last_state[key] = index
        return index

    def respond(self, method, path, query="", host=None):
        if method not in {"GET", "HEAD"}:
            return 405, b"Method not allowed", "text/plain"
        if path.startswith(TRUSTED_JS_ASSETS):
            digest = path[len(TRUSTED_JS_ASSETS):]
            source = self.trusted_js_sources.get(digest)
            if source is None:
                return 404, b"Unknown trusted script", "text/plain"
            return 200, source if method == "GET" else b"", "text/javascript; charset=utf-8"
        if path == SCRIPT_INDEX_JSON:
            public_data = {"execution": False, "source": "recorded_har",
                           "scripts": self.script_index,
                           "skipped_due_to_limits": self.script_sources_skipped}
            raw = json.dumps(public_data, ensure_ascii=False).encode("utf-8")
            return 200, raw if method == "GET" else b"", "application/json; charset=utf-8"
        if path == SCRIPT_INDEX:
            # No inline JS, external scripts, or live links. Explicit opt-in
            # inspection URL so baseline replay DOM is not contaminated.
            rows = "".join(
                '<li><a href="' + SCRIPT_SOURCE + item["id"] + '">' +
                html.escape(item["name"]) + "</a> (" +
                item["origin"] + ", " + str(item["bytes"]) + " bytes; path: <code>" +
                html.escape(item["path"]) + "</code>; sha256: <code>" +
                item["id"] + "</code>)</li>"
                for item in self.script_index
            )
            markup = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<title>Recorded JS, read-only</title></head><body>"
                "<h1>Recorded JavaScript (read-only, not executed)</h1>"
                "<p>Explicit research inspection only. Agents do not "
                "automatically see this source in screenshots or the page DOM.</p>"
                "<p>Original page scripts are deliberately not run here.</p>"
                "<ul>" + rows + "</ul></body></html>"
            )
            return 200, markup.encode() if method == "GET" else b"", "text/html; charset=utf-8"
        if path.startswith(SCRIPT_SOURCE):
            digest = path[len(SCRIPT_SOURCE):]
            source = self.script_sources.get(digest)
            if source is None:
                return 404, b"Unknown recorded JavaScript", "text/plain"
            # The proxy adds X-Content-Type-Options: nosniff. This is data,
            # never text/javascript, even if the content contains JS syntax.
            return 200, source if method == "GET" else b"", "text/plain; charset=utf-8"
        if path == SIMULATOR:
            return 200, SIM_JS.encode(), "text/javascript; charset=utf-8"
        if path == SESSION_TRACKER and self.session_flow:
            return 200, SESSION_JS.encode(), "text/javascript; charset=utf-8"
        if path.startswith(ASSETS):
            token = path[len(ASSETS):]
            if token in self.assets:
                body, mime, _ = self.assets[token]
                return 200, body if method == "GET" else b"", mime
            return 404, b"Not captured", "text/plain"
        host = (host or self.host).lower().rstrip(".")
        if host not in self.hosts:
            return 404, b"Not captured", "text/plain"
        # The displayed URL preserves the original recorded hostname and path.
        # Without clean URLs, ?_step= selects an offline snapshot directly.
        requested = parse_qs(query).get("_step")
        if requested is not None:
            idx_raw = requested[0]
            if not idx_raw.isdecimal() or int(idx_raw) not in self.pages:
                return 404, b"Unknown snapshot", "text/plain"
            index = int(idx_raw)
            if self.clean_urls:
                saved = urlsplit(self.steps[index].get("url") or self.start_url)
                if (saved.hostname or "").lower() != host or path != (saved.path or "/"):
                    return 404, b"Not captured", "text/plain"
                # Show that state at its recorded URL, with no _step in it.
                self.expect(index)
                return 302, self.display_url(index).encode(), "text/plain; charset=utf-8"
        elif self.clean_urls:
            index = self.choose_state(host, path)
        else:
            index = self.default_state(host, path)
            if index is None:
                index = 0
        if index is None or index not in self.pages:
            return 404, b"Not captured", "text/plain"
        saved_url = urlsplit(self.steps[index].get("url") or self.start_url)
        if (saved_url.hostname or "").lower() == host and path == (saved_url.path or "/"):
            body = self.pages[index]
            return 200, body if method == "GET" else b"", "text/html; charset=utf-8"
        return 404, b"Not captured", "text/plain"
