"""Use real loopback sockets to verify discovery, binary frames and fallback."""

import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Interface
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "launcher"), str(ROOT / "client")]

from lan_discovery import LanSearch, discover_devices, discover_udp, probe_http, scan_http  # noqa: E402
from lan_transport import DirectPeer, Endpoint, JPEG_PREFIX, PROTOCOL, LanService, PeerDisconnected, peer_port_for  # noqa: E402
from lumine2_client.model.client import JPEG_BODY_TYPE, ModelClient  # noqa: E402
from lumine2_client.model.inference import infer_action, process_frame  # noqa: E402


HEALTH = {"engine": "sash", "reasoning": False, "force_thinking_steps": 0,
          "action_window_frames": 135, "max_len": 32768,
          "input_frame": {"codec": "jpeg", "width": 320, "height": 180, "quality": 80}}
REPLY = {"choices": [{"message": {"content": "fixture"}}]}


class HttpFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls.append((self.path, None))
        self.respond(self.server.health)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        if self.headers.get("Content-Type") == JPEG_BODY_TYPE:
            self.server.binary_requests += 1
            self.respond({"detail": "Unsupported media type"}, status=415)
            return
        body = json.loads(raw) if raw else None
        self.server.calls.append((self.path, body))
        if self.path == "/reset" and self.server.busy_resets:
            self.server.busy_resets -= 1
            self.respond({"detail": "Model inference slot is busy"}, status=409)
            return
        self.respond(REPLY if self.path.endswith("completions") else {"status": "ok"})

    def respond(self, body, status=200):
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_):
        pass


class LanSearchTests(unittest.TestCase):
    def test_first_scan_keeps_empty_result_until_manual_refresh(self):
        search = LanSearch(8000)
        endpoint = Endpoint("192.0.2.10", 8000)
        finished = threading.Event()
        run_search = search._search

        def signal_when_finished(*args):
            try:
                run_search(*args)
            finally:
                finished.set()

        with (patch.object(search, "_search", side_effect=signal_when_finished),
              patch("lan_discovery.local_interfaces", return_value=()),
              patch("lan_discovery.discover_devices", side_effect=[(), (endpoint,)]) as discover,
              patch("lan_discovery.scan_http", return_value=()) as fallback):
            self.assertEqual(search.snapshot(), ((), False))
            self.assertEqual(search.refresh(initial_only=True), ((), True))
            self.assertTrue(finished.wait(3))
            self.assertEqual(search.refresh(initial_only=True), ((), False))
            discover.assert_called_once_with(())
            fallback.assert_called_once()

            finished.clear()
            self.assertEqual(search.refresh(), ((), True))
            self.assertTrue(finished.wait(3))
            self.assertEqual(search.snapshot(), ((endpoint,), False))
            self.assertEqual(search.refresh(initial_only=True), ((endpoint,), False))
            self.assertEqual(discover.call_count, 2)


class LanTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), HttpFixture)
        self.http.health = HEALTH
        self.http.calls = []
        self.http.binary_requests = 0
        self.http.busy_resets = 0
        self.worker = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.05})
        self.worker.start()
        self.addCleanup(self.stop_http)
        self.calls = []
        self.drop = False
        self.service = LanService("127.0.0.1", self.http.server_port, self.dispatch, discovery_port=0)
        await self.service.__aenter__()
        self.addAsyncCleanup(self.service.__aexit__, None, None, None)
        self.assertGreater(self.service.peer_port, 0)
        self.endpoint = Endpoint("127.0.0.1", self.http.server_port, self.service.peer_port, self.service.instance)
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)

    def stop_http(self):
        self.http.shutdown()
        self.worker.join()
        self.http.server_close()

    async def dispatch(self, path, body, request_id, wire_bytes, _, *, ingress=None):
        self.calls.append((path, body, request_id, wire_bytes))
        if self.drop == path:
            for writer in self.service.connections:
                writer.transport.abort()
        result = HEALTH if path == "/health" else REPLY
        headers = {"X-Evaluation-Timing": json.dumps(ingress)} if ingress is not None else {}
        return 200, headers, json.dumps(result).encode(), None

    def client(self, peer):
        client = ModelClient(self.endpoint.base_url + "/v1/chat/completions", "Lumine2", timeout=3,
                             peer=peer, lan_status=Path(self.scratch.name) / "transport.json", lan_run="one")
        self.addCleanup(client.close)
        return client

    def direct(self):
        return DirectPeer(self.endpoint.host, self.endpoint.peer_port, self.endpoint.instance)

    def messages(self, text="frame"):
        return [{"role": "user", "content": [{"type": "text", "text": text}]}]

    async def test_discovers_service_and_renders_server_negotiated_jpeg_as_binary(self):
        udp_port = self.service.advertiser.get_extra_info("sockname")[1]
        found = await asyncio.to_thread(discover_udp, [], port=udp_port, destinations=["127.0.0.1"])
        self.assertEqual(found, self.endpoint)
        client = self.client(self.direct())
        await asyncio.to_thread(client.check_server_config, log_path=Path(self.scratch.name) / "steps.jsonl")
        self.assertEqual(client.frame_input, (320, 180, 80))
        frame = np.random.default_rng(42).integers(0, 256, (720, 1280, 3), dtype=np.uint8)
        _, _, record = await asyncio.to_thread(
            infer_action, client, frame, "fixture", {"role": "system", "content": "fixture"},
            0, process_frame, lambda reply: ("", []),
        )
        self.assertEqual(record["raw_output"], "fixture")
        jpeg = record["processed_frame"]
        decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape[:2], (180, 320))
        path, body, request_id, sent = self.calls[-1]
        image = body["messages"][-1]["content"][0]["image_url"]
        self.assertEqual(image, JPEG_PREFIX + base64.b64encode(jpeg).decode("ascii"))
        self.assertLess(sent, len(json.dumps(body).encode()))
        self.assertEqual(record["transport_timing"]["request_bytes"], sent)
        self.assertEqual(record["transport_timing"]["transport"], "p2p")
        self.assertTrue(request_id)
        self.assertEqual(self.http.calls, [])

    async def test_binary_capable_dispatch_receives_original_bytes_and_ingress_timing(self):
        self.service.binary_jpeg = True
        client = self.client(self.direct())
        await asyncio.to_thread(client.check_server_config, log_path=Path(self.scratch.name) / "steps.jsonl")
        jpeg = process_frame(np.zeros((180, 320, 3), dtype=np.uint8), frame_input=client.frame_input)
        request = [{"role": "user", "content": [{"type": "image_url", "image_url": jpeg}]}]
        await asyncio.to_thread(client.complete, request)
        self.assertEqual(self.calls[-1][1]["messages"][-1]["content"][0]["image_url"], jpeg)
        timing = client.last_request_timing["server_timing"]
        self.assertGreaterEqual(timing["frame_payload_receive_ms"], 0)
        self.assertIn("frame_metadata_decode_ms", timing)

    async def test_http_media_type_rejection_downgrades_to_json_once(self):
        self.http.health = {**HEALTH, "binary_jpeg_http": True}
        client = self.client(None)
        await asyncio.to_thread(client.check_server_config, log_path=Path(self.scratch.name) / "steps.jsonl")
        jpeg = process_frame(np.zeros((180, 320, 3), dtype=np.uint8), frame_input=client.frame_input)
        request = [{"role": "user", "content": [{"type": "image_url", "image_url": jpeg}]}]
        for _ in range(2):
            self.assertEqual(await asyncio.to_thread(client.complete, request), "fixture")
        self.assertEqual(self.http.binary_requests, 1)
        old_format = JPEG_PREFIX + base64.b64encode(jpeg).decode("ascii")
        self.assertEqual([body["messages"][-1]["content"][0]["image_url"]
                          for path, body in self.http.calls if path.endswith("/completions")],
                         [old_format, old_format])
        self.assertFalse(client.supports_binary_jpeg)

    async def test_udp_discovery_keeps_all_servers_and_deduplicates_replies(self):
        class AdvertisePair(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, address):
                nonce = json.loads(data)["nonce"]
                for identity, name, port in (("a", "GPU A", 8000), ("b", "GPU B", 8100), ("a", "GPU A", 8000)):
                    offer = {"service": PROTOCOL, "nonce": nonce, "instance": "0" * 32,
                             "device_id": identity * 32, "name": name, "host": "127.0.0.1",
                             "port": port, "peer_port": port + 1}
                    self.transport.sendto(json.dumps(offer).encode(), address)

        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            AdvertisePair, local_addr=("127.0.0.1", 0))
        try:
            port = transport.get_extra_info("sockname")[1]
            devices = await asyncio.to_thread(discover_devices, [], port=port, destinations=["127.0.0.1"])
        finally:
            transport.close()
        self.assertEqual([(peer.key, peer.name, peer.port) for peer in devices],
                         [("a" * 32, "GPU A", 8000), ("b" * 32, "GPU B", 8100)])

    async def test_unavailable_direct_link_falls_back_to_same_lan_http(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            client = self.client(DirectPeer("127.0.0.1", unavailable.getsockname()[1], self.endpoint.instance))
            self.assertTrue(await asyncio.to_thread(probe_http, self.endpoint))
            await asyncio.to_thread(client.check_server_config, log_path=Path(self.scratch.name) / "steps.jsonl")
            self.assertEqual(client.frame_input, (320, 180, 80))
            self.assertEqual(await asyncio.to_thread(client.complete, self.messages()), "fixture")
        self.assertEqual(client.last_request_timing["transport"], "http")
        self.assertFalse(self.calls)

    async def test_http_discovery_can_find_an_older_service_on_the_same_subnet(self):
        found = await asyncio.to_thread(
            scan_http, [IPv4Interface("127.0.0.2/30")], self.endpoint.port, threading.Event(),
        )
        self.assertEqual(found, Endpoint("127.0.0.1", self.endpoint.port))

    async def test_disconnect_does_not_submit_the_same_frame_over_http(self):
        client = self.client(self.direct())
        self.assertEqual(await asyncio.to_thread(client.complete, self.messages("first")), "fixture")
        self.drop = "/v1/chat/completions"
        with self.assertRaisesRegex(RuntimeError, "outcome is unknown"):
            await asyncio.to_thread(client.complete, self.messages("ambiguous"))
        self.assertFalse(self.http.calls)
        self.assertEqual(await asyncio.to_thread(client.complete, self.messages("fresh")), "fixture")
        self.assertEqual([path for path, _ in self.http.calls], ["/reset", "/v1/chat/completions"])
        self.assertEqual(self.http.calls[-1][1]["messages"], self.messages("fresh"))
        self.assertEqual(client.last_request_timing["transport"], "http")

    async def test_disconnect_during_startup_reset_can_finish_over_http(self):
        client = self.client(self.direct())
        await asyncio.to_thread(client.check_server_config, log_path=Path(self.scratch.name) / "steps.jsonl")
        self.drop = "/reset"
        self.http.busy_resets = 1
        await asyncio.to_thread(client.reset)
        self.assertEqual([path for path, _ in self.http.calls], ["/reset", "/reset"])
        self.assertEqual(await asyncio.to_thread(client.complete, self.messages()), "fixture")
        self.assertEqual(client.last_request_timing["transport"], "http")

    async def test_discovery_keeps_http_available_if_binary_listener_cannot_bind(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            async with LanService("127.0.0.1", port - 1, self.dispatch, discovery_port=0) as service:
                self.assertEqual(peer_port_for(service.http_port), port)
                self.assertEqual(service.peer_port, 0)
                udp_port = service.advertiser.get_extra_info("sockname")[1]
                found = await asyncio.to_thread(discover_udp, [], port=udp_port, destinations=["127.0.0.1"])
                self.assertEqual(found, Endpoint("127.0.0.1", port - 1, 0, service.instance))


@unittest.skipUnless(os.environ.get("LUMINE_LAN_PEER_RUNTIME"), "requires the packaged libp2p dependencies")
class Libp2pTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_probe_selects_the_faster_transport_and_recovers_without_a_duplicate(self):
        calls = []

        async def dispatch(path, body, *_):
            calls.append((path, body))
            if body and body["messages"][0]["content"] == "ambiguous":
                for writer in service.paired:
                    writer.transport.abort()
            result = HEALTH if path == "/health" else REPLY
            return 200, {}, json.dumps(result).encode(), None

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as http, tempfile.TemporaryDirectory() as scratch:
            http.bind(("127.0.0.1", 0))
            port = http.getsockname()[1]
            async with LanService("127.0.0.1", port, dispatch, discovery_port=0, library_peer=True) as service:
                peer = DirectPeer("127.0.0.1", port + 1, service.instance,
                                  peer_id=service.peer_id, links=service.peer_links)
                status_path = Path(scratch) / "transport.json"
                with ModelClient(f"http://127.0.0.1:{port}/v1/chat/completions", "Lumine2", timeout=3,
                                 peer=peer, lan_status=status_path) as client:
                    await asyncio.to_thread(client.check_server_config, log_path=Path(scratch) / "steps.jsonl")
                    self.assertEqual(set(peer.probe_ms), {"quic", "tcp"})
                    preferred = min(peer.probe_ms, key=peer.probe_ms.__getitem__)
                    self.assertEqual(peer.link, preferred)
                    self.assertEqual(json.loads(status_path.read_text())["link"], preferred)
                    self.assertEqual([path for path, _ in calls], ["/health"])
                    with self.assertRaisesRegex(RuntimeError, "outcome is unknown"):
                        await asyncio.to_thread(client.complete, [{"role": "user", "content": "ambiguous"}])
                    self.assertEqual(await asyncio.to_thread(
                        client.complete, [{"role": "user", "content": "fresh"}]), "fixture")
                    self.assertNotEqual(peer.link, preferred)
                    self.assertEqual(json.loads(status_path.read_text())["link"], peer.link)
                    self.assertEqual([path for path, _ in calls],
                                     ["/health", "/v1/chat/completions", "/reset", "/v1/chat/completions"])
                    self.assertEqual([body["messages"][0]["content"] for path, body in calls
                                      if path.endswith("/completions")], ["ambiguous", "fresh"])

    async def test_libp2p_negotiates_quic_and_tcp_and_verifies_the_peer_id(self):
        async def health(*_):
            return 200, {}, json.dumps(HEALTH).encode(), None

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as http:
            http.bind(("127.0.0.1", 0))
            port = http.getsockname()[1]
            async with LanService("127.0.0.1", port, health, discovery_port=0, library_peer=True) as service:
                self.assertEqual(set(service.peer_links), {"quic", "tcp"})
                offer = await asyncio.to_thread(
                    discover_udp, [], port=service.advertiser.get_extra_info("sockname")[1],
                    destinations=["127.0.0.1"],
                )
                self.assertEqual(offer.peer_id, service.peer_id)
                self.assertEqual(offer.peer_links, service.peer_links)
                for link in ("quic", "tcp"):
                    peer = DirectPeer(offer.host, offer.peer_port, offer.instance, peer_id=offer.peer_id, links=(link,))
                    try:
                        reply = await asyncio.to_thread(peer.request, "get", "/health", timeout=3)
                        self.assertEqual(reply.status, 200)
                        self.assertEqual(peer.link, link)
                        self.assertEqual(json.loads(reply.content), HEALTH)
                    finally:
                        await asyncio.to_thread(peer.close)
                different = offer.peer_id[:-1] + ("A" if offer.peer_id[-1] != "A" else "B")
                peer = DirectPeer(offer.host, offer.peer_port, offer.instance, peer_id=different, links=("tcp",))
                try:
                    with self.assertRaises(PeerDisconnected) as raised:
                        await asyncio.to_thread(peer.request, "get", "/health", timeout=3)
                    self.assertFalse(raised.exception.request_started)
                finally:
                    await asyncio.to_thread(peer.close)

    async def test_unavailable_quic_uses_authenticated_tcp_before_http(self):
        async def health(*_):
            return 200, {}, json.dumps(HEALTH).encode(), None

        with (socket.socket(socket.AF_INET, socket.SOCK_STREAM) as http,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocked):
            http.bind(("127.0.0.1", 0))
            port = http.getsockname()[1]
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                blocked.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            blocked.bind(("127.0.0.1", port + 1))
            async with LanService("127.0.0.1", port, health, discovery_port=0, library_peer=True) as service:
                self.assertEqual(service.peer_links, ("tcp",))
                # The client had discovered both addresses before UDP became unavailable.
                peer = DirectPeer("127.0.0.1", port + 1, service.instance,
                                  peer_id=service.peer_id, links=("quic", "tcp"))
                try:
                    reply = await asyncio.to_thread(peer.request, "get", "/health", timeout=3)
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(peer.link, "tcp")
                finally:
                    await asyncio.to_thread(peer.close)


if __name__ == "__main__":
    unittest.main()
