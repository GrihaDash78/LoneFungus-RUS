"""Replace embedded TrueType fonts in chunk 8793 (and their Font Info entries).

Chunk 8793 ("Fonts") is a flat sequence of blobs::

    u32 decompressed_size | u32 compressed_size | zlib[compressed_size]

Chunk 8792 ("Font Info") holds 96-byte entries; byte 0x5C of each entry is the
offset of its blob inside 8793, and bytes 0x1C..0x5B hold the 64-byte UTF-16
face name.

`build(info, fonts, plan)` rebuilds both chunks.  `plan` maps a blob offset to
``(ttf_bytes, face_name)``; a blob that is not in the plan is kept verbatim.
The TTF's internal name table is rewritten to `face_name` so that GDI lookups
by the name stored in Font Info still succeed.
"""
import io
import struct
import sys
import zlib


import lf_repack

ENTRY = 96
NAME_OFF = 0x1C
NAME_LEN = 64
TAIL_OFF = 0x5C


def rename_font(data, family):
    """Переименовать гарнитуру внутри TTF в заданное имя."""
    from fontTools.ttLib import TTFont

    # recalcTimestamp would stamp head.modified with the current time, which
    # makes two builds of the same sources differ.  Keep the build reproducible.
    f = TTFont(io.BytesIO(data), recalcTimestamp=False)
    sub = None
    for rec in f['name'].names:
        if rec.nameID == 2:
            try:
                sub = rec.toUnicode()
            except Exception:
                sub = None
            break
    ps = family.replace(' ', '')
    for rec in f['name'].names:
        if rec.nameID == 1:
            rec.string = family
        elif rec.nameID == 4:
            rec.string = family + (' ' + sub if sub else '')
        elif rec.nameID == 6:
            rec.string = ps + ('-' + (sub or '').replace(' ', '') if sub else '')
        elif rec.nameID == 16:
            rec.string = family
        elif rec.nameID == 21:
            rec.string = family
    buf = io.BytesIO()
    f.save(buf)
    return buf.getvalue()


def cmap(font_bytes):
    """Вернуть таблицу соответствия символов и глифов шрифта."""
    from fontTools.ttLib import TTFont
    f = TTFont(io.BytesIO(font_bytes))
    return set(f.getBestCmap().keys())


def parse(info, fonts):
    """Разобрать Font Info и вернуть индекс, имя и смещение каждого шрифта."""
    out = []
    for i in range(len(info) // ENTRY):
        base = i * ENTRY
        name = info[base + NAME_OFF:base + NAME_OFF + NAME_LEN].decode(
            'utf-16-le', 'replace').split('\x00')[0]
        tail = struct.unpack_from('<I', info, base + TAIL_OFF)[0]
        out.append((i, name, tail))
    return out


def build(info, fonts, plan):
    """Пересобрать чанки Font Info и Fonts с новыми шрифтами."""
    entries = parse(info, fonts)
    info = bytearray(info)

    blobs = {}
    out = bytearray()
    for tail in sorted({t for _, _, t in entries}):
        dec, comp = struct.unpack_from('<II', fonts, tail)
        ttf = zlib.decompress(fonts[tail + 8:tail + 8 + comp])
        if tail in plan:
            ttf, _face = plan[tail]
        blobs[tail] = (len(out), ttf)
        blob = zlib.compress(ttf, 9)
        out += struct.pack('<II', len(ttf), len(blob)) + blob

    for i, name, tail in entries:
        base = i * ENTRY
        new_tail, ttf = blobs[tail]
        struct.pack_into('<I', info, base + TAIL_OFF, new_tail)
        face = plan[tail][1] if tail in plan else name
        raw = face.encode('utf-16-le')[:NAME_LEN - 2]
        struct.pack_into('<%ds' % NAME_LEN, info, base + NAME_OFF,
                         raw + b'\x00' * (NAME_LEN - len(raw)))
    return bytes(info), bytes(out)
