# CellTrace · 汽车玻璃双工位追溯与停机分析

**一块玻璃，三次加工，产量应该算几件？** 在样例中，`GL-0042` 第一次涂胶只有 36.80 g，复检为 40.82 g，最后装配偏差为 1.07 mm。工位需保留三次加工，整线只增加一件合格成品。点击看板上的红点可以复核这三条记录。

CellTrace is a local, read-only manufacturing data lab for two simulated automotive glass stations. It demonstrates Modbus TCP acquisition, serial-level genealogy, downtime accounting and versioned delivery to a mock MES.

全程使用合成数据、本机回环网络和两份 SQLite 数据库。所有工艺阈值、点表和理想节拍用于演示。没有接入实际 PLC、机器人或生产 MES，也没有设备控制接口。

## 快速启动

使用 Python 3.10 或更高版本，SQLite 需支持窗口函数。以下命令在仓库根目录执行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m celltrace demo
```

在浏览器打开 [127.0.0.1:8765](http://127.0.0.1:8765/)。Windows 用户可用 `.venv\Scripts\activate` 激活环境。只演示时安装 `requirements.txt` 即可。前端不依赖外部 CDN。按 Ctrl+C 停止服务。

**首次启动**将仿真的寄存器快照通过 TCP 读回，并在第 41 条读取中途断线一次。业务库和模拟 MES 分别保存在 `.local/line.db` 与 `.local/mes.db`。再次启动会沿用已有数据。若要重新开始，可用 `python -m celltrace --data .local/new-run demo` 指定一对新库。

## 三分钟演示

| 操作 | 可核对的现象 |
| --- | --- |
| 在生产总览点击回放，移动到 08:15，再回到末尾 | 进度按事件时间截断，当前时刻之后的完工或报警解除不会提前显示 |
| 点击涂胶曲线的第二个红点，或[打开 GL-0042](http://127.0.0.1:8765/#trace/GL-0042) | 36.80 g 超限，复检与装配通过。三次加工，一件成品 |
| 搜索 [GL-0068](http://127.0.0.1:8765/#trace/GL-0068) | 涂胶记录迟到，MES 履历从 v1 缺前序变为 v2 通过 |
| 展开涂胶工位报警 | A101 与 A102 各持续 210 秒，重合 90 秒，首次连续停机为 330 秒 |
| 进入[数据核对](http://127.0.0.1:8765/#quality) | 236 条输入分为 229 条入库、3 条重复、4 条隔离。109 个消息版本均获确认，其中 1 个发生重试 |

默认窗口为 2026-12-01 08:00 至 10:00（UTC+8）。总览按校正后的事件时间回看，单件追溯与 CSV 展示全库最新结果。108 个序列号中有 104 件通过，包含 99 件一次通过、5 件返工通过。另外 2 件待返工、1 件缺前序、1 件待装配。工位停机合计为 16 分钟，这是工位时长相加，不能直接当作整条线的停线时间。

## 从采集到交付

```mermaid
flowchart LR
    A[双工位仿真] -->|只读 FC03| B[采集与断线重读]
    J[JSONL 补录] --> C
    B --> C[字段校验与去重]
    C -->|异常| D[隔离记录]
    C -->|有效| E[(事件表)]
    E --> F[单件状态重算]
    E --> G[报警并集与 OEE]
    F --> H[事务发件箱]
    H -->|HTTP| I[(模拟 MES)]
    F --> K[只读看板与 CSV]
    G --> K
```

- [采集层](docs/modbus.md)每次读取 16 个寄存器。帧完整性、事务号、单元号与事件位置均通过校验后才前进。重连重读依赖不可变快照。
- [入库与追溯](celltrace/store.py)按事件 ID 和规范化内容判断重复与冲突。首条有效工单绑定序列号。按 `(ts, event_id)` 重排受影响工件的历史，新涂胶使上一次装配结果失效。工艺超限计入不合格加工，非法数据进入隔离表。
- [停机与 OEE](docs/metrics.md)用窗口函数识别报警边沿、截取跨班区间、合并同工位重叠停机。按完工尝试计算工位质量率，按序列号统计成品，保留返工造成的差异。
- [可靠投递](docs/delivery.md)在同一事务写入业务快照和发件箱。模拟 MES 按序列号与版本去重，只有更高版本可以更新当前状态。丢失回执时允许重试。
- [只读接口](celltrace/web.py)提供 `/api/overview?seconds=900`、`/api/products`、`/api/products/GL-0042`、`/api/quality` 和 `/api/products.csv`，每次请求读取一致的数据库快照。

## 可复现的补录与故障注入

另开一个终端，在相同环境执行。以下练习使用单独的数据目录，保留默认演示现场。

```bash
python -m celltrace --data .local/lab demo --no-serve
python -m celltrace --data .local/lab ingest examples/backfill.jsonl
python -m celltrace --data .local/lab ingest examples/backfill.jsonl
python -m celltrace --data .local/lab deliver --lose-ack
python -m celltrace --data .local/lab deliver
python -m celltrace --data .local/lab serve --port 8766
```

第一次补录会将 GL-0106 从缺前序修正为通过，第二次识别为重复。首次投递模拟接收成功但回执丢失，待确认数为 1，补发后降为 0。打开 [练习库](http://127.0.0.1:8766/#trace/GL-0106) 查看最新版本。额外的收发双库逐行核对见[端到端测试](tests/test_pipeline.py)。

## 测试与可复现实验

```bash
python -m unittest discover -s tests
python -m pytest -q
ruff check .
ruff format --check .
python -m scripts.benchmark --tcp
```

| 验证 | 已核对结果 |
| --- | --- |
| unittest 自动发现 | 40 项单元与集成测试通过 |
| pytest 完整收集 | 上述 40 项及 9 项端到端测试，共 49 项通过，另有 119 个子测试 |
| SQLite 批处理 | 每轮 18,000 次加工与 32,000 条报警边沿，打乱后全量重放。三轮均保持 50,000 条原始记录、9,000 个发件箱版本键和双工位指标不变 |
| Modbus TCP 回环 | 事务号回绕时截断响应，重连后 65,537 条记录逐字段、按序比对一致 |

详见[基准脚本](scripts/benchmark.py)和[本机实测数据](docs/benchmark.json)。本次 macOS arm64、Python 3.13.9、SQLite 3.51.0 环境下，三轮 5 万条首次入库耗时中位数约 0.79 秒。数据库基准不包含网络传输和 MES 投递，TCP 实验不包含数据库。耗时会随机器变化。

## 适用范围

该项目用于本机学习与接口验收演练，采用单线、单发送进程、只读页面和手动重试。现场对接前还需确认真实点表、工艺公差、报警是否导致停机、跨班口径与历史缓冲方式，并补充身份认证和访问控制。
