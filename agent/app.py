# oncall-agent - session 5c: HPA raises limited to +2 per PR. session 5b: skip repeat notifications of the same alert. session 5: robust evidence (exporter pod labels, event ages, unhealthy pods). session 4: + fix proposals as GitHub PRs (pr.py). session 3: + diagnosis (brain.py). session 2: on every FIRING alert, collect read-only evidence
# (Kubernetes + Prometheus), redact anything secret-looking, and keep the bundle.
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

from fastapi import BackgroundTasks, FastAPI, Request
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from brain import diagnose
from pr import propose

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("oncall-agent")

PROM_URL = os.environ.get("PROM_URL", "http://monitoring-kube-prometheus-prometheus.monitoring.svc:9090")
LOG_LINES = int(os.environ.get("LOG_LINES", "50"))

config.load_incluster_config()  # uses this pod's ServiceAccount token (read-only RBAC)
core = client.CoreV1Api()
apps = client.AppsV1Api()
autoscaling = client.AutoscalingV2Api()

app = FastAPI(title="oncall-agent")
RECENT = deque(maxlen=50)  # raw alerts, newest first
EVIDENCE = deque(maxlen=20)  # evidence bundles, newest first
INVESTIGATED = {}  # alert fingerprint -> when we last investigated it
REPEAT_SECONDS = 30 * 60  # Alertmanager re-sends a firing group; don't re-diagnose (and re-pay) within 30 min

# anything that looks like a credential is masked BEFORE it is stored (and later, before any LLM sees it)
REDACTIONS = [
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\b(\s*[=:]\s*)\S+"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)bearer\s+[a-z0-9._\-]+"), "Bearer [REDACTED]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"postgres(ql)?://[^\s:/]+:[^\s@]+@"), "postgresql://[REDACTED]@"),
]


def redact(text):
    if not text:
        return text
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def now():
    return datetime.now(timezone.utc).isoformat()


# ---------- Prometheus ----------
def prom(query):
    url = PROM_URL + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.load(resp)
        return [{"labels": s["metric"], "value": s["value"][1]} for s in data["data"]["result"]][:10]
    except (OSError, ValueError, KeyError) as err:
        return f"(prometheus query failed: {err})"


# ---------- Kubernetes (read-only) ----------
def pod_facts(ns, name):
    pod = core.read_namespaced_pod(name, ns)
    containers = []
    for cs in pod.status.container_statuses or []:
        waiting = cs.state.waiting if cs.state else None
        last = cs.last_state.terminated if cs.last_state else None
        containers.append(
            {
                "name": cs.name,
                "image": cs.image,
                "ready": cs.ready,
                "restarts": cs.restart_count,
                "waiting_reason": waiting.reason if waiting else None,
                "waiting_message": redact(waiting.message) if waiting else None,
                "last_terminated_reason": last.reason if last else None,
                "last_exit_code": last.exit_code if last else None,
            }
        )
    return {"name": name, "phase": pod.status.phase, "node": pod.spec.node_name, "containers": containers}, pod


def deployment_summary(d):
    return {
        "name": d.metadata.name,
        "desired": d.spec.replicas,
        "available": d.status.available_replicas or 0,
        "unavailable": d.status.unavailable_replicas or 0,
        "images": [c.image for c in d.spec.template.spec.containers],
        "revision": (d.metadata.annotations or {}).get("deployment.kubernetes.io/revision"),
    }


def deployment_of_pod(ns, pod):
    # pod -> ReplicaSet -> Deployment, following ownerReferences
    rs_ref = next((o for o in pod.metadata.owner_references or [] if o.kind == "ReplicaSet"), None)
    if not rs_ref:
        return None
    rs = apps.read_namespaced_replica_set(rs_ref.name, ns)
    dep_ref = next((o for o in rs.metadata.owner_references or [] if o.kind == "Deployment"), None)
    if not dep_ref:
        return None
    return deployment_summary(apps.read_namespaced_deployment(dep_ref.name, ns))


def _age(ts):
    # "how long ago" - so old events are not mistaken for the current state
    if not ts:
        return None
    secs = int((datetime.now(timezone.utc) - ts).total_seconds())
    return f"{secs // 60}m ago" if secs >= 60 else f"{secs}s ago"


def _seen(e):
    return e.last_timestamp or e.event_time or e.metadata.creation_timestamp


def events_for(ns, kind, name, limit=10):
    ev = core.list_namespaced_event(ns, field_selector=f"involvedObject.kind={kind},involvedObject.name={name}")
    items = sorted(ev.items, key=_seen, reverse=True)
    return [
        {"type": e.type, "reason": e.reason, "count": e.count, "last_seen": _age(_seen(e)), "message": redact(e.message)}
        for e in items[:limit]
    ]


def unhealthy_pods(ns, match_labels, limit=3):
    # for object-level alerts (e.g. a Deployment): which of its pods are not ready, and why
    selector = ",".join(f"{k}={v}" for k, v in (match_labels or {}).items())
    pods = core.list_namespaced_pod(ns, label_selector=selector).items
    bad = [
        p for p in pods
        if p.status.phase != "Running" or not all(cs.ready for cs in (p.status.container_statuses or []))
    ]
    return [pod_facts(ns, p.metadata.name)[0] for p in bad[:limit]]


def recent_logs(ns, pod_name, container):
    out = {}
    for previous in (False, True):  # current logs, and the crashed container's logs (if it restarted)
        key = "previous" if previous else "current"
        try:
            text = core.read_namespaced_pod_log(
                pod_name, ns, container=container, tail_lines=LOG_LINES, previous=previous
            )
            out[key] = redact(text)
        except ApiException as err:
            out[key] = f"(no logs: {err.reason})"
    return out


# ---------- the evidence bundle ----------
def build_evidence(alert):
    labels = alert.get("labels", {})
    ns = labels.get("namespace")
    bundle = {
        "collected_at": now(),
        "alert": {
            "name": labels.get("alertname"),
            "summary": redact(alert.get("annotations", {}).get("summary")),
            "starts_at": alert.get("startsAt"),
            "labels": labels,
        },
        "facts": {},
        "errors": [],
    }
    facts = bundle["facts"]
    pod_name = labels.get("pod")
    if pod_name:
        try:
            facts["pod"], pod = pod_facts(ns, pod_name)
            facts["deployment"] = deployment_of_pod(ns, pod)
            sts_ref = next((o for o in pod.metadata.owner_references or [] if o.kind == "StatefulSet"), None)
            if sts_ref:
                s = apps.read_namespaced_stateful_set(sts_ref.name, ns)
                facts["statefulset"] = {"name": s.metadata.name, "desired": s.spec.replicas, "ready": s.status.ready_replicas or 0}
            facts["events"] = events_for(ns, "Pod", pod_name)
            container = labels.get("container") or next((c["name"] for c in facts["pod"]["containers"]), None)
            if container:
                facts["logs"] = recent_logs(ns, pod_name, container)
            facts["metrics"] = {
                "restarts_15m": prom(f'sum(increase(kube_pod_container_status_restarts_total{{namespace="{ns}",pod="{pod_name}"}}[15m]))'),
                "cpu_cores_5m": prom(f'sum(rate(container_cpu_usage_seconds_total{{namespace="{ns}",pod="{pod_name}",container!=""}}[5m]))'),
            }
        except ApiException as err:
            # e.g. the "pod" label belongs to the exporter (kube-state-metrics), not to the app
            bundle["errors"].append(f"pod {pod_name}: kubernetes API {err.status} {err.reason} - using object-level evidence")
            facts.pop("pod", None)
    try:
        if "pod" not in facts:
            if labels.get("deployment"):
                d = apps.read_namespaced_deployment(labels["deployment"], ns)
                facts["deployment"] = deployment_summary(d)
                facts["unhealthy_pods"] = unhealthy_pods(ns, d.spec.selector.match_labels)
                facts["events"] = events_for(ns, "Deployment", labels["deployment"])
            elif labels.get("statefulset"):
                s = apps.read_namespaced_stateful_set(labels["statefulset"], ns)
                facts["statefulset"] = {"name": s.metadata.name, "desired": s.spec.replicas, "ready": s.status.ready_replicas or 0}
                facts["unhealthy_pods"] = unhealthy_pods(ns, s.spec.selector.match_labels)
                facts["events"] = events_for(ns, "StatefulSet", labels["statefulset"])
            elif labels.get("horizontalpodautoscaler"):
                h = autoscaling.read_namespaced_horizontal_pod_autoscaler(labels["horizontalpodautoscaler"], ns)
                facts["hpa"] = {
                    "name": h.metadata.name,
                    "min": h.spec.min_replicas,
                    "max": h.spec.max_replicas,
                    "current": h.status.current_replicas,
                    "desired": h.status.desired_replicas,
                }
        if ns:
            facts["namespace_cpu_cores_5m"] = prom(
                f'sum by (pod) (rate(container_cpu_usage_seconds_total{{namespace="{ns}",container!=""}}[5m]))'
            )
    except ApiException as err:
        bundle["errors"].append(f"kubernetes API {err.status}: {err.reason}")
    return bundle


def collect(alert):
    bundle = build_evidence(alert)
    log.info("EVIDENCE collected for %s (errors: %d)", bundle["alert"]["name"], len(bundle["errors"]))
    bundle["diagnosis"] = d = diagnose(bundle)
    log.info(
        "DIAGNOSIS [%s] action=%s target=%s confidence=%s - %s",
        d.get("backend"), d["action"]["type"], d["action"].get("target"), d.get("confidence"), d.get("root_cause"),
    )
    if d["action"]["type"] != "none":
        bundle["proposal"] = p = propose(bundle, d, redact)
        log.info("PROPOSAL %s - %s", p.get("status"), p.get("url") or p.get("reason"))
    EVIDENCE.appendleft(bundle)


# ---------- HTTP endpoints ----------
@app.get("/healthz")
def healthz():
    return {"status": "alive"}


@app.post("/alerts")
async def receive_alerts(request: Request, background: BackgroundTasks):
    payload = await request.json()
    alerts = payload.get("alerts", [])
    for a in alerts:
        labels = a.get("labels", {})
        item = {
            "received_at": now(),
            "status": a.get("status"),
            "alertname": labels.get("alertname"),
            "namespace": labels.get("namespace"),
            "summary": redact(a.get("annotations", {}).get("summary")),
        }
        RECENT.appendleft(item)
        log.info("ALERT %s %s ns=%s - %s", item["status"], item["alertname"], item["namespace"], item["summary"])
        fp = a.get("fingerprint") or f"{item['alertname']}|{sorted(labels.items())}"
        if item["status"] != "firing":
            INVESTIGATED.pop(fp, None)  # resolved: investigate again if it ever comes back
        elif time.time() - INVESTIGATED.get(fp, 0) < REPEAT_SECONDS:
            log.info("ALERT repeat %s - already investigated, skipping", item["alertname"])
        else:
            INVESTIGATED[fp] = time.time()
            background.add_task(collect, a)  # reply to Alertmanager fast; investigate in the background
    return {"received": len(alerts)}


@app.get("/alerts")
def list_alerts():
    return list(RECENT)


@app.get("/evidence")
def list_evidence():
    return list(EVIDENCE)


@app.get("/evidence/latest")
def latest_evidence():
    return EVIDENCE[0] if EVIDENCE else {}
