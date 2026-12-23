"""Background job queue: SQLite records, detached subprocesses, log files.

A job runs a list of commands sequentially in its own process group, with
stdout/stderr appended to <run dir>/job.log. Status changes are broadcast to
WebSocket subscribers. Jobs of tasks marked `parallel` (one job per case) have a
queue of their own and run side by side. A script may report how far it is in
<run dir>/progress.json (read_progress).
"""
from __future__ import annotations

import asyncio
import getpass
import json
import os
import re
import shutil
import signal
import sqlite3
import time
import uuid
from pathlib import Path

from app import config
from app.paths import under

_COLS = ("id", "project", "task", "label", "status", "commands", "run_dir",
         "created_at", "started_at", "finished_at", "returncode", "pid", "step",
         "params", "error", "user")
_KILL_GRACE_S = 10.0
PROGRESS_FILE = "progress.json"
_PROGRESS_MAX = 512 * 1024


def pool_of(task: str) -> str:
    """The queue a task's jobs wait in: "parallel" (one job per case, side by side) or "main"."""
    from app import tasks as _tasks
    t = _tasks.TASKS.get(task)
    return "parallel" if t is not None and t.parallel else "main"


def pool_limits() -> dict[str, int]:
    return {"main": config.MAX_JOBS, "parallel": config.MAX_PARALLEL_JOBS}


def read_progress(j: dict) -> dict | None:
    """What the job's script reports about itself in <run dir>/progress.json: {state, fraction,
    eta_s, stages: [{id, label, status, fraction, detail, started, finished}], series: [...]}.
    None when the script writes no such file (or it cannot be read at this moment)."""
    f = Path(j["run_dir"]) / PROGRESS_FILE
    try:
        if f.stat().st_size > _PROGRESS_MAX:
            return None
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("stages"), list):
        return None
    # the file of an earlier attempt (the job was queued again) says nothing about this one
    if j.get("started_at") and isinstance(d.get("updated"), (int, float)) and d["updated"] < j["started_at"] - 5:
        return None
    return d


def progress_summary(j: dict) -> dict | None:
    """The line of a job in a list: overall fraction, time left and the stage it is in."""
    d = read_progress(j)
    if d is None:
        n = len(j["commands"])
        if j["status"] != "running" or n < 2:
            return None
        return {"fraction": j["step"] / n, "eta_s": None, "stage": f"step {j['step'] + 1} of {n}", "detail": ""}
    stage = next((s for s in d["stages"] if s.get("status") == "running"), None)
    return {"fraction": d.get("fraction"), "eta_s": d.get("eta_s"),
            "stage": stage.get("label", "") if stage else "", "detail": stage.get("detail", "") if stage else ""}


def clean_user(name: str | None) -> str:
    """Display name of the person who started a job (printable, <= 64 chars) or,
    without one, the account running the server."""
    n = re.sub(r"[^\w .@'\-]", "", (name or "").strip())[:64].strip()
    if n:
        return n
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def runs_as_user(user: str | None) -> bool:
    """True when this job's processes must be started as `user` through the
    root-installed launcher (hosted mode, user other than the service account)."""
    return config.HELPER_MODE == "sudo" and bool(user) and user != clean_user(None)


def make_shared_dir(d: Path) -> None:
    """Create a run folder that both the service account and the job's user can
    write to: group-writable with setgid (the service runs with group `mstar`)."""
    d.mkdir(parents=True, exist_ok=True)
    if config.HELPER_MODE == "sudo":
        try:
            os.chmod(d, 0o2775)
        except OSError:
            pass


def launcher_argv(task: str, argv: list[str], user: str) -> list[str]:
    """`sudo -n -u user run --task <task> -- <args>`: the launcher supplies the
    interpreter and script of the task itself (custom_script passes both). Tasks
    sharing a script (dispersion -> stats_summary) use that task's launcher id."""
    from app import tasks as _tasks
    t = _tasks.TASKS.get(task)
    lid = (t.launcher if t and t.launcher else task)
    args = argv if task == "custom_script" else argv[2:]
    return [*config.SUDO, "-u", user, str(config.HELPER_DIR / "run"), "--task", lid, "--", *args]


def launcher_missing(task: str, user: str | None) -> str | None:
    """Hosted mode: why the root-installed launcher cannot start this task for `user` (its
    command is not in helper.conf yet: the calculation is newer than the installed
    configuration), else None."""
    if not runs_as_user(clean_user(user)) or task == "custom_script":
        return None
    from app import tasks as _tasks
    t = _tasks.TASKS.get(task)
    lid = t.launcher if t and t.launcher else task
    conf = Path(os.environ.get("MSTAR_POST_HELPER_CONF") or "/etc/mstar_post/helper.conf")
    try:
        known = json.loads(conf.read_text()).get("tasks") or {}
    except (OSError, ValueError):
        return None
    if lid in known:
        return None
    return (f"the job launcher of this server does not know the calculation '{lid}' yet: "
            "an administrator must run `sudo deploy/update_helpers.sh` once")


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init_db() -> None:
    with _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, project TEXT, task TEXT, label TEXT, status TEXT,
            commands TEXT, run_dir TEXT, created_at REAL, started_at REAL,
            finished_at REAL, returncode INTEGER, pid INTEGER, step INTEGER,
            params TEXT, error TEXT, user TEXT)""")
        if "user" not in {r[1] for r in c.execute("PRAGMA table_info(jobs)")}:  # older databases
            c.execute("ALTER TABLE jobs ADD COLUMN user TEXT")


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["commands"] = json.loads(d["commands"] or "[]")
    d["params"] = json.loads(d["params"] or "{}")
    return d


def get_job(job_id: str) -> dict | None:
    with _conn() as c:
        return _row(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def list_jobs(project: str | None = None) -> list[dict]:
    with _conn() as c:
        q = "SELECT * FROM jobs" + (" WHERE project=?" if project else "") \
            + " ORDER BY created_at DESC"
        return [_row(r) for r in c.execute(q, (project,) if project else ())]


def unique_label(project: str, label: str) -> str:
    """label, or label #2, #3, ... if another job of the project already has it."""
    taken = {j["label"] for j in list_jobs(project)}
    out, i = label, 2
    while out in taken:
        out, i = f"{label} #{i}", i + 1
    return out


def _update(job_id: str, **kw) -> None:
    with _conn() as c:
        c.execute(f"UPDATE jobs SET {', '.join(f'{k}=?' for k in kw)} WHERE id=?",
                  (*kw.values(), job_id))


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


def _is_job_process(j: dict) -> bool:
    """True when the stored PID still is this job's process: it runs in the job's run
    folder (or, when its cwd cannot be read, was started with it on the command line).
    A PID reused by something else after a reboot must never be signalled."""
    if not _pid_alive(j["pid"]):
        return False
    run = str(j["run_dir"])
    try:
        cwd = os.readlink(f"/proc/{j['pid']}/cwd")
        return cwd == run or cwd.startswith(run + "/")
    except OSError:  # sudo-launched job: /proc/<pid>/cwd is root's
        pass
    try:
        return run in Path(f"/proc/{j['pid']}/cmdline").read_bytes().decode(errors="replace")
    except OSError:
        return False


def _clear_run_dir(j: dict, recreate: bool) -> Path:
    """Delete a job's run folder (only inside the projects folder); with
    recreate, make it and the commands' working folders again."""
    run = Path(j["run_dir"]).resolve()
    base = config.PROJECTS_DIR.resolve()
    if run == base or not under(run, base):
        raise ValueError(f"run folder {run} is not inside {base}")
    shutil.rmtree(run, ignore_errors=True)
    if recreate:
        make_shared_dir(run)
        for cmd in j["commands"]:
            cwd = cmd.get("cwd")
            if cwd and under(Path(cwd).resolve(), run):
                make_shared_dir(Path(cwd))
    return run


class JobManager:
    def __init__(self) -> None:
        self._sockets: set = set()
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancel: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._clearing: set[str] = set()  # jobs whose run folder is being removed in a thread
        self._started = False

    async def startup(self) -> None:
        init_db()
        for j in list_jobs():
            if j["status"] == "running":
                if _is_job_process(j):  # orphaned by a backend restart
                    try:
                        os.killpg(j["pid"], signal.SIGTERM)
                    except OSError:
                        pass
                _update(j["id"], status="failed", finished_at=time.time(),
                        error="interrupted by a backend restart")
        self._started = True
        await self._dispatch()

    async def shutdown(self) -> None:
        self._started = False
        for jid in list(self._procs):
            self._kill(jid, signal.SIGTERM)
        for t in list(self._tasks):
            t.cancel()

    async def submit(self, project: str, task: str, label: str,
                     commands: list[dict], run_dir: Path, params: dict,
                     user: str | None = None) -> dict:
        jid = uuid.uuid4().hex[:12]
        user = clean_user(user)
        run_dir.mkdir(parents=True, exist_ok=True)
        with _conn() as c:
            c.execute(f"INSERT INTO jobs ({', '.join(_COLS)}) VALUES "
                      f"({', '.join('?' * len(_COLS))})",
                      (jid, project, task, label, "queued", json.dumps(commands),
                       str(run_dir), time.time(), None, None, None, None, 0,
                       json.dumps(params), None, user))
        (run_dir / "job.json").write_text(json.dumps(
            {"id": jid, "task": task, "label": label, "user": user, "params": params,
             "commands": commands}, indent=2))
        await self._broadcast(jid)
        await self._dispatch()
        return get_job(jid)

    async def cancel(self, jid: str) -> dict | None:
        j = get_job(jid)
        if j is None:
            return None
        if j["status"] == "queued":
            _update(jid, status="cancelled", finished_at=time.time())
            await self._broadcast(jid)
        elif j["status"] == "running":
            self._cancel.add(jid)
            self._kill(jid, signal.SIGTERM)
            t = asyncio.create_task(self._kill_later(jid))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
        return get_job(jid)

    def ws_add(self, ws) -> None:
        self._sockets.add(ws)

    def ws_remove(self, ws) -> None:
        self._sockets.discard(ws)

    async def delete(self, jid: str) -> None:
        """Remove a finished job and its run folder (removed in a thread: a run folder can
        hold gigabytes and must not stall the event loop)."""
        j = self._idle(jid)
        self._clearing.add(jid)
        try:
            await asyncio.to_thread(_clear_run_dir, j, False)
            with _conn() as c:
                c.execute("DELETE FROM jobs WHERE id=?", (jid,))
        finally:
            self._clearing.discard(jid)
        for ws in list(self._sockets):
            try:
                await ws.send_json({"type": "job_deleted", "id": jid, "project": j["project"]})
            except Exception:
                self._sockets.discard(ws)

    async def rerun(self, jid: str, user: str | None = None) -> dict:
        """Delete a finished job's outputs and queue its commands again; the job
        is then attributed to the user re-running it."""
        j = self._idle(jid)
        user = clean_user(user)
        self._clearing.add(jid)
        try:
            run = await asyncio.to_thread(_clear_run_dir, j, True)
            (run / "job.json").write_text(json.dumps(
                {"id": jid, "task": j["task"], "label": j["label"], "user": user,
                 "params": j["params"], "commands": j["commands"]}, indent=2))
            _update(jid, status="queued", created_at=time.time(), started_at=None,
                    finished_at=None, returncode=None, pid=None, step=0, error=None, user=user)
        finally:
            self._clearing.discard(jid)
        await self._broadcast(jid)
        await self._dispatch()
        return get_job(jid)

    async def rename(self, jid: str, label: str) -> dict:
        """Set a job's label (unique within its project)."""
        j = get_job(jid)
        if j is None:
            raise KeyError(jid)
        label = label.strip()
        if not label:
            raise ValueError("name must not be empty")
        if any(o["label"] == label and o["id"] != jid for o in list_jobs(j["project"])):
            raise RuntimeError(f"another job is already named '{label}'")
        _update(jid, label=label)
        meta = Path(j["run_dir"]) / "job.json"
        try:
            d = json.loads(meta.read_text())
            d["label"] = label
            meta.write_text(json.dumps(d, indent=2))
        except (OSError, ValueError):
            pass
        await self._broadcast(jid)
        return get_job(jid)

    def _idle(self, jid: str) -> dict:
        j = get_job(jid)
        if j is None:
            raise KeyError(jid)
        if j["status"] in ("queued", "running"):
            raise RuntimeError("job is still active; cancel it first")
        if jid in self._clearing:
            raise RuntimeError("job is already being deleted or re-run")
        return j

    # -- internals ---------------------------------------------------------

    async def _broadcast(self, jid: str) -> None:
        j = get_job(jid)
        if j is None:
            return
        for ws in list(self._sockets):
            try:
                await ws.send_json({"type": "job", "job": j})
            except Exception:
                self._sockets.discard(ws)

    async def _dispatch(self) -> None:
        if not self._started:
            return
        every = list_jobs()
        free = pool_limits()
        for j in every:
            if j["status"] == "running":
                free[pool_of(j["task"])] -= 1
        for j in sorted((j for j in every if j["status"] == "queued"), key=lambda j: j["created_at"]):
            pool = pool_of(j["task"])
            if free[pool] <= 0:
                continue
            free[pool] -= 1
            _update(j["id"], status="running", started_at=time.time())
            t = asyncio.create_task(self._run(j["id"]))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

    def _kill(self, jid: str, sig: int) -> None:
        p = self._procs.get(jid)
        if p is not None and p.returncode is None:
            try:
                os.killpg(p.pid, sig)  # reaches sudo (same real uid), which relays to the job
            except OSError:
                pass
            j = get_job(jid)
            if j and runs_as_user(j.get("user")):  # the user's own processes in the group
                from app import fsops
                fsops.try_run_as(j["user"], "kill", pgid=p.pid, sig=int(sig))

    async def _kill_later(self, jid: str) -> None:
        await asyncio.sleep(_KILL_GRACE_S)
        self._kill(jid, signal.SIGKILL)

    async def _run(self, jid: str) -> None:
        j = get_job(jid)
        await self._broadcast(jid)
        log = Path(j["run_dir"]) / "job.log"
        status, rc, err = "done", 0, None
        failed_steps, aborted = 0, False
        try:
            for i, cmd in enumerate(j["commands"]):
                if jid in self._cancel:
                    break
                _update(jid, step=i)
                # a step of another script names the launcher it runs under (cmd["launcher"])
                argv = launcher_argv(cmd.get("launcher") or j["task"], cmd["argv"], j["user"]) \
                    if runs_as_user(j.get("user")) else cmd["argv"]
                with open(log, "ab") as fh:
                    fh.write(f"\n$ {' '.join(argv)}\n".encode())
                    fh.flush()
                    p = await asyncio.create_subprocess_exec(
                        *argv, cwd=cmd.get("cwd") or j["run_dir"],
                        stdout=fh, stderr=asyncio.subprocess.STDOUT,
                        stdin=asyncio.subprocess.DEVNULL, start_new_session=True,
                        env={**os.environ, "PYTHONUNBUFFERED": "1",
                             "MPLBACKEND": "Agg", **cmd.get("env", {})})
                self._procs[jid] = p
                _update(jid, pid=p.pid)
                await self._broadcast(jid)
                step_rc = await p.wait()
                self._procs.pop(jid, None)
                if step_rc != 0:
                    failed_steps, rc = failed_steps + 1, step_rc
                    with open(log, "ab") as fh:
                        fh.write(f"[mstar_post] step {i + 1} exited with code {step_rc}\n".encode())
                    if not cmd.get("continue_on_error"):
                        aborted = True
                        break
            if jid in self._cancel:
                status, err = "cancelled", None
            elif failed_steps:
                # per-case steps (continue_on_error): the job counts as done while any case
                # succeeded, whichever case failed; the error line says how many did
                status = "failed" if aborted or failed_steps == len(j["commands"]) else "done"
                err = f"{failed_steps} of {len(j['commands'])} step(s) failed"
        except asyncio.CancelledError:  # backend shutdown: the process was signalled, not finished
            self._procs.pop(jid, None)
            if jid in self._cancel:
                status, err = "cancelled", None
            else:
                status, err, rc = "failed", "interrupted by a backend restart", None
            raise
        except Exception as e:  # e.g. executable not found
            status, err, rc = "failed", str(e), -1
            with open(log, "ab") as fh:
                fh.write(f"[mstar_post] {e}\n".encode())
        finally:
            self._cancel.discard(jid)
            _update(jid, status=status, returncode=rc, error=err,
                    finished_at=time.time())
            await self._broadcast(jid)
            await self._dispatch()


manager = JobManager()
