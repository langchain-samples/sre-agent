import os
import subprocess

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--record-snapshots", action="store_true", help="Record scoped kind fixtures"
    )


@pytest.fixture
def kind_context(monkeypatch):
    context = os.getenv("E2E_KUBE_CONTEXT")
    if not context:
        pytest.skip("E2E_KUBE_CONTEXT is not set")
    if context != "kind-sre-e2e":
        pytest.fail("Fault fixtures may only run against context kind-sre-e2e")
    nodes = subprocess.run(
        [
            "kubectl",
            "--context",
            context,
            "--request-timeout=10s",
            "get",
            "nodes",
            "-o",
            "name",
        ],
        check=True,
        text=True,
        capture_output=True,
        timeout=15,
    ).stdout.splitlines()
    if "node/sre-e2e-control-plane" not in nodes or not all(
        node.startswith("node/sre-e2e-") for node in nodes
    ):
        pytest.fail("Selected context does not expose the expected kind nodes")
    from kubernetes import config as kube_config

    from tools import k8s_client

    kube_config.load_kube_config(context=context)
    monkeypatch.setattr(k8s_client, "_initialized", True)
    return context


@pytest.fixture
def sandbox(kind_context):
    created = []
    env = os.environ.copy()

    def kubectl(*args):
        return subprocess.run(
            ["kubectl", "--context", kind_context, "--request-timeout=75s", *args],
            check=True,
            text=True,
            capture_output=True,
            timeout=85,
            env=env,
        ).stdout

    def apply(name, manifest):
        namespace = f"e2e-{name}"
        # Never adopt or delete pre-existing namespaces (including another test run's).
        kubectl("create", "namespace", namespace)
        created.append(namespace)
        kubectl("-n", namespace, "apply", "-f", str(manifest))
        return namespace

    yield apply, kubectl
    for namespace in created:
        kubectl("delete", "namespace", namespace, "--wait=true", "--timeout=70s")
