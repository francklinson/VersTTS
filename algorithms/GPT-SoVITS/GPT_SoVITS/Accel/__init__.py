from . import runtime
from .logger import console, logger, tb

# (patched for VersTTS) MLX 为 Apple 平台后端，Linux 服务器未随包分发，改为可选导入
try:
    from . import MLX, PyTorch
    from .MLX import quantization_methods_mlx
except ImportError:
    MLX = None
    from . import PyTorch
    quantization_methods_mlx = None
from .PyTorch import T2SEngineTorch, T2SRequest, T2SResult, quantization_methods_torch
from .PyTorch.AR.structs import T2SEngineProtocol


import asyncio

if runtime.os.name != "nt":
    try:
        import uvloop
    except ImportError:
        pass
    else:
        asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

backends = PyTorch.backends + (MLX.backends if MLX is not None else [])

backends = [
    b.replace("_", "-").title().replace("Mlx", "MLX").replace("Mps", "MPS").replace("Cuda", "CUDA") for b in backends
]


__all__ = [
    "T2SEngineTorch",
    "T2SRequest",
    "T2SResult",
    "backends",
    "MLX",
    "PyTorch",
    "logger",
    "console",
    "tb",
    "T2SEngineProtocol",
    "quantization_methods_torch",
    "quantization_methods_mlx",
]
