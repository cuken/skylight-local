#!/usr/bin/env bash
# Build a virtualenv that matches CI, in whichever checkout you run it from.
#
# Two mistakes this exists to stop, both of which produced a green local run and
# a red CI run during #63:
#
#   1. **The wrong Python.** CI builds a 3.12 venv. A 3.13 interpreter accepts
#      `Path.read_text(newline=...)` and a dozen other things 3.12 does not, so
#      the suite passes here and fails there.
#
#   2. **The wrong checkout.** `pip install -e` records an absolute path, so a
#      venv shared between a repo and its worktrees resolves `skylight_local`
#      to whichever one was installed last — silently testing code you are not
#      editing. Each worktree gets its own `.venv`; they are gitignored and
#      cost a few seconds.
#
#     ./tools/dev-venv.sh          # from any checkout or worktree
#
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
    export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv >/dev/null 2>&1; then
    echo "uv is not installed. CI installs it with:" >&2
    echo "    curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
fi

# Same Python version and install as CI, deliberately. If CI's Python
# moves, this moves with it.
uv venv --python 3.12
uv pip install -e '.[dev]'

echo
echo "Built $(pwd)/.venv on $(./.venv/bin/python --version 2>&1)"
./.venv/bin/python -c "import skylight_local, pathlib; \
print('skylight_local resolves to', skylight_local.__path__[0])"
echo "Run the suite the way CI does:  ./.venv/bin/pytest -q"
