#!/usr/bin/env python3
"""
step1_collect_logs_fast.py  ―  全コンテスト・全年対応 並列ダウンロード版

使い方:
  # 特定コンテスト・年を指定
  python3 step1_collect_logs_fast.py -c cqww_cw -y 2024
  python3 step1_collect_logs_fast.py -c cqww_ssb -y 2023 2024

  # コンテスト種別の全年を一括
  python3 step1_collect_logs_fast.py -c cqww_cw --all-years
  python3 step1_collect_logs_fast.py -c iaru --all-years

  # 並列数調整・テスト
  python3 step1_collect_logs_fast.py -c cqww_cw -y 2024 -w 8
  python3 step1_collect_logs_fast.py -c cqww_cw -y 2024 -n 50

利用可能なコンテスト識別子:
  iaru       IARU HF World Championship (2018-2025)
  cqww_cw    CQ WW DX CW  (2005-2025)
  cqww_ssb   CQ WW DX SSB (2005-2025)
  cqwpx_cw   CQ WPX CW    (2008-2025)
  cqwpx_ssb  CQ WPX SSB   (2008-2025)
  waedc_cw   WAE DX CW    (2017-)   ※順位表経由・1局ずつ取得
  waedc_ssb  WAE DX SSB   (2017-)   ※順位表経由・1局ずつ取得
  dx9a       9A DX        (2023-)

所要時間目安 (workers=6):
  IARU    : 約4,000件 → 約12分
  CQ WW   : 約35,000件/年 → 約90-120分/年
  CQ WPX  : 約10,000件/年 → 約25-35分/年
  9A DX   : 約1,500件/年 → 約7分/年（並列数は3に制限）

保存先:
  ~/contest_logs/raw/{contest_key}_{year}/  ← 年ごとにディレクトリを分ける
"""

import re, time, argparse, sys, html
import urllib.request, urllib.error, urllib.parse
from pathlib import Path
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock, get_ident

# ---- i18n -------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).parent))
try:
    from contest_utils import msg
except ImportError:
    import locale as _lc, os as _os
    def _dlang():
        for v in [_os.environ.get(e, '') for e in ('LANG', 'LC_ALL', 'LANGUAGE')]:
            if v: return 'ja' if v.lower().startswith('ja') else 'en'
        if sys.platform == 'win32':
            # 「地域の形式」ではなくOSの表示言語(UI言語)で判定する
            try:
                import ctypes
                lid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
                return 'ja' if (lid & 0x3FF) == 0x11 else 'en'
            except Exception:
                return 'en'
        try:
            _lc.setlocale(_lc.LC_ALL, '')
            lc = _lc.getlocale()[0] or ''
            if lc.lower().startswith('ja'): return 'ja'
        except Exception: pass
        return 'en'
    _L = _dlang()
    def msg(ja, en=''): return ja if _L == 'ja' else (en or ja)
# -----------------------------------------------------------------------------

# ---- コンテスト定義 -------------------------------------------------------

# 年リストの一次情報は contest_utils.available_years()（開催日ベースで自動導出）。
# import できない場合のみ以下の静的レンジにフォールバックする。
try:
    from contest_utils import available_years as _available_years
except ImportError:
    _available_years = None

_STATIC_YEARS = {
    "iaru":      list(range(2018, 2026)),
    "cqww_cw":   list(range(2005, 2026)),
    "cqww_ssb":  list(range(2005, 2026)),
    "cqwpx_cw":  list(range(2008, 2026)),
    "cqwpx_ssb": list(range(2008, 2026)),
    # Open Log が遡れるのは2017年から（順位表自体は2014年からある）
    "waedc_cw":  list(range(2017, 2026)),
    "waedc_ssb": list(range(2017, 2026)),
    "dx9a":      list(range(2023, 2026)),
}

def contest_years(contest_key: str) -> list:
    if _available_years is not None:
        try:
            return _available_years(contest_key)
        except Exception:
            pass
    return _STATIC_YEARS[contest_key]

# 既知の IARU 年別URL（キャッシュ）。未知の年は resolve_iaru_iid() が
# 既知ページの「Public logs are available for these years:」リンクから自動解決する。
IARU_YEAR_URLS = {
    2018: "https://contests.arrl.org/publiclogs.php?eid=4&iid=202",
    2019: "https://contests.arrl.org/publiclogs.php?eid=4&iid=683",
    2020: "https://contests.arrl.org/publiclogs.php?eid=4&iid=714",
    2021: "https://contests.arrl.org/publiclogs.php?eid=4&iid=997",
    2022: "https://contests.arrl.org/publiclogs.php?eid=4&iid=1022",
    2023: "https://contests.arrl.org/publiclogs.php?eid=4&iid=1053",
    2024: "https://contests.arrl.org/publiclogs.php?eid=4&iid=1064",
    2025: "https://contests.arrl.org/publiclogs.php?eid=4&iid=1110",
}

# 年ページ内リンク: <a href="publiclogs.php?eid=4&iid=NNN">YYYY</a>
_IARU_YEAR_LINK_RE = re.compile(
    r'href="(?:https?://contests\.arrl\.org/)?publiclogs\.php\?eid=4&(?:amp;)?iid=(\d+)"[^>]*>\s*(\d{4})\s*<',
    re.IGNORECASE)

_iaru_resolved = False

def resolve_iaru_iid(year: int) -> str | None:
    """
    IARU の年別URLを返す。IARU_YEAR_URLS になければ、既知の最新ページを
    1回取得して年→iidリンク一覧をスクレイプし、IARU_YEAR_URLS を更新する。
    """
    global _iaru_resolved
    if year in IARU_YEAR_URLS:
        return IARU_YEAR_URLS[year]
    if _iaru_resolved:
        return None
    _iaru_resolved = True

    seed_url = IARU_YEAR_URLS[max(IARU_YEAR_URLS)]
    seed_html = fetch(seed_url)
    if not seed_html:
        return None
    found = 0
    for iid, y in _IARU_YEAR_LINK_RE.findall(seed_html):
        y = int(y)
        if y not in IARU_YEAR_URLS:
            IARU_YEAR_URLS[y] = \
                f"https://contests.arrl.org/publiclogs.php?eid=4&iid={iid}"
            found += 1
    if found:
        print(msg(f"  IARU 年別URLを自動解決: {found}件追加",
                  f"  IARU year URLs auto-resolved: {found} added"))
    return IARU_YEAR_URLS.get(year)

SSN_TABLE = {
    "iaru":      {2018:45,2019:68,2020:20,2021:30,2022:95,2023:145,2024:180,2025:160},
    "cqww_cw":   {2005:30,2006:15,2007:10,2008:5,2009:3,2010:18,2011:55,2012:90,
                  2013:115,2014:110,2015:80,2016:55,2017:35,2018:25,2019:5,
                  2020:10,2021:40,2022:105,2023:160,2024:190,2025:170},
    "cqww_ssb":  {2005:30,2006:20,2007:12,2008:5,2009:3,2010:15,2011:45,2012:80,
                  2013:110,2014:105,2015:75,2016:50,2017:30,2018:20,2019:8,
                  2020:8,2021:35,2022:98,2023:155,2024:185,2025:165},
    "cqwpx_cw":  {2008:8,2009:5,2010:12,2011:40,2012:75,2013:100,2014:98,
                  2015:70,2016:45,2017:28,2018:22,2019:12,2020:12,2021:25,
                  2022:90,2023:148,2024:178,2025:155},
    "cqwpx_ssb": {2008:8,2009:5,2010:10,2011:30,2012:65,2013:88,2014:92,
                  2015:65,2016:40,2017:25,2018:18,2019:10,2020:10,2021:22,
                  2022:80,2023:140,2024:170,2025:148},
}

# ---- 9A DX (9adx-contest.com) -------------------------------------------
# 年ごとのページ public_logs_YYYY.php に各局のログへのリンクが並ぶ。
# リンク先は public_logs_YYYY/<開催初日>_<コール>.log（コール中の / は - に置換）。
# 公開ログが無い年のページは 404。https は応答しないので http で取得する。
def dx9a_list_url(year: int) -> str:
    return f"http://9adx-contest.com/public_logs_{year}.php"

_DX9A_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_")

# ---- WAEDC (DARC dxhf2) ----------------------------------------------------
# WAEDCには公開ログのディレクトリが存在しない。年ごとの順位表から参加局の
# コールサインを得て、1局ずつ Open Log の CGI を叩く必要がある。
# 注意: user.cgi に form= を渡すと約45KBのメニューHTMLが付いてくる。渡さなければ
# 省かれ、<pre> 内のCabrillo本文はバイト単位で同一（2.3万件で約1GBの差）。
WAEDC_DEFS = {
    "waedc_cw":  {"host": "waecwlog",  "contest": "waecw"},
    "waedc_ssb": {"host": "waessblog", "contest": "waessb"},
}
_WAEDC_ROW_RE  = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_WAEDC_CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
_WAEDC_PRE_RE  = re.compile(r"<pre[^>]*>(.*?)</pre>", re.S | re.I)
_WAEDC_TAG_RE  = re.compile(r"<[^>]+>")
_WAEDC_TH_RE   = re.compile(r"<th[\s>]", re.I)
_WAEDC_CALL_RE = re.compile(r"^[A-Z0-9/]{3,}$")

def waedc_list_url(contest_key: str, year: int) -> str:
    host = WAEDC_DEFS[contest_key]["host"]
    q = urllib.parse.urlencode({"year": year, "type": "EU/NonEU",
                                "form": "referat", "Los/Go": "Los/Go"})
    return f"https://dxhf2.darc.de/~{host}/arch_res.cgi?{q}"

def waedc_log_url(contest_key: str, year: int, call: str) -> str:
    d = WAEDC_DEFS[contest_key]
    q = urllib.parse.urlencode({"call": call, "fc": "req_olog",
                                "contest": d["contest"], "edition": "2000",
                                "lang": "en", "status": "show", "jahr": year})
    return f"https://dxhf2.darc.de/~{d['host']}/user.cgi?{q}"

def waedc_calls_from_results(html_text: str) -> list:
    """順位表HTMLの2列目からコールサインを拾う（重複は除く）。"""
    calls, seen = [], set()
    for row in _WAEDC_ROW_RE.findall(html_text):
        # 見出し行を除く。除かないと "Callsign" が大文字化されてコールサインの
        # パターンに一致してしまう
        if _WAEDC_TH_RE.search(row):
            continue
        cells = _WAEDC_CELL_RE.findall(row)
        if len(cells) < 3:
            continue
        v = html.unescape(_WAEDC_TAG_RE.sub("", cells[1])).strip().upper()
        if _WAEDC_CALL_RE.match(v) and v not in seen:
            seen.add(v)
            calls.append(v)
    return calls

def waedc_extract_cabrillo(page: str) -> str | None:
    """Open Logページの <pre> からCabrillo本文を取り出す。"""
    m = _WAEDC_PRE_RE.search(page)
    if not m:
        return None
    text = html.unescape(_WAEDC_TAG_RE.sub("", m.group(1))).lstrip("\r\n")
    return text if "START-OF-LOG" in text else None


CONTEST_DEFS = {
    "iaru": {
        "years": lambda: contest_years("iaru"),
        "get_list_url": lambda y: resolve_iaru_iid(y),
        "base_url": "https://contests.arrl.org",
        "log_type": "arrl",
    },
    "cqww_cw": {
        "years": lambda: contest_years("cqww_cw"),
        "get_list_url": lambda y: f"https://cqww.com/publiclogs/{y}cw/",
        "base_url": "https://cqww.com",
        "log_type": "cqdir",
    },
    "cqww_ssb": {
        "years": lambda: contest_years("cqww_ssb"),
        "get_list_url": lambda y: f"https://cqww.com/publiclogs/{y}ph/",
        "base_url": "https://cqww.com",
        "log_type": "cqdir",
    },
    "cqwpx_cw": {
        "years": lambda: contest_years("cqwpx_cw"),
        "get_list_url": lambda y: f"https://cqwpx.com/publiclogs/{y}cw/",
        "base_url": "https://cqwpx.com",
        "log_type": "cqdir",
    },
    "cqwpx_ssb": {
        "years": lambda: contest_years("cqwpx_ssb"),
        "get_list_url": lambda y: f"https://cqwpx.com/publiclogs/{y}ph/",
        "base_url": "https://cqwpx.com",
        "log_type": "cqdir",
    },
    # 相手は動的CGIの1台構成なので、既定の並列数では負荷をかけすぎる。
    # max_workers で上限を絞る（1リクエスト1.5〜2.0秒かかる）。
    "waedc_cw": {
        "years": lambda: contest_years("waedc_cw"),
        "get_list_url": lambda y: waedc_list_url("waedc_cw", y),
        "base_url": "https://dxhf2.darc.de",
        "log_type": "waedc",
        "max_workers": 3,
    },
    "waedc_ssb": {
        "years": lambda: contest_years("waedc_ssb"),
        "get_list_url": lambda y: waedc_list_url("waedc_ssb", y),
        "base_url": "https://dxhf2.darc.de",
        "log_type": "waedc",
        "max_workers": 3,
    },
    # 個人運営規模のサイトなので、WAEDC と同じく並列数を絞る
    "dx9a": {
        "years": lambda: contest_years("dx9a"),
        "get_list_url": lambda y: dx9a_list_url(y),
        "base_url": "http://9adx-contest.com",
        "log_type": "dx9a",
        "max_workers": 3,
    },
}

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"}
BASE_SAVE = Path(__file__).resolve().parent / "raw"

# ---- HTMLパーサー ----------------------------------------------------------

class LogListParser(HTMLParser):
    def __init__(self, base_url, log_type, list_url=""):
        super().__init__()
        self.base_url = base_url
        self.log_type = log_type
        if list_url and not list_url.endswith("/"):
            list_url = list_url.rsplit("/", 1)[0] + "/"
        self.list_dir = list_url
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag != "a": return
        href = dict(attrs).get("href","")
        if not href: return

        if self.log_type == "arrl":
            if "showpubliclog.php" in href:
                url = href if href.startswith("http") \
                      else self.base_url + "/" + href.lstrip("/")
                self.urls.append(url)

        elif self.log_type in ("cqdir", "dx9a"):
            low = href.lower()
            if any(low.endswith(ext) for ext in (".log",".cbr",".txt")):
                if href.startswith("http"):
                    url = href
                elif href.startswith("/"):
                    url = self.base_url + href
                else:
                    url = self.list_dir + href.lstrip("/")
                self.urls.append(url)

# ---- ネットワーク ----------------------------------------------------------

def fetch(url: str, retries: int = 3, timeout: int = 25) -> str | None:
    req = urllib.request.Request(url, headers=HEADERS)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                for enc in ("utf-8","latin-1","cp1252"):
                    try: return raw.decode(enc)
                    except: pass
                return raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (403,404): return None
            time.sleep(min(2**attempt, 8))
        except Exception:
            time.sleep(min(2**attempt, 8))
    return None

def safe_filename(call: str) -> str:
    return re.sub(r"[^\w\-]", "_", call)

def extract_callsign(text: str) -> str | None:
    m = re.search(r"^CALLSIGN:\s*(\S+)", text, re.MULTILINE|re.IGNORECASE)
    return m.group(1).upper() if m else None

# ---- ワーカー --------------------------------------------------------------
_lock = Lock()
_cnt  = {"done":0,"skip":0,"fail":0}

def expected_path_from_url(url: str, save_dir: Path, log_type: str) -> Path | None:
    """
    URLから保存先ファイル名を推定する（フェッチ前スキップ用）。
    cqdir型はURL末尾がほぼコールサイン（例: ja1abc.log → JA1ABC.txt）。
    CALLSIGNヘッダと不一致の稀なケースは推定パスが存在せず再取得されるだけで安全。
    arrl型はURLにコールサインを含まないため推定不可（Noneを返す）。
    """
    if log_type == "waedc":
        # waedc型はURLのcallパラメータがそのままコールサイン
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        call = (qs.get("call") or [""])[0].strip().upper()
        return save_dir / f"{safe_filename(call)}.txt" if call else None
    if log_type not in ("cqdir", "dx9a"):
        return None
    stem = url.rstrip("/").rsplit("/", 1)[-1]
    stem = re.sub(r"\.(log|cbr|txt)$", "", stem, flags=re.IGNORECASE)
    if log_type == "dx9a":
        # 2025-12-20_9A1AA → 9A1AA（/ を含むコールは - になっているので
        # CALLSIGN ヘッダ由来の名前と一致せず、再取得されるだけ）
        stem = _DX9A_DATE_PREFIX_RE.sub("", stem)
    if not stem:
        return None
    return save_dir / f"{safe_filename(stem.upper())}.txt"

def download_one(url: str, save_dir: Path, resume: bool,
                 log_type: str = "cqdir") -> str:
    # フェッチ前スキップ: URL由来のファイル名が既存ならダウンロード自体を省略
    if resume:
        exp = expected_path_from_url(url, save_dir, log_type)
        if exp is not None and exp.exists():
            with _lock: _cnt["skip"] += 1
            return "skip"

    content = fetch(url)
    if not content:
        with _lock: _cnt["fail"] += 1
        return "fail"

    if log_type == "waedc":
        # HTMLページの <pre> からCabrillo本文を取り出す。順位表に載っていても
        # Open Logが出ない局はここでNoneになる（チェックログ等）。
        content = waedc_extract_cabrillo(content)
        if not content:
            with _lock: _cnt["fail"] += 1
            return "fail"

    call = extract_callsign(content)
    if not call:
        with _lock: _cnt["fail"] += 1
        return "fail"

    path = save_dir / f"{safe_filename(call)}.txt"
    if resume and path.exists():
        with _lock: _cnt["skip"] += 1
        return "skip"

    # 中断時に不完全なファイルを「完了」として残さないよう、一時ファイルに
    # 書いてから rename する
    tmp = path.with_suffix(path.suffix + f".part{get_ident()}")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    with _lock: _cnt["done"] += 1
    return "new"

# ---- 1年分収集 -------------------------------------------------------------

def collect_year(contest_key: str, year: int, workers: int,
                 max_logs: int | None, resume: bool) -> int:
    defn = CONTEST_DEFS[contest_key]
    list_url = defn["get_list_url"](year)
    if not list_url:
        print(msg(f"  [{contest_key}/{year}] URL未定義",
                  f"  [{contest_key}/{year}] URL not defined"))
        return 0

    save_dir = BASE_SAVE / f"{contest_key}_{year}"
    save_dir.mkdir(parents=True, exist_ok=True)

    list_html = fetch(list_url)
    if not list_html:
        print(msg(f"  [{contest_key}/{year}] 一覧取得失敗: {list_url}",
                  f"  [{contest_key}/{year}] Failed to fetch list: {list_url}"))
        return 0

    if defn["log_type"] == "waedc":
        # 順位表から参加局を得て、1局ずつのOpen Log URLに展開する
        calls = waedc_calls_from_results(list_html)
        urls = [waedc_log_url(contest_key, year, c) for c in calls]
    else:
        parser = LogListParser(defn["base_url"], defn["log_type"], list_url)
        parser.feed(list_html)
        urls = parser.urls

    if not urls:
        print(msg(f"  [{contest_key}/{year}] ログURL 0件 → {list_url}",
                  f"  [{contest_key}/{year}] No log URLs found → {list_url}"))
        return 0

    if max_logs:
        urls = urls[:max_logs]

    total = len(urls)
    # 相手サーバーの性質上、コンテストごとに並列数の上限を設けている場合がある
    cap = defn.get("max_workers")
    if cap and workers > cap:
        print(msg(f"  並列数を {workers} → {cap} に制限（配信元の負荷対策）",
                  f"  Limiting workers {workers} -> {cap} (to spare the source server)"))
        workers = cap
    print(msg(f"\n[{contest_key} / {year}]  {total} 件  → {save_dir}",
              f"\n[{contest_key} / {year}]  {total} logs  → {save_dir}"))

    with _lock:
        _cnt["done"] = _cnt["skip"] = _cnt["fail"] = 0

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(download_one, u, save_dir, resume,
                             defn["log_type"]): u for u in urls}
        for i, fut in enumerate(as_completed(futures), 1):
            fut.result()
            if i % 500 == 0 or i == total:
                elapsed = time.time()-t0
                rate = i/elapsed if elapsed > 0 else 0
                remain = (total-i)/rate if rate > 0 else 0
                with _lock:
                    print(msg(
                        f"  {i:5d}/{total}  "
                        f"new={_cnt['done']} skip={_cnt['skip']} fail={_cnt['fail']}  "
                        f"{rate:.1f}件/s  残り約{remain/60:.1f}分",
                        f"  {i:5d}/{total}  "
                        f"new={_cnt['done']} skip={_cnt['skip']} fail={_cnt['fail']}  "
                        f"{rate:.1f} logs/s  ETA~{remain/60:.1f}min",
                    ))

    with _lock:
        elapsed = time.time()-t0
        print(msg(
            f"  完了 {elapsed/60:.1f}分  "
            f"new={_cnt['done']} skip={_cnt['skip']} fail={_cnt['fail']}",
            f"  Done {elapsed/60:.1f}min  "
            f"new={_cnt['done']} skip={_cnt['skip']} fail={_cnt['fail']}",
        ))
        return _cnt["done"]

# ---- メイン ----------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Contest log downloader")
    ap.add_argument("-c","--contest", required=True,
                    choices=list(CONTEST_DEFS.keys()))
    ap.add_argument("-y","--years", type=int, nargs="+",
                    help=msg("対象年（複数可）", "Target year(s)"))
    ap.add_argument("--all-years", action="store_true",
                    help=msg("コンテストの全年を対象", "Process all available years"))
    ap.add_argument("-w","--workers", type=int, default=6)
    ap.add_argument("-n","--max-logs", type=int, default=None,
                    help=msg("最大件数（テスト用）", "Max logs to fetch (for testing)"))
    ap.add_argument("--no-resume", dest="resume",
                    action="store_false", default=True)
    args = ap.parse_args()

    defn = CONTEST_DEFS[args.contest]

    valid_years = defn["years"]()
    if args.all_years:
        years = valid_years
    elif args.years:
        bad = [y for y in args.years if y not in valid_years]
        if bad:
            print(msg(f"対応外の年: {bad}  対応年: {valid_years}",
                      f"Unsupported year(s): {bad}  Valid: {valid_years}"))
            return
        years = args.years
    else:
        ap.error(msg("-y/--years か --all-years を指定してください",
                     "Specify -y/--years or --all-years"))
        return

    print(msg(f"コンテスト: {args.contest}", f"Contest:  {args.contest}"))
    print(msg(f"対象年    : {years}",         f"Years:    {years}"))
    print(msg(f"並列数    : {args.workers}",  f"Workers:  {args.workers}"))
    print(msg(f"resume    : {args.resume}",   f"Resume:   {args.resume}"))
    print(msg(f"保存先    : {BASE_SAVE}",     f"Save dir: {BASE_SAVE}"))

    total_new = 0
    for year in sorted(years):
        total_new += collect_year(
            args.contest, year, args.workers, args.max_logs, args.resume)

    print(msg(f"\n全体完了: 新規取得 {total_new} 件",
              f"\nAll done: {total_new} new logs downloaded"))

if __name__ == "__main__":
    main()
