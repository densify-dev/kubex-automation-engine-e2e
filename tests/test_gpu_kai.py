"""GPU scheduling and reactive policy e2e smoke tests."""

import json
from datetime import datetime, timezone
from contextlib import contextmanager

import pytest
from kubernetes import client
from kubernetes.client.rest import ApiException

from bootstrap import ignore_not_found
from example_utils import EXAMPLES_ROOT, apply_manifest, delete_manifest_in_reverse
from helpers import (
    CONTAINER_FAILURE_REASONS,
    container_failure_reason,
    deployment_container_failure_reason,
    deployment_pods,
    find_recommendation_annotation_key,
    get_crd,
    GROUP,
    ROLLBACK_STATE_ANNOTATION,
    VERSION,
    automation_strategy_manifest,
    create_deployment,
    delete_custom_object,
    delete_deployment,
    get_deployment_pod,
    get_deployment,
    get_pod_resources,
    kubectl,
    namespace_gone,
    rollback_policy_manifest,
    static_policy_manifest,
    prometheus_query,
    wait_for_crd_condition,
    wait_for_pod_ready,
    wait_for,
)


GPU_MANIFEST = EXAMPLES_ROOT / "gpus" / "simple-static-gpu-kai.yaml"
GPU_MIGRATION_MANIFEST = EXAMPLES_ROOT / "gpus" / "simple-static-gpu-vanilla-2kai.yaml"
GPU_CONSOLIDATION_MANIFEST = EXAMPLES_ROOT / "gpus" / "gpu-consolidation-policy.yaml"
GPU_REACTIVE_MANIFEST = EXAMPLES_ROOT / "gpus" / "gpu-reactive-policy.yaml"
KUBEAI_MODEL_MANIFEST = EXAMPLES_ROOT / "staticpolicy" / "model.yaml"

pytestmark = pytest.mark.gpu_suite


def _wait_for_global_configuration_ready(k8s_clients):
    def is_ready():
        gc = get_crd(k8s_clients.custom, "globalconfigurations", "global-config")
        conditions = gc.get("status", {}).get("conditions", [])
        if any(c.get("type") == "PodAdmissionWebhookHealthy" and c.get("status") == "True" for c in conditions):
            return True
        return gc.get("status", {}).get("webhookHealth", {}).get("lastProbeResult") == "Success"

    wait_for(is_ready, timeout=120, message="GlobalConfiguration webhook health to be confirmed")


def _wait_for_gpu_recommendations(k8s_clients, namespace: str, deployment_name: str):
    def has_gpu_recommendations():
        pod = get_deployment_pod(k8s_clients.core, namespace, deployment_name)
        annotations = pod.metadata.annotations or {}
        return (
            find_recommendation_annotation_key(
                annotations, "static.rightsizing.kubex.ai/desired-resource-requests"
            )
            is not None
            and find_recommendation_annotation_key(
                annotations, "static.rightsizing.kubex.ai/desired-resource-limits"
            )
            is not None
        )

    wait_for(
        has_gpu_recommendations,
        timeout=300,
        message=f"GPU recommendations for {namespace}/{deployment_name}",
    )


def _wait_for_newest_pod(k8s_clients, namespace: str, timeout: int, pod_selector, message: str):
    selected_pod = None

    def pod_sort_key(pod):
        return pod.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc)

    def has_pod():
        nonlocal selected_pod
        candidates = [pod for pod in k8s_clients.core.list_namespaced_pod(namespace).items if pod_selector(pod)]
        if candidates:
            selected_pod = max(candidates, key=pod_sort_key)
            return True
        return False

    wait_for(has_pod, timeout=timeout, message=message)
    if selected_pod is None:
        raise RuntimeError(message)
    return selected_pod


def _wait_for_deployment_pod(
    k8s_clients,
    namespace: str,
    deployment_name: str,
    timeout: int = 300,
    exclude_name: str | None = None,
):
    def matches(pod):
        if pod.metadata.labels is None or pod.metadata.labels.get("app") != deployment_name:
            return False
        if exclude_name is not None and pod.metadata.name == exclude_name:
            return False
        return True

    return _wait_for_newest_pod(
        k8s_clients,
        namespace,
        timeout,
        matches,
        f"pod for {namespace}/{deployment_name}",
    )


def _wait_for_model_pod(k8s_clients, namespace: str, model_name: str, timeout: int = 300):
    def matches(pod):
        owners = pod.metadata.owner_references or []
        return any(owner.kind == "Model" and owner.name == model_name for owner in owners)

    return _wait_for_newest_pod(
        k8s_clients,
        namespace,
        timeout,
        matches,
        f"pod for model {namespace}/{model_name}",
    )


def _wait_for_prometheus_ready(k8s_clients):
    wait_for_pod_ready(k8s_clients.core, "monitoring", "app=prometheus", timeout=300)


def _wait_for_prometheus_series(
    kube_context: str,
    k8s_clients,
    namespace: str,
    deployment_name: str,
    metric_name: str,
):
    def has_series():
        pod = get_deployment_pod(k8s_clients.core, namespace, deployment_name)
        query = f'{metric_name}{{namespace="{namespace}",pod="{pod.metadata.name}",container="app"}}'
        result = prometheus_query(kube_context, "monitoring", query)
        return bool(result["data"]["result"])

    wait_for(
        has_series,
        timeout=180,
        message=f"Prometheus series for {metric_name} in {namespace}/{deployment_name}",
    )


def _controller_logs(kube_context: str, controller_namespace: str, since_time: str | None = None) -> str:
    args = [
        "logs",
        "-n",
        controller_namespace,
        "--selector",
        "app.kubernetes.io/name=kubex-automation-engine",
        "--all-containers",
    ]
    if since_time is not None:
        args.append(f"--since-time={since_time}")
    else:
        args.append("--tail=1000")
    return kubectl(*args, context=kube_context)


def _wait_for_controller_log_contains(
    kube_context: str,
    controller_namespace: str,
    needles: tuple[str, ...],
    since_time: str,
    timeout: int = 300,
):
    def logs_match():
        logs = _controller_logs(kube_context, controller_namespace, since_time=since_time)
        return all(needle in logs for needle in needles)

    wait_for(logs_match, timeout=timeout, message=f"controller logs containing {needles}")


# Queue named by the example manifests and the rollback workload; real KAI rejects pods whose queue is missing.
KAI_QUEUE = "my-queue"


@pytest.fixture(scope="module", autouse=True)
def kai_example_queue(k8s_clients):
    with kai_queue(k8s_clients, KAI_QUEUE):
        yield


@pytest.mark.usefixtures("kind_cluster")
class TestGpuKai:
    @pytest.mark.timeout(900)
    def test_kubeai_model_example_mutates_for_vllm_gpu(self, kube_context, k8s_clients):
        if kube_context.startswith("kind-"):
            pytest.skip("KubeAI model scheduling requires a real GPU cluster")

        try:
            _wait_for_global_configuration_ready(k8s_clients)
            apply_manifest(KUBEAI_MODEL_MANIFEST, kube_context)

            annotated_pod = None

            def model_pod_mutated() -> bool:
                nonlocal annotated_pod
                pods = k8s_clients.core.list_namespaced_pod("default").items
                for pod in pods:
                    owners = pod.metadata.owner_references or []
                    if not any(owner.kind == "Model" and owner.name == "kubeai-demo-model" for owner in owners):
                        continue
                    if (pod.metadata.annotations or {}).get("gpu-fraction") == "0.7":
                        annotated_pod = pod
                        return True
                return False

            wait_for(model_pod_mutated, timeout=300, message="kubeai model pod gpu-fraction to update")
            pod = annotated_pod
            assert pod is not None
            resources = get_pod_resources(k8s_clients.core, "default", pod.metadata.name)
            container = pod.spec.containers[0]
            assert container.args is not None
            assert "--gpu-memory-utilization=0.9" in container.args
            assert pod.metadata.annotations.get("gpu-fraction") == "0.7"
            assert resources[container.name]["requests"].get("cpu") == "500m"
            assert resources[container.name]["limits"].get("cpu") == "1"
            assert resources[container.name]["requests"].get("nvidia.com/gpu") is None
            assert resources[container.name]["limits"].get("nvidia.com/gpu") is None
        finally:
            delete_manifest_in_reverse(KUBEAI_MODEL_MANIFEST, kube_context)

    @pytest.mark.timeout(900)
    def test_gpu_example_mutates_for_kai(self, kube_context, k8s_clients):
        try:
            _wait_for_global_configuration_ready(k8s_clients)
            apply_manifest(GPU_MANIFEST, kube_context)
            _wait_for_gpu_recommendations(k8s_clients, "gpu-kai", "gpu-kai-demo")
            current_pod = _wait_for_deployment_pod(k8s_clients, "gpu-kai", "gpu-kai-demo")
            kubectl(
                "delete",
                "pod",
                "-n",
                "gpu-kai",
                current_pod.metadata.name,
                "--ignore-not-found",
                context=kube_context,
            )
            _wait_for_deployment_pod(
                k8s_clients,
                "gpu-kai",
                "gpu-kai-demo",
                exclude_name=current_pod.metadata.name,
            )
            annotated_pod = None

            def gpu_fraction_ready() -> bool:
                nonlocal annotated_pod
                pod = get_deployment_pod(k8s_clients.core, "gpu-kai", "gpu-kai-demo")
                if (pod.metadata.annotations or {}).get("gpu-fraction") == "0.8":
                    annotated_pod = pod
                    return True
                return False

            wait_for(
                gpu_fraction_ready,
                timeout=180,
                message="gpu-kai pod gpu-fraction to update",
            )
            pod = annotated_pod
            assert pod is not None
            resources = get_pod_resources(k8s_clients.core, "gpu-kai", pod.metadata.name)
            assert pod.metadata.labels.get("kai.scheduler/queue") == KAI_QUEUE
            assert pod.metadata.annotations.get("gpu-fraction") == "0.8"
            assert resources["app"]["requests"].get("cpu") == "200m"
            assert resources["app"]["limits"].get("cpu") == "600m"
            assert resources["app"]["requests"].get("nvidia.com/gpu") is None
            assert resources["app"]["limits"].get("nvidia.com/gpu") is None
        finally:
            delete_manifest_in_reverse(GPU_MANIFEST, kube_context)

    @pytest.mark.timeout(900)
    def test_gpu_vanilla_example_migrates_to_kai(self, kube_context, k8s_clients):
        try:
            _wait_for_global_configuration_ready(k8s_clients)
            apply_manifest(GPU_MIGRATION_MANIFEST, kube_context)
            current_pod = _wait_for_deployment_pod(k8s_clients, "gpu-vanilla-2kai", "gpu-vanilla-2kai-demo")
            kubectl(
                "annotate",
                "deployment",
                "-n",
                "gpu-vanilla-2kai",
                "gpu-vanilla-2kai-demo",
                f"e2e.rightsizing.kubex.ai/poke={current_pod.metadata.name}",
                "--overwrite",
                context=kube_context,
            )
            _wait_for_gpu_recommendations(k8s_clients, "gpu-vanilla-2kai", "gpu-vanilla-2kai-demo")
            kubectl(
                "delete",
                "pod",
                "-n",
                "gpu-vanilla-2kai",
                current_pod.metadata.name,
                "--ignore-not-found",
                context=kube_context,
            )
            pod = _wait_for_deployment_pod(k8s_clients, "gpu-vanilla-2kai", "gpu-vanilla-2kai-demo", exclude_name=current_pod.metadata.name)
            resources = get_pod_resources(
                k8s_clients.core,
                "gpu-vanilla-2kai",
                pod.metadata.name,
            )
            assert resources["app"]["requests"].get("nvidia.com/gpu") is None
            assert resources["app"]["limits"].get("nvidia.com/gpu") is None
        finally:
            delete_manifest_in_reverse(GPU_MIGRATION_MANIFEST, kube_context)

    @pytest.mark.timeout(900)
    def test_gpu_example_emits_gpu_metrics(self, kube_context, k8s_clients):
        try:
            apply_manifest(GPU_MANIFEST, kube_context)
            _wait_for_deployment_pod(k8s_clients, "gpu-kai", "gpu-kai-demo")
            _wait_for_prometheus_ready(k8s_clients)
            for metric_name in (
                "kubex_gpu_container_sm_utilization_percent",
                "kubex_gpu_container_memory_footprint_percent",
            ):
                _wait_for_prometheus_series(
                    kube_context,
                    k8s_clients,
                    "gpu-kai",
                    "gpu-kai-demo",
                    metric_name,
                )
        finally:
            delete_manifest_in_reverse(GPU_MANIFEST, kube_context)

    @pytest.mark.timeout(900)
    def test_gpu_consolidation_policy_reaches_status(self, kube_context, k8s_clients):
        policy_name = "gpu-consolidation-pool-a"
        _wait_for_global_configuration_ready(k8s_clients)
        nodes = [node.metadata.name for node in k8s_clients.core.list_node().items if node.metadata.name]
        worker_node = next((name for name in nodes if "worker" in name), nodes[0])
        try:
            kubectl("label", "node", worker_node, "kubex.ai/gpu-pool=pool-a", "--overwrite", context=kube_context)
            apply_manifest(GPU_CONSOLIDATION_MANIFEST, kube_context)
            wait_for_crd_condition(
                k8s_clients.custom,
                "gpuconsolidationpolicies",
                policy_name,
                "Available",
                namespace=None,
                predicate=lambda condition: condition.get("reason") == "NoCandidate",
                timeout=180,
            )
        finally:
            delete_manifest_in_reverse(GPU_CONSOLIDATION_MANIFEST, kube_context)
            try:
                kubectl("label", "node", worker_node, "kubex.ai/gpu-pool-", context=kube_context)
            except Exception:
                pass

    @pytest.mark.timeout(900)
    def test_gpu_reactive_policy_reaches_status(self, kube_context, k8s_clients):
        policy_name = "gpu-reactive-policy"
        try:
            _wait_for_global_configuration_ready(k8s_clients)
            apply_manifest(GPU_MIGRATION_MANIFEST, kube_context)
            apply_manifest(GPU_REACTIVE_MANIFEST, kube_context)

            wait_for_crd_condition(
                k8s_clients.custom,
                "gpureactivepolicies",
                policy_name,
                "AutomationStrategyResolved",
                namespace="default",
                predicate=lambda condition: condition.get("status") == "True" and condition.get("reason") == "Resolved",
                timeout=600,
            )
        finally:
            delete_manifest_in_reverse(GPU_REACTIVE_MANIFEST, kube_context)
            delete_manifest_in_reverse(GPU_MIGRATION_MANIFEST, kube_context)


class TestGpuKaiRollback:
    STRATEGY_NAME_PREFIX = "e2e-kai-rollback-strategy"
    STATIC_POLICY_NAME_PREFIX = "e2e-kai-rollback-static-policy"
    ROLLBACK_POLICY_NAME_PREFIX = "e2e-kai-rollback-policy"
    DEPLOYMENT_PREFIX = "gpu-kai-rollback-demo"
    NAMESPACE_PREFIX = "gpu-kai-rollback"

    INITIAL_RESOURCES = {
        "requests": {"cpu": "250m", "memory": "320Mi"},
        "limits": {"cpu": "400m", "memory": "640Mi"},
    }

    ORIGINAL_RESOURCES = {
        "requests": {"cpu": "100m", "memory": "256Mi"},
        "limits": {"cpu": "200m", "memory": "512Mi"},
    }

    FAILING_RESOURCES = {
        "requests": {"cpu": "300m", "memory": "128Mi"},
        "limits": {"cpu": "600m", "memory": "192Mi"},
    }

    @pytest.fixture(autouse=True)
    def setup_teardown(self, request, k8s_clients, kube_context, supports_in_place_resize):
        if kube_context.startswith("kind-"):
            pytest.skip("KAI rollback monitoring is not reliable on fake-GPU Kind clusters")
        if not supports_in_place_resize:
            pytest.skip("KAI rollback monitoring requires Kubernetes v1.33+ in-place resize support")

        suffix = request.node.name.replace("_", "-")[:20]
        self.strategy_name = f"{self.STRATEGY_NAME_PREFIX}-{suffix}"
        self.static_policy_name = f"{self.STATIC_POLICY_NAME_PREFIX}-{suffix}"
        self.rollback_policy_name = f"{self.ROLLBACK_POLICY_NAME_PREFIX}-{suffix}"
        self.deployment = f"{self.DEPLOYMENT_PREFIX}-{suffix}"
        self.namespace = f"{self.NAMESPACE_PREFIX}-{suffix}"

        with gpu_test_namespace(k8s_clients, self.namespace):
            delete_deployment(k8s_clients.apps, self.namespace, self.deployment)
            for plural, name in [
                ("rollbackpolicies", self.rollback_policy_name),
                ("staticpolicies", self.static_policy_name),
                ("automationstrategies", self.strategy_name),
            ]:
                with ignore_not_found():
                    delete_custom_object(k8s_clients.custom, GROUP, VERSION, self.namespace, plural, name)

            strategy = automation_strategy_manifest(self.strategy_name, self.namespace)
            strategy["spec"]["enablement"]["overrideScheduler"] = "kai"
            strategy["spec"]["podEviction"] = {"enabled": True}
            strategy["spec"]["inPlaceResize"] = {"enabled": False}
            strategy["spec"]["safetyChecks"] = {
                "minReadyDuration": "0s",
                "resizeRetryInterval": "5s",
            }
            k8s_clients.custom.create_namespaced_custom_object(
                GROUP,
                VERSION,
                self.namespace,
                "automationstrategies",
                strategy,
            )

            k8s_clients.custom.create_namespaced_custom_object(
                GROUP,
                VERSION,
                self.namespace,
                "rollbackpolicies",
                rollback_policy_manifest(
                    self.rollback_policy_name,
                    self.namespace,
                    label_selector_app=self.deployment,
                    monitoring_period="20s",
                    weight=100,
                    backoff={
                        "timePeriod": "10s",
                        "multiplyByTurn": 1,
                        "maxAttempts": 2,
                    },
                ),
            )

            create_deployment(
                k8s_clients.apps,
                self.namespace,
                self.deployment,
                cpu_request=self.ORIGINAL_RESOURCES["requests"]["cpu"],
                mem_request=self.ORIGINAL_RESOURCES["requests"]["memory"],
                cpu_limit=self.ORIGINAL_RESOURCES["limits"]["cpu"],
                mem_limit=self.ORIGINAL_RESOURCES["limits"]["memory"],
                image="python:3.12-alpine",
                command=["python", "-c"],
                args=[
                    "import time\n"
                    "chunks = []\n"
                    "while len(chunks) < 220:\n"
                    "    chunks.append(bytearray(1024 * 1024))\n"
                    "    time.sleep(0.02)\n"
                    "time.sleep(3600)\n",
                ],
                resize_policy=[
                    client.V1ContainerResizePolicy(resource_name="memory", restart_policy="RestartContainer")
                ],
                pod_labels={"kai.scheduler/queue": KAI_QUEUE},
                # GPU nodes on managed clusters (GKE) are tainted nvidia.com/gpu; fractional KAI pods
                # request no nvidia.com/gpu resource, so they do not get the automatic toleration.
                tolerations=[client.V1Toleration(key="nvidia.com/gpu", operator="Exists", effect="NoSchedule")],
                pod_annotations={"gpu-fraction": "0.25"},
            )

            static_policy = static_policy_manifest(
                self.static_policy_name,
                self.namespace,
                self.strategy_name,
                label_selector_app=self.deployment,
                cpu_request=self.INITIAL_RESOURCES["requests"]["cpu"],
                mem_request=self.INITIAL_RESOURCES["requests"]["memory"],
                cpu_limit=self.INITIAL_RESOURCES["limits"]["cpu"],
                mem_limit=self.INITIAL_RESOURCES["limits"]["memory"],
            )
            static_policy["spec"]["resources"]["containers"]["*"]["requests"]["gpu"] = "0.25"
            static_policy["spec"]["resources"]["containers"]["*"]["limits"]["gpu"] = "0.25"
            k8s_clients.custom.create_namespaced_custom_object(
                GROUP,
                VERSION,
                self.namespace,
                "staticpolicies",
                static_policy,
            )

            yield

    def _deployment(self, k8s_clients):
        return get_deployment(k8s_clients.apps, self.namespace, self.deployment)

    def _rollback_state(self, k8s_clients) -> dict | None:
        annotations = self._deployment(k8s_clients).metadata.annotations or {}
        raw = annotations.get(ROLLBACK_STATE_ANNOTATION)
        if not raw:
            return None
        return json.loads(raw)

    def _rollback_annotations_cleared(self, k8s_clients) -> bool:
        annotations = self._deployment(k8s_clients).metadata.annotations or {}
        return (
            find_recommendation_annotation_key(
                annotations, "rollbackpolicy.rightsizing.kubex.ai/desired-resource-requests"
            )
            is None
            and find_recommendation_annotation_key(
                annotations, "rollbackpolicy.rightsizing.kubex.ai/desired-resource-limits"
            )
            is None
        )

    def _patch_rollback_policy_backoff(self, k8s_clients, *, time_period: str, max_attempts: int) -> None:
        k8s_clients.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            "rollbackpolicies",
            self.rollback_policy_name,
            {
                "spec": {
                    "backoff": {
                        "timePeriod": time_period,
                        "multiplyByTurn": 1,
                        "maxAttempts": max_attempts,
                    }
                }
            },
        )

    def _patch_rollback_policy_monitoring_period(self, k8s_clients, monitoring_period: str) -> None:
        k8s_clients.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            "rollbackpolicies",
            self.rollback_policy_name,
            {"spec": {"monitoringPeriod": monitoring_period}},
        )

    # When the test last changed the resources; a failure only counts if it happened after this.
    _failure_since: datetime | None = None

    def _patch_static_policy_resources(self, k8s_clients, resources: dict[str, dict[str, str]], gpu_fraction: str) -> None:
        self._failure_since = datetime.now(timezone.utc)
        k8s_clients.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            "staticpolicies",
            self.static_policy_name,
            {
                "spec": {
                    "resources": {
                        "containers": {
                            "*": {
                                "requests": {**resources["requests"], "gpu": gpu_fraction},
                                "limits": {**resources["limits"], "gpu": gpu_fraction},
                            }
                        }
                    }
                }
            },
        )

    def _delete_static_policy(self, k8s_clients) -> None:
        delete_custom_object(
            k8s_clients.custom,
            GROUP,
            VERSION,
            self.namespace,
            "staticpolicies",
            self.static_policy_name,
        )

    def _wait_for_pod_resources(self, k8s_clients, resources: dict[str, dict[str, str]], timeout: int) -> None:
        def applied():
            pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
            live = get_pod_resources(k8s_clients.core, self.namespace, pod.metadata.name)["app"]
            return (
                live["requests"].get("cpu") == resources["requests"]["cpu"]
                and live["requests"].get("memory") == resources["requests"]["memory"]
                and live["limits"].get("cpu") == resources["limits"]["cpu"]
                and live["limits"].get("memory") == resources["limits"]["memory"]
            )

        wait_for(applied, timeout=timeout, message="live resource update")

    def _wait_for_state_mode(self, k8s_clients, mode: str, timeout: int) -> dict:
        state_box = {"value": None}

        def state_matches():
            state = self._rollback_state(k8s_clients)
            if state and state.get("mode") == mode:
                state_box["value"] = state
                return True
            return False

        wait_for(state_matches, timeout=timeout, message=f"rollback state {mode}")
        return state_box["value"]

    def _wait_for_state_modes(self, k8s_clients, modes: set[str], timeout: int) -> dict:
        state_box = {"value": None}

        def state_matches():
            state = self._rollback_state(k8s_clients)
            if state and state.get("mode") in modes:
                state_box["value"] = state
                return True
            return False

        wait_for(state_matches, timeout=timeout, message=f"rollback state in {sorted(modes)}")
        return state_box["value"]

    def _wait_for_initial_monitoring_success(self, k8s_clients) -> None:
        self._wait_for_pod_resources(k8s_clients, self.INITIAL_RESOURCES, timeout=300)

        def pod_fraction_applied():
            pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
            return (pod.metadata.annotations or {}).get("gpu-fraction") == "0.25"

        wait_for(pod_fraction_applied, timeout=180, message="kai gpu-fraction annotation")
        self._wait_for_state_mode(k8s_clients, "monitoring", timeout=180)
        self._wait_for_state_mode(k8s_clients, "monitoringSucceeded", timeout=180)
        wait_for(
            lambda: self._rollback_annotations_cleared(k8s_clients),
            timeout=60,
            message="rollback annotations cleared after monitoring success",
        )

    def _wait_for_second_monitoring_start(self, k8s_clients) -> None:
        initial_success = self._rollback_state(k8s_clients)
        initial_fingerprint = initial_success.get("activeRecommendationFingerprint") if initial_success else None

        self._patch_rollback_policy_monitoring_period(k8s_clients, "90s")
        self._patch_static_policy_resources(k8s_clients, self.FAILING_RESOURCES, gpu_fraction="0.25")
        self._wait_for_pod_resources(k8s_clients, self.FAILING_RESOURCES, timeout=300)

        def second_monitoring_started():
            state = self._rollback_state(k8s_clients)
            return bool(
                state
                and state.get("mode") == "monitoring"
                and state.get("activeRecommendationFingerprint")
                and state.get("activeRecommendationFingerprint") != initial_fingerprint
            )

        wait_for(second_monitoring_started, timeout=180, message="second rollback monitoring start")

    def _trigger_organic_failure(self, k8s_clients, *, max_attempts: int) -> dict | None:
        self._patch_rollback_policy_backoff(k8s_clients, time_period="10s", max_attempts=max_attempts)

        wait_for(
            lambda: self._deployment_failure_reason(k8s_clients) in CONTAINER_FAILURE_REASONS,
            timeout=180,
            message="resource-driven failure status",
        )
        self._delete_healthy_pods(k8s_clients)
        self._poke_owner_reconcile(k8s_clients)

        terminal_state = self._wait_for_state_modes(k8s_clients, {"rollingBack", "backingOff", "backedOff"}, timeout=240)
        assert terminal_state["failureReason"] in {"oomKilled", "crashLoopBackOff"}
        assert any(reason in terminal_state["failureMessage"] for reason in {"OOMKilled", "CrashLoopBackOff"})

        self._delete_static_policy(k8s_clients)

        completed = {"value": None}

        def backoff_completed():
            state = self._rollback_state(k8s_clients)
            if state is None:
                return False
            if state.get("mode") == "backingOff":
                return True
            if state.get("mode") == "backedOff":
                completed["value"] = state
                return True
            return False

        wait_for(backoff_completed, timeout=240, message="rollback backoff completion")
        return completed["value"]

    def _deployment_failure_reason(self, k8s_clients) -> str | None:
        return deployment_container_failure_reason(k8s_clients, self.namespace, self.deployment, since=self._failure_since)

    def _delete_healthy_pods(self, k8s_clients) -> None:
        for pod in deployment_pods(k8s_clients, self.namespace, self.deployment):
            statuses = pod.status.container_statuses or []
            if any(container_failure_reason(status, self._failure_since) is not None for status in statuses):
                continue
            with ignore_not_found():
                k8s_clients.core.delete_namespaced_pod(pod.metadata.name, self.namespace)

    def _poke_owner_reconcile(self, k8s_clients) -> None:
        k8s_clients.apps.patch_namespaced_deployment(
            self.deployment,
            self.namespace,
            {"metadata": {"annotations": {"e2e.rightsizing.kubex.ai/poke": "rollback-kai"}}},
        )

    @pytest.mark.timeout(2700)
    def test_kai_rollback_backoff_completion_clears_annotations(self, k8s_clients):
        self._wait_for_initial_monitoring_success(k8s_clients)
        self._wait_for_second_monitoring_start(k8s_clients)
        backed_off = self._trigger_organic_failure(k8s_clients, max_attempts=2)

        if backed_off is not None:
            assert backed_off["turn"] == 2
            assert backed_off["failureReason"] in {"oomKilled", "crashLoopBackOff"}
            assert any(reason in backed_off["failureMessage"] for reason in {"OOMKilled", "CrashLoopBackOff"})
        assert self._rollback_annotations_cleared(k8s_clients)

        def gpu_fraction_restored():
            pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
            return (pod.metadata.annotations or {}).get("gpu-fraction") == "0.25"

        wait_for(gpu_fraction_restored, timeout=180, message="kai gpu-fraction restored after rollback")


class TestGpuLiveValidation:
    STRATEGY_NAME_PREFIX = "e2e-gpu-live-strategy"
    STATIC_POLICY_NAME_PREFIX = "e2e-gpu-live-static-policy"
    VPA_NAME_PREFIX = "e2e-gpu-live-vpa"
    VPA_BLOCK_LOG_TEMPLATE = "VPA {vpa_name} (updateMode=Off) owns gpu.request; skipping Kubex action"
    DEPLOYMENT_PREFIX = "gpu-live-demo"
    NAMESPACE_PREFIX = "gpu-live"

    @pytest.fixture(autouse=True)
    def setup_teardown(self, request, k8s_clients, kube_context):
        if kube_context.startswith("kind-"):
            pytest.skip("GPU/KAI live validation requires a real GPU cluster")

        suffix = request.node.name.replace("_", "-")[:20]
        self.strategy_name = f"e2e-gpu-kai-live-strategy-{suffix}"
        self.static_policy_name = f"e2e-gpu-kai-live-static-{suffix}"
        self.vpa_name = f"e2e-gpu-kai-live-vpa-{suffix}"
        self.deployment = f"gpu-kai-live-demo-{suffix}"
        self.namespace = f"gpu-kai-live-{suffix}"

        with gpu_test_namespace(k8s_clients, self.namespace):
            self._cleanup(k8s_clients)
            yield
            self._cleanup(k8s_clients)

    def _cleanup(self, k8s_clients):
        delete_deployment(k8s_clients.apps, self.namespace, self.deployment)
        for group, version, plural, name in [
            ("autoscaling.k8s.io", "v1", "verticalpodautoscalers", self.vpa_name),
            (GROUP, VERSION, "staticpolicies", self.static_policy_name),
            (GROUP, VERSION, "automationstrategies", self.strategy_name),
        ]:
            with ignore_not_found():
                delete_custom_object(k8s_clients.custom, group, version, self.namespace, plural, name)

    def _create_gpu_strategy(self, k8s_clients, *, block_vpa_controlled_resources: bool = False):
        strategy = automation_strategy_manifest(self.strategy_name, self.namespace)
        strategy["spec"]["enablement"]["gpu"] = {
            "requests": {"downsize": True, "upsize": True, "setFromUnspecified": True}
        }
        if block_vpa_controlled_resources:
            strategy["spec"]["safetyChecks"] = {
                "enableVPAFilter": True,
                "blockResizeOnVpaControlledResources": True,
            }
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            "automationstrategies",
            strategy,
        )

    def _create_gpu_policy(self, k8s_clients, gpu_fraction: str):
        policy = static_policy_manifest(
            self.static_policy_name,
            self.namespace,
            self.strategy_name,
            label_selector_app=self.deployment,
            cpu_request="100m",
            mem_request="256Mi",
            cpu_limit="200m",
            mem_limit="512Mi",
        )
        policy["spec"]["resources"]["containers"]["*"]["requests"]["gpu"] = gpu_fraction
        k8s_clients.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            "staticpolicies",
            policy,
        )

    def _patch_gpu_policy(self, k8s_clients, gpu_fraction: str):
        k8s_clients.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            "staticpolicies",
            self.static_policy_name,
            {
                "spec": {
                    "resources": {
                        "containers": {"*": {"requests": {"gpu": gpu_fraction}}}
                    }
                }
            },
        )

    def _create_gpu_deployment(self, k8s_clients, nvidia_gpu: str | None = None):
        create_deployment(
            k8s_clients.apps,
            self.namespace,
            self.deployment,
            cpu_request="100m",
            mem_request="256Mi",
            cpu_limit="200m",
            mem_limit="512Mi",
            image="registry.k8s.io/pause:3.10",
        )

        k8s_clients.apps.patch_namespaced_deployment(
            self.deployment,
            self.namespace,
            {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "app",
                                    **(
                                        {
                                            "resources": {
                                                "requests": {"nvidia.com/gpu": nvidia_gpu},
                                                "limits": {"nvidia.com/gpu": nvidia_gpu},
                                            }
                                        }
                                        if nvidia_gpu is not None
                                        else {}
                                    ),
                                }
                            ]
                        }
                    }
                }
            },
        )

    def _wait_for_gpu_request(self, k8s_clients, expected: str):
        def gpu_request_applied():
            pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
            resources = get_pod_resources(k8s_clients.core, self.namespace, pod.metadata.name)["app"]
            return resources["requests"].get("nvidia.com/gpu") == expected

        wait_for(
            gpu_request_applied,
            timeout=300,
            message=f"pod nvidia.com/gpu {expected} on {self.namespace}/{self.deployment}",
        )

    def _trigger_gpu_upsize(self, k8s_clients, kube_context, gpu_fraction: str):
        self._create_gpu_strategy(k8s_clients)
        self._create_gpu_deployment(k8s_clients)
        self._create_gpu_policy(k8s_clients, gpu_fraction=gpu_fraction)
        self._wait_for_gpu_request(k8s_clients, "1")
        return get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)

    @pytest.mark.timeout(900)
    def test_gpu_resize_caps_at_previous_whole_gpu(self, kube_context, k8s_clients):
        self._trigger_gpu_upsize(k8s_clients, kube_context, gpu_fraction="0.7")

        self._wait_for_gpu_request(k8s_clients, "1")

        pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
        resources = get_pod_resources(k8s_clients.core, self.namespace, pod.metadata.name)["app"]
        assert resources["requests"].get("nvidia.com/gpu") == "1"
        assert resources["limits"].get("nvidia.com/gpu") == "1"

    @pytest.mark.timeout(900)
    def test_gpu_resize_is_logged_by_the_controller(self, kube_context, k8s_clients, controller_namespace):
        started = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self._trigger_gpu_upsize(k8s_clients, kube_context, gpu_fraction="0.7")

        self._wait_for_gpu_request(k8s_clients, "1")
        _wait_for_controller_log_contains(
            kube_context,
            controller_namespace,
            ("Applied rightsizing requests [app:[gpu=0.7]] limits [none]",),
            since_time=started,
            timeout=720,
        )

    @pytest.mark.timeout(900)
    def test_vpa_offline_mode_does_not_block_resize(self, kube_context, k8s_clients):
        self._create_gpu_strategy(k8s_clients)
        self._create_gpu_deployment(k8s_clients)
        self._create_gpu_policy(k8s_clients, gpu_fraction="0.7")

        vpa = {
            "apiVersion": "autoscaling.k8s.io/v1",
            "kind": "VerticalPodAutoscaler",
            "metadata": {"name": self.vpa_name, "namespace": self.namespace},
            "spec": {
                "targetRef": {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": self.deployment,
                },
                "updatePolicy": {"updateMode": "Off"},
            },
        }
        try:
            k8s_clients.custom.create_namespaced_custom_object(
                "autoscaling.k8s.io",
                "v1",
                self.namespace,
                "verticalpodautoscalers",
                vpa,
            )
        except ApiException as exc:
            if exc.status == 404:
                pytest.skip("VPA CRD is not available on this cluster")
            raise

        self._wait_for_gpu_request(k8s_clients, "1")

        def pod_rightsizing_info_written():
            pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
            return (pod.metadata.annotations or {}).get("automation-webhook.kubex.ai/pod-rightsizing-info")

        wait_for(
            pod_rightsizing_info_written,
            timeout=180,
            message="pod-rightsizing-info annotation after offline VPA resize",
        )

    @pytest.mark.timeout(900)
    def test_vpa_controlled_gpu_resize_is_blocked_when_flag_enabled(
        self, kube_context, k8s_clients, controller_namespace
    ):
        self._create_gpu_strategy(k8s_clients, block_vpa_controlled_resources=True)
        self._create_gpu_deployment(k8s_clients, nvidia_gpu="0.25")
        self._create_gpu_policy(k8s_clients, gpu_fraction="0.7")

        vpa = {
            "apiVersion": "autoscaling.k8s.io/v1",
            "kind": "VerticalPodAutoscaler",
            "metadata": {"name": self.vpa_name, "namespace": self.namespace},
            "spec": {
                "targetRef": {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": self.deployment,
                },
                "updatePolicy": {"updateMode": "Off"},
                "resourcePolicy": {
                    "containerPolicies": [
                        {
                            "containerName": "app",
                            "controlledResources": ["gpu"],
                        }
                    ]
                },
            },
        }

        try:
            k8s_clients.custom.create_namespaced_custom_object(
                "autoscaling.k8s.io",
                "v1",
                self.namespace,
                "verticalpodautoscalers",
                vpa,
            )
        except ApiException as exc:
            if exc.status == 404:
                pytest.skip("VPA CRD is not available on this cluster")
            raise

        started = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        def gpu_request_remains_blocked():
            pod = get_deployment_pod(k8s_clients.core, self.namespace, self.deployment)
            resources = get_pod_resources(k8s_clients.core, self.namespace, pod.metadata.name)["app"]
            return resources["requests"].get("nvidia.com/gpu") == "0.25"

        wait_for(
            gpu_request_remains_blocked,
            timeout=180,
            message="gpu request to remain blocked at 0.25",
        )
        _wait_for_controller_log_contains(
            kube_context,
            controller_namespace,
            (self.VPA_BLOCK_LOG_TEMPLATE.format(vpa_name=self.vpa_name),),
            since_time=started,
            timeout=720,
        )

@contextmanager
def kai_queue(k8s_clients, name: str):
    """Ensure the KAI queue the test pods are labelled with exists.

    The Kind bootstrap uses a KAI scheduler shim that ignores queues, but a real KAI scheduler
    leaves pods Unschedulable (QueueDoesNotExist) when the queue is missing, and refuses non-preemptible
    pods that exceed its quota, so the queue is unlimited (quota -1). Queues are
    cluster-scoped, so one that already exists is left alone and only a queue created here is removed.
    """
    queue_group, queue_version, queue_plural = "scheduling.run.ai", "v2", "queues"
    created = False
    try:
        k8s_clients.custom.get_cluster_custom_object(queue_group, queue_version, queue_plural, name)
    except ApiException as exc:
        # 404: no such queue, or the cluster has no KAI Queue CRD (shim scheduler). Create it below.
        if exc.status != 404:
            raise
        try:
            k8s_clients.custom.create_cluster_custom_object(
                queue_group,
                queue_version,
                queue_plural,
                {
                    "apiVersion": f"{queue_group}/{queue_version}",
                    "kind": "Queue",
                    "metadata": {"name": name},
                    "spec": {
                        "resources": {
                            resource: {"quota": -1, "limit": -1, "overQuotaWeight": 1}
                            for resource in ("cpu", "memory", "gpu")
                        }
                    },
                },
            )
            created = True
        except ApiException as create_exc:
            # 404: the cluster has no KAI Queue CRD; 409: the queue appeared in the meantime.
            if create_exc.status not in (404, 409):
                raise

    try:
        yield
    finally:
        if created:
            with ignore_not_found():
                k8s_clients.custom.delete_cluster_custom_object(queue_group, queue_version, queue_plural, name)


@contextmanager
def gpu_test_namespace(k8s_clients, namespace: str):
    created = False
    try:
        k8s_clients.core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=namespace)))
        created = True
    except ApiException as exc:
        if exc.status != 409:
            raise

    try:
        yield
    finally:
        if created:
            with ignore_not_found():
                k8s_clients.core.delete_namespace(namespace)
            wait_for(
                lambda: namespace_gone(k8s_clients, namespace),
                timeout=120,
                message=f"namespace {namespace} deletion",
            )
