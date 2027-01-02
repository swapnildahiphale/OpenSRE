"""Chart: every platform secret a pod reads has a source, or the render fails."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).parents[2] / "charts/opensre"
SIMPLE = "values.self-hosted-simple.yaml"
AUTH = {"INTERNAL_SERVICE_SECRET", "INVESTIGATE_AUTH_TOKEN", "ENCRYPTION_KEY"}

pytestmark = pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")


@pytest.fixture(scope="module")
def chart(tmp_path_factory):
    """Copy without the database subcharts, which need a network download."""
    copy = tmp_path_factory.mktemp("chart") / "opensre"
    shutil.copytree(CHART, copy)
    meta = yaml.safe_load((copy / "Chart.yaml").read_text())
    del meta["dependencies"]
    (copy / "Chart.yaml").write_text(yaml.safe_dump(meta))
    (copy / "Chart.lock").unlink()
    return copy


def _render(chart, *overrides, values=None):
    cmd = ["helm", "template", "t", str(chart)]
    if values:
        cmd += ["-f", str(chart / values)]
    for item in ("global.configService.url=http://config:8080", *overrides):
        cmd += ["--set", item]
    return subprocess.run(cmd, capture_output=True, text=True)  # pragma: allowlist secret


def _docs(result):
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _refs(docs):
    """{(workload, env name): (secret, key)} for the platform secrets."""
    refs = {}

    def walk(node, owner):
        if isinstance(node, dict):
            ref = (node.get("valueFrom") or {}).get("secretKeyRef")
            if ref and node.get("name") in AUTH:
                refs[(owner, node["name"])] = (ref["name"], ref["key"])
            for child in node.values():
                walk(child, owner)
        elif isinstance(node, list):
            for child in node:
                walk(child, owner)

    for doc in docs:
        walk(doc, doc["metadata"]["name"])
    return refs


ALL_ON = (
    "services.k8sGateway.enabled=true",  # pragma: allowlist secret
    "services.teamsBot.enabled=true",  # pragma: allowlist secret
    "services.teamsBot.image=x:1",
)


def test_external_secrets_profile_creates_everything_it_references(chart):
    docs = _docs(_render(chart, *ALL_ON))
    created = {
        (doc["spec"]["target"]["name"], item["secretKey"])
        for doc in docs
        if doc["kind"] == "ExternalSecret"
        for item in doc["spec"]["data"]
    }
    refs = _refs(docs)
    assert {name for _, name in refs} == AUTH
    assert set(refs.values()) <= created
    for workload in ("opensre-config-service", "opensre-k8s-gateway", "opensre-agent"):
        assert (workload, "INTERNAL_SERVICE_SECRET") in refs


@pytest.mark.parametrize("values", [None, SIMPLE])
@pytest.mark.parametrize("jwt", ["true", "false"])  # pragma: allowlist secret
def test_without_external_secrets_pods_use_the_documented_secrets(chart, values, jwt):
    refs = _refs(
        _docs(
            _render(
                chart,
                *ALL_ON,
                "externalSecrets.enabled=false",
                f"externalSecrets.contract.jwtSecret.enabled={jwt}",
                values=values,
            )
        )
    )
    assert refs
    for (_, name), (secret, _) in refs.items():
        assert secret == {
            "INTERNAL_SERVICE_SECRET": "opensre-config-service-env",
            "INVESTIGATE_AUTH_TOKEN": "opensre-sre-agent-env",
        }[name]


@pytest.mark.parametrize(
    "overrides, message",
    [
        (["externalSecrets.contract.jwtSecret.enabled=false"], "has no source"),
        (
            ["externalSecrets.contract.jwtSecret.internalServiceSecretRemoteRefKey="],
            "INTERNAL_SERVICE_SECRET has no source",
        ),
        (
            ["externalSecrets.contract.jwtSecret.investigateAuthTokenRemoteRefKey="],
            "INVESTIGATE_AUTH_TOKEN has no source",
        ),
        (
            ["externalSecrets.contract.encryptionKey.enabled=false"],
            "ENCRYPTION_KEY has no source",
        ),
        (
            ["services.configService.encryptionKey=null"],
            "ENCRYPTION_KEY has no source",
        ),
        (
            ["externalSecrets.enabled=false", "secrets.configServiceEnv="],
            "secrets.configServiceEnv",
        ),
        (
            ["externalSecrets.enabled=false", "secrets.sreAgentEnv="],
            "INVESTIGATE_AUTH_TOKEN",
        ),
    ],
)
def test_render_fails_when_a_secret_has_no_source(chart, overrides, message):
    result = _render(chart, *overrides)
    assert result.returncode != 0
    assert message in result.stderr


def test_encryption_key_may_come_from_a_secret_managed_elsewhere(chart):
    refs = _refs(
        _docs(
            _render(
                chart,
                "externalSecrets.contract.encryptionKey.enabled=false",
                "services.configService.encryptionKey.secretName=my-own",
            )
        )
    )
    assert refs[("opensre-config-service", "ENCRYPTION_KEY")][0] == "my-own"


def test_cleanup_job_script_has_no_comment_inside_a_continued_command(chart):
    docs = _docs(_render(chart))
    job = next(doc for doc in docs if doc["kind"] == "CronJob")
    pod = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    script = pod["containers"][0]["command"][2]
    assert "pragma" not in script
    assert subprocess.run(["sh", "-n", "-c", script]).returncode == 0


@pytest.mark.parametrize("values", [None, SIMPLE])
def test_signed_credential_reads_can_be_required(chart, values):
    flag = "services.configService.requireSignedCredentialReads=true"  # pragma: allowlist secret
    name = "INTERNAL_CREDENTIALS_REQUIRE_SIGNED_TOKEN"
    assert name not in _render(chart, values=values).stdout
    assert _render(chart, flag, values=values).stdout.count(name) == 1


@pytest.mark.parametrize("external_secrets", ["true", "false"])  # pragma: allowlist secret
@pytest.mark.parametrize("values", [None, SIMPLE])
def test_mcp_preview_is_off_unless_switched_on(chart, values, external_secrets):
    def preview_env(*overrides):
        docs = _docs(
            _render(
                chart,
                f"externalSecrets.enabled={external_secrets}",
                "externalSecrets.contract.jwtSecret.enabled=true",  # pragma: allowlist secret
                *overrides,
                values=values,
            )
        )
        [service] = [
            doc
            for doc in docs
            if doc["kind"] == "Deployment"
            and doc["metadata"]["name"] == "opensre-config-service"
        ]
        env = service["spec"]["template"]["spec"]["containers"][0]["env"]
        return [(e["name"], e["value"]) for e in env if "MCP_PREVIEW" in e["name"]]

    setting = "services.configService.mcpPreview"
    commands = ("MCP_PREVIEW_ALLOWED_COMMANDS", "npx,uvx")
    off = [("MCP_PREVIEW_ENABLED", "false"), commands]
    assert preview_env() == off
    assert preview_env(f"{setting}.enabled=yes-please") == off
    assert preview_env(f"{setting}.enabled=true") == [  # pragma: allowlist secret
        ("MCP_PREVIEW_ENABLED", "true"),  # pragma: allowlist secret
        commands,
    ]
    # Values kept from a release that did not have the setting.
    assert preview_env(f"{setting}=null")[0] == off[0]


@pytest.mark.parametrize("values", [None, SIMPLE])
def test_agent_calls_the_configured_config_service(chart, values):
    docs = _docs(_render(chart, "externalSecrets.enabled=false", values=values))
    [agent] = [
        doc
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "opensre-agent"
    ]
    env = agent["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "CONFIG_SERVICE_URL", "value": "http://config:8080"} in env


def test_simple_mode_reaches_the_gateway_and_can_be_limited_to_one_team(chart):
    docs = _docs(
        _render(
            chart,
            "externalSecrets.enabled=false",
            "services.k8sGateway.enabled=true",  # pragma: allowlist secret
            "services.agent.simpleModeAuth.singleTeam=true",  # pragma: allowlist secret
            values=SIMPLE,
        )
    )
    [agent] = [
        doc
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "opensre-agent"
    ]
    container = agent["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["K8S_GATEWAY_URL"].startswith("http://opensre-k8s-gateway.")
    assert env["SIMPLE_MODE_SINGLE_TEAM"] == "true"  # pragma: allowlist secret
    assert env["AGENT_SESSION_IDLE_SECONDS"] == "60"
    # An exec probe would run as the agent's user with the server's secrets.
    probes = [v for k, v in container.items() if k.endswith("Probe")]
    assert probes and all("httpGet" in probe for probe in probes)
