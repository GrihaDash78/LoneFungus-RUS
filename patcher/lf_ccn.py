"""Reader/writer for Clickteam Fusion 2.5 (MMF2) `.dat` containers.

Container layout (CCN = Clickteam Chunked Notation)
--------------------------------------------------
    file[0 .. 31]    EXE preamble ("wwww" + ...).  Present when the app data
                     was saved next to the runtime; skipped by the reader.
    file[32 .. 47]   "PAMU"
                     u16 runtimeVersion
                     u16 runtimeSubVersion
                     u32 productVersion
                     u32 productBuild
    then chunks, back to back, until EOF:

        u16 id          chunk type (see CHUNK_NAMES)
        u16 flag        0 = raw, 1 = zlib, 2 = encrypted, 3 = zlib + encrypted
        u32 size        number of bytes of chunk data that follow
        byte data[size]

    For flag 1 the chunk data is
        u32 decompressedSize
        u32 compressedSize
        byte zlib[compressedSize]
    and therefore `size == 8 + compressedSize`.

Every chunk is self describing: the reader never needs to guess a length from
the contents, so a chunk can be re-written after patching as long as the
`size` field in its own header is updated.

Commands
--------
    python lf_ccn.py list     <dat> [out.tsv]
    python lf_ccn.py dump     <dat> <chunk-index> <out.bin>
    python lf_ccn.py strings  <dat> [out.tsv]
    python lf_ccn.py hex       <dat> <file-offset> [length]
"""
import binascii
import os
import struct
import sys
import zlib

CCN_HEADER_OFF = 32
CCN_HEADER_LEN = 16
PREAMBLE_LEN = 32

FLAG_RAW = 0
FLAG_COMPRESSED = 1
FLAG_ENCRYPTED = 2
FLAG_COMPRESSED_ENCRYPTED = 3

CHUNK_NAMES = {
    4386: "Preview", 8738: "Mini-Header", 8739: "Header", 8740: "Name",
    8741: "Author", 8742: "Menu", 8743: "Extension Path", 8744: "Extensions",
    8745: "Frame Items", 8746: "Global Events", 8747: "Frame Handles",
    8748: "Extension Data", 8749: "Additional Extension",
    8750: "App Editor-Filename", 8751: "App Target-Filename", 8752: "App Docs",
    8753: "Other Extensions", 8754: "Global Values", 8755: "Global Strings",
    8756: "Extension List", 8757: "Icon 16x16", 8758: "Is Demo",
    8759: "Serial Number", 8760: "Binary Files", 8761: "Menu Images",
    8762: "About Text", 8763: "Copyright", 8764: "Global Value Names",
    8765: "Global String Names", 8766: "Movement Extensions",
    8767: "Frame Items 2", 8768: "Exe Only", 8770: "Protection",
    8771: "Shaders", 8773: "Extended Header", 8774: "Spacer",
    8775: "Frame Offset", 8776: "Ad Mob ID", 8779: "Android Menu",
    8787: "2.5+ Object Headers", 8788: "2.5+ Object Names",
    8789: "2.5+ Object Shaders", 8790: "2.5+ Object Properties",
    8792: "Font Info", 8793: "Fonts", 8794: "Shaders",
    13107: "Frame", 13108: "Frame Header", 13109: "Frame Name",
    13110: "Frame Password", 13111: "Frame Palette",
    13112: "Frame Item Instances", 13113: "Frame Fade In Frame",
    13114: "Frame Fade Out Frame", 13115: "Frame Fade In",
    13116: "Frame Fade Out", 13117: "Frame Events", 13118: "Frame Play Header",
    13119: "Additional Frame Item", 13120: "Additional Frame Item Instance",
    13121: "Frame Layers", 13122: "Frame Virtual Rect",
    13123: "Demo File Path", 13124: "Random Seed", 13125: "Frame Layer Effects",
    13126: "Blu-Ray Frame Options", 13127: "Mvt Timer Base",
    13128: "Mosiac Image Table", 13129: "Frame Effects",
    13130: "Frame iPhone Options", 17476: "Object Info Header",
    17477: "Object Info Name", 17478: "Object Common",
    17479: "Unknown Object Chunk", 17480: "Object Effects",
    17664: "Object Shapes", 21845: "Image Handles", 21846: "Font Handles",
    21847: "Sound Handles", 21848: "Music Handles", 26213: "Bank Offsets",
    26214: "Images", 26215: "Fonts", 26216: "Sounds", 26217: "Music",
    32494: "Fusion 3 Seed", 32639: "Last Chunk",
}


class Chunk(object):
    __slots__ = ('index', 'cid', 'flag', 'hdr_off', 'data_off', 'size',
                 'dec_size', 'comp_size', 'raw', 'dec')

    def __init__(self, index, cid, flag, hdr_off, data_off, size,
                 dec_size, comp_size, raw):
        """Заполнить поля чанка: id, флаг, смещения и размеры."""
        self.index = index
        self.cid = cid
        self.flag = flag
        self.hdr_off = hdr_off      # file offset of the u16 id
        self.data_off = data_off    # file offset of the chunk data
        self.size = size            # value of the u32 size field
        self.dec_size = dec_size    # decompressed size (flag 1)
        self.comp_size = comp_size  # compressed size (flag 1)
        self.raw = raw              # chunk data as stored in the file
        self.dec = None             # decompressed bytes, filled on demand

    @property
    def name(self):
        """Вернуть понятное имя типа чанка или UNKNOWN-<id>."""
        return CHUNK_NAMES.get(self.cid, 'UNKNOWN-%d' % self.cid)

    def __repr__(self):
        """Короткое представление чанка для отладки."""
        return '<chunk %d id=%d %s flag=%d hdr=%d data=%d size=%d>' % (
            self.index, self.cid, self.name, self.flag, self.hdr_off,
            self.data_off, self.size)


def read_header(fh):
    """Прочитать преамбулу и заголовок PAMU, вернуть словарь с версиями."""
    fh.seek(0)
    preamble = fh.read(PREAMBLE_LEN)
    magic = fh.read(4)
    if magic != b'PAMU':
        raise SystemExit('not a CCN container: magic %r' % magic)
    runtime_version, runtime_sub = struct.unpack('<HH', fh.read(4))
    product_version, product_build = struct.unpack('<II', fh.read(8))
    return {
        'preamble': preamble,
        'runtime_version': runtime_version,
        'runtime_subversion': runtime_sub,
        'product_version': product_version,
        'product_build': product_build,
        'chunks_off': CCN_HEADER_OFF + CCN_HEADER_LEN,
    }


def read_chunks(fh, header=None, load_payload=True):
    """Пройти таблицу чанков и вернуть их список; при load_payload=False тела читаются отдельно."""
    if header is None:
        header = read_header(fh)
    chunks = []
    off = header['chunks_off']
    fh.seek(0, 2)
    end = fh.tell()
    while off + 8 <= end:
        fh.seek(off)
        head = fh.read(8)
        if len(head) < 8:
            break
        cid, flag, size = struct.unpack('<HHI', head)
        data_off = off + 8
        if data_off + size > end:
            # Truncated final chunk: keep it but clamp.
            size = max(0, end - data_off)
        raw = b''
        if load_payload:
            raw = fh.read(size)
        dec_size = comp_size = None
        if flag == FLAG_COMPRESSED and load_payload and len(raw) >= 8:
            dec_size, comp_size = struct.unpack_from('<II', raw, 0)
        chunks.append(Chunk(len(chunks), cid, flag, off, data_off, size,
                            dec_size, comp_size, raw))
        off = data_off + size
        if cid == 32639:      # "Last Chunk"
            break
    return chunks


def read_payload(fh, chunk):
    """Дочитать тело чанка с диска, если оно не было загружено сразу."""
    fh.seek(chunk.data_off)
    chunk.raw = fh.read(chunk.size)
    if chunk.flag == FLAG_COMPRESSED and len(chunk.raw) >= 8:
        chunk.dec_size, chunk.comp_size = struct.unpack_from('<II', chunk.raw, 0)
    return chunk.raw


def chunk_decoded(chunk):
    """Вернуть содержимое чанка без zlib-слоя."""
    if chunk.dec is not None:
        return chunk.dec
    if chunk.flag == FLAG_RAW:
        chunk.dec = chunk.raw
    elif chunk.flag == FLAG_COMPRESSED:
        dec_size, comp_size = struct.unpack_from('<II', chunk.raw, 0)
        chunk.dec = zlib.decompressobj().decompress(chunk.raw[8:8 + comp_size])
    else:
        raise SystemExit('chunk %d (%s): flag %d not supported'
                         % (chunk.cid, chunk.name, chunk.flag))
    return chunk.dec


def encode_chunk(dec, flag):
    """Упаковать данные чанка; вернуть байты тела и значение поля размера."""
    if flag == FLAG_RAW:
        return dec, len(dec)
    if flag == FLAG_COMPRESSED:
        blob = zlib.compress(dec, 9)
        return struct.pack('<II', len(dec), len(blob)) + blob, 8 + len(blob)
    raise SystemExit('cannot encode flag %d' % flag)


def find_strings(data, min_len=2):
    """Найти строки UTF-16LE с нулём на конце и вернуть их смещения и текст."""
    n = len(data)
    i = 0
    while i + 4 <= n:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] != 0:
            start = i
            j = i
            while j + 1 < n:
                if data[j] == 0 and data[j + 1] == 0:
                    break
                j += 2
            if j > start:
                try:
                    text = data[start:j].decode('utf-16-le')
                except UnicodeDecodeError:
                    text = None
                if text and len(text) >= min_len and text.isprintable():
                    yield start, text
            i = j + 2
        else:
            i += 2


def cmd_list(argv):
    """Команда list: вывести таблицу чанков в консоль или TSV-файл."""
    dat = argv[0]
    out = argv[1] if len(argv) > 1 else None
    with open(dat, 'rb') as fh:
        header = read_header(fh)
        chunks = read_chunks(fh, header)
    lines = []
    lines.append('# CCN header: runtime %d.%d product %d build %d'
                 % (header['runtime_version'], header['runtime_subversion'],
                    header['product_version'], header['product_build']))
    lines.append('# index\tid\tname\tflag\thdr_off\tdata_off\tsize'
                 '\tdec_size\tcomp_size')
    for c in chunks:
        lines.append('%d\t%d\t%s\t%d\t%d\t%d\t%d\t%s\t%s'
                     % (c.index, c.cid, c.name, c.flag, c.hdr_off,
                        c.data_off, c.size,
                        c.dec_size if c.dec_size is not None else '',
                        c.comp_size if c.comp_size is not None else ''))
    text = '\n'.join(lines) + '\n'
    if out:
        with open(out, 'w', encoding='utf-8') as fh:
            fh.write(text)
        print('wrote %s (%d chunks)' % (out, len(chunks)))
    else:
        sys.stdout.write(text)
    return 0


def cmd_dump(argv):
    """Команда dump: распаковать чанк по индексу в отдельный файл."""
    dat, idx, out = argv[0], int(argv[1]), argv[2]
    with open(dat, 'rb') as fh:
        header = read_header(fh)
        chunks = read_chunks(fh, header)
    chunk = chunks[idx]
    data = chunk_decoded(chunk)
    with open(out, 'wb') as fh:
        fh.write(data)
    print('chunk %d (%s) decoded %d bytes -> %s'
          % (idx, chunk.name, len(data), out))
    return 0


def cmd_hex(argv):
    """Команда hex: показать дамп файла по смещению."""
    dat = argv[0]
    off = int(argv[1])
    length = int(argv[2]) if len(argv) > 2 else 256
    with open(dat, 'rb') as fh:
        fh.seek(off)
        data = fh.read(length)
    for i in range(0, len(data), 16):
        row = data[i:i + 16]
        hexs = ' '.join('%02x' % b for b in row)
        txt = ''.join(chr(b) if 32 <= b < 127 else '.' for b in row)
        print('%08x  %-47s  %s' % (off + i, hexs, txt))
    return 0


def cmd_strings(argv):
    """Команда strings: собрать все строки из декодируемых чанков."""
    dat = argv[0]
    out = argv[1] if len(argv) > 1 else None
    rows = []
    with open(dat, 'rb') as fh:
        header = read_header(fh)
        chunks = read_chunks(fh, header)
        for c in chunks:
            if c.flag not in (FLAG_RAW, FLAG_COMPRESSED):
                continue
            try:
                data = chunk_decoded(c)
            except Exception:
                continue
            for off, text in find_strings(data):
                rows.append((c.index, c.cid, c.name, off, text))
    lines = ['# chunk_index\tchunk_id\tchunk_name\toffset\ttext']
    for r in rows:
        lines.append('%d\t%d\t%s\t%d\t%s' % (r[0], r[1], r[2], r[3],
                                             r[4].replace('\t', ' ')))
    text = '\n'.join(lines) + '\n'
    if out:
        with open(out, 'w', encoding='utf-8') as fh:
            fh.write(text)
        print('wrote %s (%d strings)' % (out, len(rows)))
    else:
        sys.stdout.write(text)
    return 0


def cmd_find(argv):
    """Команда find: найти строку в UTF-16LE или ASCII во всех чанках."""
    dat = argv[0]
    needle = argv[1]
    encs = []
    if needle.startswith('u16:'):
        encs.append(('u16', needle[4:].encode('utf-16-le')))
    elif needle.startswith('ascii:'):
        encs.append(('ascii', needle[6:].encode('ascii', 'replace')))
    else:
        encs.append(('u16', needle.encode('utf-16-le')))
        encs.append(('ascii', needle.encode('utf-8', 'replace')))
    with open(dat, 'rb') as fh:
        header = read_header(fh)
        chunks = read_chunks(fh, header)
        for c in chunks:
            if c.flag not in (FLAG_RAW, FLAG_COMPRESSED):
                continue
            try:
                data = chunk_decoded(c)
            except Exception:
                continue
            for label, blob in encs:
                start = 0
                while True:
                    hit = data.find(blob, start)
                    if hit < 0:
                        break
                    print('chunk %d (%s id=%d) %s offset %d'
                          % (c.index, c.name, c.cid, label, hit))
                    start = hit + 1
    return 0


COMMANDS = {
    'list': cmd_list,
    'dump': cmd_dump,
    'hex': cmd_hex,
    'strings': cmd_strings,
    'find': cmd_find,
}


def main(argv):
    """Выбрать команду по первому аргументу и выполнить её."""
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd not in COMMANDS:
        print('unknown command %r' % cmd)
        return 2
    return COMMANDS[cmd](argv[1:])


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
