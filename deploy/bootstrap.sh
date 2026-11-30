#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 24.04 server. Run as root:
#   curl -fsSL https://raw.githubusercontent.com/MansurCyberDev/PokerHubs/main/deploy/bootstrap.sh | bash
# or copy the file and run `bash bootstrap.sh`. Safe to re-run.
set -euo pipefail

REPO=${POKER_REPO:-https://github.com/MansurCyberDev/PokerHubs.git}
BRANCH=${POKER_BRANCH:-main}
APP=/opt/pokerhubs
DATA=/var/lib/pokerhubs
ENVFILE=/etc/pokerhubs/pokerhubs.env

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
if [ ! -s /root/.ssh/authorized_keys ]; then
  echo "root has no SSH key in /root/.ssh/authorized_keys; add one first (ssh-copy-id), otherwise you would be locked out" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get upgrade -yq
apt-get install -yq git python3 python3-venv sqlite3 curl fonts-dejavu-core ufw fail2ban unattended-upgrades

# users: pokerhubs runs the bot (no shell), deploy updates the code (key-only, one forced command)
id pokerhubs >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin pokerhubs
id deploy >/dev/null 2>&1 || useradd --create-home --shell /bin/bash deploy
install -d -o pokerhubs -g pokerhubs -m 750 "$DATA" "$DATA/data" "$DATA/backups" "$DATA/logs"
install -d -m 755 /etc/pokerhubs

# code, owned by deploy
if [ ! -d "$APP/.git" ]; then
  git clone --branch "$BRANCH" "$REPO" "$APP"
fi
chown -R deploy:deploy "$APP"
sudo -u deploy python3 -m venv "$APP/.venv"
sudo -u deploy "$APP/.venv/bin/pip" install -q --upgrade pip
sudo -u deploy "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

# secrets file: created empty, filled by the owner (never committed)
if [ ! -f "$ENVFILE" ]; then
  install -o root -g pokerhubs -m 640 "$APP/deploy/pokerhubs.env.example" "$ENVFILE"
fi

# systemd
install -m 644 "$APP"/deploy/pokerhubs.service "$APP"/deploy/pokerhubs-backup.service \
  "$APP"/deploy/pokerhubs-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable pokerhubs.service pokerhubs-backup.timer
systemctl start pokerhubs-backup.timer

# deploy may only restart the bot and run a backup
cat > /etc/sudoers.d/pokerhubs-deploy <<SUDO
deploy ALL=(root) NOPASSWD: /usr/bin/systemctl restart pokerhubs, /usr/bin/systemctl is-active pokerhubs, /usr/bin/systemctl start pokerhubs-backup.service
SUDO
chmod 440 /etc/sudoers.d/pokerhubs-deploy
visudo -cf /etc/sudoers.d/pokerhubs-deploy

# SSH: keys only
cat > /etc/ssh/sshd_config.d/10-pokerhubs.conf <<'SSHD'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
SSHD
ssh-keygen -A                       # some images ship without an ed25519 host key
install -d -m 755 /run/sshd         # Ubuntu 24.04 socket activation: absent until the first sshd start
sshd -t
systemctl restart ssh

# firewall: only SSH in (the bot uses long polling, health listens on 127.0.0.1)
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw --force enable
systemctl enable --now fail2ban unattended-upgrades

echo
echo "Done. Next:"
echo "  1. Put POKER_BOT_TOKEN and POKER_ADMIN_IDS into $ENVFILE  (nano $ENVFILE)"
echo "  2. systemctl start pokerhubs && journalctl -u pokerhubs -f"
echo "  3. For auto-deploy add the GitHub deploy key to /home/deploy/.ssh/authorized_keys (see DEPLOYMENT.md)"
