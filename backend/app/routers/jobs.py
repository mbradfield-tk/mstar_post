"""Job listing, logs, cancel and live status over WebSocket."""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app import config, jobs, tasks
from app.auth import Identity, require_manage, require_user

router = APIRouter(prefix="/api", tags=["jobs"])


def _project_owners(pid: str) -> tuple[str | None, str | None]:
    import json
    try:
        p = json.loads((config.PROJECTS_DIR / pid / "project.json").read_text())
        return p.get("owner"), p.get("created_by")
    except (OSError, ValueError):
        return None, None


def _manage(me: Identity, j: dict, what: str) -> None:
    require_manage(me, what, j.get("user"), *_project_owners(j["project"]))


class RenameRequest(BaseModel):
    label: str


@router.get("/tasks")
def list_tasks() -> list[dict]:
    return [t.public() for t in tasks.TASKS.values()]


@router.get("/jobs")
def list_jobs(project: str | None = None) -> list[dict]:
    return jobs.list_jobs(project)


@router.get("/jobs/progress")
def jobs_progress(project: str | None = None) -> dict:
    """How far the queued and running jobs are: {job id: {fraction, eta_s, stage, detail}}
    (a job whose script reports nothing and has a single step is left out)."""
    out = {}
    for j in jobs.list_jobs(project):
        if j["status"] in ("queued", "running"):
            s = jobs.progress_summary(j)
            if s is not None:
                out[j["id"]] = s
    return out


def _job(jid: str) -> dict:
    j = jobs.get_job(jid)
    if j is None:
        raise HTTPException(404, f"no job '{jid}'")
    return j


@router.get("/jobs/{jid}")
def get_job(jid: str) -> dict:
    return _job(jid)


@router.get("/jobs/{jid}/progress")
def job_progress(jid: str) -> dict:
    """The stages of a job as its script reports them (<run dir>/progress.json), or
    progress: null when it reports nothing; the Jobs tab then shows the job's steps."""
    j = _job(jid)
    d = jobs.read_progress(j)
    if d is not None and j["status"] not in ("queued", "running") and d.get("state") == "running":
        # the script was stopped before it could say so: its open stage ended with the job
        end = j["status"] if j["status"] in ("failed", "cancelled") else "done"
        d["state"], d["eta_s"] = end, None
        for s in d["stages"]:
            if s.get("status") == "running":
                s["status"], s["finished"] = end, j.get("finished_at")
    return {"id": jid, "status": j["status"], "step": j["step"], "steps": len(j["commands"]),
            "progress": d}


@router.post("/jobs/{jid}/cancel")
async def cancel(jid: str, me: Identity = Depends(require_user)) -> dict:
    _manage(me, _job(jid), "job")
    return await jobs.manager.cancel(jid)


@router.delete("/jobs/{jid}")
async def delete(jid: str, me: Identity = Depends(require_user)) -> dict:
    """Delete a finished job and all its results (run folder)."""
    _manage(me, _job(jid), "job")
    try:
        await jobs.manager.delete(jid)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"deleted": jid}


@router.patch("/jobs/{jid}")
async def rename(jid: str, body: RenameRequest, me: Identity = Depends(require_user)) -> dict:
    _job(jid)
    try:
        return await jobs.manager.rename(jid, body.label)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/jobs/{jid}/rerun")
async def rerun(jid: str, me: Identity = Depends(require_user)) -> dict:
    """Delete a finished job's results and run its commands again (as the re-running user)."""
    _manage(me, _job(jid), "job")
    try:
        return await jobs.manager.rerun(jid, me.user)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/jobs/{jid}/log")
def log(jid: str, offset: int = 0, limit: int = 256 * 1024) -> dict:
    """Up to `limit` bytes of the job log from byte `offset`; offset < 0 = its last `limit`
    bytes. {start (first byte of the text: > 0 on a tail read = earlier output was left out),
    offset (the next byte to ask for = start + bytes read), size, text}."""
    p = Path(_job(jid)["run_dir"]) / "job.log"
    if not p.is_file():
        return {"start": 0, "offset": 0, "size": 0, "text": ""}
    size = p.stat().st_size
    tail = offset < 0
    start = max(0, size - limit) if tail else min(offset, size)
    with open(p, "rb") as fh:
        fh.seek(start)
        raw = fh.read(max(8, limit))
    if tail and start > 0:  # a tail may begin inside a UTF-8 character: start at the next one
        k = 0
        while k < min(3, len(raw)) and raw[k] & 0xC0 == 0x80:
            k += 1
        start, raw = start + k, raw[k:]
    if start + len(raw) < size:  # more to come: do not cut a UTF-8 character in two
        for k in range(1, min(4, len(raw)) + 1):
            b = raw[-k]
            if b & 0xC0 != 0x80:  # the last character's first byte
                need = 1 if b < 0x80 else 2 if b >> 5 == 0b110 else 3 if b >> 4 == 0b1110 else 4
                if need > k:
                    raw = raw[:-k]
                break
    # the next offset counts the bytes read: re-encoding the decoded text would drift on
    # output that is not valid UTF-8 or on a character cut at the end of the chunk
    return {"start": start, "offset": start + len(raw), "size": size, "text": raw.decode(errors="replace")}


@router.websocket("/jobs/ws")
async def ws(sock: WebSocket):
    await sock.accept()
    jobs.manager.ws_add(sock)
    try:
        while True:
            await sock.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        jobs.manager.ws_remove(sock)
