# DeepLinks release v1 — release notes

Date: Dec 22, 2026 (قوس)

**Simple words in. Deepest exact page. Evidence out. Never home, never guess.**

## What is in this release

- **Model:** DeepLinks v7, LoRA fine-tune of Qwen3-4B (MLX 4-bit fused
  locally). Held-out model test **112/117**. Model v8 scored 109/117 and
  is deliberately not used. No weights in this package; conversion
  happens on your Mac.
- **App v14:** local web UI on http://127.0.0.1:8765, executor with
  closed-world registry (47 routes), raw-CDP Chrome driver (port 9223),
  evidence-only done, approval gates, login/CAPTCHA handoff, batch test,
  held-out benchmark, safe form-filling foundation, and optional vision
  confirmation. **125/125 unit tests pass.**
- **Ollama offline converter v4:** MLX affine 4-bit dequantization to
  f16 GGUF, then `ollama create deeplinks`. Fully offline: no clone, no
  brew, no pip, no torch. Verified live on the Mac: 253 quantized
  tensors converted, GGUF 8.05 GB, Ollama create succeeded, smoke test
  returned valid one-JSON navigate.
- **Vision confirmation:** CDP screenshot of the exact tab checked by a
  local Ollama vision model (`qwen2.5vl:7b`, 6.0 GB) returning strict
  JSON. Confirmation only; never overrides DOM evidence, registry, or
  approval gates; unavailable vision keeps v13 behavior.

## Verified results

- Live benchmark (30 held-out simple-language tasks, read-only):
  **28 pass / 0 fail**, 1 inconclusive, 1 skipped under MLX and Ollama;
  latest vision-on run **28 pass / 0 fail / 2 inconclusive / 0 skipped**
  (SAM only). Pass rate on scored tasks 1.0.
- Vision live: **21 confirmed, 4 not confirmed, 5 not run** across the
  benchmark; benchmark scoring never reads the vision result.
- Mock benchmark: 30 pass / 0 fail, with and without vision.
- Core live evidence verified on X (followers/profile/notifications/
  mentions/search), Facebook (monetization/subscriptions state), Gmail
  (inbox/search/filters), OpenRouter (keys masked, balance), GitHub
  (repo/search), Google Calendar.

## Known limits

- **SAM.gov extractor:** exact Entity Workspace URL is reached and
  verified, but entity-status evidence is not yet extracted, so SAM
  tasks end `request_mapping`/handoff, not done. SAM sign-in and
  Login.gov capacity are separate gates. This is the only benchmark
  blocker.
- Expansion routes are unverified until live done-with-evidence;
  extractor evidence quality varies (e.g. Gmail filter count, GitHub
  README heading).
- Forms: detect/fill user-provided values only; deep multi-step forms
  are future work.
- No vision in the text model itself; vision is a separate local model.
- Sign-in sessions expire; site layout changes can require extractor
  updates. Failures are honest, never guessed.

## Security and approval rules

See `SECURITY.md`. In short: closed-world URLs, evidence-only done,
explicit approval naming action + destination before any change,
login/CAPTCHA/passwords always handled by you, screenshots only to
local Ollama and never stored, benchmark tasks held out and never
trained on. This package contains no model weights, no secrets, and no
benchmark training data.

## Versions in this package

| Component | Version | Source package |
|---|---|---|
| Model | DeepLinks v7 (112/117) | local fused folder, not included |
| App | v14 (125/125 tests) | deeplinks-app-v14.zip |
| Ollama converter | offline v4 | deeplinks-ollama-offline-v4.zip |
| Vision model | qwen2.5vl:7b (optional pull) | Ollama registry |

Exact filenames and SHA-256 checksums: `MANIFEST.json` and `SHA256SUMS`.
