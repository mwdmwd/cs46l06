"""Textual TUI for the Apple CS46L06 USB-C headphone adapter.

True-color interface with native mouse and keyboard support:
- Live 2x4 Unicode Braille frequency-response plot (20 Hz-20 kHz) with clipping
  highlight and selected-band frequency marker
- Interactive 7-band (or 3-band on slot4) parametric EQ editor with per-slot
  state, Live Apply, Auto-Preamp, and EqualizerAPO Load/Save
- Built-in ROM preset selector (0..4 via 0x0A + mode 2) and flat EQ reset
- Honest EU Volume Limit (0x17) control with +6 dB safety confirmation modal
"""

from __future__ import annotations

import math
import os
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Protocol, cast

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    Select,
    Static,
)
from textual.widgets.option_list import Option

import cs46l06_eq as eq_dsp

SLOT_ORDER = ("48k", "192k", "mic", "slot4")
FILTER_TYPES = ("pk", "ls", "hs", "lp", "hp", "no", "ap")
GAIN_TYPES = frozenset(("pk", "ls", "hs"))
EQ_MODE_NAMES = {0: "default", 1: "flat", 2: "preset", 4: "custom"}

PRESET_DESCRIPTIONS = {
    0: "Preset 0: flat (±0.06 dB on 48k)",
    1: "Preset 1: flat (±0.06 dB on 48k)",
    2: "Preset 2: flat (±0.06 dB on 48k)",
    3: "Preset 3: −2.9 dB @ 3 kHz, −4.2 dB @ 9 kHz",
    4: "Preset 4: +3.9 dB @ 80 Hz, −15.3 dB @ 3 kHz, −7.5 dB @ 7 kHz",
}

_BRAILLE_BITS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))
_PLOT_STYLES = {
    "empty": "",
    "zero": "#4ade80",
    "marker": "bold #f472b6",
    "curve": "bold #facc15",
    "clip": "bold #ef4444",
    "node": "bold #0f172a on #38bdf8",
    "node_hover": "bold #0f172a on #7dd3fc",
    "node_sel": "bold #ffffff on #ec4899",
    "node_sel_off": "bold #f472b6 on #334155",
    "node_drag": "bold #0f172a on #facc15",
}


@dataclass
class AdapterInfo:
    device_path: str = ""
    hvci_version: int = 0
    firmware: str = "?"
    dfu_vid: int = 0
    dfu_pid: int = 0
    tail_bcd: int = 0
    jack_raw: int = 0
    factory_eu_raw: bytes = b""
    eq_slots: dict[str, tuple[int, int]] = field(
        default_factory=lambda: {name: (0, 0) for name in SLOT_ORDER}
    )
    headset_id: int = 0
    session_eu: bool | None = None

    @property
    def jack_label(self) -> str:
        return {0: "UNPLUGGED", 1: "PLUGGED"}.get(self.jack_raw, f"0x{self.jack_raw:02x}")

    @property
    def factory_eu_label(self) -> str:
        if not self.factory_eu_raw:
            return "UNKNOWN"
        return "ON (-6 dB)" if self.factory_eu_raw[0] & 1 else "OFF (0 dB)"

    @property
    def session_eu_label(self) -> str:
        if self.session_eu is None:
            return "UNKNOWN (no readback)"
        return "ON (-6 dB)" if self.session_eu else "OFF (+6 dB FULL)"

    @property
    def session_eu_short(self) -> str:
        if self.session_eu is None:
            return "UNKNOWN"
        return "ON (-6 dB)" if self.session_eu else "OFF (+6 dB!)"


@dataclass
class BandState:
    enabled: bool = False
    kind: str = "pk"
    freq_hz: float = 1000.0
    gain_db: float = 0.0
    q: float = 1.41
    raw_words: tuple[int, int, int, int, int] | None = None

    def to_spec(self) -> eq_dsp.FilterSpec:
        if self.kind == "q30" and self.raw_words is not None:
            return eq_dsp.FilterSpec("q30", raw_words=self.raw_words)
        return eq_dsp.FilterSpec(self.kind, freq_hz=self.freq_hz, gain_db=self.gain_db, q=self.q)

    @classmethod
    def from_spec(cls, spec: eq_dsp.FilterSpec, *, enabled: bool = True) -> BandState:
        return cls(
            enabled=enabled,
            kind=spec.kind,
            freq_hz=spec.freq_hz if spec.freq_hz > 0 else 1000.0,
            gain_db=spec.gain_db,
            q=spec.q if spec.q > 0 else eq_dsp.BUTTERWORTH_Q,
            raw_words=spec.raw_words,
        )


def default_bands(stages: int) -> list[BandState]:
    """Return musical, initially disabled starter bands for a slot."""
    presets = (
        [("hp", 120.0, 0.0, 0.71), ("pk", 1000.0, 0.0, 1.41), ("lp", 8000.0, 0.0, 0.71)]
        if stages == 3
        else [
            ("ls", 60.0, 0.0, 0.71),
            ("pk", 200.0, 0.0, 1.41),
            ("pk", 500.0, 0.0, 1.41),
            ("pk", 1000.0, 0.0, 1.41),
            ("pk", 3000.0, 0.0, 1.41),
            ("pk", 6000.0, 0.0, 1.41),
            ("hs", 10000.0, 0.0, 0.71),
        ]
    )
    return [BandState(False, k, fc, g, q) for k, fc, g, q in presets[:stages]]


@dataclass
class SlotEditorState:
    slot: str
    stages: int
    bands: list[BandState]
    preamp_db: float = 0.0
    dsp_rate: float = eq_dsp.DEFAULT_DSP_RATE
    dirty: bool = False

    def active_specs(self) -> list[eq_dsp.FilterSpec]:
        return [band.to_spec() for band in self.bands if band.enabled]

    def encode_words(self) -> list[int]:
        return eq_dsp.encode_bank(
            self.active_specs(), stages=self.stages, preamp_db=self.preamp_db, fs=self.dsp_rate
        )

    def peak_gain_db(self) -> float:
        specs = self.active_specs()
        if not specs:
            return self.preamp_db
        freqs = eq_dsp.log_freq_grid(200, self.dsp_rate)
        return max(
            eq_dsp.float_frequency_response_db(
                specs, freqs, preamp_db=self.preamp_db, fs=self.dsp_rate
            )
        )


def _round_freq(value: float, max_hz: float) -> float:
    clamped = max(10.0, min(max_hz, value))
    if clamped < 100.0:
        return round(clamped, 1)
    return round(clamped) if clamped < 1000.0 else round(clamped / 10.0) * 10.0


class TuiState:
    """Pure-Python EQ editor state shared across slots."""

    def __init__(self, info: AdapterInfo | None = None) -> None:
        self.info = info or AdapterInfo()
        self.slots: dict[str, SlotEditorState] = {
            name: SlotEditorState(name, eq_dsp.SLOTS[name][2], default_bands(eq_dsp.SLOTS[name][2]))
            for name in SLOT_ORDER
        }
        self.active_slot = "48k"
        self.selected_index = 0
        self.live_apply = False
        self.last_apo_path = "cs46l06-eq.txt"

    @property
    def current(self) -> SlotEditorState:
        return self.slots[self.active_slot]

    @property
    def selected_band(self) -> BandState:
        return self.current.bands[self.selected_index]

    def select_slot(self, slot: str) -> None:
        if slot not in self.slots:
            raise ValueError(f"Unknown slot {slot!r}")
        self.active_slot = slot
        self.selected_index = min(self.selected_index, self.current.stages - 1)

    def cycle_slot(self, step: int = 1) -> str:
        self.select_slot(SLOT_ORDER[(SLOT_ORDER.index(self.active_slot) + step) % len(SLOT_ORDER)])
        return self.active_slot

    def toggle_band(self, index: int | None = None) -> BandState:
        band = self.current.bands[self.selected_index if index is None else index]
        band.enabled = not band.enabled
        self.current.dirty = True
        return band

    def cycle_band_type(self, step: int = 1) -> BandState:
        band = self.selected_band
        idx = (
            (FILTER_TYPES.index(band.kind) + step) % len(FILTER_TYPES)
            if band.kind in FILTER_TYPES
            else 0
        )
        band.kind, band.raw_words, band.enabled = FILTER_TYPES[idx], None, True
        self.current.dirty = True
        return band

    def nudge_band(self, field_name: str, direction: int, scale: str = "normal") -> bool:
        band = self.selected_band
        if band.kind == "q30":
            return False
        if field_name == "freq":
            ratio = {"fine": 1.01, "normal": 2.0 ** (1 / 12), "coarse": 2.0 ** (1 / 3)}[scale]
            max_hz = min(22000.0, math.floor(self.current.dsp_rate * 0.48))
            band.freq_hz = _round_freq(
                band.freq_hz * (ratio if direction > 0 else 1 / ratio), max_hz
            )
        elif field_name == "gain":
            if band.kind not in GAIN_TYPES:
                return False
            step = {"fine": 0.1, "normal": 0.5, "coarse": 2.0}[scale]
            band.gain_db = max(-24.0, min(18.0, round(band.gain_db + direction * step, 2)))
        elif field_name == "q":
            delta = (
                (0.02 if band.q < 2 else 0.05)
                if scale == "fine"
                else (0.5 if band.q < 4 else 1.0)
                if scale == "coarse"
                else (0.1 if band.q < 2 else 0.25)
            )
            band.q = max(0.1, min(25.0, round(band.q + direction * delta, 3)))
        else:
            return False
        band.enabled = True
        self.current.dirty = True
        return True

    def clear_band(self, index: int | None = None) -> None:
        idx = self.selected_index if index is None else index
        self.current.bands[idx] = default_bands(self.current.stages)[idx]
        self.current.dirty = True

    def auto_preamp(self) -> float:
        rec = eq_dsp.recommended_preamp_db(self.current.active_specs(), fs=self.current.dsp_rate)
        self.current.preamp_db = rec
        self.current.dirty = True
        return rec

    def load_apo_text(self, text: str, *, source: str = "file") -> int:
        preamp, entries = eq_dsp.parse_apo_entries(text, include_off=True)
        stages = self.current.stages
        enabled_entries = [(on, spec) for on, spec in entries if on]
        if len(enabled_entries) > stages:
            raise ValueError(
                f"{source} has {len(enabled_entries)} active filters, "
                f"but slot {self.active_slot} supports at most {stages}"
            )
        chosen = list(entries)
        if len(chosen) > stages:
            chosen = (
                enabled_entries + [e for e in entries if not e[0]][: stages - len(enabled_entries)]
            )
        bands = [BandState.from_spec(spec, enabled=on) for on, spec in chosen]
        defaults = default_bands(stages)
        bands.extend(defaults[len(bands) :])
        self.current.preamp_db, self.current.bands, self.current.dirty = (
            round(preamp, 2),
            bands,
            True,
        )
        return len(enabled_entries)

    def dump_apo_text(self) -> str:
        return eq_dsp.format_apo_text(
            self.current.preamp_db, [(b.enabled, b.to_spec()) for b in self.current.bands]
        )


class ReplyHeaderProto(Protocol):
    @property
    def argument(self) -> int: ...
    @property
    def size(self) -> int: ...


class HidProtocol(Protocol):
    PROTOCOL_VERSION: bytes
    DEVICE_INFO: bytes
    DFU_IDS: bytes
    JACK_PRESENCE: bytes
    QUERY: bytes
    EQ_STATUS: bytes
    HEADSET_ID: bytes
    DISABLE_EQ: bytes

    @property
    def GAIN(self) -> Mapping[str, bytes]: ...

    def exchange(
        self,
        fd: int,
        request: bytes,
        seconds: float,
        verbose: bool,
        *,
        expected_size: int | None = None,
        pre_wait: float = 0.2,
    ) -> tuple[ReplyHeaderProto, bytes]: ...


class AdapterSession:
    """Thin HVCI protocol wrapper around an already-verified hidraw FD."""

    def __init__(
        self, proto: HidProtocol, fd: int, device_path: str, *, seconds: float = 2.0
    ) -> None:
        self.proto, self.fd, self.seconds = proto, fd, seconds
        self.info = AdapterInfo(device_path=device_path)

    def _xchg(
        self, request: bytes, *, expected_size: int | None = None, pre_wait: float = 0.005
    ) -> tuple[ReplyHeaderProto, bytes]:
        return self.proto.exchange(
            self.fd, request, self.seconds, False, expected_size=expected_size, pre_wait=pre_wait
        )

    def _tx(
        self, request: bytes, *, expected_size: int | None = None, pre_wait: float = 0.005
    ) -> bytes:
        reply, frame = self._xchg(request, expected_size=expected_size, pre_wait=pre_wait)
        return frame[8 : 8 + reply.size]

    def _read_eq_slots(self) -> dict[str, tuple[int, int]]:
        data = self._tx(self.proto.EQ_STATUS)
        self.info.eq_slots = {
            name: (data[i * 5], int.from_bytes(data[i * 5 + 1 : i * 5 + 5], "little"))
            for i, name in enumerate(SLOT_ORDER)
        }
        return self.info.eq_slots

    def refresh(self, *, initial: bool = False) -> AdapterInfo:
        ver_reply, _ = self._xchg(self.proto.PROTOCOL_VERSION, pre_wait=0.05 if initial else 0.005)
        dev_info = self._tx(self.proto.DEVICE_INFO)
        _, dfu_frame = self._xchg(self.proto.DFU_IDS)
        self.info.hvci_version = ver_reply.argument
        self.info.firmware = ".".join(str(b) for b in reversed(dev_info[32:36]))
        self.info.dfu_vid, self.info.dfu_pid = struct.unpack_from("<II", dfu_frame, 8)
        self.info.tail_bcd = struct.unpack_from("<H", dfu_frame, 16)[0]
        self.info.jack_raw = self._tx(self.proto.JACK_PRESENCE)[0]
        self.info.factory_eu_raw = self._tx(self.proto.QUERY)
        self._read_eq_slots()
        self.info.headset_id = int.from_bytes(self._tx(self.proto.HEADSET_ID), "little")
        return self.info

    def apply_peq(
        self,
        slot: str,
        specs: Sequence[eq_dsp.FilterSpec],
        *,
        preamp_db: float = 0.0,
        fs: float = eq_dsp.DEFAULT_DSP_RATE,
    ) -> float:
        words = eq_dsp.encode_bank(specs, stages=eq_dsp.SLOTS[slot][2], preamp_db=preamp_db, fs=fs)
        peak = eq_dsp.max_gain_db(words, fs=fs)
        for req in eq_dsp.build_load_frames(slot, words):
            self._tx(req, expected_size=0)
        self._tx(eq_dsp.build_mode_frame(slot, 4), expected_size=4)
        mode, _ = self._read_eq_slots()[slot]
        if mode != 4:
            raise RuntimeError(f"EQ readback mismatch on {slot}: mode={mode}, expected 4.")
        return peak

    def apply_preset(self, slot: str, preset_id: int) -> None:
        self._tx(eq_dsp.build_preset_frame(slot, preset_id), expected_size=0)
        self._tx(eq_dsp.build_mode_frame(slot, 2), expected_size=4)
        mode, active = self._read_eq_slots()[slot]
        if mode != 2 or active != preset_id:
            raise RuntimeError(f"EQ readback mismatch on {slot}: mode={mode}, preset={active}.")

    def set_flat(self, slot: str) -> None:
        self._tx(eq_dsp.build_mode_frame(slot, 1), expected_size=4)
        if self._read_eq_slots()[slot][0] != 1:
            raise RuntimeError(f"EQ readback mismatch on {slot}: expected flat mode 1.")

    def _require_a2155_profile(self, pre_wait: float) -> None:
        factory = self._tx(self.proto.QUERY, pre_wait=pre_wait)
        self.info.factory_eu_raw = factory
        if factory != bytes.fromhex("01 00 00"):
            raise RuntimeError(
                f"Unrecognised factory profile {factory.hex(' ')}. Settings unchanged."
            )

    def disable_all_eq(self) -> None:
        self._require_a2155_profile(0.05)
        self._tx(self.proto.DISABLE_EQ)
        self._read_eq_slots()

    def set_eu_mode(self, eu_on: bool) -> None:
        self._require_a2155_profile(0.2)
        try:
            self._tx(self.proto.GAIN["eu-on" if eu_on else "eu-off"], pre_wait=0.2)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(f"{exc} Runtime gain unconfirmed.") from exc
        self.info.session_eu = eu_on


def render_response_plot(
    specs: Sequence[eq_dsp.FilterSpec],
    width: int,
    height: int,
    *,
    preamp_db: float = 0.0,
    fs: float = eq_dsp.DEFAULT_DSP_RATE,
    selected_freq: float | None = None,
    y_range: tuple[float, float] | None = None,
) -> tuple[list[list[tuple[str, str]]], float, float, float]:
    """Rasterize frequency response (20 Hz-20 kHz) into a 2x4 Unicode Braille grid."""
    if width <= 0 or height <= 0:
        return [], -18.0, 12.0, preamp_db

    px_w, px_h = width * 2, height * 4
    lo_hz, hi_hz = 20.0, min(20000.0, 0.49 * fs)
    freqs = [lo_hz * ((hi_hz / lo_hz) ** (x / max(1, px_w - 1))) for x in range(px_w)]
    gains = (
        eq_dsp.float_frequency_response_db(specs, freqs, preamp_db=preamp_db, fs=fs)
        if specs
        else [preamp_db] * px_w
    )
    peak_db, min_db = max(gains), min(gains)
    if y_range is not None:
        y_min, y_max = y_range
    else:
        y_max = 12.0 + 6.0 * max(0, min(2, math.ceil((peak_db - 11.0) / 6.0)))
        y_min = -18.0 - 6.0 * max(0, min(3, math.ceil((-17.0 - min_db) / 6.0)))

    def db_to_py(db: float) -> int:
        clamped = max(y_min, min(y_max, db))
        return max(
            0, min(px_h - 1, round((y_max - clamped) / max(1e-6, y_max - y_min) * (px_h - 1)))
        )

    zero_row = db_to_py(0.0) // 4
    marker_col = (
        max(
            0,
            min(
                width - 1,
                round(math.log(selected_freq / lo_hz) / math.log(hi_hz / lo_hz) * (width - 1)),
            ),
        )
        if selected_freq is not None and lo_hz <= selected_freq <= hi_hz
        else None
    )

    masks = [[0] * width for _ in range(height)]
    styles = [["empty"] * width for _ in range(height)]
    prev_py: int | None = None
    for x, db in enumerate(gains):
        py = db_to_py(db)
        y0, y1 = (py, py) if prev_py is None else (min(prev_py, py), max(prev_py, py))
        col, dx, is_clip = x // 2, x % 2, db > 0.3
        for yy in range(y0, y1 + 1):
            row, dy = yy // 4, yy % 4
            masks[row][col] |= _BRAILLE_BITS[dx][dy]
            if is_clip:
                styles[row][col] = "clip"
            elif styles[row][col] != "clip":
                styles[row][col] = "curve"
        prev_py = py

    grid = [[(" ", "empty")] * width for _ in range(height)]
    for r in range(height):
        for c in range(width):
            if masks[r][c]:
                grid[r][c] = (chr(0x2800 + masks[r][c]), styles[r][c])
            elif r == zero_row and marker_col == c:
                grid[r][c] = ("┼", "marker")
            elif r == zero_row:
                grid[r][c] = ("┄", "zero")
            elif marker_col == c:
                grid[r][c] = ("┆", "marker")
    return grid, y_min, y_max, peak_db


def _format_hz(hz: float) -> str:
    return f"{hz / 1000:.2f} kHz" if hz >= 1000.0 else f"{hz:.0f} Hz"


class FrequencyPlot(Widget):
    """Live 2x4 Unicode Braille frequency-response plot with direct mouse curve editing."""

    ALLOW_SELECT = False

    class BandSelected(Message):
        """Posted when a band node is selected directly on the plot."""

    class BandChanged(Message):
        """Posted when a band is dragged, toggled, or scroll-adjusted on the plot."""

        def __init__(self, *, commit: bool) -> None:
            super().__init__()
            self.commit = commit

    def __init__(self, state: TuiState, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.state = state
        self._y_range: tuple[float, float] = (-18.0, 12.0)
        self._drag_y_range: tuple[float, float] | None = None
        self._dragging: bool = False
        self._hover: tuple[int, int] | None = None
        self._hover_band: int | None = None
        self._last_click: tuple[float, int, int] | None = None

    @property
    def drag_y_range(self) -> tuple[float, float] | None:
        return self._drag_y_range

    def _geometry(self) -> tuple[int, int, float, float, float, float]:
        plot_w = max(10, self.content_size.width - 5)
        plot_h = max(3, self.content_size.height - 1)
        lo_hz = 20.0
        hi_hz = min(20000.0, 0.49 * self.state.current.dsp_rate)
        y_min, y_max = self._drag_y_range or self._y_range
        return plot_w, plot_h, lo_hz, hi_hz, y_min, y_max

    def _band_cell(
        self,
        band: BandState,
        plot_w: int,
        plot_h: int,
        lo_hz: float,
        hi_hz: float,
        y_min: float,
        y_max: float,
    ) -> tuple[int, int] | None:
        if band.kind == "q30" or not (lo_hz <= band.freq_hz <= hi_hz):
            return None
        col = max(
            0,
            min(
                plot_w - 1,
                round(math.log(band.freq_hz / lo_hz) / math.log(hi_hz / lo_hz) * (plot_w - 1)),
            ),
        )
        y_db = (band.gain_db if band.kind in GAIN_TYPES else 0.0) + self.state.current.preamp_db
        clamped = max(y_min, min(y_max, y_db))
        row = max(
            0, min(plot_h - 1, round((y_max - clamped) / max(1e-6, y_max - y_min) * (plot_h - 1)))
        )
        return row, col

    def _event_to_plot(
        self, event: events.MouseEvent, *, clamp: bool = False
    ) -> tuple[int, int] | None:
        offset = event.get_content_offset(self)
        if offset is None:
            return None
        plot_w, plot_h, *_ = self._geometry()
        px, py = offset.x - 5, offset.y
        if clamp:
            return max(0, min(plot_w - 1, px)), max(0, min(plot_h - 1, py))
        if 0 <= px < plot_w and 0 <= py < plot_h:
            return px, py
        return None

    def _hit_test(self, px: int, py: int) -> int | None:
        plot_w, plot_h, lo_hz, hi_hz, y_min, y_max = self._geometry()
        best: tuple[int, int, int] | None = None
        for idx, band in enumerate(self.state.current.bands):
            if not band.enabled and idx != self.state.selected_index:
                continue
            cell = self._band_cell(band, plot_w, plot_h, lo_hz, hi_hz, y_min, y_max)
            if cell is None:
                continue
            row, col = cell
            dx, dy = abs(col - px), abs(row - py)
            if dx <= 2 and dy <= 1:
                dist = dx * dx + dy * dy * 4
                prio = 0 if idx == self.state.selected_index else 1
                cand = (dist, prio, idx)
                if best is None or cand < best:
                    best = cand
        return None if best is None else best[2]

    def _px_to_freq_db(self, px: int, py: int) -> tuple[float, float]:
        plot_w, plot_h, lo_hz, hi_hz, y_min, y_max = self._geometry()
        freq = lo_hz * math.pow(hi_hz / lo_hz, px / max(1, plot_w - 1))
        y_db = y_max - (py / max(1, plot_h - 1)) * (y_max - y_min)
        return freq, y_db

    def _apply_drag(self, idx: int, px: int, py: int, *, fine: bool = False) -> bool:
        band = self.state.current.bands[idx]
        if band.kind == "q30":
            return False
        freq, y_db = self._px_to_freq_db(px, py)
        max_hz = min(22000.0, math.floor(self.state.current.dsp_rate * 0.48))
        band.freq_hz = _round_freq(freq, max_hz)
        if band.kind in GAIN_TYPES:
            step = 0.1 if fine else 0.5
            raw_gain = y_db - self.state.current.preamp_db
            band.gain_db = max(-24.0, min(18.0, round(raw_gain / step) * step))
        band.enabled = True
        self.state.current.dirty = True
        return True

    def on_mouse_down(self, event: events.MouseDown) -> None:
        pos = self._event_to_plot(event)
        if pos is None:
            return
        px, py = pos
        slot = self.state.current
        hit = self._hit_test(px, py)

        # Right-click toggles ON/OFF (or cycles filter type with Shift).
        if event.button == 3:
            target = self.state.selected_index if hit is None else hit
            self.state.selected_index = target
            if event.shift:
                self.state.cycle_band_type()
            else:
                self.state.toggle_band(target)
            self.post_message(self.BandSelected())
            self.post_message(self.BandChanged(commit=True))
            self.refresh()
            event.stop()
            return

        now = time.monotonic()
        is_double = (
            event.button == 1
            and self._last_click is not None
            and now - self._last_click[0] <= 0.4
            and abs(px - self._last_click[1]) <= 1
            and abs(py - self._last_click[2]) <= 1
        )
        self._last_click = (now, px, py) if event.button == 1 else None

        # Middle-click, Ctrl+click, or double-click on open space spawns a free PK band.
        if event.button == 2 or (event.button == 1 and hit is None and (is_double or event.ctrl)):
            free_idx = next((i for i, b in enumerate(slot.bands) if not b.enabled), None)
            if free_idx is not None:
                self.state.selected_index = free_idx
                band = slot.bands[free_idx]
                band.kind, band.raw_words = "pk", None
                self._drag_y_range = self._y_range
                self._dragging = True
                self.capture_mouse()
                self._apply_drag(free_idx, px, py, fine=event.shift)
                self.post_message(self.BandSelected())
                self.post_message(self.BandChanged(commit=False))
                self.refresh()
                event.stop()
                return

        if event.button != 1:
            return

        self._drag_y_range = self._y_range
        self._dragging = True
        self.capture_mouse()
        if hit is not None:
            self.state.selected_index = hit
            self.post_message(self.BandSelected())
        elif self._apply_drag(self.state.selected_index, px, py, fine=event.shift):
            self.post_message(self.BandChanged(commit=False))
        self.refresh()
        event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._dragging:
            pos = self._event_to_plot(event, clamp=True)
            if pos is not None and self._apply_drag(
                self.state.selected_index, pos[0], pos[1], fine=event.shift
            ):
                self.post_message(self.BandChanged(commit=False))
                self.refresh()
            event.stop()
            return
        pos = self._event_to_plot(event)
        hover_band = None if pos is None else self._hit_test(*pos)
        if pos != self._hover or hover_band != self._hover_band:
            self._hover = pos
            self._hover_band = hover_band
            self.refresh()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._dragging:
            self._dragging = False
            self._drag_y_range = None
            self.release_mouse()
            self.post_message(self.BandChanged(commit=True))
            self.refresh()
            event.stop()

    def on_leave(self, _event: events.Leave) -> None:
        if not self._dragging and (self._hover is not None or self._hover_band is not None):
            self._hover = None
            self._hover_band = None
            self.refresh()

    def _on_wheel(self, event: events.MouseEvent, direction: int) -> None:
        pos = self._event_to_plot(event)
        if pos is None:
            return
        hit = self._hit_test(*pos)
        if hit is not None and hit != self.state.selected_index:
            self.state.selected_index = hit
            self.post_message(self.BandSelected())
        field_name, scale = ("gain", "fine") if event.shift else ("q", "normal")
        if self.state.nudge_band(field_name, direction, scale=scale):
            self.post_message(self.BandChanged(commit=True))
            self.refresh()
        event.stop()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._on_wheel(event, 1)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._on_wheel(event, -1)

    def render(self) -> Text:
        slot, band = self.state.current, self.state.selected_band
        sel_freq = band.freq_hz if band.kind != "q30" else None
        plot_w = max(10, self.content_size.width - 5)
        plot_h = max(3, self.content_size.height - 1)
        grid, y_min, y_max, peak_db = render_response_plot(
            slot.active_specs(),
            plot_w,
            plot_h,
            preamp_db=slot.preamp_db,
            fs=slot.dsp_rate,
            selected_freq=sel_freq,
            y_range=self._drag_y_range,
        )
        self._y_range = (y_min, y_max)
        lo_hz, hi_hz = 20.0, min(20000.0, 0.49 * slot.dsp_rate)

        # Overlay numbered draggable handles for enabled bands + selected band.
        for idx, b in enumerate(slot.bands):
            if idx == self.state.selected_index or not b.enabled:
                continue
            cell = self._band_cell(b, plot_w, plot_h, lo_hz, hi_hz, y_min, y_max)
            if cell is not None:
                style = "node_hover" if idx == self._hover_band else "node"
                grid[cell[0]][cell[1]] = (str(idx + 1), style)
        sel_cell = self._band_cell(band, plot_w, plot_h, lo_hz, hi_hz, y_min, y_max)
        if sel_cell is not None:
            sel_style = (
                "node_drag" if self._dragging else "node_sel" if band.enabled else "node_sel_off"
            )
            grid[sel_cell[0]][sel_cell[1]] = (str(self.state.selected_index + 1), sel_style)

        self.border_title = f"Response ({slot.slot}, {slot.dsp_rate:g} Hz)"
        peak_tag = f"CLIP {peak_db:+.1f} dB" if peak_db > 0.3 else f"Peak {peak_db:+.1f} dB"
        if self._dragging and band.kind != "q30":
            g_part = f" {band.gain_db:+.1f} dB" if band.kind in GAIN_TYPES else ""
            self.border_subtitle = (
                f"Drag #{self.state.selected_index + 1}: {band.kind.upper()} "
                f"{_format_hz(band.freq_hz)}{g_part} Q{band.q:.2f} | {peak_tag}"
            )
        elif self._hover_band is not None:
            hb = slot.bands[self._hover_band]
            g_part = f" {hb.gain_db:+.1f} dB" if hb.kind in GAIN_TYPES else ""
            self.border_subtitle = (
                f"#{self._hover_band + 1} {hb.kind.upper()} {_format_hz(hb.freq_hz)}{g_part} "
                f"Q{hb.q:.2f} | {peak_tag}"
            )
        elif self._hover is not None:
            hz, y_db = self._px_to_freq_db(*self._hover)
            self.border_subtitle = f"{_format_hz(hz)} {y_db:+.1f} dB | {peak_tag}"
        else:
            self.border_subtitle = peak_tag
        self.set_class(peak_db > 0.3, "clipping")

        zero_row = max(0, min(plot_h - 1, round((y_max / max(1e-6, y_max - y_min)) * (plot_h - 1))))
        out = Text()
        for r in range(plot_h):
            val = y_max - (y_max - y_min) * (r / max(1, plot_h - 1))
            lbl = (
                f"{round(y_max):+3d}"
                if r == 0
                else f"{round(y_min):+3d}"
                if r == plot_h - 1
                else "  0"
                if r == zero_row
                else f"{round(val):+3d}"
                if plot_h >= 7 and r % 2 == 0 and abs(r - zero_row) > 1
                else "   "
            )
            out.append(f"{lbl} │", style="#64748b")
            for ch, style_key in grid[r]:
                out.append(ch, style=_PLOT_STYLES[style_key])
            out.append("\n")

        out.append(" dB └", style="#64748b")
        axis, used = [" "] * plot_w, -1
        for hz, label in (
            (20, "20"),
            (50, "50"),
            (100, "100"),
            (200, "200"),
            (500, "500"),
            (1000, "1k"),
            (2000, "2k"),
            (5000, "5k"),
            (10000, "10k"),
            (20000, "20k"),
        ):
            if hz > hi_hz:
                continue
            cx = min(
                round((math.log(hz / lo_hz) / math.log(hi_hz / lo_hz)) * (plot_w - 1)),
                plot_w - len(label),
            )
            if cx > used:
                axis[cx : cx + len(label)] = list(label)
                used = cx + len(label) + 1
        out.append("".join(axis), style="#94a3b8")
        return out


class EuModeModal(ModalScreen[bool | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss(None)"),
        Binding("1", "dismiss(True)"),
        Binding("2", "dismiss(False)"),
    ]

    def __init__(self, info: AdapterInfo, *, default_off: bool = False) -> None:
        super().__init__()
        self.info, self.default_off = info, default_off

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-card"):
            yield Label("EU Volume Limit (HVCI 0x17)", classes="modal-title")
            yield Static(
                f"Factory OTP (0x33):  [b]{self.info.factory_eu_label}[/b]\n"
                f"Session (0x17):      [b]{self.info.session_eu_label}[/b]\n\n"
                "[bold #f87171]WARNING:[/] Disabling EU mode raises output by [b]+6 dB[/b] immediately.\n"
                "Lower playback volume before choosing EU OFF!",
                classes="modal-body",
            )
            with Horizontal(classes="modal-buttons"):
                yield Button("EU ON (-6 dB)", id="eu-on", variant="success", compact=True)
                yield Button("EU OFF (+6 dB)", id="eu-off", variant="error", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        self.query_one("#eu-off" if self.default_off else "#eu-on", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss({"eu-on": True, "eu-off": False}.get(event.button.id or ""))


class PresetModal(ModalScreen[int | None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(None)")]

    def __init__(self, slot: str, current_preset: int) -> None:
        super().__init__()
        self.slot, self.current_preset = slot, current_preset

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-card"):
            yield Label(f"Built-in ROM Presets - Slot {self.slot} (0x0A)", classes="modal-title")
            yield OptionList(*[Option(PRESET_DESCRIPTIONS[i], id=str(i)) for i in range(5)])
            with Horizontal(classes="modal-buttons"):
                yield Button("Activate", id="ok", variant="primary", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        ol = self.query_one(OptionList)
        ol.highlighted = self.current_preset if 0 <= self.current_preset <= 4 else 0
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id is not None:
            self.dismiss(int(event.option_id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        ol = self.query_one(OptionList)
        self.dismiss((ol.highlighted or 0) if event.button.id == "ok" else None)


class PathModal(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(None)")]

    def __init__(self, title: str, initial: str) -> None:
        super().__init__()
        self.dialog_title, self.initial = title, initial

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-card"):
            yield Label(self.dialog_title, classes="modal-title")
            yield Input(value=self.initial, placeholder="path/to/preset.txt", compact=True)
            with Horizontal(classes="modal-buttons"):
                yield Button("OK", id="ok", variant="primary", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(
            self.query_one(Input).value.strip() or None if event.button.id == "ok" else None
        )


class HelpModal(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss(None)"),
        Binding("q", "dismiss(None)"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-card"):
            yield Label("CS46L06 Console Help", classes="modal-title")
            yield Static(
                "[b]Direct Curve Mouse Editing (on the plot):[/b]\n"
                "  Left-drag node/plot  Move Frequency (X) & Gain (Y); Shift=0.1 dB\n"
                "  Double / Middle / Ctrl-click  Drop & enable a new PK band\n"
                "  Right-click node     Toggle ON/OFF (Shift+Right-click = Type)\n"
                "  Scroll wheel         Adjust Q (Shift+Scroll = fine Gain ±0.1 dB)\n\n"
                "[b]Keyboard & Band Editing:[/b]\n"
                "  ↑/↓ or 1..7        Select band; Space/t/Del = On/Type/Clear\n"
                "  +/-  [ / ]  , / .  Nudge Gain / Freq / Q on selected band\n"
                "  a / l              Auto-Preamp / Toggle Live Apply\n\n"
                "[b]Hardware Actions:[/b]\n"
                "  F2/w  F5/f  D      Apply custom EQ / Flat slot / All slots flat\n"
                "  F3/o  F4/S         Load / Save EqualizerAPO .txt preset\n"
                "  F6/p  F7/s         ROM Preset 0..4 / Switch EQ slot\n"
                "  F8/e  F9/r  Ctrl+P EU Volume Limit / Refresh / Command Palette\n\n"
                "[b]DSP Notes:[/b] ALSA volume (FU2) & EU mode (0x17) sit AFTER EQ.\n"
                "Use Auto-Preamp for boosts. Inter-stage headroom is +12 dB.",
                classes="modal-body",
            )
            with Horizontal(classes="modal-buttons"):
                yield Button("Close", id="close", variant="primary", compact=True)

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)


class CS46L06App(App[None]):
    """Main Textual application for CS46L06 EQ & EU-mode control."""

    TITLE = "CS46L06 Console"
    CSS = """
    Screen { background: #0b1120; color: #e2e8f0; }
    #workspace { height: 1fr; padding: 0 1; }
    #left-col { width: 1fr; margin-right: 1; }
    #right-col { width: 30; }
    #plot { height: 1fr; min-height: 6; border: round #38bdf8; background: #0f172a; padding: 0 1; }
    #plot.clipping { border: round #ef4444; }
    #eq-panel { height: auto; border: round #38bdf8; background: #0f172a; padding: 0 1; }
    #eq-panel.modified { border: round #facc15; }
    .bar { height: 1; margin-bottom: 0; }
    .slot-btn { min-width: 5; margin-right: 1; background: #1e293b; color: #cbd5e1; }
    .slot-btn.active { background: #0284c7; color: #ffffff; text-style: bold; }
    .lbl { padding: 0 1 0 0; color: #94a3b8; }
    #preamp-input { width: 8; }
    #rate-input { width: 8; }
    #btn-auto-pre { min-width: 6; margin: 0 1; }
    #live-check { margin-left: 1; }
    #bands-table { height: 8; background: #111827; margin: 1 0 0 0; }
    #band-idx { width: 4; color: #38bdf8; text-style: bold; }
    #band-type { width: 9; margin: 0 1; }
    #band-fc { width: 8; }
    #band-gain { width: 6; }
    #band-q { width: 6; }
    .nudge { min-width: 3; width: 3; }
    #band-clr { min-width: 5; margin-left: 1; }
    .side-card { height: auto; border: round #38bdf8; background: #0f172a; padding: 0 1; }
    #eu-card { border: round #f59e0b; }
    .btn-row { height: 1; margin-top: 0; }
    #eu-card .btn-row { margin-top: 1; }
    .btn-row Button { width: 1fr; min-width: 8; }
    .btn-row Button:first-of-type { margin-right: 1; }
    #btn-apply { width: 1fr; margin-bottom: 1; }
    ModalScreen { align: center middle; background: rgba(2, 6, 23, 0.78); }
    .modal-card { width: 62; height: auto; border: thick #38bdf8; background: #1e293b; padding: 1 2; }
    .modal-title { text-style: bold; color: #f8fafc; margin-bottom: 1; }
    .modal-body { color: #e2e8f0; margin-bottom: 1; }
    .modal-buttons { height: 1; align-horizontal: right; margin-top: 1; }
    .modal-buttons Button { margin-left: 1; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("f1", "help", "Help", priority=True),
        Binding("question_mark", "help", "Help", show=False),
        Binding("f2", "apply_eq", "Apply", priority=True),
        Binding("w", "apply_eq", "Apply", show=False),
        Binding("f3", "load_apo", "Load", priority=True),
        Binding("o", "load_apo", "Load", show=False),
        Binding("f4", "save_apo", "Save", priority=True),
        Binding("S", "save_apo", "Save", show=False),
        Binding("f5", "flat_slot", "Flat", priority=True),
        Binding("f", "flat_slot", "Flat", show=False),
        Binding("D", "disable_all", "All Flat", show=False),
        Binding("f6", "rom_preset", "Preset", priority=True),
        Binding("p", "rom_preset", "Preset", show=False),
        Binding("f7", "next_slot", "Slot", priority=True),
        Binding("s", "next_slot", "Slot", show=False),
        Binding("f8", "eu_modal", "EU Mode", priority=True),
        Binding("e", "eu_modal", "EU Mode", show=False),
        Binding("f9", "refresh_hw", "Refresh", show=False, priority=True),
        Binding("r", "refresh_hw", "Refresh", show=False),
        Binding("a", "auto_preamp", "AutoPre", show=False),
        Binding("l", "toggle_live", "Live", show=False),
        Binding("space", "toggle_band", "Toggle", show=False),
        Binding("t", "cycle_type", "Type", show=False),
        Binding("plus,equal", "nudge('gain', 1)", "+Gain", show=False),
        Binding("minus,underscore", "nudge('gain', -1)", "-Gain", show=False),
        Binding("right_square_bracket", "nudge('freq', 1)", "+Freq", show=False),
        Binding("left_square_bracket", "nudge('freq', -1)", "-Freq", show=False),
        Binding("full_stop", "nudge('q', 1)", "+Q", show=False),
        Binding("comma", "nudge('q', -1)", "-Q", show=False),
        Binding("delete", "clear_band", "Clear", show=False),
        Binding("f10", "quit", "Quit", priority=True),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, session: AdapterSession, state: TuiState) -> None:
        super().__init__()
        self.session, self.state = session, state
        self._last_live_push: float = 0.0
        self.sub_title = f"{session.info.device_path}  FW {session.info.firmware}"

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Horizontal(id="workspace"):
            with Vertical(id="left-col"):
                yield FrequencyPlot(self.state, id="plot")
                with Vertical(id="eq-panel"):
                    with Horizontal(classes="bar"):
                        for slot in SLOT_ORDER:
                            yield Button(slot, id=f"slot-{slot}", classes="slot-btn", compact=True)
                        yield Checkbox("Live", value=False, id="live-check", compact=True)
                    with Horizontal(classes="bar"):
                        yield Label("Pre:", classes="lbl")
                        yield Input(value="0.0", id="preamp-input", compact=True)
                        yield Button("Auto", id="btn-auto-pre", compact=True)
                        yield Label("Fs:", classes="lbl")
                        yield Input(
                            value=f"{self.state.current.dsp_rate:g}", id="rate-input", compact=True
                        )
                    yield DataTable[Text](id="bands-table", cursor_type="row", zebra_stripes=True)
                    with Horizontal(classes="bar"):
                        yield Label("#1", id="band-idx")
                        yield Checkbox("On", value=False, id="band-on", compact=True)
                        yield Select[str](
                            [(k.upper(), k) for k in FILTER_TYPES],
                            value=self.state.selected_band.kind
                            if self.state.selected_band.kind in FILTER_TYPES
                            else "pk",
                            allow_blank=False,
                            id="band-type",
                            compact=True,
                        )
                        yield Button("Clr", id="band-clr", compact=True)
                    with Horizontal(classes="bar"):
                        yield Label("Fc", classes="lbl")
                        yield Button("-", id="fc-dec", classes="nudge", compact=True)
                        yield Input(value="60.0", id="band-fc", compact=True)
                        yield Button("+", id="fc-inc", classes="nudge", compact=True)
                        yield Label("dB", classes="lbl")
                        yield Button("-", id="gain-dec", classes="nudge", compact=True)
                        yield Input(value="0.0", id="band-gain", compact=True)
                        yield Button("+", id="gain-inc", classes="nudge", compact=True)
                        yield Label("Q", classes="lbl")
                        yield Button("-", id="q-dec", classes="nudge", compact=True)
                        yield Input(value="0.71", id="band-q", compact=True)
                        yield Button("+", id="q-inc", classes="nudge", compact=True)
            with Vertical(id="right-col"):
                yield Static(id="adapter-card", classes="side-card")
                with Vertical(id="eu-card", classes="side-card"):
                    yield Static(id="eu-status")
                    with Horizontal(classes="btn-row"):
                        yield Button("EU ON", id="btn-eu-on", variant="success", compact=True)
                        yield Button("EU OFF +6dB", id="btn-eu-off", variant="error", compact=True)
                with Vertical(id="actions-card", classes="side-card"):
                    yield Button("Apply Custom EQ", id="btn-apply", variant="primary", compact=True)
                    with Horizontal(classes="btn-row"):
                        yield Button("Flat", id="btn-flat", compact=True)
                        yield Button("Preset", id="btn-preset", compact=True)
                    with Horizontal(classes="btn-row"):
                        yield Button("Load APO", id="btn-load", compact=True)
                        yield Button("Save APO", id="btn-save", compact=True)
                    with Horizontal(classes="btn-row"):
                        yield Button("All Flat", id="btn-disable-all", compact=True)
                        yield Button("Refresh", id="btn-refresh", compact=True)
        yield Footer()

    def _bands_table(self) -> DataTable[Text]:
        return cast("DataTable[Text]", self.query_one("#bands-table", DataTable))

    def on_mount(self) -> None:
        self.query_one("#adapter-card").border_title = "Adapter Info"
        self.query_one("#eu-card").border_title = "EU Volume Limit (0x17)"
        self.query_one("#actions-card").border_title = "EQ & Hardware"
        table = self._bands_table()
        table.add_columns("#", "State", "Type", "Freq (Hz)", "Gain (dB)", "Q")
        self._sync_all()
        table.focus()

    def _sync_all(self) -> None:
        slot = self.state.current
        panel = self.query_one("#eq-panel")
        hw_mode, hw_preset = self.session.info.eq_slots.get(slot.slot, (0, 0))
        hw_tag = (
            f"preset {hw_preset}" if hw_mode == 2 else EQ_MODE_NAMES.get(hw_mode, f"m{hw_mode}")
        )
        panel.border_title = f"Parametric EQ: {slot.slot} ({slot.stages} stages)"
        panel.border_subtitle = "MODIFIED *" if slot.dirty else f"HW: {hw_tag}"
        panel.set_class(slot.dirty, "modified")
        for sname in SLOT_ORDER:
            self.query_one(f"#slot-{sname}", Button).set_class(
                sname == self.state.active_slot, "active"
            )

        with self.prevent(Input.Changed, Checkbox.Changed):
            pre_in = self.query_one("#preamp-input", Input)
            if not pre_in.has_focus:
                pre_in.value = f"{slot.preamp_db:+.1f}"
            rate_in = self.query_one("#rate-input", Input)
            if not rate_in.has_focus:
                rate_in.value = f"{slot.dsp_rate:g}"
            self.query_one("#live-check", Checkbox).value = self.state.live_apply

        table = self._bands_table()
        with self.prevent(DataTable.RowHighlighted):
            table.clear()
            for idx, band in enumerate(slot.bands):
                table.add_row(*self._band_cells(idx, band), key=str(idx))
            if slot.bands:
                table.move_cursor(row=self.state.selected_index)
        self._sync_band_editor()
        self._sync_side_cards()
        self.query_one("#plot", FrequencyPlot).refresh()

    def _band_cells(self, idx: int, band: BandState) -> tuple[Text, ...]:
        dim = "" if band.enabled else "#94a3b8"
        st_txt = Text("ON", style="bold #4ade80") if band.enabled else Text("off", style="#64748b")
        if band.kind == "q30" and band.raw_words is not None:
            return (
                Text(str(idx + 1), style=dim or "bold #38bdf8"),
                st_txt,
                Text("Q30", style=dim or "bold #facc15"),
                Text(f"0x{band.raw_words[0] & 0xFFFFFFFF:08x}", style=dim),
                Text("raw", style=dim),
                Text("---", style=dim),
            )
        gain_str = f"{band.gain_db:+6.1f} dB" if band.kind in GAIN_TYPES else "    ---"
        gain_style = (
            "bold #f87171"
            if band.enabled and band.gain_db > 0.1
            else "bold #38bdf8"
            if band.enabled and band.gain_db < -0.1
            else dim
        )
        return (
            Text(str(idx + 1), style=dim or "bold #38bdf8"),
            st_txt,
            Text(band.kind.upper(), style=dim or "bold #f8fafc"),
            Text(f"{band.freq_hz:7.1f} Hz", style=dim or "#f8fafc"),
            Text(gain_str, style=gain_style),
            Text(f"{band.q:5.2f}", style=dim or "#e2e8f0"),
        )

    def _sync_band_editor(self) -> None:
        band = self.state.selected_band
        self.query_one("#band-idx", Label).update(f"#{self.state.selected_index + 1}")
        with self.prevent(Checkbox.Changed, Select.Changed, Input.Changed):
            self.query_one("#band-on", Checkbox).value = band.enabled
            if band.kind in FILTER_TYPES:
                cast("Select[str]", self.query_one("#band-type", Select)).value = band.kind
            is_raw, has_gain = band.kind == "q30", band.kind in GAIN_TYPES
            for wid, disabled, val in (
                ("#band-fc", is_raw, "raw" if is_raw else f"{band.freq_hz:g}"),
                (
                    "#band-gain",
                    is_raw or not has_gain,
                    f"{band.gain_db:+.1f}" if has_gain else "---",
                ),
                ("#band-q", is_raw, "raw" if is_raw else f"{band.q:g}"),
            ):
                inp = self.query_one(wid, Input)
                inp.disabled = disabled
                if not inp.has_focus:
                    inp.value = val

    def _sync_side_cards(self) -> None:
        info = self.session.info
        self.sub_title = f"{info.device_path}  FW {info.firmware}"
        bcd = f" ({info.tail_bcd >> 8:02x}.{info.tail_bcd & 0xFF:02x})" if info.tail_bcd else ""

        def slot_tag(name: str) -> str:
            m, pid = info.eq_slots.get(name, (0, 0))
            short = {0: "def", 1: "flt", 4: "cst"}.get(m, "?")
            return f"2(P{pid})" if m == 2 else f"{m}({short})"

        jack_style = "bold #4ade80" if info.jack_raw == 1 else "bold #facc15"
        self.query_one("#adapter-card", Static).update(
            f"HVCI: 0x{info.hvci_version:04x} | FW {info.firmware}\n"
            f"DFU:  {info.dfu_vid:04x}:{info.dfu_pid:04x}{bcd}\n"
            f"Jack: [{jack_style}]{info.jack_label}[/] (0x{info.jack_raw:02x})\n"
            f"iPHS: 0x{info.headset_id:08x}\n"
            f"48k:{slot_tag('48k')} 192:{slot_tag('192k')}\n"
            f"mic:{slot_tag('mic')} sl4:{slot_tag('slot4')}"
        )
        eu_style = (
            "bold #f87171"
            if info.session_eu is False
            else "bold #4ade80"
            if info.session_eu
            else "bold #facc15"
        )
        self.query_one("#eu-status", Static).update(
            f"Factory: [b]{info.factory_eu_label}[/b]\nSession: [{eu_style}]{info.session_eu_short}[/]"
        )

    def _after_dsp_edit(self) -> None:
        self._sync_all()
        if self.state.live_apply:
            self.action_apply_eq()

    def on_frequency_plot_band_selected(self, _event: FrequencyPlot.BandSelected) -> None:
        self._sync_all()

    def on_frequency_plot_band_changed(self, event: FrequencyPlot.BandChanged) -> None:
        self._sync_all()
        if not self.state.live_apply:
            return
        now = time.monotonic()
        if event.commit or now - self._last_live_push >= 0.1:
            self._last_live_push = now
            self.action_apply_eq()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if 0 <= event.cursor_row < self.state.current.stages:
            self.state.selected_index = event.cursor_row
            self._sync_band_editor()
            self.query_one("#plot", FrequencyPlot).refresh()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id == "band-on":
            if event.value == self.state.selected_band.enabled:
                return
            self.state.selected_band.enabled = event.value
            self.state.current.dirty = True
            self._after_dsp_edit()
        elif event.checkbox.id == "live-check":
            if event.value == self.state.live_apply:
                return
            self.state.live_apply = event.value
            self.notify(f"Live Apply {'ON' if event.value else 'OFF'}.")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "band-type" and isinstance(event.value, str):
            band = self.state.selected_band
            if event.value == band.kind:
                return
            band.kind, band.raw_words, band.enabled = event.value, None, True
            self.state.current.dirty = True
            self._after_dsp_edit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        raw, wid = event.value.strip(), event.input.id
        try:
            val = float(raw)
            if wid == "preamp-input":
                if not -36.0 <= val <= 18.0:
                    raise ValueError("Preamp must be in [-36, +18] dB")
                self.state.current.preamp_db = round(val, 2)
            elif wid == "rate-input":
                if not 8000.0 <= val <= 192000.0:
                    raise ValueError("DSP rate must be in [8000, 192000] Hz")
                self.state.current.dsp_rate = round(val, 1)
            elif wid == "band-fc":
                if not 5.0 <= val < self.state.current.dsp_rate / 2.0:
                    raise ValueError(f"Fc must be in [5, {self.state.current.dsp_rate / 2:g}) Hz")
                self.state.selected_band.freq_hz, self.state.selected_band.enabled = (
                    round(val, 2),
                    True,
                )
            elif wid == "band-gain":
                if not -36.0 <= val <= 24.0:
                    raise ValueError("Gain must be in [-36, +24] dB")
                self.state.selected_band.gain_db, self.state.selected_band.enabled = (
                    round(val, 2),
                    True,
                )
            elif wid == "band-q":
                if not 0.05 <= val <= 40.0:
                    raise ValueError("Q must be in [0.05, 40]")
                self.state.selected_band.q, self.state.selected_band.enabled = round(val, 3), True
            else:
                return
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            self._sync_all()
            return
        self.state.current.dirty = True
        self._after_dsp_edit()
        self._bands_table().focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("slot-"):
            self.state.select_slot(bid.removeprefix("slot-"))
            self._sync_all()
            return
        handlers: dict[str, Callable[[], object]] = {
            "btn-auto-pre": self.action_auto_preamp,
            "fc-dec": lambda: self.action_nudge("freq", -1),
            "fc-inc": lambda: self.action_nudge("freq", 1),
            "gain-dec": lambda: self.action_nudge("gain", -1),
            "gain-inc": lambda: self.action_nudge("gain", 1),
            "q-dec": lambda: self.action_nudge("q", -1),
            "q-inc": lambda: self.action_nudge("q", 1),
            "band-clr": self.action_clear_band,
            "btn-apply": self.action_apply_eq,
            "btn-flat": self.action_flat_slot,
            "btn-preset": self.action_rom_preset,
            "btn-load": self.action_load_apo,
            "btn-save": self.action_save_apo,
            "btn-disable-all": self.action_disable_all,
            "btn-refresh": self.action_refresh_hw,
            "btn-eu-on": lambda: self._apply_eu(True),
            "btn-eu-off": lambda: self.push_screen(
                EuModeModal(self.session.info, default_off=True), self._on_eu_modal
            ),
        }
        if fn := handlers.get(bid):
            fn()

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input):
            if event.key == "escape":
                self._bands_table().focus()
                event.stop()
            return
        if event.character and event.character in "1234567":
            idx = int(event.character) - 1
            if idx < self.state.current.stages:
                self.state.selected_index = idx
                self._sync_all()
                event.stop()

    def _apply_eu(self, eu_on: bool) -> None:
        try:
            self.session.set_eu_mode(eu_on)
            self._sync_side_cards()
            self.notify(
                f"EU mode set to {'ON (-6 dB)' if eu_on else 'OFF (+6 dB full gain)'}.",
                severity="information" if eu_on else "warning",
            )
        except (OSError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")

    def _on_eu_modal(self, choice: bool | None) -> None:
        if choice is not None:
            self._apply_eu(choice)

    def action_eu_modal(self) -> None:
        self.push_screen(EuModeModal(self.session.info), self._on_eu_modal)

    def action_apply_eq(self) -> None:
        slot = self.state.current
        try:
            peak = self.session.apply_peq(
                slot.slot, slot.active_specs(), preamp_db=slot.preamp_db, fs=slot.dsp_rate
            )
            slot.dirty = False
            self._sync_all()
            clip = " - CLIP! Press 'a' for Auto-Preamp" if peak > 0.3 else ""
            self.notify(
                f"Slot {slot.slot}: applied {len(slot.active_specs())}/{slot.stages} biquads @ {slot.dsp_rate:g} Hz (peak {peak:+.1f} dB){clip}.",
                severity="warning" if peak > 0.3 else "information",
            )
        except (OSError, RuntimeError, ValueError) as exc:
            self.notify(f"Apply failed: {exc}", severity="error")

    def action_flat_slot(self) -> None:
        try:
            self.session.set_flat(self.state.active_slot)
            self._sync_all()
            self.notify(f"Slot {self.state.active_slot}: Flat EQ (mode 1).")
        except (OSError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")

    def action_disable_all(self) -> None:
        try:
            self.session.disable_all_eq()
            self._sync_all()
            self.notify("All playback/mic slots set to Flat (DisableL06EQ).")
        except (OSError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")

    def action_rom_preset(self) -> None:
        slot = self.state.active_slot
        if not eq_dsp.SLOTS[slot][3]:
            self.notify(f"Slot {slot} does not support built-in 0x0A presets.", severity="error")
            return

        def _apply(pid: int | None) -> None:
            if pid is None:
                return
            try:
                self.session.apply_preset(slot, pid)
                self._sync_all()
                self.notify(f"Slot {slot}: activated ROM preset {pid} (mode 2).")
            except (OSError, RuntimeError, ValueError) as exc:
                self.notify(str(exc), severity="error")

        self.push_screen(PresetModal(slot, self.session.info.eq_slots.get(slot, (0, 0))[1]), _apply)

    def action_load_apo(self) -> None:
        def _load(raw: str | None) -> None:
            if not raw:
                return
            path = Path(os.path.expanduser(raw))
            try:
                cnt = self.state.load_apo_text(path.read_text(encoding="utf-8"), source=path.name)
                self.state.last_apo_path = raw
                self._after_dsp_edit()
                self.notify(f"Loaded {cnt} active filters from {path.name}.")
            except (OSError, ValueError) as exc:
                self.notify(f"Load failed: {exc}", severity="error")

        self.push_screen(
            PathModal("Load EqualizerAPO Preset (F3)", self.state.last_apo_path), _load
        )

    def action_save_apo(self) -> None:
        def _save(raw: str | None) -> None:
            if not raw:
                return
            path = Path(os.path.expanduser(raw))
            try:
                path.write_text(self.state.dump_apo_text(), encoding="utf-8")
                self.state.last_apo_path = raw
                self.notify(f"Saved EqualizerAPO preset to {path}.")
            except OSError as exc:
                self.notify(f"Save failed: {exc}", severity="error")

        self.push_screen(
            PathModal("Save EqualizerAPO Preset (F4)", self.state.last_apo_path), _save
        )

    def action_refresh_hw(self) -> None:
        try:
            self.session.refresh()
            self._sync_all()
            self.notify("Refreshed adapter status.")
        except (OSError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")

    def action_next_slot(self) -> None:
        self.state.cycle_slot()
        self._sync_all()

    def action_auto_preamp(self) -> None:
        rec = self.state.auto_preamp()
        self._after_dsp_edit()
        self.notify(f"Auto-Preamp set to {rec:+.1f} dB.")

    def action_toggle_live(self) -> None:
        self.state.live_apply = not self.state.live_apply
        self._sync_all()
        self.notify(f"Live Apply {'ON' if self.state.live_apply else 'OFF'}.")

    def action_toggle_band(self) -> None:
        self.state.toggle_band()
        self._after_dsp_edit()

    def action_cycle_type(self) -> None:
        self.state.cycle_band_type()
        self._after_dsp_edit()

    def action_nudge(self, field_name: str, direction: int) -> None:
        if self.state.nudge_band(field_name, direction):
            self._after_dsp_edit()

    def action_clear_band(self) -> None:
        self.state.clear_band()
        self._after_dsp_edit()

    def action_help(self) -> None:
        self.push_screen(HelpModal())


def run_tui(
    proto: HidProtocol,
    fd: int,
    device_path: Path | str,
    seconds: float = 2.0,
    *,
    initial_slot: str = "48k",
    initial_rate: float = eq_dsp.DEFAULT_DSP_RATE,
) -> None:
    """Connect to the opened adapter FD and launch the Textual TUI."""
    session = AdapterSession(proto, fd, str(device_path), seconds=seconds)
    session.refresh(initial=True)
    state = TuiState(session.info)
    for slot_state in state.slots.values():
        slot_state.dsp_rate = initial_rate
    if initial_slot in state.slots:
        state.select_slot(initial_slot)
    CS46L06App(session, state).run()
