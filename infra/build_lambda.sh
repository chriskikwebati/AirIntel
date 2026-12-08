#!/usr/bin/env bash
# Builds the Lambda bundle in infra/build/lambda: the backend's app/ package plus its
# dependencies, downloaded as Linux ARM64 wheels so it works from macOS without Docker.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/infra/build/lambda"
PYTHON="${PYTHON:-python3}"

rm -rf "$OUT"
mkdir -p "$OUT"

# Lambda needs no web server and no Postgres driver.
REQS="$(mktemp)"
trap 'rm -f "$REQS"' EXIT
grep -v -E '^(uvicorn|psycopg2)' "$ROOT/backend/requirements.txt" > "$REQS"

"$PYTHON" -m pip install --quiet --disable-pip-version-check \
  --target "$OUT" \
  --platform manylinux2014_aarch64 --implementation cp --python-version 3.12 --only-binary=:all: \
  -r "$REQS" -r "$ROOT/backend/requirements-lambda.txt"

cp -R "$ROOT/backend/app" "$OUT/app"
find "$OUT" -name '__pycache__' -type d -prune -exec rm -rf {} +

echo "Lambda bundle: $OUT ($(du -sh "$OUT" | cut -f1))"
