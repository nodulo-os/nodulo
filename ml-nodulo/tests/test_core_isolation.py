"""Unit tests for ml_nodulo.core_isolation (TDD specification for Feat 1)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import torch
from torch import nn

from ml_nodulo.core_isolation import (
    BackboneIsolator,
    CoreIsolationConfig,
    HydraLoRALinear,
    LightweightTransformerBackbone,
    LoRALinear,
)


class _MockHFStyleLLM(nn.Module):
    """Minimal HuggingFace/Qwen/Llama-like block naming for targeting tests."""

    def __init__(self, hidden_size: int = 32, intermediate_size: int = 64) -> None:
        super().__init__()
        self.q_proj = nn.Linear(hidden_size, hidden_size, bias=False)
        self.k_proj = nn.Linear(hidden_size, hidden_size, bias=False)
        self.v_proj = nn.Linear(hidden_size, hidden_size, bias=False)
        self.o_proj = nn.Linear(hidden_size, hidden_size, bias=False)
        self.up_proj = nn.Linear(hidden_size, intermediate_size, bias=False)
        self.down_proj = nn.Linear(intermediate_size, hidden_size, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        attn = self.o_proj(self.q_proj(x) + self.k_proj(x) + self.v_proj(x))
        return self.down_proj(torch.relu(self.up_proj(attn)))


def test_config_validation_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="rank"):
        CoreIsolationConfig(rank=0)

    with pytest.raises(ValueError, match="alpha"):
        CoreIsolationConfig(alpha=0.0)

    with pytest.raises(ValueError, match="dropout"):
        CoreIsolationConfig(dropout=-0.1)

    with pytest.raises(ValueError, match="dropout"):
        CoreIsolationConfig(dropout=1.0)

    with pytest.raises(ValueError, match="num_experts"):
        CoreIsolationConfig(num_experts=0)

    with pytest.raises(ValueError, match="target_modules"):
        CoreIsolationConfig(target_modules=())

    with pytest.raises(ValueError, match="num_experts"):
        CoreIsolationConfig(adapter_type="lora", num_experts=2)


def test_isolate_freezes_backbone_and_injects_lora() -> None:
    model = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=1,
        num_classes=4,
    )
    config = CoreIsolationConfig(
        adapter_type="lora",
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=1,
        target_modules=("q_proj", "v_proj", "fc1", "fc2"),
    )

    isolated = BackboneIsolator.isolate(model, config)

    assert any(isinstance(m, LoRALinear) for m in isolated.modules())
    BackboneIsolator.assert_backbone_frozen(isolated)

    # Mutating a frozen backbone weight to trainable must be caught immediately.
    for module in isolated.modules():
        if isinstance(module, LoRALinear):
            module.base_layer.weight.requires_grad_(True)
            break

    with pytest.raises(RuntimeError, match="frozen"):
        BackboneIsolator.assert_backbone_frozen(isolated)


@pytest.mark.parametrize("adapter_type,num_experts", [("lora", 1), ("hydra_lora", 4)])
def test_identity_initialization_matches_base_output(
    adapter_type: str,
    num_experts: int,
) -> None:
    torch.manual_seed(42)
    base_model = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=2,
        num_classes=4,
    )
    base_model.eval()
    isolated_model = copy.deepcopy(base_model)

    config = CoreIsolationConfig(
        adapter_type=adapter_type,  # type: ignore[arg-type]
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=num_experts,
        target_modules=("q_proj", "v_proj", "fc1", "fc2"),
    )
    BackboneIsolator.isolate(isolated_model, config)
    isolated_model.eval()

    x_2d = torch.randn(5, 16)
    x_3d = torch.randn(3, 6, 16)

    with torch.no_grad():
        assert torch.allclose(base_model(x_2d), isolated_model(x_2d), atol=1e-6)
        assert torch.allclose(base_model(x_3d), isolated_model(x_3d), atol=1e-6)


def test_backward_updates_only_adapter_weights() -> None:
    torch.manual_seed(7)
    model = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=1,
        num_classes=4,
    )
    config = CoreIsolationConfig(
        adapter_type="lora",
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=1,
        target_modules=("q_proj", "v_proj", "fc1", "fc2"),
    )
    BackboneIsolator.isolate(model, config)

    frozen_before = {
        name: param.detach().clone()
        for name, param in model.named_parameters()
        if not param.requires_grad
    }
    trainable_params = BackboneIsolator.trainable_parameters(model)
    trainable_before = [param.detach().clone() for param in trainable_params]

    optimizer = torch.optim.AdamW(trainable_params, lr=1e-2)
    x = torch.randn(8, 16)
    targets = torch.randint(0, 4, (8,))

    for _ in range(2):
        optimizer.zero_grad()
        loss = nn.functional.cross_entropy(model(x), targets)
        loss.backward()
        optimizer.step()

    for name, param in model.named_parameters():
        if not param.requires_grad:
            assert param.grad is None
            assert torch.equal(param.detach(), frozen_before[name])

    assert any(
        not torch.equal(param.detach(), before)
        for param, before in zip(trainable_params, trainable_before, strict=True)
    )


def test_hydra_lora_selective_expert_routing_isolates_gradients() -> None:
    torch.manual_seed(11)
    model = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=1,
        num_classes=4,
    )
    config = CoreIsolationConfig(
        adapter_type="hydra_lora",
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=4,
        target_modules=("q_proj", "v_proj", "fc1", "fc2"),
    )
    BackboneIsolator.isolate(model, config)

    x = torch.randn(4, 5, 16)
    routing = torch.zeros(4, 4)
    routing[:, 2] = 1.0  # One-hot routing exclusively to expert index 2

    with BackboneIsolator.routing_context(model, routing):
        logits = model(x)
        loss = logits.pow(2).mean()
        loss.backward()

    hydra_layers = [m for m in model.modules() if isinstance(m, HydraLoRALinear)]
    assert hydra_layers

    for layer in hydra_layers:
        assert layer.lora_b[2].grad is not None
        assert layer.lora_b[2].grad.abs().sum().item() > 0.0
        for inactive_idx in (0, 1, 3):
            assert layer.lora_b[inactive_idx].grad is None
        assert layer._routing_weights is None


def test_hf_style_llm_module_targeting_and_fail_fast() -> None:
    model = _MockHFStyleLLM(hidden_size=32, intermediate_size=64)
    config = CoreIsolationConfig(
        adapter_type="hydra_lora",
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=2,
        target_modules=("q_proj", "v_proj", "up_proj", "down_proj"),
    )
    BackboneIsolator.isolate(model, config)

    assert isinstance(model.q_proj, HydraLoRALinear)
    assert isinstance(model.v_proj, HydraLoRALinear)
    assert isinstance(model.up_proj, HydraLoRALinear)
    assert isinstance(model.down_proj, HydraLoRALinear)
    assert isinstance(model.k_proj, nn.Linear)
    assert isinstance(model.o_proj, nn.Linear)

    bad_model = _MockHFStyleLLM()
    bad_config = CoreIsolationConfig(
        adapter_type="lora",
        rank=4,
        num_experts=1,
        target_modules=("nonexistent_proj",),
    )
    with pytest.raises(ValueError, match="target_modules"):
        BackboneIsolator.isolate(bad_model, bad_config)


def test_adapter_checkpoint_save_and_load_roundtrip(tmp_path: Path) -> None:
    torch.manual_seed(99)
    base = LightweightTransformerBackbone(
        input_dim=16,
        d_model=32,
        num_heads=4,
        num_layers=1,
        num_classes=4,
    )
    config = CoreIsolationConfig(
        adapter_type="hydra_lora",
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=3,
        target_modules=("q_proj", "v_proj", "fc1", "fc2"),
    )

    model_a = BackboneIsolator.isolate(copy.deepcopy(base), config)
    optimizer = torch.optim.SGD(BackboneIsolator.trainable_parameters(model_a), lr=0.1)
    x = torch.randn(6, 16)
    targets = torch.randint(0, 4, (6,))
    for _ in range(3):
        optimizer.zero_grad()
        nn.functional.cross_entropy(model_a(x), targets).backward()
        optimizer.step()

    ckpt_path = tmp_path / "adapters.pt"
    BackboneIsolator.save_adapters(model_a, ckpt_path)

    raw_ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=True)
    assert "adapters" in raw_ckpt
    assert "metadata" in raw_ckpt
    assert all("base_layer" not in key for key in raw_ckpt["adapters"])

    model_b = BackboneIsolator.isolate(copy.deepcopy(base), config)
    BackboneIsolator.load_adapters(model_b, ckpt_path)

    model_a.eval()
    model_b.eval()
    probe = torch.randn(4, 16)
    with torch.no_grad():
        assert torch.allclose(model_a(probe), model_b(probe), atol=1e-6)


def test_trainable_parameter_summary_counts() -> None:
    model = LightweightTransformerBackbone(
        input_dim=32,
        d_model=64,
        num_heads=4,
        num_layers=2,
        num_classes=8,
    )
    config = CoreIsolationConfig(
        adapter_type="lora",
        rank=4,
        alpha=8.0,
        dropout=0.0,
        num_experts=1,
        target_modules=("q_proj", "v_proj", "fc1", "fc2"),
    )
    BackboneIsolator.isolate(model, config)

    summary = BackboneIsolator.trainable_parameter_summary(model)
    assert summary.total_params == summary.trainable_params + summary.frozen_params
    assert 0.0 < summary.trainable_ratio < 0.5
    assert summary.adapter_modules_count == 8  # 4 target modules x 2 layers
