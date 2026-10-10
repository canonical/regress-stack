# Copyright 2025 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

import functools
import logging
import os
import pathlib
import typing

import openstack

from regress_stack import topology
from regress_stack.core import utils as core_utils
from regress_stack.core.deployment import private_write
from regress_stack.modules import mysql, utils
from regress_stack.modules import utils as module_utils
from regress_stack.roles import Role

LOG = logging.getLogger(__name__)

DEPENDENCIES = {
    mysql,
}
PACKAGES = ["keystone", "apache2", "libapache2-mod-wsgi-py3", "memcached"]
LOGS = ["/var/log/keystone/"]

CONF = "/etc/keystone/keystone.conf"
ADMIN_PASSWORD = "changeme"
ADMIN_USERNAME = "admin"
ADMIN_PROJECT = "admin"
DEFAULT_DOMAIN_NAME = "Default"
SERVICE_DOMAIN = "service"
SERVICE_PROJECT = "service"
RESOURCE_PKG = "regress_stack.resources"
PUBLIC_WSGI = pathlib.Path("/usr/bin/keystone-wsgi-public")
ADMIN_WSGI = pathlib.Path("/usr/bin/keystone-wsgi-admin")


def _ensure_wsgi_scripts() -> None:
    for resource, destination in (
        ("keystone-wsgi-public", PUBLIC_WSGI),
        ("keystone-wsgi-admin", ADMIN_WSGI),
    ):
        if destination.exists():
            continue
        core_utils.warn_workaround(
            "keystone packaging",
            f"{destination.name} is missing; installing a local shim until the Ubuntu package is fixed",
        )
        core_utils.write_resource(
            RESOURCE_PKG,
            resource,
            destination,
            mode=0o755,
        )


def setup():
    username, password = mysql.ensure_service("keystone")
    _ensure_wsgi_scripts()
    core_utils.run(
        "sed",
        [
            "-i",
            "s|keystone-public processes=5 threads=1|keystone-public processes=1 threads=1|",
            "/etc/apache2/sites-enabled/keystone.conf",
        ],
    )
    module_utils.cfg_set(
        CONF,
        (
            "database",
            "connection",
            mysql.connection_string("keystone", username, password),
        ),
        ("database", "max_pool_size", "1"),
        ("token", "provider", "fernet"),
    )
    # LP #2154897 mitigation
    # REMOVE this block once resolute ships Python 3.14.5, which reverts the incremental
    # GC change (cpython#142516) and eliminates the keystone leak.
    module_utils.cfg_set(
        CONF,
        ("cache", "enabled", "true"),
        ("cache", "backend", "dogpile.cache.memcached"),
        ("cache", "expiration_time", "600"),
    )
    LOG.debug("Running keystone-manage db_sync...")
    topology.shared_sudo(
        "keystone-manage",
        ["--config-dir", "/etc/keystone", "db_sync"],
        user="keystone",
    )
    if topology.owns_shared_state():
        opts = "--keystone-user", "keystone", "--keystone-group", "keystone"
        LOG.debug("Running bootstrapping keystone...")
        core_utils.run("keystone-manage", ["fernet_setup", *opts])
        core_utils.run("keystone-manage", ["credential_setup", *opts])
        core_utils.run(
            "keystone-manage",
            [
                "bootstrap",
                "--bootstrap-password",
                admin_password(),
                "--bootstrap-admin-url",
                auth_url(),
                "--bootstrap-internal-url",
                auth_url(),
                "--bootstrap-public-url",
                auth_url(),
                "--bootstrap-region-id",
                utils.REGION,
            ],
        )
    core_utils.restart_apache()
    authrc = auth_rc()
    if topology.explicit():
        # Deployment credentials are generated secrets; never print them.
        private_write(pathlib.Path("~/auth.rc").expanduser(), authrc)
    else:
        print(authrc)
        pathlib.Path("~/auth.rc").expanduser().write_text(authrc)
    domain = ensure_domain(SERVICE_DOMAIN)
    ensure_project(SERVICE_PROJECT, domain.id)
    ensure_role("_member_")


def auth_env() -> typing.Dict[str, str]:
    return {
        "OS_USERNAME": ADMIN_USERNAME,
        "OS_PASSWORD": admin_password(),
        "OS_PROJECT_NAME": ADMIN_PROJECT,
        "OS_USER_DOMAIN_NAME": DEFAULT_DOMAIN_NAME,
        "OS_PROJECT_DOMAIN_NAME": DEFAULT_DOMAIN_NAME,
        "OS_AUTH_URL": auth_url(),
        "OS_IDENTITY_API_VERSION": "3",
        "OS_REGION_NAME": utils.REGION,
    }


def account_dict(service: str, password: str) -> typing.Dict[str, str]:
    return {
        "auth_url": auth_url(),
        "auth_type": "password",
        "project_domain_name": SERVICE_DOMAIN,
        "user_domain_name": SERVICE_DOMAIN,
        "project_name": SERVICE_PROJECT,
        "username": service,
        "password": password,
        "region_name": utils.REGION,
    }


def authtoken_service(service: str, password: str) -> typing.Dict[str, str]:
    return {
        **account_dict(service, password),
        "www_authenticate_uri": auth_url(),
        "service_token_roles": "admin,service",
        "service_token_roles_required": "true",
    }


def auth_rc():
    return "\n".join(f"export {k}={v}" for k, v in auth_env().items())


def o7k() -> "openstack.connection.Connection":
    env = auth_env()
    os.environ.update(env)
    # Key the cached connection by everything it is built from, so a
    # different deployment context or phase never reuses it.
    return _connect(
        tuple(sorted(env.items())),
        tuple(sorted(topology.setup_client_overrides().items())),
    )


@functools.lru_cache()
def _connect(
    env: typing.Tuple[typing.Tuple[str, str], ...],
    overrides: typing.Tuple[typing.Tuple[str, str], ...],
):
    # openstack.connect() reads env from os.environ; it is part of the key.
    return openstack.connect(load_envvars=True, **dict(overrides))


def reset_connection() -> None:
    _connect.cache_clear()


@functools.lru_cache()
def region() -> str:
    conn = o7k()
    return conn.identity.find_region(utils.REGION).id


def ensure_domain(name: str):
    conn = o7k()
    LOG.debug("Ensuring domain %r exists...", name)
    domain = conn.identity.find_domain(name, ignore_missing=True)
    if domain:
        return domain
    LOG.debug("Creating domain %r...", name)
    if not topology.owns_shared_state():
        raise RuntimeError("Bootstrap identity resource is missing")
    return conn.identity.create_domain(name=name)


@functools.lru_cache()
def service_domain() -> str:
    conn = o7k()
    return conn.identity.find_domain(SERVICE_DOMAIN).id


@functools.lru_cache()
def default_domain() -> str:
    conn = o7k()
    return conn.identity.find_domain(DEFAULT_DOMAIN_NAME).id


@functools.lru_cache()
def admin_user():
    conn = o7k()
    return conn.identity.find_user(ADMIN_USERNAME, domain_id=default_domain())


def ensure_project(name: str, domain: str):
    conn = o7k()
    LOG.debug("Ensuring project %r exists...", name)

    project = conn.identity.find_project(name, domain_id=domain, ignore_missing=True)
    if project:
        return project
    LOG.debug("Creating project %r...", name)
    if not topology.owns_shared_state():
        raise RuntimeError("Bootstrap identity resource is missing")
    return conn.identity.create_project(name=name, domain_id=domain)


@functools.lru_cache()
def service_project() -> str:
    conn = o7k()
    return conn.identity.find_project(SERVICE_PROJECT, service_domain()).id


def ensure_service_account(name: str, type: str, url: str) -> typing.Tuple[str, str]:
    """Ensure service account exists for a given service.


    Args:
        name: Name of the service.

    Returns:
        Tuple of (username, password).
    """
    password = topology.secret(f"keystone/{name}", "changeme")
    if not topology.is_bootstrap_node():
        return name, password

    user = ensure_user(name, password, service_domain())
    ensure_admin(user, service_project())
    ensure_service_role(user, service_project())

    service = ensure_service(name, type)
    ensure_endpoint(service, url)

    return name, password


def ensure_user(name, password, domain):
    conn = o7k()
    LOG.debug("Ensuring user %r exists...", name)

    user = conn.identity.find_user(name, domain_id=domain, ignore_missing=True)
    if user:
        return user
    LOG.debug("Creating user %r...", name)
    if not topology.owns_shared_state():
        raise RuntimeError("Bootstrap identity resource is missing")
    return conn.identity.create_user(name=name, password=password, domain_id=domain)


@functools.lru_cache()
def admin_role():
    conn = o7k()
    return conn.identity.find_role("admin")


def ensure_role(name: str):
    conn = o7k()
    LOG.debug("Ensuring role %r exists...", name)
    role = conn.identity.find_role(name, ignore_missing=True)
    if role:
        return role
    LOG.debug("Creating role %r...", name)
    if not topology.owns_shared_state():
        raise RuntimeError("Bootstrap identity resource is missing")
    return conn.identity.create_role(name=name)


def ensure_admin(user, project):
    if not topology.owns_shared_state():
        return
    conn = o7k()
    LOG.debug("Ensuring user %r is admin of project %r...", user.name, project)

    conn.identity.assign_project_role_to_user(project, user, admin_role().id)


def ensure_service_role(user, project):
    conn = o7k()
    LOG.debug(
        'Ensuring user %r has "service" role on project %r...', user.name, project
    )

    conn.identity.assign_project_role_to_user(project, user, ensure_role("service").id)


def ensure_service(name: str, type: str):
    conn = o7k()
    LOG.debug("Ensuring service %r exists...", name)
    service = conn.identity.find_service(name, ignore_missing=True)
    if service:
        return service
    LOG.debug("Creating service %r...", name)
    if not topology.owns_shared_state():
        raise RuntimeError("Bootstrap identity resource is missing")
    return conn.identity.create_service(name=name, type=type)


def _ensure_endpoint_interface(
    conn, service, url: str, region: str, interface: str, endpoints: list
):
    for endpoint in endpoints:
        if endpoint.interface == interface:
            return endpoint

    LOG.debug("Creating endpoint %r:%s...", service.name, interface)
    return conn.identity.create_endpoint(
        service_id=service.id, url=url, interface=interface, region_id=region
    )


def ensure_endpoint(service, url: str):
    if not topology.owns_shared_state():
        return
    conn = o7k()
    LOG.debug("Ensuring endpoints %r exists...", service.name)
    endpoints = list(conn.identity.endpoints(service_id=service.id))
    for interface in ("public", "internal", "admin"):
        _ensure_endpoint_interface(conn, service, url, region(), interface, endpoints)
    # Clear connection after updating endpoints
    conn.close()
    reset_connection()


def grant_domain_role(user, role, domain):
    if not topology.owns_shared_state():
        return
    conn = o7k()
    LOG.debug("Granting role %r to user %r...", role, user)
    try:
        domain.assign_role_to_user(conn.identity, user, role, False)
    except TypeError as e:
        # Fallback for caracal and under
        if "were given" in str(e):
            domain.assign_role_to_user(conn.identity, user, role)
        else:
            raise e


def grant_project_role(user, role, project):
    if not topology.owns_shared_state():
        return
    conn = o7k()
    LOG.debug("Granting role %r to user %r...", role, user)
    try:
        project.assign_role_to_user(conn.identity, user, role, False)
    except TypeError as e:
        # Fallback for caracal and under
        if "were given" in str(e):
            project.assign_role_to_user(conn.identity, user, role)
        else:
            raise e


def auth_url() -> str:
    return topology.service_url(5000, "/v3/")


def admin_password() -> str:
    return topology.secret("keystone/admin", ADMIN_PASSWORD)


EXPLICIT_ROLES: dict[str, Role] = {
    "controller": Role(("mysql",)),
}
