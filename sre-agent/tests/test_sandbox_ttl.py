"""Follow-ups must extend a direct sandbox when the Role has no sandboxclaims access."""

from unittest.mock import MagicMock

import sandbox_manager
from kubernetes.client.rest import ApiException


def test_direct_sandbox_ttl_is_extended_without_warm_pool_rbac():
    manager = sandbox_manager.SandboxManager.__new__(sandbox_manager.SandboxManager)
    manager.namespace = "sandboxes"
    manager.custom_api = MagicMock()

    def patch(**kwargs):
        if kwargs["plural"] == "sandboxclaims":
            raise ApiException(status=403)

    manager.custom_api.patch_namespaced_custom_object.side_effect = patch

    assert manager.reset_sandbox_ttl("t1") is True  # pragma: allowlist secret


def test_warm_pool_claim_ttl_is_extended_when_there_is_no_direct_sandbox():
    manager = sandbox_manager.SandboxManager.__new__(sandbox_manager.SandboxManager)
    manager.namespace = "sandboxes"
    manager.custom_api = MagicMock()
    patch = manager.custom_api.patch_namespaced_custom_object
    patch.side_effect = [ApiException(status=404), None]

    assert manager.reset_sandbox_ttl("t1")
    assert patch.call_args.kwargs["name"] == "claim-t1"


def test_ttl_failure_names_every_attempt(capsys):
    manager = sandbox_manager.SandboxManager.__new__(sandbox_manager.SandboxManager)
    manager.namespace = "sandboxes"
    manager.custom_api = MagicMock()
    patch = manager.custom_api.patch_namespaced_custom_object
    patch.side_effect = [ApiException(status=404), ApiException(status=403)]

    assert not manager.reset_sandbox_ttl("t1")
    out = capsys.readouterr().out
    assert "investigation-t1: HTTP 404" in out and "claim-t1: HTTP 403" in out
