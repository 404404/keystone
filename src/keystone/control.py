"""AI Key device state, HTTPS management server, and outbound UCP4 control WebSocket."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import ssl
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .config import Config, generate_unicast_mac, normalize_mac
from .tls import PinnedTCPConnector
from .ucp4 import (
    MAX_RECORD_BYTES,
    UCP4Error,
    decode_message,
    make_request,
    make_response,
    now_ms,
)

LOG = logging.getLogger(__name__)

_QUEUE_FIELDS = (
    "UI_AUDIO_RAM",
    "UI_AUTO_FACE_ENHANCE",
    "UI_AUTO_RAM",
    "UI_AUTO_STT",
    "UI_MANUAL_FACE_ENHANCE",
    "UI_TASK_NUM",
)


class CommandError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DeviceStateStore:
    """Atomic JSON persistence for MAC identity, adoption status, and rotated credentials."""

    def __init__(self, state_dir: Path, configured_mac: str = "") -> None:
        self.path = state_dir / "device-state.json"
        self.state: dict[str, Any] = {}
        if self.path.is_file():
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        if configured_mac:
            self.state["mac"] = normalize_mac(configured_mac)
        elif not self.state.get("mac"):
            self.state["mac"] = generate_unicast_mac()
        self.save()

    @property
    def mac(self) -> str:
        return str(self.state["mac"]).upper()

    @property
    def adopted(self) -> bool:
        return bool(self.state.get("adopted", False))

    @property
    def timezone(self) -> str:
        return str(self.state.get("timezone") or "UTC")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self.state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)


class ControlService:
    """Handles Protect adoption (/api/info, /api/adopt) and the WSS :7442 control socket."""

    def __init__(
        self,
        config: Config,
        store: DeviceStateStore,
        *,
        client_ssl_context: ssl.SSLContext,
        expected_fingerprint: str,
        job_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        queue_status: Callable[[], dict[str, int]],
        on_adopted: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.client_ssl_context = client_ssl_context
        self.expected_fingerprint = expected_fingerprint
        self.job_handler = job_handler
        self.queue_status = queue_status
        self.on_adopted = on_adopted

        self._started_at = time.monotonic()
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._time_sync_id: str | None = None
        self._time_sync_t0: int | None = None
        self._pending_token: str | None = None

        self.connected = False
        self.last_error: str | None = None
        self.connections = 0
        self.command_counts: dict[str, int] = {}

    @property
    def control_url(self) -> str:
        host = self.config.controller.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"wss://{host}:{self.config.controller.control_port}/"

    def _password_matches(self, username: str | None, password: str | None) -> bool:
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        cred = self.store.state.get("credential")
        if isinstance(cred, dict) and cred.get("salt") and cred.get("hash"):
            if not hmac.compare_digest(username, str(cred.get("username", ""))):
                return False
            derived = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                bytes.fromhex(cred["salt"]),
                200_000,
            )
            return hmac.compare_digest(derived.hex(), str(cred["hash"]))
        # Initial pre-rotation / factory credentials (no rotated credential persisted yet)
        if hmac.compare_digest(username, self.config.device.username) and hmac.compare_digest(
            password, self.config.device.password
        ):
            return True
        if (
            self.config.device.username in {"ui", "ubnt"}
            and self.config.device.password in {"ui", "ubnt"}
            and username in {"ui", "ubnt"}
            and password in {"ui", "ubnt"}
        ):
            return True
        return False

    def _set_password(self, username: str, new_password: str) -> None:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", new_password.encode("utf-8"), salt, 200_000)
        self.store.state["credential"] = {
            "username": username,
            "salt": salt.hex(),
            "hash": digest.hex(),
        }
        self.store.save()

    def get_info(self) -> dict[str, Any]:
        vision_on = self.config.vision.provider.lower() != "disabled" and bool(self.config.vision.model)
        emb_on = self.config.embeddings.enabled
        clip_on = emb_on and self.config.embeddings.backend.lower() == "clip"
        flags: dict[str, Any] = {
            "supportAiSummary": {"enabled": vision_on, "version": "v1"},
            "supportRecognizeAnything": {"enabled": emb_on or vision_on, "version": "v1"},
            "supportImageSearch": {"enabled": clip_on, "version": "v1"},
            "supportRetroactiveProcessing": {
                "enabled": clip_on and self.config.embeddings.retroactive_processing,
                "version": "v1",
            },
            "supportFaceEnhancement": {"enabled": False, "version": "v1"},
            "supportFaceRecognition": {"enabled": False, "version": "v1"},
            "supportLicensePlateRecognition": {"enabled": False, "version": "v1"},
            "supportTts": {"enabled": False, "version": "v1"},
            "supportPersonReId": {"enabled": False, "version": "v1"},
            "supportDeepMode": False,
            "supportVlm": False,
            "aiMode": "basic",
        }
        return {
            "type": self.config.device.model,
            "sysid": self.config.device.sysid,
            "version": self.config.device.firmware_version,
            "mac": self.store.mac,
            "adopted": self.store.adopted,
            "uptime": int(time.monotonic() - self._started_at),
            "poeType": "unknown",
            "storageSize": 0,
            "featureFlags": flags,
        }

    def create_mgmt_app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_get("/api/info", self._http_info)
        app.router.add_post("/api/info", self._http_info)
        app.router.add_post("/api/adopt", self._http_adopt)
        app.router.add_post("/api/readopt", self._http_adopt)
        return app

    async def _http_info(self, request: web.Request) -> web.Response:
        if request.method == "POST":
            try:
                body = await request.json()
            except ValueError:
                return web.json_response({"error": "Invalid JSON"}, status=422)
            if not isinstance(body, dict):
                return web.json_response({"error": "JSON object required"}, status=422)
            async with self._lock:
                if not self._password_matches(body.get("username"), body.get("password")):
                    return web.json_response({"error": "Invalid credentials"}, status=401)
        return web.json_response(self.get_info())

    async def _http_adopt(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON"}, status=422)
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=422)

        async with self._lock:
            if not self._password_matches(body.get("username"), body.get("password")):
                LOG.warning("Rejected /api/adopt from %s: invalid credentials", request.remote)
                return web.json_response({"error": "Invalid credentials"}, status=401)

            is_readopt = request.path.rstrip("/").endswith("/readopt")
            if self.store.adopted and not is_readopt:
                return web.json_response({"error": "Already adopted"}, status=409)

            token = body.get("token")
            hosts = body.get("hosts")
            if body.get("protocol") != "wss" or not isinstance(token, str) or not token:
                return web.json_response({"error": "Invalid adoption payload"}, status=400)
            if not isinstance(hosts, list) or not hosts:
                return web.json_response({"error": "Adoption hosts list required"}, status=400)

            allowed_hosts = {self.config.controller.host.lower()}
            if request.remote:
                allowed_hosts.add(request.remote.lower())

            matched = False
            for entry in hosts:
                if not isinstance(entry, str):
                    continue
                parsed = urlsplit("wss://" + entry)
                if (
                    parsed.hostname
                    and parsed.hostname.lower() in allowed_hosts
                    and (parsed.port or 7442) == self.config.controller.control_port
                ):
                    matched = True
                    break
            if not matched:
                LOG.warning("Rejected /api/adopt: controller host mismatch (%r)", hosts)
                return web.json_response({"error": "Controller host mismatch"}, status=400)

            if is_readopt:
                self.store.state["adopted"] = False
            self.store.state["management"] = {
                "hosts": [f"{self.config.controller.host}:{self.config.controller.control_port}"],
                "protocol": "wss",
                "mode": 0,
                "token": token,
            }
            self.store.save()
            self._wake.set()
            ws = self._ws
            if ws is not None and not ws.closed:
                await ws.close()
            LOG.info("Accepted Protect adoption request from %s; connecting control socket", request.remote)
            return web.json_response({"status": "ok"})

    def _ws_headers(self) -> dict[str, str]:
        headers = {
            "x-ident": self.store.mac,
            "x-type": self.config.device.model,
            "x-sysid": self.config.device.sysid,
            "x-ip": self.config.device.advertise_ip,
            "x-version": self.config.device.firmware_version,
            "x-mode": "0",
            "x-adopted": "true" if self.store.adopted else "false",
        }
        token = (self.store.state.get("management") or {}).get("token")
        if token and not self.store.adopted:
            headers["x-token"] = str(token)
        return headers

    async def start(self) -> None:
        if self._task is not None:
            return
        connector = PinnedTCPConnector(
            ssl_context=self.client_ssl_context,
            expected_fingerprint=self.expected_fingerprint,
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15),
        )
        self._task = asyncio.create_task(self._run_loop(), name="keystone-control")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self.connected = False

    async def _run_loop(self) -> None:
        backoff = 1.0
        while True:
            self._wake.clear()
            try:
                await self._connect_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.warning("Control WSS disconnected (%s); retrying in %.0fs", self.last_error, backoff)
                backoff = min(30.0, backoff * 2)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=backoff)

    async def _connect_once(self) -> None:
        assert self._session is not None
        async with self._lock:
            headers = self._ws_headers()
            self._pending_token = headers.get("x-token")

        profile = self.config.controller.control_profile
        handlers: set[asyncio.Task[None]] = set()
        async with self._session.ws_connect(
            self.control_url,
            protocols=("ucp4",),
            headers=headers,
            heartbeat=20,
            max_msg_size=MAX_RECORD_BYTES + 64,
            autoclose=True,
            autoping=True,
        ) as ws:
            accepted_ds = (
                profile == "device-service"
                and ws.protocol is None
                and (bool(headers.get("x-token")) or headers.get("x-adopted") == "true")
            )
            if ws.protocol != "ucp4" and not accepted_ds:
                raise UCP4Error(f"Unexpected WebSocket subprotocol: {ws.protocol!r}")

            self._ws = ws
            self.connected = True
            self.last_error = None
            self.connections += 1
            LOG.info(
                "Connected control WSS to %s (adopted=%s, subprotocol=%s)",
                self.control_url,
                self.store.adopted,
                ws.protocol or "device-service",
            )

            self._time_sync_t0 = now_ms()
            self._time_sync_id, wire = make_request("timeSync", {"t0": self._time_sync_t0})
            await ws.send_bytes(wire)

            try:
                async for frame in ws:
                    if frame.type == aiohttp.WSMsgType.BINARY:
                        task = asyncio.create_task(self._handle_frame(ws, frame.data))
                        handlers.add(task)
                        task.add_done_callback(handlers.discard)
                    elif frame.type == aiohttp.WSMsgType.TEXT:
                        await ws.close(code=1003, message=b"Binary UCP4 required")
                        break
                    elif frame.type == aiohttp.WSMsgType.ERROR:
                        raise ConnectionError(f"Control WSS error (close_code={ws.close_code})")
            finally:
                for task in handlers:
                    task.cancel()
                if handlers:
                    await asyncio.gather(*handlers, return_exceptions=True)
                self._ws = None
                self.connected = False

    async def _handle_frame(self, ws: aiohttp.ClientWebSocketResponse, data: bytes) -> None:
        try:
            msg = decode_message(data)
        except UCP4Error as exc:
            LOG.warning("Invalid UCP4 frame: %s", exc)
            await ws.close(code=1002, message=b"Invalid UCP4 frame")
            return

        msg_type = msg.header.get("type")
        if msg_type == "response":
            await self._handle_response(msg.header, msg.body)
            return
        if msg_type != "request":
            LOG.debug("Ignoring UCP4 message type=%r", msg_type)
            return

        req_id = str(msg.header.get("id") or "")
        action = str(msg.header.get("action") or "")
        self.command_counts[action] = self.command_counts.get(action, 0) + 1
        LOG.debug("Control command: %s (id=%s)", action, req_id)

        try:
            result = await self._dispatch_command(action, msg.body)
            reply = make_response(req_id, result, error=None, error_code=0)
        except CommandError as exc:
            LOG.warning("Command %s rejected (%d): %s", action, exc.code, exc.message)
            reply = make_response(req_id, {}, error=exc.message, error_code=exc.code)
        except Exception as exc:
            LOG.exception("Command %s failed: %s", action, exc)
            reply = make_response(req_id, {}, error=str(exc), error_code=5)

        if not ws.closed:
            await ws.send_bytes(reply)

    async def _handle_response(self, header: dict[str, Any], body: dict[str, Any]) -> None:
        if header.get("id") != self._time_sync_id:
            return
        if header.get("errorCode", 0) != 0:
            LOG.warning("timeSync returned errorCode=%r", header.get("errorCode"))
            return
        newly_adopted = False
        async with self._lock:
            if not self.store.adopted and self._pending_token:
                self.store.state["adopted"] = True
                mgmt = self.store.state.get("management")
                if isinstance(mgmt, dict):
                    mgmt.pop("token", None)
                self.store.save()
                self._pending_token = None
                newly_adopted = True
                LOG.info("Adoption confirmed by Protect timeSync response!")
        if newly_adopted and self.on_adopted is not None:
            await self.on_adopted()

    async def _dispatch_command(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        if action == "getInfo":
            return self.get_info()

        if action == "getTaskQueueInfo":
            counts = self.queue_status()
            active_total = int(counts.get("queued", 0)) + int(counts.get("active", 0))
            out = dict.fromkeys(_QUEUE_FIELDS, 0)
            out["UI_AUTO_RAM"] = active_total
            out["UI_TASK_NUM"] = active_total
            return out

        if action == "setConsoleInfo":
            controller_info = body.get("controller")
            if isinstance(controller_info, dict):
                async with self._lock:
                    self.store.state["console_info"] = controller_info
                    self.store.save()
                LOG.info(
                    "Console linked: %s (Protect %s)",
                    controller_info.get("consoleName", "?"),
                    controller_info.get("protectVersion", "?"),
                )
            return body

        if action == "setInfo":
            hostname = body.get("hostname")
            if isinstance(hostname, str) and hostname:
                async with self._lock:
                    self.store.state["name"] = hostname
                    self.store.save()
            return body

        if action == "updateTimezone":
            tz = body.get("timezone")
            if isinstance(tz, str) and tz:
                async with self._lock:
                    self.store.state["timezone"] = tz
                    self.store.save()
            return body

        if action == "diskInfo":
            return {"storageSize": "128"}

        if action == "systemMetrics":
            return self._collect_system_metrics()

        if action in {"firmwareState", "sshService"}:
            return {}

        if action in {"updateLcmSettings", "changeAiInferAgentSettings", "networkStatus"}:
            async with self._lock:
                self.store.state[action] = body
                self.store.save()
            return body

        if action == "changeUserPassword":
            username = body.get("username")
            old_pw = body.get("passwordOld")
            new_pw = body.get("passwordNew")
            if not all(isinstance(v, str) and v for v in (username, old_pw, new_pw)):
                raise CommandError(22, "Missing username/password fields")
            async with self._lock:
                if not self._password_matches(username, old_pw):
                    raise CommandError(13, "Invalid current credentials")
                if self.config.device.sync_postgres_password:
                    await self._sync_postgres_password(new_pw)
                self._set_password(username, new_pw)
            LOG.info("Rotated management password for user %s", username)
            return body

        if action == "recognizeKeyFrames":
            return await self.job_handler({"command": "recognizeKeyFrames", "payload": body})

        if action == "RequestAI":
            return await self.job_handler({"command": "RequestAI", "payload": body})

        LOG.info("Unhandled Protect control action=%s (returning code 95)", action)
        raise CommandError(95, f"Unsupported command: {action}")

    def _collect_system_metrics(self) -> dict[str, Any]:
        """Return lightweight Linux host/container metrics for Protect's systemMetrics poll."""
        mem_pct = 0.0
        try:
            meminfo: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    meminfo[parts[0][:-1]] = int(parts[1])
            total = meminfo.get("MemTotal", 0)
            avail = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            if total > 0:
                mem_pct = round(100.0 * (total - avail) / total, 1)
        except OSError:
            pass

        cpu_pct = 0.0
        try:
            load1 = os.getloadavg()[0]
            cpus = os.cpu_count() or 1
            cpu_pct = round(min(100.0, (load1 / cpus) * 100.0), 1)
        except OSError:
            pass

        return {
            "systemMetrics": [
                {"name": "CPU", "value": cpu_pct},
                {"name": "Memory", "value": mem_pct},
                {"name": "GPU", "value": 0.0},
                {"name": "PsqlUsage", "value": 0.0},
            ]
        }

    async def _sync_postgres_password(self, new_password: str) -> None:
        """Sync rotated Protect device password to PostgreSQL unifi-protect role."""
        escaped = new_password.replace("'", "''")
        sql = f"ALTER ROLE \"unifi-protect\" WITH PASSWORD '{escaped}';\n"
        admin_url = self.config.device.postgres_admin_url.strip()
        if admin_url:
            cmd = ["psql", admin_url, "-v", "ON_ERROR_STOP=1", "-q"]
        else:
            cmd = ["su", "-s", "/bin/sh", "postgres", "-c", "psql -v ON_ERROR_STOP=1 -q"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(sql.encode("utf-8")), timeout=10)
        except Exception as exc:
            LOG.error("PostgreSQL password sync failed (%s)", type(exc).__name__)
            raise CommandError(1, f"PostgreSQL password sync failed ({type(exc).__name__})") from exc
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()[:160]
            LOG.error("PostgreSQL password sync exited %d: %s", proc.returncode, err)
            raise CommandError(1, f"PostgreSQL password sync exited {proc.returncode}")
        LOG.info("Synced rotated password to PostgreSQL role unifi-protect")
