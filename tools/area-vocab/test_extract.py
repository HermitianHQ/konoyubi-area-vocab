# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""tools/area-vocab/extract.py の、pbf を読まない層を検査する。

osmium も 2.34 GiB の pbf も要らない。pbf を読むのは `pbfから面を読む` だけで、
そこは `just vocab-extract` の実行でしか通らない。ここに置くのは幾何の包含判定・
タグ条件・venues.toml の読み込み・出力の組み立てで、どれも標準ライブラリだけで走る。
"""

import contextlib
import hashlib
import io
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

import extract


def 書き出す(ディレクトリ, 本文):
    path = Path(ディレクトリ) / "venues.toml"
    path.write_text(本文, encoding="utf-8")
    return path


完全な会場 = """
[[venue]]
site = "r7743566"
display_name = "東京ビッグサイト"
osm_name_at_review = "東京ビッグサイト"
reviewed = "2026-09-03"
exclude = ["w154080996"]

[venue.override.w154080995]
display_name = "西ホール"
osm_name_at_review = "西展示棟"
suffix = "周辺"
"""


class venuesの読み込み(unittest.TestCase):
    def 読む(self, 本文):
        with tempfile.TemporaryDirectory() as d:
            return extract.会場一覧を読む(書き出す(d, 本文))

    def 落ちる(self, 本文):
        with self.assertRaises(SystemExit):
            self.読む(本文)

    def test_必須のキーが揃った会場を読む(self):
        会場一覧 = self.読む(完全な会場)

        self.assertEqual(len(会場一覧), 1)
        self.assertEqual(会場一覧[0].site, "r7743566")
        self.assertEqual(会場一覧[0].display_name, "東京ビッグサイト")
        self.assertEqual(会場一覧[0].osm_name_at_review, "東京ビッグサイト")
        self.assertEqual(会場一覧[0].reviewed, "2026-09-03")

    def test_excludeとoverrideを読む(self):
        会場 = self.読む(完全な会場)[0]

        self.assertEqual(会場.exclude, ("w154080996",))
        self.assertEqual(set(会場.override), {"w154080995"})
        上書き = 会場.override["w154080995"]
        self.assertEqual(上書き.display_name, "西ホール")
        self.assertEqual(上書き.osm_name_at_review, "西展示棟")
        self.assertEqual(上書き.suffix, "周辺")

    def test_excludeとoverrideは省略できる(self):
        会場 = self.読む(
            """
[[venue]]
site = "w1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"
"""
        )[0]

        self.assertEqual(会場.exclude, ())
        self.assertEqual(会場.override, {})

    def test_接尾辞と表示名を省いた上書きを読む(self):
        # 既定の接尾辞を決めるのは build.py である。ここでは未指定を未指定のまま持つ。
        会場 = self.読む(
            """
[[venue]]
site = "w1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"

[venue.override.w2]
osm_name_at_review = "棟"
"""
        )[0]

        self.assertIsNone(会場.override["w2"].display_name)
        self.assertIsNone(会場.override["w2"].suffix)

    def test_venueが一件も無ければ落ちる(self):
        self.落ちる("")

    def test_siteが無ければ落ちる(self):
        self.落ちる(完全な会場.replace('site = "r7743566"', ""))

    def test_display_nameが無ければ落ちる(self):
        self.落ちる(完全な会場.replace('display_name = "東京ビッグサイト"', "", 1))

    def test_osm_name_at_reviewが無ければ落ちる(self):
        self.落ちる(完全な会場.replace('osm_name_at_review = "東京ビッグサイト"', ""))

    def test_reviewedが日付でなければ落ちる(self):
        # 20260903 は fromisoformat が Python 3.11 以降で通す綴りである。名乗りは
        # YYYY-MM-DD なので、追跡下の venues.toml へ別の綴りで入らせない。
        for 綴り in ('"きのう"', '"20260903"'):
            with self.subTest(綴り=綴り):
                self.落ちる(完全な会場.replace('"2026-09-03"', 綴り))

    def test_siteが重複すれば落ちる(self):
        self.落ちる(完全な会場 + 完全な会場)

    def test_overrideにosm_name_at_reviewが無ければ落ちる(self):
        self.落ちる(完全な会場.replace('osm_name_at_review = "西展示棟"', ""))

    def test_excludeが文字列の配列でなければ落ちる(self):
        self.落ちる(完全な会場.replace('exclude = ["w154080996"]', "exclude = [1]"))

    def test_venueの要素が表でなければ落ちる(self):
        # [[venue]] ではなく venue = [...] とスカラーの配列を割り当てた形。
        # 構文としては妥当な TOML であり、書き間違いで到達する。
        self.落ちる(
            """
venue = ["a", "b"]
"""
        )

    def test_overrideが表でなければ落ちる(self):
        # [venue.override.<id>] ではなく override に直接スカラーを割り当てた形。
        # 構文としては妥当な TOML であり、書き間違いで到達する。
        self.落ちる(
            """
[[venue]]
site = "w1"
display_name = "会場"
osm_name_at_review = "会場"
reviewed = "2026-09-03"
override = "not-a-table"
"""
        )


class 日付の検証(unittest.TestCase):
    """名乗りどおり YYYY-MM-DD だけを通す。

    `datetime.date.fromisoformat` は Python 3.11 以降 20260903 も 2026-W36-4 も
    通す（3.11.15 / 3.12.12 / 3.14.7 で実測）。通った値は正規化されずに追跡下の
    `source.extracted_at` と `venues.toml` の `reviewed` へ逐語で入るので、
    fromisoformat だけでは名乗りと実際に弾く範囲が食い違う。
    """

    def test_YYYY_MM_DDを通してそのまま返す(self):
        self.assertEqual(extract.日付を検証する("2026-09-05", "--extracted-at"), "2026-09-05")

    def test_区切りの無い綴りを落とす(self):
        for 値 in ("20260905", "2026-W36-4", "2026W364", "2026-9-3"):
            with self.subTest(値=値):
                with self.assertRaises(SystemExit):
                    extract.日付を検証する(値, "--extracted-at")

    def test_形は合っても暦日として存在しなければ落ちる(self):
        with self.assertRaises(SystemExit):
            extract.日付を検証する("2026-02-30", "--extracted-at")


def 環(*点):
    """閉じた環を作る。GeoJSON の環は先頭と末尾が同じ点である。"""
    return (*点, 点[0])


def 正方形(x0, y0, x1, y1):
    return 環((x0, y0), (x1, y0), (x1, y1), (x0, y1))


def 部分(外周, *穴):
    return (外周, tuple(穴))


# 凹んだ敷地。右上（x が 4 より大きく y が 4 より大きい領域）が欠けた L 字。
# 窪みを跨ぐ棟を頂点だけで判定すると内包に見える形を作るために使う。
L字 = 環((0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10))


class 環の判定(unittest.TestCase):
    def test_内側の点を内側と判定する(self):
        self.assertTrue(extract.環の内側か(正方形(0, 0, 10, 10), (5, 5)))

    def test_外側の点を内側と判定しない(self):
        for 点 in ((-1, 5), (11, 5), (5, -1), (5, 11)):
            self.assertFalse(extract.環の内側か(正方形(0, 0, 10, 10), 点), 点)

    def test_三点未満の環は常に内側でない(self):
        self.assertFalse(extract.環の内側か((), (5, 5)))
        self.assertFalse(extract.環の内側か(((0, 0), (1, 1)), (5, 5)))

    def test_右辺に乗る点は_ray_castingでは外側になる(self):
        # 境界の扱いを別に足す理由がこれである。同じ点が左辺なら内側と出る。
        # 走査の向きで答えが決まっているので、境界共有の棟が落ちる側へ倒れる。
        self.assertFalse(extract.環の内側か(正方形(0, 0, 10, 10), (10, 5)))

    def test_辺に乗る点を境界上と判定する(self):
        self.assertTrue(extract.環の上か(正方形(0, 0, 10, 10), (10, 5)))
        self.assertTrue(extract.環の上か(正方形(0, 0, 10, 10), (0, 0)))

    def test_辺から離れた点を境界上と判定しない(self):
        self.assertFalse(extract.環の上か(正方形(0, 0, 10, 10), (5, 5)))

    def test_境界上の点を内側とみなす(self):
        self.assertTrue(extract.環の内側か境界上か(正方形(0, 0, 10, 10), (10, 5)))


class 部分の包含(unittest.TestCase):
    def test_境界を共有する環を含む(self):
        # 右辺を敷地と共有する棟。頂点 (10,2) と (10,4) は ray casting では
        # 外側になるので、境界の扱いが落ちると丸ごと拾えなくなる。
        self.assertTrue(
            extract.部分に含まれるか(部分(正方形(0, 0, 10, 10)), 正方形(8, 2, 10, 4))
        )

    def test_全ての頂点が内側でも辺が外へ出る環を含まない(self):
        # 4頂点はいずれも L 字の腕の中にあるが、2本の長辺が欠けた右上を横切る。
        帯 = 環((3, 8), (3, 9), (9, 2), (9, 1))
        for 点 in 帯[:-1]:
            self.assertTrue(extract.環の内側か境界上か(L字, 点), 点)

        self.assertFalse(extract.部分に含まれるか(部分(L字), 帯))

    def test_窪みの口を角で塞ぐ環を含まない(self):
        # 上から x 4〜6、y 4 まで切り込んだコの字。環の上辺は敷地の上辺に重なって
        # 窪みの口の両角 (4,10) と (6,10) を通り、下辺は窪みの底より下にある。
        # どの辺も真に交差せず全頂点が内側か境界上なので、落とすのは窪みの底と壁が
        # 環の真の内側を通ることだけである（architecture.md §11 項目87）。
        コの字 = 環((0, 0), (10, 0), (10, 10), (6, 10), (6, 4), (4, 4), (4, 10), (0, 10))
        口を塞ぐ = 正方形(1, 2, 9, 10)

        self.assertFalse(extract.部分に含まれるか(部分(コの字), 口を塞ぐ))
        # 対照。窪みの無い敷地なら含む。上辺が境界に重なることが落ちる理由でない
        self.assertTrue(extract.部分に含まれるか(部分(正方形(0, 0, 10, 10)), 口を塞ぐ))

    def test_穴と同じ形の環を含まない(self):
        # 全頂点と全辺が穴の縁に乗るので、頂点は境界上として通り、辺は重なるだけで
        # 交差せず、穴の頂点も環の上にある。環の全体は敷地の外である（§11 項目87）。
        中庭のある部分 = 部分(正方形(0, 0, 10, 10), 正方形(4, 4, 6, 6))

        self.assertFalse(extract.部分に含まれるか(中庭のある部分, 正方形(4, 4, 6, 6)))
        # 対照。穴の無い敷地なら含む
        self.assertTrue(extract.部分に含まれるか(部分(正方形(0, 0, 10, 10)), 正方形(4, 4, 6, 6)))

    def test_四点未満の環を含まない(self):
        # 閉じた環は最低でも4点（三角形＋閉じの重複）ある。閉じているかどうか
        # 自体は見ていないので、テスト名も見ているものに合わせてある。
        self.assertFalse(extract.部分に含まれるか(部分(L字), ((1, 1), (2, 1), (2, 2))))

    def test_内点の取れない退化した環は全点が内側でも含まない(self):
        # 緯度が1種類しか無い環は面積を持たず、内点 が None を返す。条件 (1) は環の真の
        # 内側を見るので面積の無い環には効かず、内点を問わずに含むとすると、部分から
        # はみ出す環も相手の穴を横切る環も含んでしまう。厳しい側へ外して含まないとする。
        for 名, 退化した環 in (
            ("内側", 環((1, 5), (5, 5), (9, 5))),
            ("はみ出す", 環((1, 5), (50, 5), (90, 5))),
        ):
            with self.subTest(名):
                self.assertIsNone(extract.内点(退化した環), "前提: 内点が取れない")
                self.assertFalse(
                    extract.部分に含まれるか(部分(正方形(0, 0, 10, 10)), 退化した環),
                    "内点の取れない退化した環を含む",
                )

    def test_格子に揃えた全ての親子でマスの集合の包含と一致する(self):
        # 包含の仕様は「環の全点が部分の領域にある」。格子に揃えた形では、それは
        # マスの集合の包含と一致する。格子に揃えると、辺が穴の縁や窪みの壁にちょうど
        # 重なる配置が全ての組み合わせで現れる（architecture.md §11 項目87）。オラクルは
        # マスの集合として形を持ち、extract の関数を呼ばない。
        n = 4
        マスたち = [(x, y) for x in range(n) for y in range(n)]

        def 矩形のマス(x0, y0, x1, y1):
            return {(x, y) for x, y in マスたち if x0 <= x < x1 and y0 <= y < y1}

        全体 = 矩形のマス(0, 0, n, n)
        親たち = [("全体", 部分(正方形(0, 0, n, n)), 全体)]
        for a in range(1, n):
            for b in range(a + 1, n):
                for c in range(1, n):
                    親たち.append(
                        (
                            f"窪み x{a}..{b} y{c}..{n}",
                            部分(環((0, 0), (n, 0), (n, n), (b, n), (b, c), (a, c), (a, n), (0, n))),
                            全体 - 矩形のマス(a, c, b, n),
                        )
                    )
                    for d in range(c + 1, n):
                        親たち.append(
                            (
                                f"穴 x{a}..{b} y{c}..{d}",
                                部分(正方形(0, 0, n, n), 正方形(a, c, b, d)),
                                全体 - 矩形のマス(a, c, b, d),
                            )
                        )
        子たち = []
        for x0 in range(n):
            for x1 in range(x0 + 1, n + 1):
                for y0 in range(n):
                    for y1 in range(y0 + 1, n + 1):
                        子たち.append(
                            (f"矩形 x{x0}..{x1} y{y0}..{y1}", 正方形(x0, y0, x1, y1), 矩形のマス(x0, y0, x1, y1))
                        )
                        for xm in range(x0 + 1, x1):
                            for ym in range(y0 + 1, y1):
                                子たち.append(
                                    (
                                        f"L字 x{x0}..{x1} y{y0}..{y1} 欠け x{xm} y{ym}",
                                        環((x0, y0), (x1, y0), (x1, ym), (xm, ym), (xm, y1), (x0, y1)),
                                        矩形のマス(x0, y0, x1, y1) - 矩形のマス(xm, ym, x1, y1),
                                    )
                                )

        陽性 = 陰性 = 0
        食い違い = []
        for 親の名前, 親, 親のマス in 親たち:
            for 子の名前, 子, 子のマス in 子たち:
                期待 = 子のマス <= 親のマス
                陽性 += 期待
                陰性 += not 期待
                if extract.部分に含まれるか(親, 子) != 期待:
                    食い違い.append(f"親 {親の名前} / 子 {子の名前}: 期待 {期待}")

        # 対照。列挙が空振りしていないこと、両方の向きが非 0 で現れること。
        self.assertEqual((len(親たち), len(子たち)), (19, 200))
        self.assertGreater(陽性, 0)
        self.assertGreater(陰性, 0)
        self.assertEqual(食い違い, [], f"{len(食い違い)} 件の食い違い")


class 敷地の包含(unittest.TestCase):
    # 東京ビッグサイトと同じ形。2つの部分が離れて並ぶ。
    二部分 = (部分(正方形(0, 0, 10, 10)), 部分(正方形(20, 0, 30, 10)))

    def test_片方の部分に収まる棟を含む(self):
        self.assertTrue(extract.敷地に含まれるか(self.二部分, (部分(正方形(1, 1, 3, 3)),)))
        self.assertTrue(extract.敷地に含まれるか(self.二部分, (部分(正方形(21, 1, 23, 3)),)))

    def test_隙間を跨ぐ棟を含まない(self):
        # 頂点ごとに「どれかの部分」で見ると内包になる。実際には 10 から 20 の
        # 帯は敷地の外である。実データでは敷地の2区画の隙間がこれにあたる。
        跨ぐ = (部分(正方形(8, 4, 22, 6)),)
        for 点 in 跨ぐ[0][0][:-1]:
            self.assertTrue(
                any(extract.環の内側か境界上か(外周, 点) for 外周, _ in self.二部分), 点
            )

        self.assertFalse(extract.敷地に含まれるか(self.二部分, 跨ぐ))

    def test_部分を持たない棟を含まない(self):
        self.assertFalse(extract.敷地に含まれるか(self.二部分, ()))

    def test_二部分の棟は片方が外に出れば含まない(self):
        # 棟の全ての外周がどれかの部分に収まることを求める。片方だけで足りる実装は、
        # 隙間に落ちた2つ目の外周を見ずに内包にする。
        片方が外 = (部分(正方形(1, 1, 3, 3)), 部分(正方形(12, 1, 14, 3)))
        self.assertFalse(extract.敷地に含まれるか(self.二部分, 片方が外))
        # 対照。2つの外周がそれぞれ別の部分に収まれば含む
        別々に収まる = (部分(正方形(1, 1, 3, 3)), 部分(正方形(21, 1, 23, 3)))
        self.assertTrue(extract.敷地に含まれるか(self.二部分, 別々に収まる))

    def test_親と同じ穴を持つ棟は含まない(self):
        # 棟の穴は見ない（`敷地に含まれるか` の docstring の決定）。親と同じ穴を持つ棟は、
        # 穴を捨てると穴の領域ごと敷地の外へかかるので落ちる。Rust の `contained_inclusive`
        # は子を穴込みで見るので同じ組を通す（area_table_check.rs の
        # `親と同じ穴を持つ子は包含とみなす`）。抽出が検査より緩くならない向きの差である。
        中庭のある敷地 = (部分(正方形(0, 0, 10, 10), 正方形(4, 4, 6, 6)),)
        同じ穴の棟 = (部分(正方形(2, 2, 8, 8), 正方形(4, 4, 6, 6)),)
        self.assertFalse(extract.敷地に含まれるか(中庭のある敷地, 同じ穴の棟))
        # 対照。穴を避ける棟は含む。穴のある敷地そのものが落ちる理由でないことを分ける
        self.assertTrue(extract.敷地に含まれるか(中庭のある敷地, (部分(正方形(1, 1, 3, 3)),)))


class 定数(unittest.TestCase):
    # 右辺は独立したリテラルで、extract 側の定数を経由しない（tools/area-vocab/
    # test_fetch.py の class 定数 と同じ規約）。値を変えても全件緑で通っては
    # ならない検査は下の 実データ規模での閾値 クラスが持つ。
    def test_座標の桁(self):
        self.assertEqual(extract.座標の桁, 7)

    def test_外積の零(self):
        self.assertEqual(extract.外積の零, 1e-14)

    def test_座標の余裕(self):
        self.assertEqual(extract.座標の余裕, 1e-12)

    def test_役割の順を固定する(self):
        self.assertEqual(extract.役割の順, {"site": 0, "building": 1, "hall": 2})


class 実データ規模での閾値(unittest.TestCase):
    """139度台・35度台の実データと同じ規模の座標で、外積の零と座標の余裕が実際に
    判定を左右することを確かめる。

    上のクラス群（環の判定・線分の交差・部分の包含・敷地の包含）の座標は
    すべて 0〜30 の整数なので、そこで作られる外積は常に整数になり、
    外積の零（1e-14）とは15桁離れている。座標の余裕（1e-12）も同じ理由で
    効かない。閾値をどれだけ動かしてもそれらのテストは1件も落ちない。
    合成した対照は検証対象と同じ構造上の位置（実データの座標スケール）に
    置く必要があるので、ここでは経度139度台・緯度35度台の座標を使う。
    """

    # 建物1辺スケール（1e-5 度、約 1 m）の対角線分。中点から法線方向へ点を
    # ずらし、外積の絶対値を 外積の零 のすぐ内側／すぐ外側に置く。
    #
    # 中点は線分の内部にあり、法線方向のずれ（1e-9 度未満）は線分の外接矩形の
    # 半幅（約 3.5e-6 度）よりずっと小さいので、点は 座標の余裕 が 0 でも
    # 外接矩形の内側に収まる。したがって以下の4件のうち上2件は 座標の余裕 の
    # 値に左右されない。
    _建物辺 = 1e-5 / math.sqrt(2)
    _建物a = (139.7938491, 35.6329480)
    _建物b = (139.7938491 + _建物辺, 35.6329480 + _建物辺)
    _建物中点 = (
        (_建物a[0] + _建物b[0]) / 2,
        (_建物a[1] + _建物b[1]) / 2,
    )
    _建物長さ = math.hypot(_建物b[0] - _建物a[0], _建物b[1] - _建物a[1])
    _法線 = (
        -(_建物b[1] - _建物a[1]) / _建物長さ,
        (_建物b[0] - _建物a[0]) / _建物長さ,
    )

    def _法線方向へずらす(self, eta):
        return (
            self._建物中点[0] + eta * self._法線[0],
            self._建物中点[1] + eta * self._法線[1],
        )

    def test_外積が外積の零のすぐ内側なら線分上とみなす(self):
        # 法線方向へ 5e-10 度ずらすと外積の絶対値は約 5.0e-15（実測）。
        # 外積の零 = 1e-14 のすぐ内側にあり、1e-15 へ縮めると外側に出る。
        点 = self._法線方向へずらす(5e-10)
        self.assertTrue(extract.線分上か(self._建物a, self._建物b, 点))

    def test_外積が外積の零のすぐ外側なら線分上とみなさない(self):
        # 法線方向へ 5e-9 度ずらすと外積の絶対値は約 5.0e-14（実測）。
        # 外積の零 = 1e-14 のすぐ外側にあり、1e-13 へ広げると内側に入る。
        点 = self._法線方向へずらす(5e-9)
        self.assertFalse(extract.線分上か(self._建物a, self._建物b, 点))

    # 敷地1辺スケール（1e-2 度、約 1 km）の水平線分。終点の延長線上（同じ緯度、
    # 外積は常に厳密に 0）に点を置き、線分の範囲チェックだけを 座標の余裕 の
    # すぐ内側／すぐ外側で跨ぐ。外積は 外積の零 の値に左右されない。
    _敷地a = (139.7938491, 35.6329480)
    _敷地b = (139.7938491 + 0.01, 35.6329480)

    def test_点が座標の余裕のすぐ内側なら線分上とみなす(self):
        # 終点から経度方向へ 5e-13 度はみ出す。座標の余裕 = 1e-12 のすぐ内側で、
        # 1e-13 へ縮めると範囲外に出る。
        点 = (self._敷地b[0] + 5e-13, self._敷地b[1])
        self.assertTrue(extract.線分上か(self._敷地a, self._敷地b, 点))

    def test_点が座標の余裕のすぐ外側なら線分上とみなさない(self):
        # 終点から経度方向へ 5e-12 度はみ出す。座標の余裕 = 1e-12 のすぐ外側で、
        # 1e-11 へ広げると範囲内に入る。
        点 = (self._敷地b[0] + 5e-12, self._敷地b[1])
        self.assertFalse(extract.線分上か(self._敷地a, self._敷地b, 点))


class タグ条件(unittest.TestCase):
    def test_buildingとnameを持つ面を採る(self):
        self.assertTrue(extract.棟のタグ条件を満たすか({"building": "yes", "name": "西展示棟"}))

    def test_buildingを持たない面を落とす(self):
        self.assertFalse(extract.棟のタグ条件を満たすか({"name": "西展示棟"}))

    def test_building_partを持つ面を落とす(self):
        # ホールは `ホールのタグ条件を満たすか` が拾う。棟の条件では `indoor` を持つので
        # 下の test_indoorを持つ面を落とす の側で落ちる。
        self.assertFalse(
            extract.棟のタグ条件を満たすか(
                {"building": "yes", "building:part": "yes", "name": "西展示棟"}
            )
        )

    def test_indoorを持つ面を落とす(self):
        self.assertFalse(
            extract.棟のタグ条件を満たすか({"building": "yes", "indoor": "room", "name": "西1"})
        )

    def test_nameを持たない面を落とす(self):
        self.assertFalse(extract.棟のタグ条件を満たすか({"building": "yes"}))

    def test_空白だけのnameを落とす(self):
        self.assertFalse(extract.棟のタグ条件を満たすか({"building": "yes", "name": "  "}))


ホールのタグ = {"indoor": "area", "level": "1", "name": "東4ホール"}


class ホールのタグ条件(unittest.TestCase):
    def test_indoorがareaでlevelとnameを持つ面を採る(self):
        self.assertTrue(extract.ホールのタグ条件を満たすか(ホールのタグ))

    def test_building_partを持っていても採る(self):
        # 東7 は building:part=yes も持つ（実測）。棟の条件に揃えて弾くと東7 が落ちる。
        self.assertTrue(extract.ホールのタグ条件を満たすか({**ホールのタグ, "building:part": "yes"}))

    def test_levelの無い面は拾わない(self):
        タグ = {k: v for k, v in ホールのタグ.items() if k != "level"}

        self.assertFalse(extract.ホールのタグ条件を満たすか(タグ))

    def test_indoorがarea以外の面は拾わない(self):
        self.assertFalse(extract.ホールのタグ条件を満たすか({**ホールのタグ, "indoor": "room"}))

    def test_nameが無いか空白だけなら拾わない(self):
        名前の無いタグ = {k: v for k, v in ホールのタグ.items() if k != "name"}
        for タグ in (名前の無いタグ, {**ホールのタグ, "name": "  "}):
            with self.subTest(タグ=タグ):
                self.assertFalse(extract.ホールのタグ条件を満たすか(タグ))

    def test_棟の条件とは排他である(self):
        ホールらしい棟 = {"building": "yes", **ホールのタグ}
        self.assertFalse(extract.棟のタグ条件を満たすか(ホールらしい棟))
        self.assertTrue(extract.ホールのタグ条件を満たすか(ホールらしい棟))

        棟 = {"building": "yes", "name": "東展示棟"}
        self.assertTrue(extract.棟のタグ条件を満たすか(棟))
        self.assertFalse(extract.ホールのタグ条件を満たすか(棟))


class GeoJSONの読み替え(unittest.TestCase):
    多角形 = [
        [
            [139.7912345678, 35.6298765432],
            [139.8000000000, 35.6300000000],
            [139.8000000000, 35.6400000000],
            [139.7912345678, 35.6298765432],
        ]
    ]

    def test_経度緯度の順を入れ替えない(self):
        # GeoJSON は [経度, 緯度] である。語彙テーブルは {"lat": .., "lon": ..} なので
        # 入れ替えは build.py が1箇所でやる。ここで先に入れ替えると、入れ替えが
        # 2箇所になり、片方だけ直したときの南北反転が静かに通る。
        外周, _ = extract.多角形から部分へ(self.多角形)

        self.assertGreater(外周[0][0], 139.0)
        self.assertLess(外周[0][1], 36.0)

    def test_座標を小数七桁へ丸める(self):
        外周, _ = extract.多角形から部分へ(self.多角形)

        self.assertEqual(外周[0], (139.7912346, 35.6298765))

    def test_穴を外周と分けて持つ(self):
        外周, 穴一覧 = extract.多角形から部分へ(
            self.多角形 + [[[139.795, 35.632], [139.796, 35.632], [139.796, 35.633], [139.795, 35.632]]]
        )

        self.assertEqual(len(外周), 4)
        self.assertEqual(len(穴一覧), 1)
        self.assertEqual(穴一覧[0][0], (139.795, 35.632))

    def test_多角形以外の幾何は部分を持たない(self):
        self.assertEqual(extract.幾何から部分一覧へ({"type": "Point", "coordinates": [0, 0]}), ())

    def test_部分の並びを正規化する(self):
        # libosmium の組み立て順がどうであれ、追跡下の中間データは同じ並びで出る。
        東 = [[[20.0, 0.0], [30.0, 0.0], [30.0, 10.0], [20.0, 0.0]]]
        西 = [[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 0.0]]]

        部分一覧 = extract.幾何から部分一覧へ({"type": "MultiPolygon", "coordinates": [東, 西]})

        self.assertEqual(部分一覧[0][0][0], (0.0, 0.0))
        self.assertEqual(部分一覧[1][0][0], (20.0, 0.0))

    def test_最小点が同じ部分も内容で並ぶ(self):
        # 最小点だけを鍵にすると、同じ最小点を持つ2部分が sorted の安定性に落ちて
        # 組み立て順のまま残る。並びが入力順に依存しないことをここで固定する。
        大 = [[[0.0, 0.0], [9.0, 0.0], [9.0, 9.0], [0.0, 0.0]]]
        小 = [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 0.0]]]

        前 = extract.幾何から部分一覧へ({"type": "MultiPolygon", "coordinates": [大, 小]})
        後 = extract.幾何から部分一覧へ({"type": "MultiPolygon", "coordinates": [小, 大]})

        self.assertEqual(前, 後)


class area_idの綴り(unittest.TestCase):
    def test_偶数のarea_idはwayを指す(self):
        self.assertEqual(extract.area_idを綴る(2 * 154080995), "w154080995")

    def test_奇数のarea_idはrelationを指す(self):
        self.assertEqual(extract.area_idを綴る(2 * 7743566 + 1), "r7743566")

    def test_並べ替えの鍵は数値の大小で並ぶ(self):
        # 文字列のままだと w10 が w9 の前に来る。会場を1つ足しただけで
        # 無関係な差分が出る形になる。
        self.assertEqual(
            sorted(["w10", "w9", "r7"], key=extract.並べ替えの鍵), ["r7", "w9", "w10"]
        )


class 綴りと元の要素の突き合わせ(unittest.TestCase):
    """`綴りが元の要素と合うか` は接頭辞と数値の両方を見る。

    数値だけを比べると、orig_id が偶奇に関わらず id // 2 を返すため非負の id では
    恒真になる（2026-09-05 実測）。静かにずれうるのは接頭辞の方である。
    """

    def test_接頭辞と数値が両方合えば真(self):
        for area_id, 元id, way由来 in (("w20", 20, True), ("r30", 30, False)):
            with self.subTest(area_id=area_id):
                self.assertTrue(extract.綴りが元の要素と合うか(area_id, 元id, way由来))

    def test_数値が合っても接頭辞が逆なら偽(self):
        # この変更の要。数値の比較だけを残した実装はこの2件で赤くなる。
        for area_id, 元id, way由来 in (("w30", 30, False), ("r20", 20, True)):
            with self.subTest(area_id=area_id):
                self.assertFalse(extract.綴りが元の要素と合うか(area_id, 元id, way由来))

    def test_接頭辞が合っても数値が違えば偽(self):
        self.assertFalse(extract.綴りが元の要素と合うか("w20", 21, True))


class 偽のfactory:
    """`create_multipolygon` の結末だけを持つ偽物。

    osmium を1行も通さずに `面の幾何を読む` の分岐を検査するために置く。
    `結末` が例外なら投げ、そうでなければそのまま返す。
    """

    def __init__(self, 結末):
        self.結末 = 結末
        self.呼ばれた = 0

    def create_multipolygon(self, obj):
        self.呼ばれた += 1
        if isinstance(self.結末, Exception):
            raise self.結末
        return self.結末


class 幾何の組み立て(unittest.TestCase):
    def test_RuntimeErrorを握ってNoneを返す(self):
        # 2.34 GiB の実行が RuntimeError: invalid area (area_id=352255768) で
        # 落ちた。自己交差した way は OSM で普通にあり、1件で 20 分の走査を失う。
        factory = 偽のfactory(RuntimeError("invalid area (area_id=44)"))

        self.assertIsNone(extract.面の幾何を読む(factory, object()))
        self.assertEqual(factory.呼ばれた, 1)

    def test_空文字を返す面もNoneになる(self):
        self.assertIsNone(extract.面の幾何を読む(偽のfactory(""), object()))

    def test_組み立てられた文字列はそのまま返る(self):
        生 = '{"type":"MultiPolygon","coordinates":[]}'

        self.assertEqual(extract.面の幾何を読む(偽のfactory(生), object()), 生)

    def test_RuntimeError以外の例外は握らない(self):
        # 握る範囲を広げすぎない pin。ValueError まで飲むと、幾何以外の壊れ方
        # （json や座標の不整合）まで「組み立てられなかった面」に化ける。
        with self.assertRaises(ValueError):
            extract.面の幾何を読む(偽のfactory(ValueError("これは握らない")), object())


class 索引の検証(unittest.TestCase):
    def test_flex_memを通す(self):
        self.assertEqual(extract.索引を検証する("flex_mem"), "flex_mem")

    def test_sparse_file_arrayを通す(self):
        self.assertEqual(
            extract.索引を検証する("sparse_file_array,.cache/osm/nodes.idx"),
            "sparse_file_array,.cache/osm/nodes.idx",
        )

    def test_dense_で始まる索引を落とす(self):
        # node の数ではなく最大 node ID を基準に確保するので、日本全体ではホストの
        # メモリに載らない量になる。ホストに cgroup の境界が無いので、選べる形に
        # しておくこと自体が危ない。見積もりの値は extract.py の落とすメッセージが持つ。
        with self.assertRaises(SystemExit):
            extract.索引を検証する("dense_mmap_array")


def 作る面(area_id, name="名前", 部分一覧=None, tags=None):
    return extract.面(
        area_id=area_id,
        tags={"name": name} if tags is None else tags,
        部分一覧=部分一覧 if 部分一覧 is not None else (部分(正方形(0, 0, 10, 10)),),
    )


def 作る会場(site="w1", exclude=(), override=None):
    return extract.会場(
        site=site,
        display_name="会場",
        osm_name_at_review="会場",
        reviewed="2026-09-03",
        exclude=tuple(exclude),
        override=override or {},
    )


class 敷地を集める(unittest.TestCase):
    def test_venuesに挙げた敷地だけを集める(self):
        集計 = extract.集計()
        err = io.StringIO()

        敷地 = extract.敷地を集める(
            [作る面("w1", name="会場"), 作る面("w2", name="よその面")],
            [作る会場(site="w1")],
            集計,
            err,
        )

        self.assertEqual(set(敷地), {"w1"})

    def test_pbfに敷地が無ければ落ちる(self):
        # 欠けたまま続けると、その会場が語彙から丸ごと消えたことが誰にも見えない。
        with self.assertRaises(SystemExit):
            extract.敷地を集める([], [作る会場(site="w1")], extract.集計(), io.StringIO())

    def test_名前が一致すれば警告を出さず件数だけ増える(self):
        集計 = extract.集計()
        err = io.StringIO()

        extract.敷地を集める([作る面("w1", name="会場")], [作る会場(site="w1")], 集計, err)

        self.assertEqual(集計.突き合わせた要素, 1)
        self.assertEqual(集計.食い違った要素, 0)
        self.assertEqual(err.getvalue(), "")

    def test_名前が食い違えば警告を出して処理を続ける(self):
        集計 = extract.集計()
        err = io.StringIO()

        敷地 = extract.敷地を集める(
            [作る面("w1", name="別の名前")], [作る会場(site="w1")], 集計, err
        )

        self.assertEqual(set(敷地), {"w1"})
        self.assertEqual(集計.突き合わせた要素, 1)
        self.assertEqual(集計.食い違った要素, 1)
        self.assertIn("w1", err.getvalue())


class 棟を選ぶ(unittest.TestCase):
    def 敷地(self, 部分一覧=None):
        return {"w1": 作る面("w1", 部分一覧=部分一覧)}

    def test_敷地の内側の棟を選ぶ(self):
        集計 = extract.集計()

        選んだ, _ = extract.棟を選ぶ(
            [作る面("w2", 部分一覧=(部分(正方形(1, 1, 3, 3)),))],
            self.敷地(),
            [作る会場()],
            集計,
            io.StringIO(),
        )

        self.assertEqual([(v, f.area_id) for v, f in 選んだ], [("w1", "w2")])
        self.assertEqual(集計.矩形が重なった面, 1)
        self.assertEqual(集計.内包された面, 1)

    def test_敷地の外の棟を選ばない(self):
        選んだ, _ = extract.棟を選ぶ(
            [作る面("w2", 部分一覧=(部分(正方形(20, 20, 22, 22)),))],
            self.敷地(),
            [作る会場()],
            extract.集計(),
            io.StringIO(),
        )

        self.assertEqual(選んだ, [])

    def test_excludeに挙げた面を落とす(self):
        集計 = extract.集計()
        err = io.StringIO()

        選んだ, 使った除外 = extract.棟を選ぶ(
            [作る面("w2", 部分一覧=(部分(正方形(1, 1, 3, 3)),))],
            self.敷地(),
            [作る会場(exclude=["w2", "w9"])],
            集計,
            err,
        )

        self.assertEqual(選んだ, [])
        self.assertEqual(集計.excludeで除いた面, 1)
        # w2 は敷地の外接矩形（0,0-10,10）と重なる位置に置いてある。exclude の
        # 判定を内包の判定・矩形判定より前に置く設計（棟を選ぶ のコメント）を
        # ここで pin する。exclude の判定ブロックを矩形判定の後ろへ動かすと、
        # この面が矩形が重なった面へ数えられてしまい、0 との比較が赤くなる。
        self.assertEqual(集計.矩形が重なった面, 0)
        # 実際に落とした id だけが返る。これが中間の source へ載り、pin が
        # venues.toml の宣言と突き合わせる（verify_area_vocab_pin.py）。
        # 候補に現れない w9（綴りを間違えた exclude の形）はここに入らない。入れて
        # しまうと中間の記録が「宣言したものは全部適用した」と主張することになり、
        # pin の照合が綴りの誤りに対して恒久的に緑を返す。
        self.assertEqual(使った除外, {"w2"})

    def test_敷地自身を棟にしない(self):
        選んだ, _ = extract.棟を選ぶ(
            [作る面("w1")], self.敷地(), [作る会場()], extract.集計(), io.StringIO()
        )

        self.assertEqual(選んだ, [])

    def test_上書きのある棟の名前を突き合わせる(self):
        集計 = extract.集計()
        err = io.StringIO()
        上書き = {"w2": extract.棟の上書き(display_name="西ホール", osm_name_at_review="西展示棟", suffix="周辺")}

        extract.棟を選ぶ(
            [作る面("w2", name="西1ホール", 部分一覧=(部分(正方形(1, 1, 3, 3)),))],
            self.敷地(),
            [作る会場(override=上書き)],
            集計,
            err,
        )

        self.assertEqual(集計.突き合わせた要素, 1)
        self.assertEqual(集計.食い違った要素, 1)

    def test_二つの敷地に内包される面で落ちる(self):
        敷地 = {"w1": 作る面("w1"), "w2": 作る面("w2")}

        with self.assertRaises(SystemExit):
            extract.棟を選ぶ(
                [作る面("w3", 部分一覧=(部分(正方形(1, 1, 3, 3)),))],
                敷地,
                [作る会場(site="w1"), 作る会場(site="w2")],
                extract.集計(),
                io.StringIO(),
            )


class ホールを取り分ける(unittest.TestCase):
    def test_ホールの面だけを取り分けて残りを流す(self):
        入力 = [
            作る面("w2", tags={"building": "yes", "name": "棟"}),
            作る面("w20", tags=ホールのタグ),
            作る面("w3"),
        ]
        ホール候補 = []

        流れた = [f.area_id for f in extract.ホールを取り分ける(入力, ホール候補)]

        self.assertEqual(流れた, ["w2", "w3"])
        self.assertEqual([f.area_id for f in ホール候補], ["w20"])


def 作るホール(x0, y0, x1, y1, area_id="w20", tags=None):
    return 作る面(
        area_id,
        tags=ホールのタグ if tags is None else tags,
        部分一覧=(部分(正方形(x0, y0, x1, y1)),),
    )


既定の棟 = [("w1", 作る面("w2", 部分一覧=(部分(正方形(0, 0, 10, 10)),)))]


class ホールを選ぶ(unittest.TestCase):
    def 選ぶ(self, ホール, 棟=None, 会場一覧=None, 集計=None, err=None):
        選んだ, 使った除外 = extract.ホールを選ぶ(
            [ホール],
            既定の棟 if 棟 is None else 棟,
            [作る会場()] if 会場一覧 is None else 会場一覧,
            extract.集計() if 集計 is None else 集計,
            io.StringIO() if err is None else err,
        )
        return [(v, p, f.area_id) for v, p, f in 選んだ], 使った除外

    def test_中心が棟の内側なら親を当てる(self):
        集計 = extract.集計()

        選んだ, 使った除外 = self.選ぶ(作るホール(1, 1, 3, 3), 集計=集計)

        self.assertEqual(選んだ, [("w1", "w2", "w20")])
        self.assertEqual(集計.ホール候補, 1)
        self.assertEqual(集計.棟の矩形に中心が入ったホール, 1)
        self.assertEqual(集計.親を当てたホール, 1)
        self.assertEqual(集計.棟に入らなかったホール, 0)
        self.assertEqual(集計.excludeで除いたホール, 0)
        self.assertEqual(使った除外, set())

    def test_頂点が棟の外へ出ても中心が内側なら親を当てる(self):
        # 東6 の形。右の2頂点が棟の外へ出るが、外接矩形の中心 (5.7, 5) は内側にある。
        # 包含で当てると東6 が落ちる（実測で 0.397 m 外）。包含の最終の判定は Rust の
        # validate_area_table が許容つきで持つ。
        選んだ, _ = self.選ぶ(作るホール(1, 1, 10.4, 9))

        self.assertEqual(選んだ, [("w1", "w2", "w20")])

    def test_中心が棟の外なら落として数える(self):
        # L 字の棟の外接矩形は (0, 0)-(10, 10)。ホールの中心 (6, 6) は窪みの中で、
        # 左下 (3, 3) は棟の内側にある。代表点を左下に取ると親が当たってしまう。
        集計 = extract.集計()
        棟 = [("w1", 作る面("w2", 部分一覧=(部分(L字),)))]

        選んだ, _ = self.選ぶ(作るホール(3, 3, 9, 9), 棟=棟, 集計=集計)

        self.assertEqual(選んだ, [])
        self.assertEqual(集計.棟の矩形に中心が入ったホール, 1)
        self.assertEqual(集計.棟に入らなかったホール, 1)
        self.assertEqual(集計.親を当てたホール, 0)

    def test_中心が棟の穴の中なら当てない(self):
        集計 = extract.集計()
        棟 = [("w1", 作る面("w2", 部分一覧=(部分(正方形(0, 0, 10, 10), 正方形(4, 4, 6, 6)),)))]

        選んだ, _ = self.選ぶ(作るホール(4.5, 4.5, 5.5, 5.5), 棟=棟, 集計=集計)

        self.assertEqual(選んだ, [])
        self.assertEqual(集計.棟に入らなかったホール, 1)

    def test_棟の矩形に中心が入らないホールは数えない(self):
        # 全国のホールの候補はほとんどがここで落ちる。数えると「棟に入らなかった」が
        # 全国の屋内区画の数になって意味を持たない。
        集計 = extract.集計()

        選んだ, _ = self.選ぶ(作るホール(20, 20, 22, 22), 集計=集計)

        self.assertEqual(選んだ, [])
        self.assertEqual(集計.ホール候補, 1)
        self.assertEqual(集計.棟の矩形に中心が入ったホール, 0)
        self.assertEqual(集計.棟に入らなかったホール, 0)

    def test_二つの棟に中心を持つホールで止まる(self):
        棟 = [
            ("w1", 作る面("w2", 部分一覧=(部分(正方形(0, 0, 10, 10)),))),
            ("w1", 作る面("w3", 部分一覧=(部分(正方形(0, 0, 10, 10)),))),
        ]
        標準エラー = io.StringIO()

        with contextlib.redirect_stderr(標準エラー), self.assertRaises(SystemExit):
            self.選ぶ(作るホール(1, 1, 3, 3), 棟=棟)

        self.assertIn("w20 の外接矩形の中心が複数の棟に入っている: w2, w3", 標準エラー.getvalue())

    def test_excludeに挙げたホールは親を当てる前に落として記録する(self):
        # 中心を全ての棟の外接矩形の外に置く。exclude の照合を矩形の絞り込みより
        # 後ろへ動かすと、ここでは矩形の段で落ちて除外として記録されない。実データの
        # 除外する6件はどれも中心が棟の内側にあるので、順を入れ替えても中間の
        # applied_exclude は変わらず、この1本だけが順を守る。
        #
        # 候補に現れない w9（綴りを間違えた exclude の形）は使った除外に入らない。棟の側の
        # test_excludeに挙げた面を落とす と同じ理由で、入れると pin の照合が綴りの誤りに
        # 対して恒久的に緑を返す。
        集計 = extract.集計()

        選んだ, 使った除外 = self.選ぶ(
            作るホール(20, 20, 22, 22), 会場一覧=[作る会場(exclude=["w20", "w9"])], 集計=集計
        )

        self.assertEqual(選んだ, [])
        self.assertEqual(使った除外, {"w20"})
        self.assertEqual(集計.excludeで除いたホール, 1)
        self.assertEqual(集計.棟の矩形に中心が入ったホール, 0)

    def test_excludeに挙げたホールは棟の内側にあっても親を当てない(self):
        # 上の1本は中心を棟の外接矩形の外に置くので、除外の continue を外しても矩形の
        # 段で落ちて緑のまま通る。こちらは親が当たる位置に置く。
        集計 = extract.集計()

        選んだ, 使った除外 = self.選ぶ(
            作るホール(1, 1, 3, 3), 会場一覧=[作る会場(exclude=["w20"])], 集計=集計
        )

        self.assertEqual(選んだ, [])
        self.assertEqual(使った除外, {"w20"})
        self.assertEqual(集計.親を当てたホール, 0)
        self.assertEqual(集計.棟の矩形に中心が入ったホール, 0)

    def test_複数の部分を持つ棟の二つ目の部分に中心があれば親を当てる(self):
        # 外接矩形は両方の部分を覆うので矩形の段は通る。どれかの部分に入れば親になる。
        棟 = [
            (
                "w1",
                作る面(
                    "w2",
                    部分一覧=(部分(正方形(0, 0, 10, 10)), 部分(正方形(20, 0, 30, 10))),
                ),
            )
        ]

        選んだ, _ = self.選ぶ(作るホール(21, 1, 23, 3), 棟=棟)

        self.assertEqual(選んだ, [("w1", "w2", "w20")])

    def test_会場は親の棟の敷地になる(self):
        棟 = [
            ("w1", 作る面("w2", 部分一覧=(部分(正方形(0, 0, 10, 10)),))),
            ("w5", 作る面("w6", 部分一覧=(部分(正方形(20, 20, 30, 30)),))),
        ]

        選んだ, _ = self.選ぶ(
            作るホール(21, 21, 23, 23),
            棟=棟,
            会場一覧=[作る会場(site="w1"), 作る会場(site="w5")],
        )

        self.assertEqual(選んだ, [("w5", "w6", "w20")])

    def test_上書きのあるホールの名前を突き合わせる(self):
        集計 = extract.集計()
        err = io.StringIO()
        上書き = {
            "w20": extract.棟の上書き(display_name=None, osm_name_at_review="東4ホール", suffix=None)
        }

        self.選ぶ(
            作るホール(1, 1, 3, 3, tags={**ホールのタグ, "name": "東4ホール改"}),
            会場一覧=[作る会場(override=上書き)],
            集計=集計,
            err=err,
        )

        self.assertEqual(集計.突き合わせた要素, 1)
        self.assertEqual(集計.食い違った要素, 1)
        self.assertIn("w20", err.getvalue())


class 未使用の宣言を数える(unittest.TestCase):
    def test_どこにも使われなかったexcludeを未使用として数える(self):
        集計 = extract.集計()
        err = io.StringIO()

        extract.未使用の宣言を数える([作る会場(exclude=["w9"])], set(), set(), 集計, err)

        self.assertEqual(集計.未使用のexclude, 1)
        self.assertIn("w9", err.getvalue())

    def test_棟かホールが使ったexcludeは未使用に数えない(self):
        # 除外した面は採られないので、採った面は空になる。未使用かどうかは使った
        # 除外の側でしか決まらない。
        集計 = extract.集計()
        err = io.StringIO()

        extract.未使用の宣言を数える(
            [作る会場(exclude=["w2", "w20"])], set(), {"w2", "w20"}, 集計, err
        )

        self.assertEqual(集計.未使用のexclude, 0)
        self.assertEqual(err.getvalue(), "")

    def test_採られなかったoverrideを未使用として数える(self):
        集計 = extract.集計()
        err = io.StringIO()
        上書き = {"w9": extract.棟の上書き(display_name=None, osm_name_at_review="棟", suffix=None)}

        extract.未使用の宣言を数える([作る会場(override=上書き)], {"w2"}, set(), 集計, err)

        self.assertEqual(集計.未使用のoverride, 1)
        self.assertIn("w9", err.getvalue())
        self.assertIn("棟としてもホールとしても採られなかった", err.getvalue())

    def test_ホールに当たったoverrideは未使用に数えない(self):
        集計 = extract.集計()
        上書き = {
            "w20": extract.棟の上書き(display_name=None, osm_name_at_review="東4ホール", suffix=None)
        }

        extract.未使用の宣言を数える(
            [作る会場(override=上書き)], {"w2", "w20"}, set(), 集計, io.StringIO()
        )

        self.assertEqual(集計.未使用のoverride, 0)


class 棟とホールを選ぶ(unittest.TestCase):
    def test_棟より前に現れたホールにも親を当て除外と宣言を両方から数える(self):
        # 面の流れは pbf の走査と同じく1回しか食えない形（iter）で渡す。ホールの w20 は
        # 親の棟 w2 より前に現れる。棟の w3 とホールの w21 を1件ずつ除外し、ホールの
        # w20 に override を置く。
        棟のタグ = {"building": "yes", "name": "棟"}
        面一覧 = iter(
            [
                作るホール(1, 1, 3, 3),
                作るホール(5, 5, 6, 6, area_id="w21"),
                作る面("w2", tags=棟のタグ, 部分一覧=(部分(正方形(0.5, 0.5, 9.5, 9.5)),)),
                作る面("w3", tags=棟のタグ, 部分一覧=(部分(正方形(1, 1, 2, 2)),)),
            ]
        )
        上書き = {
            "w20": extract.棟の上書き(display_name=None, osm_name_at_review="東4ホール", suffix=None)
        }
        会場一覧 = [作る会場(exclude=["w3", "w21"], override=上書き)]
        集計 = extract.集計()

        棟, ホール, 使った除外 = extract.棟とホールを選ぶ(
            面一覧, {"w1": 作る面("w1")}, 会場一覧, 集計, io.StringIO()
        )

        self.assertEqual([(v, f.area_id) for v, f in 棟], [("w1", "w2")])
        self.assertEqual([(v, p, f.area_id) for v, p, f in ホール], [("w1", "w2", "w20")])
        self.assertEqual(使った除外, {"w3", "w21"})
        self.assertEqual(集計.未使用のexclude, 0)
        self.assertEqual(集計.未使用のoverride, 0)


class 集計の表示(unittest.TestCase):
    def test_各欄を見出しと組にして順に出す(self):
        # 各欄に互いに異なる値を入れる。見出しと値の組を取り違えると行が食い違う。
        集計 = extract.集計(
            走査した面=1,
            タグ条件を満たした面=2,
            幾何にできなかった面=3,
            excludeで除いた面=4,
            矩形が重なった面=5,
            内包された面=6,
            ホール候補=7,
            excludeで除いたホール=8,
            棟の矩形に中心が入ったホール=9,
            棟に入らなかったホール=10,
            親を当てたホール=11,
            突き合わせた要素=12,
            食い違った要素=13,
            未使用のexclude=14,
            未使用のoverride=15,
        )
        err = io.StringIO()

        extract.集計を出す(集計, 16, 17, err)

        self.assertEqual(
            err.getvalue().splitlines(),
            [
                "走査した面（2パス目）: 1 件",
                "タグ条件（棟かホール）を満たした面: 2 件",
                "幾何を組み立てられなかった面（両パス合計）: 3 件",
                "exclude で除いた面: 4 件",
                "敷地の外接矩形に重なった面: 5 件",
                "敷地に内包された面: 6 件",
                "ホールの候補: 7 件",
                "exclude で除いたホール: 8 件",
                "棟の外接矩形に中心が入ったホール: 9 件",
                "棟に入らなかったホール: 10 件",
                "親を当てたホール: 11 件",
                "書き出した敷地: 16 件",
                "書き出した棟: 17 件",
                "osm_name_at_review と突き合わせた要素: 12 件",
                "名前が食い違った要素: 13 件",
                "未使用の exclude: 14 件",
                "未使用の override: 15 件",
            ],
        )


class 文書の組み立て(unittest.TestCase):
    def 組み立てる(self, 棟=None, 抽出日="2026-09-03", 使った除外=(), ホール=None):
        return extract.文書を組み立てる(
            {"w1": 作る面("w1", name="会場")},
            棟 if 棟 is not None else [],
            ホール if ホール is not None else [],
            "japan-260901.osm.pbf",
            "b4b6b4b2bec7ab023fdd1d4ff2ec3a3a",
            抽出日,
            set(使った除外),
        )

    def test_sourceにpbf名とmd5と抽出日が入る(self):
        source = self.組み立てる()["source"]

        self.assertEqual(source["pbf"], "japan-260901.osm.pbf")
        self.assertEqual(source["md5"], "b4b6b4b2bec7ab023fdd1d4ff2ec3a3a")
        self.assertEqual(source["extracted_at"], "2026-09-03")

    def test_sourceに実際に適用した除外が数値順で入る(self):
        # 並びは features と同じ数値順にする。set の反復順のままだと、同じ pbf を
        # 回し直しただけで追跡下の中間に差分が出る。
        source = self.組み立てる(使った除外=["w10", "r3", "w9"])["source"]

        self.assertEqual(source["applied_exclude"], ["r3", "w9", "w10"])

    def test_適用が1件も無ければsourceの除外は空になる(self):
        # 空の配列で持つ。キーごと消すと「除外が無かった」と「記録する側が
        # 壊れている」を pin が区別できない。
        self.assertEqual(self.組み立てる()["source"]["applied_exclude"], [])

    def test_抽出日は引数のとおりに入る(self):
        # スクリプトが現在時刻を読むと、同じ pbf から回し直しただけで追跡下の
        # 中間データに差分が出る。入力が変わったのか回した日が違うだけなのかを、
        # 差分から読めなくなる。
        self.assertEqual(self.組み立てる(抽出日="1999-12-31")["source"]["extracted_at"], "1999-12-31")

    def test_敷地のvenueは自分自身になる(self):
        特徴 = self.組み立てる()["features"][0]

        self.assertEqual(特徴["properties"]["role"], "site")
        self.assertEqual(特徴["properties"]["venue"], "w1")
        self.assertEqual(特徴["properties"]["osm_name"], "会場")

    def test_棟のvenueは所属する敷地になる(self):
        文書 = self.組み立てる(棟=[("w1", 作る面("w2", name="西展示棟"))])

        棟 = 文書["features"][1]
        self.assertEqual(棟["id"], "w2")
        self.assertEqual(棟["properties"]["role"], "building")
        self.assertEqual(棟["properties"]["venue"], "w1")
        self.assertEqual(棟["properties"]["osm_name"], "西展示棟")

    def test_特徴の並びが数値順で決定的である(self):
        文書 = self.組み立てる(
            棟=[("w1", 作る面("w10")), ("w1", 作る面("w9"))]
        )

        self.assertEqual([f["id"] for f in 文書["features"]], ["w1", "w9", "w10"])

    def test_幾何はMultiPolygonで経度緯度の順に出る(self):
        幾何 = self.組み立てる()["features"][0]["geometry"]

        self.assertEqual(幾何["type"], "MultiPolygon")
        self.assertEqual(幾何["coordinates"][0][0][0], [0, 0])
        self.assertEqual(len(幾何["coordinates"][0]), 1)

    def test_穴を外周の後ろに並べる(self):
        文書 = extract.文書を組み立てる(
            {"w1": 作る面("w1", 部分一覧=(部分(正方形(0, 0, 10, 10), 正方形(4, 4, 6, 6)),))},
            [],
            [],
            "p",
            "m",
            "2026-09-03",
            set(),
        )

        多角形 = 文書["features"][0]["geometry"]["coordinates"][0]
        self.assertEqual(len(多角形), 2)
        self.assertEqual(多角形[1][0], [4, 4])

    def test_ホールは親とvenueを持つ(self):
        文書 = self.組み立てる(
            棟=[("w1", 作る面("w2", name="東展示棟"))],
            ホール=[("w1", "w2", 作る面("w20", name="東4ホール"))],
        )

        属性 = 文書["features"][2]["properties"]
        self.assertEqual(
            属性, {"role": "hall", "osm_name": "東4ホール", "venue": "w1", "parent": "w2"}
        )
        self.assertEqual(list(属性), ["role", "osm_name", "venue", "parent"])

    def test_棟と敷地はparentを持たない(self):
        # 既存の13件の Feature が再抽出の前後で byte で変わらないことの前提。
        文書 = self.組み立てる(
            棟=[("w1", 作る面("w2", name="東展示棟"))],
            ホール=[("w1", "w2", 作る面("w20", name="東4ホール"))],
        )

        self.assertEqual(list(文書["features"][0]["properties"]), ["role", "osm_name", "venue"])
        self.assertEqual(list(文書["features"][1]["properties"]), ["role", "osm_name", "venue"])

    def test_役割の順で敷地と棟とホールが並ぶ(self):
        # w5 は数値では w30 より前だが、role で後ろへ並ぶ。
        文書 = self.組み立てる(
            棟=[("w1", 作る面("w30"))],
            ホール=[("w1", "w30", 作る面("w5"))],
        )

        self.assertEqual([f["id"] for f in 文書["features"]], ["w1", "w30", "w5"])


class 書き先の検査(unittest.TestCase):
    """`書き先を確かめる` は 2.34 GiB を読む前に置き場の綴りの誤りを返す。"""

    def test_親が存在すれば通る(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(extract.書き先を確かめる(Path(d) / "out.geojson"))

    def test_親が無ければ落ちる(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                extract.書き先を確かめる(Path(d) / "無い" / "out.geojson")

    def test_親がディレクトリでなければ落ちる(self):
        with tempfile.TemporaryDirectory() as d:
            ファイル = Path(d) / "ファイル"
            ファイル.write_text("", encoding="utf-8")

            with self.assertRaises(SystemExit):
                extract.書き先を確かめる(ファイル / "out.geojson")

    def test_置き場そのものがディレクトリなら落ちる(self):
        # 親は在って書けるので、親だけを見ると通る。通すと 28 分の走査のあとで
        # write_text が IsADirectoryError を投げ、集計も出力も残らない。
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                extract.書き先を確かめる(Path(d))

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "root は書き込み権限の無いディレクトリにも書けるので、この枝を作れない",
    )
    def test_親に書けなければ落ちる(self):
        with tempfile.TemporaryDirectory() as d:
            置き場 = Path(d) / "読むだけ"
            置き場.mkdir(mode=0o500)

            with self.assertRaises(SystemExit):
                extract.書き先を確かめる(置き場 / "out.geojson")


class pbfのmd5の突き合わせ(unittest.TestCase):
    def 置く(self, ディレクトリ, 記録=None):
        pbf = Path(ディレクトリ) / "japan-260901.osm.pbf"
        pbf.write_bytes(b"OSMHeader")
        if 記録 is not None:
            (Path(ディレクトリ) / "japan-260901.osm.pbf.md5").write_text(
                記録, encoding="utf-8"
            )
        return pbf

    def test_読んだバイト列から求める(self):
        # 記録された値を写すのではなく、実際に読んだバイト列から出していること。
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                extract.pbfのmd5(self.置く(d)),
                hashlib.md5(b"OSMHeader", usedforsecurity=False).hexdigest(),
            )

    def test_サイドカーと一致すれば通る(self):
        値 = hashlib.md5(b"OSMHeader", usedforsecurity=False).hexdigest()
        with tempfile.TemporaryDirectory() as d:
            pbf = self.置く(d, f"{値}  japan-260901.osm.pbf\n")

            self.assertEqual(extract.pbfのmd5(pbf), 値)

    def test_サイドカーと食い違えば落ちる(self):
        with tempfile.TemporaryDirectory() as d:
            pbf = self.置く(d, "0" * 32 + "  japan-260901.osm.pbf\n")

            with self.assertRaises(SystemExit):
                extract.pbfのmd5(pbf)

    def test_サイドカーが無ければ素通りする(self):
        # 取得を経ていない手元のファイルでも抽出は回る。取得時の照合は fetch.py の
        # 責務で、ここは「あれば見る」層である。
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(len(extract.pbfのmd5(self.置く(d))), 32)

    def test_大文字の16進を書いたサイドカーでも通る(self):
        # fetch.py の `サイドカーの行を読む` は [0-9a-fA-F]{32} で受理し、`md5が一致する`
        # は 期待.lower() で比べる。ここが大小を区別すると、取得が受理して書いたサイドカーを
        # 抽出が拒む組み合わせが作れる。
        値 = hashlib.md5(b"OSMHeader", usedforsecurity=False).hexdigest()
        with tempfile.TemporaryDirectory() as d:
            pbf = self.置く(d, f"{値.upper()}  japan-260901.osm.pbf\n")

            self.assertEqual(extract.pbfのmd5(pbf), 値)

    def test_一致した結末を出す(self):
        値 = hashlib.md5(b"OSMHeader", usedforsecurity=False).hexdigest()
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            pbf = self.置く(d, f"{値}  japan-260901.osm.pbf\n")

            extract.pbfのmd5(pbf, err)

        self.assertEqual(err.getvalue(), "md5: サイドカーと一致した\n")

    def test_サイドカーが無い結末を出す(self):
        # 「一致した」と「そもそも見ていない」がどちらも無言だと、実行の記録から
        # 区別できない。0 件・空・緑を健全の根拠にしないという規律の、この層での現れ。
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            extract.pbfのmd5(self.置く(d), err)

        self.assertEqual(err.getvalue(), "md5: サイドカーが無いので照合していない\n")

    def test_食い違いはerrを渡しても落ちる(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            pbf = self.置く(d, "0" * 32 + "  japan-260901.osm.pbf\n")

            with self.assertRaises(SystemExit):
                extract.pbfのmd5(pbf, err)

        self.assertEqual(err.getvalue(), "")


class CLIの既定(unittest.TestCase):
    """`引数を読む` が持つ既定を exact で pin する。

    `引数を読む` は osmium を1行も通らずに呼べる純粋な層である（2026-09-05 実測）。
    だから既定を exact で pin する。

    ここが持つのは、追跡下の書き先・venues の置き場・索引の既定・required の有無の
    4つ。どれも黙って変わると、抽出が別の場所を読み書きしたまま緑で通る。
    """

    def 読む(self, 追加=()):
        return extract.引数を読む(
            ["--pbf", "x.pbf", "--extracted-at", "2026-09-05", *追加]
        )

    def test_outの既定はスクリプトと同じディレクトリのintermediate_geojson(self):
        self.assertEqual(
            self.読む().out, Path(extract.__file__).resolve().parent / "intermediate.geojson"
        )

    def test_venuesの既定はスクリプトと同じディレクトリのvenues_toml(self):
        self.assertEqual(
            self.読む().venues, Path(extract.__file__).resolve().parent / "venues.toml"
        )

    def test_indexの既定はflex_mem(self):
        self.assertEqual(self.読む().index, "flex_mem")

    def test_pbfとextracted_atは必須(self):
        # 既定を与えてしまうと、渡し忘れた実行が「どこかの pbf を今日の日付で」
        # 静かに走る。required であること自体がこの層の検査である。
        for 欠けた in (
            ["--extracted-at", "2026-09-05"],
            ["--pbf", "x.pbf"],
        ):
            with self.subTest(引数=欠けた):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        extract.引数を読む(欠けた)

    def test_pbfとoutとvenuesはPathになる(self):
        引数 = self.読む(["--out", "o.geojson", "--venues", "v.toml"])
        self.assertEqual(
            [isinstance(引数.pbf, Path), isinstance(引数.out, Path), isinstance(引数.venues, Path)],
            [True, True, True],
        )

    def test_渡した索引はそのまま通る(self):
        # 索引の検証は 索引を検証する の責務で、ここは受け取るだけである。
        self.assertEqual(self.読む(["--index", "sparse_file_array,x.idx"]).index, "sparse_file_array,x.idx")


class mainの前段の検査(unittest.TestCase):
    """`main` が pbf を読む前に取り付けた検査が、実際に取り付いていることを見る。

    `main` は pbf を読む手前まで osmium を一度も import せずに到達する（2026-09-05 実測）
    ので、前段の検査の取り付けをここで見る。関数側（`日付を検証する` /
    `索引を検証する`）が守られていても、`main` からの呼び出しが消えたことは誰も見て
    いなかった。消えると `dense_*` の索引が素通りして最大 node ID 基準の確保へ進む形と、
    追跡下の `extracted_at` へ名乗りと違う綴りが入る形が、どちらも全件緑のまま戻る。

    どの検査で止まったかを文言で見分ける。`SystemExit` だけを見ると、3つの枝の
    どれを外しても別の枝が拾って緑になる。
    """

    def 落ちる(self, 引数):
        元 = sys.argv
        sys.argv = ["extract.py", *引数]
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit):
                    extract.main()
        finally:
            sys.argv = 元
        return err.getvalue()

    def test_抽出日の綴りをpbfを読む前に見る(self):
        self.assertIn(
            "--extracted-at が YYYY-MM-DD でない",
            self.落ちる(["--pbf", "無い.pbf", "--extracted-at", "20260905"]),
        )

    def test_pbfの存在を見る(self):
        self.assertIn(
            "が無い", self.落ちる(["--pbf", "無い.pbf", "--extracted-at", "2026-09-05"])
        )

    def test_索引をpbfを読む前に見る(self):
        with tempfile.TemporaryDirectory() as d:
            pbf = Path(d) / "x.osm.pbf"
            pbf.write_bytes(b"OSMHeader")

            出力 = self.落ちる(
                [
                    "--pbf",
                    str(pbf),
                    "--extracted-at",
                    "2026-09-05",
                    "--index",
                    "dense_hash_map",
                ]
            )

        self.assertIn("は使えない", 出力)
        # md5 の行が出ていないこと。索引の検査が md5（本番では 2.34 GiB を1回読む）
        # より前に在ることを、順序として見る。
        self.assertNotIn("md5:", 出力)


if __name__ == "__main__":
    unittest.main()
