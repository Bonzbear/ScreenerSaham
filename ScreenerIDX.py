"""Screener Saham Indonesia (versi baru) — halaman Streamlit.

Taruh di folder pages/ bersama folder screener_baru/.
"""
from __future__ import annotations

import datetime as dt
import os
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

from screener_baru import data as dm
from screener_baru import signal_log as sl
from screener_baru.backtest import BacktestParams
from screener_baru.engine import MIN_SAMPLE, Strategy, active_dates, align, run, strategy_from_preset
from screener_baru.presets import PRESET_BY_NAME, PRESETS
from screener_baru.screener import DEFAULT_CRITERIA, prepare, signal_mask

WIB = ZoneInfo("Asia/Jakarta")
MARKET_FINAL = dt.time(16, 15)  # setelah jam ini candle hari itu dianggap final (ubah bila perlu)
ALL, MANUAL = "Semua paket", "Manual (-)"

st.set_page_config(page_title="Screener Saham (Baru)", layout="wide")
st.title("Screener Saham Indonesia (Baru)")


# ------------------------------------------------------------------ helper
def market_is_final(now: dt.datetime) -> bool:
    return now.weekday() >= 5 or now.time() >= MARKET_FINAL


def get_secret(name: str) -> str:
    try:
        v = st.secrets.get(name)
        if v:
            return str(v)
    except Exception:
        pass
    return os.environ.get(name, "")


def send_telegram(msg: str) -> tuple[bool, str]:
    token, chat = get_secret("TELEGRAM_TOKEN"), get_secret("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False, "TELEGRAM_TOKEN / TELEGRAM_CHAT_ID belum diisi (Settings -> Secrets)."
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": msg, "parse_mode": "HTML"},
            timeout=15,
        )
        return (r.ok, "" if r.ok else r.text[:200])
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def format_telegram(df: pd.DataFrame) -> str:
    now = dt.datetime.now(WIB).strftime("%Y-%m-%d %H:%M")
    if df.empty:
        return "Tidak ada sinyal hari ini"
    msg = f"<b>🚨 SIGNAL TRADE 🚨</b>\n{now}\n━━━━━━━━━━━━━━\n"
    for n, (_, r) in enumerate(df.head(10).iterrows(), 1):
        w = f" {r['Warning']}" if r.get("Warning") else ""
        scr = f" — {r['Screener']}" if r.get("Screener") not in (None, "-") else ""
        msg += f"<b>{n}. {r['Ticker']}{w}</b>{scr} (TP {r['TP (%)']:g}%)\n"
    msg += (
        "\n<b>⚠️ Menandakan saham dengan risiko tinggi / volatilitas tinggi</b>\n"
        "\n<b>📌 Entry</b>\nPre-closing (bid 3-5 tick di atas IEP)\n"
        "\n<b>🛑 Risiko</b>\nCL jika bertahan di bawah support TF15 hingga penutupan\n"
        "\n<b>ℹ️ Disclaimer</b>\nBukan rekomendasi investasi. Lakukan analisa mandiri.\n"
    )
    return msg


def merge_duplicates(cand: pd.DataFrame) -> pd.DataFrame:
    """Satu baris per saham. Baris yang dipakai = paket dengan peringkat tertinggi
    (cand sudah terurut: sampel cukup dulu, lalu winrate, lalu jumlah sinyal).
    Paket lain yang juga meloloskan saham itu ditulis di kolom 'Paket lain'."""
    if cand.empty or cand["Ticker"].is_unique:
        return cand.assign(**{"Jml paket": 1, "Paket lain": ""}) if not cand.empty else cand
    rows = []
    for _, g in cand.groupby("Ticker", sort=False):  # urutan kemunculan pertama = peringkat terbaik
        best = g.iloc[0].copy()
        others = [
            f"{r['Screener']} ({'-' if pd.isna(r['Winrate (%)']) else format(r['Winrate (%)'], 'g') + '%'}, {int(r['Sinyal lalu'])}x)"
            for _, r in g.iloc[1:].iterrows()
        ]
        best["Jml paket"] = len(g)
        best["Paket lain"] = " · ".join(others)
        rows.append(best)
    out = pd.DataFrame(rows).reset_index(drop=True)
    out["Rank"] = range(1, len(out) + 1)
    cols = list(out.columns)
    cols.insert(cols.index("Screener") + 1, cols.pop(cols.index("Jml paket")))
    return out[cols]


@st.cache_resource(show_spinner="Membaca data tersimpan...")
def cached_prices(mtime: float, tickers_key: tuple):
    return dm.load_prices(list(tickers_key))


# ------------------------------------------------------------------ sidebar
def _num(v, nd=1, suffix=""):
    return "-" if v is None or pd.isna(v) else f"{float(v):.{nd}f}{suffix}"


TP_GRID = [1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]


def tp_suggestion(levels: dict, reach_min: float) -> str:
    """TP tertinggi pada grid yang masih disentuh High pada >= reach_min% sinyal lampau (hanya dari data saham itu)."""
    ok = [x for x in TP_GRID if levels.get(x, 0) >= reach_min]
    if not ok:
        return f"di bawah {TP_GRID[0]:g}% (tidak ada level yang disentuh ≥{reach_min:g}% sinyal)"
    x = max(ok)
    return f"{x:g}% (disentuh {levels[x]:.0f}% sinyal lampau)"


def build_ai_summary(view: pd.DataFrame, *, date, status: str, lookback: int, fees: tuple,
                     max_pick: int, th: dict, high_stats: dict | None = None) -> str:
    """Teks siap tempel untuk AI: tugas, konteks strategi, daftar periksa, dan seluruh kandidat."""
    bf_, sf_, slip_ = fees
    day_col = next((c for c in view.columns if c.startswith("Winrate ") and c.endswith(" (%)")
                    and c not in ("Winrate (%)", "Winrate abaikan SL (%)")), None)
    hari = day_col[len("Winrate "):-len(" (%)")] if day_col else None

    combos = {(r.get("TP (%)"), r.get("SL (%)"), r.get("Hari")) for _, r in view.iterrows()}
    same = len(combos) == 1
    if same:
        tp_, sl_, hd_ = next(iter(combos))
        tp_text = f"TP {tp_:g}% | {'SL ' + format(sl_, 'g') + '%' if sl_ else 'tanpa SL'} | maksimal menahan D+{int(hd_)}."
    else:
        tp_text = "TP/SL/hari menahan berbeda per paket; tertera pada tiap emiten."

    lines = []
    for i, (_, r) in enumerate(view.iterrows(), 1):
        parts = [f"{i}. {r['Ticker']}", f"paket: {r['Screener']}" + (f" ({int(r['Jml paket'])} paket)" if "Jml paket" in view.columns and pd.notna(r.get("Jml paket")) else ""),
                 f"harga {_num(r['Harga'], 0)}", f"naik {_num(r['Naik (%)'], 2, '%')}",
                 f"nilai Rp{_num(r['Nilai (Rp M)'], 1)} miliar",
                 f"winrate {_num(r['Winrate (%)'], 1, '%')} dari {int(r['Sinyal lalu'])} sinyal",
                 f"expectancy {_num(r['Expectancy (%)'], 2, '%')}"]
        if day_col and pd.notna(r.get(day_col)) and int(r.get(f"Sinyal {hari}", 0) or 0) > 0:
            parts.append(f"{hari}: winrate {_num(r[day_col], 1, '%')} dari {int(r[f'Sinyal {hari}'])} sinyal")
        elif day_col:
            parts.append(f"{hari}: belum ada riwayat")
        if "Rata-rata kalah (%)" in view.columns and pd.notna(r.get("Rata-rata kalah (%)")):
            parts.append(f"rata-rata kalah {_num(r['Rata-rata kalah (%)'], 2, '%')}")
        hs = (high_stats or {}).get((r["Ticker"], r["Screener"]))
        if hs and hs["n"] > 0:
            parts.append(f"High maks: ≥2% {hs['p2']:.0f}%, ≥3% {hs['p3']:.0f}%, median {hs['med']:.1f}%")
            if hs["n"] >= MIN_SAMPLE:
                lvl = tp_suggestion(hs["levels"], th.get("reach", 60))
                parts.append(f"TP referensi dari data: {lvl}")
        if r.get("Warning"):
            parts.append("⚠️ ekor atas panjang")
        if pd.notna(r.get("Jarak ke garis (%)")):
            parts.append(f"jarak ke garis {_num(r['Jarak ke garis (%)'], 2, '%')}")
        if r.get("Bonus"):
            parts.append(f"bonus: {r['Bonus']}")
        if r.get("Paket lain"):
            parts.append(f"paket lain: {r['Paket lain']}")
        if r.get("Catatan"):
            parts.append(f"catatan: {r['Catatan']}")
        if not same:
            parts.append(f"TP {r['TP (%)']:g}% SL {r['SL (%)']:g}% D+{int(r['Hari'])}")
        lines.append(" | ".join(parts))

    day_rule = (f"6. Jika Winrate {hari} (dengan minimal 5 sinyal) lebih rendah dari Winrate keseluruhan lebih dari "
                f"{th['day_gap']} poin → beri peringatan.") if hari else "6. (tidak ada data per hari)"
    big_rule = (f"4. Khusus paket naik (Magic, BB Reversal): naik pada hari sinyal ≤ {th['big_move']:g}% (lebih dari itu rawan pembalikan → beri peringatan). "
                "Paket Pullback dikecualikan: harga turun/koreksi hari itu adalah bagian dari setup, BUKAN alasan menolak."
                if th["big_move"] > 0 else
                "4. Besar-kecilnya kenaikan atau penurunan harian BUKAN alasan menolak dengan sendirinya: paket Pullback memang "
                "turun/koreksi hari itu (Naik (%) negatif itu normal), paket Magic memang naik tinggi. Nilai dari winrate, expectancy, dan sebarannya.")
    tipe = {
        "Pullback MA50": "koreksi ke MA50 setelah naik tinggi; harga hari ini biasanya turun/mendekati garis",
        "Pullback MA200": "koreksi ke MA200 setelah naik tinggi; harga hari ini biasanya turun/mendekati garis",
        "Pullback BB Mid": "koreksi ke garis tengah Bollinger setelah naik tinggi; harga hari ini biasanya turun/mendekati garis",
        "BB Reversal": "pantulan setelah menembus BB bawah; harga hari ini naik",
        "Magic V1.1": "momentum lanjutan; harga hari ini naik",
        "Magic V1.2": "pantulan setelah lonjakan 2 hari lalu (reversal); harga bisa turun",
        "Magic V2.1": "momentum lanjutan dengan High naik ≥10% dari kemarin",
        "Magic V2.2": "momentum lanjutan dengan close naik ≥20% dari kemarin (risiko tinggi, potensi tinggi)",
    }
    present = []
    for nm in sorted(set(view["Screener"].astype(str))):
        base = nm.replace(" (diubah)", "")
        for k, v in tipe.items():
            if base.startswith(k) or (k == "Magic V1.1" and base.startswith("Magic V1.1")):
                present.append(f"  • {base}: {v}.")
                break
        else:
            if base == "-":
                present.append("  • -: kriteria manual dari saya.")
    tipe_text = ("- Jenis paket yang muncul (jangan menilai semua paket dengan standar yang sama):\n" + "\n".join(present)) if present else ""
    return f"""Kamu jadi pemeriksa kedua untuk screener saham IDX. Hasil ini HANYA referensi; keputusan akhir ada di saya.

TUGAS
Dari daftar kandidat di bawah, pilih MAKSIMAL {max_pick} emiten yang paling layak dipertimbangkan.
- Boleh kurang dari {max_pick}. Boleh KOSONG bila tidak ada yang memenuhi daftar periksa — jangan dipaksa.
- Jangan menebak arah harga. Jangan mengarang berita, aksi korporasi, atau data yang tidak ada di bawah; bila data kurang, katakan.
- Gunakan hanya angka di tabel. Bila menghitung sesuatu, tunjukkan hitungannya.

FORMAT JAWABAN
1) Layak dipertimbangkan (maks {max_pick}): per emiten → alasan (kutip angka), risiko utama, usulan TP (boleh memakai "TP referensi dari data"; bila menyebut angka lain harus berasal dari angka High maks di tabel dan tunjukkan hitungannya; jangan menebak di atas data), dan yang harus saya cek manual (chart TF15/support, bid-offer pre-closing, berita).
2) Ditolak: satu baris alasan per emiten.
3) Catatan: keganjilan/kontradiksi pada data dan hal yang perlu saya cek ulang.

KONTEKS
- Tanggal sinyal: {date} ({status}).
{tipe_text}
- Gaya saya: beli di pre-closing, jual keesokan hari (atau sesuai batas hari menahan); CL manual bila bertahan di bawah support TF15 menjelang penutupan.
- Backtest: {lookback} hari ke belakang, hanya dari riwayat sinyal saham itu sendiri pada paket yang sama. Entry di close hari sinyal. Menang = High menyentuh TP dalam batas hari menahan; tanpa SL, yang tidak kena TP keluar di close hari terakhir. Expectancy = rata-rata hasil bersih per trade setelah fee dengan skenario jual bertahap 50:50 (penjelasan di bawah) (beli {bf_:g}%, jual+pajak {sf_:g}%, slippage entry {slip_:g}%).
- {tp_text}
- Cara baca: winrate tinggi dengan expectancy ≈ 0 berarti sesekali kalah besar; sampel kecil tidak bisa dipercaya; ⚠️ = ekor atas candle panjang (rawan jual).
- TP adalah target MINIMAL; saya sering menjual lebih tinggi bila momentum lanjut. "High maks" = persentase sinyal lampau yang High-nya mencapai level itu dari harga entry selama batas hari menahan (batas atas teoretis, tidak ada yang bisa jual tepat di puncak; expectancy tetap dihitung dengan keluar di TP).
- Expectancy dihitung dengan skenario saya menjual bertahap: bila TP tersentuh, separuh posisi keluar di TP dan separuh sisanya di yang lebih rendah antara (High maksimum − {th.get('split_k', 2):g}%) dan close hari terakhir, tidak pernah di bawah harga TP; trade yang tidak kena TP keluar di close hari terakhir (tanpa CL). Ini skenario (butuh sisa posisi dijual dengan baik), bukan jaminan; Expectancy inilah penyaring utama saya.
- "rata-rata kalah" = rata-rata hasil bersih trade yang tidak untung (tanpa CL, keluar di close hari terakhir). Expectancy minus dengan rata-rata kalah dalam = risiko sekali kalah menghapus banyak kemenangan kecil; saya CL manual, jadi kekalahan asli bisa lebih kecil dari angka ini, tetapi tetap anggap sebagai sinyal risiko, bukan penentu.
- "TP referensi dari data" = TP tertinggi yang masih disentuh High pada ≥{th.get('reach', 60):g}% sinyal lampau saham itu. Ini hasil hitungan dari data lampau yang sama (in-sample, cenderung terlalu optimistis), bukan ramalan.

DAFTAR PERIKSA (urut dari yang terpenting)
1. Sinyal lalu ≥ {th['min_n']}.
2. Expectancy > {th['min_exp']:g}%.
3. Nilai transaksi ≥ Rp{th['min_value']:g} miliar.
{big_rule}
5. Tanda ⚠️ = nilai negatif. Jumlah paket yang meloloskan lebih banyak = nilai positif.
{day_rule}

KANDIDAT ({len(view)} emiten)
""" + "\n".join(lines) + "\n"


def arrange_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Urutan tabel hasil: yang menentukan keputusan di depan, detail teknis di belakang."""
    front = ["Rank", "Kirim", "Screener", "Jml paket", "Ticker", "Harga", "Naik (%)", "Warning",
             "Winrate (%)", "Sinyal lalu", "Expectancy (%)", "Rata-rata kalah (%)"]
    back = ["Nilai (Rp M)", "TP (%)", "SL (%)", "Hari"]
    front = [c for c in front if c in df.columns]
    back = [c for c in back if c in df.columns]
    fixed = set(front) | set(back)
    # winrate/sinyal khusus hari ini & winrate abaikan SL: tepat setelah Expectancy
    dyn = [c for c in df.columns if c.startswith(("Winrate ", "Sinyal ")) and c not in fixed]
    tail = [c for c in ("Jarak ke garis (%)", "Catatan", "Bonus", "Paket lain") if c in df.columns]
    used = fixed | set(dyn) | set(tail)
    other = [c for c in df.columns if c not in used]
    return df[front + dyn + tail + other + back]


def cache_age():
    """(waktu unduh terakhir WIB, umur dalam menit) dari file cache; (None, None) bila belum ada."""
    mt = dm.cache_mtime()
    if not mt:
        return None, None
    t = dt.datetime.fromtimestamp(mt, WIB)
    return t, (dt.datetime.now(WIB) - t).total_seconds() / 60


def do_update() -> str:
    bar = st.progress(0.0, text="Memulai...")
    info = dm.update_prices(dm.load_tickers(), progress=lambda f, t: bar.progress(min(f, 1.0), text=t))
    bar.empty()
    st.cache_resource.clear()
    msg = f"Data diperbarui: {info['tickers_in_cache']} saham di cache, {info['no_data']} kode tanpa data Yahoo."
    if info["failed_chunks"]:
        msg += f" ⚠️ {info['failed_chunks']} batch gagal diunduh (rate limit?) — coba perbarui lagi."
    return msg


def check_yahoo_lag(symbol: str = "BBCA.JK"):
    """Jam candle 1 menit terakhir yang diberikan Yahoo untuk satu saham likuid. (ts WIB, error)"""
    try:
        import yfinance as yf

        h = yf.Ticker(symbol).history(period="1d", interval="1m")
        if h is None or h.empty:
            return None, "Yahoo tidak mengembalikan data 1 menit (bursa tutup / data kosong)."
        ts = pd.Timestamp(h.index[-1])
        ts = ts.tz_localize(WIB) if ts.tzinfo is None else ts.tz_convert(WIB)
        return ts.to_pydatetime(), None
    except Exception as e:  # noqa: BLE001
        return None, f"Gagal mengecek: {e}"


sb = st.sidebar
sb.header("Pengaturan")
if msg := st.session_state.pop("update_msg", None):
    st.success(msg)

tickers = dm.load_tickers()
with sb.expander(f"Daftar saham ({len(tickers)})"):
    txt = st.text_area("Tempel daftar kode (boleh dengan koma/kutip)", value=", ".join(t[:-3] for t in tickers), height=150)
    if st.button("Simpan daftar"):
        tickers = dm.save_tickers(txt)
        st.success(f"{len(tickers)} saham disimpan. Klik 'Perbarui data' untuk mengunduh saham baru.")

if sb.button("🔄 Perbarui data Yahoo"):
    st.success(do_update())

if sb.button("🕒 Cek jam data Yahoo"):
    ts, err = check_yahoo_lag()
    if err:
        sb.warning(err)
    else:
        lag = (dt.datetime.now(WIB) - ts).total_seconds() / 60
        sb.info(f"Candle 1 menit terakhir (BBCA): {ts:%H:%M} WIB • sekarang {dt.datetime.now(WIB):%H:%M} WIB "
                f"→ tertinggal ± {lag:.0f} menit.")

# --- pilihan paket
st.session_state.setdefault("tp", 1.5)
st.session_state.setdefault("sl", 0.0)
st.session_state.setdefault("hold", 1)


def _on_pick():
    pr = PRESET_BY_NAME.get(st.session_state["pick"])
    st.session_state["tp"] = float(pr.tp_pct) if pr else 1.5
    st.session_state["sl"] = float(pr.sl_pct) if pr else 0.0
    st.session_state["hold"] = int(pr.hold_days) if pr else 1


sb.subheader("Paket screener")
sel = sb.selectbox("Pilih paket", [ALL] + [p.name for p in PRESETS] + [MANUAL], key="pick", on_change=_on_pick)

preset = PRESET_BY_NAME.get(sel)
values: dict = {}
crit = dict(DEFAULT_CRITERIA)

if sel == ALL:
    sb.caption("Menjalankan semua paket sekaligus, masing-masing dengan TP/SL/hari menahan bawaannya.")
    with sb.expander("TP/SL tiap paket"):
        st.table(pd.DataFrame(
            [{"Paket": p.name, "TP (%)": p.tp_pct, "SL (%)": p.sl_pct or "-", "Hari": p.hold_days} for p in PRESETS]
        ).set_index("Paket"))
elif preset is not None:
    with sb.expander("Parameter paket (opsional diubah)", expanded=False):
        for k, prm in preset.params.items():
            values[k] = st.number_input(prm.label, value=float(prm.default), step=float(prm.step),
                                        format=prm.fmt, key=f"{preset.name}|{k}")
    sb.subheader("Target")
    sb.number_input("TP (%)", 0.1, 100.0, step=0.1, key="tp")
    sb.number_input("SL (%) — 0 = tanpa SL", 0.0, 50.0, step=0.5, key="sl")
    sb.number_input("Maksimal hari menahan (D+N)", 1, 30, key="hold")
else:  # manual
    c = crit
    sb.subheader("Kriteria manual")
    c["min_price"] = sb.number_input("Harga minimum", 0, 100000, DEFAULT_CRITERIA["min_price"], step=10)
    c["max_price"] = sb.number_input("Harga maksimum", 0, 100000, DEFAULT_CRITERIA["max_price"], step=100)
    c["ara_buffer_pct"] = sb.number_input("Buang jika naik ≥ ARA − (%)", 0.0, 20.0, DEFAULT_CRITERIA["ara_buffer_pct"], step=0.5)
    c["min_avg_value"] = sb.number_input("Rata-rata nilai transaksi 20 hari min (Rp miliar)", 0.0, 10000.0, 10.0, step=1.0) * 1e9
    c["min_value_today"] = sb.number_input("Nilai transaksi hari ini min (Rp miliar)", 0.0, 10000.0, 10.0, step=1.0) * 1e9
    c["min_avg_volume"] = sb.number_input("Rata-rata volume 20 hari min (lembar)", 0, 10**10, DEFAULT_CRITERIA["min_avg_volume"], step=100_000)
    c["sma_period"] = sb.number_input("Periode SMA", 2, 200, DEFAULT_CRITERIA["sma_period"])
    c["need_bullish_candle"] = sb.checkbox("Candle hijau (open < close)", True)
    c["need_volume_up"] = sb.checkbox("Volume > volume kemarin", True)
    c["need_price_up"] = sb.checkbox("Close > close kemarin", True)
    c["need_above_sma"] = sb.checkbox("Close > SMA", True)
    sb.subheader("Target")
    sb.number_input("TP (%)", 0.1, 100.0, step=0.1, key="tp")
    sb.number_input("SL (%) — 0 = tanpa SL", 0.0, 50.0, step=0.5, key="sl")
    sb.number_input("Maksimal hari menahan (D+N)", 1, 30, key="hold")

sb.subheader("Backtest")
lookback = sb.number_input("Periode backtest (hari kalender)", 60, 1825, 730, step=30)
with sb.expander("Biaya"):
    bf = st.number_input("Fee beli (%)", 0.0, 2.0, 0.15, step=0.01)
    sf = st.number_input("Fee jual + pajak (%)", 0.0, 2.0, 0.25, step=0.01)
    slip = st.number_input("Slippage entry (%)", 0.0, 3.0, 0.0, step=0.05)
    split_k = st.number_input("Expectancy: separuh sisa dijual di High − k (%)", 0.5, 10.0, 2.0, step=0.5, key="splitk",
                              help="Dipakai untuk menghitung kolom Expectancy. Separuh posisi keluar di TP, separuh lagi di yang lebih rendah antara High maksimum − k% dan close hari terakhir (tidak pernah di bawah harga TP).")


def bt_params(tp, sl, hold) -> BacktestParams:
    return BacktestParams(tp_pct=tp, sl_pct=sl, hold_days=int(hold), buy_fee_pct=bf, sell_fee_pct=sf, slippage_pct=slip, split_k_pct=split_k)


# --------------------------------------------------------------------- data
prices = cached_prices(dm.cache_mtime(), tuple(tickers))
if not prices:
    st.info("Belum ada data. Klik **Perbarui data Yahoo** di sidebar (pertama kali butuh beberapa menit).")
    st.stop()

now = dt.datetime.now(WIB)
today = pd.Timestamp(now.date())
use_live = True
if any(df.index[-1] == today for df in prices.values()) and not market_is_final(now):
    use_live = st.toggle(
        "Pakai candle hari ini yang masih berjalan (untuk entry pre-closing)",
        value=True,
        help="Harga & volume belum final dan data Yahoo bisa tertunda ± 10 menit. "
        "Matikan untuk memakai hari bursa sebelumnya.",
    )
    if use_live:
        st.warning("⏱ Candle hari ini belum final. Sinyal dihitung dari harga sementara — "
                   "backtest memakai candle final, jadi hasil live bisa sedikit berbeda.")

if use_live:
    prices_view = prices
    latest = max(df.index[-1] for df in prices.values())
else:
    prices_view = {t: df[df.index < today] for t, df in prices.items()}
    latest = max(df.index[-1] for df in prices_view.values() if not df.empty)

chosen = st.date_input("Tanggal screener", value=latest.date(), max_value=latest.date())
all_dates = sorted({d for df in prices_view.values() for d in df.index[-400:]})
eff_candidates = [d for d in all_dates if d <= pd.Timestamp(chosen)]
if not eff_candidates:
    st.error("Tidak ada data pada atau sebelum tanggal itu.")
    st.stop()
effective = eff_candidates[-1]
if effective.date() != chosen:
    st.caption(f"{chosen} bukan hari bursa → memakai {effective.date()}.")
fetched, age = cache_age()
st.caption(
    f"Data terakhir di cache: {latest.date()} • {len(prices)} saham • "
    f"diunduh dari Yahoo pukul {fetched:%H:%M} WIB ({age:.0f} menit lalu). Yahoo sendiri menunda data IDX ± 10 menit."
)
live_open = use_live and latest == today and not market_is_final(now)
if live_open and age > 5:
    st.info(f"Data diunduh {age:.0f} menit lalu. Klik **Perbarui data lalu jalankan** supaya harga terbaru ikut terhitung.")

# --------------------------------------------------------------------- run
b1, b2, _ = st.columns([1, 1.3, 3])
run_click = b1.button("▶️ Jalankan Screener", type="primary")
if b2.button("🔄 Perbarui data lalu jalankan"):
    st.session_state["update_msg"] = do_update()
    st.session_state["pending_run"] = True
    st.rerun()

if run_click or st.session_state.pop("pending_run", False):
    if sel == ALL:
        strategies = [strategy_from_preset(p, None, bt_params(p.tp_pct, p.sl_pct, p.hold_days)) for p in PRESETS]
    elif preset is not None:
        strategies = [strategy_from_preset(preset, values, bt_params(st.session_state["tp"], st.session_state["sl"], st.session_state["hold"]))]
    else:
        cc = dict(crit)
        strategies = [Strategy("-", lambda d, _c=cc: signal_mask(d, _c),
                               bt_params(st.session_state["tp"], st.session_state["sl"], st.session_state["hold"]))]
    with st.spinner("Menghitung sinyal & backtest..."):
        cand, trades = run(prices_view, effective, strategies, int(lookback))
    st.session_state["res"] = dict(cand=cand, trades=trades, date=effective.date(), lookback=int(lookback))

res = st.session_state.get("res")
if res:
    cand, trades = res["cand"], res["trades"]
    st.subheader(f"Hasil screener {res['date']}")
    if cand.empty:
        st.warning("Tidak ada saham yang memenuhi kriteria pada tanggal ini.")
    else:
        merge = False
        if cand["Ticker"].duplicated().any():
            merge = st.checkbox(
                "Satu baris per saham (tampilkan paket peringkat terbaik; paket lain di kolom 'Paket lain')",
                value=True,
            )
        view = merge_duplicates(cand) if merge else cand
        if merge:
            st.success(f"{len(view)} saham lolos ({len(cand)} sinyal dari seluruh paket).")
        else:
            st.success(f"{len(view)} sinyal ditemukan.")
        show = view.copy()
        show["Kirim"] = False
        show = arrange_columns(show)
        edited = st.data_editor(
            show, hide_index=True,
            disabled=[x for x in show.columns if x != "Kirim"],
            column_config={
                "Harga": st.column_config.NumberColumn(format="%d"),
                "Bonus": st.column_config.TextColumn("Bonus", width="large"),
            },
        )
        st.caption(
            f"Winrate = persentase sinyal lampau saham itu (paket yang sama, {res['lookback']} hari ke belakang) "
            f"yang menyentuh TP dalam batas hari menahan; di bawah {MIN_SAMPLE} sinyal dianggap sampel kecil. "
            "Tanpa SL, trade yang tidak kena TP dihitung keluar di close hari terakhir (Expectancy sudah termasuk fee dan memakai skenario jual 50:50: separuh di TP, separuh di High − k% / close). "
            "CL berdasarkan support TF15 tidak bisa disimulasikan dengan data harian."
        )
        if st.button("📤 Kirim ke Telegram"):
            pick = edited[edited["Kirim"]]
            if pick.empty:
                st.warning("Centang minimal 1 saham pada kolom Kirim.")
            else:
                ok, err = send_telegram(format_telegram(pick))
                st.success("Terkirim ke Telegram.") if ok else st.error(f"Gagal kirim: {err}")

        lc1, lc2 = st.columns([1, 3])
        if lc1.button("💾 Catat sinyal ini ke log"):
            rows_ = sl.make_rows(cand, res["date"], dt.datetime.now(WIB))
            sl.save_log(sl.merge_logs(sl.load_log(), rows_))
            lc2.success(
                f"{len(rows_)} sinyal dicatat dengan harga saat ini. Catat saat pre-closing agar harga mendekati harga beli sebenarnya."
            )

        with st.expander("🤖 Ringkasan untuk AI (salin lalu tempel ke chat AI)"):
            a1, a2, a3, a4, a5, a6 = st.columns(6)
            max_pick = a1.number_input("Maks emiten dipilih", 1, 10, 4, key="ai_max")
            th = {
                "min_n": int(a2.number_input("Sinyal lalu min", 0, 500, 20, key="ai_minn")),
                "min_exp": a3.number_input("Expectancy min (%)", -5.0, 10.0, 0.3, step=0.1, key="ai_minexp"),
                "min_value": a4.number_input("Nilai transaksi min (Rp M)", 0.0, 10000.0, 20.0, step=5.0, key="ai_minval"),
                "big_move": a5.number_input("Naik harian waspada (%) — 0 = nonaktif", 0.0, 50.0, 0.0, step=1.0, key="ai_bigmove"),
                "reach": a6.number_input("Peluang sentuh TP min (%)", 30.0, 95.0, 60.0, step=5.0, key="ai_reach"),
                "split_k": split_k,
                "day_gap": 15,
            }
            res_date = pd.Timestamp(res["date"])
            live_ = res_date == today and not market_is_final(now)
            status = ("candle hari ini BELUM final, harga sementara; data Yahoo tertunda ± 10 menit"
                      if live_ else "candle final")
            hstats = {}
            if "MaxHigh" in trades.columns and not trades.empty:
                for (tk_, sc_), g_ in trades.groupby(["Ticker", "Screener"]):
                    mh = g_["MaxHigh"].dropna()
                    if len(mh):
                        hstats[(tk_.replace(".JK", ""), sc_)] = dict(
                            n=len(mh), p2=(mh >= 2).mean() * 100, p3=(mh >= 3).mean() * 100, med=float(mh.median()),
                            levels={x: (mh >= x).mean() * 100 for x in TP_GRID})
            text = build_ai_summary(view, date=res["date"], status=status, lookback=res["lookback"],
                                    fees=(bf, sf, slip), max_pick=int(max_pick), th=th, high_stats=hstats)
            st.caption("Klik ikon salin di pojok kanan atas kotak, lalu tempel ke chat. "
                       "Tambahkan screenshot chart/order book 2–3 saham yang lolos bila perlu.")
            try:
                st.code(text, language=None, wrap_lines=True)
            except TypeError:  # Streamlit lama tanpa wrap_lines
                st.code(text, language=None)

    if not trades.empty:
        if not cand.empty:
            with st.expander("📅 Winrate per hari — saham di hasil ini (riwayat saham itu sendiri)"):
                hari = {0: "Senin", 1: "Selasa", 2: "Rabu", 3: "Kamis", 4: "Jumat"}
                today_dow = pd.Timestamp(res["date"]).dayofweek
                pairs = set(zip(cand["Ticker"] + ".JK", cand["Screener"]))
                tt = trades[[(a_, b_) in pairs for a_, b_ in zip(trades["Ticker"], trades["Screener"])]].copy()
                tt["dow"] = pd.to_datetime(tt["Date"]).dt.dayofweek

                def cell(sub):
                    n = len(sub)
                    if n == 0:
                        return "-"
                    return f"{(sub['Outcome'] == 'TP').mean() * 100:.0f}% ({n})" + ("*" if n < 5 else "")

                rows = []
                for _, r_ in cand.iterrows():
                    sub = tt[(tt["Ticker"] == r_["Ticker"] + ".JK") & (tt["Screener"] == r_["Screener"])]
                    row = {"Screener": r_["Screener"], "Ticker": r_["Ticker"]}
                    for k, nm in hari.items():
                        row[nm + (" ◀ hari ini" if k == today_dow else "")] = cell(sub[sub["dow"] == k])
                    row["Semua hari"] = cell(sub)
                    rows.append(row)
                st.dataframe(pd.DataFrame(rows), hide_index=True)
                st.caption(
                    "Format: winrate (jumlah sinyal). Hari = hari saat sinyal muncul (kamu beli di close); dengan D+1, "
                    "sinyal Kamis diuji di hari Jumat dan sinyal Jumat diuji di hari Senin. Tanda * = kurang dari 5 sinyal, "
                    "jangan dipercaya. Riwayat satu saham biasanya hanya puluhan sinyal, jadi per hari tinggal beberapa — "
                    "pakai sebagai pertimbangan tambahan, bukan penentu."
                )
        if not cand.empty and "MaxHigh" in trades.columns:
            with st.expander("📈 Sebaran High maksimum — seberapa tinggi biasanya naik (saham di hasil ini)"):
                lv = [1.0, 1.5, 2.0, 3.0, 5.0]
                pairs2 = set(zip(cand["Ticker"] + ".JK", cand["Screener"]))
                t2 = trades[[(a_, b_) in pairs2 for a_, b_ in zip(trades["Ticker"], trades["Screener"])]]
                rows2 = []
                for _, r_ in cand.iterrows():
                    sub = t2[(t2["Ticker"] == r_["Ticker"] + ".JK") & (t2["Screener"] == r_["Screener"])]["MaxHigh"].dropna()
                    row = {"Screener": r_["Screener"], "Ticker": r_["Ticker"], "Sinyal lalu": len(sub)}
                    for x in lv:
                        row[f"High ≥ {x:g}% (%)"] = round((sub >= x).mean() * 100) if len(sub) else None
                    row["Median High maks (%)"] = round(float(sub.median()), 2) if len(sub) else None
                    row["Catatan"] = "" if len(sub) >= MIN_SAMPLE else "sampel kecil"
                    rows2.append(row)
                st.dataframe(pd.DataFrame(rows2), hide_index=True)
                st.caption(
                    "Persentase sinyal lampau saham itu (paket yang sama) yang High-nya mencapai level tersebut dari harga "
                    "entry, selama batas hari menahan. Ini batas atas teoretis: tidak ada yang bisa menjual tepat di "
                    "puncak, jadi jangan pakai sebagai perkiraan untung. Gunanya untuk melihat apakah TP bisa dinaikkan "
                    "(mis. kalau ≥1,5% sering tapi ≥3% jarang, target 3% akan sering gagal)."
                )
        with st.expander("Daftar transaksi backtest"):
            st.dataframe(trades)
            st.download_button("Unduh CSV", trades.to_csv(index=False).encode(), "trades.csv", "text/csv")


# ------------------------------------------------------------ catatan sinyal
with st.expander("📒 Catatan sinyal (forward test) — winrate aktual vs backtest"):
    up = st.file_uploader("Pulihkan log dari CSV (bila log hilang setelah reboot)", type="csv", key="log_up")
    if up is not None and st.button("Gabungkan CSV ke log"):
        sl.save_log(sl.merge_logs(sl.load_log(), pd.read_csv(up)))
        st.success("Log digabung.")
    log_ = sl.load_log()
    if log_.empty:
        st.info("Belum ada catatan. Setelah screener jalan (idealnya saat pre-closing), klik 'Catat sinyal ini ke log'. "
                "Hasil nyata dihitung otomatis setelah hari menahan lewat dan data diperbarui.")
    else:
        ev_ = sl.evaluate(log_, prices_view)
        sm_ = sl.summarize_log(ev_)
        if sm_.empty:
            st.info(f"{len(log_)} sinyal tercatat, belum ada yang selesai (menunggu hari berikutnya + perbarui data).")
        else:
            st.dataframe(sm_, hide_index=True)
            st.caption("Entry = harga saat dicatat; TP bila High hari-hari berikutnya menyentuh TP, selain itu keluar di close "
                       "hari terakhir; return belum termasuk fee. Kalau winrate aktual jauh di bawah backtest, "
                       "kemungkinan harga pre-closing lebih mahal dari harga close atau strategi overfit. "
                       "Butuh puluhan sinyal per paket sebelum angkanya bisa dipercaya.")
        st.caption("Isi kolom **Harga jual aktual** (harga saat kamu benar-benar menjual) lalu klik Simpan. Dari situ terlihat "
                   "rata-rata jualmu berapa poin di bawah High, yaitu nilai k yang sebenarnya untuk skenario 50:50 (bawaan 2).")
        ev_show = ev_.sort_values("Tanggal", ascending=False).reset_index(drop=True)
        edited_log = st.data_editor(ev_show, hide_index=True, key="log_editor",
                                    disabled=[c for c in ev_show.columns if c != "Harga jual aktual"])
        if st.button("Simpan harga jual"):
            sl.save_log(sl.update_sell_prices(log_, edited_log[sl.KEY + ["Harga jual aktual"]]))
            st.success("Tersimpan.")
        st.download_button("Unduh log CSV", log_.to_csv(index=False).encode(), "signal_log.csv", "text/csv")


# ------------------------------------------------------------ periksa saham
with st.expander("🔍 Periksa saham — kenapa lolos / tidak lolos"):
    names = [p.name for p in PRESETS]
    k1, k2 = st.columns([1, 2])
    code = k1.text_input("Kode saham", key="dbg_code", placeholder="mis. CSMI").strip().upper()
    pname = k2.selectbox("Paket", names, index=names.index(sel) if sel in names else 0, key="dbg_preset")
    if code:
        tkr = code if code.endswith(".JK") else code + ".JK"
        raw = prices_view.get(tkr)
        if raw is None or raw.loc[:effective].empty:
            st.warning(f"{tkr} tidak ada di data. Pastikan kodenya ada di Daftar saham lalu klik Perbarui data.")
        else:
            raw_cut = raw.loc[:effective]
            act = active_dates(prices_view)
            d = prepare(align(raw_cut, act[act <= effective]))
            pr = PRESET_BY_NAME[pname]
            vals = {**pr.defaults(), **(values if (preset is not None and preset.name == pname) else {})}
            zero60 = int((raw_cut["Volume"].tail(60) == 0).sum())
            st.caption(
                f"Data mentah Yahoo: {len(raw_cut)} baris, terakhir {raw_cut.index[-1].date()}. "
                f"Setelah disamakan dengan hari bursa: {len(d)} baris. "
                f"Hari volume 0 di 60 baris terakhir (data Yahoo): {zero60}."
            )
            if d.index[-1] != effective:
                st.warning(f"Tidak ada candle {effective.date()} untuk saham ini (suspend/libur) — tidak bisa jadi kandidat.")
            conds = pr.conditions(d, vals)
            tbl = pd.DataFrame(
                [{"Syarat": lbl, "Hasil": "✅" if bool(s_.iloc[-1]) else "❌"} for lbl, s_ in conds]
            )
            lolos = bool(tbl["Hasil"].eq("✅").all()) and d["Volume"].iloc[-1] > 0
            (st.success if lolos else st.error)(
                f"{code} {'LOLOS' if lolos else 'TIDAK lolos'} paket {pname} pada {d.index[-1].date()}"
                + ("" if d["Volume"].iloc[-1] > 0 else " (volume hari ini 0)")
            )
            st.dataframe(tbl, hide_index=True)
            show_cols = d[["Open", "High", "Low", "Close", "Volume"]].copy()
            for n_ in (5, 20, 50, 200):
                show_cols[f"SMA{n_}"] = d["Close"].rolling(n_).mean().round(1)
            st.caption("15 hari terakhir + rata-rata bergerak. Bandingkan SMA50/SMA200 dengan chart sekuritasmu.")
            st.dataframe(show_cols.tail(15).iloc[::-1])
