"""Post-import derived data maintenance pipeline."""

from __future__ import annotations

import time
from typing import Any

from backend.core.db import (
    build_aggregations,
    build_aggregations_for_replaced_weeks,
    build_aggregations_for_weeks,
    get_db,
)
from backend.core.native_memory import maintenance_memory_slot
from backend.domains.imports.change_set import PlaybackChangeSet
from backend.domains.metadata.import_health import build_import_health_report
from backend.domains.metadata.spotify_refresh import (
    MetadataRefreshScope,
    refresh_missing_spotify_metadata,
)
from backend.domains.music_search.revisions import MusicSearchRevisionKind
from backend.domains.playback.album_composition_auto_merge import (
    apply_album_composition_plan,
    plan_album_composition_merges,
)
from backend.domains.playback.album_project_auto_merge import (
    apply_album_project_auto_merge_plan,
    plan_album_project_auto_merges,
)
from backend.domains.playback.album_projects import rebuild_album_projects_for_impact
from backend.domains.playback.l3_album_attribution import (
    apply_l3_album_attribution_plan,
    reconcile_l3_album_attribution_dependencies,
)
from backend.domains.settings.repository import SettingsRepository
from backend.providers.spotify.client import SpotifyProvider
from backend.services.billboard_snapshot_service import enqueue_billboard_snapshot_rebuild
from backend.services.cover_cache_service import enqueue_missing_cover_downloads
from backend.services.music_search_maintenance_service import (
    build_shared_full_music_search_plan,
    mark_music_search_for_rebuild,
    rebuild_current_music_search_derived_data,
    schedule_current_music_search_derived_data_rebuild,
)


def _progress(progress_callback, message: str, pct: float) -> None:
    if progress_callback:
        progress_callback(message, pct)


@maintenance_memory_slot()
def run_post_streaming_import_maintenance(
    progress_callback=None,
    *,
    defer_music_search_snapshots: bool = False,
    change_set: PlaybackChangeSet | None = None,
) -> dict[str, Any]:
    """Refresh metadata, rebuild derived statistics, and invalidate runtime caches."""
    conn = get_db(readonly=False)
    try:
        provider = SpotifyProvider()
        token = provider.get_cc_token()

        _progress(progress_callback, "刷新 Spotify 元数据...", 0.72)
        targeted_change = change_set is not None and change_set.strategy in {
            "incremental",
            "reconcile",
        }
        metadata_scope = (
            MetadataRefreshScope(
                generation_id=change_set.generation_id,
                track_ids=change_set.track_ids,
                album_ids=change_set.album_ids,
                artist_ids=change_set.artist_ids,
                spotify_track_ids=change_set.spotify_track_ids,
                spotify_album_ids=change_set.spotify_album_ids,
            )
            if targeted_change and change_set is not None
            else None
        )
        metadata_started = time.perf_counter()
        metadata_report = refresh_missing_spotify_metadata(
            conn,
            provider=provider,
            access_token=token,
            progress_callback=lambda message, _pct: _progress(progress_callback, message, 0.76),
            scope=metadata_scope,
            defer_credit_rebuild=True,
        )
        metadata_seconds = time.perf_counter() - metadata_started

        _progress(progress_callback, "补齐并排队下载缺失封面...", 0.79)
        cover_started = time.perf_counter()
        cover_report = enqueue_missing_cover_downloads(
            conn,
            album_ids=(
                change_set.album_ids
                | metadata_report.local_album_ids_relinked
                | metadata_report.local_album_ids_updated
                if metadata_scope is not None and change_set is not None
                else None
            ),
            artist_ids=(
                change_set.artist_ids | metadata_report.local_artist_ids_updated
                if metadata_scope is not None and change_set is not None
                else None
            ),
        )
        cover_seconds = time.perf_counter() - cover_started

        _progress(progress_callback, "同步基础曲目身份...", 0.80)
        grouping_started = time.perf_counter()
        from backend.domains.metadata.track_identity import (
            synchronize_track_identity_projection,
        )

        # Import-time L3 attribution is based on played works. Do not expand
        # the active identity universe with stale dimension-only tracks that
        # have no playback evidence; full governance callers keep the default
        # all-track projection behavior.
        synchronize_track_identity_projection(conn, played_only=True)
        groups_created, members_added = _auto_group_tracks_by_spotify_id(
            conn,
            track_ids=(change_set.track_ids if change_set is not None else None),
            spotify_track_ids=(change_set.spotify_track_ids if change_set is not None else None),
        )
        grouping_seconds = time.perf_counter() - grouping_started

        _progress(progress_callback, "重建 album projects...", 0.84)
        album_projects_started = time.perf_counter()
        album_project_report = rebuild_album_projects_for_impact(
            conn,
            local_album_ids=(
                change_set.album_ids
                | metadata_report.local_album_ids_relinked
                | metadata_report.local_album_ids_updated
                if targeted_change and change_set is not None
                else ()
            ),
            spotify_album_ids=metadata_report.spotify_album_ids_updated,
            spotify_track_ids=metadata_report.spotify_track_ids_updated,
            impact_scope_exact=targeted_change and metadata_report.impact_scope_exact,
            has_deletions=bool(change_set and change_set.removed_count),
        )
        album_merge_report = apply_album_project_auto_merge_plan(
            conn,
            plan_album_project_auto_merges(conn),
            commit=True,
        )
        album_composition_report = apply_album_composition_plan(
            conn,
            plan_album_composition_merges(conn),
            commit=True,
        )
        # A fresh Spotify snapshot can introduce albums whose automatic
        # project membership is not present until the impact-scoped project
        # repair runs. Resolve only proven ``uncovered`` L3 works here;
        # conflicts and invalid manual overrides remain hard failures.
        attribution_plan = reconcile_l3_album_attribution_dependencies(
            conn,
            include_unplayed=False,
        )
        if attribution_plan.issues:
            raise RuntimeError(
                "post-import L3 album attribution has unresolved issues: "
                f"{len(attribution_plan.issues)}"
            )
        attribution_report = apply_l3_album_attribution_plan(
            conn,
            attribution_plan,
            commit=True,
            include_unplayed=False,
        )
        album_projects_seconds = time.perf_counter() - album_projects_started

        _progress(progress_callback, "重建 Billboard 预聚合...", 0.9)
        settings = SettingsRepository(conn).load_all()
        aggregations_started = time.perf_counter()
        min_ms = int(settings.get("min_ms", 30_000))
        music_only = bool(settings.get("music_only", True))
        week_start_dow = int(settings.get("bb_week_start_dow", 4))
        week_start_hour = int(settings.get("bb_week_start_hour", 0))
        max_merge_gap_minutes = int(settings.get("max_merge_gap_minutes", 5))
        expected_generation_id = change_set.generation_id if change_set is not None else None
        if change_set is not None and change_set.strategy == "incremental":
            agg_results = build_aggregations_for_weeks(
                set(change_set.billboard_weeks),
                change_generation_id=change_set.generation_id,
                previous_dataset_digest=change_set.previous_dataset_digest,
                billboard_scope_exact=change_set.billboard_scope_exact,
                min_ms=min_ms,
                music_only=music_only,
                week_start_dow=week_start_dow,
                week_start_hour=week_start_hour,
                dynamic_threshold=True,
                max_merge_gap_minutes=max_merge_gap_minutes,
                expected_generation_id=expected_generation_id,
            )
        elif change_set is not None and change_set.strategy == "reconcile":
            active_state = conn.execute(
                """SELECT active_generation_id, dataset_digest
                   FROM playback_import_state WHERE state_id=1"""
            ).fetchone()
            if (
                active_state is None
                or str(active_state["active_generation_id"] or "") != change_set.generation_id
                or not active_state["dataset_digest"]
            ):
                raise RuntimeError("active reconcile facts do not match the maintenance scope")
            agg_results = build_aggregations_for_replaced_weeks(
                set(change_set.billboard_weeks),
                replacement_scope_exact=change_set.billboard_scope_exact,
                expected_generation_id=change_set.generation_id,
                expected_dataset_digest=str(active_state["dataset_digest"]),
                previous_dataset_digest=change_set.previous_dataset_digest,
                min_ms=min_ms,
                music_only=music_only,
                week_start_dow=week_start_dow,
                week_start_hour=week_start_hour,
                dynamic_threshold=True,
                max_merge_gap_minutes=max_merge_gap_minutes,
            )
        else:
            agg_results = build_aggregations(
                min_ms=min_ms,
                music_only=music_only,
                week_start_dow=week_start_dow,
                week_start_hour=week_start_hour,
                dynamic_threshold=True,
                max_merge_gap_minutes=max_merge_gap_minutes,
                expected_generation_id=expected_generation_id,
            )
        aggregations_seconds = time.perf_counter() - aggregations_started

        revision_kinds: list[MusicSearchRevisionKind] = [
            "playback",
            "billboard",
            "candidate",
        ]
        if any(
            (
                metadata_report.tracks_updated,
                metadata_report.albums_updated,
                metadata_report.artists_updated,
                metadata_report.artist_searches_updated,
                metadata_report.album_links_backfilled,
            )
        ):
            revision_kinds.append("metadata")
        mark_music_search_for_rebuild(
            reason="streaming import maintenance published",
            documents=True,
            revision_kinds=tuple(revision_kinds),
            conn=conn,
        )
        shared_full_search_plan = (
            build_shared_full_music_search_plan(
                conn,
                change_set=change_set,
            )
            if change_set is not None
            else None
        )

        _progress(progress_callback, "核验导入派生数据...", 0.93)
        health = build_import_health_report(conn)

        # build_aggregations() has already invalidated the previous generation.
        # Warm the two interactive surfaces before the long exact-search job
        # is allowed to compete for CPU and SQLite reads.
        _progress(progress_callback, "预热首页与最新完整榜单...", 0.95)
        from backend.core.warmup import prewarm_import_critical_caches

        prewarm_import_critical_caches()

        if defer_music_search_snapshots:
            _progress(progress_callback, "更新音乐查找索引，精确快照转入后台...", 0.98)
            search_report = schedule_current_music_search_derived_data_rebuild(
                conn,
                rebuild_documents=True,
                prewarm_yearly_review=True,
                shared_full_snapshot_plan=shared_full_search_plan,
            )
        else:
            _progress(progress_callback, "重建音乐查找索引与精确快照...", 0.98)
            search_report = rebuild_current_music_search_derived_data(
                conn,
                rebuild_documents=True,
                shared_full_snapshot_plan=shared_full_search_plan,
            )
        if search_report["status"] not in {"ready", "warming"}:
            snapshot_set = search_report["snapshot_set"]
            raise RuntimeError(
                "music-search snapshot set incomplete after import: "
                f"ready={snapshot_set['ready_count']} failed={snapshot_set['failed_count']}"
            )

        from backend.services.billboard_snapshot_service import (
            enqueue_billboard_snapshot_rebuild,
        )

        billboard_snapshot_job_id = enqueue_billboard_snapshot_rebuild(
            "streaming import maintenance published",
            conn=conn,
        )

        status = "ok"
        if not metadata_report.provider_available or metadata_report.errors:
            status = "partial"
        if health["unresolved_recent_tracks"] or health["unresolved_recent_albums"]:
            status = "partial"

        return {
            "maintenance_status": status,
            "tracks_metadata_requested": metadata_report.tracks_requested,
            "tracks_metadata_updated": metadata_report.tracks_updated,
            "track_credit_evidence_requested": getattr(
                metadata_report, "credit_evidence_requested", 0
            ),
            "track_credit_evidence_observed": getattr(
                metadata_report, "credit_evidence_observed", 0
            ),
            "track_credit_evidence_changed": getattr(metadata_report, "credit_evidence_changed", 0),
            "track_credit_evidence_unchanged": getattr(
                metadata_report, "credit_evidence_unchanged", 0
            ),
            "track_credit_evidence_failed": getattr(metadata_report, "credit_evidence_failed", 0),
            "track_credit_evidence_lkg": getattr(metadata_report, "credit_evidence_lkg", 0),
            "track_credit_evidence_missing": getattr(metadata_report, "credit_evidence_missing", 0),
            "albums_metadata_requested": metadata_report.albums_requested,
            "albums_metadata_updated": metadata_report.albums_updated,
            "artists_metadata_requested": metadata_report.artists_requested,
            "artists_metadata_updated": metadata_report.artists_updated,
            "artist_cover_searches_requested": metadata_report.artist_searches_requested,
            "artist_cover_searches_updated": metadata_report.artist_searches_updated,
            "album_links_backfilled": metadata_report.album_links_backfilled,
            "cover_album_urls_synced": cover_report.album_urls_synced,
            "cover_artist_urls_synced": cover_report.artist_urls_synced,
            "cover_missing_albums": cover_report.missing_albums,
            "cover_missing_artists": cover_report.missing_artists,
            "cover_download_jobs_enqueued": cover_report.jobs_enqueued,
            "cover_sources_scanned": cover_report.sources_scanned,
            "cover_stale_sources": cover_report.stale_sources,
            "metadata_errors": list(metadata_report.errors),
            "track_groups_created": groups_created,
            "track_group_members_added": members_added,
            "album_projects_rebuilt": True,
            "album_project_rebuild_strategy": album_project_report.strategy,
            "album_project_rebuild_fallback_reason": album_project_report.fallback_reason,
            "album_project_affected_albums": album_project_report.affected_album_count,
            "album_project_affected_projects": album_project_report.affected_project_count,
            "maintenance_scope": (
                change_set.strategy
                if metadata_scope is not None and change_set is not None
                else "full"
            ),
            "changed_entity_count": change_set.entity_count if change_set is not None else None,
            "changed_years": sorted(change_set.years) if change_set is not None else [],
            "changed_billboard_weeks": (
                sorted(change_set.billboard_weeks) if change_set is not None else []
            ),
            "metadata_seconds": round(metadata_seconds, 3),
            "cover_seconds": round(cover_seconds, 3),
            "track_grouping_seconds": round(grouping_seconds, 3),
            "album_projects_seconds": round(album_projects_seconds, 3),
            "album_projects_auto_merged": album_merge_report.projects_merged,
            "album_composition_groups_created": album_composition_report.groups_created,
            "l3_album_attributions": attribution_report.decision_count,
            "l3_album_attribution_revision": attribution_report.attribution_revision,
            "aggregations_seconds": round(aggregations_seconds, 3),
            "agg_track_wks": agg_results.get("tracks", 0),
            "agg_album_wks": agg_results.get("albums", 0),
            "agg_artist_wks": agg_results.get("artists", 0),
            "aggregation_build_strategy": agg_results.get("build_strategy", "full"),
            "aggregation_fallback_reason": agg_results.get("fallback_reason"),
            "music_search_index_status": (search_report.get("index") or {}).get("status", "ready"),
            "music_search_snapshot_status": search_report["snapshot"]["status"],
            "music_search_snapshot_entities": search_report["snapshot"]["entity_count"],
            "music_search_snapshot_ready_count": search_report["snapshot_set"]["ready_count"],
            "music_search_snapshot_failed_count": search_report["snapshot_set"]["failed_count"],
            "music_search_snapshot_job_id": search_report.get("job_id"),
            "music_search_snapshot_strategy": search_report["snapshot_set"].get("strategy", "full"),
            "billboard_snapshot_job_id": billboard_snapshot_job_id,
            **health,
        }
    finally:
        conn.close()


def _auto_group_tracks_by_spotify_id(
    conn,
    *,
    track_ids: frozenset[int] | None = None,
    spotify_track_ids: frozenset[str] | None = None,
) -> tuple[int, int]:
    """Compatibility entrypoint for machine-first L2 title reconciliation.

    The historical function name is retained for callers, but Spotify ID alone
    still never creates an L2 relation. The current planner uses canonical
    artist plus normalized title (and conservative ISRC fallback), reconciles
    the complete group set in one transaction, and leaves downstream rebuilding
    to the import maintenance batch.
    """

    del track_ids, spotify_track_ids
    required = {
        "track_l1_identities",
        "track_l1_source_links",
        "track_group_l1_members",
        "track_identity_state",
        "track_artists",
    }
    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if not required.issubset(tables):
        return (0, 0)
    from backend.domains.metadata.l2_track_auto_merge import apply_l2_track_merge_plan
    from backend.domains.metadata.l3_track_auto_merge import apply_l3_track_merge_plan

    l2_report = apply_l2_track_merge_plan(conn, commit=False)
    l3_report = apply_l3_track_merge_plan(conn, commit=False)
    return (
        int(l2_report.get("groups_created", 0)) + int(l3_report.get("groups_created", 0)),
        int(l2_report.get("members_added", 0)) + int(l3_report.get("members_added", 0)),
    )


def run_import_maintenance_stage(
    stage: str,
    change_set: PlaybackChangeSet,
    prior_outputs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Run one durable import-maintenance stage with its own connection."""

    conn = get_db(readonly=False)
    try:
        targeted = change_set.strategy in {"incremental", "reconcile"}
        metadata = prior_outputs.get("metadata") or {}
        if stage == "metadata":
            provider = SpotifyProvider()
            metadata_report = refresh_missing_spotify_metadata(
                conn,
                provider=provider,
                access_token=provider.get_cc_token(),
                defer_credit_rebuild=True,
                scope=(
                    MetadataRefreshScope(
                        generation_id=change_set.generation_id,
                        track_ids=change_set.track_ids,
                        album_ids=change_set.album_ids,
                        artist_ids=change_set.artist_ids,
                        spotify_track_ids=change_set.spotify_track_ids,
                        spotify_album_ids=change_set.spotify_album_ids,
                    )
                    if targeted
                    else None
                ),
            )
            conn.commit()
            return {
                "status": (
                    "partial"
                    if metadata_report.errors or not metadata_report.provider_available
                    else "ready"
                ),
                "provider_available": metadata_report.provider_available,
                "track_credit_application_pending": metadata_report.credit_application_pending,
                "track_credit_application_blocked": metadata_report.credit_application_blocked,
                "track_credit_application_revision": metadata_report.credit_application_revision,
                "errors": list(metadata_report.errors),
                "tracks_updated": metadata_report.tracks_updated,
                "track_credit_evidence_requested": getattr(
                    metadata_report, "credit_evidence_requested", 0
                ),
                "track_credit_evidence_observed": getattr(
                    metadata_report, "credit_evidence_observed", 0
                ),
                "track_credit_evidence_changed": getattr(
                    metadata_report, "credit_evidence_changed", 0
                ),
                "track_credit_evidence_unchanged": getattr(
                    metadata_report, "credit_evidence_unchanged", 0
                ),
                "track_credit_evidence_failed": getattr(
                    metadata_report, "credit_evidence_failed", 0
                ),
                "track_credit_evidence_lkg": getattr(metadata_report, "credit_evidence_lkg", 0),
                "track_credit_evidence_missing": getattr(
                    metadata_report, "credit_evidence_missing", 0
                ),
                "albums_updated": metadata_report.albums_updated,
                "artists_updated": metadata_report.artists_updated,
                "artist_searches_updated": metadata_report.artist_searches_updated,
                "album_links_backfilled": metadata_report.album_links_backfilled,
                "spotify_track_ids_updated": sorted(metadata_report.spotify_track_ids_updated),
                "spotify_album_ids_updated": sorted(metadata_report.spotify_album_ids_updated),
                "local_album_ids_relinked": sorted(metadata_report.local_album_ids_relinked),
                "local_album_ids_updated": sorted(metadata_report.local_album_ids_updated),
                "local_artist_ids_updated": sorted(metadata_report.local_artist_ids_updated),
                "impact_scope_exact": metadata_report.impact_scope_exact,
            }
        if stage == "identity_merge":
            from backend.domains.metadata.track_identity import (
                synchronize_track_identity_projection,
            )

            synchronize_track_identity_projection(conn, played_only=True)
            groups, members = _auto_group_tracks_by_spotify_id(
                conn,
                track_ids=change_set.track_ids,
                spotify_track_ids=change_set.spotify_track_ids,
            )
            conn.commit()
            return {"status": "ready", "groups_created": groups, "members_added": members}
        if stage == "album_project_l3":
            album_ids = change_set.album_ids | frozenset(
                int(value)
                for value in (
                    list(metadata.get("local_album_ids_relinked") or [])
                    + list(metadata.get("local_album_ids_updated") or [])
                )
            )
            project = rebuild_album_projects_for_impact(
                conn,
                local_album_ids=album_ids if targeted else (),
                spotify_album_ids=frozenset(metadata.get("spotify_album_ids_updated") or []),
                spotify_track_ids=frozenset(metadata.get("spotify_track_ids_updated") or []),
                impact_scope_exact=targeted and bool(metadata.get("impact_scope_exact")),
                has_deletions=bool(change_set.removed_count),
            )
            merged = apply_album_project_auto_merge_plan(
                conn, plan_album_project_auto_merges(conn), commit=True
            )
            composition = apply_album_composition_plan(
                conn, plan_album_composition_merges(conn), commit=True
            )
            plan = reconcile_l3_album_attribution_dependencies(conn, include_unplayed=False)
            if plan.issues:
                raise RuntimeError(
                    f"post-import L3 album attribution unresolved: {len(plan.issues)}"
                )
            attribution = apply_l3_album_attribution_plan(
                conn, plan, commit=True, include_unplayed=False
            )
            conn.commit()
            return {
                "status": "ready",
                "strategy": project.strategy,
                "fallback_reason": project.fallback_reason,
                "affected_albums": project.affected_album_count,
                "affected_projects": project.affected_project_count,
                "projects_merged": merged.projects_merged,
                "composition_groups_created": composition.groups_created,
                "l3_attributions": attribution.decision_count,
                "l3_revision": attribution.attribution_revision,
            }
        if stage == "billboard_aggregates":
            settings = SettingsRepository(conn).load_all()
            min_ms = int(settings.get("min_ms", 30_000))
            music_only = bool(settings.get("music_only", True))
            week_start_dow = int(settings.get("bb_week_start_dow", 4))
            week_start_hour = int(settings.get("bb_week_start_hour", 0))
            max_merge_gap_minutes = int(settings.get("max_merge_gap_minutes", 5))
            if change_set.strategy == "incremental":
                aggregation_report = build_aggregations_for_weeks(
                    set(change_set.billboard_weeks),
                    change_generation_id=change_set.generation_id,
                    previous_dataset_digest=change_set.previous_dataset_digest,
                    billboard_scope_exact=change_set.billboard_scope_exact,
                    min_ms=min_ms,
                    music_only=music_only,
                    week_start_dow=week_start_dow,
                    week_start_hour=week_start_hour,
                    dynamic_threshold=True,
                    max_merge_gap_minutes=max_merge_gap_minutes,
                    expected_generation_id=change_set.generation_id,
                )
            elif change_set.strategy == "reconcile":
                state = conn.execute(
                    "SELECT dataset_digest FROM playback_import_state WHERE state_id=1"
                ).fetchone()
                if state is None or not state[0]:
                    raise RuntimeError("active reconcile facts are missing")
                aggregation_report = build_aggregations_for_replaced_weeks(
                    set(change_set.billboard_weeks),
                    replacement_scope_exact=change_set.billboard_scope_exact,
                    expected_generation_id=change_set.generation_id,
                    expected_dataset_digest=str(state[0]),
                    previous_dataset_digest=change_set.previous_dataset_digest,
                    min_ms=min_ms,
                    music_only=music_only,
                    week_start_dow=week_start_dow,
                    week_start_hour=week_start_hour,
                    dynamic_threshold=True,
                    max_merge_gap_minutes=max_merge_gap_minutes,
                )
            else:
                aggregation_report = build_aggregations(
                    min_ms=min_ms,
                    music_only=music_only,
                    week_start_dow=week_start_dow,
                    week_start_hour=week_start_hour,
                    dynamic_threshold=True,
                    max_merge_gap_minutes=max_merge_gap_minutes,
                    expected_generation_id=change_set.generation_id,
                )
            conn.commit()
            return {
                "status": "ready",
                "tracks": aggregation_report.get("tracks", 0),
                "albums": aggregation_report.get("albums", 0),
                "artists": aggregation_report.get("artists", 0),
                "strategy": aggregation_report.get("build_strategy", "full"),
                "fallback_reason": aggregation_report.get("fallback_reason"),
            }
        if stage == "candidate_index":
            revision_kinds: list[MusicSearchRevisionKind] = ["playback", "billboard", "candidate"]
            if any(
                int(metadata.get(key) or 0)
                for key in (
                    "tracks_updated",
                    "albums_updated",
                    "artists_updated",
                    "artist_searches_updated",
                    "album_links_backfilled",
                )
            ):
                revision_kinds.append("metadata")
            mark_music_search_for_rebuild(
                reason="streaming import maintenance published",
                documents=True,
                revision_kinds=tuple(revision_kinds),
                conn=conn,
            )
            shared_plan = build_shared_full_music_search_plan(conn, change_set=change_set)
            search_report = schedule_current_music_search_derived_data_rebuild(
                conn,
                rebuild_documents=True,
                prewarm_yearly_review=True,
                shared_full_snapshot_plan=shared_plan,
            )
            billboard_job = enqueue_billboard_snapshot_rebuild(
                "streaming import maintenance published", conn=conn
            )
            conn.commit()
            return {
                "status": search_report["status"],
                "index": search_report.get("index"),
                "candidate_index": search_report.get("candidate_index"),
                "search_job_id": search_report.get("job_id"),
                "billboard_job_id": billboard_job,
            }
        if stage == "critical_prewarm":
            health = build_import_health_report(conn)
            if health["blockers"]:
                raise RuntimeError(
                    "post-import core health blocked: " + "; ".join(health["blockers"])
                )
            from backend.core.warmup import prewarm_import_critical_caches

            prewarm_import_critical_caches()
            return {
                "status": "ready",
                "health_status": health["status"],
                "warning_count": len(health["warnings"]),
                "blocker_count": 0,
            }
        if stage == "cover_supplemental":
            cover_report = enqueue_missing_cover_downloads(
                conn,
                album_ids=change_set.album_ids
                | frozenset(
                    int(value)
                    for value in (
                        list(metadata.get("local_album_ids_relinked") or [])
                        + list(metadata.get("local_album_ids_updated") or [])
                    )
                ),
                artist_ids=change_set.artist_ids
                | frozenset(
                    int(value) for value in (metadata.get("local_artist_ids_updated") or [])
                ),
            )
            conn.commit()
            return {
                "status": "ready",
                "jobs_enqueued": cover_report.jobs_enqueued,
                "missing_albums": cover_report.missing_albums,
                "missing_artists": cover_report.missing_artists,
            }
        raise ValueError(f"unsupported import maintenance stage: {stage}")
    finally:
        conn.close()
