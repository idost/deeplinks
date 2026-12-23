#!/usr/bin/env python3
"""Offline tests: mock executor (fixture pages), no Chrome/model/network."""
import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app
import deeplinks
from capture import (extract_facebook_subscriptions, extract_gmail_filters,
                     extract_sam_entities, extract_x_notifications,
                     parse_page, polling_should_stop, route_evidence_ready)
from driver import (FixtureDriver, RawCDPDriver, flatten_frame_tree,
                    meaningful_evidence, merge_frame_texts)
from live import run_live


class RunTaskMockTest(unittest.TestCase):
    def test_followers_done_with_evidence(self):
        r = app.run_task("check my new followers", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertTrue(r.get("evidence"))
        self.assertIn("x.com/AKhodadad/followers", r["final_url"])

    def test_follower_count_done(self):
        r = app.run_task("how many followers do I have", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertIn("Followers", r["summary"])

    def test_identity_no_navigation(self):
        r = app.run_task("who are you", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertFalse(r["navigated"])
        self.assertIn("DeepLinks", r["summary"])

    def test_facebook_subscriptions_approval_gate_kept(self):
        r = app.run_task("turn off Facebook fan subscriptions", mock=True)
        self.assertTrue(r.get("approval_required"))
        # Read-only: never claims the change was made.
        self.assertNotIn("turned off", (r.get("summary") or "").lower())

    def test_unknown_request_mapping_never_guess(self):
        r = app.run_task("guess the settings address for me", mock=True)
        self.assertEqual(r["action"], "request_mapping")
        self.assertFalse(r.get("navigated"))

    def test_empty_task(self):
        r = app.run_task("  ", mock=True)
        self.assertEqual(r["action"], "request_mapping")

    def test_history_recorded(self):
        app.run_task("who are you", mock=True)
        self.assertTrue(any(h.get("request") == "who are you"
                            for h in app.get_history()))


class StatusTest(unittest.TestCase):
    def test_unreachable_services_give_exact_fixes(self):
        s = app.check_status(model_url="http://127.0.0.1:9/v1",
                             cdp_url="http://127.0.0.1:9")
        self.assertFalse(s["model_ok"])
        self.assertFalse(s["chrome_ok"])
        self.assertIn("deeplinks-v7-fused", s["model_fix"])
        self.assertIn("--remote-debugging-port=9223", s["chrome_fix"])
        self.assertIn("chrome-deeplinks-profile", s["chrome_fix"])


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                         app.make_handler(mock_default=True))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def _get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode()

    def test_page_has_textbox_and_examples(self):
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("DeepLinks", body)
        self.assertIn("check my new followers", body)
        self.assertIn("turn off Facebook fan subscriptions", body)
        self.assertIn("OpenRouter keys", body)

    def test_status_endpoint(self):
        status, body = self._get("/api/status")
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertIn("model_ok", data)
        self.assertIn("chrome_ok", data)
        self.assertTrue(data["mock"])

    def test_run_endpoint_mock_done(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/run",
            data=json.dumps({"task": "check my new followers"}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        self.assertEqual(data["action"], "done")
        self.assertTrue(data.get("evidence"))

    def test_history_endpoint(self):
        status, body = self._get("/api/history")
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(body), list)


class NormalizeInteractTest(unittest.TestCase):
    """v2 fix: follower-count model slip interact+exact URL, no selector."""

    def setUp(self):
        self.routes = deeplinks.load_registry()
        self.candidates = deeplinks.rank(
            "how many followers do I have", self.routes)

    def test_interact_exact_candidate_url_normalized(self):
        action, normalized = deeplinks.normalize_action(
            {"action": "interact", "type": "switch",
             "url": "https://x.com/AKhodadad", "reason": "x_profile"},
            self.candidates, "how many followers do I have")
        self.assertTrue(normalized)
        self.assertEqual(action, {"action": "navigate",
                                  "url": "https://x.com/AKhodadad",
                                  "reason": "x_profile"})

    def test_interact_invented_url_not_normalized(self):
        action, normalized = deeplinks.normalize_action(
            {"action": "interact", "url": "https://x.com/settings/guess"},
            self.candidates, "how many followers do I have")
        self.assertFalse(normalized)
        self.assertEqual(action["action"], "interact")

    def test_decide_source_model_normalized(self):
        orig = deeplinks.call_model
        deeplinks.call_model = lambda messages, **kw: json.dumps(
            {"action": "interact", "type": "switch",
             "url": "https://x.com/AKhodadad", "reason": "x_profile"})
        try:
            action, source = deeplinks.decide(
                "how many followers do I have", self.routes)
        finally:
            deeplinks.call_model = orig
        self.assertEqual(source, "model(normalized)")
        self.assertEqual(action["action"], "navigate")
        self.assertEqual(action["url"], "https://x.com/AKhodadad")

    def test_prompt_read_tasks_navigate_only(self):
        messages = deeplinks.build_prompt(
            "how many followers do I have", self.candidates)
        system = messages[0]["content"]
        self.assertIn("never interact for a read task", system)
        self.assertIn("navigate to the exact candidate URL only", system)
        self.assertIn("read_target=", messages[1]["content"])


class BatchTest(unittest.TestCase):
    def test_batch_mock_reports_per_route_no_changes(self):
        b = app.run_batch(mock=True)
        self.assertEqual(b["action"], "batch")
        self.assertTrue(b["read_only"])
        self.assertEqual(b["ran"], len(app.BATCH_TASKS))
        self.assertFalse(b["stopped_early"])
        by_route = {r["expected_route"]: r for r in b["results"]}
        self.assertEqual(by_route["x_followers"]["status"], "done")
        self.assertEqual(by_route["x_profile"]["status"], "done")
        # Gated route: state read only, reported as approval, never done-change.
        fb = by_route["facebook_subscriptions"]
        self.assertEqual(fb["status"], "approval")
        self.assertTrue(fb["approval_required"])
        # v7 fixtures: notifications/mentions/SAM/monetization extract.
        for route_id in ("x_notifications", "x_mentions", "sam_entities",
                         "facebook_monetization", "gmail_filters"):
            self.assertEqual(by_route[route_id]["status"], "done", route_id)
        # v9 fixtures: OpenRouter keys/credits + GitHub repo extract.
        for route_id in ("openrouter_keys", "openrouter_credits",
                         "github_mlx_lm"):
            self.assertEqual(by_route[route_id]["status"], "done", route_id)
        total = sum(b["counts"].values())
        self.assertEqual(total, b["ran"])

    def test_batch_stops_on_login_handoff(self):
        calls = []

        def runner(task):
            calls.append(task)
            if "notifications" in task:
                return {"action": "request_mapping", "request": task,
                        "route": "x_notifications",
                        "handoff_state": "login_wall",
                        "user_message": "sign in yourself",
                        "navigated": True}
            return {"action": "done", "request": task,
                    "summary": "ok", "evidence": "ok", "navigated": True}

        b = app.run_batch(mock=True, runner=runner,
                          continue_after_handoff=False)
        self.assertTrue(b["stopped_early"])
        self.assertEqual(b["results"][-1]["status"], "handoff")
        self.assertIn("x_mentions", b["skipped_routes"])
        self.assertEqual(len(calls), b["ran"])
        self.assertLess(b["ran"], len(app.BATCH_TASKS))

    def test_batch_tasks_rank_to_expected_routes(self):
        routes = deeplinks.load_registry()
        for route_id, task in app.BATCH_TASKS:
            top = deeplinks.rank(task, routes)
            self.assertTrue(top, task)
            self.assertEqual(top[0]["id"], route_id, task)


class BatchHttpTest(HttpTest):
    def test_page_has_batch_button(self):
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("Batch test core routes (read-only)", body)
        self.assertIn("batchexpansion", body)
        self.assertIn("batchcontinue", body)

    def test_batch_endpoint_mock(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/batch",
            data=b"{}", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        self.assertEqual(data["action"], "batch")
        self.assertEqual(data["ran"], len(app.BATCH_TASKS))
        self.assertIn("counts", data)


class TabLifecycleTest(unittest.TestCase):
    """v3: tab closes ONLY on done-with-evidence."""

    def setUp(self):
        self.routes = deeplinks.load_registry()
        self.by_id = {r["id"]: r for r in self.routes}

    def _fixture(self, route_id, html, final_url=None):
        url = self.by_id[route_id]["url"]
        entry = (final_url, html) if final_url else html
        return FixtureDriver(pages={url: entry})

    def test_login_handoff_keeps_tab_open(self):
        login = open(os.path.join(
            os.path.dirname(__file__), "..", "fixtures",
            "login_wall.html")).read()
        driver = self._fixture(
            "openrouter_keys", login,
            final_url="https://openrouter.ai/sign-in")
        r = run_live("OpenRouter keys", self.routes, driver, mock=True)
        self.assertEqual(r["action"], "request_mapping")
        self.assertEqual(r.get("handoff_state"), "login_wall")
        self.assertTrue(r["tab_left_open"])
        self.assertIn("Tab left open", r["tab_note"])
        self.assertEqual(len(driver.open_tabs), 1)
        self.assertEqual(driver.closed_tabs, [])

    def test_captcha_handoff_keeps_tab_open(self):
        captcha = open(os.path.join(
            os.path.dirname(__file__), "..", "fixtures",
            "captcha.html")).read()
        driver = self._fixture("sam_entities", captcha)
        r = run_live("SAM entities", self.routes, driver, mock=True)
        self.assertEqual(r["action"], "request_mapping")
        self.assertTrue(r["tab_left_open"])
        self.assertIn("Tab left open", r["tab_note"])
        self.assertEqual(len(driver.open_tabs), 1)
        self.assertEqual(driver.closed_tabs, [])

    def test_no_evidence_keeps_tab_open(self):
        blank = ("<html><head><title>Facebook</title></head>"
                 "<body></body></html>")
        driver = self._fixture("facebook_subscriptions", blank)
        r = run_live("turn off Facebook fan subscriptions",
                     self.routes, driver, mock=True)
        self.assertEqual(r["action"], "request_mapping")
        self.assertTrue(r.get("approval_required"))
        self.assertTrue(r["tab_left_open"])
        self.assertIn("Tab left open", r["tab_note"])
        self.assertIn("sign in / inspect", r["tab_note"])
        # v12: retried once; first tab closed for reload, final stays open
        self.assertTrue(r["retried"]); self.assertEqual(r["attempts"], 2)
        self.assertEqual(len(driver.open_tabs), 1)
        self.assertEqual(len(driver.closed_tabs), 1)

    def test_flaky_known_route_retries_and_succeeds(self):
        page = open(os.path.join(os.path.dirname(__file__), "..",
                    "fixtures", "x_followers.html")).read()
        blank = "<html><head><title>X</title></head><body></body></html>"
        url = self.by_id["x_followers"]["url"]
        class Flaky(FixtureDriver):
            def __init__(self):
                super().__init__(pages={url: page}); self.calls=[]
            def navigate(self, u, timeout_s=30, evidence_wait_s=None):
                self.calls.append((u,timeout_s,evidence_wait_s))
                if len(self.calls)==1:
                    self.pages={u: blank}
                else:
                    self.pages={u: page}
                return super().navigate(u, timeout_s=timeout_s)
        driver=Flaky()
        r=run_live("check my new followers", self.routes, driver, mock=True)
        self.assertEqual(r["action"],"done"); self.assertTrue(r["retried"])
        self.assertEqual(r["attempts"],2); self.assertIn("after 1 retry",r["summary"])
        self.assertEqual(driver.calls[0][0],driver.calls[1][0])
        self.assertGreater(driver.calls[1][1],driver.calls[0][1])
        self.assertEqual(driver.calls[1][2],90.0)
        self.assertFalse(r["tab_left_open"])

    def test_login_handoff_not_retried(self):
        login = open(os.path.join(os.path.dirname(__file__), "..",
                     "fixtures", "login_wall.html")).read()
        driver = self._fixture("openrouter_keys", login,
                               final_url="https://openrouter.ai/sign-in")
        r = run_live("OpenRouter keys", self.routes, driver, mock=True)
        self.assertFalse(r["retried"]); self.assertEqual(r["attempts"],1)

    def test_done_with_evidence_closes_tab(self):
        page = open(os.path.join(
            os.path.dirname(__file__), "..", "fixtures",
            "x_followers.html")).read()
        driver = self._fixture("x_followers", page)
        r = run_live("check my new followers", self.routes, driver,
                     mock=True)
        self.assertEqual(r["action"], "done")
        self.assertTrue(r.get("evidence"))
        self.assertFalse(r["tab_left_open"])
        self.assertIn("Tab closed after evidence", r["tab_note"])
        self.assertEqual(driver.open_tabs, [])
        self.assertEqual(len(driver.closed_tabs), 1)

    def test_raw_cdp_finish_tab_closes_only_when_not_kept(self):
        driver = RawCDPDriver(cdp_url="http://127.0.0.1:9223")
        closed = []
        driver._close_tab = lambda tid, timeout: closed.append(tid)
        captured = {"has_tab": True, "tab_id": "tab-1",
                    "_tab_handle": {"target_id": "tab-1",
                                    "timeout_s": 30}}
        self.assertTrue(driver.finish_tab(captured, keep_open=True))
        self.assertEqual(closed, [])
        self.assertFalse(driver.finish_tab(captured, keep_open=False))
        self.assertEqual(closed, ["tab-1"])

    def test_batch_report_carries_tab_note(self):
        def runner(task):
            return {"action": "request_mapping", "request": task,
                    "route": "openrouter_keys",
                    "handoff_state": "login_wall",
                    "user_message": "sign in yourself",
                    "tab_left_open": True,
                    "tab_note": "Tab left open in DeepLinks Chrome",
                    "navigated": True}
        b = app.run_batch(mock=True, runner=runner)
        self.assertTrue(b["results"][0]["tab_left_open"])
        self.assertIn("Tab left open", b["results"][0]["tab_note"])

    def test_page_renders_tab_note(self):
        self.assertIn("r.tab_note", app.PAGE)
        self.assertIn("stay open if a site needs sign-in", app.PAGE)


class GmailFrameCaptureTest(unittest.TestCase):
    """v4: Gmail filters live in a child frame; capture must merge it.

    Live failure: exact URL, title Gmail, main body_text_length=62,
    request_mapping, while the user saw the filters list (including
    Matches: from:(sam.gov) to:(other@example.com) Do this: Delete it).
    """

    def test_gmail_filters_mock_done_with_frame_evidence(self):
        r = app.run_task("open Gmail filters", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertIn("5 Gmail filters", r["summary"])
        self.assertIn("Matches: from:(Lyndria.Bland@lcps.org)",
                      r["evidence"])
        self.assertEqual(r["extracted"]["filter_count"], 5)
        self.assertTrue(any("sam.gov" in f and "other@example.com" in f
                            and "Delete it" in f
                            for f in r["extracted"]["first_filters"]))
        diag = r["capture_diagnostics"]
        self.assertGreaterEqual(diag["frame_count"], 2)
        self.assertGreaterEqual(diag["frames_with_text"], 1)
        self.assertGreater(diag["frame_text_length"], 0)
        # Done-with-evidence still closes the tab.
        self.assertFalse(r["tab_left_open"])

    def test_fixture_driver_merges_iframe_srcdoc_text(self):
        routes = deeplinks.load_registry()
        url = next(r["url"] for r in routes if r["id"] == "gmail_filters")
        html = open(os.path.join(os.path.dirname(__file__), "..",
                                 "fixtures", "gmail_filters.html")).read()
        captured = FixtureDriver(pages={url: html}).navigate(url)
        self.assertIn("following filters are applied", captured["text"])
        self.assertIn("sam.gov", captured["text"])
        self.assertTrue(meaningful_evidence(captured["text"]))
        self.assertEqual(captured["diagnostics"]["child_frame_count"], 1)

    def test_parse_page_includes_srcdoc_text(self):
        html = open(os.path.join(os.path.dirname(__file__), "..",
                                 "fixtures", "gmail_filters.html")).read()
        page = parse_page(html)
        self.assertIn("Matches: from:(sam.gov)", page["text"])

    def test_extract_gmail_filters_pairs_and_count(self):
        text = ("The following filters are applied to all incoming mail: "
                "Matches: from:(a@example.com) Do this: Delete it "
                "edit delete Matches: from:(sam.gov) "
                "to:(other@example.com) Do this: Delete it edit delete "
                "Select: All, None Create a new filter")
        out = extract_gmail_filters(text)
        self.assertEqual(out["filter_count"], 2)
        self.assertEqual(out["first_filters"][0],
                         "Matches: from:(a@example.com) | "
                         "Do this: Delete it")
        self.assertIn("other@example.com", out["first_filters"][1])
        self.assertEqual(extract_gmail_filters("Gmail Loading"), {})

    def test_flatten_frame_tree_and_merge(self):
        tree = {"frame": {"id": "main", "url": "https://mail.google.com/"},
                "childFrames": [
                    {"frame": {"id": "settings", "url": "about:blank"},
                     "childFrames": [
                         {"frame": {"id": "deep", "url": "about:blank"}}]},
                    {"frame": {"id": "ads", "url": "about:blank"}}]}
        self.assertEqual([f["id"] for f in flatten_frame_tree(tree)],
                         ["main", "settings", "deep", "ads"])
        self.assertEqual(flatten_frame_tree(None), [])
        merged = merge_frame_texts("Gmail Loading",
                                   ["filters list", "filters list", ""])
        self.assertEqual(merged, "Gmail Loading\nfilters list")

    def test_batch_gmail_filters_done(self):
        b = app.run_batch(mock=True)
        by_route = {r["expected_route"]: r for r in b["results"]}
        self.assertEqual(by_route["gmail_filters"]["status"], "done")
        self.assertIn("Gmail filters",
                      by_route["gmail_filters"]["summary"])


if __name__ == "__main__":
    unittest.main()


class DynamicTemplateTest(unittest.TestCase):
    """v5: executor-generated search deep links, closed-world validated."""

    def setUp(self):
        self.routes = deeplinks.load_registry()

    def test_gmail_to_person_exact_url(self):
        c = deeplinks.dynamic_candidates("list my emails to Asar Hakimi")
        self.assertEqual(len(c), 1)
        self.assertEqual(c[0]["id"], "gmail_search")
        self.assertEqual(c[0]["query"], "to:(Asar Hakimi)")
        self.assertEqual(
            c[0]["url"],
            "https://mail.google.com/mail/u/0/#search/to:(Asar%20Hakimi)")
        self.assertTrue(deeplinks.validate_template_url(c[0]["url"], c[0]))
        # Dynamic candidate outranks inbox/home.
        top = deeplinks.candidates_for("list my emails to Asar Hakimi",
                                       self.routes)
        self.assertEqual(top[0]["id"], "gmail_search")
        self.assertNotIn("gmail_inbox", [r["id"] for r in top])

    def test_gmail_from_about_subject(self):
        cases = {
            "emails from sam.gov": "from:(sam.gov)",
            "emails about SAM validation": '"SAM validation"',
            "emails with subject invoice 50899": "subject:(invoice 50899)",
        }
        for task, query in cases.items():
            c = deeplinks.dynamic_candidates(task)
            self.assertEqual(c[0]["query"], query, task)
            self.assertTrue(deeplinks.validate_template_url(c[0]["url"], c[0]))

    def test_x_and_github_search_and_repo(self):
        x = deeplinks.dynamic_candidates("search X for DeepLinks")[0]
        self.assertEqual(x["url"], "https://x.com/search?q=DeepLinks"
                                   "&src=typed_query&f=live")
        gh = deeplinks.dynamic_candidates("search GitHub repos for mlx")[0]
        self.assertEqual(gh["url"], "https://github.com/search?q=mlx"
                                    "&type=repositories")
        repo = deeplinks.dynamic_candidates(
            "open github repo ml-explore/mlx-lm")[0]
        self.assertEqual(repo["url"], "https://github.com/ml-explore/mlx-lm")
        for c in (x, gh, repo):
            self.assertTrue(deeplinks.validate_template_url(c["url"], c))

    def test_model_cannot_invent_template_variant(self):
        candidates = deeplinks.candidates_for(
            "list my emails to Asar Hakimi", self.routes)
        for bad in (
                "https://mail.google.com/mail/u/0/#search/to:(Someone%20Else)",
                "https://evil.example/mail/u/0/#search/to:(Asar%20Hakimi)",
                "https://mail.google.com/mail/u/0/#inbox"):
            ok, _ = deeplinks.validate(
                {"action": "navigate", "url": bad}, candidates,
                "list my emails to Asar Hakimi")
            self.assertFalse(ok, bad)
        # Model inventing a variant falls back to executor-generated URL.
        orig = deeplinks.call_model
        deeplinks.call_model = lambda messages, **kw: json.dumps(
            {"action": "navigate",
             "url": "https://mail.google.com/mail/u/0/#search/to:(Other)"})
        try:
            action, source = deeplinks.decide(
                "list my emails to Asar Hakimi", self.routes)
        finally:
            deeplinks.call_model = orig
        self.assertEqual(source, "fallback(rejected)")
        self.assertIn("to:(Asar%20Hakimi)", action["url"])

    def test_change_and_url_smuggling_no_template(self):
        self.assertEqual(deeplinks.dynamic_candidates(
            "send email to Asar Hakimi"), [])
        self.assertEqual(deeplinks.dynamic_candidates(
            "list my emails to https://evil.example/x"), [])

    def test_gmail_search_mock_done_with_evidence(self):
        r = app.run_task("list my emails to Asar Hakimi", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["route"], "gmail_search")
        self.assertEqual(r["extracted"]["search_count"], 3)
        self.assertIn("Asar Hakimi", r["summary"])
        self.assertFalse(r["tab_left_open"])

    def test_gmail_search_no_evidence_tab_open(self):
        cand = deeplinks.dynamic_candidates("list my emails to Asar Hakimi")[0]
        driver = FixtureDriver(pages={cand["url"]: (
            cand["url"],
            "<html><head><title>Gmail</title></head>"
            "<body>Loading</body></html>")})
        r = run_live("list my emails to Asar Hakimi", self.routes,
                     driver, mock=True)
        self.assertEqual(r["action"], "request_mapping")
        self.assertTrue(r["tab_left_open"])

    def test_github_search_mock_evidence(self):
        r = app.run_task("search GitHub repos for mlx", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertIn("ml-explore/mlx-lm",
                      r["extracted"]["first_repositories"])


class GmailSearchManyTest(unittest.TestCase):
    """v6: live Gmail search "1-25 of many", innerText only 198 chars.

    Screenshot showed results; app returned request_mapping with
    body_text_length=198 (another run 5), html_length=4830879,
    polls=96, wait_ms=25294, frames=2, frames_with_text=0,
    meaningful_evidence_found=False, tab left open. Fixes: "of many"
    range is evidence, DOM textContent/row/aria capture, up to 60s Gmail
    evidence wait.
    """

    def setUp(self):
        self.routes = deeplinks.load_registry()
        self.cand = deeplinks.dynamic_candidates(
            "list my emails to Asar Hakimi")[0]

    def test_meaningful_evidence_of_many(self):
        self.assertTrue(meaningful_evidence("1\u201325 of many"))
        self.assertTrue(meaningful_evidence("1-25 of many"))
        self.assertTrue(meaningful_evidence("1\u20133 of 3"))
        # Query/search-box text alone is never evidence.
        self.assertFalse(meaningful_evidence(
            "Search mail to:(Asar Hakimi) Loading"))

    def test_extract_range_many_no_invented_total(self):
        from capture import extract_search_evidence
        page = parse_page(
            "<html><body>Loading"
            "<div aria-label='1\u201325 of many'></div>"
            "<table><tr aria-label='Asar Hakimi Meeting notes Dec 18'>"
            "</tr></table></body></html>")
        page["rows"] = ["Asar Hakimi Meeting notes Dec 18",
                        "to:(Asar Hakimi)"]
        out = extract_search_evidence(page, self.cand)
        self.assertEqual(out["search_range"], "1\u201325 of many")
        self.assertNotIn("search_count", out)
        self.assertIn("total not counted", out["search_state"])
        self.assertEqual(out["first_results"],
                         ["Asar Hakimi Meeting notes Dec 18"])

    def test_query_alone_never_counts(self):
        from capture import extract_search_evidence
        page = parse_page(
            "<html><body>Search mail to:(Asar Hakimi)</body></html>")
        self.assertEqual(extract_search_evidence(page, self.cand), {})
        driver = FixtureDriver(pages={self.cand["url"]: (
            self.cand["url"],
            "<html><head><title>Gmail</title></head><body>"
            "Search mail to:(Asar Hakimi) Loading</body></html>")})
        r = run_live("list my emails to Asar Hakimi", self.routes,
                     driver, mock=True)
        self.assertEqual(r["action"], "request_mapping")
        self.assertTrue(r["tab_left_open"])

    def test_fixture_structured_rows_and_aria_merged(self):
        html = ("<html><head><title>Search results - Gmail</title></head>"
                "<body>Loading"
                "<div aria-label='1\u201325 of many'></div>"
                "<table>"
                "<tr aria-label='Asar Hakimi Meeting notes Dec 18'></tr>"
                "<tr><td>Asar Hakimi</td><td>Documents</td>"
                "<td>Dec 15</td></tr></table>"
                "<div role='row'>Asar Hakimi Re: Visit Dec 10</div>"
                "</body></html>")
        captured = FixtureDriver(
            pages={self.cand["url"]: html}).navigate(self.cand["url"])
        self.assertTrue(meaningful_evidence(captured["text"]))
        self.assertIn("1\u201325 of many", captured["text"])
        self.assertGreaterEqual(len(captured["rows"]), 3)
        self.assertTrue(any("Meeting notes" in r
                            for r in captured["rows"]))
        diag = captured["diagnostics"]
        self.assertGreaterEqual(diag["row_count"], 3)
        self.assertGreater(diag["row_text_length"], 0)
        self.assertGreaterEqual(diag["aria_label_count"], 1)
        self.assertTrue(diag["meaningful_evidence_found"])

    def test_gmail_search_many_mock_done_with_rows(self):
        html = ("<html><head><title>Search results - Gmail</title></head>"
                "<body>Loading"
                "<div aria-label='1\u201325 of many'></div>"
                "<table><tr><td>Asar Hakimi</td><td>Meeting notes</td>"
                "<td>Dec 18</td></tr></table></body></html>")
        driver = FixtureDriver(pages={self.cand["url"]: html})
        r = run_live("list my emails to Asar Hakimi", self.routes,
                     driver, mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["extracted"]["search_range"],
                         "1\u201325 of many")
        self.assertNotIn("search_count", r["extracted"])
        self.assertIn("Asar Hakimi", r["summary"])
        self.assertIn("of many", r["summary"])
        self.assertTrue(r["extracted"]["first_results"])
        self.assertFalse(r["tab_left_open"])

    def test_range_only_is_honest_done(self):
        html = ("<html><head><title>Gmail</title></head><body>"
                "<div aria-label='1\u201325 of many'></div>"
                "</body></html>")
        driver = FixtureDriver(pages={self.cand["url"]: html})
        r = run_live("list my emails to Asar Hakimi", self.routes,
                     driver, mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["extracted"]["search_range"],
                         "1\u201325 of many")
        self.assertNotIn("first_results", r["extracted"])

    def test_evidence_wait_route_aware(self):
        from driver import evidence_wait_for
        gmail_search = self.cand["url"]
        gmail_filters = next(r["url"] for r in self.routes
                             if r["id"] == "gmail_filters")
        self.assertEqual(evidence_wait_for(gmail_search, 25.0, 75), 60.0)
        self.assertEqual(evidence_wait_for(gmail_filters, 25.0, 75), 60.0)
        # Capped by caller timeout; other routes unchanged.
        self.assertEqual(evidence_wait_for(gmail_search, 25.0, 30), 30)
        self.assertEqual(evidence_wait_for(
            "https://x.com/AKhodadad", 25.0, 75), 25.0)
        self.assertEqual(evidence_wait_for(
            "https://mail.google.com/mail/u/0/#inbox", 25.0, 75), 25.0)

    def test_merge_capture_texts_rows_and_dedup(self):
        from driver import merge_capture_texts
        merged = merge_capture_texts(
            "Loading", "1\u201325 of many Asar Hakimi Meeting notes",
            ["Asar Hakimi Meeting notes Dec 18",
             "Asar Hakimi Meeting notes Dec 18"],
            ["1\u201325 of many"])
        self.assertTrue(meaningful_evidence(merged))
        self.assertEqual(
            merged.count("Asar Hakimi Meeting notes Dec 18"), 1)

    def test_backends_share_dom_extract_and_timeouts_coherent(self):
        import inspect
        import driver as driver_mod
        for expr in (RawCDPDriver._POLL_EXPR, RawCDPDriver._CAPTURE_EXPR,
                     RawCDPDriver._FRAME_TEXT_EXPR):
            self.assertIn("textContent", expr)
            self.assertIn('[role="row"],tr', expr)
            self.assertIn("aria-label", expr)
        self.assertIn("_DOM_EXTRACT_JS",
                      inspect.getsource(driver_mod.PlaywrightDriver.navigate))
        self.assertIn("evidence_wait_for",
                      inspect.getsource(driver_mod.PlaywrightDriver.navigate))
        self.assertEqual(
            inspect.signature(app.run_task).parameters["timeout_s"].default,
            75)
        self.assertEqual(
            inspect.signature(app.run_batch).parameters["timeout_s"].default,
            75)
        self.assertIn("retry once with a longer wait", app.PAGE)
        self.assertIn("60 seconds", app.PAGE)


class FormFillingTest(unittest.TestCase):
    """v6: detect fields, fill user values only, submit approval gate."""

    def setUp(self):
        self.routes = deeplinks.load_registry()
        self.url = next(r["url"] for r in self.routes
                        if r["id"] == "github_mlx_lm")
        with open(os.path.join(os.path.dirname(__file__), "..", "fixtures", "form.html")) as f:
            self.html = f.read()

    def _run(self, values, approval=None):
        driver = FixtureDriver(pages={self.url: self.html})
        return run_live("mlx-lm", self.routes, driver, mock=True,
                        form_values=values, submit_approval=approval)

    def test_detect_fields_labels_types_required(self):
        from forms import detect_form_fields
        fields = detect_form_fields(self.html)
        by_label = {f["label"]: f for f in fields}
        self.assertTrue(by_label["Full name"]["required"])
        self.assertEqual(by_label["Email"]["type"], "email")
        self.assertEqual(by_label["Topic"]["type"], "select")
        self.assertIn("Housing", by_label["Topic"]["options"])
        self.assertFalse(by_label["Password"]["fillable"])

    def test_detect_only_no_values(self):
        r = self._run({})
        self.assertEqual(r["action"], "request_mapping")
        self.assertIn("Full name", r["evidence"])
        self.assertTrue(r["tab_left_open"])

    def test_fill_user_values_only_not_submitted(self):
        r = self._run({"Full name": "Test User",
                       "Email": "test@example.com",
                       "Password": "secret", "Unknown": "x"})
        self.assertEqual(r["action"], "done")
        self.assertIn("Full name=Test User", r["summary"])
        self.assertIn("Email=test@example.com", r["summary"])
        self.assertFalse(r["submitted"])
        self.assertTrue(r["approval_required"])
        self.assertTrue(r["tab_left_open"])
        self.assertEqual(r["form_plan"]["unmatched_values"], ["Unknown"])
        self.assertEqual(len(r["form_plan"]["refused"]), 1)
        self.assertNotIn("secret", r["summary"])

    def test_bare_yes_never_submits(self):
        r = self._run({"Full name": "Test User",
                       "Email": "test@example.com"}, approval="yes")
        self.assertFalse(r["submitted"])
        self.assertIn("bare approval rejected", r["next"])

    def test_missing_required_blocks_submit(self):
        r = self._run({"Full name": "Test User"},
                      approval="I approve submitting this form to github.com")
        self.assertFalse(r["submitted"])
        self.assertIn("Email", r["next"])

    def test_explicit_approval_submits_with_confirmation(self):
        r = self._run({"Full name": "Test User",
                       "Email": "test@example.com"},
                      approval="I approve submitting this form to github.com")
        self.assertTrue(r["submitted"])
        self.assertIn("Confirmation A-123", r["summary"])
        self.assertTrue(r["tab_left_open"])

    def test_approval_must_name_destination(self):
        from forms import validate_submit_approval
        ok, reason = validate_submit_approval(
            "I approve submitting this form", "https://example.com/apply",
            "form_route")
        self.assertFalse(ok)
        self.assertIn("destination", reason)


class RouteEvidencePollingTest(unittest.TestCase):
    """v7: poll for the route read target, not generic meaningful text.

    Live batch: x_notifications body 6010 polls 15 wait 3614ms,
    x_mentions 1538/11/2683ms, facebook_subscriptions 2089/25/6321ms,
    gmail_filters 786/17/4546ms frames_with_text=0, sam_entities
    5759/96/25073ms title "SAM.gov | Entity Workspace" -- all exact
    page, all request_mapping. facebook_monetization extracted
    "subscriptions: Available to set up (not active)".
    """

    def test_generic_meaningful_text_is_not_route_evidence(self):
        cases = [
            ("https://x.com/notifications",
             "Home Explore Notifications All Verified Mentions "
             "Who to follow Jane @janedoe Follow @AKhodadad"),
            ("https://x.com/notifications/mentions",
             "Notifications All Verified Mentions @AKhodadad"),
            ("https://www.facebook.com/professional_dashboard/"
             "monetization/subscriptions",
             "Facebook Professional dashboard Monetization "
             "Subscriptions Earnings Payouts"),
            ("https://mail.google.com/mail/u/0/#settings/filters",
             "Gmail Inbox 1,411 Compose Search mail Settings"),
            ("https://sam.gov/workspace/em/entities",
             "SAM.gov Entity Workspace Entities Register entity Search"),
        ]
        for url, text in cases:
            self.assertFalse(route_evidence_ready(url, text), url)
            stop, _reason = polling_should_stop(url, url, text)
            self.assertFalse(stop, url)

    def test_route_evidence_and_handoff_stop_polling(self):
        stop, reason = polling_should_stop(
            "https://x.com/notifications", "https://x.com/notifications",
            "Jane Doe @janedoe · 2h liked your post")
        self.assertTrue(stop)
        self.assertEqual(reason, "route_evidence")
        stop, reason = polling_should_stop(
            "https://openrouter.ai/settings/keys",
            "https://openrouter.ai/sign-in", "Sign in to continue")
        self.assertTrue(stop)
        self.assertEqual(reason, "handoff:login_wall")

    def test_extract_x_notifications_and_mentions(self):
        out = extract_x_notifications(
            "Home Explore Notifications All Verified Mentions\n"
            "Jane Doe\n@janedoe · 2h\nliked your post\nHello\n"
            "Bob Smith\n@bobsmith followed you\n"
            "Who to follow\nSuggested @suggested Follow")
        self.assertIn("@janedoe", out["notification_handles"])
        self.assertIn("@bobsmith", out["notification_handles"])
        self.assertNotIn("@suggested", out["notification_handles"])
        self.assertTrue(any("liked your post" in n
                            for n in out["first_notifications"]))
        mentions = extract_x_notifications(
            "Jane Doe @janedoe · 1h @AKhodadad please review this",
            mentions=True)
        self.assertIn("please review", mentions["first_mentions"][0])
        self.assertEqual(extract_x_notifications(
            "Notifications All Verified Mentions @AKhodadad"), {})

    def test_extract_sam_entities_name_status_uei(self):
        out = extract_sam_entities(
            "SAM.gov Entity Workspace My Entities Example LLC "
            "UEI ABC123DEF456 Status Pending ID Assignment")
        self.assertEqual(out["sam_entity_name"], "Example LLC")
        self.assertEqual(out["sam_status"], "Pending ID Assignment")
        self.assertEqual(out["sam_uei"], "ABC123DEF456")
        row = extract_sam_entities(
            "", ["Example LLC | UEI: ABC123DEF456 | Entity Under Review"])
        self.assertEqual(row["sam_status"], "Entity Under Review")
        self.assertEqual(extract_sam_entities(
            "SAM.gov Entity Workspace Entities Register entity"), {})

    def test_extract_facebook_subscriptions_variants(self):
        cases = {
            "Subscriptions Available to set up":
                "Available to set up (not active)",
            "Subscriptions Let your fans support you Set up":
                "set-up offered (not active)",
            "Subscriptions are paused": "paused / not active",
            "Turn off subscriptions 12 subscribers":
                "active (12 subscribers)",
            "Subscriptions not eligible": "not eligible / not available",
        }
        for text, state in cases.items():
            self.assertEqual(
                extract_facebook_subscriptions(text)["subscriptions_state"],
                state, text)
        self.assertEqual(extract_facebook_subscriptions(
            "Monetization Subscriptions Earnings"), {})

    def test_extract_gmail_filters_row_fallback(self):
        out = extract_gmail_filters("", [
            "from:(sam.gov) to:(other@example.com) Delete it edit delete"])
        self.assertEqual(out["filter_count"], 1)
        self.assertIn("other@example.com", out["first_filters"][0])

    def test_mock_tasks_done_with_new_extractors(self):
        notif = app.run_task("x notifications", mock=True)
        self.assertEqual(notif["action"], "done")
        self.assertIn("first notifications:", notif["summary"])
        self.assertIn("@janedoe", notif["evidence"])
        mentions = app.run_task("who mentioned me", mock=True)
        self.assertEqual(mentions["action"], "done")
        self.assertIn("first mentions:", mentions["summary"])
        sam = app.run_task("SAM entities", mock=True)
        self.assertEqual(sam["action"], "done")
        self.assertIn("Example LLC", sam["summary"])
        self.assertIn("Pending ID Assignment", sam["summary"])
        self.assertIn("UEI ABC123DEF456", sam["summary"])
        monetization = app.run_task("facebook monetization", mock=True)
        self.assertEqual(monetization["action"], "done")
        self.assertIn("Available to set up (not active)",
                      monetization["summary"])

    def test_structured_cells_and_snippets_captured(self):
        from driver import _structured_of_html
        base = os.path.join(os.path.dirname(__file__), "..", "fixtures")
        with open(os.path.join(base, "x_notifications.html")) as f:
            rows, _arias, snippets = _structured_of_html(f.read())
        self.assertTrue(any("liked your post" in r for r in rows))
        self.assertTrue(any("liked your" in s for s in snippets))
        with open(os.path.join(base, "sam_entities.html")) as f:
            rows, _arias, snippets = _structured_of_html(f.read())
        self.assertTrue(any("ABC123DEF456" in s for s in snippets))
        with open(os.path.join(base, "gmail_filters.html")) as f:
            rows, _arias, snippets = _structured_of_html(f.read())
        self.assertTrue(any("Matches: from:(sam.gov)" in s
                            for s in snippets))

    def test_backends_poll_for_route_evidence(self):
        import inspect
        import driver as driver_mod
        for backend in (driver_mod.RawCDPDriver,
                        driver_mod.PlaywrightDriver):
            src = inspect.getsource(backend.navigate)
            self.assertIn("polling_should_stop", src)
            self.assertIn("route_evidence", src)
        cdp_src = inspect.getsource(driver_mod.RawCDPDriver.navigate)
        # Frames are checked while the read target is missing, Gmail
        # every poll -- not only when generic text is absent.
        self.assertIn('route_id == "gmail_filters"', cdp_src)
        self.assertIn("polls % 4 == 1", cdp_src)
        self.assertIn("cellInnerDiv", driver_mod._DOM_EXTRACT_JS)
        self.assertIn("snippets", driver_mod._DOM_EXTRACT_JS)
        self.assertIn("Matches:", driver_mod._DOM_EXTRACT_JS)

    def _fake_cdp(self, poll_texts, frame_text=None):
        """RawCDPDriver with scripted poll responses (no Chrome)."""
        import driver as driver_mod
        state = {"poll": 0, "request": None}

        class FakeWS:
            def __init__(self, ws_url, timeout_s=30):
                pass

            def send_text(self, payload):
                state["request"] = json.loads(payload)

            def recv_text(self):
                req = state["request"]
                method = req["method"]
                result = {}
                if method == "Page.getFrameTree":
                    tree = {"frame": {"id": "main"}}
                    if frame_text is not None:
                        tree["childFrames"] = [{"frame": {"id": "child"}}]
                    result = {"frameTree": tree}
                elif method == "Page.createIsolatedWorld":
                    result = {"executionContextId": 99}
                elif method == "Runtime.evaluate":
                    expr = req["params"]["expression"]
                    if "__deeplinks_frame__" in expr:
                        value = {"href": "about:blank", "title": "",
                                 "text": frame_text or "", "domText": "",
                                 "rows": [], "snippets": [],
                                 "ariaLabels": []}
                    elif "__deeplinks_poll__" in expr:
                        idx = min(state["poll"], len(poll_texts) - 1)
                        state["poll"] += 1
                        text = poll_texts[idx]
                        value = {
                            "href": state["url"], "title": "X",
                            "ready": "complete", "htmlLength": 1000 + idx,
                            "textLength": len(text), "bodyText": text,
                            "domText": "", "rows": [], "snippets": [],
                            "ariaLabels": [], "textContentLength": 0,
                            "rowCount": 0, "rowTextLength": 0,
                            "snippetCount": 0, "ariaLabelCount": 0,
                            "visibilityState": "visible", "hidden": False,
                            "hasFocus": True, "rootChildren": 1,
                            "scriptCount": 1}
                    else:  # capture
                        text = poll_texts[-1]
                        value = {
                            "href": state["url"], "title": "X",
                            "ready": "complete", "text": text,
                            "domText": "", "rows": [], "snippets": [],
                            "ariaLabels": [], "textContentLength": 0,
                            "rowCount": 0, "rowTextLength": 0,
                            "snippetCount": 0, "ariaLabelCount": 0,
                            "html": "<html><body>" + text + "</body></html>",
                            "visibilityState": "visible", "hidden": False,
                            "hasFocus": True, "rootChildren": 1,
                            "scriptCount": 1}
                    result = {"result": {"value": json.dumps(value)}}
                return json.dumps({"id": req["id"], "result": result})

            def close(self):
                pass

        driver = RawCDPDriver(cdp_url="http://127.0.0.1:9223",
                              settle_s=0, poll_interval_s=0.01,
                              evidence_wait_s=5)
        orig_ws = driver_mod._WebSocketClient
        driver_mod._WebSocketClient = FakeWS
        driver._create_tab = lambda url, timeout: ("tab-1", "ws://x")
        driver._activate_tab = lambda tid, timeout: 200
        return driver, state, driver_mod, orig_ws

    def test_cdp_polling_does_not_stop_on_generic_text(self):
        generic = ("Home Explore Notifications All Verified Mentions "
                   "Who to follow Jane @janedoe Follow")
        evidence = "Jane Doe @janedoe · 2h liked your post"
        driver, state, driver_mod, orig_ws = self._fake_cdp(
            [generic, generic, evidence, evidence])
        state["url"] = "https://x.com/notifications"
        try:
            captured = driver.navigate(state["url"], timeout_s=10)
        finally:
            driver_mod._WebSocketClient = orig_ws
        # Old rule stopped on poll 1 (generic handle = meaningful).
        self.assertGreaterEqual(captured["diagnostics"]["polls"], 3)
        self.assertEqual(captured["diagnostics"]["polling_stop_reason"],
                         "route_evidence")
        self.assertTrue(captured["diagnostics"]["route_evidence_found"])

    def test_cdp_gmail_frames_checked_despite_generic_text(self):
        generic = "Gmail Inbox 1,411 Compose Search mail Settings"
        frame = ("The following filters are applied to all incoming "
                 "mail: Matches: from:(sam.gov) "
                 "to:(other@example.com) Do this: Delete it")
        driver, state, driver_mod, orig_ws = self._fake_cdp(
            [generic, generic], frame_text=frame)
        state["url"] = "https://mail.google.com/mail/u/0/#settings/filters"
        try:
            captured = driver.navigate(state["url"], timeout_s=10)
        finally:
            driver_mod._WebSocketClient = orig_ws
        self.assertIn("Matches: from:(sam.gov)", captured["text"])
        self.assertEqual(captured["diagnostics"]["polling_stop_reason"],
                         "route_evidence")
        self.assertGreaterEqual(
            captured["diagnostics"]["frames_with_text"], 1)


class BenchmarkTest(unittest.TestCase):
    """App v8: 30 held-out real tasks, read-only, scored pass/fail."""

    def test_benchmark_json_30_held_out_all_categories(self):
        from benchmark import load_benchmark
        doc = load_benchmark()
        tasks = doc["tasks"]
        self.assertEqual(len(tasks), 30)
        self.assertTrue(doc["held_out"])
        self.assertIn("Never train", doc["note"])
        cats = {t["category"] for t in tasks}
        self.assertTrue({"read", "dynamic_search", "identity", "unknown",
                         "approval", "combined"} <= cats)
        sites = {t["site"] for t in tasks}
        self.assertTrue({"x", "facebook", "gmail", "sam", "openrouter",
                         "github"} <= sites)
        for t in tasks:
            self.assertTrue(t["read_only"])
            self.assertTrue(t["expected_statuses"])
            self.assertTrue(t["expected_evidence_type"])
        ids = [t["id"] for t in tasks]
        self.assertEqual(len(ids), len(set(ids)))

    def test_benchmark_tasks_rank_to_expected_routes(self):
        from benchmark import load_benchmark
        routes = deeplinks.load_registry()
        for t in load_benchmark()["tasks"]:
            if t["expected_route"] is None:
                continue
            cands = deeplinks.candidates_for(t["task"], routes)
            self.assertTrue(cands, t["id"])
            self.assertEqual(cands[0]["id"], t["expected_route"], t["id"])

    def test_combined_first_task_only(self):
        routes = deeplinks.load_registry()
        self.assertEqual(
            deeplinks.first_task_segment(
                "turn off Facebook fan subscriptions and create a "
                "Gmail filter for 8am.media to trash", routes),
            "turn off Facebook fan subscriptions")
        self.assertEqual(
            deeplinks.first_task_segment(
                "check my new followers and open Gmail filters", routes),
            "check my new followers")
        # Not a combined task: untouched.
        self.assertEqual(
            deeplinks.first_task_segment(
                "list my emails to Asar Hakimi", routes),
            "list my emails to Asar Hakimi")

    def test_mock_benchmark_scores_no_failures(self):
        b = app.run_benchmark_app(mock=True)
        self.assertEqual(b["action"], "benchmark")
        self.assertEqual(b["total_tasks"], 30)
        self.assertTrue(b["held_out"] and b["read_only"])
        self.assertEqual(b["counts"]["fail"], 0, b["results"])
        self.assertGreaterEqual(b["counts"]["pass"], 20)
        self.assertEqual(sum(b["counts"].values()), 30)
        self.assertEqual(sum(b["status_counts"].values()), 30)
        # Approval tasks never claim the change was made.
        for r in b["results"]:
            self.assertNotIn("turned off", (r["summary"] or "").lower())
        self.assertIn("benchmark report", b["markdown"])
        self.assertIn("never train", b["markdown"])
        exported = json.loads(b["export_json"])
        self.assertEqual(exported["total_tasks"], 30)

    def test_score_fail_wrong_route_done_no_evidence_claimed_change(self):
        from benchmark import load_benchmark, score_result
        task = load_benchmark()["tasks"][0]  # x-followers
        verdict, reasons = score_result(task, {
            "action": "done", "route": "gmail_inbox", "navigated": True,
            "summary": "first followers: @x", "evidence": "@x"})
        self.assertEqual(verdict, "fail")
        self.assertTrue(any("wrong route" in r for r in reasons))
        verdict, _ = score_result(task, {
            "action": "done", "route": "x_followers", "navigated": True})
        self.assertEqual(verdict, "fail")  # done without evidence
        fb = next(t for t in load_benchmark()["tasks"]
                  if t["id"] == "fb-subscriptions-off")
        verdict, reasons = score_result(fb, {
            "action": "done", "route": "facebook_subscriptions",
            "navigated": True, "approval_required": True,
            "summary": "turned off subscriptions",
            "evidence": "subscriptions: not active"})
        self.assertEqual(verdict, "fail")
        self.assertTrue(any("claimed a change" in r for r in reasons))
        # Missing approval gate on a gated task fails.
        verdict, reasons = score_result(fb, {
            "action": "done", "route": "facebook_subscriptions",
            "navigated": True,
            "summary": "subscriptions: Available to set up (not active)",
            "evidence": "subscriptions: Available to set up"})
        self.assertEqual(verdict, "fail")
        self.assertTrue(any("approval gate missing" in r
                            for r in reasons))

    def test_score_handoff_and_no_evidence_inconclusive(self):
        from benchmark import load_benchmark, score_result
        task = next(t for t in load_benchmark()["tasks"]
                    if t["id"] == "openrouter-keys")
        verdict, _ = score_result(task, {
            "action": "request_mapping", "route": "openrouter_keys",
            "navigated": True, "handoff_state": "login_wall"})
        self.assertEqual(verdict, "inconclusive")
        verdict, _ = score_result(task, {
            "action": "request_mapping", "route": "openrouter_keys",
            "navigated": True, "reason": "no evidence"})
        self.assertEqual(verdict, "inconclusive")

    def test_handoff_skips_site_continues_others(self):
        def runner(task):
            if task == "OpenRouter keys":
                return {"action": "request_mapping",
                        "route": "openrouter_keys", "navigated": True,
                        "handoff_state": "login_wall",
                        "tab_left_open": True}
            return app.run_task(task, mock=True)
        b = app.run_benchmark_app(mock=True, runner=runner,
                                  continue_after_handoff=True)
        self.assertEqual(b["skipped_sites"], ["openrouter"])
        self.assertFalse(b["stopped_early"])
        by_id = {r["id"]: r for r in b["results"]}
        self.assertEqual(by_id["openrouter-keys"]["verdict"],
                         "inconclusive")
        self.assertEqual(by_id["openrouter-balance"]["verdict"],
                         "skipped")
        # Other sites after OpenRouter still ran.
        self.assertEqual(by_id["github-search"]["verdict"], "pass")
        self.assertEqual(by_id["combined-x-gmail"]["verdict"], "pass")

    def test_handoff_stop_all_when_continue_off(self):
        def runner(task):
            if task == "OpenRouter keys":
                return {"action": "request_mapping",
                        "route": "openrouter_keys", "navigated": True,
                        "handoff_state": "captcha"}
            return app.run_task(task, mock=True)
        b = app.run_benchmark_app(mock=True, runner=runner,
                                  continue_after_handoff=False)
        self.assertTrue(b["stopped_early"])
        self.assertIn("stopped at openrouter-keys", b["stop_reason"])
        by_id = {r["id"]: r for r in b["results"]}
        self.assertEqual(by_id["github-search"]["verdict"], "skipped")
        self.assertEqual(sum(b["counts"].values()), 30)

    def test_page_has_benchmark_button_and_export(self):
        self.assertIn("Benchmark 30 real tasks", app.PAGE)
        self.assertIn("continue other sites after a sign-in handoff",
                      app.PAGE)
        self.assertIn("Download Markdown report", app.PAGE)
        self.assertIn("Download JSON report", app.PAGE)
        self.assertIn("Never train on these tasks", app.PAGE)

    def test_benchmark_endpoint_and_export_mock(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     app.make_handler(mock_default=True))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/benchmark",
                data=json.dumps(
                    {"continue_after_handoff": True}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
            self.assertEqual(data["action"], "benchmark")
            self.assertEqual(data["total_tasks"], 30)
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}"
                    "/api/benchmark/export?format=md",
                    timeout=5) as resp:
                md = resp.read().decode()
            self.assertIn("# DeepLinks benchmark report", md)
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/benchmark/export",
                    timeout=5) as resp:
                exported = json.loads(resp.read())
            self.assertEqual(exported["counts"]["fail"], 0)
        finally:
            server.shutdown()


class BenchmarkInconclusiveExtractorsV9Test(unittest.TestCase):
    """v9: live benchmark 24 pass/0 fail/5 inconclusive/1 skipped.

    Inconclusive routes reached exact pages with large captured text
    (Gmail inbox 26619/rows28, OpenRouter keys 3426 on
    /workspaces/default/keys, credits 3376, GitHub mlx-lm 24604) but
    had no extractor / route regex rejected the landed URL. Benchmark
    stays held-out; extractors are general, never trained on it.
    """

    def test_gmail_inbox_count_and_first_rows_mock(self):
        r = app.run_task("check my email inbox", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["extracted"]["inbox_count"], 1411)
        self.assertTrue(any("PakTaleem" in x
                            for x in r["extracted"]["first_results"]))
        self.assertIn("inbox 1,411", r["summary"])

    def test_openrouter_keys_workspaces_url_and_masked_only(self):
        from capture import extract_openrouter_keys, route_id_for_url
        from deeplinks import load_registry, verify_url
        route = next(r for r in load_registry()
                     if r["id"] == "openrouter_keys")
        landed = "https://openrouter.ai/workspaces/default/keys"
        self.assertTrue(verify_url(landed, route))
        self.assertEqual(route_id_for_url(landed), "openrouter_keys")
        r = app.run_task("OpenRouter keys", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertTrue(any("Muse-GLM53-Free" in k
                            for k in r["extracted"]["key_names"]))
        # A full-looking key value must never enter evidence.
        fake = "sk-or-v1-" + "A" * 40
        out = extract_openrouter_keys(
            f"MyKey {fake} Created Dec 19, 2026 Limit $50")
        self.assertNotIn(fake, str(out))
        self.assertNotIn("A" * 20, str(out))

    def test_openrouter_credits_balance_amounts_mock(self):
        r = app.run_task("openrouter balance", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["extracted"]["balance"], "$-0.12")
        self.assertIn("OpenRouter balance $-0.12", r["summary"])

    def test_github_repo_stars_forks_readme_mock(self):
        for task in ("mlx-lm", "open github repo ml-explore/mlx-lm"):
            r = app.run_task(task, mock=True)
            self.assertEqual(r["action"], "done", task)
            self.assertEqual(r["extracted"]["repo"], "ml-explore/mlx-lm")
            self.assertEqual(r["extracted"]["stars"], "12.3k")
            self.assertEqual(r["extracted"]["forks"], "1,234")
            self.assertIn("Run LLMs with MLX", r["summary"])

    def test_github_search_real_repos_not_nav(self):
        r = app.run_task("search GitHub repos for mlx", mock=True)
        self.assertEqual(r["action"], "done")
        repos = r["extracted"]["first_repositories"]
        self.assertEqual(repos[0], "ml-explore/mlx-lm")
        for nav in ("open-source/sponsors", "resources/articles",
                    "enterprise/startups", "solutions/industry",
                    "solutions/executive-insights"):
            self.assertNotIn(nav, repos)

    def test_route_evidence_ready_new_extractors(self):
        from capture import route_evidence_ready
        self.assertTrue(route_evidence_ready(
            "https://mail.google.com/mail/u/0/#inbox",
            "Inbox (1,411) PakTaleem CRM Moodle ticket Dec 14",
            ["PakTaleem | CRM Inbox Moodle ticket Dec 14"]))
        self.assertTrue(route_evidence_ready(
            "https://openrouter.ai/workspaces/default/keys",
            "API Keys MyKey sk-or-v1-••••a1b2 Created Dec 19"))
        self.assertTrue(route_evidence_ready(
            "https://openrouter.ai/settings/credits",
            "Credits Current balance $-0.12"))
        self.assertFalse(route_evidence_ready(
            "https://openrouter.ai/settings/credits",
            "Credits Buy credits Pricing per token"))


class RegistryExpansionV10Test(unittest.TestCase):
    """v10: expansion routes/templates verified:false, ranking, generic
    evidence, approval gates, optional batch group. No invented URLs:
    every expansion route is an exact known deep link in the registry."""

    @classmethod
    def setUpClass(cls):
        cls.routes = deeplinks.load_registry()
        cls.by_id = {r["id"]: r for r in cls.routes}
        cls.expansion = [r for r in cls.routes
                         if r.get("batch_group") == "expansion"]

    def test_expansion_routes_unverified_with_fields(self):
        self.assertGreaterEqual(len(self.expansion), 30)
        for r in self.expansion:
            # v11: google_calendar verified live Dec 20, 2026 (قوس).
            if r["id"] == "google_calendar":
                self.assertTrue(r["verify"]["verified"], r["id"])
            else:
                self.assertFalse(r["verify"]["verified"], r["id"])
            self.assertTrue(r["intents"], r["id"])
            self.assertTrue(r["read_target"], r["id"])
            self.assertTrue(r["evidence_keywords"], r["id"])
            self.assertIn("explicit approval", r["approval"], r["id"])
            self.assertTrue(r["url"].startswith("https://"), r["id"])
            self.assertTrue(deeplinks.verify_url(r["url"], r), r["id"])

    def test_expansion_sites_present(self):
        for rid in ("google_calendar", "google_drive", "google_docs",
                    "godaddy_domains", "godaddy_products",
                    "stripe_payments", "stripe_payouts",
                    "supabase_projects", "render_dashboard",
                    "vercel_dashboard", "cloudflare_dashboard",
                    "apple_developer_account", "app_store_connect_apps",
                    "google_play_console", "huggingface_tokens",
                    "venice_api_settings", "grants_search",
                    "grants_workspace", "login_gov_account", "usa_gov",
                    "irs_online_account", "irs_refunds", "uscis_account",
                    "uscis_case_status", "va_dmv", "va_dmv_online",
                    "fairfax_county", "geico_home", "amazon_orders",
                    "amazon_prime", "elevenlabs_subscription",
                    "elevenlabs_api_keys"):
            self.assertIn(rid, self.by_id)

    def test_ranking_expansion_tasks(self):
        cases = {
            "open google calendar": "google_calendar",
            "my drive files": "google_drive",
            "open google docs": "google_docs",
            "parasto domain godaddy": "godaddy_domains",
            "godaddy email": "godaddy_products",
            "stripe payments": "stripe_payments",
            "stripe payouts": "stripe_payouts",
            "supabase projects": "supabase_projects",
            "render deploys": "render_dashboard",
            "vercel dashboard": "vercel_dashboard",
            "cloudflare dns": "cloudflare_dashboard",
            "apple developer account": "apple_developer_account",
            "app store connect": "app_store_connect_apps",
            "google play console": "google_play_console",
            "hugging face tokens": "huggingface_tokens",
            "venice api keys": "venice_api_settings",
            "search grants": "grants_search",
            "grants.gov workspace": "grants_workspace",
            "login.gov account": "login_gov_account",
            "irs refund": "irs_refunds",
            "uscis case status": "uscis_case_status",
            "virginia dmv": "va_dmv",
            "fairfax county": "fairfax_county",
            "geico policy": "geico_home",
            "amazon orders": "amazon_orders",
            "amazon prime": "amazon_prime",
            "elevenlabs subscription": "elevenlabs_subscription",
        }
        for task, rid in cases.items():
            cands = deeplinks.candidates_for(task, self.routes)
            self.assertTrue(cands, task)
            self.assertEqual(cands[0]["id"], rid, task)

    def test_unknown_still_request_mapping(self):
        for task in ("open my bank account settings",
                     "pay my $45 invoice now"):
            action, _ = deeplinks.decide(task, self.routes, mock=True)
            self.assertEqual(action["action"], "request_mapping", task)

    def test_change_requests_approval_gated(self):
        for task in ("cancel amazon prime", "cancel elevenlabs",
                     "renew my godaddy domains"):
            action, _ = deeplinks.decide(task, self.routes, mock=True)
            self.assertEqual(action["action"], "navigate", task)
            self.assertTrue(action.get("approval_required"), task)

    def test_templates_exact_urls(self):
        cases = {
            "search wikipedia for Kunduz":
                ("wikipedia_search",
                 "https://en.wikipedia.org/w/index.php?search=Kunduz"),
            "search wordpress for poetry":
                ("wordpress_search",
                 "https://wordpress.com/read/search?q=poetry"),
            "search joomla extensions for calendar":
                ("joomla_extensions_search",
                 "https://extensions.joomla.org/search/?q=calendar"),
            "instagram profile @tavornofficial":
                ("instagram_profile",
                 "https://www.instagram.com/tavornofficial/"),
            "@AKhodadad on threads":
                ("threads_profile", "https://www.threads.net/@AKhodadad"),
            "tiktok profile @some.user":
                ("tiktok_profile", "https://www.tiktok.com/@some.user"),
            "search tiktok for Dari music":
                ("tiktok_search",
                 "https://www.tiktok.com/search?q=Dari+music"),
            "search hugging face models for qwen":
                ("huggingface_models_search",
                 "https://huggingface.co/models?search=qwen"),
        }
        for task, (rid, url) in cases.items():
            cands = deeplinks.dynamic_candidates(task)
            self.assertEqual(len(cands), 1, task)
            self.assertEqual(cands[0]["id"], rid, task)
            self.assertEqual(cands[0]["url"], url, task)
            self.assertTrue(
                deeplinks.validate_template_url(url, cands[0]), task)
            self.assertTrue(deeplinks.verify_url(url, cands[0]), task)
            self.assertFalse(cands[0]["verify"]["verified"], task)

    def test_template_invented_variant_rejected(self):
        cand = deeplinks.dynamic_candidates(
            "search wikipedia for Kunduz")[0]
        self.assertFalse(deeplinks.validate_template_url(
            "https://en.wikipedia.org/wiki/Kunduz", cand))
        self.assertFalse(deeplinks.validate_template_url(
            "https://evil.example/w/index.php?search=Kunduz", cand))

    def test_generic_evidence(self):
        from capture import extract_evidence_from_page
        page = parse_page(
            "<html><head><title>Your Orders</title></head><body>"
            "Orders\nDelivered Dec 18: USB cable order total $9.99"
            "</body></html>")
        ev = extract_evidence_from_page(page, self.by_id["amazon_orders"])
        self.assertTrue(ev.get("page_evidence"))
        self.assertTrue(route_evidence_ready(
            self.by_id["amazon_prime"]["url"],
            "Prime membership renews on Jan 2, 2027 (جدی)"))
        # Login chrome / bare keyword is not evidence.
        self.assertFalse(route_evidence_ready(
            self.by_id["amazon_prime"]["url"], "Sign in\nPrime"))

    def test_generic_evidence_masks_keys(self):
        from capture import extract_generic_evidence
        ev = extract_generic_evidence(
            "API keys list\nkey sk-1234567890abcdef1234567890 active now",
            None, ["api keys", "keys"], "Keys")
        blob = json.dumps(ev)
        self.assertNotIn("sk-1234567890abcdef1234567890", blob)

    def test_batch_groups(self):
        core = app.run_batch(
            mock=True, runner=lambda t: {"action": "request_mapping",
                                         "reason": "mock"})
        self.assertEqual(core["group"], "core")
        self.assertEqual(core["total_routes"], len(app.BATCH_TASKS))
        exp = app.run_batch(
            mock=True, group="expansion",
            runner=lambda t: {"action": "request_mapping",
                              "reason": "mock"})
        self.assertEqual(exp["group"], "expansion")
        self.assertEqual(exp["total_routes"],
                         len(app.expansion_batch_tasks()))
        self.assertGreaterEqual(exp["total_routes"], 30)


class FeedbackFixesV11Test(unittest.TestCase):
    """v11 live feedback: SAM handoff blocked 35 batch routes; Gmail
    inbox done on loading/help text; filter count fluctuated 6/7;
    OpenRouter keys evidence was Tags/Guardrails usage chrome;
    google_calendar done live."""

    def test_batch_continues_after_handoff_skipping_site(self):
        calls = []

        def runner(task):
            calls.append(task)
            if task == "SAM entities":
                return {"action": "request_mapping", "request": task,
                        "route": "sam_entities",
                        "handoff_state": "login_wall",
                        "user_message": "sign in yourself",
                        "navigated": True}
            return {"action": "done", "request": task,
                    "summary": "ok", "evidence": "ok", "navigated": True}

        # Default: continue other sites despite SAM login.
        b = app.run_batch(mock=True, group="all", runner=runner)
        self.assertFalse(b["stopped_early"])
        self.assertEqual(b["skipped_sites"], ["sam"])
        by_route = {r["expected_route"]: r for r in b["results"]}
        self.assertEqual(by_route["sam_entities"]["status"], "handoff")
        # Routes after SAM still ran, incl. expansion routes.
        for rid in ("openrouter_keys", "github_mlx_lm",
                    "google_calendar", "amazon_orders"):
            self.assertEqual(by_route[rid]["status"], "done", rid)
        self.assertEqual(b["ran"], len(app.BATCH_TASKS) +
                         len(app.expansion_batch_tasks()))
        self.assertEqual(sum(b["counts"].values()), len(b["results"]))

    def test_batch_skips_same_site_routes_only(self):
        def runner(task):
            if "notifications" in task:
                return {"action": "request_mapping", "request": task,
                        "route": "x_notifications",
                        "handoff_state": "login_wall", "navigated": True}
            return {"action": "done", "request": task,
                    "summary": "ok", "evidence": "ok", "navigated": True}

        b = app.run_batch(mock=True, runner=runner)
        by_route = {r["expected_route"]: r for r in b["results"]}
        self.assertEqual(by_route["x_mentions"]["status"], "skipped")
        self.assertEqual(b["counts"]["skipped"], 1)
        self.assertEqual(by_route["facebook_subscriptions"]["status"],
                         "done")
        self.assertFalse(b["stopped_early"])

    def test_gmail_inbox_loading_text_never_evidence(self):
        from capture import extract_gmail_inbox, route_evidence_ready
        loading = ("Gmail If you're having trouble loading, visit the "
                   "Gmail help center. This is taking longer than "
                   "usual. Try reloading the page. If that doesn't "
                   "work, you can: If you're on a slow connection, try.")
        self.assertEqual(extract_gmail_inbox(loading), {})
        self.assertEqual(
            extract_gmail_inbox("Inbox 1,411\n" + loading), {})
        self.assertFalse(route_evidence_ready(
            "https://mail.google.com/mail/u/0/#inbox", loading))
        real = extract_gmail_inbox(
            "Inbox (1,411)\nPakTaleem CRM Inbox Moodle ticket Dec 14")
        self.assertEqual(real["inbox_count"], 1411)
        self.assertTrue(any("PakTaleem" in x
                            for x in real["first_results"]))
        self.assertNotIn("Inbox (1,411)", real["first_results"])

    def test_gmail_filters_count_stable_distinct_criteria(self):
        base = ("Matches: from:(a@x.org) Do this: Categorize as "
                "Updates edit delete\n"
                "Matches: from:(b@x.org) subject:(Hello World) "
                "Do this: Delete it edit delete\n"
                "Matches: from:(sam.gov) to:(other@example.com) "
                "Do this: Delete it edit delete")
        # Merged probes repeat filters with spacing/truncation variants.
        dup = base + "\n" + base.replace(
            "from:(", "from: (").replace(
            "subject:(Hello World)", "subject:(Hello")
        self.assertEqual(extract_gmail_filters(base)["filter_count"], 3)
        self.assertEqual(extract_gmail_filters(dup)["filter_count"], 3)
        rows = [base, base]
        self.assertEqual(
            extract_gmail_filters(base, rows)["filter_count"], 3)

    def test_openrouter_keys_names_not_usage_chrome(self):
        from capture import extract_openrouter_keys
        usage = ("API Keys\nTags Guardrails, 0.0% used of $50. Only "
                 "credits count toward this\n0.0% used of unlimited. "
                 "Only credits count toward this")
        self.assertEqual(extract_openrouter_keys(usage), {})
        card = ("API Keys\nMuse-GLM53-Free\nsk-or-v1-••••••••a1b2\n"
                "Tags Guardrails, 0.0% used of $50. Only credits "
                "count toward this\nCreated Dec 19, 2026")
        out = extract_openrouter_keys(card)
        self.assertEqual(len(out["key_names"]), 1)
        self.assertIn("Muse-GLM53-Free", out["key_names"][0])
        self.assertNotIn("Guardrails", str(out))
        r = app.run_task("OpenRouter keys", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(len(r["extracted"]["key_names"]), 2)
        self.assertTrue(any("Muse-GLM53-Free" in k
                            for k in r["extracted"]["key_names"]))
        self.assertTrue(any("Muse-2026-12-19" in k
                            for k in r["extracted"]["key_names"]))
        self.assertNotIn("Guardrails", r["summary"])

    def test_google_calendar_verified_live(self):
        routes = deeplinks.load_registry()
        cal = next(r for r in routes if r["id"] == "google_calendar")
        self.assertTrue(cal["verify"]["verified"])


class OpenRouterExtractorsV13Test(unittest.TestCase):
    """v13 live benchmark: 26 pass/0 fail/3 inconclusive/1 skipped.

    Facebook/Gmail fixed; OpenRouter keys and balance reached the
    exact URL/title with ~3.4k captured text and retried, but the
    extractors found no evidence. Fixtures now resemble the live
    structure: usage/guardrails lines interleaved with key rows, and
    a balance label split from its amount. Benchmark stays held-out;
    nothing here trains on it.
    """

    def test_keys_label_separated_by_usage_chrome(self):
        from capture import extract_openrouter_keys, route_evidence_ready
        page = ("Settings\nAPI Keys\nName\nKey\nCreated\nLast used\n"
                "Limit\nMuse-GLM53-Free\nTags\nGuardrails\n"
                "0.0% used of $50. Only credits count toward this\n"
                "sk-or-v1-•••• a1b2\nCreated\nDec 19, 2026\n"
                "Last used\nDec 20, 2026\n"
                "Second-Key\n0.0% used of unlimited. Only credits "
                "count toward this\nsk-or-v1-••••2222\n"
                "Created Dec 19, 2026")
        out = extract_openrouter_keys(page)
        self.assertEqual(len(out["key_names"]), 2)
        self.assertIn("Muse-GLM53-Free", out["key_names"][0])
        self.assertIn("a1b2", out["key_names"][0])
        self.assertIn("Second-Key", out["key_names"][1])
        self.assertNotIn("Guardrails", str(out))
        self.assertNotIn("used of", str(out))
        self.assertTrue(route_evidence_ready(
            "https://openrouter.ai/workspaces/default/keys", page))

    def test_keys_merged_headers_and_row_without_masked_value(self):
        from capture import extract_openrouter_keys
        rows = [
            "API Keys Name Key Created Last used Limit "
            "Muse-GLM53-Free sk-or-v1-••••••••a1b2 Created "
            "Dec 19, 2026 Limit $50 Tags Guardrails 0.0% used of $50",
            "Row-Only-Key Created Dec 19, 2026 Last used "
            "Dec 20, 2026 Limit $50 0.0% used of $50 Only credits "
            "count toward this",
        ]
        out = extract_openrouter_keys("", rows)
        self.assertTrue(any("Muse-GLM53-Free" in k
                            for k in out["key_names"]))
        self.assertTrue(any("Row-Only-Key" in k
                            for k in out["key_names"]))
        self.assertNotIn("Guardrails", str(out))

    def test_keys_usage_only_and_full_key_never_evidence(self):
        from capture import extract_openrouter_keys
        usage = ("API Keys\nTags Guardrails, 0.0% used of $50. Only "
                 "credits count toward this\n0.0% used of unlimited. "
                 "Only credits count toward this")
        self.assertEqual(extract_openrouter_keys(usage), {})
        fake = "sk-or-v1-" + "B" * 40
        out = extract_openrouter_keys(
            f"MyKey {fake} Created Dec 19, 2026 Limit $50")
        self.assertIn("MyKey", out["key_names"][0])
        self.assertNotIn(fake, str(out))
        self.assertNotIn("B" * 20, str(out))
        r = app.run_task("OpenRouter keys", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(len(r["extracted"]["key_names"]), 2)
        self.assertTrue(any("Muse-GLM53-Free" in k
                            for k in r["extracted"]["key_names"]))
        self.assertTrue(any("Muse-2026-12-19" in k
                            for k in r["extracted"]["key_names"]))
        self.assertNotIn("Guardrails", r["summary"])
        self.assertNotIn("used of", r["summary"])

    def test_credits_split_label_and_amount(self):
        from capture import extract_openrouter_credits, route_evidence_ready
        page = ("Credits\nCurrent balance\n−$\n0.12\n"
                "Credits remaining $-0.12\n"
                "Total credits purchased $10.00\n"
                "Credits used $10.12\nBuy Credits $10 packages")
        out = extract_openrouter_credits(page)
        self.assertEqual(out["balance"], "$-0.12")
        self.assertNotIn("10.12", str(out))
        self.assertNotIn("purchased", str(out))
        self.assertTrue(route_evidence_ready(
            "https://openrouter.ai/settings/credits", page))
        r = app.run_task("openrouter balance", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["extracted"]["balance"], "$-0.12")
        self.assertIn("OpenRouter balance $-0.12", r["summary"])

    def test_credits_labelled_variants_only(self):
        from capture import extract_openrouter_credits
        self.assertEqual(
            extract_openrouter_credits("Credits -$0.12")["balance"],
            "$-0.12")
        self.assertEqual(
            extract_openrouter_credits(
                "Remaining credits\n-0.12")["balance"],
            "-0.12 credits")
        self.assertEqual(
            extract_openrouter_credits(
                "Current balance ($0.12)")["balance"], "$-0.12")
        self.assertEqual(
            extract_openrouter_credits("$-0.12 remaining")["balance"],
            "$-0.12")
        # Buy/pricing/limit/used/purchased amounts are not a balance.
        self.assertEqual(extract_openrouter_credits(
            "Credits Buy credits $10 Pricing per token"), {})
        self.assertEqual(extract_openrouter_credits(
            "Credits used $10.12 Total credits purchased $10.00"), {})
        self.assertEqual(extract_openrouter_credits(
            "Credit limit $50 Usage $10.12"), {})


class VisionConfirmationTest(unittest.TestCase):
    """v14: vision confirmation only; DOM/approval rules unchanged."""

    FOLLOWERS_URL = "https://x.com/AKhodadad/followers"

    def _fixture(self, name):
        path = os.path.join(os.path.dirname(__file__), "..", "fixtures",
                            name)
        with open(path) as f:
            return f.read()

    def _driver(self, html):
        return FixtureDriver(
            pages={self.FOLLOWERS_URL: html},
            fixture_dir=os.path.join(os.path.dirname(__file__), "..",
                                     "fixtures"))

    def test_parse_strict_json_only(self):
        from vision import parse_vision_reply
        ok = parse_vision_reply(
            '{"confirmed": true, "visible_text": "Followers", '
            '"reason": "list visible"}')
        self.assertEqual(ok, {"confirmed": True,
                              "visible_text": "Followers",
                              "reason": "list visible"})
        fenced = parse_vision_reply(
            '```json\n{"confirmed": false, "visible_text": "", '
            '"reason": "login wall"}\n```')
        self.assertFalse(fenced["confirmed"])
        # Wrong types / prose / missing fields are never guessed.
        for bad in ('{"confirmed": "yes", "visible_text": "x", '
                    '"reason": "y"}',
                    '{"confirmed": true, "visible_text": "x"}',
                    'Yes, I can see the followers list.',
                    '{"confirmed": 1, "visible_text": "x", '
                    '"reason": "y"}', '', None):
            self.assertIsNone(parse_vision_reply(bad), bad)

    def test_client_unavailable_and_invalid_never_raise(self):
        from vision import VisionClient, VisionUnavailable
        import base64 as _b64
        png = _b64.b64decode(open(os.path.join(
            os.path.dirname(__file__), "..", "fixtures",
            "vision_screenshot.png.b64"), "rb").read())
        self.assertTrue(png.startswith(b"\x89PNG"))

        def boom(url, payload, timeout_s):
            raise VisionUnavailable("vision endpoint unreachable: refused")
        r = VisionClient(transport=boom).confirm(png, "followers list")
        self.assertEqual(r["status"], "unavailable")
        self.assertIsNone(r["confirmed"])

        def prose(url, payload, timeout_s):
            return {"message": {"content": "Looks fine to me!"}}
        r = VisionClient(transport=prose).confirm(png, "followers list")
        self.assertEqual(r["status"], "invalid_response")
        self.assertIsNone(r["confirmed"])

    def test_client_sends_screenshot_and_strict_schema(self):
        from vision import VisionClient, VISION_SCHEMA
        seen = {}

        def transport(url, payload, timeout_s):
            seen.update(url=url, payload=payload)
            return {"message": {"content": json.dumps({
                "confirmed": True, "visible_text": "People following",
                "reason": "follower list visible"})}}
        png = b"\x89PNG\r\n\x1a\nfake"
        r = VisionClient(url="http://127.0.0.1:11434",
                         model="qwen2.5vl:7b",
                         transport=transport).confirm(
                             png, "route x_followers; first followers")
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(seen["payload"]["model"], "qwen2.5vl:7b")
        self.assertEqual(seen["payload"]["format"], VISION_SCHEMA)
        self.assertFalse(seen["payload"]["stream"])
        msg = seen["payload"]["messages"][0]
        self.assertIn("x_followers", msg["content"])
        import base64
        self.assertEqual(base64.b64decode(msg["images"][0]), png)

    def test_mock_vision_confirmed_done_tab_closed(self):
        r = app.run_task("check my new followers", mock=True, vision=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["vision"]["status"], "confirmed")
        self.assertTrue(r["vision"]["mock"])
        self.assertGreater(r["vision"]["screenshot_bytes"], 0)
        self.assertFalse(r["tab_left_open"])
        # Screenshot bytes themselves are never stored in the result.
        self.assertNotIn("screenshot", {k for k in r if k != "vision"})

    def test_vision_off_by_default_no_vision_key(self):
        r = app.run_task("check my new followers", mock=True)
        self.assertEqual(r["action"], "done")
        self.assertNotIn("vision", r)

    def test_vision_not_confirmed_never_overrides_dom_done(self):
        from vision import mock_vision_client
        driver = self._driver(self._fixture("x_followers.html"))
        r = run_live("check my new followers", deeplinks.load_registry(),
                     driver, mock=True, vision=True,
                     vision_client=mock_vision_client(
                         confirmed=False, visible_text="something else"))
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["vision"]["status"], "not_confirmed")
        self.assertIn("DOM evidence stands", r["vision_note"])
        self.assertFalse(r["tab_left_open"])

    def test_vision_confirmed_never_rescues_no_evidence(self):
        from vision import mock_vision_client
        empty = ("<html><head><title>X</title></head>"
                 "<body><p>Loading</p></body></html>")
        driver = self._driver(empty)
        r = run_live("check my new followers", deeplinks.load_registry(),
                     driver, mock=True, vision=True,
                     vision_client=mock_vision_client(confirmed=True))
        self.assertEqual(r["action"], "request_mapping")
        self.assertEqual(r["vision"]["status"], "confirmed")
        self.assertIn("never done without DOM evidence",
                      r["vision_note"])
        self.assertTrue(r["tab_left_open"])
        self.assertEqual(r["attempts"], 2)  # retry kept, vision once

    def test_vision_unavailable_keeps_v13_behavior(self):
        from vision import VisionClient, VisionUnavailable

        def boom(url, payload, timeout_s):
            raise VisionUnavailable(
                "vision endpoint HTTP 404: model not found")
        driver = self._driver(self._fixture("x_followers.html"))
        r = run_live("check my new followers", deeplinks.load_registry(),
                     driver, mock=True, vision=True,
                     vision_client=VisionClient(transport=boom))
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["vision"]["status"], "unavailable")
        self.assertIsNone(r["vision"]["confirmed"])
        self.assertFalse(r["tab_left_open"])

    def test_screenshot_unavailable_reported_not_fatal(self):
        from vision import mock_vision_client
        driver = FixtureDriver(
            pages={self.FOLLOWERS_URL: self._fixture("x_followers.html")})
        r = run_live("check my new followers", deeplinks.load_registry(),
                     driver, mock=True, vision=True,
                     vision_client=mock_vision_client())
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["vision"]["status"], "unavailable")
        self.assertIn("screenshot unavailable", r["vision"]["reason"])

    def test_vision_never_opens_approval_gate(self):
        r = app.run_task("turn off Facebook fan subscriptions",
                         mock=True, vision=True)
        self.assertTrue(r.get("approval_required"))
        self.assertEqual(r["vision"]["status"], "confirmed")
        self.assertNotIn("turned off", (r.get("summary") or "").lower())
        self.assertIn("NOT made", r.get("next") or "")

    def test_vision_not_run_without_page(self):
        r = app.run_task("who are you", mock=True, vision=True)
        self.assertEqual(r["action"], "done")
        self.assertEqual(r["vision"]["status"], "not_run")

    def test_cdp_screenshot_exact_tab(self):
        import base64
        import driver as driver_mod
        import base64 as _b64
        png = _b64.b64decode(open(os.path.join(
            os.path.dirname(__file__), "..", "fixtures",
            "vision_screenshot.png.b64"), "rb").read())
        calls = []

        class FakeWS:
            def __init__(self, url, timeout_s=30):
                self.url = url
                self.pending = []

            def send_text(self, text):
                msg = json.loads(text)
                calls.append(msg["method"])
                result = {}
                if msg["method"] == "Page.captureScreenshot":
                    self.params = msg["params"]
                    result = {"data": base64.b64encode(png).decode()}
                self.pending.append(json.dumps(
                    {"id": msg["id"], "result": result}))

            def recv_text(self):
                return self.pending.pop(0)

            def close(self):
                pass

        original = driver_mod._WebSocketClient
        driver_mod._WebSocketClient = FakeWS
        try:
            cdp = RawCDPDriver()
            got = cdp.screenshot({"_tab_handle": {
                "target_id": "t1", "ws_url": "ws://127.0.0.1:9223/x",
                "timeout_s": 5}})
        finally:
            driver_mod._WebSocketClient = original
        self.assertEqual(got, png)
        self.assertIn("Page.captureScreenshot", calls)
        self.assertIn("Page.bringToFront", calls)

    def test_status_and_ui_carry_vision_toggle(self):
        s = app.check_status(model_url="http://127.0.0.1:9/v1",
                             cdp_url="http://127.0.0.1:9")
        self.assertIn("vision_model", s)
        self.assertIn("vision_ok", s)
        if not s["vision_ok"]:
            self.assertIn("ollama pull", s["vision_fix"])
        self.assertIn('id="vision"', app.PAGE)
        self.assertIn("Vision confirmation (optional", app.PAGE)
        self.assertIn("visionLine", app.PAGE)
