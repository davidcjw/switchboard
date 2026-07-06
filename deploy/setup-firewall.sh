#!/usr/bin/env bash
# Host firewall for the switchboard VPS: expose ONLY SSH + 80 + 443.
#
# Run as root (or via sudo) on a fresh Ubuntu/Debian box:  sudo bash setup-firewall.sh
#
# IMPORTANT — Docker vs ufw: Docker publishes ports by writing directly to the
# iptables DOCKER chain, which BYPASSES ufw. That is fine for THIS stack only
# because the compose file publishes just 80/443 (Caddy) and never publishes
# Ollama's 11434 or the gateway's 8000 — those stay on the internal bridge
# network and are unreachable from outside regardless of ufw. If you ever add a
# `ports:` mapping, it will be internet-exposed even with ufw "denying" it.
#
# Belt-and-braces: ALSO configure a network-level firewall at the provider
# (Hetzner Cloud Firewall / Contabo firewall) allowing only 22/80/443 inbound.
# That one cannot be bypassed by Docker.
set -euo pipefail

SSH_PORT="${SSH_PORT:-22}"

command -v ufw >/dev/null || { apt-get update && apt-get install -y ufw; }

ufw --force reset
ufw default deny incoming
ufw default allow outgoing

ufw allow "${SSH_PORT}/tcp" comment 'SSH'
ufw allow 80/tcp   comment 'HTTP (ACME challenge + redirect)'
ufw allow 443/tcp  comment 'HTTPS (gateway)'

ufw --force enable
ufw status verbose

echo
echo "ufw configured: only ${SSH_PORT}, 80, 443 inbound."
echo "Reminder: also lock these down at the provider firewall (Docker bypasses ufw for published ports)."
