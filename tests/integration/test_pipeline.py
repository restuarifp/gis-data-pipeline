"""
End-to-end: office Excel files -> excel_loader -> Postgres raw tables -> dbt
(staging / marts / history) -> report queries -> filled report templates.

This is the guard for database rework: the raw table shapes, every dbt view's
columns and contents, and the numbers both reports pull out of them are
snapshotted in tests/golden/integration/. A refactor that keeps those golden
files unchanged kept the pipeline's behaviour.

Needs a THROWAWAY PostGIS database (it drops and recreates schemas `public`
and `analytics`) plus dbt on PATH. Run it through tests/run.sh, which starts
an isolated database container; it is skipped when TEST_DB_HOST is unset.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import helpers  # noqa: E402
import fixtures as fx  # noqa: E402
from helpers import assert_golden, dump_xlsx, load_script  # noqa: E402
from test_excel_loader import FakeWebdav, _rusak  # noqa: E402

TEST_DB_HOST = os.getenv("TEST_DB_HOST", "").strip()
WIB = ZoneInfo("Asia/Jakarta")
DB_TERLARANG = {"postgres-db", "postgres_db"}   # the real stack's hostnames

if TEST_DB_HOST:
    DB = {"host": TEST_DB_HOST, "port": int(os.getenv("TEST_DB_PORT", "5432")),
          "dbname": "capil_db",   # dbt sources.yml pins this database name
          "user": os.getenv("TEST_DB_USER", "admin"),
          "password": os.getenv("TEST_DB_PASSWORD", "password123")}
    _env_db = {"LOAD_DB_HOST": DB["host"], "LOAD_DB_PORT": str(DB["port"]),
               "LOAD_DB_USER": DB["user"], "LOAD_DB_PASSWORD": DB["password"],
               "REPORT_DB_HOST": DB["host"], "REPORT_DB_PORT": str(DB["port"]),
               "REPORT_DB_USER": DB["user"], "REPORT_DB_PASSWORD": DB["password"]}
    os.environ.update(_env_db)
    import psycopg2  # noqa: E402

    import report_finance as rf  # noqa: E402
    import report_summary as rs  # noqa: E402

    el = load_script("excel_loader", alias="excel_loader_it")
    el_capil = load_script("excel_loader", alias="excel_loader_capil_it",
                           env={"LOADER_DATASET": "capil", "CAPIL_SOURCE_PATHS": "A1, C1"})


def _wib(*a):
    return datetime(*a, tzinfo=WIB)


@unittest.skipUnless(TEST_DB_HOST, "TEST_DB_HOST not set — run tests/run.sh integration")
class TestPipeline(unittest.TestCase):
    hasil_muat: dict = {}

    # ── setup: build the warehouse from scratch ─────────────────────────────

    @classmethod
    def setUpClass(cls):
        if TEST_DB_HOST in DB_TERLARANG and os.getenv("TEST_DB_I_KNOW_ITS_THROWAWAY") != "1":
            raise RuntimeError(f"refusing to wipe {TEST_DB_HOST}: looks like the real stack")
        for f in helpers.HISTORY_DIR.glob("*.json"):
            f.unlink()
        cls.conn = psycopg2.connect(**DB)
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS analytics CASCADE")
            cur.execute("DROP SCHEMA IF EXISTS public CASCADE")
            cur.execute("CREATE SCHEMA public")
            # Existing offices' capil tables (made by Airbyte in production).
            # raw_c1 is missing on purpose: the loader must create it LIKE another one.
            for k in fx.KANTOR_CAPIL:
                if k != "c1":
                    cur.execute(fx.ddl_capil(f"raw_{k}"))
            # Generation 0 = opening CAD balance, epoch timestamp (never a pull).
            for kantor, saldo in (("a1", 1_000_000), ("c1", 62_245_000)):
                tabel = f"raw_finance_rekap_{kantor}"
                el._pastikan_tabel(cur, tabel, el.KONTRAK_FINANCE["REKAP"])
                cur.execute(f"""INSERT INTO public.{tabel} (_airbyte_raw_id, _airbyte_extracted_at,
                                _airbyte_meta, _airbyte_generation_id, "JENIS", "PEMBULATAN_SETOR")
                                VALUES ('saldo-awal-{kantor}', TIMESTAMPTZ '1970-01-01 00:00:00+00',
                                        '{{}}', 0, 'CAD ', %s)""", (saldo,))
        cls._jalankan_tarikan()
        cls._dbt_run()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    @classmethod
    def _muat(cls, label, modul, folder, berkas, waktu):
        """One loader run for one office; then pin the pull's timestamp to `waktu`."""
        conn = psycopg2.connect(**DB)
        try:
            # The loader's clock decides the report month (one pull per month).
            with FakeWebdav({folder: berkas}).pasang(modul), \
                    mock.patch.object(modul, "_sekarang", lambda: waktu):
                hasil = modul.process_source(conn, folder)
        finally:
            conn.close()
        with cls.conn.cursor() as cur:
            for t in hasil["tabel"]:
                if t["status"] == "dimuat":
                    cur.execute(f"UPDATE public.{t['tabel']} SET _airbyte_extracted_at = %s "
                                "WHERE _airbyte_generation_id = %s", (waktu, t["tarikan"]))
        cls.hasil_muat[label] = hasil
        return hasil

    @classmethod
    def _generasi(cls):
        with cls.conn.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' ORDER BY 1")
            hasil = {}
            for (t,) in cur.fetchall():
                cur.execute(f'SELECT _airbyte_generation_id, COUNT(*) FROM public."{t}" '
                            "GROUP BY 1 ORDER BY 1")
                hasil[t] = cur.fetchall()
            return hasil

    @classmethod
    def _jalankan_tarikan(cls):
        fin = lambda k: f"/Kantor/{k}/Finance"   # noqa: E731
        cap = lambda k: f"/Kantor/{k}"           # noqa: E731
        m = cls._muat

        # Pull for July, early August. Re-loading the same file within the same
        # month is a no-op (checked BEFORE the timestamp is moved to the past).
        for k in ("A1", "C1"):
            conn = psycopg2.connect(**DB)
            try:
                with FakeWebdav({fin(k): {"finance.xlsx": fx.workbook_finance(k, 7)}}).pasang(el):
                    pertama = el.process_source(conn, fin(k))
                    cls.hasil_muat[f"01_{k}_finance_juli"] = pertama
                    cls.hasil_muat[f"01_{k}_finance_juli_ulang"] = el.process_source(conn, fin(k))
            finally:
                conn.close()
            with cls.conn.cursor() as cur:
                for t in pertama["tabel"]:
                    cur.execute(f"UPDATE public.{t['tabel']} SET _airbyte_extracted_at = %s "
                                "WHERE _airbyte_generation_id = %s",
                                (_wib(2026, 8, 3, 10), t["tarikan"]))
            m(f"01_{k}_capil_juli", el_capil, cap(k),
              {"data.xlsx": fx.workbook_capil(k, 7), "absen.xlsx": b"x"}, _wib(2026, 8, 3, 10, 5))

        # August pulls, then a corrected C1 finance file in early September
        # (before the 25th, so it still belongs to August).
        for k in ("A1", "C1"):
            m(f"02_{k}_finance_agustus", el, fin(k),
              {"finance.xlsx": fx.workbook_finance(k, 8)}, _wib(2026, 8, 29, 8))
            m(f"02_{k}_capil_agustus", el_capil, cap(k),
              {"data.xlsx": fx.workbook_capil(k, 8)}, _wib(2026, 8, 29, 8, 5))
        m("03_C1_finance_agustus_koreksi", el, fin("C1"),
          {"finance.xlsx": fx.workbook_finance("C1", 8, koreksi=1)}, _wib(2026, 9, 4, 19, 48))

        # A broken A1 file is rejected and changes nothing.
        cls.generasi_sebelum_tolak = cls._generasi()
        m("04_A1_finance_ditolak", el, fin("A1"),
          {"finance.xlsx": fx.workbook_finance("A1", 9, ubah=_rusak(REKAP__D2="-", RINCIAN__C3="1,5"))},
          _wib(2026, 9, 12))
        # A DB failure on the second table rolls back the first one too.
        asli = el._muat_dataset
        panggilan = []

        def gagal_kedua(cur, *a, **k):
            panggilan.append(a[0])
            if len(panggilan) == 2:
                raise psycopg2.OperationalError("koneksi putus (disimulasikan)")
            return asli(cur, *a, **k)
        with mock.patch.object(el, "_muat_dataset", gagal_kedua):
            m("04_A1_finance_gagal_simpan", el, fin("A1"),
              {"finance.xlsx": fx.workbook_finance("A1", 9)}, _wib(2026, 9, 12))
        cls.generasi_sesudah_tolak = cls._generasi()

        # September: A1 + new office B2 (tables created on first load). No C1 finance pull.
        m("05_A1_finance_september", el, fin("A1"),
          {"finance.xlsx": fx.workbook_finance("A1", 9)}, _wib(2026, 9, 29, 15))
        m("05_B2_finance_september", el, fin("B2"),
          {"finance.xlsx": fx.workbook_finance("B2", 9)}, _wib(2026, 9, 29, 15, 1))
        m("05_A1_capil_september", el_capil, cap("A1"),
          {"data.xlsx": fx.workbook_capil("A1", 9)}, _wib(2026, 9, 29, 15, 5))
        # Airbyte still writing into B2 after the loader took over -> flagged.
        # Its generation id (-1) is below the loader's, as in production — a stale
        # Airbyte pull must never become the snapshot, nor be deleted as a
        # replaced pull (the loader only replaces generations > 0).
        with cls.conn.cursor() as cur:
            cur.execute("""INSERT INTO public.raw_finance_rekap_b2 (_airbyte_raw_id,
                           _airbyte_extracted_at, _airbyte_meta, _airbyte_generation_id, "JENIS",
                           "TOTAL_100_PERSEN") VALUES ('airbyte-1', %s, '{}', -1, 'NOMINAL IFQ', 5)""",
                        (_wib(2026, 9, 30, 1),))
        m("06_B2_finance_airbyte_aktif", el, fin("B2"),
          {"finance.xlsx": fx.workbook_finance("B2", 9)}, _wib(2026, 9, 30, 10))
        m("06_C1_capil_september", el_capil, cap("C1"),
          {"data.xlsx": fx.workbook_capil("C1", 9)}, _wib(2026, 10, 2, 9))

    @classmethod
    def _dbt_run(cls):
        dbt = shutil.which("dbt")
        if not dbt:
            raise RuntimeError("dbt not on PATH — run through tests/run.sh (Dockerfile.test)")
        proyek = helpers.ROOT / "dbt"
        sementara = Path(tempfile.mkdtemp(prefix="gdp-dbt-"))
        env = {**os.environ, "DBT_POSTGRES_HOST": DB["host"], "DBT_POSTGRES_USER": DB["user"],
               "DBT_POSTGRES_PW": DB["password"], "DBT_POSTGRES_DB": DB["dbname"],
               "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
        umum = ["--profiles-dir", ".", "--target-path", str(sementara / "target"),
                "--log-path", str(sementara / "logs")]
        langkah = []
        if not (proyek / "dbt_packages" / "dbt_utils").is_dir():
            langkah.append([dbt, "deps", *umum])
        langkah.append([dbt, "run", *umum])
        for argv in langkah:
            p = subprocess.run(argv, cwd=proyek, env=env, capture_output=True, text=True)
            if p.returncode != 0:
                raise RuntimeError(f"{' '.join(argv[:2])} failed:\n{p.stdout[-4000:]}{p.stderr[-2000:]}")

    # ── helpers ─────────────────────────────────────────────────────────────

    def _query(self, sql, params=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            kolom = [d[0] for d in cur.description]
            return [dict(zip(kolom, r)) for r in cur.fetchall()]

    def _isi_view(self, view, urut):
        return self._query(f'SELECT * FROM analytics."{view}" ORDER BY {urut}')

    # ── loader ──────────────────────────────────────────────────────────────

    def test_hasil_loader(self):
        h = self.hasil_muat
        self.assertEqual(h["01_A1_finance_juli"]["tabel"][0]["status"], "dimuat")
        self.assertEqual([t["status"] for t in h["01_A1_finance_juli_ulang"]["tabel"]],
                         ["tidak berubah", "tidak berubah"])
        self.assertFalse(h["04_A1_finance_ditolak"]["ok"])
        self.assertEqual(h["04_A1_finance_gagal_simpan"]["masalah"][-1]["jenis"], "gagal_simpan")
        self.assertTrue(h["06_B2_finance_airbyte_aktif"]["tabel"][0].get("airbyte_aktif"))
        assert_golden(self, "integration/loader_results", h)

    def test_koreksi_sebelum_tutup_menggantikan_tarikan(self):
        # C1 finance fixed on 4 Sep (< 25 Sep) replaces the 29 Aug pull of August.
        awal = self.hasil_muat["02_C1_finance_agustus"]["tabel"]
        koreksi = self.hasil_muat["03_C1_finance_agustus_koreksi"]["tabel"]
        for a, k in zip(awal, koreksi):
            self.assertEqual(k["status"], "dimuat")
            self.assertEqual(k["menggantikan"], [a["tarikan"]])
            self.assertGreater(k["tarikan"], a["tarikan"])
            sisa = self._query(f'SELECT COUNT(*) AS n FROM public."{a["tabel"]}" '
                               "WHERE _airbyte_generation_id = %s", (a["tarikan"],))
            self.assertEqual(sisa[0]["n"], 0)

    def test_satu_tarikan_per_kantor_per_bulan_laporan(self):
        tabel = [r["table_name"] for r in self._query(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_name ~ '^raw_'")]
        self.assertTrue(tabel)
        for t in tabel:
            ganda = self._query(f"""
                SELECT bulan, COUNT(*) AS n FROM (
                  SELECT date_trunc('month', (MIN(_airbyte_extracted_at) AT TIME ZONE 'Asia/Jakarta')
                                             - INTERVAL '24 day') AS bulan
                  FROM public."{t}"
                  WHERE _airbyte_meta->>'loader' = 'excel-loader'
                  GROUP BY _airbyte_generation_id) g
                GROUP BY 1 HAVING COUNT(*) > 1""")
            self.assertEqual(ganda, [], t)

    def test_tolak_dan_gagal_tidak_mengubah_apa_pun(self):
        self.assertEqual(self.generasi_sebelum_tolak, self.generasi_sesudah_tolak)

    def test_raw_tables(self):
        isi = {}
        for t, gen in self._generasi().items():
            rows = self._query(f"""
                SELECT _airbyte_generation_id AS gen, MIN(_airbyte_extracted_at) AS ditarik,
                       COUNT(*) AS baris,
                       array_agg(DISTINCT _airbyte_meta->>'loader') AS loader,
                       array_agg(DISTINCT _airbyte_meta->>'source_file') AS file,
                       array_agg(DISTINCT _airbyte_meta->>'sha256') AS sha256
                  FROM public."{t}" GROUP BY 1 ORDER BY 1""")
            isi[t] = rows
        assert_golden(self, "integration/raw_pulls", isi)
        # Full content of the finance raw tables (what the reports aggregate).
        finance = {}
        for t in isi:
            if t.startswith("raw_finance_"):
                kolom = [k for k in self._kolom("public", t) if not k[0].startswith("_airbyte_")]
                daftar = ", ".join(f'"{k}"' for k, _ in kolom)
                finance[t] = self._query(f'SELECT _airbyte_generation_id AS gen, {daftar} '
                                         f'FROM public."{t}" ORDER BY 1, {daftar}')
        assert_golden(self, "integration/raw_finance_rows", finance)

    def test_capil_tabel_baru_meniru_acuan(self):
        self.assertEqual(self._kolom("public", "raw_c1"), self._kolom("public", "raw_a1"))
        self.assertEqual([k for k, _ in self._kolom("public", "raw_a1")
                          if not k.startswith("_airbyte_")], fx.KOLOM_CAPIL)

    # ── database structure ──────────────────────────────────────────────────

    def _kolom(self, schema, tabel):
        with self.conn.cursor() as cur:
            cur.execute("""SELECT column_name, data_type FROM information_schema.columns
                            WHERE table_schema = %s AND table_name = %s
                            ORDER BY ordinal_position""", (schema, tabel))
            return cur.fetchall()

    def test_skema(self):
        skema = {}
        for schema in ("public", "analytics"):
            for r in self._query("""SELECT table_name, table_type FROM information_schema.tables
                                     WHERE table_schema = %s ORDER BY 1""", (schema,)):
                if schema == "public" and r["table_name"] not in ("raw_a1", "raw_c1") \
                        and not r["table_name"].startswith("raw_finance_"):
                    continue          # the other 12 capil tables are fixture copies of raw_a1
                skema[f"{schema}.{r['table_name']}"] = {
                    "type": r["table_type"],
                    "columns": [f"{k} {t}" for k, t in self._kolom(schema, r["table_name"])]}
        assert_golden(self, "integration/schema", skema)

    # ── dbt views ───────────────────────────────────────────────────────────

    def test_views_staging_dan_mart(self):
        isi = {
            "mart_finance_rekap": self._isi_view("mart_finance_rekap", "kantor_id, jenis"),
            "mart_finance_rincian": self._isi_view("mart_finance_rincian", "kantor_id, instansi"),
            "mart_capil": self._isi_view("mart_capil", 'kantor_id, "Th_Lahir"'),
        }
        assert_golden(self, "integration/views_mart", isi)

        # Staging shows only the latest pull: C1 = the corrected August file.
        c1 = {r["jenis"]: r for r in isi["mart_finance_rekap"] if r["kantor_id"] == "C1"}
        harap = fx.nilai_finance("C1", 8, koreksi=1)["REKAP"][4][1]   # NOMINAL IFQ total
        self.assertEqual(float(c1["NOMINAL IFQ"]["total_100_persen"]), harap)
        # wajib_ifq = latest capil rows per instansi with Status_Tabungan 'Paham'.
        paham = sum(1 for r in fx.baris_capil("A1", 9)
                    if r["LMG"] == "INST-A" and r["Status_Tabungan"] == "Paham")
        a1 = {r["instansi"]: r for r in isi["mart_finance_rincian"] if r["kantor_id"] == "A1"}
        self.assertEqual(int(a1["INST-A"]["wajib_ifq"]), paham)
        # Offices that never loaded finance yield no rows (empty branch, same columns).
        self.assertEqual({r["kantor_id"] for r in isi["mart_finance_rekap"]}, {"A1", "B2", "C1"})

    def test_views_history(self):
        isi = {
            "hist_capil": self._isi_view("hist_capil", 'kantor_id, tarikan_id, "LMG", "JK", "K"'),
            "hist_finance_rekap": self._isi_view("hist_finance_rekap",
                                                 "kantor_id, tarikan_id, jenis, total_100_persen"),
            "hist_finance_rincian": self._isi_view("hist_finance_rincian",
                                                   "kantor_id, tarikan_id, instansi"),
        }
        self.assertFalse(any(r["tarikan_id"] == 0 for r in isi["hist_finance_rekap"]),
                         "generation 0 (opening balance) must not appear as a pull")
        assert_golden(self, "integration/views_history", isi)

    # ── reports ─────────────────────────────────────────────────────────────

    def test_query_rekap_bulanan(self):
        data = {f"2026-{b:02d}": rs.ambil_data(b, 2026) for b in (7, 8, 9)}
        # August = last pull before 25 Sep: C1's correction of 4 Sep.
        self.assertEqual(data["2026-08"]["C1"]["ditarik_finance"], datetime(2026, 9, 4, 19, 48))
        # September: C1 has no new finance pull -> reuses August's (noted in catatan).
        catatan = rs._catatan_tarikan(data["2026-09"], 9, 2026)
        self.assertTrue(any("C1 finance 2026-09-04" in c for c in catatan), catatan)
        assert_golden(self, "integration/query_rekap_bulanan", data)

    def test_query_laporan_keuangan(self):
        saldo = rf.ambil_saldo_awal()
        self.assertEqual(saldo, {"A1": 1_000_000.0, "C1": 62_245_000.0})
        data = rf.ambil_data(9, 2026)
        per_bulan = rf.susun_per_bulan(data, ["A1", "B2", "C1"], 2026, saldo)
        assert_golden(self, "integration/query_laporan_keuangan",
                      {"saldo_awal": saldo, "ambil_data": data, "susun_per_bulan": per_bulan})

    def test_konsolidasi_cad_di_database(self):
        ck = rf.ck
        dasar = rf.akumulasi_per_kantor(9, 2026)
        self.assertEqual(rf.ambil_konsolidasi(), {})          # belum ada tabel = tanpa revisi
        baris = ck.ajukan("A1", 8, 2026, *ck.validasi("A1", 8, 2026, "5000000", "konversi")[3:],
                          oleh="@op", oleh_id=42, nilai_sebelum=dasar["A1"]["akumulasi"])
        try:
            self.assertEqual(rf.ambil_konsolidasi(), {"A1": {(2026, 8): 5_000_000.0}})
            sesudah = rf.akumulasi_per_kantor(9, 2026)
            pemb_sep = sesudah["A1"]["pemb_cad"]
            self.assertEqual(sesudah["A1"]["akumulasi"], 5_000_000 + pemb_sep)
            self.assertEqual(sesudah["C1"], dasar["C1"])
            self.assertTrue(rf.akumulasi_per_kantor(8, 2026)["A1"]["dikonsolidasi"])
            # The finished report shows it and notes it.
            _, _, catatan = rf.bangun_laporan(9, 2026)
            self.assertTrue(any("A1 dikonsolidasi per 2026-08" in c for c in catatan), catatan)
            riw = ck.riwayat()
            self.assertEqual((riw[0]["id"], riw[0]["berlaku"], riw[0]["nilai_sebelum"]),
                             (baris["id"], True, dasar["A1"]["akumulasi"]))
        finally:
            ck.batalkan(baris["id"], "@op", "tes selesai")
        self.assertEqual(rf.ambil_konsolidasi(), {})
        self.assertEqual(rf.akumulasi_per_kantor(9, 2026), dasar)
        self.assertIsNotNone(ck.riwayat()[0]["dibatalkan_pada"])   # audit row kept
        with self.assertRaises(ValueError):
            ck.batalkan(baris["id"], "@op")

    def test_laporan_xlsx(self):
        keluaran = {}
        for b in (8, 9):
            isi, nama, catatan = rs.bangun_laporan(b, 2026)
            keluaran[nama] = {"xlsx": dump_xlsx(isi), "catatan": catatan}
        isi, nama, catatan = rf.bangun_laporan(9, 2026)
        keluaran[nama] = {"xlsx": dump_xlsx(isi), "catatan": catatan}
        assert_golden(self, "integration/laporan_xlsx", keluaran)


if __name__ == "__main__":
    unittest.main()
