#!/usr/bin/python3 -I
"""pdbu-collect: read-only, root-side helper that hands system data to PDBU.

Installed as /usr/local/sbin/pdbu-collect on every machine whose databases,
service data and system settings should be backed up ("pdbu machines
install-collector NAME" does it). PDBU runs it through sudo, locally or over
SSH. It needs only the Python standard library.

    pdbu-collect version
    pdbu-collect list          JSON description of everything it can provide
    pdbu-collect get ITEM-ID   that item's raw bytes on stdout
    pdbu-collect install --user NAME    (first-time set-up, run with sudo)

It never changes data and accepts only item ids that it discovered itself, so
allowing it in sudoers does not allow arbitrary commands. It does let that
user read system files such as /etc/shadow, so only grant it to an
administrator. After an item's last byte it writes one "PDBU-END {json}" line
to stderr with the size and SHA-256; a receiver that doesn't see a matching
line must treat the item as damaged.

Optional settings: /etc/pdbu-collect.toml (must belong to root), e.g.
    extra_paths = ["/opt/myservice"]
    exclude = ["/srv/big-cache"]
"""

import hashlib
import json
import os
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib

VERSION = "1"
INSTALL_PATH = "/usr/local/sbin/pdbu-collect"
SETTINGS = "/etc/pdbu-collect.toml"
SUDOERS = "/etc/sudoers.d/pdbu-collect"
CHUNK = 1024 * 1024

# Saved when present. System *settings* and service data, not the operating
# system itself, which is reinstalled from the package lists in "info/system".
DEFAULT_PATHS = [
    "/etc",
    "/srv",
    "/usr/local",
    "/root",
    "/var/www",
    "/var/spool/cron",
    "/var/lib/fhdrive",
    "/var/lib/sftpgo",
    "/var/lib/mosquitto",
    "/var/lib/tailscale",
    "/var/lib/bluetooth",
    "/var/lib/AccountsService",
    "/var/lib/systemd/linger",
]
# Databases of services under here are copied through SQLite itself.
SERVICE_DATA = "/var/lib/"
# Large and downloadable again, or temporary.
DEFAULT_EXCLUDES = [
    "/usr/local/lib/ollama",
    "/srv/fhdrive/.fhdrive-tmp",
    "/root/.cache",
]
INFO_COMMANDS = [
    ["hostnamectl"],
    ["cat", "/etc/os-release"],
    ["uname", "-a"],
    ["dpkg", "--get-selections"],
    ["apt-mark", "showmanual"],
    ["snap", "list"],
    ["flatpak", "list", "--system", "--columns=application,version,origin"],
    ["systemctl", "list-unit-files", "--state=enabled", "--no-pager", "--no-legend"],
    ["docker", "ps", "-a", "--no-trunc"],
    ["docker", "images", "--digests"],
    ["docker", "volume", "ls"],
    ["docker", "network", "ls"],
    ["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,LABEL,UUID,MODEL,SERIAL,MOUNTPOINTS"],
    ["findmnt", "--real"],
    ["ip", "addr"],
    ["ip", "route"],
    ["nft", "list", "ruleset"],
]

PG_DUMP = 'exec pg_dumpall -U "${POSTGRES_USER:-postgres}"'
_MY_COMMON = r"""
pw=${MARIADB_ROOT_PASSWORD:-${MYSQL_ROOT_PASSWORD:-}}
f=${MARIADB_ROOT_PASSWORD_FILE:-${MYSQL_ROOT_PASSWORD_FILE:-}}
[ -z "$pw" ] && [ -n "$f" ] && pw=$(cat "$f")
export MYSQL_PWD="$pw"
dump=$(command -v mariadb-dump || command -v mysqldump) || exit 1
client=$(command -v mariadb || command -v mysql) || exit 1
"""
MY_DUMP = _MY_COMMON + r"""
all=$("$client" -uroot -N -e 'show databases') || exit 1
dbs=$(echo "$all" | grep -Ev '^(information_schema|performance_schema|mysql|sys)$')
if [ -z "$dbs" ]; then echo '-- No user databases'; echo '-- Dump completed'; exit 0; fi
exec "$dump" -uroot --single-transaction --quick --routines --triggers --events --databases $dbs
"""
MY_USERS = _MY_COMMON + 'exec "$dump" -uroot --system=users'

PG_TRAILER = b"PostgreSQL database cluster dump complete"
MY_TRAILER = b"-- Dump completed"


class CollectError(Exception):
    pass


def run_text(args, timeout=60):
    return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def load_settings(path=SETTINGS, require_root_owner=True):
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return {"extra_paths": [], "exclude": []}
    if require_root_owner and (info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise CollectError(f"{path} must belong to root and not be writable by others")
    with open(path, "rb") as handle:
        try:
            data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise CollectError(f"{path}: {exc}") from exc
    settings = {"extra_paths": data.get("extra_paths", []), "exclude": data.get("exclude", [])}
    for key, values in settings.items():
        if not isinstance(values, list) or not all(
            isinstance(v, str) and v.startswith("/") and ".." not in v.split("/") for v in values
        ):
            raise CollectError(f"{path}: {key} must be a list of absolute paths")
    return settings


def under(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

measure = True  # sizes are only needed for "list"


def tree_size(path, excludes):
    if not measure:
        return 0
    args = ["du", "-sxB1"] + [f"--exclude={e}" for e in excludes] + ["--", path]
    try:
        return int(run_text(args, timeout=300).stdout.split()[0])
    except (IndexError, ValueError, OSError, subprocess.SubprocessError):
        return 0


def database_kind(container):
    env = {e.split("=", 1)[0] for e in container["Config"].get("Env") or []}
    image = (container["Config"].get("Image") or "").lower()
    if "PG_MAJOR" in env or re.search(r"(^|/)(postgres|postgis|pgvector|timescaledb)", image):
        return "postgres"
    if "MARIADB_VERSION" in env or re.search(r"(^|/)mariadb", image):
        return "mariadb"
    if "MYSQL_MAJOR" in env or re.search(r"(^|/)mysql(:|$|@)", image):
        return "mysql"
    return None


DATA_DIRS = {
    "postgres": ("/var/lib/postgresql",),
    "mariadb": ("/var/lib/mysql",),
    "mysql": ("/var/lib/mysql",),
}


def discover_docker(notes, covered_paths):
    if not shutil.which("docker"):
        return []
    ids = run_text(["docker", "ps", "-aq", "--no-trunc"])
    if ids.returncode != 0:
        raise CollectError("docker is installed but doesn't answer: " + ids.stderr.strip())
    containers = []
    if ids.stdout.split():
        inspected = run_text(["docker", "inspect", *ids.stdout.split()])
        if inspected.returncode != 0:
            raise CollectError("docker inspect failed: " + inspected.stderr.strip())
        containers = json.loads(inspected.stdout)

    items, dumped_volumes = [], set()
    for container in containers:
        name = container["Name"].lstrip("/")
        running = container["State"]["Running"]
        kind = database_kind(container)
        for mount in container.get("Mounts") or []:
            source = mount.get("Source", "")
            if mount.get("Type") == "bind" and not any(under(source, p) for p in covered_paths):
                if not source.startswith(("/var/run/", "/run/", "/proc", "/sys", "/dev", "/home/", "/tmp/")):
                    notes.append(f"container {name} uses {source}, which is not backed up; "
                                 f"add it to extra_paths in {SETTINGS} if it matters")
        if kind and running:
            items.append({"id": f"database/{name}", "kind": "database", "engine": kind,
                          "container": name, "format": "sql", "estimate": 0})
            if kind == "mariadb":
                items.append({"id": f"database/{name}.users", "kind": "database", "engine": "mariadb-users",
                              "container": name, "format": "sql", "estimate": 0})
            elif kind == "mysql":
                notes.append(f"{name}: MySQL accounts are not exported, only the databases")
            for mount in container.get("Mounts") or []:
                if mount.get("Type") == "volume" and mount["Destination"].startswith(DATA_DIRS[kind]):
                    dumped_volumes.add(mount["Name"])

    volumes = run_text(["docker", "volume", "ls", "-q"])
    if volumes.returncode != 0:
        raise CollectError("docker volume ls failed: " + volumes.stderr.strip())
    names = volumes.stdout.split()
    if names:
        inspected = run_text(["docker", "volume", "inspect", *names])
        if inspected.returncode != 0:
            raise CollectError("docker volume inspect failed: " + inspected.stderr.strip())
        for volume in json.loads(inspected.stdout):
            if volume["Name"] in dumped_volumes:
                continue  # raw files of a running database are not a safe copy; its dump is
            if volume.get("Driver") != "local":
                notes.append(f"volume {volume['Name']} uses driver {volume.get('Driver')}; not backed up")
                continue
            items.append({"id": f"volume/{volume['Name']}", "kind": "volume", "format": "tar",
                          "path": volume["Mountpoint"], "estimate": tree_size(volume["Mountpoint"], [])})
    return items


def is_sqlite(path):
    try:
        with open(path, "rb") as handle:
            return handle.read(16) == b"SQLite format 3\0"
    except OSError:
        return False


def discover_paths(settings):
    excludes = DEFAULT_EXCLUDES + settings["exclude"]
    items, chosen = [], []
    for path in DEFAULT_PATHS + settings["extra_paths"]:
        path = os.path.normpath(path)
        if path == "/" or not os.path.lexists(path) or any(under(path, p) for p in chosen):
            continue
        if any(under(path, e) for e in excludes):
            continue
        chosen.append(path)
        skip = [e for e in excludes if under(e, path)]
        # Live databases of services under /var/lib are copied through SQLite
        # itself; their raw files could be caught halfway through a change.
        if path.startswith(SERVICE_DATA) and os.path.isdir(path):
            for folder, _dirs, files in os.walk(path):
                for name in sorted(files):
                    full = os.path.join(folder, name)
                    if os.path.islink(full) or not os.path.isfile(full) or any(under(full, e) for e in excludes):
                        continue
                    if is_sqlite(full):
                        info = os.stat(full)
                        items.append({"id": f"sqlite{full}", "kind": "sqlite", "format": "sqlite", "path": full,
                                      "estimate": info.st_size, "uid": info.st_uid, "gid": info.st_gid,
                                      "mode": oct(stat.S_IMODE(info.st_mode))})
                        skip += [full, full + "-wal", full + "-shm", full + "-journal"]
        items.append({"id": f"path{path}", "kind": "path", "format": "tar", "path": path,
                      "exclude": skip, "estimate": tree_size(path, skip)})
    return items, chosen


def discover_native_databases(notes):
    if not shutil.which("systemctl"):
        return
    for unit in ("postgresql", "mariadb", "mysql", "mongod", "redis-server"):
        if run_text(["systemctl", "is-active", unit]).stdout.strip() == "active":
            notes.append(f"{unit} runs directly on this machine; PDBU only exports databases in Docker, so it is NOT backed up")


def discover(settings):
    notes = []
    items, chosen = discover_paths(settings)
    items = discover_docker(notes, chosen) + items
    discover_native_databases(notes)
    items.append({"id": "info/system", "kind": "info", "format": "txt", "estimate": 0})
    return items, notes


# --------------------------------------------------------------------------
# Sending one item
# --------------------------------------------------------------------------

class Sender:
    def __init__(self, out):
        self.out, self.digest, self.size, self.tail = out, hashlib.sha256(), 0, b""

    def write(self, data):
        self.digest.update(data)
        self.size += len(data)
        self.tail = (self.tail + data)[-4096:]
        self.out.write(data)

    def copy_from(self, handle):
        while chunk := handle.read(CHUNK):
            self.write(chunk)


def send_command(sender, args, ok_codes=(0,)):
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
        sender.copy_from(proc.stdout)
        code = proc.wait()
        errors.seek(0)
        text = errors.read(8000).decode("utf-8", "replace").strip()
    if code not in ok_codes:
        raise CollectError(f"{args[0]} ended with code {code}: {text[-1500:]}")
    return [line for line in text.splitlines() if line.strip()] if code else []


def send_tar(sender, base, member, excludes):
    args = ["tar", "-C", base, "--numeric-owner", "--acls", "--xattrs", "--one-file-system", "--sort=name",
            # Without access times, unchanged data gives an identical archive.
            "--format=posix", "--pax-option=delete=atime,delete=ctime", "--anchored", "--no-wildcards"]
    args += [f"--exclude={e.lstrip('/')}" for e in excludes]
    # Code 1 only means that a file changed while it was being read.
    return send_command(sender, args + ["-cf", "-", "--", member], ok_codes=(0, 1))


def send_sqlite(sender, path):
    with tempfile.TemporaryDirectory(prefix="pdbu-collect-", dir="/var/tmp") as folder:
        copy = os.path.join(folder, "copy.db")
        source = sqlite3.connect(f"file:{path.replace('?', '%3f').replace('#', '%23')}?mode=ro", uri=True, timeout=30)
        target = sqlite3.connect(copy)
        try:
            source.backup(target)
            result = target.execute("pragma integrity_check").fetchone()[0]
        finally:
            source.close()
            target.close()
        if result != "ok":
            raise CollectError(f"{path} failed its integrity check: {result}")
        with open(copy, "rb") as handle:
            sender.copy_from(handle)
    return []


def send_info(sender):
    for args in INFO_COMMANDS:
        sender.write(f"\n===== {' '.join(args)} =====\n".encode())
        if not shutil.which(args[0]):
            sender.write(b"(not installed)\n")
            continue
        try:
            result = run_text(args)
            sender.write((result.stdout + result.stderr).encode())
        except (OSError, subprocess.SubprocessError) as exc:
            sender.write(f"(failed: {exc})\n".encode())
    return []


def send_item(item, out):
    sender = Sender(out)
    kind = item["kind"]
    if kind == "database":
        script, trailer = {
            "postgres": (PG_DUMP, PG_TRAILER),
            "mariadb": (MY_DUMP, MY_TRAILER),
            "mysql": (MY_DUMP, MY_TRAILER),
            "mariadb-users": (MY_USERS, MY_TRAILER),
        }[item["engine"]]
        warnings = send_command(sender, ["docker", "exec", item["container"], "sh", "-c", script])
        if trailer not in sender.tail:
            raise CollectError("the database dump is incomplete (its closing line is missing)")
    elif kind == "volume":
        warnings = send_tar(sender, item["path"], ".", [])
    elif kind == "path":
        warnings = send_tar(sender, "/", item["path"].lstrip("/"), item["exclude"])
    elif kind == "sqlite":
        warnings = send_sqlite(sender, item["path"])
    else:
        warnings = send_info(sender)
    out.flush()
    return {"id": item["id"], "size": sender.size, "sha256": sender.digest.hexdigest(), "warnings": warnings[:20]}


# --------------------------------------------------------------------------
# Installation
# --------------------------------------------------------------------------

def install(user):
    try:
        if pwd.getpwnam(user).pw_uid == 0 or not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
            raise CollectError(f"unsuitable user name: {user}")
    except KeyError:
        raise CollectError(f"no such user: {user}") from None
    visudo = shutil.which("visudo") or shutil.which("visudo-rs")
    if not visudo:
        raise CollectError("visudo was not found, so the sudo rule can't be checked; nothing was installed")
    rule = f"# Lets PDBU read system data for backups. Remove this file to withdraw it.\n{user} ALL=(root) NOPASSWD: {INSTALL_PATH}\n"
    with tempfile.TemporaryDirectory(prefix="pdbu-install-") as folder:
        rule_file = os.path.join(folder, "rule")
        with open(rule_file, "w") as handle:
            handle.write(rule)
        os.chmod(rule_file, 0o440)
        check = run_text([visudo, "-cf", rule_file])
        if check.returncode != 0:
            raise CollectError("the sudo rule was rejected: " + check.stderr.strip())
        for source, target, mode in ((os.path.abspath(__file__), INSTALL_PATH, "0755"), (rule_file, SUDOERS, "0440")):
            subprocess.run(["install", "-o", "root", "-g", "root", "-m", mode, source, target], check=True)
    print(f"Installed {INSTALL_PATH} and {SUDOERS} for {user}.")


def main(argv, require_root=True):
    global measure
    if argv == ["version"]:
        print(VERSION)
        return 0
    valid = argv == ["list"] or (len(argv) == 2 and argv[0] == "get") or (len(argv) == 3 and argv[:2] == ["install", "--user"])
    if not valid:
        print("usage: pdbu-collect version | list | get ITEM-ID | install --user NAME", file=sys.stderr)
        return 2
    if require_root and os.geteuid() != 0:
        print("pdbu-collect: must run as root (through sudo)", file=sys.stderr)
        return 1
    try:
        if argv[0] == "install":
            install(argv[2])
            return 0
        measure = argv[0] == "list"
        items, notes = discover(load_settings(require_root_owner=require_root))
        if argv[0] == "list":
            print(json.dumps({"version": VERSION, "hostname": os.uname().nodename, "items": items, "notes": notes}))
            return 0
        item = next((i for i in items if i["id"] == argv[1]), None)
        if item is None:
            raise CollectError(f"unknown item: {argv[1]!r}")
        summary = send_item(item, sys.stdout.buffer)
        print("PDBU-END " + json.dumps(summary), file=sys.stderr)
        return 0
    except BrokenPipeError:
        return 1
    except (CollectError, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, KeyError) as exc:
        print(f"pdbu-collect: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
    os.environ["LC_ALL"] = "C.UTF-8"
    sys.exit(main(sys.argv[1:]))
