# License and attribution

## Base model

DeepLinks v7 is a LoRA fine-tune fused into Qwen3-4B
(mlx-community/Qwen3-4B-4bit locally).

- Base model: **Qwen/Qwen3-4B** by **Alibaba Cloud / Qwen Team**
- License: **Apache License 2.0**
  (https://www.apache.org/licenses/LICENSE-2.0)

Keep the Apache 2.0 license text and attribution notices with any
redistribution of model weights or GGUF files built from this package.
This package itself contains no model weights; conversion happens on
your Mac from your local fused model.

## Other components

- Vendored llama.cpp b6500 `gguf-py` (under `ollama/vendor/`): MIT
  License, license file included in that folder. One patch: the
  `mistral_common` import is made optional; the Qwen3 path does not
  need it.
- Ollama and llama.cpp are separate projects under their own licenses
  (MIT) and are not bundled, except the vendored gguf-py above.
- Optional vision model `qwen2.5vl:7b` is pulled by you from Ollama
  under its own license (Qwen2.5-VL, Apache 2.0 for the 7B model).
- DeepLinks fine-tune, registry, executor, app, and converter:
  Abdullah Khodadad.
