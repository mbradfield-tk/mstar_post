"""VTK XML (.vti/.vtp) header parsing, plane extraction and mesh export.

Uncompressed raw-appended .vti arrays (M-Star's format) are memory-mapped so a
plane is read without loading the whole file; anything else falls back to a
full VTK read (cached).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import numpy as np

from app import config

_DTYPES = {"Float32": "<f4", "Float64": "<f8", "Int8": "i1", "UInt8": "u1",
           "Int16": "<i2", "UInt16": "<u2", "Int32": "<i4", "UInt32": "<u4",
           "Int64": "<i8", "UInt64": "<u8"}
_UNIT = re.compile(r"[\(\[]([^\)\]]*)[\)\]]\s*$")


def unit_of(name: str) -> str:
    """Unit from a trailing (...) or [...]; dimensionless '-' is made explicit
    (volume fractions m^3/m^3, IDs and codes are labelled as such)."""
    m = _UNIT.search(name)
    u = m.group(1) if m else ""
    if u in ("-", ""):
        low = name.lower()
        if "fraction" in low:
            return "m^3/m^3"
        if re.search(r"\bid\b", low):
            return "id"
        if "type" in low or "condition" in low:
            return "code"
    return u


def _attrs(tag: str) -> dict:
    return dict(re.findall(r'(\w+)="([^"]*)"', tag))


@lru_cache(maxsize=4096)
def _header(path: str, mtime_ns: int, size: int) -> dict:
    with open(path, "rb") as fh:
        head = fh.read(512 * 1024)
    if not head.lstrip().startswith(b"<"):
        return _header_vtk(path)
    i = head.find(b"<AppendedData")
    txt = (head[:i] if i >= 0 else head).decode(errors="replace")
    root = _attrs(re.search(r"<VTKFile[^>]*>", txt).group(0))
    h = {"path": path, "type": root.get("type", ""),
         "compressed": "compressor" in root,
         "header_bytes": 8 if root.get("header_type") == "UInt64" else 4,
         "raw": i >= 0 and b'encoding="raw"' in head[i:i + 100],
         "data_start": head.index(b"_", i) + 1 if i >= 0 else None,
         "time": None, "arrays": [], "size": size}
    m = re.search(r'Name="TIME"[^>]*>\s*([-+0-9.eE]+)', txt)
    if m:
        h["time"] = float(m.group(1))
    m = re.search(r"<ImageData([^>]*)>", txt)
    if m:
        a = _attrs(m.group(1))
        e = [int(v) for v in a["WholeExtent"].split()]
        h["extent"] = e
        h["origin"] = [float(v) for v in a.get("Origin", "0 0 0").split()]
        h["spacing"] = [float(v) for v in a.get("Spacing", "1 1 1").split()]
    m = re.search(r"<Piece([^>]*)>", txt)
    if m:
        a = _attrs(m.group(1))
        for k in ("NumberOfPoints", "NumberOfPolys", "NumberOfCells"):
            if k in a:
                h[k] = int(a[k])
    m = re.search(r"<UnstructuredGrid([^>]*)>", txt)
    if m:
        # M-Star's refined-lattice output: the voxels of one lattice level, with the
        # origin and spacing of that level's grid (see Refined)
        a = _attrs(m.group(1))
        pts = re.search(r"<Points[^>]*>\s*(<DataArray[^>]*>)", txt)
        conn = re.search(r'<DataArray[^>]*Name="connectivity"[^>]*>', txt)
        if "Origin" in a and "Spacing" in a and pts and conn and "NumberOfCells" in h:
            h["ugrid"] = {"origin": [float(v) for v in a["Origin"].split()],
                          "spacing": [float(v) for v in a["Spacing"].split()],
                          "points": _attrs(pts.group(1)), "connectivity": _attrs(conn.group(0))}
    for assoc in ("PointData", "CellData"):
        sec = re.search(rf"<{assoc}[^>]*>(.*?)</{assoc}>", txt, re.S)
        if not sec:
            continue
        for tag in re.findall(r"<DataArray[^>]*>", sec.group(1)):
            a = _attrs(tag)
            h["arrays"].append({
                "name": a.get("Name", ""), "assoc": assoc[:-4].lower(),
                "type": a.get("type", ""), "ncomp": int(a.get("NumberOfComponents", 1)),
                "format": a.get("format", ""), "offset": int(a.get("offset", -1)),
                "unit": unit_of(a.get("Name", ""))})
    return h


def _header_vtk(path: str) -> dict:
    """Header of a non-XML (legacy .vtk) file via a full read."""
    import pyvista as pv
    mesh = pv.read(path)
    h = {"path": path, "type": type(mesh).__name__, "compressed": False, "raw": False,
         "time": None, "arrays": [], "size": Path(path).stat().st_size}
    if isinstance(mesh, pv.ImageData):
        h["type"] = "ImageData"
        d = mesh.dimensions
        h["extent"] = [0, d[0] - 1, 0, d[1] - 1, 0, d[2] - 1]
        h["origin"], h["spacing"] = list(mesh.origin), list(mesh.spacing)
    for assoc, data in (("point", mesh.point_data), ("cell", mesh.cell_data)):
        for n in data.keys():
            arr = np.asarray(data[n])
            h["arrays"].append({"name": n, "assoc": assoc, "type": str(arr.dtype),
                                "ncomp": 1 if arr.ndim == 1 else arr.shape[1],
                                "format": "", "offset": -1, "unit": unit_of(n)})
    return h


def _single_header(path: Path) -> dict:
    st = path.stat()
    return _header(str(path), st.st_mtime_ns, st.st_size)


_BLOCK_DIR = re.compile(r"^block(\d+)$", re.I)


def block_files(path: Path) -> list[Path]:
    """Same-named files of all blockN folders next to path's (multi-GPU solves write one
    block per GPU), block number order; [] for single-block output."""
    m = _BLOCK_DIR.match(path.parent.name)
    if not m:
        return []
    try:
        dirs = [(int(mm.group(1)), e.path) for e in os.scandir(path.parent.parent)
                if e.is_dir() and (mm := _BLOCK_DIR.match(e.name))]
    except OSError:
        return []
    if len(dirs) < 2:
        return []
    files = [Path(d) / path.name for _, d in sorted(dirs)]
    files = [f for f in files if f.is_file()]
    return files if len(files) > 1 else []


@lru_cache(maxsize=1024)
def _merged_header(blocks: tuple[tuple[str, int, int], ...]) -> dict:
    """Header of the union of image-data blocks: global extent from 0, origin of the lowest
    corner; h['blocks'] = [(path, (z, y, x) offset in samples)]."""
    hs = [_header(*b) for b in blocks]
    h0 = hs[0]
    sp = h0["spacing"]
    lo = [min(h["origin"][a] + h["extent"][2 * a] * sp[a] for h in hs) for a in range(3)]
    offs, hi = [], [0, 0, 0]
    for h in hs:
        o = [int(round((h["origin"][a] + h["extent"][2 * a] * sp[a] - lo[a]) / sp[a])) for a in range(3)]
        for a in range(3):
            hi[a] = max(hi[a], o[a] + h["extent"][2 * a + 1] - h["extent"][2 * a])
        offs.append((o[2], o[1], o[0]))
    return {**h0, "extent": [0, hi[0], 0, hi[1], 0, hi[2]], "origin": lo,
            "blocks": [(b[0], off) for b, off in zip(blocks, offs)]}


def header(path: Path) -> dict:
    h = _single_header(path)
    if "ugrid" in h:
        key = []
        for b in block_files(path) or [path]:
            st = b.stat()
            key.append((str(b), st.st_mtime_ns, st.st_size))
        return _refined_header(tuple(key))
    blocks = block_files(path) if "extent" in h else []
    if not blocks:
        return h
    key = []
    for b in blocks:
        st = b.stat()
        key.append((str(b), st.st_mtime_ns, st.st_size))
    return _merged_header(tuple(key))


def grid_dims(h: dict, assoc: str) -> tuple[int, int, int]:
    """(nx, ny, nz) sample counts; a zero-thickness axis of a slice counts as 1."""
    e = h["extent"]
    n = [e[2 * a + 1] - e[2 * a] for a in range(3)]
    return tuple(max(v, 1) if assoc == "cell" else v + 1 for v in n)


def sample_origin(h: dict, assoc: str) -> list[float]:
    """World coordinate of sample (0, 0, 0): cell centres for cell data."""
    e, o, s = h["extent"], h["origin"], h["spacing"]
    return [o[a] + (e[2 * a] + (0.5 if assoc == "cell" and e[2 * a + 1] > e[2 * a] else 0))
            * s[a] for a in range(3)]


def find_array(h: dict, name: str) -> dict:
    for a in h["arrays"]:
        if a["name"] == name:
            return a
    raise KeyError(name)


# ------------------------------------------------------------------ arrays

_full_cache: OrderedDict = OrderedDict()
_FULL_CACHE_BYTES = 3 * 1024 ** 3


def _read_full(path: str, name: str, assoc: str) -> np.ndarray:
    key = (path, Path(path).stat().st_mtime_ns, name)
    hit = _full_cache.get(key)
    if hit is not None:
        _full_cache.move_to_end(key)
        return hit
    import pyvista as pv
    reader = pv.get_reader(path)
    if hasattr(reader, "disable_all_cell_arrays"):
        reader.disable_all_cell_arrays()
        reader.disable_all_point_arrays()
        (reader.enable_cell_array if assoc == "cell" else reader.enable_point_array)(name)
    mesh = reader.read()
    arr = np.asarray((mesh.cell_data if assoc == "cell" else mesh.point_data)[name])
    if arr.nbytes > _FULL_CACHE_BYTES // 2:  # never let one array evict everything else
        return arr
    _full_cache[key] = arr
    while sum(a.nbytes for a in _full_cache.values()) > _FULL_CACHE_BYTES \
            and len(_full_cache) > 1:
        _full_cache.popitem(last=False)
    return arr


def _split_key(key) -> tuple[tuple, tuple]:
    """An index of a (nz, ny, nx[, c]) view as (the three grid indices, the rest)."""
    key = key if isinstance(key, tuple) else (key,)
    if any(k is Ellipsis for k in key):
        i = key.index(Ellipsis)
        key = key[:i] + (slice(None),) * (3 - (len(key) - 1)) + key[i + 1:]
    key = key + (slice(None),) * (3 - len(key))
    return key[:3], key[3:]


class Tiled:
    """Read-only (nz, ny, nx[, c]) view over several blocks; indexing reads only the
    overlapping parts of each block, uncovered samples are NaN (0 for integers)."""

    def __init__(self, parts: list[tuple[tuple[int, int, int], np.ndarray]], dims: tuple[int, int, int]):
        self.parts = parts
        a0 = parts[0][1]
        self.dtype = a0.dtype
        self.shape = tuple(dims) + a0.shape[3:]
        self.ndim = len(self.shape)

    def __len__(self) -> int:
        return self.shape[0]

    def __array__(self, dtype=None, copy=None):
        out = self[:, :, :]
        return out if dtype is None else out.astype(dtype)

    def _empty(self, shape) -> np.ndarray:
        fill = np.nan if np.issubdtype(self.dtype, np.floating) else 0
        return np.full(shape, fill, self.dtype)

    def __getitem__(self, key):
        idx3, tail = _split_key(key)
        if all(isinstance(k, (int, np.integer)) for k in idx3):
            g = [int(k) + (self.shape[d] if k < 0 else 0) for d, k in enumerate(idx3)]
            for off, arr in self.parts:
                loc = [g[d] - off[d] for d in range(3)]
                if all(0 <= loc[d] < arr.shape[d] for d in range(3)):
                    return arr[tuple(loc) + tail]
            return self._empty(self.shape[3:])[tail] if tail else self._empty(())[()]
        if any(isinstance(k, (np.ndarray, list)) for k in idx3):
            gi = np.broadcast_arrays(*[np.asarray(k) for k in idx3])
            out = self._empty(gi[0].shape + self.shape[3:])
            for off, arr in self.parts:
                m = np.ones(gi[0].shape, bool)
                for d in range(3):
                    m &= (gi[d] >= off[d]) & (gi[d] < off[d] + arr.shape[d])
                if m.any():
                    out[m] = arr[gi[0][m] - off[0], gi[1][m] - off[1], gi[2][m] - off[2]]
            return out[(Ellipsis,) + tail] if tail else out
        sel, squeeze = [], []
        for d, k in enumerate(idx3):
            if isinstance(k, (int, np.integer)):
                k = int(k) + (self.shape[d] if k < 0 else 0)
                sel.append(np.array([k]))
                squeeze.append(d)
            else:
                sel.append(np.arange(self.shape[d])[k])
        out = self._empty(tuple(len(s) for s in sel) + self.shape[3:])
        for off, arr in self.parts:
            osl, lsl = [], []
            for d in range(3):
                m = (sel[d] >= off[d]) & (sel[d] < off[d] + arr.shape[d])
                pos = np.flatnonzero(m)
                if not pos.size:
                    break
                loc = sel[d][m] - off[d]
                step = int(loc[1] - loc[0]) if loc.size > 1 else 1
                stop = int(loc[-1]) + (1 if step > 0 else -1)
                osl.append(slice(int(pos[0]), int(pos[-1]) + 1))
                lsl.append(slice(int(loc[0]), stop if stop >= 0 else None, step))
            else:
                out[tuple(osl)] = arr[tuple(lsl)]
        if squeeze:
            out = out.reshape(tuple(n for d, n in enumerate(out.shape) if d not in squeeze))
        return out[(slice(None),) * (3 - len(squeeze)) + tail] if tail else out


def volume_array(path: Path, name: str):
    """Array as (nz, ny, nx[, ncomp]) - memory-mapped when possible; several blocks
    (multi-GPU output) as a Tiled view, a refined lattice (.vtu) as a Refined view."""
    h = header(path)
    if h.get("refined"):
        r = h["refined"]
        if find_array(h, name)["assoc"] != "cell":
            raise ValueError(f"'{name}' is not cell data")
        dims = grid_dims(h, "cell")
        return Refined([(p["factor"], p["offset"], _load_index(p["index"]), _ugrid_values(Path(p["path"]), name),
                         p["spacing"], p["base"]) for p in r["parts"]],
                       (dims[2], dims[1], dims[0]), r["step"], None if r["thin"] is None else 2 - r["thin"])
    if h.get("blocks"):
        a = find_array(h, name)
        dims = grid_dims(h, a["assoc"])
        return Tiled([(off, _single_array(Path(p), name)) for p, off in h["blocks"]], (dims[2], dims[1], dims[0]))
    return _single_array(path, name)


class Incomplete(ValueError):
    """The file is not written out yet (the frame a running solve is writing) or cut short."""


def _closed(path: Path) -> bool:
    """Whether an XML VTK file ends with its closing tag, which is written last."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - 256))
        return b"</VTKFile>" in fh.read()


def _single_array(path: Path, name: str) -> np.ndarray:
    h = _single_header(path)
    a = find_array(h, name)
    nx, ny, nz = grid_dims(h, a["assoc"])
    shape = (nz, ny, nx) + ((a["ncomp"],) if a["ncomp"] > 1 else ())
    if h["raw"] and not h["compressed"] and a["format"] == "appended" \
            and a["type"] in _DTYPES:
        dt = np.dtype(_DTYPES[a["type"]])
        off = h["data_start"] + a["offset"] + h["header_bytes"]
        if off + int(np.prod(shape)) * dt.itemsize > h["size"]:
            # never the VTK reader here: it hands back the array with the unread part uninitialised
            raise Incomplete(f"{path.name} is not complete ('{name}' is not written out yet): "
                             "the solver is still writing this time step, try it again in a moment")
        return np.memmap(path, dtype=dt, mode="r", offset=off, shape=shape)
    # another encoding (compressed, base64, inline): read by VTK, which reports a short file only
    # on stderr. "header_bytes" = an XML file (not a legacy .vtk).
    if "header_bytes" in h and not _closed(path):
        raise Incomplete(f"{path.name} is not complete (no closing </VTKFile> yet): "
                         "the solver is still writing this time step, try it again in a moment")
    return _read_full(str(path), name, a["assoc"]).reshape(shape)


# ------------------------------------------------------------------ refined lattices (.vtu)
#
# With refinement zones M-Star writes .vtu instead of .vti: one block per lattice level and GPU,
# each holding the voxels (2D slices: pixels) of that level that no finer level covers, with the
# Origin and Spacing of the block's grid. The blocks are shown as one grid at the finest spacing
# (a coarse cell fills 2^n x 2^n x 2^n of its samples), so every plane, mean and probe of the
# .vti code works on them.

PLANE_MAX = 6_000_000  # samples of the largest plane of that grid; above it the grid is coarsened by 2, 4, ...
_INDEX_MAX = 2_000_000_000  # cells of the index grid of one block


def _appended(path: Path, h: dict, entry: dict, what: str) -> np.ndarray:
    """A raw appended array of an XML VTK file as a flat memory map (its length is read from the file)."""
    if not (h["raw"] and not h["compressed"] and entry.get("format") == "appended"
            and entry.get("type") in _DTYPES):
        raise ValueError(f"{path.name}: the {what} are not raw appended data")
    dt = np.dtype(_DTYPES[entry["type"]])
    off, hb = h["data_start"] + int(entry["offset"]), h["header_bytes"]
    with open(path, "rb") as fh:
        fh.seek(off)
        head = fh.read(hb)
    n = int(np.frombuffer(head, "<u8" if hb == 8 else "<u4")[0]) if len(head) == hb else -1
    if n < 0 or off + hb + n > h["size"]:
        raise Incomplete(f"{path.name} is not complete (the {what} are not written out yet): "
                         "the solver is still writing this time step, try it again in a moment")
    if n < dt.itemsize:
        return np.zeros(0, dt)
    return np.memmap(path, dtype=dt, mode="r", offset=off + hb, shape=(n // dt.itemsize,))


def _ugrid_values(path: Path, name: str) -> np.ndarray:
    """Cell array of one refined-lattice block as (cells[, ncomp]), memory-mapped."""
    h = _single_header(path)
    a = find_array(h, name)
    n = h["NumberOfCells"]
    shape = (n, a["ncomp"]) if a["ncomp"] > 1 else (n,)
    if not (h["raw"] and not h["compressed"] and a["format"] == "appended" and a["type"] in _DTYPES):
        raise ValueError(f"{path.name}: '{name}' is not raw appended data")
    dt = np.dtype(_DTYPES[a["type"]])
    off = h["data_start"] + a["offset"] + h["header_bytes"]
    if off + int(np.prod(shape)) * dt.itemsize > h["size"]:
        raise Incomplete(f"{path.name} is not complete ('{name}' is not written out yet): "
                         "the solver is still writing this time step, try it again in a moment")
    return np.memmap(path, dtype=dt, mode="r", offset=off, shape=shape) if n else np.zeros(shape, dt)


@lru_cache(maxsize=4096)
def _ugrid_index(path_s: str, mtime_ns: int, size: int) -> dict:
    """Where the cells of one refined-lattice block sit on the block's own grid: {lo: first cell
    (x, y, z) counted from the block origin, shape: (nz, ny, nx) of the index grid, thin: axis of a
    2D slice or None, index: file of the int32 grid cell number (-1 = no cell)}.
    A block has the same mesh in every time step, so the grid is built once and kept on disk under
    a key taken from the mesh itself."""
    path = Path(path_s)
    h = _header(path_s, mtime_ns, size)
    ug, n = h["ugrid"], h["NumberOfCells"]
    pts = _appended(path, h, ug["points"], "points")
    conn = _appended(path, h, ug["connectivity"], "cells")
    if not n or len(conn) % n or len(pts) % 3:
        raise ValueError(f"{path.name}: unexpected cell layout")
    key = hashlib.sha1(repr((len(pts), n, len(conn), ug["origin"], ug["spacing"])).encode())
    for a in (pts, conn):  # the first, middle and last part of the points and of the cells
        for s in (0, max(0, len(a) // 2 - 8192), max(0, len(a) - 16384)):
            key.update(np.ascontiguousarray(a[s:s + 16384]).tobytes())
    d = config.CACHE_DIR / "vtuidx"
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"{key.hexdigest()[:24]}.npy"
    meta = out.with_suffix(".json")
    if not (_cached(out) and meta.is_file()):
        with _building(out):
            if not (out.is_file() and meta.is_file()):
                _build_index(pts.reshape(-1, 3), conn.reshape(n, len(conn) // n), ug, out, meta)
    m = json.loads(meta.read_text())
    return {"lo": m["lo"], "shape": tuple(m["shape"]), "thin": m["thin"], "index": str(out)}


def _build_index(pts: np.ndarray, conn: np.ndarray, ug: dict, out: Path, meta: Path) -> None:
    o, sp = np.array(ug["origin"], float), np.array(ug["spacing"], float)
    chunk = 1 << 20
    pmin, pmax = np.full(3, np.inf), np.full(3, -np.inf)
    for s in range(0, len(pts), 4 * chunk):
        q = np.asarray(pts[s:s + 4 * chunk])
        pmin, pmax = np.minimum(pmin, q.min(axis=0)), np.maximum(pmax, q.max(axis=0))
    thin = [a for a in range(3) if pmax[a] == pmin[a]]
    lo = np.rint((pmin - o) / sp).astype(np.int64)
    shape = np.maximum(np.rint((pmax - pmin) / sp).astype(np.int64), 1)  # x, y, z
    if int(np.prod(shape)) > _INDEX_MAX:
        raise ValueError(f"a lattice block of {shape[0]} x {shape[1]} x {shape[2]} cells is too large to index")
    grid = np.full((shape[2], shape[1], shape[0]), -1, np.int32)
    for s in range(0, len(conn), chunk):
        c = np.asarray(conn[s:s + chunk])
        corner = np.asarray(pts[c.ravel()], np.float64).reshape(len(c), -1, 3).min(axis=1)  # lowest corner of each cell
        ijk = np.rint((corner - o) / sp).astype(np.int64) - lo
        if (ijk < 0).any() or (ijk >= shape).any():
            raise ValueError("cells outside the block grid")
        grid[ijk[:, 2], ijk[:, 1], ijk[:, 0]] = np.arange(s, s + len(c), dtype=np.int32)
    head = io.BytesIO()
    np.lib.format.write_array_header_1_0(head, np.lib.format.header_data_from_array_1_0(grid))
    _publish(out, [head.getvalue(), grid.data])
    _publish(meta, [json.dumps({"lo": lo.tolist(), "shape": list(grid.shape),
                                "thin": thin[0] if thin else None}).encode()])


@lru_cache(maxsize=256)
def _load_index(path_s: str) -> np.ndarray:
    return np.load(path_s, mmap_mode="r")


@lru_cache(maxsize=1024)
def _refined_header(blocks: tuple[tuple[str, int, int], ...]) -> dict:
    """Header of the blocks of a refined lattice as one image grid: extent / origin / spacing of
    the grid at the finest spacing (times h['refined']['step'] when PLANE_MAX asks for it),
    h['levels'] = the lattice spacings, h['refined']['parts'] = per block {path, factor (its
    spacing / the finest), offset (z, y, x) of its index grid in finest cells, index, spacing, base}."""
    hs = [_header(*b) for b in blocks]
    found = []
    for b, h in zip(blocks, hs):
        if "ugrid" not in h or not h["NumberOfCells"]:
            continue
        ix, ug = _ugrid_index(*b), h["ugrid"]
        base = [ug["origin"][a] + ix["lo"][a] * ug["spacing"][a] for a in range(3)]  # lowest corner of the index grid
        found.append((b[0], ug["spacing"], base, ix))
    if not found:
        raise ValueError(f"{Path(blocks[0][0]).name}: no cells")
    thin = found[0][3]["thin"]
    live = [a for a in range(3) if a != thin]
    fine = min(sp[a] for _, sp, _, _ in found for a in live)
    lo = [min(base[a] for _, _, base, _ in found) for a in range(3)]
    hi = [max(base[a] + ix["shape"][2 - a] * sp[a] for _, sp, base, ix in found) for a in range(3)]
    n = [0 if a == thin else int(round((hi[a] - lo[a]) / fine)) for a in range(3)]
    step = 1
    while True:
        dims = [-(-v // step) for v in n]
        side = sorted(dims[a] for a in live)
        if side[-1] * side[-2] <= PLANE_MAX:
            break
        step *= 2
    h0 = hs[0]
    cell_bytes = sum(np.dtype(_DTYPES.get(a["type"], "<f4")).itemsize * a["ncomp"] for a in h0["arrays"])
    parts = [{"path": p, "factor": int(round(sp[live[0]] / fine)), "spacing": sp[live[0]], "base": base,
              "offset": tuple(0 if a == thin else int(round((base[a] - lo[a]) / fine)) for a in (2, 1, 0)),
              "index": ix["index"]} for p, sp, base, ix in found]
    return {**h0, "extent": [0, dims[0], 0, dims[1], 0, dims[2]], "origin": lo, "spacing": [fine * step] * 3,
            "size": int(np.prod([max(v, 1) for v in dims])) * cell_bytes,
            "levels": sorted({p["spacing"] for p in parts}, reverse=True),
            "refined": {"step": step, "thin": thin, "parts": parts}}


class Refined:
    """Read-only (nz, ny, nx[, c]) view of a refined lattice on the grid of _refined_header;
    indexing reads only the cells it needs, samples without a cell (solids, outside the lattice)
    are NaN (0 for integers). parts: (factor, offset (z, y, x), index grid, values (cells[, c]),
    spacing, base); cells(i) are the values of block i as stored, volume(i) the volume of one of
    its cells: whole-volume passes go over the cells instead of the (much larger) grid."""

    def __init__(self, parts: list[tuple], dims: tuple[int, int, int], step: int = 1, thin: int | None = None):
        self.parts, self.step, self.thin = parts, step, thin
        a0 = parts[0][3]
        self.dtype = a0.dtype
        self.shape = tuple(dims) + a0.shape[1:]
        self.ndim = len(self.shape)

    def __len__(self) -> int:
        return self.shape[0]

    def __array__(self, dtype=None, copy=None):
        out = self[:, :, :]
        return out if dtype is None else out.astype(dtype)

    def cells(self, i: int) -> np.ndarray:
        return self.parts[i][3]

    def volume(self, i: int) -> float:
        return float(self.parts[i][4]) ** 3

    def _empty(self, shape) -> np.ndarray:
        fill = np.nan if np.issubdtype(self.dtype, np.floating) else 0
        return np.full(shape, fill, self.dtype)

    def _local(self, part: tuple, d: int, i: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Index along axis d of the block's index grid for grid samples i, and which are inside."""
        if d == self.thin:
            return np.zeros(i.shape, np.int64), np.ones(i.shape, bool)
        b = (i.astype(np.int64) * self.step + self.step // 2 - part[1][d]) // part[0]
        return b, (b >= 0) & (b < part[2].shape[d])

    def __getitem__(self, key):
        idx3, tail = _split_key(key)
        if any(isinstance(k, (np.ndarray, list)) for k in idx3) \
                or all(isinstance(k, (int, np.integer)) for k in idx3):
            scalar = not any(isinstance(k, (np.ndarray, list)) for k in idx3)
            gi = np.broadcast_arrays(*[np.atleast_1d(np.asarray(k)) for k in idx3])
            gi = [np.where(g < 0, g + self.shape[d], g) for d, g in enumerate(gi)]
            out = self._empty(gi[0].shape + self.shape[3:])
            for part in self.parts:
                loc = [self._local(part, d, gi[d]) for d in range(3)]
                m = loc[0][1] & loc[1][1] & loc[2][1]
                if not m.any():
                    continue
                cid = np.asarray(part[2][loc[0][0][m], loc[1][0][m], loc[2][0][m]])
                hit = m.copy()
                hit[m] = cid >= 0
                out[hit] = part[3][cid[cid >= 0]]
            if scalar:
                out = out[0]
            out = out[(Ellipsis,) + tail] if tail else out
            return out[()] if not out.shape else out
        sel, squeeze = [], []
        for d, k in enumerate(idx3):
            if isinstance(k, (int, np.integer)):
                sel.append(np.array([int(k) + (self.shape[d] if k < 0 else 0)]))
                squeeze.append(d)
            else:
                sel.append(np.arange(self.shape[d])[k])
        out = self._empty(tuple(len(s) for s in sel) + self.shape[3:])
        for part in self.parts:
            osl, src, take = [], [], []
            for d in range(3):
                b, ok = self._local(part, d, sel[d])
                pos = np.flatnonzero(ok)
                if not pos.size:
                    break
                b = b[ok]
                b0 = int(b.min())
                osl.append(slice(int(pos[0]), int(pos[-1]) + 1))
                src.append(slice(b0, int(b.max()) + 1))
                take.append(b - b0)
            else:
                cid = np.asarray(part[2][tuple(src)])[np.ix_(*take)]
                hit = cid >= 0
                if hit.any():
                    out[tuple(osl)][hit] = part[3][cid[hit]]
        if squeeze:
            out = out.reshape(tuple(n for d, n in enumerate(out.shape) if d not in squeeze))
        return out[(slice(None),) * (3 - len(squeeze)) + tail] if tail else out


def reduce_comp(arr: np.ndarray, comp: str, ncomp: int) -> np.ndarray:
    """Scalar view of a (possibly vector) array: 'mag' or a component index."""
    if ncomp == 1:
        return np.asarray(arr, np.float32)
    if comp in ("", "mag"):
        return np.sqrt(np.sum(np.asarray(arr, np.float32) ** 2, axis=-1))
    return np.asarray(arr[..., int(comp)], np.float32)


# plane axes (u = width, v = height) for each normal axis; M-Star is y-up
PLANE_AXES = {0: (2, 1), 1: (0, 2), 2: (0, 1)}


def _take(arr: np.ndarray, axis: int, idx: int) -> np.ndarray:
    """Plane of an (nz, ny, nx[, c]) array normal to world axis, as (v, u[, c])."""
    if axis == 2:
        return arr[idx]
    if axis == 1:
        return arr[:, idx]
    return np.swapaxes(arr[:, :, idx], 0, 1)  # (nz, ny) -> rows y, cols z


def _fraction_names(h: dict, assoc: str) -> list[str]:
    return [a["name"] for a in h["arrays"] if a["assoc"] == assoc
            and re.search(r"volume fraction", a["name"], re.I)]


def _plane_geom(h: dict, a: dict, axis: int | None, pos: float | None):
    """(axis, index, dims, sample origin, spacing) of the plane normal to axis at
    pos; a 2D slice file fixes axis and index."""
    if "extent" not in h:
        raise ValueError("not image data")
    dims = grid_dims(h, a["assoc"])
    e = h["extent"]
    thin = [ax for ax in range(3) if e[2 * ax + 1] == e[2 * ax]]
    if thin:
        axis = thin[0]
    if axis is None:
        raise ValueError("axis required for volume data")
    so, sp = sample_origin(h, a["assoc"]), h["spacing"]
    if thin:
        idx = 0
    else:
        p = so[axis] + (dims[axis] - 1) * sp[axis] / 2 if pos is None else pos
        idx = int(np.clip(round((p - so[axis]) / sp[axis]), 0, dims[axis] - 1))
    return axis, idx, dims, so, sp


def _solid(path: Path, h: dict, assoc: str, axis: int, idx: int) -> np.ndarray | None:
    """Non-fluid cells of a plane (see _weight), None if unknown."""
    w, _ = _weight(path, h, assoc, lambda a: _take(a, axis, idx))
    return None if w is None else w < 0.5


def _velocity_array(h: dict, assoc: str) -> dict | None:
    """Instantaneous velocity array (magnitude preferred), not a time average."""
    cands = [a for a in h["arrays"] if a["assoc"] == assoc and re.match(r"velocity", a["name"], re.I)]
    return next((a for a in cands if a["ncomp"] == 1), None) or next((a for a in cands if a["ncomp"] == 3), None)


def _moving(path: Path, assoc: str) -> bool:
    st = path.stat()
    return _moving_cached(str(path), st.st_mtime_ns, assoc)


@lru_cache(maxsize=512)
def _moving_cached(path_s: str, mtime_ns: int, assoc: str) -> bool:
    """Whether any cell has a non-zero velocity (False at rest, e.g. t = 0)."""
    path = Path(path_s)
    va = _velocity_array(header(path), assoc)
    if va is None:
        return False
    arr = volume_array(path, va["name"])
    if isinstance(arr, Refined):
        return any(np.any(np.asarray(arr.cells(i)) != 0) for i in range(len(arr.parts)))
    if np.any(np.asarray(arr[arr.shape[0] // 2]) != 0):  # one layer through the middle settles it almost always
        return True
    step = max(1, int(2e7 // max(1, arr.shape[1] * arr.shape[2] * va["ncomp"])))
    return any(np.any(np.asarray(arr[z:z + step]) != 0) for z in range(0, arr.shape[0], step))


_slab_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="slab")


def _slabs(arr, cells: float = 4e6) -> list[tuple[int, int]]:
    """z ranges of about `cells` cells each: whole-volume passes read them in parallel
    (numpy releases the GIL), a few hundred MB in memory at a time."""
    step = max(1, int(cells // max(1, arr.shape[1] * arr.shape[2])))
    return [(z, min(arr.shape[0], z + step)) for z in range(0, arr.shape[0], step)]


def _weight(path: Path, h: dict, assoc: str, take) -> tuple[np.ndarray | None, str]:
    """Liquid weight (0..1) of the cells take(array) selects, like M-Star's fluid-volume
    averages: the sum of the 'Volume Fraction' arrays (two-fluid output); without fractions
    1 where the velocity is non-zero (M-Star writes zeros in solids, outside the vessel and
    in the free-surface headspace). None = unknown (no velocity, or the whole file at rest)."""
    fr = _fraction_names(h, assoc)
    if len(fr) >= 2:
        return np.clip(sum(np.asarray(take(volume_array(path, n)), np.float32) for n in fr), 0.0, 1.0), \
            "volume fractions"
    va = _velocity_array(h, assoc)
    if va is None or not _moving(path, assoc):
        return None, "none"
    v = np.asarray(take(volume_array(path, va["name"])), np.float32)
    if va["ncomp"] > 1:
        v = np.abs(v).sum(axis=-1)
    return (v != 0).astype(np.float32), "non-zero velocity"


def _plane_meta(h: dict, a: dict, axis: int, idx: int, dims, so, sp, values) -> dict:
    u, v = PLANE_AXES[axis]
    finite = values[np.isfinite(values)]
    p01, p99 = (float(x) for x in np.percentile(finite, [1, 99])) if finite.size else (0.0, 0.0)
    return {
        "axis": axis, "index": idx, "count": dims[axis],
        "pos": so[axis] + idx * sp[axis],
        "u_axis": u, "v_axis": v, "u0": so[u], "v0": so[v], "du": sp[u], "dv": sp[v],
        "vmin": float(finite.min()) if finite.size else 0.0,
        "vmax": float(finite.max()) if finite.size else 0.0,
        "p01": p01, "p99": p99,
        "mean": float(finite.mean()) if finite.size else 0.0,
        "unit": a["unit"], "time": h["time"],
    }


def volume_mean(path: Path, name: str, comp: str, mask: bool = True) -> dict:
    """Mean of a scalar (or vector magnitude/component) over the fluid of the whole .vti,
    weighted by the liquid weight of each cell (_weight), as M-Star's Stats means; cached per file."""
    st = path.stat()
    return _volume_mean(str(path), st.st_mtime_ns, name, comp, mask)


@lru_cache(maxsize=512)
def _volume_mean(path_s: str, mtime_ns: int, name: str, comp: str, mask: bool) -> dict:
    path = Path(path_s)
    h = header(path)
    a = find_array(h, name)
    arr = volume_array(path, name)
    # the kind of mask is the same for every slab; asking once also settles the at-rest check
    source = _weight(path, h, a["assoc"], lambda x: x[:1])[1] if mask else "none"

    def part(job) -> tuple[float, float, int]:
        """Sums of one slab of the grid, or of one run of cells of a refined-lattice block
        (weighted by the cell volume: the blocks differ in spacing)."""
        take, vol = job
        v = reduce_comp(np.asarray(take(arr)), comp, a["ncomp"])
        w = _weight(path, h, a["assoc"], take)[0] if source != "none" else None
        if w is None:
            w = np.ones(v.shape, np.float32)
        ok = np.isfinite(v) & (w > 0)
        w = np.where(ok, w, np.float32(0))
        v = np.where(ok, v, np.float32(0))
        return (vol * float(np.dot(v.ravel().astype(np.float64), w.ravel().astype(np.float64))),
                vol * float(w.sum(dtype=np.float64)), int(ok.sum()))
    if isinstance(arr, Refined):
        jobs = [(lambda x, i=i, s=s: x.cells(i)[s:s + 4_000_000], arr.volume(i))
                for i in range(len(arr.parts)) for s in range(0, len(arr.cells(i)), 4_000_000)]
        cell = 1.0
    else:
        jobs = [(lambda x, z0=z0, z1=z1: x[z0:z1], 1.0) for z0, z1 in _slabs(arr)]
        cell = float(np.prod(h["spacing"]))
    parts = list(_slab_pool.map(part, jobs))
    total, wsum, count = (sum(p[i] for p in parts) for i in range(3))
    return {"mean": total / wsum if wsum else None, "n_cells": count, "unit": a["unit"],
            "time": h["time"], "masked": source != "none", "mask": source, "fluid_volume": wsum * cell}


def extract_plane(path: Path, name: str, comp: str, axis: int | None,
                  pos: float | None, mask: bool = True, smooth: bool = False) -> dict:
    """Scalar plane of a .vti normal to axis at world position pos.

    For a 2D slice file axis/pos are taken from the file. Solid cells (all
    'Volume Fraction' arrays ~0, M-Star two-fluid) are NaN when mask is set.
    smooth: [1, 2, 1]/4 tent over the neighbouring layers (the normal-direction part
    of VTK's cell-to-point averaging; the in-plane part is done by the viewer),
    fluid neighbours only, solid cells stay NaN.
    """
    h = header(path)
    a = find_array(h, name)
    axis, idx, dims, so, sp = _plane_geom(h, a, axis, pos)
    arr = volume_array(path, name)

    def layer(i: int) -> np.ndarray:
        p = np.array(reduce_comp(_take(arr, axis, i), comp, a["ncomp"]), np.float32)
        s = _solid(path, h, a["assoc"], axis, i) if mask else None
        if s is not None:
            p[s] = np.nan
        return p

    plane = layer(idx)
    if smooth and dims[axis] > 1:
        acc = np.where(np.isfinite(plane), 2.0 * plane, 0.0)
        wsum = np.where(np.isfinite(plane), 2.0, 0.0)
        for j in (idx - 1, idx + 1):
            if 0 <= j < dims[axis]:
                q = layer(j)
                ok = np.isfinite(q)
                acc += np.where(ok, q, 0.0)
                wsum += ok
        out = np.full_like(plane, np.nan)
        fluid = np.isfinite(plane)
        out[fluid] = acc[fluid] / wsum[fluid]
        plane = out
    return {"data": plane, **_plane_meta(h, a, axis, idx, dims, so, sp, plane)}


def extract_vector_plane(path: Path, name: str, axis: int | None, pos: float | None,
                         mask: bool = True) -> dict:
    """In-plane (u, v) components of a 3-component array as a (2, h, w) array;
    statistics are of the in-plane speed."""
    h = header(path)
    a = find_array(h, name)
    if a["ncomp"] != 3:
        raise ValueError(f"'{name}' is not a 3-component vector")
    axis, idx, dims, so, sp = _plane_geom(h, a, axis, pos)
    vec = np.asarray(_take(volume_array(path, name), axis, idx), np.float32)
    u, v = PLANE_AXES[axis]
    data = np.stack([vec[..., u], vec[..., v]])
    solid = _solid(path, h, a["assoc"], axis, idx) if mask else None
    if solid is not None:
        data[:, solid] = np.nan
    speed = np.hypot(data[0], data[1])
    return {"data": data, **_plane_meta(h, a, axis, idx, dims, so, sp, speed)}


def fluid_bounds(path: Path) -> dict:
    """Bounding box and center [m] of the fluid-filled cells of a .vti: cells
    whose 'Volume Fraction' arrays sum to >= 0.5 (one array: >= 0.5); the whole
    grid if there are none."""
    st = path.stat()
    return _fluid_bounds(str(path), st.st_mtime_ns)


@lru_cache(maxsize=256)
def _fluid_bounds(path_s: str, mtime_ns: int) -> dict:
    path = Path(path_s)
    h = header(path)
    if "extent" not in h:
        raise ValueError(f"{path.name} is not image data")
    assoc = "cell" if any(a["assoc"] == "cell" for a in h["arrays"]) else "point"
    dims = grid_dims(h, assoc)
    so, sp = np.array(sample_origin(h, assoc)), np.array(h["spacing"])
    fr = _fraction_names(h, assoc)
    lo_i, hi_i, source = np.zeros(3, int), np.array(dims) - 1, "grid"
    by_weight = len(fr) >= 2 or _velocity_array(h, assoc) is not None
    how = _weight(path, h, assoc, lambda a: a[:1])[1] if by_weight else "none"
    if how == "none" and len(fr) == 1:
        how = "volume fractions"

    def part(zs: tuple[int, int]):
        """Fluid flags of one slab projected on z, y and x (the whole array is never in memory)."""
        z0, z1 = zs
        w = _weight(path, h, assoc, lambda a: a[z0:z1])[0] if by_weight else None
        if w is None:
            w = np.asarray(volume_array(path, fr[0])[z0:z1], np.float32)
        fluid = w >= 0.5  # (z, y, x)
        return fluid.any(axis=(1, 2)), fluid.any(axis=(0, 2)), fluid.any(axis=(0, 1))
    if how != "none" and h.get("refined"):
        box = _refined_fluid_box(path, h, assoc, fr, by_weight)
        if box is not None:
            return {"lo": box[0].tolist(), "hi": box[1].tolist(), "center": ((box[0] + box[1]) / 2).tolist(),
                    "source": how}
    elif how != "none":
        parts = list(_slab_pool.map(part, _slabs(volume_array(path, (fr or [_velocity_array(h, assoc)["name"]])[0]))))
        along = (np.logical_or.reduce([p[2] for p in parts]), np.logical_or.reduce([p[1] for p in parts]),
                 np.concatenate([p[0] for p in parts]))  # x, y, z
        if along[0].any():
            source = how
            for ax in range(3):
                idx = np.flatnonzero(along[ax])
                lo_i[ax], hi_i[ax] = idx[0], idx[-1]
    lo, hi = so + lo_i * sp, so + hi_i * sp
    return {"lo": lo.tolist(), "hi": hi.tolist(), "center": ((lo + hi) / 2).tolist(),
            "source": source}


def _refined_fluid_box(path: Path, h: dict, assoc: str, fr: list[str], by_weight: bool):
    """(lo, hi) = centres of the outermost fluid cells of a refined lattice, None without fluid:
    read from the cells of each block and its index grid, never from the grid of the whole lattice."""
    ref = volume_array(path, (fr or [_velocity_array(h, assoc)["name"]])[0])
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    for i, (_, _, index, _, sp, base) in enumerate(ref.parts):
        w = _weight(path, h, assoc, lambda a: a.cells(i))[0] if by_weight else None
        if w is None:
            w = np.asarray(volume_array(path, fr[0]).cells(i), np.float32)
        fluid = w >= 0.5
        if not fluid.any():
            continue
        step = max(1, int(4e6 // max(1, index.shape[1] * index.shape[2])))
        seen = [np.zeros(n, bool) for n in index.shape]  # z, y, x
        for z in range(0, index.shape[0], step):
            cid = np.asarray(index[z:z + step])
            f = np.zeros(cid.shape, bool)
            f[cid >= 0] = fluid[cid[cid >= 0]]
            seen[0][z:z + step] |= f.any(axis=(1, 2))
            seen[1] |= f.any(axis=(0, 2))
            seen[2] |= f.any(axis=(0, 1))
        for ax in range(3):
            at = np.flatnonzero(seen[2 - ax])
            lo[ax] = min(lo[ax], base[ax] + (at[0] + 0.5) * sp)
            hi[ax] = max(hi[ax], base[ax] + (at[-1] + 0.5) * sp)
    return (lo, hi) if np.isfinite(lo).all() else None


def line_profile(path: Path, name: str, comp: str, p0: list[float], p1: list[float],
                 n: int = 200) -> dict:
    """Nearest-sample values along the segment p0 -> p1 of a .vti volume."""
    h = header(path)
    a = find_array(h, name)
    dims = grid_dims(h, a["assoc"])
    so, sp = np.array(sample_origin(h, a["assoc"])), np.array(h["spacing"])
    arr = volume_array(path, name)
    s = np.linspace(0.0, 1.0, n)
    pts = np.array(p0)[None, :] + s[:, None] * (np.array(p1) - np.array(p0))[None, :]
    ijk = np.rint((pts - so) / sp).astype(int)
    ok = np.all((ijk >= 0) & (ijk < np.array(dims)), axis=1)
    vals = np.full(n, np.nan, np.float32)
    if ok.any():
        raw = np.asarray(arr[ijk[ok, 2], ijk[ok, 1], ijk[ok, 0]], np.float32)
        if raw.ndim == 2:
            raw = np.linalg.norm(raw, axis=1) if comp in ("", "mag") else raw[:, int(comp)]
        vals[ok] = raw
    dist = s * float(np.linalg.norm(np.array(p1) - np.array(p0)))
    return {"distance": dist.tolist(),
            "value": [None if not np.isfinite(v) else float(v) for v in vals],
            "unit": a["unit"]}


def _in_polygon(u: np.ndarray, v: np.ndarray, poly: list[list[float]]) -> np.ndarray:
    """Ray-casting point-in-polygon test of the points (u, v) against poly [[u, v], ...]."""
    inside = np.zeros(u.shape, bool)
    for i in range(len(poly)):
        (u1, v1), (u2, v2) = poly[i], poly[i - 1]
        if v1 == v2:
            continue
        cross = (v1 > v) != (v2 > v)
        inside ^= cross & (u < (u2 - u1) * (v - v1) / (v2 - v1) + u1)
    return inside


def region_series(paths: list[Path], name: str, comp: str, axis: int | None, pos: float | None,
                  poly: list[list[float]], mask: bool = True, smooth: bool = False) -> list[dict]:
    """Statistics of the plane cells whose centres lie inside poly ([[u, v], ...] in the plane's
    in-plane axes) for each file: {time, mean, std, min, max, n (fluid cells), n_region}.
    Of several files, one that is still being written gives a blank row (incomplete: True)."""
    out, inside = [], None
    for p in paths:
        try:
            pl = extract_plane(p, name, comp, axis, pos, mask, smooth)
        except Incomplete:
            if len(paths) == 1:
                raise
            h = header(p)  # a series leaves the frame that is still being written blank
            out.append({"time": h["time"], "n": 0, "n_region": 0, "mean": None, "std": None, "min": None,
                        "max": None, "unit": find_array(h, name)["unit"], "incomplete": True})
            continue
        d = pl["data"]
        if inside is None or inside.shape != d.shape:
            uu, vv = np.meshgrid(pl["u0"] + np.arange(d.shape[1]) * pl["du"], pl["v0"] + np.arange(d.shape[0]) * pl["dv"])
            inside = _in_polygon(uu, vv, poly)
        vals = d[inside]
        vals = vals[np.isfinite(vals)].astype(np.float64)
        out.append({"time": pl["time"], "n": int(vals.size), "n_region": int(inside.sum()),
                    "mean": float(vals.mean()) if vals.size else None,
                    "std": float(vals.std(ddof=1)) if vals.size > 1 else None,
                    "min": float(vals.min()) if vals.size else None,
                    "max": float(vals.max()) if vals.size else None, "unit": pl["unit"]})
    return out


def point_value(path: Path, name: str, comp: str, p: list[float], mask: bool = True) -> dict:
    """Value of the cell (or sample) nearest to world point p: {value, cell, center, inside,
    solid (fractions sum < 0.5; None when the case has no two-fluid fractions), unit, time}.
    A 2D slice file uses its single layer along the thin axis."""
    h = header(path)
    if "extent" not in h:
        raise ValueError("not image data")
    a = find_array(h, name)
    dims = np.array(grid_dims(h, a["assoc"]))
    so, sp = np.array(sample_origin(h, a["assoc"])), np.array(h["spacing"], float)
    ijk = np.rint((np.asarray(p, float) - so) / sp).astype(int)
    ijk[dims == 1] = 0
    inside = bool(np.all((ijk >= 0) & (ijk < dims)))
    out = {"cell": ijk.tolist(), "center": (so + ijk * sp).tolist(), "inside": inside,
           "value": None, "solid": None, "unit": a["unit"], "time": h["time"]}
    if not inside:
        return out
    i, j, k = (int(x) for x in ijk)
    raw = np.asarray(volume_array(path, name)[k, j, i], np.float64)
    v = float(raw) if raw.ndim == 0 else float(np.linalg.norm(raw)) if comp in ("", "mag") else float(raw[int(comp)])
    out["value"] = v if np.isfinite(v) else None
    w, _ = _weight(path, h, a["assoc"], lambda x: x[k, j, i]) if mask else (None, "none")
    if w is not None:
        out["solid"] = bool(float(w) < 0.5)
    return out


# ------------------------------------------------------------------ meshes

def _cache_path(kind: str, *key, ext: str = ".stl") -> Path:
    digest = hashlib.sha1(repr(key).encode()).hexdigest()[:20]
    d = config.CACHE_DIR / kind
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{digest}{ext}"


_build_locks: dict[str, threading.Lock] = {}
_build_guard = threading.Lock()


@contextmanager
def _building(out: Path):
    """One builder per cache file: a second request for the same output (the Viewer asks
    for a surface while it is being warmed) waits here and then finds the file."""
    key = str(out)
    with _build_guard:
        lock = _build_locks.setdefault(key, threading.Lock())
    try:
        with lock:
            yield
    finally:
        with _build_guard:
            if not lock.locked():
                _build_locks.pop(key, None)


def _publish(out: Path, chunks: list[bytes]) -> None:
    """Write a cache file atomically through a temporary name of its own."""
    tmp = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            for c in chunks:
                fh.write(c)
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    _prune()


def _cached(out: Path) -> bool:
    """True when the cache file exists; its access time is set to now for the pruning
    order (the modification time stays: it is the file's ETag)."""
    try:
        os.utime(out, ns=(time.time_ns(), out.stat().st_mtime_ns))  # in ns: seconds as a float would shift the time a little
    except OSError:
        return out.is_file()
    return True


_pruned_at = 0.0


def _prune(every: float = 600.0) -> None:
    """Keep the mesh caches under config.CACHE_MAX_BYTES by deleting the least recently
    used files; looked at after a file was written, at most once per `every` seconds."""
    global _pruned_at
    now = time.monotonic()
    if _pruned_at and now - _pruned_at < every:
        return
    _pruned_at = now
    files = []
    for kind in ("surf", "iso", "stream", "vtuidx"):
        try:
            entries = list(os.scandir(config.CACHE_DIR / kind))
        except OSError:
            continue
        for e in entries:
            try:
                st = e.stat()
            except OSError:
                continue
            files.append((max(st.st_atime, st.st_mtime), st.st_size, e.path))
    total = sum(f[1] for f in files)
    for _, size, path in sorted(files):
        if total <= config.CACHE_MAX_BYTES:
            break
        try:
            os.unlink(path)
            total -= size
        except OSError:
            pass


def _triangles(poly):
    """(points float32 (n, 3), faces uint32 (m, 3)) of poly, degenerate triangles dropped."""
    import vtk
    from vtk.util import numpy_support
    tri = vtk.vtkTriangleFilter()
    tri.SetInputData(poly)
    tri.PassVertsOff()
    tri.PassLinesOff()
    tri.Update()
    t = tri.GetOutput()
    if not t.GetNumberOfPolys():
        return np.zeros((0, 3), np.float32), np.zeros((0, 3), np.uint32)
    pts = numpy_support.vtk_to_numpy(t.GetPoints().GetData()).astype(np.float32)
    f = numpy_support.vtk_to_numpy(t.GetPolys().GetConnectivityArray()).reshape(-1, 3)
    v = pts[f]
    keep = np.linalg.norm(np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0]), axis=1) > 0
    return pts, f[keep].astype(np.uint32)


def _write_mesh(poly, out: Path) -> None:
    """Indexed binary mesh, ~3x smaller than STL: b'MPM1', uint32 n_points, uint32
    n_triangles, float32 xyz[n_points], uint32 index[n_triangles * 3] (little-endian)."""
    pts, f = _triangles(poly)
    _publish(out, [b"MPM1", np.array([len(pts), len(f)], "<u4").tobytes(),
                   np.ascontiguousarray(pts, "<f4").tobytes(), np.ascontiguousarray(f, "<u4").tobytes()])


def _write_stl(poly, out: Path) -> None:
    """Binary STL of the triangles of poly (degenerate ones dropped)."""
    pts, f = _triangles(poly)
    v = pts[f]
    if len(v):
        nrm = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
        nrm /= np.linalg.norm(nrm, axis=1)[:, None]
    else:
        nrm = np.zeros((0, 3), np.float32)
    rec = np.zeros(len(v), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
    rec["n"], rec["v"] = nrm, v
    _publish(out, [b"mstar_post".ljust(80, b" "), np.uint32(len(v)).tobytes(), rec.tobytes()])


_WRITERS = {"stl": (_write_stl, ".stl"), "mesh": (_write_mesh, ".mesh")}


def _simplify(poly, max_tris: int):
    """Fast grid-based (quadric clustering) reduction to about max_tris triangles.
    The grid is capped at 256 divisions per axis: the filter's cost grows with the number
    of bins (629^3 took 9 s on a 370k-triangle free surface, 192^3 0.5 s)."""
    import vtk
    from vtk.util import numpy_support
    n = poly.GetNumberOfCells()
    if n <= max_tris:
        return poly
    b = poly.GetBounds()
    pts = numpy_support.vtk_to_numpy(poly.GetPoints().GetData())
    conn = numpy_support.vtk_to_numpy(poly.GetPolys().GetConnectivityArray())
    sample = conn[:3 * min(n, 20000)].reshape(-1, 3)
    edge = float(np.mean(np.linalg.norm(pts[sample[:, 0]] - pts[sample[:, 1]], axis=1)))
    # triangle count scales with (grid resolution)^2
    cell = max(edge, 1e-12) * np.sqrt(n / max_tris) * 1.2
    qc = vtk.vtkQuadricClustering()
    qc.SetInputData(poly)
    qc.SetNumberOfDivisions(*(int(min(256, max(2, (b[2 * a + 1] - b[2 * a]) / cell)))
                              for a in range(3)))
    qc.AutoAdjustNumberOfDivisionsOff()
    qc.Update()
    return qc.GetOutput()


def surface_stl(path: Path, max_tris: int = 400_000, fmt: str = "stl") -> Path:
    """A .vtp/.stl/.vtk surface as a (simplified) binary STL or indexed mesh, cached on disk."""
    write, ext = _WRITERS[fmt]
    st = path.stat()
    out = _cache_path("surf", str(path), st.st_mtime_ns, max_tris, ext=ext)
    if _cached(out):
        return out
    with _building(out):
        if not out.is_file():
            import pyvista as pv
            mesh = pv.read(str(path))
            if not isinstance(mesh, pv.PolyData):
                mesh = mesh.extract_surface()
            write(_simplify(mesh, max_tris), out)
    return out


# Surfaces converted ahead of time, one at a time. What waits is bounded: a request replaces the
# conversions still waiting for the same output folder (another time, another detail level) and
# goes first, a request counts at most WARM_FRAMES time steps (each with the files of its blocks),
# and at most _WARM_MAX conversions wait at all (the oldest requests are dropped).
WARM_FRAMES = 40
WARM_BLOCKS = 16
_WARM_MAX = WARM_FRAMES * WARM_BLOCKS
_warm_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mesh-warm")
_warm_queue: deque = deque()  # (output folder, path, max_tris, fmt), the next one first
_warm_running = False
_warm_lock = threading.Lock()


def _warm_drain() -> None:
    global _warm_running
    while True:
        with _warm_lock:
            if not _warm_queue:
                _warm_running = False
                return
            _, p, max_tris, fmt = _warm_queue.popleft()
        try:
            surface_stl(p, max_tris, fmt)
        except Exception:
            pass


def warm_surfaces(paths: list[Path], max_tris: int, fmt: str = "mesh") -> int:
    """Convert surfaces in the background (one at a time, in the order given) so stepping
    through time is served from the disk cache; returns the number newly queued."""
    global _warm_running
    frames: dict[str, int] = {}  # file name (the same in every block folder) -> files taken
    items, folders = [], set()
    for p in paths:
        n = frames.get(p.name, 0)
        if n >= WARM_BLOCKS or (not n and len(frames) >= WARM_FRAMES):
            continue
        frames[p.name] = n + 1
        folder = str(p.parent.parent if _BLOCK_DIR.match(p.parent.name) else p.parent)
        folders.add(folder)
        try:
            st = p.stat()
        except OSError:
            continue
        if _cache_path("surf", str(p), st.st_mtime_ns, max_tris, ext=_WRITERS[fmt][1]).is_file():
            continue
        items.append((folder, p, max_tris, fmt))
    with _warm_lock:
        rest = [it for it in _warm_queue if it[0] not in folders]
        _warm_queue.clear()
        _warm_queue.extend((items + rest)[:_WARM_MAX])
        if _warm_queue and not _warm_running:
            _warm_running = True
            _warm_pool.submit(_warm_drain)
    return len(items)


def stop_warming() -> None:
    """Forget the conversions that wait (the service stops: only the one under way is finished)."""
    with _warm_lock:
        _warm_queue.clear()


_ISO_MAX = 6e7  # samples an isosurface / streamline grid of a refined lattice is thinned to


def isosurface_stl(path: Path, name: str, comp: str, level: float,
                   stride: int = 1, max_tris: int = 600_000, fmt: str = "stl") -> Path:
    """Isosurface of a .vti array at level (flying edges), cached as STL or indexed mesh."""
    write, ext = _WRITERS[fmt]
    st = path.stat()
    out = _cache_path("iso", str(path), st.st_mtime_ns, name, comp, level, stride, max_tris, "blocks", ext=ext)
    if not _cached(out):
        with _building(out):
            if not out.is_file():
                _isosurface(path, name, comp, level, stride, max_tris, write, out)
    return out


def _isosurface(path: Path, name: str, comp: str, level: float, stride: int, max_tris: int,
                write, out: Path) -> None:
    import vtk
    from vtk.util import numpy_support
    h = header(path)
    a = find_array(h, name)
    arr = volume_array(path, name)
    if isinstance(arr, Refined):  # the grid of a refined lattice has many more samples than cells
        stride = max(stride, int(np.ceil((np.prod(arr.shape[:3]) / _ISO_MAX) ** (1 / 3))))
    sl = (slice(None, None, stride),) * 3
    vol = np.ascontiguousarray(reduce_comp(np.asarray(arr[sl]), comp, a["ncomp"]),
                               np.float32)
    np.nan_to_num(vol, copy=False)  # samples without a cell count as 0, like the solids of a .vti
    img = vtk.vtkImageData()
    img.SetDimensions(vol.shape[2], vol.shape[1], vol.shape[0])
    img.SetOrigin(*sample_origin(h, a["assoc"]))
    img.SetSpacing(*(s * stride for s in h["spacing"]))
    img.GetPointData().SetScalars(numpy_support.numpy_to_vtk(vol.ravel(), deep=True))
    fe = vtk.vtkFlyingEdges3D()
    fe.SetInputData(img)
    fe.SetValue(0, level)
    fe.ComputeNormalsOff()
    fe.Update()
    write(_simplify(fe.GetOutput(), max_tris), out)


def streamlines(path: Path, name: str, axis: int | None, pos: float | None,
                n_seeds: int = 20, max_steps: int = 2000, stride: int = 1) -> Path:
    """3D streamlines of a vector array seeded on an n_seeds x n_seeds grid of
    fluid cells in the plane normal to axis at pos (RK4, both directions), cached.

    Binary little-endian: uint32 n_points, uint32 n_lines, float32 xyz[n_points*3],
    float32 speed[n_points], uint32 offsets[n_lines + 1].
    """
    st = path.stat()
    out = _cache_path("stream", str(path), st.st_mtime_ns, name, axis, pos, n_seeds,
                      max_steps, stride, "blocks", ext=".bin")
    if not _cached(out):
        with _building(out):
            if not out.is_file():
                _streamlines(path, name, axis, pos, n_seeds, max_steps, stride, out)
    return out


def _streamlines(path: Path, name: str, axis: int | None, pos: float | None,
                 n_seeds: int, max_steps: int, stride: int, out: Path) -> None:
    import vtk
    from vtk.util import numpy_support
    h = header(path)
    a = find_array(h, name)
    if a["ncomp"] != 3:
        raise ValueError(f"'{name}' is not a 3-component vector")
    axis, idx, dims, so, sp = _plane_geom(h, a, axis, pos)
    arr = volume_array(path, name)

    u, v = PLANE_AXES[axis]
    iu = np.unique(np.linspace(0, dims[u] - 1, n_seeds + 2).round().astype(int)[1:-1])
    iv = np.unique(np.linspace(0, dims[v] - 1, n_seeds + 2).round().astype(int)[1:-1])
    gv, gu = np.meshgrid(iv, iu, indexing="ij")
    vec = np.asarray(_take(arr, axis, idx), np.float32)[gv, gu]
    ok = np.isfinite(vec).all(axis=-1) & (np.abs(vec).sum(axis=-1) > 0)
    solid = _solid(path, h, a["assoc"], axis, idx)
    if solid is not None:
        ok &= ~solid[gv, gu]
    seeds = np.zeros((int(ok.sum()), 3))
    seeds[:, axis] = so[axis] + idx * sp[axis]
    seeds[:, u] = so[u] + gu[ok] * sp[u]
    seeds[:, v] = so[v] + gv[ok] * sp[v]

    pts = np.zeros((0, 3), np.float32)
    speed = np.zeros(0, np.float32)
    offsets = np.zeros(1, np.uint32)
    if len(seeds):
        if isinstance(arr, Refined):
            stride = max(stride, int(np.ceil((np.prod(arr.shape[:3]) / _ISO_MAX) ** (1 / 3))))
        sl = (slice(None, None, stride),) * 3
        sub = np.asarray(arr[sl], np.float32)
        nz, ny, nx = sub.shape[:3]
        img = vtk.vtkImageData()
        img.SetDimensions(nx, ny, nz)
        img.SetOrigin(*so)
        img.SetSpacing(*(s * stride for s in sp))
        va = numpy_support.numpy_to_vtk(np.nan_to_num(sub.reshape(-1, 3)), deep=True)
        va.SetName("v")
        img.GetPointData().SetVectors(va)
        src = vtk.vtkPolyData()
        sp_pts = vtk.vtkPoints()
        sp_pts.SetData(numpy_support.numpy_to_vtk(seeds, deep=True))
        src.SetPoints(sp_pts)
        tr = vtk.vtkStreamTracer()
        tr.SetInputData(img)
        tr.SetSourceData(src)
        tr.SetIntegratorTypeToRungeKutta4()
        tr.SetIntegrationDirectionToBoth()
        tr.SetIntegrationStepUnit(vtk.vtkStreamTracer.CELL_LENGTH_UNIT)
        tr.SetInitialIntegrationStep(0.5)
        tr.SetMaximumNumberOfSteps(max_steps)
        tr.SetMaximumPropagation(float(np.linalg.norm(np.array(dims) * np.array(sp))) * 4)
        tr.SetTerminalSpeed(1e-12)
        tr.Update()
        o = tr.GetOutput()
        if o.GetNumberOfPoints() and o.GetNumberOfLines():
            lines = o.GetLines()
            conn = numpy_support.vtk_to_numpy(lines.GetConnectivityArray())
            offsets = numpy_support.vtk_to_numpy(lines.GetOffsetsArray()).astype(np.uint32)
            allp = numpy_support.vtk_to_numpy(o.GetPoints().GetData())
            pts = allp[conn].astype(np.float32)
            vv = numpy_support.vtk_to_numpy(o.GetPointData().GetArray("v"))[conn]
            speed = np.linalg.norm(vv, axis=1).astype(np.float32)
    _publish(out, [np.array([len(pts), len(offsets) - 1], "<u4").tobytes(),
                   np.ascontiguousarray(pts, "<f4").tobytes(), np.ascontiguousarray(speed, "<f4").tobytes(),
                   np.ascontiguousarray(offsets, "<u4").tobytes()])
