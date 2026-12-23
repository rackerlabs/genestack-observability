#!/usr/bin/env python3
"""Provision the dedicated Keystone credential on an os-metrics install."""

import base64
import json
import os
import secrets
import subprocess
import sys


USERNAME = "os-metrics"
SERVICE = "service"
SECRET_NAME = "os-metrics-user"
PENDING = "observability.genestack.io/os-metrics-provisioning"


def kubectl(namespace, *args, document=None):
    result = subprocess.run(
        ["kubectl", "-n", namespace, *args],
        input=json.dumps(document) if document is not None else None,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def ensure_user(namespace):
    try:
        import openstack
        from keystoneauth1.identity.v3 import Password
    except ImportError as error:
        raise SystemExit("Install openstacksdk in the Python environment used by the installer.") from error

    raw_secret = kubectl(namespace, "get", "secret", SECRET_NAME, "--ignore-not-found", "-o", "json")
    credential = json.loads(raw_secret) if raw_secret else None
    if credential and PENDING not in credential["metadata"].get("annotations", {}):
        return

    cloud = openstack.connect(cloud=os.environ.get("OS_CLOUD"))
    identity = cloud.identity
    domain = identity.find_domain(SERVICE, ignore_missing=False)
    project = identity.find_project(SERVICE, domain_id=domain.id, ignore_missing=False)
    role = identity.find_role("reader", ignore_missing=False)
    user = identity.find_user(USERNAME, domain_id=domain.id)
    if not project.is_enabled:
        raise SystemExit("Keystone project service@service is disabled.")

    if credential:
        password = base64.b64decode(credential["data"]["password"], validate=True).decode()
        if not password:
            raise SystemExit("The pending os-metrics-user Secret has an empty password.")
    elif user:
        raise SystemExit(
            "Keystone user os-metrics@service already exists. Restore its password "
            "in monitoring/os-metrics-user before deploying."
        )
    else:
        # Persist the password first so a retry can resume after creating the
        # user or assigning its role. Create never overwrites another installer.
        password = secrets.token_urlsafe(36)
        kubectl(
            namespace, "create", "-f", "-",
            document={
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": SECRET_NAME,
                    "annotations": {PENDING: "pending"},
                },
                "type": "Opaque",
                "data": {"password": base64.b64encode(password.encode()).decode()},
            },
        )

    if not user:
        user = identity.create_user(
            name=USERNAME, domain_id=domain.id, is_enabled=True, password=password,
        )

    # Validate the saved password before modifying role membership on a retry.
    # An unscoped login works even if the role assignment has not happened yet.
    auth = Password(
        auth_url=cloud.config.get_auth_args()["auth_url"], user_id=user.id,
        password=password, unscoped=True,
    )
    auth.get_access(cloud.session)
    if not identity.validate_user_has_project_role(project, user, role):
        identity.assign_project_role_to_user(project, user, role)
    kubectl(namespace, "annotate", "secret", SECRET_NAME, f"{PENDING}-")
    print("Provisioned os-metrics with reader on service@service.")


if __name__ == "__main__":
    try:
        ensure_user(sys.argv[1])
    except Exception as error:
        # SDK and subprocess exception details may include credential material.
        sys.exit(f"os-metrics provisioning failed ({type(error).__name__}). "
                 "Check Keystone administrator access and Secret permissions, then retry.")
