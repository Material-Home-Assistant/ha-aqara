"""Built-in single-connection RTSP Gatekeeper/Proxy for Aqara Camera G100."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
import re
import socket
import time
from urllib.parse import quote

from .const import DEFAULT_RTSP_PORT, MAX_CAMERA_CONNECTIONS

_LOGGER = logging.getLogger(__name__)
_RELAY_CHUNK_SIZE = 65536
_UPSTREAM_HANDSHAKE_TIMEOUT = 8.0
_UPSTREAM_STREAM_TIMEOUT = 10.0
_MEDIA_STALL_TIMEOUT = 12.0
_MIN_MEDIA_BYTES_PER_SEC = 1024
_STALE_UPSTREAM_SECONDS = 4.5
_CSEQ_RE = re.compile(rb"CSeq:\s*(\d+)", re.IGNORECASE)


def _configure_stream_socket(writer: asyncio.StreamWriter) -> None:
    """Enable TCP_NODELAY and SO_KEEPALIVE for low latency and dead-peer detection."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with suppress(OSError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt_name, value in (
        ("TCP_KEEPIDLE", 10),
        ("TCP_KEEPINTVL", 5),
        ("TCP_KEEPCNT", 3),
    ):
        opt = getattr(socket, opt_name, None)
        if opt is not None:
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)


@dataclass(frozen=True, slots=True)
class GatekeeperTelemetry:
    """Live telemetry snapshot from the built-in RTSP Gatekeeper."""

    running: bool
    listen_port: int
    active_connections: int
    max_connections: int
    is_transmitting: bool
    bytes_received: int
    bitrate_kbps: float
    blocked_connections: int


class AqaraG100SingleConnGatekeeper:
    """Local TCP/RTSP gatekeeper limiting camera connections to strictly 1.

    All Home Assistant video/snapshot requests connect to 127.0.0.1:<listen_port>.
    The gatekeeper guarantees that at most 1 upstream TCP socket is ever open
    to the Aqara G100 camera_ip:rtsp_port, provides zero-latency TCP_NODELAY
    forwarding, tracks live bytes/bitrate, and supports instant termination when
    Privacy Mode is activated.
    """

    def __init__(
        self,
        camera_ip: str,
        rtsp_port: int = DEFAULT_RTSP_PORT,
        rtsp_username: str = "",
        rtsp_password: str = "",
        max_connections: int = MAX_CAMERA_CONNECTIONS,
        stale_timeout: float = 8.0,
        on_state_change: Callable[[], None] | None = None,
        on_stream_stalled: Callable[[], None] | None = None,
    ) -> None:
        """Initialize the gatekeeper."""
        self.camera_ip = camera_ip.strip()
        self.rtsp_port = rtsp_port
        self.rtsp_username = rtsp_username
        self.rtsp_password = rtsp_password
        self.max_connections = max(1, max_connections)
        self.stale_timeout = stale_timeout
        self._on_state_change = on_state_change
        self._on_stream_stalled = on_stream_stalled

        self._server: asyncio.AbstractServer | None = None
        self.listen_port: int = 0
        self._lock = asyncio.Lock()
        self._privacy_mode = False
        self._connecting = False

        self._active_connections = 0
        self._blocked_connections = 0
        self._bytes_received = 0
        self._is_transmitting = False
        self._bitrate_kbps = 0.0
        self._connected_ts = 0.0
        self._last_activity_ts = 0.0
        self._last_upstream_ts = 0.0
        self._last_media_ts = 0.0
        self._rate_window_start = 0.0
        self._rate_window_bytes = 0
        self._last_telemetry_push_ts = 0.0

        self._active_upstream_writer: asyncio.StreamWriter | None = None
        self._active_downstream_writer: asyncio.StreamWriter | None = None

    @property
    def is_running(self) -> bool:
        """Return True if the local gatekeeper TCP listener is active."""
        return self._server is not None and self._server.is_serving()

    def set_on_state_change(self, callback: Callable[[], None] | None) -> None:
        """Register or replace state-change callback."""
        self._on_state_change = callback

    def set_on_stream_stalled(self, callback: Callable[[], None] | None) -> None:
        """Register callback invoked when an active upstream video feed stalls."""
        self._on_stream_stalled = callback

    def update_target(
        self,
        camera_ip: str,
        rtsp_port: int,
        rtsp_username: str,
        rtsp_password: str,
    ) -> None:
        """Update upstream camera connection target."""
        self.camera_ip = camera_ip.strip()
        self.rtsp_port = rtsp_port
        self.rtsp_username = rtsp_username
        self.rtsp_password = rtsp_password

    def local_rtsp_url(self, channel: str) -> str:
        """Build the local gatekeeper RTSP URL for Home Assistant stream/ffmpeg."""
        clean_channel = channel.lstrip("/")
        if self.rtsp_username or self.rtsp_password:
            user = quote(self.rtsp_username, safe="")
            password = quote(self.rtsp_password, safe="")
            return f"rtsp://{user}:{password}@127.0.0.1:{self.listen_port}/{clean_channel}"
        return f"rtsp://127.0.0.1:{self.listen_port}/{clean_channel}"

    def direct_rtsp_url(self, channel: str) -> str:
        """Return the direct upstream camera RTSP URL (for diagnostics only)."""
        clean_channel = channel.lstrip("/")
        if self.rtsp_username or self.rtsp_password:
            user = quote(self.rtsp_username, safe="")
            password = quote(self.rtsp_password, safe="")
            return (
                f"rtsp://{user}:{password}@{self.camera_ip}:"
                f"{self.rtsp_port}/{clean_channel}"
            )
        return f"rtsp://{self.camera_ip}:{self.rtsp_port}/{clean_channel}"

    def get_telemetry(self) -> GatekeeperTelemetry:
        """Return current connection, transmission, and bitrate telemetry."""
        now = time.monotonic()
        active_now = self._active_connections
        transmitting_now = (
            active_now > 0
            and self._is_transmitting
            and self._last_media_ts > 0.0
            and (now - self._last_media_ts) < 5.0
        )
        bitrate = self._bitrate_kbps if transmitting_now else 0.0
        return GatekeeperTelemetry(
            running=self.is_running,
            listen_port=self.listen_port,
            active_connections=active_now,
            max_connections=self.max_connections,
            is_transmitting=transmitting_now,
            bytes_received=self._bytes_received,
            bitrate_kbps=round(bitrate, 1),
            blocked_connections=self._blocked_connections,
        )

    def _notify_state_change(self) -> None:
        """Notify coordinator listener safely."""
        if self._on_state_change is not None:
            with suppress(Exception):
                self._on_state_change()

    def _notify_stream_stalled(self) -> None:
        """Notify coordinator when an upstream RTSP video feed stalls."""
        if self._on_stream_stalled is not None:
            with suppress(Exception):
                self._on_stream_stalled()

    async def async_start(self) -> int:
        """Start the local gatekeeper server on 127.0.0.1 and return its port."""
        if self._server is not None:
            return self.listen_port

        self._server = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=0,
        )
        sockets = self._server.sockets or []
        if sockets:
            self.listen_port = int(sockets[0].getsockname()[1])
        _LOGGER.debug(
            "Aqara G100 single-connection gatekeeper listening on 127.0.0.1:%s -> %s:%s",
            self.listen_port,
            self.camera_ip,
            self.rtsp_port,
        )
        return self.listen_port

    async def async_stop(self) -> None:
        """Close active upstream session and shut down local gatekeeper."""
        await self.async_force_disconnect()
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self.listen_port = 0

    async def async_set_privacy_mode(self, enabled: bool) -> None:
        """Enable or disable Privacy Mode, cutting any open connection immediately."""
        self._privacy_mode = enabled
        if enabled:
            await self.async_force_disconnect()
        else:
            self._notify_state_change()

    async def async_force_disconnect(self) -> None:
        """Forcefully close the active upstream/downstream session immediately."""
        async with self._lock:
            changed = await self._async_close_active_locked()
        if changed:
            self._notify_state_change()

    async def _async_close_active_locked(self) -> bool:
        """Close the currently tracked session (must hold self._lock)."""
        had_active = (
            self._active_connections > 0
            or self._active_upstream_writer is not None
            or self._active_downstream_writer is not None
        )
        for writer in (self._active_upstream_writer, self._active_downstream_writer):
            if writer is not None:
                writer.close()
                with suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)

        self._active_upstream_writer = None
        self._active_downstream_writer = None
        self._active_connections = 0
        self._is_transmitting = False
        self._bitrate_kbps = 0.0
        self._connected_ts = 0.0
        self._last_upstream_ts = 0.0
        self._last_media_ts = 0.0
        self._rate_window_bytes = 0
        self._last_telemetry_push_ts = 0.0
        return had_active

    async def _reject_client(
        self,
        down_reader: asyncio.StreamReader,
        down_writer: asyncio.StreamWriter,
        status_line: bytes,
    ) -> None:
        """Send an RTSP error response if client sent a request, then close."""
        self._blocked_connections += 1
        with suppress(TimeoutError, OSError):
            peek = await asyncio.wait_for(down_reader.read(512), timeout=0.25)
            if b"RTSP/" in peek:
                match = _CSEQ_RE.search(peek)
                cseq = match.group(1) if match else b"1"
                down_writer.write(
                    status_line
                    + b"\r\nCSeq: "
                    + cseq
                    + b"\r\nConnection: close\r\n\r\n"
                )
                await down_writer.drain()
        down_writer.close()
        with suppress(Exception):
            await down_writer.wait_closed()
        self._notify_state_change()

    def _is_active_session_stale_locked(self, now: float) -> bool:
        """Return True if the active upstream session is dead, silent, or stalled."""
        if (
            self._active_upstream_writer is None
            or self._active_upstream_writer.is_closing()
            or self._active_downstream_writer is None
            or self._active_downstream_writer.is_closing()
        ):
            return True
        if self._is_transmitting and self._last_media_ts > 0.0:
            return (now - self._last_media_ts) > _STALE_UPSTREAM_SECONDS
        if self._last_upstream_ts > 0.0:
            return (now - self._last_upstream_ts) > _STALE_UPSTREAM_SECONDS
        if self._connected_ts > 0.0:
            return (now - self._connected_ts) > min(self.stale_timeout, 6.0)
        return (now - self._last_activity_ts) > self.stale_timeout

    async def _handle_client(
        self,
        down_reader: asyncio.StreamReader,
        down_writer: asyncio.StreamWriter,
    ) -> None:
        """Handle an incoming local RTSP client under strict 1-connection limit."""
        _configure_stream_socket(down_writer)

        # If a previous connection is in the middle of handshaking/closing (e.g. fast
        # Wi-Fi -> 4G reconnect or player reload), wait briefly before deciding.
        for _ in range(6):
            if not self._connecting:
                break
            await asyncio.sleep(0.1)

        reject_status: bytes | None = None
        async with self._lock:
            if self._privacy_mode:
                reject_status = b"RTSP/1.0 403 Forbidden"
            elif self._connecting:
                reject_status = b"RTSP/1.0 503 Service Unavailable"
            elif self._active_connections >= self.max_connections:
                now = time.monotonic()
                if self._is_active_session_stale_locked(now):
                    _LOGGER.debug(
                        "Replacing stale/silent upstream connection to %s:%s",
                        self.camera_ip,
                        self.rtsp_port,
                    )
                    await self._async_close_active_locked()
                else:
                    _LOGGER.debug(
                        "Blocking extra concurrent connection to %s:%s (limit=%s)",
                        self.camera_ip,
                        self.rtsp_port,
                        self.max_connections,
                    )
                    reject_status = b"RTSP/1.0 503 Service Unavailable"

            if reject_status is None:
                self._connecting = True

        if reject_status is not None:
            await self._reject_client(down_reader, down_writer, reject_status)
            return

        up_reader: asyncio.StreamReader | None = None
        up_writer: asyncio.StreamWriter | None = None
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(self.camera_ip, self.rtsp_port),
                timeout=4.0,
            )
        except (OSError, TimeoutError) as err:
            _LOGGER.debug(
                "Gatekeeper upstream connect failed to %s:%s: %s",
                self.camera_ip,
                self.rtsp_port,
                err,
            )
            async with self._lock:
                self._connecting = False
            await self._reject_client(
                down_reader, down_writer, b"RTSP/1.0 502 Bad Gateway"
            )
            return

        aborted_by_privacy = False
        async with self._lock:
            self._connecting = False
            if self._privacy_mode or not self.is_running:
                aborted_by_privacy = True
            else:
                _configure_stream_socket(up_writer)
                now = time.monotonic()
                self._active_connections = 1
                self._active_upstream_writer = up_writer
                self._active_downstream_writer = down_writer
                self._connected_ts = now
                self._last_activity_ts = now
                self._last_upstream_ts = 0.0
                self._last_media_ts = 0.0
                self._rate_window_start = now
                self._rate_window_bytes = 0
                self._is_transmitting = False
                self._bitrate_kbps = 0.0

        if aborted_by_privacy:
            up_writer.close()
            with suppress(Exception):
                await up_writer.wait_closed()
            await self._reject_client(
                down_reader, down_writer, b"RTSP/1.0 403 Forbidden"
            )
            return

        self._notify_state_change()

        stalled = False
        try:
            stalled = await self._relay_bidirectional(
                down_reader, down_writer, up_reader, up_writer
            )
        finally:
            cleaned = False
            async with self._lock:
                if self._active_downstream_writer is down_writer:
                    cleaned = await self._async_close_active_locked()
            if cleaned:
                self._notify_state_change()
            if stalled:
                self._notify_stream_stalled()

    async def _relay_bidirectional(
        self,
        down_reader: asyncio.StreamReader,
        down_writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> bool:
        """Forward bytes in both directions until either side closes.

        Returns True if the session ended due to an upstream video stall/timeout.
        """
        stalled = False

        async def _pump(
            src: asyncio.StreamReader,
            dst: asyncio.StreamWriter,
            *,
            count_upstream: bool,
        ) -> None:
            nonlocal stalled
            session_bytes = 0
            while True:
                if count_upstream:
                    read_timeout = (
                        _UPSTREAM_STREAM_TIMEOUT
                        if self._is_transmitting
                        else _UPSTREAM_HANDSHAKE_TIMEOUT
                    )
                    try:
                        data = await asyncio.wait_for(
                            src.read(_RELAY_CHUNK_SIZE),
                            timeout=read_timeout,
                        )
                    except TimeoutError:
                        stalled = True
                        _LOGGER.warning(
                            "Upstream RTSP stalled for %.1fs on %s:%s; closing session",
                            read_timeout,
                            self.camera_ip,
                            self.rtsp_port,
                        )
                        break
                else:
                    data = await src.read(_RELAY_CHUNK_SIZE)
                if not data:
                    break
                dst.write(data)
                await dst.drain()

                now = time.monotonic()
                self._last_activity_ts = now
                if count_upstream:
                    self._last_upstream_ts = now
                    chunk_len = len(data)
                    session_bytes += chunk_len
                    self._bytes_received += chunk_len
                    self._rate_window_bytes += chunk_len
                    was_transmitting = self._is_transmitting
                    # Real H.264/RTP media frames are never ASCII RTSP/1.0 keepalive
                    # replies; track media freshness separately so frozen video with
                    # active keepalives is still detected and reset.
                    is_rtsp_ctrl = data.startswith(b"RTSP/")
                    is_media_chunk = not is_rtsp_ctrl and (
                        chunk_len >= 256
                        or (chunk_len >= 64 and data.lstrip().startswith(b"$"))
                    )
                    if is_media_chunk:
                        self._last_media_ts = now
                    if session_bytes >= 8192 or (is_media_chunk and session_bytes >= 2048):
                        self._is_transmitting = True
                        if self._last_media_ts == 0.0:
                            self._last_media_ts = now
                    elapsed = now - self._rate_window_start
                    rate_updated = False
                    if elapsed >= 1.0:
                        bytes_per_sec = self._rate_window_bytes / elapsed
                        self._bitrate_kbps = bytes_per_sec * 8.0 / 1000.0
                        if bytes_per_sec >= _MIN_MEDIA_BYTES_PER_SEC:
                            self._last_media_ts = now
                        self._rate_window_start = now
                        self._rate_window_bytes = 0
                        rate_updated = True
                    if (
                        self._is_transmitting
                        and self._last_media_ts > 0.0
                        and (now - self._last_media_ts) >= _MEDIA_STALL_TIMEOUT
                    ):
                        stalled = True
                        _LOGGER.warning(
                            "Upstream RTSP video frozen (no media frames for %.1fs, "
                            "bitrate=%.1f kbps) on %s:%s; resetting session",
                            now - self._last_media_ts,
                            self._bitrate_kbps,
                            self.camera_ip,
                            self.rtsp_port,
                        )
                        break
                    if self._is_transmitting and not was_transmitting:
                        self._last_telemetry_push_ts = now
                        self._notify_state_change()
                    elif (
                        rate_updated
                        and self._is_transmitting
                        and (now - self._last_telemetry_push_ts) >= 2.0
                    ):
                        self._last_telemetry_push_ts = now
                        self._notify_state_change()

        tasks = [
            asyncio.create_task(_pump(down_reader, up_writer, count_upstream=False)),
            asyncio.create_task(_pump(up_reader, down_writer, count_upstream=True)),
        ]
        try:
            _, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            raise
        except (OSError, ConnectionError):
            for task in tasks:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        return stalled
