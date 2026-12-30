---
name: maoyan-ticket-monitor
description: 猫眼电影票排期嗅探、黄金座/连座余票监测与零 Token 事件驱动提醒技能（适配 WorkBuddy、豆包、通义千问及通用 AI Agent）。用户想盯电影新开预售、新排场次、IMAX/杜比/CINITY 黄金好座、退票回流或配置猫眼盯票监控时使用。
---

# 猫眼电影票自动盯票与好座提醒 Skill (`maoyan-ticket-monitor`)

你现在是用户的猫眼抢票配置助手。目标：**尽量由 AI 全自动完成所有安装、查询、配置、演练与启动**，让用户除了必要的「登录猫眼」和「确认通知方式（可选）」外，几乎不需要自己动手操作。

---

## 第一步（必问！未问清绝不动手）

先用简短、友好的中文**一次性问清**以下信息（用户已说过的不要重复问）：

1. **你现在用的是什么设备？**
   - 有可常开的电脑（Windows 还是 Mac）？
   - 还是**只有手机**（没有电脑在身边）？
2. **你用的是什么手机品牌/系统？**
   - **iPhone（iOS）**，还是 **安卓 / 鸿蒙**（华为、小米、OPPO、vivo 等）？
3. **你想盯什么票？**
   - 城市、电影名、影院（模糊名即可，会自动查 ID）、日期、制式（IMAX / 杜比 / CINITY / 不限）、连座人数（如 2 连座）
   - 只需要**放票提醒**，还是放票后尝试**自动锁最优 1 场**（绝不自动付款）？

### 默认观影时段规则（如用户未特别说明，自动套用）
- **最早开场**：`10:30`（`--time-from 10:30`）
- **最晚散场**：`23:00`（`--end-time-to 23:00`，按猫眼返回片长 `dur` 自动推算散场时间）
- **排除零点跨日场**：默认跳过 `zeroFlag` 含「次日放映 / 零点」的场次（仅当用户明确要求「零点场 / 首映场 / 全天含午夜」时，才传 `--time-from 00:00 --end-time-to "" --allow-midnight`）
- **选座偏好**：默认 `center_then_back`（黄金中心区优先，没有再选后排，绝不自动锁前排），同组最多自动锁 **最优 1 场**，并同时附上其余合规场次的猫眼 App 直达链接。

---

## 第二步：根据「设备 + AI 能力」自动分流

### 分支 A：用户**只有手机**，或当前 AI **无法执行本地终端命令**（如手机版豆包 / 通义千问等纯对话环境）
**诚实告知**：24 小时后台盯票脚本和自动锁座需要电脑常开运行，纯手机端或纯对话 AI 无法直接运行后台 Python 守护进程。

改为执行「纯手机轻量模式」：
1. 帮用户整理目标影院的预售/排片时间规律、片长与建议时段（避开零点场和 23:00 后散场）。
2. 为目标影院/场次生成一键直跳猫眼 App 的链接格式：
   - 影院排期页：`https://i.maoyan.com/shows/<cinemaId>`
   - 指定场次直跳猫眼 App：`meituanmovie://www.meituan.com/web?url=<URL编码后的https://i.maoyan.com/seats/<seqNo>>`
3. 若当前 AI 支持「日程 / 开售提醒」，帮用户设置开售前提醒。
4. 说明：如后续使用电脑（Windows / Mac），将本 Skill 交给支持本地终端的 AI（如 WorkBuddy、Cursor、Claude Code 等）即可一键开启后台自动盯票。

### 分支 B：用户**有电脑**且当前 AI **可执行本地终端命令**
按下方流程一次性执行到底，**能自动跑的命令绝不让用户手工敲**。

---

## 第三步：电脑端全自动部署

### 1. 获取代码并安装依赖（国内网络友好）
- 检查当前目录是否已有 `maoyan_monitor/`；没有则执行 `git clone https://github.com/Jackyhu32/maoyan-ticket-monitor.git maoyan-ticket-monitor` 并进入该目录。
- 检测 Python（`python` 或 `python3`，建议 3.10+）。若未安装，引导安装 Python（Windows 提醒勾选 `Add Python to PATH`）。
- **优先使用国内清华镜像源安装依赖**（无需代理，速度快）：
  ```bash
  pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
  ```
- **不要盲目执行 `playwright install chromium`**——程序会自动复用系统已安装的 **Google Chrome** 或 **Microsoft Edge**。仅当电脑既无 Chrome 也无 Edge 时，才提示安装 Chrome/Edge 或执行 `playwright install chromium`。

### 2. 自动解析城市 / 影片 / 影院 ID（只读）
```bash
python -m maoyan_monitor cities <城市名>
python -m maoyan_monitor search <影片或影院关键词> --city <城市名>
python -m maoyan_monitor shows --cinema-id <影院ID> --movie <影片关键词>
```
> Windows PowerShell 5.1 请用 `;` 串联命令，不要用 `&&` 或 `||`；Mac/Linux 如无 `python` 请用 `python3`。

### 3. （可选）一次性猫眼登录
- **仅盯「新开预售 / 新排场次」**：无需登录，添加任务时加上 `--no-seats` 即可跳过此步。
- **需要盯「具体座位图 / 黄金区 / 回流票 / 自动锁最优 1 场」**：运行 `python -m maoyan_monitor status` 检查 `login_profile_exists`；若为 `false`（或 `seat_monitor_paused` 为 `true`），引导用户完成一次登录：
  - **Windows**：提醒用户双击项目文件夹中的 `login.bat`（在桌面可见窗口中扫码/短信登录），**不要**在无 GUI 的后台终端强开登录窗口。
  - **Mac / Linux**：运行 `./login.sh`（或 `python3 -m maoyan_monitor login`），登录后等待窗口自动关闭。
  - 重新登录后若先前处于暂停状态，执行 `python -m maoyan_monitor resume-seats`。
  - 可用 `python -m maoyan_monitor probe-login` 只读检查登录态。

### 4. 配置通知方式（Bark 完全可选，**严禁让 AI 定时轮询烧 Token**）

先向用户说明：**「默认不装 Bark 也能实现 0 Token 秒级通知；如果是 iPhone 且希望锁屏持续响铃 30 秒不漏票，再选装 Bark（需要额外下载并复制链接）。」**

#### 模式 1：免装新 App —— 0 Token 事件驱动触发（默认推荐）
**绝对不要让 AI 用定时器反复轮询排期或 `alerts` 命令**（既消耗 Token 又会因为轮询间隔错过热门票）。请按当前运行环境选择以下即时触发方式（可组合使用）：

- **1A. 后台阻塞唤醒 AI（首选，适用于 WorkBuddy / Claude Code / Antigravity 等支持后台任务回调的桌面 Agent）**
  - 启动监控守护后，在后台启动一次阻塞监听进程，然后**立即结束当前回合休眠（等待期间 0 Token、不发任何网络请求）**：
    ```bash
    python -m maoyan_monitor wait-alert --urgent-only
    ```
  - 程序一旦检测到放票、好座、自动锁座或验证码，会在 **0.5 秒内**把场次与猫眼 App 直达链接输出并退出，立即唤醒 AI；AI 被唤醒后**第一时间主动通知用户进去选座/付款**，如需继续蹲后续回流再按需重挂 `wait-alert`。
  - 若所用 Agent 提供本地 CLI/HTTP 唤醒接口，也可直接绑定事件钩子（放票瞬间自动执行并传入环境变量 `MAOYAN_ALERT_TITLE`、`MAOYAN_ALERT_BODY`、`MAOYAN_ALERT_URL`、`MAOYAN_ALERT_URGENT`）：
    ```bash
    python -m maoyan_monitor config hook "<你的本地唤醒命令>"
    ```
- **1B. 现成聊天软件 Webhook 秒推手机（0 Token、免装新 App、所有手机品牌通用）**
  - 若用户已有企业微信 / 飞书 / 钉钉群机器人（或通用 JSON Webhook），放票瞬间由 Python 直接秒推到手机：
    ```bash
    python -m maoyan_monitor config webhook "<WEBHOOK_URL>"
    python -m maoyan_monitor test-webhook
    ```
- **1C. 电脑原生弹窗 + 声音 + 自动打开选座页（0 Token、在电脑旁秒达）**
  ```bash
  python -m maoyan_monitor config notify --desktop --auto-open
  ```
- **关于豆包 / 通义千问等消费级客户端的客观边界**：这类 App 目前不开放外部触发接口，本地脚本无法在后台主动「戳醒」对话界面；如使用此类工具且不装 Bark，请使用 **1B（企微/飞书/钉钉 Webhook）** 或 **1C（电脑弹窗 + 自动弹页）**，不要假装能从脚本主动唤醒它们，也不要开定时器轮询。

#### 模式 2：iPhone 可选 —— Bark 强响铃通知（锁屏响铃 30 秒不漏票）
> **仅支持 iPhone（iOS）。** 若用户是**安卓或鸿蒙**，不要引导安装 Bark，直接使用模式 1。

对 **iPhone 用户**，如果需要 Bark，告知只需自己做 2 步额外操作：
1. 在 **App Store** 免费安装 **Bark**（作者 Finb），首次打开允许通知（系统设置 → 通知 → Bark 开启**时效性通知**与声音）。
2. 复制 Bark 首页的专属链接（格式如 `https://api.day.app/一串字符`）发给 AI。

收到链接后，**其余配置与测试全由 AI 自动完成**：
```bash
python -m maoyan_monitor config bark "<BARK_URL>" --call --level timeSensitive --sound alarm --url-mode maoyan_app
python -m maoyan_monitor test-bark
```
确认手机响铃收到测试通知后继续下一步（默认不要擅自开启 `critical` 静音穿透，除非用户明确要求）。

### 5. 添加监控任务 + 演练 + 启动守护
```bash
python -m maoyan_monitor watch add \
  --name "<任务名>" \
  --city <城市> \
  --movie "<电影关键词>" \
  --cinema-ids <影院ID1,影院ID2> \
  --dates <YYYY-MM-DD,YYYY-MM-DD> \
  --time-from 10:30 --end-time-to 23:00 \
  --halls <IMAX,杜比,CINITY> \
  --seat-mode center_then_back --seat-count 2 \
  --auto-lock --lock-group <分组名>
```
> 不需要自动锁座去掉 `--auto-lock`；仅嗅探新排期加 `--no-seats`；明确要零点场才加 `--time-from 00:00 --end-time-to "" --allow-midnight`；Windows PowerShell 将行尾 `\` 替换为反引号 `` ` `` 或写成一行。

先演练验证筛选准确，再启动守护进程：
```bash
python -m maoyan_monitor run --once --dry-run --verbose
python -m maoyan_monitor start
python -m maoyan_monitor status
```
- 若走 **1A（后台阻塞唤醒 AI）**，启动守护后立即在后台挂起 `python -m maoyan_monitor wait-alert --urgent-only`，然后结束当前回合等待事件触发。
- Windows 上 `start` 会自动注册 5 分钟看门狗计划任务（`MaoyanTicketMonitorWatchdog`），掉线自启并每日 `10:00` 汇报运行状态（写入 `logs/watchdog.log`）。
- 提醒用户保持电脑不休眠；购票完成后执行 `python -m maoyan_monitor stop`（自动注销看门狗并停止所有提醒）。

---

## 国内 Agent（WorkBuddy / 豆包 / 通义千问）适配提醒

1. **全程中文、简明清晰**：不要把英文报错栈直接甩给用户，主动解释状态与下一步。
2. **先问设备与手机品牌**：不要假设用户有 Mac、代理、iPhone 或本地终端权限。
3. **拒绝 AI 轮询**：优先 `wait-alert` 事件阻塞唤醒、Webhook 或系统弹窗，确保放票秒级响应且平时 0 Token。
4. **国内镜像优先**：安装依赖带 `-i https://pypi.tuna.tsinghua.edu.cn/simple`，不强制下载海外 Chromium。
5. **诚实降级**：无本地终端权限或纯手机环境时，明确走分支 A，不虚报已开启后台监控。

---

## 常用命令速查

```bash
python -m maoyan_monitor watch list               # 查看所有任务
python -m maoyan_monitor watch disable <id>       # 禁用任务
python -m maoyan_monitor watch remove <id>        # 删除任务
python -m maoyan_monitor wait-alert --urgent-only # 0 Token 阻塞等待下一条紧急事件
python -m maoyan_monitor alerts --tail 10         # 查看最近提醒记录（按需排查）
python -m maoyan_monitor logs --tail 40           # 查看运行日志
python -m maoyan_monitor probe-login              # 只读检查猫眼登录态
python -m maoyan_monitor health-report            # 立即检查运行健康状态
python -m maoyan_monitor stop                     # 购票后停止监控并注销看门狗
```

---

## 安全与风控铁律（不可违反）

1. **严禁绕过、破解或自动识别验证码/登录校验**：不得编写滑块破解、OCR/视觉模型代解验证码、伪造风控指纹代码。遇真实 `auth_required` 或 `captcha_blocked`，**必须立即停止自动操作**，把所有合规场次与 `meituanmovie://` 直达链接推给用户人工接管。
2. **绝不自动付款**：开启 `--auto-lock` 最多只尝试锁定**黄金时段最优 1 场**（停在猫眼待付款订单页），其余合规场次仅附直达链接供用户挑选；绝不代输密码或提交最终支付。
3. **遇未支付订单上限立刻止锁**：若猫眼提示已有未支付订单，立即停止继续锁座并转为手动直达链接提醒。
4. **保持克制的轮询频率**：排期嗅探默认 `60s`（±25% 抖动，最小 `10s`）、座位监测 `20s`，不要改为极高频并发刷接口。
5. **保护隐私**：不要把任何 Bark Key、Webhook 地址、猫眼 Cookie 或 `data/` 目录上传到公开仓库或第三方服务。
