#!/usr/bin/env bash
# Run the converter in dry‑run mode. Pass the Drive folder ID or URL as the
# first argument. No files will be uploaded or deleted.
#
# Usage:
#   ./run_dry_run.sh <folderIdOrUrl>

set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 <folderIdOrUrl>" >&2
  exit 1
fi

folder="$1"

python3 src/drive_heic_to_jpg.py --folder "$folder" --dry-run