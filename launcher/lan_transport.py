"""Lumine 2 LAN discovery and the persistent binary inference connection."""

import asyncio
import base64
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface
import json
import os
from pathlib import Path
import queue
import socket
import struct
import subprocess
import sys
import threading
import time
from uuid import uuid4


PROTOCOL = "lumine2-lan/1"
DISCOVERY_PORT = 47620
DEVICE_ID_ENV = "LUMINE_LAN_DEVICE_ID"
DEVICE_NAME_ENV = "LUMINE_LAN_DEVICE_NAME"
CONNECT_TIMEOUT = 0.8
JPEG_PREFIX = "data:image/jpeg;base64,"
HEADER = struct.Struct("!II")
MAX_METADATA = 1024 * 1024
MAX_DATA = 16 * 1024 * 1024
ROUTES = {("get", "/health"), ("post", "/reset"), ("post", "/v1/chat/completions")}


def peer_port_for(http_port):
    return http_port + 1 if http_port < 65535 else 0


def valid_device_id(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def device_name(value):
    return "".join(c for c in value if c.isprintable()).strip()[:64] if isinstance(value, str) else ""


def local_interfaces():
    try:
        import psutil  # Also bundled with the Windows launcher.
    except ImportError:
        return []

    result = set()
    for addresses in psutil.net_if_addrs().values():
        for address in addresses:
            if address.family == socket.AF_INET and address.netmask:
                try:
                    interface = IPv4Interface(f"{address.address}/{address.netmask}")
                except ValueError:
                    continue
                if not interface.ip.is_loopback and not interface.ip.is_unspecified:
                    result.add(interface)
    return sorted(result)


def local_address(host, interfaces):
    try:
        address = IPv4Address(host)
    except ValueError:
        return False
    return address.is_loopback or any(address in interface.network for interface in interfaces)


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int
    peer_port: int = 0
    instance: str = ""
    peer_id: str = ""
    peer_links: tuple[str, ...] = ()
    device_id: str = ""
    name: str = ""

    @property
    def base_url(self):
        return f"http://{self.host}:{self.port}"

    @property
    def key(self):
        return self.device_id or f"{self.host}:{self.port}"


class PeerDisconnected(ConnectionError):
    def __init__(self, message, *, request_started):
        super().__init__(message)
        self.request_started = request_started


@dataclass(frozen=True)
class PeerReply:
    status: int
    headers: dict
    content: bytes
    wire_bytes: int
    encode_ms: float


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _pack(metadata, data=b""):
    encoded = json_bytes(metadata)
    _check_lengths(len(encoded), len(data))
    return HEADER.pack(len(encoded), len(data)) + encoded, data


def _check_lengths(metadata_size, data_size):
    if not 0 < metadata_size <= MAX_METADATA or data_size > MAX_DATA:
        raise ValueError("Invalid LAN frame size")


def _decode_metadata(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Invalid LAN frame metadata")
    return value


def _recv_exact(sock, size):
    data = bytearray(size)
    remaining = memoryview(data)
    while remaining:
        count = sock.recv_into(remaining)
        if not count:
            raise EOFError("Peer closed the connection")
        remaining = remaining[count:]
    return bytes(data)


def _recv(sock):
    meta_size, data_size = HEADER.unpack(_recv_exact(sock, HEADER.size))
    _check_lengths(meta_size, data_size)
    return _decode_metadata(_recv_exact(sock, meta_size)), _recv_exact(sock, data_size)


async def _read(reader):
    meta_size, data_size = HEADER.unpack(await reader.readexactly(HEADER.size))
    started = time.perf_counter()
    _check_lengths(meta_size, data_size)
    meta = _decode_metadata(await reader.readexactly(meta_size))
    data = await reader.readexactly(data_size)
    return meta, data, HEADER.size + meta_size + data_size, started


async def _write(writer, metadata, data=b""):
    writer.writelines(_pack(metadata, data))
    await writer.drain()


def _encode_request(method, path, body, request_id):
    meta = {"method": method, "path": path, "body": body, "request_id": request_id}
    messages = body.get("messages", []) if body else []
    parts = messages[-1].get("content", []) if messages else []
    if isinstance(parts, list):
        for index, part in enumerate(parts):
            image = part.get("image_url") if isinstance(part, dict) else None
            if isinstance(image, str) and image.startswith(JPEG_PREFIX):
                raw = base64.b64decode(image[len(JPEG_PREFIX):], validate=True)
                new_parts = [*parts[:index], {**part, "image_url": ""}, *parts[index + 1:]]
                new_messages = [*messages[:-1], {**messages[-1], "content": new_parts}]
                meta.update(body={**body, "messages": new_messages}, jpeg_part=index)
                return _pack(meta, raw)
    return _pack(meta)


def _request_body(meta, jpeg):
    body = meta.get("body")
    if jpeg:
        index = meta.get("jpeg_part")
        if type(index) is not int or index < 0 or not jpeg.startswith(b"\xff\xd8"):
            raise ValueError("Invalid LAN JPEG")
        try:
            part = body["messages"][-1]["content"][index]
            if part["type"] != "image_url" or part["image_url"]:
                raise ValueError("Invalid LAN JPEG reference")
            part["image_url"] = JPEG_PREFIX + base64.b64encode(jpeg).decode("ascii")
        except (AttributeError, IndexError, TypeError, KeyError) as exc:
            raise ValueError("Invalid LAN JPEG reference") from exc
    elif "jpeg_part" in meta:
        raise ValueError("Missing LAN JPEG")
    return body


class PeerProcess:
    """Own the separate Trio host while the inference process uses asyncio or sockets."""

    def __init__(self):
        self.process = None

    def start(self, *args, timeout):
        home = Path(os.environ.get("LUMINE_HOME") or Path(__file__).resolve().parents[1])
        deps = Path(os.environ.get("LUMINE_LAN_PEER_RUNTIME") or home / "runtime" / "lan-peer-deps")
        if not (deps / "libp2p" / "__init__.py").is_file():
            raise OSError("The bundled libp2p runtime is unavailable")
        env = dict(os.environ, PYTHONPATH=str(deps), LUMINE_RUNTIME_DEPS=str(deps),
                   PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        env.pop("PYTHONHOME", None)
        env.pop("PYTHONUSERBASE", None)
        process = self.process = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).with_name("lan_peer.py")), *map(str, args)],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ready = queue.Queue()

        def read():
            reported = False
            for line in process.stdout:
                if not reported and line.startswith("LUMINE_PEER "):
                    try:
                        ready.put(_decode_metadata(line.removeprefix("LUMINE_PEER ")))
                    except ValueError as exc:
                        ready.put({"error": str(exc)})
                    reported = True
            if not reported:
                ready.put({"error": "libp2p host exited before it became ready"})

        threading.Thread(target=read, name="lumine-peer-ready", daemon=True).start()
        try:
            info = ready.get(timeout=timeout)
        except queue.Empty as exc:
            self.close()
            raise TimeoutError("libp2p did not become ready") from exc
        if "error" in info:
            self.close()
            raise OSError(info["error"])
        return info

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        process.stdin.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=2)
        process.stdout.close()


class DirectPeer:
    def __init__(self, host, port, instance, *, peer_id="", links=()):
        self.address = (host, port)
        self.instance = instance
        self.peer_id = peer_id
        self.links = links
        self.socket = None
        self.bridge = None
        self.link = None

    def _connect(self):
        address = self.address
        if self.peer_id:
            self.bridge = PeerProcess()
            info = self.bridge.start("dial", *address, self.peer_id, ",".join(self.links), timeout=7)
            port, self.link = info.get("port"), info.get("link")
            if type(port) is not int or not 1 <= port <= 65535 or self.link not in self.links:
                raise ValueError("Invalid libp2p connection status")
            address = ("127.0.0.1", port)
        elif not IPv4Address(address[0]).is_loopback:
            raise ValueError("The service did not announce a libp2p identity")
        candidate = socket.create_connection(address, timeout=CONNECT_TIMEOUT)
        try:
            candidate.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            candidate.sendall(_pack({"hello": PROTOCOL, "instance": self.instance})[0])
            hello, data = _recv(candidate)
            if data or hello.get("ready") != PROTOCOL or hello.get("instance") != self.instance:
                raise ValueError("The peer did not acknowledge the advertised service")
        except (OSError, EOFError, ValueError):
            candidate.close()
            raise
        self.socket = candidate

    def request(self, method, path, *, body=None, request_id="", timeout=60):
        started = False
        try:
            if self.socket is None:
                self._connect()
            encoding = time.perf_counter()
            head, data = _encode_request(method, path, body, request_id)
            encode_ms = (time.perf_counter() - encoding) * 1000
            self.socket.settimeout(timeout)
            started = True
            self.socket.sendall(head)
            if data:
                self.socket.sendall(data)
            reply, content = _recv(self.socket)
            status = reply.get("status")
            headers = reply.get("headers", {})
            if type(status) is not int or not 100 <= status <= 599 or not isinstance(headers, dict):
                raise ValueError("Invalid LAN peer response")
            return PeerReply(status, headers, content, len(head) + len(data), encode_ms)
        except (OSError, EOFError, ValueError) as exc:
            self.close()
            raise PeerDisconnected(str(exc), request_started=started) from exc

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None
        if self.bridge is not None:
            self.bridge.close()
            self.bridge = None


class _Advertiser(asyncio.DatagramProtocol):
    def __init__(self, service):
        self.service = service

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        if len(data) > 512 or not local_address(address[0], self.service.interfaces):
            return
        try:
            query = _decode_metadata(data)
        except (ValueError, UnicodeError):
            return
        nonce = query.get("nonce")
        if query.get("discover") == PROTOCOL and isinstance(nonce, str) and len(nonce) == 32:
            service = self.service
            bridge = service.bridge
            peer_port = service.peer_port if bridge is None or bridge.process.poll() is None else 0
            self.transport.sendto(json_bytes({
                "service": PROTOCOL, "nonce": nonce, "instance": service.instance,
                "host": service.host, "device_id": service.device_id, "name": service.name,
                "port": service.http_port, "peer_port": peer_port,
                "peer_id": service.peer_id, "peer_links": service.peer_links,
            }), address)


class LanService:
    """Serve one negotiated direct connection to the same model as the HTTP API."""

    def __init__(self, host, http_port, dispatch, *, discovery_port=DISCOVERY_PORT, library_peer=False,
                 peer_port=None, identity="", name=""):
        self.host = host
        self.http_port = http_port
        self.dispatch = dispatch
        self.discovery_port = discovery_port
        self.instance = uuid4().hex
        self.device_id = identity if valid_device_id(identity) else ""
        self.name = device_name(name)
        self.configured_peer_port = peer_port if peer_port is not None else peer_port_for(http_port)
        self.peer_port = 0
        self.peer_id = ""
        self.peer_links = ()
        self.library_peer = library_peer
        self.bridge = None
        self.interfaces = []
        self.listener = self.advertiser = None
        self.connections = set()
        self.connected = False

    async def __aenter__(self):
        self.interfaces = local_interfaces()
        if self.host != "0.0.0.0":
            self.interfaces = [interface for interface in self.interfaces if str(interface.ip) == self.host]
        port = self.configured_peer_port
        if port:
            try:
                if self.library_peer:
                    self.listener = await asyncio.start_server(self._serve, "127.0.0.1", 0, family=socket.AF_INET)
                    app_port = self.listener.sockets[0].getsockname()[1]
                    if app_port == port:
                        first = self.listener
                        try:
                            self.listener = await asyncio.start_server(self._serve, "127.0.0.1", 0, family=socket.AF_INET)
                            app_port = self.listener.sockets[0].getsockname()[1]
                        finally:
                            first.close()
                            await first.wait_closed()
                    self.bridge = PeerProcess()
                    info = await asyncio.to_thread(self.bridge.start, "serve", self.host, port, app_port, timeout=6)
                    peer_id, links = info.get("peer_id"), info.get("links")
                    if not valid_peer_identity(peer_id, links):
                        raise OSError("Invalid libp2p service status")
                    self.peer_id, self.peer_links = peer_id, tuple(links)
                elif self.host == "127.0.0.1":
                    self.listener = await asyncio.start_server(self._serve, self.host, port, family=socket.AF_INET)
                else:
                    raise OSError("LAN direct connections require libp2p")
                self.peer_port = port
            except OSError as exc:
                if self.bridge is not None:
                    await asyncio.to_thread(self.bridge.close)
                    self.bridge = None
                if self.listener is not None:
                    self.listener.close()
                    await self.listener.wait_closed()
                    self.listener = None
                print(f"[LAN] Direct listener unavailable. HTTP remains available: {exc}", flush=True)
        try:
            loop = asyncio.get_running_loop()
            # A wildcard socket can receive subnet broadcasts even when HTTP is bound to one NIC.
            discovery_host = self.host if IPv4Address(self.host).is_loopback else "0.0.0.0"
            self.advertiser, _ = await loop.create_datagram_endpoint(
                lambda: _Advertiser(self), local_addr=(discovery_host, self.discovery_port), family=socket.AF_INET,
            )
        except OSError as exc:
            print(f"[LAN] Discovery listener unavailable: {exc}", flush=True)
        return self

    async def __aexit__(self, *_):
        if self.advertiser is not None:
            self.advertiser.close()
        if self.bridge is not None:
            await asyncio.to_thread(self.bridge.close)
        if self.listener is not None:
            self.listener.close()
            for writer in list(self.connections):
                writer.close()
            await self.listener.wait_closed()

    async def _serve(self, reader, writer):
        paired = False
        try:
            address = writer.get_extra_info("peername")
            if address is None or not local_address(address[0], self.interfaces):
                return
            self.connections.add(writer)
            hello, data, _, _ = await asyncio.wait_for(_read(reader), timeout=2)
            if (self.connected or data or hello.get("hello") != PROTOCOL
                    or hello.get("instance") != self.instance):
                return
            self.connected = paired = True
            await _write(writer, {"ready": PROTOCOL, "instance": self.instance})
            while True:
                meta, data, wire_bytes, started = await asyncio.wait_for(_read(reader), timeout=300)
                try:
                    method, path = meta.get("method"), meta.get("path")
                    if (method, path) not in ROUTES:
                        raise ValueError("Unsupported LAN request")
                    body = _request_body(meta, data)
                    request_id = meta.get("request_id", "")
                    if not isinstance(request_id, str):
                        raise ValueError("Invalid LAN request ID")
                except (TypeError, ValueError) as exc:
                    await _write(writer, {"status": 400}, json_bytes({"detail": str(exc)}))
                    continue
                status, headers, response, background = await self.dispatch(
                    path, body, request_id[:128], wire_bytes, started,
                )
                try:
                    await _write(writer, {"status": status, "headers": headers}, response)
                finally:
                    if background is not None:
                        await background()
        except (OSError, asyncio.IncompleteReadError, TimeoutError, ValueError):
            pass
        finally:
            if paired:
                self.connected = False
            self.connections.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def valid_peer_identity(peer_id, links):
    return (isinstance(peer_id, str) and 32 <= len(peer_id) <= 96
            and peer_id.isascii() and peer_id.isalnum()
            and isinstance(links, list) and bool(links)
            and all(link in ("quic", "tcp") for link in links))
