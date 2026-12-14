#!/usr/bin/env python3
"""Render scoped writer grants; reconcile/remove old grants separately."""
import os
import re
import sys
from pathlib import Path

import yaml


def render(namespaces: str):
    role_name = "sre-agent-writer"
    template = Path(__file__).with_name("role-writer.yaml").read_text()
    targets = sorted({n.strip() for n in namespaces.split(",") if n.strip()})
    if not targets:
        raise ValueError("Set WRITE_NAMESPACES to at least one namespace")
    for namespace in targets:
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", namespace):
            raise ValueError(f"Invalid namespace: {namespace!r}")
        if namespace.startswith("kube-") or namespace == "sre-agent":
            raise ValueError(f"Cannot grant writer permissions in {namespace!r}")
        role = yaml.safe_load(template)
        role["metadata"]["namespace"] = namespace
        yield role
        yield {
            "apiVersion": role["apiVersion"], "kind": "RoleBinding",
            "metadata": {"name": role_name, "namespace": namespace},
            "subjects": [{"kind": "ServiceAccount", "name": "sre-agent", "namespace": "sre-agent"}],
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role_name},
        }


if __name__ == "__main__":
    try:
        yaml.safe_dump_all(list(render(os.getenv("WRITE_NAMESPACES", ""))), sys.stdout)
    except ValueError as e:
        sys.exit(str(e))
