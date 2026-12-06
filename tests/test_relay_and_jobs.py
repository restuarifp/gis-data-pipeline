"""
notif_relay.py (Telegram bot routing, recap dedupe, Mini App auth),
job_control.py (single-flight control server) and dbt_control.py (whitelist).

Telegram and the control servers are replaced by recorders; nothing leaves
the process.
"""

import contextlib
import hashlib
import hmac
import json
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import helpers  # noqa: F401
from helpers import FrozenDatetime, assert_golden

import dbt_control
import job_control
import notif_relay as nr
import rekap_masalah


class Perekam:
    """Captures send_telegram() calls and POSTs to the control servers."""

    def __init__(self, kode_run=202):
        self.pesan, self.post = [], []
        self.kode_run = kode_run

    def send(self, text, chat_id=None, reply_to=None, reply_markup=None):
        self.pesan.append({"chat": chat_id, "reply_to": reply_to, "text": text,
                           **({"markup": reply_markup} if reply_markup else {})})

    def requests_post(self, url, json=None, timeout=None):
        self.post.append({"url": url, "json": json})
        kode = self.kode_run
        body = {"started": True} if kode == 202 else {"error": "path 'X' keluar dari HOME"}
        return mock.Mock(status_code=kode, json=lambda: body, text="")

    def aktif(self):
        tumpuk = contextlib.ExitStack()
        tumpuk.enter_context(mock.patch.object(nr, "send_telegram", self.send))
        tumpuk.enter_context(mock.patch.object(nr.requests, "post", self.requests_post))
        tumpuk.enter_context(mock.patch.object(nr, "anggota_grup",
                                               lambda uid: str(uid) == "77"))
        return tumpuk

    def pasang(self, tc):
        tc.enterContext(self.aktif())
        return self


def pesan(teks, chat_id=-1001, user_id=5, tipe="supergroup", mid=10):
    return {"message_id": mid, "text": teks, "chat": {"id": chat_id, "type": tipe},
            "from": {"id": user_id}}


class TestPerintahBot(unittest.TestCase):
    def setUp(self):
        nr._pelanggan.clear()

    def test_routing_perintah(self):
        kasus = {
            "sync_tanpa_argumen": pesan("/sync"),
            "sync_keuangan_sebagian": pesan("/sync keuangan a1, B2/Finance"),
            "sync_capil": pesan("/sync@WiwahaBot capil c3"),
            "load_lama": pesan("/load A1"),
            "split_lama": pesan("/split"),
            "sync_data_salah": pesan("/sync absen"),
            "dbt_select": pesan("/dbt mart_capil+"),
            "tak_dikenal": pesan("/hapus"),
            "dm_operator": pesan("/sync keuangan A1", chat_id=42, user_id=42, tipe="private"),
            "dm_anggota_grup_app": pesan("/app", chat_id=77, user_id=77, tipe="private"),
            "dm_anggota_grup_sync_ditolak": pesan("/sync keuangan", chat_id=77, user_id=77,
                                                  tipe="private"),
            "orang_asing": pesan("/sync keuangan", chat_id=999, user_id=999, tipe="private"),
            "grup_lain": pesan("/status", chat_id=-555),
            "bukan_perintah": pesan("halo"),
        }
        keluaran = {}
        for nama, m in kasus.items():
            with self.subTest(nama=nama):
                rek = Perekam()
                with rek.aktif():
                    nr.handle_command(m)
                keluaran[nama] = {"telegram": rek.pesan, "control_post": rek.post}
        self.assertEqual(nr._pelanggan, {"load": {42}})   # only the DM run subscribes
        assert_golden(self, "relay/perintah", keluaran)

    def test_job_ditolak_dan_sibuk(self):
        for kode in (400, 409):
            with self.subTest(kode=kode):
                rek = Perekam(kode_run=kode)
                with rek.aktif():
                    nr.handle_command(pesan("/sync keuangan ../X"))
                self.assertIn("ditolak (400)" if kode == 400 else "masih berjalan",
                              rek.pesan[-1]["text"])

    def test_parse_bulan(self):
        self.assertEqual(nr._parse_bulan(["9-2026"]), (9, 2026))
        self.assertEqual(nr._parse_bulan(["09/2026"]), (9, 2026))
        self.assertEqual(nr._parse_bulan(["9", "2026"]), (9, 2026))
        for buruk in (["13-2026"], ["9"], ["sept", "2026"], ["9-1999"]):
            with self.subTest(buruk=buruk), self.assertRaises(ValueError):
                nr._parse_bulan(buruk)


class TestRekapSelesai(unittest.TestCase):
    """watch_jobs() -> _lapor_selesai(): one recap per run, deduped for schedules."""

    def setUp(self):
        self.rek = Perekam().pasang(self)
        p = mock.patch.object(rekap_masalah, "datetime", FrozenDatetime)
        p.start()
        self.addCleanup(p.stop)
        nr._pelanggan.clear()
        for v in nr._rekap_terakhir.values():
            v.update(sidik="", waktu=0.0)

    @staticmethod
    def _status(trigger, masalah=False, dimuat=False):
        tabel = [{"tabel": "raw_finance_rekap_a1", "baris": 3,
                  "status": "dimuat" if dimuat else "tidak berubah", "tarikan": 2}]
        m = [{"jenis": "bukan_angka", "galat": True, "file": "f.xlsx", "sheet": "REKAP",
              "sel": "D2", "kolom": "DISETOR", "nilai": "-"}] if masalah else []
        return {"last_trigger": trigger, "duration_s": 3.2, "last_ok": not masalah,
                "last_result": {"ok": not masalah, "dataset": "finance", "kantor": [
                    {"kantor": "A1", "ok": not masalah, "tabel": [] if masalah else tabel,
                     "masalah": m}]}}

    def test_jadwal_dedupe_dan_pengingat(self):
        def mundur():
            # Unresolved problems come back as a reminder once REKAP_ULANG_JAM has passed.
            nr._rekap_terakhir["load"]["waktu"] = time.time() - nr.REKAP_ULANG_JAM * 3600 - 1

        jalan = [
            ("1_jadwal_bersih_tanpa_data_baru", self._status("jadwal"), None),
            ("2_jadwal_muncul_masalah", self._status("jadwal", masalah=True), None),
            ("3_jadwal_masalah_sama", self._status("jadwal", masalah=True), None),
            ("4_jadwal_masalah_sama_setelah_jeda", self._status("jadwal", masalah=True), mundur),
            ("5_manual_masalah_sama", self._status("manual", masalah=True), None),
            ("6_jadwal_diperbaiki_dimuat", self._status("jadwal", dimuat=True), None),
            ("7_jadwal_bersih_tanpa_data_baru", self._status("jadwal"), None),
        ]
        terkirim = {}
        for nama, st, sebelum_jalan in jalan:
            if sebelum_jalan:
                sebelum_jalan()
            sebelum = len(self.rek.pesan)
            nr._lapor_selesai("load", st)
            terkirim[nama] = [p["text"] for p in self.rek.pesan[sebelum:]]
        self.assertEqual({k for k, v in terkirim.items() if not v},
                         {"1_jadwal_bersih_tanpa_data_baru", "3_jadwal_masalah_sama",
                          "7_jadwal_bersih_tanpa_data_baru"})
        self.assertIn("Pengingat", terkirim["4_jadwal_masalah_sama_setelah_jeda"][0])
        self.assertNotIn("Pengingat", terkirim["5_manual_masalah_sama"][0])
        assert_golden(self, "relay/rekap_selesai", terkirim)

    def test_dm_ikut_menerima_sekali(self):
        nr.langgan_hasil("load", 42)
        nr.langgan_hasil("load", -1001)          # the group itself is never a subscriber
        nr._lapor_selesai("load", self._status("manual", dimuat=True))
        self.assertEqual([p["chat"] for p in self.rek.pesan], [None, 42])
        nr._lapor_selesai("load", self._status("manual", dimuat=True))
        self.assertEqual([p["chat"] for p in self.rek.pesan[2:]], [None])

    def test_dbt_gagal_menyertakan_log(self):
        with mock.patch.object(nr.requests, "get",
                               return_value=mock.Mock(text="baris 1\n<ERROR> relasi hilang")):
            nr._lapor_selesai("dbt", {"last_ok": False, "duration_s": 61,
                                      "last_params": {"select": "mart_capil"}})
        teks = self.rek.pesan[-1]["text"]
        self.assertIn("GAGAL", teks)
        self.assertIn("&lt;ERROR&gt;", teks)
        self.assertIn("<blockquote expandable>", teks)


class TestMiniAppAuth(unittest.TestCase):
    @staticmethod
    def _init_data(user_id=42, umur=0, token=None, **lain):
        data = {"auth_date": str(int(time.time() - umur)),
                "user": json.dumps({"id": user_id, "username": "op"}),
                "query_id": "q1", "signature": "sig", **lain}
        cek = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        rahasia = hmac.new(b"WebAppData", (token or nr.TELEGRAM_BOT_TOKEN).encode(),
                           hashlib.sha256).digest()
        data["hash"] = hmac.new(rahasia, cek.encode(), hashlib.sha256).hexdigest()
        return urllib.parse.urlencode(data)

    def test_sah(self):
        self.assertEqual(nr.verifikasi_init_data(self._init_data())["id"], 42)

    def test_ditolak(self):
        kasus = {
            "kosong": "",
            "tanpa_hash": "auth_date=1&user=%7B%7D",
            "token_lain": self._init_data(token="999:LAIN"),
            "kedaluwarsa": self._init_data(umur=nr.MINI_APP_MAX_AGE + 60),
            "diubah": self._init_data().replace("op", "admin"),
        }
        for nama, raw in kasus.items():
            with self.subTest(nama=nama), self.assertRaises(nr.WebAppError):
                nr.verifikasi_init_data(raw)

    def test_api_run_meneruskan_tanpa_validasi(self):
        rek = Perekam().pasang(self)
        with mock.patch.object(nr.threading, "Thread"):
            nr.api_run({"job": "split", "sources": ["../luar"]}, {"id": 42})
        self.assertEqual(rek.post, [{"url": "http://excel-loader:8080/run",
                                     "json": {"sources": ["../luar"]}}])
        with self.assertRaises(nr.WebAppError):
            nr.api_run({"job": "rm"}, {"id": 42})


class TestApiKonsolidasiCad(unittest.TestCase):
    def setUp(self):
        self.rek = Perekam().pasang(self)
        self.disimpan = []
        akumulasi = {"A1": {"akumulasi": 1_500_000.0, "pemb_cad": 25_000.0,
                            "ditarik_finance": None, "dikonsolidasi": False}}
        for obj, nama, fungsi in (
            (nr.report_finance, "akumulasi_per_kantor", lambda b, t: akumulasi),
            (nr.cad_konsolidasi, "ajukan",
             lambda *a, **k: self.disimpan.append((a, k)) or {"id": 7, **k}),
            (nr.cad_konsolidasi, "riwayat", lambda batas=50: []),
        ):
            p = mock.patch.object(obj, nama, side_effect=fungsi)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(nr.threading, "Thread")
        self.thread = p.start()
        self.addCleanup(p.stop)

    def test_ajukan_menyimpan_dan_mengumumkan(self):
        hasil = nr.api_cad_ajukan({"kantor": "a1", "bulan": 10, "tahun": 2026,
                                   "nilai": "2000000", "alasan": "konversi saldo lama"},
                                  {"id": 42, "username": "op"})
        self.assertTrue(hasil["ok"])
        (args, kw), = self.disimpan
        self.assertEqual(args[:3], ("A1", 10, 2026))
        self.assertEqual(str(args[3]), "2000000.00")
        self.assertEqual(kw["nilai_sebelum"], 1_500_000.0)
        self.assertEqual(kw["oleh"], "@op")
        teks = self.thread.call_args.kwargs["args"][0]
        self.assertIn("Rp 1.500.000 → <b>Rp 2.000.000</b>", teks)
        self.assertIn("konversi saldo lama", teks)

    def test_ajukan_ditolak(self):
        for body in ({"kantor": "Z9", "bulan": 10, "tahun": 2026, "nilai": "1", "alasan": "tanpa data"},
                     {"kantor": "A1", "bulan": 10, "tahun": 2026, "nilai": "x", "alasan": "salah"},
                     {"kantor": "A1", "bulan": 10, "tahun": 2026, "nilai": "1", "alasan": ""}):
            with self.subTest(body=body), self.assertRaises(nr.WebAppError) as e:
                nr.api_cad_ajukan(body, {"id": 42})
            self.assertEqual(e.exception.kode, 400)
        self.assertEqual(self.disimpan, [])

    def test_rute_post_saja(self):
        h = nr.RelayHandler.__new__(nr.RelayHandler)
        h.headers = {"X-Telegram-Init-Data": "x"}
        with mock.patch.object(nr, "otorisasi_webapp", return_value={"id": 42}):
            kode, _ = h._api_mini_app("/api/cad/ajukan", {}, {}, "GET")
            self.assertEqual(kode, 404)
            kode, isi = h._api_mini_app("/api/cad", {"bulan": ["10"], "tahun": ["2026"]}, {}, "GET")
            self.assertEqual((kode, isi["kantor"][0]["kantor"]), (200, "A1"))

    def test_rupiah(self):
        self.assertEqual(nr.rupiah(67_820_000), "Rp 67.820.000")
        self.assertEqual(nr.rupiah(1234.5), "Rp 1.234,50")
        self.assertEqual(nr.rupiah(-5), "Rp -5")


class TestJobControl(unittest.TestCase):
    def _server(self, fn, validate=None, jadwal=None):
        runner = job_control.JobRunner("load", fn, {"fitur": "load-db"})
        if jadwal:
            runner.pasang_jadwal(*jadwal)
        server = ThreadingHTTPServer(("127.0.0.1", 0), job_control._make_handler(runner, validate))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return runner, f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def _http(url, body=None):
        req = urllib.request.Request(url, data=None if body is None else body.encode(),
                                     method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_single_flight_dan_status(self):
        lepas = threading.Event()

        def job(params):
            job_control.log.info("memuat %s", params)
            lepas.wait(5)
            return {"ok": True, "kantor": [{"kantor": "A1"}]}

        runner, url = self._server(job, validate=lambda p: {"sources": p.get("sources", [])})
        kode, _ = self._http(f"{url}/run", '{"sources": ["A1"]}')
        self.assertEqual(kode, 202)
        kode, body = self._http(f"{url}/run", "{}")
        self.assertEqual(kode, 409)
        self.assertTrue(json.loads(body)["running"])
        self.assertFalse(runner.run_now({}))       # the scheduled run is refused too
        lepas.set()
        for _ in range(50):
            if not runner.status()["running"]:
                break
            time.sleep(0.05)
        st = json.loads(self._http(f"{url}/status")[1])
        self.assertEqual((st["last_ok"], st["last_trigger"], st["last_params"]),
                         (True, "manual", {"sources": ["A1"]}))
        self.assertEqual(st["last_result"]["kantor"], [{"kantor": "A1"}])
        self.assertEqual(st["info"], {"fitur": "load-db"})
        self.assertIn("memuat", self._http(f"{url}/logs")[1])

    def test_validasi_dan_body_salah(self):
        def tolak(p):
            raise ValueError("path keluar")
        _, url = self._server(lambda p: True, validate=tolak)
        self.assertEqual(self._http(f"{url}/run", "{}"), (400, '{"error": "path keluar"}'))
        self.assertEqual(self._http(f"{url}/run", "[1]")[0], 400)
        self.assertEqual(self._http(f"{url}/run", "{bukan json")[0], 400)
        self.assertEqual(self._http(f"{url}/lain", "{}")[0], 404)
        self.assertEqual(self._http(f"{url}/schedule", '{"enabled": true}')[0], 404)

    def test_jadwal(self):
        runner, url = self._server(lambda p: True, jadwal=(60, False))
        self.assertFalse(runner.jadwal_jatuh_tempo())
        kode, body = self._http(f"{url}/schedule", '{"enabled": true}')
        self.assertEqual(kode, 200)
        self.assertTrue(json.loads(body)["schedule"]["aktif"])
        self.assertFalse(runner.jadwal_jatuh_tempo())     # first run one interval later
        self.assertEqual(self._http(f"{url}/schedule", '{"enabled": "ya"}')[0], 400)

    def test_job_exception_tidak_mematikan_server(self):
        def meledak(p):
            raise RuntimeError("boom")
        runner = job_control.JobRunner("dbt", meledak)
        self.assertTrue(runner.run_now({}, trigger="jadwal"))
        self.assertFalse(runner.status()["last_ok"])
        self.assertTrue(runner.run_now({}))               # lock was released


class TestDbtControl(unittest.TestCase):
    def test_validate_params(self):
        self.assertEqual(dbt_control.validate_params({}), {"command": "run"})
        self.assertEqual(dbt_control.validate_params({"command": "BUILD", "select": "mart_capil+"}),
                         {"command": "build", "select": "mart_capil+"})
        for buruk in ({"command": "clean"}, {"select": "x; rm -rf /"},
                      {"select": "--profiles-dir=/etc"}, {"select": "a$b"}):
            with self.subTest(buruk=buruk), self.assertRaises(ValueError):
                dbt_control.validate_params(buruk)

    def test_argv(self):
        with mock.patch.object(dbt_control.subprocess, "Popen") as popen:
            popen.return_value.stdout = iter(["Done. PASS=1\n"])
            popen.return_value.wait.return_value = 0
            self.assertTrue(dbt_control.jalankan({"command": "run", "select": "hist_capil"}))
        self.assertEqual(popen.call_args.args[0],
                         ["dbt", "run", "--profiles-dir", ".", "--select", "hist_capil"])


if __name__ == "__main__":
    unittest.main()
