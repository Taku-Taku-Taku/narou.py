"""なろう→Kindle縦書きEPUB変換ツール"""

import argparse
import math
import re
import sys
from datetime import datetime

import requests
from tqdm import tqdm

from scraper import (
    DOWNLOAD_INTERVAL,
    DOWNLOAD_WAIT_STEPS,
    STEPS_WAIT_TIME,
    NarouScraper,
)
from parser import RubyParser
from epub_generator import EpubGenerator
from cache import CacheManager

SEND_TO_KINDLE_URL = "https://www.amazon.co.jp/sendtokindle/"

IMG_PATTERN = re.compile(r'<img[^>]+src="([^"]+)"')

# ncode単体、または作品・各話のURL (https://ncode.syosetu.com/n1234ab/ など)
NCODE_PATTERN = re.compile(r"(?:^|/)(n\d{4}[a-z]+)(?:/|$)", re.IGNORECASE)
# 各話のURL (https://ncode.syosetu.com/n1234ab/276/) の話数部分
EPISODE_PATTERN = re.compile(r"/n\d{4}[a-z]+/(\d+)/?(?:[?#]|$)", re.IGNORECASE)


def extract_ncode(text: str) -> str | None:
    """ncodeまたは作品URLからncodeを取り出す（小文字に正規化）"""
    m = NCODE_PATTERN.search(text.strip())
    return m.group(1).lower() if m else None


def extract_episode(text: str) -> int | None:
    """各話のURLから話数を取り出す（作品URLやncode単体ならNone）"""
    m = EPISODE_PATTERN.search(text.strip())
    return int(m.group(1)) if m else None


def estimate_remaining(
    remaining_eps: int,
    done_eps: int,
    done_ep_requests: int,
    requests: int,
    download_time: float,
    download_counter: int,
) -> float:
    """待ち時間の規則から本文取得の残り時間（秒）を見積もる

    N件ごとの長い待ちは発生回数が規則で決まるため、平均に混ぜず別に足す
    （tqdm標準の見積もりは長い待ちのたびに大きく跳ねる）

    remaining_eps: 残りの取得が必要な話数
    done_eps / done_ep_requests: 取得した話数と、その話で行ったリクエスト数（挿絵を含む）
    requests / download_time: 全リクエスト数と、その所要秒数（長い待ちを除く）
    download_counter: 長い待ちの周期上の現在位置（NarouScraper.download_counter）
    """
    # 1話あたりのリクエスト数（本文 + 挿絵）。実績がなければ本文のみと仮定
    reqs_per_ep = done_ep_requests / done_eps if done_eps and done_ep_requests else 1.0
    remaining_reqs = math.ceil(remaining_eps * reqs_per_ep)
    if remaining_reqs == 0:
        return 0.0

    # 長い待ちを除いた1リクエストあたりの実測時間（通信時間を含む）
    per_req = download_time / requests if requests else DOWNLOAD_INTERVAL

    # 長い待ちは、カウンタが N の倍数（0を除く）のときのリクエスト直前に入る
    long_waits = 0
    if DOWNLOAD_WAIT_STEPS > 0:
        first = max(download_counter, 1)
        last = download_counter + remaining_reqs - 1
        long_waits = last // DOWNLOAD_WAIT_STEPS - (first - 1) // DOWNLOAD_WAIT_STEPS
    long_wait = max(STEPS_WAIT_TIME, DOWNLOAD_INTERVAL)

    return remaining_reqs * per_req + long_waits * long_wait


def parse_args():
    p = argparse.ArgumentParser(
        description="小説家になろうの作品をKindle向け縦書きEPUBに変換"
    )
    p.add_argument(
        "ncode",
        nargs="?",
        help="作品のNコードまたはURL (例: n1234ab, https://ncode.syosetu.com/n1234ab/)。"
        "各話のURLを指定するとその話から最終話までを変換",
    )
    p.add_argument("--start", type=int, default=None, help="開始話数")
    p.add_argument("--end", type=int, default=None, help="終了話数")
    p.add_argument(
        "--refresh",
        action="store_true",
        help="キャッシュを使わずに取り直す（改稿を反映したいとき）。"
        "--start/--end を指定するとその範囲だけ取り直す",
    )
    # 旧オプション（--refresh に統合）。しばらくは案内を出して --refresh として動かす
    p.add_argument("--no-cache", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--output", "-o", default="output", help="出力ディレクトリ")
    p.add_argument(
        "--clear-cache",
        action="store_true",
        help="全作品のキャッシュを削除（変換はしない）",
    )
    p.add_argument(
        "--image-size",
        choices=["small", "medium", "large"],
        default=None,
        help="画像の最大解像度 (small:6型, medium:7型, large:10型)。未指定時はリサイズなし",
    )
    return p.parse_args()


def main():
    args = parse_args()

    ncode = None
    if args.ncode:
        ncode = extract_ncode(args.ncode)
        if ncode is None:
            print(
                f"エラー: ncodeまたは作品URLとして認識できません: {args.ncode}",
                file=sys.stderr,
            )
            sys.exit(1)
        # 各話のURLなら、その話を開始話数にする（--start の指定が優先）
        if args.start is None:
            args.start = extract_episode(args.ncode)

    # 全キャッシュの削除
    if args.clear_cache and not ncode:
        CacheManager().clear()
        print("全キャッシュを削除しました")
        return

    if not ncode:
        print("エラー: ncodeを指定してください", file=sys.stderr)
        sys.exit(1)

    # 旧オプションは --refresh として扱う
    for old_usage, used in (
        ("--no-cache", args.no_cache),
        ("ncodeを付けた --clear-cache", args.clear_cache),
    ):
        if used:
            print(
                f"注意: {old_usage} は --refresh に変わりました。今回は --refresh として実行します",
                file=sys.stderr,
            )
            args.refresh = True

    cache = CacheManager()
    scraper = NarouScraper(cache=cache)
    parser = RubyParser()
    image_presets = {
        "small":  (1072, 1448),  # 6型 (Kindle等)
        "medium": (1236, 1648),  # 7型 (Kindle Paperwhite等)
        "large":  (1860, 2480),  # 10型 (Kindle Scribe等)
    }
    img_w, img_h = image_presets.get(args.image_size, (None, None))
    generator = EpubGenerator(
        output_dir=args.output,
        image_max_width=img_w,
        image_max_height=img_h,
    )

    # 目次に載せる取得日時
    fetched_at = datetime.now()

    # 1. メタデータ取得
    print(f"メタデータ取得中: {ncode}")
    metadata = scraper.fetch_metadata(ncode)
    if not metadata:
        print(f"エラー: 作品 {ncode} が見つかりません", file=sys.stderr)
        sys.exit(1)
    print(f"  タイトル: {metadata['title']}")
    print(f"  著者: {metadata['writer']}")
    print(f"  総話数: {metadata['general_all_no']}")

    # 2. 目次・章構造取得
    print("目次取得中...")
    toc = scraper.fetch_toc(
        ncode, total_episodes=metadata["general_all_no"], refresh=args.refresh
    )

    # 3. 話数範囲フィルタ
    episodes = toc["episodes"]
    if args.start is not None:
        episodes = [e for e in episodes if e["number"] >= args.start]
    if args.end is not None:
        episodes = [e for e in episodes if e["number"] <= args.end]
    if episodes:
        print(f"  対象話数: {len(episodes)}話 (第{episodes[0]['number']}話〜第{episodes[-1]['number']}話)")
    else:
        print("  対象話数なし")
        return

    # 4. 本文取得 + ルビ変換 + 画像ダウンロード
    # 残り時間はtqdm標準ではなく estimate_remaining の見積もりを表示する
    # キャッシュから読む話は通信しないため、見積もりは取得が必要な話だけで行う
    # （--refresh なら対象の話はすべて取り直す）
    to_fetch = {
        ep["number"]
        for ep in episodes
        if args.refresh or not scraper.is_episode_cached(ncode, ep["number"])
    }
    print(f"  キャッシュ済み: {len(episodes) - len(to_fetch)}話 / 取得: {len(to_fetch)}話")
    start_requests = scraper.request_count
    start_download_time = scraper.download_time
    fetched_eps = 0  # 取得した話の数
    fetched_ep_requests = 0  # その話で行ったリクエスト数

    def eta_text() -> str:
        eta = estimate_remaining(
            remaining_eps=len(to_fetch) - fetched_eps,
            done_eps=fetched_eps,
            done_ep_requests=fetched_ep_requests,
            requests=scraper.request_count - start_requests,
            download_time=scraper.download_time - start_download_time,
            download_counter=scraper.download_counter,
        )
        return f"残り約{tqdm.format_interval(eta)}"

    progress = tqdm(
        episodes,
        desc="本文取得中",
        unit="話",
        bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}{postfix}]",
        postfix=eta_text(),
    )
    for ep in progress:
        ep_requests = scraper.request_count
        body_html = scraper.fetch_episode(ncode, ep["number"], refresh=args.refresh)
        ep["body"] = parser.convert(body_html)
        # 挿絵を検出・ダウンロード
        ep["images"] = []
        # 同じ画像が複数回出てきても1回だけ取得する
        for src in dict.fromkeys(IMG_PATTERN.findall(ep["body"])):
            if src.startswith("//"):
                # プロトコル相対URL → https に補完
                url = "https:" + src
            elif src.startswith("http"):
                url = src
            else:
                continue
            try:
                data = scraper.fetch_image(ncode, url, refresh=args.refresh)
            except requests.RequestException as e:
                # 削除済み画像などは挿絵を外して続行
                tqdm.write(f"  警告: 第{ep['number']}話の挿絵を取得できませんでした: {url} ({e})")
                ep["body"] = re.sub(
                    rf'<img[^>]+src="{re.escape(src)}"[^>]*>', "", ep["body"]
                )
                continue
            ep["images"].append({"src": src, "data": data})
        if ep["number"] in to_fetch:
            fetched_eps += 1
            fetched_ep_requests += scraper.request_count - ep_requests
        progress.set_postfix_str(eta_text(), refresh=False)

    # 5. 章分割 + EPUB生成
    volumes = generator.split_into_volumes(toc["chapters"], episodes)
    for vol in tqdm(volumes, desc="EPUB生成中", unit="巻"):
        path = generator.generate(metadata, vol, fetched_at)
        tqdm.write(f"  生成: {path}")

    print("完了")
    print(f"Send to Kindle で送る: {SEND_TO_KINDLE_URL}")


if __name__ == "__main__":
    main()
