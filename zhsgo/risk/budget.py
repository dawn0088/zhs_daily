"""会话与配额管理 —— 解决"长时间挂机"这件事本身。

风控最终判据里有一维误伤率最低、最安全：**时长**。真人不可能

  * 连续在线 8 小时不间断；
  * 一天刷 10 小时课；
  * 凌晨三点到早上七点满速推进。

原项目完全没有这一层（只有个可选的 `-l` 单课时限）。这里把它做成硬性纪律，
并跨进程持久化 —— 中途重启脚本也接得上，不会又从头算 4 小时。
"""
from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from datetime import date
from typing import Optional, Tuple

from ..clock import Clock
from ..errors import BudgetExhausted, CourseQuotaReached
from ..logger import risk as risk_log


@dataclass
class BudgetConfig:
    enabled: bool = True
    state_file: str = "./state/budget.json"
    session_minutes: Tuple[float, float] = (45.0, 65.0)
    rest_minutes: Tuple[float, float] = (20.0, 55.0)
    # 单日总时长上限（分钟），<=0 表示不限（一口气刷完模式）
    daily_minutes: float = 26.0
    # 单日允许启动的会话次数上限，<=0 表示不限
    daily_sessions: int = 2
    # 单门课程的时限（分钟），0 表示不限。对应原项目 -l
    per_course_minutes: float = 0.0
    # 每门启用课程每日各自达标时长（分钟），<=0 表示不启用按课独立配额
    per_course_daily_minutes: float = 0.0


class Budget:
    def __init__(self, cfg: Optional[BudgetConfig] = None, clock: Optional[Clock] = None,
                 state: Optional[dict] = None):
        self.cfg = cfg or BudgetConfig()
        self.clock = clock or Clock()
        self.state = state if state is not None else {}
        if self.cfg.state_file:
            self.state.setdefault("budget", {})
            self._load()
        self._roll_if_new_day()
        self._session_started: Optional[float] = self.q.get("session_started")
        self._course_time: dict = self.q.setdefault("course_time", {})

    # ------------------------------------------------------------ 持久化

    def _load(self) -> None:
        path = self.cfg.state_file
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    disk = json.load(f) or {}
                if isinstance(disk, dict) and "budget" in disk:
                    self.state["budget"] = disk["budget"]
        except Exception:
            pass

    def save(self) -> None:
        if not self.cfg.state_file:
            return
        path = self.cfg.state_file
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
            # 只落盘 budget 段：不要把 self.state 里的 cookie/指纹一起复制到
            # budget.json —— 那会让“配额文件”意外变成第二份登录态。
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"budget": self.q}, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    @property
    def q(self) -> dict:
        return self.state.setdefault("budget", {})

    def _roll_if_new_day(self) -> None:
        today = date.today().isoformat()
        q = self.q
        if q.get("date") != today:
            if q.get("date"):
                risk_log(f"跨天重置配额：{q.get('date')} 已学 "
                         f"{float(q.get('seconds', 0)) / 60:.0f} 分钟")
            q.clear()
            q.update({"date": today, "seconds": 0.0, "sessions": 0, "course_time": {}})

    # ------------------------------------------------------------ 查询

    def course_seconds(self, course_id: str) -> float:
        return float(self._course_time.get(str(course_id), 0.0))

    def is_course_done(self, course_id: str) -> bool:
        return (
            self.cfg.enabled
            and self.cfg.per_course_daily_minutes > 0
            and self.course_seconds(str(course_id)) >= self.cfg.per_course_daily_minutes * 60.0
        )

    # ------------------------------------------------------------ 纪律

    def _roll_session_target(self) -> float:
        lo, hi = self.cfg.session_minutes
        return random.triangular(lo, hi, lo) * 60.0

    def before_video(self, course_id: Optional[str] = None) -> float:
        """进入下一个视频前调用。返回需要先休息的秒数（0 = 立即继续）。"""
        if not self.cfg.enabled:
            return 0.0

        if course_id is not None and self.cfg.per_course_daily_minutes > 0:
            used = self.course_seconds(str(course_id))
            if used >= self.cfg.per_course_daily_minutes * 60.0:
                raise CourseQuotaReached(
                    f"课程 {course_id} 今日已学 {used / 60:.1f} 分钟，"
                    f"达到单课目标 {self.cfg.per_course_daily_minutes:.0f} 分钟"
                )

        total = float(self.q.get("seconds", 0.0))
        if self.cfg.daily_minutes > 0 and total >= self.cfg.daily_minutes * 60.0:
            raise BudgetExhausted(
                f"今日已学习 {total / 60:.1f} 分钟，达到上限 "
                f"{self.cfg.daily_minutes:.0f} 分钟，收工"
            )

        if course_id is not None and self.cfg.per_course_minutes > 0:
            used = float(self._course_time.get(str(course_id), 0.0))
            if used >= self.cfg.per_course_minutes * 60.0:
                raise BudgetExhausted(
                    f"课程 {course_id} 已达单课时限 {self.cfg.per_course_minutes:.0f} 分钟"
                )

        now = self.clock.now()
        if self._session_started is None:
            sessions = int(self.q.get("sessions", 0))
            if self.cfg.daily_sessions > 0 and sessions >= self.cfg.daily_sessions:
                raise BudgetExhausted(
                    f"今日已完成 {sessions} 次会话，达到上限 {self.cfg.daily_sessions} 次"
                )
            self._session_started = now
            self.q["session_started"] = now
            self.q["sessions"] = sessions + 1
            self.q["target_seconds"] = self._roll_session_target()
            sess_cap = str(self.cfg.daily_sessions) if self.cfg.daily_sessions > 0 else "∞"
            risk_log(f"开始第 {self.q['sessions']}/{sess_cap} 次会话，"
                     f"本次目标 {self.q['target_seconds'] / 60:.0f} 分钟")
            self.save()
            return 0.0

        elapsed = now - self._session_started
        target = float(self.q.get("target_seconds") or self._roll_session_target())
        remaining_daily = (
            self.cfg.daily_minutes * 60.0 - total
            if self.cfg.daily_minutes > 0
            else float("inf")
        )
        lo, hi = self.cfg.rest_minutes
        # 今日剩余额度不足 15 分钟时即将收工，不再触发几十分钟的跨会话强制休息；
        # 若 rest_minutes 设为 [0, 0]（如 --no-rest），也不触发跨会话休息。
        if hi > 0 and elapsed >= target and remaining_daily > 15.0 * 60.0:
            rest = random.uniform(lo, hi) * 60.0
            risk_log(f"本次会话已连续 {elapsed / 60:.0f} 分钟，强制休息 {rest / 60:.0f} 分钟")
            self._session_started = None
            self.q.pop("session_started", None)
            self.q.pop("target_seconds", None)
            self.save()
            return rest
        return 0.0

    def tick(self, seconds: float, course_id: Optional[str] = None) -> None:
        """累加学习时长；达标时抛 `CourseQuotaReached` 或 `BudgetExhausted` 中断循环。"""
        if not self.cfg.enabled or seconds <= 0:
            return
        self.q["seconds"] = float(self.q.get("seconds", 0.0)) + seconds
        if course_id is not None:
            key = str(course_id)
            self._course_time[key] = float(self._course_time.get(key, 0.0)) + seconds
            if (
                self.cfg.per_course_daily_minutes > 0
                and self._course_time[key] >= self.cfg.per_course_daily_minutes * 60.0
            ):
                raise CourseQuotaReached(
                    f"课程 {key} 今日已学 {self._course_time[key] / 60:.1f} 分钟，"
                    f"达到单课目标 {self.cfg.per_course_daily_minutes:.0f} 分钟"
                )

        if self.cfg.daily_minutes > 0 and self.daily_seconds() >= self.cfg.daily_minutes * 60.0:
            raise BudgetExhausted(
                f"今日已学习 {self.daily_seconds() / 60:.1f} 分钟，"
                f"达到上限 {self.cfg.daily_minutes:.0f} 分钟，收工"
            )

    def session_elapsed(self) -> float:
        if self._session_started is None:
            return 0.0
        return self.clock.now() - self._session_started

    def daily_seconds(self) -> float:
        return float(self.q.get("seconds", 0.0))

    def report(self) -> str:
        daily_cap = f"{self.cfg.daily_minutes:.0f}" if self.cfg.daily_minutes > 0 else "∞"
        sess_cap = f"{self.cfg.daily_sessions}" if self.cfg.daily_sessions > 0 else "∞"
        return (f"今日 {self.daily_seconds() / 60:.1f}/{daily_cap} 分钟 | "
                f"会话 {self.q.get('sessions', 0)}/{sess_cap} | "
                f"本次会话已 {self.session_elapsed() / 60:.0f} 分钟")

    def close_session(self) -> None:
        self._session_started = None
        self.q.pop("session_started", None)
        self.q.pop("target_seconds", None)
        self.save()

    def release_failed_session(self) -> None:
        """本次会话失败（验证码/网络/登录态）时释放会话名额。

        否则 `daily_sessions=1` 的情况下，第一次跑失败就把当天唯一的
        会话名额用掉了，手动重试会直接 BudgetExhausted —— 看起来像
        “今天已经学够了”，实际一分钟都没学。
        """
        self._session_started = None
        self.q.pop("session_started", None)
        self.q.pop("target_seconds", None)
        sessions = int(self.q.get("sessions", 0) or 0)
        under_limit = (
            self.cfg.daily_minutes <= 0
            or self.daily_seconds() < self.cfg.daily_minutes * 60.0
        )
        if sessions > 0 and under_limit:
            self.q["sessions"] = sessions - 1
        self.save()
