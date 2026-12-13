"""Build a separate Qwen2.5-Coder-7B AWQ checkpoint with an INT4 output head."""
import json
import shutil
import tempfile
from pathlib import Path

import torch
from safetensors import safe_open
from safetensors.torch import save_file


def pack(values):
    # AWQ GEMM packs eight adjacent output channels per int32.
    groups = values.reshape(-1, 8, values.shape[1])
    packed = torch.zeros_like(groups[:, 0], dtype=torch.int32)
    for shift, channel in enumerate((0, 2, 4, 6, 1, 3, 5, 7)):
        packed |= groups[:, channel].int() << (4 * shift)
    return packed.t().contiguous()


def quantize_head(weight):
    if weight.shape != (152064, 3584):
        raise ValueError('Expected the untied 7B Coder vocabulary projection')
    chunks = {'qweight': [], 'qzeros': [], 'scales': []}
    for block in weight.split(2048):
        groups = block.float().reshape(len(block), -1, 128)
        low, high = torch.aminmax(groups, dim=-1)
        scale = ((high - low) / 15).clamp_min(1e-6).half()
        zero = (-low / scale).round().clamp(0, 15)
        codes = ((groups / scale.unsqueeze(-1)).round() + zero.unsqueeze(-1)).clamp(0, 15)
        chunks['qweight'].append(pack(codes.flatten(1)))
        chunks['qzeros'].append(pack(zero))
        chunks['scales'].append(scale.t().contiguous())
    return {'lm_head.' + key: torch.cat(parts, dim=1) for key, parts in chunks.items()}


def build(source, target):
    if target.exists():
        raise FileExistsError(target)
    config = json.loads((source / 'config.json').read_text())
    quant = config['quantization_config']
    if (quant['quant_method'], quant['bits'], quant['group_size'], quant['zero_point'],
            config['tie_word_embeddings']) != ('awq', 4, 128, True, False):
        raise ValueError('Expected untied asymmetric AWQ 4-bit groups of 128')
    index_name = 'model.safetensors.index.json'
    index = json.loads((source / index_name).read_text())
    mapping = index['weight_map']
    shard = mapping.pop('lm_head.weight')
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp)
        for path in source.iterdir():
            if path.name in (shard, index_name, 'config.json', 'manifest.json'):
                continue
            if path.suffix == '.safetensors':
                (stage / path.name).symlink_to(path.resolve())
            elif path.is_file():
                shutil.copyfile(path, stage / path.name)
        with safe_open(source / shard, framework='pt') as original:
            weight = original.get_tensor('lm_head.weight')
            head = quantize_head(weight)
            tensors = {key: original.get_tensor(key) for key in original.keys() if key != 'lm_head.weight'}
            save_file({**tensors, **head}, stage / shard, metadata={'format': 'pt'})
            index['metadata']['total_size'] += sum(t.nbytes for t in head.values()) - weight.nbytes
        mapping.update(dict.fromkeys(head, shard))
        quant['lm_head'] = True
        (stage / index_name).write_text(json.dumps(index, indent=2))
        (stage / 'config.json').write_text(json.dumps(config, indent=2))
        stage.rename(target)


if __name__ == '__main__':
    torch.set_num_threads(4)
    build(Path('coder7b'), Path('coder7b-head4'))
