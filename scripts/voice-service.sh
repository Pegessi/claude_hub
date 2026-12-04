#!/usr/bin/env bash
# CPU or GPU voice services for Chat voice mode.
#
#   scripts/voice-service.sh setup   # venvs + models (auto-detects GPU or CPU)
#   scripts/voice-service.sh start   # ASR :18490, TTS :18491, voice clone :18493
#   scripts/voice-service.sh stop
#
# Recognition: scripts/voice_service/server.py with Qwen3-ASR (one venv).
# Synthesis:   vLLM-Omni serving Qwen3-TTS through an OpenAI-compatible
#              /v1/audio/speech API, with streaming and CUDA graphs (own venv;
#              it needs newer transformers than qwen-asr).
# Then run the Hub backend with
#   CLAUDE_HUB_VOICE_SERVICE_URL=http://127.0.0.1:18490
#   CLAUDE_HUB_VOICE_TTS_SERVICE_URL=http://127.0.0.1:18491
#   CLAUDE_HUB_VOICE_CLONE_SERVICE_URL=http://127.0.0.1:18493
# Cloned voices are profiles in ~/.cache/claude-hub/voice-profiles (see voice-profile.py).
# Without a GPU, one lightweight ONNX CPU service serves both APIs on ASR_PORT.
# VOICE_DEVICE=auto|cuda|cpu, VOICE_CPU_ENGINE=onnx|qwen, VOICE_THREADS (auto),
# VOICE_INT8=1 optionally quantizes Qwen CPU Linear layers.
#
# Environment: VOICE_SERVICE_HOME (~/.cache/claude-hub/voice-service),
# ASR_PORT (18490), TTS_PORT (18491), ASR_GPU (0), TTS_GPU (ASR_GPU),
# ASR_MODEL (Qwen/Qwen3-ASR-1.7B; empty disables), TTS_MODEL
# (Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice; empty disables), CLONE_PORT (18493),
# CLONE_GPU (TTS_GPU), CLONE_MODEL (Qwen/Qwen3-TTS-12Hz-1.7B-Base; empty disables).
set -euo pipefail

HOME_DIR="${VOICE_SERVICE_HOME:-$HOME/.cache/claude-hub/voice-service}"
ASR_PORT="${ASR_PORT:-18490}"
TTS_PORT="${TTS_PORT:-18491}"
ASR_GPU="${ASR_GPU:-0}"
TTS_GPU="${TTS_GPU:-$ASR_GPU}"
CLONE_PORT="${CLONE_PORT:-18493}"
CLONE_GPU="${CLONE_GPU:-$TTS_GPU}"
SPEAKER_MODEL_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
VOICE_MODELS_DIR="${CLAUDE_HUB_VOICE_MODELS_DIR:-$HOME/.cache/claude-hub/voice-models}"
SERVER="$(cd "$(dirname "$0")" && pwd)/voice_service/server.py"
VOICE_DEVICE="${VOICE_DEVICE:-auto}"
VOICE_CPU_ENGINE="${VOICE_CPU_ENGINE:-onnx}"
CPU_VENV="$HOME_DIR/cpu-venv"
ASR_VENV="$HOME_DIR/venv"
TTS_VENV="$HOME_DIR/omni-venv"
# vLLM-Omni and vLLM must share major/minor versions.
OMNI_VERSION="${OMNI_VERSION:-0.30.0}"
VLLM_SPEC="${VLLM_SPEC:-vllm==0.30.*}"

model_dir() { echo "$HOME_DIR/models/${1##*/}"; }

resolve_device() {
  case "$VOICE_DEVICE" in
    auto)
      if command -v nvidia-smi >/dev/null && nvidia-smi -L 2>/dev/null | grep -q '^GPU '; then
        VOICE_DEVICE=cuda
      else
        VOICE_DEVICE=cpu
      fi ;;
    cuda|cpu) ;;
    *) echo "VOICE_DEVICE must be auto, cuda or cpu" >&2; return 2 ;;
  esac
  case "$VOICE_CPU_ENGINE" in
    onnx|qwen) ;;
    *) echo "VOICE_CPU_ENGINE must be onnx or qwen" >&2; return 2 ;;
  esac
  if [ "$VOICE_DEVICE" = cpu ]; then
    ASR_MODEL="${ASR_MODEL-Qwen/Qwen3-ASR-0.6B}"
    TTS_MODEL="${TTS_MODEL-Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice}"
    CLONE_MODEL="${CLONE_MODEL-}"
  else
    if ! command -v nvidia-smi >/dev/null || ! nvidia-smi -L >/dev/null 2>&1; then
      echo "VOICE_DEVICE=cuda requires an NVIDIA GPU" >&2
      return 1
    fi
    ASR_MODEL="${ASR_MODEL-Qwen/Qwen3-ASR-1.7B}"
    TTS_MODEL="${TTS_MODEL-Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice}"
    CLONE_MODEL="${CLONE_MODEL-Qwen/Qwen3-TTS-12Hz-1.7B-Base}"
  fi
}

download() {
  echo "Downloading $1…"
  HF_HUB_ENABLE_HF_TRANSFER=1 "$ASR_VENV/bin/hf" download "$1" --local-dir "$(model_dir "$1")"
}

setup() {
  resolve_device
  mkdir -p "$HOME_DIR/models"
  if [ "$VOICE_DEVICE" = cpu ] && [ "$VOICE_CPU_ENGINE" = onnx ]; then
    [ -x "$CPU_VENV/bin/python" ] || uv venv -q --python 3.12 "$CPU_VENV"
    VIRTUAL_ENV="$CPU_VENV" uv pip install -q sherpa-onnx sherpa-onnx-core numpy zhconv
    bash "$(dirname "$SERVER")/../voice-models.sh" "$VOICE_MODELS_DIR"
    echo "CPU voice service ready. Run: $0 start"
    return 0
  fi
  [ -x "$ASR_VENV/bin/python" ] || uv venv -q --python 3.12 "$ASR_VENV"
  # qwen-asr pins a different transformers patch release than qwen-tts; it
  # runs on the qwen-tts pin, so install it without its exact pins.
  VIRTUAL_ENV="$ASR_VENV" uv pip install -q torch soundfile numpy zhconv \
    "huggingface_hub[cli,hf_transfer]" qwen-tts
  VIRTUAL_ENV="$ASR_VENV" uv pip install -q --no-deps qwen-asr
  VIRTUAL_ENV="$ASR_VENV" uv pip install -q nagisa==0.2.11 soynlp==0.0.493 qwen-omni-utils pytz
  [ -n "$ASR_MODEL" ] && download "$ASR_MODEL"
  if [ "$VOICE_DEVICE" = cpu ]; then
    [ -n "$TTS_MODEL" ] && download "$TTS_MODEL"
    echo "Qwen CPU voice service ready. Run: $0 start"
    return 0
  fi
  if [ -n "$TTS_MODEL$CLONE_MODEL" ]; then
    [ -x "$TTS_VENV/bin/python" ] || uv venv -q --python 3.12 "$TTS_VENV"
    VIRTUAL_ENV="$TTS_VENV" uv pip install -q "vllm-omni==$OMNI_VERSION" "$VLLM_SPEC"
    [ -n "$TTS_MODEL" ] && download "$TTS_MODEL"
    [ -n "$CLONE_MODEL" ] && download "$CLONE_MODEL"
    # The packaged recipe defaults to the experimental Model Runner V2, which
    # failed on H20 (rotary-embedding assertion); the documented opt-out is v1.
    deploy="$("$TTS_VENV/bin/python" -c 'import vllm_omni, os; print(os.path.join(os.path.dirname(vllm_omni.__file__), "deploy", "qwen3_tts.yaml"))')"
    sed 's/^model_runner: v2/model_runner: v1/' "$deploy" >"$HOME_DIR/qwen3_tts.yaml"
  fi
  if [ -n "$CLONE_MODEL" ]; then
    # Voice-print model the Hub uses to catch a cloned voice drifting.
    mkdir -p "$VOICE_MODELS_DIR"
    [ -f "$VOICE_MODELS_DIR/${SPEAKER_MODEL_URL##*/}" ] ||
      curl -fsSL --retry 3 -o "$VOICE_MODELS_DIR/${SPEAKER_MODEL_URL##*/}" "$SPEAKER_MODEL_URL"
  fi
  echo "Voice services ready. Run: $0 start"
}

wait_healthy() {
  local name=$1 port=$2 log=$3 seconds=$4 expected_pid=${5:-} python=${6:-} health
  for _ in $(seq "$seconds"); do
    if [ -n "$expected_pid" ] && ! kill -0 "$expected_pid" 2>/dev/null; then
      echo "$name exited before becoming healthy; see $log" >&2
      return 1
    fi
    if health=$(curl -sf --max-time 2 --noproxy '*' "http://127.0.0.1:$port/health"); then
      if [ -z "$expected_pid" ] || "$python" -c \
        'import json, sys; sys.exit(json.load(sys.stdin).get("pid") != int(sys.argv[1]))' \
        "$expected_pid" <<<"$health"; then
        echo "$name healthy on :$port"
        return 0
      fi
    fi
    sleep 1
  done
  echo "$name did not become healthy; see $log" >&2
  return 1
}

start_cpu() {
  local python="$CPU_VENV/bin/python"
  local args=(--engine "$VOICE_CPU_ENGINE" --device cpu --port "$ASR_PORT")
  if [ -f "$HOME_DIR/cpu.pid" ] && kill -0 "$(cat "$HOME_DIR/cpu.pid")" 2>/dev/null; then
    echo "CPU service is already running; see $HOME_DIR/cpu.pid" >&2
    return 1
  fi
  if [ "$VOICE_CPU_ENGINE" = onnx ]; then
    args+=(--sherpa-models-dir "$VOICE_MODELS_DIR")
  else
    python="$ASR_VENV/bin/python"
    [ -n "$ASR_MODEL" ] && args+=(--asr-model "$(model_dir "$ASR_MODEL")")
    [ -n "$TTS_MODEL" ] && args+=(--tts-model "$(model_dir "$TTS_MODEL")")
    [ "${VOICE_INT8:-0}" = 1 ] && args+=(--int8)
  fi
  [ -z "${VOICE_THREADS:-}" ] || args+=(--threads "$VOICE_THREADS")
  if [ ! -x "$python" ]; then
    echo "Missing CPU environment; run $0 setup first" >&2
    return 1
  fi
  # Fail before expensive model loading if another service already owns the port.
  "$python" - "$ASR_PORT" <<'PYPORT'
import socket, sys
with socket.socket() as listener:
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", int(sys.argv[1])))
PYPORT
  mkdir -p "$HOME_DIR"
  setsid nohup "$python" "$SERVER" "${args[@]}" >"$HOME_DIR/cpu.log" 2>&1 </dev/null &
  local cpu_pid=$!
  echo "$cpu_pid" >"$HOME_DIR/cpu.pid"
  if ! wait_healthy CPU "$ASR_PORT" "$HOME_DIR/cpu.log" 900 "$cpu_pid" "$python"; then
    kill -- "-$cpu_pid" 2>/dev/null || kill "$cpu_pid" 2>/dev/null || true
    wait "$cpu_pid" 2>/dev/null || true
    rm -f "$HOME_DIR/cpu.pid"
    return 1
  fi
  echo "Hub backend env:"
  echo "  CLAUDE_HUB_VOICE_SERVICE_URL=http://127.0.0.1:$ASR_PORT"
  echo "  CLAUDE_HUB_VOICE_TTS_SERVICE_URL=http://127.0.0.1:$ASR_PORT"
}

start() {
  resolve_device
  if [ "$VOICE_DEVICE" = cpu ]; then
    start_cpu
    return
  fi
  if [ -n "$ASR_MODEL" ]; then
    CUDA_VISIBLE_DEVICES="$ASR_GPU" setsid nohup "$ASR_VENV/bin/python" "$SERVER" \
      --port "$ASR_PORT" --device cuda:0 --asr-model "$(model_dir "$ASR_MODEL")" \
      >"$HOME_DIR/asr.log" 2>&1 </dev/null &
    echo $! >"$HOME_DIR/asr.pid"
  fi
  if [ -n "$TTS_MODEL" ]; then
    CUDA_VISIBLE_DEVICES="$TTS_GPU" NO_PROXY="127.0.0.1,localhost,::1" no_proxy="127.0.0.1,localhost,::1" \
      setsid nohup "$TTS_VENV/bin/vllm-omni" serve "$(model_dir "$TTS_MODEL")" \
      --host 127.0.0.1 --port "$TTS_PORT" --served-model-name qwen3-tts \
      --omni --deploy-config "$HOME_DIR/qwen3_tts.yaml" \
      >"$HOME_DIR/tts.log" 2>&1 </dev/null &
    echo $! >"$HOME_DIR/tts.pid"
  fi
  if [ -n "$CLONE_MODEL" ]; then
    CUDA_VISIBLE_DEVICES="$CLONE_GPU" NO_PROXY="127.0.0.1,localhost,::1" no_proxy="127.0.0.1,localhost,::1" \
      setsid nohup "$TTS_VENV/bin/vllm-omni" serve "$(model_dir "$CLONE_MODEL")" \
      --host 127.0.0.1 --port "$CLONE_PORT" --served-model-name qwen3-tts-clone \
      --omni --deploy-config "$HOME_DIR/qwen3_tts.yaml" \
      >"$HOME_DIR/clone.log" 2>&1 </dev/null &
    echo $! >"$HOME_DIR/clone.pid"
  fi
  [ -n "$ASR_MODEL" ] && wait_healthy ASR "$ASR_PORT" "$HOME_DIR/asr.log" 180
  # The first TTS start compiles CUDA graphs (several minutes); later starts reuse the cache.
  [ -n "$TTS_MODEL" ] && wait_healthy TTS "$TTS_PORT" "$HOME_DIR/tts.log" 900
  [ -n "$CLONE_MODEL" ] && wait_healthy CLONE "$CLONE_PORT" "$HOME_DIR/clone.log" 900
  echo "Hub backend env:"
  [ -n "$ASR_MODEL" ] && echo "  CLAUDE_HUB_VOICE_SERVICE_URL=http://127.0.0.1:$ASR_PORT"
  [ -n "$TTS_MODEL" ] && echo "  CLAUDE_HUB_VOICE_TTS_SERVICE_URL=http://127.0.0.1:$TTS_PORT"
  [ -n "$CLONE_MODEL" ] && echo "  CLAUDE_HUB_VOICE_CLONE_SERVICE_URL=http://127.0.0.1:$CLONE_PORT"
  return 0
}

stop() {
  for name in cpu asr tts clone; do
    if [ -f "$HOME_DIR/$name.pid" ]; then
      # setsid made each server its own process group; stop the whole group.
      kill -- "-$(cat "$HOME_DIR/$name.pid")" 2>/dev/null || kill "$(cat "$HOME_DIR/$name.pid")" 2>/dev/null || true
      rm -f "$HOME_DIR/$name.pid"
    fi
  done
}

case "${1:-}" in
  setup) setup ;;
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 setup|start|stop" >&2; exit 2 ;;
esac
