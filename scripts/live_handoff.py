"""Two live, fresh DeepSeek sessions. Only synthetic data in a new temporary project."""

import argparse
import json
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "fom_cli.py"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--approve",
        action="store_true",
        required=True,
        help="Allow two Freehand/DeepSeek runs with local shell access",
    )
    parser.add_argument("--reader", default="gs-ds/deepseek-v4-pro")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="FoM 交接 "))
    print(root, file=sys.stderr, flush=True)

    def call(*argv):
        p = subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), "--root", str(root), *argv],
            capture_output=True,
            text=True,
            encoding="utf8",
        )
        if p.returncode:
            raise RuntimeError((p.stderr + " " + p.stdout)[-1600:])
        return json.loads(p.stdout)

    call("init")
    key = secrets.token_hex(8)
    task = call(
        "task",
        "new",
        "Synthetic test. Execute exactly the following workspace command and report completion only. Do not create files manually.",
        "--description",
        f'''python "{CLI}" db sql "CREATE TABLE demo(value TEXT); INSERT INTO demo VALUES ('{key}')"''',
    )
    first = call("work", task["id"], "--approve", "--magpie")
    print("First submitted", file=sys.stderr, flush=True)
    check = call("db", "sql", "SELECT value FROM demo")
    if key not in json.dumps(check):
        raise RuntimeError("No database evidence")
    second = call(
        "run",
        "--approve",
        "--magpie",
        "--model",
        args.reader,
        f'Use only this command: python "{CLI}" db sql "SELECT value FROM demo". Return only the retrieved value.',
    )
    if key not in second["text"]:
        raise RuntimeError("Readback mismatch")
    verified = call(
        "task",
        "verify",
        task["id"],
        "--evidence",
        "Independent exact SQL readback and second model matched random fixture",
    )
    print(
        json.dumps(
            {
                "passed": verified["status"] == "verified",
                "root": str(root),
                "task": task["id"],
                "writer_run": first["submitted"][0]["run"],
                "reader_run": second["run_id"],
                "reader_model": args.reader,
                "status": verified["status"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
