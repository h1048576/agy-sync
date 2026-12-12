"""手动同步 App 与 CLI 会话，侧边栏和命令行共用同一把锁。"""

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

from engine import Engine, save
from storage import APP, CLI, Busy, SIDES, check_path, lock, native_index, quick_index


def summary(results):
    counts = Counter()
    for result in results.values():
        if "原始目录" in result:
            counts[result["原始目录"]] += 1
        else:
            counts.update(result.keys() or ["一致"])
    return {"会话总数": len(results), **counts}


def coverage(engine, details):
    indexes = {base.name: native_index(base) for base in engine.sides}
    counts = {}
    for src, dst, label in [(CLI, APP, "CLI → App"), (APP, CLI, "App → CLI")]:
        source, target = indexes[src], indexes[dst]
        if source is None or target is None:
            continue
        # 子会话可能只在创建端建立索引，不视为漏同步。
        ids = engine.bodies[src] - engine.bodies[dst]
        main = {cid for cid in ids if cid in source and not source[cid][1]}
        missing = {cid for cid in main if cid not in target or target[cid][0] != src}
        counts[label] = {"主会话": len(main), "已收录": len(main - missing)}
        for cid in sorted(missing):
            details[cid] = {"待收录": label}
        for cid in sorted(ids - source.keys()):
            details[cid] = {"待收录": f"{src} 本端索引缺失"}
    return counts


def once(engine):
    results = engine.scan()
    details = {cid: info for cid, info in results.items() if info and "原始目录" not in info}
    stats = summary(results)
    report = {"时间": time.strftime("%Y-%m-%d %H:%M:%S"), "模式": engine.mode,
              "统计": stats, "明细": details}
    if engine.mode == "原生跨端索引":
        report["索引"] = coverage(engine, details)
        stats["待收录"] = sum("待收录" in item for item in details.values())
    elif engine.mode == "独立索引同步" and not engine.dry:
        engine.bodies = {base.name: quick_index(base) for base in engine.sides}
    report["正文数"] = {name: len(ids) for name, ids in engine.bodies.items()}
    if not engine.dry:
        status = engine.state / "status.json"
        records = []
        if status.exists():
            try:
                records = json.loads(status.read_text("utf8")).get("记录", [])
            except (ValueError, AttributeError):
                pass
        entry = {key: report[key] for key in ("时间", "模式", "统计")}
        report["记录"] = [entry, *records[:19]] if isinstance(records, list) else [entry]
        save(status, report)
    return report


def stop_old_worker(state):
    """升级时通知 0.1 版退出，不终止正在执行的手动同步。"""
    daemon = state / "daemon.lock"
    if not daemon.exists():
        return
    stop = state / "stop"
    stop.touch()
    for _ in range(150):
        try:
            with lock(daemon, create=False):
                stop.unlink(missing_ok=True)
                return
        except Busy:
            time.sleep(0.2)
    raise RuntimeError("仍在同步，请稍后再试")


def main():
    parser = argparse.ArgumentParser(description="手动同步 Antigravity App 和 agy CLI 会话")
    parser.add_argument("action", choices=["preview", "once", "status", "stop"],
                        help="preview 只读预览，once 同步一次，status 查看上次结果，stop 停止旧版后台进程")
    parser.add_argument("--root", type=Path, default=Path.home() / ".gemini")
    args = parser.parse_args()
    root = args.root.resolve()
    engine = Engine(root, dry=args.action == "preview")
    state = engine.state
    check_path(state)
    if args.action == "status":
        status = state / "status.json"
        print(status.read_text("utf8") if status.exists() else "{}")
        return
    if args.action == "stop":
        stop_old_worker(state)
        return
    if not all((root / side).is_dir() for side in SIDES):
        raise RuntimeError("请先分别启动一次 App 和 CLI，或用 --root 指定数据目录")
    if engine.dry:
        print(json.dumps(once(engine), ensure_ascii=False, indent=2))
        return
    state.mkdir(exist_ok=True)
    try:
        with lock(state / "daemon.lock"):
            report = once(engine)
    except Busy as exc:
        if str(exc) == "文件已锁定":
            raise RuntimeError("已有同步正在执行") from None
        raise
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int("异常" in report["统计"] or "冲突" in report["统计"])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, Busy, sqlite3.Error) as error:
        sys.exit(str(error))
