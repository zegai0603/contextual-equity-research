#!/bin/sh
# One-time setup of a fresh Ubuntu 24.04 droplet, run as root:
#   ssh -i ~/.ssh/contextual_server root@<tailscale-ip> 'sh -s' < deploy/strategy-server/setup.sh
# Installs Docker, sets the New York clock the crontab assumes, adds swap for image builds,
# creates the `contextual` user with root's SSH keys, and writes .env with fresh passwords.
# `make server-deploy` then ships the code and installs the crontab.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq docker.io docker-compose-v2 unattended-upgrades
timedatectl set-timezone America/New_York
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
id contextual >/dev/null 2>&1 || useradd --create-home --shell /bin/bash --groups docker contextual
install -d -o contextual -g contextual -m 700 /home/contextual/.ssh
install -o contextual -g contextual -m 600 /root/.ssh/authorized_keys /home/contextual/.ssh/
install -d -o contextual -g contextual /opt/contextual /opt/contextual-data
if [ ! -f /opt/contextual/.env ]; then
  umask 077
  {
    echo APP_ENV=production
    for name in ADMIN MIGRATION API WORKER DAGSTER; do
      echo "POSTGRES_${name}_PASSWORD=$(openssl rand -hex 24)"
    done
  } >/opt/contextual/.env
  chown contextual:contextual /opt/contextual/.env
fi
# Public SSH only until Tailscale is up; then `ufw allow in on tailscale0 && ufw delete allow
# OpenSSH` leaves the droplet reachable only over Tailscale and DigitalOcean's web console.
ufw allow OpenSSH && ufw --force enable
