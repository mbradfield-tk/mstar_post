import { useEffect, useMemo, useState } from "react";
import { api, caseName, type Project, type Run } from "./api";
import { newestFirst } from "./results";

// The figures the calculations write next to their tables (<case output>/images/*.png, see
// mstar_stats_summary --images): field sections, time series with the table of the steady means and,
// per run, the table of the means of every case. They stay when the VTK output of a case is deleted.
const IMAGE_FILE = /(?:^|\/)images\/[^/]+\.png$/i;
export const resultImages = (run: Run) => run.images.filter((f) => IMAGE_FILE.test(f));

type Kind = "field" | "mean" | "detail" | "detail_mean" | "series" | "table" | "other";
const KINDS: [Kind, string][] = [
  ["field", "Field sections (one output frame)"],
  ["mean", "Field sections (mean over the output frames)"],
  ["detail", "Refined region (one output frame)"],
  ["detail_mean", "Refined region (mean over the output frames)"],
  ["series", "Time series and steady means"],
  ["table", "Summary table"],
  ["other", "Other images"],
];
const SERIES: Record<string, string> = {
  stats: "Key variables over time (M-Star Stats)",
  dispersion_timeseries: "Interfacial area over time",
  vof_structures: "Drop statistics over time",
  phase_uniformity: "Phase uniformity over time",
  gas_liquid_timeseries: "Free-surface mass transfer over time (Stats)",
  gas_liquid_surface: "Free-surface mass transfer over time (surface frames)",
  ua: "Heat transfer over time (ua.csv)",
  time_trace: "Zoned variable over time",
};

// What a file name of the script stands for.
export function describeImage(name: string): { kind: Kind; label: string } {
  const stem = name.replace(/\.png$/i, "");
  let m = /^field_(.+?)(_detail)?(_mean)?$/.exec(stem);
  if (m) return { kind: m[2] ? (m[3] ? "detail_mean" : "detail") : m[3] ? "mean" : "field", label: m[1].replace(/_/g, " ") };
  m = /^timeseries_(.+?)(?:_(\d+))?$/.exec(stem);
  if (m) {
    // cfd_zoner: one trace per zoned variable, timeseries_<variable>_time_trace
    const sub = /^(.+)_(time_trace)$/.exec(m[1]);
    const label = sub ? `${SERIES[sub[2]]} (${sub[1].replace(/_/g, " ")})` : SERIES[m[1]] ?? `${m[1].replace(/_/g, " ")} over time`;
    return { kind: "series", label: label + (m[2] ? `, part ${m[2]}` : "") };
  }
  if (stem === "summary_table") return { kind: "table", label: "Steady means of the key variables, all cases" };
  return { kind: "other", label: stem.replace(/_/g, " ") };
}

type Img = { caseId: string | null; name: string; path: string; run: Run; kind: Kind; label: string };
const RUN_LEVEL = "";  // key of the images that belong to the run, not to one case

// The case an image belongs to: the folder holding its images/ folder is a case's output folder;
// images directly in the run folder are the single case's (single-case project) or the run's own.
function imageCase(project: Project, file: string, kind: Kind): string | null {
  const dir = file.replace(IMAGE_FILE, "");
  if (!dir) return project.single && kind !== "table" ? project.cases[0]?.id ?? null : null;
  let best: string | null = null;
  for (const c of project.cases) if ((dir === c.id || dir.startsWith(`${c.id}/`)) && c.id.length > (best?.length ?? -1)) best = c.id;
  return best ?? dir;
}

// Per case the images of the newest run holding any for it (runs of one job type are merged like their tables).
export function collectImages(project: Project, runs: Run[]): Map<string, Img[]> {
  const out = new Map<string, Img[]>();
  for (const run of newestFirst(runs)) {
    const here = new Map<string, Img[]>();
    for (const f of resultImages(run)) {
      const name = f.slice(f.lastIndexOf("/") + 1);
      const d = describeImage(name);
      const caseId = imageCase(project, f, d.kind);
      here.set(caseId ?? RUN_LEVEL, [...(here.get(caseId ?? RUN_LEVEL) ?? []), { caseId, name, path: `${run.path}/${f}`, run, ...d }]);
    }
    here.forEach((imgs, key) => { if (!out.has(key)) out.set(key, imgs); });
  }
  const rank = (i: Img) => KINDS.findIndex(([k]) => k === i.kind);
  out.forEach((imgs) => imgs.sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name, undefined, { numeric: true })));
  return out;
}

const when = (t: number | null) => (t ? new Date(t * 1000).toLocaleDateString() : "");
type Saved = { mode: "image" | "case"; name: string; caseId: string; cols: number };

// Gallery of the images of one run or, with several runs, of a job type: one image for every case side
// by side, or every image of one case; click to enlarge (arrow keys step through), PNG and zip downloads.
export default function RunImages({ project, runs, cases, storeKey }: {
  project: Project;
  runs: Run[];
  cases: Set<string>;  // the selected cases: images of the others are left out
  storeKey: string;
}) {
  const store = `mstar_post.images.${project.id}.${storeKey}`;
  const [saved, setSaved] = useState<Saved>(() => {
    try { return { mode: "image", name: "", caseId: "", cols: 2, ...JSON.parse(localStorage.getItem(store) ?? "{}") }; }
    catch { return { mode: "image", name: "", caseId: "", cols: 2 }; }
  });
  useEffect(() => localStorage.setItem(store, JSON.stringify(saved)), [store, saved]);
  const set = (patch: Partial<Saved>) => setSaved((s) => ({ ...s, ...patch }));
  const stamp = runs.map((r) => `${r.name}@${r.finished_at ?? ""}@${r.images.length}`).join("|");
  const caseKey = [...cases].join("|");
  const byCase = useMemo(() => {
    const all = collectImages(project, runs);
    [...all.keys()].forEach((k) => { if (k !== RUN_LEVEL && !cases.has(k) && project.cases.some((c) => c.id === k)) all.delete(k); });
    return all;
  }, [project, stamp, caseKey]); // eslint-disable-line react-hooks/exhaustive-deps
  // cases in project order, then output folders that are no case of the project (any more)
  const ids = [...project.cases.map((c) => c.id).filter((id) => byCase.has(id)),
               ...[...byCase.keys()].filter((k) => k !== RUN_LEVEL && !project.cases.some((c) => c.id === k))];
  const everything = [...byCase.values()].flat();
  // the images to choose from: name -> description, in the order of KINDS
  const names = useMemo(() => {
    const m = new Map<string, Img>();
    everything.forEach((i) => { if (!m.has(i.name)) m.set(i.name, i); });
    const rank = (i: Img) => KINDS.findIndex(([k]) => k === i.kind);
    return [...m.values()].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name, undefined, { numeric: true }));
  }, [byCase]); // eslint-disable-line react-hooks/exhaustive-deps
  const [zoom, setZoom] = useState<number | null>(null);

  const single = ids.length <= 1;
  const mode = single ? "case" : saved.mode;
  const name = names.some((n) => n.name === saved.name) ? saved.name
    : (names.find((n) => n.name === "field_Velocity_Magnitude.png") ?? names[0])?.name ?? "";
  const caseId = ids.includes(saved.caseId) ? saved.caseId : ids[0] ?? RUN_LEVEL;
  const shown: Img[] = mode === "image"
    ? [...ids, RUN_LEVEL].flatMap((id) => (byCase.get(id) ?? []).filter((i) => i.name === name))
    : [...(byCase.get(caseId) ?? []), ...(caseId !== RUN_LEVEL && single ? byCase.get(RUN_LEVEL) ?? [] : [])];
  const missing = mode === "image" && describeImage(name).kind !== "table" ? ids.filter((id) => !byCase.get(id)?.some((i) => i.name === name)) : [];
  const open = zoom !== null && zoom < shown.length ? shown[zoom] : null;

  useEffect(() => {
    if (zoom === null) return;
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoom(null);
      if (e.key === "ArrowRight") setZoom((z) => (z === null ? z : Math.min(shown.length - 1, z + 1)));
      if (e.key === "ArrowLeft") setZoom((z) => (z === null ? z : Math.max(0, z - 1)));
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [zoom, shown.length]);

  if (!everything.length) {
    return <div className="muted">No images (yet). The calculations write them when "Export images (PNG)" is on (Run tab, Images):
      sections of the Volume fields, the key variables over time and the table of their steady means.</div>;
  }
  const url = (i: Img, download = false) => `${api.fileUrl(project.id, i.path, download)}&v=${i.run.finished_at ?? ""}`;
  const title = (i: Img) => (i.caseId ? caseName(project, i.caseId) : "All cases of the run");
  // the runs the shown images come from, newest first, and the cases to keep when others are left out
  const used = newestFirst([...new Set(everything.map((i) => i.run))]).map((r) => r.name);
  const hidden = runs.some((r) => resultImages(r).some((f) => { const c = imageCase(project, f, "field"); return c !== null && !byCase.has(c); }));
  const zipCases = hidden ? ids : undefined;
  const several = used.length > 1;
  const card = (i: Img, n: number, caption: string) => (
    <figure key={i.path} className="img-card">
      <img src={url(i)} alt={`${i.label}, ${title(i)}`} loading="lazy" decoding="async" title="click to enlarge" onClick={() => setZoom(n)} />
      <figcaption className="small">
        <span className="grow"><b>{caption}</b>
          {several && <span className="muted" title={`from the run ${i.run.label ?? i.run.name}`}> &middot; {i.run.label ?? i.run.name}, {when(i.run.finished_at ?? i.run.created_at)}</span>}</span>
        <a href={url(i, true)} title={`download ${i.name}`}>PNG</a>
      </figcaption>
    </figure>
  );

  return (
    <div className="run-images">
      <div className="row">
        {!single && (
          <span className="seg">
            <button className={mode === "image" ? "primary" : ""} onClick={() => set({ mode: "image" })} title="one image, every case side by side">Compare cases</button>
            <button className={mode === "case" ? "primary" : ""} onClick={() => set({ mode: "case" })} title="every image of one case">One case</button>
          </span>)}
        {mode === "image" ? (
          <label>Image <select value={name} onChange={(e) => set({ name: e.target.value })}>
            {KINDS.filter(([k]) => names.some((n) => n.kind === k)).map(([k, label]) => (
              <optgroup key={k} label={label}>
                {names.filter((n) => n.kind === k).map((n) => <option key={n.name} value={n.name}>{n.label}</option>)}
              </optgroup>))}
          </select></label>
        ) : !single && (
          <label>Case <select value={caseId} onChange={(e) => set({ caseId: e.target.value })}>
            {ids.map((id) => <option key={id} value={id}>{caseName(project, id)}</option>)}
            {byCase.has(RUN_LEVEL) && <option value={RUN_LEVEL}>All cases of the run (summary table)</option>}
          </select></label>
        )}
        <label title="images per row">Per row <select value={saved.cols} onChange={(e) => set({ cols: Number(e.target.value) })}>
          {[1, 2, 3, 4].map((n) => <option key={n} value={n}>{n}</option>)}</select></label>
        <span className="grow" />
        {mode === "image" && shown.length > 1 && (
          <a className="button" href={api.imagesZipUrl(project.id, used, { name, cases: zipCases })}
             title={`${name} of every case shown, one folder per case`}>This image, all cases (.zip)</a>)}
        <a className="button" href={api.imagesZipUrl(project.id, used, { cases: zipCases })}
           title="every image of the cases shown as one zipped folder, one folder per case">All images (.zip)</a>
      </div>
      <div className="small muted">
        {everything.length} image{everything.length === 1 ? "" : "s"} of {ids.length} case{ids.length === 1 ? "" : "s"}
        {several && `, per case from its newest run with images (${used.length} runs)`}. They are files of the run and stay when the VTK
        output of a case is deleted; a re-run replaces them. Click an image to enlarge it (arrow keys step through).
        {missing.length > 0 && <> Not in {missing.length === 1 ? "one case" : `${missing.length} cases`}: {missing.map((id) => caseName(project, id)).join(", ")}.</>}
      </div>
      {mode === "image"
        ? <div className="img-grid" style={{ ["--img-cols" as string]: saved.cols }}>{shown.map((i, n) => card(i, n, title(i)))}</div>
        : KINDS.filter(([k]) => shown.some((i) => i.kind === k)).map(([k, label]) => (
          <div key={k}>
            <h3 className="plain img-kind">{label}</h3>
            <div className="img-grid" style={{ ["--img-cols" as string]: saved.cols }}>
              {shown.map((i, n) => (i.kind === k ? card(i, n, i.label) : null))}
            </div>
          </div>))}
      {open && (
        <div className="modal-bg img-view" onClick={() => setZoom(null)} role="dialog" aria-modal="true">
          <div className="img-view-bar" onClick={(e) => e.stopPropagation()}>
            <button disabled={zoom === 0} onClick={() => setZoom((z) => Math.max(0, (z ?? 0) - 1))} title="previous (left arrow)">&larr;</button>
            <span className="grow"><b>{open.label}</b> &middot; {title(open)} <span className="muted">({(zoom ?? 0) + 1} of {shown.length})</span></span>
            <a className="button" href={url(open, true)}>Download PNG</a>
            <button disabled={zoom === shown.length - 1} onClick={() => setZoom((z) => Math.min(shown.length - 1, (z ?? 0) + 1))} title="next (right arrow)">&rarr;</button>
            <button onClick={() => setZoom(null)} title="close (Esc)">Close</button>
          </div>
          <img className="img-zoom" src={url(open)} alt={`${open.label}, ${title(open)}`} onClick={(e) => e.stopPropagation()} />
        </div>
      )}
    </div>
  );
}
