#!/bin/bash
set -e

# ========== 0. 基础信息 ==========
curl -s ifconfig.io
echo

# ========== 1. 设置 runner 密码并启动 SSH ==========
echo "runner:runner" | sudo chpasswd
sudo systemctl start ssh

# ========== 2. 安装 Xray v26.3.27 ==========
sudo mkdir -p /var/log/v2ray
sudo chmod 755 /var/log/v2ray

sudo apt-get update -y
sudo apt-get install -y unzip

curl -L https://github.com/XTLS/Xray-core/releases/download/v26.3.27/Xray-linux-64.zip -o /tmp/Xray.zip
mkdir -p /tmp/xray-tmp
unzip -o /tmp/Xray.zip -d /tmp/xray-tmp
sudo cp /tmp/xray-tmp/xray /usr/local/bin/xray
sudo chmod +x /usr/local/bin/xray
sudo /usr/local/bin/xray version

# ========== 3. 配置 Xray ==========
sudo mkdir -p /etc/xray
curl -L https://github.com/pornnewbee/socks5-for-serv00/raw/refs/heads/main/Configs/V2Ray/config.json -o /tmp/config.json
sudo mv /tmp/config.json /etc/xray/config.json

curl -L https://github.com/pornnewbee/socks5-for-serv00/raw/refs/heads/main/Configs/V2Ray/xray.service -o /tmp/xray.service
sudo mv /tmp/xray.service /etc/systemd/system/xray.service

sudo /usr/local/bin/xray -test -c /etc/xray/config.json

sudo systemctl daemon-reload
sudo systemctl enable xray
sudo systemctl start xray
sudo systemctl status xray --no-pager || true

# ========== 4. 安装 cloudflared ==========
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o /tmp/cloudflared
chmod +x /tmp/cloudflared
sudo mv /tmp/cloudflared /usr/local/bin/cloudflared
cloudflared --version

sudo cloudflared service install eyJhIjoiMGYzNjczOGUxNTVkOTYwZDRmNGQ1NWYyMDRiNWI0OGUiLCJ0IjoiZTIxNWI2MzItMmRhMi00MDUwLWI2Y2QtODJkNDA4ZmNiMDk3IiwicyI6Ill6STRNMlpoT1RJdE9UVm1OQzAwTldReExXSmlZbVl0TkRSbE4yTmhaVFl5WkdKaSJ9

# ========== 5. client.service ==========
curl -L https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/refs/heads/main/Configs/V2Ray/client.service -o /tmp/client.service
sudo mv /tmp/client.service /etc/systemd/system/client.service
sudo systemctl daemon-reload
sudo systemctl enable client
sudo systemctl start client
sudo systemctl status client --no-pager || true

# ========== 6. 清理临时文件 ==========
sudo rm -rf /tmp/Xray.zip /tmp/xray-tmp

# ========== 7. remote_http ==========
sudo mkdir -p /opt/remote_http
curl -L https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/refs/heads/main/Configs/remote_http/remote_http.py -o /tmp/remote_http.py
sudo mv /tmp/remote_http.py /opt/remote_http/remote_http.py

curl -L https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/refs/heads/main/Configs/remote_http/remote_http.service -o /tmp/remote_http.service
sudo mv /tmp/remote_http.service /etc/systemd/system/remote_http.service

sudo systemctl daemon-reload
sudo systemctl enable remote_http
sudo systemctl start remote_http
sudo systemctl status remote_http --no-pager || true

# ========== 8. broker_server ==========
sudo apt-get install -y python3-flask

sudo mkdir -p /opt/broker_server
curl -L https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/refs/heads/main/Configs/broker/broker_server.py -o /tmp/broker_server.py
sudo mv /tmp/broker_server.py /opt/broker_server/broker_server.py

curl -L https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/refs/heads/main/Configs/broker/broker-server.service -o /tmp/broker-server.service
sudo mv /tmp/broker-server.service /etc/systemd/system/broker-server.service

sudo systemctl daemon-reload
sudo systemctl enable broker-server
sudo systemctl start broker-server
sudo systemctl status broker-server --no-pager || true

# ========== 9. 保持运行（调试用） ==========
sleep 99999
