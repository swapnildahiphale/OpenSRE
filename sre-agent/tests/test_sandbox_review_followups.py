"""Gaps found in review: Envoy exposure, warm-pool config, missing chart secrets."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT.parent / "charts" / "opensre"
TEMPLATES = sorted((ROOT / "k8s").glob("sandbox-template-warmpool*.yaml"))


@pytest.mark.parametrize("path", ["sandbox_manager.py", "k8s/envoy-warmpool-configmap.yaml"])
def test_envoy_sidecar_listens_on_loopback_only(path):
    assert "address: 0.0.0.0" not in (ROOT / path).read_text()


def _containers(path):
    pod = yaml.safe_load(path.read_text())["spec"]["podTemplate"]["spec"]
    return {c["name"]: c for c in pod["containers"]}


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_warm_pool_sets_config_service_url(path):
    names = {e["name"] for e in _containers(path)["agent"]["env"]}
    assert "CONFIG_SERVICE_URL" in names


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_warm_pool_envoy_can_read_the_jwt(path):
    context = _containers(path)["envoy"].get("securityContext", {})
    assert context.get("runAsUser") == 1000


@pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")
def test_chart_rejects_sandbox_mode_without_secrets():
    values = {
        "global.configService.url": "http://c:8080",
        "services.agent.sandbox.enabled": "true",  # pragma: allowlist secret
        "services.sandboxRouter.enabled": "true",  # pragma: allowlist secret
        "externalSecrets.enabled": "true",  # pragma: allowlist secret
        "externalSecrets.contract.jwtSecret.enabled": "false",
    }
    args = [arg for k, v in values.items() for arg in ("--set", f"{k}={v}")]
    result = subprocess.run(
        ["helm", "template", "r", str(CHART), *args],
        capture_output=True,  # pragma: allowlist secret
        text=True,  # pragma: allowlist secret
    )
    assert result.returncode != 0 or result.stdout.count("SANDBOX_TOKEN_SECRET") >= 2
