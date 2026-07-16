"""STAC カタログ / コレクションメタデータの取得ヘルパー。

コレクション JSON は
``https://s3.ap-northeast-1.wasabisys.com/je-pds/cog/v1/<ID>/collection.json``
から直接取得できる(カタログ全体を辿る必要がない)。データセット検索
(list_datasets)のみ、jaxa-earth の STAC 走査を用いる。
"""

from __future__ import annotations

import functools
import requests

# コレクション JSON の直接 URL ベース(STAC v1 / COG)
COLLECTION_BASE = "https://s3.ap-northeast-1.wasabisys.com/je-pds/cog/v1/"

# 主要データセットの参照情報。units はいずれも jaxa-earth パッケージが COG
# メタデータから読む cinfo.unit を実測で確認済み(推測ではない)。
CURATED = {
    "JAXA.EORC_GSMaP_standard.Gauge.00Z-23Z.v6_daily": {
        "short": "GSMaP",
        "band": "PRECIP",
        "unit": "mm/hr",
        "note": (
            "GSMaP 日次降水。値は日平均降水強度[mm/hr]。"
            "日積算量[mm/day]は 値×24。地上雨量計補正版。"
        ),
    },
    "JAXA.G-Portal_GCOM-C.SGLI_standard.L3-LST.daytime.v3_global_daily": {
        "short": "GCOM-C LST",
        "band": "LST",
        "unit": "Kelvin",
        "note": (
            "地表面温度(LST)。地表面の温度であり気温ではない。"
            "単位ケルビン(°C = K − 273.15)。雲により欠測(NaN)が生じる。"
            "API配信グリッドは約2.8km(1/40°, COG実測)。"
            "STAC citation の『1/24 deg』は実グリッドと不一致(信頼性低)。"
        ),
    },
    "JAXA.G-Portal_GCOM-C.SGLI_standard.L3-NDVI.daytime.v3_global_half-monthly": {
        "short": "GCOM-C NDVI",
        "band": "NDVI",
        "unit": "NA (無次元)",
        "note": (
            "正規化植生指数(NDVI, 概ね 0〜1 の無次元)。"
            "API配信グリッドは約2.8km(1/40°, COG実測)のため圃場単位ではなく"
            "地域傾向を表す。雲欠測(NaN)あり。"
            "STAC citation の『1/24 deg』および description の『Land surface temperature』"
            "表記は当該コレクションの記載誤り(citation の分解能表記は信頼性低)。"
        ),
    },
    "JAXA.EORC_ALOS.PRISM_AW3D30.v4.1_global": {
        "short": "ALOS AW3D30 DSM",
        "band": "DSM",
        "unit": "m",
        "note": (
            "数値表層モデル(標高[m])。時間変化しない静的データ"
            "(2024年4月公開 / Version 4.1)。水平分解能 約30m。"
        ),
    },
    "JAXA.G-Portal_GCOM-W.AMSR2_standard.L3-SMC.daytime.v3_global_daily": {
        "short": "GCOM-W SMC",
        "band": "SMC",
        "unit": "%",
        "note": (
            "土壌水分量(体積含水率[%])。マイクロ波観測のため雲を透過。"
            "分解能 約11km(0.1°)で地域スケール。"
        ),
    },
}


@functools.lru_cache(maxsize=256)
def get_collection_json(dataset_id: str) -> dict:
    """コレクション JSON を直接取得(15分プロセス内キャッシュ)。"""
    url = f"{COLLECTION_BASE}{dataset_id}/collection.json"
    r = requests.get(url, timeout=30)
    if r.status_code != 200:
        raise ValueError(
            f"dataset_id '{dataset_id}' のコレクション情報を取得できません "
            f"(HTTP {r.status_code})。ID が正しいか list_datasets で確認してください。"
        )
    return r.json()


def parse_metadata(dataset_id: str) -> dict:
    """コレクション JSON を get_dataset_info 用の構造に整形する。"""
    j = get_collection_json(dataset_id)
    s = j.get("summaries", {})

    ppu_max = _first(s.get("je:ppu_max"))
    pixel_deg = (1.0 / ppu_max) if ppu_max else None
    # 緯度方向 1度 ≈ 111.32km を基準にした概算(魚沼付近の経度方向は約0.8倍)
    pixel_m = round(pixel_deg * 111320) if pixel_deg else None

    temporal = j.get("extent", {}).get("temporal", {}).get("interval", [[None, None]])
    t_start, t_end = temporal[0][0], temporal[0][1]
    is_static = t_end is not None  # 継続観測データは end=null、静的データは閉区間

    sources = s.get("je:sources", [{}])
    citation = sources[0].get("citation") if sources else None
    doi = sources[0].get("doi") if sources else None

    assets = j.get("assets", {})
    bands = list(assets.keys())

    curated = CURATED.get(dataset_id, {})
    short = curated.get("short") or (j.get("keywords") or ["データ"])[0]

    return {
        "dataset_id": dataset_id,
        "title": j.get("title"),
        "description": (j.get("description") or "")[:500],
        "bands": bands,
        "primary_band": curated.get("band") or (bands[0] if bands else None),
        "unit": curated.get("unit"),
        "unit_source": "jaxa-earth cinfo.unit (COG埋め込み)実測確認" if curated.get("unit") else "未確認(COG取得時に判定)",
        "resolution": {
            "ppu_max": ppu_max,
            "pixel_degree": round(pixel_deg, 6) if pixel_deg else None,
            "pixel_meter_approx": pixel_m,
            "source": "STAC je:ppu_max (1度あたりピクセル数)",
            "note": _resolution_note(dataset_id, citation),
        },
        "temporal": {
            "start": t_start,
            "end": t_end,
            "is_static": is_static,
            "date_format": _first(s.get("je:stac_date_format")),
        },
        "platform": _first(s.get("platform")),
        "instrument": _first(s.get("instrument")),
        "license": j.get("license"),
        "providers": [
            {"name": p.get("name"), "roles": p.get("roles")}
            for p in j.get("providers", [])
        ],
        "citation": citation,
        "doi": doi,
        "credit": build_credit(short),
        "usage_note": curated.get("note"),
        "epsg": _first(s.get("je:epsg")),
    }


def _resolution_note(dataset_id: str, citation: str | None) -> str | None:
    """分解能に関する注記。GCOM-C LST/NDVI は citation の分解能表記が実グリッドと異なる。"""
    if "GCOM-C" in dataset_id and ("LST" in dataset_id or "NDVI" in dataset_id):
        return (
            "API配信グリッドは COG 実測で 1/40°(0.025°, 90°タイル=3600px, ModelPixelScale=0.025)。"
            "citation の『1/24 deg』は実グリッドと不一致で信頼性が低い(ppu_max/COG 実測値を優先)。"
        )
    return None


def build_credit(short_name: str) -> dict:
    """規約に沿ったクレジット表記例を返す。"""
    return {
        "data": f"Credit: {short_name} (JAXA)",
        "api": "Image: Created using the JAXA Earth API",
        "terms": (
            "JAXA Earth 研究データ利用規約に従う。商用利用可(同規約適用データ)。"
            "各データセットの詳細ライセンスは STAC の license/providers に定義。"
        ),
    }


# --------------------------------------------------------------------------------
# データセット検索(list_datasets)
# --------------------------------------------------------------------------------
_CATALOG_CACHE: list[str] | None = None


def _load_all_ids() -> list[str]:
    """STAC カタログ全走査で全コレクション ID を取得(初回のみ、プロセス内キャッシュ)。"""
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        from jaxa.earth import je

        icl = je.ImageCollectionList(ssl_verify=True)
        icl.filter_name(keywords=[])  # 空キーワードで全件走査 → stac_collections を充填
        _CATALOG_CACHE = list(icl.stac_collections.id)
    return _CATALOG_CACHE


def list_datasets(keyword: str | None = None, limit: int = 40) -> dict:
    """データセットを検索する。keyword 省略時は主要データセットを返す。"""
    if not keyword:
        return {
            "mode": "curated",
            "note": "keyword を指定すると STAC カタログ全体を検索します。",
            "datasets": [
                {"dataset_id": k, "short": v["short"], "band": v["band"], "unit": v["unit"]}
                for k, v in CURATED.items()
            ],
        }

    tokens = [t for t in keyword.replace(",", " ").split() if t]
    all_ids = _load_all_ids()
    matched = [
        i for i in all_ids
        if all(tok.lower() in i.lower() for tok in tokens)
    ]
    total = len(matched)
    return {
        "mode": "search",
        "keyword": keyword,
        "total": total,
        "returned": min(total, limit),
        "datasets": [{"dataset_id": i} for i in matched[:limit]],
    }


def _first(v):
    if isinstance(v, list):
        return v[0] if v else None
    return v
