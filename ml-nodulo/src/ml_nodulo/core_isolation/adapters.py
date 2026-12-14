"""Lightweight low-rank and specialist HydraLoRA adapter layers."""

from __future__ import annotations

import math

import torch
from torch import nn
from torch.nn import functional as F


class AdapterModule(nn.Module):
    """Base class for adapter modules injected over frozen linear layers."""

    def adapter_parameters(self) -> list[nn.Parameter]:
        """Return trainable parameters belonging exclusively to this adapter."""
        raise NotImplementedError

    def adapter_state_dict(self) -> dict[str, torch.Tensor]:
        """Return a CPU-friendly state dict containing only adapter weights."""
        raise NotImplementedError

    def load_adapter_state(self, state: dict[str, torch.Tensor]) -> None:
        """Load adapter tensors from a state dict into this module."""
        raise NotImplementedError


class LoRALinear(AdapterModule):
    """Standard LoRA wrapper over a frozen nn.Linear layer."""

    def __init__(
        self,
        base_layer: nn.Linear,
        rank: int,
        alpha: float,
        dropout: float = 0.0,
    ) -> None:
        super().__init__()
        self.base_layer = base_layer
        for param in self.base_layer.parameters():
            param.requires_grad_(False)

        device = base_layer.weight.device
        dtype = base_layer.weight.dtype

        self.rank = rank
        self.alpha = alpha
        self.scaling = alpha / rank
        self.dropout = nn.Dropout(dropout) if dropout > 0.0 else nn.Identity()

        self.lora_a = nn.Parameter(
            torch.empty(rank, base_layer.in_features, device=device, dtype=dtype)
        )
        self.lora_b = nn.Parameter(
            torch.zeros(base_layer.out_features, rank, device=device, dtype=dtype)
        )
        nn.init.kaiming_uniform_(self.lora_a, a=math.sqrt(5))

    def adapter_parameters(self) -> list[nn.Parameter]:
        return [self.lora_a, self.lora_b]

    def adapter_state_dict(self) -> dict[str, torch.Tensor]:
        return {
            "lora_a": self.lora_a.detach().cpu(),
            "lora_b": self.lora_b.detach().cpu(),
        }

    def load_adapter_state(self, state: dict[str, torch.Tensor]) -> None:
        with torch.no_grad():
            self.lora_a.copy_(
                state["lora_a"].to(device=self.lora_a.device, dtype=self.lora_a.dtype)
            )
            self.lora_b.copy_(
                state["lora_b"].to(device=self.lora_b.device, dtype=self.lora_b.dtype)
            )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        base_out = self.base_layer(x)
        projected = F.linear(self.dropout(x), self.lora_a)
        delta = F.linear(projected, self.lora_b) * self.scaling
        return base_out + delta


class HydraLoRALinear(AdapterModule):
    """Asymmetric HydraLoRA wrapper with shared A matrix and specialist B heads."""

    def __init__(
        self,
        base_layer: nn.Linear,
        rank: int,
        alpha: float,
        num_experts: int,
        dropout: float = 0.0,
    ) -> None:
        super().__init__()
        self.base_layer = base_layer
        for param in self.base_layer.parameters():
            param.requires_grad_(False)

        device = base_layer.weight.device
        dtype = base_layer.weight.dtype

        self.rank = rank
        self.alpha = alpha
        self.num_experts = num_experts
        self.scaling = alpha / rank
        self.dropout = nn.Dropout(dropout) if dropout > 0.0 else nn.Identity()

        self.lora_a = nn.Parameter(
            torch.empty(rank, base_layer.in_features, device=device, dtype=dtype)
        )
        self.lora_b = nn.ParameterList(
            [
                nn.Parameter(torch.zeros(base_layer.out_features, rank, device=device, dtype=dtype))
                for _ in range(num_experts)
            ]
        )
        nn.init.kaiming_uniform_(self.lora_a, a=math.sqrt(5))
        self._routing_weights: torch.Tensor | None = None

    def set_routing_weights(self, weights: torch.Tensor | None) -> None:
        """Assign per-sample or per-token routing weights of shape (B, E) or (B, T, E)."""
        self._routing_weights = weights

    def expert_parameters(self, expert_idx: int) -> list[nn.Parameter]:
        """Return parameters specific to specialist expert_idx."""
        return [self.lora_b[expert_idx]]

    def adapter_parameters(self) -> list[nn.Parameter]:
        return [self.lora_a, *self.lora_b]

    def adapter_state_dict(self) -> dict[str, torch.Tensor]:
        state = {"lora_a": self.lora_a.detach().cpu()}
        for idx, head in enumerate(self.lora_b):
            state[f"lora_b.{idx}"] = head.detach().cpu()
        return state

    def load_adapter_state(self, state: dict[str, torch.Tensor]) -> None:
        with torch.no_grad():
            self.lora_a.copy_(
                state["lora_a"].to(device=self.lora_a.device, dtype=self.lora_a.dtype)
            )
            for idx, head in enumerate(self.lora_b):
                tensor = state[f"lora_b.{idx}"]
                head.copy_(tensor.to(device=head.device, dtype=head.dtype))

    def _resolve_weights(self, x: torch.Tensor) -> torch.Tensor:
        if self._routing_weights is None:
            return torch.full(
                (x.shape[0], self.num_experts),
                1.0 / self.num_experts,
                device=x.device,
                dtype=x.dtype,
            )

        weights = self._routing_weights.to(device=x.device, dtype=x.dtype)
        if weights.shape[-1] != self.num_experts:
            raise ValueError(
                f"Expected routing weights last dim {self.num_experts}, got {weights.shape[-1]}."
            )
        return weights

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        base_out = self.base_layer(x)
        weights = self._resolve_weights(x)
        shared = F.linear(self.dropout(x), self.lora_a)

        delta = torch.zeros_like(base_out)
        for idx, head in enumerate(self.lora_b):
            if x.ndim == 2:
                expert_w = weights[:, idx].unsqueeze(-1)
            elif x.ndim == 3 and weights.ndim == 2:
                expert_w = weights[:, idx].view(x.shape[0], 1, 1)
            elif x.ndim == 3 and weights.ndim == 3:
                expert_w = weights[..., idx].unsqueeze(-1)
            else:
                raise ValueError(
                    f"Unsupported input/routing shapes: x={tuple(x.shape)}, "
                    f"weights={tuple(weights.shape)}."
                )

            if torch.all(expert_w == 0):
                continue

            delta = delta + F.linear(shared, head) * (self.scaling * expert_w)

        return base_out + delta
