# Lark 表格域名 被墙 / 污染 检测服务

Lark 应用机器人读取表格里的域名 → 调用 [boce.com](https://www.boce.com/api.html) **被墙检测** 和 **污染检测** →
结果回写到每行对应的结果列 → 在 Lark 群里按工作表分组通知被墙 / 被污染的域名（没有则显示“空”）。

默认配置对应现有表格：

| 工作表 | 域名列 | 结果回写列 | 通知时带出的列（有内容才显示） |
|---|---|---|---|
| `20261115购买` | A | G | B（原cdn） |
| `20261122购买` | A | H | D、E、F、G |
| `VTY` | A | B | 无（单独检测周期：每天 08:00 / 14:00 / 20:00） |

工作表、列、**每个工作表的检测时间/周期**、通知群、MySQL、周报、邮件都在 `config.yaml` 里改，不需要改代码。
`config.example.yaml` 里每一项都有中文说明。

此外：

- 每轮检测结果按工作表留存到 MySQL（本服务专用库，每个工作表一张表）；
- 每周按配置的时间生成 **每周检测报告 PDF**（以天为单位统计），通过邮件发送。

## 文件

| 文件 | 说明 |
|---|---|
| `main.py` | 主程序：定时调度、读表、检测、回写、通知 |
| `boce.py` | boce 接口封装（节流、分批、不重复扣费的重试策略） |
| `lark_api.py` | Lark 接口：读写表格、群消息、自定义机器人 webhook |
| `domains.py` | 单元格域名归一化（去掉 http://、路径、端口，中文域名转 punycode） |
| `storage.py` | MySQL 留存：建库建表、写入每轮结果、周报查询、过期清理 |
| `report.py` | 周报：按天统计 + 生成 PDF（表格、柱状图、异常域名明细） |
| `mailer.py` | SMTP 发送周报邮件 |
| `config.example.yaml` | 配置模板，复制为 `config.yaml` 使用 |
| `deploy/wall-inspection.service` | systemd 服务 |
| `deploy/install.sh` | Ubuntu 一键安装脚本 |
| `tests/` | 离线单元测试 |

## 通知效果

```
被墙/污染检测结果 2026-12-07 15:39

【20261115购买】异常 6 个
▌被墙+被污染  6 个｜原cdn: 国际-TOFFS
    corvexan.com
    melvixon.com
    mezquaro.com
    myravexino.com
    tavolrix.com
    xolvario.com

【20261122购买】异常 2 个
▌被墙+被污染  1 个
    vvtyx8n0.vip｜202611022: 国际-TOFFS
▌仅被污染  1 个
    vvtykmr2.vip｜202611022: 国际-TOFFS

本轮检测域名 8 个，异常 8 个。
```

- 每个工作表内按状态分组，顺序为：被墙+被污染 → 疑似被墙+被污染 → 仅被墙 → 仅疑似被墙 → 仅被污染；组内按域名字母排序，组名后标出数量。
- 通知列（原cdn、D/E/F/G 等）：同一组里所有域名都相同时只在组标题后显示一次，否则跟在每个域名后面，用 `｜` 分隔，不再单独占一行。列名取该列第 1 行表头，空单元格不显示。
- 工作表没有异常时显示 `【工作表名】空`（文字可在 `notify.empty_text` 改）。
- 本轮没拿到结果的域名（超时、平台错误）单独列为“未取得结果（下轮再测）”，可用 `notify.notify_failed: false` 关闭。

回写到结果列的内容（`result_template` 可改）：

```
被墙:正常 | 污染:被污染 | 2026-12-07 09:00
```

## 已判定异常的域名不再重复检测

默认开启（`skip_known_bad.enabled: true`）。每轮读表时会同时读结果列，如果某行结果里已经是
**被墙 / 疑似被墙 / 被污染** 中的任意一种（例如 `被墙:被墙 | 污染:正常`、`被墙:正常 | 污染:被污染`），
这一行本轮就不再调用 boce，结果列保持原样，通知里只显示“另有 N 个之前已判定被墙/被污染的域名，本轮未检测”
（`notify.notify_skipped: true` 可改为逐个列出）。

- 上次结果是“正常”或“检测超时”等没拿到结论的，下一轮照常检测。
- 想让某个域名重新检测：清空它的结果单元格即可。
- 改了 `result_template` 的写法时，要同步修改 `skip_known_bad.keywords`。
- `--dry-run` 会在每行后面标出“上次已异常，不检测”。

## 关于 boce 接口与扣费保护

| 检测 | 接口 | 返回值 |
|---|---|---|
| 被墙检测 | `GET https://api.boce.com/v3/task/create/wall?key=KEY&host=a.com,b.com` | 0 正常 / 1 被墙 / 2 疑似被墙 / 3 暂无资源请重试 / 4 域名格式错误 |
| 污染检测 | `GET https://api.boce.com/v3/task/create/pollute?key=KEY&host=a.com,b.com` | -1 未注册 / 0 正常 / 1 被污染 |
| 波点查询 | `GET https://api.boce.com/v3/balance?key=KEY` | 余额、剩余波点 |

文档：[被墙(拦截)检测](https://www.boce.com/document/api/146/136)、[污染检测](https://www.boce.com/document/api/144/134)、[波点查询](https://www.boce.com/document/api/154/155)、[公共错误码](https://www.boce.com/document/api/70/73)。
官网价格均为 10 波点 / 域名 / 次。

这两个接口是**同步接口**：一次请求直接返回每个域名的结果，没有 task_id，不存在“轮询结果”。
因此程序这样防止“请求太快没返回、额度被吃掉”：

1. **串行 + 间隔**：所有请求一个接一个发，上一次请求拿到返回值后等 `boce.min_interval_seconds`（默认 1 秒，可设 0）再发下一次。
2. **分批**：每次最多 `boce.batch_size`（默认 10，上限 20）个域名。
3. **超时不重发**：超时或断网时请求可能已被受理并扣费，默认不重发，直接记为“检测超时”，下一轮再测（`retry_on_network_error` 可改）。
4. **只重试拿不到结果的域名**：被墙检测返回状态 3（暂无资源）的域名，等 `no_resource_retry_delay` 秒后单独重试，最多 `no_resource_retries` 次；
   平台有返回但缺某些域名结果的，等 `no_result_retry_delay` 秒后单独重试，最多 `no_result_retries` 次。拿到结果的域名不会等待也不会重发。
5. **立即停止**：返回“鉴权失败”或“波点不足”时立刻停止本轮，发异常通知。
6. **余额预检**：每轮开始先查波点，不够本轮预计消耗（域名数 × 检测项数 × 10）就不检测并通知。
7. **数量上限**：去重后域名超过 `max_domains_per_run`（默认 1000）拒绝检测，防止表格误粘贴。
8. **去重 + 单实例**：两个工作表里重复的域名只测一次；用锁文件保证定时任务和手动执行不会同时跑。

> 如果仍出现大量“检测超时 / 无返回结果”，把 `batch_size` 调小（如 5）、`min_interval_seconds` 调大（如 30），`timeout_seconds` 调大。

## 一、Lark 开发者后台

1. https://open.larksuite.com/app （飞书为 https://open.feishu.cn/app ）→ 创建**企业自建应用**，记下 `App ID`、`App Secret`。
2. **添加应用能力 → 机器人**。
3. **权限管理** 开通（名称以后台显示为准）：

   | 权限 | 用途 |
   |---|---|
   | `sheets:spreadsheet` 查看、评论、编辑和管理电子表格 | 读取域名、回写检测结果（**必需**） |
   | `im:message:send_as_bot` 以应用的身份发消息 | 用 `notify.chat_id` 方式发群通知时需要 |
   | `im:chat:readonly` 获取群组信息 | `--list-chats` 查 chat_id 时需要 |

4. **版本管理与发布** → 创建版本并发布（改权限后需要重新发布）。
5. 表格 → 右上角 `…` → **添加文档应用** → 选择本应用并给“可编辑”权限（你已完成）。

## 二、配置

```bash
cp config.example.yaml config.yaml
```

必填项：

- `boce.key`：BOCE_KEY。也可以不写在文件里，改用环境变量 `BOCE_KEY`（优先级更高）。
- `lark.app_id` / `lark.app_secret`；使用飞书时把 `lark.base_url` 改成 `https://open.feishu.cn`。
- `spreadsheet.token`：表格链接 `https://xxx.larksuite.com/sheets/<token>` 中 `/sheets/` 后面那段。
  如果表格在知识库里（链接是 `/wiki/...`），需要用表格本身的 token：在表格右上角“…→复制链接”或用 wiki 接口查询 obj_token。
- 通知（二选一或都填）：
  - `notify.webhook_url`（+ `webhook_secret`）：群设置 → 群机器人 → 添加**自定义机器人** 得到的地址；
  - `notify.chat_id`：由应用机器人直接发到群，机器人要先拉进群，运行 `python main.py --list-chats` 查 `oc_` 开头的 ID。
- 异常通知群（可选）`notify.error`：程序出错时单独发到这个群，填法同上（`webhook_url` / `webhook_secret` / `chat_id`）。
  **结果通知群只发检测结果，测试消息和异常都不会发到结果群**；不配置异常群时，异常只写日志。
  `--test-notify` 只往异常群发测试消息；需要验证结果群时用 `--test-result-notify`。
- 只要异常通知、不要结果通知：`notify.send_results: false`（结果只写日志和表格，出错照样发异常群）。

| 命令参数 | 结果通知 | 异常通知 |
|---|---|---|
| （默认） | 发 | 发 |
| `--no-notify` | 不发 | 发 |
| `--silent` | 不发 | 不发 |
| `--dry-run` | 不发 | 不发 |

  ```yaml
  notify:
    error:
      webhook_url: "https://open.larksuite.com/open-apis/bot/v2/hook/yyyyyyyy"
      webhook_secret: ""
      chat_id: ""
      title: "⚠️ 被墙/污染检测异常"
  ```

检测时间 / 频率：

```yaml
schedule:
  timezone: "Asia/Shanghai"
  times: ["09:00", "21:00"]      # 每天 9 点、21 点各检测一次
  weekdays: [1, 2, 3, 4, 5, 6, 7]
  interval_minutes: 0            # 改成 180 则每 3 小时检测一次（忽略 times）
  run_on_start: false
```

新增工作表：在 `spreadsheet.sheets` 里再加一项 `name / domain_column / result_column / notify_columns` 即可。

### 每个工作表单独的检测时间 / 周期

工作表里写 `schedule`，只写要改的项，没写的沿用全局 `schedule`；不写 `schedule` 就完全按全局：

```yaml
spreadsheet:
  sheets:
    - name: "VTY"
      domain_column: "A"
      result_column: "B"
      notify_columns: []
      schedule:
        times: ["08:00", "14:00", "20:00"]   # 或 interval_minutes: 240（每 4 小时）
```

- 同一时刻到点的多个工作表合并为一轮：一起查余额，重复域名只测一次，发一条通知（只包含这几个工作表）。
- `enabled: false` 可暂停某个工作表；`python main.py --show-schedule` 查看每个工作表下次检测时间。
- 手动只测某个工作表：`python main.py --once --sheet VTY`（`--dry-run --sheet VTY` 先看读到的域名）。

### 每个工作表发到不同的群

在工作表里写 `notify`，这个工作表的结果就只发到这个群；没写的工作表发全局 `notify` 的结果群。
多个工作表填同一个群地址时合并成一条消息。

```yaml
spreadsheet:
  sheets:
    - name: "VTY"
      domain_column: "A"
      result_column: "B"
      notify:
        webhook_url: "https://open.larksuite.com/open-apis/bot/v2/hook/vty-group"
        webhook_secret: ""
        chat_id: ""                   # 或者填 oc_ 开头的群 ID，由应用机器人发
        title: "VTY 被墙/污染检测结果"  # 可选
```

一个工作表要发到多个群时，`webhook_url`（和 `chat_id`）写成列表，每个群收到同样的消息；某个群发送失败不影响其它群，失败的会发异常通知：

```yaml
      notify:
        webhook_url:
          - "https://open.larksuite.com/open-apis/bot/v2/hook/group-a"
          - "https://open.larksuite.com/open-apis/bot/v2/hook/group-b"
          - {url: "https://open.larksuite.com/open-apis/bot/v2/hook/group-c", secret: "C群的签名密钥"}
        webhook_secret: ""            # 对上面字符串写法的地址生效
        chat_id: ["oc_xxx", "oc_yyy"] # 也可以是列表
```

全局 `notify` 和异常群 `notify.error` 也支持同样的列表写法。

`--test-result-notify` 会给每个结果群各发一条测试消息（写明本群接收哪些工作表），`--show-schedule` 会列出每个群对应的工作表。

### 检测时间和通知发送时间分开

```yaml
schedule:
  times: ["04:00"]        # 凌晨 4 点检测（各工作表也可单独配置）
notify:
  send_times: ["10:00"]   # 结果先暂存，10:00 统一发到结果群；[] = 检测完立即发
```

暂存在 `pending_notify.json`，服务重启不丢；到点时检测还没跑完的，跑完立刻补发。异常通知始终立即发送。
`--show-schedule` 会显示下次发送时间和待发条数，`--send-pending` 立即发出暂存的通知。

### 发送失败与补发

- 同一个群两条消息之间至少隔 `notify.send_interval_seconds`（默认 5）秒，不同的群互不等待。
- 遇到 Lark 限流（11232）、Lark 内部错误（19006）或网络错误，按 `notify.send_retry_delays`（默认 5、15、30 秒）自动重试；地址或签名错误不重试。
- 重试后仍失败：这条通知留在 `pending_notify.json`，**不会挡住后面的通知和其它群**；每 `notify.retry_pending_minutes`（默认 10）分钟补发一次，只补没收到的群。
- 超过 `notify.pending_expire_hours`（默认 48）小时仍未发出就放弃。第一次失败和放弃时各发一次异常通知。
- `--show-schedule` 会列出待补发的通知和上次错误。旧版本留下的暂存通知升级后也会自动补发。
- 注意：如果 Lark 报错但消息其实已经送达，重试会让群里多收到一条。

### MySQL 数据留存

```yaml
database:
  enabled: true
  host: "127.0.0.1"
  port: 3306
  user: "root"
  password: "你的密码"
  database: "wall_inspection"   # 本服务专用库，不存在时自动创建
  retention_days: 60            # 只保留最近 60 天（约两个月）的数据
```

程序只在 `database.database` 这个库里操作（`CREATE DATABASE IF NOT EXISTS`、建表、插入、删除过期行），
不会 DROP 任何库或表，也不会访问服务器上的其它库。首次可运行 `python main.py --init-db` 建库建表并显示表名。

| 表 | 内容 |
|---|---|
| 每个工作表一张，如 `sheet_vty`、`sheet_20261115_xxxxxx` | 每个域名每次检测一行：检测时间/日期、行号、域名、单元格原文、被墙状态码+文字、污染状态码+文字、`is_walled` / `is_suspected` / `is_polluted` / `is_abnormal` / `is_failed`、`source`（checked=实测，carried=之前已异常未复测、沿用表格结果）、回写文字、通知列内容、批次 ID |
| `sheet_tables` | 工作表名 ↔ 表名 对照 |
| `check_runs` | 每轮检测：开始/结束时间、工作表、域名数、boce 请求数、预计波点、成功/失败及原因 |
| `weekly_reports` | 每次周报：统计区间、PDF 路径、收件人、发送结果 |

数据默认只保留 60 天：每天第一次检测写库后，自动删除更早的检测明细、检测批次和周报记录（只删本库这几张表的过期行）。

表名默认由工作表名生成（含中文时加 6 位哈希），并和 Lark 工作表 ID 绑定（`sheet_bindings` 表）：

- **Lark 里改名**：按 ID 照常检测、回写；数据表自动 RENAME 成新名字对应的表名，历史数据跟着走；异常群提醒一次。`config.yaml` 的 name 改不改都行。
- **升级前已经改过名的工作表**（旧版本没记录 ID）：第一次写库时，用当前域名和库里“Lark 中已找不到名字的旧表”比对，重合度 ≥50% 且唯一时接过来；如果旧版本已按新名字建了表，就把旧表数据合并进去（按检测时间+行号+域名去重），旧表改名为 `*_merged` 备份，不删除。认不准时不合并，新建表并提醒。
- **Lark 里新增、未配置的工作表**：只提醒一次，不自动检测。
- **Lark 里删除的工作表**：跳过并提醒一次，其它工作表照常检测，历史数据保留。
- 想固定用某张表，在工作表里写 `db_table: "xxx"`（写了就不会自动改名）。
- 服务启动时就会按 Lark 当前的工作表把数据表对应好（改名、认领/合并旧表、新建空表），只读 Lark、不扣波点；Lark 或 MySQL 暂时不可用不影响启动，检测写库时再补做。
- 手动执行同样的对应并打印结果：`python main.py --init-db`（也可写 `--sync-tables`）。
- `python main.py --list-sheets` 列出表格里所有工作表的名称、ID、对应的配置和数据表（不扣波点）。
数据库出错不会影响检测、回写表格和群通知，只发异常通知。

### 每周检测报告（PDF + 邮件）

```yaml
report:
  enabled: true
  weekday: 1        # 周一
  time: "09:00"
  days: 7           # 统计生成当天之前的 7 天，即上周一 ~ 周日
```

报告内容：

1. 总览：每个工作表本周检测域名数、检测次数、被墙/疑似被墙、被污染、异常域名、本周新增异常；
2. 每个工作表一页：**每天**检测域名数、检测次数、被墙、疑似被墙、被污染、墙+污染、异常域名、异常率、未取得结果；
   每日异常柱状图；异常域名明细（最新状态、本周首次发现日期、最近检测时间、是否本周新增、通知列内容）。

统计口径：同一域名一天内多次检测取当天最后一次拿到结果的；之前已判定异常、本轮未复测的域名沿用上次结果计入当天，
所以“12-14 VTY 被墙 N 个”是当天真实的异常总数。

邮件在 `mail` 段配置（`SMTP_HOST`、`SMTP_PORT`、`SMTP_SECURITY`、`SMTP_USERNAME`、`SMTP_AUTH_CODE`、
`MAIL_RECIPIENTS`、`MAIL_CC`、`MAIL_SUBJECT`、`MAIL_SENDER_NAME`），PDF 作为附件，正文按工作表列出汇总和本周被墙、被污染的域名（每天的明细在 PDF 里）。
PDF 同时保存在 `report.output_dir`（默认 `reports/`）。

```bash
$PY --test-mail                              # 发一封测试邮件
$PY --report --no-mail                       # 立即生成上一周期的 PDF，不发邮件
$PY --report --report-start 2026-12-14       # 生成 12-14 ~ 12-20 的周报并发邮件
```

## 三、部署到 Ubuntu（systemd）

适用 Ubuntu 20.04 / 22.04 / 24.04，安装到 `/opt/wall_inspection_services`，以系统用户 `wallcheck` 运行。

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/userreksai/Wall_Inspection_Services.git
cd Wall_Inspection_Services
sudo bash deploy/install.sh          # 安装依赖、创建用户、venv、注册 systemd 服务
sudo nano /opt/wall_inspection_services/config.yaml   # 填写配置
```

上线前按顺序验证（都以服务用户执行）：

```bash
cd /opt/wall_inspection_services
PY="sudo -u wallcheck ./venv/bin/python main.py"

$PY --dry-run        # 只读表格：列出每个工作表读到的域名、通知列内容、预计消耗波点。不花钱
$PY --balance        # 校验 BOCE_KEY，查看剩余波点
$PY --test-notify    # 异常通知群应收到一条测试消息（不会发到结果群）
$PY --init-db        # 连接 MySQL，创建本服务的库和表
$PY --show-schedule  # 查看每个工作表、周报的下次运行时间
$PY --once           # 真实检测一轮：调用 boce、回写表格、写 MySQL、发通知（会消耗波点）
```

启动服务：

```bash
sudo systemctl restart wall-inspection
sudo systemctl status wall-inspection
sudo journalctl -u wall-inspection -f          # 实时日志
tail -f /opt/wall_inspection_services/wall_inspection.log
```

常用命令：

| 操作 | 命令 |
|---|---|
| 修改配置后生效 | `sudo systemctl restart wall-inspection` |
| 停止 / 开机不启动 | `sudo systemctl stop wall-inspection` / `sudo systemctl disable wall-inspection` |
| 手动立即检测一轮 | `cd /opt/wall_inspection_services && sudo -u wallcheck ./venv/bin/python main.py --once` |
| 更新代码 | 在仓库目录 `git pull && sudo bash deploy/install.sh && sudo systemctl restart wall-inspection`（不会覆盖 config.yaml） |

> 服务常驻运行，按 `schedule` 定时检测。手动 `--once` 与定时任务同时触发时，后启动的会因为锁文件直接跳过，不会重复扣费。

## 四、规则说明

- 从第 `header_rows + 1` 行（默认第 2 行）开始读，域名列为空的行跳过；不是合法域名的单元格（如“备注”、IP）跳过且不回写。
- 单元格里的 `https://www.abc.com/path` 会按 `www.abc.com` 检测；通知里显示单元格原文。
- 只写结果列中**有域名的那几行**，每个单元格单独写入，不会影响其它列和其它行。
- 读表、检测、回写任何一步出错，都会发一条异常通知（有 `notify.error` 时发到异常群），内容包括时间、主机、出错阶段和错误信息，并写日志，下一个检测时间照常运行。
  会触发异常通知的情况：BOCE_KEY 错误、波点不足、IP 未加白名单等 boce 平台错误，Lark token / 读表 / 回写失败，工作表找不到，域名数超过上限，同时有另一个检测在运行，以及其它程序错误。
  单个域名超时等“没拿到结果”不算异常，仍列在结果通知的“未取得结果”里。

## 测试

```bash
python -m unittest discover -s tests
```

测试全部离线（模拟 boce 与 Lark），不会产生费用。MySQL 集成测试默认跳过，有测试用账号时：

```bash
WALL_TEST_MYSQL="user:password@127.0.0.1:3306" python -m unittest discover -s tests
```

它只会创建并在结束时删除 `wall_inspection_unittest` 这个测试库。
