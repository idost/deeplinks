#!/bin/bash
# DeepLinks release v1: app v14 with Ollama deeplinks model (11434).
set -euo pipefail
cd "$(dirname "$0")/../app"
exec ./start-app-ollama.sh "$@"
