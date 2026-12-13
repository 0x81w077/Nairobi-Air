#!/usr/bin/env bash
# One-time: upload your local DataSets to R2. Run from the folder that contains DataSets/.
set -euo pipefail
bash "$(dirname "$0")/state_push.sh"
