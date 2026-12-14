"""End-to-end tests for ml_nodulo.training and ml_nodulo.benchmarks (TDD spec for Feat 4)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from ml_nodulo.affinity import CoreAffinityConfig
from ml_nodulo.benchmarks import format_markdown_table, run_ablation_benchmark
from ml_nodulo.core_isolation import (
    BackboneIsolator,
    CoreIsolationConfig,
    LightweightTransformerBackbone,
)
from ml_nodulo.probabilistic import RelevanceGateConfig
from ml_nodulo.routing import SparseRouterConfig
from ml_nodulo.training import (
    LightweightTrainingPipeline,
    TrainingConfig,
    make_synthetic_multidomain_dataset,
)


def test_training_config_validation() -> None:
    with pytest.raises(ValueError, match="epochs"):
        TrainingConfig(epochs=0)

    with pytest.raises(ValueError, match="batch_size"):
        TrainingConfig(batch_size=0)

    with pytest.raises(ValueError, match="learning_rate"):
        TrainingConfig(learning_rate=0.0)

    with pytest.raises(ValueError, match="weight_decay"):
        TrainingConfig(weight_decay=-0.1)

    with pytest.raises(ValueError, match="grad_clip_norm"):
        TrainingConfig(grad_clip_norm=0.0)


def test_full_pipeline_trains_and_preserves_frozen_backbone(tmp_path: Path) -> None:
    train_ds, val_ds = make_synthetic_multidomain_dataset(
        num_samples=128,
        input_dim=16,
        num_classes=4,
        num_domains=4,
        noise_fraction=0.15,
        seed=42,
    )
    model = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=2,
        num_classes=4,
    )
    metrics_path = tmp_path / "metrics.jsonl"

    pipeline = LightweightTrainingPipeline(
        model=model,
        training_config=TrainingConfig(
            epochs=4,
            batch_size=32,
            learning_rate=1e-2,
            preferred_device="cpu",
            use_core_isolation=True,
            use_probabilistic_preprocessing=True,
            use_sparse_routing=True,
            use_hardware_affinity=True,
            seed=42,
            metrics_jsonl_path=metrics_path,
        ),
        isolation_config=CoreIsolationConfig(
            adapter_type="hydra_lora",
            rank=4,
            alpha=8.0,
            dropout=0.0,
            num_experts=4,
            target_modules=("q_proj", "v_proj", "fc1", "fc2"),
        ),
        affinity_config=CoreAffinityConfig(num_workers=0, trainer_threads=2),
        relevance_config=RelevanceGateConfig(input_dim=16, hidden_dim=16, mc_samples=2),
        router_config=SparseRouterConfig(input_dim=16, num_experts=4, top_k=1),
    )

    result = pipeline.fit(train_ds, val_ds)

    BackboneIsolator.assert_backbone_frozen(model)
    assert result.parameter_summary.trainable_ratio < 0.5
    assert len(result.epochs) == 4
    assert all(math.isfinite(ep.train_loss) for ep in result.epochs)
    assert all(ep.val_loss is not None and math.isfinite(ep.val_loss) for ep in result.epochs)
    assert result.final_val_accuracy is not None
    assert 0.0 <= result.final_val_accuracy <= 1.0
    assert result.profile_report.total_steps > 0
    assert result.profile_report.peak_rss_mb > 0.0

    assert metrics_path.exists()
    lines = [line for line in metrics_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 4
    for line in lines:
        parsed = json.loads(line)
        assert "epoch" in parsed and "train_loss" in parsed


def test_ablation_benchmark_generates_reports_and_reduces_trainable_params(
    tmp_path: Path,
) -> None:
    entries = run_ablation_benchmark(
        quick=True,
        preferred_device="cpu",
        workers=0,
        seed=42,
        output_dir=tmp_path,
    )

    by_name = {entry.scenario: entry for entry in entries}
    assert list(by_name.keys()) == [
        "baseline_full",
        "frozen_lora",
        "frozen_lora_prob",
        "full_pipeline",
    ]
    assert by_name["full_pipeline"].trainable_params < by_name["baseline_full"].trainable_params

    table = format_markdown_table(entries)
    for scenario in by_name:
        assert scenario in table
    assert "| Scenario |" in table

    json_path = tmp_path / "benchmark_report.json"
    md_path = tmp_path / "benchmark_report.md"
    assert json_path.exists()
    assert md_path.exists()
    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(loaded) == 4
