#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Web書籍・リーダー画面の自動キャプチャ＆単一PDF生成スクリプト（Windows環境向け・OSウィンドウ直接検出方式）

主要機能:
1. 実行開始時に tkinter.filedialog で出力先フォルダを選択（キャンセル時は手動入力/カレントフォルダ）
2. ターミナル対話で以下を設定:
   - 出力PDF名、一時画像フォルダ
   - ページ送り方式（A: UIボタン / B: 右矢印キー / C: 特定エリアクリック / D: Enter / E: Ctrl+右矢印キー [デフォルト]）
   - 切り替わりの変化の最大待ち時間（デフォルト: 10秒）
   - 出力するページ（PDF）にページ番号を印字・付与するか（位置・開始番号指定対応）
   - 一時画像削除有無（デフォルト: 削除）
3. Windows API (ctypes) で現在起動中のブラウザウィンドウを直接列挙し、番号選択で対象ウィンドウを最前面化
4. 画面上に半透明オーバーレイを表示し、マウスドラッグで範囲指定（または前回実行の枠を画面表示して確認）
   - 赤枠: スクリーンショット範囲（兼 変更点の確認範囲。2回の枠指定は不要）
   - 青枠（パターンA / パターンC選択時のみ）: 次ページボタンまたはページ送りクリックエリア
5. 範囲選択（または前回枠の確認）完了後に実行確認（開始 / 範囲の選び直し / 中止）を実施
6. 初回のみ対象ブラウザウィンドウ（タブ）をアクティブ化して自動ページめくり＆キャプチャを実行
7. 描画完了判定＆最終ページ自動検知、img2pdf による無劣化PDF結合および一時画像のクリーンアップ
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import io
import os
import re
import sys
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog
from typing import Any, Dict, List, Optional, Tuple

try:
    import img2pdf
except ImportError:
    print("[エラー] 'img2pdf' がインストールされていません。以下のコマンドを実行してください:")
    print("    pip install img2pdf Pillow")
    sys.exit(1)

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageGrab, ImageOps
except ImportError:
    print("[エラー] 'Pillow' がインストールされていません。以下のコマンドを実行してください:")
    print("    pip install img2pdf Pillow")
    sys.exit(1)


# ==============================================================================
# Windows 高DPIスケーリング対応（125%/150%環境でも正確な実ピクセル座標で取得する）
# ==============================================================================
def enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        # Per-Monitor DPI Aware V2 (DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4)
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


enable_windows_dpi_awareness()


# ==============================================================================
# 定数定義
# ==============================================================================
DEFAULT_PDF_FILENAME = "complete_book.pdf"
DEFAULT_TEMP_DIRNAME = "temp_pages"
DEFAULT_TIMEOUT_SEC = 10.0
POLL_INTERVAL_SEC = 0.15
DEFAULT_STABILIZE_WAIT_SEC = 2.0
STABILITY_POLL_SEC = 0.20
POST_TURN_INITIAL_DELAY_SEC = 0.25
TAB_SWITCH_WAIT_SEC = 3.0
DEFAULT_PAGE_LOAD_WAIT_SEC = 5.0
MAX_CONSECUTIVE_NO_CHANGE_ATTEMPTS = 3

# ブラウザとみなすプロセス名一覧（小文字）
BROWSER_PROCESS_NAMES = {
    "chrome.exe",
    "msedge.exe",
    "brave.exe",
    "firefox.exe",
    "vivaldi.exe",
    "opera.exe",
    "arc.exe",
    "island.exe",
    "whale.exe",
}

# Windows API 定数
SW_RESTORE = 9
SW_SHOW = 5
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_RIGHT = 0x27
VK_L = 0x4C
VK_T = 0x54
VK_V = 0x56
VK_W = 0x57
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


class UserCancelRequested(Exception):
    """処理途中にユーザーが Esc キーまたは緊急停止操作を行った際に送出される例外"""


# ==============================================================================
# Windows API (ctypes) ウィンドウ列挙・確実なアクティブ化・キー/マウス操作
# ==============================================================================
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# 64bit Windows 環境でクリップボード API のポインタ切り詰めを防ぐため型定義を明示
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL


def reset_cancel_key_state() -> None:
    """ループ開始前に Esc キーの押下履歴バッファをクリアする。"""
    try:
        user32.GetAsyncKeyState(VK_ESCAPE)
    except Exception:
        pass


def check_cancel_requested() -> None:
    """
    ブラウザが最前面にある状態でも処理途中で即座に中断できるよう、以下を監視する:
      1. キーボードの Esc キー押下（グローバル検知）
      2. マウスカーソルを画面の左上隅 (x<=2, y<=2) へ移動（フェイルセーフ緊急停止）
    検知した場合は UserCancelRequested 例外を送出する。
    """
    try:
        if user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000:
            raise UserCancelRequested("Escキーによる中断が要求されました")
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            if pt.x <= 2 and pt.y <= 2:
                raise UserCancelRequested("マウスカーソル左上隅移動（緊急停止）が検知されました")
    except UserCancelRequested:
        raise
    except Exception:
        pass


def sleep_interruptible(seconds: float, step: float = 0.05) -> None:
    """指定秒数の待機中もこまめにキャンセル操作（Escキー等）を監視する。"""
    end_time = time.perf_counter() + seconds
    while True:
        check_cancel_requested()
        remaining = end_time - time.perf_counter()
        if remaining <= 0:
            break
        time.sleep(min(step, remaining))


def prompt_mid_process_cancel_dialog(
    captured_count: int,
    tab_idx: int = 1,
    total_tabs: int = 1,
) -> str:
    """
    処理途中でキャンセル（一時停止）された際、ブラウザ画面の最前面に確認ダイアログを表示し、
    ユーザーの希望する処理を選択させる:
      - 'save_pdf'         : ここまでキャプチャしたページでPDFを作成して終了
      - 'save_pdf_next'    : このタブのPDFを作成して次のタブへ進む
      - 'save_pdf_stop_all': このタブのPDFを作成して全タブの処理を終了する
      - 'abort_clean'      : PDFを作成せず完全にキャンセル（一時画像も削除）
      - 'abort_keep'       : PDFを作成せずキャンセル（一時画像は残す）
      - 'resume'           : キャプチャを再開（続行）する
    """
    reset_cancel_key_state()
    has_next_tab = total_tabs > 1 and tab_idx < total_tabs
    choice_holder = {"action": "save_pdf_stop_all" if total_tabs > 1 else "save_pdf"}

    try:
        root = tk.Tk()
        root.title("処理の一時停止 / キャンセル確認")
        root.attributes("-topmost", True)
        root.resizable(False, False)
        root.configure(bg="#f5f5f5")

        w = 520
        h = 320 if has_next_tab else 270
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        root.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")

        tab_prefix = f"【タブ {tab_idx}/{total_tabs}】" if total_tabs > 1 else ""
        lbl = tk.Label(
            root,
            text=(
                f"{tab_prefix}自動キャプチャを一時停止しました（現在 {captured_count} ページ取得済み）。\n"
                "今後の処理を選択してください："
            ),
            font=("Meiryo UI", 10, "bold"),
            bg="#f5f5f5",
            justify="left",
            pady=12,
        )
        lbl.pack(fill="x", padx=20)

        def select_action(act: str) -> None:
            choice_holder["action"] = act
            root.destroy()

        btn_style = {"font": ("Meiryo UI", 10), "pady": 5, "cursor": "hand2"}

        if has_next_tab:
            tk.Button(
                root,
                text=f"1. このタブを {captured_count} ページでPDF化して【次のタブへ進む】",
                bg="#0066cc",
                fg="white",
                command=lambda: select_action("save_pdf_next"),
                **btn_style,
            ).pack(fill="x", padx=25, pady=4)

            tk.Button(
                root,
                text=f"2. このタブを {captured_count} ページでPDF化して【全処理を終了】",
                bg="#004c99",
                fg="white",
                command=lambda: select_action("save_pdf_stop_all"),
                **btn_style,
            ).pack(fill="x", padx=25, pady=4)
        else:
            tk.Button(
                root,
                text=f"1. ここまでの {captured_count} ページでPDFを作成して終了",
                bg="#0066cc",
                fg="white",
                command=lambda: select_action("save_pdf"),
                **btn_style,
            ).pack(fill="x", padx=25, pady=4)

        tk.Button(
            root,
            text="PDFを作成せず完全キャンセル（一時画像も削除）",
            bg="#cc3333",
            fg="white",
            command=lambda: select_action("abort_clean"),
            **btn_style,
        ).pack(fill="x", padx=25, pady=4)

        tk.Button(
            root,
            text="PDFを作成せずキャンセル（一時画像は保持）",
            bg="#666666",
            fg="white",
            command=lambda: select_action("abort_keep"),
            **btn_style,
        ).pack(fill="x", padx=25, pady=4)

        tk.Button(
            root,
            text="自動キャプチャを再開（続行）する",
            bg="#228844",
            fg="white",
            command=lambda: select_action("resume"),
            **btn_style,
        ).pack(fill="x", padx=25, pady=4)

        root.protocol("WM_DELETE_WINDOW", lambda: select_action("save_pdf"))
        root.focus_force()
        root.mainloop()
        return choice_holder["action"]
    except Exception:
        print("\n" + "-" * 60)
        print(f" 【一時停止】現在 {captured_count} ページ取得済みです。")
        if has_next_tab:
            print(f"  [1] このタブを {captured_count} ページでPDF化して【次のタブへ進む】 [デフォルト]")
            print(f"  [2] このタブを {captured_count} ページでPDF化して【全処理を終了】")
            print("  [3] PDFを作成せず完全キャンセル（一時画像も削除）")
            print("  [4] PDFを作成せずキャンセル（一時画像は保持）")
            print("  [5] 自動キャプチャを再開（続行）する")
            ans = input("  選択 (1 / 2 / 3 / 4 / 5): ").strip()
            if ans == "2":
                return "save_pdf_stop_all"
            if ans == "3":
                return "abort_clean"
            if ans == "4":
                return "abort_keep"
            if ans == "5":
                return "resume"
            return "save_pdf_next"
        else:
            print(f"  [1] ここまでの {captured_count} ページでPDFを作成して終了 [デフォルト]")
            print("  [2] PDFを作成せず完全キャンセル（一時画像も削除）")
            print("  [3] PDFを作成せずキャンセル（一時画像は保持）")
            print("  [4] 自動キャプチャを再開（続行）する")
            ans = input("  選択 (1 / 2 / 3 / 4): ").strip()
            if ans == "2":
                return "abort_clean"
            if ans == "3":
                return "abort_keep"
            if ans == "4":
                return "resume"
            return "save_pdf"


def get_process_name_from_hwnd(hwnd: int) -> str:
    """ウィンドウハンドル (HWND) から実行ファイル名（例: chrome.exe）を取得する。"""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""

    h_process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h_process:
        return ""

    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(h_process, 0, buf, ctypes.byref(buf_len)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h_process)


def list_running_windows(browsers_only: bool = True) -> List[Dict[str, Any]]:
    """
    現在 Windows 上で開いている可視ウィンドウの一覧を取得する。
    browsers_only=True の場合は主要ブラウザ（Chrome / Edge / Brave / Firefox 等）のみを抽出する。
    """
    windows: List[Dict[str, Any]] = []
    current_pid = os.getpid()

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True

        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True

        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == current_pid:
            return True

        proc_name = get_process_name_from_hwnd(hwnd)
        proc_lower = proc_name.lower()

        if browsers_only and proc_lower not in BROWSER_PROCESS_NAMES:
            return True

        windows.append(
            {
                "hwnd": hwnd,
                "title": title,
                "process": proc_name or "unknown",
            }
        )
        return True

    user32.EnumWindows(WNDENUMPROC(enum_callback), 0)
    return windows


def activate_browser_window(hwnd: int, wait_after_sec: float = 0.25) -> None:
    """
    指定した HWND のブラウザウィンドウ（選択中タブ）を確実に最前面・アクティブ状態にする。
    ターミナルでの入力直後でも確実に前面化されるよう、AttachThreadInput と
    SetWindowPos (TOPMOST -> NOTOPMOST) を組み合わせてフォーカスを移す。
    """
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.15)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)

        fg_hwnd = user32.GetForegroundWindow()
        if fg_hwnd == hwnd:
            return

        fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None)
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        current_thread = kernel32.GetCurrentThreadId()

        attached_fg = False
        attached_target = False
        if fg_thread and fg_thread != current_thread:
            attached_fg = bool(user32.AttachThreadInput(current_thread, fg_thread, True))
        if target_thread and target_thread != current_thread:
            attached_target = bool(user32.AttachThreadInput(current_thread, target_thread, True))

        try:
            # 一時的に最前面属性を付与して他のウィンドウ（ターミナル等）より確実に上へ出す
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)

            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
            user32.SetFocus(hwnd)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        finally:
            if attached_target:
                user32.AttachThreadInput(current_thread, target_thread, False)
            if attached_fg:
                user32.AttachThreadInput(current_thread, fg_thread, False)

        if wait_after_sec > 0:
            time.sleep(wait_after_sec)
    except Exception as exc:
        print(f"  [警告] ウィンドウの前面化中に軽微なエラーが発生しました: {exc}")


def move_cursor_outside_rect(capture_rect: Dict[str, int], avoid_tab_bar: bool = False) -> None:
    """
    マウスカーソルがキャプチャ範囲（赤枠）内（または avoid_tab_bar=True 時は上部タブバー領域）にある場合、
    ホバーUI・タブプレビュー表示やカーソル写り込みを防ぐため赤枠の外へ退避させる。
    """
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    in_capture_rect = (
        capture_rect["x"] - 10 <= pt.x <= capture_rect["x"] + capture_rect["width"] + 10
        and capture_rect["y"] - 10 <= pt.y <= capture_rect["y"] + capture_rect["height"] + 10
    )
    in_tab_bar = avoid_tab_bar and pt.y < 100
    if in_capture_rect or in_tab_bar:
        if capture_rect["x"] > 40:
            safe_x = max(10, capture_rect["x"] - 30)
            safe_y = max(140, capture_rect["y"] + 40)
        else:
            safe_x = 10
            safe_y = max(140, capture_rect["y"] - 20) if capture_rect["y"] > 160 else 140
        user32.SetCursorPos(int(safe_x), int(safe_y))


def send_right_arrow_key() -> None:
    """右矢印キー (ArrowRight) を送信する（ウィンドウのアクティブ化は初回のみ）。"""
    user32.keybd_event(VK_RIGHT, 0, 0, 0)
    time.sleep(0.03)
    user32.keybd_event(VK_RIGHT, 0, KEYEVENTF_KEYUP, 0)


def send_enter_key() -> None:
    """エンターキー (Enter / Return) を送信する（ウィンドウのアクティブ化は初回のみ）。"""
    user32.keybd_event(0x0D, 0, 0, 0)  # VK_RETURN = 0x0D
    time.sleep(0.03)
    user32.keybd_event(0x0D, 0, KEYEVENTF_KEYUP, 0)


def send_ctrl_right_arrow_key() -> None:
    """Ctrl + 右矢印キー (Ctrl + ArrowRight) を送信する（ウィンドウのアクティブ化は初回のみ）。"""
    vk_control = 0x11
    keyeventf_extendedkey = 0x0001
    scan_ctrl = user32.MapVirtualKeyW(vk_control, 0)
    scan_right = user32.MapVirtualKeyW(VK_RIGHT, 0)

    user32.keybd_event(vk_control, scan_ctrl, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(VK_RIGHT, scan_right, keyeventf_extendedkey, 0)
    time.sleep(0.03)
    user32.keybd_event(VK_RIGHT, scan_right, keyeventf_extendedkey | KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    user32.keybd_event(vk_control, scan_ctrl, KEYEVENTF_KEYUP, 0)


def click_screen_position(
    x: int,
    y: int,
    capture_rect: Optional[Dict[str, int]] = None,
    restore_cursor: bool = True,
) -> None:
    """
    指定スクリーン座標 (x, y) を左クリックし、必要に応じてクリック後にカーソルをキャプチャ範囲外へ退避させる。
    """
    prev_pos = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(prev_pos))

    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.04)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.03)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.04)

    if restore_cursor:
        user32.SetCursorPos(prev_pos.x, prev_pos.y)
    if capture_rect is not None:
        move_cursor_outside_rect(capture_rect)


def send_escape_key() -> None:
    """Escape キーを送信する。"""
    scan = user32.MapVirtualKeyW(VK_ESCAPE, 0)
    user32.keybd_event(VK_ESCAPE, scan, 0, 0)
    time.sleep(0.03)
    user32.keybd_event(VK_ESCAPE, scan, KEYEVENTF_KEYUP, 0)


def send_ctrl_key(vk_code: int) -> None:
    """Ctrl + 指定仮想キー (例: Ctrl+T / Ctrl+W / Ctrl+L / Ctrl+V) を送信する。"""
    scan_ctrl = user32.MapVirtualKeyW(VK_CONTROL, 0)
    scan_key = user32.MapVirtualKeyW(vk_code, 0)
    user32.keybd_event(VK_CONTROL, scan_ctrl, 0, 0)
    time.sleep(0.03)
    user32.keybd_event(vk_code, scan_key, 0, 0)
    time.sleep(0.04)
    user32.keybd_event(vk_code, scan_key, KEYEVENTF_KEYUP, 0)
    time.sleep(0.03)
    user32.keybd_event(VK_CONTROL, scan_ctrl, KEYEVENTF_KEYUP, 0)


def set_clipboard_text(text: str, retries: int = 12) -> bool:
    """Win32 API 経由で Windows クリップボードへ UTF-16 テキストを設定する。"""
    raw_bytes = (text + "\0").encode("utf-16-le")
    for _ in range(retries):
        if not user32.OpenClipboard(None):
            time.sleep(0.05)
            continue
        try:
            user32.EmptyClipboard()
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw_bytes))
            if not h_mem:
                return False
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                kernel32.GlobalFree(h_mem)
                return False
            try:
                ctypes.memmove(ptr, raw_bytes, len(raw_bytes))
            finally:
                kernel32.GlobalUnlock(h_mem)
            if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
                kernel32.GlobalFree(h_mem)
                return False
            return True
        finally:
            user32.CloseClipboard()
    return False


def perform_page_turn(
    page_turn_mode: str,
    capture_rect: Dict[str, int],
    click_rect: Optional[Dict[str, int]] = None,
) -> None:
    """設定されたページ送り方式（A/B/C/D/E）に従って1ページ分の送り操作を実行する。"""
    if page_turn_mode in ("A", "C") and click_rect is not None:
        click_screen_position(
            x=click_rect["center_x"],
            y=click_rect["center_y"],
            capture_rect=capture_rect,
        )
    elif page_turn_mode == "D":
        send_enter_key()
    elif page_turn_mode == "E":
        send_ctrl_right_arrow_key()
    else:
        send_right_arrow_key()


# ==============================================================================
# 1. 初期設定・パス指定関数
# ==============================================================================
def select_output_directory(
    tab_idx: int = 1,
    total_tabs: int = 1,
    initial_dir: Optional[Path] = None,
) -> Path:
    """
    tkinter.filedialog を表示し、指定タブの出力先フォルダをユーザーに選択させる。
    キャンセル時はターミナルで手動パス入力（空Enterで初期ディレクトリまたはカレントディレクトリ）。
    """
    start_dir = str(initial_dir) if initial_dir is not None and initial_dir.exists() else os.getcwd()

    if total_tabs > 1:
        print(f"\n  [タブ {tab_idx} / {total_tabs}] 保存先フォルダの選択ダイアログを表示しています...")
        dialog_title = f"【タブ {tab_idx} / {total_tabs}】PDFおよび一時画像の保存先フォルダを選択してください"
    else:
        print("\n  ・保存先フォルダの選択ダイアログを表示しています...")
        dialog_title = "PDFおよび一時画像の保存先フォルダを選択してください"

    selected_dir = ""
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected_dir = filedialog.askdirectory(
            title=dialog_title,
            initialdir=start_dir,
        )
        root.destroy()
    except Exception as exc:
        print(f"    [警告] GUIフォルダ選択ダイアログの表示に失敗しました ({exc})。")

    if selected_dir:
        out_path = Path(selected_dir).resolve()
        if total_tabs > 1:
            print(f"    -> タブ {tab_idx} の保存先フォルダ: {out_path}")
        else:
            print(f"    -> 選択された保存先フォルダ: {out_path}")
        return out_path

    print("    -> フォルダ選択ダイアログがキャンセルされました。")
    label_prefix = f"タブ {tab_idx} の" if total_tabs > 1 else ""
    manual_input = input(
        f"    {label_prefix}保存先フォルダのパスを入力してください（空Enterで [{start_dir}]）: "
    ).strip().strip('"').strip("'")

    if manual_input:
        out_path = Path(manual_input).expanduser().resolve()
    else:
        out_path = Path(start_dir).resolve()

    out_path.mkdir(parents=True, exist_ok=True)
    print(f"    -> {label_prefix}保存先フォルダ: {out_path}")
    return out_path


def prompt_user_configuration(output_dir: Optional[Path] = None) -> Dict[str, Any]:
    """
    ターミナル上で以下の設定を対話形式で取得する:
    - 連続処理するタブ数（デフォルト: 1）
    - タブごとの保存先フォルダ選択（GUIダイアログまたはパス入力）
    - 各タブの出力PDFファイル名（各タブの保存先フォルダ名と同じ名前、スペースは '_' に置換）
    - 全タブでキャプチャ枠（赤枠）をまとめて同じ枠にするか（Y/n）
    - 一時画像フォルダ名（各タブの保存先フォルダ配下に作成）
    - ページ送り方式の選択（全タブ共通 / A: UIボタン / B: 右矢印キー / C: 特定エリアクリック / D: Enter / E: Ctrl+右矢印キー）
    - ページ切り替わり変化の最大待ち時間（秒）・安定待ち時間（秒）（全タブ共通）
    - 出力画像（PDF）にページ番号を印字して入れるか（y/N）（全タブ共通）
    - PDF化完了後、一時画像を保持するか削除するか（Y/n）（全タブ共通）
    """
    import re

    print("\n" + "=" * 70)
    print(" Web書籍・リーダー画面 自動キャプチャ＆単一PDF生成ツール")
    print("=" * 70)
    print("\n[1] 処理タブ数 ＆ タブごとの保存先フォルダ設定")

    # (a) 連続して処理するタブ数
    while True:
        tabs_input = input("  ・連続して処理するタブ数（冊数）を入力してください [デフォルト: 1]: ").strip()
        if not tabs_input:
            total_tabs = 1
            break
        if tabs_input.isdigit() and int(tabs_input) >= 1:
            total_tabs = int(tabs_input)
            break
        print("    [!] 1以上の整数を入力してください（例: 1, 2, 3）。")

    # (b) タブごとに保存先フォルダを選択
    output_dirs: List[Path] = []
    next_initial_dir: Optional[Path] = None
    for idx in range(1, total_tabs + 1):
        if idx == 1 and output_dir is not None:
            chosen_dir = output_dir.resolve()
            print(f"  -> タブ 1 の保存先フォルダ: {chosen_dir}")
        else:
            chosen_dir = select_output_directory(
                tab_idx=idx,
                total_tabs=total_tabs,
                initial_dir=next_initial_dir,
            )
        output_dirs.append(chosen_dir)
        # 次のタブのフォルダ選択ダイアログは、直前に選んだフォルダの親フォルダを初期表示にする（兄弟フォルダを選びやすくするため）
        next_initial_dir = chosen_dir.parent if chosen_dir.parent.exists() else chosen_dir

    print("\n[2] 実行パラメータの設定（複数タブ一括設定対応）")

    # (c) 複数タブ時にキャプチャ枠をまとめて同じ枠にするか選択
    share_capture_rect = True
    if total_tabs > 1:
        share_input = input(
            "  ・全タブでキャプチャ枠（赤枠）をまとめて同じ枠にしますか？\n"
            "    （Y: タブ1の枠を全タブ共通で使用 / n: タブごとに個別に枠を設定） (Y/n) [デフォルト: Y(同じ枠)]: "
        ).strip().lower()
        share_capture_rect = share_input not in ("n", "no")

    # (d) 各タブの出力PDFファイル名（各タブの保存先フォルダ名と同じ名前に自動設定。スペースは '_' に置換）
    # ※ 万一複数タブで全く同じ保存先フォルダが選ばれた場合のみ、上書き防止のため連番を付与する
    dir_counts: Dict[Path, int] = {}
    for d in output_dirs:
        dir_counts[d] = dir_counts.get(d, 0) + 1
    dir_seen_index: Dict[Path, int] = {}

    pdf_output_paths: List[Path] = []
    if total_tabs == 1:
        print("\n  ・出力PDFファイル名（保存先フォルダ名から自動設定）:")
    else:
        print("\n  ・各タブの出力PDFファイル名（各タブの保存先フォルダ名から自動設定）:")

    for idx, tab_dir in enumerate(output_dirs, start=1):
        raw_folder_name = tab_dir.name.strip()
        folder_base_name = re.sub(r"[ \u3000\t]+", "_", raw_folder_name)
        if not folder_base_name:
            folder_base_name = Path(DEFAULT_PDF_FILENAME).stem
        if folder_base_name.lower().endswith(".pdf"):
            folder_base_name = folder_base_name[:-4]

        if dir_counts[tab_dir] > 1:
            seen_idx = dir_seen_index.get(tab_dir, 0) + 1
            dir_seen_index[tab_dir] = seen_idx
            pdf_filename = f"{folder_base_name}_{seen_idx:02d}.pdf"
        else:
            pdf_filename = f"{folder_base_name}.pdf"

        full_pdf_path = tab_dir / pdf_filename
        pdf_output_paths.append(full_pdf_path)
        if total_tabs == 1:
            print(f"    -> {full_pdf_path}")
        else:
            print(f"    - タブ {idx} / {total_tabs}: {full_pdf_path}")

    # (e) 一時画像フォルダのパス（各タブの保存先フォルダ配下に作成）
    temp_dir_input = input(
        f"\n  ・一時画像サブフォルダ名を入力してください [デフォルト: {DEFAULT_TEMP_DIRNAME}]: "
    ).strip().strip('"').strip("'")
    temp_subdir_name = temp_dir_input if temp_dir_input else DEFAULT_TEMP_DIRNAME

    temp_dir_paths: List[Path] = []
    dir_temp_seen: Dict[Path, int] = {}
    for idx, tab_dir in enumerate(output_dirs, start=1):
        candidate = Path(temp_subdir_name).expanduser()
        if candidate.is_absolute():
            base_temp = candidate.resolve()
            temp_path = base_temp if total_tabs == 1 else (base_temp / f"tab_{idx:02d}")
        else:
            base_temp = (tab_dir / candidate).resolve()
            if dir_counts[tab_dir] > 1:
                t_idx = dir_temp_seen.get(tab_dir, 0) + 1
                dir_temp_seen[tab_dir] = t_idx
                temp_path = base_temp / f"tab_{t_idx:02d}"
            else:
                temp_path = base_temp
        temp_dir_paths.append(temp_path)

    # (d) ページ送り方式の選択（全タブ共通・5パターン対応）
    print("\n  ・ページ送り方式を選択してください（全タブ共通）:")
    print("      [A] パターンA（UIボタンクリック）    : 画面上の「Next page / 次へ」等のボタン位置をクリック")
    print("      [B] パターンB（右矢印キー）          : キーボードの右矢印キー（ArrowRight）を押下")
    print("      [C] パターンC（特定エリアのクリック）: ページの端や任意の指定エリアをクリックしてページ送り")
    print("      [D] パターンD（エンターキー）        : キーボードのエンターキー（Enter）を押下")
    print("      [E] パターンE（Ctrl + 右矢印キー）   : キーボードの Ctrl + 右矢印キー（Ctrl+ArrowRight）を押下")
    while True:
        mode_input = input("    選択 (A / B / C / D / E) [デフォルト: E]: ").strip().upper()
        if mode_input in ("", "E", "5"):
            page_turn_mode = "E"
            break
        elif mode_input in ("A", "1"):
            page_turn_mode = "A"
            break
        elif mode_input in ("B", "2"):
            page_turn_mode = "B"
            break
        elif mode_input in ("C", "3"):
            page_turn_mode = "C"
            break
        elif mode_input in ("D", "4"):
            page_turn_mode = "D"
            break
        else:
            print("    [!] 'A'、'B'、'C'、'D'、または 'E' を入力してください。")

    # (e) 切り替わりの変化の最大待ち時間（秒） ＆ 切り替わり後の安定待ち時間（秒）
    while True:
        timeout_input = input(
            f"\n  ・切り替わりの変化の最大待ち時間（秒）を入力してください [デフォルト: {DEFAULT_TIMEOUT_SEC:.1f}]: "
        ).strip()
        if not timeout_input:
            timeout_sec = DEFAULT_TIMEOUT_SEC
            break
        try:
            val = float(timeout_input)
            if val > 0:
                timeout_sec = val
                break
            print("    [!] 0より大きい秒数を入力してください（例: 10 または 8.5）。")
        except ValueError:
            print("    [!] 数値を入力してください（例: 10 または 8.5）。")

    while True:
        stabilize_input = input(
            f"  ・ページ切り替わり後の安定待ち時間（秒）を入力してください\n"
            f"    （※アニメーションや遅延読み込み完了まで待つ時間）[デフォルト: {DEFAULT_STABILIZE_WAIT_SEC:.1f}]: "
        ).strip()
        if not stabilize_input:
            stabilize_wait_sec = DEFAULT_STABILIZE_WAIT_SEC
            break
        try:
            val = float(stabilize_input)
            if val >= 0.2:
                stabilize_wait_sec = val
                break
            print("    [!] 0.2以上の秒数を入力してください（例: 2.0 または 1.2）。")
        except ValueError:
            print("    [!] 数値を入力してください（例: 2.0 または 1.2）。")

    # (f) 出力ページ（PDF）にページ番号を印字するかどうか
    stamp_input = input(
        "\n  ・出力するページ（PDF）にページ番号を印字して入れますか？ (y/N) [デフォルト: N(入れない)]: "
    ).strip().lower()
    stamp_page_number = stamp_input in ("y", "yes")

    stamp_style = "margin_center"
    stamp_start_num = 1
    if stamp_page_number:
        print("       ページ番号の印字スタイルを選択してください:")
        print("         [1] 下部に余白を追加して中央に印字（本文に被らない・推奨）")
        print("         [2] 下部に余白を追加して左右交互（奇数:左 / 偶数:右）に印字")
        print("         [3] 画像内の下部中央に直接印字（余白追加なし）")
        style_choice = input("       選択 (1 / 2 / 3) [デフォルト: 1]: ").strip()
        if style_choice == "2":
            stamp_style = "margin_alternating"
        elif style_choice == "3":
            stamp_style = "overlay_center"
        else:
            stamp_style = "margin_center"

        start_num_str = input("       開始ページ番号を入力してください [デフォルト: 1]: ").strip()
        if start_num_str.isdigit():
            stamp_start_num = int(start_num_str)

    # (g) 一時画像を削除するか保持するか (Y/n)
    delete_input = input(
        "\n  ・PDF化完了後、一時画像（temp_pages内）を削除しますか？\n"
        "    （※あとで続きから追加キャプチャ・再結合したい場合は n(保持) を指定） (Y/n) [デフォルト: Y(削除)]: "
    ).strip().lower()
    delete_temp_images = delete_input not in ("n", "no")

    # 設定サマリ表示
    mode_desc_map = {
        "A": "パターンA（UIボタンクリック）",
        "B": "パターンB（右矢印キー ArrowRight）",
        "C": "パターンC（特定エリアのクリック）",
        "D": "パターンD（エンターキー Enter）",
        "E": "パターンE（Ctrl + 右矢印キー Ctrl+ArrowRight）",
    }
    stamp_desc = "入れない (No)"
    if stamp_page_number:
        style_map = {
            "margin_center": f"入れる（下部余白追加・中央 / {stamp_start_num}〜）",
            "margin_alternating": f"入れる（下部余白追加・左右交互 / {stamp_start_num}〜）",
            "overlay_center": f"入れる（画像内下部中央 / {stamp_start_num}〜）",
        }
        stamp_desc = style_map[stamp_style]

    print("\n" + "-" * 70)
    print(" 【設定内容の確認】")
    print(f"  ・連続処理するタブ数      : {total_tabs} タブ")
    if total_tabs > 1:
        print(
            f"  ・キャプチャ枠の扱い      : "
            f"{'全タブで同じ枠を共通使用 (Yes)' if share_capture_rect else 'タブごとに個別に枠を設定 (No)'}"
        )
    for idx, (t_dir, p_path, tmp_path) in enumerate(
        zip(output_dirs, pdf_output_paths, temp_dir_paths), start=1
    ):
        print(f"  ・タブ {idx} 保存先フォルダ   : {t_dir}")
        print(f"  ・タブ {idx} 出力PDFファイル  : {p_path.name}")
        print(f"  ・タブ {idx} 一時画像フォルダ : {tmp_path}")
    print(f"  ・ページ送り方式          : {mode_desc_map[page_turn_mode]}")
    print("  ・変更点の確認範囲        : 各タブのスクリーンショット範囲（赤枠）と同一枠で判定")
    print(f"  ・変化の最大待ち時間      : {timeout_sec:.1f} 秒")
    print(f"  ・切り替わり後の安定待ち  : {stabilize_wait_sec:.1f} 秒（連続静止確認）")
    print(f"  ・最終ページの終了判定    : 次ページ遷移アクション {MAX_CONSECUTIVE_NO_CHANGE_ATTEMPTS} 回連続で変化なし")
    print(f"  ・出力へのページ番号印字  : {stamp_desc}")
    print(f"  ・一時画像の自動削除      : {'削除する (Yes)' if delete_temp_images else '保持する (No)'}")
    print("-" * 70)

    return {
        "output_dir": output_dirs[0],
        "output_dirs": output_dirs,
        "total_tabs": total_tabs,
        "share_capture_rect": share_capture_rect,
        "pdf_output_path": pdf_output_paths[0],
        "pdf_output_paths": pdf_output_paths,
        "temp_dir_path": temp_dir_paths[0],
        "temp_dir_paths": temp_dir_paths,
        "page_turn_mode": page_turn_mode,
        "stamp_page_number": stamp_page_number,
        "stamp_style": stamp_style,
        "stamp_start_num": stamp_start_num,
        "delete_temp_images": delete_temp_images,
        "timeout_sec": timeout_sec,
        "stabilize_wait_sec": stabilize_wait_sec,
    }


# ==============================================================================
# 2. 起動中ブラウザウィンドウの選択・新規URL起動
# ==============================================================================
def prompt_and_open_url() -> None:
    """URLを入力させて既定のブラウザで開く。"""
    raw_url = input("    開くURLを入力してください（空Enterでキャンセル）: ").strip()
    if not raw_url:
        return
    if not raw_url.startswith(("http://", "https://", "file://")):
        raw_url = "https://" + raw_url
    print(f"  -> ブラウザで {raw_url} を開いています...")
    webbrowser.open(raw_url)
    time.sleep(2.0)


def select_running_browser_window() -> Dict[str, Any]:
    """
    Windows 上で現在開いているブラウザウィンドウを一覧表示し、ユーザーに選択させる。
    """
    show_all_apps = False

    while True:
        windows = list_running_windows(browsers_only=not show_all_apps)

        print("\n" + "=" * 70)
        mode_label = "全アプリケーション" if show_all_apps else "起動中のブラウザ"
        print(f" [3] キャプチャ対象のウィンドウ選択（{mode_label}一覧）")
        print("-" * 70)

        if not windows:
            print("  現在開いているブラウザウィンドウが見つかりませんでした。")
        else:
            for idx, w in enumerate(windows, start=1):
                print(f"  [{idx}] ({w['process']}) {w['title']}")

        print("-" * 70)
        print("  [U] URLを指定して新規でブラウザ（またはタブ）を開く")
        print("  [R] ウィンドウ一覧を再読み込み（ログインや1ページ目の表示を行った後に更新）")
        if not show_all_apps:
            print("  [W] ブラウザ以外の専用リーダーアプリ等もすべて表示する")
        else:
            print("  [W] ブラウザウィンドウのみ表示に戻す")
        print("=" * 70)

        default_choice = "1" if windows else "U"
        choice = input(
            f"\n>>> 対象のウィンドウ番号を入力してください（対象タブで1ページ目を表示してから選択）[デフォルト: {default_choice}]: "
        ).strip().upper()

        if not choice:
            choice = default_choice

        if choice == "R":
            continue
        if choice == "W":
            show_all_apps = not show_all_apps
            continue
        if choice == "U":
            prompt_and_open_url()
            continue

        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(windows):
                target = windows[idx]
                print(f"  -> 選択されたウィンドウ: ({target['process']}) {target['title']}")
                activate_browser_window(target["hwnd"], wait_after_sec=0.3)
                return target

        print("  [!] 正しい番号、または 'U' / 'R' / 'W' を入力してください。")


# ==============================================================================
# 3. 開始時のタブ位置登録・マウスドラッグ範囲指定・前回枠確認＋実行前確認
# ==============================================================================
def select_tab_click_position_on_screen(
    hwnd: int,
    tab_idx: int,
    total_tabs: int,
) -> Optional[Dict[str, int]]:
    """
    複数タブ処理時に、対象ブラウザウィンドウのタブバー上で「tab_idx 番目に処理するタブ」の
    クリック位置を登録させる。
    クリック完了後、実際にその座標をクリックしてブラウザの表示を対象タブへ切り替える。
    """
    activate_browser_window(hwnd, wait_after_sec=0.3)

    print(
        f"\n  [タブ {tab_idx} / {total_tabs} のタブ位置登録] "
        f"画面上のオーバーレイで、{tab_idx}番目に処理するブラウザの「タブ（上部タブバー）」をクリックしてください。"
    )
    print("    ※ クリックすると実際にそのタブへ切り替わり、続けてキャプチャ枠の設定に移ります。")
    print("    ※ 別ウィンドウ等でタブバーのクリックが不要な場合は [Enter] キーを押してください。")

    result: Dict[str, Any] = {"tab_click_rect": None, "cancelled": False}

    root = tk.Tk()
    root.withdraw()

    overlay = tk.Toplevel(root)
    overlay.attributes("-fullscreen", True)
    overlay.attributes("-alpha", 0.32)
    overlay.attributes("-topmost", True)
    overlay.config(cursor="hand2", bg="black")

    screen_w = overlay.winfo_screenwidth()
    screen_h = overlay.winfo_screenheight()

    canvas = tk.Canvas(
        overlay,
        width=screen_w,
        height=screen_h,
        bg="black",
        highlightthickness=0,
        cursor="hand2",
    )
    canvas.pack(fill="both", expand=True)

    canvas.create_rectangle(
        screen_w // 2 - 500,
        15,
        screen_w // 2 + 500,
        92,
        fill="#111111",
        outline="#00d4ff",
        width=2,
    )
    canvas.create_text(
        screen_w // 2,
        53,
        text=(
            f"【タブ {tab_idx} / {total_tabs} の位置登録】ブラウザ上部の「{tab_idx}番目に処理するタブ」をクリックしてください\n"
            "※クリックするとそのタブに切り替わり、続けてキャプチャ枠を設定します（タブクリック不要なら Enter / 中止は Esc）"
        ),
        fill="#ffffff",
        font=("Meiryo UI", 13, "bold"),
        justify="center",
    )

    def on_click(event: tk.Event) -> None:
        cx, cy = int(event.x_root), int(event.y_root)
        result["tab_click_rect"] = {
            "x": cx - 12,
            "y": cy - 12,
            "width": 24,
            "height": 24,
            "center_x": cx,
            "center_y": cy,
        }
        overlay.destroy()
        root.quit()

    def on_skip_tab_click(_event: tk.Event) -> None:
        result["tab_click_rect"] = None
        overlay.destroy()
        root.quit()

    def on_cancel(_event: tk.Event) -> None:
        result["cancelled"] = True
        overlay.destroy()
        root.quit()

    canvas.bind("<ButtonRelease-1>", on_click)
    overlay.bind("<Return>", on_skip_tab_click)
    overlay.bind("<Escape>", on_cancel)

    overlay.focus_force()
    root.mainloop()
    try:
        root.destroy()
    except Exception:
        pass

    if result["cancelled"]:
        print("  -> タブ位置登録がキャンセルされました。終了します。")
        sys.exit(0)

    tab_rect = result["tab_click_rect"]
    if tab_rect is not None:
        # オーバーレイを閉じた直後に実際のブラウザ上のタブをクリックして表示を切り替える
        time.sleep(0.15)
        click_screen_position(
            x=tab_rect["center_x"],
            y=tab_rect["center_y"],
            capture_rect=None,
            restore_cursor=False,
        )
        print(
            f"  -> タブ {tab_idx} のクリック位置 ({tab_rect['center_x']}, {tab_rect['center_y']}) を登録し、"
            f"対象タブへ切り替えました（{TAB_SWITCH_WAIT_SEC:.1f}秒待機中...）。"
        )
        time.sleep(TAB_SWITCH_WAIT_SEC)
    else:
        print(f"  -> タブ {tab_idx} はタブバークリックなし（現在のウィンドウ表示のまま）で処理します。")

    return tab_rect


def confirm_previous_regions_on_screen(
    hwnd: int,
    capture_rect: Dict[str, int],
    click_rect: Optional[Dict[str, int]] = None,
    tab_idx: int = 1,
    total_tabs: int = 1,
) -> str:
    """
    前回（または前のタブ）の枠（capture_rect および必要に応じ click_rect）をそのまま使う場合に、
    対象ブラウザウィンドウを最前面化した上で半透明オーバーレイ上に枠を描画して視覚的に確認させ、
    さらに確定してよいかを確認する。

    戻り値:
      - "ok"    : この枠で確定
      - "retry" : 枠を新しく引き直す
      - "cancel": キャンセルして終了
    """
    activate_browser_window(hwnd, wait_after_sec=0.3)

    tab_label = f"【タブ {tab_idx} / {total_tabs} - 枠の確認】" if total_tabs > 1 else "【前回実行の枠の確認】"
    print(f"\n  -> 画面上に {tab_label}（赤枠）を表示しています。位置を確認してください...")
    print("     （オーバーレイ画面上で [Enter / Y / 左クリック]: 確認OK  /  [R / Esc / 右クリック]: 枠を引き直す）")

    overlay_decision = {"action": "ok"}

    root = tk.Tk()
    root.withdraw()

    overlay = tk.Toplevel(root)
    overlay.attributes("-fullscreen", True)
    overlay.attributes("-alpha", 0.35)
    overlay.attributes("-topmost", True)
    overlay.config(cursor="arrow", bg="black")

    screen_w = overlay.winfo_screenwidth()
    screen_h = overlay.winfo_screenheight()

    canvas = tk.Canvas(
        overlay,
        width=screen_w,
        height=screen_h,
        bg="black",
        highlightthickness=0,
    )
    canvas.pack(fill="both", expand=True)

    # 上部案内バナー
    canvas.create_rectangle(
        screen_w // 2 - 490,
        15,
        screen_w // 2 + 490,
        90,
        fill="#111111",
        outline="#ff3333",
        width=2,
    )
    canvas.create_text(
        screen_w // 2,
        52,
        text=(
            f"{tab_label}赤枠（スクリーンショット範囲 兼 変更点の確認範囲）の位置を確認してください\n"
            "[Enterキー / Yキー / 左クリック]: この枠でOK　/　[Rキー / Escキー / 右クリック]: 枠を新しく引き直す"
        ),
        fill="#ffffff",
        font=("Meiryo UI", 13, "bold"),
        justify="center",
    )

    # キャプチャ範囲（赤枠）の描画
    cx1 = capture_rect["x"]
    cy1 = capture_rect["y"]
    cx2 = cx1 + capture_rect["width"]
    cy2 = cy1 + capture_rect["height"]
    canvas.create_rectangle(cx1, cy1, cx2, cy2, outline="#ff2222", width=4)
    label_y = max(105, cy1 - 16)
    canvas.create_text(
        cx1 + 8,
        label_y,
        text=f"キャプチャ範囲・変更点確認範囲 ({capture_rect['width']}x{capture_rect['height']})",
        fill="#ff6666",
        font=("Meiryo UI", 11, "bold"),
        anchor="w",
    )

    # クリック範囲（青枠）の描画（パターンA/C時）
    if click_rect is not None:
        bx1 = click_rect["x"]
        by1 = click_rect["y"]
        bx2 = bx1 + click_rect["width"]
        by2 = by1 + click_rect["height"]
        canvas.create_rectangle(bx1, by1, bx2, by2, outline="#3399ff", width=3)
        canvas.create_text(
            bx1 + 6,
            max(105, by1 - 14),
            text=f"ページ送りクリック位置 ({click_rect['center_x']}, {click_rect['center_y']})",
            fill="#66b2ff",
            font=("Meiryo UI", 10, "bold"),
            anchor="w",
        )

    def on_accept(_event: Optional[tk.Event] = None) -> None:
        overlay_decision["action"] = "ok"
        overlay.destroy()
        root.quit()

    def on_retry(_event: Optional[tk.Event] = None) -> None:
        overlay_decision["action"] = "retry"
        overlay.destroy()
        root.quit()

    canvas.bind("<ButtonRelease-1>", on_accept)
    canvas.bind("<ButtonRelease-3>", on_retry)
    overlay.bind("<Return>", on_accept)
    overlay.bind("<space>", on_accept)
    overlay.bind("<y>", on_accept)
    overlay.bind("<Y>", on_accept)
    overlay.bind("<Escape>", on_retry)
    overlay.bind("<r>", on_retry)
    overlay.bind("<R>", on_retry)

    overlay.focus_force()
    root.mainloop()
    try:
        root.destroy()
    except Exception:
        pass

    if overlay_decision["action"] == "retry":
        print("  -> 画面上で枠の引き直しが選択されました。新しく範囲を選択します...")
        return "retry"

    action_label = "実行開始" if total_tabs == 1 else f"タブ {tab_idx}/{total_tabs} の枠として確定"
    confirm = input(
        f"\n>>> 枠を確認しました。この範囲で{action_label}してよろしいですか？\n"
        f"    [Y / Enter: {action_label}  /  R: 範囲を選び直す  /  N: キャンセルして終了]: "
    ).strip().lower()

    if confirm in ("", "y", "yes"):
        return "ok"
    elif confirm in ("n", "no"):
        return "cancel"
    else:
        print("  -> 範囲選択をやり直します...")
        return "retry"


def select_regions_on_screen(
    hwnd: int,
    page_turn_mode: str = "E",
    tab_idx: int = 1,
    total_tabs: int = 1,
) -> Tuple[Dict[str, int], Optional[Dict[str, int]]]:
    """
    対象ブラウザウィンドウを最前面にした状態で、画面全体に半透明オーバーレイを表示し、
    マウスドラッグで必要な領域を指定させる:
      - キャプチャ範囲（赤枠）: 必須（スクリーンショット範囲と変更点の確認範囲を兼ねるため1回のみ指定）
      - クリック対象エリア（青枠）: page_turn_mode が 'A'（UIボタン）または 'C'（特定エリアクリック）の場合のみ
    """
    need_click_area = page_turn_mode in ("A", "C")
    click_area_label = (
        "「Next page（次ページ）」ボタン"
        if page_turn_mode == "A"
        else "ページ送り用のクリックエリア（画面端など任意の領域）"
    )

    steps_plan: List[str] = ["capture"]
    if need_click_area:
        steps_plan.append("click_area")

    total_steps = len(steps_plan)
    tab_prefix = f"【タブ {tab_idx} / {total_tabs}】" if total_tabs > 1 else ""

    while True:
        # オーバーレイ表示前に対象ブラウザウィンドウを最前面化
        activate_browser_window(hwnd, wait_after_sec=0.3)

        print(f"\n[4] {tab_prefix}画面上の半透明オーバーレイで範囲をマウスドラッグ指定してください:")
        for idx, st in enumerate(steps_plan, start=1):
            if st == "capture":
                print(
                    f"    ・ステップ{idx}（赤枠）: スクリーンショット範囲（兼 変更点の確認範囲）"
                )
            elif st == "click_area":
                print(f"    ・ステップ{idx}（青枠）: {click_area_label} をドラッグ（またはクリック）")
        print("    ※ ドラッグ中にやり直す場合は Esc キーを押してください。")

        result: Dict[str, Any] = {
            "capture_rect": None,
            "click_rect": None,
        }

        root = tk.Tk()
        root.withdraw()

        overlay = tk.Toplevel(root)
        overlay.attributes("-fullscreen", True)
        overlay.attributes("-alpha", 0.35)
        overlay.attributes("-topmost", True)
        overlay.config(cursor="crosshair", bg="black")

        screen_w = overlay.winfo_screenwidth()
        screen_h = overlay.winfo_screenheight()

        canvas = tk.Canvas(
            overlay,
            width=screen_w,
            height=screen_h,
            bg="black",
            highlightthickness=0,
            cursor="crosshair",
        )
        canvas.pack(fill="both", expand=True)

        state: Dict[str, Any] = {
            "step_idx": 0,
            "start_x": 0,
            "start_y": 0,
            "current_item": None,
            "drawn_items": [],
        }

        banner_bg = canvas.create_rectangle(
            screen_w // 2 - 490,
            15,
            screen_w // 2 + 490,
            85,
            fill="#111111",
            outline="#ff3333",
            width=2,
        )
        banner_text = canvas.create_text(
            screen_w // 2,
            50,
            text="",
            fill="#ffffff",
            font=("Meiryo UI", 13, "bold"),
            justify="center",
        )

        def update_banner() -> None:
            idx = state["step_idx"]
            step_type = steps_plan[idx]
            step_no = idx + 1
            if step_type == "capture":
                canvas.itemconfig(banner_bg, outline="#ff3333")
                canvas.itemconfig(
                    banner_text,
                    text=(
                        f"{tab_prefix}【ステップ {step_no} / {total_steps}】スクリーンショット範囲（赤枠：変更点の確認範囲も兼ねます）をドラッグで囲んでください\n"
                        "（Escキーで最初からやり直し）"
                    ),
                )
            elif step_type == "click_area":
                canvas.itemconfig(banner_bg, outline="#3399ff")
                canvas.itemconfig(
                    banner_text,
                    text=(
                        f"{tab_prefix}【ステップ {step_no} / {total_steps}】{click_area_label}（青枠）をドラッグで囲むかクリックしてください\n"
                        "※指定した枠の中心座標をページ送りのたびにクリックします（Escキーでやり直し）"
                    ),
                )

        update_banner()

        def on_mouse_down(event: tk.Event) -> None:
            state["start_x"] = event.x_root
            state["start_y"] = event.y_root
            step_type = steps_plan[state["step_idx"]]
            color = "#ff2222" if step_type == "capture" else "#3399ff"
            item = canvas.create_rectangle(
                event.x_root,
                event.y_root,
                event.x_root,
                event.y_root,
                outline=color,
                width=3,
            )
            state["current_item"] = item

        def on_mouse_move(event: tk.Event) -> None:
            if state["current_item"] is not None:
                canvas.coords(
                    state["current_item"],
                    state["start_x"],
                    state["start_y"],
                    event.x_root,
                    event.y_root,
                )

        def on_mouse_up(event: tk.Event) -> None:
            if state["current_item"] is None:
                return

            step_type = steps_plan[state["step_idx"]]
            x1, y1 = state["start_x"], state["start_y"]
            x2, y2 = event.x_root, event.y_root
            left = min(x1, x2)
            top = min(y1, y2)
            width = abs(x2 - x1)
            height = abs(y2 - y1)

            # キャプチャ範囲は小さすぎる誤クリックを無視
            if step_type == "capture" and (width < 15 or height < 8):
                canvas.delete(state["current_item"])
                state["current_item"] = None
                return

            # クリック対象エリア（パターンA / C）はドラッグでも単発クリックでもOK
            if step_type == "click_area" and (width < 6 or height < 6):
                left = x2 - 12
                top = y2 - 12
                width = 24
                height = 24

            rect_dict = {
                "x": int(left),
                "y": int(top),
                "width": int(width),
                "height": int(height),
                "center_x": int(left + width // 2),
                "center_y": int(top + height // 2),
            }

            if step_type == "capture":
                result["capture_rect"] = rect_dict
            elif step_type == "click_area":
                result["click_rect"] = rect_dict

            state["drawn_items"].append(state["current_item"])
            state["current_item"] = None

            if state["step_idx"] + 1 < total_steps:
                state["step_idx"] += 1
                update_banner()
            else:
                overlay.destroy()
                root.quit()

        def on_escape(_event: tk.Event) -> None:
            if state["current_item"] is not None:
                canvas.delete(state["current_item"])
                state["current_item"] = None
            for item in state["drawn_items"]:
                canvas.delete(item)
            state["drawn_items"].clear()
            result["capture_rect"] = None
            result["click_rect"] = None
            state["step_idx"] = 0
            update_banner()

        canvas.bind("<ButtonPress-1>", on_mouse_down)
        canvas.bind("<B1-Motion>", on_mouse_move)
        canvas.bind("<ButtonRelease-1>", on_mouse_up)
        overlay.bind("<Escape>", on_escape)

        overlay.focus_force()
        root.mainloop()
        try:
            root.destroy()
        except Exception:
            pass

        cap = result["capture_rect"]
        clk = result["click_rect"]

        if not cap or (need_click_area and not clk):
            print("[エラー] 範囲選択が中断されました。スクリプトを終了します。")
            sys.exit(1)

        print("\n" + "-" * 70)
        print(f" {tab_prefix}【選択された範囲の確認】")
        print(
            f"  ・スクリーンショット範囲（赤枠・変更点の確認範囲）: "
            f"x={cap['x']}, y={cap['y']}, 幅={cap['width']}, 高さ={cap['height']}"
        )
        if clk:
            print(
                f"  ・ページ送りクリック位置（青枠）                  : クリック座標=({clk['center_x']}, {clk['center_y']}) "
                f"[範囲: x={clk['x']}, y={clk['y']}, 幅={clk['width']}, 高さ={clk['height']}]"
            )
        print("-" * 70)

        # 範囲選択後の実行確認プロンプト
        action_label = "実行開始" if total_tabs == 1 else f"タブ {tab_idx}/{total_tabs} の設定として確定"
        confirm = input(
            f"\n>>> この設定・範囲で{action_label}してよろしいですか？\n"
            f"    [Y / Enter: {action_label}  /  R: 範囲を選び直す  /  N: キャンセルして終了]: "
        ).strip().lower()

        if confirm in ("", "y", "yes"):
            return cap, clk
        elif confirm in ("r", "retry"):
            print("  -> 範囲選択をやり直します...")
            continue
        elif confirm in ("n", "no"):
            print("  -> ユーザーにより実行がキャンセルされました。終了します。")
            sys.exit(0)
        else:
            print("  [!] 範囲選択をやり直します...")


# ==============================================================================
# 4. 描画完了判定（スクリーンショット範囲＝変更点の確認範囲で変化・静止を検知）
# ==============================================================================
def grab_rect_image(rect: Dict[str, int]) -> Image.Image:
    """
    指定矩形 (x, y, width, height) のスクリーンショットを RGB Image として取得する。
    """
    bbox = (
        rect["x"],
        rect["y"],
        rect["x"] + rect["width"],
        rect["y"] + rect["height"],
    )
    return ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")


def analyze_region_diff(img_a: Image.Image, img_b: Image.Image) -> Dict[str, float]:
    """
    2つの画像のグレースケール差分ヒストグラムから、変化量メトリクスを算出する。
    """
    if img_a.size != img_b.size:
        return {
            "mean_diff": 255.0,
            "changed_pixels_10": 999999.0,
            "changed_pixels_25": 999999.0,
            "changed_ratio": 1.0,
        }
    diff = ImageChops.difference(img_a.convert("L"), img_b.convert("L"))
    hist = diff.histogram()
    total_pixels = sum(hist)
    if total_pixels <= 0:
        return {
            "mean_diff": 0.0,
            "changed_pixels_10": 0.0,
            "changed_pixels_25": 0.0,
            "changed_ratio": 0.0,
        }
    mean_diff = sum(d * count for d, count in enumerate(hist)) / total_pixels
    changed_pixels_10 = float(sum(hist[10:]))
    changed_pixels_25 = float(sum(hist[25:]))
    changed_ratio = changed_pixels_25 / total_pixels
    return {
        "mean_diff": mean_diff,
        "changed_pixels_10": changed_pixels_10,
        "changed_pixels_25": changed_pixels_25,
        "changed_ratio": changed_ratio,
    }


def is_rgb_region_stable(img_a: Image.Image, img_b: Image.Image, max_mean_diff: float = 0.12) -> bool:
    """
    連続フレーム間でページのアニメーション・フェード・遅延タイル描画が完全に完了し、
    画面がピタッと静止しているか厳密に判定する。
    """
    metrics = analyze_region_diff(img_a, img_b)
    # 輝度差25以上の変化ピクセルがゼロ、かつ輝度差10以上の微小変化も10ピクセル未満、かつ平均差分が極小であること
    return (
        metrics["mean_diff"] <= max_mean_diff
        and metrics["changed_pixels_25"] == 0
        and metrics["changed_pixels_10"] < 10
    )


def is_capture_region_changed(img_prev: Image.Image, img_curr: Image.Image, min_mean_diff: float = 0.25) -> bool:
    """スクリーンショット範囲（赤枠）が前ページから変化したかフル解像度ヒストグラムで判定する。"""
    metrics = analyze_region_diff(img_prev, img_curr)
    return metrics["changed_pixels_25"] >= 25 or metrics["mean_diff"] >= min_mean_diff


def wait_for_page_turn_and_render_complete(
    capture_rect: Dict[str, int],
    prev_capture_img: Image.Image,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    stabilize_wait_sec: float = DEFAULT_STABILIZE_WAIT_SEC,
) -> Optional[Image.Image]:
    """
    ページ送り後の描画完了を待機する:
    1. ページ送り操作直後の初期ウェイト（POST_TURN_INITIAL_DELAY_SEC）を置いてから監視を開始。
    2. 前ページ（prev_capture_img）からの変化を検知したら、ただちに撮影せず「連続静止確認フェーズ」へ移行。
    3. 連続静止確認フェーズでは、STABILITY_POLL_SEC 間隔でフレームを比較し、
       ・少しでも描画進行・フェード・遅延画像読み込みが続いていれば静止タイマーを 0 にリセット。
       ・ページ番号等のごく一部（面積の0.5%未満）しか変化していない段階では、後から本文画像が
         非同期ロードされるケースに備えて必要静止時間を長め（最低1.3秒）に確保。
       ・画面全体が完全に静止した状態が規定時間（stabilize_wait_sec）連続して初めて描画完了とみなす。
    4. timeout_sec 秒経過しても前ページから変化がない場合は None を返す（最終ページ到達）。
    """
    deadline = time.perf_counter() + timeout_sec

    # ページ送りキー/クリック送信直後にブラウザ側で遷移が始まるまでの最小初期ウェイト
    sleep_interruptible(POST_TURN_INITIAL_DELAY_SEC)
    check_cancel_requested()

    while time.perf_counter() < deadline:
        curr_cap = grab_rect_image(capture_rect)
        diff_from_prev = analyze_region_diff(prev_capture_img, curr_cap)

        if diff_from_prev["changed_pixels_25"] >= 25 or diff_from_prev["mean_diff"] >= 0.25:
            # 変化が始まったら、描画・アニメーション・遅延ロードが完全に終わるまで連続静止を監視
            last_frame = curr_cap
            stable_elapsed = 0.0
            # タイムアウト直前に変化が始まった場合でも、安定化完了まで待てるようデッドラインを延長
            stabilize_deadline = max(deadline, time.perf_counter() + max(4.0, stabilize_wait_sec * 3.0))

            while time.perf_counter() < stabilize_deadline:
                sleep_interruptible(STABILITY_POLL_SEC)
                check_cancel_requested()

                next_frame = grab_rect_image(capture_rect)
                if not is_rgb_region_stable(last_frame, next_frame):
                    # まだアニメーション中、または本文画像・高解像度タイルが後から描画された -> タイマーリセット
                    last_frame = next_frame
                    stable_elapsed = 0.0
                    continue

                stable_elapsed += STABILITY_POLL_SEC
                last_frame = next_frame

                # 現在のフレームと前ページとの差分比率を確認
                curr_diff_from_prev = analyze_region_diff(prev_capture_img, last_frame)
                # もしページ番号等の微小領域（画面の0.5%未満）しか変わっていない場合は、
                # 本文の非同期描画が遅れて来る可能性が高いため、最低1.3秒は様子を見る
                if curr_diff_from_prev["changed_ratio"] < 0.005:
                    required_stable_sec = max(stabilize_wait_sec, 1.30)
                else:
                    required_stable_sec = stabilize_wait_sec

                if stable_elapsed >= required_stable_sec:
                    # 最終確認として前ページから確実に変化しているかチェック
                    if is_capture_region_changed(prev_capture_img, last_frame):
                        return last_frame
                    else:
                        # 万が一元のページに戻っていた場合は外側のループに戻って待機継続
                        break

        sleep_interruptible(POLL_INTERVAL_SEC)
        check_cancel_requested()

    return None


# ==============================================================================
# 5. 出力画像へのページ番号印字関数（選択時のみ）
# ==============================================================================
def stamp_page_number_on_image(
    img: Image.Image,
    page_number: int,
    style: str = "margin_center",
) -> Image.Image:
    """
    キャプチャした画像にページ番号を印字する。
    """
    w, h = img.size
    font_size = max(14, min(32, int(h * 0.022)))
    try:
        font = ImageFont.truetype("meiryo.ttc", font_size)
    except Exception:
        try:
            font = ImageFont.truetype("arial.ttf", font_size)
        except Exception:
            font = ImageFont.load_default()

    text = str(page_number)

    if style in ("margin_center", "margin_alternating"):
        margin_h = max(32, int(font_size * 2.2))
        canvas_img = Image.new("RGB", (w, h + margin_h), (255, 255, 255))
        canvas_img.paste(img, (0, 0))
        draw = ImageDraw.Draw(canvas_img)

        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]

        ty = h + (margin_h - th) // 2 - 2
        if style == "margin_center":
            tx = (w - tw) // 2
        else:
            pad_x = max(24, int(w * 0.06))
            tx = pad_x if (page_number % 2 == 1) else (w - pad_x - tw)

        draw.text((tx, ty), text, fill=(40, 40, 40), font=font)
        return canvas_img

    out_img = img.copy()
    draw = ImageDraw.Draw(out_img)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    tx = (w - tw) // 2
    ty = h - th - max(12, int(h * 0.02))
    pad = 6
    draw.rectangle(
        [tx - pad, ty - pad // 2, tx + tw + pad, ty + th + pad],
        fill=(255, 255, 255),
    )
    draw.text((tx, ty), text, fill=(30, 30, 30), font=font)
    return out_img


# ==============================================================================
# 6. 続きから再開（既存一時画像・既存PDF検出）および PDF結合・クリーンアップ関数
# ==============================================================================
def scan_existing_temp_images(temp_dir_path: Path) -> Tuple[List[Path], int]:
    """
    一時画像フォルダ内に既存の page_XXXX.png があるか走査し、
    (ソート済みファイルリスト, 最大ページ番号インデックス) を返す。
    """
    if not temp_dir_path.exists():
        return [], 0

    import re

    pattern = re.compile(r"^page_(\d+)\.png$", re.IGNORECASE)
    matched_files: List[Tuple[int, Path]] = []
    for p in temp_dir_path.iterdir():
        if p.is_file():
            m = pattern.match(p.name)
            if m:
                matched_files.append((int(m.group(1)), p))

    if not matched_files:
        return [], 0

    matched_files.sort(key=lambda item: item[0])
    sorted_paths = [item[1] for item in matched_files]
    max_index = matched_files[-1][0]
    return sorted_paths, max_index


def append_pdf_bytes_to_existing_pdf(existing_pdf_path: Path, new_pdf_bytes: bytes) -> Optional[bytes]:
    """
    既存のPDFファイルの末尾に、今回 img2pdf で生成した new_pdf_bytes を結合して返す。
    pypdf（または PyPDF2 / pymupdf）が導入されている場合は無劣化でページ結合を行う。
    """
    try:
        from pypdf import PdfReader, PdfWriter  # type: ignore

        writer = PdfWriter()
        old_reader = PdfReader(io.BytesIO(existing_pdf_path.read_bytes()))
        for page in old_reader.pages:
            writer.add_page(page)

        new_reader = PdfReader(io.BytesIO(new_pdf_bytes))
        for page in new_reader.pages:
            writer.add_page(page)

        out_buf = io.BytesIO()
        writer.write(out_buf)
        return out_buf.getvalue()
    except ImportError:
        pass

    try:
        import PyPDF2  # type: ignore

        merger = PyPDF2.PdfMerger()
        merger.append(io.BytesIO(existing_pdf_path.read_bytes()))
        merger.append(io.BytesIO(new_pdf_bytes))
        out_buf = io.BytesIO()
        merger.write(out_buf)
        merger.close()
        return out_buf.getvalue()
    except ImportError:
        pass

    return None


def build_pdf_from_images(
    image_paths: List[Path],
    output_pdf_path: Path,
    append_to_existing_pdf: bool = False,
) -> None:
    """
    取得した全画像をページ順にソートし、img2pdf を用いて劣化なしで単一のPDFへ結合する。
    append_to_existing_pdf=True かつ output_pdf_path が既に存在する場合は、既存PDFの末尾に結合する。
    """
    if not image_paths:
        print("[警告] キャプチャされた画像が1枚もないため、PDF生成をスキップします。")
        return

    sorted_paths = sorted(image_paths, key=lambda p: p.name)
    print(f"\n[6] 全 {len(sorted_paths)} ページの画像を単一PDFへ結合しています...")

    prepared_inputs: List[bytes] = []
    for img_path in sorted_paths:
        if not img_path.exists():
            continue
        with Image.open(img_path) as im:
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgb_im = Image.new("RGB", im.size, (255, 255, 255))
                if im.mode != "RGBA":
                    im = im.convert("RGBA")
                rgb_im.paste(im, mask=im.split()[3])
                buf = io.BytesIO()
                rgb_im.save(buf, format="PNG")
                prepared_inputs.append(buf.getvalue())
            else:
                prepared_inputs.append(img_path.read_bytes())

    if not prepared_inputs:
        print("[警告] 有効な画像ファイルが見つからないため、PDF生成をスキップします。")
        return

    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    new_pdf_bytes = img2pdf.convert(prepared_inputs)

    if append_to_existing_pdf and output_pdf_path.exists():
        print(f"  -> 既存のPDF ({output_pdf_path.name}) の末尾に今回の {len(prepared_inputs)} ページを追加結合しています...")
        merged_bytes = append_pdf_bytes_to_existing_pdf(output_pdf_path, new_pdf_bytes)
        if merged_bytes is not None:
            output_pdf_path.write_bytes(merged_bytes)
            print(f"  -> 既存PDFへの追記結合完了: {output_pdf_path}")
            return
        else:
            backup_path = output_pdf_path.with_name(output_pdf_path.stem + "_append_part.pdf")
            backup_path.write_bytes(new_pdf_bytes)
            print(
                "  [!] 警告: 既存PDFファイル同士の直接結合には 'pypdf' ライブラリが必要です（pip install pypdf）。\n"
                f"      既存PDFを保護するため、今回の追加分は別ファイルとして保存しました: {backup_path}\n"
                "      ※ 一時画像フォルダ (temp_pages) を使った続きからの結合は追加ライブラリ不要で動作します。"
            )
            return

    output_pdf_path.write_bytes(new_pdf_bytes)
    print(f"  -> PDF出力完了: {output_pdf_path} ({len(prepared_inputs)} ページ)")


def save_session_regions(
    temp_dir_path: Path,
    output_dir: Path,
    capture_rect: Dict[str, int],
    click_rect: Optional[Dict[str, int]],
) -> None:
    """
    選択されたスクリーンショット範囲（兼 変更点の確認範囲）・クリック位置をJSONファイルに保存し、
    次回実行時に前回実行の枠をそのまま使えるようにする。
    """
    import json

    data = {
        "capture_rect": capture_rect,
        "click_rect": click_rect,
    }
    json_text = json.dumps(data, ensure_ascii=False, indent=2)
    script_dir = Path(__file__).resolve().parent
    for target_path in (
        temp_dir_path / "session_regions.json",
        output_dir / ".last_session_regions.json",
        script_dir / ".last_session_regions.json",
    ):
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(json_text, encoding="utf-8")
        except Exception:
            pass


def load_session_regions(temp_dir_path: Path, output_dir: Path) -> Optional[Dict[str, Any]]:
    """前回保存された枠設定（capture_rect, click_rect）を読み込む。"""
    import json

    script_dir = Path(__file__).resolve().parent
    for candidate in (
        temp_dir_path / "session_regions.json",
        output_dir / ".last_session_regions.json",
        script_dir / ".last_session_regions.json",
    ):
        try:
            if candidate.is_file():
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("capture_rect"), dict):
                    return data
        except Exception:
            continue
    return None


def cleanup_temp_images(temp_dir_path: Path, captured_files: List[Path]) -> None:
    """
    一時フォルダ（temp_pages/）内の画像ファイルを削除する。
    """
    print(f"\n[7] 一時画像フォルダのクリーンアップを実行しています ({temp_dir_path})...")
    removed_count = 0
    for f in captured_files:
        try:
            if f.exists():
                f.unlink()
                removed_count += 1
        except Exception as exc:
            print(f"  [警告] ファイル削除失敗 ({f.name}): {exc}")

    # temp_pages 内のセッションメタデータも削除して空フォルダ消去可能にする
    session_meta = temp_dir_path / "session_regions.json"
    try:
        if session_meta.exists():
            session_meta.unlink()
    except Exception:
        pass

    try:
        if temp_dir_path.exists() and not any(temp_dir_path.iterdir()):
            temp_dir_path.rmdir()
            print(f"  -> 一時画像 {removed_count} 枚および空フォルダを削除しました。")
        else:
            print(f"  -> 一時画像 {removed_count} 枚を削除しました。")
    except Exception:
        print(f"  -> 一時画像 {removed_count} 枚を削除しました。")


# ==============================================================================
# 7. 複数タブの事前一括設定 ＆ タブ順自動実行
# ==============================================================================
def prepare_tab_resume_or_output_state(
    tab_idx: int,
    total_tabs: int,
    temp_dir_path: Path,
    pdf_output_path: Path,
    delete_temp_images: bool,
) -> Optional[Dict[str, Any]]:
    """
    指定タブの一時画像フォルダ・出力PDFの存在状態を確認し、再開・追記設定を返す。
    既存画像のみで即座にPDF生成して完了した場合は None を返す。
    """
    temp_dir_path.mkdir(parents=True, exist_ok=True)
    existing_files, existing_max_idx = scan_existing_temp_images(temp_dir_path)
    captured_files: List[Path] = []
    start_page_index = 1
    skip_initial_page_capture = False
    append_to_existing_pdf = False

    tab_label = f"【タブ {tab_idx} / {total_tabs}】" if total_tabs > 1 else ""

    if existing_files:
        print("\n" + "=" * 70)
        print(f" {tab_label}【既存の一時画像の検出（続きから再開・結合）】")
        print(
            f"  一時画像フォルダ ({temp_dir_path.name}) 内に既存のキャプチャ画像が {len(existing_files)} 枚 "
            f"（最終: {existing_files[-1].name}）見つかりました。"
        )
        print("  処理方法を選択してください:")
        print(
            f"    [1] 続きからキャプチャを追加し、既存画像と合わせて1つのPDFに結合する "
            f"（page_{existing_max_idx + 1:04d}.png から再開） [デフォルト]"
        )
        print(f"    [2] 追加キャプチャは行わず、既存の {len(existing_files)} 枚の画像だけで今すぐPDFを生成する")
        print("    [3] 既存の一時画像をすべて削除して、最初から（page_0001.png から）新規に開始する")
        print("=" * 70)

        resume_choice = input("  選択 (1 / 2 / 3) [デフォルト: 1]: ").strip()
        if resume_choice == "2":
            build_pdf_from_images(existing_files, pdf_output_path, append_to_existing_pdf=False)
            if delete_temp_images:
                cleanup_temp_images(temp_dir_path, existing_files)
            else:
                print(f"\n[7] 一時画像は保持されました: {temp_dir_path}")
            print(f"  -> {tab_label}既存の一時画像からのPDF結合が完了しました。")
            return None
        elif resume_choice == "3":
            print("  -> 既存の一時画像を削除して新規に開始します...")
            cleanup_temp_images(temp_dir_path, existing_files)
            temp_dir_path.mkdir(parents=True, exist_ok=True)
            captured_files = []
            start_page_index = 1
        else:
            captured_files = list(existing_files)
            start_page_index = existing_max_idx + 1
            print(f"\n  -> 続き（page_{start_page_index:04d}.png）からキャプチャを追加します。")
            print("     対象タブで開始時に表示しているページについて選択してください:")
            print(
                f"       [1] これからキャプチャする「続きのページ」を表示している "
                f"（最初の画面を page_{start_page_index:04d}.png として保存） [デフォルト]"
            )
            print(
                f"       [2] 前回最後にキャプチャしたページ（{existing_files[-1].name}）を表示している "
                f"（最初に1ページ送ってから page_{start_page_index:04d}.png として保存）"
            )
            first_page_mode = input("     選択 (1 / 2) [デフォルト: 1]: ").strip()
            if first_page_mode == "2":
                skip_initial_page_capture = True

    elif pdf_output_path.exists():
        print("\n" + "=" * 70)
        print(f" {tab_label}【既存PDFファイルの検出】: {pdf_output_path.name}")
        print("  指定された出力PDFファイルが既に存在します。処理方法を選択してください:")
        print("    [1] 既存PDFの末尾に、今回キャプチャするページを追加結合する（要 pypdf） [デフォルト]")
        print("    [2] 既存PDFを上書きして、今回のキャプチャ分だけで新規作成する")
        print("=" * 70)
        pdf_mode = input("  選択 (1 / 2) [デフォルト: 1]: ").strip()
        if pdf_mode in ("", "1"):
            append_to_existing_pdf = True

    return {
        "captured_files": captured_files,
        "start_page_index": start_page_index,
        "skip_initial_page_capture": skip_initial_page_capture,
        "append_to_existing_pdf": append_to_existing_pdf,
    }


def configure_tab_targets_in_advance(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    実行開始前に全タブ分（1〜total_tabs）の以下を順番に事前登録する:
      - 対象ブラウザウィンドウ
      - タブバー上のクリック位置（複数タブ時：クリックで実際にそのタブへ切り替え）
      - そのタブ個別のキャプチャ枠（赤枠）およびクリック送り位置（パターンA/C時）
    """
    total_tabs: int = config["total_tabs"]
    need_click_area = config["page_turn_mode"] in ("A", "C")

    tab_tasks: List[Dict[str, Any]] = []
    last_target_win: Optional[Dict[str, Any]] = None
    last_capture_rect: Optional[Dict[str, int]] = None
    last_click_rect: Optional[Dict[str, int]] = None

    for tab_idx in range(1, total_tabs + 1):
        tab_output_dir: Path = config["output_dirs"][tab_idx - 1]
        pdf_output_path: Path = config["pdf_output_paths"][tab_idx - 1]
        temp_dir_path: Path = config["temp_dir_paths"][tab_idx - 1]

        if total_tabs > 1:
            print("\n" + "#" * 70)
            print(f" 【タブ {tab_idx} / {total_tabs} の事前設定】 保存先: {pdf_output_path}")
            print("#" * 70)

        resume_state = prepare_tab_resume_or_output_state(
            tab_idx=tab_idx,
            total_tabs=total_tabs,
            temp_dir_path=temp_dir_path,
            pdf_output_path=pdf_output_path,
            delete_temp_images=config["delete_temp_images"],
        )
        if resume_state is None:
            # 既存画像のみでPDF生成完了済み
            continue

        # (1) 対象ブラウザウィンドウの選択
        if last_target_win is None:
            target_win = select_running_browser_window()
        else:
            win_ans = input(
                f"\n>>> タブ {tab_idx} の対象ブラウザウィンドウは、前のタブと同じ\n"
                f"    「({last_target_win['process']}) {last_target_win['title']}」でよろしいですか？\n"
                "    [Y / Enter: 同じウィンドウ内の別タブ  /  W: 別のウィンドウを選択]: "
            ).strip().lower()
            if win_ans in ("w", "window", "n", "no"):
                target_win = select_running_browser_window()
            else:
                target_win = last_target_win
                activate_browser_window(target_win["hwnd"], wait_after_sec=0.3)

        last_target_win = target_win
        hwnd: int = target_win["hwnd"]

        # (2) タブバー上のクリック位置登録（複数タブ時）＆ 画面のタブ切り替え
        tab_click_rect: Optional[Dict[str, int]] = None
        if total_tabs > 1:
            tab_click_rect = select_tab_click_position_on_screen(
                hwnd=hwnd,
                tab_idx=tab_idx,
                total_tabs=total_tabs,
            )

        # (3) このタブのキャプチャ枠（赤枠）の設定
        reused_regions = False
        capture_rect: Dict[str, int] = {}
        click_rect: Optional[Dict[str, int]] = None

        # 「全タブで同じ枠にする (share_capture_rect=True)」かつ2タブ目以降の場合は、タブ1の枠をそのまま自動適用
        if tab_idx >= 2 and config.get("share_capture_rect", True) and last_capture_rect is not None:
            capture_rect = dict(last_capture_rect)
            click_rect = dict(last_click_rect) if last_click_rect is not None else None
            reused_regions = True
            save_session_regions(
                temp_dir_path=temp_dir_path,
                output_dir=tab_output_dir,
                capture_rect=capture_rect,
                click_rect=click_rect,
            )
            print(
                f"  -> [共通枠を自動適用] タブ 1 と同じキャプチャ枠 "
                f"(x={capture_rect['x']}, y={capture_rect['y']}, 幅={capture_rect['width']}, 高さ={capture_rect['height']}) を設定しました。"
            )

        # 参照可能な前回枠（タブ1なら前回セッション保存枠、タブ2以降の個別設定モードなら直前のタブの枠）
        candidate_cap: Optional[Dict[str, int]] = None
        candidate_clk: Optional[Dict[str, int]] = None
        if not reused_regions:
            if tab_idx >= 2 and last_capture_rect is not None:
                candidate_cap = last_capture_rect
                candidate_clk = last_click_rect
                source_label = f"直前のタブ（タブ {tab_idx - 1}）"
            else:
                saved_regions = load_session_regions(temp_dir_path, tab_output_dir)
                if saved_regions is not None:
                    candidate_cap = saved_regions.get("capture_rect")
                    candidate_clk = saved_regions.get("click_rect")
                    source_label = "前回実行時"
                else:
                    source_label = ""

            can_reuse = isinstance(candidate_cap, dict) and (not need_click_area or isinstance(candidate_clk, dict))
            if can_reuse and candidate_cap is not None:
                print("\n" + "-" * 70)
                print(f" 【{source_label}の枠（範囲設定）の参照】")
                print(
                    f"  ・スクリーンショット範囲（赤枠・変更点の確認範囲）: "
                    f"x={candidate_cap['x']}, y={candidate_cap['y']}, 幅={candidate_cap['width']}, 高さ={candidate_cap['height']}"
                )
                if need_click_area and candidate_clk:
                    print(
                        f"  ・ページ送りクリック位置（青枠）                  : "
                        f"({candidate_clk['center_x']}, {candidate_clk['center_y']})"
                    )
                print("-" * 70)

                if tab_idx == 1:
                    reuse_ans = input(
                        f"\n>>> {source_label}の枠をそのまま使いますか？\n"
                        "    [Y / Enter: そのまま使う（枠の確認へ進む）  /  N: 新しく範囲を選択し直す  /  C: キャンセル終了]: "
                    ).strip().lower()
                    want_reuse = reuse_ans in ("", "y", "yes")
                else:
                    reuse_ans = input(
                        f"\n>>> タブ {tab_idx} / {total_tabs} のキャプチャ枠を設定します:\n"
                        f"    [N / Enter: タブ {tab_idx} 用に新しく枠をドラッグ指定する  /  Y: {source_label}の枠をそのまま使う（枠の確認へ進む）  /  C: キャンセル終了]: "
                    ).strip().lower()
                    want_reuse = reuse_ans in ("y", "yes")

                if reuse_ans in ("c", "cancel"):
                    print("  -> ユーザーにより実行がキャンセルされました。終了します。")
                    sys.exit(0)
                elif want_reuse:
                    use_clk = candidate_clk if need_click_area else None
                    check_status = confirm_previous_regions_on_screen(
                        hwnd=hwnd,
                        capture_rect=candidate_cap,
                        click_rect=use_clk,
                        tab_idx=tab_idx,
                        total_tabs=total_tabs,
                    )
                    if check_status == "cancel":
                        print("  -> ユーザーにより実行がキャンセルされました。終了します。")
                        sys.exit(0)
                    elif check_status == "ok":
                        capture_rect = dict(candidate_cap)
                        click_rect = dict(use_clk) if use_clk is not None else None
                        reused_regions = True
                        save_session_regions(
                            temp_dir_path=temp_dir_path,
                            output_dir=tab_output_dir,
                            capture_rect=capture_rect,
                            click_rect=click_rect,
                        )
                        print(f"  -> タブ {tab_idx} の枠確認が完了しました。")

        if not reused_regions:
            capture_rect, click_rect = select_regions_on_screen(
                hwnd=hwnd,
                page_turn_mode=config["page_turn_mode"],
                tab_idx=tab_idx,
                total_tabs=total_tabs,
            )
            save_session_regions(
                temp_dir_path=temp_dir_path,
                output_dir=tab_output_dir,
                capture_rect=capture_rect,
                click_rect=click_rect,
            )

        last_capture_rect = capture_rect
        last_click_rect = click_rect

        tab_tasks.append(
            {
                "tab_idx": tab_idx,
                "hwnd": hwnd,
                "window_title": target_win["title"],
                "window_process": target_win["process"],
                "tab_click_rect": tab_click_rect,
                "capture_rect": capture_rect,
                "click_rect": click_rect,
                "output_dir": tab_output_dir,
                "pdf_output_path": pdf_output_path,
                "temp_dir_path": temp_dir_path,
                "captured_files": resume_state["captured_files"],
                "start_page_index": resume_state["start_page_index"],
                "skip_initial_page_capture": resume_state["skip_initial_page_capture"],
                "append_to_existing_pdf": resume_state["append_to_existing_pdf"],
            }
        )

    # 複数タブの場合は全タブの事前設定一覧を表示して最終開始確認を行う
    if len(tab_tasks) > 1:
        print("\n" + "=" * 70)
        print(f" 【全 {len(tab_tasks)} タブの事前設定完了・実行前確認】")
        for t in tab_tasks:
            cap = t["capture_rect"]
            t_clk = t["tab_click_rect"]
            tab_pos_str = f"({t_clk['center_x']}, {t_clk['center_y']})" if t_clk else "現在の表示"
            print(
                f"  ・タブ {t['tab_idx']}: 保存先={t['pdf_output_path']} | "
                f"タブ座標={tab_pos_str} | "
                f"枠=(x={cap['x']}, y={cap['y']}, 幅={cap['width']}, 高さ={cap['height']})"
            )
        print("=" * 70)
        final_confirm = input(
            f"\n>>> 全 {len(tab_tasks)} タブの事前設定が完了しました。タブ 1 から順番に連続キャプチャを開始しますか？\n"
            "    [Y / Enter: 連続実行開始  /  N: キャンセルして終了]: "
        ).strip().lower()
        if final_confirm in ("n", "no", "c", "cancel"):
            print("  -> ユーザーにより実行がキャンセルされました。終了します。")
            sys.exit(0)

    return tab_tasks


def execute_single_tab_capture(
    task: Dict[str, Any],
    config: Dict[str, Any],
    total_tabs: int,
) -> Dict[str, Any]:
    """
    事前設定された1つのタブ（またはスプレッドシートの1行分）について、対象ウィンドウのアクティブ化＆
    タブクリック切り替え（初回のみ）を行い、最終ページまでキャプチャしてPDF出力・一時画像クリーンアップを実行する。

    戻り値 (Dict):
      - continue_next : 次のタブ/行の処理を続行するか
      - completed     : キャプチャが完了しPDF出力まで正常に終えたか（ステータス更新の判定用）
      - normal_finished: 最終ページ自動判定で完了したか
      - pdf_created   : PDFファイルが生成されたか
      - captured_count: キャプチャした総ページ数
    """
    tab_idx: int = task["tab_idx"]
    hwnd: int = task["hwnd"]
    tab_click_rect: Optional[Dict[str, int]] = task["tab_click_rect"]
    capture_rect: Dict[str, int] = task["capture_rect"]
    click_rect: Optional[Dict[str, int]] = task["click_rect"]
    pdf_output_path: Path = task["pdf_output_path"]
    temp_dir_path: Path = task["temp_dir_path"]
    captured_files: List[Path] = task["captured_files"]
    start_page_index: int = task["start_page_index"]
    skip_initial_page_capture: bool = task["skip_initial_page_capture"]
    append_to_existing_pdf: bool = task["append_to_existing_pdf"]
    skip_tab_switch_wait: bool = bool(task.get("skip_tab_switch_wait", False))

    temp_dir_path.mkdir(parents=True, exist_ok=True)
    tab_header = task.get("display_label") or (f"【タブ {tab_idx} / {total_tabs}】" if total_tabs > 1 else "")

    print("\n" + "=" * 70)
    print(f" [5] {tab_header}自動ページめくり＆キャプチャを開始します -> 出力先: {pdf_output_path}")
    print("  ※ 処理途中でキャンセル（一時停止）する方法:")
    print("     ・キーボードの [Esc] キーを押す（ブラウザが最前面のままでも即座に反応します）")
    print("     ・またはマウスカーソルを画面の左上隅 (0, 0) に移動する")
    print("     ・またはターミナル上で [Ctrl+C] を押す")
    print("=" * 70)

    # このタブの開始時に1回だけブラウザウィンドウをアクティブ化し、登録されたタブ座標をクリックして切り替える
    activate_browser_window(hwnd, wait_after_sec=0.4)
    if tab_click_rect is not None:
        print(
            f"  -> {tab_header}登録されたタブ位置 ({tab_click_rect['center_x']}, {tab_click_rect['center_y']}) "
            f"をクリックして対象タブへ切り替えています（切替後 {TAB_SWITCH_WAIT_SEC:.1f} 秒待機）..."
        )
        click_screen_position(
            x=tab_click_rect["center_x"],
            y=tab_click_rect["center_y"],
            capture_rect=capture_rect,
            restore_cursor=False,
        )
        move_cursor_outside_rect(capture_rect, avoid_tab_bar=True)
        time.sleep(TAB_SWITCH_WAIT_SEC)
    elif tab_idx >= 2 and not skip_tab_switch_wait:
        print(
            f"  -> {tab_header}対象ウィンドウへ切り替えました（安定のため {TAB_SWITCH_WAIT_SEC:.1f} 秒待機）..."
        )
        move_cursor_outside_rect(capture_rect, avoid_tab_bar=True)
        time.sleep(TAB_SWITCH_WAIT_SEC)
    else:
        move_cursor_outside_rect(capture_rect, avoid_tab_bar=True)
        time.sleep(0.15)

    reset_cancel_key_state()

    current_capture_img = grab_rect_image(capture_rect)

    if skip_initial_page_capture:
        page_index = start_page_index - 1
        print(f"  {tab_header}[再開モード] 現在のページは前回取得済みのためスキップし、次ページへ送ってから保存を開始します...")
    else:
        page_index = start_page_index
        first_save_img = current_capture_img
        if config["stamp_page_number"]:
            printed_num = config["stamp_start_num"] + (page_index - 1)
            first_save_img = stamp_page_number_on_image(first_save_img, printed_num, config["stamp_style"])

        first_img_path = temp_dir_path / f"page_{page_index:04d}.png"
        first_save_img.save(first_img_path, format="PNG")
        captured_files.append(first_img_path)
        print(f"  {tab_header}[保存完了] {first_img_path.name} (初期ページキャプチャ)")

    should_build_pdf = True
    force_delete_temp: Optional[bool] = None
    continue_next_tabs = True
    normal_finished = False
    completed_for_status = False
    consecutive_no_change = 0

    while True:
        try:
            check_cancel_requested()

            # ページ送り実行（A/C: 指定座標クリック / D: エンターキー / E: Ctrl+右矢印キー / B: 右矢印キー）
            perform_page_turn(
                page_turn_mode=config["page_turn_mode"],
                capture_rect=capture_rect,
                click_rect=click_rect,
            )

            next_capture_img = wait_for_page_turn_and_render_complete(
                capture_rect=capture_rect,
                prev_capture_img=current_capture_img,
                timeout_sec=config["timeout_sec"],
                stabilize_wait_sec=config["stabilize_wait_sec"],
            )

            if next_capture_img is None:
                consecutive_no_change += 1
                if consecutive_no_change < MAX_CONSECUTIVE_NO_CHANGE_ATTEMPTS:
                    print(
                        f"  {tab_header}[再試行 {consecutive_no_change}/{MAX_CONSECUTIVE_NO_CHANGE_ATTEMPTS}] "
                        f"{config['timeout_sec']:.1f}秒間 画面（赤枠）の変化が検知されませんでした。"
                        "次ページへの遷移アクションを再実行します..."
                    )
                    continue

                print(
                    f"\n  {tab_header}[終了判定] 次ページへの遷移アクションを {MAX_CONSECUTIVE_NO_CHANGE_ATTEMPTS} 回連続で実行しても"
                    "スクリーンショット範囲（赤枠）に変化がありませんでした。"
                    "最終ページに到達したと判断し、このタブのキャプチャを完了します。"
                )
                normal_finished = True
                completed_for_status = True
                break

            consecutive_no_change = 0
            current_capture_img = next_capture_img

            page_index += 1
            save_img = current_capture_img
            if config["stamp_page_number"]:
                printed_num = config["stamp_start_num"] + (page_index - 1)
                save_img = stamp_page_number_on_image(save_img, printed_num, config["stamp_style"])

            img_path = temp_dir_path / f"page_{page_index:04d}.png"
            save_img.save(img_path, format="PNG")
            captured_files.append(img_path)
            print(f"  {tab_header}[保存完了] {img_path.name} (ページ更新検知)")

        except (UserCancelRequested, KeyboardInterrupt) as cancel_exc:
            print(f"\n  {tab_header}[一時停止] 中断操作を検知しました ({cancel_exc})。確認ダイアログを表示します...")
            action = prompt_mid_process_cancel_dialog(
                captured_count=len(captured_files),
                tab_idx=tab_idx,
                total_tabs=total_tabs,
            )

            if action == "resume":
                print("  -> 自動キャプチャを再開します...")
                consecutive_no_change = 0
                move_cursor_outside_rect(capture_rect)
                reset_cancel_key_state()
                continue
            elif action == "save_pdf_next":
                print(f"  -> このタブを取得済み {len(captured_files)} ページでPDF化し、次へ進みます。")
                should_build_pdf = True
                completed_for_status = True
                continue_next_tabs = True
                break
            elif action in ("save_pdf", "save_pdf_stop_all"):
                print(f"  -> ここまでに取得した全 {len(captured_files)} ページでPDFを生成して全処理を終了します。")
                should_build_pdf = True
                completed_for_status = False
                continue_next_tabs = False
                break
            elif action == "abort_clean":
                print("  -> PDFを作成せず完全にキャンセルします（一時画像も削除します）。")
                should_build_pdf = False
                force_delete_temp = True
                completed_for_status = False
                continue_next_tabs = False
                break
            elif action == "abort_keep":
                print("  -> PDFを作成せずキャンセルします（一時画像は保持します）。")
                should_build_pdf = False
                force_delete_temp = False
                completed_for_status = False
                continue_next_tabs = False
                break

    # PDF結合・後処理
    pdf_created = False
    if captured_files and should_build_pdf:
        build_pdf_from_images(
            captured_files,
            pdf_output_path,
            append_to_existing_pdf=append_to_existing_pdf,
        )
        pdf_created = pdf_output_path.exists()

    do_cleanup = force_delete_temp if force_delete_temp is not None else config["delete_temp_images"]
    if captured_files:
        if do_cleanup:
            cleanup_temp_images(temp_dir_path, captured_files)
        else:
            print(f"\n[7] {tab_header}一時画像は保持されました: {temp_dir_path}")

    return {
        "continue_next": continue_next_tabs,
        "completed": bool(completed_for_status and pdf_created),
        "normal_finished": normal_finished,
        "pdf_created": pdf_created,
        "captured_count": len(captured_files),
    }


# ==============================================================================
# 8. テキストファイル連携モード（ヘッダなし タイトル<TAB>リンク 一覧から自動巡回）
# ==============================================================================
def sanitize_folder_name(raw_title: str, fallback: str) -> str:
    """
    タイトル文字列から Windows のフォルダ名として安全な文字列を作成する。
    禁止文字 (\\ / : * ? \" < > | および制御文字) を '_' に置換し、前後の空白や末尾ドットを除去する。
    """
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\r\n]+', "_", raw_title.strip())
    cleaned = cleaned.strip(" .　\t")
    if not cleaned:
        return fallback
    # Windows 予約デバイス名回避
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if cleaned.upper() in reserved:
        cleaned = f"_{cleaned}"
    return cleaned


def build_pdf_filename_from_folder(folder_path: Path) -> str:
    """保存先フォルダ名から出力PDFファイル名（スペースを '_' に置換 + .pdf）を生成する。"""
    raw_folder_name = folder_path.name.strip()
    folder_base_name = re.sub(r"[ \u3000\t]+", "_", raw_folder_name)
    if not folder_base_name:
        folder_base_name = Path(DEFAULT_PDF_FILENAME).stem
    if folder_base_name.lower().endswith(".pdf"):
        folder_base_name = folder_base_name[:-4]
    return f"{folder_base_name}.pdf"


def select_link_list_text_file() -> Path:
    """
    tkinter.filedialog を表示し、タイトル<TAB>リンク 形式（ヘッダ行なし）のテキストファイルを選択させる。
    キャンセル時はターミナルでパス手動入力。
    """
    print("\n  ・リンク一覧テキストファイルの選択ダイアログを表示しています...")
    print("    ※ 形式: ヘッダ行なし / 各行「タイトル<TAB>リンク」")

    selected_file = ""
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected_file = filedialog.askopenfilename(
            title="タイトル<TAB>リンク 形式のテキストファイルを選択してください（ヘッダ行なし）",
            initialdir=os.getcwd(),
            filetypes=[
                ("テキスト / TSV ファイル", "*.txt;*.tsv"),
                ("すべてのファイル", "*.*"),
            ],
        )
        root.destroy()
    except Exception as exc:
        print(f"    [警告] GUIファイル選択ダイアログの表示に失敗しました ({exc})。")

    if selected_file:
        path = Path(selected_file).resolve()
        print(f"    -> 選択されたファイル: {path}")
        return path

    print("    -> ファイル選択ダイアログがキャンセルされました。")
    while True:
        manual_input = input(
            "    テキストファイルのパスを入力してください（中止する場合は C を入力）: "
        ).strip().strip('"').strip("'")
        if manual_input.lower() in ("c", "cancel", "q"):
            print("  -> キャンセルされました。終了します。")
            sys.exit(0)
        if manual_input:
            candidate = Path(manual_input).expanduser().resolve()
            if candidate.is_file():
                print(f"    -> 選択されたファイル: {candidate}")
                return candidate
            print(f"    [!] ファイルが見つかりません: {candidate}")


def read_text_file_with_fallback_encoding(file_path: Path) -> str:
    """UTF-8 (BOM対応) / CP932 (Shift_JIS) / UTF-16 の順でテキストファイルを読み込む。"""
    raw_bytes = file_path.read_bytes()
    for enc in ("utf-8-sig", "cp932", "utf-16", "utf-8"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def load_link_list_from_text_file(
    text_file_path: Path,
    base_output_dir: Path,
) -> List[Dict[str, Any]]:
    """
    ヘッダ行なし・タブ区切り（タイトル<TAB>リンク）のテキストファイルを読み込み、
    各行の保存先ローカルフォルダおよび出力PDFパスを決定して対象リストを返す。
    """
    content = read_text_file_with_fallback_encoding(text_file_path)
    lines = content.splitlines()

    items: List[Dict[str, Any]] = []
    skipped_invalid_lines: List[Tuple[int, str]] = []

    for row_num, raw_line in enumerate(lines, start=1):
        if not raw_line.strip():
            continue

        parts = raw_line.split("\t")
        if len(parts) < 2:
            skipped_invalid_lines.append((row_num, raw_line.strip()))
            continue

        title_val = parts[0].strip()
        link_val = parts[1].strip()
        if not link_val:
            skipped_invalid_lines.append((row_num, raw_line.strip()))
            continue

        url = link_val
        if not url.startswith(("http://", "https://", "file://")):
            url = "https://" + url

        folder_name = sanitize_folder_name(title_val, fallback=f"row_{row_num:03d}")
        target_dir = (base_output_dir / folder_name).resolve()
        pdf_name = build_pdf_filename_from_folder(target_dir)
        pdf_path = target_dir / pdf_name

        items.append(
            {
                "row_num": row_num,
                "title": title_val or folder_name,
                "url": url,
                "output_dir": target_dir,
                "pdf_output_path": pdf_path,
            }
        )

    print("\n" + "-" * 70)
    print(f" 【テキストファイル読み込み結果】: {text_file_path.name}")
    print(f"  ・読み込み件数          : {len(items)} 件（ヘッダ行なし / タイトル<TAB>リンク）")
    if skipped_invalid_lines:
        print(f"  ・形式不正スキップ      : {len(skipped_invalid_lines)} 行")
        for r_no, sample in skipped_invalid_lines[:5]:
            short_sample = sample[:45] + ("..." if len(sample) > 45 else "")
            print(f"      [警告] 行 {r_no}: タブ区切りまたはリンクが空です -> {short_sample}")

    for idx, item in enumerate(items[:10], start=1):
        exists_mark = " [PDF既存]" if item["pdf_output_path"].exists() else ""
        print(
            f"    [{idx}] 行{item['row_num']} | フォルダ={item['output_dir'].name} | "
            f"PDF={item['pdf_output_path'].name}{exists_mark}"
        )
    if len(items) > 10:
        print(f"    ... 他 {len(items) - 10} 件")
    print("-" * 70)

    # 既に同名の出力PDFが存在する行がある場合、スキップするか再キャプチャ（上書き）するかを確認
    existing_pdf_items = [it for it in items if it["pdf_output_path"].exists()]
    if existing_pdf_items:
        skip_ans = input(
            f"\n>>> 既にPDFファイルが存在する行が {len(existing_pdf_items)} 件あります。\n"
            "    既存PDFのある行はスキップして未作成の行のみ処理しますか？ (Y/n) [デフォルト: Y(スキップ)]: "
        ).strip().lower()
        if skip_ans not in ("n", "no"):
            items = [it for it in items if not it["pdf_output_path"].exists()]
            print(f"  -> 既存PDFのある {len(existing_pdf_items)} 件をスキップしました（残り処理対象: {len(items)} 件）。")

    return items


def open_url_in_new_browser_tab(hwnd: int, url: str, load_wait_sec: float = 0.0) -> None:
    """
    対象ブラウザウィンドウをアクティブ化し、
    新しいタブ（Ctrl+T）を開いてアドレスバーへ URL を貼り付け・移動する。
    """
    activate_browser_window(hwnd, wait_after_sec=0.35)
    send_escape_key()
    time.sleep(0.08)
    send_ctrl_key(VK_T)
    time.sleep(0.45)
    send_ctrl_key(VK_L)
    time.sleep(0.10)
    set_clipboard_text(url)
    time.sleep(0.05)
    send_ctrl_key(VK_V)
    time.sleep(0.12)
    send_enter_key()

    if load_wait_sec > 0:
        print(f"  -> ページの初期読み込みを待機しています ({load_wait_sec:.1f} 秒)...")
        reset_cancel_key_state()
        sleep_interruptible(load_wait_sec)


def close_current_browser_tab(hwnd: int) -> None:
    """
    現在表示中の書籍ページタブを Ctrl+W で閉じ、タブ切替安定のため待機する。
    """
    activate_browser_window(hwnd, wait_after_sec=0.35)
    print(f"  -> キャプチャ済みページタブを閉じています（{TAB_SWITCH_WAIT_SEC:.1f} 秒待機）...")
    send_ctrl_key(VK_W)
    time.sleep(TAB_SWITCH_WAIT_SEC)


def prompt_batch_capture_settings(current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    テキストファイル連携モードの全行に適用するキャプチャパラメータを対話設定する。
    """
    cur = current or {}
    cur_temp = cur.get("temp_subdir_name", DEFAULT_TEMP_DIRNAME)
    cur_mode = cur.get("page_turn_mode", "E")
    cur_timeout = cur.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
    cur_stabilize = cur.get("stabilize_wait_sec", DEFAULT_STABILIZE_WAIT_SEC)
    cur_load_wait = cur.get("page_load_wait_sec", DEFAULT_PAGE_LOAD_WAIT_SEC)
    cur_stamp = cur.get("stamp_page_number", False)
    cur_stamp_style = cur.get("stamp_style", "margin_center")
    cur_stamp_start = cur.get("stamp_start_num", 1)
    cur_delete_temp = cur.get("delete_temp_images", True)

    print("\n[パラメータ設定] 全行に共通適用するキャプチャ設定を入力してください")

    # 一時画像サブフォルダ名
    temp_in = input(
        f"  ・一時画像サブフォルダ名を入力してください [デフォルト: {cur_temp}]: "
    ).strip().strip('"').strip("'")
    temp_subdir_name = temp_in if temp_in else cur_temp

    # ページ送り方式
    print("\n  ・ページ送り方式を選択してください（全行共通）:")
    print("      [A] パターンA（UIボタンクリック）    : 画面上の「Next page / 次へ」等のボタン位置をクリック")
    print("      [B] パターンB（右矢印キー）          : キーボードの右矢印キー（ArrowRight）を押下")
    print("      [C] パターンC（特定エリアのクリック）: ページの端や任意の指定エリアをクリックしてページ送り")
    print("      [D] パターンD（エンターキー）        : キーボードのエンターキー（Enter）を押下")
    print("      [E] パターンE（Ctrl + 右矢印キー）   : キーボードの Ctrl + 右矢印キー（Ctrl+ArrowRight）を押下")
    while True:
        mode_in = input(f"    選択 (A / B / C / D / E) [デフォルト: {cur_mode}]: ").strip().upper()
        if not mode_in:
            page_turn_mode = cur_mode
            break
        elif mode_in in ("A", "1"):
            page_turn_mode = "A"
            break
        elif mode_in in ("B", "2"):
            page_turn_mode = "B"
            break
        elif mode_in in ("C", "3"):
            page_turn_mode = "C"
            break
        elif mode_in in ("D", "4"):
            page_turn_mode = "D"
            break
        elif mode_in in ("E", "5"):
            page_turn_mode = "E"
            break
        print("    [!] 'A'、'B'、'C'、'D'、または 'E' を入力してください。")

    # 変化の最大待ち時間
    while True:
        t_in = input(
            f"\n  ・切り替わりの変化の最大待ち時間（秒）を入力してください [デフォルト: {cur_timeout:.1f}]: "
        ).strip()
        if not t_in:
            timeout_sec = cur_timeout
            break
        try:
            val = float(t_in)
            if val > 0:
                timeout_sec = val
                break
            print("    [!] 0より大きい秒数を入力してください。")
        except ValueError:
            print("    [!] 数値を入力してください。")

    # 切り替わり後の安定待ち時間
    while True:
        s_in = input(
            f"  ・ページ切り替わり後の安定待ち時間（秒）を入力してください [デフォルト: {cur_stabilize:.1f}]: "
        ).strip()
        if not s_in:
            stabilize_wait_sec = cur_stabilize
            break
        try:
            val = float(s_in)
            if val >= 0.2:
                stabilize_wait_sec = val
                break
            print("    [!] 0.2以上の秒数を入力してください（例: 2.0 または 1.2）。")
        except ValueError:
            print("    [!] 数値を入力してください（例: 2.0 または 1.2）。")

    # リンクを開いてからキャプチャ開始までの読み込み待ち時間
    while True:
        l_in = input(
            f"  ・リンクを新タブで開いた後の初期読み込み待ち時間（秒）を入力してください [デフォルト: {cur_load_wait:.1f}]: "
        ).strip()
        if not l_in:
            page_load_wait_sec = cur_load_wait
            break
        try:
            val = float(l_in)
            if val >= 0.5:
                page_load_wait_sec = val
                break
            print("    [!] 0.5以上の秒数を入力してください（例: 5.0）。")
        except ValueError:
            print("    [!] 数値を入力してください（例: 5.0）。")

    # ページ番号印字
    stamp_default_str = "Y/n" if cur_stamp else "y/N"
    stamp_default_label = "Y(入れる)" if cur_stamp else "N(入れない)"
    stamp_in = input(
        f"\n  ・出力するページ（PDF）にページ番号を印字して入れますか？ ({stamp_default_str}) [デフォルト: {stamp_default_label}]: "
    ).strip().lower()
    if not stamp_in:
        stamp_page_number = cur_stamp
    else:
        stamp_page_number = stamp_in in ("y", "yes")

    stamp_style = cur_stamp_style
    stamp_start_num = cur_stamp_start
    if stamp_page_number:
        print("       ページ番号の印字スタイルを選択してください:")
        print("         [1] 下部に余白を追加して中央に印字（本文に被らない・推奨）")
        print("         [2] 下部に余白を追加して左右交互（奇数:左 / 偶数:右）に印字")
        print("         [3] 画像内の下部中央に直接印字（余白追加なし）")
        style_choice = input("       選択 (1 / 2 / 3) [デフォルト: 1]: ").strip()
        if style_choice == "2":
            stamp_style = "margin_alternating"
        elif style_choice == "3":
            stamp_style = "overlay_center"
        else:
            stamp_style = "margin_center"

        start_num_str = input(f"       開始ページ番号を入力してください [デフォルト: {cur_stamp_start}]: ").strip()
        if start_num_str.isdigit():
            stamp_start_num = int(start_num_str)

    # 一時画像削除
    del_default_str = "Y/n" if cur_delete_temp else "y/N"
    del_default_label = "Y(削除)" if cur_delete_temp else "N(保持)"
    del_in = input(
        f"\n  ・PDF化完了後、一時画像（{temp_subdir_name}内）を削除しますか？ ({del_default_str}) [デフォルト: {del_default_label}]: "
    ).strip().lower()
    if not del_in:
        delete_temp_images = cur_delete_temp
    else:
        delete_temp_images = del_in not in ("n", "no")

    return {
        "temp_subdir_name": temp_subdir_name,
        "page_turn_mode": page_turn_mode,
        "timeout_sec": timeout_sec,
        "stabilize_wait_sec": stabilize_wait_sec,
        "page_load_wait_sec": page_load_wait_sec,
        "stamp_page_number": stamp_page_number,
        "stamp_style": stamp_style,
        "stamp_start_num": stamp_start_num,
        "delete_temp_images": delete_temp_images,
    }


def select_or_confirm_batch_regions(
    hwnd: int,
    page_turn_mode: str,
    base_output_dir: Path,
    first_item: Dict[str, Any],
    temp_subdir_name: str,
) -> Tuple[Dict[str, int], Optional[Dict[str, int]]]:
    """
    1件目のサンプルページ上で全行共通のキャプチャ枠（赤枠）および必要時クリック位置（青枠）を設定・確認する。
    """
    need_click_area = page_turn_mode in ("A", "C")
    first_temp_dir = first_item["output_dir"] / temp_subdir_name

    saved_regions = load_session_regions(first_temp_dir, base_output_dir)
    if saved_regions is not None:
        cand_cap = saved_regions.get("capture_rect")
        cand_clk = saved_regions.get("click_rect")
        can_reuse = isinstance(cand_cap, dict) and (not need_click_area or isinstance(cand_clk, dict))
        if can_reuse and cand_cap is not None:
            print("\n" + "-" * 70)
            print(" 【前回実行時の枠（範囲設定）の参照】")
            print(
                f"  ・スクリーンショット範囲（赤枠・変更点の確認範囲）: "
                f"x={cand_cap['x']}, y={cand_cap['y']}, 幅={cand_cap['width']}, 高さ={cand_cap['height']}"
            )
            if need_click_area and cand_clk:
                print(
                    f"  ・ページ送りクリック位置（青枠）                  : "
                    f"({cand_clk['center_x']}, {cand_clk['center_y']})"
                )
            print("-" * 70)
            reuse_ans = input(
                "\n>>> 前回実行時の枠をそのまま使いますか？\n"
                "    [Y / Enter: そのまま使う（枠の確認へ進む）  /  N: 新しく範囲を選択し直す  /  C: キャンセル終了]: "
            ).strip().lower()
            if reuse_ans in ("c", "cancel"):
                print("  -> キャンセルされました。終了します。")
                sys.exit(0)
            if reuse_ans in ("", "y", "yes"):
                use_clk = cand_clk if need_click_area else None
                status = confirm_previous_regions_on_screen(
                    hwnd=hwnd,
                    capture_rect=cand_cap,
                    click_rect=use_clk,
                    tab_idx=1,
                    total_tabs=1,
                )
                if status == "cancel":
                    print("  -> キャンセルされました。終了します。")
                    sys.exit(0)
                if status == "ok":
                    save_session_regions(first_temp_dir, base_output_dir, cand_cap, use_clk)
                    return dict(cand_cap), (dict(use_clk) if use_clk is not None else None)

    cap, clk = select_regions_on_screen(
        hwnd=hwnd,
        page_turn_mode=page_turn_mode,
        tab_idx=1,
        total_tabs=1,
    )
    save_session_regions(first_temp_dir, base_output_dir, cap, clk)
    return cap, clk


def run_first_link_sample_simulation(
    hwnd: int,
    first_item: Dict[str, Any],
    base_output_dir: Path,
) -> Tuple[Dict[str, Any], Dict[str, int], Optional[Dict[str, int]], bool]:
    """
    テキストファイル内の1件目のリンクを新しいタブで開き、
    パラメータ設定・枠設定・サンプルページめくりシミュレーションを対話的に実施する。

    戻り値:
      (settings, capture_rect, click_rect, should_reopen_first_link)
    """
    print("\n" + "=" * 70)
    print(" 【サンプルシミュレーション準備】 1件目のリンクを開きます")
    print(f"  ・行番号  : {first_item['row_num']}")
    print(f"  ・タイトル: {first_item['title']}")
    print(f"  ・リンク  : {first_item['url']}")
    print("=" * 70)

    open_url_in_new_browser_tab(hwnd, first_item["url"], load_wait_sec=0.0)
    input(
        "\n>>> ブラウザの新しいタブで1件目のリンクを開きました。\n"
        "    書籍の1ページ目が完全に表示された状態（必要に応じてログインや表示倍率の調整後）で [Enter] を押してください: "
    )

    settings = prompt_batch_capture_settings()
    capture_rect, click_rect = select_or_confirm_batch_regions(
        hwnd=hwnd,
        page_turn_mode=settings["page_turn_mode"],
        base_output_dir=base_output_dir,
        first_item=first_item,
        temp_subdir_name=settings["temp_subdir_name"],
    )

    page_turned_in_simulation = False
    auto_run_next_sim = False

    while True:
        if not auto_run_next_sim:
            print("\n" + "-" * 70)
            print(" 【1件目のリンクでサンプルシミュレーション】")
            print(
                f"  現在の設定: 送り方式={settings['page_turn_mode']} / 最大待ち={settings['timeout_sec']:.1f}秒 / "
                f"安定待ち={settings['stabilize_wait_sec']:.1f}秒 / 初期読込待ち={settings['page_load_wait_sec']:.1f}秒"
            )
            print(
                f"  キャプチャ枠: x={capture_rect['x']}, y={capture_rect['y']}, "
                f"幅={capture_rect['width']}, 高さ={capture_rect['height']}"
            )
            print("-" * 70)
            sim_choice = input(
                "\n>>> 1件目のページで1ページめくりテスト（シミュレーション）を実行しますか？\n"
                "    [1 / Enter: サンプルシミュレーションを実行する]\n"
                "    [2: シミュレーションをスキップして全行の本実行へ進む]\n"
                "    [3: パラメータを変更する]\n"
                "    [4: キャプチャ枠（赤枠・青枠）を選び直す]\n"
                "    [5: キャンセルして終了する]\n"
                "    選択: "
            ).strip()

            if sim_choice == "5":
                print("  -> キャンセルされました。1件目のタブを閉じて終了します。")
                close_current_browser_tab(hwnd)
                sys.exit(0)
            elif sim_choice == "3":
                old_need_click = settings["page_turn_mode"] in ("A", "C")
                settings = prompt_batch_capture_settings(current=settings)
                new_need_click = settings["page_turn_mode"] in ("A", "C")
                if new_need_click and (not old_need_click or click_rect is None):
                    print("  -> ページ送りクリック位置（青枠）が必要になったため枠を再設定します。")
                    capture_rect, click_rect = select_regions_on_screen(
                        hwnd=hwnd,
                        page_turn_mode=settings["page_turn_mode"],
                        tab_idx=1,
                        total_tabs=1,
                    )
                    save_session_regions(
                        first_item["output_dir"] / settings["temp_subdir_name"],
                        base_output_dir,
                        capture_rect,
                        click_rect,
                    )
                continue
            elif sim_choice == "4":
                capture_rect, click_rect = select_regions_on_screen(
                    hwnd=hwnd,
                    page_turn_mode=settings["page_turn_mode"],
                    tab_idx=1,
                    total_tabs=1,
                )
                save_session_regions(
                    first_item["output_dir"] / settings["temp_subdir_name"],
                    base_output_dir,
                    capture_rect,
                    click_rect,
                )
                continue
            elif sim_choice == "2":
                break
        auto_run_next_sim = False

        # サンプルシミュレーション（1ページ送り＆描画完了検知テスト）
        print("\n  -> [シミュレーション開始] ブラウザを前面化し、1ページ分のページ送り＆描画完了判定をテストします...")
        activate_browser_window(hwnd, wait_after_sec=0.4)
        move_cursor_outside_rect(capture_rect, avoid_tab_bar=True)
        reset_cancel_key_state()
        time.sleep(0.20)

        before_img = grab_rect_image(capture_rect)
        t_start = time.perf_counter()
        try:
            perform_page_turn(
                page_turn_mode=settings["page_turn_mode"],
                capture_rect=capture_rect,
                click_rect=click_rect,
            )
            after_img = wait_for_page_turn_and_render_complete(
                capture_rect=capture_rect,
                prev_capture_img=before_img,
                timeout_sec=settings["timeout_sec"],
                stabilize_wait_sec=settings["stabilize_wait_sec"],
            )
        except (UserCancelRequested, KeyboardInterrupt) as exc:
            print(f"  -> [シミュレーション中断] ({exc})")
            continue

        elapsed = time.perf_counter() - t_start
        if after_img is not None:
            page_turned_in_simulation = True
            diff_metrics = analyze_region_diff(before_img, after_img)
            print("\n  [OK] サンプルシミュレーション成功！")
            print(
                f"       ページ切り替わり＆連続静止 ({settings['stabilize_wait_sec']:.1f}秒) を正常に検知しました。"
            )
            print(
                f"       所要時間: {elapsed:.2f} 秒 / 変化面積率: {diff_metrics['changed_ratio'] * 100:.1f}% "
                f"(平均輝度差: {diff_metrics['mean_diff']:.2f})"
            )
        else:
            print("\n  [NG] サンプルシミュレーションでページの変化を検知できませんでした（タイムアウト）。")
            print("       ページ送り方式（A/B/C/D/E）・クリック位置・赤枠・最大待ち時間を見直してください。")

        post_ans = input(
            "\n>>> シミュレーション結果を確認してください:\n"
            "    [1 / Enter: OK！この設定で全行の自動キャプチャを開始する]\n"
            "    [2: もう1ページシミュレーションする]\n"
            "    [3: パラメータを変更して再テストする]\n"
            "    [4: キャプチャ枠（赤枠・青枠）を選び直して再テストする]\n"
            "    [5: キャンセルして終了する]\n"
            "    選択: "
        ).strip()

        if post_ans in ("", "1"):
            break
        elif post_ans == "2":
            auto_run_next_sim = True
            continue
        elif post_ans == "3":
            old_need_click = settings["page_turn_mode"] in ("A", "C")
            settings = prompt_batch_capture_settings(current=settings)
            new_need_click = settings["page_turn_mode"] in ("A", "C")
            if new_need_click and (not old_need_click or click_rect is None):
                capture_rect, click_rect = select_regions_on_screen(
                    hwnd=hwnd,
                    page_turn_mode=settings["page_turn_mode"],
                    tab_idx=1,
                    total_tabs=1,
                )
                save_session_regions(
                    first_item["output_dir"] / settings["temp_subdir_name"],
                    base_output_dir,
                    capture_rect,
                    click_rect,
                )
            continue
        elif post_ans == "4":
            capture_rect, click_rect = select_regions_on_screen(
                hwnd=hwnd,
                page_turn_mode=settings["page_turn_mode"],
                tab_idx=1,
                total_tabs=1,
            )
            save_session_regions(
                first_item["output_dir"] / settings["temp_subdir_name"],
                base_output_dir,
                capture_rect,
                click_rect,
            )
            continue
        elif post_ans == "5":
            print("  -> キャンセルされました。1件目のタブを閉じて終了します。")
            close_current_browser_tab(hwnd)
            sys.exit(0)

    # シミュレーションでページをめくっていた場合、1件目を最初から開き直すか確認
    should_reopen_first_link = False
    if page_turned_in_simulation:
        reopen_ans = input(
            "\n>>> シミュレーションで1件目のページを進めています。1件目の本キャプチャ開始方法を選択してください:\n"
            "    [1 / Enter: 現在のタブを閉じて1件目のリンクを最初から開き直して開始する（推奨）]\n"
            "    [2: 手動で1ページ目に戻したので、開いている現在のタブからそのまま開始する]\n"
            "    選択: "
        ).strip()
        should_reopen_first_link = reopen_ans != "2"

    return settings, capture_rect, click_rect, should_reopen_first_link


def run_text_file_batch_mode() -> None:
    """
    テキストファイル連携モードのメインフロー:
      ① ヘッダ行なし・タブ区切り（タイトル<TAB>リンク）のテキストファイルを読み込み
      ② タイトルから保存先ローカルフォルダを決定（親フォルダ配下に自動作成）
      ③ 1件目のリンクでサンプル的にシミュレーションし、全行共通の設定・枠を確定
      ④ 各行のリンクを新タブで開いてキャプチャ実行 → 完了後タブを閉じて次の行へ繰り返す
    """
    print("\n" + "=" * 70)
    print(" テキストファイル連携 自動巡回キャプチャモード")
    print("=" * 70)
    print("  ※ テキストファイル形式: ヘッダ行なし / 各行「タイトル<TAB>リンク」")
    print("  ※ あらかじめリンクを開く対象のブラウザ（ログイン済み等）を起動しておいてください。")

    # 1. テキストファイルを選択
    text_file_path = select_link_list_text_file()

    # 2. 保存先の親フォルダを選択
    print("\n[保存先ベースフォルダ選択] 各タイトルのフォルダを作成する親フォルダを選択してください。")
    base_output_dir = select_output_directory(tab_idx=1, total_tabs=1)

    # 3. テキストファイル読み込み ＆ ② タイトルからローカルフォルダ・PDFパス決定
    target_items = load_link_list_from_text_file(text_file_path, base_output_dir)
    if not target_items:
        print("\n" + "=" * 70)
        print(" 処理対象の行が見つかりませんでした。終了します。")
        print("=" * 70)
        return

    # 4. リンクを開く対象のブラウザウィンドウを選択
    target_win = select_running_browser_window()
    browser_hwnd: int = target_win["hwnd"]

    # 5. 1件目のリンクでサンプルシミュレーションを実施し、全行適用の設定・枠を確定
    first_item = target_items[0]
    settings, capture_rect, click_rect, should_reopen_first_link = run_first_link_sample_simulation(
        hwnd=browser_hwnd,
        first_item=first_item,
        base_output_dir=base_output_dir,
    )

    if should_reopen_first_link:
        close_current_browser_tab(browser_hwnd)

    # 6. 全行に対して連続実行
    total_items = len(target_items)
    completed_items: List[Dict[str, Any]] = []
    failed_or_stopped_items: List[Dict[str, Any]] = []

    print("\n" + "=" * 70)
    print(f" 全 {total_items} 件の連続キャプチャを開始します（全行にサンプル設定を適用）")
    print("=" * 70)

    for idx, item in enumerate(target_items, start=1):
        row_num: int = item["row_num"]
        title: str = item["title"]
        url: str = item["url"]
        item_output_dir: Path = item["output_dir"]
        pdf_output_path: Path = item["pdf_output_path"]
        temp_dir_path: Path = (item_output_dir / settings["temp_subdir_name"]).resolve()

        print("\n" + "#" * 70)
        print(f" 【{idx} / {total_items} 件目】 行 {row_num} | タイトル: {title}")
        print(f"  ・保存先フォルダ : {item_output_dir}")
        print(f"  ・出力PDF        : {pdf_output_path.name}")
        print(f"  ・リンク         : {url}")
        print("#" * 70)

        # ローカルフォルダ・一時フォルダの準備（無人巡回のため既存一時画像があればクリア）
        item_output_dir.mkdir(parents=True, exist_ok=True)
        temp_dir_path.mkdir(parents=True, exist_ok=True)
        old_temp_files, _ = scan_existing_temp_images(temp_dir_path)
        if old_temp_files:
            cleanup_temp_images(temp_dir_path, old_temp_files)
            temp_dir_path.mkdir(parents=True, exist_ok=True)

        # リンクを開く（1件目で既に開き直さず継続する場合以外は新タブで開く）
        need_open_tab = (idx > 1) or should_reopen_first_link
        if need_open_tab:
            try:
                open_url_in_new_browser_tab(
                    hwnd=browser_hwnd,
                    url=url,
                    load_wait_sec=settings["page_load_wait_sec"],
                )
            except (UserCancelRequested, KeyboardInterrupt) as cancel_exc:
                print(f"\n  [中断] リンク読み込み待機中に中断操作が検知されました ({cancel_exc})。処理を終了します。")
                failed_or_stopped_items.append(item)
                break

        # キャプチャ実行
        task_payload = {
            "tab_idx": idx,
            "hwnd": browser_hwnd,
            "tab_click_rect": None,
            "capture_rect": capture_rect,
            "click_rect": click_rect,
            "pdf_output_path": pdf_output_path,
            "temp_dir_path": temp_dir_path,
            "captured_files": [],
            "start_page_index": 1,
            "skip_initial_page_capture": False,
            "append_to_existing_pdf": False,
            "skip_tab_switch_wait": True,
            "display_label": f"【行{row_num} ({idx}/{total_items})】",
        }
        exec_result = execute_single_tab_capture(
            task=task_payload,
            config=settings,
            total_tabs=total_items,
        )

        # 該当ページタブを閉じる
        close_current_browser_tab(browser_hwnd)

        if exec_result["completed"]:
            completed_items.append(item)
        else:
            failed_or_stopped_items.append(item)

        if not exec_result["continue_next"]:
            print("\n  -> ユーザーの中断指示により、以降の行の処理を停止します。")
            break

    print("\n" + "=" * 70)
    print(" テキストファイル連携キャプチャ結果サマリ")
    print(f"  ・完了        : {len(completed_items)} 件")
    if failed_or_stopped_items:
        print(f"  ・未完了/中断 : {len(failed_or_stopped_items)} 件")
    for item in completed_items:
        print(f"    [完了] 行{item['row_num']} -> {item['pdf_output_path']}")
    print("=" * 70)


# ==============================================================================
# メイン処理
# ==============================================================================
def run_standard_capture_mode() -> None:
    """従来の通常モード（手動でタブ数・保存先フォルダを指定して連続キャプチャ）を実行する。"""
    # 1. 処理タブ数・タブごとの保存先フォルダ選択（tkinter.filedialog）＆初期設定
    config = prompt_user_configuration()

    # 2. 各タブの対象ウィンドウ・タブ位置・キャプチャ枠を事前にまとめて設定
    tab_tasks = configure_tab_targets_in_advance(config)
    if not tab_tasks:
        print("\n" + "=" * 70)
        print(" すべての処理が完了しました。")
        print("=" * 70)
        return

    # 3. 事前設定されたタブを順番に連続処理
    total_tabs = config["total_tabs"]
    for task in tab_tasks:
        exec_result = execute_single_tab_capture(
            task=task,
            config=config,
            total_tabs=total_tabs,
        )
        if not exec_result["continue_next"]:
            break

    # 一時画像フォルダの親フォルダ（同一フォルダ複数タブ指定時の temp_pages 等）が空になっていれば削除
    if config["delete_temp_images"]:
        for t_path in config["temp_dir_paths"]:
            for candidate_dir in (t_path, t_path.parent):
                if candidate_dir not in config["output_dirs"] and candidate_dir.exists():
                    try:
                        if not any(candidate_dir.iterdir()):
                            candidate_dir.rmdir()
                    except Exception:
                        pass

    print("\n" + "=" * 70)
    print(" 全タブの処理が完了しました。")
    for idx, p_path in enumerate(config["pdf_output_paths"], start=1):
        print(f"  ・タブ {idx} 出力先: {p_path}")
    print("=" * 70)


def main() -> None:
    print("\n" + "=" * 70)
    print(" Web書籍・リーダー画面 自動キャプチャ＆単一PDF生成ツール")
    print("=" * 70)
    print("  実行モードを選択してください:")
    print("    [1] 通常モード（タブ数・保存先フォルダを手動指定して連続キャプチャ）")
    print("    [2] テキストファイル連携モード（タイトル<TAB>リンク一覧から自動巡回キャプチャ）")

    mode_choice = input("\n>>> モード選択 (1 / 2) [デフォルト: 1]: ").strip()
    if mode_choice == "2":
        run_text_file_batch_mode()
    else:
        run_standard_capture_mode()


if __name__ == "__main__":
    main()
