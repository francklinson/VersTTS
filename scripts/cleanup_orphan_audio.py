#!/usr/bin/env python3
"""
一次性脚本：清理 outputs/ 下未被任何任务记录引用的孤儿音频文件。

背景：删除任务时早期版本只删任务记录 json，未连带删除音频（字段名不匹配
导致 _delete_task_files 漏删），累积出大量「记录没了、音频还在」的孤儿文件。
本脚本对照 outputs/task_records/ 中现存任务引用的文件名，删除未被引用的音频。

用法（需对 outputs 目录有写权限，通常用 root/sudo 跑）：
    sudo python3 scripts/cleanup_orphan_audio.py --dry-run   # 预览
    sudo python3 scripts/cleanup_orphan_audio.py             # 实际删除

安全保证：
- 只删 outputs/ 直接子文件（不递归子目录，如 task_records/、input_normalized/）
- 只删音频扩展名 (.wav .zip .mp3 .flac .ogg)
- 被任何现存任务记录引用的文件一律保留
"""
import json
import os
import sys
import glob

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
OUTPUTS_DIR = os.path.join(REPO_ROOT, "outputs")
RECORDS_DIR = os.path.join(OUTPUTS_DIR, "task_records")

AUDIO_EXTS = ('.wav', '.zip', '.mp3', '.flac', '.ogg')


def collect_referenced():
    """收集所有现存任务记录引用的音频文件名（basename）。"""
    referenced = set()
    for f in glob.glob(os.path.join(RECORDS_DIR, "*.json")):
        try:
            with open(f, "r", encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        if d.get("audio_file"):
            referenced.add(os.path.basename(d["audio_file"]))
        for it in (d.get("batch_results") or []):
            if isinstance(it, dict):
                fn = it.get("filename")
                if not fn:
                    url = it.get("url") or it.get("audio_url") or ""
                    fn = url.rsplit("/", 1)[-1]
                if fn:
                    referenced.add(fn)
    return referenced


def main():
    dry_run = "--dry-run" in sys.argv

    if not os.path.isdir(OUTPUTS_DIR):
        print(f"❌ outputs 目录不存在: {OUTPUTS_DIR}")
        sys.exit(1)

    referenced = collect_referenced()
    print(f"被引用文件数 : {len(referenced)}")

    # 扫描 outputs 直接子文件中的音频
    all_audio = [
        x for x in os.listdir(OUTPUTS_DIR)
        if x.lower().endswith(AUDIO_EXTS) and os.path.isfile(os.path.join(OUTPUTS_DIR, x))
    ]
    orphans = [x for x in all_audio if x not in referenced]
    print(f"outputs 音频总数 : {len(all_audio)}")
    print(f"孤儿文件数   : {len(orphans)}")
    print(f"保留文件数   : {len(all_audio) - len(orphans)}")
    print(f"模式         : {'预览(dry-run, 不删)' if dry_run else '删除'}")
    print("-" * 60)

    if not orphans:
        print("✅ 无孤儿文件，无需清理。")
        return

    # 按模型/前缀分组统计，便于核对
    from collections import Counter
    prefix_count = Counter(x.split('_', 1)[0] for x in orphans)
    print("孤儿按前缀统计:")
    for p, n in prefix_count.most_common():
        print(f"    {n:>4}  {p}_")
    print("-" * 60)

    deleted = 0
    failed = 0
    for name in sorted(orphans):
        path = os.path.join(OUTPUTS_DIR, name)
        if dry_run:
            print(f"  将删除: {name}")
            deleted += 1
            continue
        try:
            os.remove(path)
            deleted += 1
        except PermissionError as e:
            print(f"  ❌ 权限不足，请用 root/sudo 运行: {e}")
            sys.exit(2)
        except Exception as e:
            print(f"  ❌ 删除失败 {name}: {e}")
            failed += 1

    print("-" * 60)
    print(f"{'将删除' if dry_run else '已删除'}: {deleted}  失败: {failed}")
    if dry_run:
        print("\n这是预览。确认无误后去掉 --dry-run 重新运行以实际删除。")
    else:
        print("\n✅ 完成。")


if __name__ == "__main__":
    main()
