"""Helm post-renderer for E2E-specific manifest overrides.

The engine chart renders its own GATEWAY_URL and USE_GATEWAY_API entries and then
appends controllerManager.extraEnv. Kubernetes accepts a repeated variable name, but
Helm cannot build an upgrade patch for a list with a repeated merge key, so keep only
the last entry for each name in the engine Deployment.
"""

from __future__ import annotations

import sys

import yaml

ENGINE_NAME = "kubex-automation-engine"


def _dedupe_env(env: list[dict]) -> list[dict]:
    last_index = {entry.get("name"): index for index, entry in enumerate(env)}
    return [entry for index, entry in enumerate(env) if last_index[entry.get("name")] == index]


def _dedupe_engine_env(doc: dict) -> dict:
    if not isinstance(doc, dict) or doc.get("kind") != "Deployment":
        return doc
    labels = (doc.get("metadata") or {}).get("labels") or {}
    if labels.get("app.kubernetes.io/name") != ENGINE_NAME:
        return doc
    template_spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    for container in template_spec.get("containers") or []:
        if container.get("env"):
            container["env"] = _dedupe_env(container["env"])
    return doc


def main() -> None:
    docs = [_dedupe_engine_env(doc) for doc in yaml.safe_load_all(sys.stdin.read())]
    yaml.safe_dump_all(docs, sys.stdout, sort_keys=False)


if __name__ == "__main__":
    main()
