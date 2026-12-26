"""Expire release scratch files and completed recovery points after 48 hours."""

import argparse
import calendar
import fcntl
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

BACKUP = re.compile(
    r"(?:spotify-stats|analysis|billboard)-pre-release-([0-9a-f]{12})-"
    r"([0-9]{8}T[0-9]{6}Z)\.db(?:\.gz)?"
)
MANIFEST = re.compile(r"(?:billboard|music-detail|versus-ranks)-([0-9a-f]{40})\.json")
GRACE_SECONDS = 48 * 3600


def completed_temporary_files(backups, now):
    """Accept a root completion marker or the legacy disposable tmp/ marker."""
    candidates = []
    for operation in backups.iterdir():
        if operation.is_symlink() or not operation.is_dir():
            continue
        temporary = operation / "tmp"
        marker = operation / ".cleanup-ready"
        if not marker.exists():
            marker = temporary / ".cleanup-ready"
        if (
            temporary.is_symlink()
            or not temporary.is_dir()
            or marker.is_symlink()
            or not marker.is_file()
        ):
            continue
        marked_at = marker.stat().st_mtime
        if now - marked_at < GRACE_SECONDS:
            continue
        tree = list(temporary.rglob("*"))
        # Refuse mixed recovery directories or a directory reopened after completion.
        if any(
            p.is_symlink()
            or (
                p.is_dir()
                and any(
                    part == "recovery" or part.startswith("originals-")
                    for part in p.relative_to(temporary).parts
                )
            )
            for p in tree
        ):
            continue
        files = [p for p in tree if p.is_file() and p.name != ".cleanup-ready"]
        if any(p.stat().st_mtime > marked_at for p in files):
            continue
        candidates.extend(p for p in files if not p.name.endswith(("-wal", "-shm")))
    return candidates


def completed_recovery_files(backups, now):
    """A completion marker expires recovery data without keeping generations forever."""
    candidates = []
    for operation in backups.iterdir():
        if operation.is_symlink() or not operation.is_dir():
            continue
        marker = operation / ".cleanup-ready"
        if not marker.exists():
            marker = operation / ".recovery-revision"  # Older completion convention.
        if marker.is_symlink() or not marker.is_file():
            continue
        if marker.name == ".recovery-revision" and not re.fullmatch(
            r"[0-9a-f]{40}", marker.read_text().strip()
        ):
            raise ValueError(f"Invalid recovery revision: {marker}")
        marked_at = marker.stat().st_mtime
        if now - marked_at < GRACE_SECONDS:
            continue
        for folder in operation.iterdir():
            if folder.name != "recovery" and not folder.name.startswith("originals-"):
                continue
            if folder.is_symlink() or not folder.is_dir():
                continue
            tree = list(folder.rglob("*"))
            if any(p.is_symlink() for p in tree):
                continue
            files = [p for p in tree if p.is_file()]
            if any(p.stat().st_mtime > marked_at for p in files):
                continue
            candidates.extend(p for p in files if not p.name.endswith(("-wal", "-shm")))
    return candidates


def plan(root, revision, now=None, *, incoming_revision=None):
    now = time.time() if now is None else now
    backups = root / "backups"
    releases = root / "releases"
    for directory in (root, backups, releases, releases / "state"):
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError(f"Unsafe directory: {directory}")
    state_path = releases / "state/retention.json"
    if state_path.is_symlink():
        raise ValueError("Unsafe retention state")
    state = json.loads(state_path.read_text())
    if state.get("schema_version") != 1 or state["current"]["revision"] != revision:
        raise ValueError("Current release does not match completed deployment")
    if (root / ".current-image-tag").read_text().strip() != revision:
        raise ValueError("Deployment marker differs from retention state")
    protected = set()
    for slot in ("current", "previous"):
        record = state.get(slot)
        if not record:
            continue
        tag = record["revision"]
        if not re.fullmatch(r"[0-9a-f]{40}", tag):
            raise ValueError("Invalid retained revision")
        if not Path(record["archive_path"]).is_file():
            raise ValueError("Retained image archive is missing")
        protected.add(tag[:12])
    keep = set(protected)
    if incoming_revision:
        keep.add(incoming_revision[:12])
    candidates = []
    for p in backups.iterdir():
        if BACKUP.fullmatch(p.name):
            candidates.append(p)
        match = MANIFEST.fullmatch(p.name)
        if match and match[1][:12] not in keep:
            candidates.append(p)
    incoming = releases / "incoming"
    if incoming.is_dir() and not incoming.is_symlink():
        for folder in incoming.iterdir():
            if (
                re.fullmatch(r"[0-9a-f]{40}", folder.name)
                and not folder.is_symlink()
                and folder.name[:12] not in keep
            ):
                for mode in ("release", "smoke"):
                    if not (folder / mode).is_symlink():
                        candidates.append(folder / mode / "docker-save.tar")
    candidates.extend(completed_temporary_files(backups, now))
    candidates.extend(completed_recovery_files(backups, now))
    files = []
    for p in sorted(candidates):
        if p.is_symlink() or not p.is_file():
            continue
        s = p.stat()
        created = s.st_mtime
        match = BACKUP.fullmatch(p.name)
        if match:
            # A newly sealed copy can preserve its source database's old mtime.
            created = max(created, calendar.timegm(time.strptime(match[2], "%Y%m%dT%H%M%SZ")))
        if now - created < GRACE_SECONDS:
            continue
        files.append(
            {"path": str(p), "bytes": s.st_size, "mtime_ns": s.st_mtime_ns, "inode": s.st_ino}
        )
    return {
        "revision": revision,
        "keep_release_prefixes": sorted(keep),
        "files": files,
        "bytes": sum(row["bytes"] for row in files),
    }


def files_idle(*paths):
    # Linux psmisc fuser treats "--" as a usage error, also returning 1.
    opened = subprocess.run(["fuser", *(str(p.absolute()) for p in paths)], capture_output=True)
    return opened.returncode == 1 and not opened.stdout and not opened.stderr


def apply_plan(result):
    deleted = []
    skipped = []
    for row in result["files"]:
        p = Path(row["path"])
        s = p.lstat()
        if p.is_symlink() or (s.st_size, s.st_mtime_ns, s.st_ino) != (
            row["bytes"],
            row["mtime_ns"],
            row["inode"],
        ):
            raise ValueError(f"File changed after preview: {p}")
        sidecars = [Path(str(p) + suffix) for suffix in ("-wal", "-shm")]
        if any(q.is_symlink() for q in sidecars) or (
            sidecars[0].exists() and sidecars[0].stat().st_size
        ):
            skipped.append(str(p))
            continue
        if not files_idle(p, *[q for q in sidecars if q.exists()]):
            skipped.append(str(p))
            continue
        p.unlink()
        for q in sidecars:
            q.unlink(missing_ok=True)
        deleted.append(row)
    return {
        "deleted": deleted,
        "skipped": skipped,
        "bytes_released": sum(row["bytes"] for row in deleted),
    }


def compress_snapshot(path):
    """Only replace a closed, standalone release copy with a verified gzip."""
    archive = path.with_name(path.name + ".gz")
    sidecars = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]

    def available():
        if any(os.path.lexists(q) for q in [archive, *sidecars]):
            return False
        return files_idle(path)

    original = path.lstat()
    if path.is_symlink() or not path.is_file() or original.st_nlink != 1 or not available():
        return 0
    # A failed write must leave room for running services.
    if shutil.disk_usage(path.parent).free < original.st_size + 256 * 1024**2:
        return 0
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        with path.open("rb") as source:
            if not os.path.samestat(original, os.fstat(source.fileno())):
                raise ValueError(f"Snapshot replaced: {path}")
            with gzip.GzipFile(fileobj=temp, mode="wb", compresslevel=1) as target:
                while chunk := source.read(1024 * 1024):
                    target.write(chunk)
            temp.flush()
            os.fsync(temp.fileno())
            size = temp.tell()
            if size >= original.st_size:
                return 0
            source.seek(0)
            with gzip.open(temp.name, "rb") as check:
                while chunk := source.read(1024 * 1024):
                    if check.read(len(chunk)) != chunk:
                        raise ValueError(f"Compressed backup differs: {path}")
                if check.read(1):
                    raise ValueError(f"Unexpected trailing data: {path}")
        current = path.lstat()
        if (
            not os.path.samestat(current, original)
            or current.st_size != original.st_size
            or current.st_mtime_ns != original.st_mtime_ns
            or current.st_ctime_ns != original.st_ctime_ns
            or not available()
        ):
            raise ValueError(f"Snapshot changed or busy during compression: {path}")
        if (original.st_uid, original.st_gid) != (os.geteuid(), os.getegid()):
            os.chown(temp.name, original.st_uid, original.st_gid)
        os.utime(temp.name, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.link(temp.name, archive)  # Atomic, never replace an existing recovery point.
        path.unlink()
        return original.st_size - size


def release_snapshots(backups):
    return sorted(
        p
        for p in backups.glob("spotify-stats-pre-release-*.db")
        if BACKUP.fullmatch(p.name) and not p.is_symlink() and p.is_file()
    )


def prepare_release(backups):
    return sum(compress_snapshot(path) for path in release_snapshots(backups))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deploy-dir", type=Path, default=Path(__file__).absolute().parent)
    parser.add_argument("--revision", help="Default: installed .current-image-tag")
    parser.add_argument("--apply", action="store_true", help="Delete; default is preview only")
    parser.add_argument("--prepare-release", help="Protect incoming SHA and compress old snapshots")
    args = parser.parse_args()
    if args.prepare_release is not None and not re.fullmatch(r"[0-9a-f]{40}", args.prepare_release):
        parser.error("incoming revision must be a full Git SHA")
    root = args.deploy_dir.absolute()
    with ExitStack() as stack:
        lock_paths = [root / "releases/locks" / name for name in ("cas.lock", "retention.lock")]
        lock_paths += [
            root / "backups/maintenance.lock",
            root / "backups/.versus-release-cycle-maintenance.lock",
        ]
        for path in lock_paths:
            lock = stack.enter_context(path.open("a+b"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        revision = args.revision or (root / ".current-image-tag").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            parser.error("revision must be a full Git SHA")
        if args.prepare_release and revision == args.prepare_release:
            print("Same revision, skipping pre-release cleanup")
            return
        result = plan(root, revision, incoming_revision=args.prepare_release)
        if args.prepare_release and any((root / "backups").glob(".release-stage.*")):
            parser.error("release staging directory still present; check deployment state")
        if args.prepare_release and not args.apply:
            expiring = {row["path"] for row in result["files"]}
            result["compression_candidates"] = [
                str(p) for p in release_snapshots(root / "backups") if str(p) not in expiring
            ]
        if args.apply:
            result["execution"] = apply_plan(result)
            if args.prepare_release:
                result["execution"]["compression_saved_bytes"] = prepare_release(root / "backups")
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
