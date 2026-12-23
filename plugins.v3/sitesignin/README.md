# 站点签到优化（Sunny / 高清杜比）

基于 `jxxghp/MoviePilot-Plugins` 的 `autosignin` 精简改造，针对 **Sunny（sunnypt.top）** 与 **高清杜比（www.uhddolby.com）** 的签到失败 / 未确认问题做了专门优化。

## 要求

- MoviePilot **v3.3.6+**
- 站点登录态（Cookie）由站点管理 / CookieCloud 正常同步

## 与上游 autosignin 的关键差异

| 项目 | 上游 autosignin | 本插件 |
|---|---|---|
| 站点范围 | 内置 25 个专用处理器 | 保留上游全部 25 个专用处理器（Sunny、高清杜比另做专门优化） |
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

## CookieCloud 自动同步（Sunny / 高清杜比）

MoviePilot 自带 CookieCloud 定时同步，但周期较长（默认 24 小时）。本插件在签到 / 登录前会**直接读取一次 CookieCloud 最新数据**：

- 只处理 Sunny 与高清杜比（处理器的 `cookiecloud_sync = True`），按站点域名匹配 Cookie（高清杜比兼容 `uhddolby.com` / `hddolby.com` 新旧域）。
- 与站点管理里的 Cookie 不同时，通过 `SiteOper.update_cookie` **写回站点管理**，并立即用新 Cookie 执行签到 / 登录。
- 专用处理器返回「Cookie 已失效 / 会话令牌已失效」时，会强制重新拉取一次 CookieCloud；拿到不同的新 Cookie 就自动重试一次。
- 同一轮任务内 CookieCloud 只下载一次（多站点共享缓存）；CookieCloud 未配置、读取失败或未提供 `CookieCloudHelper` 时自动跳过，不影响原有流程。
- 配置项「自动从 CookieCloud 同步 Cookie（Sunny / 高清杜比）」默认开启，可关闭。

> 如果 CookieCloud 里的 Cookie 本身也已过期（浏览器里已退出登录），插件拿到的仍是失效 Cookie，此时仍需先在浏览器重新登录站点，再让插件同步。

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
├── signin.png           插件图标（相对插件目录加载）
└── sites/
    ├── __init__.py      站点处理器基类（移植自上游）
    ├── sunnypt.py       Sunny 专用签到
    ├── hddolby.py       高清杜比专用签到（本次新增）
    └── *.py             其余上游站点专用处理器（高清视界、学校、听听歌等全部保留）
```

## 详情页

详情页完整保留上游 autosignin 的数据展示：顶部四张统计卡片（今日签到、签到未完成、今日登录、历史范围），下方是「签到状态」7 天矩阵，每个站点显示历史记录条数与逐日状态点，失败 / 仅登录未签到 / 已签到 / 未记录分别用不同图标与颜色区分。

## 迁移原插件历史数据

插件数据按插件 ID 隔离，本插件（SiteSignIn）看不到原 autosignin 的历史记录。若想把原来的签到/登录历史接过来显示：

1. 在插件配置里找到「**从原插件迁移历史数据**」，填入源插件 ID（上游 autosignin 一般为 `AutoSignIn`）。
2. 保存配置。插件初始化时会把源插件的历史数据复制到本插件，**只补本插件缺失的记录，不覆盖已有数据**，完成后会通过通知告知迁移条数，并自动清空该输入框（不会重复迁移）。
3. 刷新详情页即可看到原来的历史。

> 说明：只迁移历史数据 key（`M月D日` 明细、`签到-YYYY-MM-DD` / `登录-YYYY-MM-DD` 汇总），不迁移原插件的配置项。若源插件 ID 不是默认值，请按实际填写（可在原插件数据或数据库中确认）。

## 测试

仓库 `tests/` 下提供离线回归（用替身模拟 MoviePilot 的 `app.*` 与网络响应）：

```bash
python3 tests/test_signin.py            # 两个站点的签到/失败/未确认判定
python3 tests/test_dispatch.py          # 处理器分派、登录站点默认全部、表单
python3 tests/test_migrate.py           # 历史数据迁移
python3 tests/test_handlers_restored.py # 恢复的专用处理器（高清视界/学校/听听歌）与杜比判定
python3 tests/test_cookiecloud.py       # CookieCloud 自动同步、失效重试、域名匹配
```
