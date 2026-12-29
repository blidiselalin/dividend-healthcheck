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
    assert settings["server"]["address"] == "127.0.0.1"
    assert "--server.address=0.0.0.0" in app["command"]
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
    assert app["ports"] == ["127.0.0.1:8501:8501"]
    postgres = compose["services"]["postgres"]
    assert postgres["ports"] == ["127.0.0.1:5432:5432"]
    assert "pg_isready -h 127.0.0.1 " in postgres["healthcheck"]["test"][1]
    postgres_password = postgres["environment"]["POSTGRES_PASSWORD"]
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


@pytest.mark.parametrize("failure", ["", "postgres", "verify-backup", "app", "schema"])
def test_updater_waits_for_database_backup_and_app_before_syncing(tmp_path, failure):
    project = tmp_path / "project"
    (project / "scripts").mkdir(parents=True)
    updater = project / "scripts/update_cloud_docker.sh"
    updater.write_bytes((ROOT / "scripts/update_cloud_docker.sh").read_bytes())
    (project / "migrations").mkdir()
    for version in ("001_initial", "019_account_update"):
        (project / "migrations" / f"{version}.sql").touch()

    docker = tmp_path / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
case "$2" in
  config|build|ps|logs) step="$2" ;;
  up)
    if [[ "${@: -1}" == postgres ]]; then
      [[ "$*" == *'--no-recreate --wait'* ]] || exit 30
      step=postgres
    else
      [[ "$*" == *'--no-deps --wait'* ]] || exit 31
      step=app
    fi
    ;;
  exec)
    case "$*" in
      *pg_dump*) step=backup ;;
      *pg_restore*) step=verify-backup ;;
      *psql*) step=schema ;;
      *--sync-portfolio*) step=sync ;;
      *) exit 32 ;;
    esac
    ;;
  *) exit 33 ;;
esac
printf '%s\\n' "$step" >> "$DEPLOY_LOG"
if [[ "$step" == "$DEPLOY_FAILURE" && "$step" != schema ]]; then
  exit 34
fi
case "$step" in
  backup) printf 'test dump' ;;
  verify-backup) [[ "$(cat)" == 'test dump' ]] || exit 35 ;;
  schema)
    printf '%s\\n' 001_initial
    if [[ "$DEPLOY_FAILURE" != schema ]]; then
      printf '%s\\n' 019_account_update
    fi
    ;;
esac
"""
    )
    docker.chmod(0o755)
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\nprintf "health\\n" >> "$DEPLOY_LOG"\n')
    curl.chmod(0o755)
    log = tmp_path / "deploy.log"

    result = subprocess.run(
        ["bash", str(updater), "--no-pull", "--sync-portfolio"],
        env=dict(
            os.environ,
            HOME=str(tmp_path),
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            DEPLOY_LOG=str(log),
            DEPLOY_FAILURE=failure,
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    steps = ["config", "build", "postgres", "backup", "verify-backup", "app", "schema", "health"]
    if failure:
        expected = steps[: steps.index(failure) + 1] + ["ps", "logs"]
    else:
        expected = [*steps, "ps", "sync"]
    assert log.read_text().splitlines() == expected, result.stderr
    assert (result.returncode != 0) == bool(failure), result.stdout
    backups = list((tmp_path / "dividendscope-backups").glob("*"))
    if failure in {"postgres", "verify-backup"}:
        assert backups == []
    else:
        assert len(backups) == 1
        assert backups[0].suffix == ".dump"
        assert backups[0].read_text() == "test dump"
        assert backups[0].stat().st_mode & 0o777 == 0o600


def test_updater_runs_the_script_from_the_pulled_release(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    updater = scripts / "update_cloud_docker.sh"
    updater.write_bytes((ROOT / "scripts/update_cloud_docker.sh").read_bytes())
    (scripts / "next-update.sh").write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*"\n')
    git = tmp_path / "git"
    git.write_text(
        '#!/usr/bin/env bash\nset -e\n[[ "$*" == "pull --ff-only origin main" ]]\n'
        "mv scripts/next-update.sh scripts/update_cloud_docker.sh\n"
    )
    git.chmod(0o755)

    result = subprocess.run(
        ["bash", str(updater), "--ingest"],
        env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "--no-pull --ingest"


@pytest.mark.parametrize("explicit_local", [False, True])
def test_laptop_launcher_opens_the_local_stack(tmp_path, explicit_local):
    project = tmp_path / "project checkout"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    launcher = scripts / "deploy_from_local.sh"
    launcher.write_bytes((ROOT / "scripts/deploy_from_local.sh").read_bytes())
    (scripts / "update_cloud_docker.sh").write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$PWD" "$@"\n'
    )
    flags = ["--local"] if explicit_local else []
    if explicit_local:
        (project / "deploy.env").write_text("exit 30\n")
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"SSH_HOST", "GCP_PROJECT", "GCP_INSTANCE", "GCP_ZONE", "DEPLOY_METHOD"}
    }
    result = subprocess.run(
        ["bash", str(launcher), *flags, "--sync-portfolio"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    checkout, *args = result.stdout.splitlines()
    assert Path(checkout).resolve() == project.resolve()
    assert args == ["--local", "--sync-portfolio"]


def test_local_updater_checks_docker_context_before_connecting(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/usr/bin/env bash\n[[ "$1 $2" == "context inspect" ]] || exit 31\n'
        "printf 'ssh://fixture.invalid\\n'\n"
    )
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/update_cloud_docker.sh"), "--local"],
        env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 1
    assert "Select a local Docker context" in result.stderr


@pytest.mark.parametrize("remote_path", ["", "/"])
def test_rsync_requires_a_project_checkout(tmp_path, remote_path):
    launcher = tmp_path / "scripts/deploy_from_local.sh"
    launcher.parent.mkdir()
    launcher.write_bytes((ROOT / "scripts/deploy_from_local.sh").read_bytes())
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\nexit 0\n")
    ssh.chmod(0o755)
    rsync = tmp_path / "rsync"
    rsync.write_text('#!/bin/sh\ntouch "$RSYNC_MARKER"\n')
    rsync.chmod(0o755)
    marker = tmp_path / "rsync-called"
    result = subprocess.run(
        ["bash", str(launcher), "--rsync"],
        env=dict(
            os.environ,
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            SSH_HOST="fixture@fixture.invalid",
            REMOTE_APP_FULL_PATH=remote_path,
            RSYNC_MARKER=str(marker),
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "checkout" in result.stderr
    assert not marker.exists()


def test_local_patch_deploy_updates_source_and_can_be_retried(tmp_path):
    laptop = tmp_path / "laptop"
    (laptop / "scripts").mkdir(parents=True)
    deploy = laptop / "scripts/deploy_from_local.sh"
    deploy.write_bytes((ROOT / "scripts/deploy_from_local.sh").read_bytes())
    remote = tmp_path / "vm checkout"
    (remote / "scripts").mkdir(parents=True)
    (remote / "scripts/update_cloud_docker.sh").write_text(
        '#!/usr/bin/env bash\nprintf "%s %s\\n" "$(cat release.txt)" "$*" >> "$DEPLOY_LOG"\n'
    )
    (remote / ".streamlit").mkdir()
    secrets = remote / ".streamlit/secrets.toml"
    secrets.write_text("vm-only fixture")
    release = remote / "release.txt"
    release.write_text("before\n")
    patch_file = tmp_path / "update.patch"
    patch_file.write_text(
        "diff --git a/release.txt b/release.txt\n"
        "--- a/release.txt\n+++ b/release.txt\n@@ -1 +1 @@\n-before\n+after\n"
    )
    ssh = tmp_path / "ssh"
    ssh.write_text('#!/usr/bin/env bash\nexec bash -c "${!#}"\n')
    ssh.chmod(0o755)
    log = tmp_path / "remote.log"

    def run_update():
        return subprocess.run(
            ["bash", str(deploy), "--patch", patch_file.name, "--sync-portfolio"],
            cwd=tmp_path,
            env=dict(
                os.environ,
                PATH=f"{tmp_path}:{os.environ['PATH']}",
                HOME=str(tmp_path),
                SSH_HOST="fixture@fixture.invalid",
                REMOTE_APP_FULL_PATH=str(remote),
                DEPLOY_LOG=str(log),
            ),
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    for _ in range(2):
        result = run_update()
        assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["after --no-pull --sync-portfolio"] * 2
    assert release.read_text() == "after\n"
    assert secrets.read_text() == "vm-only fixture"

    release.write_text("incompatible\n")
    result = run_update()
    assert result.returncode != 0
    assert release.read_text() == "incompatible\n"
    assert log.read_text().splitlines() == ["after --no-pull --sync-portfolio"] * 2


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


@pytest.mark.parametrize(
    ("auth_disable", "expected"),
    [("1", 0), ("TrUe", 0), ("YES", 0), ("0", 1)],
)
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
    if expected:
        assert "Set a unique POSTGRES_PASSWORD for hosted use." in result.stdout
