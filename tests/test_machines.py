"""Several machines, their system data, and the faults 2.0 set out to fix.

rsync, tar, gzip and SQLite are real. Only the edges are replaced, by small
programs on PATH: "ssh" runs the command here, "sudo" runs the collector on a
made-up system, and "docker" plays a server with two databases.
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner

from pdbu import cli as cli_mod
from pdbu import config, devices, history, machines, safety, service, system_data
from pdbu.data import pdbu_collect

FAKE_SSH = """#!/bin/sh
echo "$@" >> "$FAKE_DIR/ssh.log"
while [ $# -gt 0 ]; do
  case "$1" in
    -o|-p|-i|-l) shift 2;;
    -*) shift;;
    *) break;;
  esac
done
host=${1#*@}; shift
if [ "$host" = down ]; then echo "ssh: connect to host down: No route to host" >&2; exit 255; fi
exec sh -c "$*"
"""

FAKE_SUDO = """#!/bin/sh
[ "$1" = -n ] && shift
if [ -e "$FAKE_DIR/no-collector" ]; then echo "sudo: a password is required" >&2; exit 1; fi
shift
exec "{python}" -I "$FAKE_DIR/collector.py" "$@"
"""

FAKE_COLLECTOR = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("pdbu_collect", {source!r})
c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)
root = os.environ["FAKE_DIR"] + "/system"
c.DEFAULT_PATHS = [root + "/etc", root + "/srv", root + "/lib/app"]
c.DEFAULT_EXCLUDES = [root + "/srv/tmp"]
c.SERVICE_DATA = root + "/lib/"
c.INFO_COMMANDS = [["uname", "-a"], ["not-a-real-command"]]
sys.exit(c.main(sys.argv[1:], require_root=False))
"""

FAKE_DOCKER = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_DIR"]
def container(name, image, running, dest, volume):
    return {"Name": "/" + name, "State": {"Running": running}, "Config": {"Image": image, "Env": []},
            "Mounts": [{"Type": "volume", "Name": volume, "Source": d + "/vol/" + volume, "Destination": dest}]}
a = sys.argv[1:]
if a[0] == "ps":
    print("c1\\nc2\\nc3")
elif a[0] == "inspect":
    print(json.dumps([container("app-db", "postgres:16-alpine", True, "/var/lib/postgresql/data", "app_db"),
                      container("site-db", "mariadb:11", True, "/var/lib/mysql", "site_db"),
                      container("old-db", "mariadb:11", False, "/var/lib/mysql", "old_db")]))
elif a[:2] == ["volume", "ls"]:
    print("app_db\\nsite_db\\nold_db\\nuploads")
elif a[:2] == ["volume", "inspect"]:
    print(json.dumps([{"Name": v, "Driver": "local", "Mountpoint": d + "/vol/" + v} for v in a[2:]]))
elif a[0] == "exec":
    broken = os.path.exists(d + "/break-" + a[1])
    if a[1] == "app-db":
        print("CREATE TABLE members;")
        if not broken: print("-- PostgreSQL database cluster dump complete")
    else:
        print("CREATE TABLE users;" if "system=users" in a[-1] else "CREATE TABLE pages;")
        if not broken: print("-- Dump completed on today")
"""


@pytest.fixture
def world(tmp_path, xdg_env, monkeypatch):
    """This machine, a server reached by ssh, and one connected drive."""
    fake, bin_dir = tmp_path / "fake", tmp_path / "bin"
    for folder in ("system/etc", "system/srv/tmp", "system/lib/app", "vol/uploads", "vol/old_db", "vol/app_db", "vol/site_db"):
        (fake / folder).mkdir(parents=True)
    bin_dir.mkdir()
    (fake / "system/etc/hosts").write_text("127.0.0.1 localhost\n")
    (fake / "system/srv/file.txt").write_text("synced file")
    (fake / "system/srv/tmp/part").write_text("half an upload")
    (fake / "vol/uploads/photo.jpg").write_text("photo")
    db = sqlite3.connect(fake / "system/lib/app/auth.db")
    db.execute("pragma journal_mode=wal")
    db.execute("create table users(name)")
    db.execute("insert into users values ('ann')")
    db.commit()  # left open, so the row is still only in the -wal file
    (fake / "collector.py").write_text(FAKE_COLLECTOR.format(source=pdbu_collect.__file__))
    for name, text in (("ssh", FAKE_SSH), ("sudo", FAKE_SUDO.replace("{python}", sys.executable)), ("docker", FAKE_DOCKER)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DIR", str(fake))
    monkeypatch.setattr(machines, "local_hostname", lambda: "desk")

    homes = {}
    for name in ("desk", "server"):
        homes[name] = tmp_path / "homes" / name
        homes[name].mkdir(parents=True)
        (homes[name] / "doc.txt").write_text(f"from {name}")
    mount = tmp_path / "media"
    mount.mkdir()

    cfg = config.default_config()
    cfg.source.home_directory = str(homes["desk"])
    cfg.drive_a.filesystem_uuid = "FS-A"
    cfg.drive_a.mount_point = str(mount)
    cfg.machines = {
        "desk": config.MachineConfig(),
        "server": config.MachineConfig(hosts=["down", "server.lan"], username="ann", home_directory=str(homes["server"])),
    }
    cfg.backup.machines = ["desk", "server"]
    config.save(cfg)

    state = {"luks": True, "mounted": True, "unmounts": 0}

    def detect(drive_cfg, devs=None):
        on = drive_cfg.name == "Backup Drive A"
        return devices.DriveStatus(
            label=drive_cfg.name, configured=on, connected=on, is_luks=state["luks"], locked=False,
            luks_device_path="/dev/fake", mapped_device_path="/dev/fake1" if on else None,
            filesystem_uuid="FS-A" if on else None, mountpoint=str(mount) if on else None,
            mounted=on and state["mounted"], identity_verified=on,
        )

    monkeypatch.setattr(devices, "detect_drive_status", detect)
    monkeypatch.setattr(service.luks, "unmount_and_lock", lambda *a, **k: state.update(unmounts=state["unmounts"] + 1))
    yield {"fake": fake, "homes": homes, "root": mount / cfg.drive_a.backup_subdir, "state": state, "tmp": tmp_path}
    db.close()


def pdbu(*args, **kwargs):
    return CliRunner().invoke(cli_mod.cli, list(args), **kwargs)


def change(**backup_settings):
    cfg = config.load()
    for key, value in backup_settings.items():
        setattr(cfg.backup, key, value)
    config.save(cfg)


def snapshots(world, machine="server"):
    return system_data.complete_snapshots(world["root"] / "_system" / machine)


# -- choosing machines ------------------------------------------------------

def test_default_backup_covers_the_selected_machines(world):
    result = pdbu("backup")
    assert result.exit_code == 0, result.output
    assert (world["root"] / "desk/doc.txt").read_text() == "from desk"
    assert (world["root"] / "server/doc.txt").read_text() == "from server"


def test_machine_option_limits_the_backup(world):
    assert pdbu("backup", "-m", "server").exit_code == 0
    assert (world["root"] / "server/doc.txt").exists()
    assert not (world["root"] / "desk").exists()


def test_unknown_machine_is_refused(world):
    assert pdbu("backup", "-m", "laptop").exit_code == cli_mod.EXIT_USAGE


@pytest.mark.parametrize("answer, expected", [("2\n", {"server"}), ("all\n", {"desk", "server"}), ("9\ndesk\n", {"desk"}), ("\n", {"desk"})])
def test_asks_which_machines(world, monkeypatch, answer, expected):
    change(machines=["desk"])
    monkeypatch.setattr(cli_mod, "_interactive", lambda ctx: True)
    result = pdbu("backup", input=answer)
    assert "Which machines" in result.output and result.exit_code == 0, result.output
    assert {p.name for p in world["root"].iterdir()} - {"_system"} == expected


def test_select_sets_the_default(world):
    assert pdbu("machines", "select", "server", "--no-ask").exit_code == 0
    cfg = config.load()
    assert cfg.backup.machines == ["server"] and cfg.backup.ask_machines is False
    assert pdbu("machines", "select", "nowhere").exit_code != 0
    assert config.load().backup.machines == ["server"]


def test_add_asks_the_machine_for_its_home_and_remove_forgets_it(world, monkeypatch):
    monkeypatch.setenv("HOME", str(world["homes"]["server"]))
    result = pdbu("machines", "add", "box", "--host", "box.lan", "--user", "ann")
    assert result.exit_code == 0, result.output
    cfg = config.load()
    assert cfg.machines["box"].home_directory == str(world["homes"]["server"])
    assert "box" in cfg.backup.machines
    assert "box" in pdbu("machines").output
    assert pdbu("machines", "remove", "box").exit_code == 0
    assert "box" not in config.load().machines


def test_unreachable_machine_does_not_stop_the_others(world):
    cfg = config.load()
    cfg.machines["server"].hosts = ["down"]
    cfg.backup.machines = ["server", "desk"]
    config.save(cfg)
    result = pdbu("backup")
    assert result.exit_code == cli_mod.EXIT_ERROR
    assert "No route to host" in result.output and "desk: success" in result.output
    assert (world["root"] / "desk/doc.txt").exists()
    records = json.loads(pdbu("history", "--json").output)
    assert {r["machine"]: r["result"] for r in records} == {"server": "failed", "desk": "success"}


def test_ssh_never_asks_and_always_checks_the_host_key(world):
    pdbu("backup", "-m", "server")
    log = (world["fake"] / "ssh.log").read_text().splitlines()
    assert log and all("StrictHostKeyChecking=yes" in line and "BatchMode=yes" in line for line in log)


def test_old_drive_setting_is_ignored(world):
    path = config.paths.config_file()
    path.write_text(path.read_text().replace("[machines.server]\n", '[machines.server]\ndrives = ["drive_b"]\n'))
    assert 'drives = ["drive_b"]' in path.read_text()
    assert pdbu("backup", "--drive-a").exit_code == 0
    assert (world["root"] / "server/doc.txt").exists()


@pytest.fixture
def two_drives(world, monkeypatch):
    """Both drives set up; ``connected`` says which are plugged in."""
    roots = {}
    cfg = config.load()
    for key in ("drive_a", "drive_b"):
        mount = world["tmp"] / key
        mount.mkdir()
        drive = getattr(cfg, key)
        drive.filesystem_uuid, drive.mount_point = f"FS-{key}", str(mount)
        roots[key] = mount / drive.backup_subdir
    config.save(cfg)
    connected = {"drive_a", "drive_b"}

    def detect(drive_cfg, devs=None):
        on = drive_cfg.filesystem_uuid[3:] in connected
        return devices.DriveStatus(
            label=drive_cfg.name, configured=True, connected=on, is_luks=True, locked=False,
            luks_device_path="/dev/fake", mapped_device_path="/dev/fake1" if on else None,
            filesystem_uuid=drive_cfg.filesystem_uuid if on else None,
            mountpoint=drive_cfg.mount_point if on else None, mounted=on, identity_verified=on,
        )

    monkeypatch.setattr(devices, "detect_drive_status", detect)
    return {"roots": roots, "connected": connected}


def used_drives():
    """Drive of each backup, newest first."""
    return [r["mode"] for r in json.loads(pdbu("history", "--json").output)]


def test_all_machines_go_to_one_drive_and_the_next_run_takes_the_other(two_drives):
    for key in ("drive_a", "drive_b", "drive_a"):
        assert pdbu("backup").exit_code == 0
        assert used_drives()[:2] == [key, key]
    for root in two_drives["roots"].values():
        assert (root / "desk/doc.txt").exists() and (root / "server/doc.txt").exists()


def test_only_a_successful_backup_changes_the_suggestion(two_drives):
    pdbu("backup", "--drive-a", "-m", "desk")
    cfg = config.load()
    cfg.machines["server"].hosts = ["down"]
    config.save(cfg)
    assert pdbu("backup", "--drive-b", "-m", "server").exit_code != 0
    assert json.loads(pdbu("drives", "--json").output)["recommended_next"] == "drive_b"
    assert json.loads(pdbu("status", "--json").output)["recommended_drive"] == "drive_b"


@pytest.mark.parametrize("answer, expected", [("\n", "drive_b"), ("a\n", "drive_a"), ("x\nB\n", "drive_b")])
def test_asks_which_drive_and_suggests_the_other(two_drives, monkeypatch, answer, expected):
    change(ask_machines=False)
    pdbu("backup", "--drive-a")
    monkeypatch.setattr(cli_mod, "_interactive", lambda ctx: True)
    result = pdbu("backup", input=answer)
    assert result.exit_code == 0 and "Backup Drive B (connected)  [suggested]" in result.output, result.output
    assert used_drives()[:2] == [expected, expected]


def test_the_drive_used_last_can_be_used_when_the_other_is_away(two_drives, monkeypatch):
    change(ask_machines=False)
    pdbu("backup", "--drive-a")
    two_drives["connected"].remove("drive_b")
    result = pdbu("backup")
    assert result.exit_code == 0 and "Backup Drive B is suggested, but it is not connected" in result.output
    monkeypatch.setattr(cli_mod, "_interactive", lambda ctx: True)
    result = pdbu("backup", input="\na\n")
    assert result.exit_code == 0 and "Plug it in and answer again" in result.output
    assert used_drives() == ["drive_a"] * 6


def test_no_drive_connected_is_a_failure(two_drives):
    two_drives["connected"].clear()
    result = pdbu("backup")
    assert result.exit_code == cli_mod.EXIT_ERROR and "Neither Backup Drive A nor Backup Drive B" in result.output


@pytest.mark.parametrize("bad", [
    {"hosts": ["-oProxyCommand=x"]}, {"hosts": ["h"], "username": "-l"}, {"hosts": ["h"], "home_directory": "/"},
    {"hosts": ["h"], "home_directory": "/home/../etc"}, {"hosts": ["h"]},
])
def test_unsafe_machine_settings_are_refused(bad):
    cfg = config.default_config()
    cfg.machines["m"] = config.MachineConfig(**bad)
    with pytest.raises(config.ConfigError):
        config.validate(cfg)


def test_machine_names_cannot_leave_the_backup_folder():
    for name in ("../x", "_system", ".x", "a/b", ""):
        cfg = config.default_config()
        cfg.machines[name] = config.MachineConfig(hosts=["h"], home_directory="/home/a")
        with pytest.raises(config.ConfigError):
            config.validate(cfg)


# -- databases, service data and settings -----------------------------------

def test_snapshot_holds_databases_services_and_settings(world):
    assert pdbu("backup", "-m", "server").exit_code == 0
    (snap,) = snapshots(world)
    items = {i["id"]: i for i in json.loads((snap / "manifest.json").read_text())["items"]}

    def text(item_id):
        return gzip.decompress((snap / items[item_id]["file"]).read_bytes()).decode()

    assert "members" in text("database/app-db") and "pages" in text("database/site-db")
    assert "users" in text("database/site-db.users") and "Linux" in text("info/system")
    # A running database is dumped, never copied raw; a stopped one is copied.
    assert "volume/uploads" in items and "volume/old_db" in items
    assert "volume/app_db" not in items and "volume/site_db" not in items

    system = world["fake"] / "system"
    out = world["tmp"] / "out"
    out.mkdir()
    subprocess.run(["tar", "-C", out, "-xf", snap / items[f"path{system}/srv"]["file"]], check=True)
    assert (out / str(system / "srv/file.txt").lstrip("/")).read_text() == "synced file"
    assert not (out / str(system / "srv/tmp").lstrip("/")).exists()

    db = items[f"sqlite{system}/lib/app/auth.db"]
    assert sqlite3.connect(snap / db["file"]).execute("select name from users").fetchall() == [("ann",)]
    listing = subprocess.run(["tar", "-tf", snap / items[f"path{system}/lib/app"]["file"]], capture_output=True, text=True).stdout
    assert "auth.db" not in listing

    assert snap.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o077 == 0 for p in snap.iterdir() if p.name in {i["file"] for i in items.values()})


def test_incomplete_dump_is_reported_and_not_counted(world):
    assert pdbu("backup", "-m", "server").exit_code == 0
    (world["fake"] / "break-app-db").touch()
    result = pdbu("backup", "-m", "server")
    assert result.exit_code == cli_mod.EXIT_ERROR
    assert "Result: partial" in result.output and "NOT saved: database/app-db" in result.output
    assert len(snapshots(world)) == 1  # the good one stays
    folders = [p.name for p in (world["root"] / "_system/server").iterdir()]
    assert any(name.endswith("-INCOMPLETE") for name in folders)


def test_missing_collector_makes_the_backup_partial_not_successful(world):
    (world["fake"] / "no-collector").touch()
    result = pdbu("backup", "-m", "server")
    assert result.exit_code == cli_mod.EXIT_ERROR and "install-collector server" in result.output
    assert (world["root"] / "server/doc.txt").exists()
    svc = service.PdbuService(config.load())
    assert svc.last_success("server", "drive_a") is None
    svc.close()


def test_unencrypted_drive_gets_no_system_data(world):
    world["state"]["luks"] = False
    result = pdbu("backup", "-m", "server")
    assert result.exit_code == cli_mod.EXIT_ERROR and "not encrypted" in result.output
    assert not (world["root"] / "_system").exists()
    change(allow_unencrypted_system_data=True)
    assert pdbu("backup", "-m", "server").exit_code == 0


def test_old_snapshots_are_thinned_and_unchanged_files_shared(world, monkeypatch):
    root = world["tmp"] / "snaps"
    stamps = iter(f"20260101-00000{n}" for n in range(9))
    monkeypatch.setattr(system_data.time, "strftime", lambda *_: next(stamps))
    for _ in range(4):
        system_data.create_snapshot(root, "server", None, keep=2)
    kept = system_data.complete_snapshots(root)
    assert [p.name for p in kept] == ["20260101-000002", "20260101-000003"]
    tar = next(p.name for p in kept[0].iterdir() if p.name.endswith("srv.tar"))
    assert (kept[0] / tar).stat().st_ino == (kept[1] / tar).stat().st_ino

    # A copy gone bad on the drive must be replaced, not shared again.
    (kept[1] / tar).write_bytes(b"rotten")
    assert system_data.verify_latest(root)[1] == [f"{tar} is damaged"]
    system_data.create_snapshot(root, "server", None, keep=2)
    assert system_data.verify_latest(root)[1] == []


def test_verify_reports_a_damaged_snapshot(world):
    pdbu("backup", "-m", "server")
    good = pdbu("verify", "-m", "server", "--drive-a")
    assert good.exit_code == 0 and "all files intact" in good.output, good.output
    (snap,) = snapshots(world)
    next(snap.glob("database_app-db*")).write_bytes(b"x")
    bad = pdbu("verify", "-m", "server", "--drive-a")
    assert bad.exit_code == cli_mod.EXIT_ERROR and "is damaged" in bad.output


def test_transfer_cut_short_is_rejected(tmp_path):
    item = {"id": "x", "kind": "path", "format": "tar", "estimate": 0}
    for script in ("printf data", "printf data; echo 'PDBU-END {\"size\": 9, \"sha256\": \"0\"}' >&2"):
        with pytest.raises(system_data.SystemDataError):
            system_data.fetch_item(["sh", "-c", script], item, tmp_path / f"f{len(script)}")


def test_cancel_leaves_no_half_snapshot(world):
    stop = threading.Event()
    stop.set()
    root = world["tmp"] / "snaps"
    with pytest.raises(system_data.Cancelled):
        system_data.create_snapshot(root, "server", None, keep=2, cancel_event=stop)
    assert list(root.iterdir()) == []


def test_collector_only_accepts_its_own_items(world):
    for item in ("path/etc/shadow", "path/etc; id", "../x"):
        result = subprocess.run(system_data.collector_command(None, "get", item), capture_output=True, text=True)
        assert result.returncode == 1 and result.stdout == "" and "unknown item" in result.stderr


# -- safety -----------------------------------------------------------------

def test_mass_deletion_is_refused_even_with_yes(world):
    home = world["homes"]["server"]
    for n in range(100):
        (home / f"f{n}").write_text("x")
    assert pdbu("backup", "-m", "server").exit_code == 0
    for n in range(100):
        (home / f"f{n}").unlink()
    refused = pdbu("-y", "backup", "-m", "server")
    assert refused.exit_code != 0 and "Refused" in refused.output
    assert (world["root"] / "server/f1").exists()
    assert pdbu("-y", "backup", "-m", "server", "--allow-large-delete").exit_code == 0
    assert not (world["root"] / "server/f1").exists()


def test_second_backup_at_the_same_time_is_refused(world):
    other = subprocess.Popen(["sleep", "30"])
    try:
        safety.acquire_operation_lock("op", "backup", "/a", "/b")
        lock = safety.paths.operation_lock_file()
        lock.write_text(json.dumps({**json.loads(lock.read_text()), "pid": other.pid}))
        result = pdbu("-y", "backup", "-m", "desk")
        assert result.exit_code == cli_mod.EXIT_SAFETY and "already running" in result.output
        assert lock.exists() and not (world["root"] / "desk/doc.txt").exists()
    finally:
        other.kill()
        other.wait()


def test_answering_yes_after_an_interrupted_run_continues(world):
    safety.acquire_operation_lock("op", "backup", "/a", "/b")
    lock = safety.paths.operation_lock_file()
    lock.write_text(json.dumps({**json.loads(lock.read_text()), "pid": 999999999}))
    assert pdbu("backup", "-m", "desk", input="y\n").exit_code == 0


def test_dry_run_writes_nothing_and_closes_only_drives_it_opened(world):
    assert pdbu("backup", "--dry-run").exit_code == 0
    assert world["state"]["unmounts"] == 0
    assert not (world["root"] / "server/doc.txt").exists() and not (world["root"] / "_system").exists()
    pdbu("backup", "-m", "desk")
    assert world["state"]["unmounts"] == 1


def test_vanished_files_still_count_as_success(world, monkeypatch):
    real = service.rsync_engine.run_live

    def vanished(*args, **kwargs):
        result = real(*args, **kwargs)
        result.returncode, result.stderr = 24, "file has vanished: x"
        return result

    monkeypatch.setattr(service.rsync_engine, "run_live", vanished)
    result = pdbu("backup", "-m", "desk")
    assert result.exit_code == 0 and "vanished" in result.output


# -- restore ----------------------------------------------------------------

def test_restore_without_a_backup_never_touches_the_home_folder(world):
    result = pdbu("-y", "restore", "--source", "drive-a", "--mirror-delete", "--conflict", "overwrite")
    assert result.exit_code != 0 and "holds no backup" in result.output
    assert (world["homes"]["desk"] / "doc.txt").exists()


def test_restore_of_another_machine_needs_a_destination(world):
    pdbu("backup", "-m", "server")
    assert pdbu("-y", "restore", "--source", "drive-a", "--machine", "server").exit_code == cli_mod.EXIT_USAGE
    out = world["tmp"] / "restored"
    out.mkdir()
    result = pdbu("-y", "restore", "--source", "drive-a", "--machine", "server", "--destination", str(out))
    assert result.exit_code == 0 and (out / "doc.txt").read_text() == "from server"


def test_declining_to_overwrite_keeps_the_newer_file(world):
    pdbu("backup", "-m", "desk")
    (world["homes"]["desk"] / "doc.txt").write_text("edited since the backup")
    result = pdbu("restore", "--source", "drive-a", input="n\ny\n")
    assert result.exit_code == 0, result.output
    assert (world["homes"]["desk"] / "doc.txt").read_text() == "edited since the backup"


def test_restoring_a_selected_folder_brings_its_contents(world):
    folder = world["homes"]["desk"] / "photos/2026"
    folder.mkdir(parents=True)
    (folder / "a.jpg").write_text("a")
    pdbu("backup", "-m", "desk")
    out = world["tmp"] / "restored"
    out.mkdir()
    assert pdbu("-y", "restore", "--source", "drive-a", "--path", "photos", "--destination", str(out)).exit_code == 0
    assert (out / "photos/2026/a.jpg").read_text() == "a" and not (out / "doc.txt").exists()


# -- settings and history ---------------------------------------------------

def test_machine_settings_survive_saving(world):
    before = config.load()
    config.save(before)
    assert config.load() == before and before.machines["server"].hosts == ["down", "server.lan"]


def test_old_history_is_assigned_to_the_machine_in_its_path(world):
    store = history.HistoryStore()
    for op, destination in (("1", "/media/A/pdbuBackups/server"), ("2", "/somewhere")):
        store.save(history.OperationRecord(
            operation_id=op, operation_type="backup", mode="drive_a", destination=destination, result="success", end_time=int(op)))
    svc = service.PdbuService(config.load(), history_store=store)
    assert svc.last_success("server", "drive_a") == 1 and svc.last_success("desk", "drive_a") == 2
    svc.close()


def test_last_good_backup_survives_history_clean_up(tmp_path):
    with history.HistoryStore(tmp_path / "h.sqlite3") as store:
        for op, start in (("old", 1.0), ("last", 2.0)):
            store.save(history.OperationRecord(
                operation_id=op, operation_type="backup", mode="drive_b", result="success", start_time=start, end_time=start))
        store.purge_older_than(90)
        assert store.get("old") is None and store.get("last") is not None


def test_status_shows_the_machine_that_is_behind(world):
    pdbu("backup", "-m", "desk")
    text = pdbu("status").output
    assert "Backup due now: yes" in text and "Last successful backup:" in text  # other scripts read these
    assert "server on Backup Drive A: last success never (OVERDUE)" in text
    names = {c["name"]: c["status"] for c in json.loads(pdbu("doctor", "--json").output)}
    assert names["Machine: desk on Backup Drive A"] == "ok" and names["Machine: server on Backup Drive A"] == "warn"


def test_broad_exclusions_are_pointed_out():
    cfg = config.default_config()
    cfg.exclusions.additional = ["cache/", "/Projects/cache/", "*.iso"]
    assert len([w for w in config.validate(cfg) if "every folder with that name" in w]) == 1
