# 站点签到优化（Sunny / 高清杜比）

基于 `jxxghp/MoviePilot-Plugins` 的 `autosignin` 精简改造，针对 **Sunny（sunnypt.top）** 与 **高清杜比（www.uhddolby.com）** 的签到失败 / 未确认问题做了专门优化。

## 要求

- MoviePilot **v3.3.6+**
- 站点登录态（Cookie）由站点管理 / CookieCloud 正常同步

## 与上游 autosignin 的关键差异

| 项目 | 上游 autosignin | 本插件 |
|---|---|---|
| 站点范围 | 内置 25 个专用处理器 | 仅内置 Sunny、高清杜比两个专用处理器，其余站点走通用 `attendance.php` 签到 |
| 高清杜比 | 当作 API 站点，只用 RSSKEY 做连接检测 → 永远「登录成功，签到未确认」 | 用 Cookie 真正访问 `attendance.php` 签到；API Key 不冒充签到 |
| 签到站点 | 可选全部 / 勾选 | 仅签到勾选的站点 |
| 登录站点 | 单独勾选 | 可勾选，也可选「全部」使用站点管理里的全部站点；留空按全部处理 |
| 无关功能 | Cloudflare 自动优选、随机调度、富文本等 | 移除 Cloudflare 自动优选与随机调度，保留富文本通知开关 |

## 为什么要改高清杜比

上游把高清杜比归到「API 站点」，只用 RSSKEY 调 `GET /api/v1/user/data` 确认登录，结果固定为「登录成功，签到未确认」。但该站真正的签到必须靠 **Cookie 访问 `attendance.php`**，RSSKEY 只用于搜索 / 下载 / 用户信息，不具备签到能力。

本插件对高清杜比：

1. 有 Cookie → 访问站点配置地址下的 `attendance.php`，兼容新旧域名（`www.uhddolby.com` / `hddolby.com`）。
2. 仅在没有 Cookie 时，才明确提示「签到需要 Cookie，API Key/RSSKEY 不能签到」，不再误报成功。
3. 只在可见页面命中明确的完成文案（「今日已签到」「签到成功」「请不要重复签到」等）时确认成功。
4. 识别两步验证拦截页（新网络首次使用 Cookie 会要求两步验证），给出可操作提示。
5. HTTP 401/403/429/5xx、Cloudflare 挑战、登录表单（Cookie 失效）分别分类，失败原因清晰。
6. 提交后未确认时回读一次签到页再判定，避免异步跳转漏判。

## Sunny 优化点

沿用并保留上游 `sunnypt.py` 的强化逻辑：

- Cookie 换会话 `accessToken`，再调用 `/api/v1/attendance/status` 与 `/check-in`；
- 签到接口超时保底 60 秒（站点偶发慢响应，默认 15 秒会稳定误判）；
- 提交只读失败后回查当日状态，避免重复提交；
- 业务码区分今日已签到（400001）、会话失效（401000）；
- 网络超时 / 连接失败单独归类，不误判为 Cookie 失效。

## 安装

1. 在 MoviePilot「插件」页 → 插件市场 → 设置，添加插件仓库地址：
   `https://github.com/ShawsFOR/MoviePilot`
2. 刷新插件市场，找到「站点签到优化」并点击安装。
3. 启用并配置：
   - **签到站点**：勾选需要签到的站点（Sunny、高清杜比在内）。
   - **登录站点**：选「全部」即用站点管理里的全部站点保号；也可自行勾选；留空按全部处理。
   - **执行周期**：5 位 cron，或间隔小时数；留空默认每天 8:00。
   - **发送通知**：开启后汇总签到 / 登录结果。
4. 可在「立即运行一次」验证。

## 结果口径

- **签到成功**：站点返回明确的完成状态或奖励文案。
- **登录成功，签到未确认**：已确认登录，但不能证明当天签到完成，不计入签到成功（详情页显示「登录」）。
- **登录或访问失败**：保留网络、验证码、登录失效、HTTP 状态等实际原因。

## 文件结构

```
sitesignin/
├── __init__.py          主框架：配置/定时/签到登录/通知/历史/详情页
├── result.py            签到与登录证据判定（移植自上游）
├── notification.py      结构化通知（移植自上游）
└── sites/
    ├── __init__.py      站点处理器基类（移植自上游）
    ├── sunnypt.py       Sunny 专用签到
    └── hddolby.py       高清杜比专用签到（本次新增）
```

## 测试

仓库 `tests/` 下提供离线回归（用替身模拟 MoviePilot 的 `app.*` 与网络响应）：

```bash
python3 tests/test_signin.py     # 两个站点的签到/失败/未确认判定
python3 tests/test_dispatch.py   # 处理器分派、登录站点默认全部、表单
```
