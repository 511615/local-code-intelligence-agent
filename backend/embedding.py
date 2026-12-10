"""Offline CPU embeddings from pinned BGE ONNX and tokenizer artifacts."""

from hashlib import file_digest
from pathlib import Path


FILES = {
    "model.onnx": "828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
}
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


class BgeEncoder:
    dimension = 384
    identity = "bge-small-en-v1.5:cls-512-l2-v1:" + ":".join(FILES.values())

    def __init__(self, directory):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        directory = Path(directory).resolve()
        for name, expected in FILES.items():
            with (directory / name).open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Embedding artifact checksum mismatch: {name}")
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("[PAD]"))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        # Bytes also support Windows installations with non-ASCII project paths.
        self.session = ort.InferenceSession((directory / "model.onnx").read_bytes(),
                                            sess_options=options, providers=["CPUExecutionProvider"])

    def encode(self, texts, *, query=False):
        import numpy as np

        batch = self.tokenizer.encode_batch([QUERY_PREFIX + text if query else text for text in texts])
        feeds = {
            name: np.asarray([getattr(item, attr) for item in batch], dtype=np.int64)
            for name, attr in (("input_ids", "ids"), ("attention_mask", "attention_mask"),
                               ("token_type_ids", "type_ids"))
        }
        vectors = self.session.run(["last_hidden_state"], feeds)[0][:, 0, :]
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
