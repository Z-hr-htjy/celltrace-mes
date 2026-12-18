# 这台 Mac 能完成 RoboAlign 吗？

[主方案](README.md) · 2026-12-18 本机核查 · 本页区分实测、按数据量推算和运行建议。

**可以完成首版全部核心实验。** 建议在本机做两个固定子集的表格治理、顺序解码、特征缓存、受限动态规划、小型时序模型、离线评估和只读界面。先不购买云算力。完整 DROID、大型视觉语言动作模型全参数训练、多机 Spark 集群和真实机器人验证超出本方案范围。

## 1　本机与当前可用软件

| 项目 | 实测情况 | 对计划的影响 |
| --- | --- | --- |
| 电脑 | MacBook Pro，Apple M1，4 个性能核和 4 个能效核，8 核 GPU | 视频解码先限制为 2 线程，PyTorch CPU 对照使用 4 线程 |
| 内存与存储 | 16 GiB 统一内存。系统盘约 228 GiB，检查期间可用约 32–34 GiB | CPU 和 GPU 共用内存。避免并行运行 Spark、模型训练和多路视频解码 |
| 系统 | macOS 26.7.3，arm64 | 优先选择原生 arm64 软件包 |
| Python | 默认 `python3` 为 3.8.6。另有原生 arm64 Python 3.13.9 | 用绝对路径建立独立环境，避免将依赖混入 CellTrace |
| 已发现的包 | PyTorch 2.12.0、PyArrow 21.0.0、NumPy 2.3.5、SciPy 1.16.3、scikit-learn 1.7.2 | 可用于前期核查，正式环境应独立安装、锁定并重新运行冒烟测试 |
| 待配置 | 未发现系统级 ffmpeg/ffprobe、现有环境中的 PyAV、DuckDB、OpenCV 或 PySpark | PyAV 已在临时目录试用并清理。Spark 留到结构化数据对照阶段 |
| Java | 默认 JDK 24，另有 arm64 JDK 17 | 需要 Spark 时独立选定匹配的 JDK 与 Spark 版本，不更改全局默认值 |

### 计算后端检查

在受限沙箱内 `torch.backends.mps.is_built()` 返回 True，而 `is_available()` 返回 False。在正常系统权限下两项均为 True，并完成了 GPU 前向、反向、优化器更新和同步。若以后再次出现 False，先检查运行上下文、Python 和 PyTorch 构建，再决定是否退回 CPU。[PyTorch MPS 后端说明](https://docs.pytorch.org/docs/2.12/notes/mps.html)

## 2　小模型实测

基准使用随机张量，模拟只读取特征的轻量训练。输入形状为 `[16, 64, 64]`，两层 Conv1d、GELU、时间均值池化与 14 维输出，共 33,806 个参数。数据预先放在各自设备上，AdamW 和均方误差，先预热 10 步，再计时三轮，每轮 100 步。每轮结束等待 MPS 完成。

| 后端 | 三轮耗时，秒 | 中位耗时 / 100 步 | 每步约耗时 |
| --- | --- | ---: | ---: |
| CPU，4 线程 | 0.9753 / 0.9928 / 0.9884 | 0.9884 秒 | 9.88 ms |
| MPS | 0.1649 / 0.1615 / 0.1588 | 0.1615 秒 | 1.62 ms |

本次微基准的中位速度比约为 6.12 倍。整个进程在跑完 CPU、MPS 后记录的最大常驻内存约 348 MiB，不能将它当成训练项目整体峰值或单独的 GPU 占用。基准没有测数据读取、视频解码、特征工程、模型选择和完整训练。

### 复测小模型

以下是独立测试命令，使用目前已安装 PyTorch 的解释器。将来可替换为项目环境中的 Python。

```bash
/opt/anaconda3/bin/python3 - <<'PY'
import platform
import statistics
import time

import torch
from torch import nn

torch.manual_seed(42)
torch.set_num_threads(4)
print(platform.machine(), torch.__version__, torch.backends.mps.is_available())
devices = ["cpu", "mps"] if torch.backends.mps.is_available() else ["cpu"]
for device in devices:
    model = nn.Sequential(
        nn.Conv1d(64, 64, 5, padding=2), nn.GELU(),
        nn.Conv1d(64, 64, 3, padding=1), nn.GELU(),
        nn.AdaptiveAvgPool1d(1), nn.Flatten(), nn.Linear(64, 14)
    ).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=0.001)
    x = torch.randn(16, 64, 64).to(device)
    y = torch.randn(16, 14).to(device)

    def batch(n):
        for _ in range(n):
            opt.zero_grad(set_to_none=True)
            loss = (model(x) - y).square().mean()
            loss.backward()
            opt.step()
        if device == "mps":
            torch.mps.synchronize()
        assert torch.isfinite(loss).item()

    batch(10)
    times = []
    for _ in range(3):
        start = time.perf_counter()
        batch(100)
        times.append(time.perf_counter() - start)
    print(device, times, statistics.median(times))
PY
```

## 3　视频处理与存储预算

**解码探针。** 在临时目录安装 PyAV 19.1.0，使用合成背景与移动色块，分别生成 320×180 和 640×480 各 120 帧的 AV1 视频。以 libdav1d 双线程解码，逐帧缩至 96×72 灰度并计算变化强度。两种分辨率均通过完整帧数和非零运动检查。640×480 预热后，120 帧实测用时 0.0365 / 0.0364 / 0.0368 秒。测试在内存中进行，未含原始视频下载、磁盘随机寻址、光流或真实场景复杂度，不能直接外推总处理时间。

| 项目 | 计算方法 | 容量 |
| --- | --- | ---: |
| 两份数据集的原文件 | 69,883,518 + 464,033,002 B | 533.92 MB，约 0.50 GiB |
| 全量 DROID 解码为 RGB8 | 32,212 × 3 路 × 320 × 180 × 3 B | 15.55 GiB |
| 全量 ALOHA 解码为 RGB8 | 20,000 × 640 × 480 × 3 B | 17.17 GiB |
| 全量未压缩图像合计 | 假设每个采样时刻各相机均有一帧 | 32.72 GiB |
| 所有视角每帧 128 维 float32 | 116,636 × 128 × 4 B | 约 56.95 MiB，另加索引和格式开销 |

本机可用磁盘随时间变化。即使全量 RGB 勉强能放下，系统也没有充分的周转空间。建议原始 MP4 只存一份，按相机顺序解码，短时缓存滑窗，保留特征和源帧索引。不同污染实验通过映射表生成，避免复制视频。

## 4　首版资源约束与降级顺序

以下为项目自行设定的保护预算，正式跑 6 条样本后再修订。

| 资源 | 起步配置 | 超限处理 |
| --- | --- | --- |
| 项目磁盘 | 环境与包缓存 3 GiB、原始与下载临时文件 1.5 GiB、派生表与特征 1.5 GiB、权重和报告 2 GiB。合计目标不超过 8 GiB | 每阶段记录增量，磁盘可用低于 15 GiB 时暂停新下载，优先复用数据并清理可重建的临时产物 |
| CPU 与内存 | 每次处理 1 路视频，2 个解码线程，DuckDB 起步 2 线程、2 GiB 内存限额。项目进程合计目标 6 GiB 以内 | 先降低并发，再缩短特征批次。持续内存压力或交换量快速上升时停止并记录 |
| MPS | 时序模型先用 float32、batch 16、数据加载 worker 0，先用缓存特征 | batch 16 → 8 → 4，必要时梯度累积。若后端算子不支持，单独测试 CPU 等价实现 |
| Spark | 仅扩展阶段，单独启动 local[2]，先跑结构化表的 1× 与 10× | 超限时保留完整 DuckDB 实验，报告 Spark 可完成的最大规模 |
| 模型与实验数 | 先固定 1 个种子冒烟，冻结后主结果 3 个种子，每个版本最多保留最佳和最近检查点 | 暂停额外架构搜索，保证基线、主方法和重复实验优先 |

**正式时间估算。** 首轮 6 个回合分开记录下载、解码、特征、批处理、每轮训练时间与峰值内存。按每个数据集、每种相机分别计算 `帧数 / 实测帧率`，再加训练步数与评测开销，报告冷缓存和热缓存两套估计。只有当必需实验在最小配置仍不能完成或显著超过时间预算时，才评估外接硬盘或云 GPU。未做任何云端购买和算力预订。
