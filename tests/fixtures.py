"""
Deterministic input fixtures: finance.xlsx / data.xlsx workbooks exactly as the
offices fill them, plus the raw capil table shape from production.

Values are derived from (office, month) with simple arithmetic so every number
in a golden file can be traced back by hand.
"""

import io

from openpyxl import Workbook

# Columns of raw_a1 in production (data/db-schema/dump-capil_db-*.sql), in
# order. Order matters: mart_capil is a positional UNION ALL.
KOLOM_CAPIL = [
    "K", "JK", "SD", "LMG", "No_", "SMA", "SMP", "Ver", "Code", "Utang", "Jur_S1",
    "Jur_S2", "Jur_S3", "Mentor", "Piutang", "Univ_S1", "Univ_S2", "Univ_S3",
    "Tabungan", "Th_Lahir", "Bln_Lahir", "Jur_D1_D4", "Pesantren", "Tgl_Lahir",
    "Gelar_Awal", "Univ_D1_D4", "Usia_Lahir", "Gelar_Akhir", "Status_Nikah",
    "Th_Integrasi", "Alamat_Negara", "Bln_Integrasi", "Tgl_Integrasi",
    "Usia_Integrasi", "Alamat_Provinsi", "Jenis_Pekerjaan", "Status_Tabungan",
    "Alamat_Kabupaten", "Alamat_Kecamatan", "Status_Aktivitas", "Jabatan_Pekerjaan",
    "Keahlian_Khusus_A", "Keahlian_Khusus_B", "Keahlian_Khusus_C",
    "Keahlian_Khusus_D", "Keahlian_Khusus_E", "Jenis_Pemberdayaan",
    "Status_Pemberdayaan", "Gaji_Rata_rata_Pekerjaan", "Aset_Hak_Milik_Mobil__Rp_",
    "Aset_Hak_Milik_Motor__Rp_", "Aset_Hak_Milik_Rumah__m2_", "Aset_Hak_Milik_Tanah__m2_",
]

# How a few of those headers are actually written in the Excel file — the
# loader must fold them back onto the DB names.
JUDUL_FILE_CAPIL = {
    "No_": "No.",
    "Aset_Hak_Milik_Tanah__m2_": "Aset Hak Milik Tanah (m2)",
    "Aset_Hak_Milik_Mobil__Rp_": "Aset Hak Milik Mobil (Rp)",
    "Status_Aktivitas": "Status Aktivitas",
}

KANTOR_CAPIL = ["a1", "a2", "a3", "b1", "b2", "b3", "b4", "b5",
                "c1", "c2", "c3", "c4", "c5", "c6"]

JENIS = ["FI", "ZF", "AQQ", "FDY", "IFQ", "LQT", "SDQ", "SNK", "TDY", "ZKT"]
JUDUL_REKAP = ["JENIS", "TOTAL 100 PERSEN", "DIKELOLA KANWIL", "DISETOR", "PEMBULATAN SETOR"]
JUDUL_RINCIAN = ["INSTANSI"] + [f"TUNAI {j}" for j in JENIS] + [f"NOMINAL {j}" for j in JENIS]
INSTANSI = ["INST-A", "INST-B", "KPJ1"]


def ddl_capil(tabel: str) -> str:
    kolom = ",\n    ".join(f'"{k}" character varying' for k in KOLOM_CAPIL)
    return f"""CREATE TABLE public.{tabel} (
    _airbyte_raw_id character varying NOT NULL,
    _airbyte_extracted_at timestamp with time zone NOT NULL,
    _airbyte_meta jsonb NOT NULL,
    _airbyte_generation_id bigint NOT NULL,
    {kolom}
)"""


def _simpan(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def nilai_finance(kantor: str, bulan: int, koreksi: int = 0) -> dict:
    """Numbers for one office-month. `koreksi` shifts them (a corrected re-upload)."""
    dasar = (ord(kantor[0].upper()) - 64) * 1_000_000 + int(kantor[1:]) * 100_000 \
        + bulan * 10_000 + koreksi * 1_000
    rekap = []
    for i, j in enumerate(JENIS):
        total = dasar + i * 1_000
        rekap.append([f"NOMINAL {j}", total, total * 0.25, total * 0.75 + 0.5,
                      round(total * 0.75 / 1000) * 1000])
    # 'CAD ' with a trailing space, as the real files have it.
    cad = dasar // 100
    rekap.append(["CAD ", None, None, cad + 0.25, round(cad / 5000) * 5000])
    rincian = []
    for n, inst in enumerate(INSTANSI, start=1):
        tunai = [n * (i + 1) + bulan for i in range(len(JENIS))]
        nominal = [t * 10_000 + koreksi for t in tunai]
        rincian.append([inst] + tunai + nominal)
    return {"REKAP": rekap, "RINCIAN": rincian}


def workbook_finance(kantor: str, bulan: int, koreksi: int = 0, *, ubah=None,
                     sheet_lain: bool = True) -> bytes:
    """finance.xlsx for one office-month. `ubah(wb)` may vandalise it for error cases."""
    isi = nilai_finance(kantor, bulan, koreksi)
    wb = Workbook()
    ws = wb.active
    ws.title = "REKAP"
    ws.append(JUDUL_REKAP)
    for r in isi["REKAP"]:
        ws.append(r)
    ws = wb.create_sheet("RINCIAN")
    ws.append(JUDUL_RINCIAN)
    for r in isi["RINCIAN"]:
        ws.append(r)
    ws.append([None] * len(JUDUL_RINCIAN))     # empty separator row is skipped
    if sheet_lain:
        wb.create_sheet("Petunjuk").append(["Isi sheet REKAP dan RINCIAN"])
    if ubah:
        ubah(wb)
    return _simpan(wb)


def baris_capil(kantor: str, bulan: int, tahun: int = 2026) -> list:
    """
    A small office roster covering every branch of the report queries:
    pengurus vs anggota (LMG PRA / PJ% / KPJ%), JK L/P, K 1/2/3, all
    Status_Aktivitas values, Status_Tabungan 'Paham' (wajib_ifq), and
    integration month/year (DAKWAH HASIL). Grows by one member per month.
    """
    pola = [
        # LMG,    JK,  K,   aktivitas, tabungan, bln_int, th_int
        ("INST-A", "L", "1", "A",  "Paham", None, None),
        ("INST-A", "P", "2", "M",  "Paham", None, None),
        ("INST-B", "L", "3", "AM", "Belum", None, None),
        ("INST-B", "p", "1", "NA", "Paham", None, None),     # lower-case jk
        ("PRA",    "L", "2", "A",  "Paham", "7", "2026"),
        ("PJ1",    "P", "3", "M",  None,    "8", "2026"),
        ("KPJ1",   "L", "1", "AM", "Paham", "8.0", "2026"),  # numeric-ish text
        ("KPJ2",   "P", "2", "NA", "Belum", " 9 ", "2026"),
    ]
    tambahan = max(0, bulan - 6) + (1 if kantor.lower().startswith("c") else 0)
    for i in range(tambahan):
        pola.append(("KPJ1", "LP"[i % 2], str(i % 3 + 1), "A", "Paham", str(bulan), str(tahun)))
    hasil = []
    for no, (lmg, jk, k, akt, tab, bln, th) in enumerate(pola, start=1):
        rec = {kol: None for kol in KOLOM_CAPIL}
        rec.update({
            "K": k, "JK": jk, "LMG": lmg, "No_": no, "Status_Aktivitas": akt,
            "Status_Tabungan": tab, "Bln_Integrasi": bln, "Th_Integrasi": th,
            "Alamat_Negara": "INDONESIA", "Alamat_Kabupaten": f"KAB {kantor.upper()}",
            "Alamat_Kecamatan": "Kec Satu", "Aset_Hak_Milik_Tanah__m2_": 120.0,
            "Th_Lahir": 1990 + no, "Usia_Lahir": None,
        })
        hasil.append(rec)
    # A row without K is dropped by staging/history (K IS NOT NULL).
    kosong_k = {kol: None for kol in KOLOM_CAPIL}
    kosong_k.update({"LMG": "INST-A", "JK": "L", "No_": len(hasil) + 1})
    hasil.append(kosong_k)
    return hasil


def workbook_capil(kantor: str, bulan: int, *, rumus_usia: bool = True,
                   kolom_ekstra: bool = True, ubah=None) -> bytes:
    """data.xlsx for one office. Usia_Lahir holds formulas without cached results."""
    wb = Workbook()
    ws = wb.active
    ws.title = "DATA"
    judul = [JUDUL_FILE_CAPIL.get(k, k) for k in KOLOM_CAPIL]
    if kolom_ekstra:
        judul += ["Nama Lengkap", "Catatan Petugas"]
    ws.append(judul)
    for n, rec in enumerate(baris_capil(kantor, bulan), start=2):
        baris = [rec[k] for k in KOLOM_CAPIL]
        if rumus_usia:
            baris[KOLOM_CAPIL.index("Usia_Lahir")] = f"=2026-T{n}"
        if kolom_ekstra:
            baris += [f"Warga {n}", None]
        ws.append(baris)
    wb.create_sheet("Rekap Manual").append(["bukan urusan loader"])
    if ubah:
        ubah(wb)
    return _simpan(wb)
