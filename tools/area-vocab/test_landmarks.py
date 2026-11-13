# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""tools/area-vocab/landmarks.py の、osmium を起動しない層を検査する。

osmium-tool も全国の pbf も要らない。抽出（`抽出する`）は `走らせる` に呼び出しの argv を
記録して終了コードを返す関数を差し、プロセスを起動せずに argv と出典の書き出しを見る。
組み立て（`main(["build", ...])`）は一時ディレクトリに候補の geojsonseq・source.json・
会場の表・除外の一覧を書いて通しで回す。

期待値は literal で持ち、対象の関数や定数から作らない。面積と重心の期待は
`111_132.0` と `math.cos` からテストの中で計算する。SystemExit を見るテストは
標準エラーの全文まで照合する。
"""

import contextlib
import hashlib
import io
import json
import math
import subprocess
import tempfile
import unittest
from pathlib import Path

import landmarks

緯度1度 = 111_132.0

# `tags-filter` に渡す式。(要素, キー) で畳み、初出の順に並ぶ。
期待の式 = [
    "nwr/railway=station,halt",
    "nwr/shop=mall,department_store",
    "nwr/leisure=stadium,sports_centre,park",
    "nwr/tourism=attraction,museum,viewpoint,zoo,aquarium,theme_park,gallery,artwork",
    "nwr/place=square",
    "nwr/highway=pedestrian",
    "nwr/historic=monument",
    "n/highway=traffic_signals,crossing",
    "n/junction=yes",
]

出典 = {
    "pbf": "japan-260901.osm.pbf",
    "md5": "0123456789abcdef0123456789abcdef",
    "extracted_at": "2026-11-09",
}

# `断片を組む` の素材と、その断片ごとの項目行。見出しのハッシュの期待もここから出す。
振り分けの素材 = ("n9", "n13", "n10", "w4", "r8", "n5")
振り分けの期待 = [
    '["r8","X","周辺",35.0,139.0,80]\n["w4","X","周辺",35.0,139.0,80]\n',
    '["n13","X","周辺",35.0,139.0,80]\n["n5","X","周辺",35.0,139.0,80]\n["n9","X","周辺",35.0,139.0,80]\n',
    '["n10","X","周辺",35.0,139.0,80]\n',
    "",
]


def 点(id, 緯度, 経度, **タグ):
    return {
        "type": "Feature",
        "id": id,
        "properties": タグ,
        "geometry": {"type": "Point", "coordinates": [経度, 緯度]},
    }


def 環(緯度, 経度, 辺_度):
    """左下の隅と1辺の長さ（度）から、閉じた正方形の環を作る。"""
    return [
        [経度, 緯度],
        [経度 + 辺_度, 緯度],
        [経度 + 辺_度, 緯度 + 辺_度],
        [経度, 緯度 + 辺_度],
        [経度, 緯度],
    ]


def 正方形(id, 緯度, 経度, 辺_度, **タグ):
    return {
        "type": "Feature",
        "id": id,
        "properties": タグ,
        "geometry": {"type": "Polygon", "coordinates": [環(緯度, 経度, 辺_度)]},
    }


def 項(id, 名前="渋谷駅", 接尾辞="前", 北_m=0.0, 半径=80, 面か=False):
    """南北の距離（m）で置いた項目。経度は固定なので距離は緯度の差だけで決まる。"""
    return landmarks.項目(
        id=id,
        display_name=名前,
        suffix=接尾辞,
        lat=35.0 + 北_m / 緯度1度,
        lon=139.0,
        radius_m=半径,
        面か=面か,
    )


class 定数(unittest.TestCase):
    def test_断片の数を固定する(self):
        self.assertEqual(landmarks.LANDMARK_SHARD_COUNT, 4)

    def test_座標の桁と緯度1度の距離を固定する(self):
        self.assertEqual(landmarks.目印の座標の桁, 5)
        self.assertEqual(landmarks.緯度1度の距離_m, 111_132.0)

    def test_既定の半径を固定する(self):
        self.assertEqual(
            landmarks.既定の半径_m,
            {
                "駅": 100,
                "公園": 80,
                "観光名所": 80,
                "商業施設": 80,
                "スポーツ施設": 80,
                "広場": 60,
                "像": 20,
                "交差点": 30,
            },
        )
        self.assertEqual(set(landmarks.既定の半径_m), {c.種類 for c in landmarks.許可リスト})

    def test_まとめる距離と半径の上限と断片の上限を固定する(self):
        self.assertEqual(landmarks.二重の計上をまとめる距離_m, 300)
        self.assertEqual(landmarks.半径の上限_m, 1000)
        self.assertEqual(landmarks.断片の大きさの上限, 26_214_400)


class tags_filterの式(unittest.TestCase):
    def test_許可リストから式を組む(self):
        self.assertEqual(landmarks.tags_filterの式(), 期待の式)


class 種類を決める(unittest.TestCase):
    def test_許可リストの各値を種類へ写す(self):
        点でも面でも = [
            ({"railway": "station"}, "駅"),
            ({"railway": "halt"}, "駅"),
            ({"shop": "mall"}, "商業施設"),
            ({"shop": "department_store"}, "商業施設"),
            ({"leisure": "stadium"}, "スポーツ施設"),
            ({"leisure": "sports_centre"}, "スポーツ施設"),
            ({"tourism": "attraction"}, "観光名所"),
            ({"tourism": "museum"}, "観光名所"),
            ({"tourism": "viewpoint"}, "観光名所"),
            ({"tourism": "zoo"}, "観光名所"),
            ({"tourism": "aquarium"}, "観光名所"),
            ({"tourism": "theme_park"}, "観光名所"),
            ({"tourism": "gallery"}, "観光名所"),
            ({"leisure": "park"}, "公園"),
            ({"place": "square"}, "広場"),
            ({"tourism": "artwork", "artwork_type": "statue"}, "像"),
            ({"tourism": "artwork", "artwork_type": "sculpture"}, "像"),
            ({"historic": "monument"}, "像"),
        ]
        for タグ, 期待 in 点でも面でも:
            for 面か in (False, True):
                with self.subTest(タグ=タグ, 面か=面か):
                    self.assertEqual(landmarks.種類を決める(タグ, 面か), 期待)
        with self.subTest(タグ="highway=pedestrian の面"):
            self.assertEqual(
                landmarks.種類を決める({"highway": "pedestrian", "area": "yes"}, True), "広場"
            )
        for タグ in ({"highway": "traffic_signals"}, {"highway": "crossing"}, {"junction": "yes"}):
            with self.subTest(タグ=タグ):
                self.assertEqual(landmarks.種類を決める(タグ, False), "交差点")

    def test_値の単位で拾いキーだけでは拾わない(self):
        for タグ in (
            {"historic": "memorial"},
            {"tourism": "hotel"},
            {"railway": "platform"},
            {"leisure": "pitch"},
            {"junction": "roundabout"},
            {"public_transport": "station"},
        ):
            for 面か in (False, True):
                with self.subTest(タグ=タグ, 面か=面か):
                    self.assertIsNone(landmarks.種類を決める(タグ, 面か))

    def test_artworkは像と彫刻だけ(self):
        self.assertEqual(landmarks.種類を決める({"tourism": "artwork", "artwork_type": "statue"}, False), "像")
        self.assertEqual(landmarks.種類を決める({"tourism": "artwork", "artwork_type": "sculpture"}, True), "像")
        self.assertIsNone(landmarks.種類を決める({"tourism": "artwork", "artwork_type": "mural"}, False))
        self.assertIsNone(landmarks.種類を決める({"tourism": "artwork"}, False))

    def test_歩行者天国は面でarea_yesのときだけ広場(self):
        self.assertEqual(landmarks.種類を決める({"highway": "pedestrian", "area": "yes"}, True), "広場")
        self.assertIsNone(landmarks.種類を決める({"highway": "pedestrian"}, True))
        self.assertIsNone(landmarks.種類を決める({"highway": "pedestrian", "area": "yes"}, False))

    def test_交差点は点だけ(self):
        self.assertIsNone(landmarks.種類を決める({"highway": "traffic_signals"}, True))
        self.assertEqual(landmarks.種類を決める({"highway": "traffic_signals"}, False), "交差点")

    def test_先に当たった種類を採る(self):
        self.assertEqual(landmarks.種類を決める({"railway": "station", "tourism": "attraction"}, False), "駅")
        self.assertEqual(landmarks.種類を決める({"tourism": "museum", "leisure": "park"}, True), "観光名所")
        self.assertEqual(landmarks.種類を決める({"historic": "monument", "leisure": "park"}, True), "公園")


class 表示名と接尾辞(unittest.TestCase):
    def test_駅は名前に駅を足して前を付ける(self):
        self.assertEqual(landmarks.表示名と接尾辞("駅", "新子安"), ("新子安駅", "前"))
        self.assertEqual(landmarks.表示名と接尾辞("駅", "福井駅"), ("福井駅", "前"))

    def test_交差点は名前に交差点を足して周辺を付ける(self):
        self.assertEqual(landmarks.表示名と接尾辞("交差点", "市役所前"), ("市役所前交差点", "周辺"))
        self.assertEqual(landmarks.表示名と接尾辞("交差点", "本町交差点"), ("本町交差点", "周辺"))

    def test_ほかの種類は名前のままで周辺を付ける(self):
        self.assertEqual(landmarks.表示名と接尾辞("公園", "中央公園"), ("中央公園", "周辺"))
        self.assertEqual(landmarks.表示名と接尾辞("像", "ハチ公"), ("ハチ公", "周辺"))


class idを読む(unittest.TestCase):
    def test_点と面の綴りをAreaIdへ写す(self):
        self.assertEqual(landmarks.idを読む("n123"), "n123")
        self.assertEqual(landmarks.idを読む("a246"), "w123")
        self.assertEqual(landmarks.idを読む("a247"), "r123")
        self.assertIsNone(landmarks.idを読む("w123"))

    def test_知らない接頭辞で止まる(self):
        標準エラー = io.StringIO()

        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            landmarks.idを読む("x1")

        self.assertEqual(標準エラー.getvalue(), "NG: id の綴りが読めない: 'x1'\n")


class 代表点と面積(unittest.TestCase):
    """期待値は `緯度1度` と `math.cos` から literal に計算する。対象の関数は呼ばない。

    経度の縮め方の基準は、外周の頂点（閉じの重複を除く）の平均緯度である。
    """

    def test_正方形の重心と面積(self):
        幾何 = {"type": "Polygon", "coordinates": [環(35.0, 139.0, 0.001)]}

        緯度, 経度, 面積 = landmarks.代表点と面積(幾何)

        期待の面積 = (0.001 * 緯度1度) ** 2 * math.cos(math.radians(35.0005))
        self.assertAlmostEqual(緯度, 35.0005, places=9)
        self.assertAlmostEqual(経度, 139.0005, places=9)
        self.assertAlmostEqual(面積, 期待の面積, delta=1e-6 * 期待の面積)

    def test_穴は面積から引き重心を動かす(self):
        # 外周の左下の隅に穴を置く。重心は穴の反対側（北東）へ寄る。
        幾何 = {
            "type": "Polygon",
            "coordinates": [環(35.0, 139.0, 0.001), 環(35.0001, 139.0001, 0.0002)],
        }

        緯度, 経度, 面積 = landmarks.代表点と面積(幾何)

        外周 = 0.001**2
        穴 = 0.0002**2
        期待の面積 = (外周 - 穴) * 緯度1度**2 * math.cos(math.radians(35.0005))
        self.assertAlmostEqual(面積, 期待の面積, delta=1e-6 * 期待の面積)
        self.assertAlmostEqual(緯度, (外周 * 35.0005 - 穴 * 35.0002) / (外周 - 穴), places=9)
        self.assertAlmostEqual(経度, (外周 * 139.0005 - 穴 * 139.0002) / (外周 - 穴), places=9)
        self.assertGreater(緯度, 35.0005)
        self.assertGreater(経度, 139.0005)

    def test_複数の部分は面積で重み付けする(self):
        # 2つの正方形を同じ緯度帯（中心の緯度 35）に東西へ並べ、辺を 1 : √3 にして
        # 面積を 1 : 3 にする。平均緯度が揃うので経度の縮め方に依らない。
        辺 = 0.001 * math.sqrt(3)
        幾何 = {
            "type": "MultiPolygon",
            "coordinates": [[環(34.9995, 139.0, 0.001)], [環(35.0 - 辺 / 2, 139.01, 辺)]],
        }

        緯度, 経度, 面積 = landmarks.代表点と面積(幾何)

        小 = 0.001**2
        大 = 辺**2
        期待の面積 = (小 + 大) * 緯度1度**2 * math.cos(math.radians(35.0))
        self.assertAlmostEqual(面積, 期待の面積, delta=1e-6 * 期待の面積)
        self.assertAlmostEqual(緯度, 35.0, places=9)
        self.assertAlmostEqual(経度, (小 * 139.0005 + 大 * (139.01 + 辺 / 2)) / (小 + 大), places=9)

    def test_面積が0の面はNone(self):
        幾何 = {"type": "Polygon", "coordinates": [[[139.0, 35.0], [139.001, 35.0], [139.002, 35.0], [139.0, 35.0]]]}

        self.assertIsNone(landmarks.代表点と面積(幾何))


class 半径を決める(unittest.TestCase):
    def test_点は種類の既定の半径(self):
        self.assertEqual(landmarks.半径を決める("像", None), 20)
        self.assertEqual(landmarks.半径を決める("駅", None), 100)

    def test_面は等積円の半径を切り上げる(self):
        self.assertEqual(landmarks.半径を決める("公園", math.pi * 200**2 + 1), 201)

    def test_小さい面は既定まで上げ大きい面は上限で止める(self):
        self.assertEqual(landmarks.半径を決める("公園", math.pi * 10**2), 80)
        self.assertEqual(landmarks.半径を決める("公園", math.pi * 5000**2), 1000)


class 二重の計上をまとめる(unittest.TestCase):
    def 残るid(self, 項目一覧):
        残す, まとめた = landmarks.二重の計上をまとめる(項目一覧)
        return sorted(p.id for p in 残す), まとめた

    def test_同じ文言で近い点と面は面を残す(self):
        # 半径を揃え、id のバイト順では点が先に来る素材にする。面が残る理由が
        # 「面でない」の鍵だけになる。
        残す, まとめた = self.残るid([項("n1"), 項("w2", 北_m=30.0, 面か=True)])

        self.assertEqual((残す, まとめた), (["w2"], 1))

    def test_境界の内側はまとめ外側は残す(self):
        self.assertEqual(self.残るid([項("n1"), 項("n2", 北_m=299.99)]), (["n1"], 1))
        self.assertEqual(self.残るid([項("n1"), 項("n2", 北_m=300.01)]), (["n1", "n2"], 0))

    def test_文言が違えば近くても残す(self):
        for 名前, 接尾辞 in (("渋谷", "周辺"), ("渋谷駅", "周辺"), ("渋谷", "前")):
            with self.subTest(名前=名前, 接尾辞=接尾辞):
                残す, まとめた = self.残るid([項("n1"), 項("n2", 名前=名前, 接尾辞=接尾辞, 北_m=10.0)])

                self.assertEqual((残す, まとめた), (["n1", "n2"], 0))

    def test_同じ半径の点はidのバイト順で先のものを残す(self):
        # 数値順なら n9 が先。バイト順では "n10" < "n9"。
        self.assertEqual(self.残るid([項("n9"), 項("n10", 北_m=10.0)]), (["n10"], 1))

    def test_連なった三つは残した側からの距離で決める(self):
        # B は A から 300 m 以内でまとまる。C は B から 300 m 以内だが、残した A からは
        # 300 m を超えるので残る。
        残す, まとめた = self.残るid([項("n1"), 項("n2", 北_m=240.0), 項("n3", 北_m=480.0)])

        self.assertEqual((残す, まとめた), (["n1", "n3"], 1))


class 除外を読む(unittest.TestCase):
    def 読む(self, 本文):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "自分の一覧.toml"
            path.write_text(本文, encoding="utf-8")
            return landmarks.除外を読む(path)

    def 落ちる(self, 本文):
        標準エラー = io.StringIO()
        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            self.読む(本文)
        return 標準エラー.getvalue()

    def test_idと理由を読む(self):
        self.assertEqual(self.読む('[exclude]\nn1 = "広報板"\n'), {"n1": "広報板"})

    def test_exclude以外の表を持てば止める(self):
        self.assertEqual(
            self.落ちる('[exclude]\nn1 = "広報板"\n[other]\nn2 = "x"\n'),
            "NG: 自分の一覧.toml は [exclude] の表だけを持つこと\n",
        )

    def test_excludeが表でなければ止める(self):
        self.assertEqual(
            self.落ちる('exclude = "n1"\n'),
            "NG: 自分の一覧.toml は [exclude] の表だけを持つこと\n",
        )

    def test_綴りの崩れたidで止める(self):
        self.assertEqual(
            self.落ちる('[exclude]\nx1 = "広報板"\n'),
            "NG: 自分の一覧.toml の id の綴りが読めない: 'x1'\n",
        )

    def test_理由が文字列でなければ止める(self):
        self.assertEqual(
            self.落ちる('[exclude]\nn1 = 1\n'),
            "NG: 自分の一覧.toml の理由が文字列でない: n1\n",
        )

    def test_理由が空なら止める(self):
        self.assertEqual(
            self.落ちる('[exclude]\nn1 = "  "\n'),
            "NG: 自分の一覧.toml の理由が空: n1\n",
        )

    def test_一覧が無ければ止めて渡し方を言う(self):
        # 黙って空として読むと、外した項目が組み直しで表へ戻る。
        標準エラー = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            landmarks.除外を読む(Path(d) / "自分の一覧.toml")
        self.assertEqual(
            標準エラー.getvalue(), "NG: 除外の一覧 自分の一覧.toml が無い。--exclusions で渡すこと\n"
        )

    def test_既定の一覧の置き場(self):
        self.assertEqual(
            landmarks.除外の一覧の既定, landmarks.REPO / "tools" / "area-vocab-private" / "landmark_exclusions.toml"
        )


class 断片を組む(unittest.TestCase):
    def test_剰余で振り分けidのバイト順に並べる(self):
        本文一覧 = landmarks.断片を組む([項(id, 名前="X", 接尾辞="周辺") for id in 振り分けの素材], 出典)

        self.assertEqual(len(本文一覧), 4)
        self.assertEqual([本文.split("\n", 1)[1] for 本文 in 本文一覧], 振り分けの期待)

    def test_行の欄と桁を固定する(self):
        名前, 接尾辞 = landmarks.表示名と接尾辞("駅", "新子安")
        項目 = landmarks.項目(
            id="n5", display_name=名前, suffix=接尾辞, lat=35.123456, lon=139.654321, radius_m=100, 面か=False
        )

        本文一覧 = landmarks.断片を組む([項目], 出典)

        self.assertEqual(本文一覧[1].split("\n", 1)[1], '["n5","新子安駅","前",35.12346,139.65432,100]\n')

    def test_見出しは全断片で同じで項目行のハッシュを持つ(self):
        本文一覧 = landmarks.断片を組む([項(id, 名前="X", 接尾辞="周辺") for id in 振り分けの素材], 出典)

        見出し = {本文.split("\n", 1)[0] for 本文 in 本文一覧}
        hex = hashlib.sha256("".join(振り分けの期待).encode("utf-8")).hexdigest()
        self.assertEqual(
            見出し,
            {
                '{"table_sha256":"'
                + hex
                + '","source":{"pbf":"japan-260901.osm.pbf","md5":"0123456789abcdef0123456789abcdef","extracted_at":"2026-11-09"}}'
            },
        )


class 組み立て(unittest.TestCase):
    """候補・出典・会場の表・除外の一覧を一時ディレクトリへ書き、build を通しで回す。"""

    def setUp(self):
        self.一時 = tempfile.TemporaryDirectory()
        self.addCleanup(self.一時.cleanup)
        self.根 = Path(self.一時.name)
        self.out = self.根 / "out"
        self.out.mkdir()

    def 書く(self, 候補, 会場のid=(), 除外='[exclude]\n'):
        (self.根 / "candidates.geojsonseq").write_text(
            "".join(json.dumps(f, ensure_ascii=False) + "\n" for f in 候補), encoding="utf-8"
        )
        (self.根 / "source.json").write_text(json.dumps(出典) + "\n", encoding="utf-8")
        (self.根 / "area-table.json").write_text(
            json.dumps({"items": [{"id": id} for id in 会場のid]}) + "\n", encoding="utf-8"
        )
        (self.根 / "自分の一覧.toml").write_text(除外, encoding="utf-8")
        return [
            "build",
            "--candidates", str(self.根 / "candidates.geojsonseq"),
            "--source", str(self.根 / "source.json"),
            "--area-table", str(self.根 / "area-table.json"),
            "--exclusions", str(self.根 / "自分の一覧.toml"),
            "--out", str(self.out),
        ]

    def 回す(self, 引数) -> list[str]:
        標準エラー = io.StringIO()
        with contextlib.redirect_stderr(標準エラー):
            landmarks.main(引数)
        return 標準エラー.getvalue().splitlines()

    def 落ちる(self, 引数) -> list[str]:
        標準エラー = io.StringIO()
        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            landmarks.main(引数)
        return 標準エラー.getvalue().splitlines()

    def 出力のid(self) -> list[str]:
        id一覧 = []
        for path in sorted(self.out.glob("landmarks-*.jsonl")):
            for 行 in path.read_text(encoding="utf-8").splitlines()[1:]:
                id一覧.append(json.loads(行)[0])
        return sorted(id一覧)

    def 渋谷の点(self):
        return 点("n1", 35.0, 139.0, railway="station", name="渋谷")

    def 渋谷の面(self):
        # 点から 30 m 北。osmium の area id 4 は way 2 である。
        return 正方形("a4", 35.0 + 30.0 / 緯度1度, 139.0, 0.0001, railway="station", name="渋谷")

    def 公園の面(self):
        # osmium の area id 8 は way 4 である。
        return 正方形("a8", 36.0, 140.0, 0.001, leisure="park", name="中央公園")

    def test_会場の表のidを外す(self):
        集計 = self.回す(self.書く([self.渋谷の点(), self.公園の面()], 会場のid=("w4",)))

        self.assertEqual(self.出力のid(), ["n1"])
        self.assertIn("会場の表と重なった: 1 件", 集計)
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir()),
            ["landmarks-0.jsonl", "landmarks-1.jsonl", "landmarks-2.jsonl", "landmarks-3.jsonl"],
        )

    def test_会場の重なりはまとめる前に落とす(self):
        # 会場の表にある面 w2 と同じ文言の点 n1 が 30 m にある。まとめる前に w2 を落とす
        # ので、n1 は面に吸い込まれずに残る。
        self.回す(self.書く([self.渋谷の点(), self.渋谷の面()], 会場のid=("w2",)))

        self.assertEqual(self.出力のid(), ["n1"])

    def test_除外した目印を外す(self):
        集計 = self.回す(self.書く([self.渋谷の点(), self.公園の面()], 除外='[exclude]\nn1 = "広報板"\n'))

        self.assertEqual(self.出力のid(), ["w4"])
        self.assertIn("除外した: 1 件", 集計)

    def test_候補に現れなかった除外で止める(self):
        self.assertEqual(
            self.落ちる(self.書く([self.渋谷の点()], 除外='[exclude]\nn99 = "広報板"\n')),
            ["NG: 自分の一覧.toml の n99 が候補に現れなかった"],
        )
        self.assertEqual(list(self.out.iterdir()), [])

    def test_線と名前の無い行と種類に当たらない行を数えて落とす(self):
        線 = {
            "type": "Feature",
            "id": "w7",
            "properties": {"railway": "station", "name": "線路"},
            "geometry": {"type": "LineString", "coordinates": [[139.0, 35.0], [139.001, 35.0]]},
        }
        候補 = [
            self.渋谷の点(),
            線,
            点("n20", 35.1, 139.1, railway="station", name="  "),
            点("n21", 35.2, 139.2, amenity="cafe", name="喫茶"),
        ]

        集計 = self.回す(self.書く(候補))

        self.assertEqual(self.出力のid(), ["n1"])
        for 行 in ("読んだ行: 4 件", "線として落とした: 1 件", "名前の無い: 1 件", "種類に当たらない: 1 件", "書いた: 1 件"):
            self.assertIn(行, 集計)

    def test_余りの断片が書き先にあれば止める(self):
        (self.out / "landmarks-9.jsonl").write_text("x\n", encoding="utf-8")

        集計 = self.落ちる(self.書く([self.渋谷の点()]))

        self.assertEqual(集計[-1], f"NG: {self.out} に余りの断片がある: landmarks-9.jsonl")
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["landmarks-9.jsonl"])

    def test_断片でないファイルは書き先にあっても残す(self):
        (self.out / "area-table.json").write_bytes(b'{"items":[]}\n')

        self.回す(self.書く([self.渋谷の点()]))

        self.assertEqual((self.out / "area-table.json").read_bytes(), b'{"items":[]}\n')
        self.assertEqual(self.出力のid(), ["n1"])

    def test_上限以上の断片で止める(self):
        標準エラー = io.StringIO()

        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            landmarks.断片を書く(self.out, ['{"table_sha256":"0"}\n'], 上限=10)

        self.assertEqual(標準エラー.getvalue(), "NG: 断片 landmarks-0.jsonl が 21 B で上限 10 B 以上\n")
        self.assertEqual(list(self.out.iterdir()), [])


class 抽出(unittest.TestCase):
    """`走らせる` に argv を記録して終了コードを返す関数を差す。プロセスは起動しない。"""

    def setUp(self):
        self.一時 = tempfile.TemporaryDirectory()
        self.addCleanup(self.一時.cleanup)
        根 = Path(self.一時.name)
        self.pbf = 根 / "japan-260901.osm.pbf"
        self.pbf.write_bytes(b"not a real pbf\n")
        self.md5 = hashlib.md5(b"not a real pbf\n", usedforsecurity=False).hexdigest()
        (根 / "japan-260901.osm.pbf.md5").write_text(f"{self.md5}  japan-260901.osm.pbf\n", encoding="utf-8")
        self.out = 根 / "out"
        self.呼び出し = []

    def 走らせる(self, 終了コード一覧):
        def 走らせる(argv):
            self.呼び出し.append(list(argv))
            return subprocess.CompletedProcess(argv, 終了コード一覧[len(self.呼び出し) - 1])

        return 走らせる

    def test_osmiumを二度呼び出典を書く(self):
        標準エラー = io.StringIO()
        with contextlib.redirect_stderr(標準エラー):
            landmarks.抽出する(self.pbf, "2026-11-09", self.out, self.走らせる([0, 0]))

        self.assertEqual(
            self.呼び出し,
            [
                [
                    "osmium", "tags-filter", "--overwrite",
                    "-o", str(self.out / "candidates.osm.pbf"),
                    str(self.pbf),
                    *期待の式,
                ],
                [
                    "osmium", "export", "--overwrite",
                    "-f", "geojsonseq",
                    "-u", "type_id",
                    "--geometry-types=point,polygon",
                    "-x", "print_record_separator=false",
                    "-o", str(self.out / "candidates.geojsonseq"),
                    str(self.out / "candidates.osm.pbf"),
                ],
            ],
        )
        self.assertEqual(
            json.loads((self.out / "source.json").read_text(encoding="utf-8")),
            {"pbf": "japan-260901.osm.pbf", "md5": self.md5, "extracted_at": "2026-11-09"},
        )
        self.assertEqual(標準エラー.getvalue(), "md5: サイドカーと一致した\n")

    def test_osmiumが失敗したら後段を呼ばずに止める(self):
        標準エラー = io.StringIO()

        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            landmarks.抽出する(self.pbf, "2026-11-09", self.out, self.走らせる([1, 0]))

        self.assertEqual(標準エラー.getvalue(), "NG: osmium tags-filter が失敗した: rc=1\n")
        self.assertEqual(len(self.呼び出し), 1)

    def test_抽出日の綴りを確かめてから呼ぶ(self):
        標準エラー = io.StringIO()

        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            landmarks.抽出する(self.pbf, "2026-13-01", self.out, self.走らせる([0, 0]))

        self.assertEqual(標準エラー.getvalue(), "NG: --extracted-at が暦日として存在しない: 2026-13-01\n")
        self.assertEqual(self.呼び出し, [])


if __name__ == "__main__":
    unittest.main()
