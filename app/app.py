#!/usr/bin/env python3
"""DeepLinks local app v14 (vision confirmation).

Simple local web UI over executor v8 (v7 + held-out benchmark). Stdlib only, no pip installs.

  ~/mlx-env/bin/python app.py            # http://127.0.0.1:8765
  ~/mlx-env/bin/python app.py --mock     # offline fixture pages, no Chrome/model

Type a simple task ("check my new followers"). The executor ranks the
closed-world registry, asks the local model (Ollama deeplinks on 11434, or MLX on
8080) for one JSON
action, validates it (home/invented URLs rejected, registry fallback),
navigates ONLY the exact deep link in your signed-in Chrome (CDP 9223),
verifies the final URL, captures evidence, and returns done only with
evidence. The created tab closes ONLY on done-with-evidence; a
login/CAPTCHA handoff or no-evidence result leaves the exact tab open
(tab_left_open + tab_note in the result) so you can sign in / inspect it.
Change requests (turn off/pay/send/delete/submit/create filter)
navigate and read state only; the change stays approval_required and is
never executed by this app.

v14: optional vision confirmation. Tick the toggle and, after the DOM
evidence decision, the exact tab is screenshotted (CDP
Page.captureScreenshot) and a local Ollama vision model
(DEEPLINKS_VISION_MODEL, default qwen2.5vl:7b) confirms the visible
target/state with strict {confirmed, visible_text, reason} JSON.
Confirmation only: vision never overrides DOM evidence, approval
gates, or done-without-evidence; unavailable vision is reported and
behavior is otherwise identical to v13.
"""
import argparse
import json
import os
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_URL = os.environ.get("DEEPLINKS_SERVER", "http://127.0.0.1:8080/v1")
CDP_URL = os.environ.get("DEEPLINKS_CDP_URL", "http://127.0.0.1:9223")
APP_HOST = "127.0.0.1"
APP_PORT = 8765

EXAMPLES = [
    "check my new followers",
    "how many followers do I have",
    "turn off Facebook fan subscriptions",
    "open Gmail filters",
    "SAM entities",
    "OpenRouter keys",
    "who are you",
    "list my emails to Asar Hakimi",
    "open google calendar",
    "stripe payouts",
    "amazon orders",
    "search wikipedia for Kunduz",
]

# Batch test: every read-only (non-home) registry route, one simple task
# each, run sequentially. No changes are ever made: approval is never
# granted, gated routes only navigate + read state and report "approval".
# v11: batch continues after a login/CAPTCHA/2FA handoff by default,
# skipping only that site (like benchmark), so one signed-out site
# (live: SAM) no longer blocks every later expansion route.
BATCH_TASKS = [
    ("x_followers", "check my new followers"),
    ("x_profile", "how many followers do I have"),
    ("x_notifications", "x notifications"),
    ("x_mentions", "who mentioned me"),
    ("facebook_subscriptions", "turn off Facebook fan subscriptions"),
    ("facebook_monetization", "facebook monetization"),
    ("gmail_filters", "open Gmail filters"),
    ("sam_entities", "SAM entities"),
    ("openrouter_keys", "OpenRouter keys"),
    ("openrouter_credits", "openrouter balance"),
    ("github_mlx_lm", "mlx-lm"),
]
HANDOFF_STOP_STATES = {"login_wall", "captcha", "two_factor"}

# Routes sharing one sign-in session: a handoff on one skips the rest
# of that site only, other sites keep running (benchmark behavior).
_BATCH_SITE_PREFIXES = (
    ("x_", "x"), ("facebook_", "facebook"), ("gmail_", "gmail"),
    ("sam_", "sam"), ("openrouter_", "openrouter"),
    ("github_", "github"), ("google_play", "google"),
    ("google_", "google"), ("godaddy_", "godaddy"),
    ("stripe_", "stripe"), ("supabase_", "supabase"),
    ("render_", "render"), ("vercel_", "vercel"),
    ("cloudflare_", "cloudflare"), ("apple_", "apple"),
    ("app_store_", "apple"), ("huggingface_", "huggingface"),
    ("venice_", "venice"), ("grants_", "grants"),
    ("login_gov", "login_gov"), ("usa_gov", "usa_gov"),
    ("irs_", "irs"), ("uscis_", "uscis"), ("va_dmv", "va_dmv"),
    ("fairfax_", "fairfax"), ("geico_", "geico"),
    ("amazon_", "amazon"), ("elevenlabs_", "elevenlabs"),
)


def _batch_site(route_id):
    for prefix, site in _BATCH_SITE_PREFIXES:
        if route_id.startswith(prefix):
            return site
    return route_id.split("_")[0]


def expansion_batch_tasks():
    """Optional batch group: expansion routes from the registry.

    Expansion routes are verified:false until live evidence; they are
    active for direct tasks but never in the default core batch.
    """
    from deeplinks import load_registry
    return [(r["id"], r["batch_task"]) for r in load_registry()
            if r.get("batch_group") == "expansion" and r.get("batch_task")]

MODEL_REOPEN = (
    "source ~/mlx-env/bin/activate\n"
    "mlx_lm.server --model ~/mlx-train/deeplinks-v7-fused "
    "--host 127.0.0.1 --port 8080"
)
CHROME_REOPEN = (
    'nohup "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" '
    '--remote-debugging-port=9223 '
    '--user-data-dir="$HOME/chrome-deeplinks-profile" '
    ">/tmp/deeplinks-chrome.log 2>&1 &"
)

_history = []
_history_lock = threading.Lock()
_run_lock = threading.Lock()


def _probe(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _vision_status():
    """Optional v14 vision model: pulled in local Ollama or not.

    Never blocks the app: not pulled / Ollama down simply means the
    vision toggle reports unavailable and v13 behavior continues.
    """
    from vision import vision_config
    cfg = vision_config()
    ok = False
    try:
        with urllib.request.urlopen(cfg["url"] + "/api/tags",
                                    timeout=1) as resp:
            tags = json.loads(resp.read().decode("utf-8", "replace"))
        names = [m.get("name", "") for m in tags.get("models", [])]
        ok = cfg["model"] in names or any(
            n.split(":")[0] == cfg["model"].split(":")[0]
            and ":" not in cfg["model"] for n in names)
    except Exception:
        ok = False
    return {
        "vision_ok": ok,
        "vision_model": cfg["model"],
        "vision_url": cfg["url"],
        "vision_default": cfg["default_on"],
        "vision_fix": None if ok else (
            f"ollama pull {cfg['model']}   "
            "(once, when network allows; vision is optional)"),
    }


def check_status(model_url=MODEL_URL, cdp_url=CDP_URL):
    """Is the model server up? Is DeepLinks Chrome (CDP) up? With fixes."""
    model_ok = _probe(model_url.rstrip("/") + "/models")
    chrome_ok = _probe(cdp_url.rstrip("/") + "/json/version")
    return {
        "model_ok": model_ok,
        "model_url": model_url,
        "model_fix": None if model_ok else MODEL_REOPEN,
        "chrome_ok": chrome_ok,
        "cdp_url": cdp_url,
        "chrome_fix": None if chrome_ok else CHROME_REOPEN,
        "ready": model_ok and chrome_ok,
        **_vision_status(),
    }


def run_task(task, mock=False, cdp_url=CDP_URL, model_url=MODEL_URL,
             timeout_s=75, form_values=None, submit_approval=None,
             vision=False, vision_client=None):
    """One simple-language task through executor live run.

    mock=True uses saved fixture pages (offline tests/demo). Real mode uses
    raw CDP to the signed-in DeepLinks Chrome profile. Approval is never
    granted here: gated changes only navigate + read state.
    vision=True adds v14 screenshot confirmation (confirmation only;
    mock mode uses a clearly labeled mock vision transport).
    """
    task = (task or "").strip()
    if not task:
        return {"action": "request_mapping", "request": task,
                "reason": "empty task; type a simple request"}
    if len(task) > 500:
        return {"action": "request_mapping", "request": task[:500],
                "reason": "task too long; one simple request at a time"}
    from deeplinks import load_registry
    from driver import make_driver
    from live import run_live

    routes = load_registry()
    if mock:
        fixture_dir = os.path.join(HERE, "fixtures")
        fixture_pages = {}
        for r in routes:
            path = os.path.join(fixture_dir, r["id"] + ".html")
            if os.path.exists(path):
                with open(path) as f:
                    fixture_pages[r["url"]] = f.read()
        from deeplinks import dynamic_candidates
        for cand in dynamic_candidates(task):
            path = os.path.join(fixture_dir, cand["id"] + ".html")
            if os.path.exists(path):
                with open(path) as f:
                    fixture_pages[cand["url"]] = f.read()
        driver = make_driver("fixture", fixture_pages=fixture_pages,
                             fixture_dir=fixture_dir)
    else:
        driver = make_driver("cdp", cdp_url=cdp_url)
    if vision and mock and vision_client is None:
        from vision import mock_vision_client
        vision_client = mock_vision_client()
    result = run_live(task, routes, driver, mock=mock, approve=False,
                      server=model_url, timeout_s=timeout_s,
                      form_values=form_values,
                      submit_approval=submit_approval,
                      vision=bool(vision), vision_client=vision_client)
    result["mock"] = mock
    with _history_lock:
        _history.append(result)
        del _history[:-50]
    return result


def get_history():
    with _history_lock:
        return list(_history)


def _batch_status(result):
    """One label per route: done / request_mapping / approval / handoff."""
    if result.get("handoff_state") in HANDOFF_STOP_STATES:
        return "handoff"
    if result.get("approval_required"):
        return "approval"
    if result.get("action") == "done":
        return "done"
    return "request_mapping"


def run_batch(mock=False, cdp_url=CDP_URL, model_url=MODEL_URL,
              timeout_s=75, runner=None, group="core",
              continue_after_handoff=True, vision=False):
    """Sequential read-only batch. group: core (default) | expansion | all.

    No changes, ever.

    v11: on a login/CAPTCHA/2FA handoff, by default continue with the
    other sites and skip only the remaining routes of that site (like
    benchmark; live SAM login blocked 35 later routes). Uncheck /
    continue_after_handoff=False stops the whole batch at the first
    handoff. Skipped routes are reported, never retried. Each route reports
    done / request_mapping / approval with evidence or the honest reason,
    plus final URL and whether the URL verified, so a route that reached
    the exact page without extractable evidence still shows that.
    """
    if runner is None:
        def runner(task):
            return run_task(task, mock=mock, cdp_url=cdp_url,
                            model_url=model_url, timeout_s=timeout_s,
                            vision=vision)
    if group == "expansion":
        tasks = expansion_batch_tasks()
    elif group == "all":
        tasks = BATCH_TASKS + expansion_batch_tasks()
    else:
        group = "core"
        tasks = BATCH_TASKS
    results = []
    stopped_early = False
    stop_reason = None
    skipped_sites = []
    ran = 0
    for route_id, task in tasks:
        site = _batch_site(route_id)
        if site in skipped_sites:
            results.append({
                "route": route_id, "expected_route": route_id,
                "task": task, "status": "skipped", "site": site,
                "action": "request_mapping",
                "reason": (f"not tried: site {site} skipped after a "
                           "sign-in handoff; sign in yourself in "
                           "DeepLinks Chrome, then run the batch again"),
                "approval_required": False, "navigated": False,
                "tab_left_open": False, "mock": mock,
            })
            continue
        ran += 1
        try:
            result = runner(task)
        except Exception as e:  # one route must not kill the batch
            result = {"action": "request_mapping", "request": task,
                      "reason": f"executor error: {e}"}
        status = _batch_status(result)
        results.append({
            "route": result.get("route") or route_id,
            "expected_route": route_id,
            "task": task,
            "status": status,
            "site": site,
            "action": result.get("action"),
            "summary": result.get("summary"),
            "evidence": result.get("evidence"),
            "reason": result.get("reason"),
            "user_message": result.get("user_message"),
            "approval_required": bool(result.get("approval_required")),
            "approval_gate": result.get("approval_gate"),
            "next": result.get("next"),
            "handoff_state": result.get("handoff_state"),
            "source": result.get("source"),
            "final_url": result.get("final_url"),
            "title": result.get("title"),
            "url_verified": result.get("url_verified"),
            "navigated": bool(result.get("navigated")),
            "tab_left_open": bool(result.get("tab_left_open")),
            "tab_note": result.get("tab_note"),
            "vision": result.get("vision"),
            "vision_note": result.get("vision_note"),
            "mock": mock,
        })
        if status == "handoff":
            if continue_after_handoff:
                if site not in skipped_sites:
                    skipped_sites.append(site)
                continue
            stopped_early = True
            stop_reason = (
                f"stopped at {route_id}: {result.get('handoff_state')} "
                "handoff needs you (sign in / solve it yourself in "
                "DeepLinks Chrome), then run the batch again. Remaining "
                "routes were not tried.")
            break
    done_routes = {r["expected_route"] for r in results}
    skipped = [route_id for route_id, _ in tasks
               if route_id not in done_routes]
    counts = {"done": 0, "request_mapping": 0, "approval": 0,
              "handoff": 0, "skipped": 0}
    for r in results:
        counts[r["status"]] += 1
    return {
        "action": "batch",
        "mock": mock,
        "read_only": True,
        "total_routes": len(tasks),
        "group": group,
        "ran": ran,
        "counts": counts,
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
        "skipped_routes": skipped,
        "skipped_sites": skipped_sites,
        "continue_after_handoff": bool(continue_after_handoff),
        "results": results,
    }


_last_benchmark = None


def run_benchmark_app(mock=False, cdp_url=CDP_URL, model_url=MODEL_URL,
                      timeout_s=75, continue_after_handoff=True,
                      runner=None, vision=False):
    """30 held-out real tasks, read-only. Never train on them/results."""
    global _last_benchmark
    from benchmark import benchmark_json, benchmark_markdown, run_benchmark
    if runner is None:
        def runner(task):
            return run_task(task, mock=mock, cdp_url=cdp_url,
                            model_url=model_url, timeout_s=timeout_s,
                            vision=vision)
    report = run_benchmark(
        runner, continue_after_handoff=continue_after_handoff, mock=mock)
    report["markdown"] = benchmark_markdown(report)
    report["export_json"] = benchmark_json(
        {k: v for k, v in report.items()
         if k not in ("markdown", "export_json")})
    _last_benchmark = report
    return report


def get_last_benchmark():
    return _last_benchmark


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeepLinks</title>
<style>
 body{font-family:-apple-system,system-ui,sans-serif;margin:0;background:#0f1115;color:#e8eaed}
 main{max-width:760px;margin:0 auto;padding:28px 18px 60px}
 h1{font-size:28px;margin:0 0 4px} .sub{color:#9aa0a6;margin:0 0 18px}
 .status{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
 .pill{padding:5px 12px;border-radius:999px;font-size:13px;background:#1c1f26;border:1px solid #333}
 .pill.ok{border-color:#2e7d32;color:#81c784}.pill.bad{border-color:#b71c1c;color:#ef9a9a}
 .fix{background:#1c1f26;border:1px solid #444;border-radius:10px;padding:12px;margin:0 0 14px;display:none}
 .fix pre{white-space:pre-wrap;word-break:break-all;margin:6px 0 0;font-size:12.5px;color:#ffd54f}
 .row{display:flex;gap:8px}
 input[type=text]{flex:1;font-size:17px;padding:13px 14px;border-radius:12px;border:1px solid #444;background:#171a20;color:#fff}
 button{font-size:15px;padding:12px 18px;border-radius:12px;border:0;background:#1a73e8;color:#fff;cursor:pointer}
 button:disabled{opacity:.45;cursor:wait}
 .examples{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 22px}
 .examples button{background:#1c1f26;color:#c8d6f5;border:1px solid #333;padding:8px 13px;font-size:13.5px}
 .card{background:#171a20;border:1px solid #333;border-left:6px solid #666;border-radius:12px;padding:16px;margin:12px 0}
 .card.done{border-left-color:#2e7d32}.card.request_mapping{border-left-color:#f9a825}
 .card.approval{border-left-color:#8e24aa}.card.handoff{border-left-color:#b71c1c}
 .badge{font-weight:700;text-transform:uppercase;font-size:12px;letter-spacing:.06em}
 .done .badge{color:#81c784}.request_mapping .badge{color:#ffd54f}.approval .badge{color:#ce93d8}
 .handoff .badge{color:#ef9a9a}
 .batchrow{display:flex;gap:8px;align-items:center;margin:0 0 22px;flex-wrap:wrap}
 .batchrow button{background:#1c1f26;color:#c8d6f5;border:1px solid #333}
 .batchrow .note{color:#9aa0a6;font-size:13px}
 .task{color:#9aa0a6;font-size:13.5px;margin-left:8px}
 .summary{font-size:18px;margin:8px 0 4px}.evidence,.reason{color:#c9ced6;margin:4px 0;word-break:break-word}
 .meta{color:#80868b;font-size:12.5px;margin-top:8px;word-break:break-all}
 details{margin-top:10px}summary{cursor:pointer;color:#9aa0a6;font-size:13px}
 pre.raw{white-space:pre-wrap;word-break:break-word;font-size:12px;color:#aeb6c2}
 h2{font-size:16px;color:#9aa0a6;margin:26px 0 4px}
</style></head><body><main>
<h1>DeepLinks</h1>
<p class="sub">Simple words in. Deepest exact page. Evidence out. Never home, never guess.</p>
<div class="status" id="status"></div>
<div class="fix" id="fix"></div>
<form class="row" id="form">
 <input type="text" id="task" placeholder="check my new followers" autocomplete="off" autofocus>
 <button type="submit" id="run">Run</button>
</form>
<div class="examples" id="examples"></div>
<div class="batchrow">
 <label class="note"><input type="checkbox" id="vision"> Vision confirmation (optional, local Ollama vision model)</label>
 <span class="note">Screenshots the exact tab and confirms the visible target/state. Confirmation only: never overrides DOM evidence or approval gates. If the vision model is not pulled, it reports unavailable and nothing else changes.</span>
</div>
<details><summary>Form filling (optional): values you provide, submit only with explicit approval</summary>
<textarea id="formvalues" rows="3" style="width:100%;margin:8px 0;background:#171a20;color:#fff;border:1px solid #444;border-radius:10px;padding:10px" placeholder='{"Full name":"...","Email":"..."}'></textarea>
<input type="text" id="submitapproval" style="width:100%" placeholder="Only to submit: I approve submitting this form to example.com">
</details>
<div class="batchrow">
 <button type="button" id="batch">Batch test core routes (read-only)</button>
 <label class="note"><input type="checkbox" id="batchexpansion"> include expansion routes (many sites, can take a long time)</label>
 <label class="note"><input type="checkbox" id="batchcontinue" checked> continue other sites after a sign-in handoff (skip that site)</label>
 <span class="note">Runs routes one by one, no changes.</span>
</div>
<div class="batchrow">
 <button type="button" id="benchmark">Benchmark 30 real tasks (read-only, held-out)</button>
 <label class="note"><input type="checkbox" id="benchcontinue" checked> continue other sites after a sign-in handoff (skip that site)</label>
 <span class="note">Simple-language tasks across X/Facebook/Gmail/SAM/OpenRouter/GitHub/search/identity/unknown/approval/combined. No changes. Never train on these tasks or results. Can take many minutes.</span>
</div>
<div id="benchmarkresult"></div>
<div id="batchresult"></div>
<div id="result"></div>
<h2>History</h2>
<div id="history"></div>
<script>
const EXAMPLES = __EXAMPLES__;
const $ = id => document.getElementById(id);
function parseFormValues(){const v=$('formvalues').value.trim();if(!v)return null;try{return JSON.parse(v)}catch(e){return null}}
function esc(s){const d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML}
async function loadStatus(){
  try{
    const s = await (await fetch('/api/status')).json();
    $('status').innerHTML =
      `<span class="pill ${s.model_ok?'ok':'bad'}">Model: ${s.model_ok?'running':'not running'} (${esc(s.model_url)})</span>`+
      `<span class="pill ${s.chrome_ok?'ok':'bad'}">Chrome 9223: ${s.chrome_ok?'running':'not running'}</span>`+
      `<span class="pill ${s.vision_ok?'ok':''}">Vision ${esc(s.vision_model||'')}: ${s.vision_ok?'ready':'not pulled (optional)'}</span>`+
      (s.mock?'<span class="pill">Offline mock mode</span>':'');
    const fixes=[];
    if(s.model_fix) fixes.push('Start the model server in a Terminal tab and leave it open:<pre>'+esc(s.model_fix)+'</pre>');
    if(s.chrome_fix) fixes.push('Reopen DeepLinks Chrome:<pre>'+esc(s.chrome_fix)+'</pre>');
    if(s.vision_fix) fixes.push('Vision confirmation is optional. To enable it, pull the local vision model once:<pre>'+esc(s.vision_fix)+'</pre>');
    if(s.vision_default) $('vision').checked=true;
    $('fix').style.display = fixes.length?'block':'none';
    $('fix').innerHTML = fixes.join('<hr>');
  }catch(e){ $('status').innerHTML='<span class="pill bad">App server unreachable</span>'; }
}
function visionLine(r){
  const v=r.vision; if(!v) return '';
  const label = v.status==='confirmed'?'Vision confirmed':
    v.status==='not_confirmed'?'Vision did NOT confirm':
    v.status==='unavailable'?'Vision unavailable':
    v.status==='invalid_response'?'Vision reply invalid':'Vision not run';
  let h=`<div class="evidence">${esc(label)} (${esc(v.model||'')}${v.mock?', mock':''})`;
  if(v.visible_text) h+=`: &ldquo;${esc(v.visible_text)}&rdquo;`;
  if(v.reason) h+=` — ${esc(v.reason)}`;
  h+='</div>';
  if(r.vision_note) h+=`<div class="reason">${esc(r.vision_note)}</div>`;
  return h;
}
function card(r){
  const approval = r.approval_required || r.action==='approval-gate';
  const cls = approval && r.action!=='done' ? 'approval' : (r.action||'request_mapping');
  const label = approval ? (r.action==='done'?'done — approval still required for the change':'approval required') : r.action;
  let h = `<div class="card ${esc(cls)}"><span class="badge">${esc(label)}</span>`+
          `<span class="task">${esc(r.request||'')}</span>`;
  if(r.summary) h += `<div class="summary">${esc(r.summary)}</div>`;
  if(r.evidence) h += `<div class="evidence">${esc(r.evidence)}</div>`;
  if(r.user_message) h += `<div class="evidence">${esc(r.user_message)}</div>`;
  if(r.reason) h += `<div class="reason">${esc(r.reason)}</div>`;
  if(r.retried) h += `<div class="evidence">Retried once with longer wait: ${esc(r.retry_reason||'evidence was empty first attempt')}</div>`;
  h += visionLine(r);
  if(r.tab_note) h += `<div class="evidence">${esc(r.tab_note)}</div>`;
  if(r.approval_gate) h += `<div class="reason">${esc(r.approval_gate)}</div>`;
  const meta=[r.source?('source: '+r.source):'', r.route?('route: '+r.route):'',
              r.final_url||'', r.title||''].filter(Boolean).join(' · ');
  if(meta) h += `<div class="meta">${esc(meta)}</div>`;
  h += `<details><summary>Raw result</summary><pre class="raw">${esc(JSON.stringify(r,null,1))}</pre></details></div>`;
  return h;
}
async function loadHistory(){
  try{
    const h = await (await fetch('/api/history')).json();
    $('history').innerHTML = h.slice().reverse().map(card).join('') ||
      '<p class="sub">Nothing yet.</p>';
  }catch(e){}
}
EXAMPLES.forEach(t=>{
  const b=document.createElement('button'); b.type='button'; b.textContent=t;
  b.onclick=()=>{ $('task').value=t; $('form').requestSubmit(); };
  $('examples').appendChild(b);
});
$('form').addEventListener('submit', async e=>{
  e.preventDefault();
  const task=$('task').value.trim(); if(!task) return;
  $('run').disabled=true; $('run').textContent='Working…';
  $('result').innerHTML='<div class="card"><span class="badge">Running</span>'+
    '<span class="task">'+esc(task)+'</span><div class="reason">Opening the exact page and polling for its read-target evidence. Known routes with empty evidence retry once with a longer wait (Gmail up to 60 seconds first attempt); this can take a few minutes.</div></div>';
  try{
    const resp = await fetch('/api/run',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({task,vision:$('vision').checked,form_values:parseFormValues(),submit_approval:$('submitapproval').value.trim()||null})});
    const r = await resp.json();
    $('result').innerHTML = card(r);
  }catch(err){
    $('result').innerHTML = card({action:'request_mapping',request:task,
      reason:'App request failed: '+err});
  }
  $('run').disabled=false; $('run').textContent='Run';
  loadStatus(); loadHistory();
});
function batchCard(r){
  let h = `<div class="card ${esc(r.status)}"><span class="badge">${esc(r.status)}</span>`+
          `<span class="task">${esc(r.route)} · ${esc(r.task)}</span>`;
  if(r.summary) h += `<div class="summary">${esc(r.summary)}</div>`;
  if(r.evidence) h += `<div class="evidence">${esc(r.evidence)}</div>`;
  if(r.user_message) h += `<div class="evidence">${esc(r.user_message)}</div>`;
  if(r.approval_required) h += `<div class="reason">Approval required for the change; state read only, change NOT made.</div>`;
  if(r.next) h += `<div class="reason">${esc(r.next)}</div>`;
  if(r.reason && r.status!=='done') h += `<div class="reason">${esc(r.reason)}</div>`;
  if(r.retried) h += `<div class="evidence">Retried once with longer wait: ${esc(r.retry_reason||'evidence was empty first attempt')}</div>`;
  h += visionLine(r);
  if(r.tab_note) h += `<div class="evidence">${esc(r.tab_note)}</div>`;
  const meta=[r.source?('source: '+r.source):'',
              r.url_verified===true?'url verified':(r.url_verified===false?'url NOT verified':''),
              r.final_url||'', r.title||''].filter(Boolean).join(' · ');
  if(meta) h += `<div class="meta">${esc(meta)}</div>`;
  return h + '</div>';
}
$('batch').addEventListener('click', async ()=>{
  $('batch').disabled=true; $('run').disabled=true;
  $('batch').textContent='Batch running…';
  $('batchresult').innerHTML='<div class="card"><span class="badge">Batch running</span>'+
    '<div class="reason">Testing routes one by one, read-only. Tabs come to the front; they close only when done with evidence, and stay open if a site needs sign-in or shows no evidence. This can take several minutes.</div></div>';
  try{
    const resp = await fetch('/api/batch',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({group:$('batchexpansion').checked?'all':'core',continue_after_handoff:$('batchcontinue').checked,vision:$('vision').checked})});
    const b = await resp.json();
    if(b.action!=='batch'){
      $('batchresult').innerHTML = card(b);
    }else{
      const c=b.counts||{};
      let h = `<h2>Batch report — ${b.ran}/${b.total_routes} routes · `+
        `${c.done||0} done · ${c.request_mapping||0} request_mapping · `+
        `${c.approval||0} approval · ${c.handoff||0} handoff · ${c.skipped||0} skipped</h2>`;
      if(b.stopped_early) h += `<div class="card handoff"><span class="badge">Stopped early</span><div class="reason">${esc(b.stop_reason||'')}</div>`+
        (b.skipped_routes&&b.skipped_routes.length?`<div class="meta">Skipped: ${esc(b.skipped_routes.join(', '))}</div>`:'')+'</div>';
      if(b.skipped_sites&&b.skipped_sites.length) h += `<div class="card handoff"><span class="badge">Sign-in needed</span><div class="reason">Sites skipped after a sign-in handoff: ${esc(b.skipped_sites.join(', '))}. Sign in yourself in the tab(s) left open, then run the batch again. Other sites continued.</div></div>`;
      h += (b.results||[]).map(batchCard).join('');
      $('batchresult').innerHTML = h;
    }
  }catch(err){
    $('batchresult').innerHTML = card({action:'request_mapping',request:'batch test',
      reason:'Batch request failed: '+err});
  }
  $('batch').disabled=false; $('run').disabled=false;
  $('batch').textContent='Batch test core routes (read-only)';
  loadStatus(); loadHistory();
});
function download(name, text, type){
  const a=document.createElement('a');
  a.href=URL.createObjectURL(new Blob([text],{type}));
  a.download=name; a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),2000);
}
$('benchmark').addEventListener('click', async ()=>{
  $('benchmark').disabled=true; $('batch').disabled=true; $('run').disabled=true;
  $('benchmark').textContent='Benchmark running…';
  $('benchmarkresult').innerHTML='<div class="card"><span class="badge">Benchmark running</span>'+
    '<div class="reason">30 held-out tasks, read-only, one by one. Tabs close only on done with evidence; sign-in tabs stay open for you. This can take many minutes.</div></div>';
  try{
    const resp = await fetch('/api/benchmark',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({continue_after_handoff:$('benchcontinue').checked,vision:$('vision').checked})});
    const b = await resp.json();
    if(b.action!=='benchmark'){
      $('benchmarkresult').innerHTML = card(b);
    }else{
      const c=b.counts||{}, sc=b.status_counts||{};
      let h = `<h2>Benchmark report — ${c.pass||0} pass · ${c.fail||0} fail · `+
        `${c.inconclusive||0} inconclusive · ${c.skipped||0} skipped of ${b.total_tasks}</h2>`+
        `<div class="card"><div class="evidence">Statuses: ${sc.done||0} done · `+
        `${sc.request_mapping||0} request_mapping · ${sc.approval||0} approval · `+
        `${sc.handoff||0} handoff · ${sc.skipped||0} skipped</div>`+
        `<div class="meta">Pass rate scored (pass/fail): ${b.pass_rate_scored} · `+
        `all tasks: ${b.pass_rate_all}`+
        (b.skipped_sites&&b.skipped_sites.length?` · sites skipped after handoff: ${esc(b.skipped_sites.join(', '))}`:'')+
        `</div><div class="batchrow" style="margin:12px 0 0">`+
        `<button type="button" id="benchmd">Download Markdown report</button>`+
        `<button type="button" id="benchjson">Download JSON report</button></div></div>`;
      if(b.stop_reason) h += `<div class="card handoff"><span class="badge">Stopped early</span><div class="reason">${esc(b.stop_reason)}</div></div>`;
      h += (b.results||[]).map(r=>{
        const cls = r.verdict==='pass'?'done':(r.verdict==='fail'?'handoff':
                    (r.verdict==='inconclusive'?'request_mapping':'approval'));
        let x = `<div class="card ${cls}"><span class="badge">${esc(r.verdict)} · ${esc(r.status)}</span>`+
          `<span class="task">${esc(r.id)} · ${esc(r.task)}</span>`;
        if(r.summary) x += `<div class="summary">${esc(r.summary)}</div>`;
        if(r.evidence && r.evidence!==r.summary) x += `<div class="evidence">${esc(r.evidence)}</div>`;
        if(r.reasons&&r.reasons.length) x += `<div class="reason">${esc(r.reasons.join('; '))}</div>`;
        if(r.retried) x += `<div class="evidence">Retried once with longer wait.</div>`;
        x += visionLine(r);
        if(r.tab_note) x += `<div class="evidence">${esc(r.tab_note)}</div>`;
        const meta=[('expected: '+(r.expected_route||'-')+' / '+(r.expected_statuses||[]).join('|')+
                     ' / '+(r.expected_evidence_type||'-')),
                    r.route?('route: '+r.route):'', r.source?('source: '+r.source):'',
                    r.final_url||''].filter(Boolean).join(' · ');
        x += `<div class="meta">${esc(meta)}</div></div>`;
        return x;
      }).join('');
      $('benchmarkresult').innerHTML = h;
      $('benchmd').onclick=()=>download('deeplinks-benchmark.md', b.markdown||'', 'text/markdown');
      $('benchjson').onclick=()=>download('deeplinks-benchmark.json', b.export_json||'', 'application/json');
    }
  }catch(err){
    $('benchmarkresult').innerHTML = card({action:'request_mapping',request:'benchmark',
      reason:'Benchmark request failed: '+err});
  }
  $('benchmark').disabled=false; $('batch').disabled=false; $('run').disabled=false;
  $('benchmark').textContent='Benchmark 30 real tasks (read-only, held-out)';
  loadStatus(); loadHistory();
});
loadStatus(); loadHistory();
</script></main></body></html>
"""


def make_handler(mock_default=False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, content_type="application/json"):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                page = PAGE.replace("__EXAMPLES__", json.dumps(EXAMPLES))
                self._send(200, page, "text/html; charset=utf-8")
            elif self.path == "/api/status":
                status = check_status()
                status["mock"] = mock_default
                self._send(200, json.dumps(status))
            elif self.path.startswith("/api/benchmark/export"):
                report = get_last_benchmark()
                if not report:
                    self._send(404, json.dumps(
                        {"error": "no benchmark run yet"}))
                elif "format=md" in self.path:
                    self._send(200, report["markdown"],
                               "text/markdown; charset=utf-8")
                else:
                    self._send(200, report["export_json"])
            elif self.path == "/api/history":
                self._send(200, json.dumps(get_history()))
            else:
                self._send(404, json.dumps({"error": "not found"}))

        def do_POST(self):
            if self.path not in ("/api/run", "/api/batch", "/api/benchmark"):
                self._send(404, json.dumps({"error": "not found"}))
                return
            try:
                length = min(int(self.headers.get("Content-Length") or 0),
                             20000)
                payload = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._send(400, json.dumps(
                    {"action": "request_mapping",
                     "reason": "bad JSON body"}))
                return
            if not _run_lock.acquire(blocking=False):
                self._send(409, json.dumps(
                    {"action": "request_mapping",
                     "request": payload.get("task", "batch test"),
                     "reason": "another DeepLinks task is already "
                               "running; wait for it to finish"}))
                return
            try:
                mock = bool(payload.get("mock", mock_default))
                if self.path == "/api/batch":
                    result = run_batch(
                        mock=mock, group=payload.get("group", "core"),
                        continue_after_handoff=bool(
                            payload.get("continue_after_handoff", True)),
                        vision=bool(payload.get("vision", False)))
                elif self.path == "/api/benchmark":
                    result = run_benchmark_app(
                        mock=mock,
                        continue_after_handoff=bool(
                            payload.get("continue_after_handoff", True)),
                        vision=bool(payload.get("vision", False)))
                else:
                    fv = payload.get("form_values")
                    result = run_task(
                        payload.get("task", ""), mock=mock,
                        form_values=fv if isinstance(fv, dict) else None,
                        submit_approval=payload.get("submit_approval"),
                        vision=bool(payload.get("vision", False)))
            except Exception as e:  # never crash the app on one task
                result = {"action": "request_mapping",
                          "request": payload.get("task", "batch test"),
                          "reason": f"executor error: {e}"}
            finally:
                _run_lock.release()
            self._send(200, json.dumps(result))

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description="DeepLinks local app")
    ap.add_argument("--host", default=APP_HOST)
    ap.add_argument("--port", type=int, default=APP_PORT)
    ap.add_argument("--mock", action="store_true",
                    help="offline fixture pages; no Chrome/model needed")
    args = ap.parse_args(argv)
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(mock_default=args.mock))
    print(f"DeepLinks app: http://{args.host}:{args.port}"
          + (" (mock/offline)" if args.mock else ""))
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
