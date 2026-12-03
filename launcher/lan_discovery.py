"""Find an inference server on the connected LAN without an address entry."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address, IPv4Network
import json
import socket
import threading
import time
from uuid import uuid4

from lan_transport import (DISCOVERY_PORT, PROTOCOL, Endpoint, device_name, json_bytes, local_address,
                           local_interfaces, valid_device_id, valid_peer_identity)


DISCOVERY_TIMEOUT = 0.45
HTTP_CONNECT_TIMEOUT = 0.25


def _unique(endpoints):
    ordered = sorted(endpoints, key=lambda e: (not bool(e.peer_id), e.name.casefold(), e.host, e.port))
    unique = {}
    for endpoint in ordered:
        unique.setdefault(endpoint.key, endpoint)
    return tuple(sorted(unique.values(), key=lambda e: (e.name.casefold() or e.host, e.host, e.port)))


def _offered_host(host, source, interfaces):
    try:
        address = IPv4Address(host) if isinstance(host, str) else None
    except ValueError:
        return source
    if address is not None and not (address.is_unspecified or address.is_multicast):
        sender = IPv4Address(source)
        if address == sender or any(address in nic.network and sender in nic.network for nic in interfaces):
            return str(address)
    return source


def discover_devices(interfaces, *, port=DISCOVERY_PORT, destinations=None):
    if destinations is None:
        destinations = {str(interface.network.broadcast_address) for interface in interfaces}
    if not destinations:
        return ()
    nonce = uuid4().hex
    query = json_bytes({"discover": PROTOCOL, "nonce": nonce})
    devices = []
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
                break
            if source[1] != port or not local_address(source[0], interfaces):
                continue
            try:
                reply = json.loads(packet)
            except ValueError:
                continue
            if not isinstance(reply, dict) or reply.get("service") != PROTOCOL or reply.get("nonce") != nonce:
                continue
            http_port, peer_port, instance = reply.get("port"), reply.get("peer_port"), reply.get("instance")
            if not (type(http_port) is int and 1 <= http_port <= 65535
                    and type(peer_port) is int and 0 <= peer_port <= 65535 and valid_device_id(instance)):
                continue
            host = _offered_host(reply.get("host"), source[0], interfaces)
            identity = reply.get("device_id")
            peer_id, links = reply.get("peer_id"), reply.get("peer_links")
            if not (peer_port and valid_peer_identity(peer_id, links)):
                peer_id, links = "", ()
            devices.append(Endpoint(host, http_port, peer_port, instance, peer_id, tuple(links),
                                    identity if valid_device_id(identity) else "", device_name(reply.get("name"))))
    return _unique(devices)


def discover_udp(interfaces, *, port=DISCOVERY_PORT, destinations=None):
    return next(iter(discover_devices(interfaces, port=port, destinations=destinations)), None)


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
    if endpoint.device_id and health.get("lan_device_id") != endpoint.device_id:
        return False
    fields = {"force_thinking_steps", "action_window_frames", "max_len"}
    if health["reasoning"]:
        fields.add("reasoning_history_rounds")
    return fields.issubset(health)


def scan_http(interfaces, port, cancelled, *, all_devices=False):
    """Locate HTTP on nearby on-link addresses if UDP discovery received no reply."""
    networks = {interface.network if interface.network.prefixlen >= 24
                else IPv4Network(f"{interface.ip}/24", strict=False) for interface in interfaces}
    local = {interface.ip for interface in interfaces}
    candidates = [Endpoint(str(ip), port) for network in sorted(networks) for ip in network.hosts()
                  if ip not in local]
    found = []
    with ThreadPoolExecutor(max_workers=32, thread_name_prefix="lumine-lan-probe") as pool:
        for offset in range(0, len(candidates), 32):
            if cancelled.is_set():
                break
            pending = {pool.submit(probe_http, endpoint): endpoint for endpoint in candidates[offset:offset + 32]}
            for result in as_completed(pending):
                if result.result():
                    if not all_devices:
                        return pending[result]
                    found.append(pending[result])
    return _unique(found) if all_devices else None


class LanSearch:
    def __init__(self, port):
        self.port = port
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.devices = ()
        self.searching = False
        self.started = False

    def reset(self):
        with self.lock:
            self.cancelled.set()
            self.cancelled = threading.Event()
            self.devices = ()
            self.searching = False
            self.started = False

    def snapshot(self):
        with self.lock:
            return self.devices, self.searching

    def refresh(self, *, initial_only=False):
        with self.lock:
            if not self.searching and (not initial_only or not self.started):
                worker = threading.Thread(target=self._search, args=(self.cancelled, self.devices),
                                          name="lumine-lan-search", daemon=True)
                worker.start()
                self.started = self.searching = True
            return self.devices, self.searching

    def _search(self, cancelled, previous):
        result = []
        try:
            interfaces = local_interfaces()
            result = list(discover_devices(interfaces))
            seen = {endpoint.key for endpoint in result}
            missing = [endpoint for endpoint in previous
                       if endpoint.key not in seen and local_address(endpoint.host, interfaces)]
            if missing and not cancelled.is_set():
                with ThreadPoolExecutor(max_workers=16, thread_name_prefix="lumine-lan-refresh") as pool:
                    result.extend(endpoint for endpoint, alive in zip(missing, pool.map(probe_http, missing)) if alive)
            if not result and not cancelled.is_set():
                result = scan_http(interfaces, self.port, cancelled, all_devices=True)
        except OSError as exc:
            print(f"[LAN] Discovery failed: {exc}", flush=True)
        finally:
            with self.lock:
                if cancelled is self.cancelled:
                    self.devices = _unique(result)
                    self.searching = False
