#!/bin/bash
# Runs ON the virtual machine (as root). Installs or updates the service.
#   curl -sL https://raw.githubusercontent.com/semenchukvit/bambu-spool-sync/main/deploy/install.sh | sudo bash
set -euo pipefail
REPO="${REPO:-https://github.com/semenchukvit/bambu-spool-sync}"

apt-get update -qq
apt-get install -y -qq git python3 python3-paho-mqtt >/dev/null

id spoolsync >/dev/null 2>&1 || useradd --system --home /var/lib/spool-sync --create-home --shell /usr/sbin/nologin spoolsync
chmod 700 /var/lib/spool-sync

if [ -d /opt/spool-sync/.git ]; then
  git -C /opt/spool-sync pull -q
else
  git clone -q "$REPO" /opt/spool-sync
fi

# Test mode by default. To write for real:  echo 'ARGS=' | sudo tee /etc/default/spool-sync
[ -f /etc/default/spool-sync ] || echo 'ARGS=--dry-run' > /etc/default/spool-sync

cp /opt/spool-sync/deploy/spool-sync.service /etc/systemd/system/spool-sync.service
cat > /usr/local/bin/spool-sync <<'EOF'
#!/bin/bash
exec sudo -u spoolsync SPOOL_SYNC_DATA=/var/lib/spool-sync python3 /opt/spool-sync/spool_sync.py "$@"
EOF
chmod +x /usr/local/bin/spool-sync
systemctl daemon-reload
systemctl enable spool-sync >/dev/null 2>&1
if [ -f /var/lib/spool-sync/auth.json ]; then systemctl restart spool-sync; fi
echo "Installed. Next: spool-sync login  (then spool-sync telegram, then: sudo systemctl restart spool-sync)"
