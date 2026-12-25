"""CS46L06 hardware biquad EQ coefficient builder and EqualizerAPO parser.

Each CS46L06 EQ slot runs a cascade of biquad sections in signed two's-complement
Q2.30 fixed point (+1.0 = 0x40000000, range [-2.0, +2.0)):

    y[n] = w0*x[n] + w1*x[n-1] + w4*x[n-2] + w2*y[n-1] + w3*y[n-2]

In standard cookbook notation H(z) = (b0 + b1*z^-1 + b2*z^-2) / (a0 + a1*z^-1 + a2*z^-2),
the five 32-bit words per stage are [+b0/a0, +b1/a0, -a1/a0, -a2/a0, +b2/a0].
"""

from __future__ import annotations

import cmath
import math
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass

Q30 = 1 << 30
INT32_MIN = -(1 << 31)
INT32_MAX = (1 << 31) - 1
DEFAULT_DSP_RATE = 48800.0  # Measured 48660-48980 Hz across two A2155 units.
BUTTERWORTH_Q = math.sqrt(0.5)
MAX_WORDS_PER_REPORT = 13

# (selector_mask, 0x0C pair index, max biquad stages, supports 0x0A built-in presets)
SLOTS: dict[str, tuple[int, int, int, bool]] = {
    "48k": (0x0001, 0, 7, True),
    "192k": (0x0002, 1, 7, False),
    "mic": (0x0004, 2, 7, True),
    "slot4": (0x0008, 3, 3, True),
}

_APO_PREAMP_RE = re.compile(r"^Preamp:\s*([+-]?\d+(?:\.\d+)?)\s*dB\b", re.IGNORECASE)
_APO_FILTER_RE = re.compile(
    r"^Filter(?:\s+\d+)?:\s*(ON|OFF)\s+([A-Za-z0-9]+)\b(.*)$", re.IGNORECASE
)
_APO_PARAM_RE = re.compile(r"\b(Fc|Gain|Q)\s+([+-]?\d+(?:\.\d+)?)", re.IGNORECASE)

_FILTER_ALIASES = {
    "pk": "pk",
    "peq": "pk",
    "ls": "ls",
    "lsc": "ls",
    "hs": "hs",
    "hsc": "hs",
    "lp": "lp",
    "lpq": "lp",
    "hp": "hp",
    "hpq": "hp",
    "no": "no",
    "notch": "no",
    "ap": "ap",
    "allpass": "ap",
}


@dataclass(frozen=True)
class FilterSpec:
    kind: str
    freq_hz: float = 0.0
    gain_db: float = 0.0
    q: float = BUTTERWORTH_Q
    raw_words: tuple[int, int, int, int, int] | None = None

    def describe(self) -> str:
        if self.kind == "q30" and self.raw_words is not None:
            return "q30:" + ",".join(f"0x{w & 0xFFFFFFFF:08x}" for w in self.raw_words)
        if self.kind in ("pk", "ls", "hs"):
            return f"{self.kind.upper()} {self.freq_hz:g} Hz {self.gain_db:+g} dB Q={self.q:g}"
        return f"{self.kind.upper()} {self.freq_hz:g} Hz Q={self.q:g}"


def _to_q30(value: float) -> int:
    q = round(value * Q30)
    if not INT32_MIN <= q <= INT32_MAX:
        raise ValueError(f"Coefficient {value:.6f} overflows signed Q2.30 range [-2.0, +2.0)")
    return q


def _check_stable(a1: float, a2: float) -> None:
    # Jury stability criterion for 1 + a1*z^-1 + a2*z^-2: |a2| < 1 and |a1| < 1 + a2.
    if not (abs(a2) < 1.0 and abs(a1) < 1.0 + a2):
        raise ValueError(f"Unstable IIR poles (a1={a1:.6f}, a2={a2:.6f})")


def biquad_coeffs(spec: FilterSpec, fs: float = DEFAULT_DSP_RATE) -> tuple[float, ...]:
    """Return normalized (b0, b1, b2, a1, a2) with a0 == 1 for an RBJ filter spec."""
    if not (math.isfinite(fs) and fs > 0):
        raise ValueError(f"Invalid sample rate {fs}")
    if not (0.0 < spec.freq_hz < fs / 2.0):
        raise ValueError(f"Frequency {spec.freq_hz:g} Hz must be in (0, {fs / 2.0:g}) Hz")
    if not (math.isfinite(spec.q) and spec.q > 0.0):
        raise ValueError(f"Q must be positive, got {spec.q}")
    if not math.isfinite(spec.gain_db):
        raise ValueError(f"Invalid gain {spec.gain_db}")

    w0 = math.tau * spec.freq_hz / fs
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2.0 * spec.q)

    if spec.kind == "pk":
        amp = 10.0 ** (spec.gain_db / 40.0)
        b0, b1, b2 = 1.0 + alpha * amp, -2.0 * cw, 1.0 - alpha * amp
        a0, a1, a2 = 1.0 + alpha / amp, -2.0 * cw, 1.0 - alpha / amp
    elif spec.kind == "ls":
        amp = 10.0 ** (spec.gain_db / 40.0)
        two_sqrt_a_alpha = 2.0 * math.sqrt(amp) * alpha
        b0 = amp * ((amp + 1.0) - (amp - 1.0) * cw + two_sqrt_a_alpha)
        b1 = 2.0 * amp * ((amp - 1.0) - (amp + 1.0) * cw)
        b2 = amp * ((amp + 1.0) - (amp - 1.0) * cw - two_sqrt_a_alpha)
        a0 = (amp + 1.0) + (amp - 1.0) * cw + two_sqrt_a_alpha
        a1 = -2.0 * ((amp - 1.0) + (amp + 1.0) * cw)
        a2 = (amp + 1.0) + (amp - 1.0) * cw - two_sqrt_a_alpha
    elif spec.kind == "hs":
        amp = 10.0 ** (spec.gain_db / 40.0)
        two_sqrt_a_alpha = 2.0 * math.sqrt(amp) * alpha
        b0 = amp * ((amp + 1.0) + (amp - 1.0) * cw + two_sqrt_a_alpha)
        b1 = -2.0 * amp * ((amp - 1.0) + (amp + 1.0) * cw)
        b2 = amp * ((amp + 1.0) + (amp - 1.0) * cw - two_sqrt_a_alpha)
        a0 = (amp + 1.0) - (amp - 1.0) * cw + two_sqrt_a_alpha
        a1 = 2.0 * ((amp - 1.0) - (amp + 1.0) * cw)
        a2 = (amp + 1.0) - (amp - 1.0) * cw - two_sqrt_a_alpha
    elif spec.kind == "lp":
        b0, b1, b2 = (1.0 - cw) / 2.0, 1.0 - cw, (1.0 - cw) / 2.0
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    elif spec.kind == "hp":
        b0, b1, b2 = (1.0 + cw) / 2.0, -(1.0 + cw), (1.0 + cw) / 2.0
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    elif spec.kind == "no":
        b0, b1, b2 = 1.0, -2.0 * cw, 1.0
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    elif spec.kind == "ap":
        b0, b1, b2 = 1.0 - alpha, -2.0 * cw, 1.0 + alpha
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
    else:
        raise ValueError(f"Unsupported filter type {spec.kind!r}")

    nb0, nb1, nb2, na1, na2 = b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0
    _check_stable(na1, na2)
    return nb0, nb1, nb2, na1, na2


def encode_bank(
    specs: Sequence[FilterSpec],
    *,
    stages: int = 7,
    preamp_db: float = 0.0,
    fs: float = DEFAULT_DSP_RATE,
) -> list[int]:
    """Encode up to `stages` filters + optional preamp into CS46L06 Q2.30 words."""
    if not math.isfinite(preamp_db):
        raise ValueError(f"Invalid preamp {preamp_db}")
    if len(specs) > stages:
        raise ValueError(f"Slot supports at most {stages} biquad stages, got {len(specs)}")

    # Convert each filter into normalized floating-point stages or raw Q2.30 words.
    encoded: list[list[int] | list[float]] = []
    for spec in specs:
        if spec.kind == "q30":
            assert spec.raw_words is not None
            encoded.append(list(spec.raw_words))
        else:
            b0, b1, b2, a1, a2 = biquad_coeffs(spec, fs)
            encoded.append([b0, b1, -a1, -a2, b2])
    while len(encoded) < stages:
        encoded.append([1.0, 0.0, 0.0, 0.0, 0.0])

    # Fold preamp and any per-stage Q2.30 numerator overflow across floating-point stages.
    float_indices = [i for i, st in enumerate(encoded) if isinstance(st[0], float)]
    if preamp_db != 0.0 and not float_indices:
        raise ValueError("Cannot apply --eq-preamp when every stage is raw q30")
    remaining = 10.0 ** (preamp_db / 20.0) if preamp_db != 0.0 else 1.0
    limit = 1.99
    for idx in float_indices:
        st = encoded[idx]
        peak_b = max(abs(st[0]), abs(st[1]), abs(st[4]))
        if peak_b > limit:
            scale = limit / peak_b
            st[0] *= scale  # b0
            st[1] *= scale  # b1
            st[4] *= scale  # b2
            remaining /= scale

    if remaining != 1.0 and float_indices:
        if remaining < 1.0:
            st = encoded[float_indices[0]]
            st[0] *= remaining
            st[1] *= remaining
            st[4] *= remaining
        else:
            rem = remaining
            for _ in range(len(float_indices)):
                if rem <= 1.0 + 1e-12:
                    break
                elig = [
                    idx
                    for idx in float_indices
                    if max(abs(encoded[idx][0]), abs(encoded[idx][1]), abs(encoded[idx][4]))
                    < limit - 1e-9
                ]
                if not elig:
                    break
                share = rem ** (1.0 / len(elig))
                for idx in elig:
                    st = encoded[idx]
                    peak_b = max(abs(st[0]), abs(st[1]), abs(st[4]), 1e-12)
                    step = min(share, limit / peak_b)
                    st[0] *= step
                    st[1] *= step
                    st[4] *= step
                    rem /= step
            if rem > 1.0 + 1e-6:
                st = encoded[float_indices[0]]
                st[0] *= rem
                st[1] *= rem
                st[4] *= rem

    words: list[int] = []
    for st in encoded:
        if isinstance(st[0], int):
            words.extend(int(w) for w in st)
        else:
            words.extend(_to_q30(float(v)) for v in st)
    return words


def _log_freq_grid(count: int = 120, fs: float = DEFAULT_DSP_RATE) -> list[float]:
    hi = min(20000.0, 0.49 * fs)
    if count <= 1:
        return [20.0]
    return [20.0 * ((hi / 20.0) ** (k / (count - 1))) for k in range(count)]


def frequency_response_db(
    words: Sequence[int],
    freqs_hz: Sequence[float],
    fs: float = DEFAULT_DSP_RATE,
) -> list[float]:
    """Compute magnitude response in dB at `freqs_hz` for a Q2.30 biquad bank."""
    stages = len(words) // 5
    coeffs = [tuple(words[5 * s + j] / Q30 for j in range(5)) for s in range(stages)]
    out: list[float] = []
    for f in freqs_hz:
        zi = cmath.exp(-1j * math.tau * f / fs)
        zi2 = zi * zi
        resp = 1.0 + 0.0j
        for w0, w1, w2, w3, w4 in coeffs:
            resp *= (w0 + w1 * zi + w4 * zi2) / (1.0 - w2 * zi - w3 * zi2)
        out.append(20.0 * math.log10(max(1e-12, abs(resp))))
    return out


def float_frequency_response_db(
    specs: Sequence[FilterSpec],
    freqs_hz: Sequence[float],
    *,
    preamp_db: float = 0.0,
    fs: float = DEFAULT_DSP_RATE,
) -> list[float]:
    """Compute unquantized cascade magnitude response in dB (never overflows Q2.30)."""
    stages: list[tuple[float, float, float, float, float]] = []
    for spec in specs:
        if spec.kind == "q30":
            assert spec.raw_words is not None
            w0, w1, w2, w3, w4 = (w / Q30 for w in spec.raw_words)
            stages.append((w0, w1, w2, w3, w4))
        else:
            b0, b1, b2, a1, a2 = biquad_coeffs(spec, fs)
            stages.append((b0, b1, -a1, -a2, b2))
    out: list[float] = []
    for f in freqs_hz:
        zi = cmath.exp(-1j * math.tau * f / fs)
        zi2 = zi * zi
        resp = 1.0 + 0.0j
        for w0, w1, w2, w3, w4 in stages:
            resp *= (w0 + w1 * zi + w4 * zi2) / (1.0 - w2 * zi - w3 * zi2)
        out.append(preamp_db + 20.0 * math.log10(max(1e-12, abs(resp))))
    return out


def max_gain_db(words: Sequence[int], fs: float = DEFAULT_DSP_RATE) -> float:
    """Estimate peak passband gain (20 Hz to 20 kHz) of a Q2.30 biquad bank."""
    return max(frequency_response_db(words, _log_freq_grid(120, fs), fs))


def recommended_preamp_db(
    specs: Sequence[FilterSpec],
    *,
    fs: float = DEFAULT_DSP_RATE,
) -> float:
    """Return a <= 0 dB preamp (0.1 dB steps) preventing >0 dBFS passband peaks."""
    if not specs:
        return 0.0
    peak = max(float_frequency_response_db(specs, _log_freq_grid(240, fs), fs=fs))
    if peak <= 0.0:
        return 0.0
    return -math.ceil(peak * 10.0) / 10.0


def _parse_int32(token: str) -> int:
    val = int(token, 0)
    if 0x80000000 <= val <= 0xFFFFFFFF:
        val -= 0x100000000
    if not INT32_MIN <= val <= INT32_MAX:
        raise ValueError(f"Q2.30 word {token!r} out of 32-bit range")
    return val


def parse_filter_spec(text: str) -> FilterSpec:
    """Parse an inline filter specification such as 'pk:1000:-6:2' or 'ls:105:+3.5:0.71'."""
    parts = [p.strip() for p in text.strip().split(":")]
    if len(parts) < 2:
        raise ValueError(
            f"Invalid filter {text!r}. Expected type:freq[:gain[:Q]] (e.g. pk:1000:-6:2)"
        )
    raw_kind = parts[0].lower()
    if raw_kind == "q30":
        raw_tokens = [t.strip() for t in parts[1].split(",")]
        if len(parts) != 2 or len(raw_tokens) != 5:
            raise ValueError(f"Invalid q30 filter {text!r}. Expected q30:w0,w1,w2,w3,w4")
        w0, w1, w2, w3, w4 = (_parse_int32(tok) for tok in raw_tokens)
        _check_stable(-w2 / Q30, -w3 / Q30)
        return FilterSpec("q30", raw_words=(w0, w1, w2, w3, w4))

    kind = _FILTER_ALIASES.get(raw_kind)
    if kind is None:
        raise ValueError(f"Unknown filter type {parts[0]!r} in {text!r}")

    freq = float(parts[1])
    if kind in ("pk", "ls", "hs"):
        if len(parts) not in (3, 4):
            raise ValueError(f"{parts[0]} filter requires type:freq:gain[:Q], got {text!r}")
        gain = float(parts[2])
        q = float(parts[3]) if len(parts) == 4 else BUTTERWORTH_Q
        return FilterSpec(kind, freq_hz=freq, gain_db=gain, q=q)

    if len(parts) not in (2, 3):
        raise ValueError(f"{parts[0]} filter requires type:freq[:Q], got {text!r}")
    q = float(parts[2]) if len(parts) == 3 else BUTTERWORTH_Q
    return FilterSpec(kind, freq_hz=freq, q=q)


_APO_EXPORT_KINDS = {
    "pk": "PK",
    "ls": "LSC",
    "hs": "HSC",
    "lp": "LPQ",
    "hp": "HPQ",
    "no": "NO",
    "ap": "AP",
}


def parse_apo_entries(
    text: str, *, include_off: bool = True
) -> tuple[float, list[tuple[bool, FilterSpec]]]:
    """Parse an EqualizerAPO / AutoEq file into (preamp_db, [(enabled, FilterSpec), ...])."""
    preamp_db = 0.0
    entries: list[tuple[bool, FilterSpec]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m_pre = _APO_PREAMP_RE.match(line)
        if m_pre:
            preamp_db += float(m_pre.group(1))
            continue
        m_flt = _APO_FILTER_RE.match(line)
        if not m_flt:
            raise ValueError(f"Line {lineno}: unrecognized EqualizerAPO directive {line!r}")
        state, raw_kind, rest = m_flt.groups()
        enabled = state.upper() == "ON"
        if raw_kind.lower() == "none" or (not enabled and not include_off):
            continue
        kind = _FILTER_ALIASES.get(raw_kind.lower())
        if kind is None:
            if not enabled:
                continue
            raise ValueError(f"Line {lineno}: unsupported filter type {raw_kind!r}")
        params = {k.lower(): float(v) for k, v in _APO_PARAM_RE.findall(rest)}
        if "fc" not in params:
            if not enabled:
                continue
            raise ValueError(f"Line {lineno}: missing Fc frequency in {line!r}")
        gain = params.get("gain", 0.0)
        if kind in ("pk", "ls", "hs") and "gain" not in params:
            if not enabled:
                continue
            raise ValueError(f"Line {lineno}: missing Gain in {line!r}")
        q = params.get("q", BUTTERWORTH_Q)
        entries.append((enabled, FilterSpec(kind, freq_hz=params["fc"], gain_db=gain, q=q)))
    return preamp_db, entries


def parse_apo_text(text: str) -> tuple[float, list[FilterSpec]]:
    """Parse an EqualizerAPO / AutoEq text configuration into (preamp_db, active_filters)."""
    preamp_db, entries = parse_apo_entries(text, include_off=False)
    return preamp_db, [spec for enabled, spec in entries if enabled]


def format_apo_text(
    preamp_db: float,
    entries: Sequence[tuple[bool, FilterSpec]],
) -> str:
    """Format preamp and (enabled, FilterSpec) bands as an EqualizerAPO text preset."""
    lines = [f"Preamp: {preamp_db:.2f} dB"]
    for idx, (enabled, spec) in enumerate(entries, 1):
        state = "ON" if enabled else "OFF"
        if spec.kind == "q30":
            lines.append(f"# Filter {idx} ({state}): {spec.describe()}")
            continue
        apo_kind = _APO_EXPORT_KINDS[spec.kind]
        if spec.kind in ("pk", "ls", "hs"):
            lines.append(
                f"Filter {idx}: {state} {apo_kind} Fc {spec.freq_hz:g} Hz "
                f"Gain {spec.gain_db:+.2f} dB Q {spec.q:.3f}"
            )
        else:
            lines.append(f"Filter {idx}: {state} {apo_kind} Fc {spec.freq_hz:g} Hz Q {spec.q:.3f}")
    return "\n".join(lines) + "\n"


def build_preset_frame(slot: str, preset_id: int) -> bytes:
    """Build 64-byte HVCI 0x0A report staging a built-in EQ preset (0..4)."""
    selector, _, _, supports_preset = SLOTS[slot]
    if not supports_preset:
        raise ValueError(f"Slot {slot!r} does not support built-in 0x0A presets")
    if not 0 <= preset_id <= 4:
        raise ValueError(f"Preset ID must be 0..4, got {preset_id}")
    payload = struct.pack("<HI", selector, preset_id)
    return struct.pack("<BBHHH", 1, 0x0A, 0, 0, len(payload)) + payload + bytes(56 - len(payload))


def build_load_frames(slot: str, words: Sequence[int]) -> list[bytes]:
    """Build 64-byte HVCI 0x0B reports uploading a full custom Q2.30 biquad bank."""
    selector, _, stages, _ = SLOTS[slot]
    expected_words = stages * 5
    if len(words) != expected_words:
        raise ValueError(f"Slot {slot!r} requires {expected_words} words, got {len(words)}")
    frames: list[bytes] = []
    for offset in range(0, expected_words, MAX_WORDS_PER_REPORT):
        chunk = words[offset : offset + MAX_WORDS_PER_REPORT]
        payload = struct.pack(f"<HBB{len(chunk)}i", selector, offset, len(chunk), *chunk)
        frame = (
            struct.pack("<BBHHH", 1, 0x0B, 0, 0, len(payload)) + payload + bytes(56 - len(payload))
        )
        frames.append(frame)
    return frames


def build_mode_frame(slot: str, mode: int) -> bytes:
    """Build 64-byte HVCI 0x0C report switching one slot to mode (1, 2, or 4)."""
    if mode not in (1, 2, 4):
        raise ValueError(f"Invalid EQ mode {mode}")
    _, pair_index, _, _ = SLOTS[slot]
    payload = bytearray(8)
    payload[pair_index * 2 + 1] = mode
    return struct.pack("<BBHHH", 1, 0x0C, 0, 0, 8) + bytes(payload) + bytes(48)
