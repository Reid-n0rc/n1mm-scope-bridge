# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Reid Crowe, N0RC
"""Radio-independent types that every supported radio plugs into.

A radio is a ``RadioProfile``: static facts about the model plus a pure
``parser`` that turns one raw transport frame into a ``ParsedFrame``. Transports
(``transport/``) only move bytes; parsing never does I/O. The Yaesu FT-710 is
the only supported radio; see docs/architecture.md.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from n1mm_scope_bridge.spectrum import SpectrumFrame

ModeFamily = Literal["center", "cursor", "fixed", "unknown"]


class FrameError(ValueError):
    """A raw frame could not be parsed. The pipeline skips it and counts it."""


class SpanUnavailable(FrameError):
    """A frame from a scope mode that doesn't report the span, with no earlier span to reuse."""


@dataclass(frozen=True)
class ScopeStatus:
    """What the radio's scope was showing when the frame was captured."""

    vfo_hz: int
    span_hz: int
    mode_family: ModeFamily
    mode_name: str
    verified_edges: bool | None = field(default=None, kw_only=True)

    @property
    def edges_verified(self) -> bool:
        """True when the frame's frequency edges are known to be exact."""
        if self.verified_edges is not None:
            return self.verified_edges
        return self.mode_family == "center"


@dataclass(frozen=True)
class ParsedFrame:
    spectrum: SpectrumFrame
    status: ScopeStatus


class StreamDecoder(Protocol):
    """Stateful per-stream decoder supplied by a ``RadioProfile``."""

    last_span_hz: int | None

    def __call__(self, raw: bytes) -> ParsedFrame:
        """Decode one raw radio frame into a ``ParsedFrame``."""


@dataclass(frozen=True)
class RadioProfile:
    key: str
    """CLI identifier, for example ``"ft710"``."""
    model: str
    """Display name and default N1MM source name, for example ``"FT-710"``."""
    transport: Literal["ft4222"]
    frame_size: int
    bins: int
    max_level: int
    spans_hz: tuple[int, ...]
    """Span in Hz, indexed by the radio's span code."""
    scope_modes: tuple[tuple[str, str], ...]
    """``(code, name)`` pairs for the radio's scope modes."""
    parser: Callable[..., ParsedFrame] = field(repr=False, compare=False)
    """``parser(raw, profile, *, span_fallback_hz=None)``."""
    decoder_factory: Callable[[RadioProfile, Callable[[], float]], StreamDecoder] | None = field(
        default=None, repr=False, compare=False
    )
    """Optional stateful decoder for streams (for example multi-frame confirmation)."""

    def parse(self, raw: bytes) -> ParsedFrame:
        return self.parser(raw, self)

    def scope_mode_name(self, code: str) -> str | None:
        return dict(self.scope_modes).get(code)


class FrameDecoder:
    """Stateful frame parser for one stream (one per pipeline).

    Delegates to ``profile.decoder_factory`` when the radio supplies one;
    otherwise remembers the last Center span and passes it to the parser
    for scope modes that omit the span (#111).
    """

    def __init__(
        self,
        profile: RadioProfile,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.profile = profile
        self._inner: StreamDecoder | None = (
            profile.decoder_factory(profile, clock) if profile.decoder_factory is not None else None
        )
        self._last_span_hz: int | None = None

    @property
    def last_span_hz(self) -> int | None:
        if self._inner is not None:
            return self._inner.last_span_hz
        return self._last_span_hz

    def __call__(self, raw: bytes) -> ParsedFrame:
        if self._inner is not None:
            return self._inner(raw)
        parsed = self.profile.parser(raw, self.profile, span_fallback_hz=self._last_span_hz)
        if parsed.status.mode_family == "center":
            self._last_span_hz = parsed.status.span_hz
        return parsed
