# 工件追溯结果如何可靠交付给 MES

假设玻璃 GL-0001 首次检查后待返工，复检合格。模拟 MES 已保存第一条消息，但网络在返回确认前断开。发送端此时无法判断数据是否落库。直接放弃重试可能漏传，无条件覆盖又会让迟到的旧状态覆盖复检结果。

CellTrace 在本机用两个 SQLite 文件和真实 HTTP 请求复现这个问题。项目采用**事务发件箱、至少一次投递与接收端幂等处理**。失败消息需要调用方再次触发投递。

## 一条追溯结果的生命周期

1. 主库在同一个写事务里更新工件数据并调用 `enqueue`。它按序列号顺序生成版本，将结果快照写入 `outbox`，提交权归调用方。若业务写入回滚，待投递消息一起回滚。
2. 每个序列号独立计数，版本从 1 开始。排序 JSON 字段后比较**最近一次**快照。重复的快照复用版本，状态按 A → B → A 变化时保留三个版本。发送次数由发件箱单独维护，和快照中的工艺尝试次数相互独立。
3. 主库提交后，`deliver_local` 读取本轮待投递消息，逐条向本机临时端口发送 `POST /results`。每个版本本轮最多尝试一次。发送前提交尝试计数，等待 HTTP 时不持有主库写锁。
4. 模拟 MES 用独立事务写入收件明细 `mes_receipts` 及最新状态 `mes_latest`。成功提交后才返回 HTTP 204。主库收到 204 后标记 `sent=1`。断连、超时或冲突会保留待投递状态。

| 接收端观察到的消息 | 收件明细 | 最新状态 | 响应 |
| --- | --- | --- | --- |
| 新版本 | 新增一条 | 更新为更高版本 | 204 |
| 未见过的旧版本 | 补一条历史记录 | 保留更高版本 | 204 |
| 相同序列号、版本和内容 | 不重复写入 | 保持不变 | 204 |
| 相同序列号和版本，内容不同 | 保留原记录 | 保持不变 | 409 |

其中 `(serial, revision)` 是消息唯一键。接收端先去重，再依靠条件更新 `WHERE excluded.revision > mes_latest.revision` 防止乱序覆盖。这两道判断分别处理重复和迟到。

## 丢失确认的最小实验

在仓库根目录运行下面的命令。示例只在临时目录生成数据库，退出后自动清理。状态文案仅用于说明投递逻辑。

```bash
python - <<'PY'
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from celltrace.delivery import init_delivery, enqueue, deliver_local, history

with TemporaryDirectory() as folder:
    sender = Path(folder) / "sender.db"
    receiver = str(Path(folder) / "receiver.db")
    with closing(sqlite3.connect(sender)) as db:
        init_delivery(db)
        with db:
            enqueue(db, "GL-0001", {"status": "待返工"})
            enqueue(db, "GL-0001", {"status": "合格"})
        print(deliver_local(db, receiver, lose_ack=True))
    with closing(sqlite3.connect(sender)) as db:
        print(deliver_local(db, receiver))
        print(history(db, "GL-0001"))
    with closing(sqlite3.connect(receiver)) as mes:
        print(mes.execute("SELECT count(*) FROM mes_receipts").fetchone()[0])
        print(mes.execute("SELECT serial,revision FROM mes_latest").fetchall())
PY
```

| 阶段 | 待投递版本数 | 已确认版本数 | 曾重试的版本数 | MES 明细数 | 最新版本 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 首轮故意丢失版本 1 的确认 | 1 | 1 | 0 | 2 | 2 |
| 关闭发送库连接后重新打开并补发 | 0 | 2 | 1 | 2 | 2 |

`retried` 统计尝试次数大于 1 的消息条数。同一条消息重试多轮也只计 1 条。若在计数提交后、真正发出 HTTP 请求前进程异常退出，尝试次数包含这次中断。

## 测试及适用边界

运行 `python -m unittest discover -s tests -p test_delivery.py -v` 可复测事务回滚、快照去重、无效输入、丢失确认、旧版本后到及同键内容冲突。测试直接查询两份数据库来核对结果。

- 模拟服务只监听 `127.0.0.1`，每轮结束关闭。需要本机回环网络权限。发送端使用 Python sqlite3 的默认事务模式，在业务事务提交后调用投递。
- 这是单发送进程、单接收端的教学实现。默认假定工件序列号在这条产线内唯一，保留完整版本历史。重建示例数据时应给收发两端使用成对的新库，防止版本键重复。
- 模拟接口接收不超过 1 MiB 的 JSON 请求，未对接工厂设备或供应商 MES。真实环境还需考虑接口认证、批量限流、退避重试、持久冲突告警和人工对账。
