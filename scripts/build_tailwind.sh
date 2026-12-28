#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
npx --yes tailwindcss@3.4.17 \
  -i ./academiq/dashboard/static/tailwind-input.css \
  -o ./academiq/dashboard/static/tailwind.css \
  --minify \
  --config ./tailwind.config.js
