#!/usr/bin/env bash
# Download the saved DataSets state from R2 and unpack it in the repo root.
set -euo pipefail
cd "$(dirname "$0")/.."
source ci/r2.sh
tmp="$(mktemp -d)"
r2 s3 cp "s3://${STATE_BUCKET}/${STATE_KEY}" "$tmp/datasets.tar.zst" --only-show-errors
tar --zstd -xf "$tmp/datasets.tar.zst"
echo "state restored:"
du -sh DataSets/calibrated DataSets/datapipeline/weather 2>/dev/null || true
