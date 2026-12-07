# konoyubi-area-vocab

位置共有ツール konoyubi が、利用者の位置を「どの会場のどの棟の周辺か」という粗いエリア名へ置き換えるときに使う語彙テーブルと、それを OpenStreetMap のデータから作る抽出スクリプトの写しです。

This repository is a copy of the area vocabulary table that konoyubi uses to coarsen a user's location into an area name, and of the scripts that extract it from OpenStreetMap data.

## データの出典とライセンス / Data attribution and license

語彙テーブルは OpenStreetMap から作った Derivative Database です。

- 出典: © OpenStreetMap contributors（<https://www.openstreetmap.org/copyright>）
- ライセンス: [Open Data Commons Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/)。本文は `LICENSE-DATA`
- 抽出元: Geofabrik が配布する日本の抽出データ（<https://download.geofabrik.de/asia/japan.html>）。Data processed by Geofabrik GmbH

The area table is a Derivative Database of OpenStreetMap data, © OpenStreetMap contributors, available under the Open Database License (ODbL) 1.0. The full text is in `LICENSE-DATA`.

ODbL の対象は次の4つです。

- `public/area-table.json`（語彙テーブル本体）
- `public/landmarks-{i}.jsonl`（全国の目印の表の断片。駅・公園・像などを ID の剰余で分けたもの）
- `tools/area-vocab/intermediate.geojson`（抽出した敷地・棟・ホールの中間データ）
- `tools/area-vocab/venues.toml`（会場の選定。OpenStreetMap の要素 ID と名前を含む）

## コードのライセンス / Code license

`tools/area-vocab/` の中で、上に挙げた ODbL の対象以外のファイルは [Mozilla Public License 2.0](https://mozilla.org/MPL/2.0/) です。本文は `LICENSE`。ODbL 1.0 の 2.3(a) により、データベースの作成に使うプログラムには ODbL が及ばないため、コードには別のライセンスを付けています。

Files under `tools/area-vocab/` other than the ODbL files listed above are licensed under the Mozilla Public License 2.0 (see `LICENSE`).

## このリポジトリについての断り

- このリポジトリは konoyubi の本体（非公開）から一方向に写したもので、ここで直接は変更しません。ファイルの中身は本体のコミットと byte で一致し、コミットの件名がそのコミットを指します
- コメントや docstring は、本体の非公開のファイル（Rust のクレート、設計文書の節番号、検査のスクリプトやタスクの名前）を指すことがあります。ここからは辿れません
- 本体では、生成した語彙テーブルを、ポリゴンの寸法の下限（位置をそれより細かく開示しないための規則）とエリア ID の形式の検査に必ず通します。その検査は本体の側にだけあり、このリポジトリには含まれません。ここで `build.py` を回して作ったテーブルは、その検査を経ていません
- 中間データが抽出したときのまま保たれていることの照合も、本体の側にだけあります
- 目印の表は、公共性を欠く項目と、名前が表示の文字の規則（改行やゼロ幅の文字などを弾く規則）に反する項目を、本体の非公開の一覧で外してから組んでいます。一覧はこのリポジトリに含めません。ここで `landmarks.py build` を回すときは、`[exclude]` の表だけを持つ toml を `--exclusions` で渡してください。渡す一覧が違えば、組んだ表はこのリポジトリの表と一致しません

## テストの回し方

Python 3.11 以降で、リポジトリの根から次を回します。標準ライブラリだけで動き、OpenStreetMap のデータも osmium も要りません。

```
python3 -m unittest discover --start-directory tools/area-vocab --pattern 'test_*.py'
```

抽出そのもの（`extract.py`）は osmium と日本全体の pbf（約 2.3 GiB）を要ります。依存は `extract.py` の先頭の PEP 723 のメタデータが宣言しています。全国の目印の抽出（`landmarks.py extract`）は osmium-tool の CLI と同じ pbf を要り、`landmarks.Dockerfile` のコンテナの中で回します。組み立て（`landmarks.py build`）は標準ライブラリだけで動きます。
