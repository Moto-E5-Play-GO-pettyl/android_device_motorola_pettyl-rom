#!/usr/bin/env python3
"""Corrige un OTA de LineageOS para recoveries OrangeFox/TWRP antiguos.

Problema: los OTA con `compatibility.zip` hacen que OrangeFox/TWRP ejecute
`verify_package_compatibility()` (VINTF/Treble). En dispositivos sin kernel
"qualificado" o con recovery cuya sepolicy no cumple la matriz Android 10 esa
verificacion falla con "Zip Treble compatibility error!" / "Invalid zip file
format!" (AOSP b/114240221). La solucion oficial de AOSP es empaquetar el OTA
con `--skip_compatibility_check`, es decir, sin `compatibility.zip`.

Este script:
  1. Quita `compatibility.zip` del ZIP reescribiendolo a nivel de bytes, sin
     recomprimir ni alterar el contenido de las demas entradas.
  2. Conserva la firma whole-file de SignApk: reemplaza la firma RSA del
     PKCS#7 original por una nueva calculada sobre el ZIP corregido, usando la
     misma clave (testkey de AOSP) y el mismo algoritmo de digest.
  3. Verifica integridad (CRC), lista de entradas, contenido identico de cada
     entrada conservada, offset de `META-INF/com/android/metadata` declarado en
     `ota-property-files`, y la firma whole-file resultante.

Modos:
  Edicion:
    fix_ota_compat.py --input ORIGEN.zip --output SALIDA.zip \
        --remove compatibility.zip --key testkey.pk8
  Solo verificacion (para CI):
    fix_ota_compat.py --input ROM.zip --verify-only --key testkey.pk8

Solo usa la biblioteca estandar de Python 3.
"""
import argparse
import hashlib
import os
import pathlib
import struct
import sys
import zipfile

EOCD_SIG = b"PK\x05\x06"
CD_SIG = b"PK\x01\x02"
LFH_SIG = b"PK\x03\x04"
SIGN_PREFIX = b"signed by SignApk\x00"
COMPAT_ENTRY_DEFAULT = "compatibility.zip"
METADATA_ENTRY = "META-INF/com/android/metadata"
DIGEST_INFO = {
    "sha256": bytes.fromhex("3031300d060960864801650304020105000420"),
    "sha1": bytes.fromhex("3021300906052b0e03021a05000414"),
}
OID_TO_HASH = {
    bytes.fromhex("608648016503040201"): "sha256",
    bytes.fromhex("2b0e03021a"): "sha1",
}


def info(msg):
    print(f"[fix-ota] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Estructura ZIP a nivel de bytes
# ---------------------------------------------------------------------------
def parse_zip(data: bytes):
    pos = data.rfind(EOCD_SIG, max(0, len(data) - 22 - 65535))
    if pos < 0 or len(data) - pos < 22:
        raise ValueError("ZIP invalido: no se encontro el EOCD")
    (_sig, disk_no, cd_disk, n_disk, n_total, cd_size, cd_offset,
     comment_len) = struct.unpack_from("<4sHHHHIIH", data, pos)
    if pos + 22 + comment_len != len(data):
        raise ValueError("ZIP invalido: longitud de comentario inconsistente")
    if disk_no or cd_disk or n_disk != n_total:
        raise ValueError("ZIP multidisco no soportado")
    if 0xFFFF in (n_disk, n_total) or 0xFFFFFFFF in (cd_size, cd_offset):
        raise ValueError("ZIP64 no soportado")

    entries = []
    p, end = cd_offset, cd_offset + cd_size
    while p < end:
        if data[p:p + 4] != CD_SIG:
            raise ValueError(f"Entrada central invalida en offset {p}")
        (flags, method, _mt, _md, crc, csize, usize, fn_len, ex_len, cm_len,
         _disk, _int_attr, _ext_attr, lfh_offset) = struct.unpack_from(
            "<HHHHIIIHHHHHII", data, p + 8)
        rec_len = 46 + fn_len + ex_len + cm_len
        name = data[p + 46:p + 46 + fn_len].decode("utf-8")
        entries.append({
            "name": name,
            "cd_raw": data[p:p + rec_len],
            "lfh_offset": lfh_offset,
            "csize": csize,
            "usize": usize,
            "method": method,
            "flags": flags,
            "crc": crc,
        })
        p += rec_len
    if p != end:
        raise ValueError("ZIP invalido: directorio central inconsistente")
    names = [e["name"] for e in entries]
    if len(set(names)) != len(names):
        raise ValueError("ZIP invalido: hay nombres de entrada duplicados")

    ordered = sorted(entries, key=lambda e: e["lfh_offset"])
    if not ordered or ordered[0]["lfh_offset"] != 0:
        raise ValueError("ZIP invalido: la primera entrada no empieza en 0")
    for i, e in enumerate(ordered):
        start = e["lfh_offset"]
        stop = ordered[i + 1]["lfh_offset"] if i + 1 < len(ordered) else cd_offset
        if data[start:start + 4] != LFH_SIG:
            raise ValueError(f"Cabecera local invalida en {start} ({e['name']})")
        fn_len, ex_len = struct.unpack_from("<HH", data, start + 26)
        local_name = data[start + 30:start + 30 + fn_len].decode("utf-8")
        if local_name != e["name"]:
            raise ValueError(f"Nombre local != central: {local_name} != {e['name']}")
        if stop < start:
            raise ValueError("ZIP invalido: entradas locales solapadas")
        e["segment_start"] = start
        e["segment_end"] = stop

    return entries, ordered, data[pos + 22:pos + 22 + comment_len]


def build_unsigned_without(src: bytes, entries, ordered, remove_name: str) -> bytes:
    keep = [e for e in ordered if e["name"] != remove_name]
    if len(keep) != len(ordered) - 1:
        raise ValueError(f"No se encontro la entrada {remove_name}")

    out = bytearray()
    new_offsets = {}
    for e in keep:
        new_offsets[e["name"]] = len(out)
        out += src[e["segment_start"]:e["segment_end"]]

    cd_start = len(out)
    for e in entries:
        if e["name"] == remove_name:
            continue
        rec = bytearray(e["cd_raw"])
        struct.pack_into("<I", rec, 42, new_offsets[e["name"]])
        out += rec

    n = len(entries) - 1
    out += struct.pack("<4sHHHHIIH", EOCD_SIG, 0, 0, n, n,
                       len(out) - cd_start, cd_start, 0)
    return bytes(out)


# ---------------------------------------------------------------------------
# DER / RSA / firma whole-file de SignApk
# ---------------------------------------------------------------------------
def tlv(buf: bytes, off: int) -> dict:
    start = off
    tag = buf[off]
    off += 1
    length = buf[off]
    off += 1
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(buf[off:off + n], "big")
        off += n
    return {"tag": tag, "start": start, "vstart": off, "vend": off + length,
            "end": off + length}


def children(buf: bytes, node: dict):
    out, off = [], node["vstart"]
    while off < node["vend"]:
        ch = tlv(buf, off)
        out.append(ch)
        off = ch["end"]
    return out


def parse_pkcs8_rsa(path: pathlib.Path):
    der = path.read_bytes()
    root = tlv(der, 0)
    if root["tag"] != 0x30 or root["end"] != len(der):
        raise ValueError("Clave PKCS#8 invalida")
    kids = children(der, root)
    if len(kids) < 3 or kids[0]["tag"] != 0x02 or kids[1]["tag"] != 0x30 \
            or kids[2]["tag"] != 0x04:
        raise ValueError("Clave PKCS#8 sin estructura esperada")
    priv = tlv(der, kids[2]["vstart"])
    ints = children(der, priv)
    vals = [int.from_bytes(der[c["vstart"]:c["vend"]], "big") for c in ints]
    if len(vals) < 4:
        raise ValueError("Clave RSA PKCS#8 incompleta")
    # version, n, e, d, p, q, dp, dq, qinv
    return vals[1], vals[2], vals[3]


def parse_pkcs7(der: bytes) -> dict:
    root = tlv(der, 0)
    if root["tag"] != 0x30 or root["end"] != len(der):
        raise ValueError("PKCS#7 invalido")
    c1 = children(der, root)
    if len(c1) < 2 or c1[1]["tag"] != 0xA0:
        raise ValueError("PKCS#7 sin contenido [0]")
    sd = tlv(der, c1[1]["vstart"])
    sdk = children(der, sd)
    sets = [k for k in sdk if k["tag"] == 0x31]
    if len(sets) < 2:
        raise ValueError("PKCS#7 sin SignerInfos")
    signer = tlv(der, sets[-1]["vstart"])
    sk = children(der, signer)
    if len(sk) < 5:
        raise ValueError("SignerInfo incompleto")
    digest_alg = children(der, sk[2])
    digest_oid = der[digest_alg[0]["vstart"]:digest_alg[0]["vend"]]
    hash_name = OID_TO_HASH.get(digest_oid)
    if not hash_name:
        raise ValueError(f"Algoritmo de digest no soportado: {digest_oid.hex()}")
    sig_octets = next((k for k in sk[4:] if k["tag"] == 0x04), None)
    if sig_octets is None:
        raise ValueError("PKCS#7 sin OCTET STRING de firma")
    return {
        "hash": hash_name,
        "sig_start": sig_octets["vstart"],
        "sig_end": sig_octets["vend"],
        "sig_len": sig_octets["vend"] - sig_octets["vstart"],
    }


def parse_eocd(data: bytes):
    pos = data.rfind(EOCD_SIG)
    if pos < 0 or len(data) - pos < 22:
        raise ValueError("EOCD no encontrado")
    comment_len = struct.unpack_from("<H", data, pos + 20)[0]
    if pos + 22 + comment_len != len(data):
        raise ValueError("Longitud de comentario EOCD inconsistente")
    return pos, comment_len


def split_sign_comment(comment: bytes):
    """Devuelve (der_pkcs7) si el comentario es una firma whole-file SignApk."""
    if not comment.startswith(SIGN_PREFIX) or len(comment) < len(SIGN_PREFIX) + 6:
        return None
    footer = comment[-6:]
    if footer[2:4] != b"\xff\xff":
        return None
    sig_start = struct.unpack_from("<H", footer, 0)[0]
    comment_size = struct.unpack_from("<H", footer, 4)[0]
    if comment_size != len(comment):
        return None
    der = comment[len(SIGN_PREFIX):-6]
    if len(der) != sig_start - 6:
        return None
    return der


def rsa_sign_raw(n: int, d: int, digest: bytes, hash_name: str, k: int) -> bytes:
    di = DIGEST_INFO[hash_name] + digest
    ps = b"\xff" * (k - len(di) - 3)
    em = b"\x00\x01" + ps + b"\x00" + di
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def rsa_verify_raw(n: int, e: int, digest: bytes, hash_name: str,
                   signature: bytes, k: int) -> bool:
    di = DIGEST_INFO[hash_name] + digest
    expected = b"\x00\x01" + b"\xff" * (k - len(di) - 3) + b"\x00" + di
    try:
        em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    except OverflowError:
        return False
    return em == expected


def verify_signature(data: bytes, n: int, e: int, k: int) -> dict:
    pos, _clen = parse_eocd(data)
    der = split_sign_comment(data[pos + 22:])
    if der is None:
        raise ValueError("El ZIP no tiene firma whole-file de SignApk valida")
    info = parse_pkcs7(der)
    if info["sig_len"] != k:
        raise ValueError("Tamano de firma RSA distinto al de la clave")
    sig = der[info["sig_start"]:info["sig_end"]]
    signed_len = pos + 20  # todo el ZIP salvo comment_len y el comentario
    digest = hashlib.new(info["hash"], data[:signed_len]).digest()
    if not rsa_verify_raw(n, e, digest, info["hash"], sig, k):
        raise ValueError("Firma RSA no coincide con el contenido del ZIP")
    return {"hash": info["hash"], "sig_len": info["sig_len"], "der": der,
            "signed_len": signed_len, "signature": sig}


def sign_zip(raw_unsigned: bytes, template_der: bytes, n: int, e: int, d: int):
    pos, clen = parse_eocd(raw_unsigned)
    if clen != 0:
        raise ValueError("El ZIP sin firma debe tener el comentario vacio")
    info = parse_pkcs7(template_der)
    k = info["sig_len"]
    digest = hashlib.new(info["hash"], raw_unsigned[:pos + 20]).digest()
    new_sig = rsa_sign_raw(n, d, digest, info["hash"], k)
    new_der = template_der[:info["sig_start"]] + new_sig + template_der[info["sig_end"]:]
    if len(new_der) != len(template_der):
        raise ValueError("Tamano de PKCS#7 inesperado")

    comment = SIGN_PREFIX + new_der
    footer = struct.pack("<HHH", len(new_der) + 6, 0xFFFF, len(comment) + 6)
    comment += footer
    final = (raw_unsigned[:pos] + raw_unsigned[pos:pos + 20]
             + struct.pack("<H", len(comment)) + comment)

    # Verificacion inmediata con la clave publica derivada de la privada
    key_bits = n.bit_length()
    verify_signature(final, n, e, (key_bits + 7) // 8)
    return final


# ---------------------------------------------------------------------------
# Verificacion funcional del OTA
# ---------------------------------------------------------------------------
def sha256_entry(zf: zipfile.ZipFile, name: str) -> str:
    h = hashlib.sha256()
    with zf.open(name) as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def check_metadata(raw: bytes, zf: zipfile.ZipFile) -> int:
    if METADATA_ENTRY not in zf.namelist():
        info("Aviso: el ZIP no contiene metadata; no se valida ota-property-files")
        return 0
    meta = zf.read(METADATA_ENTRY)
    text = meta.decode("utf-8", errors="replace")
    prop = None
    for line in text.splitlines():
        if line.startswith("ota-property-files="):
            prop = line.split("=", 1)[1].strip()
            break
    if prop is None:
        raise ValueError("metadata sin ota-property-files")
    found = None
    for item in prop.split(","):
        parts = item.split(":")
        if parts[0] == "metadata" and len(parts) >= 3:
            found = (int(parts[1]), int(parts[2]))
            break
    if found is None:
        raise ValueError("ota-property-files no declara metadata")
    off, length = found
    if length != len(meta):
        raise ValueError(f"Longitud de metadata declarada {length} != real {len(meta)}")
    if raw[off:off + length] != meta:
        raise ValueError(f"metadata no coincide en offset {off}")
    info(f"metadata OK en offset {off} ({length} bytes) segun ota-property-files")
    return off


def check_zip_functional(path: pathlib.Path, key_path: pathlib.Path = None):
    data = path.read_bytes()
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"CRC invalido en {bad}")
        names = zf.namelist()
        if COMPAT_ENTRY_DEFAULT in names:
            raise ValueError(
                "El OTA todavia contiene compatibility.zip; OrangeFox/TWRP puede rechazarlo")
        raw = data
        check_metadata(raw, zf)
        info(f"ZIP OK: {len(names)} entradas, {len(data):,} bytes")
    if key_path is not None:
        n, e, _d = parse_pkcs8_rsa(key_path)
        res = verify_signature(data, n, e, (n.bit_length() + 7) // 8)
        info(f"Firma whole-file OK (RSA {n.bit_length()} bits, {res['hash']})")
    return data


# ---------------------------------------------------------------------------
# Programa principal
# ---------------------------------------------------------------------------
def cmd_edit(args):
    src_path = pathlib.Path(args.input)
    dst_path = pathlib.Path(args.output)
    key_path = pathlib.Path(args.key) if args.key else None
    if args.strip_signature and args.key is not None:
        raise SystemExit("ERROR: --strip-signature y --key son excluyentes")
    src = src_path.read_bytes()
    entries, ordered, comment = parse_zip(src)
    names = [e["name"] for e in entries]

    if args.remove not in names:
        if not args.allow_missing:
            raise SystemExit(
                f"ERROR: {src_path} no contiene {args.remove}; use --allow-missing si desea solo verificar")
        info(f"{args.remove} no esta presente; se copia el ZIP sin cambios")
        out = src
        if key_path is not None:
            n, e, _d = parse_pkcs8_rsa(key_path)
            verify_signature(src, n, e, (n.bit_length() + 7) // 8)
    else:
        info(f"Quitando {args.remove} ({next(e for e in entries if e['name'] == args.remove)['usize']} bytes) de {len(entries)} entradas")
        unsigned = build_unsigned_without(src, entries, ordered, args.remove)
        if args.strip_signature:
            out = unsigned
        else:
            der = split_sign_comment(comment)
            if key_path is not None:
                if der is None:
                    raise SystemExit(
                        "ERROR: el ZIP de entrada no trae firma SignApk y se paso --key; use --strip-signature")
                n, e, d = parse_pkcs8_rsa(key_path)
                k = (n.bit_length() + 7) // 8
                # La clave debe corresponder a la firma original antes de re-firmar
                pos, _ = parse_eocd(src)
                info_orig = parse_pkcs7(der)
                digest_orig = hashlib.new(
                    info_orig["hash"], src[:pos + 20]).digest()
                sig_orig = der[info_orig["sig_start"]:info_orig["sig_end"]]
                if not rsa_verify_raw(n, e, digest_orig, info_orig["hash"],
                                      sig_orig, k):
                    raise SystemExit(
                        "ERROR: --key no corresponde a la firma del ZIP original")
                out = sign_zip(unsigned, der, n, e, d)
                info("ZIP re-firmado con la misma clave y algoritmo SignApk")
            elif der is not None:
                raise SystemExit(
                    "ERROR: el ZIP de entrada esta firmado; indique --key para re-firmar o --strip-signature")
            else:
                out = unsigned
                info("El ZIP de entrada no tenia firma; salida sin firma")

    if dst_path.exists():
        dst_path.chmod(0o644)
    tmp = dst_path.with_name(dst_path.name + ".tmp")
    try:
        tmp.write_bytes(out)
        if args.verify_against:
            ref_path = pathlib.Path(args.verify_against)
            with zipfile.ZipFile(ref_path) as zo, zipfile.ZipFile(tmp) as zn:
                expected = [n for n in zo.namelist() if n != args.remove]
                if zn.namelist() != expected:
                    raise ValueError("La lista de entradas de salida no coincide con la esperada")
                for n in expected:
                    if sha256_entry(zo, n) != sha256_entry(zn, n):
                        raise ValueError(f"El contenido de {n} cambio tras la correccion")
                info(f"Contenido identico al original en las {len(expected)} entradas conservadas")
        check_zip_functional(tmp, key_path if key_path is not None else None)
        os.replace(tmp, dst_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    info(f"Salida: {dst_path} ({len(out):,} bytes) sha256={hashlib.sha256(out).hexdigest()}")
    info("CORRECCION OK")


def cmd_verify(args):
    check_zip_functional(pathlib.Path(args.input),
                         pathlib.Path(args.key) if args.key else None)
    info("VERIFICACION OK")


def main():
    ap = argparse.ArgumentParser(description="Quita compatibility.zip de un OTA y lo re-firma (SignApk/testkey)")
    ap.add_argument("--input", required=True, type=pathlib.Path)
    ap.add_argument("--output", type=pathlib.Path)
    ap.add_argument("--remove", default=COMPAT_ENTRY_DEFAULT)
    ap.add_argument("--key", type=pathlib.Path, help="Clave privada PKCS#8 RSA (testkey.pk8)")
    ap.add_argument("--strip-signature", action="store_true",
                    help="Deja el ZIP sin firma whole-file")
    ap.add_argument("--allow-missing", action="store_true",
                    help="Si la entrada a quitar no existe, continuar sin error")
    ap.add_argument("--verify-against", type=pathlib.Path,
                    help="ZIP original para comparar entrada por entrada")
    ap.add_argument("--verify-only", action="store_true",
                    help="Solo verifica el ZIP (sin compatibility.zip, CRC, metadata y firma)")
    args = ap.parse_args()
    if args.verify_only:
        cmd_verify(args)
    else:
        if args.output is None:
            ap.error("--output es obligatorio salvo con --verify-only")
        cmd_edit(args)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, zipfile.BadZipFile, OSError, struct.error, IndexError,
            UnicodeDecodeError) as exc:
        print(f"[fix-ota] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
