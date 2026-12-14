"""Backbone freezing, adapter injection, routing context, and adapter-only persistence."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import torch
from torch import nn

from ml_nodulo.core_isolation.adapters import AdapterModule, HydraLoRALinear, LoRALinear
from ml_nodulo.core_isolation.config import CoreIsolationConfig, ParameterSummary


def _resolve_parent_and_attr(root: nn.Module, dotted_name: str) -> tuple[nn.Module, str]:
    parts = dotted_name.split(".")
    parent = root
    for segment in parts[:-1]:
        parent = getattr(parent, segment)
    return parent, parts[-1]


def _matches_target(full_name: str, target_modules: tuple[str, ...]) -> bool:
    leaf_name = full_name.split(".")[-1]
    return leaf_name in target_modules or full_name in target_modules


class BackboneIsolator:
    """Freezes base model weights and injects modular LoRA/HydraLoRA adapters."""

    _CONFIG_ATTR = "_nodulo_isolation_config"

    @classmethod
    def isolate(cls, model: nn.Module, config: CoreIsolationConfig) -> nn.Module:
        """Freeze backbone parameters and replace targeted Linear layers with adapters."""
        if config.freeze_backbone:
            for param in model.parameters():
                param.requires_grad_(False)

        candidates = [
            (name, module)
            for name, module in model.named_modules()
            if isinstance(module, nn.Linear) and _matches_target(name, config.target_modules)
        ]

        if not candidates:
            raise ValueError(f"No nn.Linear layers matched target_modules={config.target_modules}.")

        for full_name, linear_layer in candidates:
            parent, attr_name = _resolve_parent_and_attr(model, full_name)
            if config.adapter_type == "lora":
                adapter: AdapterModule = LoRALinear(
                    base_layer=linear_layer,
                    rank=config.rank,
                    alpha=config.alpha,
                    dropout=config.dropout,
                )
            else:
                adapter = HydraLoRALinear(
                    base_layer=linear_layer,
                    rank=config.rank,
                    alpha=config.alpha,
                    num_experts=config.num_experts,
                    dropout=config.dropout,
                )
            setattr(parent, attr_name, adapter)

        setattr(model, cls._CONFIG_ATTR, config)
        return model

    @staticmethod
    def assert_backbone_frozen(model: nn.Module) -> None:
        """Verify that every non-adapter parameter in the model is frozen."""
        adapter_param_ids = {
            id(param)
            for module in model.modules()
            if isinstance(module, AdapterModule)
            for param in module.adapter_parameters()
        }
        for name, param in model.named_parameters():
            if id(param) not in adapter_param_ids and param.requires_grad:
                raise RuntimeError(
                    f"Backbone parameter '{name}' is not frozen (requires_grad=True)."
                )

    @staticmethod
    def trainable_parameters(model: nn.Module) -> list[nn.Parameter]:
        """Return only trainable parameters (adapters)."""
        return [param for param in model.parameters() if param.requires_grad]

    @staticmethod
    def trainable_parameter_summary(model: nn.Module) -> ParameterSummary:
        """Compute total, trainable, frozen parameter counts and adapter module count."""
        total = 0
        trainable = 0
        for param in model.parameters():
            count = param.numel()
            total += count
            if param.requires_grad:
                trainable += count

        frozen = total - trainable
        ratio = (trainable / total) if total > 0 else 0.0
        adapter_count = sum(1 for m in model.modules() if isinstance(m, AdapterModule))
        return ParameterSummary(
            total_params=total,
            trainable_params=trainable,
            frozen_params=frozen,
            trainable_ratio=ratio,
            adapter_modules_count=adapter_count,
        )

    @staticmethod
    def set_expert_routing(model: nn.Module, expert_weights: torch.Tensor | None) -> None:
        """Broadcast routing weights to all HydraLoRALinear layers in the model."""
        for module in model.modules():
            if isinstance(module, HydraLoRALinear):
                module.set_routing_weights(expert_weights)

    @classmethod
    @contextmanager
    def routing_context(
        cls,
        model: nn.Module,
        expert_weights: torch.Tensor | None,
    ) -> Iterator[None]:
        """Context manager that sets routing weights and resets them on exit."""
        cls.set_expert_routing(model, expert_weights)
        try:
            yield
        finally:
            cls.set_expert_routing(model, None)

    @classmethod
    def save_adapters(cls, model: nn.Module, path: str | Path) -> Path:
        """Persist only adapter parameters and JSON-safe isolation metadata."""
        target_path = Path(path)
        target_path.parent.mkdir(parents=True, exist_ok=True)

        adapters_state: dict[str, torch.Tensor] = {}
        adapter_modules_count = 0
        for mod_name, module in model.named_modules():
            if isinstance(module, AdapterModule):
                adapter_modules_count += 1
                prefix = f"{mod_name}." if mod_name else ""
                for key, tensor in module.adapter_state_dict().items():
                    adapters_state[f"{prefix}{key}"] = tensor

        config: CoreIsolationConfig | None = getattr(model, cls._CONFIG_ATTR, None)
        metadata: dict[str, Any] = {
            "adapter_modules_count": adapter_modules_count,
        }
        if config is not None:
            metadata.update(
                {
                    "adapter_type": config.adapter_type,
                    "rank": config.rank,
                    "alpha": config.alpha,
                    "dropout": config.dropout,
                    "num_experts": config.num_experts,
                    "target_modules": list(config.target_modules),
                    "freeze_backbone": config.freeze_backbone,
                }
            )

        torch.save({"adapters": adapters_state, "metadata": metadata}, target_path)
        return target_path

    @staticmethod
    def load_adapters(model: nn.Module, path: str | Path) -> dict[str, Any]:
        """Load adapter-only checkpoint safely with weights_only=True."""
        payload = torch.load(Path(path), map_location="cpu", weights_only=True)
        adapters_state: dict[str, torch.Tensor] = payload["adapters"]

        loaded_modules = 0
        for mod_name, module in model.named_modules():
            if not isinstance(module, AdapterModule):
                continue
            prefix = f"{mod_name}." if mod_name else ""
            expected_keys = list(module.adapter_state_dict().keys())
            sub_state = {}
            for key in expected_keys:
                full_key = f"{prefix}{key}"
                if full_key not in adapters_state:
                    raise KeyError(f"Missing adapter weight '{full_key}' in checkpoint.")
                sub_state[key] = adapters_state[full_key]
            module.load_adapter_state(sub_state)
            loaded_modules += 1

        if loaded_modules == 0:
            raise ValueError("Target model contains no AdapterModule layers to load into.")

        return dict(payload.get("metadata", {}))


def build_peft_lora_config(config: CoreIsolationConfig) -> Any:
    """Build a HuggingFace peft.LoraConfig when the optional 'hf' extra is installed."""
    try:
        from peft import LoraConfig, TaskType
    except ImportError as exc:
        raise ImportError(
            "peft is not installed. Install optional dependencies with `pip install ml-nodulo[hf]`."
        ) from exc

    return LoraConfig(
        r=config.rank,
        lora_alpha=int(config.alpha),
        lora_dropout=config.dropout,
        target_modules=list(config.target_modules),
        bias="none",
        task_type=TaskType.CAUSAL_LM,
    )
