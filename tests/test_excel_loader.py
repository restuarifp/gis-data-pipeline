"""
excel_loader.py — reading, validating and rejecting office files (no database).

The database half (table shape, generation ids, skip-unchanged, atomicity) is
in tests/integration/test_pipeline.py.
"""

import datetime as dt
import unittest
from decimal import Decimal
from unittest import mock

import helpers  # noqa: F401  (pins env before the scripts are imported)
import fixtures as fx
from helpers import assert_golden, load_script

el = load_script("excel_loader")
el_capil = load_script("excel_loader", alias="excel_loader_capil",
                       env={"LOADER_DATASET": "capil", "CAPIL_SOURCE_PATHS": "A1, C1"})

KONTRAK_CAPIL = {"CAPIL": {"tabel": "raw_{kantor}", "teks": list(fx.KOLOM_CAPIL),
                           "angka": [], "acuan": None}}


class FakeWebdav:
    """Stands in for list_xlsx()/download(): {folder: {filename: bytes | Exception}}."""

    def __init__(self, isi: dict):
        self.isi = isi

    def list_xlsx(self, folder):
        if folder not in self.isi:
            raise RuntimeError(f"404 Not Found: {folder}")
        return list(self.isi[folder])

    def download(self, folder, filename):
        v = self.isi[folder][filename]
        if isinstance(v, Exception):
            raise v
        return v

    def pasang(self, modul):
        return mock.patch.multiple(modul, list_xlsx=self.list_xlsx, download=self.download)


class TestPaths(unittest.TestCase):
    def test_resolve_source(self):
        kasus = {
            "A1/Finance": "/Kantor/A1/Finance",
            "/Kantor/A1/Finance": "/Kantor/A1/Finance",       # idempotent join
            "Kantor/A1/Finance/": "/Kantor/A1/Finance",
            "A1%20Baru/Finance": "/Kantor/A1 Baru/Finance",   # URL-encoded
            "A1\\Finance": "/Kantor/A1/Finance",               # Windows separator
            "./A1/./Finance": "/Kantor/A1/Finance",
        }
        for masuk, keluar in kasus.items():
            with self.subTest(masuk=masuk):
                self.assertEqual(el.resolve_source(masuk), keluar)

    def test_resolve_source_menolak_keluar_batas(self):
        for jahat in ("../etc", "A1/../../x", "..", "", "  ", "."):
            with self.subTest(jahat=jahat), self.assertRaises(ValueError):
                el.resolve_source(jahat)

    def test_tanpa_source_home_tetap_tolak_dotdot(self):
        with mock.patch.object(el, "SOURCE_HOME", ""):
            self.assertEqual(el.resolve_source("A1/Finance"), "/A1/Finance")
            with self.assertRaises(ValueError):
                el.resolve_source("../A1")

    def test_parse_sources_dan_konfigurasi_awal(self):
        self.assertEqual(el.parse_sources("A1/Finance,\n C1/Finance ,,"),
                         ["/Kantor/A1/Finance", "/Kantor/C1/Finance"])
        self.assertEqual(el.SOURCE_PATHS, ["/Kantor/A1/Finance", "/Kantor/C1/Finance"])
        self.assertEqual(el_capil.SOURCE_PATHS, ["/Kantor/A1", "/Kantor/C1"])
        self.assertEqual(el.WEBDAV_BASE, "https://nextcloud.test/remote.php/dav/files/tester")

    def test_capil_default_dari_folder_finance(self):
        m = load_script("excel_loader", alias="excel_loader_capil_default",
                        env={"LOADER_DATASET": "capil", "CAPIL_SOURCE_PATHS": "",
                             "NEXTCLOUD_SOURCE_PATHS": "A1/Finance, B2/finance/"})
        self.assertEqual(m.SOURCE_PATHS, ["/Kantor/A1", "/Kantor/B2"])

    def test_validate_params(self):
        self.assertEqual(el.validate_params({}), {})
        self.assertEqual(el.validate_params({"sources": ""}), {})
        self.assertEqual(el.validate_params({"sources": "A1/Finance C1/Finance"}),
                         {"sources": ["/Kantor/A1/Finance", "/Kantor/C1/Finance"]})
        self.assertEqual(el.validate_params({"sources": ["B2/Finance"]}),
                         {"sources": ["/Kantor/B2/Finance"]})
        for buruk in ({"sources": 5}, {"sources": ["../x"]}, {"sources": [" "]}):
            with self.subTest(buruk=buruk), self.assertRaises(ValueError):
                el.validate_params(buruk)

    def test_url_dan_nama_kantor(self):
        self.assertEqual(el._url("/tester/Kantor/A1"),
                         "https://nextcloud.test/remote.php/dav/files/tester/Kantor/A1")
        self.assertEqual(el._kantor_name("/Kantor/A1/Finance"), "A1")
        self.assertEqual(el._kantor_name("/Kantor/C1/finance/"), "C1")
        self.assertEqual(el._kantor_name("/Kantor/B3"), "B3")
        self.assertEqual(el._kantor_name("/"), "unknown")


class TestNilaiSel(unittest.TestCase):
    def test_nama_kolom_dan_lipat(self):
        self.assertEqual(el._nama_kolom(" TOTAL 100 PERSEN "), "TOTAL_100_PERSEN")
        self.assertEqual(el._nama_kolom("tunai-ifq"), "TUNAI_IFQ")
        self.assertEqual(el._lipat("No."), el._lipat("No_"))
        self.assertEqual(el._lipat("Aset Hak Milik Tanah (m2)"),
                         el._lipat("Aset_Hak_Milik_Tanah__m2_"))
        self.assertEqual(el._lipat("TUNAI IFQ"), "tunai_ifq")

    def test_ke_angka(self):
        self.assertIsNone(el._ke_angka(None))
        self.assertIsNone(el._ke_angka("   "))
        self.assertEqual(el._ke_angka(5), Decimal(5))
        self.assertEqual(el._ke_angka(0.1), Decimal("0.1"))            # shortest repr
        self.assertEqual(el._ke_angka(51677862.50000001), Decimal("51677862.50000001"))
        self.assertEqual(el._ke_angka(" 12.5 "), Decimal("12.5"))
        for buruk in ("Rp 1.000", "-", "1,5", True, dt.date(2026, 1, 1),
                      dt.datetime(2026, 1, 1)):
            with self.subTest(buruk=buruk), self.assertRaises(ValueError):
                el._ke_angka(buruk)

    def test_ke_teks(self):
        self.assertIsNone(el._ke_teks(None))
        self.assertIsNone(el._ke_teks("  "))
        self.assertEqual(el._ke_teks(123.0), "123")
        self.assertEqual(el._ke_teks(12.5), "12.5")
        self.assertEqual(el._ke_teks(dt.timedelta(days=2)), "2")
        self.assertEqual(el._ke_teks("CAD "), "CAD ")                  # not trimmed

    def test_sidik_isi_bukan_byte(self):
        a = el.baca_workbook(fx.workbook_finance("a1", 8), el.DATASETS)[0]
        b = el.baca_workbook(fx.workbook_finance("a1", 8, sheet_lain=False), el.DATASETS)[0]
        c = el.baca_workbook(fx.workbook_finance("a1", 8, koreksi=1), el.DATASETS)[0]
        self.assertEqual(el._sidik(a["REKAP"]), el._sidik(b["REKAP"]))
        self.assertNotEqual(el._sidik(a["REKAP"]), el._sidik(c["REKAP"]))


def _rusak(**ubahan):
    """Build an `ubah(wb)` that writes {sheet!cell: value} into the workbook."""
    def ubah(wb):
        for alamat, nilai in ubahan.items():
            sheet, sel = alamat.split("__")
            wb[sheet][sel] = nilai
    return ubah


class TestBacaWorkbookFinance(unittest.TestCase):
    def test_file_benar(self):
        hasil, masalah = el.baca_workbook(fx.workbook_finance("c1", 9), el.DATASETS)
        self.assertEqual(sorted(hasil), ["REKAP", "RINCIAN"])
        self.assertEqual(len(hasil["REKAP"]), 11)
        self.assertEqual(len(hasil["RINCIAN"]), 3)
        self.assertEqual([m["jenis"] for m in masalah], ["sheet_tak_dikenal"])
        assert_golden(self, "loader/finance_c1_09", {
            "baris": hasil, "masalah": masalah,
            "sidik": {k: el._sidik(v) for k, v in hasil.items()}})

    def test_kasus_galat(self):
        def ganti_nama(lama, baru):
            def ubah(wb):
                wb[lama].title = baru
            return ubah

        def judul(sheet, sel, teks):
            return _rusak(**{f"{sheet}__{sel}": teks})

        def gabung(*fs):
            def ubah(wb):
                for f in fs:
                    f(wb)
            return ubah

        def kosongkan(wb):
            del wb["RINCIAN"]
            wb.create_sheet("RINCIAN")

        kasus = {
            "teks_di_sel_angka": _rusak(REKAP__B3="Rp 1.000.000", REKAP__D4="-",
                                        REKAP__D5="-", RINCIAN__B2="1.234",
                                        RINCIAN__C3="1,5", RINCIAN__L4="12 345"),
            "tanggal_dan_bool_di_sel_angka": _rusak(REKAP__B2=dt.datetime(2026, 9, 1),
                                                    REKAP__C2=True),
            "rumus_tanpa_hasil": _rusak(REKAP__E2="=SUM(E3:E5)", RINCIAN__V2="=B2*1000"),
            "kolom_hilang_dan_salah_ketik": judul("RINCIAN", "F1", "TUNAI IFQQ"),
            "kolom_ganda": judul("REKAP", "F1", "DISETOR"),
            "kolom_huruf_kecil_tetap_cocok": gabung(judul("REKAP", "B1", "total_100 persen"),
                                                    judul("RINCIAN", "A1", " instansi ")),
            "sheet_hilang": ganti_nama("RINCIAN", "Rincian Sept"),
            "sheet_kosong": kosongkan,
            "nama_sheet_huruf_kecil": ganti_nama("REKAP", " rekap "),
        }
        keluaran = {}
        for nama, ubah in kasus.items():
            with self.subTest(nama=nama):
                hasil, masalah = el.baca_workbook(fx.workbook_finance("a1", 9, ubah=ubah),
                                                  el.DATASETS)
                keluaran[nama] = {"jumlah_baris": {k: len(v) for k, v in hasil.items()},
                                  "masalah": masalah}
        assert_golden(self, "loader/finance_kasus_galat", keluaran)

    def test_baris_kosong_panjang_menghentikan_baca(self):
        def ekor(wb):
            ws = wb["RINCIAN"]
            ws.cell(row=5 + el.BATAS_BARIS_KOSONG + 5, column=1, value="TERLALU JAUH")
        hasil, _ = el.baca_workbook(fx.workbook_finance("a1", 9, ubah=ekor), el.DATASETS)
        self.assertEqual([r["INSTANSI"] for r in hasil["RINCIAN"]], fx.INSTANSI)


class TestBacaWorkbookCapil(unittest.TestCase):
    def test_file_capil(self):
        hasil, masalah = el_capil.baca_workbook(fx.workbook_capil("a1", 9), KONTRAK_CAPIL)
        self.assertEqual(list(hasil), ["CAPIL"])
        baris = hasil["CAPIL"]
        self.assertEqual(baris[0]["No_"], "1")
        self.assertEqual(baris[0]["Aset_Hak_Milik_Tanah__m2_"], "120")
        self.assertIsNone(baris[0]["Usia_Lahir"])      # formula without cached value
        self.assertFalse(any(m["galat"] for m in masalah))
        assert_golden(self, "loader/capil_a1_09", {"baris": baris, "masalah": masalah})

    def test_sheet_capil_bernama(self):
        with mock.patch.object(el_capil, "CAPIL_SHEET", "data"):
            hasil, masalah = el_capil.baca_workbook(fx.workbook_capil("a1", 9), KONTRAK_CAPIL)
        self.assertEqual(len(hasil["CAPIL"]), len(fx.baris_capil("a1", 9)))
        with mock.patch.object(el_capil, "CAPIL_SHEET", "Lain"):
            hasil, masalah = el_capil.baca_workbook(fx.workbook_capil("a1", 9), KONTRAK_CAPIL)
        self.assertEqual(hasil, {})


class TestProcessSourceDitolak(unittest.TestCase):
    """Every rejection path stops before the database is touched (conn=None)."""

    def _jalan(self, modul, folder, isi):
        with FakeWebdav(isi).pasang(modul):
            return modul.process_source(None, folder)

    def test_kasus_tolak_finance(self):
        f = "/Kantor/A1/Finance"
        benar = fx.workbook_finance("a1", 9)
        kasus = {
            "folder_gagal": {},
            "folder_kosong": {f: {}},
            "unduh_gagal": {f: {"finance.xlsx": RuntimeError("423 Locked")}},
            "file_rusak": {f: {"finance.xlsx": b"bukan zip"}},
            "sheet_ganda_antar_file": {f: {"finance.xlsx": benar, "finance (1).xlsx": benar}},
            "isi_salah": {f: {"finance.xlsx": fx.workbook_finance(
                "a1", 9, ubah=_rusak(REKAP__D2="-", REKAP__D3="-"))}},
        }
        keluaran = {}
        for nama, isi in kasus.items():
            with self.subTest(nama=nama):
                hasil = self._jalan(el, f, isi)
                self.assertFalse(hasil["ok"])
                self.assertEqual(hasil["tabel"], [])
                keluaran[nama] = hasil
        assert_golden(self, "loader/process_source_ditolak", keluaran)

    def test_nama_kantor_tidak_valid(self):
        hasil = self._jalan(el, "/Kantor/A 1!/Finance", {})
        self.assertEqual([m["jenis"] for m in hasil["masalah"]], ["nama_kantor_tidak_valid"])

    def test_capil_file_hilang(self):
        hasil = self._jalan(el_capil, "/Kantor/A1",
                            {"/Kantor/A1": {"Data.xlsx.bak.xlsx": b"", "absen.xlsx": b""}})
        self.assertFalse(hasil["ok"])
        assert_golden(self, "loader/capil_file_hilang", hasil)

    def test_masalah_dipotong(self):
        def banyak(wb):
            ws = wb["RINCIAN"]
            for r in range(2, 120):
                ws.cell(row=r, column=1, value=f"X{r}")
                for c in range(2, 4):
                    ws.cell(row=r, column=c, value="-")
        hasil = self._jalan(el, "/Kantor/A1/Finance",
                            {"/Kantor/A1/Finance": {"f.xlsx": fx.workbook_finance("a1", 9, ubah=banyak)}})
        self.assertEqual(len(hasil["masalah"]), el.BATAS_MASALAH_PER_KANTOR + 1)
        self.assertEqual(hasil["masalah"][-1]["jenis"], "terpotong")


class TestRunOnce(unittest.TestCase):
    def test_db_tidak_bisa_dihubungi(self):
        with mock.patch.object(el.psycopg2, "connect", side_effect=el.psycopg2.OperationalError("down")):
            hasil = el.run_once(["/Kantor/A1/Finance"])
        self.assertEqual(hasil, {"ok": False, "dataset": "finance",
                                 "error": "gagal konek ke database: down", "kantor": []})

    def test_bentuk_hasil(self):
        conn = mock.MagicMock()
        with mock.patch.object(el.psycopg2, "connect", return_value=conn), \
                FakeWebdav({}).pasang(el):
            hasil = el.run_once()
        self.assertFalse(hasil["ok"])
        self.assertEqual(hasil["sheet_dibaca"], ["REKAP", "RINCIAN"])
        self.assertEqual([k["kantor"] for k in hasil["kantor"]], ["A1", "C1"])
        conn.close.assert_called_once()
        with mock.patch.object(el_capil.psycopg2, "connect", return_value=conn), \
                FakeWebdav({}).pasang(el_capil):
            self.assertEqual(el_capil.run_once()["sheet_dibaca"], [])


class TestWebdav(unittest.TestCase):
    PROPFIND = b"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:">
 <d:response><d:href>/remote.php/dav/files/tester/Kantor/A1/Finance/</d:href>
  <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/tester/Kantor/A1/Finance/finance%20sept.xlsx</d:href>
  <d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/tester/Kantor/A1/Finance/~%24finance.xlsx</d:href>
  <d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/tester/Kantor/A1/Finance/lama.xls</d:href>
  <d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>
 <d:response><d:href>/remote.php/dav/files/tester/Kantor/A1/Finance/arsip/</d:href>
  <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
</d:multistatus>"""

    def test_list_xlsx(self):
        resp = mock.Mock(content=self.PROPFIND)
        with mock.patch.object(el.SESSION, "request", return_value=resp) as req:
            self.assertEqual(el.list_xlsx("/Kantor/A1/Finance"), ["finance sept.xlsx"])
        self.assertEqual(req.call_args.args[0], "PROPFIND")

    def test_download_ulang_saat_locked(self):
        locked = mock.Mock(status_code=423)
        ok = mock.Mock(status_code=200, content=b"isi")
        with mock.patch.object(el.SESSION, "get", side_effect=[locked, ok]) as get, \
                mock.patch.object(el.time, "sleep"):
            self.assertEqual(el.download("/Kantor/A1/Finance", "f.xlsx"), b"isi")
        self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
