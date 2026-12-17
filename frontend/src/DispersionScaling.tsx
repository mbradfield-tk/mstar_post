import { useEffect, useMemo, useState } from "react";
import type Plotly from "plotly.js-dist-min";
import { api, caseName, copyText, download, fmt, toCsv, type Project, type Run } from "./api";
import Plot from "./Plot";
import { NEUTRAL } from "./palette";
import { caseColor, type PlotStyle } from "./PlotStyle";
import { loadRunResults, newestFirst, runStamp, selectedCaseIds, type Cell, type RunResults } from "./results";

// Interfacial area and transfer-coefficient scaling between cases of a liquid-liquid dispersion
// (Theory: "Estimate A", "Estimate B" and "case-to-case scaling"). Inputs come from the newest
// finished Liquid-liquid dispersion run of each case (dispersion assessment rows) and, for the
// power, from the newest Stats summary run; everything is a ratio against the reference case.

const COL = {
  aRef: "Specific Area at d32 Reference a = 6 phi/d32 [1/m]",
  dRef: "d32 Reference Estimate [m]",
  cells: "d32 Reference / Voxel Size [m/m]",
  aSS: "Plateau Specific Interfacial Area a_ss [1/m]",
  a0: "Initial Specific Interfacial Area a0 [1/m]",
  epsDisp: "Mean Dissipation for k_c, power-based P/M [W/kg]",
  eps: "Power-based Mean Dissipation P/M [W/kg]",
  pv: "Power per Volume P/V (all impellers) [W/m^3]",
  share: "Continuous-Film Resistance Share at d32 Reference, rigid drops [(s/m)/(s/m)]",
};
const S_COL = /^Segregation Index S \(/;
const D32_IMP = /^d32 Reference Estimate \((.+)\) \[m\]$/;  // per impeller; the smallest governs
const viscCol = (imp: string) => `Viscous-Drop Factor (1 + 0.92 Vi^0.84)^0.6 HIM eq. 12-28 (${imp}) [m/m]`;
const G = 9.81;

type Inputs = {
  S: number | null; phi: number | null; aRef: number | null; dRef: number | null; aSS: number | null;
  a0: number | null; dx: number | null; eps: number | null; epsScaled: string | null; nu: number | null;
  share: number | null; run: string | null;
  rpm: number | null; frd: number | null; visc: number | null;
};
// area basis: Estimate A, Estimate B, or CFD = the resolved interfacial area as it is (no estimate)
type Variant = { key: string; est: "A" | "B" | "CFD"; k: "area" | "kc" | "kd" | "series"; label: string };
const BASES = ["A", "B", "CFD"] as const;
const BASIS_HELP: Record<Variant["est"], string> = { A: "Estimate A", B: "Estimate B", CFD: "resolved CFD area, no estimate" };
// ordered by assumption, so the three area bases of the same one stand side by side
const VARIANTS: Variant[] = ([["area", "area only"], ["kc", "with k_c"], ["kd", "with k_d"], ["series", "series K"]] as const)
  .flatMap(([k, l]) => BASES.map((est) => ({ key: `${est}_${k}`, est, k, label: `${est}: ${l}` })));
// options listed in the hold-time / rate factor table and chart unless the user picks others
const DEFAULT_SHOWN = VARIANTS.filter((v) => v.k === "area" || v.k === "series").map((v) => v.key);
// the options a state saved before the CFD basis existed knew about (its other options take their default)
const KNOWN_V1 = VARIANTS.filter((v) => v.est !== "CFD").map((v) => v.key);
// cases whose lattice spacing differs by more than this have resolved areas that are not comparable
const DX_SPREAD = 1.2;
const VARIANT_HELP: Record<Variant["k"], string> = {
  area: "area ratio only: fast reaction at the interface, the film coefficients do not matter",
  kc: "area ratio x k_c ratio: the continuous-phase film controls",
  kd: "area ratio x k_d ratio: the drop-side film controls",
  series: "area ratio x K ratio with both films in series (share w)",
};

const num = (v: Cell | undefined): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const ratio = (a: number | null, b: number | null) => (a !== null && b !== null && b !== 0 ? a / b : null);
const setting = (p: Project, id: string, key: string | RegExp): number | string | null => {
  const s = p.cases.find((c) => c.id === id)?.info?.settings ?? {};
  const k = typeof key === "string" ? key : Object.keys(s).find((x) => key.test(x));
  const v = k ? s[k] : null;
  return typeof v === "number" || typeof v === "string" ? v : null;
};
const numSetting = (p: Project, id: string, key: string | RegExp) => {
  const v = setting(p, id, key);
  return typeof v === "number" && Number.isFinite(v) ? v : null;
};
const fx = (v: number | null, d = 3) => (v === null ? "" : `${fmt(v, d)}x`);

// impeller with the highest tip speed of a case: its speed [rpm] and diameter [m] (input.xml)
function strongestImpeller(p: Project, id: string): { rpm: number; d: number } | null {
  const s = p.cases.find((c) => c.id === id)?.info?.settings ?? {};
  let best: { rpm: number; d: number } | null = null;
  for (const [k, v] of Object.entries(s)) {
    const name = k.match(/^Impeller speed \((.+)\) \[rpm\]$/)?.[1];
    const d = name ? s[`Impeller diameter (${name}) [m]`] : null;
    if (typeof v !== "number" || typeof d !== "number" || !(Math.abs(v) > 0) || !(d > 0)) continue;
    if (!best || Math.abs(v) * d > best.rpm * best.d) best = { rpm: Math.abs(v), d };
  }
  return best;
}

// Speed factor N/N_x at which the reference drop size of a case equals `target`:
// d32_ref ~ We^-0.6 (1 + 0.92 Vi^0.84)^0.6 with We ~ N^2 and Vi ~ N (HIM eqs. 12-30 and 12-28).
// `visc` = the viscous factor at the present speed (null or 1: inviscid drops, d32 ~ N^-1.2).
function speedFactorForD32(d0: number, visc: number | null, target: number): number | null {
  if (!(d0 > 0) || !(target > 0)) return null;
  const vi = visc !== null && visc > 1 ? ((visc ** (1 / 0.6) - 1) / 0.92) ** (1 / 0.84) : 0;
  const d = (s: number) => d0 * s ** -1.2 * ((1 + 0.92 * (vi * s) ** 0.84) / (1 + 0.92 * vi ** 0.84)) ** 0.6;
  let lo = 1e-3, hi = 1e3;  // d(s) falls monotonically
  if (d(lo) < target || d(hi) > target) return null;
  for (let i = 0; i < 60; i++) {
    const mid = Math.sqrt(lo * hi);
    if (d(mid) > target) lo = mid; else hi = mid;
  }
  return Math.sqrt(lo * hi);
}

// newest run per case of one task wins
function mergeNewest(runs: Run[], loaded: Record<string, RunResults>) {
  const rows = new Map<string, Record<string, Cell>>(), origin = new Map<string, string>();
  for (const r of runs) {
    const res = loaded[runStamp(r)];
    if (!res) continue;
    for (const [cid, row] of res.rows) if (!rows.has(cid)) { rows.set(cid, row); origin.set(cid, r.label ?? r.name); }
  }
  return { rows, origin };
}

export default function DispersionScaling({ project, style, active, refCase }: {
  project: Project; style: PlotStyle; active: boolean; refCase: string;
}) {
  const store = `mstar_post.dispk.${project.id}`;
  const saved = useMemo(() => { try { return JSON.parse(localStorage.getItem(store) ?? "{}"); } catch { return {}; } }, [store]);
  const [runs, setRuns] = useState<Run[] | null>(null);
  const [loaded, setLoaded] = useState<Record<string, RunResults>>({});
  const [error, setError] = useState<string | null>(null);
  const [wInput, setWInput] = useState<string>(saved.w ?? "");
  const [minusA0, setMinusA0] = useState<boolean>(!!saved.minusA0);
  const [view, setView] = useState<"hold" | "rate">(saved.view ?? "hold");
  const [shownKeys, setShownKeys] = useState<string[]>(() => {
    if (!Array.isArray(saved.shown)) return DEFAULT_SHOWN;
    const known: string[] = Array.isArray(saved.known) ? saved.known : KNOWN_V1;
    return VARIANTS.map((v) => v.key).filter((k) => (known.includes(k) ? saved.shown.includes(k) : DEFAULT_SHOWN.includes(k)));
  });
  const shown = VARIANTS.filter((v) => shownKeys.includes(v.key));
  const shownKey = shown.map((v) => v.key).join("|");
  useEffect(() => localStorage.setItem(store, JSON.stringify({ w: wInput, minusA0, view, shown: shownKeys, known: VARIANTS.map((v) => v.key) })),
    [store, wInput, minusA0, view, shownKeys]);

  useEffect(() => {
    if (!active && runs) return;
    api.runs(project.id).then(setRuns).catch((e) => { if (!runs) setError(e.message); });
  }, [project.id, active]); // eslint-disable-line react-hooks/exhaustive-deps
  const done = (task: string) => newestFirst((runs ?? []).filter((r) => r.task === task && (r.status === "done" || r.status === "unknown")));
  const dispRuns = done("dispersion"), baseRuns = done("stats_summary");
  const stamps = [...dispRuns, ...baseRuns].map(runStamp).join("|");
  useEffect(() => {
    let live = true;
    [...dispRuns, ...baseRuns].filter((r) => !loaded[runStamp(r)]).forEach((r) =>
      loadRunResults(project, r).then((res) => live && setLoaded((m) => ({ ...m, [runStamp(r)]: res })))
        .catch((e) => live && setError(e.message)));
    return () => { live = false; };
  }, [stamps]); // eslint-disable-line react-hooks/exhaustive-deps
  const pending = [...dispRuns, ...baseRuns].filter((r) => !loaded[runStamp(r)]).length;

  const sel = selectedCaseIds(project);
  const inputs = useMemo(() => {
    const disp = mergeNewest(dispRuns, loaded), base = mergeNewest(baseRuns, loaded);
    const out = new Map<string, Inputs>();
    // every case with dispersion results (the tables list the selected ones; the S against Fr_d check uses all)
    for (const c of project.cases) {
      const d = disp.rows.get(c.id);
      if (!d) continue;
      const b = base.rows.get(c.id) ?? {};
      const sCol = Object.keys(d).find((k) => S_COL.test(k));
      const aRef = num(d[COL.aRef]), dRef = num(d[COL.dRef]), cells = num(d[COL.cells]);
      const cont = String(setting(project, c.id, "Continuous phase (largest initial volume)") ?? "").match(/Fluid (\d+)/)?.[1];
      const dFluid = cont === "1" ? "2" : "1";
      const phi = aRef !== null && dRef !== null ? aRef * dRef / 6 : null;  // the phi the script used: a_ref = 6 phi/d32_ref
      // P/M; the base means table has only P/V: divided by the liquid density phi rho_d + (1 - phi) rho_c
      const rhoC = cont ? numSetting(project, c.id, `Fluid ${cont} density [kg/m^3]`) : null;
      const rhoD = cont ? numSetting(project, c.id, `Fluid ${dFluid} density [kg/m^3]`) : null;
      const pv = num(b[COL.pv]);
      const epsPV = pv !== null && rhoC && rhoD && phi !== null ? pv / (phi * rhoD + (1 - phi) * rhoC) : null;
      // densimetric Froude number of the strongest impeller over the liquid height
      const imp = strongestImpeller(project, c.id);
      const H = numSetting(project, c.id, "Liquid height H = V/(pi T^2/4) [m]");
      const frd = imp && rhoC && rhoD && rhoC !== rhoD && H ? rhoC * (imp.rpm / 60 * imp.d) ** 2 / (Math.abs(rhoD - rhoC) * G * H) : null;
      // viscous factor of the impeller that sets d32_ref (the smallest per-impeller estimate)
      const govern = Object.keys(d).map((k) => k.match(D32_IMP)).filter((m): m is RegExpMatchArray => !!m && num(d[m[0]]) !== null)
        .sort((x, y) => num(d[x[0]])! - num(d[y[0]])!)[0];
      out.set(c.id, {
        rpm: imp?.rpm ?? null, frd, visc: govern ? num(d[viscCol(govern[1])]) : null,
        S: sCol ? num(d[sCol]) : null,
        phi, aRef, dRef, aSS: num(d[COL.aSS]), a0: num(d[COL.a0]),
        dx: dRef !== null && cells ? dRef / cells : numSetting(project, c.id, "dx [m]"),
        eps: num(d[COL.epsDisp]) ?? num(b[COL.eps]) ?? epsPV, epsScaled: null,
        nu: cont ? numSetting(project, c.id, `Fluid ${cont} kinematic viscosity [m^2/s]`) : null,
        share: num(d[COL.share]), run: disp.origin.get(c.id) ?? null,
      });
    }
    // no torque (no power) for a case: eps from a case with the same impeller and volume as N^3
    const imp = (id: string) => numSetting(project, id, /^Impeller diameter \(/);
    const vol = (id: string) => numSetting(project, id, "Volume [L]");
    const rpm = (id: string) => numSetting(project, id, "Agitator speed [rpm]");
    const near = (a: number | null, b: number | null, tol: number) => a !== null && b !== null && Math.abs(a - b) <= tol * Math.abs(b);
    for (const [id, v] of out) {
      if (v.eps !== null || !sel.has(id)) continue;
      const donor = [...out].find(([o, w]) => o !== id && sel.has(o) && w.eps !== null && !w.epsScaled && near(imp(id), imp(o), 0.01)
        && near(vol(id), vol(o), 0.05) && rpm(id) && rpm(o));
      if (donor) {
        v.eps = donor[1].eps! * (Math.abs(rpm(id)!) / Math.abs(rpm(donor[0])!)) ** 3;
        v.epsScaled = caseName(project, donor[0]);
      }
    }
    return out;
  }, [loaded, stamps, project, [...sel].join("|")]); // eslint-disable-line react-hooks/exhaustive-deps

  const cases = [...inputs.keys()].filter((c) => sel.has(c));
  const ref = cases.includes(refCase) ? refCase : cases[0] ?? null;
  const R = ref ? inputs.get(ref)! : null;
  const wDefault = R?.share ?? 0.5;
  const wParsed = parseFloat(wInput);
  const w = Number.isFinite(wParsed) && wParsed >= 0 && wParsed <= 1 ? wParsed : wDefault;

  const calc = useMemo(() => {
    const per = new Map<string, Record<string, number | null>>();
    const estA = (v: Inputs) => {
      if (v.S === null || v.phi === null || v.aRef === null || v.phi <= 0 || v.phi >= 1) return { x: null, fd: null, aEff: null };
      const r = Math.min(v.S, 1) ** 2 * v.phi / (1 - v.phi);
      const x = r / (1 + r);
      const fd = Math.min(Math.max(1 - x / v.phi, 0), 1);
      return { x, fd, aEff: fd * v.aRef };
    };
    const ext = (v: Inputs) => (v.aSS !== null && v.dx !== null ? (minusA0 && v.a0 !== null ? v.aSS - v.a0 : v.aSS) * v.dx : null);
    const kcScale = (v: Inputs, useNu: boolean) => (v.eps !== null ? (v.eps * (useNu ? v.nu! : 1)) ** 0.25 : null);
    if (!R) return per;
    const aR = estA(R), eR = ext(R);
    for (const [id, v] of inputs) {
      const a = estA(v), e = ext(v);
      const useNu = v.nu !== null && R.nu !== null;
      const areaA = ratio(a.aEff, aR.aEff), extent = ratio(e, eR), fine = ratio(v.aRef, R.aRef);
      const areaB = extent !== null && fine !== null ? extent * fine : null;
      const kc = ratio(kcScale(v, useNu), kcScale(R, useNu)), kd = ratio(R.dRef, v.dRef);
      const ks = kc !== null && kd !== null ? 1 / (w / kc + (1 - w) / kd) : null;
      // the resolved area as it is; share = how much of the correlation area the lattice resolves
      const areaC = ratio(v.aSS, R.aSS);
      const row: Record<string, number | null> = { x: a.x, fd: a.fd, aEff: a.aEff, areaA, ext: e, extent, fine, areaB,
        areaC, resolved: ratio(v.aSS, v.aRef), dxRatio: ratio(v.dx, R.dx), cells: ratio(v.dRef, v.dx),
        pv: ratio(v.eps, R.eps), kc, kd, ks };
      for (const vr of VARIANTS) {
        const area = vr.est === "A" ? areaA : vr.est === "B" ? areaB : areaC;
        const k = vr.k === "area" ? 1 : vr.k === "kc" ? kc : vr.k === "kd" ? kd : ks;
        row[vr.key] = area !== null && k !== null && area > 0 && k > 0 ? area * k : null;  // rate factor (K a)_x/(K a)_ref
      }
      // agitator speed at which this case matches the reference: extent (Fr_d), drop size (d32_ref), dissipation (P/M)
      const sF = ratio(R.frd, v.frd), sE = ratio(R.eps, v.eps);
      const sD = v.dRef !== null && R.dRef !== null ? speedFactorForD32(v.dRef, v.visc, R.dRef) : null;
      const at = (s: number | null) => (v.rpm !== null && s !== null && s > 0 ? v.rpm * s : null);
      row.nFr = at(sF !== null && sF > 0 ? Math.sqrt(sF) : null);
      row.nD32 = at(sD);
      row.nEps = at(sE !== null && sE > 0 ? Math.cbrt(sE) : null);
      row.nAll = row.nFr !== null && row.nD32 !== null && row.nEps !== null ? Math.max(row.nFr, row.nD32, row.nEps) : null;
      per.set(id, row);
    }
    return per;
  }, [inputs, R, w, minusA0]);

  const factor = (r: number | null) => (r === null ? null : view === "hold" ? 1 / r : r);
  const names = cases.map((c) => caseName(project, c));
  const colors = cases.map((c) => caseColor(style, c));

  const fig = useMemo(() => {
    const others = cases.filter((c) => c !== ref);
    const data: Plotly.Data[] = others.map((c) => ({
      type: "bar", name: caseName(project, c), x: shown.map((v) => v.label),
      y: shown.map((v) => factor(calc.get(c)?.[v.key] ?? null)),
      marker: { color: colors[cases.indexOf(c)] },
      text: shown.map((v) => fx(factor(calc.get(c)?.[v.key] ?? null), 2)), textposition: "outside",
    } as Plotly.Data));
    const layout: Partial<Plotly.Layout> = {
      barmode: "group", yaxis: { type: "log", title: { text: view === "hold" ? "hold-time factor t_x / t_ref" : "rate factor (K a)_x / (K a)_ref" } },
      shapes: [{ type: "line", xref: "paper", x0: 0, x1: 1, y0: 1, y1: 1, line: { dash: "dot", width: 1 } }],
      margin: { t: 30, b: 80 },
    };
    return { data, layout };
  }, [calc, view, cases.join("|"), ref, style, shownKey]); // eslint-disable-line react-hooks/exhaustive-deps

  // check of the Fr_d criterion on the project's own results: S of every case against ln Fr_d
  const trend = useMemo(() => {
    const pts = [...inputs].filter(([, v]) => v.S !== null && v.frd !== null && v.frd > 0).map(([id, v]) => ({ id, x: v.frd!, y: v.S! }));
    const n = pts.length;
    if (n < 3) return { pts, fit: null };
    const lx = pts.map((p) => Math.log(p.x)), mx = lx.reduce((a, b) => a + b, 0) / n, my = pts.reduce((a, p) => a + p.y, 0) / n;
    const sxx = lx.reduce((a, x) => a + (x - mx) ** 2, 0), sxy = lx.reduce((a, x, i) => a + (x - mx) * (pts[i].y - my), 0);
    const syy = pts.reduce((a, p) => a + (p.y - my) ** 2, 0);
    if (!(sxx > 0) || !(syy > 0)) return { pts, fit: null };
    const b = sxy / sxx, a = my - b * mx;
    const rms = Math.sqrt(pts.reduce((acc, p, i) => acc + (p.y - a - b * lx[i]) ** 2, 0) / n);
    return { pts, fit: { a, b, r2: sxy ** 2 / (sxx * syy), rms } };
  }, [inputs]);
  const trendFig = useMemo(() => {
    const { pts, fit } = trend;
    const xs = pts.map((p) => p.x), lo = Math.min(...xs), hi = Math.max(...xs);
    const shownSet = new Set(cases);
    // shown cases filled in their colour, the reference with a ring, the other cases of the project as open circles
    const data: Plotly.Data[] = [{
      type: "scatter", mode: "markers", x: xs, y: pts.map((p) => p.y), text: pts.map((p) => caseName(project, p.id)),
      hovertemplate: "%{text}<br>Fr_d = %{x:.3g}<br>S = %{y:.3f}<extra></extra>", showlegend: false,
      marker: { size: pts.map((p) => style.markerSize * (shownSet.has(p.id) ? 1.3 : 0.9)),
        symbol: pts.map((p) => (shownSet.has(p.id) ? "circle" : "circle-open")),
        color: pts.map((p) => (shownSet.has(p.id) ? caseColor(style, p.id) : NEUTRAL)),
        line: { width: pts.map((p) => (p.id === ref ? 3 : shownSet.has(p.id) ? 0 : 1.5)), color: pts.map((p) => (p.id === ref ? style.ink : NEUTRAL)) } },
    } as Plotly.Data];
    if (fit && hi > lo) data.push({ type: "scatter", mode: "lines", x: [lo, hi], y: [lo, hi].map((x) => fit.a + fit.b * Math.log(x)),
      line: { dash: "dot", width: 1.5, color: NEUTRAL }, hoverinfo: "skip", showlegend: false } as Plotly.Data);
    // 1-2-5 ticks: Plotly's own log ticks print single digits between the decades
    const ticks: number[] = [];
    if (pts.length) for (let k = Math.floor(Math.log10(lo)) - 1; k <= Math.ceil(Math.log10(hi)); k++)
      for (const m of [1, 2, 5]) { const t = m * 10 ** k; if (t >= lo / 1.5 && t <= hi * 1.5) ticks.push(t); }
    const layout: Partial<Plotly.Layout> = {
      xaxis: { type: "log", title: { text: "densimetric Froude number Fr_d [Pa/Pa]" }, tickmode: "array", tickvals: ticks, ticktext: ticks.map((t) => fmt(t, 3)) },
      yaxis: { title: { text: "segregation index S [m^3/m^3]" }, rangemode: "tozero" }, margin: { t: 20 },
    };
    return { data, layout };
  }, [trend, ref, style, project, cases.join("|")]); // eslint-disable-line react-hooks/exhaustive-deps

  // tables: one row per quantity, one column per case (as on the report slides)
  type TRow = { label: string; title?: string; vals: (string)[]; head?: boolean };
  const vals = (f: (id: string) => string) => cases.map(f);
  const g = (id: string, k: string) => calc.get(id)?.[k] ?? null;
  const inp = (id: string) => inputs.get(id)!;
  const inputRows: TRow[] = [
    { label: "Segregation index S [m^3/m^3]", vals: vals((c) => fmt(inp(c).S, 3)) },
    { label: "Dispersed fraction phi [m^3/m^3]", title: "phi = a_ref d32_ref / 6 (the value the script used)", vals: vals((c) => fmt(inp(c).phi, 3)) },
    { label: "d32 reference [m]", vals: vals((c) => fmt(inp(c).dRef, 3)) },
    { label: "a_ref = 6 phi/d32_ref [1/m]", vals: vals((c) => fmt(inp(c).aRef, 4)) },
    { label: "CFD plateau a_ss [1/m]", vals: vals((c) => fmt(inp(c).aSS, 4)) },
    { label: "Lattice spacing dx [m]", vals: vals((c) => fmt(inp(c).dx, 3)) },
    { label: "Power-based dissipation P/M [W/kg]", title: "P/M from the dispersion run, else the newest Stats summary run (P/V divided by the liquid density); * = scaled as N^3 from another case",
      vals: vals((c) => `${fmt(inp(c).eps, 3)}${inp(c).epsScaled ? " *" : ""}`) },
    { label: "Dispersion run", vals: vals((c) => inp(c).run ?? "") },
  ];
  const aRows: TRow[] = [
    { label: "Free-layer share x [m^3/m^3]", vals: vals((c) => fmt(g(c, "x"), 3)) },
    { label: "Dispersed share f_d [m^3/m^3]", vals: vals((c) => fmt(g(c, "fd"), 2)) },
    { label: "a_eff = f_d a_ref [1/m]", vals: vals((c) => fmt(g(c, "aEff"), 3)) },
    { label: "Area vs ref", head: true, vals: vals((c) => fmt(g(c, "areaA"), 2)) },
  ];
  const bRows: TRow[] = [
    { label: minusA0 ? "(a_ss - a0) dx [m/m]" : "a_ss dx [m/m]", vals: vals((c) => fmt(g(c, "ext"), 3)) },
    { label: "Extent vs ref", vals: vals((c) => fmt(g(c, "extent"), 2)) },
    { label: "Fineness F vs ref (a_ref ratio)", vals: vals((c) => fmt(g(c, "fine"), 3)) },
    { label: "Area vs ref", head: true, vals: vals((c) => fmt(g(c, "areaB"), 2)) },
  ];
  const cRows: TRow[] = [
    { label: "CFD plateau a_ss [1/m]", vals: vals((c) => fmt(inp(c).aSS, 4)) },
    { label: "Share of the correlation area resolved, a_ss / a_ref [(1/m)/(1/m)]", title: "how much of the area of a full dispersion at the correlation drop size the lattice resolves",
      vals: vals((c) => fmt(g(c, "resolved"), 3)) },
    { label: "Cells per drop, d32_ref / dx [m/m]", title: "10 or more: drops resolved; below 1: drops are below the grid", vals: vals((c) => fmt(g(c, "cells"), 3)) },
    { label: "Lattice spacing vs ref, dx_x / dx_ref [m/m]", vals: vals((c) => fmt(g(c, "dxRatio"), 3)) },
    { label: "Area vs ref", head: true, vals: vals((c) => fmt(g(c, "areaC"), 3)) },
  ];
  // the resolved area follows the lattice spacing while the drops are below the grid
  const dxs = cases.map((c) => inp(c).dx).filter((d): d is number => d !== null && d > 0);
  const dxSpread = dxs.length > 1 ? Math.max(...dxs) / Math.min(...dxs) : 1;
  const subGrid = cases.some((c) => { const n = g(c, "cells"); return n !== null && n < 10; });
  const kRows: TRow[] = [
    { label: "eps ratio (P/M; = P/V ratio at equal density)", vals: vals((c) => fmt(g(c, "pv"), 3)) },
    { label: "k_c ratio = ((eps nu_c) ratio)^(1/4)", title: "Lamont-Scott eddy-cell model; nu_c from input.xml when known for both cases", vals: vals((c) => fmt(g(c, "kc"), 3)) },
    { label: "k_d ratio = d32_ref,ref / d32_ref,x", title: "constant drop Sherwood number (Newman / Kronig-Brink)", vals: vals((c) => fmt(g(c, "kd"), 3)) },
    { label: `K ratio, films in series (w = ${fmt(w, 2)})`, head: true, vals: vals((c) => fmt(g(c, "ks"), 3)) },
  ];
  const fRows: TRow[] = [
    ...shown.map((v) => ({ label: v.label, title: VARIANT_HELP[v.k], head: v.k === "series", vals: vals((c) => fx(factor(g(c, v.key)), 2)) })),
    ...(shown.filter((v) => v.est !== "CFD").length > 1 ? [{ label: "Range (shown A and B options)", title: "the estimates only: the resolved CFD area is not an estimate of the real area",
      head: true, vals: vals((c) => {
        const fs = shown.filter((v) => v.est !== "CFD").map((v) => factor(g(c, v.key))).filter((f): f is number => f !== null);
        return fs.length ? `${fmt(Math.min(...fs), 2)} - ${fmt(Math.max(...fs), 2)}x` : "";
      }) }] : []),
  ];
  const rpmOf = (c: string, k: string) => {
    const n = g(c, k), now = inp(c).rpm;
    return n === null ? "" : c === ref || now === null ? fmt(n, 3) : `${fmt(n, 3)} (${fmt(n / now, 3)}x)`;
  };
  const nRows: TRow[] = [
    { label: "Present speed [rpm]", title: "impeller with the highest tip speed (input.xml)", vals: vals((c) => fmt(inp(c).rpm, 4)) },
    { label: "Fr_d = rho_c N^2 D^2 / (|drho| g H) [Pa/Pa]", title: "densimetric Froude number: dynamic pressure of the impeller against the buoyancy head over the liquid height H = V/(pi T^2/4)",
      vals: vals((c) => fmt(inp(c).frd, 3)) },
    { label: "Same extent of dispersion: equal Fr_d [rpm]", title: "N = N_x (Fr_d,ref / Fr_d,x)^(1/2): the segregation index S is expected to match", vals: vals((c) => rpmOf(c, "nFr")) },
    { label: "Same drop size: equal d32 reference [rpm]", title: "d32_ref ~ N^-1.2 (1 + 0.92 Vi^0.84)^0.6 solved for the reference value: same a_ref and k_d", vals: vals((c) => rpmOf(c, "nD32")) },
    { label: "Same mean dissipation: equal P/M [rpm]", title: "N = N_x (eps_ref / eps_x)^(1/3) at a constant power number: same k_c", vals: vals((c) => rpmOf(c, "nEps")) },
    { label: "All three met [rpm]", head: true, title: "the highest of the three speeds", vals: vals((c) => rpmOf(c, "nAll")) },
  ];
  const table = (rows: TRow[]) => (
    <div className="scroll-x"><table className="grid">
      <thead><tr><th></th>{cases.map((c, i) => <th key={c} title={c} className={c === ref ? "refrow" : ""}>{names[i]}{c === ref ? " (ref)" : ""}</th>)}</tr></thead>
      <tbody>{rows.map((r) => <tr key={r.label}><td title={r.title} className={r.head ? "strong" : ""}>{r.head ? <b>{r.label}</b> : r.label}</td>
        {r.vals.map((v, i) => <td key={cases[i]} className="num">{r.head ? <b>{v}</b> : v}</td>)}</tr>)}</tbody>
    </table></div>);

  const allRows = [...inputRows, ...aRows.map((r) => ({ ...r, label: `A: ${r.label}` })), ...bRows.map((r) => ({ ...r, label: `B: ${r.label}` })),
    ...cRows.map((r) => ({ ...r, label: `CFD: ${r.label}` })),
    ...kRows, ...fRows.map((r) => ({ ...r, label: `${view === "hold" ? "hold-time factor" : "rate factor"} ${r.label}` })),
    ...nRows.map((r) => ({ ...r, label: `speed to match the reference: ${r.label}` }))];
  const csv = () => toCsv(["quantity", ...cases], allRows.map((r) => [r.label, ...r.vals]));
  const missingA = cases.filter((c) => g(c, "areaA") === null), missingB = cases.filter((c) => g(c, "areaB") === null);
  const missingK = cases.filter((c) => g(c, "kc") === null);
  const missingC = cases.filter((c) => g(c, "areaC") === null);
  const missingN = cases.filter((c) => g(c, "nAll") === null);
  const noRun = project.cases.filter((c) => sel.has(c.id) && !inputs.has(c.id));

  if (error) return <div className="error">{error}</div>;
  if (!runs || (pending > 0 && !cases.length)) return <div className="muted">Loading dispersion results...</div>;
  if (!cases.length) return <div className="card muted">No finished Liquid-liquid dispersion run for the selected cases. Run the add-on (with phase uniformity) from the Run tab.</div>;
  return (
    <div className="overview">
      <div className="card">
        <div className="row">
          <h3 className="grow">Interfacial area and mass-transfer scaling vs <b>{ref ? caseName(project, ref) : "?"}</b></h3>
          <label className="small" title="continuous-film share of the total resistance 1/K = 1/k_c + 1/(m k_d) in the reference case: 1 = k_c controls, 0 = k_d controls">
            continuous-film share w{" "}
            <input style={{ width: 60 }} placeholder={fmt(wDefault, 2)} value={wInput} onChange={(e) => setWInput(e.target.value)} />
          </label>
          <label className="small" title="Estimate B with the initial flat interface subtracted"><input type="checkbox" checked={minusA0} onChange={(e) => setMinusA0(e.target.checked)} /> B: subtract a0</label>
          <select value={view} onChange={(e) => setView(e.target.value as "hold" | "rate")}>
            <option value="hold">hold-time factor t_x / t_ref</option>
            <option value="rate">rate factor (K a)_x / (K a)_ref</option>
          </select>
          <button onClick={() => download(`${project.id}_dispersion_scaling.csv`, csv())}>Export CSV</button>
          <button onClick={() => copyText([["quantity", ...cases.map((c) => caseName(project, c))], ...allRows.map((r) => [r.label, ...r.vals])]
            .map((r) => r.join("\t")).join("\n"))}>Copy table</button>
        </div>
        <div className="small muted">
          Each case from its newest finished dispersion run; all ratios are against the reference case named above. w = {fmt(w, 2)}
          {wInput ? "" : R?.share !== null && R?.share !== undefined ? " (from the reference case's mass-transfer rows)" : " (default; run the dispersion task with diffusivities and m for the computed share)"}.
          {pending > 0 && ` Loading ${pending} run(s)...`}
          {noRun.length > 0 && ` No dispersion results yet: ${noRun.map((c) => caseName(project, c.id)).join(", ")}.`}
        </div>
      </div>

      <div className="card"><h3>Inputs per case</h3>{table(inputRows)}
        {cases.some((c) => inp(c).epsScaled) && <div className="small muted">* no impeller torque for this case: P/M scaled as N^3 from {[...new Set(cases.map((c) => inp(c).epsScaled).filter(Boolean))].join(", ")} (same impeller and volume).</div>}
      </div>

      <div className="card"><h3>Estimate A: dispersed fraction from S</h3>
        <div className="small muted">Free layer of the dispersed phase (share x) plus a uniform dispersion: r = S^2 phi/(1 - phi), x = r/(1 + r), f_d = 1 - x/phi, a_eff = f_d a_ref.
          A graded dispersion reads as partly layered (f_d low for well-mixed cases, largely cancels in ratios); very sensitive near S = 0.7.</div>
        {table(aRows)}{missingA.length > 0 && <div className="small muted">No S or a_ref for {missingA.map((c) => caseName(project, c)).join(", ")} (run the dispersion add-on with phase uniformity).</div>}
      </div>

      <div className="card"><h3>Estimate B: extent from the grid-normalised area</h3>
        <div className="small muted">Unresolved structures are about c = 6-7 cells across in every case, so a_ss dx ~ 6 phi_b/c measures how much liquid is torn apart.
          Area ratio = extent ratio (CFD) x fineness ratio (correlation). Ratios only; CFD over-separates, so weakly stirred cases are biased low.</div>
        {table(bRows)}{missingB.length > 0 && <div className="small muted">No a_ss or dx for {missingB.map((c) => caseName(project, c)).join(", ")}.</div>}
      </div>

      <div className="card"><h3>Resolved interfacial area (CFD, no estimate)</h3>
        <div className="small muted">The interfacial area the lattice resolves (plateau of Interface.txt), with neither Estimate A nor B: area ratio = a_ss,x / a_ss,ref.
          While the drops are below the grid, a_ss ~ 6 phi_b/(c dx) grows as the lattice gets finer: between two cases it is the extent ratio of Estimate B times dx_ref / dx_x.
          It compares cases fairly only at about the same lattice spacing, or once the drops are resolved (10 or more cells per drop).</div>
        {table(cRows)}
        {subGrid && dxSpread > DX_SPREAD && <div className="error small">The lattice spacing of the shown cases differs by a factor {fmt(dxSpread, 3)} and the drops are below the grid:
          these area ratios, and the CFD rows of the factor table, mostly reflect the lattice spacing, not the dispersion. Use Estimates A and B to compare such cases.</div>}
        {missingC.length > 0 && <div className="small muted">No a_ss for {missingC.map((c) => caseName(project, c)).join(", ")}.</div>}
      </div>

      <div className="card"><h3>Transfer-coefficient ratios K_x / K_ref</h3>
        <div className="small muted">k_c ~ (eps nu_c)^(1/4) Sc^-1/2 (Lamont-Scott; same solute: Sc cancels), k_d ~ 1/d32 (constant drop Sherwood number),
          in series 1/K = 1/k_c + 1/(m k_d): K_x/K_ref = 1/(w/k_c ratio + (1 - w)/k_d ratio).</div>
        {table(kRows)}{missingK.length > 0 && <div className="small muted">No power for {missingK.map((c) => caseName(project, c)).join(", ")}: run the Stats summary (impeller torque needed).</div>}
      </div>

      <div className="card"><h3>{view === "hold" ? "Hold-time factor t_x / t_ref = (area ratio x K ratio)^-1" : "Rate factor (K a)_x / (K a)_ref = area ratio x K ratio"}</h3>
        <div className="row small">
          <span className="muted">Show</span>
          {VARIANTS.map((v) => (
            <label key={v.key} title={`${BASIS_HELP[v.est]}, ${VARIANT_HELP[v.k]}`}>
              <input type="checkbox" checked={shownKeys.includes(v.key)}
                     onChange={(e) => setShownKeys(VARIANTS.map((x) => x.key).filter((k) => (k === v.key ? e.target.checked : shownKeys.includes(k))))} />{v.label}</label>))}
          <button className="small" disabled={shown.length === VARIANTS.length} onClick={() => setShownKeys(VARIANTS.map((v) => v.key))}>All</button>
          <button className="small" disabled={shown.length === DEFAULT_SHOWN.length && shown.every((v) => DEFAULT_SHOWN.includes(v.key))} title="A, B and CFD: area only and series K"
                  onClick={() => setShownKeys(DEFAULT_SHOWN)}>Default</button>
        </div>
        {shown.length > 0 ? table(fRows) : <div className="muted">Tick at least one option above.</div>}
        {subGrid && dxSpread > DX_SPREAD && shown.some((v) => v.est === "CFD") && <div className="error small">The CFD rows mostly reflect the lattice spacing of the cases
          (it differs by a factor {fmt(dxSpread, 3)} here, with the drops below the grid), not their dispersion: see the resolved-area card above.</div>}
        <div className="small muted">A / B = the area ratio of Estimate A or B; CFD = the resolved area as it is, with no estimate (see its card: only comparable at about the same
          lattice spacing). Area only applies when the reaction at the interface is fast; series K has both films in series (share w above), with the same K ratios for all three. The with k_c and with k_d options each assume that one film controls and bracket the series value. The table, the chart and the exports hold the ticked options.</div>
        {shown.length > 0 && <Plot data={fig.data} layout={fig.layout} height={Math.round(420 * style.heightScale)} exportName={`dispersion_${view}_factors`} style={style} />}
      </div>

      <div className="card"><h3>Agitator speed for the same dispersion as the reference</h3>
        <div className="small muted">Speed at which each case reaches the reference case on three counts, the geometry and liquids unchanged:
          the extent of dispersion (equal densimetric Froude number Fr_d, so about the same segregation index S and dispersed share f_d),
          the drop size (equal d32 reference, HIM eqs. 12-30 and 12-28: same a_ref and k_d) and the mean dissipation (equal P/M at a constant power number: same k_c).
          At the highest of the three, the hold-time factors of Estimates A and B are 1 or below. Estimates for planning a run: confirm with a simulation at that speed.</div>
        {table(nRows)}
        {missingN.length > 0 && <div className="small muted">Incomplete for {missingN.map((c) => caseName(project, c)).join(", ")}: needs the impeller speed and diameter, both densities,
          the liquid height (Cases tab settings), d32 reference and P/M.</div>}
        <details>
          <summary className="small">Check of the Fr_d criterion: S against Fr_d for the {trend.pts.length} case{trend.pts.length === 1 ? "" : "s"} of this project with both values</summary>
          <div className="small muted">Equal Fr_d is an app convention, not a handbook correlation: it holds as far as the points below fall on one line.
            {trend.fit ? <> Least squares over all cases: S = {fmt(trend.fit.a, 3)} {trend.fit.b < 0 ? "-" : "+"} {fmt(Math.abs(trend.fit.b), 3)} ln Fr_d,
              R^2 = {fmt(trend.fit.r2, 2)}, scatter (rms) {fmt(trend.fit.rms, 2)} in S{trend.fit.b < 0 ? <>, which is a factor {fmt(Math.exp(trend.fit.rms / Math.abs(trend.fit.b) / 2), 3)} in speed</> : ""}.</>
              : " At least three cases with a segregation index are needed for a trend line."}
            {" "}Cases with other liquids or another fill level may not share the line. Filled: the cases shown above (ring: the reference); open circles: the other cases of the project; hover for the names.</div>
          {trend.pts.length > 0 && <Plot data={trendFig.data} layout={trendFig.layout} height={Math.round(380 * style.heightScale)} exportName="dispersion_S_vs_Frd" style={style} />}
        </details>
      </div>

      <div className="card"><h3>Impact on the reaction rate</h3>
        <ul className="small">
          <li><b>Kinetic regime</b> (slow reaction, Hatta number Ha &lt; 0.3, both phases near equilibrium): the rate does not depend on a or K, factor about 1.</li>
          <li><b>Transfer-limited</b> (slow reaction in the bulk of one phase, transfer slower than reaction): rate ~ K a, use the <i>with k_c</i> rows when the
            reaction is in the continuous phase (external film controls), <i>with k_d</i> when it is inside the drops (internal resistance controls), <i>series K</i> otherwise
            (tick the k_c / k_d rows under Show in the factor table).</li>
          <li><b>Fast reaction in the film</b> (Ha &gt; 3): rate ~ a C* (D k_r)^(1/2), independent of the film coefficients: use the <i>area only</i> rows.</li>
          <li>Ha = (D k_r)^(1/2) / k with k the film coefficient of the reacting phase. Between regimes the factor lies between 1 and the transfer-limited value. Details: Theory &gt; case-to-case scaling.</li>
        </ul>
      </div>
    </div>
  );
}
