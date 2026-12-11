import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "run.sh"


def launcher(tmp_path):
    root = tmp_path / "app"
    (root / "backend" / "uvicorn").mkdir(parents=True)
    (root / "frontend" / "dist").mkdir(parents=True)
    (root / "frontend" / "dist" / "index.html").touch()
    shutil.copy(SCRIPT, root / "run.sh")
    (root / "backend" / "uvicorn" / "__init__.py").touch()
    (root / "backend" / "uvicorn" / "__main__.py").write_text(
        "import os, socket, sys, time\n"
        "ports = [int(a.split('=', 1)[1]) if a.startswith('--port=') else int(sys.argv[i + 1])\n"
        "         for i, a in enumerate(sys.argv) if a == '--port' or a.startswith('--port=')]\n"
        "port = ports[-1]\n"
        "s = socket.socket(); s.bind(('127.0.0.1', port)); s.listen()\n"
        "open(os.path.join(os.environ['READY_DIR'], str(os.getpid())), 'w').close()\n"
        "while True: time.sleep(1)\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text('#!/bin/sh\n'
                         'if [ "$1" = restart ]; then printf "%s\\n" "$*" >> "$CALLS"; exit "${RESTART_STATUS:-0}"; fi\n'
                         '[ "$SERVICE_ACTIVE" = yes ]\n')
    systemctl.chmod(0o755)
    sudo = bin_dir / "sudo"
    sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
    sudo.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("MSTAR_POST_") and k not in ("HOST", "PORT", "PYTHON", "SYSTEMD_EXEC_PID", "SUDO_ASKPASS")}
    env.update(PATH=f"{bin_dir}:{env['PATH']}", SERVICE_ACTIVE="no", PYTHON=sys.executable,
               READY_DIR=str(tmp_path), CALLS=str(tmp_path / "calls"))
    return root / "run.sh", env


def test_hosted_service_restart_and_systemd_entry(tmp_path):
    script, env = launcher(tmp_path)
    env["SERVICE_ACTIVE"] = "yes"
    del env["PYTHON"]
    result = subprocess.run([script], env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text().strip() == "restart mstar-post.service"
    result = subprocess.run([script], env={**env, "SUDO_ASKPASS": "/test/askpass"}, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text().splitlines()[-1] == "-A systemctl restart mstar-post.service"
    result = subprocess.run([script], env={**env, "RESTART_STATUS": "1"}, capture_output=True, text=True, timeout=5)
    assert result.returncode != 0 and "Service restart failed" in result.stderr
    result = subprocess.run([script], env={**env, "PORT": "5046"}, capture_output=True, text=True, timeout=5)
    assert result.returncode != 0 and "overrides" in result.stderr
    result = subprocess.run([script], env={**env, "MSTAR_POST_ADMINS": "test"}, capture_output=True, text=True, timeout=5)
    assert result.returncode != 0 and "overrides" in result.stderr
    assert len((tmp_path / "calls").read_text().splitlines()) == 3

    result = subprocess.run(["bash", "-c", 'export SYSTEMD_EXEC_PID=$$; exec "$1"', "test", str(script)],
                            env={**env, "PYTHON": "/bin/true"}, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert len((tmp_path / "calls").read_text().splitlines()) == 3


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_personal_restart_only_replaces_matching_port(tmp_path):
    script, env = launcher(tmp_path)
    port, other_port = free_port(), free_port()
    while other_port == port:
        other_port = free_port()
    processes = []

    def start(p, *args):
        proc = subprocess.Popen([script, *args], env={**env, "PORT": str(p)},
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        processes.append(proc)
        return proc

    def ready(proc):
        for _ in range(100):
            if (tmp_path / str(proc.pid)).exists():
                return
            assert proc.poll() is None, proc.stderr.read()
            time.sleep(0.05)
        raise AssertionError("server did not start")

    try:
        old = start(other_port, f"--port={port}")
        ready(old)
        other = start(other_port)
        ready(other)
        new = start(other_port, "--port", str(port))
        for _ in range(100):
            if old.poll() is not None:
                break
            time.sleep(0.05)
        assert old.poll() is not None
        ready(new)
        assert other.poll() is None
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
