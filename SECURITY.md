# DeepLinks security and approval rules

These rules are enforced by the executor code, not just promised by the
model. The raw model alone is not the web agent; always run it through
the app/executor.

1. **Closed world.** Navigate URLs must match a registry route or a
   validated template. Invented URLs, home/root pages when a deeper
   route exists, and silent redirects are rejected.
2. **Evidence-only done.** A task is done only with evidence read from
   the page (final URL + DOM/text). No evidence means
   `request_mapping`; DeepLinks never guesses URLs, selectors, counts,
   or data.
3. **Approval gates.** Pay, send, delete, submit, create-filter,
   turn-off, cancel, renew and similar changes stop at
   `approval_required`. Approval must name the exact action and
   destination; a bare “yes” is rejected. Read-only navigation to the
   exact page happens first so you see the real state.
4. **You sign in.** Login, CAPTCHA, passwords, one-time codes, and card
   details are always handled by you in the DeepLinks Chrome window.
   DeepLinks never types, reads, or stores them. The tab is left open
   for handoff and the task resumes at the exact step.
5. **Forms.** Only values you provide are filled; password, code, and
   file fields are never filled; submit requires explicit approval.
6. **Vision.** Screenshots go only to your local Ollama vision model,
   are never stored in results/history, and confirmation never
   overrides DOM evidence, the registry, or approval gates.
7. **Local only.** Model, executor, registry, and page data stay on
   your Mac (ports 8765 app, 9223 Chrome CDP, 11434 Ollama, 8080 MLX).
   Masked key names only are reported from key pages; full secrets are
   never echoed.
8. **Held-out benchmark.** Benchmark tasks and results must never be
   trained on. Feedback training uses separate failure examples and
   must protect identity, SAM, mentions, and noisy-history behavior.
9. **Package hygiene.** This release contains no model weights, no
   secrets, and no benchmark training data. Verify with
   `shasum -a 256 -c SHA256SUMS` before running.
