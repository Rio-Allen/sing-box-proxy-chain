# sing-box-proxy-chain

用官方 sing-box 在本机提供 HTTP 与 SOCKS5 代理，经 HTTP CONNECT 跳板连接 Shadowsocks 或 AnyTLS 节点。仅监听本机回环地址，监听端口由 `LISTEN_PORT` 指定（无默认值，必填，请自选未占用端口）。

## 架构

```text
本机应用
   |  HTTP / SOCKS5
   v
127.0.0.1:<LISTEN_PORT>  sing-box mixed inbound
   |
   |  HTTP CONNECT
   v
HTTP 跳板（必填，你的内网 HTTP CONNECT 代理）
   |
   |  Shadowsocks（加密方式可配置）
   v
任意 Shadowsocks 节点（由安装者提供）
   |
   v
外网
```

链路配置为节点 outbound 经 `detour=agent-jump` 出站，`route.final` 指向节点。Shadowsocks 的 outbound tag 为 `target-shadowsocks`，AnyTLS 为 `target-node`。

## 节点协议

`NODE_TYPE` 支持两种协议：

| `NODE_TYPE` | 必填项 | 可选项 | 说明 |
| --- | --- | --- | --- |
| `shadowsocks`（默认） | `NODE_SERVER`、`NODE_PORT`、`NODE_METHOD`、`NODE_PASSWORD` | — | 加密方式支持 `aes-256-gcm`、`chacha20-ietf-poly1305` 等 |
| `anytls` | `NODE_SERVER`、`NODE_PORT`、`NODE_SNI`、`NODE_PASSWORD` | `NODE_CLIENT_FINGERPRINT`（默认 `chrome`） | 无需 `NODE_METHOD`；`NODE_SNI` 取订阅中的 `sni` 字段 |

AnyTLS 示例（订阅中 `type: anytls` 的节点）：

```bash
NODE_TYPE=anytls
NODE_SERVER=your-node.example.invalid
NODE_PORT=8443
NODE_PASSWORD=your-node-password
NODE_SNI=your-sni.example.com
```

## 可选：域名分流（Google 走节点，其余走公司代理）

设置 `COMPANY_PROXY` 后启用分流：命中 `NODE_DOMAIN_SUFFIXES` 的域名走 SS 节点，其余流量走公司代理。适合"只有特定工具（如 agy 调 Google API）需要走境外节点，日常流量仍走公司代理"的场景。

```text
本机应用 --> 127.0.0.1:<LISTEN_PORT> sing-box
                |
                |-- 命中 NODE_DOMAIN_SUFFIXES --> target-shadowsocks（经 agent-jump）--> 外网
                |
                |-- 其余域名（route.final）-------> company-proxy（公司 HTTP 代理）--> 外网
```

```bash
COMPANY_PROXY=http://user:password@proxy.example.com:3128
# 可选，逗号分隔；缺省为 Google 系列表：
# NODE_DOMAIN_SUFFIXES=googleapis.com,google.com,google,run.app,gstatic.com,googleusercontent.com
```

`COMPANY_PROXY` 与 `JUMP_PROXY` 使用相同的 URL 规则（仅 http、可带认证）。`NODE_DOMAIN_SUFFIXES` 必须搭配 `COMPANY_PROXY` 使用，单独设置会报错。缺省域名列表覆盖 `googleapis.com`、`google.com`、`.google` 顶级域（如 `antigravity.google`）、`run.app`、`gstatic.com`、`googleusercontent.com`。

## 快速安装

前置条件：Linux x86_64 或 aarch64、root、Python 3、curl、systemd；跳板能够访问 GitHub，节点信息已准备完毕。

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env，填写 NODE_SERVER、NODE_PORT、NODE_METHOD、NODE_PASSWORD
sudo ./install.sh
```

`.env` 使用简单的 `KEY=VALUE` 格式，支持整行注释和可选的成对单双引号；不执行其中的 shell 代码。已存在的环境变量优先于 `.env`。也可不使用 `.env`，直接在执行前导出所需变量。

必填项：

- `NODE_SERVER`、`NODE_PORT`、`NODE_PASSWORD` 为两种协议共用，`JUMP_PROXY`（HTTP 跳板）与 `LISTEN_PORT`（本机监听端口）无默认值、必填；`shadowsocks` 另需 `NODE_METHOD`，`anytls` 另需 `NODE_SNI`（见上方"节点协议"）
- `NODE_METHOD` 支持 sing-box 可用的 Shadowsocks 加密方式，例如 `aes-256-gcm`、`chacha20-ietf-poly1305`；安装时由 `sing-box check` 校验

默认值：

| 变量 | 默认值 |
| --- | --- |
| `LISTEN_ADDRESS` | `127.0.0.1` |
| `SING_BOX_VERSION` | `1.14.6` |
| `INSTALL_DIR` | `/opt/sing-box-proxy-chain` |

跳板仅支持 `http` scheme，可使用 `http://user:password@host:port`；用户信息中的特殊字符应按 URL 规则编码。监听地址仅接受 `127.0.0.1`、`::1` 等回环 IP，避免把无认证入口暴露给其他机器。

正式安装会从官方 GitHub release 下载对应架构的 tar.gz，检查全部成员的路径与链接类型，只解包并安装其中的 `sing-box` 二进制。安装前执行 `sing-box check`，随后写入 `/etc/systemd/system/proxy-chain.service`，将服务设为开机自启并重启，使新配置立即生效。

## 安全测试（DRY_RUN）

`DRY_RUN=1` 仍在独立临时目录中完成下载、解包、配置生成与 `sing-box check`，但不会写 `/opt`、不会写 `/etc/systemd/system`，也不会执行 `systemctl`。临时目录在退出时删除。

```bash
sudo DRY_RUN=1 ./install.sh
```

离线或避免重复下载时，可指定已有官方二进制。此路径同样生成配置并执行 `sing-box check`：

```bash
sudo DRY_RUN=1 SING_BOX_BINARY=/absolute/path/to/sing-box ./install.sh
```

`SING_BOX_BINARY` 只允许与 `DRY_RUN=1` 一起使用。

## 验证代理

以下命令绕过环境中的 `NO_PROXY` 设置，分别验证 HTTP 和 SOCKS5 入口；正常应返回 `204`：

```bash
curl --noproxy "" -x http://127.0.0.1:<LISTEN_PORT> \
  -o /dev/null -w '%{http_code}\n' https://www.gstatic.com/generate_204

curl --noproxy "" --proxy socks5h://127.0.0.1:<LISTEN_PORT> \
  -o /dev/null -w '%{http_code}\n' https://www.gstatic.com/generate_204
```

## systemd 管理

```bash
sudo systemctl status proxy-chain.service
sudo systemctl restart proxy-chain.service
sudo journalctl -u proxy-chain.service
```

修改 `.env` 后重新运行 `sudo ./install.sh` 会重新校验并安装配置，然后自动重启服务。

服务单元包含 `Restart=on-failure`、`NoNewPrivileges`、`PrivateTmp`、`PrivateDevices`、`ProtectSystem=strict`、`ProtectHome` 和 `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK`。

## 安全说明

- 仅监听本机回环地址；不要为了共享入口直接改成 `0.0.0.0` 或 `::`。
- `.env`、真实 `config.json`、`bin/`、日志和 Python 缓存均被 `.gitignore` 排除；二进制不进入源码库。
- `.env` 与安装后的 `config.json` 权限应为 `0600`。配置通过安全替换写入，节点密码不作为 Python 命令行参数传递。
- 安装脚本默认不启用 shell xtrace，日志不打印节点密码或带认证信息的跳板 URL。
- 下载只通过配置的 HTTP 跳板进行；发行包拒绝绝对路径、`..`、符号链接、硬链接及非普通文件/目录成员。

## 离线单元测试

测试仅使用 Python 标准库，不联网、不要求 root：

```bash
bash -n install.sh
python3 -I -m unittest discover -s tests -v
```
