#!/usr/bin/env python3
"""代理链可视化网页：仅使用 Python 标准库，且只监听本机回环地址。"""

import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit


REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"
NODE_TYPES = ("shadowsocks", "anytls")
NODE_TAGS = ("target-node", "target-shadowsocks")
MAX_BODY_BYTES = 16384


class WebError(ValueError):
    """可安全返回给网页的操作错误。"""


@dataclass(frozen=True)
class Settings:
    config_path: Path
    service_name: str
    sing_box_binary: Path
    nodes_file: Path
    web_listen: str
    web_port: int


def _parse_port(value, label):
    if isinstance(value, bool):
        raise WebError("{}必须是 1-65535 的整数".format(label))
    try:
        port = int(value, 10)
    except (TypeError, ValueError):
        raise WebError("{}必须是 1-65535 的整数".format(label))
    if str(value).strip() != str(value) or not 1 <= port <= 65535:
        raise WebError("{}必须是 1-65535 的整数".format(label))
    return port


def load_settings(env=None):
    """读取环境变量；回环之外的监听地址直接拒绝。"""
    env = os.environ if env is None else env
    listen = env.get("WEB_LISTEN", "127.0.0.1")
    try:
        address = ipaddress.ip_address(listen)
    except ValueError:
        raise WebError("WEB_LISTEN 必须是有效的回环 IP 地址")
    if not address.is_loopback:
        raise WebError("WEB_LISTEN 只允许本机回环 IP 地址")
    service_name = env.get("SERVICE_NAME", "proxy-chain.service")
    if not service_name.strip():
        raise WebError("SERVICE_NAME 不能为空")
    nodes_value = env.get("NODES_FILE")
    nodes_file = Path(nodes_value).expanduser() if nodes_value else REPO_ROOT / "web" / "nodes.json"
    return Settings(
        config_path=Path(env.get("CONFIG_PATH", "/opt/sing-box-proxy-chain/config.json")).expanduser(),
        service_name=service_name,
        sing_box_binary=Path(env.get("SING_BOX_BINARY", "/opt/sing-box-proxy-chain/sing-box")).expanduser(),
        nodes_file=nodes_file,
        web_listen=str(address),
        web_port=_parse_port(env.get("WEB_PORT", "8910"), "WEB_PORT "),
    )


def _read_json(path, label):
    try:
        with Path(path).open("r", encoding="utf-8") as source:
            return json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise WebError("{}读取失败：{}".format(label, error))


def load_config(path):
    config = _read_json(path, "sing-box 配置")
    if not isinstance(config, dict):
        raise WebError("sing-box 配置必须是 JSON 对象")
    return config


def _node_text(node, key, index, required=True, default=None):
    value = node.get(key, default)
    if value is None and not required and default is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise WebError("第 {} 条线路的 {} 必须是非空字符串".format(index, key))
    return value


def load_nodes(path):
    """读取并规范化候选线路，避免把额外字段写入 sing-box 配置。"""
    raw = _read_json(path, "候选线路文件")
    if not isinstance(raw, list):
        raise WebError("候选线路文件必须是 JSON 数组")
    nodes = []
    names = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise WebError("第 {} 条线路必须是 JSON 对象".format(index))
        name = _node_text(item, "name", index)
        if name in names:
            raise WebError("线路名称重复：{}".format(name))
        names.add(name)
        node_type = _node_text(item, "type", index)
        if node_type not in NODE_TYPES:
            raise WebError("第 {} 条线路的 type 只支持 shadowsocks 或 anytls".format(index))
        port = item.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise WebError("第 {} 条线路的 port 必须是 1-65535 的整数".format(index))
        node = {
            "name": name,
            "type": node_type,
            "server": _node_text(item, "server", index),
            "port": port,
            "password": _node_text(item, "password", index),
        }
        if node_type == "shadowsocks":
            node["method"] = _node_text(item, "method", index)
        else:
            node["sni"] = _node_text(item, "sni", index)
            node["fingerprint"] = _node_text(
                item, "fingerprint", index, required=False, default="chrome"
            )
        nodes.append(node)
    return nodes


def find_node_outbound(config):
    """返回 (下标, outbound)，优先识别约定 tag，再按协议回退。"""
    outbounds = config.get("outbounds")
    if not isinstance(outbounds, list):
        raise WebError("sing-box 配置缺少 outbounds 数组")
    for index, outbound in enumerate(outbounds):
        if isinstance(outbound, dict) and outbound.get("tag") in NODE_TAGS:
            return index, outbound
    for index, outbound in enumerate(outbounds):
        if isinstance(outbound, dict) and outbound.get("type") in NODE_TYPES:
            return index, outbound
    raise WebError("找不到 Shadowsocks 或 AnyTLS 节点 outbound")


def _same_node(outbound, node):
    if (
        outbound.get("type") != node["type"]
        or outbound.get("server") != node["server"]
        or outbound.get("server_port") != node["port"]
        or outbound.get("password") != node["password"]
    ):
        return False
    if node["type"] == "shadowsocks":
        return outbound.get("method") == node["method"]
    tls = outbound.get("tls")
    if not isinstance(tls, dict) or tls.get("server_name") != node["sni"]:
        return False
    utls = tls.get("utls")
    fingerprint = utls.get("fingerprint") if isinstance(utls, dict) else None
    return fingerprint in (None, node["fingerprint"])


def current_node(config, nodes=()):
    _, outbound = find_node_outbound(config)
    node_type = outbound.get("type")
    if node_type not in NODE_TYPES:
        raise WebError("当前节点 outbound 类型无法识别")
    server = outbound.get("server")
    port = outbound.get("server_port")
    if not isinstance(server, str) or isinstance(port, bool) or not isinstance(port, int):
        raise WebError("当前节点 outbound 缺少有效的 server/server_port")
    name = next((node["name"] for node in nodes if _same_node(outbound, node)), None)
    return {
        "name": name or outbound.get("tag") or "未命名线路",
        "server": server,
        "port": port,
        "type": node_type,
    }


def proxy_address(config):
    inbounds = config.get("inbounds")
    if not isinstance(inbounds, list) or not inbounds or not isinstance(inbounds[0], dict):
        raise WebError("sing-box 配置缺少有效的 inbounds[0]")
    inbound = inbounds[0]
    listen = inbound.get("listen")
    if not isinstance(listen, str) or not listen:
        raise WebError("inbounds[0] 缺少 listen")
    port = inbound.get("listen_port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise WebError("inbounds[0] 缺少有效的 listen_port")
    host = "[{}]".format(listen) if ":" in listen else listen
    return "http://{}:{}".format(host, port)


def build_replacement_outbound(node, current):
    """构造新节点；保留原 tag 和 detour，确保 route 无需改动。"""
    tag = current.get("tag")
    if tag is None:
        tag = "target-node" if node["type"] == "anytls" else "target-shadowsocks"
    outbound = {
        "type": node["type"],
        "tag": tag,
        "server": node["server"],
        "server_port": node["port"],
        "password": node["password"],
    }
    if "detour" in current:
        outbound["detour"] = copy.deepcopy(current["detour"])
    if node["type"] == "shadowsocks":
        outbound["method"] = node["method"]
    else:
        outbound["tls"] = {
            "enabled": True,
            "server_name": node["sni"],
            "utls": {"enabled": True, "fingerprint": node["fingerprint"]},
        }
    return outbound


def replace_node_outbound(config, node):
    replaced = copy.deepcopy(config)
    index, current = find_node_outbound(replaced)
    replaced["outbounds"][index] = build_replacement_outbound(node, current)
    return replaced


def service_active(settings, runner=None):
    run = subprocess.run if runner is None else runner
    try:
        result = run(
            ["systemctl", "is-active", "--quiet", settings.service_name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def get_state(settings, runner=None):
    nodes = load_nodes(settings.nodes_file)
    config = load_config(settings.config_path)
    proxy_address(config)
    inbound = config["inbounds"][0]
    return {
        "current": current_node(config, nodes),
        "proxy": {"listen": inbound["listen"], "port": inbound["listen_port"]},
        "service_active": service_active(settings, runner=runner),
        "nodes": [node["name"] for node in nodes],
    }


def _temporary_config(path, config):
    fd, temporary = tempfile.mkstemp(prefix=".{}.".format(path.name), dir=str(path.parent))
    temporary_path = Path(temporary)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(config, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temporary_path.unlink(missing_ok=True)
        raise
    return temporary_path


def _backup_config(path):
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name("{}.bak-{}".format(path.name, timestamp))
    try:
        with path.open("rb") as source:
            fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as destination:
                    destination.write(source.read())
                    destination.flush()
                    os.fsync(destination.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
    except OSError as error:
        backup.unlink(missing_ok=True)
        raise WebError("备份原配置失败：{}".format(error))
    return backup


def _restore_config(path, backup):
    temporary = None
    try:
        content = backup.read_bytes()
        fd, temporary_name = tempfile.mkstemp(
            prefix=".{}.rollback.".format(path.name), dir=str(path.parent)
        )
        temporary = Path(temporary_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(str(temporary), str(path))
    except OSError as error:
        raise WebError("恢复原配置失败：{}".format(error))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _command_error(result, prefix):
    detail = (result.stderr or result.stdout or "").strip()
    if len(detail) > 2000:
        detail = detail[-2000:]
    return WebError("{}（退出码 {}）{}".format(prefix, result.returncode, "：{}".format(detail) if detail else ""))


def _check_config(settings, candidate, runner):
    try:
        result = runner(
            [str(settings.sing_box_binary), "check", "-c", str(candidate)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise WebError("sing-box check 超时，未应用新配置")
    except OSError as error:
        raise WebError("无法执行 sing-box check：{}".format(error))
    if result.returncode != 0:
        raise _command_error(result, "sing-box check 失败，未应用新配置")


def _restart_service(settings, runner):
    try:
        result = runner(
            ["systemctl", "restart", settings.service_name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise WebError("systemctl restart 超时")
    except OSError as error:
        raise WebError("无法执行 systemctl restart：{}".format(error))
    if result.returncode != 0:
        raise _command_error(result, "systemctl restart 失败")


def switch_node(settings, name, runner=None):
    """校验并原子切换节点；重启失败时恢复原配置并再次重启。"""
    if not isinstance(name, str):
        raise WebError("线路名称必须是字符串")
    nodes = load_nodes(settings.nodes_file)
    node = next((item for item in nodes if item["name"] == name), None)
    if node is None:
        raise WebError("候选线路不存在：{}".format(name))
    config = load_config(settings.config_path)
    replaced = replace_node_outbound(config, node)
    run = subprocess.run if runner is None else runner
    temporary = None
    try:
        try:
            temporary = _temporary_config(settings.config_path, replaced)
            _check_config(settings, temporary, run)
            backup = _backup_config(settings.config_path)
            os.replace(str(temporary), str(settings.config_path))
        except WebError:
            raise
        except OSError as error:
            raise WebError("写入新配置失败：{}".format(error))
        try:
            _restart_service(settings, run)
        except WebError as restart_error:
            try:
                _restore_config(settings.config_path, backup)
                _restart_service(settings, run)
            except WebError as rollback_error:
                raise WebError("{}；回滚也未完成：{}".format(restart_error, rollback_error))
            raise WebError("{}；已恢复原配置并重启服务".format(restart_error))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return current_node(replaced, nodes)


def _integer(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _curl_metrics(proxy, url, fields, max_time, runner):
    write_out = "".join("%{{{}}}\n".format(field) for field in fields)
    args = [
        "curl", "--disable", "--noproxy", "", "-x", proxy,
        "--silent", "--show-error", "--output", os.devnull,
        "--request", "GET", "--connect-timeout", "10",
        "--max-time", str(max_time), "--write-out", write_out, url,
    ]
    try:
        result = runner(
            args,
            capture_output=True,
            text=True,
            timeout=max_time + 15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {}, "curl 执行超时"
    except OSError as error:
        return {}, "无法执行 curl：{}".format(error)
    lines = (result.stdout or "").strip().splitlines()
    metrics = {field: lines[index] if index < len(lines) else None for index, field in enumerate(fields)}
    error = (result.stderr or "").strip() if result.returncode != 0 else ""
    if len(error) > 2000:
        error = error[-2000:]
    if result.returncode != 0 and not error:
        error = "curl 退出码 {}".format(result.returncode)
    return metrics, error


def run_speedtest(settings, runner=None):
    """经配置中的本机代理执行三次延迟探测和一次下载测速。"""
    run = subprocess.run if runner is None else runner
    try:
        proxy = proxy_address(load_config(settings.config_path))
    except WebError as error:
        return {"success": False, "error": str(error), "latency": [], "download": None}

    latency = []
    for attempt in range(1, 4):
        metrics, error = _curl_metrics(
            proxy,
            "https://www.gstatic.com/generate_204",
            ("http_code", "time_total"),
            20,
            run,
        )
        code = _integer(metrics.get("http_code"))
        if not error and code != 204:
            error = "HTTP 状态码为 {}，预期 204".format(code if code is not None else "未知")
        latency.append({
            "attempt": attempt,
            "http_code": code,
            "time_total": _number(metrics.get("time_total")),
            "success": not error,
            "error": error or None,
        })

    metrics, error = _curl_metrics(
        proxy,
        "https://speed.cloudflare.com/__down?bytes=25000000",
        ("http_code", "size_download", "time_total", "speed_download"),
        90,
        run,
    )
    code = _integer(metrics.get("http_code"))
    if not error and code != 200:
        error = "HTTP 状态码为 {}，预期 200".format(code if code is not None else "未知")
    download = {
        "http_code": code,
        "size_download": _integer(metrics.get("size_download")),
        "time_total": _number(metrics.get("time_total")),
        "speed_download": _number(metrics.get("speed_download")),
        "success": not error,
        "error": error or None,
    }
    return {
        "success": all(item["success"] for item in latency) and download["success"],
        "latency": latency,
        "download": download,
    }


class WebApplication:
    def __init__(self, settings):
        self.settings = settings
        self.switch_lock = threading.Lock()

    def switch(self, name):
        with self.switch_lock:
            return switch_node(self.settings, name)


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "ProxyChainWeb/1.0"

    def _headers(self, content_type, length):
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
        )

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._headers("application/json; charset=utf-8", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise WebError("请求体必须使用 application/json")
        try:
            length = int(self.headers.get("Content-Length", ""), 10)
        except ValueError:
            raise WebError("缺少有效的 Content-Length")
        if length <= 0 or length > MAX_BODY_BYTES:
            raise WebError("请求体大小无效")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise WebError("请求体不是有效 JSON：{}".format(error))
        if not isinstance(payload, dict):
            raise WebError("请求体必须是 JSON 对象")
        return payload

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == "/api/state":
                self._json(200, get_state(self.server.app.settings))
                return
            if path in ("/", "/index.html"):
                body = INDEX_PATH.read_bytes()
                self.send_response(200)
                self._headers("text/html; charset=utf-8", len(body))
                self.end_headers()
                self.wfile.write(body)
                return
            self._json(404, {"error": "页面不存在"})
        except WebError as error:
            self._json(400, {"error": str(error)})
        except Exception as error:
            self._json(500, {"error": "服务器内部错误：{}".format(error)})

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            if path == "/api/switch":
                payload = self._read_json()
                current = self.server.app.switch(payload.get("name"))
                self._json(200, {"success": True, "current": current})
                return
            if path == "/api/speedtest":
                self._json(200, run_speedtest(self.server.app.settings))
                return
            self._json(404, {"error": "接口不存在"})
        except WebError as error:
            self._json(400, {"success": False, "error": str(error)})
        except Exception as error:
            self._json(500, {"success": False, "error": "服务器内部错误：{}".format(error)})


class LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


class LoopbackHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True


def create_server(settings):
    server_class = LoopbackHTTPServerV6 if ":" in settings.web_listen else LoopbackHTTPServer
    server = server_class((settings.web_listen, settings.web_port), RequestHandler)
    server.app = WebApplication(settings)
    return server


def main():
    try:
        settings = load_settings()
        server = create_server(settings)
    except (WebError, OSError) as error:
        print("启动失败：{}".format(error), file=sys.stderr)
        return 1
    host = "[{}]".format(settings.web_listen) if ":" in settings.web_listen else settings.web_listen
    print("代理链管理：http://{}:{}/".format(host, settings.web_port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
