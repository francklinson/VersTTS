#!/usr/bin/env python3
"""服务文件完整性门禁（评审 P0-A 的防线）。

用 symtable 扫描 services/*_service.py：函数体内引用、但模块级不存在的
全局名 = 批量改写脚本误删函数的典型破坏形态（NameError 在运行期才炸，
py_compile / vitest 全都抓不住）。本测试跑一次即可全部拦截。

注意 symtable 的两个坑（首轮实现翻过的车）：
1. 模块作用域里所有符号 is_global() 都是 True（模块作用域即全局作用域），
   「模块级是否定义」必须看 is_local()。
2. 内建（Exception/dict/isinstance...）没有 import 也标记 is_global，
   必须用 dir(builtins) 过滤。

运行：python -m pytest backend/tests/test_service_integrity.py -q
（需 VERSTTS_JWT_SECRET_KEY 环境变量，因为 import backend.* 触发配置加载）
"""

import ast
import builtins
import os
import symtable
import unittest
import glob

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SERVICES_DIR = os.path.join(PROJECT_ROOT, "services")

_BUILTINS = set(dir(builtins))
_BUILTINS |= {'__file__', '__name__', '__doc__', '__builtins__',
              '__package__', '__spec__', '__loader__'}


class TestServiceIntegrity(unittest.TestCase):
    """每个服务文件：函数体内引用的全局名必须存在于模块级。"""

    def test_no_missing_global_references(self):
        files = sorted(glob.glob(os.path.join(SERVICES_DIR, "*_service.py")))
        self.assertGreater(len(files), 15, "服务文件数量异常，可能扫描路径不对")
        problems = []
        for path in files:
            with open(path) as f:
                src = f.read()
            mod = symtable.symtable(src, os.path.basename(path), "exec")
            local = {s.get_name() for s in mod.get_symbols() if s.is_local()}

            def walk(tbl):
                for sym in tbl.get_symbols():
                    if (sym.is_global() and sym.get_name() not in local
                            and sym.get_name() not in _BUILTINS):
                        problems.append(
                            f"{os.path.basename(path)}: '{sym.get_name()}' "
                            f"被 {tbl.get_name()} 引用但模块级不存在")
                for child in tbl.get_children():
                    walk(child)

            walk(mod)
        self.assertEqual(
            problems, [],
            "发现疑似被误删的函数（NameError 隐患）:\n" + "\n".join(sorted(set(problems))))

    def test_expected_functions_exist(self):
        """关键业务函数必须存在——防止再次被批量脚本吃掉。
        名单来自 2026-11-21 评审 P0-A 的破坏现场，按各服务实际命名核对。"""
        required = {
            "auk_service.py": ["load_model", "unload_model", "_generate_sync",
                               "_build_instruction", "_validate_params", "_resolve_gen_seconds"],
            "seedvc_service.py": ["load_model", "unload_model", "_convert_sync", "crossfade"],
            "sovits_service.py": ["unload_all_models", "_convert_sync",
                                  "_prepare_dataset", "_train_pipeline",
                                  "_stop_train_process", "_parse_train_log_tail"],
            "vevo_service.py": ["unload_model", "_convert_sync", "_load_wav"],
            "meanvc_service.py": ["unload_model", "_convert_sync"],
            "yue_service.py": ["unload_model", "_generate_sync"],
            "dasheng_service.py": ["unload_model", "_generate_sync"],
            "mingtts_service.py": ["unload_model", "_generate_sync",
                                   "_seed_everything", "_controls_for_mode"],
            "pilottts_service.py": ["unload_all_models"],
        }
        for fname, funcs in required.items():
            path = os.path.join(SERVICES_DIR, fname)
            self.assertTrue(os.path.exists(path), f"{fname} 不存在")
            with open(path) as f:
                tree = ast.parse(f.read())
            defined = {n.name for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for fn in funcs:
                self.assertIn(fn, defined, f"{fname} 丢失业务函数 {fn}")

    def test_boilerplate_still_removed(self):
        """P1-5 的样板收敛不应回退：四个死函数不应再出现在 supervisor 服务里。"""
        boilerplate = ("_register_to_main_service", "_unregister_from_main_service",
                       "_heartbeat", "_idle_check_loop")
        # fcosyvoice/drama3/higgs 是独立实现（非通用 supervisor 模式），不在收敛范围
        # （higgs 的 _heartbeat 是活代码：supervisor 自带心跳循环，非样板残留）
        # acemusic 的 _heartbeat 同理：8326 supervisor 的活心跳循环（2026-12-21
        # Python 版下架后此测试曾存量失败，因未豁免 acemusic）
        exempt = {"fcosyvoice_service.py", "drama3_service.py", "higgs_tts3_service.py",
                  "acemusic_service.py"}
        for path in sorted(glob.glob(os.path.join(SERVICES_DIR, "*_service.py"))):
            if os.path.basename(path) in exempt:
                continue
            with open(path) as f:
                defined = {n.name for n in ast.walk(ast.parse(f.read()))
                           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            leaked = defined & set(boilerplate)
            self.assertEqual(
                leaked, set(),
                f"{os.path.basename(path)} 样板函数未删除: {leaked}")


if __name__ == "__main__":
    unittest.main()
