"""CPU core partitioning, process/thread affinity, and isolated DataLoader construction."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import psutil
import torch
from torch.utils.data import DataLoader, Dataset

from ml_nodulo.affinity.device import DeviceInfo

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CoreAffinityConfig:
    """Configuration for disjoint CPU core isolation between trainer and data workers."""

    num_workers: int = 2
    trainer_cores: tuple[int, ...] | None = None
    worker_cores: tuple[int, ...] | None = None
    omp_threads_per_worker: int = 1
    trainer_threads: int | None = None
    prefetch_factor: int | None = 2
    persistent_workers: bool = True
    pin_memory: bool | None = None

    def __post_init__(self) -> None:
        if self.num_workers < 0:
            raise ValueError(f"num_workers must be >= 0, got {self.num_workers}.")
        if self.omp_threads_per_worker < 1:
            raise ValueError(
                f"omp_threads_per_worker must be >= 1, got {self.omp_threads_per_worker}."
            )
        if self.trainer_threads is not None and self.trainer_threads < 1:
            raise ValueError(f"trainer_threads must be >= 1, got {self.trainer_threads}.")
        if self.prefetch_factor is not None and self.prefetch_factor < 1:
            raise ValueError(f"prefetch_factor must be >= 1, got {self.prefetch_factor}.")
        if self.trainer_cores is not None and len(self.trainer_cores) == 0:
            raise ValueError("trainer_cores cannot be an empty tuple when explicitly provided.")
        if self.worker_cores is not None and self.num_workers > 0 and len(self.worker_cores) == 0:
            raise ValueError("worker_cores cannot be empty when num_workers > 0.")
        if self.trainer_cores is not None and self.worker_cores is not None:
            if not set(self.trainer_cores).isdisjoint(set(self.worker_cores)):
                raise ValueError(
                    "trainer_cores and worker_cores must be disjoint sets of CPU core IDs."
                )


@dataclass(frozen=True, slots=True)
class CorePartition:
    """Resulting CPU core assignment for trainer and data-loading workers."""

    total_logical_cores: int
    trainer_cores: tuple[int, ...]
    worker_cores: tuple[int, ...]
    is_disjoint: bool


def available_cpu_cores() -> tuple[int, ...]:
    """Return logical CPU core IDs currently available to this process."""
    try:
        affinity = psutil.Process().cpu_affinity()
        if affinity:
            return tuple(sorted(affinity))
    except (AttributeError, NotImplementedError, OSError):
        pass
    count = os.cpu_count() or 1
    return tuple(range(count))


def partition_cpu_cores(
    config: CoreAffinityConfig,
    available_cores: Sequence[int] | None = None,
) -> CorePartition:
    """Partition logical CPU cores into trainer and worker sets."""
    pool = (
        tuple(dict.fromkeys(available_cores))
        if available_cores is not None
        else available_cpu_cores()
    )
    if not pool:
        raise ValueError("available_cores must contain at least one CPU core ID.")

    pool_set = set(pool)
    if config.trainer_cores is not None and not set(config.trainer_cores).issubset(pool_set):
        raise ValueError(f"trainer_cores {config.trainer_cores} must be within available {pool}.")
    if config.worker_cores is not None and not set(config.worker_cores).issubset(pool_set):
        raise ValueError(f"worker_cores {config.worker_cores} must be within available {pool}.")

    if config.num_workers == 0:
        t_cores = config.trainer_cores if config.trainer_cores is not None else pool
        w_cores = config.worker_cores if config.worker_cores is not None else ()
        return CorePartition(
            total_logical_cores=len(pool),
            trainer_cores=t_cores,
            worker_cores=w_cores,
            is_disjoint=set(t_cores).isdisjoint(set(w_cores)),
        )

    if config.trainer_cores is not None and config.worker_cores is not None:
        t_cores = config.trainer_cores
        w_cores = config.worker_cores
    elif config.trainer_cores is not None:
        t_cores = config.trainer_cores
        remaining = tuple(c for c in pool if c not in t_cores)
        w_cores = remaining if remaining else t_cores
    elif config.worker_cores is not None:
        w_cores = config.worker_cores
        remaining = tuple(c for c in pool if c not in w_cores)
        t_cores = remaining if remaining else w_cores
    elif len(pool) == 1:
        t_cores = pool
        w_cores = pool
    else:
        worker_budget = min(config.num_workers, len(pool) - 1)
        split_idx = len(pool) - worker_budget
        t_cores = pool[:split_idx]
        w_cores = pool[split_idx:]

    return CorePartition(
        total_logical_cores=len(pool),
        trainer_cores=t_cores,
        worker_cores=w_cores,
        is_disjoint=set(t_cores).isdisjoint(set(w_cores)),
    )


def apply_process_affinity(cores: Sequence[int], omp_threads: int | None = None) -> bool:
    """Pin the current process to the specified CPU cores and cap BLAS/PyTorch threads."""
    if omp_threads is not None:
        os.environ["OMP_NUM_THREADS"] = str(omp_threads)
        os.environ["MKL_NUM_THREADS"] = str(omp_threads)
        torch.set_num_threads(omp_threads)

    if not cores:
        return False

    try:
        if hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(0, set(cores))
        else:
            psutil.Process().cpu_affinity(list(cores))
        return True
    except (AttributeError, NotImplementedError, PermissionError, OSError, ValueError) as exc:
        logger.warning("Failed to apply CPU affinity to cores %s: %s", list(cores), exc)
        return False


def apply_trainer_affinity(
    config: CoreAffinityConfig,
    available_cores: Sequence[int] | None = None,
) -> tuple[CorePartition, bool]:
    """Partition cores and apply CPU affinity + thread budget to the trainer process."""
    partition = partition_cpu_cores(config, available_cores=available_cores)
    applied = apply_process_affinity(partition.trainer_cores, omp_threads=config.trainer_threads)
    return partition, applied


@dataclass(frozen=True, slots=True)
class WorkerAffinityInitializer:
    """Top-level picklable worker_init_fn compatible with Windows 'spawn' multiprocessing."""

    worker_cores: tuple[int, ...]
    omp_threads_per_worker: int = 1

    def __call__(self, worker_id: int) -> None:
        if self.worker_cores:
            assigned_core = self.worker_cores[worker_id % len(self.worker_cores)]
            apply_process_affinity((assigned_core,), omp_threads=self.omp_threads_per_worker)
        else:
            os.environ["OMP_NUM_THREADS"] = str(self.omp_threads_per_worker)
            os.environ["MKL_NUM_THREADS"] = str(self.omp_threads_per_worker)
            torch.set_num_threads(self.omp_threads_per_worker)


def build_isolated_dataloader(
    dataset: Dataset[Any],
    *,
    batch_size: int,
    affinity_config: CoreAffinityConfig,
    device_info: DeviceInfo | None = None,
    shuffle: bool = True,
    drop_last: bool = False,
) -> DataLoader[Any]:
    """Build a PyTorch DataLoader with worker core pinning and device-aware pin_memory."""
    partition = partition_cpu_cores(affinity_config)
    pin_memory = (
        device_info.supports_pin_memory
        if affinity_config.pin_memory is None and device_info is not None
        else bool(affinity_config.pin_memory)
    )

    if affinity_config.num_workers == 0:
        return DataLoader(
            dataset,
            batch_size=batch_size,
            shuffle=shuffle,
            num_workers=0,
            pin_memory=pin_memory,
            drop_last=drop_last,
        )

    worker_init = WorkerAffinityInitializer(
        worker_cores=partition.worker_cores,
        omp_threads_per_worker=affinity_config.omp_threads_per_worker,
    )
    return DataLoader(
        dataset,
        batch_size=batch_size,
        shuffle=shuffle,
        num_workers=affinity_config.num_workers,
        pin_memory=pin_memory,
        drop_last=drop_last,
        worker_init_fn=worker_init,
        prefetch_factor=affinity_config.prefetch_factor,
        persistent_workers=affinity_config.persistent_workers,
    )
