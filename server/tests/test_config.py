"""config.py: every setting is declared once, typed, documented and read through it."""
from pathlib import Path
import os
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sash import config, desktop_settings

# Variables owned by the launcher, CUDA, PyTorch, CUTLASS or the OS.
EXTERNAL = {"CUDA_VISIBLE_DEVICES", "XDG_CACHE_HOME", "TORCH_EXTENSIONS_DIR",
            "TORCH_CUDA_ARCH_LIST", "CUTE_DSL_ARCH", "CC", "CUDA_PATH", "CUDA_HOME",
            "LUMINE_HOME"}


class ApplyDefaultsTests(unittest.TestCase):
    def test_every_static_default_and_the_attention_backend_are_filled_in(self):
        env = {}
        config.apply_defaults(env)
        self.assertEqual(env["ATTENTION_BACKEND"], config.recommended_backend())
        for setting in config.SETTINGS:
            if setting.default is not None:
                self.assertEqual(env[setting.name], setting.default, setting.name)
        self.assertNotIn("MODEL_PATH", env)
        self.assertNotIn("UNIFIED_DECODE_GRAPH", env)  # hardware-dependent default

    def test_explicit_values_win_and_applying_twice_changes_nothing(self):
        env = {"ATTENTION_BACKEND": "fa2", "MAX_LEN": "4096", "ACTION_TOP_P": "0.9"}
        config.apply_defaults(env)
        first = dict(env)
        config.apply_defaults(env)
        self.assertEqual(env, first)
        self.assertEqual((env["ATTENTION_BACKEND"], env["MAX_LEN"], env["ACTION_TOP_P"]),
                         ("fa2", "4096", "0.9"))

    def test_disabling_a_feature_disables_what_depends_on_it(self):
        for value in ("0", "", "none", "None", "false", "FALSE", "off"):
            with self.subTest(draft_vocab=value):
                env = {"DRAFT_VOCAB": value}
                config.apply_defaults(env)
                self.assertTrue(config.is_disabled(env["DRAFT_VOCAB"]))
                self.assertEqual((env["PHASE_ADAPTIVE_DRAFT"], env["MTP_ACTION_GRAMMAR"]), ("0", "0"))
        for value in ("0", "false", "off"):
            with self.subTest(action_grammar=value):
                env = {"ACTION_GRAMMAR": value}
                config.apply_defaults(env)
                self.assertEqual((env["MTP_ACTION_GRAMMAR"], env["GRAMMAR_SPARSE_HEAD"]), ("0", "0"))
        env = {"ACTION_GRAMMAR": "0", "GRAMMAR_SPARSE_HEAD": "1"}
        config.apply_defaults(env)
        self.assertEqual(env["GRAMMAR_SPARSE_HEAD"], "1")

    def test_malformed_values_fail_at_startup(self):
        for name, value in (("MAX_LEN", "lots"), ("ACTION_GRAMMAR", "maybe"),
                            ("ACTION_TOP_P", "nan"), ("REASONING_TEMPERATURE", "inf")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                config.apply_defaults({name: value})


class GetterTests(unittest.TestCase):
    def test_booleans(self):
        for raw, expected in (("1", True), ("true", True), ("On", True), ("yes", True),
                              ("0", False), ("false", False), ("off", False), ("", False)):
            with self.subTest(raw=raw):
                self.assertIs(config.get_bool("SPEC_DIAG", environ={"SPEC_DIAG": raw}), expected)
        self.assertFalse(config.get_bool("SPEC_DIAG", environ={}))

    def test_hardware_dependent_defaults_must_be_supplied(self):
        self.assertTrue(config.get_bool("VIT_FP8_OPT", True, environ={}))
        self.assertFalse(config.get_bool("VIT_FP8_OPT", True, environ={"VIT_FP8_OPT": "0"}))
        self.assertEqual(config.get_int("SM90_FP8_NSPLIT", 33, environ={}), 33)
        with self.assertRaises(KeyError):
            config.get_bool("VIT_FP8_OPT", environ={})

    def test_numbers(self):
        self.assertEqual(config.get_int("MAX_LEN", environ={}), 131072)
        self.assertEqual(config.get_float("ACTION_TOP_P", environ={"ACTION_TOP_P": "0.5"}), 0.5)
        with self.assertRaisesRegex(ValueError, "MAX_LEN"):
            config.get_int("MAX_LEN", environ={"MAX_LEN": "1e5"})

    def test_blank_offload_values_keep_defaults(self):
        env = {"SASH_FREE_MARGIN_GB": " ", "SASH_GPU_BUDGET_GB": "", "SASH_RUNTIME_RESERVE_GB": " "}
        config.apply_defaults(env)
        self.assertEqual(config.get_float("SASH_FREE_MARGIN_GB", environ=env), 1.610612736)
        self.assertIsNone(config.get_str("SASH_GPU_BUDGET_GB", environ=env))
        self.assertEqual(config.get_float("SASH_RUNTIME_RESERVE_GB", environ=env, default=1.3), 1.3)
        env["SASH_GPU_BUDGET_GB"] = "6.5"
        self.assertEqual(config.get_float("SASH_GPU_BUDGET_GB", environ=env), 6.5)

    def test_undeclared_names_are_rejected(self):
        with self.assertRaisesRegex(KeyError, "not a declared setting"):
            config.get_str("NOT_A_SETTING", environ={})

    def test_snapshot_covers_every_setting(self):
        self.assertEqual(set(config.snapshot({})), set(config.BY_NAME))


class DesktopSettingsTests(unittest.TestCase):
    def test_every_server_setting_has_a_desktop_title_and_description(self):
        for locale in ("zh-CN", "en-US"):
            with self.subTest(locale=locale):
                rows = {row["key"]: row for group in desktop_settings.groups(locale) for row in group["fields"]}
                self.assertEqual(set(rows), set(config.BY_NAME))
                self.assertTrue(all(row["title"] and row["subtitle"] for row in rows.values()))
                title = "Training context length" if locale == "en-US" else "训练上下文长度"
                self.assertEqual(rows["TRAIN_LEN"]["title"], title)

    def test_cuda_architecture_selects_only_its_own_saved_settings(self):
        profiles = {"40": {"MAX_LEN": 16384}, "50": {"MAX_LEN": 49152, "SASH_CUDA_GRAPHS": False}}
        ada, blackwell, unknown = {}, {}, {}
        self.assertEqual(desktop_settings.apply_profile(ada, (8, 9), profiles), "40")
        self.assertEqual(desktop_settings.apply_profile(blackwell, (12, 0), profiles), "50")
        self.assertIsNone(desktop_settings.apply_profile(unknown, (9, 0), profiles))
        self.assertEqual(unknown, {"MAX_LEN": "131072", desktop_settings.AUTO_CONTEXT_ENV: "1",
                                   **desktop_settings.DESKTOP_DRAFT_DEFAULTS})
        self.assertEqual((config.get_int("MAX_LEN", environ=ada), config.get_int("MAX_LEN", environ=blackwell)),
                         (16384, 49152))
        self.assertEqual(config.architecture_flags((8, 9), ada), config.architecture_flags((8, 9), {}))
        self.assertEqual(config.architecture_flags((12, 0), blackwell), config.architecture_flags((12, 0), {}))
        self.assertFalse(config.get_bool("SASH_CUDA_GRAPHS", environ=blackwell))

    def test_explicit_start_parameter_and_gpu_defaults(self):
        env = {"MAX_LEN": "32768", "SASH_CUDA_GRAPHS": "0"}
        profiles = {"40": {}, "50": {"MAX_LEN": 65536}}
        desktop_settings.apply_profile(env, (12, 0), profiles, explicit=("MAX_LEN",))
        self.assertFalse(config.get_bool("SASH_CUDA_GRAPHS", environ=env))
        self.assertEqual(config.get_int("MAX_LEN", environ=env), 32768)
        self.assertNotIn(desktop_settings.AUTO_CONTEXT_ENV, env)

    def test_empty_desktop_profiles_use_automatic_capacity_and_arch_switches(self):
        for profile, capability in desktop_settings.CAPABILITIES.items():
            with self.subTest(profile=profile):
                env = {"MAX_LEN": "32768", "SASH_FREE_MARGIN_GB": "2"}
                desktop_settings.apply_profile(env, capability, {"40": {}, "50": {}})
                self.assertEqual(config.get_int("MAX_LEN", environ=env), 131072)
                self.assertEqual(env[desktop_settings.AUTO_CONTEXT_ENV], "1")
                self.assertEqual(config.get_float("SASH_FREE_MARGIN_GB", environ=env), 1.610612736)
                self.assertIsNone(desktop_settings.defaults(profile)["MAX_LEN"])
                self.assertFalse(any(config.architecture_flags(capability, env).values()))
                for key in ("DRAFT_VOCAB", "REASONING_DRAFT_VOCAB"):
                    self.assertTrue(config.is_disabled(config.get_str(key, environ=env)))
                for key in ("PHASE_ADAPTIVE_DRAFT", "MTP_ACTION_GRAMMAR"):
                    self.assertFalse(config.get_bool(key, environ=env))
                    self.assertFalse(desktop_settings.defaults(profile)[key])

    def test_draft_shortlists_are_opt_in_and_legacy_switches_do_not_enable_them(self):
        old_draft_switches = {"PHASE_ADAPTIVE_DRAFT": True, "MTP_ACTION_GRAMMAR": True}
        env = {}
        desktop_settings.apply_profile(env, (12, 0), {
            "40": {}, "50": {"REASONING_DRAFT_VOCAB": "reasoning.json", **old_draft_switches},
        })
        self.assertEqual((env["REASONING_DRAFT_VOCAB"], env["PHASE_ADAPTIVE_DRAFT"],
                          env["MTP_ACTION_GRAMMAR"]), ("off", "0", "0"))

        custom = {"DRAFT_VOCAB": "action.json", "REASONING_DRAFT_VOCAB": "reasoning.json",
                  **old_draft_switches}
        env = {}
        desktop_settings.apply_profile(env, (12, 0), {"40": {}, "50": custom})
        self.assertEqual((env["DRAFT_VOCAB"], env["REASONING_DRAFT_VOCAB"]),
                         ("action.json", "reasoning.json"))
        self.assertEqual((env["PHASE_ADAPTIVE_DRAFT"], env["MTP_ACTION_GRAMMAR"]), ("1", "1"))

    def test_packaged_manual_launch_uses_the_same_full_vocabulary(self):
        with patch.dict(os.environ, {}, clear=True):
            desktop_settings.apply_launcher_settings()
            self.assertNotIn("DRAFT_VOCAB", os.environ)
            os.environ["LUMINE_HOME"] = "desktop-package"
            desktop_settings.apply_launcher_settings()
            self.assertEqual({key: os.environ[key] for key in desktop_settings.DESKTOP_DRAFT_DEFAULTS},
                             desktop_settings.DESKTOP_DRAFT_DEFAULTS)

    def test_profile_saves_reject_runtime_owned_settings_and_invalid_values(self):
        for invalid in ({"TP_RANK": 1}, {"FUSED_FP8_DECODE": True}, {"MAX_LEN": True}, {"REASONING_TOP_P": 1.1}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                desktop_settings.checked_profiles({"40": invalid, "50": {}})


class RegistryTests(unittest.TestCase):
    def test_reference_doc_is_generated_from_the_registry(self):
        for lang, filename, flags in (("en", "CONFIGURATION.md", []),
                                      ("zh-CN", "CONFIGURATION.zh-CN.md", ["--lang", "zh-CN"])):
            with self.subTest(lang=lang):
                doc = (ROOT / "docs" / filename).read_text(encoding="utf-8")
                command = " ".join(["python", "-m", "sash.config", *flags])
                self.assertEqual(doc, config.markdown(lang),
                                 f"docs/{filename} is stale; run: {command} > docs/{filename}")
                generated = subprocess.run([sys.executable, "-m", "sash.config", *flags],
                                           cwd=ROOT, capture_output=True, encoding="utf-8", check=True)
                self.assertEqual(doc, generated.stdout)

    def test_settings_are_only_read_through_config(self):
        # Check source copies too, before a Git repository has been created.
        files = sorted(path.relative_to(ROOT).as_posix() for path in
                       [*ROOT.glob("*.py"), *(ROOT / "sash").rglob("*.py")])
        read = re.compile(r"""os\.environ(?:\.get\(|\[)\s*["']([A-Z0-9_]+)["']\s*(?:[,)\]])(?!\s*=[^=])""")
        offenders = []
        for name in files:
            if name == "sash/config.py" or name.startswith("tests/"):
                continue
            text = (ROOT / name).read_text(encoding="utf-8")
            for match in read.finditer(text):
                var = match.group(1)
                # tp2_runtime saves and restores TP_RANK around spawning Rank 1.
                if var in EXTERNAL or (name == "sash/kernels/tp2_runtime.py" and var == "TP_RANK"):
                    continue
                offenders.append(f"{name}: {var}")
        self.assertEqual(offenders, [], "read these through config.get_*()")


class IsDisabledTests(unittest.TestCase):
    def test_is_disabled_recognises_switched_off_paths(self):
        for v in ("0", "", "none", "None", "false", "FALSE", "off", " OFF "):
            self.assertTrue(config.is_disabled(v), f"Expected disabled for {v!r}")
        for v in ("1", "true", "draft_vocab.json", None):
            self.assertFalse(config.is_disabled(v), f"Expected enabled/unset for {v!r}")


if __name__ == "__main__":
    unittest.main()
