"""Slice 3 tests: YAML routing config — load/validate, and alias routing in the app.

Config validation is exercised directly against temp YAML files; routing
behavior runs through the app with an in-process ASGI transport and a
recording mock upstream (no streaming-buffer concerns here — those stay in
test_chat_completions).
"""

import json
from contextlib import asynccontextmanager

import httpx
import pytest

from switchboard.app import create_app
from switchboard.config import ConfigError, Deployment, RoutingConfig, load_config
from switchboard.keys import create_key

VALID_YAML = """
aliases:
  fast:
    - provider: ollama
      model: llama3.2
      base_url: http://localhost:11434/v1/
  smart:
    - provider: deepinfra
      model: meta-llama/Meta-Llama-3.1-8B-Instruct
      base_url: https://api.deepinfra.com/v1/openai
      api_key_env: DEEPINFRA_API_KEY
    - provider: ollama
      model: llama3.2
      base_url: http://localhost:11434/v1
"""


def write_config(tmp_path, text: str) -> str:
    path = tmp_path / "switchboard.yaml"
    path.write_text(text)
    return str(path)


# --- load_config ---


def test_valid_config_parses(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-real")
    config = load_config(write_config(tmp_path, VALID_YAML))
    assert config.resolve("fast") == Deployment(
        # Trailing slash is normalized away.
        provider="ollama", model="llama3.2", base_url="http://localhost:11434/v1"
    )
    # The chain keeps its order; resolve returns the first entry.
    assert len(config.aliases["smart"]) == 2
    assert config.resolve("smart").provider == "deepinfra"
    assert config.resolve("smart").api_key_env == "DEEPINFRA_API_KEY"
    assert config.resolve("nope") is None


def test_missing_file_names_the_path(tmp_path):
    with pytest.raises(ConfigError, match="nope.yaml"):
        load_config(str(tmp_path / "nope.yaml"))


def test_invalid_yaml_syntax(tmp_path):
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write_config(tmp_path, "aliases: [unclosed"))


def test_top_level_must_be_mapping(tmp_path):
    with pytest.raises(ConfigError, match="top level must be a mapping"):
        load_config(write_config(tmp_path, "- just\n- a\n- list\n"))


def test_unknown_top_level_key(tmp_path):
    with pytest.raises(ConfigError, match="unknown top-level"):
        load_config(write_config(tmp_path, VALID_YAML + "\nextra: true\n"))


def test_aliases_must_be_non_empty(tmp_path):
    with pytest.raises(ConfigError, match="'aliases' must be a non-empty mapping"):
        load_config(write_config(tmp_path, "aliases: {}\n"))


def test_alias_needs_deployments(tmp_path):
    with pytest.raises(ConfigError, match="aliases.fast: must be a non-empty list"):
        load_config(write_config(tmp_path, "aliases:\n  fast: []\n"))


def test_missing_field_names_exact_path(tmp_path):
    yaml_text = "aliases:\n  fast:\n    - provider: ollama\n      model: llama3.2\n"
    with pytest.raises(ConfigError, match=r"aliases.fast\[0\].base_url"):
        load_config(write_config(tmp_path, yaml_text))


def test_unknown_deployment_field_rejected(tmp_path):
    # The guard against pasting a real key into config.
    yaml_text = (
        "aliases:\n  fast:\n    - provider: ollama\n      model: llama3.2\n"
        "      base_url: http://localhost:11434/v1\n      api_key: sk-oops\n"
    )
    with pytest.raises(ConfigError, match="unknown field"):
        load_config(write_config(tmp_path, yaml_text))


def test_unknown_provider_rejected(tmp_path):
    yaml_text = (
        "aliases:\n  fast:\n    - provider: bogus-provider\n      model: claude\n"
        "      base_url: https://example.com\n"
    )
    with pytest.raises(ConfigError, match="unknown provider 'bogus-provider'"):
        load_config(write_config(tmp_path, yaml_text))


def test_base_url_must_be_http(tmp_path):
    yaml_text = (
        "aliases:\n  fast:\n    - provider: ollama\n      model: llama3.2\n"
        "      base_url: localhost:11434\n"
    )
    with pytest.raises(ConfigError, match="http:// or https://"):
        load_config(write_config(tmp_path, yaml_text))


def test_unset_key_env_var_fails_at_load(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPINFRA_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="'DEEPINFRA_API_KEY' is not set"):
        load_config(write_config(tmp_path, VALID_YAML))


# --- routing through the app ---


@asynccontextmanager
async def routed_gateway(db_path: str, config: RoutingConfig):
    """Gateway wired to a recording mock upstream; yields (client, upstream_calls)."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"object": "chat.completion", "choices": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        app = create_app(client=upstream, db_path=db_path, config=config)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            yield client, calls


def make_config(**kwargs) -> RoutingConfig:
    deployment = Deployment(
        provider=kwargs.pop("provider", "ollama"),
        model=kwargs.pop("model", "llama3.2"),
        base_url=kwargs.pop("base_url", "http://upstream/v1"),
        api_key_env=kwargs.pop("api_key_env", None),
    )
    return RoutingConfig(aliases={"fast": (deployment,)})


async def request_as(client, key: str, body: dict) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"}
    )


async def test_alias_routes_to_first_deployment(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    second = Deployment("ollama", "backup", "http://other/v1")
    config = RoutingConfig(
        aliases={"fast": (Deployment("ollama", "llama3.2", "http://upstream/v1"), second)}
    )
    async with routed_gateway(db, config) as (client, calls):
        resp = await request_as(client, key, {"model": "fast", "messages": []})
        assert resp.status_code == 200
        assert len(calls) == 1
        # Deployment base_url + rewritten real model — the alias never leaks upstream.
        assert str(calls[0].url) == "http://upstream/v1/chat/completions"
        assert json.loads(calls[0].read()) == {"model": "llama3.2", "messages": []}


async def test_unknown_alias_is_404_with_clear_body(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    async with routed_gateway(db, make_config()) as (client, calls):
        resp = await request_as(client, key, {"model": "gpt-5", "messages": []})
        assert resp.status_code == 404
        error = resp.json()["error"]
        assert error["code"] == "model_not_found"
        assert "gpt-5" in error["message"]
        assert "fast" in error["message"]  # tells the caller what IS configured
        assert calls == []


async def test_missing_model_field_is_400(tmp_path):
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    async with routed_gateway(db, make_config()) as (client, calls):
        for body in ({"messages": []}, {"model": 42, "messages": []}):
            resp = await request_as(client, key, body)
            assert resp.status_code == 400
            assert resp.json()["error"]["type"] == "invalid_request_error"
        assert calls == []


async def test_real_key_injected_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-real")
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    config = make_config(provider="deepinfra", api_key_env="DEEPINFRA_API_KEY")
    async with routed_gateway(db, config) as (client, calls):
        resp = await request_as(client, key, {"model": "fast", "messages": []})
        assert resp.status_code == 200
        assert calls[0].headers["authorization"] == "Bearer di-real"


async def test_key_env_unset_at_request_time_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPINFRA_API_KEY", raising=False)
    db = str(tmp_path / "keys.db")
    key = create_key(db, "test")
    config = make_config(provider="deepinfra", api_key_env="DEEPINFRA_API_KEY")
    async with routed_gateway(db, config) as (client, calls):
        resp = await request_as(client, key, {"model": "fast", "messages": []})
        assert resp.status_code == 500
        assert "DEEPINFRA_API_KEY" in resp.json()["error"]["message"]
        assert calls == []


async def test_startup_fails_loudly_on_missing_config(tmp_path, monkeypatch):
    # No injected config → lifespan loads from SWITCHBOARD_CONFIG and must abort.
    monkeypatch.setenv("SWITCHBOARD_CONFIG", str(tmp_path / "nope.yaml"))
    app = create_app(db_path=str(tmp_path / "keys.db"))
    with pytest.raises(ConfigError, match="nope.yaml"):
        async with app.router.lifespan_context(app):
            pass
