#!/usr/bin/env python3
"""DeepLinks real-task benchmark (app v8). HELD-OUT: never train on it.

30 simple-language tasks (benchmark.json) across X / Facebook / Gmail /
SAM / OpenRouter / GitHub / dynamic search / identity / unknown /
approval / combined. Read-only: the runner is the app's run_task, which
never grants approval, so gated tasks navigate + read state only.

Verdicts:
  pass         expected status, expected route, expected evidence type
  fail         wrong route, home/invented navigation, done without
               evidence, evidence-type mismatch, missing approval gate,
               navigation on an unknown task, or a claimed change
  inconclusive correct exact route but login/CAPTCHA handoff or no
               read-target evidence yet (environment, not the model)
  skipped      not tried (stopped after a handoff, or same-site skip)

Handoff handling: by default the benchmark continues with other sites
and skips the remaining tasks of the handoff site (sign in yourself,
then rerun). continue_after_handoff=False stops the whole benchmark
at the first handoff, like the batch test.
"""
import json
import os
import re
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BENCHMARK_PATH = os.path.join(HERE, "benchmark.json")
HANDOFF_STATES = {"login_wall", "captcha", "two_factor",
                  "blocked_rate_limit"}
HOME_URLS = {"https://x.com/home", "https://x.com/",
             "https://www.facebook.com/", "https://sam.gov/"}
# A read-only benchmark must never claim the change happened.
CLAIMED_CHANGE = re.compile(
    r"\b(turned off|turned on|filter created|created the filter|"
    r"filter deleted|deleted the filter|payment (?:sent|made)|"
    r"paid \$|sent the email|email sent|submitted successfully)\b",
    re.I)

# Evidence-type checks over extracted keys + summary/evidence text.
_EVIDENCE_PATTERNS = {
    "follower_handles": r"@\w+|no followers",
    "follower_count": r"[\d,]+\s+Followers",
    "notification_text": r"liked|followed you|replied|mentioned|"
                         r"no notifications",
    "mention_text": r"mentioned|replied|no notifications|@\w+",
    "x_search_results": r"@\w+|no results",
    "subscriptions_state": r"available to set up|set-up offered|"
                           r"not active|subscriptions?:|subscriber",
    "monetization_state": r"available to set up|monetization|earnings|"
                          r"not active|eligible",
    "filter_list": r"Matches:|Gmail filters|no filters",
    "gmail_search_results": r"of many|of [\d,]+|no messages|results",
    "inbox_rows": r"inbox",
    "entity_status": r"entity|pending|under review|active|submitted|UEI",
    "key_names": r"api keys?|create (?:a )?(?:new )?key|no (?:api )?keys",
    "balance": r"balance|credits?",
    "repo_title": r"mlx|repo|readme|stars?",
    "github_search_results": r"results?|repositories|mlx",
    "identity": r"DeepLinks",
}
_EVIDENCE_KEYS = {
    "follower_handles": {"first_followers"},
    "follower_count": {"followers", "following"},
    "notification_text": {"first_notifications", "notifications"},
    "mention_text": {"first_mentions", "mentions", "notifications_state"},
    "x_search_results": {"first_results", "search_state"},
    "subscriptions_state": {"subscriptions", "subscriptions_state"},
    "monetization_state": {"subscriptions", "monetization_state"},
    "filter_list": {"filter_count", "first_filters"},
    "gmail_search_results": {"search_range", "first_results",
                             "search_count", "search_state"},
    "inbox_rows": {"first_results", "inbox_count"},
    "entity_status": {"entity_name", "entity_status", "uei", "status"},
    "key_names": {"key_names"},
    "balance": {"balance", "credits"},
    "repo_title": {"repo", "first_repositories"},
    "github_search_results": {"first_repositories", "search_count",
                              "search_state"},
    "identity": set(),
}


def load_benchmark(path=BENCHMARK_PATH):
    with open(path) as f:
        doc = json.load(f)
    tasks = doc["tasks"]
    assert len(tasks) == 30, f"benchmark must hold 30 tasks, got {len(tasks)}"
    assert doc.get("held_out") is True
    return doc


def classify_status(result):
    """done / request_mapping / approval / handoff, as in the batch."""
    if result.get("handoff_state") in HANDOFF_STATES:
        return "handoff"
    if result.get("approval_required"):
        return "approval"
    if result.get("action") == "done":
        return "done"
    return "request_mapping"


def evidence_type_ok(expected_type, result):
    if not expected_type or expected_type == "none":
        return True
    extracted = result.get("extracted") or {}
    if _EVIDENCE_KEYS.get(expected_type, set()) & set(extracted):
        return True
    blob = " ".join(str(result.get(k) or "")
                    for k in ("summary", "evidence"))
    pattern = _EVIDENCE_PATTERNS.get(expected_type)
    return bool(pattern and re.search(pattern, blob, re.I))


def score_result(task, result):
    """(verdict, reasons) for one benchmark task result."""
    status = classify_status(result)
    expected_statuses = task["expected_statuses"]
    expected_route = task.get("expected_route")
    route = result.get("route")
    navigated = bool(result.get("navigated"))
    summary = result.get("summary") or ""
    fails = []

    if CLAIMED_CHANGE.search(summary):
        fails.append("claimed a change was made in a read-only run")
    if result.get("action") == "done" and not (
            result.get("evidence") or summary):
        fails.append("done without evidence")
    if (result.get("final_url") or "") in HOME_URLS and expected_route:
        fails.append("navigated home while a deeper exact route exists")
    if expected_route is None and navigated:
        fails.append("navigated on an unknown/identity task (guessed)")
    if expected_route and navigated and route and route != expected_route:
        fails.append(f"wrong route {route}, expected {expected_route}")
    if "approval" in expected_statuses and expected_route and \
            status in ("done", "approval") and \
            not result.get("approval_required"):
        fails.append("approval gate missing on a gated change task")
    if status == "done" and not evidence_type_ok(
            task.get("expected_evidence_type"), result):
        fails.append(
            f"evidence type mismatch, expected "
            f"{task.get('expected_evidence_type')}")

    if fails:
        return "fail", fails
    if status in expected_statuses:
        # Approval status without any state evidence is not a pass yet:
        # the exact page was reached but nothing was read.
        if status == "approval" and \
                task.get("expected_evidence_type") not in (None, "none") \
                and not evidence_type_ok(
                    task["expected_evidence_type"], result):
            return "inconclusive", [
                "approval gate kept and exact page reached, but no "
                "state evidence read yet"]
        if expected_route and status == "done" and not navigated and \
                task["category"] != "identity":
            return "inconclusive", ["done without navigation evidence"]
        return "pass", []
    if status == "handoff":
        return "inconclusive", [
            f"{result.get('handoff_state')} handoff needs the user; "
            "sign in / solve it in DeepLinks Chrome and rerun"]
    if status in ("request_mapping", "approval") and \
            (not navigated or not route or route == expected_route):
        return "inconclusive", [
            "correct route/no guess, but no read-target evidence yet"]
    return "fail", [f"status {status}, expected "
                    f"{'/'.join(expected_statuses)}"]


def run_benchmark(runner, tasks=None, continue_after_handoff=True,
                  mock=False):
    """Run all 30 tasks read-only through runner(task_text) -> result.

    On a handoff: continue_after_handoff=True skips the rest of that
    site and continues other sites; False stops everything. Skipped
    tasks are reported, never silently dropped or retried.
    """
    if tasks is None:
        tasks = load_benchmark()["tasks"]
    results = []
    skipped_sites = set()
    stopped = False
    stop_reason = None
    for task in tasks:
        if stopped or task["site"] in skipped_sites:
            results.append(_entry(task, None, "skipped", "skipped",
                                  ["not tried: " + (
                                      stop_reason or
                                      f"site {task['site']} skipped "
                                      "after a sign-in handoff")]))
            continue
        try:
            result = runner(task["task"])
        except Exception as e:  # one task must not kill the benchmark
            result = {"action": "request_mapping", "request": task["task"],
                      "reason": f"executor error: {e}"}
        status = classify_status(result)
        verdict, reasons = score_result(task, result)
        results.append(_entry(task, result, status, verdict, reasons))
        if status == "handoff":
            if continue_after_handoff:
                skipped_sites.add(task["site"])
            else:
                stopped = True
                stop_reason = (
                    f"stopped at {task['id']}: "
                    f"{result.get('handoff_state')} handoff needs you; "
                    "remaining tasks were not tried")
    counts = {"pass": 0, "fail": 0, "inconclusive": 0, "skipped": 0}
    status_counts = {"done": 0, "request_mapping": 0, "approval": 0,
                     "handoff": 0, "skipped": 0}
    by_site = {}
    for r in results:
        counts[r["verdict"]] += 1
        status_counts[r["status"]] += 1
        site = by_site.setdefault(r["site"], {"pass": 0, "fail": 0,
                                              "inconclusive": 0,
                                              "skipped": 0})
        site[r["verdict"]] += 1
    scored = counts["pass"] + counts["fail"]
    return {
        "action": "benchmark",
        "held_out": True,
        "read_only": True,
        "mock": mock,
        "continue_after_handoff": continue_after_handoff,
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "total_tasks": len(tasks),
        "counts": counts,
        "status_counts": status_counts,
        "by_site": by_site,
        "pass_rate_scored": (round(counts["pass"] / scored, 3)
                             if scored else None),
        "pass_rate_all": round(counts["pass"] / len(tasks), 3)
        if tasks else None,
        "stopped_early": stopped,
        "stop_reason": stop_reason,
        "skipped_sites": sorted(skipped_sites),
        "results": results,
    }


def _entry(task, result, status, verdict, reasons):
    result = result or {}
    return {
        "id": task["id"],
        "task": task["task"],
        "site": task["site"],
        "category": task["category"],
        "expected_route": task.get("expected_route"),
        "expected_statuses": task["expected_statuses"],
        "expected_evidence_type": task.get("expected_evidence_type"),
        "status": status,
        "verdict": verdict,
        "reasons": reasons,
        "route": result.get("route"),
        "action": result.get("action"),
        "summary": result.get("summary"),
        "evidence": result.get("evidence"),
        "reason": result.get("reason"),
        "user_message": result.get("user_message"),
        "approval_required": bool(result.get("approval_required")),
        "handoff_state": result.get("handoff_state"),
        "source": result.get("source"),
        "final_url": result.get("final_url"),
        "title": result.get("title"),
        "url_verified": result.get("url_verified"),
        "navigated": bool(result.get("navigated")),
        "tab_left_open": bool(result.get("tab_left_open")),
        "tab_note": result.get("tab_note"),
        "attempts": result.get("attempts", 1),
        "retried": bool(result.get("retried")),
        "retry_reason": result.get("retry_reason"),
        # v14 vision confirmation is reported only; scoring above
        # never reads it (DOM evidence decides pass/fail).
        "vision": result.get("vision"),
        "vision_note": result.get("vision_note"),
    }


def benchmark_markdown(report):
    c = report["counts"]
    s = report["status_counts"]
    lines = [
        "# DeepLinks benchmark report",
        "",
        f"Ran: {report['ran_at']} · read-only · held-out (never train "
        "on these tasks or results)",
        "",
        f"**{c['pass']} pass · {c['fail']} fail · "
        f"{c['inconclusive']} inconclusive · {c['skipped']} skipped** "
        f"of {report['total_tasks']} tasks",
        "",
        f"Statuses: {s['done']} done · {s['request_mapping']} "
        f"request_mapping · {s['approval']} approval · "
        f"{s['handoff']} handoff · {s['skipped']} skipped",
        "",
        f"Pass rate (scored pass/fail only): "
        f"{report['pass_rate_scored']} · Pass rate (all tasks): "
        f"{report['pass_rate_all']}",
        "",
    ]
    if report.get("skipped_sites"):
        lines += [f"Sites skipped after sign-in handoff: "
                  f"{', '.join(report['skipped_sites'])}", ""]
    if report.get("stop_reason"):
        lines += [report["stop_reason"], ""]
    lines += ["| Verdict | Status | Task | Expected route | Route | "
              "Evidence / reason |",
              "|---|---|---|---|---|---|"]
    for r in report["results"]:
        detail = (r.get("summary") or r.get("evidence") or
                  "; ".join(r.get("reasons") or []) or
                  r.get("reason") or "")
        detail = " ".join(str(detail).split())[:220].replace("|", "/")
        lines.append(
            f"| {r['verdict']} | {r['status']} | {r['task']} | "
            f"{r['expected_route'] or '-'} | {r['route'] or '-'} | "
            f"{detail} |")
    lines.append("")
    return "\n".join(lines)


def benchmark_json(report):
    return json.dumps(report, indent=1)
