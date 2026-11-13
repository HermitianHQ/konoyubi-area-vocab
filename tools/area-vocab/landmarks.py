#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""全国の pbf から目印（駅・公園・像など）を抽出し、ID の剰余で振り分けた断片へ組み立てる。

2段に分ける。`extract` はコンテナの中だけで走らせ、`osmium tags-filter` で許可リストに
当たる要素だけの小さな pbf を作ってから `osmium export` で GeoJSON Text Sequence へ
書き出し、pbf の名前・md5・抽出日を `source.json` に残す。`build` は手元で走らせ、
標準ライブラリだけで候補を読み、会場の表にある ID と除外の一覧の ID を外し、同じ物の
二重の計上を1つにまとめ、`public/landmarks-{i}.jsonl` へ書く。半径や距離を調整する
たびに pbf を読み直さずに済むのは、この2段の切り方のためである。

全国の pbf をホストで舐めない。会場の経路の全量の抽出は 28 分・peak RSS 約 5 GiB で、
ホストには cgroup の境界が無いので、暴走した割り当ては OS ごと落とす。候補だけに
絞った pbf を先に作れば残りの段は小さい入力で済む。メモリの上限を掛けたコンテナで
回すレシピは justfile の `vocab-landmarks-extract` が持つ。

種類の許可リストはこのファイルの `許可リスト` が canonical で、tags-filter の式と
build の分類の両方をそこから導く。値の単位で並べ、タグのキーだけでは拾わない。

判定の境界になる閾値（半径の下限・一意性の距離・候補の関門）を Python に写さない。
`LANDMARK_SHARD_COUNT` と距離の式の定数（`METERS_PER_DEG_LAT`）の写しは持ち、前者の
食い違いはファイルの集合のテストが捕まえる。後者を含め、まとめる距離と Rust の一意性の
距離は今は同じ値で、余裕を持たない。距離の測り方が食い違って同じ文言の近い対が残れば、
同梱の表に当てる Rust の検査が赤で捕まえる。

出力の形（§4.8）: 1行目は見出し `{"table_sha256":..,"source":{..}}` で全断片に同じ
バイト列、2行目からは `[id,display_name,suffix,lat,lon,radius_m]`。断片の中は id の
バイト順に厳密に昇順。`table_sha256` は全断片の項目行を断片の番号順に連結した
バイト列の SHA-256 で、端末が版の違う断片を混ぜて採用しないことに使う。
"""

import argparse
import dataclasses
import hashlib
import json
import math
import re
import statistics
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

# 同じディレクトリの extract.py。build.py と同じく、スクリプトとして起動しても
# unittest discover から起動しても tools/area-vocab が sys.path の先頭に入るので
# 素の import で解決する。osmium は import しない。
import extract

ここ = Path(__file__).resolve().parent
REPO = ここ.parent.parent

# core の同名の定数の写し。名前を揃えて `git grep` で両方が出るようにする。食い違いは
# 「配る断片のファイルの集合」のテストが赤で捕まえる。
LANDMARK_SHARD_COUNT = 4

# 判定の円の半径は数十 m の桁なので、座標は 1e-5 度（約 1 m）で足りる。
目印の座標の桁 = 5

# 点の目印に付ける半径（m）。面は広がりから決め、これを下限にする。
既定の半径_m = {
    "駅": 100,
    "公園": 80,
    "観光名所": 80,
    "商業施設": 80,
    "スポーツ施設": 80,
    "広場": 60,
    "像": 20,
    "交差点": 30,
}

# 面の広がりから決める半径の上限（m）。
半径の上限_m = 1000

# 同じ文言の目印を1件にまとめる距離（m）。Rust 側の近くでの文言の一意性の距離以上に置く。
二重の計上をまとめる距離_m = 300

# geo.rs の `METERS_PER_DEG_LAT` の写し。距離の式を Rust 側と揃えるために持つ。
緯度1度の距離_m = 111_132.0

# Static Assets の1ファイルの上限。これ以上の断片は配れない。
断片の大きさの上限 = 25 * 1024 * 1024

# 既定の一覧は写しに含めない。写しで組むときは自分の一覧を --exclusions で渡す。
除外の一覧の既定 = REPO / "tools" / "area-vocab-private" / "landmark_exclusions.toml"
除外のidの形 = re.compile(r"[nwr][0-9]+")
# osmium export の `--add-unique-id=type_id` の綴り。n は node、w は線になった way、a は面。
候補のidの形 = re.compile(r"([nwa])([0-9]+)")

# 同じ文言の最近傍の距離の度数の境界（m）。表示のためだけの値。
度数の境界_m = (25, 50, 100, 200, 400, 800)


@dataclasses.dataclass(frozen=True)
class 条件:
    """許可リストの1行。

    `要素` は tags-filter の要素の種別（`nwr` か `n`）。`絞り` は tags-filter の式では
    書けない AND の条件で、build の `種類を決める` だけが当てる。`面だけ` は面で
    `area=yes` を持つときだけ当てる。
    """

    種類: str
    要素: str
    キー: str
    値: tuple[str, ...]
    絞り: tuple[str, tuple[str, ...]] | None = None
    面だけ: bool = False


# 並びが「先に当たった種類を採る」の順。
#
# `historic=memorial` は式にも分類にも入れない（利用者の決定）。`tourism=artwork` は式で
# 広く取り、`artwork_type` の絞りは build が持つ。全国の候補の実測で artwork の点は
# statue 3,206・sculpture 1,340・`artwork_type` 無し 1,175 だった。`junction` は値を
# `yes` に絞る（点の junction は yes 9,980 件に対し他の値は 12 件）。駅に
# `public_transport=station` を入れないのは、railway を持たない 1,034 件がリフト乗り場や
# 記号だけの名前で、バスターミナルの 686 件も混ざるためである。
許可リスト: tuple[条件, ...] = (
    条件("駅", "nwr", "railway", ("station", "halt")),
    条件("商業施設", "nwr", "shop", ("mall", "department_store")),
    条件("スポーツ施設", "nwr", "leisure", ("stadium", "sports_centre")),
    条件(
        "観光名所",
        "nwr",
        "tourism",
        ("attraction", "museum", "viewpoint", "zoo", "aquarium", "theme_park", "gallery"),
    ),
    条件("公園", "nwr", "leisure", ("park",)),
    条件("広場", "nwr", "place", ("square",)),
    条件("広場", "nwr", "highway", ("pedestrian",), 面だけ=True),
    条件("像", "nwr", "tourism", ("artwork",), 絞り=("artwork_type", ("statue", "sculpture"))),
    条件("像", "nwr", "historic", ("monument",)),
    条件("交差点", "n", "highway", ("traffic_signals", "crossing")),
    条件("交差点", "n", "junction", ("yes",)),
)


def tags_filterの式() -> list[str]:
    """`osmium tags-filter` に渡す式。(要素, キー) で畳み、初出の順に並べる。

    tags-filter は AND を書けないので、`絞り` は式に入れず広く取る。絞るのは `種類を決める`。
    """
    畳んだ: dict[tuple[str, str], list[str]] = {}
    for 条件値 in 許可リスト:
        畳んだ.setdefault((条件値.要素, 条件値.キー), []).extend(条件値.値)
    return [f"{要素}/{キー}={','.join(値)}" for (要素, キー), 値 in 畳んだ.items()]


def 種類を決める(タグ: dict, 面か: bool) -> str | None:
    """許可リストの並びで最初に当たった種類。当たらなければ None。"""
    for 条件値 in 許可リスト:
        if 条件値.要素 == "n" and 面か:
            continue
        if 条件値.面だけ and not (面か and タグ.get("area") == "yes"):
            continue
        if タグ.get(条件値.キー) not in 条件値.値:
            continue
        if 条件値.絞り is not None and タグ.get(条件値.絞り[0]) not in 条件値.絞り[1]:
            continue
        return 条件値.種類
    return None


def 表示名と接尾辞(種類: str, 名前: str) -> tuple[str, str]:
    """表示名と接尾辞を決める。駅は「前」、ほかは「周辺」。

    駅の名前は OSM では「駅」を持たない（全国の `railway=station` の名前のうち 9,077 件が
    「駅」で終わらない。例「新子安」）。接尾辞「前」をそのまま付けると「新子安前」に
    なるので、「駅」で終わらなければ足す。交差点は「前」で終わる名前が 9,150 件あり
    （「市役所前」）、「交差点」で終わる 438 件には足さない。「市役所前」→「市役所前
    交差点」→「市役所前交差点周辺」。
    """
    if 種類 == "駅":
        return (名前 if 名前.endswith("駅") else 名前 + "駅"), "前"
    if 種類 == "交差点":
        return (名前 if 名前.endswith("交差点") else 名前 + "交差点"), "周辺"
    return 名前, "周辺"


def idを読む(feature_id: str) -> str | None:
    """osmium export の `type_id` の綴りを `AreaId` へ写す。線（`w`）は None。

    面の `a` は osmium の area id で、way 由来なら 2 倍、relation 由来なら 2 倍 + 1 である。
    算術は `extract.area_idを綴る` が持ち、ここへ写さない。
    """
    一致 = 候補のidの形.fullmatch(feature_id)
    if 一致 is None:
        extract.落とす(f"id の綴りが読めない: {feature_id!r}")
    接頭辞, 数 = 一致.groups()
    if 接頭辞 == "w":
        return None
    if 接頭辞 == "a":
        return extract.area_idを綴る(int(数))
    return feature_id


def 経度1度の距離_m(緯度: float) -> float:
    """geo.rs の `meters_per_deg_lon` の写し。"""
    return 緯度1度の距離_m * math.cos(math.radians(緯度))


def 環の面積と重心(環) -> tuple[float, float, float]:
    """環の符号付き面積（度²）と重心（緯度, 経度）。shoelace。

    GeoJSON の座標は [経度, 緯度]。重心は軸ごとの線形な拡大縮小で不変なので度のまま
    出し、面積だけを呼び手が m² へ直す。閉じていない環は閉じてから数える。

    原点を最初の頂点へ移してから数える。経度 139・緯度 35 の絶対座標のまま外積を
    取ると、積が 1e3 の桁で差が 1e-6 の桁になり、辺 0.001 度の正方形で重心が
    1e-5 度ずれる（実測）。
    """
    点一覧 = [tuple(点[:2]) for 点 in 環]
    if not 点一覧:
        return 0.0, 0.0, 0.0
    if 点一覧[0] != 点一覧[-1]:
        点一覧.append(点一覧[0])
    x基, y基 = 点一覧[0]
    面積の2倍 = 0.0
    経度の和 = 0.0
    緯度の和 = 0.0
    for (x0, y0), (x1, y1) in zip(点一覧, 点一覧[1:]):
        x0, y0, x1, y1 = x0 - x基, y0 - y基, x1 - x基, y1 - y基
        外積 = x0 * y1 - x1 * y0
        面積の2倍 += 外積
        経度の和 += (x0 + x1) * 外積
        緯度の和 += (y0 + y1) * 外積
    if 面積の2倍 == 0.0:
        return 0.0, 0.0, 0.0
    return 面積の2倍 / 2, y基 + 緯度の和 / (3 * 面積の2倍), x基 + 経度の和 / (3 * 面積の2倍)


def 代表点と面積(幾何: dict) -> tuple[float, float, float] | None:
    """面の代表点（面積重心。緯度, 経度）と面積（m²）。面積が 0 以下なら None。

    各部分の外周の面積を足し、穴の面積を引き、重心は面積で重み付けする。平面への写しは
    geo.rs の `distance_m` と同じ局所平面近似で、緯度1度を `緯度1度の距離_m`、経度は
    外周の頂点の平均緯度の cos で縮める。平均は閉じの重複頂点を除いて取る（入れると
    最初の頂点の側へ偏る）。穴は外周と同じ縮め方にする。
    """
    if 幾何.get("type") == "Polygon":
        多角形一覧 = [幾何["coordinates"]]
    elif 幾何.get("type") == "MultiPolygon":
        多角形一覧 = 幾何["coordinates"]
    else:
        return None
    合計 = 0.0
    緯度の和 = 0.0
    経度の和 = 0.0
    for 多角形 in 多角形一覧:
        if not 多角形 or not 多角形[0]:
            continue
        外周 = 多角形[0]
        頂点 = 外周[:-1] if len(外周) > 1 and 外周[0] == 外周[-1] else 外周
        平均緯度 = sum(点[1] for 点 in 頂点) / len(頂点)
        倍率 = 緯度1度の距離_m * 経度1度の距離_m(平均緯度)
        for 環, 符号 in ((外周, 1.0), *((穴, -1.0) for 穴 in 多角形[1:])):
            面積, 緯度, 経度 = 環の面積と重心(環)
            重み = 符号 * abs(面積) * 倍率
            合計 += 重み
            緯度の和 += 重み * 緯度
            経度の和 += 重み * 経度
    if 合計 <= 0.0:
        return None
    return 緯度の和 / 合計, 経度の和 / 合計, 合計


def 半径を決める(種類: str, 面積: float | None) -> int:
    """点なら種類の既定、面なら等積円の半径を切り上げて既定と上限で挟む。整数の m。"""
    既定 = 既定の半径_m[種類]
    if 面積 is None:
        return 既定
    return min(半径の上限_m, max(既定, math.ceil(math.sqrt(面積 / math.pi))))


def 距離_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """2点（緯度, 経度）の距離（m）。geo.rs の `distance_m` の写し。"""
    中間の緯度 = (a[0] + b[0]) / 2
    dy = (a[0] - b[0]) * 緯度1度の距離_m
    dx = (a[1] - b[1]) * 経度1度の距離_m(中間の緯度)
    return math.hypot(dx, dy)


@dataclasses.dataclass(frozen=True)
class 項目:
    id: str
    display_name: str
    suffix: str
    lat: float
    lon: float
    radius_m: int
    面か: bool


def 二重の計上をまとめる(項目一覧: Iterable[項目]) -> tuple[list[項目], int]:
    """同じ文言で中心が近い目印を1件にまとめる。返すのは残した項目とまとめた件数。

    `(display_name, suffix)` で組み分け、組の中を (面でない, -radius_m, id) の昇順に並べ、
    前から順に「残したどれとも `距離_m` が `二重の計上をまとめる距離_m` を超える」ものだけを
    残す。面を点より先に置くのは、駅の点と駅舎の面なら面の方が広がりを持ち、代表点も
    半径もそちらが正しいからである。同じなら半径の大きい方、それも同じなら id の
    バイト順で先のものにして、同じ入力から常に同じ側が残るようにする。残した側の半径は
    変えない。まとめたものの半径を足し込むと、まとめる順で結果が変わる。

    距離は閾値だけでなく式ごと geo.rs の `distance_m` に揃える。Rust 側の近くでの文言の
    一意性の検査と同じ式で対を数えるためである。ただし、ここは丸める前の座標で測り、
    Rust は `断片を組む` が座標の桁へ丸めて書いた後の座標で測る。丸めで対の距離は最大で
    約 1.4 m 縮むので、まとめる距離と一意性の距離が同じ値の今は、まとめた後に一意性の
    距離以内の同じ文言の対が残りうる。構造上の保証は無く、残れば同梱の表に当てる Rust の
    検査が赤で止める。
    """
    組: dict[tuple[str, str], list[項目]] = {}
    for 項 in 項目一覧:
        組.setdefault((項.display_name, 項.suffix), []).append(項)
    残す: list[項目] = []
    まとめた = 0
    for 鍵 in sorted(組):
        採った: list[項目] = []
        並び = sorted(組[鍵], key=lambda 項: (not 項.面か, -項.radius_m, 項.id))
        for 項 in 並び:
            近い = any(
                距離_m((項.lat, 項.lon), (残.lat, 残.lon)) <= 二重の計上をまとめる距離_m
                for 残 in 採った
            )
            if 近い:
                まとめた += 1
            else:
                採った.append(項)
        残す += 採った
    return 残す, まとめた


def 除外を読む(path: Path) -> dict[str, str]:
    """`[exclude]` の `n123 = "理由"` を {id: 理由} で読む。

    id の綴りは osmium の種別つき、理由は空白だけでない文字列。pbf の版を固定しているので、
    候補に現れなかった除外は綴りの誤りとして `組み立てる` が止める。
    """
    if not path.is_file():
        extract.落とす(f"除外の一覧 {path.name} が無い。--exclusions で渡すこと")
    with open(path, "rb") as f:
        生 = tomllib.load(f)
    表 = 生.get("exclude")
    if not isinstance(表, dict) or set(生) != {"exclude"}:
        extract.落とす(f"{path.name} は [exclude] の表だけを持つこと")
    除外: dict[str, str] = {}
    for id, 理由 in 表.items():
        if 除外のidの形.fullmatch(id) is None:
            extract.落とす(f"{path.name} の id の綴りが読めない: {id!r}")
        if not isinstance(理由, str):
            extract.落とす(f"{path.name} の理由が文字列でない: {id}")
        if not 理由.strip():
            extract.落とす(f"{path.name} の理由が空: {id}")
        除外[id] = 理由
    return 除外


def 会場のidを読む(path: Path) -> set[str]:
    """会場の表の `items[].id`。目印と重なった ID は会場の表が勝つので、抽出の段で外す。"""
    with open(path, encoding="utf-8") as f:
        表 = json.load(f)
    return {項["id"] for 項 in 表["items"]}


def 断片の番号(id: str) -> int:
    """ID の数字の剰余。地域と無関係な軸で、同じ ID は版をまたいでも同じ断片に入る。"""
    return int(id[1:]) % LANDMARK_SHARD_COUNT


def 断片の名前(i: int) -> str:
    """置き場の名前を決める1箇所。`断片を書く` と余りの検査がこれを引く。"""
    return f"landmarks-{i}.jsonl"


def jsonの1行(値) -> str:
    """JSON Lines の1行。区切りを詰め、日本語をエスケープしない。"""
    return json.dumps(値, separators=(",", ":"), ensure_ascii=False) + "\n"


def 断片を組む(項目一覧: Iterable[項目], source: dict) -> list[str]:
    """断片の本文（見出し + 項目行）を断片の番号順に返す。

    見出しの `table_sha256` は、全断片の項目行（各行の末尾の改行を含む）を断片の番号順に
    連結したバイト列の SHA-256。見出し自身は含めない（含めると見出しが自分を参照する）。
    """
    行: list[list[str]] = [[] for _ in range(LANDMARK_SHARD_COUNT)]
    # str の比較は符号位置の順で、ASCII の id ではバイト順と同じ。数値順にしない。
    for 項 in sorted(項目一覧, key=lambda 項: 項.id):
        行[断片の番号(項.id)].append(
            jsonの1行(
                [
                    項.id,
                    項.display_name,
                    項.suffix,
                    round(項.lat, 目印の座標の桁),
                    round(項.lon, 目印の座標の桁),
                    項.radius_m,
                ]
            )
        )
    ハッシュ = hashlib.sha256()
    for 断片の行 in 行:
        for 行値 in 断片の行:
            ハッシュ.update(行値.encode("utf-8"))
    見出し = jsonの1行(
        {
            "table_sha256": ハッシュ.hexdigest(),
            "source": {
                "pbf": source["pbf"],
                "md5": source["md5"],
                "extracted_at": source["extracted_at"],
            },
        }
    )
    return [見出し + "".join(断片の行) for 断片の行 in 行]


def 断片を書く(out: Path, 本文一覧: list[str], 上限: int = 断片の大きさの上限) -> None:
    """断片を `out` の直下へ書く。余りの断片と上限以上の断片は、書く前に止める。

    検査の対象は `out` の直下の `landmarks-*.jsonl` だけで、断片の横に並ぶ他の資産
    （`area-table.json` など）は見ずに残す。断片の数が減ったときの余りは黙って消さず、
    人が消すまで止める。残ると wrangler が古い断片を配り続ける。
    """
    名前一覧 = [断片の名前(i) for i in range(len(本文一覧))]
    余り = sorted(p.name for p in out.glob("landmarks-*.jsonl") if p.name not in 名前一覧)
    if 余り:
        extract.落とす(f"{out} に余りの断片がある: {', '.join(余り)}")
    バイト一覧 = [本文.encode("utf-8") for 本文 in 本文一覧]
    for 名前, バイト in zip(名前一覧, バイト一覧, strict=True):
        if len(バイト) >= 上限:
            extract.落とす(f"断片 {名前} が {len(バイト)} B で上限 {上限} B 以上")
    for 名前, バイト in zip(名前一覧, バイト一覧, strict=True):
        (out / 名前).write_bytes(バイト)


@dataclasses.dataclass
class 目印の集計:
    """漏斗の全段の件数。0 件が「落とさなかった」と「見ていない」のどちらかを分母で読む。"""

    読んだ行: int = 0
    線として落とした: int = 0
    名前の無い: int = 0
    種類に当たらない: int = 0
    幾何が退化した: int = 0
    会場の表と重なった: int = 0
    除外した: int = 0
    まとめた: int = 0
    書いた: int = 0
    種類ごと: Counter = dataclasses.field(default_factory=Counter)


def osmiumを回す(サブコマンド: str, 引数: list[str], 走らせる) -> None:
    rc = 走らせる(["osmium", サブコマンド, "--overwrite", *引数]).returncode
    if rc != 0:
        extract.落とす(f"osmium {サブコマンド} が失敗した: rc={rc}")


def 抽出する(pbf: Path, 抽出日: str, out: Path, 走らせる=subprocess.run) -> None:
    """コンテナの中で osmium を2度回し、候補の geojsonseq と出典を `out` へ書く。

    `tags-filter` は当たった要素と、その幾何に要る参照先（way の node、relation の
    member）を候補の pbf に残す。`export` の `--add-unique-id=type_id` が無いと Feature が
    id を持たず、`-x print_record_separator=false` が無いと行頭に RS が付く。各段の
    終了コードが 0 でなければ後段を呼ばずに止める。md5 は最後に出す（pbf を1回読む）。
    """
    extract.日付を検証する(抽出日, "--extracted-at")
    if not pbf.is_file():
        extract.落とす(f"{pbf} が無い")
    out.mkdir(parents=True, exist_ok=True)
    候補のpbf = out / "candidates.osm.pbf"
    osmiumを回す("tags-filter", ["-o", str(候補のpbf), str(pbf), *tags_filterの式()], 走らせる)
    osmiumを回す(
        "export",
        [
            "-f",
            "geojsonseq",
            "-u",
            "type_id",
            "--geometry-types=point,polygon",
            "-x",
            "print_record_separator=false",
            "-o",
            str(out / "candidates.geojsonseq"),
            str(候補のpbf),
        ],
        走らせる,
    )
    md5 = extract.pbfのmd5(pbf, sys.stderr)
    (out / "source.json").write_text(
        jsonの1行({"pbf": pbf.name, "md5": md5, "extracted_at": 抽出日}), encoding="utf-8"
    )


def 候補を項目にする(行: str, 集計値: 目印の集計) -> tuple[項目, str] | None:
    """候補の1行（GeoJSON の Feature）を項目と種類にする。落としたものは集計に数える。

    見る順は 線 → 名前 → 種類 → 幾何。名前は前後の空白を落としてから使う。
    """
    f = json.loads(行)
    area_id = idを読む(f["id"])
    if area_id is None:
        集計値.線として落とした += 1
        return None
    タグ = f.get("properties") or {}
    名前 = str(タグ.get("name") or "").strip()
    if not 名前:
        集計値.名前の無い += 1
        return None
    幾何 = f.get("geometry") or {}
    面か = 幾何.get("type") != "Point"
    種類 = 種類を決める(タグ, 面か)
    if 種類 is None:
        集計値.種類に当たらない += 1
        return None
    if 面か:
        代表 = 代表点と面積(幾何)
        if 代表 is None:
            集計値.幾何が退化した += 1
            return None
        lat, lon, 面積 = 代表
    else:
        lon, lat = 幾何["coordinates"][:2]
        面積 = None
    display_name, suffix = 表示名と接尾辞(種類, 名前)
    return 項目(area_id, display_name, suffix, lat, lon, 半径を決める(種類, 面積), 面か), 種類


def 会場と除外を外す(
    項目一覧: list[項目], 会場のid: set[str], 除外: dict[str, str], 集計値: 目印の集計
) -> tuple[list[項目], set[str]]:
    """会場の表にある ID と除外の ID を落とす。返すのは残った項目と、候補に現れた除外。

    二重の計上をまとめる前に落とす。後ろへ回すと、落とすべき面が近くの点を吸い込んで
    から消え、点も面も残らない。
    """
    残った: list[項目] = []
    現れた除外: set[str] = set()
    for 項 in 項目一覧:
        if 項.id in 会場のid:
            集計値.会場の表と重なった += 1
        elif 項.id in 除外:
            現れた除外.add(項.id)
            集計値.除外した += 1
        else:
            残った.append(項)
    return 残った, 現れた除外


def 最近傍の度数(項目一覧: list[項目]) -> Counter:
    """同じ文言の最近傍の距離の度数。まとめる距離を決める材料で、境界は表示のためだけ。"""
    組: dict[tuple[str, str], list[項目]] = {}
    for 項 in 項目一覧:
        組.setdefault((項.display_name, 項.suffix), []).append(項)
    度数: Counter = Counter()
    for 組の項目 in 組.values():
        if len(組の項目) < 2:
            度数["同じ文言なし"] += len(組の項目)
            continue
        for i, 項 in enumerate(組の項目):
            最近 = min(
                距離_m((項.lat, 項.lon), (他.lat, 他.lon))
                for j, 他 in enumerate(組の項目)
                if j != i
            )
            度数[度数の見出し(最近)] += 1
    return 度数


def 度数の見出し(距離: float) -> str:
    for 境界 in 度数の境界_m:
        if 距離 <= 境界:
            return f"{境界} m 以下"
    return f"{度数の境界_m[-1]} m 超"


def 材料を出す(
    残す: list[項目], 種類のid: dict[str, str], 度数: Counter, 本文一覧: list[str], err
) -> None:
    """定数を実データで決めるための材料。種類ごとの半径、同じ文言の最近傍、断片の大きさ。"""
    半径の記録: dict[str, list[int]] = {}
    for 項 in 残す:
        半径の記録.setdefault(種類のid[項.id], []).append(項.radius_m)
    for 種類 in sorted(半径の記録):
        半径 = 半径の記録[種類]
        print(
            f"半径 {種類}: 最小 {min(半径)} / 中央値 {statistics.median(半径)} / 最大 {max(半径)} m",
            file=err,
        )
    見出し一覧 = [f"{境界} m 以下" for 境界 in 度数の境界_m] + [f"{度数の境界_m[-1]} m 超", "同じ文言なし"]
    for 見出し in 見出し一覧:
        print(f"同じ文言の最近傍（まとめる前） {見出し}: {度数[見出し]} 件", file=err)
    for i, 本文 in enumerate(本文一覧):
        print(f"断片 {断片の名前(i)}: {本文.count(chr(10)) - 1} 件 / {len(本文.encode('utf-8'))} B", file=err)


def 組み立てる(
    候補の行: Iterable[str],
    source: dict,
    会場のid: set[str],
    除外: dict[str, str],
    除外の一覧の名前: str,
    集計値: 目印の集計,
) -> list[str]:
    """候補の行から断片の本文を組み立てる。

    行ごとの順は 線 → 名前 → 種類 → 幾何 → 会場の表の ID → 除外。会場の重なりと除外は
    二重の計上のまとめより前に落とす（理由は `会場と除外を外す`）。候補に現れなかった
    除外は綴りの誤りとして止める。
    """
    項目一覧: list[項目] = []
    種類のid: dict[str, str] = {}
    for 行 in 候補の行:
        行 = 行.strip()
        if not 行:
            continue
        集計値.読んだ行 += 1
        結果 = 候補を項目にする(行, 集計値)
        if 結果 is None:
            continue
        項, 種類 = 結果
        項目一覧.append(項)
        種類のid[項.id] = 種類
    項目一覧, 現れた除外 = 会場と除外を外す(項目一覧, 会場のid, 除外, 集計値)
    未使用 = sorted(set(除外) - 現れた除外)
    if 未使用:
        違反 = [f"{除外の一覧の名前} の {id} が候補に現れなかった" for id in 未使用]
        for 行 in 違反[:-1]:
            print(f"NG: {行}", file=sys.stderr)
        extract.落とす(違反[-1])
    度数 = 最近傍の度数(項目一覧)
    残す, まとめた = 二重の計上をまとめる(項目一覧)
    集計値.まとめた = まとめた
    集計値.書いた = len(残す)
    集計値.種類ごと.update(種類のid[項.id] for 項 in 残す)
    本文一覧 = 断片を組む(残す, source)
    材料を出す(残す, 種類のid, 度数, 本文一覧, sys.stderr)
    return 本文一覧


def 集計を出す(集計値: 目印の集計, err) -> None:
    for 見出し, 値 in (
        ("読んだ行", 集計値.読んだ行),
        ("線として落とした", 集計値.線として落とした),
        ("名前の無い", 集計値.名前の無い),
        ("種類に当たらない", 集計値.種類に当たらない),
        ("幾何が退化した", 集計値.幾何が退化した),
        ("会場の表と重なった", 集計値.会場の表と重なった),
        ("除外した", 集計値.除外した),
        ("まとめた", 集計値.まとめた),
        ("書いた", 集計値.書いた),
    ):
        print(f"{見出し}: {値} 件", file=err)
    for 種類, 件数 in sorted(集計値.種類ごと.items()):
        print(f"種類 {種類}: {件数} 件", file=err)


def 引数を読む(引数=None):
    p = argparse.ArgumentParser(description="全国の pbf から目印を抽出し、断片へ組み立てる")
    サブ = p.add_subparsers(dest="command", required=True)
    e = サブ.add_parser("extract", help="コンテナの中で osmium を回し、候補と出典を書く")
    e.add_argument("--pbf", required=True, type=Path, help="OSM の pbf")
    e.add_argument("--extracted-at", required=True, help="抽出日（YYYY-MM-DD）")
    e.add_argument("--out", required=True, type=Path, help="候補と出典の置き場")
    b = サブ.add_parser("build", help="候補から断片を組み立てる")
    b.add_argument("--candidates", type=Path, default=REPO / ".cache/landmarks/candidates.geojsonseq")
    b.add_argument("--source", type=Path, default=REPO / ".cache/landmarks/source.json")
    b.add_argument("--area-table", type=Path, default=REPO / "public/area-table.json")
    b.add_argument("--exclusions", type=Path, default=除外の一覧の既定)
    b.add_argument("--out", type=Path, default=REPO / "public")
    return p.parse_args(引数)


def main(引数=None) -> None:
    値 = 引数を読む(引数)
    if 値.command == "extract":
        抽出する(値.pbf, 値.extracted_at, 値.out)
        return
    集計値 = 目印の集計()
    除外 = 除外を読む(値.exclusions)
    会場のid = 会場のidを読む(値.area_table)
    source = json.loads(値.source.read_text(encoding="utf-8"))
    with open(値.candidates, encoding="utf-8") as f:
        本文一覧 = 組み立てる(f, source, 会場のid, 除外, 値.exclusions.name, 集計値)
    断片を書く(値.out, 本文一覧)
    集計を出す(集計値, sys.stderr)


if __name__ == "__main__":
    main()
