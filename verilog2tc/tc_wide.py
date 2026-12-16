"""Logical wide values and demand-driven physical materialization.

Wide values are compiler-only objects. They preserve arbitrary-width logical
bit vectors as ordered references into legal physical TC signals.
"""
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .tc_primitives import TARGET

if TYPE_CHECKING:
    from .tc_ir import TCNetlist


PHYSICAL_WORD_WIDTH = TARGET.legal_chunk_widths("concatenator_2")[0]


@dataclass(frozen=True)
class SignalSegment:
    """A contiguous logical segment backed by one physical TC signal."""

    signal: int
    offset: int
    width: int
    repeated_bit: bool = False

    def __post_init__(self):
        if self.signal < 0 or self.offset < 0 or self.width < 1:
            raise ValueError(f"Invalid signal segment: {self}")


@dataclass(frozen=True)
class WideValue:
    """An LSB-first logical value represented by ordered physical segments."""

    width: int
    segments: tuple[SignalSegment, ...]

    def __post_init__(self):
        if self.width < 1:
            raise ValueError("A wide value must contain at least one bit")
        if not self.segments:
            raise ValueError("A wide value must contain at least one segment")
        if sum(segment.width for segment in self.segments) != self.width:
            raise ValueError(
                f"Wide value width {self.width} does not match segment widths "
                f"{[segment.width for segment in self.segments]}"
            )
        merged = []
        for segment in self.segments:
            previous = merged[-1] if merged else None
            if previous and previous.signal == segment.signal:
                if (previous.offset == segment.offset and
                    (previous.repeated_bit or previous.width == 1) and
                    (segment.repeated_bit or segment.width == 1)):
                    merged[-1] = SignalSegment(segment.signal, segment.offset,
                                               previous.width + segment.width, True)
                    continue
                if (not previous.repeated_bit and not segment.repeated_bit
                        and previous.offset + previous.width == segment.offset):
                    merged[-1] = SignalSegment(segment.signal, previous.offset,
                                               previous.width + segment.width)
                    continue
            merged.append(segment)
        object.__setattr__(self, "segments", tuple(merged))

    @classmethod
    def from_signals(cls, signals: list[tuple[int, int]]) -> "WideValue":
        """Build an LSB-first value from ``(signal, width)`` pairs."""
        return cls(
            width=sum(width for _, width in signals),
            segments=tuple(SignalSegment(signal, 0, width) for signal, width in signals),
        )

    def slice(self, start: int, width: int) -> "WideValue":
        if start < 0 or width < 1 or start + width > self.width:
            raise ValueError(
                f"Slice [{start + width - 1}:{start}] is outside logical width {self.width}"
            )
        end = start + width
        logical = 0
        result = []
        for segment in self.segments:
            segment_end = logical + segment.width
            lo = max(start, logical)
            hi = min(end, segment_end)
            if lo < hi:
                result.append(SignalSegment(
                    segment.signal,
                    segment.offset if segment.repeated_bit else segment.offset + lo - logical,
                    hi - lo,
                    segment.repeated_bit,
                ))
            logical = segment_end
            if logical >= end:
                break
        return WideValue(width, tuple(result))

    def truncate(self, width: int) -> "WideValue":
        return self.slice(0, width)

    def sign_extend(self, width: int) -> "WideValue":
        if width <= self.width:
            return self.truncate(width)
        sign = self.slice(self.width - 1, 1).segments[0]
        padding = SignalSegment(sign.signal, sign.offset, width - self.width, True)
        return WideValue(width, (*self.segments, padding))

    def concatenate(self, high: "WideValue") -> "WideValue":
        """Return ``{high, self}`` in Verilog bit order."""
        return WideValue(
            self.width + high.width,
            self.segments + high.segments,
        )


def materialize_range(
    graph: "TCNetlist",
    value: WideValue,
    start: int,
    width: int,
    *,
    cache: dict[tuple[SignalSegment, ...], int] | None = None,
) -> int:
    """Create only the physical components needed for one legal-width slice."""
    if width < 1 or width > PHYSICAL_WORD_WIDTH:
        raise ValueError(f"Cannot materialize physical width {width}")
    sliced = value.slice(start, width)
    key = sliced.segments
    if cache is not None and key in cache:
        report = graph.wide_report
        report["materialization_cache_hits"] = report.get("materialization_cache_hits", 0) + 1
        node = cache[key]
        if graph._comb_reuses is not None:
            graph._comb_reuses.add(node)
        return node

    parts = []
    for segment in sliced.segments:
        if segment.repeated_bit:
            bit = graph.slice(segment.signal, segment.offset, 1)
            if segment.width == 1:
                parts.append(bit)
            else:
                ones = graph.const((1 << segment.width) - 1, segment.width)
                parts.append(graph.switch(bit, ones, repeated_bit=True))
        elif segment.offset == 0 and graph.out_width(segment.signal) == segment.width:
            parts.append(segment.signal)
        else:
            parts.append(graph.slice(segment.signal, segment.offset, segment.width))
    node = parts[0] if len(parts) == 1 else graph.concat_many(parts)
    graph.wide_report["materialized_segment_count"] += len(sliced.segments)
    if len(parts) > 1:
        report = graph.wide_report
        report["materialized_concat_count"] = report.get("materialized_concat_count", 0) + len(parts) - 1
    if cache is not None:
        cache[key] = node
    return node


def materialize_chunks(
    graph: "TCNetlist",
    value: WideValue,
    *,
    max_width: int = PHYSICAL_WORD_WIDTH,
    cache: dict[tuple[SignalSegment, ...], int] | None = None,
) -> list[tuple[int, int]]:
    """Materialize an arbitrary logical value as LSB-first legal-width chunks."""
    if max_width < 1 or max_width > PHYSICAL_WORD_WIDTH:
        raise ValueError(f"Invalid physical chunk width {max_width}")
    return [
        (materialize_range(graph, value, start, min(max_width, value.width - start),
                           cache=cache), min(max_width, value.width - start))
        for start in range(0, value.width, max_width)
    ]


@dataclass(frozen=True)
class PhysicalChunk:
    signal: int
    logical_offset: int
    width: int


@dataclass(frozen=True)
class PhysicalBundle:
    logical_width: int
    chunks: tuple[PhysicalChunk, ...]

    def validate(self, graph, *, port_kind=None):
        offset = 0
        for chunk in self.chunks:
            if chunk.logical_offset != offset or not 0 <= chunk.signal < len(graph.nodes):
                raise ValueError(f"Invalid physical chunk {chunk}")
            node = graph.nodes[chunk.signal]
            width = node["bits"] if port_kind else node["out_bits"]
            if (width != chunk.width or not TARGET.supports_custom_port(width)
                    or port_kind and node["kind"] != port_kind):
                raise ValueError(f"Physical chunk disagrees with {node['kind']}#{chunk.signal}")
            offset += chunk.width
        if not self.chunks or offset != self.logical_width:
            raise ValueError(f"Physical chunks cover {offset} of {self.logical_width} bits")


@dataclass(frozen=True)
class PortBundle:
    name: str
    direction: str
    width: int
    # Each entry is (physical label, LSB-first offset, width).
    chunks: tuple[tuple[str, int, int], ...]

    def split(self, value):
        return {label: (value >> offset) & ((1 << width) - 1)
                for label, offset, width in self.chunks}

    def join(self, values):
        return sum((values[label] & ((1 << width) - 1)) << offset
                   for label, offset, width in self.chunks)
