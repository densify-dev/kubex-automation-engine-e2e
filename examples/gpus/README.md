# GPU optimization examples

GPU actions must be explicitly enabled in strategies. Select the example matching your installed GPU backend.

## Choose an example

| Use case | Manifest | Behavior |
| --- | --- | --- |
| Recommendation-driven HAMi-core sharing | [proactive-gpu-kai.yaml](./proactive-gpu-kai.yaml) | Converts the sample native NVIDIA Deployment to KAI. Preserves existing queues when targeting KAI workloads. |
| Recommendation-driven fixed NvFractions allocation | [proactive-gpu-nvfractions.yaml](./proactive-gpu-nvfractions.yaml) | Applies equal recommended GPU requests and limits, without burst capacity. |
| Static native NVIDIA allocation | [simple-static-gpu-vanilla.yaml](./simple-static-gpu-vanilla.yaml) | Equal logical targets `1.2/1.2` round up to two whole GPUs. |
| Static HAMi-core allocation with an existing queue | [simple-static-gpu-kai.yaml](./simple-static-gpu-kai.yaml) | Sets equal fractions `0.8/0.8`, preserves `my-queue`, and includes a reactive policy. |
| Static native-to-HAMi-core migration | [simple-static-gpu-vanilla-2kai.yaml](./simple-static-gpu-vanilla-2kai.yaml) | Replaces native NVIDIA resources with equal KAI fractions `0.7/0.7`. |
| Static NvFractions bursting | [simple-static-gpu-nvfractions.yaml](./simple-static-gpu-nvfractions.yaml) | Reserves `0.5` of GPU memory and permits opportunistic use up to `0.8`, without a compute guarantee. |
| Real CUDA compute with NvFractions | [static-gpu-nvfractions-compute.yaml](./static-gpu-nvfractions-compute.yaml) | Runs continuous PyTorch GPU matrix multiplications with the same `0.5/0.8` static targets. |
| Metric-driven resizing | [gpu-reactive-policy.yaml](./gpu-reactive-policy.yaml) | Emits equal explicit GPU request and limit targets from Prometheus, with upsize and scale-back settings. Adjust its namespace and selector to your workload. |
| GPU node consolidation | [gpu-consolidation-policy.yaml](./gpu-consolidation-policy.yaml) | Defines two compatibility pools using required node selectors. Drains all evictable pods on a selected node, including pods without owners. |

## Prerequisites

- Install `kubex-crds` and `kubex-automation-engine`. Proactive policies need current Kubex recommendation data; reactive policies need Prometheus GPU metrics, typically from `kubex-automation-stack`.
- Follow [GPU Sharing with KAI](../../charts/kubex-automation-engine/docs/GPU-Sharing-with-KAI.md) for the backend you use. HAMi-core and NvFractions require different cluster modes. Do not apply their examples together on one cluster.
- For KAI examples, enable `webhook.podMutation.additionalWebhook.enabled` and create a suitable queue. New proactive examples use the default `kubex-unlimited-gpu-queue` when no queue label exists, available with `kaiQueues.enabled: true`. The static HAMi-core example preserves `my-queue`, which must already exist.
- The NvFractions examples explicitly select `gpuComputeMode: sm-sharing`; provide working NVIDIA MPS and compatible GPU placement, or use `time-slicing` to match your setup. This compute mode is distinct from unsupported device-plugin time-slicing replicas.
- Before running NvFractions examples, follow the guide's pinned KAI `v0.19.1` installation and satisfy its GPU Operator, driver, runtime/NRI, and GPU Fractioning prerequisites and readiness checks.

## Apply

Run from the repository root. Choose one proactive example for your installed KAI mode:

```sh
# HAMi-core:
kubectl apply -f examples/gpus/proactive-gpu-kai.yaml
# NvFractions: only after satisfying the guide's prerequisites and readiness checks.
kubectl apply -f examples/gpus/proactive-gpu-nvfractions.yaml
```

Each creates a namespace, strategy, proactive policy, and single-container CUDA Deployment. Supply a fresh, automation-enabled Kubex recommendation for container `app`, matching the sample's namespace and Deployment name, with `gpu.recommendedGpuRequest`. No fixed GPU target is embedded in either policy. Without recommendation data, applying the manifest alone does not trigger proactive GPU resizing; the sample starts with one native GPU.

To manage an existing HAMi-core workload, put the strategy and policy in its namespace and adjust the policy's `app` selector. Its existing `kai.scheduler/queue` label stays unchanged because `kai.setQueueWhenSpecified: false`. Native NVIDIA workloads instead have `nvidia.com/gpu` requests/limits removed when converted, with the default queue applied if no queue exists.

Static and optional policy examples can be applied individually:

```sh
kubectl apply -f examples/gpus/simple-static-gpu-vanilla.yaml
# HAMi-core only:
kubectl apply -f examples/gpus/simple-static-gpu-kai.yaml
kubectl apply -f examples/gpus/simple-static-gpu-vanilla-2kai.yaml
# NvFractions: only after satisfying the guide's prerequisites and readiness checks.
kubectl apply -f examples/gpus/simple-static-gpu-nvfractions.yaml
# After adapting scope and metrics/node selectors:
kubectl apply -f examples/gpus/gpu-reactive-policy.yaml
kubectl apply -f examples/gpus/gpu-consolidation-policy.yaml
```

## Run real GPU compute

Run only after satisfying the installation guide's NvFractions prerequisites and readiness checks:

```sh
kubectl apply -f examples/gpus/static-gpu-nvfractions-compute.yaml
kubectl -n gpu-nvfractions-compute rollout status deployment/gpu-nvfractions-compute-demo
kubectl -n gpu-nvfractions-compute logs -f deployment/gpu-nvfractions-compute-demo
# Stop the GPU load and remove the example:
kubectl delete -f examples/gpus/static-gpu-nvfractions-compute.yaml
```

This example uses a CUDA-enabled PyTorch image, checks a known matrix product on the GPU, then repeatedly multiplies `4096x4096` matrices. Logs report the GPU name, self-check result, throughput, and tensor memory. CUDA must be available; there is no CPU fallback. The image requires a CUDA 12.4-compatible NVIDIA driver.

The Deployment starts with one native GPU, then automation converts it to NvFractions. A successful self-check proves CUDA computation, not that conversion has completed. Inspect the Deployment and replacement Pod annotations to confirm the fractional allocation. The working set is roughly 192 MiB of tensors plus CUDA overhead, so this demonstrates real compute, not enforcement of the `0.8` burst memory limit. It runs until deleted and generates sustained GPU load.

## GPU target semantics

- Both GPU request and limit targets must be explicit after policy selection. Neither target falls back to the other, the live Pod, or the workload template. An incomplete pair does not automate GPU resources.
- Native NVIDIA and HAMi-core require equal logical targets. Limits do not take precedence over requests. Native NVIDIA rounds the equal pair up to whole GPUs; HAMi-core writes equal `gpu-fraction` and `gpu-fraction.limit` annotations.
- NvFractions requires `0 < request <= limit < 1`, with explicit portion limits at most five decimal places. Equal selected targets write equal `gpu-fraction` and `gpu-fraction.limit` annotations for a fixed allocation. Unequal targets provide opportunistic memory capacity above the request, not guaranteed compute.
- Proactive and GPU reactive recommendations both supply equal explicit request and limit targets. Neither generates burst capacity or enforces memory. Selecting equality on NvFractions replaces any old burst allocation with a fixed allocation.
- GPU enablement defaults to disabled. Enable both changing members and their required directions; if either is blocked, the whole GPU pair is blocked. Bounds still apply. Configure strategies directly, not through legacy Helm `policy.policies`.
- Scheduling, reactive baselines, and consolidation account for requests, not opportunistic limits. Use `currentAllocation` only for metrics normalized to the current request, not a burst limit.
- Canonical proportional pod inputs are `gpu-fraction` and `gpu-fraction.limit`. The translated `kai.scheduler/container.<name>.gpu-memory.portion.limit` remains compatible. Do not specify both limit forms or binder-owned device/byte annotations.
- NvFractions vLLM tuning uses `request / limit * (1 - bufferPercent / 100)`. The buffer is fixed; HAMi-core tuning is unchanged.
- GPU Fractioning injects enforcement at container creation. Use eviction and replacement, not in-place annotation changes, for allocation updates. Both proactive examples disable in-place resize and enable pod eviction, subject to PDB and readiness checks.

The static HAMi-core examples include mock metrics. The simple and proactive CUDA Deployments only sleep; the compute example above executes real GPU operations. None of these examples tests runtime memory enforcement.
