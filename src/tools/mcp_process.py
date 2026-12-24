"""Runs my-tools/server.py as a child process and restarts it when it stops answering."""
import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

import httpx

from src.utils.environment import basic_environment

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SERVICE_NAME = "my-tools-mcp"
_STARTUP_CHECKS = 20
# Its tools need no key of the assistant
_PASSED_ON = ("PYTHONUNBUFFERED", "PYTHONUTF8", "PYTHONIOENCODING", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE")
_CHECK_INTERVAL_SECONDS = 15.0


class McpServerProcess:
    def __init__(self, base_url: str, storage_path: str):
        self._status_url = f"{base_url}/status"
        self._storage_path = os.path.abspath(storage_path)
        self._process: Optional[subprocess.Popen] = None
        self._watcher: Optional[asyncio.Task] = None

    async def start(self) -> bool:
        """Start the server and keep watching it. Returns whether it is ready now."""
        ready = await self._ensure_running()
        if not ready:
            logger.warning("[MCP] Not available. Continuing without MCP tools and retrying in the background.")
        self._watcher = asyncio.create_task(self._watch())
        return ready

    async def stop(self) -> None:
        if self._watcher:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        await self._terminate()

    async def _watch(self) -> None:
        failures = 0
        while True:
            await asyncio.sleep(_CHECK_INTERVAL_SECONDS)
            if await self._is_ready():
                failures = 0
                continue
            failures += 1
            if failures < 2:  # a single missed check may just be a busy server
                continue
            logger.warning("[MCP] Not answering, restarting")
            try:
                if await self._ensure_running():
                    failures = 0
            except Exception:
                logger.exception("[MCP] Restart failed, will retry")

    async def _ensure_running(self) -> bool:
        if await self._is_ready():
            logger.info("[MCP] Server is ready")
            return True
        await self._terminate()
        environment = {
            **basic_environment(*_PASSED_ON),
            "PYTHONPATH": str(_PROJECT_ROOT),
            "STORAGE_PATH": self._storage_path,
            "SESSION_STORAGE_PATH": self._storage_path,
        }
        self._process = subprocess.Popen(
            [sys.executable, str(_PROJECT_ROOT / "my-tools" / "server.py"), "--sse"], env=environment, cwd=_PROJECT_ROOT
        )
        for _ in range(_STARTUP_CHECKS):
            await asyncio.sleep(0.5)
            if await self._is_ready():
                logger.info("[MCP] Server started")
                return True
            if self._process.poll() is not None:
                logger.warning("[MCP] Server exited with code %s", self._process.returncode)
                return False
        logger.warning("[MCP] Server did not become ready in time")
        return False

    async def _is_ready(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                status = (await client.get(self._status_url)).json()
            return status.get("service") == _SERVICE_NAME and status.get("status") == "ok"
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def _terminate(self) -> None:
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, 5)
        except subprocess.TimeoutExpired:
            process.kill()
