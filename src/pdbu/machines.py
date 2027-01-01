"""Which machines PDBU backs up, and how it reaches them.

PDBU runs on the machine the backup drives are plugged into. Every other
machine is *pulled* from over SSH, so it needs neither PDBU nor a drive of
its own. A ``[machines.NAME]`` section without ``hosts`` (or named after this
computer) is this machine itself.
"""

from __future__ import annotations

import shlex
import socket
import subprocess
from dataclasses import dataclass

from pdbu import procutil
from pdbu.config import Config, MachineConfig
from pdbu.rsync_engine import SSHOptions, build_ssh_command_tokens


class MachineError(Exception):
    pass


@dataclass
class Machine:
    name: str
    cfg: MachineConfig
    is_local: bool
    implicit: bool = False  # not in the settings file: this machine, home folder only


def local_hostname() -> str:
    return socket.gethostname().split(".")[0]


def all_machines(cfg: Config) -> dict[str, Machine]:
    """Every known machine; this one is always included, and comes first."""
    hostname = local_hostname()
    found = {
        name: Machine(name, m, is_local=not m.hosts or name == hostname) for name, m in cfg.machines.items()
    }
    local = [m.name for m in found.values() if m.is_local]
    if len(local) > 1:
        raise MachineError(
            f"These machines all describe this computer: {', '.join(local)}. Give every other machine its 'hosts'."
        )
    if not local:
        implicit = Machine(hostname, MachineConfig(include_system=False), is_local=True, implicit=True)
        found = {hostname: implicit, **found}
    return dict(sorted(found.items(), key=lambda pair: not pair[1].is_local))


def local_machine(cfg: Config) -> Machine:
    return next(m for m in all_machines(cfg).values() if m.is_local)


def default_selection(cfg: Config) -> list[str]:
    """Machines a backup covers when none are named."""
    known = all_machines(cfg)
    unknown = [name for name in cfg.backup.machines if name not in known]
    if unknown:
        raise MachineError(f"backup.machines names unknown machine(s): {', '.join(unknown)}")
    return list(dict.fromkeys(cfg.backup.machines)) or [local_machine(cfg).name]


def home_directory(cfg: Config, machine: Machine) -> str:
    if machine.is_local:
        return machine.cfg.home_directory or cfg.source.home_directory
    return machine.cfg.home_directory


def ssh_options(machine: Machine, host: str) -> SSHOptions:
    return SSHOptions(
        host=host,
        port=machine.cfg.port,
        username=machine.cfg.username,
        identity_file=machine.cfg.identity_file,
        # Always strict: an address can later belong to another computer, and
        # mirroring that one would replace this machine's backup.
        strict_host_key_checking=True,
        connect_timeout_seconds=8,
        batch_mode=True,
    )


def ssh_target(ssh: SSHOptions) -> str:
    return f"{ssh.username}@{ssh.connect_target}" if ssh.username else ssh.connect_target


def command_for(ssh: SSHOptions | None, args: list[str]) -> list[str]:
    """``args`` as run on the machine: directly, or quoted for the remote shell."""
    if ssh is None:
        return list(args)
    return [*build_ssh_command_tokens(ssh), ssh_target(ssh), shlex.join(args)]


def connect(cfg: Config, machine: Machine) -> SSHOptions | None:
    """Find an address that answers. None means this machine, no SSH needed."""
    if machine.is_local:
        return None
    script = "exit 0"
    if machine.cfg.include_home:
        script = f"test -d {shlex.quote(home_directory(cfg, machine))} || exit 3; command -v rsync >/dev/null || exit 4"
    problems = []
    for host in machine.cfg.hosts:
        ssh = ssh_options(machine, host)
        try:
            result = procutil.run([*build_ssh_command_tokens(ssh), ssh_target(ssh), script], timeout=30)
        except subprocess.TimeoutExpired:
            problems.append(f"{host}: no answer")
            continue
        if result.returncode == 0:
            return ssh
        if result.returncode == 3:
            raise MachineError(f"{machine.name} ({host}) has no folder {home_directory(cfg, machine)}")
        if result.returncode == 4:
            raise MachineError(f"rsync is not installed on {machine.name} ({host})")
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        problems.append(f"{host}: {lines[-1] if lines else f'ssh ended with code {result.returncode}'}")
    raise MachineError(f"Could not reach {machine.name}. " + "; ".join(problems))
