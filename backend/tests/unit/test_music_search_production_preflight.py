from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml  # type: ignore[import-untyped]

from backend.core.db import _BILLBOARD_AGGREGATION_BUILDER_VERSION
from backend.core.migrations import LATEST_SCHEMA_VERSION
from backend.domains.metadata.track_credits import TRACK_CREDIT_POLICY_VERSION
from backend.domains.music_search.context import MUSIC_SEARCH_SNAPSHOT_BUILDER_VERSION
from backend.domains.playback.logical_timeline import LISTENING_DURATION_POLICY_VERSION
from scripts.rebuild_music_search_derived_data import _success_report

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PRODUCTION = ROOT / "deploy" / "production"
BUILDER_VERSION = MUSIC_SEARCH_SNAPSHOT_BUILDER_VERSION
# The standalone production preflight validates the L3/search release baseline,
# while the runtime gate separately requires the repository's latest schema.
REQUIRED_MUSIC_SEARCH_MIGRATION = 69
AGGREGATION_BUILDER_VERSION = _BILLBOARD_AGGREGATION_BUILDER_VERSION
VARIANTS = ((2, True), (3, True), (2, False), (3, False))


def test_preflight_builder_contracts_match_backend_and_reject_previous_versions(tmp_path):
    database, rebuild_report, _ = _build_preflight_fixture(tmp_path)
    spec = importlib.util.spec_from_file_location(
        "aggregation_policy_preflight", PRODUCTION / "validate-music-search-preflight.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.EXPECTED_BUILDER_VERSION == MUSIC_SEARCH_SNAPSHOT_BUILDER_VERSION
    assert module.EXPECTED_AGGREGATION_BUILDER_VERSION == AGGREGATION_BUILDER_VERSION
    payload = json.loads(rebuild_report.read_text())
    semantic, variants = module.validate_rebuild_report(payload)
    module.validate_database(database, semantic, variants)
    payload["builder"]["snapshot_builder_version"] = "music_search_snapshot_v12_logical_event_count"
    with pytest.raises(SystemExit, match="snapshot report builder version is not current"):
        module.validate_rebuild_report(payload)
    with sqlite3.connect(database) as conn:
        conn.execute(
            "UPDATE music_search_snapshot_meta SET builder_version=?",
            ("music_search_snapshot_v12_logical_event_count",),
        )
    with pytest.raises(SystemExit, match="database has a non-current snapshot builder"):
        module.validate_database(database, semantic, variants)
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE music_search_snapshot_meta SET builder_version=?", (BUILDER_VERSION,))
    with sqlite3.connect(database) as conn:
        conn.execute(
            "UPDATE agg_config SET value='billboard_aggregation_v4_all_duration' WHERE key='builder_version'"
        )
    with pytest.raises(SystemExit, match="Billboard aggregation builder is not current"):
        module.validate_database(database, semantic, variants)


@pytest.mark.parametrize("stale_source", ["report", "aggregate"])
def test_preflight_rejects_previous_credit_policy_even_with_ready_old_builder(
    tmp_path, stale_source
):
    database, rebuild_report, _ = _build_preflight_fixture(tmp_path)
    spec = importlib.util.spec_from_file_location(
        "credit_policy_preflight", PRODUCTION / "validate-music-search-preflight.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.EXPECTED_TRACK_CREDIT_POLICY_VERSION == TRACK_CREDIT_POLICY_VERSION
    payload = json.loads(rebuild_report.read_text())
    if stale_source == "report":
        payload["builder"]["track_credit_policy"] = "previous-credit-policy"
        with pytest.raises(SystemExit, match="snapshot report track credit policy is not current"):
            module.validate_rebuild_report(payload)
    else:
        with sqlite3.connect(database) as conn:
            conn.execute("DELETE FROM agg_config WHERE key='track_credit_policy'")
        semantic, variants = module.validate_rebuild_report(payload)
        with pytest.raises(SystemExit, match="track credit policy is not current"):
            module.validate_database(database, semantic, variants)


def _build_preflight_fixture(
    tmp_path: Path,
    *,
    orphan: bool = False,
    wrong_fingerprint: bool = False,
) -> tuple[Path, Path, Path]:
    database = tmp_path / "preflight-copy.db"
    conn = sqlite3.connect(database)
    conn.executescript(
        """
        CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE music_search_snapshot_meta(
            snapshot_key TEXT PRIMARY KEY,
            filter_fingerprint TEXT NOT NULL,
            semantic_base_key TEXT,
            merge_level INTEGER,
            dynamic_threshold INTEGER,
            status TEXT,
            builder_version TEXT
        );
        CREATE TABLE music_search_entity_context(
            snapshot_key TEXT NOT NULL,
            entity_key TEXT NOT NULL
        );
        CREATE TABLE agg_config(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE agg_weekly_tracks(play_count INTEGER, total_ms INTEGER);
        CREATE TABLE agg_weekly_albums(play_count INTEGER, total_ms INTEGER);
        CREATE TABLE agg_weekly_artists(play_count INTEGER, total_ms INTEGER);
        INSERT INTO agg_config(key, value) VALUES
            ('listening_duration_policy_version', 'all_music_intervals_v1');
        INSERT INTO agg_weekly_tracks VALUES (1, 30000);
        INSERT INTO agg_weekly_albums VALUES (1, 30000);
        INSERT INTO agg_weekly_artists VALUES (1, 30000);
        """
    )
    conn.execute(
        "INSERT INTO agg_config(key,value) VALUES ('builder_version',?)",
        (AGGREGATION_BUILDER_VERSION,),
    )
    conn.execute(
        "INSERT INTO agg_config(key,value) VALUES ('track_credit_policy',?)",
        (TRACK_CREDIT_POLICY_VERSION,),
    )
    migrations = [
        (35, "search identity split"),
        (36, "search candidate ngram index"),
        (42, "music search incremental lineage"),
        (REQUIRED_MUSIC_SEARCH_MIGRATION, "music search owner normalization"),
    ]
    if LATEST_SCHEMA_VERSION != REQUIRED_MUSIC_SEARCH_MIGRATION:
        migrations.append((LATEST_SCHEMA_VERSION, "current schema"))
    conn.executemany(
        "INSERT INTO schema_migrations(version, name) VALUES (?, ?)",
        migrations,
    )
    for index, (merge_level, dynamic_threshold) in enumerate(VARIANTS):
        snapshot_key = f"snapshot-{index}"
        fingerprint = f"fingerprint-{index}"
        database_fingerprint = (
            "wrong-fingerprint" if wrong_fingerprint and index == 0 else fingerprint
        )
        conn.execute(
            """INSERT INTO music_search_snapshot_meta(
                   snapshot_key, filter_fingerprint, semantic_base_key, merge_level,
                   dynamic_threshold, status, builder_version
               ) VALUES (?, ?, 'semantic-base', ?, ?, 'ready', ?)""",
            (
                snapshot_key,
                database_fingerprint,
                merge_level,
                int(dynamic_threshold),
                BUILDER_VERSION,
            ),
        )
        conn.execute(
            "INSERT INTO music_search_entity_context(snapshot_key, entity_key) VALUES (?, ?)",
            (snapshot_key, f"track:{index}"),
        )
    if orphan:
        conn.execute(
            "INSERT INTO music_search_entity_context(snapshot_key, entity_key) "
            "VALUES ('missing-snapshot', 'track:orphan')"
        )
    conn.commit()
    conn.close()

    rebuild_report = tmp_path / "rebuild.json"
    raw_report = {
        "index": {"status": "ready"},
        "snapshot_set": {
            "status": "ready",
            "semantic_base_key": "semantic-base",
            "ready_count": 4,
            "failed_count": 0,
            "duration_ms": 1.0,
            "variants": [
                {
                    "merge_level": merge_level,
                    "dynamic_threshold": dynamic_threshold,
                    "status": "ready",
                    "builder_version": BUILDER_VERSION,
                    "filter_fingerprint": f"fingerprint-{index}",
                    "entity_count": 1,
                    "duration_ms": 0.1,
                }
                for index, (merge_level, dynamic_threshold) in enumerate(VARIANTS)
            ],
        },
    }
    report = _success_report(
        raw_report,
        require_all_ready=True,
        prior_inventory={},
        base_counts={
            "row_count": 4,
            "unique_fingerprint_count": 4,
            "duplicate_fingerprint_count": 0,
        },
        migration={
            "applied_version": LATEST_SCHEMA_VERSION,
            "target_version": LATEST_SCHEMA_VERSION,
            "applied_count": LATEST_SCHEMA_VERSION,
            "expected_count": LATEST_SCHEMA_VERSION,
            "missing_count": 0,
            "up_to_date": True,
        },
        elapsed_ms=2.0,
        storage={
            "before": {"database_bytes": 1, "wal_bytes": 0, "combined_bytes": 1},
            "after": {"database_bytes": 2, "wal_bytes": 0, "combined_bytes": 2},
            "delta": {"database_bytes": 1, "wal_bytes": 0, "combined_bytes": 1},
        },
    )
    rebuild_report.write_text(
        json.dumps(report),
        encoding="utf-8",
    )
    capacity_report = tmp_path / "capacity.json"
    capacity_report.write_text(
        json.dumps(
            {
                "requirements": {
                    "minimum_available_memory_mib": 2560,
                    "required_disk_bytes_before": 1024**3,
                    "required_disk_bytes_after": 1024**3,
                },
                "before": {
                    "available_memory_bytes": 4 * 1024**3,
                    "available_disk_bytes": 8 * 1024**3,
                },
                "after": {
                    "available_memory_bytes": 3 * 1024**3,
                    "available_disk_bytes": 7 * 1024**3,
                },
                "passed": True,
            }
        ),
        encoding="utf-8",
    )
    return database, rebuild_report, capacity_report


def test_preflight_validator_requires_migration_variants_builder_and_zero_orphans(
    tmp_path: Path,
) -> None:
    database, rebuild_report, capacity_report = _build_preflight_fixture(tmp_path)
    output = tmp_path / "validated.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(PRODUCTION / "validate-music-search-preflight.py"),
            "--db-path",
            str(database),
            "--rebuild-report",
            str(rebuild_report),
            "--capacity-report",
            str(capacity_report),
            "--json-output",
            str(output),
        ],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "ready"
    assert "snapshot_set" not in payload
    assert payload["gate"]["all_four_ready"] is True
    assert payload["host_capacity"]["passed"] is True
    assert payload["production_validation"] == {
        "builder_version": BUILDER_VERSION,
        "context_orphan_count": 0,
        "aggregation_builder_version": AGGREGATION_BUILDER_VERSION,
        "listening_duration_policy_version": LISTENING_DURATION_POLICY_VERSION,
        "track_credit_policy": TRACK_CREDIT_POLICY_VERSION,
        "aggregation_rows": {"tracks": 1, "albums": 1, "artists": 1},
        "integrity_check": "ok",
        "required_migration_version": REQUIRED_MUSIC_SEARCH_MIGRATION,
        "required_migration_applied": True,
        "ready_variants": 4,
        "required_variants": 4,
    }


def test_preflight_validator_fails_on_context_orphan(tmp_path: Path) -> None:
    database, rebuild_report, capacity_report = _build_preflight_fixture(tmp_path, orphan=True)
    output = tmp_path / "invalid.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(PRODUCTION / "validate-music-search-preflight.py"),
            "--db-path",
            str(database),
            "--rebuild-report",
            str(rebuild_report),
            "--capacity-report",
            str(capacity_report),
            "--json-output",
            str(output),
        ],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 1
    assert "context orphan count is not zero" in completed.stderr
    assert not output.exists()


def test_preflight_validator_requires_music_search_lineage_migration(tmp_path: Path) -> None:
    database, rebuild_report, capacity_report = _build_preflight_fixture(tmp_path)
    conn = sqlite3.connect(database)
    conn.execute(
        "DELETE FROM schema_migrations WHERE version=?",
        (REQUIRED_MUSIC_SEARCH_MIGRATION,),
    )
    conn.commit()
    conn.close()
    output = tmp_path / "missing-current-migration.json"

    completed = subprocess.run(
        [
            sys.executable,
            str(PRODUCTION / "validate-music-search-preflight.py"),
            "--db-path",
            str(database),
            "--rebuild-report",
            str(rebuild_report),
            "--capacity-report",
            str(capacity_report),
            "--json-output",
            str(output),
        ],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 1
    assert f"migration {REQUIRED_MUSIC_SEARCH_MIGRATION} is not applied" in completed.stderr
    assert not output.exists()


def test_preflight_validator_fails_on_current_fingerprint_mismatch(tmp_path: Path) -> None:
    database, rebuild_report, capacity_report = _build_preflight_fixture(
        tmp_path, wrong_fingerprint=True
    )
    output = tmp_path / "invalid-fingerprint.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(PRODUCTION / "validate-music-search-preflight.py"),
            "--db-path",
            str(database),
            "--rebuild-report",
            str(rebuild_report),
            "--capacity-report",
            str(capacity_report),
            "--json-output",
            str(output),
        ],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 1
    assert "fingerprints do not match" in completed.stderr
    assert not output.exists()


def test_preflight_validator_rejects_legacy_billboard_duration_semantics(
    tmp_path: Path,
) -> None:
    database, rebuild_report, capacity_report = _build_preflight_fixture(tmp_path)
    conn = sqlite3.connect(database)
    conn.execute(
        "UPDATE agg_config SET value='billboard_aggregation_v3_l1' WHERE key='builder_version'"
    )
    conn.commit()
    conn.close()
    output = tmp_path / "legacy-billboard.json"

    completed = subprocess.run(
        [
            sys.executable,
            str(PRODUCTION / "validate-music-search-preflight.py"),
            "--db-path",
            str(database),
            "--rebuild-report",
            str(rebuild_report),
            "--capacity-report",
            str(capacity_report),
            "--json-output",
            str(output),
        ],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 1
    assert "Billboard aggregation builder is not current" in completed.stderr
    assert not output.exists()


def test_capacity_helpers_use_memavailable_and_four_database_copies() -> None:
    module_path = PRODUCTION / "music_search_preflight_capacity.py"
    spec = importlib.util.spec_from_file_location("music_search_preflight_capacity", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.parse_mem_available_bytes("MemTotal: 1 kB\nMemAvailable: 2621440 kB\n") == (
        2560 * 1024 * 1024
    )
    assert module.required_disk_bytes(10) == 1024**3
    assert module.required_disk_bytes(512 * 1024**2) == 2 * 1024**3


@pytest.mark.parametrize("size", [16 * 1024**2, 1_401_888_768])
def test_release_space_counts_backup_and_staging_copy_before_writing(
    tmp_path, monkeypatch, capsys, size
):
    path = PRODUCTION / "music_search_preflight_capacity.py"
    spec = importlib.util.spec_from_file_location("music_search_preflight_capacity", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    (tmp_path / "data").mkdir()
    db = tmp_path / "data/spotify_stats.db"
    with db.open("wb") as handle:
        handle.truncate(size)
    base = 2 * size + max(1024**3, 4 * size)
    required = base + 1024**3
    sample = SimpleNamespace(free=base)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda p: sample)
    with pytest.raises(SystemExit, match="short by 1024 MiB"):
        module.check_release_space(tmp_path)
    sample.free = required - 1
    with pytest.raises(SystemExit, match="short by 1 MiB"):
        module.check_release_space(tmp_path)
    sample.free = required
    module.check_release_space(tmp_path)
    log = capsys.readouterr().out
    assert f"required={(required + 1024**2 - 1) // 1024**2} MiB" in log
    assert "safety=1024 MiB" in log
    assert module.required_disk_bytes(size) == max(1024**3, 4 * size)
    assert not (tmp_path / "backups").exists()
    deploy = (PRODUCTION / "deploy.sh").read_text()
    assert deploy.index("check_release_space(Path") < deploy.index("SPOTIFY_STATS_BACKUP_NAME=")


def test_capacity_helper_can_parse_macos_vm_stat() -> None:
    module_path = PRODUCTION / "music_search_preflight_capacity.py"
    spec = importlib.util.spec_from_file_location("music_search_preflight_capacity", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    vm_stat = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free: 100.
Pages inactive: 200.
Pages speculative: 30.
Pages purgeable: 20.
Pages active: 999.
"""
    assert module.parse_vm_stat_available_bytes(vm_stat) == 350 * 16384


def test_preflight_shell_requires_explicit_resolved_copy_and_never_targets_live_data(
    tmp_path: Path,
) -> None:
    deployment = tmp_path / "production"
    deployment.mkdir()
    script = deployment / "preflight-music-search.sh"
    shutil.copy2(PRODUCTION / "preflight-music-search.sh", script)
    script.chmod(0o700)

    missing = subprocess.run(
        [
            str(script),
            "--db-copy",
            str(tmp_path / "missing.db"),
            "--json-report",
            str(tmp_path / "report.json"),
            "--image",
            "registry.invalid/backend:abc1234",
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    assert missing.returncode == 2
    assert "路径无法完整解析" in missing.stderr

    live_data = deployment / "data"
    live_data.mkdir()
    live_database = live_data / "spotify_stats.db"
    live_database.write_bytes(b"not-opened-before-safety-check")
    live = subprocess.run(
        [
            str(script),
            "--db-copy",
            str(live_database),
            "--json-report",
            str(tmp_path / "report.json"),
            "--image",
            "registry.invalid/backend:abc1234",
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    assert live.returncode == 2
    assert "真实数据库" in live.stderr


def test_production_deploy_stages_search_before_atomic_database_promotion() -> None:
    deploy = (PRODUCTION / "deploy.sh").read_text(encoding="utf-8")
    preflight = (PRODUCTION / "preflight-music-search.sh").read_text(encoding="utf-8")
    verify = (PRODUCTION / "verify.sh").read_text(encoding="utf-8")
    runtime_gate = (PRODUCTION / "verify-music-search-runtime.py").read_text(encoding="utf-8")

    assert "pull_mode_for_tag" in deploy
    assert "SPOTIFY_STATS_BACKUP_NAME" in deploy
    assert 'preflight-music-search.sh"' in deploy
    assert "compose_all stop backend" in deploy
    assert "cmp -s" in deploy
    assert "rebase_music_search_preflight.py" in deploy
    assert "生产数据库仅发生非搜索写入" in deploy
    assert 'compare_status="$?"' in deploy
    assert '"$compare_status" -ne 1' in deploy
    assert "停服后的源数据库副本无法比较" in deploy
    assert "src=$release_backup_path,dst=/baseline.db,readonly" in deploy
    assert "src=$quiescent_database,dst=/quiescent.db" in deploy
    assert "src=$staged_database,dst=/staged.db" in deploy
    assert 'install -m 600 /dev/null "$output_path"' in deploy
    assert "docker run --rm --init --network none" in deploy
    assert 'source_dir = Path("/tmp/offline-source")' in deploy
    backup = deploy.split("create_offline_backup() {", 1)[1].split("replace_live_database() {", 1)[
        0
    ]
    assert 'local database_name="${3:-spotify_stats.db}"' in backup
    assert (
        'database_name not in {"spotify_stats.db", "analysis_cache.db", "billboard_cache.db"}'
        in backup
    )
    assert 'for name in (database_name, database_name + "-wal", database_name + "-shm")' in backup
    assert "copyfile(mounted, source_dir / name)" in backup
    assert "src=$DEPLOY_DIR/data,dst=/source,readonly" in backup
    assert "?mode=ro" in backup
    assert "source.backup(target)" in backup
    assert "PRAGMA integrity_check" in backup
    assert 'integrity != "ok"' in backup
    assert 'rm -f -- "$output_path" "$output_path-journal"' in backup
    assert '"$output_path-wal" "$output_path-shm"' in backup
    assert 'target_path = "/tmp/spotify_stats.backup.db"' in deploy
    assert "sys.stdout.buffer.write(chunk)" in deploy
    assert "离线备份容器执行失败；已移除未完成副本" in deploy
    assert "replace_live_database" in deploy
    assert "database_promoted" in deploy
    assert "正在恢复发布前 SQLite 备份" in deploy
    release_flow = deploy.split('backend_was_running="false"', 1)[1]
    assert release_flow.index('preflight-music-search.sh"') < release_flow.index(
        "compose_all stop backend"
    )
    assert release_flow.index("compose_all stop backend") < release_flow.index(
        'replace_live_database "$staged_database"'
    )

    assert "--require-all-ready" in preflight
    assert "--statistics-reuse-only" in preflight
    assert "SPOTIFY_STATS_SEARCH_STARTUP_REBUILD=0" in preflight
    assert "--db-copy" in preflight
    assert '"$production_data_dir"/*' in preflight
    assert "SEARCH_PREFLIGHT_MIN_AVAILABLE_MIB" in preflight
    assert "--phase before" in preflight
    assert "--phase after" in preflight
    assert '--name "$container_name"' in preflight
    assert "prepare_music_search_resume.py" in preflight
    assert "音乐搜索续建副本判定" in preflight
    assert "ready_snapshot_rows" in preflight
    assert "--resume-db" in deploy
    assert "检测到仍在运行的音乐搜索副本重建容器" in preflight
    assert "音乐搜索候选维护与统计复用校验仍在运行" in preflight
    assert "音乐搜索预检失败摘要" in preflight
    assert "error.get('stage')" in preflight
    assert "error.get('type')" in preflight
    assert "error.get('message')" not in preflight
    assert "trap terminate HUP INT TERM" in preflight
    assert 'sudo chown -- "$host_uid:$host_gid" "$resume_db_path"' in preflight
    assert '! -r "$resume_db_path" || ! -w "$resume_db_path"' in preflight
    assert preflight.count('--user "$host_uid:$host_gid"') == 2
    assert '[[ -L "$resume_db_path" ]]' in preflight
    assert "--statistics-reuse-only" in preflight
    assert "SEARCH_PREFLIGHT_REUSE_MIN_AVAILABLE_MIB" in deploy
    assert "${search_preflight_min_mib:-640}" in deploy
    assert "verify-music-search-runtime.py" in verify
    assert "PROJECT_ROOT" in runtime_gate
    assert "LATEST_SCHEMA_VERSION" in runtime_gate
    assert "version=?" in runtime_gate
    assert "filter_fingerprint" in runtime_gate
    assert "context orphan count is not zero" in runtime_gate
    assert "_verify_live_search_semantics" in runtime_gate
    assert 'target.match_quality == "fuzzy"' in runtime_gate
    assert "expand_chinese_search_variants" in runtime_gate
    assert '"short_cjk": short_cjk_status' in runtime_gate
    assert "semantic_smoke_ms" in runtime_gate


def test_runtime_gate_bootstrap_supports_production_stdin_execution() -> None:
    runtime_gate = (PRODUCTION / "verify-music-search-runtime.py").read_text(encoding="utf-8")
    bootstrap = runtime_gate.split("from backend.core.db", 1)[0]

    completed = subprocess.run(
        [sys.executable, "-"],
        cwd=ROOT,
        input=f"{bootstrap}\nprint(PROJECT_ROOT)\n",
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert Path(completed.stdout.strip()) == ROOT


def test_release_safety_explicitly_propagates_runtime_gate_failures() -> None:
    deploy = (PRODUCTION / "deploy.sh").read_text(encoding="utf-8")
    release_safety = deploy.split("release_is_safe() {", 1)[1].split(
        "restore_previous_release() {", 1
    )[0]

    assert "exec -T backend python - <<'PY' || return 1" in release_safety
    assert '< "$DEPLOY_DIR/verify-music-search-runtime.py" || return 1' in release_safety


def test_production_compose_and_workflow_ship_search_release_gates() -> None:
    compose = yaml.safe_load((PRODUCTION / "compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["backend"]["environment"]
    assert environment["SPOTIFY_STATS_SEARCH_STARTUP_REBUILD"] == (
        "${SPOTIFY_STATS_SEARCH_STARTUP_REBUILD:-1}"
    )
    env_template = (PRODUCTION / ".env.example").read_text(encoding="utf-8")
    assert "SPOTIFY_STATS_SEARCH_STARTUP_REBUILD=1" in env_template
    assert "SEARCH_PREFLIGHT_MIN_AVAILABLE_MIB=2304" in env_template
    assert "SEARCH_PREFLIGHT_REUSE_MIN_AVAILABLE_MIB=640" in env_template

    workflow = (ROOT / ".github" / "workflows" / "production-release.yml").read_text(
        encoding="utf-8"
    )
    assert "timeout-minutes: 35" in workflow
    assert "preflight-music-search.sh" in workflow
    assert "validate-music-search-preflight.py" in workflow
    assert "music_search_preflight_capacity.py" in workflow
    assert "verify-music-search-runtime.py" in workflow


def test_one_time_statistics_bootstrap_is_manual_resumable_and_never_deploys() -> None:
    bootstrap = (PRODUCTION / "bootstrap-music-search-statistics.sh").read_text(encoding="utf-8")
    helper = (PRODUCTION / "prepare-music-search-bootstrap-resume.py").read_text(encoding="utf-8")
    workflow = (
        ROOT / ".github" / "workflows" / "one-time-search-snapshot-bootstrap.yml"
    ).read_text(encoding="utf-8")
    production_workflow = (ROOT / ".github" / "workflows" / "production-release.yml").read_text(
        encoding="utf-8"
    )

    assert "workflow_dispatch:" in workflow
    assert "push:" not in workflow
    assert "timeout-minutes: 45" in workflow
    assert "timeout --signal=TERM --kill-after=30s 38m" in workflow
    assert "docker ps --no-trunc" in workflow
    assert "cmp --silent" in workflow
    assert "retention-days: 1" in workflow
    assert 'gate["all_four_ready"] is True' in workflow
    assert "ready_variant_count']}/4 ready" in workflow
    assert "all_six_ready" not in workflow
    assert "one-time-search-snapshot-bootstrap.yml" in production_workflow
    assert "INITIALIZE_SEARCH_SNAPSHOTS" in workflow
    assert "restart_current_backend:" in workflow
    assert "compose restart backend" in workflow
    assert '[[ "$after_id" == "$before_id" ]]' in workflow
    assert '[[ "$after_image" == "$before_image" ]]' in workflow
    assert '[[ "$health" == "healthy" ]]' in workflow
    assert "for attempt in {1..5}" in workflow
    assert "ConnectTimeout=20" in workflow
    assert "ServerAliveCountMax=3" in workflow
    assert '[[ "$attempt" -eq 5 ]]' in workflow
    assert "bootstrap-music-search-statistics.sh" in production_workflow
    assert "prepare-music-search-bootstrap-resume.py" in production_workflow

    assert "source.backup(target)" in bootstrap
    assert "--require-all-ready" in bootstrap
    assert "build_aggregations" in bootstrap
    assert "dynamic_threshold=True" in bootstrap
    assert "一次性四变体搜索统计构建开始" in bootstrap
    assert "--statistics-reuse-only" not in bootstrap
    assert "compose_all stop" not in bootstrap
    assert "replace_live_database" not in bootstrap
    assert "deploy.sh" not in bootstrap
    assert "music-search-resume.db" in bootstrap
    assert "同源部分成果" in bootstrap
    assert "for capacity_attempt in {1..10}" in bootstrap
    assert '[[ "$capacity_attempt" -lt 10 ]]' in bootstrap
    assert "sleep 15" in bootstrap
    assert "容量在有界等待后仍不满足" in bootstrap
    assert "src=$DEPLOY_DIR,dst=/bootstrap" not in bootstrap
    assert "src=$PREPARE_HELPER" in bootstrap
    assert 'sudo chown -- "$host_uid:$host_gid" "$baseline_path"' in bootstrap
    assert bootstrap.count('--user "$host_uid:$host_gid"') == 3
    assert "source_equivalent_partial_statistics_resume" in helper
    assert "ALLOWED_PARTIAL_STATUSES" in helper
    assert 'gate["all_four_ready"]' in workflow
    assert "/4 ready" in workflow
    assert "all_six_ready" not in workflow
