#!/usr/bin/env bash
# Convert HEIC/HEIF photos to JPEG, upload them and delete the originals.
# Skips existing JPEGs. Pass the Drive folder ID or URL as the first argument.
#
# Usage:
#   ./run_convert_delete.sh <folderIdOrUrl>

set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 <folderIdOrUrl>" >&2
  exit 1
fi

folder="$1"

python3 src/drive_heic_to_jpg.py --folder "$folder" --skip-existing --delete-original