#!/usr/bin/env bash
# 一键安装/更新：sudo bash deploy/install.sh
set -euo pipefail
APP_DIR=/opt/wall_inspection_services
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

apt-get update -y
apt-get install -y python3 python3-venv python3-pip rsync fonts-wqy-microhei

id wallcheck >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin wallcheck

mkdir -p "$APP_DIR" "$APP_DIR/reports"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  rsync -a --exclude venv --exclude config.yaml --exclude '*.log*' --exclude '.git' "$SRC_DIR"/ "$APP_DIR"/
fi
[ -f "$APP_DIR/config.yaml" ] || cp "$APP_DIR/config.example.yaml" "$APP_DIR/config.yaml"

python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

chown -R wallcheck:wallcheck "$APP_DIR"
chmod 600 "$APP_DIR/config.yaml"

cp "$APP_DIR/deploy/wall-inspection.service" /etc/systemd/system/wall-inspection.service
systemctl daemon-reload
systemctl enable wall-inspection.service

echo
echo "安装完成。下一步："
echo "  1) 编辑配置：sudo nano $APP_DIR/config.yaml"
echo "  2) 试读表格：sudo -u wallcheck $APP_DIR/venv/bin/python $APP_DIR/main.py --dry-run"
echo "  3) 启动服务：sudo systemctl restart wall-inspection && sudo journalctl -u wall-inspection -f"
