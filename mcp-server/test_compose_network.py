import json
import os
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def _render_mcp_service(**overrides):
    env = os.environ.copy()
    env.update(
        MINIFLUX_DB_PASSWORD="test_miniflux",
        MINIFLUX_ADMIN_PASSWORD="test_admin",
        OUTPUT_DB_PASSWORD="test_output",
    )
    env.pop("MCP_BIND_ADDRESS", None)
    env.pop("MCP_PORT", None)
    env.update(overrides)

    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    config = json.loads(result.stdout)
    return config["services"]["mcp-server"]


def _published_port(service, published):
    return next(
        port
        for port in service["ports"]
        if str(port["published"]) == str(published)
    )


def test_mcp_defaults_to_loopback():
    service = _render_mcp_service()

    port = _published_port(service, 8100)

    assert port["host_ip"] == "127.0.0.1"
    assert port["target"] == 8100


def test_mcp_bind_address_can_expose_lan():
    service = _render_mcp_service(MCP_BIND_ADDRESS="0.0.0.0")

    port = _published_port(service, 8100)

    assert port["host_ip"] == "0.0.0.0"


def test_mcp_host_port_does_not_change_container_port():
    service = _render_mcp_service(
        MCP_BIND_ADDRESS="0.0.0.0",
        MCP_PORT="18100",
    )

    port = _published_port(service, 18100)

    assert port["host_ip"] == "0.0.0.0"
    assert port["target"] == 8100
    assert str(service["environment"]["MCP_PORT"]) == "8100"
