#!/usr/bin/env python3
import copy
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "web" / "server.py"
SPEC = importlib.util.spec_from_file_location("proxy_chain_web", SCRIPT)
web = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(web)


class FakeRunner:
    def __init__(self, results=()):
        self.results = list(results)
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), dict(kwargs)))
        if not self.results:
            raise AssertionError("没有为命令准备模拟结果：{}".format(args))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def sample_nodes():
    return [
        {
            "name": "测试 SS",
            "type": "shadowsocks",
            "server": "ss.example.invalid",
            "port": 18443,
            "password": "ss-placeholder-password",
            "method": "aes-256-gcm",
        },
        {
            "name": "测试 AnyTLS",
            "type": "anytls",
            "server": "anytls.example.invalid",
            "port": 28443,
            "password": "anytls-placeholder-password",
            "sni": "tls.example.com",
            "fingerprint": "firefox",
        },
    ]


def sample_config():
    return {
        "log": {"level": "info", "timestamp": True},
        "inbounds": [
            {"type": "mixed", "listen": "127.0.0.1", "listen_port": 18890}
        ],
        "outbounds": [
            {
                "type": "shadowsocks",
                "tag": "target-shadowsocks",
                "server": "ss.example.invalid",
                "server_port": 18443,
                "password": "ss-placeholder-password",
                "method": "aes-256-gcm",
                "detour": "agent-jump",
            },
            {
                "type": "http",
                "tag": "agent-jump",
                "server": "jump.example.invalid",
                "server_port": 8891,
            },
            {"type": "direct", "tag": "direct"},
        ],
        "route": {
            "rules": [{"domain_suffix": ["example.com"], "outbound": "target-shadowsocks"}],
            "final": "target-shadowsocks",
        },
    }


class WebTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.nodes_path = self.directory / "nodes.json"
        self.config_path = self.directory / "config.json"
        self.write_json(self.nodes_path, sample_nodes())
        self.write_json(self.config_path, sample_config())
        self.settings = web.Settings(
            config_path=self.config_path,
            service_name="proxy-chain-test.service",
            sing_box_binary=self.directory / "sing-box",
            nodes_file=self.nodes_path,
            web_listen="127.0.0.1",
            web_port=8910,
        )

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def write_json(path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class NodeParsingTests(WebTestCase):
    def test_parse_and_normalize_nodes(self):
        nodes = web.load_nodes(self.nodes_path)
        self.assertEqual([node["name"] for node in nodes], ["测试 SS", "测试 AnyTLS"])
        self.assertEqual(nodes[1]["fingerprint"], "firefox")
        raw = sample_nodes()
        del raw[1]["fingerprint"]
        self.write_json(self.nodes_path, raw)
        self.assertEqual(web.load_nodes(self.nodes_path)[1]["fingerprint"], "chrome")

    def test_missing_required_fields_are_rejected(self):
        cases = [
            (0, "name"), (0, "server"), (0, "port"),
            (0, "password"), (0, "method"), (1, "sni"),
        ]
        for index, field in cases:
            with self.subTest(field=field):
                raw = sample_nodes()
                del raw[index][field]
                self.write_json(self.nodes_path, raw)
                with self.assertRaises(web.WebError):
                    web.load_nodes(self.nodes_path)

    def test_invalid_types_ports_and_duplicate_names_are_rejected(self):
        invalid_nodes = []
        for node_type in ("vmess", "Shadowsocks", "", None):
            raw = sample_nodes()
            raw[0]["type"] = node_type
            invalid_nodes.append(raw)
        for port in ("18443", 0, 65536, True, None):
            raw = sample_nodes()
            raw[0]["port"] = port
            invalid_nodes.append(raw)
        duplicate = sample_nodes()
        duplicate[1]["name"] = duplicate[0]["name"]
        invalid_nodes.append(duplicate)
        invalid_nodes.append({"name": "不是数组"})
        for raw in invalid_nodes:
            with self.subTest(value=raw if isinstance(raw, dict) else raw[0]):
                self.write_json(self.nodes_path, raw)
                with self.assertRaises(web.WebError):
                    web.load_nodes(self.nodes_path)


class CurrentNodeTests(WebTestCase):
    def test_target_node_tag_has_priority(self):
        config = sample_config()
        config["outbounds"].insert(0, {"type": "shadowsocks", "server": "other.example.invalid", "server_port": 1443})
        config["outbounds"].insert(1, {"type": "anytls", "tag": "target-node", "server": "tagged.example.invalid", "server_port": 2443})
        index, outbound = web.find_node_outbound(config)
        self.assertEqual(index, 1)
        self.assertEqual(outbound["server"], "tagged.example.invalid")

    def test_target_shadowsocks_tag_is_recognized(self):
        index, outbound = web.find_node_outbound(sample_config())
        self.assertEqual(index, 0)
        self.assertEqual(outbound["tag"], "target-shadowsocks")

    def test_fallback_uses_first_supported_type(self):
        config = sample_config()
        config["outbounds"] = [
            {"type": "direct", "tag": "direct"},
            {"type": "anytls", "server": "first.example.invalid", "server_port": 2443},
            {"type": "shadowsocks", "server": "second.example.invalid", "server_port": 1443},
        ]
        index, outbound = web.find_node_outbound(config)
        self.assertEqual(index, 1)
        self.assertEqual(outbound["server"], "first.example.invalid")

    def test_state_matches_candidate_and_reads_proxy_and_service(self):
        runner = FakeRunner([completed(returncode=0)])
        state = web.get_state(self.settings, runner=runner)
        self.assertEqual(state["current"]["name"], "测试 SS")
        self.assertEqual(state["proxy"], {"listen": "127.0.0.1", "port": 18890})
        self.assertTrue(state["service_active"])
        self.assertEqual(state["nodes"], ["测试 SS", "测试 AnyTLS"])
        self.assertEqual(runner.calls[0][0][:3], ["systemctl", "is-active", "--quiet"])


class ReplacementTests(WebTestCase):
    def test_anytls_replacement_preserves_routing_other_outbounds_and_detour(self):
        original = sample_config()
        untouched = copy.deepcopy(original)
        node = sample_nodes()[1]
        replaced = web.replace_node_outbound(original, node)
        self.assertEqual(original, untouched)
        self.assertEqual(replaced["inbounds"], untouched["inbounds"])
        self.assertEqual(replaced["route"], untouched["route"])
        self.assertEqual(replaced["outbounds"][1:], untouched["outbounds"][1:])
        outbound = replaced["outbounds"][0]
        self.assertEqual(outbound["type"], "anytls")
        self.assertEqual(outbound["tag"], "target-shadowsocks")
        self.assertEqual(outbound["server"], "anytls.example.invalid")
        self.assertEqual(outbound["server_port"], 28443)
        self.assertEqual(outbound["password"], "anytls-placeholder-password")
        self.assertEqual(outbound["detour"], "agent-jump")
        self.assertNotIn("method", outbound)
        self.assertEqual(
            outbound["tls"],
            {
                "enabled": True,
                "server_name": "tls.example.com",
                "utls": {"enabled": True, "fingerprint": "firefox"},
            },
        )

    def test_shadowsocks_replacement_keeps_method_and_removes_tls(self):
        original = sample_config()
        original["outbounds"][0] = {
            "type": "anytls",
            "tag": "target-node",
            "server": "old.example.invalid",
            "server_port": 38443,
            "password": "old-placeholder-password",
            "detour": "agent-jump",
            "tls": {"enabled": True, "server_name": "old.example.com"},
        }
        replaced = web.replace_node_outbound(original, sample_nodes()[0])
        outbound = replaced["outbounds"][0]
        self.assertEqual(outbound["tag"], "target-node")
        self.assertEqual(outbound["type"], "shadowsocks")
        self.assertEqual(outbound["method"], "aes-256-gcm")
        self.assertEqual(outbound["detour"], "agent-jump")
        self.assertNotIn("tls", outbound)
        self.assertEqual(replaced["route"], original["route"])

    def test_unknown_node_name_is_rejected_without_running_commands(self):
        runner = FakeRunner()
        with self.assertRaisesRegex(web.WebError, "候选线路不存在"):
            web.switch_node(self.settings, "不存在的线路", runner=runner)
        self.assertEqual(runner.calls, [])


class SwitchWorkflowTests(WebTestCase):
    def test_successful_switch_checks_backs_up_writes_0600_and_restarts(self):
        original = sample_config()
        runner = FakeRunner([completed(), completed()])
        current = web.switch_node(self.settings, "测试 AnyTLS", runner=runner)
        self.assertEqual(current["name"], "测试 AnyTLS")
        written = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(written["outbounds"][0]["type"], "anytls")
        self.assertEqual(written["route"], original["route"])
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        backups = list(self.directory.glob("config.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text(encoding="utf-8")), original)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(runner.calls[0][0][:3], [str(self.settings.sing_box_binary), "check", "-c"])
        self.assertEqual(runner.calls[1][0], ["systemctl", "restart", self.settings.service_name])

    def test_check_failure_does_not_modify_or_back_up_config(self):
        original = self.config_path.read_bytes()
        runner = FakeRunner([completed(returncode=1, stderr="invalid placeholder config")])
        with self.assertRaisesRegex(web.WebError, "未应用新配置"):
            web.switch_node(self.settings, "测试 AnyTLS", runner=runner)
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(list(self.directory.glob("config.json.bak-*")), [])
        self.assertEqual(len(runner.calls), 1)

    def test_restart_failure_restores_original_and_restarts_again(self):
        original = self.config_path.read_bytes()
        runner = FakeRunner([
            completed(),
            completed(returncode=1, stderr="simulated restart failure"),
            completed(),
        ])
        with self.assertRaisesRegex(web.WebError, "已恢复原配置"):
            web.switch_node(self.settings, "测试 AnyTLS", runner=runner)
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(len(runner.calls), 3)
        self.assertEqual(runner.calls[-1][0], ["systemctl", "restart", self.settings.service_name])


class SpeedtestTests(WebTestCase):
    def test_speedtest_uses_explicit_proxy_and_parses_all_metrics(self):
        runner = FakeRunner([
            completed(stdout="204\n0.101\n"),
            completed(stdout="204\n0.102\n"),
            completed(stdout="204\n0.103\n"),
            completed(stdout="200\n25000000\n8.0\n3125000\n"),
        ])
        result = web.run_speedtest(self.settings, runner=runner)
        self.assertTrue(result["success"])
        self.assertEqual(len(result["latency"]), 3)
        self.assertEqual(result["latency"][2]["time_total"], 0.103)
        self.assertEqual(result["download"]["speed_download"], 3125000.0)
        self.assertEqual(len(runner.calls), 4)
        for args, _ in runner.calls:
            self.assertEqual(args[:5], ["curl", "--disable", "--noproxy", "", "-x"])
            self.assertEqual(args[5], "http://127.0.0.1:18890")
        self.assertIn("90", runner.calls[-1][0])

    def test_curl_errors_are_returned_as_structured_results(self):
        runner = FakeRunner([
            OSError("simulated missing curl"),
            OSError("simulated missing curl"),
            OSError("simulated missing curl"),
            OSError("simulated missing curl"),
        ])
        result = web.run_speedtest(self.settings, runner=runner)
        self.assertFalse(result["success"])
        self.assertEqual(len(result["latency"]), 3)
        self.assertTrue(all(item["error"] for item in result["latency"]))
        self.assertFalse(result["download"]["success"])
        self.assertIn("simulated missing curl", result["download"]["error"])


class SettingsTests(unittest.TestCase):
    def test_non_loopback_listen_is_rejected(self):
        for value in ("0.0.0.0", "::", "192.0.2.10", "localhost"):
            with self.subTest(value=value):
                with self.assertRaises(web.WebError):
                    web.load_settings({"WEB_LISTEN": value})

    def test_defaults(self):
        settings = web.load_settings({})
        self.assertEqual(settings.web_listen, "127.0.0.1")
        self.assertEqual(settings.web_port, 8910)
        self.assertEqual(settings.service_name, "proxy-chain.service")
        self.assertEqual(settings.nodes_file, web.REPO_ROOT / "web" / "nodes.json")


if __name__ == "__main__":
    unittest.main()
