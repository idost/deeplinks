#!/bin/bash
# DeepLinks v7 MLX fused -> f16 GGUF -> Ollama. OFFLINE, no torch/transformers.
# Uses convert_qwen3_safetensors.py (numpy + vendored gguf-py only).
set -euo pipefail
SRC="${1:-$HOME/mlx-train/deeplinks-v7-fused}"
OUTDIR="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-$HOME/mlx-env/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"
echo "Source: $SRC"; echo "Output: $OUTDIR"; echo "Python: $PY"
[ -d "$SRC" ] || { echo "ERROR: fused model folder not found: $SRC"; exit 1; }
[ -f "$SRC/config.json" ] || { echo "ERROR: config.json missing in $SRC"; exit 1; }
ls "$SRC"/*.safetensors >/dev/null 2>&1 || { echo "ERROR: no .safetensors weights in $SRC"; exit 1; }
"$PY" -c "import numpy" 2>/dev/null || { echo "ERROR: numpy missing in $PY (mlx-lm normally provides it)"; exit 3; }
F16="$OUTDIR/deeplinks-v7-f16.gguf"
# Always reconvert via a temp file: a GGUF left by an older/failed run must
# never be reused silently.
"$PY" "$OUTDIR/convert_qwen3_safetensors.py" "$SRC" --outfile "$F16.tmp"
mv "$F16.tmp" "$F16"
ls -lh "$F16"
command -v ollama >/dev/null || { echo "GGUF ready. Install Ollama, then: ollama create deeplinks -f Modelfile"; exit 0; }
(cd "$OUTDIR" && ollama create deeplinks -f Modelfile)
echo "Done. Test: $PY test_ollama.py"
