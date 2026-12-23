import { useEffect, useMemo, useRef, useState } from "react";
import { api, caseName, type PimcCase, type PimcPlan, type Project } from "./api";

const gb = (bytes: number) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(bytes >= 1e10 ? 0 : 1)} GB`
  : bytes >= 1e6 ? `${(bytes / 1e6).toFixed(0)} MB` : `${Math.max(1, Math.round(bytes / 1e3))} kB`);
const num = (v: number | null | undefined) => (v === null || v === undefined ? "—" : Number(v.toPrecision(6)).toString());
const cells = (n: number | null | undefined) => (n ? (n >= 1e6 ? `${(n / 1e6).toFixed(1)} M` : n.toLocaleString("en-US")) : "—");
const SOLVER_CLASS: Record<string, string> = { running: "running", complete: "done", stopped: "failed", ended: "failed", "no log": "" };
const SOLVER_HELP: Record<string, string> = {
  running: "the M-Star solver is still writing output",
  complete: "the simulation ran to its end",
  stopped: "the simulation was stopped before its end",
  ended: "the solver process is gone and its log has no end marker (crashed or killed)",
  "no log": "no mstar-run-*.txt log in the case folder",
};
const REPOLL_MS = 30000;  // while a solver of the batch is still running

export type CleanupMode = "none" | "volume" | "all";
export type PimcSelection = {
  plan: PimcPlan | null;
  cases: string[];        // ticked case ids the workflow can run on
  blocked: string | null; // why the batch cannot be started
  // what the clean-up would delete for the ticked cases; off = nothing is deleted in this batch because
  // a solver of a ticked case is still running (the common time point is not the end of the runs)
  cleanup: { files: number; bytes: number; cases: PimcCase[]; skipped: PimcCase[]; off: boolean };
};

// What the clean-up of `mode` removes for the ticked, ready cases of a plan.
export function cleanupOf(plan: PimcPlan | null, ticked: Set<string>, mode: CleanupMode): PimcSelection["cleanup"] {
  const out: PimcSelection["cleanup"] = { files: 0, bytes: 0, cases: [], skipped: [], off: false };
  if (!plan || mode === "none") return out;
  out.off = plan.cases.some((c) => ticked.has(c.id) && c.solver?.state === "running");
  for (const c of plan.cases) {
    if (!ticked.has(c.id) || !c.ready || !c.cleanup) continue;
    if (out.off || !c.cleanup.allowed) { out.skipped.push(c); continue; }
    const m = c.cleanup[mode];
    if (!m.files) continue;
    out.files += m.files;
    out.bytes += m.bytes;
    out.cases.push(c);
  }
  return out;
}

// The batch of a PIMC workflow run: the folder whose sub-folders are the CFD cases, the cases ticked
// in it, the time point they share and what the clean-up would delete. One job is started per case.
export default function PimcBatch({ project, live, time, cleanup, onTime, onFolder, onChange, onProject, canEdit }: {
  project: Project;
  live: boolean;                    // the Run tab is on screen
  time: number | null;              // time point wanted; null = the latest common one
  cleanup: CleanupMode;
  onTime: (t: number | null) => void;
  onFolder: (folder: string) => void;
  onChange: (s: PimcSelection) => void;
  onProject?: (p: Project) => void;
  canEdit: boolean;                 // logged in: may add case folders to the project
}) {
  const [folder, setFolder] = useState<string | null>(null);     // null = let the server propose one
  const [ticks, setTicks] = useState<Set<string> | null>(null);  // null = the server's choice (selected cases)
  const [plan, setPlan] = useState<PimcPlan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [rev, setRev] = useState(0);
  const [adding, setAdding] = useState(false);
  const seq = useRef(0);
  const caseList = project.cases.map((c) => `${c.id}:${c.path}`).join("|");

  useEffect(() => {
    if (!live) return;
    if (ticks !== null && ticks.size === 0) return;  // nothing ticked: the table stays as it is
    const my = ++seq.current;
    setLoading(true);
    api.pimcPlan(project.id, folder, ticks ? [...ticks] : null, time).then((p) => {
      if (my !== seq.current) return;
      setPlan(p);
      setError(null);
    }).catch((e) => { if (my === seq.current) setError((e as Error).message); })
      .finally(() => { if (my === seq.current) setLoading(false); });
  }, [project.id, caseList, folder, ticks, time, rev, live]);

  // a solver still running writes new frames: look again every 30 s while the tab is shown
  const anyRunning = !!plan?.cases.some((c) => c.solver?.state === "running");
  useEffect(() => {
    if (!live || !anyRunning) return;
    const id = window.setInterval(() => setRev((r) => r + 1), REPOLL_MS);
    return () => clearInterval(id);
  }, [live, anyRunning]);

  const ticked = useMemo(() => ticks ?? new Set((plan?.cases ?? []).filter((c) => c.selected).map((c) => c.id)), [ticks, plan]);
  const here = plan?.folder ?? folder ?? "";
  useEffect(() => { if (here) onFolder(here); }, [here]);  // eslint-disable-line react-hooks/exhaustive-deps

  const selection = useMemo<PimcSelection>(() => {
    const rows = (plan?.cases ?? []).filter((c) => ticked.has(c.id));
    const notReady = rows.filter((c) => !c.ready);
    const blocked = !plan ? "reading the batch folder..."
      : plan.problems.length ? plan.problems.join("; ")
      : !rows.length ? "tick at least one case"
      : notReady.length ? `${notReady.length === 1 ? "one ticked case" : `${notReady.length} ticked cases`} cannot be run: untick ${notReady.length === 1 ? "it" : "them"} or fix what is listed`
      : plan.time === null ? "the ticked cases have no time point in common" : null;
    return { plan, cases: rows.filter((c) => c.ready).map((c) => c.id), blocked, cleanup: cleanupOf(plan, ticked, cleanup) };
  }, [plan, ticked, cleanup]);
  useEffect(() => { onChange(selection); }, [selection]);  // eslint-disable-line react-hooks/exhaustive-deps

  const pickFolder = (f: string) => { setFolder(f); setTicks(null); onTime(null); };
  const tick = (id: string, on: boolean) => {
    const next = new Set(ticked);
    if (on) next.add(id); else next.delete(id);
    setTicks(next);
  };
  const addUnlisted = async () => {
    setAdding(true);
    try {
      await api.rediscover(project.id);
      onProject?.(await api.project(project.id));
      setRev((r) => r + 1);
    } catch (e) { setError((e as Error).message); }
    setAdding(false);
  };

  const rel = (p: string) => (!plan ? p : p === plan.root ? `${p.slice(p.lastIndexOf("/") + 1)}, the project folder`
    : p.startsWith(`${plan.root}/`) ? p.slice(plan.root.length + 1) : p);
  const running = (plan?.cases ?? []).filter((c) => ticked.has(c.id) && c.solver?.state === "running");
  const runtime = Math.max(0, ...running.map((c) => c.solver?.runtime ?? 0));
  const all = plan?.cases ?? [];
  const clean = selection.cleanup;

  return (
    <section className="run-scope pimc-batch" aria-live="polite">
      <div className="run-scope-head">
        <b>Batch folder</b>
        <select value={here} onChange={(e) => pickFolder(e.target.value)} aria-label="Batch folder"
                title="the folder whose sub-folders are the CFD cases of the batch">
          {(plan?.folders ?? []).map((f) => (
            <option key={f.path} value={f.path}>{rel(f.path)} ({f.cases} {f.cases === 1 ? "case" : "cases"})</option>
          ))}
          {here && !(plan?.folders ?? []).some((f) => f.path === here) && <option value={here}>{rel(here)}</option>}
        </select>
        <button className="small" onClick={() => setRev((r) => r + 1)} disabled={loading}
                title="read the case folders again (new output frames, solver states)">{loading ? "Reading..." : "Refresh"}</button>
        <span className="run-scope-count">{selection.cases.length} of {all.length} {all.length === 1 ? "case" : "cases"} to run</span>
      </div>
      <div className="small muted mono">{here}</div>
      {error && <div className="error">{error}</div>}
      {plan && plan.unlisted.length > 0 && (
        <div className="small pimc-warn">
          {plan.unlisted.length === 1 ? "One case folder here is" : `${plan.unlisted.length} case folders here are`} not part of the project yet
          {" "}(<span className="mono">{plan.unlisted.slice(0, 4).join(", ")}{plan.unlisted.length > 4 ? ", ..." : ""}</span>).{" "}
          {canEdit ? <button className="small" disabled={adding} onClick={addUnlisted}>{adding ? "Scanning..." : "Add to the project"}</button>
            : "Log in and use Rediscover on the Cases tab to add them."}
        </div>
      )}
      {all.length > 0 && (
        <div className="tablewrap pimc-table">
          <table className="grid">
            <thead><tr>
              <th><input type="checkbox" aria-label="Tick all cases" checked={all.every((c) => ticked.has(c.id))}
                         onChange={(e) => setTicks(new Set(e.target.checked ? all.map((c) => c.id) : []))} /></th>
              <th>Case</th><th>Solver</th><th title="complete Volume output frames">Volume frames</th>
              <th title="time of the newest complete Volume frame">Newest frame [s]</th>
              <th title="the Volume frame the workflow converts and analyses">Frame used [s]</th>
              <th title="cells of the Volume grid">Grid cells</th>
              <th title="what the chosen clean-up deletes in this case folder when its workflow has succeeded">Clean-up frees</th>
              <th>Ready</th>
            </tr></thead>
            <tbody>{all.map((c) => {
              const on = ticked.has(c.id);
              const m = cleanup !== "none" && c.cleanup ? c.cleanup[cleanup] : null;
              const st = c.solver?.state;
              return (
                <tr key={c.id} className={on ? "" : "excluded"}>
                  <td><input type="checkbox" checked={on} aria-label={`Run ${c.id}`} onChange={(e) => tick(c.id, e.target.checked)} /></td>
                  <td title={c.path}>{caseName(project, c.id) === c.id ? c.name : caseName(project, c.id)}</td>
                  <td className="nowrap">{st ? <span className={`status ${SOLVER_CLASS[st] ?? ""}`} title={SOLVER_HELP[st]}>
                    {st}{st === "running" && c.solver?.completion !== undefined ? ` ${num(c.solver.completion)} %` : ""}</span> : "—"}</td>
                  <td className="num" title={c.incomplete_frames ? `${c.incomplete_frames} more still being written` : undefined}>{c.frames ?? "—"}</td>
                  <td className="num">{num(c.last_time)}</td>
                  <td className="num">{c.frame ? <b>{num(c.frame.time)}</b> : "—"}</td>
                  <td className="num" title={c.blocks && c.blocks > 1 ? `${c.blocks} GPU blocks` : undefined}>{cells(c.cells)}</td>
                  <td className="num">{!m || !on ? "—" : clean.off || !c.cleanup?.allowed
                    ? <span className="muted" title="a solver of the batch is still running: nothing is deleted">left alone</span>
                    : m.files ? <span title={`${m.files.toLocaleString("en-US")} .vti files`}>{gb(m.bytes)}</span> : "nothing"}</td>
                  <td>{c.problems.length ? <span className="error" title={c.problems.join("\n")}>{c.problems.join("; ")}</span>
                    : c.ready ? <span className="pimc-ok">ready</span>
                    : <span className="muted" title="no Volume frame at the time point of the batch">{on ? "no frame at that time" : "—"}</span>}</td>
                </tr>
              );
            })}</tbody>
          </table>
        </div>
      )}
      {plan && plan.problems.length > 0 && <div className="error">{plan.problems.join("; ")}
        {!plan.inside_project && <> Create a project for that folder on the Projects page, then run the workflow there.</>}</div>}
      {plan && (plan.time !== null || time !== null) && (
        <div className="row pimc-time">
          <label title="the Volume output time every ticked case has a complete frame at">Time point{" "}
            <select value={time === null ? "" : String(plan.time ?? time)} onChange={(e) => onTime(e.target.value === "" ? null : Number(e.target.value))}>
              <option value="">latest common{plan.common_times.length ? `: ${num(plan.common_times[plan.common_times.length - 1])} s` : ""}</option>
              {[...plan.common_times].reverse().map((t) => <option key={t} value={String(t)}>{num(t)} s</option>)}
              {time !== null && plan.time === null && <option value={String(time)}>{num(time)} s (not shared by all)</option>}
            </select>
          </label>
          <span className="small muted">{plan.common_times.length} time {plan.common_times.length === 1 ? "point is" : "points are"} shared by the ticked cases.
            One job per case; up to {plan.max_parallel} run at the same time.</span>
        </div>
      )}
      {running.length > 0 && plan?.time !== null && plan?.time !== undefined && (
        <div className="small pimc-warn">
          {running.length === 1 ? "The solver of one ticked case is" : `The solvers of ${running.length} ticked cases are`} still running:
          {" "}the workflow would use t = {num(plan.time)} s{runtime > plan.time ? `, not the end of the simulations (${num(runtime)} s)` : ""}.
          {cleanup !== "none" && <> <b>The clean-up is switched off for this batch</b>: it would delete the later frames of the cases
            that have finished. Run the batch again when all solvers are done to free the storage.</>}
        </div>
      )}
      {cleanup !== "none" && !clean.off && selection.cases.length > 0 && (
        <div className="small">
          <b>Clean-up:</b>{" "}{clean.files
            ? <>deletes <b>{clean.files.toLocaleString("en-US")}</b> .vti files (<b>{gb(clean.bytes)}</b>) in {clean.cases.length === 1 ? "one case folder" : `${clean.cases.length} case folders`} once the workflow of the case has succeeded</>
            : "nothing to delete"}
          {clean.skipped.length > 0 && <>; {clean.skipped.length === 1 ? "one case is" : `${clean.skipped.length} cases are`} left alone (solver running)</>}.
          {" "}The Volume frame of the time point, surfaces, Stats and input files stay.
        </div>
      )}
    </section>
  );
}
