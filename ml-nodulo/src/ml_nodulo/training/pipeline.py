"""Integrated lightweight training pipeline combining all 3 pillars of Issue #2."""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, Dataset

from ml_nodulo.affinity import (
    CoreAffinityConfig,
    PipelineProfiler,
    ProfileReport,
    apply_trainer_affinity,
    build_isolated_dataloader,
    resolve_device,
)
from ml_nodulo.core_isolation import (
    BackboneIsolator,
    CoreIsolationConfig,
    ParameterSummary,
)
from ml_nodulo.probabilistic import (
    InfoBatchConfig,
    ProbabilisticRelevanceGate,
    RelevanceGateConfig,
    UnbiasedDynamicPruner,
)
from ml_nodulo.routing import BayesianSparseRouter, SparseRouterConfig


@dataclass(frozen=True, slots=True)
class TrainingConfig:
    """Top-level configuration for LightweightTrainingPipeline."""

    epochs: int = 6
    batch_size: int = 32
    learning_rate: float = 1e-2
    weight_decay: float = 1e-4
    grad_clip_norm: float | None = 1.0
    preferred_device: str = "auto"
    use_core_isolation: bool = True
    use_probabilistic_preprocessing: bool = True
    use_sparse_routing: bool = True
    use_hardware_affinity: bool = True
    seed: int = 42
    metrics_jsonl_path: Path | None = None

    def __post_init__(self) -> None:
        if self.epochs < 1:
            raise ValueError(f"epochs must be >= 1, got {self.epochs}.")
        if self.batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {self.batch_size}.")
        if self.learning_rate <= 0.0:
            raise ValueError(f"learning_rate must be > 0.0, got {self.learning_rate}.")
        if self.weight_decay < 0.0:
            raise ValueError(f"weight_decay must be >= 0.0, got {self.weight_decay}.")
        if self.grad_clip_norm is not None and self.grad_clip_norm <= 0.0:
            raise ValueError(f"grad_clip_norm must be > 0.0, got {self.grad_clip_norm}.")


@dataclass(frozen=True, slots=True)
class EpochMetrics:
    """Telemetry recorded at the end of each training epoch."""

    epoch: int
    train_loss: float
    val_loss: float | None
    val_accuracy: float | None
    avg_pruned_fraction: float
    avg_routing_entropy: float | None
    epoch_wall_time_s: float


@dataclass(frozen=True, slots=True)
class TrainingResult:
    """Summary returned after LightweightTrainingPipeline.fit completes."""

    epochs: list[EpochMetrics]
    parameter_summary: ParameterSummary
    profile_report: ProfileReport
    device_backend: str
    device_name: str
    total_wall_time_s: float
    final_train_loss: float
    final_val_loss: float | None
    final_val_accuracy: float | None


def _infer_input_dim(model: nn.Module) -> int:
    input_proj = getattr(model, "input_proj", None)
    if isinstance(input_proj, nn.Linear):
        return int(input_proj.in_features)
    for module in model.modules():
        if isinstance(module, nn.Linear):
            return int(module.in_features)
    raise ValueError("Unable to infer input_dim from model; pass explicit relevance/router config.")


class LightweightTrainingPipeline:
    """Orchestrates core isolation, hardware affinity, probabilistic pruning, and MoE routing."""

    def __init__(
        self,
        model: nn.Module,
        training_config: TrainingConfig | None = None,
        *,
        isolation_config: CoreIsolationConfig | None = None,
        affinity_config: CoreAffinityConfig | None = None,
        relevance_config: RelevanceGateConfig | None = None,
        pruner_config: InfoBatchConfig | None = None,
        router_config: SparseRouterConfig | None = None,
    ) -> None:
        self.training_config = training_config or TrainingConfig()
        self.isolation_config = isolation_config or CoreIsolationConfig()
        self.affinity_config = affinity_config or CoreAffinityConfig(num_workers=0)
        self.pruner_config = pruner_config

        self.device_info = resolve_device(self.training_config.preferred_device)
        self.model = model

        if self.training_config.use_core_isolation:
            BackboneIsolator.isolate(self.model, self.isolation_config)
            BackboneIsolator.assert_backbone_frozen(self.model)

        self.model.to(self.device_info.device)

        inferred_dim: int | None = None
        if (
            self.training_config.use_probabilistic_preprocessing
            or self.training_config.use_sparse_routing
        ):
            inferred_dim = _infer_input_dim(self.model)

        self.relevance_gate: ProbabilisticRelevanceGate | None = None
        if self.training_config.use_probabilistic_preprocessing:
            rel_cfg = relevance_config or RelevanceGateConfig(input_dim=inferred_dim or 32)
            self.relevance_gate = ProbabilisticRelevanceGate(rel_cfg).to(self.device_info.device)

        self.router: BayesianSparseRouter | None = None
        if self.training_config.use_sparse_routing:
            rtr_cfg = router_config or SparseRouterConfig(
                input_dim=inferred_dim or 32,
                num_experts=self.isolation_config.num_experts,
                top_k=1,
            )
            self.router = BayesianSparseRouter(rtr_cfg).to(self.device_info.device)

        if self.training_config.use_core_isolation:
            self._trainable_params = BackboneIsolator.trainable_parameters(self.model)
        else:
            self._trainable_params = [p for p in self.model.parameters() if p.requires_grad]

        if self.relevance_gate is not None:
            self._trainable_params.extend(self.relevance_gate.parameters())
        if self.router is not None:
            self._trainable_params.extend(self.router.parameters())

        self.optimizer = torch.optim.AdamW(
            self._trainable_params,
            lr=self.training_config.learning_rate,
            weight_decay=self.training_config.weight_decay,
        )

    def _unpack_batch(
        self, batch: tuple[Any, ...]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        if len(batch) == 3:
            sample_indices, features, targets = batch
            return sample_indices, features, targets
        if len(batch) == 2:
            features, targets = batch
            indices = torch.arange(features.shape[0], dtype=torch.long)
            return indices, features, targets
        raise ValueError(f"Expected batch of length 2 or 3, got {len(batch)}.")

    def _evaluate(self, val_loader: DataLoader[Any]) -> tuple[float, float]:
        self.model.eval()
        if self.relevance_gate is not None:
            self.relevance_gate.eval()
        if self.router is not None:
            self.router.eval()

        total_loss = 0.0
        total_correct = 0
        total_count = 0

        with torch.no_grad():
            for batch in val_loader:
                _, features, targets = self._unpack_batch(batch)
                features = features.to(self.device_info.device)
                targets = targets.to(self.device_info.device)

                if self.relevance_gate is not None:
                    features = self.relevance_gate.norm(features)

                if self.router is not None:
                    routing_out = self.router(features)
                    ctx: Any = BackboneIsolator.routing_context(
                        self.model, routing_out.expert_weights
                    )
                else:
                    ctx = nullcontext()

                with ctx:
                    logits = self.model(features)
                    loss = F.cross_entropy(logits, targets, reduction="sum")

                total_loss += float(loss.item())
                preds = logits.argmax(dim=-1)
                total_correct += int((preds == targets).sum().item())
                total_count += int(targets.numel())

        avg_loss = total_loss / max(1, total_count)
        accuracy = total_correct / max(1, total_count)
        return avg_loss, accuracy

    def fit(
        self,
        train_dataset: Dataset[Any],
        val_dataset: Dataset[Any] | None = None,
    ) -> TrainingResult:
        """Train the isolated model + optional probabilistic gate/pruner/router."""
        torch.manual_seed(self.training_config.seed)
        cfg = self.training_config

        if cfg.use_hardware_affinity:
            apply_trainer_affinity(self.affinity_config)
            train_loader = build_isolated_dataloader(
                train_dataset,
                batch_size=cfg.batch_size,
                affinity_config=self.affinity_config,
                device_info=self.device_info,
                shuffle=True,
            )
            val_loader = (
                build_isolated_dataloader(
                    val_dataset,
                    batch_size=cfg.batch_size,
                    affinity_config=CoreAffinityConfig(num_workers=0),
                    device_info=self.device_info,
                    shuffle=False,
                )
                if val_dataset is not None
                else None
            )
        else:
            train_loader = DataLoader(train_dataset, batch_size=cfg.batch_size, shuffle=True)
            val_loader = (
                DataLoader(val_dataset, batch_size=cfg.batch_size, shuffle=False)
                if val_dataset is not None
                else None
            )

        pruner: UnbiasedDynamicPruner | None = None
        if cfg.use_probabilistic_preprocessing:
            p_cfg = self.pruner_config or InfoBatchConfig(dataset_size=len(train_dataset))  # type: ignore[arg-type]
            pruner = UnbiasedDynamicPruner(p_cfg)

        profiler = PipelineProfiler(device_info=self.device_info)
        if cfg.metrics_jsonl_path is not None:
            cfg.metrics_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.metrics_jsonl_path.write_text("", encoding="utf-8")

        epoch_history: list[EpochMetrics] = []
        fit_start = time.perf_counter()

        for epoch in range(cfg.epochs):
            ep_start = time.perf_counter()
            self.model.train()
            if self.relevance_gate is not None:
                self.relevance_gate.train()
            if self.router is not None:
                self.router.train()

            batch_losses: list[float] = []
            pruned_fractions: list[float] = []
            routing_entropies: list[float] = []

            loader_iter = iter(train_loader)
            while True:
                with profiler.measure_data_wait():
                    try:
                        batch = next(loader_iter)
                    except StopIteration:
                        break

                sample_indices, features, targets = self._unpack_batch(batch)
                batch_size = int(targets.numel())

                with profiler.measure_compute(batch_size=batch_size):
                    non_blocking = self.device_info.supports_pin_memory
                    features = features.to(self.device_info.device, non_blocking=non_blocking)
                    targets = targets.to(self.device_info.device, non_blocking=non_blocking)

                    if self.relevance_gate is not None:
                        rel_out = self.relevance_gate(features)
                        mask = rel_out.keep_mask
                        active_indices = sample_indices[mask.cpu()]
                        active_features = rel_out.normalized_features[mask]
                        active_targets = targets[mask]
                        rel_weights = rel_out.sample_weights[mask]
                    else:
                        active_indices = sample_indices
                        active_features = features
                        active_targets = targets
                        rel_weights = None

                    if self.router is not None:
                        routing_out = self.router(active_features)
                        routing_entropies.append(routing_out.routing_entropy)
                        aux_loss = routing_out.aux_loss
                        ctx: Any = BackboneIsolator.routing_context(
                            self.model, routing_out.expert_weights
                        )
                    else:
                        aux_loss = None
                        ctx = nullcontext()

                    with ctx:
                        logits = self.model(active_features)
                        per_sample_loss = F.cross_entropy(logits, active_targets, reduction="none")
                        if rel_weights is not None:
                            per_sample_loss = per_sample_loss * rel_weights

                        if pruner is not None:
                            pruned = pruner.apply_to_batch(
                                active_indices,
                                per_sample_loss,
                                epoch=epoch,
                                total_epochs=cfg.epochs,
                            )
                            task_loss = pruned.rescaled_loss
                            pruned_fractions.append(pruned.pruned_fraction)
                        else:
                            task_loss = per_sample_loss.mean()

                        total_loss = task_loss + aux_loss if aux_loss is not None else task_loss

                    self.optimizer.zero_grad()
                    total_loss.backward()
                    if cfg.grad_clip_norm is not None:
                        nn.utils.clip_grad_norm_(self._trainable_params, cfg.grad_clip_norm)
                    self.optimizer.step()
                    batch_losses.append(float(total_loss.detach().item()))

            val_loss: float | None = None
            val_acc: float | None = None
            if val_loader is not None:
                val_loss, val_acc = self._evaluate(val_loader)

            ep_metrics = EpochMetrics(
                epoch=epoch,
                train_loss=sum(batch_losses) / max(1, len(batch_losses)),
                val_loss=val_loss,
                val_accuracy=val_acc,
                avg_pruned_fraction=(
                    sum(pruned_fractions) / len(pruned_fractions) if pruned_fractions else 0.0
                ),
                avg_routing_entropy=(
                    sum(routing_entropies) / len(routing_entropies) if routing_entropies else None
                ),
                epoch_wall_time_s=time.perf_counter() - ep_start,
            )
            epoch_history.append(ep_metrics)

            if cfg.metrics_jsonl_path is not None:
                with cfg.metrics_jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(asdict(ep_metrics)) + "\n")

        total_wall = time.perf_counter() - fit_start
        param_summary = BackboneIsolator.trainable_parameter_summary(self.model)
        profile_report = profiler.summarize()
        last = epoch_history[-1]

        return TrainingResult(
            epochs=epoch_history,
            parameter_summary=param_summary,
            profile_report=profile_report,
            device_backend=self.device_info.backend,
            device_name=self.device_info.name,
            total_wall_time_s=total_wall,
            final_train_loss=last.train_loss,
            final_val_loss=last.val_loss,
            final_val_accuracy=last.val_accuracy,
        )
