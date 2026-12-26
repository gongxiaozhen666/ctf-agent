#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="$HOME/.venvs/ctf-agent"

echo "=== [1/4] Install uv ==="
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
uv --version

echo "=== [2/4] Install Linux Node.js 22 via nvm ==="
if [ ! -d "$HOME/.nvm" ]; then
  curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
fi
export NVM_DIR="$HOME/.nvm"
# shellcheck source=/dev/null
[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"
nvm install 22
nvm use 22
nvm alias default 22
node --version
npm --version

echo "=== [3/4] Install official Gemini CLI & Codex CLI ==="
npm install -g @google/gemini-cli @openai/codex
which gemini && gemini --version
which codex && codex --version

echo "=== [4/4] Sync Python 3.14 virtualenv in WSL2 ext4 ($VENV_DIR) ==="
mkdir -p "$(dirname "$VENV_DIR")"
cd "$PROJECT_DIR"
export UV_PROJECT_ENVIRONMENT="$VENV_DIR"
uv sync
"$VENV_DIR/bin/python" --version
"$VENV_DIR/bin/ctf-solve" --help

echo "=== SETUP COMPLETE ==="
