# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Reid Crowe, N0RC
from __future__ import annotations

import pytest
from frames import bcd, make_ft4222_frame

from n1mm_scope_bridge.radios import yaesu_scope as ys
from n1mm_scope_bridge.radios.base import FrameDecoder, FrameError, SpanUnavailable
from n1mm_scope_bridge.radios.ft710 import FT710


def test_layout_constants_match_wfview_union() -> None:
    # wf1, wf2, audio1fft, audio1scope, audio2fft, audio2scope, data, unused, sync
    sizes = [850, 850, 200, 400, 200, 400, 150, 1042, 4]
    assert sum(sizes) == ys.FRAME_SIZE
    assert sum(sizes[:6]) == ys.DATA
    assert ys.WF2 == 850


def test_parse_center_mode_frame() -> None:
    parsed = ys.parse_frame(make_ft4222_frame(), FT710)
    spec, status = parsed.spectrum, parsed.status
    assert (spec.low_hz, spec.high_hz) == (14_024_000, 14_124_000)
    assert len(spec.levels) == 850
    # Bin 0 is replaced by bin 1 (first-point spike suppression, wfview #208/#215).
    assert spec.levels[:3] == (1, 1, 2)
    assert spec.levels[255] == 255
    assert spec.max_level == 255
    assert status.vfo_hz == 14_074_000
    assert status.span_hz == 100_000
    assert status.mode_family == "center"
    assert status.mode_name == "Center (Normal)"
    assert status.edges_verified is True
    assert isinstance(status, ys.YaesuScopeStatus)
    assert status.vfo_b_hz == 7_074_000
    assert status.s_meter == 42
    assert status.scope_mode_code == "4"
    assert status.raw_mode_family == 0


def test_profile_parse_delegates() -> None:
    frame = make_ft4222_frame()
    assert FT710.parse(frame) == ys.parse_frame(frame, FT710)


def test_levels_are_inverted_and_first_bin_replaced() -> None:
    shown = bytes([200, 42, 128] + [7] * 847)
    parsed = ys.parse_frame(make_ft4222_frame(levels=shown), FT710)
    assert parsed.spectrum.levels[0] == 42
    assert parsed.spectrum.levels[1:] == tuple(shown[1:])


def test_single_bin_profile_keeps_only_bin() -> None:
    profile = FT710.__class__(**{**FT710.__dict__, "bins": 1})
    parsed = ys.parse_frame(make_ft4222_frame(levels=bytes([99] + [0] * 849)), profile)
    assert parsed.spectrum.levels == (99,)


@pytest.mark.parametrize(("index", "span"), list(enumerate(FT710.spans_hz)))
def test_every_span(index: int, span: int) -> None:
    parsed = ys.parse_frame(make_ft4222_frame(span_index=index), FT710)
    assert parsed.spectrum.span_hz == span
    assert parsed.spectrum.low_hz == 14_074_000 - span // 2


def test_odd_span_keeps_full_width() -> None:
    profile = FT710.__class__(**{**FT710.__dict__, "spans_hz": (1_001,)})
    parsed = ys.parse_frame(make_ft4222_frame(span_index=0), profile)
    assert parsed.spectrum.span_hz == 1_001


@pytest.mark.parametrize(
    ("byte", "code", "family", "raw_fam", "start_hz", "expected_verified"),
    [
        (0x00, "0", "center", 0, 0, True),
        (0x01, "1", "cursor", 1, 14_000_000, True),
        (0x02, "2", "fixed", 2, 14_000_000, True),
        (0x05, "5", "center", 0, 0, True),
        (0x07, "7", "cursor", 1, 14_000_000, True),
        (0x0A, "A", "fixed", 2, 14_000_000, True),
        (0x0B, "B", "fixed", 2, 7_000_000, True),
        (0x40, "4", "center", 0, 0, False),
        (0x9F, "9", "fixed", 2, 14_000_000, False),
    ],
)
def test_scope_mode_decoding(
    byte: int, code: str, family: str, raw_fam: int, start_hz: int, expected_verified: bool
) -> None:
    raw = make_ft4222_frame(scope_mode=byte, mode_family=raw_fam, scope_start_hz=start_hz)
    status = ys.parse_frame(raw, FT710).status
    assert status.mode_family == family
    assert status.edges_verified is expected_verified
    assert isinstance(status, ys.YaesuScopeStatus)
    assert status.scope_mode_code == code


def test_unknown_scope_mode() -> None:
    status = ys.parse_frame(make_ft4222_frame(scope_mode=0x0F), FT710).status
    assert status.mode_family == "unknown"
    assert status.mode_name == "unknown (F)"
    assert status.edges_verified is False


def test_mode_family_without_keyword() -> None:
    assert ys.mode_family("Waterfall only") == "unknown"
    assert ys.mode_family(None) == "unknown"


@pytest.mark.parametrize(
    ("data", "value"),
    [
        (bytes.fromhex("0014074000"), 14_074_000),
        (bytes.fromhex("0000000000"), 0),
        (bytes.fromhex("9999999999"), 9_999_999_999),
        (b"", 0),
    ],
)
def test_decode_bcd(data: bytes, value: int) -> None:
    assert ys.decode_bcd(data) == value


@pytest.mark.parametrize("bad", ["001A074000", "00F0000000"])
def test_decode_bcd_rejects_invalid_nibbles(bad: str) -> None:
    with pytest.raises(FrameError, match="BCD"):
        ys.decode_bcd(bytes.fromhex(bad))


def test_bcd_helper_round_trip() -> None:
    assert ys.decode_bcd(bcd(50_313_000)) == 50_313_000
    with pytest.raises(ValueError, match="too large"):
        bcd(10**10)


def test_is_valid_frame() -> None:
    assert ys.is_valid_frame(make_ft4222_frame())
    assert not ys.is_valid_frame(make_ft4222_frame(sync=b"\x00\x00\x00\x00"))
    assert not ys.is_valid_frame(make_ft4222_frame()[:-1])


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"", "0 bytes"),
        (make_ft4222_frame()[:4095], "4095 bytes"),
        (make_ft4222_frame() + b"\x00", "4097 bytes"),
        (make_ft4222_frame(sync=b"\xff\x01\xee\x00"), "sync"),
        (make_ft4222_frame(span_index=10), "span index 10"),
        (make_ft4222_frame(span_index=255), "span index 255"),
        (make_ft4222_frame(vfo_a_hz=400_000, span_index=9), "below 0 Hz"),
    ],
)
def test_invalid_frames(raw: bytes, message: str) -> None:
    with pytest.raises(FrameError, match=message):
        ys.parse_frame(raw, FT710)


def test_invalid_vfo_bcd_raises_frame_error() -> None:
    raw = bytearray(make_ft4222_frame())
    raw[ys.DATA + ys.STATUS_VFO_A] = 0xAB
    with pytest.raises(FrameError, match="BCD"):
        ys.parse_frame(bytes(raw), FT710)


def test_low_edge_exactly_zero_is_allowed() -> None:
    parsed = ys.parse_frame(make_ft4222_frame(vfo_a_hz=500, span_index=0), FT710)
    assert parsed.spectrum.low_hz == 0


# --- verified on a real FT-710 (#111) ------------------------------------------------


def _with(frame: bytes, offset: int, value: bytes) -> bytes:
    buf = bytearray(frame)
    buf[ys.DATA + offset : ys.DATA + offset + len(value)] = value
    return bytes(buf)


@pytest.mark.parametrize(("byte32", "mode"), [(0x44, 0x07), (0x84, 0x0A), (0x04, 0x04)])
def test_span_index_is_low_nibble_in_every_mode(byte32: int, mode: int) -> None:
    raw = _with(make_ft4222_frame(scope_mode=mode), ys.STATUS_SPAN, bytes([byte32]))
    assert FT710.parse(raw).status.span_hz == 20_000


def test_fixed_mode_edges_use_reported_start_frequency() -> None:
    raw = make_ft4222_frame(
        vfo_a_hz=7_074_000, scope_mode=0x0A, mode_family=2, scope_start_hz=7_000_000
    )
    raw = _with(raw, ys.STATUS_SPAN, bytes([0x84]))
    parsed = FT710.parse(raw)
    assert (parsed.spectrum.low_hz, parsed.spectrum.high_hz) == (7_000_000, 7_020_000)
    assert parsed.status.edges_verified is True


def test_fixed_expand_0x0b_uses_reported_start_frequency() -> None:
    raw = make_ft4222_frame(
        vfo_a_hz=7_030_000, scope_mode=0x0B, mode_family=2, scope_start_hz=7_000_000
    )
    raw = _with(raw, ys.STATUS_SPAN, bytes([0x84]))
    parsed = FT710.parse(raw)
    assert parsed.status.mode_name == "Fixed (Expand)"
    assert parsed.status.mode_family == "fixed"
    assert (parsed.spectrum.low_hz, parsed.spectrum.high_hz) == (7_000_000, 7_020_000)
    assert parsed.status.edges_verified is True


def test_cursor_mode_edges_use_reported_start_frequency() -> None:
    raw = make_ft4222_frame(
        vfo_a_hz=14_030_000, scope_mode=0x07, mode_family=1, scope_start_hz=14_008_940
    )
    raw = _with(raw, ys.STATUS_SPAN, b"\x46")
    parsed = FT710.parse(raw)
    assert (parsed.spectrum.low_hz, parsed.spectrum.high_hz) == (14_008_940, 14_108_940)
    assert parsed.status.edges_verified is True


def test_cursor_mode_falls_back_when_start_zero_or_mode_bytes_disagree() -> None:
    # start_hz == 0 falls back to VFO-centred with unverified edges.
    zero_start = _with(
        make_ft4222_frame(vfo_a_hz=7_074_000, scope_mode=0x07, mode_family=1, scope_start_hz=0),
        ys.STATUS_SPAN,
        b"\x44",
    )
    parsed = FT710.parse(zero_start)
    assert (parsed.spectrum.low_hz, parsed.spectrum.high_hz) == (7_064_000, 7_084_000)
    assert parsed.status.edges_verified is False

    # Byte 52 disagreeing with byte 17 also falls back.
    mismatch = _with(
        make_ft4222_frame(
            vfo_a_hz=7_074_000, scope_mode=0x07, mode_family=2, scope_start_hz=7_000_000
        ),
        ys.STATUS_SPAN,
        b"\x44",
    )
    parsed_mm = FT710.parse(mismatch)
    assert (parsed_mm.spectrum.low_hz, parsed_mm.spectrum.high_hz) == (7_064_000, 7_084_000)
    assert parsed_mm.status.edges_verified is False


def test_out_of_range_span_outside_center_needs_a_fallback() -> None:
    raw = _with(make_ft4222_frame(scope_mode=0x07), ys.STATUS_SPAN, b"\x4c")
    with pytest.raises(SpanUnavailable, match="Center mode"):
        FT710.parse(raw)
    parsed = ys.parse_frame(raw, FT710, span_fallback_hz=50_000)
    assert parsed.status.span_hz == 50_000


def test_frame_decoder_remembers_last_center_span() -> None:
    decoder = FrameDecoder(FT710)
    with pytest.raises(SpanUnavailable):
        decoder(_with(make_ft4222_frame(scope_mode=0x07), ys.STATUS_SPAN, b"\x4c"))
    assert decoder(make_ft4222_frame(span_index=5)).status.span_hz == 50_000
    assert decoder.last_span_hz == 50_000
    cursor = _with(make_ft4222_frame(scope_mode=0x07), ys.STATUS_SPAN, b"\x4c")
    assert decoder(cursor).status.span_hz == 50_000


# --- wfview PR #208/#215 captures, window confirmation, gap reset, and TX hold --------

# Status blocks (150 bytes, SPI offsets 2900-3049) from live FT-710 captures in wfview PR #215.
_CURSOR_14030 = bytes.fromhex(
    "000000000000000000000000000000000007100000c000088800050481140000460901f400000000801e002f00fa00000046"
    "500001030507090aff12030164f4001403000020202020202020202020202000000000030100f70018082000202020202020"
    "202020202020000000000b0800000000000000800018000000000000380005dc00d614b000d614b000d614b000d5c26c0000"
)
_CURSOR_14120 = bytes.fromhex(
    "000000000000000000000000000000000007100000c000088800050481140000460901f400000000801e002f00fa00000046"
    "500001030507090aff12030164f4001412000020202020202020202020202000000000030100f70018082000202020202020"
    "20202020202000000000030800000000000000800018000000000000380005dc00d7744000d7744000d7744000d5eda00000"
)
_FIXED_14205 = bytes.fromhex(
    "00000000000000000000000000000000000a100000c00008e800050481140000880901f400000000801e002f00fa00000046"
    "500002030507090aff12030164f4001420500020202020202020202020202000000000030100f70018082000202020202020"
    "20202020202000000000060800000000000000800018000000000000380005dc00d8c04800d8c04800d8c04800d59f800000"
)
_CENTER_14205 = bytes.fromhex(
    "000000000000000000000000000000000004100000c00008e800050481140000060901f400000000801e002f00fa00000046"
    "500000030507090aff12030164f4001420500020202020202020202020202000000000030100f70018082000202020202020"
    "20202020202000000000010800000000000000800018000000000000380005dc00d8c04800d8c04800d8c04800d739a80000"
)


def _frame_from_status(status: bytes) -> bytes:
    buf = bytearray(make_ft4222_frame())
    buf[ys.DATA : ys.DATA + ys.DATA_LEN] = status
    return bytes(buf)


def test_real_ft710_captures_from_wfview_pr215() -> None:
    cur1 = FT710.parse(_frame_from_status(_CURSOR_14030))
    assert (cur1.spectrum.low_hz, cur1.spectrum.high_hz) == (14_008_940, 14_108_940)
    assert cur1.status.vfo_hz == 14_030_000
    assert cur1.status.edges_verified is True

    cur2 = FT710.parse(_frame_from_status(_CURSOR_14120))
    assert (cur2.spectrum.low_hz, cur2.spectrum.high_hz) == (14_020_000, 14_120_000)
    assert cur2.status.vfo_hz == 14_120_000
    assert cur2.status.edges_verified is True

    fix = FT710.parse(_frame_from_status(_FIXED_14205))
    assert (fix.spectrum.low_hz, fix.spectrum.high_hz) == (14_000_000, 14_500_000)
    assert fix.status.vfo_hz == 14_205_000
    assert fix.status.edges_verified is True

    # In Center mode byte 144 holds VFO - span (14.105 MHz), which must be ignored.
    ctr = FT710.parse(_frame_from_status(_CENTER_14205))
    assert (ctr.spectrum.low_hz, ctr.spectrum.high_hz) == (14_155_000, 14_255_000)
    assert ctr.status.edges_verified is True


def test_scope_mode_window_family_table() -> None:
    expected = [
        "center",
        "cursor",
        "fixed",
        "center",
        "center",
        "center",
        "cursor",
        "cursor",
        "cursor",
        "fixed",
        "fixed",
        "fixed",
    ]
    for code, fam in enumerate(expected):
        assert ys.scope_mode_window_family(code) == fam
    assert ys.scope_mode_window_family(0x0C) == "unknown"
    assert ys.scope_mode_window_family(-1) == "unknown"
    assert ys.extract_scope_window(b"\x00" * 147).mode == "unknown"
    assert ys.scope_window_edges(ys.YaesuScopeWindow("cursor", 6, 14_000_000), 0) is None
    assert ys.scope_window_edges(ys.YaesuScopeWindow("center", 6, 14_000_000), 100_000) is None


def test_window_confirmer_requires_two_agreeing_frames_and_rejects_torn() -> None:
    before = _frame_from_status(_CURSOR_14030)
    after = _frame_from_status(_CURSOR_14120)
    torn = bytearray(before)
    torn[ys.DATA + ys.STATUS_SCOPE_START + 1] ^= 0xFF  # corrupt one byte of start_hz

    now = [0.0]
    decoder = FrameDecoder(FT710, clock=lambda: now[0])

    # Frame 1: unconfirmed yet -> VFO-centred fallback, edges_verified=False.
    first = decoder(before)
    assert (first.spectrum.low_hz, first.spectrum.high_hz) == (13_980_000, 14_080_000)
    assert first.status.edges_verified is False

    # Frame 2: agrees with frame 1 -> Cursor window confirmed!
    now[0] += 0.09
    second = decoder(before)
    assert (second.spectrum.low_hz, second.spectrum.high_hz) == (14_008_940, 14_108_940)
    assert second.status.edges_verified is True

    # Torn frame: disagrees -> ignored, previous confirmed window kept.
    now[0] += 0.09
    third = decoder(bytes(torn))
    assert (third.spectrum.low_hz, third.spectrum.high_hz) == (14_008_940, 14_108_940)
    assert third.status.edges_verified is True

    # Cursor jumps: first frame keeps old window, second frame adopts new window.
    now[0] += 0.09
    jump1 = decoder(after)
    assert (jump1.spectrum.low_hz, jump1.spectrum.high_hz) == (14_008_940, 14_108_940)
    now[0] += 0.09
    jump2 = decoder(after)
    assert (jump2.spectrum.low_hz, jump2.spectrum.high_hz) == (14_020_000, 14_120_000)
    assert jump2.status.edges_verified is True


def test_window_confirmer_resets_after_frame_gap() -> None:
    fixed = _frame_from_status(_FIXED_14205)
    now = [10.0]
    decoder = FrameDecoder(FT710, clock=lambda: now[0])
    decoder(fixed)
    now[0] += 0.09
    assert decoder(fixed).spectrum.low_hz == 14_000_000

    # Gap > 2.0 s: resets confirmation so first frame after gap doesn't confirm on its own.
    now[0] += 2.5
    after_gap = decoder(fixed)
    assert after_gap.status.edges_verified is False
    now[0] += 0.09
    confirmed = decoder(fixed)
    assert (confirmed.spectrum.low_hz, confirmed.spectrum.high_hz) == (14_000_000, 14_500_000)
    assert confirmed.status.edges_verified is True


def test_tx_guard_holds_confirmed_fixed_window_while_transmitting() -> None:
    fixed = make_ft4222_frame(
        vfo_a_hz=28_100_000,
        span_index=0x89,
        scope_mode=0x0B,
        mode_family=2,
        scope_start_hz=28_000_000,
    )
    # On TX, the FT-710 sets byte 22 bit 7, zeroes byte 52, and reports Center in byte 17.
    tx_frame = make_ft4222_frame(
        vfo_a_hz=28_100_000,
        span_index=0x89,
        scope_mode=0x04,
        mode_family=0,
        scope_start_hz=28_000_000,
        tx=True,
    )
    now = [0.0]
    decoder = FrameDecoder(FT710, clock=lambda: now[0])
    decoder(fixed)
    now[0] += 0.09
    pre_tx = decoder(fixed)
    assert (pre_tx.spectrum.low_hz, pre_tx.spectrum.high_hz) == (28_000_000, 29_000_000)
    assert pre_tx.status.mode_name == "Fixed (Expand)"

    # Multiple consecutive TX frames must NOT drop the confirmed Fixed window.
    for _ in range(3):
        now[0] += 0.09
        during_tx = decoder(tx_frame)
        assert (during_tx.spectrum.low_hz, during_tx.spectrum.high_hz) == (28_000_000, 29_000_000)
        assert during_tx.status.edges_verified is True
        assert during_tx.status.mode_family == "fixed"
        assert during_tx.status.mode_name == "Fixed (Expand)"
        assert isinstance(during_tx.status, ys.YaesuScopeStatus)
        assert during_tx.status.transmitting is True

    # Immediate unkey keeps the Fixed window without waiting for re-confirmation.
    now[0] += 0.09
    post_tx = decoder(fixed)
    assert (post_tx.spectrum.low_hz, post_tx.spectrum.high_hz) == (28_000_000, 29_000_000)
    assert post_tx.status.edges_verified is True


def test_generic_frame_decoder_without_factory() -> None:
    plain = FT710.__class__(**{**FT710.__dict__, "decoder_factory": None})
    decoder = FrameDecoder(plain)
    assert decoder.last_span_hz is None
    assert decoder(make_ft4222_frame(span_index=5)).status.span_hz == 50_000
    assert decoder.last_span_hz == 50_000
    cursor = _with(make_ft4222_frame(scope_mode=0x07), ys.STATUS_SPAN, b"\x4c")
    assert decoder(cursor).status.span_hz == 50_000


def test_confirmed_zero_start_cursor_falls_back_unverified() -> None:
    zero = _with(
        make_ft4222_frame(vfo_a_hz=14_074_000, scope_mode=0x07, mode_family=1, scope_start_hz=0),
        ys.STATUS_SPAN,
        b"\x44",
    )
    decoder = FrameDecoder(FT710)
    decoder(zero)
    second = decoder(zero)
    assert (second.spectrum.low_hz, second.spectrum.high_hz) == (14_064_000, 14_084_000)
    assert second.status.edges_verified is False
