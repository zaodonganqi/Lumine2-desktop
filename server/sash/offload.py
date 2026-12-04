"""Low-VRAM serving: stream weights from host memory and use whatever VRAM is spare.

A card shared with a running game may lack room for the 10.6 GB of weights the stock
loader keeps resident. This module caps the process's GPU memory, keeps the lm_head,
the MTP head and as many whole trunk layers as fit on the GPU, and streams every
other layer through one shared staging slot in the order the layers run. The embedding
table stays in host memory and its lookups run on the CPU, which is exact.

Compute never leaves the GPU; only PCIe bandwidth is traded for VRAM.

Residency is dynamic (``Residency``): a background loop promotes streamed layers while
the card has spare memory and demotes them when another process, the game, needs it,
always leaving a safety margin free. It reads real usage from NVML, because under WDDM
``cudaMemGetInfo`` reports the whole card as free to every process.

Settings (environment):
  SASH_FREE_MARGIN_GB     VRAM kept free at all times (decimal GB).
  SASH_GPU_BUDGET_GB      Fixed cap instead of dynamic use: this process never allocates
                         more, and nothing is promoted beyond what the cap admits.
  SASH_RUNTIME_RESERVE_GB Room kept free of weights beyond the KV and MTP caches, for
                         GDN state, activations and Triton's autotune buffers.
  SASH_CUDA_GRAPHS        1 restores the stock CUDA graphs; they need every weight at a
                         fixed GPU address, so streaming always runs eager.
"""
from __future__ import annotations

import ctypes
import subprocess
import sys
import threading
import time
from uuid import UUID

import torch
import torch.nn.functional as F

from sash import config

GRAPHS = config.get_bool("SASH_CUDA_GRAPHS")
# Streaming requires eager execution because a replayed CUDA graph needs fixed GPU addresses.
EAGER = not GRAPHS
MARGIN = round(config.get_float("SASH_FREE_MARGIN_GB") * config.BYTES_PER_GB)
FIXED_BUDGET = (config.get_float("SASH_GPU_BUDGET_GB")
                if config.get_str("SASH_GPU_BUDGET_GB") is not None else None)


# ── real VRAM usage ────────────────────────────────────────────────────────────

class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


_NVML = None
_VRAM_CACHE: dict[int, tuple[float, int, int]] = {}
_VRAM_LOCK = threading.Lock()


def _load_nvml():
    if sys.platform == "win32":
        return ctypes.WinDLL("nvml.dll")
    return ctypes.CDLL("libnvidia-ml.so.1")


def vram_free(*, max_age: float = 0.0) -> tuple[int, int]:
    """(free, total) dedicated VRAM in bytes, as nvidia-smi reports it.

    ``cudaMemGetInfo`` is per process under WDDM and ignores the game's memory, so it
    cannot tell what is left for this process to take.
    """
    global _NVML
    device = torch.cuda.current_device()
    cached = _VRAM_CACHE.get(device)
    if max_age > 0.0 and cached is not None and (time.monotonic() - cached[0]) < max_age:
        return cached[1], cached[2]
    with _VRAM_LOCK:
        cached = _VRAM_CACHE.get(device)
        if max_age > 0.0 and cached is not None and (time.monotonic() - cached[0]) < max_age:
            return cached[1], cached[2]
        uuid = torch.cuda.get_device_properties(device).uuid
        gpu_id = "GPU-" + str(UUID(bytes=bytes(byte & 0xff for byte in uuid.bytes)))
        try:
            if _NVML is None or _NVML[0] != gpu_id:
                dll = _load_nvml()
                dll.nvmlInit_v2.restype = ctypes.c_int
                handle = ctypes.c_void_p()
                get_handle = dll.nvmlDeviceGetHandleByUUID
                get_handle.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
                get_handle.restype = ctypes.c_int
                dll.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemory)]
                dll.nvmlDeviceGetMemoryInfo.restype = ctypes.c_int
                if dll.nvmlInit_v2() != 0 or get_handle(gpu_id.encode("ascii"), ctypes.byref(handle)) != 0:
                    raise OSError("NVML init failed")
                _NVML = (gpu_id, dll, handle)
            _, dll, handle = _NVML
            mem = _NvmlMemory()
            if dll.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)) != 0:
                raise OSError("NVML query failed")
            result = (mem.total - mem.used, mem.total)
        except (OSError, AttributeError):
            out = subprocess.run(["nvidia-smi", "-i", gpu_id, "--query-gpu=memory.used,memory.total",
                                  "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            used, total = (int(x.strip()) for x in out.stdout.strip().splitlines()[0].split(","))
            result = ((total - used) * 2**20, total * 2**20)
        _VRAM_CACHE[device] = (time.monotonic(), result[0], result[1])
        return result


# ── streamed layers ────────────────────────────────────────────────────────────

class Template:
    """Byte layout of one layer type inside the shared slot: name -> (offset, shape)."""

    def __init__(self, layout):
        self.layout = []
        offset = 0
        for name, shape in layout:
            self.layout.append((name, offset, tuple(shape)))
            offset += torch.Size(shape).numel()
        self.nbytes = offset

    def views(self, store):
        """FP8 views of every matrix in ``store`` (a uint8 buffer of at least ``nbytes``)."""
        return {name: store[offset:offset + torch.Size(shape).numel()]
                       .view(torch.float8_e4m3fn).view(shape)
                for name, offset, shape in self.layout}


def _host_buffer(size, *, dtype, pin):
    if pin:
        try:
            return torch.empty(size, dtype=dtype, device="cpu", pin_memory=True), True
        except RuntimeError as exc:
            print(f"[offload] Pinned host allocation failed; using pageable RAM: {exc}", flush=True)
    return torch.empty(size, dtype=dtype, device="cpu"), False


class Slot:
    """Staging storage, with an optional second slot for overlapping copies."""

    def __init__(self, templates, *, prefetch=False):
        self.templates = templates
        self.gpu = torch.empty(max(t.nbytes for t in templates.values()),
                               dtype=torch.uint8, device="cuda")
        self.nbytes = self.gpu.numel()
        self.buffers = (self.gpu,)
        self.copy_stream = None
        self.pin_host_weights = True
        if prefetch:
            try:
                alternate = torch.empty_like(self.gpu)
                self.copy_stream = torch.cuda.Stream(device=self.gpu.device)
            except RuntimeError as exc:
                print(f"[offload] Using the single staging slot: {exc}", flush=True)
            else:
                self.buffers += (alternate,)
                self.ready = [torch.cuda.Event(), torch.cuda.Event()]
                self.released = [torch.cuda.Event(), torch.cuda.Event()]

    def prefetch(self, layer, index):
        with torch.cuda.stream(self.copy_stream):
            self.copy_stream.wait_event(self.released[index])
            self.buffers[index][:layer.tpl.nbytes].copy_(layer.host, non_blocking=layer.host_pinned)
            self.ready[index].record(self.copy_stream)


class Streamed:
    """A layer whose FP8 matrices live in a host buffer laid out like the slot."""

    def __init__(self, slot: Slot, template: str, *, pin_host=True):
        self.slot = slot
        self.tpl = slot.templates[template]
        self.host, self.host_pinned = _host_buffer(
            self.tpl.nbytes, dtype=torch.uint8, pin=pin_host and slot.pin_host_weights)
        if pin_host:
            slot.pin_host_weights = self.host_pinned
        self.gpu_views = tuple(self.tpl.views(buffer) for buffer in slot.buffers)

    def put(self, name, fp8_cpu):
        self.tpl.views(self.host)[name].copy_(fp8_cpu)

    def bind(self, obj, index=0):
        """Point the layer's weight attributes at the shared slot (it is streamed again)."""
        for name, tensor in self.gpu_views[index].items():
            setattr(obj, name, tensor)
        obj._stream = self
        obj._stream_slot = index

    def attach(self, obj):
        obj._streamed = self
        self.bind(obj)

    def promote(self, obj):
        """Give the layer private GPU copies; it stops streaming until demoted."""
        for name, tensor in self.tpl.views(self.host).items():
            setattr(obj, name, tensor.to("cuda", non_blocking=self.host_pinned))
        obj._stream = None

    def stage(self):
        """Copy this layer's matrices into the slot on the current stream."""
        self.slot.gpu[:self.tpl.nbytes].copy_(self.host, non_blocking=self.host_pinned)


def stage(obj):
    """Bring a layer's streamed matrices into the slot; a no-op for GPU-resident layers."""
    streamed = getattr(obj, "_stream", None)
    if streamed is not None:
        if getattr(obj, "_stream_slot", 0) != 0:
            streamed.bind(obj)
        streamed.stage()


def staged_layers(layers, *, prefetch=False):
    """Feed current kernels while the next streamed layer copies on a side stream."""
    pending = ([(i, layer._stream) for i, layer in enumerate(layers)
                if getattr(layer, "_stream", None) is not None] if prefetch else [])
    slot = pending[0][1].slot if pending else None
    if slot is None or slot.copy_stream is None:
        for i, layer in enumerate(layers):
            stage(layer)
            yield i, layer
        return

    compute = torch.cuda.current_stream(slot.gpu.device)
    slot.prefetch(pending[0][1], 0)
    cursor = 0
    for i, layer in enumerate(layers):
        if cursor == len(pending) or i != pending[cursor][0]:
            yield i, layer
            continue
        _, streamed = pending[cursor]
        index = cursor % 2
        compute.wait_event(slot.ready[index])
        streamed.bind(layer, index)
        cursor += 1
        if cursor < len(pending):
            slot.prefetch(pending[cursor][1], cursor % 2)
        try:
            yield i, layer
        finally:
            slot.released[index].record(compute)


_EMBED_STAGE: torch.Tensor | None = None
_EMBED_STAGE_LOCK = threading.Lock()


def embedding(w, ids):
    """``F.embedding(ids, w.embed)``, with the table on the GPU or in host memory.

    A host lookup gathers the rows into a reusable staging buffer and copies just
    those rows to the GPU. Only the staging buffer benefits from page-locking.
    """
    global _EMBED_STAGE
    table = w.embed
    if table.is_cuda:
        return F.embedding(ids, table)
    index = ids.detach().to("cpu").reshape(-1)
    n_rows = index.numel()
    hidden = table.shape[1]
    with _EMBED_STAGE_LOCK:
        if (_EMBED_STAGE is None or _EMBED_STAGE.dtype != table.dtype
                or _EMBED_STAGE.shape[1] != hidden or _EMBED_STAGE.shape[0] < n_rows):
            cap = max(64, n_rows)
            pin = _EMBED_STAGE is None or _EMBED_STAGE.is_pinned()
            _EMBED_STAGE, _ = _host_buffer((cap, hidden), dtype=table.dtype, pin=pin)
        rows = _EMBED_STAGE[:n_rows]
        torch.index_select(table, 0, index, out=rows)
        # Synchronous copy guarantees `_EMBED_STAGE` is safe to reuse on the next call.
        out = rows.to(ids.device, non_blocking=False)
    return out.view(*ids.shape, hidden)


# ── dynamic residency ──────────────────────────────────────────────────────────

class _Item:
    def __init__(self, name, obj, nbytes, promote, demote):
        self.name, self.obj, self.nbytes = name, obj, nbytes
        self.promote, self.demote = promote, demote


class Residency:
    """Promote streamed layers while VRAM is spare, demote them when it is not.

    Items are promoted in priority order (trunk layers run on every decode pass, the
    ViT once per frame, the embedding table only on lookups) and demoted in reverse.
    The margin is never spent, so activations and the game's own growth have room.
    """

    PROMOTE_HEADROOM = 1 << 28     # spare bytes beyond the margin before another layer moves up

    def __init__(self, margin=MARGIN, cap=None):
        self.items: list[_Item] = []
        self.promoted = 0
        self.margin = margin
        self.cap = cap                 # fixed budget (bytes of this process) or None
        self.lock = threading.Lock()
        self.enabled = False
        self.last_free = None
        self.wddm_spill_risk = False
        self.host_embedding = False
        self.prefetch = False

    def add(self, name, obj, nbytes, promote, demote):
        self.items.append(_Item(name, obj, nbytes, promote, demote))

    def _free(self, *, max_age: float = 0.0):
        self.last_free = vram_free(max_age=max_age)[0]
        if self.cap is not None:
            # A fixed cap also limits this process's own footprint.
            own = torch.cuda.memory_reserved()
            self.last_free = min(self.last_free, self.cap - own)
        return self.last_free

    def promote_initial(self, count):
        """Promote the first ``count`` items at load time: the plan's starting residency.

        They remain ordinary promotable items, so the manager can give them back when
        the game needs the memory.
        """
        for item in self.items[:count]:
            item.promote()
        self.promoted = min(count, len(self.items))
        torch.cuda.synchronize()

    def tick(self):
        """One adjustment round; returns True if anything moved."""
        with self.lock:
            if not self.items:
                return False
            moved = demoted = False
            free = self._free()
            if free < self.margin and self.promoted:
                # Give memory back first: demote enough layers for the shortfall, then
                # release cached allocator blocks once so the driver returns them cleanly.
                need = self.margin + (1 << 27) - free
                while self.promoted and need > 0:
                    item = self.items[self.promoted - 1]
                    item.demote()
                    self.promoted -= 1
                    need -= item.nbytes
                    moved = demoted = True
                if demoted:
                    torch.cuda.empty_cache()
                    while self.promoted and self._free() < self.margin:
                        item = self.items[self.promoted - 1]
                        item.demote()
                        self.promoted -= 1
                        torch.cuda.empty_cache()
            # Never promote in the same round as a demotion: the pressure may return.
            while (not demoted and self.promoted < len(self.items)
                   and free - self.items[self.promoted].nbytes >= self.margin + self.PROMOTE_HEADROOM):
                item = self.items[self.promoted]
                item.promote()
                self.promoted += 1
                moved = True
                free = self._free()
            return moved

    def status(self):
        # Requests and panel polling must never wait for NVML or nvidia-smi.
        free = self.last_free or 0
        streaming = bool(self.items and self.promoted < len(self.items))
        spill_risk = bool(self.wddm_spill_risk or (
            not self.items and self.last_free is not None and free < self.margin))
        host_embedding = self.host_embedding and not (self.items and not streaming)
        mb = config.BYTES_PER_MB
        return {"memory_unit": "MB", "free_mb": free // mb, "margin_mb": self.margin // mb,
                "promoted": self.promoted, "streamable": len(self.items),
                "promoted_bytes_mb": sum(i.nbytes for i in self.items[:self.promoted]) // mb,
                "reserved_mb": torch.cuda.memory_reserved() // mb,
                "mode": "fixed" if self.cap is not None else "dynamic",
                "cuda_graphs": not EAGER,
                "graph_mode": "eager" if EAGER else ("split" if self.host_embedding else "full"),
                "host_embedding": host_embedding,
                "offload_prefetch": self.prefetch,
                "streaming": streaming,
                "wddm_spill_risk": spill_risk}


RESIDENCY = Residency()


def start_residency_manager(engine_lock, interval=1.0):
    """Adjust residency between engine operations; never while a request holds the lock."""
    if RESIDENCY.enabled:
        return
    RESIDENCY.enabled = True

    def loop():
        while True:
            time.sleep(interval)
            if not RESIDENCY.items:
                try:
                    RESIDENCY._free()
                except (OSError, RuntimeError, ValueError, AttributeError, IndexError,
                        subprocess.SubprocessError):
                    pass  # Keep the most recent successful telemetry sample.
                continue
            if not engine_lock.acquire(timeout=interval * 2):
                continue
            try:
                if RESIDENCY.tick():
                    s = RESIDENCY.status()
                    print(f"[offload] {s['promoted']}/{s['streamable']} layers on GPU, "
                          f"VRAM free {s['free_mb']} MB (margin {s['margin_mb']} MB)", flush=True)
            except Exception as exc:     # never take the server down over bookkeeping
                print(f"[offload] residency tick failed: {type(exc).__name__}: {exc}", flush=True)
            finally:
                engine_lock.release()

    threading.Thread(target=loop, name="sash-residency", daemon=True).start()


# ── residency plan at load time ────────────────────────────────────────────────

class Plan:
    """What the loader keeps on the GPU, decided from byte counts before anything is loaded.

    The loader only places the base set: what fits beside the executor's own allocations.
    ``Residency`` afterwards promotes streamed layers into whatever VRAM is still spare.
    """

    def __init__(self, *, embed, lm_head, mtp, vit, layers, slot, runtime, vit_slot=0,
                 max_len=None, min_len=None, runtime_bytes=None, alignment=1):
        total = torch.cuda.get_device_properties(torch.cuda.current_device()).total_memory
        gb = config.BYTES_PER_GB
        budget = min(round(FIXED_BUDGET * gb), total) if FIXED_BUDGET is not None else total
        try:
            nvml_free = vram_free()[0]
        except (OSError, AttributeError, ValueError, IndexError, subprocess.SubprocessError):
            nvml_free = None
        try:
            cuda_free = torch.cuda.mem_get_info()[0]
        except RuntimeError:
            if nvml_free is None:
                raise
            cuda_free = nvml_free
        free_now = min(nvml_free, cuda_free) if nvml_free is not None else cuda_free
        effective_limit = min(budget, free_now - MARGIN)
        fixed_reserve = (config.get_float("SASH_RUNTIME_RESERVE_GB")
                         if config.get_str("SASH_RUNTIME_RESERVE_GB") is not None else None)
        hot_weights = lm_head + mtp + vit + sum(layers)
        self.max_len = max_len
        if fixed_reserve is not None:
            reserve = round(fixed_reserve * gb)
        elif runtime_bytes is not None and min_len is not None:
            # Keep the fastest residency mode that fits the minimum cache, then
            # spend its remaining budget on as much context as the model supports.
            resident_weights = hot_weights + embed
            if resident_weights + runtime_bytes(min_len) > effective_limit:
                resident_weights = hot_weights
            if resident_weights + runtime_bytes(max_len) <= effective_limit:
                self.max_len = max_len
            else:
                lo = (min_len + alignment - 1) // alignment
                hi = max_len // alignment
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if resident_weights + runtime_bytes(mid * alignment) <= effective_limit:
                        lo = mid
                    else:
                        hi = mid - 1
                self.max_len = min(max_len, lo * alignment)
            reserve = runtime_bytes(self.max_len)
        else:
            reserve = runtime
        self.offload = hot_weights + reserve > effective_limit
        self.embed_on_gpu = not self.offload and hot_weights + embed + reserve <= effective_limit
        self.vit_on_gpu = True
        self.layer_on_gpu = [True] * len(layers)
        self.streamed_bytes = 0
        self.prefetch = False
        self.budget = budget
        self.total = total
        self.margin = MARGIN
        RESIDENCY.cap = self.budget if FIXED_BUDGET is not None else None
        RESIDENCY.margin = self.margin
        RESIDENCY.host_embedding = not self.embed_on_gpu
        RESIDENCY.prefetch = False
        RESIDENCY.last_free = free_now
        RESIDENCY.wddm_spill_risk = False
        global EAGER
        if not self.offload:
            EAGER = not GRAPHS
            torch.cuda.set_per_process_memory_fraction(self.budget / total)
            if not self.embed_on_gpu:
                print("[offload] Only the embedding table is in host memory; trunk and vision are resident.", flush=True)
            return
        EAGER = True
        if FIXED_BUDGET is not None:
            # Fixed cap: this process stays within it, VRAM beyond it is left alone.
            torch.cuda.set_per_process_memory_fraction(self.budget / total, torch.cuda.current_device())
        else:
            # Dynamic: take what is spare now, keep the margin; the manager revisits.
            torch.cuda.set_per_process_memory_fraction((total - (1 << 28)) / total, torch.cuda.current_device())
        room = effective_limit - lm_head - mtp - slot - vit_slot - reserve
        # The embedding table is looked up on the CPU and the ViT runs once per frame,
        # so trunk layers (used on every decode pass) get the VRAM first.
        def resident_prefix(available):
            count = 0
            for nbytes in layers:
                if nbytes > available:
                    break
                available -= nbytes
                count += 1
            return count, available

        resident, remaining = resident_prefix(room)
        # A spare staging slot helps a long streamed suffix. Keep the single
        # slot for short suffixes or when its duplicate would consume the budget.
        if len(layers) - resident > resident and room >= slot > 0:
            prefetched, left = resident_prefix(room - slot)
            if prefetched >= resident - 2:
                resident, remaining, self.prefetch = prefetched, left, True
        RESIDENCY.prefetch = self.prefetch
        self.layer_on_gpu = [i < resident for i in range(len(layers))]
        self.streamed_bytes = sum(layers[resident:])
        self.vit_on_gpu = resident == len(layers) and vit <= remaining
        print(f"[offload] VRAM free {free_now / gb:.2f} of {total / gb:.2f} GB at load; "
              f"{sum(self.layer_on_gpu)}/{len(layers)} trunk layers on GPU, "
              f"ViT {'on GPU' if self.vit_on_gpu else 'streamed'}, embedding in host memory; "
              f"streaming {self.streamed_bytes / gb:.2f} GB per trunk pass"
              + (" (fixed cap)" if FIXED_BUDGET is not None
                 else f"; the rest is promoted while {self.margin / gb:.3g} GB stays free"),
              flush=True)

    @property
    def eager(self):
        return EAGER


def register(w):
    """Hand the loader's streamed tensors to the residency manager, in priority order."""
    for i, lw in enumerate(w.layers):
        if getattr(lw, "_streamed", None) is not None:
            RESIDENCY.add(f"layer{i}", lw, lw._streamed.tpl.nbytes,
                          lambda lw=lw: lw._streamed.promote(lw), lambda lw=lw: lw._streamed.bind(lw))
    if w.vit is not None:
        for i, vb in enumerate(w.vit.blocks):
            if getattr(vb, "_streamed", None) is not None:
                RESIDENCY.add(f"vit{i}", vb, vb._streamed.tpl.nbytes,
                              lambda vb=vb: vb._streamed.promote(vb), lambda vb=vb: vb._streamed.bind(vb))
    if not w.embed.is_cuda:
        w._embed_host = w.embed
        RESIDENCY.add("embedding", w, w.embed.numel() * w.embed.element_size(),
                      lambda: setattr(w, "embed", w._embed_host.to("cuda")),
                      lambda: setattr(w, "embed", w._embed_host))
