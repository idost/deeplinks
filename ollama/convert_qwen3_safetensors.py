#!/usr/bin/env python3
"""DeepLinks Qwen3 safetensors -> f16 GGUF, no torch/transformers.

Reads the MLX-fused Qwen3 folder (config.json, *.safetensors, tokenizer.json)
with a manual safetensors parser + numpy, and writes GGUF via the vendored
gguf-py. 2D weights -> f16, 1D norms -> f32 (same as llama.cpp converter).

MLX affine-quantized weights (the usual mlx-community 4-bit layout) are
dequantized here: `.weight` is U32-packed codes (element 0 in the least
significant bits, per MLX docs), with per-group `.scales` / `.biases`
siblings; value = code * scale + bias for each group of `group_size`
consecutive elements along the last axis.
"""
import argparse, json, re, struct, sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "vendor" / "llama.cpp-b6500" / "gguf-py"))
import gguf  # noqa: E402

DTYPES = {"F64": np.float64, "F32": np.float32, "F16": np.float16,
          "I64": np.int64, "I32": np.int32, "I16": np.int16, "I8": np.int8,
          "U64": np.uint64, "U32": np.uint32, "U16": np.uint16,
          "U8": np.uint8, "BOOL": bool}


class SafetensorsFile:
    """Manual safetensors reader: 8-byte header len + JSON header + raw data."""
    def __init__(self, path: Path):
        self.path = path
        with open(path, "rb") as f:
            (n,) = struct.unpack("<Q", f.read(8))
            self.header = json.loads(f.read(n))
        self.data_start = 8 + n
        self.header.pop("__metadata__", None)

    def names(self):
        return list(self.header)

    def load(self, name: str) -> np.ndarray:
        info = self.header[name]
        shape, dtype = info["shape"], info["dtype"]
        start, end = info["data_offsets"]
        count = int(np.prod(shape)) if shape else 1
        with open(self.path, "rb") as f:
            f.seek(self.data_start + start)
            raw = f.read(end - start)
        if dtype == "BF16":  # widen to f32 exactly
            u = np.frombuffer(raw, dtype=np.uint16).astype(np.uint32) << 16
            arr = u.view(np.float32)
        elif dtype in DTYPES:
            arr = np.frombuffer(raw, dtype=DTYPES[dtype]).astype(np.float32) \
                if dtype.startswith("F") else np.frombuffer(raw, dtype=DTYPES[dtype])
        else:
            raise ValueError(f"unsupported safetensors dtype {dtype} for {name}")
        if arr.size != count:
            raise ValueError(f"{name}: {arr.size} elements, shape {shape} wants {count}")
        return arr.reshape(shape)


def collect_tensors(src: Path):
    files = sorted(src.glob("*.safetensors"))
    if not files:
        raise SystemExit(f"ERROR: no .safetensors in {src}")
    index = {}
    for p in files:
        sf = SafetensorsFile(p)
        for name in sf.names():
            if name in index:
                raise SystemExit(f"ERROR: duplicate tensor {name}")
            index[name] = sf
    return index


def quant_params(cfg, module: str, packed_shape, scales_shape, want_shape):
    """(bits, group_size) for one MLX affine-quantized tensor.

    config.json carries {"quantization": {"group_size": 64, "bits": 4}}
    (newer mlx-lm may nest per-module overrides under module-path keys).
    Anything missing is inferred from the tensor shapes, which determine
    both values uniquely given the expected logical shape.
    """
    q = cfg.get("quantization") or cfg.get("quantization_config") or {}
    if isinstance(q, dict):
        # Per-module override: longest key that prefixes this module path.
        best = None
        for key, val in q.items():
            if isinstance(val, dict) and (module == key or
                                          module.startswith(key + ".")):
                if best is None or len(key) > len(best[0]):
                    best = (key, val)
        if best is not None:
            q = {**{k: v for k, v in q.items() if not isinstance(v, dict)},
                 **best[1]}
    bits = q.get("bits") if isinstance(q, dict) else None
    group_size = q.get("group_size") if isinstance(q, dict) else None
    if want_shape is not None and packed_shape[-1]:
        # packed_last = K * bits / 32  ->  bits = packed_last * 32 / K
        num = packed_shape[-1] * 32
        inferred_bits = num // want_shape[-1] if num % want_shape[-1] == 0 else None
        if bits is None:
            bits = inferred_bits
        elif inferred_bits is not None and bits != inferred_bits:
            raise SystemExit(
                f"ERROR: {module}: config bits={bits} but packed shape "
                f"{packed_shape} vs logical {want_shape} implies {inferred_bits}")
    if group_size is None and want_shape is not None and scales_shape[-1]:
        if want_shape[-1] % scales_shape[-1] == 0:
            group_size = want_shape[-1] // scales_shape[-1]
    if bits is None or group_size is None:
        raise SystemExit(
            f"ERROR: {module}: cannot determine MLX quantization bits/group_size "
            f"(config quantization={cfg.get('quantization')!r}, packed "
            f"{packed_shape}, scales {scales_shape}, logical {want_shape})")
    return int(bits), int(group_size)


def _unpack_codes(packed: np.ndarray, bits: int) -> np.ndarray:
    """U32-packed MLX codes -> uint32 codes, last axis expanded.

    MLX packs element 0 in the least significant bits. Widths dividing 32
    (1/2/4/8/16) are fixed slots per word; 3/5/6 are an LSB-first bit stream.
    """
    if 32 % bits == 0:
        per = 32 // bits
        shifts = np.arange(0, 32, bits, dtype=np.uint32)
        codes = (packed[..., None] >> shifts) & np.uint32((1 << bits) - 1)
        return codes.reshape(*packed.shape[:-1], packed.shape[-1] * per)
    # Generic LSB-first bit stream across the row's words.
    flat = packed.reshape(-1, packed.shape[-1])
    stream = np.unpackbits(flat.astype("<u4").view(np.uint8), axis=1,
                            bitorder="little")
    n = stream.shape[1] // bits
    stream = stream[:, :n * bits].reshape(-1, n, bits)
    weights = (1 << np.arange(bits)).astype(np.uint32)
    codes = (stream.astype(np.uint32) * weights).sum(axis=2)
    return codes.reshape(*packed.shape[:-1], n)


def dequantize_affine(packed, scales, biases, bits, group_size,
                      want_shape=None, name="?"):
    """MLX affine dequantization -> float16 array of the logical shape.

    value = code * scale[group] + bias[group], groups of `group_size`
    consecutive elements along the last axis. Computed in float32, stored
    float16, in row chunks so the 151936x2560 embedding never materializes
    a float32 copy.
    """
    if packed.dtype != np.uint32:
        raise SystemExit(f"ERROR: {name}: quantized weight dtype "
                         f"{packed.dtype}, expected uint32")
    logical_last = packed.shape[-1] * 32 // bits
    if want_shape is not None and tuple(want_shape[:-1]) != tuple(packed.shape[:-1]):
        raise SystemExit(f"ERROR: {name}: packed shape {packed.shape} does not "
                         f"match logical shape {want_shape}")
    if want_shape is not None and want_shape[-1] != logical_last:
        raise SystemExit(f"ERROR: {name}: packed last dim {packed.shape[-1]} at "
                         f"{bits} bits gives {logical_last} elements, "
                         f"expected {want_shape[-1]}")
    if logical_last % group_size:
        raise SystemExit(f"ERROR: {name}: logical last dim {logical_last} not "
                         f"divisible by group_size {group_size}")
    groups = logical_last // group_size
    for label, arr in (("scales", scales), ("biases", biases)):
        if tuple(arr.shape) != tuple(packed.shape[:-1]) + (groups,):
            raise SystemExit(f"ERROR: {name}: {label} shape {arr.shape}, "
                             f"expected {tuple(packed.shape[:-1]) + (groups,)}")
    rows = int(np.prod(packed.shape[:-1])) if packed.ndim > 1 else 1
    packed2 = packed.reshape(rows, packed.shape[-1])
    scales2 = scales.reshape(rows, groups).astype(np.float32)
    biases2 = biases.reshape(rows, groups).astype(np.float32)
    out = np.empty((rows, logical_last), dtype=np.float16)
    # ~64M elements per chunk keeps temporaries near 256 MB.
    chunk = max(1, (64 << 20) // max(1, logical_last))
    for r0 in range(0, rows, chunk):
        r1 = min(rows, r0 + chunk)
        codes = _unpack_codes(packed2[r0:r1], bits).astype(np.float32)
        codes = codes.reshape(r1 - r0, groups, group_size)
        codes *= scales2[r0:r1, :, None]
        codes += biases2[r0:r1, :, None]
        out[r0:r1] = codes.reshape(r1 - r0, logical_last).astype(np.float16)
    return out.reshape(tuple(packed.shape[:-1]) + (logical_last,))


LAYER_MAP = {
    "input_layernorm.weight": "attn_norm.weight",
    "self_attn.q_proj.weight": "attn_q.weight",
    "self_attn.q_norm.weight": "attn_q_norm.weight",
    "self_attn.k_proj.weight": "attn_k.weight",
    "self_attn.k_norm.weight": "attn_k_norm.weight",
    "self_attn.v_proj.weight": "attn_v.weight",
    "self_attn.o_proj.weight": "attn_output.weight",
    "post_attention_layernorm.weight": "ffn_norm.weight",
    "mlp.gate_proj.weight": "ffn_gate.weight",
    "mlp.down_proj.weight": "ffn_down.weight",
    "mlp.up_proj.weight": "ffn_up.weight",
}


def map_name(name: str):
    n = name
    for prefix in ("model.", "language_model."):
        if n.startswith(prefix):
            n = n[len(prefix):]
    if n == "embed_tokens.weight":
        return "token_embd.weight"
    if n == "norm.weight":
        return "output_norm.weight"
    if n == "lm_head.weight":
        return "output.weight"
    m = re.fullmatch(r"layers\.(\d+)\.(.+)", n)
    if m and m.group(2) in LAYER_MAP:
        return f"blk.{m.group(1)}.{LAYER_MAP[m.group(2)]}"
    return None


def expected_shapes(cfg):
    h, ff = cfg["hidden_size"], cfg["intermediate_size"]
    heads, kv = cfg["num_attention_heads"], cfg["num_key_value_heads"]
    hd = cfg.get("head_dim", h // heads)
    exp = {"token_embd.weight": (cfg["vocab_size"], h),
           "output_norm.weight": (h,)}
    if not cfg.get("tie_word_embeddings", False):
        exp["output.weight"] = (cfg["vocab_size"], h)
    for i in range(cfg["num_hidden_layers"]):
        b = f"blk.{i}."
        exp[b + "attn_norm.weight"] = (h,)
        exp[b + "attn_q.weight"] = (heads * hd, h)
        exp[b + "attn_q_norm.weight"] = (hd,)
        exp[b + "attn_k.weight"] = (kv * hd, h)
        exp[b + "attn_k_norm.weight"] = (hd,)
        exp[b + "attn_v.weight"] = (kv * hd, h)
        exp[b + "attn_output.weight"] = (h, heads * hd)
        exp[b + "ffn_norm.weight"] = (h,)
        exp[b + "ffn_gate.weight"] = (ff, h)
        exp[b + "ffn_down.weight"] = (h, ff)
        exp[b + "ffn_up.weight"] = (ff, h)
    return exp


def load_vocab(src: Path, vocab_size: int):
    tokens = [None] * vocab_size
    types = [gguf.TokenType.UNUSED] * vocab_size
    tj = src / "tokenizer.json"
    if tj.is_file():
        tok = json.loads(tj.read_text(encoding="utf-8"))
        for token, tid in tok.get("model", {}).get("vocab", {}).items():
            if tid < vocab_size:
                tokens[tid], types[tid] = token, gguf.TokenType.NORMAL
        for added in tok.get("added_tokens", []):
            tid, content = added["id"], added["content"]
            if tid < vocab_size:
                special = added.get("special", False) or (
                    content.startswith("<|") and content.endswith("|>"))
                tokens[tid] = content
                types[tid] = gguf.TokenType.CONTROL if special else gguf.TokenType.USER_DEFINED
    elif (src / "vocab.json").is_file():
        for token, tid in json.loads((src / "vocab.json").read_text()).items():
            if tid < vocab_size:
                tokens[tid], types[tid] = token, gguf.TokenType.NORMAL
    else:
        raise SystemExit("ERROR: tokenizer.json / vocab.json not found in model folder")
    for i in range(vocab_size):
        if tokens[i] is None:
            tokens[i] = f"[PAD{i}]"
    return tokens, types


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--outfile", required=True)
    ap.add_argument("--name", default="DeepLinks")
    args = ap.parse_args()
    src, out = Path(args.src), Path(args.outfile)
    cfg = json.loads((src / "config.json").read_text())
    if cfg.get("model_type") not in ("qwen3", None):
        raise SystemExit(f"ERROR: expected qwen3 config, got {cfg.get('model_type')}")
    index = collect_tensors(src)
    mapped, skipped = {}, []
    for name in index:
        g = map_name(name)
        if g is None:
            # .scales/.biases siblings of a mapped .weight are consumed by
            # dequantization below, not skipped.
            base = re.sub(r"\.(scales|biases)$", ".weight", name)
            if base == name or map_name(base) is None:
                skipped.append(name)
        elif g in mapped:
            raise SystemExit(f"ERROR: {name} and another tensor both map to {g}")
        else:
            mapped[g] = name
    quantized = [n for n in mapped.values()
                 if re.sub(r"\.weight$", ".scales", n) in index]
    if quantized:
        q = cfg.get("quantization") or cfg.get("quantization_config") or {}
        print(f"MLX affine-quantized tensors: {len(quantized)} "
              f"(config quantization={q!r}); dequantizing to f16")
    exp = expected_shapes(cfg)
    missing = [k for k in exp if k not in mapped]
    if missing:
        raise SystemExit(f"ERROR: missing tensors: {missing[:8]} ({len(missing)} total). "
                         f"Found e.g. {sorted(index)[:5]}")
    extra = [k for k in mapped if k not in exp]
    if skipped:
        print(f"skipping unmapped tensors: {skipped[:8]}")
    if extra:
        print(f"keeping extra mapped tensors: {extra[:8]}")

    writer = gguf.GGUFWriter(str(out), "qwen3")
    writer.add_name(args.name)
    writer.add_basename("qwen3")
    writer.add_finetune("deeplinks-v7")
    writer.add_size_label("4B")
    writer.add_file_type(gguf.LlamaFileType.MOSTLY_F16)
    writer.add_block_count(cfg["num_hidden_layers"])
    writer.add_context_length(cfg["max_position_embeddings"])
    writer.add_embedding_length(cfg["hidden_size"])
    writer.add_feed_forward_length(cfg["intermediate_size"])
    writer.add_head_count(cfg["num_attention_heads"])
    writer.add_head_count_kv(cfg["num_key_value_heads"])
    hd = cfg.get("head_dim", cfg["hidden_size"] // cfg["num_attention_heads"])
    writer.add_key_length(hd)
    writer.add_value_length(hd)
    writer.add_rope_dimension_count(hd)
    if cfg.get("rope_theta") is not None:
        writer.add_rope_freq_base(float(cfg["rope_theta"]))
    if cfg.get("rms_norm_eps") is not None:
        writer.add_layer_norm_rms_eps(float(cfg["rms_norm_eps"]))
    rope_scaling = cfg.get("rope_scaling") or {}
    if rope_scaling.get("rope_type", rope_scaling.get("type")) == "yarn" and "factor" in rope_scaling:
        writer.add_rope_scaling_type(gguf.RopeScalingType.YARN)
        writer.add_rope_scaling_factor(float(rope_scaling["factor"]))
        writer.add_rope_scaling_orig_ctx_len(
            int(rope_scaling.get("original_max_position_embeddings",
                                 cfg["max_position_embeddings"])))
    writer.add_vocab_size(cfg["vocab_size"])

    tokens, types = load_vocab(src, cfg["vocab_size"])
    writer.add_tokenizer_model("gpt2")
    writer.add_tokenizer_pre("qwen2")
    writer.add_token_list(tokens)
    writer.add_token_types(types)
    special = gguf.SpecialVocab(src, load_merges=True)
    if not special.merges:
        raise SystemExit("ERROR: no BPE merges found (tokenizer.json/merges.txt)")
    special.add_to_gguf(writer)

    order = ["token_embd.weight"] + \
        [f"blk.{i}.{s}" for i in range(cfg["num_hidden_layers"])
         for s in LAYER_MAP.values()] + ["output_norm.weight", "output.weight"]
    done = 0
    for gname in order + [k for k in mapped if k not in order]:
        if gname not in mapped:
            continue
        src_name = mapped[gname]
        want = exp.get(gname)
        scales_name = re.sub(r"\.weight$", ".scales", src_name)
        biases_name = re.sub(r"\.weight$", ".biases", src_name)
        if scales_name in index or biases_name in index:
            if scales_name not in index or biases_name not in index:
                raise SystemExit(f"ERROR: {src_name}: quantized tensor needs "
                                 f"both .scales and .biases siblings")
            packed = index[src_name].load(src_name)
            scales = index[scales_name].load(scales_name)
            biases = index[biases_name].load(biases_name)
            module = re.sub(r"\.weight$", "", src_name)
            bits, group_size = quant_params(cfg, module, packed.shape,
                                            scales.shape, want)
            arr = dequantize_affine(packed, scales, biases, bits, group_size,
                                    want_shape=want, name=src_name)
        else:
            arr = index[src_name].load(src_name)
        if want is not None and tuple(arr.shape) != want:
            raise SystemExit(f"ERROR: {mapped[gname]} shape {arr.shape}, expected {want}")
        data = arr.astype(np.float32) if arr.ndim <= 1 else arr.astype(np.float16)
        writer.add_tensor(gname, np.ascontiguousarray(data))
        done += 1
        if done % 50 == 0:
            print(f"  {done} tensors...")
    print(f"writing {out} ({done} tensors)...")
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_tensors_to_file(progress=False)
    writer.close()
    print(f"Done: {out} ({out.stat().st_size / 1e9:.2f} GB, {done} tensors)")


if __name__ == "__main__":
    main()
