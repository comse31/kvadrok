#!/usr/bin/env python3
"""Проверка собранного APK перед публикацией (Android 15 / RuStore).

Скрипт валидирует то, из-за чего APK «не запускается на Android 15» и что
отклоняет модерация RuStore:

  * в APK есть нативные библиотеки arm64-v8a;
  * .so лежат без сжатия (STORED) и выровнены под 16 КБ в ZIP — иначе
    загрузчик Android 15 с 16 KB page size не сможет их замапить;
  * сегменты PT_LOAD внутри каждой .so выровнены под 16 КБ (ELF p_align).
    Это НЕ то же самое, что выравнивание в ZIP: если движок собран с
    max-page-size=4096, APK установится, но упадёт на старте с
    UnsatisfiedLinkError;
  * есть подписи схем v2 и v3 — на v1-only Android 15 отказывает в запуске;
  * resources.arsc хранится без сжатия и выровнен под 4 байта (требование
    Android 11+ при targetSdkVersion >= 30);
  * есть classes.dex, AndroidManifest.xml и launcher-activity;
  * есть adaptive icon (res/mipmap-anydpi-v26/ic_launcher*.xml) и растровые
    иконки mipmap;
  * minSdkVersion/targetSdkVersion в манифесте совпадают с game.project.

Проверки не требуют aapt2/apksigner/zipalign: ZIP, AndroidManifest.xml и ELF
читаются напрямую, поэтому скрипт работает на голом python3 (как на
self-hosted раннере).

Использование:
    python3 tools/check_apk.py dist/android/kvadrok/kvadrok.apk \
        [--manifest dist/android/kvadrok/AndroidManifest.xml] \
        [--game-project game.project]

Дополнительно печатается SHA-256 сертификата подписи. Если ключ подписи
сменился (например, секрет ANDROID_KEYSTORE_BASE64 не задан и bob создал
временный), RuStore отклонит обновление — Android не поставит APK поверх
версии с другой подписью. Чтобы это отловить до загрузки, передайте
ожидаемый отпечаток в --expected-cert-sha256 (или секрет
ANDROID_SIGNING_CERT_SHA256 в CI): несовпадение валит проверку.

Код возврата 1, если найдено хотя бы одно нарушение.
"""

import argparse
import hashlib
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

# Тип сегмента PT_LOAD в ELF.
PT_LOAD = 1

# Минимальное выравнивание resources.arsc (Android 11+).
ARSC_ALIGNMENT = 4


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


def zip_data_offset(raw, info):
    """Смещение данных записи в файле по её локальному заголовку."""
    header = raw[info.header_offset : info.header_offset + 30]
    if len(header) < 30:
        return None, None
    # struct zip_file_header: сигнатура, версия, флаги, метод, время, дата,
    # crc, размер сжатый, размер, длины имени и extra-поля.
    fields = struct.unpack("<IHHHHHIIIHH", header)
    method = fields[3]
    name_len, extra_len = fields[9], fields[10]
    return method, info.header_offset + 30 + name_len + extra_len


def read_elf_load_aligns(blob):
    """Выравнивания (p_align) сегментов PT_LOAD из ELF или None.

    Android 15 с 16 KB page size монтирует страницы по 16 КБ, и загрузчик
    отказывается мапить сегмент, если p_align меньше размера страницы.
    """
    if len(blob) < 64 or blob[:4] != b"\x7fELF":
        return None
    is_64 = blob[4] == 2
    endian = "<" if blob[5] == 1 else ">"
    if is_64:
        e_phoff = struct.unpack_from(endian + "Q", blob, 0x20)[0]
        e_phentsize = struct.unpack_from(endian + "H", blob, 0x36)[0]
        e_phnum = struct.unpack_from(endian + "H", blob, 0x38)[0]
    else:
        e_phoff = struct.unpack_from(endian + "I", blob, 0x1C)[0]
        e_phentsize = struct.unpack_from(endian + "H", blob, 0x2A)[0]
        e_phnum = struct.unpack_from(endian + "H", blob, 0x2C)[0]

    aligns = []
    for index in range(e_phnum):
        offset = e_phoff + index * e_phentsize
        if offset + e_phentsize > len(blob):
            break
        p_type = struct.unpack_from(endian + "I", blob, offset)[0]
        if p_type != PT_LOAD:
            continue
        # p_align — последнее поле Elf64_Phdr (8 байт) и Elf32_Phdr (4 байта).
        align_offset = offset + (48 if is_64 else 28)
        align_size = 8 if is_64 else 4
        if align_offset + align_size > len(blob):
            break
        aligns.append(struct.unpack_from(endian + ("Q" if is_64 else "I"),
                                         blob, align_offset)[0])
    return aligns


def check_native_libs(apk_path):
    """Библиотеки должны быть STORED, выровнены и собраны под 16 КБ."""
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
            method, data_offset = zip_data_offset(raw, info)
            if data_offset is None:
                errors.append("%s: обрезанный локальный заголовок ZIP" % info.filename)
                continue
            if method != 0:
                errors.append(
                    "%s сжат (method=%d), нужен STORED: при extractNativeLibs=false "
                    "библиотека должна лежать в APK без сжатия" % (info.filename, method)
                )
            if data_offset % PAGE_16K != 0:
                errors.append(
                    "%s не выровнен под 16 КБ в ZIP (смещение %d, остаток %d): "
                    "Android 15 с 16 KB page size не загрузит библиотеку"
                    % (info.filename, data_offset, data_offset % PAGE_16K)
                )

            aligns = read_elf_load_aligns(archive.read(info.filename))
            if aligns is None:
                errors.append("%s не является ELF-файлом" % info.filename)
                continue
            too_small = sorted({align for align in aligns if align < PAGE_16K})
            if too_small:
                errors.append(
                    "%s собран с p_align %s: сегменты PT_LOAD должны быть "
                    "выровнены минимум под 16 КБ (0x4000), иначе Android 15 "
                    "с 16 KB page size упадёт на dlopen с UnsatisfiedLinkError"
                    % (info.filename, ", ".join("0x%x" % a for a in too_small))
                )
    return errors


def read_signing_block(raw):
    """Пары (id, value) из APK Signing Block, либо None, если блока нет."""
    magic = raw.rfind(SIG_BLOCK_MAGIC)
    if magic < 0:
        return None

    # Блок подписи лежит непосредственно перед Central Directory:
    #   [размер блока (8)] [пары id-длина-значение ...] [размер блока (8)] [магия (16)]
    # Значение в обоих полях размера равно длине блока, включая завершающие 24 байта.
    block_size = struct.unpack("<Q", raw[magic - 8 : magic])[0]
    position = magic + 16 - block_size
    end = magic - 8
    if position < 0 or position > end:
        return None

    pairs = {}
    while position + 12 <= end:
        pair_len = struct.unpack("<Q", raw[position : position + 8])[0]
        if pair_len < 4 or position + 8 + pair_len > end:
            break
        ident = struct.unpack("<I", raw[position + 8 : position + 12])[0]
        pairs[ident] = raw[position + 12 : position + 8 + pair_len]
        position += 8 + pair_len
    return pairs


def _read_length_prefixed(data, offset):
    """Читает uint32-длину и следующий за ней блок."""
    if offset + 4 > len(data):
        return b"", len(data)
    length = struct.unpack_from("<I", data, offset)[0]
    start = offset + 4
    return data[start : start + length], start + length


def extract_signer_certificates(value):
    """DER-сертификаты подписантов из значения пары v2/v3.

    Структура APK Signature Scheme (v2 и v3 совпадают в этой части):
        value         = length-prefixed последовательность подписантов
        signer        = signed data, [min/max SDK у v3], signatures, public key
        signed data   = digests, certificates, additional attributes
        certificates  = length-prefixed последовательность DER-сертификатов
    """
    certificates = []
    signers, _ = _read_length_prefixed(value, 0)
    offset = 0
    while offset + 4 <= len(signers):
        signer, offset = _read_length_prefixed(signers, offset)
        signed_data, _ = _read_length_prefixed(signer, 0)
        # Первое поле signed data — дайджесты, их пропускаем.
        _, certs_offset = _read_length_prefixed(signed_data, 0)
        certs, _ = _read_length_prefixed(signed_data, certs_offset)
        cert_offset = 0
        while cert_offset + 4 <= len(certs):
            der, cert_offset = _read_length_prefixed(certs, cert_offset)
            if der:
                certificates.append(der)
    return certificates


def read_signer_sha256(apk_path):
    """SHA-256 сертификатов подписи (как apksigner --print-certs).

    Возвращает отсортированный список hex-дайджестов без дублей: одинаковый
    отпечаток у v2 и v3 означает одного и того же подписанта.
    """
    with open(apk_path, "rb") as handle:
        raw = handle.read()
    pairs = read_signing_block(raw)
    if not pairs:
        return []

    digests = set()
    for ident in (SIG_ID_V2, SIG_ID_V3):
        value = pairs.get(ident)
        if not value:
            continue
        for der in extract_signer_certificates(value):
            digests.add(hashlib.sha256(der).hexdigest())
    return sorted(digests)


def check_signatures(apk_path):
    """Должны присутствовать схемы подписи v2 и v3."""
    errors = []
    with open(apk_path, "rb") as handle:
        raw = handle.read()

    pairs = read_signing_block(raw)
    if pairs is None:
        return [
            "нет APK Signing Block — подпись только v1; Android 15 отказывает "
            "в запуске такого APK"
        ]

    if SIG_ID_V2 not in pairs:
        errors.append("нет подписи схемы v2 (нужна для Android 7+)")
    if SIG_ID_V3 not in pairs:
        errors.append("нет подписи схемы v3 (нужна для Android 9+)")
    return errors


def check_signer_identity(apk_path, expected_sha256):
    """Отпечаток сертификата подписи совпадает с ожидаемым.

    RuStore сопоставляет обновление с приложением по applicationId И ключу
    подписи. Если собрать APK временным ключом (секрет с .keystore не задан),
    приложение установится с нуля, но обновление поверх опубликованной версии
    система не поставит — модерация увидит «другой ключ».
    """
    errors = []
    digests = read_signer_sha256(apk_path)
    if digests:
        print("сертификат подписи SHA-256: %s" % ", ".join(digests))
    else:
        # Отсутствие отпечатка уже отловлено check_signatures.
        return errors

    expected = [
        part.strip().replace(":", "").replace(" ", "").lower()
        for part in (expected_sha256 or "").replace(";", ",").split(",")
        if part.strip()
    ]
    if not expected:
        print(
            "::notice::ожидаемый отпечаток не задан — сверьте значение выше с "
            "подписью опубликованной версии в консоли RuStore; чтобы проверка "
            "выполнялась автоматически, задайте секрет "
            "ANDROID_SIGNING_CERT_SHA256"
        )
        return errors

    if not any(digest in expected for digest in digests):
        errors.append(
            "ключ подписи не совпадает с ожидаемым: APK подписан %s, а ожидался "
            "%s. RuStore отклонит обновление — проверьте секреты "
            "ANDROID_KEYSTORE_BASE64/ANDROID_KEYSTORE_PASSWORD"
            % (", ".join(digests), ", ".join(expected))
        )
    return errors


def check_resources_arsc(apk_path):
    """resources.arsc без сжатия и выровнен под 4 байта (Android 11+)."""
    errors = []
    with open(apk_path, "rb") as handle:
        raw = handle.read()
    with zipfile.ZipFile(apk_path) as archive:
        entries = {
            info.filename: info
            for info in archive.infolist()
            if info.filename == "resources.arsc"
        }
    if not entries:
        return ["в APK нет resources.arsc"]

    info = entries["resources.arsc"]
    method, data_offset = zip_data_offset(raw, info)
    if method != 0:
        errors.append(
            "resources.arsc сжат (method=%d): Android 11+ при targetSdkVersion "
            ">= 30 не установит такой APK" % method
        )
    if data_offset % ARSC_ALIGNMENT != 0:
        errors.append(
            "resources.arsc не выровнен под %d байта (смещение %d): Android 11+ "
            "откажет в установке" % (ARSC_ALIGNMENT, data_offset)
        )
    return errors


def check_launchable(apk_path):
    """Есть минимальный набор для запуска: dex, манифест, launcher-activity."""
    errors = []
    with zipfile.ZipFile(apk_path) as archive:
        names = set(archive.namelist())
        manifest = b""
        if "AndroidManifest.xml" in names:
            manifest = archive.read("AndroidManifest.xml")
    if "classes.dex" not in names:
        errors.append("в APK нет classes.dex — без него нет DefoldActivity")
    if "AndroidManifest.xml" not in names:
        errors.append("в APK нет AndroidManifest.xml")
    # Бинарный AXML хранит строки в UTF-16LE, поэтому имена классов ищутся
    # без разбора структуры: достаточно убедиться, что они вообще есть.
    if manifest:
        text = manifest.decode("utf-16-le", errors="ignore")
        if "com.dynamo.android.DefoldActivity" not in text:
            errors.append(
                "в манифесте нет launcher-activity com.dynamo.android.DefoldActivity"
            )
    return errors


def check_icons(apk_path):
    """Adaptive icon и растровые mipmap-иконки."""
    errors = []
    with zipfile.ZipFile(apk_path) as archive:
        names = archive.namelist()
    if not any("mipmap-anydpi" in name and "ic_launcher" in name for name in names):
        errors.append(
            "нет adaptive icon (res/mipmap-anydpi-v26/ic_launcher.xml): на Android 8+ "
            "иконка будет отличаться от иконки витрины (RuStore, п. 6.6)"
        )
    if not any("/mipmap-" in name and "ic_launcher" in name for name in names):
        errors.append("нет растровых иконок res/mipmap-*/ic_launcher*.png")
    return errors


# Ключи game.project, которые bob НЕ читает. Они выглядят правдоподобно,
# поэтому их легко добавить по ошибке, а эффекта нет: значение молча
# игнорируется и подставляется default из meta.properties. Именно так
# в сборке 1.1(2) остался `min_sdk_version = 23`, из-за чего APK объявлял
# minSdkVersion 21 вместо 26.
OBSOLETE_PROJECT_KEYS = {
    "min_sdk_version": "minimum_sdk_version",
    "max_sdk_version": "maximum_sdk_version",
    "icons": "app_icon_36x36 … app_icon_192x192 (по одному ключу на размер)",
    "icon": "app_icon_192x192",
}

# Секции game.project, в которых действуют эти ключи.
SCANNED_SECTIONS = ("android",)


def check_game_project(game_project):
    """Устаревшие/неверные ключи Android-секции в game.project."""
    errors = []
    if not game_project or not os.path.isfile(game_project):
        return errors

    section = None
    with open(game_project, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip()
                continue
            if section not in SCANNED_SECTIONS or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            replacement = OBSOLETE_PROJECT_KEYS.get(key)
            if replacement:
                errors.append(
                    "game.project:%d: ключ android.%s не читается bob — значение "
                    "игнорируется. Используйте %s" % (number, key, replacement)
                )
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
            + check_resources_arsc(apk_path)
            + check_launchable(apk_path)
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
    parser.add_argument(
        "--expected-cert-sha256",
        default=os.environ.get("ANDROID_SIGNING_CERT_SHA256", ""),
        help="ожидаемый SHA-256 сертификата подписи (как apksigner --print-certs). "
        "Несколько значений — через запятую. По умолчанию берётся из "
        "ANDROID_SIGNING_CERT_SHA256; если не задано, отпечаток только печатается",
    )
    args = parser.parse_args(argv)

    if not os.path.isfile(args.apk):
        print("::error::APK не найден: %s" % args.apk)
        return 1

    errors = (
        check_game_project(args.game_project)
        + build_apk_errors(args.apk)
        + check_signer_identity(args.apk, args.expected_cert_sha256)
        + check_manifest(args.manifest, args.game_project)
    )

    if errors:
        for error in errors:
            print("::error::%s" % error)
        return 1

    print(
        "APK прошёл проверки: arm64-v8a, STORED + выравнивание 16 КБ в ZIP, "
        "ELF p_align 16 КБ, подписи v2/v3, resources.arsc, classes.dex, "
        "launcher-activity, adaptive icon"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
