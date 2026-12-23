"""Projects: a source folder of cases, the included subset and all run outputs."""
from __future__ import annotations

import asyncio
import csv
import functools
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
import numpy as np

from app import cases, config, jobs, pimc, reactors, solver, tasks
from app import caseid
from app import cases as cases_mod
from app.auth import Identity, current_user, require_manage, require_user
from app.paths import safe_child, safe_path
from app.routers.fs import _attachment, _Sink

router = APIRouter(prefix="/api/projects", tags=["projects"])
catalog = APIRouter(prefix="/api/cases", tags=["cases"])
reactor_list = APIRouter(prefix="/api/reactors", tags=["reactors"])


@reactor_list.get("")
def list_reactors(me: Identity = Depends(require_user)) -> dict:
    """The reactors a case's reactor is chosen from (the list of the Mixing Lab app), and
    whether a calculation needs every case to have one."""
    return {**reactors.catalogue(), "required": config.REQUIRE_REACTOR}
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@catalog.get("")
def all_cases(details: bool = True, me: Identity | None = Depends(current_user)) -> list[dict]:
    """Every case of every project, one row per case uid (a folder used by several
    projects appears once with all of them), with its marker status and case info."""
    rows: dict[str, dict] = {}
    taken = caseid.known_uids()
    user = me.user if me else None
    for f in sorted(config.PROJECTS_DIR.glob("*/project.json")):
        try:
            with _editing(f.parent.name):
                p = json.loads(f.read_text())
                if caseid.ensure_uids(p, user, taken):
                    save(p)
        except (OSError, ValueError):
            continue
        for c in p["cases"]:
            r = rows.setdefault(c["uid"], {
                "uid": c["uid"], "path": c["path"], "stats_dir": c["stats_dir"],
                "name": Path(c["path"]).name, "id_written": c.get("id_written", False),
                "missing": not Path(c["path"]).is_dir(), "reactor": reactors.of(c["uid"]), "projects": []})
            r["projects"].append({"id": p["id"], "name": p["name"], "case_id": c["id"],
                                  "included": c["included"], "owner": p.get("owner", ""),
                                  "program": p.get("program", ""), "purpose": p.get("purpose", "")})
    out = list(rows.values())
    if details:
        for r in out:
            r["info"] = None if r["missing"] else _safe_info(
                {"id": r["name"], "path": r["path"], "stats_dir": r["stats_dir"]})
    return sorted(out, key=lambda r: r["path"])


def _dir(pid: str) -> Path:
    if not _ID.match(pid):
        raise HTTPException(422, "invalid project id")
    d = config.PROJECTS_DIR / pid
    if not (d / "project.json").is_file():
        raise HTTPException(404, f"no project '{pid}'")
    return d


def load(pid: str) -> dict:
    return json.loads((_dir(pid) / "project.json").read_text())


def save(p: dict) -> None:
    d = config.PROJECTS_DIR / p["id"]
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"project.json.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(p, indent=2))
    tmp.replace(d / "project.json")


_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _editing(pid: str) -> threading.RLock:
    """Lock of one project's project.json. Every load-change-save runs under it, so two
    requests arriving together (two cases ticked quickly) cannot drop each other's change."""
    with _locks_guard:
        return _locks.setdefault(pid, threading.RLock())


def _locked(fn):
    """Run an endpoint that changes project.json under that project's lock."""
    @functools.wraps(fn)
    def run(pid: str, *args, **kw):
        with _editing(pid):
            return fn(pid, *args, **kw)
    return run


def _discover(root: Path, old: dict | None = None) -> tuple[bool, list[dict]]:
    single, found = cases.discover(root)
    prev = {c["id"]: c for c in (old or {}).get("cases", [])}
    return single, [{"id": cid, "path": str(c), "stats_dir": str(s),
                     "included": prev.get(cid, {}).get("included", True),
                     **({"uid": prev[cid]["uid"]} if prev.get(cid, {}).get("uid") else {})}
                    for cid, c, s in found]


class NewProject(BaseModel):
    name: str
    root: str
    owner: str | None = None
    program: str | None = None   # associated project / programme name, e.g. TAK-360
    purpose: str | None = None   # e.g. pipeline, development, reactor characterization


class ReactorChoice(BaseModel):
    id: str | None = None    # a reactor of the Mixing Lab list
    name: str | None = None  # or a name typed in


class ProjectPatch(BaseModel):
    name: str | None = None
    included: dict[str, bool] | None = None
    # case id -> its reactor (null = none): only the cases named change
    reactors: dict[str, ReactorChoice | None] | None = None
    ref_case: str | None = None
    notes: str | None = None
    aliases: dict[str, str] | None = None
    owner: str | None = None
    program: str | None = None
    purpose: str | None = None


META_KEYS = ("owner", "program", "purpose")
_META_MAX = 80


def _meta(v: str | None) -> str:
    return re.sub(r"\s+", " ", (v or "").strip())[:_META_MAX]


@router.get("")
def list_projects() -> list[dict]:
    out = []
    for f in sorted(config.PROJECTS_DIR.glob("*/project.json")):
        try:
            p = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        out.append({k: p.get(k) for k in ("id", "name", "root", "single", "created", *META_KEYS)}
                   | {"n_cases": len(p["cases"]),
                      "n_included": sum(c["included"] for c in p["cases"])})
    return sorted(out, key=lambda p: -(p["created"] or 0))


@router.post("")
def create_project(body: NewProject, me: Identity = Depends(require_user)) -> dict:
    root = safe_path(body.root)
    if not root.is_dir():
        raise HTTPException(422, "root must be a directory")
    single, found = _discover(root)
    if not found:
        raise HTTPException(422, f"no M-Star cases (Stats folders) found under {root}")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", body.name.strip()).strip("-")[:48] or "project"
    pid, i = slug, 2
    while (config.PROJECTS_DIR / pid).exists():
        pid, i = f"{slug}-{i}", i + 1
    p = {"id": pid, "name": body.name.strip() or pid, "root": str(root),
         "single": single, "created": time.time(), "cases": found,
         "ref_case": found[0]["id"], "notes": "",
         "owner": me.user, "created_by": me.user,
         "program": _meta(body.program), "purpose": _meta(body.purpose)}
    caseid.ensure_uids(p, me.user)
    save(p)
    return _status(p)  # a case folder used before may already have its reactor


@router.get("/{pid}")
def get_project(pid: str, details: bool = True, refresh: bool = False,
                me: Identity | None = Depends(current_user)) -> dict:
    with _editing(pid):
        p = load(pid)
        if caseid.ensure_uids(p, me.user if me else None):  # projects created before case ids existed
            save(p)
    if refresh:
        for c in p["cases"]:
            cases.forget(Path(c["path"]), Path(c["stats_dir"]))
    if details:
        p["cases"] = [{**c, "info": _safe_info(c)} for c in p["cases"]]
    return _status(p)


def _status(p: dict) -> dict:
    """Copy of p flagging a missing project root and missing case folders (e.g. renamed),
    with the reactor of each case (kept per case uid, see app/reactors.py)."""
    return {**p, "root_missing": not Path(p["root"]).is_dir(),
            "cases": [{**c, "missing": not Path(c["path"]).is_dir(), "reactor": reactors.of(c.get("uid"))}
                      for c in p["cases"]]}


@router.get("/{pid}/solves")
def solve_states(pid: str) -> dict:
    """M-Star solver status per case from the newest mstar-run-*.txt log in the case folder
    (running / stalled / complete / stopped / failed / no log, with the last progress block)."""
    p = load(pid)
    now = time.time()
    out = {}
    for c in p["cases"]:
        try:
            out[c["id"]] = solver.solve_status(Path(c["path"]), now)
        except Exception as e:
            out[c["id"]] = {"state": "no log", "error": str(e)}
    return out


def _safe_info(c: dict) -> dict | None:
    try:
        return cases.case_info(c["id"], Path(c["path"]), Path(c["stats_dir"]))
    except Exception as e:
        return {"error": str(e)}


@router.patch("/{pid}")
@_locked
def patch_project(pid: str, body: ProjectPatch, me: Identity = Depends(require_user)) -> dict:
    p = load(pid)
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(422, "project name cannot be empty")
        p["name"] = name
    if body.notes is not None:
        p["notes"] = body.notes
    for k in META_KEYS:
        v = getattr(body, k)
        if v is not None:
            if k == "owner":
                if _meta(v) != p.get("owner", ""):
                    raise HTTPException(403, "the project owner is fixed at creation and cannot be changed")
                continue
            p[k] = _meta(v)
    if body.ref_case is not None:
        if body.ref_case not in {c["id"] for c in p["cases"]}:
            raise HTTPException(422, "unknown reference case")
        p["ref_case"] = body.ref_case
    if body.aliases is not None:
        ids = {c["id"] for c in p["cases"]}
        p["aliases"] = {k: v.strip()[:80] for k, v in body.aliases.items()
                        if k in ids and v.strip() and v.strip() != k}
        names = [p["aliases"].get(i, i) for i in ids]
        if len(set(names)) < len(names):
            raise HTTPException(422, "case display names must be unique")
    for c in p["cases"]:
        if body.included and c["id"] in body.included:
            c["included"] = bool(body.included[c["id"]])
    if body.reactors is not None:
        by_id = {c["id"]: c for c in p["cases"]}
        unknown = [cid for cid in body.reactors if cid not in by_id]
        if unknown:
            raise HTTPException(422, f"unknown case: {unknown[0]}")
        if caseid.ensure_uids(p, me.user):  # the reactor is kept under the case uid
            save(p)
        try:
            changes = {by_id[cid]["uid"]: reactors.choice(r.model_dump() if r else None)
                       for cid, r in body.reactors.items()}
        except ValueError as e:
            raise HTTPException(422, str(e))
        reactors.assign(changes, me.user)
    save(p)
    return _status(p)


class Relocate(BaseModel):
    root: str | None = None
    cases: dict[str, str] = {}


@router.post("/{pid}/relocate")
@_locked
def relocate(pid: str, body: Relocate, me: Identity = Depends(require_user)) -> dict:
    """Point a project at moved/renamed data: a new root moves every case that was
    under the old root along with it; cases maps case ids to new case folders. Case
    ids are kept, so runs, aliases and the reference case stay valid."""
    p = load(pid)
    old_root = Path(p["root"])
    if body.root:
        new_root = safe_path(body.root)
        if not new_root.is_dir():
            raise HTTPException(422, f"not a directory: {body.root}")
        for c in p["cases"]:
            for k in ("path", "stats_dir"):
                old = Path(c[k])
                if old == old_root or old_root in old.parents:
                    c[k] = str(new_root / old.relative_to(old_root))
        p["root"] = str(new_root)
    by_id = {c["id"]: c for c in p["cases"]}
    for cid, path in body.cases.items():
        if cid not in by_id:
            raise HTTPException(422, f"unknown case: {cid}")
        d = safe_path(path)
        stats = cases.mss.locate_stats_dir(d) if d.is_dir() and cases.is_case_dir(d) else None
        if stats is None:
            raise HTTPException(422, f"{path}: no M-Star case (Stats folder) found")
        by_id[cid]["path"], by_id[cid]["stats_dir"] = str(d), str(Path(stats).resolve())
    caseid.ensure_uids(p, me.user)
    save(p)
    for c in p["cases"]:
        cases.forget(Path(c["path"]), Path(c["stats_dir"]))
    return get_project(pid, me=me)


@router.post("/{pid}/rediscover")
@_locked
def rediscover(pid: str, me: Identity = Depends(require_user)) -> dict:
    p = load(pid)
    p["single"], p["cases"] = _discover(safe_path(p["root"]), p)
    caseid.ensure_uids(p, me.user)
    save(p)
    return _status(p)


@router.delete("/{pid}")
def delete_project(pid: str, me: Identity = Depends(require_user)) -> dict:
    d = _dir(pid)
    p = load(pid)
    require_manage(me, "project", p.get("owner"), p.get("created_by"))
    if any(j["status"] in ("queued", "running") for j in jobs.list_jobs(pid)):
        raise HTTPException(409, "project has active jobs")
    shutil.rmtree(d)
    return {"deleted": pid}


# ------------------------------------------------------------------ runs

class RunRequest(BaseModel):
    task: str
    params: dict = {}
    cases: list[str] | None = None
    label: str | None = None


@router.post("/{pid}/run")
async def run_task(pid: str, body: RunRequest, me: Identity = Depends(require_user)) -> dict:
    p = load(pid)
    task = tasks.TASKS.get(body.task)
    if task is None:
        raise HTTPException(404, f"unknown task '{body.task}'")
    wanted = set(body.cases) if body.cases is not None else None
    sel = [c for c in p["cases"]
           if (c["id"] in wanted if wanted is not None else c["included"])]
    if not sel:
        raise HTTPException(422, "no cases selected")
    # every case is run under the name of its reactor (asked for once per case, on the Run tab)
    sel = [{**c, "reactor": (reactors.of(c.get("uid")) or {}).get("name")} for c in sel]
    unnamed = [c["id"] for c in sel if not c["reactor"]]
    if unnamed and config.REQUIRE_REACTOR:
        raise HTTPException(422, f"{len(unnamed)} of {len(sel)} case(s) have no reactor yet "
                                 f"({', '.join(unnamed[:3])}{', ...' if len(unnamed) > 3 else ''}): "
                                 "choose or enter one for each under Reactors on the Run tab")
    missing = jobs.launcher_missing(task.id, me.user)
    if missing:
        raise HTTPException(501, missing)
    prm = tasks.coerce(task, body.params)
    if task.prepare is not None:  # settings shared by the batch, e.g. its common time point
        prm = await asyncio.to_thread(task.prepare, p, sel, prm)
    # one job for all cases, or one per case (they then run side by side)
    groups = [[c] for c in sel] if task.job_per_case else [sel]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    made: list[tuple[Path, list[dict], list[dict]]] = []
    try:
        for group in groups:
            run = config.PROJECTS_DIR / pid / "runs" / f"{stamp}_{task.id}"
            i = 2
            while run.exists():
                run, i = run.with_name(f"{stamp}_{task.id}_{i}"), i + 1
            jobs.make_shared_dir(run)
            made.append((run, group, []))
            made[-1][2].extend(task.build(p, group, prm, run))
    except Exception:
        for run, _group, _cmds in made:
            shutil.rmtree(run, ignore_errors=True)
        raise
    base = (body.label or "").strip()
    out = []
    for run, group, cmds in made:
        label = tasks.case_label(base or task.label, p, group[0]) if task.job_per_case \
            else base or tasks.default_label(task, prm, len(group))
        out.append(await jobs.manager.submit(pid, task.id, jobs.unique_label(pid, label), cmds, run,
                                             {"params": prm, "cases": [c["id"] for c in group],
                                              "reactors": {c["id"]: c["reactor"] for c in group if c["reactor"]}},
                                             me.user))
    # the reply is the first job; `batch` lists all of them when the task made one per case
    return {**out[0], "batch": [j["id"] for j in out]} if task.job_per_case else out[0]


@router.get("/{pid}/pimc/plan")
def pimc_plan(pid: str, folder: str | None = None, cases: list[str] | None = Query(None),
              time: float | None = None) -> dict:
    """What a PIMC workflow batch would run on: the project's cases directly inside `folder`
    (default: the folder holding most of the selected cases), per case its solver state,
    Volume frames, what stops the workflow and what the clean-up would delete, and the time
    points the ticked cases (`cases`, default the selected ones of the folder, else all)
    have in common. Read-only."""
    p = load(pid)
    folders = pimc.batch_folders(p)
    root = Path(p["root"])
    if folder:
        here = safe_path(folder)
    elif folders:
        here = Path(max(folders, key=lambda f: (f["included"], f["cases"]))["path"])
    else:
        here = root
    inside = here == root or root in here.parents
    members = [c for c in p["cases"] if Path(c["path"]).parent == here]
    known = {c["path"] for c in p["cases"]}
    out = {"folder": str(here), "root": str(root), "inside_project": inside, "folders": folders,
           "unlisted": pimc.unlisted_cases(here, known) if inside and here.is_dir() else [],
           "max_parallel": config.MAX_PARALLEL_JOBS, "cases": [], "common_times": [], "time": None,
           "tolerance": None, "problems": []}
    if not here.is_dir():
        out["problems"].append("the folder does not exist")
    elif not inside:
        out["problems"].append(f"the folder is outside the project folder {root}")
    elif not members:
        out["problems"].append("no case of the project lies directly in this folder")
    if out["problems"]:
        return out
    present = [c for c in members if Path(c["path"]).is_dir()]
    ids = {c["id"] for c in members}
    if cases is not None:
        ticked = [c for c in present if c["id"] in set(cases) & ids]
    else:
        ticked = [c for c in present if c["included"]] or present
    plan = pimc.plan([c["path"] for c in present], only=[c["path"] for c in ticked], time=time) \
        if present else {"cases": [], "common_times": [], "time": None, "tolerance": None,
                         "problems": ["the case folders are missing"]}
    rows = {r["path"]: r for r in plan["cases"]}
    for c in members:
        r = rows.get(c["path"])
        if r is None:
            r = {"name": Path(c["path"]).name, "path": c["path"], "selected": False, "ready": False,
                 "problems": ["the case folder is missing"]}
        out["cases"].append({**r, "id": c["id"], "included": c["included"]})
    out.update({k: plan[k] for k in ("common_times", "time", "tolerance", "problems")})
    return out


@router.get("/{pid}/runs")
def list_runs(pid: str) -> list[dict]:
    d = _dir(pid) / "runs"
    by_dir = {j["run_dir"]: j for j in jobs.list_jobs(pid)}
    out = []
    for r in sorted(d.glob("*"), reverse=True) if d.is_dir() else []:
        if not r.is_dir():
            continue
        meta = {}
        try:
            meta = json.loads((r / "job.json").read_text())
        except (OSError, ValueError):
            pass
        j = by_dir.get(str(r), {})
        found: dict[str, list[str]] = {".csv": [], ".html": [], ".png": []}
        for root, _dirs, files in os.walk(r):
            rel = Path(root).relative_to(r)
            for f in files:
                ext = os.path.splitext(f)[1].lower()
                if ext in found:
                    found[ext].append((rel / f).as_posix())
        out.append({"name": r.name, "path": f"runs/{r.name}", "task": meta.get("task"),
                    "label": j.get("label") or meta.get("label"),
                    "user": j.get("user") or meta.get("user"),
                    "job_id": meta.get("id"), "status": j.get("status", "unknown"),
                    "params": meta.get("params", {}),
                    "created_at": j.get("created_at"), "finished_at": j.get("finished_at"),
                    "csvs": sorted(found[".csv"]), "htmls": sorted(found[".html"]),
                    "images": sorted(found[".png"])})
    return out


# file path + (mtime, size) -> index entry; result files do not change once a run is done
_VAR_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_VAR_SCAN_MAX = 50 << 20


def _case_of(p: dict, rel: str) -> str | None:
    ids = sorted((c["id"] for c in p["cases"]), key=len, reverse=True)
    hit = next((cid for cid in ids if rel.startswith(f"{cid}/")), None)
    return hit or (p["cases"][0]["id"] if p["single"] and p["cases"] else None)


def _index_csv(f: Path) -> dict:
    """kind series (time-first), long (file/variable/mean rows) or table, its variables
    (long: [variable, source file]) and the case ids of a "case" column."""
    st = f.stat()
    key = (st.st_mtime_ns, st.st_size)
    hit = _VAR_CACHE.get(str(f))
    if hit and hit[0] == key:
        return hit[1]
    out: dict = {"kind": "table", "columns": [], "cases": []}
    with open(f, newline="") as fh:
        reader = csv.reader(fh)
        hdr = next(reader, [])
        low = [h.strip().lower() for h in hdr]
        if hdr and _is_time(hdr[0]) and f.name not in _NOT_SERIES:
            out = {"kind": "series", "columns": hdr[1:], "cases": []}
        elif {"variable", "mean"} <= set(low) and st.st_size <= _VAR_SCAN_MAX:
            iv, i_f = low.index("variable"), low.index("file") if "file" in low else None
            ic = low.index("case") if "case" in low else None
            seen: dict[tuple[str, str], None] = {}
            cs: dict[str, None] = {}
            for r in reader:
                if len(r) > iv:
                    seen[(r[iv], r[i_f] if i_f is not None and len(r) > i_f else "")] = None
                if ic is not None and len(r) > ic:
                    cs[r[ic]] = None
            out = {"kind": "long", "columns": [list(k) for k in seen], "cases": list(cs)}
        else:
            cs = {}
            if low[:1] == ["case"] and st.st_size <= _VAR_SCAN_MAX:
                cs = {r[0]: None for r in reader if r}
            out = {"kind": "table", "columns": hdr[1:] if low[:1] == ["case"] else hdr, "cases": list(cs)}
    if len(_VAR_CACHE) > 5000:
        _VAR_CACHE.clear()
    _VAR_CACHE[str(f)] = (key, out)
    return out


@router.get("/{pid}/variables")
def run_variables(pid: str) -> list[dict]:
    """Every variable of every result CSV of the project's runs, for the variable search:
    {run, path (relative to the run), case (per-case output folder), kind, columns, cases}.
    Time series are only "series" when they sit directly in the case folder (readable by /series)."""
    p = load(pid)
    base = _dir(pid) / "runs"
    out = []
    for r in sorted(base.glob("*"), reverse=True) if base.is_dir() else []:
        if not r.is_dir():
            continue
        case_dirs = {str(d): cid for cid, d in _case_dirs(p, r).items()}
        for root, _dirs, files in os.walk(r):
            for name in sorted(files):
                if not name.endswith(".csv"):
                    continue
                f = Path(root) / name
                rel = f.relative_to(r).as_posix()
                try:
                    e = dict(_index_csv(f))
                except (OSError, UnicodeDecodeError, csv.Error):
                    continue
                cid = _case_of(p, rel) if "/" in rel or p["single"] else None
                if e["kind"] == "series" and case_dirs.get(root) is None:
                    e["kind"] = "table"
                out.append({"run": r.name, "path": rel, "case": cid, **e})
    return out


@router.delete("/{pid}/runs/{name}")
def delete_run(pid: str, name: str, me: Identity = Depends(require_user)) -> dict:
    r = safe_child(_dir(pid) / "runs", name)
    p = load(pid)
    j = next((j for j in jobs.list_jobs(pid) if j["run_dir"] == str(r)), None)
    if j and j["status"] in ("queued", "running"):
        raise HTTPException(409, "run is still active")
    meta = {}
    try:
        meta = json.loads((r / "job.json").read_text())
    except (OSError, ValueError):
        pass
    require_manage(me, "run", (j or {}).get("user"), meta.get("user"), p.get("owner"), p.get("created_by"))
    shutil.rmtree(r)
    if j:
        with jobs._conn() as c:
            c.execute("DELETE FROM jobs WHERE id=?", (j["id"],))
    return {"deleted": name}


# ------------------------------------------------------------------ run time series

# time_s-first CSVs with several rows per time (profiles, per-drop lists)
_NOT_SERIES = {"holdup_profile.csv", "vof_dsd.csv", "profiles.csv"}
_TIME_COLS = ("time [s]", "time_s")  # current and pre-unit-label headers, compared lower-case


def _is_time(col: str) -> bool:
    return col.strip().lower() in _TIME_COLS


def _case_dirs(p: dict, run: Path) -> dict[str, Path]:
    """Per-case output folder of a run. Single-case projects: <run>/<case id> when the
    task wrote per-case folders (e.g. calc_ua), else the run folder itself (stats_summary)."""
    if p["single"]:
        if not p["cases"]:
            return {}
        cid = p["cases"][0]["id"]
        return {cid: run / cid if (run / cid).is_dir() else run}
    return {c["id"]: run / c["id"] for c in p["cases"] if (run / c["id"]).is_dir()}


def _header(f: Path) -> list[str]:
    with open(f, newline="") as fh:
        return next(csv.reader(fh), [])


@router.get("/{pid}/runs/{name}/timeseries")
def run_timeseries(pid: str, name: str) -> list[dict]:
    """Per-case CSVs of a run whose first column is time_s, with their columns
    and the cases that have them."""
    p = load(pid)
    run = safe_child(_dir(pid) / "runs", name)
    files: dict[str, dict] = {}
    for cid, d in _case_dirs(p, run).items():
        for f in sorted(d.glob("*.csv")):
            hdr = _header(f) if f.name not in _NOT_SERIES else []
            if not hdr or not _is_time(hdr[0]):
                continue
            e = files.setdefault(f.name, {"file": f.name, "columns": [], "cases": []})
            e["cases"].append(cid)
            e["columns"] += [c for c in hdr[1:] if c not in e["columns"]]
    return sorted(files.values(), key=lambda e: e["file"])


@router.get("/{pid}/runs/{name}/series")
def run_series(pid: str, name: str, file: str, columns: list[str] = Query(...),
               cases: list[str] | None = Query(None), max_points: int = 4000) -> dict:
    """{case: {t, columns}} from <run>/<case>/<file>, at most 2 * max_points + 2 rows per case
    (cases.decimate_idx: min and max of each bucket of each column kept)."""
    if Path(file).name != file or not file.endswith(".csv"):
        raise HTTPException(422, "file must be a CSV name")
    p = load(pid)
    run = safe_child(_dir(pid) / "runs", name)
    max_points = max(1, min(max_points, 50000))
    out = {}
    for cid, d in _case_dirs(p, run).items():
        if cases and cid not in cases or not (d / file).is_file():
            continue
        f = safe_child(run, (d / file).relative_to(run).as_posix())
        with open(f, newline="") as fh:
            reader = csv.reader(fh)
            hdr = next(reader, [])
            rows = list(reader)
        if not hdr or not _is_time(hdr[0]):
            raise HTTPException(422, f"{file} has no time_s column")
        idx = {c: hdr.index(c) for c in columns if c in hdr}
        num = [[_num(v) for v in r] for r in rows]
        if len(num) > max_points and idx:
            vals = np.array([[r[j] if j < len(r) and isinstance(r[j], float) else np.nan
                              for j in idx.values()] for r in num], float)
            num = [num[i] for i in cases_mod.decimate_idx(vals, max_points)]
        out[cid] = {"t": [r[0] for r in num],
                    "columns": {c: [r[j] if j < len(r) and not isinstance(r[j], str)
                                    else None for r in num] for c, j in idx.items()}}
    return out


@router.get("/{pid}/runs/{name}/series_stats")
def run_series_stats(pid: str, name: str, file: str, columns: list[str] = Query(...),
                     cases: list[str] | None = Query(None), t_from: float | None = None,
                     t_to: float | None = None) -> dict:
    """{case: {column: n, mean, std, min, max for t_from <= t <= t_to, last}} from every
    row of <run>/<case>/<file> (the /series points are decimated)."""
    if Path(file).name != file or not file.endswith(".csv"):
        raise HTTPException(422, "file must be a CSV name")
    p = load(pid)
    run = safe_child(_dir(pid) / "runs", name)
    out = {}
    for cid, d in _case_dirs(p, run).items():
        if cases and cid not in cases or not (d / file).is_file():
            continue
        f = safe_child(run, (d / file).relative_to(run).as_posix())
        with open(f, newline="") as fh:
            reader = csv.reader(fh)
            hdr = next(reader, [])
            rows = [r for r in reader if r]
        if not hdr or not _is_time(hdr[0]):
            raise HTTPException(422, f"{file} has no time_s column")

        def col(j: int) -> np.ndarray:
            vals = (_num(r[j]) if j < len(r) else None for r in rows)
            return np.array([v if isinstance(v, float) else np.nan for v in vals], float)
        t = col(0)
        out[cid] = {c: cases_mod.window_stats(t, col(hdr.index(c)), t_from, t_to)
                    for c in columns if c in hdr}
    return out


# <summary file> + (mtime, size) -> its table; the files do not change once a run is done
_SUMMARY_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_SUMMARY_ROWS = 100


def _read_table(f: Path, max_rows: int) -> dict:
    """A CSV as {columns, rows, truncated}: numbers as numbers, columns named "case" as text
    (ids like 0100 or 1e3 are not numbers)."""
    with open(f, newline="") as fh:
        reader = csv.reader(fh)
        try:
            columns = next(reader)
        except StopIteration:
            return {"columns": [], "rows": [], "truncated": False}
        ids = {i for i, c in enumerate(columns) if c.strip().lower() == "case"}
        rows = []
        for i, r in enumerate(reader):
            if i >= max_rows:
                return {"columns": columns, "rows": rows, "truncated": True}
            rows.append([v if j in ids else _num(v) for j, v in enumerate(r)])
    return {"columns": columns, "rows": rows, "truncated": False}


@router.get("/{pid}/runs/{name}/summaries")
def run_summaries(pid: str, name: str) -> dict:
    """The per-case scalar results of a run in one reply: every <sub folder>/.../*_summary.csv
    (ua_summary.csv, zoner_summary.csv; one row each) as {files: [{path (relative to the run),
    columns, rows, truncated}], failed: [path]}. Read like /csv, at most 100 rows per file."""
    run = safe_child(_dir(pid) / "runs", name)
    if not run.is_dir():
        raise HTTPException(422, "not a run folder")
    files, failed = [], []
    for root, dirs, names in os.walk(run):
        dirs.sort()
        if Path(root) == run:
            continue
        for n in sorted(names):
            if not n.endswith("_summary.csv"):
                continue
            rel = (Path(root) / n).relative_to(run).as_posix()
            try:
                f = safe_child(run, rel)
                st = f.stat()
                key = (st.st_mtime_ns, st.st_size)
                hit = _SUMMARY_CACHE.get(str(f))
                if not hit or hit[0] != key:
                    if len(_SUMMARY_CACHE) > 5000:
                        _SUMMARY_CACHE.clear()
                    hit = _SUMMARY_CACHE[str(f)] = (key, _read_table(f, _SUMMARY_ROWS))
                files.append({"path": rel, **hit[1]})
            except (OSError, UnicodeDecodeError, csv.Error, HTTPException):
                failed.append(rel)
    return {"files": files, "failed": failed}


# ------------------------------------------------------------------ files

@router.post("/{pid}/rename-body")
def rename_body(pid: str, run: str | None = Query(None), me: Identity = Depends(require_user)) -> dict:
    """Rename the impeller body ('Moving Body', 'agitator') to 'Agitator' in the
    result files of one run or of every finished run of the project (CSV headers
    and cells with merged columns, HTML, file names; case folders untouched)."""
    p = load(pid)
    base = _dir(pid) / "runs"
    runs = [safe_child(base, run)] if run else sorted(d for d in base.glob("*") if d.is_dir()) if base.is_dir() else []
    active = {j["run_dir"] for j in jobs.list_jobs(pid) if j["status"] in ("queued", "running")}
    out, log = [], []
    for r in runs:
        if str(r) in active:
            out.append({"run": r.name, "skipped": "job still active"})
            continue
        try:
            res = subprocess.run(tasks.rename_body_argv(r, p.get("ref_case")), capture_output=True,
                                 text=True, timeout=600)
        except subprocess.TimeoutExpired:
            out.append({"run": r.name, "error": "timed out"})
            continue
        text = (res.stdout + res.stderr).strip()
        m = re.search(r"(\d+) file\(s\) updated", text)
        out.append({"run": r.name, "changed": int(m.group(1)) if m else None,
                    **({"error": text[-2000:]} if res.returncode else {})})
        log.append(text)
    return {"runs": out, "changed": sum(x.get("changed") or 0 for x in out), "log": "\n".join(log)[-20000:]}

@router.get("/{pid}/file")
def get_file(pid: str, path: str, download: bool = False):
    f = safe_child(_dir(pid), path)
    if not f.is_file():
        raise HTTPException(422, "not a file")
    return FileResponse(f, filename=f.name if download else None,
                        content_disposition_type="attachment" if download else "inline")


@router.get("/{pid}/csv")
def get_csv(pid: str, path: str, max_rows: int = 50000) -> dict:
    return _read_table(safe_child(_dir(pid), path), max_rows)


def _num(v: str):
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except ValueError:
        return v


# already compressed: stored as they are
_ZIP_STORED = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".gz", ".bz2", ".xz", ".zip", ".7z", ".mesh", ".pdf"}


@router.get("/{pid}/zip")
def get_zip(pid: str, path: str = "runs"):
    """A file or folder of the project as a zip, streamed while it is built (nothing is
    written to disk): text deflated at level 1, compressed formats stored. A file that
    cannot be opened (removed meanwhile, e.g. by a running job) is left out."""
    base = safe_child(_dir(pid), path)
    files = [base] if base.is_file() else [f for f in sorted(base.rglob("*")) if f.is_file()]
    return _zip_response([(f, f.relative_to(base.parent).as_posix()) for f in files], f"{pid}_{base.name}.zip")


def _zip_response(entries: list[tuple[Path, str]], name: str) -> StreamingResponse:
    """(file, name in the archive) pairs as a zip attachment, streamed while it is built."""
    def gen():
        sink = _Sink()
        with zipfile.ZipFile(sink, "w", allowZip64=True) as z:
            for f, arc in entries:
                try:
                    src = open(f, "rb")
                    info = zipfile.ZipInfo.from_file(f, arc)
                except OSError:
                    continue
                with src:
                    if f.suffix.lower() not in _ZIP_STORED:
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info._compresslevel = 1
                    with z.open(info, "w", force_zip64=True) as dst:
                        while chunk := src.read(1 << 20):
                            dst.write(chunk)
                            if len(sink.buf) >= 1 << 20:
                                yield sink.take()
                yield sink.take()
        yield sink.take()
    return StreamingResponse(gen(), media_type="application/zip", headers=_attachment(name))


def _export_files(p: dict, runs_dir: Path, run: list[str], wanted, task: str | None = None,
                  what: str = "run") -> dict[str, list[tuple[Path, str]]]:
    """The files of the named runs that wanted(path below the run folder) picks, per case:
    {case id: [(file, path below the case's output folder)]}. A case found in several runs
    takes the files of the first one named (the Results tab names the newest first); files
    directly in the run folder go under the case id ''. With `task` every run must be of it."""
    found: dict[str, list[tuple[Path, str]]] = {}
    for name in dict.fromkeys(run):
        r = safe_child(runs_dir, name)
        if r.parent != runs_dir.resolve() or not r.is_dir():
            raise HTTPException(404, f"no run '{name}'")
        if task is not None:
            try:
                made_by = json.loads((r / "job.json").read_text()).get("task")
            except (OSError, ValueError):
                made_by = None
            if made_by != task:
                raise HTTPException(422, f"'{name}' is not a {what}")
        here: dict[str, list[tuple[Path, str]]] = {}
        for f in sorted(r.rglob("*")):
            rel = f.relative_to(r).as_posix()
            if not wanted(rel) or not f.is_file():
                continue
            cid = _case_of(p, rel)
            if cid is None or not rel.startswith(f"{cid}/"):
                cid = rel.split("/", 1)[0] if task is not None else ""
            here.setdefault(cid, []).append((f, rel[len(cid) + 1:] if cid else rel))
        for cid, files in here.items():
            found.setdefault(cid, files)  # the first run named wins for a case
    return found


def _export_folders(found: dict[str, list]) -> dict[str, str]:
    """Folder of each case in an export archive: its folder name, the whole id (with '_')
    when two cases share that name; '' (the run folder) stays the archive root."""
    short = [cid.rsplit("/", 1)[-1] for cid in found]
    return {cid: s if short.count(s) == 1 else cid.replace("/", "_") for cid, s in zip(found, short)}


_EXPORT_MAX_RUNS = 200


@router.get("/{pid}/images/zip")
def images_zip(pid: str, run: list[str] = Query(...), case: list[str] | None = Query(None),
               name: str | None = None):
    """The images the calculations wrote (<case output>/images/*.png, and the run's own
    images/ such as the summary table) of the named runs as one zipped folder,
    <project>_images/<case>/<file>: per case the files of the first run named that holds
    them. `case` limits it to these case ids, `name` to the files of that name (one field
    or chart of every case)."""
    p = load(pid)
    if len(run) > _EXPORT_MAX_RUNS:
        raise HTTPException(422, f"at most {_EXPORT_MAX_RUNS} runs")

    def wanted(rel: str) -> bool:
        parts = rel.split("/")
        return len(parts) >= 2 and parts[-2] == "images" and rel.lower().endswith(".png") \
            and (name is None or parts[-1] == name)

    found = _export_files(p, _dir(pid) / "runs", run, wanted)
    if case is not None:
        found = {cid: files for cid, files in found.items() if cid in case or cid == ""}
    if not found:
        raise HTTPException(404, "these runs hold no images (yet)")
    folder = _export_folders(found)
    root = f"{pid}_images"
    entries = [(f, "/".join(x for x in (root, folder[cid], Path(inner).name) if x))
               for cid in sorted(found) for f, inner in found[cid]]
    stem = Path(name).stem if name else folder[next(iter(found))] if len(found) == 1 else ""
    return _zip_response(entries, f"{root}_{stem}.zip" if stem else f"{root}.zip")


# what the PIMC export holds: the JSON results and the figures (PDF copies of the figures on request)
_PIMC_EXPORT = {".json", ".png"}
_PIMC_MAX_RUNS = _EXPORT_MAX_RUNS


@router.get("/{pid}/pimc/zip")
def pimc_zip(pid: str, run: list[str] = Query(...), pdf: bool = False):
    """The JSON files and figures of PIMC workflow runs as one zipped folder,
    <project>_PIMC/<case>/...: per case the files of the first run named that holds it (the
    Results tab names the newest run first), in the layout of its output folder (results/*.json,
    results/*.png, flow_matrices_<case>.json). The job record and progress file of a run are not
    part of it. `pdf` adds the PDF copies of the figures."""
    p = load(pid)
    if len(run) > _PIMC_MAX_RUNS:
        raise HTTPException(422, f"at most {_PIMC_MAX_RUNS} runs")
    want = _PIMC_EXPORT | ({".pdf"} if pdf else set())
    # job.json and progress.json of the run folder are the app's own records
    found = _export_files(p, _dir(pid) / "runs", run,
                          lambda rel: "/" in rel and Path(rel).suffix.lower() in want, "pimc", "PIMC Workflow run")
    if not found:
        raise HTTPException(404, "these runs hold no JSON files or figures (yet)")
    folder = _export_folders(found)
    root = f"{pid}_PIMC"
    entries = [(f, f"{root}/{folder[cid]}/{inner}") for cid in sorted(found) for f, inner in found[cid]]
    name = f"{root}_{folder[next(iter(found))]}.zip" if len(found) == 1 else f"{root}.zip"
    return _zip_response(entries, name)
