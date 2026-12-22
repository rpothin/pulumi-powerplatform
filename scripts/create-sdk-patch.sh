#!/usr/bin/env bash
set -euo pipefail

sdk_paths=(sdk/nodejs sdk/go sdk/dotnet sdk/java sdk/python)
git add -- "${sdk_paths[@]}"
if git diff --cached --quiet -- "${sdk_paths[@]}"; then
  echo "SDKs already up to date."
  echo "sdk_changed=false" >> "$2"
else
  git diff --cached --binary -- "${sdk_paths[@]}" > "$1"
  echo "sdk_changed=true" >> "$2"
fi
