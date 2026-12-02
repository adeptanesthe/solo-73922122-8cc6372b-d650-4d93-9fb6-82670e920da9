# 单只基金摆动定价演练页（Flask + SQLite）

柜台留单、封单跨日、财务定价、摆动出单与四舍五入分单，以及**基础净值录错后的更正重算、
柜台按单号办差额**的完整演练系统，全部状态由 SQLite 留痕，可中断重办、可重启恢复，
旧版无版本化的 SQLite 账启动时自动迁移、原确认单不丢。

## 一、业务规则实现

| 需求点 | 实现方式 |
|---|---|
| 数字单号、正整数份额 | 单号只接受纯数字（字符串存储，保留前导零）；份额 `isdigit` 且 > 0 |
| 封单后新申请归次日 | 封单自动建次日开放日；录单永远落当前唯一 `open` 日 |
| 同号同内容重送只算原日一笔 | 单号全局唯一；重复且 `kind/shares` 相同 → 返回原记录、不新增 |
| 同号改内容退回 | `kind` 或 `shares` 不一致 → 409 `Rejected`，库内原记录不动 |
| 封单后财务录基础净值/调价额/门槛 | 仅 `closed` 状态可录；开放日拒录、已出单锁定 |
| 摆动定价 | 净申购 ≥ 门槛 → 净值上调；净赎回 ≥ 门槛 → 下调；均未达 → 用基础净值 |
| 净值/调价额精确到 0.01 分、定价为正 | 内部以 **0.01 分（1e-4 元）整数** 存储；输入最多 4 位小数；保存时校验 `基础净值 > 调价额`，出单前再校验统一净值 > 0 |
| 四舍五入到分 | 申购、赎回**各自**按本类总款半进位 `(raw+50)//100` |
| 逐单舍尾 + 余分按尾数降序、同尾数单号升序 | 先各单 `raw//100` 舍尾；余分按 `(-remainder, 单号数值)` 排序逐个补 1 分；分配总额断言等于四舍五入总额 |
| 出单期间受理次日单、查询当日单 | 录单/查询不依赖当日状态；SQLite WAL，写确认事务中并发读不阻塞 |
| 同日确认单一起可查 | 确认单与日状态在**同一事务**写入并提交，提交前外部不可见 |
| 中断未生效可重办、已生效照旧 | 单事务原子性：异常整体回滚（日仍 `closed`、无确认单）；重放时若已 `confirmed` 直接返回照旧、不重复写 |
| 重启可重办 | 全部状态在 SQLite（命名卷 `/data`）；新进程打开同一库即可续办 |
| 内置合成单据 | 空库自动写入 2026-12-01 的 4 笔申购（100/120/80/55 份）+ 2 笔赎回（60/40 份） |

### 基础净值更正重算与差额办款（新增）

| 需求点 | 实现方式 |
|---|---|
| 财务在工作日页更正基础净值 | 仅 `confirmed` 日可更正；**沿用原份额、调价额、门槛**重算摆动与分单，申购/赎回仍各按原规则分摊到分 |
| 原确认单照常查询 | 确认单按 `(order_id, version)` 留痕，版本 1 永久保留；页面与 API 返回全部版本 |
| 整日新款一起生效 | 重算只生成 `pending` 版本、日置 `recomputing`；单独“生效”事务里整日切换，提交前外部仍读上一版 |
| 更正失败沿用上一版 | 重算/生效均为单事务，任何异常（含测试崩溃钩子）整体回滚；非法净值 409 且版本号不增 |
| 重算期间继续办上一版差额 | `recomputing` 时柜台待办按当前生效版（上一版）计算，办款照常入账 |
| 先入账的款计入新余额 | 待办公式以“历次已办补差”为减项，新版本生效后已入账款自动并入，无需红冲 |
| 柜台按单号查看收/付与金额 | `GET /orders/<单号>` 页面 / `GET /api/orders/<单号>`：原确认款、当前款、待生效新款、已办合计、待办 |
| 收款记正、付款记负 | 办款金额带符号（申购视角基金收款为正、赎回付款为负），精确到分，0 与超精度拒收 |
| 待办金额公式 | `待办 = 重算款（当前生效版，带符号）− 原确认款（v1，带符号）− 历次已办补差` |
| 按页面金额办清差额 | `POST /orders/<单号>/settle` 逐笔留痕（办前/办后待办快照）；待办为 0 无款可办、拒收 |
| 更正生效后旧表单退回 | 生效版本 > 1 后，同号同内容重送一律 409 退回并显示当前金额与待办，**即使所见金额恰好相同** |
| 本单已办清重送 | 同样 409 退回并显示余额 0.00 元 |
| 两次及以上更正 | 版本号逐次递增；待生效期间禁止再发更正；旧版本转 `superseded`，全程可追溯 |
| 旧 SQLite 账沿用 | 启动自动迁移：重建 `days`（放开状态 CHECK）与 `confirmations`（复合主键）、补版本表/补差表，回填 v1 |

### 金额单位约定（杜绝浮点）

- 净值、调价额：`micro`，1 micro = 0.01 分 = 0.0001 元（如 1.2345 元 = 12345）
- 确认金额、补差/待办金额：`cents`，1 cent = 0.01 元；补差带符号，收款正、付款负
- 留痕字段 `raw_micros = 份额 × 统一净值`，页面展示 4 位小数原始总款便于核对

## 二、目录结构

```
swing-pricing/
├── app/
│   ├── __init__.py
│   ├── db.py            # SQLite 连接、WAL、建表、旧库版本化迁移
│   ├── service.py       # 领域逻辑（留单/封单/定价/分单/确认/重算/生效/办款/种子）
│   ├── web.py           # Flask：HTML 表单 + JSON API
│   └── templates/       # base/index/day/order 四个页面
├── tests/
│   ├── test_service.py       # 10 个服务层用例（原三个指定场景）
│   ├── test_recompute.py     # 7 个更正/办款/迁移服务层用例
│   ├── test_web.py           # 2 个 HTTP 端到端用例
│   └── test_recompute_web.py # 3 个更正重算 HTTP 端到端用例
├── scripts/
│   ├── run_tests.sh
│   ├── live_demo.py          # 原流程对运行站点打真实 HTTP
│   └── live_recompute_demo.py# 两次更正、重算中办款、退回的实机演练（可重复运行）
├── wsgi.py
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
└── .dockerignore
```

## 三、启动

### Docker Compose（交付方式）

```bash
cd swing-pricing
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据库在命名卷 `swing_data` 的 `/data/swing.db`，`docker compose down` 不删卷即保留全部单据；
挂载旧版数据库启动时自动迁移到版本化结构，原确认单与工作日原样保留。

### 本地直接运行（无需 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
SWING_DB_PATH=./swing.db python wsgi.py        # 开发服务器
# 或 gunicorn -b 0.0.0.0:8000 --workers 1 --threads 8 wsgi:app
```

## 四、JSON API（自动化演练用）

| 方法/路径 | 作用 |
|---|---|
| `POST /api/orders` | `{order_no, kind: sub|red, shares}` 录单；重复幂等 200，改内容/旧表单重送 409 |
| `GET  /api/days` | 全部工作日及汇总 |
| `GET  /api/days/<id>` | 当日留单、定价、**全部版本确认单**、更正视图 |
| `POST /api/days/<id>/close` | 封单并自动建次日 |
| `POST /api/days/<id>/pricing` | `{base_nav, adjustment, threshold}` |
| `POST /api/days/<id>/confirm` | 出单；已出单再调返回 `replayed:true` |
| `POST /api/days/<id>/recompute` | `{base_nav}` 更正重算，生成待生效新版本；失败 409 回滚 |
| `POST /api/days/<id>/activate` | 整日新款一起生效；无待生效版本时 409 |
| `GET  /api/orders/<order_no>` | 柜台视图：原确认款/当前款/待生效款/已办补差/待办余额/流水 |
| `POST /api/orders/<order_no>/settle` | `{amount}` 带符号办款，收正付负；待办为 0 时 409 |

实机演练：

```bash
python3 scripts/live_demo.py http://localhost:8000            # 原流程
python3 scripts/live_recompute_demo.py http://localhost:8000  # 两次更正 + 重算中办款
```

## 五、测试

```bash
bash scripts/run_tests.sh
```

- `test_03` 跨日重送：封单归次日、同号幂等、改内容退回
- `test_07/08` 尾数并列：净值 1.2345 下份额 3 与 23 尾数同为 35，余分归单号小者；申购/赎回各自分单
- `test_09` 出单中断：提交前注入异常 → 回滚无确认单 → 重开连接（模拟重启）重办成功 → 再办不重复
- `test_recompute.py`：两次更正版本链与待办公式、重算中办款并入新余额、金额相同仍退回、
  更正/生效崩溃回滚、带符号办款校验、旧版 SQLite 账迁移后续办
- `test_recompute_web.py`：完整 HTTP 更正流程、失败沿用上一版、柜台页/单号查询 PRG 渲染

