"""Tests: in-cluster Kubex mock receives recommendations and gateway uploads."""

import json
import time

import pytest
from kubernetes import client
from kubernetes.client.rest import ApiException

from example_utils import EXAMPLES_ROOT
from helpers import (
    GROUP,
    VERSION,
    automation_strategy_manifest,
    create_multi_container_deployment,
    cluster_static_policy_manifest,
    delete_deployment,
    get_crd,
    get_deployment_pod,
    get_mock_kubex_state,
    get_pod_resources,
    proactive_policy_manifest,
    reset_mock_kubex_state,
    set_mock_kubex_container_id_remap,
    static_policy_manifest,
    wait_for,
)


@pytest.mark.usefixtures("kind_cluster")
class TestKubexMock:
    STRATEGY_NAME = "e2e-kubex-mock-strategy"
    POLICY_NAME = "e2e-kubex-mock-policy"
    DEPLOYMENT = "rightsizing-demo"
    GPU_DEPLOYMENT = "gpu-kubex-demo"
    MULTI_CONTAINER_DEPLOYMENT = "multi-container-demo"

    @staticmethod
    def _wait_for_rollout(apps, namespace, deployment):
        def rolled_out():
            current = apps.read_namespaced_deployment(deployment, namespace)
            desired = current.spec.replicas or 0
            status = current.status
            return (
                status is not None
                and status.observed_generation is not None
                and current.metadata.generation is not None
                and status.observed_generation >= current.metadata.generation
                and status.updated_replicas == desired
                and status.available_replicas == desired
                and status.unavailable_replicas in (None, 0)
            )

        wait_for(rolled_out, timeout=180, message=f"controller deployment {deployment} rollout")

    @pytest.fixture(autouse=True)
    def setup_teardown(self, request, k8s_clients, kube_context, controller_namespace):
        if not request.config.getoption("--deploy-kubex-stub"):
            pytest.skip("kubex mock assertions require --deploy-kubex-stub")

        reset_mock_kubex_state(kube_context, controller_namespace)
        delete_deployment(k8s_clients.apps, "default", self.DEPLOYMENT)
        delete_deployment(k8s_clients.apps, "default", self.GPU_DEPLOYMENT)
        delete_deployment(k8s_clients.apps, "default", self.MULTI_CONTAINER_DEPLOYMENT)
        for plural, name in [
            ("proactivepolicies", self.POLICY_NAME),
            ("automationstrategies", self.STRATEGY_NAME),
        ]:
            try:
                k8s_clients.custom.delete_namespaced_custom_object(
                    GROUP, VERSION, "default", plural, name
                )
            except ApiException:
                pass

        gc = get_crd(k8s_clients.custom, "globalconfigurations", "global-config")
        original_spec = dict(gc.get("spec", {}))
        gc["spec"]["heartbeatInterval"] = "1m"
        gc["spec"]["mutationLogInterval"] = "1m"
        gc["spec"]["snapshotInterval"] = "1m"
        k8s_clients.custom.replace_cluster_custom_object(
            GROUP, VERSION, "globalconfigurations", "global-config", gc
        )

        def gc_intervals_updated():
            current = get_crd(k8s_clients.custom, "globalconfigurations", "global-config")
            spec = current.get("spec", {})
            return (
                spec.get("heartbeatInterval") == "1m"
                and spec.get("mutationLogInterval") == "1m"
                and spec.get("snapshotInterval") == "1m"
            )

        wait_for(
            gc_intervals_updated,
            timeout=30,
            message="global configuration interval overrides",
        )

        yield

        delete_deployment(k8s_clients.apps, "default", self.DEPLOYMENT)
        delete_deployment(k8s_clients.apps, "default", self.GPU_DEPLOYMENT)
        delete_deployment(k8s_clients.apps, "default", self.MULTI_CONTAINER_DEPLOYMENT)
        for plural, name in [
            ("proactivepolicies", self.POLICY_NAME),
            ("automationstrategies", self.STRATEGY_NAME),
        ]:
            try:
                k8s_clients.custom.delete_namespaced_custom_object(
                    GROUP, VERSION, "default", plural, name
                )
            except ApiException:
                pass
        gc = get_crd(k8s_clients.custom, "globalconfigurations", "global-config")
        gc["spec"] = original_spec
        k8s_clients.custom.replace_cluster_custom_object(
            GROUP, VERSION, "globalconfigurations", "global-config", gc
        )

    def test_recommendations_are_fetched_from_mock(
        self, k8s_clients, kube_context, controller_namespace
    ):
        def recommendation_fetch_observed():
            state = get_mock_kubex_state(kube_context, controller_namespace)
            return len(state["recommendations"]) > 0

        wait_for(
            recommendation_fetch_observed,
            timeout=60,
            message="recommendation fetch from Kubex mock",
        )

        gc = get_crd(k8s_clients.custom, "globalconfigurations", "global-config")
        reload_status = gc.get("status", {}).get("recommendationReload", {})
        assert reload_status.get("lastCount", 0) > 0

    @pytest.mark.timeout(300)
    def test_secondary_cluster_mode_fetches_primary_and_passive_clusters(
        self, request, k8s_clients, kube_context, controller_namespace, kind_cluster_name
    ):
        if not request.config.getoption("--secondary-cluster-enabled"):
            pytest.skip("secondary cluster assertions require --secondary-cluster-enabled")
        if not request.config.getoption("--primary-cluster-name"):
            pytest.skip("secondary cluster assertions require --primary-cluster-name")

        recommendations = json.loads((EXAMPLES_ROOT / "recommendations.json").read_text(encoding="utf-8"))
        demo_recommendation = next(
            item
            for item in recommendations["results"]
            if item.get("PodOwnerName") == self.DEPLOYMENT and item.get("Container") == "demo"
        )
        expected_container_id = f"{kind_cluster_name}-{demo_recommendation['ContainerId']}"
        try:
            set_mock_kubex_container_id_remap(kube_context, controller_namespace, True)

            def current_pod():
                return get_deployment_pod(k8s_clients.core, "default", self.DEPLOYMENT)

            def current_resources():
                return get_pod_resources(k8s_clients.core, "default", current_pod().metadata.name)

            def recommendation_applied():
                pod = current_pod()
                resources = current_resources()
                state = get_mock_kubex_state(kube_context, controller_namespace)
                recommendation_clusters = {entry.get("clusterName") for entry in state["recommendations"]}
                state_payloads = [upload.get("payload") or [] for upload in state.get("states", [])]
                remapped_container_ids = {
                    item.get("containerId")
                    for payload in state_payloads
                    for item in payload
                    if isinstance(item, dict)
                }
                return (
                    pod.metadata.deletion_timestamp is None
                    and resources["demo"]["requests"].get("cpu") == "250m"
                    and resources["demo"]["requests"].get("memory") == "256Mi"
                    and resources["demo"]["limits"].get("cpu") == "400m"
                    and resources["demo"]["limits"].get("memory") == "512Mi"
                    and request.config.getoption("--primary-cluster-name") in recommendation_clusters
                    and kind_cluster_name in recommendation_clusters
                    and expected_container_id in remapped_container_ids
                )

            k8s_clients.custom.create_namespaced_custom_object(
                GROUP,
                VERSION,
                "default",
                "automationstrategies",
                automation_strategy_manifest(self.STRATEGY_NAME, "default"),
            )
            k8s_clients.custom.create_namespaced_custom_object(
                GROUP,
                VERSION,
                "default",
                "proactivepolicies",
                proactive_policy_manifest(self.POLICY_NAME, "default", self.STRATEGY_NAME, 365),
            )
            create_multi_container_deployment(
                k8s_clients.apps,
                "default",
                self.DEPLOYMENT,
                containers=[
                    {
                        "name": "demo",
                        "requests": {"cpu": "100m", "memory": "128Mi"},
                        "limits": {"cpu": "200m", "memory": "256Mi"},
                    }
                ],
            )

            wait_for(
                recommendation_applied,
                timeout=300,
                message="secondary/DR recommendation application for rightsizing-demo",
            )
        finally:
            set_mock_kubex_container_id_remap(kube_context, controller_namespace, False)

    @pytest.mark.timeout(300)
    def test_mock_receives_heartbeat_policy_and_mutations(
        self, k8s_clients, kube_context, controller_namespace
    ):
        captured = {"state": None}

        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            "default",
            "automationstrategies",
            automation_strategy_manifest(self.STRATEGY_NAME, "default"),
        )
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            "default",
            "proactivepolicies",
            proactive_policy_manifest(self.POLICY_NAME, "default", self.STRATEGY_NAME, 365),
        )
        create_multi_container_deployment(
            k8s_clients.apps,
            "default",
            self.DEPLOYMENT,
            containers=[
                {
                    "name": "demo",
                    "requests": {"cpu": "100m", "memory": "128Mi"},
                    "limits": {"cpu": "200m", "memory": "256Mi"},
                }
            ],
        )

        def uploads_observed():
            state = get_mock_kubex_state(kube_context, controller_namespace)
            captured["state"] = state
            return (
                len(state["heartbeats"]) > 0
                and len(state["policies"]) > 0
                and len(state["mutations"]) > 0
            )

        wait_for(
            uploads_observed,
            timeout=180,
            message="heartbeat, policy snapshot, and mutation uploads to Kubex mock",
        )

        state = captured["state"]
        assert state is not None
        heartbeat_payload = state["heartbeats"][-1]["payload"]
        assert heartbeat_payload.get("imageTag")
        assert "recommendationReload" in heartbeat_payload

        policy_payload = state["policies"][-1]["payload"]
        assert "policies" in policy_payload
        assert "globalConfiguration" in policy_payload["policies"]

        mutations_payload = state["mutations"][-1]["payload"]
        assert isinstance(mutations_payload, list)
        assert len(mutations_payload) > 0

    @pytest.mark.timeout(300)
    def test_scope_upload_removes_workload_after_namespace_selector_shrinks(
        self, request, k8s_clients, kube_context, controller_namespace
    ):
        old_namespace = "scope-old"
        new_namespace = "scope-new"
        strategy_name = f"{self.STRATEGY_NAME}-scope"
        policy_name = f"{self.POLICY_NAME}-scope"

        def cleanup_scope_resources():
            try:
                k8s_clients.custom.delete_cluster_custom_object(
                    GROUP, VERSION, "clusterstaticpolicies", policy_name
                )
            except ApiException as exc:
                if exc.status != 404:
                    raise
            for _ in range(60):
                try:
                    k8s_clients.custom.get_cluster_custom_object(
                        GROUP, VERSION, "clusterstaticpolicies", policy_name
                    )
                except ApiException as exc:
                    if exc.status == 404:
                        break
                    raise
                time.sleep(1)
            else:
                raise AssertionError(f"ClusterStaticPolicy {policy_name} did not finish deletion")
            try:
                k8s_clients.custom.delete_cluster_custom_object(
                    GROUP, VERSION, "clusterautomationstrategies", strategy_name
                )
            except ApiException as exc:
                if exc.status != 404:
                    raise
            for namespace in (old_namespace, new_namespace):
                try:
                    k8s_clients.core.delete_namespace(namespace)
                except ApiException as exc:
                    if exc.status != 404:
                        raise
                for _ in range(60):
                    try:
                        k8s_clients.core.read_namespace(namespace)
                    except ApiException as exc:
                        if exc.status == 404:
                            break
                        raise
                    time.sleep(1)
                else:
                    raise AssertionError(f"namespace {namespace} did not finish deletion")

        cleanup_scope_resources()
        request.addfinalizer(cleanup_scope_resources)
        for namespace in (old_namespace, new_namespace):
            try:
                k8s_clients.core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=namespace)))
            except ApiException as exc:
                if exc.status != 409:
                    raise

        strategy = automation_strategy_manifest(strategy_name)
        k8s_clients.custom.create_cluster_custom_object(GROUP, VERSION, "clusterautomationstrategies", strategy)
        policy = cluster_static_policy_manifest(
            policy_name,
            strategy_name,
            namespace_values=[old_namespace],
            label_selector_app="scope-demo",
        )
        k8s_clients.custom.create_cluster_custom_object(GROUP, VERSION, "clusterstaticpolicies", policy)
        create_multi_container_deployment(
            k8s_clients.apps,
            old_namespace,
            "scope-demo",
            containers=[
                {
                    "name": "demo",
                    "requests": {"cpu": "100m", "memory": "128Mi"},
                    "limits": {"cpu": "200m", "memory": "256Mi"},
                }
            ],
        )

        def old_workload_uploaded():
            state = get_mock_kubex_state(kube_context, controller_namespace)
            return any(
                entry.get("policyName") == policy_name
                and any(container.get("namespace") == old_namespace for container in entry.get("containers", []))
                for upload in state["scopes"]
                for entry in upload.get("payload", {}).get("policyScope", [])
            )

        wait_for(old_workload_uploaded, timeout=180, message="initial scoped workload upload")
        scopes_before_update = len(get_mock_kubex_state(kube_context, controller_namespace)["scopes"])

        current = k8s_clients.custom.get_cluster_custom_object(
            GROUP, VERSION, "clusterstaticpolicies", policy_name
        )
        current["spec"]["scope"]["namespaceSelector"]["values"] = [new_namespace]
        k8s_clients.custom.replace_cluster_custom_object(
            GROUP, VERSION, "clusterstaticpolicies", policy_name, current
        )
        create_multi_container_deployment(
            k8s_clients.apps,
            new_namespace,
            "scope-demo",
            containers=[
                {
                    "name": "demo",
                    "requests": {"cpu": "100m", "memory": "128Mi"},
                    "limits": {"cpu": "200m", "memory": "256Mi"},
                }
            ],
        )

        def old_workload_removed():
            state = get_mock_kubex_state(kube_context, controller_namespace)
            later_uploads = state["scopes"][scopes_before_update:]
            return any(
                not any(
                    entry.get("policyName") == policy_name
                    and any(container.get("namespace") == old_namespace for container in entry.get("containers", []))
                    for entry in upload.get("payload", {}).get("policyScope", [])
                )
                and any(
                    entry.get("policyName") == policy_name
                    and any(container.get("namespace") == new_namespace for container in entry.get("containers", []))
                    for entry in upload.get("payload", {}).get("policyScope", [])
                )
                for upload in later_uploads
            )

        wait_for(old_workload_removed, timeout=180, message="stale scoped workload removal")

    @pytest.mark.timeout(300)
    def test_mock_receives_fractional_gpu_mutation(
        self, k8s_clients, kube_context, controller_namespace
    ):
        strategy = automation_strategy_manifest(self.STRATEGY_NAME, "default")
        strategy["spec"]["enablement"]["overrideScheduler"] = "kai"
        # GPU requests and limits default to setFromUnspecified: false (unlike CPU/memory,
        # which default to true) and are opted in independently, so both must be enabled
        # for the controller to set a fractional GPU request/limit pair on a pod that
        # doesn't request GPU at all yet.
        strategy["spec"]["enablement"]["gpu"] = {
            "requests": {"setFromUnspecified": True},
            "limits": {"setFromUnspecified": True},
        }

        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            "default",
            "automationstrategies",
            strategy,
        )
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            "default",
            "proactivepolicies",
            proactive_policy_manifest(self.POLICY_NAME, "default", self.STRATEGY_NAME, 365),
        )
        create_multi_container_deployment(
            k8s_clients.apps,
            "default",
            self.GPU_DEPLOYMENT,
            containers=[
                {
                    "name": "app",
                    "requests": {"cpu": "100m", "memory": "128Mi"},
                    "limits": {"cpu": "200m", "memory": "256Mi"},
                }
            ],
        )

        def pod_fraction_applied():
            # KAI expresses the fractional pair as annotations, not as an nvidia.com/gpu quantity:
            # gpu-fraction is the request and gpu-fraction.limit the limit.
            pod = get_deployment_pod(k8s_clients.core, "default", self.GPU_DEPLOYMENT)
            annotations = pod.metadata.annotations or {}
            return annotations.get("gpu-fraction") == "0.25" and annotations.get("gpu-fraction.limit") == "0.25"

        wait_for(
            pod_fraction_applied,
            timeout=180,
            message="gpu kubex mock pod fractional request and limit mutation",
        )

        captured = {"payload": None}

        def gpu_mutation_uploaded():
            state = get_mock_kubex_state(kube_context, controller_namespace)
            for upload in state["mutations"]:
                payload = upload.get("payload") or []
                for mutation in payload:
                    gpu_request = ((mutation.get("mutations") or {}).get("gpu") or {}).get("request")
                    if (
                        mutation.get("entityId") == "entity-gpu-kubex-demo"
                        and mutation.get("containerId") == "container-gpu-kubex-demo"
                        and gpu_request is not None
                        and "original" not in gpu_request
                        and gpu_request.get("new") == 0.25
                    ):
                        captured["payload"] = mutation
                        return True
            return False

        wait_for(
            gpu_mutation_uploaded,
            timeout=180,
            message="fractional gpu mutation upload to Kubex mock",
        )

        mutation = captured["payload"]
        assert mutation is not None
        assert mutation["policyName"] == f"ProactivePolicy/{self.POLICY_NAME}"
        # The limit half of the pair: a regression that applies only the request leaves it out.
        gpu_limit = mutation["mutations"]["gpu"].get("limit")
        assert gpu_limit is not None and "original" not in gpu_limit and gpu_limit.get("new") == 0.25

    @pytest.mark.timeout(300)
    def test_mock_receives_automation_state(self, k8s_clients, kube_context, controller_namespace):
        captured = {"state": None}

        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            "default",
            "automationstrategies",
            automation_strategy_manifest(self.STRATEGY_NAME, "default"),
        )
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            "default",
            "proactivepolicies",
            proactive_policy_manifest(self.POLICY_NAME, "default", self.STRATEGY_NAME, 365),
        )
        create_multi_container_deployment(
            k8s_clients.apps,
            "default",
            self.MULTI_CONTAINER_DEPLOYMENT,
            containers=[
                {
                    "name": "api",
                    "requests": {"cpu": "200m", "memory": "256Mi"},
                    "limits": {"cpu": "400m", "memory": "512Mi"},
                },
                {
                    "name": "worker",
                    "requests": {"cpu": "150m", "memory": "128Mi"},
                    "limits": {"cpu": "300m", "memory": "256Mi"},
                },
            ],
        )

        def automation_state_uploaded():
            state = get_mock_kubex_state(kube_context, controller_namespace)
            captured["state"] = state
            return len(state.get("states", [])) > 0

        wait_for(
            automation_state_uploaded,
            timeout=180,
            message="automation state uploads to Kubex mock",
        )

        state = captured["state"]
        assert state is not None
        states_payload = state["states"][-1]["payload"]
        assert isinstance(states_payload, list)
        api_state = next(
            item for item in states_payload if item.get("containerId") == "container-902"
        )
        assert any(
            reason.get("reasonCode") == "kubex-automation-disabled"
            for reason in api_state["reasons"]
        )
