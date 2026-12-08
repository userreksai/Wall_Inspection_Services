# Lark 表格域名 被墙 / 污染 检测服务

Lark 应用机器人读取表格里的域名 → 调用 [boce.com](https://www.boce.com/api.html) **被墙检测** 和 **污染检测** →
结果回写到每行对应的结果列 → 在 Lark 群里按工作表分组通知被墙 / 被污染的域名（没有则显示“空”）。

默认配置对应现有表格：

| 工作表 | 域名列 | 结果回写列 | 通知时带出的列（有内容才显示） |
|---|---|---|---|
| `20261115购买` | A | G | B（原cdn） |
| `20261122购买` | A | H | D、E、F、G |

工作表、列、检测时间、频率、通知群都在 `config.yaml` 里改，不需要改代码。

## 文件

| 文件 | 说明 |
|---|---|
| `main.py` | 主程序：定时调度、读表、检测、回写、通知 |
| `boce.py` | boce 接口封装（节流、分批、不重复扣费的重试策略） |
| `lark_api.py` | Lark 接口：读写表格、群消息、自定义机器人 webhook |
| `domains.py` | 单元格域名归一化（去掉 http://、路径、端口，中文域名转 punycode） |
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

1. **串行 + 间隔**：所有请求一个接一个发，上一次请求结束后至少等 `boce.min_interval_seconds`（默认 15 秒）再发下一次。
2. **分批**：每次最多 `boce.batch_size`（默认 10，上限 20）个域名。
3. **超时不重发**：超时或断网时请求可能已被受理并扣费，默认不重发，直接记为“检测超时”，下一轮再测（`retry_on_network_error` 可改）。
4. **只重试“暂无资源”**：被墙检测返回状态 3 的域名，等 `no_resource_retry_delay` 秒后只单独重试这些，最多 `no_resource_retries` 次。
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
  不配置时，`fallback_to_main: true`（默认）会把异常发到结果通知群，与旧版一致。`--test-notify` 会同时测试两个群，`--test-error-notify` 只测试异常群。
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
      fallback_to_main: true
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
$PY --test-notify    # 群里应收到一条测试通知
$PY --once           # 真实检测一轮：调用 boce、回写表格、发通知（会消耗波点）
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

测试全部离线（模拟 boce 与 Lark），不会产生费用。
