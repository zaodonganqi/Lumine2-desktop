"""Attention without a FlashAttention build: a Triton fused kernel plus a PyTorch fallback.

The engine calls two entry points. ``flash_attn_func`` serves prefill attention and the
ViT; ``flash_attn_with_kvcache`` serves the MTP draft attention over its own BF16 KV
cache. Both keep FlashAttention's conventions: [B, T, H, D] layouts, GQA when K/V have
fewer heads than Q, and a causal mask aligned to the bottom-right when query and key
lengths differ.

The Triton kernel is a FlashAttention-2 style forward: online softmax in registers over
tiled ``tl.dot`` calls, FP32 accumulators, scores scaled in the log2 domain. That keeps
the [Lq, Lk] score matrix out of memory, which matters for the ViT (3520 patches per
frame) and for long prefills. The KV-cache path is short enough to do in plain PyTorch,
and never reads ``cache_seqlens`` on the host, so it stays usable inside a CUDA graph.
"""
from __future__ import annotations

import torch
import triton
import triton.language as tl


@triton.jit(do_not_specialize=["seqlen_q", "seqlen_k", "s0"])
def _attn_fwd(Q, K, V, O, sm_scale,
              sqz, sqh, sqm, sqd, skz, skh, skn, skd, svz, svh, svn, svd, soz, soh, som, sod,
              seqlen_q, seqlen_k, G, s0,
              CAUSAL: tl.constexpr, HEAD_DIM: tl.constexpr, DIM: tl.constexpr,
              BLOCK_M: tl.constexpr, BLOCK_N: tl.constexpr):
    start_m = tl.program_id(0)
    off_z = tl.program_id(1)
    off_h = tl.program_id(2)
    offs_m = start_m * BLOCK_M + tl.arange(0, BLOCK_M)
    offs_n = tl.arange(0, BLOCK_N)
    offs_d = tl.arange(0, HEAD_DIM)
    dim_mask = offs_d[None, :] < DIM
    q_ptrs = (Q + off_z.to(tl.int64) * sqz + off_h.to(tl.int64) * sqh
              + offs_m[:, None] * sqm + offs_d[None, :] * sqd)
    q = tl.load(q_ptrs, mask=(offs_m[:, None] < seqlen_q) & dim_mask, other=0.0)
    kv_off = off_z.to(tl.int64) * skz + (off_h // G).to(tl.int64) * skh
    k_ptrs = K + kv_off + offs_n[:, None] * skn + offs_d[None, :] * skd
    v_off = off_z.to(tl.int64) * svz + (off_h // G).to(tl.int64) * svh
    v_ptrs = V + v_off + offs_n[:, None] * svn + offs_d[None, :] * svd
    m_i = tl.full([BLOCK_M], float("-inf"), tl.float32)
    l_i = tl.zeros([BLOCK_M], tl.float32)
    acc = tl.zeros([BLOCK_M, HEAD_DIM], tl.float32)
    qk_scale = sm_scale * 1.44269504
    # Keys this query block can reach: all of them, or up to the last query's limit.
    if CAUSAL:
        hi = tl.minimum(s0 + (start_m + 1) * BLOCK_M, seqlen_k)
    else:
        hi = seqlen_k
    for start_n in range(0, hi, BLOCK_N):
        start_n = tl.multiple_of(start_n, BLOCK_N)
        n_mask = (start_n + offs_n) < seqlen_k
        k = tl.load(k_ptrs, mask=n_mask[:, None] & dim_mask, other=0.0)
        qk = tl.dot(q, tl.trans(k))
        # Padding keys past seqlen_k score 0 and must be excluded, like masked-out causal keys.
        if CAUSAL:
            visible = ((start_n + offs_n)[None, :] <= (s0 + offs_m)[:, None]) & n_mask[None, :]
        else:
            visible = n_mask[None, :]
        qk = qk * qk_scale + tl.where(visible, 0, -1.0e6)
        m_ij = tl.maximum(m_i, tl.max(qk, 1))
        qk -= m_ij[:, None]
        p = tl.math.exp2(qk)
        alpha = tl.math.exp2(m_i - m_ij)
        l_i = l_i * alpha + tl.sum(p, 1)
        acc = acc * alpha[:, None]
        v = tl.load(v_ptrs, mask=n_mask[:, None] & dim_mask, other=0.0)
        acc = tl.dot(p.to(v.dtype), v, acc)
        m_i = m_ij
        k_ptrs += BLOCK_N * skn
        v_ptrs += BLOCK_N * svn
    acc = acc / l_i[:, None]
    o_ptrs = (O + off_z.to(tl.int64) * soz + off_h.to(tl.int64) * soh
              + offs_m[:, None] * som + offs_d[None, :] * sod)
    tl.store(o_ptrs, acc.to(O.type.element_ty), mask=(offs_m[:, None] < seqlen_q) & dim_mask)


def _launch(q, k, v, causal):
    B, Lq, H, D = q.shape
    Lk, KH = k.shape[1], k.shape[2]
    # Measured on RTX 4070 SUPER: the padded ViT shape (D=72) collapses to ~0.6 TFLOP/s
    # with 64x64 tiles and 4 warps, and needs 128x64 with 8 warps; D=256 is fastest with
    # 64x64 tiles in a single stage (two stages exceed Ada's shared memory per block).
    if D > 128:
        head_dim, block_m, block_n, warps, stages = 256, 64, 64, 4, 1
    else:
        head_dim, block_m, block_n, warps, stages = 128, 128, 64, 8, 2
    out = torch.empty((B, Lq, H, D), dtype=q.dtype, device=q.device)
    grid = (triton.cdiv(Lq, block_m), B, H)
    # Kernel stride order is (batch, head, token, dim); tensors are laid out [B, T, H, D].
    _attn_fwd[grid](q, k, v, out, D ** -0.5,
                    q.stride(0), q.stride(2), q.stride(1), q.stride(3),
                    k.stride(0), k.stride(2), k.stride(1), k.stride(3),
                    v.stride(0), v.stride(2), v.stride(1), v.stride(3),
                    out.stride(0), out.stride(2), out.stride(1), out.stride(3),
                    Lq, Lk, H // KH, Lk - Lq,
                    CAUSAL=causal, HEAD_DIM=head_dim, DIM=D, BLOCK_M=block_m, BLOCK_N=block_n,
                    num_warps=warps, num_stages=stages)
    return out


_HAS_OUT_DTYPE: dict = {}


def _mm_f32(a, b):
    """``a @ b`` with FP32 output from 16-bit inputs."""
    ok = _HAS_OUT_DTYPE.get(a.device.index)
    if ok is None:
        probe = torch.zeros(2, 2, 2, dtype=torch.bfloat16, device=a.device)
        try:
            torch.bmm(probe, probe, out_dtype=torch.float32)
            ok = True
        except (TypeError, RuntimeError):
            ok = False
        _HAS_OUT_DTYPE[a.device.index] = ok
    if ok:
        return torch.bmm(a, b, out_dtype=torch.float32)
    return torch.bmm(a.float(), b.float())


def flash_attn_func(q, k, v, causal=False, softcap=0.0, **_):
    """q [B, Lq, H, D]; k, v [B, Lk, KH, D] -> [B, Lq, H, D]."""
    if q.shape[2] % k.shape[2]:
        raise ValueError("query heads must be a multiple of KV heads")
    return _launch(q, k, v, causal)


def flash_attn_with_kvcache(q, k_cache, v_cache, k=None, v=None, cache_seqlens=None,
                            causal=True, **_):
    """Append k/v at ``cache_seqlens`` and attend over the written prefix.

    q is [B, T, H, D]; the caches are [B, L, KH, D]; ``cache_seqlens`` is a device
    tensor [B] holding the length before the append. Positions past ``cache_seqlens + i``
    are masked on the device, so stale cache rows never contribute.
    """
    B, T, H, D = q.shape
    L, KH = k_cache.shape[1], k_cache.shape[2]
    G = H // KH
    scale = D ** -0.5
    s = cache_seqlens.to(torch.int64).reshape(-1)
    offsets = s[:, None] + torch.arange(T, device=q.device)[None, :]
    if k is not None:
        for b in range(B):
            k_cache[b].index_copy_(0, offsets[b], k[b])
            v_cache[b].index_copy_(0, offsets[b], v[b])
    limit = offsets if causal else s[:, None] + T
    visible = torch.arange(L, device=q.device)[None, None, :] <= limit[:, :, None]
    out = torch.empty_like(q)
    for b in range(B):
        for h in range(KH):
            qh = q[b, :, h * G:(h + 1) * G].transpose(0, 1)                      # [G, T, D]
            kh = k_cache[b, :, h].t().unsqueeze(0).expand(G, D, L)              # [G, D, L]
            vh = v_cache[b, :, h].unsqueeze(0).expand(G, L, D)                  # [G, L, D]
            scores = _mm_f32(qh, kh) * scale
            scores.masked_fill_(~visible[b][None], float("-inf"))
            probs = torch.softmax(scores, dim=-1)
            out[b, :, h * G:(h + 1) * G] = _mm_f32(probs.to(q.dtype), vh).transpose(0, 1)
    return out
