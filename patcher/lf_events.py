"""Read and rewrite the string parameters of the per-frame event chunks.

Every frame chunk (cid 13107) contains a sub chunk 13117 with the event
program.  Inside it, actions carry "string" parameters (code 45) whose layout
for the simple form is::

    i16 size        total size of the parameter, including this header
    i16 code        45
    u16 0000
    u16 ffff
    u16 0300
    u16 len         2 * len(text) + 8
    UTF-16LE text   not NUL terminated
    6 zero bytes

which means ``size == 4 + 8 + 2*len(text) + 6``.

Rewriting one of those strings changes the size of the parameter, the action
that owns it (u16), the event group (i16, negative) and the ERev block (u32).
`rewrite` does all of that and returns the new event chunk.

Public helpers:
    walk(plain)                  -> list of spans (see below)
    rewrite(plain, mapping)      -> (new_plain, applied, skipped)
    rebuild_frames(app, mapping) -> {frame_chunk_index: new_frame_body}
"""
import bisect
import collections
import struct
import sys


import lf_app
import lf_extract_events as E

CODE_STRING = 45


# --------------------------------------------------------------- parsing
def walk(plain):
    """Разобрать событийный блок и вернуть список найденных диапазонов."""
    spans = []
    r = E.Reader(plain)
    n = len(plain)
    try:
        while r.pos + 4 <= n:
            ident = r.read_ascii(4)
            if ident == 'ER>>':
                r.read_s16(); r.read_s16(); r.read_s16()
                for _ in range(17):
                    r.read_s16()
                qcount = r.read_s16()
                for _ in range(qcount):
                    r.read_u16(); r.read_s16()
            elif ident == 'ERes':
                r.read_u32()
            elif ident == 'ERev':
                size_pos = r.tell()
                size = r.read_u32()
                start = r.tell()
                end = min(start + size, n)
                spans.append(('erev', start, end, size_pos))
                while r.pos < end:
                    gstart = r.pos
                    try:
                        gsize = r.read_s16()
                    except Exception:
                        break
                    if gsize == 0:
                        break
                    gend = gstart + (-gsize)
                    if gend > end or gend <= gstart:
                        break
                    spans.append(('group', gstart, gend, gsize))
                    num_cond = r.read_u8(); num_act = r.read_u8()
                    try:
                        r.read_u16(); r.read_s16(); r.read_s32(); r.read_s32()
                    except Exception:
                        break
                    for _ in range(num_cond):
                        try:
                            astart = r.pos
                            asize = r.read_u16()
                            aend = astart + asize
                            if aend > end or aend <= astart:
                                raise struct.error('bad')
                            r.read_s16(); r.read_s16(); r.read_u16(); r.read_s16()
                            r.read_s8(); r.read_s8(); npar = r.read_u8(); r.read_u8()
                            spans.append(('cond', astart, aend, asize))
                            for _ in range(npar):
                                pstart = r.pos
                                psize = r.read_s16()
                                pcode = r.read_s16()
                                if psize < 4 or pstart + psize > aend:
                                    raise struct.error('bad')
                                spans.append(('param', pstart, pstart + psize, pcode))
                                r.pos += psize
                            r.pos = aend
                        except Exception:
                            break
                    for _ in range(num_act):
                        try:
                            astart = r.pos
                            asize = r.read_u16()
                            aend = astart + asize
                            if aend > end or aend <= astart:
                                raise struct.error('bad')
                            r.read_s16(); r.read_s16(); r.read_u16(); r.read_s16()
                            r.read_s8(); r.read_s8(); npar = r.read_u8(); r.read_u8()
                            spans.append(('act', astart, aend, asize))
                            for _ in range(npar):
                                pstart = r.pos
                                psize = r.read_s16()
                                pcode = r.read_s16()
                                if psize < 4 or pstart + psize > aend:
                                    raise struct.error('bad')
                                spans.append(('param', pstart, pstart + psize, pcode))
                                r.pos += psize
                            r.pos = aend
                        except Exception:
                            break
                    r.pos = gend
                r.pos = end
            elif ident == 'ERop':
                r.read_u32()
            elif ident == '<<ER':
                break
            else:
                break
    except Exception:
        pass
    return spans


def _walk_groups(plain, r, start, end, spans):
    """Пройти группы событий и собрать диапазоны действий и параметров."""
    r.seek(start)
    while r.tell() < end:
        gstart = r.tell()
        try:
            gsize = r.read_s16()
        except struct.error:
            break
        if gsize == 0:
            break
        gend = gstart + (-gsize)
        if gend > end:
            break
        spans.append(('group', gstart, gend, gsize))
        try:
            num_cond = r.read_u8()
            num_act = r.read_u8()
            r.read_u16(); r.read_s16(); r.read_s32(); r.read_s32()
            for _ in range(num_cond):
                _walk_action(plain, r, 'cond', spans, end)
            for _ in range(num_act):
                _walk_action(plain, r, 'act', spans, end)
        except struct.error:
            pass
        r.seek(gend)


def _walk_action(plain, r, kind, spans, limit):
    """Разобрать одно действие или условие и добавить его параметры в список."""
    astart = r.tell()
    asize = r.read_u16()
    aend = astart + asize
    if aend > limit:
        raise struct.error('action past end')
    r.read_s16(); r.read_s16(); r.read_u16(); r.read_s16()
    r.read_s8(); r.read_s8(); npar = r.read_u8(); r.read_u8()
    spans.append((kind, astart, aend, asize))
    for _ in range(npar):
        pstart = r.tell()
        psize = r.read_s16()
        pcode = r.read_s16()
        if psize < 4 or pstart + psize > aend:
            raise struct.error('param past action end')
        spans.append(('param', pstart, pstart + psize, pcode))
        r.seek(pstart + psize)
    r.seek(aend)


def simple_text(plain, pstart, pend):
    """Вернуть текст параметра с кодом 45 или None, если его нет."""
    if pend - pstart < 10:
        return None
    payload = plain[pstart + 4:pend]
    idx = payload.find(b'\xff\xff\x03\x00')
    if idx < 0:
        return None
    if idx + 10 >= len(payload):
        return None
    # try standard read
    try:
        txt = E.read_string_param(plain, pstart + 4 + idx + 8)
        if txt and txt.isprintable():
            return txt
    except Exception:
        pass
    return None


# ------------------------------------------------------------- rewriting
def rewrite_fixed(plain, mapping):
    """Заменить строки, не меняя размеров параметров; вернуть текст, применённые и пропущенные."""
    if not plain or not mapping:
        return plain, [], []

    enc = {k: v.encode('utf-16-le') for k, v in mapping.items()}
    if not any(k.encode('utf-16-le') in plain for k in mapping):
        return plain, [], []

    out = bytearray(plain)
    applied = []
    skipped = []

    # in-place pass over every code-45 param
    for _size_off, start, end in _iter_erev(plain):
        r = E.Reader(plain)
        r.seek(start)
        while r.tell() < end:
            gstart = r.tell()
            gsize = r.read_s16()
            if gsize == 0:
                break
            gend = gstart - gsize
            if gend <= gstart or gend > end:
                break
            nc = r.read_u8(); na = r.read_u8()
            r.read_u16(); r.read_s16(); r.read_s32(); r.read_s32()
            for _ in range(nc):
                cstart = r.tell(); csize = r.read_u16(); cend = cstart + csize
                if cend > gend or cend <= cstart:
                    break
                r.read_s16(); r.read_s16(); r.read_u16(); r.read_s16()
                r.read_s8(); r.read_s8(); npar = r.read_u8(); r.read_u8(); r.read_u16()
                for _ in range(npar):
                    pstart = r.tell(); psize = r.read_s16(); pcode = r.read_s16()
                    if not (4 <= psize <= 0x7FFF) or pstart + psize > cend:
                        break
                    if pcode == 45:
                        _fill_fixed(out, plain, pstart, psize, enc, applied, skipped)
                    r.seek(pstart + psize)
                r.seek(cend)
            for _ in range(na):
                astart = r.tell(); asize = r.read_u16(); aend = astart + asize
                if aend > gend or aend <= astart:
                    break
                r.read_s16(); r.read_s16(); r.read_u16(); r.read_s16()
                r.read_s8(); r.read_s8(); npar = r.read_u8(); r.read_u8()
                for _ in range(npar):
                    pstart = r.tell(); psize = r.read_s16(); pcode = r.read_s16()
                    if not (4 <= psize <= 0x7FFF) or pstart + psize > aend:
                        break
                    if pcode == 45:
                        _fill_fixed(out, plain, pstart, psize, enc, applied, skipped)
                    r.seek(pstart + psize)
                r.seek(aend)
            r.seek(gend)

    return bytes(out), applied, skipped


def _fill_fixed(out, plain, pstart, psize, enc, applied, skipped):
    """Заменить одну строку параметра на месте, сохранив его размер."""
    payload = plain[pstart + 4:pstart + psize]
    idx = payload.find(b'\xff\xff\x03\x00')
    if idx != 2:
        return
    ln = struct.unpack_from('<H', payload, idx + 4)[0]
    if ln < 8 or (ln - 8) % 2:
        return
    nchars = (ln - 8) // 2
    try:
        txt = payload[idx + 6:idx + 6 + 2 * nchars].decode('utf-16-le')
    except Exception:
        return
    if txt not in enc or txt == '':
        return
    new = enc[txt]
    if len(new) // 2 > nchars:
        skipped.append(('too-long', txt))
        return
    old_bytes = txt.encode('utf-16-le')
    if old_bytes == new:
        return
    base = pstart + 4 + idx
    struct.pack_into('<H', out, base + 4, len(new) + 8)
    out[base + 6:base + 6 + len(new)] = new
    # blank out the rest of the *old* text so no stale characters remain;
    # never touch the terminator/padding or anything beyond this parameter
    stale = 2 * nchars - len(new)
    if stale > 0:
        out[base + 6 + len(new):base + 6 + len(new) + stale] = b'\x00' * stale
    applied.append((pstart, txt, new.decode('utf-16-le')))


def _skip_header(r):
    """Пропустить заголовок ER>> в потоке событий."""
    r.read_s16(); r.read_s16(); r.read_s16()
    for _ in range(17):
        r.read_s16()
    qcount = r.read_s16()
    for _ in range(qcount):
        r.read_u16(); r.read_s16()


def _iter_erev(plain):
    """Перебрать блоки ERev, возвращая смещение размера, начало и конец."""
    r = E.Reader(plain)
    n = len(plain)
    while r.pos + 4 <= n:
        ident = r.read_ascii(4)
        if ident == 'ER>>':
            _skip_header(r)
        elif ident == 'ERes':
            r.read_u32()
        elif ident == 'ERev':
            size_off = r.tell()
            size = r.read_u32()
            start = r.tell()
            end = start + size
            if end > n or size <= 0:
                raise ValueError('bad ERev size at %d' % size_off)
            yield size_off, start, end
            r.seek(end)
        elif ident == 'ERop':
            r.read_u32()
        elif ident == '<<ER':
            return
        else:
            raise ValueError('unexpected marker %r at %d' % (ident, r.pos - 4))
    if r.pos != n:
        raise ValueError('trailing bytes at %d' % r.pos)


def check(plain):
    """Вернуть список структурных ошибок событийного блока; пусто — всё в порядке."""
    problems = []
    try:
        blocks = list(_iter_erev(plain))
    except Exception as exc:
        return ['stream: %s' % exc]
    buf = plain
    unpack_h = struct.Struct('<h').unpack_from
    unpack_H = struct.Struct('<H').unpack_from
    for size_off, start, end in blocks:
        pos = start
        try:
            while pos < end:
                cur = pos
                gsize = unpack_h(buf, pos)[0]
                pos += 2
                if gsize == 0:
                    break
                gend = cur - gsize
                if gend <= cur or gend > end:
                    problems.append('group at %d (size %d)' % (cur, gsize))
                    break
                nc = buf[pos]
                na = buf[pos + 1]
                pos += 14                 # counts + u16, s16, s32, s32
                for _ in range(nc + na):
                    astart = pos
                    asize = unpack_H(buf, pos)[0]
                    aend = astart + asize
                    if asize < 12 or aend > gend:
                        raise ValueError('action at %d size %d' % (astart, asize))
                    npar = buf[astart + 12]
                    pos = astart + 14
                    for _ in range(npar):
                        pstart = pos
                        psize = unpack_h(buf, pstart)[0]
                        if psize < 4 or pstart + psize > aend:
                            raise ValueError('param at %d size %d' % (pstart, psize))
                        pos = pstart + psize
                    pos = aend
                pos = gend
            if pos != end:
                problems.append('block %d ends at %d' % (size_off, pos))
        except Exception as exc:
            problems.append('block %d: %s' % (size_off, exc))
    return problems


def rewrite(plain, mapping, present=None):
    """Заменить строки code-45 по таблице и пересчитать размеры действий, групп и блоков ERev."""
    n = len(plain)
    if not plain or not mapping:
        return plain, [], []

    # fast bail-out: a string can only be replaced when its bytes are present.
    # Scanning the block once per key dominated the build time, so callers that
    # already walked the block pass its texts in.
    if present is not None:
        if not (present & mapping.keys()):
            return plain, [], []
    elif not any(old.encode('utf-16-le') in plain for old in mapping):
        return plain, [], []

    edits = []
    applied = []
    skipped = []
    # containers recorded by the sequential scan: start -> [end, delta]
    acts = {}
    groups = {}
    erevs = {}

    def try_read(pstart, psize):
        """Прочитать текст параметра code-45 по его раскладке."""
        try:
            payload = plain[pstart + 4:pstart + psize]
            idx = payload.find(b'\xff\xff\x03\x00')
            if idx < 0:
                return None
            ln = struct.unpack_from('<H', payload, idx + 4)[0]
            if ln < 8 or (ln - 8) % 2:
                return None
            nchars = (ln - 8) // 2
            start = idx + 6
            if start + 2 * nchars > len(payload):
                return None
            txt = payload[start:start + 2 * nchars].decode('utf-16-le')
            if txt and txt.isprintable():
                return txt
        except Exception:
            pass
        return None

    def replace_param(pstart, psize, oldtxt, newtxt):
        """Собрать новый параметр с тем же кодом и заменённым текстом."""
        payload = bytearray(plain[pstart + 4:pstart + psize])
        idx = payload.find(b'\xff\xff\x03\x00')
        if idx < 0:
            return False
        ln = struct.unpack_from('<H', payload, idx + 4)[0]
        if ln < 8:
            return False
        tail = bytes(payload[idx + 6 + (ln - 8):])   # NUL terminator + padding
        struct.pack_into('<H', payload, idx + 4, 2 * len(newtxt) + 8)
        body = bytes(payload[:idx + 6]) + newtxt.encode('utf-16-le') + tail
        newparam = struct.pack('<hh', 4 + len(body), 45) + body
        if len(newparam) > 0x7FFF:
            skipped.append(('too-long', oldtxt))
            return False
        edits.append((pstart, pstart + psize, newparam))
        applied.append((pstart, oldtxt, newtxt))
        return True

    # direct scan over all ERev blocks; every edited string remembers the
    # action, group and ERev block that contain it so their sizes can be fixed.
    # The fields are read with struct.unpack_from instead of the E.Reader
    # methods: the walk touches every parameter of every program (millions of
    # them), and a method call per field dominated the build time.
    buf = plain
    unpack_h = struct.Struct('<h').unpack_from
    unpack_H = struct.Struct('<H').unpack_from
    unpack_hh = struct.Struct('<hh').unpack_from
    try:
        blocks = list(_iter_erev(plain))
    except Exception:
        blocks = []
    for size_pos, start_pos, endp in blocks:
        pos = start_pos
        while pos < endp:
            try:
                gstart = pos
                gsize = unpack_h(buf, pos)[0]
                if gsize == 0:
                    break
                gend = gstart - gsize
                if gend > endp or gend <= gstart:
                    break
                num_cond = buf[gstart + 2]
                num_act = buf[gstart + 3]
                pos = gstart + 16
                for ci in range(num_cond):
                    cstart = pos
                    csize = unpack_H(buf, pos)[0]
                    cend = cstart + csize
                    if cend > gend or cend <= cstart:
                        break
                    npar = buf[cstart + 12]
                    pos = cstart + 16
                    for pi in range(npar):
                        pstart = pos
                        psize, pcode = unpack_hh(buf, pstart)
                        if not (4 <= psize <= 0x7FFF) or pstart + psize > cend:
                            break
                        if pcode == 45 and psize >= 10:
                            txt = try_read(pstart, psize)
                            if txt and txt in mapping and mapping[txt] != txt:
                                if replace_param(pstart, psize, txt, mapping[txt]):
                                    delta = len(edits[-1][2]) - psize
                                    d = acts.setdefault(cstart, [cend, 0])
                                    d[1] += delta
                                    d = groups.setdefault(gstart, [gend, 0])
                                    d[1] += delta
                                    d = erevs.setdefault(size_pos, [endp - start_pos, 0])
                                    d[1] += delta
                        pos = pstart + psize
                    pos = cend
                for ai in range(num_act):
                    astart = pos
                    asize = unpack_H(buf, pos)[0]
                    aend = astart + asize
                    if aend > gend or aend <= astart:
                        break
                    npar = buf[astart + 12]
                    pos = astart + 14
                    for pi in range(npar):
                        pstart = pos
                        psize, pcode = unpack_hh(buf, pstart)
                        if not (4 <= psize <= 0x7FFF) or pstart + psize > aend:
                            break
                        if pcode == 45 and psize >= 10:
                            txt = try_read(pstart, psize)
                            if txt and txt in mapping and mapping[txt] != txt:
                                if replace_param(pstart, psize, txt, mapping[txt]):
                                    delta = len(edits[-1][2]) - psize
                                    d = acts.setdefault(astart, [aend, 0])
                                    d[1] += delta
                                    d = groups.setdefault(gstart, [gend, 0])
                                    d[1] += delta
                                    d = erevs.setdefault(size_pos, [endp - start_pos, 0])
                                    d[1] += delta
                        pos = pstart + psize
                    pos = aend
                pos = gend
            except Exception:
                break

    if not edits:
        return plain, applied, skipped

    deltas = [(s, len(nb) - (e - s)) for s, e, nb in edits]
    starts = [s for s, _e, _nb in edits]
    prefix = [0]
    for _s, d in deltas:
        prefix.append(prefix[-1] + d)

    out = bytearray()
    prev = 0
    for s, e, nb in edits:
        out += plain[prev:s]
        out += nb
        prev = e
    out += plain[prev:]

    def shift(pos):
        # the edits are collected in scan order, so a prefix sum answers
        # "how much did everything before `pos` grow" in O(log n).  Summing
        # the deltas per container made big frames quadratic.
        """Сдвинуть позицию с учётом всех вставок и удалений до неё."""
        return pos + prefix[bisect.bisect_left(starts, pos)]

    ok = True
    for astart, (aend, delta) in acts.items():
        val = (aend - astart) + delta
        if not (12 <= val <= 0xFFFF):
            ok = False
            break
        struct.pack_into('<H', out, shift(astart), val)
    for gstart, (gend, delta) in groups.items():
        if not ok:
            break
        val = (gend - gstart) + delta
        if not (0 < val <= 0x7FFF):
            ok = False
            break
        struct.pack_into('<h', out, shift(gstart), -val)
    for size_pos, (size, delta) in erevs.items():
        if not ok:
            break
        val = size + delta
        if val <= 0:
            ok = False
            break
        struct.pack_into('<I', out, shift(size_pos), val)

    if not ok:
        skipped.append(('rolled-back', len(applied)))
        return plain, [], skipped

    # soft validation: the top level chain must still parse and the number of
    # structural complaints must not grow (the original data already has some)
    try:
        list(_iter_erev(bytes(out)))
    except Exception as exc:
        skipped.append(('stream-broken', str(exc)))
        return plain, [], skipped
    if len(check(bytes(out))) > len(check(plain)):
        skipped.append(('structural-regression', len(applied)))
        return plain, [], skipped
    return bytes(out), applied, skipped


# ---------------------------------------------------------- in-place fill
SIG = b'\xff\xff\x03\x00'


def iter_texts(plain):
    """Перебрать все тексты UTF-16 после маркера ffff 0300."""
    n = len(plain)
    pos = 0
    while True:
        k = plain.find(SIG, pos)
        if k < 0:
            return
        pos = k + 4
        if k + 6 > n:
            return
        ln = struct.unpack_from('<H', plain, k + 4)[0]
        if ln < 8 or (ln - 8) % 2:
            continue
        count = (ln - 8) // 2
        end = k + 6 + 2 * count
        if count == 0 or end > n:
            continue
        try:
            text = plain[k + 6:end].decode('utf-16-le')
        except UnicodeDecodeError:
            continue
        if not text.isprintable():
            continue
        yield k + 6, text


def raw_fill(plain, mapping):
    """Заменить строки на месте, добивая пробелами, чтобы размеры не менялись."""
    out = None
    applied = []
    tooshort = []
    for off, text in list(iter_texts(plain)):
        if text not in mapping:
            continue
        new = mapping[text]
        if new == text:
            continue
        if len(new) > len(text):
            tooshort.append((text, len(text), len(new)))
            continue
        if out is None:
            out = bytearray(plain)
        padded = new + ' ' * (len(text) - len(new))
        out[off:off + 2 * len(text)] = padded.encode('utf-16-le')
        applied.append((off, text, new))
    if out is None:
        return plain, [], tooshort
    return bytes(out), applied, tooshort


# ------------------------------------------------------------ layer names
def _utf16_runs(data, minlen=2):
    """Извлечь строки UTF-16LE, похожие на имена."""
    out = []
    i = 0
    n = len(data)
    while i + 2 <= n:
        run = []
        j = i
        while j + 2 <= n:
            cp = data[j] | (data[j + 1] << 8)
            printable = (0x20 <= cp <= 0x7E) or (0x0400 <= cp <= 0x04FF)
            if printable:
                run.append(chr(cp))
                j += 2
            else:
                break
        if len(run) >= minlen and j + 2 <= n:
            # a string field is terminated by a UTF-16 NUL
            if data[j] == 0 and data[j + 1] == 0:
                out.append(''.join(run))
                i = j + 2
                continue
        i += 2
    return out


def layer_names(app):
    """Собрать имена слоёв и объектов из всех кадров."""
    names = set()
    for fc in app.frames():
        data = app.decode(fc)
        for sid, flag, size, body, boff in app.subchunks(data):
            if sid != 13121:
                continue
            try:
                sub = app.decode_data(body, flag, sid)
            except Exception:
                continue
            names.update(_utf16_runs(sub))
    return names


# --------------------------------------------------------------- frames
def rebuild_frames(app, mapping, fixed=False, frame_skip=None, auto_fit=True,
                   raw_map=None, zlevel=9, progress=None):
    """Переписать событийные блоки всех кадров, при необходимости ужимая перевод; вернуть замены и статистику."""
    reps = {}
    stats = collections.Counter()
    used = set()
    dropped = []
    raw_too_long = []
    frame_skip = frame_skip or {}
    frames = app.frames()
    total = len(frames)
    done = 0
    if progress:
        progress(0, total)
    for fc in frames:
        done += 1
        if progress and (done % 32 == 0):
            progress(done, total)
        data = app.decode(fc)
        parts = []
        off = 0
        changed = False
        local = mapping
        skip = frame_skip.get(fc.index)
        if skip:
            local = {k: v for k, v in mapping.items() if k not in skip}
        for sid, flag, size, body, boff in app.subchunks(data):
            if sid != 13117:
                continue
            plain = app.decode_data(body, flag, sid)
            local = dict(local)
            # one text pass per block: if nothing in it is a map key, neither
            # rewrite() nor raw_fill() can do anything here
            present = {t for _o, t in iter_texts(plain)}
            if not (present & local.keys()):
                continue
            while True:
                if fixed:
                    new_plain, applied, skipped = rewrite_fixed(plain, local)
                else:
                    new_plain, applied, skipped = rewrite(plain, local,
                                                          present)
                delta = len(new_plain) - len(plain)
                if delta <= 0 or fixed or not auto_fit or not applied:
                    break
                # this frame would grow: give up the translations that made it
                # longer (largest first) until the program fits again
                contrib = {}
                for _s, old, new in applied:
                    contrib[old] = contrib.get(old, 0) + (len(new) - len(old))
                longer = sorted(((v, k) for k, v in contrib.items() if v > 0),
                                reverse=True)
                if not longer:
                    break
                # Every parameter replacement is independent, so dropping the
                # largest contributors one by one and re-running the whole
                # scan after each is wasted work: the same set can be dropped
                # in one pass and the scan re-run once.
                need = delta
                for value, key in longer:
                    local.pop(key, None)
                    dropped.append((fc.index, key))
                    need -= value
                    if need <= 0:
                        break
            new_plain, raw_applied, raw_bad = raw_fill(
                new_plain, dict(local, **(raw_map or {})))
            for txt, have, need in raw_bad:
                raw_too_long.append((fc.index, txt, have, need))
            for _s, old, new in raw_applied:
                used.add(old)
            stats['raw'] += len(raw_applied)
            delta = len(new_plain) - len(plain)
            if applied and delta > stats['max_delta']:
                stats['max_delta'] = delta
                stats['max_delta_frame'] = fc.index
            for s, old, new in applied:
                used.add(old)
                stats['params'] += 1
            if not applied and not raw_applied:
                continue
            enc, _ = app.encode_data(new_plain, flag, sid, level=zlevel)
            parts.append(data[off:boff - 4])
            parts.append(struct.pack('<I', len(enc)))
            parts.append(enc)
            off = boff + size
            changed = True
        if not changed:
            continue
        parts.append(data[off:])
        reps[fc.index] = b''.join(parts)
        stats['frames'] += 1
    stats['missing'] = sum(1 for k in mapping if k not in used)
    stats['used_keys'] = used
    stats['dropped_list'] = dropped
    stats['raw_too_long'] = raw_too_long
    if progress:
        progress(total, total)
    return reps, stats
