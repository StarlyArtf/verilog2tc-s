"""
Turing Complete v16 binary format serializer, parser, Snappy codec,
and wire net reconstruction (standalone, zero external dependencies).
"""
import struct
from collections import defaultdict

from .tc_primitives import (
    TARGET,
    COMPONENT_KINDS,
    INIT_DATA_KINDS,
    DIRECTIONS,
    KIND_TO_IDX,
    INIT_TO_IDX,
    DIR_TO_IDX,
)


def snappy_compress(data: bytes) -> bytes:
    """Valid Snappy literal-chunk encoder (100% compatible with TC supersnappy)."""
    out = bytearray()
    n = len(data)
    v = n
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)

    i = 0
    while i < n:
        chunk_len = min(65536, n - i)
        l = chunk_len - 1
        if l < 60:
            out.append(l << 2)
        elif l < 256:
            out.append(60 << 2)
            out.append(l)
        else:
            out.append(61 << 2)
            out.extend(struct.pack("<H", l))
        out.extend(data[i : i + chunk_len])
        i += chunk_len
    return bytes(out)


def snappy_decompress(b: bytes) -> bytes:
    """Snappy decoder for TC v16 circuit.data files."""
    i = 0
    shift = 0
    ulen = 0
    while True:
        c = b[i]
        i += 1
        ulen |= (c & 0x7F) << shift
        if not (c & 0x80):
            break
        shift += 7
    out = bytearray()
    while i < len(b):
        tag = b[i]
        i += 1
        t = tag & 3
        if t == 0:
            l = tag >> 2
            if l < 60:
                l += 1
            else:
                n = l - 59
                l = int.from_bytes(b[i : i + n], "little") + 1
                i += n
            out.extend(b[i : i + l])
            i += l
        else:
            if t == 1:
                l = ((tag >> 2) & 7) + 4
                off = ((tag & 0xE0) << 3) | b[i]
                i += 1
            elif t == 2:
                l = (tag >> 2) + 1
                off = int.from_bytes(b[i : i + 2], "little")
                i += 2
            else:
                l = (tag >> 2) + 1
                off = int.from_bytes(b[i : i + 4], "little")
                i += 4
            for _ in range(l):
                out.append(out[-off])
    assert len(out) == ulen, f"Snappy length mismatch: expected {ulen}, got {len(out)}"
    return bytes(out)


class Writer:
    def __init__(self):
        self.buf = bytearray()

    def bool(self, v: bool): self.buf.append(1 if v else 0)
    def u8(self, v: int): self.buf.append(v & 0xFF)
    def u16(self, v: int): self.buf.extend(struct.pack("<H", v))
    def i16(self, v: int): self.buf.extend(struct.pack("<h", v))
    def u32(self, v: int): self.buf.extend(struct.pack("<I", v))
    def u64(self, v: int): self.buf.extend(struct.pack("<Q", v))
    def i64(self, v: int): self.buf.extend(struct.pack("<q", v))

    def string(self, s: str):
        b = s.encode("utf-8")
        self.u16(len(b))
        self.buf.extend(b)

    def point(self, pt: tuple[int, int]):
        self.i16(pt[0])
        self.i16(pt[1])

    def seq_u8(self, b: bytes):
        self.u16(len(b))
        self.buf.extend(b)

    def seq_int(self, arr: list[int]):
        self.u16(len(arr))
        for x in arr:
            self.i64(x)


class Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.i = 0

    def bool(self) -> bool:
        v = self.data[self.i] != 0
        self.i += 1
        return v

    def u8(self) -> int:
        v = self.data[self.i]
        self.i += 1
        return v

    def u16(self) -> int:
        v = struct.unpack_from("<H", self.data, self.i)[0]
        self.i += 2
        return v

    def i16(self) -> int:
        v = struct.unpack_from("<h", self.data, self.i)[0]
        self.i += 2
        return v

    def u32(self) -> int:
        v = struct.unpack_from("<I", self.data, self.i)[0]
        self.i += 4
        return v

    def u64(self) -> int:
        v = struct.unpack_from("<Q", self.data, self.i)[0]
        self.i += 8
        return v

    def i64(self) -> int:
        v = struct.unpack_from("<q", self.data, self.i)[0]
        self.i += 8
        return v

    def string(self) -> str:
        n = self.u16()
        s = self.data[self.i : self.i + n].decode("utf-8", errors="replace")
        self.i += n
        return s

    def point(self) -> tuple[int, int]:
        return (self.i16(), self.i16())

    def seq_u8(self) -> bytes:
        n = self.u16()
        b = self.data[self.i : self.i + n]
        self.i += n
        return b

    def seq_int(self) -> list[int]:
        n = self.u16()
        return [self.i64() for _ in range(n)]


def encode_wire_segments(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Convert polyline of octilinear points into (direction, length) segments."""
    segs = []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        dx = x1 - x0
        dy = y1 - y0
        if dx == 0 and dy == 0:
            continue
        step_x = (1 if dx > 0 else -1) if dx != 0 else 0
        step_y = (1 if dy > 0 else -1) if dy != 0 else 0
        length = max(abs(dx), abs(dy))
        assert dx == step_x * length and dy == step_y * length, (
            f"Non-octilinear segment {(x0, y0)} -> {(x1, y1)}"
        )
        d = DIR_TO_IDX[(step_x, step_y)]
        while length > 0:
            chunk = min(length, 0x1FFF)
            segs.append((d, chunk))
            length -= chunk
    return segs


def build_custom_component_header(
    custom_id: int,
    description: str = "",
    dependencies: list[int] | None = None,
    menu_visible: bool = True,
) -> bytes:
    """Build a valid TC v16 custom component header prefix."""
    w = Writer()
    w.i64(custom_id)
    w.u32(0)                    # _unknown_u32
    w.i64(0)                    # gate score
    w.i64(0)                    # delay score
    w.bool(menu_visible)
    w.u64(1000)                 # clock_speed
    w.seq_int(dependencies or [])
    w.string(description)
    w.u8(0)                     # _unknown_u8
    w.u16(0)                    # _arch_score
    w.seq_u8(b"")               # player_data
    w.string("")                # _unknown_str
    if custom_id:
        w.buf.extend(bytes(512))  # Packed 32x32 custom component appearance
    return bytes(w.buf)


def serialize_circuit_v16(
    header_raw_prefix: bytes,
    components: list[dict],
    wires: list[dict],
) -> bytes:
    """Serialize components + wires into a valid TC v16 Snappy-compressed circuit.data blob."""
    w = Writer()
    w.buf.extend(header_raw_prefix)

    from .tc_ram import expand_ram
    components = expand_ram(components)
    w.i64(len(components))
    for c in components:
        w.u16(KIND_TO_IDX[c["kind"]])
        w.point(tuple(c["pos"]))
        w.u8(c.get("rot", 0))
        w.i64(c["permanent_id"])
        w.string(c.get("user_label", ""))
        w.string(c.get("custom_string", ""))

        settings = c.get("settings", [])
        w.u16(len(settings))
        for s in settings:
            w.u64(s & 0xFFFFFFFFFFFFFFFF)

        w.i64(c.get("buffer_size", 0))
        w.i16(c.get("ui_order", 0))
        w.i64(c.get("word_size", 0))
        w.bool(c.get("is_immutable", False))
        w.i64(c.get("gate_variant", -1))
        w.i64(c.get("delay_variant", 0))
        w.bool(c.get("is_little_endian", True))
        w.u8(INIT_TO_IDX[c.get("init_data", "zeroes")])

        linked = c.get("linked_components", [])
        w.u16(len(linked))
        for link in linked:
            w.i64(link["permanent_id"])
            w.i64(link["inner_id"])
            w.string(link["name"])
            w.i64(link["offset"])
            w.i64(link["word_size"])

        sel_progs = c.get("selected_programs", {})
        w.u16(len(sel_progs))
        for k, v in sel_progs.items():
            w.string(k)
            w.string(v)

        if c["kind"] == "custom":
            w.i64(c["custom_id"])
            word_sizes = c.get("custom_explicit_word_sizes", {})
            w.u16(len(word_sizes))
            for pin, bits in word_sizes.items():
                w.i64(pin)
                w.i64(bits)

    w.i64(len(wires))
    for wr in wires:
        w.u8(wr.get("color", 0))
        w.string(wr.get("comment", ""))
        pts = wr["points"]
        w.point(pts[0])
        segs = encode_wire_segments(pts)
        for direction, length in segs:
            w.u16((direction << 13) | length)
        w.u16(0)  # terminator

    return bytes([16]) + snappy_compress(bytes(w.buf))


def parse_circuit_v16(path: str) -> dict:
    """Parse a TC v16 circuit.data file back into structured Python dicts."""
    with open(path, "rb") as file:
        return parse_circuit_bytes(file.read())


def with_custom_id(blob: bytes, custom_id: int) -> bytes:
    """Finalize a generated Foundry ID without re-encoding components or RAM ports."""
    payload = snappy_decompress(blob[1:])
    if blob[0] != TARGET.format_version or not struct.unpack_from("<q", payload)[0] or not custom_id:
        raise ValueError("Expected a nonzero v16 Foundry definition ID")
    return blob[:1] + snappy_compress(struct.pack("<q", custom_id) + payload[8:])


def parse_circuit_bytes(raw: bytes, *, legacy_fallback: bool = True) -> dict:
    if not raw or raw[0] != TARGET.format_version:
        raise ValueError("Expected a TC v16 circuit")
    data = snappy_decompress(raw[1:])
    if not legacy_fallback:
        return _parse_v16_payload(data, legacy=False)
    try:
        return _parse_v16_payload(data, legacy=False)
    except (ValueError, IndexError, struct.error) as error:
        # Read files produced by earlier versions of this converter as well.
        try:
            return _parse_v16_payload(data, legacy=True)
        except (ValueError, IndexError, struct.error):
            raise error from None


def _parse_v16_payload(data: bytes, legacy: bool) -> dict:
    r = Reader(data)

    custom_id = r.i64()
    _u32 = r.u32()
    gate = r.i64()
    delay = r.i64()
    menu_visible = r.bool()
    clock_speed = r.u64()
    dependencies = r.seq_int()
    description = r.string()
    _u8 = r.u8()
    _arch = r.u16()
    player_data = r.seq_u8()
    _ustr = r.string()
    if custom_id and not legacy:
        r.i += 512

    n_comps = r.i64()
    if not 0 <= n_comps <= len(data) - r.i:
        raise ValueError("Invalid component count in TC v16 circuit")
    components = []
    for _ in range(n_comps):
        kind = COMPONENT_KINDS[r.u16()]
        pos = r.point()
        rot = r.u8()
        pid = r.i64()
        user_label = r.string()
        custom_string = r.string()
        n_set = r.u16()
        settings = [r.u64() for _ in range(n_set)]
        buffer_size = r.i64()
        ui_order = r.i16()
        word_size = r.i64()
        is_immutable = r.bool()
        read_variant = r.i16 if legacy else r.i64
        gate_variant = read_variant()
        delay_variant = read_variant()
        is_little_endian = r.bool()
        init_data = INIT_DATA_KINDS[r.u8()]
        n_link = r.u16()
        if legacy:
            linked = [
                dict(permanent_id=r.i64(), inner_id=0, name="", offset=0, word_size=0)
                for _ in range(n_link)
            ]
        else:
            linked = [
                dict(permanent_id=r.i64(), inner_id=r.i64(), name=r.string(),
                     offset=r.i64(), word_size=r.i64())
                for _ in range(n_link)
            ]
        n_prog = r.u16()
        sel_progs = {str(r.i64()) if legacy else r.string(): r.string() for _ in range(n_prog)}
        comp = {
            "kind": kind,
            "pos": pos,
            "rot": rot,
            "permanent_id": pid,
            "user_label": user_label,
            "custom_string": custom_string,
            "settings": settings,
            "buffer_size": buffer_size,
            "ui_order": ui_order,
            "word_size": word_size,
            "is_immutable": is_immutable,
            "gate_variant": gate_variant,
            "delay_variant": delay_variant,
            "is_little_endian": is_little_endian,
            "init_data": init_data,
            "linked_components": linked,
            "selected_programs": sel_progs,
        }
        if kind == "custom":
            comp["custom_id"] = r.i64()
            comp["custom_explicit_word_sizes"] = (
                {} if legacy else {r.i64(): r.i64() for _ in range(r.u16())}
            )
        components.append(comp)

    n_wires = r.i64()
    if not 0 <= n_wires <= len(data) - r.i:
        raise ValueError("Invalid wire count in TC v16 circuit")
    wires = []
    for _ in range(n_wires):
        color = r.u8()
        comment = r.string()
        start = r.point()
        x, y = start
        pts = [start]
        while True:
            if legacy:
                b = r.u8()
                if (b & 0xE0) == 0xE0:
                    length = ((b & 0x1F) << 8) | r.u8()
                    d = r.u8()
                else:
                    d, length = b >> 5, b & 0x1F
            else:
                segment = r.u16()
                d, length = segment >> 13, segment & 0x1FFF
            if length == 0:
                break
            dx, dy = DIRECTIONS[d]
            x += dx * length
            y += dy * length
            pts.append((x, y))
        wires.append({
            "color": color,
            "comment": comment,
            "start": start,
            "end": (x, y),
            "points": pts,
        })

    if r.i != len(data):
        raise ValueError(f"Unexpected trailing bytes in TC v16 circuit at {r.i}")

    return {
        "version": 16,
        "custom_id": custom_id,
        "dependencies": dependencies,
        "description": description,
        "components": components,
        "wires": wires,
    }


def build_nets(wires: list[dict]) -> list[dict]:
    """Union-Find wires into connected nets by shared start/end endpoints."""
    parent = list(range(len(wires)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    pt_owner = {}
    for wi, w in enumerate(wires):
        for pt in (w["start"], w["end"]):
            if pt in pt_owner:
                union(wi, pt_owner[pt])
            else:
                pt_owner[pt] = wi

    groups = defaultdict(list)
    for wi in range(len(wires)):
        groups[find(wi)].append(wi)

    nets = []
    for w_idxs in groups.values():
        ws = [wires[i] for i in w_idxs]
        endpts = set()
        for w in ws:
            endpts.add(w["start"])
            endpts.add(w["end"])
        nets.append({"wires": ws, "endpoints": endpts})
    return nets
