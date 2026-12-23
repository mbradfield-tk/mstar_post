"""Post-processing task registry: parameter schemas and command builders.

A task turns (project, included cases, params, run dir) into commands for the
job queue. Every output goes to the run dir; case folders are only read (the one
exception is the clean-up step of the PIMC workflow, which the user switches on).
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
    # one job per selected case instead of one job for all of them
    job_per_case: bool = False
    # its jobs run side by side in the queue of their own (config.MAX_PARALLEL_JOBS)
    parallel: bool = False
    # settings that depend on all selected cases together (e.g. the time point they share),
    # worked out once before the cases are split into jobs: (project, cases, params) -> params
    prepare: Callable[[dict, list[dict], dict], dict] | None = None

    def public(self) -> dict:
        return {"id": self.id, "label": self.label, "description": self.description,
                "params": self.params, "presets": self.presets, "per_case": self.per_case,
                "group": self.group, "requires": self.requires,
                "job_per_case": self.job_per_case}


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
    on = [p["name"] for p in task.params  # the image options say nothing about what was calculated
          if p["type"] == "bool" and prm.get(p["name"]) and not p["default"] and p.get("group") != "Images"]
    return "".join([task.label, *(f" + {n}" for n in on),
                    f", {n_cases} case{'s' * (n_cases != 1)}"])


def case_label(base: str, project: dict, case: dict) -> str:
    """Label of the job of one case (Task.job_per_case): '<base>: <case name>'."""
    name = (project.get("aliases") or {}).get(case["id"]) or Path(case["path"]).name or case["id"]
    return f"{base}: {name}"


# ------------------------------------------------------------------ tasks

_STEADY = ("time", "--time"), ("window", "--window"), ("tol", "--tol")


def _moved(project: dict, case: dict) -> bool:
    """The case folder is no longer <root>/<id> (relocated on its own)."""
    return os.path.normpath(case["path"]) != os.path.normpath(os.path.join(project["root"], case["id"]))


def _reactor_argv(cases: list[dict], batch: bool = True) -> list[str]:
    """The reactor of each case for the stats script (settings table, figures): one word per
    option, so a name can hold spaces and start with any character."""
    if not batch:
        return [f"--reactor={c['reactor']}" for c in cases[:1] if c.get("reactor")]
    return [f"--case-reactor={c['id']}={c['reactor']}" for c in cases if c.get("reactor")]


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
    return argv + _reactor_argv(cases, batch=not project["single"])


# --- images (mstar_stats_summary --images): figures kept with the results --------------------
_IMAGE_SCALES = [{"value": "auto", "label": "Automatic (log for dissipation, shear, strain rate, ...)"},
                 {"value": "linear", "label": "Linear"}, {"value": "log", "label": "Logarithmic"}]
_IMAGE_RANGES = [{"value": "case", "label": "Each case its own range"},
                 {"value": "shared", "label": "One range for all cases of this run"}]


def _image_params(fields: str, series: bool = True) -> list[dict]:
    """The Images group of a task: `fields` = what is drawn when the Fields box is left blank."""
    what = "the key Stats variables over time with the table of their steady means" if series \
        else "the time series of this calculation"
    where = {"x": "blank = 0 (the middle of the grid when 0 lies outside it)",
             "y": "blank = the middle of the liquid (the vertical axis)",
             "z": "blank = 0 (the middle of the grid when 0 lies outside it)"}
    return [
        P("images", "Export images (PNG)", "bool", True, group="Images",
          help="figures kept with the results, so the VTK output can be deleted afterwards: sections of the "
               f"Volume fields through the middle of the vessel (x, y, z) and {what}; each names the case "
               "and its settings. Shown under Results > Images"),
        P("image_fields", "Fields", "list", group="Images",
          help="parts of the names of the Volume arrays to draw, e.g. velocity shear \"energy dissipation\"; "
               f"blank = {fields}"),
        P("image_average", "Also the mean over the output frames", "bool", False, group="Images",
          help="a second figure per field: its mean over the Volume frames from the steady-state start on "
               "(reads every one of those frames)"),
        P("image_time", "Frame time [s]", group="Images", min=0,
          help="the output frame nearest this time is drawn; blank = the last one"),
        *(P(f"image_{a}", f"Section {a} [m]", group="Images",
            help=f"position of the section normal to {a}; {where[a]}") for a in "xyz"),
        P("image_scale", "Colour scale", "select", "auto", group="Images", options=_IMAGE_SCALES),
        P("image_range", "Colour range", "select", "case", group="Images", options=_IMAGE_RANGES,
          help="1st to 99th percentile of the field in the liquid on the sections: of each case, or one "
               "range for all cases of the run so their figures can be compared"),
    ]


def _image_argv(argv: list[str], project: dict, prm: dict) -> list[str]:
    """The image options of the script (nothing when the images are switched off)."""
    if not prm.get("images", True):
        return argv
    argv.append("--images")
    for name, flag in (("image_fields", "--image-fields"), ("image_average", "--image-average"),
                       ("image_time", "--image-time"), ("image_x", "--image-x"), ("image_y", "--image-y"),
                       ("image_z", "--image-z"), ("image_scale", "--image-scale"),
                       ("image_range", "--image-range")):
        _opt(argv, flag, prm.get(name))
    # the project (and the programme it belongs to, unless that was left as "none") is named in the figures
    named = [str(x).strip() for x in (project.get("name"), project.get("program")) if x]
    note = ", ".join(x for x in named if x.lower() not in ("", "none", "n/a", "-"))
    if note and not note.startswith("-"):
        argv += ["--image-project", note]
    return argv


def images_step(project: dict, cases: list[dict], prm: dict, run: Path, fields: list[str],
                csvs: list[str]) -> list[dict]:
    """Last step of a job of another script (heat transfer, zoner): the images of every case,
    drawn by mstar_stats_summary --images-only into <run>/<case id>/images. `fields` = the
    Volume arrays drawn when the Fields box is blank, `csvs` = the time series the job wrote
    per case. It runs under the stats_summary launcher and its failure does not fail the job."""
    if not prm.get("images", True) or not cases:
        return []
    argv = [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY), project["root"], "--batch",
            "--output-root", str(run), *(f"--case-dir={c['id']}={c['path']}" for c in cases),
            *_reactor_argv(cases), "--images-only", "--image-series"]  # --image-series without names: no Stats figure
    argv = _image_argv(argv, project, {**prm, "image_fields": prm.get("image_fields") or fields})
    argv.remove("--images")
    _opt(argv, "--image-csv", csvs)
    return [{"argv": argv, "continue_on_error": True, "launcher": "stats_summary", "label": "Images"}]


def _stats_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    argv = _stats_argv(project, cases, run)
    for name, flag in (*_STEADY, ("mix_rsd", "--mix-rsd"), ("means_vars", "--means-vars")):
        _opt(argv, flag, prm.get(name))
    _image_argv(argv, project, prm)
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
                "stats_summary*.csv, and images that stay when the VTK output is deleted: "
                "sections of every Volume field through the middle of the vessel, the key "
                "variables over time and the table of their steady means. Run this first; add "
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
        *_image_params("every scalar and vector field of the output (velocity, shear stress, "
                       "dissipation, pressure, ...)"),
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
    _image_argv(argv, project, prm)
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
        *_image_params("the volume fraction of each fluid and the energy dissipation rate", series=False),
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
    return [{"argv": _image_argv(argv, project, prm)}]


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
        *_image_params("the scalar concentrations, the volume fraction (free surface), the energy "
                       "dissipation rate and the velocity magnitude", series=False),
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
    # the fields that were zoned, by the array names the script's aliases stand for
    fields = [_ZONER_FIELDS.get(v.lower().strip(), v.lower().strip()) for v in prm.get("variable") or ["edr"]]
    return cmds + images_step(project, cases, prm, run, fields, ["time_trace.csv"])


_ZONER_FIELDS = {"edr": "energy dissipation rate", "tke": "kinetic energy", "velocity": "velocity magnitude",
                 "shear": "resolved shear stress", "tracer": "concentration", "kolmogorov": "kolmogorov",
                 "micromixing": "micromixing"}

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
        *_image_params("the variables that are zoned", series=False),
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
    return cmds + images_step(project, cases, prm, run, ["temperature"], ["ua.csv"])


UA = Task(
    id="calc_ua", label="Heat transfer U / UA", per_case=True,
    description="Add-on for runs with a heated or cooled wall: overall UA and U from "
                "the wall heat flux and a lumped energy balance, with the film "
                "coefficient when the wall conducts (heat_transfer/calc_ua.py), run per case. "
                "Writes ua.csv (time series of T, Q, UA, U and the lumped model) and images of the "
                "temperature field and of that time series.",
    params=[P("body", "Body name", "string", help="blank = the static body with a thermal boundary condition"),
            P("wall_temp", "Wall temperature [K]", help="blank = from input.xml / the body's Stats file", gt=0),
            P("t_start", "Start time [s]", default=0.0, min=0), P("t_end", "End time [s]", gt=0),
            *_image_params("the temperature fields", series=False)],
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

# --- PIMC compartmentalisation workflow (../PIMC_Purdue/pimc_workflow.py) ---------------
PIMC_CLEANUP = [
    {"value": "none", "label": "Keep everything"},
    {"value": "volume", "label": "Delete other Volume time steps"},
    {"value": "all", "label": "Delete all other .vti output"},
]


def _pimc_prepare(project: dict, cases: list[dict], prm: dict) -> dict:
    """The time point every case of the batch has a Volume frame at (the latest one unless a
    time is given) and the tolerance it is matched with; refuses cases the workflow cannot run on."""
    from app import pimc
    plan = pimc.plan([c["path"] for c in cases], time=prm.get("time"))
    by_path = {c["path"]: c["id"] for c in cases}
    bad = [f"{by_path.get(r['path'], r['name'])}: {'; '.join(r['problems'])}"
           for r in plan["cases"] if r["problems"]]
    if plan["problems"] or bad or plan["time"] is None:
        raise HTTPException(422, "; ".join([*plan["problems"], *bad]) or "no common time point")
    out = {**prm, "time": plan["time"], "time_tol": plan["tolerance"]}
    # While a solver of the batch is still running, the time point the cases share is not the end
    # of the simulations: deleting everything else would take the later frames of the cases that
    # have finished. The clean-up is then left out for the whole batch.
    running = [r for r in plan["cases"] if (r.get("solver") or {}).get("state") == "running"]
    if running and (out.get("cleanup") or "none") != "none":
        out["cleanup"] = "none"
        out["cleanup_note"] = (f"clean-up switched off: the solver of {len(running)} of {len(plan['cases'])} "
                               "case(s) of the batch was still running")
    return out


def _pimc_build(project: dict, cases: list[dict], prm: dict, run: Path) -> list[dict]:
    from app.jobs import PROGRESS_FILE
    if prm.get("time") is None or prm.get("time_tol") is None:
        prm = _pimc_prepare(project, cases, prm)
    cmds = []
    for c, d in zip(cases, _per_case_dirs(cases, run)):
        argv = [config.PIMC_PY, str(config.PIMC), "run", c["path"], "--output-dir", str(d),
                "--progress", str(run / PROGRESS_FILE),
                "--time", repr(float(prm["time"])), "--time-tol", repr(float(prm["time_tol"]))]
        for name, flag in (("population", "--population"), ("generations", "--generations"),
                           ("seed", "--seed"), ("workers", "--workers"), ("keep_vtk", "--keep-vtk")):
            _opt(argv, flag, prm.get(name))
        if prm.get("min_share"):
            argv += ["--min-share", repr(float(prm["min_share"]) / 100)]
        if not prm.get("raw_plots", True):
            argv.append("--no-raw-plots")
        argv += ["--cleanup", prm.get("cleanup") or "none"]
        cmds.append({"argv": argv, "cwd": str(d), "continue_on_error": True})
    return cmds


PIMC = Task(
    id="pimc", label="PIMC Workflow", per_case=True, job_per_case=True, parallel=True,
    prepare=_pimc_prepare,
    description="Physics-inspired multi-compartment (PIMC) model of a stirred tank from the CFD result: "
                "the liquid is divided into five compartments (internal bottom, rotating, external "
                "bottom, wall, bulk) whose dimensions a genetic algorithm chooses so that velocity and "
                "energy dissipation are as uniform as possible in each; then the compartment volumes, "
                "mean dissipation and the exchange flows between them are exported for the "
                "compartmental population balance model (PIMC_Purdue/pimc_workflow.py). One job per "
                "case, run side by side, all on the time point the cases of the batch share: the "
                "Volume frame of that time is converted to VTK, optimization.py, "
                "fluxMatrix_parallel.py and the visualisation scripts run in sequence, and the "
                "M-Star .vti files the workflow does not need can be deleted afterwards to free "
                "storage. Writes per case results/ (JSON, figures, mesh_compart.vti), "
                "pimc_summary.csv, compartments.csv, flows.csv and interface_areas.csv.",
    params=[
        P("folder", "Batch folder", "string", group="Batch",
          help="the folder whose sub-folders are the CFD cases of the batch (inside the project folder)"),
        P("time", "Time point [s]", group="Batch", min=0,
          help="blank = the latest time at which every case has a Volume frame (typically the end of the runs)"),
        P("population", "Individuals per generation", "integer", 1000, group="Optimisation", min=10, max=100000),
        P("generations", "Generations", "integer", 10, group="Optimisation", min=1, max=1000),
        P("seed", "Random seed", "integer", 10, group="Optimisation", min=0),
        P("workers", "Processes per case", "integer", 8, group="Optimisation", min=1, max=64,
          help="candidates of a generation evaluated side by side (same result as 1)"),
        P("min_share", "Smallest compartment [% of the liquid]", default=0.0, group="Optimisation", min=0, max=19.9,
          help="candidates with a compartment holding less of the liquid cells are left out; 0 = any "
               "compartment that is not empty (the algorithm as published). On a dished bottom the "
               "optimum otherwise tends to a sliver of an external-bottom compartment"),
        P("raw_plots", "Field figures without compartments", "bool", True, group="Outputs",
          help="CFD_visualization.py: liquid voxels, velocity and dissipation sections"),
        P("keep_vtk", "Keep the converted VTK file", "bool", False, group="Outputs",
          help="VTK/<case>.vtk with U, epsilon and the liquid fraction of the chosen frame (about "
               "20 bytes per voxel); off = removed when the case is done, the M-Star frame stays"),
        P("cleanup", "M-Star output of the case", "select", "all", group="Clean-up of the case folders",
          options=PIMC_CLEANUP,
          help="done when the workflow of a case has succeeded. 'All other .vti output' = the other "
               "Volume time steps, the slices and the boundary-condition file. The Volume frame of the "
               "chosen time always stays, surfaces (.vtp), Stats and input files are never touched, "
               "and a case whose solver is still running is left alone"),
    ],
    build=_pimc_build,
    presets=[
        {"label": "Workflow + clean-up", "params": {}},
        {"label": "Workflow only (keep all files)", "params": {"cleanup": "none"}},
        {"label": "Quick look (200 x 5)", "params": {"population": 200, "generations": 5, "cleanup": "none"}},
    ],
)

TASKS: dict[str, Task] = {t.id: t for t in (STATS, DISPERSION, GAS_LIQUID, UA, ZONER, PIMC, CUSTOM)}
