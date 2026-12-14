"""Unit tests for ml_nodulo.affinity (TDD specification for Feat 2)."""

from __future__ import annotations

import importlib
import os
import pickle
from types import SimpleNamespace

import pytest
import torch
from torch.utils.data import TensorDataset

from ml_nodulo.affinity import (
    CoreAffinityConfig,
    PipelineProfiler,
    WorkerAffinityInitializer,
    build_isolated_dataloader,
    partition_cpu_cores,
    resolve_device,
)


def test_resolve_device_auto_and_explicit_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    cpu_info = resolve_device("cpu")
    assert cpu_info.backend == "cpu"
    assert cpu_info.device == torch.device("cpu")
    assert cpu_info.supports_pin_memory is False
    assert cpu_info.supports_vram_telemetry is False

    auto_info = resolve_device("auto")
    assert auto_info.backend in {"cuda", "rocm", "directml", "mps", "xpu", "cpu"}

    with pytest.raises(ValueError, match="preferred"):
        resolve_device("tpu_unknown")

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    with pytest.raises(RuntimeError, match="cuda"):
        resolve_device("cuda")


def test_resolve_device_directml_and_rocm_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    # (a) Windows 11 AMD RX 7800 XT via mocked torch_directml module
    fake_dml = SimpleNamespace(
        is_available=lambda: True,
        device=lambda idx=0: torch.device("cpu"),
        device_name=lambda idx=0: "AMD Radeon RX 7800 XT",
    )
    orig_import = importlib.import_module

    def _mock_import(name: str, package: str | None = None):
        if name == "torch_directml":
            return fake_dml
        return orig_import(name, package)

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(importlib, "import_module", _mock_import)

    dml_info = resolve_device("directml")
    assert dml_info.backend == "directml"
    assert dml_info.name == "AMD Radeon RX 7800 XT"
    assert dml_info.supports_pin_memory is False
    assert dml_info.supports_vram_telemetry is False

    # (b) ROCm detection via HIP version + torch.cuda
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "get_device_name", lambda idx=0: "AMD Radeon RX 7800 XT")
    monkeypatch.setattr(torch.version, "hip", "6.2", raising=False)

    rocm_info = resolve_device("auto")
    assert rocm_info.backend == "rocm"
    assert rocm_info.name == "AMD Radeon RX 7800 XT"
    assert rocm_info.supports_pin_memory is True
    assert rocm_info.supports_vram_telemetry is True


def test_core_affinity_config_validation() -> None:
    with pytest.raises(ValueError, match="num_workers"):
        CoreAffinityConfig(num_workers=-1)

    with pytest.raises(ValueError, match="omp_threads_per_worker"):
        CoreAffinityConfig(omp_threads_per_worker=0)

    with pytest.raises(ValueError, match="trainer_threads"):
        CoreAffinityConfig(trainer_threads=0)

    with pytest.raises(ValueError, match="prefetch_factor"):
        CoreAffinityConfig(prefetch_factor=0)

    with pytest.raises(ValueError, match="disjoint"):
        CoreAffinityConfig(trainer_cores=(0, 1), worker_cores=(1, 2))


def test_partition_cpu_cores_disjoint_across_topologies() -> None:
    # 1-core topology: shared fallback allowed
    p1 = partition_cpu_cores(CoreAffinityConfig(num_workers=2), available_cores=[0])
    assert p1.trainer_cores == (0,)
    assert p1.worker_cores == (0,)
    assert p1.is_disjoint is False

    # 2-core topology with 2 workers: 1 trainer core, 1 worker core, disjoint
    p2 = partition_cpu_cores(CoreAffinityConfig(num_workers=2), available_cores=[0, 1])
    assert p2.trainer_cores == (0,)
    assert p2.worker_cores == (1,)
    assert p2.is_disjoint is True

    # 8-core topology with 4 workers
    p8 = partition_cpu_cores(CoreAffinityConfig(num_workers=4), available_cores=list(range(8)))
    assert len(p8.trainer_cores) >= 1
    assert len(p8.worker_cores) >= 1
    assert set(p8.trainer_cores).isdisjoint(set(p8.worker_cores))
    assert p8.is_disjoint is True

    # 16-core topology with 0 workers: trainer gets all cores
    p16 = partition_cpu_cores(CoreAffinityConfig(num_workers=0), available_cores=list(range(16)))
    assert p16.trainer_cores == tuple(range(16))
    assert p16.worker_cores == ()
    assert p16.is_disjoint is True

    # Out-of-range explicit core IDs fail fast
    with pytest.raises(ValueError, match="available"):
        partition_cpu_cores(
            CoreAffinityConfig(num_workers=1, trainer_cores=(99,)),
            available_cores=[0, 1, 2, 3],
        )


def test_worker_affinity_initializer_picklable_and_applies_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_fn = WorkerAffinityInitializer(
        worker_cores=(0, 1),
        omp_threads_per_worker=1,
    )
    restored = pickle.loads(pickle.dumps(init_fn))
    assert isinstance(restored, WorkerAffinityInitializer)

    prev_threads = torch.get_num_threads()
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    monkeypatch.delenv("MKL_NUM_THREADS", raising=False)
    try:
        restored(0)
        assert os.environ.get("OMP_NUM_THREADS") == "1"
        assert os.environ.get("MKL_NUM_THREADS") == "1"
        assert torch.get_num_threads() == 1
    finally:
        torch.set_num_threads(prev_threads)


def test_build_isolated_dataloader_single_and_multi_worker() -> None:
    dataset = TensorDataset(torch.randn(32, 8), torch.randint(0, 4, (32,)))
    cpu_info = resolve_device("cpu")

    # Single-process mode must gracefully ignore prefetch_factor / persistent_workers
    single_cfg = CoreAffinityConfig(
        num_workers=0,
        prefetch_factor=2,
        persistent_workers=True,
    )
    single_loader = build_isolated_dataloader(
        dataset,
        batch_size=8,
        affinity_config=single_cfg,
        device_info=cpu_info,
        shuffle=False,
    )
    assert single_loader.num_workers == 0
    assert sum(len(batch_x) for batch_x, _ in single_loader) == 32

    # Multi-worker mode using Windows 'spawn' must succeed with picklable worker_init_fn
    multi_cfg = CoreAffinityConfig(
        num_workers=2,
        prefetch_factor=2,
        persistent_workers=False,
    )
    multi_loader = build_isolated_dataloader(
        dataset,
        batch_size=8,
        affinity_config=multi_cfg,
        device_info=cpu_info,
        shuffle=False,
    )
    assert multi_loader.num_workers == 2
    assert isinstance(multi_loader.worker_init_fn, WorkerAffinityInitializer)
    assert sum(len(batch_x) for batch_x, _ in multi_loader) == 32


def test_pipeline_profiler_metrics_and_bottleneck_detection() -> None:
    # Deterministic clock sequence:
    # Step 1: wait [0.0 -> 0.5] (0.5s), compute [0.5 -> 1.0] (0.5s)
    # Step 2: wait [1.0 -> 1.5] (0.5s), compute [1.5 -> 2.0] (0.5s)
    # Total wait = 1.0s, total compute = 1.0s -> ratio = 0.50 > 0.30 (bottleneck!)
    ticks = iter([0.0, 0.5, 0.5, 1.0, 1.0, 1.5, 1.5, 2.0])
    cpu_info = resolve_device("cpu")
    profiler = PipelineProfiler(
        device_info=cpu_info,
        bottleneck_threshold=0.30,
        sync_device=False,
        clock=lambda: next(ticks),
    )

    for _ in range(2):
        with profiler.measure_data_wait():
            pass
        with profiler.measure_compute(batch_size=16):
            pass

    report_high = profiler.summarize()
    assert report_high.device_backend == "cpu"
    assert report_high.total_steps == 2
    assert report_high.total_samples == 32
    assert report_high.total_data_wait_s == pytest.approx(1.0)
    assert report_high.total_compute_s == pytest.approx(1.0)
    assert report_high.total_wall_time_s == pytest.approx(2.0)
    assert report_high.data_wait_ratio == pytest.approx(0.5)
    assert report_high.throughput_samples_per_s == pytest.approx(16.0)
    assert report_high.peak_rss_mb > 0.0
    assert report_high.peak_vram_mb is None
    assert report_high.input_bottleneck_detected is True

    # Low wait ratio: wait 0.1s, compute 0.9s -> ratio = 0.10 <= 0.30 (no bottleneck)
    ticks_low = iter([0.0, 0.1, 0.1, 1.0])
    profiler_low = PipelineProfiler(
        device_info=cpu_info,
        bottleneck_threshold=0.30,
        sync_device=False,
        clock=lambda: next(ticks_low),
    )
    with profiler_low.measure_data_wait():
        pass
    with profiler_low.measure_compute(batch_size=10):
        pass

    report_low = profiler_low.summarize()
    assert report_low.data_wait_ratio == pytest.approx(0.1)
    assert report_low.input_bottleneck_detected is False
