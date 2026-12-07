"""Tests for portable Triton/SDPA fallbacks and offload buffer reuse."""
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import torch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sash import offload
from sash.kernels import attention_portable as af
from sash.kernels.causal_conv1d_triton import _causal_conv1d_pytorch, causal_conv1d_fn


def _ref_attention(q, k, v, causal=False):
    B, Lq, H, D = q.shape
    Lk, KH = k.shape[1], k.shape[2]
    G = H // KH
    qf = q.float().transpose(1, 2)
    kf = k.float().transpose(1, 2).repeat_interleave(G, dim=1)
    vf = v.float().transpose(1, 2).repeat_interleave(G, dim=1)
    scores = torch.matmul(qf, kf.transpose(-2, -1)) * (D ** -0.5)
    if causal:
        s0 = Lk - Lq
        q_idx = torch.arange(Lq, device=q.device)[:, None] + s0
        k_idx = torch.arange(Lk, device=q.device)[None, :]
        scores = scores.masked_fill(k_idx > q_idx, float("-inf"))
    probs = torch.softmax(scores, dim=-1)
    return torch.matmul(probs, vf).transpose(1, 2).to(q.dtype)


class CausalConv1dFallbackTests(unittest.TestCase):
    def test_cpu_fallback_matches_reference(self):
        x = torch.randn(1, 32, 20, dtype=torch.bfloat16)
        w = torch.randn(32, 4, dtype=torch.bfloat16)
        b = torch.randn(32, dtype=torch.bfloat16)
        init = torch.randn(1, 32, 3, dtype=torch.bfloat16)
        y = causal_conv1d_fn(x, w, bias=b, activation="silu", initial_states=init)
        ref = _causal_conv1d_pytorch(x, w, bias=b, activation="silu", initial_states=init)
        self.assertTrue(torch.allclose(y, ref, atol=1e-2, rtol=1e-2))


class ResidencyPlanTests(unittest.TestCase):
    def test_memory_status_reports_decimal_megabytes(self):
        residency = offload.Residency(margin=250_000_000)
        residency.last_free = 1_500_000_000
        with patch.object(torch.cuda, "memory_reserved", return_value=12_000_000_000):
            status = residency.status()
        self.assertEqual(status["memory_unit"], "MB")
        self.assertEqual((status["free_mb"], status["margin_mb"], status["reserved_mb"]), (1500, 250, 12000))

    def test_budget_selects_full_split_and_streamed_decode(self):
        unit = 1 << 30
        virtual = SimpleNamespace(total_memory=16*unit)
        common = {"embed":2*unit, "lm_head":unit, "mtp":unit//2, "vit":unit//2,
                  "layers":[unit//4]*32, "slot":unit//4, "runtime":unit,
                  "max_len":32768, "min_len":16384, "alignment":128,
                  "runtime_bytes":lambda length: length*unit//32768}
        with (patch.object(offload, "RESIDENCY", offload.Residency()),
              patch.object(offload, "GRAPHS", True), patch.object(offload, "EAGER", False),
              patch.object(offload, "MARGIN", unit//4), patch.object(offload, "FIXED_BUDGET", None),
              patch.object(torch.cuda, "get_device_properties", return_value=virtual),
              patch.object(torch.cuda, "current_device", return_value=0),
              patch.object(torch.cuda, "set_per_process_memory_fraction"),
              patch.dict("os.environ", {"SASH_RUNTIME_RESERVE_GB": ""})):
            for free, resident, host, capacity in (
                (14, True, False, 32768),
                (12.875, True, False, 20480),
                (11.5, True, True, 32768),
                (5, False, True, 16384),
            ):
                actual = int(free*unit)
                with (patch.object(offload, "vram_free", return_value=(actual, virtual.total_memory)),
                      patch.object(torch.cuda, "mem_get_info", return_value=(actual, virtual.total_memory))):
                    plan = offload.Plan(**common)
                self.assertEqual(plan.offload, not resident)
                self.assertEqual(plan.embed_on_gpu, not host)
                self.assertEqual(plan.eager, not resident)
                self.assertEqual(plan.max_len, capacity)
                if not resident:
                    self.assertTrue(plan.prefetch)

class CausalConv1dCudaTests(unittest.TestCase):
    @unittest.skipUnless(torch.cuda.is_available(), "CUDA required")
    def test_cuda_triton_matches_reference_all_layouts(self):
        torch.manual_seed(0)
        for layout in ("channel_last", "channel_first"):
            for use_init in (False, True):
                for use_bias in (False, True):
                    for act in (None, "silu"):
                        B, C, L, W = 1, 256, 137, 4
                        if layout == "channel_last":
                            x = torch.randn(B, L, C, device="cuda", dtype=torch.bfloat16).transpose(1, 2)
                            init = (
                                torch.randn(B, W - 1, C, device="cuda", dtype=torch.bfloat16).transpose(1, 2)
                                if use_init else None
                            )
                        else:
                            x = torch.randn(B, C, L, device="cuda", dtype=torch.bfloat16)
                            init = (
                                torch.randn(B, C, W - 1, device="cuda", dtype=torch.bfloat16)
                                if use_init else None
                            )
                        w = torch.randn(C, W, device="cuda", dtype=torch.bfloat16) * 0.25
                        b = torch.randn(C, device="cuda", dtype=torch.bfloat16) * 0.1 if use_bias else None
                        y = causal_conv1d_fn(x, w, bias=b, activation=act, initial_states=init)
                        ref = _causal_conv1d_pytorch(x, w, bias=b, activation=act, initial_states=init)
                        self.assertEqual(y.stride(), x.stride())
                        diff = (y - ref).abs().max().item()
                        self.assertLess(diff, 0.05, f"{layout} init={use_init} bias={use_bias} act={act}: {diff}")


@unittest.skipUnless(torch.cuda.is_available(), "CUDA required")
class PortableAttentionFallbackTests(unittest.TestCase):
    def test_prefill_and_vit_sdpa_and_triton(self):
        torch.manual_seed(1)
        shapes = [
            (128, 128, 16, 16, 72, False),
            (137, 137, 16, 4, 256, True),
            (65, 513, 16, 4, 256, True),
        ]
        for Lq, Lk, H, KH, D, causal in shapes:
            q = torch.randn(1, Lq, H, D, device="cuda", dtype=torch.bfloat16) * 0.5
            k = torch.randn(1, Lk, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
            v = torch.randn(1, Lk, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
            ref = _ref_attention(q, k, v, causal=causal)
            out_dispatch = af.flash_attn_func(q, k, v, causal=causal)
            out_triton = af._launch_triton_prefill(q, k, v, causal=causal)
            self.assertLess((out_dispatch - ref).abs().max().item(), 0.03)
            self.assertLess((out_triton - ref).abs().max().item(), 0.03)

    def test_kvcache_correctness_and_cuda_graph(self):
        torch.manual_seed(2)
        L, H, KH, D = 4096, 16, 4, 256
        for T in (1, 4):
            for seq in (0, 13, 257, 1025):
                kc = torch.randn(1, L, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
                vc = torch.randn(1, L, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
                q = torch.randn(1, T, H, D, device="cuda", dtype=torch.bfloat16) * 0.5
                k = torch.randn(1, T, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
                v = torch.randn(1, T, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
                sl = torch.tensor([seq], dtype=torch.int32, device="cuda")

                kc_ref, vc_ref = kc.clone(), vc.clone()
                kc_ref[:, seq : seq + T] = k
                vc_ref[:, seq : seq + T] = v
                ref = _ref_attention(q, kc_ref[:, : seq + T], vc_ref[:, : seq + T], causal=True)

                out = af.flash_attn_with_kvcache(q, kc, vc, k=k, v=v, cache_seqlens=sl, causal=True)
                self.assertEqual((kc - kc_ref).abs().max().item(), 0.0)
                self.assertEqual((vc - vc_ref).abs().max().item(), 0.0)
                self.assertLess((out - ref).abs().max().item(), 0.03)

        # Verify CUDA graph capture + replay with mutated cache_seqlens.
        kc = torch.randn(1, L, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
        vc = torch.randn(1, L, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
        q = torch.randn(1, 1, H, D, device="cuda", dtype=torch.bfloat16) * 0.5
        k = torch.randn(1, 1, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
        v = torch.randn(1, 1, KH, D, device="cuda", dtype=torch.bfloat16) * 0.5
        sl = torch.tensor([8], dtype=torch.int32, device="cuda")
        for _ in range(3):
            af.flash_attn_with_kvcache(q, kc, vc, k=k, v=v, cache_seqlens=sl, causal=True)
        torch.cuda.synchronize()
        graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(graph):
            out_g = af.flash_attn_with_kvcache(q, kc, vc, k=k, v=v, cache_seqlens=sl, causal=True)

        sl.fill_(333)
        kc_ref, vc_ref = kc.clone(), vc.clone()
        kc_ref[:, 333:334] = k
        vc_ref[:, 333:334] = v
        ref = _ref_attention(q, kc_ref[:, :334], vc_ref[:, :334], causal=True)
        graph.replay()
        torch.cuda.synchronize()
        self.assertLess((out_g - ref).abs().max().item(), 0.03)

    def test_paged_fp8_prefill_with_unaligned_desktop_context(self):
        capability = torch.cuda.get_device_capability()
        if capability < (8, 9):
            self.skipTest("FP8 tensor cores require SM89 or later")
        from sash.kernels import paged_kv
        from sash.kernels.arch_profile import resolve_arch_profile
        from sash.kernels.kv_backend import PagedFP8Backend

        arch = resolve_arch_profile(capability, kv_heads=4, env={})
        with patch("sash.kernels.sm120_fmha.is_available", return_value=False):
            backend = PagedFP8Backend(arch, 16, 4, 256, torch.bfloat16)
        self.assertTrue(backend.uses_triton_fp8_prefill)
        capacity, prefix, count = 513, 250, 13
        kc, vc = backend.alloc(capacity, "cuda")
        executor = SimpleNamespace(kv={0: (kc, vc)}, kv_first_attn=0,
                                   kv_seqlens=torch.zeros(1, dtype=torch.int32, device="cuda"))
        backend.init_executor_state(executor, capacity, "cuda")
        self.assertEqual(executor.kv_block_tables.numel(), kc.shape[0])
        self.assertEqual(backend.max_seq_len, capacity)

        shape = (1, prefix + count, 4, 256)
        k, v = [torch.rand(shape, dtype=torch.bfloat16, device="cuda") - 0.5 for _ in range(2)]
        pos = torch.zeros((), dtype=torch.int32, device="cuda")
        paged_kv.paged_append(kc, pos, k[0, :prefix].to(torch.float8_e4m3fn))
        paged_kv.paged_append(vc, pos, v[0, :prefix].to(torch.float8_e4m3fn))
        q = torch.rand((1, count, 16, 256), dtype=k.dtype, device="cuda") - 0.5
        actual = backend.prefill_attn(executor, 0, q, k[:, prefix:], v[:, prefix:], prefix)
        q_fp8, k_fp8, v_fp8 = (value.to(torch.float8_e4m3fn).to(torch.bfloat16) for value in (q, k, v))
        reference = _ref_attention(q_fp8, k_fp8, v_fp8, causal=True)
        torch.testing.assert_close(actual.float(), reference.float(), atol=0.04, rtol=0)

    def test_offload_embedding_reuses_pinned_staging_buffer(self):
        class _W:
            pass
        w = _W()
        w.embed = torch.randn(64, 128, dtype=torch.bfloat16)
        ids1 = torch.tensor([[1, 5, 9, 13]], dtype=torch.long, device="cuda")
        ids2 = torch.tensor([[2, 6, 10, 14]], dtype=torch.long, device="cuda")
        out1 = offload.embedding(w, ids1)
        buf_ptr = offload._EMBED_STAGE.data_ptr()
        out2 = offload.embedding(w, ids2)
        self.assertEqual(offload._EMBED_STAGE.data_ptr(), buf_ptr)
        self.assertTrue(torch.equal(out1.cpu(), w.embed[ids1.cpu()]))
        self.assertTrue(torch.equal(out2.cpu(), w.embed[ids2.cpu()]))

    def test_double_buffered_staging_preserves_each_layer_across_passes(self):
        slot = offload.Slot({"fp8": offload.Template([("matrix", (256, 256))])}, prefetch=True)
        self.assertIsNotNone(slot.copy_stream)
        layers = []
        for i in range(8):
            layer = SimpleNamespace()
            pending = offload.Streamed(slot, "fp8")
            pending.put("matrix", torch.full((256, 256), i + 1.0).to(torch.float8_e4m3fn))
            pending.attach(layer)
            layers.append(layer)
        layers[2]._streamed.promote(layers[2])
        sums = []
        for _ in range(4):
            sums.append([layer.matrix.float().mean()
                         for _, layer in offload.staged_layers(layers, prefetch=True)])
        self.assertEqual(torch.stack([torch.stack(row) for row in sums]).tolist(),
                         [list(range(1,9))]*4)

    def test_unavailable_pinned_memory_preserves_streamed_weights_and_embeddings(self):
        empty = torch.empty
        pin_attempts = []

        def allocate(size, **kwargs):
            if kwargs.get("pin_memory"):
                pin_attempts.append(size)
                raise torch.OutOfMemoryError("injected pinned host allocation failure")
            return empty(size, **kwargs)

        slot = offload.Slot({"fp8": offload.Template([("matrix", (64, 64))])}, prefetch=True)
        self.assertIsNotNone(slot.copy_stream)
        with (patch.object(torch, "empty", side_effect=allocate),
              patch.object(offload, "_EMBED_STAGE", None)):
            layers = []
            for i in range(3):
                layer = SimpleNamespace()
                streamed = offload.Streamed(slot, "fp8", pin_host=i != 0)
                self.assertFalse(streamed.host.is_pinned())
                streamed.put("matrix", torch.full((64, 64), i + 1.0).to(torch.float8_e4m3fn))
                streamed.attach(layer)
                layers.append(layer)
            self.assertEqual(pin_attempts, [64 * 64])

            layers[0]._streamed.promote(layers[0])
            for prefetch in (True, False):
                means = [layer.matrix.float().mean()
                         for _, layer in offload.staged_layers(layers, prefetch=prefetch)]
                self.assertEqual(torch.stack(means).tolist(), [1.0, 2.0, 3.0])
                layers[0]._streamed.bind(layers[0])

            table = torch.randn(64, 128, dtype=torch.bfloat16)
            ids = torch.tensor([[1, 5, 9, 13]], device="cuda")
            w = SimpleNamespace(embed=table)
            self.assertTrue(torch.equal(offload.embedding(w, ids).cpu(), table[ids.cpu()]))
            self.assertTrue(torch.equal(offload.embedding(w, ids).cpu(), table[ids.cpu()]))
            longer = torch.arange(80, device="cuda") % table.shape[0]
            self.assertTrue(torch.equal(offload.embedding(w, longer).cpu(), table[longer.cpu()]))
            self.assertEqual(pin_attempts, [64 * 64, (64, 128)])


if __name__ == "__main__":
    unittest.main()
