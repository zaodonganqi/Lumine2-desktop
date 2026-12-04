"""Windows panel labels and GPU presets backed by the SASH configuration registry."""
import json
import math
import os
import site

from . import config


PROFILE_ENV = "LUMINE_DESKTOP_MODEL_PROFILES"
BLACKWELL_DEPS_ENV = "LUMINE_BLACKWELL_DEPS"
AUTO_CONTEXT_ENV = "LUMINE_DESKTOP_AUTO_CONTEXT"
CAPABILITIES = {"40": (8, 9), "50": (12, 0)}
PROFILES = tuple(CAPABILITIES)
DESKTOP_MAX_LEN = config.get_int("MAX_LEN", environ={})
DESKTOP_DRAFT_DEFAULTS = {
    "DRAFT_VOCAB": "off", "REASONING_DRAFT_VOCAB": "off",
    "PHASE_ADAPTIVE_DRAFT": "0", "MTP_ACTION_GRAMMAR": "0",
}
OPTIMIZATIONS = ("SASH_CUDA_GRAPHS", "UNIFIED_DECODE_GRAPH", "FUSED_FP8_DECODE", "VIT_FP8_OPT")
MEMORY_SETTINGS = frozenset(("SASH_FREE_MARGIN_GB", "SASH_GPU_BUDGET_GB", "SASH_RUNTIME_RESERVE_GB"))

GROUPS = {
    config.HARDWARE: "显存与加速",
    config.MODEL: "模型与容量",
    config.CONTEXT: "上下文与思考",
    config.SAMPLING: "采样",
    config.MTP: "推测解码",
    config.ACTION: "动作校验",
    config.SERVER: "服务资源",
    config.PARALLEL: "张量并行",
    config.DEBUG: "诊断",
}

EN_GROUPS = {
    config.HARDWARE: "Memory and acceleration",
    config.MODEL: "Model and capacity",
    config.CONTEXT: "Context and reasoning",
    config.SAMPLING: "Sampling",
    config.MTP: "Speculative decoding",
    config.ACTION: "Action validation",
    config.SERVER: "Server resources",
    config.PARALLEL: "Tensor parallelism",
    config.DEBUG: "Diagnostics",
}

LABELS = {
    "SASH_CUDA_GRAPHS": ("CUDA Graph", "显存够用时，以图重放减少重复调度。"),
    "UNIFIED_DECODE_GRAPH": ("统一解码图", "把草稿、校验和回滚合在一次图重放中。"),
    "FUSED_FP8_DECODE": ("FP8 融合解码", "权重驻留显存时，用融合算子加快解码。"),
    "VIT_FP8_OPT": ("FP8 视觉编码", "视觉权重驻留显存时，用 FP8 加快读图。"),
    "KV_CACHE_DTYPE": ("KV 缓存精度", "FP8 更省显存，BF16 保留更高精度。"),
    "ATTENTION_BACKEND": ("注意力后端", "自动选择可用实现，FA2 需要安装 FlashAttention。"),
    "FUSED_DECODE_NSPLIT": ("解码 KV 分块", "把长历史分几段并行读取。"),
    "GDN_PREFILL_GVA": ("GDN 分组预填充", "按值分组处理一批输入。"),
    "SASH_FREE_MARGIN_GB": ("显存安全余量", "给游戏和系统预留的显存（GB）。"),
    "SASH_GPU_BUDGET_GB": ("固定显存预算", "限制模型可用显存（GB），留空则动态分配。"),
    "SASH_RUNTIME_RESERVE_GB": ("推理显存预留", "给临时计算预留的显存（GB），留空自动估算。"),
    "SM90_FA3_KV": ("Hopper 连续 FP8 缓存", "Hopper 使用连续缓存和 FA3 预填充。"),
    "SM90_FP8_NSPLIT": ("Hopper 解码分块", "Hopper 读取历史缓存时的并行段数。"),
    "MODEL_PATH": ("模型权重目录", "通过「环境与模型」导入或下载权重。"),
    "MAX_LEN": ("上下文长度", "1K 为 1,024 token。留空按可用显存自动选择。"),
    "TRAIN_LEN": ("训练上下文长度", "位置编码所参考的训练长度，通常保持原值。"),
    "ACTION_WINDOW_FRAMES": ("画面保留帧数", "最多记住多少帧画面，留空按推理模式决定。"),
    "REASONING_HISTORY_ROUNDS": ("思考保留轮数", "保留最近几轮思考，设为 0 则清空历史。"),
    "FORCE_THINKING_STEPS": ("强制思考间隔", "连续几步没思考时强制思考，0 可关闭。"),
    "ASYNC_CONTEXT_COMPACT": ("异步上下文整理", "先返回动作，再在后台收拾旧缓存。"),
    "REASONING_REFRESH_EVERY": ("思考缓存重建间隔", "每隔几轮思考重建缓存，0 可关闭。"),
    "VISION_FEATURE_CACHE": ("视觉特征缓存", "复用处理过的同一帧画面。"),
    "VISION_CACHE_MAX_ENTRIES": ("视觉缓存容量", "最多记住多少张处理过的画面。"),
    "REASONING_TEMPERATURE": ("思考采样温度", "越低越集中，越高越多样。"),
    "REASONING_TOP_P": ("思考采样 Top-p", "只在累计概率达到阈值的词里选，1 不过滤。"),
    "ACTION_TEMPERATURE": ("动作采样温度", "越低越偏向最有把握的动作。"),
    "ACTION_TOP_P": ("动作采样 Top-p", "限制动作候选范围，1 不过滤。"),
    "PHASE_TOP_P_IMPL": ("Top-p 计算后端", "选择候选概率的计算方式。"),
    "DRAFT_VOCAB": ("动作草稿词表", "留空使用完整词表。可手动指定候选词表文件。"),
    "REASONING_DRAFT_VOCAB": ("思考草稿词表", "留空使用完整词表。启用分阶段草稿词表后可指定候选词表文件。"),
    "PHASE_ADAPTIVE_DRAFT": ("分阶段草稿词表", "先指定动作草稿词表，再开启分阶段使用。"),
    "MTP_REASONING_TEMPERATURE": ("思考草稿温度", "控制思考草稿候选的多样程度。"),
    "MTP_ACTION_TEMPERATURE": ("动作草稿温度", "控制动作草稿候选的多样程度。"),
    "MTP_REASONING_HOPS": ("思考草稿步数", "每次先猜 2 步或 3 步，再交给主模型核对。"),
    "MTP_ROLLBACK": ("草稿缓存回滚", "草稿被拒绝后，清掉由它产生的缓存。"),
    "MTP_LOCAL_PREFILL": ("草稿局部预填充", "草稿只预读最近一段提示词。"),
    "MTP_LOCAL_MAX_CHUNK": ("草稿预读长度", "局部预填充最多读多少个 token。"),
    "MTP_KV_LEN": ("草稿缓存容量", "草稿解码可保留的缓存条目数。"),
    "ACTION_GRAMMAR": ("动作语法约束", "生成时限制为可识别的键鼠动作格式。"),
    "GRAMMAR_SPARSE_HEAD": ("语法稀疏输出头", "只计算语法允许的候选，减少无用计算。"),
    "MTP_ACTION_GRAMMAR": ("草稿动作语法", "动作草稿也遵守同一套格式。"),
    "ACTION_FORMAT_GUARD": ("输出格式校验", "发现格式错误时重新生成。"),
    "MAX_DECODE_RETRIES": ("格式重试次数", "单轮生成格式错误时最多重试几次。"),
    "SERVER_MAX_OUTPUT_TOKENS": ("单轮输出上限", "给每次生成设 token 上限，0 为不限。"),
    "ALLOW_CONTEXT_IMAGE_ECHO": ("上下文图像回传", "允许请求方取回模型缓存的原始画面。"),
    "OMP_NUM_THREADS": ("CPU 线程数", "推理和图像处理使用的 CPU 线程。"),
    "SKIP_ENGINE_WARMUP": ("跳过内核预热", "缩短启动，首次推理时再编译内核。"),
    "TP_SIZE": ("张量并行卡数", "此预设在一张显卡上执行。"),
    "TP2_ALLOW_ANY_PAIR": ("双卡配对放宽", "允许支持 GPU 对等访问的其他双卡拓扑。"),
    "TP2_ALLOW_PCIE_NV12_PAIR": ("PCIe NV12 配对", "允许被识别为 NV12 的 PCIe 双卡组合。"),
    "TP2_SHARD_VIT": ("视觉模型双卡分片", "把视觉模型拆到两张卡上执行。"),
    "TP2_P2P_STRICT_FENCE": ("双卡严格同步", "在双卡结果归并时加上系统内存同步。"),
    "TP_RANK": ("并行进程编号", "运行时给每张卡的工作进程分配编号。"),
    "STRICT_NO_POST_WARMUP_JIT": ("预热后编译检查", "预热后遇到新编译就报错，便于排查。"),
    "SPEC_DIAG": ("草稿解码诊断", "记录草稿每一步的详细数据。"),
    "VISION_CACHE_AUDIT": ("视觉缓存核验", "用重新计算的结果核对每次缓存命中。"),
}

EN_LABELS = {
    "SASH_CUDA_GRAPHS": ("CUDA Graph", "Replay graphs to reduce scheduling overhead when VRAM allows."),
    "UNIFIED_DECODE_GRAPH": ("Unified decode graph", "Run drafting, validation and rollback in one graph replay."),
    "FUSED_FP8_DECODE": ("Fused FP8 decoding", "Use fused kernels when model weights are resident in VRAM."),
    "VIT_FP8_OPT": ("FP8 vision encoding", "Use FP8 to encode frames when vision weights are resident in VRAM."),
    "KV_CACHE_DTYPE": ("KV cache precision", "FP8 uses less VRAM. BF16 preserves more precision."),
    "ATTENTION_BACKEND": ("Attention backend", "Auto picks a supported backend. FA2 requires FlashAttention."),
    "FUSED_DECODE_NSPLIT": ("KV decode splits", "Read long histories in parallel segments."),
    "GDN_PREFILL_GVA": ("Grouped GDN prefill", "Process a batch of inputs in value groups."),
    "SASH_FREE_MARGIN_GB": ("Free VRAM margin", "VRAM to leave for the game and system, in GB."),
    "SASH_GPU_BUDGET_GB": ("Fixed VRAM budget", "Limit the model’s VRAM in GB. Leave blank to allocate dynamically."),
    "SASH_RUNTIME_RESERVE_GB": ("Inference VRAM reserve", "Temporary workspace in GB. Leave blank to estimate automatically."),
    "SM90_FA3_KV": ("Hopper contiguous FP8 cache", "Use a contiguous KV cache and FA3 prefill on Hopper."),
    "SM90_FP8_NSPLIT": ("Hopper decode splits", "Parallel segments used to read the KV history on Hopper."),
    "MODEL_PATH": ("Model folder", "Import or download weights on the Setup and model page."),
    "MAX_LEN": ("Context length", "1K is 1,024 tokens. Leave blank to choose based on available VRAM."),
    "TRAIN_LEN": ("Training context length", "Context used to train the position encoding. Normally leave the default."),
    "ACTION_WINDOW_FRAMES": ("Frames to keep", "Maximum frames retained in context. Leave blank to use the mode’s default."),
    "REASONING_HISTORY_ROUNDS": ("Reasoning rounds to keep", "Keep this many recent reasoning rounds. Use 0 to clear history."),
    "FORCE_THINKING_STEPS": ("Forced reasoning interval", "Force reasoning after this many steps without it. Use 0 to disable."),
    "ASYNC_CONTEXT_COMPACT": ("Async context compaction", "Return the action first and trim old cache entries in the background."),
    "REASONING_REFRESH_EVERY": ("Reasoning cache refresh", "Rebuild the cache after this many reasoning rounds. Use 0 to disable."),
    "VISION_FEATURE_CACHE": ("Vision feature cache", "Reuse features when the same frame is processed again."),
    "VISION_CACHE_MAX_ENTRIES": ("Vision cache capacity", "Maximum number of processed frames to keep."),
    "REASONING_TEMPERATURE": ("Reasoning temperature", "Lower values focus on likely tokens. Higher values produce more varied reasoning."),
    "REASONING_TOP_P": ("Reasoning top-p", "Sample tokens from the most probable set up to this threshold. Use 1 to disable filtering."),
    "ACTION_TEMPERATURE": ("Action temperature", "Lower values favor more likely actions."),
    "ACTION_TOP_P": ("Action top-p", "Limit the action candidates by cumulative probability. Use 1 to disable filtering."),
    "PHASE_TOP_P_IMPL": ("Top-p backend", "Choose how candidate probabilities are evaluated."),
    "DRAFT_VOCAB": ("Action draft vocabulary", "Use the full vocabulary by default. Enter a path to use a custom shortlist."),
    "REASONING_DRAFT_VOCAB": ("Reasoning draft vocabulary", "Use the full vocabulary by default. A custom shortlist requires phase-specific drafts."),
    "PHASE_ADAPTIVE_DRAFT": ("Phase-specific draft vocabularies", "Set an action draft shortlist before enabling phase-specific drafts."),
    "MTP_REASONING_TEMPERATURE": ("Reasoning draft temperature", "Controls the variety of draft reasoning candidates."),
    "MTP_ACTION_TEMPERATURE": ("Action draft temperature", "Controls the variety of draft action candidates."),
    "MTP_REASONING_HOPS": ("Reasoning draft steps", "Draft two or three steps before the main model checks them."),
    "MTP_ROLLBACK": ("Draft cache rollback", "Clear cache entries produced by rejected drafts."),
    "MTP_LOCAL_PREFILL": ("Local draft prefill", "Prefill the draft from the most recent prompt tokens."),
    "MTP_LOCAL_MAX_CHUNK": ("Draft prefill length", "Maximum tokens read during local prefill."),
    "MTP_KV_LEN": ("Draft cache capacity", "Number of entries the draft decoder can keep."),
    "ACTION_GRAMMAR": ("Action grammar", "Constrain output to recognized keyboard and mouse actions."),
    "GRAMMAR_SPARSE_HEAD": ("Sparse grammar head", "Evaluate only candidates allowed by the action grammar."),
    "MTP_ACTION_GRAMMAR": ("Draft action grammar", "Apply the same grammar to draft actions."),
    "ACTION_FORMAT_GUARD": ("Output format validation", "Regenerate replies that fail format checks."),
    "MAX_DECODE_RETRIES": ("Format retry limit", "Maximum retries per reply when its format is invalid."),
    "SERVER_MAX_OUTPUT_TOKENS": ("Output token limit", "Limit tokens per response. Use 0 for no limit."),
    "ALLOW_CONTEXT_IMAGE_ECHO": ("Return cached frames", "Allow the requester to retrieve original frames cached by the model."),
    "OMP_NUM_THREADS": ("CPU threads", "Threads used for inference and image processing."),
    "SKIP_ENGINE_WARMUP": ("Skip kernel warmup", "Start faster by compiling kernels during the first inference."),
    "TP_SIZE": ("Tensor-parallel GPUs", "This preset runs on one GPU."),
    "TP2_ALLOW_ANY_PAIR": ("Allow more GPU pairs", "Allow other two-GPU layouts that support peer access."),
    "TP2_ALLOW_PCIE_NV12_PAIR": ("PCIe NV12 pairing", "Allow two-GPU PCIe combinations reported as NV12."),
    "TP2_SHARD_VIT": ("Shard vision across GPUs", "Split the vision model across two GPUs."),
    "TP2_P2P_STRICT_FENCE": ("Strict peer synchronization", "Synchronize through system memory when merging results from both GPUs."),
    "TP_RANK": ("Tensor-parallel rank", "A rank is assigned to each GPU worker when the model starts."),
    "STRICT_NO_POST_WARMUP_JIT": ("Check for late compilation", "Report an error on new compilation after warmup."),
    "SPEC_DIAG": ("Draft decoding diagnostics", "Record diagnostic data for each draft step."),
    "VISION_CACHE_AUDIT": ("Audit vision cache", "Recompute vision features to verify each cache hit."),
}

READ_ONLY = {
    "MODEL_PATH": "随模型导入设置", "TP_SIZE": "单卡", "TP_RANK": "自动",
    "SM90_FA3_KV": "仅 Hopper", "SM90_FP8_NSPLIT": "仅 Hopper",
    "TP2_ALLOW_ANY_PAIR": "仅双卡模式", "TP2_ALLOW_PCIE_NV12_PAIR": "仅双卡模式",
    "TP2_SHARD_VIT": "仅双卡模式", "TP2_P2P_STRICT_FENCE": "仅双卡模式",
}
BLACKWELL_ONLY = frozenset(OPTIMIZATIONS[1:])
CHOICES = {
    "KV_CACHE_DTYPE": (("fp8", "FP8"), ("bf16", "BF16")),
    "ATTENTION_BACKEND": (("", "自动"), ("portable", "Triton"), ("fa2", "FlashAttention 2")),
    "PHASE_TOP_P_IMPL": (("auto", "自动"), ("torch", "PyTorch"),
                         ("segmented", "分段选择"), ("bf16_histogram", "BF16 直方图")),
    "MTP_REASONING_HOPS": ((2, "2 步"), (3, "3 步")),
}
EN_CONTROL_LABELS = {
    "随模型导入设置": "Set when importing the model",
    "单卡": "Single GPU",
    "自动": "Auto",
    "仅 Hopper": "Hopper only",
    "仅双卡模式": "Dual GPU only",
    "分段选择": "Segmented",
    "BF16 直方图": "BF16 histogram",
    "2 步": "2 steps",
    "3 步": "3 steps",
}
MINIMUMS = {
    "MAX_LEN": 1024, "TRAIN_LEN": 1, "ACTION_WINDOW_FRAMES": 1, "REASONING_HISTORY_ROUNDS": 0,
    "REASONING_REFRESH_EVERY": 0, "VISION_CACHE_MAX_ENTRIES": 1, "MTP_LOCAL_MAX_CHUNK": 1,
    "MTP_KV_LEN": 1, "MAX_DECODE_RETRIES": 0, "SERVER_MAX_OUTPUT_TOKENS": 0,
    "OMP_NUM_THREADS": 1, "FUSED_DECODE_NSPLIT": 1, "SASH_FREE_MARGIN_GB": 0.25,
    "SASH_GPU_BUDGET_GB": 0.25, "SASH_RUNTIME_RESERVE_GB": 0,
}
MAXIMUMS = {"SASH_FREE_MARGIN_GB": 8.6, "MAX_LEN": 131072, "FUSED_DECODE_NSPLIT": 128}
POSITIVE = {key for key in LABELS if key.endswith(("TEMPERATURE", "TOP_P"))}
MAXIMUMS.update({key: 1 for key in POSITIVE if key.endswith("TOP_P")})


def profile_for(capability):
    return next((name for name, value in CAPABILITIES.items() if value == capability), None)


def groups(locale="zh-CN"):
    group_labels, labels = (EN_GROUPS, EN_LABELS) if locale == "en-US" else (GROUPS, LABELS)
    controls = EN_CONTROL_LABELS if locale == "en-US" else {}
    preferred = {key: index for index, key in enumerate((
        "MAX_LEN", "SASH_FREE_MARGIN_GB", "KV_CACHE_DTYPE", *OPTIMIZATIONS))}
    fields = sorted(config.SETTINGS, key=lambda item: (
        preferred.get(item.name, len(preferred)), item.name in READ_ONLY, item.advanced))
    return [dict(key=group, title=title, fields=[dict(
        key=s.name, kind=s.kind, title=labels[s.name][0], subtitle=labels[s.name][1],
        read_only=controls.get(READ_ONLY.get(s.name), READ_ONLY.get(s.name)), blackwell_only=s.name in BLACKWELL_ONLY,
        choices=[dict(value=value, label=controls.get(label, label)) for value, label in CHOICES.get(s.name, ())],
        min=MINIMUMS.get(s.name), max=MAXIMUMS.get(s.name),
    ) for s in fields if (config.HARDWARE if s.name == "MAX_LEN" else s.group) == group])
            for group, title in group_labels.items()]


def defaults(profile):
    getters = {"bool": config.get_bool, "int": config.get_int, "float": config.get_float, "str": config.get_str}
    values = {s.name: (getters[s.kind](s.name, environ=DESKTOP_DRAFT_DEFAULTS)
                       if s.default is not None and s.kind != "path" else None)
              for s in config.SETTINGS}
    values.update(config.architecture_flags(CAPABILITIES[profile], environ={}))
    values["MAX_LEN"] = None
    return values


def _checked_value(key, value, profile, locale):
    english = locale == "en-US"
    if key not in LABELS or key in READ_ONLY or (profile != "50" and key in BLACKWELL_ONLY):
        raise ValueError("This setting cannot be changed in this preset." if english else "此预设无法更改该设置项")
    title = (EN_LABELS if english else LABELS)[key][0]
    kind = config.BY_NAME[key].kind
    if key in CHOICES:
        if type(value) in (int, str) and any(value == choice for choice, _ in CHOICES[key]):
            return value
    elif kind == "bool" and type(value) is bool:
        return value
    elif kind == "path" and isinstance(value, str) and len(value) <= 2048 and "\x00" not in value:
        return value.strip()
    elif (kind == "int" and type(value) is int) or (kind == "float" and type(value) in (int, float)):
        if (abs(value) <= 2**31 - 1 and math.isfinite(value)
                and MINIMUMS.get(key, -math.inf) <= value <= MAXIMUMS.get(key, math.inf)
                and (key not in POSITIVE or value > 0)):
            return value
    raise ValueError(f"The value for {title} is out of range or invalid." if english else f"「{title}」的值超出允许范围或格式不正确")


def checked_profiles(values, *, locale="zh-CN"):
    if not isinstance(values, dict) or set(values) != set(PROFILES):
        raise ValueError("Provide both RTX 40 and RTX 50 series profiles." if locale == "en-US" else "请提供 40 系与 50 系两套设置")
    result = {}
    for profile, fields in values.items():
        if not isinstance(fields, dict):
            raise ValueError("Invalid model settings format." if locale == "en-US" else "模型设置格式不正确")
        result[profile] = {key: _checked_value(key, value, profile, locale) for key, value in fields.items()}
    return result


def _apply_draft_defaults(environ):
    for name, value in DESKTOP_DRAFT_DEFAULTS.items():
        environ.setdefault(name, value)
    # Older profiles could enable these switches with the built-in action shortlist.
    if config.is_disabled(environ["DRAFT_VOCAB"]):
        environ["PHASE_ADAPTIVE_DRAFT"] = "0"
    if not config.get_bool("PHASE_ADAPTIVE_DRAFT", environ=environ):
        environ["REASONING_DRAFT_VOCAB"] = "off"
        environ["MTP_ACTION_GRAMMAR"] = "0"


def apply_profile(environ, capability, profiles, explicit=()):
    profile = profile_for(capability)
    overrides = checked_profiles(profiles)[profile] if profile is not None else {}
    environ.pop(AUTO_CONTEXT_ENV, None)
    if "MAX_LEN" not in explicit and "MAX_LEN" not in overrides:
        environ["MAX_LEN"] = str(DESKTOP_MAX_LEN)
        environ[AUTO_CONTEXT_ENV] = "1"
    if profile is not None and "SASH_FREE_MARGIN_GB" not in explicit:
        environ.pop("SASH_FREE_MARGIN_GB", None)
    for key, value in overrides.items():
        if key not in explicit:
            environ[key] = str(int(value) if type(value) is bool else value)
    _apply_draft_defaults(environ)
    return profile


def apply_launcher_settings():
    """Select settings using the CUDA device the server will actually use."""
    raw = os.environ.pop(PROFILE_ENV, None)
    if raw is None:
        if os.environ.get("LUMINE_HOME"):
            _apply_draft_defaults(os.environ)
        return
    import torch
    if not torch.cuda.is_available():
        return
    payload = json.loads(raw)
    profile = apply_profile(os.environ, torch.cuda.get_device_capability(), payload["profiles"], payload["explicit"])
    blackwell_deps = os.environ.get(BLACKWELL_DEPS_ENV)
    if profile == "50" and blackwell_deps:
        site.addsitedir(blackwell_deps)
    if profile:
        print(f"[模型设置] {torch.cuda.get_device_name()} · {profile} 系预设", flush=True)
