"""Opt-in adapters for a bounded, single HTTP container workload."""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Mapping

from titan_control.domain import Resource
from titan_control.reconciler import LocalResourceProvider, ProviderError

TARGETS = frozenset({"docker", "kubernetes"})
IMAGE = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,249}(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[a-f0-9]{64})")
HEALTH_PATH = re.compile(r"/[a-zA-Z0-9_./-]{0,127}")
SAMPLE_IMAGE = "titan-sample:local"


def validate_deployment(spec: Mapping[str, Any], targets: frozenset[str]) -> None:
    target = spec.get("target", "simulation")
    if target == "simulation":
        return
    if not isinstance(target, str) or target not in targets:
        raise ValueError("the selected deployment target is disabled")
    if set(spec) - {"target", "image", "port", "health_path", "resources", "replicas"}:
        raise ValueError("deployments accept image, port, health_path, resources and replicas")
    image = spec["image"]
    if not IMAGE.fullmatch(image) or image.rsplit("/", 1)[-1].endswith(":latest"):
        raise ValueError("use a container image with an explicit tag or SHA-256 digest")
    path = spec.get("health_path", "/")
    if not isinstance(path, str) or not HEALTH_PATH.fullmatch(path) or path.startswith("//"):
        raise ValueError("health_path must be an absolute HTTP path such as /healthz")
    resources = spec["resources"]
    if not 0.1 <= resources["cpu"] <= 32 or not 32 <= resources["memory_mb"] <= 65_536:
        raise ValueError("deployment limits must be 0.1–32 CPUs and 32–65536 MiB")
    if resources["gpu"] != 0 or (target == "docker" and spec["replicas"] != 1):
        raise ValueError("GPU deployment is unavailable and Docker requires one replica")


@dataclass(frozen=True, slots=True)
class DeploymentSettings:
    targets: frozenset[str] = frozenset()
    namespace: str = "titan-system"
    image_prefixes: tuple[str, ...] = ()

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> DeploymentSettings:
        source = os.environ if environ is None else environ
        targets = frozenset(part.strip() for part in source.get("TITAN_DEPLOY_TARGETS", "").split(",") if part.strip())
        if targets - TARGETS:
            raise ValueError("TITAN_DEPLOY_TARGETS accepts docker,kubernetes")
        namespace = source.get("TITAN_KUBE_NAMESPACE", "titan-system")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace):
            raise ValueError("TITAN_KUBE_NAMESPACE must be a namespace name")
        prefixes = tuple(part.strip() for part in source.get("TITAN_DEPLOY_IMAGE_PREFIXES", "").split(",") if part.strip())
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*/", prefix) for prefix in prefixes):
            raise ValueError("image prefixes must end in /, for example ghcr.io/my-team/")
        return cls(targets, namespace, prefixes)

    def validate(self, spec: Mapping[str, Any]) -> None:
        validate_deployment(spec, self.targets)
        target = spec.get("target", "simulation")
        image = spec["image"]
        if target != "simulation" and not (target == "docker" and image == SAMPLE_IMAGE):
            if self.image_prefixes and not image.startswith(self.image_prefixes):
                raise ValueError("image is outside the configured registry namespaces")


def _run(*args: str, payload: object = None, timeout: int = 30, include_stderr: bool = False) -> str:
    try:
        result = subprocess.run(
            args, input=json.dumps(payload) if payload is not None else "",
            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProviderError(f"{args[0]} did not complete; check the deployment worker") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise ProviderError(f"{args[0]} operation failed: {detail}")
    return result.stdout + (result.stderr if include_stderr else "")


def _http_ready(port: int, path: str) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", path)
        with connection.getresponse() as response:
            return 200 <= response.status < 400
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


class DeploymentProvider(LocalResourceProvider):
    def __init__(self, settings: DeploymentSettings) -> None:
        self.settings = settings

    def apply(self, resource: Resource) -> Mapping[str, Any]:
        target = resource.spec.get("target", "simulation")
        if target == "simulation":
            return super().apply(resource)
        self.settings.validate(resource.spec)
        status = self._docker_apply(resource) if target == "docker" else self._kube_apply(resource)
        return {
            **status,
            "conditions": [{"type": "Ready", "status": "True", "reason": "WorkloadHealthy", "observed_generation": resource.generation}],
        }

    def delete(self, resource: Resource) -> Mapping[str, Any]:
        target = resource.spec.get("target", "simulation")
        if target == "simulation":
            return super().delete(resource)
        if target not in self.settings.targets:
            raise ProviderError("deployment target is disabled on this worker")
        if target == "docker":
            for container in self._containers(resource):
                _run("docker", "rm", "--force", container)
        else:
            self._kubectl("delete", "titanservice", self._kube_name(resource), "--ignore-not-found", "--timeout=60s", timeout=70)
        return {"provider": target, "conditions": [{"type": "Deleted", "status": "True"}]}

    def inspect(self, resource: Resource) -> Mapping[str, Any]:
        target = resource.spec.get("target")
        if target not in self.settings.targets:
            raise ProviderError("deployment target is disabled on this worker")
        if target == "docker":
            spec = resource.status.get("last_healthy_spec", resource.spec)
            name = self._docker_name(resource, resource.observed_generation or resource.generation)
            return self._docker_status(name, spec)
        return self._kube_status(resource)

    @staticmethod
    def _containers(resource: Resource) -> list[str]:
        return _run("docker", "ps", "-aq", "--filter", f"label=platform.titan.dev/resource={resource.id}").split()

    @staticmethod
    def _docker_name(resource: Resource, generation: int) -> str:
        return f"titan-{resource.id}-g{generation}"

    def _docker_apply(self, resource: Resource) -> Mapping[str, Any]:
        name = self._docker_name(resource, resource.generation)
        spec = resource.spec
        previous = self._containers(resource)
        present = _run("docker", "ps", "-aq", "--filter", f"name=^/{name}$").strip()
        if present and present not in previous:
            raise ProviderError("container name is already owned by another workload")
        try:
            if not present:
                limits = spec["resources"]
                image = spec["image"]
                present = _run(
                    "docker", "run", "--detach", "--name", name,
                    "--label", f"platform.titan.dev/resource={resource.id}",
                    "--publish", f"127.0.0.1::{spec['port']}", "--env", f"PORT={spec['port']}",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=128",
                    "--cpus", str(limits["cpu"]), "--memory", f"{int(limits['memory_mb'])}m",
                    "--log-driver=local", "--log-opt=max-size=5m", "--log-opt=max-file=2",
                    "--pull", "never" if image == SAMPLE_IMAGE else "missing", "--", image,
                    timeout=120,
                ).strip()[:12]
            deadline = time.monotonic() + 25
            while True:
                status = self._docker_status(name, spec)
                if status["healthy"]:
                    break
                if not status["running"] or time.monotonic() >= deadline:
                    raise ProviderError(f"candidate did not become healthy: {status['logs'][-500:]}")
                time.sleep(1)
            _run("docker", "update", "--restart", "unless-stopped", name)
        except ProviderError:
            for candidate in self._containers(resource):
                if candidate == present or candidate not in previous:
                    _run("docker", "rm", "--force", candidate)
            raise
        for old in previous:
            if old != present:
                _run("docker", "rm", "--force", old)
        return status

    @staticmethod
    def _docker_status(name: str, spec: Mapping[str, Any]) -> Mapping[str, Any]:
        details = json.loads(_run("docker", "inspect", "--type=container", name))[0]
        running = details["State"]["Running"]
        bindings = details["NetworkSettings"]["Ports"].get(f"{spec['port']}/tcp") or []
        port = int(bindings[0]["HostPort"]) if bindings else None
        healthy = running and port is not None and _http_ready(port, spec.get("health_path", "/"))
        return {
            "provider": "docker", "running": running, "healthy": healthy,
            "endpoint": f"http://127.0.0.1:{port}" if healthy else None,
            "logs": _run("docker", "logs", "--tail", "40", name, include_stderr=True)[-6000:],
        }

    def _kubectl(self, *args: str, **options: Any) -> str:
        return _run("kubectl", "--namespace", self.settings.namespace, "--request-timeout=75s", *args, **options)

    @staticmethod
    def _kube_name(resource: Resource) -> str:
        return resource.id.replace("_", "-")

    def _kube_apply(self, resource: Resource) -> Mapping[str, Any]:
        self._kubectl("apply", "--server-side", "--field-manager=titan-control", "-f", "-", payload={
            "apiVersion": "platform.titan.dev/v1alpha1", "kind": "TitanService",
            "metadata": {"name": self._kube_name(resource), "namespace": self.settings.namespace},
            "spec": {
                **{key: resource.spec[key] for key in ("image", "replicas", "port")},
                "healthPath": resource.spec.get("health_path", "/"),
                "cpuMillis": int(resource.spec["resources"]["cpu"] * 1000),
                "memoryMiB": int(resource.spec["resources"]["memory_mb"]),
            },
        })
        deadline = time.monotonic() + 45
        while True:
            status = self._kube_status(resource, logs=False)
            if status["healthy"]:
                return status
            if time.monotonic() >= deadline:
                raise ProviderError("waiting for the TitanService operator and its Deployment rollout")
            time.sleep(2)

    def _kube_status(self, resource: Resource, *, logs: bool = True) -> Mapping[str, Any]:
        name = self._kube_name(resource)
        document = json.loads(self._kubectl("get", "titanservice", name, "-o", "json"))
        status = document.get("status", {})
        deployment = self._kubectl("get", "deployment", name, "--ignore-not-found", "-o", "json")
        child = json.loads(deployment) if deployment.strip() else {}
        child_status = child.get("status", {})
        replicas = resource.spec["replicas"]
        containers = child.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        healthy = (
            status.get("observedGeneration") == document["metadata"]["generation"]
            and any(condition.get("type") == "Ready" and condition.get("status") == "True" for condition in status.get("conditions", []))
            and bool(containers) and containers[0]["image"] == resource.spec["image"]
            and child_status.get("observedGeneration") == child.get("metadata", {}).get("generation")
            and child_status.get("replicas", 0) == replicas
            and child_status.get("updatedReplicas", 0) == replicas
            and child_status.get("availableReplicas", 0) == replicas
        )
        return {
            "provider": "kubernetes", "healthy": healthy, "namespace": self.settings.namespace,
            "port_forward": f"kubectl -n {self.settings.namespace} port-forward deployment/{name} 8081:{resource.spec['port']}",
            **({"logs": self._kubectl("logs", f"deployment/{name}", "--tail=40", "--limit-bytes=6000")[-6000:]} if logs and child else {}),
        }
