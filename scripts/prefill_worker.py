"""Experimental W8A8 prefill for the single-GPU AWQ Marlin Coder worker."""
import torch
import triton
import triton.language as tl
from triton.language.extra.cuda import libdevice
from vllm import _custom_ops as ops
from vllm.model_executor.layers.quantization.awq_marlin import AWQMarlinLinearMethod
from vllm.model_executor.layers.quantization.utils.marlin_utils import get_scale_perms

from coder_worker import CoderWorker


@triton.jit
def _expand(weight, zeros, scales, output, N: tl.constexpr, K: tl.constexpr,
            INT8: tl.constexpr):
    # Each CTA transposes eight Marlin 16x64 tiles from one AWQ group.
    group = tl.program_id(0) // (N // 64)
    block = tl.program_id(0) % (N // 64)
    col = tl.arange(0, 64)[:, None]
    row = tl.arange(0, 128)[None, :]
    lane = (col % 8) * 4 + (row % 8) // 2
    shift = (row % 2) * 4 + (row % 16) // 8 + (col % 16) // 8 * 2
    tile = (group * 8 + row // 16) * (N // 64) + block
    word = tl.load(weight + tile * 128 + lane * 4 + col // 16)
    code = (word >> (shift * 4)) & 15
    index = group * N + block * 64 + (col % 8) * 8 + col // 8
    scale = tl.load(scales + index)
    packed = tl.load(zeros + index // 8)
    zero = (packed >> ((index % 2 * 4 + index % 8 // 2) * 4)) & 15
    value = (code - zero).to(tl.float16) * scale
    if INT8:
        value = libdevice.rint(value.to(tl.float32)).to(tl.int8)
    tl.store(output + (block * 64 + col) * K + group * 128 + row, value)


def expand(layer, scales, dtype):
    k = layer.input_size_per_partition
    n = layer.output_size_per_partition
    output = torch.empty((n, k), device=scales.device, dtype=dtype)
    _expand[(k * n // 8192,)](layer.qweight, layer.qzeros, scales, output,
                              n, k, dtype == torch.int8, num_warps=4)
    return output


class PrefillLinear(AWQMarlinLinearMethod):
    def apply(self, layer, x, bias=None):
        if x.ndim != 2 or x.shape[0] < 256:
            return super().apply(layer, x, bias)
        weights = expand(layer, layer.factors, torch.int8)
        inputs, scales, _ = ops.scaled_int8_quant(x)
        return ops.cutlass_scaled_mm(inputs, weights.T, scales, layer.channel,
                                     torch.half, layer.original_bias if bias is not None else None)


class PrefillWorker(CoderWorker):
    @torch.inference_mode()
    def load_model(self):
        super().load_model()
        inverse = torch.tensor(get_scale_perms()[1], device='cuda').argsort()
        for layer in self.get_model().model.modules():
            method = getattr(layer, 'quant_method', None)
            if not isinstance(method, AWQMarlinLinearMethod):
                continue
            config = method.quant_config
            if config.group_size != 128 or config.weight_bits != 4 or not config.zero_point:
                raise ValueError('Prefill requires asymmetric AWQ INT4 groups of 128')
            if layer.bias is not None:
                layer.original_bias = layer.bias.view(-1, 32)[:, inverse].reshape(-1)
            # Keep only the conversion factors resident between forward passes.
            channel = expand(layer, layer.scales, torch.half).abs().amax(1).float()
            layer.channel = channel.clamp_min(1e-7) / 127
            permuted = layer.channel.view(-1, 8, 8).transpose(1, 2).reshape(-1)
            layer.factors = (layer.scales / permuted).half()
            layer.quant_method = PrefillLinear(config)
        torch.cuda.empty_cache()
