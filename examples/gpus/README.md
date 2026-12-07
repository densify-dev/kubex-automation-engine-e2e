# GPU optimization examples

GPU actions must be explicitly enabled in strategies. Select the example matching your installed GPU backend.

## Choose an example

| Use case | Manifest | Behavior |
| --- | --- | --- |
| Recommendation-driven HAMi-core sharing | [proactive-gpu-kai.yaml](./proactive-gpu-kai.yaml) | Converts the sample native NVIDIA Deployment to KAI. Preserves existing queues when targeting KAI workloads. |
| Recommendation-driven fixed NvFractions allocation | [proactive-gpu-nvfractions.yaml](./proactive-gpu-nvfractions.yaml) | Applies equal recommended GPU requests and limits, without burst capacity. |
| Local proactive HAMi-core, sleeping | [local-proactive-gpu-kai.yaml](./local-proactive-gpu-kai.yaml) | Reserves a real GPU, then sizes from recorded usage if usable signals exist. |
| Local proactive HAMi-core, CUDA compute | [local-proactive-gpu-kai-compute.yaml](./local-proactive-gpu-kai-compute.yaml) | Runs sustained CUDA load and sizes equal request/limit targets from recorded usage. |
| Local proactive NvFractions, sleeping | [local-proactive-gpu-nvfractions.yaml](./local-proactive-gpu-nvfractions.yaml) | Illustrative only. Reserves a real GPU; recorded usage may produce distinct request/limit targets. |
| Local proactive NvFractions, CUDA compute | [local-proactive-gpu-nvfractions-compute.yaml](./local-proactive-gpu-nvfractions-compute.yaml) | Illustrative only. Runs sustained CUDA load with local sizing. |
| Static native NVIDIA allocation | [simple-static-gpu-vanilla.yaml](./simple-static-gpu-vanilla.yaml) | Equal logical targets `1.2/1.2` round up to two whole GPUs. |
| Static HAMi-core allocation with an existing queue | [simple-static-gpu-kai.yaml](./simple-static-gpu-kai.yaml) | Sets equal fractions `0.8/0.8`, preserves `my-queue`, and includes a reactive policy. |
| Static native-to-HAMi-core migration | [simple-static-gpu-vanilla-2kai.yaml](./simple-static-gpu-vanilla-2kai.yaml) | Replaces native NVIDIA resources with equal KAI fractions `0.7/0.7`. |
| Static NvFractions bursting | [simple-static-gpu-nvfractions.yaml](./simple-static-gpu-nvfractions.yaml) | Reserves `0.5` of GPU memory and permits opportunistic use up to `0.8`, without a compute guarantee. |
| Real CUDA compute with NvFractions | [static-gpu-nvfractions-compute.yaml](./static-gpu-nvfractions-compute.yaml) | Runs continuous PyTorch GPU matrix multiplications with the same `0.5/0.8` static targets. |
| Metric-driven resizing | [gpu-reactive-policy.yaml](./gpu-reactive-policy.yaml) | Emits equal explicit GPU request and limit targets from Prometheus, with upsize and scale-back settings. Adjust its namespace and selector to your workload. |
| GPU node consolidation | [gpu-consolidation-policy.yaml](./gpu-consolidation-policy.yaml) | Defines two compatibility pools using required node selectors. Drains all evictable pods on a selected node, including pods without owners. |

## Prerequisites

- Install `kubex-crds` and `kubex-automation-engine`. `ProactivePolicy` needs current Kubex recommendation data. `LocalProactivePolicy` instead reads externally recorded Prometheus GPU series as described below. Reactive policies need Prometheus GPU metrics, typically from `kubex-automation-stack`.
- Follow [GPU Sharing with KAI](../../charts/kubex-automation-engine/docs/GPU-Sharing-with-KAI.md) for the backend you use. HAMi-core and NvFractions require different cluster modes. Do not apply their examples together on one cluster.
- For KAI examples, enable `webhook.podMutation.additionalWebhook.enabled` and create a suitable queue. New proactive examples use the default `kubex-unlimited-gpu-queue` when no queue label exists, available with `kaiQueues.enabled: true`. The static HAMi-core example preserves `my-queue`, which must already exist.
- The NvFractions examples explicitly select `gpuComputeMode: time-slicing`. This compute mode is distinct from unsupported device-plugin time-slicing replicas.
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

## Local proactive GPU sizing

These four standalone manifests use `LocalProactivePolicy`, not the externally recommendation-driven `ProactivePolicy`. Each starts a single `app` container with native NVIDIA requests and limits of one real GPU. Sleep variants make no CUDA calls and have no mock metric annotations. Compute variants use the pinned PyTorch image and CUDA self-check described below, with no CPU fallback, and run until deleted. The sleep image requires a CUDA 13-compatible driver; compute requires a CUDA 12.4-compatible driver.

Install this branch's CRDs and controller. Follow the backend prerequisites above, including the additional Pod webhook and a suitable KAI queue. The strategies preserve existing queue labels and use eviction rather than in-place resize. Test HAMi-core and NvFractions separately on appropriately configured clusters.

### Monitoring prerequisite

Applying these manifests alone does not produce recommendations. Supply external Prometheus recording rules for `kubex:gpu_sm_fraction`, `kubex:gpu_memory_bytes`, and `kubex:gpu_memory_total_bytes`, with the `:5m` and `:1h` rollups and usage-history counts using `:windows1h`. Workload labels must include `namespace`, `owner_kind`, `owner_name`, and `container`; usage series also use `statistic="avg"` or `"max"`. Recording-rule templates are not shipped in this branch.

The Helm value is `globalConfiguration.prometheus.url`, defaulting to `http://kubex-prometheus-server.kubex.svc`. Override it in your installation values or with `--set globalConfiguration.prometheus.url=http://your-prometheus:9090` during your normal Helm upgrade. The chart renders this as `GlobalConfiguration.spec.prometheus.url`.

The policies omit `mode` to use `Apply`, analyze every `1h`, and set a demo minimum history of `17m`. Other settings use CRD defaults, including a `168h` window. Below one hour of history, analysis uses the five-minute peak of the busiest replica regardless of the configured statistic or percentile. Default requests use Average, percentile 75, and 20% headroom; the memory limit uses Max, percentile 99, and 10% headroom. For metrics-only recommendations without applying targets, set `spec.mode: RecommendOnly`.

### Apply and inspect

From the repository root, choose exactly one manifest:

```sh
# HAMi-core: choose sleeping or real CUDA compute.
example=local-proactive-gpu-kai
# example=local-proactive-gpu-kai-compute
# NvFractions: illustrative only. Do not run until release validation and
# the guide's runtime readiness checks have been completed separately.
# example=local-proactive-gpu-nvfractions
# example=local-proactive-gpu-nvfractions-compute
manifest="examples/gpus/${example}.yaml"
namespace="$example"
deployment="${example}-demo"

kubectl apply --dry-run=server -f "$manifest"
kubectl apply -f "$manifest"
kubectl -n "$namespace" rollout status "deployment/$deployment"
# Compute variants should log a GPU identity and successful CUDA self-check.
# Sleep variants produce no application logs. Stop following logs with Ctrl-C.
kubectl -n "$namespace" logs -f "deployment/$deployment"
kubectl -n "$namespace" get localproactivepolicy -o yaml
# Inspect all annotations, including policy-derived annotation keys.
kubectl -n "$namespace" get "deployment/$deployment" -o yaml
kubectl -n "$namespace" get pods -o yaml
kubectl -n "$namespace" get events --sort-by=.lastTimestamp
# Stop any GPU load and remove the namespace and its example resources.
kubectl delete -f "$manifest"
```

Server dry-run requires a cluster with the branch CRDs installed. It does not persist the Namespace document, so subsequent namespaced resources may fail validation until a test namespace exists. Pre-create the selected namespace for dry-run if needed, and delete it after testing.

Inspect Deployment annotations starting with `localproactive.rightsizing.kubex.ai/desired-resource-requests` and `localproactive.rightsizing.kubex.ai/desired-resource-limits`. Multipolicy container rightsizing can derive keys per policy, so do not assume only unsuffixed keys exist. Check replacement Pod allocations and scheduler/backend annotations when resizing occurs. A CUDA self-check alone does not prove conversion; for sleeping Pods, verify the initial `nvidia.com/gpu: 1` reservation in Pod resources.

Missing recording series produce `rules-missing`; insufficient history produces `short-history`. Entirely zero compute and memory demand produces `no-usage`, not a zero allocation. A sleeping workload may reserve a GPU without producing a usable nonzero sizing signal. HAMi-core sizes equal targets from compute and memory-limit demand. NvFractions can produce distinct targets, both below one GPU. Real compute may remain at its current allocation or exceed supported demand bounds; unchanged allocation does not prove failure. None of these examples validates runtime memory enforcement.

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
- Externally driven `ProactivePolicy` and GPU reactive recommendations both supply equal explicit request and limit targets. Neither of those equal-target policies generates burst capacity or enforces memory. Local proactive HAMi-core targets are also equal, while local proactive NvFractions targets can differ. Selecting equality on NvFractions replaces any old burst allocation with a fixed allocation.
- GPU enablement defaults to disabled. Enable both changing members and their required directions; if either is blocked, the whole GPU pair is blocked. Bounds still apply. Configure strategies directly, not through legacy Helm `policy.policies`.
- Scheduling, reactive baselines, and consolidation account for requests, not opportunistic limits. Use `currentAllocation` only for metrics normalized to the current request, not a burst limit.
- Canonical proportional pod inputs are `gpu-fraction` and `gpu-fraction.limit`. The translated `kai.scheduler/container.<name>.gpu-memory.portion.limit` remains compatible. Do not specify both limit forms or binder-owned device/byte annotations.
- NvFractions vLLM tuning uses `request / limit * (1 - bufferPercent / 100)`. The buffer is fixed; HAMi-core tuning is unchanged.
- GPU Fractioning injects enforcement at container creation. Use eviction and replacement, not in-place annotation changes, for allocation updates. All proactive examples disable in-place resize and enable pod eviction, subject to PDB and readiness checks.

The static HAMi-core examples include mock metrics. The simple and non-compute proactive CUDA Deployments only sleep but reserve real GPUs; manifests ending in `-compute.yaml` execute real GPU operations. None of these examples tests runtime memory enforcement.
