"""Built-in 1-Upstream-to-N-Clients RTSP Multiplexer Hub for Aqara Camera G100.

Opens at most ONE physical RTSP-over-TCP connection to the Aqara G100 while
multiplexing live RTP/RTCP frames in memory to unlimited concurrent Home Assistant
consumers (HLS stream worker, Preload Stream 24/7, go2rtc WebRTC, multiple mobile
phones on 5G, and on-demand FFmpeg/Telegram snapshots), with an in-RAM H.264 GOP
keyframe cache for instant startup and RTP timestamp freeze detection.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import logging
import re
import secrets
import socket
import struct
import time
from urllib.parse import quote, urlsplit

from .const import DEFAULT_RTSP_PORT, MAX_CAMERA_CONNECTIONS

_LOGGER = logging.getLogger(__name__)

_UPSTREAM_CONNECT_TIMEOUT = 5.0
_UPSTREAM_HANDSHAKE_TIMEOUT = 8.0
_UPSTREAM_PACKET_TIMEOUT = 10.0
_VIDEO_FREEZE_TIMEOUT = 12.0
_KEEPALIVE_INTERVAL = 20.0
_IDLE_TEARDOWN_GRACE = 4.0
_SUBSCRIBER_QUEUE_MAX = 3500
_GOP_MAX_BYTES = 3_500_000
_GOP_MAX_PACKETS = 2500

_CSEQ_RE = re.compile(rb"^CSeq:\s*(\d+)", re.IGNORECASE | re.MULTILINE)
_CONTENT_LEN_RE = re.compile(
    rb"^Content-Length:\s*(\d+)", re.IGNORECASE | re.MULTILINE
)
_SESSION_HDR_RE = re.compile(
    rb"^Session:\s*([^;\r\n\s]+)(?:;[^\r\n]*?timeout=(\d+))?",
    re.IGNORECASE | re.MULTILINE,
)
_INTERLEAVED_RE = re.compile(r"interleaved=(\d+)(?:-(\d+))?", re.IGNORECASE)
_AUTH_PARAM_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')
_TRACK_ID_RE = re.compile(r"trackID=(\d+)", re.IGNORECASE)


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


def _pack_interleaved(channel: int, payload: bytes) -> bytes:
    """Pack an RFC 4571 / RFC 2326 '$' interleaved RTP/RTCP frame."""
    return struct.pack("!BBH", 0x24, channel & 0xFF, len(payload)) + payload


async def _async_read_rtsp_frame(
    reader: asyncio.StreamReader,
) -> tuple[str, int, bytes, bytes]:
    """Read one atomic '$' interleaved RTP/RTCP frame or one ASCII RTSP message.

    Returns:
      - ("rtp", channel, b"", payload)
      - ("rtsp", 0, raw_headers, body)
    Raises asyncio.IncompleteReadError / EOFError when the peer closes.
    """
    while True:
        first = await reader.readexactly(1)
        if first == b"$":
            hdr = await reader.readexactly(3)
            channel = hdr[0]
            length = (hdr[1] << 8) | hdr[2]
            payload = await reader.readexactly(length) if length else b""
            return ("rtp", channel, b"", payload)
        if first in (b"\r", b"\n"):
            continue
        rest_hdr = await reader.readuntil(b"\r\n\r\n")
        raw_hdr = first + rest_hdr
        m_len = _CONTENT_LEN_RE.search(raw_hdr)
        content_len = int(m_len.group(1)) if m_len else 0
        body = await reader.readexactly(content_len) if content_len > 0 else b""
        return ("rtsp", 0, raw_hdr, body)


def _inspect_h264_rtp(payload: bytes) -> tuple[int | None, bool, bool]:
    """Inspect a video RTP packet for 32-bit RTP timestamp, SPS/PPS, and IDR start.

    Returns (rtp_timestamp, is_param_set, is_idr_start).
    """
    plen = len(payload)
    if plen < 13:
        return (None, False, False)
    b0 = payload[0]
    if (b0 >> 6) != 2:
        return (None, False, False)
    cc = b0 & 0x0F
    has_ext = (b0 >> 4) & 0x01
    rtp_ts = struct.unpack_from("!I", payload, 4)[0]
    off = 12 + 4 * cc
    if has_ext:
        if plen < off + 4:
            return (rtp_ts, False, False)
        ext_words = struct.unpack_from("!H", payload, off + 2)[0]
        off += 4 + 4 * ext_words
    if plen <= off:
        return (rtp_ts, False, False)

    nal_hdr = payload[off]
    nal_type = nal_hdr & 0x1F
    if nal_type in (7, 8):
        return (rtp_ts, True, False)
    if nal_type == 5:
        return (rtp_ts, False, True)
    if nal_type == 24:  # STAP-A aggregated NALs
        pos = off + 1
        has_param = False
        has_idr = False
        while pos + 2 <= plen:
            n_size = (payload[pos] << 8) | payload[pos + 1]
            pos += 2
            if n_size <= 0 or pos + n_size > plen:
                break
            sub_type = payload[pos] & 0x1F
            if sub_type in (7, 8):
                has_param = True
            elif sub_type == 5:
                has_idr = True
            pos += n_size
        return (rtp_ts, has_param, has_idr)
    if nal_type == 28 and plen > off + 1:  # FU-A fragmented NAL
        fu_hdr = payload[off + 1]
        is_start = (fu_hdr & 0x80) != 0
        orig_type = fu_hdr & 0x1F
        if is_start and orig_type in (7, 8):
            return (rtp_ts, True, False)
        if is_start and orig_type == 5:
            return (rtp_ts, False, True)
    return (rtp_ts, False, False)


class _RtspAuthState:
    """Handle RTSP Basic and Digest (MD5 / SHA-256) authentication challenges."""

    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password
        self._scheme: str = ""
        self._params: dict[str, str] = {}
        self._nc: int = 0

    @property
    def has_credentials(self) -> bool:
        return bool(self.username or self.password)

    def update_from_401(self, raw_headers: bytes) -> bool:
        """Parse WWW-Authenticate header(s) from a 401 response."""
        if not self.has_credentials:
            return False
        text = raw_headers.decode("latin-1", errors="replace")
        digest_params: dict[str, str] | None = None
        basic_found = False
        for line in text.splitlines():
            if not line.lower().startswith("www-authenticate:"):
                continue
            val = line.split(":", 1)[1].strip()
            if val.lower().startswith("digest "):
                params: dict[str, str] = {}
                for m in _AUTH_PARAM_RE.finditer(val[7:]):
                    k = m.group(1).lower()
                    v = m.group(2) if m.group(2) is not None else (m.group(3) or "")
                    params[k] = v
                if "realm" in params and "nonce" in params:
                    digest_params = params
            elif val.lower().startswith("basic"):
                basic_found = True

        if digest_params is not None:
            self._scheme = "digest"
            self._params = digest_params
            self._nc = 0
            return True
        if basic_found:
            self._scheme = "basic"
            self._params = {}
            return True
        return False

    def build_header(self, method: str, uri: str) -> str | None:
        """Return an Authorization header value for (method, uri), or None."""
        if not self.has_credentials or not self._scheme:
            return None
        if self._scheme == "basic":
            raw = f"{self.username}:{self.password}".encode("utf-8")
            return f"Basic {base64.b64encode(raw).decode('ascii')}"

        realm = self._params.get("realm", "")
        nonce = self._params.get("nonce", "")
        opaque = self._params.get("opaque")
        algo = (self._params.get("algorithm") or "MD5").upper()
        qop_raw = self._params.get("qop", "")
        qop_tokens = [t.strip().lower() for t in qop_raw.split(",") if t.strip()]
        use_qop = "auth" if "auth" in qop_tokens else ""

        def _hash_hex(data: str) -> str:
            if algo.startswith("SHA-256"):
                return hashlib.sha256(data.encode("utf-8")).hexdigest()
            return hashlib.md5(data.encode("utf-8")).hexdigest()

        self._nc += 1
        nc_hex = f"{self._nc:08x}"
        cnonce = secrets.token_hex(8)

        ha1 = _hash_hex(f"{self.username}:{realm}:{self.password}")
        if algo.endswith("-SESS"):
            ha1 = _hash_hex(f"{ha1}:{nonce}:{cnonce}")
        ha2 = _hash_hex(f"{method}:{uri}")

        if use_qop:
            response = _hash_hex(
                f"{ha1}:{nonce}:{nc_hex}:{cnonce}:{use_qop}:{ha2}"
            )
        else:
            response = _hash_hex(f"{ha1}:{nonce}:{ha2}")

        parts = [
            f'username="{self.username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
        ]
        if "algorithm" in self._params:
            parts.append(f"algorithm={self._params['algorithm']}")
        if opaque is not None:
            parts.append(f'opaque="{opaque}"')
        if use_qop:
            parts.append(f"qop={use_qop}")
            parts.append(f"nc={nc_hex}")
            parts.append(f'cnonce="{cnonce}"')
        return "Digest " + ", ".join(parts)


@dataclass(slots=True)
class _SdpTrack:
    """Represent one media section parsed from upstream DESCRIBE SDP."""

    index: int
    media_type: str  # "video", "audio", etc.
    setup_url: str
    sdp_lines: list[str]


def _parse_sdp_tracks(
    sdp_text: str, base_url: str
) -> tuple[list[str], list[_SdpTrack]]:
    """Split upstream SDP into session lines (canonicalized) and media tracks."""
    session_lines: list[str] = []
    raw_sections: list[tuple[str, list[str]]] = []
    current_media: str | None = None
    current_lines: list[str] = []
    session_control_base = base_url

    for raw_line in sdp_text.splitlines():
        line = raw_line.strip("\r\n")
        if not line:
            continue
        if line.startswith("m="):
            if current_media is not None:
                raw_sections.append((current_media, current_lines))
            parts = line[2:].split()
            current_media = parts[0].lower() if parts else "unknown"
            current_lines = [line]
        elif current_media is None:
            if line.lower().startswith("a=control:"):
                ctrl = line.split(":", 1)[1].strip()
                if ctrl.lower().startswith("rtsp://"):
                    session_control_base = ctrl
                session_lines.append("a=control:*")
            else:
                session_lines.append(line)
        else:
            current_lines.append(line)

    if current_media is not None:
        raw_sections.append((current_media, current_lines))

    tracks: list[_SdpTrack] = []
    for idx, (mtype, mlines) in enumerate(raw_sections):
        ctrl_val = ""
        rewritten: list[str] = []
        has_ctrl = False
        for ml in mlines:
            if ml.lower().startswith("a=control:"):
                ctrl_val = ml.split(":", 1)[1].strip()
                if not has_ctrl:
                    rewritten.append(f"a=control:trackID={idx}")
                    has_ctrl = True
            else:
                rewritten.append(ml)
        if not has_ctrl:
            rewritten.append(f"a=control:trackID={idx}")

        if ctrl_val.lower().startswith("rtsp://"):
            setup_url = ctrl_val
        elif not ctrl_val or ctrl_val == "*":
            setup_url = session_control_base
        elif ctrl_val.startswith("?"):
            setup_url = f"{session_control_base.rstrip('/')}{ctrl_val}"
        else:
            setup_url = f"{session_control_base.rstrip('/')}/{ctrl_val.lstrip('/')}"

        tracks.append(
            _SdpTrack(
                index=idx,
                media_type=mtype,
                setup_url=setup_url,
                sdp_lines=rewritten,
            )
        )

    return session_lines, tracks


@dataclass(frozen=True, slots=True)
class GatekeeperTelemetry:
    """Live telemetry snapshot from the built-in RTSP Multiplexer Hub."""

    running: bool
    listen_port: int
    active_connections: int
    max_connections: int
    is_transmitting: bool
    bytes_received: int
    bitrate_kbps: float
    blocked_connections: int
    subscribers: int = 0


@dataclass(slots=True)
class _DownstreamSubscriber:
    """One local HA RTSP consumer (HLS stream, go2rtc, ffmpeg snapshot, etc.)."""

    sub_id: int
    session_token: str
    writer: asyncio.StreamWriter
    channel_map: dict[int, int] = field(default_factory=dict)
    playing: bool = False
    closed: bool = False
    queue: asyncio.Queue[bytes | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAX)
    )


class _UpstreamMultiplexSession:
    """Manage the SINGLE upstream RTSP connection to the G100 for one channel."""

    def __init__(
        self,
        hub: AqaraG100SingleConnGatekeeper,
        channel: str,
    ) -> None:
        self._hub = hub
        self.channel = channel
        self.upstream_url = (
            f"rtsp://{hub.camera_ip}:{hub.rtsp_port}/{channel.lstrip('/')}"
        )
        self._auth = _RtspAuthState(hub.rtsp_username, hub.rtsp_password)
        self._cseq = 0
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._rtsp_session_id: str = ""
        self._keepalive_sec: float = _KEEPALIVE_INTERVAL
        self._play_base_url: str = self.upstream_url

        self._ready_event = asyncio.Event()
        self._start_error: tuple[bytes, str] | None = None
        self._sdp_bytes: bytes = b""
        self._active_tracks: list[_SdpTrack] = []
        self._up_to_canon_ch: dict[int, int] = {}
        self._video_canon_ch: int = 0

        # GOP keyframe ring buffer (contiguous from latest SPS/PPS/IDR keyframe)
        self._early_rtp: list[tuple[int, bytes]] = []
        self._gop_packets: list[tuple[int, bytes]] = []
        self._gop_bytes: int = 0
        self._gop_has_idr: bool = False
        self._gop_overflowed: bool = False

        self.subscribers: dict[int, _DownstreamSubscriber] = {}
        self._idle_since: float = 0.0
        self.connected: bool = False
        self.is_transmitting: bool = False
        self.bitrate_kbps: float = 0.0
        self.last_media_ts: float = 0.0
        self._last_rtp_clock: int | None = None
        self._last_rtp_clock_advance_ts: float = 0.0
        self._rate_window_start: float = 0.0
        self._rate_window_bytes: int = 0
        self._session_bytes: int = 0
        self._closing: bool = False
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Launch the upstream RTSP producer task."""
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def touch_activity(self) -> None:
        """Refresh idle timer during incoming DESCRIBE/SETUP handshakes."""
        if not self.subscribers:
            self._idle_since = time.monotonic()

    async def wait_ready(self, timeout: float = 10.0) -> tuple[bool, bytes, bytes]:
        """Wait until upstream DESCRIBE/SETUP/PLAY finishes and SDP is ready."""
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
        except TimeoutError:
            return (False, b"RTSP/1.0 504 Gateway Timeout", b"")
        if self._start_error is not None:
            return (False, self._start_error[0], b"")
        return (True, b"RTSP/1.0 200 OK", self._sdp_bytes)

    def attach_playing_subscriber(self, sub: _DownstreamSubscriber) -> None:
        """Atomically burst cached GOP keyframe packets and subscribe to live RTP."""
        if self._closing:
            return
        self._idle_since = 0.0
        for canon_ch, payload in self._gop_packets:
            out_ch = sub.channel_map.get(canon_ch)
            if out_ch is None:
                continue
            framed = _pack_interleaved(out_ch, payload)
            try:
                sub.queue.put_nowait(framed)
            except asyncio.QueueFull:
                break
        sub.playing = True
        self.subscribers[sub.sub_id] = sub

    def detach_subscriber(self, sub_id: int) -> None:
        """Remove a downstream subscriber; start idle grace timer if last one."""
        sub = self.subscribers.pop(sub_id, None)
        if sub is not None and not sub.closed:
            sub.closed = True
            with suppress(asyncio.QueueFull):
                sub.queue.put_nowait(None)
        if not self.subscribers and self._idle_since == 0.0:
            self._idle_since = time.monotonic()

    async def async_close(self, *, send_teardown: bool = True) -> None:
        """Stop the upstream producer and disconnect all attached subscribers."""
        self._closing = True
        for sub in list(self.subscribers.values()):
            sub.closed = True
            with suppress(asyncio.QueueFull):
                sub.queue.put_nowait(None)
        self.subscribers.clear()

        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._task
        await self._cleanup_socket(send_teardown=send_teardown)

    async def _send_rtsp_request(
        self,
        method: str,
        uri: str,
        extra_headers: list[str] | None = None,
    ) -> None:
        """Format and send one RTSP request over the upstream TCP socket."""
        assert self._writer is not None
        self._cseq += 1
        lines = [
            f"{method} {uri} RTSP/1.0",
            f"CSeq: {self._cseq}",
            "User-Agent: HAAqaraHub/1.1",
        ]
        auth_hdr = self._auth.build_header(method, uri)
        if auth_hdr:
            lines.append(f"Authorization: {auth_hdr}")
        if self._rtsp_session_id and method != "DESCRIBE":
            lines.append(f"Session: {self._rtsp_session_id}")
        if extra_headers:
            lines.extend(extra_headers)
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        self._writer.write(payload)
        await self._writer.drain()

    async def _request_response(
        self,
        method: str,
        uri: str,
        extra_headers: list[str] | None = None,
        *,
        allow_auth_retry: bool = True,
    ) -> tuple[int, bytes, bytes]:
        """Send an RTSP handshake command and wait for its RTSP/1.0 response."""
        assert self._reader is not None
        await self._send_rtsp_request(method, uri, extra_headers)

        while True:
            kind, rtp_ch, raw_hdr, body = await asyncio.wait_for(
                _async_read_rtsp_frame(self._reader),
                timeout=_UPSTREAM_HANDSHAKE_TIMEOUT,
            )
            if kind == "rtp":
                # Preserve early interleaved SPS/PPS/IDR packets arriving during PLAY
                self._early_rtp.append((rtp_ch, body))
                continue
            first_line = raw_hdr.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            parts = first_line.split()
            status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 500
            if status == 401 and allow_auth_retry and self._auth.update_from_401(raw_hdr):
                return await self._request_response(
                    method, uri, extra_headers, allow_auth_retry=False
                )
            return (status, raw_hdr, body)

    async def _cleanup_socket(self, *, send_teardown: bool) -> None:
        """Send best-effort TEARDOWN and close the physical upstream socket."""
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            if send_teardown and self._rtsp_session_id and not writer.is_closing():
                with suppress(Exception):
                    await asyncio.wait_for(
                        self._send_teardown_raw(writer), timeout=0.3
                    )
            writer.close()
            with suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
        was_connected = self.connected or self.is_transmitting
        self.connected = False
        self.is_transmitting = False
        self.bitrate_kbps = 0.0
        if was_connected:
            self._hub._notify_state_change()

    async def _send_teardown_raw(self, writer: asyncio.StreamWriter) -> None:
        """Write final RTSP TEARDOWN directly to writer before closing."""
        self._cseq += 1
        uri = self._play_base_url
        lines = [
            f"TEARDOWN {uri} RTSP/1.0",
            f"CSeq: {self._cseq}",
            f"Session: {self._rtsp_session_id}",
        ]
        auth_hdr = self._auth.build_header("TEARDOWN", uri)
        if auth_hdr:
            lines.append(f"Authorization: {auth_hdr}")
        lines.append("Connection: close")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

    def _cache_gop_packet(self, canon_ch: int, payload: bytes, now: float) -> None:
        """Maintain an in-RAM GOP ring buffer starting from the latest H.264 keyframe."""
        if canon_ch == self._video_canon_ch:
            rtp_ts, is_param, is_idr = _inspect_h264_rtp(payload)
            if rtp_ts is not None:
                if self._last_rtp_clock is None or rtp_ts != self._last_rtp_clock:
                    self._last_rtp_clock = rtp_ts
                    self._last_rtp_clock_advance_ts = now
            if is_param:
                if self._gop_has_idr or self._gop_overflowed:
                    self._gop_packets.clear()
                    self._gop_bytes = 0
                    self._gop_has_idr = False
                    self._gop_overflowed = False
            elif is_idr:
                if self._gop_has_idr or self._gop_overflowed:
                    self._gop_packets.clear()
                    self._gop_bytes = 0
                    self._gop_overflowed = False
                self._gop_has_idr = True

        # Only cache RTP media channels (even channels 0, 2...), not RTCP (odd 1, 3)
        if not self._gop_overflowed and (canon_ch & 1) == 0:
            if self._gop_packets or canon_ch == self._video_canon_ch:
                if (
                    self._gop_bytes + len(payload) <= _GOP_MAX_BYTES
                    and len(self._gop_packets) < _GOP_MAX_PACKETS
                ):
                    self._gop_packets.append((canon_ch, payload))
                    self._gop_bytes += len(payload)
                else:
                    # Drop oversized GOP cache rather than serving a sequence gap
                    self._gop_packets.clear()
                    self._gop_bytes = 0
                    self._gop_overflowed = True

    async def _run(self) -> None:
        """Connect once to the G100, handshake RTSP, and fan out RTP packets."""
        stalled = False
        try:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self._hub.camera_ip, self._hub.rtsp_port),
                    timeout=_UPSTREAM_CONNECT_TIMEOUT,
                )
            except (OSError, TimeoutError) as err:
                _LOGGER.debug(
                    "RTSP Hub connect failed to %s:%s: %s",
                    self._hub.camera_ip,
                    self._hub.rtsp_port,
                    err,
                )
                self._start_error = (b"RTSP/1.0 502 Bad Gateway", str(err))
                self._ready_event.set()
                return

            if self._hub._privacy_mode or self._closing:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()
                self._start_error = (b"RTSP/1.0 403 Forbidden", "Privacy active")
                self._ready_event.set()
                return

            _configure_stream_socket(writer)
            self._reader = reader
            self._writer = writer
            self.connected = True
            self._hub._notify_state_change()

            # 1. OPTIONS
            await self._request_response("OPTIONS", self.upstream_url)

            # 2. DESCRIBE
            status, desc_hdr, desc_body = await self._request_response(
                "DESCRIBE",
                self.upstream_url,
                ["Accept: application/sdp"],
            )
            if status == 401:
                self._start_error = (b"RTSP/1.0 401 Unauthorized", "RTSP auth failed")
                self._ready_event.set()
                return
            if status != 200 or not desc_body:
                stalled = True
                self._start_error = (
                    f"RTSP/1.0 {status} Upstream Error".encode("ascii"),
                    f"DESCRIBE status={status}",
                )
                self._ready_event.set()
                return

            # Determine Content-Base for relative track control URLs
            base_url = self.upstream_url
            for hdr_line in desc_hdr.decode("latin-1", errors="replace").splitlines():
                low = hdr_line.lower()
                if low.startswith("content-base:") or low.startswith("content-location:"):
                    candidate = hdr_line.split(":", 1)[1].strip()
                    if candidate.lower().startswith("rtsp://"):
                        base_url = candidate
                        break
            self._play_base_url = base_url

            sdp_text = desc_body.decode("utf-8", errors="replace")
            session_lines, parsed_tracks = _parse_sdp_tracks(sdp_text, base_url)
            if not parsed_tracks:
                stalled = True
                self._start_error = (b"RTSP/1.0 502 Bad Gateway", "Empty SDP tracks")
                self._ready_event.set()
                return

            # 3. SETUP each media track over interleaved TCP
            setup_tracks: list[_SdpTrack] = []
            for track in parsed_tracks:
                canon_idx = len(setup_tracks)
                req_rtp = 2 * canon_idx
                req_rtcp = req_rtp + 1
                st_code, setup_hdr, _ = await self._request_response(
                    "SETUP",
                    track.setup_url,
                    [f"Transport: RTP/AVP/TCP;unicast;interleaved={req_rtp}-{req_rtcp}"],
                )
                if st_code != 200:
                    if track.media_type == "video":
                        stalled = True
                        self._start_error = (
                            b"RTSP/1.0 502 Bad Gateway",
                            f"Video SETUP failed ({st_code})",
                        )
                        self._ready_event.set()
                        return
                    continue

                m_sess = _SESSION_HDR_RE.search(setup_hdr)
                if m_sess and not self._rtsp_session_id:
                    self._rtsp_session_id = m_sess.group(1).decode("ascii", errors="ignore")
                    if m_sess.group(2):
                        t_sec = int(m_sess.group(2))
                        self._keepalive_sec = max(10.0, min(25.0, t_sec / 2.5))

                # Honor camera's returned interleaved channel IDs if remapped
                up_rtp, up_rtcp = req_rtp, req_rtcp
                for hline in setup_hdr.decode("latin-1", errors="replace").splitlines():
                    if hline.lower().startswith("transport:"):
                        m_il = _INTERLEAVED_RE.search(hline)
                        if m_il:
                            up_rtp = int(m_il.group(1))
                            up_rtcp = int(m_il.group(2)) if m_il.group(2) else up_rtp + 1
                        break

                self._up_to_canon_ch[up_rtp] = req_rtp
                self._up_to_canon_ch[up_rtcp] = req_rtcp
                if track.media_type == "video":
                    self._video_canon_ch = req_rtp

                # Re-index downstream trackID cleanly to match setup_tracks position
                clean_lines = [
                    f"a=control:trackID={canon_idx}"
                    if ln.lower().startswith("a=control:")
                    else ln
                    for ln in track.sdp_lines
                ]
                setup_tracks.append(
                    _SdpTrack(
                        index=canon_idx,
                        media_type=track.media_type,
                        setup_url=track.setup_url,
                        sdp_lines=clean_lines,
                    )
                )

            if not setup_tracks:
                stalled = True
                self._start_error = (b"RTSP/1.0 502 Bad Gateway", "No tracks set up")
                self._ready_event.set()
                return

            self._active_tracks = setup_tracks
            out_sdp_lines = list(session_lines)
            for tr in setup_tracks:
                out_sdp_lines.extend(tr.sdp_lines)
            self._sdp_bytes = ("\r\n".join(out_sdp_lines) + "\r\n").encode("utf-8")

            # 4. PLAY
            play_code, _, _ = await self._request_response(
                "PLAY",
                self._play_base_url,
                ["Range: npt=0.000-"],
            )
            if play_code != 200:
                stalled = True
                self._start_error = (
                    b"RTSP/1.0 502 Bad Gateway",
                    f"PLAY failed ({play_code})",
                )
                self._ready_event.set()
                return

            now = time.monotonic()
            self._rate_window_start = now
            self._last_rtp_clock_advance_ts = now
            self.last_media_ts = now
            self._idle_since = now
            for early_ch, early_payload in self._early_rtp:
                canon_early = self._up_to_canon_ch.get(early_ch, early_ch)
                self._cache_gop_packet(canon_early, early_payload, now)
            self._early_rtp.clear()
            self._ready_event.set()

            # 5. Main single-connection RTP fan-out & watchdog loop
            last_keepalive_ts = now
            while not self._closing and not self._hub._privacy_mode:
                now = time.monotonic()
                if not self.subscribers:
                    if self._idle_since == 0.0:
                        self._idle_since = now
                    elif (now - self._idle_since) >= _IDLE_TEARDOWN_GRACE:
                        self._closing = True
                        _LOGGER.debug(
                            "RTSP Hub channel '%s' idle for %.1fs; closing upstream",
                            self.channel,
                            _IDLE_TEARDOWN_GRACE,
                        )
                        break
                else:
                    self._idle_since = 0.0

                if (now - last_keepalive_ts) >= self._keepalive_sec:
                    last_keepalive_ts = now
                    with suppress(OSError, ConnectionError):
                        await self._send_rtsp_request(
                            "GET_PARAMETER", self._play_base_url
                        )

                try:
                    kind, up_ch, _, payload = await asyncio.wait_for(
                        _async_read_rtsp_frame(reader),
                        timeout=_UPSTREAM_PACKET_TIMEOUT,
                    )
                except TimeoutError:
                    stalled = True
                    _LOGGER.warning(
                        "Aqara G100 RTSP upstream timed out after %.1fs on %s (%s); resetting",
                        _UPSTREAM_PACKET_TIMEOUT,
                        self._hub.camera_ip,
                        self.channel,
                    )
                    break

                now = time.monotonic()
                if kind != "rtp":
                    continue

                canon_ch = self._up_to_canon_ch.get(up_ch, up_ch)
                plen = len(payload)
                self._session_bytes += plen
                self._hub._bytes_received += plen
                self._rate_window_bytes += plen

                if (canon_ch & 1) == 0 and plen >= 16:
                    self.last_media_ts = now

                was_transmitting = self.is_transmitting
                if self._session_bytes >= 4096:
                    self.is_transmitting = True
                if self._session_bytes >= 32768:
                    self._hub.consecutive_stalls = 0

                self._cache_gop_packet(canon_ch, payload, now)

                # Broadcast packet to all active local subscribers
                if self.subscribers:
                    packed_by_out_ch: dict[int, bytes] = {}
                    dead_subs: list[int] = []
                    for sub_id, sub in list(self.subscribers.items()):
                        if sub.closed or not sub.playing:
                            continue
                        out_ch = sub.channel_map.get(canon_ch)
                        if out_ch is None:
                            continue
                        framed = packed_by_out_ch.get(out_ch)
                        if framed is None:
                            framed = _pack_interleaved(out_ch, payload)
                            packed_by_out_ch[out_ch] = framed
                        try:
                            sub.queue.put_nowait(framed)
                        except asyncio.QueueFull:
                            _LOGGER.debug(
                                "Dropping stalled local RTSP subscriber #%s (queue full)",
                                sub_id,
                            )
                            dead_subs.append(sub_id)
                    for sid in dead_subs:
                        self.detach_subscriber(sid)

                elapsed = now - self._rate_window_start
                rate_updated = False
                if elapsed >= 1.0:
                    self.bitrate_kbps = (
                        self._rate_window_bytes * 8.0 / 1000.0
                    ) / elapsed
                    self._rate_window_start = now
                    self._rate_window_bytes = 0
                    rate_updated = True

                # Detect frozen encoder (no video RTP or stuck 90kHz RTP timestamp)
                rtp_clock_stuck = (
                    self._last_rtp_clock is not None
                    and (now - self._last_rtp_clock_advance_ts) >= _VIDEO_FREEZE_TIMEOUT
                )
                media_stuck = (now - self.last_media_ts) >= _VIDEO_FREEZE_TIMEOUT
                if self.is_transmitting and (media_stuck or rtp_clock_stuck):
                    stalled = True
                    _LOGGER.warning(
                        "Aqara G100 RTSP video frozen (media_idle=%.1fs, rtp_clock_idle=%.1fs) "
                        "on %s (%s); resetting upstream & subscribers",
                        now - self.last_media_ts,
                        now - self._last_rtp_clock_advance_ts,
                        self._hub.camera_ip,
                        self.channel,
                    )
                    break

                if self.is_transmitting and not was_transmitting:
                    self._hub._last_telemetry_push_ts = now
                    self._hub._notify_state_change()
                elif (
                    rate_updated
                    and self.is_transmitting
                    and (now - self._hub._last_telemetry_push_ts) >= 2.0
                ):
                    self._hub._last_telemetry_push_ts = now
                    self._hub._notify_state_change()

        except asyncio.CancelledError:
            raise
        except (asyncio.IncompleteReadError, EOFError, OSError, ConnectionError) as err:
            if not self._ready_event.is_set():
                stalled = True
                self._start_error = (b"RTSP/1.0 502 Bad Gateway", str(err))
                self._ready_event.set()
            elif self.subscribers and not self._closing:
                # Unexpected upstream EOF while viewers were still watching
                stalled = True
                _LOGGER.warning(
                    "Aqara G100 RTSP upstream closed unexpectedly on %s (%s): %s",
                    self._hub.camera_ip,
                    self.channel,
                    err,
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Unexpected RTSP Hub error on %s: %s", self.channel, err)
            if not self._ready_event.is_set():
                stalled = True
                self._start_error = (b"RTSP/1.0 500 Internal Server Error", str(err))
                self._ready_event.set()
        finally:
            self._closing = True
            if not self._ready_event.is_set():
                self._start_error = (b"RTSP/1.0 503 Service Unavailable", "Aborted")
                self._ready_event.set()
            for sub in list(self.subscribers.values()):
                sub.closed = True
                with suppress(asyncio.QueueFull):
                    sub.queue.put_nowait(None)
            self.subscribers.clear()
            await self._cleanup_socket(send_teardown=not stalled)
            self._hub._on_upstream_ended(self, stalled=stalled)


class AqaraG100SingleConnGatekeeper:
    """Single-Upstream-to-Unlimited-Clients RTSP Multiplexer Hub for Aqara G100."""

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
        """Initialize the RTSP Multiplexer Hub."""
        self.camera_ip = camera_ip.strip()
        self.rtsp_port = rtsp_port
        self.rtsp_username = rtsp_username
        self.rtsp_password = rtsp_password
        self.max_connections = 1
        self.stale_timeout = stale_timeout
        self._on_state_change = on_state_change
        self._on_stream_stalled = on_stream_stalled

        self._server: asyncio.AbstractServer | None = None
        self.listen_port: int = 0
        self._lock = asyncio.Lock()
        self._privacy_mode = False

        self._upstream: _UpstreamMultiplexSession | None = None
        self._next_sub_id = 1
        self._blocked_connections = 0
        self._bytes_received = 0
        self._last_telemetry_push_ts = 0.0
        self.consecutive_stalls = 0

    @property
    def is_running(self) -> bool:
        """Return True if the local RTSP Hub TCP listener is active."""
        return self._server is not None and self._server.is_serving()

    def set_on_state_change(self, callback: Callable[[], None] | None) -> None:
        """Register or replace state-change callback."""
        self._on_state_change = callback

    def set_on_stream_stalled(self, callback: Callable[[], None] | None) -> None:
        """Register callback invoked when an upstream video feed stalls."""
        self._on_stream_stalled = callback

    def reset_stall_counter(self) -> None:
        """Reset consecutive upstream RTSP stall counter after recovery."""
        self.consecutive_stalls = 0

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
        """Build the local RTSP Hub URL for Home Assistant stream/go2rtc/ffmpeg."""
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
        """Return live telemetry (always <= 1 physical camera connection)."""
        now = time.monotonic()
        up = self._upstream
        active_now = 1 if (up is not None and up.connected) else 0
        subs_now = len(up.subscribers) if up is not None else 0
        transmitting_now = bool(
            up is not None
            and up.connected
            and up.is_transmitting
            and up.last_media_ts > 0.0
            and (now - up.last_media_ts) < 5.0
        )
        bitrate = up.bitrate_kbps if (up is not None and transmitting_now) else 0.0
        return GatekeeperTelemetry(
            running=self.is_running,
            listen_port=self.listen_port,
            active_connections=active_now,
            max_connections=1,
            is_transmitting=transmitting_now,
            bytes_received=self._bytes_received,
            bitrate_kbps=round(bitrate, 1),
            blocked_connections=self._blocked_connections,
            subscribers=subs_now,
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

    def _on_upstream_ended(
        self, session: _UpstreamMultiplexSession, *, stalled: bool
    ) -> None:
        """Clean up reference when the single upstream task exits."""
        if self._upstream is session:
            self._upstream = None
        if stalled:
            self.consecutive_stalls += 1
            self._notify_stream_stalled()
        self._notify_state_change()

    async def async_start(self) -> int:
        """Start the local RTSP Multiplexer Hub on 127.0.0.1 and return its port."""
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
            "Aqara G100 1-to-N RTSP Multiplexer Hub listening on 127.0.0.1:%s -> %s:%s",
            self.listen_port,
            self.camera_ip,
            self.rtsp_port,
        )
        return self.listen_port

    async def async_stop(self) -> None:
        """Close upstream session and shut down local RTSP Hub."""
        await self.async_force_disconnect()
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self.listen_port = 0

    async def async_set_privacy_mode(self, enabled: bool) -> None:
        """Enable or disable Privacy Mode, cutting all streams immediately."""
        self._privacy_mode = enabled
        if enabled:
            await self.async_force_disconnect()
        else:
            self._notify_state_change()

    async def async_force_disconnect(self) -> None:
        """Forcefully close the upstream camera connection and all local clients."""
        up: _UpstreamMultiplexSession | None = None
        async with self._lock:
            up = self._upstream
            self._upstream = None
        if up is not None:
            await up.async_close(send_teardown=True)
            self._notify_state_change()

    async def _get_or_start_upstream(
        self, channel: str
    ) -> _UpstreamMultiplexSession | None:
        """Return the active upstream session for channel, starting it if needed."""
        clean_ch = channel.strip("/") or "ch1"
        old_up: _UpstreamMultiplexSession | None = None
        async with self._lock:
            if self._privacy_mode or not self.is_running:
                return None
            cur = self._upstream
            if cur is not None and not cur._closing:
                if cur.channel == clean_ch:
                    return cur
                # Switching channel: tear down previous channel first to keep 1 conn
                old_up = cur
                self._upstream = None
            new_up = _UpstreamMultiplexSession(self, clean_ch)
            self._upstream = new_up
            new_up.start()

        if old_up is not None:
            await old_up.async_close(send_teardown=True)
        return new_up

    @staticmethod
    def _extract_channel_from_uri(uri: str, fallback: str) -> str:
        """Extract channel name ('ch1', 'ch2', 'ch3') from an RTSP request URI."""
        if uri == "*":
            return fallback
        try:
            path = urlsplit(uri).path.strip("/")
        except ValueError:
            return fallback
        if not path:
            return fallback
        first_seg = path.split("/", 1)[0]
        if first_seg.lower().startswith("trackid="):
            return fallback
        return first_seg

    @staticmethod
    async def _send_downstream_reply(
        writer: asyncio.StreamWriter,
        status_line: bytes,
        cseq: bytes,
        extra_headers: list[bytes] | None = None,
        body: bytes = b"",
    ) -> None:
        """Write an RTSP response to a local downstream subscriber."""
        lines = [status_line, b"CSeq: " + cseq, b"Server: HAAqaraHub/1.1"]
        if extra_headers:
            lines.extend(extra_headers)
        if body:
            lines.append(f"Content-Length: {len(body)}".encode("ascii"))
        writer.write(b"\r\n".join(lines) + b"\r\n\r\n" + body)
        await writer.drain()

    async def _handle_client(
        self,
        down_reader: asyncio.StreamReader,
        down_writer: asyncio.StreamWriter,
    ) -> None:
        """Serve a local RTSP consumer from the shared single-upstream Hub."""
        _configure_stream_socket(down_writer)

        sub_id = self._next_sub_id
        self._next_sub_id += 1
        sub = _DownstreamSubscriber(
            sub_id=sub_id,
            session_token=secrets.token_hex(8),
            writer=down_writer,
        )
        channel = "ch1"
        upstream: _UpstreamMultiplexSession | None = None
        writer_task: asyncio.Task[None] | None = None

        async def _subscriber_writer_loop() -> None:
            """Drain queued RTP frames to this local client."""
            try:
                while True:
                    pkt = await sub.queue.get()
                    if pkt is None:
                        break
                    chunks = [pkt]
                    # Coalesce immediately available packets into a single write syscall
                    while not sub.queue.empty() and len(chunks) < 32:
                        nxt = sub.queue.get_nowait()
                        if nxt is None:
                            down_writer.write(b"".join(chunks))
                            await down_writer.drain()
                            return
                        chunks.append(nxt)
                    down_writer.write(b"".join(chunks))
                    await down_writer.drain()
            except (asyncio.CancelledError, OSError, ConnectionError):
                pass
            finally:
                sub.closed = True
                with suppress(Exception):
                    down_writer.close()

        try:
            while not sub.closed:
                kind, _, raw_hdr, _ = await _async_read_rtsp_frame(down_reader)
                if kind == "rtp":
                    # Ignore client RTCP Receiver Reports sent over TCP interleaved
                    continue

                req_line = raw_hdr.split(b"\r\n", 1)[0].decode(
                    "latin-1", errors="replace"
                )
                parts = req_line.split()
                if len(parts) < 2:
                    break
                method = parts[0].upper()
                uri = parts[1]
                m_cseq = _CSEQ_RE.search(raw_hdr)
                cseq = m_cseq.group(1) if m_cseq else b"1"

                if self._privacy_mode:
                    await self._send_downstream_reply(
                        down_writer, b"RTSP/1.0 403 Forbidden", cseq
                    )
                    break

                channel = self._extract_channel_from_uri(uri, channel)

                if method == "OPTIONS":
                    await self._send_downstream_reply(
                        down_writer,
                        b"RTSP/1.0 200 OK",
                        cseq,
                        [
                            b"Public: OPTIONS, DESCRIBE, SETUP, TEARDOWN, PLAY, PAUSE, GET_PARAMETER"
                        ],
                    )

                elif method == "DESCRIBE":
                    upstream = await self._get_or_start_upstream(channel)
                    if upstream is None:
                        await self._send_downstream_reply(
                            down_writer, b"RTSP/1.0 403 Forbidden", cseq
                        )
                        break
                    upstream.touch_activity()
                    ok, status_line, sdp_bytes = await upstream.wait_ready()
                    if not ok:
                        await self._send_downstream_reply(
                            down_writer, status_line, cseq
                        )
                        break
                    content_base = (
                        f"Content-Base: rtsp://127.0.0.1:{self.listen_port}/{channel}/"
                    ).encode("ascii")
                    await self._send_downstream_reply(
                        down_writer,
                        b"RTSP/1.0 200 OK",
                        cseq,
                        [content_base, b"Content-Type: application/sdp"],
                        body=sdp_bytes,
                    )

                elif method == "SETUP":
                    if upstream is None:
                        upstream = await self._get_or_start_upstream(channel)
                        if upstream is None:
                            await self._send_downstream_reply(
                                down_writer, b"RTSP/1.0 403 Forbidden", cseq
                            )
                            break
                        ok, status_line, _ = await upstream.wait_ready()
                        if not ok:
                            await self._send_downstream_reply(
                                down_writer, status_line, cseq
                            )
                            break
                    upstream.touch_activity()

                    hdr_text = raw_hdr.decode("latin-1", errors="replace")
                    transport_val = ""
                    for hline in hdr_text.splitlines():
                        if hline.lower().startswith("transport:"):
                            transport_val = hline.split(":", 1)[1].strip()
                            break

                    if "tcp" not in transport_val.lower() and "interleaved" not in transport_val.lower():
                        # Instruct FFmpeg/PyAV/VLC to switch immediately to TCP interleaved
                        await self._send_downstream_reply(
                            down_writer, b"RTSP/1.0 461 Unsupported Transport", cseq
                        )
                        continue

                    m_track = _TRACK_ID_RE.search(uri)
                    track_idx = int(m_track.group(1)) if m_track else 0
                    canon_rtp = 2 * track_idx
                    canon_rtcp = canon_rtp + 1

                    m_il = _INTERLEAVED_RE.search(transport_val)
                    if m_il:
                        out_rtp = int(m_il.group(1))
                        out_rtcp = (
                            int(m_il.group(2)) if m_il.group(2) else out_rtp + 1
                        )
                    else:
                        out_rtp, out_rtcp = canon_rtp, canon_rtcp

                    sub.channel_map[canon_rtp] = out_rtp
                    sub.channel_map[canon_rtcp] = out_rtcp

                    await self._send_downstream_reply(
                        down_writer,
                        b"RTSP/1.0 200 OK",
                        cseq,
                        [
                            f"Transport: RTP/AVP/TCP;unicast;interleaved={out_rtp}-{out_rtcp}".encode(
                                "ascii"
                            ),
                            f"Session: {sub.session_token};timeout=60".encode("ascii"),
                        ],
                    )

                elif method == "PLAY":
                    if upstream is None or upstream._closing:
                        await self._send_downstream_reply(
                            down_writer, b"RTSP/1.0 455 Method Not Valid", cseq
                        )
                        break
                    if not sub.channel_map:
                        sub.channel_map[0] = 0
                        sub.channel_map[1] = 1
                    await self._send_downstream_reply(
                        down_writer,
                        b"RTSP/1.0 200 OK",
                        cseq,
                        [
                            f"Session: {sub.session_token};timeout=60".encode("ascii"),
                            b"Range: npt=0.000-",
                        ],
                    )
                    upstream.attach_playing_subscriber(sub)
                    if writer_task is None:
                        writer_task = asyncio.create_task(_subscriber_writer_loop())
                    self._notify_state_change()

                elif method == "PAUSE":
                    sub.playing = False
                    await self._send_downstream_reply(
                        down_writer,
                        b"RTSP/1.0 200 OK",
                        cseq,
                        [f"Session: {sub.session_token}".encode("ascii")],
                    )

                elif method in ("GET_PARAMETER", "SET_PARAMETER"):
                    await self._send_downstream_reply(
                        down_writer,
                        b"RTSP/1.0 200 OK",
                        cseq,
                        [f"Session: {sub.session_token}".encode("ascii")],
                    )

                elif method == "TEARDOWN":
                    with suppress(OSError, ConnectionError):
                        await self._send_downstream_reply(
                            down_writer,
                            b"RTSP/1.0 200 OK",
                            cseq,
                            [f"Session: {sub.session_token}".encode("ascii")],
                        )
                    break

                else:
                    await self._send_downstream_reply(
                        down_writer, b"RTSP/1.0 501 Not Implemented", cseq
                    )
        except (asyncio.IncompleteReadError, EOFError, OSError, ConnectionError):
            pass
        finally:
            sub.closed = True
            if upstream is not None:
                upstream.detach_subscriber(sub.sub_id)
                self._notify_state_change()
            if writer_task is not None:
                writer_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await writer_task
            down_writer.close()
            with suppress(Exception):
                await asyncio.wait_for(down_writer.wait_closed(), timeout=0.5)
