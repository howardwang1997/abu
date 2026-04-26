#!/usr/bin/env bash
# 在阿里云轻量应用服务器上一键安装(支持 Alibaba Cloud Linux 3 / RHEL 系 + Ubuntu/Debian)。
# 使用前提:
#   - 你已经把仓库放到 $REPO_DIR(默认 /opt/abu,可通过环境变量覆盖)
#   - 你已经在阿里云控制台开放了 80/443 端口
#   - 以 root 或 sudo 用户运行
#
# 使用方式:
#   sudo bash deploy/install.sh <PUBLIC_IP> <DASHSCOPE_API_KEY>
#   REPO_DIR=/home/admin/abu sudo -E bash deploy/install.sh 8.219.181.133 sk-xxx
set -euo pipefail

if [ "$#" -lt 2 ]; then
    echo "Usage: sudo bash $0 <PUBLIC_IP> <DASHSCOPE_API_KEY>" >&2
    exit 1
fi

PUBLIC_IP="$1"
API_KEY="$2"
HYPHEN_IP="${PUBLIC_IP//./-}"
DOMAIN="${HYPHEN_IP}.sslip.io"
REPO_DIR="${REPO_DIR:-/opt/abu}"
ENV_FILE="${ENV_FILE:-/etc/abu.env}"

if [ ! -d "$REPO_DIR/server" ]; then
    echo "ERROR: $REPO_DIR/server 不存在,先把仓库放到 $REPO_DIR" >&2
    exit 1
fi

VENV_DIR="${VENV_DIR:-/opt/abu-venv}"

echo "[1/6] 装系统包(caddy / python3.11 / pip)"
if command -v dnf >/dev/null 2>&1; then
    dnf install -y caddy python3.11 python3.11-pip curl
elif command -v apt >/dev/null 2>&1; then
    apt update
    DEBIAN_FRONTEND=noninteractive apt install -y caddy python3.11 python3.11-venv curl
else
    echo "ERROR: 不支持的包管理器(既不是 dnf 也不是 apt)" >&2
    exit 1
fi

echo "[2/6] 创建 venv($VENV_DIR)"
if [ ! -d "$VENV_DIR" ]; then
    python3.11 -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install -U pip

echo "[3/6] 装 server 依赖"
"$VENV_DIR/bin/pip" install -e "$REPO_DIR/server"

echo "[4/6] 写 /etc/abu.env"
umask 077
cat > "$ENV_FILE" <<EOF
DASHSCOPE_API_KEY=${API_KEY}
PUBLIC_BASE_URL=https://${DOMAIN}
EOF
chmod 600 "$ENV_FILE"

echo "[5/6] 配置 Caddy + systemd"
sed "s/1-2-3-4.sslip.io/${DOMAIN}/" "$REPO_DIR/deploy/Caddyfile" > /etc/caddy/Caddyfile
# systemd unit:替换 WorkingDirectory 和 ExecStart 的 venv 路径
sed -e "s|WorkingDirectory=.*|WorkingDirectory=${REPO_DIR}/server|" \
    -e "s|ExecStart=/opt/abu-venv|ExecStart=${VENV_DIR}|" \
    "$REPO_DIR/deploy/abu.service" > /etc/systemd/system/abu.service
mkdir -p /tmp/abu

systemctl daemon-reload
systemctl enable --now caddy abu
systemctl restart caddy abu

echo "[6/6] 验证"
sleep 2
echo "  curl https://${DOMAIN}/ ..."
curl -sf -o /dev/null -w "  https HTTP %{http_code}\n" "https://${DOMAIN}/" || echo "  (Caddy 可能还在申请证书,等 30s 再试)"

cat <<EOF

================================================================
部署完成!

访问地址:    https://${DOMAIN}
查看服务:    journalctl -u abu -f
查看 Caddy:  journalctl -u caddy -f

如果 https 第一次访问报证书错误,等 30-60 秒让 Caddy 完成 Let's Encrypt 签发。
================================================================
EOF
