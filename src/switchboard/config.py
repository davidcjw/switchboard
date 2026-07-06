"""Routing config (slice 3): YAML model aliases → ordered deployment lists.

Clients name an *alias* (e.g. "fast") in the request's `model` field; the
router resolves it to the first deployment in that alias's chain (later
entries are the fallback order, wired up in slice 7). Real provider keys are
never in the config — a deployment names the *environment variable* that
holds its key, and validation rejects unknown fields so a pasted secret
fails loudly instead of being silently accepted.

Validation happens at load time and fails with a ConfigError naming the
exact path (e.g. `aliases.fast[0].base_url`) so a bad config aborts startup
with an actionable message.
"""

import os
from dataclasses import dataclass

import yaml

DEFAULT_CONFIG = "switchboard.yaml"

# Providers the gateway can serve today. ollama/openai/deepinfra all speak the
# OpenAI chat format, so the passthrough handler covers them directly;
# "anthropic" (slice 4) is translated by adapters/anthropic.py instead.
SUPPORTED_PROVIDERS = ("ollama", "openai", "deepinfra", "anthropic")

DEPLOYMENT_FIELDS = {"provider", "model", "base_url", "api_key_env"}


class ConfigError(Exception):
    """Invalid or unreadable routing config; the message says what and where."""


@dataclass(frozen=True)
class Deployment:
    provider: str
    model: str
    base_url: str
    api_key_env: str | None = None


@dataclass(frozen=True)
class RoutingConfig:
    aliases: dict[str, tuple[Deployment, ...]]

    def resolve(self, alias: str) -> Deployment | None:
        """First deployment for `alias`, or None if the alias isn't configured."""
        chain = self.aliases.get(alias)
        return chain[0] if chain else None

    def chain(self, alias: str) -> tuple[Deployment, ...]:
        """Full ordered deployment chain for `alias` — the primary followed by
        its fallbacks (slice 7) — or an empty tuple if the alias isn't
        configured."""
        return self.aliases.get(alias, ())


def config_path_from_env() -> str:
    return os.environ.get("SWITCHBOARD_CONFIG", DEFAULT_CONFIG)


def _parse_deployment(raw: object, where: str) -> Deployment:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: each deployment must be a mapping, got {type(raw).__name__}")
    unknown = set(raw) - DEPLOYMENT_FIELDS
    if unknown:
        # Also the guard against real keys pasted into config: any field
        # beyond the schema (e.g. `api_key`) is refused outright.
        raise ConfigError(
            f"{where}: unknown field(s) {sorted(unknown)} — allowed: {sorted(DEPLOYMENT_FIELDS)}."
            " Real provider keys belong in an environment variable named by 'api_key_env',"
            " never in this file."
        )
    for field in ("provider", "model", "base_url"):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{where}.{field}: required and must be a non-empty string")
    provider = raw["provider"].strip()
    if provider not in SUPPORTED_PROVIDERS:
        raise ConfigError(
            f"{where}.provider: unknown provider '{provider}'"
            f" (supported: {', '.join(SUPPORTED_PROVIDERS)})"
        )
    base_url = raw["base_url"].strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError(f"{where}.base_url: must start with http:// or https://")
    api_key_env = raw.get("api_key_env")
    if api_key_env is not None:
        if not isinstance(api_key_env, str) or not api_key_env.strip():
            raise ConfigError(f"{where}.api_key_env: must be a non-empty string when present")
        api_key_env = api_key_env.strip()
        if not os.environ.get(api_key_env):
            # Startup is the loud, safe place to catch this: a deployment
            # whose key env var is unset can never serve a request.
            raise ConfigError(
                f"{where}.api_key_env: environment variable '{api_key_env}' is not set"
            )
    return Deployment(
        provider=provider,
        model=raw["model"].strip(),
        base_url=base_url,
        api_key_env=api_key_env,
    )


def load_config(path: str) -> RoutingConfig:
    """Load + validate the routing config; raises ConfigError on any problem."""
    try:
        with open(path) as fh:
            raw = yaml.safe_load(fh)
    except FileNotFoundError:
        raise ConfigError(
            f"Routing config not found at '{path}'."
            " Set SWITCHBOARD_CONFIG or copy switchboard.example.yaml to switchboard.yaml."
        ) from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"'{path}' is not valid YAML: {exc}") from None

    if not isinstance(raw, dict):
        raise ConfigError(f"'{path}': top level must be a mapping with an 'aliases' key")
    unknown = set(raw) - {"aliases"}
    if unknown:
        raise ConfigError(f"'{path}': unknown top-level key(s) {sorted(unknown)}")
    raw_aliases = raw.get("aliases")
    if not isinstance(raw_aliases, dict) or not raw_aliases:
        raise ConfigError(f"'{path}': 'aliases' must be a non-empty mapping")

    aliases: dict[str, tuple[Deployment, ...]] = {}
    for alias, chain in raw_aliases.items():
        if not isinstance(alias, str) or not alias.strip():
            raise ConfigError(f"'{path}': alias names must be non-empty strings, got {alias!r}")
        where = f"aliases.{alias}"
        if not isinstance(chain, list) or not chain:
            raise ConfigError(f"{where}: must be a non-empty list of deployments")
        aliases[alias.strip()] = tuple(
            _parse_deployment(entry, f"{where}[{i}]") for i, entry in enumerate(chain)
        )
    return RoutingConfig(aliases=aliases)
