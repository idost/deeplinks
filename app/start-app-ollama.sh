#!/bin/bash
# DeepLinks app v14 with Ollama deeplinks model (11434) + optional vision.
set -euo pipefail
cd "$(dirname "$0")"
export DEEPLINKS_SERVER="http://127.0.0.1:11434/v1"
export DEEPLINKS_MODEL="deeplinks"
curl -s -m 2 http://127.0.0.1:11434/v1/models >/dev/null && echo "Ollama 11434: running" || echo "Ollama NOT running. Start: ollama serve"
VISION_MODEL="${DEEPLINKS_VISION_MODEL:-qwen2.5vl:7b}"
curl -s -m 2 http://127.0.0.1:11434/api/tags 2>/dev/null | grep -q "$VISION_MODEL" \
  && echo "Vision: $VISION_MODEL ready" \
  || echo "Vision: $VISION_MODEL not pulled (optional). When network allows: ollama pull $VISION_MODEL"
curl -s -m 2 http://127.0.0.1:9223/json/version >/dev/null && echo "Chrome 9223: running" || echo "Chrome 9223 NOT running (see README)"
if [ -x "$HOME/mlx-env/bin/python" ]; then PY="$HOME/mlx-env/bin/python"; else PY="python3"; fi
exec "$PY" app.py "$@"
