#!/usr/bin/python3
"""Print /etc/mstar_post/helper.conf: the roots and the whitelisted task commands the
root-installed helpers accept. Called by install.sh and update_helpers.sh (as root).

    helper_conf.py [existing helper.conf]

With an existing file its roots, write roots and minimum uid are kept (they were chosen
at installation) and only the task commands and interpreters are brought up to date.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app import config  # noqa: E402

conf = {
    "roots": [str(r) for r in config.ROOTS],
    "write_roots": [str(r) for r in config.WRITE_ROOTS],
    "min_uid": config.MIN_UID,
}
old = {}
if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
    try:
        old = json.loads(Path(sys.argv[1]).read_text())
    except (OSError, ValueError):
        old = {}
for key in conf:
    if key in old:
        conf[key] = old[key]
conf["tasks"] = {
    "stats_summary": [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY)],
    "cfd_zoner": [config.ZONER_PY, str(config.ZONER)],
    "calc_ua": [config.CALC_UA_PY, str(config.CALC_UA)],
    "pimc": [config.PIMC_PY, str(config.PIMC)],
}
conf["interpreters"] = sorted({sys.executable, *(spec[0] for spec in conf["tasks"].values()),
                               *(old.get("interpreters") or [])})
print(json.dumps(conf, indent=2))
