"""Sinkronisasi data harga dari GitHub Release (dipakai aplikasi publik).

Alurnya:
  - GitHub Actions (update-data.yml) mengunduh dari Yahoo sesuai jadwal, lalu MENIMPA dua file di release
    bertag `data-latest`: prices.parquet (data) dan meta.json (jam pembaruan).
  - Aplikasi hanya membaca meta.json (kecil). Kalau berubah, aplikasi mengunduh prices.parquet baru ke
    cache lokal. Aplikasi TIDAK menghubungi Yahoo, berapa pun jumlah penggunanya.

Repo publik : cukup DATA_REPO ("pemilik/nama-repo").
Repo privat : isi juga DATA_TOKEN (token GitHub dengan akses baca ke repo itu).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .data import CACHE_DIR, CACHE_FILE, NO_DATA_FILE

TAG = "data-latest"
META_FILE = CACHE_DIR / "meta.json"
BASE_URL = os.environ.get("DATA_BASE_URL", "https://github.com")  # bisa diganti untuk pengujian lokal
API_URL = os.environ.get("DATA_API_URL", "https://api.github.com")
TIMEOUT = 60
WIB = ZoneInfo("Asia/Jakarta")


def _headers(token: str, octet: bool = False) -> dict:
    h = {"User-Agent": "screener-saham"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if octet:
        h["Accept"] = "application/octet-stream"
    return h


def _asset_response(repo: str, name: str, token: str, stream: bool = False) -> requests.Response:
    """Unduh satu asset release. Repo publik: URL unduh langsung. Repo privat: lewat API dengan token."""
    if not token:
        url = f"{BASE_URL}/{repo}/releases/download/{TAG}/{name}"
        return requests.get(url, headers=_headers(""), timeout=TIMEOUT, stream=stream)
    rel = requests.get(f"{API_URL}/repos/{repo}/releases/tags/{TAG}", headers=_headers(token), timeout=TIMEOUT)
    rel.raise_for_status()
    for a in rel.json().get("assets", []):
        if a["name"] == name:
            return requests.get(a["url"], headers=_headers(token, octet=True), timeout=TIMEOUT, stream=stream)
    raise FileNotFoundError(f"asset {name} tidak ada di release {TAG}")


def read_local_meta() -> dict | None:
    try:
        return json.loads(META_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def fetch_remote_meta(repo: str, token: str = "") -> dict:
    r = _asset_response(repo, "meta.json", token)
    r.raise_for_status()
    return r.json()


def _download_to(repo: str, name: str, token: str, dest: Path) -> None:
    """Unduh ke file sementara lalu ganti file lama sekaligus (tidak pernah meninggalkan file setengah jadi)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = _asset_response(repo, name, token, stream=True)
    r.raise_for_status()
    fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def sync(repo: str, token: str = "") -> dict:
    """Pastikan cache lokal sama dengan data terbaru di GitHub.

    Mengembalikan {"meta": dict|None, "downloaded": bool, "error": str|None}.
    Bila gagal, cache lokal yang lama TETAP dipakai (tidak dihapus).
    """
    local = read_local_meta()
    try:
        remote = fetch_remote_meta(repo, token)
    except Exception as e:  # noqa: BLE001
        return {"meta": local, "downloaded": False, "error": f"Gagal membaca meta.json dari GitHub: {e}"}
    if local and local.get("updated_epoch") == remote.get("updated_epoch") and CACHE_FILE.exists():
        return {"meta": remote, "downloaded": False, "error": None}
    try:
        _download_to(repo, "prices.parquet", token, CACHE_FILE)
        try:
            _download_to(repo, "no_data.txt", token, NO_DATA_FILE)
        except Exception:  # noqa: BLE001  (opsional)
            pass
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        META_FILE.write_text(json.dumps(remote), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {"meta": local, "downloaded": False, "error": f"Gagal mengunduh data dari GitHub: {e}"}
    return {"meta": remote, "downloaded": True, "error": None}


# ----------------------------------------------------------------- pembaruan atas permintaan
# Aplikasi (bukan pengunjung) meminta GitHub Actions menjalankan pembaru. Status dipegang di proses ini,
# jadi semua pengunjung berbagi satu catatan dan satu kunci.
_LOCK = threading.Lock()
_STATE = {"last_request": 0.0, "last_error": 0.0}


def parse_window(text: str, default=(dt.time(15, 0), dt.time(17, 15))):
    """'15:00-17:15' -> (time, time). Salah format -> default."""
    try:
        a, b = text.split("-")
        h1, m1 = map(int, a.strip().split(":"))
        h2, m2 = map(int, b.strip().split(":"))
        return dt.time(h1, m1), dt.time(h2, m2)
    except Exception:  # noqa: BLE001
        return default


def dispatch(repo: str, token: str, workflow: str = "update-data.yml", ref: str = "main", inputs: dict | None = None) -> None:
    """Minta GitHub menjalankan alur kerja (workflow_dispatch). Sukses = HTTP 204."""
    r = requests.post(
        f"{API_URL}/repos/{repo}/actions/workflows/{workflow}/dispatches",
        headers={**_headers(token), "Accept": "application/vnd.github+json"},
        json={"ref": ref, "inputs": inputs or {}},
        timeout=TIMEOUT,
    )
    if r.status_code != 204:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")


def request_update(repo: str, token: str, meta: dict | None, now: dt.datetime | None = None, *,
                   min_age_min: float = 15, cooldown_min: float = 4, error_backoff_s: float = 60,
                   window=(dt.time(15, 0), dt.time(17, 15)), days=(0, 1, 2, 3, 4),
                   workflow: str = "update-data.yml", ref: str = "main") -> dict:
    """Minta pembaruan HANYA bila: ada token, hari dan jam diizinkan, data belum final, umur data >= min_age_min,
    dan belum ada permintaan dalam cooldown_min menit terakhir (oleh siapa pun). Mengembalikan {"status": ...}."""
    now = now or dt.datetime.now(WIB)
    if not token:
        return {"status": "disabled"}
    if not meta:
        return {"status": "nodata"}
    if now.weekday() not in days or not (window[0] <= now.time() <= window[1]):
        return {"status": "outside_window"}
    if meta.get("final") and meta.get("last_date") == now.date().isoformat():
        return {"status": "final"}
    age_min = (now.timestamp() - float(meta.get("updated_epoch", 0))) / 60
    if age_min < min_age_min:
        return {"status": "fresh", "age_min": age_min}
    with _LOCK:  # sepuluh pengunjung bersamaan: hanya satu yang lolos sampai ke GitHub
        t = time.time()
        since = t - _STATE["last_request"]
        if since < cooldown_min * 60:
            return {"status": "in_progress", "since_s": since, "age_min": age_min}
        if t - _STATE["last_error"] < error_backoff_s:
            return {"status": "error_backoff", "age_min": age_min}
        try:
            dispatch(repo, token, workflow, ref, {"skip_if_fresh": "true"})
        except Exception as e:  # noqa: BLE001
            _STATE["last_error"] = t
            return {"status": "error", "error": str(e), "age_min": age_min}
        _STATE["last_request"] = t
        return {"status": "requested", "age_min": age_min}
