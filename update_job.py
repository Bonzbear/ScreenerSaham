"""Pembaru data harga untuk GitHub Actions (juga bisa dijalankan manual: python update_job.py [--full]).

- Mode biasa : memakai cache yang sudah diunduh dari release sebelumnya, lalu hanya mengambil hari-hari terbaru
               (tumpang tindih 7 hari supaya candle yang belum final tertimpa).
- --full     : mulai dari nol, unduh 5 tahun untuk seluruh daftar saham (pertama kali / bila ingin mengulang).
Menulis screener_baru/cache/prices.parquet dan meta.json. Kode keluar 2 bila sebagian batch Yahoo gagal, 3 bila semuanya gagal (tanpa meta baru).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

import pandas as pd

from screener_baru import data as dm

WIB = ZoneInfo("Asia/Jakarta")
MARKET_FINAL = dt.time(16, 15)  # sama dengan aplikasi: setelah jam ini candle hari itu dianggap final


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="abaikan cache lama, unduh 5 tahun dari nol")
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--skip-if-fresh", type=float, default=0, metavar="MENIT",
                    help="langsung selesai (tanpa menyentuh Yahoo) bila data sudah diperbarui kurang dari sekian menit lalu")
    args = ap.parse_args(argv)

    if args.skip_if_fresh and not args.full:
        try:
            meta0 = json.loads((dm.CACHE_DIR / "meta.json").read_text(encoding="utf-8"))
            age_min = (dt.datetime.now(WIB).timestamp() - float(meta0["updated_epoch"])) / 60
        except Exception:  # noqa: BLE001
            age_min = None
        if age_min is not None and age_min < args.skip_if_fresh:
            print(f"Data baru diperbarui {age_min:.1f} menit lalu (< {args.skip_if_fresh:g}); dilewati.")
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                    f.write("skipped=true\n")
            return 0

    dm.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if args.full:
        for f in (dm.CACHE_FILE, dm.NO_DATA_FILE):
            if f.exists():
                f.unlink()

    tickers = dm.load_tickers()
    print(f"{len(tickers)} saham di tickers.txt; mode {'FULL' if args.full else 'inkremental'}", flush=True)
    info = dm.update_prices(tickers, years=args.years, progress=lambda f, t: print(f"  {f:4.0%} {t}", flush=True))
    print(info, flush=True)

    if info["jobs"] and info["failed_chunks"] == info["jobs"]:
        # semua permintaan ke Yahoo gagal: jangan menulis meta baru (supaya data lama tidak tampak "baru")
        print("Semua batch Yahoo gagal (kemungkinan pembatasan); tidak ada yang diperbarui.")
        return 3
    if not dm.CACHE_FILE.exists():
        print("Tidak ada data sama sekali; tidak menulis meta.json.")
        return 1
    df = dm.read_cache()
    now = dt.datetime.now(WIB)
    last = pd.to_datetime(df["Date"]).max()
    meta = {
        "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),  # waktu WIB
        "updated_epoch": now.timestamp(),
        "last_date": str(last.date()),
        "tickers": int(df["Ticker"].nunique()),
        "rows": int(len(df)),
        "final": bool(last.date() < now.date() or now.time() >= MARKET_FINAL),
        "failed_chunks": int(info["failed_chunks"]),
        "mode": "full" if args.full else "inkremental",
    }
    (dm.CACHE_DIR / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    print(meta)
    return 2 if info["failed_chunks"] else 0


if __name__ == "__main__":
    sys.exit(main())
