"""Post-processing task registry: parameter schemas and command builders.

A task turns (project, included cases, params, run dir) into commands for the
job queue. Every output goes to the run dir; case folders are only read.
"""
from __future__ import annotations

import math
import os
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from fastapi import HTTPException

from app import config
from app.paths import safe_path, under


@dataclass
class Task:
    id: str
    label: str
    description: str
    params: list[dict]
    build: Callable[[dict, list[dict], dict, Path], list[dict]]
    per_case: bool = False
    presets: list[dict] = field(default_factory=list)
    group: str = "addon"          # "base" = run first on every simulation; "addon" = optional extras
    launcher: str | None = None   # task id the root-installed launcher knows (same script); default = id
    # a case setting the task needs, {"setting": key of case_info settings, "value", "what"}: the
    # Run tab names the selected cases that do not have it (the script refuses those cases)
    requires: dict | None = None

    def public(self) -> dict:
        return {"id": self.id, "label": self.label, "description": self.description,
                "params": self.params, "presets": self.presets, "per_case": self.per_case,
                "group": self.group, "requires": self.requires}


def P(name, label, type="number", default=None, help="", group="", **kw) -> dict:
    """A task parameter. Numbers may carry a range: gt (exclusive lower bound), min, max."""
    return {"name": name, "label": label, "type": type, "default": default,
            "help": help, "group": group, **kw}


def _opt(argv: list[str], flag: str, value) -> None:
    if value is None or value == "" or value == []:
        return
    if isinstance(value, bool):
        if value:
            argv.append(flag)
    elif isinstance(value, list):
        argv += [flag, *map(str, value)]
    else:
        argv += [flag, str(value)]


def _in_range(p: dict, v: float) -> None:
    if not math.isfinite(v):
        raise ValueError("must be a finite number")
    if "gt" in p and not v > p["gt"]:
        raise ValueError(f"must be greater than {p['gt']:g}")
    if "min" in p and v < p["min"]:
        raise ValueError(f"must be at least {p['min']:g}")
    if "max" in p and v > p["max"]:
        raise ValueError(f"must be at most {p['max']:g}")


def coerce(task: Task, raw: dict) -> dict:
    """Validated params with defaults filled in."""
    out = {}
    for p in task.params:
        v = raw.get(p["name"], p["default"])
        if v is None or v == "":
            if p.get("required"):
                raise HTTPException(422, f"{p['label']}: required")
            out[p["name"]] = None
            continue
        try:
            if p["type"] == "number":
                v = float(v)
                _in_range(p, v)
            elif p["type"] == "integer":
                v = int(v)
                _in_range(p, v)
            elif p["type"] == "bool":
                v = bool(v)
            elif p["type"] == "list":
                v = shlex.split(v) if isinstance(v, str) else [str(x) for x in v]
                # the values follow a flag on the command line: one starting with "-" would be an option
                if any(x.startswith("-") for x in v):
                    raise ValueError("a value cannot start with '-'")
            elif p["type"] == "select":
                if v not in [o["value"] for o in p["options"]]:
                    raise ValueError(f"must be one of {[o['value'] for o in p['options']]}")
            else:
                v = str(v)
        except (TypeError, ValueError, OverflowError) as e:
            raise HTTPException(422, f"{p['label']}: {e}")
        out[p["name"]] = v
    return out


def default_label(task: Task, prm: dict, n_cases: int) -> str:
    """Task name, switched-on options and case count, e.g.
    'M-Star Stats summary + dispersion + uniformity, 5 cases'."""
    on = [p["name"] for p in task.params
          if p["type"] == "bool" and prm.get(p["name"]) and not p["default"]]
    return "".join([task.label, *(f" + {n}" for n in on),
                    f", {n_cases} case{'s' * (n_cases != 1)}"])


# ------------------------------------------------------------------ tasks

_STEADY = ("time", "--time"), ("window", "--window"), ("tol", "--tol")


def _moved(project: dict, case: dict) -> bool:
    """The case folder is no longer <root>/<id> (relocated on its own)."""
    return os.path.normpath(case["path"]) != os.path.normpath(os.path.join(project["root"], case["id"]))


def _stats_argv(project: dict, cases: list[dict], run: Path) -> list[str]:
    argv = [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY)]
    if project["single"]:
        argv += [cases[0]["path"] if cases else project["root"], "--output-root", str(run)]
    else:
        argv += [project["root"], "--batch", "--output-root", str(run)]
        # the script finds --cases ids under the root; a relocated case is named with its folder
        here = [c["id"] for c in cases if not _moved(project, c)]
        if here:
            argv += ["--cases", *here]
        argv += [f"--case-dir={c['id']}={c['path']}" for c in cases if _moved(project, c)]
        _opt(argv, "--ref-case", project.get("ref_case"))
    return argv


def _stats_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    argv = _stats_argv(project, cases, run)
    for name, flag in (*_STEADY, ("mix_rsd", "--mix-rsd"), ("means_vars", "--means-vars")):
        _opt(argv, flag, prm.get(name))
    cmds = [{"argv": argv}]
    if prm.get("canon_body", True):
        cmds.append({"argv": rename_body_argv(run, project.get("ref_case"))})
    return cmds


def rename_body_argv(run: Path, ref_case: str | None = None) -> list[str]:
    """Command normalising the impeller body name ('Moving Body', 'agitator' ->
    'Agitator') in every result file under run (mstar_stats_summary --rename-body)."""
    argv = [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY), str(run), "--rename-body"]
    _opt(argv, "--ref-case", ref_case)
    return argv


_STEADY_PARAMS = [
    P("time", "Steady-state start [s]", help="blank = auto-detect from the mean velocity plateau",
      group="Steady state", min=0),
    P("window", "Detection window [s]", default=1.0, group="Steady state", gt=0),
    P("tol", "Drift tolerance [-]", default=0.02, group="Steady state", gt=0),
]

STATS = Task(
    id="stats_summary", label="M-Star Stats summary", group="base",
    description="The base post-processing of any M-Star run: steady-state mean/std of "
                "every Stats variable, mixing times, impeller power, Po, P/V, Kolmogorov "
                "scale and the blend-time correlation, plus the case settings "
                "(mstar_stats_summary.py). Writes batch_summary*.csv and per-case "
                "stats_summary*.csv; all plotting is done in the app. Run this first; add "
                "dispersion, heat transfer or zoning on top.",
    params=[
        *_STEADY_PARAMS,
        P("mix_rsd", "Mixing RSD threshold [%]", default=5.0, group="Steady state", gt=0,
          help="a tracer counts as mixed when its RSD stays below this"),
        P("means_vars", "Means-table variables", "list",
          help="blank = default list (dissipation, velocity, power number, ...); the All results "
               "view offers every variable regardless",
          group="Outputs"),
        P("canon_body", "Impeller body name = Agitator", "bool", True,
          help="M-Star's 'Moving Body' and 'agitator' are the same impeller: rename both to "
               "'Agitator' in every output so cases share columns", group="Outputs"),
    ],
    build=_stats_build,
)


def _dispersion_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    argv = _stats_argv(project, cases, run) + ["--dispersion", "--addons-only"]
    if prm.get("uniformity", True):
        argv.append("--uniformity")
    for name, flag in (*_STEADY, ("disp_time", "--disp-time"), ("sigma", "--sigma"),
                       ("rho_continuous", "--rho-continuous"),
                       ("dispersed_fraction", "--dispersed-fraction"),
                       ("vessel_diameter", "--vessel-diameter"),
                       ("min_d_dx", "--min-d-dx"), ("min_voxels", "--min-voxels"),
                       ("eps_ratio", "--eps-ratio"), ("k_phi", "--k-phi"),
                       ("diff_c", "--diff-c"), ("diff_d", "--diff-d"),
                       ("partition", "--partition"), ("dc0", "--dc0"),
                       ("zone_scales", "--zone-scales"), ("vertical_axis", "--vertical-axis"),
                       ("workers", "--workers")):
        _opt(argv, flag, prm.get(name))
    if not prm.get("reuse", True):
        argv.append("--no-reuse")
    cmds = [{"argv": argv}]
    if prm.get("canon_body", True):
        cmds.append({"argv": rename_body_argv(run, project.get("ref_case"))})
    return cmds


DISPERSION = Task(
    id="dispersion", label="Liquid-liquid dispersion", launcher="stats_summary",
    description="Add-on for immiscible two-fluid runs: interfacial area a(t) and its "
                "kinetics (a0, a_ss, E, t90/t95, tau), drop statistics from the VOF "
                "surface (n_drops, d32, F_disp, coverage), the Hinze resolution check, "
                "a grid-resolution and accuracy assessment (correlation d32, cells per drop, "
                "area bounds and best estimate, settling, dispersion state; dispersion_assessment.csv) "
                "and, optionally, phase uniformity (zonal CoV, segregation index, "
                "continuity) and a two-film mass-transfer estimate from global averages "
                "(k_c, k_d, K_oc a, extraction time; give the diffusivities and m). "
                "Writes batch_summary_dispersion*.csv / _uniformity*.csv "
                "and per-case time series (dispersion_timeseries, vof_structures, "
                "phase_uniformity, phase_continuity); the base Stats summary is not repeated.",
    params=[
        *_STEADY_PARAMS,
        P("disp_time", "Dispersion start time [s]", help="blank = a(t) plateau",
          group="Dispersion", min=0),
        P("sigma", "Interfacial tension [N/m]", help="blank = input.xml surface tension",
          group="Dispersion", gt=0),
        P("rho_continuous", "Continuous-phase density [kg/m3]", help="blank = input.xml", group="Dispersion",
          gt=0),
        P("dispersed_fraction", "Dispersed fraction [-]", help="blank = minority fraction from Fluid.txt",
          group="Dispersion", gt=0, max=1),
        P("vessel_diameter", "Vessel diameter [m]", help="checks a0 against the flat interface",
          group="Dispersion", gt=0),
        P("min_d_dx", "Min drop size [dx]", default=4.0, group="Dispersion", gt=0),
        P("min_voxels", "Min drop volume [voxels]", default=8.0, group="Dispersion", min=0),
        P("eps_ratio", "Local/mean eps ratio", default=1.0, group="Dispersion", gt=0),
        P("k_phi", "Holdup correction k_phi", default=0.0, group="Dispersion", min=0),
        P("diff_c", "Solute diffusivity, continuous phase [m2/s]", group="Mass transfer", gt=0,
          help="enables the two-film estimate (global averages): k_c, k_d, K_oc a, extraction time; typical liquids 1e-9"),
        P("diff_d", "Solute diffusivity, dispersed phase [m2/s]", group="Mass transfer", gt=0),
        P("partition", "Distribution coefficient m = C_d*/C_c* [-]", group="Mass transfer", gt=0,
          help="equilibrium ratio dispersed/continuous; needed for K_oc a and the extraction time"),
        P("dc0", "Initial driving force C_c - C_d/m [mol/m3]", group="Mass transfer",
          help="optional: initial transfer rate N0 [mol/s]"),
        P("uniformity", "Phase uniformity metrics", "bool", True,
          help="zonal CoV, segregation index, holdup profile, continuity (.vti)", group="Uniformity"),
        P("zone_scales", "Zone scales NZxNR", "list", "10x3", group="Uniformity"),
        P("vertical_axis", "Vertical axis", "select", "y", group="Uniformity",
          options=[{"value": a, "label": a} for a in "xyz"]),
        P("canon_body", "Impeller body name = Agitator", "bool", True, group="Outputs",
          help="normalise 'Moving Body' / 'agitator' to 'Agitator' in the outputs"),
        P("reuse", "Reuse earlier results when VTK files are gone", "bool", True, group="Outputs",
          help="VOF-drop and uniformity metrics of cases whose .vtp/.vti output was deleted are taken "
               "from the newest earlier dispersion run of this project; the rest is recomputed"),
        P("workers", "Frames analysed in parallel", "integer", 4, group="Outputs", min=1,
          help="processes reading the VTK frames side by side (same results as 1); each holds one frame "
               "in memory, about 35 bytes per voxel (5 GB for a 149 M-cell grid)"),
    ],
    build=_dispersion_build,
    presets=[
        {"label": "Dispersion + uniformity", "params": {}},
        {"label": "Dispersion only", "params": {"uniformity": False}},
    ],
)


def _gas_liquid_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    if not (prm.get("diffusivity") or 0) > 0:
        raise HTTPException(422, "Gas diffusivity in the liquid [m2/s]: must be a positive number")
    argv = _stats_argv(project, cases, run) + ["--gas-liquid", prm.get("route") or "free-surface",
                                               "--addons-only"]
    for name, flag in (*_STEADY, ("diffusivity", "--gas-diffusivity"), ("nu", "--gas-nu"),
                       ("renewal_length", "--renewal-length"), ("workers", "--workers")):
        _opt(argv, flag, prm.get(name))
    if not prm.get("local", True):
        argv.append("--gas-no-local")
    if not prm.get("reuse", True):
        argv.append("--no-reuse")
    return [{"argv": argv}]


GAS_LIQUID = Task(
    id="gas_liquid", label="Gas-Liquid Mass Transfer", launcher="stats_summary",
    description="Add-on for runs with M-Star's free-surface model: liquid-side mass transfer of a gas "
                "through the free surface. Specific free-surface area a = A/V_liq and kL, kLa of "
                "several models (Lamont-Scott, Kawase-Moo-Young, Kastanek, rigid surface, Higbie, "
                "Thomas, surface divergence), each from the Stats files (bulk dissipation = impeller "
                "power / liquid mass, and the surface means of Interface.txt; at every Stats sample) "
                "and from the fields at the surface in the VTK output, integrated over the surface "
                "(per VOF surface frame). Also the grid a calculation without a kL model would need "
                "(Kolmogorov scale and concentration film at the surface against the voxel size), "
                "whether the grid holds the surface shape and entrained bubbles, and whether the "
                "liquid mixes faster than the gas transfers. Writes batch_summary_gas_liquid*.csv "
                "and per case gas_liquid_timeseries.csv, gas_liquid_surface.csv and "
                "gas_liquid_assessment.csv; the base Stats summary is not repeated.",
    requires={"setting": "Fluid model", "value": "free surface", "what": "M-Star's free-surface model"},
    params=[
        P("route", "Transfer route", "select", "free-surface", group="Gas-liquid system",
          options=[{"value": "free-surface", "label": "Free surface only (no sparged or entrained gas)"}],
          help="the gas reaches the liquid through the free surface alone; needs M-Star's free-surface model"),
        P("diffusivity", "Gas diffusivity in the liquid [m2/s]", group="Gas-liquid system", required=True, gt=0,
          help="of the dissolved gas in the liquid, e.g. O2 in water at 25 C: 2.1e-9"),
        P("nu", "Liquid kinematic viscosity [m2/s]", group="Gas-liquid system", help="blank = input.xml", gt=0),
        P("renewal_length", "Surface renewal length L [m]", group="Gas-liquid system", gt=0,
          help="Higbie contact time t_c = L / surface speed; blank = half the tank diameter"),
        *_STEADY_PARAMS,
        P("local", "Local estimate from the VTK output", "bool", True, group="Local estimate",
          help="kL from the dissipation, speed and surface divergence at the free surface (Volume VOF "
               "Surface .vtp + Volume .vti), integrated over the surface; off = Stats files only"),
        P("reuse", "Reuse earlier results when VTK files are gone", "bool", True, group="Local estimate",
          help="the local estimate of cases whose .vtp/.vti output was deleted is taken from the newest "
               "earlier Gas-Liquid Mass Transfer run of this project; the rest is recomputed"),
        P("workers", "Frames analysed in parallel", "integer", 4, group="Local estimate", min=1,
          help="processes reading the VOF surface frames side by side (same results as 1)"),
    ],
    build=_gas_liquid_build,
    presets=[
        {"label": "Stats + local (VTK)", "params": {}},
        {"label": "Stats files only", "params": {"local": False}},
    ],
)


def _per_case_dirs(cases: list[dict], run: Path) -> list[Path]:
    from app.jobs import make_shared_dir
    dirs = []
    for c in cases:
        d = run / c["id"]
        make_shared_dir(d)
        dirs.append(d)
    return dirs


def _zoner_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    cmds = []
    for c, d in zip(cases, _per_case_dirs(cases, run)):
        argv = [config.ZONER_PY, str(config.ZONER), c["path"], "--output-dir", str(d),
                "--no-plots", "--no-render"]  # CSVs only; the app draws the figures
        if not prm.get("vti"):
            argv.append("--no-vti")
        for name, flag in (("variable", "--variable"), ("n_zones", "--n-zones"),
                           ("time", "--time"), ("steady_on", "--steady-on"),
                           ("tol", "--tol"), ("window", "--window"),
                           ("linear", "--linear"), ("log_bins", "--log-bins"),
                           ("instantaneous", "--instantaneous"),
                           ("min_zone_frac", "--min-zone-frac"),
                           ("no_impeller_zone", "--no-impeller-zone")):
            _opt(argv, flag, prm.get(name))
        cmds.append({"argv": argv, "cwd": str(d), "continue_on_error": True})
    return cmds


ZONER = Task(
    id="cfd_zoner", label="CFD zoner", per_case=True,
    description="Add-on: value-based zoning of a Volume .vti field (k-means), per-zone "
                "statistics and heterogeneity metrics (cfd_zoner.py), run per case. The field "
                "analysed is the time average over the output frames from the steady start on "
                "(or M-Star's Time-Avg array of the last frame when the output has one); all "
                "liquid cells (non-zero velocity) of all GPU blocks are used. Writes "
                "zones.csv, heterogeneity.csv, zoner_summary.csv (one row of scalar results), "
                "the zone maps as data (zone_slices.csv + zone_slice_<view>.csv), the plot data "
                "(histogram, exposure CDF, profiles, zone weights, time trace) as CSVs and, on "
                "request, zones.vti. Plots > Zones compares the zones of all cases.",
    params=[
        P("variable", "Variables", "list", "edr",
          help="aliases: edr, tke, velocity, shear, tracer, kolmogorov, micromixing"),
        P("n_zones", "Number of zones", "integer", help="blank = auto (silhouette)", min=2),
        P("time", "Averaging start [s]", min=0,
          help="blank = steady-state detection (last 25 % of the run without a plateau); frames from "
               "this time to the last one are averaged, with 'Instantaneous field' it is the frame analysed"),
        P("steady_on", "Steady state on", "select", "variable",
          options=[{"value": "variable", "label": "variable"},
                   {"value": "power", "label": "power"}]),
        P("tol", "Drift tolerance", default=0.02, gt=0),
        P("window", "Window [s]", default=1.0, gt=0),
        P("linear", "Cluster linear values", "bool", False),
        P("log_bins", "Fixed log bins", "bool", False),
        P("instantaneous", "Instantaneous field", "bool", False,
          help="analyse one instantaneous frame instead of the time average: its statistics "
               "scatter from frame to frame"),
        P("min_zone_frac", "Min sub-zone fraction", default=0.005, min=0, max=0.99,
          help="smaller sub-zones, and whole value classes, are merged into their neighbour"),
        P("no_impeller_zone", "No impeller zone", "bool", False),
        P("vti", "Write zones.vti", "bool", False,
          help="the zone classes as a volume file for ParaView (about 0.5 GB per case and variable "
               "on a 150 M-cell grid); the app does not need it"),
    ],
    build=_zoner_build,
)


def _ua_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    cmds = []
    for c, d in zip(cases, _per_case_dirs(cases, run)):
        argv = [config.CALC_UA_PY, str(config.CALC_UA), c["path"], "--csv", str(d / "ua.csv")]
        for name, flag in (("body", "--body"), ("wall_temp", "--wall-temp"),
                           ("t_start", "--t-start"), ("t_end", "--t-end")):
            _opt(argv, flag, prm.get(name))
        cmds.append({"argv": argv, "cwd": str(d), "continue_on_error": True})
    return cmds


UA = Task(
    id="calc_ua", label="Heat transfer U / UA", per_case=True,
    description="Add-on for runs with a heated or cooled wall: overall UA and U from "
                "the wall heat flux and a lumped energy balance, with the film "
                "coefficient when the wall conducts (heat_transfer/calc_ua.py), run per case. "
                "Writes ua.csv (time series of T, Q, UA, U and the lumped model).",
    params=[P("body", "Body name", "string", help="blank = the static body with a thermal boundary condition"),
            P("wall_temp", "Wall temperature [K]", help="blank = from input.xml / the body's Stats file", gt=0),
            P("t_start", "Start time [s]", default=0.0, min=0), P("t_end", "End time [s]", gt=0)],
    build=_ua_build,
)


def _custom_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    script = safe_path(prm["script"]) if prm.get("script") else None
    if script is None or not script.is_file():
        raise HTTPException(422, "script must be an existing file")
    interp = prm.get("interpreter") or sys.executable
    if interp != sys.executable and not any(
            under(Path(interp).resolve(), r) for r in config.ROOTS):
        raise HTTPException(422, "interpreter must be inside the allowed roots")
    tmpl = shlex.split(prm.get("args") or "")

    def fill(ctx: dict) -> list[str]:
        try:
            return [a.format(**ctx) for a in tmpl]
        except (KeyError, IndexError) as e:
            raise HTTPException(422, f"unknown placeholder {e} in arguments")

    base = {"root": project["root"], "run": str(run),
            "cases": " ".join(c["path"] for c in cases)}
    if prm.get("per_case"):
        return [{"argv": [interp, str(script), *fill({**base, "case": c["path"],
                                                      "case_id": c["id"], "out": str(d)})],
                 "cwd": str(d), "continue_on_error": True}
                for c, d in zip(cases, _per_case_dirs(cases, run))]
    return [{"argv": [interp, str(script), *fill({**base, "out": str(run)})]}]


CUSTOM = Task(
    id="custom_script", label="Custom script",
    description="Run any Python script on the selected cases. Argument "
                "placeholders: {case}, {case_id}, {out} (per-case output dir), "
                "{root}, {run}, {cases}.",
    params=[P("script", "Script path", "string"),
            P("interpreter", "Python interpreter", "string", sys.executable),
            P("args", "Arguments", "string", "{case} --output {out}"),
            P("per_case", "Run once per case", "bool", True)],
    build=_custom_build,
)

TASKS: dict[str, Task] = {t.id: t for t in (STATS, DISPERSION, GAS_LIQUID, UA, ZONER, CUSTOM)}
