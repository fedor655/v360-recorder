"""Fragmented MP4 for a single H.264 track. All times are in milliseconds."""
import struct

SPS, PPS, IDR, SLICE = 7, 8, 5, 1
_MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def split_nals(data):
    """Return the NAL units of an Annex B buffer, without start codes."""
    nals = []
    start = data.find(b"\0\0\1")
    while start >= 0:
        end = data.find(b"\0\0\1", start + 3)
        nal = data[start + 3:end].rstrip(b"\0") if end >= 0 else data[start + 3:]
        if nal:
            nals.append(nal)
        start = end
    return nals


def sample(nals):
    """Picture data as MP4 stores it: every unit prefixed with its length."""
    return b"".join(struct.pack(">I", len(n)) + n for n in nals if n[0] & 31 in (IDR, SLICE))


def codec_string(sps):
    return "avc1.%02X%02X%02X" % (sps[1], sps[2], sps[3])


def _box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", len(body) + 8, kind) + body


def _full(kind, version, flags, *parts):
    return _box(kind, struct.pack(">I", version << 24 | flags), *parts)


def init_segment(sps, pps, width, height):
    """The header a player needs once before any fragment."""
    avcc = _box(b"avcC", bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]), struct.pack(">H", len(sps)), sps,
                b"\x01", struct.pack(">H", len(pps)), pps)
    avc1 = _box(b"avc1", bytes(6), struct.pack(">H", 1), bytes(16), struct.pack(">HH", width, height),
                struct.pack(">III", 0x480000, 0x480000, 0), struct.pack(">H", 1), bytes(32),
                struct.pack(">Hh", 24, -1), avcc)
    empty = struct.pack(">I", 0)
    stbl = _box(b"stbl", _full(b"stsd", 0, 0, struct.pack(">I", 1), avc1), _full(b"stts", 0, 0, empty),
                _full(b"stsc", 0, 0, empty), _full(b"stsz", 0, 0, empty, empty), _full(b"stco", 0, 0, empty))
    minf = _box(b"minf", _full(b"vmhd", 0, 1, bytes(8)),
                _box(b"dinf", _full(b"dref", 0, 0, struct.pack(">I", 1), _full(b"url ", 0, 1))), stbl)
    mdia = _box(b"mdia", _full(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 1000, 0, 0x55C4, 0)),
                _full(b"hdlr", 0, 0, bytes(4), b"vide", bytes(12), b"video\0"), minf)
    tkhd = _full(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, 1, 0, 0), bytes(16), _MATRIX,
                 struct.pack(">II", width << 16, height << 16))
    mvhd = _full(b"mvhd", 0, 0, struct.pack(">IIIIIH", 0, 0, 1000, 0, 0x10000, 0x100), bytes(10), _MATRIX,
                 bytes(24), struct.pack(">I", 2))
    trex = _full(b"trex", 0, 0, struct.pack(">IIIII", 1, 1, 0, 0, 0))
    return (_box(b"ftyp", b"iso5", struct.pack(">I", 512), b"iso5iso6mp41")
            + _box(b"moov", mvhd, _box(b"trak", tkhd, mdia), _box(b"mvex", trex)))


def fragment(sequence, start, samples):
    """One playable piece. samples is a list of (data, duration, is_key)."""
    table = b"".join(
        struct.pack(">III", duration, len(data), 0x02000000 if key else 0x01010000) for data, duration, key in samples
    )

    def moof(offset):
        return _box(b"moof", _full(b"mfhd", 0, 0, struct.pack(">I", sequence & 0xFFFFFFFF)), _box(
            b"traf",
            _full(b"tfhd", 0, 0x020000, struct.pack(">I", 1)),
            _full(b"tfdt", 1, 0, struct.pack(">Q", start)),
            _full(b"trun", 0, 0x701, struct.pack(">Ii", len(samples), offset), table),
        ))

    head = moof(len(moof(0)) + 8)
    return head + _box(b"mdat", *(data for data, _, _ in samples))
