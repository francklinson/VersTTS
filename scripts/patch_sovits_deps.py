#!/usr/bin/env python3
"""
给 lib/sovits_deps 里的 fairseq 0.12.2 打 Python 3.11 兼容补丁。

背景：fairseq 0.12.2（2022 年）在 Python 3.11 下有三类问题：
  1. dataclass "mutable default" —— py3.11 严格禁止 `field: SomeConfig = SomeConfig()`
     写法（py3.8-3.10 只是告警），必须改 field(default_factory=...)
  2. hydra_init() 只读 Field.default，遇到 default_factory 字段拿到 MISSING 哨兵，
     传给 omegaconf 报 "Object of unsupported type: '_MISSING_TYPE'"
  3. （无需补丁）contentvec 权重是旧格式 pickle，torch 2.6+ 默认 weights_only=True
     会拒绝 fairseq.data.dictionary.Dictionary —— 由 sovits_service.py 启动时
     add_safe_globals 解决，不在此处理。

补丁是对 pip 安装产物打的：重装 lib/sovits_deps 后必须重跑本脚本（幂等，
已打补丁则跳过）。用法：
  .venv/bin/python scripts/patch_sovits_deps.py [--check]
--check 只检测不打，退出码 0=已打过 1=需要打。
"""

import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEPS = PROJECT_ROOT / "lib" / "sovits_deps"

# (文件相对路径, 旧文本, 新文本, 补丁名)
PATCHES = [
    # ---- 补丁 1: FairseqConfig 可变默认值（configs.py） ----
    (
        "fairseq/dataclass/configs.py",
        """@dataclass
class FairseqConfig(FairseqDataclass):
    common: CommonConfig = CommonConfig()
    common_eval: CommonEvalConfig = CommonEvalConfig()
    distributed_training: DistributedTrainingConfig = DistributedTrainingConfig()
    dataset: DatasetConfig = DatasetConfig()
    optimization: OptimizationConfig = OptimizationConfig()
    checkpoint: CheckpointConfig = CheckpointConfig()
    bmuf: FairseqBMUFConfig = FairseqBMUFConfig()
    generation: GenerationConfig = GenerationConfig()
    eval_lm: EvalLMConfig = EvalLMConfig()
    interactive: InteractiveConfig = InteractiveConfig()
    model: Any = MISSING
    task: Any = None
    criterion: Any = None
    optimizer: Any = None
    lr_scheduler: Any = None
    scoring: Any = None
    bpe: Any = None
    tokenizer: Any = None
    ema: EMAConfig = EMAConfig()""",
        """@dataclass
class FairseqConfig(FairseqDataclass):
    common: CommonConfig = field(default_factory=CommonConfig)
    common_eval: CommonEvalConfig = field(default_factory=CommonEvalConfig)
    distributed_training: DistributedTrainingConfig = field(default_factory=DistributedTrainingConfig)
    dataset: DatasetConfig = field(default_factory=DatasetConfig)
    optimization: OptimizationConfig = field(default_factory=OptimizationConfig)
    checkpoint: CheckpointConfig = field(default_factory=CheckpointConfig)
    bmuf: FairseqBMUFConfig = field(default_factory=FairseqBMUFConfig)
    generation: GenerationConfig = field(default_factory=GenerationConfig)
    eval_lm: EvalLMConfig = field(default_factory=EvalLMConfig)
    interactive: InteractiveConfig = field(default_factory=InteractiveConfig)
    model: Any = MISSING
    task: Any = None
    criterion: Any = None
    optimizer: Any = None
    lr_scheduler: Any = None
    scoring: Any = None
    bpe: Any = None
    tokenizer: Any = None
    ema: EMAConfig = field(default_factory=EMAConfig)""",
        "FairseqConfig mutable defaults",
    ),
    # ---- 补丁 1b: TransformerConfig 可变默认值（transformer_config.py） ----
    (
        "fairseq/models/transformer/transformer_config.py",
        "    encoder: EncDecBaseConfig = EncDecBaseConfig()",
        "    encoder: EncDecBaseConfig = field(default_factory=EncDecBaseConfig)",
        "TransformerConfig.encoder default_factory",
    ),
    (
        "fairseq/models/transformer/transformer_config.py",
        "    decoder: DecoderConfig = DecoderConfig()",
        "    decoder: DecoderConfig = field(default_factory=DecoderConfig)",
        "TransformerConfig.decoder default_factory",
    ),
    (
        "fairseq/models/transformer/transformer_config.py",
        "    quant_noise: QuantNoiseConfig = field(default=QuantNoiseConfig())",
        "    quant_noise: QuantNoiseConfig = field(default_factory=QuantNoiseConfig)",
        "TransformerConfig.quant_noise default_factory",
    ),
    # ---- 补丁 2: hydra_init 兼容 default_factory（initialize.py） ----
    (
        "fairseq/dataclass/initialize.py",
        """import logging
from hydra.core.config_store import ConfigStore
from fairseq.dataclass.configs import FairseqConfig
from omegaconf import DictConfig, OmegaConf""",
        """import dataclasses
import logging
from hydra.core.config_store import ConfigStore
from fairseq.dataclass.configs import FairseqConfig
from omegaconf import DictConfig, OmegaConf""",
        "initialize.py import dataclasses",
    ),
    (
        "fairseq/dataclass/initialize.py",
        """    for k in FairseqConfig.__dataclass_fields__:
        v = FairseqConfig.__dataclass_fields__[k].default
        try:
            cs.store(name=k, node=v)
        except BaseException:
            logger.error(f"{k} - {v}")
            raise""",
        """    for k in FairseqConfig.__dataclass_fields__:
        f = FairseqConfig.__dataclass_fields__[k]
        # py3.11 补丁字段走 default_factory；解析出真实默认值，无法构造则跳过
        v = f.default
        if isinstance(v, dataclasses._MISSING_TYPE):
            if not isinstance(f.default_factory, dataclasses._MISSING_TYPE):
                v = f.default_factory()
            else:
                continue
        try:
            cs.store(name=k, node=v)
        except BaseException:
            logger.error(f"{k} - {v}")
            raise""",
        "hydra_init default_factory handling",
    ),
]


def check_only() -> int:
    pending = []
    for relpath, old, new, name in PATCHES:
        path = DEPS / relpath
        if not path.exists():
            print(f"[缺失] {relpath}")
            return 2
        text = path.read_text()
        # 已打 = 新文本就位；未打 = 旧文本还在（锚点唯一，新旧不会同时出现）
        if new not in text and old in text:
            pending.append((relpath, name))
        elif new not in text and old not in text:
            print(f"[错误] {relpath}: {name} —— 锚点和新文本都不存在，版本不符需人工核对")
            return 2
    if pending:
        for relpath, name in pending:
            print(f"[需补丁] {relpath}: {name}")
        return 1
    print("[OK] fairseq 补丁已全部就位")
    return 0


def apply() -> int:
    applied = skipped = 0
    for relpath, old, new, name in PATCHES:
        path = DEPS / relpath
        if not path.exists():
            print(f"[错误] 文件不存在: {path}")
            return 2
        text = path.read_text()
        # 与 --check 相同的锚点逻辑：新文本就位=已打，旧文本还在=未打
        if new in text:
            print(f"[跳过] {name}（已打过）")
            skipped += 1
            continue
        if old not in text:
            print(f"[错误] 找不到补丁锚点: {name} —— {relpath} 可能是不同版本，请人工核对")
            return 2
        path.write_text(text.replace(old, new))
        print(f"[已打] {name}")
        applied += 1
    print(f"完成: 打了 {applied} 处, 跳过 {skipped} 处（幂等）")
    return 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(check_only())
    sys.exit(apply())
