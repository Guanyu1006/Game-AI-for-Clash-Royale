#!/usr/bin/env bash
# Run from the directory containing the pinned simulator, tables and Python environment.
set -eu

case "${1:-}" in
    spar) module=arena_lab.towerbench_spar ;;
    train) module=arena_lab.towerbench_trial ;;
    audit) module=arena_lab.towerbench_audit ;;
    probe) module=arena_lab.towerbench_probe ;;
    v1) module=arena_lab.v1_run ;;
    v1-export) module=arena_lab.v1_deliver ;;
    base-corpus) module=arena_lab.base_v2_corpus ;;
    base) module=arena_lab.base_v2_pipeline ;;
    base-window) module=arena_lab.base_v2_window ;;
    base-study) module=arena_lab.base_v2_study ;;
    *) echo 'Usage: bash run_towerbench.sh {spar|train|audit|probe|v1|v1-export|base-corpus|base|base-window|base-study} [arguments]' >&2; exit 2 ;;
esac
shift
project=$(pwd -P)
code=$(cd "$(dirname "$0")/.." && pwd -P)
python=${TOWERBENCH_PYTHON:-"$project/.venv312/bin/python"}
if [ ! -x "$python" ] || [ ! -d "$project/src/towerbench-lily/clashai" ]; then
    echo 'Run from the TowerBench project containing .venv312 and src/towerbench-lily.' >&2
    exit 1
fi

export PYTHONPATH="$code:$project/src/towerbench-lily${PYTHONPATH:+:$PYTHONPATH}"
if [ -d "$project/runtime/jdk/usr/lib/jvm/java-21-openjdk-amd64" ]; then
    export JAVA_HOME="$project/runtime/jdk/usr/lib/jvm/java-21-openjdk-amd64"
fi
export XDG_CACHE_HOME="$project/cache" TORCH_HOME="$project/cache/torch"
export CUDA_CACHE_PATH="$project/cache/cuda" TRITON_CACHE_DIR="$project/cache/triton"
export TMPDIR="$project/tmp" CLASHAI_DATA="$project/cache/lily"
export CLASHAI_MAX_THREADS=all CLASHAI_NO_ENGINE_BUILD=1 PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
exec "$python" -u -m "$module" "$@"
