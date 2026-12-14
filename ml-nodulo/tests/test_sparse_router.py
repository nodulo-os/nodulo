"""Unit tests for ml_nodulo.routing (TDD specification for Feat 3)."""

from __future__ import annotations

import pytest
import torch
from torch import nn

from ml_nodulo.core_isolation import (
    BackboneIsolator,
    CoreIsolationConfig,
    HydraLoRALinear,
    LightweightTransformerBackbone,
)
from ml_nodulo.routing import BayesianSparseRouter, SparseRouterConfig


def test_sparse_router_config_validation() -> None:
    with pytest.raises(ValueError, match="input_dim"):
        SparseRouterConfig(input_dim=0)

    with pytest.raises(ValueError, match="num_experts"):
        SparseRouterConfig(input_dim=16, num_experts=0)

    with pytest.raises(ValueError, match="top_k"):
        SparseRouterConfig(input_dim=16, num_experts=4, top_k=0)

    with pytest.raises(ValueError, match="top_k"):
        SparseRouterConfig(input_dim=16, num_experts=4, top_k=5)

    with pytest.raises(ValueError, match="aux_loss_weight"):
        SparseRouterConfig(input_dim=16, aux_loss_weight=-0.01)

    with pytest.raises(ValueError, match="temperature"):
        SparseRouterConfig(input_dim=16, temperature=0.0)


@pytest.mark.parametrize("top_k", [1, 2])
def test_sparse_router_top_k_sparsity_and_normalization(top_k: int) -> None:
    torch.manual_seed(15)
    router = BayesianSparseRouter(
        SparseRouterConfig(
            input_dim=16,
            num_experts=4,
            top_k=top_k,
            aux_loss_weight=0.05,
            noisy_gating=True,
        )
    )

    for x in (torch.randn(10, 16), torch.randn(6, 5, 16)):
        out = router(x)
        assert out.expert_weights.shape == (x.shape[0], 4)
        assert out.top_k_indices.shape == (x.shape[0], top_k)
        assert torch.all(out.expert_weights >= 0.0)
        assert torch.allclose(
            out.expert_weights.sum(dim=-1),
            torch.ones(x.shape[0]),
            atol=1e-6,
        )
        non_zero_per_sample = (out.expert_weights > 0.0).sum(dim=-1)
        assert torch.all(non_zero_per_sample <= top_k)
        assert torch.all(non_zero_per_sample >= 1)


def test_switch_load_balancing_loss_penalizes_collapse() -> None:
    router = BayesianSparseRouter(
        SparseRouterConfig(
            input_dim=16,
            num_experts=4,
            top_k=1,
            aux_loss_weight=0.1,
            noisy_gating=False,
        )
    )

    # Collapsed logits: every sample routes strongly to expert 0
    collapsed_logits = torch.tensor(
        [[10.0, -5.0, -5.0, -5.0]] * 8,
        dtype=torch.float32,
    )
    collapsed = router.route_from_logits(collapsed_logits)

    # Balanced logits: 2 samples clearly prefer each of the 4 experts
    balanced_logits = torch.tensor(
        [
            [10.0, -5.0, -5.0, -5.0],
            [10.0, -5.0, -5.0, -5.0],
            [-5.0, 10.0, -5.0, -5.0],
            [-5.0, 10.0, -5.0, -5.0],
            [-5.0, -5.0, 10.0, -5.0],
            [-5.0, -5.0, 10.0, -5.0],
            [-5.0, -5.0, -5.0, 10.0],
            [-5.0, -5.0, -5.0, 10.0],
        ],
        dtype=torch.float32,
    )
    balanced = router.route_from_logits(balanced_logits)

    assert collapsed.aux_loss > balanced.aux_loss * 2.0
    assert collapsed.routing_entropy < 0.05
    assert balanced.routing_entropy > 0.95


def test_router_integrates_with_hydra_lora_routing_context() -> None:
    torch.manual_seed(21)
    model = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=1,
        num_classes=4,
    )
    BackboneIsolator.isolate(
        model,
        CoreIsolationConfig(
            adapter_type="hydra_lora",
            rank=4,
            alpha=8.0,
            dropout=0.0,
            num_experts=4,
            target_modules=("q_proj", "v_proj", "fc1", "fc2"),
        ),
    )
    router = BayesianSparseRouter(
        SparseRouterConfig(
            input_dim=16,
            num_experts=4,
            top_k=1,
            aux_loss_weight=0.05,
            noisy_gating=False,
        )
    )

    x = torch.randn(6, 16)
    targets = torch.randint(0, 4, (6,))
    routing_out = router(x)

    with BackboneIsolator.routing_context(model, routing_out.expert_weights):
        logits = model(x)
        loss = nn.functional.cross_entropy(logits, targets) + routing_out.aux_loss
        loss.backward()

    # Router gate received gradients
    assert router.gate.weight.grad is not None

    # Active HydraLoRA heads received gradients while frozen backbone did not
    hydra_layers = [m for m in model.modules() if isinstance(m, HydraLoRALinear)]
    assert hydra_layers
    active_experts = set(routing_out.top_k_indices.flatten().tolist())
    for layer in hydra_layers:
        assert any(layer.lora_b[idx].grad is not None for idx in active_experts)

    BackboneIsolator.assert_backbone_frozen(model)
    for name, param in model.named_parameters():
        if not param.requires_grad:
            assert param.grad is None, f"Frozen parameter '{name}' received a gradient."
