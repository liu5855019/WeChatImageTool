# -*- coding: utf-8 -*-
"""微信图片下载器：聚焦微信查看器，模拟 Ctrl+S 逐张保存并重命名"""

import io
import os
import random
import shutil
import time
import threading

import pyautogui
import win32gui
import win32con
import win32clipboard
import win32process
import uiautomation as auto
from PIL import Image, ImageGrab

import config
from config import IMAGE_EXTS, VIDEO_EXTS
from core import file_ops, media_time
from core.naming import NamingScheme, compute_start, unique_path
from core.wechat_uia import (
    get_chat_info, sanitize_folder_name, is_nav_disabled, is_save_disabled,
    is_image_expired, click_view_original_button, read_viewer_chat_id,
    find_viewer_window, is_low_integrity,
)

# Ctrl+S 模式只保存图片：排除视频扩展名后的图片白名单
IMAGE_ONLY_EXTS = tuple(e for e in IMAGE_EXTS if e not in VIDEO_EXTS)


def list_visible_windows(exclude_hwnd=None):
    """返回 [(hwnd, title)]，仅含可见且有标题的顶层窗口，可排除工具自身"""
    out = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd).strip():
            if exclude_hwnd is None or hwnd != exclude_hwnd:
                out.append((hwnd, win32gui.GetWindowText(hwnd)))
        return True

    win32gui.EnumWindows(cb, None)
    return out


class WeChatDownloader:
    """模拟 Ctrl+S 把微信图片查看器中的图片保存到本地

    流程：
      1. 倒计时让用户把微信图片查看器置于前台
      2. 捕获前台窗口句柄
      3. 循环：Ctrl+S -> 监控目录中新文件 -> 重命名 1001.jpg -> 方向键切下一张
    """

    DIRECTION_KEYS = {'向右': 'right', '向左': 'left'}

    # 类人操作节奏（秒）：固定间隔是明显的机器特征，微信服务端风控会据此识别脚本。
    # 用随机区间替代写死的 sleep，并小概率插入较长停顿。
    # 间隔刻意偏大：截图/复制节奏越慢越接近真人，降低服务端风控风险。
    DELAY_AFTER_FOCUS = (0.8, 2.0)     # 抢回焦点后
    DELAY_BEFORE_CTRLC = (0.4, 1.0)    # 按 Ctrl+C 前
    DELAY_RETRY = (0.8, 2.0)           # 重试间隔
    DELAY_AFTER_NAV = (1.5, 3.5)       # 切图后等渲染
    DELAY_POLL = (0.15, 0.35)          # 轮询剪贴板
    DELAY_CONFIRM = (0.3, 0.7)         # 过期信号二次确认间隔
    IDLE_CHANCE = 0.12                 # 偶尔"发呆"的概率
    IDLE_RANGE = (3.0, 8.0)            # 发呆时长

    def __init__(self, image_folder, count, wechat_save_src=None,
                 direction='向右', naming=None, start_index=1001, log_cb=None, stop_event=None,
                 selected_hwnd=None, mode='ctrl_s', use_chat_folder=True,
                 download_original_video=True, apply_media_time=True,
                 chat_name_hint=''):
        self.image_folder = image_folder
        self.base_image_folder = image_folder
        self.count = count
        self.wechat_save_src = wechat_save_src or config.DEFAULTS.get('wechat_save_src')  # 微信默认保存目录
        # 切图方向同时决定按哪个方向键、以及检查哪个导航按钮是否到边界
        self.direction = direction if direction in self.DIRECTION_KEYS else '向右'
        self.next_key = self.DIRECTION_KEYS[self.direction]
        self.nav_dir = 'left' if self.direction == '向左' else 'right'
        self.naming = naming or NamingScheme.from_preset(
            config.DEFAULTS.get('naming_preset', '文件日期'))
        self.start_index = start_index
        self.log = log_cb or (lambda msg, level="info": None)
        self.stop_event = stop_event or threading.Event()
        self.selected_hwnd = selected_hwnd  # 用户手动选择的微信窗口句柄
        self.mode = mode  # 'ctrl_s' | 'clipboard'
        self.use_chat_folder = use_chat_folder  # 是否按微信会话名建子文件夹
        self.download_original_video = download_original_video  # 视频优先下载原文件
        self.apply_media_time = apply_media_time  # 下载后写入拍摄/消息时间
        self.chat_name_hint = (chat_name_hint or '').strip()  # GUI 手动/识别出的会话名
        self._last_time = None  # 上一张写入的时间，用于日志
        self.chat_id = ''       # 当前会话 ID（用于定位 .dat 反查消息时间）
        self.wechat_root = None  # 微信账号根目录（Ctrl+S 模式定位 .dat 用）
        self.chat_name = ''
        self.window_title = config.GUI_CONF.get('window_title', '微信图片下载工具')
        self._last_src = None  # 上一张成功保存的剪贴板源路径（用于排除残留）
        self._last_image_fp = None  # 上一张剪贴板图片的指纹（用于排除残留位图）
        self.active_hwnd = None  # 实际用于置顶/聚焦的微信窗口句柄
        self.seq = start_index  # 当前序号（运行期递增）

    def _countdown(self, seconds=3):
        for i in range(seconds, 0, -1):
            if self.stop_event.is_set():
                return False
            self.log(f"倒计时 {i} 秒，请现在用鼠标点击微信图片查看器窗口，使其置顶并保持焦点…", "warning")
            time.sleep(1)
        return True

    # ------------------------------------------------------------------
    # 类人操作：随机节奏 + 按需抢焦点 + 剪贴板变化检测
    # 目的：打破固定间隔/每张强制置顶/每张清空剪贴板这些机器特征，降低服务端风控风险
    # ------------------------------------------------------------------
    def _human_pause(self, rng):
        """按 rng=(min,max) 随机等待；stop_event 置位时立即返回。"""
        self.stop_event.wait(random.uniform(*rng))

    def _maybe_idle(self):
        """小概率插入一次较长停顿，模拟真人偶尔分心。"""
        if random.random() < self.IDLE_CHANCE:
            self._human_pause(self.IDLE_RANGE)

    def _ensure_focus(self, hwnd):
        """仅在目标窗口确实不在前台时才抢焦点，避免每张图都 SetForegroundWindow。"""
        if not hwnd:
            return
        try:
            fg = win32gui.GetForegroundWindow()
            if fg == hwnd:
                return
            target_pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            fg_pid = win32process.GetWindowThreadProcessId(fg)[1]
            if fg_pid and fg_pid == target_pid:
                return
        except Exception:
            pass
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def _save_button_unavailable(self, hwnd):
        """「保存」按钮二次确认为禁用 -> 疑似图片过期，提前跳过。

        读不到状态（None）、或两次结果不一致（Qt 状态晚一拍）都返回 False，
        让流程照常复制，避免因识别不可靠误跳正常图片。
        """
        if not hwnd:
            return False
        try:
            first = is_save_disabled(hwnd)
            if first is not True:
                return False
            self._human_pause(self.DELAY_CONFIRM)
            second = is_save_disabled(hwnd)
            return second is True
        except Exception:
            return False

    def _image_unavailable(self, hwnd):
        """综合判断当前图片是否过期/被清理（用于提前跳过，省掉 4 次 Ctrl+C 重试）。

        信号优先级：
          1) UIA 文字“图片已过期或被清理” —— 最可靠，二次确认后判定；
          2) 「保存」按钮禁用 —— 回退信号，同样二次确认。

        任何一步读不到或两次结果不一致都返回 False（照常复制），避免误跳正常图。
        """
        if not hwnd:
            return False
        try:
            first = is_image_expired(hwnd)
            if first is True:
                self._human_pause(self.DELAY_CONFIRM)
                if is_image_expired(hwnd) is True:
                    return True
                # 文字两次不一致（Qt 状态晚一拍）——继续用按钮信号判定
            return self._save_button_unavailable(hwnd)
        except Exception:
            return False

    @staticmethod
    def _clipboard_fingerprint(kind, data):
        """给剪贴板内容算轻量指纹，用于判断 Ctrl+C 后内容是否真的变了。"""
        if kind == 'files':
            return ('files', tuple(data))
        if kind == 'image':
            w, h = min(8, data.width), min(8, data.height)
            return ('image', data.size, data.mode, data.crop((0, 0, w, h)).tobytes())
        return (kind, None)

    def _init_clipboard_baseline(self):
        """记录启动前的剪贴板内容，避免把旧内容误判为新复制的图。"""
        try:
            kind, data = self._read_clipboard_image()
        except Exception:
            return
        if kind == 'image':
            self._last_image_fp = self._clipboard_fingerprint(kind, data)
        elif kind == 'files' and data:
            self._last_src = data[0]

    def _capture_foreground(self):
        try:
            hwnd = win32gui.GetForegroundWindow()
            if hwnd:
                title = win32gui.GetWindowText(hwnd)
                self.log(f"已捕获前台窗口：{title}", "input")
                return hwnd
        except Exception as e:
            self.log(f"获取前台窗口失败：{e}", "warning")
        return None

    # ------------------------------------------------------------------
    # 处理新版微信 Ctrl+S 弹出的「另存为」对话框
    # ------------------------------------------------------------------
    def _find_save_dialog(self, timeout=4.0):
        """找微信 Ctrl+S 弹出的「保存/另存为」对话框。

        优先按类名 #32770 + 标题关键字匹配；匹配不到时退化为启发式：
        存在 Edit 子控件且包含文字含『保存/Save』按钮的可见窗口
        （兼容部分微信版本的非标准对话框）。
        返回 (dialog_hwnd, edit_hwnd)，找不到返回 (None, None)。
        """
        save_keywords = ('保存', '另存为', 'Save As', 'Save')

        def by_title():
            out = []
            def cb(hwnd, out):
                if win32gui.IsWindowVisible(hwnd):
                    try:
                        cls = win32gui.GetClassName(hwnd)
                        title = win32gui.GetWindowText(hwnd)
                    except Exception:
                        return True
                    if cls == '#32770' and any(k in title for k in save_keywords):
                        out.append(hwnd)
                return True
            win32gui.EnumWindows(cb, out)
            return out

        def by_controls():
            out = []
            def cb(hwnd, out):
                if win32gui.IsWindowVisible(hwnd):
                    try:
                        title = win32gui.GetWindowText(hwnd)
                    except Exception:
                        title = ''
                    if self.window_title and self.window_title in title:
                        return True  # 排除工具自身窗口
                    edit = [None]
                    save_btn = [False]

                    def child_cb(chwnd, _):
                        try:
                            cls = win32gui.GetClassName(chwnd)
                            txt = win32gui.GetWindowText(chwnd)
                        except Exception:
                            return True
                        if cls == 'Edit' and edit[0] is None:
                            edit[0] = chwnd
                        if cls in ('Button', 'NetUIButton') and any(k in txt for k in save_keywords):
                            save_btn[0] = True
                        return True

                    try:
                        win32gui.EnumChildWindows(hwnd, child_cb, None)
                    except Exception:
                        pass
                    if edit[0] is not None and save_btn[0]:
                        out.append(hwnd)
                return True
            win32gui.EnumWindows(cb, out)
            return out

        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.stop_event.is_set():
                return None, None
            res = by_title()
            if res:
                dlg = res[0]
                return dlg, self._get_dialog_edit(dlg)
            time.sleep(0.2)
        # 超时再用控件启发式兜底一次
        res = by_controls()
        if res:
            dlg = res[0]
            return dlg, self._get_dialog_edit(dlg)
        return None, None

    def _get_dialog_edit(self, dialog_hwnd):
        """在对话框里找第一个 Edit 控件（文件名输入框）"""
        edit_hwnd = [None]

        def cb(hwnd, _):
            if not edit_hwnd[0] and win32gui.GetClassName(hwnd) == 'Edit':
                edit_hwnd[0] = hwnd
            return True

        try:
            win32gui.EnumChildWindows(dialog_hwnd, cb, None)
        except Exception:
            pass
        return edit_hwnd[0]

    def _read_dialog_filename(self, edit_hwnd, timeout=1.5, dialog_hwnd=None):
        """读取保存对话框里预填的文件名（微信会带消息时间），等待其就绪。

        现代 IFileDialog 的文件名 Edit 往往 GetWindowText 为空，需回退到 UIA
        ValuePattern（aid=1001 / name 含“文件名”）。"""
        def _read_once():
            # 1) Win32 句柄直读
            if edit_hwnd:
                try:
                    t = win32gui.GetWindowText(edit_hwnd).strip()
                    if t:
                        return t
                except Exception:
                    pass
                # 2) 该句柄的 UIA ValuePattern
                try:
                    ctl = auto.ControlFromHandle(edit_hwnd)
                    t = (ctl.GetValuePattern().Value or '').strip()
                    if t:
                        return t
                except Exception:
                    pass
            # 3) 在对话框内按 aid/name 搜索文件名 Edit
            if dialog_hwnd:
                try:
                    dlg = auto.ControlFromHandle(dialog_hwnd)
                    for c, _depth in auto.WalkControl(dlg, maxDepth=12):
                        if c.ControlTypeName != 'EditControl':
                            continue
                        aid = (c.AutomationId or '')
                        nm = (c.Name or '')
                        if aid == '1001' or '文件名' in nm or 'File name' in nm:
                            try:
                                t = (c.GetValuePattern().Value or '').strip()
                                if t:
                                    return t
                            except Exception:
                                pass
                except Exception:
                    pass
            return ''

        deadline = time.time() + timeout
        text = ''
        while time.time() < deadline:
            if self.stop_event.is_set():
                return text
            text = _read_once()
            if text:
                return text
            time.sleep(0.1)
        return text

    def _ext_from_filename(self, name, default='.jpg'):
        """从文件名取扩展名；未知扩展名回退到 default。"""
        ext = os.path.splitext(name or '')[1].lower()
        if ext in IMAGE_EXTS or ext in VIDEO_EXTS:
            return ext
        return default

    def _cancel_save_dialog(self, dialog_hwnd):
        """取消保存对话框（Ctrl+S 模式遇到视频时使用），返回是否已关闭。"""
        try:
            pyautogui.press('escape')
        except Exception:
            pass
        if self._wait_window_close(dialog_hwnd, timeout=1.5):
            return True

        clicked = []

        def child_cb(chwnd, _):
            try:
                cls = win32gui.GetClassName(chwnd)
                txt = win32gui.GetWindowText(chwnd)
            except Exception:
                return True
            if cls in ('Button', 'NetUIButton') and any(
                    k in txt for k in ('取消', 'Cancel', 'cancel')):
                try:
                    win32gui.PostMessage(chwnd, win32con.BM_CLICK, 0, 0)
                except Exception:
                    pass
                clicked.append(chwnd)
            return True

        try:
            win32gui.EnumChildWindows(dialog_hwnd, child_cb, None)
        except Exception:
            pass
        if clicked:
            time.sleep(0.3)
        if win32gui.IsWindow(dialog_hwnd):
            try:
                win32gui.PostMessage(dialog_hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        return self._wait_window_close(dialog_hwnd, timeout=1.0)

    def _dismiss_error_dialog(self, parent_hwnd):
        """点掉微信保存对话框弹出的错误提示（如「文件名无效」），返回是否点掉。"""
        clicked = []

        def child_cb(chwnd, _):
            try:
                txt = win32gui.GetWindowText(chwnd)
                cls = win32gui.GetClassName(chwnd)
            except Exception:
                return True
            if cls == 'Button' and txt in ('确定', 'OK', '是(Y)', '是', 'Yes'):
                try:
                    win32gui.PostMessage(chwnd, win32con.BM_CLICK, 0, 0)
                except Exception:
                    pass
            return True

        def cb(hwnd, out):
            if win32gui.IsWindowVisible(hwnd):
                try:
                    cls = win32gui.GetClassName(hwnd)
                    title = win32gui.GetWindowText(hwnd)
                except Exception:
                    return True
                # 只处理依附于保存对话框的错误弹窗：同类名且标题常见
                if cls == '#32770' and title in ('保存', 'Save', '错误', 'Error'):
                    try:
                        win32gui.EnumChildWindows(hwnd, child_cb, None)
                    except Exception:
                        pass
                    out.append(hwnd)
            return True

        win32gui.EnumWindows(cb, clicked)
        if clicked:
            time.sleep(0.2)
        return bool(clicked)

    def _set_clipboard_text(self, text):
        """把 Unicode 字符串写入剪贴板（CF_UNICODETEXT），供 Ctrl+V 粘贴。"""
        for _ in range(6):
            try:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                win32clipboard.CloseClipboard()
                return True
            except Exception:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass
                time.sleep(0.12)
        return False

    def _paste_text(self, text):
        """把 text 写入剪贴板，然后发送 Ctrl+A / Ctrl+V。用于对话框地址栏/文件名输入。"""
        if not self._set_clipboard_text(text):
            return False
        time.sleep(0.05)
        pyautogui.hotkey('ctrl', 'a')
        time.sleep(0.05)
        pyautogui.hotkey('ctrl', 'v')
        time.sleep(0.05)
        return True

    def _navigate_dialog_to_folder(self, dialog_hwnd, folder):
        r"""尝试把文件对话框的当前目录切到 folder。

        不用 pyautogui.typewrite（中文输入法下会把 \ 变成 、、数字错位），
        而是把路径写入剪贴板，Ctrl+L/Alt+D 聚焦地址栏后 Ctrl+V 粘贴回车。
        返回是否执行了切目录动作（不保证成功，后续以实际落点校验为准）。
        """
        for hotkey in (('ctrl', 'l'), ('alt', 'd')):
            try:
                pyautogui.keyDown(hotkey[0])
                pyautogui.keyDown(hotkey[1])
                pyautogui.keyUp(hotkey[1])
                pyautogui.keyUp(hotkey[0])
            except Exception:
                pyautogui.hotkey(*hotkey)
            time.sleep(0.15)
            if self._paste_text(folder):
                pyautogui.press('return')
                self.log(f"已切换保存目录：{folder}", "info")
                time.sleep(0.7)
            # 清掉可能弹出的「找不到路径」之类的错误提示
            self._dismiss_error_dialog(dialog_hwnd)
            if win32gui.IsWindow(dialog_hwnd) and win32gui.IsWindowVisible(dialog_hwnd):
                return True
        return False

    def _fill_save_dialog(self, dialog_hwnd, full_path):
        """激活对话框，把文件存到 full_path 所在目录，文件名为 basename。

        微信/部分程序的保存对话框不接受完整路径作为文件名，因此：
          1) 先用 Ctrl+L/Alt+D 聚焦地址栏，输入目标目录并回车切换；
          2) 再只把文件名填入文件名框；
          3) 用 Alt+S 触发保存，回车兜底。
        """
        folder = os.path.dirname(full_path)
        filename = os.path.basename(full_path)

        try:
            win32gui.ShowWindow(dialog_hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(dialog_hwnd)
        except Exception:
            pass
        time.sleep(0.4)

        # 清掉之前可能残留的错误提示
        self._dismiss_error_dialog(dialog_hwnd)

        # 1) 先切目录
        self._navigate_dialog_to_folder(dialog_hwnd, folder)

        # 2) 再填文件名（只填 basename，不要完整路径；同样用剪贴板粘贴避免中文输入法乱码）
        edit_hwnd = self._get_dialog_edit(dialog_hwnd)
        if edit_hwnd:
            try:
                win32gui.SetFocus(edit_hwnd)
            except Exception:
                pass
            time.sleep(0.1)
            # 优先直接设置文本；若失败或含中文，改用剪贴板粘贴
            try:
                win32gui.SendMessage(edit_hwnd, win32con.WM_SETTEXT, 0, filename)
            except Exception:
                self._paste_text(filename)
        else:
            self._paste_text(filename)

        time.sleep(0.2)

        # 3) 提交保存：优先 Alt+S，对话框仍开着则回车兜底
        pyautogui.hotkey('alt', 's')
        time.sleep(0.5)
        self._dismiss_error_dialog(dialog_hwnd)
        if win32gui.IsWindow(dialog_hwnd) and win32gui.IsWindowVisible(dialog_hwnd):
            pyautogui.press('return')
            time.sleep(0.4)
            self._dismiss_error_dialog(dialog_hwnd)

    def _wait_window_close(self, hwnd, timeout=5.0):
        """等待指定窗口关闭"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.stop_event.is_set():
                return False
            if not win32gui.IsWindow(hwnd):
                return True
            time.sleep(0.2)
        return False

    def _find_saved_target(self, base):
        """在目标文件夹里查找 base 命名（任意图片扩展名）已存在的图片，返回实际路径；找不到返回 None。
        用于兼容『对话框实际保存的扩展名与预期不同』的情况。"""
        try:
            for f in os.listdir(self.image_folder):
                if f.startswith(base) and os.path.splitext(f)[1].lower() in IMAGE_ONLY_EXTS:
                    return os.path.join(self.image_folder, f)
        except Exception:
            pass
        return None

    def _rescue_via_monitor(self, base, timeout=8.0):
        """对话框接管彻底失败时，递归扫描微信默认保存目录里『最近修改』的图片，
        把它搬到目标文件夹的 base 命名下，保证最终落点在用户指定的目录。
        返回成功保存的目标路径，或 None。
        """
        roots = [d for d in [self.wechat_save_src] if d and os.path.isdir(d)]
        if not roots:
            return None
        now = time.time()
        deadline = now + timeout
        while time.time() < deadline:
            if self.stop_event.is_set():
                return None
            best = None  # (mtime, path)
            for root in roots:
                try:
                    for dirpath, dirs, files in os.walk(root):
                        # 剪枝：只下钻最近 20 秒内改动过的目录，避免整棵微信目录全扫
                        dirs[:] = [d for d in dirs
                                   if time.time() - os.path.getmtime(os.path.join(dirpath, d)) <= 20]
                        for f in files:
                            ext = os.path.splitext(f)[1].lower()
                            if ext not in IMAGE_ONLY_EXTS:
                                continue
                            p = os.path.join(dirpath, f)
                            try:
                                m = os.path.getmtime(p)
                            except Exception:
                                continue
                            if time.time() - m <= 15 and (best is None or m > best[0]):
                                best = (m, p)
                except Exception:
                    continue
            if best:
                src = best[1]
                ext = os.path.splitext(src)[1].lower() or '.jpg'
                target = os.path.join(self.image_folder, f"{base}{ext}")
                try:
                    file_ops.ensure_writable(target)
                    if os.path.abspath(os.path.dirname(src)) == os.path.abspath(self.image_folder):
                        os.rename(src, target)
                    else:
                        shutil.move(src, target)
                    file_ops.ensure_writable(target)
                    return target
                except Exception:
                    return None
            time.sleep(0.4)
        return None

    # ------------------------------------------------------------------
    # 剪贴板模式：Ctrl+C 复制图片，从剪贴板读取并保存
    # ------------------------------------------------------------------
    def _clear_clipboard(self):
        """清空剪贴板（带重试，避免被其他进程占用时失败）"""
        for _ in range(6):
            try:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.CloseClipboard()
                return True
            except Exception:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass
                time.sleep(0.12)
        return False

    def _read_clipboard_image(self):
        """读取剪贴板中的图片。返回 ('image', Image) / ('files', [paths]) / (None, None)"""
        try:
            data = ImageGrab.grabclipboard()
        except Exception:
            return (None, None)
        if isinstance(data, Image.Image):
            return ('image', data)
        if isinstance(data, (list, tuple)) and len(data) > 0:
            return ('files', list(data))
        return (None, None)

    def _wait_clipboard_ready(self, timeout=3.0, exclude=None):
        """Ctrl+C 后轮询剪贴板，直到出现"新"图片数据。

        不再每张都清空剪贴板（那是明显的机器行为）：路径用 exclude 排除残留，
        位图用指纹排除残留；只有内容真的变化才认为是本次 Ctrl+C 的结果。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.stop_event.is_set():
                return (None, None)
            kind, data = self._read_clipboard_image()
            if kind == 'image':
                if self._clipboard_fingerprint(kind, data) != self._last_image_fp:
                    return (kind, data)
            elif kind == 'files':
                src = data[0]
                if src != exclude:
                    return (kind, data)
                # 仍是上一张残留，继续等微信写入新路径
            self._human_pause(self.DELAY_POLL)
        return (None, None)

    def _get_original_video(self, compressed_src, timeout=12.0):
        """点击「查看原视频」拿到微信落盘的原文件，返回原文件路径或 None。

        Ctrl+C 拿到的视频是微信压缩版（几百 KB）；点「查看原视频」后微信会在
        同目录生成 ``<原名>_raw<扩展名>`` 原文件（体积大很多）。这里点击按钮后
        轮询等待该文件出现且大小稳定，再交给调用方复制。失败时返回 None，
        调用方自动回退到压缩版，不中断下载。
        """
        base, ext = os.path.splitext(compressed_src)
        raw_path = base + '_raw' + ext
        try:
            clicked = click_view_original_button(self.active_hwnd or self.selected_hwnd)
        except Exception:
            clicked = None
        if not clicked:
            return None

        self.log("已点击「查看原视频」，等待原文件落盘…", "info")
        deadline = time.time() + timeout
        last_size = -1
        stable = 0
        while time.time() < deadline:
            if self.stop_event.is_set():
                return None
            try:
                if os.path.exists(raw_path):
                    size = os.path.getsize(raw_path)
                    if size > 0 and size == last_size:
                        stable += 1
                        if stable >= 2:  # 连续两次大小一致，认为写入完成
                            return raw_path
                    else:
                        stable = 0
                    last_size = size
            except Exception:
                pass
            time.sleep(0.3)
        return None

    def _clipboard_copy_image(self, base, max_attempts=4):
        """发送 Ctrl+C（必要时多次重发），从剪贴板读取图片保存为 base（文件名基础名）。
        成功返回 (True, ext, src)；全部失败返回 (False, None, None)。

        内部多次「重发 Ctrl+C + 轮询剪贴板」，专门应对两类偶发竞态：
          1) 切到下一张后图片还没渲染好（大图/慢网），Ctrl+C 当时抓空；
          2) 首次 Ctrl+C 焦点瞬间漂移，微信没接住。
        单张最多等待约 max_attempts×2 秒，比「只在开头按一次」更能救回图片。
        """
        for attempt in range(1, max_attempts + 1):
            if self.stop_event.is_set():
                return False, None, None

            # 只在焦点确实不在微信时才抢；不再每张都清空剪贴板
            self._ensure_focus(self.active_hwnd or self.selected_hwnd)
            self._human_pause(self.DELAY_BEFORE_CTRLC)
            pyautogui.hotkey('ctrl', 'c')
            if attempt == 1:
                self.log(f"已发送 Ctrl+C（第 {base} 张）", "info")
            else:
                self.log(f"第 {base} 张重发 Ctrl+C（{attempt}/{max_attempts}）", "info")

            kind, data = self._wait_clipboard_ready(timeout=2.0, exclude=self._last_src)
            if kind == 'image':
                self._last_image_fp = self._clipboard_fingerprint(kind, data)
                target = os.path.join(self.image_folder, f"{base}.png")
                try:
                    file_ops.ensure_writable(target)
                    data.save(target, 'PNG')
                    return True, '.png', None
                except Exception as e:
                    self.log(f"图片保存失败：{e}", "warning")
                    return False, None, None
            if kind == 'files':
                src = data[0]
                # 压缩版（微信落盘）时间 = 消息时间；原视频 _raw 是刚点出来的，
                # 时间会是“现在”，所以时间戳一律以压缩版为准。
                time_src = src
                ext = os.path.splitext(src)[1].lower() or '.png'
                # 视频：优先拿「查看原视频」的原文件，失败则回退压缩版
                if self.download_original_video and ext in VIDEO_EXTS:
                    original = self._get_original_video(src)
                    if original:
                        src = original
                        ext = os.path.splitext(src)[1].lower() or ext
                        size_mb = os.path.getsize(src) / 1024 / 1024
                        self.log(f"使用原视频文件（{size_mb:.1f} MB）", "success")
                target = os.path.join(self.image_folder, f"{base}{ext}")
                try:
                    # 微信复制来的源文件常带只读属性，copy2 会把它带到目标；
                    # 覆盖已存在的只读文件也会失败，所以前后都清一次。
                    file_ops.ensure_writable(target)
                    shutil.copy2(src, target)
                    file_ops.ensure_writable(target)
                    # 返回压缩版路径供写入时间/排除残留
                    return True, ext, time_src
                except Exception as e:
                    self.log(f"复制文件失败：{e}", "warning")
                    return False, None, None

            # 剪贴板未就绪，随机短等待后重发（除非已是最后一次）
            if attempt < max_attempts:
                self._human_pause(self.DELAY_RETRY)

        return False, None, None

    def _apply_chat_folder(self, hwnd):
        """把保存目录切到会话子文件夹。

        优先使用 GUI 传入的会话名（WeChat 4.2 UIA 失效时用户可手填）；
        否则尝试从微信 UIA 自动识别。识别失败时保持原目录不变。
        返回最终用于置顶/聚焦的窗口句柄（可能自动纠正为查看器窗口）。
        """
        info = None
        if hwnd:
            try:
                info = get_chat_info(hwnd)
            except Exception as e:
                self.log(f"识别微信会话失败：{e}", "warning")

        if info:
            viewer_hwnd = info.get('viewer_hwnd')
            if viewer_hwnd and viewer_hwnd != hwnd:
                try:
                    title = win32gui.GetWindowText(viewer_hwnd)
                except Exception:
                    title = '图片和视频'
                self.log(f"已自动定位到微信查看器窗口：{title}", "input")
                hwnd = viewer_hwnd
                self.active_hwnd = hwnd
            chat_id = info.get('chat_id') or ''
            if chat_id:
                self.chat_id = chat_id

        name = self.chat_name_hint or ((info.get('name') or '').strip() if info else '')
        if not name:
            if not hwnd:
                self.log("没有捕获到微信窗口，也未填写会话名，图片保存到原目录", "warning")
            elif not info:
                self.log("未识别到微信图片查看器会话，图片保存到原目录", "warning")
                if is_low_integrity():
                    self.log(
                        "原因：工具以受限（低完整性）方式运行，Windows 禁止读取微信界面；"
                        "请用普通方式启动（资源管理器双击 exe 或普通命令行）后再试。",
                        "warning",
                    )
            else:
                kind = '群聊' if info.get('is_group') else '联系人'
                self.log(
                    f"已识别会话 ID（{kind}）：{self.chat_id}，但未捕获到名称；"
                    "可在「会话名」里手动填写后再下载。图片先保存到原目录",
                    "warning",
                )
            return hwnd

        safe = sanitize_folder_name(name)
        if not safe:
            self.log(f"会话名「{name}」不能用作文件夹名，图片保存到原目录", "warning")
            return hwnd

        target = os.path.join(self.base_image_folder, safe)
        if os.path.exists(target) and not os.path.isdir(target):
            self.log(f"子文件夹路径被同名文件占用：{target}，图片保存到原目录", "warning")
            return hwnd
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            self.log(f"创建会话子文件夹失败：{e}，图片保存到原目录", "warning")
            return hwnd

        self.chat_name = name
        self.image_folder = target
        source = "手动指定会话名" if self.chat_name_hint else "自动识别会话"
        self.log(f"已{source}：{name}，保存到子文件夹「{safe}」", "input")
        return hwnd

    def _media_time_context(self, hwnd):
        """准备时间反查所需的会话 ID 与微信账号根目录（一次即可）。"""
        if not self.apply_media_time or (self.chat_id and self.wechat_root):
            return
        try:
            if not self.chat_id:
                for cand in (self.active_hwnd, hwnd):
                    cid = read_viewer_chat_id(cand) if cand else ''
                    if cid:
                        self.chat_id = cid
                        break
            if not self.chat_id:
                viewer = find_viewer_window()
                if viewer:
                    self.chat_id = read_viewer_chat_id(viewer)
            if self.chat_id and not self.wechat_root:
                self.wechat_root = media_time.find_account_root(
                    self.wechat_save_src, self.chat_id)
        except Exception:
            pass
        if self.chat_id:
            self.log(
                f"时间来源：会话 {self.chat_id}，"
                f"{'已定位' if self.wechat_root else '未定位'}微信数据目录"
                f"{'（可用 EXIF / 消息时间）' if self.wechat_root else '（仅能用文件时间/月份推测）'}",
                "info",
            )
        else:
            self.log("未识别到会话 ID，无法反查消息时间，将用文件时间/月份推测", "warning")

    def _media_time_info(self, target, source_path=None, copy_start=None, is_image=None,
                         filename_time=None):
        """按证据链取目标的拍摄/消息时间，返回 ``(datetime, 来源, 是否推测)``。

        只做解析，不改文件时间；证据链：EXIF 拍摄时间 > 保存对话框文件名时间 >
        微信消息时间 > 源文件时间 > 路径月份推测 > 当前时间。
        """
        if not target or not os.path.exists(target):
            return None
        try:
            if copy_start is None:
                copy_start = time.time()
            if is_image is None:
                is_image = media_time.is_image_path(source_path or target)
            # 原图解码出来的临时 jpg 才可能带 EXIF
            exif_path = source_path if (is_image and source_path and media_time.is_image_path(source_path)) else None
            message_time, msg_detail = None, ''
            if is_image:
                if source_path and media_time.is_transient_source(source_path):
                    # 临时目录的月份是“解码当月”，不能用来限定范围，必须全量扫
                    message_time, msg_detail = media_time.dat_message_evidence(
                        self.wechat_root, self.chat_id, month=None, after_ts=copy_start)
                elif not source_path and self.mode == 'ctrl_s':
                    # Ctrl+S 模式：源文件未知，按“刚被谁读过”反查
                    message_time, msg_detail = media_time.dat_message_evidence(
                        self.wechat_root, self.chat_id, month=None, after_ts=copy_start)
            dt, reason, guessed = media_time.resolve_media_time(
                exif_path=exif_path, message_time=message_time,
                source_path=source_path, fallback_path=source_path or target,
                filename_time=filename_time)
            if reason == '文件名时间':
                reason = '文件名时间（保存对话框）'
            elif reason == '微信消息时间':
                reason = f"消息时间估算·{msg_detail}" if msg_detail else "消息时间估算"
            elif reason == '源文件时间':
                reason = "微信落盘时间估算"
            return dt, reason, guessed
        except Exception as e:
            self.log(f"解析拍摄/消息时间失败：{e}", "warning")
            return None

    def _stamp_media_time(self, target, source_path=None, copy_start=None, is_image=None,
                          filename_time=None):
        """取时间并（按开关）写入文件；返回 ``(datetime, 来源, 是否推测)`` 供命名使用。"""
        info = self._media_time_info(target, source_path, copy_start, is_image,
                                     filename_time=filename_time)
        if info is None or not self.apply_media_time:
            return info
        dt, reason, _guessed = info
        if media_time.apply_file_time(target, dt):
            self._last_time = dt
            return info
        self.log("写入文件时间失败（文件可能被占用）", "warning")
        return info

    def _finalize_saved(self, path, source_path=None, copy_start=None, filename_time=None,
                        origin_name=None, pre_named=False):
        """给刚保存的文件写时间，并在需要时按时间重命名。

        返回 ``(最终路径, 时间信息, 是否重命名)``；时间信息为
        ``(datetime, 来源, 是否推测)`` 或 None。时间方案通常先落盘再取名
        （保存对话框/剪贴板阶段还拿不到时间），因此这里做一次重命名；重名时
        依次加 ``_2``、``_3`` 避免覆盖。Ctrl+S 若已从建议文件名解析出时间，
        保存前就用 ``unique_path`` 取好了最终名，此时传 ``pre_named=True``，
        这里只写时间、不再二次重命名。``origin_name`` 用于日志显示来源名。
        """
        if not path or not os.path.exists(path):
            return path, None, False
        if not (self.apply_media_time or self.naming.time):
            return path, None, False
        info = self._stamp_media_time(path, source_path, copy_start,
                                      filename_time=filename_time)
        if pre_named or not self.naming.time:
            return path, info, False
        if info:
            dt, _reason, guessed = info
            base = self.naming.format(self.seq, when=dt, guessed=guessed)
        else:
            # 时间解析失败（文件被占用等）时按下载时间兜底，避免留下 _tmp 临时名
            base = self.naming.format(self.seq, guessed=True)
        ext = os.path.splitext(path)[1].lower()
        final = unique_path(self.image_folder, base, ext)
        if os.path.abspath(final) == os.path.abspath(path):
            return path, info, False
        old_name = os.path.basename(origin_name) if origin_name else os.path.basename(path)
        try:
            file_ops.ensure_writable(path)
            os.rename(path, final)
            file_ops.ensure_writable(final)
        except OSError as e:
            self.log(f"按时间重命名失败：{old_name} -> "
                     f"{os.path.basename(final)}（{e}）", "warning")
            return path, info, False
        self.log(f"重命名：{old_name} -> {os.path.basename(final)}", "info")
        return final, info, True

    def run(self):
        if not self._countdown(3):
            self.log("下载已取消", "warning")
            return

        if self.selected_hwnd:
            hwnd = self.selected_hwnd
            try:
                self.log(f"使用已选窗口：{win32gui.GetWindowText(hwnd)}", "input")
            except Exception:
                self.log("使用已选窗口", "input")
        else:
            hwnd = self._capture_foreground()
            if hwnd:
                self.log("未手动选择窗口，已自动捕获前台窗口（请确保微信已置顶）", "warning")
        self.active_hwnd = hwnd

        if self.use_chat_folder:
            hwnd = self._apply_chat_folder(hwnd)

        # 用于读取消息时间的查看器句柄：优先已定位的查看器
        time_hwnd = self.active_hwnd or hwnd
        self._media_time_context(time_hwnd)

        # 记录启动前的剪贴板内容作为基线，避免把旧内容误判为新复制的图
        self._init_clipboard_baseline()
        self.log("已启用类人操作节奏（随机间隔 / 按需聚焦 / 不清空剪贴板），降低风控风险", "info")

        file_ops.ensure_folder(self.image_folder)

        # 根据命名方案计算实际起始序号（避免覆盖文件夹已有同名文件）
        self.seq = compute_start(self.image_folder, self.naming)
        if self.naming.time:
            self.log(
                f"命名方案：{self.naming.preset}（按拍摄/消息时间命名，推测时间加 "
                f"{self.naming.GUESS_SUFFIX}；示例：{', '.join(self.naming.preview(3))}）",
                "info",
            )
        else:
            self.log(f"命名方案：{self.naming.preset}（起始序号 {self.seq}，"
                     f"示例：{', '.join(self.naming.preview(3))}）", "info")

        saved = 0
        skipped_expired = 0  # 因过期提示/按钮禁用而提前跳过的疑似过期图数量
        skipped_video = 0    # Ctrl+S 模式下跳过的视频数量（该模式只保存图片）
        skipped_no_dialog = 0  # Ctrl+S 模式：弹框找不到，疑似当前项过期/不可保存
        consecutive_no_dialog = 0  # 连续找不到弹框次数；达到阈值认为已到末尾
        last_suggested = ''  # Ctrl+S 模式：上一张建议文件名，用于判断到头
        same_suggested_count = 0
        # count<=0 表示不限数量，一直下载到当前方向的边界（第一张/最后一张）
        unlimited = self.count <= 0

        def progress(n):
            return f"第 {n} 张" if unlimited else f"{n}/{self.count}"

        i = 0
        while unlimited or i < self.count:
            if self.stop_event.is_set():
                self.log("下载已停止", "warning")
                break
            i += 1

            if self.naming.time:
                # 时间方案此时还拿不到媒体时间，先用唯一临时名落盘，取到时间后再重命名
                base = f"_tmp{self.seq:06d}_{int(time.time() * 1000) % 100000:05d}"
            else:
                base = self.naming.format(self.seq)
            self.seq += 1  # 无论成功失败序号都顺延（失败留空号，不中断整体）

            # 只在焦点确实不在微信时才抢，并随机停顿（打破固定间隔的机器特征）
            self._ensure_focus(hwnd)
            self._human_pause(self.DELAY_AFTER_FOCUS)
            self._maybe_idle()

            # 记录本次复制/保存的开始时间，用于反查“刚被读取的 .dat”
            copy_start = time.time()

            if self.mode == 'clipboard':
                # ---------- 剪贴板模式（内部多次重发重试，偶发竞态不中断整体） ----------
                # 提前检查过期信号（优先 UIA 文字提示，回退到「保存」按钮状态）：
                # 过期/被清理的图片直接跳过，省掉 4 次 Ctrl+C 重试的等待。
                # 检查不可靠时照常复制。
                if self._image_unavailable(hwnd):
                    self.log(f"{progress(i)} 检测到图片已过期/被清理，跳过", "warning")
                    skipped_expired += 1
                    ok = False  # 跳过复制，但仍走后面的边界检查 + 切图
                else:
                    ok, ext, src = self._clipboard_copy_image(base)
                if ok:
                    self._last_src = src  # 记录刚保存的源路径，供下次排除残留
                    saved += 1
                    target = os.path.join(self.image_folder, f"{base}{ext}")
                    final, info, _renamed = self._finalize_saved(target, src, copy_start)
                    note = f"，{info[1]}" if (self.naming.time and info) else ""
                    self.log(f"已保存 {os.path.basename(final)} ({progress(saved)}{note})", "success")
                else:
                    self.log(f"{progress(i)} 多次重试仍失败，跳过并继续下一张", "error")

            else:
                # ---------- Ctrl+S 模式（只保存图片，视频跳过） ----------
                pyautogui.hotkey('ctrl', 's')
                self.log(f"已发送 Ctrl+S（{progress(i)}）", "info")
                time.sleep(0.5)  # 给对话框一点弹出时间

                saved_this = False
                skipped_video_this = False
                skipped_no_dialog_this = False
                filename_time = None
                suggested = ''
                pre_named = False
                how = ''

                # 1) 接管「另存为」对话框；先读预填文件名，判断类型并取消息时间
                dialog_hwnd, edit_hwnd = self._find_save_dialog(timeout=4.0)
                if not dialog_hwnd and not self.stop_event.is_set():
                    self.log("未找到保存对话框，重新聚焦微信窗口后再试一次…", "warning")
                    self._ensure_focus(hwnd)
                    self._human_pause(self.DELAY_AFTER_FOCUS)
                    try:
                        pyautogui.hotkey('ctrl', 's')
                    except Exception:
                        pass
                    time.sleep(0.5)
                    dialog_hwnd, edit_hwnd = self._find_save_dialog(timeout=2.5)
                if dialog_hwnd:
                    consecutive_no_dialog = 0
                    suggested = self._read_dialog_filename(edit_hwnd, dialog_hwnd=dialog_hwnd)
                    norm_suggested = os.path.basename(suggested or '').strip().lower()
                    if norm_suggested:
                        if norm_suggested == last_suggested:
                            same_suggested_count += 1
                        else:
                            last_suggested = norm_suggested
                            same_suggested_count = 1
                        if same_suggested_count >= 3:
                            self._cancel_save_dialog(dialog_hwnd)
                            self.log(
                                f"连续 {same_suggested_count} 次识别到同一建议文件名"
                                f"（{os.path.basename(suggested)}），判定已到末尾，停止",
                                "warning",
                            )
                            break
                    ext = self._ext_from_filename(suggested)
                    if ext in VIDEO_EXTS:
                        # 视频不保存：取消对话框，切到下一张继续
                        self._cancel_save_dialog(dialog_hwnd)
                        skipped_video += 1
                        skipped_video_this = True
                        self.log(
                            f"{progress(i)} 是视频（{ext}：{os.path.basename(suggested)}），"
                            f"Ctrl+S 模式只保存图片，跳过",
                            "warning",
                        )
                    else:
                        filename_time = media_time.time_from_filename(suggested)
                        if filename_time:
                            self.log(
                                f"从保存对话框文件名识别时间：{filename_time:%Y-%m-%d %H:%M:%S}"
                                f"（{os.path.basename(suggested)}）",
                                "info",
                            )
                        else:
                            self.log(f"保存对话框建议文件名：{os.path.basename(suggested) or '（空）'}",
                                     "info")
                        if self.naming.time and filename_time:
                            base = self.naming.format(self.seq, when=filename_time, guessed=True)
                            pre_named = True
                        elif self.naming.time:
                            base = f"_tmp{self.seq:06d}_{int(time.time() * 1000) % 100000:05d}"
                        else:
                            base = self.naming.format(self.seq)
                        target = unique_path(self.image_folder, base, ext)
                        file_ops.ensure_writable(target)
                        self._fill_save_dialog(dialog_hwnd, target)
                        self._wait_window_close(dialog_hwnd, timeout=6.0)
                        time.sleep(0.5)
                        # 优先精确匹配，其次按编号前缀查找（兼容扩展名差异）
                        real = target if os.path.exists(target) else self._find_saved_target(base)
                        if real and os.path.exists(real):
                            saved_this = True
                            how = '对话框保存'
                else:
                    # 2) 仍未找到：疑似当前项已过期/不可保存，点掉可能的错误提示后跳到下一张
                    if self.stop_event.is_set():
                        self.log("下载已停止", "warning")
                        break
                    skipped_no_dialog_this = True
                    skipped_no_dialog += 1
                    consecutive_no_dialog += 1
                    self._dismiss_error_dialog(hwnd)
                    self.log(
                        f"{progress(i)} 未找到保存对话框，疑似当前项已过期/不可保存，"
                        f"跳过并尝试下一张",
                        "warning",
                    )
                    if consecutive_no_dialog >= 10:
                        self.log(
                            f"连续 {consecutive_no_dialog} 次未找到保存对话框，"
                            f"疑似已到最后一张或无法继续，自动结束",
                            "warning",
                        )
                        break

                # 3) 主流程仍失败：递归扫描微信默认保存目录里最新修改的图片，搬到你设的文件夹
                if not saved_this and not skipped_video_this and not skipped_no_dialog_this:
                    real = self._rescue_via_monitor(base, timeout=8.0)
                    if real and os.path.exists(real):
                        saved_this = True
                        how = '从微信默认目录搬移'

                if saved_this:
                    saved += 1
                    final, info, _renamed = self._finalize_saved(
                        real, None, copy_start, filename_time=filename_time,
                        origin_name=suggested or None, pre_named=pre_named)
                    suggested_name = os.path.basename(suggested) if suggested else ''
                    if (not _renamed and suggested_name
                            and os.path.basename(final).lower() != suggested_name.lower()):
                        self.log(f"重命名：{suggested_name} -> {os.path.basename(final)}", "info")
                    note = f"，{info[1]}" if (self.naming.time and info) else ""
                    self.log(f"已保存 {os.path.basename(final)} ({progress(saved)}{note})"
                             f" -> {self.image_folder}{f'（{how}）' if how else ''}", "success")
                elif skipped_video_this or skipped_no_dialog_this:
                    pass  # 视频/不可保存的项已跳过，继续下一张
                else:
                    self.log(f"{progress(i)} 保存失败：微信未聚焦或默认保存目录不可访问，已停止", "error")
                    break

            # 自动结束：导航按钮被禁用说明已到当前方向的边界，不再切图
            boundary = '第一张' if self.direction == '向左' else '最后一张'
            try:
                if is_nav_disabled(hwnd, self.nav_dir):
                    # Qt 状态可能晚一拍，短间隔再确认一次，避免误停
                    time.sleep(0.2)
                    if is_nav_disabled(hwnd, self.nav_dir):
                        self.log(f"已是{boundary}，自动结束", "success")
                        break
            except Exception:
                pass

            if self.stop_event.is_set():
                break

            # 切到下一张，随机等待渲染，偶尔发呆
            pyautogui.press(self.next_key)
            self._human_pause(self.DELAY_AFTER_NAV)
            self._maybe_idle()

        summary = f"下载完成，共保存 {saved} 张图片到 {self.image_folder}"
        if skipped_expired:
            summary += f"（另有 {skipped_expired} 张疑似过期被跳过）"
        if skipped_video:
            summary += f"（另有 {skipped_video} 个视频已跳过）"
        if skipped_no_dialog:
            summary += f"（另有 {skipped_no_dialog} 张未找到保存对话框已跳过）"
        self.log(summary, "success")
