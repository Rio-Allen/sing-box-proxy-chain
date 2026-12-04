#!/usr/bin/env python3
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "render_config.py"
SPEC = importlib.util.spec_from_file_location("render_config", SCRIPT)
render_config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(render_config)


class RenderConfigTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "NODE_SERVER": "node.example.invalid",
            "NODE_PORT": "443",
            "NODE_METHOD": "aes-256-gcm",
            "NODE_PASSWORD": "test-node-password",
            "JUMP_PROXY": "http://jump.example.invalid:8891",
            "LISTEN_PORT": "18890",
        }

    def test_basic_config_and_outbound_order(self):
        config = render_config.build_config(self.env)
        self.assertEqual(config["inbounds"][0]["type"], "mixed")
        self.assertEqual(config["inbounds"][0]["listen"], "127.0.0.1")
        self.assertEqual(config["inbounds"][0]["listen_port"], 18890)
        self.assertEqual(len(config["outbounds"]), 2)
        node, jump = config["outbounds"]
        self.assertEqual(node["type"], "shadowsocks")
        self.assertEqual(node["tag"], "target-shadowsocks")
        self.assertEqual(node["detour"], "agent-jump")
        self.assertEqual(node["server_port"], 443)
        self.assertEqual(jump["type"], "http")
        self.assertEqual(jump["server"], "jump.example.invalid")
        self.assertEqual(jump["server_port"], 8891)
        self.assertEqual(config["route"]["final"], "target-shadowsocks")

    def test_default_jump_port_and_explicit_listen(self):
        self.env["JUMP_PROXY"] = "http://jump.example.invalid"
        self.env["LISTEN_ADDRESS"] = "::1"
        self.env["LISTEN_PORT"] = "1080"
        config = render_config.build_config(self.env)
        self.assertEqual(config["outbounds"][1]["server_port"], 80)
        self.assertEqual(config["inbounds"][0]["listen"], "::1")
        self.assertEqual(config["inbounds"][0]["listen_port"], 1080)

    def test_authenticated_jump_proxy(self):
        self.env["JUMP_PROXY"] = (
            "http://user%40example:p%40ss%2Fword@jump.example.invalid:8891"
        )
        jump = render_config.build_config(self.env)["outbounds"][1]
        self.assertEqual(jump["username"], "user@example")
        self.assertEqual(jump["password"], "p@ss/word")
        self.assertNotIn("username", render_config.build_config(self.env)["outbounds"][0])

    def test_other_sing_box_cipher_is_passed_through(self):
        self.env["NODE_METHOD"] = "chacha20-ietf-poly1305"
        node = render_config.build_config(self.env)["outbounds"][0]
        self.assertEqual(node["method"], "chacha20-ietf-poly1305")

    def test_missing_required_values(self):
        for name in ("NODE_SERVER", "NODE_PORT", "NODE_METHOD", "NODE_PASSWORD", "JUMP_PROXY", "LISTEN_PORT"):
            with self.subTest(name=name):
                env = dict(self.env)
                env[name] = ""
                with self.assertRaises(render_config.ConfigError):
                    render_config.build_config(env)

    def test_invalid_ports(self):
        for name in ("NODE_PORT", "LISTEN_PORT"):
            for value in ("0", "65536", "not-a-port", " 443"):
                with self.subTest(name=name, value=value):
                    env = dict(self.env)
                    env[name] = value
                    with self.assertRaises(render_config.ConfigError):
                        render_config.build_config(env)

    def test_invalid_jump_proxy(self):
        for value in (
            "https://jump.example.invalid:8891",
            "socks5://jump.example.invalid:1080",
            "http:///missing-host",
            "http://jump.example.invalid/path",
        ):
            with self.subTest(value=value):
                env = dict(self.env)
                env["JUMP_PROXY"] = value
                with self.assertRaises(render_config.ConfigError):
                    render_config.build_config(env)

    def test_non_loopback_listen_is_rejected(self):
        self.env["LISTEN_ADDRESS"] = "0.0.0.0"
        with self.assertRaises(render_config.ConfigError):
            render_config.build_config(self.env)

    def test_output_is_json_and_mode_0600_after_replace(self):
        config = render_config.build_config(self.env)
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "config.json"
            destination.write_text("old", encoding="utf-8")
            os.chmod(destination, 0o644)
            render_config.write_config(destination, config)
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
            self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), config)

    def test_split_routing_with_default_google_domains(self):
        self.env["COMPANY_PROXY"] = "http://user:pass@proxy.example.invalid:8128"
        config = render_config.build_config(self.env)
        self.assertEqual(len(config["outbounds"]), 3)
        company = config["outbounds"][2]
        self.assertEqual(company["type"], "http")
        self.assertEqual(company["tag"], "company-proxy")
        self.assertEqual(company["server"], "proxy.example.invalid")
        self.assertEqual(company["server_port"], 8128)
        self.assertEqual(company["username"], "user")
        self.assertEqual(company["password"], "pass")
        self.assertEqual(config["route"]["final"], "company-proxy")
        rules = config["route"]["rules"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["outbound"], "target-shadowsocks")
        self.assertEqual(
            rules[0]["domain_suffix"],
            list(render_config.DEFAULT_NODE_DOMAIN_SUFFIXES),
        )
        self.assertIn("googleapis.com", rules[0]["domain_suffix"])
        self.assertIn("google", rules[0]["domain_suffix"])

    def test_split_routing_with_custom_domains(self):
        self.env["COMPANY_PROXY"] = "http://proxy.example.invalid:3128"
        self.env["NODE_DOMAIN_SUFFIXES"] = " Example.COM , .Foo-Bar.org "
        config = render_config.build_config(self.env)
        self.assertEqual(
            config["route"]["rules"][0]["domain_suffix"],
            ["example.com", "foo-bar.org"],
        )
        company = config["outbounds"][2]
        self.assertEqual(company["server_port"], 3128)
        self.assertNotIn("username", company)

    def test_no_split_routing_without_company_proxy(self):
        config = render_config.build_config(self.env)
        self.assertEqual(config["route"], {"final": "target-shadowsocks"})
        self.assertNotIn("rules", config["route"])

    def test_domain_suffixes_require_company_proxy(self):
        self.env["NODE_DOMAIN_SUFFIXES"] = "googleapis.com"
        with self.assertRaises(render_config.ConfigError):
            render_config.build_config(self.env)

    def test_invalid_company_proxy(self):
        for value in (
            "https://proxy.example.invalid:3128",
            "http://proxy.example.invalid/path",
            "socks5://proxy.example.invalid:1080",
        ):
            with self.subTest(value=value):
                env = dict(self.env)
                env["COMPANY_PROXY"] = value
                with self.assertRaises(render_config.ConfigError):
                    render_config.build_config(env)

    def test_invalid_domain_suffixes(self):
        for value in ("bad domain.com", "http://x.com", "foo..bar", "-bad.com", " , "):
            with self.subTest(value=value):
                env = dict(self.env)
                env["COMPANY_PROXY"] = "http://proxy.example.invalid:3128"
                env["NODE_DOMAIN_SUFFIXES"] = value
                with self.assertRaises(render_config.ConfigError):
                    render_config.build_config(env)

    def _anytls_env(self):
        env = dict(self.env)
        del env["NODE_METHOD"]
        env["NODE_TYPE"] = "anytls"
        env["NODE_SNI"] = "sni.example.invalid"
        return env

    def test_anytls_node_outbound(self):
        config = render_config.build_config(self._anytls_env())
        node = config["outbounds"][0]
        self.assertEqual(node["type"], "anytls")
        self.assertEqual(node["tag"], "target-node")
        self.assertEqual(node["server"], "node.example.invalid")
        self.assertEqual(node["server_port"], 443)
        self.assertEqual(node["password"], "test-node-password")
        self.assertEqual(node["detour"], "agent-jump")
        self.assertNotIn("method", node)
        self.assertEqual(
            node["tls"],
            {
                "enabled": True,
                "server_name": "sni.example.invalid",
                "utls": {"enabled": True, "fingerprint": "chrome"},
            },
        )
        self.assertEqual(config["route"]["final"], "target-node")

    def test_anytls_split_routing_references_target_node(self):
        env = self._anytls_env()
        env["COMPANY_PROXY"] = "http://proxy.example.invalid:3128"
        config = render_config.build_config(env)
        self.assertEqual(config["route"]["rules"][0]["outbound"], "target-node")
        self.assertEqual(config["route"]["final"], "company-proxy")

    def test_anytls_requires_sni(self):
        env = self._anytls_env()
        env["NODE_SNI"] = ""
        with self.assertRaises(render_config.ConfigError):
            render_config.build_config(env)

    def test_anytls_custom_fingerprint(self):
        env = self._anytls_env()
        env["NODE_CLIENT_FINGERPRINT"] = "firefox"
        node = render_config.build_config(env)["outbounds"][0]
        self.assertEqual(node["tls"]["utls"]["fingerprint"], "firefox")

    def test_invalid_node_type(self):
        self.env["NODE_TYPE"] = "vmess"
        with self.assertRaises(render_config.ConfigError):
            render_config.build_config(self.env)

    def test_explicit_shadowsocks_matches_default(self):
        explicit = dict(self.env)
        explicit["NODE_TYPE"] = "shadowsocks"
        self.assertEqual(
            render_config.build_config(explicit),
            render_config.build_config(self.env),
        )


if __name__ == "__main__":
    unittest.main()
