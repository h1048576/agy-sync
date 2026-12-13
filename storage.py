"""只读检查原始数据，用 SQLite 快照传输会话。"""

import hashlib
import os
import re
import shutil
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
BODY = "conversations"
APP = "antigravity"
CLI = "antigravity-cli"
SIDES = (APP, CLI)


class Busy(Exception):
    """本轮不具备安全写入条件。"""


def check_path(path, *, entry=None):
    try:
        info = entry.stat(follow_symlinks=False) if entry is not None else path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise Busy(f"跳过链接或重解析点 {path.name}")
    return info


@contextmanager
def lock(path, create=True):
    """进程退出时由系统释放，在 Windows 上兼容 presence 文件的字节锁。"""
    if not create and not path.exists():
        yield
        return
    with path.open("a+b" if create else "r+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Busy("文件已锁定") from exc
        yield


def readonly(path):
    # 无 WAL 时避免 SQLite 在原目录额外创建 shm 和 wal。
    mode = "mode=ro" if Path(str(path) + "-wal").exists() else "mode=ro&immutable=1"
    return sqlite3.connect(path.as_uri() + "?" + mode, uri=True, timeout=0.3)


def index_mode(base):
    """以索引结构判断，空表和首次启动时也不能依赖已有的跨端记录。"""
    path = base / "conversation_summaries.db"
    if check_path(path) is None:
        return "pending"
    with closing(readonly(path)) as db:
        return schema_mode(db)


def schema_mode(db, *, require_parent=False):
    columns = {row[1]: row[5] for row in db.execute(
        "PRAGMA table_info(conversation_summaries)")}
    if not columns.get("conversation_id") or (require_parent and "parent_conversation_id" not in columns):
        return "pending"
    if "app_data_dir" not in columns:
        return "legacy"
    # 同一个 ID 只能占一行，重复放置正文会导致一端的来源被另一端覆盖。
    return "shared" if not columns["app_data_dir"] else "pending"


def active_ids(base):
    path = base / "conversation_summaries.db"
    if check_path(path) is None:
        return set()
    with closing(readonly(path)) as db:
        return {row[0] for row in db.execute(
            "SELECT conversation_id FROM conversation_summaries WHERE "
            "not_fully_idle OR status NOT IN ('', 'CASCADE_RUN_STATUS_IDLE')")}


def quick_index(base):
    """手动扫描每个有正文的会话，附属文件由 inventory 枚举。"""
    folder = base / BODY
    result = set()
    if check_path(folder) is not None:
        with os.scandir(folder) as entries:
            for entry in entries:
                cid, ext = os.path.splitext(entry.name)
                if ID.fullmatch(cid) and ext in (".db", ".pb"):
                    result.add(cid)
    return result


def native_index(base):
    """仅查询来源和父子关系，不读取或写回会话内容。"""
    path = base / "conversation_summaries.db"
    if check_path(path) is None:
        return None
    with closing(readonly(path)) as db:
        if schema_mode(db, require_parent=True) != "shared":
            return None
        return {cid: (owner, parent) for cid, owner, parent in db.execute(
            "SELECT conversation_id, app_data_dir, parent_conversation_id "
            "FROM conversation_summaries")}


def inventory(base, cid):
    files = {}
    for folder in (BODY, "annotations", "brain", "presence"):
        check_path(base / folder)
    for ext in (".db", ".pb"):
        path = base / BODY / (cid + ext)
        if check_path(path) is not None:
            if BODY in files:
                raise Busy("同一端有两种正文格式")
            files[BODY] = path
    ann = base / "annotations" / (cid + ".pbtxt")
    if check_path(ann) is not None:
        files["annotations"] = ann
    brain = base / "brain" / cid
    if check_path(brain) is not None:
        def fail(error):
            raise error
        for folder, dirs, names in os.walk(brain, onerror=fail):
            for name in dirs:
                check_path(Path(folder) / name)
            for name in names:
                file = Path(folder) / name
                check_path(file)
                files[file.relative_to(base).as_posix()] = file
    return files


def stamp(path):
    def info(file):
        st = check_path(file)
        if st is None:
            raise Busy("文件已移动")
        return st.st_mtime_ns, st.st_size, st.st_ino

    result = [info(path)]
    if path.suffix == ".db" and path.parent.name == BODY:
        if Path(str(path) + "-journal").exists():
            raise Busy("存在回滚日志")
        wal = Path(str(path) + "-wal")
        if wal.exists() and wal.stat().st_size:
            result.append(info(wal))
    return tuple(result)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def db_digest(db, cid):
    # 对逻辑行做哈希。backup 与 WAL 检查点可能改变文件头和页布局。
    db.execute("BEGIN")
    try:
        if db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() != [(cid,)]:
            raise Busy("会话 ID 与文件名不符")
        if not db.execute("SELECT 1 FROM steps LIMIT 1").fetchone():
            raise Busy("正文没有步骤")
        h = hashlib.sha256()
        for name, sql in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ):
            if not re.fullmatch(r"[a-z_]+", name):
                raise Busy("未知的 SQLite 表")
            h.update(sql.encode())
            for row in db.execute(f'SELECT * FROM "{name}" ORDER BY 1'):
                for value in row:
                    data = value if isinstance(value, bytes) else repr(value).encode()
                    h.update(b"B" if isinstance(value, bytes) else b"V")
                    h.update(len(data).to_bytes(8, "little"))
                    h.update(data)
        return h.hexdigest()
    finally:
        db.rollback()


VIEW = re.compile(rb'"(?:[^"\\]|\\.)*"|\blast_user_view_time\s*:\s*\{[^{}]*\}')


def annotation(path):
    data = path.read_bytes() if path.exists() else b""
    # 阅读时间留在本端，避免打开会话时覆盖另一端的标题和归档状态。
    remote, local, start = [], [], 0
    for m in VIEW.finditer(data):
        if not m.group().startswith(b'"'):
            remote.append(data[start:m.start()].strip())
            local.append(m.group())
            start = m.end()
    remote.append(data[start:].strip())
    return b" ".join(filter(None, remote)), b" ".join(local)


def fingerprint(path, key):
    if key == "annotations":
        return hashlib.sha256(annotation(path)[0]).hexdigest()
    if key == BODY and path.suffix == ".db":
        with closing(readonly(path)) as db:
            return db_digest(db, path.stem)
    return digest(path)


def snapshot(src, dst, expected, key, target=None):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if key == BODY and src.suffix == ".db":
        with closing(readonly(src)) as source, closing(sqlite3.connect(dst)) as out:
            source.backup(out)
            if out.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise Busy("快照完整性检查失败")
            actual = db_digest(out, src.stem)
    elif key == "annotations" and target is not None:
        data = annotation(src)[0]
        view = annotation(target)[1]
        dst.write_bytes(b" ".join(filter(None, (data, view))))
        actual = hashlib.sha256(data).hexdigest()
    else:
        shutil.copyfile(src, dst)
        actual = fingerprint(dst, key)
    if actual != expected:
        raise Busy("制作快照期间源文件变化")
    times = src.stat()
    os.utime(dst, ns=(times.st_atime_ns, times.st_mtime_ns))
