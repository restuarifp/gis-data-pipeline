"""
rekap_masalah.py — the Telegram recap text for a loader run.

Inputs are produced by the real loader (excel_loader.process_source with a fake
WebDAV), so a change in the loader's problem records that the recap can't
word anymore shows up here too.
"""

import unittest
from unittest import mock

import helpers  # noqa: F401
import fixtures as fx
from helpers import FrozenDatetime, assert_golden, load_script
from test_excel_loader import FakeWebdav, _rusak

import rekap_masalah as rm

el = load_script("excel_loader", alias="excel_loader_rekap")
el_capil = load_script("excel_loader", alias="excel_loader_capil_rekap",
                       env={"LOADER_DATASET": "capil", "CAPIL_SOURCE_PATHS": "A1"})


def _muat_palsu(cur, tabel, kontrak, baris, meta):
    return {"tabel": tabel, "baris": len(baris), "status": "dimuat", "tarikan": 7}


def _hasil_loader(modul, isi: dict, dataset="finance") -> dict:
    """Real process_source() over fake WebDAV; the DB write itself is stubbed."""
    kontrak_capil = {"CAPIL": {"tabel": "raw_{kantor}", "teks": list(fx.KOLOM_CAPIL),
                               "angka": [], "acuan": None}}
    with FakeWebdav(isi).pasang(modul), \
            mock.patch.object(modul, "_muat_dataset", _muat_palsu), \
            mock.patch.object(modul, "_kontrak_capil", lambda conn, tabel: kontrak_capil):
        kantor = [modul.process_source(mock.MagicMock(), f) for f in isi]
    return {"ok": all(k["ok"] for k in kantor), "dataset": dataset,
            "sheet_dibaca": ["REKAP", "RINCIAN"] if dataset == "finance" else [],
            "kantor": kantor}


def _dimuat(kantor, status="dimuat", airbyte=False):
    t = [{"tabel": f"raw_finance_rekap_{kantor.lower()}", "baris": 11, "status": status,
          "tarikan": 3},
         {"tabel": f"raw_finance_rincian_{kantor.lower()}", "baris": 3, "status": status,
          "tarikan": 3}]
    if airbyte:
        t[0]["airbyte_aktif"] = True
    return {"kantor": kantor, "sumber": f"/Kantor/{kantor}/Finance", "ok": True,
            "tabel": t, "masalah": [{"jenis": "sheet_tak_dikenal", "galat": False,
                                     "sheet": "Petunjuk", "file": "finance.xlsx"}]}


def skenario() -> dict:
    a1 = "/Kantor/A1/Finance"
    ditolak = _hasil_loader(el, {
        a1: {"finance.xlsx": fx.workbook_finance("a1", 9, ubah=_rusak(
            REKAP__B3="Rp 1.000.000", REKAP__D4="-", REKAP__D5="-", REKAP__D6="-",
            RINCIAN__B2="1.234", RINCIAN__C3="1,5", RINCIAN__D3="12 345",
            RINCIAN__E3="1,234,567", RINCIAN__F3="abc", RINCIAN__G3="x1",
            RINCIAN__V2="=B2*1000", RINCIAN__F1="TUNAI IFQQ"))},
        "/Kantor/B2/Finance": {"finance.xlsx": fx.workbook_finance(
            "b2", 9, ubah=lambda wb: setattr(wb["RINCIAN"], "title", "Rincian Sept"))},
        "/Kantor/C3/Finance": {},
    })
    ditolak["kantor"] += [_dimuat("C1"), _dimuat("C2", status="tidak berubah")]

    capil = _hasil_loader(el_capil, {
        "/Kantor/A1": {"data.xlsx": fx.workbook_capil("a1", 9)},
        "/Kantor/C1": {"Data Capil.xlsx": b"", "absen.xlsx": b""},
    }, dataset="capil")

    return {
        "semua_masuk": {"ok": True, "dataset": "finance", "kantor": [_dimuat("A1"), _dimuat("C1")]},
        "tidak_berubah": {"ok": True, "kantor": [_dimuat("A1", status="tidak berubah")]},
        "ditolak_campur": ditolak,
        "capil": capil,
        "airbyte_aktif": {"ok": True, "dataset": "capil",
                          "kantor": [_dimuat("B1", airbyte=True)]},
        "sistem": {"ok": False, "dataset": "finance", "kantor": [
            {"kantor": "A1", "ok": False, "tabel": [], "masalah": [
                {"jenis": "gagal_simpan", "galat": True, "sistem": True,
                 "detail": "deadlock detected\nDETAIL: Process 1 waits for ShareLock"}]},
            {"kantor": "TESTER", "ok": True, "tabel": [], "masalah": [
                {"jenis": "kantor_di_luar_pola", "galat": False, "sistem": True,
                 "detail": "tester"}]}]},
        "loader_mati": {"ok": False, "dataset": "finance",
                        "error": "gagal konek ke database: timeout", "kantor": []},
    }


class TestSusun(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(rm, "datetime", FrozenDatetime)
        p.start()
        self.addCleanup(p.stop)

    def test_pesan_per_skenario(self):
        pesan = {nama: rm.susun(h, durasi="12 detik") for nama, h in skenario().items()}
        pesan["pengingat"] = rm.susun(skenario()["ditolak_campur"], diulang=True)
        for teks in pesan.values():
            self.assertLessEqual(len(teks), rm.BATAS_PESAN + 200)
            self.assertNotIn("<pre>", teks)
        assert_golden(self, "rekap_masalah/susun", pesan)

    def test_pesan_dipotong_per_baris(self):
        banyak = {"ok": False, "kantor": [
            {"kantor": f"K{i}", "ok": False, "tabel": [], "masalah": [
                {"jenis": "bukan_angka", "galat": True, "file": "f.xlsx", "sheet": "REKAP",
                 "sel": f"D{j}", "kolom": "DISETOR", "nilai": f"isi-{j}"} for j in range(30)]}
            for i in range(30)]}
        teks = rm.susun(banyak)
        self.assertLessEqual(len(teks), rm.BATAS_PESAN + 200)
        self.assertIn("rekap dipotong", teks)
        self.assertEqual(teks.count("<code>"), teks.count("</code>"))


class TestSidik(unittest.TestCase):
    def test_sidik(self):
        s = skenario()
        bersih = {"ok": True, "kantor": [{**_dimuat("A1"), "masalah": []}]}
        self.assertEqual(rm.sidik(bersih), "")
        # Notes count too: a newly ignored sheet is a state change worth one message.
        self.assertNotEqual(rm.sidik(s["semua_masuk"]), "")
        self.assertEqual(rm.sidik(s["tidak_berubah"]),
                         rm.sidik({"kantor": [_dimuat("A1")]}))
        self.assertNotEqual(rm.sidik(s["ditolak_campur"]), "")
        self.assertEqual(rm.sidik(s["ditolak_campur"]), rm.sidik(skenario()["ditolak_campur"]))
        self.assertNotEqual(rm.sidik(s["airbyte_aktif"]), "")
        # Intentional columns (KOLOM_SENGAJA) never trigger a reminder.
        dengan = {"kantor": [{"kantor": "A1", "masalah": [
            {"jenis": "kolom_tambahan", "galat": False, "kolom": "Nama Lengkap"}]}]}
        self.assertEqual(rm.sidik(dengan), "")

    def test_dimuat(self):
        s = skenario()
        self.assertTrue(rm.dimuat(s["semua_masuk"]))
        self.assertFalse(rm.dimuat(s["tidak_berubah"]))
        self.assertFalse(rm.dimuat(s["loader_mati"]))

    def test_saran_angka(self):
        saran = {v: rm._saran_angka(v) for v in
                 ("Rp 1.000.000", "Rp. abc", "1.234.567", "1,5", "1,234,567", "12 345",
                  "-", "—", "abc")}
        assert_golden(self, "rekap_masalah/saran_angka", saran)


if __name__ == "__main__":
    unittest.main()
