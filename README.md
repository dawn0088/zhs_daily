<div align="center">

# 🌲 zhs_daily (`zhsgo`) · 多课程独立打卡与重播增强版

**智慧树（知到）每门启用课每日 25 分钟全自动学习助手 · 100% 课程轮换重播 · 习惯分拉满**

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Protocol: 2026 V2 Dual-Channel](https://img.shields.io/badge/Protocol-2026%20V2%20Dual--Channel-success)](#)
[![Upstream: Violiate/zhs_daily v1.0.1](https://img.shields.io/badge/Upstream-Violiate%2Fzhs__daily%20v1.0.1-informational)](https://github.com/Violiate/zhs_daily)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

</div>

---

> [!IMPORTANT]
> **原作者声明与致谢**：本项目基于开源项目 **[`Violiate/zhs_daily`](https://github.com/Violiate/zhs_daily)（`v1.0.1`）** 进行二次开发与增强，核心协议分析、反风控节拍器（`Pacer`）、观看点推进（`WatchPoint`）、智能验证码中继（`BrowserRelay`）与整体架构均归功于原作者 **Violiate**。本衍生版本完整保留原项目的 [MIT License](LICENSE) 与 [免责声明 (`DISCLAIMER.md`)](DISCLAIMER.md)。
>
> **合规提示**：仅限本人在合法合规前提下于个人账号按正常学习节奏使用，**严禁用于收费代刷等商业牟利行为**。

---

## 一、基于原版 `v1.0.1` 的核心更新（Changelog）

相比上游原版 [`Violiate/zhs_daily` `v1.0.1`](https://github.com/Violiate/zhs_daily/releases/tag/v1.0.1)，本版本针对「多门课各自拿满每日 25 分钟习惯分」与「100% 已完成课程继续打卡」做了以下 6 项重点更新：

1. **100% 已完成课程自动轮换重播（修复服务端 `code=-8` 校验）**
   - 在 `study:` 配置中新增 `rewatch_completed: true`、`rewatch_order: "rotate"` 与 `rewatch_cursor_file`（默认 `./state/rewatch_cursor.json`）。
   - 优先完成未观看视频（`watchState != 1`）；当课程已全部 100% 或剩余未完成视频不足当日目标时，自动按课程视频列表顺序轮换重播。
   - **协议合规设计**：重播时视频内位置严格从 `0s` 推进且绝不超过 `videoSec`，同时在 `report_progress` / `report_db` / `report_cache` 中拆分「视频当前位置 `position`」与「累计学习总时长 `study_total_time`（从服务端既有 `studyTotalTime` 起单调累加）」，实测避免服务端 `saveDatabaseIntervalTimeV2` 报错 `code=-8 学习总时长下降了`；开启重播后不误写 `state/ALL_DONE`。
2. **每门启用课独立刷满 26 分钟（稳拿 25 分钟习惯分）**
   - 原版 `budget.daily_minutes: 26` 为全账号合计总上限；本版新增 `budget.per_course_daily_minutes: 26` 与独立异常 `CourseQuotaReached`。
   - 每一门启用课程在 `state/budget.json -> course_time` 中独立计时；达标瞬间触发一次 `saveDatabaseIntervalTimeV2` 数据库持久化落库，随后自动切换下一门未达标课程，不再与全局 `BudgetExhausted` 混淆截断。
3. **让 `courses.json` 成为真正生效的选课开关**
   - 运行 `--fetch` 拉取课程清单时，为每门课程生成 `"enabled": true/false` 字段（默认启用 `zhidao` 共享课，关闭 `hike` 校内课）。
   - 重复执行 `--fetch` 会按课程 `id` 合并并**保留用户手动修改过的 `enabled` 开关**；支持命令行 `--course <ID...>` 临时覆盖。
4. **严格串行课间休息、当日断点续跑与单课错误隔离**
   - 新增 `pacer.inter_course_rest: [180, 480]`（3~8 分钟随机可中断休息），完成一门课后与下一门课之间自然停顿；启用按课配额时自动放宽旧的单会话/总时长截断。
   - 同日中途断开或重启后自动读取 `state/budget.json`，跳过今天已满 26 分钟的课程，仅补跑未达标课程剩余时长；单门课偶发异常记录后继续跑剩余课程，仅 `AuthError` / `RiskLocked` 立即熔断。
5. **逐门 `--status` 进度面板 + Windows 异常弹窗 + PushDeer 手机日报**
   - `--status` 除总计外逐门列出所有启用课程的名称、ID、今日已学分钟与达标状态。
   - [zhsgo/notify.py](zhsgo/notify.py) 新增 **PushDeer** 推送（支持官服与自建 `pushdeer_endpoint`，每日完成推送 Markdown 日报，异常实时告警）及 **Windows 非阻塞本地弹窗**（登录过期/验证码/风控异常时桌面提醒，正常完成默认静默）。
6. **Windows 计划任务脚本升级（[install_task.ps1](install_task.ps1)）**
   - 修复旧版脚本硬编码 `--minutes 26` 覆盖全局总时长的问题，默认直接读取 `config.yaml` 的每门课 26 分钟配置，将 `-ExecutionTimeLimit` 从 1 小时放宽到 **4 小时**，保持每日 `09:00` + `0~15` 分钟随机延迟及错过开机自动补跑。

---

## 二、快速上手

### 方式一：免安装 EXE 版（Windows 推荐）

1. 前往本仓库 **[Releases](../../releases)** 下载最新 `zhs-daily-windows-x64.zip` 解压到任意文件夹；
2. 首次使用双击 **`run_login.bat`**（或直接双击 `zhs-daily.exe` 选 `4`），用手机「知到」App 扫码登录（登录态固化在 `state/state.json`，可维持数周）；
3. （可选）双击 `zhs-daily.exe` 选 `5` 拉取课程清单到 `courses.json`，把不想刷的课程 `"enabled"` 改为 `false`；
4. （可选）在 `config.yaml` 的 `notify.pushdeer_key` 填入 PushDeer Key 接收手机日报；
5. 双击 **`run_daily.bat`** 开始每门启用课 26 分钟自动打卡，或配置每日定时自动运行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Time 09:00
   ```

### 方式二：Python 源码版

```powershell
# Python 3.10+
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

.\.venv\Scripts\python.exe daily.py --login
.\.venv\Scripts\python.exe daily.py --fetch
.\.venv\Scripts\python.exe daily.py --status
.\.venv\Scripts\python.exe daily.py
```

---

## 三、常用命令与退出码速查

| 命令 | 说明 |
| :--- | :--- |
| `daily.py` / `zhs-daily.exe` | 按 `config.yaml` 与 `courses.json` 对每门启用课各刷 26 分钟 |
| `daily.py --fetch` | 拉取并更新 `courses.json`（保留已有的 `enabled` 手动开关） |
| `daily.py --status` | 逐门查看今日已刷分钟数与达标状态 |
| `daily.py --course <ID...>` | 仅学指定课程 ID（临时覆盖 `courses.json`） |
| `daily.py --per-course-minutes <N>` | 临时覆盖每门课每日目标分钟数 |
| `daily.py --all` | 一口气刷完模式（解除每日时长限制，刷完所有未完成视频） |
| `daily.py --all --no-rest --speed 1.25` | 冲刺全速直通模式 |
| `daily.py --login` | 强制重新扫码登录 |
| `daily.py --dry-run` | 仅打印生效配置，不发起网络请求 |

退出码：`0` 正常完成 / 今日已达标；`2` 登录态失效（写入 `state/NEED_LOGIN`）；`3` 验证码未通过；`4` 风控熔断；`5` 已有实例在运行。

---

## 四、关键配置说明（[`config.example.yaml`](config.example.yaml)）

```yaml
pacer:
  default_speed: 1.0            # 原速播放最稳
  inter_course_rest: [180, 480] # 每门课刷满后，切下一门课前随机休息 3~8 分钟

budget:
  session_minutes: [180, 240]   # 兼容多门课串行总时长
  daily_minutes: 0              # 0 = 不限制全账号总分钟，由下方按门控制
  daily_sessions: 0             # 0 = 支持同日断点续跑
  per_course_daily_minutes: 26  # 每门启用课每日各自刷满 26 分钟（稳拿 25 分钟习惯分）

study:
  rewatch_completed: true       # 100% 已完成课程自动轮换重播补满当日 26 分钟
  rewatch_order: "rotate"       # rotate = 按视频列表顺序轮换
  rewatch_cursor_file: "./state/rewatch_cursor.json"

notify:
  pushdeer_key: ""              # 填入 PushDeer Key 启用手机每日日报与异常告警
  pushdeer_endpoint: "https://api2.pushdeer.com/message/push"
  local_popup: true             # 登录过期/风控/异常时电脑弹窗提醒
  local_popup_on_success: false # 正常完成默认静默
```

---

## 五、离线测试与本地打包 EXE

```powershell
python tests/run_tests.py
python tests/test_popup.py
python tests/test_progress.py
python tests/test_per_course_rewatch.py

pip install pyinstaller
python packaging/build.py release
```

---

## 六、致谢与开源许可

- 上游原项目：[`Violiate/zhs_daily`](https://github.com/Violiate/zhs_daily)（Author: **Violiate**）
- 开源协议：[MIT License](LICENSE) · 使用前请阅读 [`DISCLAIMER.md`](DISCLAIMER.md)
