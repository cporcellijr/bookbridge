"""MOBI text extraction and the plain-text ↔ byte-offset map Kindle PDOC positions need.

A PDOC position from Amazon is a byte offset into the book's decoded MOBI HTML.
``mobi_html`` recovers that HTML; ``plain_text_map`` gives readable text plus, for
every character, the byte offset where it starts, so text and positions convert
both ways.
"""

import html
import re
import struct
from array import array
from bisect import bisect_left

_PDB_HEADER_LEN = 78
_UTF8_CODEPAGE = 65001


def _palmdoc_decompress(data: bytes) -> bytes:
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        i += 1
        if c == 0 or 0x09 <= c <= 0x7F:
            out.append(c)
        elif c <= 0x08:
            if i + c > n:
                raise ValueError("PalmDOC literal runs past the record")
            out += data[i:i + c]
            i += c
        elif c >= 0xC0:
            out += bytes((0x20, c ^ 0x80))
        else:
            if i >= n:
                raise ValueError("PalmDOC back-reference is cut off")
            pair = (c << 8) | data[i]
            i += 1
            distance, length = (pair >> 3) & 0x7FF, (pair & 0x07) + 3
            if not 0 < distance <= len(out):
                raise ValueError("PalmDOC back-reference points outside the text")
            for _ in range(length):
                out.append(out[-distance])
    return bytes(out)


def _trailing_entries_size(record: bytes, flags: int) -> int:
    """Bytes of trailing entries at the end of a text record (MOBI extra-data flags).

    An oversized entry is not checked here: it empties the record, and mobi_html
    then rejects the file for text shorter than declared.
    """
    size = 0
    bits = flags >> 1
    while bits:
        if bits & 1:
            # entry size is a backward varint ending at the entry's last byte; the high bit marks its first byte
            end = len(record) - size
            value, shift = 0, 0
            for i in range(end - 1, max(end - 5, -1), -1):
                value |= (record[i] & 0x7F) << shift
                shift += 7
                if record[i] & 0x80:
                    break
            size += value
        bits >>= 1
    if flags & 1:
        size += (record[len(record) - size - 1] & 0x03) + 1
    return size


def _palm_database(data: bytes) -> bytes:
    """The Palm database of a MOBI file, with or without Amazon's 60-byte download prefix."""
    if data[60:68] == b"BOOKMOBI":
        return data
    if data[120:128] == b"BOOKMOBI":
        return data[60:]
    raise ValueError("not a MOBI file")


# The Palm database name of every Amazon-converted personal document seen so far.
_CONVERTED_NAME = re.compile(rb"CR![0-9A-Z]{28}")


def mobi_guid(data: bytes) -> str:
    """The sidecar guid of an Amazon-converted personal document: ``<database name>:<MOBI UID, 8 hex digits>``.

    Amazon gives a document this guid when it is first opened; it matched the sidecar
    for every converted document checked. Raises ValueError for a file without that layout.
    """
    pdb = _palm_database(data)
    name = pdb[:32].split(b"\x00", 1)[0]
    if not _CONVERTED_NAME.fullmatch(name):
        raise ValueError("MOBI database name is not an Amazon conversion's")
    try:
        count = struct.unpack(">H", pdb[76:78])[0]
        start = struct.unpack(">I", pdb[_PDB_HEADER_LEN:_PDB_HEADER_LEN + 4])[0]
        end = struct.unpack(">I", pdb[_PDB_HEADER_LEN + 8:_PDB_HEADER_LEN + 12])[0] if count > 1 else len(pdb)
    except struct.error as exc:
        raise ValueError("MOBI file is truncated") from exc
    if not count or not _PDB_HEADER_LEN + 8 * count <= start < end <= len(pdb):
        raise ValueError("MOBI first record is out of bounds")
    rec0 = pdb[start:end]
    if len(rec0) < 36 or rec0[16:20] != b"MOBI" or struct.unpack(">I", rec0[20:24])[0] < 20:
        raise ValueError("MOBI header has no unique id")
    return f"{name.decode('ascii')}:{struct.unpack('>I', rec0[32:36])[0]:08X}"


def mobi_html(data: bytes) -> bytes:
    """Decoded text (HTML) of a MOBI file, with or without Amazon's 60-byte download prefix.

    Raises ValueError for anything malformed: positions are byte offsets into this
    text, so a half-decoded book must never be used.
    """
    pdb = _palm_database(data)
    try:
        count = struct.unpack(">H", pdb[76:78])[0]
        offsets = [struct.unpack(">I", pdb[_PDB_HEADER_LEN + 8 * k:_PDB_HEADER_LEN + 8 * k + 4])[0] for k in range(count)]
        offsets.append(len(pdb))
        if any(a > b for a, b in zip(offsets, offsets[1:])):
            raise ValueError("MOBI record offsets are out of order")
        rec0 = pdb[offsets[0]:offsets[1]]
        compression, _, text_length, text_records, _, encryption = struct.unpack(">HHIHHH", rec0[:14])
        if encryption:
            raise ValueError("MOBI is encrypted")
        if compression not in (1, 2):
            raise ValueError(f"unsupported MOBI compression {compression}")
        if text_records + 1 > count:
            raise ValueError("MOBI declares more text records than it has")
        header_length = struct.unpack(">I", rec0[20:24])[0] if rec0[16:20] == b"MOBI" else 0
        if header_length and struct.unpack(">I", rec0[28:32])[0] != _UTF8_CODEPAGE:
            # shortcut: UTF-8 only (Amazon's PDOC conversions are UTF-8); add cp1252 when a real book needs it.
            raise ValueError("MOBI text is not UTF-8")
        flags = struct.unpack(">H", rec0[0xF2:0xF4])[0] if header_length >= 0xE4 else 0
        out = bytearray()
        for k in range(1, text_records + 1):
            record = pdb[offsets[k]:offsets[k + 1]]
            record = record[:len(record) - _trailing_entries_size(record, flags)]
            out += _palmdoc_decompress(record) if compression == 2 else record
    except (struct.error, IndexError) as exc:
        raise ValueError("MOBI file is truncated") from exc
    if len(out) < text_length:
        raise ValueError(f"MOBI text is shorter than declared ({len(out)} < {text_length})")
    return bytes(out[:text_length])


_TOKEN = re.compile(rb"""<(?:[^>"']|"[^"]*"|'[^']*')*>|&#?[0-9A-Za-z]+;|[^<&]+|[<&]""")
_TAG_NAME = re.compile(rb"<\s*(/?)\s*([A-Za-z][A-Za-z0-9:]*)")
# inline tags join text; every other tag (p, div, br, blockquote, pagebreak, ...) separates words
_INLINE_TAGS = frozenset(b"a abbr b big cite code em font i q s small span strike strong sub sup tt u".split())
_HIDDEN_TAGS = frozenset((b"head", b"script", b"style", b"title"))


def _utf8_chars(token: bytes, start: int):
    pos = start
    for ch in token.decode("utf-8", "surrogateescape"):
        size = len(ch.encode("utf-8", "surrogateescape"))
        yield ("�" if "\udc80" <= ch <= "\udcff" else ch), pos
        pos += size


def plain_text_map(markup: bytes) -> tuple[str, array]:
    """Plain text of MOBI HTML and the byte offset in ``markup`` where each character starts.

    Inline tags join text, other tags separate words, head/style/script/title content
    is dropped, entities are decoded, and whitespace runs (including no-break spaces)
    collapse to one space placed at the run's first byte. No leading or trailing space.
    """
    chars: list[str] = []
    offsets = array("I")
    space_at = None
    hidden = None
    for m in _TOKEN.finditer(markup):
        token, start = m.group(), m.start()
        if token[:1] == b"<" and len(token) > 1:
            tag = _TAG_NAME.match(token)
            name = tag.group(2).lower() if tag else b""
            closing = bool(tag and tag.group(1))
            if hidden is not None:
                if closing and name == hidden:
                    hidden = None
                continue
            if name in _HIDDEN_TAGS and not closing and not token.endswith(b"/>"):
                hidden = name
            elif name not in _INLINE_TAGS and space_at is None:
                space_at = start
            continue
        if hidden is not None:
            continue
        decoded = html.unescape(token.decode("ascii")) if token[:1] == b"&" and len(token) > 1 else None
        if decoded is not None and decoded != token.decode("ascii"):
            pieces = ((ch, start) for ch in decoded)
        else:
            pieces = _utf8_chars(token, start)
        for ch, at in pieces:
            if ch.isspace():
                if space_at is None:
                    space_at = at
                continue
            if space_at is not None and chars:
                chars.append(" ")
                offsets.append(space_at)
            space_at = None
            chars.append(ch)
            offsets.append(at)
    return "".join(chars), offsets


def char_index_at(offsets: array, byte_offset: int) -> int:
    """Index of the first plain-text character at or after ``byte_offset``."""
    return bisect_left(offsets, byte_offset)
