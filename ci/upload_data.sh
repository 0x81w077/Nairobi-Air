#!/usr/bin/env bash
# Upload public/api/v1 to the public bucket under api/v1/.
set -euo pipefail
cd "$(dirname "$0")/.."
source ci/r2.sh
src="${1:-public/api/v1}"
n=0
while IFS= read -r -d '' f; do
  rel="${f#"$src"/}"
  case "$f" in
    *.geojson) ct="application/geo+json" ;;
    *.json)    ct="application/json" ;;
    *)         continue ;;
  esac
  r2 s3 cp "$f" "s3://${DATA_BUCKET}/api/v1/${rel}" \
    --content-type "$ct" --cache-control "public, max-age=300" --only-show-errors
  n=$((n+1))
done < <(find "$src" -type f -print0)
echo "uploaded $n files"
