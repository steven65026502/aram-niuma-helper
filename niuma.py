# -*- coding: utf-8 -*-
"""大亂鬥選角時算出每位隊友的「牛馬評價 + KDA + 場均傷害/減免/治療/控制」。
預設只顯示在自己螢幕的小視窗；設定裡可以改成發到選角聊天室。
只使用英雄聯盟用戶端本機的 LCU API，不讀寫遊戲記憶體。
用法: python niuma.py          (常駐，每次進大亂鬥選角自動算；也可以包成 exe 直接雙擊)
      python niuma.py --test   (只算自己最近戰績，寫進 niuma.log)
已經在執行時再開一次 = 打開設定視窗 (改設定或關閉)
"""
import base64, ctypes, json, math, os, queue, re, ssl, subprocess, sys, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

FROZEN = getattr(sys, "frozen", False)   # 包成 exe 執行時
APP_DIR = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
DATA_DIR = getattr(sys, "_MEIPASS", APP_DIR)   # exe 內附的資料檔解壓縮在這裡

# pythonw / exe 沒有視窗，把 print 寫進 niuma.log 才看得到發生什麼事
LOG = os.path.join(APP_DIR, "niuma.log")
_log = open(LOG, "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = _log
_print = print
def print(*a):
    _print(time.strftime("%m-%d %H:%M:%S"), *a)

# ===== 小視窗：讓沒有視窗的程式也看得出有沒有在跑 =====
VERSION = "1.6.3"
TITLE = "牛馬小幫手"
REPO_URL = "https://github.com/steven65026502/aram-niuma-helper"
FONT = "Microsoft JhengHei UI"
user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)   # 要讀 GetLastError 的呼叫用這個
user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
user32.MessageBoxTimeoutW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                      ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
_k32.CreateMutexW.restype = ctypes.c_void_p
_k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
kernel32.CreateEventW.restype = kernel32.OpenEventW.restype = ctypes.c_void_p
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
kernel32.OpenEventW.argtypes = [ctypes.c_uint, ctypes.c_bool, ctypes.c_wchar_p]
kernel32.SetEvent.argtypes = kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.WaitForMultipleObjects.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_bool, ctypes.c_uint]
kernel32.WaitForMultipleObjects.restype = ctypes.c_uint
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
MB_YESNO, MB_ICONQUESTION, MB_ICONINFORMATION, MB_TOPMOST, IDYES = 0x4, 0x20, 0x40, 0x40000, 6


def popup(text, seconds):
    """跳出小視窗，幾秒後自動關掉 (會等它關掉才回來)"""
    try:
        user32.MessageBoxTimeoutW(None, text, TITLE, MB_ICONINFORMATION | MB_TOPMOST, 0, seconds * 1000)
    except Exception:
        pass


def dpi_aware():
    """高解析度螢幕上視窗字才不會糊"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


# ===== 設定：存在 exe (或 niuma.py) 旁邊的 niuma_settings.json =====
SETTINGS_FILE = os.path.join(APP_DIR, "niuma_settings.json")
SHOW_MODES = [
    ("self", "只給自己看：選角時在螢幕上跳小視窗（建議）"),
    ("chat_numbers", "發到選角聊天室：只發分數和數字，不發等級"),
    ("chat_full", "發到選角聊天室：完整等級（牛馬、上等馬…）"),
]
DEFAULT_SETTINGS = {"show": "self", "auto_accept": True}
SETTINGS = dict(DEFAULT_SETTINGS)


def read_settings():
    """讀設定檔；還沒設定過 (第一次打開) 回傳 None"""
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    s = dict(DEFAULT_SETTINGS)
    if raw.get("show") in {m for m, _ in SHOW_MODES}:
        s["show"] = raw["show"]
    if isinstance(raw.get("auto_accept"), bool):
        s["auto_accept"] = raw["auto_accept"]
    try:
        x, y = raw["pos"]
        s["pos"] = [int(x), int(y)]
    except (KeyError, TypeError, ValueError):
        pass
    return s


def write_settings(**kw):
    """只改有給的欄位，其他照舊 (設定視窗和背景的小幫手是兩個程式，都可能寫)"""
    s = read_settings() or dict(DEFAULT_SETTINGS)
    s.update(kw)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SETTINGS_FILE)
    return s


def describe_settings():
    show = dict(SHOW_MODES)[SETTINGS["show"]].split("：")[0]
    return f"顯示={show}，自動接受={'開' if SETTINGS['auto_accept'] else '關'}"


# ===== 開機自動啟動 (只有 exe 版；寫在使用者的 Run 登錄，不用管理員) =====
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_path():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, "NiumaHelper")[0]
    except OSError:
        return None


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "NiumaHelper", 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(k, "NiumaHelper")
            except OSError:
                pass
    print("開機自動啟動:", "開" if on else "關")


def fix_autostart_path():
    """exe 搬了位置：開機自動啟動的路徑跟著改"""
    cur = autostart_path()
    if cur and cur != f'"{sys.executable}"':
        set_autostart(True)


def asked_autostart_before():
    """v1.0～v1.2 問過「要不要開機自動啟動」的人，不要再預設幫他打勾"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\NiumaHelper") as k:
            return bool(winreg.QueryValueEx(k, "AskedAutostart")[0])
    except OSError:
        return False


# ===== 設定視窗 =====
def center(win):
    win.update_idletasks()
    w, h = win.winfo_reqwidth(), win.winfo_reqheight()
    win.geometry(f"+{(win.winfo_screenwidth() - w) // 2}+{(win.winfo_screenheight() - h) // 3}")


def settings_dialog(parent, first_run, running):
    """設定視窗。回傳 {"action": "save" 或 "quit", "show", "auto_accept", "autostart"}；取消回傳 None。
    first_run: 第一次打開 (按鈕是「開始使用」，按叉叉也照畫面上的選項)
    running:   小幫手已經在背景跑 (再點一次程式打開的，可以關閉它)"""
    import tkinter as tk
    import webbrowser
    cur = read_settings() or dict(DEFAULT_SETTINGS)
    win = tk.Toplevel(parent)
    win.title(f"{TITLE} v{VERSION}")
    win.resizable(False, False)
    win.attributes("-topmost", True)
    f, fb, fs = (FONT, 10), (FONT, 11, "bold"), (FONT, 9)
    body = tk.Frame(win, padx=18, pady=10)
    body.pack(fill="both")

    def put(w, **kw):
        w.pack(anchor="w", **kw)
        return w

    if running:
        client = "已偵測到英雄聯盟用戶端" if find_client() else "等待英雄聯盟用戶端開啟"
        put(tk.Label(body, text=f"● 小幫手執行中，{client}", font=f, fg="#1e8449"), pady=(4, 6))
    elif first_run:
        put(tk.Label(body, text="第一次使用，先選一下設定（之後再點一次程式就能改）", font=f), pady=(4, 6))
    put(tk.Label(body, text="隊友評價要顯示在哪裡？", font=fb), pady=(4, 2))
    show = tk.StringVar(win, cur["show"])
    for key, text in SHOW_MODES:
        put(tk.Radiobutton(body, text=text, variable=show, value=key, font=f), padx=(10, 0))
    put(tk.Label(body, text="隊友都看得到；被叫牛馬的人可能會檢舉，被罰的是你的帳號。",
                 font=fs, fg="#b03a2e"), padx=(34, 0))
    acc = tk.BooleanVar(win, cur["auto_accept"])
    put(tk.Checkbutton(body, text="配對成功自動按「接受」", variable=acc, font=f), pady=(10, 0))
    auto = tk.BooleanVar(win, bool(autostart_path()) or (first_run and not asked_autostart_before()))
    if FROZEN:
        put(tk.Checkbutton(body, text="開機自動啟動", variable=auto, font=f))
    put(tk.Label(body, text="這不是 Riot Games 官方工具，使用風險自負。", font=fs, fg="#666"), pady=(12, 0))
    links = put(tk.Frame(body), pady=(2, 0))

    def link(text, cmd):
        lb = tk.Label(links, text=text, font=(FONT, 9, "underline"), fg="#2471a3", cursor="hand2")
        lb.bind("<Button-1>", lambda e: cmd())
        lb.pack(side="left", padx=(0, 16))

    link("說明與問題回報", lambda: webbrowser.open(REPO_URL))
    link("打開紀錄檔", lambda: os.path.exists(LOG) and os.startfile(LOG))
    result = {}

    def done(action):
        result.update(action=action, show=show.get(), auto_accept=acc.get(), autostart=auto.get())
        win.destroy()

    btns = tk.Frame(body)
    btns.pack(fill="x", pady=(14, 4))
    if first_run:
        tk.Button(btns, text="開始使用", width=12, font=f, command=lambda: done("save")).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", lambda: done("save"))
    else:
        tk.Button(btns, text="儲存", width=10, font=f, command=lambda: done("save")).pack(side="right")
        tk.Button(btns, text="取消", width=10, font=f, command=win.destroy).pack(side="right", padx=8)
        if running:
            tk.Button(btns, text="關閉小幫手", width=12, font=f, command=lambda: done("quit")).pack(side="left")
    center(win)
    win.lift()
    win.focus_force()
    parent.wait_window(win)
    return result or None


def apply_settings(res):
    """把設定視窗的結果存起來"""
    s = write_settings(show=res["show"], auto_accept=res["auto_accept"])
    if FROZEN and bool(autostart_path()) != bool(res["autostart"]):
        try:
            set_autostart(res["autostart"])
        except OSError as e:
            print("設定開機自動啟動失敗:", e)
    return s


# ===== 只允許開一個；再點一次 = 打開設定視窗 (可以改設定或關閉) =====
MUTEX_NAME, QUIT_EVENT, RELOAD_EVENT = "niuma_single_instance", "niuma_quit_event", "niuma_reload_event"
_events = []   # [關閉, 重新讀設定]；--test 時是空的


def claim_instance():
    """是第一個開的就回傳 True，並建立「關閉」「重新讀設定」兩個訊號給之後再點的程式用"""
    global _mutex
    _mutex = _k32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return False
    _events[:] = [kernel32.CreateEventW(None, True, False, QUIT_EVENT),
                  kernel32.CreateEventW(None, False, False, RELOAD_EVENT)]
    return True


def signal(name):
    h = kernel32.OpenEventW(0x0002, False, name)   # EVENT_MODIFY_STATE
    if h:
        kernel32.SetEvent(h)
        kernel32.CloseHandle(h)


def second_instance():
    """小幫手已經在跑，又點了一次程式"""
    try:
        import tkinter as tk
        dpi_aware()
        root = tk.Tk()
        root.withdraw()
        res = settings_dialog(root, first_run=False, running=True)
        root.destroy()
    except Exception as e:
        print("設定視窗開不起來:", e)
        yes = user32.MessageBoxW(None, "牛馬小幫手已經在執行中。\n\n要關閉它嗎？", TITLE,
                                 MB_YESNO | MB_ICONQUESTION | MB_TOPMOST) == IDYES
        res = {"action": "quit"} if yes else None
    if not res:
        return
    if res["action"] == "quit":
        signal(QUIT_EVENT)
    else:
        apply_settings(res)
        signal(RELOAD_EVENT)


def startup_text():
    acc = "・配對成功會自動按接受\n" if SETTINGS["auto_accept"] else ""
    where = {"self": "・進選角會跳小視窗顯示隊友評價（只有你看得到）",
             "chat_numbers": "・進選角會把隊友的分數發到聊天室",
             "chat_full": "・進選角會把隊友評價發到聊天室"}[SETTINGS["show"]]
    return f"牛馬小幫手已啟動，在背景執行。\n\n{acc}{where}\n\n要改設定或關閉：再點一次程式。"


def nap(sec):
    """等 sec 秒；期間有人要求關閉就結束，改了設定就重新讀"""
    if not _events:
        time.sleep(sec)
        return
    arr = (ctypes.c_void_p * 2)(*_events)
    end = time.time() + sec
    while (left := end - time.time()) > 0:
        r = kernel32.WaitForMultipleObjects(2, arr, False, int(left * 1000))
        if r == 0:
            print("收到關閉要求，結束")
            save_learned()
            popup("牛馬小幫手已關閉。", 3)
            os._exit(0)
        if r != 1:
            return
        s = read_settings()
        if s:
            SETTINGS.update(s)
        print("設定已更新:", describe_settings())


# ===== 只給自己看的隊友評價小視窗 =====
LEVEL_COLORS = {"通天代": "#b7950b", "小代": "#7d3c98", "上等馬": "#2471a3", "中等馬": "#1e8449",
                "下等馬": "#ca6f1e", "牛馬": "#b03a2e", "未知": "#7f8c8d"}


class UI:
    """所有視窗都在這條執行緒裡建立和更新 (tkinter 的視窗只能在建立它的執行緒裡動)"""

    def __init__(self):
        self.q, self.ok, self.board = queue.Queue(), False, None
        ready = threading.Event()
        threading.Thread(target=self._run, args=(ready,), daemon=True).start()
        ready.wait(15)

    def _run(self, ready):
        try:
            import tkinter as tk
            self.tk = tk
            self.root = tk.Tk()
            self.root.withdraw()
            self.ok = True
        except Exception as e:
            print("視窗元件載入失敗:", e)
            return
        finally:
            ready.set()
        self.root.after(100, self._poll)
        self.root.mainloop()

    def _poll(self):
        while True:
            try:
                fn, done, box = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                box.append(fn())
            except Exception as e:
                print("視窗錯誤:", e)
            if done:
                done.set()
        self.root.after(100, self._poll)

    def call(self, fn, wait=False):
        """叫視窗執行緒做事；wait=True 會等它做完並回傳結果"""
        if not self.ok:
            return None
        done, box = (threading.Event() if wait else None), []
        self.q.put((fn, done, box))
        if wait:
            done.wait()
            return box[0] if box else None

    def board_open(self, total):
        self.call(lambda: self._board_open(total))

    def board_add(self, name, st):
        self.call(lambda: self._board_add(name, st))

    def board_close(self):
        self.call(self._board_close)

    def _board_open(self, total):
        tk = self.tk
        if self.board is None:
            b = self.board = tk.Toplevel(self.root)
            b.withdraw()
            b.title(f"{TITLE}｜隊友評價（只有你看得到）")
            b.attributes("-topmost", True)
            b.attributes("-toolwindow", True)   # 不佔工作列
            b.resizable(False, False)
            b.protocol("WM_DELETE_WINDOW", self._board_close)
            self.status = tk.Label(b, font=(FONT, 9), fg="#666", anchor="w")
            self.status.pack(fill="x", padx=10, pady=(8, 2))
            self.rows = tk.Frame(b)
            self.rows.pack(fill="both", padx=10, pady=(0, 10))
            import tkinter.font as tkfont
            self.minw = tkfont.Font(family=FONT, size=10).measure("字" * 40)
            b.minsize(self.minw, 0)
        for w in self.rows.winfo_children():
            w.destroy()
        self.total, self.count = total, 0
        self.status.config(text=f"計算中…（0/{total}）")
        b = self.board
        b.update_idletasks()
        x, y = SETTINGS.get("pos") or (None, None)
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)   # 所有螢幕合起來的範圍
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        if x is None or not (vx <= x < vx + vw - 80 and vy <= y < vy + vh - 60):
            x, y = b.winfo_screenwidth() - max(b.winfo_reqwidth(), self.minw) - 60, 120   # 預設：螢幕右上
        b.geometry(f"+{x}+{y}")
        prev = user32.GetForegroundWindow()
        b.deiconify()
        b.lift()
        b.update_idletasks()
        if prev:
            user32.SetForegroundWindow(prev)   # 不要搶走遊戲用戶端的焦點

    def _board_add(self, name, st):
        if self.board is None:
            return
        tk = self.tk
        label = st["label"] if st else "未知"
        r = tk.Frame(self.rows)
        r.pack(fill="x", pady=2)
        tk.Label(r, text=label, width=6, font=(FONT, 10, "bold"), fg="white",
                 bg=LEVEL_COLORS.get(label, "#7f8c8d")).pack(side="left")
        tk.Label(r, text=format_line(name, st, level=False), font=(FONT, 10), anchor="w").pack(side="left", padx=8)
        self.count += 1
        self._keep_on_screen()
        self.status.config(text=f"計算中…（{self.count}/{self.total}）" if self.count < self.total
                           else "算好了。只有你看得到，不會發到聊天室；遊戲開始會自己關掉。")

    def _keep_on_screen(self):
        """名字很長、一行變寬時，不要讓右邊跑出螢幕"""
        b = self.board
        b.update_idletasks()
        right = user32.GetSystemMetrics(76) + user32.GetSystemMetrics(78)
        m = re.match(r"\d+x\d+\+(-?\d+)\+(-?\d+)", b.geometry())
        if m and int(m.group(1)) + b.winfo_reqwidth() > right:
            b.geometry(f"+{max(right - b.winfo_reqwidth() - 20, 0)}+{m.group(2)}")

    def _board_close(self):
        b = self.board
        if b is None or b.state() == "withdrawn":
            return
        m = re.match(r"\d+x\d+\+(-?\d+)\+(-?\d+)", b.geometry())
        if m:   # 記住位置，下次在同一個地方出現
            pos = [int(m.group(1)), int(m.group(2))]
            if pos != SETTINGS.get("pos"):
                SETTINGS["pos"] = pos
                try:
                    write_settings(pos=pos)
                except OSError:
                    pass
        b.withdraw()

GAMES = 20          # 取最近幾場計算
SEND_DELAY = 0.6    # 每則訊息間隔秒數
WAIT_BEFORE_SEND = 3  # 進選角後等幾秒再發 (等聊天室建立)

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def find_client():
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-CimInstance Win32_Process -Filter \"name='LeagueClientUx.exe'\").CommandLine"],
        capture_output=True, text=True,
        creationflags=0x08000000).stdout  # CREATE_NO_WINDOW：不要跳出視窗
    port = re.search(r"--app-port=(\d+)", out or "")
    tok = re.search(r"--remoting-auth-token=([\w-]+)", out or "")
    if not (port and tok):
        return None
    return port.group(1), tok.group(1)


class LCU:
    def __init__(self, port, token):
        self.base = f"https://127.0.0.1:{port}"
        self.auth = "Basic " + base64.b64encode(f"riot:{token}".encode()).decode()

    def req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method)
        r.add_header("Authorization", self.auth)
        r.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(r, context=CTX, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None

    def get(self, path):
        return self.req("GET", path)


# ===== 評分：照 hh-lol-prophet 的「計分方式.md」，只算 ARAM =====
ARAM_MODES = {"ARAM", "KIWI"}   # 一般大亂鬥 (450) + 海克斯大亂鬥 (2400, KIWI)
GAME_CACHE = {}       # gameId -> 整場資料 (比賽結束後不會變，可以一直留著)
DETAIL_POOL = ThreadPoolExecutor(4)   # 抓單場細節：最多 4 個同時
PLAYER_POOL = ThreadPoolExecutor(1)   # 隊友一個一個算 (用戶端本來就是排隊處理，同時算反而讓第一個人更晚出來)
RECENT_HOURS = 5     # 最近 5 小時算「近期」
FEW_GAMES = 15       # 少於這麼多場才註明「只有 N 場」(扣掉一兩場重開場不影響準度，不用提)
MIN_GAME_SEC = 300   # 不到 5 分鐘的是重開場 (有人沒連上)，不算分也不學習
RECENT_STEP, RECENT_MAX = 0.1, 0.8   # 近期每場占 10%，最多 80% (只打一兩場時不會讓等級大跳)
KP_SCALE, GOLD_SCALE = 0.15, 0.2     # 參團率高隊伍平均 15 個百分點、金錢高 20% 就拿滿 10 分 (低於平均照樣扣)
DEATH_SCALE = 0.5    # 死亡數比這隻英雄平常多 (少) 整場平均的一半，就扣 (加) 滿 10 分
EDGE = 1.0           # 離等級界線不到 1 分就註明「差一點升／掉到哪一級」(總分本身的誤差大約 ±8 分，等級只能當參考)
SHRINK_K, SCORE_MEAN = 8, 112        # 不到 GAMES 場就往一般玩家的平均靠 (245 位玩家估的；打滿 20 場不變)
CARRY_LOW, CARRY_HIGH = 0.2, 0.4     # 輸出占比 20% 以下金錢墊底不扣分，40% 以上全扣，中間照比例
# 門檻原本用 244 位大亂鬥玩家 (3,432 場) 校正；2026-12-22 改評分後，用 31 位玩家 (477 場) 比對新舊總分換算，
# 讓各等級的比例跟原本差不多 (樣本小，誤差約 ±2 分；看過 200 位玩家後會自動改用自己看到的分布)
LEVELS = [(127, "通天代"),   # 前 3%
          (124, "小代"),     # 前 3~10%
          (114, "上等馬"),   # 前 10~30%
          (109, "中等馬"),   # 中間 30~75%
          (104, "下等馬"),   # 後 10~25%
          (-1e9, "牛馬")]    # 最後 10%


# 每隻英雄在大亂鬥裡四項的「平常水準」(build 一次存檔，選角時不用多抓資料)
#   d = 平常死亡數是同場 10 人平均的幾倍 (467 場海克斯大亂鬥算的，不會自動更新；場數少的往 1 靠)
#   mu/sd = 這項是同場 10 人平均的幾倍，取對數後的平均/標準差；w = 平常占全隊多少 (當權重)
try:
    PROFILE = json.load(open(os.path.join(DATA_DIR, "champ_profile_v2.json"),
                             encoding="utf-8"))
except Exception:
    PROFILE = {"_global": {"mu": [0, 0, 0, 0], "sd": [0.41, 0.46, 1.43, 0.35], "w": [0.2, 0.2, 0.1, 0.2]}}
HEAL_FLOOR = 1200   # 全隊治療隊友每分鐘少於這個量就當這麼多 (一般補師每分鐘的量：娜米1252/珍娜1188/索娜1140)
# 發揮幅度加減分 (發揮 0~100，50 = 這隻英雄平常水準)；門檻對齊舊版同樣比例的場次
PERF_BONUS = [(80, 20), (74, 10), (63, 5)]   # 約前 5% / 前 11% / 前 27% 的場次
PERF_PENALTY = (26, -5)                       # 約後 9% 的場次


def roles(st):
    """四項原始數字：輸出、坦度(減免)、治療隊友、控制秒數。
    坦度只算減免 (護甲魔抗護盾擋掉的)：承傷會跟死亡數一起變大，等於死越多分越高。
    總治療量混了自己吸血：只治療到自己(1人)不算，治療 4 人以上全算"""
    heal = st.get("totalHeal", 0) * min(1.0, max(0, st.get("totalUnitsHealed", 0) - 1) / 3)
    return [st.get("totalDamageDealtToChampions", 0), st.get("damageSelfMitigated", 0),
            heal, st.get("timeCCingOthers", 0)]


def phi(z):
    """標準常態的累積機率：0 -> 0.5，越極端加得越少 (上限 1)"""
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def game_rows(game):
    """整場每個人的 (英雄, 四項是同場 10 人平均幾倍的對數, 四項占全隊比例)，key = id(參賽者)
    倍數：打得快的場次大家都高，跟同場比就不會一起灌分；全隊治療每分鐘少於 HEAL_FLOOR 就當這麼多"""
    mins = max(game.get("gameDuration", 0) / 60, 1)
    allp = game.get("participants", [])
    raw = [[v / mins for v in roles(p["stats"])] for p in allp]
    n = max(len(allp), 1)
    gavg = [sum(r[i] for r in raw) / n for i in range(4)]
    gavg[2] = max(gavg[2], HEAL_FLOOR / 5)
    gavg = [g if g > 0 else 1 for g in gavg]
    team_tot = {}
    for p, r in zip(allp, raw):
        t = team_tot.setdefault(p.get("teamId"), [0.0] * 4)
        for i in range(4):
            t[i] += r[i]
    for t in team_tot.values():
        for i in range(4):
            t[i] = t[i] if t[i] > 0 else 1
        t[2] = max(t[2], HEAL_FLOOR)
    return {id(p): (str(p.get("championId")),
                    [math.log((r[i] + 1) / gavg[i]) for i in range(4)],
                    [r[i] / team_tot[p.get("teamId")][i] for i in range(4)])
            for p, r in zip(allp, raw)}


# ===== 自己學習：遊戲改版 (新英雄、加強削弱、新的大亂鬥模式) 後自動跟上，不用等人更新 =====
# 選角時本來就會抓隊友的比賽，每場 10 個人的數字順便拿來更新「每隻英雄的平常水準」。
# 每場比賽都有版本號 (例如 16.24)，所以分成「這個版本」跟「之前版本」兩份：
#   - 用戶端換新版本 -> 這個版本的資料變成「之前版本」，重新開始累積
#   - 每看一筆新版本的資料，就重算「這隻英雄改版有變」的機率：
#       有變 (加強/削弱) -> 舊資料只當 PRIOR_CHANGED 筆，很快改用新版本的數字
#       沒變             -> 舊資料最多當 PRIOR_CAP 筆，數字比較穩
#       不確定           -> 照機率介於兩者之間
#   - 隊友戰績裡混到的舊版本比賽只當參考 (放進「之前版本」)，太舊的 (超過 KEEP_PATCHES 版) 不學
LEARN_FILE = os.path.join(APP_DIR, "niuma_learned.json")   # 只存在自己電腦 (有其他玩家的 id，不要上傳)
PROFILE_PATCH = "16.24"   # 內建基準 champ_profile_v2.json 是這個版本的比賽算的
PROFILE_N = 30            # 內建基準當幾筆；每舊一個版本減半
PRIOR_CAP = 200           # 沒變的英雄：舊資料最多當幾筆
PRIOR_CHANGED = 5         # 有變的英雄：舊資料只當幾筆
OLD_STORE_CAP = 400       # 「之前版本」最多存幾筆的份量 (越舊的版本每次改版再打對折)
# 「這隻英雄改版有沒有變」不是二選一，而是算機率 (貝氏)：
#   沒變 -> 新版本的平均應該跟舊的差不多 (只差運氣)；有變 -> 平常會差到 CHANGE_TAU (約 15%)
#   先假設一個版本大約 CHANGE_PRIOR 的英雄會被動到；再照「有變的機率」決定舊資料要算幾筆
CHANGE_TAU = 0.15
CHANGE_PRIOR = 0.3       # 模擬改版測過：這組比 v1.1 快 2~3 倍跟上，沒改的英雄一樣穩
SD_INFLATE = 1.0          # 單場數字的離散程度放大幾倍 (偶爾有極端場次，放大一點比較不會誤判)
LOG_SURE = 0.99           # 有變的機率超過這個才寫進紀錄檔 (只影響紀錄，不影響計算)
WINSOR_SD = 4.0           # 單場數字離這隻英雄平常超過 4 個標準差就截斷 (掛網 0 輸出這種，一場就能把平均拉歪)
KEEP_PATCHES = 2          # 只學最近幾個版本內的比賽
PATCHES_PER_YEAR = 24     # 一年大約 24 個版本 (16.24 的下一版是 17.1)
ARAM_MAPS = {12, 14}  # 嚎哭深淵、屠夫之橋：這兩張地圖上出現沒看過的模式，就當成新的大亂鬥模式
NOT_ARAM = {"KINGPORO"}   # 魄羅王這類活動模式數字沒辦法比，不算
LEVEL_MIN_PLAYERS = 200   # 看過這麼多位玩家 (90 天內) 之後，等級門檻改用自己看到的分布 (同樣的金字塔比例)
LEVEL_PCT = [97, 90, 70, 25, 10]
SCORE_VER = 4             # 評分算法版本：算法改了就加 1，存著的舊玩家分數會清掉 (不能跟新分數混著切門檻)
PLAYERS_KEEP = 5000       # 切門檻用的玩家分數只留最近這麼多位 (夠準了，檔案也不會一直變大)
DIM_NAMES = ["輸出", "減免", "治療", "控制"]
CHAMP_NAMES = {}          # 英雄 id -> 名字 (連上用戶端後讀，寫紀錄用)
_learn_lock = threading.RLock()


def _patch(v):
    """'16.24.846.9498' / '16.24.8469498+branch...' -> '16.24'；讀不懂回傳 None"""
    m = re.match(r"\s*(\d+)\.(\d+)", str(v or ""))
    return f"{int(m.group(1))}.{int(m.group(2))}" if m else None


def _pdist(newer, older):
    """兩個版本差幾版 (newer 比 older 新幾版；older 比較新時是負的)"""
    a, b = [int(x) for x in newer.split(".")], [int(x) for x in older.split(".")]
    return (a[0] - b[0]) * PATCHES_PER_YEAR + (a[1] - b[1])


def _empty():
    return {"n": 0.0, "s": [0.0] * 4, "ss": [0.0] * 4, "sh": [0.0] * 4}


def _scale(b, f):
    return {"n": b["n"] * f, "s": [x * f for x in b["s"]], "ss": [x * f for x in b["ss"]], "sh": [x * f for x in b["sh"]]}


def _merge(a, b):
    return {"n": a["n"] + b["n"], "s": [x + y for x, y in zip(a["s"], b["s"])],
            "ss": [x + y for x, y in zip(a["ss"], b["ss"])], "sh": [x + y for x, y in zip(a["sh"], b["sh"])]}


def _pseudo(e, n):
    """內建基準 (平均/標準差/占比) 換成「n 筆資料的總和」，才能跟學到的資料合併"""
    return {"n": n, "s": [n * m for m in e["mu"]], "ss": [n * (s * s + m * m) for m, s in zip(e["mu"], e["sd"])],
            "sh": [n * w for w in e["w"]]}


def _summary(b):
    """總和 -> 平均、標準差、占比"""
    n = max(b["n"], 1e-9)
    mu = [x / n for x in b["s"]]
    sd = [max(math.sqrt(max(ss / n - m * m, 0.0)), 0.15) for ss, m in zip(b["ss"], mu)]
    return {"mu": mu, "sd": sd, "w": [x / n for x in b["sh"]]}


def _load_learned():
    try:
        L = json.load(open(LEARN_FILE, encoding="utf-8"))
    except Exception:
        L = {}
    L.setdefault("patch", PROFILE_PATCH)
    for k, v in (("seen", {}), ("champs", {}), ("modes", []), ("players", {})):
        L.setdefault(k, v)
    if L.get("score_ver") != SCORE_VER:
        L["players"], L["score_ver"] = {}, SCORE_VER
    if isinstance(L["seen"], list):   # v1.1 的格式：不分版本
        L["seen"] = {L["patch"]: [int(x) for x in L["seen"] if str(x).isdigit()]}
    for c, e in list(L["champs"].items()):
        if "cur" not in e:            # v1.1 的格式：當成之前版本的資料
            L["champs"][c] = {"old": e, "cur": _empty(), "changed": False}
    return L


LEARNED = _load_learned()
_seen = {g for ids in LEARNED["seen"].values() for g in ids}
ARAM_MODES |= set(LEARNED["modes"])
_last_levels = None


def _prior(champ, e):
    """舊資料 = 內建基準 (越舊份量越小) + 之前版本學到的"""
    prof = PROFILE.get(champ)
    if prof is None:   # 內建沒有的新英雄：全體平均只當 5 筆，很快以自己看到的為準
        prior = _pseudo(PROFILE["_global"], 5)
    else:
        age = _pdist(LEARNED["patch"], PROFILE_PATCH)
        prior = _pseudo(prof, PROFILE_N * 0.5 ** max(age - 1, 0))
    return _merge(prior, e["old"]) if e else prior


def _p_changed(prior, cur):
    """這隻英雄在這個版本「有變」的機率，和差最多的項目 (項目, 差多少)"""
    if cur["n"] <= 0:
        return 0.0, None
    p, c = _summary(prior), _summary(cur)
    n_p = min(prior["n"], PRIOR_CAP)
    lbf, top = 0.0, None
    for i in range(4):
        if p["w"][i] < 0.05:   # 這隻英雄平常不負責的項目 (例如非補師的治療) 不看
            continue
        diff = c["mu"][i] - p["mu"][i]
        v0 = (p["sd"][i] * SD_INFLATE) ** 2 * (1 / cur["n"] + 1 / n_p)   # 沒變：只差運氣
        v1 = v0 + CHANGE_TAU ** 2                                         # 有變
        lbf += 0.5 * math.log(v0 / v1) + 0.5 * diff * diff * (1 / v0 - 1 / v1)
        if top is None or abs(diff) / math.sqrt(v0) > top[2]:
            top = (i, diff, abs(diff) / math.sqrt(v0))
    lbf = max(min(lbf, 50.0), -50.0)
    return 1 / (1 + (1 - CHANGE_PRIOR) / CHANGE_PRIOR * math.exp(-lbf)), top


def baseline(champ):
    """這隻英雄在這個版本的平常水準 (mu/sd/w)：舊資料要算幾筆，看「有變的機率」"""
    with _learn_lock:
        e = LEARNED["champs"].get(champ)
        prior = _prior(champ, e)
        if not e or e["cur"]["n"] <= 0:
            return _summary(prior)
        p1, _ = _p_changed(prior, e["cur"])
        pn = max(prior["n"], 1e-9)
        same = _summary(_merge(_scale(prior, min(pn, PRIOR_CAP) / pn), e["cur"]))
        if p1 < 1e-3:
            return same
        moved = _summary(_merge(_scale(prior, min(pn, PRIOR_CHANGED) / pn), e["cur"]))
        return {k: [(1 - p1) * a + p1 * b for a, b in zip(same[k], moved[k])] for k in ("mu", "sd", "w")}


def _check_change(champ, e):
    """有變的機率很高時寫一次紀錄 (每個版本每隻英雄最多一次)"""
    if e.get("changed"):
        return
    p1, top = _p_changed(_prior(champ, e), e["cur"])
    if p1 < LOG_SURE or top is None:
        return
    e["changed"] = True
    i, diff, _ = top
    nm = CHAMP_NAMES.get(champ, "英雄" + champ)
    if LEARNED["patch"] == PROFILE_PATCH:   # 還沒改版過：是你遇到的玩家跟內建基準不一樣
        print(f"{nm} 在你遇到的比賽裡跟內建基準不一樣 ({DIM_NAMES[i]} {math.exp(diff) - 1:+.0%})，改用自己看到的比賽為主")
    else:
        print(f"改版後 {nm} 的數字變了 ({DIM_NAMES[i]} {math.exp(diff) - 1:+.0%})，改用 {LEARNED['patch']} 的比賽為主")


def _rollover(new_patch):
    """用戶端 (或比賽) 出現新版本：這個版本的資料變成「之前版本」，重新開始累積。呼叫時要拿著鎖"""
    old_patch = LEARNED["patch"]
    d = _pdist(new_patch, old_patch)
    if d <= 0:
        return
    for e in LEARNED["champs"].values():
        old = _merge(_scale(e["old"], 0.5 ** d), _scale(e["cur"], 0.5 ** (d - 1)))
        if old["n"] > OLD_STORE_CAP:
            old = _scale(old, OLD_STORE_CAP / old["n"])
        e["old"], e["cur"], e["changed"] = old, _empty(), False
    LEARNED["patch"] = new_patch
    LEARNED["seen"] = {p: ids for p, ids in LEARNED["seen"].items() if 0 <= _pdist(new_patch, p) <= KEEP_PATCHES}
    _seen.clear()
    _seen.update(g for ids in LEARNED["seen"].values() for g in ids)
    print(f"偵測到遊戲改版 {old_patch} → {new_patch}：開始用新版本的比賽確認每隻英雄有沒有變")


def sync_patch(lcu):
    """問用戶端現在是哪個版本；比記錄的新就換版。順便讀英雄名字 (寫紀錄用)"""
    try:
        v = _patch(lcu.get("/lol-patch/v1/game-version"))
    except Exception:
        v = None
    if v:
        with _learn_lock:
            if _pdist(v, LEARNED["patch"]) > 0:
                _rollover(v)
    if not CHAMP_NAMES:
        try:
            for c in lcu.get("/lol-game-data/assets/v1/champion-summary.json") or []:
                if c.get("id", -1) > 0:
                    CHAMP_NAMES[str(c["id"])] = c.get("name") or c.get("alias")
        except Exception:
            pass


def learn_game(game):
    """把一場沒看過的大亂鬥加進每隻英雄的平常水準 (照比賽的版本放進「這個版本」或「之前版本」)"""
    gid = game.get("gameId")
    if gid is None or len(game.get("participants", [])) != 10:
        return
    with _learn_lock:
        if gid in _seen:
            return
        gp = _patch(game.get("gameVersion")) or LEARNED["patch"]
        if _pdist(gp, LEARNED["patch"]) > 0:   # 比賽比記錄的版本還新：改版了
            _rollover(gp)
        age = _pdist(LEARNED["patch"], gp)
        if age > KEEP_PATCHES:                 # 太舊的版本，數字已經不準，不學
            return
        _seen.add(gid)
        LEARNED["seen"].setdefault(gp, []).append(gid)
        for champ, lr, sh in game_rows(game).values():
            e = LEARNED["champs"].get(champ)
            if e is None:
                e = LEARNED["champs"][champ] = {"old": _empty(), "cur": _empty(), "changed": False}
                if champ not in PROFILE:
                    print(f"發現內建基準沒有的英雄 {CHAMP_NAMES.get(champ, champ)}，先用全體平均，開始自己累積")
            b = e["cur"] if age == 0 else e["old"]
            if WINSOR_SD:
                ref = _summary(_prior(champ, e))
                lr = [min(max(x, m - WINSOR_SD * sd), m + WINSOR_SD * sd) for x, m, sd in zip(lr, ref["mu"], ref["sd"])]
            b["n"] += 1
            for i in range(4):
                b["s"][i] += lr[i]
                b["ss"][i] += lr[i] ** 2
                b["sh"][i] += sh[i]
            if age == 0:
                _check_change(champ, e)


def adopt_mode(mode, map_id):
    """大亂鬥地圖上出現沒看過的模式 -> 自動當成大亂鬥一起算"""
    if not mode or mode in ARAM_MODES or mode in NOT_ARAM or map_id not in ARAM_MAPS:
        return
    with _learn_lock:
        ARAM_MODES.add(mode)
        LEARNED["modes"].append(mode)
    print(f"發現新的大亂鬥模式 {mode} (地圖 {map_id})，已自動加入計算")


def record_player(puuid, score):
    with _learn_lock:
        LEARNED["players"][puuid] = [round(score, 1), int(time.time())]


def current_levels():
    """看過夠多玩家後，門檻照自己看到的總分分布切 (前 3% 通天代…最後 10% 牛馬)；不夠就用內建門檻"""
    global _last_levels
    cut = time.time() - 90 * 86400
    with _learn_lock:
        t = sorted(v[0] for v in LEARNED["players"].values() if v[1] >= cut)
    if len(t) < LEVEL_MIN_PLAYERS:
        levels = LEVELS
    else:
        ths = [round(t[min(int(q / 100 * len(t)), len(t) - 1)]) for q in LEVEL_PCT]
        levels = [(th, name) for th, (_, name) in zip(ths, LEVELS)] + [LEVELS[-1]]
    if levels != _last_levels:
        if _last_levels is not None:
            print("等級門檻依最近看過的", len(t), "位玩家自動調整:", [th for th, _ in levels[:-1]])
        _last_levels = levels
    return levels


def save_learned():
    """存檔 (先寫暫存檔再換掉，寫到一半當掉也不會壞)；玩家只留 90 天內、最近 PLAYERS_KEEP 位"""
    with _learn_lock:
        cut = time.time() - 90 * 86400
        recent = sorted(((k, v) for k, v in LEARNED["players"].items() if v[1] >= cut), key=lambda kv: -kv[1][1])
        LEARNED["players"] = dict(recent[:PLAYERS_KEEP])
        tmp = LEARN_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(LEARNED, f, separators=(",", ":"))
            os.replace(tmp, LEARN_FILE)
        except Exception as e:
            print("存學習資料失敗:", e)


def team_perf(game, parts):
    """發揮 0~100，50 = 打出這隻英雄平常的水準 (做法參考大亂鬥專用評分 ARAM PIG)：
    1. 每項 = 自己每分鐘 ÷ 同場 10 人平均每分鐘 (打得快的場次大家都高，不會一起灌分)
    2. 跟同一隻英雄平常的倍數比 -> 換成百分位 (越極端加得越少，單一項灌不爆)
    3. 四項加權平均，權重 = 這隻英雄平常在隊上負責多少 (索拉卡主要看治療、安妮看輸出和控制)"""
    rows = game_rows(game)
    out = []
    for p in parts:
        champ, lr, _ = rows[id(p)]
        e = baseline(champ)
        ps = [phi((lr[i] - e["mu"][i]) / e["sd"][i]) for i in range(4)]
        out.append(100 * sum(w * q for w, q in zip(e["w"], ps)) / sum(e["w"]))
    return out


def is_healer(w):
    """補師：平常治療隊友占全隊 >= 30% 且平常輸出 < 18.5% = 索拉卡、娜米、索娜、巴德、姍娜這類
    (妮菈(18.9%)、凱爾、鏡爪、菲歐拉這種會補人的 carry 不算)"""
    return w[2] >= 0.30 and w[0] < 0.185


def carry_degree(w):
    """這隻英雄多像輸出角 0~1：輸出 ÷ (輸出 + 減免 + 控制)。
    不放治療：菲歐拉、凱爾這種會補血的 carry 才不會被當成輔助"""
    share = w[0] / max(w[0] + w[1] + w[3], 1e-9)
    return min(max((share - CARRY_LOW) / (CARRY_HIGH - CARRY_LOW), 0.0), 1.0)


def rel_score(diff, scale):
    """跟隊伍平均差多少換成 -10~+10 分，照差距連續算 (用排名的話，只差一點也會跳 5 分)"""
    return 10 * min(max(diff / scale, -1.0), 1.0)


def death_score(deaths, game_avg, champ):
    """死亡數：先除以整場 10 人平均 (大家都死很多的場次不吃虧)，再跟這隻英雄平常比 (要衝前面的英雄本來就容易死)"""
    usual = PROFILE.get(champ, {}).get("d", 1.0)
    return rel_score(usual - deaths / max(game_avg, 1), DEATH_SCALE)


def near_edge(score, levels):
    """總分離等級界線不到 EDGE 分時，說明差一點會變哪一級；不在界線旁回傳空字串"""
    gap, i = min((abs(score - th), i) for i, (th, _) in enumerate(levels[:-1]))
    if gap >= EDGE:
        return ""
    return f"差一點掉到{levels[i + 1][1]}" if score >= levels[i][0] else f"差一點升{levels[i][1]}"


def recent_weight(n_recent, n_old):
    """近期場次占總分多少；至少跟直接平均一樣多 (舊場次很少時，不會反而讓那幾場占太重)"""
    if not n_recent or not n_old:
        return 1.0 if n_recent else 0.0
    return max(min(RECENT_STEP * n_recent, RECENT_MAX), n_recent / (n_recent + n_old))


def shrink_score(score, n):
    """場數少的分數很不準，往平均靠：3 場只留約 4 成的差距，10 場約 8 成，打滿 GAMES 場不變"""
    keep = min(n / (n + SHRINK_K) * (GAMES + SHRINK_K) / GAMES, 1.0)
    return SCORE_MEAN + (score - SCORE_MEAN) * keep


def is_remake(game):
    """重開場；沒有時間資料的不當成重開場"""
    sec = game.get("gameDuration")
    return sec is not None and sec < MIN_GAME_SEC


def rank_of(values, mine):
    """mine 在隊上由大到小排第幾 (1~5)"""
    return sorted(values, reverse=True).index(mine) + 1


def game_score(game, puuid):
    """一場比賽的分數，從 100 分開始加減"""
    pid = None
    for ident in game.get("participantIdentities", []):
        if ident.get("player", {}).get("puuid") == puuid:
            pid = ident.get("participantId")
    me = next((p for p in game.get("participants", []) if p.get("participantId") == pid), None)
    if me is None:
        return None
    parts = [p for p in game["participants"] if p.get("teamId") == me.get("teamId")]
    team = [p["stats"] for p in parts]
    s = me["stats"]
    k, d, a = s.get("kills", 0), s.get("deaths", 0), s.get("assists", 0)

    team_kills = max(sum(t.get("kills", 0) for t in team), 1)
    kp = lambda t: (t.get("kills", 0) + t.get("assists", 0)) / team_kills       # 參團率
    gold = lambda t: t.get("goldEarned", 0)
    perfs = team_perf(game, parts)
    perf = perfs[parts.index(me)]

    score = 100.0
    # 一血
    if s.get("firstBloodKill"):
        score += 10
    elif s.get("firstBloodAssist"):
        score += 5
    # 多殺
    if s.get("pentaKills"):
        score += 20
    elif s.get("quadraKills"):
        score += 10
    elif s.get("tripleKills"):
        score += 5
    # 參團率、金錢：跟隊伍平均比
    w = baseline(str(me.get("championId")))["w"]
    healer = is_healer(w)
    kps, golds = [kp(t) for t in team], [gold(t) for t in team]
    # 參團率：補師的助攻本來就多，加分減半 (助攻排名跟參團率高度重疊，不另外算)
    r = rel_score(kp(s) - sum(kps) / len(kps), KP_SCALE)
    score += r * 0.5 if healer and r > 0 else r
    # 金錢：低於平均時，越像輸出角扣越多；坦克、輔助本來錢就少，少扣或不扣 (原版是「輔助不扣」，大亂鬥沒有位置，用英雄判斷)
    r = rel_score(gold(s) / max(sum(golds) / len(golds), 1) - 1, GOLD_SCALE)
    score += r if r > 0 else r * (0 if healer else carry_degree(w))
    # (ARAM 沒有視野和補刀意義，這兩項不算)
    # 原版的「傷害排名、金錢轉傷害比排名、傷害占比」只看輸出，補師和坦克會被低估
    # -> 換成「發揮」：跟同一隻英雄的平常水準比
    r = rank_of(perfs, perf)
    score += {1: 10, 2: 5}.get(r, 0)
    score += next((b for th, b in PERF_BONUS if perf >= th), PERF_PENALTY[1] if perf < PERF_PENALTY[0] else 0)

    # 擊殺占比 (原版最多 +40，坦克輔助很難拿到，減半)
    ks = k / team_kills
    if ks > 0.5:
        score += 20 if k > 15 else 10 if k > 10 else 5 if k > 5 else 0
    elif ks > 0.4:
        score += 10 if k > 15 else 5 if k > 10 else 2.5 if k > 5 else 0
    # 死亡數：跟這隻英雄平常比
    all_d = [p["stats"].get("deaths", 0) for p in game["participants"]]
    score += death_score(d, sum(all_d) / len(all_d), str(me.get("championId")))
    # KDA 微調
    score += (k + a) / max(d, 1) - 2 + (k - d) / 5 * kp(s)
    dmg_, tank_, heal_, cc_ = roles(s)
    return dict(score=score, win=bool(s.get("win")), k=k, d=d, a=a, perf=perf,
                dmg=dmg_, tank=tank_, heal=heal_, cc=cc_,
                created=game.get("gameCreation", 0) / 1000)


def stats_for(lcu, puuid):
    try:
        # 只要剛好 GAMES 場：要越多用戶端越慢 (5場≈1.8s、20場≈4.3s，要 50 場更慢)
        mh = lcu.get(f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex={GAMES - 1}")
    except Exception as e:
        print("讀不到戰績:", e)
        return None
    games = (mh or {}).get("games", {}).get("games", []) or []
    if len(games) < GAMES:
        # 用戶端會快取「第一次被要求的範圍」：別的程式先要過較少場，之後要 20 場也只會拿到那些
        print(f"注意：戰績列表只拿到 {len(games)} 場 (要 {GAMES} 場)，可能是用戶端快取")
    for g in games:   # 大亂鬥地圖上沒看過的模式 -> 自動加入
        adopt_mode(g.get("gameMode"), g.get("mapId"))
    aram = [g for g in games if g.get("gameMode") in ARAM_MODES][:GAMES]

    def fetch(gid):  # 要整場 10 個人的資料才能排名；抓過的比賽存起來，隊友之間共用
        if gid not in GAME_CACHE:
            try:
                GAME_CACHE[gid] = lcu.get(f"/lol-match-history/v1/games/{gid}")
            except Exception as e:
                print("讀不到單場", gid, e)
                return None
        return GAME_CACHE[gid]

    # 20 場同時抓 (DETAIL_POOL 限制全部加起來最多 6 個請求同時進行)
    details = [d for d in DETAIL_POOL.map(fetch, [g["gameId"] for g in aram]) if d and not is_remake(d)]
    for d in details:   # 每場 10 個人的數字順便拿來更新英雄的平常水準
        learn_game(d)
    results = [gs for gs in (game_score(d, puuid) for d in details) if gs]
    n = len(results)
    if n == 0:
        return None
    # 近期場次越多占越重；只有其中一種就直接平均
    cut = time.time() - RECENT_HOURS * 3600
    recent = [r["score"] for r in results if r["created"] >= cut]
    old = [r["score"] for r in results if r["created"] < cut]
    avg = lambda xs: sum(xs) / len(xs)
    if recent and old:
        rw = recent_weight(len(recent), len(old))
        score = avg(recent) * rw + avg(old) * (1 - rw)
    else:
        score = avg(recent or old)
    score = shrink_score(score, n)
    record_player(puuid, score)
    levels = current_levels()
    label = next(name for th, name in levels if score >= th)
    k = sum(r["k"] for r in results); d = sum(r["d"] for r in results); a = sum(r["a"] for r in results)
    return dict(n=n, wr=sum(r["win"] for r in results) / n * 100, kda=(k + a) / max(d, 1),
                k=k / n, d=d / n, a=a / n, score=score, label=label, edge=near_edge(score, levels),
                perf=sum(r["perf"] for r in results) / n,
                **{f: sum(r[f] for r in results) / n for f in ("dmg", "tank", "heal", "cc")})


def name_of(lcu, member):
    puuid = member.get("puuid")
    try:
        s = lcu.get(f"/lol-summoner/v2/summoners/puuid/{puuid}")
        if s.get("gameName"):
            return s["gameName"]
    except Exception:
        pass
    return member.get("gameName") or f"玩家{member.get('cellId', '?')}"


def format_line(nm, st, level=True, edge=True):
    """一位隊友一行。勝率在大亂鬥幾乎是雜訊 (驗證過預測不了任何東西)，改顯示場均實際數字。
    選角時間短，一行要短：傷=對英雄傷害 坦=減免傷害 補=治療隊友(不是補師就不顯示) 控=控制秒數"""
    if not st:
        return ("【未知】" if level else "") + f"{nm} 查無大亂鬥戰績"
    wan = lambda x: f"{x / 10000:.1f}萬"
    heal = f" 補{wan(st['heal'])}" if st["heal"] >= 3000 else ""
    few = f" (只有{st['n']}場)" if st["n"] < FEW_GAMES else ""
    mark = f"({st['edge']})" if edge and st["edge"] else ""
    body = (f"{nm} {st['score']:.0f}分{mark} KDA{st['kda']:.1f} "
            f"傷{wan(st['dmg'])} 坦{wan(st['tank'])}{heal} 控{st['cc']:.0f}秒{few}")
    return f"【{st['label']}】{body}" if level else body


def info_for(lcu, m):
    st = stats_for(lcu, m["puuid"])
    return name_of(lcu, m), st


def champ_select_conv(lcu):
    for c in lcu.get("/lol-chat/v1/conversations") or []:
        if c.get("type") == "championSelect":
            return c["id"]
    return None


def queue_is_aram(lcu):
    """這場選角是不是大亂鬥 (只在大亂鬥動作)。問不到回傳 None，等一下再問"""
    try:
        q = (lcu.get("/lol-gameflow/v1/session") or {}).get("gameData", {}).get("queue", {})
    except Exception:
        return None
    mode = q.get("gameMode")
    if not mode:
        return None
    adopt_mode(mode, q.get("mapId"))   # 沒看過的大亂鬥模式也自動加入
    if mode in ARAM_MODES:
        return True
    print(f"這場不是大亂鬥 ({mode})，不處理")
    return False


def warm_up(lcu, puuid):
    """先抓一次戰績，用戶端和 GAME_CACHE 都會記住，進選角時就不用等"""
    t0 = time.time()
    try:
        if stats_for(lcu, puuid):
            print(f"房間裡先抓好一位的戰績 ({time.time() - t0:.1f}s)")
    except Exception as e:
        print("先抓戰績失敗，進選角再抓:", e)


def prefetch_lobby(lcu, warmed):
    """在大亂鬥房間或排隊時，先抓自己和隊友 (陌生人要進選角才知道是誰)。warmed 記錄這次房間抓過的人"""
    try:
        lobby = lcu.get("/lol-lobby/v2/lobby") or {}
    except Exception:
        return
    if (lobby.get("gameConfig") or {}).get("gameMode") not in ARAM_MODES:
        return
    for m in lobby.get("members") or []:
        pu = m.get("puuid")
        if pu and pu not in warmed:
            warmed.add(pu)
            PLAYER_POOL.submit(warm_up, lcu, pu)


def send_team(lcu, done, ui, warmed=()):
    """隊友一個一個算，算好一個就顯示 (或發) 一個。done 記錄這場已經處理過的人，重試時不會重複。
    全部完成回傳 True。"""
    t0 = time.time()
    mode = SETTINGS["show"]
    sess = lcu.get("/lol-champ-select/v1/session")
    todo = [m for m in sess.get("myTeam", []) if m.get("puuid") and m["puuid"] not in done]
    todo.sort(key=lambda m: m["puuid"] not in warmed)   # 房間裡抓好的先出來
    # 先開始算，等聊天室的時間順便用掉
    futs = {PLAYER_POOL.submit(info_for, lcu, m): m["puuid"] for m in todo}
    conv = None
    if mode != "self":
        for _ in range(15):
            conv = champ_select_conv(lcu)
            if conv:
                break
            time.sleep(1)
        if not conv:
            print("找不到選角聊天室，等等重試")
            return False
    ok = True
    for f in as_completed(futs):
        pu = futs[f]
        try:
            nm, st = f.result()
        except Exception as e:
            print("算不出來，等等重試:", e)
            ok = False
            continue
        if lcu.get("/lol-gameflow/v1/gameflow-phase") != "ChampSelect":
            print("已離開選角，停止")
            return True
        if mode == "self":
            ui.board_add(nm, st)
            msg = format_line(nm, st)
        else:
            msg = format_line(nm, st, level=(mode == "chat_full"), edge=(mode == "chat_full"))
            lcu.req("POST", f"/lol-chat/v1/conversations/{conv}/messages", {"body": msg, "type": "chat"})
            time.sleep(SEND_DELAY)
        done.add(pu)
        print(f"{msg}  (進選角後 {time.time() - t0:.1f}s)")
    if ok:
        print(f"這場全部完成，共 {time.time() - t0:.1f}s")
    return ok


def main():
    test = "--test" in sys.argv
    if not test and not claim_instance():
        second_instance()
        return
    print(f"牛馬小幫手 v{VERSION} 啟動，等待英雄聯盟用戶端...")
    ui = None
    if not test:
        dpi_aware()
        if FROZEN:
            try:
                fix_autostart_path()
            except Exception as e:
                print("更新開機自動啟動路徑失敗:", e)
        ui = UI()
        s = read_settings()
        if s is None:   # 第一次打開：先選設定
            res = ui.call(lambda: settings_dialog(ui.root, first_run=True, running=False), wait=True)
            s = apply_settings(res) if res else write_settings()
        SETTINGS.update(s)
        print("設定:", describe_settings())
        if SETTINGS["show"] == "self" and not ui.ok:
            print("注意：視窗開不起來，「只給自己看」的小視窗不會出現")
        # 不擋住主程式：視窗 8 秒後自己關
        threading.Thread(target=popup, daemon=True, args=(startup_text(), 8)).start()
    lcu, sent_for, cur_key, done, is_aram, board, warmed = None, None, None, set(), None, False, set()
    while True:
        try:
            if lcu is None:
                c = find_client()
                if not c:
                    nap(15); continue
                lcu = LCU(*c)
                print("已連上用戶端")
                sync_patch(lcu)
                if test:
                    me = lcu.get("/lol-summoner/v1/current-summoner")
                    print(me.get("gameName"), stats_for(lcu, me["puuid"]))
                    save_learned()
                    return
            phase = lcu.get("/lol-gameflow/v1/gameflow-phase")
            if board and phase != "ChampSelect":   # 遊戲開始或有人秒退：小視窗收起來
                ui.board_close()
                board = False
            if phase in ("Lobby", "Matchmaking"):
                prefetch_lobby(lcu, warmed)
            elif phase not in ("ReadyCheck", "ChampSelect"):   # 打完一場戰績就變了，下次回房間重抓
                warmed.clear()
            if phase == "ReadyCheck" and SETTINGS["auto_accept"]:
                lcu.req("POST", "/lol-matchmaking/v1/ready-check/accept")
                print("已自動接受對戰")
                nap(1)
                continue
            if phase == "ChampSelect":
                sess = lcu.get("/lol-champ-select/v1/session")
                key = sess.get("gameId") or sess.get("chatDetails", {}).get("multiUserChatId")
                if key != sent_for:
                    if key != cur_key:  # 新的一場：清空「已處理」名單
                        print("進入選角", key)
                        cur_key, done, is_aram = key, set(), None
                        sync_patch(lcu)
                    if is_aram is None:
                        is_aram = queue_is_aram(lcu)
                        if is_aram is False:
                            sent_for = key
                    if is_aram:
                        if SETTINGS["show"] == "self" and not board:
                            ui.board_open(sum(1 for m in sess.get("myTeam", []) if m.get("puuid")))
                            board = True
                        if send_team(lcu, done, ui, warmed):
                            sent_for = key  # 全部完成才記住，中途失敗下一輪只補沒處理的人
                            save_learned()
            nap(2)
        except Exception as e:
            print("連線中斷，重新尋找用戶端:", e)
            lcu = None
            nap(5)


if __name__ == "__main__":
    main()
