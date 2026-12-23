"""The reactor of each case: the vessel a simulation models, named by the user before the
first calculation runs on it, chosen from the reactor list of the Mixing Lab app
(config.REACTORS_CSV) or typed in.

The name belongs to the case, not to a project: it is kept under the case uid in
DATA_DIR/case_reactors.json, so a case folder used by several projects is asked for
once and keeps its reactor when a project is rediscovered or relocated. A reactor taken
from the list is stored with its id and follows the list when it is renamed there.
"""
from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
from pathlib import Path

from app import config

NAME_MAX = 80
_lock = threading.RLock()
_listed: tuple[tuple, list[dict]] | None = None       # (file state, reactors of the list)
_stored: tuple[tuple, dict[str, dict]] | None = None  # (file state, uid -> {name, id?, by, at})


def _state(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _number(text: str | None) -> float | None:
    try:
        v = float(text) if text not in (None, "") else None
    except ValueError:
        return None
    return v if v is not None and v == v and abs(v) != float("inf") else None


def catalogue() -> dict:
    """The reactors of the Mixing Lab list: {reactors: [{id, name, owner, tag, location, type,
    scale, impeller, volume_l (largest working volume), min_volume_l, tank_diameter_m}], source, error}. The file is read again when
    it changes; without it the list is empty and names are typed in."""
    global _listed
    path = Path(config.REACTORS_CSV)
    state = _state(path)
    if state is None:
        return {"reactors": [], "source": str(path), "error": f"the reactor list {path} cannot be read"}
    with _lock:
        if _listed is None or _listed[0] != state:
            try:
                with open(path, newline="", encoding="utf-8-sig") as fh:
                    rows = list(csv.DictReader(fh))
            except (OSError, UnicodeDecodeError, csv.Error) as e:
                return {"reactors": [], "source": str(path), "error": f"the reactor list {path} cannot be read: {e}"}
            out, seen = [], set()
            for r in rows:
                rid, name = (r.get("reactor_id") or "").strip(), _tidy(r.get("reactor_name") or "")
                if not rid or not name or rid in seen:
                    continue
                seen.add(rid)
                out.append({"id": rid, "name": name[:NAME_MAX],
                            **{k: (r.get(src) or "").strip() for k, src in (
                                ("owner", "owner"), ("tag", "tag"), ("location", "location"), ("type", "type"),
                                ("scale", "scale"), ("impeller", "impeller_type"))},
                            "volume_l": _number(r.get("V_L_max")) or _number(r.get("V_L")),
                            "min_volume_l": _number(r.get("V_L_min")),
                            "tank_diameter_m": _number(r.get("D_tank_m"))})
            _listed = (state, out)
        return {"reactors": _listed[1], "source": str(path), "error": None}


def _tidy(name: str) -> str:
    """One line without control characters, single spaces."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", name).split())


def choice(raw: dict | None) -> dict | None:
    """A reactor as it is stored, from what the user chose: {id} = a reactor of the list (its
    name is the list's), {name} = a name typed in (linked to the list when it is the name of a
    reactor there); None, or neither of them = no reactor. ValueError for an unknown id or a
    name that is too long."""
    rid = ((raw or {}).get("id") or "").strip()
    name = _tidy((raw or {}).get("name") or "")
    listed = catalogue()["reactors"]
    if rid:
        hit = next((r for r in listed if r["id"] == rid), None)
        if hit is None:
            raise ValueError(f"'{rid}' is not a reactor of the Mixing Lab list")
        return {"id": hit["id"], "name": hit["name"]}
    if not name:
        return None
    if len(name) > NAME_MAX:
        raise ValueError(f"a reactor name has at most {NAME_MAX} characters")
    hit = next((r for r in listed if r["name"].lower() == name.lower()), None)
    return {"id": hit["id"], "name": hit["name"]} if hit else {"name": name}


def _path() -> Path:
    return config.DATA_DIR / "case_reactors.json"


def _load() -> dict[str, dict]:
    global _stored
    path = _path()
    state = _state(path)
    if state is None:
        return {}
    with _lock:
        if _stored is None or _stored[0] != state:
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                data = {}
            _stored = (state, data if isinstance(data, dict) else {})
        return _stored[1]


def of(uid: str | None) -> dict | None:
    """The reactor of a case, {name, id | None}, or None when none was given yet."""
    e = _load().get(uid or "")
    if not isinstance(e, dict) or not e.get("name"):
        return None
    rid = e.get("id")
    hit = next((r for r in catalogue()["reactors"] if r["id"] == rid), None) if rid else None
    return {"name": hit["name"] if hit else e["name"], "id": rid or None}


def assign(changes: dict[str, dict | None], user: str | None) -> None:
    """Set (or with None remove) the reactor of the cases with these uids; `changes` values
    come from choice()."""
    global _stored
    if not changes:
        return
    with _lock:
        data = dict(_load())
        for uid, value in changes.items():
            if value is None:
                data.pop(uid, None)
            else:
                data[uid] = {**value, "by": user or "", "at": time.time()}
        path = _path()
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, path)
        _stored = None
