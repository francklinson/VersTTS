#!/usr/bin/env python3
"""
一次性脚本：把 outputs/task_records/ 下所有历史任务的 user_id
统一成指定值，使它们在任务队列页重新归属为「我的」，从而可被删除。

用法（需对 task_records 目录有写权限，通常用 root/sudo 跑）：
    sudo python3 migrate_user_id.py                       # 用默认 uid
    sudo python3 migrate_user_id.py uid_xxx               # 指定 uid
    sudo python3 migrate_user_id.py uid_xxx --dry-run     # 只预览不写

默认 uid = uid_8dxdmy3rhaomstqn2hd（即本次要统一到的目标）。
"""
import json
import os
import sys
import glob

DEFAULT_TARGET_UID = "uid_8dxdmy3rhaomstqn2hd"
# 脚本位于 scripts/ 目录，仓库根是其上一级，任务记录在 <仓库根>/outputs/task_records/
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
RECORDS_DIR = os.path.join(REPO_ROOT, "outputs", "task_records")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry_run = "--dry-run" in sys.argv
    target_uid = args[0] if args else DEFAULT_TARGET_UID

    if not os.path.isdir(RECORDS_DIR):
        print(f"❌ 任务目录不存在: {RECORDS_DIR}")
        sys.exit(1)

    files = sorted(glob.glob(os.path.join(RECORDS_DIR, "*.json")))
    if not files:
        print(f"⚠️  目录下无任务文件: {RECORDS_DIR}")
        return

    print(f"目标 user_id : {target_uid}")
    print(f"任务目录     : {RECORDS_DIR}")
    print(f"任务文件数   : {len(files)}")
    print(f"模式         : {'预览(dry-run, 不写盘)' if dry_run else '写入'}")
    print("-" * 60)

    changed = 0
    skipped = 0
    failed = 0
    from_counts = {}

    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"  ❌ 读取失败 {os.path.basename(path)}: {e}")
            failed += 1
            continue

        old = data.get("user_id")
        if old == target_uid:
            skipped += 1
            continue

        from_counts[old] = from_counts.get(old, 0) + 1
        print(f"  {os.path.basename(path)}: {old}  ->  {target_uid}")

        if dry_run:
            changed += 1
            continue

        data["user_id"] = target_uid
        # 原子写入：先写临时文件再替换，与后端 _save_task 一致
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            changed += 1
        except PermissionError as e:
            print(f"  ❌ 权限不足，请用 root/sudo 运行: {e}")
            if os.path.exists(tmp):
                os.remove(tmp)
            sys.exit(2)
        except Exception as e:
            print(f"  ❌ 写入失败 {os.path.basename(path)}: {e}")
            if os.path.exists(tmp):
                os.remove(tmp)
            failed += 1

    print("-" * 60)
    print(f"变更: {changed}  跳过(已是目标): {skipped}  失败: {failed}")
    if from_counts:
        print("按原 user_id 统计:")
        for uid, n in sorted(from_counts.items(), key=lambda x: -x[1]):
            print(f"    {n:>3}  {uid}")
    if dry_run:
        print("\n这是预览。确认无误后去掉 --dry-run 重新运行以实际写入。")
    else:
        print("\n✅ 完成。请重启后端服务让其重新加载任务（或直接在页面刷新即可看到归属变化）。")


if __name__ == "__main__":
    main()
