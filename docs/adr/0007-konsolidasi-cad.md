# ADR 0007 — Konsolidasi CAD lewat Mini App

Status: diterima (2026-12)

## Konteks

AKUMULASI CAD di Laporan Keuangan dihitung ulang setiap kali: saldo awal
(generation 0 `raw_finance_rekap_<k>`) + PEMBULATAN CAD tiap bulan. Kantor
kadang perlu mengoreksi akumulasi itu (konversi saldo, selisih pembukuan) — angka
yang tidak bisa diturunkan dari file finance.xlsx.

## Keputusan

- Tab **CAD** di Mini App: pilih bulan, lihat AKUMULASI CAD tiap kantor (angka
  yang sama dengan Laporan Keuangan bulan itu), isi nilai baru + alasan.
- **Berlaku seketika**, tanpa persetujuan. Pengganti persetujuan adalah jejak:
  setiap revisi/pembatalan diumumkan ke grup (nilai sebelum → sesudah, alasan,
  siapa) dan disimpan append-only di `app.cad_konsolidasi` (dibatalkan = kolom
  `dibatalkan_*` diisi, baris tidak dihapus).
- Aturan hitung (`report_finance.susun_per_bulan`): di bulan revisi M, akumulasi
  = nilai revisi (PEMBULATAN CAD bulan M dianggap sudah termasuk); bulan sesudah M
  = nilai revisi + PEMBULATAN CAD bulan-bulan berikutnya. Revisi yang berlaku per
  (kantor, bulan) = entri terbaru yang tidak dibatalkan.
- Otorisasi sama dengan panel lain: anggota grup operator (initData). Panel
  tidak tahu pengguna mewakili kantor mana; kantor dipilih di form dan tercatat.
- Tabel ada di schema `app` (bukan `public` milik loader / `analytics` milik dbt),
  dibuat otomatis oleh relay saat revisi pertama.

## Akibat

- Laporan Keuangan membaca `app.cad_konsolidasi` setiap kali dibangun; galat DB
  menggagalkan laporan (tidak diam-diam memakai angka tanpa revisi).
- Rekap Bulanan tidak berubah (tidak memuat AKUMULASI CAD).
- Mengembalikan angka lama = batalkan revisinya di riwayat.
