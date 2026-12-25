# incident board API - FastAPI + Postgres
# settings come from environment variables (in k8s: ConfigMap + Secret)
import os
import socket

from fastapi import FastAPI, HTTPException
from psycopg import Error as DBError
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel

DSN = (
    f"host={os.environ.get('DB_HOST', 'localhost')} "
    f"dbname={os.environ.get('DB_NAME', 'incidents')} "
    f"user={os.environ.get('DB_USER', 'app')} "
    f"password={os.environ.get('DB_PASSWORD', '')} "
    "connect_timeout=3"
)
POD = socket.gethostname()  # shows WHICH pod answered = proof of load balancing

# v3: keep up to 10 connections open and REUSE them, instead of opening a new one per request.
# 8 pods x 10 = 80 connections max, safely under Postgres' default limit of 100.
pool = ConnectionPool(DSN, min_size=1, max_size=10, open=True)

SCHEMA = """CREATE TABLE IF NOT EXISTS incidents (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    severity TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT now())"""

app = FastAPI(title="incident-board-api")


class IncidentIn(BaseModel):
    title: str
    severity: str = "low"  # low / medium / high


def db():
    # borrow a connection from the pool; it goes back to the pool after the "with" block
    return pool.connection(timeout=5)


@app.get("/healthz")
def healthz():
    # liveness: is the process alive? does NOT check the DB on purpose
    return {"status": "alive", "pod": POD}


@app.get("/readyz")
def readyz():
    # readiness: DB reachable AND schema present (idempotent, safe to repeat)
    try:
        with db() as conn:
            conn.execute(SCHEMA)
        return {"status": "ready", "pod": POD}
    except (DBError, PoolTimeout) as err:  # only DB problems mean "not ready"
        raise HTTPException(status_code=503, detail="database not ready") from err


@app.get("/api/incidents")
def list_incidents():
    with db() as conn:
        rows = conn.execute(
            "SELECT id, title, severity, created_at FROM incidents ORDER BY id DESC LIMIT 50"
        ).fetchall()
    return {
        "pod": POD,
        "incidents": [
            {"id": r[0], "title": r[1], "severity": r[2], "created_at": r[3].isoformat()}
            for r in rows
        ],
    }


@app.post("/api/incidents", status_code=201)
def create_incident(item: IncidentIn):
    if item.severity not in ("low", "medium", "high"):
        raise HTTPException(status_code=400, detail="severity must be low, medium or high")
    with db() as conn:
        new_id = conn.execute(
            "INSERT INTO incidents (title, severity) VALUES (%s, %s) RETURNING id",
            (item.title, item.severity),
        ).fetchone()[0]
    return {"id": new_id, "pod": POD}

