"""E2E tests for OpenShift DeploymentConfig workload support."""

from __future__ import annotations

import time
import uuid

import pytest
from kubernetes.client.rest import ApiException

from example_utils import api_group_available
from helpers import (
    GROUP,
    VERSION,
    automation_strategy_manifest,
    find_recommendation_annotation_key,
    static_policy_manifest,
    wait_for,
)


DEPLOYMENT_CONFIG_GROUP = "apps.openshift.io"
DEPLOYMENT_CONFIG_VERSION = "v1"


def _unique_name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _delete_custom_object(k8s_clients, namespace: str, plural: str, name: str) -> None:
    try:
        k8s_clients.custom.delete_namespaced_custom_object(
            GROUP, VERSION, namespace, plural, name
        )
    except ApiException as exc:
        if exc.status != 404:
            raise


def _deployment_config_manifest(name: str, namespace: str) -> dict:
    return {
        "apiVersion": f"{DEPLOYMENT_CONFIG_GROUP}/{DEPLOYMENT_CONFIG_VERSION}",
        "kind": "DeploymentConfig",
        "metadata": {"name": name, "namespace": namespace},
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

    try:
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP, VERSION, test_namespace, "automationstrategies", strategy
        )
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP, VERSION, test_namespace, "staticpolicies", policy
        )
        k8s_clients.custom.create_namespaced_custom_object(
            DEPLOYMENT_CONFIG_GROUP,
            DEPLOYMENT_CONFIG_VERSION,
            test_namespace,
            "deploymentconfigs",
            _deployment_config_manifest(deployment_config_name, test_namespace),
        )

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
        _delete_custom_object(k8s_clients, test_namespace, "staticpolicies", policy_name)
        _delete_custom_object(
            k8s_clients, test_namespace, "automationstrategies", strategy_name
        )
        try:
            k8s_clients.custom.delete_namespaced_custom_object(
                DEPLOYMENT_CONFIG_GROUP,
                DEPLOYMENT_CONFIG_VERSION,
                test_namespace,
                "deploymentconfigs",
                deployment_config_name,
                propagation_policy="Foreground",
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
        time.sleep(1)
