// Typed client for the mstar_post backend.

export type CaseSettings = Record<string, string | number>;
export type CaseInfo = {
  id: string; path: string; name: string; parent: string; stats_dir: string;
  n_stats_files: number; end_time_s: number | null; has_output: boolean;
  output_kinds: string[]; settings: CaseSettings; error?: string;
};
// a reactor of the Mixing Lab list (GET /api/reactors) and the reactor of a case: from that list (id) or a name typed in
export type Reactor = {
  id: string; name: string; owner: string; tag: string; location: string; type: string; scale: string; impeller: string;
  volume_l: number | null; min_volume_l: number | null; tank_diameter_m: number | null;
};
export type ReactorList = { reactors: Reactor[]; source: string; error: string | null; required: boolean };
export type CaseReactor = { name: string; id?: string | null };
export type ProjectCase = {
  id: string; path: string; stats_dir: string; included: boolean; info?: CaseInfo | null; missing?: boolean;
  uid?: string; id_written?: boolean; reactor?: CaseReactor | null;
};
export type CatalogCase = {
  uid: string; path: string; stats_dir: string; name: string; id_written: boolean; missing: boolean;
  reactor?: CaseReactor | null;
  projects: { id: string; name: string; case_id: string; included: boolean; owner: string; program: string; purpose: string }[];
  info?: CaseInfo | null;
};
export type ProjectMeta = { owner: string; program: string; purpose: string };
export type Project = {
  id: string; name: string; root: string; single: boolean; created: number; root_missing?: boolean;
  cases: ProjectCase[]; ref_case: string | null; notes: string; aliases?: Record<string, string>; created_by?: string;
} & Partial<ProjectMeta>;
export const caseName = (p: Project, id: string) => p.aliases?.[id] || id;
export type ProjectSummary = {
  id: string; name: string; root: string; single: boolean; created: number;
  n_cases: number; n_included: number;
} & Partial<ProjectMeta>;
export type Param = {
  name: string; label: string; type: "number" | "integer" | "bool" | "string" | "list" | "select";
  default: unknown; help: string; group: string; options?: { value: string; label: string }[];
  required?: boolean;  // no default: the run is refused without a value
};
export type TaskDef = {
  id: string; label: string; description: string; params: Param[];
  presets: { label: string; params: Record<string, unknown> }[]; per_case: boolean; group?: "base" | "addon";
  // a case setting the task needs (e.g. "Fluid model" = "free surface"); the script refuses other cases
  requires?: { setting: string; value: string; what: string } | null;
  job_per_case?: boolean;  // one job per case, run side by side (PIMC Workflow)
};
export type Job = {
  id: string; project: string; task: string; label: string; user?: string | null;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  commands: { argv: string[]; cwd?: string; label?: string }[]; run_dir: string; created_at: number;
  started_at: number | null; finished_at: number | null; returncode: number | null;
  step: number; params: { params: Record<string, unknown>; cases: string[] }; error: string | null;
  batch?: string[];  // reply of a run that made one job per case: the ids of all of them
};
// What a job's script reports about itself (<run folder>/progress.json), drawn by JobProgress
export type ProgressStage = { id: string; label: string; status: "pending" | "running" | "done" | "failed" | "cancelled" | "skipped";
  fraction: number; detail: string; started: number | null; finished: number | null };
export type ProgressSeries = { id: string; label: string; x_label: string; points: [number, number][] };
export type JobProgress = { state: "running" | "done" | "failed" | "cancelled"; message?: string; title?: string;
  started?: number; updated?: number; fraction: number | null; eta_s: number | null;
  stages: ProgressStage[]; series?: ProgressSeries[] };
export type JobProgressLine = { fraction: number | null; eta_s: number | null; stage: string; detail: string };
// PIMC workflow: the cases of a batch folder, the time points they share, what the clean-up would delete
export type PimcCase = {
  id: string; name: string; path: string; included: boolean; selected: boolean; ready: boolean; problems: string[];
  solver?: { state: "running" | "complete" | "stopped" | "ended" | "no log"; time?: number; completion?: number; runtime?: number };
  frames?: number; incomplete_frames?: number; first_time?: number | null; last_time?: number | null; times?: number[];
  frame?: { time: number; tag: string; files: string[]; bytes: number } | null;
  cells?: number | null; blocks?: number;
  vti?: Record<string, { files: number; bytes: number }>;
  cleanup?: { volume: { files: number; bytes: number }; all: { files: number; bytes: number }; allowed: boolean };
};
export type PimcPlan = {
  folder: string; root: string; inside_project: boolean; folders: { path: string; cases: number; included: number }[];
  unlisted: string[]; max_parallel: number; cases: PimcCase[]; common_times: number[]; time: number | null;
  tolerance: number | null; problems: string[];
};
export type Run = {
  name: string; path: string; task: string | null; label: string | null; job_id: string | null; user?: string | null;
  status: string; params: Record<string, unknown>; created_at: number | null;
  finished_at: number | null; csvs: string[]; htmls: string[]; images: string[];
};
export type ArrayInfo = { name: string; assoc: string; ncomp: number; unit: string };
export type OutputKind = {
  kind: string; type: "volume" | "slice" | "surface" | "unknown"; ext: string;
  times: number[]; files: string[][]; arrays: ArrayInfo[];
  extent: number[] | null; origin: number[] | null; spacing: number[] | null;
  slice_axis: number | null; slice_pos: number | null; file_size: number; error?: string;
  /** refined lattice (.vtu output): the lattice spacings [m], coarsest first; shown on a grid of `spacing` */
  levels?: number[] | null;
};
export type Inventory = {
  case: string; kinds: OutputKind[]; geometry: { name: string; file: string }[];
};
export type StatsFile = { file: string; columns: string[] };
export type SolveState = {
  state: "running" | "stalled" | "complete" | "stopped" | "failed" | "no log";
  log?: string; log_mtime?: number; log_age_s?: number; n_logs: number; pid?: number | null; alive?: boolean;
  version?: string; gpu?: string; started?: number; time_s?: number; completion_pct?: number; runtime_s?: number;
  wall_h?: number; eta_h?: number; iterations?: number; mups?: number; last_lines?: string[]; note?: string; error?: string;
};
export type RunSeriesFile = { file: string; columns: string[]; cases: string[] };
// incomplete: the frame was still being written (blank row of a series; a single frame is refused with 409)
export type PointValue = { file: string; value: number | null; cell: number[]; center: number[]; inside: boolean;
  solid: boolean | null; unit: string; time: number | null; incomplete?: boolean };
// one result CSV of a run; long tables list [variable, source Stats file] pairs
export type VarEntry = { run: string; path: string; case: string | null; kind: "series" | "table" | "long";
  columns: (string | [string, string])[]; cases: string[] };
export type Series = { t: number[]; columns: Record<string, (number | null)[]> };
// statistics of one column over a time window, computed by the server on the full (undecimated) series:
// n = finite samples in the window, std = sample std (null when n < 2), last = last finite value of the whole column
export type SeriesStat = { n: number; mean: number | null; std: number | null; min: number | null; max: number | null; last: number | null };
export type CsvTable = { columns: string[]; rows: (string | number | null)[][]; truncated: boolean };
export type BrowseEntry = { name: string; path: string; dir: boolean; link: boolean; size: number | null;
  mtime: number; is_case: boolean };
export type Browse = { path: string; parent: string | null; is_case: boolean; entries: BrowseEntry[];
  truncated: boolean; writable: boolean; disk: { total: number; used: number; free: number } };
export type WhoAmI = { user: string | null; method: "ssh" | "password" | "none"; admin: boolean;
  password_login: boolean; server_account: string };
export type GpuProcess = { pid: number; memory_used_mib: number | null; name: string; user: string | null;
  cmdline: string | null; cwd: string | null; started: number | null };
export type Gpu = { index: number; uuid: string; name: string; memory_total_mib: number | null; memory_used_mib: number | null;
  memory_free_mib: number | null; memory_free_pct: number | null; utilization_pct: number | null; temperature_c: number | null;
  power_w: number | null; power_limit_w: number | null; clock_mhz: number | null; processes: GpuProcess[]; users: string[] };
export type GpuStatus = { available: boolean; error?: string; gpus: Gpu[]; time: number; host?: string };
export type FileChunk = { path: string; size: number; mtime: number; offset: number; end: number;
  binary: boolean; text: string; image: boolean };
export type DirUsage = { path: string; bytes: number; apparent: number; files: number; dirs: number;
  truncated: boolean; seconds: number; cached: boolean };

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const r = await fetch(url, { ...init, credentials: "same-origin" });
  if (!r.ok) {
    let msg = `${r.status} ${r.statusText}`;
    try {
      const j = await r.json();
      msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail ?? j);
    } catch { /* not JSON */ }
    if (r.status === 401 && !url.startsWith("/api/login")) window.dispatchEvent(new Event("mstar_post:login-needed"));
    throw new Error(msg);
  }
  try {
    return await r.json() as T;
  } catch {  // e.g. the page of a newer build asking a backend that does not know the endpoint yet
    throw new Error(`${url.split("?")[0]}: the server did not answer with data (is the backend older than this page? restart the service)`);
  }
}

const json = (method: string, body: unknown): RequestInit => ({
  method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});
// Requests with the same key are sent one after the other (the next one when the previous reply is in).
// Used for the PATCHes of a project: every reply then contains all earlier changes and replies cannot
// overtake each other, however quickly boxes are ticked and in whatever order the server would handle them.
const queues = new Map<string, Promise<unknown>>();
function inOrder<T>(key: string, send: () => Promise<T>): Promise<T> {
  const p = (queues.get(key) ?? Promise.resolve()).then(send, send);
  const tail = p.catch(() => undefined);
  queues.set(key, tail);
  void tail.then(() => { if (queues.get(key) === tail) queues.delete(key); });
  return p;
}
const qs = (o: Record<string, string | number | boolean | string[] | undefined | null>) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) {
    if (v === undefined || v === null) continue;
    if (Array.isArray(v)) v.forEach((x) => p.append(k, x));
    else p.set(k, String(v));
  }
  return p.toString();
};

export const api = {
  whoami: () => req<WhoAmI>("/api/whoami"),
  login: (user: string, password: string) => req<{ user: string }>("/api/login", json("POST", { user, password })),
  logout: () => req<{ user: null }>("/api/logout", { method: "POST" }),
  gpus: () => req<GpuStatus>("/api/gpus"),
  roots: () => req<{ path: string; exists: boolean }[]>("/api/fs/roots"),
  listDir: (path: string) => req<{
    path: string; parent: string | null; is_case: boolean;
    entries: { name: string; path: string; is_case: boolean }[];
  }>(`/api/fs/list?${qs({ path })}`),
  browse: (path: string, show_hidden = false) => req<Browse>(`/api/fs/browse?${qs({ path, show_hidden })}`),
  du: (path: string, refresh = false) => req<DirUsage>(`/api/fs/du?${qs({ path, refresh })}`),
  mkdirs: (parent: string, names: string[]) => req<{ parent: string; created: string[];
    skipped: { name: string; reason: string }[] }>("/api/fs/mkdirs", json("POST", { parent, names })),
  newFile: (parent: string, name: string, content: string) =>
    req<{ path: string }>("/api/fs/file", json("POST", { parent, name, content })),
  deletePath: (path: string, recursive = false) =>
    req<{ deleted: string }>("/api/fs/delete", json("POST", { path, recursive })),
  renamePath: (path: string, name: string) =>
    req<{ path: string }>("/api/fs/rename", json("POST", { path, name })),
  movePaths: (paths: string[], dest: string) =>
    req<{ dest: string; moved: string[]; skipped: { path: string; reason: string }[] }>("/api/fs/move", json("POST", { paths, dest })),
  // one file as an attachment, several as a zip (name = zip file name without extension);
  // a hidden form post so the browser saves the stream and long selections do not hit the URL limit
  download: (paths: string[], name?: string, onError?: (msg: string) => void) => {
    // the response goes to a hidden iframe so an error reply never replaces the app page;
    // an attachment does not fire "load", an error reply does (same origin, so readable)
    const target = `dl-sink-${Date.now()}`;
    const fr = document.createElement("iframe");
    fr.name = target; fr.style.display = "none";
    // inserted before the listener is added: Chromium fires the load of the initial about:blank
    // synchronously on insertion (Firefox a little later), and that load must not remove the sink
    document.body.appendChild(fr);
    fr.addEventListener("load", () => {
      let doc: Document | null = null;
      try { doc = fr.contentDocument; } catch { /* not readable: not our reply */ }
      if (!doc || doc.URL === "about:blank") return;
      const text = doc.body?.textContent?.trim() ?? "";
      if (text) {
        let msg = text;
        try { const j = JSON.parse(text); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail ?? j); } catch { /* not JSON */ }
        if (/not authenticated|log in/i.test(msg)) window.dispatchEvent(new Event("mstar_post:login-needed"));
        onError?.(`download failed: ${msg}`);
      }
      fr.remove();
    });
    setTimeout(() => fr.remove(), 10 * 60 * 1000);
    const f = document.createElement("form");
    f.method = "post";
    f.action = "/api/fs/download";
    f.target = target;
    f.style.display = "none";
    const add = (k: string, v: string) => {
      const i = document.createElement("input");
      i.type = "hidden"; i.name = k; i.value = v;
      f.appendChild(i);
    };
    for (const p of paths) add("path", p);
    if (name) add("name", name);
    document.body.appendChild(f);
    f.submit();
    f.remove();
  },
  // Viewer movies (routers/movie.py): frames go to the server in order, it encodes the MP4
  movieStart: (fps: number, name: string) => req<{ id: string }>("/api/movie", json("POST", { fps, name })),
  movieFrame: (id: string, index: number, image: Blob) =>
    req<{ frames: number }>(`/api/movie/${id}/frame?${qs({ index })}`,
                            { method: "POST", headers: { "Content-Type": image.type || "image/jpeg" }, body: image }),
  movieFinish: (id: string) => req<{ frames: number; bytes: number }>(`/api/movie/${id}/finish`, { method: "POST" }),
  movieCancel: (id: string) => req<{ cancelled: string }>(`/api/movie/${id}`, { method: "DELETE" }),
  movieFileUrl: (id: string) => `/api/movie/${id}/file`,
  uploadFiles: (parent: string, files: File[], overwrite = false) => {
    const fd = new FormData();
    fd.append("parent", parent);
    fd.append("overwrite", String(overwrite));
    for (const f of files) fd.append("files", f, f.name);
    return req<{ parent: string; saved: { name: string; bytes: number }[]; skipped: { name: string; reason: string }[] }>(
      "/api/fs/upload", { method: "POST", body: fd });
  },
  readFile: (path: string, offset = 0, tail = false, limit = 256 << 10) =>
    req<FileChunk>(`/api/fs/read?${qs({ path, offset, tail, limit })}`),
  imageUrl: (path: string) => `/api/fs/image?${qs({ path })}`,
  meshUrl: (path: string) => `/api/fs/mesh?${qs({ path })}`,

  projects: () => req<ProjectSummary[]>("/api/projects"),
  reactors: () => req<ReactorList>("/api/reactors"),
  allCases: () => req<CatalogCase[]>("/api/cases"),
  project: (id: string, refresh = false) => req<Project>(`/api/projects/${id}${refresh ? "?refresh=true" : ""}`),
  solves: (id: string) => req<Record<string, SolveState>>(`/api/projects/${id}/solves`)
    .then((s) => { solvesCache.set(id, s); return s; }),
  createProject: (name: string, root: string, meta?: Partial<ProjectMeta>) =>
    req<Project>("/api/projects", json("POST", { name, root, ...meta })),
  patchProject: (id: string, body: Partial<{ name: string; included: Record<string, boolean>;
    ref_case: string; notes: string; aliases: Record<string, string>;
    // case id -> its reactor: { id } of the Mixing Lab list or { name } typed in, null = none; other cases keep theirs
    reactors: Record<string, { id?: string; name?: string } | null> } & ProjectMeta>) =>
    inOrder(`project:${id}`, () => req<Project>(`/api/projects/${id}`, json("PATCH", body))),
  rediscover: (id: string) => req<Project>(`/api/projects/${id}/rediscover`, { method: "POST" }),
  relocate: (id: string, body: { root?: string; cases?: Record<string, string> }) =>
    req<Project>(`/api/projects/${id}/relocate`, json("POST", body)),
  deleteProject: (id: string) => req(`/api/projects/${id}`, { method: "DELETE" }),
  runs: (id: string) => req<Run[]>(`/api/projects/${id}/runs`),
  renameBody: (id: string, run?: string) =>
    req<{ runs: { run: string; changed?: number | null; skipped?: string; error?: string }[]; changed: number; log: string }>(
      `/api/projects/${id}/rename-body?${qs({ run })}`, { method: "POST" }),
  deleteRun: (id: string, name: string) =>
    req(`/api/projects/${id}/runs/${encodeURIComponent(name)}`, { method: "DELETE" }).finally(() => invalidateRuns(id)),
  run: (id: string, task: string, params: Record<string, unknown>, cases?: string[], label?: string) =>
    req<Job>(`/api/projects/${id}/run`, json("POST", { task, params, cases, label })).finally(() => invalidateRuns(id)),
  csv: (id: string, path: string) => req<CsvTable>(`/api/projects/${id}/csv?${qs({ path })}`),
  runTimeseries: (id: string, run: string) =>
    req<RunSeriesFile[]>(`/api/projects/${id}/runs/${encodeURIComponent(run)}/timeseries`),
  // every per-case <case>/.../*_summary.csv of a run in one reply (path relative to the run)
  runSummaries: (id: string, run: string) =>
    req<{ files: ({ path: string } & CsvTable)[]; failed: string[] }>(`/api/projects/${id}/runs/${encodeURIComponent(run)}/summaries`),
  variables: (id: string) => req<VarEntry[]>(`/api/projects/${id}/variables`),
  runSeries: (id: string, run: string, file: string, columns: string[], cases?: string[]) =>
    req<Record<string, Series>>(
      `/api/projects/${id}/runs/${encodeURIComponent(run)}/series?${qs({ file, columns, cases })}`),
  // window statistics per case and column (t_from / t_to inclusive, omitted = open end)
  runSeriesStats: (id: string, run: string, file: string, columns: string[], cases?: string[], tFrom?: number | null, tTo?: number | null) =>
    req<Record<string, Record<string, SeriesStat>>>(
      `/api/projects/${id}/runs/${encodeURIComponent(run)}/series_stats?${qs({ file, columns, cases, t_from: tFrom, t_to: tTo })}`),
  fileUrl: (id: string, path: string, download = false) =>
    `/api/projects/${id}/file?${qs({ path, download })}`,
  zipUrl: (id: string, path: string) => `/api/projects/${id}/zip?${qs({ path })}`,
  // the JSON files and figures of PIMC workflow runs as one zipped folder (<project>_PIMC/<case>/...);
  // per case the first run named that holds it wins, so name the newest run first
  pimcZipUrl: (id: string, runs: string[], pdf = false) => `/api/projects/${id}/pimc/zip?${qs({ run: runs, pdf: pdf || undefined })}`,
  // the images of runs (<case output>/images/*.png) as one zipped folder, <project>_images/<case>/<file>; per case
  // the first run named that holds any wins (name the newest first); `name` = that image only, `cases` = these cases only
  imagesZipUrl: (id: string, runs: string[], opt: { name?: string; cases?: string[] } = {}) =>
    `/api/projects/${id}/images/zip?${qs({ run: runs, name: opt.name, case: opt.cases })}`,

  tasks: () => req<TaskDef[]>("/api/tasks"),
  jobs: (project?: string) => req<Job[]>(`/api/jobs?${qs({ project })}`),
  cancelJob: (jid: string) => req<Job>(`/api/jobs/${jid}/cancel`, { method: "POST" }),
  rerunJob: (jid: string) => req<Job>(`/api/jobs/${jid}/rerun`, { method: "POST" }),
  renameJob: (jid: string, label: string) => req<Job>(`/api/jobs/${jid}`, json("PATCH", { label })),
  deleteJob: (jid: string) => req<{ deleted: string }>(`/api/jobs/${jid}`, { method: "DELETE" }),
  // offset < 0 = the last `limit` bytes; start = first byte of the text (> 0 on a tail read: earlier output left out)
  // how far a job is: its script's own report, or progress = null (the Jobs tab then shows the steps)
  jobProgress: (jid: string) =>
    req<{ id: string; status: Job["status"]; step: number; steps: number; progress: JobProgress | null }>(`/api/jobs/${jid}/progress`),
  jobsProgress: (project: string) => req<Record<string, JobProgressLine>>(`/api/jobs/progress?${qs({ project })}`),
  pimcPlan: (id: string, folder?: string | null, cases?: string[] | null, time?: number | null) =>
    req<PimcPlan>(`/api/projects/${id}/pimc/plan?${qs({ folder, cases: cases ?? undefined, time })}`),
  jobLog: (jid: string, offset: number, limit?: number) =>
    req<{ start?: number; offset: number; size: number; text: string }>(`/api/jobs/${jid}/log?${qs({ offset, limit })}`),

  inventory: (path: string) => req<Inventory>(`/api/case/inventory?${qs({ path })}`),
  stats: (path: string) => req<StatsFile[]>(`/api/case/stats?${qs({ path })}`),
  series: (path: string, file: string, columns: string[]) =>
    req<{ t: number[]; columns: Record<string, (number | null)[]> }>(
      `/api/case/series?${qs({ path, file, columns })}`),
  seriesStats: (path: string, file: string, columns: string[], tFrom?: number | null, tTo?: number | null) =>
    req<{ stats: Record<string, SeriesStat> }>(`/api/case/series_stats?${qs({ path, file, columns, t_from: tFrom, t_to: tTo })}`),
  line: (path: string, file: string, array: string, comp: string, p0: number[], p1: number[], n = 200) =>
    req<{ distance: number[]; value: (number | null)[]; unit: string }>(
      `/api/case/line?${qs({ path, file, array, comp, p0: p0.join(","), p1: p1.join(","), n })}`),
  cmaps: () => req<string[]>("/api/case/cmaps"),
  // enc=shuf: the plane comes packed (byte-shuffled floats, gzip): see plane.ts loadPlane
  planeUrl: (path: string, file: string, array: string, comp: string,
             axis: number | null, pos: number | null, mask = true, smooth = false) =>
    `/api/case/plane?${qs({ path, file, array, comp, axis, pos, mask, smooth, enc: "shuf" })}`,
  planeVecUrl: (path: string, file: string, array: string, axis: number | null, pos: number | null,
                mask = true) => `/api/case/plane_vec?${qs({ path, file, array, axis, pos, mask, enc: "shuf" })}`,
  streamlinesUrl: (path: string, file: string, array: string, axis: number, pos: number | null,
                   n_seeds: number, stride = 1) =>
    `/api/case/streamlines?${qs({ path, file, array, axis, pos, n_seeds, stride })}`,
  fluidCenter: (path: string, file: string) =>
    req<{ lo: number[]; hi: number[]; center: number[]; source: string }>(
      `/api/case/fluid_center?${qs({ path, file })}`),
  volumeMean: (path: string, file: string, array: string, comp: string, mask = true) =>
    req<{ mean: number | null; n_cells: number; unit: string; time: number | null; masked: boolean;
          mask: string; fluid_volume: number }>(
      `/api/case/mean?${qs({ path, file, array, comp, mask })}`),
  // value of the cell nearest to p in each file (one file = current frame, many = time series)
  point: (path: string, files: string[], array: string, comp: string, p: number[], mask = true) =>
    req<{ points: PointValue[] }>("/api/case/point", json("POST", { path, files, array, comp, p, mask })),
  // region statistics (polygon in the plane's u, v axes) for each file
  regionSeries: (path: string, files: string[], array: string, comp: string, axis: number | null, pos: number | null,
                 poly: number[][], mask = true, smooth = false) =>
    req<{ frames: { file: string; time: number | null; mean: number | null; std: number | null; min: number | null;
                    max: number | null; n: number; n_region: number; unit: string; incomplete?: boolean }[] }>(
      "/api/case/region_series", json("POST", { path, files, array, comp, axis, pos, poly, mask, smooth })),
  surfaceUrl: (path: string, file: string, max_tris = 400000, fmt: "stl" | "mesh" = "stl") =>
    `/api/case/surface?${qs({ path, file, max_tris, fmt })}`,
  surfaceWarm: (path: string, files: string[], max_tris = 400000) =>
    req<{ queued: number }>(`/api/case/surface_warm?${qs({ path, file: files, max_tris, fmt: "mesh" })}`),
  isoUrl: (path: string, file: string, array: string, comp: string, level: number, stride = 1, max_tris = 600000) =>
    `/api/case/iso?${qs({ path, file, array, comp, level, stride, max_tris, fmt: "mesh" })}`,
};

export function download(filename: string, text: string, type = "text/csv") {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// navigator.clipboard only exists on https/localhost; plain http on the server name needs execCommand
export async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* fall back */ }
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}

export function toCsv(columns: string[], rows: unknown[][]): string {
  const esc = (v: unknown) => {
    const s = v === null || v === undefined ? "" : String(v);
    return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  return [columns, ...rows].map((r) => r.map(esc).join(",")).join("\n");
}

export const fmt = (v: unknown, digits = 4): string => {
  if (typeof v !== "number") return v === null || v === undefined ? "" : String(v);
  if (!isFinite(v)) return "";
  if (v !== 0 && (Math.abs(v) < 1e-3 || Math.abs(v) >= 1e5)) return v.toExponential(digits - 1);
  return Number(v.toPrecision(digits)).toString();
};

export const fmtBytes = (b: number | null | undefined): string => {
  if (b === null || b === undefined || !Number.isFinite(b)) return "";
  const u = ["B", "KB", "MB", "GB", "TB", "PB"];
  let i = 0, v = b;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v >= 100 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${u[i]}`;
};

export const AXES = ["x", "y", "z"] as const;

// Shared reads of a project's run list and of the task registry: every tab asking within maxAge gets
// the same reply (one request). The jobs store calls invalidateRuns on each job event of the project,
// api.run / api.deleteRun after they finish; RUNS_CHANGED (detail = project id, null = all) lets views refetch.
// The returned arrays are shared: do not mutate them.
export const RUNS_CHANGED = "mstar_post:runs-changed";
const runsCache = new Map<string, { at: number; p: Promise<Run[]> }>();
let tasksCache: { at: number; p: Promise<TaskDef[]> } | null = null;

export function cachedRuns(id: string, maxAge = 15000): Promise<Run[]> {
  const hit = runsCache.get(id);
  if (hit && Date.now() - hit.at < maxAge) return hit.p;
  const entry = { at: Date.now(), p: api.runs(id) };
  entry.p.catch(() => { if (runsCache.get(id) === entry) runsCache.delete(id); });
  runsCache.set(id, entry);
  return entry.p;
}

export function invalidateRuns(id?: string): void {
  if (id) runsCache.delete(id); else runsCache.clear();
  window.dispatchEvent(new CustomEvent(RUNS_CHANGED, { detail: id ?? null }));
}

export function cachedTasks(maxAge = 300000): Promise<TaskDef[]> {
  if (tasksCache && Date.now() - tasksCache.at < maxAge) return tasksCache.p;
  const entry = { at: Date.now(), p: api.tasks() };
  entry.p.catch(() => { if (tasksCache === entry) tasksCache = null; });
  tasksCache = entry;
  return entry.p;
}

// The reactor list of the Mixing Lab app, one request for every view that offers it.
let reactorsCache: { at: number; p: Promise<ReactorList> } | null = null;
export function cachedReactors(maxAge = 300000): Promise<ReactorList> {
  if (reactorsCache && Date.now() - reactorsCache.at < maxAge) return reactorsCache.p;
  const entry = { at: Date.now(), p: api.reactors() };
  entry.p.catch(() => { if (reactorsCache === entry) reactorsCache = null; });
  reactorsCache = entry;
  return entry.p;
}

// Solver states of a project as last read (the Cases tab and the Viewer poll them): a tab opened
// later starts with these instead of waiting for its first reply.
const solvesCache = new Map<string, Record<string, SolveState>>();
export const solvesNow = (pid: string): Record<string, SolveState> | null => solvesCache.get(pid) ?? null;

// account change: nothing fetched for the previous user is reused
export function clearApiCaches(): void {
  runsCache.clear();
  solvesCache.clear();
  tasksCache = null;
  reactorsCache = null;
}
