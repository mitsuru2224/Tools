import argparse
import io
import os
import re
import sys
from pypdf import PdfReader, PdfWriter

# 章の区切りと判定する正規表現パターン（ページの先頭付近に出現する見出しを対象）
CHAPTER_PATTERNS = [
    r"^\s*第\s*[0-9０-９一二三四五六七八九十百]+\s*[章部編節]",
    r"^\s*(?:Chapter|CHAPTER|Part|PART|Section|SECTION)\s*[0-9０-９IVXLCDM]+",
    r"^\s*[0-9０-９]{1,2}\s*[章部編]\b",
    r"^\s*(?:はじめに|まえがき|序章|プロローグ|終章|エピローグ|おわりに|あとがき|付録|索引|参考文献)\s*$",
]


def detect_chapter_starts_from_outlines(reader: PdfReader) -> dict[int, str]:
    """PDFのしおり（アウトライン/目次データ）から章の開始ページ（0始まり）と見出しを取得する"""
    chapters: dict[int, str] = {}
    try:
        outlines = reader.outline
        if not outlines:
            return chapters

        def _parse_outline(items, depth=0):
            for item in items:
                if isinstance(item, list):
                    # トップレベル(depth=0)および第2階層(depth=1)までを章の区切り候補とする
                    if depth < 1:
                        _parse_outline(item, depth + 1)
                else:
                    try:
                        page_idx = reader.get_destination_page_number(item)
                        title = getattr(item, "title", str(item)).strip()
                        if page_idx is not None and page_idx not in chapters:
                            chapters[page_idx] = title
                    except Exception:
                        pass

        _parse_outline(outlines)
    except Exception:
        pass
    return chapters


def detect_chapter_starts_from_text(reader: PdfReader) -> dict[int, str]:
    """各ページのテキスト先頭部分から章の開始ページ（0始まり）と見出しを検出する"""
    chapters: dict[int, str] = {}
    compiled_patterns = [re.compile(p) for p in CHAPTER_PATTERNS]

    for idx, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception:
            continue

        # ページの先頭8行以内にあるテキストを対象にチェック（ヘッダーやページ番号を考慮）
        lines = [line.strip() for line in text.splitlines() if line.strip()][:8]
        for line in lines:
            if len(line) > 50:  # 長すぎる行は通常の本文とみなしてスキップ
                continue
            for pat in compiled_patterns:
                if pat.search(line):
                    chapters[idx] = line
                    break
            if idx in chapters:
                break

    return chapters


def get_chapter_boundaries(reader: PdfReader) -> dict[int, str]:
    """PDF内の章の区切りページ（0始まり）を検出する（しおり優先＋本文テキスト解析）"""
    print("PDFの目次（しおり）と本文テキストから章の区切りを解析しています...")
    chapters = detect_chapter_starts_from_outlines(reader)
    if chapters:
        print(f"  -> PDFのしおりデータから {len(chapters)} 箇所の区切りを検出しました。")

    text_chapters = detect_chapter_starts_from_text(reader)
    if text_chapters:
        print(f"  -> 本文テキストから {len(text_chapters)} 箇所の章見出しを検出しました。")

    # マージ（しおりのタイトルを優先）
    merged = {**text_chapters, **chapters}
    merged[0] = merged.get(0, "先頭ページ")
    return dict(sorted(merged.items()))


def get_writer_size_bytes(writer: PdfWriter) -> int:
    """現在のPdfWriterオブジェクトを書き出した際のバイトサイズを計測する"""
    buf = io.BytesIO()
    writer.write(buf)
    return buf.tell()


def split_pdf_auto_chapter(
    reader: PdfReader,
    base_name: str,
    output_dir: str,
    target_pages: int = 100,
    max_mb: float = 30.0,
    window: int = 25,
):
    """
    章の区切り・目安ページ数（デフォルト100P前後）・最大ファイルサイズ（デフォルト30MB）に
    基づいて自動的にPDFを分割する
    """
    total_pages = len(reader.pages)
    max_bytes = int(max_mb * 1024 * 1024)
    chapters = get_chapter_boundaries(reader)
    chapter_pages = sorted(chapters.keys())

    os.makedirs(output_dir, exist_ok=True)
    print(
        f"\n[自動分割設定] 目安ページ数: {target_pages}P前後 (±{window}P) / 上限サイズ: {max_mb}MB"
    )
    print("------------------------------------------")

    current_start = 0
    part_num = 1

    while current_start < total_pages:
        remaining_pages = total_pages - current_start

        # 1. まずページ数と章の区切りから「目標とする終了ページ (proposed_end)」を決定する
        if remaining_pages <= target_pages + window:
            # 残りページ数が目安範囲内なら最後まで1つにまとめる候補とする
            proposed_end = total_pages
            split_reason = "最終ページ"
        else:
            ideal_end = current_start + target_pages
            min_end = max(current_start + 1, current_start + target_pages - window)
            max_end = min(total_pages, current_start + target_pages + window)

            # 目安範囲 (例えば 75〜125ページ目) の中にある章の開始ページを探す
            candidates = [p for p in chapter_pages if min_end <= p <= max_end]
            if candidates:
                # 目標ページ数(100P)に最も近い章の区切りを選択
                proposed_end = min(candidates, key=lambda p: abs(p - ideal_end))
                ch_title = chapters.get(proposed_end, "")
                split_reason = f"章区切り（次章: {ch_title}）"
            else:
                # 範囲内に章区切りがない場合は、少し後ろ(最大+50P)に章区切りがあるか探し、なければ100Pで区切る
                extended_candidates = [
                    p for p in chapter_pages if max_end < p <= min(total_pages, ideal_end + window * 2)
                ]
                if extended_candidates:
                    proposed_end = extended_candidates[0]
                    ch_title = chapters.get(proposed_end, "")
                    split_reason = f"章区切り（次章: {ch_title}）"
                else:
                    proposed_end = min(total_pages, ideal_end)
                    split_reason = f"目安ページ数（{target_pages}P）到達"

        # 2. ページを追加しながら 30MB を超えないかチェックする
        writer = PdfWriter()
        actual_end = current_start
        size_limit_hit = False

        # 高速化のため、まず proposed_end まで一気に追加してサイズを確認
        for p in range(current_start, proposed_end):
            writer.add_page(reader.pages[p])

        total_chunk_size = get_writer_size_bytes(writer)

        if total_chunk_size <= max_bytes:
            # 30MB以下に収まっている場合はそのまま確定
            actual_end = proposed_end
            final_size = total_chunk_size
        else:
            # 30MBを超えた場合は、1ページずつ（または段階的に）追加して30MB直前のページを探す
            size_limit_hit = True
            writer = PdfWriter()
            final_size = 0

            for p in range(current_start, proposed_end):
                test_writer = PdfWriter()
                for added_p in range(current_start, p + 1):
                    test_writer.add_page(reader.pages[added_p])
                sz = get_writer_size_bytes(test_writer)

                if sz > max_bytes:
                    if p == current_start:
                        # 1ページだけで30MBを超える場合はやむを得ずその1ページを出力する
                        writer = test_writer
                        actual_end = p + 1
                        final_size = sz
                        split_reason = f"⚠️ 1ページ単独で{max_mb}MB超過"
                    else:
                        # 直前のページ (p) の手前に「章の区切り」が近くにあれば、そこで区切るとなお良い
                        near_chapters = [
                            cp for cp in chapter_pages if max(current_start + 1, p - 15) <= cp <= p
                        ]
                        if near_chapters:
                            best_cp = near_chapters[-1]
                            writer = PdfWriter()
                            for added_p in range(current_start, best_cp):
                                writer.add_page(reader.pages[added_p])
                            actual_end = best_cp
                            final_size = get_writer_size_bytes(writer)
                            ch_title = chapters.get(best_cp, "")
                            split_reason = f"容量上限({max_mb}MB)手前の章区切り（次章: {ch_title}）"
                        else:
                            split_reason = f"容量上限({max_mb}MB)到達により切り替え"
                    break
                else:
                    writer = test_writer
                    actual_end = p + 1
                    final_size = sz

        # ファイル書き出し
        output_filename = f"{base_name}_part{part_num}_p{current_start + 1}-{actual_end}.pdf"
        output_path = os.path.join(output_dir, output_filename)
        with open(output_path, "wb") as f:
            writer.write(f)

        size_mb = final_size / (1024 * 1024)
        page_count = actual_end - current_start
        print(
            f"  [Part {part_num}] {output_filename}\n"
            f"     範囲: {current_start + 1}〜{actual_end}ページ ({page_count}P) | "
            f"サイズ: {size_mb:.2f} MB | 区切り理由: {split_reason}"
        )

        current_start = actual_end
        part_num += 1

    print("------------------------------------------")
    print(f"すべての分割が完了しました！（出力先: {os.path.abspath(output_dir)}）")


def prompt_file_path() -> str:
    """対象PDFファイルのパスを対話形式で取得する"""
    while True:
        path = input("分割したいPDFファイルのパスを入力してください: ").strip()
        path = path.strip('"').strip("'")
        if not path:
            continue
        if os.path.exists(path) and os.path.isfile(path):
            return path
        print(f"  [エラー] ファイルが見つかりません: {path}\n")


def prompt_mode() -> str:
    """分割モードを対話形式で選択する"""
    print("\n【分割モードの選択】")
    print("  1: 自動分割（章の区切り・約100ページ前後・最大30MBで自動切り替え）")
    print("  2: 手動分割（分割数と各ファイルのページ範囲を自分で指定する）")
    while True:
        choice = input("モードを選択してください [1 または 2 / Enterで 1]: ").strip()
        choice = choice.translate(str.maketrans("１２", "12"))
        if choice in ("", "1"):
            return "auto"
        if choice == "2":
            return "manual"
        print("  [エラー] 1 または 2 を入力してください。")


def prompt_num_splits() -> int:
    """分割数を対話形式で取得する"""
    while True:
        val = input("\n何個のファイルに分割しますか？（分割数を入力）: ").strip()
        val = val.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        if val.isdigit() and int(val) >= 1:
            return int(val)
        print("  [エラー] 1以上の整数を入力してください。")


def prompt_page_range(
    file_idx: int, total_pages: int, default_start: int | None = None
) -> tuple[int, int]:
    """指定されたファイル番号の開始・終了ページ（1始まり）を対話形式で取得する"""
    print(f"\n--- {file_idx}ファイル目の設定 (全{total_pages}ページ) ---")

    while True:
        hint = (
            f" [例: 1-5 または 開始ページのみ / Enterで {default_start}〜]"
            if default_start and default_start <= total_pages
            else " [例: 1-5 または 開始ページを入力]"
        )
        raw = input(f"{file_idx}ファイル目は何ページから何ページにしますか？{hint}: ").strip()
        raw = raw.translate(str.maketrans("０１２３４５６７８９ー〜～", "0123456789---"))

        match = re.match(r"^(\d+)\s*[-~,\s]\s*(\d+)$", raw)
        if match:
            start_page = int(match.group(1))
            end_page = int(match.group(2))
        else:
            if raw == "" and default_start and default_start <= total_pages:
                start_page = default_start
                print(f"  開始ページ: {start_page}")
            elif raw.isdigit():
                start_page = int(raw)
            else:
                print("  [エラー] ページ番号（数字）または「1-5」の形式で入力してください。")
                continue

            if not (1 <= start_page <= total_pages):
                print(f"  [エラー] 開始ページは 1 〜 {total_pages} の間で指定してください。")
                continue

            end_raw = input(
                f"  終了ページを入力してください ({start_page}〜{total_pages}) [Enterで{start_page}ページのみ]: "
            ).strip()
            end_raw = end_raw.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            if end_raw == "":
                end_page = start_page
            elif end_raw.isdigit():
                end_page = int(end_raw)
            else:
                print("  [エラー] 終了ページには数字を入力してください。")
                continue

        if not (1 <= start_page <= total_pages):
            print(f"  [エラー] 開始ページは 1 〜 {total_pages} の範囲で指定してください。")
            continue
        if not (1 <= end_page <= total_pages):
            print(f"  [エラー] 終了ページは 1 〜 {total_pages} の範囲で指定してください。")
            continue
        if start_page > end_page:
            print(
                f"  [エラー] 終了ページ({end_page})が開始ページ({start_page})より小さくなっています。"
            )
            continue

        print(
            f"  => {file_idx}ファイル目: {start_page}ページ 〜 {end_page}ページ (計{end_page - start_page + 1}ページ)"
        )
        return start_page, end_page


def parse_range_str(range_str: str, total_pages: int) -> tuple[int, int]:
    """コマンドライン引数のページ範囲文字列（例: '1-5' や '3'）を解析する"""
    s = range_str.strip().translate(str.maketrans("０１２３４５６７８９ー〜～", "0123456789---"))
    match = re.match(r"^(\d+)(?:-(\d+))?$", s)
    if not match:
        raise ValueError(f"ページ範囲の形式が正しくありません: '{range_str}' (例: 1-5 または 3)")
    start_p = int(match.group(1))
    end_p = int(match.group(2)) if match.group(2) else start_p

    if not (1 <= start_p <= total_pages) or not (1 <= end_p <= total_pages):
        raise ValueError(
            f"ページ範囲 '{range_str}' が総ページ数(1〜{total_pages})を超えています。"
        )
    if start_p > end_p:
        raise ValueError(f"開始ページが終了ページより大きくなっています: '{range_str}'")
    return start_p, end_p


def split_Origin_manual_with_size_limit(
    reader: PdfReader,
    base_name: str,
    output_dir: str,
    page_ranges: list[tuple[int, int]],
    max_mb: float = 30.0,
):
    """手動指定されたページ範囲で分割しつつ、万一30MBを超える場合は途中でファイルを切り替える"""
    os.makedirs(output_dir, exist_ok=True)
    max_bytes = int(max_mb * 1024 * 1024)
    print("\n------------------------------------------")
    print(f"分割処理を開始します... (上限サイズ: {max_mb}MB)")

    for idx, (start_p, end_p) in enumerate(page_ranges, start=1):
        sub_part = 1
        curr_p = start_p - 1  # 0-indexed
        target_end_idx = end_p  # 0-indexed exclusive

        while curr_p < target_end_idx:
            writer = PdfWriter()
            chunk_start = curr_p

            # まず指定範囲の最後まで一括追加して30MB以内か確認
            for p in range(curr_p, target_end_idx):
                writer.add_page(reader.pages[p])

            sz = get_writer_size_bytes(writer)
            if sz <= max_bytes and sub_part == 1:
                # 1ファイルで30MB以内に収まる場合
                output_filename = f"{base_name}_part{idx}_p{start_p}-{end_p}.pdf"
                output_path = os.path.join(output_dir, output_filename)
                with open(output_path, "wb") as f:
                    writer.write(f)
                print(
                    f"  [{idx}/{len(page_ranges)}] 保存完了: {output_path} "
                    f"({start_p}〜{end_p}ページ / {sz / (1024 * 1024):.2f} MB)"
                )
                break
            else:
                # 30MBを超える場合は1ページずつ確認して上限直前で切り替える
                writer = PdfWriter()
                final_sz = 0
                actual_end = curr_p

                for p in range(curr_p, target_end_idx):
                    test_writer = PdfWriter()
                    for added_p in range(chunk_start, p + 1):
                        test_writer.add_page(reader.pages[added_p])
                    test_sz = get_writer_size_bytes(test_writer)

                    if test_sz > max_bytes:
                        if p == chunk_start:
                            writer = test_writer
                            actual_end = p + 1
                            final_sz = test_sz
                        break
                    else:
                        writer = test_writer
                        actual_end = p + 1
                        final_sz = test_sz

                suffix = f"_{sub_part}" if not (chunk_start == start_p - 1 and actual_end == target_end_idx) else ""
                output_filename = (
                    f"{base_name}_part{idx}{suffix}_p{chunk_start + 1}-{actual_end}.pdf"
                )
                output_path = os.path.join(output_dir, output_filename)
                with open(output_path, "wb") as f:
                    writer.write(f)

                reason_note = f" ※{max_mb}MB上限により分割" if actual_end < target_end_idx else ""
                print(
                    f"  [{idx}/{len(page_ranges)}] 保存完了: {output_path} "
                    f"({chunk_start + 1}〜{actual_end}ページ / {final_sz / (1024 * 1024):.2f} MB){reason_note}"
                )
                curr_p = actual_end
                sub_part += 1

    print("------------------------------------------")
    print(f"すべての分割が完了しました！（出力先: {os.path.abspath(output_dir)}）")


def main():
    parser = argparse.ArgumentParser(
        description="PDFファイルを章の区切り（約100P・30MB上限）または手動のページ範囲で分割するツール",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "input",
        nargs="?",
        help="分割したいPDFファイルのパス（省略時は対話形式で入力）",
    )
    parser.add_argument(
        "-a",
        "--auto-chapter",
        action="store_true",
        help="章の区切り・目安ページ数（約100P）・30MB上限で自動分割するモード",
    )
    parser.add_argument(
        "--target-pages",
        type=int,
        default=100,
        help="自動分割時の1ファイルあたりの目安ページ数 (デフォルト: 100)",
    )
    parser.add_argument(
        "--max-mb",
        type=float,
        default=30.0,
        help="1ファイルあたりの最大容量MB。これを超える場合はその時点で別ファイルに切り替え (デフォルト: 30.0)",
    )
    parser.add_argument(
        "-n",
        "--num-splits",
        type=int,
        help="【手動モード】分割するファイル数",
    )
    parser.add_argument(
        "-r",
        "--ranges",
        nargs="+",
        help="【手動モード】各ファイルのページ範囲（例: -r 1-30 31-80）",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default="output",
        help="出力先フォルダのパス (デフォルト: ./output)",
    )

    args = parser.parse_args()

    print("==========================================")
    print("          PDF 分割ツール")
    print("==========================================")

    # 1. PDFファイルの読み込み
    input_path = args.input.strip('"').strip("'") if args.input else prompt_file_path()
    if not os.path.exists(input_path):
        print(f"エラー: ファイルが見つかりません -> {input_path}", file=sys.stderr)
        sys.exit(1)

    try:
        reader = PdfReader(input_path)
    except Exception as e:
        print(f"エラー: PDFファイルの読み込みに失敗しました -> {e}", file=sys.stderr)
        sys.exit(1)

    total_pages = len(reader.pages)
    file_size_mb = os.path.getsize(input_path) / (1024 * 1024)
    base_name = os.path.splitext(os.path.basename(input_path))[0]
    print(f"\n対象ファイル: {input_path}")
    print(f"総ページ数  : {total_pages} ページ (元ファイルサイズ: {file_size_mb:.2f} MB)")

    # 2. モードの判定（引数指定がなければ対話メニューを表示）
    if args.auto_chapter:
        mode = "auto"
    elif args.num_splits is not None or args.ranges is not None:
        mode = "manual"
    else:
        mode = prompt_mode()

    # 3A. 自動分割モード（章区切り＋100ページ前後＋30MB上限）
    if mode == "auto":
        split_pdf_auto_chapter(
            reader=reader,
            base_name=base_name,
            output_dir=args.output_dir,
            target_pages=args.target_pages,
            max_mb=args.max_mb,
        )
        return

    # 3B. 手動分割モード（分割数と各ページ範囲を指定＋30MB上限チェック）
    if args.num_splits is not None:
        if args.num_splits < 1:
            print("エラー: 分割数は1以上を指定してください。", file=sys.stderr)
            sys.exit(1)
        num_splits = args.num_splits
        print(f"分割数      : {num_splits} ファイル")
    elif args.ranges:
        num_splits = len(args.ranges)
        print(f"分割数      : {num_splits} ファイル")
    else:
        num_splits = prompt_num_splits()

    page_ranges: list[tuple[int, int]] = []
    if args.ranges:
        if len(args.ranges) != num_splits:
            print(
                f"エラー: 分割数({num_splits})と指定されたページ範囲の数({len(args.ranges)})が一致しません。",
                file=sys.stderr,
            )
            sys.exit(1)
        try:
            for r_str in args.ranges:
                page_ranges.append(parse_range_str(r_str, total_pages))
        except ValueError as e:
            print(f"エラー: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        next_default = 1
        for i in range(1, num_splits + 1):
            start_p, end_p = prompt_page_range(i, total_pages, default_start=next_default)
            page_ranges.append((start_p, end_p))
            next_default = end_p + 1

    split_Origin_manual_with_size_limit(
        reader=reader,
        base_name=base_name,
        output_dir=args.output_dir,
        page_ranges=page_ranges,
        max_mb=args.max_mb,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n処理を中断しました。")
        sys.exit(0)
