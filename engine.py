"""每个会话单独记录上次两端一致的内容。"""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

from storage import (BODY, SIDES, Busy, active_ids, check_path, fingerprint,
                     index_mode, inventory, lock, quick_index, snapshot, stamp)

EMPTY = hashlib.sha256(b"").hexdigest()


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    os.replace(temp, path)


def direction(pair, previous):
    left, right = pair
    if left == right:
        return "equal"
    if previous is None:
        if None in pair:
            return int(left is None)
    elif None in pair:
        return "deleted"
    elif previous in pair:
        return int(left == previous)
    return "conflict"


class Engine:
    def __init__(self, root, dry=False, settle=10):
        self.sides = [root / name for name in SIDES]
        self.state = root / "agy-sync"
        self.dry = dry
        self.settle = settle
        self.cache = {}
        self.bodies = {}
        self.mode = "等待索引"

    def detect_mode(self):
        modes = {index_mode(base) for base in self.sides}
        if "shared" in modes:
            return "原生跨端索引"
        if modes == {"legacy"}:
            return "独立索引同步"
        return "等待索引"

    def scan(self):
        for folder in [*self.sides, self.state]:
            check_path(folder)
        self.bodies = {base.name: quick_index(base) for base in self.sides}
        ids = set.union(*self.bodies.values())
        self.cache.clear()
        self.mode = self.detect_mode()
        if self.mode != "独立索引同步":
            results = {}
            for cid in sorted(ids):
                owners = [name for name, index in self.bodies.items() if cid in index]
                if len(owners) > 1:
                    results[cid] = {"冲突": "两端存在同 ID 正文，已保留两端"}
                elif self.mode == "等待索引":
                    results[cid] = {"等待": "尚未确认索引类型，暂停写入"}
                else:
                    results[cid] = {"原始目录": owners[0]}
            return results
        active = set().union(*(active_ids(d) for d in self.sides))
        results = {}
        for cid in sorted(ids):
            try:
                if cid in active:
                    raise Busy("会话仍在运行")
                results[cid] = self.sync(cid)
            except Busy as exc:
                results[cid] = {"等待": str(exc)}
            except (OSError, sqlite3.Error, ValueError) as exc:
                results[cid] = {"异常": str(exc)}
        return results

    def inspect(self, cid):
        files = [inventory(base, cid) for base in self.sides]
        stats = {path: stamp(path) for side in files for path in side.values()}
        return files, stats

    def sync(self, cid):
        record = self.state / "history" / (cid + ".json")
        old = json.loads(record.read_text("utf8")) if record.exists() else {}
        files, stats = self.inspect(cid)
        if not any(BODY in side for side in files):
            raise Busy("正文已移动")
        if not stats or any(time.time_ns() - s[0] < self.settle * 10**9
                            for group in stats.values() for s in group):
            raise Busy("等待文件稳定")
        if BODY in old and any(BODY not in side for side in files):
            return {"保留删除": "正文"}
        if len({side[BODY].suffix for side in files if BODY in side}) > 1:
            return {"冲突": "正文格式不同"}

        def value(path, key):
            if path is None:
                return None
            if self.cache.get(path, (None,))[0] != stats[path]:
                self.cache[path] = (stats[path], fingerprint(path, key))
            return self.cache[path][1]

        plan, common, report = [], dict(old), {}
        for key in sorted(files[0].keys() | files[1].keys(), key=lambda k: (k != BODY, k)):
            pair = [value(side.get(key), key) for side in files]
            if key == "annotations":
                pair = [item if item != EMPTY else None for item in pair]
            action = direction(pair, old.get(key))
            if action == "equal":
                if pair[0] is not None:
                    common[key] = pair[0]
                continue
            if action == "deleted":
                report["保留删除"] = report.get("保留删除", 0) + 1
                continue
            if action == "conflict":
                if key == BODY:
                    return {"冲突": "两端正文均有变化，保留两端"}
                report["冲突"] = report.get("冲突", 0) + 1
                continue
            src = files[action][key]
            relative = src.relative_to(self.sides[action])
            dst = self.sides[1-action] / relative
            label = "App → CLI" if action == 0 else "CLI → App"
            report[label] = report.get(label, 0) + 1
            plan.append((key, src, dst, relative, pair[action]))
            common[key] = pair[action]

        if not self.dry:
            if plan:
                self.transfer(cid, plan, stats)
            if common != old:
                save(record, common)
        return report

    def transfer(self, cid, plan, stats):
        # 缓存目录和两端都位于同一文件系统，最终使用原子重命名。
        with ExitStack() as stack:
            if self.detect_mode() != "独立索引同步":
                raise Busy("索引类型发生变化，暂停写入")
            for base in self.sides:
                path = base / "presence" / (cid + ".lock")
                check_path(path)
                stack.enter_context(lock(path, create=False))
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.state)))
            prepared = []
            for key, src, dst, relative, sha in plan:
                if key == BODY:
                    check_destination(dst)
                staged = temp / "new" / relative
                snapshot(src, staged, sha, key, dst)
                if dst in stats:
                    before = temp / "old" / relative
                    snapshot(dst, before, self.cache[dst][1], key)
                    backup = self.state / "backups" / dst.relative_to(self.state.parent)
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(before, backup)
                prepared.append((key, staged, dst))
            if stats != self.inspect(cid)[1]:
                raise Busy("同步期间有文件变化")
            if any(cid in active_ids(base) for base in self.sides):
                raise Busy("同步期间会话已启动")
            if self.detect_mode() != "独立索引同步":
                raise Busy("索引类型发生变化，暂停写入")
            # 最后发布正文，避免新会话在产物准备好之前被发现。
            for key, staged, dst in sorted(prepared, key=lambda x: x[0] == BODY):
                if key == BODY:
                    check_destination(dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst in stats:
                    if stamp(dst) != stats[dst]:
                        raise Busy("目标文件已变化")
                    os.replace(staged, dst)
                elif os.name == "nt":
                    os.rename(staged, dst)
                else:
                    os.link(staged, dst)
                self.cache.pop(dst, None)


def check_destination(dst):
    for ext in (".db-wal", ".db-shm", ".db-journal"):
        if dst.with_suffix(ext).exists():
            raise Busy("目标数据库仍有 SQLite 伴随文件")
