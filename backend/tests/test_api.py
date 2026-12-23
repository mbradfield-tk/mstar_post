"""API tests on a synthetic M-Star layout (run: python3 -m pytest -q backend/tests)."""
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pv = pytest.importorskip("pyvista")
vtk = pytest.importorskip("vtk")

from app import auth, config, jobs  # noqa: E402

PASSWORD = "pw"  # the patched password check accepts any user with this password


def login(c, user: str) -> None:
    r = c.post("/api/login", json={"user": user, "password": PASSWORD})
    assert r.status_code == 200, r.text


def logout(c) -> None:
    c.post("/api/logout")
    c.cookies.clear()

FLUID_HEADER = ["Time [s]", "Fluid Volume [m^3]", "Mean Velocity [m/s]",
                "Mean Energy Dissipation Rate [W/kg]"]


def write_vti(path: Path, dims, origin, raw: bool, t: float) -> np.ndarray:
    """ImageData with cell arrays; raw=True mimics M-Star (uncompressed, appended raw)."""
    img = pv.ImageData(dimensions=[d + 1 if d > 0 else 1 for d in dims],
                       origin=origin, spacing=(0.01, 0.01, 0.01))
    n = img.n_cells
    vel = np.zeros((n, 3), np.float32)
    vel[:, 0] = np.arange(n, dtype=np.float32)
    img.cell_data["Velocity Vector (m/s)"] = vel
    frac = np.ones(n, np.float32)
    frac[:5] = 0.0  # "solid" cells
    img.cell_data["Fluid 1 (Water) Volume Fraction (-)"] = frac
    img.cell_data["Fluid 2 (Oil) Volume Fraction (-)"] = np.zeros(n, np.float32)
    img.field_data["TIME"] = np.array([t])
    path.parent.mkdir(parents=True, exist_ok=True)
    w = vtk.vtkXMLImageDataWriter()
    w.SetFileName(str(path))
    w.SetInputData(img)
    if raw:
        w.SetDataModeToAppended()
        w.EncodeAppendedDataOff()
        w.SetCompressorTypeToNone()
        w.SetHeaderTypeToUInt64()
    w.Write()
    return vel[:, 0].reshape(dims[::-1] if all(dims) else
                             tuple(max(d, 1) for d in dims)[::-1])


def make_case(case: Path, raw: bool = True) -> None:
    (case / "input.xml").parent.mkdir(parents=True, exist_ok=True)
    (case / "input.xml").write_text(
        "<input><system><dx>0.01</dx><dt>0.001</dt></system></input>")
    stats = case / "out" / "Stats"
    stats.mkdir(parents=True)
    t = np.arange(0, 4.0001, 0.1)
    with open(stats / "Fluid.txt", "w") as fh:
        fh.write("\t".join(FLUID_HEADER) + "\n")
        for ti in t:
            fh.write(f"{ti:g}\t0.001\t{0.1 if ti > 1 else ti / 10:g}\t1\n")
    out = case / "out" / "Output"
    for ti in (1.0, 2.0):
        write_vti(out / "Volume" / "block0" / f"Volume.{ti:.5e}.vti", (6, 5, 4),
                  (0, 0, 0), raw, ti)
        write_vti(out / "SliceY_0.020" / "block0" / f"Slice.{ti:.5e}.vti", (6, 0, 4),
                  (0, 0.02, 0), raw, ti)
        s = pv.Sphere(radius=0.01, center=(0.03, 0.02, 0.02))
        s.field_data["TIME"] = np.array([ti])
        (out / "VolumeVOFSurface" / "block0").mkdir(parents=True, exist_ok=True)
        s.save(out / "VolumeVOFSurface" / "block0" / f"VOFSurface.{ti:.5e}.vtp")
    pv.Cube().save(case / "Vessel.stl")


@pytest.fixture
def client(tmp_path, monkeypatch):
    root = tmp_path / "data"
    make_case(root / "R1" / "caseA")
    make_case(root / "R1" / "caseB", raw=False)
    make_case(root / "R2" / "caseA")
    monkeypatch.setattr(config, "ROOTS", [root.resolve()])
    monkeypatch.setattr(config, "WRITE_ROOTS", [root.resolve()])
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "app")
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "app" / "projects")
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "app" / "cache")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app" / "jobs.db")
    monkeypatch.setattr(config, "SECRET_PATH", tmp_path / "app" / "secret.key")
    monkeypatch.setattr(config, "HELPER_MODE", "direct")
    # no reactor list on the test machine, and the tests run their jobs without naming reactors
    # (test_reactor_of_each_case switches both on)
    monkeypatch.setattr(config, "REACTORS_CSV", tmp_path / "no_reactors.csv")
    monkeypatch.setattr(config, "REQUIRE_REACTOR", False)
    monkeypatch.setattr(auth, "verify_password", lambda u, p: (p == PASSWORD, "" if p == PASSWORD else "bad password"))
    auth._fail_log.clear()
    (tmp_path / "app").mkdir()
    from fastapi.testclient import TestClient

    from app.main import app
    jobs.manager.__init__()
    with TestClient(app) as c:
        c.root = root.resolve()
        login(c, "tester")
        yield c


def snapshot(root: Path) -> list:
    return sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*"))


def test_tunnel_identity(tmp_path, monkeypatch):
    """The owner of a loopback client socket is found in /proc/net/tcp (SSH tunnel login)."""
    import os
    import socket
    monkeypatch.setattr(config, "SECRET_PATH", tmp_path / "secret.key")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname())
    conn, _ = srv.accept()
    try:
        ip, port = cli.getsockname()
        assert auth._socket_uid(ip, port, srv.getsockname()[1]) == os.getuid()
        assert auth._socket_uid(ip, port, srv.getsockname()[1] + 1 if srv.getsockname()[1] < 65535 else 1) is None
    finally:
        conn.close(); cli.close(); srv.close()
    assert auth.read_token(auth.make_token("ann")) == "ann"
    assert auth.read_token(auth.make_token("ann")[:-2] + "zz") is None


def test_helpers_as_user(client, tmp_path, monkeypatch):
    """Hosted mode: file operations and jobs go through the helpers as the logged-in
    user. A fake sudo (drops "-u <user>", runs the helper as us) exercises the protocol."""
    import os
    import stat as st
    hd = tmp_path / "helpers"
    hd.mkdir()
    for src, dst in (("fs_helper.py", "fs"), ("run_helper.py", "run")):
        (hd / dst).write_text((config.HELPER_SRC / src).read_text())
        os.chmod(hd / dst, 0o755)
    fake = tmp_path / "fakesudo"
    fake.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n")  # sudo -u USER cmd... -> cmd...
    os.chmod(fake, 0o755)
    conf = tmp_path / "helper.conf"
    conf.write_text(json.dumps({"tasks": {"stats_summary": [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY)]},
                                "interpreters": [sys.executable]}))
    monkeypatch.setenv("MSTAR_POST_HELPER_CONF", str(conf))
    monkeypatch.setattr(config, "HELPER_DIR", hd)
    monkeypatch.setattr(config, "HELPER_MODE", "sudo")
    monkeypatch.setattr(config, "SUDO", [str(fake)])
    # "tester" is not the server account -> helper path
    assert client.get("/api/fs/whoami").json() == {"uid": os.getuid(), "user": auth.server_account(), "mode": "sudo"}
    b = client.get("/api/fs/browse", params={"path": str(client.root)}).json()
    assert [e["name"] for e in b["entries"]] == ["R1", "R2"]
    assert client.post("/api/fs/mkdirs", json={"parent": str(client.root / "R2"), "names": ["viahelper"]}).json()["created"] == ["viahelper"]
    assert (client.root / "R2" / "viahelper").is_dir()
    assert client.get("/api/fs/read", params={"path": str(client.root / "R1" / "caseA" / "input.xml")}).json()["text"].startswith("<input>")
    assert client.get("/api/fs/browse", params={"path": "/etc"}).status_code == 403
    # streaming ops through the helper process: upload (put) and download (cat, also zipped)
    r = client.post("/api/fs/upload", data={"parent": str(client.root / "R2")},
                    files=[("files", ("h.bin", bytes(range(256)) * 5000, "application/octet-stream"))]).json()
    assert r["saved"] == [{"name": "h.bin", "bytes": 1280000}] and (client.root / "R2" / "h.bin").stat().st_size == 1280000
    r = client.get("/api/fs/download", params={"path": str(client.root / "R2" / "h.bin")})
    assert r.status_code == 200 and len(r.content) == 1280000 and r.content[:3] == b"\x00\x01\x02"
    assert client.get("/api/fs/download", params={"path": "/etc/passwd"}).status_code == 403
    import io, zipfile
    r = client.get("/api/fs/download", params={"path": [str(client.root / "R2" / "h.bin"), str(client.root / "R1" / "caseA" / "input.xml")]})
    assert zipfile.ZipFile(io.BytesIO(r.content)).namelist() == ["h.bin", "input.xml"]
    p = client.post("/api/projects", json={"name": "hosted", "root": str(client.root)}).json()
    assert all(c["id_written"] for c in p["cases"])  # marker written through the helper
    run_dir = config.PROJECTS_DIR / p["id"] / "runs"
    j = client.post(f"/api/projects/{p['id']}/run", json={"task": "stats_summary", "params": {"time": 1.5}}).json()
    j = wait(client, j["id"])
    log = client.get(f"/api/jobs/{j['id']}/log").json()["text"]
    assert j["status"] == "done", log
    assert "/run --task stats_summary --" in log and (Path(j["run_dir"]) / "batch_summary_means.csv").is_file()
    assert st.S_IMODE(Path(j["run_dir"]).stat().st_mode) == 0o2775
    assert run_dir.is_dir()
    # a step that names its launcher (the images step of calc_ua / cfd_zoner jobs) runs under it:
    # calc_ua itself is not in this helper.conf, so the task's own launcher would refuse the step
    step = [{"argv": [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY), j["run_dir"], "--rename-body"],
             "launcher": "stats_summary"}]
    other = run_dir / "manual"
    jobs.make_shared_dir(other)
    j2 = wait(client, client.portal.call(jobs.manager.submit, p["id"], "calc_ua", "manual", step, other, {}, "tester")["id"])
    log2 = client.get(f"/api/jobs/{j2['id']}/log").json()["text"]
    assert j2["status"] == "done" and "/run --task stats_summary --" in log2, log2
    # a guest never triggers helper calls
    logout(client)
    assert client.get(f"/api/projects/{p['id']}").status_code == 200


def test_task_registry_base_and_addons(client):
    from app import tasks as T
    ts = {t["id"]: t for t in client.get("/api/tasks").json()}
    assert ts["stats_summary"]["group"] == "base" and ts["dispersion"]["group"] == "addon"
    assert not any(p["name"] in ("dispersion", "uniformity") for p in ts["stats_summary"]["params"])
    p = {"id": "x", "single": False, "root": "/r", "ref_case": "a"}
    cases = [{"id": "a", "path": "/r/a"}]
    base = T.STATS.build(p, cases, T.coerce(T.STATS, {}), Path("/tmp/run"))
    assert "--dispersion" not in base[0]["argv"] and "--addons-only" not in base[0]["argv"] and "--plot" not in base[0]["argv"]
    disp = T.DISPERSION.build(p, cases, T.coerce(T.DISPERSION, {"sigma": 0.03}), Path("/tmp/run"))
    a = disp[0]["argv"]
    assert {"--dispersion", "--uniformity", "--addons-only"} <= set(a) and "--plot" not in a and a[a.index("--sigma") + 1] == "0.03"
    only = T.DISPERSION.build(p, cases, T.coerce(T.DISPERSION, {"uniformity": False}), Path("/tmp/run"))
    assert "--uniformity" not in only[0]["argv"]
    # the dispersion add-on runs the stats script, so the root launcher uses that task id
    assert "stats_summary" in jobs.launcher_argv("dispersion", a, "bob") and "dispersion" not in jobs.launcher_argv("dispersion", a, "bob")[:8]


def test_image_options_of_the_tasks(tmp_path):
    """Every calculation can write images: the stats script takes the options itself, a job of
    another script gets a last step that draws them under the stats_summary launcher."""
    from app import tasks as T
    p = {"id": "x", "name": "Proj", "program": "TAK-1", "single": False, "root": "/r", "ref_case": "a"}
    cases = [{"id": "a", "path": "/r/a"}, {"id": "b/c", "path": "/elsewhere/c"}]
    a = T.STATS.build(p, cases, T.coerce(T.STATS, {"image_fields": 'velocity "energy dissipation"', "image_y": 0.1,
                                                   "image_range": "shared"}), tmp_path)[0]["argv"]
    assert "--images" in a and a[a.index("--image-fields") + 1:][:2] == ["velocity", "energy dissipation"]
    assert a[a.index("--image-y") + 1] == "0.1" and a[a.index("--image-range") + 1] == "shared"
    assert a[a.index("--image-project") + 1] == "Proj, TAK-1" and "--image-average" not in a
    off = T.STATS.build(p, cases, T.coerce(T.STATS, {"images": False}), tmp_path)[0]["argv"]
    assert not any(x.startswith("--image") for x in off)
    for task, raw in ((T.DISPERSION, {"image_average": True}), (T.GAS_LIQUID, {"diffusivity": 2e-9, "image_average": True})):
        a = task.build(p, cases, T.coerce(task, raw), tmp_path)[0]["argv"]
        assert "--images" in a and "--image-average" in a and "--image-fields" not in a  # the script's own choice of fields
    ua = T.UA.build(p, cases, T.coerce(T.UA, {}), tmp_path)
    step = ua[-1]
    assert len(ua) == 3 and step["launcher"] == "stats_summary" and step["continue_on_error"] and step["label"] == "Images"
    a = step["argv"]
    assert a[:2] == [config.STATS_SUMMARY_PY, str(config.STATS_SUMMARY)] and "--images-only" in a and "--images" not in a
    assert a[a.index("--output-root") + 1] == str(tmp_path) and {"--case-dir=a=/r/a", "--case-dir=b/c=/elsewhere/c"} <= set(a)
    assert a[a.index("--image-series") + 1].startswith("--")  # no names: no Stats figure in an add-on's images
    assert a[a.index("--image-fields") + 1] == "temperature" and a[a.index("--image-csv") + 1] == "ua.csv"
    assert len(T.UA.build(p, cases, T.coerce(T.UA, {"images": False}), tmp_path)) == 2
    z = T.ZONER.build(p, cases, T.coerce(T.ZONER, {"variable": "edr velocity", "image_fields": ""}), tmp_path)[-1]["argv"]
    assert z[z.index("--image-fields") + 1:][:2] == ["energy dissipation rate", "velocity magnitude"]
    assert z[z.index("--image-csv") + 1] == "time_trace.csv"
    with pytest.raises(Exception) as e:
        T.coerce(T.STATS, {"image_fields": "--output-root /elsewhere"})
    assert e.value.status_code == 422


def test_images_of_a_run_and_their_zip(client):
    """A run writes its figures to <case output>/images; the run list names them, they are
    served as files and as one zipped folder (per case the newest run named wins)."""
    import io
    import zipfile
    pytest.importorskip("matplotlib")
    p = client.post("/api/projects", json={"name": "img", "root": str(client.root)}).json()
    before = snapshot(client.root)
    j = wait(client, client.post(f"/api/projects/{p['id']}/run", json={
        "task": "stats_summary", "params": {"time": 1.5, "image_fields": "velocity"}}).json()["id"])
    assert j["status"] == "done", client.get(f"/api/jobs/{j['id']}/log").json()["text"]
    assert snapshot(client.root) == before  # the case folders are only read
    run = client.get(f"/api/projects/{p['id']}/runs").json()[0]
    per_case = ["field_Velocity_Magnitude.png", "timeseries_stats.png"]
    assert run["images"] == sorted([f"{c}/images/{f}" for c in ("R1/caseA", "R1/caseB", "R2/caseA") for f in per_case]
                                   + ["images/summary_table.png"])
    r = client.get(f"/api/projects/{p['id']}/file", params={"path": f"{run['path']}/R1/caseA/images/{per_case[0]}"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    url = f"/api/projects/{p['id']}/images/zip"
    logout(client)  # guests may look at results
    r = client.get(url, params={"run": run["name"]})
    assert r.status_code == 200 and f'filename="{p["id"]}_images.zip"' in r.headers["content-disposition"]
    root = f"{p['id']}_images"
    # two cases are called caseA: their folders carry the whole id; the run's own table sits at the top
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == sorted(
        [f"{root}/{c}/{f}" for c in ("R1_caseA", "caseB", "R2_caseA") for f in per_case] + [f"{root}/summary_table.png"])
    one = client.get(url, params={"run": run["name"], "name": per_case[0], "case": ["R1/caseB", "R2/caseA"]})
    assert f'filename="{root}_field_Velocity_Magnitude.zip"' in one.headers["content-disposition"]
    # of the cases asked for only one is called caseA: its folder name is enough
    assert zipfile.ZipFile(io.BytesIO(one.content)).namelist() == [f"{root}/caseB/{per_case[0]}", f"{root}/caseA/{per_case[0]}"]
    assert client.get(url, params={"run": run["name"], "name": "nothing.png"}).status_code == 404
    assert client.get(url, params={"run": "nope"}).status_code == 404
    assert client.get(url, params={"run": "../project.json"}).status_code in (403, 404)
    # a newer run of one case without images: the older run still provides them; with images: it wins
    login(client, "tester")
    j2 = wait(client, client.post(f"/api/projects/{p['id']}/run", json={
        "task": "stats_summary", "cases": ["R1/caseB"], "params": {"time": 1.5, "images": False}}).json()["id"])
    newer = Path(j2["run_dir"])
    assert not (newer / "R1" / "caseB" / "images").exists() and not (newer / "images").exists()
    both = client.get(url, params={"run": [newer.name, run["name"]], "case": ["R1/caseB"], "name": per_case[1]})
    assert zipfile.ZipFile(io.BytesIO(both.content)).namelist() == [f"{root}/caseB/{per_case[1]}"]
    (newer / "R1" / "caseB" / "images").mkdir()
    (newer / "R1" / "caseB" / "images" / "field_New.png").write_bytes(b"png")
    both = client.get(url, params={"run": [newer.name, run["name"]], "case": ["R1/caseB"]})
    assert zipfile.ZipFile(io.BytesIO(both.content)).namelist() == [f"{root}/summary_table.png", f"{root}/caseB/field_New.png"]


def test_reactor_of_each_case(client, tmp_path, monkeypatch):
    """A calculation runs only on cases whose reactor is named: chosen from the Mixing Lab list
    or typed in, kept per case (uid) for later runs and other projects, passed on to the script."""
    import csv
    listed = tmp_path / "reactors.csv"

    def write(first: str) -> None:
        listed.write_text("reactor_id,reactor_name,owner,tag,location,type,scale,D_tank_m,impeller_type,V_L_min,V_L_max,V_L\n"
                          f"RX-001,{first},Cambrex,R-1,Charles City,Batch,Manufacturing,1.37,Hydrofoil,777,4154,4542\n"
                          "RX-002,Lab 2 L,Takeda,,Boston,Batch,Lab,0.13,Pitched blade,,,2\n"
                          ",No id,Takeda,,Boston,Batch,Lab,0.1,,,,1\n")

    write("Cambrex R-1")
    monkeypatch.setattr(config, "REACTORS_CSV", listed)
    monkeypatch.setattr(config, "REQUIRE_REACTOR", True)
    r = client.get("/api/reactors").json()
    assert r["required"] is True and r["error"] is None and [x["id"] for x in r["reactors"]] == ["RX-001", "RX-002"]
    assert r["reactors"][0] == {"id": "RX-001", "name": "Cambrex R-1", "owner": "Cambrex", "tag": "R-1", "location": "Charles City",
                                "type": "Batch", "scale": "Manufacturing", "impeller": "Hydrofoil", "volume_l": 4154.0,
                                "min_volume_l": 777.0, "tank_diameter_m": 1.37}
    assert r["reactors"][1]["volume_l"] == 2.0  # no maximum given: the nominal volume
    p = client.post("/api/projects", json={"name": "rx", "root": str(client.root)}).json()
    pid = p["id"]
    assert [c["reactor"] for c in p["cases"]] == [None, None, None]
    run = lambda **body: client.post(f"/api/projects/{pid}/run", json={"task": "stats_summary", "params": {"time": 1.5, "images": False}, **body})  # noqa: E731
    r = run()
    assert r.status_code == 422 and "3 of 3 case(s) have no reactor" in r.json()["detail"] and "R1/caseA" in r.json()["detail"]
    assert client.get(f"/api/projects/{pid}/runs").json() == []
    # from the list (by id), typed in, and typed in as a name of the list (then linked to it)
    patch = lambda reactors: client.patch(f"/api/projects/{pid}", json={"reactors": reactors})  # noqa: E731
    p = patch({"R1/caseA": {"id": "RX-001", "name": "ignored"}, "R1/caseB": {"name": "  My   glass\treactor "}}).json()
    assert [c["reactor"] for c in p["cases"]] == [{"name": "Cambrex R-1", "id": "RX-001"}, {"name": "My glass reactor", "id": None}, None]
    assert patch({"R2/caseA": {"name": "lab 2 l"}}).json()["cases"][2]["reactor"] == {"name": "Lab 2 L", "id": "RX-002"}
    assert patch({"R2/caseA": None}).json()["cases"][2]["reactor"] is None  # only the cases named change
    assert [c["reactor"] is not None for c in client.get(f"/api/projects/{pid}").json()["cases"]] == [True, True, False]
    for bad in ({"R1/caseA": {"id": "RX-999"}}, {"nope": {"name": "x"}}, {"R1/caseA": {"name": "x" * 81}}):
        assert patch(bad).status_code == 422, bad
    assert patch({"R1/caseA": {"name": ""}}).json()["cases"][0]["reactor"] is None  # an empty name = none
    patch({"R1/caseA": {"id": "RX-001"}})
    # the cases with a reactor run, and the script is told their names
    r = run()
    assert r.status_code == 422 and "1 of 3 case(s)" in r.json()["detail"] and "R2/caseA" in r.json()["detail"]
    j = wait(client, run(cases=["R1/caseA", "R1/caseB"]).json()["id"])
    assert j["status"] == "done", client.get(f"/api/jobs/{j['id']}/log").json()["text"]
    assert j["params"]["reactors"] == {"R1/caseA": "Cambrex R-1", "R1/caseB": "My glass reactor"}
    a = j["commands"][0]["argv"]
    assert "--case-reactor=R1/caseA=Cambrex R-1" in a and "--case-reactor=R1/caseB=My glass reactor" in a
    with open(Path(j["run_dir"]) / "batch_summary_settings.csv", newline="") as fh:
        assert [(x["case"], x["Reactor"]) for x in csv.DictReader(fh)] == [("R1/caseA", "Cambrex R-1"), ("R1/caseB", "My glass reactor")]
    # the reactor belongs to the case: another project on the same folders has it, a rediscovery keeps it
    other = client.post("/api/projects", json={"name": "rx2", "root": str(client.root / "R1")}).json()
    assert [c["reactor"] and c["reactor"]["name"] for c in other["cases"]] == ["Cambrex R-1", "My glass reactor"]
    assert [c["reactor"] is not None for c in client.post(f"/api/projects/{pid}/rediscover").json()["cases"]] == [True, True, False]
    assert {c["name"]: c["reactor"] and c["reactor"]["name"] for c in client.get("/api/cases", params={"details": False}).json()
            if "R1" in c["path"]} == {"caseA": "Cambrex R-1", "caseB": "My glass reactor"}
    # a reactor renamed in the list is shown under its new name; without the list the stored name stays
    write("Cambrex R-1 (new agitator)")
    assert client.get(f"/api/projects/{pid}").json()["cases"][0]["reactor"] == {"name": "Cambrex R-1 (new agitator)", "id": "RX-001"}
    listed.unlink()
    assert client.get("/api/reactors").json()["reactors"] == [] and "cannot be read" in client.get("/api/reactors").json()["error"]
    assert client.get(f"/api/projects/{pid}").json()["cases"][0]["reactor"] == {"name": "Cambrex R-1", "id": "RX-001"}
    assert patch({"R2/caseA": {"name": "Typed without a list"}}).json()["cases"][2]["reactor"]["id"] is None
    # single-case projects name the reactor with --reactor; per-case jobs of other scripts in their images step
    from app import tasks as T
    one = T.STATS.build({"id": "s", "single": True, "root": "/r/a"}, [{"id": "a", "path": "/r/a", "reactor": "-5 L flask"}],
                        T.coerce(T.STATS, {}), tmp_path)[0]["argv"]
    assert "--reactor=-5 L flask" in one and not any(x.startswith("--case-reactor") for x in one)
    ua = T.UA.build({"id": "s", "single": False, "root": "/r"}, [{"id": "a", "path": "/r/a", "reactor": "R-9"}], T.coerce(T.UA, {}), tmp_path)
    assert "--case-reactor=a=R-9" in ua[-1]["argv"] and not any(x.startswith(("--reactor", "--case-reactor")) for x in ua[0]["argv"])
    # guests neither see the list nor change a reactor
    logout(client)
    assert client.get("/api/reactors").status_code == 401 and patch({"R2/caseA": None}).status_code == 401
    assert client.get(f"/api/projects/{pid}").json()["cases"][2]["reactor"]["name"] == "Typed without a list"


def test_task_values_are_checked_and_relocated_cases_keep_their_folder():
    from fastapi import HTTPException
    from app import tasks as T
    run = Path("/tmp/run")
    for task, raw in ((T.STATS, {"tol": "nan"}), (T.STATS, {"window": 0}), (T.STATS, {"tol": -0.1}),
                      (T.DISPERSION, {"workers": 0}), (T.DISPERSION, {"min_voxels": -8}),
                      (T.ZONER, {"time": "inf"}), (T.ZONER, {"n_zones": 1e400}),
                      (T.ZONER, {"variable": "edr --output-dir /elsewhere"}),
                      (T.STATS, {"means_vars": ["--plot-html"]})):
        with pytest.raises(HTTPException) as e:
            T.coerce(task, raw)
        assert e.value.status_code == 422, raw
    assert T.coerce(T.STATS, {"time": 0, "window": "0.5"})["window"] == 0.5
    # a case relocated on its own is no longer <root>/<id>: the script gets its folder
    p = {"id": "x", "single": False, "root": "/r", "ref_case": "a"}
    cases = [{"id": "a", "path": "/r/a"}, {"id": "g/b", "path": "/r/g/b_renamed"}]
    a = T.STATS.build(p, cases, T.coerce(T.STATS, {}), run)[0]["argv"]
    assert a[a.index("--cases") + 1:a.index("--cases") + 2] == ["a"] and "g/b" not in a
    assert "--case-dir=g/b=/r/g/b_renamed" in a
    only = T.STATS.build(p, cases[1:], T.coerce(T.STATS, {}), run)[0]["argv"]
    assert "--cases" not in only and "--case-dir=g/b=/r/g/b_renamed" in only
    one = T.STATS.build({**p, "single": True, "root": "/old/c"}, [{"id": "c", "path": "/new/c"}],
                        T.coerce(T.STATS, {}), run)[0]["argv"]
    assert "/new/c" in one and "/old/c" not in one


def test_zoner_writes_no_vti_unless_asked(monkeypatch):
    from app import jobs as J, tasks as T
    monkeypatch.setattr(J, "make_shared_dir", lambda d: None)
    p, cases = {"id": "x", "single": False, "root": "/r"}, [{"id": "a", "path": "/r/a"}]
    assert "--no-vti" in T.ZONER.build(p, cases, T.coerce(T.ZONER, {}), Path("/tmp/run"))[0]["argv"]
    assert "--no-vti" not in T.ZONER.build(p, cases, T.coerce(T.ZONER, {"vti": True}), Path("/tmp/run"))[0]["argv"]


def test_gas_liquid_task(client):
    from fastapi import HTTPException
    from app import tasks as T
    t = next(t for t in client.get("/api/tasks").json() if t["id"] == "gas_liquid")
    assert t["label"] == "Gas-Liquid Mass Transfer" and t["group"] == "addon"
    # the Run tab checks the selected cases against this case setting
    assert t["requires"]["setting"] == "Fluid model" and t["requires"]["value"] == "free surface"
    assert [o["value"] for p in t["params"] if p["name"] == "route" for o in p["options"]] == ["free-surface"]
    p = {"id": "x", "single": False, "root": "/r", "ref_case": "a"}
    cases = [{"id": "a", "path": "/r/a"}]
    a = T.GAS_LIQUID.build(p, cases, T.coerce(T.GAS_LIQUID, {"diffusivity": "2e-9"}), Path("/tmp/run"))[0]["argv"]
    assert a[a.index("--gas-liquid") + 1] == "free-surface" and a[a.index("--gas-diffusivity") + 1] == "2e-09"
    assert "--addons-only" in a and "--gas-no-local" not in a and "--gas-nu" not in a
    assert a[a.index("--cases") + 1] == "a" and a[a.index("--workers") + 1] == "4"
    stats_only = T.GAS_LIQUID.build(p, cases, T.coerce(T.GAS_LIQUID, {"diffusivity": 2e-9, "local": False,
                                                                     "reuse": False, "nu": 1e-6}), Path("/tmp/run"))
    assert {"--gas-no-local", "--no-reuse", "--gas-nu"} <= set(stats_only[0]["argv"])
    # the diffusivity has no default: a run without it (or with 0) is refused, not started
    assert next(p for p in t["params"] if p["name"] == "diffusivity")["required"] is True
    for missing in ({}, {"diffusivity": ""}, {"diffusivity": 0}):
        with pytest.raises(HTTPException) as e:
            T.GAS_LIQUID.build(p, cases, T.coerce(T.GAS_LIQUID, missing), Path("/tmp/run"))
        assert e.value.status_code == 422
    # same script as the base summary: the root launcher knows it under that task id
    assert "stats_summary" in jobs.launcher_argv("gas_liquid", a, "bob")


def test_guest_and_login(client):
    p = client.post("/api/projects", json={"name": "g", "root": str(client.root)}).json()
    assert client.get("/api/whoami").json()["user"] == "tester"
    logout(client)
    w = client.get("/api/whoami").json()
    assert w["user"] is None and w["method"] == "none"
    # guests read everything but change nothing
    assert client.get("/api/projects").status_code == 200
    assert client.get(f"/api/projects/{p['id']}").status_code == 200
    assert client.get("/api/cases").status_code == 200
    assert client.get("/api/fs/browse", params={"path": str(client.root)}).status_code == 401
    assert client.post("/api/projects", json={"name": "x", "root": str(client.root)}).status_code == 401
    assert client.patch(f"/api/projects/{p['id']}", json={"included": {"R1/caseA": False}}).status_code == 401
    assert client.post(f"/api/projects/{p['id']}/run", json={"task": "stats_summary"}).status_code == 401
    assert client.delete(f"/api/projects/{p['id']}").status_code == 401
    # wrong password, throttling, then a good login
    assert client.post("/api/login", json={"user": "tester", "password": "nope"}).status_code == 401
    for _ in range(4):
        client.post("/api/login", json={"user": "tester", "password": "nope"})
    assert client.post("/api/login", json={"user": "tester", "password": PASSWORD}).status_code == 429
    auth._fail_log.clear()
    login(client, "bob")
    assert client.get("/api/whoami").json() == {"user": "bob", "method": "password", "admin": False,
                                                 "password_login": False, "server_account": auth.server_account()}
    # bob may edit but not delete tester's project; the server account is an admin
    assert client.patch(f"/api/projects/{p['id']}", json={"included": {"R1/caseA": False}}).status_code == 200
    assert client.delete(f"/api/projects/{p['id']}").status_code == 403
    assert client.patch(f"/api/projects/{p['id']}", json={"owner": "bob"}).status_code == 403
    logout(client)
    login(client, auth.server_account())
    assert client.get("/api/whoami").json()["admin"]
    assert client.delete(f"/api/projects/{p['id']}").status_code == 200
    assert client.get("/api/fs/whoami").json()["mode"] == "direct"


def test_path_guard(client, tmp_path):
    assert client.get("/api/fs/list", params={"path": "/etc"}).status_code == 403
    r = client.get("/api/fs/list", params={"path": str(client.root / ".." / "app")})
    assert r.status_code == 403
    r = client.get("/api/fs/list", params={"path": str(client.root)})
    assert [e["name"] for e in r.json()["entries"]] == ["R1", "R2"]
    r = client.get("/api/fs/list", params={"path": str(client.root / "R1")})
    assert all(e["is_case"] for e in r.json()["entries"])


def test_browse_and_du(client):
    d = client.root / "R1" / "blob"
    d.mkdir()
    (d / "a.bin").write_bytes(b"x" * 5000)
    (d / "sub").mkdir()
    (d / "sub" / "b.bin").write_bytes(b"y" * 3000)
    r = client.get("/api/fs/browse", params={"path": str(d)}).json()
    assert [(e["name"], e["dir"], e["size"]) for e in r["entries"]] == [("a.bin", False, 5000), ("sub", True, None)]
    assert r["disk"]["total"] > 0 and r["parent"] == str(client.root / "R1")
    u = client.get("/api/fs/du", params={"path": str(d)}).json()
    assert (u["apparent"], u["files"], u["dirs"], u["truncated"]) == (8000, 2, 1, False)
    assert client.get("/api/fs/du", params={"path": str(d)}).json()["cached"]
    assert client.get("/api/fs/du", params={"path": "/etc"}).status_code == 403
    assert client.get("/api/fs/browse", params={"path": str(d / "a.bin")}).status_code == 422


def test_fs_read(client):
    d = client.root / "R1"
    (d / "log.txt").write_text("".join(f"line {i}\n" for i in range(100)))
    (d / "x.bin").write_bytes(b"\0\1ABC")
    (d / "p.png").write_bytes(b"\x89PNG\r\n")
    r = client.get("/api/fs/read", params={"path": str(d / "log.txt"), "limit": 14}).json()
    assert (r["text"], r["offset"], r["end"], r["binary"]) == ("line 0\nline 1\n", 0, 14, False)
    r = client.get("/api/fs/read", params={"path": str(d / "log.txt"), "limit": 8, "tail": True}).json()
    assert r["text"] == "line 99\n" and r["end"] == r["size"]
    r = client.get("/api/fs/read", params={"path": str(d / "x.bin")}).json()
    assert r["binary"] and r["text"].startswith("00000000  00 01 41 42 43") and r["text"].endswith("..ABC")
    r = client.get("/api/fs/image", params={"path": str(d / "p.png")})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert client.get("/api/fs/image", params={"path": str(d / "log.txt")}).status_code == 422
    # CAD preview: STL files come back as they are; other extensions are refused
    r = client.get("/api/fs/mesh", params={"path": str(client.root / "R1" / "caseA" / "Vessel.stl")})
    assert r.status_code == 200 and r.headers["content-type"].startswith("model/stl") and r.headers["x-mesh-source"] == "stl"
    assert len(r.content) == (client.root / "R1" / "caseA" / "Vessel.stl").stat().st_size
    assert client.get("/api/fs/mesh", params={"path": str(d / "log.txt")}).status_code == 422
    assert client.get("/api/fs/read", params={"path": "/etc/passwd"}).status_code == 403
    assert client.get("/api/fs/read", params={"path": str(d)}).status_code == 422


def test_fs_create_and_delete(client, monkeypatch):
    d = client.root / "R2"
    r = client.post("/api/fs/mkdirs", json={"parent": str(d), "names": ["1_A_10L", "2_B_10L", "caseA", "a/b", ".."]}).json()
    assert r["created"] == ["1_A_10L", "2_B_10L"]
    assert [s["name"] for s in r["skipped"]] == ["caseA", "a/b", ".."]
    assert (d / "1_A_10L").is_dir()
    assert client.post("/api/fs/file", json={"parent": str(d / "1_A_10L"), "name": "notes.txt",
                                              "content": "hi"}).status_code == 200
    assert (d / "1_A_10L" / "notes.txt").read_text() == "hi"
    assert client.post("/api/fs/file", json={"parent": str(d / "1_A_10L"), "name": "notes.txt"}).status_code == 409
    assert client.post("/api/fs/delete", json={"path": str(d / "1_A_10L")}).status_code == 409
    assert client.post("/api/fs/delete", json={"path": str(d / "1_A_10L"), "recursive": True}).status_code == 200
    assert not (d / "1_A_10L").exists()
    assert client.post("/api/fs/delete", json={"path": str(d / "2_B_10L")}).status_code == 200
    (d / "old").mkdir()
    (d / "taken").mkdir()
    r = client.post("/api/fs/rename", json={"path": str(d / "old"), "name": "new"})
    assert r.status_code == 200 and (d / "new").is_dir() and not (d / "old").exists()
    assert client.post("/api/fs/rename", json={"path": str(d / "new"), "name": "taken"}).status_code == 409
    assert client.post("/api/fs/rename", json={"path": str(d / "new"), "name": "a/b"}).status_code == 422
    assert client.post("/api/fs/rename", json={"path": str(client.root), "name": "x"}).status_code == 403
    # move: into an existing folder, never overwriting, not into itself, roots refused
    (d / "new" / "f.txt").write_text("x")
    (d / "taken" / "new").mkdir()
    r = client.post("/api/fs/move", json={"paths": [str(d / "new" / "f.txt"), str(d / "new"), str(d / "missing")],
                                          "dest": str(d / "taken")}).json()
    assert r["moved"] == [str(d / "taken" / "f.txt")] and (d / "taken" / "f.txt").is_file()
    assert [s["reason"][:10] for s in r["skipped"]] == ["already ex", "not found:"]
    r = client.post("/api/fs/move", json={"paths": [str(d / "new")], "dest": str(d / "new")}).json()
    assert "into itself" in r["skipped"][0]["reason"]
    r = client.post("/api/fs/move", json={"paths": [str(client.root)], "dest": str(d / "taken")}).json()
    assert r["moved"] == [] and r["skipped"][0]["reason"].startswith(("refusing", "outside"))
    assert client.post("/api/fs/move", json={"paths": [str(d / "new")], "dest": "/etc"}).status_code == 403
    # upload (never overwrites unless asked) and download (single file, zip of several)
    r = client.post("/api/fs/upload", data={"parent": str(d)}, files=[("files", ("up.txt", b"hello", "text/plain")),
                                                                   ("files", ("big.bin", bytes(3000), "application/octet-stream"))]).json()
    assert [s["name"] for s in r["saved"]] == ["up.txt", "big.bin"] and (d / "up.txt").read_text() == "hello"
    r = client.post("/api/fs/upload", data={"parent": str(d)}, files=[("files", ("up.txt", b"again", "text/plain"))]).json()
    assert r["skipped"][0]["reason"].startswith("already exists") and (d / "up.txt").read_text() == "hello"
    r = client.post("/api/fs/upload", data={"parent": str(d), "overwrite": "true"}, files=[("files", ("up.txt", b"again", "text/plain"))]).json()
    assert r["saved"] and (d / "up.txt").read_text() == "again"
    assert client.post("/api/fs/upload", data={"parent": "/etc"}, files=[("files", ("x", b"1"))]).json()["skipped"][0]["reason"].startswith(("not writable", "outside"))
    r = client.get("/api/fs/download", params={"path": str(d / "up.txt")})
    assert r.status_code == 200 and r.content == b"again" and "up.txt" in r.headers["content-disposition"]
    assert client.get("/api/fs/download", params={"path": str(d)}).status_code == 422
    r = client.get("/api/fs/download", params={"path": [str(d / "up.txt"), str(d / "big.bin")]})
    import io, zipfile
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert r.headers["content-type"] == "application/zip" and z.namelist() == ["up.txt", "big.bin"] \
        and z.read("up.txt") == b"again" and len(z.read("big.bin")) == 3000
    r = client.post("/api/fs/download", data={"path": [str(d / "up.txt"), str(d / "big.bin")], "name": "pick"})
    assert r.status_code == 200 and "pick.zip" in r.headers["content-disposition"] \
        and zipfile.ZipFile(io.BytesIO(r.content)).namelist() == ["up.txt", "big.bin"]
    assert client.post("/api/fs/delete", json={"path": str(client.root), "recursive": True}).status_code == 403
    assert client.post("/api/fs/delete", json={"path": str(d / ".." / "R1")}).status_code == 422
    assert client.post("/api/fs/mkdirs", json={"parent": "/etc", "names": ["x"]}).status_code == 403
    monkeypatch.setattr(config, "WRITE_ROOTS", [d / "nowhere"])
    assert client.post("/api/fs/mkdirs", json={"parent": str(d), "names": ["x"]}).status_code == 403
    assert client.get("/api/fs/browse", params={"path": str(d)}).json()["writable"] is False


def test_case_uids(client):
    p = client.post("/api/projects", json={"name": "u1", "root": str(client.root)}).json()
    uids = {c["id"]: c["uid"] for c in p["cases"]}
    assert len(set(uids.values())) == 3 and all(len(u) == 12 for u in uids.values())
    marker = json.loads((client.root / "R1" / "caseA" / "mstar_post_case.json").read_text())
    assert marker["uid"] == uids["R1/caseA"] and marker["created_by"] == "tester"
    assert all(c["id_written"] for c in p["cases"])
    # the same folder in a second project keeps its uid (read from the marker)
    p2 = client.post("/api/projects", json={"name": "u2", "root": str(client.root / "R1")}).json()
    assert {c["uid"] for c in p2["cases"]} == {uids["R1/caseA"], uids["R1/caseB"]}
    # a renamed folder keeps its uid after relocate
    (client.root / "R2").rename(client.root / "R2x")
    g = client.post(f"/api/projects/{p['id']}/relocate", json={"cases": {"R2/caseA": str(client.root / "R2x" / "caseA")}}).json()
    assert next(c for c in g["cases"] if c["id"] == "R2/caseA")["uid"] == uids["R2/caseA"]
    rows = client.get("/api/cases").json()
    assert len(rows) == 3  # one row per uid across both projects
    a = next(r for r in rows if r["uid"] == uids["R1/caseA"])
    assert sorted(x["id"] for x in a["projects"]) == sorted([p["id"], p2["id"]])
    assert a["info"]["end_time_s"] == pytest.approx(4.0) and a["name"] == "caseA"


def test_project_metadata(client):
    p = client.post("/api/projects", json={"name": "meta", "root": str(client.root), "owner": "someone else",
                                              "program": " TAK-360 ", "purpose": "pipeline"}).json()
    assert (p["owner"], p["program"], p["purpose"]) == ("tester", "TAK-360", "pipeline")  # owner = the creating account
    # the owner is fixed: even its creator (or an admin) cannot change it; same value is a no-op
    assert client.patch(f"/api/projects/{p['id']}", json={"owner": "Bob"}).status_code == 403
    p = client.patch(f"/api/projects/{p['id']}", json={"owner": "tester", "purpose": "x" * 100}).json()
    assert p["owner"] == "tester" and len(p["purpose"]) == 80 and p["program"] == "TAK-360"
    s = next(x for x in client.get("/api/projects").json() if x["id"] == p["id"])
    assert (s["owner"], s["program"]) == ("tester", "TAK-360")


def test_rename_project_preserves_identity_and_results(client):
    p = client.post("/api/projects", json={"name": "Original", "root": str(client.root)}).json()
    pid = p["id"]
    run = config.PROJECTS_DIR / pid / "runs" / "r1"
    run.mkdir(parents=True)
    (run / "result.csv").write_text("case,value\nR1/caseA,42\n")
    url = f"/api/projects/{pid}"

    assert client.patch(url, json={"name": "  "}).status_code == 422
    assert client.get(url, params={"details": False}).json()["name"] == "Original"
    logout(client)
    assert client.patch(url, json={"name": "Renamed"}).status_code == 401
    login(client, "bob")
    response = client.patch(url, json={"name": "  Renamed project  "})
    assert response.status_code == 200
    renamed = response.json()
    assert (renamed["id"], renamed["name"], renamed["root"], renamed["ref_case"]) == (
        pid, "Renamed project", p["root"], p["ref_case"])
    assert [{k: c[k] for k in ("id", "uid", "path", "included")} for c in renamed["cases"]] == [
        {k: c[k] for k in ("id", "uid", "path", "included")} for c in p["cases"]]
    assert client.get(url, params={"details": False}).json()["name"] == "Renamed project"
    assert next(x for x in client.get("/api/projects").json() if x["id"] == pid)["name"] == "Renamed project"
    assert all(next(x for x in row["projects"] if x["id"] == pid)["name"] == "Renamed project"
               for row in client.get("/api/cases", params={"details": False}).json())
    assert [r["name"] for r in client.get(f"{url}/runs").json()] == ["r1"]
    assert client.get(f"{url}/csv", params={"path": "runs/r1/result.csv"}).json()["rows"] == [["R1/caseA", 42]]
    assert run.is_dir()


def test_project_and_inventory(client):
    p = client.post("/api/projects", json={"name": "step 8", "root": str(client.root)}).json()
    assert [c["id"] for c in p["cases"]] == ["R1/caseA", "R1/caseB", "R2/caseA"]
    assert p["id"] == "step-8"
    p = client.patch(f"/api/projects/{p['id']}",
                     json={"included": {"R1/caseB": False}, "ref_case": "R2/caseA"}).json()
    assert [c["included"] for c in p["cases"]] == [True, False, True]
    info = client.get(f"/api/projects/{p['id']}").json()["cases"][0]["info"]
    assert info["end_time_s"] == pytest.approx(4.0)
    assert info["settings"]["dx [m]"] == pytest.approx(0.01)

    case = str(client.root / "R1" / "caseA")
    inv = client.get("/api/case/inventory", params={"path": case}).json()
    kinds = {k["kind"]: k for k in inv["kinds"]}
    assert kinds["Volume"]["type"] == "volume" and kinds["Volume"]["times"] == [1.0, 2.0]
    units = {a["name"]: a["unit"] for a in kinds["Volume"]["arrays"]}
    assert units["Fluid 1 (Water) Volume Fraction (-)"] == "m^3/m^3"
    assert units["Velocity Vector (m/s)"] == "m/s"
    assert kinds["SliceY_0.020"]["type"] == "slice"
    assert kinds["SliceY_0.020"]["slice_axis"] == 1
    assert kinds["VolumeVOFSurface"]["type"] == "surface"
    assert [g["name"] for g in inv["geometry"]] == ["Vessel"]

    s = client.get("/api/case/series", params={"path": case, "file": "Fluid.txt",
                                               "columns": ["Mean Velocity [m/s]"]}).json()
    assert len(s["t"]) == 41 and s["columns"]["Mean Velocity [m/s]"][-1] == 0.1
    # decimation keeps the extremes of every bucket, not just every k-th sample
    s = client.get("/api/case/series", params={"path": case, "file": "Fluid.txt",
                                               "columns": ["Mean Velocity [m/s]"], "max_points": 5}).json()
    v = s["columns"]["Mean Velocity [m/s]"]
    assert 5 <= len(v) <= 12 and s["t"][0] == 0 and s["t"][-1] == 4.0
    assert max(v) == 0.1 and v[-1] == 0.1


@pytest.mark.parametrize("case_id", ["R1/caseA", "R1/caseB"])  # raw memmap / compressed
def test_planes(client, case_id):
    case = str(client.root / case_id)
    vol = "out/Output/Volume/block0/Volume.2.00000e+00.vti"
    r = client.get("/api/case/plane", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0",
        "axis": 2, "pos": 0.015})
    assert r.status_code == 200
    h = r.headers
    w, hh = int(h["x-width"]), int(h["x-height"])
    assert (w, hh) == (6, 5) and int(h["x-index"]) == 1
    d = np.frombuffer(r.content, "<f4").reshape(hh, w)
    expect = np.arange(6 * 5 * 4, dtype=np.float32).reshape(4, 5, 6)
    np.testing.assert_array_equal(d, expect[1])
    assert float(h["x-mean"]) == pytest.approx(float(expect[1].mean()))
    # fluid-volume mean: all cells unmasked; the first five cells of layer 0 are solid when masked
    m = client.get("/api/case/mean", params={"path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0", "mask": False}).json()
    assert m["n_cells"] == 6 * 5 * 4 and m["mean"] == pytest.approx(float(expect.mean()))
    m = client.get("/api/case/mean", params={"path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0"}).json()
    assert m["masked"] and m["n_cells"] == 6 * 5 * 4 - 5 and m["mean"] == pytest.approx(float(expect.ravel()[5:].mean()))
    r = client.get("/api/case/plane", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0",
        "axis": 2, "pos": 0.0})
    d = np.frombuffer(r.content, "<f4").reshape(hh, w)
    assert np.isnan(d[0, :5]).all()  # no fluid in the first five cells -> masked
    np.testing.assert_array_equal(d[1:], expect[0, 1:])
    # smooth: 1-2-1 over the neighbouring layers; interior layer 1 of a linear field is unchanged,
    # the edge layer 0 (only layer 1 as neighbour) moves towards it; masked cells stay NaN
    r = client.get("/api/case/plane", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0",
        "axis": 2, "pos": 0.015, "smooth": True})
    d = np.frombuffer(r.content, "<f4").reshape(hh, w)
    np.testing.assert_allclose(d[1:], expect[1, 1:], rtol=1e-6)
    np.testing.assert_allclose(d[0, :5], (2 * expect[1, 0, :5] + expect[2, 0, :5]) / 3, rtol=1e-6)  # solid below excluded
    r = client.get("/api/case/plane", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0",
        "axis": 2, "pos": 0.0, "smooth": True})
    d = np.frombuffer(r.content, "<f4").reshape(hh, w)
    assert np.isnan(d[0, :5]).all()
    np.testing.assert_allclose(d[1:], (2 * expect[0, 1:] + expect[1, 1:]) / 3, rtol=1e-6)
    r = client.get("/api/case/plane", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "axis": 0,
        "pos": 0.0, "mask": False})
    assert (int(r.headers["x-width"]), int(r.headers["x-height"])) == (4, 5)
    r = client.get("/api/case/plane", params={
        "path": case, "file": "out/Output/SliceY_0.020/block0/Slice.1.00000e+00.vti",
        "array": "Velocity Vector (m/s)"})
    assert r.headers["x-axis"] == "1" and int(r.headers["x-width"]) == 6
    line = client.get("/api/case/line", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "comp": "0",
        "p0": "0.005,0.005,0.005", "p1": "0.055,0.005,0.005", "n": 6}).json()
    assert line["value"] == [float(i) for i in range(6)]
    pt = lambda p, **kw: client.post("/api/case/point", json={"path": case, "files": [vol], "array": "Velocity Vector (m/s)",
                                                              "comp": "0", "p": p, **kw})
    r = pt([0.026, 0.014, 0.015]).json()["points"][0]
    assert r["value"] == 38.0 and r["cell"] == [2, 1, 1] and r["solid"] is False and r["inside"]
    assert r["center"] == pytest.approx([0.025, 0.015, 0.015])
    assert pt([0.005, 0.005, 0.005]).json()["points"][0]["solid"] is True
    r = pt([1.0, 0.0, 0.0]).json()["points"][0]
    assert r["inside"] is False and r["value"] is None
    assert pt([0.0, 0.0]).status_code == 422
    assert pt([0.0, 0.0, 0.0], array="nope").status_code == 404
    rs = client.post("/api/case/region_series", json={
        "path": case, "files": [vol, vol], "array": "Velocity Vector (m/s)", "comp": "0", "axis": 2, "pos": 0.015,
        "poly": [[0.01, 0.01], [0.03, 0.01], [0.03, 0.03], [0.01, 0.03]]}).json()["frames"]
    assert len(rs) == 2 and rs[0]["n"] == 4 and rs[0]["mean"] == pytest.approx((37 + 38 + 43 + 44) / 4)
    assert rs[0]["min"] == 37 and rs[0]["max"] == 44
    assert client.post("/api/case/region_series", json={"path": case, "files": [vol], "array": "Velocity Vector (m/s)",
                                                        "poly": [[0, 0], [1, 1]]}).status_code == 422


def test_fluid_weighted_mean(tmp_path):
    """Global mean over the fluid like M-Star: fraction-weighted (two-fluid), else cells with a
    non-zero velocity (free surface / single phase); whole grid when everything is at rest."""
    from app import vtkio

    def vti(name: str, vel: np.ndarray, fracs: list[np.ndarray] | None = None) -> Path:
        img = pv.ImageData(dimensions=(5, 3, 2), spacing=(0.1, 0.1, 0.1))  # 4 x 2 x 1 cells
        img.cell_data["Velocity Magnitude (m/s)"] = vel.astype(np.float32)
        img.cell_data["Energy Dissipation Rate (W/kg)"] = np.arange(8, dtype=np.float32)
        for i, f in enumerate(fracs or []):
            img.cell_data[f"Fluid {i + 1} Volume Fraction (-)"] = f.astype(np.float32)
        p = tmp_path / name
        img.save(p)
        return p

    vel = np.array([0, 0, 1, 2, 3, 0, 4, 5], float)
    r = vtkio.volume_mean(vti("fs.vti", vel), "Energy Dissipation Rate (W/kg)", "", True)
    assert r["mask"] == "non-zero velocity" and r["n_cells"] == 5
    assert r["mean"] == pytest.approx((2 + 3 + 4 + 6 + 7) / 5) and r["fluid_volume"] == pytest.approx(5e-3)
    r = vtkio.volume_mean(vti("rest.vti", np.zeros(8)), "Energy Dissipation Rate (W/kg)", "", True)
    assert r["mask"] == "none" and r["n_cells"] == 8 and r["mean"] == pytest.approx(3.5)
    f1 = np.array([1, 1, 0.5, 0, 0, 0, 0, 0]); f2 = np.array([0, 0, 0, 0.5, 1, 1, 0, 0])
    p = vti("two.vti", np.ones(8), [f1, f2])
    r = vtkio.volume_mean(p, "Energy Dissipation Rate (W/kg)", "", True)
    w = f1 + f2
    assert r["mask"] == "volume fractions" and r["mean"] == pytest.approx(float((w * np.arange(8)).sum() / w.sum()))
    assert vtkio.point_value(p, "Energy Dissipation Rate (W/kg)", "", [0.25, 0.15, 0.05])["solid"] is True
    assert vtkio.point_value(p, "Energy Dissipation Rate (W/kg)", "", [0.25, 0.05, 0.05])["solid"] is False


def test_packed_planes_and_validators(client):
    """enc=shuf: the same floats, byte-shuffled and gzip-compressed. Planes and mesh files carry
    a validator: 304 without a body while the file is unchanged, the data again once it is rewritten."""
    case = client.root / "R1" / "caseA"
    vol = "out/Output/Volume/block0/Volume.2.00000e+00.vti"
    q = {"path": str(case), "file": vol, "array": "Velocity Vector (m/s)", "comp": "0", "axis": 2, "pos": 0.015}
    raw = client.get("/api/case/plane", params=q)
    r = client.get("/api/case/plane", params={**q, "enc": "shuf"})
    assert r.headers["x-shuffle"] == "4" and r.headers["content-encoding"] == "gzip" and "x-shuffle" not in raw.headers
    unshuffled = np.frombuffer(r.content, np.uint8).reshape(4, -1).T.copy().view("<f4").ravel()  # the client un-gzips
    np.testing.assert_array_equal(unshuffled, np.frombuffer(raw.content, "<f4"))
    plain = client.get("/api/case/plane", params={**q, "enc": "shuf"}, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.content == r.content
    assert client.get("/api/case/plane", params={**q, "enc": "zip"}).status_code == 422
    v = client.get("/api/case/plane_vec", params={"path": str(case), "file": vol, "array": "Velocity Vector (m/s)",
                                                  "axis": 2, "pos": 0.015, "mask": False, "enc": "shuf"})
    d = np.frombuffer(v.content, np.uint8).reshape(4, -1).T.copy().view("<f4").reshape(2, 5, 6)
    np.testing.assert_array_equal(d[0], np.arange(6 * 5 * 4, dtype=np.float32).reshape(4, 5, 6)[1])

    tag = r.headers["etag"]
    assert tag != raw.headers["etag"] and r.headers["cache-control"] == "private, no-cache"
    again = client.get("/api/case/plane", params={**q, "enc": "shuf"}, headers={"If-None-Match": tag})
    assert again.status_code == 304 and not again.content and again.headers["etag"] == tag
    other = client.get("/api/case/plane", params={**q, "enc": "shuf", "pos": 0.0}, headers={"If-None-Match": tag})
    assert other.status_code == 200  # another plane of the same file
    f = case / vol
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))
    new = client.get("/api/case/plane", params={**q, "enc": "shuf"}, headers={"If-None-Match": tag})
    assert new.status_code == 200 and new.headers["etag"] != tag and new.content == r.content

    vof = {"path": str(case), "file": "out/Output/VolumeVOFSurface/block0/VOFSurface.1.00000e+00.vtp", "fmt": "mesh"}
    m = client.get("/api/case/surface", params=vof)
    assert m.status_code == 200 and m.content[:4] == b"MPM1"
    assert (m.headers.get("content-encoding") == "gzip") == (len(m.content) >= 1024)
    m2 = client.get("/api/case/surface", params=vof, headers={"If-None-Match": m.headers["etag"]})
    assert m2.status_code == 304 and not m2.content
    stl = {"path": str(case), "file": "Vessel.stl"}
    s = client.get("/api/case/surface", params=stl)
    assert s.status_code == 200 and client.get("/api/case/surface", params=stl, headers={"If-None-Match": s.headers["etag"]}).status_code == 304


def test_meshes(client):
    case = str(client.root / "R1" / "caseA")
    r = client.get("/api/case/surface", params={
        "path": case, "file": "out/Output/VolumeVOFSurface/block0/VOFSurface.1.00000e+00.vtp"})
    assert r.status_code == 200 and len(r.content) > 84
    r = client.get("/api/case/iso", params={
        "path": case, "file": "out/Output/Volume/block0/Volume.1.00000e+00.vti",
        "array": "Velocity Vector (m/s)", "comp": "0", "level": 60})
    n = int(np.frombuffer(r.content[80:84], "<u4")[0])
    assert r.status_code == 200 and n > 0 and len(r.content) == 84 + 50 * n
    # compact indexed mesh: same triangles, ~3x smaller
    r = client.get("/api/case/iso", params={
        "path": case, "file": "out/Output/Volume/block0/Volume.1.00000e+00.vti",
        "array": "Velocity Vector (m/s)", "comp": "0", "level": 60, "fmt": "mesh"})
    assert r.content[:4] == b"MPM1"
    npts, ntri = np.frombuffer(r.content[4:12], "<u4")
    assert ntri == n and len(r.content) == 12 + 12 * npts + 12 * ntri
    idx = np.frombuffer(r.content[12 + 12 * npts:], "<u4")
    assert idx.max() < npts
    vof = "out/Output/VolumeVOFSurface/block0/VOFSurface.1.00000e+00.vtp"
    r = client.get("/api/case/surface", params={"path": case, "file": vof, "fmt": "mesh"})
    assert r.status_code == 200 and r.content[:4] == b"MPM1"
    r = client.get("/api/case/surface_warm", params={"path": case, "file": [vof], "max_tris": 1000})
    assert r.status_code == 200 and r.json()["queued"] == 1
    assert client.get("/api/case/surface", params={"path": case, "file": vof, "fmt": "obj"}).status_code == 422
    assert client.get("/api/case/surface", params={
        "path": case, "file": "../../R2/caseA/Vessel.stl"}).status_code == 403


def test_vector_plane_and_streamlines(client):
    case = str(client.root / "R1" / "caseA")
    vol = "out/Output/Volume/block0/Volume.2.00000e+00.vti"
    r = client.get("/api/case/plane_vec", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "axis": 2,
        "pos": 0.015, "mask": False})
    assert r.status_code == 200
    w, hh = int(r.headers["x-width"]), int(r.headers["x-height"])
    d = np.frombuffer(r.content, "<f4").reshape(2, hh, w)
    expect = np.arange(6 * 5 * 4, dtype=np.float32).reshape(4, 5, 6)
    np.testing.assert_array_equal(d[0], expect[1])  # u = x component
    np.testing.assert_array_equal(d[1], 0)
    assert client.get("/api/case/plane_vec", params={
        "path": case, "file": vol, "array": "Fluid 1 (Water) Volume Fraction (-)",
        "axis": 2}).status_code == 422

    r = client.get("/api/case/streamlines", params={
        "path": case, "file": vol, "array": "Velocity Vector (m/s)", "axis": 0,
        "pos": 0.03, "n_seeds": 3})
    assert r.status_code == 200
    n_pts, n_lines = np.frombuffer(r.content[:8], "<u4")
    assert n_lines > 0 and n_pts > n_lines
    xyz = np.frombuffer(r.content, "<f4", n_pts * 3, 8).reshape(-1, 3)
    off = np.frombuffer(r.content, "<u4", n_lines + 1, 8 + n_pts * 16)
    for a, b in zip(off[:-1], off[1:]):
        seg = xyz[a:b]
        assert np.ptp(seg[:, 1]) < 1e-6 and np.ptp(seg[:, 2]) < 1e-6  # along x only
        assert np.ptp(seg[:, 0]) > 0.01

    fc = client.get("/api/case/fluid_center", params={"path": case, "file": vol}).json()
    assert fc["source"] == "volume fractions"
    assert fc["center"] == pytest.approx([0.03, 0.025, 0.02])  # 6 x 5 x 4 cells of 0.01 m


def wait(client, jid, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = client.get(f"/api/jobs/{jid}").json()
        if j["status"] not in ("queued", "running"):
            return j
        time.sleep(0.2)
    raise TimeoutError(jid)


def test_stats_job_leaves_cases_untouched(client):
    p = client.post("/api/projects", json={"name": "p", "root": str(client.root)}).json()
    before = snapshot(client.root)  # after creation: the case-id marker is the only file the app adds
    assert {f.name for f, _ in before} >= {"mstar_post_case.json"}
    client.patch(f"/api/projects/{p['id']}", json={"included": {"R1/caseB": False}})
    j = client.post(f"/api/projects/{p['id']}/run",
                    json={"task": "stats_summary", "params": {"time": 1.5}}).json()
    j = wait(client, j["id"])
    log = client.get(f"/api/jobs/{j['id']}/log").json()["text"]
    assert j["status"] == "done", log
    assert snapshot(client.root) == before
    runs = client.get(f"/api/projects/{p['id']}/runs").json()
    assert "batch_summary_means.csv" in runs[0]["csvs"]
    assert "R2/caseA/stats_summary.csv" in runs[0]["csvs"]
    t = client.get(f"/api/projects/{p['id']}/csv",
                   params={"path": f"{runs[0]['path']}/batch_summary_means.csv"}).json()
    assert [r[0] for r in t["rows"]] == ["R1/caseA", "R2/caseA"]
    r = client.get(f"/api/projects/{p['id']}/zip", params={"path": runs[0]["path"]})
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert client.get(f"/api/projects/{p['id']}/file",
                      params={"path": "../../jobs.db"}).status_code == 403
    # body-name normalisation of existing results (new runs do it as a second job step)
    assert len(j["commands"]) == 2 and "--rename-body" in j["commands"][1]["argv"]
    run_dir = Path(j["run_dir"])
    (run_dir / "extra_means.csv").write_text("case,Impeller Power P (Moving Body) [W],MovingBody_agitator: x [W]\nR1/caseA,1,\nR2/caseA,,2\n")
    r = client.post(f"/api/projects/{p['id']}/rename-body", params={"run": run_dir.name}).json()
    assert r["changed"] >= 1 and r["runs"][0]["changed"] >= 1
    assert (run_dir / "extra_means.csv").read_text().splitlines()[0] == "case,Impeller Power P (Agitator) [W],MovingBody_Agitator: x [W]"
    assert client.post(f"/api/projects/{p['id']}/rename-body").json()["changed"] == 0  # idempotent


def test_run_timeseries(client):
    p = client.post("/api/projects", json={"name": "ts", "root": str(client.root)}).json()
    run = config.PROJECTS_DIR / p["id"] / "runs" / "r1"
    for cid, scale in (("R1/caseA", 1.0), ("R2/caseA", 2.0)):
        d = run / cid
        d.mkdir(parents=True)
        (d / "dispersion_timeseries.csv").write_text(
            "time [s],E,a_norm\n" + "".join(f"{t},{scale * t},{'' if t else 'nan'}\n"
                                         for t in range(5)))
        (d / "holdup_profile.csv").write_text("time_s,z_m,phi_mean\n0,0,1\n0,1,1\n")
        (d / "stats_summary.csv").write_text("file,variable\n")
    (run / "R1" / "caseA" / "phase_uniformity.csv").write_text("time_s,cov_10x3\n0,0.5\n")
    (run / "R1" / "caseA" / "ua.csv").write_text("Time [s],UA [W/K],Momentum steady state [bool]\n0,1.5,False\n1,2.5,True\n")
    # cfd_zoner data: a time trace (series) and the slice tables (not series, nested per variable)
    (run / "R1" / "caseA" / "time_trace.csv").write_text("time [s],Mean Velocity [m/s],steady_start_s,analysis_time_s\n0,1,0.5,1\n1,2,,\n")
    z = run / "R1" / "caseA" / "velocity"
    z.mkdir()
    (z / "zone_slices.csv").write_text("view,title,u_label,v_label,u0 [m],du [m],nu [count],v0 [m],dv [m],nv [count],plane_coordinate [m],variable,unit\n"
                                     "side,side view,x [m],y [m],0,0.1,2,0,0.1,1,0,Velocity Magnitude (m/s),m/s\n")
    (z / "zone_slice_side.csv").write_text("y \\ x [m],0,0.1\n0,1,2\n")
    (z / "profiles.csv").write_text("profile,coordinate [m],v,cells [count]\naxial (y),0,1,3\n")
    base = f"/api/projects/{p['id']}/runs/r1"
    files = {f["file"]: f for f in client.get(f"{base}/timeseries").json()}
    assert set(files) == {"dispersion_timeseries.csv", "phase_uniformity.csv", "ua.csv", "time_trace.csv"}
    runs = {r["name"]: r for r in client.get(f"/api/projects/{p['id']}/runs").json()}
    assert {"R1/caseA/velocity/zone_slices.csv", "R1/caseA/velocity/zone_slice_side.csv"} <= set(runs["r1"]["csvs"])
    s = client.get(f"{base}/series", params={"file": "ua.csv", "columns": ["UA [W/K]"], "cases": ["R1/caseA"]}).json()
    assert s["R1/caseA"] == {"t": [0, 1], "columns": {"UA [W/K]": [1.5, 2.5]}}
    assert files["dispersion_timeseries.csv"]["cases"] == ["R1/caseA", "R2/caseA"]
    assert files["dispersion_timeseries.csv"]["columns"] == ["E", "a_norm"]
    s = client.get(f"{base}/series", params={"file": "dispersion_timeseries.csv",
                                             "columns": ["E", "a_norm", "missing"]}).json()
    assert s["R2/caseA"]["t"] == [0, 1, 2, 3, 4]
    assert s["R2/caseA"]["columns"]["E"] == [0, 2, 4, 6, 8]
    assert s["R1/caseA"]["columns"]["a_norm"] == [None] * 5
    assert "missing" not in s["R1/caseA"]["columns"]
    s = client.get(f"{base}/series", params={"file": "dispersion_timeseries.csv",
                                             "columns": ["E"], "cases": ["R2/caseA"],
                                             "max_points": 2}).json()
    assert list(s) == ["R2/caseA"] and s["R2/caseA"]["t"] == [0, 1, 2, 4]  # bucket extremes kept
    assert client.get(f"{base}/series", params={"file": "../../jobs.db",
                                                "columns": ["E"]}).status_code == 422
    (run / "batch_summary_means.csv").write_text("case,Power Number [W/W]\nR1/caseA,1\nR2/caseA,2\n")
    (run / "batch_summary.csv").write_text("case,file,variable,mean,std\nR1/caseA,Fluid.txt,Mean Velocity [m/s],1,0\n"
                                           "R2/caseA,Fluid.txt,Mean Velocity [m/s],2,0\n")
    v = {(e["path"]): e for e in client.get(f"/api/projects/{p['id']}/variables").json()}
    assert v["batch_summary_means.csv"] == {"run": "r1", "path": "batch_summary_means.csv", "case": None, "kind": "table",
                                            "columns": ["Power Number [W/W]"], "cases": ["R1/caseA", "R2/caseA"]}
    assert v["batch_summary.csv"]["kind"] == "long" and v["batch_summary.csv"]["columns"] == [["Mean Velocity [m/s]", "Fluid.txt"]]
    assert v["R1/caseA/ua.csv"]["kind"] == "series" and v["R1/caseA/ua.csv"]["case"] == "R1/caseA"
    assert v["R1/caseA/velocity/profiles.csv"]["kind"] == "table" and v["R1/caseA/velocity/profiles.csv"]["case"] == "R1/caseA"
    assert v["R1/caseA/holdup_profile.csv"]["kind"] == "table"


def test_run_timeseries_single_case(client):
    p = client.post("/api/projects", json={"name": "one", "root": str(client.root / "R1" / "caseA")}).json()
    assert p["single"]
    cid = p["cases"][0]["id"]
    runs = config.PROJECTS_DIR / p["id"] / "runs"
    (runs / "ua" / cid).mkdir(parents=True)  # per-case task (calc_ua) -> <run>/<case id>/
    (runs / "ua" / cid / "ua.csv").write_text("Time [s],UA [W/K]\n0,1\n1,2\n")
    (runs / "ss").mkdir()  # stats_summary single case -> <run>/
    (runs / "ss" / "dispersion_timeseries.csv").write_text("time [s],E\n0,1\n")
    for run, f in (("ua", "ua.csv"), ("ss", "dispersion_timeseries.csv")):
        base = f"/api/projects/{p['id']}/runs/{run}"
        files = client.get(f"{base}/timeseries").json()
        assert [x["file"] for x in files] == [f] and files[0]["cases"] == [cid]
    s = client.get(f"/api/projects/{p['id']}/runs/ua/series",
                   params={"file": "ua.csv", "columns": ["UA [W/K]"]}).json()
    assert s[cid]["columns"]["UA [W/K]"] == [1, 2]

def test_job_rerun_and_delete(client):
    p = client.post("/api/projects", json={"name": "rr", "root": str(client.root)}).json()
    j = client.post(f"/api/projects/{p['id']}/run",
                    json={"task": "stats_summary", "params": {"time": 1.5}}).json()
    assert j["user"] == "tester"  # the logged-in account
    j = wait(client, j["id"])
    assert j["status"] == "done"
    run = Path(j["run_dir"])
    assert json.loads((run / "job.json").read_text())["user"] == "tester"
    assert client.get(f"/api/projects/{p['id']}/runs").json()[0]["user"] == "tester"
    marker = run / "stale.txt"
    marker.write_text("old")
    logout(client)
    login(client, "bob")  # neither the job's user nor the project owner
    assert client.post(f"/api/jobs/{j['id']}/rerun").status_code == 403
    assert client.delete(f"/api/jobs/{j['id']}").status_code == 403
    logout(client)
    login(client, auth.server_account())  # admin
    j2 = client.post(f"/api/jobs/{j['id']}/rerun").json()
    assert j2["id"] == j["id"] and j2["status"] in ("queued", "running") and j2["user"] == auth.server_account()
    assert not marker.exists()
    j2 = wait(client, j["id"])
    assert j2["status"] == "done" and (run / "batch_summary.csv").is_file()
    assert client.delete(f"/api/jobs/{j['id']}").json() == {"deleted": j["id"]}
    assert not run.exists()
    assert client.get(f"/api/jobs/{j['id']}").status_code == 404


def test_relocate_after_rename(client, monkeypatch):
    p = client.post("/api/projects", json={"name": "mv", "root": str(client.root)}).json()
    url = f"/api/projects/{p['id']}"
    (client.root / "R2").rename(client.root / "R2b")
    g = client.get(url).json()
    assert not g["root_missing"]
    assert [c["id"] for c in g["cases"] if c["missing"]] == ["R2/caseA"]
    assert client.post(f"{url}/relocate", json={"cases": {"R2/caseA": str(client.root / "R1")}}).status_code == 422
    r = client.post(f"{url}/relocate", json={"cases": {"R2/caseA": str(client.root / "R2b" / "caseA")}}).json()
    c = next(c for c in r["cases"] if c["id"] == "R2/caseA")
    assert not c["missing"] and c["path"] == str(client.root / "R2b" / "caseA")
    # a job still covers the relocated case, under its id (it used to be skipped with a log warning)
    j = wait(client, client.post(f"{url}/run", json={"task": "stats_summary", "params": {"time": 1.5}}).json()["id"])
    assert j["status"] == "done", client.get(f"/api/jobs/{j['id']}/log").json()["text"]
    run = client.get(f"{url}/runs").json()[0]
    assert "R2/caseA/stats_summary.csv" in run["csvs"]
    t = client.get(f"{url}/csv", params={"path": f"{run['path']}/batch_summary_means.csv"}).json()
    assert "R2/caseA" in [row[0] for row in t["rows"]]
    moved = client.root.parent / "data_new"
    client.root.rename(moved)
    monkeypatch.setattr(config, "ROOTS", [client.root.parent])
    g = client.get(url).json()
    assert g["root_missing"] and all(c["missing"] for c in g["cases"])
    r = client.post(f"{url}/relocate", json={"root": str(moved)}).json()
    assert not r["root_missing"] and not any(c["missing"] for c in r["cases"])
    assert [c["id"] for c in r["cases"]] == [c["id"] for c in g["cases"]]


def test_case_aliases(client):
    p = client.post("/api/projects", json={"name": "al", "root": str(client.root)}).json()
    url = f"/api/projects/{p['id']}"
    r = client.patch(url, json={"aliases": {"R1/caseA": " A1 ", "R2/caseA": "", "nope": "x"}})
    assert r.json()["aliases"] == {"R1/caseA": "A1"}
    assert client.get(url).json()["aliases"] == {"R1/caseA": "A1"}
    assert client.patch(url, json={"aliases": {"R1/caseA": "R2/caseA"}}).status_code == 422
    assert client.patch(url, json={"aliases": {}}).json()["aliases"] == {}


def test_job_labels_unique_and_rename(client):
    p = client.post("/api/projects", json={"name": "lb", "root": str(client.root)}).json()
    body = {"task": "stats_summary", "cases": ["R2/caseA"],
            "params": {"time": 1.5, "canon_body": False}}
    j1 = client.post(f"/api/projects/{p['id']}/run", json=body).json()
    j2 = client.post(f"/api/projects/{p['id']}/run", json=body).json()
    assert j1["label"] == "M-Star Stats summary, 1 case"
    assert j2["label"] == j1["label"] + " #2"
    wait(client, j1["id"]), wait(client, j2["id"])
    r = client.patch(f"/api/jobs/{j2['id']}", json={"label": " low rpm "})
    assert r.json()["label"] == "low rpm"
    assert json.loads((Path(j2["run_dir"]) / "job.json").read_text())["label"] == "low rpm"
    runs = client.get(f"/api/projects/{p['id']}/runs").json()
    assert "low rpm" in [x["label"] for x in runs]
    assert client.patch(f"/api/jobs/{j1['id']}", json={"label": "low rpm"}).status_code == 409
    assert client.patch(f"/api/jobs/{j1['id']}", json={"label": "  "}).status_code == 422


def test_custom_script_and_cancel(client, tmp_path):
    script = client.root / "tool.py"
    script.write_text("import sys, pathlib, time\n"
                      "pathlib.Path(sys.argv[2], 'out.txt').write_text(sys.argv[1])\n"
                      "time.sleep(float(sys.argv[3]))\n")
    p = client.post("/api/projects", json={"name": "c", "root": str(client.root)}).json()
    j = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "custom_script", "cases": ["R2/caseA"],
        "params": {"script": str(script), "args": "{case_id} {out} 0"}}).json()
    j = wait(client, j["id"])
    assert j["status"] == "done"
    assert (Path(j["run_dir"]) / "R2" / "caseA" / "out.txt").read_text() == "R2/caseA"

    j = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "custom_script", "cases": ["R2/caseA"],
        "params": {"script": str(script), "args": "{case_id} {out} 60"}}).json()
    time.sleep(1.0)
    assert client.delete(f"/api/jobs/{j['id']}").status_code == 409
    assert client.post(f"/api/jobs/{j['id']}/rerun").status_code == 409
    client.post(f"/api/jobs/{j['id']}/cancel")
    assert wait(client, j["id"], 20)["status"] == "cancelled"
    bad = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "custom_script", "params": {"script": "/etc/passwd"}})
    assert bad.status_code == 403


_LOG_HEAD = ("Export directory: /x\nStarted process with PID = {pid}\nM-Star CFD (4.5.47)\n"
             'Process 0 | Running on GPU "NVIDIA RTX 6000 Ada Generation" with UUID abc-1\n\n')
_LOG_BLOCK = ("--------------------------------------------------\nTime (s) = {t}\nIterations = {it}\n\n"
              "Performance:\nLattice (MUPS) = 424.8\n\nProgress:\nTime (s) = {t}\nCompletion (%) = {pct}\n"
              "Runtime (s) = 100\nElapsed Wall Time (hr) = 15.24\nEstimated Time Remaining (hr) = {eta}\n"
              "--------------------------------------------------\n\n")


def test_solver_status(client, tmp_path):
    from app import solver
    case = client.root / "R1" / "caseA"
    assert solver.solve_status(case)["state"] == "no log"
    me = os.getpid()  # alive, but not an M-Star process
    (case / "mstar-run-2026_10_22_2205.txt").write_text(
        _LOG_HEAD.format(pid=me) + _LOG_BLOCK.format(t=50, it=1000, pct=50, eta=15.2))
    s = solver.solve_status(case)
    assert s["state"] == "failed" and s["pid"] == me and s["completion_pct"] == 50 and s["time_s"] == 50 \
        and s["runtime_s"] == 100 and s["iterations"] == 1000 and s["gpu"].startswith("NVIDIA") and s["version"] == "4.5.47"
    with monkeypatch_alive(solver, True):
        assert solver.solve_status(case)["state"] == "running"
        assert solver.solve_status(case, now=time.time() + 3600)["state"] == "stalled"
    # a newer log (later start time in the name) wins; its end marker decides
    newer = case / "mstar-run-2026_10_23_0900.txt"
    newer.write_text(_LOG_HEAD.format(pid=1) + _LOG_BLOCK.format(t=100, it=2000, pct=100, eta=-0)
                     + "Writing checkpoint at time 100\nDone writing checkpoint\n\n\nSimulation Complete\n")
    s = solver.solve_status(case)
    assert s["state"] == "complete" and s["log"] == newer.name and s["n_logs"] == 2 and s["last_lines"][-1] == "Simulation Complete"
    newer.write_text(_LOG_HEAD.format(pid=1) + "Found command to stop simulation\n\nSimulation Stopped\n")
    assert solver.solve_status(case)["state"] == "stopped"
    p = client.post("/api/projects", json={"name": "s", "root": str(client.root)}).json()
    r = client.get(f"/api/projects/{p['id']}/solves").json()
    assert r["R1/caseA"]["state"] == "stopped" and r["R2/caseA"]["state"] == "no log"


class monkeypatch_alive:
    def __init__(self, mod, value):
        self.mod, self.value = mod, value
    def __enter__(self):
        self.old = self.mod.pid_alive
        self.mod.pid_alive = lambda pid: self.value
    def __exit__(self, *a):
        self.mod.pid_alive = self.old


def test_multi_block_volume(tmp_path):
    """Multi-GPU output: blockN folders hold same-named pieces of one grid, stitched by vtkio."""
    from app import vtkio
    v = tmp_path / "Volume"
    a0 = write_vti(v / "block0" / "Volume.1.00000e+00.vti", (3, 5, 4), (-0.03, 0, 0), True, 1.0)
    a1 = write_vti(v / "block1" / "Volume.1.00000e+00.vti", (3, 5, 4), (0.0, 0, 0), True, 1.0)
    f = v / "block0" / "Volume.1.00000e+00.vti"
    h = vtkio.header(f)
    assert h["extent"] == [0, 6, 0, 5, 0, 4] and h["origin"][0] == pytest.approx(-0.03)
    full = np.concatenate([a0, a1], axis=2)
    arr = vtkio.volume_array(f, "Velocity Vector (m/s)")
    assert arr.shape == (4, 5, 6, 3)
    assert np.array_equal(np.asarray(arr)[..., 0], full)
    assert np.array_equal(arr[1, :, 2:5][..., 0], full[1, :, 2:5])
    assert np.array_equal(arr[::2, 3, ::2][..., 0], full[::2, 3, ::2])
    assert arr[2, 1, 4][0] == full[2, 1, 4]
    assert np.array_equal(arr[[0, 3], [1, 2], [0, 5]][:, 0], full[[0, 3], [1, 2], [0, 5]])
    p = vtkio.extract_plane(f, "Velocity Vector (m/s)", "0", 2, 0.015, mask=False)
    assert p["data"].shape == (5, 6) and np.array_equal(p["data"], full[1])


def write_vtu(path: Path, origin, spacing: float, cells: np.ndarray, arrays: dict, t: float, flat: int | None = None) -> None:
    """One block of M-Star's refined-lattice output: voxels (flat = axis of a 2D slice: pixels) at the
    integer positions `cells` (n, 3) of a grid with this origin and spacing; raw appended, UInt64 lengths."""
    live = [a for a in range(3) if a != flat]
    corners = np.array([[(c >> i) & 1 for i in range(len(live))] for c in range(2 ** len(live))])
    pts = np.zeros((len(cells), len(corners), 3))
    pts[:, :, live] = cells[:, None, live] + corners[None]
    pts = (np.asarray(origin) + pts * spacing).reshape(-1, 3).astype("<f4")
    n, k = len(cells), len(corners)
    blobs = [pts.tobytes(), np.arange(n * k, dtype="<i4").tobytes(), (np.arange(n, dtype="<i4") * k + k).tobytes(),
             np.full(n, 11 if k == 8 else 8, "u1").tobytes()]
    tags, off = [], sum(8 + len(b) for b in blobs)
    for name, a in arrays.items():
        a = np.asarray(a, "<f4")
        tags.append(f'<DataArray type="Float32" Name="{name}" NumberOfComponents="{1 if a.ndim == 1 else a.shape[1]}" '
                    f'format="appended" offset="{off}"/>')
        blobs.append(a.tobytes())
        off += 8 + len(blobs[-1])
    o = [0, 8 + len(blobs[0]), 16 + len(blobs[0]) + len(blobs[1]), 24 + len(blobs[0]) + len(blobs[1]) + len(blobs[2])]
    xml = (f'<?xml version="1.0"?>\n<VTKFile type="UnstructuredGrid" version="1.0" byte_order="LittleEndian" header_type="UInt64">\n'
           f'<UnstructuredGrid Origin="{origin[0]} {origin[1]} {origin[2]}" Spacing="{spacing} {spacing} {spacing}">\n'
           f'<FieldData><DataArray type="Float64" Name="TIME" NumberOfTuples="1" format="ascii">{t}</DataArray></FieldData>\n'
           f'<Piece NumberOfPoints="{len(pts)}" NumberOfCells="{n}">\n<CellData>{"".join(tags)}</CellData>\n'
           f'<Points><DataArray type="Float32" NumberOfComponents="3" format="appended" offset="{o[0]}"/></Points>\n'
           f'<Cells><DataArray type="Int32" Name="connectivity" format="appended" offset="{o[1]}"/>'
           f'<DataArray type="Int32" Name="offsets" format="appended" offset="{o[2]}"/>'
           f'<DataArray type="UInt8" Name="types" format="appended" offset="{o[3]}"/></Cells>\n'
           f'</Piece>\n</UnstructuredGrid>\n<AppendedData encoding="raw">_')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(xml.encode() + b"".join(np.uint64(len(b)).tobytes() + b for b in blobs)
                     + b"</AppendedData>\n</VTKFile>\n")


def test_refined_lattice_vtu(tmp_path, monkeypatch):
    """A lattice with a refinement zone is written as .vtu blocks of voxels, one per level (and GPU):
    they read as one grid at the finest spacing, a coarse cell filling 2 x 2 x 2 of its samples."""
    from app import cases, vtkio
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    case = tmp_path / "case"
    grid = lambda nx, ny, nz: np.array([(i, j, k) for i in range(nx) for j in range(ny) for k in range(nz)])  # noqa: E731
    coarse, fine = grid(2, 2, 2), grid(4, 4, 4)[1:]  # x 0..0.04 at 0.02 m, x 0.04..0.08 at 0.01 m less one (solid) cell
    value = lambda cells, o, sp: 1 + 1000 * (o + (cells[:, 0] + 0.5) * sp) + 10 * cells[:, 1] + cells[:, 2]  # noqa: E731

    def frame(t: float) -> Path:
        for b, cells, o, sp in ((0, coarse, 0.0, 0.02), (1, fine, 0.04, 0.01)):
            p = value(cells, o, sp) + t
            write_vtu(case / "out" / "Output" / "Volume" / f"block{b}" / f"Volume.{t:.5e}.vtu", (o, 0.0, 0.0), sp, cells,
                      {"Pressure (Pa)": p, "Velocity Vector (m/s)": np.stack([p, 0 * p, 0 * p], axis=1)}, t)
        return case / "out" / "Output" / "Volume" / "block0" / f"Volume.{t:.5e}.vtu"
    f = frame(1.0)
    frame(2.0)
    h = vtkio.header(f)
    assert h["extent"] == [0, 8, 0, 4, 0, 4] and h["spacing"] == pytest.approx([0.01] * 3) and h["levels"] == [0.02, 0.01]
    want = np.full((4, 4, 8), np.nan, np.float32)  # (z, y, x) samples of the 0.01 m grid
    for cells, o, sp, fac in ((coarse, 0.0, 0.02, 2), (fine, 0.04, 0.01, 1)):
        for (i, j, k), v in zip(cells, value(cells, o, sp) + 1.0):
            x0 = int(round(o / 0.01)) + i * fac
            want[k * fac:(k + 1) * fac, j * fac:(j + 1) * fac, x0:x0 + fac] = v
    arr = vtkio.volume_array(f, "Pressure (Pa)")
    assert arr.shape == (4, 4, 8) and np.array_equal(np.asarray(arr), want, equal_nan=True)
    assert np.isnan(want[0, 0, 4]) and np.isnan(arr[0, 0, 4]) and arr[3, 1, 6] == want[3, 1, 6]
    assert np.array_equal(arr[1:, ::2, 1::3], want[1:, ::2, 1::3], equal_nan=True)
    assert np.array_equal(arr[[0, 3, 2], [1, 2, 0], [0, 7, 3]], want[[0, 3, 2], [1, 2, 0], [0, 7, 3]])
    vec = vtkio.volume_array(f, "Velocity Vector (m/s)")
    assert vec.shape == (4, 4, 8, 3) and np.array_equal(vec[2, :, :, 0], want[2], equal_nan=True)
    for axis, pos, ref in ((2, 0.025, want[2]), (0, 0.045, want[:, :, 4].T), (1, 0.005, want[:, 0])):
        p = vtkio.extract_plane(f, "Pressure (Pa)", "mag", axis, pos)
        assert np.array_equal(p["data"], ref, equal_nan=True) and p["time"] == 1.0
    # the mean is weighted by the cell volume: a coarse cell counts 8 fine ones
    cv, fv = value(coarse, 0.0, 0.02) + 1.0, value(fine, 0.04, 0.01) + 1.0
    m = vtkio.volume_mean(f, "Pressure (Pa)", "mag")
    assert m["mean"] == pytest.approx((8 * cv.sum() + fv.sum()) / (8 * len(cv) + len(fv)))
    assert m["n_cells"] == 71 and m["fluid_volume"] == pytest.approx(8 * 0.02 ** 3 + 63 * 0.01 ** 3)
    pt = vtkio.point_value(f, "Pressure (Pa)", "mag", [0.031, 0.011, 0.025])  # inside the coarse cell (1, 0, 1)
    assert pt["value"] == pytest.approx(1 + 30 + 0 + 1 + 1.0)
    b = vtkio.fluid_bounds(f)
    assert b["lo"] == pytest.approx([0.01, 0.005, 0.005]) and b["hi"] == pytest.approx([0.075, 0.035, 0.035])  # cell centres
    # a 2D slice of the same lattice: pixels, the blocks of both levels in one plane
    for b_, cells, o, sp in ((0, grid(2, 2, 1), 0.0, 0.02), (1, grid(4, 4, 1), 0.04, 0.01)):
        write_vtu(case / "out" / "Output" / "SliceZ_0.015" / f"block{b_}" / "Slice.1.00000e+00.vtu", (o, 0.0, 0.015), sp,
                  cells, {"Pressure (Pa)": value(cells, o, sp)}, 1.0, flat=2)
    s = vtkio.extract_plane(case / "out" / "Output" / "SliceZ_0.015" / "block0" / "Slice.1.00000e+00.vtu",
                            "Pressure (Pa)", "mag", None, None)
    assert s["axis"] == 2 and s["pos"] == pytest.approx(0.015) and s["data"].shape == (4, 8)
    assert s["data"][3, 1] == pytest.approx(1 + 10 + 10) and s["data"][3, 7] == pytest.approx(1 + 75 + 30)
    kinds = {k["kind"]: k for k in cases.inventory(case)["kinds"]}
    assert (kinds["Volume"]["type"], kinds["Volume"]["times"], kinds["Volume"]["levels"]) == ("volume", [1.0, 2.0], [0.02, 0.01])
    assert (kinds["SliceZ_0.015"]["type"], kinds["SliceZ_0.015"]["slice_axis"]) == ("slice", 2)
    assert kinds["SliceZ_0.015"]["slice_pos"] == pytest.approx(0.015)
    # the mesh of a block is the same in every time step: one index per block, shared by the frames
    assert len(list((tmp_path / "cache" / "vtuidx").glob("*.npy"))) == 4


def test_delete_run(client):
    p = client.post("/api/projects", json={"name": "dr", "root": str(client.root)}).json()
    run = config.PROJECTS_DIR / p["id"] / "runs" / "20260101-000000_stats_summary"
    run.mkdir(parents=True)
    (run / "batch_summary.csv").write_text("case,file,variable,mean\n")
    url = f"/api/projects/{p['id']}/runs/{run.name}"
    logout(client)
    assert client.delete(url).status_code == 401
    login(client, "bob")  # not the project owner
    assert client.delete(url).status_code == 403
    logout(client)
    login(client, "tester")
    assert client.delete(url).json() == {"deleted": run.name}
    assert not run.exists() and client.get(f"/api/projects/{p['id']}/runs").json() == []


def test_per_case_job_status(client):
    """A per-case job is done while any case succeeded, whichever case failed."""
    script = client.root / "tool.py"
    script.write_text("import sys\nsys.exit(3 if sys.argv[1] in sys.argv[2:] else 0)\n")
    p = client.post("/api/projects", json={"name": "st", "root": str(client.root)}).json()

    def run(failing: str) -> dict:
        j = client.post(f"/api/projects/{p['id']}/run", json={
            "task": "custom_script", "params": {"script": str(script), "args": "{case_id} " + failing}}).json()
        return wait(client, j["id"])
    for failing in ("R1/caseB", "R2/caseA"):  # a middle case, the last case
        j = run(failing)
        assert (j["status"], j["error"], j["returncode"]) == ("done", "1 of 3 step(s) failed", 3)
    j = run("R1/caseA R1/caseB R2/caseA")
    assert (j["status"], j["error"]) == ("failed", "3 of 3 step(s) failed")


def test_job_interrupted_by_shutdown(tmp_path, monkeypatch):
    """A job still running when the backend stops must not be recorded as done."""
    import asyncio
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(config, "HELPER_MODE", "direct")

    async def main() -> str:
        m = jobs.JobManager()
        await m.startup()
        j = await m.submit("p", "custom_script", "sleeper", [{"argv": ["sleep", "30"]}],
                           tmp_path / "projects" / "p" / "runs" / "r1", {})
        await asyncio.sleep(0.5)
        assert jobs.get_job(j["id"])["status"] == "running"
        await m.shutdown()
        return j["id"]
    j = jobs.get_job(asyncio.run(main()))
    assert (j["status"], j["returncode"]) == ("failed", None) and "restart" in j["error"]


def test_surface_cache_single_builder(tmp_path, monkeypatch):
    """Two requests for the same uncached surface: one conversion, no error, no leftovers."""
    import threading
    from app import vtkio
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    src = tmp_path / "s.vtp"
    pv.Sphere().save(src)
    calls = []
    simplify = vtkio._simplify

    def slow(poly, max_tris):
        calls.append(1)
        time.sleep(0.3)
        return simplify(poly, max_tris)
    monkeypatch.setattr(vtkio, "_simplify", slow)
    out, errs = [], []

    def go():
        try:
            out.append(vtkio.surface_stl(src, 1000, "mesh"))
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    threads = [threading.Thread(target=go) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errs and len(calls) == 1 and len(set(out)) == 1
    assert out[0].read_bytes()[:4] == b"MPM1"
    assert [f.name for f in (tmp_path / "cache" / "surf").iterdir()] == [out[0].name]


def test_binary_responses_not_gzipped(client):
    """The gzip middleware (event loop, level 6) leaves the binary routes alone; the Viewer's
    mesh routes compress their own response in the request thread (routers/case._file_response)."""
    case = str(client.root / "R1" / "caseA")
    r = client.get("/api/case/surface", headers={"Accept-Encoding": "gzip"}, params={
        "path": case, "file": "out/Output/VolumeVOFSurface/block0/VOFSurface.1.00000e+00.vtp", "fmt": "mesh"})
    assert r.status_code == 200 and len(r.content) > 4096 and r.content[:4] == b"MPM1"
    assert r.headers["content-encoding"] == "gzip" and int(r.headers["content-length"]) < len(r.content)
    r = client.get("/api/case/surface", headers={"Accept-Encoding": "identity"}, params={
        "path": case, "file": "out/Output/VolumeVOFSurface/block0/VOFSurface.1.00000e+00.vtp", "fmt": "mesh"})
    assert r.status_code == 200 and "content-encoding" not in r.headers and int(r.headers["content-length"]) == len(r.content)
    r = client.get("/api/tasks", headers={"Accept-Encoding": "gzip"})
    assert len(r.content) > 4096 and r.headers["content-encoding"] == "gzip"
    r = client.get("/api/no/such/endpoint")  # not the page of the UI
    assert r.status_code == 404 and "json" in r.headers["content-type"]


def test_series_stats_use_every_row(client):
    """Window statistics come from the full series: the plotted points are bucket extremes."""
    from app import cases
    case = client.root / "R1" / "caseA"
    rng = np.random.default_rng(0)
    t = np.arange(20000) * 0.01
    v = 1.0 + 0.2 * rng.standard_normal(t.size)
    v[5] = np.nan
    with open(case / "out" / "Stats" / "Noise.txt", "w") as fh:
        fh.write("Time [s]\tSignal [m/s]\tOther [-]\n")
        fh.writelines(f"{a:.6f}\t{b:.9g}\t1\n" for a, b in zip(t, v))
    q = {"path": str(case), "file": "Noise.txt", "columns": ["Signal [m/s]"]}
    full = v[(t >= 100) & (t <= 150)]
    s = client.get("/api/case/series_stats", params={**q, "t_from": 100, "t_to": 150}).json()["stats"]["Signal [m/s]"]
    assert s["n"] == full.size and s["last"] == pytest.approx(v[-1])
    assert (s["mean"], s["std"], s["min"], s["max"]) == pytest.approx((full.mean(), full.std(ddof=1), full.min(), full.max()))
    plotted = client.get("/api/case/series", params=q).json()
    pt, pv = np.array(plotted["t"]), np.array(plotted["columns"]["Signal [m/s]"], float)
    assert len(pt) < t.size and np.nanstd(pv[(pt >= 100) & (pt <= 150)], ddof=1) > 1.2 * s["std"]  # why
    s = client.get("/api/case/series_stats", params=q).json()["stats"]["Signal [m/s]"]
    assert s["n"] == t.size - 1  # the NaN row is not counted
    empty = client.get("/api/case/series_stats", params={**q, "t_from": 1e6}).json()["stats"]["Signal [m/s]"]
    assert empty == {"n": 0, "mean": None, "std": None, "min": None, "max": None, "last": pytest.approx(v[-1])}
    assert client.get("/api/case/series_stats", params={**q, "columns": ["nope"]}).status_code == 404
    assert cases.window_stats(np.array([0.0, 1.0]), np.array([2.0, np.nan]))["std"] is None  # n = 1

    # per-case CSVs of a run
    p = client.post("/api/projects", json={"name": "ss", "root": str(client.root)}).json()
    run = config.PROJECTS_DIR / p["id"] / "runs" / "r1"
    for cid, scale in (("R1/caseA", 1.0), ("R2/caseA", 2.0)):
        (run / cid).mkdir(parents=True)
        (run / cid / "ua.csv").write_text("time [s],UA [W/K],note\n" + "".join(f"{i},{scale * i},x\n" for i in range(5)))
    r = client.get(f"/api/projects/{p['id']}/runs/r1/series_stats",
                   params={"file": "ua.csv", "columns": ["UA [W/K]", "missing"], "t_from": 1, "t_to": 3}).json()
    assert r["R2/caseA"] == {"UA [W/K]": {"n": 3, "mean": 4.0, "std": 2.0, "min": 2.0, "max": 6.0, "last": 8.0}}
    assert list(client.get(f"/api/projects/{p['id']}/runs/r1/series_stats",
                           params={"file": "ua.csv", "columns": ["UA [W/K]"], "cases": ["R1/caseA"]}).json()) == ["R1/caseA"]


def test_job_delete_does_not_block_the_event_loop(tmp_path, monkeypatch):
    """Removing a run folder happens in a thread; the job cannot be re-run meanwhile."""
    import asyncio
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(config, "HELPER_MODE", "direct")
    clear = jobs._clear_run_dir

    def slow(j, recreate):
        time.sleep(0.5)
        return clear(j, recreate)

    async def main() -> float:
        m = jobs.JobManager()
        await m.startup()
        j = await m.submit("p", "custom_script", "quick", [{"argv": ["true"]}],
                           tmp_path / "projects" / "p" / "runs" / "r1", {})
        while jobs.get_job(j["id"])["status"] in ("queued", "running"):
            await asyncio.sleep(0.05)
        monkeypatch.setattr(jobs, "_clear_run_dir", slow)
        ticks = []

        async def tick():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)
        ticker = asyncio.create_task(tick())
        deleting = asyncio.create_task(m.delete(j["id"]))
        await asyncio.sleep(0.1)
        with pytest.raises(RuntimeError):
            await m.rerun(j["id"])
        await deleting
        ticker.cancel()
        assert jobs.get_job(j["id"]) is None and not (tmp_path / "projects" / "p" / "runs" / "r1").exists()
        await m.shutdown()
        return float(np.diff(ticks).max())
    assert asyncio.run(main()) < 0.25


def test_volume_passes_in_slabs(tmp_path, monkeypatch):
    """Whole-volume mean and fluid bounds are read slab by slab in threads: same numbers
    whatever the slab size, also across the blocks of a multi-GPU output."""
    from app import vtkio
    v = tmp_path / "Volume"
    for block, x0 in (("block0", -0.03), ("block1", 0.0)):
        write_vti(v / block / "Volume.1.00000e+00.vti", (3, 5, 4), (x0, 0, 0), True, 1.0)
    f = v / "block0" / "Volume.1.00000e+00.vti"

    def both():
        vtkio._volume_mean.cache_clear()
        vtkio._fluid_bounds.cache_clear()
        return vtkio.volume_mean(f, "Velocity Vector (m/s)", "mag", True), vtkio.fluid_bounds(f)
    whole = both()
    slabs = vtkio._slabs
    monkeypatch.setattr(vtkio, "_slabs", lambda arr: slabs(arr, cells=20))  # one z layer per slab
    assert len(vtkio._slabs(vtkio.volume_array(f, "Velocity Vector (m/s)"))) == 4
    mean, bounds = both()
    assert mean == pytest.approx(whole[0]) and bounds == whole[1]
    # write_vti: fluid 1 fraction is 0 in the first 5 cells of each block, 1 elsewhere
    vel = np.concatenate([np.arange(60).reshape(4, 5, 3)] * 2, axis=2).astype(float)
    w = np.ones((4, 5, 6))
    w[0, 0, :3] = w[0, 0, 3:] = 0
    w[0, 1, :2] = w[0, 1, 3:5] = 0
    assert mean["mean"] == pytest.approx((vel * w).sum() / w.sum()) and mean["n_cells"] == int(w.sum())
    assert bounds["source"] == "volume fractions" and bounds["lo"] == pytest.approx([-0.025, 0.005, 0.005])


def test_cache_is_pruned_least_recently_used_first(tmp_path, monkeypatch):
    from app import vtkio
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_MAX_BYTES", 2500)
    now = time.time()
    for kind, name, age in (("surf", "old.mesh", 300), ("iso", "mid.stl", 200), ("stream", "new.bin", 100)):
        (tmp_path / kind).mkdir(exist_ok=True)
        (tmp_path / kind / name).write_bytes(b"x" * 1000)
        os.utime(tmp_path / kind / name, (now - age, now - age))
    assert vtkio._cached(tmp_path / "surf" / "old.mesh")  # used just now: the oldest file is now "mid"
    vtkio._prune(every=0)
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["new.bin", "old.mesh"]


def test_csv_ids_log_offsets_and_page_caching(client):
    p = client.post("/api/projects", json={"name": "misc", "root": str(client.root)}).json()
    run = config.PROJECTS_DIR / p["id"] / "runs" / "r1"
    run.mkdir(parents=True)
    (run / "x_means.csv").write_text("case,Power [W]\n0100,1e3\n1e3,2\n")
    t = client.get(f"/api/projects/{p['id']}/csv", params={"path": "runs/r1/x_means.csv"}).json()
    assert t["rows"] == [["0100", 1000.0], ["1e3", 2.0]]  # case ids stay text

    # job log read in small chunks: no byte lost or repeated, no character cut in two
    script = client.root / "say.py"
    script.write_text("print('ε = 1 m²/s³ → ok\\n' * 40, end='')\n")
    j = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "custom_script", "cases": ["R2/caseA"], "params": {"script": str(script), "args": ""}}).json()
    j = wait(client, j["id"])
    whole = client.get(f"/api/jobs/{j['id']}/log").json()
    assert "ε = 1 m²/s³ → ok" in whole["text"] and whole["offset"] == whole["size"]
    text, offset = "", 0
    while offset < whole["size"]:
        r = client.get(f"/api/jobs/{j['id']}/log", params={"offset": offset, "limit": 13}).json()
        assert r["offset"] > offset
        text, offset = text + r["text"], r["offset"]
    assert text == whole["text"] and "\ufffd" not in text

    from app import main
    if main.DIST.is_dir():  # the built UI: the page is revalidated, hashed assets are kept
        assert client.get("/").headers["cache-control"] == "no-cache"
        asset = next((main.DIST / "assets").glob("*.css")).name
        assert "immutable" in client.get(f"/assets/{asset}").headers["cache-control"]


def test_concurrent_project_edits_are_not_lost(client, monkeypatch):
    import threading
    from app.routers import projects as pr
    p = client.post("/api/projects", json={"name": "lock", "root": str(client.root)}).json()
    save = pr.save

    def slow_save(proj):  # widens the window between load and save
        time.sleep(0.02)
        save(proj)
    monkeypatch.setattr(pr, "save", slow_save)
    edits = [pr.ProjectPatch(included={"R1/caseA": False}), pr.ProjectPatch(included={"R1/caseB": False}),
             pr.ProjectPatch(included={"R2/caseA": False}), pr.ProjectPatch(notes="kept")]
    start = threading.Barrier(len(edits))

    def go(body):
        start.wait()
        pr.patch_project(p["id"], body, None)
    threads = [threading.Thread(target=go, args=(b,)) for b in edits]
    [t.start() for t in threads]
    [t.join() for t in threads]
    after = pr.load(p["id"])
    assert after["notes"] == "kept" and not any(c["included"] for c in after["cases"])
    assert not list((config.PROJECTS_DIR / p["id"]).glob("*.tmp"))


def test_restart_signals_only_its_own_job_process(tmp_path, monkeypatch):
    """A job marked running at start-up is failed; its stored PID is signalled only when
    that process really is the job (a PID reused after a reboot must be left alone)."""
    import asyncio
    import subprocess
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(config, "HELPER_MODE", "direct")
    jobs.init_db()
    procs = {}
    for name, cwd in (("mine", tmp_path / "projects" / "p" / "runs" / "mine"), ("other", tmp_path)):
        run = tmp_path / "projects" / "p" / "runs" / name
        run.mkdir(parents=True)
        procs[name] = subprocess.Popen(["sleep", "30"], cwd=cwd, start_new_session=True)
        with jobs._conn() as c:
            c.execute(f"INSERT INTO jobs ({', '.join(jobs._COLS)}) VALUES ({', '.join('?' * len(jobs._COLS))})",
                      (name, "p", "custom_script", name, "running", "[]", str(run), time.time(), time.time(),
                       None, None, procs[name].pid, 0, "{}", None, "tester"))
    try:
        async def main():
            m = jobs.JobManager()
            await m.startup()
            await m.shutdown()
        asyncio.run(main())
        assert procs["mine"].wait(timeout=5) == -15       # SIGTERM
        assert procs["other"].poll() is None              # untouched
        assert {jobs.get_job(n)["status"] for n in procs} == {"failed"}
    finally:
        for pr_ in procs.values():
            pr_.kill()


def test_marker_write_is_not_retried_on_every_load(client, monkeypatch):
    from app import caseid
    calls = []
    monkeypatch.setattr(caseid, "write_marker", lambda folder, uid, user: calls.append(folder) or False)
    p = client.post("/api/projects", json={"name": "ro", "root": str(client.root)}).json()
    assert len(calls) == 3 and not any(c["id_written"] for c in p["cases"])
    for _ in range(3):
        client.get(f"/api/projects/{p['id']}")
    assert len(calls) == 3


def test_decimation_bound_does_not_grow_with_columns(client):
    """Several columns share the bucket budget: <= 2 * max_points + 2 rows, peaks of every column kept."""
    from app import cases
    rng = np.random.default_rng(1)
    n, k, mp = 60000, 12, 500
    v = rng.standard_normal((n, k))
    spikes = rng.choice(np.arange(1, n - 1), k, replace=False)
    v[spikes, np.arange(k)] = 50.0  # one peak per column, each in another row
    v[100:200, 3] = np.nan
    idx = cases.decimate_idx(v, mp)
    assert len(idx) <= 2 * mp + 2 and (np.diff(idx) > 0).all() and (idx[0], idx[-1]) == (0, n - 1)
    assert set(spikes) <= set(idx)
    kept = np.full_like(v, np.nan)
    kept[idx] = v[idx]
    edges = np.linspace(0, n, mp // k + 1).astype(int)
    for a, b in zip(edges[:-1], edges[1:]):  # min and max of every bucket of every column
        np.testing.assert_array_equal(np.nanmax(kept[a:b], axis=0), np.nanmax(v[a:b], axis=0))
        np.testing.assert_array_equal(np.nanmin(kept[a:b], axis=0), np.nanmin(v[a:b], axis=0))
    assert 2 * mp - 50 < len(cases.decimate_idx(v[:, 0], mp)) <= 2 * mp + 2  # one column: the whole budget
    assert len(cases.decimate_idx(v[:, :3], 2)) <= 6  # more columns than buckets

    case = client.root / "R1" / "caseA"
    cols = [f"S{j} [m/s]" for j in range(k)]
    with open(case / "out" / "Stats" / "Wide.txt", "w") as fh:
        fh.write("\t".join(["Time [s]", *cols]) + "\n")
        fh.writelines("\t".join([f"{i * 0.01:.2f}", *(f"{x:.9g}" for x in row)]) + "\n" for i, row in enumerate(v[:20000]))
    s = client.get("/api/case/series", params={"path": str(case), "file": "Wide.txt", "columns": cols, "max_points": 400}).json()
    assert len(s["t"]) <= 802 and all(len(s["columns"][c]) == len(s["t"]) for c in cols)
    for j, c in enumerate(cols):
        assert np.nanmax(np.array(s["columns"][c], float)) == pytest.approx(np.nanmax(v[:20000, j]))

    p = client.post("/api/projects", json={"name": "dec", "root": str(client.root)}).json()
    out = config.PROJECTS_DIR / p["id"] / "runs" / "r1" / "R1" / "caseA"
    out.mkdir(parents=True)
    with open(out / "wide.csv", "w") as fh:
        fh.write(",".join(["time [s]", *cols]) + "\n")
        fh.writelines(",".join([str(i), *(f"{x:.9g}" for x in row)]) + "\n" for i, row in enumerate(v[:20000]))
    s = client.get(f"/api/projects/{p['id']}/runs/r1/series",
                   params={"file": "wide.csv", "columns": cols, "max_points": 400}).json()["R1/caseA"]
    assert len(s["t"]) <= 802
    assert max(x for x in s["columns"][cols[5]] if x is not None) == pytest.approx(np.nanmax(v[:20000, 5]))


def test_run_summaries_in_one_request(client):
    """Every per-case *_summary.csv of a run in one reply (guests may read, as /csv)."""
    p = client.post("/api/projects", json={"name": "sum", "root": str(client.root)}).json()
    run = config.PROJECTS_DIR / p["id"] / "runs" / "r1"
    (run / "R1" / "caseA").mkdir(parents=True)
    (run / "R2" / "caseA" / "velocity").mkdir(parents=True)
    (run / "R1" / "caseB").mkdir(parents=True)
    (run / "R1" / "caseA" / "ua_summary.csv").write_text("case,UA [W/K],note\n0100,12.5,ok\n")
    (run / "R2" / "caseA" / "velocity" / "zoner_summary.csv").write_text("case,CV (velocity) [(m/s)/(m/s)]\nR2/caseA,0.25\n")
    (run / "R1" / "caseA" / "ua.csv").write_text("time [s],UA [W/K]\n0,1\n")   # not a summary
    (run / "batch_summary.csv").write_text("case,file,variable,mean\n")         # run level: not per case
    secret = config.PROJECTS_DIR / p["id"] / "outside_summary.csv"
    secret.write_text("case,x\nsecret,1\n")
    (run / "R1" / "caseB" / "link_summary.csv").symlink_to(secret)              # leaves the run folder
    url = f"/api/projects/{p['id']}/runs/r1/summaries"
    r = client.get(url).json()
    assert r["files"] == [
        {"path": "R1/caseA/ua_summary.csv", "columns": ["case", "UA [W/K]", "note"], "rows": [["0100", 12.5, "ok"]], "truncated": False},
        {"path": "R2/caseA/velocity/zoner_summary.csv", "columns": ["case", "CV (velocity) [(m/s)/(m/s)]"],
         "rows": [["R2/caseA", 0.25]], "truncated": False}]
    assert r["failed"] == ["R1/caseB/link_summary.csv"] and "secret" not in json.dumps(r)
    (run / "R1" / "caseA" / "ua_summary.csv").write_text("case,UA [W/K],note\n0100,99.25,again\n")  # a re-run: read again
    assert client.get(url).json()["files"][0]["rows"] == [["0100", 99.25, "again"]]
    logout(client)
    assert client.get(url).status_code == 200
    assert client.get(f"/api/projects/{p['id']}/runs/nope/summaries").status_code == 404


def test_run_zip_is_streamed(client, tmp_path, monkeypatch):
    """The zip is built while it is sent: nothing in the cache, an unreadable file is left out."""
    import io
    import zipfile
    p = client.post("/api/projects", json={"name": "zip", "root": str(client.root)}).json()
    run = config.PROJECTS_DIR / p["id"] / "runs" / "r1"
    (run / "a").mkdir(parents=True)
    table = "case,value\n" + "caseA,1.5\n" * 200000  # 2 MB: several chunks
    image = os.urandom(3000)
    (run / "x.csv").write_text(table)
    (run / "a" / "p.png").write_bytes(image)
    locked = run / "a" / "locked.csv"
    locked.write_text("x\n")
    locked.chmod(0)
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "no-cache")  # nowhere to build a file
    try:
        r = client.get(f"/api/projects/{p['id']}/zip", params={"path": "runs/r1"})
    finally:
        locked.chmod(0o644)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert f'filename="{p["id"]}_r1.zip"' in r.headers["content-disposition"] and "content-encoding" not in r.headers
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.testzip() is None
    want = ["r1/a/p.png", "r1/x.csv"] if os.geteuid() else ["r1/a/locked.csv", "r1/a/p.png", "r1/x.csv"]
    assert z.namelist() == want
    assert z.read("r1/x.csv").decode() == table and z.read("r1/a/p.png") == image
    assert z.getinfo("r1/x.csv").compress_size < len(table) // 10 and z.getinfo("r1/a/p.png").compress_type == zipfile.ZIP_STORED
    assert len(r.content) < len(table) // 5 and not (tmp_path / "no-cache").exists()
    one = client.get(f"/api/projects/{p['id']}/zip", params={"path": "runs/r1/x.csv"})
    assert zipfile.ZipFile(io.BytesIO(one.content)).namelist() == ["x.csv"]
    assert client.get(f"/api/projects/{p['id']}/zip", params={"path": "runs/nope"}).status_code == 404


def test_stale_exports_removed_at_startup(tmp_path, monkeypatch):
    """Zips left in the cache by the former build-then-send export go when the service starts."""
    from fastapi.testclient import TestClient

    from app.main import app
    data = tmp_path / "app"
    for k, v in (("DATA_DIR", data), ("PROJECTS_DIR", data / "projects"), ("CACHE_DIR", data / "cache"),
                 ("DB_PATH", data / "jobs.db"), ("SECRET_PATH", data / "secret.key"), ("HELPER_MODE", "direct")):
        monkeypatch.setattr(config, k, v)
    (data / "cache" / "surf").mkdir(parents=True)
    (data / "cache" / "export_p1_1764000000.zip").write_bytes(b"half a zip")
    (data / "cache" / "surf" / "keep.mesh").write_bytes(b"MPM1")
    jobs.manager.__init__()
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
        assert [f.name for f in (data / "cache").iterdir()] == ["surf"]
        assert (data / "cache" / "surf" / "keep.mesh").is_file()


def test_job_log_tail(client):
    """offset < 0 reads the end of the log: starts on a character, says where, continues from there."""
    p = client.post("/api/projects", json={"name": "tail", "root": str(client.root)}).json()
    script = client.root / "quiet.py"
    script.write_text("print('x')\n")
    j = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "custom_script", "cases": ["R2/caseA"], "params": {"script": str(script), "args": ""}}).json()
    j = wait(client, j["id"])
    log = Path(j["run_dir"]) / "job.log"
    url = f"/api/jobs/{j['id']}/log"
    body = ("ε→" * 500 + "\nlast line é😀\n").encode()  # characters of 2, 3 and 4 bytes
    log.write_bytes(body)
    for limit in range(20, 40):  # every way the first byte can fall into a character
        r = client.get(url, params={"offset": -1, "limit": limit}).json()
        assert r["size"] == r["offset"] == len(body)
        assert 0 <= r["start"] - (len(body) - limit) <= 3
        assert r["text"] == body[r["start"]:].decode() and "\ufffd" not in r["text"]
    starts = {client.get(url, params={"offset": -1, "limit": n}).json()["start"] for n in range(1000, 1005)}
    assert len(starts) == 3 and all(s % 5 in (0, 2) for s in starts)  # ε→ε→...: only first bytes of characters
    whole = client.get(url, params={"offset": -1}).json()  # a short log: all of it
    assert whole["start"] == 0 and whole["text"] == body.decode() and whole["offset"] == len(body)
    with open(log, "ab") as fh:
        fh.write("more → output\n".encode())
    r = client.get(url, params={"offset": whole["offset"]}).json()
    assert (r["start"], r["text"], r["offset"]) == (len(body), "more → output\n", r["size"])
    log.unlink()
    assert client.get(url, params={"offset": -1}).json() == {"start": 0, "offset": 0, "size": 0, "text": ""}


def test_incomplete_vti_is_refused(client):
    """A .vti that is still being written is an error for that frame, never data read past its end."""
    vol = "out/Output/Volume/block0/Volume.{}.00000e+00.vti"
    last = "Fluid 2 (Oil) Volume Fraction (-)"
    for cid in ("R1/caseA", "R1/caseB"):  # raw appended (memory-mapped) / compressed (read by VTK)
        case = client.root / cid
        f = case / vol.format(2)
        q = {"path": str(case), "file": vol.format(2), "array": last, "axis": 2, "pos": 0.015, "mask": False}
        vel = {**q, "array": "Velocity Vector (m/s)", "comp": "0"}
        assert client.get("/api/case/plane", params=q).status_code == 200
        whole = f.read_bytes()
        f.write_bytes(whole[:-300])  # the last array and the closing tags are not there yet
        r = client.get("/api/case/plane", params=q)
        assert r.status_code == 409 and "not complete" in r.json()["detail"] and f.name in r.json()["detail"]
        assert client.get("/api/case/plane", params={**vel, "mask": True}).status_code == 409  # the mask needs the fractions
        assert client.get("/api/case/mean", params={"path": str(case), "file": vol.format(2), "array": last}).status_code == 409
        assert client.get("/api/case/fluid_center", params={"path": str(case), "file": vol.format(2)}).status_code == 409
        assert client.get("/api/case/iso", params={**q, "level": 0.5}).status_code == 409
        if cid == "R1/caseA":  # an array that is written out is served from the memory map
            r = client.get("/api/case/plane", params=vel)
            assert r.status_code == 200
            np.testing.assert_array_equal(np.frombuffer(r.content, "<f4"), np.arange(30, 60, dtype=np.float32))
        # the other frames are not affected; a series leaves the unfinished frame blank
        assert client.get("/api/case/plane", params={**q, "file": vol.format(1)}).status_code == 200
        body = {"path": str(case), "files": [vol.format(1), vol.format(2)], "array": last, "p": [0.03, 0.02, 0.02], "mask": False}
        pts = client.post("/api/case/point", json=body).json()["points"]
        assert pts[0]["value"] == 0.0 and pts[1]["value"] is None and pts[1]["incomplete"]
        assert client.post("/api/case/point", json={**body, "files": [vol.format(2)]}).status_code == 409
        region = {"path": str(case), "files": body["files"], "array": last, "axis": 2, "pos": 0.015, "mask": False,
                  "poly": [[0, 0], [0.06, 0], [0.06, 0.05], [0, 0.05]]}
        fr = client.post("/api/case/region_series", json=region).json()["frames"]
        assert fr[0]["mean"] == 0.0 and fr[1]["mean"] is None and fr[1]["incomplete"] and fr[1]["unit"] == fr[0]["unit"]
        assert client.post("/api/case/region_series", json={**region, "files": [vol.format(2)]}).status_code == 409
        f.write_bytes(whole)  # written out: read as before
        r = client.get("/api/case/plane", params=q)
        assert r.status_code == 200 and not np.frombuffer(r.content, "<f4").any()


def test_warm_queue_is_bounded_and_replaced(tmp_path, monkeypatch):
    """A warm-up request counts 40 time steps and replaces what still waits for the same output."""
    import threading
    from app import vtkio
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    gate, started, done = threading.Event(), threading.Event(), []

    def convert(p, max_tris, fmt):
        done.append((p.parent.parent.name, p.parent.name, p.name, max_tris))
        started.set()
        gate.wait(10)
    monkeypatch.setattr(vtkio, "surface_stl", convert)

    def frames(kind: str, n: int, blocks: int = 1) -> list[Path]:
        out = []
        for i in range(n):
            for b in range(blocks):
                f = tmp_path / kind / f"block{b}" / f"s.{i:03d}.vtp"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.touch()
                out.append(f)
        return out
    vof, body = frames("VOF", 60, 2), frames("Body", 3)
    try:
        assert vtkio.warm_surfaces(vof, 1000) == 80  # 40 time steps x 2 blocks of the 60 asked for
        assert started.wait(5)                       # the first conversion is under way
        assert vtkio.warm_surfaces(body, 1000) == 3  # another output goes first, VOF keeps waiting
        with vtkio._warm_lock:
            assert len(vtkio._warm_queue) == 3 + 79
        assert vtkio.warm_surfaces(vof[100:104], 500) == 4  # VOF again: its 79 waiting conversions are dropped
        with vtkio._warm_lock:
            waiting = [(it[1].parent.parent.name, it[1].parent.name, it[1].name, it[2]) for it in vtkio._warm_queue]
        assert waiting == [("VOF", "block0", "s.050.vtp", 500), ("VOF", "block1", "s.050.vtp", 500),
                           ("VOF", "block0", "s.051.vtp", 500), ("VOF", "block1", "s.051.vtp", 500),
                           ("Body", "block0", "s.000.vtp", 1000), ("Body", "block0", "s.001.vtp", 1000),
                           ("Body", "block0", "s.002.vtp", 1000)]
        many = [f for k in range(30) for f in frames(f"K{k}", 40)]
        for k in range(30):  # many outputs: what waits stays bounded, the newest first
            vtkio.warm_surfaces(many[40 * k:40 * k + 40], 1000)
        with vtkio._warm_lock:
            assert len(vtkio._warm_queue) == vtkio._WARM_MAX and vtkio._warm_queue[0][1] == many[40 * 29]
        vtkio.stop_warming()
        assert vtkio.warm_surfaces(body, 1000) == 3
    finally:
        gate.set()
    t0 = time.time()
    while vtkio._warm_running and time.time() - t0 < 10:
        time.sleep(0.02)
    assert done == [("VOF", "block0", "s.000.vtp", 1000), *[("Body", "block0", f"s.{i:03d}.vtp", 1000) for i in range(3)]]


def _png(w: int, h: int, rgb=(200, 30, 30)) -> bytes:
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), rgb).save(buf, "PNG")
    return buf.getvalue()


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs ffmpeg")
def test_movie(client):
    """Viewer movies: frames posted in order are encoded to an MP4 that is fetched once and removed."""
    from app.routers import movie
    r = client.post("/api/movie", json={"fps": 5, "name": "case/1 Volume t0-2"})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    folder = config.CACHE_DIR / "movie" / mid
    assert folder.is_dir()
    # an odd frame size is padded for yuv420p; the frames must come in order and be images
    for i in range(4):
        r = client.post(f"/api/movie/{mid}/frame?index={i}", content=_png(101, 61, (40 * i, 80, 160)))
        assert r.status_code == 200 and r.json()["frames"] == i + 1, r.text
    assert client.post(f"/api/movie/{mid}/frame?index=9", content=_png(101, 61)).status_code == 409
    assert client.post(f"/api/movie/{mid}/frame?index=4", content=b"not an image").status_code == 422
    # another user cannot touch it, a guest cannot start one
    logout(client)
    assert client.post("/api/movie", json={"fps": 5}).status_code == 401
    login(client, "other")
    assert client.post(f"/api/movie/{mid}/finish").status_code == 404
    assert client.get(f"/api/movie/{mid}/file").status_code == 404
    logout(client)
    login(client, "tester")
    assert client.get(f"/api/movie/{mid}/file").status_code == 409  # not finished yet
    r = client.post(f"/api/movie/{mid}/finish")
    assert r.status_code == 200, r.text
    assert r.json()["frames"] == 4 and r.json()["bytes"] > 0
    r = client.get(f"/api/movie/{mid}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
    assert 'filename="case_1_Volume_t0-2.mp4"' in r.headers["content-disposition"]
    assert r.content[4:8] == b"ftyp" and "content-encoding" not in r.headers
    assert not folder.exists() and mid not in movie._movies  # fetched once, then removed
    assert client.get(f"/api/movie/{mid}/file").status_code == 404
    # limits: two open movies per user; cancel removes one; a movie without frames is refused
    a, b = (client.post("/api/movie", json={"fps": 2}).json()["id"] for _ in range(2))
    assert client.post("/api/movie", json={"fps": 2}).status_code == 429
    assert client.delete(f"/api/movie/{a}").status_code == 200
    assert not (config.CACHE_DIR / "movie" / a).exists()
    assert client.post(f"/api/movie/{b}/finish").status_code == 422
    assert not (config.CACHE_DIR / "movie" / b).exists()
    assert client.post("/api/movie", json={"fps": 0}).status_code == 422


# --------------------------------------------------------------------------- PIMC workflow

def _pimc_inputs(case: Path, times=(1.0, 2.0)) -> None:
    """What the PIMC workflow reads besides the Volume frames of make_case."""
    for name in ("Tank.stl", "Moving Body.stl", "Fluid Height Box.stl"):
        pv.Cube().save(case / name)
    out = case / "out" / "Output"
    for ti in times:
        write_vti(out / "Volume" / "block0" / f"Volume.{ti:.5e}.vti", (6, 5, 4), (0, 0, 0), True, ti)
        img = pv.read(out / "Volume" / "block0" / f"Volume.{ti:.5e}.vti")
        img.cell_data["Energy Dissipation Rate (W/kg)"] = np.ones(img.n_cells, np.float32)
        img.cell_data["Volume Fraction (-)"] = np.ones(img.n_cells, np.float32)
        w = vtk.vtkXMLImageDataWriter()
        w.SetFileName(str(out / "Volume" / "block0" / f"Volume.{ti:.5e}.vti"))
        w.SetInputData(img)
        w.SetDataModeToAppended()
        w.EncodeAppendedDataOff()
        w.SetCompressorTypeToNone()
        w.SetHeaderTypeToUInt64()
        w.Write()
        d = out / "VolumeMovingBody_Moving Body" / "block0"
        d.mkdir(parents=True, exist_ok=True)
        pv.Sphere(radius=0.01).save(d / f"Moving Body Output Mesh.{ti:.5e}.vtp")


@pytest.fixture
def pimc(client, tmp_path, monkeypatch):
    """The client with a stand-in for pimc_workflow.py: `plan` is answered by the real script
    (it needs no more than the standard library), `run` writes the progress file and a summary."""
    if not config.PIMC.is_file():
        pytest.skip("PIMC_Purdue/pimc_workflow.py is not installed")
    fake = tmp_path / "fake_pimc.py"
    fake.write_text(
        "import json, runpy, sys, time, pathlib\n"
        f"REAL = {str(config.PIMC)!r}\n"
        "if sys.argv[1] == 'plan':\n"
        "    sys.argv[0] = REAL\n"
        "    runpy.run_path(REAL, run_name='__main__')\n"
        "    raise SystemExit(0)\n"
        "a = sys.argv\n"
        "case, out, prog = pathlib.Path(a[2]), pathlib.Path(a[a.index('--output-dir') + 1]), pathlib.Path(a[a.index('--progress') + 1])\n"
        "def write(state, frac, status):\n"
        "    prog.write_text(json.dumps({'version': 1, 'state': state, 'fraction': frac, 'eta_s': 5, 'updated': time.time(),\n"
        "        'stages': [{'id': 'optimize', 'label': 'Optimise compartments', 'status': status, 'fraction': frac, 'detail': 'generation 3 of 10'}],\n"
        "        'series': [{'id': 'optimize', 'label': 'IQR', 'x_label': 'generation', 'points': [[1, 5.0], [2, 4.5]]}]}))\n"
        "write('running', 0.4, 'running')\n"
        "time.sleep(float((case / 'sleep.txt').read_text()) if (case / 'sleep.txt').exists() else 0)\n"
        "if (case / 'fail.txt').exists():\n"
        "    sys.exit(7)\n"
        "(out / 'pimc_summary.csv').write_text('case,Snapshot time [s]\\n%s,%s\\n' % (case.name, a[a.index('--time') + 1]))\n"
        "(out / 'args.json').write_text(json.dumps(a[1:]))\n"
        "write('done', 1.0, 'done')\n")
    monkeypatch.setattr(config, "PIMC", fake)
    monkeypatch.setattr(config, "PIMC_PY", sys.executable)
    for case in ("R1/caseA", "R1/caseB", "R2/caseA"):
        _pimc_inputs(client.root / case)
    return client


def test_pimc_plan_lists_the_batch_and_its_common_time(pimc):
    client = pimc
    # caseB stopped earlier and has one frame more at an odd time: only 1 and 2 s are shared
    _pimc_inputs(client.root / "R1" / "caseA", times=(1.0, 2.00002, 3.0))
    (client.root / "R1" / "caseA" / "out" / "Output" / "Volume" / "block0" / "Volume.2.00000e+00.vti").unlink()
    p = client.post("/api/projects", json={"name": "pb", "root": str(client.root)}).json()
    (client.root / "R1" / "later_case" / "out" / "Stats").mkdir(parents=True)  # simulated after the project was made
    (client.root / "R1" / "notes").mkdir()
    t = next(t for t in client.get("/api/tasks").json() if t["id"] == "pimc")
    assert t["label"] == "PIMC Workflow" and t["job_per_case"] is True
    plan = client.get(f"/api/projects/{p['id']}/pimc/plan").json()
    # the folder holding most selected cases is proposed; folders of the project are offered
    assert plan["folder"] == str(client.root / "R1") and plan["inside_project"]
    assert [(f["path"], f["cases"]) for f in plan["folders"]] == [(str(client.root / "R1"), 2), (str(client.root / "R2"), 1)]
    assert [c["id"] for c in plan["cases"]] == ["R1/caseA", "R1/caseB"] and all(c["ready"] for c in plan["cases"])
    assert plan["common_times"] == [1.0, 2.00002] and plan["time"] == 2.00002 and plan["problems"] == []
    a = plan["cases"][0]
    assert a["frames"] == 3 and a["last_time"] == 3.0 and a["frame"]["time"] == 2.00002
    assert a["cleanup"]["volume"]["files"] == 2 and a["cleanup"]["all"]["files"] == 2 + 2  # + the two slice frames
    assert a["cleanup"]["allowed"] is True and a["solver"]["state"] == "no log"
    # a case folder that is not a case of the project yet is named, not run
    assert plan["unlisted"] == ["later_case"]
    # the time point wanted; one that not every case has is refused with the ones they share
    assert client.get(f"/api/projects/{p['id']}/pimc/plan", params={"time": 1}).json()["time"] == 1.0
    odd = client.get(f"/api/projects/{p['id']}/pimc/plan", params={"time": 3}).json()
    assert odd["time"] is None and "1, 2.00002" in odd["problems"][0]
    # only the ticked cases must share the time point
    one = client.get(f"/api/projects/{p['id']}/pimc/plan", params={"cases": ["R1/caseA"]}).json()
    assert one["time"] == 3.0 and [c["selected"] for c in one["cases"]] == [True, False]
    # another folder of the project; one outside it; what the workflow cannot run on
    r2 = client.get(f"/api/projects/{p['id']}/pimc/plan", params={"folder": str(client.root / "R2")}).json()
    assert [c["id"] for c in r2["cases"]] == ["R2/caseA"] and r2["time"] == 2.0
    out = client.get(f"/api/projects/{p['id']}/pimc/plan", params={"folder": str(client.root)}).json()
    assert out["cases"] == [] and "no case of the project" in out["problems"][0]
    assert client.get(f"/api/projects/{p['id']}/pimc/plan", params={"folder": "/etc"}).status_code == 403
    (client.root / "R2" / "caseA" / "Tank.stl").unlink()
    r2 = client.get(f"/api/projects/{p['id']}/pimc/plan", params={"folder": str(client.root / "R2")}).json()
    assert not r2["cases"][0]["ready"] and "Tank.stl" in r2["cases"][0]["problems"][0]
    bad = client.post(f"/api/projects/{p['id']}/run", json={"task": "pimc", "cases": ["R2/caseA"]})
    assert bad.status_code == 422 and "Tank.stl" in bad.json()["detail"]
    assert client.get(f"/api/projects/{p['id']}/runs").json() == []  # nothing was started


def test_pimc_runs_one_job_per_case_side_by_side(pimc, monkeypatch):
    client = pimc
    monkeypatch.setattr(config, "MAX_PARALLEL_JOBS", 2)
    for case in ("R1/caseA", "R1/caseB", "R2/caseA"):
        (client.root / case / "sleep.txt").write_text("2.5")
    (client.root / "R1" / "caseB" / "fail.txt").write_text("")
    p = client.post("/api/projects", json={"name": "pj", "root": str(client.root)}).json()
    # a job of another calculation: the per-case jobs do not wait behind it, nor it behind them
    script = client.root / "slow.py"
    script.write_text("import time\ntime.sleep(2.5)\n")
    other = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "custom_script", "cases": ["R2/caseA"], "params": {"script": str(script), "args": ""}}).json()
    j = client.post(f"/api/projects/{p['id']}/run", json={
        "task": "pimc", "params": {"cleanup": "volume", "population": 50, "generations": 2, "workers": 3, "min_share": 0.5},
        "label": "batch 7"}).json()
    assert len(j["batch"]) == 3 and j["id"] == j["batch"][0]
    time.sleep(1.2)
    js = {x["id"]: x for x in client.get("/api/jobs", params={"project": p["id"]}).json()}
    batch = [js[i] for i in j["batch"]]
    assert [x["label"] for x in batch] == ["batch 7: caseA", "batch 7: caseB", "batch 7: caseA #2"]
    assert [x["params"]["cases"] for x in batch] == [["R1/caseA"], ["R1/caseB"], ["R2/caseA"]]
    assert len({x["run_dir"] for x in batch}) == 3
    assert [x["status"] for x in batch] == ["running", "running", "queued"]  # two at a time
    assert js[other["id"]]["status"] == "running"
    # what the script reports about itself, for the list and for one job
    prog = client.get("/api/jobs/progress", params={"project": p["id"]}).json()
    assert prog[batch[0]["id"]] == {"fraction": 0.4, "eta_s": 5, "stage": "Optimise compartments", "detail": "generation 3 of 10"}
    assert batch[2]["id"] not in prog and other["id"] not in prog
    one = client.get(f"/api/jobs/{batch[0]['id']}/progress").json()
    assert one["status"] == "running" and one["progress"]["stages"][0]["status"] == "running"
    assert one["progress"]["series"][0]["points"] == [[1, 5.0], [2, 4.5]]
    assert client.get(f"/api/jobs/{other['id']}/progress").json()["progress"] is None
    assert client.get("/api/jobs/nope/progress").status_code == 404
    done = [wait(client, i) for i in j["batch"]]
    assert [x["status"] for x in done] == ["done", "failed", "done"]
    # every job got the batch's common time point and the settings
    a = json.loads((Path(done[0]["run_dir"]) / "R1" / "caseA" / "args.json").read_text())
    assert a[:2] == ["run", str(client.root / "R1" / "caseA")]
    assert float(a[a.index("--time") + 1]) == 2.0 and float(a[a.index("--time-tol") + 1]) == pytest.approx(0.02)
    assert a[a.index("--cleanup") + 1] == "volume" and a[a.index("--population") + 1] == "50"
    assert a[a.index("--workers") + 1] == "3" and "--keep-vtk" not in a and "--no-raw-plots" not in a
    assert float(a[a.index("--min-share") + 1]) == 0.005  # per cent on the form, a share for the script
    assert done[0]["params"]["params"]["time"] == 2.0
    # hosted mode: the root-installed launcher supplies interpreter and script, the job the arguments
    cmd = done[0]["commands"][0]["argv"]
    assert jobs.launcher_argv("pimc", cmd, "ann")[-len(cmd) + 1:] == ["--", *cmd[2:]] and cmd[2] == "run"
    assert jobs.launcher_argv("pimc", cmd, "ann")[jobs.launcher_argv("pimc", cmd, "ann").index("--task") + 1] == "pimc"
    # the stage the failed job's script left open ended with the job
    failed = client.get(f"/api/jobs/{done[1]['id']}/progress").json()["progress"]
    assert failed["state"] == "failed" and failed["stages"][0]["status"] == "failed"
    assert client.get(f"/api/jobs/{done[0]['id']}/progress").json()["progress"]["state"] == "done"
    runs = client.get(f"/api/projects/{p['id']}/runs").json()
    assert sum(r["task"] == "pimc" for r in runs) == 3
    assert "R1/caseA/pimc_summary.csv" in next(r for r in runs if r["job_id"] == done[0]["id"])["csvs"]
    wait(client, other["id"])


def test_task_missing_from_the_launcher_configuration(client, tmp_path, monkeypatch):
    """Hosted mode: a calculation newer than /etc/mstar_post/helper.conf is refused with what to do."""
    conf = tmp_path / "helper.conf"
    conf.write_text(json.dumps({"tasks": {"stats_summary": ["python3", "x.py"]}}))
    monkeypatch.setenv("MSTAR_POST_HELPER_CONF", str(conf))
    assert jobs.launcher_missing("pimc", "ann") is None  # direct mode: no launcher involved
    monkeypatch.setattr(config, "HELPER_MODE", "sudo")
    assert "update_helpers.sh" in jobs.launcher_missing("pimc", "ann")
    assert jobs.launcher_missing("dispersion", "ann") is None  # shares the stats_summary launcher
    assert jobs.launcher_missing("pimc", auth.server_account()) is None  # runs without the launcher
    conf.write_text(json.dumps({"tasks": {"pimc": ["python3", "x.py"]}}))
    assert jobs.launcher_missing("pimc", "ann") is None


def test_pimc_cleanup_is_left_out_while_a_solver_of_the_batch_runs(monkeypatch):
    """The time point the cases share is then not the end of the simulations: deleting the other
    frames would take the final frames of the cases that have finished."""
    from app import pimc as P, tasks as T
    cases = [{"id": "a", "path": "/r/a"}, {"id": "b", "path": "/r/b"}]
    row = {"name": "a", "path": "/r/a", "problems": [], "solver": {"state": "complete"}}
    plan = {"cases": [row, {**row, "name": "b", "path": "/r/b", "solver": {"state": "running"}}],
            "common_times": [1.0, 2.0], "time": 2.0, "tolerance": 0.02, "problems": []}
    monkeypatch.setattr(P, "plan", lambda paths, only=None, time=None: plan)
    out = T._pimc_prepare({"id": "x"}, cases, T.coerce(T.PIMC, {}))
    assert (out["time"], out["time_tol"], out["cleanup"]) == (2.0, 0.02, "none") and "still running" in out["cleanup_note"]
    plan["cases"][1]["solver"]["state"] = "complete"
    out = T._pimc_prepare({"id": "x"}, cases, T.coerce(T.PIMC, {}))
    assert out["cleanup"] == "all" and "cleanup_note" not in out  # the default the task was asked for
    assert T.coerce(T.PIMC, {"cleanup": "none"})["cleanup"] == "none"
    for bad in ({"cleanup": "everything"}, {"population": 5}, {"workers": 0}, {"min_share": 25}, {"time": -1}):
        with pytest.raises(Exception) as e:
            T.coerce(T.PIMC, bad)
        assert e.value.status_code == 422, bad


def test_pimc_export_zips_json_files_and_figures(pimc):
    """One zipped folder with the JSON files and figures of PIMC runs: a folder per case, the
    newest run named first wins for a case, tables and logs stay out."""
    import io
    import zipfile
    client = pimc
    p = client.post("/api/projects", json={"name": "px", "root": str(client.root)}).json()
    j = client.post(f"/api/projects/{p['id']}/run", json={"task": "pimc", "params": {"cleanup": "none"}}).json()
    runs = [Path(wait(client, i)["run_dir"]) for i in j["batch"]]
    for k, (run, case) in enumerate(zip(runs, ("R1/caseA", "R1/caseB", "R2/caseA"))):
        out = run / case
        (out / "args.json").unlink()  # written by the stand-in script only
        (out / "results" / "mesh_compart").mkdir(parents=True)
        (out / "results" / "flow_matrices.json").write_text(json.dumps({"volumes": [k]}))
        (out / "results" / "best_individual.json").write_text("{}")
        (out / "results" / "compartments.png").write_bytes(b"png" + bytes([k]))
        (out / "results" / "compartments.pdf").write_bytes(b"%PDF")
        (out / "results" / "mesh_compart" / "mesh_compart.vti").write_bytes(b"vti")
        (out / f"flow_matrices_{Path(case).name}.json").write_text("{}")
        (out / "logs").mkdir()
        (out / "logs" / "optimization.log").write_text("log")
    url = f"/api/projects/{p['id']}/pimc/zip"
    r = client.get(url, params={"run": [x.name for x in runs]})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip" and "content-encoding" not in r.headers
    assert f'filename="{p["id"]}_PIMC.zip"' in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.testzip() is None
    root = f"{p['id']}_PIMC"
    # two cases are called caseA: their folders carry the whole id; no table, log, .vti, job.json or progress.json
    assert z.namelist() == [f"{root}/{c}/{f}" for c, tail in (("R1_caseA", "caseA"), ("caseB", "caseB"), ("R2_caseA", "caseA"))
                            for f in (f"flow_matrices_{tail}.json", "results/best_individual.json",
                                      "results/compartments.png", "results/flow_matrices.json")]
    assert json.loads(z.read(f"{root}/caseB/results/flow_matrices.json")) == {"volumes": [1]}
    assert z.getinfo(f"{root}/caseB/results/compartments.png").compress_type == zipfile.ZIP_STORED
    # the PDF figures on request; one run = one case folder, named in the file
    one = client.get(url, params={"run": runs[1].name, "pdf": True})
    assert f'filename="{p["id"]}_PIMC_caseB.zip"' in one.headers["content-disposition"]
    assert f"{root}/caseB/results/compartments.pdf" in zipfile.ZipFile(io.BytesIO(one.content)).namelist()
    # a case made again: the run named first is the one exported
    again = client.post(f"/api/projects/{p['id']}/run", json={"task": "pimc", "cases": ["R1/caseB"], "params": {"cleanup": "none"}}).json()
    newer = Path(wait(client, again["id"])["run_dir"])
    (newer / "R1" / "caseB" / "args.json").unlink()
    (newer / "R1" / "caseB" / "results").mkdir()
    (newer / "R1" / "caseB" / "results" / "flow_matrices.json").write_text(json.dumps({"volumes": [9]}))
    both = zipfile.ZipFile(io.BytesIO(client.get(url, params={"run": [newer.name, runs[1].name]}).content))
    assert both.namelist() == [f"{root}/caseB/results/flow_matrices.json"]
    assert json.loads(both.read(f"{root}/caseB/results/flow_matrices.json")) == {"volumes": [9]}
    # only PIMC runs of this project; a run without results yet
    other = client.post(f"/api/projects/{p['id']}/run", json={"task": "stats_summary", "params": {"time": 1.5}}).json()
    stats = Path(wait(client, other["id"])["run_dir"])
    assert client.get(url, params={"run": stats.name}).status_code == 422
    assert client.get(url, params={"run": "nope"}).status_code == 404
    assert client.get(url, params={"run": "../project.json"}).status_code in (403, 404)
    assert client.get(url).status_code == 422
    empty = client.post(f"/api/projects/{p['id']}/run", json={"task": "pimc", "cases": ["R2/caseA"], "params": {"cleanup": "none"}}).json()
    bare = Path(wait(client, empty["id"])["run_dir"])
    (bare / "R2" / "caseA" / "args.json").unlink()
    assert client.get(url, params={"run": bare.name}).status_code == 404
