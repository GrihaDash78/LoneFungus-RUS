# -*- coding: utf-8 -*-
"""Переключение языка: русская сборка <-> оригинал.

    SwapLanguage.cmd  ->  python patcher/swap.py

В InstallRus лежит ровно один бинарник — та версия, которой сейчас нет в
игре.  Скрипт меняет его местами с `Lone Fungus.dat`, ничего не собирая:

* если в игре оригинал, а в InstallRus перевод — включает перевод;
* если в игре перевод, а в InstallRus оригинал — возвращает оригинал.

Три переименования на одном диске не оставляют папку с двумя копиями даже
на мгновение.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import common
from common import GAME_DAT, SLOT, say, die, human


def main():
    """Поменять местами файл игры и сохранённую версию в InstallRus."""
    common.setup_console()
    say('=' * 62)
    say('  Lone Fungus — переключение языка')
    say('=' * 62)
    say()
    say('Папка игры: %s' % common.GAME)
    say()

    if not os.path.exists(GAME_DAT):
        die('в корне игры нет файла "Lone Fungus.dat". '
            'Восстановите игру через Steam.')

    common.migrate_slot()
    common.drop_legacy_ru()

    if not os.path.exists(SLOT):
        die('в папке InstallRus нет файла "%s".\n'
            'Сначала запустите InstallRus.cmd — он соберёт перевод.'
            % os.path.basename(SLOT))

    game_kind = common.classify(GAME_DAT)
    slot_kind = common.classify(SLOT)
    say('Сейчас в игре: %s' % common.describe(GAME_DAT))
    say('В InstallRus:  %s' % common.describe(SLOT))
    say()

    if game_kind == 'ru' and slot_kind == 'original':
        target = 'оригинальная версия'
    elif game_kind == 'original' and slot_kind == 'ru':
        target = 'русский перевод'
    elif game_kind == 'ru' and slot_kind == 'ru':
        die('и в игре, и в InstallRus лежат русские сборки, а оригинала нет.\n'
            'Восстановите файл игры через Steam (Проверить целостность '
            'файлов) и запустите InstallRus.cmd.')
    elif game_kind == 'original' and slot_kind == 'original':
        die('в InstallRus нет готового перевода — только оригинал.\n'
            'Запустите InstallRus.cmd, чтобы собрать и установить перевод.')
    else:
        die('не удалось распознать файлы: в игре %s, в InstallRus %s.\n'
            'В Steam: Свойства игры - Установленные файлы - Проверить '
            'целостность файлов, затем запустите InstallRus.cmd.'
            % (common.describe(GAME_DAT), common.describe(SLOT)))

    say('Файлы:')
    say('   игра:      %s (%s байт)'
        % (os.path.basename(GAME_DAT), human(os.path.getsize(GAME_DAT))))
    say('   InstallRus: %s (%s байт)'
        % (os.path.basename(SLOT), human(os.path.getsize(SLOT))))
    say('Считаю контрольные суммы...')
    h_game = common.sha256_file(GAME_DAT, 'игра')
    h_slot = common.sha256_file(SLOT, 'InstallRus')
    say()

    common.swap_files(h_game, h_slot)

    stored = ('русский перевод' if target == 'оригинальная версия'
              else 'оригинальная версия')
    say()
    say('=' * 62)
    say('  ГОТОВО: в игре %s.' % target)
    say('=' * 62)
    say('В InstallRus теперь лежит %s (%s).'
        % (stored, os.path.basename(SLOT)))
    say('Запустите SwapLanguage.cmd ещё раз, чтобы переключить обратно.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
