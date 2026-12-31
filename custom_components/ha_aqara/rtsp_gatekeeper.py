"""Built-in bounded RTSP Gatekeeper/Proxy for Aqara Camera G100."""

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
_PREEMPT_MIN_AGE_SECONDS = 3.0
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


@dataclass(slots=True)
class _GatekeeperSession:
    """Track one active proxied RTSP connection through the gatekeeper."""

    session_id: int
    up_writer: asyncio.StreamWriter
    down_writer: asyncio.StreamWriter
    connected_ts: float
    last_activity_ts: float
    last_upstream_ts: float = 0.0
    last_media_ts: float = 0.0
    is_transmitting: bool = False
    bitrate_kbps: float = 0.0
    rate_window_start: float = 0.0
    rate_window_bytes: int = 0


class AqaraG100SingleConnGatekeeper:
    """Local TCP/RTSP gatekeeper bounding camera connections safely.

    All Home Assistant video/snapshot requests connect to 127.0.0.1:<listen_port>.
    Strictly bounds upstream TCP sockets to ``max_connections`` (default 1), automatically
    preempting an older session when a new viewer connects (after a 3s anti-thrash window),
    with TCP_NODELAY, frozen-video recovery, live telemetry, and instant Privacy cut.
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
        self._pending_connects = 0
        self._next_session_id = 1

        self._sessions: dict[int, _GatekeeperSession] = {}
        self._blocked_connections = 0
        self._bytes_received = 0
        self._last_telemetry_push_ts = 0.0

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

    def _is_session_transmitting(
        self, session: _GatekeeperSession, now: float
    ) -> bool:
        """Return True if this session has fresh upstream video frames."""
        return (
            session.is_transmitting
            and session.last_media_ts > 0.0
            and (now - session.last_media_ts) < 5.0
        )

    def _is_session_stale(self, session: _GatekeeperSession, now: float) -> bool:
        """Return True if a tracked session is closing, silent, or stalled."""
        if session.up_writer.is_closing() or session.down_writer.is_closing():
            return True
        if session.is_transmitting and session.last_media_ts > 0.0:
            return (now - session.last_media_ts) > _STALE_UPSTREAM_SECONDS
        if session.last_upstream_ts > 0.0:
            return (now - session.last_upstream_ts) > _STALE_UPSTREAM_SECONDS
        return (now - session.connected_ts) > min(self.stale_timeout, 6.0)

    def get_telemetry(self) -> GatekeeperTelemetry:
        """Return aggregated connection, transmission, and bitrate telemetry."""
        now = time.monotonic()
        sessions = list(self._sessions.values())
        active_now = len(sessions)
        transmitting_sessions = [
            s for s in sessions if self._is_session_transmitting(s, now)
        ]
        transmitting_now = bool(transmitting_sessions)
        bitrate = (
            sum(s.bitrate_kbps for s in transmitting_sessions)
            if transmitting_now
            else 0.0
        )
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
            "Aqara G100 RTSP gatekeeper listening on 127.0.0.1:%s -> %s:%s (max=%s)",
            self.listen_port,
            self.camera_ip,
            self.rtsp_port,
            self.max_connections,
        )
        return self.listen_port

    async def async_stop(self) -> None:
        """Close all active upstream sessions and shut down local gatekeeper."""
        await self.async_force_disconnect()
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self.listen_port = 0

    async def async_set_privacy_mode(self, enabled: bool) -> None:
        """Enable or disable Privacy Mode, cutting all open connections immediately."""
        self._privacy_mode = enabled
        if enabled:
            await self.async_force_disconnect()
        else:
            self._notify_state_change()

    async def async_force_disconnect(self) -> None:
        """Forcefully close all active upstream/downstream sessions immediately."""
        async with self._lock:
            changed = await self._async_close_all_locked()
        if changed:
            self._notify_state_change()

    async def _async_close_session_locked(self, session_id: int) -> bool:
        """Close and remove one tracked session (must hold self._lock)."""
        session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        for writer in (session.up_writer, session.down_writer):
            writer.close()
            with suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
        if not self._sessions:
            self._last_telemetry_push_ts = 0.0
        return True

    async def _async_close_all_locked(self) -> bool:
        """Close all tracked sessions (must hold self._lock)."""
        if not self._sessions:
            return False
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._last_telemetry_push_ts = 0.0
        for session in sessions:
            for writer in (session.up_writer, session.down_writer):
                writer.close()
                with suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
        return True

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

    async def _handle_client(
        self,
        down_reader: asyncio.StreamReader,
        down_writer: asyncio.StreamWriter,
    ) -> None:
        """Handle an incoming local RTSP client under bounded concurrency."""
        _configure_stream_socket(down_writer)

        # Wait briefly only if another connection is mid-handshake.
        for _ in range(5):
            if self._pending_connects == 0:
                break
            await asyncio.sleep(0.1)

        reject_status: bytes | None = None
        async with self._lock:
            if self._privacy_mode:
                reject_status = b"RTSP/1.0 403 Forbidden"
            else:
                now = time.monotonic()
                stale_ids = [
                    sid
                    for sid, sess in self._sessions.items()
                    if self._is_session_stale(sess, now)
                ]
                for sid in stale_ids:
                    _LOGGER.debug(
                        "Evicting stale/silent RTSP session #%s to %s:%s",
                        sid,
                        self.camera_ip,
                        self.rtsp_port,
                    )
                    await self._async_close_session_locked(sid)

                if (len(self._sessions) + self._pending_connects) >= self.max_connections:
                    # Preempt the oldest active session once it is past the 3s
                    # anti-thrash grace window so a new viewer/reconnect takes over
                    # cleanly while keeping strictly 1 connection to the G100.
                    oldest = min(
                        self._sessions.values(),
                        key=lambda s: s.connected_ts,
                        default=None,
                    )
                    if (
                        oldest is not None
                        and self._pending_connects == 0
                        and (now - oldest.connected_ts) >= _PREEMPT_MIN_AGE_SECONDS
                    ):
                        _LOGGER.debug(
                            "Preempting previous RTSP session #%s for incoming viewer on %s:%s",
                            oldest.session_id,
                            self.camera_ip,
                            self.rtsp_port,
                        )
                        await self._async_close_session_locked(oldest.session_id)

                if (len(self._sessions) + self._pending_connects) >= self.max_connections:
                    _LOGGER.debug(
                        "Blocking extra concurrent connection to %s:%s (active=%s, limit=%s)",
                        self.camera_ip,
                        self.rtsp_port,
                        len(self._sessions),
                        self.max_connections,
                    )
                    reject_status = b"RTSP/1.0 503 Service Unavailable"
                else:
                    self._pending_connects += 1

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
                self._pending_connects = max(0, self._pending_connects - 1)
            await self._reject_client(
                down_reader, down_writer, b"RTSP/1.0 502 Bad Gateway"
            )
            return

        aborted_by_privacy = False
        session: _GatekeeperSession | None = None
        async with self._lock:
            self._pending_connects = max(0, self._pending_connects - 1)
            if self._privacy_mode or not self.is_running:
                aborted_by_privacy = True
            else:
                _configure_stream_socket(up_writer)
                now = time.monotonic()
                sid = self._next_session_id
                self._next_session_id += 1
                session = _GatekeeperSession(
                    session_id=sid,
                    up_writer=up_writer,
                    down_writer=down_writer,
                    connected_ts=now,
                    last_activity_ts=now,
                    rate_window_start=now,
                )
                self._sessions[sid] = session

        if aborted_by_privacy or session is None:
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
                session, down_reader, down_writer, up_reader, up_writer
            )
        finally:
            cleaned = False
            async with self._lock:
                cleaned = await self._async_close_session_locked(session.session_id)
            if cleaned:
                self._notify_state_change()
            if stalled:
                self._notify_stream_stalled()

    async def _relay_bidirectional(
        self,
        session: _GatekeeperSession,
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
                        if session.is_transmitting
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
                            "Upstream RTSP stalled for %.1fs on %s:%s (session #%s); closing",
                            read_timeout,
                            self.camera_ip,
                            self.rtsp_port,
                            session.session_id,
                        )
                        break
                else:
                    data = await src.read(_RELAY_CHUNK_SIZE)
                if not data:
                    break
                dst.write(data)
                await dst.drain()

                now = time.monotonic()
                session.last_activity_ts = now
                if count_upstream:
                    session.last_upstream_ts = now
                    chunk_len = len(data)
                    session_bytes += chunk_len
                    self._bytes_received += chunk_len
                    session.rate_window_bytes += chunk_len
                    was_transmitting = session.is_transmitting
                    is_rtsp_ctrl = data.startswith(b"RTSP/")
                    is_media_chunk = not is_rtsp_ctrl and (
                        chunk_len >= 256
                        or (chunk_len >= 64 and data.lstrip().startswith(b"$"))
                    )
                    if is_media_chunk:
                        session.last_media_ts = now
                    if session_bytes >= 8192 or (
                        is_media_chunk and session_bytes >= 2048
                    ):
                        session.is_transmitting = True
                        if session.last_media_ts == 0.0:
                            session.last_media_ts = now
                    elapsed = now - session.rate_window_start
                    rate_updated = False
                    if elapsed >= 1.0:
                        bytes_per_sec = session.rate_window_bytes / elapsed
                        session.bitrate_kbps = bytes_per_sec * 8.0 / 1000.0
                        if bytes_per_sec >= _MIN_MEDIA_BYTES_PER_SEC:
                            session.last_media_ts = now
                        session.rate_window_start = now
                        session.rate_window_bytes = 0
                        rate_updated = True
                    if (
                        session.is_transmitting
                        and session.last_media_ts > 0.0
                        and (now - session.last_media_ts) >= _MEDIA_STALL_TIMEOUT
                    ):
                        stalled = True
                        _LOGGER.warning(
                            "Upstream RTSP video frozen (no media frames for %.1fs, "
                            "bitrate=%.1f kbps) on %s:%s (session #%s); resetting",
                            now - session.last_media_ts,
                            session.bitrate_kbps,
                            self.camera_ip,
                            self.rtsp_port,
                            session.session_id,
                        )
                        break
                    if session.is_transmitting and not was_transmitting:
                        self._last_telemetry_push_ts = now
                        self._notify_state_change()
                    elif (
                        rate_updated
                        and session.is_transmitting
                        and (now - self._last_telemetry_push_ts) >= 2.0
                    ):
                        self._last_telemetry_push_ts = now
                        self._notify_state_change()

        tasks = [
            asyncio.create_task(_pump(down_reader, up_writer, count_upstream=False)),
            asyncio.create_task(_pump(up_reader, down_writer, count_upstream=True)),
        ]
        try:
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in (*done, *pending):
                with suppress(asyncio.CancelledError, OSError, ConnectionError, Exception):
                    await task
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await task
            raise
        except (OSError, ConnectionError):
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await task
        return stalled
