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

import json
import os
import tempfile
from pathlib import Path

import requests

from .data import CACHE_DIR, CACHE_FILE, NO_DATA_FILE

TAG = "data-latest"
META_FILE = CACHE_DIR / "meta.json"
BASE_URL = os.environ.get("DATA_BASE_URL", "https://github.com")  # bisa diganti untuk pengujian lokal
API_URL = os.environ.get("DATA_API_URL", "https://api.github.com")
TIMEOUT = 60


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
