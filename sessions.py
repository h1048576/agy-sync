"""侧边栏的单向、单会话导入。只在临时目录内改写副本，不写宿主的索引库。"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import uuid
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from storage import APP, BODY, CLI, ID, Busy, active_ids, check_path, inventory, lock, readonly, schema_mode, stamp


def folder(uri):
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return ""
    parsed = urlsplit(uri)
    path = unquote(parsed.path).replace("\\", "/").rstrip("/")
    if parsed.netloc:
        path = "//" + parsed.netloc + path
    if os.name == "nt":
        path = path.removeprefix("/") if len(path) > 2 and path[2] == ":" else path
        path = path.casefold()
    return path


def workspace_uri(uris):
    """返回第一个可用于创建项目的本地目录 URI。"""
    for uri in uris:
        if isinstance(uri, str) and uri.startswith("file://") and not urlsplit(uri).netloc and folder(uri):
            return uri
    return ""


def project_uri(uri):
    """生成与 App 项目文件一致的 folderUri，如 file:///i%3A/code/demo。"""
    path = unquote(urlsplit(uri).path).rstrip("/")
    drive = re.match(r"/([A-Za-z]):", path)
    if drive:
        return "file:///" + drive.group(1).lower() + "%3A" + quote(path[3:], safe="/")
    return "file://" + quote(path, safe="/")


@lru_cache(maxsize=256)
def project_data(path, version):
    return json.loads(path.read_text("utf-8-sig"))


def projects(root, *, reuse=False):
    result = {}
    directory = root / "config" / "projects"
    check_path(directory)
    for path in directory.glob("*.json"):
        try:
            info = check_path(path)
            if info is None:
                continue
            version = (info.st_ino, info.st_mtime_ns, info.st_size)
            data = project_data(path, version) if reuse else json.loads(path.read_text("utf-8-sig"))
            pid = data["id"]
            if not ID.fullmatch(pid) or pid != path.stem:
                continue
            resources = (data.get("projectResources") or {}).get("resources") or []
            paths = {folder(item.get("folderUri") or (item.get("gitFolder") or {}).get("folderUri"))
                     for item in resources} - {""}
            if paths:
                result[pid] = (data.get("name") or pid, paths)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, Busy):
            continue
    return result


def match_project(known, by_folder, pid, uris):
    matches = set()
    for uri in uris:
        matches.update(by_folder.get(folder(uri), ()))
    if pid not in matches:
        pid = next(iter(matches)) if len(matches) == 1 else "outside-of-project"
    return pid, known[pid][0] if pid in known else "项目外"


def field(data, number):
    """返回顶层 length-delimited 字段的首个值。"""
    offset = 0
    while offset < len(data):
        key, offset = read_number(data, offset)
        wire = key & 7
        if wire == 0:
            _, offset = read_number(data, offset)
        elif wire == 2:
            size, offset = read_number(data, offset)
            if key >> 3 == number:
                return data[offset:offset + size]
            offset += size
        elif wire in (1, 5):
            offset += 8 if wire == 1 else 4
        else:
            raise ValueError("无法解析会话步骤")
    return None


def last_prompt(path, limit=20):
    """取最后一条用户输入（step_type=14）的前 limit 个字，失败时返回空串。"""
    try:
        with closing(readonly(path)) as db:
            rows = db.execute("SELECT step_payload FROM steps WHERE step_type = 14 AND step_format = 0 "
                              "ORDER BY idx DESC LIMIT 5")
            for (payload,) in rows:
                text = field(field(bytes(payload or b""), 19) or b"", 2)
                text = " ".join(text.decode("utf-8", "replace").split()) if text else ""
                if text:
                    return text[:limit] + ("…" if len(text) > limit else "")
    except (sqlite3.Error, ValueError, OSError, TypeError):
        pass
    return ""


def body_entries(base):
    try:
        with os.scandir(base / BODY) as entries:
            return {entry.name.casefold(): entry for entry in entries}
    except FileNotFoundError:
        return {}


def body_info(path, entries):
    if entries is None:
        return check_path(path)
    entry = entries.get(path.name)
    return check_path(path, entry=entry) if entry else None


def prompt_info(path, active, steps, updated, cache, entries):
    info = body_info(path, entries)
    if info is None or not stat.S_ISREG(info.st_mode):
        return False, ""

    def companion(ext):
        return path.name + ext in entries if entries is not None else Path(str(path) + ext).exists()

    if cache is None or active or companion("-wal") or companion("-journal"):
        if cache is not None:
            cache.pop(path, None)
        return True, last_prompt(path)
    key = (info.st_ino, info.st_ctime_ns, info.st_size, info.st_mtime_ns, steps, updated)
    previous = cache.get(path)
    if previous and previous[0] == key:
        return True, previous[1]
    prompt = last_prompt(path)
    if prompt:
        cache[path] = key, prompt
        if len(cache) > 2048:
            cache.pop(next(iter(cache)))
    return True, prompt


@contextmanager
def shared_index(base):
    path = base / "conversation_summaries.db"
    message = "当前版本需要 App 和 CLI 的跨端会话索引，请先启动两端。"
    if check_path(path) is None:
        raise Busy(message)
    with closing(readonly(path)) as db:
        if schema_mode(db) != "shared":
            raise Busy(message)
        yield db


def indexed_ids(app, targets):
    found = set()
    with shared_index(app) as db:
        for start in range(0, len(targets), 500):
            batch = targets[start:start + 500]
            params = ",".join("?" for _ in batch)
            found.update(row[0] for row in db.execute(
                f"SELECT conversation_id FROM conversation_summaries WHERE conversation_id IN ({params})", batch))
    return found


def sessions(root, selected=None, days=3, cache=None):
    if not 1 <= days <= 9999:
        raise ValueError("请输入 1 到 9999 之间的整数天数。")
    cli, app = root / CLI, root / APP
    for base in (cli, app):
        check_path(base)
        check_path(base / BODY)
    items = []
    with shared_index(cli) as db:
        # 天数只用于筛选列表。同步、创建项目和复查索引时按 ID 读取同一条会话。
        if selected is None:
            condition, value = "julianday(last_modified_time) >= julianday('now') - ?", days
        else:
            condition, value = "conversation_id = ?", selected
        rows = db.execute(f"""
            SELECT conversation_id, title, preview, workspace_uris, project_id, step_count,
                   CAST(strftime('%s', last_modified_time) AS INTEGER) * 1000,
                   not_fully_idle OR status NOT IN ('', 'CASCADE_RUN_STATUS_IDLE')
            FROM conversation_summaries
            WHERE app_data_dir = ? AND coalesce(parent_conversation_id, '') = ''
              AND {condition}
            ORDER BY julianday(last_modified_time) DESC, conversation_id
        """, (CLI, value)).fetchall()
    # 关闭索引的读事务后再逐个打开正文，避免拖长索引写入的等待时间。
    if rows:
        known = projects(root, reuse=cache is not None and selected is None)
        by_folder = {}
        for project, (_, paths) in known.items():
            for path in paths:
                by_folder.setdefault(path, set()).add(project)
        # 只读列表批量排除不存在的文件，避免每条会话探测多个伴随文件。
        # 发布和创建项目始终直接检查路径。
        listing = os.name == "nt" and cache is not None and selected is None and len(rows) >= 32
        sources = body_entries(cli) if listing else None
        copies = body_entries(app) if listing else None
        for cid, title, preview, raw, pid, steps, updated, active in rows:
            if not ID.fullmatch(cid):
                continue
            try:
                uris = json.loads(raw or "[]")
            except ValueError:
                uris = []
            if not isinstance(uris, list):
                uris = []
            project_id, name = match_project(known, by_folder, pid, uris)
            uri = workspace_uri(uris)
            # 相同会话、相同步数只发布一次。CLI 继续交谈后保留先前的 App 分支。
            target = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agy-sync/{cid}/{steps}"))
            dest = app / BODY / (target + ".db")
            dest_info = body_info(dest, copies)
            available, prompt = prompt_info(cli / BODY / (cid + ".db"), active, steps, updated, cache, sources)
            items.append(dict(id=cid, target=target, title=(title or preview or "").strip()[:180],
                              prompt=prompt,
                              project=name, projectId=project_id, time=updated, steps=steps,
                              workspace=folder(uri or (uris[0] if uris else "")), active=bool(active),
                              canCreate=project_id == "outside-of-project" and bool(uri), workspaceUri=uri,
                              copied=bool(dest_info and stat.S_ISREG(dest_info.st_mode)), available=available))
    indexed = indexed_ids(app, [item["target"] for item in items])
    for item in items:
        item["indexed"] = item["target"] in indexed
    return items


def varint(n):
    result = bytearray()
    while n >= 128:
        result.append(128 | (n & 127))
        n >>= 7
    result.append(n)
    return bytes(result)


def read_number(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("无法解析会话元数据")


def app_metadata(data, project):
    """只替换 CortexTrajectoryMetadata 的顶层 project_id，清除旧环境和根引用。"""
    result = bytearray()
    offset = 0
    while offset < len(data):
        start = offset
        key, offset = read_number(data, offset)
        wire = key & 7
        if wire == 0:
            _, offset = read_number(data, offset)
        elif wire == 2:
            size, offset = read_number(data, offset)
            offset += size
        elif wire in (1, 5):
            offset += 8 if wire == 1 else 4
        else:
            raise ValueError("暂不支持此会话的元数据格式")
        if not key or offset > len(data):
            raise ValueError("会话元数据不完整")
        if key >> 3 not in (6, 18, 19):
            result.extend(data[start:offset])
    value = project.encode()
    return bytes(result) + varint(18 * 8 + 2) + varint(len(value)) + value


def prepare_database(source, dest, item):
    cid, target = item["id"], item["target"]
    with closing(readonly(source)) as src, closing(sqlite3.connect(dest)) as db:
        src.backup(db)
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
            raise Busy("不支持带触发器的会话数据库")
        meta = db.execute("SELECT trajectory_id,cascade_id,trajectory_type FROM trajectory_meta").fetchall()
        if len(meta) != 1 or meta[0][1:] != (cid, 4) or not ID.fullmatch(meta[0][0]):
            raise Busy("不支持此会话类型")
        old = meta[0][0]
        trajectory = str(uuid.uuid5(uuid.UUID(target), "trajectory"))
        old_id, new_id = cid.encode(), target.encode()
        old_trajectory, new_trajectory = old.encode(), trajectory.encode()
        count, nested, fmt = db.execute(
            "SELECT count(*),max(has_subtrajectory),max(step_format) FROM steps").fetchone()
        if not count or count != item["steps"]:
            raise Busy("会话还未保存完整，请稍后重试")
        if nested or fmt or db.execute("SELECT 1 FROM parent_references LIMIT 1").fetchone():
            raise Busy("此会话含关联轨迹或不支持的正文格式，未导入")
        with db:
            # 改写副本的等长 UUID 引用，避免与原会话共享轨迹。source=1 为 App 客户端。
            db.execute("UPDATE trajectory_meta SET trajectory_id=?,cascade_id=?,source=1", (trajectory, target))
            for table in ("steps", "executor_metadata", "gen_metadata", "trajectory_metadata_blob", "battle_mode_infos"):
                columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[2].upper() == "BLOB"]
                for column in columns:
                    if not column.isidentifier():
                        raise Busy("无法识别的数据库字段")
                    for rowid, blob in db.execute(f'SELECT rowid,"{column}" FROM "{table}" WHERE "{column}" IS NOT NULL'):
                        value = blob.replace(old_id, new_id).replace(old_trajectory, new_trajectory)
                        if table == "trajectory_metadata_blob" and column == "data":
                            value = app_metadata(value, item["projectId"])
                        if value != blob:
                            db.execute(f'UPDATE "{table}" SET "{column}"=? WHERE rowid=?', (value, rowid))
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise Busy("App 副本完整性检查失败")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def publish(root, cid, expected):
    if not ID.fullmatch(cid) or not ID.fullmatch(expected):
        raise ValueError("无效会话")
    state = root / "agy-sync"
    check_path(state)
    state.mkdir(exist_ok=True)
    with lock(state / "daemon.lock"):
        rows = sessions(root, cid)
        if not rows or rows[0]["target"] != expected:
            raise Busy("会话已更新，请刷新列表后重试")
        item = rows[0]
        app, cli = root / APP, root / CLI
        target = item["target"]
        if item["copied"]:
            return item
        if item["active"] or cid in active_ids(cli):
            raise Busy("CLI 仍在生成回复，请稍后重试")
        if not item["available"] or not item["steps"]:
            raise Busy("暂无可同步的 SQLite 正文")
        files = inventory(cli, cid)
        stats = {path: stamp(path) for path in files.values()}
        if inventory(app, target) or inventory(cli, target):
            raise Busy("目标位置已有数据，已保留原文件")
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            temp = Path(tmp)
            body = temp / (target + ".db")
            prepare_database(files[BODY], body, item)
            ann = temp / (target + ".pbtxt")
            title = item["title"] or "CLI " + cid[:8]
            ann.write_text("title: " + json.dumps(title, ensure_ascii=False), encoding="utf8")
            brain = temp / target
            for key, path in files.items():
                if key.startswith("brain/"):
                    dst = brain / path.relative_to(cli / "brain" / cid)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, dst)
            if stats != {path: stamp(path) for path in inventory(cli, cid).values()} or cid in active_ids(cli):
                raise Busy("同步期间 CLI 会话发生变化，请重试")
            # 同一卷内先发布附件和标题，最后发布正文。Windows rename 拒绝覆盖已有目标。
            outputs = [(ann, app / "annotations" / ann.name), (body, app / BODY / body.name)]
            if brain.exists():
                outputs.insert(0, (brain, app / "brain" / target))
            moved = []
            try:
                for src, dst in outputs:
                    check_path(dst.parent)
                    dst.parent.mkdir(exist_ok=True)
                    if dst.exists() or dst.is_symlink():
                        raise Busy("目标位置已被占用")
                    os.rename(src, dst)
                    moved.append((src, dst))
            except Exception:
                for src, dst in reversed(moved):
                    os.rename(dst, src)
                raise
        item["copied"] = True
        return item


def create_project(root, cid, expected):
    """按会话的工作目录创建 App 项目，写入前再次确认该目录尚未归属任何项目。"""
    if not ID.fullmatch(cid) or not ID.fullmatch(expected):
        raise ValueError("无效会话")
    state = root / "agy-sync"
    check_path(state)
    state.mkdir(exist_ok=True)
    with lock(state / "daemon.lock"):
        rows = sessions(root, cid)
        if not rows or rows[0]["target"] != expected:
            raise Busy("会话已更新，请刷新列表后重试")
        item = rows[0]
        if not item["canCreate"]:
            raise Busy("该会话的目录已有对应项目，或没有可用的工作目录")
        uri = project_uri(item["workspaceUri"])
        path = Path(unquote(urlsplit(item["workspaceUri"]).path).removeprefix("/") if os.name == "nt"
                    else unquote(urlsplit(item["workspaceUri"]).path))
        name = path.name or item["workspace"]
        resource = {"folderUri": uri}
        if (path / ".git").exists():
            resource = {"gitFolder": {"folderUri": uri}}
        pid = str(uuid.uuid4())
        directory = root / "config" / "projects"
        check_path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        data = {"id": pid, "name": name, "projectResources": {"resources": [resource]},
                "permissionGrants": {"v2Migrated": True}, "settings": {}, "isWorkspaceOnly": False}
        dest = directory / (pid + ".json")
        check_path(dest)
        with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=directory, suffix=".tmp", delete=False) as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(handle.name, dest)
        return sessions(root, cid)[0]


def read_requests(root):
    """侧栏短时间内复用解释器。只接受查询，写操作仍由独立进程加锁执行。"""
    cache = {}
    for line in sys.stdin:
        try:
            query = line.strip()
            if ID.fullmatch(query):
                app = root / APP
                check_path(app)
                result = query in indexed_ids(app, [query])
            else:
                result = sessions(root, days=int(query), cache=cache)
            reply = {"result": result}
        except (Busy, OSError, sqlite3.Error, ValueError) as exc:
            reply = {"error": str(exc)}
        print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.home() / ".gemini")
    parser.add_argument("--sync", nargs=2, metavar=("ID", "TARGET"))
    parser.add_argument("--create-project", nargs=2, metavar=("ID", "TARGET"))
    parser.add_argument("--one", metavar="ID")
    parser.add_argument("--reader", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--days", type=int, default=3, help="列出最近多少天的会话，默认 3 天")
    args = parser.parse_args()
    try:
        if args.reader:
            read_requests(args.root)
            sys.exit(0)
        if args.sync:
            result = publish(args.root, *args.sync)
        elif args.create_project:
            result = create_project(args.root, *args.create_project)
        else:
            result = sessions(args.root, args.one, args.days)
        print(json.dumps(result, ensure_ascii=False))
    except (Busy, OSError, sqlite3.Error, ValueError) as exc:
        sys.exit(str(exc))
