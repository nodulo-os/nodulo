"""Bayesian / noisy Top-k sparse Mixture-of-Experts router with Switch load-balancing loss."""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch
from torch import nn
from torch.nn import functional as F


@dataclass(frozen=True, slots=True)
class SparseRouterConfig:
    """Configuration for Switch / Top-k sparse routing over specialist adapters."""

    input_dim: int
    num_experts: int = 4
    top_k: int = 1
    aux_loss_weight: float = 0.01
    temperature: float = 1.0
    noisy_gating: bool = True
    noise_epsilon: float = 1e-2

    def __post_init__(self) -> None:
        if self.input_dim <= 0:
            raise ValueError(f"input_dim must be positive, got {self.input_dim}.")
        if self.num_experts < 1:
            raise ValueError(f"num_experts must be >= 1, got {self.num_experts}.")
        if not (1 <= self.top_k <= self.num_experts):
            raise ValueError(
                f"top_k must be in [1, num_experts={self.num_experts}], got {self.top_k}."
            )
        if self.aux_loss_weight < 0.0:
            raise ValueError(f"aux_loss_weight must be >= 0.0, got {self.aux_loss_weight}.")
        if self.temperature <= 0.0:
            raise ValueError(f"temperature must be > 0.0, got {self.temperature}.")
        if self.noise_epsilon < 0.0:
            raise ValueError(f"noise_epsilon must be >= 0.0, got {self.noise_epsilon}.")


@dataclass(frozen=True, slots=True)
class RoutingOutput:
    """Outputs of sparse routing including auxiliary load-balancing loss and telemetry."""

    expert_weights: torch.Tensor
    top_k_indices: torch.Tensor
    aux_loss: torch.Tensor
    expert_load: torch.Tensor
    routing_entropy: float


class BayesianSparseRouter(nn.Module):
    """Noisy Top-k / Switch Top-1 router preventing routing collapse via auxiliary loss."""

    def __init__(self, config: SparseRouterConfig) -> None:
        super().__init__()
        self.config = config
        self.norm = nn.LayerNorm(config.input_dim)
        self.gate = nn.Linear(config.input_dim, config.num_experts)
        self.noise_proj = nn.Linear(config.input_dim, config.num_experts)

    def route_from_logits(self, logits: torch.Tensor) -> RoutingOutput:
        """Compute sparse top-k weights, Switch auxiliary loss, and load entropy from logits."""
        if logits.ndim != 2 or logits.shape[-1] != self.config.num_experts:
            raise ValueError(
                f"Expected logits shape (B, {self.config.num_experts}), got {tuple(logits.shape)}."
            )

        probs = F.softmax(logits / self.config.temperature, dim=-1)
        top_vals, top_k_indices = torch.topk(probs, k=self.config.top_k, dim=-1)

        sparse = torch.zeros_like(probs).scatter_(-1, top_k_indices, top_vals)
        denom = sparse.sum(dim=-1, keepdim=True).clamp_min(1e-12)
        expert_weights = sparse / denom

        dispatched = (expert_weights > 0.0).to(probs.dtype)
        expert_load = dispatched.mean(dim=0) / self.config.top_k
        mean_prob = probs.mean(dim=0)
        aux_loss = (
            self.config.aux_loss_weight
            * self.config.num_experts
            * torch.sum(expert_load * mean_prob)
        )

        if self.config.num_experts == 1:
            routing_entropy = 1.0
        else:
            load_norm = expert_load / expert_load.sum().clamp_min(1e-12)
            entropy = -(load_norm * torch.log(load_norm.clamp_min(1e-12))).sum() / math.log(
                self.config.num_experts
            )
            routing_entropy = float(entropy.detach().clamp(0.0, 1.0).item())

        return RoutingOutput(
            expert_weights=expert_weights,
            top_k_indices=top_k_indices,
            aux_loss=aux_loss,
            expert_load=expert_load,
            routing_entropy=routing_entropy,
        )

    def forward(self, x: torch.Tensor) -> RoutingOutput:
        if x.ndim == 2:
            pooled = x
        elif x.ndim == 3:
            pooled = x.mean(dim=1)
        else:
            raise ValueError(f"Expected 2D or 3D input tensor, got shape {tuple(x.shape)}.")

        normed = self.norm(pooled)
        logits = self.gate(normed)
        if self.training and self.config.noisy_gating:
            noise_std = F.softplus(self.noise_proj(normed)) + self.config.noise_epsilon
            logits = logits + torch.randn_like(logits) * noise_std

        return self.route_from_logits(logits)
