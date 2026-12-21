"""E2E tests for OpenShift DeploymentConfig workload support."""

from __future__ import annotations

import json
import sys
import uuid
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes.client.rest import ApiException

from example_utils import api_group_available
from helpers import (
    GROUP,
    VERSION,
    automation_strategy_manifest,
    find_recommendation_annotation_key,
    proactive_policy_manifest,
    static_policy_manifest,
    wait_for,
)

DEPLOYMENT_CONFIG_GROUP = "apps.openshift.io"
DEPLOYMENT_CONFIG_VERSION = "v1"
RECOMMENDATIONS_KEY = "recommendations.json"


def _unique_name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _deployment_config_recommendation(name: str, namespace: str) -> dict:
    fixture_path = Path(__file__).resolve().parents[3] / "examples" / RECOMMENDATIONS_KEY
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    template = next(
        item
        for item in fixture["results"]
        if item.get("PodOwnerKind") == "DeploymentConfig" and item.get("Container") == "app"
    )
    recommendation = deepcopy(template)
    recommendation["Namespace"] = namespace
    recommendation["PodOwnerName"] = name
    recommendation["EntityId"] = f"entity-{name}"
    recommendation["ContainerId"] = f"container-{name}"
    return recommendation


def _edit_recommendations(
    k8s_clients, namespace: str, configmap_name: str, entry: dict, add: bool
) -> None:
    """Change only this run's recommendation, retrying concurrent ConfigMap updates."""
    for _ in range(10):
        configmap = k8s_clients.core.read_namespaced_config_map(configmap_name, namespace)
        fixture = json.loads(configmap.data[RECOMMENDATIONS_KEY])
        records = fixture["results"]
        records[:] = [
            record for record in records if record.get("ContainerId") != entry["ContainerId"]
        ]
        if add:
            records.append(entry)
        configmap.data[RECOMMENDATIONS_KEY] = json.dumps(fixture)
        try:
            k8s_clients.core.replace_namespaced_config_map(configmap_name, namespace, configmap)
            return
        except ApiException as exc:
            if exc.status != 409:
                raise
    raise AssertionError(f"could not update recommendation fixture {namespace}/{configmap_name}")


def _delete_custom_object(k8s_clients, namespace: str, plural: str, name: str, uid: str) -> None:
    try:
        k8s_clients.custom.delete_namespaced_custom_object(
            GROUP, VERSION, namespace, plural, name, body={"preconditions": {"uid": uid}}
        )
    except ApiException as exc:
        if exc.status not in (404, 409):
            raise


def _delete_deployment_config(k8s_clients, namespace: str, name: str, uid: str) -> None:
    try:
        k8s_clients.custom.delete_namespaced_custom_object(
            DEPLOYMENT_CONFIG_GROUP,
            DEPLOYMENT_CONFIG_VERSION,
            namespace,
            "deploymentconfigs",
            name,
            body={"preconditions": {"uid": uid}},
            propagation_policy="Foreground",
        )
    except ApiException as exc:
        if exc.status == 409:
            return  # A different object now has this name.
        if exc.status != 404:
            raise

    def deleted() -> bool:
        try:
            k8s_clients.custom.get_namespaced_custom_object(
                DEPLOYMENT_CONFIG_GROUP,
                DEPLOYMENT_CONFIG_VERSION,
                namespace,
                "deploymentconfigs",
                name,
            )
        except ApiException as exc:
            if exc.status == 404:
                return True
            raise
        return False

    wait_for(deleted, timeout=120, message=f"DeploymentConfig {namespace}/{name} deleted")


def _deployment_config_manifest(name: str, namespace: str) -> dict:
    return {
        "apiVersion": f"{DEPLOYMENT_CONFIG_GROUP}/{DEPLOYMENT_CONFIG_VERSION}",
        "kind": "DeploymentConfig",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"app": name},
        },
        "spec": {
            "replicas": 1,
            "selector": {"app": name},
            "strategy": {"type": "Rolling"},
            "triggers": [{"type": "ConfigChange"}],
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {
                    "containers": [
                        {
                            "name": "app",
                            "image": "registry.k8s.io/pause:3.10",
                            "resources": {
                                "requests": {"cpu": "100m", "memory": "128Mi"},
                                "limits": {"cpu": "200m", "memory": "256Mi"},
                            },
                        }
                    ]
                },
            },
        },
    }


@pytest.mark.timeout(600)
def test_static_policy_applies_to_openshift_deploymentconfig(
    k8s_clients, kube_context, test_namespace
):
    """DeploymentConfig must be opt-in supported and its application Pod must be evaluated."""
    if not api_group_available(kube_context, DEPLOYMENT_CONFIG_GROUP):
        pytest.skip("OpenShift DeploymentConfig API is not installed in the cluster")

    deployment_config_name = _unique_name("e2e-dc")
    strategy_name = _unique_name("e2e-dc-strategy")
    policy_name = _unique_name("e2e-dc-policy")

    strategy = automation_strategy_manifest(strategy_name, test_namespace)
    policy = static_policy_manifest(
        policy_name,
        test_namespace,
        strategy_name,
        label_selector_app=deployment_config_name,
        cpu_request="200m",
        mem_request="256Mi",
        cpu_limit="400m",
        mem_limit="512Mi",
    )
    policy["spec"]["scope"]["workloadTypes"] = ["DeploymentConfig"]
    deployment_config_uid = None
    strategy_uid = None
    policy_uid = None

    try:
        created_strategy = k8s_clients.custom.create_namespaced_custom_object(
            GROUP, VERSION, test_namespace, "automationstrategies", strategy
        )
        strategy_uid = created_strategy["metadata"]["uid"]
        created_policy = k8s_clients.custom.create_namespaced_custom_object(
            GROUP, VERSION, test_namespace, "staticpolicies", policy
        )
        policy_uid = created_policy["metadata"]["uid"]
        deployment_config = k8s_clients.custom.create_namespaced_custom_object(
            DEPLOYMENT_CONFIG_GROUP,
            DEPLOYMENT_CONFIG_VERSION,
            test_namespace,
            "deploymentconfigs",
            _deployment_config_manifest(deployment_config_name, test_namespace),
        )
        deployment_config_uid = deployment_config["metadata"]["uid"]

        def policy_applied_to_workload_and_pod() -> bool:
            deployment_config = k8s_clients.custom.get_namespaced_custom_object(
                DEPLOYMENT_CONFIG_GROUP,
                DEPLOYMENT_CONFIG_VERSION,
                test_namespace,
                "deploymentconfigs",
                deployment_config_name,
            )
            workload_annotations = deployment_config.get("metadata", {}).get("annotations", {})
            workload_key = find_recommendation_annotation_key(
                workload_annotations,
                "static.rightsizing.kubex.ai/desired-resource-requests",
                policy_name=policy_name,
            )
            if workload_key is None:
                return False

            pods = k8s_clients.core.list_namespaced_pod(
                test_namespace,
                label_selector=f"app={deployment_config_name}",
            ).items
            app_pods = [pod for pod in pods if pod.status.phase == "Running"]
            if not app_pods:
                return False

            pod_annotations = app_pods[0].metadata.annotations or {}
            pod_key = find_recommendation_annotation_key(
                pod_annotations,
                "static.rightsizing.kubex.ai/desired-resource-requests",
                policy_name=policy_name,
            )
            return pod_key is not None

        wait_for(
            policy_applied_to_workload_and_pod,
            timeout=300,
            message=(
                f"StaticPolicy {policy_name} applied to DeploymentConfig "
                f"{test_namespace}/{deployment_config_name} and its Pod"
            ),
        )
    finally:
        if policy_uid:
            _delete_custom_object(
                k8s_clients, test_namespace, "staticpolicies", policy_name, policy_uid
            )
        if strategy_uid:
            _delete_custom_object(
                k8s_clients, test_namespace, "automationstrategies", strategy_name, strategy_uid
            )
        if deployment_config_uid:
            _delete_deployment_config(
                k8s_clients, test_namespace, deployment_config_name, deployment_config_uid
            )


@pytest.mark.timeout(600)
def test_proactive_policy_applies_collector_recommendation_to_deploymentconfig(
    k8s_clients, kube_context, test_namespace, request
):
    """A collector recommendation must resolve the RC owner as DeploymentConfig."""
    if not api_group_available(kube_context, DEPLOYMENT_CONFIG_GROUP):
        pytest.skip("OpenShift DeploymentConfig API is not installed in the cluster")

    if request.config.getoption("--deploy-kubex-stub"):
        fixture_configmap = "kubex-stub-fixtures"
    elif request.config.getoption("--recommendations-file"):
        fixture_configmap = "recommendations"
    else:
        pytest.skip("this test requires a mutable recommendation fixture ConfigMap")

    namespace = test_namespace
    fixture_namespace = request.config.getoption("--namespace")
    deployment_config_name = _unique_name("e2e-deploymentconfig")
    recommendation = _deployment_config_recommendation(deployment_config_name, namespace)
    strategy_name = _unique_name("e2e-dc-proactive-strategy")
    policy_name = _unique_name("e2e-dc-proactive-policy")

    strategy = automation_strategy_manifest(strategy_name, namespace)
    policy = proactive_policy_manifest(policy_name, namespace, strategy_name, 365)
    policy["spec"]["scope"] = {
        "workloadTypes": ["DeploymentConfig"],
        "labelSelector": {"matchLabels": {"app": deployment_config_name}},
    }
    deployment_config_uid = None
    strategy_uid = None
    policy_uid = None
    recommendation_added = False

    try:
        _edit_recommendations(
            k8s_clients, fixture_namespace, fixture_configmap, recommendation, add=True
        )
        recommendation_added = True
        created_strategy = k8s_clients.custom.create_namespaced_custom_object(
            GROUP, VERSION, namespace, "automationstrategies", strategy
        )
        strategy_uid = created_strategy["metadata"]["uid"]
        created_policy = k8s_clients.custom.create_namespaced_custom_object(
            GROUP, VERSION, namespace, "proactivepolicies", policy
        )
        policy_uid = created_policy["metadata"]["uid"]
        deployment_config = k8s_clients.custom.create_namespaced_custom_object(
            DEPLOYMENT_CONFIG_GROUP,
            DEPLOYMENT_CONFIG_VERSION,
            namespace,
            "deploymentconfigs",
            _deployment_config_manifest(deployment_config_name, namespace),
        )
        deployment_config_uid = deployment_config["metadata"]["uid"]

        def recommendation_applied() -> bool:
            pods = k8s_clients.core.list_namespaced_pod(
                namespace, label_selector=f"app={deployment_config_name}"
            ).items
            running = [pod for pod in pods if pod.status.phase == "Running"]
            if not running:
                return False
            container = next(
                (item for item in running[0].spec.containers if item.name == "app"), None
            )
            if container is None:
                return False
            requests = container.resources.requests or {}
            limits = container.resources.limits or {}
            return (
                str(requests.get("cpu")) == "250m"
                and str(requests.get("memory")) == "256Mi"
                and str(limits.get("cpu")) == "400m"
                and str(limits.get("memory")) == "512Mi"
            )

        wait_for(
            recommendation_applied,
            timeout=300,
            message="collector recommendation applied to DeploymentConfig Pod",
        )
    finally:
        try:
            if policy_uid:
                _delete_custom_object(
                    k8s_clients, namespace, "proactivepolicies", policy_name, policy_uid
                )
            if strategy_uid:
                _delete_custom_object(
                    k8s_clients, namespace, "automationstrategies", strategy_name, strategy_uid
                )
            if deployment_config_uid:
                _delete_deployment_config(
                    k8s_clients, namespace, deployment_config_name, deployment_config_uid
                )
        finally:
            if recommendation_added:
                _edit_recommendations(
                    k8s_clients, fixture_namespace, fixture_configmap, recommendation, add=False
                )


def test_proactive_policy_create_conflict_preserves_existing_deploymentconfig(monkeypatch):
    """A 409 during setup must never delete another run's DeploymentConfig."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "api_group_available", lambda *_args: True)
    monkeypatch.setattr(module, "_edit_recommendations", lambda *_args, **_kwargs: None)
    custom = Mock()
    custom.create_namespaced_custom_object.side_effect = [
        {"metadata": {"uid": "strategy-uid"}},
        {"metadata": {"uid": "policy-uid"}},
        ApiException(status=409, reason="AlreadyExists"),
    ]

    with pytest.raises(ApiException) as exc_info:
        test_proactive_policy_applies_collector_recommendation_to_deploymentconfig(
            SimpleNamespace(custom=custom),
            "unused-context",
            "test-namespace",
            SimpleNamespace(
                config=SimpleNamespace(
                    getoption=lambda option: {
                        "--deploy-kubex-stub": True,
                        "--namespace": "kubex",
                    }.get(option)
                )
            ),
        )

    assert exc_info.value.status == 409
    assert custom.delete_namespaced_custom_object.call_count == 2
    assert all(
        call.args[0] == GROUP for call in custom.delete_namespaced_custom_object.call_args_list
    )


def test_recommendation_fixture_edit_preserves_other_records_after_conflict():
    entry = _deployment_config_recommendation("e2e-dc-unique", "test-namespace")
    assert entry["Namespace"] == "test-namespace"
    assert entry["PodOwnerName"] == "e2e-dc-unique"

    existing = {"ContainerId": "another-run", "PodOwnerName": "another-workload"}
    state = {"results": [existing]}
    core = Mock()
    core.read_namespaced_config_map.side_effect = lambda *_args: SimpleNamespace(
        data={RECOMMENDATIONS_KEY: json.dumps(state)}
    )
    attempts = 0

    def replace(_name, _namespace, configmap):
        nonlocal attempts, state
        attempts += 1
        if attempts == 1:
            raise ApiException(status=409, reason="Conflict")
        state = json.loads(configmap.data[RECOMMENDATIONS_KEY])

    core.replace_namespaced_config_map.side_effect = replace
    clients = SimpleNamespace(core=core)

    _edit_recommendations(clients, "kubex", "recommendations", entry, add=True)
    assert attempts == 2
    assert state["results"] == [existing, entry]

    _edit_recommendations(clients, "kubex", "recommendations", entry, add=False)
    assert state["results"] == [existing]
