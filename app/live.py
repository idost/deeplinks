#!/usr/bin/env python3
"""DeepLinks live evidence run (app v14).

Flow, one simple-language request:
  1. deeplinks.decide() picks the deepest exact registry route (model or
     deterministic fallback; home masked, invented URLs rejected).
  2. Driver navigates ONLY to that URL. No clicks, no typing, no submit.
  3. Verify final URL against the route regex. A silent redirect home (or
     anywhere else) is a failure -> request_mapping, never done.
     Exception: a login/CAPTCHA/2FA bounce is a human handoff, reported
     as handoff, not as a routing failure.
  4. Capture merged innerText + DOM textContent + structured row
     text/aria-labels + outerHTML (driver polls up to 25s, up to 60s for
     Gmail search/filters, for meaningful evidence/handoff text;
     shells render late and Gmail rows can miss innerText), detect
     handoff states, extract read-target evidence (follower count,
     first followers, subscriptions state). Capture diagnostics
     (body_text_length/title/final_url/polls/wait) are reported on
     request_mapping; page content beyond evidence is never included.
  5. done ONLY with real evidence, with final URL + title attached.
     Tab lifecycle (v3): the created tab closes ONLY on done-with-
     evidence. Login/CAPTCHA/2FA handoff and every no-evidence
     request_mapping leave the exact tab open so the user can sign in /
     inspect it instead of watching it suddenly close; the result
     carries tab_left_open + tab_note saying so.
     Approval gates: a change request (turn off/pay/send/delete/submit)
     navigates and reads state only; the change itself is never executed
     here and stays approval_required.
  6. v4: driver capture merges child-frame innerText (Gmail filters
     render in a settings frame; main body alone was 62 chars live).
     Gmail evidence = filter count + first Matches/Do this lines.
  7. v6 form filling: when form_values are provided, detect fields
     (label/type/required) on the exact page, fill ONLY those user
     values, verify by readback, leave tab open for review. Submit
     ONLY with explicit approval naming submit + destination; bare
     yes rejected; missing required fields block submit.
  8. v7: polling stops only on the route's read target or a
     handoff (driver/capture.route_evidence_ready), never on generic
     meaningful text; extractors cover X notifications/mentions,
     SAM entity name/status/UEI, Facebook subscriptions state
     variants, and Gmail filter rows/snippets. Diagnostics carry
     route_evidence_found + polling_stop_reason + snippet_count.
  9. v6: Gmail search evidence includes the "1-25 of many" range
     (search_range/state, no invented total) plus first result rows
     from DOM textContent/aria-labels when innerText misses them.
     Query text alone never counts; no evidence still means honest
     request_mapping with the tab left open.
 10. v14 vision confirmation (optional, vision.py): screenshot the
     exact tab before the tab decision is applied and ask a local
     Ollama vision model for strict {confirmed, visible_text, reason}
     JSON. Confirmation only: never overrides DOM evidence, registry,
     approval gates, or done-without-evidence. Unavailable vision is
     reported and behavior is otherwise identical to v13.
"""
import re

from capture import (check_captured_page, evidence_summary_parts,
                     extract_evidence_from_page,
                     extract_facebook_subscriptions, parse_page)
from deeplinks import candidates_for, decide, verify_url
from driver import DriverUnavailable, capture_diagnostics
from forms import (detect_form_fields, filled_evidence, plan_fill,
                   validate_submit_approval)
from handoff import detect_handoff_state, format_handoff_message

_HANDLE_RE = re.compile(r"@([A-Za-z0-9_]{1,30})\b")
# Handles that are UI chrome, not followers.
_HANDLE_STOP = {"akhodadad"}


def extract_live_evidence(page, route):
    """capture.py evidence + X follower-list handles + subscriptions detail."""
    evidence = extract_evidence_from_page(page, route)
    route_id = (route or {}).get("id", "")
    if route_id == "x_followers" and not evidence.get("first_followers"):
        handles = []
        for handle in _HANDLE_RE.findall(page["text"]):
            if handle.lower() in _HANDLE_STOP:
                continue
            label = "@" + handle
            if label not in handles:
                handles.append(label)
        if handles:
            evidence["first_followers"] = handles[:8]
    if route_id in ("facebook_subscriptions", "facebook_monetization"):
        evidence.update(extract_facebook_subscriptions(
            page["text"], page.get("rows")))
    return evidence


def _diagnostics(captured, final_url, title, page_text):
    diag = dict(captured.get("diagnostics") or {})
    base = capture_diagnostics(final_url, title, page_text,
                               captured.get("html", ""))
    for key, value in base.items():
        diag.setdefault(key, value)
    # Lengths must describe what was actually captured/merged.
    diag["body_text_length"] = len(captured.get("text") or page_text or "")
    diag["html_length"] = len(captured.get("html", "") or "")
    diag["title"] = title or ""
    diag["final_url"] = final_url or ""
    return diag


def _diag_suffix(diag):
    return (" [capture: body_text_length={body_text_length}, "
            "html_length={html_length}, title={title!r}, "
            "final_url={final_url}, polls={polls}, wait_ms={wait_ms}, "
            "visibility_state={visibility!r}, hidden={hidden}, "
            "has_focus={focus}, frames={frames}, "
            "frames_with_text={frames_with_text}, "
            "frame_text_length={frame_text_length}, "
            "text_content_length={text_content_length}, "
            "row_count={row_count}, row_text_length={row_text_length}, "
            "aria_label_count={aria_label_count}, "
            "snippet_count={snippet_count}, "
            "route_evidence_found={route_evidence}, "
            "polling_stop_reason={stop_reason}, "
            "meaningful_evidence_found={meaningful}]").format(
                body_text_length=diag.get("body_text_length", 0),
                html_length=diag.get("html_length", 0),
                title=diag.get("title", ""),
                final_url=diag.get("final_url", ""),
                polls=diag.get("polls", "?"),
                wait_ms=diag.get("wait_ms", "?"),
                visibility=diag.get("visibility_state", ""),
                hidden=diag.get("document_hidden", "?"),
                focus=diag.get("has_focus", "?"),
                frames=diag.get("frame_count", "?"),
                frames_with_text=diag.get("frames_with_text", "?"),
                frame_text_length=diag.get("frame_text_length", "?"),
                text_content_length=diag.get("text_content_length", "?"),
                row_count=diag.get("row_count", "?"),
                row_text_length=diag.get("row_text_length", "?"),
                aria_label_count=diag.get("aria_label_count", "?"),
                snippet_count=diag.get("snippet_count", "?"),
                route_evidence=diag.get("route_evidence_found", False),
                stop_reason=diag.get("polling_stop_reason", ""),
                meaningful=diag.get("meaningful_evidence_found", False))


def _finish_tab(driver, captured, result, keep_open, keep_note):
    """Apply the v3 tab decision and annotate the result.

    keep_open=True for handoff / no-evidence request_mapping: the exact
    page stays open for sign-in/inspection. keep_open=False only for
    done-with-evidence. Drivers without a real tab report False.

    v14: when vision confirmation is on, _run_live_once sets
    _defer_finish so the tab stays open until run_live screenshots it;
    run_live then calls this again with the same keep_open decision.
    The vision result never changes keep_open.
    """
    if result.pop("_defer_finish", False):
        result["_vision_captured"] = captured
        result["_vision_keep_open"] = keep_open
        result["_vision_keep_note"] = keep_note
        return result
    left_open = False
    finish = getattr(driver, "finish_tab", None)
    if callable(finish):
        try:
            left_open = bool(finish(captured, keep_open=keep_open))
        except Exception:
            left_open = bool(keep_open and captured.get("has_tab"))
    elif keep_open:
        left_open = bool(captured.get("tab_left_open"))
    result["tab_left_open"] = left_open
    if captured.get("tab_id"):
        result["tab_id"] = captured["tab_id"]
    if left_open:
        result["tab_note"] = keep_note
    elif captured.get("has_tab"):
        result["tab_note"] = "Tab closed after evidence was captured."
    return result


def _vision_target(result, routes):
    route = next((r for r in routes or []
                  if r.get("id") == result.get("route")), None)
    bits = []
    if route:
        bits.append(f"route {route['id']} at "
                    f"{result.get('final_url') or route.get('url')}")
        if route.get("read_target"):
            bits.append(f"visible read target: {route['read_target']}")
    if result.get("handoff_state"):
        bits.append(f"sign-in/handoff state: {result['handoff_state']}")
    if result.get("approval_required"):
        bits.append("approval-gated page state read only; "
                    "the change was NOT made")
    target = "; ".join(bits) or result.get("request") or "requested page"
    context = (result.get("summary") or result.get("evidence")
               or "")[:400]
    return target, context


def _attach_vision(result, driver, routes, vision_client):
    """Screenshot the exact tab + local vision confirmation (v14).

    Confirmation only: this NEVER changes action, evidence,
    approval_required, handoff_state, or the tab decision. DOM done
    stays done even if vision disagrees; no-DOM-evidence stays
    request_mapping even if vision confirms. Unavailable/invalid
    vision is reported and behavior is otherwise identical to v13.
    The screenshot itself is never stored in the result.
    """
    from vision import VisionClient
    client = vision_client or VisionClient()
    captured = result.pop("_vision_captured", None)
    keep_open = result.pop("_vision_keep_open", True)
    keep_note = result.pop("_vision_keep_note", "")
    result.pop("_defer_finish", None)
    if captured is None:
        result["vision"] = {
            "status": "not_run", "confirmed": None, "visible_text": "",
            "reason": ("no page was opened (identity/unknown/driver "
                       "unavailable); vision not run"),
            "model": client.model, "endpoint": client.url}
        if getattr(client, "mock", False):
            result["vision"]["mock"] = True
        return result
    target, context = _vision_target(result, routes)
    try:
        png = driver.screenshot(captured)
    except Exception as e:
        vision = {"status": "unavailable", "confirmed": None,
                  "visible_text": "",
                  "reason": f"screenshot unavailable: {e}"[:300],
                  "model": client.model, "endpoint": client.url}
    else:
        vision = client.confirm(png, target, context)
        vision["screenshot_bytes"] = len(png)
    if getattr(client, "mock", False):
        vision["mock"] = True
    result["vision"] = vision
    if result.get("action") == "done" and vision.get("confirmed") is False:
        result["vision_note"] = ("Vision did not confirm visually, but "
                                 "DOM evidence stands; result unchanged.")
    elif result.get("action") == "request_mapping" \
            and vision.get("confirmed") is True:
        result["vision_note"] = ("Vision confirmed visually, but the "
                                 "DOM-evidence rule stands; still "
                                 "request_mapping, never done without "
                                 "DOM evidence.")
    return _finish_tab(driver, captured, result, keep_open, keep_note)


def _run_live_once(request, routes, driver, mock=False, approve=False,
             server=None, timeout_s=75, form_values=None,
             submit_approval=None, evidence_wait_s=None, vision=False):
    """Execute one live read. Returns a result dict (one JSON action)."""
    kwargs = {"mock": mock, "approve": approve}
    if server:
        kwargs["server"] = server
    action, source = decide(request, routes, **kwargs)
    result = {"request": request, "source": source, "decision": action}

    if action.get("action") != "navigate":
        # identity answer, request_mapping, approval-gate stop: no browsing.
        result.update(action)
        result["navigated"] = False
        return result

    url = action["url"]
    candidates = candidates_for(request, routes)
    route = next((r for r in candidates if r["url"] == url), None) or \
        next((r for r in routes if r["url"] == url), None)
    result["route"] = route["id"] if route else None
    if action.get("approval_required"):
        result["approval_required"] = True
        result["approval_gate"] = action.get("approval_gate")

    try:
        try:
            captured = driver.navigate(url, timeout_s=timeout_s, evidence_wait_s=evidence_wait_s)
        except TypeError:
            captured = driver.navigate(url, timeout_s=timeout_s)
    except DriverUnavailable as e:
        result.update({"action": "request_mapping", "navigated": False,
                       "reason": f"live driver unavailable: {e}",
                       "tab_left_open": bool(
                           getattr(e, "tab_left_open", False))})
        if result["tab_left_open"]:
            result["tab_note"] = (
                "Tab left open in DeepLinks Chrome so you can sign in / "
                "inspect it; run the task again when ready.")
            if getattr(e, "tab_id", None):
                result["tab_id"] = e.tab_id
        return result

    final_url = captured.get("final_url") or url
    if vision:
        # v14: keep the exact tab open until run_live screenshots it
        # for vision confirmation, then applies the same tab decision.
        result["_defer_finish"] = True
    result["navigated"] = True
    result["requested_url"] = url
    result["final_url"] = final_url
    result["title"] = captured.get("title", "")
    result["driver"] = captured.get("driver")

    page = parse_page(captured.get("html", ""))
    # Structured rows captured by the driver (app v6): Gmail result
    # rows from DOM textContent/aria-labels, even when innerText and
    # outerHTML parsing miss them.
    page["rows"] = captured.get("rows") or []
    page["snippets"] = captured.get("snippets") or []
    # v5/v6: captured text (merged innerText + textContent + rows) is
    # first-class evidence. X/Facebook render handles/counts into
    # innerText that outerHTML parsing can miss (and vice versa), so
    # merge both before handoff/evidence checks. Newlines are kept so
    # row lines stay separate for the extractor.
    inner_text = (captured.get("text") or "").strip()
    if inner_text and " ".join(inner_text.split()) not in page["text"]:
        page["text"] = (inner_text + "\n" + page["text"]).strip()
    diagnostics = _diagnostics(captured, final_url, result["title"],
                               page["text"])
    result["capture_diagnostics"] = diagnostics

    # Handoff first: login/CAPTCHA/2FA/rate-limit bounce is human work,
    # even though the final URL also fails route verification.
    state = detect_handoff_state(final_url, page["text"])
    if state is not None and not (
            form_values is not None
            and state.value == "approval_required"):
        # Form flow handles submit approval itself (forms.py); login/
        # CAPTCHA/2FA handoffs still stop before any filling.
        result.update({
            "action": "request_mapping", "handoff_state": state.value,
            "user_message": format_handoff_message(
                state, route["id"] if route else "this page"),
            "must_never_enter_passwords_or_codes": True,
            "reason": "human handoff required" + _diag_suffix(diagnostics),
            "url_verified": False})
        return _finish_tab(
            driver, captured, result, keep_open=True,
            keep_note=("Tab left open in DeepLinks Chrome so you can "
                       "sign in / solve it yourself there; run the task "
                       "again when ready."))

    url_ok = verify_url(final_url, route) if route else False
    if captured.get("url_verified_by_driver") is False:
        # dump-dom cannot report redirects; DOM evidence decides, flagged.
        result["url_verified"] = None
        result["url_note"] = ("driver cannot report final URL after "
                              "redirects; verify by DOM evidence/title")
    else:
        result["url_verified"] = url_ok
        if route and not url_ok:
            result.update({
                "action": "request_mapping",
                "reason": (f"final URL {final_url} does not match route "
                           f"{route['id']} (silent redirect?); not done, "
                           "do not guess" + _diag_suffix(diagnostics))})
            return _finish_tab(
                driver, captured, result, keep_open=True,
                keep_note=("Tab left open in DeepLinks Chrome so you "
                           "can inspect where it landed."))

    if re.search(r"\b404\b|page not found", page["text"], re.I):
        result.update({"action": "request_mapping",
                       "reason": "live page is a not-found page; route "
                                 "needs re-mapping"
                                 + _diag_suffix(diagnostics)})
        return _finish_tab(
            driver, captured, result, keep_open=True,
            keep_note=("Tab left open in DeepLinks Chrome so you can "
                       "inspect the not-found page."))

    # --- v6 form filling foundation -----------------------------------
    if form_values is not None:
        fields = detect_form_fields(captured.get("html", ""))
        result["form_fields"] = fields
        plan = plan_fill(fields, form_values)
        result["form_plan"] = {k: plan[k] for k in
                               ("unmatched_values", "refused",
                                "missing_required")}
        if not fields:
            result.update({
                "action": "request_mapping",
                "reason": "no form fields detected on the exact page; "
                          "not done, do not guess"
                          + _diag_suffix(diagnostics)})
            return _finish_tab(
                driver, captured, result, keep_open=True,
                keep_note=("Tab left open in DeepLinks Chrome so you "
                           "can inspect the exact page."))
        if not plan["assignments"]:
            result.update({
                "action": "request_mapping",
                "summary": f"{len(fields)} form fields detected",
                "evidence": "fields: " + "; ".join(
                    f"{f['label'] or f['name']} ({f['type']}"
                    f"{', required' if f['required'] else ''})"
                    for f in fields[:10]),
                "reason": "provide values by field label to fill; "
                          "nothing was filled or submitted"})
            return _finish_tab(
                driver, captured, result, keep_open=True,
                keep_note=("Tab left open in DeepLinks Chrome; provide "
                           "values and rerun to fill."))
        approval_ok, approval_reason = (False, "")
        if submit_approval:
            approval_ok, approval_reason = validate_submit_approval(
                submit_approval, final_url,
                route["id"] if route else None)
        do_submit = bool(approval_ok and not plan["missing_required"])
        try:
            filled = driver.fill_form(captured, plan["assignments"],
                                      submit=do_submit)
        except DriverUnavailable as e:
            result.update({"action": "request_mapping",
                           "reason": f"form fill unavailable: {e}"})
            return _finish_tab(
                driver, captured, result, keep_open=True,
                keep_note=("Tab left open in DeepLinks Chrome so you "
                           "can fill it yourself."))
        parts, mismatched = filled_evidence(plan["assignments"],
                                            filled.get("readback"))
        result["form_filled"] = parts
        result["form_mismatched"] = mismatched
        result["submitted"] = bool(filled.get("submitted"))
        if not parts:
            result.update({
                "action": "request_mapping",
                "reason": "form fill readback did not match provided "
                          "values; not done, do not guess"})
            return _finish_tab(
                driver, captured, result, keep_open=True,
                keep_note=("Tab left open in DeepLinks Chrome so you "
                           "can inspect the form."))
        summary = f"filled {len(parts)} form fields: " + "; ".join(parts)
        if result["submitted"]:
            summary += "; submitted with explicit approval"
            if filled.get("confirmation"):
                summary += f"; confirmation: {filled['confirmation'][:200]}"
        result.update({
            "action": "done", "summary": summary,
            "evidence": f"{summary} | final_url="
                        f"{filled.get('final_url') or final_url} | "
                        f"title={filled.get('title') or result['title']}",
            "approval_required": not result["submitted"],
            "approval_gate": ("submit needs explicit approval naming "
                              "the action and destination, e.g. 'I "
                              "approve submitting this form to "
                              f"{final_url.split('/')[2] if '://' in final_url else 'the site'}'; "
                              "a bare yes is rejected"),
        })
        if plan["missing_required"]:
            result["next"] = ("not submitted: required fields still "
                              "missing: " +
                              ", ".join(plan["missing_required"]))
        elif not result["submitted"]:
            result["next"] = ("filled only, NOT submitted; review the "
                              "tab, then approve submitting naming the "
                              "destination" +
                              (f" ({approval_reason})"
                               if submit_approval and approval_reason
                               else ""))
        # Filled form stays open for review/submit approval.
        return _finish_tab(
            driver, captured, result, keep_open=True,
            keep_note=("Tab left open in DeepLinks Chrome with the "
                       "filled form for your review; nothing was "
                       "submitted without explicit approval."
                       if not result["submitted"] else
                       "Tab left open in DeepLinks Chrome so you can "
                       "see the submission confirmation."))


    evidence = extract_live_evidence(page, route)
    # Reuse capture.py's done-with-evidence rule via check on same HTML,
    # but prefer the richer live extraction when it found more.
    checked = check_captured_page(captured.get("html", ""), url=final_url,
                                  route=route,
                                  page_label=route["id"] if route else "page")
    real = {k: v for k, v in evidence.items()
            if k not in ("read_target", "note", "query") and v not in (None, "", [])}
    if not real:
        result.update({
            "action": "request_mapping", "extracted": evidence,
            "_retryable_no_evidence": True, "_captured": captured,
            "reason": ("navigated to the exact deep link and verified URL, "
                       "but no read-target evidence found in captured "
                       "innerText/DOM after polling for the route's "
                       "read target until the evidence wait expired; "
                       "not done, do not guess. Page may need sign-in, "
                       "more render time, or a selector update."
                       + _diag_suffix(diagnostics))})
        return _finish_tab(
            driver, captured, result, keep_open=True,
            keep_note=("Tab left open in DeepLinks Chrome so you can "
                       "sign in / inspect the exact page; run the task "
                       "again when ready."))

    parts = evidence_summary_parts(evidence)
    summary = "; ".join(parts) or checked.get("summary", "read complete")
    result.update({
        "action": "done", "summary": summary,
        "evidence": f"{summary} | final_url={final_url} | title={result['title']}",
        "extracted": evidence})
    if result.get("approval_required"):
        result["next"] = ("state read only; the change itself was NOT made "
                          "and still needs explicit approval naming the "
                          "exact action and destination")
    # Only done-with-evidence closes the created tab.
    return _finish_tab(driver, captured, result, keep_open=False,
                       keep_note="")


def run_live(request, routes, driver, mock=False, approve=False,
             server=None, timeout_s=75, form_values=None,
             submit_approval=None, vision=False, vision_client=None):
    """One automatic retry (v12) when a KNOWN route was reached but
    evidence was empty and it was not login/CAPTCHA/2FA/404/redirect.
    Live v11 benchmark regressed to 23 pass/6 inconclusive because
    facebook_monetization, gmail_filters, openrouter_keys/credits
    returned no evidence on first attempt, then worked later.
    Retry reloads the exact URL once with a longer wait. Tab rules
    unchanged: first no-evidence tab is closed only to reload without
    duplicates; final done closes, final no-evidence/handoff stays open.
    Form filling is never auto-retried.

    v14 vision=True: after the final attempt, screenshot the exact tab
    and attach local vision confirmation (vision.py). Confirmation
    only; it never changes the action/evidence/approval/tab decision.
    Vision runs once, on the final attempt only, never on a retryable
    first attempt that is about to reload."""
    first = _run_live_once(request, routes, driver, mock=mock,
                           approve=approve, server=server,
                           timeout_s=timeout_s, form_values=form_values,
                           submit_approval=submit_approval, vision=vision)
    retryable = bool(first.pop("_retryable_no_evidence", False))
    captured = first.pop("_captured", None)
    if not retryable or form_values is not None or not first.get("route") \
            or first.get("handoff_state"):
        first.setdefault("attempts", 1)
        first.setdefault("retried", False)
        if vision:
            return _attach_vision(first, driver, routes, vision_client)
        return first
    # Retryable first attempt: drop its deferred vision/tab stash; the
    # tab closes only to reload, vision runs on the final attempt.
    first.pop("_vision_captured", None)
    first.pop("_vision_keep_open", None)
    first.pop("_vision_keep_note", None)
    first.pop("_defer_finish", None)
    # Close first tab only as part of reload; final tab follows rules.
    finish = getattr(driver, "finish_tab", None)
    if callable(finish) and captured is not None:
        try:
            finish(captured, keep_open=False)
        except Exception:
            pass
    retry_timeout = max(timeout_s + 45, 120)
    second = _run_live_once(request, routes, driver, mock=mock,
                            approve=approve, server=server,
                            timeout_s=retry_timeout,
                            evidence_wait_s=90.0, vision=vision)
    second.pop("_retryable_no_evidence", None)
    second.pop("_captured", None)
    second["attempts"] = 2
    second["retried"] = True
    second["retry_reason"] = ("first attempt reached known route "
                              f"{first.get('route')} but evidence was "
                              "empty (not login/CAPTCHA); reloaded exact "
                              "URL once with longer wait")
    second["first_attempt"] = {
        "action": first.get("action"), "route": first.get("route"),
        "final_url": first.get("final_url"),
        "reason": (first.get("reason") or "")[:500]}
    if second.get("action") == "done":
        second["summary"] = (second.get("summary") or "") + " (after 1 retry)"
        if second.get("evidence"):
            second["evidence"] += " | retry=1"
    elif second.get("reason"):
        second["reason"] = "after 1 retry with longer wait: " + second["reason"]
    if vision:
        return _attach_vision(second, driver, routes, vision_client)
    return second
