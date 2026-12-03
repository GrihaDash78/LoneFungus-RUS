# -*- coding: utf-8 -*-
"""Общий код установщика: пути, проверки, копирование, верификация."""
import hashlib
import json
import os
import shutil
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))     # InstallRus\\patcher
ROOT = os.path.dirname(HERE)                          # InstallRus
GAME = os.path.dirname(ROOT)                          # корень игры

TEXTS = os.path.join(ROOT, 'texts')
IMAGES = os.path.join(ROOT, 'images')
FONTS = os.path.join(HERE, 'fonts')

GAME_DAT = os.path.join(GAME, 'Lone Fungus.dat')
# Единственный бинарник внутри InstallRus.  Он хранит ту версию, которой нет
# в игре: сначала оригинал, после SwapLanguage — перевод.  Имя нейтральное:
# файл может быть и оригиналом, и переводом, поэтому «original» в нём врал бы.
SLOT = os.path.join(ROOT, 'Lone Fungus backup.dat')
# Старое имя слота: в нём мог лежать уже переведённый файл, хотя имя говорило
# «original».  При запуске переименовываем его в SLOT.
LEGACY_SLOT = os.path.join(ROOT, 'Lone Fungus original.dat')
# Файл старого формата (два бинарника в InstallRus).  Скрипты его удаляют.
RU = os.path.join(ROOT, 'Lone Fungus ru.dat')
STATE = os.path.join(ROOT, 'ru_build.json')

# Пары английская/русская строка из чанка 8790: русская есть -> файл уже
# переведён, английская без русской -> это оригинал.
MARKERS = [
    ('Windowed', 'Оконный'),
    ('VIBRANCE', 'НАСЫЩЕННОСТЬ'),
    ('Unlocked by talking to all Major Statues',
     'Разблокируется за разговор со всеми крупными статуями'),
]

REQUIRED = ('PIL', 'zopfli', 'fontTools')


def setup_console():
    """Переключить stdout и stderr на UTF-8, чтобы русский текст не ломался."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            try:
                stream.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass


def say(text=''):
    """Напечатать строку и сразу сбросить буфер вывода."""
    print(text, flush=True)


def die(text):
    """Показать сообщение об ошибке и завершить установку с кодом 1."""
    say()
    say('ОШИБКА: ' + text)
    raise SystemExit(1)


def human(n):
    """Отформатировать число с пробелами между разрядами."""
    return '{:,}'.format(n).replace(',', ' ')


def check_python():
    """Убедиться, что интерпретатор не старше Python 3.8."""
    if sys.version_info < (3, 8):
        die('нужен Python 3.8 или новее (сейчас %d.%d)'
            % (sys.version_info[0], sys.version_info[1]))


def check_modules():
    """Проверить зависимости; вернуть список отсутствующих."""
    missing = []
    for name in REQUIRED:
        try:
            __import__(name)
        except Exception:
            missing.append(name)
    return missing


def require_modules():
    """Проверить библиотеки и, если чего-то нет, подсказать команду установки."""
    missing = check_modules()
    if not missing:
        return True
    say()
    say('Не хватает Python-библиотек: %s' % ', '.join(missing))
    say('Установите их для этого интерпретатора:')
    say()
    say('    "%s" -m pip install Pillow zopfli fonttools' % sys.executable)
    say()
    say('(если у вас несколько Python, команда выше ставит библиотеки именно '
        'в тот, который запускает установщик)')
    return False


# ------------------------------------------------------------------ hashing
def sha256_file(path, label=None):
    """Посчитать SHA-256 файла потоком и вернуть hex-строку."""
    h = hashlib.sha256()
    size = os.path.getsize(path)
    step = 1 << 24
    done = 0
    if label:
        say('   %s: %s' % (label, human(size) + ' байт'))
    with open(path, 'rb') as fh:
        while True:
            chunk = fh.read(step)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
    return h.hexdigest()


def same_file(a, b):
    """Сравнить два файла по размеру и SHA-256."""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
    except OSError:
        return False
    return sha256_file(a) == sha256_file(b)


def manifest_hash():
    """Отпечаток всех входных данных: тексты, картинки, код, шрифты."""
    h = hashlib.sha256()
    items = []
    for folder in (TEXTS, IMAGES, FONTS, HERE):
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            if folder == HERE and not (
                    name.endswith('.py') or name in ('image_plan.json',)):
                continue
            if folder == FONTS and not name.endswith('.ttf'):
                continue
            items.append(path)
    for path in sorted(items):
        rel = os.path.relpath(path, ROOT).replace('\\', '/')
        h.update(rel.encode('utf-8') + b'\x00')
        with open(path, 'rb') as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
        h.update(b'\x00')
    return h.hexdigest()


# ------------------------------------------------------------- binary kinds
def classify(path):
    """'original', 'ru' или 'unknown' по строкам чанка 8790."""
    import lf_app
    import lf_repack

    try:
        app = lf_app.App(path)
    except Exception:
        return 'unknown'
    try:
        need = (8790, 8791, 8770, 8792, 8793, 26214, 13107)
        if any(i not in app.by_id for i in need):
            return 'unknown'
        blocks = lf_repack.read_blocks(app)
    except Exception:
        return 'unknown'
    finally:
        try:
            app.close()
        except Exception:
            pass

    en = ru = 0
    for block in blocks:
        text = bytes(block).decode('utf-16-le', 'replace')
        for english, russian in MARKERS:
            if russian in text:
                ru += 1
            elif english in text:
                en += 1
    if ru:
        return 'ru'
    if en:
        return 'original'
    return 'unknown'


def describe(path):
    """Коротко описать файл: версия (оригинал или перевод) и размер."""
    if not os.path.exists(path):
        return 'нет файла'
    size = human(os.path.getsize(path))
    kind = classify(path)
    label = {'original': 'оригинал', 'ru': 'русский перевод',
             'unknown': 'неизвестный файл'}[kind]
    return '%s (%s байт)' % (label, size)


# ---------------------------------------------------------------- copying
def copy_binary(src, dst, label):
    """Скопировать 600 МБ с промежуточным файлом и подменой."""
    tmp = dst + '.part'
    say('   %s: %s -> %s' % (label, os.path.basename(src),
                            os.path.basename(dst)))
    try:
        with open(src, 'rb') as fin, open(tmp, 'wb') as fout:
            while True:
                chunk = fin.read(1 << 24)
                if not chunk:
                    break
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp, dst)
    except PermissionError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        die('нет прав на запись в %s. Закройте игру и, если папка игры '
            'защищена, запустите от имени администратора.' % os.path.dirname(dst))
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        die('не удалось скопировать файл: %s' % exc)


def move_file(src, dst, label=None):
    """Перенести файл; при другой файловой системе — копия и удаление."""
    if label:
        say('   %s: %s -> %s' % (label, os.path.basename(src),
                                os.path.basename(dst)))
    try:
        os.replace(src, dst)
        return
    except OSError:
        if not os.path.exists(src):
            die('исчез файл %s — проверьте папку и запустите снова'
                % os.path.basename(src))
    try:
        copy_binary(src, dst, label or 'переношу файл')
        os.remove(src)
    except OSError as exc:
        die('не удалось перенести файл %s: %s'
            % (os.path.basename(src), exc))


def migrate_slot():
    """Переименовать слот старого образца в нейтральное имя.

    Раньше единственный сохранённый бинарник всегда назывался
    ``Lone Fungus original.dat``, даже когда после SwapLanguage в нём лежал
    перевод.  Теперь он называется ``Lone Fungus backup.dat``: имя честно
    говорит, что это просто вторая версия, а не обязательно оригинал.
    """
    if not os.path.exists(LEGACY_SLOT):
        return
    if not os.path.exists(SLOT):
        say('   переименовываю сохранённую версию: %s -> %s'
            % (os.path.basename(LEGACY_SLOT), os.path.basename(SLOT)))
        move_file(LEGACY_SLOT, SLOT, 'обновляю имя файла')
        return
    if same_file(LEGACY_SLOT, SLOT):
        say('   убираю дубликат старого имени: %s'
            % os.path.basename(LEGACY_SLOT))
        try:
            os.remove(LEGACY_SLOT)
        except OSError as exc:
            die('не удалось удалить "%s": %s. Закройте игру и запустите снова.'
                % (os.path.basename(LEGACY_SLOT), exc))
        return
    die('в папке InstallRus два разных файла: "%s" и "%s".\n'
        'Оставьте только "%s" — это сохранённая вторая версия игры.'
        % (os.path.basename(SLOT), os.path.basename(LEGACY_SLOT),
           os.path.basename(SLOT)))


def drop_legacy_ru():
    """Убрать второй бинарник старого формата, если он остался."""
    if not os.path.exists(RU):
        return
    if not os.path.exists(SLOT):
        # оригинала в слоте нет; удалять старую сборку можно только если
        # оригинал лежит в игре — иначе мы потеряем единственную копию
        if not os.path.exists(GAME_DAT) or classify(GAME_DAT) != 'original':
            die('в папке InstallRus два файла: "%s" и "%s", а сохранённого '
                'оригинала нет.\nУдалите "%s" и запустите снова.'
                % (os.path.basename(SLOT), os.path.basename(RU),
                   os.path.basename(RU)))
    say('   убираю устаревший второй бинарник: %s'
        % os.path.basename(RU))
    try:
        os.remove(RU)
    except OSError as exc:
        die('не удалось удалить "%s": %s. Закройте игру и запустите снова.'
            % (os.path.basename(RU), exc))


def swap_files(game_hash, slot_hash, label='меняю файлы местами'):
    """Поменять местами файл игры и единственный файл в InstallRus.

    Три переименования на одном диске: игра -> .swap, слот -> игра,
    .swap -> слот.  В InstallRus в любой момент остаётся не больше одного
    бинарника.  При сбое предыдущее состояние восстанавливается.
    """
    say('   %s' % label)
    tmp = GAME_DAT + '.swap'
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except OSError as exc:
            die('не удалось убрать временный файл "%s": %s'
                % (os.path.basename(tmp), exc))

    try:
        os.replace(GAME_DAT, tmp)
    except PermissionError:
        die('нет доступа к "%s". Закройте игру и запустите снова.'
            % os.path.basename(GAME_DAT))
    except OSError as exc:
        die('не удалось переставить "%s": %s'
            % (os.path.basename(GAME_DAT), exc))

    try:
        os.replace(SLOT, GAME_DAT)
    except OSError as exc:
        try:
            os.replace(tmp, GAME_DAT)
        except OSError:
            pass
        die('не удалось поставить файл из InstallRus: %s. '
            'Файлы восстановлены, игра не изменена.' % exc)

    try:
        os.replace(tmp, SLOT)
    except OSError as exc:
        # вернуть всё назад: игра -> слот, .swap -> игра
        try:
            os.replace(GAME_DAT, SLOT)
            os.replace(tmp, GAME_DAT)
            note = 'файлы восстановлены'
        except OSError:
            note = ('верните "%s" в корень игры вручную' %
                    os.path.basename(tmp))
        die('не удалось завершить перестановку: %s (%s)' % (exc, note))

    new_game = sha256_file(GAME_DAT)
    new_slot = sha256_file(SLOT)
    if new_game != slot_hash or new_slot != game_hash:
        # редкий сбой: вернуть исходный вариант и не оставить полу-свап
        try:
            os.replace(GAME_DAT, tmp)
            os.replace(SLOT, GAME_DAT)
            os.replace(tmp, SLOT)
            note = 'файлы восстановлены'
        except OSError:
            note = 'проверьте содержимое InstallRus вручную'
        die('после перестановки файлы не совпали. %s' % note)
    return new_game, new_slot


# ------------------------------------------------------------ verification
def _record_hashes(bank):
    """Вернуть SHA-1 каждой записи банка изображений."""
    return [hashlib.sha1(bytes(bank.data[r['pos']:r['pos'] + 12 + r['csize']]))
            .digest() for r in bank.index]


def verify_checksum(path):
    """Пересчитать защитную контрольную сумму файла и сравнить с записанной."""
    import io

    import lf_app
    import lf_ccn
    import lf_crypt
    import lf_repack

    with open(path, 'rb') as fh:
        raw = fh.read()
    header = lf_ccn.read_header(io.BytesIO(raw))
    chunks = lf_ccn.read_chunks(io.BytesIO(raw), header, load_payload=False)
    start = end = prot = None
    off = header['chunks_off']
    for c in chunks:
        if c.cid == lf_repack.CHUNK_CS_START:
            start = off
        if c.cid == lf_repack.CHUNK_PROTECT:
            end = off
            prot = off + 8
            break
        off += 8 + c.size
    if start is None or end is None:
        return False, 'не найдены служебные чанки контрольной суммы'
    value = lf_repack.checksum(raw[start:end])
    app = lf_app.App(path)
    table = app.table
    app.close()
    got = struct.unpack('<I', lf_crypt.transform_chunk(
        table, bytearray(raw[prot:prot + 4])))[0]
    return value == got, '0x%08X' % got


def _font_slots(path):
    """Вернуть вес и наличие кириллицы для каждого слота Pixel Operator."""
    import io
    import zlib

    import lf_app
    import lf_fonts
    from fontTools.ttLib import TTFont

    app = lf_app.App(path)
    try:
        info = app.decode(app.by_id[8792][0])
        fonts = app.decode(app.by_id[8793][0])
    finally:
        app.close()
    slots = []
    for _i, name, tail in lf_fonts.parse(info, fonts):
        if name != 'Pixel Operator':
            continue
        _dec, comp = struct.unpack_from('<II', fonts, tail)
        ttf = zlib.decompress(fonts[tail + 8:tail + 8 + comp])
        cmap = lf_fonts.cmap(ttf)
        face = TTFont(io.BytesIO(ttf), lazy=True)
        weight = face['OS/2'].usWeightClass
        face.close()
        slots.append((weight, ord('Ж') in cmap and ord('ё') in cmap))
    return slots


def verify_build(src, dst, allow_missing=False):
    """Проверить готовый файл: банк, картинки, тексты, шрифт, сумму."""
    import lf_imgbank
    from PIL import Image

    ok = True
    say('== проверка результата')

    src_bank = lf_imgbank.Bank(src)
    dst_bank = lf_imgbank.Bank(dst)
    if dst_bank.count != src_bank.count:
        say('   ОШИБКА: число записей банка %d != %d'
            % (dst_bank.count, src_bank.count))
        return False
    if len(dst_bank.data) != len(src_bank.data):
        say('   ОШИБКА: размер банка %d != %d'
            % (len(dst_bank.data), len(src_bank.data)))
        return False
    say('   банк изображений: %s записей, длина не изменилась (%s байт)'
        % (dst_bank.count, human(len(dst_bank.data))))

    h_src = _record_hashes(src_bank)
    h_dst = _record_hashes(dst_bank)
    diff = {i for i in range(src_bank.count) if h_src[i] != h_dst[i]}

    import glob
    files = {}
    for path in sorted(glob.glob(os.path.join(IMAGES, '*.png'))):
        name = os.path.basename(path)
        if name.endswith('_ru.png') and name.split('_')[0].isdigit():
            files[int(name.split('_')[0])] = path
    expected = set(files)
    unexpected = sorted(diff - expected)
    missing = sorted(expected - diff)
    if unexpected:
        say('   ОШИБКА: изменены посторонние картинки: %s' % unexpected[:20])
        ok = False
    if missing and not allow_missing:
        say('   ОШИБКА: не записались картинки: %s' % missing[:20])
        ok = False

    bad = 0
    for i in sorted(files):
        im = Image.open(files[i]).convert('RGB')
        got = dst_bank.get(i).convert('RGB')
        if got.size != im.size:
            if got.size[0] == im.size[0] + 1:      # дубль последней колонки
                got = got.crop((0, 0, im.size[0], im.size[1]))
            else:
                say('   ОШИБКА: #%d размер %s != %s'
                    % (i, got.size, im.size))
                bad += 1
                continue
        if got.tobytes() != im.tobytes():
            say('   ОШИБКА: #%d пиксели отличаются от PNG' % i)
            bad += 1
    if bad:
        ok = False
    say('   картинок совпало с PNG: %d/%d' % (len(files) - bad, len(files)))

    # тексты чанка 8790 (каждый блок декодируется отдельно: склейка сырых
    # блоков сдвигает UTF-16, если длина блока нечётная)
    import lf_app
    import lf_repack

    app = lf_app.App(dst)
    try:
        blocks = lf_repack.read_blocks(app)
    finally:
        app.close()
    en_hit = set()
    ru_hit = set()
    for block in blocks:
        text = bytes(block).decode('utf-16-le', 'replace')
        for english, russian in MARKERS:
            if russian in text:
                ru_hit.add(russian)
            elif english in text:
                en_hit.add(english)
    if ru_hit and not en_hit:
        say('   строки объектов переведены (%d маркеров)' % len(ru_hit))
    else:
        say('   ОШИБКА: строки объектов не переведены '
            '(англ. %d, рус. %d)' % (len(en_hit), len(ru_hit)))
        ok = False

    slots = _font_slots(dst)
    weights = sorted({w for w, cyr in slots if cyr})
    if slots and all(cyr for _w, cyr in slots):
        say('   шрифт с кириллицей: все слоты (веса %s)'
            % ', '.join(str(w) for w in weights))
    else:
        say('   ОШИБКА: шрифт неполный (веса %s) — часть текста останется '
            'без кириллицы' % (', '.join(str(w) for w, _c in slots) or 'нет'))
        ok = False

    good, value = verify_checksum(dst)
    if good:
        say('   контрольная сумма сходится (%s)' % value)
    else:
        say('   ОШИБКА: контрольная сумма %s не сходится' % value)
        ok = False

    return ok
