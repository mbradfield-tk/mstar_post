import { useEffect, useState } from "react";
import { api, caseName, type CsvTable, type Project, type Run } from "./api";
import { newestFirst, runStamp } from "./results";

const fmt = (v: unknown, digits = 4) => (typeof v === "number" && Number.isFinite(v) ? Number(v.toPrecision(digits)).toString() : v === null || v === undefined || v === "" ? "—" : String(v));
const FIGURES: [string, string][] = [
  ["compartments.png", "Compartments (section through the axis)"],
  ["Ufield.png", "Velocity magnitude with the compartment boundaries"],
  ["epsilonfield.png", "Energy dissipation with the compartment boundaries"],
  ["histograms.png", "Cells per compartment by velocity and dissipation"],
  ["paretoFront.png", "Pareto front of the optimisation (best candidate in red)"],
];
const DOWNLOADS: [string, string, string][] = [
  ["results/flow_matrices.json", "flow_matrices.json", "volumes, mean dissipation, F_in / F_out and interface areas: the input of the compartmental population balance model"],
  ["results/best_individual.json", "best_individual.json", "the five compartment dimensions chosen, with the geometry they were searched in"],
  ["results/pareto_front_results.json", "pareto_front_results.json", "every candidate of the Pareto front"],
  ["results/mesh_compart/mesh_compart.vti", "mesh_compart.vti", "the voxel grid with the compartment id of every cell (ParaView)"],
];

// The finished PIMC runs to export, newest first (the server takes each case from the first run
// holding it), and the number of cases they cover.
export function pimcExport(runs: Run[]): { names: string[]; cases: number } {
  const done = newestFirst(runs.filter((r) => r.task === "pimc" && (r.status === "done" || r.status === "unknown") && pimcDirs(r).length > 0));
  return { names: done.map((r) => r.name), cases: new Set(done.flatMap((r) => pimcDirs(r))).size };
}

// Download of the JSON files and figures as one zipped folder; a second link adds the PDF figures.
export function PimcZip({ project, runs, label }: { project: Project; runs: string[]; label: string }) {
  if (!runs.length) return null;
  const what = "best_individual.json, flow_matrices.json, pareto_front_results.json, flow_matrices_<case>.json and every figure (PNG), one folder per case";
  return (
    <span className="pimc-zip">
      <a className="button" href={api.pimcZipUrl(project.id, runs)} title={`one zipped folder: ${what}`}>{label}</a>
      <a className="small" href={api.pimcZipUrl(project.id, runs, true)} title="the same with the PDF copies of the figures">with PDF figures</a>
    </span>
  );
}

// The per-case output folders of a PIMC run (one job per case: normally one).
export const pimcDirs = (run: Run) => run.csvs.filter((f) => f.endsWith("/pimc_summary.csv") || f === "pimc_summary.csv")
  .map((f) => f.slice(0, Math.max(0, f.length - "pimc_summary.csv".length)).replace(/\/$/, ""));

function Matrix({ table, unit }: { table: CsvTable; unit: string }) {
  const values = table.rows.flatMap((r) => r.slice(1)).filter((v): v is number => typeof v === "number");
  const max = Math.max(0, ...values);
  return (
    <div className="tablewrap">
      <table className="grid narrow pimc-matrix">
        <thead><tr><th>from \ to</th>{table.columns.slice(1).map((c) => <th key={c}>{c}</th>)}</tr></thead>
        <tbody>{table.rows.map((r) => (
          <tr key={String(r[0])}><th>{r[0]}</th>{r.slice(1).map((v, i) => {
            const share = typeof v === "number" && max > 0 ? v / max : 0;
            return <td key={i} className="num" title={typeof v === "number" ? `${r[0]} to ${table.columns[i + 1]}: ${fmt(v, 6)} ${unit}` : undefined}
                       style={share > 0 ? { background: `color-mix(in srgb, var(--accent) ${Math.round(8 + 52 * share)}%, transparent)` } : undefined}>
              {typeof v === "number" && v !== 0 ? fmt(v, 3) : <span className="muted">0</span>}</td>;
          })}</tr>))}</tbody>
      </table>
    </div>
  );
}

// Results of a PIMC workflow run: the compartments on the tank section, their volumes, mean dissipation and
// exchange flows, the figures of the scripts and the JSON files for the population balance model.
export default function PimcResults({ project, run }: { project: Project; run: Run }) {
  const dirs = pimcDirs(run);
  const [dir, setDir] = useState(dirs[0] ?? "");
  const here = dirs.includes(dir) ? dir : dirs[0] ?? "";
  const [tables, setTables] = useState<{ key: string; comp?: CsvTable; flows?: CsvTable; areas?: CsvTable; summary?: CsvTable; error?: string }>({ key: "" });
  const [zoom, setZoom] = useState<string | null>(null);
  const key = `${runStamp(run)}|${here}`;
  const base = here ? `${run.path}/${here}` : run.path;
  useEffect(() => {
    if (!dirs.length) return;
    let live = true;
    const read = (name: string) => api.csv(project.id, `${base}/${name}`);
    Promise.all([read("compartments.csv"), read("flows.csv"), read("interface_areas.csv"), read("pimc_summary.csv")])
      .then(([comp, flows, areas, summary]) => { if (live) setTables({ key, comp, flows, areas, summary }); })
      .catch((e) => { if (live) setTables({ key, error: (e as Error).message }); });
    return () => { live = false; };
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!dirs.length) {
    return <div className="muted">{run.status === "running" || run.status === "queued"
      ? "The workflow is still running: the Jobs tab shows its progress." : "This run has no compartment results (see the job log)."}</div>;
  }
  const t = tables.key === key ? tables : { key };
  const s = t.summary;
  const val = (col: RegExp) => { const i = s?.columns.findIndex((c) => col.test(c)) ?? -1; return i >= 0 ? s!.rows[0]?.[i] : undefined; };
  const images = FIGURES.filter(([f]) => run.images.includes(`${here ? `${here}/` : ""}results/${f}`));
  const img = (f: string) => api.fileUrl(project.id, `${base}/results/${f}`);
  return (
    <div className="pimc-results">
      {dirs.length > 1 && (
        <label className="row">Case <select value={here} onChange={(e) => setDir(e.target.value)}>
          {dirs.map((d) => <option key={d} value={d}>{caseName(project, d)}</option>)}</select></label>
      )}
      {t.error && <div className="error">{t.error}</div>}
      <div className="card">
        <div className="row">
          <b className="grow">{caseName(project, here) || "Compartments"}</b>
          {s && <span className="small muted">t = {fmt(val(/^Snapshot time/))} s | liquid {fmt(val(/^Liquid volume in the compartments/))} L |
            {" "}mean dissipation {fmt(val(/^Mean dissipation, all/))} W/kg | {fmt(val(/^Solid cells excluded/), 6)} shaft / impeller cells left out</span>}
        </div>
        <div className="pimc-top">
          {images[0] && <img className="pimc-fig main" src={img(images[0][0])} alt={images[0][1]} title="click to enlarge" onClick={() => setZoom(images[0][0])} />}
          <div className="grow">
            {t.comp ? (
              <div className="tablewrap">
                <table className="grid">
                  <thead><tr>{["Compartment", "Volume [L]", "Share [%]", "Mean dissipation [W/kg]", "Outflow [L/s]", "Residence time [s]", "Flow imbalance [%]", "Cells"].map((h) => <th key={h}>{h}</th>)}</tr></thead>
                  <tbody>{t.comp.rows.map((r) => {
                    const c = (name: string) => r[t.comp!.columns.findIndex((x) => x.startsWith(name))];
                    const share = c("volume share"), imb = c("relative flow imbalance");
                    return (
                      <tr key={String(r[0])}>
                        <td><b>{Number(c("cluster id")) + 1}</b> {r[0]}</td>
                        <td className="num">{fmt(c("volume ["))}</td>
                        <td className="num">{typeof share === "number" ? fmt(share * 100, 3) : "—"}</td>
                        <td className="num">{fmt(c("mean dissipation"))}</td>
                        <td className="num">{fmt(c("outflow"))}</td>
                        <td className="num">{fmt(c("residence time"), 3)}</td>
                        <td className="num">{typeof imb === "number" ? fmt(imb * 100, 2) : "—"}</td>
                        <td className="num">{typeof c("cells") === "number" ? (c("cells") as number).toLocaleString("en-US") : "—"}</td>
                      </tr>
                    );
                  })}</tbody>
                </table>
              </div>
            ) : !t.error && <div className="muted">Loading...</div>}
            {s && (
              <div className="small muted pimc-dims" title="the five dimensions the optimisation chose (best_individual.json)">
                Boundaries: internal bottom up to y = {fmt(val(/^Internal bottom, top height/))} m within r = {fmt(val(/^Internal bottom, radius/))} m;
                rotating zone y = {fmt(val(/^Rotating zone, bottom height/))} to {fmt(val(/^Rotating zone, top height/))} m within r = {fmt(val(/^Rotating zone, radius/))} m.
                IQR of log10 velocity {fmt(val(/^IQR of log10 velocity/), 3)}, of log10 dissipation {fmt(val(/^IQR of log10 dissipation/), 3)} decades (sums over the compartments).
              </div>
            )}
          </div>
        </div>
      </div>
      {t.flows && (
        <div className="card">
          <b>Exchange flows [L/s]</b> <span className="small muted">from the compartment of the row to the one of the column (F_out); shading = share of the largest flow</span>
          <Matrix table={t.flows} unit="L/s" />
          <div className="small pimc-warn">These flows are reconstructed from one snapshot (mean of the neighbouring cell velocities across each shared
            face) and are not balanced: check the flow imbalance above before using them in a population balance model.</div>
          {t.areas && <details><summary className="small">Interface areas between the compartments [m^2]</summary><Matrix table={t.areas} unit="m^2" /></details>}
        </div>
      )}
      <div className="card">
        <div className="row">
          <b className="grow">Files for the population balance model</b>
          <PimcZip project={project} runs={[run.name]} label="Download all JSON files and figures (.zip)" />
        </div>
        <ul className="pimc-files">
          {DOWNLOADS.map(([path, name, help]) => (
            <li key={path}><a href={api.fileUrl(project.id, `${base}/${path}`, true)}>{name}</a> <span className="small muted">{help}</span></li>))}
        </ul>
      </div>
      {images.length > 1 && (
        <div className="card">
          <b>Figures</b>
          <div className="pimc-figs">{images.slice(1).map(([f, label]) => (
            <figure key={f}><img className="pimc-fig" src={img(f)} alt={label} title="click to enlarge" onClick={() => setZoom(f)} /><figcaption className="small muted">{label}</figcaption></figure>))}
          </div>
        </div>
      )}
      {zoom && (
        <div className="modal-bg" onClick={() => setZoom(null)} role="dialog" aria-modal="true">
          <img className="pimc-zoom" src={img(zoom)} alt={FIGURES.find(([f]) => f === zoom)?.[1] ?? zoom} />
        </div>
      )}
    </div>
  );
}
