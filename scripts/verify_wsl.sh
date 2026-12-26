#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="$HOME/.venvs/ctf-agent"

export PATH="$HOME/.local/bin:$PATH"
export NVM_DIR="$HOME/.nvm"
# shellcheck source=/dev/null
[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"

echo "=== CLI VERSIONS ==="
gemini --version
codex --version
bash "$PROJECT_DIR/scripts/run_wsl.sh" --help

echo "=== PYTHON MODULE / MODEL / MCP SMOKE TEST ==="
cd "$PROJECT_DIR"
"$VENV_DIR/bin/python" - <<'PY'
import asyncio
import httpx

from backend.agents.gemini_coordinator import _LocalMCPServer
from backend.agents.solver import Solver
from backend.agents.swarm import ChallengeSwarm
from backend.config import Settings
from backend.models import DEFAULT_MODELS, resolve_model, resolve_model_settings

s = Settings(
    deepseek_api_key="test-ds",
    minimax_api_key="test-mm",
    glm_api_key="test-glm",
)
print("DEFAULT_MODELS:", DEFAULT_MODELS)
for spec in ["deepseek/deepseek-reasoner", "minimax/MiniMax-M2.5", "glm/glm-5"]:
    m = resolve_model(spec, s)
    ms = resolve_model_settings(spec)
    print("OK model:", spec, type(m).__name__, ms)

async def test_mcp() -> None:
    srv = _LocalMCPServer(deps=None)  # type: ignore[arg-type]
    await srv.start()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for method in ["initialize", "tools/list"]:
                r = await client.post(
                    srv.url,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {}},
                )
                r.raise_for_status()
                data = r.json()
                if method == "tools/list":
                    names = [t["name"] for t in data["result"]["tools"]]
                    print("MCP tools:", len(names), names)
                else:
                    print("MCP init:", data["result"]["serverInfo"])
    finally:
        await srv.stop()

asyncio.run(test_mcp())
print("ALL_SMOKE_TESTS_PASSED")
PY
