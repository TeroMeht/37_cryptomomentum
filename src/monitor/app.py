"""Read-only viewer for runner.db.

Run from the project root:
    uv run uvicorn monitor.app:app --app-dir src --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from storage import db

INDEX = Path(__file__).parent / "static" / "index.html"

app = FastAPI(title="Runner viewer")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(INDEX, headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status() -> dict:
    hb = db.get_heartbeat()
    runs = db.latest_runs(30)
    sig = db.last_signal()
    pos = next((r for r in runs if r.position), None)
    return {
        "heartbeat": hb.to_dict() if hb else None,
        "last_run": runs[0].to_dict() if runs else None,
        "last_signal": sig.to_dict() if sig else None,
        "position": pos.position if pos else None,
        "position_as_of": pos.started_utc if pos else None,
    }


@app.get("/api/params")
def params() -> dict[str, str]:
    """Strategy and execution settings, as published by the runner."""
    return db.get_params()


@app.get("/api/candles")
def candles(limit: int = 300, inst_id: str | None = None,
            interval: str | None = None) -> list[dict]:
    """Stored closed candles, newest first. Defaults to the runner's instrument and interval."""
    p = db.get_params()
    if not inst_id:
        hb = db.get_heartbeat()
        inst_id = p.get("inst_id") or (hb.inst_id if hb else None)
    if not inst_id:
        return []
    interval = interval or p.get("interval", "4h")
    return [c.to_dict() for c in db.latest_candles(inst_id, interval, limit)]


@app.get("/api/signals")
def signals(limit: int = 120) -> list[dict]:
    return [s.to_dict() for s in db.latest_signals(limit)]


@app.get("/api/runs")
def runs(limit: int = 30) -> list[dict]:
    return [r.to_dict() for r in db.latest_runs(limit)]


@app.get("/api/trades")
def trades(limit: int = 50) -> list[dict]:
    return [t.to_dict() for t in db.latest_trades(limit)]


@app.get("/api/events")
def events(limit: int = 30) -> list[dict]:
    return [e.to_dict() for e in db.recent_events(limit)]