"""Server configuration from environment variables."""
import os
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[3]  # /data/mstar/python_tools


def _paths(var: str, default: str) -> list[Path]:
    return [Path(p).resolve() for p in os.environ.get(var, default).split(":") if p]


def _tool_python(tool: str) -> str:
    venv = TOOLS_DIR / tool / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else sys.executable


# browsing and case access are restricted to these trees
ROOTS = _paths("MSTAR_POST_ROOTS", "/data:/data2")
# the Files tab may create/delete inside these (default: all browse roots)
WRITE_ROOTS = _paths("MSTAR_POST_WRITE_ROOTS", "/data:/data2")
DATA_DIR = Path(os.environ.get("MSTAR_POST_DATA", TOOLS_DIR.parent / "mstar_post_data")).resolve()
PROJECTS_DIR = DATA_DIR / "projects"
CACHE_DIR = DATA_DIR / "cache"
# converted surfaces, isosurfaces and streamlines kept on disk; least recently used go first
CACHE_MAX_BYTES = int(float(os.environ.get("MSTAR_POST_CACHE_GB", "20")) * 1024 ** 3)
DB_PATH = DATA_DIR / "jobs.db"
MAX_JOBS = int(os.environ.get("MSTAR_POST_MAX_JOBS", "1"))
# jobs of tasks that run one job per case side by side (Task.parallel, e.g. the PIMC workflow)
# have a queue of their own: this many at a time, next to the MAX_JOBS of the other tasks
MAX_PARALLEL_JOBS = int(os.environ.get("MSTAR_POST_MAX_PARALLEL_JOBS", "8"))

STATS_SUMMARY = Path(os.environ.get(
    "MSTAR_STATS_SUMMARY", TOOLS_DIR / "mstar_stats_summary" / "mstar_stats_summary.py"))
STATS_SUMMARY_PY = os.environ.get("MSTAR_STATS_SUMMARY_PY", sys.executable)
ZONER = Path(os.environ.get("MSTAR_ZONER", TOOLS_DIR / "cfd_zoner" / "cfd_zoner.py"))
ZONER_PY = os.environ.get("MSTAR_ZONER_PY", _tool_python("cfd_zoner"))
CALC_UA = Path(os.environ.get("MSTAR_CALC_UA", TOOLS_DIR / "heat_transfer" / "calc_ua.py"))
CALC_UA_PY = os.environ.get("MSTAR_CALC_UA_PY", _tool_python("heat_transfer"))
PIMC = Path(os.environ.get("MSTAR_PIMC", TOOLS_DIR / "PIMC_Purdue" / "pimc_workflow.py"))
PIMC_PY = os.environ.get("MSTAR_PIMC_PY", _tool_python("PIMC_Purdue"))

# the reactor list of the Mixing Lab app: the menu a case's reactor is chosen from (app/reactors.py)
REACTORS_CSV = Path(os.environ.get("MSTAR_POST_REACTORS", "/opt/apps/mixing_lab_2/data/reactors.csv"))
# every case needs a reactor name before a calculation runs on it (0 = not asked for)
REQUIRE_REACTOR = os.environ.get("MSTAR_POST_REQUIRE_REACTOR", "1") != "0"

# --- multi-user hosting -------------------------------------------------------------
# Root-installed helpers (deploy/install.sh) let the service act as the logged-in user:
# fs = file operations, run = job launcher, auth = PAM password check. HELPER_MODE
# "sudo" uses them via `sudo -n -u <user>`; "direct" (no helpers installed, tests, dev)
# runs file operations in-process and jobs as the server account.
HELPER_DIR = Path(os.environ.get("MSTAR_POST_HELPER_DIR", "/usr/local/libexec/mstar_post"))
HELPER_MODE = os.environ.get("MSTAR_POST_HELPER_MODE") or (
    "sudo" if (HELPER_DIR / "fs").is_file() and (HELPER_DIR / "run").is_file() else "direct")
# the repo copies of the helpers, imported in direct mode
HELPER_SRC = Path(__file__).resolve().parents[2] / "deploy" / "helpers"
# how helpers are invoked as another user (tests replace this with a fake sudo)
SUDO = os.environ.get("MSTAR_POST_SUDO", "sudo -n").split()
# accounts allowed to manage everyone's projects/jobs (the server account always is)
ADMINS = {a.strip() for a in os.environ.get("MSTAR_POST_ADMINS", "").split(",") if a.strip()}
# system accounts below this uid never count as logged-in users
MIN_UID = int(os.environ.get("MSTAR_POST_MIN_UID", "1000"))
SESSION_HOURS = float(os.environ.get("MSTAR_POST_SESSION_HOURS", "12"))
SECRET_PATH = DATA_DIR / "secret.key"


def ensure_dirs() -> None:
    for d in (PROJECTS_DIR, CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)
