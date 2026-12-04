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

for archive in \
  asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17 \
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
# When CLAUDE_HUB_FAIRY_CPU_MODEL_SRC points to a directory or archive containing
# model.onnx + voices.bin, install it and link shared Kokoro lexicon/espeak assets.
fairy_src="${CLAUDE_HUB_FAIRY_CPU_MODEL_SRC:-}"
if [ -n "$fairy_src" ] && [ ! -f kokoro-fairy-v1_0/model.onnx ]; then
  echo "Installing distilled Fairy CPU model from $fairy_src…"
  mkdir -p kokoro-fairy-v1_0
  if [ -d "$fairy_src" ]; then
    cp -f "$fairy_src/model.onnx" "$fairy_src/voices.bin" kokoro-fairy-v1_0/
  else
    tar xzf "$fairy_src" -C kokoro-fairy-v1_0
  fi
fi
if [ -d kokoro-fairy-v1_0 ] && [ -d kokoro-multi-lang-v1_0 ]; then
  for shared in tokens.txt espeak-ng-data dict lexicon-us-en.txt lexicon-zh.txt date-zh.fst number-zh.fst phone-zh.fst; do
    if [ -e "kokoro-multi-lang-v1_0/$shared" ] && [ ! -e "kokoro-fairy-v1_0/$shared" ]; then
      ln -s "../kokoro-multi-lang-v1_0/$shared" "kokoro-fairy-v1_0/$shared"
    fi
  done
fi

echo "Voice models ready in $dest"
