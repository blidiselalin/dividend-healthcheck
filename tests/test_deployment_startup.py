"""Deployment must keep browser protections and stop after a failed migration."""
# ruff: noqa: S101

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import tomllib
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_container_config_preserves_browser_protections_and_runtime_secrets():
    settings = tomllib.loads((ROOT / ".streamlit/config.toml").read_text())
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    app = compose["services"]["dividendscope"]
    assert settings["server"]["enableCORS"] is True
    assert settings["server"]["enableXsrfProtection"] is True
    for command in (" ".join(app["command"]), (ROOT / "Dockerfile").read_text()):
        assert "--server.enableCORS=false" not in command
        assert "--server.enableXsrfProtection=false" not in command
    assert "./.streamlit:/app/.streamlit:ro" in app["volumes"]
    assert ".streamlit/secrets.toml" in (ROOT / ".dockerignore").read_text().splitlines()
    secrets_example = tomllib.loads((ROOT / ".streamlit/secrets.toml.example").read_text())
    assert secrets_example["auth"]["test_user_enabled"] is False
    assert secrets_example["auth"]["redirect_uri"] == "https://YOUR-DOMAIN/oauth2callback"
    assert all(port.startswith("127.0.0.1:") for port in app["ports"])
    postgres_password = compose["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"]
    database_url = app["environment"]["DATABASE_URL"]
    password_fallback = "${POSTGRES_PASSWORD:-${DIVIDENDSCOPE_AUTH_DISABLE:+dividendscope}}"
    assert postgres_password == password_fallback
    assert password_fallback in database_url
    assert "${POSTGRES_PASSWORD:-dividendscope}" not in postgres_password
    assert "${POSTGRES_PASSWORD:-dividendscope}" not in database_url
    assert (
        app["build"]["args"]["DIVIDENDSCOPE_VERSION"] == "${DIVIDENDSCOPE_VERSION:-0.1.0-alpha.1}"
    )
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert 'org.opencontainers.image.version="${DIVIDENDSCOPE_VERSION}"' in dockerfile
    assert "DividendScope v{APP_VERSION} · Alpha" in (ROOT / "app.py").read_text()


def test_public_alpha_badge_exposes_runtime_version(monkeypatch):
    from config import APP_VERSION
    from ui import design_system

    rendered: list[str] = []
    monkeypatch.setattr(design_system, "render_html", rendered.append)
    design_system.render_beta_badge()
    assert len(rendered) == 1
    assert f"v{APP_VERSION}" in rendered[0]


@pytest.mark.parametrize("migration_exit", [0, 17])
def test_entrypoint_runs_app_only_after_successful_migration(tmp_path, migration_exit):
    executable = tmp_path / "python"
    executable.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-m" ] && [ "$2" = "db" ]; then\n'
        '  exit "$MIGRATION_EXIT"\n'
        "fi\n"
        "exit 1\n"
    )
    executable.chmod(0o755)
    marker = tmp_path / "app-started"
    environment = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        DIVIDENDSCOPE_DATA_DIR=str(tmp_path / "data"),
        MIGRATION_EXIT=str(migration_exit),
        APP_MARKER=str(marker),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/docker-entrypoint.sh"), "sh", "-c", 'touch "$APP_MARKER"'],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == migration_exit
    assert marker.exists() is (migration_exit == 0)


@pytest.mark.parametrize(("auth_disable", "expected"), [("1", 0), ("0", 1)])
def test_default_compose_password_requires_local_bypass(tmp_path, auth_disable, expected):
    executable = tmp_path / "python"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    environment = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        DATABASE_URL="postgresql://dividendscope:dividendscope@postgres:5432/dividendscope",
        DIVIDENDSCOPE_AUTH_DISABLE=auth_disable,
        DIVIDENDSCOPE_DATA_DIR=str(tmp_path / "data"),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/docker-entrypoint.sh"), "true"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected
