# DeepLinks app v14 — simple local page, no Terminal per task

Type simple words, DeepLinks opens the deepest exact page in your signed-in
Chrome, reads evidence, and shows **done** (with evidence),
**request_mapping** (honest: not mapped / no evidence / sign-in needed), or
**approval required** (change read-only until you approve the exact action
and destination). History stays on the page. Stdlib only, no pip installs.
Built on executor v7 (raw CDP, foreground tab, evidence-only done) plus a held-out real-task benchmark.

New in v14 (vision confirmation, optional): tick **Vision
confirmation** in the app and, after the DOM-evidence decision, the
exact tab is screenshotted (CDP `Page.captureScreenshot`, viewport
only) and a local Ollama vision model confirms the visible
target/state, answering strict JSON only:
`{"confirmed": true|false, "visible_text": "...", "reason": "..."}`.
The card shows Vision confirmed / did NOT confirm / unavailable plus
the quoted visible text. **Confirmation only:** vision never
overrides DOM evidence, the registry, approval gates, or the
done-without-evidence rule. DOM done + vision "not confirmed" stays
done (disagreement shown); no DOM evidence + vision "confirmed"
stays request_mapping; an approval-gated change stays NOT made. If
the vision model is not pulled or Ollama is down, the result reports
vision unavailable and everything else is identical to v13. The
screenshot goes only to your local Ollama and is never stored in the
result/history. Batch and benchmark accept the same toggle; benchmark
scoring never reads the vision result. Mock mode uses a clearly
labeled mock vision transport with `fixtures/vision_screenshot.png.b64`.

Vision setup on the Mac (once, when network allows; about 6 GB):

```bash
ollama pull qwen2.5vl:7b
```

Smaller alternative (about 3 GB): `ollama pull qwen2.5vl:3b`, then
start the app with `DEEPLINKS_VISION_MODEL=qwen2.5vl:3b`. Other env:
`DEEPLINKS_VISION=1` (toggle defaults on), `DEEPLINKS_VISION_URL`
(default `http://127.0.0.1:11434`), `DEEPLINKS_VISION_TIMEOUT`
(seconds, default 60).

Mac steps for v14 (keep Ollama deeplinks or MLX 8080, and signed-in
DeepLinks Chrome 9223 running; stop the old app on 8765 first):

```bash
lsof -ti :8765 | xargs kill
unzip -o ~/Downloads/deeplinks-app-v14.zip -d ~/
cd ~/deeplinks-app-v14
./start-deeplinks.sh
```

The launcher auto-detects Ollama `deeplinks` on 11434, else MLX on
8080, and reports whether the vision model is pulled. Then open
http://127.0.0.1:8765, tick **Vision confirmation**, run one simple
task (for example "check my new followers"). If the vision model is
not pulled yet, the card says Vision unavailable and the DOM result
is unchanged; pull the model later and rerun. `./start-app-ollama.sh`
forces the Ollama deeplinks model.

New in v13 (OpenRouter evidence): live benchmark 26 pass / 0 fail /
3 inconclusive / 1 skipped; Facebook/Gmail fixed, but OpenRouter keys
and balance reached the exact URL/title (~3.4k captured text, retried)
with no extracted evidence. Keys extractor now reads a label separated
from its masked key by Tags/Guardrails/usage lines, merged table
headers/row metadata, spaced masked suffixes, and key-row labels with
Created/Last used/Limit markers; usage/guardrails alone still returns
no evidence and full key values are masked before parsing, never
shown. Credits extractor now reads a labelled balance/remaining/
available amount split across lines/rows, split $ sign, unicode minus,
parenthesised negative, or credits without a $; buy/pricing/limit/
used/purchased amounts never count as the balance. Fixtures resemble
the live structure. Benchmark remains held-out, never trained on.

New in v12: one automatic retry with longer wait/reload exact URL when a known route returns empty evidence and it is not login/CAPTCHA; retry is reported. Tab rules unchanged.

New in v11 (live feedback fixes):
- **Batch continues after a sign-in handoff by default**, skipping
  only that site, like benchmark. Live, the SAM login handoff stopped
  the all-routes batch at 8/43 and 35 later routes (OpenRouter,
  GitHub, all expansion) never ran. Now a handoff marks that site
  skipped (`skipped_sites`, per-route `skipped` status), other sites
  keep running, and the report says which sites need sign-in. Uncheck
  "continue other sites after a sign-in handoff" to stop the whole
  batch at the first handoff. API: `POST /api/batch` accepts
  `{"group": "core|expansion|all", "continue_after_handoff": true}`.
- **Gmail inbox loading text is never evidence.** Live, inbox
  returned done with "If you're having trouble loading, visit the
  Gmail help center..." as first results. Loading/help-center/
  reloading chrome is rejected; polling waits for real sender/subject
  rows (date or Inbox label) or an inbox count with no loading text.
- **Gmail filter count is stable**: distinct normalized criteria
  only. Merged text/rows/snippets repeat the same filter with variant
  spacing/truncation, which made the live count fluctuate 6/7; pairs
  now de-duplicate by normalized criteria.
- **OpenRouter keys evidence is key names only.** Live evidence read
  "Tags Guardrails, 0.0% used of $50. Only credits count toward
  this". Usage/guardrails/limit chrome is rejected; a name must sit
  next to a masked key or a Created date and look like a label.
  No plausible name = honest request_mapping, never usage text.
- **google_calendar verified live** Dec 20, 2026 (قوس): done with
  Google Calendar evidence. Other expansion routes stay
  verified:false until their own live done-with-evidence.

New in v10 (registry expansion, verified:false until live evidence):
- 32 expansion routes with exact known deep links only (no invented
  URLs): Google Calendar/Drive/Docs, GoDaddy domains + products/email,
  Stripe payments/payouts, Supabase projects, Render, Vercel,
  Cloudflare, Apple Developer account, App Store Connect apps, Google
  Play Console, Hugging Face tokens, Venice API settings, Grants.gov
  search/workspace, Login.gov account, USA.gov, IRS online
  account/refunds, USCIS account/case status, Virginia DMV + online
  services, Fairfax County, GEICO, Amazon orders/Prime, ElevenLabs
  subscription/API keys. Each has keywords/intents, a read target, an
  approval note (read-only navigation; pay/cancel/renew/delete/submit
  needs explicit approval naming exact action + destination), and
  evidence keywords for the generic extractor.
- Generic evidence extractor: page title + substantive key-text lines
  containing a route evidence keyword. Login/cookie chrome and a bare
  keyword never count; key values are masked out of evidence. Polling
  waits for that generic evidence on expansion routes.
- 10 new search/profile templates (executor-built + validated, exact
  host/path/query): Wikipedia, WordPress.com reader, Joomla extensions,
  Instagram/Threads/TikTok profile + search, Hugging Face models
  search. E.g. "search wikipedia for Kunduz", "instagram profile
  @tavornofficial", "@AKhodadad on threads".
- Batch: default batch is still the 11 core routes. Expansion routes
  are active for direct tasks but only run in batch when you tick
  "include v10 expansion routes" (group=all; API group core|expansion|all).
  Expansion batch can take a long time and stops at the first
  sign-in/CAPTCHA handoff like the core batch.
- Every expansion route/template stays verified:false until a live run
  on the Mac returns done-with-evidence for it. A redirect to a
  different path is reported honestly (url NOT verified /
  request_mapping), never guessed around.

New in v9 (benchmark inconclusive extractors; benchmark NOT trained on):
- Live benchmark was 24 pass / 0 fail / 5 inconclusive / 1 skipped.
  The inconclusive routes reached exact pages with large captured text
  but had no extractor. Now: Gmail inbox = inbox count + first
  sender/subject rows; OpenRouter keys accepts the landed
  /workspaces/default/keys URL and extracts key names + masked suffix
  only (full key values are masked out of evidence, never shown);
  OpenRouter credits = labelled balance/credits $ amounts (incl.
  $-0.12); GitHub repo = owner/name + description + stars/forks +
  README heading; GitHub search returns real result repositories,
  never nav links (open-source/sponsors, resources/articles,
  enterprise/startups, solutions/...).
- Fixtures added for gmail_inbox, openrouter_keys, openrouter_credits,
  github_mlx_lm, github_repo; github_search fixture now includes the
  live nav links. Mock benchmark: 30 pass / 0 fail / 0 inconclusive.
  Live SAM sign-in handoff remains environment, scored inconclusive.

New in v8:
- **Benchmark 30 real tasks (read-only, held-out)** button +
  `benchmark.json` + `benchmark.py`: 30 simple-language tasks across
  X / Facebook / Gmail / SAM / OpenRouter / GitHub / dynamic search /
  identity / unknown / approval / combined, each with expected route,
  expected status (done / request_mapping / approval / handoff), and
  expected evidence type. Approval is never granted; no change is
  ever made. **Never train on these tasks, paraphrases of them, or
  their results.**
- **Scoring:** pass / fail / inconclusive / skipped, with status
  counts, per-site counts, and pass rates (scored pass/fail only, and
  all 30). Fail = wrong route, home/invented navigation, done without
  evidence, evidence-type mismatch, missing approval gate, navigation
  on an unknown task, or a claimed change. Inconclusive = correct
  exact route but login/CAPTCHA handoff or no read-target evidence
  yet (environment, not the model).
- **Handoff handling:** checkbox "continue other sites after a
  sign-in handoff (skip that site)" is on by default: a handoff skips
  the remaining tasks of that site and continues the others. Uncheck
  it to stop the whole benchmark at the first handoff, like batch.
  Sign-in tabs stay open; sign in yourself, then rerun.
- **Export:** Download Markdown / JSON report buttons on the page;
  also `GET /api/benchmark/export?format=md` (or no format for JSON)
  for the last run. `POST /api/benchmark` accepts
  `{"continue_after_handoff": true|false}`.
- **Combined tasks do the first task only** (one JSON):
  "turn off Facebook fan subscriptions and create a Gmail filter..."
  now routes to Facebook subscriptions, not whichever phrase scored
  higher. Only splits when both sides independently match a
  route/identity, so ordinary "and" phrases are untouched.
- Mock benchmark here: 25 pass / 0 fail / 5 inconclusive (Gmail
  inbox, OpenRouter keys/balance, GitHub mlx-lm/repo have no fixture
  pages, so they honestly report no evidence offline).

New in v7:
- **Polling waits for the route's read target, not generic text.**
  Live batch report: x_notifications (body 6010, 15 polls, 3.6s),
  x_mentions (1538, 11, 2.7s), facebook_subscriptions (2089, 25,
  6.3s), gmail_filters (786, 17, 4.5s, frames_with_text=0) and
  sam_entities (5759, 96, 25.1s, title "SAM.gov | Entity Workspace")
  all reached the exact page and returned request_mapping, while
  facebook_monetization extracted "subscriptions: Available to set
  up (not active)". Root cause: polling stopped as soon as generic
  "meaningful" text appeared (a handle, the word "entities"/
  "subscriptions"), before the read target rendered or was extracted.
  Now a known route polls until its read target is captured
  (`capture.route_evidence_ready`) or a login/CAPTCHA/2FA/rate-limit
  handoff appears, up to the evidence wait (25s; Gmail search/filters
  60s). Diagnostics add `route_evidence_found`,
  `polling_stop_reason`, and `snippet_count`.
- **New extractors, captured text only:** X notifications/mentions
  (first notification/mention segments + handles; nav and
  "Who to follow" never qualify), SAM entity workspace (entity name,
  status such as Pending ID Assignment / Entity Under Review, UEI
  when captured; generic workspace chrome is not evidence), Facebook
  subscriptions state variants (Available to set up, set-up offered,
  paused/not active, active with subscriber count, not eligible),
  and Gmail filter rows/snippets even when "Matches:"/"Do this:"
  labels are split across DOM nodes (distinct-criteria count, no
  double-counting merged duplicates).
- **Stronger capture:** priority cell rows (X
  `cellInnerDiv`/`UserCell`, `[role=row]`/`tr`, article, listitem)
  plus targeted keyword snippets (smallest ancestor around
  `Matches:`/`Do this:`, UEI/status, subscriptions state,
  notification verbs), in raw CDP and Playwright, main and child
  frames. Child frames are checked while the read target is missing
  (Gmail filters every poll, other routes about once a second), not
  only when the main document looks empty.
- Approval gates, tab lifecycle, form filling, and dynamic search
  templates are unchanged. A change request still only navigates and
  reads state; no evidence still means honest request_mapping with
  the exact tab left open.

New in v6:
- **Gmail search "1–25 of many" now counts.** Live v5 test of
  "list my emails to Asar Hakimi" opened the exact Gmail search and
  the screenshot showed "1–25 of many" results, but the app returned
  request_mapping: body innerText was only 198 chars (another run 5)
  while the page HTML was 4.8 MB, after 96 polls / ~25s, frames=2,
  frames_with_text=0, meaningful_evidence_found=False, tab left open.
  Root causes: the evidence pattern required a numeric total
  ("1–25 of 100"), so "of many" never counted, and capture read only
  body innerText, which missed the Gmail rows present in the DOM.
- **Capture reads DOM textContent + structured rows.** Poll and final
  capture (raw CDP and Playwright, main frame and child frames) now
  merge body innerText with DOM textContent (script/style/hidden
  excluded), `[role=row]`/`tr` row text (textContent and row
  aria-labels), and search-range aria-labels, all capped. Diagnostics
  add `text_content_length`, `row_count`, `row_text_length`, and
  `aria_label_count` (lengths/counts only).
- **Gmail evidence:** done carries `search_range` "1–25 of many" plus
  a state line (total not counted by Gmail; no invented numeric
  total) and first sender/subject rows actually captured. The query
  text alone never counts. No evidence still means honest
  request_mapping with the exact tab left open.
- **Longer Gmail wait, route-aware:** Gmail search and filters poll
  up to 60 seconds for evidence (other routes keep ~25s). App run
  and batch per-route timeouts are 75s so the Gmail wait fits; the
  page says a run can take up to ~75 seconds.

- **Safe form filling foundation.** Optional form values in the app
  (JSON by field label, e.g. `{"Full name":"...","Email":"..."}`):
  DeepLinks detects fields (label/type/required) on the exact page,
  fills ONLY the values you provided, verifies by readback
  (`filled 2 form fields: Full name=...; Email=...`), and leaves the
  tab open for review. Password/one-time-code/file/hidden fields are
  never filled. Nothing is submitted unless you type explicit
  approval naming the action and destination, e.g. "I approve
  submitting this form to example.com" — a bare "yes" is rejected,
  and missing required fields block submit. Empty values object =
  detect-only field list.

New in v5:
- **Dynamic search deep links, safely templated.** Simple tasks now jump
  straight to search results, never inbox/home:
  - "list my emails to Asar Hakimi" -> Gmail `#search/to:(Asar Hakimi)`
    (also `from:`, `subject:`, and `about` phrase search)
  - "search X for DeepLinks" -> X search, live tab
  - "search GitHub repos for mlx" -> GitHub repository search;
    "open github repo owner/name" -> that exact repo
  The executor generates and validates these URLs itself (exact https
  host/path, sanitized and encoded query). The generated URL enters the
  closed-world candidate list, so the model can only choose it exactly;
  an invented variant is rejected and deterministic fallback uses the
  executor URL. Change requests ("send email to ...") never become a
  search template.
- **Search evidence:** Gmail done carries result count plus first
  sender/subject result rows actually captured (or an honest
  no-messages-matched state); GitHub carries first repositories; X
  carries first result handles. No captured evidence still means
  request_mapping with the exact search tab left open.

New in v4:
- **Capture reads every frame, not just the main page.** Gmail settings
  render in a child frame: live, the main document body was 62 chars and
  "open Gmail filters" returned request_mapping while the filters list
  was on screen. The raw CDP driver now lists frames with
  `Page.getFrameTree`, reads each child frame's innerText in its own
  isolated world (`Page.createIsolatedWorld` +
  `Runtime.evaluate(contextId)`), and merges it into the evidence text
  during polling and final capture. Diagnostics report `frame_count`,
  `frames_with_text`, and `frame_text_length` (counts/lengths only).
- **Gmail filters evidence:** done now carries the filter count plus
  the first Matches / Do this lines actually captured, e.g.
  "5 Gmail filters; first filters: Matches: from:(...) | Do this: ...".
  No evidence still means request_mapping, tab left open.

New in v3:
- **Tab stays open when you are needed.** The created tab closes ONLY on
  done-with-evidence. A login/CAPTCHA/2FA handoff or a no-evidence
  request_mapping leaves the exact page open in DeepLinks Chrome so you
  can sign in / inspect it, instead of the tab suddenly closing. The
  result card says so (`tab_left_open` + `tab_note`); sign in there,
  then run the task again.

New in v2:
- Follower-count routing fix: if the model answers `interact` carrying an
  exact registry candidate URL (the live slip was interact, no selector,
  url=x_profile), the executor normalizes it to `navigate` to that exact
  page instead of rejecting it to fallback. Result source then says
  `model(normalized)`. Interact with an invented URL is still rejected.
  The model prompt also now says read/check/count/open tasks navigate
  only, never interact, and candidates carry their read target.
- **Batch test all routes (read-only)** button: runs every non-home
  registry route one by one (X followers/profile/notifications/mentions,
  Facebook subscriptions/monetization, Gmail filters, SAM entities,
  OpenRouter keys/credits, GitHub mlx-lm) and reports per route
  **done / request_mapping / approval** with evidence or the honest
  reason, final URL, and URL-verified flag. No changes are ever made;
  gated routes read state only. The batch stops early on a
  login/CAPTCHA/2FA handoff and lists the skipped routes.

## One command (Mac)

If v10 (or any older version) is still running on port 8765, stop it
first in its Terminal tab with Ctrl+C, or run:

```bash
lsof -ti :8765 | xargs kill
```

Then:

```bash
unzip -o ~/Downloads/deeplinks-app-v13.zip -d ~/
cd ~/deeplinks-app-v13
./start-deeplinks.sh
```

Keep the model server (8080) and DeepLinks Chrome (9223) running as
below. Then try an expansion task ("open google calendar", "stripe payouts",
"amazon orders", "search wikipedia for Kunduz"). Tick "include
expansion routes" only when you want the long optional batch.

The launcher checks the model server (8080) and DeepLinks Chrome (CDP 9223),
prints the exact reopen commands if either is missing, starts the app on
**http://127.0.0.1:8765**, and opens it in your browser. Leave that Terminal
tab running; Ctrl+C stops the app.

## What must be running

1. **Model server** (its own Terminal tab, leave open):
   ```bash
   source ~/mlx-env/bin/activate
   mlx_lm.server --model ~/mlx-train/deeplinks-v7-fused --host 127.0.0.1 --port 8080
   ```
   If it is down, the app still works: registry fallback decides the exact
   route (result says `source: fallback(server-down)`).
2. **DeepLinks Chrome** (separate signed-in profile):
   ```bash
   nohup "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9223 --user-data-dir="$HOME/chrome-deeplinks-profile" >/tmp/deeplinks-chrome.log 2>&1 &
   ```
   Sign in to X / Facebook / Gmail / SAM.gov / OpenRouter there yourself
   once. DeepLinks never sees or enters passwords or codes. A login,
   CAPTCHA, or 2FA page is handed back to you, never retried.

The app page shows both statuses at the top, with the exact fix commands
when something is not running.

## Use it

- Type a task and press **Run**, or tap an example button:
  *check my new followers · how many followers do I have · turn off
  Facebook fan subscriptions · open Gmail filters · SAM entities ·
  OpenRouter keys · who are you ·
  list my emails to Asar Hakimi*
- One simple task at a time. A run can take up to ~60 seconds while the
  page renders (Gmail search/filters wait up to 60 seconds for results);
  the tab comes to the front, closes itself only when done
  with evidence, and stays open if sign-in/CAPTCHA or no evidence needs you.
- Or press **Batch test core routes (read-only)** to test the 11 core
  registry routes sequentially; tick the expansion checkbox to also
  run the 32 expansion routes (long; google_calendar verified live,
  the rest verified:false until live evidence). It can take several
  minutes; each tab comes to the front and closes only on
  done-with-evidence. If a site needs sign-in or a CAPTCHA, that site
  is skipped and other sites continue (uncheck the continue box to
  stop at the first handoff) — sign in yourself in the tab left open,
  then run it again.
- **done** always carries evidence (follower handles, counts, state text)
  plus final URL and title. No evidence = **request_mapping**, never a
  guess.
- Change requests (turn off / pay / send / delete / submit / create
  filter) only navigate and read state. The app never executes the change;
  approval must name the exact action and destination (a bare "yes" is
  rejected by the executor).

## Offline demo / tests (no Chrome, no model)

```bash
cd ~/deeplinks-app-v13
~/mlx-env/bin/python app.py --mock        # fixture pages, same UI
~/mlx-env/bin/python -m unittest discover -s tests -v
```

## Files

- `app.py` — local web UI + API (`/`, `/api/run`, `/api/batch`,
  `/api/status`, `/api/history`), binds 127.0.0.1 only
- `start-deeplinks.sh` — one-command launcher with checks
- `deeplinks.py` — executor plus the v2 interact-to-navigate
  normalization and read-task prompt; `live.py`, `driver.py`,
  `capture.py`, `handoff.py`, `registry.json`, `fixtures/` — executor v7 + benchmark v8
- `tests/test_app.py` — offline mock-executor tests

## Honest limits

- Core routes are the live-tested set (X, Facebook
  subscriptions/monetization, Gmail, SAM, OpenRouter, GitHub).
  google_calendar is verified live; the other expansion
  routes/templates are exact known deep links but verified:false
  until live evidence; some may redirect (e.g. account
  subdomains) and then honestly report request_mapping. Unknown sites
  still return request_mapping.
- Some pages (OpenRouter, or any route whose read target never
  renders) may still return request_mapping after polling to the
  evidence wait, even on the exact page — the result shows final
  URL/title/diagnostics (frame counts, route_evidence_found,
  polling_stop_reason) instead of guessing. Sign in yourself in the
  tab left open, then run the task/batch again.
- The browser extension is not part of this app; model-alone extension
  chat loops because it lacks this registry/executor.
