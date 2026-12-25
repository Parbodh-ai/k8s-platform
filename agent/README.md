# oncall-agent: an AI on-call assistant that proposes fixes as pull requests

An AI agent that runs inside the cluster and answers Prometheus alerts. For each alert it collects
**read-only** evidence, asks **Claude (Haiku 4.5 on AWS Bedrock)** for a diagnosis, checks that answer
against **guardrails written in code**, and, only when a safe fix exists, opens a **GitHub pull request**.
A human reviews and merges it, and **ArgoCD** deploys it. The agent never changes the cluster itself.

It is part of [k8s-platform](../README.md) and watches that project's Incident Board app.

## Highlights

| Result | Evidence |
|---|---|
| **Alert → diagnosis → fix PR in ~15 s** | Bad image tag: alert 13:51:40, Claude diagnosis 13:51:46, PR #2 opened 13:51:55 |
| **Incident fixed with zero downtime** | PR merged → ArgoCD synced → `incident-web:v3` back; the old pods served traffic throughout |
| **About $0.003 per diagnosis** | ~1,340 input + ~250 output tokens on Claude Haiku 4.5 |
| **Knows when *not* to act** | Crash loop caused by a missing config setting → `action=none`, names `PAYMENTS_URL`, no PR |
| **Least privilege everywhere** | Read-only RBAC (no Secrets, no writes); IAM user limited to one model; GitHub token limited to one repo |
| **Every guardrail tested live** | duplicate-PR skip, "already fixed" check, revert needs image-pull evidence, HPA step limit |

## Screenshots

**A pull request written by the agent** (diagnosis, evidence, reviewer checklist):

![Agent pull request](../docs/images/agent-pr.png)

**A human rejecting an agent proposal** (load test, not real traffic):

![Agent pull request closed by a human](../docs/images/agent-pr-closed.png)

## How it works

```mermaid
flowchart LR
    P[Prometheus<br/>alert rules] -->|firing| AM[Alertmanager]
    AM -->|webhook, namespace=incident| A[oncall-agent<br/>FastAPI]
    A -->|read-only RBAC| K[Kubernetes API<br/>pods, logs, events,<br/>deployments, HPA]
    A -->|PromQL| P
    A -->|evidence bundle| B[Claude Haiku 4.5<br/>AWS Bedrock]
    B -->|JSON diagnosis| G{Guardrails<br/>in code}
    G -->|rejected| R[Rules backend<br/>fallback]
    G -->|safe fix| GH[GitHub PR<br/>values.yaml only]
    R --> GH
    GH -->|human reviews, CI green| M[Merge to main]
    M --> CD[ArgoCD sync] --> APP[Cluster fixed]
```

1. **Alert:** Prometheus rules (image pull failing, crash loop, deployment unavailable, Postgres not ready,
   API at max replicas) fire, and Alertmanager sends them to the agent's `/alerts` webhook.
2. **Evidence:** the agent reads pod status, the logs of the previous container, events (with their age),
   the owning Deployment/StatefulSet/HPA, its unhealthy pods, and namespace CPU from Prometheus. Secrets
   in logs are redacted.
3. **Diagnosis:** the evidence goes to Claude through the Bedrock **Converse API** (model-agnostic,
   temperature 0). The answer must be one JSON object: root cause, confidence, evidence quotes, and one
   action from an allowlist.
4. **Guardrails:** code checks the answer. If it fails a check, or the LLM call fails, the agent uses a
   deterministic **rules backend** instead.
5. **Proposal:** for `revert_last_change` or `raise_hpa_max`, the agent opens a PR that edits only
   `charts/incident-board/values.yaml`. It never pushes to `main`.
6. **Human + GitOps:** a person reviews the PR, CI checks it, and merging deploys it through ArgoCD.
   Closing the PR changes nothing.

## Scenarios tested live

| Scenario | What I did | Agent result | Human decision |
|---|---|---|---|
| Bad deploy | pushed web image tag `v99` (doesn't exist) | `revert_last_change`, high confidence → PR #1, PR #2 | **merged**: fixed, zero downtime |
| Two alerts, one incident | the same bad deploy fires 2 alerts | 1 PR, then `skipped - PR already opened` | n/a |
| Crash loop (config error) | app exits: `PAYMENTS_URL is not set` | `action=none`, names the missing setting, no PR | a human fixes the config |
| API at max capacity | load test pushes the HPA to 8/8 pods | `raise_hpa_max` → PR #3 (8→12), PR #4 (8→10) | #3 merged then rolled back; **#4 closed: load test, not real traffic** |

## Guardrails

| Guardrail | Why |
|---|---|
| Action **allowlist**: `revert_last_change`, `raise_hpa_max`, `none` | the AI can only choose from safe, reviewed actions |
| Target must be an object **from this alert** | stops the AI from "fixing" something unrelated |
| `revert_last_change` needs **image-pull evidence** | a revert can't fix a crash or a config error (found in testing) |
| Revert only if the last values commit **introduced the failing tag** and it's still on `main` | never revert an unrelated or already-fixed change |
| `raise_hpa_max`: **at most +2 per PR**, never above **12** | small steps, then watch (found in testing) |
| **Duplicate guard** + repeat alerts skipped for 30 min | one PR per incident, no re-paying for the same diagnosis |
| Evidence is marked **untrusted data**, capped at 12,000 chars | prompt-injection defence; bounded cost |
| Output validated; on any failure → **rules backend** | the agent keeps working if Bedrock is down or the answer is invalid |
| PRs edit **only `values.yaml`**; `PR_ENABLED` kill switch | small blast radius; one switch turns PRs off |
| **Human merge + CI** before anything is deployed | the AI proposes, a person decides |

## Real problems I found and fixed

| Problem found in testing | Fix |
|---|---|
| Alerts carried the **metrics exporter's** pod name → evidence lookup 404 → "unable to diagnose" | alert rules aggregate with `max by (...)`; the agent falls back to Deployment/StatefulSet evidence |
| Claude trusted **old events** after the database had recovered | events carry `last_seen`; the prompt says current state outranks history |
| Claude found the crash cause (`PAYMENTS_URL`) but chose **revert**, 2 of 3 times | prompt decision rules **plus** a code guardrail: revert needs image-pull evidence. Only the "already fixed" check stopped it from re-deploying the broken `v99` |
| Claude jumped straight to the ceiling (**8→12**) | `raise_hpa_max` limited to +2 per PR; the next proposal was 8→10 |
| Claude saw the `loadtest` pod and still called it "genuine demand" | not fixed in code; this is the reason a human approves every PR |
| Alertmanager re-sends firing alerts → **duplicate diagnoses** | repeat notifications skipped for 30 min |

**Lesson:** an explanation can be right while the action is wrong. Enforce the important rules in code,
not only in the prompt.

## Security

- **Kubernetes:** ServiceAccount `oncall-agent` with a read-only Role in `incident`. Verified with
  `kubectl auth can-i`: can read pods and logs; **cannot** read Secrets, delete pods, or read other namespaces.
- **AWS:** dedicated IAM user whose policy allows only `bedrock:InvokeModel` on one inference profile
  (and its underlying models), nothing else.
- **GitHub:** fine-grained token, one repository, Contents + Pull requests only, 30-day expiry.
- Credentials live in Kubernetes Secrets (entered with a hidden prompt), never in Git, chat or images.
  CI runs gitleaks and Trivy on every push.

## Tech stack

Python 3.12, FastAPI, kubernetes client, boto3 (Bedrock Converse API), Claude Haiku 4.5
(`au.` cross-region inference profile), Prometheus + Alertmanager (kube-prometheus-stack),
GitHub REST API, ArgoCD, Helm, kind.

## Files

```
agent/
  app.py         webhook, evidence collection, redaction, repeat-alert skip
  brain.py       prompt, Bedrock call, rules backend, guardrails (validate)
  pr.py          GitHub PRs: revert / raise HPA max, "already fixed" + duplicate guards
  rbac.yaml      read-only ServiceAccount, Role, RoleBinding
  k8s.yaml       Namespace, Deployment, Service
  Dockerfile     python:3.12-slim, non-root
charts/incident-board/templates/alerts.yaml   PrometheusRule (5 alerts)
platform/monitoring-values.yaml               Alertmanager route to the agent
tools/crashloop.yaml, tools/loadtest.yaml     test scenarios
```

## Run it (on top of k8s-platform)

```powershell
kubectl apply -f agent/rbac.yaml
# Create two Secrets in namespace "agent", typing each value at a hidden prompt
# (Read-Host -AsSecureString), never on the command line or in a file:
#   bedrock-creds: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
#   github-token:  GITHUB_TOKEN
docker build --provenance=false -t oncall-agent:v7 agent
kind load docker-image oncall-agent:v7 --name platform
kubectl apply -f agent/k8s.yaml
kubectl logs -n agent deploy/oncall-agent -f    # watch ALERT / EVIDENCE / DIAGNOSIS / PROPOSAL
```

Set `LLM_BACKEND=rules` to run without AWS, or `PR_ENABLED=false` to diagnose without opening PRs.

## Known limits and next steps

- **Long-lived AWS keys** → on EKS, use IRSA or EKS Pod Identity (short-lived credentials, no keys).
- **Personal access token** → a **GitHub App** as the bot identity, so the agent's PRs are clearly not mine
  (separation of duties) and branch protection can require a human approval.
- Duplicate/repeat state is **in memory** (lost on restart, one replica) → check GitHub for open agent PRs.
- The agent doesn't know which traffic is a test → label test workloads and include that in the evidence.
- An **offline eval set** of recorded incidents, to score Claude against the rules backend before
  changing the prompt or model.
