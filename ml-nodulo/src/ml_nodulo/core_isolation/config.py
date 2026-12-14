"""Configuration and summary dataclasses for core weight isolation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class CoreIsolationConfig:
    """Configuration for freezing a backbone and injecting lightweight adapters.

    Attributes:
        adapter_type: Adapter family to inject ("lora" or "hydra_lora").
        rank: Low-rank bottleneck dimension r > 0.
        alpha: LoRA scaling numerator alpha > 0.
        dropout: Dropout rate applied before the low-rank projection, in [0, 1).
        num_experts: Number of specialist B-heads (must be 1 for standard "lora").
        target_modules: Leaf or dotted module names of nn.Linear layers to adapt.
        freeze_backbone: Whether to freeze all non-adapter backbone parameters.
    """

    adapter_type: Literal["lora", "hydra_lora"] = "hydra_lora"
    rank: int = 8
    alpha: float = 16.0
    dropout: float = 0.05
    num_experts: int = 4
    target_modules: tuple[str, ...] = ("q_proj", "v_proj", "fc1", "fc2")
    freeze_backbone: bool = True

    def __post_init__(self) -> None:
        if self.adapter_type not in ("lora", "hydra_lora"):
            raise ValueError(
                f"Unsupported adapter_type '{self.adapter_type}'. Expected 'lora' or 'hydra_lora'."
            )
        if self.rank <= 0:
            raise ValueError(f"rank must be positive, got {self.rank}.")
        if self.alpha <= 0:
            raise ValueError(f"alpha must be positive, got {self.alpha}.")
        if not (0.0 <= self.dropout < 1.0):
            raise ValueError(f"dropout must be in [0.0, 1.0), got {self.dropout}.")
        if self.num_experts < 1:
            raise ValueError(f"num_experts must be >= 1, got {self.num_experts}.")
        if self.adapter_type == "lora" and self.num_experts != 1:
            raise ValueError(f"adapter_type='lora' requires num_experts=1, got {self.num_experts}.")
        if not self.target_modules or any(not name.strip() for name in self.target_modules):
            raise ValueError("target_modules must be a non-empty tuple of module names.")


@dataclass(frozen=True, slots=True)
class ParameterSummary:
    """Parameter breakdown for an isolated model."""

    total_params: int
    trainable_params: int
    frozen_params: int
    trainable_ratio: float
    adapter_modules_count: int
