# Kubernetes Platform: Incident Board (GitOps, Autoscaling, Observability)

![CI](https://github.com/Parbodh-ai/k8s-platform/actions/workflows/ci.yml/badge.svg)

A production-style Kubernetes platform built from scratch on a local **kind** cluster: a 3-tier app
(nginx web, FastAPI API, Postgres) deployed with **Helm**, delivered by **ArgoCD (GitOps)**, exposed via the
**Kubernetes Gateway API (Traefik)**, autoscaled with **HPA**, and monitored with **Prometheus + Grafana**.

## Highlights

| Result | Evidence |
|---|---|
| **19x API throughput** after adding DB connection pooling | 7,901 -> 150,101 requests in the same 4-min in-cluster load test (33 -> ~625 req/s), same 8 pods |
| **Autoscaling 2 -> 8 pods in ~30 s** under load, back to 2 about 1 min after load stops | HPA on CPU (50% of request), metrics-server |
| **Zero-downtime deploys + automatic rollback** | Rolling updates; `helm upgrade --rollback-on-failure` reverted a bad image by itself |
| **GitOps with self-heal** | Manual `kubectl scale` drift reverted by ArgoCD within seconds; deploys happen only via `git push` |
| **Data survives pod loss and full reinstall** | Postgres StatefulSet + PersistentVolumeClaim |

## AI on-call agent

The platform also runs **[oncall-agent](agent/README.md)**: when an alert fires, it collects read-only evidence,
asks Claude (AWS Bedrock) for a diagnosis, checks it against guardrails in code, and opens a **fix PR** that a
human reviews and ArgoCD deploys. Bad deploy → fix PR in ~15 s, zero downtime.

## Screenshots

**The app, served through the Gateway at `localhost:8090`**

![Incident Board app](docs/images/app.png)

**GitOps: ArgoCD resource tree (21 resources, all Synced and Healthy)**

![ArgoCD resource tree](docs/images/argocd.png)

**Autoscaling under load: HPA scales the API 2 -> 6 -> 8 pods within ~30 seconds**

![HPA scaling](docs/images/hpa-scaling.png)

**Grafana during the load test: CPU spike spread across the API pods**

![Grafana during load test](docs/images/grafana-load.png)

## Architecture

```mermaid
flowchart TB
  user[Browser] -->|localhost:8090| gw[Traefik<br/>Gateway API]
  gw -->|"/api (host: localhost)"| api[incident-api<br/>FastAPI<br/>2-8 pods]
  gw -->|"/ (host: localhost)"| web[incident-web<br/>nginx<br/>3 pods]
  gw -->|grafana.localhost| graf[Grafana]
  api -->|connection pool| pg[(Postgres<br/>StatefulSet<br/>+ PVC)]
  hpa[HPA] -->|scales| api
  ms[metrics-server] -.->|CPU| hpa
  prom[Prometheus] -.->|scrapes| api
  prom -.-> pg
  graf --> prom
  git[GitHub<br/>Helm chart] -->|watch + sync| argo[ArgoCD]
  argo -->|apply| api
  argo --> web
  argo --> pg
```

## Tech stack

| Area | Tools |
|---|---|
| Cluster | kind (1 control-plane + 2 workers), Kubernetes v1.37 |
| App | FastAPI + psycopg connection pool, nginx static frontend, Postgres 16 |
| Packaging | Helm chart (`charts/incident-board`) with configurable values |
| Delivery | ArgoCD Application with auto-sync, prune, self-heal |
| Networking | Gateway API v1.7.0 + Traefik, host- and path-based HTTPRoutes |
| Scaling | HorizontalPodAutoscaler (autoscaling/v2) + metrics-server |
| Observability | kube-prometheus-stack (Prometheus, Grafana, Alertmanager) |
| CI | GitHub Actions: gitleaks secret scan, `helm lint` + kubeconform schema validation, ruff, image build + Trivy vulnerability scan |
| Security basics | Secrets created out-of-band (never in Git), non-root API container, XSS-safe frontend rendering |

## Real problems I hit and fixed

1. **Startup race condition.** API pods became "ready" before Postgres had its table, because the table was
   created once at startup and never retried. Found via a 500 error + logs. Fix: the readiness probe now runs an
   idempotent `CREATE TABLE IF NOT EXISTS`, so a pod can't be ready without the schema.
2. **Helm reported success for a broken release.** By default Helm only checks that Kubernetes accepted the YAML.
   Fix: `--rollback-on-failure --timeout 60s`, so a bad release rolls itself back.
3. **ArgoCD vs HPA fighting over replicas.** Git said 3 replicas, the HPA wanted 8. Fix: the chart omits
   `replicas` when autoscaling is enabled, so the HPA owns that number.
4. **Overlapping routes.** A catch-all `/api` route captured traffic meant for Grafana. Fix: host-based routing,
   one hostname per app.
5. **Throughput bottleneck.** A load test showed ~33 req/s with pods at max. Grafana showed CPU spent on
   per-request DB connections. Fix: connection pooling -> **19x throughput** (approx. 4x less CPU per request).
6. **CI caught a hidden-bug risk.** The first CI run failed on ruff's `BLE001`: the readiness check caught *every* exception, so a code bug would have looked like "database not ready". Fix: catch only database errors, and pin tool versions in CI so a new linter release can't break the build unexpectedly.
7. **CI blocked a vulnerable base image.** Trivy found 3 CRITICAL, fixable CVEs (OpenSSL and brotli) in the web image: its `nginx:1.27-alpine` base sat on Alpine 3.21, which no longer gets security updates. Fix: move to the maintained `nginx:stable-alpine` base and apply the latest OS patches during the build.
8. **Right-sizing.** Monitoring showed the API over-requested CPU (~20x at idle) while Postgres was
   under-requested under load (~190% of its request).

## Load test method

In-cluster Kubernetes Job (`tools/loadtest.yaml`): 30 concurrent workers calling `GET /api/incidents`
for 4 minutes, same starting point (2 idle pods) for both runs.
Limitation: the script counts successful requests only; latency and error rate were not measured (next step: k6).

## Repository layout

```
api/                    FastAPI service + Dockerfile
web/                    nginx static frontend + Dockerfile
charts/incident-board/  Helm chart (API, web, Postgres, HTTPRoute, HPA)
argocd/                 ArgoCD Application (GitOps entry point)
platform/               Traefik, monitoring values, Grafana route
agent/                  AI on-call agent (FastAPI + Claude on Bedrock), see agent/README.md
tools/                  In-cluster load test Job + crash-loop test scenario
k8s/app/                Namespace
kind-config.yaml        Local cluster definition
```

## Run it locally (summary)

```bash
kind create cluster --config kind-config.yaml
docker build --provenance=false -t incident-api:v4 api && kind load docker-image incident-api:v4 --name platform
docker build --provenance=false -t incident-web:v3 web && kind load docker-image incident-web:v3 --name platform

kubectl apply -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.7.0/standard-install.yaml
helm install traefik traefik/traefik -n traefik --create-namespace -f platform/traefik-values.yaml

kubectl apply -f k8s/app/00-namespace.yaml
kubectl create secret generic db-secret -n incident --from-literal=DB_PASSWORD=<random>

kubectl create namespace argocd
kubectl apply -n argocd --server-side --force-conflicts -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml
kubectl apply -f argocd/incident-board.yaml
# app: http://localhost:8090
```

## What I would add next

- Secrets via External Secrets or Sealed Secrets instead of manual creation
- Push images to a registry from CI and bump chart image tags automatically (no manual `kind load`)
- Pin base images by digest and let Renovate/Dependabot propose updates, so builds are reproducible and still patched
- TLS on the Gateway, NetworkPolicies, Pod Security Standards
- Proper load testing with latency percentiles (k6)
- Deploy the same chart to a managed cluster (EKS/AKS)
