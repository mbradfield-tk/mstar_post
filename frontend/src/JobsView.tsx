import { memo, useEffect, useRef, useState } from "react";
import { api, type Job } from "./api";
import { useDialog } from "./Dialog";
import JobProgress, { MiniProgress, useJobProgress, useJobsProgress } from "./JobProgress";
import { dropJob, putJob, useJobs } from "./jobsStore";
import { useUser } from "./user";
import { usePageVisible } from "./visible";

const when = (t: number | null) => (t ? new Date(t * 1000).toLocaleString() : "");
const dur = (j: Job) => {
  if (!j.started_at) return "";
  const s = Math.round((j.finished_at ?? Date.now() / 1000) - j.started_at);
  return s < 120 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
};
const NEAR_BOTTOM = 40;  // px: the log follows new output only while it is scrolled (almost) to the end
const LOG_CAP = 400000;  // characters of the log kept on screen; a longer log is read from its end
const LOG_RETRY = 3000;  // ms before a failed log request is tried again
const kb = (n: number) => (n >= 1 << 20 ? `${(n / (1 << 20)).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

// Live job list (shared jobs store: WebSocket updates, reconnects by itself) and a tailing log view.
export default memo(function JobsView({ project, selected, onSelect, onOpenResults, owner, active = true }: {
  project: string;
  selected: string | null;
  onSelect: (id: string | null) => void;
  onOpenResults: () => void;
  owner?: string | null;  // project owner: may manage every job of the project
  active?: boolean;       // the tab is on screen: the duration tick and the log tail pause otherwise
}) {
  const me = useUser();
  const { jobs, loaded, connected, error: listError } = useJobs(project);
  const [log, setLog] = useState("");
  // what the log box holds: read = a reply has arrived, skipped = bytes of earlier output not shown
  // (the log is read from its end), cut = older text dropped from the box since, error = last request failed
  const [logInfo, setLogInfo] = useState<{ read: boolean; skipped: number; cut: boolean; error: string | null }>(
    { read: false, skipped: 0, cut: false, error: null });
  const [error, setError] = useState<string | null>(null);
  const offset = useRef(-1);  // the next byte to ask for; -1 = nothing read yet: start at the end of the log
  const held = useRef(0);     // characters in the log box
  const pre = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  const job = jobs.find((j) => j.id === selected);
  const ui = useDialog();
  const shown = usePageVisible() && active;
  // re-render every second while a job runs so its duration ticks
  const [, setTick] = useState(0);
  const anyActive = jobs.some((j) => j.status === "running" || j.status === "queued");
  useEffect(() => {
    if (!anyActive || !shown) return;
    const id = setInterval(() => setTick((t) => t + 1), 1000);
    return () => clearInterval(id);
  }, [anyActive, shown]);
  // how far the jobs are: one line per active job for the list, the stages of the open job
  const lines = useJobsProgress(project, anyActive, shown && selected === null);
  const progress = useJobProgress(job, shown);

  const resetLog = () => {
    setLog("");
    setLogInfo({ read: false, skipped: 0, cut: false, error: null });
    offset.current = -1;
    held.current = 0;
    follow.current = true;
  };
  useEffect(() => {
    resetLog();
    setError(null);
  }, [selected]);

  const rerun = async (j: Job) => {
    if (!await ui.confirm({ title: "Re-run job?", ok: "Re-run", danger: true,
      body: <p>The results of <b>{j.label}</b> are deleted and the job runs again with the same settings.</p> })) return;
    try {
      const nj = await api.rerunJob(j.id);
      resetLog();
      putJob(nj);
    } catch (e) { setError((e as Error).message); }
  };
  const rename = async (j: Job) => {
    const label = (await ui.prompt({ title: "Rename job", input: j.label, ok: "Rename" }))?.trim();
    if (!label || label === j.label) return;
    try {
      putJob(await api.renameJob(j.id, label));
    } catch (e) { setError((e as Error).message); }
  };
  const remove = async (j: Job) => {
    if (!await ui.confirm({ title: "Delete job?", ok: "Delete", danger: true,
      body: <><p>Delete <b>{j.label}</b> and all its results? This cannot be undone.</p>
        <div className="mono small muted">{j.run_dir}</div></> })) return;
    try {
      await api.deleteJob(j.id);
      dropJob(project, j.id);
      onSelect(null);
    } catch (e) { setError((e as Error).message); }
  };

  const running = job?.status === "running" || job?.status === "queued";
  // Tail of the selected job's log: one request at a time, the next one a second after the reply
  // (never overlapping, so a slow reply cannot append the same text twice). The first request asks
  // for the end of the log (at most LOG_CAP bytes: a long log is not downloaded to show its end),
  // later ones for what was written since. A failed request is shown and tried again.
  const known = !!job;
  useEffect(() => {
    if (!selected || !shown || !known) return;
    let live = true, timer = 0;
    const poll = async () => {
      try {
        const first = offset.current < 0;
        const r = await api.jobLog(selected, offset.current, first ? LOG_CAP : undefined);
        if (!live) return;
        if (!first && r.size < offset.current) {  // the log started again (job re-run elsewhere)
          resetLog();
          void poll();
          return;
        }
        if (r.size - r.offset > LOG_CAP) {  // far behind (the tab was hidden, a very talkative job): go to the end
          offset.current = -1;
          timer = window.setTimeout(poll, first ? 1000 : 0);
          return;
        }
        const el = pre.current;
        if (r.text) follow.current = !el || el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM;
        offset.current = r.offset;
        const text = r.text, total = (first ? 0 : held.current) + text.length;
        held.current = Math.min(total, LOG_CAP);
        if (text) setLog((l) => (first ? text : l + text).slice(-LOG_CAP));
        setLogInfo((i) => {
          const n = { read: true, skipped: first ? r.start ?? 0 : i.skipped, cut: (!first && i.cut) || total > LOG_CAP, error: null };
          return i.read && n.skipped === i.skipped && n.cut === i.cut && i.error === null ? i : n;
        });
        // more was written than one reply holds: fetch the rest right away, also for a finished job
        if (r.offset < r.size) { timer = window.setTimeout(poll, 0); return; }
      } catch (e) {
        if (!live) return;
        setLogInfo((i) => ({ ...i, error: (e as Error).message }));
        timer = window.setTimeout(poll, LOG_RETRY);
        return;
      }
      if (live && running) timer = window.setTimeout(poll, 1000);
    };
    void poll();
    return () => { live = false; clearTimeout(timer); };
  }, [selected, running, shown, known]);
  // keep the end of the log in view, but leave it alone once the user scrolled up to read
  useEffect(() => {
    const el = pre.current;
    if (el && follow.current) el.scrollTop = el.scrollHeight;
  }, [log, shown]);

  return (
    <div className="panel">
      {ui.dialog}
      {loaded && !connected && <div className="small muted" title="the live connection to the server was lost; it is retried automatically and the list is read again when it is back">
        reconnecting to the server...</div>}
      {listError && <div className="error small">{listError}</div>}
      {selected === null ? (
        <>
          <h2>Jobs</h2>
          {jobs.length > 0 ? (
            <div className="tablewrap">
              <table className="grid project-table">
                <thead><tr><th>Job</th><th>Status</th><th>Progress</th><th>Task</th><th>Started by</th><th>Created</th><th>Duration</th><th /></tr></thead>
                <tbody>{jobs.map((j) => (
                  <tr key={j.id} className="clickable" onClick={() => onSelect(j.id)}>
                    <td><b>{j.label}</b></td>
                    <td><span className={`status ${j.status}`}>{j.status}</span></td>
                    <td><MiniProgress line={lines[j.id]} status={j.status} /></td>
                    <td>{j.task}</td>
                    <td>{j.user || "—"}</td>
                    <td className="nowrap">{when(j.created_at)}</td>
                    <td className="nowrap">{dur(j) || "—"}</td>
                    <td><button className="small" aria-label={`Open ${j.label}`} onClick={(e) => { e.stopPropagation(); onSelect(j.id); }}>Open</button></td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          ) : <div className="muted">{loaded ? "No jobs yet: start one on the Run tab." : listError ? "" : "Loading..."}</div>}
        </>
      ) : (
        <>
          <button onClick={() => onSelect(null)}>← All jobs</button>
          {job ? (
          <>
            <div className="row">
              <h2 className="grow plain">{job.label} <span className={`status ${job.status}`}>{job.status}</span></h2>
              {(() => {
                const mine = me.canManage(job.user, owner);
                const why = !me.user ? "log in to manage jobs" : `only ${job.user ?? "the owner"}, the project owner or an admin`;
                return <>
                  {running && <button disabled={!mine} title={mine ? undefined : why} onClick={() => api.cancelJob(job.id).catch((e) => setError(e.message))}>Cancel</button>}
                  {job.status === "done" && <button className="primary" onClick={onOpenResults}>Open results</button>}
                  {me.user && <button onClick={() => rename(job)}>Rename</button>}
                  {!running && <button disabled={!mine} title={mine ? "delete the results and run again with the same settings" : why} onClick={() => rerun(job)}>Re-run</button>}
                  {!running && <button className="danger" disabled={!mine} title={mine ? "delete the job and all its results" : why} onClick={() => remove(job)}>Delete</button>}
                </>;
              })()}
            </div>
            {error && <div className="error">{error}</div>}
            <div className="small muted">
              {job.user && <>started by <b>{job.user}</b> | </>}
              step {Math.min(job.step + 1, job.commands.length)} of {job.commands.length}
              {job.error && <span className="error"> | {job.error}</span>}
              {" | "}<span className="mono">{job.run_dir}</span>
            </div>
            {progress.read && <JobProgress job={job} progress={progress.progress} now={Date.now() / 1000} />}
            <details>
              <summary className="small">Commands</summary>
              <pre className="log small">{job.commands.map((c) => c.argv.join(" ")).join("\n")}</pre>
            </details>
            {(logInfo.skipped > 0 || logInfo.cut) && (
              <div className="small muted">
                {logInfo.skipped > 0 ? `The log is long: its first ${kb(logInfo.skipped)} are not shown` : "The log is long: its beginning is not shown"}
                {logInfo.skipped > 0 && logInfo.cut && ", nor the oldest lines below"}.{" "}
                <a href={api.fileUrl(project, `runs/${job.run_dir.split("/").pop()}/job.log`, true)}>Download the whole log</a>
              </div>
            )}
            {logInfo.error && <div className="error small">The log could not be read ({logInfo.error}); trying again...</div>}
            <pre ref={pre} className="log">{log || (logInfo.error ? "" : !logInfo.read ? "Reading the log..."
              : running ? "Waiting for output..." : "(no output)")}</pre>
          </>
          ) : <div className="muted">{loaded ? "This job is no longer available." : "Loading job..."}</div>}
        </>
      )}
    </div>
  );
});
