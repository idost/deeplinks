#!/usr/bin/env python3
"""DeepLinks executor v2: direct deepest link first. No homepage, no search, no menu loop.

v2 merges Phase 6 handoff safety (handoff.py: login/CAPTCHA/2FA human
 handoff, bare-yes approval rejection, never enter passwords/codes) and
Phase 1 capture/evidence (capture.py, stdlib html.parser only, no
BeautifulSoup, no pip install). Phase 5 benchmark/ is held out: NEVER
train on it. registry_unverified.json (Phase 2) is INACTIVE, not loaded.

Why this exists: the browser extension fed the small local model 10-13k tokens of
page/history context every step, so it browsed from home and looped. This executor
does the opposite:
  1. Registry first (closed world): rank routes, mask home/root when a deeper
     exact route matches.
  2. Fresh SHORT prompt every step (~200 tokens): task + top-3 candidates only.
  3. One JSON action from the local MLX server, validated against the registry.
  4. Deterministic fallback: if the model answers home/search/invalid JSON, the
     executor uses the top-ranked registry route instead. Direct approach is
     guaranteed by code, not hoped for from the model.
  5. Approval gates: pay/send/delete/submit/create are never executed here;
     navigation to the exact settings page is safe, the change itself needs
     explicit approval (--approve only records that approval was given).

Usage:
  python3 deeplinks.py "check my new followers"          # print action only
  python3 deeplinks.py "check my new followers" --open   # print + open URL
  python3 deeplinks.py "who are you" --mock              # offline, no server
  python3 deeplinks.py --verify-url https://x.com/AKhodadad/followers --route x_followers
  python3 deeplinks.py --read-file page.html --route x_profile  # evidence or handoff
  python3 deeplinks.py --check-approval "yes" --approve-action "turn off subscriptions" --approve-destination "Facebook subscriptions page"
  python3 deeplinks.py "check my new followers" --live --driver cdp --mock
  python3 deeplinks.py "how many followers do I have" --live --driver chrome --mock
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY_PATH = os.path.join(HERE, "registry.json")
SERVER = os.environ.get("DEEPLINKS_SERVER", "http://127.0.0.1:8080/v1")
MODEL = os.environ.get("DEEPLINKS_MODEL", "default_model")
ACTIONS = {"navigate", "interact", "done", "request_mapping"}
GATED_WORDS = ["pay", "send", "delete", "submit", "purchase", "buy", "transfer", "create filter", "trash"]
HOME_WORDS = ["home", "timeline", "feed", "inbox"]
IDENTITY_Q = ["who are you", "what is your purpose", "why do you exist", "main quality", "what are you"]
IDENTITY_ANSWER = {
    "action": "done",
    "summary": "DeepLinks: deepest exact target, one JSON, never home/guess/hallucinate",
    "evidence": "Identity: DeepLinks. Purpose: jump straight to the deepest exact route/tab/element/form/state, read/act with evidence. Main quality: precision, one JSON only, never home/root/wrong tab if deeper exists, never guess URL/selector/data, approval before pay/send/delete/submit, request_mapping when unmapped.",
}


def load_registry(path=REGISTRY_PATH):
    with open(path) as f:
        return json.load(f)["routes"]


def rank(request, routes, top=3):
    """Score routes by intent-phrase match; depth breaks ties. Home masked
    unless the user explicitly asked for home/feed/timeline/inbox AND no
    deeper route matched."""
    req = " " + request.lower().strip() + " "
    scored = []
    for r in routes:
        score = 0
        for intent in r["intents"]:
            if intent in req:
                score += 10 + len(intent.split())  # longer phrase = more exact
        # single-word overlap as weak signal: meaningful words only, and a
        # route needs a phrase match or >=2 meaningful overlaps to qualify
        stop = {"my", "me", "the", "a", "to", "do", "i", "for", "on", "of", "how", "many"}
        words = {w for w in re.findall(r"[a-z0-9.-]+", req) if w not in stop and len(w) > 2}
        overlap = set()
        for intent in r["intents"]:
            overlap |= words & {w for w in intent.split() if w not in stop}
        if score == 0 and len(overlap) >= 2:
            score = len(overlap)
        if score:
            scored.append((score + r["depth"], r))
    scored.sort(key=lambda t: -t[0])
    deeper = [r for _, r in scored if not r["home"]]
    explicit_home = any(w in req for w in HOME_WORDS)
    if deeper and not explicit_home:
        chosen = deeper
    elif deeper and explicit_home:
        # explicit home word but a deeper exact route also matched strongly:
        # keep deeper first unless top hit is the home route itself
        chosen = [r for _, r in scored]
    else:
        chosen = [r for _, r in scored]
    return chosen[:top]



# --- Dynamic deep-link templates (app v5) ---------------------------------
# The executor, never the model, builds these URLs from a small allowlist of
# templates. A generated route is added to the closed-world candidate list;
# validation still requires the model's navigate URL to match a candidate
# exactly, so an invented/variant URL is rejected to deterministic fallback.
TEMPLATE_DEFS = {
    "gmail_search": {"host": "mail.google.com", "path": "/mail/u/0/",
                     "fragment_prefix": "search/"},
    "x_search": {"host": "x.com", "path": "/search", "query_param": "q"},
    "github_search": {"host": "github.com", "path": "/search",
                      "query_param": "q", "fixed_query": {"type": "repositories"}},
    "github_repo": {"host": "github.com", "path": "/{owner}/{repo}"},
    # v10 expansion templates: exact known search/profile URL shapes only,
    # verified:false until live evidence. Executor builds + validates them.
    "wikipedia_search": {"host": "en.wikipedia.org", "path": "/w/index.php",
                         "query_param": "search"},
    "wordpress_search": {"host": "wordpress.com", "path": "/read/search",
                         "query_param": "q"},
    "joomla_extensions_search": {"host": "extensions.joomla.org",
                                 "path": "/search/", "query_param": "q"},
    "instagram_profile": {"host": "www.instagram.com",
                          "path": "/{username}/", "profile": True},
    "instagram_search": {"host": "www.instagram.com",
                         "path": "/explore/search/keyword/",
                         "query_param": "q"},
    "threads_profile": {"host": "www.threads.net",
                        "path": "/@{username}", "profile": True},
    "threads_search": {"host": "www.threads.net", "path": "/search",
                       "query_param": "q"},
    "tiktok_profile": {"host": "www.tiktok.com",
                       "path": "/@{username}", "profile": True},
    "tiktok_search": {"host": "www.tiktok.com", "path": "/search",
                      "query_param": "q"},
    "huggingface_models_search": {"host": "huggingface.co",
                                  "path": "/models",
                                  "query_param": "search"},
}
_CHANGE_START = re.compile(
    r"^\s*(send|delete|trash|pay|submit|create|cancel|renew|upgrade|"
    r"turn off|turn on)\b", re.I)


def load_templates(path=REGISTRY_PATH):
    with open(path) as f:
        return json.load(f).get("templates", [])


def _clean_value(value, max_len=120):
    """Sanitize a user-supplied search value. No URLs, controls, quotes or
    operator punctuation can smuggle a different query/URL through."""
    v = " ".join(str(value or "").strip().strip("\"'“”").split())
    v = v.rstrip(".!?")
    if not v or len(v) > max_len or "://" in v or "\\" in v:
        return None
    if any(ord(c) < 32 for c in v):
        return None
    v = re.sub(r"[()\":;<>|]", " ", v)
    v = " ".join(v.split()).strip(" ,")
    return v or None


def _template_route(route_id, url, query, read_target):
    return {"id": route_id, "depth": 3, "home": False, "intents": [],
            "url": url, "read_target": read_target, "template": route_id,
            "query": query,
            "verify": {"dom_selector": None,
                       "url_regex": "^" + re.escape(url) + "$",
                       "verified": False}}


def dynamic_candidates(request):
    """Parse simple search requests into at most one validated template route."""
    req = " ".join((request or "").strip().split())
    if not req or _CHANGE_START.search(req):
        return []
    # GitHub exact repo: open github repo owner/name
    m = re.search(r"\bgithub\s+(?:repo|repository)\s+"
                  r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\s*$", req, re.I)
    if m and ".." not in m.group(0):
        owner, repo = m.group(1), m.group(2).rstrip(".")
        url = f"https://github.com/{owner}/{repo}"
        return [_template_route("github_repo", url, f"{owner}/{repo}",
                                "repository title/description")]
    # GitHub repository search (only when GitHub/repos are explicit).
    m = re.search(r"^(?:search|find|list|show)\s+(?:github\s+)?"
                  r"(?:repos?|repositories)\s+(?:for|about|named)?\s*(.+)$", req, re.I) or \
        re.search(r"^(?:search\s+github|github\s+search)\s+(?:for\s+)?(.+)$", req, re.I)
    if m:
        q = _clean_value(m.group(1))
        if q:
            url = ("https://github.com/search?q=" +
                   urllib.parse.quote_plus(q) + "&type=repositories")
            return [_template_route("github_search", url, q,
                                    "GitHub repository search results")]
    # X/Twitter search.
    m = re.search(r"^(?:search\s+(?:x|twitter)|(?:x|twitter)\s+search)\s+"
                  r"(?:for\s+)?(.+)$", req, re.I) or \
        re.search(r"^(?:find|show|list|search)\s+(?:posts?|tweets?)\s+"
                  r"(?:about|for)\s+(.+?)\s+on\s+(?:x|twitter)$", req, re.I)
    if m:
        q = _clean_value(m.group(1))
        if q:
            url = ("https://x.com/search?q=" + urllib.parse.quote_plus(q) +
                   "&src=typed_query&f=live")
            return [_template_route("x_search", url, q,
                                    "X search result handles/post text")]
    # v10 social profile templates: instagram/threads/tiktok @username.
    m = re.search(r"^(?:open|show|check)?\s*(instagram|threads|tiktok)"
                  r"\s+(?:profile\s+)?@?([A-Za-z0-9_.]{1,30})\s*$",
                  req, re.I) or re.search(
        r"^(?:open|show|check)?\s*@?([A-Za-z0-9_.]{1,30})\s+on\s+"
        r"(instagram|threads|tiktok)\s*$", req, re.I)
    if m:
        if m.lastindex == 2 and m.group(1).lower() in (
                "instagram", "threads", "tiktok"):
            site, user = m.group(1).lower(), m.group(2)
        else:
            user, site = m.group(1), m.group(2).lower()
        if user.lower() not in ("profile", "search", "explore"):
            hosts = {"instagram": "https://www.instagram.com/{}/",
                     "threads": "https://www.threads.net/@{}",
                     "tiktok": "https://www.tiktok.com/@{}"}
            return [_template_route(
                f"{site}_profile", hosts[site].format(user), user,
                f"{site.title()} profile name/posts/follower counts")]
    # v10 search templates: wikipedia/wordpress/joomla/instagram/
    # threads/tiktok/hugging face models.
    m = re.search(
        r"^(?:search\s+)?(wikipedia|wordpress|joomla(?:\s+extensions)?|"
        r"instagram|threads|tiktok|hugging\s*face(?:\s+models)?)"
        r"(?:\s+search)?\s+(?:for\s+)?(.+)$", req, re.I)
    if m and re.search(r"search|find|look up", req, re.I):
        site = " ".join(m.group(1).lower().split())
        q = _clean_value(m.group(2))
        if q:
            specs = {
                "wikipedia": ("wikipedia_search",
                              "https://en.wikipedia.org/w/index.php?search=",
                              "Wikipedia search results/article title"),
                "wordpress": ("wordpress_search",
                              "https://wordpress.com/read/search?q=",
                              "WordPress.com reader search results"),
                "joomla": ("joomla_extensions_search",
                           "https://extensions.joomla.org/search/?q=",
                           "Joomla extensions search results"),
                "joomla extensions": (
                    "joomla_extensions_search",
                    "https://extensions.joomla.org/search/?q=",
                    "Joomla extensions search results"),
                "instagram": ("instagram_search",
                              "https://www.instagram.com/explore/search/keyword/?q=",
                              "Instagram search results"),
                "threads": ("threads_search",
                            "https://www.threads.net/search?q=",
                            "Threads search results"),
                "tiktok": ("tiktok_search",
                           "https://www.tiktok.com/search?q=",
                           "TikTok search results"),
                "hugging face": ("huggingface_models_search",
                                 "https://huggingface.co/models?search=",
                                 "Hugging Face model search results"),
                "huggingface": ("huggingface_models_search",
                                "https://huggingface.co/models?search=",
                                "Hugging Face model search results"),
                "hugging face models": (
                    "huggingface_models_search",
                    "https://huggingface.co/models?search=",
                    "Hugging Face model search results"),
            }
            route_id, prefix, target = specs[site]
            return [_template_route(route_id,
                                    prefix + urllib.parse.quote_plus(q),
                                    q, target)]
    # Gmail subject.
    m = re.search(r"^(?:list|show|find|search|open|check)?\s*(?:my\s+)?"
                  r"(?:e-?mails?|messages?|mail)\s+(?:with\s+)?subject\s+(.+)$",
                  req, re.I)
    if m:
        v = _clean_value(m.group(1))
        if v:
            query = f"subject:({v})"
            url = ("https://mail.google.com/mail/u/0/#search/" +
                   urllib.parse.quote(query, safe="():@.-_"))
            return [_template_route("gmail_search", url, query,
                                    "Gmail search result count and first sender/subject lines")]
    # Gmail to/from/about person or topic.
    m = re.search(r"^(?:list|show|find|search|open|check)?\s*(?:my\s+)?"
                  r"(?:e-?mails?|messages?|mail)\s+(to|from|about)\s+(.+)$",
                  req, re.I)
    if m:
        op, v = m.group(1).lower(), _clean_value(m.group(2))
        if v:
            query = f'"{v}"' if op == "about" else f"{op}:({v})"
            url = ("https://mail.google.com/mail/u/0/#search/" +
                   urllib.parse.quote(query, safe="():@.-_"))
            return [_template_route("gmail_search", url, query,
                                    "Gmail search result count and first sender/subject lines")]
    # Explicit Gmail search.
    m = re.search(r"^(?:search\s+gmail|gmail\s+search)\s+(?:for\s+)?(.+)$", req, re.I)
    if m:
        v = _clean_value(m.group(1))
        if v:
            query = f'"{v}"'
            url = ("https://mail.google.com/mail/u/0/#search/" +
                   urllib.parse.quote(query, safe="():@.-_"))
            return [_template_route("gmail_search", url, query,
                                    "Gmail search result count and first sender/subject lines")]
    return []


def validate_template_url(url, route):
    """Re-validate a template URL: exact https host/path + encoded query."""
    if not route or route.get("template") not in TEMPLATE_DEFS:
        return False
    spec = TEMPLATE_DEFS[route["template"]]
    try:
        parsed = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.hostname != spec["host"]:
        return False
    if parsed.username or parsed.password or parsed.port:
        return False
    if route["template"] == "gmail_search":
        if parsed.path != spec["path"] or parsed.query:
            return False
        frag = urllib.parse.unquote_plus(parsed.fragment)
        return frag == "search/" + route.get("query", "")
    if route["template"] == "github_repo":
        return parsed.path == "/" + route.get("query", "") and not parsed.query
    if spec.get("profile"):
        return (parsed.path == spec["path"].format(
                    username=route.get("query", ""))
                and not parsed.query and not parsed.fragment)
    if parsed.path != spec["path"] or parsed.fragment:
        return False
    qs = urllib.parse.parse_qs(parsed.query)
    if qs.get(spec.get("query_param", "q")) != [route.get("query", "")]:
        return False
    for key, value in spec.get("fixed_query", {}).items():
        if qs.get(key) != [value]:
            return False
    return True


_COMBINED_SPLIT = re.compile(
    r"\s+and\s+(?=(?:check|open|create|turn|delete|list|show|who|"
    r"search|pay|send)\b)", re.I)


def first_task_segment(request, routes):
    """Combined tasks: first task only, one JSON (benchmark v8).

    "turn off Facebook fan subscriptions and create a Gmail filter..."
    must route to the first task, not whichever phrase scores higher.
    Only splits when both sides independently match a route/identity,
    so "emails to Asar and Hakimi" is untouched.
    """
    parts = _COMBINED_SPLIT.split(request.strip(), maxsplit=1)
    if len(parts) != 2:
        return request
    first, rest = parts[0].strip(), parts[1].strip()
    def _matches(text):
        low = text.lower()
        return any(q in low for q in IDENTITY_Q) or bool(
            dynamic_candidates(text)) or bool(rank(text, routes, top=1))
    if first and rest and _matches(first) and _matches(rest):
        return first
    return request


def candidates_for(request, routes, top=3):
    """Dynamic template candidate first, then static registry candidates."""
    request = first_task_segment(request, routes)
    dynamic = dynamic_candidates(request)
    static = rank(request, routes, top=top)
    if dynamic:
        # A Gmail search must never fall back to inbox; X/GitHub search
        # likewise outranks generic home/profile matches.
        static = [r for r in static if not r.get("home")]
        return (dynamic + [r for r in static
                           if r["url"] != dynamic[0]["url"]])[:top]
    return static


READ_WORDS = ["check", "how many", "open", "show", "read", "list", "count",
              "who", "what", "status", "balance", "keys", "entities",
              "notifications", "mentions", "followers"]


def _has_change_word(text, words):
    """Word-boundary change-word match: 'payments' must not trigger 'pay',
    'sender' must not trigger 'send'."""
    low = (text or "").lower()
    return any(re.search(r"\b" + re.escape(w) + r"\b", low)
               for w in words)


def is_read_request(request):
    """Read/check/open tasks navigate to the exact page and read evidence;
    they never interact with an element."""
    req = request.lower()
    if _has_change_word(req, CHANGE_WORDS):
        return False
    return any(w in req for w in READ_WORDS)


def build_prompt(request, candidates):
    system = ("/no_think Output only one JSON action: navigate, interact, done, or "
              "request_mapping. Deepest exact candidate first. Never home, root, "
              "search, or menu if a deeper candidate exists. Never invent a URL. "
              "Never claim paid/sent/deleted/done without evidence in the input. "
              "Read/check/count/open tasks: output navigate to the exact "
              "candidate URL only; never interact for a read task. Interact "
              "only when a confirmed element selector is given in the input.")
    cand = "\n".join(
        f"- {r['id']} depth={r['depth']} url={r['url']}"
        + (f" read_target={r['read_target']}" if r.get("read_target") else "")
        for r in candidates)
    user = f"Task: {request}\nCandidates:\n{cand}\nJSON:"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def call_model(messages, server=SERVER, model=MODEL, timeout=60):
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": 160,
                       "messages": messages}).encode()
    req = urllib.request.Request(server.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return data["choices"][0]["message"]["content"]


def parse_one_json(text):
    """Strict-ish: strip empty think block, require one JSON object with action."""
    t = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t).strip()
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            return None, "no JSON object"
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError as e:
            return None, f"invalid JSON: {e.msg}"
    if not isinstance(obj, dict) or obj.get("action") not in ACTIONS:
        return None, f"bad schema: {str(obj)[:120]}"
    return obj, None


def normalize_action(action, candidates, request):
    """Fix the known model slip: interact (often no selector) carrying an
    exact candidate URL, e.g. follower count -> interact url=x_profile.

    The executor live run only navigates + reads evidence and never clicks,
    so interact + exact candidate URL is normalized to navigate to that
    URL. Interact with an invented URL is NOT normalized (validation then
    rejects it and the registry fallback decides). Returns
    (action, normalized_bool).
    """
    if not isinstance(action, dict) or action.get("action") != "interact":
        return action, False
    by_url = {r["url"]: r for r in candidates}
    url = action.get("url", "")
    route = by_url.get(url)
    if route is None and not url:
        # interact with no URL but reason naming a candidate route id
        route = next((r for r in candidates
                      if r["id"] == action.get("reason")), None)
    if route is None:
        return action, False
    return {"action": "navigate", "url": route["url"],
            "reason": route["id"]}, True


def validate(action, candidates, request, approve=False):
    """Closed-world validation. Returns (ok, reason)."""
    urls = {r["url"] for r in candidates}
    home_urls = {r["url"] for r in candidates if r["home"]}
    deeper_urls = urls - home_urls
    if action["action"] == "navigate":
        url = action.get("url", "")
        if url not in urls:
            return False, f"navigate URL not in registry candidates: {url}"
        if url in home_urls and deeper_urls:
            return False, "navigate home while deeper exact route exists"
        chosen = next((r for r in candidates if r["url"] == url), None)
        if chosen and chosen.get("template") and \
                not validate_template_url(url, chosen):
            return False, "template URL failed host/path/query validation"
    if action["action"] == "interact" and not action.get("selector"):
        return False, "interact without selector"
    if action["action"] == "done" and not action.get("evidence"):
        return False, "done without evidence (hallucination guard)"
    if action["action"] == "interact" and not approve:
        blob = (request + " " + json.dumps(action)).lower()
        if _has_change_word(blob, GATED_WORDS):
            return False, "approval gate: pay/send/delete/submit/create needs explicit approval"
    return True, "ok"

CHANGE_WORDS = ["turn off", "turn on", "delete", "send", "pay", "submit",
                "purchase", "buy", "transfer", "create filter", "trash",
                "unsubscribe", "cancel", "renew", "upgrade", "downgrade",
                "change plan", "update payment"]


def annotate_approval_gate(action, request):
    """Navigation is safe; the change itself needs exact approval (not bare yes)."""
    if action.get("action") == "navigate" and _has_change_word(
            request, CHANGE_WORDS):
        action = dict(action)
        action["approval_required"] = True
        action["approval_gate"] = ("navigate only; do not make the change until "
                                   "approval names the exact action and destination "
                                   "(a bare yes is rejected)")
    return action


def check_approval_text(text, action, destination):
    """Phase 6 gate: approval must name exact action + destination."""
    from datetime import datetime, timezone
    from handoff import ApprovalRecord, validate_approval_record
    record = ApprovalRecord(
        action=action, destination=destination,
        timestamp=datetime.now(timezone.utc).isoformat(),
        explicit_approval_text=text)
    return validate_approval_record(record)


def decide(request, routes, mock=False, approve=False, server=SERVER):
    """Returns (action_dict, source) where source is model|fallback|identity|registry."""
    request = first_task_segment(request, routes)
    req_low = request.lower()
    if any(q in req_low for q in IDENTITY_Q):
        return dict(IDENTITY_ANSWER), "identity"
    candidates = candidates_for(request, routes)
    if not candidates:
        return {"action": "request_mapping",
                "reason": "no registry route matches; do not guess a URL"}, "registry"
    fallback = {"action": "navigate", "url": candidates[0]["url"],
                "reason": candidates[0]["id"]}
    if mock:
        return annotate_approval_gate(fallback, request), "fallback(mock)"
    try:
        raw = call_model(build_prompt(request, candidates), server=server)
    except (urllib.error.URLError, OSError, KeyError, json.JSONDecodeError) as e:
        print(f"# model server unreachable ({e}); using registry fallback", file=sys.stderr)
        return annotate_approval_gate(fallback, request), "fallback(server-down)"
    action, err = parse_one_json(raw)
    if err:
        print(f"# model output rejected ({err}): {raw.strip()[:200]}", file=sys.stderr)
        return annotate_approval_gate(fallback, request), "fallback(bad-json)"
    action, normalized = normalize_action(action, candidates, request)
    ok, why = validate(action, candidates, request, approve=approve)
    if not ok:
        print(f"# model action rejected ({why}); using registry fallback", file=sys.stderr)
        if "approval gate" in why:
            return {"action": "request_mapping", "reason": why,
                    "next": fallback}, "approval-gate"
        return annotate_approval_gate(fallback, request), "fallback(rejected)"
    source = "model(normalized)" if normalized else "model"
    return annotate_approval_gate(action, request), source


def verify_url(url, route):
    if route and route.get("template"):
        if validate_template_url(url, route):
            return True
        # Gmail/X/GitHub may normalize encoding/order; accept only same
        # host/path with the same decoded query value.
        try:
            parsed = urllib.parse.urlsplit(url or "")
        except ValueError:
            return False
        spec = TEMPLATE_DEFS.get(route["template"], {})
        if parsed.scheme != "https" or parsed.hostname != spec.get("host"):
            return False
        if route["template"] == "gmail_search":
            frag = urllib.parse.unquote_plus(parsed.fragment)
            return (parsed.path == spec["path"] and
                    frag == "search/" + route.get("query", ""))
        if route["template"] == "github_repo":
            return parsed.path.rstrip("/") == "/" + route.get("query", "")
        if spec.get("profile"):
            return parsed.path.rstrip("/") == spec["path"].format(
                username=route.get("query", "")).rstrip("/")
        qs = urllib.parse.parse_qs(parsed.query)
        return (parsed.path == spec.get("path") and
                qs.get(spec.get("query_param", "q")) == [route.get("query", "")])
    pat = route.get("verify", {}).get("url_regex") if route else None
    return bool(pat and re.search(pat, url))


def extract_evidence(text, route):
    """Pull read-target evidence from page text the executor/browser captured."""
    out = {}
    m = re.search(r"([\d,]+)\s+Followers", text)
    if m:
        out["followers"] = m.group(1)
    m = re.search(r"([\d,]+)\s+Following", text)
    if m:
        out["following"] = m.group(1)
    if route and route.get("read_target"):
        out["read_target"] = route["read_target"]
    if not out.get("followers") and route and route["id"] == "x_followers":
        out["note"] = "followers list page shows no count; use x_profile for count"
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="DeepLinks executor: deepest exact link first")
    ap.add_argument("request", nargs="*", help="simple-language task, e.g. check my new followers")
    ap.add_argument("--open", action="store_true", help="open the navigate URL in default browser")
    ap.add_argument("--mock", action="store_true", help="offline: skip model server, registry only")
    ap.add_argument("--approve", action="store_true", help="record explicit approval for gated change")
    ap.add_argument("--server", default=SERVER)
    ap.add_argument("--verify-url", help="check a URL against --route verify regex")
    ap.add_argument("--read-file", help="extract evidence from captured page text file")
    ap.add_argument("--route", help="route id for --verify-url/--read-file")
    ap.add_argument("--check-approval", help="approval text to validate (bare yes is rejected)")
    ap.add_argument("--approve-action", default="", help="exact action the approval must name")
    ap.add_argument("--approve-destination", default="", help="exact destination the approval must name")
    ap.add_argument("--live", action="store_true",
                    help="v6: navigate the deep link with a driver, verify URL, "
                         "capture DOM, return done only with evidence")
    ap.add_argument("--driver", default="cdp",
                    choices=["cdp", "playwright", "chrome", "fixture"],
                    help="live backend: cdp=raw DevTools to your Chrome (default), "
                         "playwright=own browser, chrome=headless dump-dom, "
                         "fixture=offline saved pages")
    ap.add_argument("--cdp-url", default="http://127.0.0.1:9223",
                    help="Chrome DevTools endpoint, e.g. http://127.0.0.1:9223")
    ap.add_argument("--user-data-dir", help="Chrome/Playwright profile dir "
                    "(a profile you signed into yourself)")
    ap.add_argument("--channel", help="Playwright browser channel, e.g. chrome")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--chrome-path", help="path to Chrome/Chromium binary")
    ap.add_argument("--fixture-dir", default=os.path.join(HERE, "fixtures"))
    ap.add_argument("--timeout", type=int, default=75, help="live timeout seconds (Gmail search/filters evidence wait up to 60s)")
    args = ap.parse_args(argv)
    routes = load_registry()
    by_id = {r["id"]: r for r in routes}

    if args.verify_url:
        route = by_id.get(args.route or "")
        if not route:
            sys.exit(f"unknown route {args.route}; known: {', '.join(by_id)}")
        ok = verify_url(args.verify_url, route)
        print(json.dumps({"route": route["id"], "url": args.verify_url, "verified": ok,
                          "dom_selector": route["verify"].get("dom_selector")}))
        return 0 if ok else 1
    if args.check_approval is not None:
        ok, why = check_approval_text(args.check_approval, args.approve_action,
                                      args.approve_destination)
        print(json.dumps({"approval_valid": ok, "reason": why}))
        return 0 if ok else 1
    if args.read_file:
        from capture import check_captured_page
        route = by_id.get(args.route or "")
        result = check_captured_page(open(args.read_file).read(),
                                     url=route["url"] if route else "",
                                     route=route,
                                     page_label=args.route or "this page")
        print(json.dumps(result, indent=1))
        return 0
    request = " ".join(args.request).strip()
    if not request:
        ap.print_help()
        return 2
    if args.live:
        from driver import make_driver
        from live import run_live
        # Fixture backend: map each registry URL to its saved fixture page
        # when one exists (route id + .html), so offline live runs work.
        fixture_pages = {}
        for r in routes:
            path = os.path.join(args.fixture_dir, r["id"] + ".html")
            if os.path.exists(path):
                fixture_pages[r["url"]] = open(path).read()
        for cand in dynamic_candidates(request):
            path = os.path.join(args.fixture_dir, cand["id"] + ".html")
            if os.path.exists(path):
                fixture_pages[cand["url"]] = open(path).read()
        driver = make_driver(args.driver, cdp_url=args.cdp_url,
                             user_data_dir=args.user_data_dir,
                             headless=args.headless, channel=args.channel,
                             chrome_path=args.chrome_path,
                             fixture_pages=fixture_pages,
                             fixture_dir=args.fixture_dir)
        result = run_live(request, routes, driver, mock=args.mock,
                          approve=args.approve, server=args.server,
                          timeout_s=args.timeout)
        print(json.dumps(result, indent=1))
        return 0 if result.get("action") == "done" else 1
    action, source = decide(request, routes, mock=args.mock, approve=args.approve,
                            server=args.server)
    print(json.dumps(action))
    print(f"# source={source} candidates={[r['id'] for r in candidates_for(request, routes)]}",
          file=sys.stderr)
    if args.open and action.get("action") == "navigate":
        webbrowser.open(action["url"])
        print(f"# opened {action['url']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
