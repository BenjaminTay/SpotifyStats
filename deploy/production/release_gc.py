#!/usr/bin/env python3
"""Preview or retire only SpotifyStats release tags and unreferenced local CAS files."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

import image_transport as transport

GRACE = 48 * 3600
REVISION_LABEL = "org.opencontainers.image.revision"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def regular(path):
    return path.is_file() and not path.is_symlink()


def repositories(root):
    env = dict(
        line.split("=", 1)
        for line in (root / ".env").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )
    registry = env.get("TCR_REGISTRY") or "ccr.ccs.tencentyun.com"
    namespace = env.get("TCR_NAMESPACE") or "teacher-honor"
    require(re.fullmatch(r"[A-Za-z0-9.-]+(:[0-9]+)?", registry), "invalid registry")
    names = {"api": "spotify-stats-api", "web": "spotify-stats-web"}
    result = {}
    for role, name in names.items():
        repo = env.get(role.upper() + "_REPOSITORY") or name
        require(
            repo == name and re.fullmatch(r"[a-z0-9]+([._-][a-z0-9]+)*", namespace),
            "unknown production repository",
        )
        result[role] = f"{registry}/{namespace}/{repo}"
    return result


def retained(root, revision):
    """Require two complete, matching releases. A partial rollout is not a GC boundary."""
    releases = root / "releases"
    state = transport.read_state(releases)
    protected = set()
    blobs = set()
    require(regular(releases / "state/retention.json"), "unsafe retention state")
    for slot in ("current", "previous"):
        record = state.get(slot)
        require(isinstance(record, dict), f"missing {slot} retention")
        sha = record["revision"]
        transport.require_revision(sha)
        marker = root / f".{slot}-image-tag"
        require(regular(marker) and marker.read_text().strip() == sha, f"{slot} marker mismatch")
        if slot == "current":
            require(sha == revision, "unexpected deployed revision")
        digest = record["manifest_sha256"]
        require(transport.DIGEST_RE.fullmatch(digest), "bad manifest digest")
        folder = releases / "records" / f"{sha}-{digest}"
        archive = folder / "docker-save.tar"
        manifest = folder / "transport-manifest.json"
        require(
            not folder.is_symlink()
            and all(regular(p) for p in (archive, manifest, folder / "record.json")),
            "unsafe or missing recovery files",
        )
        require(
            record == transport.read_json(folder / "record.json")
            and archive == Path(record["archive_path"])
            and archive.stat().st_size == record["archive_bytes"]
            and transport.sha256_path(archive) == record["archive_sha256"],
            "invalid recovery archive",
        )
        info = transport.load_transport_manifest(manifest, digest, sha, "release")
        require(
            info["blobs"] and {item["role"] for item in info["images"]} == {"api", "web"},
            "incomplete release manifest",
        )
        require(
            all(
                record["image_ids"][item["role"]] in item["accepted_image_ids"]
                for item in info["images"]
            ),
            "retained manifest image mismatch",
        )
        protected.add(sha)
        for item in info["blobs"]:
            name = item["digest"].removeprefix("sha256:")
            path = releases / "blobs/sha256" / name
            require(
                transport.DIGEST_RE.fullmatch(name)
                and regular(path)
                and path.stat().st_size == item["size"]
                and transport.sha256_path(path) == name,
                "missing or damaged retained CAS blob",
            )
            blobs.add(name)
    require(len(protected) == 2, "current and previous must be distinct")
    return protected, blobs


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=90).strip()


def container_images():
    ids = docker("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()
    if not ids:
        raise ValueError("cannot confirm live containers")
    images = docker("container", "inspect", "--format", "{{.Image}}", *ids).splitlines()
    require(
        len(images) == len(ids) and all(re.fullmatch(r"sha256:[0-9a-f]{64}", i) for i in images),
        "container image IDs unavailable",
    )
    return set(images)


def image_metadata(ref):
    # Only project image metadata, never inspect other services' configuration.
    fields = "{{json .Id}}|{{json .RepoTags}}|{{json .Config.Labels}}"
    line = docker("image", "inspect", "--format", fields, ref)
    image_id, tags, labels = (json.loads(value) for value in line.split("|", 2))
    require(re.fullmatch("sha256:[0-9a-f]{64}", image_id), "unrecognized image identifier")
    return image_id, set(tags or []), (labels or {}).get(REVISION_LABEL)


def retired_tags(repos, protected, used, *, only=None):
    listed = (
        {only}
        if only
        else set(docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines())
    )
    planned = []
    for role, repo in repos.items():
        for ref in sorted(listed):
            if not ref.startswith(repo + ":"):
                continue
            sha = ref[len(repo) + 1 :]
            if not transport.SHA_RE.fullmatch(sha) or sha in protected:
                continue
            local = transport.expected_transport_refs(sha)[role]
            image_id, tags, revision = image_metadata(ref)
            # A foreign alias, floating tag, digest in another repository, or a
            # missing revision label makes ownership ambiguous. Leave it alone.
            permitted = {local, ref}
            if (
                revision != sha
                or image_id in used
                or local not in tags
                or ref not in tags
                or any(
                    tag not in permitted
                    and not re.fullmatch(re.escape(repo) + r"@sha256:[0-9a-f]{64}", tag)
                    for tag in tags
                )
            ):
                continue
            if image_metadata(local)[0] != image_id:
                continue
            planned.append((image_id, local, ref))
    return planned


def expired_blobs(directory, keep, cutoff):
    for p in sorted(directory.iterdir()):
        if not transport.DIGEST_RE.fullmatch(p.name) or p.name in keep or not regular(p):
            continue
        st = p.lstat()
        if (
            st.st_nlink == 1
            and max(st.st_ctime, st.st_mtime) <= cutoff
            and transport.sha256_path(p) == p.name
        ):
            yield p, st


def collect(root, revision, apply=False):
    releases = root / "releases"
    cache = releases / "blobs/sha256"
    incoming = releases / "incoming"
    for directory in (
        root,
        releases,
        releases / "locks",
        releases / "state",
        releases / "records",
        releases / "blobs",
        cache,
        incoming,
    ):
        require(not directory.is_symlink() and directory.is_dir(), f"unsafe directory: {directory}")
    with ExitStack() as stack:
        # Also serialize with deploy.sh and the weekly snapshot.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name in ("cas.lock", "retention.lock"):
            handle = stack.enter_context((releases / "locks" / name).open("a+b"))
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cutoff = time.time() - GRACE
        protected, keep = retained(root, revision)
        require(not any((root / "backups").glob(".release-stage.*")), "deployment still staged")
        for folder in incoming.glob("*/*"):
            require(not folder.is_symlink() and not folder.parent.is_symlink(), "unsafe staging")
            manifest = folder / "transport-manifest.json"
            if (
                max(
                    folder.stat().st_ctime,
                    folder.stat().st_mtime,
                    manifest.stat().st_ctime if manifest.exists() else 0,
                )
                > cutoff
            ):
                return {"skipped": "recent transfer staging", "incoming": folder.parent.name}
        repos = repositories(root)
        used = container_images()
        state = transport.read_state(releases)
        for role, repo in repos.items():
            for sha in protected:
                image_id, _, label = image_metadata(f"{repo}:{sha}")
                require(label == sha, "retained image label mismatch")
                slot = "current" if sha == revision else "previous"
                require(image_id == state[slot]["image_ids"][role], "retained image ID mismatch")
        candidates = retired_tags(repos, protected, used)
        blobs = list(expired_blobs(cache, keep, cutoff))
        result = {
            "apply": apply,
            "protected": sorted(protected),
            "tags": [r for _, *refs in candidates for r in refs],
            "blobs": len(blobs),
            "candidate_bytes": sum(st.st_size for _, st in blobs),
        }
        if not apply:
            return result
        print(json.dumps({"preview": result}), flush=True)
        before = shutil.disk_usage(root).free
        for image_id, local, ref in candidates:
            # Repeat all ownership and container checks at the point of removal.
            if (image_id, local, ref) not in retired_tags(
                repos, protected, container_images(), only=ref
            ):
                raise RuntimeError("image ownership or container use changed")
            docker("image", "rm", "--no-prune", local, ref)
        result["docker_free_delta"] = shutil.disk_usage(root).free - before
        released = 0
        for p, st in blobs:
            current = p.lstat()
            if not os.path.samestat(current, st) or current.st_ctime_ns != st.st_ctime_ns:
                raise RuntimeError("CAS candidate changed")
            p.unlink()
            released += st.st_size
        result["cas_removed_bytes"] = released
        result["free_delta"] = shutil.disk_usage(root).free - before
        result["free_before"] = before
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    transport.require_revision(args.revision)
    print(json.dumps(collect(Path(__file__).resolve().parent, args.revision, args.apply)))


if __name__ == "__main__":
    main()
