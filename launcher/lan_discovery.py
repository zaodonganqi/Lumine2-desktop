"""Find an inference server on the connected LAN without an address entry."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Network
import json
import socket
import threading
import time
from uuid import uuid4

from lan_transport import DISCOVERY_PORT, PROTOCOL, Endpoint, json_bytes, local_address, local_interfaces, valid_peer_identity


DISCOVERY_TIMEOUT = 0.45
HTTP_CONNECT_TIMEOUT = 0.25


def discover_udp(interfaces, *, port=DISCOVERY_PORT, destinations=None):
    if destinations is None:
        destinations = {str(interface.network.broadcast_address) for interface in interfaces}
        if not destinations:
            return None
    nonce = uuid4().hex
    query = json_bytes({"discover": PROTOCOL, "nonce": nonce})
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for destination in destinations:
            try:
                sock.sendto(query, (destination, port))
            except OSError:
                continue
        deadline = time.monotonic() + DISCOVERY_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                packet, source = sock.recvfrom(1024)
            except OSError:
                return None
            if source[1] != port or not local_address(source[0], interfaces):
                continue
            try:
                reply = json.loads(packet)
            except ValueError:
                continue
            if not isinstance(reply, dict) or reply.get("service") != PROTOCOL or reply.get("nonce") != nonce:
                continue
            http_port, peer_port, instance = reply.get("port"), reply.get("peer_port"), reply.get("instance")
            if (type(http_port) is int and 1 <= http_port <= 65535
                    and type(peer_port) is int and 0 <= peer_port <= 65535
                    and isinstance(instance, str) and len(instance) == 32):
                peer_id, links = reply.get("peer_id"), reply.get("peer_links")
                if peer_port and valid_peer_identity(peer_id, links):
                    return Endpoint(source[0], http_port, peer_port, instance, peer_id, tuple(links))
                return Endpoint(source[0], http_port, peer_port, instance)
    return None


def probe_http(endpoint):
    conn = HTTPConnection(endpoint.host, endpoint.port, timeout=HTTP_CONNECT_TIMEOUT)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        if response.status != 200:
            return False
        health = json.loads(response.read(64 * 1024))
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        conn.close()
    if not isinstance(health, dict) or health.get("engine") != "sash" or type(health.get("reasoning")) is not bool:
        return False
    fields = {"force_thinking_steps", "action_window_frames", "max_len"}
    if health["reasoning"]:
        fields.add("reasoning_history_rounds")
    return fields.issubset(health)


def scan_http(interfaces, port, cancelled):
    """Locate HTTP on nearby on-link addresses if UDP discovery received no reply."""
    networks = {interface.network if interface.network.prefixlen >= 24
                else IPv4Network(f"{interface.ip}/24", strict=False) for interface in interfaces}
    local = {interface.ip for interface in interfaces}
    candidates = [Endpoint(str(ip), port) for network in sorted(networks) for ip in network.hosts()
                  if ip not in local]
    if not candidates:
        return None
    with ThreadPoolExecutor(max_workers=32, thread_name_prefix="lumine-lan-probe") as pool:
        for offset in range(0, len(candidates), 32):
            if cancelled.is_set():
                break
            pending = {pool.submit(probe_http, endpoint): endpoint for endpoint in candidates[offset:offset + 32]}
            for result in as_completed(pending):
                if result.result():
                    return pending[result]
    return None


class LanSearch:
    def __init__(self, port):
        self.port = port
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.endpoint = None
        self.searching = False
        self.next_search = 0.0
        self.next_http_scan = 0.0

    def reset(self):
        with self.lock:
            self.cancelled.set()
            self.cancelled = threading.Event()
            self.endpoint = None
            self.searching = False
            self.next_search = self.next_http_scan = 0.0

    def snapshot(self, *, refresh=True):
        with self.lock:
            now = time.monotonic()
            if refresh and not self.searching and now >= self.next_search:
                scan = now >= self.next_http_scan
                self.searching = True
                worker = threading.Thread(target=self._search, args=(self.cancelled, self.endpoint, scan),
                                          name="lumine-lan-search", daemon=True)
                worker.start()
            return self.endpoint, self.searching

    def _search(self, cancelled, previous, scan):
        result = None
        scanned = False
        try:
            interfaces = local_interfaces()
            result = discover_udp(interfaces)
            if result is None and previous is not None and probe_http(previous):
                result = previous
            if result is None and scan and not cancelled.is_set():
                scanned = True
                result = scan_http(interfaces, self.port, cancelled)
        except OSError as exc:
            print(f"[LAN] Discovery failed: {exc}", flush=True)
        finally:
            with self.lock:
                if cancelled is self.cancelled:
                    now = time.monotonic()
                    self.endpoint = result
                    self.searching = False
                    self.next_search = now + 2
                    if scanned:
                        self.next_http_scan = now + 30
