#!/usr/bin/env sh
set -eu
ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT_DIR"
git config core.hooksPath .githooks
chmod +x .githooks/post-commit
echo "Hook Git installati: ogni commit proverà a eseguire git push origin <branch>."
