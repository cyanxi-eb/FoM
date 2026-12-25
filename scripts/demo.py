"""Offline acceptance demonstration using only a new disposable project."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile


def demo():
    root = Path(tempfile.mkdtemp(prefix="FoM 离线演示 "))
    cli = Path(__file__).resolve().parent.parent / "fom_cli.py"

    def call(*args, code=0):
        p = subprocess.run([sys.executable, str(cli), "--root", str(root), *args], capture_output=True)
        if p.returncode != code:
            raise RuntimeError((p.stderr + p.stdout).decode("utf8", errors="replace")[:500])
        return json.loads(p.stdout)

    def require(condition, label):
        if not condition:
            raise RuntimeError(label)
        print("  PASS  " + label, flush=True)

    print("FoM v0.3  |  离线验收\n" + str(root), flush=True)
    call("init")
    call("batch", "generate")
    require(
        call("batch", "process", "--interrupt-after", "1")["interrupted"], "在输出落盘、提交状态前中断"
    )
    call("batch", "process")
    verified = call("batch", "verify")
    require(verified["ok"], f"跨进程恢复并核对 {verified['checked']} 批、{verified['rows']} 行")
    call("batch", "mutate")
    changed = call("batch", "process")
    require(
        len(changed["processed"]) == 1 and call("batch", "verify")["ok"], "输入变化，仅重算一个批次"
    )
    call("batch", "mutate", "--kind", "output")
    require(not call("batch", "verify", code=1)["ok"], "拒收被改动的输出，并返回失败退出码")
    call("batch", "process", "--repair")
    require(call("batch", "verify")["ok"], "显式修复后再次核验")
    tool = "everything"
    probe = "fomsyntheticalias"
    item = call(
        "lab",
        "propose",
        "--kind",
        "tool_note",
        "--target",
        tool,
        "--field",
        "keywords",
        "--append",
        "--change",
        probe,
        "--origin",
        "user",
        "--evidence",
        "synthetic fixture",
    )

    def names():
        return [x["name"] for x in call("search", "tools", probe)["results"]]

    require(tool not in names(), "候选不影响当前检索")
    call("lab", "apply", item["id"])
    require(tool in names(), "采用新版本后命中 Everything")
    call("lab", "rollback", item["id"])
    require(tool not in names(), "回滚后恢复旧结果")
    print("验收通过。合成数据保留在上方临时目录。")


if __name__ == "__main__":
    demo()
