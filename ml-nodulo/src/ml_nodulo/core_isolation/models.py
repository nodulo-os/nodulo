"""Lightweight agnostic PyTorch transformer backbone for rapid CPU/GPU validation."""

from __future__ import annotations

import math

import torch
from torch import nn
from torch.nn import functional as F


class LightweightTransformerBlock(nn.Module):
    """Transformer encoder block with HuggingFace-compatible projection names."""

    def __init__(
        self,
        d_model: int,
        num_heads: int,
        ffn_dim: int | None = None,
        dropout: float = 0.0,
    ) -> None:
        super().__init__()
        if d_model % num_heads != 0:
            raise ValueError(f"d_model ({d_model}) must be divisible by num_heads ({num_heads}).")

        self.d_model = d_model
        self.num_heads = num_heads
        self.head_dim = d_model // num_heads
        inner_dim = ffn_dim if ffn_dim is not None else d_model * 4

        self.norm1 = nn.LayerNorm(d_model)
        self.q_proj = nn.Linear(d_model, d_model)
        self.k_proj = nn.Linear(d_model, d_model)
        self.v_proj = nn.Linear(d_model, d_model)
        self.out_proj = nn.Linear(d_model, d_model)

        self.norm2 = nn.LayerNorm(d_model)
        self.fc1 = nn.Linear(d_model, inner_dim)
        self.fc2 = nn.Linear(inner_dim, d_model)
        self.act = nn.GELU()
        self.drop = nn.Dropout(dropout)

    def _attention(self, x: torch.Tensor) -> torch.Tensor:
        batch_size, seq_len, _ = x.shape
        q = self.q_proj(x).view(batch_size, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        k = self.k_proj(x).view(batch_size, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        v = self.v_proj(x).view(batch_size, seq_len, self.num_heads, self.head_dim).transpose(1, 2)

        scores = torch.matmul(q, k.transpose(-2, -1)) / math.sqrt(self.head_dim)
        attn_weights = self.drop(F.softmax(scores, dim=-1))
        context = torch.matmul(attn_weights, v)
        merged = context.transpose(1, 2).contiguous().view(batch_size, seq_len, self.d_model)
        return self.out_proj(merged)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = x + self.drop(self._attention(self.norm1(x)))
        ffn_out = self.fc2(self.drop(self.act(self.fc1(self.norm2(x)))))
        return x + self.drop(ffn_out)


class LightweightTransformerBackbone(nn.Module):
    """Agnostic Transformer encoder supporting 2D (B, D) and 3D (B, T, D) inputs."""

    def __init__(
        self,
        input_dim: int = 64,
        d_model: int = 128,
        num_heads: int = 4,
        num_layers: int = 2,
        num_classes: int = 4,
        ffn_dim: int | None = None,
        dropout: float = 0.0,
    ) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, d_model)
        self.blocks = nn.ModuleList(
            [
                LightweightTransformerBlock(
                    d_model=d_model,
                    num_heads=num_heads,
                    ffn_dim=ffn_dim,
                    dropout=dropout,
                )
                for _ in range(num_layers)
            ]
        )
        self.final_norm = nn.LayerNorm(d_model)
        self.head = nn.Linear(d_model, num_classes)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if x.ndim == 2:
            hidden = self.input_proj(x).unsqueeze(1)
        elif x.ndim == 3:
            hidden = self.input_proj(x)
        else:
            raise ValueError(f"Expected 2D or 3D input tensor, got shape {tuple(x.shape)}.")

        for block in self.blocks:
            hidden = block(hidden)

        pooled = hidden.mean(dim=1)
        return self.head(self.final_norm(pooled))
