# -*- coding: utf-8 -*-
"""選角時把隊友的「牛馬評價 + KDA + 場均傷害/減免/治療/控制」發到選角聊天室。
只使用英雄聯盟用戶端本機的 LCU API，不讀寫遊戲記憶體。
用法: python niuma.py          (常駐，每次進選角自動發；也可以包成 exe 直接雙擊)
      python niuma.py --test   (只印出自己最近戰績，不發訊息)
已經在執行時再開一次 = 問要不要關閉它
"""
import base64, ctypes, json, math, os, re, ssl, subprocess, sys, threading, time, urllib.request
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
TITLE = "牛馬小幫手"
user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
user32.MessageBoxTimeoutW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                      ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
MB_YESNO, MB_ICONQUESTION, MB_ICONINFORMATION, MB_TOPMOST, IDYES = 0x4, 0x20, 0x40, 0x40000, 6


def popup(text, seconds):
    """跳出小視窗，幾秒後自動關掉 (會等它關掉才回來)"""
    try:
        user32.MessageBoxTimeoutW(None, text, TITLE, MB_ICONINFORMATION | MB_TOPMOST, 0, seconds * 1000)
    except Exception:
        pass


# 只允許開一個：已經有一個在跑，就問要不要關掉它
_mutex = kernel32.CreateMutexW(None, False, "niuma_single_instance")
if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
    if user32.MessageBoxW(None, "牛馬小幫手已經在執行中。\n\n要關閉它嗎？", TITLE,
                          MB_YESNO | MB_ICONQUESTION | MB_TOPMOST) == IDYES:
        h = kernel32.OpenEventW(0x0002, False, "niuma_quit_event")   # EVENT_MODIFY_STATE
        if h:
            kernel32.SetEvent(h)
    sys.exit(0)
_quit = kernel32.CreateEventW(None, True, False, "niuma_quit_event")


def ask_autostart():
    """exe 第一次打開時問要不要開機自動啟動 (寫在使用者的 Run 登錄，不用管理員；
    之後可以在 Windows「設定 → 應用程式 → 啟動」關掉)。exe 搬了位置會自動更新路徑"""
    if not FROZEN:
        return
    import winreg
    run = r"Software\Microsoft\Windows\CurrentVersion\Run"
    me = f'"{sys.executable}"'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run) as k:
            cur = winreg.QueryValueEx(k, "NiumaHelper")[0]
    except OSError:
        cur = None
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\NiumaHelper") as k:
            asked = winreg.QueryValueEx(k, "AskedAutostart")[0]
    except OSError:
        asked = 0
    if cur:
        if cur != me:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "NiumaHelper", 0, winreg.REG_SZ, me)
        return
    if asked:
        return
    yes = user32.MessageBoxW(None, "要讓牛馬小幫手開機自動啟動嗎？\n\n之後可以在 Windows「設定 → 應用程式 → 啟動」關掉。",
                             TITLE, MB_YESNO | MB_ICONQUESTION | MB_TOPMOST) == IDYES
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\NiumaHelper") as k:
        winreg.SetValueEx(k, "AskedAutostart", 0, winreg.REG_DWORD, 1)
    if yes:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "NiumaHelper", 0, winreg.REG_SZ, me)
        print("已設定開機自動啟動")


def nap(sec):
    """等 sec 秒；期間有人要求關閉 (再點一次程式選「是」) 就結束"""
    if kernel32.WaitForSingleObject(_quit, int(sec * 1000)) == 0:
        print("收到關閉要求，結束")
        save_learned()
        popup("牛馬小幫手已關閉。", 3)
        os._exit(0)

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
RECENT_HOURS = 5     # 最近 5 小時的場次權重 80%，其餘 20%
# 門檻用 2026-12-20 抓的 244 位大亂鬥玩家 (3,432 場) 總分分布校正 (發揮改成 ARAM PIG 做法之後重算)
LEVELS = [(138, "通天代"),   # 前 3%
          (132, "小代"),     # 前 3~10%
          (122, "上等馬"),   # 前 10~30%
          (110, "中等馬"),   # 中間 30~75%
          (105, "下等馬"),   # 後 10~25%
          (-1e9, "牛馬")]    # 最後 10%


# 每隻英雄在大亂鬥裡四項的「平常水準」(build 一次存檔，選角時不用多抓資料)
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
    # 隊內排名：第1名 +10、第2名 +5；參團率和金錢墊底會扣分
    r = rank_of([kp(t) for t in team], kp(s))
    score += {1: 10, 2: 5, 4: -5, 5: -10}.get(r, 0)
    r = rank_of([gold(t) for t in team], gold(s))
    # 補師不扣金錢分 (原版是「輔助不扣」；大亂鬥沒有位置，用英雄判斷：
    # 平常治療隊友占全隊 >= 30% 且平常輸出 < 18.5% = 索拉卡、娜米、索娜、巴德、姍娜這類；
    #  妮菈(18.9%)、凱爾、鏡爪、菲歐拉這種會補人的 carry 不算)
    w = baseline(str(me.get("championId")))["w"]
    healer = w[2] >= 0.30 and w[0] < 0.185
    score += {1: 10, 2: 5}.get(r, 0) if healer else {1: 10, 2: 5, 4: -5, 5: -10}.get(r, 0)
    # (ARAM 沒有視野和補刀意義，這兩項不算)
    # 原版的「傷害排名、金錢轉傷害比排名、傷害占比」只看輸出，補師和坦克會被低估
    # -> 換成「發揮」：跟同一隻英雄的平常水準比
    r = rank_of(perfs, perf)
    score += {1: 10, 2: 5}.get(r, 0)
    score += next((b for th, b in PERF_BONUS if perf >= th), PERF_PENALTY[1] if perf < PERF_PENALTY[0] else 0)

    # 擊殺占比
    ks = k / team_kills
    if ks > 0.5:
        score += 40 if k > 15 else 20 if k > 10 else 10 if k > 5 else 0
    elif ks > 0.4:
        score += 20 if k > 15 else 10 if k > 10 else 5 if k > 5 else 0
    # 助攻：改成隊內排名 (原版「助攻占比」在大亂鬥 64% 的人都拿得到，平均 +16 分，比其他項目加起來還多)
    ast_ = lambda t: t.get("assists", 0)
    r = rank_of([ast_(t) for t in team], ast_(s))
    score += {1: 10, 2: 5}.get(r, 0)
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
    details = [d for d in DETAIL_POOL.map(fetch, [g["gameId"] for g in aram]) if d]
    for d in details:   # 每場 10 個人的數字順便拿來更新英雄的平常水準
        learn_game(d)
    results = [gs for gs in (game_score(d, puuid) for d in details) if gs]
    n = len(results)
    if n == 0:
        return None
    # 最近 5 小時 80%、其他 20%；只有其中一種就直接平均
    cut = time.time() - RECENT_HOURS * 3600
    recent = [r["score"] for r in results if r["created"] >= cut]
    old = [r["score"] for r in results if r["created"] < cut]
    avg = lambda xs: sum(xs) / len(xs)
    if recent and old:
        score = avg(recent) * 0.8 + avg(old) * 0.2
    else:
        score = avg(recent or old)
    record_player(puuid, score)
    label = next(name for th, name in current_levels() if score >= th)
    k = sum(r["k"] for r in results); d = sum(r["d"] for r in results); a = sum(r["a"] for r in results)
    return dict(n=n, wr=sum(r["win"] for r in results) / n * 100, kda=(k + a) / max(d, 1),
                k=k / n, d=d / n, a=a / n, score=score, label=label,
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


def line_for(lcu, m):
    st = stats_for(lcu, m["puuid"])
    nm = name_of(lcu, m)
    if st:
        # 勝率在大亂鬥幾乎是雜訊 (驗證過預測不了任何東西)，改顯示場均實際數字
        # 選角時間短，一行要短：場均 傷=對英雄傷害 坦=減免傷害 補=治療隊友(不是補師就不顯示) 控=控制秒數
        wan = lambda x: f"{x / 10000:.1f}萬"
        heal = f" 補{wan(st['heal'])}" if st["heal"] >= 3000 else ""
        few = f" (只有{st['n']}場)" if st["n"] < GAMES else ""
        return (f"【{st['label']}】{nm} {st['score']:.0f}分 KDA{st['kda']:.1f} "
                f"傷{wan(st['dmg'])} 坦{wan(st['tank'])}{heal} 控{st['cc']:.0f}秒{few}")
    return f"【未知】{nm} 查無大亂鬥戰績"


def champ_select_conv(lcu):
    for c in lcu.get("/lol-chat/v1/conversations") or []:
        if c.get("type") == "championSelect":
            return c["id"]
    return None


def send_team(lcu, done):
    """5 個隊友同時算，誰先算好就先發誰。done 記錄這場已經發過的人，重試時不會重複發。
    全部發完回傳 True。"""
    t0 = time.time()
    sess = lcu.get("/lol-champ-select/v1/session")
    todo = [m for m in sess.get("myTeam", []) if m.get("puuid") and m["puuid"] not in done]
    # 先開始算，等聊天室的時間順便用掉
    futs = {PLAYER_POOL.submit(line_for, lcu, m): m["puuid"] for m in todo}
    conv = None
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
            ln = f.result()
        except Exception as e:
            print("算不出來，等等重試:", e)
            ok = False
            continue
        if lcu.get("/lol-gameflow/v1/gameflow-phase") != "ChampSelect":
            print("已離開選角，停止發送")
            return True
        lcu.req("POST", f"/lol-chat/v1/conversations/{conv}/messages", {"body": ln, "type": "chat"})
        done.add(pu)
        print(f"{ln}  (進選角後 {time.time() - t0:.1f}s)")
        time.sleep(SEND_DELAY)
    if ok:
        print(f"這場全部發完，共 {time.time() - t0:.1f}s")
    return ok


def main():
    test = "--test" in sys.argv
    print("牛馬勝率小幫手啟動，等待英雄聯盟用戶端...")
    if not test:
        try:
            ask_autostart()
        except Exception as e:
            print("設定開機自動啟動失敗:", e)
        # 不擋住主程式：視窗 8 秒後自己關
        threading.Thread(target=popup, daemon=True, args=(
            "牛馬小幫手已啟動，在背景執行。\n\n"
            "・配對成功會自動按接受\n"
            "・進選角會把隊友評價發到聊天室\n\n"
            "要關閉：再點一次程式，選「是」。", 8)).start()
    lcu, sent_for, cur_key, done = None, None, None, set()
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
            if phase == "ReadyCheck":
                lcu.req("POST", "/lol-matchmaking/v1/ready-check/accept")
                print("已自動接受對戰")
                nap(1)
                continue
            if phase == "ChampSelect":
                sess = lcu.get("/lol-champ-select/v1/session")
                key = sess.get("gameId") or sess.get("chatDetails", {}).get("multiUserChatId")
                if key != sent_for:
                    if key != cur_key:  # 新的一場：清空「已發送」名單
                        print("進入選角", key)
                        cur_key, done = key, set()
                        sync_patch(lcu)
                        try:   # 自己正在排的如果是沒看過的大亂鬥模式，也自動加入
                            q = (lcu.get("/lol-gameflow/v1/session") or {}).get("gameData", {}).get("queue", {})
                            adopt_mode(q.get("gameMode"), q.get("mapId"))
                        except Exception:
                            pass
                    if send_team(lcu, done):
                        sent_for = key  # 全部發完才記住，中途失敗下一輪只補沒發的人
                        save_learned()
            nap(2)
        except Exception as e:
            print("連線中斷，重新尋找用戶端:", e)
            lcu = None
            nap(5)


if __name__ == "__main__":
    main()
