#!/usr/bin/env bash
# 在阿里云轻量应用服务器(Ubuntu/Debian)上一键安装。
# 使用前提:
#   - 你已经把仓库放到 /opt/abu(scp 或 git clone)
#   - 你已经在阿里云控制台开放了 80/443 端口
#   - 以 root 或 sudo 用户运行
#
# 使用方式:
#   sudo bash deploy/install.sh <PUBLIC_IP> <DASHSCOPE_API_KEY>
# 示例:
#   sudo bash deploy/install.sh 47.100.200.30 sk-xxxxxxxxxxxxxxxxxxxx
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

echo "[1/6] apt 安装 caddy ffmpeg curl"
apt update
DEBIAN_FRONTEND=noninteractive apt install -y caddy ffmpeg curl

echo "[2/6] 装 Miniconda(如果还没装)"
if [ ! -d /root/miniconda3 ]; then
    curl -fsSL -o /tmp/miniconda.sh https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh
    bash /tmp/miniconda.sh -b -p /root/miniconda3
    rm /tmp/miniconda.sh
fi
export PATH=/root/miniconda3/bin:$PATH

echo "[3/6] 创建 conda 环境 abu + 装依赖"
if ! /root/miniconda3/bin/conda env list | grep -q '^abu '; then
    /root/miniconda3/bin/conda create -n abu python=3.11 -y
fi
/root/miniconda3/envs/abu/bin/pip install -e "$REPO_DIR/server"

echo "[4/6] 写 /etc/abu.env"
umask 077
cat > "$ENV_FILE" <<EOF
DASHSCOPE_API_KEY=${API_KEY}
PUBLIC_BASE_URL=https://${DOMAIN}
EOF
chmod 600 "$ENV_FILE"

echo "[5/6] 配置 Caddy + systemd"
sed "s/1-2-3-4.sslip.io/${DOMAIN}/" "$REPO_DIR/deploy/Caddyfile" > /etc/caddy/Caddyfile
# systemd unit:WorkingDirectory 改成实际 REPO_DIR
sed "s|WorkingDirectory=.*|WorkingDirectory=${REPO_DIR}/server|" "$REPO_DIR/deploy/abu.service" > /etc/systemd/system/abu.service
mkdir -p /tmp/abu
chown -R "${SUDO_USER:-root}:${SUDO_USER:-root}" /tmp/abu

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
