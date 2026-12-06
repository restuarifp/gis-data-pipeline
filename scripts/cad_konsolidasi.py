#!/usr/bin/env python3
"""
cad_konsolidasi.py — Konsolidasi CAD: revisi AKUMULASI CAD per kantor per bulan.

Kantor bisa meminta AKUMULASI CAD bulan tertentu direvisi (konversi, selisih
pembukuan, dsb.). Revisi berlaku SEKETIKA dan dicatat untuk audit:

  * AKUMULASI CAD kantor K di bulan M = nilai revisi (bukan saldo awal + jumlah
    PEMBULATAN CAD sampai M);
  * bulan sesudah M = nilai revisi + PEMBULATAN CAD bulan-bulan sesudahnya
    (aturan biasa, report_finance.susun_per_bulan);
  * revisi lebih baru untuk K memotong lagi dengan cara yang sama.

Satu (kantor, bulan) bisa direvisi berkali-kali: yang berlaku adalah entri
TERBARU yang tidak dibatalkan. Tidak ada yang dihapus — tabelnya append-only,
pembatalan hanya mengisi kolom dibatalkan_*; riwayat lengkapnya adalah jejak
audit (siapa, kapan, nilai sebelum → sesudah, alasan).

Tabel: app.cad_konsolidasi di database warehouse (koneksi REPORT_DB_* yang sama
dengan laporan). Dibuat otomatis saat pertama dipakai. Schema `app` sengaja
terpisah dari `public` (tabel raw milik loader) dan `analytics` (milik dbt).

Dipakai oleh notif_relay.py (Mini App tab CAD, /api/cad) dan report_finance.py
(Laporan Keuangan).
"""

import logging
import os
import re
from datetime import date
from decimal import Decimal, InvalidOperation

import report_summary as rs
from report_summary import ReportError

log = logging.getLogger("notif_relay.cad_konsolidasi")

SCHEMA = os.getenv("CAD_KONSOLIDASI_SCHEMA", "app")
TABEL = "cad_konsolidasi"
POLA_KANTOR = re.compile(r"^[A-Z][0-9]{1,2}$")
NILAI_MAKS = Decimal("1e13")        # 10 triliun: jauh di atas CAD kantor mana pun
ALASAN_MIN, ALASAN_MAKS = 5, 500


def _q() -> str:
    return f'"{SCHEMA}"."{TABEL}"'


DDL = f"""
CREATE SCHEMA IF NOT EXISTS "{SCHEMA}";
CREATE TABLE IF NOT EXISTS {_q()} (
    id               bigserial PRIMARY KEY,
    kantor_id        varchar(8)    NOT NULL,
    bulan            date          NOT NULL CHECK (extract(day FROM bulan) = 1),
    nilai            numeric(18,2) NOT NULL,
    nilai_sebelum    numeric(18,2),
    alasan           text          NOT NULL,
    diajukan_oleh_id bigint,
    diajukan_oleh    text          NOT NULL,
    dibuat_pada      timestamptz   NOT NULL DEFAULT now(),
    dibatalkan_pada  timestamptz,
    dibatalkan_oleh  text,
    alasan_batal     text
);
CREATE INDEX IF NOT EXISTS cad_konsolidasi_kantor_bulan
    ON {_q()} (kantor_id, bulan, dibuat_pada DESC);
"""


def _koneksi():
    return rs.psycopg2.connect(connect_timeout=10, **rs.DB)


def pastikan_tabel(cur) -> None:
    cur.execute(DDL)


def _tabel_ada(cur) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f'"{SCHEMA}".{TABEL}',))
    return bool(cur.fetchone()[0])


def aktif() -> dict:
    """
    {kantor_id: {(tahun, bulan): nilai}} — revisi yang berlaku (entri terbaru
    per kantor+bulan yang tidak dibatalkan). Tabel belum ada = belum pernah ada
    revisi = {}. Galat koneksi TIDAK ditelan: laporan tanpa revisi yang sudah
    dicatat lebih buruk daripada laporan yang gagal dengan pesan jelas.
    """
    try:
        with _koneksi() as conn, conn.cursor() as cur:
            if not _tabel_ada(cur):
                return {}
            cur.execute(f"""
                SELECT DISTINCT ON (kantor_id, bulan) kantor_id, bulan, nilai
                  FROM {_q()}
                 WHERE dibatalkan_pada IS NULL
                 ORDER BY kantor_id, bulan, dibuat_pada DESC, id DESC""")
            hasil = {}
            for kantor, bulan, nilai in cur.fetchall():
                hasil.setdefault(kantor, {})[(bulan.year, bulan.month)] = float(nilai)
            return hasil
    except rs.psycopg2.Error as exc:
        raise ReportError(f"query konsolidasi CAD gagal: {str(exc).strip()[:300]}") from exc


def riwayat(batas: int = 50) -> list:
    """Entri terbaru dulu, termasuk yang dibatalkan / sudah tergantikan."""
    try:
        with _koneksi() as conn, conn.cursor() as cur:
            if not _tabel_ada(cur):
                return []
            cur.execute(f"""
                SELECT k.id, k.kantor_id, k.bulan, k.nilai, k.nilai_sebelum, k.alasan,
                       k.diajukan_oleh, k.dibuat_pada, k.dibatalkan_pada, k.dibatalkan_oleh,
                       k.alasan_batal,
                       k.dibatalkan_pada IS NULL AND NOT EXISTS (
                           SELECT 1 FROM {_q()} x
                            WHERE x.kantor_id = k.kantor_id AND x.bulan = k.bulan
                              AND x.dibatalkan_pada IS NULL
                              AND (x.dibuat_pada, x.id) > (k.dibuat_pada, k.id)) AS berlaku
                  FROM {_q()} k
                 ORDER BY k.dibuat_pada DESC, k.id DESC
                 LIMIT %s""", (int(batas),))
            kolom = [d[0] for d in cur.description]
            return [_rapikan(dict(zip(kolom, r))) for r in cur.fetchall()]
    except rs.psycopg2.Error as exc:
        raise ReportError(f"query riwayat konsolidasi CAD gagal: {str(exc).strip()[:300]}") from exc


def _rapikan(r: dict) -> dict:
    for k in ("nilai", "nilai_sebelum"):
        if r.get(k) is not None:
            r[k] = float(r[k])
    if r.get("bulan"):
        r["tahun"], r["bulan"] = r["bulan"].year, r["bulan"].month
    for k in ("dibuat_pada", "dibatalkan_pada"):
        if r.get(k) is not None:
            r[k] = r[k].timestamp()
    return r


def validasi(kantor, bulan, tahun, nilai, alasan) -> tuple:
    """Kembalikan (kantor, bulan, tahun, nilai Decimal, alasan) atau ValueError."""
    kantor = str(kantor or "").strip().upper()
    if not POLA_KANTOR.match(kantor):
        raise ValueError(f"kode kantor tidak valid: {kantor!r}")
    try:
        bulan, tahun = int(bulan), int(tahun)
    except (TypeError, ValueError):
        raise ValueError("bulan/tahun harus angka") from None
    if not 1 <= bulan <= 12:
        raise ValueError(f"bulan harus 1-12, bukan {bulan}")
    if not 2000 <= tahun <= 2999:
        raise ValueError(f"tahun tidak masuk akal: {tahun}")
    if date(tahun, bulan, 1) > date.today().replace(day=1):
        raise ValueError("bulan revisi tidak boleh di masa depan")
    if isinstance(nilai, bool):
        raise ValueError("nilai harus angka")
    try:
        nilai = Decimal(str(nilai).strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ValueError("nilai harus angka (pakai titik untuk desimal, tanpa pemisah ribuan)") from None
    if not nilai.is_finite() or abs(nilai) >= NILAI_MAKS:
        raise ValueError("nilai di luar batas")
    alasan = " ".join(str(alasan or "").split())
    if not ALASAN_MIN <= len(alasan) <= ALASAN_MAKS:
        raise ValueError(f"alasan wajib diisi ({ALASAN_MIN}-{ALASAN_MAKS} karakter)")
    return kantor, bulan, tahun, nilai, alasan


def ajukan(kantor: str, bulan: int, tahun: int, nilai: Decimal, alasan: str,
           oleh: str, oleh_id=None, nilai_sebelum=None) -> dict:
    """Catat revisi (sudah divalidasi). Berlaku seketika. Kembalikan barisnya."""
    try:
        with _koneksi() as conn, conn.cursor() as cur:
            pastikan_tabel(cur)
            cur.execute(f"""
                INSERT INTO {_q()} (kantor_id, bulan, nilai, nilai_sebelum, alasan,
                                    diajukan_oleh_id, diajukan_oleh)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id, dibuat_pada""",
                (kantor, date(tahun, bulan, 1), nilai, nilai_sebelum, alasan, oleh_id, oleh))
            ident, dibuat = cur.fetchone()
    except rs.psycopg2.Error as exc:
        raise ReportError(f"gagal menyimpan konsolidasi CAD: {str(exc).strip()[:300]}") from exc
    log.info("Konsolidasi CAD #%s %s %04d-%02d: %s -> %s oleh %s (%s)",
             ident, kantor, tahun, bulan, nilai_sebelum, nilai, oleh, alasan)
    return {"id": ident, "kantor_id": kantor, "bulan": bulan, "tahun": tahun,
            "nilai": float(nilai), "nilai_sebelum": nilai_sebelum, "alasan": alasan,
            "diajukan_oleh": oleh, "dibuat_pada": dibuat.timestamp()}


def batalkan(ident: int, oleh: str, alasan: str = "") -> dict:
    """Batalkan satu entri (tidak dihapus). Kembalikan barisnya; ValueError bila tidak bisa."""
    alasan = " ".join(str(alasan or "").split())[:ALASAN_MAKS]
    try:
        with _koneksi() as conn, conn.cursor() as cur:
            pastikan_tabel(cur)
            cur.execute(f"""
                UPDATE {_q()} SET dibatalkan_pada = now(), dibatalkan_oleh = %s,
                                  alasan_batal = NULLIF(%s, '')
                 WHERE id = %s AND dibatalkan_pada IS NULL
                RETURNING id, kantor_id, bulan, nilai""", (oleh, alasan, int(ident)))
            baris = cur.fetchone()
    except rs.psycopg2.Error as exc:
        raise ReportError(f"gagal membatalkan konsolidasi CAD: {str(exc).strip()[:300]}") from exc
    if not baris:
        raise ValueError(f"entri #{ident} tidak ada atau sudah dibatalkan")
    ident, kantor, bulan, nilai = baris
    log.info("Konsolidasi CAD #%s %s %s dibatalkan oleh %s (%s)", ident, kantor, bulan, oleh, alasan)
    return {"id": ident, "kantor_id": kantor, "bulan": bulan.month, "tahun": bulan.year,
            "nilai": float(nilai)}
