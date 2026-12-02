"""Tests for CLI settings size limits (Issue #3510)."""

import json

import pytest

from app.modules.workspace.api_key_proxy import (
    APIKeyProxyService,
    MAX_CLI_SETTINGS_CHARS,
    MAX_MODELS_PER_TOOL,
    extract_tool_model_entries,
    validate_cli_settings_payload,
)


@pytest.mark.parametrize("tool", ["qwen-code", "zcode", "codex-cli"])
def test_model_limit_rejects_501(tool):
    models = [{"id": f"model-{i}"} for i in range(MAX_MODELS_PER_TOOL + 1)]
    if tool == "qwen-code":
        settings = {"qwen-code": {"modelProviders": {"openai": models}}}
    elif tool == "zcode":
        settings = {"zcode": {"model": {"main": m["id"] for m in []}}}
        settings["zcode"]["model"] = {f"m{i}": m["id"] for i, m in enumerate(models)}
    else:
        toml = 'model = "unused"\n' + '\n'.join(
            f'[model_providers.p{i}]\nid = "{m["id"]}"' for i, m in enumerate(models)
        )
        settings = {"codex-cli": toml}
    error = validate_cli_settings_payload(json.dumps(settings))
    assert error == f"cli_settings exceeds maximum of {MAX_MODELS_PER_TOOL} models per tool"


@pytest.mark.parametrize("tool", ["qwen-code", "zcode", "codex-cli"])
def test_model_limit_accepts_500(tool):
    models = [{"id": f"model-{i}"} for i in range(MAX_MODELS_PER_TOOL)]
    if tool == "qwen-code":
        settings = {"qwen-code": {"modelProviders": {"openai": models}}}
    elif tool == "zcode":
        settings = {"zcode": {"model": {f"m{i}": m["id"] for i, m in enumerate(models)}}}
    else:
        toml = '\n'.join(
            f'[model_providers.p{i}]\nid = "{m["id"]}"' for i, m in enumerate(models)
        )
        settings = {"codex-cli": toml}
    assert validate_cli_settings_payload(json.dumps(settings)) is None


@pytest.mark.parametrize("tool,settings", [
    ("claude-code", {"env": {"ANTHROPIC_MODEL": "m1"}}),
    ("qwen-code", {"modelProviders": {"openai": [{"id": "m1"}]}}),
    ("zcode", {"model": {"main": "zai/m1"}}),
    ("codex-cli", {"model": "m1", "model_providers": {"p": {"id": "m2"}}}),
])
def test_count_matches_extract_models_for_tool(tool, settings):
    entries = extract_tool_model_entries(tool, settings)
    assert len(entries) == len(APIKeyProxyService._extract_models_for_tool(tool, settings))


def test_claude_does_not_miscount_model_providers():
    settings = {
        "claude-code": {
            "env": {
                "ANTHROPIC_MODEL": "m1",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "m2",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "m3",
            },
            "modelProviders": {"openai": [{"id": f"model-{i}"} for i in range(501)]},
        }
    }
    assert validate_cli_settings_payload(json.dumps(settings)) is None


def test_length_boundary():
    ok = json.dumps({"qwen-code": {"modelProviders": {}}})
    assert validate_cli_settings_payload(ok) is None
    assert validate_cli_settings_payload("x" * (MAX_CLI_SETTINGS_CHARS + 1)) == (
        f"cli_settings exceeds maximum length of {MAX_CLI_SETTINGS_CHARS} characters"
    )
