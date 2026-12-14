"""Unit tests for ml_nodulo.probabilistic (TDD specification for Feat 3)."""

from __future__ import annotations

import pytest
import torch

from ml_nodulo.probabilistic import (
    InfoBatchConfig,
    ProbabilisticRelevanceGate,
    RelevanceGateConfig,
    UnbiasedDynamicPruner,
)


def test_relevance_gate_config_validation() -> None:
    with pytest.raises(ValueError, match="input_dim"):
        RelevanceGateConfig(input_dim=0)

    with pytest.raises(ValueError, match="hidden_dim"):
        RelevanceGateConfig(input_dim=16, hidden_dim=0)

    with pytest.raises(ValueError, match="num_bins"):
        RelevanceGateConfig(input_dim=16, num_bins=1)

    with pytest.raises(ValueError, match="mc_samples"):
        RelevanceGateConfig(input_dim=16, mc_samples=0)

    with pytest.raises(ValueError, match="dropout"):
        RelevanceGateConfig(input_dim=16, dropout=1.0)

    with pytest.raises(ValueError, match="min_keep_ratio"):
        RelevanceGateConfig(input_dim=16, min_keep_ratio=0.0)


def test_relevance_gate_outputs_shapes_bounds_and_non_empty_mask() -> None:
    torch.manual_seed(7)
    cfg = RelevanceGateConfig(
        input_dim=16,
        hidden_dim=32,
        num_bins=4,
        dropout=0.2,
        mc_samples=4,
        relevance_threshold=0.99,  # Force fallback to min_keep_ratio
        min_keep_ratio=0.25,
    )
    gate = ProbabilisticRelevanceGate(cfg)

    x_2d = torch.randn(8, 16)
    out_2d = gate(x_2d)
    assert out_2d.scores.shape == (8,)
    assert out_2d.keep_mask.shape == (8,)
    assert out_2d.sample_weights.shape == (8,)
    assert out_2d.predictive_entropy.shape == (8,)
    assert out_2d.epistemic_mi.shape == (8,)
    assert out_2d.normalized_features.shape == x_2d.shape
    assert torch.all((out_2d.scores >= 0.0) & (out_2d.scores <= 1.0))
    assert torch.all(out_2d.predictive_entropy >= 0.0)
    assert torch.all(out_2d.epistemic_mi >= -1e-6)
    assert out_2d.keep_mask.any()
    assert int(out_2d.keep_mask.sum().item()) >= 2

    x_3d = torch.randn(4, 5, 16)
    out_3d = gate(x_3d)
    assert out_3d.scores.shape == (4,)
    assert out_3d.normalized_features.shape == x_3d.shape
    assert out_3d.keep_mask.any()


def test_infobatch_pruner_config_validation() -> None:
    with pytest.raises(ValueError, match="dataset_size"):
        InfoBatchConfig(dataset_size=0)

    with pytest.raises(ValueError, match="prune_ratio"):
        InfoBatchConfig(dataset_size=100, prune_ratio=1.0)

    with pytest.raises(ValueError, match="prune_ratio"):
        InfoBatchConfig(dataset_size=100, prune_ratio=-0.1)

    with pytest.raises(ValueError, match="anneal_delta"):
        InfoBatchConfig(dataset_size=100, anneal_delta=0.0)

    with pytest.raises(ValueError, match="min_keep_samples"):
        InfoBatchConfig(dataset_size=100, min_keep_samples=0)


def test_infobatch_unbiased_gradient_expectation_property() -> None:
    num_samples = 500
    pruner = UnbiasedDynamicPruner(
        InfoBatchConfig(
            dataset_size=num_samples,
            prune_ratio=0.5,
            anneal_delta=0.875,
            min_keep_samples=1,
        )
    )
    all_indices = torch.arange(num_samples, dtype=torch.long)
    # 250 easy samples (score 0.2 < mean) and 250 hard samples (score 1.8 >= mean)
    losses = torch.cat([torch.full((250,), 0.2), torch.full((250,), 1.8)])
    pruner.update_scores(all_indices, losses)

    torch.manual_seed(42)
    sample_grads = torch.randn(num_samples, 8) + 0.5
    expected_full_grad = sample_grads.sum(dim=0)

    gen = torch.Generator().manual_seed(123)
    num_trials = 1000
    accum_grad = torch.zeros(8)
    kept_fractions: list[float] = []

    for _ in range(num_trials):
        kept_idx, weights = pruner.prune_indices(
            all_indices,
            epoch=0,
            total_epochs=10,
            generator=gen,
        )
        kept_fractions.append(len(kept_idx) / num_samples)
        trial_grad = (sample_grads[kept_idx] * weights.unsqueeze(-1)).sum(dim=0)
        accum_grad += trial_grad

    avg_rescaled_grad = accum_grad / num_trials
    avg_kept_fraction = sum(kept_fractions) / len(kept_fractions)

    assert avg_kept_fraction < 0.85
    assert torch.allclose(avg_rescaled_grad, expected_full_grad, rtol=0.05, atol=1e-2)


def test_infobatch_annealing_disables_pruning_at_end() -> None:
    pruner = UnbiasedDynamicPruner(
        InfoBatchConfig(dataset_size=40, prune_ratio=0.5, anneal_delta=0.8)
    )
    indices = torch.arange(40, dtype=torch.long)
    pruner.update_scores(indices, torch.linspace(0.1, 2.0, 40))

    assert pruner.should_prune_epoch(epoch=0, total_epochs=10) is True
    assert pruner.should_prune_epoch(epoch=7, total_epochs=10) is True
    assert pruner.should_prune_epoch(epoch=8, total_epochs=10) is False
    assert pruner.should_prune_epoch(epoch=9, total_epochs=10) is False

    kept_idx, weights = pruner.prune_indices(indices, epoch=8, total_epochs=10)
    assert torch.equal(kept_idx, indices)
    assert torch.allclose(weights, torch.ones_like(weights))


def test_infobatch_apply_to_batch_updates_scores_and_preserves_grad() -> None:
    pruner = UnbiasedDynamicPruner(
        InfoBatchConfig(dataset_size=32, prune_ratio=0.5, anneal_delta=0.875)
    )
    sample_indices = torch.tensor([0, 3, 5, 7, 11, 13, 17, 19], dtype=torch.long)

    # Seed low and high scores across batch
    w = torch.randn(8, requires_grad=True)
    raw_losses = (w - torch.tensor([0.1, 0.1, 0.1, 0.1, 2.0, 2.0, 2.0, 2.0])).pow(2)
    gen = torch.Generator().manual_seed(99)

    pruned = pruner.apply_to_batch(
        sample_indices,
        raw_losses,
        epoch=0,
        total_epochs=10,
        generator=gen,
    )

    assert pruned.kept_indices.numel() >= 1
    assert pruned.kept_mask.dtype == torch.bool
    assert pruned.sample_weights.shape[0] == pruned.kept_indices.numel()
    assert 0.0 <= pruned.pruned_fraction < 1.0
    assert torch.isfinite(pruned.rescaled_loss)
    assert torch.allclose(pruner.scores[sample_indices], raw_losses.detach())

    pruned.rescaled_loss.backward()
    assert w.grad is not None
