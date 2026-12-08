"""Back up the project database with pg_dump, or restore a backup into a new database.

    python scripts/backup_db.py                         # writes backups/ai_investment_<time>.dump
    python scripts/backup_db.py --restore FILE --into ai_restore_test

The connection comes from DATABASE_URL in .env. The password is passed to pg_dump through
the environment, never on the command line or in the output. Backups use pg_dump's custom
format (compressed; restore with pg_restore). The backups/ folder is ignored by git.
"""

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from psycopg.conninfo import conninfo_to_dict  # noqa: E402

from agentic_ai.database.connection import database_url  # noqa: E402
from agentic_ai.fileio import replace_file  # noqa: E402

PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")


def _tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    exe = PG_BIN / f"{name}.exe"
    if exe.exists():
        return str(exe)
    raise SystemExit(f"{name} wasn't found on PATH or in {PG_BIN}")


def _conn() -> tuple[dict, dict]:
    info = conninfo_to_dict(database_url())
    env = {**os.environ, "PGPASSWORD": info.get("password") or ""}
    args = {"host": info.get("host", "localhost"), "port": str(info.get("port", 5432)),
            "user": info.get("user", "postgres"), "dbname": info["dbname"]}
    return args, env


def backup(out_dir: Path) -> Path:
    args, env = _conn()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{args['dbname']}_{datetime.now():%Y-%m-%d_%H%M}.dump"
    # Dump to a temporary name and rename when pg_dump succeeds, so an interrupted backup
    # never leaves a file that looks complete.
    partial = path.with_name(path.name + ".partial")
    try:
        subprocess.run([_tool("pg_dump"), "-h", args["host"], "-p", args["port"], "-U", args["user"],
                        "-Fc", "-f", str(partial), args["dbname"]], env=env, check=True)
        replace_file(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    return path


def restore(path: Path, into: str) -> None:
    args, env = _conn()
    common = ["-h", args["host"], "-p", args["port"], "-U", args["user"]]
    subprocess.run([_tool("createdb"), *common, into], env=env, check=True)
    subprocess.run([_tool("pg_restore"), *common, "-d", into, "--no-owner", "-j", "4", str(path)],
                   env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", default=str(ROOT / "backups"))
    parser.add_argument("--restore", help="A .dump file to restore")
    parser.add_argument("--into", help="The new database to restore into (must not exist)")
    a = parser.parse_args()
    if a.restore:
        if not a.into:
            raise SystemExit("--restore needs --into <new database name>")
        restore(Path(a.restore), a.into)
        print(f"Restored {a.restore} into {a.into}")
    else:
        path = backup(Path(a.out))
        print(f"Backup written: {path} ({path.stat().st_size / 1e6:,.0f} MB)")


if __name__ == "__main__":
    main()
