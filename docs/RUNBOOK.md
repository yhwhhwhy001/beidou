# 运行手册（demo）

## 日常命令

2026-11-17 起，Demo 与 paper launcher 启动进程级 `caffeinate -i -w PID`，断言随交易进程退出。
七天观察要求宿主持续在线。macOS 合盖休眠会暂停进程，运行安排采用开盖接电或常开主机。
唤醒后常规交易会重新核对执行窗口及行情归属，跨周期执行会留下漏周期记录。
`live status --check` 同时检查最近计划周期覆盖、同标识多订单、行情归属和最后成功时间。
同一 K 线的实际恢复重试单独展示。无订单的幂等重启记录不计入周期成功率和计划覆盖。
运行 profile 的 `venue.trust_env` 与 `market_data.trust_env` 控制 Binance 客户端的环境和系统 HTTP
代理发现。当前显式设为 `false`，请求采用直接 HTTP 连接，系统 VPN/TUN 路由仍生效。

### 网络故障分层取证

`beidou live network --check` 对当前profile官方host执行独立、只读的DNS/TCP/TLS探测。总预算默认10秒，
DNS超时可以返回，TCP逐地址使用剩余预算，TLS沿原host进行SNI与证书验证。该时点的独立探测与发生故障时
的应用请求各自保留时间戳。该命令的direct_socket_probe使用直连socket，结果同时展示profile的HTTP代理
设置。公共HTTP可达性由同profile的时钟/verify查询另行核验。

交易循环的network字段及beidou.network日志逐尝试记录host、固定endpoint、HTTP状态、异常类别、传输阶段、
重试/Retry-After和退避时长。httpcore的connect_tcp包含DNS，运行字段标为dns_tcp；复用连接或缺少trace
显示reused_or_unobserved。attempt到首个trace的时长是前置等待上界，PoolTimeout单独标为pool_wait。
wall与monotonic差仅提供暂停/时钟异常线索，宿主休眠归因继续核对pmset日志。原始trace内容及签名参数
属于脱敏边界，证据字段只保存受限类别与数值。单周期最多内嵌1024次尝试，完整尝试按INFO写入现有进程日志。

每次逻辑HTTP调用分配随机request_id，其重试共享该标识，以区分同周期同endpoint的并发请求。
退避被取消时保留进入退避的原始失败类别，并单列completion_error_class及cancelled结果。

主路径使用profile配置的官方venue host及trust_env=false。备选为同一官方host通过系统HTTP代理发现的
人工诊断路径，本机已观测127.0.0.1:1082；其节点和TUN出口可能与主路径共享。主备HTTP可达性应分别实测，
不能从应用层选路推导独立ISP。备选路径的启用须按现有安全窗口、构造测试、配置证据和授权执行。周期内
UNKNOWN沿原host及clientOrderId查询恢复，主备路径设计保留该结果语义。主网/测试网/Demo的host边界继续
由WriteGuard执行，数据和签名请求不会因本节而获得跨环境路由权限。
客户端 API 省略该字段时默认为 `true`。同步 paper 引导与状态时钟检查使用同一项设置。


| 目的 | 命令 |
| --- | --- |
| 拉取/刷新研究数据并选 universe | `beidou data sync` |
| 修补研究归档里的缺口（9.4）。默认干跑：列出每个缺口要取的日归档文件、REST 调用数和估计字节数，不联网、不写盘。`--apply` 才下载和合并，源头也没有的记进 `confirmed_gaps.json`（confirmed gap）。不要和每日 01:20 的数据任务同时跑，两者改写同一批 parquet | `beidou data repair [--symbols A,B] [--apply]` |
| 手动刷新实盘交易池（30 日成交量 + 滞回） | `beidou data pool refresh`（实盘循环每个 UTC 日也会自动做一次） |
| 重建时点成员表（研究用，先同步 878 个候选的日线；出日表：2026-09-04 起研究口径逐日重选，2026-09-23 起 `--refresh` 默认就是 `D`，传 `MS` 出的是月表）。**重建会挡住 armed 启动**，先读下面「成员表落后告警」 | `beidou data pool history --refresh D [--sync-members]` |
| 时点成员表落后几天（每小时巡检带 `--check` 跑它） | `beidou data pool lag [--check]` |
| 单策略回测 / 验证 | `beidou research backtest --strategy tsmom`；`beidou research validate --strategy tsmom --universe pit --prior-trials N`（`--min-tenure K` 只交易已入池 ≥K 次的老牌币） |
| exit overlay / 回撤节流证据 | `beidou research overlay --universe pit` |
| 信号 vs 构建归因（D-024，不计 ledger） | `beidou research decompose --strategy tsmom --universe pit --from 2021-01-01` |
| 独立小书证据（主书 + fraction × 小书，D-018） | `beidou research book --main tsmom --sleeve flow --sleeve-params '{"long_side": false}' --universe pit --robustness static --prior-trials N` |
| 探针书状态（D-019） | `beidou live status`（心跳 `probes`）、日报 `Probe books` 段；自动停书后 `state.json.stopped_books` 有记录；手动停书：registry 里该策略 `enabled: false` 后重启 |
| 启动实盘（launchd 已托管） | `launchctl load -w ~/Library/LaunchAgents/com.beidou.live.plist`；手动：`deploy/run_live.sh` |
| 状态 / 健康检查 | `beidou live status --check` |
| 核对实盘输出可复现（M-011） | `beidou live verify --check`（用公共数据 + `state.json` 离线重算上一周期的 contributions；差异必须为 0） |
| 检查唤醒时刻与 bar 边界的对齐 | `beidou live status --check`（对齐误差 > 60s 非零退出；整数个 bar 的偏移不算问题，D-025） |
| 因子挖掘（每轮记 514 行 ledger，先看 R1 预算） | `beidou research mine --strategy tsmom --universe pit --baseline tsmom`；只测量不计费：`--measure` |
| 定时刷新研究数据（每日 01:20，klines + 资金费率 + **现货** + **metrics 归档** + 池刷新，最后跑归档专属测试） | `cp deploy/com.beidou.data.plist ~/Library/LaunchAgents/ && launchctl load -w ~/Library/LaunchAgents/com.beidou.data.plist` |
| 定时跑上面两项（每小时 :10） | `cp deploy/com.beidou.check.plist ~/Library/LaunchAgents/ && launchctl load -w ~/Library/LaunchAgents/com.beidou.check.plist` |
| 一键平仓 | `beidou live flatten --yes` |
| 停止加仓（可逆） | `beidou live kill-switch --engage` / `--release` |
| 日报 / 周报 | `beidou report daily`；`beidou report weekly`（含 90% alpha 投入占比 `effort_share`） |

2026-09-16 补：上表此前漏掉整个 `governance` 组、三个 launchd 任务、`live soak`、`research mine`
与 `report weekly`。漏的不是边角——`governance` 是晋级线本身，而漏掉的三个任务里有两个正在这台
机器上跑。下面两节补上。

## 治理（`beidou governance`，19 个子命令）

自主开关是**每个工作副本**的运行期状态，不入库：`governance/ENABLED` 存在时这个 checkout 才允许
写 registry。没有它，`apply` 只会预演。

| 目的 | 命令 |
| --- | --- |
| 下一步该做什么（读证据 + 状态，只决定不执行） | `beidou governance next` |
| 把记录里已经发生的事折进状态 | `beidou governance advance` |
| 记一条操作者退役的裁定（D-048），再由 `advance --commit` 折进状态 | `beidou governance retire <策略> --ruling … --at …` |
| 晋级计划 / family gate 读数 | `beidou governance plan`；`beidou governance gate` |
| 事务化写 registry（需要 `governance/ENABLED`） | `beidou governance apply` |
| 部署健康金丝雀（读 shadow soak，不判 alpha） | `beidou governance canary` |
| 规则重放：每份报告都要能被解释（AC-G0 未归因项必须为 0） | `beidou governance replay` |
| 状态 / 在位时长 / 事务链 / 机器判定 / 人工复核 | `beidou governance status\|tenure\|transactions\|verdicts\|review` |
| 进程持有的 registry 与磁盘上的是否分岔 | `beidou governance divergence` |
| 重开条件 / 批次窗口（reopen 的 G11 一条读 `--state-dir` 下的 `cycles.jsonl`，读不到时报 UNREADABLE） | `beidou governance reopen`；`beidou governance window` |
| 60 天内会翻转的日期开关（只读，不动任何开关） | `beidou governance calendar` |
| 自主开关：建或删本 checkout 的 `governance/ENABLED` | `beidou governance enable`；`beidou governance disable` |

### startup gate 在写入时问（2026-09-27 起）

- `plan` 与 `apply` 写入前问 armed `live run` 的 startup gate，两半都问：evidence，以及 dataset 检查的 blocking
  那一半。advisory 不拒绝。此前只问 evidence 那一半。
- dataset 那一半读 `--data-root`，默认 `.beidou/data`，相对当前目录，与 `live run` 相同。所以要在主 checkout 里跑。
  在没有数据的 worktree 里跑，它会报 `membership: present then, absent now` 并拒绝。
- membership 重建之后，证据在新表上重出之前，`apply` 会回滚。bridge 过期后 armed 重启会在同一处被拒，这里只是提前说。
- canary 不再有 `startup_gate`，`--gate-refusals` 也删了。shadow 是 dry run，从不拒绝，这一项从来没有来源。
  想在 soak 开始时就知道候选过不过 startup gate，跑一次 `beidou governance plan --proposed <候选>`。

### L4 只为 soak 跑过的那份 registry 作保（2026-09-27 起）

- `plan` 与 `apply` 的 L4 多一项 `registry_soaked`。被评那一轮每个已决周期的 `registry` 摘要要只有一个，
  而且等于提议那份的摘要。摘要是 `engine.registry_digest`：策略、参数、权重、books、钉住的 universe，
  不含 evidence 指针和注释。
- 所以换了候选就要重新 soak：用下面「另外两个 launchd 任务」一节那条命令移走记录，launcher 从空记录起新的一轮。
  只改注释或 evidence 指针，摘要不变，不用重新 soak。
- 不一致时，`plan` 的 `canary:` 行写出两边的摘要。`governance canary` 不核这一项：它手里没有提议。
- 全部停用的提议建不出模型，也就没有摘要。它不晋级，L4 不会被问到，照常走到 startup gate。

## 另外两个 launchd 任务

| 任务 | 干什么 | 装载 |
| --- | --- | --- |
| `com.beidou.shadow` | L4 金丝雀 soak：拿 `config/alpha_registry.candidate.yaml` 在 armed 循环旁边跑 168 个 dry-run 周期，写 `.beidou/live-shadow-dry-run`，不碰账户、不重排 universe。一轮跑满就停，不论其中失败几个。停靠的是 `run_shadow.sh` 启动前问记录，不是 `KeepAlive`，见下文「shadow soak 怎么停」。读数：`beidou governance canary`，只评最近一轮 | `cp deploy/com.beidou.shadow.plist ~/Library/LaunchAgents/ && launchctl load -w ~/Library/LaunchAgents/com.beidou.shadow.plist` |
| `com.beidou.paper-l3` | §5 L3 的七天累积器：`--paper` 在 mainnet 价位上撮合，`--state-dir .beidou/paper-l3`，无凭据、结构上不可能变成交易进程。读数：`beidou live soak --check`（**报告而不闸**：前六天按构造必然为假，接进 `failed` 等于每小时误报一周） | `cp deploy/com.beidou.paper-l3.plist ~/Library/LaunchAgents/ && launchctl load -w ~/Library/LaunchAgents/com.beidou.paper-l3.plist` |

### L3 修复后的独立观察轮

2026-11-09 操作者授权在完整历史之外登记修复后的七天观察轮。`live soak` 默认仍评整份记录。
在所读 `--state-dir` 中存在 `observation.json` 时，先输出全历史结果，再输出观察轮结果，
`--check` 使用后者。每小时巡检使用同一入口，无需另起纸面交易进程。

登记文件包含 `since`（修复后首个完整周期的带时区 `at`）、`interval_seconds`、`registry` 和完整
`construction` 摘要。只能在该完整周期实际出现后登记。它保留全部 `cycles.jsonl`，记录不足七天仍失败。
观察轮要求每根计划 K 线连续且末次记录新鲜，缺失、重复、乱序、未运行周期、构造或 registry 变化均失败。
ERROR 无治理决定、连续 ERROR 少于三次和事务链检查继续生效。元数据损坏会使检查失败。
新事故发生后先排查和修复，再由操作者决定是否登记下一轮，不自动移动起点。

新观察轮从实际完成的首根周期登记 `runtime_build` 和 `runtime_profile`，两个摘要在后续完整周期须一致。
执行验收使用 `beidou live soak --check --require-execution`，同时检查自然模拟成交和钱包对账。
例行巡检会区分观察时长未满、钱包异常和账本不可读。读取特定运行实例时，`live status`、`live verify`
和 `report daily` 均支持 `--state-dir`。Paper 日报默认存到对应状态目录内，也可指定 `--out`。

### 紧急退出和恢复核对

Demo 平仓会先启用停机开关，然后取得与交易循环共用的账户锁和状态目录锁。锁被持有时按值守交接流程停下写入者，
再继续已授权的只减退出。正式状态无法读取时，紧急退出将意图和成交保存在状态目录下的 `emergency-exit`。
保留这些记录和原状态。恢复交易前用交易所的仓位、普通及条件订单和成交重建一致账本，再按授权归档紧急记录。

治理事务出现 `*.yaml.pending` 时，保留该文件及事务链。重新执行经授权的治理事务时，会先检查正式文件、
原始摘要和事务提交记录，再恢复中断的事务。对不上时需要人工对账。

安全窗口内的幂等重载会追加“该bar已执行”的SKIPPED元数据。观察轮仅在最近一个保留行是同bar已完成周期、
事件无治理动作、非dry-run、摘要若有须匹配、原始时间严格递增且仍处于同bar收盘后一个interval内时，
将该事件单列为restart metadata。此类事件留在原始文件及全历史统计，观察轮note报告其数量。它不延长
七天跨度或末次完成的新鲜度。真实重复执行、缺失完成凭据的already声明、错误时间、错摘要、带动作事件及
其他SKIPPED计划周期继续使观察失败。phase正常且skip=true的完整guard周期沿原有完成口径处理。

观察轮另登记 `registry_path` 和 `transaction_anchor`。后者是恢复时核实的registry原文件摘要，
取 `beidou_governance.promote.digest_of` 的值。本轮首个事务的before必须等于锚点，内部事务链闭合，
末个after必须等于当前文件摘要。无新事务时当前文件仍须等于锚点。原始事务行的损坏、未来时间、
时间倒序及其他registry路径均使本轮失败。2026-11-09 操作者明确授权此观察范围，历史断层仍单列BROKEN。

`com.beidou.proxy-probe` 曾是第三个，2026-09-22 撤除：它是临时测量，判读做出来了就该收。
结论与读数在 `docs/RESEARCH_LOG.md`「2026-09-22 · 代理路径：对照臂的判读结清」一节；
要装回去（例如复核换节点的效果）：

```bash
git show 3a4bf6fa:deploy/run_proxy_probe.sh > deploy/run_proxy_probe.sh && chmod +x deploy/run_proxy_probe.sh
```

```bash
git show 3a4bf6fa:deploy/com.beidou.proxy-probe.plist > ~/Library/LaunchAgents/com.beidou.proxy-probe.plist && launchctl load -w ~/Library/LaunchAgents/com.beidou.proxy-probe.plist
```

改了候选 registry 之后 soak **必须重启**才会生效（引擎只在启动时建模），且原 `cycles.jsonl` 要移走
而不是追加——一份 soak 记录只能描述一个候选：

```bash
launchctl bootout gui/$(id -u)/com.beidou.shadow && mv .beidou/live-shadow-dry-run .beidou/live-shadow-dry-run.$(date -u +%Y%m%d) && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.beidou.shadow.plist
```

一轮跑满之后，launcher 不会自己再起一轮。要再 soak（换了候选，或同一个候选再测一轮），也用上面这条命令。
记录移走之后，launcher 从空记录起一轮 168。

### shadow soak 怎么停（2026-09-26 更正）

上表那一行此前写的是：`KeepAlive` 只在崩溃时生效，soak 在 168 周期正常结束，那里重启等于静默开始第二次。
机制写错了：

- `live run --cycles 168` 只要有一个周期失败，就以 1 退出（`beidou_cli/live_cmd.py` 的 `done < cycles`）。
  代理 503 很常见，几乎每轮都有失败周期。
- plist 的 `KeepAlive {SuccessfulExit: false}` 把非零退出当崩溃，立刻重新拉起。`run_shadow.sh` 用 `exec`，
  退出码直接交给 launchd。
- 2026-09-23 就是这样。第一轮有 3 个 ERROR，08:00:26Z 以 1 退出。launchd 下一秒拉起新进程。
  第二轮追加进同一个 `cycles.jsonl`，construction 从 `ccd7bb9764b5` 换成 `b8f215ab706c`。
- `governance canary` 把两轮当一轮读。2026-09-26T17:40Z 的读数：`soak 249/168` PASS，`construction_stable`
  FAIL，总判 UNHEALTHY。两轮各自只有一个 construction，这个 FAIL 来自混读。
- 一轮零失败、以 0 退出也拦不住：下次登录或 `launchctl load` 时，`RunAtLoad` 会再起一轮。

现在让 soak 停在 168 的是 launcher：

1. `run_shadow.sh` 启动前先问 `beidou governance canary --remaining`。它读 dry-run 实际写的目录
   （`store_directory`），答最近一轮还差几个周期。
2. 答 0：最近一轮已满。打印一行，以 0 退出。launchd 不再拉起，`RunAtLoad` 再跑一次也一样。
3. 答 N > 0：只跑 N 个周期（`--cycles N`）。进程崩溃或机器重启之后，接着跑同一轮，不另起一轮。
4. 问不出来（命令本身失败），或答的不是个数：以 70 退出，不起循环。launchd 60 秒后重试，与崩溃时一样。

一轮 = 记录里连续 168 个尝试过的周期。OK 与 ERROR 都算。SKIPPED 不算，`engine.run` 也不数它。
canary 的 `soak` 按同一口径计数，`--remaining` 与打分共用一个切法（`beidou_governance/canary.py` 的 `rounds`）。

`governance canary`、`plan`、`apply` 只评最近一轮。`governance canary` 先逐轮列出行号、bar 区间与 ERROR 数，
前面的轮只列不评。

失败周期不影响停不停，交给 canary 的 `no_error_streak` 评。`live run` 的退出码没改：一轮里有失败，它照旧
以 1 退出。launchd 照旧拉起一次，launcher 看到这一轮已满，以 0 退出。所以 `launchctl list` 上最后的退出码
是 0。失败要读 canary，不读退出码。

plist 的键没改，只改了注释，已装载的那份不用重新装载。launchd 每次拉起都重新执行 `run_shadow.sh`，新逻辑在下一次拉起时生效。
launchd 执行的是主 checkout 里的那一份。

## 成员表落后告警（2026-09-23 起）

夜间归档任务在 `01:20`（北京时间）启动，并运行 `beidou data pool advance`。命令保存
用于下一 UTC 日的合约清单，记录观测时间并验证它早于生效日。随后从各日已保存的清单计算已收盘日期。补跑需要每个缺失日期的清单，缺少时由人工在隔离数据上复核，
以免把补跑时的合约状态写进历史。排名沿用原成交量窗口与滞回。每个追加日期都核验当日成员的小时线和资金费。

发布前校验 Demo、候选和 Mainnet 的策略证据文件及数据清单。旧报告没有历史内容哈希。首次迁移用
`--legacy-baseline` 指向独立存档的原成员表，后续使用保留的 `membership-legacy.parquet`。
首次迁移使用当前快照衔接两个无历史清单的日期，分别为最后一个已收盘日和当前 UTC 日，文件会标明这一例外。表在发布前出现缺口或证据阻断时，
夜间任务记录失败并保留原表。摘要单独写入失败时，复跑会补写摘要。日期已更新时 Parquet 不会重写。

每小时 `beidou data pool lag --check` 按 UTC 日期报告表龄。夜间任务完成后通常显示 1 天，
UTC 日期翻转后可能显示 2 天。落后达到 14 天告警，表缺失、不可读、为空或日期异常也告警。
PIT 验证和挖掘的默认结束时间限制在成员表已覆盖的区间，显式请求超过覆盖期时会在读取研究价格前退出。

全历史修订使用 `beidou data pool history --refresh D`，在隔离数据目录与策略重验成套验证后发布。
若需撤回旧版本，应同时恢复该版本配套的成员表与策略证据。

告警每天推送一次，直到重建为止（操作者 2026-09-23 裁定）。巡检日志里仍每小时记一行 FAIL，变的只是推送。
这一条的去重用单独的状态文件 `alert-dedup-daily.json`：共用的 `alert-dedup.json` 会被每小时的检查写回时冲掉。

## 衰减与 bar sanity 两条告警（2026-09-23 起）

两条都由 `report daily --check` 发出，都只告警。机器不因它们改权重，也不降级、不退休。

### 衰减规则判 REVIEW（G1）

**含义。** 两个不重叠的 30 天窗口里，这条策略的归因夏普都低于它的证据报告里的回测 q10。
窗口从当前构造起算（`evidence_window`，与 M-010 同一起点）。构造一变，窗口重新起算。

**什么时候会出现。** 最早在当前构造起点之后 60 天，那时才有两个完整窗口。起点不写在这里，它随每一次构造变更
移动：读日报「Edge decay (M-010 vs backtest q10)」一节的 `windows_start` 与每条策略的「不早于」。在那之前这一节读
INSUFFICIENT_DATA，只印不告警。（2026-09-30 更正：这里原写「当前构造从 2026-09-17T16:00Z 起算，最早
2026-11-16T16:00Z」。09-27 两次、09-28 一次构造变更之后，起点是 2026-09-28T16:00Z，最早 2026-11-27T16:00Z。
同一个错在「采纳 exit overlay / 信号改动的最短干净窗口」一节犯过一次，那一节因此不写日期。）

**读之前先看口径。** 实盘窗口是已实现归因，q10 是回测盯市（操作者 2026-09-23 裁定 A）。
两种口径的波动差得很远：flow 的 30 天 σ 在 09-12 读数，已实现 0.137%，盯市 3.239%。

**收到告警怎么办。** 复审这条策略，结论由操作者定。

1. 读日报「Edge decay (M-010 vs backtest q10)」一节：两个窗口的读数与 q10。
2. 对照同一份日报的「Drift vs expectation (attributed income, M-002/M-010)」与「Long-run attributed Sharpe (M-G06)」。
3. 结论与动作写进 `docs/RESEARCH_LOG.md`。生命周期里没有哪个事件读这条告警（`beidou_governance/lifecycle.py`
   的 `Event`），`governance advance` 不会因它降级。

### bar sanity（G6）

**含义。** 实盘循环每周期拿到闭合 bar 后查三项，结果写进 `cycles.jsonl` 的 `bar_sanity`。模型、护栏、
下单都读不到它，交易照常。

- OHLC 自相矛盾，或价格不是有限正数。全部归档 15,127,202 根里一根都没有，出现就是数据源的问题。
- frozen bar：连续 2 根以上 OHLC 全等且零成交。成员日上见过的是 LUNA 停牌，与 FTT、ALPACA 下架前的死尾巴。
- 跳变：收盘价对上一根收盘翻倍或减半（|ln| > ln 2）。flag 记两根之间有没有成交衔接。

**哪些推送。** 当天首次出现的 flag 才推。同一根 bar 在 1,442 根窗口里停留期间不会天天重报。
新进池的名字，历史里的旧异常在进池当天报一次。

- 告警：断档跳变（中间缺 bar，或一侧零成交；BNX 2023-02 的 ×1/55 就是这种）、OHLC 矛盾、frozen bar。
- 提示：有成交衔接的跳变。它像真实行情，成员日上约每年 2.6 次（操作者 2026-09-23 裁定）。
- 提示：检查本身有周期没读完。

**生效要等重启。** 检查在实盘循环里，要等下一次按纪律重启才开始记录。在那之前，
日报「Bar sanity (G6, alert only)」一节读 `cycles_checked 0`，并写明原因。

**收到告警怎么办。**

1. 告警正文逐条列出标的、时刻、哪一项，跳变还带倍数与有没有成交衔接。
2. 断档跳变：先查是不是同名重新计价或换了合约，看币安公告。本地归档的缺口用 `beidou data status` 看，
   修补用 `beidou data repair`（见上面日常命令表）。
   同名下两段序列的例子见 `beidou_data/store.py` 的 `gaps`：BNXUSDT 2023-02-22、PUMPUSDT 2025-07-10。
3. frozen bar：多半是停牌或下架前的死尾巴。先用 `beidou live status` 看循环是否持有它。
4. OHLC 矛盾：拿交易所网页上同一根 bar 比对。
5. 这条告警不拦 bar，也不改目标。要不要对这个标的动手，由操作者定。

## 归档专属测试告警（2026-09-28 起）

七个测试读 `.beidou/` 本身：从归档切出来的夹具、实盘记录 `cycles.jsonl`、数据集门。归档不在就跳过，
所以 CI 与 worktree 里它们从来不跑。它们带 `archive` marker，由每晚的 data job 在最后跑一次
`pytest -m archive`（`deploy/run_data.sh`）。

**含义。** 推送正文「北斗归档专属测试失败：……」列出失败或被跳过的用例，末尾是 pytest 的汇总行。来源有三种：

- 有用例失败：归档或实盘记录与测试钉住的内容不一致了。
- 有用例被跳过：归档不在测试找的位置。这也算失败，没跑的检查不能报通过。
- pytest 没跑起来：`.venv` 坏了或导入失败，正文是它最后一行输出。

**什么时候会出现。** 主 checkout 快进之后，每晚 01:20 那次 job 跑完时，直到修好为止。去重用共享的
`alert-dedup.json` 与小时窗口，所以一夜推一次，一小时内手动重跑不再推。完整的失败尾部在 data job 的日志
（`data.stdout.log`）。日报「归档专属测试（夜间 data job，只报告）」一节印最后一次结果和它的时间，只印不告警。

**收到告警怎么办。**

1. 先看是哪一条。`test_the_fixtures_are_the_archive_verbatim[BNXUSDT_2023-02-22.json]` 从 2026-09-25 起红过：
   夹具 48 行，归档 552 行。那天的 `data repair` 给 2023-02 重新计价接缝前的缺口补进了 504 根 bar。09-28 查明归档对，
   已按归档重切，见 RESEARCH_LOG「O-5：BNX 2023-02 的 fixture 与归档」一节。它再红，就是归档又变了，照第 2 条先判断。
2. 不要为了变绿去改夹具或归档。这条测试说的是「归档在夹具之后变了」，先判断哪一边对。
3. 在主 checkout 上复现：`.venv/bin/python -m pytest -m archive -rfEs`，约 4 秒。

## 实盘记录备份（2026-10-02 起）

`.beidou/live` 是唯一的样本外记录，此前没有任何备份（09-30 系统审查 S3）。操作者 10-02 裁定 D8：先做本机
夜间打包，有盘再开 Time Machine。

**做了什么。** 每晚 data job 的第一步是 `beidou live backup`（`deploy/run_data.sh`）。它在 bar 之间运行：
01:20 +08 即 17:20Z，周期写盘在 :00:20–:00:35。

- 位置：`~/Library/Application Support/beidou/backup/live-<UTC 时刻>.tar.gz`，只留最新 14 份。
- 权限：目录 700，文件 600，因为记录里有账户的权益与持仓。
- 写法：先以隐藏名写完再改名，中途失败不会留下看似完整的包。
- 目标目录落在仓库里就拒绝：这个仓库是公开的。

**它防不了什么。** 只防误删与覆盖，防不了这块盘本身坏掉。那是 Time Machine 的事，由操作者接盘后打开。

**告警「北斗夜间备份失败：……」。** 正文是失败的原因：

- `BackupRefused …holds no cycles.jsonl`：状态目录里没有实盘记录。先查 profile 的 `paths.state_dir` 与 `.beidou/live` 本身。
- `BackupRefused …inside the repository`：`--to` 指进了仓库，命令拒绝写。
- `OSError`：盘满或权限，看正文里的路径。

失败也会让 data job 以 1 退出。去重用共享的 `alert-dedup.json` 与小时窗口，所以一夜推一次。

**怎么演练。** 在仓库外准备一个目录。命令在其中创建仅当前用户可读写的暂存副本，校验压缩包、周期指针、状态和各账本，并报告未决订单数量。

```bash
beidou live restore-check "$HOME/Library/Application Support/beidou/backup/live-20261002T172000Z.tar.gz" --to /tmp
```

**怎么恢复（操作者动作）。** 获批后停写，保留当前状态目录与原始备份。以交易所只读回执对照暂存副本，
核对账户和持仓、普通与条件挂单、未决意图及备份水位之后的成交与收入。存在未核订单或水位缺口时保持停写，
记录接管人和差异。核清后按 CLAUDE.md 的重启步骤交接，观察首个自然决策周期与收入水位。

## 操作者退役一本书（D-048，2026-10-01 起）

状态机里，只有 R7 末命上的 P&L 止损会让一本书进 RETIRED。操作者直接让一本书退役（例如 2026-10-03 的 flow），
要写成记录，治理状态才会跟着变：

1. 先合 registry 的改动（把这本书设为不启用），按「重启实盘循环」的纪律重启。registry 仍启用它时，`retire` 拒绝执行。
2. 从最新 `origin/main` 开 worktree，在里面先干跑、看输出，再加 `--commit`：
   ```bash
   beidou governance retire <策略> --ruling "<裁定所在的 RESEARCH_LOG 标题>" --at <重启的时刻，state.json 的 restarted_at>
   beidou governance advance --cycles /Users/maguannan/beidou/.beidou/live/cycles.jsonl
   ```
   前者往 `governance/rulings.jsonl` 追一行（actor 记 operator），后者把它折进 `governance/governance_state.json`。
   worktree 里没有实盘记录，所以 `--cycles` 指向主 checkout 那一份（只读）。
3. 两个文件一起开 PR；`governance replay` 的未归因项仍应为 0。
4. 合入后快进主 checkout，避开 18:30Z 与整点前后。

## 治理裁决入库（2026-09-29 起）

夜间 `com.beidou.governance-gate`（本机 02:30，即 18:30Z）按设计往 `governance/verdicts.jsonl` 追一行。它追在主 checkout 的工作树里，**不会自己提交**。
2026-09-25 与 09-27 两行就这样在工作树里放了三天，一次 `git checkout -- .` 就会丢，直到 #239 才入库。
日报「治理裁决入库（只报告）」一节会印出未入库的行数和最新一行；它读 `governance/verdicts.jsonl` 的工作树与 HEAD 的差。不告警。

2026-09-29 起，同一个 job 在 gate 之前先跑一次 `beidou governance reopen`，往同一份日志（`governance-gate.stdout.log`）
印汇总行，并照抄 MET 的条目。只报告，不告警；reopen 自己出错也只记日志，不改 job 的退出码。重开仍要操作者裁定。

入库步骤（顺序不能反）：

1. 从最新 `origin/main` 开 worktree，把主 checkout 的 `governance/verdicts.jsonl` **原样复制**过去（`cp`，逐字节）。
   `git diff` 只应该是追加行；不是纯追加就停下，先查清是谁改了历史行。
2. 四道门；`beidou governance replay` 的未归因项为 0。提交信息写清每行的时刻、kind、subject、ruling 与理由原文（09-20 的 f2d94275 与 #239 是先例）。review 字段照原样留空，审阅另走 `beidou governance review`。
3. 开 PR，CI 绿后合入。
4. **合入后在主 checkout 收尾**：先核对主 checkout 的文件与 `origin/main` 逐字节相同（`git diff --quiet origin/main -- governance/verdicts.jsonl`），
   再 `git checkout -- governance/verdicts.jsonl && git merge --ff-only origin/main`。
   这一步不能省：本地改动哪怕与合入的内容逐字节相同，`git merge --ff-only` 也会以「本地改动会被覆盖」中止（2026-09-28 在临时仓库实测）。
   不收尾的话，之后每个会话快进主 checkout 都会被挡住。
   避开 18:30Z（gate 追加的时刻）与整点前后；快进前看一眼这次会带进哪些提交，里面有需要重启的构造变更就先不快进，交给操作者。
## 宿主外告警（D-P4 重开，2026-09-28）

操作者 2026-09-28 裁定 Q3：重开 09-06 的 D-P4。此前每一条告警都从跑循环的这台机器发出。宿主合盖、断网、断电时，
巡检与 webhook 跟着一起停，推送数是 0（E-PR20/37）。现在由宿主外的 dead-man 服务（healthchecks.io）在 ping
断掉时推送。两个 check 由操作者在服务端建。ping URL（形如 `https://hc-ping.com/<uuid>`）写进 `~/.zshrc` 的
`export BEIDOU_*` 行，与凭据同一处，**不新建 `env.sh`**。

| check | 周期 / grace | 谁来 ping | ping 说明什么 | 服务端何时推送 |
| --- | --- | --- | --- | --- |
| `beidou-live` | 60 / 75 分钟 | armed 循环，读 `BEIDOU_DEADMAN_LOOP_URL` | 这根 bar 走完了执行：下单与退出检查之后 | 距上一次 ping 超过 135 分钟，即连续两根 bar 没走完 |
| `beidou-check` | 60 / 20 分钟 | 每小时 :10 的巡检，读 `BEIDOU_DEADMAN_CHECK_URL` | 巡检跑到了最后一行，不论检查过没过 | 距上一次 ping 超过 80 分钟，即错过一次 :10 |
| `beidou-live-mainnet` | 60 / 75 分钟 | mainnet 循环，读 `BEIDOU_DEADMAN_MAINNET_URL` | 同 `beidou-live`，只是 mainnet 那个循环 | 同 `beidou-live` |

2026-10-19（切换方案 M7，操作者卡片「作为硬门」）：mainnet 循环有自己的 check，不与 demo 共用。共用的话，两个循环里
任何一个活着它就是绿的。**没有 `BEIDOU_DEADMAN_MAINNET_URL`，或两个告警通道（`BEIDOU_ALERTS_WEBHOOK_URL` 与
`_2`）缺一个，armed 的 mainnet `live run` 拒绝启动**（`deadman.mainnet_watch_problems`）。demo 不受这条约束。
主网断联告警的演练对应 `com.beidou.live-mainnet`。主网退出要先锁定增险并停止循环，按主网准入文档 §7.2 处理待核订单及平仓。

- 循环只在 OK 周期 ping。ERROR 周期不 ping；护栏因行情陈旧跳过的周期也不 ping，那一根什么都没交易、没查退出。
  结果写进 `cycles.jsonl` 那一行的 `deadman`（`true` / `false`），没有 URL 时这一键不存在。
- URL 只交给 armed 循环。shadow soak 的 launcher 读同一份 `~/.zshrc`，但 `live run` 不把 URL 交给 `--dry-run`、
  `--paper` 的进程：否则 armed 循环死了，shadow 每小时一次的 ping 会让 `beidou-live` 一直绿着。
- 巡检无论 `$failed` 都 ping。检查结果照旧走 webhook 与退出码，这个 ping 只证明巡检还活着。
- ping 失败不影响周期，也不影响巡检：循环那一行写 `deadman: false`，巡检日志记一行 `dead-man ping failed`。
  单次失败不推送，grace 会吸收它。
- URL 是能压住告警的令牌：谁拿到它，谁就能替循环 ping。所以不进仓库（`.gitleaks.toml` 的
  `beidou-healthchecks-ping-url` 会拦），不进日志，不上任何命令行。

**按实盘记录重放这组阈值。** 09-03 至 09-28 共 616 个 OK 周期，相邻两个 OK 的最大间隔 120.2 分钟。约 120 分钟的
有 11 次，每次都是中间一根 bar 失败，或因重启落在再平衡窗口之外而错过。没有一次超过 135 分钟，即 `beidou-live`
这 25 天会推送 0 次。巡检日志里 586 次运行，间隔超过 80 分钟的有 1 次：巡检上线第一天（09-04），11:10 那次没跑。

**生效。** 巡检侧：主 checkout 快进之后的下一个 :10。循环侧：下一次按纪律的重启，与 WP-C6 同一次。
`deploy/run_live.sh` 只在启动时读 `~/.zshrc`，所以 URL 写进去之后也要等这次重启。两侧都生效后到服务端核一次：
`beidou-live` 的最后一次 ping 在整点后约 30 秒，`beidou-check` 的在 :10 之后十几秒。反过来就是两个变量填反了。
巡检日志每小时一行 `dead-man ping failed`：巡检用 curl 发 ping，launchd 的环境里没有代理变量，走的不是循环
那条显式代理。先查这条路到不到得了 hc-ping.com。

**维护前先在服务端暂停。**

- 循环：按纪律的重启（整点后 5–50 分钟，秒级回来）一根 bar 都不错过，不用暂停。要让循环连续错过两根 bar 的
  停机，先暂停 `beidou-live`。
- 巡检：`com.beidou.check` 停着时只要跨过一个 :10，就要先暂停 `beidou-check`。
- 恢复之后到服务端看一眼，check 要回到 up，不能还停在 paused。

**演练（操作者做）。** 两个 check 各一次，读数记进 `docs/RESEARCH_LOG.md`。验收 AC-PR1a：宿主外推送在 2 个整点
+ 15 分钟内到达。

循环：

1. 挑时间：整点后 5–50 分钟，与重启同一个窗口；先跑两个构造测试（CLAUDE.md「重启实盘循环」）。演练期间持仓
   没有退出检查，挑一个愿意承担两根 bar 的时刻。
2. `launchctl bootout gui/$(id -u)/com.beidou.live`，记下时刻。
3. 计时。最后一次 ping 在 bootout 前那个整点后约 30 秒，所以推送应在那个整点之后 2 小时 15 分钟左右到达。
4. 收到推送后 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.beidou.live.plist`。
5. 下一个 OK 周期之后，服务端应推送恢复，`cycles.jsonl` 的最后一行带 `deadman: true`。
6. 按重启纪律把谁、为什么记进 RESEARCH_LOG。

巡检：`launchctl bootout gui/$(id -u)/com.beidou.check`。上一次 ping 在 bootout 前那个 :10，所以 `beidou-check`
应在下一个整点的 :30 前后推送，而 `beidou-live` 保持 up。然后
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.beidou.check.plist`，下一个 :10 之后应推送恢复。

**两条 falsifier。** 出现任一条，说明阈值或接线错了。先查，不要直接放宽：

1. 循环活着、某个周期只是迟到不到 15 分钟，不得触发 `beidou-live`。一个周期迟到或失败，间隔最多约 120 分钟，
   离 135 还有 15 分钟。若 `beidou-live` 推送了，而 `cycles.jsonl` 每小时都有带 `deadman: true` 的 OK 行，
   就是服务端的周期或 grace 配错了。
2. 巡检死、循环活，只触发 `beidou-check`。巡检演练时推送的是 `beidou-live`，就是两个变量填反了。

上线后 30 天，不是真停机的推送不超过 2 次（AC-PR1b），超了回来看这两个阈值。

**收到推送怎么办。**

- `beidou-live`：先确认宿主在不在。在：跑 `beidou live status`，看 `live.stderr.log` 与 `cycles.jsonl` 最后几行，
  连续失败按下面「排障」一节处理。不在：持仓此刻没有退出检查，止盈止损从不在交易所挂单。回得到宿主就
  `beidou live flatten --yes`，回不去就在交易所界面手动处理。宿主外的自动平仓是 WP-R2，还没做。
- `beidou-check`：巡检停了，循环可能还活着。看 `launchctl list | grep com.beidou` 与 `check.stdout.log` 最后几行。

## D-041 bridge 到期（2026-10-13）

**切换之后（2026-09-27 的切换 PR，分支 `live/k0175-switch-after-1013`）**：k 改为 0.175，tsmom 指向 k = 0.175 上的
WEAK_PASS 证据，证据门清门；`tests/shipped_evidence.py` 的 exemption 已删除。bridge 那一段按设计留在脚本里，
过期后不再生效；`BRIDGE_UNTIL` 改由 `test_the_bridge_stays_expired_on_the_date_it_was_given` 钉住。构造冻结原定
10-13 到期，操作者 2026-09-27 裁定提前到当天结束，本切换随即合入（理由与代价见 `FREEZE_ENDS` 的注释与 RESEARCH_LOG
同日一节）；新构造要等下一次重启才进循环。本节以下是切换之前写的处置，证据再次不清门时仍然适用。

2026-10-13T00:00Z（北京 08:00）起，`deploy/run_live.sh` 不再给 armed 启动传 `--allow-unvalidated`，严格的
证据门回来。同一刻，`tests/shipped_evidence.py` 的 exemption 与构造冻结也到期。分析、选项与裁定表在
`docs/analysis/2026-09-25-october-13-readiness.md`；操作者 09-25 的裁定记在 RESEARCH_LOG「操作者四条裁定」一节。

- 在跑的进程不受影响。受影响的是 10-13 之后的下一次启动。
- bash 3.2 展开空数组的缺陷已由 #137 修掉，09-25 已快进主 checkout。launchd 读的就是主 checkout 里这份脚本。
- 证据还没清门时，下一次 armed 启动会以 `tsmom: evidence verdict FAIL does not allow live use` 失败，launchd
  每 60 秒重试一次。循环不在，持仓就没有退出检查：止盈止损从不在交易所挂单。
- 10-13 起 CI 至少 9 条测试红，都跟 exemption 到期有关。那不是代码坏了，处理方式跟着 D-041 的裁定走。

**10-12 之前**：

- 确认主 checkout 含 #137：`grep -n 'BRIDGE\[@\]+' deploy/run_live.sh` 能找到一行。
- 用 `ps -eo pid,lstart,command | grep "live run"` 确认在跑的进程是 10-13 之前起的。
- 证据修好之前，不做有意重启。

**10-13 之后循环起不来时**：

- 症状：`~/Library/Application Support/beidou/live.stderr.log` 里先有 `bridge EXPIRED`，接着是证据门的拒绝；
  每小时巡检报「心跳已过期」，阈值 4,000 秒（2026-09-25 起；循环停在某根 bar 之后，下一次 :10 就会报）。
- 先平仓：`beidou live flatten --yes`。它不经过证据门，会挂上持久的 kill switch。恢复要先
  `beidou live kill-switch --release`，再启动，那时仍要过证据门。
- 不要为了让循环起来去改 `BRIDGE_UNTIL`。挪日期就是延长 bridge，是治理裁定。切换之前它与 `EXEMPT_UNTIL`
  由测试钉成相等；exemption 删除之后，由 `test_the_bridge_stays_expired_on_the_date_it_was_given` 钉住。

## 改了 registry / profile 之后

实盘进程在启动时加载 registry、profile 与 universe；改动后必须重启：

```bash
launchctl kickstart -k gui/$(id -u)/com.beidou.live
```

重启是幂等的（clientOrderId 按 bar 派生，先查后下），但**要挑周期之间的窗口**：exit overlay 在 bar 收盘判定，一根没跑的周期就是那根 bar 没有退出检查，而且不会补。安全窗口是整点后 5 分钟到下一个整点前 10 分钟；重启前先跑 `tests/live/test_the_construction_is_frozen_until_the_holdout_matures.py` 与 `test_construction_identity.py`确认这次重启不改构造（纪律与理由见 `CLAUDE.md`「重启实盘循环」）。重启后看 `.beidou/live/heartbeat.json` 的 `phase`、`universe_size`、`leverage`。

### 采纳 exit overlay / 信号改动的最短干净窗口（K-EX14，2026-09-07 操作者裁定）

M-010（30 天 income 归因）在当前构造指纹下不满 30 天连续记录之前，不采纳任何 exit overlay 或信号改动——研究可以跑、结论可以写，但 `config/live.demo.yaml` 的 `exits` 与 registry 的信号参数不动。唯一例外：风险预算阶梯（P13）触发，那是预登记的降档，不是采纳。档位以 `beidou_governance/policy.py` 的 `drawdown_ladder` 为准。2026-09-27 随 k 0.175 按可动用口径重推，现为总权益口径的回撤 −28.03% / −40.05%（policy 0.3.6，D-035）；09-14 至 09-27 的 −49% / −70% 与更早的 −35% / −50% 都已作废。

窗口起点**不写在这里**：它随每一次构造变更移动，写死在正文里的日期只会过期（这一段最初写的 2026-09-06T10:19Z / 最早采纳日 2026-10-06 就是如此，`unit_mode` 进指纹后一次重启即作废）。要当前答案，读这两处之一——`beidou report daily` 的 evidence-window 一节（`since_ms` 是起点、`bars` 是已积累的周期数），或 `cycles.jsonl` 里 `construction` 最后一次变化的那根 bar。最早采纳日 = 该起点 + 30 天。

每次采纳都是构造变更，窗口重新计数；**只加指纹字段、不改行为也算**——2026-09-07 的 `unit_mode` 就是一例（`0dcd044d0158` → `b441ea62d021`，配置一个字符没改，见 RESEARCH_LOG 同日条目）。

## Profile 关键字段（`config/live.demo.yaml`）

- `portfolio.leverage: by_vol` 按各合约自身年化波动率取最接近 `5 × 0.90 / σ` 的档位（对数距离）。交易所杠杆影响初始保证金，目标数量和退出信号先于分档生成。保证金预检仍可能缩小增加风险的订单。账户总杠杆另用持仓绝对名义合计除以 USDT 权益计算。
  - 2026-12-12 起，Demo 的 `leverage_hysteresis: 24` 为跨一档的基础等待。以连续偏离现档的有效周期数乘本轮档差，达到 24 即可申请。回到现档清零。新标的有波动率时可立即申请。更大档差优先，其次看等待时间和合约名。
  - `leverage_daily_changes: 5` 限制每天常规换档。按 UTC 日预扣名额，拒绝和超时占用名额，重启保留当日记录。启动和每日同档重发不占名额。交易所上限和目标组合保证金保护优先，必要纠偏可以超过 5 次。主网保留旧的 168 周期规则。
  - 先升档，再看可负担的降档。相对全组合使用 auto 节省的保证金最多用一半支持低档位，其余留给仓位权重变化。无法一次到达目标时可选中间档或等待。若升档被拒，暂停依赖它的主动降档。不能用杠杆增加仓位。所有合约的可行档位相同时仍允许同档。
  - `live status` 按最新有效周期的管理合约统计偏离，连续 24 个有效周期同档且理想档分散时提示。核查 `cycles.jsonl` 的 `leverage_tiers` 下的 `ideal`、`clamped`、`raised`、`pending`、`changes_used`、`sent`、`refused`、`set` 和 `margin`。本地记录与交易所另行核对，可用 Demo 的签名只读 `GET /fapi/v1/symbolConfig` 与 `GET /fapi/v2/positionRisk`。读不到时保留未知。
  - 回滚到旧分档时将日额度设为 0，等待改回 168，按重启纪律执行。变更和回滚都会分隔构造观察窗口。按 UTC 日期和 `at` 复核每日实际变化，使用 `PYTHONPATH=. .venv/bin/python scratchpad/leverage_policy_replay.py --cycles <旧版日志快照>` 复算切换前后的同一批输入。
- `portfolio.leverage: auto` —— 每个币的交易所杠杆按 `max_gross / margin_cap` 与档位上限推导（5x，D-016）；写死整数则固定。`by_vol` 之前的出厂值，也是它的回滚值。
- `portfolio.max_gross_denominator: usdt_equity` —— 守卫把 gross 截在 `max_gross` × USDT 余额（`usdt_equity`，交易所 USDT 的 `marginBalance`），不再是 × 总权益（操作者 2026-09-28 裁定 `risk-g11-denominator`）。账户约 43% 的权益是 BTC 抵押品时，上限约是 1.14 × 总权益。`margin_cap` 不用另改：D-016 按两者之比定杠杆，上限处的保证金自然是 USDT 余额的一个比例。`max_weight` 与日亏暂停仍按总权益。
  - 读不到 USDT 余额（或它不为正）时守卫只减不加，原因码 `NO_USDT_EQUITY`，边沿触发告警一次。先看账户接口的 `assets` 里有没有 USDT 那一行，不要把这一项改回 `equity` 来「修」。
  - 回测没有抵押品，这一项对回测和证据门都是空操作：证据摘要不变，启动门不受影响。
  - **回滚**：改回 `equity`，再按上面的纪律重启。构造指纹随之变化，监控窗口再清零一次。
- `portfolio.max_participation` —— 除完全平仓外，每一单 ≤ 该比例 × 近 24 根 bar 平均报价成交量。纯减仓单也会被截：`exempt_reductions` 默认关，要开就得与回测的 `ParticipationModel` 一起翻（`beidou_live/rebalancer.py` 的注释）。`margin_buffer` —— 保证金不足时按比例缩小加仓单，保留这部分可用余额。
- `pool.refresh: daily|never` —— 每日自动重排 universe；被移出的币会被 reduce-only 平掉，`cycles.jsonl` 的 `universe_update` 记录进出。
- `exits` —— 止损 / 移动止损 / 止盈（单位 = 入场时日波动率），0 关闭；`cooldown_bars` 冷却期。
- `drawdown_throttle` —— 权益回撤在 `start`→`stop` 之间把整本书线性缩到 `floor`。

## Registry 里的书（`config/alpha_registry.yaml`）

- `books.<name>.fraction` —— 独立小书的风险预算比例；策略用 `book: <name>` 归属，未写的属于主书。
- **资金费率**：round 6b（D-023）之后行情端口提供 `funding_history`，实盘面板与研究面板由同一份结算费率构成，消费资金费率的设置（tsmom 的 `crowding_window > 0`、`carry` 信号）**不再会被静默跳过**——信号自己声明需求，拿不到历史时 `AlphaModel.targets` 报错、`beidou live run` 拒绝启动（第六轮 KILL-027 的结构性关闭）。tsmom 现在跑 `crowding_window: 72`，修饰器已重新打开。打开它是**证据问题**而不是管线问题：按 D-013/D-020 在时点 universe 上重验，再更新 evidence 指针。经过见 `config/alpha_registry.yaml` tsmom 条目 `params` 之上的「2026-09-05 RE-ENABLED」一段。
- 探针书（D-019）：`evidence.verdict: ACCEPT`（来自 `beidou research book`）+ `probe` 块（`accepted_by`、`accepted_on`、`stop: {window_days, max_loss}`、`review_after_days`）。书级判定是 REJECT 也能跑，但 `probe` 块还要写明 `accepted_despite: REJECT` 与 `reason`（D-029）。启动时核对报告种类、对象与 fraction；缺任何一项 `beidou live run` 拒绝启动。2026-10-03 之前：`flow_short`（flow 只做空，1/3 预算），引用的书级报告判 REJECT，靠 `accepted_despite` 运行；止损是 30 天已实现归因 P&L ≤ −2% 权益。10-03 起 flow 退役（记录走 D-048 的 `governance retire`），没有启用的探针书。主书留一个只告警的 stop（`halts: false`，§3：触发即降级，不停交易）：30 天盯市 P&L ≤ −5.1% 权益（`max_loss: 0.051`，`probe-stop-caliber`，操作者 2026-10-02 裁定 D1 取 pit 口径），阈值旁边的 `stop.measured_at` 记着它在什么配置上量的。复审期 60 天，自 `accepted_on`（2026-10-03）起算，到期时日报标 REVIEW_DUE。

## 主机时钟漂移（2026-09-04 实测到 −3,612 秒）

检测：

```bash
python3 -c "import time,json,urllib.request;s=json.load(urllib.request.urlopen('https://fapi.binance.com/fapi/v1/time'))['serverTime'];print('drift %.1f s' % ((time.time()*1000-s)/1000))"
```

（2026-09-30 更正：这条命令原先少一对括号，`%` 先把数格式化成字符串再除以 1000，一跑就是 `TypeError`。
它算的是「主机 − 交易所」，负数表示主机慢；每周期记录的 `clock.skew_ms` 是「交易所 − 主机」，符号相反。）

2026-09-30 的读数：主机比交易所慢 2.7 s，与 NTP 对照也是慢 2.66 s（`sntp time.apple.com`）。偏差每天增加
0.1–0.2 s，09-05 到 09-10 那段每天约 1 s。它只在两次系统更新重启时被校回：09-10T04:42Z（5,960 → 33 ms）与
09-14T18:57Z（852 → 55 ms），两次之间单调增长，说明本机的系统对时平时不起作用。签名请求靠 -1021 自愈，
`recvWindow` 是 10 s，对齐告警线是 60 s，眼下这个量级不用处理；少了重启，偏差会一直攒下去。

影响与不影响：

- **不影响下单**：REST 客户端会自己测出偏移并写进 `clock_offset_ms`（09-04 实测 3,611,691），签名请求照常成功。
- **不影响过期护栏**：`expected_bar_ms - latest_bar_ms > stale_bars_max × interval` 是单向判断，慢钟只会让差值为负。
- **不影响唤醒时刻**（当偏移接近整数个 interval 时）：本地 bar 边界与真实 bar 边界落在同一批真实时刻，循环仍在每个真实整点后不久运行，用的是刚收盘的那根真实 bar。
- **影响记录**：`cycles.jsonl` 的 `bar` / `bar_open_ms` 与 `heartbeat.at` 会整体偏移，`bar` 与 `as_of_ms` 不再一致（`as_of_ms` 是真实的最新闭合 bar，可用它交叉核对）；日报的 UTC 日切也跟着偏移。
- 校正主机时钟需要操作者本人（系统设置 / 需要密码），Agent 不做这件事。校正后重启循环即可，重启是幂等的。

## 排障

- 心跳超时：`beidou live status --check`；看 `~/Library/Application Support/beidou/live.stderr.log`（2026-09-30 更正：原写 `live.err.log`，这个文件不存在，plist 写的是 `live.stderr.log` 与 `live.stdout.log`）。
- **周期迟到、缺行、一串 backoff，或心跳过期**：先查主机是不是睡了、关了或重启了，再怀疑代理和交易所。
  `pmset -g log | grep -E "Clamshell|Wake from|DarkWake|Using (AC|BATT)"` 看合盖与睡眠；`last reboot shutdown` 与
  `sysctl -n kern.boottime` 看关机和开机；`grep -h Rebooting /var/log/install.log` 看系统更新触发的重启；旧进程的
  `live.stderr.log` 里找 `stopping cleanly` 与 SIGTERM。实例：2026-09-29 合盖睡眠（当时接着电源）之后关机，
  19 根 bar 没有完成周期（RESEARCH_LOG「重启 #64」一节）。系统更新约每一到两周重启一次（`install.log` 自 06-16 起
  11 次），实盘期内两次，当时都没认出来：09-10T04:42Z 那次，RESEARCH_LOG 只记了重启后 04:51 死在 `exchangeInfo` 的一次崩溃；09-14T18:57Z 那次 74 分钟里起了
  三个进程，只记了「主机 19:00:14Z 回来」。主机关着的时候，launchd 不补跑错过的日历任务（data、forward-board、
  governance-gate），它们等下一次到点；睡眠中错过的会在醒来时补跑一次。
- **巡检的 status 与 report 两格一起失败，告警末三行是 Python traceback，verify 那格照常 ok**：报告层 import 时坏了。循环不 import 报告层（2026-09-28 起），照常交易；不需要重启，重启也修不好。代价在巡检这边：`live status --check` 在报告层那三个读数处就退出，时钟、两个 digest、心跳与成功率这一小时都没查。循环活没活，看 `beidou live status` 先印出的心跳 JSON，报告层坏了它照样印，报错在它后面。修好报告层并快进主 checkout，下一个 :10 两格自己转绿。
- 连续 12 个周期失败触发熔断（`beidou_live/engine.py` 的 `breaker_stop`）。告警送达就以 0 退出，launchd **不会**再拉起（`KeepAlive.SuccessfulExit=false`）；恢复是一次重启，按上文「改了 registry / profile 之后」的窗口与纪律做。没有任何通道收下告警时才非零退出，launchd 60s 后拉起。失败之间循环自己按指数退避，上限 1 小时。根因通常是网络或 -1021 时钟漂移（客户端自动重同步）。
- `cycles.jsonl` 每周期一行：`targets`、`orders`（含 `note`：`PARTICIPATION_CAPPED` / `MARGIN_SCALED`）、`exit_events`、`throttle`、`universe_update`、`skipped`。
- `state.json` 的 `exit_states`（入场价/极值/冷却）、`equity_hwm`、`universe`、`leaving` 在重启后恢复；入场价以交易所为准。
- `heartbeat.json` 的 `history_bars`（当前 1,442）与 `external_flows`；`cycles.jsonl` 的 `external_flows`（`rebaselined: true` = 该周期发生了非交易性现金流，日起点 / 高水位已重置，日报 drift 跳过该 bar）。
- 账户在 demo UI 里被重置后不需要任何操作：下一周期自动重建仓位；`beidou report daily` 的 External cash flows 段显示金额。
- `state.json.last_contributions` 是 NO_ACTION 的 hold 种子（D-022），不要手动删除；删除等于把所有未触发信号的仓位归零一次。
- `beidou live verify`：contributions 必须逐币复现（`ok: true`）；`target_diffs` 非零只是提示——exit overlay / 节流 / 护栏在模型之后动作。`bar_matched: false` 说明 `state.json` 来自另一根 bar，等下一周期再跑。2026-09-04 01:00Z 的实测：两本书差异均为 0.0。
- `cycles.jsonl` 的 `gross_before` 自 D-023 起按 `positionRisk` 的仓位求和；此前恒为 0（账户报文不带 positions 数组），满仓也显示为空仓。
- 时钟漂移下的两个工具（见上文《主机时钟漂移》）：`beidou live status --check` 会探测交易所服务器时间并在偏差超过 `--max-skew-seconds`（默认 60s）时非零退出；`beidou live verify` 以 `as_of_ms`（数据自带的 bar）而不是 `state.last_bar_ms`（本机时钟写的标签）为准比对，并在 `bar_label_skew_ms` / `clock_note` 里给出两者的差。
- **每周期的时钟测量**（D-023 / D-025）：循环每周期用行情端口已有的服务器时间调用测一次偏差，写进 `cycles.jsonl.clock` （`skew_ms` / `alignment_ms` / `whole_bars` / `jumped`）与心跳。**主机时钟是基准**，所以恒定的整数 bar 偏移不告警；只有对齐误差超过 `guards.max_bar_alignment_seconds`（默认 60）或发生跳变才告警，且是边沿触发。探测失败不影响周期。
- 2026-09-04 实测（今天的读数见上文《主机时钟漂移》）：偏移 −3,612 s ≈ 整 1 根 bar，对齐误差 12 s，属于可接受状态；循环交易的始终是刚收盘的真实 bar，`cycles.jsonl` 的 `bar` 标注会比 `as_of_ms` 早 1 小时（前者出自本机时钟，后者出自数据），日报按 `as_of_ms` 分桶因而不受影响。
- **定时数据刷新**：`deploy/run_data.sh` 跑 `data sync` + `data spot` + `data metrics` + `data pool refresh`（`data spot` 2026-09-09 加入，`data metrics` 2026-09-27 加入；每日 01:20，`com.beidou.data.plist`）。2026-09-28 起最后再跑 `pytest -m archive`，失败推送，见「归档专属测试告警」一节。2026-10-02 起第一步是 `live backup`，见「实盘记录备份」一节。`data sync` 同步三类名字：24h 成交额前 2N、`universe.json` 里的池子、上次刷新刚移出的名字。后两类 2026-09-23 加入：此前只看 24h 排名，LSKUSDT 还在池里，K 线却停在 09-18。在此之前研究数据没有任何定时刷新，审计时落后 16 小时且有池成员完全没有本地数据——验证因此跑在「比被验证的书更早结束」的数据上。只读，不碰账户。`data metrics` 不带参数：取快照 store 里的全部币，截到昨天，每个币从自己的水位续传。M-011 每小时拿这份归档和快照比；此前归档只在 09-09 手动灌过一次，停在 09-07，见 RESEARCH_LOG「M-011 读了十九天的 09-07」一节。
- **定时健康检查**：`deploy/run_check.sh` 跑 `live status --check`、`live verify --check`、`report daily --check` 与 `data pool lag --check`（成员表落后，见上文「成员表落后告警」），失败推送到告警 webhook；`deploy/com.beidou.check.plist` 每小时 :10 触发。**装载它是操作者的动作**（上表命令）；只读，不写交易所。`report daily` 不带 `--date` 时渲染最新一行周期行所在的 UTC 日（`newest_day`），不是主机时钟的今天：00:10Z 那次给前一天定稿，含 23:00 那根 bar；当天的文件从 01:10Z 起才有。所以 `reports/daily/D.json` 最后写于 D+1 日 00:10Z，只差 01:00:2x 才写的归因行（每天 00:00 那次资金费结算）。这条规则生效（合入并快进主 checkout）之前写的归档，最后写于 D 日 23:10Z，缺 23:00 那根（RESEARCH_LOG 2026-09-28「归档日报缺每天 23:00 那根 bar」一节）。`report daily --check` 在 ALERT 且日报自己已推出（或窗口内推过）时以 3 退出（`REPORT_PAGED`），巡检只记一行 `FAIL report (the report paged this itself)`，不再推同一条；别的非零（没推出去、命令崩了）照旧推，这一格是兜底（2026-10-02 操作者裁定，09-30 系统审查 D2 选项 a）。滑点越线只在与噪声可分辨时推送，即 |读数 − 限| > 2 SE；否则进「风险预算提示」，只在日报里读（同日裁定，D2 选项 b2）。

### 主网一次性审批与停机

本机主网进程启动前使用同一组计划中的运行参数加 `--approval-preview`，
得到候选摘要和合约名单。预览只构造候选，不连接交易所。摘要包含加载的配置、
运行代码、研究报告、成员数据、逐合约名单、账户 API key 的摘要、本金、各档限额和运行模式。
主网审批文件在原有 `profile` 下增加 `approval`，填写一次性 `id`、带时区的
`starts_at` 和 `expires_at`，以及预览返回的 `fingerprint`。账户信息留在本机。
审批在获得写锁后、启动前消耗。同编号再次使用会失败。撤回或更改文件、超出有效期时，
执行层拒绝新增和调档。退出或对账使用明确的主网操作参数，先核对已有订单和仓位。
已有审批缺少以上字段时，需重新核对候选。

`live status --exchange-readback --check` 在 Demo 逐币核对交易所实际档位、账本和有仓档位，
并检查账户模式、实仓限制以及挂单。定时 Demo 巡检启用该读回。
交易所权限、读回失败、实仓超限和账本错误均会使相关验收失败。
UTC 日初使用首两分钟内的 USDT 权益快照，同日重启通过周期记录恢复。
缺少当日快照时，Demo 暂停新增并保留只减仓路径。
Paper 存档若早于收入事件持久化，需要有历史对账证据的独立迁移，
或用新观察轮建立完整账本。旧轮的数据保留供审计。
