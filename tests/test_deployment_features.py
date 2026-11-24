from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

from titan_control.deployment import SAMPLE_IMAGE, DeploymentProvider, DeploymentSettings
from titan_control.domain import Identity, QuotaExceededError, ResourceState
from titan_control.reconciler import LocalResourceProvider, ProviderError, Reconciler
from titan_control.service import ControlPlane
from titan_control.store import SQLiteStore


class DeploymentTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = SQLiteStore(Path(temporary.name) / "control.db")
        self.settings = DeploymentSettings(frozenset({"docker", "kubernetes"}))
        self.control = ControlPlane(self.store, deployments=self.settings)
        self.admin = Identity("admin", ("admin",))
        self.project = self.control.create_project(identity=self.admin, name="deployments", idempotency_key="deployment-project")

    def create(self, target: str = "docker"):
        return self.control.create_resource(
            identity=self.admin, project_id=self.project.id, kind="service", name="test-service",
            spec={"image": SAMPLE_IMAGE if target == "docker" else "ghcr.io/example/test:1", "port": 8080, "target": target, "health_path": "/healthz"},
            idempotency_key="create-test-service",
        )

    def test_failed_update_preserves_observation_and_can_roll_back(self) -> None:
        class Provider(LocalResourceProvider):
            def apply(self, resource):
                if resource.spec["image"].endswith(":bad"):
                    raise ProviderError("candidate failed readiness")
                return {"provider": "docker", "healthy": True, "endpoint": "http://127.0.0.1:8088"}

            def inspect(self, resource):
                return {"logs": "HTTP 200"}

            def delete(self, resource):
                return {"provider": "docker"}

        worker = Reconciler(self.store, Provider())
        created = self.create()
        self.assertEqual(1, worker.run_once().succeeded)
        updated = self.control.update_resource(identity=self.admin, resource_id=created.id, expected_generation=1, spec={**created.spec, "image": "example/test:bad"})
        self.assertEqual(1, worker.run_once().failed)
        failed = self.store.get_resource(created.id)
        self.assertEqual(ResourceState.FAILED, failed.state)
        self.assertEqual(1, failed.observed_generation)
        self.assertEqual("http://127.0.0.1:8088", failed.status["endpoint"])
        self.assertEqual(created.spec, failed.status["last_healthy_spec"])
        self.control.rollback_resource(identity=self.admin, resource_id=created.id, expected_generation=updated.generation)
        worker.run_once()
        self.control.inspect_resource(identity=self.admin, resource_id=created.id)
        worker.run_once()
        restored = self.store.get_resource(created.id)
        self.assertEqual(3, restored.observed_generation)
        self.assertEqual(SAMPLE_IMAGE, restored.spec["image"])
        self.assertEqual("HTTP 200", restored.status["logs"])
        self.control.delete_resource(identity=self.admin, resource_id=created.id)
        worker.run_once()
        self.assertEqual(ResourceState.DELETED, self.store.get_resource(created.id).state)

    def test_kubernetes_adapter_writes_scoped_crd_and_checks_rollout(self) -> None:
        resource = self.create("kubernetes")
        provider = DeploymentProvider(self.settings)
        custom = {"metadata": {"generation": 2}, "status": {"observedGeneration": 2, "conditions": [{"type": "Ready", "status": "True"}]}}
        deployment = {
            "metadata": {"generation": 3},
            "spec": {"template": {"spec": {"containers": [{"image": resource.spec["image"]}]}}},
            "status": {"observedGeneration": 3, "replicas": 1, "updatedReplicas": 1, "availableReplicas": 1},
        }
        with patch.object(provider, "_kubectl", side_effect=["", json.dumps(custom), json.dumps(deployment)]) as kubectl:
            status = provider.apply(resource)
        manifest = kubectl.call_args_list[0].kwargs["payload"]
        self.assertEqual("TitanService", manifest["kind"])
        self.assertEqual("titan-system", manifest["metadata"]["namespace"])
        self.assertEqual(resource.id.replace("_", "-"), manifest["metadata"]["name"])
        self.assertEqual("/healthz", manifest["spec"]["healthPath"])
        self.assertTrue(status["healthy"])

    def test_docker_candidate_failure_removes_only_the_candidate(self) -> None:
        provider = DeploymentProvider(self.settings)
        resource = self.create()
        replies = ["prior\n", "", "candidate123\n", "prior\ncandidate123\n", ""]
        with (
            patch("titan_control.deployment._run", side_effect=replies) as docker,
            patch.object(provider, "_docker_status", return_value={"healthy": False, "running": False, "logs": "sample crashed"}),
        ):
            with self.assertRaisesRegex(ProviderError, "sample crashed"):
                provider.apply(resource)
        self.assertIn("127.0.0.1::8080", docker.call_args_list[2].args)
        self.assertEqual(("docker", "rm", "--force", "candidate123"), docker.call_args_list[-1].args)

    def test_kubernetes_quota_counts_per_replica_limits(self) -> None:
        resource = self.create("kubernetes")
        spec = {**resource.spec, "replicas": 8, "resources": {"cpu": 5, "memory_mb": 512, "gpu": 0}}
        with self.assertRaises(QuotaExceededError):
            self.control.update_resource(identity=self.admin, resource_id=resource.id, expected_generation=1, spec=spec)

    def test_expired_worker_lease_cannot_commit_after_reclaim(self) -> None:
        resource = self.create()
        abandoned, = self.store.claim_operations()
        with self.store.transaction() as connection:
            connection.execute("UPDATE operations SET updated_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (abandoned.id,))
        active, = self.store.claim_operations()
        self.store.mark_operation_succeeded(abandoned, status={"provider": "docker"})
        self.assertEqual(ResourceState.PENDING, self.store.get_resource(resource.id).state)
        self.store.mark_operation_succeeded(active, status={"provider": "docker"})
        self.assertEqual(ResourceState.READY, self.store.get_resource(resource.id).state)

    @unittest.skipUnless(os.environ.get("TITAN_TEST_DOCKER") == "1", "requires a running Docker engine and the bundled sample image")
    def test_real_docker_lifecycle(self) -> None:
        provider = DeploymentProvider(self.settings)
        worker = Reconciler(self.store, provider)
        created = self.create()
        self.addCleanup(provider.delete, created)
        self.assertEqual(1, worker.run_once().succeeded, self.store.list_operations(created.id))
        ready = self.store.get_resource(created.id)
        with urlopen(ready.status["endpoint"] + "/healthz", timeout=5) as response:
            self.assertEqual("titan-sample", json.load(response)["service"])
        self.control.update_resource(identity=self.admin, resource_id=created.id, expected_generation=1, spec={**created.spec, "health_path": "/missing"})
        self.assertEqual(1, worker.run_once().failed)
        with urlopen(ready.status["endpoint"] + "/healthz", timeout=5) as response:
            self.assertEqual(200, response.status)
        self.control.rollback_resource(identity=self.admin, resource_id=created.id, expected_generation=2)
        self.assertEqual(1, worker.run_once().succeeded, self.store.list_operations(created.id))
        self.control.delete_resource(identity=self.admin, resource_id=created.id)
        self.assertEqual(1, worker.run_once().succeeded)
        self.assertFalse(subprocess.check_output(["docker", "ps", "-aq", "--filter", f"label=platform.titan.dev/resource={created.id}"], text=True).strip())
