"""Read and rewrite single images inside the Lone Fungus image bank (chunk 26214).

Record table (flag 0 chunk, payload = the decoded chunk bytes):

    u32 count
    repeat count times:
        u32 type | u32 usize | u32 csize | zlib(csize) -> blob

blob layout:

    u32 id | u32 ? | u32 dsize | u16 w | u16 h | u32 flags | 12 bytes | pixels

`flags & 0x1000` selects 32-bit images, otherwise 24-bit.

    24-bit:  rows of `stride = (usize - 32) // h` bytes, RGB triples, possibly
             with a little row padding (1..8 bytes) that is preserved on write.
    32-bit:  two planes, NOT interleaved -- all RGB rows first, then all alpha
             rows -- and every row is padded: an RGB row holds `w` pixels
             rounded up to an even count (3 bytes each), an alpha row holds
             `w` bytes rounded up to a multiple of 4.  Padding bytes are zero:
             the total is exactly `h * (rgb_stride + alpha_stride)`, and the
             599 records checked in the original bank match that formula with
             no leftover tail.  A width that is a multiple of 4 has no padding
             at all, which is why only widths 1 or 3 (mod 4) used to shear.

Getting this wrong is what makes 32-bit images decode as noise, so both
readers and writers below go through `_planes()` / `_bpp4_pack()`.

Typical use:

    bank = Bank(path)
    im = bank.get(1234)
    ...
    bank.put(1234, im)
    bank.save(path_out)          # rewrites only chunk 26214
"""
import hashlib
import os
import struct
import sys
import zlib

import lf_app
import lf_repack
from PIL import Image, ImageDraw, ImageFont

CHUNK = 26214

# Zopfli effort ladder.  Zopfli is ~100x slower than zlib, and on a 640x360
# plate a single pass with 30 iterations costs minutes.  Almost every record
# fits its original `csize` after one iteration, so the effort is raised only
# while the stream is still too big: the compressed bytes are identical in
# meaning (the image is lossless), only a little longer.
ZOPFLI_STEPS = (1, 5, 15, 30)


def zopfli_ladder(blob, limit, max_iter=30):
    """Подобрать самый короткий zopfli-поток в пределах лимита; вернуть поток и число итераций."""
    import zopfli.zlib as zopfli_zlib

    steps = [it for it in ZOPFLI_STEPS if it < max_iter]
    steps.append(max_iter)
    best = None
    best_iter = None
    for it in steps:
        comp = zopfli_zlib.compress(blob, numiterations=it)
        if best is None or len(comp) < len(best):
            best, best_iter = comp, it
        if len(comp) <= limit:
            return comp, it
    return best, None


# ------------------------------------------------------- 32-bit row padding
def bpp4_rows(w):
    """Вернуть длину строки RGB- и alpha-плоскости для 32-битной картинки."""
    return 3 * (w + (w & 1)), (w + 3) & ~3


def _bpp4_unpack(body, w, h):
    """Разделить 32-битное тело на RGB и alpha, убрав выравнивание строк."""
    rs, a_stride = bpp4_rows(w)
    rgb = bytearray(h * w * 3)
    alpha = bytearray(h * w)
    pos = 0
    for y in range(h):
        dst = y * w * 3
        rgb[dst:dst + w * 3] = body[pos:pos + w * 3]
        pos += rs
    for y in range(h):
        dst = y * w
        alpha[dst:dst + w] = body[pos:pos + w]
        pos += a_stride
    return bytes(rgb), bytes(alpha), pos


def _bpp4_pack(rgb, alpha, w, h):
    """Собрать 32-битное тело из RGB и alpha с выравниванием строк."""
    rs, a_stride = bpp4_rows(w)
    out = bytearray(h * (rs + a_stride))
    pos = 0
    for y in range(h):
        src = y * w * 3
        out[pos:pos + w * 3] = rgb[src:src + w * 3]
        pos += rs
    for y in range(h):
        src = y * w
        out[pos:pos + w] = alpha[src:src + w]
        pos += a_stride
    return bytes(out)


class Bank(object):
    def __init__(self, path):
        """Открыть банк изображений и разобрать таблицу его записей."""
        self.path = path
        app = lf_app.App(path)
        self.data = bytearray(app.decode(app.by_id[CHUNK][0]))
        app.close()
        self.index = []
        count = struct.unpack_from('<I', self.data, 0)[0]
        pos = 4
        for i in range(count):
            typ, usize, csize = struct.unpack_from('<III', self.data, pos)
            self.index.append({'i': i, 'type': typ, 'usize': usize,
                               'csize': csize, 'pos': pos})
            pos += 12 + csize
        if pos != len(self.data):
            raise ValueError('bank table does not consume the chunk: %d != %d'
                             % (pos, len(self.data)))
        self.count = count
        # Optional directory for compressed streams.  Zopfli output is stable
        # for the same blob and limit, and a rebuild almost always re-encodes
        # the same images, so keeping the streams turns a slow rebuild into a
        # few seconds.  Disabled unless the caller calls set_cache().
        self.cache_dir = None
        self.cache_hits = 0
        self.cache_misses = 0

    def set_cache(self, path):
        """Включить кэш сжатых потоков в указанной папке."""
        self.cache_dir = path or None

    def _cache_key(self, blob, limit):
        """Ключ кэша: SHA-1 блоба и предельный размер записи."""
        return '%s-%d' % (hashlib.sha1(blob).hexdigest(), limit)

    def _cache_load(self, key, blob, limit):
        """Прочитать сжатый поток из кэша, если он подходит и распаковывается."""
        if not self.cache_dir:
            return None
        try:
            with open(os.path.join(self.cache_dir, key), 'rb') as fh:
                comp = fh.read()
        except OSError:
            return None
        if len(comp) > limit:
            return None
        try:
            if zlib.decompress(comp) != blob:
                return None
        except zlib.error:
            return None
        self.cache_hits += 1
        return comp

    def _cache_save(self, key, comp):
        """Атомарно сохранить сжатый поток в кэш."""
        if not self.cache_dir:
            return
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            tmp = os.path.join(self.cache_dir, key + '.tmp')
            with open(tmp, 'wb') as fh:
                fh.write(comp)
            os.replace(tmp, os.path.join(self.cache_dir, key))
        except OSError:
            pass

    def _compress(self, i, blob, max_iter=30):
        """Сжать блоб в поток не длиннее csize записи, при необходимости через zopfli."""
        rec = self.index[i]
        comp = zlib.compress(blob, 9)
        if len(comp) <= rec['csize']:
            return comp, 0
        key = self._cache_key(blob, rec['csize'])
        cached = self._cache_load(key, blob, rec['csize'])
        if cached is not None:
            return cached, 0
        comp, it = zopfli_ladder(blob, rec['csize'], max_iter=max_iter)
        if it is None or len(comp) > rec['csize']:
            raise ValueError('image %d does not fit: %d > %d'
                             % (i, len(comp), rec['csize']))
        self.cache_misses += 1
        self._cache_save(key, comp)
        return comp, it

    # ---------------------------------------------------------------- reading
    def blob(self, i):
        """Распаковать блоб изображения по индексу записи."""
        rec = self.index[i]
        return zlib.decompress(bytes(self.data[rec['pos'] + 12:rec['pos'] + 12 + rec['csize']]))

    def header(self, i):
        """Прочитать заголовок изображения и вернуть его поля вместе с блобом."""
        blob = self.blob(i)
        img_id, one, dsize, w, h, flags = struct.unpack_from('<IIIHHI', blob, 0)
        return {'id': img_id, 'one': one, 'dsize': dsize, 'w': w, 'h': h,
                'flags': flags, 'head': bytes(blob[:32]), 'blob': blob}

    def layout(self, i):
        """Вернуть заголовок, глубину, длину строки и размер тела изображения."""
        hd = self.header(i)
        body = len(hd['blob']) - 32
        bpp = 4 if (hd['flags'] & 0x1000) else 3
        stride = body // hd['h'] if hd['h'] and body % hd['h'] == 0 else hd['w'] * bpp
        if bpp == 3 and stride < hd['w'] * 3:
            stride = hd['w'] * 3
        return hd, bpp, stride, body

    def _planes(self, i):
        """Разложить изображение на RGB и, если он есть, alpha."""
        hd, bpp, stride, _body = self.layout(i)
        w, h = hd['w'], hd['h']
        body = hd['blob'][32:]
        if bpp == 4:
            rgb, alpha, _used = _bpp4_unpack(body, w, h)
            return rgb, alpha
        rows = [body[y * stride:y * stride + w * 3] for y in range(h)]
        return b''.join(rows), None

    def get(self, i):
        """Прочитать изображение из банка как PIL-картинку."""
        hd = self.header(i)
        w, h = hd['w'], hd['h']
        rgb, alpha = self._planes(i)
        im = Image.frombytes('RGB', (w, h), rgb)
        if alpha is not None:
            im = im.convert('RGBA')
            im.putalpha(Image.frombytes('L', (w, h), alpha))
        return im

    # ---------------------------------------------------------------- writing
    def put(self, i, im):
        """Заменить пиксели изображения, сохранив его размеры и раскладку."""
        hd, bpp, stride, body = self.layout(i)
        w, h = hd['w'], hd['h']
        if im.size != (w, h):
            raise ValueError('image %d is %dx%d, got %dx%d'
                             % (i, w, h, im.size[0], im.size[1]))
        old = bytearray(hd['blob'][32:])
        if bpp == 4:
            im = im.convert('RGBA')
            _rgb, _alpha, used = _bpp4_unpack(bytes(old), w, h)
            new_body = _bpp4_pack(im.convert('RGB').tobytes(),
                                  im.getchannel('A').tobytes(), w, h)
            old[0:used] = new_body
        else:
            im = im.convert('RGB')
            raw = im.tobytes()
            want = w * 3
            for y in range(h):
                start = y * stride
                old[start:start + want] = raw[y * want:(y + 1) * want]
        blob = bytearray(hd['head'])
        blob += old
        comp = zlib.compress(bytes(blob), 9)
        rec = self.index[i]
        new = struct.pack('<III', rec['type'], len(blob), len(comp)) + comp
        self.data[rec['pos']:rec['pos'] + 12 + rec['csize']] = new
        delta = len(new) - (12 + rec['csize'])
        rec['usize'] = len(blob)
        rec['csize'] = len(comp)
        # shift the following records
        rec['pos'] = rec['pos']
        for j in range(i + 1, self.count):
            self.index[j]['pos'] += delta

    def _blob_with(self, i, im):
        """Собрать блоб, который запишет put_exact для данной картинки."""
        hd, bpp, stride, body = self.layout(i)
        w, h = hd['w'], hd['h']
        if im.size != (w, h):
            raise ValueError('image %d is %dx%d, got %dx%d'
                             % (i, w, h, im.size[0], im.size[1]))
        old = bytearray(hd['blob'][32:])
        if bpp == 4:
            im = im.convert('RGBA')
            _rgb, _alpha, used = _bpp4_unpack(bytes(old), w, h)
            old[0:used] = _bpp4_pack(im.convert('RGB').tobytes(),
                                     im.getchannel('A').tobytes(), w, h)
        else:
            im = im.convert('RGB')
            raw = im.tobytes()
            want = w * 3
            for y in range(h):
                start = y * stride
                old[start:start + want] = raw[y * want:(y + 1) * want]
        return bytes(hd['head']) + bytes(old)

    def packed_size(self, i, im, numiterations=30):
        """Оценить длину zopfli-потока для картинки."""
        import zopfli.zlib as zopfli_zlib

        blob = self._blob_with(i, im)
        return len(zopfli_zlib.compress(blob, numiterations=numiterations))

    def put_exact(self, i, im, numiterations=30):
        """Заменить пиксели, сохранив длину записи байт в байт: игра адресует картинки по абсолютным смещениям."""
        blob = self._blob_with(i, im)
        rec = self.index[i]
        comp, _it = self._compress(i, blob, max_iter=numiterations)
        comp += b'\x00' * (rec['csize'] - len(comp))
        new = struct.pack('<III', rec['type'], len(blob), rec['csize']) + comp
        assert len(new) == 12 + rec['csize']
        self.data[rec['pos']:rec['pos'] + len(new)] = new

    def put_resized(self, i, im):
        """Заменить 24-битную картинку, разрешив другую ширину при той же высоте и сохранив длину записи."""
        hd, bpp, stride, body = self.layout(i)
        w0, h = hd['w'], hd['h']
        if bpp != 3:
            raise ValueError('image %d is not 24-bit, cannot resize' % i)
        w, ih = im.size
        if ih != h:
            raise ValueError('image %d is %dx%d, got %dx%d'
                             % (i, w0, h, w, ih))
        old_pad = stride - w0 * 3
        if old_pad != (w0 % 2) * 3:
            raise ValueError('image %d: unexpected row padding %d for w=%d'
                             % (i, old_pad, w0))

        if w % 2:
            # Rows of an odd width end in a padding pixel.  A duplicated last
            # column costs one background pixel but no padding, and that
            # compresses ~15 bytes better -- which is what decides whether a
            # widened plate still fits its record.
            wide = Image.new('RGB', (w + 1, h))
            wide.paste(im.convert('RGB'), (0, 0))
            wide.paste(im.convert('RGB').crop((w - 1, 0, w, h)), (w, 0))
            im = wide
            w += 1

        raw = im.convert('RGB').tobytes()
        pad = (w % 2) * 3
        rows = []
        for y in range(h):
            rows.append(raw[y * w * 3:(y + 1) * w * 3] + b'\x00' * pad)
        body = b''.join(rows)

        head = bytearray(hd['head'])
        struct.pack_into('<I', head, 8, len(body))       # dsize
        struct.pack_into('<H', head, 12, w)
        a = struct.unpack_from('<H', head, 20)[0]
        if a == w0 - 1:
            struct.pack_into('<H', head, 20, w - 1)

        blob = bytes(head) + body
        rec = self.index[i]
        comp, _it = self._compress(i, blob)
        comp += b'\x00' * (rec['csize'] - len(comp))
        new = struct.pack('<III', rec['type'], len(blob), rec['csize']) + comp
        assert len(new) == 12 + rec['csize']
        self.data[rec['pos']:rec['pos'] + len(new)] = new

    def put_resized4(self, i, im):
        """Заменить 32-битную картинку, разрешив другую ширину при той же высоте и сохранив длину записи."""
        hd, bpp, stride, body = self.layout(i)
        w0, h = hd['w'], hd['h']
        if bpp != 4:
            raise ValueError('image %d is not 32-bit, cannot resize' % i)
        w, ih = im.size
        if ih != h:
            raise ValueError('image %d is %dx%d, got %dx%d'
                             % (i, w0, h, w, ih))
        im = im.convert('RGBA')
        _rgb, _alpha, used = _bpp4_unpack(hd['blob'][32:], w0, h)
        tail = hd['blob'][32 + used:]
        new_body = _bpp4_pack(im.convert('RGB').tobytes(),
                              im.getchannel('A').tobytes(), w, h) + tail

        head = bytearray(hd['head'])
        struct.pack_into('<I', head, 8, len(new_body))    # dsize
        struct.pack_into('<H', head, 12, w)              # w
        a = struct.unpack_from('<H', head, 20)[0]
        if a == w0 - 1:
            struct.pack_into('<H', head, 20, w - 1)

        blob = bytes(head) + new_body
        rec = self.index[i]
        comp, _it = self._compress(i, blob)
        used = len(comp)
        comp += b'\x00' * (rec['csize'] - len(comp))
        new = struct.pack('<III', rec['type'], len(blob), rec['csize']) + comp
        assert len(new) == 12 + rec['csize']
        self.data[rec['pos']:rec['pos'] + len(new)] = new
        return used

    def write_images(self, items, workers=1):
        """Записать много картинок параллельно; вернуть по каждой размеры, тип операции и ошибку."""
        import concurrent.futures

        def work(item):
            """Обработать одну картинку: записать точно или с новой шириной."""
            i, path = item
            hd = self.header(i)
            was = (hd['w'], hd['h'])
            size = was
            try:
                with Image.open(path) as src:
                    im = src.convert('RGBA')
                size = im.size
                if im.size == was:
                    self.put_exact(i, im, numiterations=400)
                    kind = 'exact'
                elif hd['flags'] & 0x1000:
                    self.put_resized4(i, im)
                    kind = 'resize'
                else:
                    self.put_resized(i, im)
                    kind = 'resize'
                return (i, was[0], was[1], size[0], size[1], kind, None)
            except ValueError as exc:
                return (i, was[0], was[1], size[0], size[1], 'fail', str(exc))

        items = list(items)
        if workers <= 1 or len(items) <= 1:
            return [work(it) for it in items]
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(work, items))

    def save(self, dst):
        """Сохранить банк в новый .dat, заменив чанк изображений."""
        return lf_repack.rebuild(self.path, dst, replace={CHUNK: bytes(self.data)})


# ---------------------------------------------------------------- text helpers
def ink_box(im, bg=None, alpha_min=8):
    """Найти прямоугольник непрозрачных или не фоновых пикселей."""
    w, h = im.size
    if im.mode == 'RGBA':
        a = im.getchannel('A')
        return a.point(lambda v: 255 if v > alpha_min else 0).getbbox()
    px = im.load()
    if bg is None:
        cols = im.convert('RGB').getcolors(1 << 16) or []
        bg = max(cols)[1] if cols else (0, 0, 0)
    xs = []
    ys = []
    for y in range(h):
        for x in range(w):
            c = px[x, y]
            if abs(c[0] - bg[0]) + abs(c[1] - bg[1]) + abs(c[2] - bg[2]) > 24:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs) + 1, max(ys) + 1)


def dominant(im, box, ignore_bg=None):
    """Вернуть самый частый цвет внутри прямоугольника."""
    crop = im.crop(box).convert('RGBA')
    cols = crop.getcolors(1 << 20) or []
    if ignore_bg is not None:
        cols = [c for c in cols if c[1][:3] != ignore_bg]
    cols.sort(key=lambda c: -c[0])
    return cols[0][1] if cols else (255, 255, 255, 255)


def fit_font(path, text, max_w, max_h, start=None):
    """Подобрать максимальный размер шрифта, влезающий в заданные рамки."""
    size = start or max_h
    while size > 4:
        font = ImageFont.truetype(path, size)
        box = font.getbbox(text)
        if box[2] - box[0] <= max_w and box[3] - box[1] <= max_h:
            return font
        size -= 1
    return ImageFont.truetype(path, 5)


def draw_centred(im, box, text, font, fill, shadow=None):
    """Нарисовать текст по центру прямоугольника, при необходимости с тенью."""
    d = ImageDraw.Draw(im)
    x0, y0, x1, y1 = box
    tw = font.getlength(text)
    bb = font.getbbox(text)
    th = bb[3] - bb[1]
    x = x0 + (x1 - x0 - tw) / 2.0
    y = y0 + (y1 - y0 - th) / 2.0 - bb[1]
    if shadow:
        d.text((x + 1, y + 1), text, font=font, fill=shadow)
    d.text((x, y), text, font=font, fill=fill)
