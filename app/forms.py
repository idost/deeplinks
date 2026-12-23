#!/usr/bin/env python3
"""Safe form filling foundation (app v6).

Detect fields on the exact captured page, fill ONLY values the user
provided (matched by label/name/id/aria-label), show readback evidence,
and NEVER submit without explicit approval naming the submit action and
the destination (host or route). A bare "yes" is rejected. Password,
one-time-code, file, hidden and submit/button fields are never filled.
"""
import re
import urllib.parse

from capture import parse_page

_NEVER_FILL_TYPES = {"password", "file", "hidden", "submit", "button",
                     "image", "reset"}
_SENSITIVE_RE = re.compile(
    r"password|passcode|one[- ]?time|otp|verification code|security code|"
    r"\bcvv\b|\bpin\b", re.I)


def _norm(s):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


def _selector(attrs):
    if attrs.get("id"):
        return "#" + attrs["id"]
    if attrs.get("name"):
        return f"[name='{attrs['name']}']"
    if attrs.get("aria-label"):
        return f"[aria-label='{attrs['aria-label']}']"
    if attrs.get("placeholder"):
        return f"[placeholder='{attrs['placeholder']}']"
    return None


def detect_form_fields(html):
    """Fields on captured page: label/type/required/selector/options."""
    page = parse_page(html or "")
    labels = {}
    for el in page["elements"]:
        if el["tag"] == "label" and el["attrs"].get("for"):
            labels[el["attrs"]["for"]] = el["text"]
    options = [el["text"] for el in page["elements"] if el["tag"] == "option"]
    fields = []
    for el in page["elements"]:
        if el["tag"] not in ("input", "select", "textarea"):
            continue
        attrs = el["attrs"]
        ftype = (attrs.get("type") or
                 ("select" if el["tag"] == "select" else
                  "textarea" if el["tag"] == "textarea" else "text")).lower()
        label = (labels.get(attrs.get("id") or "") or
                 attrs.get("aria-label") or attrs.get("placeholder") or
                 attrs.get("name") or attrs.get("id") or "")
        field = {
            "label": " ".join(str(label).split()),
            "name": attrs.get("name") or "",
            "id": attrs.get("id") or "",
            "type": ftype,
            "required": "required" in attrs or
                        (attrs.get("aria-required") or "").lower() == "true",
            "selector": _selector(attrs),
            "autocomplete": attrs.get("autocomplete") or "",
        }
        if el["tag"] == "select":
            field["options"] = [o for o in options if o][:50]
        field["fillable"] = bool(
            field["selector"] and ftype not in _NEVER_FILL_TYPES and
            not _SENSITIVE_RE.search(
                " ".join([field["label"], field["name"], field["id"],
                          field["autocomplete"]])))
        if not field["fillable"]:
            field["skip_reason"] = (
                "never filled by DeepLinks (password/code/file/hidden/"
                "button or no stable selector); user enters it")
        fields.append(field)
    return fields


def plan_fill(fields, values):
    """Match user-provided values to fillable fields. Nothing invented."""
    values = values or {}
    assignments, unmatched, refused = [], [], []
    used = set()
    for key, value in values.items():
        if value is None or str(value) == "":
            unmatched.append(key)
            continue
        nkey = _norm(key)
        match = None
        for i, f in enumerate(fields):
            if i in used:
                continue
            names = {_norm(f["label"]), _norm(f["name"]), _norm(f["id"])}
            if nkey and nkey in names:
                match = (i, f)
                break
        if match is None:
            unmatched.append(key)
            continue
        i, f = match
        if not f["fillable"]:
            refused.append({"field": f["label"] or key,
                            "reason": f.get("skip_reason", "not fillable")})
            continue
        used.add(i)
        assignments.append({"label": f["label"] or key, "name": f["name"],
                            "id": f["id"], "type": f["type"],
                            "required": f["required"],
                            "selector": f["selector"],
                            "value": str(value)})
    filled_labels = {_norm(a["label"]) for a in assignments}
    missing_required = [
        f["label"] or f["name"] or f["id"] for f in fields
        if f["required"] and f["fillable"] and
        _norm(f["label"] or f["name"]) not in filled_labels]
    return {"assignments": assignments, "unmatched_values": unmatched,
            "refused": refused, "missing_required": missing_required}


def validate_submit_approval(approval_text, final_url, route_id=None):
    """Explicit approval naming submit action AND destination, or reject."""
    text = " ".join((approval_text or "").split())
    low = text.lower()
    if not text or low in ("yes", "yes please", "ok", "okay", "submit",
                           "send", "go ahead"):
        return False, ("bare approval rejected; say e.g. 'I approve "
                       "submitting this form to <site>' naming the "
                       "destination")
    if not re.search(r"\b(approve|approved|approval)\b", low) or \
            not re.search(r"\b(submit|submitting|send|sending)\b", low):
        return False, ("approval must name the action: approve submitting/"
                       "sending this form")
    host = urllib.parse.urlparse(final_url or "").hostname or ""
    destinations = [d for d in (host, route_id) if d]
    if destinations and not any(d.lower() in low for d in destinations):
        return False, (f"approval must name the destination "
                       f"({' or '.join(destinations)})")
    return True, ""


def filled_evidence(assignments, readback):
    """Readback proof: label=value only where page value matches."""
    readback = readback or {}
    parts, mismatched = [], []
    for a in assignments:
        got = readback.get(a["selector"])
        if got is not None and str(got) == a["value"]:
            parts.append(f"{a['label']}={a['value']}")
        else:
            mismatched.append(a["label"])
    return parts, mismatched
