-- Satu tarikan per kantor per bulan laporan — perapian SEKALI untuk data lama.
--
-- Bulan laporan X = tarikan pada [tgl 25 bulan X, tgl 25 bulan X+1), jam
-- Asia/Jakarta (REPORT_CUTOFF_DAY = 25 -> geser 24 hari). Per tabel raw dan per
-- bulan laporan hanya tarikan TERAKHIR (generation id terbesar) yang disimpan —
-- itulah tarikan yang dipotret laporan, jadi angka laporan tidak berubah.
-- Waktu tarikan = MIN(_airbyte_extracted_at) per generation, sama dengan
-- hist_pulls. Generation 0 dan baris epoch (saldo awal CAD) tidak disentuh.
--
-- Jalankan setelah backup:  psql -v ON_ERROR_STOP=1 -v geser=24 -f <file>
-- (tanpa -v geser = 24). Satu transaksi; diakhiri COMMIT.

\if :{?geser}
\else
\set geser 24
\endif

BEGIN;
SELECT set_config('rapikan.geser', :'geser', true) AS geser_hari;

CREATE TEMP TABLE rapikan (tabel text, gen_hapus bigint[], baris_hapus bigint) ON COMMIT DROP;

DO $$
DECLARE
    t text;
    geser int := current_setting('rapikan.geser')::int;
    hapus bigint[];
    n bigint;
BEGIN
    FOR t IN
        SELECT table_name FROM information_schema.tables
         WHERE table_schema = 'public'
           AND (table_name ~ '^raw_[a-z][0-9]+$'
                OR table_name ~ '^raw_finance_(rekap|rincian)_[a-z][0-9]+$')
         ORDER BY 1
    LOOP
        EXECUTE format('LOCK TABLE public.%I IN SHARE ROW EXCLUSIVE MODE', t);
        EXECUTE format($q$
            WITH g AS (
                SELECT _airbyte_generation_id AS gen, MIN(_airbyte_extracted_at) AS ditarik
                  FROM public.%I WHERE _airbyte_generation_id > 0 GROUP BY 1
                HAVING MIN(_airbyte_extracted_at) > TIMESTAMPTZ '1970-01-02 00:00:00+00'),
            p AS (
                SELECT gen, MAX(gen) OVER (PARTITION BY date_trunc('month',
                           (ditarik AT TIME ZONE 'Asia/Jakarta') - %s * INTERVAL '1 day')) AS simpan
                  FROM g)
            SELECT COALESCE(array_agg(gen ORDER BY gen) FILTER (WHERE gen <> simpan), '{}')
              FROM p $q$, t, geser)
        INTO hapus;
        n := 0;
        IF cardinality(hapus) > 0 THEN
            EXECUTE format('DELETE FROM public.%I WHERE _airbyte_generation_id = ANY($1)', t)
                USING hapus;
            GET DIAGNOSTICS n = ROW_COUNT;
        END IF;
        INSERT INTO rapikan VALUES (t, hapus, n);
    END LOOP;
END $$;

SELECT tabel, cardinality(gen_hapus) AS tarikan_dihapus, baris_hapus, gen_hapus
  FROM rapikan ORDER BY 1;
SELECT SUM(cardinality(gen_hapus)) AS total_tarikan_dihapus, SUM(baris_hapus) AS total_baris_dihapus
  FROM rapikan;

COMMIT;
