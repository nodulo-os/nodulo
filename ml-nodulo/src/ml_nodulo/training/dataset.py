"""Indexed dataset wrapper and synthetic multi-domain generator for benchmarking."""

from __future__ import annotations

import torch
from torch.utils.data import Dataset


class IndexedDataset(Dataset[tuple[torch.Tensor, torch.Tensor, torch.Tensor]]):
    """Dataset returning (sample_index, feature, target) tuples for InfoBatch tracking."""

    def __init__(self, features: torch.Tensor, targets: torch.Tensor) -> None:
        if len(features) != len(targets):
            raise ValueError(
                "features and targets must have equal length, "
                f"got {len(features)} and {len(targets)}."
            )
        if len(features) == 0:
            raise ValueError("IndexedDataset cannot be empty.")
        self.features = features
        self.targets = targets

    def __len__(self) -> int:
        return int(self.features.shape[0])

    def __getitem__(self, index: int) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        return (
            torch.tensor(index, dtype=torch.long),
            self.features[index],
            self.targets[index],
        )


def make_synthetic_multidomain_dataset(
    num_samples: int = 512,
    input_dim: int = 32,
    num_classes: int = 4,
    num_domains: int = 4,
    noise_fraction: float = 0.15,
    train_ratio: float = 0.8,
    seed: int = 42,
) -> tuple[IndexedDataset, IndexedDataset]:
    """Generate a deterministic multi-domain classification dataset with OOD noise."""
    if num_samples < 4:
        raise ValueError(f"num_samples must be >= 4, got {num_samples}.")
    if input_dim < 2:
        raise ValueError(f"input_dim must be >= 2, got {input_dim}.")
    if num_classes < 2:
        raise ValueError(f"num_classes must be >= 2, got {num_classes}.")
    if num_domains < 1:
        raise ValueError(f"num_domains must be >= 1, got {num_domains}.")
    if not (0.0 <= noise_fraction < 1.0):
        raise ValueError(f"noise_fraction must be in [0.0, 1.0), got {noise_fraction}.")
    if not (0.1 <= train_ratio <= 0.95):
        raise ValueError(f"train_ratio must be in [0.1, 0.95], got {train_ratio}.")

    gen = torch.Generator().manual_seed(seed)
    domain_centers = torch.randn(num_domains, input_dim, generator=gen) * 1.5
    class_prototypes = torch.randn(num_domains, num_classes, input_dim, generator=gen) * 1.2

    num_noisy = int(num_samples * noise_fraction)
    num_clean = num_samples - num_noisy

    clean_domains = torch.randint(0, num_domains, (num_clean,), generator=gen)
    clean_targets = torch.randint(0, num_classes, (num_clean,), generator=gen)
    clean_features = (
        domain_centers[clean_domains]
        + class_prototypes[clean_domains, clean_targets]
        + 0.35 * torch.randn(num_clean, input_dim, generator=gen)
    )

    if num_noisy > 0:
        noisy_features = 2.5 * torch.randn(num_noisy, input_dim, generator=gen)
        noisy_targets = torch.randint(0, num_classes, (num_noisy,), generator=gen)
        all_features = torch.cat([clean_features, noisy_features], dim=0)
        all_targets = torch.cat([clean_targets, noisy_targets], dim=0)
    else:
        all_features = clean_features
        all_targets = clean_targets

    perm = torch.randperm(num_samples, generator=gen)
    all_features = all_features[perm]
    all_targets = all_targets[perm]

    split = max(1, min(num_samples - 1, int(num_samples * train_ratio)))
    train_ds = IndexedDataset(all_features[:split], all_targets[:split])
    val_ds = IndexedDataset(all_features[split:], all_targets[split:])
    return train_ds, val_ds
