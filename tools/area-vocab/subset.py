#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""会場の周りだけを切り出した小さい pbf を作る。キュレーションの反復用。

全国 pbf（2.34 GiB）での `extract.py` は 28 分・peak RSS 約 5.4 GiB かかる。
語彙の問いはどれも会場の周りに閉じているので、敷地の外接矩形へ余白を足した
矩形で切り出せば同じ答えが数秒で出る。実測では 28 分が 2.7 秒になった。

**切り出した pbf は生成物の入力にしない。** 使うのは変異注入と、規則 B / 規則 A の
判断を反復する局面だけである。追跡する中間 GeoJSON は全国 pbf から作る。誤って
切り出した側の中間をコミットしても `scripts/verify_area_vocab_pin.py` が
`source.pbf` の綴り（`japan-YYMMDD.osm.pbf`）で弾くので、汚染は CI で止まる。

矩形は中間 GeoJSON の敷地から導く。したがって **中間にまだ無い会場は覆えない。**
会場を足すときは全国 pbf で1回抽出を回し、その後の反復にこれを使うこと。

必要なもの: osmium-tool（`brew install osmium-tool`）。
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

# 度。緯度でおよそ 2.2 km。敷地に内包されうる要素は敷地の外接矩形の内側にしか
# 無いので余白は本来 0 でよいが、relation の member と、敷地から一部がはみ出す
# 要素（連絡ブリッジは 42.5% 外）を巻き込むために取ってある。
既定の余白 = 0.02


def 落とす(理由: str) -> NoReturn:
    print(f"NG: {理由}", file=sys.stderr)
    sys.exit(1)


def 環を歩く(幾何):
    """MultiPolygon の全頂点を返す。

    Polygon は受けない。`extract.特徴を作る` は敷地も棟も必ず MultiPolygon で書き、
    `verify_area_vocab_pin.py` が MultiPolygon 以外の中間を落とすので、受ける分岐を
    置いても一度も実行されない。実行されない経路は検証もされないまま残るので置かない。
    来ないはずのものが来たら、黙って通すのではなくここで落とす。
    """
    型 = 幾何.get("type")
    if 型 != "MultiPolygon":
        落とす(f"敷地の幾何が MultiPolygon でない: {型}")
    for 多角形 in 幾何.get("coordinates"):
        for 環 in 多角形:
            yield from 環


def 敷地の矩形を作る(文書: dict, 余白: float) -> list:
    """中間 GeoJSON の敷地ごとに、余白を足した外接矩形を返す。"""
    矩形 = []
    for 特徴 in 文書.get("features", []):
        if 特徴.get("properties", {}).get("role") != "site":
            continue
        経度, 緯度 = zip(*環を歩く(特徴["geometry"]))
        矩形.append(
            {
                "output": f'{特徴["id"]}.osm.pbf',
                "bbox": {
                    "left": round(min(経度) - 余白, 6),
                    "bottom": round(min(緯度) - 余白, 6),
                    "right": round(max(経度) + 余白, 6),
                    "top": round(max(緯度) + 余白, 6),
                },
            }
        )
    if not 矩形:
        落とす("中間 GeoJSON に role=site の要素が1件も無い")
    return 矩形


def 走らせる(引数一覧: list) -> None:
    """外部コマンドを回し、失敗を黙って通さない。

    `check=True` だけだと標準エラーが呼び出し側へ出ないまま例外の文字列に化ける。
    osmium の診断は原因の特定に要るので、そのまま流す。
    """
    結果 = subprocess.run(引数一覧)
    if 結果.returncode != 0:
        落とす(f"{引数一覧[0]} が exit {結果.returncode} で失敗した: {' '.join(引数一覧)}")


def main() -> None:
    p = argparse.ArgumentParser(description="会場の周りだけを切り出した pbf を作る")
    p.add_argument("--pbf", required=True, type=Path, help="全国の pbf")
    p.add_argument(
        "--intermediate",
        type=Path,
        default=Path(__file__).resolve().parent / "intermediate.geojson",
    )
    p.add_argument("--out", type=Path, default=Path(".cache/osm/subset/venues.osm.pbf"))
    p.add_argument("--margin", type=float, default=既定の余白, help="矩形へ足す余白（度）")
    引数 = p.parse_args()

    if shutil.which("osmium") is None:
        落とす("osmium が無い。brew install osmium-tool を先に済ませること")
    if not 引数.pbf.is_file():
        落とす(f"{引数.pbf} が無い")
    if not 引数.intermediate.is_file():
        落とす(f"{引数.intermediate} が無い。先に全国 pbf で抽出を回すこと")

    文書 = json.loads(引数.intermediate.read_text(encoding="utf-8"))
    矩形 = 敷地の矩形を作る(文書, 引数.margin)

    作業場 = 引数.out.parent
    作業場.mkdir(parents=True, exist_ok=True)
    切り出し = [作業場 / m["output"] for m in 矩形]
    if 引数.out in 切り出し:
        # 名前がぶつかると merge の入力が自分自身になり、2回目以降が壊れる。
        落とす(f"--out が敷地ごとの切り出しと同じ名前を指している: {引数.out}")

    設定のパス = 作業場 / "extracts.json"
    設定のパス.write_text(
        json.dumps({"directory": str(作業場), "extracts": 矩形}, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    print(f"敷地 {len(矩形)} 件ぶんの矩形を書いた: {設定のパス}", file=sys.stderr)

    # smart は multipolygon relation の member を欠けさせない。complete_ways だと
    # 敷地 relation の環が切れうるので、切り出した側だけ形が変わる。
    走らせる(
        [
            "osmium", "extract",
            "-c", str(設定のパス),
            "--strategy=smart",
            "--overwrite",
            str(引数.pbf),
        ]
    )
    走らせる(
        ["osmium", "merge", "--overwrite", "-o", str(引数.out)]
        + [str(p_) for p_ in 切り出し]
    )

    print(f"書き出した: {引数.out}（{引数.out.stat().st_size:,} B）", file=sys.stderr)
    print(
        "この pbf で作った中間はコミットしないこと。"
        "反復用であって、追跡する中間は全国 pbf から作る",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
