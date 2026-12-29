"""Fragmented MP4 with H.264 video and AAC sound. All times are in milliseconds."""
import struct

SPS, PPS, IDR, SLICE = 7, 8, 5, 1
VIDEO, SOUND = 1, 2  # track numbers
SOUND_RATE = 16_000
SOUND_FRAME = 64  # ms: 1024 samples at this rate, a whole number on purpose
_SOUND_CONFIG = bytes([0x14, 0x08])  # AAC-LC, 16 kHz, mono
_SILENCE = bytes.fromhex("00c800802380")  # one frame of it with nothing to hear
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


def codecs(header):
    """What the browser must be told to play a file that starts with this header."""
    at = header.index(b"avcC") + 5
    return "avc1." + header[at:at + 3].hex().upper() + (",mp4a.40.2" if b"mp4a" in header else "")


def _box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", len(body) + 8, kind) + body


def _full(kind, version, flags, *parts):
    return _box(kind, struct.pack(">I", version << 24 | flags), *parts)


def _track(number, handler, media_header, entry, width=0, height=0):
    empty = struct.pack(">I", 0)
    stbl = _box(b"stbl", _full(b"stsd", 0, 0, struct.pack(">I", 1), entry), _full(b"stts", 0, 0, empty),
                _full(b"stsc", 0, 0, empty), _full(b"stsz", 0, 0, empty, empty), _full(b"stco", 0, 0, empty))
    minf = _box(b"minf", media_header,
                _box(b"dinf", _full(b"dref", 0, 0, struct.pack(">I", 1), _full(b"url ", 0, 1))), stbl)
    mdia = _box(b"mdia", _full(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 1000, 0, 0x55C4, 0)),
                _full(b"hdlr", 0, 0, bytes(4), handler, bytes(12), b"\0"), minf)
    volume = 0 if width else 0x100
    return _box(b"trak", _full(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, number, 0, 0), bytes(8),
                               struct.pack(">HHHH", 0, 0, volume, 0), _MATRIX,
                               struct.pack(">II", width << 16, height << 16)), mdia)


def init_segment(sps, pps, width, height):
    """The header a player needs once before any fragment."""
    avcc = _box(b"avcC", bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]), struct.pack(">H", len(sps)), sps,
                b"\x01", struct.pack(">H", len(pps)), pps)
    avc1 = _box(b"avc1", bytes(6), struct.pack(">H", 1), bytes(16), struct.pack(">HH", width, height),
                struct.pack(">III", 0x480000, 0x480000, 0), struct.pack(">H", 1), bytes(32),
                struct.pack(">Hh", 24, -1), avcc)
    decoder = b"\x04" + bytes([13 + 2 + len(_SOUND_CONFIG), 0x40, 0x15]) + bytes(3) + bytes(8) \
        + b"\x05" + bytes([len(_SOUND_CONFIG)]) + _SOUND_CONFIG
    esds = _full(b"esds", 0, 0, b"\x03", bytes([3 + len(decoder) + 3]), struct.pack(">HB", 2, 0), decoder, b"\x06\x01\x02")
    mp4a = _box(b"mp4a", bytes(6), struct.pack(">H", 1), bytes(8), struct.pack(">HHHHI", 1, 16, 0, 0, SOUND_RATE << 16), esds)
    mvhd = _full(b"mvhd", 0, 0, struct.pack(">IIIIIH", 0, 0, 1000, 0, 0x10000, 0x100), bytes(10), _MATRIX,
                 bytes(24), struct.pack(">I", 3))
    extends = [_full(b"trex", 0, 0, struct.pack(">IIIII", number, 1, 0, 0, 0)) for number in (VIDEO, SOUND)]
    return (_box(b"ftyp", b"iso5", struct.pack(">I", 512), b"iso5iso6mp41")
            + _box(b"moov", mvhd, _track(VIDEO, b"vide", _full(b"vmhd", 0, 1, bytes(8)), avc1, width, height),
                   _track(SOUND, b"soun", _full(b"smhd", 0, 0, bytes(4)), mp4a), _box(b"mvex", *extends)))


def fragment(sequence, start, samples, track=VIDEO):
    """One playable piece. samples is a list of (data, duration, is_key)."""
    table = b"".join(
        struct.pack(">III", duration, len(data), 0x02000000 if key else 0x01010000) for data, duration, key in samples
    )

    def moof(offset):
        return _box(b"moof", _full(b"mfhd", 0, 0, struct.pack(">I", sequence & 0xFFFFFFFF)), _box(
            b"traf",
            _full(b"tfhd", 0, 0x020000, struct.pack(">I", track)),
            _full(b"tfdt", 1, 0, struct.pack(">Q", start)),
            _full(b"trun", 0, 0x701, struct.pack(">Ii", len(samples), offset), table),
        ))

    head = moof(len(moof(0)) + 8)
    return head + _box(b"mdat", *(data for data, _, _ in samples))


def sound_fragment(sequence, start, frames):
    return fragment(sequence, start, [(frame, SOUND_FRAME, True) for frame in frames], SOUND)


def with_sound(header, piece, start, length):
    """A piece without the sound its header promises gets silence: players wait for both, or skip it."""
    end = struct.unpack_from(">I", piece)[0]  # the description of the pictures, then the pictures
    end += struct.unpack_from(">I", piece, end)[0]
    if end < len(piece) or b"mp4a" not in header:
        return piece
    return piece + sound_fragment(0, start, [_SILENCE] * -(-length // SOUND_FRAME))
