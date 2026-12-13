"""GPU regression check for the pinned vLLM Marlin tile layout."""
from types import SimpleNamespace

import torch
from vllm import _custom_ops as ops
from vllm.model_executor.layers.quantization.utils.marlin_utils import (
    marlin_permute_scales, marlin_zero_points,
)

from prefill_worker import expand
from quantize_vllm_head import pack


def check():
    torch.manual_seed(42)
    k, n = 512, 256
    codes = torch.randint(16, (n, k), device='cuda', dtype=torch.int32)
    zeros = torch.randint(16, (k // 128, n), device='cuda', dtype=torch.int32)
    scales = torch.rand(zeros.shape, device='cuda', dtype=torch.half)
    layer = SimpleNamespace(
        input_size_per_partition=k, output_size_per_partition=n,
        qweight=ops.awq_marlin_repack(pack(codes), k, n, 4),
        qzeros=marlin_zero_points(zeros, k // 128, n, 4),
    )
    diff = codes - zeros.T.repeat_interleave(128, dim=1)
    expected = diff.half() * scales.T.repeat_interleave(128, dim=1)
    packed = marlin_permute_scales(scales, k, n, 128)
    torch.testing.assert_close(expand(layer, packed, torch.half), expected, atol=0, rtol=0)
    channel = expected.abs().amax(1).float() / 127
    factors = (scales / channel).half()
    expected_int = (diff.half() * factors.T.repeat_interleave(128, dim=1)).round().to(torch.int8)
    actual = expand(layer, marlin_permute_scales(factors, k, n, 128), torch.int8)
    torch.testing.assert_close(actual, expected_int, atol=0, rtol=0)
    print('Marlin FP16 and INT8 conversion matched the unpacked reference')


if __name__ == '__main__':
    check()
