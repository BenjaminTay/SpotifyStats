from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PRODUCTION = ROOT / "deploy" / "production"


def test_docker_build_context_excludes_all_personal_data() -> None:
    source = (ROOT / ".dockerignore").read_text()
    lines = {line.strip() for line in source.splitlines() if line.strip()}

    assert "data" in lines
    assert "backups" in lines
    assert ".env" in lines
    assert "backend/tests" in lines
    assert "frontend/src/tests" in lines
    assert "frontend/**/*.test.*" in lines
    assert {
        "**/*.db",
        "**/*.db-wal",
        "**/*.db-shm",
        "**/*.db-journal",
        "**/*.sqlite",
        "**/*.sqlite-wal",
        "**/*.sqlite-shm",
        "**/*.sqlite-journal",
        "**/*.sqlite.pre-*",
        "**/*.sqlite3",
        "**/*.sqlite3-wal",
        "**/*.sqlite3-shm",
        "**/*.sqlite3-journal",
        "**/*.sqlite3.pre-*",
    } <= lines

    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY data/" not in dockerfile
    assert "python scripts/validate_container_image.py /app" in dockerfile


def test_container_image_gate_detects_sqlite_payload(tmp_path: Path) -> None:
    gate = ROOT / "scripts" / "validate_container_image.py"
    clean = subprocess.run(
        [sys.executable, str(gate), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
    )
    assert clean.returncode == 0

    database = tmp_path / "nested" / "fixture.bin"
    database.parent.mkdir()
    conn = sqlite3.connect(database)
    conn.execute("CREATE TABLE facts(value TEXT)")
    conn.commit()
    conn.close()

    dirty = subprocess.run(
        [sys.executable, str(gate), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
    )
    assert dirty.returncode == 1
    assert "nested/fixture.bin" in dirty.stderr


def test_production_backend_bounds_ram_and_combined_ram_swap() -> None:
    compose = yaml.safe_load((PRODUCTION / "compose.yml").read_text())
    backend = compose["services"]["backend"]
    assert backend["mem_limit"] == "2g"
    assert backend["memswap_limit"] == "2816m"


def test_production_compose_exposes_only_profile_selected_loopback_ports() -> None:
    compose = yaml.safe_load((PRODUCTION / "compose.yml").read_text())
    services = compose["services"]

    assert "ports" not in services["backend"]
    assert services["web"]["profiles"] == ["full", "dual"]
    assert services["public-web"]["profiles"] == ["showcase", "dual"]
    assert services["web"]["ports"] == ["127.0.0.1:${APP_GATEWAY_PORT:-3001}:3000"]
    assert services["public-web"]["ports"] == ["127.0.0.1:${PUBLIC_GATEWAY_PORT:-3002}:3000"]
    assert services["web"]["depends_on"]["backend"]["condition"] == "service_healthy"
    assert services["public-web"]["depends_on"]["backend"]["condition"] == "service_healthy"
    assert (
        "./private-nginx.conf.template:/etc/nginx/templates/default.conf.template:ro"
        in services["web"]["volumes"]
    )
    assert (
        "./public-nginx.conf.template:/etc/nginx/templates/default.conf.template:ro"
        in services["public-web"]["volumes"]
    )
    assert (
        "./secrets/showcase.htpasswd:/etc/nginx/auth/showcase.htpasswd:ro"
        in services["public-web"]["volumes"]
    )
    assert (
        "./showcase-access-entrypoint.sh:/docker-entrypoint.d/15-showcase-access.sh:ro"
        in services["public-web"]["volumes"]
    )
    assert services["public-web"]["environment"]["SHOWCASE_ACCESS_MODE"] == (
        "${SHOWCASE_ACCESS_MODE:-protected}"
    )


def test_production_data_is_one_host_persistent_mount_and_one_backend() -> None:
    compose = yaml.safe_load((PRODUCTION / "compose.yml").read_text())
    services = compose["services"]
    backend = services["backend"]

    assert "./data:/app/data" in backend["volumes"]
    assert "./backups:/var/backups/spotify-stats" in backend["volumes"]
    assert backend["environment"]["FRONTEND_ORIGIN"].startswith("${APP_PUBLIC_URL")
    assert backend["environment"]["SPOTIFY_REDIRECT_URI"].endswith("/api/spotify/auth/callback")
    assert backend["environment"]["SPOTIFY_STATS_RELEASE_SHA"].startswith("${IMAGE_TAG")
    assert all("/app/data" not in volume for volume in services["web"]["volumes"])
    assert all("/app/data" not in volume for volume in services["public-web"]["volumes"])


def test_production_gateways_use_runtime_secret_templates() -> None:
    compose = yaml.safe_load((PRODUCTION / "compose.yml").read_text())
    backend = compose["services"]["backend"]

    assert backend["environment"]["SPOTIFY_STATS_TRUSTED_GATEWAY_REQUIRED"] == (
        "${SPOTIFY_STATS_TRUSTED_GATEWAY_REQUIRED:-1}"
    )
    assert "SPOTIFY_STATS_GATEWAY_TOKEN" in backend["environment"]

    for service in ("web", "public-web"):
        environment = compose["services"][service]["environment"]
        assert environment["NGINX_ENVSUBST_FILTER"] == "^SPOTIFY_STATS_GATEWAY_TOKEN$"
        assert "SPOTIFY_STATS_GATEWAY_TOKEN" in environment

    private_nginx = (PRODUCTION / "private-nginx.conf.template").read_text()
    public_nginx = (PRODUCTION / "public-nginx.conf.template").read_text()
    for nginx in (private_nginx, public_nginx):
        assert 'X-SpotifyStats-Gateway-Token "${SPOTIFY_STATS_GATEWAY_TOKEN}"' in nginx
        assert "replace-with" not in nginx
    assert "X-SpotifyStats-Surface private-admin" in private_nginx
    assert "X-SpotifyStats-Surface public-readonly" in public_nginx


def test_public_gateway_keeps_defence_in_depth_rules() -> None:
    public_nginx = (PRODUCTION / "public-nginx.conf.template").read_text()

    assert 'X-Robots-Tag "noindex, nofollow, noarchive"' in public_nginx
    assert "client_max_body_size 1m" in public_nginx
    assert "ai-insights" in public_nginx
    assert (
        "versus/(track|album|artist)(/(personal-stats|personal-ranks))?|release-cycle/compare"
        in public_nginx
    )
    assert "limit_except GET HEAD OPTIONS {" in public_nginx
    assert "location = /docs" in public_nginx
    assert "location = /openapi.json" in public_nginx
    assert "include /etc/nginx/includes/showcase-access.conf" in public_nginx
    assert "location = /api/health" in public_nginx
    assert "auth_basic off" in public_nginx
    assert "location /covers/" in public_nginx
    assert "proxy_hide_header Cache-Control" not in public_nginx

    access_entrypoint = (PRODUCTION / "showcase-access-entrypoint.sh").read_text()
    assert 'mode="${SHOWCASE_ACCESS_MODE:-protected}"' in access_entrypoint
    assert 'auth_basic "SpotifyStats Showcase"' in access_entrypoint
    assert "auth_basic off" in access_entrypoint


def test_deployment_scripts_manage_modes_without_external_ingress() -> None:
    deploy = (PRODUCTION / "deploy.sh").read_text()
    verify = (PRODUCTION / "verify.sh").read_text()
    rollback = (PRODUCTION / "rollback.sh").read_text()
    switch = (PRODUCTION / "set-deployment-mode.sh").read_text()
    access_switch = (PRODUCTION / "set-showcase-access-mode.sh").read_text()

    assert "full|showcase|dual" in deploy
    assert "SPOTIFY_STATS_GATEWAY_TOKEN" in deploy
    assert "openssl rand -hex 32" in deploy
    assert "previous-image-tag" in deploy
    assert "previous-deployment-mode" in deploy
    assert "previous-image-source" in deploy
    assert "current-image-source" in deploy
    assert "--image-source registry|local" in deploy
    assert 'compose_mode "$mode" up -d --pull never' in deploy
    assert "verify_local_release_image" in deploy
    assert 'rollback_image_source="local"' in deploy
    assert "local 发布前无法验证当前版本的本机回滚镜像" in deploy
    assert 'exec "$DEPLOY_DIR/deploy.sh" "$target_tag"' in rollback
    assert '--image-source "$target_image_source"' in rollback
    assert 'exec "$DEPLOY_DIR/deploy.sh" "$image_tag" --mode "$mode"' in switch
    assert "public-readonly" in deploy
    assert "private-admin" in deploy
    assert "PRAGMA integrity_check" in deploy
    assert "HTTP $write_status，预期 403" in deploy
    assert "unauthenticated_status" in deploy
    assert "showcase-auth.sh" in deploy
    assert "SHOWCASE_ACCESS_MODE" in deploy
    assert "protected|public" in access_switch
    assert "force-recreate public-web" in access_switch
    assert "verify.sh" in access_switch

    for source in (deploy, verify, rollback, switch, access_switch):
        assert "tailscale " not in source.lower()
        assert " funnel " not in source.lower()


def test_release_restore_and_backup_guardrails_remain() -> None:
    deploy = (PRODUCTION / "deploy.sh").read_text()
    restore = (PRODUCTION / "restore.sh").read_text()
    backup = (PRODUCTION / "backup.sh").read_text()
    tailscale = (PRODUCTION / "configure-tailscale.sh").read_text()
    public_funnel = (PRODUCTION / "configure-public-funnel.sh").read_text()

    assert "backup.sh" in deploy
    assert '"http://127.0.0.1:$port/api/health"' in deploy
    assert "--confirm" in restore
    assert "PRAGMA integrity_check" in restore
    assert "DEPLOYMENT_MODE" in restore
    assert "source.backup(target)" in backup
    assert "tailscale serve --bg" in tailscale
    assert "funnel" not in tailscale.lower()
    assert "tailscale funnel --bg --https=8443" in public_funnel
    assert '"surface":"public-readonly"' in public_funnel
    assert "HTTP $status" in public_funnel

    timer = (PRODUCTION / "install-backup-timer.sh").read_text()
    assert "Persistent=true" in timer
    assert "spotify-stats-backup.timer" in timer


def test_workflow_transports_one_exact_sha_before_touching_production() -> None:
    workflow = (ROOT / ".github" / "workflows" / "production-release.yml").read_text()

    assert "NGINX_CONFIG=deploy/production/nginx.conf" in workflow
    assert "timeout-minutes: 20" in workflow
    assert "timeout-minutes: 35" in workflow
    assert workflow.count("load: true") == 2
    assert workflow.count("provenance: false") == 2
    assert workflow.count("org.opencontainers.image.revision=${{ github.sha }}") == 2
    assert "docker image save" in workflow
    assert "actions/upload-artifact@v4" in workflow
    assert "actions/download-artifact@v4" in workflow
    assert "retention-days: 1" in workflow
    assert "build-artifact" in workflow
    assert "transfer-image-artifact.sh" in workflow
    assert "manifest_sha256" in workflow
    assert "missing_bytes" in workflow
    assert "transferred_wire_bytes" in workflow
    assert "publish-release-images.sh' '$GITHUB_SHA' release" in workflow
    assert "live-containers.before" in workflow
    assert "live-containers.after" in workflow
    assert "cmp --silent" in workflow
    assert "Configure serial registry uploads" not in workflow
    assert "max-concurrent-uploads" not in workflow
    assert "docker/login-action" not in workflow
    assert "push: true" not in workflow
    assert "validate_deployment_profiles:" in workflow
    assert "mode: [full, showcase, dual]" in workflow
    assert "private-nginx.conf.template" in workflow
    assert "public-nginx.conf.template" in workflow
    assert "set-deployment-mode.sh" in workflow
    assert "showcase-auth.sh" in workflow
    assert "showcase-access-entrypoint.sh" in workflow
    assert "set-showcase-access-mode.sh" in workflow
    assert "temporary-showcase.sh" in workflow
    assert "validate-deployment-config.sh" in workflow
    assert "./deploy.sh '${{ github.sha }}' --image-source registry" in workflow
    assert "--mode" not in workflow.split("Deploy commit", 1)[1]
    assert workflow.index("Transfer only missing CAS blobs") < workflow.index("Deploy commit")
    assert workflow.index("Publish and digest-pull exact TCR release images") < workflow.index(
        "Deploy commit"
    )
    assert workflow.index("Deploy commit") < workflow.index(
        "Activate CAS current and previous retention after successful deploy"
    )
    assert workflow.index(
        "Activate CAS current and previous retention after successful deploy"
    ) < workflow.index("Clean successful release staging directory")


def test_backend_image_uses_split_runtime_dependency_layers() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    development = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    quality_workflow = (ROOT / ".github" / "workflows" / "reusable-quality-checks.yml").read_text(
        encoding="utf-8"
    )

    runtime_files = (
        "requirements-analytics.txt",
        "requirements-api.txt",
        "requirements-features.txt",
        "requirements-search.txt",
    )
    for requirement_file in runtime_files:
        assert f"COPY {requirement_file} ." in dockerfile
        assert f"RUN pip install --no-cache-dir -r {requirement_file}" in dockerfile
        assert f"-r {requirement_file}" in development

    layer_offsets = [dockerfile.index(f"COPY {path} .") for path in runtime_files]
    assert layer_offsets == sorted(layer_offsets)
    assert dockerfile.index("COPY requirements-search.txt .") < dockerfile.index(
        "COPY backend/ ./backend/"
    )

    search = (ROOT / "requirements-search.txt").read_text(encoding="utf-8")
    assert search.splitlines() == ["opencc-python-reimplemented==0.1.7"]
    assert all(
        "opencc-python-reimplemented" not in (ROOT / path).read_text(encoding="utf-8")
        for path in runtime_files[:-1]
    )
    runtime_requirements = "\n".join(
        (ROOT / path).read_text(encoding="utf-8") for path in runtime_files
    )
    assert "pytest" not in runtime_requirements
    assert "ruff" not in runtime_requirements

    backend_stage = dockerfile.split("FROM node:22-alpine AS frontend", 1)[0]
    assert "pytest" not in backend_stage
    assert "ruff" not in backend_stage
    assert "COPY requirements.txt" not in backend_stage
    assert "pytest>=8.0.0" in development
    assert "ruff>=0.1.0" in development
    assert ".venv/bin/pip install -r requirements.txt" in quality_workflow


def test_temporary_showcase_is_pinned_access_aware_and_not_persistent() -> None:
    auth = (PRODUCTION / "showcase-auth.sh").read_text()
    tunnel = (PRODUCTION / "temporary-showcase.sh").read_text()

    assert "openssl rand -hex 16" in auth
    assert "showcase.credentials" in auth
    assert "showcase.htpasswd" in auth
    assert "chmod 600" in auth
    assert "chmod 644" in auth
    assert 'CLOUDFLARED_VERSION="2026.8.0"' in tunnel
    assert 'CLOUDFLARED_SHA256="14ecae0d' in tunnel
    assert "127.0.0.1:3002" in tunnel
    assert 'set-deployment-mode.sh" dual' in tunnel
    assert "SHOWCASE_ACCESS_MODE" in tunnel
    assert 'access_mode" == "public"' in tunnel
    assert 'systemctl disable "$SERVICE_NAME"' in tunnel
    assert "systemctl enable" not in tunnel
    assert "tailscale " not in tunnel.lower()


def test_production_environment_template_contains_no_real_secret() -> None:
    template = (PRODUCTION / ".env.example").read_text()

    assert "DEPLOYMENT_MODE=full" in template
    assert "SHOWCASE_ACCESS_MODE=protected" in template
    assert "SPOTIFY_STATS_TOKEN_KEY=replace-with" in template
    assert "SPOTIFY_STATS_GATEWAY_TOKEN=replace-with" in template
    assert "SPOTIFY_STATS_TRUSTED_GATEWAY_REQUIRED=1" in template
    assert re.search(r"SPOTIFY_CLIENT_ID=\s*$", template, re.MULTILINE)
    assert re.search(r"SPOTIFY_CLIENT_SECRET=\s*$", template, re.MULTILINE)
