#!/usr/bin/env bash
# Download the local speech models used by Chat voice mode (about 1.5 GB on disk).
#
#   scripts/voice-models.sh [MODELS_DIR]
#
# MODELS_DIR defaults to $CLAUDE_HUB_VOICE_MODELS_DIR or ~/.cache/claude-hub/voice-models.
# Existing models are kept; rerun safely after an interrupted download.
set -euo pipefail

dest="${1:-${CLAUDE_HUB_VOICE_MODELS_DIR:-$HOME/.cache/claude-hub/voice-models}}"
base="https://github.com/k2-fsa/sherpa-onnx/releases/download"
mkdir -p "$dest"
cd "$dest"

fetch() {
  local url="$1" out="$2"
  curl -fSL --retry 3 -o "$out.part" "$url"
  mv "$out.part" "$out"
}

if [ ! -f silero_vad.onnx ]; then
  echo "Downloading Silero VAD…"
  fetch "$base/asr-models/silero_vad.onnx" silero_vad.onnx
fi

# NOTE: sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20 (~25 MB) powers wake-word
# standby detection. Without it standby still works through VAD + ASR text
# matching, but isolated short wake words are much less reliable.
for archive in \
  asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17 \
  kws-models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20 \
  tts-models/kokoro-multi-lang-v1_0; do
  name="$(basename "$archive")"
  if [ -d "$name" ]; then
    echo "$name already present"
    continue
  fi
  echo "Downloading $name…"
  fetch "$base/$archive.tar.bz2" "$name.tar.bz2"
  tar xjf "$name.tar.bz2"
  rm -f "$name.tar.bz2"
done

# Optional distilled Fairy CPU model overlay (kokoro-fairy-v1_0, speaker id 54).
# Model weights (~338 MB) live outside Git. Pass CLAUDE_HUB_FAIRY_CPU_MODEL_SRC
# as a directory, local .tar.gz/.tar.bz2 archive, or https:// release archive URL
# to install or atomically upgrade kokoro-fairy-v1_0/{model.onnx,voices.bin}.
file_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

fairy_src="${CLAUDE_HUB_FAIRY_CPU_MODEL_SRC:-}"
if [ -n "$fairy_src" ]; then
  stage_dir="$(mktemp -d "$dest/.fairy-stage.XXXXXX")"
  cleanup_stage() { rm -rf "$stage_dir"; }
  trap cleanup_stage EXIT

  src_dir=""
  case "$fairy_src" in
    http://*|https://*)
      echo "Downloading distilled Fairy CPU model from $fairy_src…"
      archive_file="$stage_dir/fairy_model_archive"
      fetch "$fairy_src" "$archive_file"
      mkdir -p "$stage_dir/extracted"
      case "$fairy_src" in
        *.tar.bz2|*.tbz2) tar xjf "$archive_file" -C "$stage_dir/extracted" ;;
        *) tar xzf "$archive_file" -C "$stage_dir/extracted" ;;
      esac
      src_dir="$stage_dir/extracted"
      ;;
    *)
      if [ -d "$fairy_src" ]; then
        src_dir="$fairy_src"
      elif [ -f "$fairy_src" ]; then
        mkdir -p "$stage_dir/extracted"
        case "$fairy_src" in
          *.tar.bz2|*.tbz2) tar xjf "$fairy_src" -C "$stage_dir/extracted" ;;
          *) tar xzf "$fairy_src" -C "$stage_dir/extracted" ;;
        esac
        src_dir="$stage_dir/extracted"
      else
        echo "CLAUDE_HUB_FAIRY_CPU_MODEL_SRC not found: $fairy_src" >&2
        exit 1
      fi
      ;;
  esac

  if [ -f "$src_dir/kokoro-fairy-v1_0/model.onnx" ] && [ ! -f "$src_dir/model.onnx" ]; then
    src_dir="$src_dir/kokoro-fairy-v1_0"
  fi
  for req in model.onnx voices.bin; do
    if [ ! -f "$src_dir/$req" ]; then
      echo "Missing $req in $fairy_src" >&2
      exit 1
    fi
  done

  mkdir -p kokoro-fairy-v1_0
  need_install=1
  if [ -f kokoro-fairy-v1_0/model.onnx ] && [ -f kokoro-fairy-v1_0/voices.bin ]; then
    if [ "$(file_sha256 "$src_dir/model.onnx")" = "$(file_sha256 kokoro-fairy-v1_0/model.onnx)" ] && \
       [ "$(file_sha256 "$src_dir/voices.bin")" = "$(file_sha256 kokoro-fairy-v1_0/voices.bin)" ]; then
      need_install=0
    fi
  fi

  if [ "$need_install" -eq 1 ]; then
    echo "Installing/updating distilled Fairy CPU model in $dest/kokoro-fairy-v1_0…"
    for asset in model.onnx voices.bin metadata.json; do
      if [ -f "$src_dir/$asset" ]; then
        cp -f "$src_dir/$asset" "kokoro-fairy-v1_0/$asset.tmp.$$"
        mv -f "kokoro-fairy-v1_0/$asset.tmp.$$" "kokoro-fairy-v1_0/$asset"
      fi
    done
  else
    echo "kokoro-fairy-v1_0 already up to date"
  fi
  rm -rf "$stage_dir"
  trap - EXIT
fi
if [ -d kokoro-fairy-v1_0 ] && [ -d kokoro-multi-lang-v1_0 ]; then
  for shared in tokens.txt espeak-ng-data dict lexicon-us-en.txt lexicon-zh.txt date-zh.fst number-zh.fst phone-zh.fst; do
    if [ -e "kokoro-multi-lang-v1_0/$shared" ] && [ ! -e "kokoro-fairy-v1_0/$shared" ]; then
      ln -s "../kokoro-multi-lang-v1_0/$shared" "kokoro-fairy-v1_0/$shared"
    fi
  done
fi

echo "Voice models ready in $dest"
