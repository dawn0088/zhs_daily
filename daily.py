#!/usr/bin/env python3
"""每日 25 分钟学习入口（支持多门课程各自刷满 26 分钟 + 100% 课程自动轮换重播）。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from zhsgo.app import App  # noqa: E402
from zhsgo.config import Config  # noqa: E402
from zhsgo.errors import (  # noqa: E402
    AuthError,
    BudgetExhausted,
    CaptchaRequired,
    RiskLocked,
    Stopped,
    ZhsError,
)
from zhsgo.logger import get as log  # noqa: E402
from zhsgo.notify import Notifier  # noqa: E402
from zhsgo.paths import app_root, is_frozen  # noqa: E402
from zhsgo.runner import StudyRunner  # noqa: E402
from zhsgo.util import stderr_safe  # noqa: E402

ROOT = app_root()
STATUS_FILE = os.path.join(ROOT, "state", "daily_status.json")
HISTORY_FILE = os.path.join(ROOT, "state", "daily_history.jsonl")
LOCK_FILE = os.path.join(ROOT, "state", "daily.lock")
NEED_LOGIN = os.path.join(ROOT, "state", "NEED_LOGIN")
COURSES_FILE = os.path.join(ROOT, "courses.json")


# ---------------------------------------------------------------------- 工具

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def append_history(data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False) + "\n")


def merge_courses(fetched: List[dict], existing_path: str = COURSES_FILE) -> List[dict]:
    """合并拉取到的课程清单并保留已有课程的 enabled 手动开关。"""
    existing = read_json(existing_path)
    prev_enabled: Dict[str, bool] = {}
    for item in existing.get("courses") or []:
        if isinstance(item, dict) and item.get("id") is not None and "enabled" in item:
            prev_enabled[str(item["id"])] = bool(item["enabled"])

    merged: List[dict] = []
    for c in fetched:
        cid = str(c.get("id") or "")
        ctype = str(c.get("type") or "")
        enabled = prev_enabled[cid] if cid in prev_enabled else (ctype == "zhidao")
        merged.append({
            "type": ctype,
            "name": c.get("name", ""),
            "id": cid,
            "enabled": enabled,
        })
    return merged


def load_all_courses(path: str = COURSES_FILE) -> Optional[List[dict]]:
    if not os.path.isfile(path):
        return None
    data = read_json(path)
    raw = data.get("courses")
    if not isinstance(raw, list):
        return None
    out: List[dict] = []
    for item in raw:
        if isinstance(item, dict) and item.get("id"):
            out.append({
                "type": item.get("type"),
                "name": item.get("name") or str(item.get("id")),
                "id": str(item.get("id")),
                "enabled": bool(item.get("enabled", True)),
            })
    return out


def load_enabled_courses(path: str = COURSES_FILE) -> Optional[List[dict]]:
    all_courses = load_all_courses(path)
    if all_courses is None:
        return None
    return [c for c in all_courses if c.get("enabled", True)]


class RunLock:
    """跨进程互斥：计划任务和手动运行撞车时，后来的直接退出。"""

    def __init__(self, path: str = LOCK_FILE, stale_seconds: float = 5 * 3600):
        self.path = path
        self.stale_seconds = stale_seconds
        self.acquired = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if sys.platform == "win32":
            try:
                import ctypes
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                STILL_ACTIVE = 259
                handle = ctypes.windll.kernel32.OpenProcess(
                    PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
                )
                if not handle:
                    return False
                try:
                    exit_code = ctypes.c_ulong()
                    if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value == STILL_ACTIVE
                    return True
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                return True
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return True

    def __enter__(self) -> "RunLock":
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if os.path.exists(self.path):
            try:
                age = time.time() - os.path.getmtime(self.path)
            except OSError:
                age = 0
            lock_pid = 0
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    first_token = (f.read().strip().split() or [""])[0]
                    if first_token.isdigit():
                        lock_pid = int(first_token)
            except Exception:
                lock_pid = 0
            alive = self._pid_alive(lock_pid) if lock_pid else True
            if alive and age < self.stale_seconds:
                raise RuntimeError(
                    f"已有另一个每日任务在运行（PID={lock_pid or '未知'}，{self.path}，"
                    f"{age / 60:.0f} 分钟前创建）。如果确认没有在跑，删除该文件后重试。"
                )
            try:
                os.remove(self.path)
            except OSError:
                pass
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f"{os.getpid()} {now_iso()}\n".encode())
        os.close(fd)
        self.acquired = True
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.acquired:
            try:
                os.remove(self.path)
            except OSError:
                pass


def render_qr(image_bytes: bytes) -> None:
    """把二维码保存成 PNG，尽量在终端画出来，并在 Windows 上自动弹出图片方便扫码。"""
    path = os.path.join(ROOT, "state", "login_qr.png")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(image_bytes)
    try:
        from zhsgo.cli import render_terminal_qr

        render_terminal_qr(image_bytes)
    except Exception:
        pass
    print(f"\n二维码已保存：{path}\n请用手机「知到」App 扫码，并在手机上确认登录。\n")
    if sys.platform == "win32":
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception:
            pass


def print_status(cfg: Config) -> int:
    status = read_json(STATUS_FILE)
    budget = read_json(cfg.budget.state_file or os.path.join(ROOT, "state", "budget.json"))
    today = datetime.now().date().isoformat()
    q = (budget.get("budget") or {}) if isinstance(budget, dict) else {}
    same_day = q.get("date") == today
    minutes = float(q.get("seconds", 0.0)) / 60.0 if same_day else 0.0
    course_time = (q.get("course_time") or {}) if same_day and isinstance(q.get("course_time"), dict) else {}

    per_course = float(cfg.budget.per_course_daily_minutes)
    target = float(cfg.budget.daily_minutes)
    if per_course > 0:
        target_str = f"每门启用课 {per_course:.0f} 分钟"
    elif target > 0:
        target_str = f"{target:.0f} 分钟"
    else:
        target_str = "不限时（一口气刷完）"

    print("=" * 64)
    print(f"日期        {today}")
    print(f"今日总计    {minutes:.1f} 分钟（模式：{target_str}）")
    print(f"状态文件    {STATUS_FILE}")
    if status:
        print(f"最近一次    {status.get('finished_at') or status.get('started_at')}")
        print(f"结果        {status.get('result')}  {status.get('error') or ''}")
        print(f"是否完成    {'是' if status.get('all_completed') else '否'}")
    if os.path.exists(NEED_LOGIN):
        print("登录状态    需要重新扫码（state/NEED_LOGIN 存在）")

    all_courses = load_all_courses(COURSES_FILE)
    if all_courses is not None:
        enabled_list = [c for c in all_courses if c.get("enabled", True)]
        disabled_cnt = len(all_courses) - len(enabled_list)
        print("-" * 64)
        print(f"课程明细（已启用 {len(enabled_list)} 门，已关闭 {disabled_cnt} 门）：")
        for c in enabled_list:
            cid = str(c["id"])
            cmin = float(course_time.get(cid, 0.0)) / 60.0
            if per_course > 0:
                tag = "已达标" if cmin >= per_course else "未完成"
                print(f"  [{tag}] {c['name']} ({cid}) : {cmin:.1f} / {per_course:.0f} 分钟")
            else:
                print(f"  [启用]   {c['name']} ({cid}) : {cmin:.1f} 分钟")
    print("=" * 64)
    return 0


def build_daily_report(
    cfg: Config,
    courses: List[dict],
    course_time: Dict[str, Any],
    result: str,
    total_seconds: float,
    error: str = "",
) -> str:
    today = datetime.now().date().isoformat()
    per_course = float(cfg.budget.per_course_daily_minutes)
    lines = [
        f"- 日期：{today}",
        f"- 结果：{result}",
        f"- 今日合计：{total_seconds / 60:.1f} 分钟",
    ]
    if error:
        lines.append(f"- 原因：{error}")
    if courses:
        lines.append("\n### 各课程打卡进度")
        for c in courses:
            cid = str(c.get("id") or "")
            cname = str(c.get("name") or cid)
            cmin = float(course_time.get(cid, 0.0)) / 60.0
            if per_course > 0:
                mark = "✅" if cmin >= per_course else "⏳"
                lines.append(f"- {mark} **{cname}**：{cmin:.1f} / {per_course:.0f} 分钟")
            else:
                lines.append(f"- **{cname}**：{cmin:.1f} 分钟")
    return "\n".join(lines)


# ---------------------------------------------------------------------- 主流程

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="daily",
        description="智慧树自动学习（支持「每门课每日 25 分钟拿习惯分 + 100% 轮换重播」与「--all 一口气刷完」）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python daily.py --login                       扫码登录\n"
            "  python daily.py                               每门启用课各刷 26 分钟（稳拿 25 分钟习惯分）\n"
            "  python daily.py --all                         冲刺模式：一口气刷完所有未完成视频\n"
            "  python daily.py --all --no-rest --speed 1.25  冲刺模式：1.25x 全程连续刷到底\n"
            "  python daily.py --course 1919 --per-course-minutes 26\n"
            "  python daily.py --fetch                       拉取并更新 courses.json（保留 enabled 开关）\n"
            "  python daily.py --status                      查看今日各门课学习进度\n"
        ),
    )
    p.add_argument("--config", default=os.path.join(ROOT, "config.yaml"))
    p.add_argument("--course", nargs="+", help="只学指定课程 ID（共享课 racId / 校内课 courseId）")
    p.add_argument("-a", "--all", action="store_true",
                   help="一口气刷完模式：解除每日时长与会话次数限制，刷完所有未完成视频")
    p.add_argument("--no-rest", action="store_true",
                   help="关闭跨会话强制休息（配合 --all 全程连续刷课，仅保留视频间数秒停顿）")
    p.add_argument("--force", action="store_true",
                   help="忽略今日已达标记录，强制继续学习")
    p.add_argument("--minutes", type=float,
                   help="覆盖全账号每日总分钟数（传 0 等同于 --all 不限时；默认读 config.yaml）")
    p.add_argument("--per-course-minutes", type=float,
                   help="覆盖每门课每日目标分钟数（默认读 config.yaml）")
    p.add_argument("--speed", type=float, help="覆盖播放速度（默认 1.0，上限 1.5）")
    p.add_argument("--login", action="store_true", help="强制重新扫码登录")
    p.add_argument("--fetch", "--fetch-courses", dest="fetch", action="store_true",
                   help="拉取课程清单到 courses.json 后退出")
    p.add_argument("--status", action="store_true", help="查看今日状态后退出")
    p.add_argument("--no-relay", action="store_true", help="关闭验证码浏览器中继")
    p.add_argument("--unattended", action="store_true",
                   help="无人值守模式（供计划任务调用，未登录时直接返回退出码 2 而不等待扫码）")
    p.add_argument("--selfcheck", action="store_true", help="运行打包组件与浏览器环境自检")
    p.add_argument("--install-browser", action="store_true", help="安装 playwright 内置 chromium")
    p.add_argument("--dry-run", action="store_true", help="只打印配置，不连网站")
    p.add_argument("--debug", action="store_true", help="输出 DEBUG 日志")
    return p


def apply_args(cfg: Config, args: argparse.Namespace) -> None:
    if getattr(args, "per_course_minutes", None) is not None:
        if args.per_course_minutes < 0:
            raise SystemExit("--per-course-minutes 不能小于 0")
        cfg.budget.per_course_daily_minutes = float(args.per_course_minutes)

    if args.minutes is not None:
        if args.minutes < 0:
            raise SystemExit("--minutes 不能小于 0（传 0 表示不限时一口气刷完）")
        if args.minutes == 0:
            args.all = True
        else:
            cfg.budget.daily_minutes = float(args.minutes)
            if cfg.budget.daily_minutes > 60 and cfg.budget.daily_sessions <= 2:
                cfg.budget.daily_sessions = 0

    if getattr(args, "all", False):
        cfg.budget.per_course_daily_minutes = 0.0
        cfg.budget.daily_minutes = 0.0
        cfg.budget.daily_sessions = 0
        cfg.budget.session_minutes = (95.0, 150.0)
        cfg.budget.rest_minutes = (0.0, 0.0) if getattr(args, "no_rest", False) else (10.0, 25.0)
    elif getattr(args, "no_rest", False):
        cfg.budget.rest_minutes = (0.0, 0.0)

    # 启用每门课独立每日目标时，自动放宽旧的全局总时长/单会话上限，避免截断后续课程
    if cfg.budget.per_course_daily_minutes > 0 and args.minutes is None and not getattr(args, "all", False):
        if 0 < cfg.budget.daily_minutes <= cfg.budget.per_course_daily_minutes:
            cfg.budget.daily_minutes = 0.0
        if 0 < cfg.budget.daily_sessions <= 2:
            cfg.budget.daily_sessions = 0
        if cfg.budget.session_minutes[1] < 90:
            cfg.budget.session_minutes = (180.0, 240.0)

    if args.speed is not None:
        cfg.study.speed = float(args.speed)
    if args.no_relay:
        cfg.relay.enabled = False
    if args.debug:
        cfg.log.level = "DEBUG"


def run(args: argparse.Namespace) -> int:
    stderr_safe()
    if is_frozen():
        try:
            os.chdir(ROOT)
        except Exception:
            pass

    if getattr(args, "install_browser", False):
        from zhsgo.cli import install_browser
        return install_browser()

    if getattr(args, "selfcheck", False):
        from zhsgo.cli import selfcheck
        return selfcheck()

    cfg = Config.load(args.config)
    apply_args(cfg, args)

    if args.status:
        return print_status(cfg)

    per_course = float(cfg.budget.per_course_daily_minutes)
    unlimited = cfg.budget.daily_minutes <= 0 and per_course <= 0
    if per_course > 0:
        rewatch_tag = " · 100%自动轮换重播" if cfg.study.rewatch_completed else ""
        mode_str = f"每门启用课 {per_course:.0f} 分钟（拿满 25 分钟习惯分{rewatch_tag}）"
    elif unlimited:
        rest_hi = cfg.budget.rest_minutes[1]
        rest_desc = (
            f"每 {cfg.budget.session_minutes[0]:.0f}~{cfg.budget.session_minutes[1]:.0f} 分钟"
            f"智能休息 {cfg.budget.rest_minutes[0]:.0f}~{rest_hi:.0f} 分钟"
            if rest_hi > 0 else "全程连续不休息"
        )
        mode_str = f"一口气刷完模式（{rest_desc}）"
    else:
        mode_str = f"{cfg.budget.daily_minutes:.0f} 分钟（拿满 25 分钟习惯分）"

    print("=" * 64)
    print("智慧树 · 自动学习")
    print(f"配置文件    {cfg.config_path}")
    print(f"运行模式    {mode_str}")
    print(f"播放速度    {cfg.study.speed or cfg.pacer.default_speed}x")
    print(f"验证码中继  {'开启' if cfg.relay.enabled else '关闭'}")
    print(f"AI 弹题     {'开启 (' + cfg.ai.backend + ')' if cfg.ai.enabled else '关闭（仅用服务端答案）'}")
    print("=" * 64)
    if args.dry_run:
        print("dry-run：没有连接任何服务。")
        return 0

    target_seconds = cfg.budget.daily_minutes * 60.0
    started = now_iso()
    result = "unknown"
    error = ""
    studied = 0.0
    all_completed = False
    target_courses: List[dict] = []
    app = None

    try:
        with RunLock():
            with App(cfg) as app:
                # 每次 daily.py 都是一次独立运行：清掉上次进程留下的 session_started
                app.budget.close_session()

                # 登录
                if args.login:
                    app.login(on_qr=render_qr, force=True, qr=True)
                    try:
                        os.remove(NEED_LOGIN)
                    except OSError:
                        pass
                    result = "login"
                    log().info("登录完成，cookie 已保存；下次运行即可直接开始学习。")
                    return 0
                elif not app.passport.uuid:
                    interactive = (not getattr(args, "unattended", False)) and sys.stdin is not None and sys.stdin.isatty()
                    if interactive:
                        log().info("检测到当前尚未登录（或登录态已过期），正在启动扫码登录...")
                        app.login(on_qr=render_qr, force=True, qr=True)
                        try:
                            os.remove(NEED_LOGIN)
                        except OSError:
                            pass
                        log().info("扫码登录成功！即将开始自动学习...")
                    else:
                        raise AuthError(
                            "没有可用登录态。请先双击 run_login.bat 或运行：python daily.py --login"
                        )

                runner = StudyRunner(app)

                if args.fetch:
                    fetched = runner.list_courses()
                    courses = merge_courses(fetched, COURSES_FILE)
                    write_json(COURSES_FILE, {"courses": courses, "fetched_at": now_iso()})
                    print(f"\n共 {len(courses)} 门课程，已写入 {COURSES_FILE}\n")
                    for c in courses:
                        mark = "启用" if c.get("enabled", True) else "关闭"
                        print(f"  [{mark}][{c.get('type')}] {c.get('id')}  {c.get('name')}")
                    result = "fetch"
                    return 0

                # 解析目标课程：--course > courses.json(enabled) > 在线拉取全量
                all_catalog = load_all_courses(COURSES_FILE) or []
                catalog_map = {str(c["id"]): c for c in all_catalog}
                if args.course:
                    for raw_cid in args.course:
                        cid = str(raw_cid)
                        meta = catalog_map.get(cid)
                        target_courses.append({
                            "id": cid,
                            "name": meta["name"] if meta else cid,
                            "type": meta["type"] if meta else None,
                        })
                else:
                    enabled_from_file = load_enabled_courses(COURSES_FILE)
                    if enabled_from_file is not None:
                        target_courses = enabled_from_file
                    else:
                        target_courses = runner.list_courses()

                # 当日已全部达标快速退出（不发通知）
                if not getattr(args, "force", False):
                    if per_course > 0 and target_courses and all(
                        app.budget.is_course_done(c["id"]) for c in target_courses
                    ):
                        studied = app.budget.daily_seconds()
                        result = "already_done"
                        log().info(
                            f"今日所有启用课程（{len(target_courses)} 门）均已达标 "
                            f"{per_course:.0f} 分钟，直接收工。"
                        )
                        return 0
                    if per_course <= 0 and target_seconds > 0 and app.budget.daily_seconds() >= target_seconds:
                        studied = app.budget.daily_seconds()
                        result = "already_done"
                        log().info(
                            f"今天已学 {studied / 60:.1f} 分钟，达到目标 "
                            f"{cfg.budget.daily_minutes:.0f} 分钟，直接收工。"
                        )
                        return 0

                try:
                    runner.run_courses(target_courses)
                    if runner.last_course_errors:
                        result = "partial_error"
                        error = "; ".join(runner.last_course_errors[:3])
                    elif per_course > 0:
                        if target_courses and all(app.budget.is_course_done(c["id"]) for c in target_courses):
                            result = "daily_target_reached"
                        else:
                            result = "finished"
                        all_completed = False
                    else:
                        all_completed = (
                            not cfg.study.rewatch_completed
                            and runner.last_course_count > 0
                            and not runner.last_course_errors
                        )
                        result = "completed" if all_completed else "finished"
                except BudgetExhausted as exc:
                    result = "daily_target_reached"
                    log().warning(f"今日额度用尽，正常收工: {exc}")
                except Stopped:
                    result = "stopped"
                    log().warning("收到停止信号")

                studied = app.budget.daily_seconds()
                if all_completed and not cfg.study.rewatch_completed:
                    try:
                        with open(os.path.join(ROOT, "state", "ALL_DONE"), "w", encoding="utf-8") as f:
                            f.write(f"{now_iso()}\n")
                    except OSError:
                        pass
                    log().info("没有未完成视频：本课程可能已经拿满。")
                return 1 if (result == "partial_error" and studied <= 0) else 0

    except RuntimeError as exc:
        result = "locked"
        error = str(exc)
        log().error(error)
        return 5
    except AuthError as exc:
        result = "need_login"
        error = str(exc)
        try:
            os.makedirs(os.path.dirname(NEED_LOGIN), exist_ok=True)
            with open(NEED_LOGIN, "w", encoding="utf-8") as f:
                f.write(f"{now_iso()}\n{error}\n")
        except OSError:
            pass
        log().error(f"登录问题: {exc}")
        return 2
    except CaptchaRequired as exc:
        result = "captcha"
        error = str(exc)
        log().error(f"人机验证未通过: {exc}")
        return 3
    except RiskLocked as exc:
        result = "risk_locked"
        error = str(exc)
        log().error(f"风控锁定: {exc}")
        return 4
    except KeyboardInterrupt:
        result = "interrupted"
        error = "KeyboardInterrupt"
        log().warning("用户中断")
        return 130
    except ZhsError as exc:
        result = "error"
        error = str(exc)
        log().error(f"运行失败: {exc}")
        return 1
    except Exception as exc:  # 计划任务里必须留下可读原因
        result = "error"
        error = f"{type(exc).__name__}: {exc}"
        log().exception(f"未预期错误: {error}")
        return 1
    finally:
        if app is not None and result in (
            "need_login", "captcha", "risk_locked", "error",
            "partial_error", "interrupted", "stopped",
        ):
            try:
                app.budget.release_failed_session()
                app.save_state()
                studied = app.budget.daily_seconds()
            except Exception:
                pass

        course_time = dict(app.budget._course_time) if app is not None else {}
        status = {
            "date": datetime.now().date().isoformat(),
            "started_at": started,
            "finished_at": now_iso(),
            "target_minutes": cfg.budget.per_course_daily_minutes or cfg.budget.daily_minutes,
            "studied_minutes": round(studied / 60.0, 2),
            "result": result,
            "error": error,
            "all_completed": all_completed,
            "courses": [
                {
                    "id": str(c.get("id") or ""),
                    "name": str(c.get("name") or ""),
                    "minutes": round(float(course_time.get(str(c.get("id") or ""), 0.0)) / 60.0, 2),
                }
                for c in target_courses
            ],
        }
        if result not in ("login", "fetch", "already_done"):
            try:
                write_json(STATUS_FILE, status)
                append_history(status)
            except Exception:
                pass

        if result in ("need_login", "captcha", "risk_locked", "error", "partial_error"):
            notifier = app.notifier if app is not None else Notifier(cfg.notify)
            if result == "need_login":
                title = "智慧树打卡需要重新扫码登录"
                body = "智慧树登录态已过期，请双击 run_login.bat 重新扫码登录。\n" + error
            elif result == "captcha":
                title = "智慧树打卡遇到验证码未通过"
                body = f"部分课程未能自动通过验证码：{error}"
            elif result == "risk_locked":
                title = "智慧树打卡触发风控熔断"
                body = f"已自动停止保护账号：{error}"
            else:
                title = f"智慧树打卡异常 ({result})"
                body = build_daily_report(cfg, target_courses, course_time, result, studied, error)
            try:
                notifier.send(title, body, level="error")
            except Exception:
                pass
        elif result in ("daily_target_reached", "completed"):
            notifier = app.notifier if app is not None else Notifier(cfg.notify)
            title = "智慧树今日全部课程打卡完成"
            body = build_daily_report(cfg, target_courses, course_time, result, studied)
            try:
                notifier.send(title, body, level="info")
            except Exception:
                pass

        print(
            f"\n今日结果：{result} | 已学 {studied / 60:.1f} 分钟"
            + (f" | {error}" if error else "")
        )


def _interactive_menu() -> List[str]:
    """当用户直接双击打包后的 zhs-daily.exe（无命令行参数）时展示新手交互菜单。"""
    print("=" * 64)
    print("  🌲 智慧树（知到）自动学习助手 · 开箱即用版")
    print("=" * 64)
    print("  请选择运行模式（输入数字后按回车，直接按回车默认选 1）：\n")
    print("    [1] 每门课每日 25 分钟打卡模式（推荐 · 100% 课程自动重播）")
    print("    [2] 一口气刷完模式（解除每日限时 · 每 ~2h 智能小憩防封）")
    print("    [3] 一口气全速直通模式（1.25x 倍速 + 全程连续不休息）")
    print("    [4] 扫码登录 / 切换账号")
    print("    [5] 拉取/刷新在学课程清单到 courses.json")
    print("    [6] 查看今日各门课学习进度与历史状态")
    print("=" * 64)
    try:
        choice = input("请输入选项 [1-6，默认 1]: ").strip()
    except EOFError:
        choice = "1"
    print()
    mapping = {
        "": [],
        "1": [],
        "2": ["--all"],
        "3": ["--all", "--no-rest", "--speed", "1.25"],
        "4": ["--login"],
        "5": ["--fetch"],
        "6": ["--status"],
    }
    return mapping.get(choice, [])


def main(argv: Optional[List[str]] = None) -> int:
    stderr_safe()
    raw = list(sys.argv[1:] if argv is None else argv)
    interactive_launch = (argv is None and not raw and is_frozen() and sys.stdin is not None and sys.stdin.isatty())
    if interactive_launch:
        raw = _interactive_menu()
    args = build_parser().parse_args(raw)
    code = run(args)
    if interactive_launch:
        try:
            input("\n运行结束，按回车键关闭窗口...")
        except Exception:
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
