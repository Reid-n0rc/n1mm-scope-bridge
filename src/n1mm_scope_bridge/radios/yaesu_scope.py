# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Reid Crowe, N0RC
# SPDX-FileCopyrightText: 2017-2026 Elliott H. Liggett (W6EL) and Phil Taylor (M0VSE)
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with
# this program. If not, see <https://www.gnu.org/licenses/>.
#
# Portions derived from wfview (https://gitlab.com/eliggett/wfview):
#   wfview is copyright 2017-2026 Elliott H. Liggett (W6EL) and Phil Taylor
#   (M0VSE). All rights reserved. wfview source code is licensed via the GNU
#   GPLv3.
#   src/radio/yaesucommander.cpp:
#   Copyright 2017-2024 Elliott H. Liggett W6EL and Phil E. Taylor M0VSE
#
# Modified by Reid Crowe, N0RC, 2026-10-01: ported from C++/Qt to Python.
#   Frame layout from include/packettypes.h (yaesu_scope_data) and the sync
#   pattern from src/ft4222handler.cpp, re-expressed as offset constants.
#   Status decoding from yaesuCommander::haveScopeData() rewritten as a pure
#   function: adds validation (length, sync, BCD, span index, negative edge),
#   raises FrameError instead of continuing, and does not update radio state.
# Modified by Reid Crowe, N0RC, 2026-12-12: ported FT-710 scope improvements
#   from wfview PR #208/#215 (src/radio/yaesustatusblock.cpp,
#   include/yaesustatusblock.h, src/radio/yaesucommander.cpp): first-bin spike
#   replacement, Cursor/Fixed window edges from byte 144, byte 17/52 mode
#   cross-check (including mode 0x0B Fixed Expand), two-frame confirmation
#   with 2 s gap reset, and TX window hold while byte 22 bit 7 is set (#295).
"""Parser for Yaesu scope frames read through the radio's FT4222 SPI bridge.

Derived from wfview; see the header above and THIRD_PARTY.md.
Frame layout and open questions: docs/protocol-yaesu-ft4222.md.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from n1mm_scope_bridge.radios.base import (
    FrameError,
    ModeFamily,
    ParsedFrame,
    RadioProfile,
    ScopeStatus,
    SpanUnavailable,
)
from n1mm_scope_bridge.spectrum import SpectrumFrame

FRAME_SIZE = 4096
SYNC = b"\xff\x01\xee\x01"
BINS = 850

# Offsets into the frame (yaesu_scope_data union).
WF1 = 0
WF2 = 850
DATA = 2900
DATA_LEN = 150

# Offsets into the 150-byte status block (haveScopeData / yaesustatusblock.cpp).
STATUS_SCOPE_MODE = 17
STATUS_TX = 22  # bit 7: transmitting (verified in wfview #215)
TX_MASK = 0x80
STATUS_SPAN = 32
STATUS_MODE_FAMILY = 52  # verified on an FT-710 (#111): 00 center, 01 cursor, 02 fixed
STATUS_VFO_A = 64
STATUS_VFO_B = 89
STATUS_S_METER = 110
STATUS_VFO_A_BIN = 132  # VFO-A, big-endian binary Hz (verified #111)
STATUS_SCOPE_START = 144  # scope display low edge Hz, BE, in Cursor and Fixed (wfview #215)
# Byte 32 (verified on an FT-710, #111): low nibble = span index in every mode;
# high nibble = 0x40 in Cursor mode, 0x80 in Fixed mode.
SPAN_INDEX_MASK = 0x0F
LAST_SCOPE_MODE = 0x0B  # 0x00..0x0B, including Fixed (Expand) = 0x0B (wfview #215)
WINDOW_RESET_GAP_S = 2.0  # wfview scopeFramesStoppedMs = 2000
BCD_LEN = 5

_WINDOW_MODES: tuple[ModeFamily, ...] = ("center", "cursor", "fixed")

# wfview inverts every spectrum byte (`~b`) so that larger means stronger.
_INVERT = bytes(range(255, -1, -1))


@dataclass(frozen=True)
class YaesuScopeStatus(ScopeStatus):
    vfo_b_hz: int
    s_meter: int
    scope_mode_code: str
    raw_mode_family: int
    """Status byte 52, kept so hardware validation (#5) can compare it."""
    transmitting: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class YaesuScopeWindow:
    """Scope display window carried in one frame's status block.

    Derived from wfview's ``yaesuScopeWindow`` (include/yaesustatusblock.h).
    """

    mode: ModeFamily = "unknown"
    span_index: int = 0
    start_hz: int = 0


def is_valid_frame(raw: bytes) -> bool:
    """True if ``raw`` is a whole frame that ends with the sync pattern."""
    return len(raw) == FRAME_SIZE and raw.endswith(SYNC)


def is_transmitting(status: bytes) -> bool:
    """True while the radio reports itself transmitting (status byte 22 bit 7)."""
    return len(status) > STATUS_TX and bool(status[STATUS_TX] & TX_MASK)


def decode_bcd(data: bytes) -> int:
    """Decode packed BCD, most significant digit first (``00 14 07 40 00`` -> 14074000)."""
    value = 0
    for byte in data:
        hi, lo = byte >> 4, byte & 0x0F
        if hi > 9 or lo > 9:
            raise FrameError(f"invalid BCD byte 0x{byte:02X}")
        value = value * 100 + hi * 10 + lo
    return value


def scope_mode_code(byte: int) -> str:
    """wfview's mode code: the first hex digit of status byte 17 (0x05 -> "5", 0x40 -> "4")."""
    return f"{byte:X}"[0]


def mode_family(name: str | None) -> ModeFamily:
    if name is None:
        return "unknown"
    lowered = name.lower()
    for family in ("center", "cursor", "fixed"):
        if family in lowered:
            return family
    return "unknown"


def scope_mode_window_family(scope_mode: int) -> ModeFamily:
    """Window family for an FT-710 scope-mode byte (0x00..0x0B), or ``"unknown"``.

    Derived from wfview's ``yaesuScopeModeWindowMode()`` (extended to 0x0B,
    Fixed (Expand), from live FT-710 testing on wfview #215):
    0x00..0x02 3DSS Center/Cursor/Fixed; 0x03..0x05 Center;
    0x06..0x08 Cursor; 0x09..0x0B Fixed.
    """
    if 0 <= scope_mode <= 2:
        return _WINDOW_MODES[scope_mode]
    if 3 <= scope_mode <= LAST_SCOPE_MODE:
        return _WINDOW_MODES[(scope_mode - 3) // 3]
    return "unknown"


def raw_mode_family_to_mode(value: int) -> ModeFamily:
    """Decode status byte 52 (0 = center, 1 = cursor, 2 = fixed)."""
    return _WINDOW_MODES[value] if 0 <= value < len(_WINDOW_MODES) else "unknown"


def extract_scope_window(status: bytes) -> YaesuScopeWindow:
    """Extract the display window from one frame's status block.

    Derived from wfview's ``yaesuScopeWindowValues()``. Returns an unknown
    window when the block is short or when status byte 52 disagrees with the
    scope mode in byte 17.
    """
    if len(status) < STATUS_SCOPE_START + 4:
        return YaesuScopeWindow()
    mode = raw_mode_family_to_mode(status[STATUS_MODE_FAMILY])
    if mode == "unknown" or mode != scope_mode_window_family(status[STATUS_SCOPE_MODE]):
        return YaesuScopeWindow()
    span_index = status[STATUS_SPAN] & SPAN_INDEX_MASK
    start_hz = int.from_bytes(status[STATUS_SCOPE_START : STATUS_SCOPE_START + 4], "big")
    return YaesuScopeWindow(mode=mode, span_index=span_index, start_hz=start_hz)


def scope_window_edges(window: YaesuScopeWindow, span_hz: int) -> tuple[int, int] | None:
    """Display ``(low_hz, high_hz)`` for a Cursor or Fixed window, or ``None``.

    Derived from wfview's ``yaesuScopeWindowEdges()``. Returns ``None`` in
    Center mode (where byte 144 is not the display edge), when the window is
    unknown, or when start or span is zero.
    """
    if window.mode not in ("cursor", "fixed") or window.start_hz <= 0 or span_hz <= 0:
        return None
    return (window.start_hz, window.start_hz + span_hz)


class YaesuScopeWindowConfirm:
    """Confirm a scope window only once two consecutive frames agree on it.

    Derived from wfview's ``YaesuScopeWindowConfirm``. The FT-710 rewrites its
    status block while sending SPI frames, so a single frame can mix two
    refreshes. Until two consecutive frames agree, the previously confirmed
    window is kept (unknown at first).
    """

    def __init__(self) -> None:
        self._previous = YaesuScopeWindow()
        self._confirmed = YaesuScopeWindow()
        self._have_previous = False

    @property
    def window(self) -> YaesuScopeWindow:
        return self._confirmed

    def update(self, window: YaesuScopeWindow) -> bool:
        """Feed one frame's window; returns True when the confirmed window changed."""
        agrees = self._have_previous and window == self._previous
        self._previous = window
        self._have_previous = True
        if not agrees or window == self._confirmed:
            return False
        self._confirmed = window
        return True

    def reset(self) -> None:
        self._previous = YaesuScopeWindow()
        self._confirmed = YaesuScopeWindow()
        self._have_previous = False


def _centered_edges(vfo_hz: int, span_hz: int) -> tuple[int, int]:
    half = span_hz // 2
    low, high = vfo_hz - half, vfo_hz + (span_hz - half)
    if low < 0:
        raise FrameError(f"VFO-A {vfo_hz} Hz minus half the {span_hz} Hz span is below 0 Hz")
    return low, high


def parse_frame(
    raw: bytes, profile: RadioProfile, *, span_fallback_hz: int | None = None
) -> ParsedFrame:
    """Parse one FT4222 scope frame into a spectrum line and scope status.

    Verified on a real FT-710 (#111, wfview #208/#215):
    - Bin 0 is not spectrum (it reads ~2x the noise floor), so it is replaced
      with bin 1's value.
    - Byte 32's low nibble is the span index in every mode (its high nibble
      flags Cursor/Fixed).
    - Byte 144 (u32 BE Hz) is the display's low edge in both Cursor and Fixed
      modes when byte 52 agrees with byte 17 (0x00..0x0B) and ``start_hz > 0``.
    - In Center mode (or when the window bytes disagree/are zero), edges are
      VFO-A +/- span/2; ``status.edges_verified`` reports whether the edges
      are exact.
    - ``span_fallback_hz`` (from ``FrameDecoder``) covers an out-of-range span
      index outside Center mode; without one ``SpanUnavailable`` is raised.
    """
    if len(raw) != profile.frame_size:
        raise FrameError(f"frame is {len(raw)} bytes, expected {profile.frame_size}")
    if not raw.endswith(SYNC):
        raise FrameError("frame does not end with the FT4222 sync pattern")

    status = raw[DATA : DATA + DATA_LEN]
    code = scope_mode_code(status[STATUS_SCOPE_MODE])
    name = profile.scope_mode_name(code)
    family = mode_family(name)
    span_index = status[STATUS_SPAN] & SPAN_INDEX_MASK
    if span_index < len(profile.spans_hz):
        span_hz = profile.spans_hz[span_index]
    elif family != "center" and span_fallback_hz:
        span_hz = span_fallback_hz
    elif family != "center":
        raise SpanUnavailable(
            f"The scope is in {name or 'an unknown'} mode, where the radio doesn't report the "
            "span. Set the radio's scope to Center mode."
        )
    else:
        raise FrameError(
            f"span index {status[STATUS_SPAN]} is outside 0..{len(profile.spans_hz) - 1}"
        )
    vfo_a = decode_bcd(status[STATUS_VFO_A : STATUS_VFO_A + BCD_LEN])
    vfo_b = decode_bcd(status[STATUS_VFO_B : STATUS_VFO_B + BCD_LEN])

    window = extract_scope_window(status)
    edges = scope_window_edges(window, span_hz)
    if edges is not None:
        low, high = edges
        verified = True
    else:
        low, high = _centered_edges(vfo_a, span_hz)
        verified = window.mode == "center"

    inverted = raw[WF1 : WF1 + profile.bins].translate(_INVERT)
    # On the FT-710 the first point is not spectrum (wfview commit 28e12d5b).
    levels = (inverted[1], *inverted[1:]) if len(inverted) > 1 else tuple(inverted)

    return ParsedFrame(
        spectrum=SpectrumFrame(
            low_hz=low, high_hz=high, levels=levels, max_level=profile.max_level
        ),
        status=YaesuScopeStatus(
            vfo_hz=vfo_a,
            span_hz=span_hz,
            mode_family=family,
            mode_name=name or f"unknown ({code})",
            vfo_b_hz=vfo_b,
            s_meter=status[STATUS_S_METER],
            scope_mode_code=code,
            raw_mode_family=status[STATUS_MODE_FAMILY],
            verified_edges=verified,
            transmitting=is_transmitting(status),
        ),
    )


class YaesuFrameDecoder:
    """Stateful stream decoder for FT-710 frames (one per pipeline).

    Applies wfview's two-frame scope-window confirmation and 2 s frame-gap
    reset (PR #215), plus the TX guard that holds the last confirmed window
    while the radio is keyed (byte 22 bit 7), since the FT-710 zeroes the
    window-mode bytes during transmission.
    """

    def __init__(
        self,
        profile: RadioProfile,
        clock: Callable[[], float] = time.monotonic,
        *,
        gap_reset_s: float = WINDOW_RESET_GAP_S,
    ) -> None:
        self.profile = profile
        self._clock = clock
        self._gap_reset_s = gap_reset_s
        self.last_span_hz: int | None = None
        self.window_confirm = YaesuScopeWindowConfirm()
        self._last_frame_time: float | None = None
        self._confirmed_mode_name: str | None = None

    def __call__(self, raw: bytes) -> ParsedFrame:
        parsed = parse_frame(raw, self.profile, span_fallback_hz=self.last_span_hz)
        status_bytes = raw[DATA : DATA + DATA_LEN]
        now = self._clock()
        if self._last_frame_time is not None and now - self._last_frame_time > self._gap_reset_s:
            self.window_confirm.reset()
            self._confirmed_mode_name = None
        self._last_frame_time = now

        tx = is_transmitting(status_bytes)
        frame_window = extract_scope_window(status_bytes)
        if not tx:
            self.window_confirm.update(frame_window)
            if (
                self.window_confirm.window.mode == frame_window.mode
                and frame_window.mode != "unknown"
            ):
                self._confirmed_mode_name = parsed.status.mode_name
            if parsed.status.mode_family == "center":
                self.last_span_hz = parsed.status.span_hz

        confirmed = self.window_confirm.window
        spec = parsed.spectrum
        status = parsed.status
        assert isinstance(status, YaesuScopeStatus)

        if confirmed.mode in ("cursor", "fixed"):
            confirmed_span = (
                self.profile.spans_hz[confirmed.span_index]
                if confirmed.span_index < len(self.profile.spans_hz)
                else 0
            )
            edges = scope_window_edges(confirmed, confirmed_span)
            if edges is not None:
                low, high = edges
                new_status = replace(
                    status,
                    span_hz=confirmed_span,
                    mode_family=confirmed.mode if tx else status.mode_family,
                    mode_name=(
                        self._confirmed_mode_name or status.mode_name if tx else status.mode_name
                    ),
                    verified_edges=True,
                )
                return ParsedFrame(
                    spectrum=SpectrumFrame(low, high, spec.levels, spec.max_level),
                    status=new_status,
                )
            low, high = _centered_edges(status.vfo_hz, status.span_hz)
            return ParsedFrame(
                spectrum=SpectrumFrame(low, high, spec.levels, spec.max_level),
                status=replace(status, verified_edges=False),
            )

        low, high = _centered_edges(status.vfo_hz, status.span_hz)
        verified = confirmed.mode == "center" or (not tx and frame_window.mode == "center")
        return ParsedFrame(
            spectrum=SpectrumFrame(low, high, spec.levels, spec.max_level),
            status=replace(status, verified_edges=verified),
        )
