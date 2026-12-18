# 🚂 py12306 购票助手

支持 12306 **扫码登录与无感续签**、**开售分阶段静默挂机与交错点火**、**5-RTT 极速下单**、**实时官方边缘节点优选**、**一键同步浏览器指纹**、多账号/多任务/多线程、分布式集群与多渠道通知。

---

## 核心特性

- **扫码登录 & 长效无感保活**：支持终端二维码与邮件推送二维码扫码；使用 `/otn/login/checkUser` 定期保活，网络抖动不误踢，`/otn` 短会话过期时自动通过 `uamtk` 静默续签（无需频繁重扫）。
- **开售分阶段状态机（防提前挂机被风控）**：配置 `start_time` 后，离发售较远时**零查票请求**静默挂机；`T-180s` 自动优选低延迟官方节点并刷新接口/Cookie/账号；`T-25s` 多采样精准对时；`T-3s` 预热查票与下单双连接池并进入心跳静音窗口。
- **动态 RTT 交错点火 & 爆发期回落**：按实测最小 RTT 动态计算提前量，并发交错探测避免单枪早到撞“未起售”；未起售窗口内极速重试；开售后自动进入爆发期，随后平滑回落至常规捡漏频率。
- **极速下单链路 & 秒切备选**：近期已验证会话时跳过冗余 `checkUser`、可选跳过 `getQueueCount`，将下单链路压至理论下限 **5 次串行 RTT**；排队无票后 0 延迟秒切备选车次/席别，仅对明确无票/滑块冷却，偶发“系统忙”不误关小黑屋。
- **实时官方边缘 IP 优选**：并发从本机 DNS + 阿里 DoH + 腾讯 DNSPod 获取最新官方 IP，按 Keep-Alive 温连接 RTT 锁定最快节点，完整保留 TLS SNI、证书校验与长连接复用，故障自动回退。
- **一键同步浏览器指纹**：提供零依赖脚本 `scripts/sync_browser_fingerprint.py`，自动提取真实浏览器 `USER_AGENT` 与 `BROWSER_COOKIES`（如 `uKey`、`SF_cookie_2`）并支持 `env.py` 热重载。
- **多渠道通知 & 动态热更新**：支持邮件、钉钉、Telegram、Bark、ServerChan、PushBear、语音通知；支持 `env.py` 运行期修改自动生效、Web 管理页与 Redis 分布式集群。

---

## 一、Python 环境配置

建议使用 **Python 3.9 ~ 3.12**（推荐带现代 OpenSSL 的 Python 3.10+，以获得更佳的 TLS 1.3 支持）。

### 1. 克隆仓库并创建虚拟环境

#### macOS / Linux

```bash
git clone https://github.com/6000myiwei/py12306.git
cd py12306

# 检查 Python 版本（需 >= 3.9）
python3 --version

# 创建并激活虚拟环境
python3 -m venv .venv
source .venv/bin/activate

# 升级 pip 并安装依赖
pip install --upgrade pip
pip install -r requirements.txt
```

> **macOS 提示**：macOS 自带 `/usr/bin/python3` 使用 LibreSSL 2.8.3，运行 `urllib3` 时会有 `NotOpenSSLWarning` 提示（不影响基本功能）。如需更现代的 TLS 栈，推荐通过 Homebrew 安装 Python：`brew install python@3.12`，再用 `$(brew --prefix python@3.12)/bin/python3.12 -m venv .venv` 创建虚拟环境。

#### Windows (PowerShell)

```powershell
git clone https://github.com/6000myiwei/py12306.git
cd py12306

python -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install --upgrade pip
pip install -r requirements.txt
```

### 2. 验证本地环境与离线单测（不访问 12306）

```bash
./.venv/bin/python -m unittest discover -s tests -v
```

看到 `OK` 即表示运行环境与核心抢票、对时、续签、节点优选及指纹同步逻辑均正常。

---

## 二、快速配置与使用

### 1. 生成并编辑配置文件

```bash
cp env.py.example env.py
```

打开 `env.py`，重点修改以下配置：

- **`USER_ACCOUNTS`**：配置 12306 账号，推荐使用扫码登录 `'type': 'qr'`（`password` 可留空或随便填）。
- **`QUERY_JOBS`**：配置出发站/到达站、乘车日期 `left_dates`、乘车人 `members`、目标席别 `seats`、车次筛选 `train_numbers`、优先模式 `priority_mode`（`'train'` 车次优先 / `'seat'` 席别优先）、选座偏好 `choose_seats`（如 `'1A1F'`）。
- **开售预约（推荐）**：在任务字典中设置 `'start_time': '2026-12-20 08:00:00'`，脚本将自动启用「远期静默挂机 -> 战前预热 -> 动态 RTT 交错点火 -> 爆发期 -> 常规捡漏」全流程。
- **多线程查询（多任务建议开启）**：将 `QUERY_JOB_THREAD_ENABLED = 1`，让每个任务拥有独立 Session 与独立倒计时。
- **通知配置（强烈建议至少配一种）**：配置邮件、Bark、钉钉或 Telegram，确保抢票成功或掉线需要重扫时能第一时间收到提醒。

### 2. 关键性能与防风控参数参考（`env.py`）

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `QUERY_JOB_THREAD_ENABLED` | `0` | 多任务时建议改为 `1`，独立线程与 Session 隔离 |
| `QUERY_INTERVAL` | `1` | 常规捡漏查询间隔（秒），长期捡漏建议 `1.5 ~ 3` |
| `BURST_QUERY_INTERVAL` | `{'min': 0.25, 'max': 0.5}` | 开售爆发期查询间隔（秒） |
| `BURST_DURATION_SECONDS` | `30` | 爆发期持续时长（秒），之后自动回落至 `QUERY_INTERVAL` |
| `PRE_START_WARMUP_SECONDS` | `180` | 开售前预热时间点（秒），此前零查票请求 |
| `LAUNCH_STAGGER_PROBES` | `3` | 开售瞬间并发交错探针数（`1` 为单枪，建议 `2~3`） |
| `LAUNCH_STAGGER_STEP_MS` | `80` | 并发探针交错间隔（毫秒） |
| `ORDER_SKIP_CHECK_USER_IF_RECENT` | `1` | 15s 内已确认登录态时跳过下单前 `checkUser`（省 1 RTT） |
| `ORDER_SKIP_QUEUE_COUNT` | `1` | 跳过非必须的 `getQueueCount` 直接入队（省 1 RTT；求稳可设 `0`） |
| `FAST_IP_OPTIMIZE_ENABLED` | `1` | 启用实时 DNS/DoH 官方边缘节点测速优选（请保持 `CDN_ENABLED = 0`） |
| `USER_HEARTBEAT_IDLE_INTERVAL` | `240` | 远期静默挂机保活周期（秒，防 `/otn` 15~30 分钟空闲过期） |

### 3. 一键同步浏览器指纹（推荐）

将真实浏览器的 `USER_AGENT` 和非敏感环境 Cookie（如现版 12306 的 `uKey`、`SF_cookie_2`；若存在旧版 `RAIL_DEVICEID` 也会一并同步）同步到 `env.py`，可使请求头与浏览器特征保持一致、降低风控概率。脚本会自动过滤 `tk`、`JSESSIONID` 等敏感登录态凭证。

**操作步骤（仅需浏览器登录过 1 次，约 5 秒）：**

1. **Chrome / Edge / Safari 用户**（任选以下方式之一）：
   - **方式 A（推荐，Copy as cURL）**：在已登录 `kyfw.12306.cn` 的浏览器按 `F12 -> Network` -> 随便找一条发往 `kyfw.12306.cn` 的请求 -> 右键 **Copy -> Copy as cURL**。
   - **方式 B（Console 一行命令）**：在已登录 `kyfw.12306.cn` 页面的 `F12 -> Console` 中粘贴执行：
     ```javascript
     copy(JSON.stringify({cookie: document.cookie, userAgent: navigator.userAgent}))
     ```
2. **Firefox 用户**：只要曾在 Firefox 登录过 `kyfw.12306.cn`，无需手动复制，脚本会自动只读提取本地 Firefox Cookie 库。
3. **运行一键同步脚本**：
   ```bash
   # 先预览解析结果（可选）
   ./.venv/bin/python scripts/sync_browser_fingerprint.py --dry-run

   # 一键写入 env.py（若 py12306 正在后台运行，5 秒内自动热生效）
   ./.venv/bin/python scripts/sync_browser_fingerprint.py
   ```

支持的参数：
- `-p` / `--clipboard`：仅从剪贴板解析
- `--firefox`：仅从本地 Firefox Cookie 库提取
- `--input "<文本>"` / `--file <路径>`：从参数或文件读取
- `-c <路径>`：指定配置文件路径（默认 `env.py`）
- `--dry-run`：仅预览不写入

### 4. 启动前检查与正式运行

```bash
# 1. 启动前自检（账号登录、乘车人、车站、车次配置检查）
./.venv/bin/python main.py -t

# 2. 同时测试通知渠道（邮件 / 钉钉 / Bark / Telegram / 语音）
./.venv/bin/python main.py -t -n

# 3. 正式运行
./.venv/bin/python main.py

# macOS 提前数小时挂机时，强烈建议配合 caffeinate 防止息屏休眠错过开售点：
caffeinate -i ./.venv/bin/python main.py
```

### 常用启动参数

- `-t` / `--test`：测试模式（检查账号、乘客、配置后退出）
- `-n` / `--test-notification`：配合 `-t` 测试所有已开启的通知通道
- `-c <path>` / `--config <path>`：指定自定义配置文件路径

---

## 三、降低风控与提高成功率建议

1. **优先家庭宽带 / 住宅网络**：公有云服务器 IP 段、公共 VPN 或海外代理更容易触发 12306 403 限流或在 `initDc` 强制弹滑块。
2. **避免同账号多端反复扫码顶号**：脚本挂机扫码登录后，不要再在电脑浏览器里重新扫码登录同一个 12306 账号，否则 12306 单点互踢会直接作废脚本的 `uamtk` 会话。
3. **保持 `CDN_ENABLED = 0` + `FAST_IP_OPTIMIZE_ENABLED = 1`**：旧版 `data/cdn.txt` 包含大量历史失效 IP，且随机切换 IP 会破坏 Keep-Alive；新版的实时 DNS/DoH 节点优选会自动锁定低延迟官方 IP 并复用长连接。
4. **提前配置 `start_time`**：避免发售前几小时持续空刷余票接口；提前挂机时脚本会静默休眠，仅以 4 分钟一次的 `checkUser` 维持登录态并在需要时通过 `uamtk` 无感续签。
5. **热门线路配合官方候补**：如果遇到 1~2 秒售罄的超热门车次或触发人工滑块验证，建议同时在 12306 官方 App 提交候补购票，由脚本负责拼首发与守候 `T+30min` 未支付回流票及后续退票。

---

## 四、Web 管理页面与分布式集群

### Web 管理页面

在 `env.py` 中将 `WEB_ENABLE = 1` 并设置 `WEB_USER` 和 `WEB_PORT`（默认 `8008`），启动后访问 `http://127.0.0.1:8008` 即可查看账号状态、任务与日志。

### 分布式集群

集群模式依赖 Redis，支持单主多从、主节点故障自动切换与配置同步：
1. 在 `env.py` 中开启 `CLUSTER_ENABLED = 1` 并配置 Redis 连接信息；
2. 子节点可参考 `env.slave.py.example` 复制为 `env.slave.py`，通过 `./.venv/bin/python main.py -c env.slave.py` 启动。

---

## 五、Docker 使用

```bash
# 1. 准备配置文件
cp env.docker.py.example env.py

# 2. 使用 docker-compose 启动
cp docker-compose.yml.example docker-compose.yml
docker-compose up -d
```

---

## Thanks

- 感谢 [pjialin/py12306](https://github.com/pjialin/py12306) 原项目及所有贡献者
- 感谢 [testerSunshine/12306](https://github.com/testerSunshine/12306) 的早期协议参考

## License

[Apache License 2.0](LICENSE)
