"""
Report builders (report_summary = Rekap Bulanan, report_finance = Laporan
Keuangan) with the warehouse query replaced by fixed data — pins how numbers
land in the templates. The real SQL is exercised in tests/integration.
"""

import io
import json
import unittest
from datetime import datetime
from unittest import mock

import helpers
from helpers import assert_golden, dump_xlsx

import report_finance as rf
import report_summary as rs


def data_rekap(bulan: int) -> dict:
    """ambil_data() result: {KANTOR: {query column: value}}."""
    hasil = {}
    for n, kantor in enumerate(["A1", "A2", "B1", "C1", "C6", "Z9"], start=1):
        if kantor == "A2" and bulan == 9:
            continue                                   # no data this month
        rec = {nama: n * 10 + i + bulan for i, nama in enumerate(rs.KOLOM.values())}
        rec["cad"] = n * 1_000_000 + bulan * 1000 + 0.5     # non-integer money
        rec["ditarik_capil"] = datetime(2026, bulan + 1, 3, 10)
        rec["ditarik_finance"] = (None if kantor == "C6" else
                                  datetime(2026, bulan, 20) if kantor == "B1" else
                                  datetime(2026, bulan + 1, 4, 8))
        hasil[kantor] = rec
    return hasil


def _rec_keu(kantor_n, bulan, ditarik):
    return {"tunai": kantor_n * 7 + bulan, "aktif_1": kantor_n + bulan, "aktif_2": 2 * kantor_n,
            "aktif_3": bulan, "petugas": kantor_n + 3,
            "wajib": kantor_n * 1_000_000 + bulan * 10_000.5,
            "pokok": kantor_n * 100_000, "sukarela": bulan * 5_000,
            "pemb_wajib": kantor_n * 900_000, "pemb_pokok": kantor_n * 90_000,
            "pemb_cad": 1_000 * bulan + kantor_n * 5_000,
            "cad": 1_000 * bulan + kantor_n * 4_999.75,
            "ditarik_capil": ditarik, "ditarik_finance": ditarik}


def data_keuangan(bulan: int, tahun: int) -> dict:
    """ambil_data() result for report_finance: {(year, month): {KANTOR: rec}}."""
    hasil = {}
    for b in range(1, bulan + 1):
        isi = {}
        for n, kantor in enumerate(["A1", "B2", "C1"], start=1):
            if kantor == "B2" and b < 4:
                continue                                   # joins in April
            ditarik = datetime(tahun, b + 1, 2, 9) if b < 12 else datetime(tahun + 1, 1, 2)
            if kantor == "C1" and b in (5, 6):
                # No new pull for June: May's snapshot reused, CAD not added twice.
                ditarik = datetime(tahun, 6, 2, 9)
            isi[kantor] = _rec_keu(n, 5 if (kantor == "C1" and b == 6) else b, ditarik)
        hasil[(tahun, b)] = isi
    hasil[(tahun - 1, 12)] = {"A1": _rec_keu(1, 12, datetime(tahun, 1, 3))}
    return hasil


class TestRekapBulanan(unittest.TestCase):
    def setUp(self):
        for f in helpers.HISTORY_DIR.glob("*.json"):
            f.unlink()
        p = mock.patch.object(rs, "ambil_data", side_effect=lambda b, t: data_rekap(b))
        p.start()
        self.addCleanup(p.stop)

    def test_dua_bulan_berurutan(self):
        isi8, nama8, cat8 = rs.bangun_laporan(8, 2026)
        isi9, nama9, cat9 = rs.bangun_laporan(9, 2026)
        self.assertEqual((nama8, nama9), ("rekap-2026-08.xlsx", "rekap-2026-09.xlsx"))
        arsip = json.loads((helpers.HISTORY_DIR / "2026-09.json").read_text())
        arsip.pop("dibuat")
        assert_golden(self, "reports/rekap_2026_08", {"xlsx": dump_xlsx(isi8), "catatan": cat8})
        assert_golden(self, "reports/rekap_2026_09", {"xlsx": dump_xlsx(isi9), "catatan": cat9,
                                                      "arsip": arsip})

    def test_arsip_rusak_dianggap_kosong(self):
        (helpers.HISTORY_DIR / "2026-07.json").write_text("{rusak")
        _, _, catatan = rs.bangun_laporan(8, 2026)
        self.assertTrue(any("Belum ada arsip Jul 2026" in c for c in catatan))

    def test_bulan_tidak_valid(self):
        with self.assertRaises(rs.ReportError):
            rs.bangun_laporan(13, 2026)

    def test_angka(self):
        from decimal import Decimal
        self.assertEqual(rs._angka(None), 0)
        self.assertEqual(rs._angka(Decimal("5.00")), 5)
        self.assertIsInstance(rs._angka(Decimal("5.00")), int)
        self.assertEqual(rs._angka(Decimal("5.25")), 5.25)
        self.assertEqual(rs._bulan_sebelum(1, 2026), (12, 2025))
        self.assertEqual(rs._bulan_sesudah(12, 2026), (1, 2027))

    def test_password(self):
        if rs.msoffcrypto is None:
            self.skipTest("msoffcrypto-tool not installed")
        with mock.patch.object(rs, "PASSWORD_XLSX", "rahasia"):
            isi, _, _ = rs.bangun_laporan(8, 2026)
        self.assertFalse(isi.startswith(b"PK"))            # not a plain zip any more
        f = rs.msoffcrypto.OfficeFile(io.BytesIO(isi))
        f.load_key(password="rahasia")
        keluar = io.BytesIO()
        f.decrypt(keluar)
        self.assertTrue(keluar.getvalue().startswith(b"PK"))


class TestLaporanKeuangan(unittest.TestCase):
    def setUp(self):
        for nama, fungsi in (("ambil_data", data_keuangan),
                             ("ambil_saldo_awal", lambda: {"A1": 1_000_000, "C1": 62_245_000}),
                             ("ambil_konsolidasi", lambda: {})):
            p = mock.patch.object(rf, nama, side_effect=fungsi)
            p.start()
            self.addCleanup(p.stop)

    def test_september(self):
        isi, nama, catatan = rf.bangun_laporan(9, 2026)
        self.assertEqual(nama, "keuangan-2026-09.xlsx")
        assert_golden(self, "reports/keuangan_2026_09", {"xlsx": dump_xlsx(isi),
                                                         "catatan": catatan})

    def test_januari_saldo_menyeberang_tahun(self):
        isi, _, catatan = rf.bangun_laporan(1, 2026)
        assert_golden(self, "reports/keuangan_2026_01", {"xlsx": dump_xlsx(isi),
                                                         "catatan": catatan})

    def test_template_tanpa_header(self):
        from openpyxl import load_workbook
        wb = load_workbook(rf.TEMPLATE)
        ws = wb.active
        hdr = rf._cari_baris(ws, rf.LABEL_HEADER, 1)
        for kol in range(1, ws.max_column + 1):
            if str(ws.cell(hdr, kol).value or "").strip().upper() == "TOTAL SETOR":
                ws.cell(hdr, kol).value = "TOTAL SETORAN"
        with self.assertRaisesRegex(rs.ReportError, "TOTAL SETOR"):
            rf._peta_kolom(ws, hdr)


if __name__ == "__main__":
    unittest.main()
