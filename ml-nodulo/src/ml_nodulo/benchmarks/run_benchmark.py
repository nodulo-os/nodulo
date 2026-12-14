"""4-way comparative ablation benchmark for Issue #2 lightweight training pipeline."""

from __future__ import annotations

import argparse
import copy
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import torch

from ml_nodulo.affinity import CoreAffinityConfig
from ml_nodulo.core_isolation import CoreIsolationConfig, LightweightTransformerBackbone
from ml_nodulo.probabilistic import InfoBatchConfig, RelevanceGateConfig
from ml_nodulo.routing import SparseRouterConfig
from ml_nodulo.training import (
    LightweightTrainingPipeline,
    TrainingConfig,
    make_synthetic_multidomain_dataset,
)


@dataclass(frozen=True, slots=True)
class BenchmarkEntry:
    """Benchmark metrics for one ablation scenario."""

    scenario: str
    device_backend: str
    trainable_params: int
    total_params: int
    trainable_ratio: float
    wall_time_s: float
    avg_epoch_time_s: float
    throughput_samples_per_s: float
    data_wait_ratio: float
    peak_rss_mb: float
    peak_vram_mb: float | None
    avg_pruned_fraction: float
    avg_routing_entropy: float | None
    final_train_loss: float
    final_val_loss: float | None
    final_val_accuracy: float | None


def format_markdown_table(entries: list[BenchmarkEntry]) -> str:
    """Format benchmark entries as a GitHub-flavored Markdown comparison table."""
    headers = [
        "| Scenario | Device | Trainable / Total (%) | Wall (s) | Epoch (s) | "
        "Throughput (samples/s) | DataWait | Peak RSS (MiB) | Pruned | Val Loss | Val Acc |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    rows: list[str] = []
    for e in entries:
        val_loss = f"{e.final_val_loss:.4f}" if e.final_val_loss is not None else "n/a"
        val_acc = (
            f"{e.final_val_accuracy * 100:.1f}%" if e.final_val_accuracy is not None else "n/a"
        )
        rows.append(
            f"| {e.scenario} | {e.device_backend} | "
            f"{e.trainable_params}/{e.total_params} ({e.trainable_ratio * 100:.1f}%) | "
            f"{e.wall_time_s:.3f} | {e.avg_epoch_time_s:.3f} | "
            f"{e.throughput_samples_per_s:.1f} | {e.data_wait_ratio * 100:.1f}% | "
            f"{e.peak_rss_mb:.1f} | {e.avg_pruned_fraction * 100:.1f}% | "
            f"{val_loss} | {val_acc} |"
        )
    return "\n".join(headers + rows)


def run_ablation_benchmark(
    *,
    quick: bool = False,
    preferred_device: str = "auto",
    workers: int = 0,
    seed: int = 42,
    output_dir: Path | None = None,
) -> list[BenchmarkEntry]:
    """Run 4 comparative training scenarios and optionally persist JSON/Markdown reports."""
    num_samples = 256 if quick else 1024
    epochs = 4 if quick else 8
    batch_size = 32
    input_dim = 32
    num_classes = 4

    train_ds, val_ds = make_synthetic_multidomain_dataset(
        num_samples=num_samples,
        input_dim=input_dim,
        num_classes=num_classes,
        num_domains=4,
        noise_fraction=0.15,
        seed=seed,
    )

    torch.manual_seed(seed)
    base_model = LightweightTransformerBackbone(
        input_dim=input_dim,
        d_model=64,
        num_heads=4,
        num_layers=2,
        num_classes=num_classes,
    )

    scenarios: list[tuple[str, TrainingConfig, CoreIsolationConfig]] = [
        (
            "baseline_full",
            TrainingConfig(
                epochs=epochs,
                batch_size=batch_size,
                preferred_device=preferred_device,
                use_core_isolation=False,
                use_probabilistic_preprocessing=False,
                use_sparse_routing=False,
                use_hardware_affinity=False,
                seed=seed,
            ),
            CoreIsolationConfig(adapter_type="lora", num_experts=1),
        ),
        (
            "frozen_lora",
            TrainingConfig(
                epochs=epochs,
                batch_size=batch_size,
                preferred_device=preferred_device,
                use_core_isolation=True,
                use_probabilistic_preprocessing=False,
                use_sparse_routing=False,
                use_hardware_affinity=False,
                seed=seed,
            ),
            CoreIsolationConfig(
                adapter_type="lora",
                rank=4,
                alpha=8.0,
                dropout=0.0,
                num_experts=1,
            ),
        ),
        (
            "frozen_lora_prob",
            TrainingConfig(
                epochs=epochs,
                batch_size=batch_size,
                preferred_device=preferred_device,
                use_core_isolation=True,
                use_probabilistic_preprocessing=True,
                use_sparse_routing=False,
                use_hardware_affinity=False,
                seed=seed,
            ),
            CoreIsolationConfig(
                adapter_type="lora",
                rank=4,
                alpha=8.0,
                dropout=0.0,
                num_experts=1,
            ),
        ),
        (
            "full_pipeline",
            TrainingConfig(
                epochs=epochs,
                batch_size=batch_size,
                preferred_device=preferred_device,
                use_core_isolation=True,
                use_probabilistic_preprocessing=True,
                use_sparse_routing=True,
                use_hardware_affinity=True,
                seed=seed,
            ),
            CoreIsolationConfig(
                adapter_type="hydra_lora",
                rank=4,
                alpha=8.0,
                dropout=0.0,
                num_experts=4,
            ),
        ),
    ]

    entries: list[BenchmarkEntry] = []
    for name, train_cfg, iso_cfg in scenarios:
        pipeline = LightweightTrainingPipeline(
            model=copy.deepcopy(base_model),
            training_config=train_cfg,
            isolation_config=iso_cfg,
            affinity_config=CoreAffinityConfig(num_workers=workers),
            relevance_config=RelevanceGateConfig(input_dim=input_dim, hidden_dim=32, mc_samples=2),
            pruner_config=InfoBatchConfig(dataset_size=len(train_ds), prune_ratio=0.5),
            router_config=SparseRouterConfig(
                input_dim=input_dim,
                num_experts=iso_cfg.num_experts,
                top_k=1,
            ),
        )
        res = pipeline.fit(train_ds, val_ds)
        avg_pruned = sum(e.avg_pruned_fraction for e in res.epochs) / len(res.epochs)
        entropies = [e.avg_routing_entropy for e in res.epochs if e.avg_routing_entropy is not None]
        avg_entropy = (sum(entropies) / len(entropies)) if entropies else None

        entries.append(
            BenchmarkEntry(
                scenario=name,
                device_backend=res.device_backend,
                trainable_params=res.parameter_summary.trainable_params,
                total_params=res.parameter_summary.total_params,
                trainable_ratio=res.parameter_summary.trainable_ratio,
                wall_time_s=res.total_wall_time_s,
                avg_epoch_time_s=res.total_wall_time_s / len(res.epochs),
                throughput_samples_per_s=res.profile_report.throughput_samples_per_s,
                data_wait_ratio=res.profile_report.data_wait_ratio,
                peak_rss_mb=res.profile_report.peak_rss_mb,
                peak_vram_mb=res.profile_report.peak_vram_mb,
                avg_pruned_fraction=avg_pruned,
                avg_routing_entropy=avg_entropy,
                final_train_loss=res.final_train_loss,
                final_val_loss=res.final_val_loss,
                final_val_accuracy=res.final_val_accuracy,
            )
        )

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "benchmark_report.json").write_text(
            json.dumps([asdict(entry) for entry in entries], indent=2),
            encoding="utf-8",
        )
        (output_dir / "benchmark_report.md").write_text(
            format_markdown_table(entries) + "\n",
            encoding="utf-8",
        )

    return entries


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running the NÓDULO ablation benchmark."""
    parser = argparse.ArgumentParser(description="NÓDULO Issue #2 ablation benchmark")
    parser.add_argument("--quick", action="store_true", help="Run compact fast benchmark")
    parser.add_argument(
        "--device", default="auto", help="Preferred device backend (auto/cpu/cuda/rocm/directml)"
    )
    parser.add_argument("--workers", type=int, default=0, help="DataLoader worker processes")
    parser.add_argument("--seed", type=int, default=42, help="Random seed")
    parser.add_argument(
        "--output-dir", type=Path, default=None, help="Directory for JSON/MD reports"
    )
    args = parser.parse_args(argv)

    entries = run_ablation_benchmark(
        quick=args.quick,
        preferred_device=args.device,
        workers=args.workers,
        seed=args.seed,
        output_dir=args.output_dir,
    )
    print(format_markdown_table(entries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
