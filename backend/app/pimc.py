"""PIMC compartmentalisation workflow (../PIMC_Purdue/pimc_workflow.py): what the Run tab
shows before a batch is started. The script itself answers which Volume frames the cases
have, the time points they share and what its clean-up would delete (`plan`, read-only)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from fastapi import HTTPException

from app import config

PLAN_TIMEOUT_S = 120


def plan(case_dirs: list[str], only: list[str] | None = None, time: float | None = None) -> dict:
    """The script's plan for these case folders; `only` = the ones that must share the
    time point (default all), `time` = the time point wanted (default the latest shared)."""
    if not config.PIMC.is_file():
        raise HTTPException(501, f"the PIMC workflow script is not installed ({config.PIMC})")
    argv = [config.PIMC_PY, str(config.PIMC), "plan"]
    for c in case_dirs:
        argv += ["--case", c]
    for c in only or []:
        argv += ["--only", c]
    if time is not None:
        argv += ["--time", repr(float(time))]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=PLAN_TIMEOUT_S,
                           stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(502, f"the PIMC workflow script could not be asked: {e}")
    if r.returncode != 0:
        raise HTTPException(422, (r.stderr or r.stdout).strip()[-600:] or "the PIMC workflow script failed")
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise HTTPException(502, "the PIMC workflow script did not answer with JSON")


def batch_folders(project: dict) -> list[dict]:
    """Folders that directly hold cases of the project: {path, cases, included}."""
    out: dict[str, dict] = {}
    for c in project["cases"]:
        parent = str(Path(c["path"]).parent)
        f = out.setdefault(parent, {"path": parent, "cases": 0, "included": 0})
        f["cases"] += 1
        f["included"] += bool(c.get("included"))
    return sorted(out.values(), key=lambda f: f["path"])


def unlisted_cases(folder: Path, known: set[str]) -> list[str]:
    """Sub-folders of `folder` that hold M-Star results (a Stats folder) but are not cases of
    the project yet: "Rediscover" on the Cases tab adds them."""
    try:
        subs = sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        return []
    return [p.name for p in subs
            if str(p) not in known and ((p / "out" / "Stats").is_dir() or (p / "Stats").is_dir())]
