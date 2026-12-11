"""MP4 movies of the Viewer: the browser draws every frame (2D / 3D pane with legend, or the
whole grid of panes) and posts it here in order; the frames are piped into one ffmpeg process
per movie (H.264, yuv420p, +faststart), and the finished file is fetched once and then removed.

POST /api/movie {fps, name} -> {id}; POST /api/movie/{id}/frame?index=n (body = one PNG or JPEG
image); POST /api/movie/{id}/finish -> {frames, bytes}; GET /api/movie/{id}/file (attachment,
removed after sending); DELETE /api/movie/{id} (cancel). A movie belongs to the user who started
it; one left alone for IDLE_S is stopped and removed."""
from __future__ import annotations

import asyncio
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app import config
from app.auth import Identity, require_user

router = APIRouter(prefix="/api/movie", tags=["movie"])

MAX_FRAMES = 5000
MAX_FRAME_BYTES = 40 * 1024 ** 2
MAX_PER_USER = 2
MAX_OPEN = 6
IDLE_S = 15 * 60
FINISH_S = 600


def _root() -> Path:
    return config.CACHE_DIR / "movie"


@lru_cache(maxsize=1)
def _ffmpeg() -> tuple[str, list[str]] | None:
    """ffmpeg and the encoder arguments: H.264 (libx264) when available, else MPEG-4 part 2."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    try:
        enc = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if re.search(r"\blibx264\b", enc):
        return exe, ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]
    return exe, ["-c:v", "mpeg4", "-q:v", "2", "-pix_fmt", "yuv420p"]


@dataclass
class _Movie:
    id: str
    user: str
    name: str
    dir: Path
    proc: subprocess.Popen
    frames: int = 0
    touched: float = field(default_factory=time.monotonic)
    finished: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def out(self) -> Path:
        return self.dir / "movie.mp4"

    def log_tail(self) -> str:
        try:
            return (self.dir / "ffmpeg.log").read_text(errors="replace").strip()[-600:]
        except OSError:
            return ""


_movies: dict[str, _Movie] = {}
_guard = threading.Lock()


def _drop(m: _Movie) -> None:
    """Stop the encoder and remove the movie's folder."""
    with _guard:
        _movies.pop(m.id, None)
    if m.proc.poll() is None:
        m.proc.kill()
        try:
            m.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    if m.proc.stdin and not m.proc.stdin.closed:
        try:
            m.proc.stdin.close()
        except OSError:
            pass
    shutil.rmtree(m.dir, ignore_errors=True)


def _reap() -> None:
    now = time.monotonic()
    with _guard:
        old = [m for m in _movies.values() if now - m.touched > IDLE_S]
    for m in old:
        _drop(m)


def clear_all() -> None:
    """At start-up: movies of an earlier run cannot be finished any more."""
    shutil.rmtree(_root(), ignore_errors=True)


def _get(mid: str, me: Identity) -> _Movie:
    m = _movies.get(mid)
    if m is None or m.user != me.user:
        raise HTTPException(404, "no such movie (finished, cancelled or left alone too long)")
    m.touched = time.monotonic()
    return m


def _safe_name(name: str) -> str:
    s = re.sub(r"[^\w.-]+", "_", name).strip("._")[:120]
    return s.removesuffix(".mp4") or "movie"


class NewMovie(BaseModel):
    fps: float = Field(10, gt=0, le=60)
    name: str = "movie"


@router.post("")
def start(body: NewMovie, me: Identity = Depends(require_user)) -> dict:
    _reap()
    ff = _ffmpeg()
    if ff is None:
        raise HTTPException(501, "ffmpeg is not installed on the server")
    with _guard:
        if sum(m.user == me.user for m in _movies.values()) >= MAX_PER_USER:
            raise HTTPException(429, f"at most {MAX_PER_USER} movies at a time: finish or cancel one first")
        if len(_movies) >= MAX_OPEN:
            raise HTTPException(429, "the server is busy recording other movies: try again later")
    mid = secrets.token_hex(8)
    d = _root() / mid
    d.mkdir(parents=True, exist_ok=True)
    exe, codec = ff
    # frames of odd width or height are padded by one pixel (yuv420p needs even sizes)
    argv = [exe, "-hide_banner", "-loglevel", "error", "-f", "image2pipe", "-framerate", f"{body.fps:g}",
            "-i", "-", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", *codec, "-movflags", "+faststart",
            "-y", str(d / "movie.mp4")]
    with open(d / "ffmpeg.log", "wb") as log:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log, cwd=d)
    m = _Movie(mid, me.user, _safe_name(body.name), d, proc)
    with _guard:
        _movies[mid] = m
    return {"id": mid}


async def _body(request: Request) -> bytes:
    n = request.headers.get("content-length")
    if n and int(n) > MAX_FRAME_BYTES:
        raise HTTPException(413, f"a frame may have at most {MAX_FRAME_BYTES // 1024 ** 2} MB")
    out = bytearray()
    async for chunk in request.stream():
        out += chunk
        if len(out) > MAX_FRAME_BYTES:
            raise HTTPException(413, f"a frame may have at most {MAX_FRAME_BYTES // 1024 ** 2} MB")
    return bytes(out)


def _write(m: _Movie, index: int, data: bytes) -> int:
    with m.lock:
        if m.finished:
            raise HTTPException(409, "the movie is already finished")
        if index != m.frames:
            raise HTTPException(409, f"frame {index} sent, frame {m.frames} expected (frames must come in order)")
        if m.frames >= MAX_FRAMES:
            raise HTTPException(413, f"a movie may have at most {MAX_FRAMES} frames")
        try:
            m.proc.stdin.write(data)
            m.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            m.proc.wait(timeout=10)
            raise HTTPException(422, f"the encoder stopped: {m.log_tail() or 'no message'}")
        m.frames += 1
        return m.frames


@router.post("/{mid}/frame")
async def frame(mid: str, request: Request, index: int, me: Identity = Depends(require_user)) -> dict:
    m = _get(mid, me)
    data = await _body(request)
    if not data.startswith((b"\x89PNG", b"\xff\xd8")):
        raise HTTPException(422, "a frame must be a PNG or JPEG image")
    frames = await asyncio.to_thread(_write, m, index, data)
    return {"frames": frames}


def _finish(m: _Movie) -> dict:
    with m.lock:
        if not m.finished:
            m.finished = True
            m.proc.stdin.close()
    try:
        rc = m.proc.wait(timeout=FINISH_S)
    except subprocess.TimeoutExpired:
        _drop(m)
        raise HTTPException(504, "the encoder did not finish in time")
    if rc != 0 or not m.out.is_file():
        msg = m.log_tail() or f"exit code {rc}"
        _drop(m)
        raise HTTPException(422, f"encoding failed: {msg}")
    return {"frames": m.frames, "bytes": m.out.stat().st_size}


@router.post("/{mid}/finish")
async def finish(mid: str, me: Identity = Depends(require_user)) -> dict:
    m = _get(mid, me)
    if m.frames == 0:
        _drop(m)
        raise HTTPException(422, "no frames were recorded")
    return await asyncio.to_thread(_finish, m)


@router.get("/{mid}/file")
def file(mid: str, me: Identity = Depends(require_user)):
    m = _get(mid, me)
    if not m.finished or m.proc.poll() is None or not m.out.is_file():
        raise HTTPException(409, "the movie is not finished yet")
    return FileResponse(m.out, media_type="video/mp4", filename=f"{m.name}.mp4",
                        background=BackgroundTask(_drop, m))


@router.delete("/{mid}")
def cancel(mid: str, me: Identity = Depends(require_user)) -> dict:
    _drop(_get(mid, me))
    return {"cancelled": mid}
