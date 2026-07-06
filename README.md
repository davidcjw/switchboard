# switchboard

![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)
![CI](https://github.com/davidcjw/switchboard/actions/workflows/ci.yml/badge.svg)

A self-hosted AI/LLM gateway — a control plane that sits between applications and
LLM providers. Apps call one OpenAI-compatible endpoint with a **virtual key**;
switchboard handles auth, budgets, rate limits, model-alias routing with fallback,
provider translation (Anthropic, hosted open-model APIs, self-hosted Ollama),
cost tracking, and request logging.

<p align="center">
  <img src="docs/demo.gif" alt="switchboard: a curl request routed through the gateway with streamed output and a /spend cost breakdown" width="640">
</p>

> Status: pre-v1, under active development. See [PLAN.md](PLAN.md) for the spec
> and slice breakdown.

## Table of Contents

- [Why](#why)
- [Architecture (v1)](#architecture-v1)
- [Development](#development)
- [Installation](#installation)
- [Usage](#usage)
- [Contributing](#contributing)
- [Code of Conduct](#code-of-conduct)
- [License](#license)
- [Roadmap](#roadmap)
- [Acknowledgements](#acknowledgements)

## Why

- Apps shouldn't be coupled to individual provider SDKs, keys, or model names.
- One place to govern spend (per-key budgets), reliability (fallback chains), and
  observability (what did each app spend, on which model, at what latency).
- Honest economics: at personal scale, hosted open-model APIs cost pennies — the
  self-hosted Ollama lane exists for privacy and ownership, and the gateway makes
  the mix invisible to apps.

## Architecture (v1)

```
client (OpenAI-format + virtual key)
  → auth (virtual key, fail-closed)
  → policy (budget + rate limit)
  → router (model alias → deployment, fallback chain)
  → provider adapter (Ollama | Anthropic | OpenAI-compatible)
  → post-hooks (cost from usage, request log)
```

Stack: Python / FastAPI, SQLite, YAML routing config, Docker Compose
(gateway + Ollama + Caddy TLS) on a single budget VPS.

## Development

```sh
uv sync
uv run pytest
uv run ruff check .

# routing config: alias → ordered deployments. Real provider keys live ONLY
# in env vars named by `api_key_env` — never in the file.
cp switchboard.example.yaml switchboard.yaml   # or point SWITCHBOARD_CONFIG at one

# run the gateway (aborts startup if the config is missing or invalid)
uv run uvicorn switchboard.app:app --port 4141
```

(Filled in as slices land — see PLAN.md.)

## Installation

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/davidcjw/switchboard.git
cd switchboard
uv sync
cp switchboard.example.yaml switchboard.yaml   # edit aliases/deployments for your setup
cp .env.example .env                           # only needed for the Docker Compose deploy
```

## Usage

Create a virtual key, then call the gateway with the OpenAI SDK/`curl` shape:

```sh
# create a virtual key with a budget + rate limit
uv run switchboard keys create --name my-app --budget-usd 5 --rpm-limit 60

# run the gateway locally (aborts on invalid/missing config)
uv run uvicorn switchboard.app:app --port 4141

# call it — model is an alias defined in switchboard.yaml, not a real model name
curl http://localhost:4141/v1/chat/completions \
  -H "Authorization: Bearer sb-..." \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "hi"}]}'

# check spend for that key
curl http://localhost:4141/spend -H "Authorization: Bearer sb-..."
```

See `switchboard keys --help` for the full CLI (`create` / `list` / `revoke`).

## Contributing

Contributions are welcome! Please open an issue first to discuss what you'd like to change.

1. Fork the repo
2. Create a feature branch (`git checkout -b feature/your-feature`)
3. Commit your changes (`git commit -m 'feat: describe change'`)
4. Push and open a pull request

Please make sure `uv run pytest` and `uv run ruff check .` pass before submitting a PR.

## Code of Conduct

This project follows the [Contributor Covenant v2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/).
By participating you agree to uphold a welcoming, harassment-free environment.

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.

## Roadmap

See [PLAN.md](PLAN.md) for the full slice breakdown. Remaining before v1:

- Deploy to a VPS (Docker Compose: gateway + Ollama + Caddy TLS)
- Wire up the first two real consumers (a Telegram bot, a Vercel app) and verify
  end-to-end spend attribution

## Acknowledgements

Architecture informed by prior art in the LLM gateway space — LiteLLM Proxy,
Portkey, MLflow AI Gateway, Bifrost, Helicone — though switchboard's provider
adapters are hand-written rather than wrapping an existing SDK.
