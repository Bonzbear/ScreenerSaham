"""Tes pembaru data & sinkronisasi (tanpa internet): python -m screener_baru.test_remote"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pandas as pd

from screener_baru import data as dm
from screener_baru import remote as rm
from screener_baru.test_engine import make_prices

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import update_job  # noqa: E402


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):  # noqa: D401
        pass


def _use_tmp_cache(tmp: Path):
    cache = tmp / "cache"
    dm.CACHE_DIR, dm.CACHE_FILE, dm.NO_DATA_FILE = cache, cache / "prices.parquet", cache / "no_data.txt"
    rm.CACHE_DIR, rm.CACHE_FILE, rm.NO_DATA_FILE, rm.META_FILE = cache, dm.CACHE_FILE, dm.NO_DATA_FILE, cache / "meta.json"
    return cache


def _fake_download_factory(upto: int, fail_all=False, fail_second=False):
    calls = {"n": 0}

    def fake(chunk, start):
        calls["n"] += 1
        if fail_all or (fail_second and calls["n"] == 2):
            return None
        frames = []
        for t in chunk:
            seed = abs(hash(t)) % 1000
            d = make_prices(seed, n=upto).reset_index()
            d.columns = ["Date"] + list(d.columns[1:])
            d = d[d["Date"] >= start]
            d.insert(0, "Ticker", t)
            frames.append(d)
        return pd.concat(frames, ignore_index=True)

    return fake, calls


def test_update_job():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        _use_tmp_cache(t)
        tk = t / "tickers.txt"
        tk.write_text("AAA\nBBB\nCCC\n")
        dm.load_tickers = lambda path=tk: dm.parse_tickers(path.read_text())
        fake, calls = _fake_download_factory(300)
        dm._download_chunk = fake
        dm.time.sleep = lambda *_: None
        # full: unduh 5 tahun
        assert update_job.main(["--full"]) == 0
        meta = json.loads((dm.CACHE_DIR / "meta.json").read_text())
        assert meta["tickers"] == 3 and meta["mode"] == "full" and meta["failed_chunks"] == 0, meta
        n_full = meta["rows"]
        # inkremental: hanya 7 hari terakhir diminta, jumlah baris tidak berubah (tumpang tindih ditimpa)
        starts = []
        base_fake = fake

        def spy(chunk, start):
            starts.append(start)
            return base_fake(chunk, start)

        dm._download_chunk = spy
        assert update_job.main([]) == 0
        last = pd.to_datetime(dm.read_cache()["Date"]).max()
        assert all(s >= last - pd.Timedelta(days=dm.OVERLAP_DAYS + 1) for s in starts), starts
        assert json.loads((dm.CACHE_DIR / "meta.json").read_text())["rows"] == n_full
        # semua batch gagal: kode 3 dan meta TIDAK diperbarui
        before = (dm.CACHE_DIR / "meta.json").read_text()
        time.sleep(1.1)
        dm._download_chunk = _fake_download_factory(300, fail_all=True)[0]
        assert update_job.main([]) == 3
        assert (dm.CACHE_DIR / "meta.json").read_text() == before
    print("OK update_job: full, inkremental (hanya hari terbaru), semua gagal -> meta tidak berubah")


def test_remote_sync():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        srv_root = t / "srv"
        rel = srv_root / "me" / "repo" / "releases" / "download" / "data-latest"
        rel.mkdir(parents=True)

        def publish(rows_n: int, epoch: float):
            df = make_prices(1, n=rows_n).reset_index()
            df.columns = ["Date"] + list(df.columns[1:])
            df.insert(0, "Ticker", "AAA.JK")
            df.to_parquet(rel / "prices.parquet", index=False)
            (rel / "no_data.txt").write_text("ZZZ.JK")
            (rel / "meta.json").write_text(json.dumps({"updated_epoch": epoch, "updated_at": "x", "final": True,
                                                       "failed_chunks": 0}))

        publish(100, 1000.0)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=str(srv_root)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        rm.BASE_URL = f"http://127.0.0.1:{httpd.server_address[1]}"
        _use_tmp_cache(t / "app")
        try:
            r = rm.sync("me/repo")
            assert r["downloaded"] and r["error"] is None and len(dm.read_cache()) == 100
            assert dm.NO_DATA_FILE.read_text() == "ZZZ.JK"
            r = rm.sync("me/repo")                      # tidak ada yang baru -> tidak mengunduh lagi
            assert not r["downloaded"] and r["error"] is None
            publish(150, 2000.0)                        # data baru ditimpa di server
            r = rm.sync("me/repo")
            assert r["downloaded"] and len(dm.read_cache()) == 150
            (rel / "prices.parquet").unlink()           # file data hilang sementara (saat sedang ditimpa)
            (rel / "meta.json").write_text(json.dumps({"updated_epoch": 3000.0}))
            r = rm.sync("me/repo")
            assert not r["downloaded"] and r["error"] and len(dm.read_cache()) == 150  # data lama tetap aman
            assert rm.read_local_meta()["updated_epoch"] == 2000.0
            (rel / "meta.json").unlink()                # GitHub tidak terjangkau / meta tidak ada
            r = rm.sync("me/repo")
            assert r["error"] and len(dm.read_cache()) == 150
        finally:
            httpd.shutdown()
    print("OK remote.sync: unduh pertama, lewati bila sama, unduh saat ada baru, aman saat gagal")


def test_request_update():
    import datetime as dt
    import threading
    from http.server import BaseHTTPRequestHandler

    calls, mode = [], {"status": 204}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", 0))
            calls.append((self.path, json.loads(self.rfile.read(n) or b"{}"), self.headers.get("Authorization")))
            self.send_response(mode["status"])
            self.end_headers()

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    rm.API_URL = f"http://127.0.0.1:{httpd.server_address[1]}"
    W = rm.WIB
    fri = lambda h, m=0: dt.datetime(2026, 12, 4, h, m, tzinfo=W)      # Jumat
    sat = dt.datetime(2026, 12, 5, 15, 30, tzinfo=W)                    # Sabtu
    old = lambda now, mnt: {"updated_epoch": now.timestamp() - mnt * 60, "final": False, "last_date": now.date().isoformat()}

    def reset():
        calls.clear(); rm._STATE.update(last_request=0.0, last_error=0.0)

    try:
        now = fri(15, 40)
        reset()
        assert rm.request_update("me/repo", "", old(now, 30), now)["status"] == "disabled" and not calls
        assert rm.request_update("me/repo", "tok", None, now)["status"] == "nodata" and not calls
        assert rm.request_update("me/repo", "tok", old(now, 5), now)["status"] == "fresh" and not calls
        assert rm.request_update("me/repo", "tok", old(fri(14, 0), 30), fri(14, 0))["status"] == "outside_window"
        assert rm.request_update("me/repo", "tok", old(fri(17, 30), 30), fri(17, 30))["status"] == "outside_window"
        assert rm.request_update("me/repo", "tok", old(sat, 30), sat)["status"] == "outside_window" and not calls
        fin = old(now, 30); fin["final"] = True
        assert rm.request_update("me/repo", "tok", fin, now)["status"] == "final" and not calls
        # data basi di jam yang diizinkan -> satu permintaan, benar isinya
        r = rm.request_update("me/repo", "tok", old(now, 30), now)
        assert r["status"] == "requested" and len(calls) == 1, (r, calls)
        path, body, auth = calls[0]
        assert path == "/repos/me/repo/actions/workflows/update-data.yml/dispatches", path
        assert body == {"ref": "main", "inputs": {"skip_if_fresh": "true"}} and auth == "Bearer tok", (body, auth)
        # permintaan kedua (klik lagi saat sedang diunduh) tidak ke GitHub
        r = rm.request_update("me/repo", "tok", old(now, 31), now)
        assert r["status"] == "in_progress" and len(calls) == 1
        # sepuluh pengunjung bersamaan: tepat satu yang sampai ke GitHub
        reset()
        res = []
        ts = [threading.Thread(target=lambda: res.append(rm.request_update("me/repo", "tok", old(now, 30), now)["status"]))
              for _ in range(10)]
        [t.start() for t in ts]; [t.join() for t in ts]
        assert len(calls) == 1 and res.count("requested") == 1 and res.count("in_progress") == 9, (len(calls), res)
        # setelah cooldown dan data masih basi -> boleh meminta lagi
        reset(); rm.request_update("me/repo", "tok", old(now, 30), now)
        rm._STATE["last_request"] -= 5 * 60
        assert rm.request_update("me/repo", "tok", old(now, 30), now)["status"] == "requested" and len(calls) == 2
        # GitHub menolak (token salah): status error, tidak menghantam berulang
        reset(); mode["status"] = 403
        r = rm.request_update("me/repo", "tok", old(now, 30), now)
        assert r["status"] == "error" and "403" in r["error"] and len(calls) == 1
        r = rm.request_update("me/repo", "tok", old(now, 30), now)
        assert r["status"] == "error_backoff" and len(calls) == 1
    finally:
        httpd.shutdown()
    print("OK request_update: jam/hari/umur data, satu permintaan dari 10 pengunjung, cooldown, error tidak diulang")


def test_job_skip_if_fresh():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        cache = _use_tmp_cache(t)
        tk = t / "tickers.txt"
        tk.write_text("AAA\nBBB\n")
        dm.load_tickers = lambda path=tk: dm.parse_tickers(path.read_text())
        dm._download_chunk = _fake_download_factory(300)[0]
        dm.time.sleep = lambda *_: None
        assert update_job.main(["--full"]) == 0
        # data baru saja diperbarui -> dilewati, Yahoo tidak disentuh, ada penanda untuk alur kerja
        out = t / "gh_output"
        os.environ["GITHUB_OUTPUT"] = str(out)
        boom = []
        dm._download_chunk = lambda *a, **k: boom.append(1)
        before = (cache / "meta.json").read_text()
        assert update_job.main(["--skip-if-fresh", "10"]) == 0
        assert not boom and (cache / "meta.json").read_text() == before and "skipped=true" in out.read_text()
        # meta sudah tua (>10 menit) -> jalan normal
        m = json.loads(before); m["updated_epoch"] -= 20 * 60
        (cache / "meta.json").write_text(json.dumps(m))
        dm._download_chunk = _fake_download_factory(300)[0]
        out.write_text("")
        assert update_job.main(["--skip-if-fresh", "10"]) == 0 and "skipped" not in out.read_text()
        assert json.loads((cache / "meta.json").read_text())["updated_epoch"] > m["updated_epoch"] + 600
        os.environ.pop("GITHUB_OUTPUT")
    print("OK update_job --skip-if-fresh: dilewati bila baru, jalan bila sudah tua")


if __name__ == "__main__":
    test_update_job()
    test_remote_sync()
    test_request_update()
    test_job_skip_if_fresh()
