"""安装到当前用户共享的 Antigravity 插件目录。"""

import argparse
import json
import shutil
import sys
from pathlib import Path

from storage import check_path
from sync import stop_old_worker

VIEW = Path("sidecars/sync")
FILES = [Path(f) for f in ("storage.py", "engine.py", "sync.py", "sessions.py", "plugin.json")]
FILES += [VIEW / f for f in ("index.html", "styles.css", "app.js", "main.mjs", "sidecar.json")]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        sys.exit("需要 Python 3.11 或更高版本")
    home = Path.home() / ".gemini"
    dest = home / "config" / "plugins" / "agy-sync"
    src = Path(__file__).resolve().parent
    for folder in (dest, dest / "sidecars", dest / VIEW, home / "agy-sync"):
        check_path(folder)
    if src == dest.resolve():
        sys.exit("请从项目源码目录执行安装脚本")
    for name in FILES:
        check_path(dest / name)
        if not args.uninstall and not (src / name).is_file():
            sys.exit(f"缺少插件文件 {name}")
    if (dest / "sync.py").exists():
        stop_old_worker(home / "agy-sync")
    (dest / "hooks.json").unlink(missing_ok=True)
    if args.uninstall:
        for name in reversed(FILES):
            (dest / name).unlink(missing_ok=True)
        for folder in (dest / VIEW, dest / "sidecars", dest):
            if folder.exists() and not any(folder.iterdir()):
                folder.rmdir()
        print("已卸载，保留已同步的会话以及 ~/.gemini/agy-sync 中的状态和备份")
        return

    (dest / VIEW).mkdir(parents=True, exist_ok=True)
    for name in FILES:
        target = dest / name
        if name.name == "sidecar.json":
            config = json.loads((src / name).read_text("utf8"))
            config["env"]["AGY_SYNC_PYTHON"] = sys.executable
            target.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf8")
        else:
            shutil.copyfile(src / name, target)
    print(f"已安装手动同步插件 {dest}，在 Antigravity 侧边栏的插件分组打开「会话同步」")


if __name__ == "__main__":
    main()
