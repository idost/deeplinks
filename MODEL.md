# DeepLinks

**Simple words in. Deepest exact page. Evidence out. Never home, never guess.**

DeepLinks is a small local web-navigation model fine-tuned from Qwen3-4B. It turns plain requests like “check my new followers,” “open Gmail filters,” or “are my Facebook fan subscriptions on?” into one precise action: jump straight to the deepest exact route, tab, element, form, or state, then read or act with evidence.

Its main quality is precision. DeepLinks does not start from a homepage and wander through menus. It does not guess URLs, selectors, or data. When a target is not mapped, it asks for mapping instead of inventing an address. When a change needs approval, such as paying, sending, deleting, submitting, or turning something off, it stops and waits for explicit approval naming the exact action and destination. It never claims done without evidence from the page.

DeepLinks knows its identity and purpose from training, not from being reminded each time. Users do not need technical words like site map or JSON; those stay internal. The model outputs one structured action at a time, while the executor around it enforces the guarantees: a verified registry of routes, closed-world URLs, login and CAPTCHA handoff to the user, approval gates, and evidence checks before anything is reported done.

Trained and tested on Abdullah Khodadad's real sites and tasks: X, Facebook, Gmail, SAM.gov, OpenRouter, GitHub, Google Calendar, and more. Live benchmark: 28 of 30 held-out simple-language tasks passed, 0 failed; the only unfinished item was a SAM.gov sign-in. Model v7 scored 112/117 on its held-out test.

DeepLinks runs locally on a Mac with MLX or Ollama. Your accounts, passwords, and page data stay on your machine. Sign-in is always done by you; DeepLinks never touches your password.

Base model: Qwen/Qwen3-4B by Alibaba Cloud / Qwen Team, Apache 2.0. Fine-tune, registry, executor, and app by Abdullah Khodadad.

Release v1 status (Dec 22, 2026 قوس): app v14 with optional local vision
confirmation (qwen2.5vl:7b; live benchmark 21 confirmed / 4 not confirmed /
5 not run), Ollama offline converter v4 verified live, benchmark 28 pass /
0 fail. Known limit: SAM.gov exact Entity Workspace page is reached but
entity-status evidence is not yet extracted. No weights in this package.
