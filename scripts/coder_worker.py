"""Single-GPU worker for vLLM 0.11.2 and the local INT4 head checkpoint."""
import logging
import os
from pathlib import Path
from unittest.mock import patch

import torch
from vllm.model_executor.layers.vocab_parallel_embedding import ParallelLMHead
from vllm.model_executor.models import qwen2
from vllm.v1.worker.gpu_worker import Worker


class RowEmbedding(torch.nn.Module):
    """Keep one scale per 32 features and expand only requested rows."""

    def __init__(self, num_embeddings, embedding_dim, **kwargs):
        super().__init__()
        self.weight = torch.nn.Parameter(torch.empty(num_embeddings, embedding_dim // 2, dtype=torch.uint8),
                                         requires_grad=False)
        self.weight.weight_loader = self.load_rows
        self.register_buffer('scale', torch.empty(num_embeddings, embedding_dim // 32, 1, dtype=torch.float16))

    def load_rows(self, param, loaded_weight):
        if loaded_weight.shape != (param.shape[0], param.shape[1] * 2):
            raise ValueError('Expected unsharded embeddings')
        for rows, codes, scale in zip(loaded_weight.split(2048), param.split(2048), self.scale.split(2048)):
            rows = rows.to(device=param.device, dtype=torch.float16)
            groups = rows.reshape(len(rows), -1, 32)
            scale.copy_((groups.abs().amax(2, keepdim=True) / 7).clamp_min(1e-7))
            values = ((groups / scale).round().clamp(-7, 7) + 7).byte().flatten(1)
            codes.copy_(values[:, ::2] | (values[:, 1::2] << 4))

    def forward(self, ids):
        packed = self.weight[ids]
        values = torch.stack((packed & 15, packed >> 4), dim=-1).view(*ids.shape, -1, 32)
        return ((values.to(self.scale.dtype) - 7) * self.scale[ids]).flatten(-2)


class CoderWorker(Worker):
    @torch.inference_mode()
    def load_model(self):
        config = self.model_config.hf_config
        if (self.parallel_config.world_size != 1 or config.model_type != 'qwen2'
                or config.hidden_size != 3584 or config.vocab_size != 152064
                or config.tie_word_embeddings or not config.quantization_config.get('lm_head')):
            raise ValueError('Expected the single-GPU Coder 7B INT4 head checkpoint')
        # Marlin validates LinearBase dimensions before ParallelLMHead creates weights.
        with (
            patch.object(qwen2, "VocabParallelEmbedding", RowEmbedding),
            patch.object(ParallelLMHead, 'input_size', property(lambda m: m.embedding_dim), create=True),
            patch.object(ParallelLMHead, 'output_size', property(lambda m: m.num_embeddings_padded), create=True),
        ):
            super().load_model()
        torch.cuda.empty_cache()
        # WSL can return clean weight pages to Windows after the GPU upload.
        for shard in Path(self.model_config.model).glob('*.safetensors'):
            try:
                with shard.open('rb') as stream:
                    os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError as exc:
                logging.warning('Could not release cached pages for %s: %s', shard, exc)
