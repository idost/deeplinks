#!/usr/bin/env python3
"""DeepLinks live driver (v7): navigate ONE deep link, capture evidence.

Backends:
  cdp        : RAW Chrome DevTools Protocol, stdlib only. HTTP
               /json/version + /json/new?url creates one tab in YOUR
               already-running Chrome (started with
               --remote-debugging-port=9222, signed in by you), a minimal
               RFC 6455 WebSocket client talks to that tab's
               webSocketDebuggerUrl, Runtime.evaluate captures
               location.href/title/document.documentElement.outerHTML,
               The created tab is ACTIVATED (/json/activate/<id> +
               Page.bringToFront + Emulation.setFocusEmulationEnabled):
               a background tab is throttled by Chrome and X never
               renders (live Mac v5: body_text_length=1 after 25s while
               the same page rendered manually in the foreground).
               The created tab is left open for live.py to decide:
               close ONLY after done-with-evidence; keep it open on
               login/CAPTCHA handoff and no-evidence request_mapping
               so the user can sign in / inspect that exact page.
               v7 (app): polling stops only on the route's read
               target (capture.route_evidence_ready) or a login/
               CAPTCHA/2FA/rate-limit handoff, never on generic
               meaningful text; capture adds priority cell rows
               (cellInnerDiv/UserCell/article/listitem) and targeted
               keyword snippets, and frames are checked while the
               read target is missing (Gmail filters every poll).
               v6 (app): poll/capture also read DOM textContent
               (script/style/hidden excluded), structured [role=row]/tr
               row text, and search-range aria-labels, merged into the
               captured text. Live Gmail search showed "1-25 of many"
               with body innerText only 198 chars (another run 5) while
               html was 4.8 MB: innerText alone missed the evidence.
               Gmail search/filters also get a longer evidence wait
               (up to 60s, route-aware; other routes keep 25s).
               v4: capture merges innerText from ALL frames, not just
               the main document. Page.getFrameTree lists frames;
               Page.createIsolatedWorld + Runtime.evaluate(contextId)
               reads each child frame (Gmail settings/filters render
               in a child frame: main body was 62 chars live while the
               filters list was visible). Frame text is merged into
               the evidence text; diagnostics carry counts/lengths
               only, never frame URLs.
               No Playwright: Playwright's connect_over_cdp sends
               Browser.setDownloadBehavior, which Chrome 159 rejects with
               "Browser context management is not supported".
  playwright : Playwright Python, launches Chromium/Chrome (own profile dir).
               pip install playwright  (see requirements-live.txt)
  chrome     : stdlib subprocess `google-chrome --headless --dump-dom`.
               No pip install. Final URL after redirects is not reported by
               dump-dom, so URL verification is weaker (marked in result).
  fixture    : offline saved-HTML backend for tests. No network at all.

Safety contract for every backend:
  - navigate only to the exact registry URL given by the executor
  - never click, type, submit, pay, send, delete, or turn anything off,
    except form filling in live.py: only user-provided values into
    detected fields, submit only after explicit approval naming the
    action and destination (forms.py validates; driver just executes)
  - capture final URL + title + DOM text, then STOP; evidence/handoff
    decisions happen in live.py, approval gates stay in deeplinks.py
"""
import base64
import hashlib
import http.client
import json
import os
import shutil
import socket
import struct
import subprocess
import time
import re
import urllib.parse

from capture import polling_should_stop, route_evidence_ready, route_id_for_url


class DriverUnavailable(RuntimeError):
    """Backend dependency/browser missing; message says exactly how to fix."""

    tab_left_open = False
    tab_id = None


def _check_png(data, source):
    if not data or not bytes(data).startswith(b"\x89PNG\r\n\x1a\n"):
        raise DriverUnavailable(f"screenshot from {source} is not PNG")
    return bytes(data)


class FixtureDriver:
    """Offline driver: maps URL -> (final_url, html). For tests/fixtures.

    pages: {requested_url: html} or {requested_url: (final_url, html)}.
    A different final_url simulates a redirect (e.g. silent home redirect
    or bounce to a login wall).
    screenshots: {url: png_bytes_or_path} for v14 vision tests; falls
    back to fixtures/vision_screenshot.png.b64 when fixture_dir is set.
    """

    name = "fixture"

    def __init__(self, pages=None, fixture_dir=None, screenshots=None):
        self.pages = dict(pages or {})
        self.fixture_dir = fixture_dir
        self.screenshots = dict(screenshots or {})
        self.visited = []
        self.open_tabs = []
        self.closed_tabs = []
        self._tab_seq = 0

    def _tab(self, url):
        self._tab_seq += 1
        tab_id = f"fixture-tab-{self._tab_seq}"
        self.open_tabs.append(tab_id)
        return {"has_tab": True, "tab_id": tab_id,
                "tab_left_open": True,
                "_tab_handle": {"target_id": tab_id, "url": url}}

    def screenshot(self, captured):
        """Fixture PNG for v14 vision confirmation (offline)."""
        for url in ((captured or {}).get("requested_url"),
                    (captured or {}).get("final_url")):
            shot = self.screenshots.get(url)
            if shot is None:
                continue
            if isinstance(shot, (bytes, bytearray)):
                return _check_png(shot, "fixture")
            with open(shot, "rb") as f:
                return _check_png(f.read(), "fixture")
        if self.fixture_dir:
            path = os.path.join(self.fixture_dir, "vision_screenshot.png")
            if os.path.exists(path):
                with open(path, "rb") as f:
                    return _check_png(f.read(), "fixture")
            # Public repo stores the fixture as base64 text (snapshot
            # pushes are UTF-8 only); decode it back to PNG bytes.
            b64_path = path + ".b64"
            if os.path.exists(b64_path):
                import base64
                with open(b64_path, "rb") as f:
                    return _check_png(base64.b64decode(f.read()), "fixture")
        raise DriverUnavailable(
            "fixture driver has no screenshot for this page; add "
            "screenshots= or fixtures/vision_screenshot.png")

    def finish_tab(self, captured, keep_open):
        """Simulate live tab decision: keep for handoff/no-evidence."""
        tab_id = (captured or {}).get("tab_id")
        if keep_open:
            return True
        if tab_id in self.open_tabs:
            self.open_tabs.remove(tab_id)
            self.closed_tabs.append(tab_id)
        return False

    def fill_form(self, captured, assignments, submit=False):
        """Offline fill: readback = planned values for fields present."""
        from forms import detect_form_fields
        fields = detect_form_fields((captured or {}).get("html", ""))
        selectors = {f["selector"] for f in fields if f["selector"]}
        readback, filled, missing = {}, [], []
        for a in assignments or []:
            if a["selector"] in selectors:
                readback[a["selector"]] = a["value"]
                filled.append(a["label"])
            else:
                missing.append(a["label"])
        confirmation, submitted = "", False
        if submit:
            m = re.search(r"data-submit-confirmation=[\"']([^\"']+)",
                          (captured or {}).get("html", ""))
            confirmation = m.group(1) if m else "submitted (fixture)"
            submitted = True
        return {"readback": readback, "filled": filled, "missing": missing,
                "submitted": submitted, "confirmation": confirmation,
                "final_url": (captured or {}).get("final_url", ""),
                "title": (captured or {}).get("title", "")}

    def navigate(self, url, timeout_s=30, evidence_wait_s=None):
        self.visited.append(url)
        if url in self.pages:
            entry = self.pages[url]
            if isinstance(entry, tuple):
                final_url, html = entry
            else:
                final_url, html = url, entry
            text = _text_of_html(html)
            rows, arias, snippets = _structured_of_html(html)
            text = merge_capture_texts(text, "", rows, arias, snippets)
            return {"requested_url": url, "final_url": final_url,
                    "title": _title_of(html), "html": html, "text": text,
                    "rows": rows, "snippets": snippets,
                    "diagnostics": capture_diagnostics(
                        final_url, _title_of(html), text, html,
                        {**_frame_diag_of_html(html),
                         **_row_diag(rows, arias, text, snippets)}),
                    "driver": self.name, **self._tab(url)}
        if self.fixture_dir:
            # route-id style fixture lookup is handled by caller via pages;
            # here: last path segment + .html
            guess = os.path.join(self.fixture_dir,
                                 url.rstrip("/").rsplit("/", 1)[-1] + ".html")
            if os.path.exists(guess):
                html = open(guess).read()
                text = _text_of_html(html)
                rows, arias, snippets = _structured_of_html(html)
                text = merge_capture_texts(text, "", rows, arias, snippets)
                return {"requested_url": url, "final_url": url,
                        "title": _title_of(html), "html": html, "text": text,
                        "rows": rows, "snippets": snippets,
                        "diagnostics": capture_diagnostics(
                            url, _title_of(html), text, html,
                            {**_frame_diag_of_html(html),
                             **_row_diag(rows, arias, text, snippets)}),
                        "driver": self.name, **self._tab(url)}
        raise DriverUnavailable(
            f"fixture driver has no saved page for {url}; "
            "add it to pages= or use a live backend")


def _title_of(html):
    import re
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return " ".join(m.group(1).split()) if m else ""

_TAG_RE = re.compile(r"<[^>]+>")
_MEANINGFUL_PATTERNS = [
    re.compile(r"@[A-Za-z0-9_]{1,30}\b"),                    # handles
    re.compile(r"[\d,]+\s+(?:Followers|Following|followers|following)\b"),
    re.compile(r"available to set up|subscriptions?\b.*\b(?:active|manage|turn off)\b", re.I|re.S),
    re.compile(r"\b(?:sign in|log in|login|create account)\b", re.I),
    re.compile(r"captcha|verify (?:you are|you're) human|security check|"
               r"verification code|two[- ]factor|authentication code", re.I),
    re.compile(r"rate limit|too many requests|temporarily blocked", re.I),
    re.compile(r"\b404\b|page not found|doesn'?t exist", re.I),
    re.compile(r"\b(?:entities|entity validation|api keys?|credits?|"
               r"monetization)\b", re.I),
    # Gmail filters settings (renders in a child frame, v4).
    re.compile(r"following filters are applied|Matches:.{0,200}Do this:",
               re.I | re.S),
    # Dynamic search results (app v5).
    # Gmail shows "1-25 of many" (en dash) when the total is not
    # counted; that range alone is real search evidence (app v6).
    re.compile(r"no messages? (?:matched|found)|"
               r"\d+\s*[–—-]\s*\d+\s+of\s+(?:many\b|[\d,]+)|"
               r"\b[\d,]+\s+(?:conversations?|results?)\b|"
               r"no results for|we couldn'?t find any repositories", re.I),
]
# Owner handle alone in X chrome is not follower evidence.
_OWNER_ONLY_RE = re.compile(r"@AKhodadad\b", re.I)


_SRCDOC_RE = re.compile(
    r"<iframe\b[^>]*\bsrcdoc\s*=\s*(?:\"([^\"]*)\"|'([^']*)')",
    re.I | re.S)


def _srcdoc_texts(html):
    """Visible text inside iframe srcdoc documents (fixture frames)."""
    import html as _html
    out = []
    for m in _SRCDOC_RE.finditer(html or ""):
        inner = _html.unescape(m.group(1) if m.group(1) is not None
                               else (m.group(2) or ""))
        text = _text_of_html(inner)
        if text:
            out.append(text)
    return out


def _frame_diag_of_html(html):
    frames = len(re.findall(r"<iframe\b", html or "", re.I))
    texts = _srcdoc_texts(html)
    return {"frame_count": frames + 1, "child_frame_count": frames,
            "frames_with_text": len(texts),
            "frame_text_length": sum(len(t) for t in texts)}


def _text_of_html(html):
    text = re.sub(r"(?is)<(script|style|noscript|svg)\b.*?</\1>", " ", html or "")
    text = _TAG_RE.sub(" ", text)
    import html as _html
    main = " ".join(_html.unescape(text).split())
    # v4: merge child-frame (srcdoc) text; Gmail filters live there.
    return merge_frame_texts(main, _srcdoc_texts(html))


def merge_frame_texts(main_text, frame_texts):
    """Main text + each frame text not already contained in it."""
    merged = (main_text or "").strip()
    for frame_text in frame_texts or []:
        frame_text = (frame_text or "").strip()
        if frame_text and frame_text not in merged:
            merged = (merged + "\n" + frame_text).strip()
    return merged


# --- app v6: DOM textContent + structured rows + Gmail wait ---------------

GMAIL_EVIDENCE_WAIT_S = 60.0
_SEARCH_RANGE_RE = re.compile(
    r"\d+\s*[\u2013\u2014-]\s*\d+\s+of\s+(?:many\b|[\d,]+)", re.I)


def evidence_wait_for(url, evidence_wait_s=25.0, timeout_s=30):
    """Route-aware evidence wait, capped by the caller's timeout.

    Gmail search/filters render slowly (live v5: 25s poll, innerText
    198 chars, results visible on screen after), so they get up to 60s.
    Every other route keeps the caller's/default wait unchanged.
    """
    base = evidence_wait_s if evidence_wait_s else timeout_s
    parsed = urllib.parse.urlparse(url or "")
    frag = parsed.fragment or ""
    if parsed.hostname == "mail.google.com" and (
            frag.startswith("search/") or frag.startswith("settings/filters")
            or "/#search/" in (url or "") or "/#settings/filters" in (url or "")):
        base = max(base, GMAIL_EVIDENCE_WAIT_S)
    return min(timeout_s, base) if timeout_s else base


def _clean_rows(rows, cap=60):
    out, seen = [], set()
    for row in rows or []:
        row = " ".join(str(row or "").split())[:300]
        if len(row) >= 8 and row not in seen:
            seen.add(row)
            out.append(row)
            if len(out) >= cap:
                break
    return out


def merge_capture_texts(inner_text, dom_text, rows=None, aria_labels=None,
                        snippets=None):
    """innerText + DOM textContent + rows/snippets + range aria-labels.

    Evidence present in the DOM but not in innerText (Gmail rows) is
    still found. v7 snippets are targeted keyword ancestors (Matches:/
    Do this:, UEI/status, subscriptions state, notification verbs)
    captured even when the capped DOM text run truncates before them.
    Parts already contained in the merged text are not repeated; row
    lines stay one per line for the extractor.
    """
    merged = (inner_text or "").strip()
    dom = " ".join((dom_text or "").split())[:60000]
    if dom and dom not in merged:
        merged = (merged + "\n" + dom).strip()
    for label in aria_labels or []:
        label = " ".join(str(label or "").split())[:300]
        if label and label not in merged:
            merged = (merged + "\n" + label).strip()
    for row in _clean_rows(list(rows or []) + list(snippets or []),
                           cap=100):
        if row not in merged:
            merged = (merged + "\n" + row).strip()
    return merged


def _row_diag(rows, aria_labels, text="", snippets=None):
    rows = _clean_rows(rows)
    return {"row_count": len(rows),
            "row_text_length": sum(len(r) for r in rows),
            "aria_label_count": len(aria_labels or []),
            "snippet_count": len(_clean_rows(snippets, cap=40)),
            "text_content_length": len(text or "")}


# Targeted evidence keywords for snippet capture (v7), shared wording
# with the live JS below.
_SNIPPET_KEYWORD_RE = re.compile(
    r"Matches:|Do this:|following filters are applied|"
    r"available to set up|set up subscriptions?|pending id assignment|"
    r"entity under review|unique entity id|\bUEI\b|"
    r"liked your|followed you|mentioned you|replied to you", re.I)


class _StructuredParser:
    """Offline row/cell/snippet text + aria-labels from saved HTML.

    Mirrors the live JS extraction so fixture tests exercise the same
    evidence path (rows/aria/snippets that innerText would miss).
    v7 rows include X cells (data-testid cellInnerDiv/UserCell),
    article/listitem, and targeted keyword snippets, priority-ordered
    so nav list items cannot crowd out notification/entity cells.
    """

    def __init__(self):
        from html.parser import HTMLParser

        outer = self
        self.rows = []       # (priority, sequence, text)
        self.arias = []
        self.snippets = []
        self._seq = 0

        def _priority(tag, attrs):
            if attrs.get("data-testid") in ("cellInnerDiv", "UserCell"):
                return 0
            if tag == "tr" or attrs.get("role") == "row":
                return 1
            if tag == "article" or attrs.get("role") == "article":
                return 2
            if attrs.get("role") == "listitem" or tag == "li":
                return 3
            return None

        class _P(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.stack = []
                self.skip = 0

            def _close(self, el):
                text = " ".join(" ".join(el["text"]).split())
                if el["priority"] is not None:
                    row = text
                    if el["aria"] and el["aria"] not in row:
                        row = (row + " " + el["aria"]).strip()
                    if row:
                        outer._seq += 1
                        outer.rows.append((el["priority"], outer._seq, row))
                if text and 10 <= len(text) <= 400 and \
                        _SNIPPET_KEYWORD_RE.search(text):
                    outer.snippets.append(text)

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag in ("script", "style", "noscript", "svg", "template"):
                    self.skip += 1
                aria = " ".join((attrs.get("aria-label") or "").split())
                if aria and _SEARCH_RANGE_RE.search(aria) \
                        and aria not in outer.arias:
                    outer.arias.append(aria[:300])
                if tag == "iframe" and attrs.get("srcdoc"):
                    sub_rows, sub_arias, sub_snippets = \
                        _structured_of_html(attrs["srcdoc"])
                    for row in sub_rows:
                        outer._seq += 1
                        outer.rows.append((1, outer._seq, row))
                    outer.snippets.extend(sub_snippets)
                    for a in sub_arias:
                        if a not in outer.arias:
                            outer.arias.append(a)
                self.stack.append({
                    "tag": tag, "aria": aria, "text": [],
                    "priority": _priority(tag, attrs)})

            def handle_endtag(self, tag):
                if tag in ("script", "style", "noscript", "svg", "template") \
                        and self.skip:
                    self.skip -= 1
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i]["tag"] == tag:
                        self._close(self.stack.pop(i))
                        break

            def handle_data(self, data):
                if self.skip:
                    return
                text = data.strip()
                if text:
                    for el in self.stack:
                        el["text"].append(text)
                    # Keyword lines are snippets even when their only
                    # ancestor is a long container (Gmail srcdoc body).
                    for line in data.splitlines():
                        line = " ".join(line.split())
                        if 10 <= len(line) <= 400 and \
                                _SNIPPET_KEYWORD_RE.search(line):
                            outer.snippets.append(line)

        self._parser = _P()

    def feed(self, html):
        self._parser.feed(html or "")
        self._parser.close()
        for el in self._parser.stack:  # unclosed rows still count
            self._parser._close(el)
        rows = [text for _prio, _seq, text in sorted(self.rows)]
        # Keep only the smallest snippet around each keyword hit:
        # drop any snippet that contains another snippet.
        snippets = []
        for cand in sorted(set(self.snippets), key=len):
            if not any(cand != kept and kept in cand for kept in snippets):
                snippets.append(cand)
        return (_clean_rows(rows), self.arias[:20],
                _clean_rows(snippets, cap=40))


def _structured_of_html(html):
    """(rows, search-range aria-labels, keyword snippets), capped."""
    if not html or "<" not in html:
        return [], [], []
    try:
        return _StructuredParser().feed(html)
    except Exception:
        return [], [], []


# Live DOM extraction shared by raw CDP and Playwright (app v6/v7).
# innerText + textContent (script/style/noscript/svg/template and
# hidden/aria-hidden subtrees excluded) + priority row/cell text
# (X cellInnerDiv/UserCell, [role=row]/tr, article, listitem/li;
# innerText or textContent, plus aria-label) + standalone search-range
# aria-labels + v7 targeted keyword snippets (smallest ancestor around
# Matches:/Do this:, UEI/status, subscriptions state, notification
# verbs) so evidence past the capped DOM-text run is still captured.
# All capped; counts/lengths in diagnostics.
_DOM_EXTRACT_JS = (
    "(function(cap){try{"
    "var norm=function(s){return (s||'').replace(/\\s+/g,' ').trim();};"
    "var inner=document.body?(document.body.innerText||''):'';"
    "var parts=[],len=0;"
    "if(document.body&&document.createTreeWalker){"
    "var w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT,"
    "{acceptNode:function(n){var p=n.parentElement;"
    "if(!p)return NodeFilter.FILTER_REJECT;"
    "var t=p.tagName;"
    "if(t==='SCRIPT'||t==='STYLE'||t==='NOSCRIPT'||t==='SVG'||"
    "t==='TEMPLATE')return NodeFilter.FILTER_REJECT;"
    "if(p.closest&&p.closest('[hidden],[aria-hidden=\"true\"]'))"
    "return NodeFilter.FILTER_REJECT;"
    "return NodeFilter.FILTER_ACCEPT;}});"
    "var n;while((n=w.nextNode())&&len<cap){var v=norm(n.nodeValue);"
    "if(v){parts.push(v);len+=v.length+1;}}}"
    "var domText=parts.join(' ').slice(0,cap);"
    "var rows=[],seen={};"
    "var addRow=function(e){var txt=norm(e.innerText||e.textContent||'');"
    "var aria=norm(e.getAttribute?e.getAttribute('aria-label')||'':'');"
    "var row=txt;if(aria&&row.indexOf(aria)<0)row=norm(row+' '+aria);"
    "if(row.length>=8&&!seen[row]){seen[row]=1;"
    "rows.push(row.slice(0,400));}};"
    "var groups=['[data-testid=\"cellInnerDiv\"],[data-testid=\"UserCell\"]',"
    "'[role=\"row\"],tr','article,[role=\"article\"]',"
    "'[role=\"listitem\"],li'];"
    "for(var g=0;g<groups.length&&rows.length<60;g++){"
    "var els=document.querySelectorAll(groups[g]);"
    "for(var i=0;i<els.length&&rows.length<60;i++)addRow(els[i]);}"
    "var snippets=[],sseen={};"
    "if(document.body&&document.createTreeWalker){"
    "var kw=/Matches:|Do this:|following filters are applied|"
    "available to set up|set up subscriptions?|pending id assignment|"
    "entity under review|unique entity id|\\bUEI\\b|liked your|"
    "followed you|mentioned you|replied to you/i;"
    "var w2=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT,"
    "{acceptNode:function(n){var p=n.parentElement;"
    "if(!p)return NodeFilter.FILTER_REJECT;"
    "var t=p.tagName;"
    "if(t==='SCRIPT'||t==='STYLE'||t==='NOSCRIPT'||t==='SVG'||"
    "t==='TEMPLATE')return NodeFilter.FILTER_REJECT;"
    "if(p.closest&&p.closest('[hidden],[aria-hidden=\"true\"]'))"
    "return NodeFilter.FILTER_REJECT;"
    "return kw.test(n.nodeValue||'')?NodeFilter.FILTER_ACCEPT:"
    "NodeFilter.FILTER_REJECT;}});"
    "var n2;while((n2=w2.nextNode())&&snippets.length<40){"
    "var best=n2.parentElement,cur=best;"
    "for(var d=0;d<5&&cur&&cur.parentElement;d++){"
    "var cand=cur.parentElement;"
    "var ctext=norm(cand.innerText||cand.textContent||'');"
    "if(ctext.length>400)break;best=cand;cur=cand;}"
    "var snip=best?norm(best.innerText||best.textContent||''):'';"
    "if(snip.length>400){var km=kw.exec(snip);"
    "var at=km?Math.max(0,km.index-120):0;"
    "snip=snip.slice(at,at+400);}"
    "if(snip.length>=10&&!sseen[snip]){sseen[snip]=1;"
    "snippets.push(snip);}}}"
    "var arias=[],aseen={};"
    "var aels=document.querySelectorAll('[aria-label]');"
    "for(var j=0;j<aels.length&&arias.length<20;j++){"
    "var a=norm(aels[j].getAttribute('aria-label')||'');"
    "if(a&&/\\d+\\s*[\u2013\u2014-]\\s*\\d+\\s+of\\s+(?:many|[\\d,]+)/i.test(a)"
    "&&!aseen[a]){aseen[a]=1;arias.push(a.slice(0,300));}}"
    "return {innerText:inner.slice(0,60000),domText:domText,rows:rows,"
    "snippets:snippets,ariaLabels:arias,"
    "textContentLength:domText.length,"
    "rowCount:rows.length,rowTextLength:rows.join(' ').length,"
    "snippetCount:snippets.length,"
    "ariaLabelCount:arias.length};"
    "}catch(e){return {innerText:document.body?"
    "(document.body.innerText||'').slice(0,60000):'',domText:'',rows:[],"
    "snippets:[],ariaLabels:[],textContentLength:0,rowCount:0,"
    "rowTextLength:0,snippetCount:0,ariaLabelCount:0};}})"
)



# --- app v6: safe form fill (executed only via live.py approval flow) -----
_FORM_FILL_JS = (
    "(function(payload){try{var out={readback:{},filled:[],missing:[],"
    "submitted:false,confirmation:''};"
    "var setVal=function(e,v){var proto=e.tagName==='TEXTAREA'?"
    "window.HTMLTextAreaElement.prototype:e.tagName==='SELECT'?"
    "window.HTMLSelectElement.prototype:window.HTMLInputElement.prototype;"
    "var d=Object.getOwnPropertyDescriptor(proto,'value');"
    "if(d&&d.set)d.set.call(e,v);else e.value=v;};"
    "payload.assignments.forEach(function(a){"
    "var e=document.querySelector(a.selector);"
    "if(!e){out.missing.push(a.label);return;}"
    "if(a.type==='checkbox'||a.type==='radio'){"
    "e.checked=/^(true|yes|1|on)$/i.test(a.value);}"
    "else{setVal(e,a.value);}"
    "e.dispatchEvent(new Event('input',{bubbles:true}));"
    "e.dispatchEvent(new Event('change',{bubbles:true}));"
    "out.readback[a.selector]=(a.type==='checkbox'||a.type==='radio')?"
    "String(e.checked):String(e.value);out.filled.push(a.label);});"
    "if(payload.submit){var btn=document.querySelector("
    "'button[type=submit],input[type=submit]');"
    "if(btn){btn.click();out.submitted=true;}"
    "else{var f=document.querySelector('form');"
    "if(f){if(f.requestSubmit)f.requestSubmit();else f.submit();"
    "out.submitted=true;}}"
    "out.confirmation=(document.body?document.body.innerText:'')"
    ".replace(/\\s+/g,' ').trim().slice(0,500);}"
    "out.finalUrl=location.href;out.title=document.title;"
    "return JSON.stringify(out);"
    "}catch(e){return JSON.stringify({error:String(e),readback:{},"
    "filled:[],missing:[],submitted:false});}})")


def flatten_frame_tree(node):
    """Page.getFrameTree node -> [frame dict, ...], main frame first."""
    out = []
    if not isinstance(node, dict):
        return out
    frame = node.get("frame")
    if isinstance(frame, dict) and frame.get("id"):
        out.append(frame)
    for child in node.get("childFrames") or []:
        out.extend(flatten_frame_tree(child))
    return out


def meaningful_evidence(text):
    """True when body text carries generic evidence/handoff signals.

    Diagnostics + unknown-route fallback only since v7: for a known
    registry route, polling stops on capture.route_evidence_ready
    (the route's read target) or a handoff, NOT on generic meaningful
    text. Live batch proved generic text stops too early
    (x_notifications body 6010 at 3.6s, no notification extracted).
    The owner handle alone does not count.
    """
    body = text or ""
    if not body.strip():
        return False
    probe = _OWNER_ONLY_RE.sub(" ", body)
    return any(pat.search(probe) for pat in _MEANINGFUL_PATTERNS)


def capture_diagnostics(final_url, title, text, html, extra=None):
    """Lengths/flags only; never page content beyond evidence itself."""
    diag = {
        "body_text_length": len(text or ""),
        "html_length": len(html or ""),
        "title": title or "",
        "final_url": final_url or "",
        "meaningful_evidence_found": meaningful_evidence(text),
        "route_evidence_found": route_evidence_ready(final_url, text),
    }
    if extra:
        diag.update(extra)
    return diag


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _host_header(host, port, default_port):
    shown = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return shown if port == default_port else f"{shown}:{port}"


class _WebSocketClient:
    """Minimal RFC 6455 client (stdlib socket only).

    Enough for DevTools: masked text frames out, text/binary frames in
    (with fragmentation), ping -> pong, close. No extensions, no TLS
    (DevTools endpoints are local ws://).
    """

    def __init__(self, ws_url, timeout_s=30):
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme not in ("ws", "wss"):
            raise DriverUnavailable(f"unsupported DevTools WebSocket URL: {ws_url}")
        if parsed.scheme == "wss":
            raise DriverUnavailable(
                "wss:// DevTools endpoints are not supported by the raw "
                "driver; use the local http://[::1]:9222 endpoint")
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self.timeout_s = timeout_s
        self._buf = b""
        try:
            self.sock = socket.create_connection(
                (self.host, self.port), timeout=timeout_s)
        except OSError as e:
            raise DriverUnavailable(
                f"cannot connect to DevTools WebSocket {ws_url}: {e}")
        self.sock.settimeout(timeout_s)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {_host_header(self.host, self.port, 80)}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n")
        try:
            self.sock.sendall(request.encode())
            headers = self._read_until(b"\r\n\r\n")
        except (OSError, DriverUnavailable) as e:
            self.close()
            if isinstance(e, DriverUnavailable):
                raise
            raise DriverUnavailable(
                f"DevTools WebSocket handshake failed for {ws_url}: {e}")
        status_line = headers.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 101" not in status_line:
            self.close()
            raise DriverUnavailable(
                f"DevTools WebSocket handshake rejected ({status_line}) "
                f"for {ws_url}")
        expected = base64.b64encode(hashlib.sha1(
            (key + _WS_GUID).encode()).digest()).decode()
        accept = ""
        for line in headers.decode("latin-1", "replace").split("\r\n")[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                accept = line.split(":", 1)[1].strip()
        if accept and accept != expected:
            self.close()
            raise DriverUnavailable(
                "DevTools WebSocket handshake returned a bad "
                "Sec-WebSocket-Accept value")

    def _read_until(self, marker):
        while marker not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise DriverUnavailable(
                    "DevTools WebSocket closed during handshake")
            self._buf += chunk
            if len(self._buf) > 65536:
                raise DriverUnavailable(
                    "DevTools WebSocket handshake headers too large")
        head, self._buf = self._buf.split(marker, 1)
        return head

    def _read_exact(self, count):
        while len(self._buf) < count:
            chunk = self.sock.recv(max(4096, count - len(self._buf)))
            if not chunk:
                raise DriverUnavailable("DevTools WebSocket closed")
            self._buf += chunk
        data, self._buf = self._buf[:count], self._buf[count:]
        return data

    def _send_frame(self, opcode, payload):
        if isinstance(payload, str):
            payload = payload.encode()
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
        elif length < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def send_text(self, text):
        self._send_frame(0x1, text)

    def recv_text(self):
        """Return one complete text message, answering pings on the way."""
        fragments = []
        while True:
            first, second = self._read_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(length) if length else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:      # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:      # pong: ignore
                continue
            if opcode == 0x8:      # close
                raise DriverUnavailable("DevTools WebSocket closed by Chrome")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", "replace")
                continue
            raise DriverUnavailable(
                f"unexpected DevTools WebSocket opcode {opcode}")

    def close(self):
        try:
            if getattr(self, "sock", None) is not None:
                try:
                    self._send_frame(0x8, b"")
                except OSError:
                    pass
                self.sock.close()
        finally:
            self.sock = None


class RawCDPDriver:
    """Raw DevTools driver for the user's own Chrome. Stdlib only.

    Creates exactly one tab at the exact registry URL via
    PUT /json/new?url=..., captures href/title/outerHTML via
    Runtime.evaluate, and leaves that tab open for live.py's decision:
    finish_tab(keep_open=False) closes only that created tab via
    /json/close/<id> after done-with-evidence; handoff/no-evidence
    keeps it open for the user to sign in / inspect. Never sends
    Browser.setDownloadBehavior or any
    other browser-context management command (Chrome 159 rejects those
    on a user profile). Supports IPv6 endpoints: http://[::1]:9222; Mac profile uses 9223.
    """

    name = "cdp"

    # Poll carries body innerText (capped) so Python can tell a rendered
    # page (handles/count/login/CAPTCHA) from an app shell (title "X").
    # Poll carries merged innerText + DOM textContent + row text
    # (capped) so Python can tell a rendered page from an app shell,
    # including Gmail rows innerText misses (app v6).
    _POLL_EXPR = (
        "/*__deeplinks_poll__*/(function(){var x=(" + _DOM_EXTRACT_JS +
        ")(30000);return JSON.stringify({"
        "href: location.href, title: document.title,"
        "ready: document.readyState,"
        "htmlLength: document.documentElement ? "
        "document.documentElement.outerHTML.length : 0,"
        "textLength: x.innerText.length,"
        "bodyText: x.innerText, domText: x.domText, rows: x.rows,"
        "snippets: x.snippets, snippetCount: x.snippetCount,"
        "ariaLabels: x.ariaLabels,"
        "textContentLength: x.textContentLength, rowCount: x.rowCount,"
        "rowTextLength: x.rowTextLength,"
        "ariaLabelCount: x.ariaLabelCount,"
        "visibilityState: document.visibilityState || '',"
        "hidden: document.hidden,"
        "hasFocus: document.hasFocus ? document.hasFocus() : false,"
        "rootChildren: document.body ? document.body.children.length : 0,"
        "scriptCount: document.scripts ? document.scripts.length : 0})})()")
    _CAPTURE_EXPR = (
        "/*__deeplinks_capture__*/(function(){var x=(" + _DOM_EXTRACT_JS +
        ")(60000);return JSON.stringify({"
        "href: location.href, title: document.title,"
        "ready: document.readyState,"
        "text: x.innerText, domText: x.domText, rows: x.rows,"
        "snippets: x.snippets, snippetCount: x.snippetCount,"
        "ariaLabels: x.ariaLabels,"
        "textContentLength: x.textContentLength, rowCount: x.rowCount,"
        "rowTextLength: x.rowTextLength,"
        "ariaLabelCount: x.ariaLabelCount,"
        "html: document.documentElement ? "
        "document.documentElement.outerHTML : '',"
        "visibilityState: document.visibilityState || '',"
        "hidden: document.hidden,"
        "hasFocus: document.hasFocus ? document.hasFocus() : false,"
        "rootChildren: document.body ? document.body.children.length : 0,"
        "scriptCount: document.scripts ? document.scripts.length : 0})})()")
    # Evaluated in each child frame's isolated world (v4; v6 merged DOM).
    _FRAME_TEXT_EXPR = (
        "/*__deeplinks_frame__*/(function(){var x=(" + _DOM_EXTRACT_JS +
        ")(30000);return JSON.stringify({"
        "href: location.href, title: document.title,"
        "text: x.innerText, domText: x.domText, rows: x.rows,"
        "snippets: x.snippets, snippetCount: x.snippetCount,"
        "ariaLabels: x.ariaLabels})})()")

    def __init__(self, cdp_url="http://127.0.0.1:9223", settle_s=2.0,
                 poll_interval_s=0.25, evidence_wait_s=25.0):
        self.cdp_url = cdp_url or "http://127.0.0.1:9223"
        self.settle_s = settle_s
        self.poll_interval_s = poll_interval_s
        # v5/v6: X/Facebook shells reach readyState=complete long before
        # follower handles/counts render. Poll for meaningful body text
        # up to this long instead of settling on the shell.
        self.evidence_wait_s = evidence_wait_s
        parsed = urllib.parse.urlparse(
            self.cdp_url if "://" in self.cdp_url
            else "http://" + self.cdp_url)
        scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme,
                                                    parsed.scheme)
        if scheme not in ("http", "https"):
            raise DriverUnavailable(
                f"unsupported --cdp-url {cdp_url!r}; use "
                "http://127.0.0.1:9223 or http://[::1]:9222")
        self.scheme = scheme
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/") \
            if parsed.path not in ("", "/") and \
            not parsed.path.startswith("/devtools") else ""

    # -- HTTP DevTools endpoints -------------------------------------------
    def _http(self, method, path, timeout_s):
        conn_cls = (http.client.HTTPSConnection if self.scheme == "https"
                    else http.client.HTTPConnection)
        conn = conn_cls(self.host, self.port, timeout=timeout_s)
        try:
            conn.request(method, self.base_path + path, headers={
                "Host": _host_header(
                    self.host, self.port,
                    443 if self.scheme == "https" else 80)})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            return resp.status, body
        except OSError as e:
            raise DriverUnavailable(
                f"cannot reach Chrome DevTools at {self.cdp_url} "
                f"({method} {path}): {e}. Is the DeepLinks Chrome "
                "profile running with --remote-debugging-port=9223?")
        finally:
            conn.close()

    def _http_json(self, method, path, timeout_s):
        status, body = self._http(method, path, timeout_s)
        if status != 200:
            raise DriverUnavailable(
                f"Chrome DevTools {method} {path} returned HTTP {status}: "
                f"{body[:200]}. This does not look like a DevTools "
                f"endpoint at {self.cdp_url}; check the port/profile "
                "(try --cdp-url http://127.0.0.1:9223).")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            raise DriverUnavailable(
                f"Chrome DevTools {method} {path} returned non-JSON: "
                f"{body[:200]}")

    def _create_tab(self, url, timeout_s):
        version = self._http_json("GET", "/json/version", timeout_s)
        if not isinstance(version, dict) or not (
                version.get("Browser") or
                version.get("webSocketDebuggerUrl")):
            raise DriverUnavailable(
                f"{self.cdp_url}/json/version is not a Chrome DevTools "
                f"endpoint: {str(version)[:200]}")
        quoted = urllib.parse.quote(url, safe="")
        path = f"/json/new?{quoted}"
        status, body = self._http("PUT", path, timeout_s)
        if status == 405:  # older Chrome accepted GET
            status, body = self._http("GET", path, timeout_s)
        if status != 200:
            raise DriverUnavailable(
                f"Chrome DevTools could not create a tab for {url}: "
                f"HTTP {status}: {body[:200]}")
        try:
            target = json.loads(body)
        except json.JSONDecodeError:
            raise DriverUnavailable(
                f"Chrome DevTools /json/new returned non-JSON: {body[:200]}")
        if isinstance(target, list):
            target = target[0] if target else {}
        target_id = target.get("id")
        ws_url = target.get("webSocketDebuggerUrl")
        if target_id and not ws_url:
            for entry in self._http_json("GET", "/json/list", timeout_s):
                if entry.get("id") == target_id:
                    ws_url = entry.get("webSocketDebuggerUrl")
                    break
        if not target_id or not ws_url:
            raise DriverUnavailable(
                "Chrome DevTools /json/new did not return a target id + "
                f"webSocketDebuggerUrl: {str(target)[:200]}")
        return target_id, ws_url

    def _close_tab(self, target_id, timeout_s):
        # Best effort, only ever the tab this driver created.
        try:
            self._http("GET", f"/json/close/{urllib.parse.quote(target_id, safe='')}",
                       timeout_s)
        except DriverUnavailable:
            pass

    def finish_tab(self, captured, keep_open):
        """Close the created tab only when live.py says done; else keep."""
        handle = (captured or {}).get("_tab_handle") or {}
        target_id = handle.get("target_id") or (captured or {}).get("tab_id")
        if keep_open:
            return True
        if target_id:
            self._close_tab(target_id, handle.get("timeout_s", 30))
        return False

    def _activate_tab(self, target_id, timeout_s):
        """Bring created tab to foreground via HTTP /json/activate/<id>.

        Background tabs are throttled: timers/rAF/rendering stall and
        X stays an empty shell. Best effort: return HTTP status or
        None, never fail the capture over activation.
        """
        try:
            status, _body = self._http(
                "GET",
                f"/json/activate/{urllib.parse.quote(target_id, safe='')}",
                timeout_s)
            return status
        except DriverUnavailable:
            return None

    # -- CDP over the tab WebSocket -----------------------------------------
    def fill_form(self, captured, assignments, submit=False):
        """Fill planned fields in created tab; submit only if told."""
        handle = (captured or {}).get("_tab_handle") or {}
        ws_url = handle.get("ws_url")
        if not ws_url:
            raise DriverUnavailable(
                "form fill needs the created tab handle; rerun the task")
        timeout_s = handle.get("timeout_s", 30)
        payload = {"assignments": assignments or [], "submit": bool(submit)}
        expr = ("/*__deeplinks_fill__*/" + _FORM_FILL_JS + "(" +
                json.dumps(payload) + ")")
        ws = _WebSocketClient(ws_url, timeout_s=timeout_s)
        try:
            ws.send_text(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                     "params": {"expression": expr,
                                                "returnByValue": True}}))
            while True:
                message = json.loads(ws.recv_text())
                if message.get("id") != 1:
                    continue
                if "error" in message:
                    raise DriverUnavailable(
                        f"form fill failed: {str(message['error'])[:300]}")
                result = message.get("result") or {}
                if result.get("exceptionDetails"):
                    raise DriverUnavailable(
                        "form fill failed in Chrome: " +
                        str(result["exceptionDetails"])[:300])
                value = (result.get("result") or {}).get("value")
                got = json.loads(value) if isinstance(value, str) else {}
                break
        finally:
            ws.close()
        if got.get("error"):
            raise DriverUnavailable(f"form fill failed: {got['error']}")
        return {"readback": got.get("readback") or {},
                "filled": got.get("filled") or [],
                "missing": got.get("missing") or [],
                "submitted": bool(got.get("submitted")),
                "confirmation": got.get("confirmation") or "",
                "final_url": got.get("finalUrl") or
                             (captured or {}).get("final_url", ""),
                "title": got.get("title") or
                         (captured or {}).get("title", "")}

    def screenshot(self, captured):
        """PNG of the exact created tab (v14 vision confirmation).

        Page.captureScreenshot on the same tab handle navigate() used;
        tab is brought to front first so a background tab does not
        screenshot blank/throttled. Viewport only, never full page.
        The tab is NOT closed here; live.py still decides that.
        """
        handle = (captured or {}).get("_tab_handle") or {}
        ws_url = handle.get("ws_url")
        if not ws_url:
            raise DriverUnavailable(
                "screenshot needs the created tab handle; rerun the task")
        timeout_s = handle.get("timeout_s", 30)
        ws = _WebSocketClient(ws_url, timeout_s=timeout_s)
        try:
            seq = [0]

            def call(method, params=None):
                seq[0] += 1
                call_id = seq[0]
                ws.send_text(json.dumps(
                    {"id": call_id, "method": method,
                     "params": params or {}}))
                while True:
                    try:
                        message = json.loads(ws.recv_text())
                    except json.JSONDecodeError:
                        continue
                    if message.get("id") != call_id:
                        continue
                    if "error" in message:
                        raise DriverUnavailable(
                            f"DevTools {method} failed: "
                            f"{json.dumps(message['error'])[:300]}")
                    return message.get("result") or {}

            for method in ("Page.enable", "Page.bringToFront"):
                try:
                    call(method)
                except DriverUnavailable:
                    pass  # best effort; capture may still work
            result = call("Page.captureScreenshot",
                          {"format": "png",
                           "captureBeyondViewport": False})
        except DriverUnavailable:
            raise
        except OSError as e:
            raise DriverUnavailable(f"CDP screenshot failed: {e}")
        finally:
            ws.close()
        data = result.get("data") or ""
        try:
            png = base64.b64decode(data, validate=True)
        except Exception:
            raise DriverUnavailable(
                "CDP screenshot returned invalid base64 data")
        return _check_png(png, "CDP")

    def navigate(self, url, timeout_s=30, evidence_wait_s=None):
        target_id, ws_url = self._create_tab(url, timeout_s)
        ws = None
        try:
            ws = _WebSocketClient(ws_url, timeout_s=timeout_s)
            seq = [0]
            events = []  # DevTools events seen while awaiting replies

            def call(method, params=None):
                seq[0] += 1
                call_id = seq[0]
                ws.send_text(json.dumps(
                    {"id": call_id, "method": method,
                     "params": params or {}}))
                while True:
                    try:
                        message = json.loads(ws.recv_text())
                    except json.JSONDecodeError:
                        continue
                    if message.get("id") != call_id:
                        events.append(message)  # e.g. execution contexts
                        continue
                    if "error" in message:
                        raise DriverUnavailable(
                            f"DevTools {method} failed: "
                            f"{json.dumps(message['error'])[:300]}")
                    return message.get("result") or {}

            def evaluate(expression, context_id=None):
                params = {"expression": expression,
                          "returnByValue": True, "awaitPromise": False}
                if context_id is not None:
                    params["contextId"] = context_id
                result = call("Runtime.evaluate", params)
                if result.get("exceptionDetails"):
                    detail = result["exceptionDetails"]
                    text = (detail.get("exception") or {}).get(
                        "description") or detail.get("text") or detail
                    raise DriverUnavailable(
                        f"page capture failed in Chrome: {str(text)[:300]}")
                value = (result.get("result") or {}).get("value")
                if not isinstance(value, str):
                    raise DriverUnavailable(
                        "page capture returned no value from Chrome")
                try:
                    return json.loads(value)
                except json.JSONDecodeError:
                    raise DriverUnavailable(
                        "page capture returned invalid JSON from Chrome")

            # v4: child-frame text. Gmail settings/filters render in
            # a child frame; main-document innerText was 62 chars live
            # while the filters list was on screen. List frames with
            # Page.getFrameTree, read each child frame in its own
            # isolated world via Runtime.evaluate(contextId). Contexts
            # are cached per frame and recreated once if the frame
            # navigated (stale context). Best effort per frame: a
            # frame that refuses (internal page) is skipped, never
            # fatal. Returns (frame_texts, frame_diag counts only).
            frame_contexts = {}

            def collect_frame_texts():
                try:
                    tree = call("Page.getFrameTree")
                except DriverUnavailable:
                    return [], {"frame_count": 1, "child_frame_count": 0,
                                "frames_with_text": 0,
                                "frame_text_length": 0}, []
                frames = flatten_frame_tree(tree.get("frameTree"))
                texts = []
                frame_rows = []
                for frame in frames[1:]:  # [0] is the main frame
                    frame_id = frame.get("id")
                    if not frame_id:
                        continue
                    for _attempt in range(2):
                        try:
                            context_id = frame_contexts.get(frame_id)
                            if context_id is None:
                                world = call("Page.createIsolatedWorld", {
                                    "frameId": frame_id,
                                    "worldName": "deeplinks-capture",
                                    "grantUniveralAccess": False})
                                context_id = world.get(
                                    "executionContextId")
                                if context_id is None:
                                    break
                                frame_contexts[frame_id] = context_id
                            got = evaluate(self._FRAME_TEXT_EXPR,
                                           context_id=context_id)
                            frame_text = merge_capture_texts(
                                got.get("text") or "",
                                got.get("domText") or "",
                                got.get("rows"), got.get("ariaLabels"),
                                got.get("snippets"))
                            if frame_text:
                                texts.append(frame_text)
                            frame_rows.extend(got.get("rows") or [])
                            frame_rows.extend(got.get("snippets") or [])
                            break
                        except DriverUnavailable:
                            # Stale context after frame navigation:
                            # drop it and retry once with a fresh world.
                            frame_contexts.pop(frame_id, None)
                diag = {"frame_count": max(len(frames), 1),
                        "child_frame_count": max(len(frames) - 1, 0),
                        "frames_with_text": len(texts),
                        "frame_text_length": sum(len(t) for t in texts)}
                return texts, diag, _clean_rows(frame_rows)

            call("Page.enable")
            call("Runtime.enable")
            # v6: foreground the created tab BEFORE polling. A
            # background tab never renders X (body_text_length=1).
            # HTTP activate + Page.bringToFront + focus emulation,
            # each best-effort; diagnostics record what succeeded.
            activation = {"http_activate_status":
                          self._activate_tab(target_id, timeout_s),
                          "bring_to_front": False,
                          "focus_emulation": False,
                          "reactivations": 0}
            def _foreground():
                try:
                    call("Page.bringToFront")
                    activation["bring_to_front"] = True
                except DriverUnavailable:
                    pass
                try:
                    call("Emulation.setFocusEmulationEnabled",
                         {"enabled": True})
                    activation["focus_emulation"] = True
                except DriverUnavailable:
                    pass
            _foreground()
            started = time.monotonic()
            # Evidence wait is capped by the caller's timeout, and by
            # evidence_wait_s (25s default; up to 60s for Gmail search/
            # filters, app v6). v7 polling rule: poll until the
            # ROUTE'S READ TARGET is captured (capture.
            # route_evidence_ready) or a login/CAPTCHA/2FA/rate-limit
            # handoff appears -- never stop early on generic meaningful
            # text. Live batch stopped at 3.6s/2.7s/6.3s/4.5s on
            # notifications/mentions/subscriptions/gmail_filters with
            # thousands of generic chars and no read-target evidence.
            wait_budget = evidence_wait_for(url, evidence_wait_s or self.evidence_wait_s, timeout_s)
            deadline = started + wait_budget
            route_id = route_id_for_url(url)
            last_poll = None
            polls = 0
            meaningful = False
            route_ready = False
            stop_reason = ""
            frame_diag = {"frame_count": 1, "child_frame_count": 0,
                          "frames_with_text": 0, "frame_text_length": 0}
            stable_since = None
            stable_lengths = None
            while True:
                try:
                    poll = evaluate(self._POLL_EXPR)
                except DriverUnavailable:
                    if last_poll is None and time.monotonic() < deadline:
                        time.sleep(self.poll_interval_s)
                        continue
                    raise
                polls += 1
                last_poll = poll
                if poll.get("hidden") and polls >= 4 and \
                        activation["reactivations"] == 0:
                    # Still background after activation: try once more.
                    activation["reactivations"] += 1
                    activation["http_activate_status"] = \
                        self._activate_tab(target_id, timeout_s)
                    _foreground()
                poll_rows = _clean_rows(
                    list(poll.get("rows") or []) +
                    list(poll.get("snippets") or []), cap=100)
                body_text = merge_capture_texts(
                    poll.get("bodyText") or "", poll.get("domText") or "",
                    poll.get("rows"), poll.get("ariaLabels"),
                    poll.get("snippets"))
                stop, reason = polling_should_stop(
                    url, poll.get("href") or url, body_text, poll_rows)
                if not stop and (route_id == "gmail_filters" or
                                 polls % 4 == 1):
                    # Evidence may live in a child frame (Gmail
                    # filters). v7 checks frames while the read
                    # target is missing, even when the main document
                    # already has generic meaningful text (live batch
                    # gmail_filters: body 786, frames_with_text=0,
                    # polling had already stopped). Gmail every poll,
                    # other routes about once a second.
                    frame_texts, frame_diag, frame_rows = \
                        collect_frame_texts()
                    if frame_texts:
                        body_text = merge_frame_texts(body_text,
                                                      frame_texts)
                    if frame_rows:
                        poll_rows = _clean_rows(poll_rows + frame_rows,
                                                cap=100)
                    stop, reason = polling_should_stop(
                        url, poll.get("href") or url, body_text, poll_rows)
                if not stop and route_id is None and \
                        meaningful_evidence(body_text):
                    # Unknown route: generic meaningful text is the
                    # only signal available.
                    stop, reason = True, "meaningful"
                if stop:
                    stop_reason = reason
                    route_ready = reason == "route_evidence"
                    meaningful = meaningful or route_ready or \
                        meaningful_evidence(body_text)
                    if reason != "route_evidence":
                        break  # handoff / not-found / generic: stop now
                    # Brief settle so list/count finish rendering.
                    lengths = (poll.get("htmlLength"),
                               poll.get("textLength"),
                               poll.get("rowCount"),
                               poll.get("snippetCount"),
                               poll.get("textContentLength"),
                               len(body_text))
                    if lengths != stable_lengths:
                        stable_lengths = lengths
                        stable_since = time.monotonic()
                    if time.monotonic() - stable_since >= min(
                            self.settle_s, 1.0):
                        break
                if time.monotonic() >= deadline:
                    if last_poll and last_poll.get("href"):
                        stop_reason = stop_reason or "evidence_wait_expired"
                        break  # capture what rendered; evidence decides
                    raise DriverUnavailable(
                        f"timed out after {timeout_s}s waiting for {url} "
                        "to load in Chrome")
                time.sleep(self.poll_interval_s)
            captured = evaluate(self._CAPTURE_EXPR)
            html = captured.get("html") or ""
            rows = _clean_rows(captured.get("rows"))
            snippets = _clean_rows(captured.get("snippets"), cap=40)
            text = merge_capture_texts(
                captured.get("text") or "", captured.get("domText") or "",
                rows, captured.get("ariaLabels"), snippets)
            if not text:
                text = merge_capture_texts(
                    (last_poll or {}).get("bodyText") or "",
                    (last_poll or {}).get("domText") or "",
                    (last_poll or {}).get("rows"),
                    (last_poll or {}).get("ariaLabels"),
                    (last_poll or {}).get("snippets")) or _text_of_html(html)
                if not rows:
                    rows = _clean_rows((last_poll or {}).get("rows"))
                if not snippets:
                    snippets = _clean_rows(
                        (last_poll or {}).get("snippets"), cap=40)
            # Final capture always merges child-frame text (v4), even
            # when the main document already looked meaningful.
            frame_texts, frame_diag, frame_rows = collect_frame_texts()
            if frame_texts:
                text = merge_frame_texts(text, frame_texts)
            rows = _clean_rows(rows + frame_rows, cap=100)
            snippets = _clean_rows(snippets + frame_rows, cap=40)
            final_url = captured.get("href") or url
            title = captured.get("title") or _title_of(html)
            diagnostics = capture_diagnostics(final_url, title, text, html, {
                "ready_state": captured.get("ready") or
                               (last_poll or {}).get("ready") or "",
                "polls": polls,
                "wait_ms": int((time.monotonic() - started) * 1000),
                "evidence_wait_s": wait_budget,
                "visibility_state": captured.get("visibilityState") or
                                    (last_poll or {}).get(
                                        "visibilityState") or "",
                "document_hidden": bool(
                    captured.get("hidden",
                                 (last_poll or {}).get("hidden", False))),
                "activation": activation,
                "has_focus": bool(captured.get("hasFocus") or
                                  (last_poll or {}).get("hasFocus")),
                "root_child_count": captured.get("rootChildren",
                    (last_poll or {}).get("rootChildren", 0)),
                "script_count": captured.get("scriptCount",
                    (last_poll or {}).get("scriptCount", 0)),
                "text_content_length": captured.get(
                    "textContentLength",
                    (last_poll or {}).get("textContentLength", 0)),
                "row_count": len(rows),
                "row_text_length": sum(len(r) for r in rows),
                "snippet_count": len(snippets),
                "polling_stop_reason": stop_reason,
                "aria_label_count": captured.get(
                    "ariaLabelCount",
                    (last_poll or {}).get("ariaLabelCount", 0)),
                **frame_diag,
            })
            diagnostics["meaningful_evidence_found"] = bool(
                meaningful or diagnostics["meaningful_evidence_found"])
            diagnostics["route_evidence_found"] = bool(
                route_ready or route_evidence_ready(url, text, rows))
            return {"requested_url": url,
                    "final_url": final_url,
                    "title": title,
                    "html": html, "text": text, "rows": rows, "snippets": snippets,
                    "diagnostics": diagnostics,
                    "driver": self.name,
                    "has_tab": True, "tab_id": target_id,
                    "tab_left_open": True,
                    "_tab_handle": {"target_id": target_id, "ws_url": ws_url,
                                    "timeout_s": timeout_s}}
        except DriverUnavailable as e:
            # A created tab stays open so the user can inspect/sign in;
            # only the DevTools socket is closed below.
            e.tab_left_open = True
            e.tab_id = target_id
            if "Tab left open" not in str(e):
                e.args = (str(e) + " Tab left open in DeepLinks Chrome "
                          "so you can sign in / inspect it.",)
            raise
        except OSError as e:
            err = DriverUnavailable(
                f"raw CDP capture failed for {url}: {e}. Tab left open "
                "in DeepLinks Chrome so you can sign in / inspect it.")
            err.tab_left_open = True
            err.tab_id = target_id
            raise err
        finally:
            if ws is not None:
                ws.close()
            # v3: do NOT close the tab here. live.py closes it only on
            # done-with-evidence; handoff/no-evidence leaves it open.


class PlaywrightDriver:
    """Playwright backend: own browser/profile only.

    Attaching to the user's Chrome is RawCDPDriver's job; Playwright's
    connect_over_cdp is rejected by Chrome 159.
    """

    def __init__(self, user_data_dir=None, headless=False, channel=None,
                 evidence_wait_s=25.0):
        self.user_data_dir = user_data_dir
        self.headless = headless
        self.channel = channel
        self.evidence_wait_s = evidence_wait_s
        self.name = "playwright"
        self._open_handles = []

    def finish_tab(self, captured, keep_open):
        handle = (captured or {}).get("_tab_handle") or {}
        if keep_open:
            return True
        try:
            if handle.get("context") is not None:
                handle["context"].close()
            if handle.get("browser") is not None:
                handle["browser"].close()
        except Exception:
            pass
        finally:
            try:
                if handle.get("playwright") is not None:
                    handle["playwright"].stop()
            except Exception:
                pass
            if handle in self._open_handles:
                self._open_handles.remove(handle)
        return False

    def fill_form(self, captured, assignments, submit=False):
        handle = (captured or {}).get("_tab_handle") or {}
        page = handle.get("page")
        if page is None:
            raise DriverUnavailable("form fill needs the open page; rerun")
        payload = {"assignments": assignments or [], "submit": bool(submit)}
        got = page.evaluate(
            "(payload) => JSON.parse((" + _FORM_FILL_JS + ")(payload))",
            payload)
        if submit:
            page.wait_for_timeout(1500)
            got["confirmation"] = page.evaluate(
                "() => (document.body ? document.body.innerText : '')"
                ".replace(/\\s+/g,' ').trim().slice(0,500)")
            got["finalUrl"] = page.url
            got["title"] = page.title()
        return {"readback": got.get("readback") or {},
                "filled": got.get("filled") or [],
                "missing": got.get("missing") or [],
                "submitted": bool(got.get("submitted")),
                "confirmation": got.get("confirmation") or "",
                "final_url": got.get("finalUrl") or page.url,
                "title": got.get("title") or page.title()}

    def screenshot(self, captured):
        """PNG of the open page (v14 vision confirmation)."""
        handle = (captured or {}).get("_tab_handle") or {}
        page = handle.get("page")
        if page is None:
            raise DriverUnavailable("screenshot needs the open page; rerun")
        try:
            return _check_png(page.screenshot(type="png"), "Playwright")
        except DriverUnavailable:
            raise
        except Exception as e:
            raise DriverUnavailable(f"Playwright screenshot failed: {e}")

    def navigate(self, url, timeout_s=30, evidence_wait_s=None):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise DriverUnavailable(
                "Playwright is not installed. In your venv run:\n"
                "  pip install playwright\n"
                "  playwright install chromium   # or use --channel chrome\n"
                "Or use the no-install backend: --driver chrome")
        timeout_ms = int(timeout_s * 1000)
        p = sync_playwright().start()
        handle = {"playwright": p, "context": None, "browser": None}
        self._open_handles.append(handle)
        try:
            if self.user_data_dir:
                context = p.chromium.launch_persistent_context(
                    self.user_data_dir, headless=self.headless,
                    channel=self.channel)
                page = context.pages[0] if context.pages else context.new_page()
                browser = None
            else:
                browser = p.chromium.launch(headless=self.headless,
                                            channel=self.channel)
                context = browser.new_context()
                page = context.new_page()
            handle.update({"context": context, "browser": browser, "page": page})
            try:
                page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                # v7 polling rule (same as raw CDP): poll merged
                # innerText/textContent/rows/snippets from every frame
                # until the route's read target is captured or a
                # handoff appears (25s; up to 60s Gmail search/filters);
                # generic meaningful text does not stop a known route.
                started = time.monotonic()
                wait_budget = evidence_wait_for(url, evidence_wait_s or self.evidence_wait_s, timeout_s)
                deadline = started + wait_budget
                route_id = route_id_for_url(url)
                text, polls = "", 0
                stop_reason = ""
                frame_diag = {"frame_count": 1, "child_frame_count": 0,
                              "frames_with_text": 0,
                              "frame_text_length": 0}

                rows, snippets = [], []

                def all_frames_text():
                    # v4: merge every frame (Gmail filters render in a
                    # child frame). v6/v7: each frame contributes
                    # merged innerText + textContent + rows + snippets
                    # + range aria.
                    texts, all_rows, all_snippets, arias = [], [], [], []
                    dom_len = 0
                    for frame in page.frames:
                        try:
                            got = frame.evaluate(
                                "() => (" + _DOM_EXTRACT_JS + ")(60000)")
                        except Exception:
                            got = {}
                        if not isinstance(got, dict):
                            got = {}
                        t = merge_capture_texts(
                            got.get("innerText") or "",
                            got.get("domText") or "",
                            got.get("rows"), got.get("ariaLabels"),
                            got.get("snippets"))
                        if t.strip():
                            texts.append(t.strip())
                        all_rows.extend(got.get("rows") or [])
                        all_snippets.extend(got.get("snippets") or [])
                        arias.extend(got.get("ariaLabels") or [])
                        dom_len += got.get("textContentLength") or 0
                    diag = {
                        "frame_count": max(len(page.frames), 1),
                        "child_frame_count": max(len(page.frames) - 1, 0),
                        "frames_with_text": max(len(texts) - 1, 0),
                        "frame_text_length": sum(
                            len(t) for t in texts[1:]),
                        "text_content_length": dom_len,
                        "snippet_count": len(
                            _clean_rows(all_snippets, cap=40)),
                        "aria_label_count": len(arias)}
                    return (merge_frame_texts("", texts), diag,
                            _clean_rows(all_rows, cap=100),
                            _clean_rows(all_snippets, cap=40))

                settled = False
                while True:
                    polls += 1
                    text, frame_diag, rows, snippets = all_frames_text()
                    stop, reason = polling_should_stop(
                        url, page.url, text,
                        _clean_rows(rows + snippets, cap=100))
                    if not stop and route_id is None and \
                            meaningful_evidence(text):
                        stop, reason = True, "meaningful"
                    if stop:
                        stop_reason = reason
                        if reason == "route_evidence" and not settled:
                            # Brief settle, then one final capture.
                            settled = True
                            page.wait_for_timeout(750)
                            polls += 1
                            text, frame_diag, rows, snippets = \
                                all_frames_text()
                        break
                    if time.monotonic() >= deadline:
                        stop_reason = "evidence_wait_expired"
                        break
                    page.wait_for_timeout(250)
                html = page.content()
                if not text:
                    text = _text_of_html(html)
                diagnostics = capture_diagnostics(
                    page.url, page.title(), text, html, {
                        "polls": polls,
                        "wait_ms": int((time.monotonic() - started) * 1000),
                        "evidence_wait_s": wait_budget,
                        "polling_stop_reason": stop_reason,
                        "route_evidence_found": route_evidence_ready(
                            url, text, rows + snippets),
                        "row_count": len(rows),
                        "row_text_length": sum(len(r) for r in rows),
                        **frame_diag})
                return {"requested_url": url, "final_url": page.url,
                        "title": page.title(), "html": html, "text": text,
                        "rows": rows, "snippets": snippets,
                        "diagnostics": diagnostics,
                        "driver": self.name,
                        "has_tab": True, "tab_id": None,
                        "tab_left_open": True,
                        "_tab_handle": handle}
            except Exception:
                # Keep the page open for sign-in/inspection on failure.
                raise
        except DriverUnavailable:
            raise
        except Exception as e:
            err = DriverUnavailable(
                f"Playwright capture failed for {url}: {e}. Tab left "
                "open so you can sign in / inspect it.")
            err.tab_left_open = True
            raise err


_CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
]


class ChromeDumpDomDriver:
    """Stdlib-only fallback: headless Chrome --dump-dom via subprocess.

    Logged-in pages need --user-data-dir pointing at a Chrome profile you
    signed into yourself. Note: dump-dom does not report the final URL
    after redirects, so final_url echoes the requested URL and the result
    is flagged url_verified_by_driver=False; live.py then relies on DOM
    evidence + handoff detection instead of URL match alone.
    """

    name = "chrome"

    def __init__(self, chrome_path=None, user_data_dir=None):
        self.chrome_path = chrome_path or self._find()
        self.user_data_dir = user_data_dir

    @staticmethod
    def _find():
        for cand in _CHROME_CANDIDATES:
            if os.path.exists(cand):
                return cand
            found = shutil.which(cand)
            if found:
                return found
        return None

    def navigate(self, url, timeout_s=30, evidence_wait_s=None):
        if not self.chrome_path:
            raise DriverUnavailable(
                "Google Chrome/Chromium not found. Install Chrome, pass "
                "--chrome-path, or use --driver playwright / --driver cdp.")
        cmd = [self.chrome_path, "--headless=new", "--disable-gpu",
               "--no-first-run", "--dump-dom",
               f"--virtual-time-budget={int(timeout_s * 1000)}"]
        if self.user_data_dir:
            cmd.append(f"--user-data-dir={self.user_data_dir}")
        cmd.append(url)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout_s + 15)
        except subprocess.TimeoutExpired:
            raise DriverUnavailable(
                f"Chrome dump-dom timed out after {timeout_s}s on {url}")
        html = proc.stdout or ""
        if not html.strip():
            raise DriverUnavailable(
                "Chrome dump-dom returned no DOM "
                f"(exit {proc.returncode}): {(proc.stderr or '')[:300]}")
        text = _text_of_html(html)
        rows, arias, snippets = _structured_of_html(html)
        text = merge_capture_texts(text, "", rows, arias, snippets)
        return {"requested_url": url, "final_url": url,
                "title": _title_of(html), "html": html, "text": text,
                "rows": rows, "snippets": snippets,
                "diagnostics": capture_diagnostics(
                    url, _title_of(html), text, html,
                    {**_frame_diag_of_html(html),
                     **_row_diag(rows, arias, text, snippets)}),
                "driver": self.name,
                "has_tab": False, "tab_left_open": False,
                "url_verified_by_driver": False}

    def screenshot(self, captured):
        raise DriverUnavailable(
            "screenshot needs the CDP or Playwright driver, not dump-dom")

    def fill_form(self, captured, assignments, submit=False):
        raise DriverUnavailable(
            "form filling needs the CDP or Playwright driver, not dump-dom")

    def finish_tab(self, captured, keep_open):
        return False  # headless dump-dom has no tab to leave open


def make_driver(kind, cdp_url="http://127.0.0.1:9223", user_data_dir=None,
                headless=False, channel=None, chrome_path=None,
                fixture_pages=None, fixture_dir=None):
    if kind == "fixture":
        return FixtureDriver(pages=fixture_pages, fixture_dir=fixture_dir)
    if kind == "cdp":
        # Raw CDP (stdlib): Playwright connect_over_cdp is rejected by
        # Chrome 159 (Browser.setDownloadBehavior / browser context
        # management not supported on a user profile).
        return RawCDPDriver(cdp_url=cdp_url)
    if kind == "playwright":
        return PlaywrightDriver(user_data_dir=user_data_dir,
                                headless=headless, channel=channel)
    if kind == "chrome":
        return ChromeDumpDomDriver(chrome_path=chrome_path,
                                   user_data_dir=user_data_dir)
    raise DriverUnavailable(
        f"unknown driver {kind!r}; use playwright, cdp, chrome, or fixture")
