"""Repack Lone Fungus .dat with edits to the 2.5+ object-data chunks.

Two pieces of the format matter for writing:

*   chunk 8790 holds 7232 records ``[u32 decSize][u32 compSize][zlib data]``
    (one per object); chunk 8791 holds 7232 u32 offsets that point at the
    start of each record, relative to the start of 8790's body.  The offsets
    must be rewritten whenever a record changes size.

*   chunk 8770 ("Protection", flag 2, 4 bytes) holds a 32-bit checksum of the
    byte range that starts at the header of chunk 8751 (0x222F) and ends at
    the header of chunk 8770 (0x2242) itself.  The game refuses to start when
    it does not match.  The checksum is computed over little-endian u32 words
    (the tail bytes byte-wise) with

        s = rotl32(s, 1) + word      (mod 2^32)
        result = s ^ 0xD

    and the 4-byte result is stored encrypted with the app cipher.

Public helpers:
    read_blocks(app)            -> list of bytearray (decompressed blocks)
    build_body(blocks, level=9) -> (body, offsets)
    checksum(buf)               -> int
    rebuild(src, dst, ...)      -> writes a patched archive
"""
import io
import os
import struct
import sys
import zlib


import lf_app
import lf_ccn
import lf_crypt

CHUNK_PROPS = 8790        # 0x2256  2.5+ object properties (compressed records)
CHUNK_INDEX = 8791        # 0x2257  record offsets into CHUNK_PROPS
CHUNK_PROTECT = 8770      # 0x2242  protection chunk holding the checksum
CHUNK_CS_START = 8751     # 0x222F  first chunk covered by the checksum


def read_blocks(app):
    """Распаковать все записи чанка 8790 и вернуть список блоков."""
    c = app.by_id[CHUNK_PROPS][0]
    app.fh.seek(c.data_off)
    body = app.fh.read(c.size)
    blocks = []
    off = 0
    while off + 8 <= len(body):
        dec, comp = struct.unpack_from('<II', body, off)
        blocks.append(bytearray(zlib.decompress(body[off + 8:off + 8 + comp])))
        off += 8 + comp
    if off != len(body):
        raise ValueError('chunk 8790 has %d trailing bytes' % (len(body) - off))
    return blocks


def build_body(blocks, level=9):
    """Сжать блоки и вернуть тело чанка 8790 вместе с таблицей смещений."""
    body = bytearray()
    offsets = []
    for b in blocks:
        offsets.append(len(body))
        blob = zlib.compress(bytes(b), level)
        body += struct.pack('<II', len(b), len(blob))
        body += blob
    return bytes(body), offsets


def checksum(buf):
    """Посчитать 32-битную защитную сумму игры по буферу."""
    n = len(buf)
    n4 = n >> 2
    s = 0
    off = 0
    for _ in range(n4):
        v = struct.unpack_from('<I', buf, off)[0]
        off += 4
        s = (((s << 1) | (s >> 31)) & 0xFFFFFFFF)
        s = (s + v) & 0xFFFFFFFF
    for _ in range(n & 3):
        s = (((s << 1) | (s >> 31)) & 0xFFFFFFFF)
        s = (s + buf[off]) & 0xFFFFFFFF
        off += 1
    return s ^ 0xD


def rebuild(src, dst, body=None, offsets=None, replace=None, replace_index=None):
    """Скопировать файл, заменить указанные чанки и пересчитать защитную сумму."""
    replace = replace or {}
    replace_index = replace_index or {}
    with open(src, 'rb') as f:
        raw = f.read()
    header = lf_ccn.read_header(io.BytesIO(raw))
    chunks = lf_ccn.read_chunks(io.BytesIO(raw), header, load_payload=False)

    out = bytearray(raw[:header['chunks_off']])
    cs_start = None
    cs_end = None
    protect_data_off = None
    protect_plain_len = 4

    for c in chunks:
        data = raw[c.data_off:c.data_off + c.size]
        if c.cid == CHUNK_PROPS and body is not None:
            data = body
        elif c.cid == CHUNK_INDEX and offsets is not None:
            data = struct.pack('<%dI' % len(offsets), *offsets)
        elif c.cid == CHUNK_PROTECT:
            protect_plain_len = len(data)
            data = b'\x00' * len(data)     # placeholder, filled in below
        elif c.index in replace_index:
            data = replace_index[c.index]
        elif c.cid in replace:
            data = replace[c.cid]

        hdr_off = len(out)
        if c.cid == CHUNK_CS_START:
            cs_start = hdr_off
        if c.cid == CHUNK_PROTECT:
            cs_end = hdr_off
            protect_data_off = hdr_off + 8

        out += struct.pack('<HHI', c.cid, c.flag, len(data))
        out += data

    if cs_start is None or cs_end is None or protect_data_off is None:
        raise ValueError('checksum anchors not found')

    value = checksum(bytes(out[cs_start:cs_end]))

    app = lf_app.App(src)
    table = app.table
    app.close()
    enc = lf_crypt.transform_chunk(table, bytearray(struct.pack('<I', value)))
    if protect_plain_len != 4:
        raise ValueError('unexpected protection chunk length %d' % protect_plain_len)
    out[protect_data_off:protect_data_off + 4] = enc

    with open(dst, 'wb') as f:
        f.write(out)
    return len(out), value


def main():
    """Пересобрать файл из командной строки без изменений, чтобы проверить формат."""
    src = sys.argv[1] if len(sys.argv) > 1 else \
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'Lone Fungus original.dat')
    dst = sys.argv[2] if len(sys.argv) > 2 else src + '.new'

    app = lf_app.App(src)
    blocks = read_blocks(app)
    app.close()
    print('blocks: %d' % len(blocks))

    body, offsets = build_body(blocks, 9)
    print('body: %d bytes' % len(body))

    total, value = rebuild(src, dst, body, offsets)
    print('wrote %s (%d bytes) checksum=0x%08X' % (dst, total, value))


if __name__ == '__main__':
    main()
