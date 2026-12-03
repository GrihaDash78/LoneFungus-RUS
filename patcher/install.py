# -*- coding: utf-8 -*-
"""Установка русского перевода Lone Fungus.

Запускается из корня игры (рядом лежит папка InstallRus):

    InstallRus.cmd  ->  python patcher/install.py

Порядок работы:

1. Находит оригинальный `Lone Fungus.dat` (в корне игры или сохранённый в
   InstallRus) и определяет, не установлен ли уже перевод.
2. Если готовой сборки нет, собирает её во временный файл в корне игры.
   В самой папке InstallRus при этом остаётся не больше одного бинарника.
3. Проверяет собранный файл и только после этого ставит его в игру, убирая
   оригинал в InstallRus.

Повторный запуск переиспользует готовую сборку, если входные данные не
менялись.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common
from common import GAME, GAME_DAT, SLOT, STATE, say, die


class Tee(object):
    def __init__(self, stream, path):
        """Открыть журнал и запомнить поток, который нужно дублировать."""
        self.stream = stream
        self.fh = open(path, 'w', encoding='utf-8')
        self.fh.write('\ufeff')

    def write(self, text):
        """Записать текст одновременно в консоль и в журнал."""
        self.stream.write(text)
        self.fh.write(text)

    def flush(self):
        """Сбросить буферы консоли и журнала."""
        self.stream.flush()
        self.fh.flush()

    def close(self):
        """Закрыть файл журнала."""
        self.fh.close()


def load_state():
    """Прочитать ru_build.json с данными последней сборки или вернуть None."""
    try:
        with open(STATE, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return None


def save_state(data):
    """Сохранить данные сборки в ru_build.json, не прерывая установку при ошибке."""
    try:
        with open(STATE, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write('\n')
    except OSError as exc:
        say('   ВНИМАНИЕ: не удалось записать %s: %s'
            % (os.path.basename(STATE), exc))


def main():
    """Включить журнал, запустить установку и корректно закрыть его."""
    common.setup_console()
    log_path = os.path.join(common.ROOT, 'install.log')
    tee = Tee(sys.stdout, log_path)
    sys.stdout = tee
    try:
        return run()
    except KeyboardInterrupt:
        say()
        say('Прервано пользователем.')
        return 130
    finally:
        sys.stdout = tee.stream
        tee.close()
        say('Журнал: %s' % log_path)


def run():
    """Найти оригинал, собрать перевод, проверить его и поставить в игру."""
    started = time.time()
    say('=' * 62)
    say('  Lone Fungus — русский перевод: установка')
    say('=' * 62)
    say()

    common.check_python()
    if not common.require_modules():
        return 2

    if not os.path.isdir(GAME):
        die('не найдена папка игры: %s' % GAME)
    say('Папка игры: %s' % GAME)
    say('Пакет:      %s' % common.ROOT)
    say()

    # старое имя слота и старый формат с двумя бинарниками приводим к
    # нынешнему виду до всех проверок
    common.migrate_slot()
    common.drop_legacy_ru()

    has_game = os.path.exists(GAME_DAT)
    has_slot = os.path.exists(SLOT)
    if not has_game and not has_slot:
        die('в корне игры нет файла "Lone Fungus.dat", и сохранённой '
            'версии в InstallRus тоже нет.\n'
            'Положите папку InstallRus в корень игры (рядом с Lone Fungus.exe) '
            'и запустите снова.')

    game_kind = common.classify(GAME_DAT) if has_game else None
    slot_kind = common.classify(SLOT) if has_slot else None
    say('Сейчас в игре: %s' % common.describe(GAME_DAT))
    if has_slot:
        say('В InstallRus:  %s' % common.describe(SLOT))
    say()

    if game_kind == 'unknown':
        die('текущий "Lone Fungus.dat" не похож ни на оригинальную игру, '
            'ни на наш перевод.\n'
            'Возможно, он повреждён, изменён другой программой или это другая '
            'версия игры.\n'
            'В Steam: Свойства игры - Установленные файлы - Проверить '
            'целостность файлов, затем запустите установку снова.\n'
            '(Файл игры сейчас НЕ изменён.)')
    if slot_kind == 'unknown':
        say('ВНИМАНИЕ: файл в InstallRus не похож ни на оригинал, ни на '
            'перевод. Он будет заменён при установке.')
        say()

    # ---------------------------------------------------------- где оригинал
    if game_kind == 'original':
        src = GAME_DAT
        src_in_game = True
    elif slot_kind == 'original':
        src = SLOT
        src_in_game = False
    elif game_kind == 'ru' and slot_kind == 'ru':
        die('и в игре, и в InstallRus сейчас лежат русские сборки, а оригинала '
            'нет.\nВосстановите файл игры через Steam (Проверить целостность '
            'файлов) и запустите установку снова.')
    else:
        die('не удалось найти оригинальный "Lone Fungus.dat".\n'
            'Восстановите файлы игры в Steam: Свойства игры - Установленные '
            'файлы - Проверить целостность файлов, затем запустите установку '
            'снова.')

    if not os.path.exists(src):
        die('нет сохранённого оригинала в InstallRus. Восстановите файлы игры '
            'через Steam и запустите установку снова.')
    if common.classify(src) != 'original':
        die('сохранённый оригинал в InstallRus повреждён или уже переведён.\n'
            'Удалите файл "%s" и запустите установку снова.'
            % os.path.basename(SLOT))

    say('Считаю отпечатки файлов...')
    src_hash = common.sha256_file(src, 'оригинал')
    man = common.manifest_hash()
    say('   отпечаток данных перевода: %s' % man[:16])
    say()
    state = load_state()

    # ------------------------------------------ готовый перевод уже в слоте
    # В игре оригинал, в InstallRus лежит собранный перевод: можно поменять их
    # местами без пересборки.
    if game_kind == 'original' and slot_kind == 'ru':
        slot_hash = common.sha256_file(SLOT, 'перевод в InstallRus')
        if (state and state.get('manifest') == man
                and state.get('src') == src_hash
                and state.get('dst') == slot_hash):
            say('Готовая сборка уже лежит в InstallRus — пересобирать не нужно.')
            common.swap_files(src_hash, slot_hash,
                              'ставлю перевод, оригинал убираю в InstallRus')
            say()
            say('=' * 62)
            say('  ГОТОВО: игра запускается с русским переводом.')
            say('=' * 62)
            say('В InstallRus остался оригинал (%s).'
                % os.path.basename(SLOT))
            say('Запустите SwapLanguage.cmd, чтобы вернуть английскую версию.')
            say('Время установки: %.1f мин' % ((time.time() - started) / 60.0))
            return 0
        say('В InstallRus лежит другая сборка — пересоберу её заново.')
        say()

    # ------------------------------------------- перевод уже стоит в игре
    if game_kind == 'ru' and slot_kind == 'original':
        game_hash = common.sha256_file(GAME_DAT, 'перевод в игре')
        if (state and state.get('manifest') == man
                and state.get('src') == src_hash
                and state.get('dst') == game_hash):
            say('Перевод уже установлен — пересобирать нечего.')
            say('Чтобы вернуть оригинал, запустите SwapLanguage.cmd.')
            return 0
        say('Установленный перевод устарел относительно данных перевода — '
            'пересоберу.')
        say()

    # ------------------------------------------------------------- сборка
    tmp = GAME_DAT + '.new'
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except OSError as exc:
            die('не удалось убрать старый временный файл "%s": %s'
                % (os.path.basename(tmp), exc))

    import shutil

    size = os.path.getsize(src)
    need = size + 64 * 1024 * 1024
    free = shutil.disk_usage(GAME).free
    if free < need:
        die('не хватает места на диске: нужно около %.1f ГБ, '
            'свободно %.1f ГБ.\nОсвободите место в папке игры и '
            'запустите снова.' % (need / 2**30, free / 2**30))

    import build

    say('== сборка русского бинарника')
    say('   Временный файл: %s' % os.path.basename(tmp))
    say('   В InstallRus остаётся не больше одного бинарника.')
    say()
    try:
        build.build_ru(src, tmp)
    except SystemExit as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if exc.code not in (0, None):
            return exc.code
        raise
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    if not common.verify_build(src, tmp):
        say()
        say('Собранный файл оставлен для диагностики:')
        say('   %s' % tmp)
        die('проверка собранного файла не прошла — установка отменена, '
            'игра не изменена. Пришлите файл install.log.')

    dst_hash = common.sha256_file(tmp, 'готовая сборка')
    say()
    say('== установка в игру')
    if src_in_game:
        # Оригинал лежит в игре: сначала убираем его в единственный слот
        # InstallRus, затем ставим на его место перевод.
        try:
            common.move_file(GAME_DAT, SLOT, 'сохраняю оригинал')
        except SystemExit:
            say('Временный файл оставлен: %s' % tmp)
            raise
        try:
            os.replace(tmp, GAME_DAT)
        except OSError as exc:
            try:
                os.replace(SLOT, GAME_DAT)
            except OSError:
                pass
            die('не удалось поставить перевод в игру: %s. '
                'Оригинал возвращён на место.' % exc)
    else:
        # Оригинал уже в InstallRus; в игре старый перевод или файла нет.
        try:
            os.replace(tmp, GAME_DAT)
        except OSError as exc:
            die('не удалось поставить перевод в игру: %s. '
                'Старый файл игры не изменён.' % exc)

    save_state({
        'manifest': man,
        'src': src_hash,
        'dst': dst_hash,
        'size': os.path.getsize(GAME_DAT),
        'built': time.strftime('%Y-%m-%d %H:%M:%S'),
    })

    say()
    say('=' * 62)
    say('  ГОТОВО: игра запускается с русским переводом.')
    say('=' * 62)
    say('В InstallRus остался оригинал (%s).' % os.path.basename(SLOT))
    say('Запустите SwapLanguage.cmd, чтобы вернуть английскую версию.')
    say('Время установки: %.1f мин' % ((time.time() - started) / 60.0))
    return 0


if __name__ == '__main__':
    sys.exit(main())
