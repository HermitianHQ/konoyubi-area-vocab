# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""fetch.py の判定を、ネットワークにも 2.34 GiB にも触れずに固定する.

見るのは合成した fixture に対する判定であって、実物の pbf の形式ではない。
「OSMHeader が本体の先頭の窓に現れる」という前提は、下の `実物の先頭` が実物から
写した 32 バイトなので満たされていることを確認済みである。ただしこのファイルは
その前提を pin しない。実物の形式が変わったときに気づくのは `just vocab-fetch`
の実行である。

取得の本体（HEAD / GET / Range による再開 / 再試行 / 空き容量）はここを通らない。
壊れれば md5 の関門が受け止め、露見は just vocab-fetch の実行時である。
"""

import tempfile
import unittest
from pathlib import Path

import fetch

# 実物の先頭 32 バイトの写し（2026-09-03 実測）。OSMHeader は 6 バイト目から始まる。
# 0xac / 0x9b / 0xa6 / 0x9c / 0xff を含むので、判定を str へ decode する形に書き換えると
# ここだけが落ちる。実物の形式を pin する役割は持たない（上の docstring）。
実物の先頭 = bytes.fromhex("0000000e0a094f534d48656164657218ac01109b011aa601789c019b0064ff0a")


class 定数(unittest.TestCase):
    def test_版の綴りは日付入りの月次アンカーである(self):
        self.assertEqual(fetch.PBF_NAME, "japan-260901.osm.pbf")

    def test_取得元はhttpsのGeofabrikである(self):
        self.assertEqual(fetch.BASE_URL, "https://download.geofabrik.de/asia")

    def test_大きさの帯(self):
        self.assertEqual(fetch.PBF_MIN_BYTES, 1_500_000_000)
        self.assertEqual(fetch.PBF_MAX_BYTES, 4_000_000_000)

    def test_先頭の窓は三十二バイトである(self):
        self.assertEqual(fetch.PBF_HEAD_WINDOW, 32)

    def test_待ち時間と再試行と塊の大きさ(self):
        self.assertEqual(fetch.HTTP_TIMEOUT_SEC, 60)
        self.assertEqual(fetch.RETRY_COUNT, 3)
        self.assertEqual(fetch.RETRY_DELAY_SEC, 5)
        self.assertEqual(fetch.CHUNK_BYTES, 1 << 20)

    def test_OSM_DIRはREPO_ROOTのキャッシュ配下に組まれる(self):
        # ".cache" / "osm" のどちらの綴りを変えても、REPO_ROOT を素通りする
        # 別の基点へ差し替えても落ちる。右辺は独立したリテラルで、fetch.OSM_DIR を
        # 経由しない。
        self.assertEqual(fetch.OSM_DIR, fetch.REPO_ROOT / ".cache" / "osm")

    def test_REPO_ROOTはリポジトリの根である(self):
        # 根からの相対で一意に決まるファイルの存在で見る。parent の段数を誤ると
        # REPO_ROOT が根からずれ、ここが緑にならない。justfile を印にしないのは、
        # このディレクトリを写した先のリポジトリに justfile が無いためである。
        self.assertTrue((fetch.REPO_ROOT / "public" / "area-table.json").is_file())


class 大きさの帯(unittest.TestCase):
    def test_下限と上限のちょうどは通す(self):
        self.assertTrue(fetch.帯に入る(str(fetch.PBF_MIN_BYTES)))
        self.assertTrue(fetch.帯に入る(str(fetch.PBF_MAX_BYTES)))

    def test_下限の一つ下と上限の一つ上は通さない(self):
        self.assertFalse(fetch.帯に入る(str(fetch.PBF_MIN_BYTES - 1)))
        self.assertFalse(fetch.帯に入る(str(fetch.PBF_MAX_BYTES + 1)))

    def test_取り違えたHTMLの桁は通さない(self):
        # 196 と 9609 は取り違えた HTML の桁の例であって、実測の出典ではない。
        self.assertFalse(fetch.帯に入る("0"))
        self.assertFalse(fetch.帯に入る("196"))
        self.assertFalse(fetch.帯に入る("9609"))

    def test_数でないものと無いものは通さない(self):
        self.assertFalse(fetch.帯に入る("abc"))
        self.assertFalse(fetch.帯に入る(""))
        self.assertFalse(fetch.帯に入る(None))
        # 全角。int() は 2509463883 に読むが、Content-Length の桁は ASCII だけである。
        self.assertFalse(fetch.帯に入る("２５０９４６３８８３"))


class 内容の種別(unittest.TestCase):
    def test_octet_streamは通す(self):
        self.assertTrue(fetch.pbfの内容種別である("application/octet-stream"))

    def test_charset付きも通す(self):
        self.assertTrue(fetch.pbfの内容種別である("application/octet-stream; charset=binary"))

    def test_HTMLと空と無いものは通さない(self):
        self.assertFalse(fetch.pbfの内容種別である("text/html; charset=iso-8859-1"))
        self.assertFalse(fetch.pbfの内容種別である(""))
        self.assertFalse(fetch.pbfの内容種別である(None))

    def test_前方一致だけの誤りは通さない(self):
        self.assertFalse(fetch.pbfの内容種別である("application/octet-streamx"))


class 本体の先頭(unittest.TestCase):
    def 置く(self, d: str, 名前: str, 中身: bytes) -> Path:
        パス = Path(d) / 名前
        パス.write_bytes(中身)
        return パス

    def test_実物の先頭を通す(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(fetch.先頭にOSMHeaderがある(self.置く(d, "good.bin", 実物の先頭)))

    def test_窓のちょうど内側で終わる綴りは通す(self):
        # 23 + len("OSMHeader") = 32。窓を 1 縮めると落ちる。
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(fetch.先頭にOSMHeaderがある(self.置く(d, "edge.bin", b"A" * 23 + b"OSMHeader")))

    def test_窓を一バイトはみ出す綴りは通さない(self):
        # 24 + 9 = 33。最後の r が窓の外に出る。窓を 1 広げると通ってしまう。
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(fetch.先頭にOSMHeaderがある(self.置く(d, "late.bin", b"A" * 24 + b"OSMHeader")))

    def test_HTMLと空と無いファイルは通さない(self):
        with tempfile.TemporaryDirectory() as d:
            html = b"<html>\n<head><title>301 Moved Permanently</title></head>\n"
            self.assertFalse(fetch.先頭にOSMHeaderがある(self.置く(d, "html.bin", html)))
            self.assertFalse(fetch.先頭にOSMHeaderがある(self.置く(d, "empty.bin", b"")))
            self.assertFalse(fetch.先頭にOSMHeaderがある(Path(d) / "none.bin"))


class サイドカーの一行(unittest.TestCase):
    名前 = "japan-260901.osm.pbf"
    ハッシュ = "d41d8cd98f00b204e9800998ecf8427e"

    def test_想定の形ならハッシュを返す(self):
        self.assertEqual(fetch.サイドカーの行を読む(f"{self.ハッシュ}  {self.名前}\n", self.名前), self.ハッシュ)

    def test_末尾の改行は無くてもよい(self):
        self.assertEqual(fetch.サイドカーの行を読む(f"{self.ハッシュ}  {self.名前}", self.名前), self.ハッシュ)

    def test_大文字のハッシュもそのまま返す(self):
        大文字 = self.ハッシュ.upper()
        self.assertEqual(fetch.サイドカーの行を読む(f"{大文字}  {self.名前}", self.名前), 大文字)

    def test_別の版の名前は通さない(self):
        self.assertIsNone(fetch.サイドカーの行を読む(f"{self.ハッシュ}  other.osm.pbf", self.名前))

    def test_名前が合っていても桁が違えば通さない(self):
        # 名前を正しく置く。名前が空だと名前の検査でも落ちて、桁の検査を単独で pin できない。
        self.assertIsNone(fetch.サイドカーの行を読む(f"{self.ハッシュ[:31]}  {self.名前}", self.名前))
        self.assertIsNone(fetch.サイドカーの行を読む(f"{self.ハッシュ}0  {self.名前}", self.名前))

    def test_十六進でない桁は通さない(self):
        self.assertIsNone(fetch.サイドカーの行を読む(f"{'g' * 32}  {self.名前}", self.名前))

    def test_HTMLと空と複数行は通さない(self):
        self.assertIsNone(fetch.サイドカーの行を読む("<html>\n<head></head>", self.名前))
        self.assertIsNone(fetch.サイドカーの行を読む("", self.名前))
        self.assertIsNone(fetch.サイドカーの行を読む(f"{self.ハッシュ}  {self.名前}\n\n", self.名前))
        self.assertIsNone(fetch.サイドカーの行を読む(f"{self.ハッシュ}  {self.名前}\r\n", self.名前))


class md5の照合(unittest.TestCase):
    # 空のファイルの md5 は環境によらず決まっている。
    空のmd5 = "d41d8cd98f00b204e9800998ecf8427e"

    def 空のファイル(self, d: str) -> Path:
        パス = Path(d) / "empty.bin"
        パス.write_bytes(b"")
        return パス

    def test_空のファイルのmd5は決まっている(self):
        with tempfile.TemporaryDirectory() as d:
            パス = self.空のファイル(d)
            self.assertEqual(fetch.md5を計る(パス), self.空のmd5)
            self.assertTrue(fetch.md5が一致する(パス, self.空のmd5))

    def test_大文字の期待値でも一致する(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(fetch.md5が一致する(self.空のファイル(d), self.空のmd5.upper()))

    def test_違うハッシュは一致しない(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(fetch.md5が一致する(self.空のファイル(d), "f" * 32))


class 転送を追わない仕組み(unittest.TestCase):
    """`_転送を追わない.redirect_request` は引数だけを見て None を返す純粋な判断であり、

    「取得の本体はここを通らない」の対象ではない。判定そのもの（None を返す）と、
    取り付け（_OPENER が実際にこのハンドラを持つ）の両方を見る。片方だけでは
    `build_opener()` へ差し替えて登録ごと落とす変異を捕まえられない。
    """

    def test_redirect_requestは常にNoneを返す(self):
        # 6 引数のどれにも None を渡さない。None を渡すと、引数をそのまま返す実装
        # （`return req` など）が None を返してしまい、この主張が素通りする（実測）。
        ハンドラ = fetch._転送を追わない()
        目印 = object()
        self.assertIsNone(
            ハンドラ.redirect_request(目印, 目印, 302, "移動", {"Location": "x"}, "https://example.invalid/")
        )

    def test_openerに転送を追わないハンドラが登録されている(self):
        self.assertTrue(any(isinstance(h, fetch._転送を追わない) for h in fetch._OPENER.handlers))
