"""共通データモデル"""
from dataclasses import dataclass, field
from datetime import date


@dataclass
class LoanItem:
    """貸出中の資料"""
    title: str
    author: str = ""
    due_date: date | None = None
    is_renewable: bool | None = None     # 延長できるか（None: ページから読み取れない）
    has_reservation: bool | None = None  # 次の予約が入っているか（None: 読み取れない）

    def due_str(self) -> str:
        return self.due_date.strftime("%Y/%m/%d") if self.due_date else "不明"

    def renewal_str(self) -> str:
        """「予約あり」「延長可」。延長済みなどで延長できない本や、読み取れない本は空文字。"""
        if self.has_reservation:
            return "予約あり"
        return "延長可" if self.is_renewable else ""

    def overdue(self) -> bool:
        return self.due_date is not None and self.due_date < date.today()


@dataclass
class ReservationItem:
    """予約中の資料"""
    title: str
    author: str = ""
    status: str = ""          # "予約中", "準備中", "取置中" など
    position: int | None = None   # 予約順位
    available_until: date | None = None  # 取置期限
    pickup_location: str = ""     # 受取館
    available_until_estimated: bool = False  # 取置期限が利用案内からの推定値か
    ready_on: date | None = None  # 取置（予約確保）になった日。OPAC に出る館だけ

    def available_until_str(self) -> str:
        if not self.available_until:
            return ""
        s = self.available_until.strftime("%Y/%m/%d")
        return s + "頃(推定)" if self.available_until_estimated else s


@dataclass
class LibraryResult:
    """図書館ごとの取得結果"""
    library_id: str
    library_name: str
    loans: list[LoanItem] = field(default_factory=list)
    reservations: list[ReservationItem] = field(default_factory=list)
    error: str | None = None
    opening_hours: str = ""

    def ok(self) -> bool:
        return self.error is None
