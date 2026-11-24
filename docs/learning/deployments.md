# Run and deploy with TITAN

## Start locally

Install Python 3.11 or newer, Docker with a local engine, and the Node.js and
pnpm versions documented in [the portal manifest](../../portal/package.json).
From the repository root, run this command in PowerShell or a POSIX shell.

```text
python titan_dev.py
```

The launcher checks ports 3000, 8090, 8100 and 8300, builds the bundled HTTP
starter, installs the portal from its lockfile, and waits for the APIs and portal.
Open `http://127.0.0.1:3000`, select **Connect Titan APIs**, and paste the bearer
token from `.titan/dev/admin-token`. The API URLs are prefilled. Logs and SQLite
state are under `.titan/dev/`.

1. Open **Deployments** and select **Web starter** or **API starter**. TITAN creates
   a starter project if your admin session has no projects yet.
2. Wait for the workload to report `READY`. **Open workload** opens its HTTP URL.
   The sample returns an HTML page at `/`, JSON at `/api`, and health at `/healthz`.
3. Use **Refresh health and logs** to request a new observation. Updates use a
   candidate container with its own port. TITAN removes the previous container
   after the candidate passes readiness. The URL can change on update or rollback.
4. To see the recovery path, submit a version that cannot start or pass readiness.
   The Docker worker keeps the previous healthy container. **Roll back** restores
   the most recent healthy specification when a rollout fails, or the preceding
   healthy specification after a successful update. Use digests for reproducible
   rollbacks when deploying registry images.
5. Use **Delete workload** to remove all Docker containers owned by the resource.
   Ctrl+C stops the TITAN processes. Deployed containers persist until deleted.

An app image must listen on `0.0.0.0` on the declared container port and provide a
healthy HTTP response at the configured path. Docker publishes to loopback. Use
a local Docker context on the worker host. Set `TITAN_DEPLOY_IMAGE_PREFIXES` to
approved registry namespaces such as `ghcr.io/my-team/` on a shared installation.
Use a dedicated, preferably rootless, Docker engine for workloads. The Docker
worker runs on the host and the control API has no Docker socket.

Use `python titan_dev.py --simulation` to start the platform without Docker or
`python titan_dev.py --simulation --no-portal` to run only the APIs and worker.
The existing `titan.ps1 local-up` workflow still runs the Compose-based lab.

## Share the demo

`/demo` starts an interactive simulation with starter templates, a model and
knowledge preview, and a sample Launchpad. It can be hosted with just the portal
image. The **Tagged portal release** workflow builds and signs a GHCR portal image
on `v*` release tags. Deploy the image identified in the workflow summary and
share its `/demo` URL. Keep the tracked `portal/public/demo-connection.json` empty
for a public installation. The tagged workflow prepares an image, and hosting
provides the public URL.

## Enable team sign-in

On a host installation, set `TITAN_TEAM_DATABASE` to the control-plane SQLite file
and give the control, AI and Launchpad API processes the same path. The local
launcher configures this automatically. Configure an OIDC confidential web client
with an exact portal callback, such as `https://portal.example.com/`. Set these
values on the control API process before it starts.

| Setting | Value |
|---|---|
| `TITAN_OIDC_ISSUER` | HTTPS discovery issuer, matching the provider metadata exactly |
| `TITAN_OIDC_CLIENT_ID` | Confidential application client ID |
| `TITAN_OIDC_CLIENT_SECRET` | Client secret from the server environment or secret store |
| `TITAN_OIDC_REDIRECT_URI` | Portal root URL registered with the provider |
| `TITAN_CORS_ALLOWED_ORIGINS` | Portal origin without a path, configured on each API |

The provider must support code flow with PKCE S256, JSON UserInfo and verified
email claims. Use the bootstrap admin to create a project and invite someone by
email under **Team access**. Share the portal and API URLs with the invitee. They
can use **Team sign-in** in the connect form. Membership and tokens are scoped
per project. Admins can change roles, remove members and issue or revoke expiring
automation tokens. Removing membership takes effect on the next authenticated
request. Viewers can inspect workloads, search knowledge and read usage. Developers
can also change workloads and use project inference budgets. Automation token
values are shown once.

For an internet-facing installation, use HTTPS at the reverse proxy and leave
the API and Docker engine listeners on private interfaces. Keep the bootstrap
token in the server secret store. The current control database uses a single
SQLite node.

## Enable Kubernetes

Use a cluster administrator context to install the CRD, roles and operator. Set
`TITAN_OPERATOR_IMAGE` in your shell to the signed backend image digest from the
release workflow or an image you built and made available to this cluster. Run
these commands from the repository root in a POSIX shell.

```bash
kubectl apply -f platform/operator/namespace.yaml
kubectl apply -f platform/operator/titanservice-crd.yaml -f platform/operator/service-account.yaml -f platform/operator/deployer.yaml
kubectl set image --local -f platform/operator/deployment.yaml operator="$TITAN_OPERATOR_IMAGE" -o yaml | kubectl apply -f -
kubectl -n titan-system rollout status deployment/titan-operator
```

Configure the worker's `kubectl` context with the namespace permissions in
[deployer.yaml](../../platform/operator/deployer.yaml). The default namespace
is `titan-system`. To use the local launcher with this context, run
`python titan_dev.py --simulation --kubernetes`. For a separate host worker, use
`TITAN_DEPLOY_TARGETS=kubernetes` on the control API and controller, and set
`TITAN_KUBE_NAMESPACE` consistently.

Select **Kubernetes** in **Deployments** and supply an image accessible to the
cluster that runs as non-root with a read-only root filesystem. TITAN creates a
`TitanService` in the configured namespace and reports the observed Deployment
rollout. The workload detail shows a port-forward command for local HTTP access.
An operator can add a cluster ingress independently for shared access.

## Run a private Cloud Run preview

Cloud Launchpad includes workflow inputs on an eligible stateless Google Cloud
plan. Configure the GitHub `cloud-run-preview` environment with required reviewers
and a Workload Identity Federation trust scoped to this repository and environment.

| GitHub environment variable | Purpose |
|---|---|
| `GCP_PROJECT_ID` and `GCP_REGION` | Preview project and operator-reviewed region |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | GitHub OIDC federation provider resource name |
| `GCP_SERVICE_ACCOUNT` | Federated deployer permitted to create, inspect, invoke and delete preview services |
| `GCP_PREVIEW_RUNTIME_ACCOUNT` | Dedicated runtime identity for the preview app, with no application permissions by default |
| `TITAN_PREVIEW_IMAGE_PREFIX` | Approved public GHCR owner prefix, such as `ghcr.io/my-team/` |

Grant the deployer permission to act as the runtime service account. Enable Cloud
Run and the IAM Credentials API. Review cost and region in the plan, then open
**Cloud Run workload preview** in GitHub Actions. Enter the plan's image, port and
health path and confirm `DEPLOY_AND_DELETE_PREVIEW`. The workflow starts a private
service with zero minimum and one maximum instance, verifies it with a
service-scoped identity token, and checks deletion. If a runner is interrupted
during cleanup, use the service name `titan-preview-<run-id>-<attempt>` to verify
removal in the same project and region. [Cloud Run deployment](https://docs.cloud.google.com/run/docs/deploying) · [GitHub OIDC for Google Cloud](https://github.com/google-github-actions/auth)

## Use the AI playground

Select a project and open **AI playground**. Chat follows that project's configured
model allowlist and token budget. The offline route is available in the local
launcher. For search, ingest documents through `POST /v1/knowledge/documents` with
the same project ID and knowledge-base name you enter in the playground. Search
returns source and version citations. Non-`local` knowledge bases use project
namespaces. Existing static identities can still search legacy bases subject to
their document ACLs. Re-ingest older documents into the intended project to make
them available to new team members.

The AI process saves usage totals and successful inference metadata to
`TITAN_AI_USAGE_DATABASE` or to a `.usage.sqlite3` file next to the knowledge
database. The history contains the model, date, token counts and estimated cost.
Include the usage file in `titan-ops backup --usage PATH` to retain it during
recovery.
