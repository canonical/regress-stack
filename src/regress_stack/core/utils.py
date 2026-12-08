# Copyright 2025 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

import contextlib
import functools
import importlib.resources
import ipaddress
import logging
import math
import multiprocessing
import os
import pathlib
import platform
import re
import socket
import subprocess
import time
import typing

import pyroute2

from regress_stack.core import deployment, quiet, results

LOG = logging.getLogger(__name__)

REGRESS_STACK_DIR = pathlib.Path("/var/lib/regress-stack/")


@contextlib.contextmanager
def measure(section: str):
    start = time.time()
    try:
        yield
    finally:
        end = time.time()
        LOG.info("%s: %.2fs", section, end - start)


def warn_workaround(subject: str, detail: str) -> None:
    msg = f"temporary local workaround for {subject}: {detail}"
    print(f"WARNING: {msg}")
    LOG.warning(msg)


def print_ascii_banner(msg: str):
    width = 80
    print("#" * width)
    print(msg.center(width, "#"))
    print("#" * width)


@contextlib.contextmanager
def banner(msg: str):
    print_ascii_banner("START " + msg)
    yield
    print_ascii_banner("END " + msg)


def measure_time(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with measure("Function " + func.__name__):
            return func(*args, **kwargs)

    return wrapper


def run(
    cmd: str,
    args: typing.Sequence[str] = (),
    env: typing.Optional[typing.Dict[str, str]] = None,
    cwd: typing.Optional[str] = None,
    *,
    stderr_pattern: re.Pattern[str] | None = None,
) -> str:
    if deployment.current() is not None:
        # Legacy commands (migrations, image downloads) have never been bounded.
        return quiet.run(
            cmd, args, env=env, cwd=cwd, timeout=None, stderr_pattern=stderr_pattern
        )
    cmd_args = [cmd]
    cmd_args.extend(args)
    try:
        result = subprocess.run(
            cmd_args,
            shell=False,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
    except subprocess.CalledProcessError as e:
        LOG.error("Command %r failed with exit code %d", cmd, e.returncode)
        LOG.error("Command %r stdout: %s", cmd, e.stdout)
        LOG.error("Command %r stderr: %s", cmd, e.stderr)
        raise e
    LOG.debug(
        "Command %r stdout: %s, stderr: %s",
        " ".join(cmd_args),
        result.stdout,
        result.stderr,
    )
    return result.stdout


def system(
    cmd: str,
    env: typing.Optional[typing.Dict[str, str]] = None,
    cwd: typing.Optional[str] = None,
) -> int:
    context = deployment.current()
    if context is not None:
        return results.run(
            "sh", ["-c", cmd], env=env, cwd=cwd, secrets=tuple(context.values.values())
        )
    exit_code = -1
    saved_env = os.environ
    saved_cwd = os.getcwd()

    # NOTE: os.system does not check nor raise on non-zero return code from
    # command.
    #
    # We do try/finally for consistency and in the event we add handling of
    # OSError level exceptions at some point in the future.
    try:
        if env:
            os.environ.update(env)
        if cwd:
            os.chdir(cwd)
        exit_code = os.waitstatus_to_exitcode(os.system(cmd))
    finally:
        if env:
            os.environ = saved_env
        if cwd:
            os.chdir(saved_cwd)

    return exit_code


def sudo(
    cmd: str, args: typing.Sequence[str], user: typing.Optional[str] = None
) -> str:
    opts = []
    if user:
        opts = ["--user", user]
    return run("sudo", opts + [cmd, *args])


def restart_service(*services: str):
    run("systemctl", ["restart", *services])


def has_service(service: str) -> bool:
    """Check if a systemd unit named ``service`` is present."""
    try:
        result = subprocess.run(
            ["systemctl", "cat", service],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except OSError:
        return False


def restart_apache():
    restart_service("apache2")


def graceful_apache():
    """Gracefully reload apache2 (WSGI workers) without dropping connections."""
    run("systemctl", ["reload", "apache2"])


def enable_service(service: str):
    run("systemctl", ["enable", service])


def mask_server(service: str):
    """Mask a systemd service."""
    run("systemctl", ["mask", service])


def fqdn() -> str:
    context = deployment.current()
    return context.local.name if context else _fqdn()


@functools.lru_cache()
def _fqdn() -> str:
    return run("hostname", ["-f"]).strip()


@functools.lru_cache()
def _get_local_ip_by_default_route() -> typing.Tuple[str, int]:
    """Get host IP from default route interface."""
    with pyroute2.NDB() as ndb:
        default_route_ifindex = ndb.routes["default"]["oif"]
        iface = ndb.interfaces[default_route_ifindex]
        ipaddr = iface.ipaddr[socket.AF_INET]
        return ipaddr["address"], ipaddr["prefixlen"]


def my_ip() -> str:
    context = deployment.current()
    return context.local.address if context else _my_ip()


@functools.lru_cache()
def _my_ip() -> str:
    try:
        return _get_local_ip_by_default_route()[0]
    except Exception:
        LOG.exception("Failed to get local IP by default route")
        return "127.0.0.1"


@functools.lru_cache()
def my_network() -> str:
    try:
        ipaddr = _get_local_ip_by_default_route()
        return str(ipaddress.ip_network(f"{ipaddr[0]}/{ipaddr[1]}", strict=False))
    except Exception:
        LOG.exception("Failed to get local IP by default route")
        return "127.0.0.1/8"


def exists_cache(path: pathlib.Path):
    """Wrapped function is not executed if resulting file exists."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if path.exists():
                return path
            result = func(*args, **kwargs)
            return result

        return wrapper

    return decorator


def machine() -> str:
    """Return machine type."""
    machine_name = platform.machine().lower()
    if machine_name == "x86_64":
        return "amd64"
    elif machine_name == "aarch64":
        return "arm64"
    elif machine_name == "powerpc":
        return "ppc64el"
    return machine_name


def release() -> str:
    """Return release name."""
    try:
        return platform.freedesktop_os_release()["VERSION_CODENAME"]
    except Exception:
        LOG.exception("Failed to get release name")
        return "noble"


def tempest_version() -> typing.Optional[tuple]:
    """Return tempest version as (major, minor, patch) tuple, or None."""
    try:
        return _parse_tempest_version(run("tempest", ["--version"]))
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None


def _parse_tempest_version(output: str) -> typing.Optional[tuple]:
    match = re.search(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b", output)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def mark_setup(name: str):
    """Mark task as done."""
    REGRESS_STACK_DIR.mkdir(parents=True, exist_ok=True)
    done_file = REGRESS_STACK_DIR / (name + ".setup")
    done_file.touch()
    return done_file


def is_setup_done(name: str) -> bool:
    """Check if task is done."""
    done_file = REGRESS_STACK_DIR / (name + ".setup")
    return done_file.exists()


def write_resource(
    package: str,
    resource: str,
    destination: pathlib.Path,
    mode: int = 0o644,
    overwrite: bool = False,
) -> bool:
    """Write a packaged resource to destination."""
    if destination.exists() and not overwrite:
        return False
    data = importlib.resources.files(package).joinpath(resource).read_text()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(data)
    destination.chmod(mode)
    return True


def concurrency_cb(arg: str) -> int:
    """Handle concurrency argument, for use with ArgumentParser.

    :raises: ValueError.
    """
    if arg == "auto":
        return math.ceil(multiprocessing.cpu_count() / 3)
    return int(arg)
