// Plot colours. "Takeda" is the corporate palette (Takeda Red, Dark Red, Charcoal, Warm Gray, Slate Blue,
// Blue Gray, Light Blue Gray, Very Light Blue, White and their tints and shades); every colour below is
// one of its entries. The palette has only three hue groups (reds, neutrals, blue-greys), so contrast
// comes from lightness as much as from hue and depends on the plot background: each slot is one colour
// family, a dark shade on light plots and a light tint on dark plots. Slots are ordered so that the
// first n are as far apart as possible (OKLab distance to each other and to the background, at least
// 3:1 luminance contrast against it; brand red 2.95:1 on the dark background). The first four are
// clearly apart (distance >= 19), the last four are closer (8 to 14). The reference case of a
// comparison takes the second slot (ink), so the cases compared with it start at brand red.
export type Bg = "light" | "dark";

const TAKEDA: Record<Bg, string[]> = {
  //      red        ink        blue-grey  red 2      blue 2     red 3      warm grey  dark red
  light: ["#E1242A", "#1A1C20", "#5B8595", "#731013", "#2E424B", "#AC181C", "#95918F", "#440B0B"],
  dark:  ["#E1242A", "#FFFFFF", "#5B8595", "#F3A7AA", "#A2BCC6", "#F9D3D4", "#95918F", "#EC8585"],
};

export const DEFAULT_PALETTE = "Takeda";
export const PALETTES: Record<string, string[] | Record<Bg, string[]>> = {
  [DEFAULT_PALETTE]: TAKEDA,
  "Plotly": ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd",
             "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#17becf"],
  "Okabe-Ito (colorblind)": ["#E69F00", "#56B4E9", "#009E73", "#F0E442", "#0072B2",
                             "#D55E00", "#CC79A7", "#000000"],
  "Tableau 10": ["#4E79A7", "#F28E2B", "#E15759", "#76B7B2", "#59A14F",
                 "#EDC948", "#B07AA1", "#FF9DA7", "#9C755F", "#BAB0AC"],
  "Dark2": ["#1b9e77", "#d95f02", "#7570b3", "#e7298a", "#66a61e", "#e6ab02", "#a6761d", "#666666"],
  "Greys": ["#000000", "#555555", "#888888", "#bbbbbb"],
};

/** The colours of a palette for a light or dark plot background (unknown name: the default palette). */
export function paletteColors(name: string | undefined, dark: boolean): string[] {
  const p = PALETTES[name ?? DEFAULT_PALETTE] ?? TAKEDA;
  return Array.isArray(p) ? p : p[dark ? "dark" : "light"];
}

/** Outlines and reference lines: the strongest contrast against the plot background. */
export const inkColor = (dark: boolean) => (dark ? "#FFFFFF" : "#1A1C20");
/** Guide lines and de-emphasised points: readable on both backgrounds (3.5:1 and 3.9:1). */
export const NEUTRAL = "#808080";
/** One bar colour and its companion (% difference bars); also above / below the reference. */
export const BAR = "#E1242A", BAR_PCT = "#5B8595";
/** Shaded time windows (Slate Blue). */
export const BAND = "rgba(147,157,183,0.2)";
/** Diverging scale around zero: below = slate blue, above = red. */
export const DIVERGING: [number, string][] = [[0, "#424B63"], [0.25, "#939DB7"], [0.5, "#FFFFFF"], [0.75, "#ED7C7F"], [1, "#AC181C"]];

/** "#RRGGBB" as "r,g,b" for rgba(). */
export const rgbOf = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)).join(",");
