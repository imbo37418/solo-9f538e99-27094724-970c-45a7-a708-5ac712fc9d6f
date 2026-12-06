# 共享构建缓存(CI 前端资源包 + 发布组回执)

Flask + SQLite 的共享构建缓存:工作器按缓存键领回执、凭回执交 ZIP 包,
服务端计算 SHA-256;同轮出现不同摘要即隔离该键,维护者可开一轮复验,
两台不同工作器交出相同摘要后才恢复下载。

在此之上新增**前端发布流水线的组回执**:发布清单一次填 **2～8 个缓存键及各自
SHA-256**,只有各键在同一事务时点全部命中且摘要吻合,才签发**一张组回执**;
凭它可逐个取回运行时代码与配套资源包,装配前可查验整组;任一成员被隔离或
换轮,整组回执立即作废(复验后即使恢复原摘要也必须重新领用)。单键下载、
单键查询与维护者复验入口全部保留。

## 启动

```bash
docker compose up --build        # 监听 8000 端口,数据存 named volume cache-data:/data
# 本地直跑(需先 pip install -r app/requirements.txt)
python3 app/app.py               # 默认 DB_PATH=/data/cache.db;若 /data 不可写
                                 # (非容器、非 root)会自动回退到仓库根目录 cache.db
```

环境变量:`MAINTAINER_TOKEN`(复验接口令牌,默认 `dev-token`)、
`DB_PATH`(默认 `/data/cache.db`)、`PORT`(默认 `8000`)。

## 组回执语义(本次新增)

**发布清单**:`items` 为 2～8 项 `{cache_key, sha256}`;`sha256` 必须是
64 位十六进制(大小写均可,服务端归一为小写);清单内 `cache_key` 不可重复。

**同一时点签发**:领用在单个 `BEGIN IMMEDIATE` 事务内逐个读取 `keys` 表,
形成一致快照。每个成员都必须 `state=available` 且当前摘要与清单一致;
通过后把 `{cache_key, sha256, round}` 快照写入 `group_receipts` 并返回
一个组回执 token。任一成员不满足则 HTTP 409、**不签发回执**,响应
`failures[]` 逐项列出问题键与原因码:

| reason | 含义 |
|---|---|
| `missing` | 该键从未有包(`keys` 表无行) |
| `empty` | 键已建但首包未确认 |
| `quarantined` | 同轮摘要冲突,已隔离 |
| `reverifying` | 维护者已开复验轮,恢复中 |
| `digest_mismatch` | 当前已确认摘要与清单填写不符(回显 `actual_sha256`) |

**整组查验**:`GET /api/group-receipts/<token>` 实时重算每个成员的有效性,
返回 `valid` 与逐成员明细。成员有效的判定是三者同时成立:
`state=available` **且** `当前 round == 领用快照 round` **且**
`当前 digest == 领用摘要`。因此:

- 成员被隔离(`available → quarantined`,摘要清空)→ 整组失效,原因
  `quarantined`;
- 维护者开复验使 `round+1`(`换轮`)→ 整组失效,原因 `rotated`;
- 复验中 / 复验后即便两台工作器交回**原摘要**、键恢复 `available`,
  因为轮次已从快照轮次前进,旧回执仍是 `rotated`、**不会复活**;
- 必须用同清单(或新清单)重新 `POST /api/group-receipts` 领用新回执,
  新回执快照记录当前轮次后才恢复取包。

**凭回执逐个取包**:`GET /api/group-receipts/<token>/download/<cache_key>`
先确认该键属于本清单,再做整组校验;整组有效才按快照
`(round, digest)` 取出对应 ZIP 包流式下载(文件名
`group-<key>-<digest12>.zip`,回包 SHA-256 即清单摘要)。整组失效时
对**任何**成员(包括当时未出事的健康成员)都返回 409
`reason=group_void` 并附带全部失败成员;未知 token / 非清单成员返回 404。

回执有效性是**实时计算**的,没有额外撤销表——状态机一旦迁移,所有旧组回执
在下一次查验/下载时自然作废,不存在撤销不同步的窗口。各张组回执相互独立,
一张组作废不影响其他组,也不影响 `/download/<key>` 的单键下载。

## 实现

**数据模型(SQLite,WAL)**
- `keys`:cache_key、轮次 round、状态(`empty`/`available`/`quarantined`/`reverifying`)、已确认摘要。
- `receipts`:单键**上传**回执 token,绑定 (cache_key, worker_id, round);上传时校验未消费且轮次匹配。
- `bundles`:资源包 BLOB + 摘要 + 工作器 + 轮次。
- `group_receipts`:**组回执** token 主键 + `manifest` JSON
  (`[{cache_key, sha256, round}]` 领用快照) + 创建时间。

**单键状态机(每个缓存键,保持不变)**
- 第 1 轮(常规):首包确认摘要即可下载;同轮再收到不同摘要 → `quarantined`,下载与查询命中立即停止。
- 复验轮(≥2):维护者 `POST /api/keys/<key>/reverify`(需令牌)开新轮,旧上传回执因轮次不匹配全部失效;
  同一摘要集齐 **2 台不同工作器**(`COUNT(DISTINCT worker_id)`)才恢复 `available`;
  恢复后同轮再遇不同摘要会再次隔离,可再开一轮复验。
- 上传全程在 `BEGIN IMMEDIATE` 事务内完成,回执校验、落包、状态迁移原子提交。

**接口**
| 方法/路径 | 说明 |
|---|---|
| `POST /api/group-receipts` | **组清单领用**:`{items:[{cache_key,sha256}×2..8]}` → 200 `{group_receipt, members[{cache_key,sha256,round}]}`;不满足 → 409 `{failures[]}`;格式错 → 400 |
| `GET /api/group-receipts/<token>` | **查验整组**:→ `{valid, members[{cache_key,ok,reason,snapshot_round,current,download_url}], failures[]}`;未知 token 404 |
| `GET /api/group-receipts/<token>/download/<cache_key>` | **凭组回执取单个成员包**(ZIP);整组失效 409 `reason=group_void`;非成员/未知回执 404 |
| `POST /api/receipts` | 单键上传回执 `{cache_key, worker_id}` → 回执 token 与所属轮次(原入口保留) |
| `POST /api/upload` | multipart:`receipt` + `bundle`(ZIP)→ 服务端算 SHA-256 |
| `GET /api/keys/<key>` | 单键查询;`?wait=N`(≤30s)在复验期间限时等待,否则立即返回未命中 |
| `GET /api/keys` | 全部键状态 + 最近上传(供页面轮询与"预填清单") |
| `GET /download/<key>` | **单键下载**:仅 `available` 可下,否则 409 + 未命中原因(保留) |
| `POST /api/keys/<key>/reverify` | 维护者开复验(头 `X-Maintainer-Token` 或表单/JSON `token`)(保留) |

**网页** `GET /`(原页面扩展,`app/templates/index.html`):
- 顶部状态表(3s 自动刷新,含状态、轮次、摘要、未命中原因、**单键下载**链接);
- 新增「发布清单 · 组回执」区:2～8 行动态编辑(键 + 64 位 SHA-256,
  可增删行、前端校验数量/格式/重复)、「从上方状态表预填可用键」一键带入
  当前 `available` 键及其摘要、「领用组回执」;成功显示 token(可复制)并
  自动查验、列出每个成员的「凭回执下载该包」链接;失败用表格列出每个未命中/
  摘要不符的键及原因;「查验整组是否有效」按成员展示状态/轮次/摘要与
  `rotated` 等原因,有效时给出逐包下载链接、失效时全部标阻断;
- 原有的单键领回执、交 ZIP、按键查询(可设等待)、维护者开复验四个表单原样保留。

## 实测

测试仅用 Python 标准库(各脚本自动起临时 SQLite 库与随机端口服务,跑完清理):

- `python3 scripts/selftest.py` —— 原单键状态机套件:**44 项检查全部通过**
  (首包下载、同轮冲突隔离、错误令牌 403、旧回执 stale、复验等待唤醒、
  双工作器一致摘要恢复、再次隔离与第二轮复验、回执一次性等)。
- `python3 scripts/group_selftest.py` —— 新增组回执套件:**156 项检查全部通过**,覆盖:
  - 清单 0/1/9 键、非法 SHA、重复键、空键、非列表均 400;大写摘要被接受并归一;
  - 清单中混有摘要错误/未知键时 409 且 `failures` 逐项给出
    `digest_mismatch`(含实际摘要)/`missing`,且不签发回执;
  - 2 键正常领用 → 查验 valid → 逐包下载回算 SHA-256 全部一致,下载文件名含组前缀;
  - 未知组回执/未知下载 token/非清单成员均 404;8 键上限清单签发并 8 包全部取对;
  - 领用时刻成员处于 `reverifying` → 409 `reason=reverifying`;
  - 隔离一个成员后旧回执查验 invalid(`quarantined`),用旧回执下载**健康的
    另一成员**也 409 `group_void` 且 failures 带被隔离键;单键
    `/download/<健康键>` 仍 200、隔离键仍 409;无关的其他组回执不受影响;
  - 错误维护令牌 403;正确令牌开第 2 轮复验;两台不同工作器交回**原摘要**后
    恢复 `available`(round=2、digest 为原摘要),单键下载内容一致;
  - 此时旧组回执仍 invalid,被复验成员原因是 **`rotated`**(快照 r1 vs 当前
    r2,且期望摘要==当前摘要),旧回执对两个成员的下载均 409;
  - 同清单重新领用得到新回执(快照轮次 ui=2/runtime=1),查验 valid,两包
    回算摘要均为原摘要;
  - `GET /` 200 且页面含全部组功能标记与原有单键入口标记;内联 JS 通过
    `node --check` 语法校验。

另做了一次**真实 curl 演练**(临时库 + 8011 端口 + 真实 HTTP,脚本逻辑与
上述断言一致):正常领用 T1 → 查验 `valid=True` → 两包下载回算摘要与清单
完全一致(`runtime 04bc1697…3fdd`、`ui a0977bb6…c430`);冲突上传后
`drill-ui=quarantined`,旧回执下载健康成员返回
`409 reason=group_void`;复验并以两台工作器恢复原摘要后,旧回执查验输出
`reason=rotated | 快照轮次 1 当前轮次 2 | 期望摘要==当前摘要: True`,
旧回执两次下载均 HTTP 409;重新领用 T2 后 `valid=True`,两包下载摘要分别回到
`04bc1697…` 与 `a0977bb6…`。`GET /` 返回 200(约 15 KB)。

> 本交付环境**没有 docker / docker compose 可执行文件,也无 root**,因此
> `docker compose up --build` 未在本机实跑;已校验 `docker-compose.yml`
> 可被 YAML 解析、服务/端口/卷/环境变量与 `Dockerfile` 路径
> (`COPY app/requirements.txt`、`COPY app/ .`、`CMD ["python","app.py"]`)
> 一致,并在 Python 3.11 + Flask 3.1.3(`requirements.txt` 约束
> `flask>=3.0,<4`,镜像为 python:3.12-slim)下用同一套代码完成全部
> 接口与页面验证。建议在有 Docker 的机器上执行一次
> `docker compose up --build` 并验证 named volume 持久化。

## 待补项

- **Docker 实机验证**:本环境无 Docker 守护进程且无 root,compose 仅做了
  YAML/路径静态校验与同栈直跑;交付后需在 Docker 环境验证构建、8000 端口与
  `cache-data` 卷持久化(含旧库自动加 `group_receipts` 表的迁移)。
- **浏览器实测**:页面内联 JS 仅通过 `node --check` 与接口级 E2E,未在真实
  浏览器点击(环境无 Chromium/Firefox);建议人工过一遍动态行增删、预填、
  失败表渲染与复制 token。
- **生产化**:组回执与下载目前是无认证 bearer token(与既有单键下载一致),
  上线需加统一认证/授权、HTTPS、限流与审计;组回执暂无 TTL/主动吊销列表
  (作废靠状态实时判定,已满足语义,但长期有效 token 可加过期与管理页)。
- **装配环节**:服务端只提供"逐包下载 + 整组查验",不做服务端合并装配/
  整组 ZIP;包体仍存 SQLite BLOB(256 MiB 请求上限),大批量/大文件应改
  对象存储、SQLite 只存元数据,并补分片、断点续传与旧轮次包清理。
- 组领用为即时快照判定,不支持清单等待/预约;可增加组回执列表与作废原因
  审计页,以及复验轮内多摘要并存时的冲突告警明细(原有多数一致逻辑未变)。
