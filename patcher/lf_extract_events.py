"""Extract string parameters (code 41/64) from decrypted frame events.

Event layout (CCN/Unicode Fusion 2.5):
    "ER>>" + header
    "ERes" + u32
    "ERev" + u32 size + data
        EventGroup: Size(i16, neg) + ... 
        ends when reader.pos >= endPosition
    "ERop" + u32
    "<<ER"

Within EventGroup (build >= 284, non-MFA): after Count(cond,act) Flags(u16) comes u16 pad0 + u32 IsRestricted + u32 RestrictCpt
Condition: size(u16) + ObjectType(i16) Num(i16) ObjectInfo(u16) ObjectInfoList(i16) Flags(s8) OtherFlags(s8) NumParams(u8) DefType(u8) Identifier(u16) + params
Action: size(u16) + ObjectType(i16) Num(i16) ObjectInfo(u16) ObjectInfoList(i16) Flags(s8) OtherFlags(s8) NumParams(u8) DefType(u8) + params
Parameter: size(i16) + Code(i16) + payload; reader seeks to start+size
StringParam (code 41/64): payload is UTF-16LE NUL terminated (Unicode app)
"""
import io
import os
import struct
import sys


import lf_app

HEADER = b'ER>>'
EVENT_COUNT = b'ERes'
EVENT_GROUP_DATA = b'ERev'
EVENT_OPTIONS = b'ERop'
END = b'<<ER'

STRING_CODES = {41, 64}


def read_string_param(data, off):
    """Прочитать строку UTF-16LE с нулём на конце по смещению."""
    n = len(data)
    i = off
    while i + 1 < n and not (data[i] == 0 and data[i + 1] == 0):
        i += 2
    try:
        return data[off:i].decode('utf-16-le')
    except Exception:
        return None


class Reader(object):
    def __init__(self, data):
        """Запомнить данные и начать чтение с нулевой позиции."""
        self.data = data
        self.pos = 0
        self.n = len(data)

    def tell(self):
        """Вернуть текущую позицию чтения."""
        return self.pos

    def seek(self, p):
        """Перейти на заданную позицию."""
        self.pos = p

    def read_bytes(self, n):
        """Прочитать n байт и сдвинуть позицию."""
        b = self.data[self.pos:self.pos + n]
        self.pos += n
        return b

    def read_u8(self):
        """Прочитать беззнаковый байт."""
        v = self.data[self.pos]
        self.pos += 1
        return v

    def read_s8(self):
        """Прочитать знаковый байт."""
        v = struct.unpack('<b', self.data[self.pos:self.pos + 1])[0]
        self.pos += 1
        return v

    def read_u16(self):
        """Прочитать беззнаковое 16-битное число."""
        v = struct.unpack_from('<H', self.data, self.pos)[0]
        self.pos += 2
        return v

    def read_s16(self):
        """Прочитать знаковое 16-битное число."""
        v = struct.unpack_from('<h', self.data, self.pos)[0]
        self.pos += 2
        return v

    def read_u32(self):
        """Прочитать беззнаковое 32-битное число."""
        v = struct.unpack_from('<I', self.data, self.pos)[0]
        self.pos += 4
        return v

    def read_s32(self):
        """Прочитать знаковое 32-битное число."""
        v = struct.unpack_from('<i', self.data, self.pos)[0]
        self.pos += 4
        return v

    def read_ascii(self, n):
        """Прочитать n байт как ASCII-строку."""
        b = self.data[self.pos:self.pos + n]
        self.pos += n
        return b.decode('ascii', 'replace')


def parse_events(data):
    """Перебрать события и вернуть строковые параметры с их объектами."""
    r = Reader(data)
    n = len(data)
    groups = 0
    while r.pos + 4 <= n:
        ident = r.read_ascii(4)
        if ident == HEADER.decode('ascii'):
            r.read_s16()  # max_objects
            r.read_s16()  # max_object_info
            r.read_s16()  # num_players
            for _ in range(17):
                r.read_s16()
            qcount = r.read_s16()
            for _ in range(qcount):
                r.read_u16()
                r.read_s16()
        elif ident == EVENT_COUNT.decode('ascii'):
            r.read_u32()
        elif ident == EVENT_GROUP_DATA.decode('ascii'):
            size = r.read_u32()
            end_pos = r.tell() + size
            while r.tell() < end_pos:
                cur = r.tell()
                gsize = r.read_s16()  # negative
                gend = cur + (-gsize)
                if gsize == 0:
                    break
                num_cond = r.read_u8()
                num_act = r.read_u8()
                flags = r.read_u16()
                r.read_s16()  # pad
                r.read_s32()  # is_restricted
                r.read_s32()  # restrict_cpt
                # conditions
                for ci in range(num_cond):
                    cstart = r.tell()
                    csize = r.read_u16()
                    cend = cstart + csize
                    obj_type = r.read_s16()
                    obj_num = r.read_s16()
                    obj_info = r.read_u16()
                    obj_info_list = r.read_s16()
                    cflags = r.read_s8()
                    coflags = r.read_s8()
                    cnum_params = r.read_u8()
                    cdef = r.read_u8()
                    cident = r.read_u16()
                    for pi in range(cnum_params):
                        pstart = r.tell()
                        psize = r.read_s16()
                        pend = pstart + psize
                        pcode = r.read_s16()
                        if pcode in STRING_CODES:
                            sval = read_string_param(data, r.tell())
                            if sval is not None:
                                yield groups, 'cond', obj_type, obj_num, pcode, sval
                        r.seek(pend)
                # actions
                for ai in range(num_act):
                    astart = r.tell()
                    asize = r.read_u16()
                    aend = astart + asize
                    obj_type = r.read_s16()
                    obj_num = r.read_s16()
                    obj_info = r.read_u16()
                    obj_info_list = r.read_s16()
                    aflags = r.read_s8()
                    aoflags = r.read_s8()
                    anum_params = r.read_u8()
                    adef = r.read_u8()
                    for pi in range(anum_params):
                        pstart = r.tell()
                        psize = r.read_s16()
                        pend = pstart + psize
                        pcode = r.read_s16()
                        if pcode in STRING_CODES:
                            sval = read_string_param(data, r.tell())
                            if sval is not None:
                                yield groups, 'act', obj_type, obj_num, pcode, sval
                        r.seek(pend)
                groups += 1
                r.seek(gend)
                if r.tell() >= end_pos:
                    break
        elif ident == EVENT_OPTIONS.decode('ascii'):
            r.read_u32()
        elif ident == END.decode('ascii'):
            break
        else:
            break


def main():
    """Извлечь строки событий всех кадров в TSV-файл."""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        base, '..', 'Lone Fungus original.dat')
    out_path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        base, 'extract', 'frame_event_strings.tsv')
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    app = lf_app.App(src)
    out = io.open(out_path, 'w', encoding='utf-8', newline='\n')
    out.write('# frame_chunk\tframe_name\tgroup\tkind\tobj_type\tobj_num\tcode\ttext\n')
    total = 0
    for fc in app.frames():
        fname = app.frame_name(fc)
        try:
            data = app.decode(fc)
        except Exception:
            continue
        for sid, flag, size, body, boff in app.subchunks(data):
            if sid != 13117:
                continue
            try:
                plain = app.decode_data(body, flag, sid)
            except Exception:
                continue
            for rec in parse_events(plain):
                g, kind, ot, on, code, sval = rec
                out.write('%d\t%s\t%d\t%s\t%d\t%d\t%d\t%s\n' % (
                    fc.index, fname, g, kind, ot, on, code, sval.replace('\t', ' ').replace('\n', '\\n')))
                total += 1
    out.close()
    app.close()
    print('frame_event_strings:', total)


if __name__ == '__main__':
    main()
