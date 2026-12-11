import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection
from ipaddress import IPv4Interface
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


if sys.platform != "win32":
    raise unittest.SkipTest("The desktop panel uses Windows process and stop-event APIs")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "panel"))
DATA = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(DATA.cleanup)
with patch.dict(os.environ, {"LUMINE_DATA": DATA.name}):
    import app
    import checks
    import runtime_setup
    from lan_transport import Endpoint
    from localization import message, read_locale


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


class EnvironmentMemoryTests(unittest.TestCase):
    def test_gpu_check_converts_driver_capacity_to_decimal_bytes(self):
        output = "0, NVIDIA GeForce RTX 4070 SUPER, 621.01, 12282, 8.9"
        with patch.object(checks, "run_capture", return_value=(0, output, "")):
            self.assertEqual(checks.read_gpus()[0]["vram_bytes"], 12282 << 20)
            result = checks.check_gpu()
        self.assertIn("12.88 GB", str(result.title))

    def test_memory_check_reports_headroom_on_a_machine_below_the_old_ram_limit(self):
        status = SimpleNamespace(ullTotalPhys=8_000_000_000, ullAvailPhys=3_000_000_000,
                                 ullAvailPageFile=750_000_000)
        with patch.object(checks, "_memory", return_value=status):
            result = checks.check_memory()
        self.assertFalse(result.blocking)
        self.assertIn("8.00 GB", str(result.title))
        self.assertIn("3.00 GB", str(result.title))
        self.assertIn("750.00 MB", str(result.detail))

    def test_unavailable_memory_status_is_informational(self):
        with patch.object(checks.ctypes.windll.kernel32, "GlobalMemoryStatusEx", return_value=0):
            result = checks.check_memory()
        self.assertEqual(result.level, checks.INFO)
        self.assertIn("暂时无法读取", str(result.title))


class PanelModeTests(unittest.TestCase):
    def setUp(self):
        app.SETTINGS.unlink(missing_ok=True)
        self.panel = app.Panel()
        self.addCleanup(self.panel._release_stop_event)

    def test_automatic_capacity_is_default_and_legacy_override_is_preserved(self):
        self.assertEqual(self.panel.settings["model_profiles"], {"40": {}, "50": {}})
        app.SETTINGS.write_text(json.dumps({"max_len": 32768}), encoding="utf-8")
        self.assertEqual(app.Panel().settings["model_profiles"], {
            "40": {"MAX_LEN": 32768}, "50": {"MAX_LEN": 32768},
        })

    def test_locale_api_translates_cached_checks_and_persists_the_selection(self):
        setup = app.ModelSetup()
        setup.state["note"] = message("setup.result.clientReady")
        setup.state["checks"] = [{"title": message("checks.os.version", 10, 26100)}]
        with app.LocalPanelServer(("127.0.0.1", 0), app.Handler) as server:
            port = server.server_address[1]
            authority = f"127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            with (patch.object(app, "PANEL", self.panel), patch.object(app, "SETUP", setup),
                  patch.object(app, "PANEL_AUTHORITY", authority),
                  patch.object(app, "PANEL_ORIGIN", f"http://{authority}")):
                thread.start()
                client = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    client.request("GET", "/api/setup")
                    response = client.getresponse()
                    self.assertEqual(response.headers["Content-Language"], "zh-CN")
                    self.assertIn("内部版本", json.loads(response.read())["checks"][0]["title"])

                    headers = {"Content-Type": "application/json", "X-Lumine2-Panel": app.PANEL_PROTOCOL}
                    client.request("POST", "/api/locale", '{"locale":"en-US"}', headers)
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.loads(response.read())["ok"])
                    self.assertEqual(app.Panel().settings["locale"], "en-US")
                    self.assertEqual(read_locale(Path(DATA.name)), "en-US")

                    client.request("GET", "/api/setup")
                    response = client.getresponse()
                    self.assertEqual(response.headers["Content-Language"], "en-US")
                    body = json.loads(response.read())
                    self.assertEqual(body["checks"][0]["title"], "Windows 10 (build 26100)")
                    self.assertEqual(body["note"], "The client runtime is ready.")

                    client.request("GET", "/")
                    response = client.getresponse()
                    page = response.read().decode("utf-8")
                    self.assertIn('<html lang="en-US">', page)
                    self.assertIn("<title>Lumine 2 Desktop</title>", page)

                    client.request("POST", "/api/locale", '{"locale":[]}', headers)
                    response = client.getresponse()
                    self.assertEqual(response.status, 400)
                    self.assertEqual(json.loads(response.read())["error"], "Select a supported interface language.")
                    self.assertEqual(read_locale(Path(DATA.name)), "en-US")
                finally:
                    client.close()
                    server.shutdown()
                    thread.join()

    def test_unknown_saved_locale_falls_back_to_simplified_chinese(self):
        app.SETTINGS.write_text(json.dumps({"locale": ["invalid"]}), encoding="utf-8")
        self.assertEqual(app.Panel().settings["locale"], "zh-CN")
        self.assertEqual(read_locale(Path(DATA.name)), "zh-CN")

    def test_legacy_memory_budgets_are_converted_once_and_custom_context_is_preserved(self):
        profiles = {"40": {"MAX_LEN": 45057, "SASH_FREE_MARGIN_GB": 0.25, "SASH_GPU_BUDGET_GB": 8},
                    "50": {"SASH_RUNTIME_RESERVE_GB": 1.25}}
        app.SETTINGS.write_text(json.dumps({"margin_gb": 0.5, "model_profiles": profiles}), encoding="utf-8")
        migrated = app.Panel()
        self.assertEqual(migrated.settings["margin_gb"], 0.536870912)
        self.assertEqual(migrated.settings["model_profiles"], {
            "40": {"MAX_LEN": 45057, "SASH_FREE_MARGIN_GB": 0.268435456, "SASH_GPU_BUDGET_GB": 8.589934592},
            "50": {"SASH_RUNTIME_RESERVE_GB": 1.34217728},
        })
        migrated.save_settings()
        reloaded = app.Panel()
        self.assertEqual(reloaded.settings["memory_unit"], "GB")
        self.assertEqual(reloaded.settings["model_profiles"], migrated.settings["model_profiles"])
        self.assertEqual(reloaded.settings["margin_gb"], migrated.settings["margin_gb"])

    def test_server_mode_persists_and_uses_custom_lan_port(self):
        self.panel.set_mode("server")
        self.assertEqual(app.Panel().settings["mode"], "server")
        with self.assertRaisesRegex(ValueError, "服务端模式不启动游戏客户端"):
            self.panel.start_client()
        model = Path(DATA.name) / "model"
        model.mkdir(exist_ok=True)
        (model / "config.json").touch()
        profiles = {"40": {"MAX_LEN": 16384}, "50": {"MAX_LEN": 49152, "FUSED_FP8_DECODE": False}}
        self.panel.save_settings(model_profiles=profiles)
        with (patch.dict(os.environ, {"MODEL_PATH": str(model)}),
              patch.object(app, "runtime_ready", return_value=True),
              patch.object(app, "local_interfaces", return_value=[IPv4Interface("192.168.20.9/24")]),
              patch.object(app, "_model_port_busy", return_value=False) as busy,
              patch.object(app, "configure_lan_firewall") as firewall,
              patch.object(app.subprocess, "Popen") as start):
            self.panel.save_server_connection("192.168.20.9", 8102, 8112, "测试 GPU")
            self.panel.start_server()
        busy.assert_called_once_with("192.168.20.9", 8102)
        args = start.call_args.args[0]
        self.assertEqual(args[args.index("--host") + 1], "192.168.20.9")
        self.assertEqual(args[args.index("--port") + 1], "8102")
        self.assertIn("--lan-peer", args)
        self.assertEqual(args[args.index("--lan-peer-port") + 1], "8112")
        env = start.call_args.kwargs["env"]
        self.assertEqual(json.loads(env[app.desktop_settings.PROFILE_ENV]), {"profiles": profiles, "explicit": []})
        firewall.assert_called_once_with(app.SERVER_PY, 8102, peer_port=8112)
        saved = app.Panel().settings
        self.assertEqual((saved["server_host"], saved["server_port"], saved["server_peer_port"]), ("192.168.20.9", 8102, 8112))
        self.assertEqual(env[app.DEVICE_NAME_ENV], "测试 GPU")
        self.assertEqual(env[app.DEVICE_ID_ENV], saved["lan_device_id"])
        self.panel.server_proc.poll.return_value = None
        with self.assertRaisesRegex(ValueError, "请先停止"):
            self.panel.set_mode("local")

    def test_remote_client_uses_an_external_service_with_no_local_process(self):
        self.panel.set_mode("client")
        with self.assertRaisesRegex(ValueError, "客户端模式不启动本地模型服务"):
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
                      patch.object(app, "discover_devices", return_value=()),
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
              patch.object(self.panel.lan_search, "snapshot", return_value=((endpoint,), False)),
              patch.object(app.subprocess, "Popen") as start):
            self.panel.start_client()
        env = start.call_args.kwargs["env"]
        self.assertEqual(env["MODEL_API_URL"], "http://192.168.20.9:8010/v1/chat/completions")
        self.assertEqual(env["LUMINE_LAN_PEER_PORT"], "8011")
        self.assertEqual(env["LUMINE_LAN_PEER_ID"], endpoint.peer_id)
        self.assertEqual(env["LUMINE_LAN_PEER_LINKS"], "quic,tcp")
        self.assertEqual(env["LUMINE_LAN_INSTANCE"], endpoint.instance)
        self.assertEqual(self.panel.settings["remote_host"], "")

    def test_other_game_requires_a_live_window_and_uses_its_exact_target(self):
        self.panel.set_mode("client")
        self.panel.set_locale("en-US")
        endpoint = Endpoint("192.168.20.9", 8010)
        other = [item for item in app._game_options() if item.get("window_required")]
        self.assertEqual([item["id"] for item in other], ["other"])
        with (patch.object(app, "CLIENT_PY", Path(sys.executable)),
              patch.object(app, "client_environment", return_value={}),
              patch.object(app, "list_game_windows", return_value=[{"id": "101:42"}, {"id": "102:42"}]),
              patch.object(self.panel.lan_search, "snapshot", return_value=((endpoint,), False)),
              patch.object(app.subprocess, "Popen") as start):
            with self.assertRaisesRegex(ValueError, "选择游戏窗口"):
                self.panel.start_client("other", "Move forward")
            with self.assertRaisesRegex(ValueError, "已关闭或发生变化"):
                self.panel.start_client("other", "Move forward", window_target="101:43")
            with self.assertRaisesRegex(ValueError, "请填写"):
                self.panel.start_client("other", " ", window_target="102:42")
            start.assert_not_called()
            self.panel.start_client("other", "Move forward", window_target="102:42")

        args = start.call_args.args[0]
        self.assertEqual(args[args.index("--game") + 1], "other_en")
        self.assertEqual(args[args.index("--window-target") + 1], "102:42")
        self.assertNotIn("--process-name", args)
        self.assertEqual(self.panel.settings["last_game"], "other")
        self.assertNotIn("window_target", self.panel.settings)

    def test_new_prompt_without_process_configuration_can_use_a_selected_window(self):
        self.panel.set_mode("client")
        self.panel.set_locale("en-US")
        endpoint = Endpoint("192.168.20.9", 8010)
        game = "world of warships_cn"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompts = root / "prompts" / "games"
            prompts.mkdir(parents=True)
            (prompts / f"{game}.txt").write_text("custom game prompt", encoding="utf-8")
            (root / "config.json").write_text(json.dumps({"default_instruction": "Play the game"}),
                                              encoding="utf-8-sig")
            with (patch.object(app, "CLIENT_DIR", root),
                  patch.object(app, "CLIENT_PY", Path(sys.executable)),
                  patch.object(app, "client_environment", return_value={}),
                  patch.object(app, "list_game_windows", return_value=[{"id": "102:42"}]),
                  patch.object(self.panel.lan_search, "snapshot", return_value=((endpoint,), False)),
                  patch.object(app.subprocess, "Popen") as start):
                option, = app._game_options()
                self.assertTrue(option["window_required"])
                self.panel.start_client(game, window_target="102:42")

        args = start.call_args.args[0]
        self.assertEqual(args[args.index("--game") + 1], game)
        self.assertEqual(args[args.index("--window-target") + 1], "102:42")
        self.assertNotIn("--process-name", args)
        self.assertEqual(self.panel.settings["last_game"], game)

    def test_panel_keeps_frame_wait_active_until_capture_resumes(self):
        self.panel.set_mode("client")
        self.panel.client_proc = SimpleNamespace(pid=42, poll=lambda: None)
        capture_log = "Waiting for a fresh game frame. The task will resume when capture updates."
        with (patch.object(app, "_running_images", return_value=set()),
              patch.object(app, "_tail", return_value=capture_log) as tail):
            self.assertEqual(self.panel.snapshot()["client"]["state"], "waiting_frame")
            tail.return_value = capture_log + "\nGame capture resumed."
            self.assertEqual(self.panel.snapshot()["client"]["state"], "running")

    def test_multiple_servers_require_a_choice_and_keep_the_chosen_peer(self):
        self.panel.set_mode("client")
        first = Endpoint("192.168.20.9", 8000, device_id="a" * 32, name="GPU A")
        second = Endpoint("192.168.20.10", 8100, 8110, "f" * 32, "Qm" + "b" * 44,
                          ("quic", "tcp"), "b" * 32, "GPU B")
        with (patch.object(app, "CLIENT_PY", Path(sys.executable)),
              patch.object(app, "client_environment", return_value={}),
              patch.object(app, "_running_images", return_value={"yuanshen.exe"}),
              patch.object(self.panel.lan_search, "snapshot", return_value=((first, second), False)),
              patch.object(app.subprocess, "Popen") as start):
            with self.assertRaisesRegex(ValueError, "发现多台服务端"):
                self.panel.start_client()
            start.assert_not_called()
            self.panel.save_client_connection("lan", second.key, "", 8000)
            self.panel.start_client()
            with self.assertRaisesRegex(ValueError, "停止游戏任务"):
                start.return_value.poll.return_value = None
                self.panel.save_client_connection("lan", first.key, "", 8000)
        env = start.call_args.kwargs["env"]
        self.assertEqual(env["MODEL_API_URL"], second.base_url + "/v1/chat/completions")
        self.assertEqual(env["LUMINE_LAN_PEER_PORT"], "8110")
        self.assertEqual(self.panel.client_target, second)
        self.assertEqual(app.Panel().settings["remote_device"], second.key)

    def test_manual_connection_can_negotiate_direct_transport(self):
        self.panel.set_mode("client")
        endpoint = Endpoint("192.168.20.10", 8100, 8110, "a" * 32, "Qm" + "b" * 44, ("quic", "tcp"))
        self.panel.save_client_connection("manual", "", endpoint.host, endpoint.port)
        with (patch.object(app, "CLIENT_PY", Path(sys.executable)),
              patch.object(app, "client_environment", return_value={}),
              patch.object(app, "_running_images", return_value={"yuanshen.exe"}),
              patch.object(app, "local_interfaces", return_value=[IPv4Interface("192.168.20.2/24")]),
              patch.object(self.panel, "check_remote", return_value=(endpoint.base_url, endpoint.host, endpoint.port)),
              patch.object(app, "discover_devices", return_value=(Endpoint(endpoint.host, 8000), endpoint)) as discover,
              patch.object(app.subprocess, "Popen") as start):
            self.panel.start_client()
        self.assertEqual(discover.call_args.kwargs["destinations"], [endpoint.host])
        self.assertEqual(start.call_args.kwargs["env"]["LUMINE_LAN_PEER_ID"], endpoint.peer_id)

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
