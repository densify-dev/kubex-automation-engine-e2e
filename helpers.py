"""Shared utilities, manifest builders, and constants for the E2E test suite."""

import json
import re
from copy import deepcopy
import subprocess
import socket
import time
import urllib.error
import urllib.request
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
from dataclasses import dataclass

from kubernetes import client
from kubernetes.client.rest import ApiException

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GROUP = "rightsizing.kubex.ai"
VERSION = "v1alpha1"

POLL_INTERVAL = 2  # seconds
DEFAULT_TIMEOUT = 60  # seconds

RIGHTSIZING_ANNOTATION = "automation-webhook.kubex.ai/pod-rightsizing-info"
ROLLBACK_STATE_ANNOTATION = "rightsizing.kubex.ai/rollback-state"

# Written by policy_reconciler to Deployments and propagated to pods by
# workloadrecommendation_controller.  Present on a running pod it means the
# StaticPolicy reconcile + annotation-sync cycle has completed, so the
# policyevaluation_controller can attempt an in-place resize.
STATIC_POLICY_ANNOTATION = "static.rightsizing.kubex.ai/desired-resource-requests"


# Labels returned by container_failure_reason for a crashing workload container.
CONTAINER_FAILURE_REASONS = frozenset({"CrashLoopBackOff", "OOMKilled", "Error"})


def container_failure_reason(status, since: datetime | None = None) -> str | None:
    """Return a failure label if a container is crash-looping or was OOM-killed.

    Container runtimes and kubelet versions report the same OOM kill differently:
    kind v1.32 shows ``CrashLoopBackOff``/``OOMKilled``, v1.37 shows a terminated
    ``OOMKilled``, and kind v1.35 shows a terminated ``Error`` with exit code 137 and
    never enters ``CrashLoopBackOff``. Only those signatures count as a resource-driven
    failure; other non-zero exits (application errors, SIGTERM) are not. Exit code 137 is
    SIGKILL, which the kernel OOM killer sends; it is used as the OOM signature because the
    runtime does not always set the ``OOMKilled`` reason. A restarted container keeps its last
    OOM kill in ``lastState``, so that counts once it has restarted at least twice.

    ``since`` is the moment the test lowered the resources. When given, a kill only counts
    if it finished at or after that moment, so an earlier kill cannot satisfy the wait, and
    ``CrashLoopBackOff`` only counts when the kill that caused it does.
    """
    state = status.state
    last = status.last_state.terminated if status.last_state is not None else None
    if state is not None:
        if state.waiting is not None and state.waiting.reason == "CrashLoopBackOff":
            if since is None or (last is not None and _is_oom_kill(last, since)):
                return "CrashLoopBackOff"
        if state.terminated is not None and _is_oom_kill(state.terminated, since):
            return _oom_label(state.terminated)
    if last is not None and (status.restart_count or 0) >= 2 and _is_oom_kill(last, since):
        return _oom_label(last)
    return None


OOM_EXIT_CODE = 137


def _is_oom_kill(terminated, since: datetime | None) -> bool:
    if terminated.reason != "OOMKilled" and terminated.exit_code != OOM_EXIT_CODE:
        return False
    return since is None or (terminated.finished_at is not None and terminated.finished_at >= since)


def _oom_label(terminated) -> str:
    return "OOMKilled" if terminated.reason == "OOMKilled" else "Error"


def deployment_pods(k8s_clients, namespace: str, deployment: str) -> list:
    """Return the live pods of the current ``deployment``.

    Pods are matched through the Deployment's UID, so pods of an earlier Deployment that
    reused the name, and pods already terminating, are left out.
    """
    uid = k8s_clients.apps.read_namespaced_deployment(deployment, namespace).metadata.uid
    replica_sets = {
        rs.metadata.uid
        for rs in k8s_clients.apps.list_namespaced_replica_set(namespace).items
        if any(ref.uid == uid for ref in rs.metadata.owner_references or [])
    }
    return [
        pod
        for pod in k8s_clients.core.list_namespaced_pod(namespace).items
        if pod.metadata.deletion_timestamp is None
        and any(ref.uid in replica_sets for ref in pod.metadata.owner_references or [])
    ]


def deployment_container_failure_reason(
    k8s_clients, namespace: str, deployment: str, container: str = "app", since: datetime | None = None
) -> str | None:
    """Return the first failure label across the live pods of ``deployment``."""
    for pod in deployment_pods(k8s_clients, namespace, deployment):
        for status in pod.status.container_statuses or []:
            if status.name != container:
                continue
            reason = container_failure_reason(status, since)
            if reason is not None:
                return reason
    return None


def find_recommendation_annotation_key(
    annotations: dict[str, str] | None,
    fixed_key: str,
    *,
    policy_name: str | None = None,
) -> str | None:
    """Return a fixed or per-policy recommendation annotation key."""
    if not annotations:
        return None
    if policy_name is None and fixed_key in annotations:
        return fixed_key

    prefix, separator, suffix = fixed_key.rpartition("/")
    if not separator:
        return None
    derived_suffix = f"-{suffix}"
    derived_keys = [
        key
        for key in annotations
        if key.startswith(f"{prefix}/") and key.endswith(derived_suffix)
    ]
    if policy_name is None:
        return next(iter(derived_keys), None)

    candidate_keys = ([fixed_key] if fixed_key in annotations else []) + derived_keys
    return next(
        (
            key
            for key in candidate_keys
            if json.loads(annotations[key]).get("policyName") == policy_name
        ),
        None,
    )


@dataclass(frozen=True)
class InformerStart:
    """A parsed controller informer startup record."""

    kind: str
    gvk: str
    cache_mode: str


INFORMER_CACHE_MODES = {"metadata", "structured", "unstructured"}
_INFORMER_JSON_RE = re.compile(r"(\{.*\})\s*$")


def parse_informer_start_logs(log_text: str) -> tuple[list[InformerStart], list[str]]:
    """Parse informer startup records, retaining malformed matching lines."""
    records: list[InformerStart] = []
    errors: list[str] = []
    for line in log_text.splitlines():
        if "starting informer" not in line:
            continue
        # A well-formed informer-start line always ends in exactly one JSON
        # object. If it doesn't -- no trailing object at all, or a decode
        # failure (e.g. two entries ended up concatenated on one line with
        # no separator) -- treat it as unparseable. A loose per-field scan
        # across the whole line used to be tried as a "recovery" here, but
        # that silently splices fields from unrelated entries together
        # (PD-60602); never do that.
        match = _INFORMER_JSON_RE.search(line)
        if not match:
            errors.append(line)
            continue
        try:
            decoded = json.loads(match.group(1))
        except json.JSONDecodeError:
            errors.append(line)
            continue
        if not isinstance(decoded, dict):
            errors.append(line)
            continue
        fields = {key: decoded.get(key) for key in ("kind", "gvk", "cache_mode")}
        if not all(isinstance(fields.get(key), str) and fields[key] for key in ("kind", "gvk", "cache_mode")):
            errors.append(line)
            continue
        if fields["cache_mode"] not in INFORMER_CACHE_MODES:
            errors.append(line)
            continue
        records.append(InformerStart(fields["kind"], fields["gvk"], fields["cache_mode"]))
    return records, errors


def read_pod_log(core_api: client.CoreV1Api, name: str, namespace: str, **kwargs) -> str:
    """Fetch a pod's log, decoding it ourselves instead of the client's default path.

    kubernetes-client-python's ApiClient.deserialize() tries `json.loads(response.data)`
    first (response.data is raw bytes) and, since plain-text log output is never valid
    JSON, falls back to `data = response.data` -- still raw bytes, never decoded. The
    "str" primitive deserializer then does `str(data)` on those bytes, producing a
    `"b'...'"` repr string with escaped `\\t`/`\\n` as literal text instead of real
    control characters, collapsing the whole log into one unparseable line (PD-60602).
    Passing `_preload_content=False` returns the raw response so we can decode it
    correctly ourselves.
    """
    response = core_api.read_namespaced_pod_log(name, namespace, _preload_content=False, **kwargs)
    return response.data.decode("utf-8")


def informer_structured_allowed(record: InformerStart) -> bool:
    """Return whether a structured informer is allowed by PD-60602."""
    if record.gvk.startswith("rightsizing.kubex.ai/"):
        return True
    allowed = {
        "/v1, Kind=Pod",
        "/v1, Kind=Node",
        "/v1, Kind=Namespace",
        "/v1, Kind=LimitRange",
        "/v1, Kind=ResourceQuota",
        "autoscaling/v2, Kind=HorizontalPodAutoscaler",
        "autoscaling.k8s.io/",  # VPA versions vary by installation.
        "coordination.k8s.io/v1, Kind=Lease",  # controller-runtime leader election; a single object, not a scaling watch.
    }
    return record.gvk in allowed or any(record.gvk.startswith(prefix) for prefix in allowed if prefix.endswith("/"))


# ---------------------------------------------------------------------------
# Generic Kubernetes / shell helpers
# ---------------------------------------------------------------------------


def kubectl(*args, context=None, check=True, input: str | None = None) -> str:
    """Run a kubectl command and return stdout.

    When `input` is provided, it is passed to stdin (useful with `-f -`).
    """
    cmd = ["kubectl"]
    if context:
        cmd += ["--context", context]
    cmd += list(args)
    result = subprocess.run(cmd, capture_output=True, text=True, input=input)
    if check and result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed:\n{result.stderr}")
    return result.stdout.strip()


def kubectl_diagnostics(*args, context=None) -> None:
    """Run a kubectl command and stream output without failing the caller."""
    cmd = ["kubectl"]
    if context:
        cmd += ["--context", context]
    cmd += list(args)
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, capture_output=False, text=True, check=False)


def _get_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        return int(sock.getsockname()[1])


def wait_for(condition_fn, timeout=DEFAULT_TIMEOUT, interval=POLL_INTERVAL, message="condition"):
    """Poll condition_fn until it returns True or timeout expires."""
    deadline = time.time() + timeout
    last_exc = None
    infrastructure_failures = 0
    while time.time() < deadline:
        try:
            if condition_fn():
                return
        except Exception as exc:
            last_exc = exc
            api_unavailable = isinstance(exc, ApiException) and exc.status == 503
            connection_unavailable = isinstance(exc, (ConnectionError, OSError))
            if api_unavailable or connection_unavailable:
                infrastructure_failures += 1
                if infrastructure_failures >= 3:
                    raise RuntimeError(f"Kubernetes API unavailable while waiting for {message}: {exc}") from exc
            else:
                infrastructure_failures = 0
        time.sleep(interval)
    raise TimeoutError(f"Timed out waiting for {message}. Last exception: {last_exc}")


def wait_for_owned_pods_terminated(
    core: client.CoreV1Api,
    namespace: str,
    label_selector: str | None = None,
    app_prefix: str | None = None,
    timeout: int = 120,
) -> None:
    """Wait for test-owned Pods to disappear, force-deleting stuck Pods on timeout."""
    def remaining():
        pods = core.list_namespaced_pod(namespace, label_selector=label_selector).items
        if app_prefix is not None:
            pods = [pod for pod in pods if (pod.metadata.labels or {}).get("app", "").startswith(app_prefix)]
        return pods

    try:
        description = label_selector or f"app prefix {app_prefix!r}"
        wait_for(lambda: not remaining(), timeout=timeout, message=f"Pods matching {description} terminated")
        return
    except TimeoutError:
        for pod in remaining():
            try:
                core.delete_namespaced_pod(
                    pod.metadata.name,
                    namespace,
                    grace_period_seconds=0,
                    body=client.V1DeleteOptions(grace_period_seconds=0, propagation_policy="Background"),
                )
            except ApiException as exc:
                if exc.status != 404:
                    raise
        wait_for(lambda: not remaining(), timeout=30, message=f"force-deleted Pods matching {description}")


def namespace_gone(k8s_clients, namespace: str) -> bool:
    """Return True once a namespace disappears; re-raise unexpected API errors."""
    try:
        k8s_clients.core.read_namespace(namespace)
    except ApiException as exc:
        if exc.status == 404:
            return True
        raise
    return False


def update_namespace_annotations(k8s_clients, namespace_name: str, mutate_annotations) -> None:
    """Retry namespace annotation updates through resource-version conflicts."""
    for attempt in range(5):
        namespace = k8s_clients.core.read_namespace(namespace_name)
        annotations = dict(namespace.metadata.annotations or {})
        mutate_annotations(annotations)
        namespace.metadata.annotations = annotations or None
        try:
            k8s_clients.core.replace_namespace(namespace_name, namespace)
            return
        except ApiException as exc:
            if exc.status != 409 or attempt == 4:
                raise
            time.sleep(1)
    raise RuntimeError(f"failed to update namespace annotations for {namespace_name}")


def clear_pause_annotations(annotations: dict[str, str]) -> None:
    """Remove namespace-level pause annotations used by the E2E tests."""
    annotations.pop("rightsizing.kubex.ai/pause-until", None)
    annotations.pop("rightsizing.kubex.ai/pause-reason", None)


def wait_for_vpa_recommendation(kube_context: str, namespace: str, vpa_name: str, timeout: int = 600) -> None:
    """Block until the VPA has generated its first recommendation (RecommendationProvided=True).

    The VPA recommender needs to observe at least one metrics sample before it
    can produce a recommendation.  On a warm cluster this typically happens
    within a minute; on a freshly provisioned kind node it can take several
    minutes.  The test uses this to ensure the VPA filter fires on the very
    first policyevaluation pass, making the "filter blocks resize" assertion
    deterministic.
    """

    cmd = [
        "kubectl",
        "--context",
        kube_context,
        "get",
        "vpa",
        vpa_name,
        "-n",
        namespace,
        "-o",
        "jsonpath={.status.conditions[?(@.type=='RecommendationProvided')].status}",
    ]
    deadline = time.time() + timeout
    last_stderr = ""
    while time.time() < deadline:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip() == "True":
            return
        if result.returncode != 0:
            last_stderr = result.stderr.strip()
            lower_stderr = last_stderr.lower()
            if (
                "no kind" in lower_stderr
                or "server doesn't have a resource type" in lower_stderr
            ):
                raise RuntimeError(f"VPA CRD not available: {last_stderr}")
            if "notfound" not in lower_stderr and "not found" not in lower_stderr:
                raise RuntimeError(f"kubectl get VPA failed: {last_stderr}")
        time.sleep(10)
    raise TimeoutError(
        f"Timed out waiting for VPA recommendation for {namespace}/{vpa_name}. "
        f"Last kubectl error: {last_stderr}"
    )


def get_crd(custom: client.CustomObjectsApi, plural: str, name: str, namespace: str = None) -> dict:
    """Fetch a CRD instance. Uses cluster scope when namespace is None."""
    if namespace:
        return custom.get_namespaced_custom_object(GROUP, VERSION, namespace, plural, name)
    return custom.get_cluster_custom_object(GROUP, VERSION, plural, name)


def update_crd_with_retry(
    custom: client.CustomObjectsApi,
    plural: str,
    name: str,
    mutate,
    namespace: str = None,
    attempts: int = 5,
) -> dict:
    """Read-modify-write a CRD instance, retrying through resource-version conflicts.

    The controller can concurrently update the same object's status (e.g.
    readiness/outcome reporting), which bumps resourceVersion. A blind
    replace built from an earlier read then fails with a 409 Conflict;
    this re-fetches and re-applies `mutate` on that specific error.
    """
    for attempt in range(attempts):
        current = get_crd(custom, plural, name, namespace)
        mutate(current)
        try:
            if namespace:
                return custom.replace_namespaced_custom_object(
                    GROUP, VERSION, namespace, plural, name, current
                )
            return custom.replace_cluster_custom_object(GROUP, VERSION, plural, name, current)
        except ApiException as exc:
            if exc.status != 409 or attempt == attempts - 1:
                raise
            time.sleep(1)
    raise RuntimeError(f"failed to update {plural}/{name} after {attempts} attempts")


def wait_for_crd_condition(
    custom: client.CustomObjectsApi,
    plural: str,
    name: str,
    condition_type: str,
    *,
    namespace: str | None = None,
    predicate=None,
    timeout: int = 180,
) -> dict[str, Any]:
    """Wait for a CRD object condition to satisfy the predicate and return the object."""
    deadline = time.time() + timeout
    last_object: dict[str, Any] | None = None
    while time.time() < deadline:
        try:
            obj = get_crd(custom, plural, name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                time.sleep(POLL_INTERVAL)
                continue
            raise
        last_object = obj
        conditions = obj.get("status", {}).get("conditions", [])
        for condition in conditions:
            if condition.get("type") != condition_type:
                continue
            if predicate is None or predicate(condition):
                return obj
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(
        f"Timed out waiting for {plural}/{name} condition {condition_type}. Last object: {last_object!r}"
    )


def apply_manifest(manifest: dict, context: str) -> str:
    """Apply a manifest dict via kubectl apply."""
    body = json.dumps(manifest) if isinstance(manifest, dict) else manifest
    cmd = ["kubectl", "--context", context, "apply", "-f", "-"]
    result = subprocess.run(cmd, input=body, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"kubectl apply failed:\n{result.stderr}")
    return result.stdout.strip()


@contextmanager
def port_forward_service(
    kube_context: str,
    namespace: str,
    service_name: str,
    local_port: int,
    remote_port: int,
):
    proc = subprocess.Popen(
        [
            "kubectl",
            "--context",
            kube_context,
            "port-forward",
            f"svc/{service_name}",
            f"{local_port}:{remote_port}",
            "-n",
            namespace,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=0.5):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"port-forward to 127.0.0.1:{local_port} did not become ready within 10s"
                    )
                time.sleep(0.2)
        yield
    finally:
        proc.terminate()


def mock_kubex_request(
    kube_context: str,
    namespace: str,
    method: str,
    path: str,
    payload: Any = None,
    local_port: int | None = None,
):
    data = None
    headers = {}
    port = local_port or _get_free_local_port()
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    with port_forward_service(
        kube_context,
        namespace,
        "kubex-stub",
        port,
        8080,
    ):
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    body = response.read().decode("utf-8")
                    if not body:
                        return None
                    return json.loads(body)
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
            except urllib.error.URLError as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)


def reset_mock_kubex_state(kube_context: str, namespace: str) -> None:
    mock_kubex_request(kube_context, namespace, "POST", "/debug/reset", payload={})


def set_mock_kubex_container_id_remap(kube_context: str, namespace: str, enabled: bool) -> None:
    mock_kubex_request(
        kube_context,
        namespace,
        "POST",
        "/debug/remap-container-ids",
        payload={"enabled": enabled},
    )


def get_mock_kubex_state(kube_context: str, namespace: str) -> dict[str, Any]:
    state = mock_kubex_request(kube_context, namespace, "GET", "/debug/state")
    if not isinstance(state, dict):
        raise RuntimeError(f"unexpected mock state payload: {state!r}")
    return state


def wait_for_pod_ready(core: client.CoreV1Api, namespace: str, label_selector: str, timeout: int = 180) -> client.V1Pod:
    """Wait for a pod matching the selector to become Ready and return it."""
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            pods = core.list_namespaced_pod(namespace, label_selector=label_selector).items
            ready_pods = [pod for pod in pods if pod.status and pod_is_ready(pod)]
            if ready_pods:
                return max(
                    ready_pods,
                    key=lambda pod: pod.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc),
                )
        except ApiException as exc:
            last_error = str(exc)
        time.sleep(2)
    raise TimeoutError(f"Timed out waiting for pod {namespace}/{label_selector} to be Ready. {last_error}")


def patch_pod_status(core: client.CoreV1Api, namespace: str, pod_name: str, status: dict[str, Any]) -> None:
    """Patch the status subresource of a pod."""
    core.patch_namespaced_pod_status(pod_name, namespace, {"status": status})


def prometheus_query(kube_context: str, namespace: str, query: str, service_name: str = "prometheus") -> dict[str, Any]:
    """Query the local Prometheus service through a port-forward."""
    port = _get_free_local_port()
    with port_forward_service(kube_context, namespace, service_name, port, 9090):
        url = f"http://127.0.0.1:{port}/api/v1/query?{urllib.parse.urlencode({'query': query})}"
        with urllib.request.urlopen(url, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    if payload.get("status") != "success":
        raise RuntimeError(f"prometheus query failed: {payload!r}")
    return payload


# ---------------------------------------------------------------------------
# Deployment helpers
# ---------------------------------------------------------------------------


def create_deployment(
    apps: client.AppsV1Api,
    namespace: str,
    name: str,
    replicas: int = 1,
    cpu_request: str | None = "100m",
    mem_request: str | None = "64Mi",
    cpu_limit: str | None = "200m",
    mem_limit: str | None = "128Mi",
    image: str = "registry.k8s.io/pause:3.10",
    command: list[str] | None = None,
    args: list[str] | None = None,
    resize_policy: list[client.V1ContainerResizePolicy] | None = None,
    pod_labels: dict[str, str] | None = None,
    pod_annotations: dict[str, str] | None = None,
    node_selector: dict[str, str] | None = None,
    tolerations: list[client.V1Toleration] | None = None,
    app_label: str | None = None,
    topology_spread_constraints: list[client.V1TopologySpreadConstraint] | None = None,
    affinity: client.V1Affinity | None = None,
    readiness_probe: client.V1Probe | None = None,
) -> client.V1Deployment:
    """Create a minimal Deployment for testing resource mutation.

    A request or limit passed as None is left out of the manifest.
    """
    requests = {key: value for key, value in {"cpu": cpu_request, "memory": mem_request}.items() if value is not None}
    limits = {key: value for key, value in {"cpu": cpu_limit, "memory": mem_limit}.items() if value is not None}
    app_label = app_label or name
    labels = {"app": app_label}
    if pod_labels:
        labels.update(pod_labels)
    deployment = client.V1Deployment(
        metadata=client.V1ObjectMeta(name=name, namespace=namespace, labels={"app": app_label}),
        spec=client.V1DeploymentSpec(
            replicas=replicas,
            selector=client.V1LabelSelector(match_labels={"app": app_label}),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels=labels, annotations=pod_annotations),
                spec=client.V1PodSpec(
                    node_selector=node_selector,
                    tolerations=tolerations,
                    topology_spread_constraints=topology_spread_constraints,
                    affinity=affinity,
                    containers=[
                        client.V1Container(
                            name="app",
                            # Use a long-running image so the pod stays Running while
                            # the controller mutates resource requests.
                            image=image,
                            command=command,
                            args=args,
                            resources=client.V1ResourceRequirements(
                                requests=requests or None,
                                limits=limits or None,
                            ),
                            resize_policy=resize_policy,
                            readiness_probe=readiness_probe,
                        )
                    ]
                ),
            ),
        ),
    )
    return apps.create_namespaced_deployment(namespace, deployment)


def create_deployments_bulk(
    apps: client.AppsV1Api,
    namespace: str,
    base_name: str,
    count: int,
    **kwargs,
) -> list[str]:
    """Create `count` Deployments named {base_name}-0 … {base_name}-{count-1}."""
    names = []
    for i in range(count):
        name = f"{base_name}-{i}"
        create_deployment(apps, namespace, name, app_label=name, **kwargs)
        names.append(name)
    return names


def delete_deployments_bulk(
    apps: client.AppsV1Api, namespace: str, base_name: str, count: int
) -> None:
    for i in range(count):
        delete_deployment(apps, namespace, f"{base_name}-{i}")


def create_multi_container_deployment(
    apps: client.AppsV1Api,
    namespace: str,
    name: str,
    containers: list[dict[str, Any]],
) -> client.V1Deployment:
    """Create a deployment with multiple named containers for recommendation tests."""
    deployment = client.V1Deployment(
        metadata=client.V1ObjectMeta(name=name, namespace=namespace, labels={"app": name}),
        spec=client.V1DeploymentSpec(
            replicas=1,
            selector=client.V1LabelSelector(match_labels={"app": name}),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels={"app": name}),
                spec=client.V1PodSpec(
                    containers=[
                        client.V1Container(
                            name=container["name"],
                            image=container.get("image", "registry.k8s.io/pause:3.10"),
                            resources=client.V1ResourceRequirements(
                                requests=container["requests"],
                                limits=container["limits"],
                            ),
                        )
                        for container in containers
                    ]
                ),
            ),
        ),
    )
    return apps.create_namespaced_deployment(namespace, deployment)


def create_stateful_set(
    apps: client.AppsV1Api,
    namespace: str,
    name: str,
    service_name: str,
    containers: list[dict[str, Any]],
    labels: dict[str, str] | None = None,
    replicas: int = 1,
    node_selector: dict[str, str] | None = None,
    affinity: client.V1Affinity | None = None,
) -> client.V1StatefulSet:
    """Create a minimal StatefulSet for affinity and replacement tests."""
    workload_labels = dict(labels or {"app": name})
    stateful_set = client.V1StatefulSet(
        metadata=client.V1ObjectMeta(name=name, namespace=namespace, labels=workload_labels),
        spec=client.V1StatefulSetSpec(
            service_name=service_name,
            replicas=replicas,
            selector=client.V1LabelSelector(match_labels=workload_labels),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels=workload_labels),
                spec=client.V1PodSpec(
                    termination_grace_period_seconds=0,
                    node_selector=node_selector,
                    affinity=affinity,
                    containers=[
                        client.V1Container(
                            name=container["name"],
                            image=container.get("image", "registry.k8s.io/pause:3.10"),
                            command=container.get("command"),
                            args=container.get("args"),
                            resources=client.V1ResourceRequirements(
                                requests=container.get("requests"),
                                limits=container.get("limits"),
                            ),
                        )
                        for container in containers
                    ],
                ),
            ),
        ),
    )
    return apps.create_namespaced_stateful_set(namespace, stateful_set)


def delete_deployment(apps: client.AppsV1Api, namespace: str, name: str) -> None:
    """Delete a deployment and wait for full removal before returning."""
    try:
        apps.delete_namespaced_deployment(name, namespace)
    except ApiException as exc:
        if exc.status == 404:
            return
        raise RuntimeError(f"failed to delete deployment {namespace}/{name}: {exc}") from exc
    deadline = time.time() + 30
    last_observed = None
    while time.time() < deadline:
        try:
            last_observed = apps.read_namespaced_deployment(name, namespace)
            time.sleep(1)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise RuntimeError(f"failed while waiting for deployment {namespace}/{name} removal: {exc}") from exc
    if last_observed is not None:
        status = last_observed.status
        raise RuntimeError(
            "timed out waiting for deployment "
            f"{namespace}/{name} to be removed; "
            f"observed phase={getattr(status, 'phase', None)!r}, "
            f"replicas={getattr(status, 'replicas', None)!r}, "
            f"available_replicas={getattr(status, 'available_replicas', None)!r}"
        )
    raise RuntimeError(f"timed out waiting for deployment {namespace}/{name} to be removed")


def delete_stateful_set(
    apps: client.AppsV1Api,
    core: client.CoreV1Api,
    namespace: str,
    name: str,
) -> None:
    """Delete a StatefulSet and wait for full removal before returning."""
    stateful_set = None
    try:
        stateful_set = apps.read_namespaced_stateful_set(name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise RuntimeError(f"failed to read statefulset {namespace}/{name}: {exc}") from exc
    try:
        apps.delete_namespaced_stateful_set(name, namespace)
    except ApiException as exc:
        if exc.status == 404:
            return
        raise RuntimeError(f"failed to delete statefulset {namespace}/{name}: {exc}") from exc

    deadline = time.time() + 30
    last_observed = None
    while time.time() < deadline:
        try:
            last_observed = apps.read_namespaced_stateful_set(name, namespace)
            time.sleep(1)
        except ApiException as exc:
            if exc.status == 404:
                break
            raise RuntimeError(
                f"failed while waiting for statefulset {namespace}/{name} removal: {exc}"
            ) from exc
    else:
        if last_observed is not None:
            status = last_observed.status
            raise RuntimeError(
                "timed out waiting for statefulset "
                f"{namespace}/{name} to be removed; "
                f"replicas={getattr(status, 'replicas', None)!r}, "
                f"ready_replicas={getattr(status, 'ready_replicas', None)!r}, "
                f"current_replicas={getattr(status, 'current_replicas', None)!r}"
            )
        raise RuntimeError(f"timed out waiting for statefulset {namespace}/{name} to be removed")

    if stateful_set and stateful_set.spec and stateful_set.spec.volume_claim_templates:
        replicas = (
            stateful_set.spec.replicas
            or getattr(stateful_set.status, "replicas", None)
            or 1
        )
        for template in stateful_set.spec.volume_claim_templates:
            claim_name = template.metadata.name
            if not claim_name:
                continue
            for ordinal in range(replicas):
                pvc_name = f"{claim_name}-{name}-{ordinal}"
                try:
                    core.delete_namespaced_persistent_volume_claim(pvc_name, namespace)
                except ApiException as exc:
                    if exc.status != 404:
                        raise RuntimeError(
                            f"failed to delete pvc {namespace}/{pvc_name}: {exc}"
                        ) from exc
                deadline = time.time() + 30
                while time.time() < deadline:
                    try:
                        core.read_namespaced_persistent_volume_claim(pvc_name, namespace)
                        time.sleep(1)
                    except ApiException as exc:
                        if exc.status == 404:
                            break
                        raise RuntimeError(
                            f"failed while waiting for pvc {namespace}/{pvc_name} removal: {exc}"
                        ) from exc
                else:
                    raise RuntimeError(
                        f"timed out waiting for pvc {namespace}/{pvc_name} to be removed"
                    )

    return


def delete_hpa(namespace: str, name: str) -> None:
    """Delete a HorizontalPodAutoscaler and block until it is fully gone (404).

    This mirrors ``delete_deployment`` so callers do not reimplement the
    async-deletion polling themselves, which would risk AlreadyExists races when
    immediately recreating an object with the same name.
    """
    hpa_api = client.AutoscalingV2Api()
    try:
        hpa_api.delete_namespaced_horizontal_pod_autoscaler(name, namespace)
    except ApiException as exc:
        if exc.status == 404:
            return
        raise RuntimeError(f"failed to delete HPA {namespace}/{name}: {exc}") from exc
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            hpa_api.read_namespaced_horizontal_pod_autoscaler(name, namespace)
            time.sleep(1)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise RuntimeError(
                f"failed while waiting for HPA {namespace}/{name} removal: {exc}"
            ) from exc
    raise RuntimeError(f"timed out waiting for HPA {namespace}/{name} to be removed")


def delete_custom_object(
    custom_objects: client.CustomObjectsApi,
    group: str,
    version: str,
    namespace: str,
    plural: str,
    name: str,
    timeout: int = 30,
) -> None:
    """Delete a namespaced custom object and wait until it is fully gone."""
    try:
        custom_objects.delete_namespaced_custom_object(group, version, namespace, plural, name)
    except ApiException as exc:
        if exc.status == 404:
            return
        raise RuntimeError(
            f"failed to delete custom object {group}/{version}/{namespace}/{plural}/{name}: {exc}"
        ) from exc

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            custom_objects.get_namespaced_custom_object(group, version, namespace, plural, name)
            time.sleep(1)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise RuntimeError(
                f"failed while waiting for custom object {group}/{version}/{namespace}/{plural}/{name} removal: {exc}"
            ) from exc
    raise RuntimeError(
        f"timed out waiting for custom object {group}/{version}/{namespace}/{plural}/{name} to be removed"
    )


def get_deployment_resources(apps: client.AppsV1Api, namespace: str, name: str) -> dict:
    """Return {container_name: {requests: {}, limits: {}}} for all containers."""
    d = apps.read_namespaced_deployment(name, namespace)
    return {
        c.name: {
            "requests": dict(c.resources.requests or {}),
            "limits": dict(c.resources.limits or {}),
        }
        for c in d.spec.template.spec.containers
    }


def get_deployment(apps: client.AppsV1Api, namespace: str, name: str) -> client.V1Deployment:
    """Fetch a deployment."""
    return apps.read_namespaced_deployment(name, namespace)


def get_cronjob(batch: client.BatchV1Api, namespace: str, name: str) -> client.V1CronJob:
    """Fetch a CronJob."""
    return batch.read_namespaced_cron_job(name, namespace)


def wait_for_deployment_ready(
    apps: client.AppsV1Api, namespace: str, name: str, min_replicas: int = 1
) -> None:
    """Wait until a Deployment reports the desired number of ready and updated replicas."""

    def ready():
        deployment = get_deployment(apps, namespace, name)
        status = deployment.status
        if status is None:
            return False
        return (status.ready_replicas or 0) >= min_replicas and (status.updated_replicas or 0) >= min_replicas

    wait_for(ready, timeout=180, message=f"deployment {namespace}/{name} readiness")


def get_stateful_set(apps: client.AppsV1Api, namespace: str, name: str) -> client.V1StatefulSet:
    """Fetch a StatefulSet."""
    return apps.read_namespaced_stateful_set(name, namespace)


def wait_for_stateful_set_ready(
    apps: client.AppsV1Api, namespace: str, name: str, min_replicas: int = 1
) -> None:
    """Wait until a StatefulSet reports the desired number of ready replicas."""
    wait_for(
        lambda: (
            (stateful_set := get_stateful_set(apps, namespace, name))
            and (stateful_set.status.ready_replicas or 0) >= min_replicas
        ),
        timeout=180,
        message=f"statefulset {namespace}/{name} readiness",
    )


def get_deployment_pod(
    core: client.CoreV1Api,
    namespace: str,
    deployment_name: str,
    label_selector: str | None = None,
):
    """Return the single pod created for a deployment-style test workload."""
    label_selector = label_selector or f"app={deployment_name}"
    pods = core.list_namespaced_pod(
        namespace,
        label_selector=label_selector,
    ).items
    if not pods:
        raise RuntimeError(f"no pod found for deployment {deployment_name}")
    active_pods = [pod for pod in pods if not pod.metadata.deletion_timestamp]
    candidates = active_pods or pods
    return max(
        candidates,
        key=lambda pod: (
            pod.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc),
            pod.metadata.name,
        ),
    )


def get_stateful_set_pod(core: client.CoreV1Api, namespace: str, stateful_set_name: str):
    """Return the current pod created for a single-replica StatefulSet test workload."""
    pods = core.list_namespaced_pod(
        namespace,
        label_selector=f"statefulset.kubernetes.io/pod-name={stateful_set_name}-0",
    ).items
    if not pods:
        raise RuntimeError(f"no pod found for statefulset {stateful_set_name}")
    active_pods = [pod for pod in pods if not pod.metadata.deletion_timestamp]
    candidates = active_pods or pods
    return max(
        candidates,
        key=lambda pod: (
            pod.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc),
            pod.metadata.name,
        ),
    )


def get_pod_resources(core: client.CoreV1Api, namespace: str, pod_name: str) -> dict:
    """Return {container_name: {requests: {}, limits: {}}} for a pod."""
    pod = core.read_namespaced_pod(pod_name, namespace)
    return {
        c.name: {
            "requests": dict((c.resources.requests or {})),
            "limits": dict((c.resources.limits or {})),
        }
        for c in pod.spec.containers
    }


def pod_is_ready(pod: client.V1Pod) -> bool:
    """Return True when the pod has a Ready condition."""
    return any(
        condition.type == "Ready" and condition.status == "True"
        for condition in (pod.status.conditions or [])
    )


# ---------------------------------------------------------------------------
# CRD manifest builders
# ---------------------------------------------------------------------------


def automation_strategy_manifest(
    name: str,
    namespace: str = None,
    cpu_downsize: bool = True,
    cpu_upsize: bool = True,
    mem_downsize: bool = True,
    mem_upsize: bool = True,
) -> dict:
    kind = "AutomationStrategy" if namespace else "ClusterAutomationStrategy"
    meta: dict = {"name": name}
    if namespace:
        meta["namespace"] = namespace
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": kind,
        "metadata": meta,
        "spec": {
            "enablement": {
                "cpu": {"requests": {"downsize": cpu_downsize, "upsize": cpu_upsize}},
                "memory": {"requests": {"downsize": mem_downsize, "upsize": mem_upsize}},
            }
        },
    }


def static_policy_manifest(
    name: str,
    namespace: str,
    strategy_name: str,
    strategy_namespace: str = None,
    label_selector_app: str | None = None,
    cpu_request: str = None,
    mem_request: str = None,
    cpu_limit: str = None,
    mem_limit: str = None,
    weight: int = 0,
) -> dict:
    containers: dict[str, Any] = {}
    container_resources = _container_resources(cpu_request, mem_request, cpu_limit, mem_limit)
    if container_resources:
        containers["*"] = container_resources

    strategy_ref: dict = {"name": strategy_name}
    if strategy_namespace:
        strategy_ref["namespace"] = strategy_namespace

    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "StaticPolicy",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "automationStrategyRef": strategy_ref,
            "weight": weight,
            **(
                {"scope": {"labelSelector": {"matchLabels": {"app": label_selector_app}}}}
                if label_selector_app
                else {}
            ),
            **({"resources": {"containers": containers}} if containers else {}),
        },
    }


def cluster_static_policy_manifest(
    name: str,
    strategy_name: str,
    label_selector_app: str | None = None,
    cpu_request: str = None,
    mem_request: str = None,
    cpu_limit: str = None,
    mem_limit: str = None,
    namespace_operator: str = "In",
    namespace_values: list = None,
    weight: int = 0,
) -> dict:
    containers: dict[str, Any] = {}
    container_resources = _container_resources(cpu_request, mem_request, cpu_limit, mem_limit)
    if container_resources:
        containers["*"] = container_resources

    scope: dict[str, Any] = {
        "namespaceSelector": {
            "operator": namespace_operator,
            "values": namespace_values or [],
        }
    }
    if label_selector_app:
        scope["labelSelector"] = {"matchLabels": {"app": label_selector_app}}

    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "ClusterStaticPolicy",
        "metadata": {"name": name},
        "spec": {
            "automationStrategyRef": {"name": strategy_name},
            "weight": weight,
            "scope": scope,
            **({"resources": {"containers": containers}} if containers else {}),
        },
    }


def _container_resources(
    cpu_request: str = None,
    mem_request: str = None,
    cpu_limit: str = None,
    mem_limit: str = None,
) -> dict[str, Any] | None:
    if not (cpu_request or mem_request or cpu_limit or mem_limit):
        return None

    container_resources: dict[str, Any] = {}

    requests: dict[str, str] = {}
    if cpu_request:
        requests["cpu"] = cpu_request
    if mem_request:
        requests["memory"] = mem_request
    if requests:
        container_resources["requests"] = requests

    limits: dict[str, str] = {}
    if cpu_limit:
        limits["cpu"] = cpu_limit
    if mem_limit:
        limits["memory"] = mem_limit
    if limits:
        container_resources["limits"] = limits

    return container_resources


def proactive_policy_manifest(
    name: str,
    namespace: str,
    strategy_name: str,
    max_analysis_age_days: int = 5,
) -> dict:
    # Note: ProactivePolicy.spec.automationStrategyRef only supports `name` (no namespace field)
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "ProactivePolicy",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "automationStrategyRef": {"name": strategy_name},
            "safetyChecks": {"maxAnalysisAgeDays": max_analysis_age_days},
        },
    }


def rollback_policy_manifest(
    name: str,
    namespace: str,
    label_selector_app: str | None = None,
    rollback_target: str = "manifest",
    monitoring_period: str = "1m",
    adoption_threshold_percent: int = 75,
    weight: int = 0,
    backoff: dict[str, Any] | None = None,
) -> dict:
    scope: dict[str, Any] = {}
    if label_selector_app:
        scope["labelSelector"] = {"matchLabels": {"app": label_selector_app}}

    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "RollbackPolicy",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "weight": weight,
            "adoptionThresholdPercent": adoption_threshold_percent,
            "rollbackTarget": rollback_target,
            "monitoringPeriod": monitoring_period,
            **({"backoff": backoff} if backoff else {}),
            **({"scope": scope} if scope else {}),
        },
    }

# ---------------------------------------------------------------------------
# StrimziPodSet helpers
# ---------------------------------------------------------------------------

STRIMZI_GROUP = "core.strimzi.io"
STRIMZI_VERSION = "v1beta2"
STRIMZI_VERSIONS = ("v1", "v1beta2")
STRIMZI_PLURAL = "strimzipodsets"
STRIMZI_KIND = "StrimziPodSet"


def _strimzipodset_labels(name: str) -> dict[str, str]:
    return {
        "app": name,
        "strimzi.io/cluster": name,
        "strimzi.io/kind": STRIMZI_KIND,
        "strimzi.io/name": name,
    }


def _strimzipodset_owner_reference(strimzipodset: dict) -> dict[str, Any]:
    metadata = strimzipodset.get("metadata", {})
    return {
        "apiVersion": strimzipodset.get("apiVersion", f"{STRIMZI_GROUP}/{STRIMZI_VERSION}"),
        "kind": strimzipodset.get("kind", STRIMZI_KIND),
        "name": metadata["name"],
        "uid": metadata["uid"],
        "controller": True,
        "blockOwnerDeletion": True,
    }


def create_strimzipodset(
    custom_objects: client.CustomObjectsApi,
    namespace: str,
    name: str,
    replicas: int = 1,
    cpu_request: str = "100m",
    mem_request: str = "128Mi",
    cpu_limit: str = "200m",
    mem_limit: str = "256Mi",
    containers: list[dict] | None = None,
    version: str = STRIMZI_VERSION,
    core: client.CoreV1Api | None = None,
    create_owned_pods: bool = False,
) -> dict:
    """Create a StrimziPodSet resource for testing."""
    group = STRIMZI_GROUP
    plural = STRIMZI_PLURAL

    labels = _strimzipodset_labels(name)

    if containers is None:
        containers = [
            {
                "name": "app",
                "image": "busybox:latest",
                "command": ["sh", "-c", "sleep 3600"],
                "resources": {
                    "requests": {"cpu": cpu_request, "memory": mem_request},
                    "limits": {"cpu": cpu_limit, "memory": mem_limit},
                },
            }
        ]

    pods = []
    for i in range(replicas):
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": f"{name}-{i}",
                "labels": labels,
            },
            "spec": {
                "containers": containers,
            },
        }
        pods.append(pod)

    strimzipodset = {
        "apiVersion": f"{group}/{version}",
        "kind": STRIMZI_KIND,
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": labels,
        },
        "spec": {
            "selector": {"matchLabels": labels},
            "pods": pods,
        },
    }

    created = custom_objects.create_namespaced_custom_object(
        group=group,
        version=version,
        namespace=namespace,
        plural=plural,
        body=strimzipodset,
    )

    if create_owned_pods:
        if core is None:
            raise ValueError("core client is required when create_owned_pods is True")

        owner_reference = _strimzipodset_owner_reference(created)
        for pod in created.get("spec", {}).get("pods", []):
            pod_body = deepcopy(pod)
            pod_name = pod_body.get("metadata", {}).get("name")
            if not pod_name:
                raise RuntimeError("StrimziPodSet pod is missing a name")

            pod_metadata = deepcopy(pod_body.get("metadata", {}))
            pod_metadata["name"] = pod_name
            pod_metadata["namespace"] = namespace
            pod_metadata["labels"] = labels
            pod_metadata["ownerReferences"] = [owner_reference]
            pod_body["metadata"] = pod_metadata

            pod_spec = deepcopy(pod_body.get("spec", {}))
            pod_body["spec"] = pod_spec
            pod_body["apiVersion"] = "v1"
            pod_body["kind"] = "Pod"

            core.create_namespaced_pod(namespace, pod_body)

            wait_for(
                lambda pod_name=pod_name: pod_is_ready(core.read_namespaced_pod(pod_name, namespace)),
                timeout=120,
                message=f"StrimziPodSet pod {namespace}/{pod_name} readiness",
            )

    return created


def get_strimzipodset(
    custom_objects: client.CustomObjectsApi,
    namespace: str,
    name: str,
    version: str = STRIMZI_VERSION,
) -> dict:
    """Get a StrimziPodSet resource."""
    group = STRIMZI_GROUP
    plural = STRIMZI_PLURAL

    return custom_objects.get_namespaced_custom_object(
        group=group,
        version=version,
        namespace=namespace,
        plural=plural,
        name=name,
    )


def delete_strimzipodset(
    custom_objects: client.CustomObjectsApi,
    namespace: str,
    name: str,
    version: str = STRIMZI_VERSION,
) -> None:
    """Delete a StrimziPodSet and wait for it to be fully removed."""
    group = STRIMZI_GROUP
    plural = STRIMZI_PLURAL

    try:
        custom_objects.delete_namespaced_custom_object(
            group=group,
            version=version,
            namespace=namespace,
            plural=plural,
            name=name,
        )
    except ApiException as exc:
        if exc.status == 404:
            return
        raise RuntimeError(f"failed to delete StrimziPodSet {namespace}/{name}: {exc}") from exc

    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            custom_objects.get_namespaced_custom_object(
                group=group,
                version=version,
                namespace=namespace,
                plural=plural,
                name=name,
            )
            time.sleep(1)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise RuntimeError(
                f"failed while waiting for StrimziPodSet {namespace}/{name} removal: {exc}"
            ) from exc
    raise RuntimeError(f"timed out waiting for StrimziPodSet {namespace}/{name} to be removed")


def get_strimzipodset_resources(
    custom_objects: client.CustomObjectsApi,
    namespace: str,
    name: str,
    version: str = STRIMZI_VERSION,
) -> dict:
    """Return {container_name: {requests: {}, limits: {}}} for all containers in the first pod."""
    sps = get_strimzipodset(custom_objects, namespace, name, version=version)
    pods = sps.get("spec", {}).get("pods", [])
    if not pods:
        return {}

    first_pod = pods[0]
    containers = first_pod.get("spec", {}).get("containers", [])

    return {
        c["name"]: {
            "requests": dict(c.get("resources", {}).get("requests", {})),
            "limits": dict(c.get("resources", {}).get("limits", {})),
        }
        for c in containers
    }


def get_strimzipodset_pod(
    core: client.CoreV1Api,
    namespace: str,
    name: str,
) -> client.V1Pod:
    """Return the newest live pod belonging to a StrimziPodSet."""
    pods = core.list_namespaced_pod(namespace, label_selector=f"app={name}").items
    if not pods:
        raise RuntimeError(f"no pod found for StrimziPodSet {namespace}/{name}")

    live_pods = [pod for pod in pods if pod.metadata.deletion_timestamp is None]
    candidates = live_pods or pods
    return max(
        candidates,
        key=lambda pod: (
            pod.metadata.creation_timestamp or datetime.min.replace(tzinfo=timezone.utc),
            pod.metadata.name,
        ),
    )
