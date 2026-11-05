# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""build.py の変換を検査する。

このテストが見るのは形の移し替えと、venues.toml の当たり方だけである。規則 A の
閾値も AreaId の形式も `crates/konoyubi-core/` が canonical で、生成物は
`validate_area_table` と `AreaTable::from_json` を必ず通るため、ここへ写さない。
venues.toml の schema（必須キー・型・日付・site の重複）は extract.py が
canonical で、`test_extract.py` が見ている。ここへ写さない。
"""

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from build import (
    REPO_ROOT,
    main,
    会場の既知キー,
    会場定義の既定,
    会場定義を読む,
    上書きの既知キー,
    中間の既定,
    中間を読む,
    出力の既定,
    判定領域を作る,
    語彙テーブルを組み立てる,
    直列化する,
    環を語彙の形へ直す,
    組み立てエラー,
    既定の接尾辞,
    役割,
    座標の小数桁,
)

会場定義 = """
[[venue]]
site = "r1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"
exclude = ["w3"]

[venue.override.w2]
display_name = "西ホール"
osm_name_at_review = "西展示棟"
suffix = "北口"
"""


def 三角(経度: float, 緯度: float, 幅: float) -> list:
    """GeoJSON の閉じたリング。先頭と末尾が同じ点になる。"""
    return [
        [経度, 緯度],
        [経度 + 幅, 緯度],
        [経度, 緯度 + 幅],
        [経度, 緯度],
    ]


def 四角(経度: float, 緯度: float, 幅: float) -> list:
    """GeoJSON の閉じたリング。三角と頂点数が違う（頂点数の違いで外周と穴の取り違えを見分けるため）。

    外周と穴を同じ頂点数の図形で作ると、`部分[0]` を `部分[-1]` に
    取り違えても len(outer) / len(holes) が変わらず素通りする。
    """
    return [
        [経度, 緯度],
        [経度 + 幅, 緯度],
        [経度 + 幅, 緯度 + 幅],
        [経度, 緯度 + 幅],
        [経度, 緯度],
    ]


def 中間データ() -> dict:
    """extract.py が出す中間 GeoJSON を模したもの。

    Feature の並びを w10 / w2 / w3 / r1 にしてある。並べ替えの鍵が出す順
    （r1 / w2 / w10）と違う順序にしておかないと、末尾の並べ替えを外しても
    緑で通る。

    w3（連絡ブリッジ）を実在の Feature として置いてあるのは、実データの
    抽出（extract.py の `棟を選ぶ`）が exclude 対象を内包判定より前に落とすため
    本来なら中間データに現れない、という前提と矛盾するように見えるかもしれない。
    ここでの w3 は「venues.toml へ exclude を足したのに再抽出を忘れた」状態を
    模している。build.py はその状態でも w3 を語彙へ載せないための適用（skip）を
    残しており、この fixture はその適用がまさに働く形を確かめるためにある。
    exclude の当たり方（宣言した exclude が中間データに実在するか）の検査は
    build.py には無い。それを持つと、正しく再抽出されて w3 が中間データから
    消えた通常の状態で「exclude が当たっていない」と誤って落ちる。
    """
    return {
        "type": "FeatureCollection",
        "source": {"pbf": "x.osm.pbf", "md5": "0" * 32, "extracted_at": "2026-09-03"},
        "features": [
            {
                "type": "Feature",
                "id": "w10",
                "properties": {"role": "building", "osm_name": "東展示棟", "venue": "r1"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[三角(139.7950001234, 35.6299999876, 0.002)]],
                },
            },
            {
                "type": "Feature",
                "id": "w2",
                "properties": {"role": "building", "osm_name": "西展示棟", "venue": "r1"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [
                        [三角(139.790, 35.630, 0.002), 三角(139.7905, 35.6305, 0.0005)]
                    ],
                },
            },
            {
                "type": "Feature",
                "id": "w3",
                "properties": {"role": "building", "osm_name": "連絡ブリッジ", "venue": "r1"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[三角(139.799, 35.630, 0.0005)]],
                },
            },
            {
                "type": "Feature",
                "id": "r1",
                "properties": {"role": "site", "osm_name": "会場", "venue": "r1"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [
                        [三角(139.789, 35.628, 0.011)],
                        [三角(139.782, 35.628, 0.004)],
                    ],
                },
            },
        ],
    }


def 組み立てる(中間=None, toml文字列=None) -> dict:
    with tempfile.TemporaryDirectory() as 一時:
        パス = Path(一時) / "venues.toml"
        パス.write_text(会場定義 if toml文字列 is None else toml文字列, encoding="utf-8")
        return 語彙テーブルを組み立てる(
            中間データ() if 中間 is None else 中間, 会場定義を読む(パス)
        )


def 引く(テーブル: dict, 要素id: str) -> dict:
    """id で項目を引く。位置で引くと並べ替えの pin が他のテストへ漏れる。"""
    for 項目 in テーブル["items"]:
        if 項目["id"] == 要素id:
            return 項目
    raise AssertionError(f"{要素id} がテーブルに無い")


def ホールを足す(中間: dict, 要素id="w20", 親="w2", venue="r1", osm_name="東4ホール") -> dict:
    """中間へ hall の Feature を足して返す。`親` に None を渡すと parent の鍵を置かない。"""
    属性 = {"role": "hall", "osm_name": osm_name, "venue": venue}
    if 親 is not None:
        属性["parent"] = 親
    中間["features"].append(
        {
            "type": "Feature",
            "id": 要素id,
            "properties": 属性,
            "geometry": {
                "type": "MultiPolygon",
                "coordinates": [[四角(139.7902, 35.6302, 0.0003)]],
            },
        }
    )
    return 中間


class 座標の入れ替え(unittest.TestCase):
    def test_経度と緯度を取り違えない(self):
        # GeoJSON は [経度, 緯度]、語彙テーブルは {"lat": …, "lon": …} である。
        # 取り違えても validate_area_table は「日本の外にある」とは言わず、
        # 経度スケールが潰れた結果の PolygonTooSmall しか出ない。
        環 = 環を語彙の形へ直す(
            [[139.795, 35.63], [139.798, 35.63], [139.798, 35.632], [139.795, 35.63]],
            "w2",
        )

        self.assertEqual(環[0], {"lat": 35.63, "lon": 139.795})

    def test_閉じの重複を落とす(self):
        環 = 環を語彙の形へ直す(
            [[139.795, 35.63], [139.798, 35.63], [139.798, 35.632], [139.795, 35.63]],
            "w2",
        )

        self.assertEqual(len(環), 3)

    def test_小数七桁へ丸める(self):
        # 緯度は6桁丸めと7桁丸めで結果が変わる値を選ぶ
        # （python3 -c で確認済み。round(35.6312345678, 7) == 35.6312346、
        # round(35.6312345678, 6) == 35.631235）。
        環 = 環を語彙の形へ直す(三角(139.7950001234, 35.6312345678, 0.002), "w2")

        self.assertEqual(環[0], {"lat": 35.6312346, "lon": 139.7950001})

    def test_八桁目がちょうど五の境界を丸める(self):
        # round の half-even の向きを境界として pin する。
        # python3 -c で確認済み: round(35.12345675, 7) == 35.1234568
        # （7桁目の 7 は奇数なので偶数の 8 へ繰り上がる）、
        # round(35.12345625, 7) == 35.1234562（7桁目の 2 は偶数なので
        # そのまま）。どちらも 8 桁目がちょうど 5 の境界である。
        環 = 環を語彙の形へ直す(三角(139.0, 35.12345675, 0.001), "w2")
        self.assertEqual(環[0]["lat"], 35.1234568)

        環 = 環を語彙の形へ直す(三角(139.0, 35.12345625, 0.001), "w2")
        self.assertEqual(環[0]["lat"], 35.1234562)

    def test_負の座標も同じ桁数へ丸める(self):
        # 日本の会場には現れないが、`環を語彙の形へ直す` は座標系を
        # 仮定していないので境界として数える価値がある。
        環 = 環を語彙の形へ直す(三角(-139.7950001234, -35.6312345678, 0.002), "w2")

        self.assertEqual(環[0], {"lat": -35.6312346, "lon": -139.7950001})

    def test_高度つきの座標を拒む(self):
        # 3つ組が来たら黙って高度を緯度として読まない。
        with self.assertRaises(組み立てエラー):
            環を語彙の形へ直す(
                [
                    [139.795, 35.63, 4.0],
                    [139.798, 35.63, 4.0],
                    [139.798, 35.632, 4.0],
                    [139.795, 35.63, 4.0],
                ],
                "w2",
            )

    def test_閉じていないリングを拒む(self):
        with self.assertRaises(組み立てエラー):
            環を語彙の形へ直す(
                [[139.795, 35.63], [139.798, 35.63], [139.798, 35.632], [139.796, 35.63]],
                "w2",
            )

    def test_頂点が4未満のリングを拒む(self):
        # 06d-E1: 3点でも閉じ（先頭と末尾が同じ点）にしてある。閉じの検査より
        # 頂点数の検査が先に効いていることを、閉じたリングでも落ちることで見る。
        with self.assertRaises(組み立てエラー) as 捕捉:
            環を語彙の形へ直す(
                [[139.795, 35.63], [139.798, 35.63], [139.795, 35.63]], "w2"
            )
        self.assertIn("リングの頂点が", str(捕捉.exception))

    def test_座標がlistでもtupleでもないと拒む(self):
        # 06d-E2: 型チェック側だけを消す変異で赤くなるよう、len() が効かない
        # 値（float）を座標に置く。型チェックが無いと len(4.0) が TypeError に
        # なり、組み立てエラー にならない。
        with self.assertRaises(組み立てエラー) as 捕捉:
            環を語彙の形へ直す(
                [[139.795, 35.63], 4.0, [139.798, 35.63], [139.795, 35.63]], "w2"
            )
        self.assertIn("座標が2つ組でない", str(捕捉.exception))


class 判定領域(unittest.TestCase):
    def test_最初のリングが外周で残りが穴になる(self):
        # 外周（四角）と穴（三角）を非対称な頂点数にする。同じ頂点数の
        # 図形どうしだと `部分[0]` を `部分[-1]` に取り違えても件数だけでは
        # 見分けが付かない。内容そのものまで assertEqual で見る。
        外周座標 = 四角(139.79, 35.63, 0.002)
        穴座標 = 三角(139.7905, 35.6305, 0.0005)
        領域 = 判定領域を作る(
            {"type": "MultiPolygon", "coordinates": [[外周座標, 穴座標]]},
            "w2",
        )

        self.assertEqual(領域["kind"], "polygon")
        self.assertEqual(len(領域["parts"]), 1)
        self.assertEqual(領域["parts"][0]["outer"], 環を語彙の形へ直す(外周座標, "w2"))
        self.assertEqual(len(領域["parts"][0]["holes"]), 1)
        self.assertEqual(領域["parts"][0]["holes"][0], 環を語彙の形へ直す(穴座標, "w2"))
        # 06d 追加分: 上の2つの assertEqual は `環を語彙の形へ直す` を呼んで
        # 期待値を作る自己参照になっており、その関数の内部をどう壊しても両辺が
        # 同じように変わるため永久に緑になる（`環[:-1]` を `環` に変える変異でも
        # 落ちない）。ここは自己参照を経由しない literal な件数で外周4点・穴3点を
        # 主張する。四角と三角で頂点数を非対称にしてあるので、閉じの重複を落とす
        # 処理を丸ごと外すと 5点・4点になり、ここが赤くなる。
        self.assertEqual(len(領域["parts"][0]["outer"]), 4)
        self.assertEqual(len(領域["parts"][0]["holes"][0]), 3)

    def test_穴が無ければholesを出さない(self):
        領域 = 判定領域を作る(
            {"type": "MultiPolygon", "coordinates": [[三角(139.79, 35.63, 0.002)]]}, "w2"
        )

        self.assertNotIn("holes", 領域["parts"][0])

    def test_複数の部分を保つ(self):
        # 東京ビッグサイトの敷地は outer 2本である（architecture.md §11 項目35）。
        # 片方を落とすと会場の半分が消える。
        領域 = 判定領域を作る(
            {
                "type": "MultiPolygon",
                "coordinates": [[三角(139.79, 35.63, 0.002)], [三角(139.78, 35.63, 0.002)]],
            },
            "r1",
        )

        self.assertEqual(len(領域["parts"]), 2)

    def test_coordinatesがlistでないと拒む(self):
        # 06d-E3
        with self.assertRaises(組み立てエラー) as 捕捉:
            判定領域を作る({"type": "MultiPolygon", "coordinates": 1}, "w2")
        self.assertIn("coordinates を持たない", str(捕捉.exception))

    def test_空の部分を拒む(self):
        # 06d-E4
        with self.assertRaises(組み立てエラー) as 捕捉:
            判定領域を作る({"type": "MultiPolygon", "coordinates": [[]]}, "w2")
        self.assertIn("リングを持たない部分がある", str(捕捉.exception))

    def test_部分が1つも無いと拒む(self):
        # 06d-E5
        with self.assertRaises(組み立てエラー) as 捕捉:
            判定領域を作る({"type": "MultiPolygon", "coordinates": []}, "w2")
        self.assertIn("部分を1つも持たない", str(捕捉.exception))


class 組み立て(unittest.TestCase):
    def test_除外した棟が出ない(self):
        並び = [項目["id"] for 項目 in 組み立てる()["items"]]

        self.assertNotIn("w3", 並び)
        self.assertEqual(len(並び), 3)

    def test_中間データに存在しないexcludeでも組み立てが通る(self):
        # `extract.棟を選ぶ` / `extract.ホールを選ぶ` が exclude 対象を内包判定や
        # 親の当て込みより前に落とすため、
        # 正しく再抽出された中間データには exclude 対象が決して現れない。この
        # 状態（w3 が中間データに無い）は正常系であり、組み立てエラーにしては
        # いけない。`中間データ()`（w3 が居る「再抽出を忘れた」状態）と対になる
        # fixture で、2つの状態が両方 pin されて初めて exclude の適用が
        # 正しく設計どおりに動くことが分かる。
        中間 = 中間データ()
        中間["features"] = [f for f in 中間["features"] if f["id"] != "w3"]

        テーブル = 組み立てる(中間=中間)

        self.assertNotIn("w3", [項目["id"] for 項目 in テーブル["items"]])

    def test_項目を並べ替えの鍵で並べる(self):
        # 中間データの並びは w10 / w2 / w3 / r1 なので、並べ替えを外すと
        # この期待から外れる。文字列の辞書順なら w10 が w2 より前へ来る。
        並び = [項目["id"] for 項目 in 組み立てる()["items"]]

        self.assertEqual(並び, ["r1", "w2", "w10"])

    def test_敷地は親も接尾辞も持たない(self):
        敷地 = 引く(組み立てる(), "r1")

        self.assertNotIn("parent_id", 敷地)
        self.assertNotIn("suffix", 敷地)
        self.assertEqual(敷地["display_name"], "会場")

    def test_上書きの無い棟はosmの名前と既定の接尾辞を使う(self):
        棟 = 引く(組み立てる(), "w10")

        self.assertEqual(棟["display_name"], "東展示棟")
        self.assertEqual(棟["suffix"], 既定の接尾辞)
        self.assertEqual(棟["parent_id"], "r1")

    def test_上書きが表示名と接尾辞を差し替える(self):
        棟 = 引く(組み立てる(), "w2")

        self.assertEqual(棟["display_name"], "西ホール")
        self.assertEqual(棟["suffix"], "北口")

    def test_overrideがsuffixだけを指定すると表示名はosmへ落ちる(self):
        # 会場定義 の override は display_name と suffix を常に両方
        # 明示しているため、`上書き.display_name is None` の分岐が一度も
        # 実行されない。`extract.棟の上書き` の docstring が「未指定のまま
        # 持つ」と明記する部分指定を確かめる。
        toml文字列 = (
            会場定義
            + """
[venue.override.w10]
osm_name_at_review = "東展示棟"
suffix = "南口"
"""
        )
        棟 = 引く(組み立てる(toml文字列=toml文字列), "w10")

        self.assertEqual(棟["display_name"], "東展示棟")  # osm_name へ落ちる
        self.assertEqual(棟["suffix"], "南口")

    def test_overrideがdisplay_nameだけを指定すると接尾辞は既定へ落ちる(self):
        # 上と対になる分岐（`上書き.suffix is None`）を確かめる。
        toml文字列 = (
            会場定義
            + """
[venue.override.w10]
osm_name_at_review = "東展示棟"
display_name = "東ホール"
"""
        )
        棟 = 引く(組み立てる(toml文字列=toml文字列), "w10")

        self.assertEqual(棟["display_name"], "東ホール")
        self.assertEqual(棟["suffix"], 既定の接尾辞)  # 既定へ落ちる

    def test_当たらないoverrideを拒む(self):
        # override の書き損じは表示名が OSM の name へ静かに戻るだけで、
        # Rust 側のどの検査も赤くならない。ここが唯一の防壁である。
        with self.assertRaises(組み立てエラー):
            組み立てる(toml文字列=会場定義.replace("override.w2", "override.w999"))

    def test_宣言の無い会場を拒む(self):
        中間 = 中間データ()
        中間["features"][0]["properties"]["venue"] = "r999"

        with self.assertRaises(組み立てエラー):
            組み立てる(中間=中間)

    def test_中間に無い敷地を拒む(self):
        中間 = 中間データ()
        中間["features"] = [f for f in 中間["features"] if f["id"] != "r1"]

        with self.assertRaises(組み立てエラー):
            組み立てる(中間=中間)

    def test_役割にない値は拒む(self):
        # 定数の exact pin だけでは、`役割` が実際に判定に効いていることは
        # 分からない。`landmark`（§4.8.3 に実在する目印項目の役割）のような
        # 面項目でない role を通す fixture が組み立てエラーで拒まれることを見る。
        中間 = 中間データ()
        中間["features"][0]["properties"]["role"] = "landmark"

        with self.assertRaises(組み立てエラー):
            組み立てる(中間=中間)

    def test_geometryを持たないfeatureを拒む(self):
        # KeyError の traceback ではなく組み立てエラーで落とす。main が捕まえて
        # 非零を返せるのは組み立てエラーだけである。
        中間 = 中間データ()
        del 中間["features"][0]["geometry"]

        with self.assertRaises(組み立てエラー):
            組み立てる(中間=中間)

    def test_会場をまたいだoverrideの綴りを見逃さない(self):
        # 「使った override」を会場をまたいで1つの集合に貯めると、r1 が w2 の
        # override を消費した分で r2 の当たらない override（w2 は実際には r1 の
        # 棟で、r2 には属さない）まで「使われた」ことになり、綴りの誤りが素通り
        # する。会場が1つの間は発火しないので、ここで2つ置く。
        #
        # exclude 側ではなくこちらへ置くのは、build.py が exclude の当たり方を
        # もう検査しないため（会場定義()の中間データ()のコメントを参照）。
        # 使った上書き も (venue, 要素id) のタプルで貯める設計なので、
        # 同じ罠は override 側で踏む。
        中間 = 中間データ()
        中間["features"].append(
            {
                "type": "Feature",
                "id": "r2",
                "properties": {"role": "site", "osm_name": "別会場", "venue": "r2"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[三角(139.700, 35.600, 0.011)]],
                },
            }
        )
        二会場 = (
            会場定義
            + """
[[venue]]
site = "r2"
display_name = "別会場"
osm_name_at_review = "別会場"
reviewed = "2026-09-03"

[venue.override.w2]
display_name = "別ホール"
osm_name_at_review = "西展示棟"
"""
        )

        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=中間, toml文字列=二会場)
        # メッセージまで見ないと、r2 が exclude を省略していることに
        # 起因する別の raise（例えば「未知キー検出」の向きを反転した変異）が
        # 偶然パスしてしまい、意図した「override が当たっていない」検出が
        # 壊れていても気づけない。
        self.assertIn("override が当たっていない", str(捕捉.exception))

    def test_敷地のvenueが自分自身でないと拒む(self):
        # `extract.py` 側は常に自己参照（venue == 敷地自身の id）で
        # 構築するので実データでは到達しないが、手で編集された
        # intermediate.geojson に対する最後の防御である。venue が「別の
        # 実在する会場」を指す形にしないと、先行する「venue が venues.toml に
        # 無い」チェックの方が先に発火してしまう。
        中間 = 中間データ()
        中間["features"].append(
            {
                "type": "Feature",
                "id": "r2",
                "properties": {"role": "site", "osm_name": "別会場", "venue": "r1"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[三角(139.700, 35.600, 0.011)]],
                },
            }
        )
        二会場 = (
            会場定義
            + """
[[venue]]
site = "r2"
display_name = "別会場"
osm_name_at_review = "別会場"
reviewed = "2026-09-03"
"""
        )

        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=中間, toml文字列=二会場)
        self.assertIn("venue が自分自身でない", str(捕捉.exception))

    def test_featureがオブジェクトでないと拒む(self):
        # 06d-E6: Feature の型検査は 会場表 に触れる前の1本目のループで完結する
        # ので、最小の直呼びで足りる。
        with self.assertRaises(組み立てエラー) as 捕捉:
            語彙テーブルを組み立てる({"features": [123]}, {})
        self.assertIn("Feature がオブジェクトでない", str(捕捉.exception))

    def test_idの無いfeatureを拒む(self):
        # 06d-E7
        with self.assertRaises(組み立てエラー) as 捕捉:
            語彙テーブルを組み立てる({"features": [{"id": None}]}, {})
        self.assertIn("id を持たない Feature がある", str(捕捉.exception))

    def test_idが重複すると拒む(self):
        # 06d-E8: 件数の増減ではなく 組み立てエラー が上がることを主張する。
        # 複製は他の全ガードを通り抜けられる正常な内容にしてあるので、id の
        # 重複検査を外すと後勝ちで黙って上書きされ、例外そのものが飛ばなくなる。
        中間 = 中間データ()
        重複 = copy.deepcopy(中間["features"][0])  # w10
        重複["properties"]["osm_name"] = "東展示棟にせもの"
        中間["features"].append(重複)

        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=中間)
        self.assertIn("id w10 の Feature が2件ある", str(捕捉.exception))

    def test_propertiesがオブジェクトでないと拒む(self):
        # 06d-E9: w10 は E6〜E8 を素通りする正常な id を持つので、この feature が
        # properties の型検査で単独に止まる。
        中間 = 中間データ()
        中間["features"][0]["properties"] = "not-a-dict"

        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=中間)
        self.assertIn("w10 が properties を持たない", str(捕捉.exception))

    def test_osm_nameが空だと拒む(self):
        # 06d-E10
        中間 = 中間データ()
        中間["features"][0]["properties"]["osm_name"] = None

        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=中間)
        self.assertIn("w10 が osm_name を持たない", str(捕捉.exception))

    def test_ホールは親の棟をparent_idに持ち既定の接尾辞を使う(self):
        テーブル = 組み立てる(中間=ホールを足す(中間データ()))
        ホール = 引く(テーブル, "w20")

        self.assertEqual(ホール["parent_id"], "w2")
        self.assertEqual(ホール["display_name"], "東4ホール")
        self.assertEqual(ホール["suffix"], "周辺")
        self.assertEqual(list(ホール), ["id", "shape", "parent_id", "display_name", "suffix"])
        self.assertEqual([項目["id"] for 項目 in テーブル["items"]], ["r1", "w2", "w10", "w20"])

    def test_ホールがparentを持たなければ拒む(self):
        # 鍵が無い形に加え、空文字と文字列でない値も同じ文言で拒む。
        for 親 in (None, "", 5):
            with self.subTest(親=親):
                with self.assertRaises(組み立てエラー) as 捕捉:
                    組み立てる(中間=ホールを足す(中間データ(), 親=親))
                self.assertIn("ホール w20 が parent を持たない", str(捕捉.exception))

    def test_ホールの親が中間に無ければ拒む(self):
        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=ホールを足す(中間データ(), 親="w99"))
        self.assertIn("ホール w20 の親 w99 が中間データに無い", str(捕捉.exception))

    def test_ホールの親が棟でなければ拒む(self):
        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=ホールを足す(中間データ(), 親="r1"))
        self.assertIn("ホール w20 の親 r1 の role が building でない: 'site'", str(捕捉.exception))

    def test_ホールの親が別の会場なら拒む(self):
        中間 = 中間データ()
        中間["features"] += [
            {
                "type": "Feature",
                "id": "r2",
                "properties": {"role": "site", "osm_name": "別会場", "venue": "r2"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[三角(139.700, 35.600, 0.011)]],
                },
            },
            {
                "type": "Feature",
                "id": "w6",
                "properties": {"role": "building", "osm_name": "別の棟", "venue": "r2"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[三角(139.700, 35.600, 0.002)]],
                },
            },
        ]
        二会場 = (
            会場定義
            + """
[[venue]]
site = "r2"
display_name = "別会場"
osm_name_at_review = "別会場"
reviewed = "2026-09-03"
"""
        )

        with self.assertRaises(組み立てエラー) as 捕捉:
            組み立てる(中間=ホールを足す(中間, 親="w6", venue="r1"), toml文字列=二会場)
        self.assertIn(
            "ホール w20 の親 w6 の venue が 'r2' でホールの 'r1' と違う", str(捕捉.exception)
        )

    def test_excludeに挙げたホールは出ない(self):
        toml文字列 = 会場定義.replace('exclude = ["w3"]', 'exclude = ["w3", "w20"]')

        テーブル = 組み立てる(中間=ホールを足す(中間データ()), toml文字列=toml文字列)

        self.assertNotIn("w20", [項目["id"] for 項目 in テーブル["items"]])

    def test_親がexcludeに挙がったホールは出ない(self):
        # w3 は中間に残っている除外した棟（`中間データ()` の「再抽出を忘れた」形）。
        # 棟を落としてホールだけを残すと、親を持たないホールが語彙に載る。
        テーブル = 組み立てる(中間=ホールを足す(中間データ(), 親="w3"))

        self.assertNotIn("w20", [項目["id"] for 項目 in テーブル["items"]])

    def test_親がexcludeに挙がり中間に無いホールも出ない(self):
        # 正しく再抽出されて親が中間から消えた形。親の exclude を実在より前に見ないと
        # 「親が中間データに無い」で落ちる。
        toml文字列 = 会場定義.replace('exclude = ["w3"]', 'exclude = ["w3", "w99"]')

        テーブル = 組み立てる(中間=ホールを足す(中間データ(), 親="w99"), toml文字列=toml文字列)

        self.assertNotIn("w20", [項目["id"] for 項目 in テーブル["items"]])

    def test_ホールにもoverrideが効く(self):
        toml文字列 = (
            会場定義
            + """
[venue.override.w20]
display_name = "東4"
osm_name_at_review = "東4ホール"
suffix = "付近"
"""
        )

        ホール = 引く(組み立てる(中間=ホールを足す(中間データ()), toml文字列=toml文字列), "w20")

        self.assertEqual(ホール["display_name"], "東4")
        self.assertEqual(ホール["suffix"], "付近")


class キュレーションの読み込み(unittest.TestCase):
    """venues.toml のうち build.py が唯一の検査である層を見る。

    必須キー・型・reviewed の日付・site の重複は extract.会場一覧を読む が見る。
    ここへ写すと venues.toml の schema が2箇所になる。
    """

    def 読む(self, 本文: str) -> dict:
        with tempfile.TemporaryDirectory() as 一時:
            パス = Path(一時) / "venues.toml"
            パス.write_text(本文, encoding="utf-8")
            return 会場定義を読む(パス)

    def test_siteで引ける表にする(self):
        会場表 = self.読む(会場定義)

        self.assertEqual(set(会場表), {"r1"})
        self.assertEqual(会場表["r1"]["exclude"], ["w3"])
        self.assertEqual(set(会場表["r1"]["override"]), {"w2"})

    def test_知らないキーを拒む(self):
        # overide のような綴り間違いは、テーブルごと無視されて表示名が OSM の
        # name へ静かに戻る。extract.py は dict.get で読むので気づかない。
        with self.assertRaises(組み立てエラー):
            self.読む(会場定義.replace("reviewed =", "reviwed ="))

    def test_未知キー検出の向きが逆でも拒む(self):
        # `set(表) - 会場の既知キー` を `会場の既知キー - set(表)`
        # （本来の目的と逆）へ変異させても、単一会場で既知キーを全部埋めた
        # fixture は差が0件になり無反応になる。既知キーを全部（exclude /
        # override も空で）明示したうえで余分な1キーだけを足し、逆方向の
        # 変異では raise すら起きないことをメッセージまで見て確かめる。
        本文 = """
[[venue]]
site = "r1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"
exclude = []
override = {}
extra_key = "z"
"""
        with self.assertRaises(組み立てエラー) as 捕捉:
            self.読む(本文)
        self.assertIn("extra_key", str(捕捉.exception))

    def test_知らないoverrideのキーを拒む(self):
        with self.assertRaises(組み立てエラー):
            self.読む(会場定義.replace("suffix =", "sufix ="))

    def test_overrideが偽値な誤り型でも拒む(self):
        # crit-2: `表.get("override") or {}` は override が falsy
        # （[] / false / 0 / ""）なとき、直後の isinstance(dict) へ到達する前に
        # {} へ差し替わり検査を素通りする。[venue.override.w2] のような表記を
        # 使わず、トップレベルの override キーへ直接空リストを渡す。
        本文 = """
[[venue]]
site = "r1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"
override = []
"""
        with self.assertRaises(組み立てエラー):
            self.読む(本文)

    def test_excludeとoverrideの重なりを拒む(self):
        with self.assertRaises(組み立てエラー):
            self.読む(会場定義.replace('exclude = ["w3"]', 'exclude = ["w2", "w3"]'))

    def test_site自身のexcludeを拒む(self):
        with self.assertRaises(組み立てエラー):
            self.読む(会場定義.replace('exclude = ["w3"]', 'exclude = ["r1", "w3"]'))

    def test_壊れたtomlを拒む(self):
        with self.assertRaises(組み立てエラー):
            self.読む("[[venue]\n")

    def test_無いファイルを拒む(self):
        with self.assertRaises(組み立てエラー):
            会場定義を読む(Path("/nonexistent/venues.toml"))

    def test_不正なutf8バイト列を拒む(self):
        # 不正な UTF-8 バイト列を持つ入力ファイルのテストが1件も無い。
        # `except (tomllib.TOMLDecodeError, UnicodeDecodeError)` から
        # UnicodeDecodeError を外しても、他のテストは誰もこの経路を通らないため
        # 全件緑で通る。
        with tempfile.TemporaryDirectory() as 一時:
            パス = Path(一時) / "venues.toml"
            パス.write_bytes(b"site = \"r1\"\n\xff\xfe\x00\x01")
            with self.assertRaises(組み立てエラー):
                会場定義を読む(パス)

    def test_venueテーブルが無いと拒む(self):
        # 06d-E11: [[venue]] キー自体が無い状態。この検査は
        # extract.会場一覧を読む を呼ぶ前の自前チェックなので、SystemExit には
        # 化けない。
        with self.assertRaises(組み立てエラー) as 捕捉:
            self.読む('reviewed = "2026-09-03"\n')
        self.assertIn("[[venue]] を1件も持たない", str(捕捉.exception))

    def test_venue要素が表でないと拒む(self):
        # 06d-E12: [[venue]] 構文は要素を必ず表にするので、素の配列で崩す。
        with self.assertRaises(組み立てエラー) as 捕捉:
            self.読む("venue = [1, 2, 3]\n")
        self.assertIn("[[venue]] が表になっていない", str(捕捉.exception))

    def test_override要素が表でないと拒む(self):
        # 06d-E13: [venue.override.<id>] 構文は値を必ず表にするので、
        # [venue.override] の直下キーへ文字列を置いて崩す。
        本文 = """
[[venue]]
site = "r1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"

[venue.override]
w2 = "not-a-dict"
"""
        with self.assertRaises(組み立てエラー) as 捕捉:
            self.読む(本文)
        self.assertIn("[venue.override.w2] が表になっていない", str(捕捉.exception))

    def test_excludeもoverrideも持たない最小構成を読める(self):
        # 会場定義 の唯一の会場は exclude も override も必ず持つため、
        # `表.get("override") or {}` を（既定値へ直した後も既定引数を）
        # 外しても、override を1つも持たない会場が一度も読まれない。
        本文 = """
[[venue]]
site = "r9"
display_name = "最小会場"
osm_name_at_review = "最小会場"
reviewed = "2026-09-03"
"""
        会場表 = self.読む(本文)

        self.assertEqual(会場表["r9"]["exclude"], [])
        self.assertEqual(会場表["r9"]["override"], {})


class 中間の読み込み(unittest.TestCase):
    def 書いて読む(self, 中身: str):
        with tempfile.TemporaryDirectory() as 一時:
            パス = Path(一時) / "intermediate.geojson"
            パス.write_text(中身, encoding="utf-8")
            return 中間を読む(パス)

    def test_featurecollectionでない入力を拒む(self):
        with self.assertRaises(組み立てエラー):
            self.書いて読む('{"type": "Feature", "features": []}')

    def test_featureが零件の入力を拒む(self):
        # 空の中間から空のテーブルが出ると、Rust 側の検査は違反 0 件で通る。
        # 生成の側で落とさないと「見ていない」が「健全」に見える。
        with self.assertRaises(組み立てエラー):
            self.書いて読む('{"type": "FeatureCollection", "features": []}')

    def test_無いファイルを拒む(self):
        with self.assertRaises(組み立てエラー):
            中間を読む(Path("/nonexistent/intermediate.geojson"))

    def test_不正なutf8バイト列を拒む(self):
        # venues.toml 側と対になる。`except (json.JSONDecodeError,
        # UnicodeDecodeError)` から UnicodeDecodeError を外しても他のテストは
        # 全件緑で通る。
        with tempfile.TemporaryDirectory() as 一時:
            パス = Path(一時) / "intermediate.geojson"
            パス.write_bytes(b'{"type": "FeatureCollection", "features": [\xff\xfe]}')
            with self.assertRaises(組み立てエラー):
                中間を読む(パス)

    def test_壊れたjsonを拒む(self):
        with self.assertRaises(組み立てエラー):
            self.書いて読む("{")

    def test_オブジェクトでないjsonを拒む(self):
        with self.assertRaises(組み立てエラー):
            self.書いて読む("[]")


class 名前の突き合わせ(unittest.TestCase):
    def 組み立てて警告を取る(self, 中間) -> str:
        捕捉 = io.StringIO()
        with contextlib.redirect_stderr(捕捉):
            組み立てる(中間=中間)
        return 捕捉.getvalue()

    def test_一致していれば警告を出さない(self):
        self.assertEqual(self.組み立てて警告を取る(中間データ()), "")

    def test_敷地の名前が変わると警告する(self):
        中間 = 中間データ()
        中間["features"][3]["properties"]["osm_name"] = "東京国際展示場"

        警告 = self.組み立てて警告を取る(中間)

        self.assertIn("r1", 警告)
        self.assertIn("東京国際展示場", 警告)

    def test_上書きした棟の名前が変わると警告する(self):
        中間 = 中間データ()
        中間["features"][1]["properties"]["osm_name"] = "西展示棟2"

        self.assertIn("w2", self.組み立てて警告を取る(中間))

    def test_上書きの無い棟は警告しない(self):
        # 上書きの無い棟は表示名を OSM から取るので、改名は追随するだけで
        # 記録との食い違いにならない。
        中間 = 中間データ()
        中間["features"][0]["properties"]["osm_name"] = "東展示棟2"

        self.assertEqual(self.組み立てて警告を取る(中間), "")


class 直列化(unittest.TestCase):
    def test_出力を固定する(self):
        # 字下げ幅・キーの順序・非 ASCII の扱い・末尾の改行をまとめて pin する。
        # verify_area_table_rebuild.py の byte 一致検査はこの4つの上に立つ。
        テーブル = {
            "items": [
                {
                    "id": "w2",
                    "shape": {
                        "kind": "polygon",
                        "parts": [{"outer": [{"lat": 35.63, "lon": 139.795}]}],
                    },
                    "parent_id": "w1",
                    "display_name": "東ホール",
                    "suffix": "周辺",
                }
            ]
        }
        期待 = (
            "{\n"
            '  "items": [\n'
            "    {\n"
            '      "id": "w2",\n'
            '      "shape": {\n'
            '        "kind": "polygon",\n'
            '        "parts": [\n'
            "          {\n"
            '            "outer": [\n'
            "              {\n"
            '                "lat": 35.63,\n'
            '                "lon": 139.795\n'
            "              }\n"
            "            ]\n"
            "          }\n"
            "        ]\n"
            "      },\n"
            '      "parent_id": "w1",\n'
            '      "display_name": "東ホール",\n'
            '      "suffix": "周辺"\n'
            "    }\n"
            "  ]\n"
            "}\n"
        )

        self.assertEqual(直列化する(テーブル), 期待)

    def test_同じ入力から同じバイト列が出る(self):
        一回目 = 直列化する(組み立てる())
        二回目 = 直列化する(組み立てる())

        self.assertEqual(一回目.encode("utf-8"), 二回目.encode("utf-8"))


class コマンド(unittest.TestCase):
    def test_指定した先へ書き出す(self):
        with tempfile.TemporaryDirectory() as 一時:
            中間 = Path(一時) / "intermediate.geojson"
            中間.write_text(json.dumps(中間データ()), encoding="utf-8")
            venues = Path(一時) / "venues.toml"
            venues.write_text(会場定義, encoding="utf-8")
            出力 = Path(一時) / "area-table.json"

            誤り = io.StringIO()
            with contextlib.redirect_stderr(誤り):
                コード = main(
                    [
                        "--intermediate",
                        str(中間),
                        "--venues",
                        str(venues),
                        "--out",
                        str(出力),
                    ]
                )

            self.assertEqual(コード, 0)
            self.assertEqual(出力.read_text(encoding="utf-8"), 直列化する(組み立てる()))
            # stderr へ出る件数の正しさを誰も見ていなかった。この値は組み立ての
            # たびに標準エラーへ出るので、間違っていると読む側が黙って誤った数を
            # 受け取る。
            件数 = len(組み立てる()["items"])
            self.assertIn(f"{出力} へ {件数} 件を書いた", 誤り.getvalue())

    def test_標準出力へ出す(self):
        # verify_area_table_rebuild.py の byte 一致検査はこの経路で生成物を受け取る。--out - を
        # 一度も通さないと、契約として挙げた入口が実行されないまま残る。
        with tempfile.TemporaryDirectory() as 一時:
            中間 = Path(一時) / "intermediate.geojson"
            中間.write_text(json.dumps(中間データ()), encoding="utf-8")
            venues = Path(一時) / "venues.toml"
            venues.write_text(会場定義, encoding="utf-8")
            捕捉 = io.StringIO()
            誤り = io.StringIO()

            with contextlib.redirect_stdout(捕捉), contextlib.redirect_stderr(誤り):
                コード = main(
                    ["--intermediate", str(中間), "--venues", str(venues), "--out", "-"]
                )

            self.assertEqual(コード, 0)
            self.assertEqual(捕捉.getvalue(), 直列化する(組み立てる()))
            # 標準出力は生成物だけになる。件数の行も警告も標準エラーへ出す。
            self.assertEqual(誤り.getvalue(), "")

    def test_読めない入力では非零を返す(self):
        with tempfile.TemporaryDirectory() as 一時:
            出力 = Path(一時) / "area-table.json"

            with contextlib.redirect_stderr(io.StringIO()):
                コード = main(
                    [
                        "--intermediate",
                        str(Path(一時) / "no.geojson"),
                        "--venues",
                        str(Path(一時) / "no.toml"),
                        "--out",
                        str(出力),
                    ]
                )

            self.assertEqual(コード, 1)
            # 失敗したのに前回の生成物が残る形にしない。
            self.assertFalse(出力.exists())

    def test_書き出せない先では非零を返す(self):
        # crit-1 / prem-3: `Path(...).write_text` は try の圏外にあり、無い
        # ディレクトリを --out に渡すと生の traceback で終わっていた。他の
        # 失敗経路と同じ NG: ... + 非零へ揃える。
        with tempfile.TemporaryDirectory() as 一時:
            中間 = Path(一時) / "intermediate.geojson"
            中間.write_text(json.dumps(中間データ()), encoding="utf-8")
            venues = Path(一時) / "venues.toml"
            venues.write_text(会場定義, encoding="utf-8")
            出力 = Path(一時) / "無いディレクトリ" / "area-table.json"

            誤り = io.StringIO()
            with contextlib.redirect_stderr(誤り):
                コード = main(
                    [
                        "--intermediate",
                        str(中間),
                        "--venues",
                        str(venues),
                        "--out",
                        str(出力),
                    ]
                )

            self.assertEqual(コード, 1)
            self.assertIn("NG:", 誤り.getvalue())
            self.assertFalse(出力.exists())


class 定数(unittest.TestCase):
    # 同じファイルの関数からしか参照されない定数は、値を変えても
    # 参照する側のテストが定数を経由している限り全件緑で通る。値を固定する。

    def test_既定の接尾辞は周辺である(self):
        self.assertEqual(既定の接尾辞, "周辺")

    def test_座標の小数桁は七である(self):
        self.assertEqual(座標の小数桁, 7)

    def test_venuesの既知キーを固定する(self):
        # 知らないキーを見る一覧が canonical なので、値そのものを置く。
        # 一覧へ overide を足しても綴りの検査は素通りするだけで、挙動を見る
        # テストは緑のまま残る。
        self.assertEqual(
            会場の既知キー,
            {"site", "display_name", "osm_name_at_review", "reviewed", "exclude", "override"},
        )
        self.assertEqual(上書きの既知キー, {"display_name", "osm_name_at_review", "suffix"})

    def test_役割はsiteとbuildingとhallの3つである(self):
        # `landmark`(§4.8.3 に実在する目印項目の役割)へ広げても、
        # ここが import して pin していなければ他のテストは全件緑で通る。
        self.assertEqual(役割, {"site", "building", "hall"})

    def test_既定のパスを固定する(self):
        # 出力の既定は just vocab-build の書き先を決める唯一の値である。
        self.assertEqual(中間の既定.parts[-3:], ("tools", "area-vocab", "intermediate.geojson"))
        self.assertEqual(会場定義の既定.parts[-3:], ("tools", "area-vocab", "venues.toml"))
        self.assertEqual(出力の既定.parts[-2:], ("public", "area-table.json"))

    def test_REPO_ROOTはリポジトリの根である(self):
        # `.parts[-3:]` / `.parts[-2:]` は末尾しか見ないので、
        # 基点そのものが1段ずれても検出できない。test_fetch.py の
        # test_REPO_ROOTはリポジトリの根である と同じ形で、根からの相対で一意に
        # 決まるファイルの存在を見る。
        self.assertTrue((REPO_ROOT / "public" / "area-table.json").is_file())


if __name__ == "__main__":
    unittest.main()
