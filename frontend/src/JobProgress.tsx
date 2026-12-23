import { memo, useEffect, useState } from "react";
import { api, type Job, type JobProgress as Progress, type JobProgressLine, type ProgressSeries, type ProgressStage } from "./api";

const POLL_MS = 1500;       // one job, while it runs and is on screen
const LIST_POLL_MS = 3000;  // all active jobs of the list

export const span = (sec: number): string => {
  const s = Math.max(0, Math.round(sec));
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
  return `${Math.floor(s / 3600)} h ${String(Math.round((s % 3600) / 60)).padStart(2, "0")} min`;
};
const pct = (f: number | null | undefined) => `${Math.round(100 * Math.min(1, Math.max(0, f ?? 0)))} %`;

// The report of one job's script, read again every 1.5 s while the job runs and the view is shown
// (one request at a time); once more when the job has ended, so the final state is the one shown.
export function useJobProgress(job: Job | undefined, shown: boolean) {
  const [state, setState] = useState<{ id: string; progress: Progress | null; read: boolean }>({ id: "", progress: null, read: false });
  const id = job?.id, status = job?.status, started = job?.started_at;
  useEffect(() => {
    if (!id || !shown) return;
    let live = true, timer = 0;
    const poll = async () => {
      try {
        const r = await api.jobProgress(id);
        if (!live) return;
        setState({ id, progress: r.progress, read: true });
      } catch { /* shown again with the next reply */ }
      if (live && (status === "running" || status === "queued")) timer = window.setTimeout(poll, POLL_MS);
    };
    void poll();
    return () => { live = false; clearTimeout(timer); };
  }, [id, status, started, shown]);
  return state.id === id ? state : { id: id ?? "", progress: null, read: false };
}

// One line per active job of a project (fraction, time left, stage), read every 3 s while any job is active.
export function useJobsProgress(project: string, anyActive: boolean, shown: boolean) {
  const [lines, setLines] = useState<Record<string, JobProgressLine>>({});
  useEffect(() => {
    if (!anyActive) { setLines((l) => (Object.keys(l).length ? {} : l)); return; }
    if (!shown) return;
    let live = true, timer = 0;
    const poll = async () => {
      try {
        const r = await api.jobsProgress(project);
        if (live) setLines(r);
      } catch { /* next round */ }
      if (live) timer = window.setTimeout(poll, LIST_POLL_MS);
    };
    void poll();
    return () => { live = false; clearTimeout(timer); };
  }, [project, anyActive, shown]);
  return lines;
}

// A job whose script reports nothing: its commands are the stages (per-case jobs: one per case).
function stepStages(job: Job): ProgressStage[] {
  const n = job.commands.length;
  const run = job.run_dir.replace(/\/+$/, "");
  return job.commands.map((c, i) => {
    const label = c.label ?? (c.cwd && c.cwd.startsWith(`${run}/`) ? c.cwd.slice(run.length + 1)
      : n === 1 ? "Run" : `Step ${i + 1}`);
    const active = job.status === "running" || job.status === "queued";
    const status: ProgressStage["status"] = job.status === "queued" ? "pending"
      : i < job.step ? "done"
      : i > job.step ? (active ? "pending" : job.status === "done" ? "done" : "skipped")
      : job.status === "running" ? "running" : job.status === "done" ? "done" : job.status === "cancelled" ? "cancelled" : "failed";
    return { id: String(i), label, status, fraction: status === "done" ? 1 : 0, detail: "", started: null, finished: null };
  });
}

const ICON: Record<ProgressStage["status"], string> = { pending: "", running: "", done: "✓", failed: "✕", cancelled: "■", skipped: "–" };

// Small line chart of a quantity the script follows (e.g. the best objective per generation).
function SeriesChart({ s }: { s: ProgressSeries }) {
  const pts = s.points.filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  if (pts.length < 2) return null;
  const W = 320, H = 96, L = 46, R = 8, T = 8, B = 20;
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (y1 === y0) { y0 -= Math.abs(y0) * 0.01 || 1; y1 += Math.abs(y1) * 0.01 || 1; }
  const px = (x: number) => L + ((x - x0) / (x1 - x0 || 1)) * (W - L - R);
  const py = (y: number) => T + (1 - (y - y0) / (y1 - y0)) * (H - T - B);
  const last = pts[pts.length - 1];
  const num = (v: number) => Number(v.toPrecision(4)).toString();
  return (
    <figure className="jp-chart" title={pts.map((p) => `${s.x_label} ${p[0]}: ${num(p[1])}`).join("\n")}>
      <figcaption>{s.label}: <b>{num(last[1])}</b></figcaption>
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${s.label} against ${s.x_label}`}>
        <line className="jp-axis" x1={L} y1={T} x2={L} y2={H - B} />
        <line className="jp-axis" x1={L} y1={H - B} x2={W - R} y2={H - B} />
        <polyline className="jp-line" points={pts.map((p) => `${px(p[0]).toFixed(1)},${py(p[1]).toFixed(1)}`).join(" ")} />
        {pts.map((p) => <circle key={p[0]} className="jp-dot" cx={px(p[0])} cy={py(p[1])} r={2.2} />)}
        <text className="jp-tick" x={L - 4} y={T + 4} textAnchor="end">{num(y1)}</text>
        <text className="jp-tick" x={L - 4} y={H - B} textAnchor="end">{num(y0)}</text>
        <text className="jp-tick" x={L} y={H - 5}>{num(x0)}</text>
        <text className="jp-tick" x={W - R} y={H - 5} textAnchor="end">{s.x_label} {num(x1)}</text>
      </svg>
    </figure>
  );
}

// Graphical progress of a job: overall bar with the time left, the stages as a stepper (state, detail,
// own bar, time taken), where the time went, and the quantities the script follows. `progress` is the
// script's own report; without one the job's commands are the stages.
export default memo(function JobProgress({ job, progress, now }: { job: Job; progress: Progress | null; now: number }) {
  const active = job.status === "running" || job.status === "queued";
  const own = !!progress;
  const stages = progress?.stages ?? stepStages(job);
  if (!own && stages.length < 2 && !active) return null;
  const took = (s: ProgressStage) => (s.started ? Math.max(0, (s.finished ?? (s.status === "running" ? now : s.started)) - s.started) : 0);
  const counted = stages.filter((s) => s.status !== "skipped");
  const fraction = job.status === "done" ? 1
    : own ? progress.fraction ?? 0
    : counted.length ? counted.filter((s) => s.status === "done").length / counted.length : 0;
  const eta = active && own && progress.eta_s !== null && progress.eta_s !== undefined
    // the report is a moment old: count down from when it was written
    ? Math.max(0, progress.eta_s - (progress.updated ? now - progress.updated : 0)) : null;
  const elapsed = job.started_at ? (job.finished_at ?? now) - job.started_at : 0;
  const total = stages.reduce((a, s) => a + took(s), 0);
  const current = stages.find((s) => s.status === "running");
  const state = job.status === "queued" ? "queued" : job.status;
  return (
    <section className={`jobprogress ${state}`} aria-label="Job progress">
      <div className="jp-head">
        <div className="jp-bar big" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(fraction * 100)}>
          <div className={`jp-fill ${state}`} style={{ width: `${Math.max(fraction * 100, active ? 1.5 : 0)}%` }} />
        </div>
        <b className="jp-pct">{pct(fraction)}</b>
        <span className="muted small">
          {job.status === "queued" ? "waiting for a free slot in the queue"
            : job.status === "running" ? <>{current ? <>{current.label}{current.detail ? `: ${current.detail}` : ""} | </> : null}
                {eta !== null ? `about ${span(eta)} left | ` : ""}running for {span(elapsed)}</>
            : <>{job.status}{elapsed ? ` after ${span(elapsed)}` : ""}{progress?.message ? `: ${progress.message}` : ""}</>}
        </span>
      </div>
      <ol className="jp-steps">
        {stages.map((s, i) => (
          <li key={s.id} className={`jp-step ${s.status}`} title={[s.label, s.detail, s.started ? `took ${span(took(s))}` : ""].filter(Boolean).join("\n")}>
            <div className="jp-node"><span className="jp-dotbox">{ICON[s.status] || i + 1}</span></div>
            <div className="jp-label">{s.label}</div>
            <div className="jp-bar"><div className={`jp-fill ${s.status}`} style={{ width: `${(s.status === "done" ? 1 : s.fraction) * 100}%` }} /></div>
            <div className="jp-detail small muted">
              {s.status === "running" && s.fraction > 0 ? `${pct(s.fraction)} ` : ""}{s.detail}
              {s.status === "skipped" && !s.detail ? "skipped" : ""}
            </div>
            <div className="jp-time small muted">{s.started ? span(took(s)) : s.status === "pending" ? "" : " "}</div>
          </li>
        ))}
      </ol>
      {own && total > 0 && (
        <div className="jp-timeline" aria-label="Time taken by each stage">
          <span className="small muted">Time by stage</span>
          <div className="jp-gantt">
            {stages.filter((s) => took(s) > 0).map((s) => (
              <div key={s.id} className={`jp-seg ${s.status}`} style={{ flexGrow: took(s) }}
                   title={`${s.label}: ${span(took(s))} (${pct(took(s) / total)})`}>
                {took(s) / total > 0.12 ? s.label : ""}
              </div>
            ))}
          </div>
        </div>
      )}
      {!!progress?.series?.length && <div className="jp-charts">{progress.series.map((s) => <SeriesChart key={s.id} s={s} />)}</div>}
    </section>
  );
});

// The bar of one job in the jobs list.
export function MiniProgress({ line, status }: { line?: JobProgressLine; status: Job["status"] }) {
  if (status === "queued") return <span className="small muted">in the queue</span>;
  if (status !== "running") return <span className="muted">—</span>;
  if (!line) return <div className="jp-bar mini"><div className="jp-fill running indeterminate" /></div>;
  return (
    <div className="jp-mini" title={[line.stage, line.detail, line.eta_s !== null ? `about ${span(line.eta_s)} left` : ""].filter(Boolean).join("\n")}>
      <div className="jp-bar mini"><div className="jp-fill running" style={{ width: `${Math.max(2, (line.fraction ?? 0) * 100)}%` }} /></div>
      <span className="small nowrap">{pct(line.fraction)}{line.eta_s !== null ? `, ${span(line.eta_s)} left` : ""}</span>
      <span className="small muted jp-stage">{line.stage}</span>
    </div>
  );
}
