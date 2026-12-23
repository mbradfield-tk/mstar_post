import { useEffect, useState } from "react";
import { api, cachedReactors, caseName, type CaseReactor, type Project, type ProjectCase, type Reactor, type ReactorList } from "./api";
import { useUser } from "./user";

// The reactor list of the Mixing Lab app (read once a user is logged in; guests only see the names given)
// and whether a calculation needs every case to have a reactor.
export function useReactors(): ReactorList | null {
  const me = useUser();
  const [list, setList] = useState<ReactorList | null>(null);
  useEffect(() => {
    if (!me.user) { setList(null); return; }
    let live = true;
    cachedReactors().then((l) => live && setList(l))
      .catch((e) => live && setList({ reactors: [], source: "", error: (e as Error).message, required: true }));
    return () => { live = false; };
  }, [me.user]);
  return list;
}

const litres = (v: number | null) => (v === null ? "" : `${Number(v.toPrecision(4)).toLocaleString("en-US")} L`);
const about = (r: Reactor) => [r.scale, litres(r.volume_l)].filter(Boolean).join(", ");
const MANUAL = "__manual__";
// what is sent for a choice: a reactor of the list by its id, a name typed in as it is, null = none
const sent = (v: CaseReactor | null) => (v === null ? null : v.id ? { id: v.id } : { name: v.name });

// One reactor: a menu of the Mixing Lab reactors (grouped by owner) with "another reactor" for a name typed in.
// A menu choice is passed on at once; a typed name when the field is left or Enter is pressed, or with
// `live` at every keystroke (a choice that is only applied later by a button).
function ReactorPicker({ value, list, disabled, onChange, label, live }: {
  value: CaseReactor | null;
  list: Reactor[];
  disabled?: boolean;
  onChange: (v: CaseReactor | null) => void;
  label: string;
  live?: boolean;
}) {
  const typed = !!value && !value.id;
  const [manual, setManual] = useState(typed);
  const [text, setText] = useState(typed ? value.name : "");
  // follows the value it is given; while that is empty the user's choice of typing a name stays
  useEffect(() => {
    if (typed) { setManual(true); setText(value.name); } else if (value?.id) { setManual(false); setText(""); }
  }, [value?.id, value?.name]); // eslint-disable-line react-hooks/exhaustive-deps
  const typing = manual || !list.length;  // without the list every name is typed
  const commit = () => {
    const name = text.trim().replace(/\s+/g, " ");
    if (!live && name !== (typed ? value.name : "")) onChange(name ? { name } : null);
  };
  const owners = [...new Set(list.map((r) => r.owner || "Other"))].sort((a, b) => a.localeCompare(b));
  const unlisted = value?.id && !list.some((r) => r.id === value.id) ? value : null;  // chosen before, not in the list now
  return (
    <span className="reactor-pick">
      {list.length > 0 && (
        <select aria-label={label} disabled={disabled} value={typing && !value?.id ? MANUAL : value?.id ?? ""}
                onChange={(e) => {
                  const v = e.target.value;
                  if (v === MANUAL) { setManual(true); if (value?.id) onChange(null); return; }
                  setManual(false);
                  setText("");
                  const r = list.find((x) => x.id === v);
                  onChange(r ? { id: r.id, name: r.name } : null);
                }}>
          <option value="">choose a reactor...</option>
          {unlisted && <option value={unlisted.id ?? ""}>{unlisted.name}</option>}
          {owners.map((o) => (
            <optgroup key={o} label={o}>
              {list.filter((r) => (r.owner || "Other") === o).sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }))
                .map((r) => <option key={r.id} value={r.id}>{r.name}{about(r) ? ` (${about(r)})` : ""}</option>)}
            </optgroup>))}
          <option value={MANUAL}>Another reactor: enter its name...</option>
        </select>)}
      {typing && !value?.id && (
        <input className="reactor-name" aria-label={`${label}: name`} disabled={disabled} value={text} maxLength={80}
               placeholder="reactor name" autoFocus={list.length > 0 && !typed}
               onChange={(e) => { setText(e.target.value); if (live) onChange(e.target.value.trim() ? { name: e.target.value } : null); }}
               onBlur={commit} onKeyDown={(e) => { if (e.key === "Enter") (e.target as HTMLInputElement).blur(); }} />)}
    </span>
  );
}

// The reactor of every case a calculation is about to run on: one reactor for all of them (or for the
// cases ticked, or for those without one) and case by case. A case is asked for once: its reactor is
// kept with the case for later runs and other projects, and is named in the settings table and figures.
export default function ReactorAssign({ project, cases, list, onProject, what = "a calculation runs" }: {
  project: Project;
  cases: ProjectCase[];
  list: ReactorList | null;
  onProject?: (p: Project) => void;
  what?: string;
}) {
  const me = useUser();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [all, setAll] = useState<CaseReactor | null>(null);     // the reactor chosen for several cases, not yet applied
  const [ticked, setTicked] = useState<Set<string>>(new Set());
  const [open, setOpen] = useState<boolean | null>(null);       // null = open while a case has no reactor
  const reactors = list?.reactors ?? [];
  const unnamed = cases.filter((c) => !c.reactor);
  const picked = cases.filter((c) => ticked.has(c.id));
  const canEdit = !!me.user && !!onProject && !busy;
  const shown = open ?? (unnamed.length > 0 || cases.length <= 4);

  const save = async (ids: string[], value: CaseReactor | null) => {
    if (!ids.length) return;
    setBusy(true);
    setError(null);
    try {
      const p = await api.patchProject(project.id, { reactors: Object.fromEntries(ids.map((id) => [id, sent(value)])) });
      onProject?.({ ...p, cases: p.cases.map((c) => ({ ...c, info: project.cases.find((o) => o.id === c.id)?.info })) });
    } catch (e) { setError((e as Error).message); }
    setBusy(false);
  };
  const details = (c: ProjectCase) => {
    const r = c.reactor?.id ? reactors.find((x) => x.id === c.reactor!.id) : undefined;
    if (!c.reactor) return <span className="tag warn">not named yet</span>;
    if (!r) return <span className="muted">{c.reactor.id ? "Mixing Lab reactor" : "name entered by hand"}</span>;
    // a fill volume well outside the working range of the reactor is most likely the wrong reactor
    const fill = c.info?.settings?.["Volume [L]"];
    const over = typeof fill === "number" && ((r.volume_l !== null && fill > 1.1 * r.volume_l)
      || (r.min_volume_l !== null && fill < 0.5 * r.min_volume_l));
    return <span className="muted">{[r.owner, r.location, r.scale, litres(r.volume_l), r.tank_diameter_m !== null ? `T ${Number(r.tank_diameter_m.toPrecision(3))} m` : "", r.impeller].filter(Boolean).join(" \u00b7 ")}
      {over && <span className="reactor-over" title={`the fill volume of the case (input.xml) is outside the working volume of this reactor in the Mixing Lab list${r.min_volume_l !== null ? ` (${litres(r.min_volume_l)} to ${litres(r.volume_l)})` : ""}`}> &middot; the case holds {litres(fill as number)}: check the reactor</span>}</span>;
  };
  const counts = [...cases.reduce((m, c) => (c.reactor ? m.set(c.reactor.name, (m.get(c.reactor.name) ?? 0) + 1) : m), new Map<string, number>())];

  return (
    <section className={`reactors${unnamed.length && list?.required !== false ? " todo" : ""}`}>
      <div className="row">
        <b>Reactors</b>
        <span className={`status ${unnamed.length ? "queued" : "done"}`}>{cases.length - unnamed.length} of {cases.length} named</span>
        <span className="small muted grow">
          {unnamed.length > 0
            ? <>{list?.required === false ? "Name" : `Before ${what}, name`} the reactor each case models: choose it from the Mixing Lab reactors or enter a name. It is asked once per case and kept for later runs.</>
            : <>{counts.map(([n, k]) => (counts.length > 1 || cases.length > 1 ? `${n} (${k})` : n)).join(", ")}{cases.length > 0 && ": named in the settings table and the figures of each run."}</>}
        </span>
        {cases.length > 0 && <button className="small" onClick={() => setOpen(!shown)}>{shown ? "Hide" : unnamed.length ? "Name them" : "Change"}</button>}
      </div>
      {error && <div className="error" onClick={() => setError(null)} title="click to dismiss">{error}</div>}
      {shown && cases.length > 0 && (
        <>
          {me.user && list?.error && <div className="small muted">{list.error}: enter the names by hand.</div>}
          {!me.user && <div className="small muted">Log in to name reactors.</div>}
          {canEdit && cases.length > 1 && (
            <div className="row reactor-all">
              <span>One reactor for several cases</span>
              <ReactorPicker label="Reactor for several cases" value={all} list={reactors} onChange={setAll} live />
              <button disabled={!all} onClick={() => save(cases.map((c) => c.id), all)}
                      title="every case listed here gets this reactor">Use for all {cases.length} cases</button>
              {unnamed.length > 0 && unnamed.length < cases.length && (
                <button disabled={!all} onClick={() => save(unnamed.map((c) => c.id), all)}
                        title="only the cases that have no reactor yet">Use for the {unnamed.length} without one</button>)}
              {picked.length > 0 && (
                <button disabled={!all} onClick={() => save(picked.map((c) => c.id), all).then(() => setTicked(new Set()))}
                        title="only the cases ticked in the list">Use for the {picked.length} ticked</button>)}
            </div>)}
          <div className="tablewrap">
            <table className="grid narrow reactor-table">
              <thead><tr>
                {canEdit && cases.length > 1 && <th title="tick cases to give them one reactor together">
                  <input type="checkbox" aria-label="tick all cases" checked={picked.length === cases.length}
                         onChange={(e) => setTicked(e.target.checked ? new Set(cases.map((c) => c.id)) : new Set())} /></th>}
                <th>case</th><th>reactor</th><th>about the reactor</th>
              </tr></thead>
              <tbody>{cases.map((c) => (
                <tr key={c.id}>
                  {canEdit && cases.length > 1 && <td><input type="checkbox" aria-label={`tick ${c.id}`} checked={ticked.has(c.id)}
                    onChange={(e) => setTicked((s) => { const n = new Set(s); if (e.target.checked) n.add(c.id); else n.delete(c.id); return n; })} /></td>}
                  <td className="mono" title={c.id}>{caseName(project, c.id)}</td>
                  <td>{me.user && onProject
                    ? <ReactorPicker label={`Reactor of ${c.id}`} value={c.reactor ?? null} list={reactors} disabled={busy}
                                     onChange={(v) => save([c.id], v)} />
                    : c.reactor?.name ?? <span className="muted">none</span>}</td>
                  <td className="small">{details(c)}</td>
                </tr>))}</tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}
