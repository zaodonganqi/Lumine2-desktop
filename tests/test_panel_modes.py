import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


if sys.platform != "win32":
    raise unittest.SkipTest("The desktop panel uses Windows process and stop-event APIs")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "panel"))
DATA = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(DATA.cleanup)
with patch.dict(os.environ, {"LUMINE_DATA": DATA.name}):
    import app
    import runtime_setup
    from lan_transport import Endpoint


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"reasoning": False, "force_thinking_steps": 0,
                           "action_window_frames": 135, "max_len": 32768}).encode()
        self.send_response(200 if self.path == "/health" else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class PanelModeTests(unittest.TestCase):
    def setUp(self):
        app.SETTINGS.unlink(missing_ok=True)
        self.panel = app.Panel()
        self.addCleanup(self.panel._release_stop_event)

    def test_server_mode_persists_and_uses_custom_lan_port(self):
        self.panel.set_mode("server")
        self.assertEqual(app.Panel().settings["mode"], "server")
        with self.assertRaisesRegex(ValueError, "仅服务端"):
            self.panel.start_client()
        model = Path(DATA.name) / "model"
        model.mkdir(exist_ok=True)
        (model / "config.json").touch()
        with (patch.dict(os.environ, {"MODEL_PATH": str(model)}),
              patch.object(app, "runtime_ready", return_value=True),
              patch.object(app, "_model_port_busy", return_value=False) as busy,
              patch.object(app, "configure_lan_firewall") as firewall,
              patch.object(app.subprocess, "Popen") as start):
            self.panel.start_server(port=8102)
        busy.assert_called_once_with("0.0.0.0", 8102)
        args = start.call_args.args[0]
        self.assertEqual(args[args.index("--host") + 1], "0.0.0.0")
        self.assertEqual(args[args.index("--port") + 1], "8102")
        self.assertIn("--lan-peer", args)
        firewall.assert_called_once_with(app.SERVER_PY, 8102)
        self.assertEqual(app.Panel().settings["server_port"], 8102)
        self.panel.server_proc.poll.return_value = None
        with self.assertRaisesRegex(ValueError, "请先停止"):
            self.panel.set_mode("local")

    def test_remote_client_uses_an_external_service_with_no_local_process(self):
        self.panel.set_mode("client")
        with self.assertRaisesRegex(ValueError, "仅客户端"):
            self.panel.start_server()
        with self.assertRaisesRegex(ValueError, "IPv4"):
            self.panel.check_remote("0.0.0.0", 8000)
        with ThreadingHTTPServer(("0.0.0.0", 0), HealthHandler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                port = server.server_address[1]
                self.assertTrue(app._model_port_busy("0.0.0.0", port))
                deps = str(Path(DATA.name) / "client-deps")
                with (patch.object(app, "CLIENT_PY", Path(sys.executable)),
                      patch.object(app, "client_environment", return_value={"LUMINE_RUNTIME_DEPS": deps}),
                      patch.object(app, "_running_images", return_value={"yuanshen.exe"}),
                      patch.object(app.subprocess, "Popen") as start):
                    self.panel.start_client(host="127.0.0.1", port=port, log_overlay=True)
                self.assertIn("--log-overlay", start.call_args.args[0])
                env = start.call_args.kwargs["env"]
                self.assertEqual(env["MODEL_API_URL"], f"http://127.0.0.1:{port}/v1/chat/completions")
                self.assertEqual(env["LUMINE_RUNTIME_DEPS"], deps)
                self.assertIn("127.0.0.1", env["NO_PROXY"].split(","))
                self.assertIsNone(self.panel.server_proc)
                saved = app.Panel().settings
                self.assertEqual(saved["remote_port"], port)
                self.assertTrue(saved["log_overlay"])
            finally:
                server.shutdown()
                worker.join()

    def test_client_can_start_from_discovery_without_host_or_port(self):
        self.panel.set_mode("client")
        endpoint = Endpoint("192.168.20.9", 8010, 8011, "a" * 32, "Qm" + "b" * 44, ("quic", "tcp"))
        with (patch.object(app, "CLIENT_PY", Path(sys.executable)),
              patch.object(app, "client_environment", return_value={}),
              patch.object(app, "_running_images", return_value={"yuanshen.exe"}),
              patch.object(self.panel.lan_search, "snapshot", return_value=(endpoint, False)),
              patch.object(app.subprocess, "Popen") as start):
            self.panel.start_client()
        env = start.call_args.kwargs["env"]
        self.assertEqual(env["MODEL_API_URL"], "http://192.168.20.9:8010/v1/chat/completions")
        self.assertEqual(env["LUMINE_LAN_PEER_PORT"], "8011")
        self.assertEqual(env["LUMINE_LAN_PEER_ID"], endpoint.peer_id)
        self.assertEqual(env["LUMINE_LAN_PEER_LINKS"], "quic,tcp")
        self.assertEqual(env["LUMINE_LAN_INSTANCE"], endpoint.instance)
        self.assertEqual(self.panel.settings["remote_host"], "")

    def test_locked_client_wheels_exclude_inference_dependencies(self):
        manifest = json.loads((ROOT / "tools" / "online_runtime_lock.json").read_bytes())["runtime"]
        runtime_setup._validate_wheels(manifest)
        client = runtime_setup._client_wheels(manifest)
        pins = {file["pin"].split("==")[0] for file in client}
        self.assertTrue({"requests", "windows-capture", "gymnasium"}.issubset(pins))
        self.assertTrue({"torch", "triton-windows", "transformers"}.isdisjoint(pins))
        self.assertLess(sum(file["size"] for file in client), 100_000_000)


if __name__ == "__main__":
    unittest.main()
