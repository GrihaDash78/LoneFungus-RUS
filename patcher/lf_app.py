"""High level reader for a Clickteam Fusion 2.5 (MMF2) `.dat` container.

This module ties `lf_ccn` (container layout) and `lf_crypt` (the MMF2 stream
cipher) together and exposes an `App` object that can decode every chunk of
the archive, including the "compressed and encrypted" chunks that hold the
frame events - which is where the game's dialogue lives.

Chunk data layout by flag
-------------------------
    flag 0 (raw)              data
    flag 1 (compressed)        u32 decSize | u32 compSize | zlib[compSize]
    flag 2 (encrypted)         data
    flag 3 (compressed+encr.)  u32 decSize | X[ u32 compSize | zlib[compSize] ]

For flag 3 the `X` layer is the MMF2 stream cipher.  The cipher is a pure XOR
stream, so `encrypt(plain) == decrypt(plain)` and chunks can be rewritten.
"""
import struct
import sys
import zlib


import lf_ccn
import lf_crypt

FLAG_RAW = lf_ccn.FLAG_RAW
FLAG_COMPRESSED = lf_ccn.FLAG_COMPRESSED
FLAG_ENCRYPTED = lf_ccn.FLAG_ENCRYPTED
FLAG_COMPRESSED_ENCRYPTED = lf_ccn.FLAG_COMPRESSED_ENCRYPTED

# Chunk ids that carry the cipher key material.
CID_NAME = 8740
CID_COPYRIGHT = 8763
CID_EDITOR_FILENAME = 8750


def _first_string(data):
    """Прочитать строку UTF-16LE с нулём на конце из начала данных."""
    end = 0
    while end + 1 < len(data) and not (data[end] == 0 and data[end + 1] == 0):
        end += 2
    return data[:end].decode('utf-16-le', 'replace')


class App(object):
    """A loaded `.dat` archive."""

    def __init__(self, path):
        """Открыть .dat, прочитать заголовок и таблицу чанков, вывести ключ шифра."""
        self.path = path
        self.fh = open(path, 'rb')
        self.header = lf_ccn.read_header(self.fh)
        self.build = self.header['product_build']
        self.chunks = lf_ccn.read_chunks(self.fh, self.header,
                                         load_payload=False)
        self.by_id = {}
        for c in self.chunks:
            self.by_id.setdefault(c.cid, []).append(c)
        self.table = self._derive_key()

    def close(self):
        """Закрыть файл архива."""
        self.fh.close()

    # ------------------------------------------------------------------ key
    def _derive_key(self):
        """Собрать ключ шифра из имени приложения, копирайта и имени редактора."""
        name = self._meta_string(CID_NAME)
        copyright = self._meta_string(CID_COPYRIGHT)
        editor = self._meta_string(CID_EDITOR_FILENAME)
        self.app_name = name
        self.copyright = copyright
        self.editor_filename = editor
        return lf_crypt.make_key(name, copyright, editor, build=self.build)

    def _meta_string(self, cid):
        """Прочитать первую строку служебного чанка с указанным id."""
        chunks = self.by_id.get(cid)
        if not chunks:
            return ''
        chunk = chunks[0]
        data = self.decode(chunk)
        return _first_string(data)

    # -------------------------------------------------------------- payloads
    def payload(self, chunk):
        """Вернуть сырые байты чанка, при необходимости дочитав их с диска."""
        if not chunk.raw:
            lf_ccn.read_payload(self.fh, chunk)
        return chunk.raw

    def decode(self, chunk):
        """Полностью декодировать чанк с учётом всех четырёх флагов."""
        raw = self.payload(chunk)
        return self.decode_data(raw, chunk.flag, chunk.cid)

    def decode_data(self, raw, flag, cid):
        """Распаковать и расшифровать тело чанка по его флагу."""
        if flag == FLAG_RAW:
            return raw
        if flag == FLAG_COMPRESSED:
            dec_size, comp_size = struct.unpack_from('<II', raw, 0)
            return zlib.decompressobj().decompress(raw[8:8 + comp_size])
        if flag == FLAG_ENCRYPTED:
            return lf_crypt.transform_chunk(self.table, bytearray(raw))
        if flag == FLAG_COMPRESSED_ENCRYPTED:
            dec_size = struct.unpack_from('<I', raw, 0)[0]
            body = bytearray(raw[4:])
            if (cid & 1) == 1 and self.build > 284:
                body[0] ^= (cid & 0xFF) ^ ((cid >> 8) & 0xFF)
            body = lf_crypt.transform_chunk(self.table, body)
            comp_size = struct.unpack_from('<I', body, 0)[0]
            return zlib.decompressobj().decompress(bytes(body[4:4 + comp_size]))
        raise SystemExit('unknown chunk flag %d' % flag)

    def encode_data(self, plain, flag, cid, level=9):
        """Упаковать и зашифровать тело чанка; вернуть байты и значение поля размера."""
        if flag == FLAG_RAW:
            return plain, len(plain)
        if flag == FLAG_COMPRESSED:
            blob = zlib.compress(plain, level)
            body = struct.pack('<II', len(plain), len(blob)) + blob
            return body, len(body)
        if flag == FLAG_ENCRYPTED:
            body = lf_crypt.transform_chunk(self.table, bytearray(plain))
            return body, len(body)
        if flag == FLAG_COMPRESSED_ENCRYPTED:
            blob = zlib.compress(plain, level)
            inner = bytearray(struct.pack('<I', len(blob)) + blob)
            inner = bytearray(lf_crypt.transform_chunk(self.table, inner))
            if (cid & 1) == 1 and self.build > 284:
                inner[0] ^= (cid & 0xFF) ^ ((cid >> 8) & 0xFF)
            body = struct.pack('<I', len(plain)) + bytes(inner)
            return body, len(body)
        raise SystemExit('unknown chunk flag %d' % flag)

    # ---------------------------------------------------------------- frames
    def frames(self):
        """Вернуть список чанков кадров (id 13107)."""
        return self.by_id.get(13107, [])

    def subchunks(self, data):
        """Перебрать подчанки кадра: id, флаг, размер, тело и смещение."""
        off = 0
        n = len(data)
        while off + 8 <= n:
            sid, flag, size = struct.unpack_from('<HHI', data, off)
            body = data[off + 8:off + 8 + size]
            yield sid, flag, size, body, off + 8
            off += 8 + size
            if sid == 32639:
                break

    def frame_name(self, frame_chunk):
        """Вернуть человекочитаемое имя кадра из подчанка 13109."""
        data = self.decode(frame_chunk)
        for sid, flag, size, body, off in self.subchunks(data):
            if sid == 13109:
                return _first_string(self.decode_data(body, flag, sid))
        return ''
