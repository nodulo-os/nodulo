"""Plumber-inspired input pipeline telemetry and GPU/CPU compute profiler."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from ml_nodulo.affinity.device import (
    DeviceInfo,
    current_memory_stats,
    reset_peak_vram,
    synchronize_device,
)


@dataclass(frozen=True, slots=True)
class ProfileReport:
    """Aggregated timing, bottleneck, and memory telemetry across training steps."""

    device_backend: str
    device_name: str
    total_steps: int
    total_samples: int
    total_wall_time_s: float
    total_data_wait_s: float
    total_compute_s: float
    data_wait_ratio: float
    throughput_samples_per_s: float
    peak_rss_mb: float
    peak_vram_mb: float | None
    input_bottleneck_detected: bool


class PipelineProfiler:
    """Measures data-loading wait ratio, compute throughput, and peak memory."""

    def __init__(
        self,
        device_info: DeviceInfo | None = None,
        bottleneck_threshold: float = 0.30,
        sync_device: bool = True,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if not (0.0 <= bottleneck_threshold <= 1.0):
            raise ValueError(
                f"bottleneck_threshold must be in [0.0, 1.0], got {bottleneck_threshold}."
            )
        self.device_info = device_info
        self.bottleneck_threshold = bottleneck_threshold
        self.sync_device = sync_device
        self._clock = clock
        self.reset()

    def reset(self) -> None:
        """Reset accumulated counters and peak VRAM statistics."""
        self._total_steps = 0
        self._total_samples = 0
        self._total_data_wait_s = 0.0
        self._total_compute_s = 0.0
        self._peak_rss_mb = 0.0
        self._peak_vram_mb: float | None = None
        if self.device_info is not None:
            reset_peak_vram(self.device_info)

    def _update_memory_peaks(self) -> None:
        rss_mb, vram_mb = current_memory_stats(self.device_info)
        if rss_mb > self._peak_rss_mb:
            self._peak_rss_mb = rss_mb
        if vram_mb is not None:
            if self._peak_vram_mb is None or vram_mb > self._peak_vram_mb:
                self._peak_vram_mb = vram_mb

    @contextmanager
    def measure_data_wait(self) -> Iterator[None]:
        """Context manager timing host data loading / batch fetch latency."""
        start = self._clock()
        try:
            yield
        finally:
            elapsed = max(0.0, self._clock() - start)
            self._total_data_wait_s += elapsed

    @contextmanager
    def measure_compute(self, batch_size: int) -> Iterator[None]:
        """Context manager timing forward/backward/step compute with optional device sync."""
        if batch_size < 0:
            raise ValueError(f"batch_size must be >= 0, got {batch_size}.")
        if self.sync_device and self.device_info is not None:
            synchronize_device(self.device_info)
        start = self._clock()
        try:
            yield
        finally:
            if self.sync_device and self.device_info is not None:
                synchronize_device(self.device_info)
            elapsed = max(0.0, self._clock() - start)
            self._total_compute_s += elapsed
            self._total_steps += 1
            self._total_samples += batch_size
            self._update_memory_peaks()

    def summarize(self) -> ProfileReport:
        """Return an immutable ProfileReport summarizing measured steps."""
        self._update_memory_peaks()
        total_wall = self._total_data_wait_s + self._total_compute_s
        data_wait_ratio = (self._total_data_wait_s / total_wall) if total_wall > 0.0 else 0.0
        throughput = (self._total_samples / total_wall) if total_wall > 0.0 else 0.0
        backend = self.device_info.backend if self.device_info is not None else "unknown"
        name = self.device_info.name if self.device_info is not None else "unknown"

        return ProfileReport(
            device_backend=backend,
            device_name=name,
            total_steps=self._total_steps,
            total_samples=self._total_samples,
            total_wall_time_s=total_wall,
            total_data_wait_s=self._total_data_wait_s,
            total_compute_s=self._total_compute_s,
            data_wait_ratio=data_wait_ratio,
            throughput_samples_per_s=throughput,
            peak_rss_mb=self._peak_rss_mb,
            peak_vram_mb=self._peak_vram_mb,
            input_bottleneck_detected=data_wait_ratio > self.bottleneck_threshold,
        )
