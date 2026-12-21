"""cmd_822 ②: 添付の『参照』に実体が在るか否かの印(読む口でのみ・DB 不変・列に焼かぬ)。

- 旗 ATTACHMENT_FS_CHECK_ENABLED(既定 off)。off の間は FS に一切触れず、呼び手は status="disabled" を返す。
- 許す根 ATTACHMENT_CHECK_ROOTS(`;` 区切り・既定は空=何も検べぬ)。参照が根の内側にある時だけ stat する。外は unchecked。
- 返すのは在否のみ(present / absent / unchecked / timeout / error)。open も read もせず os.stat のみ。サイズ・日時・hash は返さぬ。
- 絶対パスの文字列は応答にもログにも出さぬ(呼び手は index と state のみを返す)。
- NAS が固まる前提: realpath も stat も**待ち時間の内側(守護スレッドの中)**で行う。1件 ATTACHMENT_CHECK_ITEM_TIMEOUT_SEC(既定2秒)・
  1リクエスト総持ち時間 ATTACHMENT_CHECK_BUDGET_SEC(既定8秒)・総参照数 ATTACHMENT_CHECK_MAX_REFS(既定200)。
  連続 3 件 timeout したら 60 秒は FS に触れぬ(status=degraded)。固まったスレッドは殺せぬゆえ、同時に走らせる数を
  MAX_WORKERS(4)に抑え、固まりが溜まったら新たに投げぬ。結果(present/absent)は 60 秒だけプロセス内に保持。
- 818 の /static(無認証配信)配下は根が何であっても unchecked(無認証の物の在否を認証口で増幅せぬ)。
"""
from __future__ import annotations

import json
import os
import re
import stat as _stat
import threading
import time
from typing import List, Optional, Tuple

MAX_WORKERS = 4
MAX_REFS_PER_CARD = 50
CACHE_TTL_SEC = 60.0
BREAKER_AFTER = 3
BREAKER_SEC = 60.0

STATES = ("present", "absent", "unchecked", "timeout", "error")

_DEVICE_RE = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _env_on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "on", "yes")


def _env_num(name: str, default: float) -> float:
    try:
        v = float((os.getenv(name) or "").strip() or default)
        return v if v > 0 else default
    except ValueError:
        return default


def enabled() -> bool:
    return _env_on("ATTACHMENT_FS_CHECK_ENABLED")


def roots() -> List[str]:
    return [r.strip() for r in (os.getenv("ATTACHMENT_CHECK_ROOTS") or "").split(";") if r.strip()]


def item_timeout() -> float:
    return _env_num("ATTACHMENT_CHECK_ITEM_TIMEOUT_SEC", 2.0)


def budget_sec() -> float:
    return _env_num("ATTACHMENT_CHECK_BUDGET_SEC", 8.0)


def max_refs() -> int:
    return int(_env_num("ATTACHMENT_CHECK_MAX_REFS", 200))


def _static_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _inside(root_norm: str, path_norm: str) -> bool:
    try:
        return os.path.commonpath([root_norm, path_norm]) == root_norm
    except ValueError:  # ドライブ違い・絶対/相対の混在
        return False


def screen_reference(ref) -> Optional[str]:
    """文字列段の検べ(FS に触れぬ)。stat してよい正規形の文字列を返す。拒む時は None(=unchecked)。"""
    if not isinstance(ref, str):
        return None
    s = ref.strip()
    if not s or len(s) > 1024:
        return None
    if _CTRL_RE.search(s):                       # NUL・制御文字
        return None
    if _SCHEME_RE.match(s):                      # http(s):// 等の URL は FS の物ではない
        return None
    if s.startswith("\\\\?\\") or s.startswith("\\\\.\\") or s.startswith("//?/") or s.startswith("//./"):
        return None                              # Win32 の特殊接頭
    if "$" in s or "%" in s:                     # 環境変数展開の記号
        return None
    parts = [p for p in re.split(r"[\\/]", s) if p not in ("",)]
    for p in parts:
        if p == "..":
            return None
        if p.startswith("~"):
            return None
        if _DEVICE_RE.match(p.rstrip(". ")):     # CON / NUL 等のデバイス名
            return None
    return os.path.normpath(s)


def _in_any_root(norm_path: str, root_list: List[str]) -> bool:
    return any(_inside(_norm(r), norm_path) for r in root_list)


# テストで差し替えられる最小の FS 呼び出し(realpath と stat のみ)
def _realpath(p: str) -> str:
    return os.path.realpath(p)


def _stat_mode(p: str) -> int:
    return os.stat(p).st_mode


def _probe(ref_norm: str, root_list: List[str]) -> str:
    """守護スレッドの中で呼ぶ。realpath → 根の内側に残るか・static 配下でないか → stat。"""
    try:
        rp = _realpath(ref_norm)
        rpn = _norm(rp)
        ok = False
        for r in root_list:
            if _inside(_norm(_realpath(r)), rpn):
                ok = True
                break
        if not ok:
            return "unchecked"                       # symlink で根の外へ出る
        if _inside(_norm(_realpath(_static_dir())), rpn):
            return "unchecked"                       # 無認証の /static 配下は答えぬ
        try:
            mode = _stat_mode(rp)
        except FileNotFoundError:
            return "absent"
        except NotADirectoryError:
            return "absent"
        return "present" if _stat.S_ISREG(mode) else "absent"
    except OSError:
        return "error"
    except Exception:
        return "error"


class _State:
    lock = threading.Lock()
    cache = {}            # 正規形 -> (期限 monotonic, state)
    consecutive_timeouts = 0
    breaker_until = 0.0   # monotonic
    outstanding = []      # 固まりうる守護スレッド


def reset_state() -> None:
    """テスト用: 小キャッシュ・遮断・未完スレッドの記録を消す。"""
    with _State.lock:
        _State.cache.clear()
        _State.consecutive_timeouts = 0
        _State.breaker_until = 0.0
        _State.outstanding = []


class Budget:
    """1 リクエスト分の持ち時間と参照数の枠。status は ok / budget_exceeded / degraded / refs_limit のうち最悪のもの。"""

    def __init__(self):
        self.started = time.monotonic()
        self.deadline = self.started + budget_sec()
        self.refs_left = max_refs()
        self.status = "ok"

    def note(self, status: str) -> None:
        order = ("ok", "refs_limit", "budget_exceeded", "degraded")
        if order.index(status) > order.index(self.status):
            self.status = status


def _breaker_open() -> bool:
    with _State.lock:
        return time.monotonic() < _State.breaker_until


def _live_outstanding() -> int:
    with _State.lock:
        _State.outstanding = [t for t in _State.outstanding if t.is_alive()]
        return len(_State.outstanding)


def check_references(refs: list, budget: Budget) -> List[str]:
    """参照の配列 → 同じ並びの state の配列。FS に触れてよいのは 旗 on かつ 根が設定済みの時のみ(呼び手が旗を先に見る)。"""
    root_list = roots()
    n = len(refs)
    out = ["unchecked"] * n
    todo = []  # (index, ref_norm)
    now = time.monotonic()
    for i, ref in enumerate(refs):
        if i >= MAX_REFS_PER_CARD:
            continue
        norm = screen_reference(ref)
        if norm is None or not root_list or not _in_any_root(_norm(norm), root_list):
            continue
        with _State.lock:
            hit = _State.cache.get(norm)
        if hit and hit[0] > now:
            out[i] = hit[1]
            continue
        if budget.refs_left <= 0:
            budget.note("refs_limit")
            continue
        budget.refs_left -= 1
        todo.append((i, norm))
    return _run_todo(todo, lambda norm: _probe(norm, root_list), budget, out)


def _run_todo(todo: list, probe, budget: Budget, out: List[str]) -> List[str]:
    """todo=[(index, key)]。probe(key)->state を有界スレッド池(守護スレッド・同時 MAX_WORKERS)で待ち時間の内側に実行する。"""
    if not todo:
        return out
    if _breaker_open():
        budget.note("degraded")
        return out
    pos = 0
    while pos < len(todo):
        free = MAX_WORKERS - _live_outstanding()
        if free <= 0:
            budget.note("degraded")          # 固まりが溜まっている=新たには投げぬ
            break
        remaining = budget.deadline - time.monotonic()
        if remaining <= 0:
            budget.note("budget_exceeded")
            break
        chunk = todo[pos:pos + free]
        pos += len(chunk)
        results = {}
        threads = []
        for i, norm in chunk:
            def run(i=i, norm=norm):
                try:
                    results[i] = probe(norm)
                except Exception:
                    results[i] = "error"
            t = threading.Thread(target=run, daemon=True, name="attcheck")
            threads.append((i, norm, t))
            t.start()
        with _State.lock:
            _State.outstanding.extend(t for _, _, t in threads)
        wait_until = time.monotonic() + min(item_timeout(), max(0.0, budget.deadline - time.monotonic()))
        for _, _, t in threads:
            t.join(max(0.0, wait_until - time.monotonic()))
        for i, norm, t in threads:
            if t.is_alive() and i not in results:
                out[i] = "timeout"
                with _State.lock:
                    _State.consecutive_timeouts += 1
                    if _State.consecutive_timeouts >= BREAKER_AFTER:
                        _State.breaker_until = time.monotonic() + BREAKER_SEC
                        _State.consecutive_timeouts = 0
            else:
                st = results.get(i, "error")
                out[i] = st
                with _State.lock:
                    _State.consecutive_timeouts = 0
                    if st in ("present", "absent"):
                        _State.cache[norm] = (time.monotonic() + CACHE_TTL_SEC, st)
        if _breaker_open():
            budget.note("degraded")
            break
    if pos < len(todo):
        if budget.status == "ok":
            budget.note("budget_exceeded")
    return out


def _probe_stored(path: str) -> str:
    """820 の本体(サーバ内の置き物)の在否。是も stat のみ・守護スレッドの中で呼ぶ。"""
    try:
        return "present" if os.path.isfile(path) else "absent"
    except OSError:
        return "error"


def check_stored_files(paths: List[str], budget: Budget) -> List[str]:
    """820 の本体(根の設定は流用せぬ・呼び手が PROJECT_POST_FILES_DIR 配下の正規の道を渡す)。realpath/stat も待ち時間の内側。
    旗 ATTACHMENT_FS_CHECK_ENABLED が off の時は呼び手が呼ばぬ(FS に触れぬ)。"""
    out = ["unchecked"] * len(paths)
    todo = []
    for i, p in enumerate(paths):
        if budget.refs_left <= 0:
            budget.note("refs_limit")
            continue
        budget.refs_left -= 1
        todo.append((i, p))
    return _run_todo(todo, _probe_stored, budget, out)


def parse_refs(raw: Optional[str]) -> Optional[list]:
    """attachments 列(JSON 文字列の配列)→ list。空・壊れた JSON・配列でない物は None(検べる物なし)。"""
    if not raw:
        return None
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, list) else None


def check_card_attachments(raw: Optional[str], budget: Budget) -> Optional[List[dict]]:
    """カード 1 枚の attachments 列 → [{index, state}](参照の文字列は返さぬ)。参照が無ければ None。"""
    refs = parse_refs(raw)
    if refs is None:
        return None
    states = check_references(refs, budget)
    return [{"index": i, "state": s} for i, s in enumerate(states)]


def summarize(checks: Optional[List[dict]]) -> dict:
    s = {"present": 0, "absent": 0, "unchecked": 0}
    for c in checks or []:
        k = c["state"] if c["state"] in ("present", "absent") else "unchecked"
        s[k] += 1
    return s
