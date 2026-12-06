#!/usr/bin/env python3
"""
report_finance.py — Laporan Keuangan Bulanan (Rekapitulasi Simpanan Bulanan)

Mengisi template `docs/template/monthly-finance-report.xlsx`: tabel atas berisi
satu baris per kantor untuk bulan laporan, tabel bawah berisi total semua kantor
per bulan (Januari s.d. bulan laporan, tahun yang sama).

Dipakai oleh notif_relay.py: perintah /keuangan dan tombol "Laporan keuangan"
di Mini App memanggil bangun_laporan(), lalu hasilnya dikirim ke Telegram
sebagai dokumen — sama seperti Rekap Bulanan (report_summary.py), dari view
`hist_*`, bukan staging, dan aturan potret yang sama: data bulan X adalah
tarikan terakhir sebelum tanggal TANGGAL_TUTUP (default 25) bulan X+1 —
isian/koreksi file bulan X yang masuk awal bulan berikutnya ikut terhitung.

Isi kolom (per kantor, per bulan). Kolom dicari dari judulnya di baris header
(HEADER), bukan dari hurufnya — template yang kolomnya digeser tetap terisi
benar, dan judul yang hilang/berubah menggagalkan laporan dengan pesan jelas:
  NASABAH TUNAI        SUM(rincian TUNAI_IFQ)
  NASABAH AKTIF 1/2/3  jumlah baris capil dengan K = 1/2/3
  TOTAL ANGGOTA        aktif 1 + 2 + 3
  SIMPANAN WAJIB       rekap NOMINAL IFQ · TOTAL 100%
  SIMPANAN POKOK       rekap NOMINAL ZKT · TOTAL 100%
  SIMPANAN SUKARELA    rekap NOMINAL SDQ · TOTAL 100%
  TOTAL KONTRIBUSI     wajib + pokok + sukarela
  PEMBULATAN SIMPANAN WAJIB     rekap PEMBULATAN SETOR, jumlah NOMINAL IFQ,
                                SDQ, FDY, AQQ, FI, LQT, SNK, TDY, ZF
                                (JENIS_PEMBULATAN_WAJIB)
  PEMBULATAN SIMPANAN POKOK     rekap NOMINAL ZKT · PEMBULATAN SETOR
  PEMBULATAN CAD BULAN INI      rekap CAD · PEMBULATAN SETOR
  TOTAL SETOR          pembulatan wajib + pembulatan pokok + pembulatan CAD
  CAD BULAN INI        rekap CAD · DISETOR
  AKUMULASI CAD        saldo awal CAD (PEMBULATAN SETOR baris CAD generation 0
                       di raw_finance_rekap_<k>) + PEMBULATAN CAD BULAN INI
                       tiap bulan dari bulan tarikan finance pertama s.d.
                       bulan laporan; tiap bulan hanya tarikan terakhir bulan
                       itu, dan hanya bila tarikannya memang milik bulan itu
                       (25 bulan X s.d. 24 bulan X+1). Konsolidasi CAD
                       (cad_konsolidasi.py) menimpa akumulasi di bulan revisinya;
                       bulan sesudahnya lanjut dari nilai revisi itu.
  JUMLAH PETUGAS       capil dengan LMG bukan PRA / PJ% / KPJ% (= pengurus)

Grafik dibuat oleh kode, BUKAN disimpan di template: openpyxl membuang chart
yang sudah ada saat membuka workbook, jadi chart di template akan hilang dari
setiap laporan. Grafik ditaruh di sheet yang sama, di bawah tabel bulanan.
Grafik merujuk sel tabel itu sendiri; satu-satunya data tambahan adalah kolom
indeks tersembunyi di kanan tabel bulanan.

AKUMULASI CAD dihitung ulang dari warehouse setiap kali: saldo awal
(generation 0 tabel raw) + tarikan finance sejak bulan pertama. Jadi ia hanya
selengkap riwayat tarikan finance (Append) — kalau tabel raw finance pernah
di-reset, bulan-bulan sebelumnya dan saldo awalnya hilang dari akumulasi.

Konfigurasi: sama dengan report_summary.py (REPORT_DB_*, REPORT_SCHEMA,
REPORT_VIEW_HIST_*, REPORT_TIMEZONE, REPORT_XLSX_PASSWORD), ditambah
  REPORT_FINANCE_TEMPLATE  (default docs/template/monthly-finance-report.xlsx)
  REPORT_RAW_SCHEMA        (default public; tabel raw_finance_rekap_<k>)
  (tanggal tutup: REPORT_CUTOFF_DAY di report_summary.py)
"""

import io
import logging
import os
import re
from datetime import date
from pathlib import Path

import cad_konsolidasi as ck
import report_summary as rs
from report_summary import ReportError

try:
    from openpyxl.chart import BarChart, LineChart, Reference, Series
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.drawing.line import LineProperties
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
    from openpyxl.worksheet.pagebreak import Break
    from openpyxl.utils import column_index_from_string, get_column_letter
except ImportError:  # pragma: no cover -- laporan_aktif() sudah mematikan fiturnya
    BarChart = None

log = logging.getLogger("notif_relay.report_finance")

TEMPLATE = Path(os.getenv(
    "REPORT_FINANCE_TEMPLATE",
    Path(__file__).resolve().parent.parent / "docs" / "template" / "monthly-finance-report.xlsx",
))
# Schema tabel raw finance (tempat baris saldo awal CAD generation 0).
RAW_SCHEMA = os.getenv("REPORT_RAW_SCHEMA", "public")
POLA_RAW_REKAP = r"^raw_finance_rekap_[a-z][0-9]+$"

NAMA_BULAN = ["", "JANUARI", "FEBRUARI", "MARET", "APRIL", "MEI", "JUNI", "JULI",
              "AGUSTUS", "SEPTEMBER", "OKTOBER", "NOVEMBER", "DESEMBER"]


# Baris rekap (JENIS, sudah trim + upper) yang PEMBULATAN SETOR-nya dijumlah
# menjadi PEMBULATAN SIMPANAN WAJIB.
JENIS_PEMBULATAN_WAJIB = [f"NOMINAL {k}" for k in
                          ("IFQ", "SDQ", "FDY", "AQQ", "FI", "LQT", "SNK", "TDY", "ZF")]


def _daftar_sql(daftar) -> str:
    # Konstanta kode, bukan masukan pengguna — aman disisipkan sebagai literal.
    return ", ".join("'" + s.replace("'", "''") + "'" for s in daftar)


# Tanggal tutup (tgl 25 bulan X+1) didefinisikan sekali di report_summary,
# supaya Rekap Bulanan dan Laporan Keuangan memotret bulan yang sama.
TANGGAL_TUTUP = rs.TANGGAL_TUTUP
GESER_HARI = rs.GESER_HARI
bulan_tarikan = rs.bulan_tarikan


def _pilih(tarikan: str) -> str:
    """
    Untuk tiap bulan di `bulan` dan tiap kantor: tarikan terakhir (`tarikan`
    berisi kantor_id, tarikan_id, ditarik_pada) sebelum tanggal TANGGAL_TUTUP
    bulan berikutnya, jam lokal.
    """
    return f"""
    SELECT b.awal_bulan, x.kantor_id, MAX(x.tarikan_id) AS tarikan_id
    FROM bulan b
    JOIN {tarikan} x
      ON x.ditarik_pada < ((b.awal_bulan + INTERVAL '1 month'
                            + %(geser)s * INTERVAL '1 day')::timestamp
                           AT TIME ZONE %(zona)s)
    GROUP BY b.awal_bulan, x.kantor_id"""


# Satu baris per (bulan, kantor). Agregat dihitung sekali per tarikan, baru
# dipilih per bulan — view hist_* tidak dipindai ulang untuk tiap bulan.
SQL = f"""
WITH
  capil_tarikan AS (
    SELECT kantor_id, tarikan_id, MIN(ditarik_pada) AS ditarik_pada,
      COUNT(*) FILTER (WHERE trim("K") = '1') AS aktif_1,
      COUNT(*) FILTER (WHERE trim("K") = '2') AS aktif_2,
      COUNT(*) FILTER (WHERE trim("K") = '3') AS aktif_3,
      COUNT(*) FILTER (WHERE "LMG" NOT LIKE 'PRA' AND "LMG" NOT LIKE 'PJ%%'
                         AND "LMG" NOT LIKE 'KPJ%%') AS petugas
    FROM {rs._q(rs.VIEW_CAPIL)}
    GROUP BY kantor_id, tarikan_id
  ),
  rekap_tarikan AS (
    SELECT kantor_id, tarikan_id, MIN(ditarik_pada) AS ditarik_pada,
      SUM(total_100_persen) FILTER (WHERE j = 'NOMINAL IFQ') AS wajib,
      SUM(total_100_persen) FILTER (WHERE j = 'NOMINAL ZKT') AS pokok,
      SUM(total_100_persen) FILTER (WHERE j = 'NOMINAL SDQ') AS sukarela,
      SUM(pembulatan_setor) FILTER (WHERE j IN ({_daftar_sql(JENIS_PEMBULATAN_WAJIB)}))
                                                             AS pemb_wajib,
      SUM(pembulatan_setor) FILTER (WHERE j = 'NOMINAL ZKT') AS pemb_pokok,
      SUM(pembulatan_setor) FILTER (WHERE j = 'CAD')         AS pemb_cad,
      SUM(disetor)          FILTER (WHERE j = 'CAD')         AS cad
    FROM (SELECT *, upper(trim(jenis)) AS j FROM {rs._q(rs.VIEW_REKAP)}) r
    GROUP BY kantor_id, tarikan_id
  ),
  rincian_tarikan AS (
    SELECT kantor_id, tarikan_id, MIN(ditarik_pada) AS ditarik_pada
    FROM {rs._q(rs.VIEW_RINCIAN)}
    GROUP BY kantor_id, tarikan_id
  ),
  bulan AS (
    SELECT generate_series(
      LEAST(%(awal)s::timestamp,
            (SELECT date_trunc('month', MIN(ditarik_pada) AT TIME ZONE %(zona)s
                                        - %(geser)s * INTERVAL '1 day')
             FROM rekap_tarikan)),
      %(akhir)s::timestamp, INTERVAL '1 month')::date AS awal_bulan
  ),
  p_capil   AS ({_pilih("capil_tarikan")}
  ),
  p_rekap   AS ({_pilih("rekap_tarikan")}
  ),
  p_rincian AS ({_pilih("rincian_tarikan")}
  ),
  tunai AS (
    SELECT pr.awal_bulan, pr.kantor_id, SUM(h.tunai_ifq) AS tunai
    FROM p_rincian pr
    JOIN {rs._q(rs.VIEW_RINCIAN)} h
      ON h.kantor_id = pr.kantor_id AND h.tarikan_id = pr.tarikan_id
    GROUP BY pr.awal_bulan, pr.kantor_id
  ),
  kunci AS (
    SELECT awal_bulan, kantor_id FROM p_capil
    UNION SELECT awal_bulan, kantor_id FROM p_rekap
    UNION SELECT awal_bulan, kantor_id FROM p_rincian
  )
SELECT
  k.awal_bulan, k.kantor_id,
  t.tunai,
  c.aktif_1, c.aktif_2, c.aktif_3, c.petugas,
  r.wajib, r.pokok, r.sukarela, r.pemb_wajib, r.pemb_pokok, r.pemb_cad, r.cad,
  c.ditarik_pada  AT TIME ZONE %(zona)s AS ditarik_capil,
  r.ditarik_pada  AT TIME ZONE %(zona)s AS ditarik_finance
FROM kunci k
  LEFT JOIN p_capil pc       ON pc.awal_bulan = k.awal_bulan AND pc.kantor_id = k.kantor_id
  LEFT JOIN capil_tarikan c  ON c.kantor_id = pc.kantor_id AND c.tarikan_id = pc.tarikan_id
  LEFT JOIN p_rekap pk       ON pk.awal_bulan = k.awal_bulan AND pk.kantor_id = k.kantor_id
  LEFT JOIN rekap_tarikan r  ON r.kantor_id = pk.kantor_id AND r.tarikan_id = pk.tarikan_id
  LEFT JOIN tunai t          ON t.awal_bulan = k.awal_bulan AND t.kantor_id = k.kantor_id
ORDER BY k.awal_bulan, k.kantor_id
"""

# Judul header template → nilai yang mengisi kolom di bawahnya, kiri ke kanan.
# Judul yang di-merge melebar (NASABAH AKTIF = 3 kolom) harus selebar daftarnya.
# Turunan (total_anggota, kontribusi, akumulasi_cad) dihitung di _nilai_baris().
HEADER = {
    "NASABAH TUNAI":     ["tunai"],
    "NASABAH AKTIF":     ["aktif_1", "aktif_2", "aktif_3"],
    "TOTAL ANGGOTA":     ["total_anggota"],
    "SIMPANAN WAJIB":    ["wajib"],
    "SIMPANAN POKOK":    ["pokok"],
    "SIMPANAN SUKARELA": ["sukarela"],
    "TOTAL KONTRIBUSI":  ["kontribusi"],
    "PEMBULATAN SIMPANAN WAJIB":    ["pemb_wajib"],
    "PEMBULATAN SIMPANAN POKOK":    ["pemb_pokok"],
    "PEMBULATAN CAD BULAN INI":     ["pemb_cad"],
    "TOTAL SETOR":       ["setor"],
    "CAD BULAN INI":     ["cad"],
    "AKUMULASI CAD":     ["akumulasi_cad"],
    "JUMLAH PETUGAS":    ["petugas"],
}
NILAI = [n for daftar in HEADER.values() for n in daftar]
UANG = {"wajib", "pokok", "sukarela", "kontribusi", "pemb_wajib", "pemb_pokok",
        "pemb_cad", "setor", "cad", "akumulasi_cad"}
# Nilai berjalan (saldo), bukan arus sebulan: total beberapa bulan = nilai
# bulan terakhir, bukan jumlahnya.
SALDO = {"akumulasi_cad"}

KOL_JUDUL_BULAN = "A2"    # baris kedua judul (merge selebar tabel), kosong di template
LABEL_HEADER    = "NAMA KOPERASI"   # kolom A baris header tabel atas
LABEL_TOTAL     = "TOTAL"
LABEL_BULAN     = "BULAN"


def laporan_aktif() -> tuple:
    bisa, alasan = rs.laporan_aktif()
    if not bisa:
        return bisa, alasan
    if not TEMPLATE.is_file():
        return False, f"template tidak ditemukan: {TEMPLATE}"
    return True, ""


def _uang(nilai) -> float:
    # DISETOR membawa noise float dari Excel (51677862.50000001).
    return round(float(nilai or 0), 2)


def ambil_data(bulan: int, tahun: int) -> dict:
    """{(tahun, bulan): {kantor_id: rec}} untuk semua bulan s.d. bulan laporan."""
    try:
        with rs.psycopg2.connect(connect_timeout=10, **rs.DB) as conn, conn.cursor() as cur:
            cur.execute(SQL, {
                "awal": date(tahun, 1, 1).isoformat(),
                "akhir": date(tahun, bulan, 1).isoformat(),
                "zona": rs.ZONA_WAKTU,
                "geser": GESER_HARI,
            })
            nama_kolom = [d[0] for d in cur.description]
            baris = cur.fetchall()
    except rs.psycopg2.Error as exc:
        raise ReportError(f"query warehouse gagal: {str(exc).strip()[:300]}") from exc

    hasil = {}
    for r in baris:
        rec = dict(zip(nama_kolom, r))
        awal = rec.pop("awal_bulan")
        kantor = str(rec.pop("kantor_id") or "").strip().upper()
        if kantor:
            hasil.setdefault((awal.year, awal.month), {})[kantor] = rec
    return hasil


def ambil_saldo_awal() -> dict:
    """
    {kantor_id: saldo awal CAD} — PEMBULATAN SETOR baris CAD di generation 0
    (ber-_airbyte_extracted_at epoch) tiap raw_finance_rekap_<k>. Baris itu
    adalah saldo CAD sebelum tarikan finance pertama; view hist_* sengaja
    membuangnya (bukan tarikan), jadi dibaca langsung dari tabel raw.
    """
    try:
        with rs.psycopg2.connect(connect_timeout=10, **rs.DB) as conn, conn.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = %s AND table_name ~ %s ORDER BY 1",
                        (RAW_SCHEMA, POLA_RAW_REKAP))
            tabel = [t for (t,) in cur.fetchall() if re.fullmatch(POLA_RAW_REKAP, t)]
            if not tabel:
                return {}
            bagian = [
                f"""SELECT '{t.rsplit('_', 1)[1].upper()}' AS kantor_id,
                       SUM("PEMBULATAN_SETOR") AS saldo
                  FROM "{RAW_SCHEMA}"."{t}"
                 WHERE _airbyte_extracted_at <= TIMESTAMPTZ '1970-01-02 00:00:00+00'
                   AND upper(trim("JENIS")) = 'CAD'"""
                for t in tabel]
            cur.execute("\nUNION ALL\n".join(bagian))
            return {k: _uang(s) for k, s in cur.fetchall() if s is not None}
    except rs.psycopg2.Error as exc:
        raise ReportError(f"query saldo awal CAD gagal: {str(exc).strip()[:300]}") from exc


def ambil_konsolidasi() -> dict:
    """{kantor_id: {(tahun, bulan): AKUMULASI CAD revisi}} — lihat cad_konsolidasi.py."""
    return ck.aktif()


def _nilai_baris(rec: dict, akumulasi: float) -> dict:
    """Nilai satu baris (kunci = nama di HEADER), termasuk kolom turunan."""
    n = {k: rs._angka(rec.get(k)) for k in
         ("tunai", "aktif_1", "aktif_2", "aktif_3", "petugas")}
    for k in ("wajib", "pokok", "sukarela", "pemb_wajib", "pemb_pokok", "pemb_cad", "cad"):
        n[k] = _uang(rec.get(k))
    n["total_anggota"] = n["aktif_1"] + n["aktif_2"] + n["aktif_3"]
    n["kontribusi"] = round(n["wajib"] + n["pokok"] + n["sukarela"], 2)
    n["setor"] = round(n["pemb_wajib"] + n["pemb_pokok"] + n["pemb_cad"], 2)
    n["akumulasi_cad"] = round(akumulasi, 2)
    return n


def susun_per_bulan(data: dict, kantor: list, tahun: int, saldo_awal: dict = None,
                    konsolidasi: dict = None) -> dict:
    """
    {bulan di `tahun`: {kantor: nilai_baris}} dari hasil ambil_data().

    AKUMULASI CAD per kantor = saldo awal (ambil_saldo_awal) + PEMBULATAN CAD
    tiap bulan, dijumlah berurutan dari bulan pertama di `data` (= bulan
    tarikan finance pertama, menyeberang tahun bila perlu). Tiap bulan
    menyumbang PEMBULATAN CAD dari tarikan TERAKHIR bulan itu (SQL sudah
    memilih tarikan terakhir sebelum tgl TANGGAL_TUTUP bulan berikutnya), dan
    hanya bila tarikan itu memang milik bulan itu (bulan_tarikan): kantor tanpa
    tarikan baru memakai potret
    bulan lalu (seperti kolom lain), tapi CAD-nya bukan uang baru — kalau
    ditambahkan lagi, akumulasinya terhitung dua kali.

    `konsolidasi` ({kantor: {(tahun, bulan): nilai}}, ambil_konsolidasi()):
    revisi AKUMULASI CAD. Di bulan revisi, akumulasi kantor itu = nilai revisi
    (PEMBULATAN CAD bulan itu dianggap sudah termasuk); bulan sesudahnya lanjut
    dari situ. Revisi sebelum bulan data pertama menjadi titik awal.
    """
    saldo_awal = saldo_awal or {}
    konsolidasi = konsolidasi or {}
    akumulasi = {k: float(saldo_awal.get(k, 0)) for k in kantor}
    urut = sorted(data)
    if urut:
        for k in kantor:
            for tb in sorted(konsolidasi.get(k) or {}):
                if tb < urut[0]:
                    akumulasi[k] = float(konsolidasi[k][tb])
    per_bulan = {}
    for (t, b) in urut:
        isi = {}
        for k in kantor:
            rec = data[(t, b)].get(k)
            if rec is not None:
                waktu = rec.get("ditarik_finance")
                if waktu is not None and bulan_tarikan(waktu) == (t, b):
                    akumulasi[k] += _uang(rec.get("pemb_cad"))
            revisi = (konsolidasi.get(k) or {}).get((t, b))
            if revisi is not None:
                akumulasi[k] = float(revisi)
            if rec is None:
                continue
            isi[k] = _nilai_baris(rec, akumulasi[k])
            if revisi is not None:
                isi[k]["cad_dikonsolidasi"] = True
        if t == tahun:
            per_bulan[b] = isi
    return per_bulan


def akumulasi_per_kantor(bulan: int, tahun: int) -> dict:
    """
    {kantor: {akumulasi, pemb_cad, ditarik_finance, dikonsolidasi}} untuk bulan
    laporan — angka AKUMULASI CAD yang sama dengan Laporan Keuangan bulan itu.
    Untuk panel Konsolidasi CAD (nilai sebelum revisi).
    """
    data = ambil_data(bulan, tahun)
    kantor = sorted({k for isi in data.values() for k in isi})
    isi = susun_per_bulan(data, kantor, tahun, ambil_saldo_awal(),
                          ambil_konsolidasi()).get(bulan, {})
    rec = data.get((tahun, bulan), {})
    return {k: {"akumulasi": v["akumulasi_cad"], "pemb_cad": v["pemb_cad"],
                "ditarik_finance": rec.get(k, {}).get("ditarik_finance"),
                "dikonsolidasi": bool(v.get("cad_dikonsolidasi"))}
            for k, v in sorted(isi.items())}


def _cari_baris(ws, label: str, mulai: int) -> int:
    for baris in range(mulai, ws.max_row + 1):
        if str(ws[f"A{baris}"].value or "").strip().upper() == label:
            return baris
    raise ReportError(f"template tidak punya baris berlabel {label!r} di kolom A "
                      f"— periksa {TEMPLATE}")


def _peta_kolom(ws, baris_header: int) -> dict:
    """{nama nilai: huruf kolom}, dari judul di baris header tabel atas."""
    lebar = {}      # kolom kiri sebuah merge → jumlah kolomnya
    for m in ws.merged_cells.ranges:
        if m.min_row <= baris_header <= m.max_row:
            lebar[m.min_col] = m.max_col - m.min_col + 1
    peta, ketemu = {}, set()
    for kol in range(2, ws.max_column + 1):
        judul = " ".join(str(ws.cell(baris_header, kol).value or "").split()).upper()
        if judul not in HEADER:
            continue
        daftar = HEADER[judul]
        if lebar.get(kol, 1) != len(daftar):
            raise ReportError(f"header {judul!r} di template selebar {lebar.get(kol, 1)} "
                              f"kolom, seharusnya {len(daftar)} — periksa {TEMPLATE}")
        for i, nama in enumerate(daftar):
            peta[nama] = get_column_letter(kol + i)
        ketemu.add(judul)
    hilang = [j for j in HEADER if j not in ketemu]
    if hilang:
        raise ReportError("header tidak ditemukan di baris "
                          f"{baris_header} template: {', '.join(hilang)} — periksa {TEMPLATE}")
    return peta


def _tulis(ws, kolom: dict, baris: int, nilai: dict) -> None:
    # Total ditulis sebagai angka, menggantikan =SUM(...) template: pratinjau
    # file Telegram tidak menghitung ulang formula.
    for nama, kol in kolom.items():
        v = nilai.get(nama, 0)
        ws[f"{kol}{baris}"] = round(v, 2) if nama in UANG else v


def bangun_laporan(bulan: int, tahun: int) -> tuple:
    """Kembalikan (isi_xlsx_bytes, nama_file, catatan) — kontrak report_summary."""
    bisa, alasan = laporan_aktif()
    if not bisa:
        raise ReportError(alasan)
    bulan, tahun = int(bulan), int(tahun)
    if not 1 <= bulan <= 12:
        raise ReportError(f"bulan harus 1-12, bukan {bulan}")

    data = ambil_data(bulan, tahun)

    wb = rs.load_workbook(TEMPLATE)
    ws = wb.active
    ws.title = f"{bulan}_{tahun % 100:02d}"
    ws[KOL_JUDUL_BULAN] = f"BULAN: {NAMA_BULAN[bulan]} {tahun}"

    baris_header = _cari_baris(ws, LABEL_HEADER, 1)
    kolom = _peta_kolom(ws, baris_header)
    # Header dua tingkat: data mulai di bawah sel A header yang di-merge.
    baris_pertama = max((m.max_row for m in ws.merged_cells.ranges
                         if m.min_col == 1 and m.min_row == baris_header),
                        default=baris_header) + 1
    baris_total = _cari_baris(ws, LABEL_TOTAL, baris_pertama)
    kantor_template = {}
    for baris in range(baris_pertama, baris_total):
        kode = str(ws[f"A{baris}"].value or "").strip().upper()
        if kode:
            kantor_template[kode] = baris

    konsolidasi = ambil_konsolidasi()
    per_bulan = susun_per_bulan(data, list(kantor_template), tahun, ambil_saldo_awal(),
                                konsolidasi)

    # Tabel atas: bulan laporan per kantor.
    ini = per_bulan.get(bulan, {})
    total = {nama: 0 for nama in NILAI}
    for kantor, baris in kantor_template.items():
        nilai = ini.get(kantor)
        if nilai is None:
            continue    # kantor tanpa data: barisnya dibiarkan kosong
        _tulis(ws, kolom, baris, nilai)
        for nama in NILAI:
            total[nama] += nilai[nama]
    _tulis(ws, kolom, baris_total, total)

    # Tabel bawah: total semua kantor per bulan di tahun laporan.
    baris_judul = _cari_baris(ws, LABEL_BULAN, baris_total + 1)
    baris_total_bawah = _cari_baris(ws, LABEL_TOTAL, baris_judul + 1)
    total_bawah = {nama: 0 for nama in NILAI}
    total_bulan = {}    # baris tabel bawah → total sebulan (untuk grafik indeks)
    for baris in range(baris_judul + 1, baris_total_bawah):
        label = str(ws[f"A{baris}"].value or "").strip().upper()
        if label not in NAMA_BULAN or not per_bulan.get(NAMA_BULAN.index(label)):
            continue    # bulan sesudah bulan laporan / tanpa data: kosong
        sebulan = {nama: sum(v[nama] for v in per_bulan[NAMA_BULAN.index(label)].values())
                   for nama in NILAI}
        _tulis(ws, kolom, baris, sebulan)
        total_bulan[baris] = sebulan
        for nama, v in sebulan.items():
            # Saldo (AKUMULASI CAD): bulan terakhir yang terisi, bukan jumlah
            # semua bulan — menjumlah saldo bulanan menghitung CAD berkali-kali.
            total_bawah[nama] = v if nama in SALDO else total_bawah[nama] + v
    _tulis(ws, kolom, baris_total_bawah, total_bawah)

    _tambah_grafik(ws, kolom, bulan, tahun, total_bulan, baris_total_bawah + 2,
                   kantor=(baris_pertama, baris_total - 1),
                   judul_bulanan=baris_judul,
                   bulanan=(baris_judul + 1, baris_total_bawah - 1))

    catatan = _catatan(data.get((tahun, bulan), {}), kantor_template, bulan, tahun)
    for k in sorted(konsolidasi):
        for (t, b) in sorted(konsolidasi[k]):
            if (t, b) <= (tahun, bulan):
                catatan.append(f"AKUMULASI CAD {k} dikonsolidasi per {t:04d}-{b:02d}: "
                               f"{konsolidasi[k][(t, b)]:,.2f}")

    buf = io.BytesIO()
    wb.save(buf)
    nama_file = f"keuangan-{tahun:04d}-{bulan:02d}.xlsx"
    log.info("Laporan %s dibangun (%d kantor terisi, %d catatan).",
             nama_file, len(ini), len(catatan))
    return rs._kunci_xlsx(buf.getvalue()), nama_file, catatan


# ── Grafik ──────────────────────────────────────────────────────────────────

# Warna kategori dipakai berurutan, tidak pernah diputar ulang: seri pertama
# selalu biru, kedua oranye, ketiga hijau-tosca, keempat kuning.
WARNA = ["2A78D6", "EB6834", "1BAF7A", "EDA100"]
WARNA_GRID = "E1E0DC"
WARNA_LATAR = "FFFFFF"
FMT_RUPIAH = '#,##0.0,," jt"'     # 93.959.750 → "94,0 jt"
FMT_ORANG = "#,##0"
FMT_INDEKS = "0"

# Tata letak: grafik ditambatkan ke rentang sel (dua sudut), bukan ukuran cm,
# jadi selalu selebar tabel apa pun lebar kolomnya. Tiap tingkat: (baris awal,
# baris akhir, [nama grafik]) — baris relatif terhadap baris pertama grafik
# (dua baris di bawah TOTAL tabel bulanan); satu nama = selebar tabel, dua =
# kiri | kanan.
TINGKAT = [
    (0, 19, ["dinamika"]),
    (21, 37, ["aktif", "setor"]),
    (39, 54, ["cad"]),
    (56, 77, ["komposisi", "tunai_anggota"]),
]
JEDA_EMU = 114300                 # ±0,3 cm antara grafik kiri dan kanan

# Grafik dinamika: satu sumbu untuk orang dan rupiah lewat indeks (bulan
# pertama yang berisi = 100). Dua sumbu-y menyesatkan, dan pada satu sumbu
# rupiah sukarela & nasabah tunai akan rata di dasar.
SERI_INDEKS = [("tunai", "Nasabah tunai"), ("wajib", "Simpanan wajib"),
               ("pokok", "Simpanan pokok"), ("sukarela", "Simpanan sukarela")]


def _gaya_sumbu(chart, fmt: str, *, mulai_nol: bool = True) -> None:
    chart.x_axis.delete = False     # openpyxl 3.1 menyembunyikan sumbu bila tidak diisi
    chart.y_axis.delete = False
    chart.y_axis.numFmt = fmt
    chart.y_axis.majorGridlines.spPr = GraphicalProperties(
        ln=LineProperties(solidFill=WARNA_GRID, w=6350))
    if mulai_nol:
        chart.y_axis.scaling.min = 0


def _ref(ws, kolom: str, rentang: tuple) -> "Reference":
    # Bentuk koordinat, bukan range_string: nama sheet "10_26" perlu dikutip.
    i = column_index_from_string(kolom)
    return Reference(ws, min_col=i, max_col=i, min_row=rentang[0], max_row=rentang[1])


def _kolom(ws, judul, seri, kategori, rentang, fmt, *, tumpuk=False, mendatar=False):
    """Diagram batang; `seri` = [(huruf kolom, nama)]. Legend hanya bila >1 seri."""
    c = BarChart()
    c.type = "bar" if mendatar else "col"
    c.title = judul
    if tumpuk:
        c.grouping, c.overlap = "stacked", 100
    c.gapWidth = 60
    for i, (kol, nama) in enumerate(seri):
        s = Series(_ref(ws, kol, rentang), title=nama)
        s.graphicalProperties.solidFill = WARNA[i]
        # Garis tepi warna latar = celah tipis antar segmen / batang.
        s.graphicalProperties.line.solidFill = WARNA_LATAR
        s.graphicalProperties.line.width = 12700
        c.series.append(s)
    c.set_categories(kategori)
    _gaya_sumbu(c, fmt)
    if mendatar:
        c.x_axis.scaling.orientation = "maxMin"   # kantor pertama di atas
        c.x_axis.tickLblSkip = 1                  # semua kode kantor tampil
    if len(seri) > 1:
        c.legend.position = "b"
    else:
        c.legend = None             # satu seri: judul sudah menamainya
    return c


def _garis(ws, judul, seri, kategori, rentang, fmt):
    """Diagram garis; `seri` = [(huruf kolom, nama)]. Legend hanya bila >1 seri."""
    c = LineChart()
    c.title = judul
    for i, (kol, nama) in enumerate(seri):
        s = Series(_ref(ws, kol, rentang), title=nama)
        s.graphicalProperties.line.solidFill = WARNA[i]
        s.graphicalProperties.line.width = 25400
        s.smooth = False
        s.marker.symbol, s.marker.size = "circle", 7
        s.marker.graphicalProperties = GraphicalProperties(solidFill=WARNA[i])
        s.marker.graphicalProperties.line.solidFill = WARNA_LATAR
        c.series.append(s)
    c.set_categories(kategori)
    c.display_blanks = "gap"        # bulan sesudah bulan laporan = kosong, bukan nol
    _gaya_sumbu(c, fmt, mulai_nol=False)
    if len(seri) > 1:
        c.legend.position = "b"
    else:
        c.legend = None
    return c


def _tulis_indeks(ws, judul_bulanan: int, bulanan: tuple, total_bulan: dict) -> list:
    """
    Kolom indeks tersembunyi di kanan tabel bulanan: tiap seri dibagi nilai
    bulan pertamanya yang bukan nol, ×100. Bulan tanpa data dibiarkan kosong
    supaya garisnya terputus, bukan jatuh ke nol.
    Kembalikan ([(huruf, nama)], semua nilai indeks).
    """
    mulai = ws.max_column + 2       # satu kolom jeda dari tabel
    seri, semua = [], []
    for i, (nama, label) in enumerate(SERI_INDEKS):
        huruf = get_column_letter(mulai + i)
        ws[f"{huruf}{judul_bulanan}"] = f"INDEKS {label.upper()}"
        dasar = next((v[nama] for b, v in sorted(total_bulan.items()) if v[nama]), None)
        for baris in range(bulanan[0], bulanan[1] + 1):
            v = total_bulan.get(baris)
            if v is not None and dasar:
                sel = ws[f"{huruf}{baris}"]
                sel.value = round(v[nama] / dasar * 100, 1)
                semua.append(sel.value)
                sel.number_format = "0.0"
        ws.column_dimensions[huruf].hidden = True
        seri.append((huruf, label))
    return seri, semua


def _tambah_grafik(ws, kolom: dict, bulan: int, tahun: int, total_bulan: dict,
                   baris_grafik: int, *,
                   kantor: tuple, judul_bulanan: int, bulanan: tuple) -> None:
    """
    Grafik mulai di `baris_grafik`, di bawah tabel: tren bulanan (tabel bawah)
    dan perbandingan kantor bulan laporan (tabel atas).
    """
    bln = _ref(ws, "A", bulanan)
    ktr = _ref(ws, "A", kantor)
    aktif = [(kolom[f"aktif_{i}"], f"K{i}") for i in (1, 2, 3)]
    label = f"{NAMA_BULAN[bulan]} {tahun}"

    seri_indeks, nilai_indeks = _tulis_indeks(ws, judul_bulanan, bulanan, total_bulan)
    dinamika = _garis(ws, "Dinamika Nasabah Tunai & Simpanan",
                      seri_indeks, bln, bulanan, FMT_INDEKS)
    dinamika.visible_cells_only = False     # datanya di kolom tersembunyi
    dinamika.y_axis.title = "Indeks (bulan pertama = 100)"
    if nilai_indeks:
        # Sumbu dari dekat nilai terendah, bukan nol: yang dibaca di sini
        # perubahan relatif, dan dari nol semua garis menumpuk di sekitar 100.
        dinamika.y_axis.scaling.min = max(0, (min(nilai_indeks) // 10) * 10 - 10)

    grafik = {
        "dinamika": dinamika,
        "aktif": _kolom(ws, "Nasabah Aktif per Bulan", aktif, bln, bulanan, FMT_ORANG,
                        tumpuk=True),
        "setor": _kolom(ws, "Total Kontribusi vs Total Setor per Bulan",
                        [(kolom["kontribusi"], "Total kontribusi"),
                         (kolom["setor"], "Total setor")], bln, bulanan, FMT_RUPIAH),
        "cad": _kolom(ws, "CAD Bulan Ini per Bulan", [(kolom["cad"], "CAD bulan ini")],
                      bln, bulanan, FMT_RUPIAH),
        "komposisi": _kolom(ws, f"Komposisi Simpanan per Kantor — {label}",
                            [(kolom["wajib"], "Wajib"), (kolom["pokok"], "Pokok"),
                             (kolom["sukarela"], "Sukarela")],
                            ktr, kantor, FMT_RUPIAH, tumpuk=True, mendatar=True),
        "tunai_anggota": _kolom(ws, f"Nasabah Tunai vs Total Anggota per Kantor — {label}",
                                [(kolom["tunai"], "Nasabah tunai"),
                                 (kolom["total_anggota"], "Total anggota")],
                                ktr, kantor, FMT_ORANG, mendatar=True),
    }

    # Kolom 0-based: tabel A..kolom terakhir, dibelah dua di tengah.
    akhir = max(column_index_from_string(h) for h in kolom.values())
    tengah = 1 + (akhir - 1) // 2
    for awal, ujung, nama in TINGKAT:
        rentang = [(0, 0, akhir)] if len(nama) == 1 else [(0, 0, tengah), (tengah, JEDA_EMU, akhir)]
        for n, (dari, geser, sampai) in zip(nama, rentang):
            c = grafik[n]
            c.anchor = TwoCellAnchor(
                _from=AnchorMarker(col=dari, colOff=geser, row=baris_grafik - 1 + awal),
                to=AnchorMarker(col=sampai, row=baris_grafik + ujung))
            ws.add_chart(c)

    # Cetak: A4 tegak selebar satu halaman — tabel di halaman pertama, grafik
    # mulai di halaman baru supaya tidak terbelah di tengah.
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = "portrait"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.row_breaks.append(Break(id=baris_grafik - 1))
    # Area cetak eksplisit sampai sebaris di bawah grafik terakhir; tanpa ini
    # rentang cetak berhenti di sel terisi terakhir dan tepi bawah grafik terpotong.
    ws.print_area = f"A1:{get_column_letter(akhir)}{baris_grafik + TINGKAT[-1][1] + 1}"


def _catatan(data_bulan: dict, kantor_template: dict, bulan: int, tahun: int) -> list:
    """Hal yang perlu diketahui operator; ditulis ke log relay, bukan ke Telegram."""
    catatan = rs._catatan_tarikan(data_bulan, bulan, tahun)
    kosong = sorted(set(kantor_template) - set(data_bulan))
    if kosong:
        catatan.append("Tanpa data di warehouse: " + ", ".join(kosong))
    lebih = sorted(set(data_bulan) - set(kantor_template))
    if lebih:
        catatan.append("Ada di warehouse tapi tidak ada barisnya di template: "
                       + ", ".join(lebih))
    return catatan
