# DeepLinks — release v1

**Simple words in. Deepest exact page. Evidence out. Never home, never guess.**

DeepLinks turns plain requests (“check my new followers”, “open Gmail
filters”, “are my Facebook fan subscriptions on?”) into one precise
action: jump straight to the deepest exact route, tab, element, form, or
state, then read or act with evidence. It does not start from a homepage
and wander menus, does not guess URLs or data, asks for mapping when a
target is unmapped, and never claims done without page evidence.

This release contains **no model weights and no secrets**. The model is
built on your Mac from your local fused DeepLinks v7 folder, or served by
MLX from that folder. See `MODEL.md` for the model description and
`RELEASE-NOTES.md` for scores and known limits.

## Contents

- `app/` — DeepLinks app v14 (executor, registry, evidence, approval
  gates, optional vision confirmation, held-out benchmark runner).
  Stdlib-only Python; no pip installs.
- `ollama/` — Ollama offline converter v4: MLX fused model → f16 GGUF →
  `ollama create deeplinks`, fully offline (vendored llama.cpp b6500
  gguf-py, MIT; safetensors-only converter with MLX 4-bit
  dequantization; no torch, no clone, no brew, no pip).
- `MODEL.md`, `RELEASE-NOTES.md`, `SECURITY.md`, `LICENSE-NOTICE.md`.

## Requirements (Mac)

- macOS with Google Chrome and Python 3 (the launcher prefers
  `~/mlx-env/bin/python` when present).
- One model route:
  - **Ollama (recommended):** Ollama installed, plus your fused model
    folder `~/mlx-train/deeplinks-v7-fused` for the one-time conversion.
  - **MLX:** `mlx-lm` serving the fused folder on port 8080.
- Optional vision: `ollama pull qwen2.5vl:7b` (about 6 GB; smaller
  `qwen2.5vl:3b` works with `DEEPLINKS_VISION_MODEL=qwen2.5vl:3b`).

## Install

```bash
unzip -o ~/Downloads/deeplinks-release-v1.zip -d ~/
cd ~/deeplinks-release-v1
```

### 1. Build the Ollama model (once, offline)

```bash
cd ~/deeplinks-release-v1/ollama
./convert-to-gguf.sh            # uses ~/mlx-train/deeplinks-v7-fused
~/mlx-env/bin/python test_ollama.py
```

This writes `deeplinks-v7-f16.gguf` (about 8 GB; delete after import to
save space) and runs `ollama create deeplinks`. A different fused folder:
`./convert-to-gguf.sh ~/path/to/fused`.

MLX alternative, in its own Terminal tab, left open:

```bash
source ~/mlx-env/bin/activate
mlx_lm.server --model ~/mlx-train/deeplinks-v7-fused --host 127.0.0.1 --port 8080
```

### 2. Start DeepLinks Chrome (signed-in profile, port 9223)

```bash
nohup "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9223 --user-data-dir="$HOME/chrome-deeplinks-profile" >/tmp/deeplinks-chrome.log 2>&1 &
```

Sign in to X / Facebook / Gmail in that Chrome window yourself, once.
DeepLinks never touches your password; login and CAPTCHA are always
handed back to you.

### 3. Start the app

```bash
lsof -ti :8765 | xargs kill     # stop any older app first
cd ~/deeplinks-release-v1/app
./start-deeplinks.sh
```

Open http://127.0.0.1:8765. The launcher auto-detects Ollama
`deeplinks` on 11434, else MLX on 8080, and reports Chrome 9223 and
vision-model readiness. Type a simple task, or click an example.
Tick **Vision confirmation** to screenshot the exact tab and have the
local vision model confirm the visible target/state (confirmation only;
it never overrides DOM evidence or approval gates).

## Verify the package

```bash
cd ~/deeplinks-release-v1/app
~/mlx-env/bin/python -m unittest discover -s tests
```

Expected: **125 tests pass**.

## Safety rules (built in, not optional)

- Closed-world registry: navigate URLs must match a registry route or a
  validated template; invented URLs and home/root redirects are rejected.
- Done requires evidence from the page; no evidence means
  `request_mapping`, never a guess.
- Approval gates: pay, send, delete, submit, create-filter, turn-off and
  similar changes stop until approval names the exact action and
  destination; a bare “yes” is rejected.
- Login/CAPTCHA handoff: you sign in yourself; passwords, codes, and
  card details are never typed by DeepLinks.
- Form filling uses only values you provide; never password/code/file
  fields; never submits without explicit approval.
- Vision is confirmation only and the screenshot goes only to your
  local Ollama; it is never stored in results/history.
- The benchmark tasks in `app/benchmark.json` are held out: **never
  train on them or their results.**

## Known limits

- SAM.gov: the exact Entity Workspace page is reached, but the evidence
  extractor does not yet read entity status from it, so SAM tasks report
  `request_mapping`/handoff instead of done. Sign-in sessions and
  Login.gov capacity also gate SAM.
- Registry expansion routes (47 routes total) are mostly unverified
  until each returns live done-with-evidence; core routes are verified.
- Form filling is a safe foundation, not deep multi-step form completion.
- Site layout changes can break extractors; evidence rules make those
  failures honest (`request_mapping`) rather than wrong.

## License

Base model Qwen/Qwen3-4B by Alibaba Cloud / Qwen Team, Apache License
2.0. See `LICENSE-NOTICE.md`. Keep the Apache 2.0 license and
attribution with any redistribution of weights or GGUF files you build.
