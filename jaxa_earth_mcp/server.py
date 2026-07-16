"""FastMCP サーバー本体。JAXA Earth API を 4 つの MCP ツールとして公開する。

起動:  python -m jaxa_earth_mcp.server   (stdio トランスポート)
"""

from __future__ import annotations

import os

from mcp.server.fastmcp import FastMCP

from . import catalog, core

# 既定の対象地点(新潟県魚沼地域の水稲圃場)
DEFAULT_LAT = 37.2250
DEFAULT_LON = 138.9689

# 画像出力先(環境変数で上書き可)
OUTPUTS_DIR = os.environ.get("JAXA_MCP_OUTPUTS", os.path.abspath("outputs"))

mcp = FastMCP("jaxa-earth")


@mcp.tool()
def list_datasets(keyword: str | None = None) -> dict:
    """JAXA Earth API のデータセットを検索する。

    keyword を省略すると主要データセット(降水/地表面温度/植生/地形/土壌水分)を返す。
    keyword を与えると STAC カタログ全体を ID 部分一致で検索する
    (例: "GSMaP", "GCOM-C LST", "AW3D30")。
    """
    return catalog.list_datasets(keyword)


@mcp.tool()
def get_dataset_info(dataset_id: str) -> dict:
    """データセットの詳細情報を返す。

    分解能(ppu_max / ピクセル度・メートル概算)、提供期間、静的判定、単位、
    出典(citation/DOI)、ライセンス、クレジット表記例("Credit: <名> (JAXA)")、
    利用上の注意(気温ではない/雲欠測/分解能の粒度など)を含む。
    """
    return catalog.parse_metadata(dataset_id)


@mcp.tool()
def get_point_timeseries(
    dataset_id: str,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """地点の時系列(日付・値の配列＋基本統計)を返す。

    lat/lon 省略時は魚沼(37.2250, 138.9689)。日付は YYYY-MM-DD。
    - bbox はデータセットの分解能に応じて自動拡張し領域平均を返す。
    - 期間が 100 日を超える場合は内部で自動分割し結合する。
    - 静的データ(DSM 等)は日付を無視して単発取得する。
    - 雲欠測は value=null(NaN)のまま返し、補間しない。
    """
    return core.get_point_timeseries(dataset_id, lat, lon, start_date, end_date)


@mcp.tool()
def get_area_image(
    dataset_id: str,
    bbox: list[float],
    date: str,
) -> dict:
    """指定領域・日付の PNG を outputs/ に保存し、保存パス等を返す。

    bbox=[min_lon, min_lat, max_lon, max_lat]、date=YYYY-MM-DD。
    静的データは date を無視して当該データを描画する。
    """
    return core.get_area_image(dataset_id, bbox, date, outputs_dir=OUTPUTS_DIR)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
