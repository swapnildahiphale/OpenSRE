"""Rendered Helm manifests for sandbox-router auth and NetworkPolicies."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "charts" / "opensre"
SANDBOX = [
    "services.agent.sandbox.enabled=true",  # pragma: allowlist secret
    "services.sandboxRouter.enabled=true",  # pragma: allowlist secret
]
SHARED = "INVESTIGATE_AUTH_TOKEN"
DERIVE = "SANDBOX_TOKEN_SECRET"

pytestmark = pytest.mark.skipif(
    not shutil.which("helm") or not (CHART / "charts").is_dir(),
    reason="needs the helm CLI and `helm dependency build charts/opensre`",
)


def render(*values, files=()):
    cmd = ["helm", "template", "test", str(CHART)]
    for f in files:
        cmd += ["-f", str(CHART / f)]
    for v in ("global.configService.url=http://test:8080", *values):
        cmd += ["--set", v]
    out = subprocess.run(
        cmd,
        capture_output=True,  # pragma: allowlist secret
        text=True,  # pragma: allowlist secret
        check=True,  # pragma: allowlist secret
    ).stdout  # pragma: allowlist secret
    return [d for d in yaml.safe_load_all(out) if d]


def find(docs, kind, name):
    return [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]


def container_env(docs, name):
    (deployment,) = find(docs, "Deployment", name)
    env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    names = [e["name"] for e in env]
    assert len(names) == len(set(names)), "duplicate env entries"
    return {e["name"]: e for e in env}


@pytest.mark.parametrize(
    "eso, secret",
    [
        ("true", "opensre-jwt-secret"),  # pragma: allowlist secret
        ("false", "opensre-sre-agent-env"),
    ],  # pragma: allowlist secret
)
def test_agent_and_router_read_the_same_secrets(eso, secret):
    docs = render(*SANDBOX, f"externalSecrets.enabled={eso}")
    for deployment in ("opensre-agent", "sandbox-router-deployment"):
        env = container_env(docs, deployment)
        for key in (SHARED, DERIVE):
            ref = env[key]["valueFrom"]["secretKeyRef"]
            assert ref == {"name": secret, "key": key}


def test_external_secret_syncs_token_secret_only_in_sandbox_mode():
    def synced(docs):
        (es,) = find(docs, "ExternalSecret", "opensre-jwt-secret")
        return {d["secretKey"] for d in es["spec"]["data"]}

    assert DERIVE not in synced(render("externalSecrets.enabled=true"))  # pragma: allowlist secret
    assert DERIVE in synced(
        render(*SANDBOX, "externalSecrets.enabled=true")  # pragma: allowlist secret
    )  # pragma: allowlist secret


def test_cross_namespace_policies_and_rbac():
    docs = render(*SANDBOX, "namespace=control", "services.agent.sandbox.namespace=pods")
    (router,) = find(docs, "NetworkPolicy", "sandbox-router-ingress")
    assert router["metadata"]["namespace"] == "control"

    (sandbox,) = find(docs, "NetworkPolicy", "opensre-sandbox-ingress")
    assert sandbox["metadata"]["namespace"] == "pods"
    assert sandbox["spec"]["ingress"][0]["from"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "control"}},
            "podSelector": {"matchLabels": {"app": "sandbox-router"}},
        }
    ]
    for kind in ("Role", "RoleBinding"):
        (doc,) = find(docs, kind, "opensre-agent-sandbox-manager")
        assert doc["metadata"]["namespace"] == "pods"


@pytest.mark.parametrize(
    "values",
    [
        ["services.agent.sandbox.enabled=true"],  # pragma: allowlist secret
        [*SANDBOX, "services.sandboxRouter.networkPolicy.enabled=false"],
    ],
)
def test_no_sandbox_policies_without_router_or_when_disabled(values):
    docs = render(*values)
    assert not find(docs, "NetworkPolicy", "sandbox-router-ingress")
    assert not find(docs, "NetworkPolicy", "opensre-sandbox-ingress")


def test_simple_mode_does_not_need_the_token_secret():
    docs = render(files=["values.self-hosted-simple.yaml"])
    env = container_env(docs, "opensre-agent")
    assert SHARED in env
    assert DERIVE not in env
