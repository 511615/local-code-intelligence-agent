#!/usr/bin/env bash
set -eu
cd "${LCIA_RUNTIME:-$HOME/lcia-runtime}"
export HF_HUB_OFFLINE=1 VLLM_NO_USAGE_STATS=1 OMP_NUM_THREADS=2
model=./coder7b
profile=default
if [[ "${1:-}" == --compact || "${1:-}" == --compact-eager || "${1:-}" == --compact-prefill ]]; then
    profile=$1
    shift
    model=./coder7b-head4
    export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
    worker=coder_worker.CoderWorker
    if [[ "$profile" == --compact-prefill ]]; then
        worker=prefill_worker.PrefillWorker
        BATCH_TOKENS=${BATCH_TOKENS:-1792}
    fi
    if [[ "$profile" == --compact-eager || "$profile" == --compact-prefill ]]; then
        set -- --enforce-eager "$@"
    fi
    set -- --worker-cls "$worker" "$@"
fi
if [[ "$profile" != --compact-eager && "$profile" != --compact-prefill ]]; then
    set -- --compilation-config '{"mode":0,"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4,8]}' "$@"
fi
exec env/bin/vllm serve "$model" \
    --served-model-name coder --host 127.0.0.1 --port 18542 \
    --max-model-len 4096 --max-num-seqs 8 --max-num-batched-tokens "${BATCH_TOKENS:-1024}" \
    --gpu-memory-utilization 0.74 --kv-cache-memory-bytes 268435456 --async-scheduling \
    --enable-prefix-caching --dtype half --quantization awq_marlin --swap-space 0 \
    "$@"
