#!/usr/bin/env python3
"""Render a sing-box configuration from environment variables."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import unquote, urlsplit


DEFAULTS = {
    "LISTEN_ADDRESS": "127.0.0.1",
    "LISTEN_PORT": "8900",
}
REQUIRED = ("NODE_SERVER", "NODE_PORT", "NODE_PASSWORD", "JUMP_PROXY")
OPTIONAL = (
    "COMPANY_PROXY",
    "NODE_DOMAIN_SUFFIXES",
    "NODE_TYPE",
    "NODE_METHOD",
    "NODE_SNI",
    "NODE_CLIENT_FINGERPRINT",
)
NODE_TYPES = ("shadowsocks", "anytls")
# 设置了 COMPANY_PROXY 时，以下域名后缀走 SS 节点，其余流量走公司代理。
DEFAULT_NODE_DOMAIN_SUFFIXES = (
    "googleapis.com",
    "google.com",
    "google",
    "run.app",
    "gstatic.com",
    "googleusercontent.com",
)


class ConfigError(ValueError):
    """A safe-to-display configuration error."""


def _port(env, name):
    value = env.get(name, "")
    try:
        port = int(value, 10)
    except (TypeError, ValueError):
        raise ConfigError("{} 必须是 1-65535 的整数".format(name))
    if str(value).strip() != str(value) or not 1 <= port <= 65535:
        raise ConfigError("{} 必须是 1-65535 的整数".format(name))
    return port


def _listen_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ConfigError("LISTEN_ADDRESS 必须是有效的本机回环 IP 地址")
    if not address.is_loopback:
        raise ConfigError("LISTEN_ADDRESS 只能使用本机回环 IP 地址")
    return str(address)


def _http_proxy_outbound(value, name, tag):
    if not value or any(char.isspace() for char in value):
        raise ConfigError("{} 不能为空或包含空白字符".format(name))
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ConfigError("{} 格式无效".format(name))
    if parsed.scheme.lower() != "http":
        raise ConfigError("{} 只支持 http scheme".format(name))
    if not parsed.hostname:
        raise ConfigError("{} 必须包含主机名".format(name))
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ConfigError("{} 不能包含路径、查询参数或片段".format(name))
    if port is None:
        port = 80
    if not 1 <= port <= 65535:
        raise ConfigError("{} 端口必须在 1-65535 之间".format(name))

    outbound = {
        "type": "http",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": port,
    }
    if parsed.username is not None:
        username = unquote(parsed.username)
        password = unquote(parsed.password) if parsed.password is not None else None
        if not username:
            raise ConfigError("{} 认证用户名不能为空".format(name))
        outbound["username"] = username
        if password is not None:
            outbound["password"] = password
    return outbound


def _jump_proxy(value):
    return _http_proxy_outbound(value, "JUMP_PROXY", "agent-jump")


def _node_domain_suffixes(value):
    if value is None or not value.strip():
        return list(DEFAULT_NODE_DOMAIN_SUFFIXES)
    suffixes = []
    for item in value.split(","):
        item = item.strip().lower().lstrip(".")
        if not item:
            continue
        if not all(char.isalnum() or char in ".-" for char in item):
            raise ConfigError("NODE_DOMAIN_SUFFIXES 含无效域名后缀 {!r}".format(item))
        if item.startswith("-") or item.endswith("-") or ".." in item:
            raise ConfigError("NODE_DOMAIN_SUFFIXES 含无效域名后缀 {!r}".format(item))
        suffixes.append(item)
    if not suffixes:
        raise ConfigError("NODE_DOMAIN_SUFFIXES 不能为空列表")
    return suffixes


def _node_outbound(values):
    node_type = (values.get("NODE_TYPE") or "shadowsocks").strip().lower()
    if node_type not in NODE_TYPES:
        raise ConfigError("NODE_TYPE 只支持 shadowsocks 或 anytls")
    base = {
        "server": values["NODE_SERVER"],
        "server_port": _port(values, "NODE_PORT"),
        "password": values["NODE_PASSWORD"],
        "detour": "agent-jump",
    }
    if node_type == "anytls":
        sni = (values.get("NODE_SNI") or "").strip()
        if not sni or any(char.isspace() for char in sni) or "/" in sni:
            raise ConfigError("anytls 需要有效的 NODE_SNI（TLS server_name）")
        fingerprint = (values.get("NODE_CLIENT_FINGERPRINT") or "chrome").strip()
        if not fingerprint or any(char.isspace() for char in fingerprint):
            raise ConfigError("NODE_CLIENT_FINGERPRINT 不能为空或包含空白字符")
        return {
            "type": "anytls",
            "tag": "target-node",
            "tls": {
                "enabled": True,
                "server_name": sni,
                "utls": {"enabled": True, "fingerprint": fingerprint},
            },
            **base,
        }
    method = values.get("NODE_METHOD") or ""
    if not method:
        raise ConfigError("缺少必填项 NODE_METHOD")
    if any(char.isspace() for char in method):
        raise ConfigError("NODE_METHOD 不能包含空白字符")
    return {
        "type": "shadowsocks",
        "tag": "target-shadowsocks",
        "method": method,
        **base,
    }


def build_config(env):
    values = dict(DEFAULTS)
    for name in REQUIRED + tuple(DEFAULTS) + OPTIONAL:
        if name in env:
            values[name] = env[name]
    for name in REQUIRED:
        if not values.get(name):
            raise ConfigError("缺少必填项 {}".format(name))

    server = values["NODE_SERVER"]
    if any(char.isspace() for char in server):
        raise ConfigError("NODE_SERVER 不能包含空白字符")
    node_outbound = _node_outbound(values)
    outbounds = [node_outbound, _jump_proxy(values["JUMP_PROXY"])]
    route = {"final": node_outbound["tag"]}

    company_proxy = values.get("COMPANY_PROXY") or ""
    if company_proxy:
        outbounds.append(
            _http_proxy_outbound(company_proxy, "COMPANY_PROXY", "company-proxy")
        )
        route = {
            "rules": [
                {
                    "domain_suffix": _node_domain_suffixes(
                        values.get("NODE_DOMAIN_SUFFIXES")
                    ),
                    "outbound": node_outbound["tag"],
                }
            ],
            "final": "company-proxy",
        }
    elif values.get("NODE_DOMAIN_SUFFIXES"):
        raise ConfigError("NODE_DOMAIN_SUFFIXES 需要同时设置 COMPANY_PROXY")

    return {
        "log": {"level": "info", "timestamp": True},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "local-mixed",
                "listen": _listen_address(values["LISTEN_ADDRESS"]),
                "listen_port": _port(values, "LISTEN_PORT"),
            }
        ],
        "outbounds": outbounds,
        "route": route,
    }


def write_config(path, config):
    destination = Path(path)
    if not destination.parent.is_dir():
        raise ConfigError("配置输出目录不存在")
    fd, temporary = tempfile.mkstemp(
        prefix=".config.json.", dir=str(destination.parent)
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(config, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description="从环境变量生成 sing-box 配置")
    parser.add_argument("output", help="配置输出路径")
    args = parser.parse_args()
    try:
        write_config(args.output, build_config(os.environ))
    except (ConfigError, OSError) as error:
        print("生成配置失败：{}".format(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
