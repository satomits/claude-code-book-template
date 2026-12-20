"""
取置期限の推定と、一覧の並べ替え。

OPAC に取置期限が出ない図書館（川崎・秦野・大和など）では、
「取置になった日」に各館の利用案内の取置期間を足して期限を推定する。
取置になった日はページに出ないため、実行のたびに状態ファイルへ
「初めて取置状態を見た日」を記録して使う（毎時実行なので誤差は通常1時間以内）。
"""
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .hours import HOURS_DATA, _get_hours_for_date
from .models import LibraryResult, ReservationItem

JST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class PickupRule:
    days: int                  # 取置期間（日数）
    open_days_only: bool = False  # True: 翌日から開館日だけを数える
    note: str = ""


# 各館の利用案内による取置期間（2026-12 調査）
PICKUP_RULES: dict[str, PickupRule] = {
    # 「取置期間は、本がご用意できてから10日間です」
    "kawasaki": PickupRule(10, note="用意できてから10日間"),
    # 「予約資料の取り置き期間は、連絡後7日間です」
    "hadano": PickupRule(7, note="連絡後7日間"),
    # 「電話連絡もしくはメール発信日の翌日から７日間（休館日を除く）」
    "yamato": PickupRule(7, open_days_only=True, note="連絡の翌日から7日間（休館日を除く）"),
    # 「予約確保日または連絡（着信）のあった日より、１週間以内に取りに来てください」
    # （予約確保日は利用者のページに出る）
    "zama": PickupRule(7, note="予約確保日から1週間"),
}
# 利用案内で取置期間を確認できなかった館の仮の値
DEFAULT_RULE = PickupRule(7, note="仮に7日間")

# 「受け取れる状態」を示す語と、まだ受け取れない状態の語
READY_WORDS = ("取置", "用意でき", "受取可", "割当済", "準備完了", "準備ができ", "準備でき", "到着", "確保")
NOT_READY_WORDS = ("回送", "準備中", "移送", "輸送")


IN_TRANSIT_WORDS = ("回送", "移送", "輸送", "配送")


def is_in_transit(status: str) -> bool:
    """受取館へ送られている途中（もうすぐ受け取れる。待ち順位0位相当）。"""
    return any(w in status for w in IN_TRANSIT_WORDS)


def is_ready(status: str) -> bool:
    return any(w in status for w in READY_WORDS) and not any(w in status for w in NOT_READY_WORDS)


def estimate_deadline(lib_id: str, ready_on: date) -> date:
    rule = PICKUP_RULES.get(lib_id, DEFAULT_RULE)
    if not rule.open_days_only:
        return ready_on + timedelta(days=rule.days)
    hours = HOURS_DATA.get(lib_id)
    d, counted = ready_on, 0
    while counted < rule.days:
        d += timedelta(days=1)
        if hours is None or _get_hours_for_date(d, hours) != "休館":
            counted += 1
    return d


def _key(item: ReservationItem) -> str:
    return re.sub(r"\s+", "", item.title)[:80]


def apply_pickup_estimates(results: list[LibraryResult], state_path: Path,
                           today: date | None = None) -> None:
    """取置期限が無い「受取可能」の予約に推定期限を入れ、状態ファイルを更新する。"""
    today = today or datetime.now(JST).date()
    try:
        state: dict[str, dict[str, str]] = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    new_state: dict[str, dict[str, str]] = {}
    for r in results:
        if not r.ok():
            # 取得に失敗した館は前回の記録をそのまま残す
            if r.library_id in state:
                new_state[r.library_id] = state[r.library_id]
            continue
        seen = state.get(r.library_id, {})
        kept: dict[str, str] = {}
        for item in r.reservations:
            if not is_ready(item.status):
                continue
            k = _key(item)
            # OPAC に確保日が出る館はそれを使い、出ない館は初めて取置状態を見た日を使う
            first = item.ready_on.isoformat() if item.ready_on else (seen.get(k) or today.isoformat())
            kept[k] = first
            if item.available_until is None:
                try:
                    ready_on = date.fromisoformat(first)
                except ValueError:
                    ready_on = today
                item.available_until = estimate_deadline(r.library_id, ready_on)
                # 確保日が分かっていて、取置期間を利用案内で確認できた館は推定ではなく計算値
                item.available_until_estimated = not (item.ready_on and r.library_id in PICKUP_RULES)
        if kept:
            new_state[r.library_id] = kept

    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(new_state, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


# 順番待ちを表すだけの状態（完全一致のときだけ消す。「回送中」などは残す）
WAITING_STATUSES = ("予約中", "予約中です", "予約返却待ち")


def tidy_statuses(results: list[LibraryResult]) -> None:
    """
    状態欄の冗長な表示を消す。
    - 「2番目」「2位」だけ（海老名など）: 順位欄と重複するので順位に移して状態は空に
    - 「予約中」「予約返却待ち」など（WAITING_STATUSES）だけ: 順番待ちであることは順位欄で分かるので空に
    """
    for r in results:
        for item in r.reservations:
            st = item.status.strip()
            m = re.fullmatch(r"(\d+)\s*(?:番目|位)", st.translate(_ZEN2HAN))
            if m:
                if item.position is None:
                    item.position = int(m.group(1))
                item.status = ""
            elif st in WAITING_STATUSES:
                item.status = ""


_ZEN2HAN = str.maketrans("０１２３４５６７８９", "0123456789")
_FAR = date.max


def sort_items(results: list[LibraryResult]) -> None:
    """
    貸出: 返却期限の早い順（不明は最後）。
    予約: 受取可能なものを取置期限の早い順に先頭へ、続いて回送中（0位相当）、
          続いて待ち順位の小さい順（順位不明は最後）。
    """
    for r in results:
        r.loans.sort(key=lambda x: (x.due_date is None, x.due_date or _FAR))
        r.reservations.sort(key=lambda x: (
            0 if is_ready(x.status) else 1,
            x.available_until or _FAR,
            x.position is None and not is_in_transit(x.status),
            0 if is_in_transit(x.status) else (x.position if x.position is not None else 0),
        ))
