"""Databases, service data and system settings: fetching, checking, keeping.

The root-side half is :mod:`pdbu.data.pdbu_collect`, installed on each
machine. This half stores what it sends as dated snapshots:

    <drive>/<backup_subdir>/_system/<machine>/<date-time>/

A snapshot only gets its final name once every item has arrived with the
right size and checksum. They sit outside the mirrored home folder, so the
mirror's deletions never touch them.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from pdbu import procutil
from pdbu.data import pdbu_collect
from pdbu.machines import command_for
from pdbu.rsync_engine import SSHOptions

COLLECTOR = pdbu_collect.INSTALL_PATH
FOLDER = "_system"  # can't clash: machine names never begin with "_"
MANIFEST = "manifest.json"
_CHUNK = 1024 * 1024
_SPARE_BYTES = 200 * 1024 * 1024
_SUFFIX = {"sql": ".sql.gz", "txt": ".txt.gz", "tar": ".tar", "sqlite": ".sqlite"}
_STAMP_RE = re.compile(r"\d{8}-\d{6}")
_PARTIAL_RE = re.compile(r"\d{8}-\d{6}-INCOMPLETE")

RESTORE_NOTES = """\
How to restore from this folder
===============================
manifest.json lists each file, where it came from and its checksum.
"pdbu verify --machine NAME" checks the files. Everything here is private:
it includes password hashes, keys and church and site records.

database_*.sql.gz   PostgreSQL (start an empty container of the same version):
                      zcat FILE | docker exec -i CONTAINER psql -U postgres
                    MariaDB/MySQL (restore the databases, then the .users file):
                      zcat FILE | docker exec -i CONTAINER sh -c \\
                        'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -uroot'
volume_*.tar        Contents of a Docker volume, with its containers stopped:
                      sudo tar -C "$(docker volume inspect -f '{{.Mountpoint}}' VOLUME)" \\
                        --numeric-owner --acls --xattrs -xpf FILE
sqlite_*.sqlite     Stop the service, remove the old file's -wal and -shm
                    files, copy this one to "path" from the manifest, and set
                    the "uid", "gid" and "mode" given there.
path_*.tar          Files from the system. Unpack to an empty folder and copy
                    back only what you need. Never unpack a whole /etc over a
                    running or newly installed system:
                      mkdir out && sudo tar -C out --numeric-owner --acls --xattrs -xpf FILE
info_system.txt.gz  Package lists, services, containers, disks and network.
"""


class SystemDataError(Exception):
    pass


class Cancelled(SystemDataError):
    pass


@dataclass
class SnapshotResult:
    path: str
    items: int = 0
    bytes: int = 0
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Talking to the collector
# ---------------------------------------------------------------------------

def collector_command(ssh: SSHOptions | None, *args: str) -> list[str]:
    return command_for(ssh, ["sudo", "-n", COLLECTOR, *args])


def list_items(ssh: SSHOptions | None, machine_name: str) -> dict:
    try:
        result = procutil.run(collector_command(ssh, "list"), timeout=900)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SystemDataError(f"pdbu-collect on {machine_name} did not answer: {exc}") from exc
    if not result.ok:
        detail = result.stderr.strip()
        if any(text in detail.lower() for text in ("password", "not found", "not allowed", "authenticat")):
            raise SystemDataError(
                f"Databases and system settings can't be read on {machine_name}: the helper isn't installed there. "
                f"Run 'pdbu machines install-collector {machine_name}' once. ({detail})"
            )
        raise SystemDataError(f"pdbu-collect failed on {machine_name}: {detail or f'code {result.returncode}'}")
    try:
        listing = json.loads(result.stdout)
        for item in listing["items"]:
            if not isinstance(item["id"], str) or item["format"] not in _SUFFIX or int(item["estimate"]) < 0:
                raise ValueError(f"unexpected item {item!r}")
        listing["notes"] = [str(n) for n in listing.get("notes", [])]
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemDataError(f"pdbu-collect on {machine_name} gave an unreadable answer: {exc}") from exc
    if listing.get("version") != pdbu_collect.VERSION:
        listing["notes"].append(
            f"pdbu-collect on {machine_name} is a different version; run 'pdbu machines install-collector {machine_name}'"
        )
    return listing


class _HashingFile:
    """Counts and hashes what is written to an underlying file."""

    def __init__(self, handle):
        self.handle, self.digest, self.size = handle, hashlib.sha256(), 0

    def write(self, data) -> int:
        self.digest.update(data)
        self.size += len(data)
        return self.handle.write(data)

    def flush(self) -> None:
        self.handle.flush()


def fetch_item(args: list[str], item: dict, path: Path, cancel_event=None) -> dict:
    """Stream one item into ``path``; raise unless it is proven complete."""
    digest, size = hashlib.sha256(), 0
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tempfile.TemporaryFile() as errors:
        stored = _HashingFile(raw)
        out = stored
        if path.suffix == ".gz":
            out = gzip.GzipFile(filename="", mode="wb", fileobj=stored, compresslevel=6, mtime=0)
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
        try:
            while chunk := proc.stdout.read(_CHUNK):
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled("cancelled")
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            code = proc.wait()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait()
            proc.stdout.close()
            if out is not stored:
                out.close()
        raw.flush()
        os.fsync(raw.fileno())
        errors.seek(0)
        lines = errors.read().decode("utf-8", "replace").splitlines()

    ends = [line for line in lines if line.startswith("PDBU-END ")]
    if code != 0 or not ends:
        other = [line for line in lines if line.strip() and not line.startswith("PDBU-END ")]
        raise SystemDataError(other[-1] if other else f"the transfer broke off (code {code})")
    summary = json.loads(ends[-1][len("PDBU-END "):])
    if summary.get("size") != size or summary.get("sha256") != digest.hexdigest():
        raise SystemDataError("the data arrived damaged (size or checksum differs)")
    return {
        **{k: item[k] for k in ("id", "kind", "format", "engine", "container", "path", "uid", "gid", "mode") if k in item},
        "file": path.name,
        "size": stored.size,
        "sha256": stored.digest.hexdigest(),
        "warnings": [str(w) for w in summary.get("warnings", [])],
    }


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------

def complete_snapshots(root: Path) -> list[Path]:
    """Finished snapshots, oldest first."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if _STAMP_RE.fullmatch(p.name) and (p / MANIFEST).is_file())


def _file_sha256(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _file_name(item: dict, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9.@+-]+", "_", item["id"]).strip("._")[:150] or "item"
    name, number = base + _SUFFIX[item["format"]], 2
    while name in used:
        name, number = f"{base}-{number}{_SUFFIX[item['format']]}", number + 1
    used.add(name)
    return name


def _share_unchanged(entry: dict, new: Path, previous: Path | None, old_items: dict) -> None:
    """Replace an unchanged file by a hard link to the last snapshot's copy.

    The old copy is read back first, so a file that has gone bad on the drive
    is replaced by the new one and never carried forward.
    """
    old = old_items.get(entry["id"])
    if previous is None or not old or old.get("sha256") != entry["sha256"]:
        return
    old_path = previous / Path(old["file"]).name
    link = new.with_name(new.name + ".link")
    try:
        if _file_sha256(old_path) == entry["sha256"]:
            os.link(old_path, link)
            os.replace(link, new)
    except OSError:
        link.unlink(missing_ok=True)  # e.g. no hard links here: keep the full copy


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_snapshot(
    root: Path,
    machine_name: str,
    ssh: SSHOptions | None,
    *,
    keep: int,
    cancel_event=None,
    on_message: Callable[[str], None] | None = None,
) -> SnapshotResult:
    say = on_message or (lambda _text: None)
    listing = list_items(ssh, machine_name)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    for leftover in root.glob(".incoming-*"):
        shutil.rmtree(leftover)

    needed = sum(int(i["estimate"]) for i in listing["items"]) + _SPARE_BYTES
    free = shutil.disk_usage(root).free
    if needed > free:
        raise SystemDataError(
            f"Not enough room for system data: about {needed / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free"
        )

    finished = complete_snapshots(root)
    previous, old_items = (finished[-1] if finished else None), {}
    if previous:
        try:
            old_items = {i["id"]: i for i in json.loads((previous / MANIFEST).read_text())["items"]}
        except (OSError, ValueError, KeyError, TypeError):
            pass

    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = root / f".incoming-{stamp}"
    work.mkdir(mode=0o700)
    result = SnapshotResult(path="", warnings=list(listing["notes"]))
    entries, used = [], set()
    try:
        for number, item in enumerate(listing["items"], 1):
            say(f"[{number}/{len(listing['items'])}] {item['id']}")
            path = work / _file_name(item, used)
            try:
                entry = fetch_item(collector_command(ssh, "get", item["id"]), item, path, cancel_event)
            except Cancelled:
                raise
            except (SystemDataError, ValueError) as exc:
                path.unlink(missing_ok=True)
                result.failures.append(f"{item['id']}: {exc}")
                continue
            _share_unchanged(entry, path, previous, old_items)
            entries.append(entry)
            result.warnings += [f"{item['id']}: {w}" for w in entry["warnings"]]
            result.bytes += entry["size"]
        result.items = len(entries)
        if not entries:
            raise SystemDataError("Nothing could be saved. " + "; ".join(result.failures[:3]))
        manifest = {
            "machine": machine_name, "hostname": listing.get("hostname"), "created": time.time(),
            "complete": not result.failures, "items": entries, "failures": result.failures, "notes": listing["notes"],
        }
        for name, text in ((MANIFEST, json.dumps(manifest, indent=2)), ("RESTORE.txt", RESTORE_NOTES)):
            with open(work / name, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
        _fsync_dir(work)
        final = root / (stamp + ("-INCOMPLETE" if result.failures else ""))
        work.rename(final)
        _fsync_dir(root)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    result.path = str(final)
    if not result.failures:
        _remove_old(root, keep)
    return result


def _remove_old(root: Path, keep: int) -> None:
    """Called only after a complete snapshot, so a good one always remains."""
    for old in complete_snapshots(root)[:-max(keep, 1)]:
        shutil.rmtree(old)
    for partial in root.iterdir():
        if _PARTIAL_RE.fullmatch(partial.name):
            shutil.rmtree(partial)


def verify_latest(root: Path) -> tuple[Path | None, list[str]]:
    """Re-read the newest complete snapshot; return it and any problems."""
    finished = complete_snapshots(root)
    if not finished:
        return None, ["no complete snapshot of databases and system settings"]
    latest, problems = finished[-1], []
    try:
        items = json.loads((latest / MANIFEST).read_text())["items"]
        for item in items:
            path = latest / Path(item["file"]).name
            if not path.is_file():
                problems.append(f"{path.name} is missing")
            elif _file_sha256(path) != item["sha256"]:
                problems.append(f"{path.name} is damaged")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        problems.append(f"could not be read: {exc}")
    return latest, problems
