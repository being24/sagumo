from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
UTC = ZoneInfo("UTC")

DEFAULT_REMIND_INTERVAL_DAYS = 3
MIN_REMIND_INTERVAL_DAYS = 1
MAX_REMIND_INTERVAL_DAYS = 7


def calc_next_remind_at(base: datetime, hour: int) -> datetime:
    """baseをJSTに変換し、直近のhour:00を返す（baseがhour:00以降なら翌日）。戻り値はUTC-aware。"""
    base_jst = base.astimezone(JST)
    candidate = base_jst.replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate <= base_jst:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def reschedule_with_new_hour(
    current_next_remind_at: datetime,
    new_hour: int,
    now: datetime,
    interval_days: int = DEFAULT_REMIND_INTERVAL_DAYS,
) -> datetime:
    """current_next_remind_atのJST日付を維持し、時刻のみnew_hourへ置き換える。

    置き換え後の時刻がnowを過ぎていればinterval_days日後にする（設定変更直後に即時送信されるのを防ぐ）。
    """
    current_jst = current_next_remind_at.astimezone(JST)
    candidate = current_jst.replace(hour=new_hour, minute=0, second=0, microsecond=0)
    candidate_utc = candidate.astimezone(UTC)
    if candidate_utc <= now:
        candidate_utc += timedelta(days=interval_days)
    return candidate_utc


def reschedule_with_new_interval(
    current_next_remind_at: datetime,
    old_days: int,
    new_days: int,
    now: datetime,
    hour: int,
) -> datetime:
    """前回送信日を維持したまま、次回リマインド予定を新しい間隔で計算し直す。

    計算結果がnowを過ぎていれば、変更直後の即時送信を避けるため直近のhour:00にする。
    """
    candidate = current_next_remind_at + timedelta(days=new_days - old_days)
    if candidate <= now:
        return calc_next_remind_at(now, hour)
    return candidate
