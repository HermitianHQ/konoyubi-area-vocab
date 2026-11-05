#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""OSM の日本抽出データ（pbf）を取得し、版と中身を確かめて .cache/osm/ へ置く.

データは OpenStreetMap contributors / ODbL。出所とライセンスの canonical は
docs/architecture.md の 4.8.5 である。

標準出力へ出すのは検証済みファイルの絶対パス1行だけで、診断は標準エラーへ出す。
呼び出し側が $(...) で受け取れる形にするためで、scripts/inbound_size_limit.py と
同じ約束である。

判定（引数だけを見て、ネットワークにも 2.34 GiB にも触れない関数）と、それを呼ぶ
取得の本体を分けてある。判定は test_fetch.py が合成した fixture で1件ずつ通す /
落とすを主張し、just py-test が ci で回す。本番の経路と検査は同じ関数を呼ぶ。
"""

import hashlib
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from http.client import HTTPMessage, IncompleteRead
from pathlib import Path
from typing import NoReturn

# 版の canonical はこの2行。日付入りの綴りを直に置く。japan-latest.osm.pbf は
# 302 で日付入り URL へ転送されるので版を固定できない。日次版の保持は短く、
# 月次アンカー（YYMM01）は日次の保持期間を越えて残る（2026-09-02 実測）。そちらを指す。
BASE_URL = "https://download.geofabrik.de/asia"
PBF_NAME = "japan-260901.osm.pbf"

# Content-Length の帯。下限は取り違えた HTML（数百バイトから数 KB）を通さないため、
# 上限は想定より大きいものをホストへ落とさないため。
PBF_MIN_BYTES = 1_500_000_000
PBF_MAX_BYTES = 4_000_000_000

# 本体の先頭を見る窓の幅。この綴りが窓の幅の canonical で、メッセージも判定も
# ここを読む。広げると HTML の途中にたまたま同じ綴りがあっても通る。
PBF_HEAD_WINDOW = 32

# HTTP の待ち時間。接続と、1回の読み取りの両方に掛かる。取得全体の上限は置かない。
# この大きさの取得に時間の上限を置くと回線の速さが判定に混ざる。止めたいのは
# 無反応なので、1回の読み取りが返らない時間で見る。
HTTP_TIMEOUT_SEC = 60

# 取得が途中で切れたときの再試行。続きは Range で取るので頭からは引き直さない。
RETRY_COUNT = 3
RETRY_DELAY_SEC = 5

# 本体を書く単位。2.34 GiB を一括でメモリへ載せない。
CHUNK_BYTES = 1 << 20

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OSM_DIR = REPO_ROOT / ".cache" / "osm"


def 落とす(理由: str) -> NoReturn:
    print(f"fetch.py: {理由}", file=sys.stderr)
    sys.exit(1)


def 知らせる(文言: str) -> None:
    print(f"fetch.py: {文言}", file=sys.stderr)


# --- 判定。引数だけを見て、ネットワークにも触れない ---


def 帯に入る(値: str | None) -> bool:
    """Content-Length が想定の帯に入るか。

    桁は [0-9] で見る。str.isdigit() と int() は全角数字も通すので使わない。
    """
    if 値 is None or re.fullmatch(r"[0-9]+", 値) is None:
        return False
    return PBF_MIN_BYTES <= int(値) <= PBF_MAX_BYTES


def pbfの内容種別である(値: str | None) -> bool:
    """Content-Type が pbf のものか。charset 付きも通す。"""
    if 値 is None:
        return False
    return 値 == "application/octet-stream" or 値.startswith("application/octet-stream;")


def 先頭にOSMHeaderがある(パス: Path) -> bool:
    """本体の先頭が pbf か。

    窓を PBF_HEAD_WINDOW バイトに閉じるのは、HTML の途中にたまたま同じ綴りが
    あっても通さないためである。bytes のまま探す。実物の先頭 32 バイトは非 ASCII
    バイトを含むので、str へ decode する形に書き換えると実物だけが落ちる。
    """
    if not パス.is_file():
        return False
    with パス.open("rb") as 入力:
        return b"OSMHeader" in 入力.read(PBF_HEAD_WINDOW)


def サイドカーの行を読む(本文: str, 想定の名前: str) -> str | None:
    """.md5 の中身が「32 桁の16進 + 空白 + 想定のファイル名」の1行なら、そのハッシュを返す。

    HTML が返ってきた場合をここで落とす。ファイル名まで見るのは、別の版の
    サイドカーで照合して「通ったのに版が違う」状態を作らないためである。
    末尾の LF は1つだけ許す（サイドカーは LF で終わる。2026-09-03 実測）。
    """
    if 本文.endswith("\n"):
        本文 = 本文[:-1]
    if "\n" in 本文 or "\r" in 本文:
        return None
    一致 = re.fullmatch(r"([0-9a-fA-F]{32})[ \t]+(\S+)", 本文)
    if 一致 is None or 一致.group(2) != 想定の名前:
        return None
    return 一致.group(1)


def md5を計る(パス: Path) -> str:
    """md5 を小文字16進で出す。file_digest は塊で読むので 2.34 GiB を一括で載せない。"""
    with パス.open("rb") as 入力:
        return hashlib.file_digest(入力, "md5").hexdigest()


def md5が一致する(パス: Path, 期待: str) -> bool:
    return md5を計る(パス) == 期待.lower()


# --- HTTP。test_fetch.py はここを通らない ---


class _転送を追わない(urllib.request.HTTPRedirectHandler):
    """転送を追わない。3xx は HTTPError として状態コードごと呼び出し側へ返る。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_転送を追わない())


def 転送を追わずにHEADを投げる(url: str) -> tuple[int, HTTPMessage]:
    """状態コードとヘッダを返す。

    存在しないパスは 404 ではなく応答が返らない（2026-09-03 実測。日付を誤った綴りも
    ディレクトリ形の URL も 45 秒で時間切れになり、既知の 200 の経路は同じ時刻に
    1 秒で返った）。よって綴りの誤りは「HEAD が N を返した」ではなく時間切れの
    文言で落ちる。倒れる向きは同じで、どちらも取得へ進まない。
    """
    要求 = urllib.request.Request(url, method="HEAD")
    try:
        with _OPENER.open(要求, timeout=HTTP_TIMEOUT_SEC) as 応答:
            return 応答.status, 応答.headers
    except urllib.error.HTTPError as 例外:
        return 例外.code, 例外.headers
    except OSError as 例外:
        落とす(f"HEAD が接続エラーか時間切れで終わった ({url}): {例外}")


def 本体を取る(url: str, 一時: Path, 総バイト数: int) -> None:
    """一時ファイルへ本体を取る。途中まで取れていれば Range で続きから取る。

    中身は最後に md5 で照合するので、継ぎ足しが壊れていても通らない。途中で
    切れたら RETRY_DELAY_SEC 秒待って続きから取り直し、RETRY_COUNT 回で諦める。
    HTTP のエラー（4xx / 5xx）は再試行しない。綴りやサーバの状態は待っても変わらない。
    Content-Length 既知の応答が本文の途中で閉じられると `http.client.IncompleteRead`
    が飛ぶ。`OSError` の派生ではないので別に拾い、同じ再試行の扱いにする。
    """
    for 回 in range(RETRY_COUNT + 1):
        手元 = 一時.stat().st_size if 一時.is_file() else 0
        if 手元 >= 総バイト数:
            return
        ヘッダ = {"Range": f"bytes={手元}-"} if 手元 else {}
        要求 = urllib.request.Request(url, headers=ヘッダ)
        try:
            with _OPENER.open(要求, timeout=HTTP_TIMEOUT_SEC) as 応答:
                # 続きから取ると 206、頭から取ると 200 が返る。Range を送ったのに
                # 200 が返ったらサーバが続きを認めていないので、頭から書き直す。
                if 応答.status not in (200, 206):
                    落とす(f"GET が {応答.status} を返した")
                書き方 = "ab" if 応答.status == 206 else "wb"
                with 一時.open(書き方) as 出力:
                    shutil.copyfileobj(応答, 出力, CHUNK_BYTES)
            return
        except urllib.error.HTTPError as 例外:
            落とす(f"GET が {例外.code} を返した")
        except (OSError, IncompleteRead) as 例外:
            if 回 == RETRY_COUNT:
                落とす(f"取得が {RETRY_COUNT + 1} 回とも途中で切れた: {例外}")
            知らせる(f"取得が途中で切れた ({回 + 1} 回目): {例外}。{RETRY_DELAY_SEC} 秒後に続きから取る")
            time.sleep(RETRY_DELAY_SEC)


def サイドカーを取る(url: str) -> str:
    """.md5 の本文を文字列で返す。

    サイドカーは 55 B である。1塊を超える本文は形の検査で落ちるので、それ以上は読まない。
    """
    要求 = urllib.request.Request(url)
    try:
        with _OPENER.open(要求, timeout=HTTP_TIMEOUT_SEC) as 応答:
            if 応答.status != 200:
                落とす(f".md5 の取得が {応答.status} を返した")
            return 応答.read(CHUNK_BYTES).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as 例外:
        落とす(f".md5 の取得が {例外.code} を返した")
    except OSError as 例外:
        落とす(f".md5 の取得が接続エラーか時間切れで終わった: {例外}")


def 取得する() -> Path:
    url = f"{BASE_URL}/{PBF_NAME}"
    完成 = OSM_DIR / PBF_NAME
    サイドカー = OSM_DIR / f"{PBF_NAME}.md5"
    一時 = OSM_DIR / f"{PBF_NAME}.part"

    OSM_DIR.mkdir(parents=True, exist_ok=True)

    # 手元に検証済みの一式があればネットワークへ出ない。完成ファイルがあることは
    # 「md5 まで照合済み」を意味するが、外から置かれた可能性があるので毎回見る。
    if 完成.is_file() and サイドカー.is_file():
        期待 = サイドカーの行を読む(サイドカー.read_text(encoding="utf-8", errors="replace"), PBF_NAME)
        if 期待 is not None and 先頭にOSMHeaderがある(完成) and md5が一致する(完成, 期待):
            知らせる(f"手元の {PBF_NAME} を検証した。取得しない")
            return 完成
        知らせる(f"手元の {PBF_NAME} が検証に落ちた。消して取り直す")
        完成.unlink()
        サイドカー.unlink()

    状態, ヘッダ = 転送を追わずにHEADを投げる(url)
    if 状態 != 200:
        落とす(f"HEAD が {状態} を返した ({url})。PBF_NAME の綴りを確かめること")
    内容種別 = ヘッダ.get("Content-Type")
    if not pbfの内容種別である(内容種別):
        落とす(f"Content-Type が [{内容種別}]。200 でも中身が pbf ではない")
    長さ = ヘッダ.get("Content-Length")
    if not 帯に入る(長さ):
        落とす(f"Content-Length が [{長さ}]。想定の帯の外なので取得しない")
    総バイト数 = int(長さ)
    知らせる(f"取得する: {url} ({総バイト数} B)")

    # 置き場の空きを先に見る。
    空き = shutil.disk_usage(OSM_DIR).free
    要る = 総バイト数 * 12 // 10
    if 空き < 要る:
        落とす(f"空きが {空き} B。{要る} B 要るので取得しない")

    if 一時.is_file() and 一時.stat().st_size > 総バイト数:
        知らせる(".part が想定より大きい。消して取り直す")
        一時.unlink()
    本体を取る(url, 一時, 総バイト数)

    実際の大きさ = 一時.stat().st_size
    if 実際の大きさ != 総バイト数:
        落とす(f"取得後の大きさが {実際の大きさ} B で Content-Length と違う")
    if not 先頭にOSMHeaderがある(一時):
        落とす(f"本体の先頭 {PBF_HEAD_WINDOW} バイトに OSMHeader が無い。pbf ではない")

    # .md5 も同じ squid クラスタ越しに来るので中身の形まで見る。Content-Type は
    # 見ない。サイドカーも application/octet-stream を返すので判別に使えない
    # （2026-09-03 実測）。
    期待 = サイドカーの行を読む(サイドカーを取る(f"{url}.md5"), PBF_NAME)
    if 期待 is None:
        落とす(".md5 の中身が想定の形ではない")
    if not md5が一致する(一時, 期待):
        実際 = md5を計る(一時)
        一時.unlink()
        落とす(f"md5 が合わない (期待 {期待} / 実際 {実際})。.part を消した")

    # サイドカーを先に置く。完成ファイルがあるのにサイドカーが無い状態を作らない。
    サイドカー.write_text(f"{期待}  {PBF_NAME}\n", encoding="utf-8")
    一時.replace(完成)
    知らせる(f"検証した: {完成}")
    return 完成


def main(argv: list[str]) -> int:
    if argv:
        落とす(f"引数は取らない。受け取ったのは: {' '.join(argv)}")
    print(取得する())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
