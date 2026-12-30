# 猫眼电影排期嗅探与好座提醒 (`maoyan-ticket-monitor`)

开箱即用的一键 AI 盯票 Skill + 本地零 Token 监控引擎。  
支持 **WorkBuddy / 豆包 / 通义千问 / Cursor / Claude Code / Antigravity** 等 AI 助手。

> **⚠️ 合规声明**：本工具**不绕过、不代解滑块验证码，不自动付款**。遇到真实验证码会立刻停下并推送直达链接交由本人操作。

---

## 一键复用 Prompt（直接复制发给你的 AI）

```text
请先读取并严格遵循这个猫眼抢票 Skill：https://github.com/Jackyhu32/maoyan-ticket-monitor/blob/main/SKILL.md 。先问清楚我现在用的是什么设备（Windows/Mac 电脑还是只有手机）、手机是什么品牌（iPhone 还是安卓/鸿蒙），以及我想盯的城市、电影、影院、日期、制式和连座数（没特别说明就默认 10:30 后开场、23:00 前散场、跳过零点场）。通知方式可选：不装 Bark 时请优先用零 Token 的事件驱动唤醒（wait-alert 阻塞等待、本地 hook、企微/飞书/钉钉 Webhook 或电脑弹窗+自动弹页），不要开 AI 定时器轮询；如果是 iPhone 且我想装 Bark 强响铃，再一步一步教我安装并把剩下的全帮我配好。请尽量帮我一次过全部自动配置并运行起来，除了需要我自己扫码登录猫眼外尽量别让我动手。
```

---

## 核心特性

- **默认人性化观影时段**：未特别说明时默认 **10:30 后开场**、**23:00 前散场**（按猫眼影片片长 `dur` 自动推算），自动排除零点跨日场；`13:00–19:30` 黄金场次优先排序。
- **双层低耗监控**：
  1. **免登录排期嗅探**：新开预售、新排场次同轮合并为 1 条汇总提醒，避免连发轰炸。
  2. **已登录座位/回流票监测**：读取实时座位图，支持黄金中心区优先、后排备选、连座与防留单座规则。
- **可选自动锁最优 1 场**：仅锁定黄金时段最优 1 场并停在待付款订单（绝不自动付款），同时附上其余合规场次的猫眼 App 一键直达链接（`meituanmovie://`）；遇「已有未支付订单」或验证码立刻止锁。
- **0 Token 事件驱动通知（告别 AI 轮询延迟与 Token 浪费）**：
  - **`wait-alert` 阻塞唤醒 AI**：本地文件监听零耗电/零 Token，放票 **0.5 秒内**触发退出并唤醒桌面 Agent（如 WorkBuddy / Claude Code / Antigravity）。
  - **本地 hook 命令（`config hook`）**：放票瞬间调用自定义唤醒脚本/接口（通过环境变量传递标题、正文与链接）。
  - **现成聊天软件 Webhook（`config webhook`）**：自动适配企业微信 / 飞书 / 钉钉群机器人及通用 JSON Webhook，免装新 App 秒推手机。
  - **电脑弹窗 + 自动弹出选座页（`config notify`）**：支持 Windows Toast 与 macOS 通知中心。
  - **iPhone 可选 Bark 强响铃**：App Store 免费安装 Bark 并配置链接，锁屏响铃 30 秒 + 一键直跳猫眼 App。
- **国内网络友好**：清华 PyPI 镜像安装，自动复用系统 Chrome/Edge（无需下载海外 Chromium）。
- **跨进程锁 + 看门狗守护**：Windows 自动注册 5 分钟巡检任务（掉线自启 + 每日健康汇报）；`stop` 自动注销。

---

## 手动快速上手（电脑端）

```bash
# 1. 安装依赖（国内推荐清华源）
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

# 2. 选择通知方式（任选一种或组合，Bark 完全可选）
# A) 电脑弹窗 + 自动打开选座页 + 放票事件阻塞唤醒 AI
python -m maoyan_monitor config notify --desktop --auto-open
# B) 企业微信 / 飞书 / 钉钉群机器人 Webhook（免装新 App 秒推手机）
python -m maoyan_monitor config webhook "https://你的机器人Webhook地址"
python -m maoyan_monitor test-webhook
# C) 仅 iPhone 可选：Bark 强响铃
python -m maoyan_monitor config bark "https://api.day.app/你的BarkKey" --call --level timeSensitive --sound alarm --url-mode maoyan_app
python -m maoyan_monitor test-bark

# 3. （可选，如需盯具体座位/自动锁座）登录一次猫眼
# Windows 双击 login.bat；Mac/Linux 执行 ./login.sh
python -m maoyan_monitor login

# 4. 查询城市与影院 ID
python -m maoyan_monitor cities 东莞
python -m maoyan_monitor search 华南MALL --city 东莞

# 5. 添加监控任务（默认 10:30 开场、23:00 散场、排除零点场）
python -m maoyan_monitor watch add --name "沙丘3白天IMAX" --city 东莞 --movie "沙丘3" --cinema-ids 1485 --dates 2027-01-02 --halls IMAX --seat-mode center_then_back --seat-count 2 --auto-lock --lock-group my_dune3

# 6. 演练 + 启动守护 + 0 Token 等待唤醒 + 购票后停止
python -m maoyan_monitor run --once --dry-run
python -m maoyan_monitor start
python -m maoyan_monitor wait-alert --urgent-only
python -m maoyan_monitor status
python -m maoyan_monitor stop
```

---

## 安全与隐私说明

- `.gitignore` 默认排除 `data/` 与 `logs/`，Bark Key、Webhook 地址、猫眼登录态 Cookie 与监控配置均仅保存在本机。
- 本项目仅供个人正常观影盯票提醒使用，请保持默认克制的轮询间隔。
- 严禁用于黄牛刷票、绕过验证码或任何违反平台规则的用途。
