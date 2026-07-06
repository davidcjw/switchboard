# Deploying switchboard to a VPS

Slice 9. Brings up the full stack — **Caddy (TLS) → gateway → Ollama** — on one
budget VPS via Docker Compose, reachable at `https://<GATEWAY_DOMAIN>` with
Ollama sealed off from the internet.

## What runs where

```
internet ──443/80──▶ caddy ──▶ gateway:8000 ──▶ ollama:11434   (internal bridge only)
                     (TLS)      (auth/keys/       (self-hosted 3B model;
                                 budgets/log)      NOT internet-reachable)
```

Only Caddy publishes ports (80/443). `gateway` and `ollama` have no `ports:`
mapping — they live on the internal `switchboard` compose network, so Ollama is
reachable **only** through the gateway.

## Prerequisites (decided in PLAN.md → Decisions log)

- A VPS (see the VPS decision in PLAN.md). Ubuntu 22.04/24.04 LTS, ≥8GB RAM.
- A subdomain (e.g. `gateway.davidcjw.com`) whose **A record points at the box's
  public IP** — set via GoDaddy DNS. Do this *before* `compose up` so Caddy can
  complete the ACME challenge.
- SSH access to the box.

## Steps

### 1. Point DNS at the box

Create an **A record** for the subdomain → the VPS public IPv4 (and an AAAA →
IPv6 if the box has one). GoDaddy tooling: the `godaddy-dns` MCP
(`add_dns_record`) or the `/vercel-domain-setup` skill's DNS helpers. Verify:

```bash
dig +short gateway.davidcjw.com    # should return the VPS IP
```

### 2. Provision the box

```bash
ssh root@<vps-ip>

# Docker + compose plugin
curl -fsSL https://get.docker.com | sh

# Firewall: SSH + 80 + 443 only (see the Docker/ufw caveat in the script)
git clone <this-repo> switchboard && cd switchboard   # or scp the repo over
sudo bash deploy/setup-firewall.sh
```

Also set the **provider firewall** (Hetzner Cloud Firewall / Contabo) to allow
only 22/80/443 inbound — that layer can't be bypassed by Docker's port publishing.

### 3. Configure

```bash
cp .env.example .env
# edit .env: GATEWAY_DOMAIN, ACME_EMAIL, OLLAMA_MODEL, and any provider keys
```

Provider keys are optional — the default `fast` alias is Ollama-only. To enable a
hosted fallback (DeepInfra) or Claude, set its key in `.env` **and** uncomment the
matching deployment in `deploy/switchboard.prod.yaml` (a config deployment whose
key is unset aborts startup — fail-loud by design).

### 4. Bring it up

```bash
docker compose up -d --build
docker compose logs -f caddy      # watch the cert get issued
docker compose ps                 # gateway + ollama healthy, caddy up
```

`ollama-pull` runs once to fetch the model, then exits (that's expected — it's a
one-shot, not a crash).

### 5. Mint a virtual key

```bash
docker compose exec gateway \
  uv run --no-dev switchboard keys create laptop --budget-usd 5 --rpm-limit 60
# prints the sb-... key ONCE — save it.
```

## Verify (slice 9 success criteria)

**1. HTTPS completion through the gateway** — from your laptop:

```bash
curl -N https://gateway.davidcjw.com/v1/chat/completions \
  -H "Authorization: Bearer sb-..." \
  -H "Content-Type: application/json" \
  -d '{"model":"fast","stream":true,"messages":[{"role":"user","content":"say hi in 3 words"}]}'
```

Expect streamed chunks from the internet. `GET /spend` (same key) should show the
request.

**2. Ollama NOT reachable from outside** — from your laptop:

```bash
curl --max-time 5 http://gateway.davidcjw.com:11434/    # must TIME OUT / refuse
nc -vz -w5 gateway.davidcjw.com 11434                   # must fail
```

Port 11434 is never published and blocked at both firewall layers.

**3. Reboot survival**:

```bash
ssh root@<vps-ip> reboot
# wait ~1 min, then repeat check 1 — services return automatically
docker compose ps    # all back up (restart: unless-stopped)
```

## Redeploying after a code change

```bash
git pull
docker compose up -d --build gateway    # rebuilds only the gateway
```

SQLite (keys, spend, request log) lives in the `gateway-data` volume and the
Ollama model in `ollama-models`, so both survive rebuilds and reboots.
