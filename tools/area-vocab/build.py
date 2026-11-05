#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""中間 GeoJSON と venues.toml から public/area-table.json を組み立てる.

規則 A の閾値も `AreaId` の形式もここでは見ない。閾値の canonical は
`crates/konoyubi-core/src/area_table_check.rs`、形式の canonical は
`crates/konoyubi-core/src/types.rs` にあり、生成物は `validate_area_table` と
`AreaTable::from_json` を必ず通る。写せば canonical が2つになり、写した側が
古びても何も赤くならない。

venues.toml の schema も持たない。読み手は extract.会場一覧を読む ただ1つで、
必須キー・型・reviewed の日付・site の重複はそちらが見る。ここが唯一の検査で
あるのは、知らないキー（extract.py は dict.get で読むので綴り間違いを黙って
無視する）と、[[venue]] / [venue.override.…] の書き方の矛盾（site 自身の
exclude、exclude と override の重なり）だけである。

exclude の「当たり方」（宣言した exclude が中間データに実在するか）は検査しない。
`extract.棟を選ぶ` と `extract.ホールを選ぶ` は exclude 対象を内包や親を決める前に
落とすため、正しく再抽出された中間データに exclude 対象は決して現れない。中間
データへの実在を要求すると、venues.toml が exclude を持つだけで組み立てが必ず
落ちる。適用（該当する棟を語彙から飛ばすこと）は残す。venues.toml へ exclude を
足して再抽出を忘れた場合の最後の防壁になるためで、規則 A を割る要素は Rust 側の
PolygonTooSmall が拾うが、公共性（住居・寮・社宅）には機械検査が無いので、適用を
落とすとそのまま語彙へ載ってしまう。

override の当たり方は検査を残す。override 対象は exclude と違って中間データから
落とされないので、正しい override は必ず中間データに実在する棟を指す。当たらない
override は書き損じであり、書き損じは表示名が OSM の name へ静かに戻るだけで
Rust 側のどの検査も赤くならない。ここが唯一の防壁である。

依存は標準ライブラリと同じディレクトリの extract.py だけに留める。tomllib は
Python 3.11 以降が持つ。extract は import できるが osmium は要らない。あちらは
`import osmium` を pbf を読む関数の中だけに置いている。
"""

import argparse
import json
import sys
import tomllib
from pathlib import Path

# 同じディレクトリの extract.py。スクリプトとして起動しても
# `python3 -m unittest discover --start-directory tools/area-vocab` から起動しても、
# tools/area-vocab が sys.path の先頭に入るので素の import で解決する。
import extract

# 上書きの無い棟に付ける接尾辞。敷地は接尾辞を持たない(§4.8.4)。
既定の接尾辞 = "周辺"

# 丸めの桁は extract.py が canonical。ここは中間データを読むだけなので、値を
# 写すと同じ丸めの桁が2箇所に literal で並ぶ。入力は既に丸まっているため
# この round は現状 no-op だが、桁が食い違えば静かに情報を落とす側になる。
座標の小数桁 = extract.座標の桁

# venues.toml で読む項目の一覧。extract.py は dict.get で読むので、知らないキーを
# 落とすのはここだけである。extract.py がキーを増やしてここへ足し忘れれば、正しい
# venues.toml が組み立てで落ちる。失敗は静かでない側に倒れる。
会場の既知キー = frozenset(
    {"site", "display_name", "osm_name_at_review", "reviewed", "exclude", "override"}
)
上書きの既知キー = frozenset({"display_name", "osm_name_at_review", "suffix"})
# 中間の role の一覧は extract.py の `役割の順` が canonical。
役割 = frozenset(extract.役割の順)


class 組み立てエラー(Exception):
    """入力が組み立ての前提を満たさない。

    `sys.exit` で落とさず例外にするのは、単体テストが理由を照合できるように
    するためである。コマンド行の入口が捕まえて非零を返す。

    捕まえる射程はこの型だけである。`extract.会場一覧を読む` は schema の違反を
    `sys.exit(1)` で落とすので、そちらは `NG: ...` を標準エラーへ出したまま
    プロセスごと 1 で終わる。呼び出し側から見た結果は同じで、標準出力へ壊れた
    生成物が出ないことも同じである。
    """


def 会場定義を読む(パス: Path) -> dict[str, dict]:
    """venues.toml を site をキーにした表へ直す。

    schema の解釈は `extract.会場一覧を読む` が持つ。ここが足すのは、知らない
    キーの検出(extract.py は dict.get で読むので綴り間違いを黙って無視する)と、
    exclude と override の書き方の矛盾(site 自身が exclude に入っている /
    exclude と override の両方に出る id がある)だけである。どちらも中間データを
    要らないので、venues.toml だけを材料に成立する。

    同じファイルを2度読むのは、綴りの検査が生の表を要るためである。schema の
    判断は生の表に対して行わない。
    """
    if not パス.is_file():
        raise 組み立てエラー(f"{パス} が無い")
    try:
        生 = tomllib.loads(パス.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as 理由:
        raise 組み立てエラー(f"{パス} を TOML として読めない: {理由}") from 理由
    一覧 = 生.get("venue")
    if not isinstance(一覧, list) or not 一覧:
        raise 組み立てエラー(f"{パス} が [[venue]] を1件も持たない")
    for 表 in 一覧:
        if not isinstance(表, dict):
            raise 組み立てエラー("[[venue]] が表になっていない")
        余り = sorted(set(表) - 会場の既知キー)
        if 余り:
            raise 組み立てエラー(f"[[venue]] に知らないキーがある: {余り}")
        上書き一覧 = 表.get("override", {})
        if not isinstance(上書き一覧, dict):
            raise 組み立てエラー("[venue.override] が表になっていない")
        for 要素id, 中身 in 上書き一覧.items():
            if not isinstance(中身, dict):
                raise 組み立てエラー(f"[venue.override.{要素id}] が表になっていない")
            余り = sorted(set(中身) - 上書きの既知キー)
            if 余り:
                raise 組み立てエラー(f"[venue.override.{要素id}] に知らないキーがある: {余り}")

    会場表: dict[str, dict] = {}
    for 会場 in extract.会場一覧を読む(パス):
        除外 = list(会場.exclude)
        if 会場.site in 除外:
            raise 組み立てエラー(f"site {会場.site} 自身が exclude に入っている")
        重なり = sorted(set(除外) & set(会場.override))
        if 重なり:
            raise 組み立てエラー(f"exclude と override の両方に出る id がある: {重なり}")
        会場表[会場.site] = {
            "display_name": 会場.display_name,
            "osm_name_at_review": 会場.osm_name_at_review,
            "exclude": 除外,
            "override": 会場.override,
        }
    return 会場表


def 中間を読む(パス: Path) -> dict:
    """中間 GeoJSON を読む。空の入力は落とす。

    空の中間から空のテーブルが出ると、Rust 側の検査は違反 0 件で通る。
    生成の側で落とさないと「見ていない」が「健全」に見える。
    """
    if not パス.is_file():
        raise 組み立てエラー(f"{パス} が無い")
    try:
        中間 = json.loads(パス.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as 理由:
        raise 組み立てエラー(f"{パス} を JSON として読めない: {理由}") from 理由
    if not isinstance(中間, dict):
        raise 組み立てエラー(f"{パス} の中身が JSON のオブジェクトでない")
    if 中間.get("type") != "FeatureCollection":
        raise 組み立てエラー(f"{パス} の type が FeatureCollection でない")
    features = 中間.get("features")
    if not isinstance(features, list) or not features:
        raise 組み立てエラー(f"{パス} が Feature を1件も持たない")
    return 中間


def 環を語彙の形へ直す(環: list, 要素id: str) -> list[dict[str, float]]:
    """GeoJSON の閉じたリングを、語彙テーブルの開いたリングへ直す。

    GeoJSON の位置は [経度, 緯度] で、語彙テーブルの点は {"lat": …, "lon": …}
    である。ここを取り違えると座標が日本から外れるが、`validate_area_table` は
    範囲を見ないので PolygonTooSmall という別の理由で落ちる。原因が見えない。

    閉じの重複は落とす。語彙テーブルのリングは先頭と末尾を重ねない。
    """
    if len(環) < 4:
        raise 組み立てエラー(f"{要素id} のリングの頂点が {len(環)} 個しかない")
    # 閉じの照合は丸める前の値で行う。GeoJSON は同じ位置を書き写して閉じるので
    # 厳密一致でよい。
    if 環[0] != 環[-1]:
        raise 組み立てエラー(f"{要素id} のリングが閉じていない")

    点列 = []
    for 位置 in 環[:-1]:
        # 3つ組(高度つき)が来たら、高度を緯度として黙って読まない。
        if not isinstance(位置, (list, tuple)) or len(位置) != 2:
            raise 組み立てエラー(f"{要素id} の座標が2つ組でない: {位置!r}")
        経度, 緯度 = 位置
        点列.append({"lat": round(緯度, 座標の小数桁), "lon": round(経度, 座標の小数桁)})
    return 点列


def 判定領域を作る(geometry: dict, 要素id: str) -> dict:
    """MultiPolygon を AreaShape::Polygon の wire の形へ直す。

    coordinates は [部分][リング][点][経度|緯度] の4段で、各部分の最初のリングが
    外周、残りが穴である。穴が無い部分は holes を出さない(serde(default) で
    省略できる。面項目の大半は穴を持たないので、出すと生成物が膨らむ)。
    """
    if not isinstance(geometry, dict) or geometry.get("type") != "MultiPolygon":
        raise 組み立てエラー(f"{要素id} の geometry が MultiPolygon でない")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        raise 組み立てエラー(f"{要素id} の geometry が coordinates を持たない")

    parts = []
    for 部分 in coordinates:
        if not isinstance(部分, list) or not 部分:
            raise 組み立てエラー(f"{要素id} にリングを持たない部分がある")
        part = {"outer": 環を語彙の形へ直す(部分[0], 要素id)}
        穴 = [環を語彙の形へ直す(環, 要素id) for 環 in 部分[1:]]
        if 穴:
            part["holes"] = 穴
        parts.append(part)
    if not parts:
        raise 組み立てエラー(f"{要素id} が部分を1つも持たない")
    return {"kind": "polygon", "parts": parts}


def 名前の食い違いを警告する(要素id: str, レビュー時: str, 現在: str) -> None:
    """OSM の name がレビュー時から変わっていたら警告する。

    落とさない。OSM 側の改名がこちらの表示名を無効にするとは限らないためで、
    判断は人が行う。標準エラーへ出すので `--out -` の標準出力は汚れない。
    """
    if レビュー時 != 現在:
        print(
            f"警告: {要素id} の OSM の name がレビュー時から変わっている"
            f" (レビュー時: {レビュー時} / 現在: {現在})",
            file=sys.stderr,
        )


def ホールの親を確かめる(
    要素id: str, properties: dict, features: dict[str, dict], venue: str, 会場: dict
) -> str | None:
    """ホールの parent が同じ会場の棟を指していることを確かめ、親の id を返す。

    親が exclude に挙がっていれば None を返し、呼び手はホールを飛ばす。最後の防壁は
    推移的に効かせる。棟だけを落としてホールを残すと、親の無いホールが語彙に載る。
    親の exclude は親の実在より前に見る。正しく再抽出された中間では除外した棟が
    消えているので、順が逆だと「親が中間データに無い」で落ちる。

    包含（ホールが親の棟に収まるか）は見ない。抽出は代表点で親を当てるだけで、
    包含の判定は Rust の `validate_area_table` が許容つきで1箇所に持つ。
    """
    親id = properties.get("parent")
    if not isinstance(親id, str) or not 親id:
        raise 組み立てエラー(f"ホール {要素id} が parent を持たない")
    if 親id in 会場["exclude"]:
        return None
    if 親id not in features:
        raise 組み立てエラー(f"ホール {要素id} の親 {親id} が中間データに無い")
    親の属性 = features[親id].get("properties", {})
    親のrole = 親の属性.get("role")
    if 親のrole != "building":
        raise 組み立てエラー(f"ホール {要素id} の親 {親id} の role が building でない: {親のrole!r}")
    親のvenue = 親の属性.get("venue")
    if 親のvenue != venue:
        raise 組み立てエラー(
            f"ホール {要素id} の親 {親id} の venue が {親のvenue!r} でホールの {venue!r} と違う"
        )
    return 親id


def 語彙テーブルを組み立てる(中間: dict, 会場表: dict[str, dict]) -> dict:
    """中間 GeoJSON と会場定義から語彙テーブルの dict を作る。"""
    features: dict[str, dict] = {}
    for feature in 中間["features"]:
        if not isinstance(feature, dict):
            raise 組み立てエラー("Feature がオブジェクトでない")
        要素id = feature.get("id")
        if not isinstance(要素id, str) or not 要素id:
            raise 組み立てエラー("id を持たない Feature がある")
        if 要素id in features:
            raise 組み立てエラー(f"id {要素id} の Feature が2件ある")
        features[要素id] = feature

    # override は会場ごとに数える。会場をまたいで1つの集合に貯めると、ある会場が
    # 消費した id が別の会場の綴り間違いを「使われた」ことにして、宙に浮いた判定が
    # 素通りする。会場が1つの間は発火しないので、形の側で塞いでおく。
    #
    # exclude は数えない。`extract.棟を選ぶ` と `extract.ホールを選ぶ` が exclude
    # 対象を内包や親を決める前に落とすので、正しく再抽出された中間データに exclude
    # 対象は決して現れない。
    # 当たり方をここで検査すると、venues.toml が exclude を持つだけで組み立てが
    # 必ず落ちる。適用(該当する棟を語彙から飛ばすこと)だけを残す。venues.toml へ
    # exclude を足して再抽出を忘れた場合の最後の防壁になるためで、規則 A を割る
    # 要素は Rust 側の PolygonTooSmall が拾うが、公共性(住居・寮・社宅)には機械
    # 検査が無いので、適用を落とすとそのまま語彙へ載ってしまう。
    使った上書き: set[tuple[str, str]] = set()
    見た敷地: set[str] = set()
    items = []
    # 中間データの並びのまま辿る。ここで先に並べ替えると末尾の items.sort が
    # 常に何もしない行になり、消しても全件緑で通る。
    for 要素id, feature in features.items():
        properties = feature.get("properties")
        if not isinstance(properties, dict):
            raise 組み立てエラー(f"{要素id} が properties を持たない")
        role = properties.get("role")
        if role not in 役割:
            raise 組み立てエラー(
                f"{要素id} の role が {sorted(役割)} のどれでもない: {role!r}"
            )
        venue = properties.get("venue")
        if venue not in 会場表:
            raise 組み立てエラー(f"{要素id} の venue {venue!r} が venues.toml に無い")
        会場 = 会場表[venue]
        osm_name = properties.get("osm_name")
        if not isinstance(osm_name, str) or not osm_name:
            raise 組み立てエラー(f"{要素id} が osm_name を持たない")

        if role == "site":
            if venue != 要素id:
                raise 組み立てエラー(f"敷地 {要素id} の venue が自分自身でない: {venue}")
            見た敷地.add(要素id)
            名前の食い違いを警告する(要素id, 会場["osm_name_at_review"], osm_name)
            # 敷地は親を持たず、接尾辞も持たない(§4.8.4)。
            項目 = {
                "id": 要素id,
                "shape": 判定領域を作る(feature.get("geometry"), 要素id),
                "display_name": 会場["display_name"],
            }
        else:
            # building と hall で共有する。違いは parent_id だけである。
            if 要素id in 会場["exclude"]:
                continue
            if role == "hall":
                親id = ホールの親を確かめる(要素id, properties, features, venue, 会場)
                if 親id is None:
                    continue
            else:
                親id = venue
            # 上書きは extract.棟の上書き で、未指定のフィールドは None で来る。
            # 既定値を埋めるのはここである(extract.py で埋めると既定の
            # canonical が2箇所になる)。
            上書き = 会場["override"].get(要素id)
            if 上書き is None:
                表示名, 接尾辞 = osm_name, 既定の接尾辞
            else:
                使った上書き.add((venue, 要素id))
                名前の食い違いを警告する(要素id, 上書き.osm_name_at_review, osm_name)
                表示名 = osm_name if 上書き.display_name is None else 上書き.display_name
                接尾辞 = 既定の接尾辞 if 上書き.suffix is None else 上書き.suffix
            項目 = {
                "id": 要素id,
                "shape": 判定領域を作る(feature.get("geometry"), 要素id),
                "parent_id": 親id,
                "display_name": 表示名,
                "suffix": 接尾辞,
            }
        items.append(項目)

    足りない敷地 = sorted(set(会場表) - 見た敷地)
    if 足りない敷地:
        raise 組み立てエラー(f"venues.toml が宣言した敷地が中間データに無い: {足りない敷地}")
    for site, 会場 in 会場表.items():
        宙に浮いた上書き = sorted(x for x in set(会場["override"]) if (site, x) not in 使った上書き)
        if 宙に浮いた上書き:
            raise 組み立てエラー(f"{site} の override が当たっていない: {宙に浮いた上書き}")

    # 中間データと同じ鍵で並べる。ここで文字列の辞書順を使うと、追跡下の2つの
    # 派生物が同じ AreaId 空間を別々の順序で並べることになる。
    items.sort(key=lambda 項目: extract.並べ替えの鍵(項目["id"]))
    return {"items": items}


def 直列化する(テーブル: dict) -> str:
    """決定的な JSON にする。`scripts/verify_area_table_rebuild.py` の byte 一致検査がこの形に懸かる。"""
    return json.dumps(テーブル, ensure_ascii=False, indent=2) + "\n"


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
中間の既定 = REPO_ROOT / "tools" / "area-vocab" / "intermediate.geojson"
会場定義の既定 = REPO_ROOT / "tools" / "area-vocab" / "venues.toml"
出力の既定 = REPO_ROOT / "public" / "area-table.json"


def main(argv: list[str] | None = None) -> int:
    引数 = argparse.ArgumentParser(
        description="中間 GeoJSON と venues.toml から語彙テーブルを組み立てる"
    )
    引数.add_argument("--intermediate", type=Path, default=中間の既定)
    引数.add_argument("--venues", type=Path, default=会場定義の既定)
    引数.add_argument("--out", default=str(出力の既定), help="- を渡すと標準出力へ出す")
    設定 = 引数.parse_args(argv)

    try:
        中間 = 中間を読む(設定.intermediate)
        会場表 = 会場定義を読む(設定.venues)
        テーブル = 語彙テーブルを組み立てる(中間, 会場表)
    except 組み立てエラー as 理由:
        # 落ちたときは書き出さない。前回の生成物を壊れた状態で上書きしない。
        print(f"NG: {理由}", file=sys.stderr)
        return 1

    出力 = 直列化する(テーブル)
    if 設定.out == "-":
        sys.stdout.write(出力)
        return 0

    try:
        Path(設定.out).write_text(出力, encoding="utf-8")
    except OSError as 理由:
        # `extract.書き先を確かめる` は流用しない。あちらの `落とす` は
        # sys.exit(1) するので main() の「int を返す」契約が壊れる。ここは
        # 一瞬で終わる処理なので、事前確認ではなく書き出し自体を try に
        # 含めて他の失敗経路と同じ NG: ... + 非零へ揃える。
        print(f"NG: {設定.out} へ書き出せない: {理由}", file=sys.stderr)
        return 1
    print(f"{設定.out} へ {len(テーブル['items'])} 件を書いた", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
