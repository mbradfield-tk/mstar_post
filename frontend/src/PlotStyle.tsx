import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { Project } from "./api";
import { caseName } from "./api";
import { BAR, BAR_PCT, DEFAULT_PALETTE, inkColor, PALETTES, paletteColors } from "./palette";
import { ThemeContext } from "./theme";

const FONTS = ["Open Sans, sans-serif", "Arial, sans-serif", "Helvetica, sans-serif",
               "Times New Roman, serif", "Courier New, monospace"];

// what the user sets (saved per project)
export type StyleOptions = {
  plotTheme: "app" | "dark" | "light";
  font: string; fontSize: number; titleSize: number; tickSize: number;
  xTickAngle: "auto" | number; yTickAngle: "auto" | number;
  legend: "top" | "right" | "bottom" | "hidden"; grid: boolean;
  palette: string; caseColors: Record<string, string>; barsByCase: boolean;
  barColor: string; pctColor: string; lineWidth: number; markerSize: number;
  heightScale: number; exportScale: number;
  v: number;
};
// what the plots get: the options plus what follows from the theme and the case selection.
// dark = the plot background is dark, ink = the strongest colour against it,
// order = colour slot of each case: the selected cases first, so they get the strongest colours, with the
// reference case on the second slot (ink: black / white), so the cases compared with it start at brand red
export type PlotStyle = StyleOptions & { dark: boolean; ink: string; order: Record<string, number> };

const STYLE_V = 3;
export const DEFAULT_STYLE: StyleOptions = {
  plotTheme: "app",
  font: FONTS[0], fontSize: 12, titleSize: 13, tickSize: 11, xTickAngle: "auto", yTickAngle: "auto",
  legend: "top", grid: true, palette: DEFAULT_PALETTE, caseColors: {}, barsByCase: false,
  barColor: BAR, pctColor: BAR_PCT, lineWidth: 1.3, markerSize: 10,
  heightScale: 1, exportScale: 2,
  v: STYLE_V,
};
// colours of a style saved before the corporate palette became the default (v < 3): they go back to
// the defaults once, also a palette or per-case colours chosen then; choices made afterwards are kept
const COLOR_KEYS = ["palette", "caseColors", "barColor", "pctColor"];

const optionsOf = (s: StyleOptions): StyleOptions =>
  Object.fromEntries(Object.keys(DEFAULT_STYLE).map((k) => [k, s[k as keyof StyleOptions]])) as StyleOptions;

function loadOptions(key: string): StyleOptions {
  try {
    const saved = JSON.parse(localStorage.getItem(key) ?? "{}");
    if (saved.v !== STYLE_V) for (const k of COLOR_KEYS) delete saved[k];
    return optionsOf({ ...DEFAULT_STYLE, ...saved, v: STYLE_V });
  } catch { return DEFAULT_STYLE; }
}

export function usePlotStyle(project: Project, refCase?: string | null): [PlotStyle, (s: StyleOptions) => void] {
  const key = `mstar_post.plotstyle.${project.id}`;
  const [options, setOptions] = useState<StyleOptions>(() => loadOptions(key));
  const loadedFor = useRef(key);  // the initial state already is the saved style: reload only for another project
  useEffect(() => { if (loadedFor.current !== key) { loadedFor.current = key; setOptions(loadOptions(key)); } }, [key]);
  useEffect(() => localStorage.setItem(key, JSON.stringify(options)), [key, options]);
  const appTheme = useContext(ThemeContext);
  const dark = (options.plotTheme === "app" ? appTheme : options.plotTheme) === "dark";
  const selKey = project.cases.map((c) => `${c.included ? 1 : 0}${c.id}`).join("|");
  const order = useMemo(() => {
    const sel = project.cases.filter((c) => c.included);
    const list = (sel.length ? [...sel, ...project.cases.filter((c) => !c.included)] : project.cases).map((c) => c.id);
    const n = sel.length || list.length, at = refCase ? list.indexOf(refCase) : -1;
    if (at >= 0 && at < n && n > 1) { list.splice(at, 1); list.splice(1, 0, refCase!); }
    return Object.fromEntries(list.map((id, i) => [id, i]));
  }, [selKey, refCase]); // eslint-disable-line react-hooks/exhaustive-deps
  const style = useMemo(() => ({ ...options, dark, ink: inkColor(dark), order }), [options, dark, order]);
  const setStyle = useCallback((s: StyleOptions) => setOptions(optionsOf(s)), []);
  return [style, setStyle];
}

// Color of a case: user override, else the palette entry of its slot.
export const caseColor = (s: PlotStyle, id: string) => {
  const pal = paletteColors(s.palette, s.dark);
  return s.caseColors[id] || pal[(s.order[id] ?? 0) % pal.length];
};

// Layout overrides from the style; axis keys get fonts, grid and tick angles merged in.
export function styleLayout(s: StyleOptions, layout: Record<string, unknown>, nLegend = 0): Record<string, unknown> {
  const out: Record<string, unknown> = { ...layout, font: { family: s.font, size: s.fontSize } };
  const keys = Object.keys(layout).filter((k) => /^[xy]axis\d*$/.test(k));
  for (const k of new Set([...keys, "xaxis", "yaxis"])) {
    const ax = (layout[k] ?? {}) as Record<string, unknown>;
    const title = ax.title as { text?: string; font?: object } | undefined;
    const angle = k.startsWith("x") ? s.xTickAngle : s.yTickAngle;
    out[k] = {
      ...ax, automargin: true, showgrid: s.grid, tickfont: { size: s.tickSize },
      ...(angle !== "auto" && { tickangle: angle }),
      ...(title && { title: { ...title, font: { ...(title.font ?? {}), size: s.fontSize } } }),
    };
  }
  // title at the top of the figure, a top legend between it and the plot area; a long
  // horizontal legend wraps, so reserve a line per ~4 entries (Plotly cannot report its height)
  const t = layout.title as { text?: string; font?: object } | undefined;
  const titleH = t?.text ? Math.round(s.titleSize * 1.5) + 8 : 0;
  const showLegend = layout.showlegend === undefined ? s.legend !== "hidden" : layout.showlegend !== false && s.legend !== "hidden";
  const legendLines = showLegend && s.legend === "top" ? Math.max(1, Math.ceil(nLegend / 4)) : 0;
  const legendH = legendLines ? legendLines * Math.round(s.fontSize * 1.6) + 12 : 10;
  if (t) out.title = { ...t, font: { ...(t.font ?? {}), size: s.titleSize },
                       yref: "container", y: 1, yanchor: "top", pad: { t: 8 } };
  const margin = (layout.margin ?? {}) as Record<string, unknown>;
  out.margin = { ...margin, t: Math.max(titleH + legendH, 20) };
  out.showlegend = showLegend;
  const base = (layout.legend ?? {}) as Record<string, unknown>;
  if (s.legend === "right") out.legend = { ...base, orientation: "v", x: 1.02, y: 1, xanchor: "left", yanchor: "top" };
  else if (s.legend === "bottom") out.legend = { ...base, orientation: "h", x: 0, y: -0.2, yanchor: "top" };
  else out.legend = { ...base, orientation: "h", x: 0, y: 1.02, xanchor: "left", yanchor: "bottom" };
  return out;
}

const ANGLES = ["auto", 0, -30, -45, -60, -90] as const;

// A number of the style: what is typed stays in the box (also while it is not yet a valid value,
// e.g. "2" on the way to "20"); the style changes with every valid value and the box shows the
// applied value again when it loses the focus.
function NumField({ label, value, min, max, step, onChange }: {
  label: string; value: number; min: number; max: number; step: number; onChange: (v: number) => void;
}) {
  const [text, setText] = useState<string | null>(null);
  const bad = text !== null && !(text.trim() !== "" && Number(text) >= min && Number(text) <= max);
  return (
    <label title={`${min} to ${max}`}>{label} <input type="number" className="short" min={min} max={max} step={step}
      value={text ?? value} style={bad ? { outline: "1px solid var(--bad)" } : undefined}
      onBlur={() => setText(null)}
      onChange={(e) => {
        setText(e.target.value);
        const v = Number(e.target.value);
        if (e.target.value.trim() !== "" && Number.isFinite(v) && v >= min && v <= max) onChange(v);
      }} /></label>
  );
}

export function PlotStyleEditor({ style, setStyle, project, caseIds }: {
  style: PlotStyle; setStyle: (s: StyleOptions) => void; project: Project; caseIds: string[];
}) {
  const set = (p: Partial<StyleOptions>) => setStyle({ ...style, ...p });
  const num = (k: keyof StyleOptions, label: string, min: number, max: number, step = 1) => (
    <NumField label={label} value={style[k] as number} min={min} max={max} step={step}
              onChange={(v) => set({ [k]: v } as Partial<StyleOptions>)} />
  );
  const angle = (k: "xTickAngle" | "yTickAngle", label: string) => (
    <label>{label} <select value={String(style[k])}
      onChange={(e) => set({ [k]: e.target.value === "auto" ? "auto" : Number(e.target.value) })}>
      {ANGLES.map((a) => <option key={a} value={String(a)}>{a === "auto" ? "auto" : `${a}\u00b0`}</option>)}
    </select></label>
  );
  const changed = JSON.stringify(optionsOf(style)) !== JSON.stringify(DEFAULT_STYLE);
  const group = (title: string, children: React.ReactNode, hint?: string) => (
    <fieldset className="style-group" title={hint}><legend>{title}</legend>{children}</fieldset>
  );
  return (
    <details className="plotstyle">
      <summary className="small">Plot style{changed && <span className="muted"> (customised)</span>}</summary>
      <div className="style-grid">
        {group("Appearance", <>
          <label title="light gives white figures for reports (also in the PNG/SVG export)">Background <select value={style.plotTheme}
            onChange={(e) => set({ plotTheme: e.target.value as StyleOptions["plotTheme"] })}>
            <option value="app">as app theme</option><option value="dark">dark</option>
            <option value="light">light (reports)</option></select></label>
          <label>Font <select value={style.font} onChange={(e) => set({ font: e.target.value })}>
            {FONTS.map((f) => <option key={f} value={f}>{f.split(",")[0]}</option>)}</select></label>
          <label><input type="checkbox" checked={style.grid} onChange={(e) => set({ grid: e.target.checked })} /> grid lines</label>
        </>)}
        {group("Text sizes", <>
          {num("titleSize", "Title", 6, 40)}
          {num("fontSize", "Labels", 6, 40)}
          {num("tickSize", "Ticks", 6, 40)}
        </>, "font sizes in px")}
        {group("Axes & legend", <>
          {angle("xTickAngle", "x ticks")}
          {angle("yTickAngle", "y ticks")}
          <label>Legend <select value={style.legend} onChange={(e) => set({ legend: e.target.value as StyleOptions["legend"] })}>
            {["top", "right", "bottom", "hidden"].map((l) => <option key={l}>{l}</option>)}</select></label>
        </>)}
        {group("Lines & bars", <>
          {num("lineWidth", "Line width", 0.5, 8, 0.1)}
          {num("markerSize", "Marker size", 2, 30)}
          <label>Bar <input type="color" value={style.barColor} onChange={(e) => set({ barColor: e.target.value })} /></label>
          <label>% bar <input type="color" value={style.pctColor} onChange={(e) => set({ pctColor: e.target.value })} /></label>
          <label title="color each case's bar with its case color instead of one bar color"><input type="checkbox" checked={style.barsByCase} onChange={(e) => set({ barsByCase: e.target.checked })} /> bars by case color</label>
        </>)}
        {group("Size & export", <>
          {num("heightScale", "Height x", 0.4, 4, 0.1)}
          {num("exportScale", "PNG scale", 1, 6)}
          <button onClick={() => setStyle(DEFAULT_STYLE)} disabled={!changed}>Reset style</button>
        </>, "figure height factor and resolution of the PNG download")}
      </div>
      <fieldset className="style-group wide">
        <legend>Case colors</legend>
        <div className="row small">
          <label>Palette <select value={style.palette} onChange={(e) => set({ palette: e.target.value })}>
            {Object.keys(PALETTES).map((p) => <option key={p}>{p}</option>)}</select></label>
          {Object.keys(style.caseColors).length > 0 && <button onClick={() => set({ caseColors: {} })}>Use palette for all</button>}
          <span className="muted">click a swatch to override one case; the same colors are used in every plot mode</span>
        </div>
        <div className="small muted">Colors go to the selected cases in their order in the project, strongest contrast first (the reference case takes the second one), and repeat after {paletteColors(style.palette, style.dark).length}.
          {style.palette === DEFAULT_PALETTE && " Takeda: the corporate palette (red, neutrals, blue-greys), in dark shades on light plots and light tints on dark plots; the reference case is black / white."}</div>
        <div className="swatches">
          {[...caseIds].sort((a, b) => (style.order[a] ?? 0) - (style.order[b] ?? 0)).map((id) => (
            <label key={id} className={`swatch-chip${style.caseColors[id] ? " custom" : ""}`} title={`${id}${style.caseColors[id] ? " (custom color)" : ""}`}>
              <input type="color" value={caseColor(style, id).toLowerCase()}
                onChange={(e) => set({ caseColors: { ...style.caseColors, [id]: e.target.value } })} />
              <span>{caseName(project, id)}</span>
            </label>
          ))}
        </div>
      </fieldset>
    </details>
  );
}
