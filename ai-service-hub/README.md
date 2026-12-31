# AI Service Hub · 企业 AI 服务平台

第 3～8 章使用这一套完整项目。克隆配套代码仓库后执行 `cd ai-service-hub`，下面的命令都从这里运行。第一次先启动平台，后续章节按问题选择入口。已运行的服务可以继续用。

| 要做的事 | 入口 | 需要什么 |
| --- | --- | --- |
| 从客户工单生成草稿并查阅引用 | [售后工作台](http://127.0.0.1:8310/desk) | 本地模拟平台 |
| 关联一次任务的多笔模型调用 | [Agent 任务](http://127.0.0.1:8310/console#runs) | 本地模拟平台 |
| 从客户投诉判断原因 | [故障工单](http://127.0.0.1:8310/console#incidents) | 内置隔离实验记录 |
| 接入应用、查模型切换和账单、发布手册 | [平台控制台](http://127.0.0.1:8310/console) | Docker Compose，命令行客服另需 uv |
| 选做流式实验，单独观察等待与停止 | `uv run --locked python demo.py` | Python 3.12 和 uv，不依赖 Docker |

## 各章排查入口

| 章节 | 业务问题 | 复查入口 |
| --- | --- | --- |
| 3 | 客服只点了一次，为什么有两次模型尝试？半句回复能算完成吗？ | 「调用记录」、`INC-001`、`INC-002`、`tests/test_platform.py` 的 `test_route_and_replay` 和 `test_abort_releases_only_slot` |
| 4 | 企业 A 和企业 B 问 E17，引用各自哪版手册？ | `/desk`、`POST /v1/retrieve`、`src/hub/knowledge.py`、[检索练习](challenges/retrieval.md) |
| 5 | 客户端重发有没有多扣钱？ | 「用量与账单」、`src/hub/billing.py`、`test_shared_balance`、[账单翻页练习](challenges/paging.md) |
| 6 | 应用被限流还是模型名额已满？缓存能否安全复用？ | `INC-006`、`src/hub/govern.py`、`test_singleflight_and_usage` |
| 7 | 手册已上传，为什么还没切换？ | `INC-007`、`src/hub/jobs.py`、`tests/test_recovery.py` |
| 8 | 多进程运行后，变更是否值得发布？ | `nginx.conf`、`src/hub/deploy.py`、`verify.py`、[主管试用练习](challenges/preview.md) |

先按请求或业务编号查证，再看决定结果的代码。可以用现成用例验证，也可以让 AI 协助补充测试或修改实现。练习的目标是解释证据、复核改动、给出结论。平台的业务代码在 `src/hub/`。文末的流式实验从 `demo.py` 启动，平台也复用其中的启动辅助函数和 `src/ai_hub/` 里的事件格式与模拟回复。

## 用 Docker 启动平台

首次运行准备 Docker Compose。命令行客户端和隔离测试还需要 Python 3.12 与 uv。从旧目录迁移时，不要直接沿用旧路径下的虚拟环境。在新目录执行 `uv sync --locked` 重新准备依赖。Compose 项目名保持 `sunday-hub31`，下列启动命令会沿用已有数据卷。切换章节无需重建数据库。

```bash
docker compose -f docker-compose.yml -f stack.yml build api
docker compose -f docker-compose.yml -f stack.yml up -d --no-build --wait
```

3.1 对照架构图查看两个入口。[售后工作台](http://127.0.0.1:8310/desk)有自己的应用后端，[平台控制台](http://127.0.0.1:8310/console)由网关提供。下列命令供 3.2 等章节单独验证调用方，每条都会在本地演示账本产生新的业务记录。默认命令行应用与工作台分别持有凭据。

```bash
uv run --locked python customer.py
uv run --locked python customer.py --fault 500
uv run --locked python customer.py --fault interrupt
```

默认 `LLM_MODE=mock`。Nginx 监听 8310，反向代理到 FastAPI，两个模拟模型端点走同一个本地 HTTP 服务。数据库和队列实际运行。主模型每个模拟 Token 1 积分，备用模型 2 积分。完整回答上报 32 个 Token。保守预留上限为 128 × 2 积分。应用开销和上游供应商的真实账单不能互推。

如果第一次启动时拉取镜像或依赖失败，看终端中最先失败的下载。端口冲突时先检查 8310、15431、13331、16331。用 `docker compose -f docker-compose.yml -f stack.yml ps` 查看容器状态，用 `docker compose -f docker-compose.yml -f stack.yml logs api worker beat` 查看应用与后台任务。若重建后代理返回 502，先确认 api 健康，再执行 `docker compose -f docker-compose.yml -f stack.yml restart edge` 更新上游地址。

实验结束后停止这套服务。命名卷保留手册、账单和进度。

```bash
docker compose -f docker-compose.yml -f stack.yml down
```

改 Python 代码时也可以只启动中间件，再从宿主机运行平台。请先停止上面的整套服务，以免起两个网关或两份定时任务。

```bash
docker compose up -d --wait
uv run --locked python showcase.py
```

按 Ctrl+C 停止宿主机服务，然后执行 `docker compose down`。该入口使用本机的端口，按终端提示访问。若 8310 已被占用，给 `customer.py` 传入 `--port 实际端口`。默认同时启动 Celery Worker 与 Beat，在 Windows 上优先用容器方式。

## 从工单追到平台账单

打开[售后工作台](http://127.0.0.1:8310/desk)，选择周女士的工单，点击「AI 帮我回复」。生成时可以停止，生成后可以编辑、复制和确认。确认只把草稿、提问、版本号和业务编号保存在当前浏览器的本地存储中，不发送消息。历史生成记录来自平台的会话 API，审计投递完成后才能看到，内容保留模型原稿。

- 对照周女士与蒋先生的 E17 工单。企业 A 核对型号和照片，企业 B 核对生产批次。沈女士的 E26 与 E99 只有部分依据，界面会标明缺少的条目。
- 点击「查看调用与账单」，核对企业、资料版本、请求编号、模型尝试和收费。重新生成使用新业务键。网络错误后，同键重试保留原请求内容和业务键。处理中重试返回 409，完成后回放原结果。
- 在控制台的「调用记录」按应用和日期排查。先看未受理请求和首段时间，再看排队时长和模型尝试。网络建连、排队、等待首段和生成中超时分别标识。SSE 返回 HTTP 200 后仍可能中断，需要检查结束事件和业务状态。
- 在「知识库」点击「对比售后手册」，选择两个就绪版本，运行 20 个问题。评测仅读取本企业本地版本，不修改发布指针。每家企业的两版示例分别有 6 条和 12 条，初次启动时播种在 `handbook` 库。原有 `manual` 留作独立实验。
- 评测的精确率按正确命中的片段数除以所有返回片段数计算，召回率按找全的预期依据数除以预期依据总数计算。每个用例还要求没有多余条目。词组、意图和错误码规则针对这组虚构售后资料，固定用例的通过率不能外推到其他领域或真实语义模型。

容器中的 `desk` 只走平台 HTTP 接口。Nginx 在同一浏览器地址把 `/desk` 请求交给它，平台也可以通过命令行单独接入。工作台只用于本地模拟。两个演示应用 `aftercare-a` 和 `aftercare-b` 分别使用各自企业的共享额度。若轮换它们的密钥，需要同步更新工作台进程的 `HUB_DESK_A_KEY` 或 `HUB_DESK_B_KEY`。宿主机模式下 `showcase.py` 同时挂载工作台路由，仍通过 HTTP 访问平台。

## 一张工单，三种排查方式

### 指定人员试用新版

企业 A 在工作台与控制台中默认使用 `handbook`。在「知识库」载入已发布全文，修改 E17 所需的材料，提交后等到就绪。只勾选「培训主管」与「培训主管二」，点击「按名单试用」。在同一知识库依次切换这两位主管、第三位主管、企业 A 的一线客服与企业 B 的售后人员，查询 E17 并核对版本。第三位主管仍读旧版。试用期间可以撤回或更换名单。全量发布后，换业务键发起新问题再核对引用。

名单只在当前企业及资料库内生效。内置的三位主管使用演示应用身份。自行创建的主管通过成员凭据识别，其权限还要与应用求交集。批量验收用 `tests/test_business.py` 中的 `test_targeted_release`。单纯更换文字不代表重新生成，新的生成操作即使得到同一段文字，也必须重新确认。工作台仅保留本机最后一次确认的版本和关联编号。

另试一下“退货要带什么，退款进度怎么看”和“E17 和 E99 怎么处理，另外能延保吗”。售后手册会按识别出的条款收集多段依据，单独标明未覆盖项。口语映射只覆盖一小组售后表达，独立回归问题与固定 20 题分开统计。

### 售后 Agent 的任务预算

从周女士的工单打开 [Agent 任务](http://127.0.0.1:8310/console#runs)。企业 A 的 `agent-a` 与工作台共享账户。接入方在 `src/hub/agent.py`，通过普通 HTTP 接口识别诉求、查询本地订单和企业手册、核对保修资格，再起草答复。示例只处理这张工单，模型与订单均为模拟，未提交维修申请。

也可以在平台启动后运行下面三次对照，调用会记入当前演示账本。

```bash
uv run --locked python -m hub.agent
uv run --locked python -m hub.agent --budget 256
uv run --locked python -m hub.agent --interrupt
```

默认路由的单次预留上限是 256 积分。一次正常任务有三笔独立的模型调用，各结算 32 积分。任务预算设为 256 时，第一步结算后只剩 224，第二步不能预留。最后一步中断时，前两笔已结算，最后一笔等待回执。自动化测试在得到本地模型回执后连续核对两次，验证总额保持 82 积分。

| 应用接入 | 约定 |
| --- | --- |
| `POST /v1/runs` | 提交 `title`、积分上限 `budget`、Token 上限 `token_limit` 和业务操作上限 `call_limit`，得到 `run_id` |
| `POST /v1/chat/completions` | 在原请求体里附加 `run_id`、`step`。每一步有独立的 `Idempotency-Key`，重试沿用原键和正文 |
| `GET /v1/runs/{run_id}` | 按企业、应用和成员查步骤、各笔业务编号、已扣、冻结和已知用量 |
| `POST /v1/runs/{run_id}/finish` | 提交 `status` 为 `completed`、`cancelled` 或 `failed`，可附加 `reason`。取消阻止后续调用，已经发出的请求继续核对用量 |

任务额度是应用声明的执行边界。企业限额、应用预算、RPM 和 TPM 独立生效。在「企业与应用」可设置按 UTC 自然月统计的共享预算，并给优先应用保留额度。预留按业务开始月份归属，待核对继续占用原月预算。可用余额与月预算的剩余部分都要满足保留条件。优先应用只影响额度分配，模型名额仍按到达顺序调度。订单查询与单独检索未计入模型对话积分。

### 从客户投诉排查

打开 [故障工单](http://127.0.0.1:8310/console#incidents)，选择一张投诉，按需展开记录，写下排除其他原因的依据，再提交判断。两张首段变慢的工单可以相互对照。页面只判定选择的原因，笔记可自行复制。

工单基于[隔离采集的记录](samples/incidents-mock.json)。编号属于临时环境，不能直接在当前企业的账本中查询。重新采集使用 `uv run --locked python verify.py --incidents`，会重建 8 张工单并更新本地报告。现有演示账本不会收到这些请求。

## 独立交付练习

每次在项目外选择一个新目录。生成器只复制配套程序、测试和样例，保留一个需要修复的旧行为，拒绝覆盖已有目录。四个任务可单独运行。

| 任务 | 生成命令 |
| --- | --- |
| [指定主管名单](challenges/preview.md) | `uv run --locked python challenges/start.py preview ../practice-preview` |
| [并发任务预算](challenges/budget.md) | `uv run --locked python challenges/start.py budget ../practice-budget` |
| [口语及复合问题](challenges/retrieval.md) | `uv run --locked python challenges/start.py retrieval ../practice-retrieval` |
| [新增流水时翻页](challenges/paging.md) | `uv run --locked python challenges/start.py paging ../practice-paging` |

进入生成的目录阅读 `README.md`，运行 `uv run --locked python verify.py`。先保留失败记录，完成修改和补充测试后重跑。参考实现始终在原项目。练习可以只运行隔离验收，无需停止原平台。手动启动另一套 Compose 时另行指定四个宿主机端口。

## 异常恢复的判断依据

- 每次请求在参数和业务校验前生成编号。尚未识别应用的拒绝记录只给平台管理员查看。入站记录的 HTTP 状态与业务的最终状态分开。重复业务键只有在应用、成员和请求内容一致时才允许关联原操作。
- 会话按 MySQL 预留时分配的业务顺序读取。事件产生、写入 PostgreSQL 和审计投递完成有各自的时间。升级前已经写入的历史消息保留原有时间排序。
- 文档任务领取独占执行权，执行租约为 90 秒，正常运行时每 20 秒续期。向量计算每 8 段保存一个检查点，重试只补未完成的批次。完成后清理检查点。外部服务已执行但进程尚未保存结果时，最后一个批次仍可能重复执行。供应商费用以实际账单为准。

## 接入应用

本机示例的 `base_url` 为 `http://127.0.0.1:8310/v1`。应用后端携带 `Authorization: Bearer demo-support`。销售用 `demo-sales`，企业 B 用 `demo-service`，企业 A 的试用账号用 `demo-trainer`、`demo-trainer2` 和 `demo-trainer3`。平台通过凭据确认企业与应用。控制台「企业与应用」还能发新密钥，生成后当场复制。只有本地实验才使用明文预置值。

| 接口 | 约定 |
| --- | --- |
| `POST /v1/chat/completions` | `model` 使用应用已获授权的逻辑名称，默认 `smart-chat`，`messages` 支持 system、user、assistant 纯文本消息。最后一条必须是 user。支持普通 JSON 和 `stream=true` 的 SSE。可传 `library`、`max_tokens`、`temperature`、`knowledge`、`use_cache` 和 `thread`。 |
| `GET /v1/requests/{rid}` | 查本应用的业务结果。用响应头 `X-Operation-ID`，同键重发会沿用。每次入站请求的 `X-Request-ID` 独立生成。 |
| `POST /v1/retrieve` | 传 `{"library":"handbook","query":"E17 怎么处理？"}`，按凭据解析生效版本。返回来源和片段，无权访问售后手册的应用返回 403。 |
| `GET /v1/threads/{thread}` | 传入 thread 的完整问答经 Outbox 异步进入历史。调用方自行把需要的历史放进下次 messages。 |
| `GET /metrics` | Prometheus 文本指标，观察结束原因、**收尾当时**的账务状态与首段耗时。最终结算要查账本。 |

同一操作的重试应携带相同 `Idempotency-Key`。同企业同键换应用或换参数返回 409，进行中也返回 409。重新生成使用新键。网络已经收到响应头之后仍可能中断，检查错误事件和结束标记。支持常见 Chat Completions 文本请求子集，不支持工具调用、图片或完整 Agent 协议。应用自有后端应保存密钥。

## 按场景检查

1. 在「在线体验」保留默认问题，关闭知识和缓存，分别选择正常、主模型接单前拒绝、第一句后中断。对照[客服脚本结果](samples/customer-mock.txt)和[浏览器四次业务详情](samples/showcase-mock.json)。两组分别运行，编号不同。浏览器第四次是在第二句延迟时点击停止。文件里的 records 和 after 取自同一批编号，按前后两次查询分组。
2. 「主模型接单前拒绝」额外返回实验约定的 `X-Accepted: no`。单靠 500 无法判断可重试。连续 3 次服务故障会暂停主模型 8 秒，冷却时请求直接走备用。重复实验前先等冷却结束并让主模型正常完成一笔。429 触发本次切换，单独处理。
3. 选择「暂停投递审计」，结算后查看详情。到「用量与账单」点「核对回执并补投审计」，再查相同编号。中断用量在取得模拟回执后才入账。选择「完整回答但缺用量」会刻意不留回执，即使点核对也仍会冻结。模拟自动核对间隔 60 秒，审计任务间隔 5 秒。
4. 「知识库」分别切换企业 A 的客服助手、企业 B 的售后助手、企业 A 的销售助手，查 E17。文本手册每行一个条目。上传新版时可选模拟失败，重试耗尽后修复并重放。就绪后勾选两位主管并点「按名单试用」，拿企业 A 的客服助手、选中与未选中的主管对照，再点「全量发布」。只有新提问使用新版，旧业务键回放保留原结果。切换后再测一次开启缓存的知识问答。
5. 「实验中心」同时发出三次相同提问，检验缓存与回源次数。Redis Lua 在 60 秒窗口内检查企业和应用两层 RPM、TPM。命中缓存仍计请求次数，免推理费用。课堂版跨措辞复用仅覆盖三条人工确认的工作时间问法。手册问题按版本和应用精确隔离。
6. 不要在演示账户上手动清空余额。运行 `uv run --locked python verify.py`，脚本新建临时 Compose 项目并只清理自己的容器和卷。在独立账户内验证最后一份预留额度、同键重试、单名额断连、缓存、灰度发布、重复投递和限流。

## 平台管理与排查

从 [平台控制台](http://127.0.0.1:8310/console) 进入。默认使用本地管理员，所有账本以整数积分计。三个数据服务、模拟上游、网关、售后工作台、Worker、Beat、Nginx 各用独立容器。升级已有项目时保留命名卷，启动时由 API 执行两套 Alembic 迁移。首次升级前建议备份两库。

| 要验证的行为 | 操作与检查 |
| --- | --- |
| 重发不会再扣费 | 企业 A 的客服选择「主模型接单前拒绝 · 500」，生成后点「同键重发」。默认配置下应看到两次客户端请求、两次模型尝试、一笔结算。展开入站记录，复制任一请求编号到「调用记录」复查。处理中或请求参数不一致的重发会得到 409。 |
| 权限按企业、应用和成员取交集 | 在「企业与应用」创建应用，授予资料库读取权限并勾选强制成员凭据。增加员工，使用应用密钥和成员密钥访问。企业管理员凭据还能用于「身份」切换。租户管理员可以管理本企业全部应用和资料，不能发布全局路由或人工调账。 |
| 切换供应商时计价可追溯 | 在「模型管理」配置顺序、按输入输出单价之和排序或按最近一次成功首段耗时排序。按新名称保存即可增加逻辑模型，例如 `fast-chat`。在应用的可调用模型列表中授权后，从「在线体验」选择它。发布新版本时，已开始的调用沿用原配置。 |
| 知识更新不影响线上回答 | 工作台使用 `handbook`，兼容旧调用的 API 默认值是 `manual`。选择文件预览，按需编辑正文再提交。每次提交会生成该库的一份完整新版本。先让主管试用，再全量发布。上传失败可重放。使用「运行 5 个用例」对照默认手册的预期，检查两码覆盖与无依据的拒答。 |
| 模型没有上报用量 | 「完整回答但缺用量」会留下待核对账单。可查回执后人工填写凭证与积分，范围为 0 至该笔冻结额，确认后保留调整记录。模拟中断产生的回执由定时任务处理。真实上游缺失回执时需要人工核实。 |
| 请求排队或文档卡住 | 在「模型管理」看模型并发、排队和冷却，在「数据概览」看等待领取的任务、未投递审计与最近两类定时任务的执行情况。页面数据按刷新时点读取，队列长度不含在途任务。 |

应用密钥用 `Authorization: Bearer …`，成员用 `X-Member-Key`。通过 `GET /v1/identity` 检查当前身份。新密钥创建时只返回一次，页面刷新后需重新提供。轮换可指定 1 至 365 天有效期。预算按该应用累计已扣积分加未结预留判断。企业共享余额与应用预算同时生效。采购成本是管理员配置的输入、输出微元单价乘以已知用量，默认单价为零。积分与采购成本分别统计，缺失用量不会按零用量自动解冻。

文档支持 UTF-8 TXT、Markdown、可提取文字的 PDF 及 DOCX。限制为 4 MB、4 万字，PDF 最多 80 页，未接入扫描件识别。按非空行切分，超过 800 字继续切片。检索按库和版本限定范围，合并全文与向量排名，再核对错误码或文本依据。传入 `{"query":"E17 和 E26","library":"manual","debug":true}` 可查看候选排名、是否采用和缺失码。默认本地向量仅用于验证检索流程。五条用例只检查内置手册，更换内容后需要重新审视预期。

## 真实服务接入

完整平台的入口为 `showcase.py`。默认整套 Compose 配置固定为 `LLM_MODE=mock`。使用真实供应商前，另建一套数据服务，避免与模拟环境共用数据。下面的命令在本机为真实模式分配独立的容器、卷与端口。数据库口令沿用本机示例，仅供回环地址下的开发验证。

```bash
export PG_PORT=25432 MYSQL_PORT=23306 REDIS_PORT=26379
docker compose -p hub-real-local -f docker-compose.yml up -d --wait
export HUB_PG="postgresql+asyncpg://hub:classroom@127.0.0.1:$PG_PORT/hub"
export HUB_MYSQL="mysql+aiomysql://hub:classroom@127.0.0.1:$MYSQL_PORT/hub?charset=utf8mb4"
export HUB_REDIS="redis://127.0.0.1:$REDIS_PORT"
```

使用进程环境或本机密钥管理器注入至少 24 个字符的随机 `HUB_ADMIN_TOKEN`、所选供应商的 `HUB_LLM_DEEPSEEK` 或 `HUB_LLM_GLM`。不要把密钥写进仓库、命令历史或页面地址。然后执行下面的命令。

```bash
LLM_MODE=real uv run --locked python showcase.py --port 8311
```

在 [真实模式控制台](http://127.0.0.1:8311/console) 输入平台管理员凭据，开通企业并创建应用。默认逻辑模型的目标是 DeepSeek。只配置 GLM 时，请先在「模型管理」把供应商改为 `glm`，实际模型名按账户已开通的模型填写。「查询模型列表」检查供应商的 `GET /models`，部分兼容服务不提供该路径。自建兼容端点需由部署者配置 `HUB_ENDPOINTS`，例如 `{"internal":"https://models.example.org/v1"}`，并单独注入 `HUB_LLM_INTERNAL`。基地址需使用 HTTPS。

真实模式会把问题和选中的资料发送到供应商，可能产生费用。请求使用流式 Chat Completions 文本子集与用量事件。连接建立前失败时允许按策略切换。普通 500、读超时、中途断流等结果不明的情况，不自动重发付费请求。开启 `HUB_EMBEDDING=embedding-3` 后，新上传版本的文档和检索问题会送到 GLM 生成向量，旧版本保留原编码器。向量调用不计入对话账单，需单独关注供应商费用。适配可对照 [DeepSeek 对话接口](https://api-docs.deepseek.com/api/create-chat-completion/) 和 [GLM Embedding-3](https://docs.bigmodel.cn/cn/guide/models/embedding/embedding-3)。

也可独立运行 `LLM_MODE=real uv run --locked python -m hub.probe deepseek`，仅查询模型列表。将供应商名称换成 `glm` 可切换服务。只有显式追加 `--send 已开通的模型名` 才会发送一次可能收费的短对话。探测工具直连供应商，不走平台账本，也不会输出凭据或回答内容。

真实对话路径只用本地 HTTPX 替身测试。没有用真实凭据验证外部连通性、模型质量或供应商账单。本项目保留本机管理入口，不提供公网账户、支付、密钥托管或全链路资金对账服务。

## 隔离验收

```bash
uv run --locked python verify.py
uv run --locked python verify.py --drills
uv run --locked python verify.py --load
uv run --locked python verify.py --compare
```

脚本自动分配随机端口、独立 Compose 项目与卷，结束时清理本次项目。演练、压测和对照实验可以合并执行。它们使用 `LLM_MODE=mock` 和真实的 Nginx、API、模型容器、Worker、Beat、PostgreSQL、MySQL、Redis。浏览器中的单次故障和并发按钮会使用当前应用的演示额度。实验中心只读取上次成功生成的[隔离故障记录](samples/drills-mock.json)，不会通过页面停止容器。

- 网关演练让一笔操作等待名额，另一笔已尝试发送，随后强制退出网关。重启后触发恢复，分别检查释放和待核对。为节省等待时间，脚本推进冻结截止时间并清理本轮模拟占位。
- 文档处理达到 25% 时强制停止 Worker，提前推进执行租约和派发截止时间，等待 Beat 重新派发。正常派发租期为 90 秒，定时检查间隔为 10 秒。重复派发通过版本行锁与状态检查防止重复切片。
- 停止 PostgreSQL 后，普通对话仍能在 MySQL 完成结算，检索与依赖 PostgreSQL 的操作受限。恢复后检查审计补投和结算笔数。停止 Redis 时，新的推理请求应在冻结前返回 503。
- 正常运行时每分钟检查一次过期操作和本地模拟回执。预留超过五分钟，只有明确未派发的记录才自动释放。旧版记录缺少发送证据时转入待核对。演练验证列出的故障窗口，无法证明所有崩溃时序下的资金一致性。

### 规模、重载和浏览器

以下命令按需运行。规模实验会使用额外的 CPU、内存与临时磁盘，默认验收不生成大表。

```bash
uv run --locked python verify.py --scale 10000
uv run --locked python verify.py --scale 1000000
uv run --locked python verify.py --deploy
uv run --locked --with playwright==1.66.1 playwright install chromium
uv run --locked python verify.py --browser
```

- `--scale` 的上限可选 10000、100000、1000000。MySQL 临时表只保留应用、顺序号和费用，按已有上一页游标取 20 条，再与深分页逐条比对。每条 SQL 先预热一次，再取三次往返的中位数。本轮百万行实验分别为 1.389 ms 和 274.613 ms。单次查询未计入获取游标或控制台聚合的成本。当前列表翻页使用顺序号游标，切换条件后重置。
- PostgreSQL 按流水规模的十分之一生成 32 维向量，分配给十个企业。十万条记录的同一个查询中，`hnsw.ef_search` 设为 40 和 300 均找回十条本企业记录，其中与精确前十重合的分别是九条和十条。查看[执行计划与原始数据](samples/scale-mock.json)确认优化器的实际选择。随机向量不衡量客服语义质量。
- `--deploy` 在独立容器中使用 Gunicorn 和两个 Uvicorn Worker。每个网关进程对每个数据库最多占用三个连接，正常时网关合计每库六个，重载时新旧进程可能短时并存。还要另计 Celery、模拟供应商及管理连接。首段到达后发送 HUP，确认流收到结束标记、两个 PID 均已更换，Prometheus 汇总的收尾计数只增加一次。[重载记录](samples/reload-mock.json)仅验证该时序。默认演示使用单进程，若需要在模拟容器复查多进程，可在启动前设置 `HUB_WORKERS=2`。
- 同轮会采集[八笔并发请求的不同问题分布](samples/mix-mock.json)和[大小文档混合提交](samples/documents-mock.json)。每组从冷缓存开始，全部相同、四种问题、全部不同、跨两个企业同问对应的模型尝试分别为 1、4、8、2 次。两名 Celery 执行进程共享文档队列，本轮 900 行、700 行和 1 行文档从发起到观察到就绪分别为 1661、1522、2567 ms。进度按轮询采集，模拟 Worker 包含人为等待。可据此检查小任务等待大任务的情况。
- `--browser` 在全新的浏览器上下文中操作临时服务，检查相同文字的再次确认、刷新、跨条款检索、任务预算与取消、工单判断和两种屏幕宽度。已有 Chromium 时可用 `HUB_CHROMIUM` 指向可执行文件，省去浏览器安装。平台运行本身无需 Playwright。

这些报告均来自 `LLM_MODE=mock`。重跑会替换相应的本地报告，下面的采样数值只是一次记录。

## 分段耗时与压测

平台使用 Redis 管理并发名额和熔断状态。排队时保持初次到达次序，每次轮询续四秒存活标记。执行名额在正常结束或断开时释放，意外退出后至多保留 130 秒。首段时间只计非空回复。页面里的服务端计时和浏览器计时起止点不同，同键回放显示的服务端耗时属于原始操作。

### 并发名额与相同请求合并

用 `uv run --locked python verify.py --compare` 在隔离环境运行，或者与 `--drills --load` 合并。平台管理员可以在「实验中心」查看上一次成功生成的[原始报告](samples/comparison-mock.json)。临时环境的业务编号用于核对该轮报告，环境清理后无法从主账本查询。

本次 `LLM_MODE=mock` 使用首段等待 130 ms、段间隔 170 ms，每组 3 轮，每轮同时发起 8 笔不同业务键的请求。轮内问题相同，轮间换题，缓存从冷启动。完整响应时间从调用方开始请求算到收到全部 SSE 内容，P95 使用最近秩法。

| 方案 | 业务操作 | 模型尝试 | 缓存命中 | 积分 | 完整响应 P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 单名额 | 24 | 24 | 0 | 768 | 2700 ms |
| 三个名额 | 24 | 24 | 0 | 768 | 1063 ms |
| 三个名额，合并相同请求并缓存 | 24 | 3 | 21 | 96 | 435 ms |

上表是一次固定重复问题实验。查阅分段耗时时，缓存等待与模型排队是两个不同阶段。真实流量中的重复率、模型延迟和最后一批到达时间都会影响结果。

本轮独立 Locust 验收中，[3 人持续 60 秒](samples/locust-steady-current-mock_stats.csv) 完成 175 笔，完整响应 P95 为 590 ms。[15 人突发 15 秒](samples/locust-burst-current-mock_stats.csv) 完成 99 笔，P95 为 2100 ms。两轮失败均为零。重跑后以报告文件为准。

### 历史对照与运行采样

用 Locust 2.48.0 经过 Nginx 检查每个响应的正文和结束标记。单次操作关闭缓存，模拟首段等待 150 毫秒、段间隔 300 毫秒，用户每次完成后等待 0.5 秒。上游并发名额为 3，压测专用账户临时提高 RPM、TPM 和余额，以便观察排队。以下为同一台机器上各一次运行的完整响应时间，不能据此推算生产容量或真实模型延迟。

| 实验 | 版本 | 完成请求 | 失败 | P50 | P95 |
| --- | --- | ---: | ---: | ---: | ---: |
| 3 人持续 60 秒 | [争抢名额](samples/locust-steady-before-fifo-mock.csv) | 174 | 0 | 500 ms | 570 ms |
| 3 人持续 60 秒 | [有序排队](samples/locust-steady-mock_stats.csv) | 174 | 0 | 500 ms | 680 ms |
| 15 人突发 15 秒 | [争抢名额](samples/locust-burst-before-fifo-mock.csv) | 99 | 0 | 1500 ms | 4100 ms |
| 15 人突发 15 秒 | [有序排队](samples/locust-burst-mock_stats.csv) | 96 | 0 | 2000 ms | 2200 ms |

本次突发测试中，有序排队让 P95 从 4100 ms 降到了 2200 ms，同时中位数从 1500 ms 升至 2000 ms，完成请求数从 99 变为 96。持续测试的 P95 也有上升。优先保证早到的请求有机会先被处理，需要同时看尾部耗时、典型耗时和吞吐量。机器上还有其他本地任务，两组数据只用于观察现象。这四份历史快照保留不变。当前版本重跑后会更新名称中带有 current 的两份 CSV。

本次升级后，在 `LLM_MODE=mock` 下用 `docker stats --no-stream` 采样一次，MySQL、PostgreSQL 和 Redis 分别为 193.2、57.28 和 20.14 MiB，合计约 271 MiB。售后工作台、API、模拟服务、Worker、Beat 和 Nginx 另占约 527 MiB。该数据为本机未压测时的单次采样，峰值需单独测量。

## 选做实验，单独观察流式响应与停止

打开验证台，请 AI 帮客服拟两句话。试着调慢第一句、拉长两句之间的间隔，再在第一句之后点停止。默认使用 `LLM_MODE=mock`，模型由本机模拟，无需 API Key、数据库、Docker 或前端构建工具。

### 启动

准备 Python 3.12 和 uv。在当前项目目录执行。

```bash
uv sync --locked
uv run --locked python demo.py
```

打开终端提示的 [验证台](http://127.0.0.1:8301/console)。默认端口为 8301，被占用时会自动换用空闲端口，以终端打印的完整地址为准。平台的默认端口是 8310，两个服务的 `/console` 页面用途不同。保持终端运行，实验结束后按 Ctrl+C 同时关闭两个服务。

如果以前设置过 `LLM_MODE`，先确认页面显示「本地模拟」。macOS 和 Linux 可用 `LLM_MODE=mock uv run --locked python demo.py` 显式指定。PowerShell 可先执行 `$env:LLM_MODE = "mock"` 再启动。

### 四组对照

保留输入框里的 E17 示例，选择「无故障」。每次结束后再调滑块。手机上「模拟设置」在计时图下方。

| 次数 | 首段等待 | 两段间隔 | 操作 |
| --- | --- | --- | --- |
| 1 | 0.6 秒 | 1.2 秒 | 等两句都出现，记下收到首段和回答完成的时间。 |
| 2 | 3 秒 | 1.2 秒 | 对照第 1 次，看看黄色的部分怎么变。 |
| 3 | 0.6 秒 | 4 秒 | 先恢复默认，调长两段间隔。跟第 1 次比，第一句也变慢了吗？ |
| 4 | 0.6 秒 | 4 秒 | 第一句到了就点「停止生成」。观察第三个时点的标签和页面保留了几句话。 |

浏览器用 [performance.now()](https://developer.mozilla.org/en-US/docs/Web/API/Performance/now) 计时，从调用 `fetch` 前算起。黄色表示等第一段正文，绿色表示收到首段后到完成、停止或报错的时间。首段前点停止，「收到首段」显示横线。页面只保留最近 5 次记录，刷新会清空。

[正文配图的四次实测记录](samples/console-mock.json) 来自本地浏览器。每笔的 `request` 是发出的 JSON，`first` 和 `end` 分别是收到首段和本次结束时的相对毫秒数，`last` 标明最后一个时点的含义。实际耗时还包括本地请求和处理开销，不要求每台电脑跑出相同的数字。

还可以选「第一句后中断」，这次让模型服务提前结束响应。比较页面上的「未完成」和自己点停止时的「已停止」。429 和 500 则由模拟服务在生成前返回。错误信息来自网关转发的事件。停止按钮会调用 [AbortController.abort()](https://developer.mozilla.org/en-US/docs/Web/API/AbortController/abort)，页面本身无法证明供应商何时结束计算或停止计费。

### 顺着提问读代码

- `demo.py` 在同一进程内启动两个本机 HTTP 服务。网关和模拟模型分开监听端口，HTTPX 客户端供网关请求共用。
- `src/ai_hub/console.html` 是完整验证台。提交表单时发一次 `POST /v1/chat/completions`，`readReply()` 连续解码，收到完整事件就追加文字。
- `src/ai_hub/app.py` 的 `chat()` 返回流式响应，`forward()` 从模型读取一段就转发一段。`src/ai_hub/chat.py` 约定实验使用的一条用户消息和单行 SSE 数据格式。
- `src/ai_hub/providers.py` 定义流式调用协议 `LLMProvider`。本地模式下，`MockProvider` 把提问和本次模拟参数发到另一个端口的 `/generate`。
- `src/ai_hub/mock.py` 里的两次等待分别由 `mock_ttft_ms` 和 `mock_chunk_ms` 控制。两句正文固定，改问题也不会改变回答。尚未接入企业手册或账户。

## 轻量网关的真实模型对照

下列操作会把消息发送到 DeepSeek，可能产生费用。只在自己的电脑上运行，不要公开端口。先在启动进程可见的环境中安全设置 `DEEPSEEK_API_KEY`，不要把密钥写进代码、命令历史或项目文件。停止正在运行的模拟服务后，在项目目录执行。

```bash
LLM_MODE=real uv run --locked python demo.py
```

Windows PowerShell 可先设 `$env:LLM_MODE = "real"`，再执行 `uv run --locked python demo.py`。实验结束后将模式改回 `mock`。真实模式隐藏模拟设置，页面会在发送前要求确认。仅使用无敏感内容的练习提问。

轻量实验按 2026-12-25 的 [DeepSeek 调用说明](https://api-docs.deepseek.com/)和[流式对话格式](https://api-docs.deepseek.com/api/create-chat-completion/)实现适配。自动化测试用 HTTPX 本地替身核对请求和流式解析，不会发起付费调用。

## 验证

在项目目录执行。

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pyright
uv run --locked pytest -q
```

`tests/test_gateway.py` 里有一项测试让模拟上游等通知，直到客户端读到第一句才允许发送第二句。如果把网关改成等整份回答再返回，测试就会超时。其余用例还会检查中途关闭后能否继续提问、缺少结束标记、上游报错以及并发请求之间的设置隔离。

## 接口与版本核对

2026-12-28 以本目录的 `uv.lock` 和本机实跑为准。启动流程参考 [Compose 启动顺序](https://docs.docker.com/compose/how-tos/startup-order/)和 [uv 锁定依赖](https://docs.astral.sh/uv/concepts/projects/sync/)。转发过程可对照 [HTTPX 异步流](https://www.python-httpx.org/async/)、[Nginx 代理缓冲](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_buffering)与 [Chat Completions 接口](https://platform.openai.com/docs/api-reference/chat/create)。`smart-chat` 和 `X-Accepted` 是本项目约定。重试前提可对照 [HTTP 幂等语义](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2)。

工程实现参考 [SQLAlchemy 异步引擎](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)、[MySQL 锁定读](https://dev.mysql.com/doc/refman/8.0/en/innodb-locking-reads.html)、[pgvector](https://github.com/pgvector/pgvector)、[Redis Lua](https://redis.io/docs/latest/develop/programmability/eval-intro/) 和 [Celery Redis 配置](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)。
