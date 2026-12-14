"""Hardware affinity, universal device resolution, and pipeline profiling exports."""

from ml_nodulo.affinity.device import (
    BackendType,
    DeviceInfo,
    current_memory_stats,
    reset_peak_vram,
    resolve_device,
    synchronize_device,
)
from ml_nodulo.affinity.hardware import (
    CoreAffinityConfig,
    CorePartition,
    WorkerAffinityInitializer,
    apply_process_affinity,
    apply_trainer_affinity,
    available_cpu_cores,
    build_isolated_dataloader,
    partition_cpu_cores,
)
from ml_nodulo.affinity.profiler import PipelineProfiler, ProfileReport

__all__ = [
    "BackendType",
    "CoreAffinityConfig",
    "CorePartition",
    "DeviceInfo",
    "PipelineProfiler",
    "ProfileReport",
    "WorkerAffinityInitializer",
    "apply_process_affinity",
    "apply_trainer_affinity",
    "available_cpu_cores",
    "build_isolated_dataloader",
    "current_memory_stats",
    "partition_cpu_cores",
    "reset_peak_vram",
    "resolve_device",
    "synchronize_device",
]
