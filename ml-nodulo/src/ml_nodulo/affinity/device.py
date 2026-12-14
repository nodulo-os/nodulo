"""Universal device resolution (CUDA, ROCm, DirectML, MPS, XPU, CPU) and memory telemetry."""

from __future__ import annotations

import importlib
import platform
from dataclasses import dataclass
from typing import Literal

import psutil
import torch

BackendType = Literal["cuda", "rocm", "directml", "mps", "xpu", "cpu"]
_SUPPORTED_PREFERENCES = ("auto", "cuda", "rocm", "directml", "mps", "xpu", "cpu")


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """Resolved compute device capabilities."""

    device: torch.device
    backend: BackendType
    name: str
    supports_pin_memory: bool
    supports_vram_telemetry: bool


def _detect_cuda_or_rocm() -> DeviceInfo | None:
    if not torch.cuda.is_available():
        return None
    hip_version = getattr(torch.version, "hip", None)
    backend: BackendType = "rocm" if hip_version else "cuda"
    name = torch.cuda.get_device_name(0)
    return DeviceInfo(
        device=torch.device("cuda:0"),
        backend=backend,
        name=str(name),
        supports_pin_memory=True,
        supports_vram_telemetry=True,
    )


def _detect_directml() -> DeviceInfo | None:
    try:
        dml = importlib.import_module("torch_directml")
    except ImportError:
        return None
    if hasattr(dml, "is_available") and not dml.is_available():
        return None
    dev = dml.device(0)
    name = dml.device_name(0) if hasattr(dml, "device_name") else "DirectML GPU"
    return DeviceInfo(
        device=dev,
        backend="directml",
        name=str(name),
        supports_pin_memory=False,
        supports_vram_telemetry=False,
    )


def _detect_xpu() -> DeviceInfo | None:
    xpu = getattr(torch, "xpu", None)
    if xpu is None or not xpu.is_available():
        return None
    name = xpu.get_device_name(0) if hasattr(xpu, "get_device_name") else "Intel XPU"
    return DeviceInfo(
        device=torch.device("xpu:0"),
        backend="xpu",
        name=str(name),
        supports_pin_memory=True,
        supports_vram_telemetry=hasattr(xpu, "max_memory_allocated"),
    )


def _detect_mps() -> DeviceInfo | None:
    mps = getattr(torch.backends, "mps", None)
    if mps is None or not mps.is_available():
        return None
    return DeviceInfo(
        device=torch.device("mps"),
        backend="mps",
        name="Apple MPS",
        supports_pin_memory=False,
        supports_vram_telemetry=False,
    )


def _cpu_device_info() -> DeviceInfo:
    cpu_name = platform.processor().strip() or "CPU"
    return DeviceInfo(
        device=torch.device("cpu"),
        backend="cpu",
        name=cpu_name,
        supports_pin_memory=False,
        supports_vram_telemetry=False,
    )


def resolve_device(preferred: str = "auto") -> DeviceInfo:
    """Resolve the best available compute device or validate an explicit backend preference."""
    pref = preferred.lower().strip()
    if pref not in _SUPPORTED_PREFERENCES:
        raise ValueError(
            f"Unknown preferred backend '{preferred}'. Expected one of {_SUPPORTED_PREFERENCES}."
        )

    if pref == "cpu":
        return _cpu_device_info()

    if pref == "auto":
        for detector in (_detect_cuda_or_rocm, _detect_directml, _detect_xpu, _detect_mps):
            info = detector()
            if info is not None:
                return info
        return _cpu_device_info()

    if pref in ("cuda", "rocm"):
        info = _detect_cuda_or_rocm()
        if info is None or info.backend != pref:
            raise RuntimeError(f"Requested backend '{preferred}' is not available.")
        return info

    detector_map = {
        "directml": _detect_directml,
        "xpu": _detect_xpu,
        "mps": _detect_mps,
    }
    info = detector_map[pref]()
    if info is None:
        raise RuntimeError(f"Requested backend '{preferred}' is not available.")
    return info


def synchronize_device(device_info: DeviceInfo) -> None:
    """Block until queued device kernels complete when supported by the backend."""
    if device_info.backend in ("cuda", "rocm") and torch.cuda.is_available():
        torch.cuda.synchronize(device_info.device)
    elif device_info.backend == "xpu" and hasattr(torch, "xpu") and torch.xpu.is_available():
        torch.xpu.synchronize()
    elif device_info.backend == "mps" and hasattr(torch, "mps"):
        torch.mps.synchronize()


def current_memory_stats(device_info: DeviceInfo | None = None) -> tuple[float, float | None]:
    """Return current process RSS (MiB) and peak VRAM (MiB) when supported."""
    rss_mb = psutil.Process().memory_info().rss / (1024.0 * 1024.0)
    vram_mb: float | None = None
    if device_info is not None and device_info.supports_vram_telemetry:
        if device_info.backend in ("cuda", "rocm") and torch.cuda.is_available():
            vram_mb = torch.cuda.max_memory_allocated(device_info.device) / (1024.0 * 1024.0)
        elif (
            device_info.backend == "xpu"
            and hasattr(torch, "xpu")
            and hasattr(torch.xpu, "max_memory_allocated")
        ):
            vram_mb = torch.xpu.max_memory_allocated(device_info.device) / (1024.0 * 1024.0)
    return rss_mb, vram_mb


def reset_peak_vram(device_info: DeviceInfo) -> None:
    """Reset peak VRAM tracking counters when supported."""
    if not device_info.supports_vram_telemetry:
        return
    if device_info.backend in ("cuda", "rocm") and torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats(device_info.device)
    elif (
        device_info.backend == "xpu"
        and hasattr(torch, "xpu")
        and hasattr(torch.xpu, "reset_peak_memory_stats")
    ):
        torch.xpu.reset_peak_memory_stats(device_info.device)
