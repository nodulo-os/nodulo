"""Probabilistic relevance gating with MC-Dropout epistemic uncertainty estimation."""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch
from torch import nn
from torch.nn import functional as F


@dataclass(frozen=True, slots=True)
class RelevanceGateConfig:
    """Configuration for the lightweight probabilistic preprocessing gate."""

    input_dim: int
    hidden_dim: int = 32
    num_bins: int = 4
    dropout: float = 0.1
    mc_samples: int = 4
    relevance_threshold: float = 0.15
    max_aleatoric_entropy: float = 0.95
    min_keep_ratio: float = 0.25

    def __post_init__(self) -> None:
        if self.input_dim <= 0:
            raise ValueError(f"input_dim must be positive, got {self.input_dim}.")
        if self.hidden_dim <= 0:
            raise ValueError(f"hidden_dim must be positive, got {self.hidden_dim}.")
        if self.num_bins < 2:
            raise ValueError(f"num_bins must be >= 2, got {self.num_bins}.")
        if not (0.0 <= self.dropout < 1.0):
            raise ValueError(f"dropout must be in [0.0, 1.0), got {self.dropout}.")
        if self.mc_samples < 1:
            raise ValueError(f"mc_samples must be >= 1, got {self.mc_samples}.")
        if not (0.0 <= self.relevance_threshold <= 1.0):
            raise ValueError(
                f"relevance_threshold must be in [0.0, 1.0], got {self.relevance_threshold}."
            )
        if not (0.0 < self.max_aleatoric_entropy <= 1.0):
            raise ValueError(
                f"max_aleatoric_entropy must be in (0.0, 1.0], got {self.max_aleatoric_entropy}."
            )
        if not (0.0 < self.min_keep_ratio <= 1.0):
            raise ValueError(f"min_keep_ratio must be in (0.0, 1.0], got {self.min_keep_ratio}.")


@dataclass(frozen=True, slots=True)
class RelevanceOutput:
    """Outputs from ProbabilisticRelevanceGate."""

    scores: torch.Tensor
    keep_mask: torch.Tensor
    sample_weights: torch.Tensor
    predictive_entropy: torch.Tensor
    epistemic_mi: torch.Tensor
    normalized_features: torch.Tensor


class ProbabilisticRelevanceGate(nn.Module):
    """Lightweight Bayesian/MC-Dropout gate filtering low-relevance or pure-noise samples."""

    def __init__(self, config: RelevanceGateConfig) -> None:
        super().__init__()
        self.config = config
        self.norm = nn.LayerNorm(config.input_dim)
        self.fc1 = nn.Linear(config.input_dim, config.hidden_dim)
        self.fc2 = nn.Linear(config.hidden_dim, config.num_bins)

    def forward(self, x: torch.Tensor) -> RelevanceOutput:
        normalized_features = self.norm(x)
        if normalized_features.ndim == 2:
            pooled = normalized_features
        elif normalized_features.ndim == 3:
            pooled = normalized_features.mean(dim=1)
        else:
            raise ValueError(
                f"Expected 2D or 3D tensor for relevance gating, got shape {tuple(x.shape)}."
            )

        use_mc_dropout = self.config.mc_samples > 1 and self.config.dropout > 0.0
        log_k = math.log(self.config.num_bins)
        probs_samples: list[torch.Tensor] = []
        entropies: list[torch.Tensor] = []

        for _ in range(self.config.mc_samples):
            hidden = F.gelu(self.fc1(pooled))
            hidden = F.dropout(hidden, p=self.config.dropout, training=use_mc_dropout)
            logits = self.fc2(hidden)
            probs = F.softmax(logits, dim=-1)
            probs_samples.append(probs)
            sample_entropy = -(probs * torch.log(probs.clamp_min(1e-12))).sum(dim=-1) / log_k
            entropies.append(sample_entropy)

        mean_probs = torch.stack(probs_samples, dim=0).mean(dim=0)
        predictive_entropy = (
            -(mean_probs * torch.log(mean_probs.clamp_min(1e-12))).sum(dim=-1) / log_k
        )
        expected_entropy = torch.stack(entropies, dim=0).mean(dim=0)
        epistemic_mi = torch.clamp(predictive_entropy - expected_entropy, min=0.0)

        noise_penalty = torch.clamp(
            (self.config.max_aleatoric_entropy - predictive_entropy)
            / max(self.config.max_aleatoric_entropy, 1e-6),
            min=0.0,
            max=1.0,
        )
        learnable_signal = torch.clamp(
            0.5 * predictive_entropy + 0.5 * (epistemic_mi / (epistemic_mi + 0.05)),
            min=0.0,
            max=1.0,
        )
        scores = torch.clamp(
            learnable_signal * (0.25 + 0.75 * noise_penalty),
            min=0.0,
            max=1.0,
        )

        keep_mask = scores >= self.config.relevance_threshold
        min_keep = min(
            pooled.shape[0], max(1, math.ceil(pooled.shape[0] * self.config.min_keep_ratio))
        )
        if int(keep_mask.sum().item()) < min_keep:
            _, top_indices = torch.topk(scores, k=min_keep)
            keep_mask = torch.zeros_like(keep_mask)
            keep_mask[top_indices] = True

        raw_weights = torch.where(keep_mask, scores.clamp_min(1e-4), torch.zeros_like(scores))
        kept_sum = raw_weights.sum()
        if kept_sum > 0:
            kept_count = keep_mask.sum().to(raw_weights.dtype)
            sample_weights = raw_weights * (kept_count / kept_sum)
        else:
            sample_weights = keep_mask.to(raw_weights.dtype)

        return RelevanceOutput(
            scores=scores,
            keep_mask=keep_mask,
            sample_weights=sample_weights,
            predictive_entropy=predictive_entropy,
            epistemic_mi=epistemic_mi,
            normalized_features=normalized_features,
        )
