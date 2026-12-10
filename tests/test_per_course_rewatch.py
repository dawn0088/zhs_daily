#!/usr/bin/env python3
"""Gate 1 离线回归测试：
1. 100% 已完成课程自动轮换重播（进度 <= videoSec，study_total_time 单调递增，跨视频凑满 26 分钟落库，不写 ALL_DONE）
2. 混合课程优先刷未完成视频，不足 26 分钟自动切重播补齐
3. 多门课每门独立 26 分钟自动切换 + 课间休息 inter_course_rest
4. 当日断点续跑（跳过已达标课程，补齐未满课程剩余时长）
5. courses.json enabled 开关筛选 + 重复 merge_courses 保留手动开关
6. PushDeer 推送与 Windows 本地弹窗触发逻辑
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
from datetime import date
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import daily  # noqa: E402
from zhsgo import notify as notify_mod  # noqa: E402
from zhsgo.clock import FakeClock  # noqa: E402
from zhsgo.config import Config, NotifyConfig  # noqa: E402
from zhsgo.logger import setup as setup_logging  # noqa: E402
from zhsgo.notify import Notifier  # noqa: E402
from zhsgo.risk import Budget, Guard, Pacer  # noqa: E402
from zhsgo.risk.guard import GuardConfig  # noqa: E402
from zhsgo.runner.study import StudyRunner  # noqa: E402
from zhsgo.util import AttrDict  # noqa: E402

setup_logging(log_dir=None, to_console=False)

RESULTS: List[tuple[bool, str]] = []


def check(cond: bool, msg: str) -> None:
    RESULTS.append((bool(cond), msg))
    print(("  [ok]  " if cond else "  [!!]  ") + msg)


class _FakeJar(dict):
    def copy(self):
        return _FakeJar(self)


class _FakeResp:
    text = "#EXTM3U\n#EXTINF:10,\nseg1.ts\n"


class _FakeHttp:
    def __init__(self, clock):
        self.clock = clock
        self.cookies = _FakeJar()

    def get(self, *a, **k):
        return AttrDict({}, default=None)

    def raw_get(self, *a, **k):
        return _FakeResp()

    def post(self, *a, **k):
        return AttrDict({}, default=None)


class _FakeHike:
    def course_list(self):
        return []

    def menu_tree(self, cid):
        return []


class _FakeZhidao:
    def __init__(self, clock: FakeClock, catalog: Dict[str, dict]):
        self.clock = clock
        self.catalog = catalog
        self.reports: List[Dict[str, Any]] = []

    def cross_site_login(self, rac_id: str) -> None:
        return None

    def course_info(self, rac_id: str) -> AttrDict:
        meta = self.catalog[rac_id]
        return AttrDict({
            "recruitId": meta["recruitId"],
            "courseInfo": {"name": meta["name"], "courseId": meta["courseId"]},
        }, default=None)

    def video_list(self, rac_id: str) -> AttrDict:
        meta = self.catalog[rac_id]
        lessons = []
        for idx, v in enumerate(meta["videos"], 1):
            lessons.append({
                "id": v["lessonId"],
                "name": f"课时{idx}",
                "videoSmallLessons": [{
                    "id": v["smallId"],
                    "lessonId": v["lessonId"],
                    "videoId": v["videoId"],
                    "name": v["name"],
                    "videoSec": v["videoSec"],
                }],
            })
        return AttrDict({
            "courseId": meta["courseId"],
            "videoChapterDtos": [{"id": 100, "name": "第一章", "videoLessons": lessons}],
        }, default=None)

    def study_state(self, lesson_ids, small_ids, recruit_id) -> AttrDict:
        lv: Dict[str, dict] = {}
        for meta in self.catalog.values():
            for v in meta["videos"]:
                lv[str(v["smallId"])] = {
                    "watchState": v["watchState"],
                    "studyTotalTime": v["studyTotalTime"],
                }
        return AttrDict({"lv": lv, "lesson": {}}, default=None)

    def learning_token(self, note) -> str:
        return "tok"

    def prelearning_note(self, *a, **k) -> AttrDict:
        return AttrDict({}, default=None)

    def pointer_info(self, *a, **k) -> AttrDict:
        return AttrDict({"questionPoint": []}, default=None)

    def three_dim_ware(self, *a, **k) -> AttrDict:
        return AttrDict({}, default=None)

    def report_progress(self, rac, video, course, played, last_submit, wp, token,
                        initial=False, study_total_time: Optional[float] = None):
        self.reports.append({
            "rac": rac,
            "vid": str(video.get("videoId")),
            "videoSec": float(video.get("videoSec") or 0),
            "at": self.clock.now(),
            "played": float(played),
            "study_total": float(played if study_total_time is None else study_total_time),
            "delta": float(played - last_submit),
            "wp": wp,
            "initial": bool(initial),
        })
        return AttrDict({}, default=None)

    def popup_exam(self, *a, **k):
        return AttrDict({"lessonTestQuestionUseInterfaceDtos": []}, default=None)

    def save_popup_answer(self, *a, **k):
        return AttrDict({}, default=None)


class _FakeApp:
    def __init__(self, cfg: Config, clock: FakeClock, catalog: Dict[str, dict], state=None):
        self.cfg = cfg
        self.clock = clock
        self.pacer = Pacer(cfg.pacer, clock)
        self.budget = Budget(cfg.budget, clock, state if state is not None else {})
        self.zhidao = _FakeZhidao(clock, catalog)
        self.hike = _FakeHike()
        self.http = _FakeHttp(clock)
        self.guard = Guard(GuardConfig(), None, clock)


def _make_cfg(tmpdir: str, **overrides) -> Config:
    raw: Dict[str, Any] = {
        "state_file": os.path.join(tmpdir, "state", "state.json"),
        "pacer": {
            "default_speed": 1.0,
            "max_speed": 1.5,
            "report_interval": [20, 40],
            "pause_chance": 0.0,
            "away_chance": 0.0,
            "inter_video_rest": [0, 0],
            "inter_course_rest": [180, 240],
        },
        "budget": {
            "enabled": True,
            "state_file": os.path.join(tmpdir, "state", "budget.json"),
            "session_minutes": [180, 240],
            "rest_minutes": [0, 0],
            "daily_minutes": 0,
            "daily_sessions": 0,
            "per_course_daily_minutes": 26,
        },
        "study": {
            "speed": 1.0,
            "end_threshold": 0.99,
            "tree_view": False,
            "progress_view": False,
            "initial_report": True,
            "prime_video": False,
            "rewatch_completed": True,
            "rewatch_order": "rotate",
            "rewatch_cursor_file": os.path.join(tmpdir, "state", "rewatch_cursor.json"),
        },
        "relay": {"enabled": False},
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(raw.get(k), dict):
            raw[k].update(v)
        else:
            raw[k] = v
    return Config.from_dict(raw, tmpdir)


def _course_entry(rac_id: str, name: str, video_specs: List[tuple]) -> dict:
    videos = []
    for idx, (vid, sec, st, played) in enumerate(video_specs, 1):
        videos.append({
            "lessonId": 1000 + idx,
            "smallId": 2000 + idx + abs(hash(rac_id)) % 10000,
            "videoId": vid,
            "name": f"{name}-视频{idx}",
            "videoSec": sec,
            "watchState": st,
            "studyTotalTime": played,
        })
    return {"recruitId": 10, "courseId": 20, "name": name, "videos": videos}


def test_100pct_rotating_rewatch() -> None:
    print("\n== 1) 100% 已完成课程轮换重播 ==")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_cfg(tmp)
        clock = FakeClock()
        catalog = {
            "c100": _course_entry("c100", "形势与政策", [
                ("v1", 900.0, 1, 900.0),
                ("v2", 900.0, 1, 900.0),
                ("v3", 900.0, 1, 900.0),
            ]),
        }
        app = _FakeApp(cfg, clock, catalog)
        runner = StudyRunner(app)
        runner.run_courses([{"id": "c100", "name": "形势与政策", "type": "zhidao"}])

        reps = app.zhidao.reports
        check(len(reps) >= 10, f"重播产生 {len(reps)} 次上报")
        check(app.budget.is_course_done("c100"), f"单课累计 {app.budget.course_seconds('c100') / 60:.1f} 分钟 >= 26 分钟")
        check(all(0.0 <= r["played"] <= r["videoSec"] + 1e-6 for r in reps), "所有上报 played 均严格 <= videoSec")
        check(reps[0]["vid"] == "v1" and reps[0]["played"] == 0.0, "首条重播从视频1的 0s 起步")
        v1_totals = [r["study_total"] for r in reps if r["vid"] == "v1"]
        check(v1_totals[0] >= 900.0 and all(v1_totals[i] <= v1_totals[i + 1] for i in range(len(v1_totals) - 1)),
              f"重播 study_total 从既有总时长起单调不降 ({v1_totals[0]:.0f} -> {v1_totals[-1]:.0f})")
        vids_seen = []
        for r in reps:
            if not vids_seen or vids_seen[-1] != r["vid"]:
                vids_seen.append(r["vid"])
        check(vids_seen == ["v1", "v2"], f"单视频不够 26 分钟自动顺延轮换: {vids_seen}")
        check(reps[-1]["initial"] is True, "满 26 分钟收工时最后一次上报走 saveDatabaseIntervalTimeV2")
        check(not os.path.exists(os.path.join(tmp, "state", "ALL_DONE")), "开启重播后不误写 ALL_DONE")

        cursors = runner._load_rewatch_cursors()
        check(cursors.get("c100") == 2, f"重播游标持久化为索引 2（下次从 v3 开始）: {cursors}")

        # 模拟第二天重置 budget，验证继续从 v3 轮换
        app.budget.q["date"] = "2000-01-01"
        app.budget._roll_if_new_day()
        app.budget._course_time = app.budget.q.setdefault("course_time", {})
        app.zhidao.reports.clear()
        runner.run_courses([{"id": "c100", "name": "形势与政策", "type": "zhidao"}])
        check(app.zhidao.reports[0]["vid"] == "v3", f"第二天按持久化游标轮换到 v3: {app.zhidao.reports[0]['vid']}")


def test_mixed_unfinished_then_rewatch() -> None:
    print("\n== 2) 混合进度课程先刷未完成再自动重播补齐 ==")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_cfg(tmp)
        clock = FakeClock()
        catalog = {
            "cmix": _course_entry("cmix", "混合课", [
                ("m1", 1200.0, 1, 1200.0),   # 已完成 20 分钟
                ("m2", 600.0, 0, 0.0),       # 未完成 10 分钟
            ]),
        }
        app = _FakeApp(cfg, clock, catalog)
        runner = StudyRunner(app)
        runner.run_courses([{"id": "cmix", "name": "混合课", "type": "zhidao"}])

        reps = app.zhidao.reports
        check(reps[0]["vid"] == "m2", f"优先播放未完成视频 m2: 实际首播 {reps[0]['vid']}")
        vids_seen = []
        for r in reps:
            if not vids_seen or vids_seen[-1] != r["vid"]:
                vids_seen.append(r["vid"])
        check("m1" in vids_seen and vids_seen[0] == "m2", f"看完 m2 不足 26 分钟自动切入重播 m1: {vids_seen}")
        check(app.budget.is_course_done("cmix"), "混合课最终刷满 26 分钟")


def test_multi_course_quota_and_rest() -> None:
    print("\n== 3) 多门课每门独立 26 分钟 + 课间休息 ==")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_cfg(tmp)
        clock = FakeClock()
        catalog = {
            "cA": _course_entry("cA", "课程A", [("a1", 2000.0, 1, 2000.0)]),
            "cB": _course_entry("cB", "课程B", [("b1", 2000.0, 1, 2000.0)]),
        }
        app = _FakeApp(cfg, clock, catalog)
        runner = StudyRunner(app)
        runner.run_courses([
            {"id": "cA", "name": "课程A", "type": "zhidao"},
            {"id": "cB", "name": "课程B", "type": "zhidao"},
        ])
        check(app.budget.is_course_done("cA") and app.budget.is_course_done("cB"), "A 和 B 各自满 26 分钟")
        a_reps = [r for r in app.zhidao.reports if r["rac"] == "cA"]
        b_reps = [r for r in app.zhidao.reports if r["rac"] == "cB"]
        gap = b_reps[0]["at"] - a_reps[-1]["at"]
        check(180.0 <= gap <= 250.0, f"A 与 B 之间执行了课间休息 ({gap:.1f}s)")
        check(not runner.last_course_errors, f"多课切换无异常报错: {runner.last_course_errors}")


def test_same_day_resume() -> None:
    print("\n== 4) 当日断点续跑 ==")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_cfg(tmp)
        clock = FakeClock()
        catalog = {
            "cA": _course_entry("cA", "课程A", [("a1", 2000.0, 1, 2000.0)]),
            "cB": _course_entry("cB", "课程B", [("b1", 2000.0, 1, 2000.0)]),
        }
        pre_state = {
            "budget": {
                "date": date.today().isoformat(),
                "seconds": 2165.0,
                "sessions": 1,
                "course_time": {"cA": 1565.0, "cB": 600.0},
            }
        }
        app = _FakeApp(cfg, clock, catalog, state=pre_state)
        runner = StudyRunner(app)
        runner.run_courses([
            {"id": "cA", "name": "课程A", "type": "zhidao"},
            {"id": "cB", "name": "课程B", "type": "zhidao"},
        ])
        a_reps = [r for r in app.zhidao.reports if r["rac"] == "cA"]
        b_reps = [r for r in app.zhidao.reports if r["rac"] == "cB"]
        check(len(a_reps) == 0, "已满 26 分钟的课程 A 被直接跳过")
        check(len(b_reps) >= 5, f"未满课程 B 继续补跑 ({len(b_reps)} 次上报)")
        check(app.budget.is_course_done("cB"), "课程 B 补足剩余 16 分钟达标")
        check(clock.total_slept < 1050.0, f"仅补跑剩余 ~16 分钟 (耗时 {clock.total_slept:.0f}s)")


def test_courses_json_merge_and_filter() -> None:
    print("\n== 5) courses.json 筛选与 --fetch 保留开关 ==")
    with tempfile.TemporaryDirectory() as tmp:
        cpath = os.path.join(tmp, "courses.json")
        fetched1 = [
            {"type": "zhidao", "name": "课1", "id": "id1"},
            {"type": "zhidao", "name": "课2", "id": "id2"},
            {"type": "hike", "name": "校内课", "id": "h1"},
        ]
        m1 = daily.merge_courses(fetched1, cpath)
        check([x["enabled"] for x in m1] == [True, True, False], f"首次生成默认开关正确: {m1}")

        m1[1]["enabled"] = False
        m1[2]["enabled"] = True
        daily.write_json(cpath, {"courses": m1, "fetched_at": "2026-12-10T10:00:00+08:00"})

        fetched2 = fetched1 + [{"type": "zhidao", "name": "新课3", "id": "id3"}]
        m2 = daily.merge_courses(fetched2, cpath)
        by_id = {x["id"]: x["enabled"] for x in m2}
        check(by_id == {"id1": True, "id2": False, "h1": True, "id3": True},
              f"重复 --fetch 保留原有开关并追加新课: {by_id}")

        daily.write_json(cpath, {"courses": m2, "fetched_at": "2026-12-10T10:05:00+08:00"})
        enabled = daily.load_enabled_courses(cpath)
        check([x["id"] for x in (enabled or [])] == ["id1", "h1", "id3"],
              f"仅加载 enabled=true 课程: {[x['id'] for x in (enabled or [])]}")


def test_notify_pushdeer_and_popup() -> None:
    print("\n== 6) PushDeer 与 Windows 本地弹窗通知 ==")
    sent_posts: List[dict] = []
    popups: List[dict] = []

    orig_post = Notifier._post
    orig_popup = notify_mod.show_windows_popup
    orig_beep = notify_mod.beep

    def fake_post(url: str, **kw) -> bool:
        sent_posts.append({"url": url, "kw": kw})
        return True

    def fake_popup(title: str, body: str, timeout_sec: int = 45, icon: int = 48) -> bool:
        popups.append({"title": title, "body": body, "icon": icon})
        return True

    Notifier._post = staticmethod(fake_post)  # type: ignore[assignment]
    notify_mod.show_windows_popup = fake_popup
    notify_mod.beep = lambda *a, **k: None
    try:
        cfg = NotifyConfig(
            enabled=True,
            pushdeer_key="PDU_TEST_SECRET",
            pushdeer_endpoint="https://custom.pushdeer.local/message/push",
            local_popup=True,
            local_popup_on_success=False,
            local_beep=False,
        )
        n = Notifier(cfg)
        n.send("今日打卡完成", "- 形势与政策：26.0 / 26 分钟", level="info")
        check(len(sent_posts) == 1, "正常完成触发 1 次 PushDeer 推送")
        check(sent_posts[0]["url"] == "https://custom.pushdeer.local/message/push", "使用自定义 PushDeer 端点")
        check(sent_posts[0]["kw"]["data"]["pushkey"] == "PDU_TEST_SECRET", "PushDeer pushkey 正确传参")
        check(sent_posts[0]["kw"]["data"]["type"] == "markdown", "PushDeer 使用 markdown 格式")
        check(len(popups) == 0, "正常完成且 local_popup_on_success=False 时不弹打扰窗")

        n.send("登录已过期", "请重新扫码", level="error")
        check(len(sent_posts) == 2, "异常时同时发送 PushDeer 告警")
        check(len(popups) == 1 and popups[0]["title"] == "登录已过期", "异常时触发 Windows 本地弹窗")
    finally:
        Notifier._post = orig_post
        notify_mod.show_windows_popup = orig_popup
        notify_mod.beep = orig_beep

    cfg_cli = Config.from_dict({"budget": {"daily_minutes": 26, "daily_sessions": 2, "session_minutes": [45, 65]}}, HERE)
    args = daily.build_parser().parse_args(["--per-course-minutes", "26"])
    daily.apply_args(cfg_cli, args)
    check(cfg_cli.budget.per_course_daily_minutes == 26.0 and cfg_cli.budget.daily_minutes == 0.0,
          "启用 per_course_daily_minutes 时自动解除旧 26 分钟全局截断")


def main() -> int:
    tests = [
        test_100pct_rotating_rewatch,
        test_mixed_unfinished_then_rewatch,
        test_multi_course_quota_and_rest,
        test_same_day_resume,
        test_courses_json_merge_and_filter,
        test_notify_pushdeer_and_popup,
    ]
    for i, fn in enumerate(tests):
        random.seed(9000 + i * 101)
        fn()

    passed = sum(1 for ok, _ in RESULTS if ok)
    failed = [m for ok, m in RESULTS if not ok]
    print("\n" + "=" * 60)
    print(f"Gate 1 扩展测试通过 {passed}/{len(RESULTS)}")
    if failed:
        for m in failed:
            print(f"  FAIL: {m}")
        return 1
    print("ALL EXTENDED TESTS PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
