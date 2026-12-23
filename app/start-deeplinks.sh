#!/bin/bash
# DeepLinks one-command launcher (Mac), app v14.
# Model: Ollama "deeplinks" on 11434 if present, else MLX server 8080.
# Vision (optional): local Ollama vision model, toggle in the UI.
# Checks DeepLinks Chrome (CDP 9223), prints exact reopen commands if
# anything is missing, then starts the app on http://127.0.0.1:8765.
set -u
cd "$(dirname "$0")"

if [ -x "$HOME/mlx-env/bin/python" ]; then
  PY="$HOME/mlx-env/bin/python"
else
  PY="python3"
fi

echo "== DeepLinks checks =="
if curl -s -m 2 http://127.0.0.1:11434/v1/models 2>/dev/null | grep -q deeplinks; then
  export DEEPLINKS_SERVER="http://127.0.0.1:11434/v1"
  export DEEPLINKS_MODEL="deeplinks"
  echo "Model: Ollama deeplinks on 11434 (running)"
elif curl -s -m 2 http://127.0.0.1:8080/v1/models >/dev/null 2>&1; then
  echo "Model: MLX server on 8080 (running)"
else
  echo "Model: NOT running. Either start Ollama (ollama serve; model deeplinks)"
  echo "or start the MLX server in a new Terminal tab and leave it open:"
  echo "  source ~/mlx-env/bin/activate"
  echo "  mlx_lm.server --model ~/mlx-train/deeplinks-v7-fused --host 127.0.0.1 --port 8080"
  echo "(The app still works: registry fallback decides if the model is down.)"
fi

VISION_MODEL="${DEEPLINKS_VISION_MODEL:-qwen2.5vl:7b}"
if curl -s -m 2 http://127.0.0.1:11434/api/tags 2>/dev/null | grep -q "$VISION_MODEL"; then
  echo "Vision: $VISION_MODEL ready (tick 'Vision confirmation' in the app)"
else
  echo "Vision: $VISION_MODEL not pulled (optional). When network allows:"
  echo "  ollama pull $VISION_MODEL"
  echo "Until then the vision toggle reports unavailable and nothing else changes."
fi

if curl -s -m 2 http://127.0.0.1:9223/json/version >/dev/null 2>&1; then
  echo "DeepLinks Chrome 9223: running"
else
  echo "DeepLinks Chrome 9223: NOT running. Reopen it with:"
  echo "  nohup \"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome\" --remote-debugging-port=9223 --user-data-dir=\"\$HOME/chrome-deeplinks-profile\" >/tmp/deeplinks-chrome.log 2>&1 &"
  echo "Then sign in to X/Facebook/Gmail in that Chrome window yourself once."
fi

echo "Starting DeepLinks app: http://127.0.0.1:8765  (Ctrl+C in this tab stops it)"
# Open the UI shortly after the server starts.
( sleep 1
  if command -v open >/dev/null 2>&1; then open "http://127.0.0.1:8765";
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "http://127.0.0.1:8765";
  fi ) &
exec "$PY" app.py "$@"
