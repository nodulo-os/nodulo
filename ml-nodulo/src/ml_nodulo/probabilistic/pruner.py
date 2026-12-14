"""InfoBatch-style O(1) unbiased dynamic data pruning with gradient rescaling."""

from __future__ import annotations

from dataclasses import dataclass

import torch


@dataclass(frozen=True, slots=True)
class InfoBatchConfig:
    """Configuration for unbiased dynamic data pruning."""

    dataset_size: int
    prune_ratio: float = 0.5
    anneal_delta: float = 0.875
    min_keep_samples: int = 1

    def __post_init__(self) -> None:
        if self.dataset_size < 1:
            raise ValueError(f"dataset_size must be >= 1, got {self.dataset_size}.")
        if not (0.0 <= self.prune_ratio < 1.0):
            raise ValueError(f"prune_ratio must be in [0.0, 1.0), got {self.prune_ratio}.")
        if not (0.0 < self.anneal_delta <= 1.0):
            raise ValueError(f"anneal_delta must be in (0.0, 1.0], got {self.anneal_delta}.")
        if self.min_keep_samples < 1:
            raise ValueError(f"min_keep_samples must be >= 1, got {self.min_keep_samples}.")


@dataclass(frozen=True, slots=True)
class PrunedBatch:
    """Result of applying unbiased dynamic pruning to a mini-batch."""

    kept_mask: torch.Tensor
    kept_indices: torch.Tensor
    sample_weights: torch.Tensor
    pruned_fraction: float
    rescaled_loss: torch.Tensor


class UnbiasedDynamicPruner:
    """Maintains O(1) per-sample loss scores and prunes easy samples without gradient bias."""

    def __init__(self, config: InfoBatchConfig) -> None:
        self.config = config
        self.scores = torch.ones(config.dataset_size, dtype=torch.float32)

    def update_scores(self, sample_indices: torch.Tensor, sample_losses: torch.Tensor) -> None:
        """Update O(1) tracked loss scores for the provided sample indices."""
        idx = sample_indices.detach().to(device=self.scores.device, dtype=torch.long)
        vals = sample_losses.detach().to(device=self.scores.device, dtype=self.scores.dtype)
        self.scores[idx] = vals

    def should_prune_epoch(self, epoch: int, total_epochs: int) -> bool:
        """Return True when dynamic pruning is active for this epoch (before annealing)."""
        if total_epochs <= 0:
            raise ValueError(f"total_epochs must be positive, got {total_epochs}.")
        if epoch < 0:
            raise ValueError(f"epoch must be >= 0, got {epoch}.")
        return self.config.prune_ratio > 0.0 and epoch < int(
            total_epochs * self.config.anneal_delta
        )

    def _compute_keep_mask_and_weights(
        self,
        indices: torch.Tensor,
        *,
        epoch: int,
        total_epochs: int,
        generator: torch.Generator | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        count = indices.numel()
        if count == 0:
            empty_mask = torch.zeros(0, dtype=torch.bool, device=indices.device)
            empty_weights = torch.ones(0, dtype=torch.float32, device=indices.device)
            return empty_mask, empty_weights

        if not self.should_prune_epoch(epoch, total_epochs):
            full_mask = torch.ones(count, dtype=torch.bool, device=indices.device)
            unit_weights = torch.ones(count, dtype=torch.float32, device=indices.device)
            return full_mask, unit_weights

        current_scores = self.scores[indices.detach().cpu()]
        threshold = current_scores.mean()
        hard_mask = current_scores >= threshold

        keep_prob = 1.0 - self.config.prune_ratio
        rand_draws = torch.rand(count, generator=generator)
        easy_keep_mask = (~hard_mask) & (rand_draws < keep_prob)
        kept_mask_cpu = hard_mask | easy_keep_mask

        min_keep = min(self.config.min_keep_samples, count)
        if int(kept_mask_cpu.sum().item()) < min_keep:
            _, top_pos = torch.topk(current_scores, k=min_keep)
            kept_mask_cpu = torch.zeros(count, dtype=torch.bool)
            kept_mask_cpu[top_pos] = True
            weights_cpu = torch.ones(min_keep, dtype=torch.float32)
        else:
            hard_kept = hard_mask[kept_mask_cpu]
            weights_cpu = torch.where(
                hard_kept,
                torch.ones(int(hard_kept.numel()), dtype=torch.float32),
                torch.full((int(hard_kept.numel()),), 1.0 / keep_prob, dtype=torch.float32),
            )

        return kept_mask_cpu.to(device=indices.device), weights_cpu.to(device=indices.device)

    def prune_indices(
        self,
        all_indices: torch.Tensor | None = None,
        *,
        epoch: int,
        total_epochs: int,
        generator: torch.Generator | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Select indices probabilistically and return unbiased rescaling weights."""
        indices = (
            torch.arange(self.config.dataset_size, dtype=torch.long)
            if all_indices is None
            else all_indices.detach().to(dtype=torch.long)
        )
        kept_mask, weights = self._compute_keep_mask_and_weights(
            indices,
            epoch=epoch,
            total_epochs=total_epochs,
            generator=generator,
        )
        return indices[kept_mask], weights

    def apply_to_batch(
        self,
        sample_indices: torch.Tensor,
        per_sample_losses: torch.Tensor,
        *,
        epoch: int,
        total_epochs: int,
        generator: torch.Generator | None = None,
    ) -> PrunedBatch:
        """Update tracked scores, prune easy losses, and compute unbiased rescaled batch loss."""
        if sample_indices.numel() != per_sample_losses.numel():
            raise ValueError(
                "sample_indices and per_sample_losses must have the same length, "
                f"got {sample_indices.numel()} and {per_sample_losses.numel()}."
            )

        self.update_scores(sample_indices, per_sample_losses)
        kept_mask, raw_weights = self._compute_keep_mask_and_weights(
            sample_indices,
            epoch=epoch,
            total_epochs=total_epochs,
            generator=generator,
        )
        weights = raw_weights.to(device=per_sample_losses.device, dtype=per_sample_losses.dtype)
        kept_losses = per_sample_losses[kept_mask]
        rescaled_loss = (kept_losses * weights).sum() / max(1, sample_indices.numel())
        kept_indices = sample_indices[kept_mask]
        pruned_fraction = 1.0 - (kept_indices.numel() / max(1, sample_indices.numel()))

        return PrunedBatch(
            kept_mask=kept_mask,
            kept_indices=kept_indices,
            sample_weights=weights,
            pruned_fraction=pruned_fraction,
            rescaled_loss=rescaled_loss,
        )
