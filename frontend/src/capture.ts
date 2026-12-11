import { useEffect, useRef } from "react";

/** A pane's picture for a movie frame (the same composition as its PNG: image, overlays, title,
 *  legend), taken once everything the pane shows has been drawn; null = nothing to show.
 *  height: wanted picture height in pixels (a 3D view renders at a higher pixel ratio for it). */
export type Snap = (opt?: { height?: number }) => Promise<HTMLCanvasElement | null>;

/** Props of a 2D / 3D pane taking part in movies: it registers its Snap under captureKey and its
 *  MP4 button asks the Viewer to record that pane (disabled while a movie is being recorded). */
export type CaptureProps = {
  captureKey?: string;
  onCapture?: (key: string, snap: Snap | null) => void;
  onMovie?: (key: string) => void;
  movieBusy?: boolean;
};

/** Draws still in flight (colouring after an awaited colour table, LIC shading, recolouring of
 *  lines): track() counts one and returns its "done", which may be called more than once (from
 *  the end of the draw and from the effect cleanup that gives it up). */
export function usePending() {
  const n = useRef(0);
  const track = () => {
    n.current++;
    let open = true;
    return () => { if (open) { open = false; n.current--; } };
  };
  return { pending: n, track };
}

const frame = () => new Promise<void>((r) => requestAnimationFrame(() => r()));

/** Resolves once ready() has held for two animation frames in a row (effects of the last render
 *  have run and started their draws); rejects after timeoutMs. */
export async function settle(ready: () => boolean, timeoutMs = 60000): Promise<void> {
  const t0 = performance.now();
  let ok = 0;
  while (ok < 2) {
    if (performance.now() - t0 > timeoutMs) throw new Error("the pane did not finish drawing");
    await frame();
    ok = ready() ? ok + 1 : 0;
  }
}

/** Registers the pane's Snap while it is mounted; snap may change on every render (a ref is kept). */
export function useCapture({ captureKey, onCapture }: CaptureProps, snap: Snap) {
  const ref = useRef(snap);
  ref.current = snap;
  useEffect(() => {
    if (!captureKey || !onCapture) return;
    onCapture(captureKey, (opt) => ref.current(opt));
    return () => onCapture(captureKey, null);
  }, [captureKey, onCapture]);
}
