#!/usr/bin/env python3
"""DeepLinks page capture / evidence (Phase 1, merged without BeautifulSoup).

Stdlib only: html.parser. Works offline on a saved HTML file or fetched text.
No live browsing here and no Playwright requirement. A live driver, if added
later, stays optional and separate; core tests never need it.

Rule: `done` only with evidence actually found in the captured page.
No evidence found -> not done (request_mapping / handoff), never a guess.
App v7: route read-target extractors (X notifications/mentions, SAM
entity name/status/UEI, Facebook subscriptions variants, Gmail filter
rows) plus route_evidence_ready/polling_should_stop so drivers poll
for the read target, not generic meaningful text.
Never enter passwords or codes: login/CAPTCHA/2FA pages are human handoff
(see handoff.py).
"""
import json
import os
import re
from html.parser import HTMLParser

from handoff import detect_handoff_state, format_handoff_message

_SKIP_TAGS = {"script", "style", "noscript", "svg"}


class _PageParser(HTMLParser):
    """Collect visible text, title, and elements with useful attributes."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text_parts = []
        self.title_parts = []
        self.elements = []  # {tag, attrs, text}
        self._skip = 0
        self._in_title = False
        self._stack = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        self._stack.append({"tag": tag, "attrs": dict(attrs), "text": []})
        # v4: iframe srcdoc is a child frame document (Gmail filters
        # fixture); its visible text is page evidence too.
        if tag == "iframe":
            srcdoc = dict(attrs).get("srcdoc")
            if srcdoc:
                sub = parse_page(srcdoc)
                if sub["text"]:
                    self.text_parts.append(sub["text"])
                    for el in self._stack:
                        el["text"].append(sub["text"])
                self.elements.extend(sub["elements"])

    def handle_startendtag(self, tag, attrs):
        self.elements.append({"tag": tag, "attrs": dict(attrs), "text": ""})

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        # close the nearest matching open element
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i]["tag"] == tag:
                el = self._stack.pop(i)
                el["text"] = " ".join(" ".join(el["text"]).split())
                self.elements.append(el)
                break

    def handle_data(self, data):
        if self._skip:
            return
        text = data.strip()
        if not text:
            return
        if self._in_title:
            self.title_parts.append(text)
        self.text_parts.append(text)
        for el in self._stack:
            el["text"].append(text)


def parse_page(content):
    """Parse saved HTML (or plain text) into {title, text, elements}."""
    content = content or ""
    if "<" not in content:  # plain captured text, not HTML
        return {"title": "", "text": " ".join(content.split()), "elements": []}
    parser = _PageParser()
    parser.feed(content)
    parser.close()
    for el in parser._stack:  # unclosed elements still count
        el["text"] = " ".join(" ".join(el["text"]).split())
        parser.elements.append(el)
    return {
        "title": " ".join(parser.title_parts),
        "text": " ".join(" ".join(parser.text_parts).split()),
        "elements": parser.elements,
    }


def find_elements(page, testid=None, element_id=None, aria_label=None):
    """Find elements by data-testid / id / aria-label (selector priority tiers)."""
    out = []
    for el in page["elements"]:
        attrs = el["attrs"]
        if testid and attrs.get("data-testid") != testid:
            continue
        if element_id and attrs.get("id") != element_id:
            continue
        if aria_label and attrs.get("aria-label") != aria_label:
            continue
        out.append(el)
    return out


_HASHED_CLASS_RE = re.compile(
    r"\.(?:css|sc|tw|jsx|module|styled|emotion)[-_][A-Za-z0-9]{4,}"
    r"|\.[A-Za-z]+__[A-Za-z0-9_-]{5,}", re.IGNORECASE)
_NTH_CHILD_RE = re.compile(r":nth-(?:child|of-type)\(\s*\d+\s*\)")


def classify_selector(selector):
    """Phase 1 selector policy, stdlib version. Returns (valid, tier, reason)."""
    sel = (selector or "").strip()
    if not sel:
        return False, "invalid", "empty selector"
    if sel.startswith("/html") or sel.startswith("/body"):
        return False, "invalid", "absolute xpath rejected"
    if _NTH_CHILD_RE.search(sel):
        return False, "invalid", "nth-child selector rejected"
    if _HASHED_CLASS_RE.search(sel):
        return False, "invalid", "hashed class selector rejected"
    if sel.startswith("//") or sel.startswith(".//"):
        if re.search(r"\[\s*\d+\s*\]", sel):
            return False, "rel_xpath", "positional index rejected"
        return True, "rel_xpath", ""
    if re.search(r"\[data-(?:testid|cy|test)=", sel):
        return True, "data_attr", ""
    if re.match(r"^#[A-Za-z][\w-]*$", sel):
        return True, "stable_id", ""
    if re.search(r"\[(?:name|type|aria-label|placeholder|role)=", sel):
        return True, "semantic", ""
    if len([p for p in re.split(r"\s*>\s*|\s+", sel) if p]) > 5:
        return False, "invalid", "deep CSS path rejected"
    return True, "scoped_css", ""


_GMAIL_FILTER_RE = re.compile(
    r"Matches:\s*(.+?)\s+Do this:\s*(.+?)"
    r"(?=\s+Matches:|\s+Select:\s*All|\s+Create a new filter"
    r"|\s+The following email addresses are blocked|$)", re.I)


def _clean_lines(text):
    """Non-empty collapsed lines, de-duplicated, order preserved."""
    out, seen = [], set()
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _segments(text, rows=None):
    """Candidate evidence segments: structured rows, then text lines."""
    out, seen = [], set()
    for seg in list(rows or []) + _clean_lines(text):
        seg = " ".join(str(seg or "").split())
        if seg and seg not in seen:
            seen.add(seg)
            out.append(seg)
    return out


_GMAIL_FILTER_ACTION_RE = re.compile(
    r"\b(?:delete it|categorize as|apply label|skip (?:the )?inbox|"
    r"mark as read|star it|forward it|never send it to spam|"
    r"always mark it as important)\b", re.I)


def _normalize_filter_criteria(criteria):
    """Canonical criteria so merged text/rows/snippets count once.

    Live count fluctuated 6/7 for the same list: the same filter was
    captured with variant spacing/operator spacing and truncated or
    extended criteria in different probes. Canonical form: lowercase,
    collapsed whitespace, no space after operator colon or inside the
    operator parentheses edges, trailing punctuation stripped.
    """
    c = " ".join(str(criteria or "").split()).lower()
    c = re.sub(r"\b(from|to|subject|has|list):\s+\(", r"\1:(", c)
    c = re.sub(r"\(\s+", "(", c)
    c = re.sub(r"\s+\)", ")", c)
    c = re.sub(r"\s*\bedit\s*delete\b\s*$", "", c)
    return c.strip(" ,.;")


def extract_gmail_filters(text, rows=None):
    """Gmail filters list evidence: count + first Matches/Do this pairs.

    v11: count is DISTINCT normalized criteria only. Merged
    text+rows+snippets repeat the same filter with variant spacing /
    truncation, which made the live count fluctuate 6/7; pairs are
    de-duplicated by normalized criteria (a criteria contained in a
    longer capture of the same filter with the same action counts
    once), never by raw pair occurrences.
    Returns {} when no filter lines are there.
    """
    probes = [text or ""] + [str(r or "") for r in (rows or [])]
    body = " ".join(" ".join(probes).split())
    found = []  # (normalized_criteria, normalized_action, display_pair)

    def add(criteria, do_this):
        criteria = " ".join(str(criteria or "").split()).strip(" ,")
        do_this = " ".join(str(do_this or "").split())
        do_this = re.sub(r"\s*\bedit\s*delete\b.*$", "", do_this,
                         flags=re.I).strip(" ,")
        if not criteria or not do_this:
            return
        norm = _normalize_filter_criteria(criteria)
        action = " ".join(do_this.split()).lower().strip(" ,.;")
        if not norm:
            return
        for i, (n0, a0, _pair) in enumerate(found):
            if n0 == norm:
                return
            # Same filter captured truncated vs full: contained
            # criteria + same action = one filter; keep the fuller.
            if a0 == action and (norm in n0 or n0 in norm):
                if len(norm) > len(n0):
                    found[i] = (norm, action,
                                f"Matches: {criteria} | Do this: {do_this}")
                return
        found.append((norm, action,
                      f"Matches: {criteria} | Do this: {do_this}"))

    for m in _GMAIL_FILTER_RE.finditer(body):
        add(m.group(1), m.group(2))
    if not found:
        # Row/snippet fallback: criteria operator + filter action in one
        # segment even when labels were split across DOM nodes.
        for seg in _segments(text, rows):
            m = re.search(r"\b(?:from|to|subject|has|list):\(", seg)
            a = _GMAIL_FILTER_ACTION_RE.search(seg)
            if m and a and len(seg) <= 400:
                add(seg[m.start():a.start()].strip(" ,"),
                    seg[a.start():].strip(" ,"))
    if not found:
        if "following filters are applied" in body.lower():
            return {"filters_state": "filters settings list present"}
        if re.search(r"filters and blocked addresses", body, re.I) and \
                re.search(r"create a new filter", body, re.I):
            return {"filters_state":
                    "filters settings present (no filter rows captured)"}
        return {}
    return {"filter_count": len(found),
            "first_filters": [pair for _n, _a, pair in found[:5]]}


# --- app v7: route read-target extractors --------------------------------
# Live batch report that motivated these: x_notifications (body 6010),
# x_mentions (1538), facebook_subscriptions (2089) and sam_entities
# (5759, title "SAM.gov | Entity Workspace") all reached the exact page
# with meaningful generic text, polling stopped early, and no extractor
# recognized the read target, so each returned request_mapping.
# facebook_monetization DID extract "subscriptions: Available to set up
# (not active)". Every extractor below reports only captured text.

_X_CHROME_LINES = {
    "home", "explore", "notifications", "messages", "grok", "bookmarks",
    "communities", "premium", "profile", "more", "post", "all",
    "verified", "mentions", "who to follow", "show more", "what's happening",
    "search", "for you", "following", "followers", "follow", "follow back",
    "abdullah khodadad", "@akhodadad", "settings and privacy",
    "see new posts", "show this thread",
}
_X_NOTIFICATION_VERB_RE = re.compile(
    r"\b(?:liked your|followed you|reposted your|replied to you|"
    r"mentioned you|quoted your|started following you|"
    r"new post notifications|went live|started a space|"
    r"sent you a message|added you to|pinned your|"
    r"there was a login|new login|security alert)\b", re.I)
_X_TIME_RE = re.compile(
    r"(?:·|\b)(?:\d+\s*[smhd]|\d+\s*(?:min|mins|hour|hours|day|days)|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+\d{1,2})\b",
    re.I)
_HANDLE_FIND_RE = re.compile(r"@([A-Za-z0-9_]{1,30})\b")


def _x_handles(segment, include_owner=False):
    out = []
    for handle in _HANDLE_FIND_RE.findall(segment or ""):
        if handle.lower() == "akhodadad" and not include_owner:
            continue
        label = "@" + handle
        if label not in out:
            out.append(label)
    return out


def extract_x_notifications(text, rows=None, mentions=False):
    """First X notification/mention segments actually captured.

    A segment qualifies only with a notification verb ("liked your",
    "followed you", "replied to you", ...), or another account's
    handle plus a timestamp / "Follows you" (a mention post), or, on
    the mentions tab, another handle plus the owner's handle. Nav
    chrome and "Who to follow" suggestions never qualify.
    """
    body = " ".join((text or "").split())
    low = body.lower()
    state_key = "mentions_state" if mentions else "notifications_state"
    if re.search(r"nothing to see here|no notifications|"
                 r"you don'?t have any notifications", low):
        return {state_key: "no notifications shown"}
    if mentions and re.search(
            r"when someone mentions you|no mentions|"
            r"you don'?t have any mentions", low):
        return {state_key: "no mentions shown"}

    candidates = []
    # Structured rows/snippets (cellInnerDiv etc.) are whole cells.
    for seg in _segments("", rows):
        candidates.append(seg)
    lines = _clean_lines(text)
    # innerText splits one cell over several lines
    # ("Name" / "@handle · 2h" / "liked your post" / post text):
    # also try short windows of consecutive non-chrome lines.
    for i, line in enumerate(lines):
        if line.lower() in _X_CHROME_LINES:
            continue
        window = [line]
        for nxt in lines[i + 1:i + 4]:
            if nxt.lower() in _X_CHROME_LINES:
                break
            window.append(nxt)
        candidates.append(" ".join(window))
    # Collapsed-text fallback around notification verbs.
    for m in _X_NOTIFICATION_VERB_RE.finditer(body):
        start = max(0, m.start() - 90)
        candidates.append(body[start:m.end() + 90].strip(" ·"))

    found, handles, found_keys = [], [], {}
    for seg in candidates:
        seg = " ".join(seg.split()).strip(" ·")
        # Strip leading tab/nav chrome glued onto the first cell.
        seg = re.sub(
            r"^(?:(?:home|explore|notifications|messages|grok|bookmarks|"
            r"communities|premium|profile|more|all|verified|mentions)\s+)+",
            "", seg, flags=re.I).strip(" ·")
        if not (10 <= len(seg) <= 320):
            continue
        if seg.lower() in _X_CHROME_LINES:
            continue
        if re.search(r"\bwho to follow\b", seg, re.I):
            continue
        seg_handles = _x_handles(seg)
        has_verb = bool(_X_NOTIFICATION_VERB_RE.search(seg))
        has_time = bool(_X_TIME_RE.search(seg))
        mentions_owner = "@akhodadad" in seg.lower()
        qualifies = has_verb or (
            seg_handles and (has_time or
                             re.search(r"\bfollows you\b", seg, re.I))) or (
            mentions and seg_handles and mentions_owner)
        if not qualifies:
            continue
        # Overlapping line windows of one cell are one notification:
        # de-duplicate on (first other handle, verb/timestamp).
        verb_matches = list(_X_NOTIFICATION_VERB_RE.finditer(seg))
        verb_m = verb_matches[-1] if verb_matches else None
        time_m = _X_TIME_RE.search(seg)
        key = (seg_handles[0].lower() if seg_handles else "",
               verb_m.group(0).lower() if verb_m else
               ("mention" if mentions and mentions_owner else "timed"),
               " ".join(time_m.group(0).split()).lower() if time_m else "")
        if key in found_keys:
            # Keep the cleaner (shorter) window for the same cell.
            idx = found_keys[key]
            if len(seg) < len(found[idx]):
                found[idx] = seg
            continue
        if any(seg.startswith(f) or f.startswith(seg) for f in found):
            continue
        found_keys[key] = len(found)
        found.append(seg)
        for label in seg_handles:
            if label not in handles:
                handles.append(label)
        if len(found) >= 5:
            break
    if not found:
        return {}
    key = "first_mentions" if mentions else "first_notifications"
    out = {key: found[:5]}
    if handles:
        out["notification_handles"] = handles[:8]
    return out


_SAM_STATUS_PATTERNS = [
    (r"pending id assignment", "Pending ID Assignment"),
    (r"entity under review", "Entity Under Review"),
    (r"registration (?:is )?submitted|submitted for review",
     "Registration Submitted"),
    (r"work in progress", "Work in Progress"),
    (r"registration (?:is )?active|status[:\s]+active\b|"
     r"\bactive registration\b", "Active"),
    (r"registration (?:is )?inactive|status[:\s]+inactive\b|"
     r"\binactive registration\b", "Inactive"),
    (r"registration (?:has )?expired|status[:\s]+expired\b", "Expired"),
    (r"deactivated", "Deactivated"),
]
_SAM_UEI_RE = re.compile(
    r"\b(?:unique entity id(?:\s*\(uei\))?|uei)\b[:\s#]*([A-Z0-9]{12})\b",
    re.I)
_SAM_CAGE_RE = re.compile(r"\bcage(?:\s*code)?\b[:\s#]*([A-Z0-9]{5})\b", re.I)
_SAM_ORG_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9&'’.-]*(?:\s+[A-Z][A-Za-z0-9&'’.-]*){0,5}\s+"
    r"(?:LLC|L\.L\.C\.|Inc\.?|Corp\.?|Corporation|Company|Co\.|"
    r"Foundation|Institute|University|College|School|Association|"
    r"Organization|Organisation|Group|Holdings|Partners))\b")


_SAM_NAME_CHROME = {
    "sam.gov", "sam", "entity", "entities", "workspace", "my", "register",
    "registration", "registrations", "search", "home", "dashboard",
    "name", "status", "active", "inactive", "pending", "submitted",
}


def _clean_sam_name(name):
    words = " ".join((name or "").split()).strip(" ,|").split()
    while words and words[0].lower().strip(".,|") in _SAM_NAME_CHROME:
        words.pop(0)
    return " ".join(words).strip(" ,|")


def extract_sam_entities(text, rows=None):
    """SAM entity workspace evidence: name/status/UEI actually captured.

    Generic workspace chrome ("Entity Workspace", "Entities",
    "Register entity") is NOT evidence. Returns {} unless an entity
    name with a status/UEI, a labelled UEI, a registration-status
    phrase, or an explicit empty state was captured. UEI/CAGE are
    public entity identifiers shown on the workspace page; they are
    reported only when present in the captured text.
    """
    probes = [text or ""] + [str(r or "") for r in (rows or [])]
    body = " ".join(" ".join(probes).split())
    low = body.lower()
    if re.search(r"no entities (?:found|to display)|"
                 r"you (?:do not|don'?t) have any (?:entity|entities)|"
                 r"no entity registrations?", low):
        return {"sam_state": "no entities shown in workspace"}

    status = None
    for pattern, label in _SAM_STATUS_PATTERNS:
        if re.search(pattern, low):
            status = label
            break
    uei_m = _SAM_UEI_RE.search(body)
    uei = uei_m.group(1).upper() if uei_m else None
    cage_m = _SAM_CAGE_RE.search(body)
    cage = cage_m.group(1).upper() if cage_m else None

    def _valid_name(candidate):
        candidate = _clean_sam_name(candidate)
        if not (2 <= len(candidate) <= 80):
            return None
        if candidate.lower() in _SAM_NAME_CHROME or \
                candidate.lower() in ("uei", "cage", "status"):
            return None
        if re.search(r"\b(?:uei|cage|entity workspace|my entities|"
                     r"register entity)\b", candidate, re.I):
            return None
        return candidate

    name = None
    # Row segment carrying the UEI/status first: text before the label
    # is usually the entity name cell. (A table header row
    # "Entity Name UEI Status" must not yield name="UEI".)
    for seg in _segments(text, rows):
        if len(seg) > 200:
            continue
        seg_uei = _SAM_UEI_RE.search(seg)
        cut = seg_uei.start() if seg_uei else None
        if cut is None and status and \
                re.search(re.escape(status), seg, re.I):
            cut = re.search(re.escape(status), seg, re.I).start()
        if cut:
            head = re.sub(r"^(?:entity name|name)[:\s]+", "",
                          seg[:cut], flags=re.I)
            name = _valid_name(head)
            if name:
                break
    if not name:
        m = re.search(r"(?:entity name|legal business name|"
                      r"organization name)\s*:\s*(.{2,80}?)"
                      r"(?=\s+(?:uei|unique entity|cage|status|"
                      r"registration|entity type)\b|$)", body, re.I)
        if m:
            name = _valid_name(m.group(1))
    if not name:
        org = _SAM_ORG_RE.search(body)
        if org:
            name = _valid_name(org.group(1))

    if not (uei or status or (name and cage)):
        return {}
    if name and not (status or uei or cage):
        return {}
    out = {}
    if name:
        out["sam_entity_name"] = name
    if status:
        out["sam_status"] = status
    if uei:
        out["sam_uei"] = uei
    if cage:
        out["sam_cage"] = cage
    return out


def extract_facebook_subscriptions(text, rows=None):
    """Facebook fan-subscriptions state from captured text variants.

    The monetization overview already yielded "Available to set up
    (not active)" live; the subscriptions page itself (body 2089)
    yielded nothing with the old two patterns. Recognize set-up /
    eligible / paused / not-eligible / active-subscriber wording, but
    never the bare word "Subscriptions" in nav.
    """
    probes = [text or ""] + [str(r or "") for r in (rows or [])]
    body = " ".join(" ".join(probes).split())
    low = body.lower()
    if "subscri" not in low:
        return {}
    if re.search(r"not eligible|ineligible|not available in your|"
                 r"subscriptions? (?:is|are) not available", low):
        return {"subscriptions_state": "not eligible / not available"}
    if re.search(r"subscriptions? (?:is|are) paused|paused subscriptions?|"
                 r"subscriptions? (?:is|are) turned off|"
                 r"subscriptions? (?:is|are) inactive|"
                 r"subscriptions? (?:is|are) not active", low):
        return {"subscriptions_state": "paused / not active"}
    if re.search(r"turn off subscriptions?|subscriptions? (?:is|are) active|"
                 r"active subscriptions?", low):
        state = "active (page offers turn off / shows active)"
        m = re.search(r"([\d,]+)\s+(?:active\s+)?subscribers?\b", low)
        if m:
            state = f"active ({m.group(1)} subscribers)"
        return {"subscriptions_state": state}
    if "available to set up" in low:
        return {"subscriptions_state": "Available to set up (not active)"}
    if re.search(r"set up subscriptions?|subscriptions?[^.]{0,80}\bset up\b|"
                 r"eligible (?:to set up|for subscriptions?)|"
                 r"get started with subscriptions?|"
                 r"let your (?:fans|followers) support you[^.]{0,80}"
                 r"(?:set up|get started|subscribe)", low):
        return {"subscriptions_state":
                "set-up offered (not active)"}
    if re.search(r"manage subscriptions?", low):
        return {"subscriptions_state":
                "subscriptions section present with manage controls; "
                "read the page state before any change"}
    m = re.search(r"([\d,]+)\s+(?:active\s+)?subscribers?\b", low)
    if m and int(m.group(1).replace(",", "")) > 0:
        return {"subscriptions_state": f"active ({m.group(1)} subscribers)"}
    if re.search(r"subscriptions? (?:is|are) not set up|"
                 r"no active subscriptions?", low):
        return {"subscriptions_state": "not set up (not active)"}
    return {}


# --- app v9: benchmark inconclusive extractors ----------------------------
# Live benchmark: 24 pass / 0 fail / 5 inconclusive / 1 skipped. The five
# inconclusive routes reached the exact page with plenty of captured text
# (Gmail inbox body 26619 rows 28, OpenRouter keys 3426, credits 3376,
# GitHub mlx-lm 24604) but had no extractor, and OpenRouter keys landed on
# /workspaces/default/keys which the route regex rejected. Benchmark tasks
# stay held-out: these extractors are general page readers, never trained
# on benchmark tasks/results.

_GMAIL_CHROME_RE = re.compile(
    r"^(?:primary|promotions|social|updates|forums|compose|inbox|"
    r"snoozed|sent|drafts|all mail|spam|trash|search mail|settings|"
    r"select all|older|newer|showing most recent|labels|more|"
    r"has attachment|is unread|any time|advanced search)$", re.I)


_GMAIL_LOADING_RE = re.compile(
    r"trouble loading|help center|taking longer than usual|"
    r"try reloading|slow connection|troubleshooting|"
    r"loading\.\.\.|please wait", re.I)


def extract_gmail_inbox(text, rows=None, title=""):
    """Gmail inbox evidence: real sender/subject rows and/or inbox count.

    v11: loading/help-center chrome is NEVER evidence. Live, the inbox
    returned done with "If you're having trouble loading, visit the
    Gmail help center..." as first_results. Polling now waits for real
    rows (date/time or Inbox label) or an inbox count with no loading
    text present.
    """
    body = text or ""
    out = {}
    m = re.search(r"\bInbox\s*\(\s*([\d,]+)\s*\)", title or "") or \
        re.search(r"\bInbox\s*\(\s*([\d,]+)\s*\)", body) or \
        re.search(r"\bInbox\s+([\d,]+)\b", body)
    if m:
        out["inbox_count"] = int(m.group(1).replace(",", ""))
    if re.search(r"your inbox is empty|no new mail|"
                 r"nothing in your inbox", body, re.I) and \
            not _GMAIL_LOADING_RE.search(body):
        out["inbox_state"] = "inbox empty"
        out.setdefault("inbox_count", 0)
        return out
    first = []
    for seg in _segments(body, rows):
        row = " ".join(seg.split())
        if not (12 <= len(row) <= 320):
            continue
        if _GMAIL_CHROME_RE.match(row) or _GMAIL_LOADING_RE.search(row):
            continue
        if re.match(r"^inbox\s*\(?[\d,]+\)?$", row, re.I):
            continue  # the count line itself is not a mail row
        low = row.lower()
        if any(s in low for s in ("search mail", "compose",
                                  "showing most recent",
                                  "advanced search", "keyboard shortcuts")):
            continue
        # A real inbox row carries a date/time or an Inbox label.
        # Length alone no longer qualifies (loading text is long).
        has_date = bool(re.search(
            r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
            r"\s+\d{1,2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b|"
            r"\b\d{1,2}:\d{2}\s*(?:am|pm)?\b|\byesterday\b", row, re.I))
        if not (has_date or " inbox " in f" {low} "):
            continue
        # Near-duplicate captures of the same row count once.
        key = re.sub(r"[^a-z0-9]+", " ", low)[:80]
        if key in [re.sub(r"[^a-z0-9]+", " ", f.lower())[:80]
                   for f in first]:
            continue
        first.append(row[:240])
        if len(first) >= 5:
            break
    if first:
        out["first_results"] = first
        return out
    # Count alone counts only once loading chrome is gone.
    if out.get("inbox_count") is not None and \
            not _GMAIL_LOADING_RE.search(body):
        return out
    return {}


def _normalize_openrouter_text(value):
    """Normalize capture variants without inventing evidence.

    Live innerText/DOM captures split labels, amounts, and masked keys
    across nodes and may use a unicode minus or non-breaking spaces.
    """
    text = str(value or "")
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = text.replace("\u2212", "-").replace("\u2010", "-")
    text = text.replace("\u2011", "-")
    # Amount split across DOM nodes: "-$\n0.12" / "$ - 0.12".
    text = re.sub(r"-\s*\$\s*(\d)", r"$-\1", text)
    text = re.sub(r"\$\s*-\s*(\d)", r"$-\1", text)
    text = re.sub(r"\$\s+(\d)", r"$\1", text)
    return text


_MASKED_KEY_RE = re.compile(
    r"(?:sk-(?:or-)?(?:v\d+-)?[A-Za-z0-9_-]{0,12}?"
    r"(?:[•·*]{2,}|\.{3}|…)"
    r"(?:\s+(?!(?:created|last|limit|tags?|guardrails?|never|expires?)\b)"
    r"[A-Za-z0-9]{2,8}\b|[A-Za-z0-9_-]{0,12})|"
    r"[•·*]{3,}(?:\s+(?!(?:created|last|limit|tags?|guardrails?|never|expires?)\b)"
    r"[A-Za-z0-9]{2,8}\b|[A-Za-z0-9_-]{2,12}))",
    re.I)
_FULL_KEY_RE = re.compile(r"\bsk-(?:or-)?(?:v\d+-)?[A-Za-z0-9_-]{16,}\b")


def _mask_keys(value):
    """Never let a full key value into evidence; masked suffix only."""
    return _FULL_KEY_RE.sub(
        "sk-…(masked)", _normalize_openrouter_text(value))


_OPENROUTER_KEY_CHROME_RE = re.compile(
    r"%\s*used|used of|only credits count|guardrails?|unlimited|"
    r"\$[\d,]|\btags?\b|credits? count|rate limit|requests? per|"
    r"create (?:a |new )?key|api keys?$|buy credits|pricing", re.I)
_OPENROUTER_KEY_CHROME_NAMES = {
    "tags", "guardrails", "usage", "limit", "created", "last used",
    "name", "key", "api key", "api keys", "keys", "expires",
    "create key", "create new key", "create a key", "settings",
    "openrouter", "workspaces", "default", "workspace", "models",
    "providers", "activity", "rankings", "chat", "credits",
    "billing", "account", "profile", "general", "never", "unlimited",
    "copy", "delete", "edit", "actions", "status", "active",
    "disabled", "enabled", "none", "no limit", "last", "used",
}
_OPENROUTER_KEY_META_RE = re.compile(
    r"\b(?:created|last used|expires?|limit|usage|tags?|guardrails?|"
    r"only credits count|rate limit)\b|%\s*used|\bused of\b|\$[\d,]",
    re.I)
_OPENROUTER_DATE_RE = re.compile(
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r"[a-z]*\.?\s+\d{1,2}(?:,\s*\d{4})?\b|"
    r"\b\d{1,2}/\d{1,2}/\d{2,4}\b|"
    r"(?<![A-Za-z0-9-])\d{4}-\d{2}-\d{2}(?![A-Za-z0-9-])", re.I)


def _plausible_key_name(name):
    name = " ".join(str(name or "").split()).strip(" -–—|:·,;")
    if not name or len(name) > 48:
        return None
    low = name.lower()
    if low in _OPENROUTER_KEY_CHROME_NAMES:
        return None
    if _OPENROUTER_KEY_CHROME_RE.search(name):
        return None
    if any(ch in name for ch in "$%|•·*"):
        return None
    if low.startswith("sk-") or "(masked)" in low:
        return None
    if re.search(r"\b(?:created|last used|expires?|limit|usage|"
                 r"guardrails?|only credits)\b", low):
        return None
    if _OPENROUTER_DATE_RE.search(name):
        return None
    if re.fullmatch(r"[\d,.\s-]+", name):
        return None
    # A name is a short label, not a sentence.
    if name.count(" ") > 5 or name.endswith("."):
        return None
    return name


def _key_name_candidate(value):
    """Best label in text next to a masked key / key-row markers.

    Handles merged captures such as headers + name before the masked
    key, and name + Created/Limit/usage before the masked key. Only a
    short plausible label is returned; usage/guardrails chrome and
    dates/amounts are cut away, never returned as a name.
    """
    text = " ".join(_MASKED_KEY_RE.sub(
        " ", _mask_keys(value)).split()).strip(" -–—|:·,;")
    if not text:
        return None
    # Remove row metadata wherever capture merged it: headers may
    # precede the label, Created/Limit/usage may follow it.
    head = re.sub(r"[\d.]+%\s*used of\s*(?:\$[\d,.]+|unlimited)"
                  r"(?:\.\s*only credits count toward this)?",
                  " ", text, flags=re.I)
    head = re.sub(r"only credits count toward this", " ", head,
                  flags=re.I)
    head = re.sub(r"-?\$[\d,]+(?:\.\d+)?", " ", head)
    head = _OPENROUTER_DATE_RE.sub(" ", head)
    head = re.sub(r"\b(?:created|last used|expires?|limit|usage|"
                  r"tags?|guardrails?|never|unlimited)\b", " ",
                  head, flags=re.I)
    head = " ".join(head.split()).strip(" -–—|:·,;")
    # Repeatedly drop leading page/table headers.
    changed = True
    while changed:
        changed = False
        stripped = re.sub(
            r"^(?:api keys?|keys?|name|key|created|last used|expires?|"
            r"limit|usage|tags?|guardrails?|settings|openrouter|"
            r"workspaces?|default)\b[:\s-]*", "", head, flags=re.I)
        if stripped != head:
            head, changed = stripped.strip(" -–—|:·,;"), True
    if _plausible_key_name(head):
        return _plausible_key_name(head)
    # Last separator-delimited segment may be the label.
    for part in reversed(re.split(r"\s*[|·•;]\s*", head)):
        if _plausible_key_name(part):
            return _plausible_key_name(part)
    # Longest clean suffix (headers merged before a multi-word name).
    words = head.split()
    best = None
    for size in range(1, min(6, len(words)) + 1):
        cand = " ".join(words[-size:])
        low_words = {w.lower().strip(",:;") for w in cand.split()}
        if low_words & {"settings", "created", "expires", "limit",
                        "usage", "tags", "guardrails", "openrouter",
                        "workspace", "workspaces", "default", "name",
                        "key", "keys", "api", "models", "providers",
                        "activity", "rankings", "chat", "credits",
                        "billing", "account", "profile", "general"}:
            continue
        if _plausible_key_name(cand):
            best = _plausible_key_name(cand)
    return best


def _is_key_chrome_line(line):
    low = " ".join(str(line or "").split()).lower().strip(" :")
    return (not low or low in _OPENROUTER_KEY_CHROME_NAMES or
            bool(_OPENROUTER_KEY_CHROME_RE.search(low)) or
            bool(_OPENROUTER_DATE_RE.fullmatch(low)) or
            bool(re.fullmatch(r"-?\$?-?[\d,]+(?:\.\d+)?%?", low)))


def extract_openrouter_keys(text, rows=None):
    """OpenRouter API keys evidence: key NAMES + masked suffix only.

    v13: the live keys page reached the exact URL/title with ~3.4k
    captured text after a retry, but no evidence was extracted. The
    captured structure separates the label from the masked key with
    Tags/Guardrails/usage lines and merges table headers/row metadata
    into row segments. A label now qualifies when it is in the same
    segment as a masked key, within a few lines of one (skipping only
    chrome), or the leading label of a key row carrying at least two
    row markers (Created/Last used/Limit/usage/Guardrails/expires).
    Usage/guardrails text alone still returns {} and full key values
    are masked before any parsing, so they can never enter evidence.
    """
    body = _mask_keys(text or "")
    clean_rows = [_mask_keys(r) for r in (rows or [])]
    if re.search(r"no (?:api )?keys (?:yet|found|created)|"
                 r"you (?:have|haven't) (?:no|any) (?:api )?keys|"
                 r"create your first (?:api )?key", body, re.I):
        return {"key_names": [], "keys_state": "no API keys yet"}
    names = []

    def add(name, masked=None):
        name = _plausible_key_name(name)
        if not name:
            return False
        masked = " ".join(str(masked or "").split()) or None
        if masked and _FULL_KEY_RE.search(masked):
            masked = "sk-…(masked)"
        label = f"{name} ({masked})" if masked else name
        for i, existing in enumerate(names):
            if existing.split(" (")[0].lower() == name.lower():
                if masked and "(" not in existing:
                    names[i] = label
                return True
        if len(names) < 8:
            names.append(label)
            return True
        return False

    lines = _clean_lines(body)
    # Same-line and near-line masked-key layouts (card or table).
    for i, line in enumerate(lines):
        masked_matches = list(_MASKED_KEY_RE.finditer(line))
        if not masked_matches:
            continue
        masked = masked_matches[0]
        prev_end = 0
        for masked in masked_matches:
            if not add(_key_name_candidate(
                    line[prev_end:masked.start()]), masked.group(0)):
                add(_key_name_candidate(line[masked.end():]),
                    masked.group(0))
            prev_end = masked.end()
        # Label may sit a few lines above, separated only by chrome
        # (Tags / Guardrails / usage / Created date / limit).
        for j in range(i - 1, max(-1, i - 7), -1):
            if _MASKED_KEY_RE.search(lines[j]):
                break
            if _is_key_chrome_line(lines[j]):
                continue
            cand = _key_name_candidate(lines[j])
            if cand:
                add(cand, masked.group(0))
            break
        if len(names) >= 8:
            break

    # Label line followed shortly by key-row markers. This covers
    # captures where the masked value itself is not in innerText
    # (reveal/copy control) but the row label + metadata are.
    if len(names) < 8:
        for i, line in enumerate(lines):
            cand = _key_name_candidate(line)
            if not cand or _is_key_chrome_line(line):
                continue
            window = " ".join(lines[i + 1:i + 6])
            markers = sum(bool(re.search(p, window, re.I)) for p in (
                r"\bcreated\b", r"\blast used\b", r"\blimit\b",
                r"%\s*used|\bused of\b", r"\bguardrails?\b",
                r"\bexpires?\b"))
            if _MASKED_KEY_RE.search(window) or markers >= 2:
                masked = _MASKED_KEY_RE.search(window)
                add(cand, masked.group(0) if masked else None)
            if len(names) >= 8:
                break

    # Structured rows / merged segments.
    for seg in _segments(body, clean_rows):
        row = " ".join(seg.split())
        if len(row) > 700:
            continue
        masked_matches = list(_MASKED_KEY_RE.finditer(row))
        if masked_matches:
            prev_end = 0
            for masked in masked_matches:
                if not add(_key_name_candidate(
                        row[prev_end:masked.start()]),
                        masked.group(0)):
                    add(_key_name_candidate(row[masked.end():]),
                        masked.group(0))
                prev_end = masked.end()
        else:
            markers = sum(bool(re.search(p, row, re.I)) for p in (
                r"\bcreated\b", r"\blast used\b", r"\blimit\b",
                r"%\s*used|\bused of\b", r"\bguardrails?\b",
                r"\bexpires?\b"))
            dated_amount_row = (
                len(row) <= 240 and _OPENROUTER_DATE_RE.search(row) and
                re.search(r"\$[\d,]|\bunlimited\b|\bnever\b", row, re.I))
            if markers >= 2 or dated_amount_row:
                add(_key_name_candidate(row))
        if len(names) >= 8:
            break
    if names:
        return {"key_names": names[:8]}
    return {}


_OPENROUTER_BALANCE_LABELS = (
    (0, "current balance"), (0, "account balance"),
    (0, "credit balance"), (0, "credits balance"),
    (0, "your balance"), (0, "balance remaining"),
    (0, "remaining balance"), (0, "available balance"),
    (0, "balance"),
    (1, "credits remaining"), (1, "remaining credits"),
    (1, "available credits"), (1, "credits available"),
    (2, "account credits"), (2, "current credits"),
    (3, "credits"),
)
_OPENROUTER_AMOUNT_RE = re.compile(
    r"(?P<paren>\(\s*\$?\s*[\d,]+(?:\.\d{1,4})?\s*\))|"
    r"(?P<money>-?\$\s*-?\s*[\d,]+(?:\.\d{1,4})?)|"
    r"(?P<credits>-?[\d,]+(?:\.\d{1,4})?\s+credits?\b)|"
    r"(?P<plain>-?[\d,]+\.\d{1,4}\b)")


def _format_openrouter_amount(raw):
    raw = " ".join(str(raw or "").split())
    negative = raw.startswith("(") or raw.startswith("-") or \
        "$-" in raw.replace(" ", "")
    number = re.search(r"[\d,]+(?:\.\d{1,4})?", raw)
    if not number:
        return None
    value = number.group(0)
    if "$" in raw:
        return f"$-{value}" if negative else f"${value}"
    return f"-{value} credits" if negative else f"{value} credits"


def extract_openrouter_credits(text, rows=None):
    """OpenRouter credits evidence: labelled balance/credits only.

    v13: the live credits page reached the exact URL/title with
    ~3.4k captured text after a retry, but no evidence was extracted.
    Captures may split the label and amount across lines/rows, split
    the $ sign from the number, use a unicode minus, or show the
    amount as credits without a $. Only a balance / remaining /
    available / account-credits label qualifies; buy/pricing/limit/
    used/purchased amounts never count as the balance.
    """
    probes = [_normalize_openrouter_text(text or "")] + \
        [_normalize_openrouter_text(r) for r in (rows or [])]
    found = []  # (priority, order, label, formatted amount)

    def add(priority, label, raw_amount):
        amount = _format_openrouter_amount(raw_amount)
        if not amount:
            return
        # Generic "credits" needs a negative or $-amount right by the
        # label; a bare positive number is too easily a count/price.
        if label == "credits" and not (
                amount.startswith("$-") or amount.startswith("-")):
            return
        item = (priority, len(found), label, amount)
        if not any(f[2] == label and f[3] == amount for f in found):
            found.append(item)

    label_alt = "|".join(
        re.escape(label) for _p, label in sorted(
            _OPENROUTER_BALANCE_LABELS, key=lambda x: -len(x[1])))
    priority_of = {label: p for p, label in _OPENROUTER_BALANCE_LABELS}
    amount_pat = _OPENROUTER_AMOUNT_RE.pattern

    for probe in probes:
        joined = " ".join(probe.split())
        # Label, then amount. Intervening text may carry a date or
        # short qualifier, but never another $ amount or a
        # buy/pricing/limit/used/purchased phrase.
        for m in re.finditer(
                rf"\b({label_alt})\b"
                rf"(?P<between>(?:(?!\$).){{0,60}}?)"
                rf"(?P<amount>{amount_pat})",
                joined, re.I):
            label = m.group(1).lower()
            between = m.group("between").lower()
            if re.search(r"\b(?:buy|purchase|purchased|pricing|price|"
                         r"per token|limit|used|spent|package)\b",
                         between):
                continue
            # A plain decimal far from its label is not evidence.
            if m.group("plain") and len(between.strip(" :")) > 12:
                continue
            if label == "credits" and re.match(
                    r"\s*(?:used|purchased|spent)\b", between):
                continue
            add(priority_of[label], label, m.group("amount"))
        # Amount, then label ("$-0.12 remaining", "-0.12 credits
        # available").
        for m in re.finditer(
                rf"(?P<amount>{amount_pat})\s+"
                r"(?:credits?\s+)?"
                r"(remaining|available|balance)\b", joined, re.I):
            word = m.group(m.lastindex).lower() \
                if m.lastindex else "balance"
            label = {"remaining": "credits remaining",
                     "available": "available credits",
                     "balance": "balance"}[word]
            add(priority_of[label], label, m.group("amount"))
        # Split lines/rows: label line, amount on a nearby line
        # (or the line just above the label).
        lines = _clean_lines(probe)
        for i, line in enumerate(lines):
            low = line.lower()
            if re.search(r"\b(?:buy|purchase|pricing|limit|used|"
                         r"purchased|spent)\b", low) and \
                    "balance" not in low and "remaining" not in low:
                continue
            label_match = None
            for priority, label in _OPENROUTER_BALANCE_LABELS:
                if re.search(rf"\b{re.escape(label)}\b", low):
                    label_match = (priority, label)
                    break
            if not label_match:
                continue
            priority, label = label_match
            nearby = lines[max(0, i - 1):i + 3]
            for near in nearby:
                amount = _OPENROUTER_AMOUNT_RE.search(near)
                if amount and not (
                        amount.group("plain") and near is not line and
                        len(near.strip()) > 24):
                    add(priority, label, amount.group(0))
                    break
    if not found:
        return {}
    found.sort(key=lambda f: (f[0], f[1]))
    amounts = []
    seen_amounts = set()
    for _priority, _order, label, amount in found:
        if amount in seen_amounts and amounts:
            continue  # same balance under two labels: report once
        seen_amounts.add(amount)
        amounts.append(f"{label} {amount}")
        if len(amounts) >= 4:
            break
    return {"balance": found[0][3], "credit_amounts": amounts}


_GITHUB_RESERVED_OWNERS = {
    "search", "login", "logout", "join", "features", "pricing", "about",
    "open-source", "resources", "enterprise", "solutions", "topics",
    "collections", "trending", "explore", "marketplace", "sponsors",
    "settings", "notifications", "orgs", "users", "apps", "codespaces",
    "security", "team", "customer-stories", "readme", "events",
    "community", "partners", "support", "contact", "legal", "site",
    "account", "new", "import", "stars", "watching", "issues", "pulls",
}
_GITHUB_NAV_SECOND = {
    "sponsors", "articles", "startups", "industry", "executive-insights",
    "security", "actions", "packages", "codespaces", "copilot",
    "discussions", "projects", "insights", "settings",
}


def _is_real_repo(full):
    owner, _, repo = (full or "").partition("/")
    return bool(owner and repo) and \
        owner.lower() not in _GITHUB_RESERVED_OWNERS and \
        repo.lower() not in _GITHUB_NAV_SECOND and \
        not repo.lower().endswith((".png", ".jpg", ".svg", ".css", ".js"))


def extract_github_repo(page, route=None):
    """GitHub repo evidence: owner/name, description, stars/forks, README."""
    text = page.get("text", "") if isinstance(page, dict) else ""
    title = page.get("title", "") if isinstance(page, dict) else ""
    route = route or {}
    full = None
    for probe in (route.get("query") or "", route.get("url") or "",
                  title, text[:2000]):
        m = re.search(r"(?:github\.com/)?([A-Za-z0-9_.-]+/"
                      r"[A-Za-z0-9_.-]+)", probe or "")
        if m and _is_real_repo(m.group(1)):
            full = m.group(1)
            break
    if not full:
        return {}
    out = {"repo": full}
    m = re.search(re.escape(full) + r"\s*[:\-–—]\s*([^·|\n]{4,160})",
                  title + " " + text[:3000])
    if m:
        out["repo_description"] = " ".join(m.group(1).split())[:160]
    for key, pattern in (
            ("stars", r"([\d,]+(?:\.\d+)?[kKmM]?)\s+stars?\b"),
            ("stars", r"\bstar\s+([\d,]+(?:\.\d+)?[kKmM]?)\b"),
            ("forks", r"([\d,]+(?:\.\d+)?[kKmM]?)\s+forks?\b"),
            ("forks", r"\bfork\s+([\d,]+(?:\.\d+)?[kKmM]?)\b")):
        if key not in out:
            m = re.search(pattern, text, re.I)
            if m:
                out[key] = m.group(1)
    # README heading: first h1/h2 element text that is not nav chrome,
    # else the line after a README marker in captured text.
    if isinstance(page, dict):
        for el in page.get("elements", []):
            if el.get("tag") in ("h1", "h2"):
                heading = " ".join((el.get("text") or "").split())
                if heading and len(heading) <= 120 and \
                        heading.lower() not in (
                            "navigation menu", "readme", full.lower()):
                    out["readme_heading"] = heading
                    break
    if "readme_heading" not in out:
        m = re.search(r"\bREADME(?:\.md)?\b\s+([A-Z][^.\n]{3,100})", text)
        if m:
            out["readme_heading"] = " ".join(m.group(1).split())[:120]
    # Repo name alone from the URL is routing, not evidence: require at
    # least one captured page fact beside it.
    if len(out) < 2 and not re.search(
            r"readme|releases?|stars?|forks?|about", text, re.I):
        return {}
    return out


# --- app v7: poll for the route's read target, not generic text ----------
_ROUTE_URL_PATTERNS = [
    ("x_mentions", r"x\.com/notifications/mentions\b"),
    ("x_notifications", r"x\.com/notifications/?(?:\?|$)"),
    ("x_followers", r"x\.com/AKhodadad/followers\b"),
    ("x_profile", r"x\.com/AKhodadad/?(?:\?|$)"),
    ("x_search", r"x\.com/search\b"),
    ("facebook_subscriptions",
     r"facebook\.com/professional_dashboard/monetization/subscriptions"),
    ("facebook_monetization",
     r"facebook\.com/professional_dashboard/monetization/?(?:\?|$)"),
    ("gmail_filters", r"mail\.google\.com/mail/u/0/#settings/filters"),
    ("gmail_search", r"mail\.google\.com/mail/u/0/#search/"),
    ("gmail_inbox", r"mail\.google\.com/mail/u/0/#inbox"),
    ("sam_entities", r"sam\.gov/workspace/em/entities"),
    ("openrouter_keys",
     r"openrouter\.ai/(?:settings/keys|workspaces/[^/]+/keys)\b"),
    ("openrouter_credits",
     r"openrouter\.ai/(?:settings/credits|workspaces/[^/]+/credits)\b"),
    ("github_search", r"github\.com/search\b"),
    ("github_mlx_lm", r"github\.com/ml-explore/mlx-lm\b"),
]


_REGISTRY_CACHE = None


def _registry_routes():
    """Registry routes (for v10 generic evidence keywords), cached."""
    global _REGISTRY_CACHE
    if _REGISTRY_CACHE is None:
        try:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "registry.json")
            with open(path) as f:
                _REGISTRY_CACHE = json.load(f).get("routes", [])
        except (OSError, ValueError):
            _REGISTRY_CACHE = []
    return _REGISTRY_CACHE


def _route_by_id(route_id):
    return next((r for r in _registry_routes()
                 if r.get("id") == route_id), None)


def route_id_for_url(url):
    """Registry route id inferred from a URL, or None."""
    for route_id, pattern in _ROUTE_URL_PATTERNS:
        if re.search(pattern, url or "", re.I):
            return route_id
    for route in _registry_routes():
        pat = (route.get("verify") or {}).get("url_regex")
        if pat and re.search(pat, url or "", re.I):
            return route.get("id")
    return None


_GENERIC_CHROME_RE = re.compile(
    r"sign in|log in|password|captcha|two.factor|verification code|"
    r"forgot|create account|accept cookies|cookie", re.I)


def extract_generic_evidence(text, rows=None, keywords=None, title=""):
    """v10 expansion evidence: title + substantive key-text lines.

    A line counts only if it contains a route evidence keyword AND is
    substantive (several words or a number/amount), and is not login/
    cookie chrome. Title alone never counts. Key values are masked.
    """
    kws = [k.lower() for k in (keywords or []) if k]
    if not kws:
        return {}
    hits = []
    for seg in _segments(text, rows):
        seg = " ".join(str(seg or "").split())
        low = seg.lower()
        if not (12 <= len(seg) <= 300) or _GENERIC_CHROME_RE.search(seg):
            continue
        if not any(k in low for k in kws):
            continue
        if len(seg.split()) < 3 and not re.search(r"[\d$]", seg):
            continue
        seg = _mask_keys(seg)
        if seg not in hits:
            hits.append(seg)
        if len(hits) >= 3:
            break
    if not hits:
        return {}
    out = {"page_evidence": hits}
    if title:
        out["page_title"] = " ".join(str(title).split())[:160]
    return out


def route_evidence_ready(route_or_url, text, rows=None):
    """True only when the route's READ TARGET is in the captured text.

    v7 polling rule: generic meaningful text (nav, titles, the word
    "entities"/"subscriptions", an owner handle) must NOT stop polling
    early. Live batch stopped at 3.6s on x_notifications (body 6010),
    2.7s on mentions, 6.3s on facebook_subscriptions and 4.5s on
    gmail_filters, all request_mapping with no read-target evidence.
    Unknown routes return False here; the driver falls back to its
    generic meaningful-text check for them.
    """
    if isinstance(route_or_url, dict):
        route_id = route_or_url.get("id") or route_id_for_url(
            route_or_url.get("url", ""))
    else:
        route_id = route_id_for_url(route_or_url or "")
    body = text or ""
    low = body.lower()
    if route_id == "x_notifications":
        return bool(extract_x_notifications(body, rows))
    if route_id == "x_mentions":
        return bool(extract_x_notifications(body, rows, mentions=True))
    if route_id == "x_followers":
        return bool(_x_handles(body)) or bool(
            re.search(r"no followers|doesn'?t have any followers", low))
    if route_id == "x_profile":
        return bool(re.search(r"[\d,]+\s+Followers\b", body) and
                    re.search(r"[\d,]+\s+Following\b", body))
    if route_id in ("facebook_subscriptions", "facebook_monetization"):
        return bool(extract_facebook_subscriptions(body, rows)) or bool(
            route_id == "facebook_monetization" and re.search(
                r"monetization (?:status|is)|earnings|payouts?", low) and
            re.search(r"available to set up|active|eligible|set up", low))
    if route_id == "gmail_filters":
        return bool(extract_gmail_filters(body, rows))
    if route_id == "gmail_search":
        return bool(re.search(
            r"no messages? (?:matched|found)|"
            r"\d+\s*[–—-]\s*\d+\s+of\s+(?:many\b|[\d,]+)", low))
    if route_id == "gmail_inbox":
        return bool(extract_gmail_inbox(body, rows))
    if route_id == "sam_entities":
        return bool(extract_sam_entities(body, rows))
    if route_id == "openrouter_keys":
        return bool(extract_openrouter_keys(body, rows))
    if route_id == "openrouter_credits":
        return bool(extract_openrouter_credits(body, rows))
    if route_id in ("github_mlx_lm", "github_repo"):
        return bool(re.search(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", body)
                    and re.search(r"releases?|readme|stars?|forks?|about",
                                  low))
    if route_id == "x_search":
        return bool(_x_handles(body)) or "no results for" in low
    if route_id == "github_search":
        return bool(re.search(r"[\d,]+\s+results?\b", low) or
                    "couldn't find any repositories" in low or
                    "couldn’t find any repositories" in low)
    # v10 expansion routes/templates: generic keyword evidence.
    route = route_or_url if isinstance(route_or_url, dict) else \
        _route_by_id(route_id)
    if route and route.get("evidence_keywords"):
        return bool(extract_generic_evidence(
            body, rows, route["evidence_keywords"]))
    if route_id in _V10_TEMPLATE_IDS:
        return bool(extract_template_evidence(body, rows, route_id))
    return False


_V10_TEMPLATE_IDS = {
    "wikipedia_search", "wordpress_search", "joomla_extensions_search",
    "instagram_profile", "instagram_search", "threads_profile",
    "threads_search", "tiktok_profile", "tiktok_search",
    "huggingface_models_search"}


def extract_template_evidence(text, rows=None, route_id="", query=""):
    """Evidence for v10 search/profile templates from captured text."""
    segs = []
    q_tokens = [t for t in re.findall(r"[a-z0-9]+", (query or "").lower())
                if len(t) > 2]
    for seg in _segments(text, rows):
        seg = " ".join(str(seg or "").split())
        low = seg.lower()
        if not (12 <= len(seg) <= 300) or _GENERIC_CHROME_RE.search(seg):
            continue
        profile_hit = route_id.endswith("_profile") and re.search(
            r"followers?|following|posts?|videos?|likes?", low)
        search_hit = route_id.endswith("_search") and (
            "results" in low or
            (q_tokens and any(t in low for t in q_tokens)))
        if profile_hit or search_hit:
            seg = _mask_keys(seg)
            if seg not in segs:
                segs.append(seg)
        if len(segs) >= 3:
            break
    if re.search(r"no results|no accounts|not found", (text or "").lower()):
        return {"search_state": "no results shown for the search"}
    return {"search_results": segs} if segs else {}


_HANDOFF_STOP_STATES = {"login_wall", "captcha", "two_factor",
                        "blocked_rate_limit"}


def polling_should_stop(requested_url, current_url, text, rows=None):
    """(stop, reason): read-target evidence, or a human-handoff page.

    Login/CAPTCHA/2FA/rate-limit and 404 stop polling immediately
    (hand back, zero retries). Anything else keeps polling until the
    route's read target appears or the evidence wait expires.
    """
    state = detect_handoff_state(current_url or requested_url, text or "")
    if state is not None and state.value in _HANDOFF_STOP_STATES:
        return True, f"handoff:{state.value}"
    if re.search(r"\b404\b|page not found", text or "", re.I):
        return True, "not_found"
    if route_evidence_ready(requested_url, text, rows):
        return True, "route_evidence"
    return False, ""



def extract_search_evidence(page, route=None):
    """Evidence for dynamic search routes, only from captured page content."""
    text = page.get("text", "")
    low = text.lower()
    route_id = (route or {}).get("id", "")
    out = {}
    if route_id == "gmail_search":
        if re.search(r"no messages? (?:matched|found)|no results? found|"
                     r"your search .* did not match", low):
            out["search_state"] = "no Gmail messages matched the search"
            out["search_count"] = 0
        # Range evidence, including Gmail's uncounted total (app v6):
        # "1-25 of many" (en dash) is real evidence; never invent a
        # numeric total from it. The range may live only in an
        # aria-label, so scan element aria-labels as well as text.
        aria_texts = [" ".join((el.get("attrs", {}).get("aria-label")
                                or "").split())
                      for el in page.get("elements", [])]
        range_m = None
        for probe in [text] + aria_texts:
            range_m = re.search(
                r"\b(\d+)\s*[\u2013\u2014-]\s*(\d+)\s+of\s+"
                r"(many\b|[\d,]+)", probe, re.I)
            if range_m:
                break
        if range_m:
            total = range_m.group(3)
            out["search_range"] = (
                f"{range_m.group(1)}\u2013{range_m.group(2)} of {total}")
            if total.lower() == "many":
                out["search_state"] = (
                    f"Gmail shows {out['search_range']} conversations "
                    "(total not counted by Gmail)")
            elif "search_count" not in out:
                out["search_count"] = int(total.replace(",", ""))
        if "search_count" not in out and not range_m:
            m = re.search(
                r"\b([\d,]+)\s+(?:conversations?|messages?|results?)\b",
                text, re.I)
            if m:
                out["search_count"] = int(m.group(1).replace(",", ""))
        # First result rows: structured rows captured by the driver
        # (DOM textContent / aria-labels, app v6), then parsed
        # tr/[role=row] elements (text and/or aria-label), then
        # row lines in the merged captured text. The query text alone
        # (search box) never counts as a result row.
        query = " ".join(((route or {}).get("query") or "").split())
        query_bare = re.sub(r"^(?:to|from|subject):\((.*)\)$", r"\1",
                            query).strip(' "')
        chrome = {"select all", "primary", "inbox", "compose",
                  "search mail", "loading", "gmail loading"}

        def _is_result_row(row):
            row = " ".join((row or "").split())
            low_row = row.lower()
            if not (8 <= len(row) <= 300) or low_row in chrome:
                return False
            if query and (query.lower() in low_row
                          or low_row == query_bare.lower()):
                return False
            if "search mail" in low_row:
                return False
            if re.search(r"\d+\s*[\u2013\u2014-]\s*\d+\s+of\s+"
                         r"(?:many\b|[\d,]+)", row, re.I):
                return False
            return True

        rows = []

        def _add_row(row):
            row = " ".join((row or "").split())
            if _is_result_row(row) and row not in rows:
                rows.append(row)

        for row in page.get("rows") or []:
            _add_row(row)
        for el in page.get("elements", []):
            if el.get("tag") == "tr" or \
                    el.get("attrs", {}).get("role") == "row":
                row = " ".join((el.get("text") or "").split())
                aria = " ".join((el.get("attrs", {}).get("aria-label")
                                 or "").split())
                if aria and aria not in row:
                    row = (row + " " + aria).strip()
                _add_row(row)
        if not rows:
            for line in (page.get("text") or "").splitlines():
                _add_row(line)
        if rows:
            out["first_results"] = rows[:5]
            if "search_count" not in out and not range_m:
                out["search_count"] = len(rows)
    elif route_id == "x_search":
        handles = []
        for h in re.findall(r"@([A-Za-z0-9_]{1,30})\b", text):
            label = "@" + h
            if h.lower() != "akhodadad" and label not in handles:
                handles.append(label)
        if handles:
            out["first_results"] = handles[:8]
        if re.search(r"no results for", low):
            out["search_state"] = "no X results for the search"
            out["search_count"] = 0
    elif route_id == "github_search":
        # Real result repos only (v9): live search returned nav links
        # (open-source/sponsors, resources/articles, enterprise/startups,
        # solutions/industry...) as "first repositories". Reserved
        # owners/nav second segments never count, and a candidate needs
        # result context: its own name in the link text, or stars /
        # language / Updated nearby in the captured rows/text.
        repos = []
        context = " ".join(page.get("rows") or []) + " " + text
        for el in page.get("elements", []):
            href = el.get("attrs", {}).get("href", "")
            m = re.match(r"^(?:https://github\.com)?/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/?$", href)
            if not m or not _is_real_repo(m.group(1)) \
                    or m.group(1) in repos:
                continue
            link_text = " ".join((el.get("text") or "").split())
            near = ""
            idx = context.find(m.group(1))
            if idx >= 0:
                near = context[idx:idx + 320]
            if m.group(1) in link_text or re.search(
                    r"stars?|forks?|updated|python|javascript|typescript|"
                    r"rust|go\b|java\b|c\+\+", near, re.I):
                repos.append(m.group(1))
        if not repos:
            for seg in _segments(text, page.get("rows")):
                for name in re.findall(
                        r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\b", seg):
                    if _is_real_repo(name) and name not in repos and \
                            re.search(r"stars?|forks?|updated|python|"
                                      r"javascript|typescript|rust",
                                      seg, re.I):
                        repos.append(name)
        if repos:
            out["first_repositories"] = repos[:5]
        m = re.search(r"\b([\d,]+)\s+results?\b", text, re.I)
        if m:
            out["search_count"] = int(m.group(1).replace(",", ""))
        if re.search(r"we couldn'?t find any repositories|no results", low):
            out["search_state"] = "no GitHub repositories matched the search"
            out["search_count"] = 0
    return out


def _page_rows(page):
    """Structured rows/snippets + cell element texts from a parsed page."""
    rows = list(page.get("rows") or []) + list(page.get("snippets") or [])
    for el in page.get("elements", []):
        attrs = el.get("attrs", {})
        if attrs.get("data-testid") in ("cellInnerDiv", "UserCell") or \
                el.get("tag") in ("article", "tr") or \
                attrs.get("role") in ("row", "article", "listitem"):
            text = " ".join((el.get("text") or "").split())
            aria = " ".join((attrs.get("aria-label") or "").split())
            if aria and aria not in text:
                text = (text + " " + aria).strip()
            if text and text not in rows:
                rows.append(text)
    return rows


def extract_evidence_from_page(page, route=None):
    """Pull read-target evidence from a parsed page. Only what is really there."""
    text = page["text"]
    route_id = (route or {}).get("id", "")
    rows = _page_rows(page)
    out = {}
    # "6,277 Followers" (X profile) and "1,284 followers" (GitHub) both
    # count, but only where counts are the read target: sidebar counts
    # on notifications/SAM/Facebook pages are not that route's evidence.
    if route_id in ("", "x_profile", "x_followers", "github_mlx_lm",
                    "github_repo", "github_search"):
        m = re.search(r"([\d,]+)\s+Followers\b", text) or \
            re.search(r"([\d,]+)\s+followers\b", text)
        if m:
            out["followers"] = m.group(1)
        m = re.search(r"([\d,]+)\s+Following\b", text) or \
            re.search(r"([\d,]+)\s+following\b", text)
        if m:
            out["following"] = m.group(1)
    low = text.lower()
    # v7 route read-target extractors.
    if route_id == "x_notifications":
        out.update(extract_x_notifications(text, rows))
    elif route_id == "x_mentions":
        out.update(extract_x_notifications(text, rows, mentions=True))
    elif route_id == "sam_entities":
        out.update(extract_sam_entities(text, rows))
    if route_id in ("", "facebook_subscriptions", "facebook_monetization"):
        out.update(extract_facebook_subscriptions(text, rows))
    # Follower list names from data-testid elements, when present.
    names = [el["text"] for el in find_elements(page, testid="follower-handle") if el["text"]]
    if names:
        out["first_followers"] = names[:5]
    # Gmail filters (child-frame text merged by the driver, v4; v7 rows).
    if route_id == "gmail_filters" or \
            "following filters are applied" in low or \
            _GMAIL_FILTER_RE.search(text):
        out.update(extract_gmail_filters(text, rows))
    # v9 benchmark-inconclusive routes.
    if route_id == "gmail_inbox":
        out.update(extract_gmail_inbox(text, rows, page.get("title", "")))
    elif route_id == "openrouter_keys":
        out.update(extract_openrouter_keys(text, rows))
    elif route_id == "openrouter_credits":
        out.update(extract_openrouter_credits(text, rows))
    elif route_id in ("github_mlx_lm", "github_repo"):
        out.update(extract_github_repo(page, route))
    if route and route.get("template") and route_id != "github_repo":
        out.update(extract_search_evidence(page, route))
        if route_id in _V10_TEMPLATE_IDS and not any(
                k in out for k in ("first_results", "search_count",
                                   "search_state", "first_repositories")):
            out.update(extract_template_evidence(
                text, rows, route_id, route.get("query", "")))
        if route.get("query"):
            out["query"] = route["query"]
    # v10 expansion: generic title+key-text evidence when no specific
    # extractor produced real evidence for this route.
    if route and route.get("evidence_keywords"):
        real = {k: v for k, v in out.items()
                if k not in ("read_target", "note", "query") and v}
        if not real:
            out.update(extract_generic_evidence(
                text, rows, route["evidence_keywords"],
                page.get("title", "")))
    if route and route.get("read_target"):
        out["read_target"] = route["read_target"]
    if not out.get("followers") and route and route.get("id") == "x_followers":
        out["note"] = "followers list page shows no count; use x_profile for count"
    return out


def done_with_evidence(evidence, summary="read complete"):
    """Return a done action only when real evidence exists; else reject."""
    real = {k: v for k, v in (evidence or {}).items()
            if k not in ("read_target", "note", "query", "page_title")
            and v not in (None, "", [])}
    if not real:
        return {"action": "request_mapping",
                "reason": "done rejected: no evidence found in captured page; do not guess"}
    parts = evidence_summary_parts(real)
    return {"action": "done", "summary": summary,
            "evidence": "; ".join(parts) or str(real)}


def evidence_summary_parts(evidence):
    """Human summary fragments for extracted evidence, route target first."""
    real = {k: v for k, v in (evidence or {}).items()
            if k not in ("read_target", "note", "query")
            and v not in (None, "", [])}
    parts = []
    if "first_notifications" in real:
        parts.append("first notifications: " +
                     "; ".join(real["first_notifications"][:3]))
    if "first_mentions" in real:
        parts.append("first mentions: " +
                     "; ".join(real["first_mentions"][:3]))
    if "notifications_state" in real:
        parts.append(real["notifications_state"])
    if "mentions_state" in real:
        parts.append(real["mentions_state"])
    if "sam_entity_name" in real or "sam_status" in real or \
            "sam_uei" in real:
        sam = []
        if "sam_entity_name" in real:
            sam.append(real["sam_entity_name"])
        if "sam_status" in real:
            sam.append(f"status {real['sam_status']}")
        if "sam_uei" in real:
            sam.append(f"UEI {real['sam_uei']}")
        if "sam_cage" in real:
            sam.append(f"CAGE {real['sam_cage']}")
        parts.append("SAM entity: " + ", ".join(sam))
    if "sam_state" in real:
        parts.append(real["sam_state"])
    if "followers" in real:
        parts.append(f"{real['followers']} Followers")
    if "following" in real:
        parts.append(f"{real['following']} Following")
    if "subscriptions_state" in real:
        parts.append(f"subscriptions: {real['subscriptions_state']}")
    if "first_followers" in real:
        parts.append("first followers: " + ", ".join(real["first_followers"]))
    if "filter_count" in real:
        parts.append(f"{real['filter_count']} Gmail filters")
    if "first_filters" in real:
        parts.append("first filters: " + "; ".join(real["first_filters"][:3]))
    if "filters_state" in real:
        parts.append(real["filters_state"])
    if "search_count" in real:
        parts.append(f"{real['search_count']} search results")
    if "search_range" in real:
        parts.append(f"Gmail results {real['search_range']}")
    if "search_state" in real:
        parts.append(real["search_state"])
    if "first_results" in real:
        parts.append("first results: " + "; ".join(real["first_results"][:3]))
    if "first_repositories" in real:
        parts.append("first repositories: " +
                     ", ".join(real["first_repositories"][:5]))
    if "inbox_count" in real:
        parts.append(f"inbox {real['inbox_count']:,}")
    if "inbox_state" in real:
        parts.append(real["inbox_state"])
    if "key_names" in real:
        parts.append("API keys: " +
                     (", ".join(real["key_names"][:5]) or "none"))
    if "keys_state" in real:
        parts.append(real["keys_state"])
    if "balance" in real:
        parts.append(f"OpenRouter balance {real['balance']}")
    if "credit_amounts" in real:
        parts.append("credits: " + "; ".join(real["credit_amounts"][:4]))
    if "page_evidence" in real:
        title = real.get("page_title")
        parts.append(((title + ": ") if title else "") +
                     "; ".join(real["page_evidence"][:3]))
    if "search_results" in real:
        parts.append("results: " + "; ".join(real["search_results"][:3]))
    if "repo" in real:
        repo = real["repo"]
        if "repo_description" in real:
            repo += f": {real['repo_description']}"
        extra = []
        if "stars" in real:
            extra.append(f"{real['stars']} stars")
        if "forks" in real:
            extra.append(f"{real['forks']} forks")
        if "readme_heading" in real:
            extra.append(f"README: {real['readme_heading']}")
        parts.append("repo " + repo +
                     (f" ({'; '.join(extra)})" if extra else ""))
    return parts


def check_captured_page(content, url="", route=None, page_label="this page"):
    """Full offline check of a saved page: handoff first, then evidence.

    Login/CAPTCHA/2FA/paywall/permission/rate-limit -> human handoff, stop.
    Otherwise extract evidence and finish only with evidence.
    """
    page = parse_page(content)
    state = detect_handoff_state(url, page["text"])
    if state is not None:
        return {"action": "request_mapping", "handoff_state": state.value,
                "user_message": format_handoff_message(state, page_label),
                "must_never_enter_passwords_or_codes": True}
    if re.search(r"\b404\b|page not found", page["text"], re.I):
        return {"action": "request_mapping",
                "reason": "captured page is a not-found page; route needs re-mapping"}
    evidence = extract_evidence_from_page(page, route)
    result = done_with_evidence(evidence)
    result["title"] = page["title"]
    result["extracted"] = evidence
    return result
