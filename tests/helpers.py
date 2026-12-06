"""
Shared test plumbing: environment, module loading, golden snapshots, xlsx dumps.

Every test module imports this FIRST — it pins the environment the scripts read
at import time (excel_loader and notif_relay refuse to import without their
required variables) and disables python-dotenv, so a developer's or the
server's real `.env` can never leak into a test run.

Golden snapshots
----------------
`assert_golden(self, "name", obj)` compares `obj` with `tests/golden/name.json`.
The golden files are the contract: a change in a script's output or in the
database structure shows up as a diff there. When a change is INTENDED, re-run
with UPDATE_GOLDEN=1 and review the diff in git before committing it:

    tests/run.sh all --update-golden && git diff tests/golden
"""

import datetime as _dt
import importlib.util
import io
import json
import logging
import os
import re
import sys
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
GOLDEN = Path(__file__).resolve().parent / "golden"
UPDATE_GOLDEN = os.getenv("UPDATE_GOLDEN", "").strip().lower() in ("1", "true", "yes")

# ── Environment ─────────────────────────────────────────────────────────────

# Never read .env during tests: the scripts call load_dotenv() at import time,
# and a real .env would silently point them at production services.
try:
    import dotenv

    dotenv.load_dotenv = lambda *a, **k: False
except ImportError:  # pragma: no cover
    pass

HISTORY_DIR = Path(tempfile.mkdtemp(prefix="gdp-test-laporan-"))

TEST_ENV = {
    # excel_loader (required at import)
    "NEXTCLOUD_URL": "https://nextcloud.test/remote.php/dav",
    "NEXTCLOUD_USER": "tester",
    "NEXTCLOUD_PASSWORD": "not-a-secret",
    "NEXTCLOUD_SOURCE_HOME": "Kantor",
    "NEXTCLOUD_SOURCE_PATHS": "A1/Finance, C1/Finance",
    "CAPIL_SOURCE_PATHS": "",
    "WEBDAV_MAX_RETRIES": "2",
    "WEBDAV_RETRY_BACKOFF_SECONDS": "0",
    # notif_relay (required at import) — fake token, never sent anywhere
    "TELEGRAM_BOT_TOKEN": "123456:TEST-TOKEN",
    "TELEGRAM_CHAT_ID": "-1001",
    "TELEGRAM_DM_USER_IDS": "42",
    "TELEGRAM_BOT_ENABLED": "false",
    "JOB_WATCH_ENABLED": "false",
    "TELEGRAM_MAX_RETRIES": "1",
    "MINI_APP_URL": "",
    # reports
    "REPORT_TIMEZONE": "Asia/Jakarta",
    "LOAD_TIMEZONE": "Asia/Jakarta",
    "REPORT_CUTOFF_DAY": "25",
    "REPORT_XLSX_PASSWORD": "",
    "REPORT_HISTORY_DIR": str(HISTORY_DIR),
    "KOLOM_SENGAJA": "Nama Lengkap, Instansi Pekerjaan, Status Pemberdayaan",
}
for _k, _v in TEST_ENV.items():
    os.environ[_k] = _v
for _k in ("REPORT_FINANCE_CUTOFF_DAY", "LOADER_DATASET", "CAPIL_SHEET", "CAPIL_FILE",
           "CAPIL_TABEL_ACUAN", "NEXTCLOUD_DEST_PATH", "NEXTCLOUD_SOURCE_PATH"):
    os.environ.pop(_k, None)

# The scripts call logging.basicConfig() at import; configuring the root logger
# first turns theirs into a no-op. Records still flow at INFO (job_control's
# /logs ring buffer needs them) but are only printed at TEST_LOG_LEVEL.
_layar = logging.StreamHandler(sys.stderr)
_layar.setLevel(os.getenv("TEST_LOG_LEVEL", "CRITICAL").upper())
_layar.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_layar], force=True)

# The templates carry Excel extensions openpyxl can't keep (data bars); known, harmless.
import warnings  # noqa: E402
warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def load_script(nama: str, alias: str = None, env: dict = None):
    """
    Import scripts/<nama>.py as a fresh module named `alias`, with `env`
    applied while its module-level config is read. Used for the capil flavour
    of excel_loader (LOADER_DATASET is read once at import).
    """
    alias = alias or nama
    lama = {k: os.environ.get(k) for k in (env or {})}
    try:
        os.environ.update(env or {})
        spec = importlib.util.spec_from_file_location(alias, SCRIPTS / f"{nama}.py")
        modul = importlib.util.module_from_spec(spec)
        sys.modules[alias] = modul
        spec.loader.exec_module(modul)
        return modul
    finally:
        for k, v in lama.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ── Golden snapshots ────────────────────────────────────────────────────────

def normalise(obj):
    """Turn script output into plain JSON: stable, diffable, type-revealing."""
    if isinstance(obj, dict):
        return {_kunci(k): normalise(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [normalise(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(normalise(v) for v in obj)
    if isinstance(obj, Decimal):
        return f"Decimal({obj})"
    if isinstance(obj, float):
        return round(obj, 6)
    if isinstance(obj, (_dt.datetime, _dt.date, _dt.time)):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    return obj


def _kunci(k):
    if isinstance(k, tuple):
        return "|".join(str(x) for x in k)
    return str(k)


def dumps(obj) -> str:
    return json.dumps(normalise(obj), indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def assert_golden(tc, nama: str, obj) -> None:
    berkas = GOLDEN / f"{nama}.json"
    teks = dumps(obj)
    if UPDATE_GOLDEN:
        berkas.parent.mkdir(parents=True, exist_ok=True)
        if not berkas.exists() or berkas.read_text(encoding="utf-8") != teks:
            berkas.write_text(teks, encoding="utf-8")
        return
    if not berkas.exists():
        tc.fail(f"golden file {berkas.relative_to(ROOT)} missing — "
                f"run with UPDATE_GOLDEN=1 (tests/run.sh ... --update-golden) to create it")
    harap = berkas.read_text(encoding="utf-8")
    if harap != teks:
        tc.maxDiff = None
        tc.assertEqual(json.loads(harap), json.loads(teks),
                       f"output differs from {berkas.relative_to(ROOT)}. If the change is "
                       f"intended, re-run with UPDATE_GOLDEN=1 and commit the diff.")


# ── xlsx helpers ────────────────────────────────────────────────────────────

def dump_xlsx(isi: bytes) -> dict:
    """
    Everything a reader of the report would notice: cell values, merges,
    sheet title, print setup, hidden columns, and the charts (openpyxl drops
    charts on load, so those are read from the zip parts).
    """
    from openpyxl import load_workbook

    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = load_workbook(io.BytesIO(isi))
    hasil = {"sheets": {}}
    for ws in wb.worksheets:
        sel = {}
        for baris in ws.iter_rows():
            for c in baris:
                if c.value is not None:
                    sel[c.coordinate] = c.value
        hasil["sheets"][ws.title] = {
            "cells": sel,
            "merged": sorted(str(m) for m in ws.merged_cells.ranges),
            "print_area": ws.print_area,
            "hidden_columns": sorted(k for k, d in ws.column_dimensions.items() if d.hidden),
            "row_breaks": sorted(b.id for b in ws.row_breaks.brk),
        }
    with zipfile.ZipFile(io.BytesIO(isi)) as z:
        grafik = sorted(n for n in z.namelist() if re.fullmatch(r"xl/charts/chart\d+\.xml", n))
        hasil["charts"] = [_ringkas_grafik(z.read(n).decode("utf-8")) for n in grafik]
    return hasil


def _ringkas_grafik(xml: str) -> dict:
    jenis = re.findall(r"<c:(barChart|lineChart|pieChart|areaChart)>", xml)
    return {
        "types": jenis,
        "texts": re.findall(r"<a:t>([^<]*)</a:t>", xml),
        "refs": re.findall(r"<c:f>([^<]*)</c:f>", xml),
    }


class FrozenDatetime(_dt.datetime):
    """datetime whose now() is fixed — patched into modules that print 'now'."""

    BEKU = _dt.datetime(2026, 10, 1, 9, 30, tzinfo=_dt.timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.BEKU.astimezone(tz) if tz else cls.BEKU.replace(tzinfo=None)
