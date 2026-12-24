#!/usr/bin/env bash
# Download the embedding model for the optional "possibly related" search (about 135 MB, MIT licence) and check its hashes.
# Usage: scripts/get-model.sh [directory, default ./model]
set -euo pipefail
OUT=${1:-./model}
BASE=https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3
mkdir -p "$OUT"
get() {  # remote file, local name, sha256; the file gets its real name only after the check
  curl -fL --retry 3 -o "$OUT/$2.part" "$BASE/$1"
  sum=$( (sha256sum "$OUT/$2.part" 2>/dev/null || shasum -a 256 "$OUT/$2.part") | cut -d' ' -f1)
  [ "$sum" = "$3" ] || { echo "wrong hash for $2: $sum" >&2; exit 1; }
  mv "$OUT/$2.part" "$OUT/$2"
}
get tokenizer.json tokenizer.json 0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39
get onnx/model_qint8_avx512_vnni.onnx model.onnx dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88
echo "model ready in $OUT"
