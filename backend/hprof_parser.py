"""
Streaming hprof binary parser.

Extracts a class histogram (instance count + shallow size by class) from a
JAVA PROFILE 1.0.1 / 1.0.2 heap dump without loading the whole file into memory.
Returns a plain-text summary suitable for Claude.
"""

import logging
import struct
from collections import defaultdict
from pathlib import Path

logger = logging.getLogger(__name__)

# Maximum instances to scan before stopping (keeps runtime bounded on huge heaps)
_MAX_INSTANCES = 5_000_000
_TOP_N = 40

# hprof type codes → (name, byte_size) — id_size substituted at runtime for type 2
_PRIM_TYPES = {
    2:  ("object",  None),   # id-sized, filled in at runtime
    4:  ("boolean", 1),
    5:  ("char",    2),
    6:  ("float",   4),
    7:  ("double",  8),
    8:  ("byte",    1),
    9:  ("short",   2),
    10: ("int",     4),
    11: ("long",    8),
}

_PRIM_ARRAY_NAMES = {
    4: "boolean[]", 5: "char[]", 6: "float[]", 7: "double[]",
    8: "byte[]", 9: "short[]", 10: "int[]", 11: "long[]",
}


def _fmt(n: int) -> str:
    if n >= 1 << 30: return f"{n / (1 << 30):.2f} GB"
    if n >= 1 << 20: return f"{n / (1 << 20):.1f} MB"
    if n >= 1 << 10: return f"{n / (1 << 10):.1f} KB"
    return f"{n} B"


def parse(hprof_path: str, top_n: int = _TOP_N) -> str:
    """Parse hprof file and return a text histogram for Claude analysis."""
    path = Path(hprof_path)
    if not path.exists():
        return ""

    logger.info("Parsing heap dump %s (%s)", path.name, _fmt(path.stat().st_size))

    with open(hprof_path, "rb") as f:
        # ── Header ───────────────────────────────────────────────────────────
        header = b""
        while True:
            c = f.read(1)
            if not c or c == b"\x00":
                break
            header += c

        id_size = struct.unpack(">I", f.read(4))[0]   # 4 or 8
        f.read(8)                                       # timestamp

        # Primitive type size helper (fills in id_size for object refs)
        def ptype_size(t: int) -> int:
            return id_size if t == 2 else (_PRIM_TYPES.get(t, ("?", 1))[1] or 1)

        def read_id() -> int:
            return int.from_bytes(f.read(id_size), "big")

        def ru2() -> int:
            return struct.unpack(">H", f.read(2))[0]

        def ru4() -> int:
            return struct.unpack(">I", f.read(4))[0]

        # ── Accumulators ─────────────────────────────────────────────────────
        strings: dict[int, str] = {}              # string_id → utf8
        class_names: dict[int, str] = {}          # class_obj_id → class_name
        class_serial_to_id: dict[int, int] = {}   # serial → class_obj_id

        counts: dict[int, int] = defaultdict(int) # class_obj_id → instance count
        sizes:  dict[int, int] = defaultdict(int) # class_obj_id → shallow bytes

        prim_counts: dict[str, int] = defaultdict(int)
        prim_sizes:  dict[str, int] = defaultdict(int)

        total_instances = 0

        # ── Top-level record loop ─────────────────────────────────────────────
        while True:
            tag_raw = f.read(1)
            if not tag_raw:
                break
            tag = tag_raw[0]
            f.read(4)                          # time offset (unused)
            length = ru4()
            record_end = f.tell() + length

            if tag == 0x01:                    # UTF8
                sid = read_id()
                strings[sid] = f.read(length - id_size).decode("utf-8", errors="replace")

            elif tag == 0x02:                  # LOAD CLASS
                serial = ru4()
                class_id = read_id()
                ru4()                          # stack serial
                name_id = read_id()
                class_serial_to_id[serial] = class_id
                if name_id in strings:
                    class_names[class_id] = strings[name_id].replace("/", ".")

            elif tag in (0x0C, 0x1C):          # HEAP DUMP / HEAP DUMP SEGMENT
                while f.tell() < record_end and total_instances < _MAX_INSTANCES:
                    st_raw = f.read(1)
                    if not st_raw:
                        break
                    st = st_raw[0]

                    # ── ROOT records (fixed size, just skip) ──────────────
                    if st == 0xFF:             # HEAP DUMP END
                        break
                    elif st == 0x00:           # ROOT UNKNOWN
                        read_id()
                    elif st in (0x01,):        # ROOT JNI GLOBAL
                        read_id(); read_id()
                    elif st in (0x02, 0x03):   # ROOT JNI LOCAL / JAVA FRAME
                        read_id(); ru4(); ru4()
                    elif st in (0x04, 0x06):   # ROOT NATIVE STACK / THREAD BLOCK
                        read_id(); ru4()
                    elif st in (0x05, 0x07):   # ROOT STICKY CLASS / MONITOR USED
                        read_id()
                    elif st == 0x08:           # ROOT THREAD OBJECT
                        read_id(); ru4(); ru4()

                    # ── CLASS DUMP (variable length — must parse fully) ───
                    elif st == 0x20:
                        read_id()              # class object id
                        ru4()                  # stack serial
                        for _ in range(6):     # super, loader, signers, domain, res1, res2
                            read_id()
                        ru4()                  # instance size
                        cp_cnt = ru2()
                        for _ in range(cp_cnt):
                            ru2()              # cp index
                            t = f.read(1)[0]
                            f.read(ptype_size(t))
                        sf_cnt = ru2()
                        for _ in range(sf_cnt):
                            read_id()          # name id
                            t = f.read(1)[0]
                            f.read(ptype_size(t))
                        if_cnt = ru2()
                        for _ in range(if_cnt):
                            read_id()          # name id
                            f.read(1)          # type (no value stored here)

                    # ── INSTANCE DUMP ─────────────────────────────────────
                    elif st == 0x21:
                        read_id()              # object id
                        ru4()                  # stack serial
                        cls_id = read_id()
                        inst_size = ru4()
                        f.read(inst_size)
                        counts[cls_id] += 1
                        sizes[cls_id] += inst_size
                        total_instances += 1

                    # ── OBJECT ARRAY DUMP ─────────────────────────────────
                    elif st == 0x22:
                        read_id()              # array object id
                        ru4()                  # stack serial
                        num_elem = ru4()
                        elem_cls = read_id()
                        f.read(num_elem * id_size)
                        counts[elem_cls] += 1
                        sizes[elem_cls] += num_elem * id_size
                        total_instances += 1

                    # ── PRIMITIVE ARRAY DUMP ──────────────────────────────
                    elif st == 0x23:
                        read_id()              # array object id
                        ru4()                  # stack serial
                        num_elem = ru4()
                        ptype = f.read(1)[0]
                        elem_sz = ptype_size(ptype)
                        f.read(num_elem * elem_sz)
                        name = _PRIM_ARRAY_NAMES.get(ptype, f"prim[{ptype}][]")
                        prim_counts[name] += 1
                        prim_sizes[name] += num_elem * elem_sz
                        total_instances += 1

                    else:
                        # Unknown sub-tag — can't skip reliably, bail out of this segment
                        logger.warning("Unknown hprof heap sub-tag 0x%02x at offset %d", st, f.tell())
                        f.seek(record_end)
                        break

                f.seek(record_end)             # ensure correct position after segment

            else:
                f.seek(record_end)             # skip unknown top-level records

    # ── Build histogram ───────────────────────────────────────────────────────

    rows: list[tuple[str, int, int]] = []
    for cls_id, cnt in counts.items():
        name = class_names.get(cls_id, f"unknown@0x{cls_id:x}")
        rows.append((name, cnt, sizes[cls_id]))
    for name, cnt in prim_counts.items():
        rows.append((name, cnt, prim_sizes[name]))

    total_bytes = sum(s for _, _, s in rows)
    total_cnt   = sum(c for _, c, _ in rows)
    truncated   = total_instances >= _MAX_INSTANCES

    by_size  = sorted(rows, key=lambda r: r[2], reverse=True)[:top_n]
    by_count = sorted(rows, key=lambda r: r[1], reverse=True)[:top_n]

    lines = [
        f"=== Heap Dump Analysis ({path.name}) ===",
        f"Scanned: {total_cnt:,} instances, {_fmt(total_bytes)} shallow heap",
        "(shallow size only — does not include referenced objects)" + (" [truncated at 5M instances]" if truncated else ""),
        "",
        f"Top {top_n} by shallow size:",
        f"{'#':<4} {'Class':<60} {'Instances':>12} {'Size':>10} {'%':>5}",
        "-" * 95,
    ]
    for i, (name, cnt, sz) in enumerate(by_size, 1):
        pct = sz / total_bytes * 100 if total_bytes else 0
        lines.append(f"{i:<4} {name:<60} {cnt:>12,} {_fmt(sz):>10} {pct:>4.1f}%")

    lines += [
        "",
        f"Top {top_n} by instance count:",
        f"{'#':<4} {'Class':<60} {'Instances':>12} {'Size':>10}",
        "-" * 90,
    ]
    for i, (name, cnt, sz) in enumerate(by_count, 1):
        lines.append(f"{i:<4} {name:<60} {cnt:>12,} {_fmt(sz):>10}")

    return "\n".join(lines)
