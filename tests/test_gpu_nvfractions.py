"""Opt-in real-GPU runtime gate, never run against the GPU suite's fake shim.

Use an isolated GPU node with KAI 0.19.0 and GPU Fractioning 0.1.9 ready.
Burst binding requires the admission fix from kai-scheduler/api PR #28:

    NVFRACTIONS_GPU_NODE=<node> pytest -s tests/test_gpu_nvfractions.py \\
        --skip-kind-bootstrap --kube-context <context>

For the SM-sharing CUDA smoke test, use an MPS-ready SM-sharing GPU pool:

    NVFRACTIONS_GPU_NODE=<node> NVFRACTIONS_SM_SHARING_TEST=1 \\
        pytest -s tests/test_gpu_nvfractions.py -k sm_sharing \\
        --skip-kind-bootstrap --kube-context <context>

This checks admission and real CUDA execution, not compute fairness or isolation.

Put a server-compatible kubectl on PATH. The test creates two fractional Pods,
consumes a neighbor's guarantee, checks CUDA enforcement and starts real vLLM.
It does not install components, change readiness, or deploy the branch controller.
The small public model requires Hugging Face access unless already cached.

Also set NVFRACTIONS_CONTROLLER_TEST=1 and select -k controller to test a running
branch controller and its CRDs. Each controller test owns a fresh namespace.
Leave this unset when the controller is paused for the upstream runtime tests.
"""

import json
import os
import shlex
import textwrap
import time
import uuid

import pytest
from kubernetes.utils.quantity import parse_quantity

from helpers import (
    ROLLBACK_STATE_ANNOTATION,
    apply_manifest,
    automation_strategy_manifest,
    kubectl,
    rollback_policy_manifest,
    static_policy_manifest,
    wait_for,
)


pytestmark = [
    pytest.mark.gpu_suite,
    pytest.mark.skipif(
        not os.environ.get("NVFRACTIONS_GPU_NODE"),
        reason="set NVFRACTIONS_GPU_NODE to opt into isolated real-GPU measurements",
    ),
]

IMAGE = "vllm/vllm-openai:v0.19.0"
MODEL = "Qwen/Qwen2.5-0.5B-Instruct"
REQUEST = 0.4
BUFFER_MULTIPLIER = 0.9
MIB = 1024**2

PROBE = textwrap.dedent("""
    import ctypes, glob, json, os
    import torch, vllm
    from types import SimpleNamespace
    from vllm.utils.mem_utils import MemorySnapshot
    from vllm.v1.worker.utils import request_memory

    cuda = ctypes.CDLL(glob.glob(
        '/usr/local/lib/python*/dist-packages/nvidia/cuda_runtime/lib/libcudart.so*'
    )[0])
    free, total = ctypes.c_size_t(), ctypes.c_size_t()
    assert cuda.cudaMemGetInfo(ctypes.byref(free), ctypes.byref(total)) == 0
    snapshot = MemorySnapshot()
    utilization = float(os.environ['PROBE_UTILIZATION'])
    budget = request_memory(snapshot, SimpleNamespace(gpu_memory_utilization=utilization))
    ptr = ctypes.c_void_p()
    limit = int(os.environ['NVIDIA_GPU_MEMORY_LIMIT']) * 1024**2
    allocation_code = cuda.cudaMalloc(ctypes.byref(ptr), ctypes.c_size_t(limit + 1024**2))
    if allocation_code == 0:
        cuda.cudaFree(ptr)
    print(json.dumps({
        'cuda_free': free.value, 'cuda_total': total.value,
        'torch_total': torch.cuda.get_device_properties(0).total_memory,
        'torch_mem_get_info': torch.cuda.mem_get_info(),
        'vllm_total': snapshot.total_memory, 'vllm_budget': budget,
        'over_limit_cuda_malloc_code': allocation_code,
        'torch': torch.__version__, 'cuda': torch.version.cuda,
        'vllm': vllm.__version__,
        'injected_request_mib': os.environ['NVIDIA_GPU_MEMORY_REQUEST'],
        'injected_limit_mib': os.environ['NVIDIA_GPU_MEMORY_LIMIT'],
        'ld_preload': os.environ.get('LD_PRELOAD', ''),
    }), flush=True)
""")

CONTENDER = textwrap.dedent("""
    import json, os, time, torch
    request = int(os.environ['NVIDIA_GPU_MEMORY_REQUEST']) * 1024**2
    held = torch.empty(int(request * 0.9), dtype=torch.uint8, device='cuda')
    held.fill_(1)
    torch.cuda.synchronize()
    with open('/tmp/holding.json', 'w') as output:
        json.dump({'held_bytes': held.numel(), 'request_bytes': request}, output)
    time.sleep(3600)
""")


def _json(context, *args):
    return json.loads(kubectl(*args, "-o", "json", context=context))


def _exec(context, namespace, pod, *command):
    return kubectl("exec", "-n", namespace, pod, "--", *command, context=context)


def _create_pod(context, namespace, name, node, command, limit=None, compute_mode=None):
    annotations = {"gpu-fraction": str(REQUEST)}
    if compute_mode:
        annotations["nvidia.com/container.app.gpu-compute.mode"] = compute_mode
    if limit is not None:
        annotations["gpu-fraction.limit"] = str(limit)
    manifest = {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {
            "name": name, "namespace": namespace,
            "labels": {"kai.scheduler/queue": "kubex-unlimited-gpu-queue"},
            "annotations": annotations,
        },
        "spec": {
            "schedulerName": "kai-scheduler", "runtimeClassName": "nvidia",
            "nodeSelector": {"kubernetes.io/hostname": node},
            "restartPolicy": "Never",
            "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}],
            "containers": [{
                "name": "app", "image": IMAGE, "command": command,
                "resources": {"requests": {"cpu": "100m", "memory": "1Gi"}},
            }],
        },
    }
    kubectl("create", "-f", "-", input=json.dumps(manifest), context=context)

    def ready():
        pod = _json(context, "get", "pod", name, "-n", namespace)
        events = _json(
            context, "get", "events", "-n", namespace,
            "--field-selector", f"involvedObject.uid={pod['metadata']['uid']}",
        )["items"]
        errors = [e["message"] for e in events if e.get("reason") == "BindingError"]
        if errors:
            pytest.fail("Upstream KAI binding failed: " + errors[-1])
        if pod.get("status", {}).get("phase") == "Failed":
            pytest.fail(kubectl("logs", "-n", namespace, name, context=context))
        return any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in pod.get("status", {}).get("conditions", [])
        )

    wait_for(ready, timeout=240, message=f"real-GPU Pod {name} ready")


@pytest.mark.skipif(
    os.environ.get("NVFRACTIONS_SM_SHARING_TEST") != "1",
    reason="set NVFRACTIONS_SM_SHARING_TEST=1 on an MPS-ready SM-sharing GPU pool",
)
def test_nvfractions_sm_sharing_cuda(kube_context, test_namespace):
    """Exercise real CUDA under SM sharing, independently of memory burst tests."""
    name = "nvfractions-sm-sharing"
    try:
        _create_pod(
            kube_context, test_namespace, name, os.environ["NVFRACTIONS_GPU_NODE"],
            ["sleep", "infinity"], compute_mode="sm-sharing",
        )
        pod = _json(kube_context, "get", "pod", name, "-n", test_namespace)
        assert pod["metadata"]["annotations"]["nvidia.com/container.app.gpu-compute.mode"] == "sm-sharing"
        output = _exec(
            kube_context, test_namespace, name, "python3", "-c",
            "import torch; x = torch.ones(1024, device='cuda'); "
            "assert (x @ x).item() == 1024; torch.cuda.synchronize(); "
            "print('sm-sharing CUDA passed')",
        )
        assert "sm-sharing CUDA passed" in output
    finally:
        kubectl("delete", "pod", name, "-n", test_namespace,
                "--ignore-not-found", "--wait=true", context=kube_context)


@pytest.mark.parametrize("limit", [None, 0.7], ids=["fixed", "burst"])
def test_nvfractions_vllm_guaranteed_budget(kube_context, test_namespace, limit):
    node_name = os.environ["NVFRACTIONS_GPU_NODE"]
    node = _json(kube_context, "get", "node", node_name)
    assert any(
        c["type"] == "gpu-fractioning.nvidia.com/Ready" and c["status"] == "True"
        for c in node["status"]["conditions"]
    ), "Require actual GPU Fractioning node readiness, not just Config Ready"
    config = _json(kube_context, "get", "gpufractioningconfig", "default")
    assert config["status"]["observedGeneration"] == config["metadata"]["generation"]
    assert any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in config["status"]["conditions"]
    )
    labels = node["metadata"]["labels"]
    assert int(labels["nvidia.com/cuda.driver-version.major"]) >= 615
    assert labels["nvidia.com/gpu.sharing-strategy"] == "none"
    assert node["status"]["allocatable"]["nvidia.com/gpu"] == "1"
    physical = int(labels["nvidia.com/gpu.memory"]) * MIB
    print("GPU stack", json.dumps({
        "driver": labels["nvidia.com/cuda.driver-version.full"],
        "product": labels["nvidia.com/gpu.product"], "physical_bytes": physical,
        "runtime": node["status"]["nodeInfo"]["containerRuntimeVersion"],
        "fractioning": config["metadata"].get("labels", {}).get("app.kubernetes.io/version"),
    }))

    target, neighbor = "nvfractions-target", "nvfractions-neighbor"
    utilization = REQUEST / (limit or REQUEST) * BUFFER_MULTIPLIER
    try:
        _create_pod(kube_context, test_namespace, target, node_name, ["sleep", "infinity"], limit)
        annotations = _json(
            kube_context, "get", "pod", target, "-n", test_namespace,
        )["metadata"]["annotations"]
        request_bytes = int(parse_quantity(annotations["nvidia.com/container.app.gpu-memory.request"]))
        limit_bytes = int(parse_quantity(annotations.get(
            "nvidia.com/container.app.gpu-memory.limit", str(request_bytes),
        )))
        assert abs(request_bytes - physical * REQUEST) <= MIB
        assert abs(limit_bytes - physical * (limit or REQUEST)) <= MIB
        assert "nvidia.com/container.app.gpus.devices" in annotations

        for contended in (False, True):
            if contended:
                _create_pod(kube_context, test_namespace, neighbor, node_name, ["python3", "-c", CONTENDER])
                wait_for(
                    lambda: "held_bytes" in _exec(
                        kube_context, test_namespace, neighbor, "sh", "-c",
                        "cat /tmp/holding.json 2>/dev/null || true",
                    ), timeout=120, message="neighbor to hold its guaranteed GPU memory",
                )
                held = json.loads(_exec(kube_context, test_namespace, neighbor, "cat", "/tmp/holding.json"))
                assert held["held_bytes"] >= request_bytes * 0.89
            measurement = json.loads(_exec(
                kube_context, test_namespace, target, "env", f"PROBE_UTILIZATION={utilization}",
                "python3", "-c", PROBE,
            ).splitlines()[-1])
            print("contended" if contended else "idle", json.dumps(measurement))
            assert measurement["vllm"] == "0.19.0"
            assert not measurement["ld_preload"], "HAMi must not contaminate this lane"
            assert int(measurement["injected_request_mib"]) * MIB == request_bytes
            assert int(measurement["injected_limit_mib"]) * MIB == limit_bytes
            for field in ("cuda_total", "torch_total", "vllm_total"):
                assert abs(measurement[field] - limit_bytes) <= MIB, (field, measurement)
            assert abs(measurement["vllm_budget"] - request_bytes * BUFFER_MULTIPLIER) <= 2 * MIB
            # cudaErrorMemoryAllocation, not an assumed process termination outcome.
            assert measurement["over_limit_cuda_malloc_code"] == 2

        _serve(kube_context, test_namespace, target, utilization)
    finally:
        for name in (target, neighbor):
            kubectl("delete", "pod", name, "-n", test_namespace, "--ignore-not-found", "--wait=true", context=kube_context)


controller_only = pytest.mark.skipif(
    os.environ.get("NVFRACTIONS_CONTROLLER_TEST") != "1",
    reason="set NVFRACTIONS_CONTROLLER_TEST=1 with branch controller and CRDs deployed",
)


@pytest.fixture
def nvfractions_controller(kube_context):
    namespace = "nvfractions-controller-" + uuid.uuid4().hex[:8]
    node_name = os.environ["NVFRACTIONS_GPU_NODE"]
    node = _json(kube_context, "get", "node", node_name)
    assert any(
        c["type"] == "gpu-fractioning.nvidia.com/Ready" and c["status"] == "True"
        for c in node["status"]["conditions"]
    ), "Require actual GPU Fractioning node readiness"
    assert node["metadata"]["labels"]["nvidia.com/gpu.sharing-strategy"] == "none"
    assert node["status"]["allocatable"]["nvidia.com/gpu"] == "1"
    physical = int(node["metadata"]["labels"]["nvidia.com/gpu.memory"]) * MIB
    config = _json(kube_context, "get", "gpufractioningconfig", "default")
    assert config["status"]["observedGeneration"] == config["metadata"]["generation"]
    assert any(c["type"] == "Ready" and c["status"] == "True" for c in config["status"]["conditions"])
    kubectl("create", "namespace", namespace, context=kube_context)
    try:
        strategy = automation_strategy_manifest("nvfractions", namespace)
        strategy["spec"].update({
            "kai": {"gpuSharingMode": "NvFractions", "vllm": {"gpuMemoryUtilizationBufferPercent": 10}},
            "inPlaceResize": {"enabled": False},
            "podEviction": {"enabled": True, "retryPodDisruptionBudget": True},
            "safetyChecks": {"minReadyDuration": "0s", "resizeRetryInterval": "5s"},
        })
        strategy["spec"]["enablement"].update({
            "overrideScheduler": "kai",
            "gpu": {usage: {
                "upsize": True, "downsize": True, "setFromUnspecified": True,
                "ceiling": "0.99999",
            } for usage in ("requests", "limits")},
        })
        apply_manifest(strategy, kube_context)
        apply_manifest({
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": "target", "namespace": namespace, "labels": {"app": "target"}},
            "spec": {
                "replicas": 1, "selector": {"matchLabels": {"app": "target"}},
                "template": {
                    "metadata": {
                        "labels": {"app": "target", "app.kubernetes.io/name": "vllm",
                                   "kai.scheduler/queue": "kubex-unlimited-gpu-queue"},
                        "annotations": {"gpu-fraction": "0.3", "gpu-fraction.limit": "0.6"},
                    },
                    "spec": {
                        "schedulerName": "kai-scheduler", "runtimeClassName": "nvidia",
                        "nodeSelector": {"kubernetes.io/hostname": node_name},
                        "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}],
                        "containers": [{
                            "name": "app", "image": IMAGE,
                            # Ignore admission-appended arguments, then launch real vLLM explicitly.
                            "command": ["sh", "-c", "exec sleep infinity"],
                            "args": ["--gpu-memory-utilization=0.1"],
                            "resources": {"requests": {"cpu": "100m", "memory": "1Gi"}},
                        }],
                    },
                },
            },
        }, kube_context)
        yield kube_context, namespace, physical
    finally:
        kubectl("delete", "namespace", namespace, "--wait=true", "--timeout=180s", context=kube_context)


def _controller_pod(context, namespace, request, limit, excluded=(), ready=True):
    found = []

    def matches():
        for pod in _json(context, "get", "pods", "-n", namespace, "-l", "app=target")["items"]:
            meta = pod["metadata"]
            annotations = meta.get("annotations", {})
            if meta.get("deletionTimestamp") or meta["uid"] in excluded:
                continue
            if parse_quantity(annotations.get("gpu-fraction", "0")) != parse_quantity(str(request)):
                continue
            effective_limit = annotations.get(
                "kai.scheduler/container.app.gpu-memory.portion.limit",
                annotations.get("gpu-fraction.limit", annotations.get("gpu-fraction", "0")),
            )
            if parse_quantity(effective_limit) != parse_quantity(str(limit)):
                continue
            if ready and not any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in pod.get("status", {}).get("conditions", [])
            ):
                continue
            found.append(pod)
            return True
        return False

    wait_for(matches, timeout=300, message=f"replacement with GPU pair {request}/{limit}, ready={ready}")
    return found[-1]


def _controller_policy(context, namespace, requests=None, limits=None):
    policy = static_policy_manifest("target", namespace, "nvfractions", label_selector_app="target", weight=100)
    policy["spec"]["resources"] = {"containers": {"app": {
        **({"requests": requests} if requests else {}),
        **({"limits": limits} if limits else {}),
    }}}
    apply_manifest(policy, context)


def _controller_runtime(context, namespace, pod, physical, request, limit):
    annotations = pod["metadata"]["annotations"]
    container = pod["spec"]["containers"][0]
    for usage in ("requests", "limits"):
        assert "gpu" not in container["resources"].get(usage, {})
        assert "nvidia.com/gpu" not in container["resources"].get(usage, {})
    request_bytes = int(parse_quantity(annotations["nvidia.com/container.app.gpu-memory.request"]))
    limit_bytes = int(parse_quantity(annotations.get("nvidia.com/container.app.gpu-memory.limit", str(request_bytes))))
    assert abs(request_bytes - physical * request) <= MIB
    assert abs(limit_bytes - physical * limit) <= MIB
    assert "nvidia.com/container.app.gpus.devices" in annotations
    args = container.get("args", [])
    selected = []
    for index, arg in enumerate(args):
        if arg.startswith("--gpu-memory-utilization="):
            selected.append(arg.split("=", 1)[1])
        elif arg == "--gpu-memory-utilization":
            selected.append(args[index + 1])
    assert len(selected) == 1, args
    utilization = float(selected[0])
    assert utilization == pytest.approx(request / limit * BUFFER_MULTIPLIER, abs=1e-8)
    measurement = json.loads(_exec(
        context, namespace, pod["metadata"]["name"], "env", f"PROBE_UTILIZATION={selected[0]}",
        "python3", "-c", PROBE,
    ).splitlines()[-1])
    print("controller runtime", pod["metadata"]["uid"], json.dumps(measurement))
    assert measurement["vllm"] == "0.19.0"
    assert not measurement["ld_preload"], "HAMi must not contaminate this lane"
    assert int(measurement["injected_request_mib"]) * MIB == request_bytes
    assert int(measurement["injected_limit_mib"]) * MIB == limit_bytes
    for field in ("cuda_total", "torch_total", "vllm_total"):
        assert abs(measurement[field] - limit_bytes) <= MIB, (field, measurement)
    assert abs(measurement["vllm_budget"] - request_bytes * BUFFER_MULTIPLIER) <= 2 * MIB
    assert measurement["over_limit_cuda_malloc_code"] == 2
    return selected[0]


def _serve(context, namespace, name, utilization):
    command = shlex.join([
        "vllm", "serve", MODEL, f"--gpu-memory-utilization={utilization}",
        "--dtype=half", "--max-model-len=512", "--max-num-seqs=1",
        "--max-num-batched-tokens=512", "--enforce-eager", "--port=8000",
    ])
    _exec(context, namespace, name, "sh", "-c", f"nohup {command} >/tmp/vllm.log 2>&1 </dev/null &")
    wait_for(
        lambda: "Application startup complete" in _exec(context, namespace, name, "cat", "/tmp/vllm.log"),
        timeout=600, message="real vLLM startup with measured GPU budget",
    )
    completion = _exec(context, namespace, name, "python3", "-c", textwrap.dedent(f"""
        import json, urllib.request
        request = urllib.request.Request('http://127.0.0.1:8000/v1/completions',
            data=json.dumps({{'model': {MODEL!r}, 'prompt': 'One plus one is',
                             'max_tokens': 8, 'temperature': 0}}).encode(),
            headers={{'Content-Type': 'application/json'}})
        print(urllib.request.urlopen(request, timeout=60).read().decode())
    """))
    assert json.loads(completion)["choices"]
    print("completion", completion)


def _assert_uid_stable(context, namespace, uid, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pods = _json(context, "get", "pods", "-n", namespace, "-l", "app=target")["items"]
        assert [p["metadata"]["uid"] for p in pods] == [uid], pods
        assert not pods[0]["metadata"].get("deletionTimestamp")
        time.sleep(2)


@controller_only
def test_nvfractions_controller_replacement_and_pdb(nvfractions_controller):
    context, namespace, physical = nvfractions_controller
    pod = _controller_pod(context, namespace, 0.3, 0.6)
    _controller_policy(context, namespace, requests={"gpu": "0.4"}, limits={"gpu": "0.7"})
    pod = _controller_pod(context, namespace, 0.4, 0.7, excluded={pod["metadata"]["uid"]})
    utilization = _controller_runtime(context, namespace, pod, physical, 0.4, 0.7)
    _serve(context, namespace, pod["metadata"]["name"], utilization)

    # Change only the limit, then only the request, keeping the other explicit.
    for requests, limits, request, limit in (
        ({"gpu": "0.4"}, {"gpu": "0.8"}, 0.4, 0.8),
        ({"gpu": "0.5"}, {"gpu": "0.8"}, 0.5, 0.8),
    ):
        _controller_policy(context, namespace, requests, limits)
        pod = _controller_pod(context, namespace, request, limit, excluded={pod["metadata"]["uid"]})
        _controller_runtime(context, namespace, pod, physical, request, limit)

    apply_manifest({
        "apiVersion": "policy/v1", "kind": "PodDisruptionBudget",
        "metadata": {"name": "closed", "namespace": namespace},
        "spec": {"maxUnavailable": 0, "selector": {"matchLabels": {"app": "target"}}},
    }, context)
    wait_for(
        lambda: _json(context, "get", "pdb", "closed", "-n", namespace).get("status", {}).get("currentHealthy", 0) == 1,
        timeout=60, message="PDB observes healthy target",
    )
    _controller_policy(context, namespace, requests={"gpu": "0.5"}, limits={"gpu": "0.7"})
    name, uid = pod["metadata"]["name"], pod["metadata"]["uid"]
    wait_for(
        lambda: any(
            namespace in line and name in line and "disruption budget" in line.lower()
            for line in kubectl(
                "logs", "deployment/kubex-automation-engine", "-n", "kubex", "-c", "manager",
                "--since=3m", context=context,
            ).splitlines()
        ),
        timeout=180, message="controller reports PDB-denied eviction",
    )
    _assert_uid_stable(context, namespace, uid)
    # Re-probe the old process contract. Metadata alone cannot prove enforcement.
    _controller_runtime(context, namespace, _json(context, "get", "pod", name, "-n", namespace), physical, 0.5, 0.8)
    kubectl("delete", "pdb", "closed", "-n", namespace, context=context)
    pod = _controller_pod(context, namespace, 0.5, 0.7, excluded={uid})
    _controller_runtime(context, namespace, pod, physical, 0.5, 0.7)
    for key in ("gpu-fraction.limit", "kai.scheduler/container.app.gpu-memory.portion.limit"):
        assert parse_quantity(pod["metadata"]["annotations"][key]) == parse_quantity("0.7")

    _controller_policy(context, namespace, requests={"gpu": "0.5"}, limits={"gpu": "0.5"})
    pod = _controller_pod(context, namespace, 0.5, 0.5, excluded={pod["metadata"]["uid"]})
    annotations = pod["metadata"]["annotations"]
    assert "gpu-fraction.limit" not in annotations
    assert "kai.scheduler/container.app.gpu-memory.portion.limit" not in annotations
    _controller_runtime(context, namespace, pod, physical, 0.5, 0.5)
    for _ in range(2):
        _controller_policy(context, namespace, requests={"gpu": "0.5"}, limits={"gpu": "0.5"})
        _assert_uid_stable(context, namespace, pod["metadata"]["uid"])


@controller_only
@pytest.mark.parametrize("blocked_usage", ["requests", "limits"])
def test_nvfractions_controller_atomic_pair_with_cpu_change(nvfractions_controller, blocked_usage):
    context, namespace, physical = nvfractions_controller
    initial = _controller_pod(context, namespace, 0.3, 0.6)
    strategy = _json(context, "get", "automationstrategy", "nvfractions", "-n", namespace)
    strategy["spec"]["enablement"]["gpu"][blocked_usage]["upsize"] = False
    apply_manifest(strategy, context)

    # Both GPU members would change. Blocking either must block the entire pair,
    # but must not prevent an unrelated CPU change and its replacement.
    _controller_policy(
        context, namespace, requests={"cpu": "90m", "gpu": "0.4"}, limits={"gpu": "0.7"},
    )
    pod = _controller_pod(context, namespace, 0.3, 0.6, excluded={initial["metadata"]["uid"]})
    assert parse_quantity(pod["spec"]["containers"][0]["resources"]["requests"]["cpu"]) == parse_quantity("90m")
    _assert_uid_stable(context, namespace, pod["metadata"]["uid"])

    # The disabled member is now unchanged but still explicit. It must not block
    # the other member's enabled upsize.
    request, limit = (0.3, 0.7) if blocked_usage == "requests" else (0.4, 0.6)
    _controller_policy(
        context, namespace, requests={"cpu": "90m", "gpu": str(request)}, limits={"gpu": str(limit)},
    )
    pod = _controller_pod(context, namespace, request, limit, excluded={pod["metadata"]["uid"]})
    _controller_runtime(context, namespace, pod, physical, request, limit)


@controller_only
def test_nvfractions_controller_rollback_restores_pair(nvfractions_controller):
    context, namespace, physical = nvfractions_controller
    initial = _controller_pod(context, namespace, 0.3, 0.6)
    apply_manifest(rollback_policy_manifest(
        "target", namespace, label_selector_app="target", rollback_target="lastSuccessful",
        monitoring_period="90s", adoption_threshold_percent=100, weight=100,
        backoff={"timePeriod": "5m", "multiplyByTurn": 1, "maxAttempts": 1},
    ), context)
    _controller_policy(context, namespace, requests={"gpu": "0.4"}, limits={"gpu": "0.7"})
    healthy = _controller_pod(context, namespace, 0.4, 0.7, excluded={initial["metadata"]["uid"]})
    _controller_runtime(context, namespace, healthy, physical, 0.4, 0.7)

    def state():
        annotations = _json(context, "get", "deployment", "target", "-n", namespace)["metadata"].get("annotations", {})
        return json.loads(annotations.get(ROLLBACK_STATE_ANNOTATION, "{}"))

    def captured_pair():
        current = state()
        saved = current.get("lastSuccessfulState", {}).get("containers", {}).get("app", {})
        return (
            current.get("mode") == "monitoringSucceeded"
            and parse_quantity(saved.get("requests", {}).get("gpu", "0")) == parse_quantity("0.4")
            and parse_quantity(saved.get("limits", {}).get("gpu", "0")) == parse_quantity("0.7")
        )

    wait_for(captured_pair, timeout=240, message="successful GPU rollback snapshot")
    snapshot = state()["lastSuccessfulState"]["containers"]["app"]
    # The logical request is 0.4, not the 0.7 burst ceiling or binder byte count.
    assert parse_quantity(snapshot["requests"]["gpu"]) == parse_quantity("0.4")
    assert parse_quantity(snapshot["limits"]["gpu"]) == parse_quantity("0.7")

    strategy = _json(context, "get", "automationstrategy", "nvfractions", "-n", namespace)
    strategy["spec"]["safetyChecks"]["requireNodeAllocatable"] = False
    apply_manifest(strategy, context)
    # A genuine scheduling failure triggers existing RollbackPolicy monitoring.
    # No status patches, manual Pod deletion, or fabricated CUDA failure.
    _controller_policy(context, namespace, requests={"cpu": "100000", "gpu": "0.5"}, limits={"gpu": "0.8"})
    failed = _controller_pod(context, namespace, 0.5, 0.8, excluded={healthy["metadata"]["uid"]}, ready=False)
    failed_uid = failed["metadata"]["uid"]
    wait_for(
        lambda: any(
            event.get("reason") in {"Unschedulable", "FailedScheduling"}
            for event in _json(
                context, "get", "events", "-n", namespace,
                "--field-selector", f"involvedObject.uid={failed_uid}",
            )["items"]
        ), timeout=90, message="real unschedulable replacement",
    )
    restored = _controller_pod(context, namespace, 0.4, 0.7, excluded={healthy["metadata"]["uid"], failed_uid})
    wait_for(lambda: state().get("mode") in {"backingOff", "failedPermanent"}, timeout=180, message="rollback restored target")
    # KAI may report scheduling failures only as events, in which case existing
    # rollback monitoring detects the failed adoption rather than a Pod condition.
    assert state()["failureReason"] in {"unschedulable", "adoptionThresholdNotMet"}
    assert state()["turn"] == 1
    assert parse_quantity(restored["spec"]["containers"][0]["resources"]["requests"]["cpu"]) == parse_quantity("100m")
    _controller_runtime(context, namespace, restored, physical, 0.4, 0.7)
