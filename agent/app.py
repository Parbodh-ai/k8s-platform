# oncall-agent - session 1: receive Alertmanager webhooks and remember them
import logging
from collections import deque
from datetime import datetime, timezone

from fastapi import FastAPI, Request

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("oncall-agent")

app = FastAPI(title="oncall-agent")
RECENT = deque(maxlen=50)  # last 50 alerts, newest first (in memory for now)


@app.get("/healthz")
def healthz():
    return {"status": "alive"}


@app.post("/alerts")
async def receive_alerts(request: Request):
    # Alertmanager sends a batch: {"status": ..., "alerts": [ {labels, annotations, startsAt, ...}, ... ]}
    payload = await request.json()
    alerts = payload.get("alerts", [])
    for a in alerts:
        labels = a.get("labels", {})
        item = {
            "received_at": datetime.now(timezone.utc).isoformat(),
            "status": a.get("status"),  # firing | resolved
            "alertname": labels.get("alertname"),
            "namespace": labels.get("namespace"),
            "summary": a.get("annotations", {}).get("summary"),
            "labels": labels,
            "starts_at": a.get("startsAt"),
        }
        RECENT.appendleft(item)
        log.info("ALERT %s %s ns=%s - %s", item["status"], item["alertname"], item["namespace"], item["summary"])
    return {"received": len(alerts)}


@app.get("/alerts")
def list_alerts():
    return list(RECENT)
