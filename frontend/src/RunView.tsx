import { useEffect, useMemo, useRef, useState } from "react";
import { api, cachedRuns, cachedTasks, caseName, RUNS_CHANGED, type Job, type Param, type Project, type TaskDef } from "./api";
import { useDialog } from "./Dialog";
import PimcBatch, { type CleanupMode, type PimcSelection } from "./PimcRun";
import ReactorAssign, { useReactors } from "./ReactorAssign";
import { useUser } from "./user";
import { usePageVisible } from "./visible";

type Values = Record<string, unknown>;

const initial = (t: TaskDef): Values =>
  Object.fromEntries(t.params.map((p) => [p.name, p.type === "list" && Array.isArray(p.default)
    ? (p.default as string[]).join(" ") : p.default ?? ""]));

// parameters of a one-job-per-case calculation that its batch panel sets (not shown as plain fields)
const BATCH_FIELDS = new Set(["folder", "time"]);
const gbText = (bytes: number) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1e6))} MB`);

export default function RunView({ project, onSubmitted, onProject }: {
  project: Project;
  onSubmitted: (j: Job) => void;
  onProject?: (p: Project) => void;
}) {
  const [tasks, setTasks] = useState<TaskDef[]>([]);
  const [sel, setSel] = useState<string>("stats_summary");
  const [showList, setShowList] = useState(true);
  const [values, setValues] = useState<Values>({});
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const task = tasks.find((t) => t.id === sel);
  const included = project.cases.filter((c) => c.included);
  const me = useUser();
  const ui = useDialog();
  // a calculation that runs one job per case on a batch folder (PIMC Workflow): its cases come from the batch panel
  const batch = !!task?.job_per_case;
  const [pimc, setPimc] = useState<PimcSelection | null>(null);
  // has the base summary been run on the selected cases yet? (add-ons build on it)
  const [baseDone, setBaseDone] = useState<Set<string> | null>(null);
  // The tab stays mounted while another one is shown: an observer on its own box tells when it is
  // shown again (no prop from the app needed), and the list of finished base runs is read again then.
  const root = useRef<HTMLDivElement>(null);
  const [shown, setShown] = useState(true);
  useEffect(() => {
    const el = root.current;
    if (!el) return;
    const io = new IntersectionObserver((es) => setShown(es[es.length - 1].isIntersecting));
    io.observe(el);
    return () => io.disconnect();
  }, []);
  // on screen and in a foreground browser tab; the shared run list is read again when the tab is
  // shown and when a job of the project changes (RUNS_CHANGED from the jobs store), so a base
  // summary that finishes takes the hint away without leaving the tab and nothing is polled
  const live = usePageVisible() && shown;
  const [runsRev, setRunsRev] = useState(0);
  useEffect(() => {
    if (!live) return;
    const on = (e: Event) => { const d = (e as CustomEvent).detail; if (d === null || d === project.id) setRunsRev((r) => r + 1); };
    window.addEventListener(RUNS_CHANGED, on);
    return () => window.removeEventListener(RUNS_CHANGED, on);
  }, [project.id, live]);
  useEffect(() => {
    if (!live) return;
    let alive = true;
    cachedRuns(project.id).then((rs) => {
      if (!alive) return;
      const ids = rs.filter((r) => r.task === "stats_summary" && r.status === "done")
        .flatMap((r) => (Array.isArray(r.params?.cases) ? (r.params.cases as string[]) : []));
      setBaseDone((old) => (old && old.size === new Set(ids).size && ids.every((id) => old.has(id)) ? old : new Set(ids)));
    }).catch(() => undefined);
    return () => { alive = false; };
  }, [project.id, live, runsRev]);
  const missingBase = baseDone ? included.filter((c) => !baseDone.has(c.id)) : [];
  // every case a calculation runs on needs its reactor named first (the server refuses the run otherwise)
  const reactors = useReactors();
  const runCases = batch ? project.cases.filter((c) => pimc?.cases.includes(c.id)) : included;
  const unnamed = reactors?.required === false ? [] : runCases.filter((c) => !c.reactor);
  const unnamedNote = unnamed.length ? `name the reactor of ${unnamed.length === 1 ? "one case" : `${unnamed.length} cases`} first (Reactors, above)` : undefined;

  useEffect(() => { cachedTasks().then(setTasks).catch((e) => setError(e.message)); }, []);
  useEffect(() => { if (task) setValues(initial(task)); }, [task]);

  // selected cases the task cannot run on (their setting is known and differs); unknown = not flagged
  const req = task?.requires;
  const unmet = req ? included.filter((c) => {
    const v = c.info?.settings?.[req.setting];
    return v !== undefined && v !== null && v !== req.value;
  }) : [];
  const noneFit = !!req && included.length > 0 && unmet.length === included.length;

  const groups = useMemo(() => {
    const g = new Map<string, Param[]>();
    task?.params.forEach((p) => {
      if (task.job_per_case && BATCH_FIELDS.has(p.name)) return;
      g.set(p.group, [...(g.get(p.group) ?? []), p]);
    });
    return g;
  }, [task]);

  const submit = async () => {
    if (!task) return;
    if (batch) {
      if (!pimc || pimc.blocked || !pimc.cases.length) return;
      const c = pimc.cleanup;
      // deleting simulation output cannot be undone: say exactly what goes before anything is started
      if (c.files > 0 && !await ui.confirm({
        title: "Delete M-Star output after the workflow?", ok: `Run and delete ${gbText(c.bytes)}`, danger: true,
        body: <>
          <p>When the workflow of a case has succeeded, <b>{c.files.toLocaleString("en-US")} .vti files ({gbText(c.bytes)})</b> are
            deleted from {c.cases.length === 1 ? "its case folder" : `${c.cases.length} case folders`}. This cannot be undone.</p>
          <table className="grid narrow"><tbody>{c.cases.map((k) => (
            <tr key={k.id}><td>{k.name}</td><td className="num">{k.cleanup![values.cleanup as "volume" | "all"].files.toLocaleString("en-US")} files</td>
              <td className="num">{gbText(k.cleanup![values.cleanup as "volume" | "all"].bytes)}</td></tr>))}</tbody></table>
          <p className="small muted">Kept: the Volume frame of the chosen time point, all surfaces (.vtp), the Stats and input files.
            {values.cleanup === "all" ? " Slices and other .vti output of these cases can no longer be shown in the Viewer." : ""}
            {c.skipped.length > 0 ? ` ${c.skipped.length === 1 ? "One case is" : `${c.skipped.length} cases are`} left alone because the solver is still running.` : ""}
            {" "}Choose "Keep everything" under Clean-up to run without deleting.</p>
        </> })) return;
    }
    setBusy(true);
    setError(null);
    try {
      onSubmitted(await api.run(project.id, task.id, batch ? { ...values, folder: pimc!.plan?.folder ?? values.folder } : values,
                                batch ? pimc!.cases : undefined, name.trim() || undefined));
      setName("");
    } catch (e) { setError((e as Error).message); }
    setBusy(false);
  };

  const openTask = (id: string) => {
    setSel(id);
    setShowList(false);
  };

  return (
    <div className="panel" ref={root}>
      {ui.dialog}
      {showList ? (
        <>
          <h2>Calculations</h2>
          <RunScope project={project} included={included} />
          {included.length > 0 && <ReactorAssign project={project} cases={included} list={reactors} onProject={onProject} />}
          {error && <div className="error">{error}</div>}
          {!tasks.length && !error && <div className="muted">Loading...</div>}
          {tasks.length > 0 && <div className="tablewrap">
            <table className="grid project-table">
              <thead><tr><th>Calculation</th><th>Type</th><th>Description</th><th /></tr></thead>
              <tbody>
                {([["base", "Base", "run on every simulation first"], ["addon", "Add-on", "extra physics on top of the base summary"]] as const).map(([g, title, hint]) => {
                  const ts = tasks.filter((t) => (t.group ?? "addon") === g);
                  if (!ts.length) return null;
                  return [
                    ...ts.map((t) => (
                      <tr key={t.id} className="clickable" onClick={() => openTask(t.id)}>
                        <td><b>{t.label}</b></td>
                        <td title={hint}>{title}</td>
                        <td className="muted">{t.description.split(/(?<=\.)\s/)[0]}</td>
                        <td><button className="small" aria-label={`Open ${t.label}`}
                                    onClick={(e) => { e.stopPropagation(); openTask(t.id); }}>Open</button></td>
                      </tr>
                    )),
                    ...(g === "addon" ? [<tr key="planned">
                      <td><b>kLa from scalar dissolution</b></td><td title={hint}>{title}</td>
                      <td className="muted">planned</td><td />
                    </tr>] : []),
                  ];
                })}
              </tbody>
            </table>
          </div>}
        </>
      ) : (
        <>
          <button onClick={() => { setShowList(true); setError(null); }}>← All calculations</button>
        {task && (
          <>
            <h2>{task.label} <span className="tag">{(task.group ?? "addon") === "base" ? "base" : "add-on"}</span></h2>
            {batch ? (
              <PimcBatch project={project} live={live && !showList} canEdit={!!me.user} onProject={onProject}
                         time={values.time === "" || values.time === null || values.time === undefined ? null : Number(values.time)}
                         cleanup={(values.cleanup as CleanupMode) || "none"}
                         onTime={(t) => setValues((v) => ({ ...v, time: t ?? "" }))}
                         onFolder={(f) => setValues((v) => (v.folder === f ? v : { ...v, folder: f }))}
                         onChange={setPimc} />
            ) : <RunScope project={project} included={included} />}
            {runCases.length > 0 && <ReactorAssign project={project} cases={runCases} list={reactors} onProject={onProject}
                                                   what={batch ? "the jobs run" : "this calculation runs"} />}
            <p className="muted">{task.description}</p>
            {!batch && (task.group ?? "addon") !== "base" && missingBase.length > 0 && (
              <div className="note small" title={missingBase.map((c) => c.id).join("\n")}>
                The base <b>M-Star Stats summary</b> has not been run yet for {missingBase.length === included.length ? "the selected cases" : `${missingBase.length} of the selected cases`}.
                Add-ons work on their own, but the Results comparisons are most useful with the base summary present.
                {" "}<a onClick={() => setSel("stats_summary")}>Run it first</a>
              </div>
            )}
            {req && unmet.length > 0 && (
              <div className={noneFit ? "error" : "note small"}
                   title={unmet.map((c) => `${c.id}: ${String(c.info?.settings?.[req.setting])}`).join("\n")}>
                This calculation needs {req.what}. {noneFit ? "None of the selected cases uses it"
                  : `${unmet.length} of the ${included.length} selected cases ${unmet.length === 1 ? "does" : "do"} not use it and will be reported as failed; the others run`}
                {" "}(<span className="mono">{unmet.slice(0, 3).map((c) => c.id).join(", ")}{unmet.length > 3 ? ", ..." : ""}</span>).
                The <b>Fluid model</b> column of the Cases tab shows the model of each case.
              </div>
            )}
            {!!task.presets.length && (
              <div className="row">
                <span className="muted">Presets:</span>
                {task.presets.map((p) => (
                  <button key={p.label} title={Object.entries(p.params).map(([k, v]) => `${k} = ${JSON.stringify(v)}`).join("\n") || "defaults"}
                          onClick={() => setValues({ ...initial(task), ...p.params })}>{p.label}</button>
                ))}
              </div>
            )}
            {[...groups].map(([g, ps]) => (
              <fieldset key={g}>
                {g && <legend>{g}</legend>}
                <div className="form">
                  {ps.map((p) => <Field key={p.name} p={p} value={values[p.name]}
                                        onChange={(v) => setValues({ ...values, [p.name]: v })} />)}
                </div>
              </fieldset>
            ))}
            {error && <div className="error">{error}</div>}
            <div className="row">
              <label>Job name <input className="wide" value={name} onChange={(e) => setName(e.target.value)}
                placeholder={batch ? `default: ${task.label}; every job is named "<name>: <case>"` : "default: task + options + case count"} /></label>
            </div>
            {batch ? (
              <button className="primary big" disabled={busy || !me.user || !pimc || !!pimc.blocked || !pimc.cases.length || unnamed.length > 0} onClick={submit}
                      title={!me.user ? "log in to run calculations" : pimc?.blocked ?? unnamedNote}>
                {busy ? "Submitting..." : `Run ${pimc?.cases.length ?? 0} ${pimc?.cases.length === 1 ? "job" : "jobs"} (one per case)`}
              </button>
            ) : (
            <button className="primary big" disabled={busy || !included.length || !me.user || noneFit || unnamed.length > 0} onClick={submit}
                    title={!me.user ? "log in to run calculations" : !included.length ? "include at least one case on the Cases tab"
                      : noneFit ? `none of the selected cases uses ${req?.what}` : unnamedNote}>
              {busy ? "Submitting..." : `Run on ${included.length} ${included.length === 1 ? "case" : "cases"}`}
            </button>
            )}
            {me.user && unnamedNote && <span className="small reactor-needed">To run, {unnamedNote}.</span>}
            {batch ? <span className="small muted">{pimc?.blocked ? pimc.blocked : "The jobs run side by side on the server and keep running when this page is closed; the Jobs tab shows their progress."}</span>
              : task.per_case && <span className="small muted">Cases run one after another.</span>}
            <div className="small muted run-output-note">{batch && values.cleanup !== "none"
              ? "Results go to the project folder. In the case folders nothing is written; the clean-up deletes .vti files there as listed above."
              : "Outputs go to the project folder; case folders are only read."}
              {me.user ? <> The job runs as and is recorded for <b>{me.user}</b>.</> : <> <b>Guests cannot start jobs:</b> log in with your server account (header).</>}</div>
          </>
        )}
        </>
      )}
    </div>
  );
}

function RunScope({ project, included }: { project: Project; included: Project["cases"] }) {
  const visible = included.slice(0, 6);
  const remaining = included.slice(6);
  const caseChips = (cases: Project["cases"]) => cases.map((c) => (
    <span key={c.id} className="chip" title={c.id}>{caseName(project, c.id)}</span>
  ));
  return (
    <section className={`run-scope${included.length ? "" : " empty"}`} aria-live="polite">
      <div className="run-scope-head">
        <b>Cases calculations will run on</b>
        <span className="run-scope-count">{included.length} selected</span>
      </div>
      {included.length ? (
        <>
          <div className="chips" aria-label="Selected cases">{caseChips(visible)}</div>
          {remaining.length > 0 && (
            <details className="run-scope-more">
              <summary>Show remaining {remaining.length} selected cases</summary>
              <div className="chips">{caseChips(remaining)}</div>
            </details>
          )}
          {project.ref_case && (
            <div className="small run-scope-ref">Reference case for comparisons: <span className="mono">{caseName(project, project.ref_case)}</span></div>
          )}
        </>
      ) : (
        <div>No cases are selected. Select cases on the Cases tab before running a calculation.</div>
      )}
    </section>
  );
}

function Field({ p, value, onChange }: { p: Param; value: unknown; onChange: (v: unknown) => void }) {
  const input = (() => {
    switch (p.type) {
      case "bool":
        return <input type="checkbox" checked={!!value} onChange={(e) => onChange(e.target.checked)} />;
      case "select":
        return (
          <select value={String(value ?? "")} onChange={(e) => onChange(e.target.value)}>
            {p.options?.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        );
      case "number": case "integer":
        return <input type="number" step="any" value={value === null || value === undefined ? "" : String(value)}
                      placeholder={p.required ? "required" : "auto"} onChange={(e) => onChange(e.target.value)} />;
      default:
        return <input className="wide" value={String(value ?? "")} onChange={(e) => onChange(e.target.value)}
                      placeholder={p.type === "list" ? "space-separated" : ""} />;
    }
  })();
  return (
    <label className="field">
      <span>{p.label}</span>
      {input}
      {p.help && <span className="small muted">{p.help}</span>}
    </label>
  );
}
