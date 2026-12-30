"""Cloned voice profiles: a fixed reference clip and its transcript per voice.

Each profile is a directory under ``CLAUDE_HUB_VOICE_PROFILES_DIR``::

    <id>/profile.json   {"label": "...", "ref_text": "...", "language": "Chinese"}
    <id>/ref.wav        mono PCM16 reference clip (about 10 s)

A voice clone server (e.g. vLLM-Omni serving Qwen3-TTS Base) speaks any text in
the profile's voice. Profiles should be voices the user is entitled to use, such
as designed voices; ``scripts/voice-profile.py`` creates one from a description.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_PROFILE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Calibrated from acoustic forensics of ZZZ Fairy (Type-III General Sequential AI):
# - Horizontal macro prosody rail (suppresses human phrase rise/sighing tail drop while
#   keeping Mandarin lexical 4-tones crisp and legible) + optional semitone step lock;
# - Phase-locked digital harmonic vocoder core (H2/H3 > H1) gated to voiced frames so
#   consonants and sibilants stay razor sharp;
# - Bode single-sideband micro-detune (±18–21 Hz) + voiced sub-audio shimmer + measured
#   3.31 ms metallic chassis resonator & 10.98/15.43 ms dual-tap cybernetic doubler;
# - 16 ms syllable leveler compressing voiced intensity span to ~7.5–8.5 dB.
FAIRY_FX_PRESETS: Dict[str, Dict[str, float]] = {
    "fairy_comms": {
        "anchor_hz": 232.0,
        "macro_keep": 0.14,
        "local_scale": 0.85,
        "intra_flat": 0.45,
        "quant": 0.36,
        "h1_cut": 0.46,
        "tube_ms": 3.31,
        "tube_fb": 0.40,
        "twin_cents": 28.0,
        "twin_gain": 0.34,
        "oct_gain": 0.09,
        "ssb_hz": 19.5,
        "ssb_zero": 0.28,
        "ssb_delay": 0.14,
        "ring_hz": 38.0,
        "ring_depth": 0.14,
        "voc_mix": 0.26,
        "lvl_str": 0.65,
    },
    "fairy_mech_vocoder": {
        "anchor_hz": 228.0,
        "macro_keep": 0.10,
        "local_scale": 0.84,
        "intra_flat": 0.50,
        "quant": 0.48,
        "h1_cut": 0.54,
        "tube_ms": 3.31,
        "tube_fb": 0.46,
        "twin_cents": 32.0,
        "twin_gain": 0.38,
        "oct_gain": 0.11,
        "ssb_hz": 20.5,
        "ssb_zero": 0.32,
        "ssb_delay": 0.16,
        "ring_hz": 41.0,
        "ring_depth": 0.17,
        "voc_mix": 0.52,
        "lvl_str": 0.68,
    },
    "fairy_mech_step": {
        "anchor_hz": 234.0,
        "macro_keep": 0.07,
        "local_scale": 0.84,
        "intra_flat": 0.60,
        "quant": 0.68,
        "h1_cut": 0.50,
        "tube_ms": 3.31,
        "tube_fb": 0.43,
        "twin_cents": 36.0,
        "twin_gain": 0.40,
        "oct_gain": 0.13,
        "ssb_hz": 21.0,
        "ssb_zero": 0.30,
        "ssb_delay": 0.15,
        "ring_hz": 39.0,
        "ring_depth": 0.15,
        "voc_mix": 0.34,
        "lvl_str": 0.68,
    },
    "fairy_mech_calm": {
        "anchor_hz": 228.0,
        "macro_keep": 0.08,
        "local_scale": 0.82,
        "intra_flat": 0.48,
        "quant": 0.30,
        "h1_cut": 0.40,
        "tube_ms": 3.31,
        "tube_fb": 0.30,
        "twin_cents": 22.0,
        "twin_gain": 0.26,
        "oct_gain": 0.06,
        "ssb_hz": 18.0,
        "ssb_zero": 0.20,
        "ssb_delay": 0.10,
        "ring_hz": 36.0,
        "ring_depth": 0.10,
        "voc_mix": 0.16,
        "lvl_str": 0.70,
    },
    # Ultra-transparent prosody-only presets for SFT-trained native Fairy voice (zero vocoder/SSB buzz):
    "fairy_gentle_calm": {
        "anchor_hz": 227.0,
        "macro_keep": 0.34,
        "local_scale": 0.92,
        "intra_flat": 0.22,
        "quant": 0.0,
        "h1_cut": 0.0,
        "tube_ms": 3.31,
        "tube_fb": 0.0,
        "twin_cents": 0.0,
        "twin_gain": 0.0,
        "oct_gain": 0.0,
        "ssb_hz": 0.0,
        "ssb_zero": 0.0,
        "ssb_delay": 0.0,
        "ring_hz": 0.0,
        "ring_depth": 0.0,
        "voc_mix": 0.0,
        "lvl_str": 0.35,
    },
    "fairy_gentle_comms": {
        "anchor_hz": 227.0,
        "macro_keep": 0.30,
        "local_scale": 0.90,
        "intra_flat": 0.25,
        "quant": 0.0,
        "h1_cut": 0.12,
        "tube_ms": 3.31,
        "tube_fb": 0.12,
        "twin_cents": 0.0,
        "twin_gain": 0.0,
        "oct_gain": 0.0,
        "ssb_hz": 0.0,
        "ssb_zero": 0.0,
        "ssb_delay": 0.0,
        "ring_hz": 0.0,
        "ring_depth": 0.0,
        "voc_mix": 0.0,
        "lvl_str": 0.42,
    },
}


@dataclass(frozen=True)
class VoiceProfile:
    id: str
    label: str
    ref_text: str
    ref_wav: bytes
    language: str = "Auto"
    fx: Optional[str] = None
    speed: Optional[float] = None
    order: int = 100
    service_url: Optional[str] = None
    model: Optional[str] = None
    speaker: Optional[str] = None

    @property
    def ref_audio_url(self) -> str:
        return "data:audio/wav;base64," + base64.b64encode(self.ref_wav).decode()

    def ref_pcm(self) -> tuple[bytes, int]:
        import io

        with wave.open(io.BytesIO(self.ref_wav)) as clip:
            return clip.readframes(clip.getnframes()), clip.getframerate()

    def apply_fx(self, pcm: bytes, sample_rate: int) -> bytes:
        return apply_profile_fx(pcm, sample_rate, self.fx)

    def has_post_process(self, *, explicit_speed: Optional[float] = None) -> bool:
        has_pace = (
            explicit_speed is None and self.speed is not None and abs(self.speed - 1.0) > 1e-3
        )
        return bool(self.fx) or has_pace

    def apply_post(
        self,
        pcm: bytes,
        sample_rate: int,
        *,
        explicit_speed: Optional[float] = None,
        trim_pauses: bool = True,
    ) -> bytes:
        out = apply_profile_fx(pcm, sample_rate, self.fx) if self.fx else pcm
        if explicit_speed is None and self.speed is not None and abs(self.speed - 1.0) > 1e-3:
            out = apply_wsola_pace(out, sample_rate, self.speed, trim_pauses=trim_pauses)
        return out


def apply_wsola_pace(
    pcm: bytes,
    sample_rate: int,
    speed: Optional[float],
    *,
    trim_pauses: bool = True,
) -> bytes:
    """Pitch-locked 1-sample cross-correlation WSOLA time-scale modification.

    Preserves vocal timbre, F0 contour, and harmonics with zero EQ or FFT phase smear.
    """
    if speed is None or abs(speed - 1.0) <= 1e-3:
        return pcm
    even_len = len(pcm) - (len(pcm) % 2)
    if even_len < 4 or sample_rate < 8000:
        return pcm[:even_len]
    import numpy as np

    wav = np.frombuffer(pcm[:even_len], dtype="<i2").astype(np.float32) / 32768.0
    if len(wav) < int(0.06 * sample_rate):
        return pcm[:even_len]

    x = wav
    ola_speed = float(speed)
    if trim_pauses and speed > 1.0 and len(wav) >= int(0.35 * sample_rate):
        hop = max(1, int(0.010 * sample_rate))
        win = max(2, int(0.024 * sample_rate))
        n_f = max(1, (len(wav) - win) // hop + 1)
        sq = np.concatenate([[0.0], np.cumsum(wav.astype(np.float64) ** 2)])
        starts = np.arange(n_f) * hop
        rms = np.sqrt((sq[starts + win] - sq[starts]) / win + 1e-12)
        is_sil = rms < 0.0065
        pieces = []
        idx = 0
        xf = max(4, int(0.006 * sample_rate))
        while idx < n_f:
            j = idx
            while j < n_f and is_sil[j] == is_sil[idx]:
                j += 1
            s_i = idx * hop
            e_i = len(wav) if j == n_f else min(len(wav), j * hop)
            seg = wav[s_i:e_i]
            dur_s = len(seg) / float(sample_rate)
            if is_sil[idx]:
                if idx == 0 or j == n_f:
                    keep_n = min(len(seg), int(0.040 * sample_rate))
                    seg = seg[:keep_n] if idx == 0 else seg[len(seg) - keep_n :]
                elif dur_s > 0.135:
                    keep_s = 0.120 + 0.35 * (dur_s - 0.135)
                    keep_n = max(xf * 2, int(round(keep_s * sample_rate)))
                    if xf * 2 <= keep_n < len(seg):
                        h = keep_n // 2
                        t = np.linspace(0.0, 1.0, xf, dtype=np.float32)
                        tail_start = len(seg) - (keep_n - h)
                        mid = seg[h - xf : h] * (1.0 - t) + seg[tail_start : tail_start + xf] * t
                        seg = np.concatenate([seg[: h - xf], mid, seg[tail_start + xf :]])
            pieces.append(seg)
            idx = j
        x = np.concatenate(pieces) if pieces else wav
        # Pause tightening already supplies ~20% of the briskness on multi-clause speech
        ola_speed = 1.0 + 0.78 * (float(speed) - 1.0)

    win_n = int(round(0.030 * sample_rate))
    if win_n % 2 == 1:
        win_n += 1
    if len(x) < win_n * 2 or abs(ola_speed - 1.0) <= 1e-3:
        return bytes((np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())

    syn_hop = win_n // 2
    ana_hop = max(1, int(round(syn_hop * ola_speed)))
    tol = max(1, int(round(0.0085 * sample_rate)))
    w = 0.5 * (1.0 - np.cos(2.0 * np.pi * np.arange(win_n, dtype=np.float32) / win_n))

    out_cap = int(len(x) / ola_speed) + win_n * 3
    out = np.zeros(out_cap, dtype=np.float32)
    norm = np.zeros(out_cap, dtype=np.float32)
    x64 = x.astype(np.float64)
    cs2 = np.concatenate([[0.0], np.cumsum(x64 * x64)])

    ana_pos = 0
    syn_pos = 0
    prev_chosen = 0
    first = True
    while ana_pos + win_n <= len(x) and syn_pos + win_n <= out_cap:
        if first:
            chosen = ana_pos
            first = False
        else:
            ref_p = prev_chosen + syn_hop
            lo = max(0, ana_pos - tol)
            hi = min(len(x) - win_n, ana_pos + tol)
            if ref_p + syn_hop <= len(x) and hi > lo:
                ref = x[ref_p : ref_p + syn_hop]
                dots = np.correlate(x[lo : hi + syn_hop], ref, mode="valid")
                cand_idx = np.arange(lo, hi + 1)
                c_ener = np.sqrt(np.maximum(cs2[cand_idx + syn_hop] - cs2[cand_idx], 1e-12))
                chosen = int(lo + int(np.argmax(dots / c_ener)))
            else:
                chosen = min(max(0, ana_pos), len(x) - win_n)
        out[syn_pos : syn_pos + win_n] += x[chosen : chosen + win_n] * w
        norm[syn_pos : syn_pos + win_n] += w
        prev_chosen = chosen
        ana_pos += ana_hop
        syn_pos += syn_hop

    valid_end = syn_pos + syn_hop
    mask = norm[:valid_end] > 1e-4
    res = np.zeros(valid_end, dtype=np.float32)
    res[mask] = out[:valid_end][mask] / norm[:valid_end][mask]
    return bytes((np.clip(res, -0.995, 0.995) * 32767.0).astype("<i2").tobytes())


def _median_filter_1d(values: Any, kernel: int) -> Any:
    import numpy as np

    if kernel <= 1 or len(values) < kernel:
        return values.copy()
    pad = kernel // 2
    padded = np.pad(values, (pad, pad), mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(padded, kernel)
    return np.median(windows, axis=-1)


def _hilbert_freq_shift(signal: Any, sample_rate: int, shift_hz: float) -> Any:
    import numpy as np

    n = len(signal)
    spec = np.fft.fft(signal)
    analytic_mask = np.zeros(n, dtype=np.float64)
    analytic_mask[0] = 1.0
    if n % 2 == 0:
        analytic_mask[n // 2] = 1.0
        analytic_mask[1 : n // 2] = 2.0
    else:
        analytic_mask[1 : (n + 1) // 2] = 2.0
    analytic = np.fft.ifft(spec * analytic_mask)
    t = np.arange(n, dtype=np.float64) / float(sample_rate)
    return np.real(analytic * np.exp(2j * np.pi * shift_hz * t)).astype(np.float32)


def _psola_flatten_and_detune(
    samples: Any, sample_rate: int, preset: Dict[str, float]
) -> tuple[Any, Any, Any, Any, Any, Any]:
    import numpy as np

    n = len(samples)
    zeros = np.zeros(n, dtype=np.float32)
    empty = np.zeros(0, dtype=np.float64)
    if n < int(0.16 * sample_rate):
        return samples.astype(np.float32), zeros, zeros, zeros, empty, empty
    chk_freqs = np.fft.rfftfreq(n, 1.0 / float(sample_rate))
    chk_power = np.abs(np.fft.rfft(samples)) ** 2
    vocal_e = float(np.sum(chk_power[(chk_freqs >= 130.0) & (chk_freqs <= 900.0)]))
    speech_e = float(np.sum(chk_power[(chk_freqs >= 130.0) & (chk_freqs <= 8000.0)]) + 1e-12)
    if vocal_e < 0.03 * speech_e:
        return samples.astype(np.float32), zeros, zeros, zeros, empty, empty
    try:
        import parselmouth  # type: ignore[import-not-found]
        from parselmouth.praat import call  # type: ignore[import-not-found]
    except ImportError:
        return samples.astype(np.float32), zeros, zeros, zeros, empty, empty

    snd = parselmouth.Sound(samples.astype(np.float64), sampling_frequency=float(sample_rate))
    manip = call(snd, "To Manipulation", 0.008, 130.0, 410.0)
    pt = call(manip, "Extract pitch tier")
    n_pts = int(call(pt, "Get number of points"))
    if n_pts < 4:
        return samples.astype(np.float32), zeros, zeros, zeros, empty, empty

    times = np.array([call(pt, "Get time from index", i) for i in range(1, n_pts + 1)])
    freqs = np.array([call(pt, "Get value at index", i) for i in range(1, n_pts + 1)])
    med_f0 = float(np.median(freqs))
    # Extract phrase-level macro contour BEFORE clamping so sentence-final Mandarin
    # rising 2nd tones (e.g. "主人") preserve their relative upward slope!
    st_raw = 12.0 * np.log2(freqs / med_f0)
    k_med = min((len(st_raw) // 2) * 2 + 1, 55)
    macro = np.clip(_median_filter_1d(st_raw, k_med), -5.0, 5.0)
    local = np.clip(st_raw - macro, -4.0, 4.5)

    intra_flat = preset["intra_flat"]
    syll = local.copy()
    seg_start = 0
    for idx in range(1, len(times) + 1):
        if idx == len(times) or (times[idx] - times[idx - 1]) > 0.025:
            seg = local[seg_start:idx]
            if len(seg) >= 3 and abs(float(seg[-1] - seg[0])) < 1.6:
                syll[seg_start:idx] = (1.0 - intra_flat) * seg + intra_flat * float(np.median(seg))
            seg_start = idx

    base_st = macro * preset["macro_keep"] + syll * preset["local_scale"]
    anchor_midi = 69.0 + 12.0 * np.log2(preset["anchor_hz"] / 440.0)
    raw_midi = anchor_midi + base_st
    quant = preset["quant"]
    core_midi = (1.0 - quant) * raw_midi + quant * np.round(raw_midi)

    def _fit_len(arr: Any) -> Any:
        if len(arr) >= n:
            return arr[:n].astype(np.float32)
        return np.pad(arr.astype(np.float32), (0, n - len(arr)))

    def _resynth(semi_offset: float, ceiling_hz: float = 420.0) -> Any:
        target_hz = 440.0 * (2.0 ** ((core_midi + semi_offset - 69.0) / 12.0))
        tier = call("Create PitchTier", "t", 0.0, snd.total_duration)
        for tv, fv in zip(times, target_hz):
            call(tier, "Add point", float(tv), float(np.clip(fv, 135.0, ceiling_hz)))
        call([manip, tier], "Replace pitch tier")
        return _fit_len(call(manip, "Get resynthesis (overlap-add)").values[0])

    cents = preset["twin_cents"]
    y_main = _resynth(0.0)
    y_up = _resynth(+cents / 100.0) if preset["twin_gain"] > 0 else zeros
    y_dn = _resynth(-cents * 0.92 / 100.0) if preset["twin_gain"] > 0 else zeros
    y_oct = _resynth(+12.0, ceiling_hz=760.0) if preset["oct_gain"] > 0 else zeros
    return y_main, y_up, y_dn, y_oct, times, core_midi


def apply_profile_fx(pcm: bytes, sample_rate: int, fx: Optional[str]) -> bytes:
    """Apply calibrated cybernetic AI prosody & vocoder FX while preserving PCM16 length."""
    if fx is None or fx not in FAIRY_FX_PRESETS:
        return pcm
    even_len = len(pcm) - (len(pcm) % 2)
    if even_len < 512 or sample_rate < 8000:
        return pcm[:even_len]
    import numpy as np

    preset = FAIRY_FX_PRESETS[fx]
    samples = np.frombuffer(pcm[:even_len], dtype="<i2").astype(np.float32) / 32768.0
    n = len(samples)
    rms_in = float(np.sqrt(np.mean(samples * samples)) + 1e-8)
    if rms_in < 1e-5:
        return pcm[:even_len]

    y_main, y_up, y_dn, y_oct, v_times, core_midi = _psola_flatten_and_detune(
        samples, sample_rate, preset
    )

    freqs = np.fft.rfftfreq(n, 1.0 / float(sample_rate))
    bp_170_6500 = (1.0 / np.sqrt(1.0 + (170.0 / np.maximum(freqs, 1.0)) ** 6)) * (
        1.0 / np.sqrt(1.0 + (freqs / 6500.0) ** 6)
    )
    bp_900_7500 = (1.0 / np.sqrt(1.0 + (900.0 / np.maximum(freqs, 1.0)) ** 6)) * (
        1.0 / np.sqrt(1.0 + (freqs / 7500.0) ** 6)
    )

    def _band_filter(arr: Any, mask: Any) -> Any:
        return np.fft.irfft(np.fft.rfft(arr) * mask, n=n).astype(np.float32)

    has_voiced = len(v_times) >= 4
    v_gate = np.zeros(n, dtype=np.float32)
    if has_voiced:
        rad = max(1, int(0.015 * sample_rate))
        for tv in v_times:
            c_idx = int(tv * sample_rate)
            v_gate[max(0, c_idx - rad) : min(n, c_idx + rad)] = 1.0
        sm = max(1, int(0.008 * sample_rate))
        v_gate = np.convolve(v_gate, np.ones(sm, dtype=np.float32) / sm, mode="same").astype(
            np.float32
        )

    # 1) Phase-locked digital harmonic vocoder carrier (synthesized cybernetic vocal cords)
    voc_mix = preset["voc_mix"]
    if voc_mix > 0.0 and has_voiced:
        t_arr = np.arange(n, dtype=np.float32) / float(sample_rate)
        f_inst = np.interp(
            t_arr,
            v_times,
            440.0 * (2.0 ** ((core_midi - 69.0) / 12.0)),
            left=0.0,
            right=0.0,
        )
        phase = np.cumsum(2.0 * np.pi * f_inst / float(sample_rate))
        buzz = np.zeros(n, dtype=np.float32)
        for kh in range(1, 22):
            weight = 0.45 if kh == 1 else (1.0 / ((kh - 0.5) ** 0.36))
            buzz += weight * np.cos(kh * phase).astype(np.float32)
        buzz *= v_gate
        win_v = min(512, max(64, (n // 4) * 2))
        hop_v = max(16, win_v // 4)
        ym_pad = np.pad(y_main, (win_v, win_v))
        bz_pad = np.pad(buzz, (win_v, win_v))
        hann = np.hanning(win_v).astype(np.float32)
        voc_out = np.zeros_like(ym_pad)
        ker = np.ones(7, dtype=np.float32) / 7.0
        for pos in range(0, len(ym_pad) - win_v, hop_v):
            sm_mag = np.abs(np.fft.rfft(ym_pad[pos : pos + win_v] * hann))
            sb_spec = np.fft.rfft(bz_pad[pos : pos + win_v] * hann)
            env_m = np.convolve(sm_mag, ker, mode="same")
            env_b = np.convolve(np.abs(sb_spec), ker, mode="same") + 1e-5
            voc_out[pos : pos + win_v] += (
                np.fft.irfft(sb_spec * (env_m / env_b), n=win_v).astype(np.float32) * hann
            )
        y_voc = _band_filter(voc_out[win_v : win_v + n] * 0.5, bp_170_6500)
        y_core = (1.0 - 0.50 * voc_mix) * y_main + voc_mix * y_voc
    else:
        y_core = y_main

    # 2) Voiced sub-audio shimmer + zero-delay & dual-tap Bode SSB interference
    t_sec = np.arange(n, dtype=np.float32) / float(sample_rate)
    if preset["ring_depth"] > 0.0 and has_voiced:
        rhz = preset["ring_hz"]
        ring_mod = 1.0 + preset["ring_depth"] * v_gate * (
            0.70 * np.cos(2.0 * np.pi * rhz * t_sec)
            + 0.30 * np.sin(2.0 * np.pi * (rhz * 1.618) * t_sec)
        )
        y_core = y_core * ring_mod

    ssb_del = np.zeros(n, dtype=np.float32)
    y_ssb_zero = np.zeros(n, dtype=np.float32)
    if has_voiced and (preset["ssb_zero"] > 0.0 or preset["ssb_delay"] > 0.0):
        y_band = _band_filter(y_core, bp_170_6500) * (0.35 + 0.65 * v_gate)
        ssb_u = _hilbert_freq_shift(y_band, sample_rate, +preset["ssb_hz"])
        ssb_d = _hilbert_freq_shift(y_band, sample_rate, -preset["ssb_hz"] * 0.91)
        y_ssb_zero = 0.52 * ssb_u + 0.48 * ssb_d
        d1_s = int(0.01098 * sample_rate)
        d2_s = int(0.01543 * sample_rate)
        if d1_s < n:
            ssb_del[d1_s:] += 0.55 * ssb_u[:-d1_s]
        if d2_s < n:
            ssb_del[d2_s:] += 0.45 * ssb_d[:-d2_s]

    d1 = int(0.01098 * sample_rate)
    d2 = int(0.01543 * sample_rate)
    d_oct = int(0.0058 * sample_rate)
    tw_buf = np.zeros(n, dtype=np.float32)
    oct_buf = np.zeros(n, dtype=np.float32)
    if preset["twin_gain"] > 0.0:
        if d1 < n:
            tw_buf[d1:] += 0.55 * y_up[:-d1]
        if d2 < n:
            tw_buf[d2:] += 0.45 * y_dn[:-d2]
    if preset["oct_gain"] > 0.0 and d_oct < n:
        oct_buf[d_oct:] = y_oct[:-d_oct]

    y_sum = (
        y_core
        + preset["ssb_zero"] * y_ssb_zero
        + preset["ssb_delay"] * ssb_del
        + preset["twin_gain"] * _band_filter(tw_buf, bp_170_6500)
        + preset["oct_gain"] * _band_filter(oct_buf, bp_900_7500)
    )

    # 3) Measured 3.31 ms damped metallic chassis resonator + H1 de-flesh + forward EQ
    if preset["tube_fb"] == 0.0 and preset["h1_cut"] == 0.0:
        y_eq = y_sum.astype(np.float32)
    else:
        spec = np.fft.rfft(y_sum)
        damp = 1.0 / np.sqrt(1.0 + (freqs / 4800.0) ** 4)
        h_tube = 1.0 / (
            1.0
            - preset["tube_fb"]
            * damp
            * np.exp((-2j * np.pi * (preset["tube_ms"] / 1000.0)) * freqs)
        )
        hp150 = 1.0 / np.sqrt(1.0 + (150.0 / np.maximum(freqs, 1.0)) ** 6)
        h1_notch = 1.0 - preset["h1_cut"] * np.exp(-0.5 * ((freqs - 220.0) / 55.0) ** 2)
        h23_lift = 1.0 + 0.30 * np.exp(-0.5 * ((freqs - 560.0) / 170.0) ** 2)
        scoop = 1.0 - 0.22 * np.exp(-0.5 * ((freqs - 1060.0) / 350.0) ** 2)
        presence = 1.0 + 0.38 * np.exp(-0.5 * ((freqs - 2850.0) / 920.0) ** 2)
        air = 1.0 + 0.28 / (1.0 + np.exp(-(freqs - 6800.0) / 900.0))
        lp = 1.0 / np.sqrt(1.0 + (freqs / 11500.0) ** 10)
        chassis = 1.0 - 0.06 * np.exp((-2j * np.pi * 0.00075) * freqs)
        transfer = h_tube * hp150 * h1_notch * h23_lift * scoop * presence * air * lp * chassis
        y_eq = np.fft.irfft(spec * transfer, n=n).astype(np.float32)

    # 4) Fast 16 ms syllable leveler (flattens human stress bounce on speech)
    if has_voiced:
        win = max(1, int(0.016 * sample_rate))
        env = np.sqrt(
            np.maximum(
                np.convolve(y_eq * y_eq, np.ones(win, dtype=np.float32) / win, mode="same"),
                1e-8,
            )
        )
        voiced_env = env[v_gate > 0.3] if np.any(v_gate > 0.3) else env
        target_env = float(np.median(voiced_env)) if len(voiced_env) else 0.08
        gate_thr = max(target_env * 0.16, 1e-5)
        gain = (target_env / np.maximum(env, gate_thr)) ** preset["lvl_str"]
        g_win = max(1, int(0.010 * sample_rate))
        smooth_gain = np.convolve(
            np.clip(gain, 0.32, 2.55),
            np.ones(g_win, dtype=np.float32) / g_win,
            mode="same",
        )
        mask = np.clip((env - gate_thr * 0.55) / (gate_thr * 0.75 + 1e-8), 0.0, 1.0)
        shaped = (y_eq * (mask * smooth_gain + (1.0 - mask) * 0.88)).astype(np.float32)
    else:
        shaped = y_eq.astype(np.float32)

    # Soft 3 ms boundary ramp prevents clicks across streamed blocks while keeping framing.
    fade_n = min(max(1, int(0.003 * sample_rate)), n // 16)
    if fade_n > 1 and has_voiced:
        ramp = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32))
        shaped[:fade_n] *= ramp
        shaped[-fade_n:] *= ramp[::-1]

    rms_out = float(np.sqrt(np.mean(shaped * shaped)) + 1e-8)
    scale = rms_in / rms_out
    peak = float(np.max(np.abs(shaped)) * scale + 1e-8)
    if peak > 0.92:
        scale *= 0.92 / peak
    normalized = np.clip(shaped * scale, -0.98, 0.98)
    return bytes((normalized * 32767.0).astype("<i2").tobytes())


def load_profiles(root: Optional[Path]) -> Dict[str, VoiceProfile]:
    """Load valid profiles; skip (and log) malformed ones instead of failing voice mode."""
    loaded: list[VoiceProfile] = []
    if root is None or not root.expanduser().is_dir():
        return {}
    for directory in sorted(root.expanduser().iterdir()):
        if not directory.is_dir() or not _PROFILE_ID.fullmatch(directory.name):
            continue
        try:
            meta = json.loads((directory / "profile.json").read_text(encoding="utf-8"))
            ref_wav = (directory / "ref.wav").read_bytes()
            with wave.open(str(directory / "ref.wav")) as clip:
                if clip.getnchannels() != 1 or clip.getsampwidth() != 2:
                    raise ValueError("reference must be mono PCM16")
            ref_text = str(meta["ref_text"]).strip()
            if not ref_text:
                raise ValueError("empty ref_text")
            raw_order = meta.get("order", 100)
            order = (
                int(raw_order)
                if isinstance(raw_order, (int, float)) and not isinstance(raw_order, bool)
                else 100
            )
            raw_fx = meta.get("fx")
            fx = str(raw_fx).strip() if isinstance(raw_fx, str) and raw_fx.strip() else None
            raw_speed = meta.get("speed")
            speed = (
                float(raw_speed)
                if isinstance(raw_speed, (int, float))
                and not isinstance(raw_speed, bool)
                and 0.5 <= float(raw_speed) <= 2.0
                else None
            )
            raw_url = meta.get("service_url")
            service_url = (
                str(raw_url).strip().rstrip("/")
                if isinstance(raw_url, str) and str(raw_url).strip()
                else None
            )
            raw_model = meta.get("model")
            model = (
                str(raw_model).strip()
                if isinstance(raw_model, str) and str(raw_model).strip()
                else None
            )
            raw_speaker = meta.get("speaker")
            speaker = (
                str(raw_speaker).strip()
                if isinstance(raw_speaker, str) and str(raw_speaker).strip()
                else None
            )
        except (OSError, ValueError, KeyError, wave.Error) as exc:
            logger.warning("Skipping voice profile %s: %s", directory.name, exc)
            continue
        loaded.append(
            VoiceProfile(
                directory.name,
                str(meta.get("label") or directory.name),
                ref_text,
                ref_wav,
                str(meta.get("language") or "Auto"),
                fx=fx,
                speed=speed,
                order=order,
                service_url=service_url,
                model=model,
                speaker=speaker,
            )
        )
    loaded.sort(key=lambda item: (item.order, item.id))
    return {item.id: item for item in loaded}
