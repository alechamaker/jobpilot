#!/usr/bin/env sh
# Re-lock Python dependencies with hashes, ignoring releases newer than COOLDOWN_DAYS.
# Requires uv (https://docs.astral.sh/uv/). Review the diff and run scripts/audit_deps.py afterwards.
set -eu
COOLDOWN_DAYS="${COOLDOWN_DAYS:-14}"
CUTOFF="$(date -u -d "-${COOLDOWN_DAYS} days" +%Y-%m-%d 2>/dev/null || date -u -v-"${COOLDOWN_DAYS}"d +%Y-%m-%d)"
cd "$(dirname "$0")/../backend"
uv pip compile requirements.in --python-version 3.12 --exclude-newer "$CUTOFF" --generate-hashes -o requirements.txt
uv pip compile requirements-dev.in --python-version 3.12 --exclude-newer "$CUTOFF" --generate-hashes -o requirements-dev.txt
echo "Locked with cutoff $CUTOFF. Now run: python ../scripts/audit_deps.py requirements.txt"
