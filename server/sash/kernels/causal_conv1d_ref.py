"""Depthwise causal Conv1d in plain PyTorch, matching causal-conv1d's ``causal_conv1d_fn``.

The engine calls it once per GDN layer in prefill with a width-1 depthwise kernel,
``activation="silu"`` and the layer's rolling ``initial_states``. This keeps the
server runnable without the causal-conv1d CUDA build (Windows, or any GPU it does
not ship binaries for).
"""
from __future__ import annotations

import torch
import torch.nn.functional as F


def causal_conv1d_fn(x, weight, bias=None, activation=None, initial_states=None, **_):
    """x [B, C, L]; weight [C, 1, K] or [C, K]; initial_states [B, C, K-1] -> [B, C, L]."""
    channels, width = weight.shape[0], weight.shape[-1]
    kernel = weight.reshape(channels, 1, width).to(x.dtype)
    if width > 1:
        if initial_states is not None:
            x = torch.cat([initial_states.to(x.dtype), x], dim=-1)
        else:
            x = F.pad(x, (width - 1, 0))
    y = F.conv1d(x, kernel, bias, groups=channels)
    if activation == "silu":
        y = F.silu(y)
    elif activation not in (None, False):
        raise NotImplementedError(f"causal_conv1d_fn reference supports silu, got {activation!r}")
    return y
