"""Regression tests for processor startup configuration validation."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


PROCESSOR_DIR = Path(__file__).resolve().parent
_CONFIG_KEYS = {
    "MINIFLUX_URL",
    "MINIFLUX_API_KEY",
    "MINIFLUX_DB_PASSWORD",
    "MINIFLUX_ADMIN_PASSWORD",
    "OUTPUT_DB_URL",
    "OUTPUT_DB_PASSWORD",
    "LLM_URLS",
    "LLM_URL",
    "LLAMA_CPP_URL",
    "POLL_INTERVAL",
    "MAX_CONTENT_LENGTH",
    "MAX_RETRIES",
    "MAX_WORKERS",
    "PURGE_INTERVAL_HOURS",
    "PROCESSOR_HEALTH_PORT",
    "HEALTH_PORT",
}
_BASE_ENV = {
    "MINIFLUX_URL": "http://miniflux:8080/v1",
    "MINIFLUX_API_KEY": "real-api-key",
    "OUTPUT_DB_URL": "postgresql://newsagent:real-password@postgres-output:5432/news_output",
    "LLM_URL": "http://llm:8000/v1/chat/completions",
}


def _import_processor(**overrides):
    """Import main in a clean subprocess so startup failures are observable."""
    env = os.environ.copy()
    for key in _CONFIG_KEYS:
        env.pop(key, None)
    env.update(_BASE_ENV)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return subprocess.run(
        [sys.executable, "-c", "import main"],
        cwd=PROCESSOR_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _assert_configuration_error(result, setting):
    assert result.returncode != 0
    assert setting in result.stderr
    assert "ConfigurationError" in result.stderr


def test_valid_configuration_starts_normally():
    result = _import_processor()
    assert result.returncode == 0, result.stderr


def test_zero_retries_is_a_valid_configuration():
    result = _import_processor(MAX_RETRIES="0")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("setting", ["MINIFLUX_URL", "MINIFLUX_API_KEY", "OUTPUT_DB_URL"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_required_settings_reject_missing_or_blank_values(setting, value):
    result = _import_processor(**{setting: value})
    _assert_configuration_error(result, setting)
    assert "required" in result.stderr


@pytest.mark.parametrize(
    "setting",
    [
        "POLL_INTERVAL",
        "MAX_CONTENT_LENGTH",
        "MAX_RETRIES",
        "MAX_WORKERS",
        "PURGE_INTERVAL_HOURS",
        "PROCESSOR_HEALTH_PORT",
    ],
)
def test_numeric_settings_reject_malformed_values(setting):
    result = _import_processor(**{setting: "not-a-number"})
    _assert_configuration_error(result, setting)
    assert "must be an integer" in result.stderr


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("POLL_INTERVAL", "0"),
        ("MAX_CONTENT_LENGTH", "0"),
        ("MAX_RETRIES", "-1"),
        ("MAX_WORKERS", "0"),
        ("PURGE_INTERVAL_HOURS", "0"),
        ("PROCESSOR_HEALTH_PORT", "0"),
        ("PROCESSOR_HEALTH_PORT", "65536"),
    ],
)
def test_numeric_settings_reject_out_of_range_values(setting, value):
    result = _import_processor(**{setting: value})
    _assert_configuration_error(result, setting)
    assert "must be" in result.stderr


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("MINIFLUX_API_KEY", "your-api-key"),
        ("MINIFLUX_API_KEY", "***"),
        ("MINIFLUX_DB_PASSWORD", "changeme_miniflux_db"),
        ("MINIFLUX_ADMIN_PASSWORD", "changeme_admin"),
        ("OUTPUT_DB_PASSWORD", "changeme_output_db"),
    ],
)
def test_placeholder_credentials_are_rejected(setting, value):
    result = _import_processor(**{setting: value})
    _assert_configuration_error(result, setting)
    assert "placeholder" in result.stderr


def test_placeholder_password_in_database_url_is_rejected():
    result = _import_processor(
        OUTPUT_DB_URL="postgresql://newsagent:changeme_output_db@postgres-output:5432/news_output"
    )
    _assert_configuration_error(result, "OUTPUT_DB_PASSWORD")
    assert "placeholder" in result.stderr
