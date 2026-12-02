#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
ENV_FILE="${SCRIPT_DIR}/.env"

log() {
    printf '[proxy-chain] %s\n' "$*"
}

fail() {
    printf '[proxy-chain] 错误：%s\n' "$*" >&2
    exit 1
}

load_env_file() {
    local file="$1" line key value
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*$ ]] && continue
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        if [[ ! "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
            fail ".env 存在无法解析的行"
        fi
        key="${BASH_REMATCH[2]}"
        value="${BASH_REMATCH[3]}"
        case "$key" in
            NODE_SERVER|NODE_PORT|NODE_METHOD|NODE_PASSWORD|JUMP_PROXY|LISTEN_ADDRESS|LISTEN_PORT|SING_BOX_VERSION|INSTALL_DIR|DRY_RUN|SING_BOX_BINARY|COMPANY_PROXY|NODE_DOMAIN_SUFFIXES|NODE_TYPE|NODE_SNI|NODE_CLIENT_FINGERPRINT) ;;
            *) fail ".env 包含不支持的变量 ${key}" ;;
        esac
        # 已存在的环境变量优先于 .env。
        [[ -v "$key" ]] && continue
        if [[ ${#value} -ge 2 && "$value" == \"*\" && "$value" == *\" ]]; then
            value="${value:1:${#value}-2}"
        elif [[ ${#value} -ge 2 && "$value" == \'*\' && "$value" == *\' ]]; then
            value="${value:1:${#value}-2}"
        fi
        printf -v "$key" '%s' "$value"
        export "$key"
    done < "$file"
}

[[ "$EUID" -eq 0 ]] || fail "请使用 root 执行（sudo ./install.sh）"
[[ -f "$ENV_FILE" ]] && load_env_file "$ENV_FILE"

NODE_SERVER="${NODE_SERVER:-}"
NODE_PORT="${NODE_PORT:-}"
NODE_METHOD="${NODE_METHOD:-}"
NODE_PASSWORD="${NODE_PASSWORD:-}"
JUMP_PROXY="${JUMP_PROXY:-}"
LISTEN_ADDRESS="${LISTEN_ADDRESS:-127.0.0.1}"
LISTEN_PORT="${LISTEN_PORT:-8900}"
SING_BOX_VERSION="${SING_BOX_VERSION:-1.14.6}"
INSTALL_DIR="${INSTALL_DIR:-/opt/sing-box-proxy-chain}"
DRY_RUN="${DRY_RUN:-0}"
SING_BOX_BINARY="${SING_BOX_BINARY:-}"
export NODE_SERVER NODE_PORT NODE_METHOD NODE_PASSWORD JUMP_PROXY LISTEN_ADDRESS LISTEN_PORT

[[ "$DRY_RUN" == "0" || "$DRY_RUN" == "1" ]] || fail "DRY_RUN 只能为 0 或 1"
[[ "$SING_BOX_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "SING_BOX_VERSION 格式应为 x.y.z"
[[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || fail "INSTALL_DIR 只能是不含空白字符的绝对路径"
[[ "$INSTALL_DIR" != "/" && ! "$INSTALL_DIR" =~ (^|/)\.\.(/|$) ]] || fail "INSTALL_DIR 路径不安全"
if [[ "$DRY_RUN" == "0" && -n "$SING_BOX_BINARY" ]]; then
    fail "SING_BOX_BINARY 仅允许在 DRY_RUN=1 时使用"
fi

for command_name in python3 curl; do
    command -v "$command_name" >/dev/null 2>&1 || fail "缺少命令 ${command_name}"
done
if [[ "$DRY_RUN" == "0" ]]; then
    for command_name in install systemctl; do
        command -v "$command_name" >/dev/null 2>&1 || fail "缺少命令 ${command_name}"
    done
fi

case "$(uname -m)" in
    x86_64) RELEASE_ARCH="amd64" ;;
    aarch64|arm64) RELEASE_ARCH="arm64" ;;
    *) fail "仅支持 linux x86_64/aarch64" ;;
esac

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sing-box-proxy-chain.XXXXXXXX")"
cleanup() {
    rm -rf -- "$WORK_DIR"
}
trap cleanup EXIT INT TERM

BINARY="${WORK_DIR}/sing-box"
CONFIG="${WORK_DIR}/config.json"
EXPECTED_MEMBER="sing-box-${SING_BOX_VERSION}-linux-${RELEASE_ARCH}/sing-box"

log "生成配置"
python3 -I "${SCRIPT_DIR}/scripts/render_config.py" "$CONFIG"

if [[ -n "$SING_BOX_BINARY" ]]; then
    [[ -f "$SING_BOX_BINARY" ]] || fail "SING_BOX_BINARY 不是有效文件"
    cp -- "$SING_BOX_BINARY" "$BINARY"
    chmod 0700 "$BINARY"
    log "使用指定二进制，跳过下载"
else
    ARCHIVE="${WORK_DIR}/sing-box.tar.gz"
    RELEASE_URL="https://github.com/SagerNet/sing-box/releases/download/v${SING_BOX_VERSION}/${EXPECTED_MEMBER%/sing-box}.tar.gz"
    log "通过 HTTP 跳板下载 sing-box v${SING_BOX_VERSION} (${RELEASE_ARCH})"
    HTTPS_PROXY="$JUMP_PROXY" https_proxy="$JUMP_PROXY" \
    HTTP_PROXY="$JUMP_PROXY" http_proxy="$JUMP_PROXY" \
    NO_PROXY= no_proxy= \
        curl --disable --fail --location --silent --show-error \
        --proto '=https' --proto-redir '=https' \
        --connect-timeout 20 --max-time 300 --retry 3 \
        --output "$ARCHIVE" "$RELEASE_URL"
    log "校验发行包并解压 sing-box 二进制"
    python3 -I "${SCRIPT_DIR}/scripts/extract_sing_box.py" \
        "$ARCHIVE" "$BINARY" "$EXPECTED_MEMBER"
fi

log "执行 sing-box check"
"$BINARY" check -c "$CONFIG"

if [[ "$DRY_RUN" == "1" ]]; then
    log "DRY_RUN 完成：配置生成与 sing-box check 成功，未修改系统"
    exit 0
fi

log "安装二进制与 0600 配置到 ${INSTALL_DIR}"
install -d -m 0755 "$INSTALL_DIR"
install -m 0755 "$BINARY" "${INSTALL_DIR}/sing-box"
install -m 0600 "$CONFIG" "${INSTALL_DIR}/config.json"

UNIT_FILE="${WORK_DIR}/proxy-chain.service"
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Generic HTTP to Shadowsocks proxy chain (sing-box)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
ExecStart=${INSTALL_DIR}/sing-box run -c ${INSTALL_DIR}/config.json
Restart=on-failure
RestartSec=3s
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=multi-user.target
EOF

log "安装并启动 proxy-chain.service"
install -m 0644 "$UNIT_FILE" /etc/systemd/system/proxy-chain.service
systemctl daemon-reload
systemctl enable proxy-chain.service
systemctl restart proxy-chain.service
log "安装完成，proxy-chain.service 已启动并设置为开机自启"
