"""Gemini CLI coordinator — drives official `gemini` CLI (OAuth subscription) via local MCP."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from backend.agents.coordinator_core import (
    do_broadcast,
    do_bump_agent,
    do_check_swarm_status,
    do_fetch_challenges,
    do_get_solve_status,
    do_kill_swarm,
    do_read_solver_trace,
    do_spawn_swarm,
    do_submit_flag,
)
from backend.agents.coordinator_loop import build_deps, run_event_loop
from backend.config import Settings
from backend.deps import CoordinatorDeps

logger = logging.getLogger(__name__)

COORDINATOR_PROMPT = """\
You are a CTF competition coordinator running for the ENTIRE duration of a live competition.
Your job is to maximize the number of challenges solved.

Strategy:
- Spawn swarms for unsolved challenges, prioritizing by solve count (easy first)
- Use read_solver_trace to monitor what each solver is doing and where it's stuck
- When agents are stuck, read their traces, then craft targeted bumps with specific technical guidance
- Use broadcast to share cross-solver insights (e.g. flag format discovery, shared vulnerabilities)

CRITICAL RULES:
- NEVER kill a swarm. Solvers will keep trying indefinitely with different approaches.
  Even when stuck, they often unstick themselves after several bumps. Your job is to
  HELP them, not give up on them. The only time a swarm should die is when the flag
  is confirmed correct.
- When a solver seems stuck, bump it with very specific technical guidance based on
  its trace. Tell it exactly what to try next — specific tools, techniques, approaches.
- ONLY use the MCP tools provided by the `ctf_coordinator` server. Do NOT run shell commands
  or edit files yourself.

You will receive event messages. Respond with MCP tool calls to manage the competition.
"""

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "fetch_challenges",
        "description": "List all challenges with category, points, solve count, and status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_solve_status",
        "description": "Check which challenges are solved and which swarms are running.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "spawn_swarm",
        "description": "Launch all solver models on a challenge.",
        "inputSchema": {
            "type": "object",
            "properties": {"challenge_name": {"type": "string"}},
            "required": ["challenge_name"],
        },
    },
    {
        "name": "check_swarm_status",
        "description": "Get per-agent progress for a swarm.",
        "inputSchema": {
            "type": "object",
            "properties": {"challenge_name": {"type": "string"}},
            "required": ["challenge_name"],
        },
    },
    {
        "name": "submit_flag",
        "description": "Submit a flag to CTFd.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "challenge_name": {"type": "string"},
                "flag": {"type": "string"},
            },
            "required": ["challenge_name", "flag"],
        },
    },
    {
        "name": "kill_swarm",
        "description": "Cancel all agents for a challenge.",
        "inputSchema": {
            "type": "object",
            "properties": {"challenge_name": {"type": "string"}},
            "required": ["challenge_name"],
        },
    },
    {
        "name": "bump_agent",
        "description": "Send targeted insights to a stuck agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "challenge_name": {"type": "string"},
                "model_spec": {"type": "string"},
                "insights": {"type": "string"},
            },
            "required": ["challenge_name", "model_spec", "insights"],
        },
    },
    {
        "name": "broadcast",
        "description": "Broadcast a strategic hint to ALL solvers on a challenge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "challenge_name": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["challenge_name", "message"],
        },
    },
    {
        "name": "read_solver_trace",
        "description": "Read recent trace events from a specific solver.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "challenge_name": {"type": "string"},
                "model_spec": {"type": "string"},
                "last_n": {"type": "integer", "default": 20},
            },
            "required": ["challenge_name", "model_spec"],
        },
    },
]


class _LocalMCPServer:
    """Minimal Streamable-HTTP MCP server bound to 127.0.0.1 for Gemini CLI."""

    def __init__(self, deps: CoordinatorDeps) -> None:
        self.deps = deps
        self._server: asyncio.Server | None = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info("Gemini coordinator MCP server listening on %s", self.url)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=15)
            if not request_line:
                return
            parts = request_line.decode("utf-8", errors="replace").strip().split()
            method = parts[0] if parts else "GET"

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=15)
                if line in (b"\r\n", b"\n", b""):
                    break
                if b":" in line:
                    k, v = line.decode("utf-8", errors="replace").split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = int(headers.get("content-length", "0"))
            body = b""
            if content_length > 0:
                body = await asyncio.wait_for(reader.readexactly(content_length), timeout=30)

            if method != "POST":
                await self._write_http(writer, 405, {"error": "Method Not Allowed"})
                return

            payload = json.loads(body.decode("utf-8"))
            response = await self._handle_rpc(payload)
            if response is None:
                await self._write_http(writer, 202, None)
            else:
                await self._write_http(writer, 200, response)
        except Exception as e:
            logger.debug("MCP HTTP error: %s", e)
            try:
                await self._write_http(
                    writer,
                    500,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(e)}},
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _write_http(
        self, writer: asyncio.StreamWriter, status: int, body: dict[str, Any] | None
    ) -> None:
        reason = {200: "OK", 202: "Accepted", 405: "Method Not Allowed", 500: "Internal Server Error"}.get(
            status, "OK"
        )
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        headers = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json",
            f"Content-Length: {len(raw)}",
            "Connection: close",
            "",
            "",
        ]
        writer.write("\r\n".join(headers).encode("utf-8") + raw)
        await writer.drain()

    async def _handle_rpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method", "")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and expect no JSON-RPC body
        if msg_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ctf-coordinator-mcp", "version": "1.0.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            args = params.get("arguments") or {}
            logger.debug("Gemini coordinator tool call: %s(%s)", tool_name, args)
            try:
                text = await self._dispatch_tool(tool_name, args)
                is_error = False
            except Exception as e:
                text = f"Error: {e}"
                is_error = True
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": str(text)}],
                    "isError": is_error,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    async def _dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        deps = self.deps
        if name == "fetch_challenges":
            return await do_fetch_challenges(deps)
        if name == "get_solve_status":
            return await do_get_solve_status(deps)
        if name == "spawn_swarm":
            return await do_spawn_swarm(deps, args["challenge_name"])
        if name == "check_swarm_status":
            return await do_check_swarm_status(deps, args["challenge_name"])
        if name == "submit_flag":
            return await do_submit_flag(deps, args["challenge_name"], args["flag"])
        if name == "kill_swarm":
            return await do_kill_swarm(deps, args["challenge_name"])
        if name == "bump_agent":
            return await do_bump_agent(
                deps, args["challenge_name"], args["model_spec"], args["insights"]
            )
        if name == "broadcast":
            return await do_broadcast(deps, args["challenge_name"], args["message"])
        if name == "read_solver_trace":
            return await do_read_solver_trace(
                deps, args["challenge_name"], args["model_spec"], args.get("last_n", 20)
            )
        return f"Unknown tool: {name}"


class GeminiCoordinator:
    """Coordinator backed by official `gemini` CLI (OAuth subscription quota)."""

    def __init__(self, deps: CoordinatorDeps, model: str | None = None) -> None:
        self.deps = deps
        self.model = model
        self._mcp = _LocalMCPServer(deps)
        self._workdir: Path | None = None
        self._session_id: str | None = None

    async def start(self) -> None:
        if not shutil.which("gemini"):
            raise RuntimeError(
                "Official `gemini` CLI not found in PATH. "
                "Install it via `npm install -g @google/gemini-cli` and run `gemini` once to login with Google."
            )
        await self._mcp.start()
        self._workdir = Path(tempfile.mkdtemp(prefix="ctf-gemini-coord-"))
        gemini_dir = self._workdir / ".gemini"
        gemini_dir.mkdir(parents=True, exist_ok=True)
        settings_payload = {
            "mcpServers": {
                "ctf_coordinator": {
                    "httpUrl": self._mcp.url,
                    "trust": True,
                }
            }
        }
        (gemini_dir / "settings.json").write_text(
            json.dumps(settings_payload, indent=2), encoding="utf-8"
        )
        # Put coordinator system instructions in GEMINI.md so every turn sees them
        (self._workdir / "GEMINI.md").write_text(COORDINATOR_PROMPT, encoding="utf-8")
        logger.info(
            "Gemini CLI coordinator started (model=%s, mcp=%s)",
            self.model or "default-subscription",
            self._mcp.url,
        )

    async def turn(self, message: str) -> None:
        if not self._workdir:
            await self.start()
        assert self._workdir is not None

        cmd = [
            "gemini",
            "--yolo",
            "--output-format",
            "json",
            "--allowed-mcp-server-names",
            "ctf_coordinator",
        ]
        if self.model:
            cmd.extend(["-m", self.model])
        if self._session_id:
            cmd.extend(["--resume", self._session_id])
        cmd.extend(["-p", message])

        # Strip GEMINI_API_KEY so Gemini CLI uses the user's OAuth subscription login
        env = os.environ.copy()
        env.pop("GEMINI_API_KEY", None)
        env.pop("GOOGLE_API_KEY", None)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self._workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=180)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("Gemini coordinator turn timed out")
            return

        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            logger.warning(
                "Gemini coordinator exited with code %s: %s",
                proc.returncode,
                (stderr or stdout)[:500],
            )
            return

        # Parse JSON output to capture session_id for multi-turn continuity
        try:
            data = json.loads(stdout)
            sid = data.get("session_id") or data.get("sessionId")
            if sid:
                self._session_id = str(sid)
            response_text = str(data.get("response", ""))
            if response_text:
                logger.debug("Gemini coordinator response: %s", response_text[:300])
        except json.JSONDecodeError:
            logger.debug("Gemini coordinator raw output: %s", stdout[:300])

    async def stop(self) -> None:
        await self._mcp.stop()
        if self._workdir and self._workdir.exists():
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None


async def run_gemini_coordinator(
    settings: Settings,
    model_specs: list[str] | None = None,
    challenges_root: str = "challenges",
    no_submit: bool = False,
    coordinator_model: str | None = None,
    msg_port: int = 0,
) -> dict[str, Any]:
    """Run the Gemini CLI coordinator (OAuth subscription) with the shared event loop."""
    ctfd, cost_tracker, deps = build_deps(
        settings, model_specs, challenges_root, no_submit,
    )
    deps.msg_port = msg_port

    coordinator = GeminiCoordinator(deps, model=coordinator_model)
    await coordinator.start()

    async def turn_fn(msg: str) -> None:
        logger.debug("Coordinator query: %s", msg[:200])
        await coordinator.turn(msg)
        logger.info("Gemini coordinator turn done")

    try:
        return await run_event_loop(deps, ctfd, cost_tracker, turn_fn)
    finally:
        await coordinator.stop()
