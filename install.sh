#!/bin/sh
# SmartSIP installer: copies the app to /opt/smartsip and runs it as a systemd service.
# Safe to re-run: it upgrades the code and keeps an existing /opt/smartsip/.env.
set -e

[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo ./install.sh" >&2; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)
DEST=/opt/smartsip

id asterisk >/dev/null 2>&1 || { echo "User 'asterisk' not found - install Asterisk first." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "python3 not found." >&2; exit 1; }

mkdir -p "$DEST"
install -o root -g root -m 644 "$SRC/smartsip.py" "$DEST/smartsip.py"
install -o root -g root -m 644 "$SRC/aibridge.py" "$DEST/aibridge.py"
# Asterisk runs push.py itself (AGI), so it must be executable.
install -o root -g root -m 755 "$SRC/push.py" "$DEST/push.py"
install -o root -g root -m 644 "$SRC/sms.py" "$DEST/sms.py"
mkdir -p "$DEST/migrations"
install -o root -g root -m 644 "$SRC"/migrations/*.sql "$DEST/migrations/"
# State owned by SmartSIP: its database + backups, and the config files it generates for Asterisk.
install -d -o asterisk -g asterisk -m 750 /var/lib/smartsip /var/lib/smartsip/backups /etc/asterisk/smartsip

NEW_PASSWORD=
if [ ! -f "$DEST/.env" ]; then
  NEW_PASSWORD=$(tr -dc 'a-z0-9' </dev/urandom | head -c 14)
  sed "s|^SMARTSIP_PASSWORD=.*|SMARTSIP_PASSWORD=$NEW_PASSWORD|" "$SRC/.env.example" > "$DEST/.env"
  chown root:asterisk "$DEST/.env"
  chmod 640 "$DEST/.env"
fi

install -o root -g root -m 644 "$SRC/deploy/smartsip.service" /etc/systemd/system/smartsip.service
install -o root -g root -m 644 "$SRC/deploy/smartsip-ai.service" /etc/systemd/system/smartsip-ai.service
systemctl daemon-reload
systemctl enable smartsip.service >/dev/null 2>&1
systemctl restart smartsip.service
# The AI assistant runs only when a Gemini API key or an ElevenLabs agent is configured.
if grep -qE '^(GEMINI_API_KEY|ELEVENLABS_AGENT_ID)=.' "$DEST/.env"; then
  systemctl enable smartsip-ai.service >/dev/null 2>&1
  systemctl restart smartsip-ai.service
else
  systemctl disable --now smartsip-ai.service >/dev/null 2>&1 || true
fi
sleep 2

PORT=$(grep '^SMARTSIP_PORT=' "$DEST/.env" | cut -d= -f2)
if systemctl is-active --quiet smartsip.service; then
  echo "SmartSIP is running on port ${PORT:-8090}."
  [ -n "$NEW_PASSWORD" ] && echo "Login: admin / $NEW_PASSWORD   (stored in $DEST/.env)"
else
  echo "SmartSIP failed to start. Check: journalctl -u smartsip -n 30" >&2
  exit 1
fi
