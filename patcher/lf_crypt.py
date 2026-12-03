"""MMF2 (Clickteam Fusion) archive encryption.

The app data of a Fusion 2.5+ build is encrypted with a stream cipher that
is keyed from three strings of the app itself: the app name, the copyright
line and the editor file name.  Chunks that are marked "compressed and
encrypted" (chunk flag 3) are decrypted with it.

The cipher is a plain XOR stream, so the very same routine encrypts and
decrypts.  That is what makes it possible to rewrite encrypted chunks.

Ported from CTFAK 2.0 (Core/CTFAK.Core/Memory/Decryption.cs).
"""

MAGIC_CHAR = 54


def key_string(text):
    """Разложить строку на младшие, затем старшие байты, как в CTFAK."""
    out = bytearray()
    for ch in text:
        if ord(ch) & 0xFF:
            out.append(ord(ch) & 0xFF)
        if (ord(ch) >> 8) & 0xFF:
            out.append((ord(ch) >> 8) & 0xFF)
    return bytes(out)


def _rotate(value):
    """Циклически сдвинуть байт вправо на один бит."""
    value &= 0xFF
    return ((value << 7) | (value >> 1)) & 0xFF


def make_key_combined(data):
    """Собрать 256-байтовую таблицу ключа по алгоритму CTFAK."""
    data = bytearray(data)
    data_len = len(data)
    data.extend(b'\x00' * (256 - len(data)))
    last_key_byte = MAGIC_CHAR
    v34 = MAGIC_CHAR
    for i in range(data_len + 1):
        v34 = _rotate(v34)
        data[i] ^= v34
        last_key_byte = (last_key_byte +
                         (data[i] * ((v34 & 1) + 2))) & 0xFF
    data[data_len + 1] = last_key_byte
    return bytes(data[:256])


def init_decryption_table(magic_key, magic_char=MAGIC_CHAR):
    """Построить таблицу расшифровки из магического ключа."""
    table = bytearray(range(256))
    accum = magic_char & 0xFF
    hash_ = magic_char & 0xFF
    never_reset_key = True
    i2 = 0
    key = 0
    for i in range(256):
        hash_ = _rotate(hash_)
        if never_reset_key:
            accum = (accum + (2 if (hash_ & 1) == 0 else 3)) & 0xFF
            accum = (accum * magic_key[key]) & 0xFF
        if hash_ == magic_key[key]:
            hash_ = _rotate(magic_char)
            key = 0
            never_reset_key = False
        i2 = (i2 + ((hash_ ^ magic_key[key]) + table[i])) & 0xFF
        table[i2], table[i] = table[i], table[i2]
        key = (key + 1) & 0xFF
    return bytes(table)


def make_key(name, copyright, editor_filename, build=295):
    """Построить таблицу расшифровки для приложения по его метаданным."""
    if build > 284:
        parts = (name, copyright, editor_filename)
    else:
        parts = (editor_filename, name, copyright)
    blob = b''.join(key_string(p or '') for p in parts)
    return init_decryption_table(make_key_combined(blob))


def transform_chunk(table, chunk):
    """Зашифровать или расшифровать чанк XOR-потоком на месте."""
    if not chunk:
        return b''
    stream = keystream(table, len(chunk))
    value = int.from_bytes(chunk, 'little') ^ int.from_bytes(stream, 'little')
    return value.to_bytes(len(chunk), 'little')


# table -> {'buf': bytearray(256), 'i': int, 'i2': int, 'out': bytearray}
_STREAMS = {}


def keystream(table, length):
    """Сгенерировать первые length байт ключевого потока."""
    state = _STREAMS.get(table)
    if state is None:
        state = _STREAMS[table] = {'buf': bytearray(table), 'i': 0, 'i2': 0,
                                   'out': bytearray()}
    out = state['out']
    if len(out) < length:
        buf = state['buf']
        i = state['i']
        i2 = state['i2']
        have = len(out)
        out.extend(b'\x00' * (length - have))
        for j in range(have, length):
            i = (i + 1) & 0xFF
            i2 = (i2 + buf[i]) & 0xFF
            buf[i2], buf[i] = buf[i], buf[i2]
            out[j] = buf[(buf[i] + buf[i2]) & 0xFF]
        state['i'] = i
        state['i2'] = i2
    return memoryview(out)[:length]

