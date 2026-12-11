# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Command line entry points.

  python -m bidplatform.cli init-db
  python -m bidplatform.cli backup
  python -m bidplatform.cli import-snapshot data/raw_invites.psv --skip "Project name"
  python -m bidplatform.cli sync [--download A,B]       # BuildingConnected API (schedule this)
  python -m bidplatform.cli serve [--port 8000]
  python -m bidplatform.cli create-user          # add a user or recover admin access, on this PC
"""
import argparse

from sqlalchemy import select

from .db import init_db, session_scope
from .models import Project


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bidplatform")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    imp = sub.add_parser("import-snapshot")
    imp.add_argument("path")
    imp.add_argument("--skip", action="append", default=[], help="project name to mark No bid")
    sy = sub.add_parser("sync")
    sy.add_argument("--download", default="", help="store files for these tiers, e.g. A,B")
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8000)
    sub.add_parser("create-user", help="add a user (or a new owner if you are locked out)")
    lan = sub.add_parser("lan-check", help="refuse network mode until an admin exists; print the address")
    lan.add_argument("--port", type=int, default=8000)
    sub.add_parser("backup", help="back up the database now (here and to the off-site folder, if set)")
    a = ap.parse_args(argv)

    if a.cmd == "lan-check":
        return lan_check(a.port)

    init_db()
    if a.cmd == "init-db":
        print("Database ready.")
    elif a.cmd == "import-snapshot":
        from .ingest import run_sync
        from .sources.snapshot import SnapshotSource
        run = run_sync(SnapshotSource(a.path))
        with session_scope() as db:
            for name in a.skip:
                p = db.scalar(select(Project).where(Project.name == name))
                if p:
                    p.decision = "no_bid"
            n = len(db.scalars(select(Project)).all())
        print(f"Imported: {run.invites_new} new, {run.invites_updated} updated invites; {n} projects.")
    elif a.cmd == "sync":
        from .ingest import run_sync
        from .sources.buildingconnected import BuildingConnectedSource
        tiers = tuple(t.strip().upper() for t in a.download.split(",") if t.strip())
        run = run_sync(BuildingConnectedSource(), download_for_tiers=tiers)
        print(f"Sync done: {run.invites_new} new invites, {run.files_new} new files, "
              f"{run.files_stored} stored.")
    elif a.cmd == "create-user":
        return create_user()
    elif a.cmd == "backup":
        from . import backup
        r = backup.backup_now()
        if not r["ok"]:
            print(r["error"])
            return 1
        print(f"Backed up to {r['file']}" + (f" and {r['offsite']}" if r["offsite"] and not r["offsite_error"] else ""))
        if r["offsite_error"]:
            print(f"Off-site copy failed: {r['offsite_error']}")
    elif a.cmd == "serve":
        import uvicorn
        uvicorn.run("bidplatform.web.app:app", host=a.host, port=a.port)


def lan_address() -> str:
    """This computer's address on the local network (no traffic is sent)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


def lan_check(port: int) -> int:
    from sqlalchemy import func
    from .models import User
    init_db()
    with session_scope() as db:
        admins = db.scalar(select(func.count()).select_from(User).where(User.role.in_(("owner", "admin")),
                                                                       User.active.is_(True)))
    if not admins:
        print("Create your admin account before opening the board to other devices:\n"
              "  run start.bat, then on this PC open  http://localhost:8000/setup\n"
              "Then close it and run start-network.bat again.")
        return 1
    import ipaddress
    import socket
    host = socket.gethostname()
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(host, None, socket.AF_INET)}
    except OSError:
        addrs = set()
    tailnet = ipaddress.ip_network("100.64.0.0/10")   # the range Tailscale assigns
    ts = sorted(a for a in addrs if ipaddress.ip_address(a) in tailnet)
    print("\n  Bid board on your network (same Wi-Fi):")
    print(f"    http://{lan_address()}:{port}")
    if ts:
        print("  From anywhere, on devices signed in to your Tailscale:")
        print(f"    http://{host.lower()}:{port}   or   http://{ts[0]}:{port}")
    print("  Everyone signs in with their own account (admins add people on the Team page).\n"
          "  Keep this window open.\n")
    return 0


def create_user() -> int:
    import getpass
    from . import auth
    from .models import User
    init_db()
    name = input("Name: ").strip()
    username = auth.normalize_username(input("Username: "))
    from .models import ROLES
    print("Roles: " + ", ".join(f"{k} ({v})" for k, v in ROLES))
    role = input("Role [owner]: ").strip().lower() or "owner"
    if role not in dict(ROLES):
        print("Unknown role.")
        return 1
    pw = getpass.getpass("Password (at least 10 characters, not shown): ")
    err = (None if name and username else "Name and username are required.") or auth.password_problem(pw, username) \
        or (None if pw == getpass.getpass("Repeat password: ") else "The passwords don't match.")
    if err:
        print(err)
        return 1
    with session_scope() as db:
        u = db.scalar(select(User).where(User.username == username))
        if u:
            u.name, u.role, u.active, u.password_hash = name, role, True, auth.hash_password(pw)
            print(f"Updated {username} ({role}).")
        else:
            db.add(User(username=username, name=name, role=role, password_hash=auth.hash_password(pw)))
            print(f"Added {username} ({role}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
