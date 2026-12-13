#!/usr/bin/env bash
# Pack the DataSets state and upload it to R2. Keeps the previous copy as datasets.prev.tar.zst.
# Run from the repo root (CI) or from the folder that holds DataSets/ (first-time init).
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/r2.sh"
test -d DataSets/calibrated || { echo "DataSets/calibrated not found in $(pwd)"; exit 1; }
test -d DataSets/datapipeline/weather || { echo "weather folder not found"; exit 1; }
tmp="$(mktemp -d)"
tar --zstd -cf "$tmp/datasets.tar.zst" \
  --exclude='DataSets/calibrated/_recent_batches' \
  --exclude='*.bak' \
  DataSets/calibrated DataSets/datapipeline/weather
ls -lh "$tmp/datasets.tar.zst"
if r2 s3 ls "s3://${STATE_BUCKET}/${STATE_KEY}" >/dev/null 2>&1; then
  r2 s3api copy-object --bucket "${STATE_BUCKET}" --key state/datasets.prev.tar.zst --copy-source "${STATE_BUCKET}/${STATE_KEY}" >/dev/null
fi
r2 s3 cp "$tmp/datasets.tar.zst" "s3://${STATE_BUCKET}/${STATE_KEY}" --only-show-errors
echo "state uploaded"
