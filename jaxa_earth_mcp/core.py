"""地点時系列・領域画像の取得ロジック(jaxa-earth のラッパー)。

Phase 0 の実測で確定した仕様を反映:
- 粗い分解能ほど bbox を広げないと空取得になる → ppu_max から動的に算出
- 日次データは 1 リクエスト最大 100 日 → 90 日ごとに自動分割して結合
- 静的データ(DSM 等)は日付範囲を無視して単発取得
- 雲欠測は NaN のまま返す(補間しない)
"""

from __future__ import annotations

import calendar
import contextlib
import os
import sys
from datetime import datetime, timedelta

import numpy as np

from . import catalog

# 日付分割の 1 チャンク最大日数(API 制約 100 日に対する安全マージン)
CHUNK_DAYS = 90
# bbox 自動拡張パラメータ(Phase 0 実測でチューニング)
COVER_HALF_PIXELS = 3.0   # 中心から片側何ピクセル分を含めるか
MIN_HALF_DEG = 0.01       # 高分解能データの点近傍の下限(約1km)
MAX_HALF_DEG = 0.5        # 上限


@contextlib.contextmanager
def _quiet():
    """jaxa-earth の進捗 print を stdout(MCP プロトコル)から stderr へ退避。"""
    with contextlib.redirect_stdout(sys.stderr):
        yield


def bbox_for_point(lat: float, lon: float, ppu_max: int | None) -> dict:
    """分解能(ppu_max)に応じて点まわりの bbox を動的に決める。

    pixel_deg = 1/ppu_max。粗い(=pixel_deg 大)ほど half を広げる。
    5km 級(ppu_max=10, pixel≈0.1°)→ half≈0.3°、
    高分解能(DSM 30m)→ 下限に張り付き点に近い。固定値ではない。
    """
    if not ppu_max:
        half = 0.1
        pixel_deg = None
    else:
        pixel_deg = 1.0 / ppu_max
        half = min(max(pixel_deg * COVER_HALF_PIXELS, MIN_HALF_DEG), MAX_HALF_DEG)
    bbox = [lon - half, lat - half, lon + half, lat + half]
    return {"bbox": bbox, "half_deg": round(half, 4), "pixel_deg": pixel_deg, "ppu": ppu_max}


def split_date_range(start: str, end: str, max_days: int = CHUNK_DAYS) -> list[tuple[str, str]]:
    """[start, end](YYYY-MM-DD)を max_days 以下のチャンクに分割。"""
    s = datetime.strptime(start, "%Y-%m-%d")
    e = datetime.strptime(end, "%Y-%m-%d")
    if e < s:
        raise ValueError(f"end_date({end})が start_date({start})より前です。")
    chunks = []
    cur = s
    while cur <= e:
        ce = min(cur + timedelta(days=max_days - 1), e)
        chunks.append((cur.strftime("%Y-%m-%d"), ce.strftime("%Y-%m-%d")))
        cur = ce + timedelta(days=1)
    return chunks


def _norm_date(s: str) -> str:
    """'2026-04/01/' -> '2026-04-01'、'2024-04/' -> '2024-04'。"""
    return s.strip("/").replace("/", "-")


def _iso(day: str, end: bool = False) -> str:
    return f"{day}T23:59:59" if end else f"{day}T00:00:00"


def _resolve_single_date_dlim(dataset_id: str, date: str) -> list[str]:
    """該当日を含む月の観測日を走査し、最も近い観測日の tight な dlim を返す。

    filter_date のみ実行(ラスタは取得しない)ため軽量。日次/半月/月次を
    問わず、実在する観測日だけを対象に最近傍を選ぶ。
    """
    from jaxa.earth import je

    ym = date[:7]
    last = calendar.monthrange(int(ym[:4]), int(ym[5:7]))[1]
    probe_dlim = [_iso(f"{ym}-01"), _iso(f"{ym}-{last:02d}", end=True)]
    with _quiet():
        probe = je.ImageCollection(collection=dataset_id, ssl_verify=True).filter_date(dlim=probe_dlim)
    avail = [_norm_date(x) for x in probe.stac_date.id]
    if not avail:
        raise RuntimeError(f"{ym} に {dataset_id} の観測データがありません。")
    chosen = avail[_nearest_index(avail, date)]
    if len(chosen) >= 10:  # YYYY-MM-DD(日付精度)
        return [_iso(chosen), _iso(chosen, end=True)]
    # YYYY-MM(月次)
    clast = calendar.monthrange(int(chosen[:4]), int(chosen[5:7]))[1]
    return [_iso(f"{chosen}-01"), _iso(f"{chosen}-{clast:02d}", end=True)]


def _fetch_chunk(dataset_id, band, dlim, ppu, bbox):
    """1 チャンクを取得し (dates, means, unit) を返す。"""
    from jaxa.earth import je

    with _quiet():
        data = (
            je.ImageCollection(collection=dataset_id, ssl_verify=True)
            .filter_date(dlim=dlim)
            .filter_resolution(ppu=ppu)
            .filter_bounds(bbox=bbox)
            .select(band=band)
            .get_images()
        )
        proc = je.ImageProcess(data).calc_spatial_stats()
    means = np.asarray(proc.timeseries["mean"], dtype=float).ravel()
    dates = [_norm_date(x) for x in data.stac_date.id]
    cinfo = getattr(data, "cinfo", None)
    unit = None
    if cinfo is not None and len(cinfo) > 0:
        unit = getattr(cinfo[0], "unit", None)
    return dates, means, unit


def get_point_timeseries(dataset_id, lat=37.2250, lon=138.9689,
                         start_date=None, end_date=None):
    """地点(既定=魚沼)の時系列を返す。日付・値の配列＋基本統計。"""
    meta = catalog.parse_metadata(dataset_id)
    band = meta["primary_band"]
    ppu_max = meta["resolution"]["ppu_max"]
    box = bbox_for_point(lat, lon, ppu_max)
    is_static = meta["temporal"]["is_static"]

    dates: list[str] = []
    values: list[float] = []
    unit = meta["unit"]
    warnings: list[str] = []

    if is_static:
        # 静的データ: ユーザ日付を無視し、データセットの提供期間で単発取得
        dlim = [_iso(meta["temporal"]["start"][:10]),
                _iso(meta["temporal"]["end"][:10], end=True)]
        d, m, u = _fetch_chunk(dataset_id, band, dlim, ppu_max, box["bbox"])
        dates, values, unit = d, m.tolist(), (u or unit)
        warnings.append("静的データのため start_date/end_date は無視しました。")
    else:
        if not start_date or not end_date:
            raise ValueError("時系列データには start_date と end_date(YYYY-MM-DD)が必要です。")
        chunks = split_date_range(start_date, end_date)
        if len(chunks) > 1:
            warnings.append(
                f"期間が長いため {len(chunks)} 回に自動分割して取得・結合しました"
                f"(API 制約: 1 リクエスト最大 100 日)。"
            )
        for cs, ce in chunks:
            dlim = [_iso(cs), _iso(ce, end=True)]
            try:
                d, m, u = _fetch_chunk(dataset_id, band, dlim, ppu_max, box["bbox"])
            except Exception as ex:  # noqa: BLE001
                msg = str(ex)
                if "No date list found" in msg:
                    warnings.append(f"{cs}〜{ce}: 該当データなし(観測なし/未提供)。")
                    continue
                raise  # それ以外の失敗はそのまま返す(握りつぶさない)
            dates.extend(d)
            values.extend(m.tolist())
            if u:
                unit = u

    arr = np.asarray(values, dtype=float)
    finite = arr[np.isfinite(arr)]
    stats = {
        "count": int(arr.size),
        "missing": int(np.count_nonzero(~np.isfinite(arr))),
        "mean": _r(np.nanmean(arr)) if finite.size else None,
        "min": _r(np.nanmin(arr)) if finite.size else None,
        "max": _r(np.nanmax(arr)) if finite.size else None,
    }
    # 降水強度[mm/hr]の単純合計は時間軸が欠落し物理的に無意味なため stats.sum は持たない。
    # GSMaP 日次(mm/hr = 日平均降水強度)の場合のみ、正しい日積算量[mm]に換算して返す。
    derived = _precip_accumulation(dates, arr, unit)
    return {
        "dataset_id": dataset_id,
        "band": band,
        "unit": unit,
        "unit_note": meta["usage_note"],
        "point": {"lat": lat, "lon": lon},
        "aggregation": {
            "bbox": [round(v, 4) for v in box["bbox"]],
            "half_deg": box["half_deg"],
            "ppu": ppu_max,
            "note": (
                "分解能に応じて点まわりを bbox 集約した領域平均値。"
                "欠測は NaN(null)のまま(補間なし)。"
            ),
        },
        "series": [
            {"date": d, "value": (None if not np.isfinite(v) else _r(v))}
            for d, v in zip(dates, values)
        ],
        "stats": stats,
        "derived": derived,
        "credit": meta["credit"],
        "warnings": warnings,
    }


def get_area_image(dataset_id, bbox, date, outputs_dir="outputs", cmap=None):
    """領域 PNG を outputs/ に保存しパスを返す。bbox=[minlon,minlat,maxlon,maxlat]。"""
    from jaxa.earth import je

    meta = catalog.parse_metadata(dataset_id)
    band = meta["primary_band"]
    ppu_max = meta["resolution"]["ppu_max"]

    if meta["temporal"]["is_static"]:
        dlim = [_iso(meta["temporal"]["start"][:10]),
                _iso(meta["temporal"]["end"][:10], end=True)]
    else:
        # データセットの時間分解能(日次/半月/月次)は date_format から判別できない
        # (半月データも "YYYY-MM/DD" 表記)。そこで該当日を含む月の観測日を軽量に
        # 走査(ラスタ未取得)し、要求日に最も近い観測日を選んで単発取得する。
        dlim = _resolve_single_date_dlim(dataset_id, date)

    # 画像用 ppu: ネイティブ上限だが過大なピクセル数を避けるため上限を設ける
    span = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
    ppu = ppu_max or 10
    if span * ppu > 1500:  # 1辺 1500px 目安に制限
        ppu = max(1, int(1500 / span))
        ppu = min(ppu, ppu_max or ppu)

    default_cmap = {"NDVI": "ndvi"}.get(band, "turbo")
    with _quiet():
        data = (
            je.ImageCollection(collection=dataset_id, ssl_verify=True)
            .filter_date(dlim=dlim)
            .filter_resolution(ppu=ppu)
            .filter_bounds(bbox=bbox)
            .select(band=band)
            .get_images()
        )
        proc = je.ImageProcess(data).show_images(cmap=cmap or default_cmap, output="png_buffer")

    buffers = getattr(proc, "png_buffers", None)
    img_dates = [_norm_date(x) for x in data.stac_date.id]
    if not buffers or not any(buffers):
        raise RuntimeError("画像バッファを取得できませんでした(該当期間にデータなしの可能性)。")

    # 複数枚返った場合は要求日に最も近い観測を選ぶ
    idx = _nearest_index(img_dates, date)

    cinfo = getattr(data, "cinfo", None)
    img_unit = getattr(cinfo[idx], "unit", meta["unit"]) if cinfo is not None and len(cinfo) else meta["unit"]

    os.makedirs(outputs_dir, exist_ok=True)
    date_tag = img_dates[idx].replace("-", "")
    fname = f"{band}_{date_tag}.png".replace(" ", "_")
    path = os.path.abspath(os.path.join(outputs_dir, fname))
    with open(path, "wb") as f:
        f.write(buffers[idx])

    return {
        "dataset_id": dataset_id,
        "band": band,
        "unit": img_unit,
        "date": img_dates[idx],
        "bbox": bbox,
        "ppu": ppu,
        "image_path": path,
        "credit": meta["credit"],
    }


def _precip_accumulation(dates, arr, unit):
    """降水強度[mm/hr]の日次データを日積算量[mm]へ換算して返す。

    根拠: GSMaP 日次は「その日の時間平均降水量[mm/h]」であり、日積算量[mm]を
    得るには 24 を掛ける(JAXA GSMaP FAQ Q4 に明記)。
    https://sharaku.eorc.jaxa.jp/GSMaP/faq/GSMaP_faq04.html
    """
    if (unit or "").lower().replace(" ", "") not in ("mm/hr", "mm/h"):
        return None
    daily_mm = arr * 24.0
    finite = daily_mm[np.isfinite(daily_mm)]
    return {
        "quantity": "daily_precipitation_accumulation",
        "unit": "mm/day",
        "conversion": "各日の値[mm/hr] × 24h",
        "source": "JAXA GSMaP FAQ Q4 (https://sharaku.eorc.jaxa.jp/GSMaP/faq/GSMaP_faq04.html)",
        "series_mm": [
            {"date": d, "value_mm": (None if not np.isfinite(v) else _r(v))}
            for d, v in zip(dates, daily_mm)
        ],
        "total_mm_estimated": _r(np.nansum(daily_mm)) if finite.size else None,
        "note": (
            "降水は日積算量[mm]で扱うのが物理的に正しい。生値[mm/hr]の単純合計は"
            "時間軸が欠落するため用いないこと。欠測日は積算から除外(補間なし)。"
        ),
    }


def _nearest_index(dates: list[str], target: str) -> int:
    """dates(YYYY-MM-DD / YYYY-MM)から target(YYYY-MM-DD)に最も近い添字を返す。"""
    def to_day(s: str) -> datetime:
        s = s if len(s) >= 10 else f"{s}-01"
        return datetime.strptime(s[:10], "%Y-%m-%d")

    t = to_day(target)
    return min(range(len(dates)), key=lambda i: abs((to_day(dates[i]) - t).days))


def _r(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(f):
        return None
    return round(f, 4)
