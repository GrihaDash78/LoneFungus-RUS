# -*- coding: utf-8 -*-
"""Собрать русский `Lone Fungus.dat` из оригинального бинарника.

    python patcher/build.py <оригинал.dat> <результат.dat>

Скрипт ничего не знает о Steam: он читает оригинал, подставляет шрифты,
строки объектов, строки событий и готовые картинки из `InstallRus\\texts` и
`InstallRus\\images`, и пишет новый файл.  Записи банка изображений сохраняют
свой размер байт в байт, поэтому игра продолжает находить их по абсолютным
смещениям.
"""
import glob
import json
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TEXTS = os.path.join(ROOT, 'texts')
IMAGES = os.path.join(ROOT, 'images')
FONTS = os.path.join(HERE, 'fonts')
# сюда складываются zlib-потоки картинок, которые не сжались обычным zlib
CACHE_DIR = os.path.join(HERE, '.imgcache')

sys.path.insert(0, HERE)

import lf_app
import lf_events
import lf_fonts
import lf_imgbank
import lf_repack

HEADER = 116   # fixed part of an MMF2 object-property block

# Смещение блоба внутри чанка 8793 -> (файл в patcher/fonts, имя гарнитуры).
# У PixelOperator два слота в игре: обычный (3955, вес 400) и жирный (19978,
# вес 700).  Кириллица есть только в наших файлах, поэтому в оба слота идёт
# один и тот же обычный шрифт: эксперимент с жирным откатан.
FONT_PLAN = {
    0:     ('MegaPixel.ttf',          'MegaPixel'),
    3955:  ('PixelOperator.ttf',      'Pixel Operator'),
    10355: ('antiquity-print.ttf',    'Antiquity print'),
    15970: ('EXEPixelPerfect.ttf',    'EXEPixelPerfect'),
    19978: ('PixelOperator.ttf',      'Pixel Operator'),
    26414: ('Bellefair-Regular.ttf',  'Bellefair'),
}

# Строки, ради которых не стоит увеличивать конкретный кадр.  Кадр 35 —
# экран интро; его единственный кандидат ('Back' -> 'Назад') на символ длиннее,
# чего хватает на рост блока событий, поэтому там остаётся английский.
FRAME_SKIP = {35: {'Back'}}

# Таблицы строк: меню/настройки, инвентарь и игровые подсказки.  Один и тот
# же английский ключ не должен встречаться в двух файлах — сборка это
# проверяет, чтобы не было «тихих» перекрытий с разными переводами.
TEXT_MAPS = ('menu.json', 'inventory.json', 'gameplay.json')

# Программы событий — это сотни мегабайт очень однообразных данных.  Шестой
# уровень zlib сжимает их примерно в 10 раз быстрее девятого, а поток выходит
# всего на несколько процентов длиннее; размер чанка записан в его заголовке,
# так что на игру это не влияет.
EVENT_ZLEVEL = 6

# zopfli отпускает GIL, поэтому картинки сжимаются в несколько потоков: 8
# хватает, чтобы этап занимал десятки секунд вместо минут.
IMAGE_WORKERS = min(8, os.cpu_count() or 1)


def load_text_maps():
    """Слить три таблицы в один словарь; упасть на повторяющемся ключе."""
    mapping = {}
    for name in TEXT_MAPS:
        path = os.path.join(TEXTS, name)
        if not os.path.exists(path):
            continue
        data = load_json(path)
        clash = sorted(set(mapping) & set(data))
        if clash:
            raise SystemExit('ABORT: ключ есть в двух таблицах: %r' % clash[0])
        mapping.update(data)
    return mapping


# ------------------------------------------------------------------ helpers
def say(text=''):
    """Вывести строку в консоль и сразу сбросить буфер."""
    print(text, flush=True)


def load_json(path):
    """Прочитать JSON-файл в UTF-8."""
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


def u32(b, o):
    """Прочитать беззнаковое 32-битное число по смещению."""
    return struct.unpack_from('<I', b, o)[0]


def parse_block(b):
    """Вернуть [(item_off, id, type, text)] или None, если это не блок."""
    n = len(b)
    if n < HEADER + 16 or u32(b, 0) != n or u32(b, HEADER) != n - HEADER:
        return None
    cnt = u32(b, 128)
    if 132 + 4 * cnt > n:
        return None
    offs = [u32(b, 132 + 4 * k) for k in range(cnt)]
    items = []
    for k, off in enumerate(offs):
        p = HEADER + off
        end = HEADER + offs[k + 1] if k + 1 < cnt else n
        if p + 8 > end:
            return None
        q = p + 8
        while q + 1 < end and b[q:q + 2] != b'\x00\x00':
            q += 2
        if q + 2 != end:
            return None
        text = b[p + 8:q].decode('utf-16-le', 'replace')
        items.append((p, u32(b, p), u32(b, p + 4), text))
    return items


def rebuild_block(b, items):
    """Сериализовать запись заново: шапка та же, строки новые."""
    out = bytearray(b[:132])
    table_off = 132 + 4 * len(items)
    offsets = []
    blob = bytearray()
    for (_p, iid, itype, text) in items:
        offsets.append(table_off - HEADER + len(blob))
        blob += struct.pack('<II', iid, itype)
        blob += text.encode('utf-16-le') + b'\x00\x00'
    total = table_off + len(blob)
    struct.pack_into('<I', out, 0, total)
    struct.pack_into('<I', out, HEADER, total - HEADER)
    struct.pack_into('<I', out, 128, len(items))
    out += struct.pack('<%dI' % len(items), *offsets)
    out += blob
    return bytes(out)


def apply_blocks(blocks, mapping):
    """Заменить строки объектов.

    Возвращает ``(used, same, missing, changed)``: ``used`` — ключи, которые
    нашли и перевели; ``same`` — ключи, найденные в объектах, но с переводом,
    равным оригиналу (так и задумано, например `< PLAYSTATION`); ``missing`` —
    ключи, которых в объектах нет вовсе.
    """
    used = set()
    same = set()
    changed = []
    for idx, b in enumerate(blocks):
        items = parse_block(bytes(b))
        if items is None:
            continue
        hit = False
        new_items = []
        for (p, iid, itype, text) in items:
            ru = mapping.get(text)
            if ru is not None:
                if ru != text:
                    used.add(text)
                    hit = True
                    text = ru
                else:
                    same.add(text)
            new_items.append((p, iid, itype, text))
        if hit:
            blocks[idx] = bytearray(rebuild_block(bytes(b), new_items))
            changed.append(idx)
    missing = [k for k in mapping if k not in used and k not in same]
    return used, same, missing, changed


def dialogue_flat(doc):
    """Плоская таблица английский -> русский из сгруппированного диалога."""
    out = {}
    for name, entry in doc.get('speakers', {}).items():
        out[name] = entry.get('name_ru', name)
        for line in entry.get('lines', []):
            out[line['en']] = line['ru']
    for bucket in ('plaques', 'other'):
        for line in doc.get(bucket, {}).get('lines', []):
            out[line['en']] = line['ru']
    return out


def image_files():
    """{id: путь} для всех `images/<id>_<slug>_ru.png`."""
    files = {}
    for path in sorted(glob.glob(os.path.join(IMAGES, '*.png'))):
        name = os.path.basename(path)
        if not (name.endswith('_ru.png') and name.split('_')[0].isdigit()):
            continue
        i = int(name.split('_')[0])
        if i in files:
            raise SystemExit('ABORT: две картинки для #%d: %s и %s'
                             % (i, files[i], path))
        files[i] = path
    return files


# ------------------------------------------------------------------- stages
def build_fonts(app, log=say):
    """Заменить встроенные шрифты файлами из patcher/fonts и вернуть новые чанки 8792 и 8793."""
    log('== шрифты (чанки 8792/8793)')
    info = app.decode(app.by_id[8792][0])
    fonts = app.decode(app.by_id[8793][0])
    have = {tail for _i, _n, tail in lf_fonts.parse(info, fonts)}
    plan = {}
    cache = {}
    for tail, (name, face) in FONT_PLAN.items():
        if tail not in have:
            raise SystemExit('ABORT: в бинарнике нет шрифтового блока со '
                             'смещением %d -- это не та версия игры' % tail)
        path = os.path.join(FONTS, name)
        if path not in cache:
            with open(path, 'rb') as fh:
                cache[path] = fh.read()
        plan[tail] = (lf_fonts.rename_font(cache[path], face), face)
        log('   %-18s <- %s' % (face, name))
    new_info, new_fonts = lf_fonts.build(info, fonts, plan)
    log('   чанк 8792: %d -> %d байт' % (len(info), len(new_info)))
    log('   чанк 8793: %d -> %d байт' % (len(fonts), len(new_fonts)))
    return new_info, new_fonts


def build_objects(app, log=say):
    """Перевести строки объектов в чанке 8790 и вернуть новое тело чанка с таблицей смещений."""
    log('== строки объектов (чанк 8790)')
    blocks = lf_repack.read_blocks(app)
    mapping = load_text_maps()
    used, same, missing, changed = apply_blocks(blocks, mapping)
    log('   применено %d/%d, изменено записей %d'
        % (len(used), len(mapping), len(changed)))
    if same:
        log('   оставлено по-английски (значение = оригинал): %d' % len(same))
        for m in sorted(same):
            log('      %r' % m)
    if missing:
        log('   вне объектов (эти строки живут в событиях): %d' % len(missing))
    body, offsets = lf_repack.build_body(blocks, 9)
    log('   тело чанка 8790: %d байт' % len(body))
    return body, offsets, used | same


def build_events(app, log=say, known=()):
    """Перевести строки в программах событий всех кадров; падает, если события выросли."""
    log('== строки событий кадров')
    mapping = load_text_maps()
    log('   таблицы: %d строк' % len(mapping))
    dpath = os.path.join(TEXTS, 'dialogue_map.json')
    if os.path.exists(dpath):
        dial = dialogue_flat(load_json(dpath))
        clash = [k for k in dial if k in mapping]
        mapping.update(dial)
        log('   диалоги: %d строк' % len(dial))
        if clash:
            log('   диалог перекрывает таблицы: %d' % len(clash))

    raw_map = {}
    for name in ('raw_map.json', 'tutorial_map.json'):
        path = os.path.join(TEXTS, name)
        if os.path.exists(path):
            raw_map.update(load_json(path))

    # имя слоя — адрес: переведённая ссылка отвяжется от слоя, и панель
    # останется висеть на экране
    protected = lf_events.layer_names(app)
    blocked = [k for k in mapping if k in protected]
    for k in blocked:
        mapping.pop(k)
        log('   имя слоя, оставлено по-английски: %r' % k)

    # значение, равное оригиналу, — осознанно непереведённая строка
    left = sorted(k for k in mapping if mapping[k] == k)
    for k in left:
        mapping.pop(k)
    if left:
        log('   оставлено по-английски (значение = оригинал): %d' % len(left))
        for k in left:
            log('      %r' % k)

    # Программы событий — самый долгий этап сборки (около четырёх минут).
    # Пишем промежуточные строки, чтобы окно не выглядело зависшим.
    total_frames = len(app.frames())
    log('   перевожу программы событий: %d кадров, это самый долгий этап'
        % total_frames)

    def tick(done, total):
        """Печатать прогресс перевода событий не чаще, чем раз в 32 кадра."""
        if done and (done % 32 == 0 or done == total):
            log('      кадр %d/%d' % (done, total))

    reps, stats = lf_events.rebuild_frames(app, mapping, fixed=False,
                                           frame_skip=FRAME_SKIP,
                                           raw_map=raw_map,
                                           zlevel=EVENT_ZLEVEL,
                                           progress=tick)
    used = stats.get('used_keys', set())
    known = set(known) | set(blocked) | set(left)
    missing = [k for k in mapping if k not in used and k not in known]
    log('   изменено кадров %d, строк параметров %d, в списках %d, нет в игре %d'
        % (stats.get('frames', 0), stats.get('params', 0),
           stats.get('raw', 0), len(missing)))
    for m in missing:
        log('   нет в игре: %r' % m)
    log('   максимальный рост событий: %+d байт (кадр %s)'
        % (stats.get('max_delta', 0), stats.get('max_delta_frame', '-')))
    toolong = stats.get('raw_too_long') or []
    if toolong:
        uniq = sorted({t for _f, t, _h, _n in toolong})
        log('   ВНИМАНИЕ: не влезли в исходную длину: %d' % len(uniq))
        for t in uniq[:10]:
            log('      %r' % t)
    if stats.get('max_delta', 0) > 0:
        raise SystemExit('ABORT: программа событий выросла на %d байт '
                         '(кадр %s) -- игра упадёт'
                         % (stats['max_delta'], stats.get('max_delta_frame')))
    return reps, stats, toolong


def build_images(src, log=say, allow_missing=False):
    """Перерисовать картинки интерфейса, сохранив размер каждой записи банка."""
    log('== картинки интерфейса (чанк 26214)')
    from PIL import Image

    files = image_files()
    if not files:
        log('   нет images/*_ru.png, пропуск')
        return None

    bank = lf_imgbank.Bank(src)
    # compressed streams for the records that need zopfli: the next build
    # re-encodes the same images, and the cache turns minutes into seconds
    bank.set_cache(CACHE_DIR)
    size_before = len(bank.data)
    items = sorted(files.items())
    for i, _path in items:
        if i >= bank.count:
            raise SystemExit('ABORT: картинка #%d, а в банке только %d записей'
                             % (i, bank.count))
    results = bank.write_images(items, workers=min(IMAGE_WORKERS, len(items)))
    done = resized = 0
    missing = []
    for i, w0, h0, w1, h1, kind, err in results:
        path = files[i]
        if kind == 'fail':
            if not allow_missing:
                raise SystemExit('ABORT: #%d %s: %s'
                                 % (i, os.path.basename(path), err))
            missing.append((i, os.path.basename(path), err))
            continue
        if kind == 'resize':
            resized += 1
        if done % 25 == 0:
            log('   #%-6d %-9s -> %-9s %s'
                % (i, '%dx%d' % (w0, h0), '%dx%d' % (w1, h1),
                   os.path.basename(path)))
        done += 1

    if len(bank.data) != size_before:
        raise SystemExit('ABORT: размер банка изменился, %d -> %d'
                         % (size_before, len(bank.data)))
    log('   записано %d картинок (%d с новой шириной), банк не изменился '
        '(%d байт)' % (done, resized, size_before))
    if bank.cache_hits or bank.cache_misses:
        log('   кэш сжатия: %d потоков переиспользовано, %d посчитано'
            % (bank.cache_hits, bank.cache_misses))
    if missing:
        log('   ОСТАЛИСЬ АНГЛИЙСКИМИ: %d картинок не влезли в запись:'
            % len(missing))
        for i, name, exc in missing:
            log('      #%-6d %-46s %s' % (i, name, exc))
    return bank.data


# ---------------------------------------------------------------------- api
def build_ru(src, dst, allow_missing=False, log=say):
    """Собрать `src` -> `dst`.  Возвращает словарь со статистикой."""
    if not os.path.exists(src):
        raise SystemExit('нет исходного файла: %s' % src)
    started = time.time()
    log('== сборка')
    log('   оригинал: %s (%d байт)' % (src, os.path.getsize(src)))
    log('   результат: %s' % dst)

    replace = {}
    app = lf_app.App(src)
    stage = time.time()
    new_info, new_fonts = build_fonts(app, log)
    replace[8792] = app.encode_data(new_info, app.by_id[8792][0].flag, 8792)[0]
    replace[8793] = app.encode_data(new_fonts, app.by_id[8793][0].flag, 8793)[0]
    app.close()
    log('   этап: %.0f с' % (time.time() - stage))

    app = lf_app.App(src)
    stage = time.time()
    body, offsets, obj_known = build_objects(app, log)
    app.close()
    log('   этап: %.0f с' % (time.time() - stage))

    app = lf_app.App(src)
    stage = time.time()
    ereps, stats, toolong = build_events(app, log, known=obj_known)
    app.close()
    log('   этап: %.0f с' % (time.time() - stage))

    stage = time.time()
    bank = build_images(src, log, allow_missing=allow_missing)
    log('   этап: %.0f с' % (time.time() - stage))
    if bank is not None:
        replace[26214] = bank
        log('   тело чанка 26214: %d байт' % len(bank))

    log('== запись %s' % dst)
    total, value = lf_repack.rebuild(
        src, dst, body, offsets, replace=replace, replace_index=ereps)
    log('   готово: %d байт, контрольная сумма 0x%08X' % (total, value))
    log('   время: %.1f мин' % ((time.time() - started) / 60.0))
    return {
        'size': total,
        'checksum': value,
        'images': len(image_files()),
        'records': len(stats.get('used_keys', ())),
        'frames': stats.get('frames', 0),
        'raw': stats.get('raw', 0),
        'raw_too_long': len(toolong),
    }


def main(argv=None):
    """Разобрать аргументы командной строки и собрать перевод."""
    argv = list(sys.argv[1:] if argv is None else argv)
    allow = '--allow-missing' in argv
    args = [a for a in argv if not a.startswith('--')]
    if len(args) != 2:
        print('usage: python patcher/build.py <original.dat> <result.dat>')
        return 2
    build_ru(args[0], args[1], allow_missing=allow)
    return 0


if __name__ == '__main__':
    sys.exit(main())
