#!/usr/bin/env python3
"""Проверка собранного APK перед публикацией (Android 15 / RuStore).

Скрипт валидирует то, из-за чего APK «не запускается на Android 15» и что
отклоняет модерация RuStore:

  * в APK есть нативные библиотеки arm64-v8a;
  * .so лежат без сжатия (STORED) и выровнены под 16 КБ — иначе загрузчик
    Android 15 с 16 KB page size не сможет их замапить (UnsatisfiedLinkError);
  * есть подписи схем v2 и v3 — на v1-only Android 15 отказывает в запуске;
  * есть adaptive icon (res/mipmap-anydpi-v26/ic_launcher*.xml) и растровые
    иконки mipmap;
  * minSdkVersion/targetSdkVersion в манифесте совпадают с game.project.

Проверки не требуют aapt2/apksigner/zipalign: ZIP и AndroidManifest.xml
читаются напрямую, поэтому скрипт работает на голом python3 (как на
self-hosted раннере).

Использование:
    python3 tools/check_apk.py dist/android/kvadrok/kvadrok.apk \
        [--manifest dist/android/kvadrok/AndroidManifest.xml] \
        [--game-project game.project]

Код возврата 1, если найдено хотя бы одно нарушение.
"""

import argparse
import os
import re
import struct
import sys
import zipfile

# Идентификаторы пар в APK Signing Block.
SIG_ID_V2 = 0x7109871A
SIG_ID_V3 = 0xF05368C0
SIG_BLOCK_MAGIC = b"APK Sig Block 42"
PAGE_16K = 16384


def read_project_value(path, key):
    """Читает значение key из game.project (плоский INI-подобный формат)."""
    if not path or not os.path.isfile(path):
        return None
    pattern = re.compile(r"^\s*%s\s*=\s*(.+?)\s*$" % re.escape(key))
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            match = pattern.match(line)
            if match:
                return match.group(1)
    return None


def check_native_libs(apk_path):
    """Библиотеки должны быть STORED и выровнены под 16 КБ."""
    errors = []
    with open(apk_path, "rb") as handle:
        raw = handle.read()
    with zipfile.ZipFile(apk_path) as archive:
        libs = [
            info
            for info in archive.infolist()
            if info.filename.startswith("lib/") and info.filename.endswith(".so")
        ]
        if not any(info.filename.startswith("lib/arm64-v8a/") for info in libs):
            errors.append(
                "в APK нет библиотек arm64-v8a (найдено: %s)"
                % ([info.filename for info in libs] or "ничего")
            )
        for info in libs:
            header = raw[info.header_offset : info.header_offset + 30]
            if len(header) < 30:
                errors.append("%s: обрезанный локальный заголовок ZIP" % info.filename)
                continue
            fields = struct.unpack("<IHHHHHIIIHH", header)
            method = fields[3]
            name_len, extra_len = fields[9], fields[10]
            data_offset = info.header_offset + 30 + name_len + extra_len
            if method != 0:
                errors.append(
                    "%s сжат (method=%d), нужен STORED: при extractNativeLibs=false "
                    "библиотека должна лежать в APK без сжатия" % (info.filename, method)
                )
            if data_offset % PAGE_16K != 0:
                errors.append(
                    "%s не выровнен под 16 КБ (смещение %d, остаток %d): "
                    "Android 15 с 16 KB page size не загрузит библиотеку"
                    % (info.filename, data_offset, data_offset % PAGE_16K)
                )
    return errors


def check_signatures(apk_path):
    """Должны присутствовать схемы подписи v2 и v3."""
    errors = []
    with open(apk_path, "rb") as handle:
        raw = handle.read()

    magic = raw.rfind(SIG_BLOCK_MAGIC)
    if magic < 0:
        return [
            "нет APK Signing Block — подпись только v1; Android 15 отказывает "
            "в запуске такого APK"
        ]

    # Блок подписи лежит непосредственно перед Central Directory:
    #   [размер блока (8)] [пары id-длина-значение ...] [размер блока (8)] [магия (16)]
    # Значение в обоих полях размера равно длине блока, включая завершающие 24 байта.
    block_size = struct.unpack("<Q", raw[magic - 8 : magic])[0]
    position = magic + 16 - block_size - 8 + 8
    end = magic - 8
    ids = set()
    while position < end:
        pair_len = struct.unpack("<Q", raw[position : position + 8])[0]
        if pair_len < 4 or position + 8 + pair_len > end + 8:
            break
        ids.add(struct.unpack("<I", raw[position + 8 : position + 12])[0])
        position += 8 + pair_len

    if SIG_ID_V2 not in ids:
        errors.append("нет подписи схемы v2 (нужна для Android 7+)")
    if SIG_ID_V3 not in ids:
        errors.append("нет подписи схемы v3 (нужна для Android 9+)")
    return errors


def check_icons(apk_path):
    """Adaptive icon и растровые mipmap-иконки."""
    errors = []
    with zipfile.ZipFile(apk_path) as archive:
        names = archive.namelist()
    if not any(name.startswith("res/mipmap-anydpi-v26/ic_launcher") for name in names):
        errors.append(
            "нет adaptive icon (res/mipmap-anydpi-v26/ic_launcher.xml): на Android 8+ "
            "иконка будет отличаться от иконки витрины (RuStore, п. 6.6)"
        )
    if not any("/mipmap-" in name and "ic_launcher" in name for name in names):
        errors.append("нет растровых иконок res/mipmap-*/ic_launcher*.png")
    return errors


def check_manifest(manifest_path, game_project):
    """minSdkVersion/targetSdkVersion должны совпадать с game.project."""
    errors = []
    if not manifest_path or not os.path.isfile(manifest_path):
        print(
            "::warning::манифест для сверки не найден: %s — сверка SDK пропущена"
            % manifest_path
        )
        return errors

    with open(manifest_path, encoding="utf-8") as handle:
        content = handle.read()

    found_min = re.search(r'android:minSdkVersion="(\d+)"', content)
    found_target = re.search(r'android:targetSdkVersion="(\d+)"', content)
    print(
        "манифест: minSdkVersion=%s targetSdkVersion=%s"
        % (found_min.group(1) if found_min else "нет",
           found_target.group(1) if found_target else "нет")
    )

    expected_min = read_project_value(game_project, "minimum_sdk_version")
    expected_target = read_project_value(game_project, "target_sdk_version")

    if expected_min:
        if not found_min:
            errors.append('в манифесте нет android:minSdkVersion (ожидалось %s)' % expected_min)
        elif found_min.group(1) != expected_min:
            errors.append(
                "minSdkVersion в APK = %s, а в game.project minimum_sdk_version = %s"
                % (found_min.group(1), expected_min)
            )
    if expected_target:
        if not found_target:
            errors.append(
                'в манифесте нет android:targetSdkVersion (ожидалось %s)' % expected_target
            )
        elif found_target.group(1) != expected_target:
            errors.append(
                "targetSdkVersion в APK = %s, а в game.project target_sdk_version = %s"
                % (found_target.group(1), expected_target)
            )
    return errors


def build_apk_errors(apk_path):
    try:
        return (
            check_native_libs(apk_path)
            + check_signatures(apk_path)
            + check_icons(apk_path)
        )
    except zipfile.BadZipFile:
        return ["%s не является корректным ZIP/APK" % apk_path]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("apk", help="путь к собранному APK")
    parser.add_argument(
        "--manifest",
        default=None,
        help="AndroidManifest.xml из папки бандла (для сверки SDK)",
    )
    parser.add_argument(
        "--game-project", default="game.project", help="путь к game.project"
    )
    args = parser.parse_args(argv)

    if not os.path.isfile(args.apk):
        print("::error::APK не найден: %s" % args.apk)
        return 1

    errors = build_apk_errors(args.apk) + check_manifest(args.manifest, args.game_project)

    if errors:
        for error in errors:
            print("::error::%s" % error)
        return 1

    print(
        "APK прошёл проверки: arm64-v8a, STORED + выравнивание 16 КБ, "
        "подписи v2/v3, adaptive icon"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
