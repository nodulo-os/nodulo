"""End-to-end training pipeline and synthetic dataset utilities exports."""

from ml_nodulo.training.dataset import IndexedDataset, make_synthetic_multidomain_dataset
from ml_nodulo.training.pipeline import (
    EpochMetrics,
    LightweightTrainingPipeline,
    TrainingConfig,
    TrainingResult,
)

__all__ = [
    "EpochMetrics",
    "IndexedDataset",
    "LightweightTrainingPipeline",
    "TrainingConfig",
    "TrainingResult",
    "make_synthetic_multidomain_dataset",
]
