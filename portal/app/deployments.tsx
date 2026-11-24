"use client";

import { FormEvent, useState } from "react";
import { apiRequest, type Connection } from "./api-client";

export type Resource = {
  id: string;
  project_id: string;
  name: string;
  kind: string;
  state: string;
  generation: number;
  observed_generation: number;
  spec: Record<string, unknown>;
  status: Record<string, unknown>;
};

const sampleImage = "titan-sample:local";

type Props = {
  connection: Connection | null;
  targets: string[];
  projectId: string;
  resources: Resource[];
  canCreateProject: boolean;
  canDeploy: boolean;
  refresh: (connection: Connection) => Promise<void>;
  simulate: (name: string, spec: Resource["spec"]) => void;
};

export default function Deployments({ connection, targets, projectId, resources, canCreateProject, canDeploy, refresh, simulate }: Props) {
  const [target, setTarget] = useState(targets.includes("docker") ? "docker" : targets[0] ?? "simulation");
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const effectiveTarget = targets.includes(target) ? target : targets[0] ?? "simulation";

  async function run(work: () => Promise<void>, success: string) {
    setPending(true);
    setMessage("");
    setError("");
    try {
      await work();
      setMessage(success);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Deployment request failed");
    } finally {
      setPending(false);
    }
  }

  async function deploy(name: string, spec: Resource["spec"]) {
    if (!connection) {
      simulate(name, spec);
      return;
    }
    let destination = projectId;
    if (!destination && canCreateProject) {
      const project = await apiRequest<{ id: string }>(connection, "controlUrl", "/v1/projects", {
        method: "POST", headers: { "Idempotency-Key": "titan-starter-project-v1" }, body: { name: "starter" },
      });
      destination = project.id;
    }
    if (!destination) throw new Error("Select a project before deploying.");
    await apiRequest(connection, "controlUrl", `/v1/projects/${destination}/resources`, {
      method: "POST", headers: { "Idempotency-Key": crypto.randomUUID() }, body: { name, kind: "service", spec },
    });
    await refresh(connection);
  }

  function starter(kind: "web" | "api") {
    const real = Boolean(connection && targets.includes("docker"));
    void run(() => deploy(`${kind}-starter-${crypto.randomUUID().slice(0, 8)}`, {
      target: real ? "docker" : "simulation", image: sampleImage, port: 8080,
      health_path: kind === "web" ? "/" : "/api", resources: { cpu: 0.5, memory_mb: 128, gpu: 0 },
    }), real ? "Starter queued. Open its endpoint once it is healthy." : "Starter simulated. Connect a Docker-enabled control plane to run it.");
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void run(() => deploy(String(form.get("name")), {
      target: effectiveTarget, image: String(form.get("image")).trim(), port: Number(form.get("port")),
      health_path: String(form.get("health")), replicas: Number(form.get("replicas") ?? 1),
      resources: { cpu: Number(form.get("cpu")), memory_mb: Number(form.get("memory")), gpu: 0 },
    }), "Desired state submitted.");
  }

  function change(resource: Resource, action: "update" | "rollback" | "inspect" | "delete", image?: string) {
    if (!connection) return;
    void run(async () => {
      const path = `/v1/resources/${resource.id}`;
      const headers = { "If-Match": String(resource.generation) };
      if (action === "update") {
        await apiRequest(connection, "controlUrl", path, { method: "PATCH", headers, body: { spec: { ...resource.spec, image } } });
      } else if (action === "delete") {
        if (!window.confirm(`Delete ${resource.name} and its workload?`)) return;
        await apiRequest(connection, "controlUrl", path, { method: "DELETE" });
      } else {
        await apiRequest(connection, "controlUrl", `${path}/${action}`, { method: "POST", headers });
      }
      await refresh(connection);
    }, action === "inspect" ? "Inspection queued. The next refresh will show its result." : "Deployment change submitted.");
  }

  return <section className="feature-layout" aria-label="Deployments">
    <article className="panel feature-section">
      <h2>Launch a starter</h2>
      <p>{connection && targets.includes("docker") ? "Start the bundled HTTP container on this host." : "Try the workflow in simulation. Enable the Docker worker to start a container."}</p>
      <div className="feature-actions">
        <button className="primary-button" type="button" disabled={pending || !canDeploy} onClick={() => starter("web")}>Web starter</button>
        <button className="quiet-button" type="button" disabled={pending || !canDeploy} onClick={() => starter("api")}>API starter</button>
      </div>
    </article>
    <article className="panel feature-section">
      <h2>Deploy a container</h2>
      <form className="feature-form" onSubmit={submit}>
        <label>Name<input name="name" required pattern="[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?" placeholder="my-service" /></label>
        <label>Target<select value={effectiveTarget} onChange={(event) => setTarget(event.target.value)}>{targets.map((value) => <option key={value} value={value}>{value === "simulation" ? "Simulation" : value === "docker" ? "Docker" : "Kubernetes"}</option>)}</select></label>
        <label className="feature-wide">Image<input name="image" required placeholder="ghcr.io/my-team/my-service:1.0" /></label>
        <label>Container port<input name="port" type="number" min={1} max={65535} defaultValue={8080} required /></label>
        <label>Health path<input name="health" defaultValue="/" required /></label>
        <label>CPU limit<input name="cpu" type="number" step={0.1} min={0.1} max={32} defaultValue={0.5} required /></label>
        <label>Memory limit (MiB)<input name="memory" type="number" min={32} max={65536} defaultValue={128} required /></label>
        {effectiveTarget === "kubernetes" && <label>Replicas<input name="replicas" type="number" min={1} max={20} defaultValue={1} required /></label>}
        <button className="primary-button" type="submit" disabled={pending || !canDeploy}>{effectiveTarget === "simulation" ? "Simulate deployment" : "Deploy"}</button>
      </form>
    </article>
    {message && <p role="status">{message}</p>}
    {error && <p className="error-banner" role="alert">{error}</p>}
    {resources.filter((item) => item.kind === "service" && item.state !== "DELETED").map((resource) => {
      const provider = String(resource.spec.target ?? "simulation");
      const isLive = provider !== "simulation";
      const endpoint = typeof resource.status.endpoint === "string" && /^http:\/\/127\.0\.0\.1:\d+$/.test(resource.status.endpoint) ? resource.status.endpoint : null;
      const conditions = resource.status.conditions as { message?: string }[] | undefined;
      const hasRollback = resource.observed_generation === resource.generation ? resource.status.previous_healthy_spec : resource.status.last_healthy_spec;
      return <article className="panel feature-section" key={resource.id}>
        <div className="panel-heading"><h2>{resource.name}</h2><span className="state-label">{provider} · {resource.state}</span></div>
        <p>Observed revision {resource.observed_generation} of {resource.generation}{typeof resource.status.healthy === "boolean" ? ` · ${resource.status.healthy ? "Healthy" : "Unhealthy"}` : ""}</p>
        {conditions?.[0]?.message && <p role="status">{conditions[0].message}</p>}
        {endpoint && <a href={resource.spec.image === sampleImage && resource.spec.health_path === "/api" ? `${endpoint}/api` : endpoint} target="_blank" rel="noreferrer">Open workload</a>}
        {typeof resource.status.port_forward === "string" && <p>Open locally after running <code>{resource.status.port_forward}</code>.</p>}
        {connection && isLive && <>
          {canDeploy && <form className="feature-actions" onSubmit={(event) => {
            event.preventDefault();
            change(resource, "update", String(new FormData(event.currentTarget).get("image")).trim());
          }}><label>New image<input name="image" required placeholder={String(resource.spec.image ?? "")} /></label><button className="quiet-button" disabled={pending}>Update image</button></form>}
          <div className="feature-actions">
            <button className="quiet-button" type="button" disabled={pending} onClick={() => change(resource, "inspect")}>Refresh health and logs</button>
            {canDeploy && <><button className="quiet-button" type="button" disabled={pending || !hasRollback} onClick={() => change(resource, "rollback")}>Roll back</button><button className="quiet-button" type="button" disabled={pending || resource.state === "DELETING"} onClick={() => change(resource, "delete")}>Delete workload</button></>}
          </div>
          {typeof resource.status.inspection_error === "string" && <p role="status">{resource.status.inspection_error}</p>}
          <pre className="feature-output">{typeof resource.status.logs === "string" && resource.status.logs ? resource.status.logs : "No recent log output."}</pre>
        </>}
      </article>;
    })}
  </section>;
}
