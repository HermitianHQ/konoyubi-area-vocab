#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
# /// script
# requires-python = ">=3.11"
# dependencies = ["osmium==4.3.1"]
# ///
"""pbf から会場の敷地と棟とホールを取り出し、中間 GeoJSON を書く。

`venues.toml` が OSM 要素 ID で名指しした敷地と、その内側の棟と、棟の中のホールを
集める。

規則 A（棟の自動抽出の条件4）はここでは判定しない。閾値の canonical は
`crates/konoyubi-core/src/area_table_check.rs` にあり、規約の判定は
`validate_area_table` が持つ。ここへ写すと canonical が2つになる。

`AreaId` の綴りも検査しない。綴りは osmium の area id から算術で導くので、壊れた
綴りを作れる経路が無い。`venues.toml` 側の綴りの誤りは層ごとに捕まえ方が違う。
敷地は「pbf に無い」で即座に落ちる。override は `build.py` が「宙に浮いた上書き」
として落とす（override 対象は中間から消えないので、当たらない override は書き損じ
だと言い切れる）。exclude だけは同じ形が使えない。正しく外れた要素も中間から消える
ため、「正しく外れた」と「綴りを誤って空振りした」を中間からは区別できないためで
ある。だから実際に落とした集合を `source.applied_exclude` へ記録し、
`verify_area_vocab_pin.py` に照合させる（理由は `棟を選ぶ` の docstring）。
綴りの文法の canonical は `crates/konoyubi-core/src/types.rs` の `AreaId` である。

2 パスで読む。1 パス目で敷地の幾何を集め、2 パス目でその内側の棟を判定する。
1 パスで済ませると、ファイル上で敷地より前に現れた棟を判定できない。2 パス目は
ホールの候補も集め（`ホールを取り分ける`）、棟が決まった後に親の棟を当てる
（`ホールを選ぶ`）。ホールも棟より前に現れうるので、棟と同じ理由で後回しにする。

osmium は `pbfから面を読む` の中でだけ import する。それ以外は標準ライブラリだけで
動くので、pbf も wheel も無い環境（CI を含む）で `test_extract.py` が走る。
"""

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import NoReturn

# OSM の座標の1量子は 1e-7 度なので、7桁は情報を落とさない。丸めないと float が
# 17 桁で出て、情報を増やさずに中間データだけが数倍になる。
座標の桁 = 7

# 外積を 0 とみなす閾値（度^2）。信号と誤差の両側から挟んで決める。どちらも
# 辺長に比例するので、辺長の幅を固定しないと閾値は決まらない。
#
# 信号: 座標は 座標の桁 へ丸めてあるので、線から外れた点は最低でも1量子
# （1e-7 度）離れる。外積はそこへ辺長が乗るので、最も短い辺（建物の1辺は
# 1e-5 度、約 1 m のオーダー）でも 1e-12 になる。
# 誤差: 経度 139 度台の double の刻みは 2.8e-14（実測 math.ulp(139.7)）で、丸めた
# 十進を double へ写した時点でその半分までずれる。外積はこのずれにも辺長を乗せる
# ので、最も長い辺（敷地の1辺は 1e-2 度、約 1 km のオーダー）では 1e-15 に届く。
#
# 1e-14 は誤差の1桁上、最も弱い信号の2桁下にある。辺長の想定（1e-5 〜 1e-2 度）は
# 中間データの最長の辺を測って確かめる。想定を超える辺が出たら導出を取り直すこと。
外積の零 = 1e-14

# 点が線分の範囲に収まっているとみなす余裕（度）。1e-12 度は 1e-7 m にあたる。
座標の余裕 = 1e-12

# 中間の Feature の role と、同じ会場の中での並びの順。build.py の `役割` もここから
# 導く。
役割の順 = {"site": 0, "building": 1, "hall": 2}


def 落とす(理由: str) -> NoReturn:
    print(f"NG: {理由}", file=sys.stderr)
    sys.exit(1)


@dataclasses.dataclass(frozen=True)
class 棟の上書き:
    """`[venue.override.<AreaId>]`。

    `display_name` と `suffix` は未指定のまま持つ。既定値を決めるのは build.py で
    ある。ここで既定を埋めると、既定の canonical が2箇所になる。
    """

    display_name: str | None
    osm_name_at_review: str
    suffix: str | None


@dataclasses.dataclass(frozen=True)
class 会場:
    site: str
    display_name: str
    osm_name_at_review: str
    reviewed: str
    exclude: tuple
    override: dict


def 必須の文字列(表, キー, 場所) -> str:
    値 = 表.get(キー)
    if not isinstance(値, str) or not 値.strip():
        落とす(f"{場所}: {キー} が無いか空である")
    return 値


def 日付を検証する(値: str, 場所: str) -> str:
    """名乗りどおり YYYY-MM-DD だけを通し、通った値をそのまま返す。

    `datetime.date.fromisoformat` は Python 3.11 以降 `20260903` も `2026-W36-4` も
    `2026W364` も通す（3.11.15 / 3.12.12 / 3.14.7 で実測）。`--help` もエラー文も
    YYYY-MM-DD と名乗っているので、fromisoformat だけに任せると名乗りより広い範囲が
    通る。通った値は正規化されずに追跡下の `source.extracted_at` と venues.toml の
    `reviewed` へ逐語で入るため、同じ日を指す別の綴りが追跡物へ紛れ込む。

    形を見たうえで fromisoformat も通す。`2026-02-30` は形に合うが暦日として存在
    しない。
    """
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", 値) is None:
        落とす(f"{場所} が YYYY-MM-DD でない: {値}")
    try:
        datetime.date.fromisoformat(値)
    except ValueError:
        落とす(f"{場所} が暦日として存在しない: {値}")
    return 値


def 会場一覧を読む(path: Path) -> list:
    """venues.toml を読んで検査する。

    venues.toml の読み手はこの1本である。同じディレクトリの build.py は自前の
    読み手を持たず、この関数を import して呼ぶ。必須キー・型・reviewed の日付・
    site の重複を見るのはここだけで、schema の canonical はこの実装である。
    build.py が別に足すのは schema ではないもの（未知キーの検出と、exclude と
    override が中間データに実在する棟を指しているかの当たり方）なので、schema を
    変えるときに開く場所はここ1箇所である。
    """
    with open(path, "rb") as f:
        生 = tomllib.load(f)
    項目 = 生.get("venue")
    if not isinstance(項目, list) or not 項目:
        落とす(f"{path} に [[venue]] が1件も無い")
    会場たち = []
    見た = set()
    for 番号, 表 in enumerate(項目, start=1):
        場所 = f"{path} の [[venue]] {番号} 件目"
        if not isinstance(表, dict):
            落とす(f"{場所}: [[venue]] の要素が表になっていない")
        site = 必須の文字列(表, "site", 場所)
        if site in 見た:
            落とす(f"{場所}: site {site} が重複している")
        見た.add(site)
        # --extracted-at と同じ検査へ寄せる。同じ日付の形を2つの綴りで持たない。
        reviewed = 日付を検証する(
            必須の文字列(表, "reviewed", 場所), f"{場所}: reviewed"
        )
        除外 = 表.get("exclude", [])
        if not isinstance(除外, list) or any(not isinstance(v, str) for v in 除外):
            落とす(f"{場所}: exclude は文字列の配列であること")
        上書き = {}
        override表 = 表.get("override", {})
        if not isinstance(override表, dict):
            落とす(f"{場所}: override が表になっていない")
        for 棟id, 中身 in override表.items():
            if not isinstance(中身, dict):
                落とす(f"{場所}: [venue.override.{棟id}] が表になっていない")
            上書き[棟id] = 棟の上書き(
                display_name=中身.get("display_name"),
                osm_name_at_review=必須の文字列(
                    中身, "osm_name_at_review", f"{場所} の override {棟id}"
                ),
                suffix=中身.get("suffix"),
            )
        会場たち.append(
            会場(
                site=site,
                display_name=必須の文字列(表, "display_name", 場所),
                osm_name_at_review=必須の文字列(表, "osm_name_at_review", 場所),
                reviewed=reviewed,
                exclude=tuple(除外),
                override=上書き,
            )
        )
    return 会場たち


def 外積(a, b, c) -> float:
    """a→b と a→c の外積。符号が c のある側を表す。

    経度と緯度をそのまま使う。内外と交差の判定は軸ごとの拡大縮小で不変なので、
    メートルへ直す必要がない。面積と距離は不変ではないが、それらはここでは
    扱わない（規則 A の判定は Rust 側）。
    """
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def 環の内側か(環, 点) -> bool:
    """点が環の内側にあるか。ray casting。

    境界そのものに乗る点の扱いは定義しない。`crates/konoyubi-core/src/geo.rs` の
    `ring_contains_point` と同じ走らせ方をする。
    """
    if len(環) < 3:
        return False
    内側 = False
    j = len(環) - 1
    for i in range(len(環)):
        経度i, 緯度i = 環[i]
        経度j, 緯度j = 環[j]
        if (緯度i > 点[1]) != (緯度j > 点[1]):
            t = (点[1] - 緯度i) / (緯度j - 緯度i)
            交点の経度 = 経度i + t * (経度j - 経度i)
            if 点[0] < 交点の経度:
                内側 = not 内側
        j = i
    return 内側


def 線分上か(a, b, 点) -> bool:
    if abs(外積(a, b, 点)) > 外積の零:
        return False
    return (
        min(a[0], b[0]) - 座標の余裕 <= 点[0] <= max(a[0], b[0]) + 座標の余裕
        and min(a[1], b[1]) - 座標の余裕 <= 点[1] <= max(a[1], b[1]) + 座標の余裕
    )


def 環の上か(環, 点) -> bool:
    j = len(環) - 1
    for i in range(len(環)):
        if 線分上か(環[j], 環[i], 点):
            return True
        j = i
    return False


def 環の内側か境界上か(環, 点) -> bool:
    """境界に乗る点を内側とみなす。

    敷地の外周に頂点を載せた棟は実データで普通にある。ray casting だけだと、
    そういう頂点の答えは走査の向きで決まる（正方形の右辺に乗る点は外側、
    左辺に乗る点は内側と出る）。Rust 側の `point_inside_inclusive` が距離の
    許容で同じことをしている。
    """
    return 環の上か(環, 点) or 環の内側か(環, 点)


def 部分の領域か(部分, 点) -> bool:
    """点が部分（外周1本と穴 0 本以上）の領域にあるか。境界上を含む。"""
    外周, 穴一覧 = 部分
    return 環の内側か境界上か(外周, 点) and not any(
        環の内側か(穴, 点) and not 環の上か(穴, 点) for 穴 in 穴一覧
    )


def 小区間の中点(環, 相手の環一覧):
    """環の各辺を相手の環の辺との交点（端を含む）で割ったときの、各小区間の中点。

    相手の頂点が辺に触れる点も、共線の重なりの端も、そこで交わる相手の辺との交点として
    拾える。小区間の内側では相手の境界と出会わないので、中点がその小区間を代表する。
    """
    中点 = []
    j = len(環) - 1
    for i in range(len(環)):
        a, b = 環[j], 環[i]
        j = i
        パラメータ = [0.0, 1.0]
        for 相手 in 相手の環一覧:
            m = len(相手) - 1
            for k in range(len(相手)):
                c, d = 相手[m], 相手[k]
                m = k
                分母 = (b[0] - a[0]) * (d[1] - c[1]) - (b[1] - a[1]) * (d[0] - c[0])
                if abs(分母) <= 外積の零:
                    continue
                t = ((c[0] - a[0]) * (d[1] - c[1]) - (c[1] - a[1]) * (d[0] - c[0])) / 分母
                u = ((c[0] - a[0]) * (b[1] - a[1]) - (c[1] - a[1]) * (b[0] - a[0])) / 分母
                if 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0:
                    パラメータ.append(t)
        パラメータ.sort()
        for t0, t1 in zip(パラメータ, パラメータ[1:]):
            if t1 > t0:
                t = (t0 + t1) / 2
                中点.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
    return 中点


def 内点(環):
    """環の真の内側の点を1つ返す。取れなければ None。

    頂点の緯度のうち小さい方から2つの間の水平線で環を切り、最初の区間の中点を返す。
    水平線はどの頂点も通らないので、交点の数は偶数で、区間の中点は環の真の内側にある。
    """
    緯度 = sorted({点[1] for 点 in 環})
    if len(緯度) < 2:
        return None
    y = (緯度[0] + 緯度[1]) / 2
    経度 = []
    j = len(環) - 1
    for i in range(len(環)):
        (xi, yi), (xj, yj) = 環[i], 環[j]
        j = i
        if (yi > y) != (yj > y):
            経度.append(xi + (y - yi) * (xj - xi) / (yj - yi))
    経度.sort()
    if len(経度) < 2:
        return None
    return ((経度[0] + 経度[1]) / 2, y)


def 部分に含まれるか(部分, 環) -> bool:
    """環が部分（外周1本と穴 0 本以上）の内側へ完全に収まるか。

    位相の特徴づけから導く。環の内部が連結なら、部分の境界が環の内部を通らないとき環の
    内部は丸ごと部分の中か外にあり、内点が1つ部分にあれば中である。2つ見る。
    (1) 部分のどの環（外周と穴）の辺を環との交点で割った小区間の中点も、環の真の内側に
    無い (2) 環の内点が部分の領域にある。頂点が部分の外にある環は (1) か (2) で落ちるので、
    頂点を別に見ない。Rust 側の `part_within_part` は許容 1 m に上限を付けるために頂点を見るが、
    ここは許容を持たない。内点の取れない面積の無い環は含まない。(1) は環の真の内側を見るので
    そうした環には効かず、(2) も問えないので、部分からはみ出す環まで含んでしまう。

    境界上の有限の点（頂点、辺の交差）だけを見る判定は、辺が穴の縁や窪みの壁に重なる配置の
    族を取りこぼす（architecture.md §11 項目87）。(1) が無いと、窪みを跨ぐ棟、穴を丸ごと
    囲む棟、穴や窪みに半分かかる棟が内包になる。(2) が無いと、穴と同じ形の棟（中庭）が
    内包になる。
    """
    外周, 穴一覧 = 部分
    if len(環) < 4 or len(外周) < 4:
        # 閉じた環は最低でも4点（三角形＋閉じの重複）ある。閉じているかどうかは
        # 見ない。入力は GeoJSON のリングで、RFC 7946 3.1.6 が閉じを要求する。
        return False
    for 相手 in (外周, *穴一覧):
        for 点 in 小区間の中点(相手, [環]):
            if 環の内側か(環, 点) and not 環の上か(環, 点):
                return False
    内 = 内点(環)
    return 内 is not None and 部分の領域か(部分, 内)


def 敷地に含まれるか(敷地の部分一覧, 棟の部分一覧) -> bool:
    """棟の全ての外周が、敷地のどれか1つの部分に収まるか。

    「頂点ごとにどれかの部分」ではなく「外周ごとに1つの部分」にする。前者だと、
    離れた2部分に頂点を分けて置いた棟——実データでは敷地の2区画の隙間を跨ぐ形——が
    内包と判定される。その隙間は敷地の外である。

    Rust 側の `contained_inclusive` も部分ごとに同じ形で見るが、境界から 1 m 以内の
    作図のずれを許す。ここは許さないので、それより厳しい。厳しい側へ外すのは、
    緩い側の失敗（隙間を跨ぐ棟が語彙へ入る）が静かで、厳しい側の失敗（正当な棟が
    落ちる）が集計の件数に出るためである。

    棟の穴も見ない（2026-10-28 の決定）。各部分から外周だけを取り、穴は捨てる。
    親と同じ穴を持つ棟は、穴の領域が敷地の外にあるので落ちる。Rust 側は子を穴込みで
    見るので同じ棟を通す（`part_within_part` の条件 2）。これも抽出が検査より緩く
    ならない向きの差なので揃えない。同梱の語彙に穴は 0 本で、現れれば落ちた棟として
    集計の件数に出る。
    """
    if not 棟の部分一覧:
        return False
    return all(
        any(部分に含まれるか(部分, 外周) for 部分 in 敷地の部分一覧)
        for 外周, _ in 棟の部分一覧
    )


def 外接矩形(部分一覧):
    経度 = [点[0] for 外周, _ in 部分一覧 for 点 in 外周]
    緯度 = [点[1] for 外周, _ in 部分一覧 for 点 in 外周]
    if not 経度:
        return None
    return (min(経度), min(緯度), max(経度), max(緯度))


def 矩形が重なるか(a, b) -> bool:
    if a is None or b is None:
        return False
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def 棟のタグ条件を満たすか(タグ) -> bool:
    """棟の自動抽出の条件のうち、タグの選別と `name` を持つことを見る（§4.8.7）。

    敷地への完全な内包は `敷地に含まれるか` が見る。規則 A（寸法）は
    ここでは見ない。閾値の canonical は
    `crates/konoyubi-core/src/area_table_check.rs` にあり、判定は
    `validate_area_table` が持つ。
    """
    return (
        "building" in タグ
        and "building:part" not in タグ
        and "indoor" not in タグ
        and bool(タグ.get("name", "").strip())
    )


def ホールのタグ条件を満たすか(タグ) -> bool:
    """ホールの条件。`indoor=area` で `level` と空白でない `name` を持つ（§4.8.7）。

    `building:part` の有無は問わない。東7 は `building:part=yes` も持つので、棟の条件に
    揃えて弾くと東7 が落ちる。棟の条件とは `indoor` の有無で排他になる。

    タグだけではホールと他の屋内区画（レストラン街など）を分けられない。分けるのは
    `ホールを選ぶ` の親の当て方と、`venues.toml` の `exclude` と、規則 A である。
    """
    return (
        タグ.get("indoor") == "area"
        and "level" in タグ
        and bool(タグ.get("name", "").strip())
    )


def 多角形から部分へ(多角形):
    """GeoJSON の Polygon（環の配列）を (外周, 穴の組) へ直す。

    GeoJSON の座標順は [経度, 緯度] である。ここでは入れ替えない。中間データも
    その順で持ち、緯度経度へ入れ替えるのは build.py である。入れ替えを2箇所で
    やると、片方だけ直したときに南北反転が静かに通る。

    穴の並びは正規化する。中間データは追跡物なので、組み立て順が変わっただけで
    差分を出してはならない。
    """
    環一覧 = [
        tuple((round(float(x), 座標の桁), round(float(y), 座標の桁)) for x, y in 環)
        for 環 in 多角形
    ]
    if not 環一覧:
        return None
    return (環一覧[0], tuple(sorted(環一覧[1:])))


def 部分の並べ替えの鍵(部分):
    """部分の並びを決める鍵。

    最小の点だけを鍵にすると、同じ最小点を持つ2部分では sorted の安定性に落ちて
    libosmium の組み立て順がそのまま残る。それでは並びを正規化したことにならない
    ので、末尾に部分そのものを置いて内容で決着させる。穴の並び（多角形から部分へ）
    が内容そのものを鍵にしているのと同じ理由である。
    """
    外周, _ = 部分
    return (min(点[0] for 点 in 外周), min(点[1] for 点 in 外周), 部分)


def 幾何から部分一覧へ(幾何):
    """MultiPolygon の GeoJSON から部分の組を作る。並びは正規化する。"""
    if 幾何.get("type") != "MultiPolygon":
        return ()
    部分一覧 = []
    for 多角形 in 幾何.get("coordinates", []):
        部分 = 多角形から部分へ(多角形)
        if 部分 is not None:
            部分一覧.append(部分)
    return tuple(sorted(部分一覧, key=部分の並べ替えの鍵))


def area_idを綴る(osm_area_id: int) -> str:
    """osmium の area id から `AreaId` の綴りを作る。

    area id は way 由来なら way_id の2倍、relation 由来なら relation_id の
    2倍＋1 である（実測）。
    """
    if osm_area_id % 2 == 0:
        return f"w{osm_area_id // 2}"
    return f"r{(osm_area_id - 1) // 2}"


def 綴りが元の要素と合うか(area_id: str, 元id: int, way由来: bool) -> bool:
    """綴った `AreaId` が、osmium が持つ元の要素と接頭辞・数値の両方で合うか。

    数値だけを比べても何も見ていない。`orig_id()` は area id の偶奇に関わらず
    `id // 2` を返す（area 61 → 30、area 40 → 20 を 2026-09-05 に実測）。
    `area_idを綴る` は偶数で `id // 2`、奇数で `(id - 1) // 2` を返すので、非負の
    奇数では両者が一致し、数値の比較は恒真になる。

    静かにずれうるのは接頭辞の方で、そこは `from_way()` でしか見られない。way 由来を
    `r` と綴れば、語彙の `AreaId` は同じ番号の別の要素（実在する relation）を指す。
    """
    if area_id[:1] != ("w" if way由来 else "r"):
        return False
    return int(area_id[1:]) == 元id


def 面の幾何を読む(factory, obj):
    """Area から GeoJSON の文字列を作る。組み立てられなかった面は None を返す。

    `create_multipolygon` は ring を1本も組めなかった Area に対して、空文字ではなく
    `RuntimeError: invalid area (area_id=<id>)` を投げる（2026-09-05 実測）。自己交差
    した way も閉じていない outer も OSM では普通にあるので、握らずに素通しすると、
    日本全国のうち1件が壊れているだけで 20 分の走査が丸ごと失われる。実際に 2.34 GiB
    の実行が `area_id=352255768` で落ちた。

    握った件数は `集計.幾何にできなかった面` として集計に出るので、静かには消えない。
    握るのは `RuntimeError` だけにする。ほかの例外は幾何の組み立て以外の壊れ方なので、
    「組み立てられなかった面」に化けさせずに素通しする。
    """
    try:
        生 = factory.create_multipolygon(obj)
    except RuntimeError:
        return None
    if not 生:
        return None
    return 生


def 並べ替えの鍵(area_id: str):
    """`AreaId` を接頭辞と数値で並べる。

    文字列のままだと w10 が w9 より前に来る。追跡下の中間データの並びが数字の
    桁数で変わると、会場を1つ足しただけで無関係な差分が出る。
    """
    return (area_id[0], int(area_id[1:]))


def 索引を検証する(名前: str) -> str:
    """location index の種別を確かめる。

    `dense_*` は node の数ではなく最大 node ID を基準に確保するので、日本全体では
    ホストのメモリに載らない量になる。ホストには cgroup の境界が無いので、暴走した
    割り当ては OS ごと落とす。見積もりの値は下のメッセージが1箇所だけ持つ。
    """
    if 名前.startswith("dense_"):
        落とす(
            f"索引 {名前} は使えない。最大 node ID（約 1.41e10）を基準に確保するので"
            "日本全体では 113 GB になる"
        )
    return 名前


@dataclasses.dataclass(frozen=True)
class 面:
    """pbf から取り出した1つの面。osmium への依存をこの型で切る。

    `部分一覧` は ((外周, (穴, ...)), ...) の形で、座標は (経度, 緯度) の組である。
    """

    area_id: str
    tags: dict
    部分一覧: tuple


@dataclasses.dataclass
class 集計:
    """何を何件見たかの記録。

    警告 0 件は「食い違いが無い」とも「1件も突き合わせていない」とも読める。
    分母を並べて置くために、漏斗の全段を数える。
    """

    走査した面: int = 0
    タグ条件を満たした面: int = 0
    幾何にできなかった面: int = 0
    excludeで除いた面: int = 0
    矩形が重なった面: int = 0
    内包された面: int = 0
    ホール候補: int = 0
    excludeで除いたホール: int = 0
    棟の矩形に中心が入ったホール: int = 0
    棟に入らなかったホール: int = 0
    親を当てたホール: int = 0
    突き合わせた要素: int = 0
    食い違った要素: int = 0
    未使用のexclude: int = 0
    未使用のoverride: int = 0


def 名前を突き合わせる(集計値, 対象, 記録, 現在, err) -> None:
    """レビュー時点の OSM 名と現在の名を突き合わせる。

    食い違っても止めない。会場名の変更で抽出が丸ごと止まると、直すまで語彙が
    更新できなくなる。代わりに件数を最後に出す。
    """
    集計値.突き合わせた要素 += 1
    if 記録 == 現在:
        return
    集計値.食い違った要素 += 1
    print(f"警告: {対象} の OSM 名が変わっている: 記録 {記録!r} / 現在 {現在!r}", file=err)


def 敷地を集める(面一覧, 会場一覧, 集計値, err) -> dict:
    """1パス目。venues.toml が名指しした敷地を集める。

    1件でも欠けたら落とす。欠けたまま続けると、その会場が語彙から丸ごと消えた
    ことが誰にも見えないまま中間データが更新される。
    """
    欲しい = {v.site: v for v in 会場一覧}
    敷地 = {}
    for 面値 in 面一覧:
        会場値 = 欲しい.get(面値.area_id)
        if 会場値 is None:
            continue
        敷地[面値.area_id] = 面値
        名前を突き合わせる(
            集計値, 面値.area_id, 会場値.osm_name_at_review, 面値.tags.get("name", ""), err
        )
    足りない = sorted(set(欲しい) - set(敷地))
    if 足りない:
        落とす(f"venues.toml が挙げた敷地が pbf に無い: {', '.join(足りない)}")
    return 敷地


def 棟を選ぶ(面一覧, 敷地, 会場一覧, 集計値, err) -> tuple[list, set]:
    """2パス目。タグ条件を通った面から、敷地の内側にあるものを選ぶ。

    タグ条件（`棟のタグ条件を満たすか`）は `pbfから面を読む` が幾何を作る前に
    適用済みである。ここで二度適用しない。

    返すのは (敷地の AreaId, 面) の一覧と、実際に落とした exclude の集合。

    後者を返すのは、`venues.toml` の `exclude` に実在しない id を書いた場合を
    捕まえるためである。綴りを間違えると、その id は候補に現れないので何も落とさず、
    外そうとした棟は語彙に載ったまま残る。この誤りは下流のどの層も捕まえない。
    `build.py` は id 一致で引くので空振りし、`verify_area_vocab_pin.py` の
    「宣言した id が中間に残っていないか」は存在しない id に対して素通りし、
    規則 B には機械検査が無い。ここで返した集合を中間の `source` へ記録すると、
    pin が `venues.toml` の宣言と突き合わせて綴りの誤りを名指しできる。

    返した集合は `棟とホールを選ぶ` が `ホールを選ぶ` の戻りと和にしてから記録する。ホールの
    exclude は棟の候補に現れないので、ここで返す集合だけでは足りない。
    """
    除外, 上書き = 宣言を畳む(会場一覧)
    使った除外 = set()
    矩形 = {id_: 外接矩形(面値.部分一覧) for id_, 面値 in 敷地.items()}

    選んだ = []
    for 面値 in 面一覧:
        if 面値.area_id in 敷地:
            continue
        if 面値.area_id in 除外:
            # 内包の判定より前に落とす。判定で落ちたものと意図して外したものを
            # 集計の上で分けるためである。
            使った除外.add(面値.area_id)
            集計値.excludeで除いた面 += 1
            continue
        自分の矩形 = 外接矩形(面値.部分一覧)
        # 重なった敷地を控えて内包判定の対象にする。内包は必ず矩形の重なりを
        # 含むので結果は変わらない。捨てると、矩形で絞った意味が消えて全敷地に
        # 対して辺どうしの交差判定（矩形の判定より桁が重い）が走る。
        重なった = [id_ for id_ in 敷地 if 矩形が重なるか(矩形[id_], 自分の矩形)]
        if not 重なった:
            continue
        集計値.矩形が重なった面 += 1
        当てはまる = [
            id_ for id_ in 重なった if 敷地に含まれるか(敷地[id_].部分一覧, 面値.部分一覧)
        ]
        if not 当てはまる:
            continue
        if len(当てはまる) > 1:
            落とす(
                f"{面値.area_id} が複数の敷地に内包されている: {', '.join(sorted(当てはまる))}。"
                "敷地どうしが重なっているので、どちらへ属させるかを機械では決められない"
            )
        集計値.内包された面 += 1
        選んだ.append((当てはまる[0], 面値))
        中身 = 上書き.get(面値.area_id)
        if 中身 is not None:
            名前を突き合わせる(
                集計値, 面値.area_id, 中身.osm_name_at_review, 面値.tags.get("name", ""), err
            )
    return 選んだ, 使った除外


def ホールを取り分ける(面一覧, ホール候補: list):
    """ホールのタグ条件を満たす面を `ホール候補` へ取り分け、残りをそのまま流す。

    generator のまま `棟を選ぶ` へ渡すためにある。2 パス目の面は1回しか食えない
    （pbf の走査そのもの）ので、棟とホールを別々に読むと pbf を3回舐めることになる。
    かといって全国の名前つきの棟を list に実体化すると、走査の peak のメモリの上に
    さらに載る。ホールの候補は全国でも数百件の桁なので、そちらだけを貯める。

    棟の条件はここでは見ない。`pbfから面を読む` の述語が既に当てている。
    """
    for 面値 in 面一覧:
        if ホールのタグ条件を満たすか(面値.tags):
            ホール候補.append(面値)
            continue
        yield 面値


def 点が部分一覧の内側か(部分一覧, 点) -> bool:
    """点がどれかの部分の外周の内側にあり、その部分のどの穴の内側にもないか。"""
    return any(
        環の内側か(外周, 点) and not any(環の内側か(穴, 点) for 穴 in 穴一覧)
        for 外周, 穴一覧 in 部分一覧
    )


def ホールを選ぶ(面一覧, 選んだ棟, 会場一覧, 集計値, err) -> tuple[list, set]:
    """ホールの候補に、外接矩形の中心を含む棟を親として当てる。

    返すのは (敷地の AreaId, 親の棟の AreaId, 面) の一覧と、実際に落とした exclude の
    集合。会場は親の棟の敷地である。ホールは敷地への内包を自分では判定しない。

    親は包含ではなく代表点（外接矩形の中心）で当てる。東6 は頂点1つが東展示棟の辺から
    0.397 m 外へ出ていて（§11 項目75）、exact な包含で当てると落ちる。包含の最終の
    判定は Rust の `validate_area_table` が許容つきで1箇所に持つので、ここへ許容を
    写さない。中心がどの棟にも入らないホールは数えて落とし、2つ以上の棟に入るホールは
    どちらへ属させるかを機械で決められないので止める。

    exclude は親を当てる前に落とす。棟と同じく、判定で落ちたものと意図して外した
    ものを集計の上で分けるためである。
    """
    除外, 上書き = 宣言を畳む(会場一覧)
    使った除外 = set()
    棟の矩形 = [
        (敷地id, 棟値, 外接矩形(棟値.部分一覧)) for 敷地id, 棟値 in 選んだ棟
    ]

    選んだ = []
    for 面値 in 面一覧:
        集計値.ホール候補 += 1
        if 面値.area_id in 除外:
            使った除外.add(面値.area_id)
            集計値.excludeで除いたホール += 1
            continue
        x0, y0, x1, y1 = 外接矩形(面値.部分一覧)
        中心 = ((x0 + x1) / 2, (y0 + y1) / 2)
        重なった = [
            (敷地id, 棟値)
            for 敷地id, 棟値, 矩形 in 棟の矩形
            if 矩形が重なるか(矩形, (*中心, *中心))
        ]
        if not 重なった:
            continue
        集計値.棟の矩形に中心が入ったホール += 1
        当てはまる = [
            (敷地id, 棟値)
            for 敷地id, 棟値 in 重なった
            if 点が部分一覧の内側か(棟値.部分一覧, 中心)
        ]
        if not 当てはまる:
            集計値.棟に入らなかったホール += 1
            continue
        if len(当てはまる) > 1:
            落とす(
                f"{面値.area_id} の外接矩形の中心が複数の棟に入っている: "
                f"{', '.join(sorted(棟値.area_id for _, 棟値 in 当てはまる))}。"
                "棟どうしが重なっているので、どちらへ属させるかを機械では決められない"
            )
        集計値.親を当てたホール += 1
        敷地id, 棟値 = 当てはまる[0]
        選んだ.append((敷地id, 棟値.area_id, 面値))
        中身 = 上書き.get(面値.area_id)
        if 中身 is not None:
            名前を突き合わせる(
                集計値, 面値.area_id, 中身.osm_name_at_review, 面値.tags.get("name", ""), err
            )
    return 選んだ, 使った除外


def 未使用の宣言を数える(会場一覧, 採った面: set, 使った除外: set, 集計値, err) -> None:
    """どこにも使われなかった exclude と override を数えて警告する。

    `採った面` は棟とホールとして採った面の AreaId の和、`使った除外` は `棟を選ぶ` と
    `ホールを選ぶ` が実際に落とした集合の和である。ホールの exclude は棟の候補に
    現れないので、片方の関数の中で数えると正しく使われた exclude まで未使用になる。

    この警告だけでは足りない。警告を出しても落ちず（落とせない。名前の変更で抽出が
    丸ごと止まる形を避ける判断と同じ）、`extract.py` は `just ci` に入らないので、
    警告は誰も読まないまま流れる。exclude の綴りの誤りを捕まえるのは
    `source.applied_exclude` の記録と `verify_area_vocab_pin.py` の照合である。
    """
    除外, 上書き = 宣言を畳む(会場一覧)
    未使用の除外 = sorted(set(除外) - 使った除外)
    for 要素id in 未使用の除外:
        print(f"警告: exclude に挙げた {要素id} が候補に現れなかった（{除外[要素id]}）", file=err)
    未使用の上書き = sorted(set(上書き) - 採った面)
    for 要素id in 未使用の上書き:
        print(f"警告: override に挙げた {要素id} が棟としてもホールとしても採られなかった", file=err)
    集計値.未使用のexclude = len(未使用の除外)
    集計値.未使用のoverride = len(未使用の上書き)


def 宣言を畳む(会場一覧) -> tuple[dict, dict]:
    """会場ごとの exclude と override を、会場を横断した1つの dict へ畳む。

    exclude は {要素id: 敷地id}、override は {要素id: 棟の上書き} で返す。
    """
    除外 = {}
    上書き = {}
    for 会場値 in 会場一覧:
        for 要素id in 会場値.exclude:
            除外[要素id] = 会場値.site
        for 要素id, 中身 in 会場値.override.items():
            上書き[要素id] = 中身
    return 除外, 上書き


def 棟とホールを選ぶ(面一覧, 敷地, 会場一覧, 集計値, err) -> tuple[list, list, set]:
    """2パス目の面の流れから棟とホールを選び、使った除外の和を返す。

    返すのは `棟を選ぶ` の棟、`ホールを選ぶ` のホール、両方が実際に落とした exclude の
    和である。未使用の宣言もここで数える。

    ホールの親は棟が全部決まってからでないと当てられない。流れを `ホールを取り分ける`
    で包んで `棟を選ぶ` に食い切らせ、取り分けた候補を後から `ホールを選ぶ` へ渡す。
    流れの中でホールが棟より前に現れても親が当たるのはこの順のためである。
    """
    ホール候補 = []
    棟, 棟の除外 = 棟を選ぶ(
        ホールを取り分ける(面一覧, ホール候補), 敷地, 会場一覧, 集計値, err
    )
    print("ホールの親を当てる", file=err)
    ホール, ホールの除外 = ホールを選ぶ(ホール候補, 棟, 会場一覧, 集計値, err)
    使った除外 = 棟の除外 | ホールの除外
    未使用の宣言を数える(
        会場一覧,
        {f.area_id for _, f in 棟} | {f.area_id for _, _, f in ホール},
        使った除外,
        集計値,
        err,
    )
    return 棟, ホール, 使った除外


def 特徴を作る(面値, role, venue, parent=None) -> dict:
    属性 = {
        "role": role,
        "osm_name": 面値.tags.get("name", ""),
        "venue": venue,
    }
    # 敷地と棟は parent の鍵を持たない。持たせると既存の Feature が再抽出で byte で
    # 変わり、差分の対照が読めなくなる。
    if parent is not None:
        属性["parent"] = parent
    return {
        "type": "Feature",
        "id": 面値.area_id,
        "properties": 属性,
        "geometry": {
            "type": "MultiPolygon",
            "coordinates": [
                [[list(点) for 点 in 環] for 環 in (外周, *穴一覧)]
                for 外周, 穴一覧 in 面値.部分一覧
            ],
        },
    }


def 文書を組み立てる(敷地, 棟, ホール, pbf名, md5, 抽出日, 使った除外) -> dict:
    """中間 GeoJSON を作る。並びは決定的にする。

    抽出日は引数で受け取る。ここで現在時刻を読むと、同じ pbf から回し直した
    だけで追跡下の中間データに差分が出て、入力が変わったのか回した日が違う
    だけなのかを差分から読めなくなる。

    `source.applied_exclude` は「宣言した除外」ではなく「実際に落とした除外」で
    ある。区別が要る理由は `棟を選ぶ` の docstring が持つ。並びを数値順にするのは
    features と同じ理由で、set の反復順のままだと同じ pbf を回し直しただけで
    追跡下の中間に差分が出る。
    """
    特徴 = [特徴を作る(面値, "site", id_) for id_, 面値 in 敷地.items()]
    特徴 += [特徴を作る(面値, "building", 敷地id) for 敷地id, 面値 in 棟]
    特徴 += [
        特徴を作る(面値, "hall", 敷地id, parent=親id) for 敷地id, 親id, 面値 in ホール
    ]
    特徴.sort(
        key=lambda f: (
            並べ替えの鍵(f["properties"]["venue"]),
            役割の順[f["properties"]["role"]],
            並べ替えの鍵(f["id"]),
        )
    )
    return {
        "type": "FeatureCollection",
        "source": {
            "pbf": pbf名,
            "md5": md5,
            "extracted_at": 抽出日,
            "applied_exclude": sorted(使った除外, key=並べ替えの鍵),
        },
        "features": 特徴,
    }


def 集計を出す(集計値, 敷地数, 棟数, err) -> None:
    for 見出し, 値 in (
        ("走査した面（2パス目）", 集計値.走査した面),
        ("タグ条件（棟かホール）を満たした面", 集計値.タグ条件を満たした面),
        ("幾何を組み立てられなかった面（両パス合計）", 集計値.幾何にできなかった面),
        ("exclude で除いた面", 集計値.excludeで除いた面),
        ("敷地の外接矩形に重なった面", 集計値.矩形が重なった面),
        ("敷地に内包された面", 集計値.内包された面),
        ("ホールの候補", 集計値.ホール候補),
        ("exclude で除いたホール", 集計値.excludeで除いたホール),
        ("棟の外接矩形に中心が入ったホール", 集計値.棟の矩形に中心が入ったホール),
        ("棟に入らなかったホール", 集計値.棟に入らなかったホール),
        ("親を当てたホール", 集計値.親を当てたホール),
        ("書き出した敷地", 敷地数),
        ("書き出した棟", 棟数),
        ("osm_name_at_review と突き合わせた要素", 集計値.突き合わせた要素),
        ("名前が食い違った要素", 集計値.食い違った要素),
        ("未使用の exclude", 集計値.未使用のexclude),
        ("未使用の override", 集計値.未使用のoverride),
    ):
        print(f"{見出し}: {値} 件", file=err)


def 書き先を確かめる(out: Path) -> None:
    """`--out` の置き場が在って書けることを、走査を始める前に見る。

    `os.access` は ACL や root で嘘をつきうるので、これは早期の網であって保証では
    ない。本番の検査は最後の `write_text` である。ここで見たいのは「置き場の綴りを
    間違えた」という現実的な形で、それを md5（2.34 GiB を1回読む）と2パスの走査を
    走らせる前に返す。
    """
    if out.is_dir():
        # 親だけを見ると通ってしまう形。通すと 2.34 GiB の走査を終えたあとで
        # write_text が IsADirectoryError を投げ、集計も出力も残らない。
        落とす(f"--out がディレクトリを指している: {out}")
    親 = out.parent
    if not 親.is_dir():
        落とす(f"--out の置き場がディレクトリとして無い: {親}")
    if not os.access(親, os.W_OK):
        落とす(f"--out の置き場に書けない: {親}")


def pbfのmd5(path: Path, err=None) -> str:
    """実際に読んだバイト列から md5 を出す。`.md5` があれば突き合わせる。

    記録された値をそのまま source へ書き写すと、中間データが持つのは「取得時に
    主張された md5」になり、実際に読んだファイルとの一致は誰も見ていない状態に
    なる。1 MiB ずつ流し読みするので、2.34 GiB を一括で載せない。

    `err` を渡すと、照合の結末を1行で出す。「一致した」と「そもそも見ていない」が
    どちらも無言だと、実行の記録から区別できない。0 件・空・緑を健全の根拠にしない
    という規律の、この層での現れである。食い違いは `落とす` が理由を出すので、ここ
    では `err` を使わない。
    """
    要約 = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        while 塊 := f.read(1024 * 1024):
            要約.update(塊)
    値 = 要約.hexdigest()
    横 = path.with_suffix(path.suffix + ".md5")
    if not 横.is_file():
        if err is not None:
            print("md5: サイドカーが無いので照合していない", file=err)
        return 値
    記録 = 横.read_text(encoding="utf-8").split()
    # 大小を揃えてから比べる。fetch.py の `サイドカーの行を読む` はサイドカーの
    # 16進を [0-9a-fA-F]{32} で受理し、`md5が一致する` は 期待.lower() で比べる。
    # ここだけが大小を区別すると、
    # 取得が受理して書いたサイドカーを抽出が拒む組み合わせが作れる。
    #
    # 一致させるのは比較の意味だけで、受理条件は寄せない。`fetch.py` はネットワークが供給
    # するサイドカーを読むので中身のファイル名で版を縛る要があり、こちらはサイドカーのパスを
    # pbf のパスから導くので束縛をパスが持つ。脅威モデルが違うぶん受理条件が違うのは事故では
    # なく、寄せるとこちらに要らない検査が増えるだけになる。名指しした失敗の形は両側の pin が
    # 独立に押さえていて、片側ずつ壊すと1件ずつ赤くなる（実測）。散文はその pin の説明であって
    # pin の代わりではない。
    if not 記録 or 記録[0].lower() != 値:
        落とす(
            f"{横} の md5 と実体が食い違う: "
            f"記録 {記録[0] if 記録 else '（空）'} / 実体 {値}"
        )
    if err is not None:
        print("md5: サイドカーと一致した", file=err)
    return 値


def pbfから面を読む(pbf: Path, 索引: str, 採用するか, 集計値, 数える: bool):
    """pbf を1回舐めて、`採用するか` が真の面だけを `面` にして返す。

    import をこの関数の中へ置いてあるのは、これ以外の層を osmium も pbf も無い
    環境で検査できるようにするためである（test_extract.py は osmium を入れずに
    走り、just py-test は ci に入る）。

    幾何を作るのは `採用するか` を通った面だけである。ただし2パス目の `採用するか`
    はタグ条件しか見ないので、`building` と `name` を持つ面は日本全国ぶんここを
    通る。ホールのタグ条件を満たす面も同じ述語が通す。敷地の外接矩形による
    絞り込みは幾何を作った後（`棟を選ぶ`）にあるため、この費用を1件も減らさない。
    減らすなら、GeoJSON を作る前に node の座標だけで矩形を出す形へ変えることに
    なる。実測ではこの費用が支配的で、キュレーションの反復には会場の周りへ絞った
    pbf（`just vocab-subset`）を使う形にしてある。
    """
    import osmium

    factory = osmium.geom.GeoJSONFactory()
    processor = osmium.FileProcessor(str(pbf)).with_areas().with_locations(索引)
    for obj in processor:
        if not isinstance(obj, osmium.osm.Area):
            continue
        if 数える:
            集計値.走査した面 += 1
        area_id = area_idを綴る(obj.id)
        タグ = {t.k: t.v for t in obj.tags}
        if not 採用するか(area_id, タグ):
            continue
        if 数える:
            集計値.タグ条件を満たした面 += 1
        元id = obj.orig_id()
        way由来 = obj.from_way()
        if not 綴りが元の要素と合うか(area_id, 元id, way由来):
            # area id から元の要素を導く算術が崩れている。綴りが静かにずれると、
            # 語彙の AreaId が別の要素を指したまま通る。
            落とす(
                f"area id の綴りが元の要素と合わない: {area_id} / "
                f"orig_id {元id} / 接頭辞は {'w' if way由来 else 'r'} であるべき"
            )
        生 = 面の幾何を読む(factory, obj)
        if 生 is None:
            # `数える` で門を作らない。両パスぶん数える。1パス目で敷地の幾何が
            # 作れなかったときは `敷地を集める` が「pbf に無い」で落とすが、それ
            # だけでは「pbf に要素が無い」のか「要素は在るが幾何が壊れている」の
            # かを区別できない。区別できる数がここにしか無い。
            集計値.幾何にできなかった面 += 1
            continue
        部分一覧 = 幾何から部分一覧へ(json.loads(生))
        if not 部分一覧:
            continue
        yield 面(area_id=area_id, tags=タグ, 部分一覧=部分一覧)


def 引数を読む(引数=None):
    ここ = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="pbf から中間 GeoJSON を抽出する")
    p.add_argument("--pbf", required=True, type=Path, help="OSM の pbf")
    p.add_argument("--venues", type=Path, default=ここ / "venues.toml")
    p.add_argument("--out", type=Path, default=ここ / "intermediate.geojson")
    p.add_argument("--extracted-at", required=True, help="抽出日（YYYY-MM-DD）")
    p.add_argument(
        "--index",
        default="flex_mem",
        help="location index の種別。dense_* は受け付けない",
    )
    return p.parse_args(引数)


def main() -> None:
    引数 = 引数を読む()
    日付を検証する(引数.extracted_at, "--extracted-at")
    if not 引数.pbf.is_file():
        落とす(f"{引数.pbf} が無い")
    索引 = 索引を検証する(引数.index)
    会場一覧 = 会場一覧を読む(引数.venues)
    集計値 = 集計()
    err = sys.stderr

    print(f"pbf: {引数.pbf}（{引数.pbf.stat().st_size:,} B）", file=err)
    # md5 の計算より前に置く。md5 だけで 2.34 GiB を1回読むので、置き場の綴りを
    # 間違えただけの実行を 20 分走らせてから捨てることになる。
    書き先を確かめる(引数.out)
    md5 = pbfのmd5(引数.pbf, err)
    print(f"md5: {md5}", file=err)
    print(f"索引: {索引}", file=err)

    敷地id = {v.site for v in 会場一覧}
    print("1 パス目: 敷地を集める", file=err)
    敷地 = 敷地を集める(
        pbfから面を読む(引数.pbf, 索引, lambda i, t: i in 敷地id, 集計値, False),
        会場一覧,
        集計値,
        err,
    )
    print("2 パス目: 棟を選びホールの候補を取り分ける", file=err)
    棟, ホール, 使った除外 = 棟とホールを選ぶ(
        pbfから面を読む(
            引数.pbf,
            索引,
            lambda i, t: 棟のタグ条件を満たすか(t) or ホールのタグ条件を満たすか(t),
            集計値,
            True,
        ),
        敷地,
        会場一覧,
        集計値,
        err,
    )
    文書 = 文書を組み立てる(敷地, 棟, ホール, 引数.pbf.name, md5, 引数.extracted_at, 使った除外)
    引数.out.write_text(
        json.dumps(文書, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    集計を出す(集計値, len(敷地), len(棟), err)
    print(f"書き出した: {引数.out}", file=err)


if __name__ == "__main__":
    main()
