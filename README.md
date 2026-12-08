# Starting new project
uv init

# Starting virtual env
uv venv

# Deploy to VM
Deploy and push to git branch

# On VM where project has been cloned before
git pull
uv sync

# Service already installed
sudo systemctl restart cryptomomentum
systemctl status cryptomomentum

# Create new service on VM

sudo tee /etc/systemd/system/cryptomomentum-monitor.service >/dev/null <<EOF
[Unit]
Description=Crypto momentum monitor page
After=network-online.target

[Service]
User=$USER
WorkingDirectory=$PWD
Environment=PYTHONUNBUFFERED=1
ExecStart=$(which uv) run --frozen uvicorn monitor.app:app --app-dir src --host 127.0.0.1 --port 8000
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now cryptomomentum-monitor


# Check if service is up and its logging
systemctl is-active cryptomomentum-monitor     # should print "active"
curl -s localhost:8000/api/status | head -c 200
journalctl -u cryptomomentum-monitor -n 20 --no-pager