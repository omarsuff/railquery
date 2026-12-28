"""Manage an isolated, project-local PostgreSQL cluster (no Docker needed).

Uses the PostgreSQL binaries already installed on this machine, but creates a
separate cluster (own data dir, own port 5433, own admin user) so the system's
existing Postgres server is never touched.

    python scripts/devdb.py init     # create cluster + write .env with random passwords
    python scripts/devdb.py start
    python scripts/devdb.py stop
    python scripts/devdb.py status
    python scripts/devdb.py autostart on|off|status   # start automatically at Windows sign-in
"""
from __future__ import annotations

import glob
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORT = int(os.environ.get("RAILQUERY_PG_PORT", "5433"))
# Keep the data dir OUT of OneDrive/synced folders: sync clients lock PG files.
DATA_DIR = Path(os.environ.get("RAILQUERY_PGDATA",
                               Path(os.environ.get("LOCALAPPDATA", Path.home())) / "railquery" / "pgdata"))
LOG_FILE = DATA_DIR.parent / "postgres.log"
AUTOSTART_LOG = DATA_DIR.parent / "autostart.log"
ADMIN_USER = "railadmin"
# No console window flashes when launched silently (pythonw at sign-in).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SHORTCUT_NAME = "RailQuery Postgres.lnk"


def pg_bin(tool: str) -> str:
    env_bin = os.environ.get("PG_BIN")
    candidates = [env_bin] if env_bin else []
    candidates += sorted(glob.glob(r"C:\Program Files\PostgreSQL\*\bin"), reverse=True)
    candidates += ["/usr/lib/postgresql/16/bin", "/usr/local/bin", "/opt/homebrew/bin"]
    for c in candidates:
        if not c:
            continue
        for name in (tool + ".exe", tool):
            p = Path(c) / name
            if p.exists():
                return str(p)
    sys.exit(f"Could not find {tool}. Set PG_BIN to your PostgreSQL bin directory.")


def run(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=check, capture_output=True, text=True, creationflags=NO_WINDOW)


def init() -> None:
    if (DATA_DIR / "PG_VERSION").exists():
        print(f"Cluster already exists at {DATA_DIR}")
        return
    DATA_DIR.parent.mkdir(parents=True, exist_ok=True)
    admin_pw = secrets.token_urlsafe(18)
    reader_pw = secrets.token_urlsafe(18)
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".pw") as f:
        f.write(admin_pw)
        pwfile = f.name
    try:
        res = run([pg_bin("initdb"), "-D", str(DATA_DIR), "-U", ADMIN_USER, f"--pwfile={pwfile}",
                   "--auth=scram-sha-256", "--encoding=UTF8", "--locale=C"], check=False)
        if res.returncode != 0:
            sys.exit(res.stderr or res.stdout)
    finally:
        os.unlink(pwfile)
    # Listen on localhost only, on our own port.
    with open(DATA_DIR / "postgresql.conf", "a", encoding="utf-8") as conf:
        conf.write(f"\n# railquery\nport = {PORT}\nlisten_addresses = 'localhost'\n"
                   "log_statement = 'none'\nshared_buffers = 128MB\n")
    env_path = ROOT / ".env"
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    env = (example.replace("railadmin:CHANGE_ME@", f"railadmin:{admin_pw}@")
                  .replace("CHANGE_ME_TOO", reader_pw)
                  .replace("localhost:5433", f"localhost:{PORT}"))
    if env_path.exists():
        print(".env already exists; not overwriting. New credentials:")
        print(f"  ADMIN_DATABASE_URL=postgresql://{ADMIN_USER}:{admin_pw}@localhost:{PORT}/postgres")
        print(f"  READER_PASSWORD={reader_pw}")
    else:
        env_path.write_text(env, encoding="utf-8")
        print(f"Wrote {env_path} with generated passwords.")
    print(f"Cluster initialised at {DATA_DIR} (port {PORT}).")


def start() -> None:
    if status(quiet=True):
        print("Already running.")
        return
    # Don't capture output: the server process would inherit our pipes and
    # keep them open forever (pg_ctl writes server output to the -l log).
    res = subprocess.run([pg_bin("pg_ctl"), "-D", str(DATA_DIR), "-l", str(LOG_FILE), "-w", "start"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=NO_WINDOW)
    if res.returncode != 0 or not status(quiet=True):
        sys.exit(f"Failed to start; see {LOG_FILE}")
    print(f"Postgres running on localhost:{PORT} (log: {LOG_FILE})")


def stop() -> None:
    res = run([pg_bin("pg_ctl"), "-D", str(DATA_DIR), "-m", "fast", "-w", "stop"], check=False)
    print(res.stdout or res.stderr)


def status(quiet: bool = False) -> bool:
    res = run([pg_bin("pg_ctl"), "-D", str(DATA_DIR), "status"], check=False)
    if not quiet:
        print(res.stdout or res.stderr)
    return res.returncode == 0


def _startup_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def autostart(action: str = "status") -> None:
    """Per-user Startup-folder shortcut: starts the cluster silently at sign-in.
    (A Windows service would start before sign-in but needs admin rights:
     run `pg_ctl register -N railquery-pg -D <data dir> -S auto` from an elevated prompt.)"""
    if os.name != "nt":
        sys.exit("autostart is implemented for Windows only (use systemd/launchd elsewhere).")
    lnk = _startup_dir() / SHORTCUT_NAME
    if action == "status":
        print(f"autostart: {'ON' if lnk.exists() else 'OFF'} ({lnk})")
        return
    if action == "off":
        lnk.unlink(missing_ok=True)
        print("autostart: OFF")
        return
    if action != "on":
        sys.exit("usage: devdb.py autostart on|off|status")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        sys.exit(f"pythonw.exe not found next to {sys.executable}")
    ps = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); "
        "$s.TargetPath = $env:TARGET; $s.Arguments = $env:ARGS; $s.WorkingDirectory = $env:WD; "
        "$s.WindowStyle = 7; $s.Description = 'Start the RailQuery demo database'; $s.Save()"
    )
    env = {**os.environ, "LNK": str(lnk), "TARGET": str(pythonw),
           "ARGS": f'"{Path(__file__).resolve()}" start --silent', "WD": str(ROOT)}
    res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         env=env, capture_output=True, text=True, creationflags=NO_WINDOW)
    if res.returncode != 0 or not lnk.exists():
        sys.exit(f"could not create shortcut: {res.stderr.strip()}")
    print(f"autostart: ON. Postgres will start silently at every sign-in.\n  shortcut: {lnk}\n"
          f"  failures are logged to: {AUTOSTART_LOG}")


def _silent_start() -> None:
    """Entry point for the sign-in shortcut: no console, so log the outcome to a file."""
    import datetime
    import time
    AUTOSTART_LOG.parent.mkdir(parents=True, exist_ok=True)
    msg = "already running"
    try:
        if not status(quiet=True):
            for attempt in range(3):          # disks/AV can be slow right after sign-in
                try:
                    start()
                    msg = "started"
                    break
                except SystemExit as e:
                    msg = f"start failed (attempt {attempt + 1}): {e}"
                    time.sleep(10)
    except Exception as e:  # never crash silently without a trace
        msg = f"error: {type(e).__name__}: {e}"
    with open(AUTOSTART_LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "start" and "--silent" in sys.argv:
        _silent_start()
    elif cmd == "autostart":
        autostart(sys.argv[2] if len(sys.argv) > 2 else "status")
    else:
        {"init": init, "start": start, "stop": stop, "status": status}.get(cmd, lambda: sys.exit(__doc__))()
