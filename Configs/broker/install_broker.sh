
#!/usr/bin/env bash
set -Eeuo pipefail

# ==========================================
# Broker Server 一键安装脚本
# ==========================================

REPO="https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/main/Configs/broker"

INSTALL_DIR="/opt/broker_server"
SERVICE_FILE="/etc/systemd/system/broker-server.service"
SERVICE_NAME="broker-server"
BROKER_USER="broker"

echo "=================================="
echo "       Broker Server Installer"
echo "=================================="

# 必须使用 root
if [[ "$EUID" -ne 0 ]]; then
    echo "请使用 sudo 运行此脚本"
    exit 1
fi

# 下载函数
download() {
    local url="$1"
    local output="$2"

    echo "下载: $output"
    curl -fLsS --retry 3 "$url" -o "$output"
}

# 1. 安装依赖
echo "[1/6] 安装依赖..."
apt-get update
apt-get install -y python3 python3-flask curl

# 2. 创建 broker 用户
echo "[2/6] 创建 broker 用户..."

if ! id "$BROKER_USER" &>/dev/null; then
    useradd --system \
        --no-create-home \
        --shell /usr/sbin/nologin \
        "$BROKER_USER"
else
    echo "broker 用户已存在，跳过创建"
fi

# 3. 创建程序目录
echo "[3/6] 创建程序目录..."

install -d -o root -g "$BROKER_USER" -m 0750 "$INSTALL_DIR"

# 4. 下载源码
echo "[4/6] 下载 Broker 源码..."

TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

download "$REPO/broker_server.py" "$TMP_DIR/broker_server.py"

install -o root -g "$BROKER_USER" -m 0640 \
    "$TMP_DIR/broker_server.py" \
    "$INSTALL_DIR/broker_server.py"

# 5. 安装 systemd 服务
echo "[5/6] 安装 systemd 服务..."

download "$REPO/broker-server.service" "$TMP_DIR/broker-server.service"

install -o root -g root -m 0644 \
    "$TMP_DIR/broker-server.service" \
    "$SERVICE_FILE"

# 6. 启动服务
echo "[6/6] 启动 Broker 服务..."

systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

echo
echo "=================================="
echo "       安装完成"
echo "=================================="

systemctl status "$SERVICE_NAME" --no-pager || true

echo
echo "实时日志："
echo "journalctl -u $SERVICE_NAME -f"
