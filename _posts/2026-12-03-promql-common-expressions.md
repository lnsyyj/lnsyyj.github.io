---
layout: post
title: PromQL 常用表达式手册：从"内存使用率"开始，把监控指标一个个算出来
description: 面向零基础讲透 PromQL 的常用写法，全部表达式在 node_exporter 1.12.1 上逐条实测：先讲清指标、标签、时间序列和 rate() 的原理，再按内存、CPU、磁盘、网络、负载、QPS、错误率、延迟分位数分类给出可直接粘贴的表达式，并专门讲清"为什么你的指标查不到"（device 是 vda 不是 nvme0n1、SwapTotal 为 0、speed_bytes 为负等实测坑），附录制规则、告警规则、docker-compose 实战环境与排错对照表。
date: 2026-12-03 10:00:00 +0800
categories: [技术, 监控]
tags: [PromQL, Prometheus, 监控, node_exporter, Grafana, 告警, 运维, 小白入门]
---

## 〇、先建立整体印象：PromQL 就是"对一串数字做算术"

监控系统里存的东西，抽象到底只有一种：**一列按时间排队的数字**。

比如"服务器 A 的内存总量"是 `16384000000`，"服务器 A 的内存可用量"是 `8000000000`。你想看的是"内存用了百分之几"，而 PromQL 干的事就是：

> 从数据库里把这两列数字取出来，做一次除法，再乘 100。

所以一条 PromQL 表达式，本质上就是**一个能自动套用到所有机器的公式**。你写一次 `可用/总量*100`，它就会对每一台被监控的机器各算一遍，返回一组结果——这就是它比"写脚本逐个 SSH 查"优雅的地方。

先看它在整个监控体系里站的位置：

```mermaid
flowchart LR
    subgraph COLLECT["① 采集：数字怎么来的"]
        NE["node_exporter<br/>CPU / 内存 / 磁盘 / 网络"]
        APP["业务应用 /metrics<br/>请求数、耗时、队列长度"]
    end

    subgraph CORE["② 存储 + 计算：Prometheus 本体"]
        TSDB[("TSDB<br/>时间序列库")]
        QE["PromQL 引擎<br/>取样本 → 套函数 → 算结果"]
    end

    subgraph USE["③ 使用：算出来给谁看"]
        GRAF["Grafana 看板"]
        RULE["告警规则<br/>expr 字段里就是 PromQL"]
        API["HTTP 接口<br/>/api/v1/query"]
    end

    NE -->|"每 15 秒抓一次"| TSDB
    APP -->|"每 15 秒抓一次"| TSDB
    TSDB --> QE
    QE --> GRAF
    QE --> RULE
    QE --> API
```

记住一句话：**采集层负责"报数"，PromQL 负责"算账"，Grafana 和告警只负责"看结果"**。三个环节互不越界，所以同一套指标想换种算法，改表达式就行，不用动采集。

> 本文所有 `node_*` 指标都在 **node_exporter 1.12.1**（CentOS Stream 9 / 内核 5.14，4 核 16 G，系统盘 `vda`）上逐条跑过，示例里的设备名和数值都取自这台机器。指标名、标签值都是环境的产物——**换一台机器，`device` 可能就从 `vda` 变成 `nvme0n1`**，所以第四节开头专门讲了怎么花 30 秒核对环境。

## 一、地基：一条指标到底长什么样

### 1.1 指标名 + 标签 = 一条时间序列

Prometheus 里的数据不是"表格"，而是"带标签的曲线"。一条曲线的完整身份由两部分组成：

- **指标名（metric name）**：说明"量的是什么"，比如 `node_memory_MemAvailable_bytes`；
- **标签（label）**：说明"是哪一份"，比如 `instance="10.0.0.11:9100"`、`job="node"`。

指标名 + 全部标签值，唯一确定一条**时间序列（time series）**。在这条序列上，每 15 秒追加一个"时间戳 + 数值"，就叫一个**样本（sample）**。

```mermaid
flowchart LR
    subgraph S1["序列 1"]
        M1["node_memory_MemAvailable_bytes<br/>instance=10.0.0.11:9100<br/>job=node"] --> P1["10:00:15 → 8.0G<br/>10:00:30 → 8.1G<br/>10:00:45 → 8.0G<br/>……"]
    end
    subgraph S2["序列 2"]
        M2["node_memory_MemAvailable_bytes<br/>instance=10.0.0.12:9100<br/>job=node"] --> P2["10:00:15 → 3.2G<br/>10:00:30 → 3.1G<br/>10:00:45 → 3.0G<br/>……"]
    end
```

这里有个新手最容易踩的认知点：**同一个指标名，会同时存在很多条序列**（十台机器就是十条）。所以你写表达式时不用管"哪台机器"，PromQL 会自动对每条序列各算一次，标签原样带在结果里——这正是"公式化监控"的威力。

### 1.2 四种数据类型，只要关心前两种

| 类型 | 中文 | 长相 | 能干什么 |
|------|------|------|---------|
| **Instant vector** | 瞬时向量 | 每个序列**一个**当前值 | 画图、算术、比较、告警 |
| **Range vector** | 区间向量 | 每个序列**一段**样本 | **只能喂给函数**，不能直接画图 |
| **Scalar** | 标量 | 一个纯数字，如 `100` | 参与运算，如 `* 100` |
| **String** | 字符串 | 几乎用不到 | 忽略 |

关键区别就一句：**`node_memory_MemTotal_bytes` 是瞬时向量（现在是多少），`node_memory_MemTotal_bytes[5m]` 是区间向量（最近 5 分钟的所有值）**。后者加了方括号，就"不再是一个数"，而是"一串数"，所以不能直接写进 `A / B` 里做除法——这也解释了为什么 `rate()` 这类函数**必须**传区间向量。

## 二、读懂 `rate()`：PromQL 最核心的一步

很多表达式看不懂，卡点都在 `rate()`。先看它执行时到底发生了什么：

```mermaid
sequenceDiagram
    autonumber
    participant U as 你 / Grafana
    participant P as Prometheus 查询引擎
    participant T as TSDB（本地时序库）

    U->>P: 查询 rate 最近 5 分钟的 CPU 空闲累计值
    P->>P: 解析表达式，定位选择器<br/>CPU 空闲累计值（mode 等于 idle）
    P->>T: 读取 now 往前 5 分钟内每条序列的样本
    T-->>P: 返回样本列表，15 秒一个点，约 20 个
    P->>P: 相邻两点求差 → 检测计数器归零<br/>总增量 ÷ 实际时间跨度
    P-->>U: 每秒增长速率（每条序列一个值）
```

### 2.1 为什么计数器要求"速率"，而不是直接看值

`node_cpu_seconds_total` 这个名字里的 **`_total` 是约定**：说明它是**计数器（counter）**，只会往上加、永远不减少，记录的是"开机以来 CPU 一共空闲了多少秒"。

这个数本身毫无意义（一台跑了一年的机器，它就是三千万秒左右）。有意义的是**它涨得多快**——每秒涨 1，说明 1 个核一直在空闲；每秒涨 0.2，说明只有 20% 的空闲。`rate()` 就是干这个的：

> **rate = 区间内的增量 ÷ 区间秒数**，单位变成"每秒"。

它还会自动处理**计数器归零**（进程重启后计数从 0 开始，差值变负数），所以你不必自己操心。

### 2.2 `rate` 家族怎么选

| 函数 | 一句话解释 | 适合的场景 |
|------|-----------|-----------|
| `rate(v[5m])` | 区间内的**平均**每秒增长率 | **默认首选**，曲线平滑，适合看板与告警 |
| `irate(v[5m])` | 只看**最后两个点**的瞬时速率 | 想看尖刺、排查短时抖动 |
| `increase(v[5m])` | 区间内的**总增量**（≈ `rate * 300`） | 算"5 分钟处理了多少请求" |
| `delta(v[5m])` | 区间首尾差值，**不做除法** | 只适合 gauge（如内存） |
| `idelta(v[5m])` | 最后两点的差值 | 同上，更敏感 |

两条铁律：

1. **counter 用 `rate` / `increase`，gauge 用 `delta` / 直接取值**。把 `rate()` 套在内存这种可涨可跌的 gauge 上，得到的是"每秒变化了多少字节"，纯属胡说。
2. **区间至少是抓取间隔的 4 倍**。抓取间隔 15 秒，区间就别小于 `1m`；常用 `5m`。区间里只有 1 个点（比如 `[15s]`）时，`rate()` 直接返回空——这是"图表莫名没数据"的头号原因。

## 三、使用率百分比：一个套路打天下

你给的那条式子，是整套 PromQL 里复用率最高的模板：

```promql
# 内存使用率（百分比）：被占用的比例 × 100
(1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)) * 100
```

拆开看三段：

| 片段 | 含义 |
|------|------|
| `node_memory_MemAvailable_bytes` | 内核估算的"**可用**内存"：新程序要内存时，不用交换、不用回收就能拿到的量 |
| `node_memory_MemTotal_bytes` | 物理内存总量 |
| `1 - 可用/总量` | 得到"**被占住**"的比例，再 `* 100` 变成百分数 |

拿本文实测的那台机器代入看一眼：`MemTotal = 16.36 GB`、`MemAvailable = 11.0 GB`，算出来是 `(1 - 11.0/16.36) × 100 ≈ 32.8%`——这台机器内存很闲。数字对不对，心里先有个粗算，才能发现写错的表达式。

### 3.1 为什么是 `MemAvailable`，不是 `MemFree`

这是全篇最值得记住的一个细节。

Linux 有个习惯：**空闲内存闲着也是闲着，不如拿去做文件缓存（cache）**。所以 `node_memory_MemFree_bytes` 常年很低，机器越忙、缓存越多，它越小。如果你用 `(总-空闲)/总` 算，一台很健康的机器会稳定显示"内存用了 92%"，纯属吓自己。

`MemAvailable` 修掉了这个坑：它把"随时可以回收的缓存"算回可用里。所以：

- ✅ `1 - MemAvailable / MemTotal` → 真正被占用的比例，**推荐**；
- ❌ `1 - MemFree / MemTotal` → 把缓存当占用，数字虚高，**别用**；
- ⚠️ 极老的内核（< 3.14）没有 `MemAvailable`，只能退化成 `(MemTotal - MemFree - Buffers - Cached) / MemTotal`。

顺便说，`free -m` 里那个 `used` 列是按 `total - free - buffers - cache` 粗算的，和 PromQL 算出来会差一点，**以 `MemAvailable` 为准**。

### 3.2 加个 `sum by`：多标签环境下的稳妥写法

单机自用时上面那条就够了。但在容器或 K8s 里，同一台机器的内存指标可能被贴上额外标签，一除就容易"对不上号"。稳妥的写法是先按实例聚合，再除：

```promql
# 按 instance 分组的内存使用率：先各自求和，再做除法，标签必然一一对应
100 * (1 - sum by (instance) (node_memory_MemAvailable_bytes)
           / sum by (instance) (node_memory_MemTotal_bytes))
```

`by (instance)` 的意思是"**按 instance 这个标签分组**"——十台机器就得到十个结果，每组内部先求和再做除法。养成这个习惯，后面所有百分比公式都不会因标签错位而返回空。

### 3.3 内存该拆开看什么

只看一个百分比不够，出问题时要知道"内存去哪了"：

```promql
# 已用内存绝对值（字节）
node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes

# 文件缓存占用（可回收，不算真压力）
node_memory_Cached_bytes

# 内核缓冲区占用
node_memory_Buffers_bytes

# 脏页：还没写回磁盘的缓存，持续很高说明磁盘跟不上
node_memory_Dirty_bytes

# Swap 使用率（用了 swap 往往意味着内存真的紧张）
100 * (1 - node_memory_SwapFree_bytes / node_memory_SwapTotal_bytes)
```

注意 swap 这条在**没开 swap 的机器上会得到 `NaN`**——`SwapTotal = 0`，分母为零。本文实例就是 `SwapTotal = 0`（`SwapFree` 也是 0），所以这条查询结果为空、图上没有线，**不是表达式写错了，是这台机器压根没 swap**。判断办法是先查总量：

```promql
# 总量为 0 就说明没启用 swap，后面的使用率不用看了
node_memory_SwapTotal_bytes > 0
```

换成 GB 更好读，除以 `1024^3` 即可（PromQL 支持 `^` 乘方）：

```promql
# 每台机器的已用内存，单位 GiB
(node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes) / 1024^3
```

## 四、CPU、磁盘、网络、负载：主机指标速查

以下全部基于 `node_exporter`。为了讲清楚，表达式里写了 `#` 注释行；**实际粘贴到 Grafana 时把注释行删掉**（部分版本/部分工具不接受）。

### 4.0 先确认：你机器上的指标名和标签值到底叫什么

同一套表达式，在别人的机器上能出图，在你的机器上空白，九成是两件事：**指标名不存在**，或者**标签值写错了**——最典型的就是 `device`：教程里写 `nvme0n1`，你机器上可能是 `vda`、`sda`、`xvda`；写 `eth0`，云主机上可能是 `ens5`。

本文所有表达式都在下面这台机器上**逐条实测过**，示例里的设备名和数值都来自它：

| 项目 | 本文实例的实际值 |
|------|-----------------|
| node_exporter 版本 | **1.12.1**（`node_exporter_build_info`） |
| 操作系统 / 内核 | CentOS Stream 9 / 5.14.0-704.el9.x86_64 |
| CPU | 4 核（`cpu="0"` ~ `cpu="3"`） |
| 内存 | 总量 16.36 GB，可用 11.0 GB（约 32.8% 已用） |
| 磁盘设备 | **`vda`**（系统盘）、`sr0`（QEMU 虚拟光驱）——**没有 `sd*`，也没有 `nvme*`** |
| 网卡 | `eth0`、`lo`、`docker0`、`veth*` |
| 文件系统 | `/`（ext4）、`/lhcos-data`（fuse.cosfs）、`/run`（tmpfs） |
| Swap | **0（未启用）** |

所以粘贴任何表达式之前，先花 30 秒核对环境：

```bash
# ① 这台机器暴露了哪些指标名（去掉标签和数值，去重排序）
curl -s http://<exporter地址>:9100/metrics | grep '^node_' | sed 's/{.*//; s/ .*//' | sort -u

# ② 有哪些磁盘设备（本文实例只有 vda 和 sr0）
curl -s http://<exporter地址>:9100/metrics | grep '^node_disk_info' | grep -o 'device="[^"]*"' | sort -u

# ③ 有哪些网卡（通常还有 lo / docker0 / veth*）
curl -s http://<exporter地址>:9100/metrics | grep '^node_network_receive_bytes_total' | grep -o 'device="[^"]*"' | sort -u

# ④ 有哪些挂载点和文件系统类型
curl -s http://<exporter地址>:9100/metrics | grep '^node_filesystem_size_bytes' | grep -o 'mountpoint="[^"]*"' | sort -u
```

已经接进 Prometheus 的话，用一条查询更省事：

```promql
# 列出所有出现过的 device 取值（换成 mountpoint / fstype / instance 同理）
group by (device) (node_disk_io_time_seconds_total)
```

`group by (device)` 的意思是把每个 `device` 压成一条序列、值恒为 1，所以它能当"**去重列表**"用，标签值一目了然。

### 4.1 CPU

```promql
# ① 总体 CPU 使用率（%）：1 减去"空闲比例"
100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])))

# ② 按模式拆开看：user / system / iowait / steal 各占多少
sum by (instance, mode) (rate(node_cpu_seconds_total[5m])) * 100

# ③ 只关心 iowait：持续偏高说明磁盘是瓶颈，而不是 CPU 不够
100 * avg by (instance) (rate(node_cpu_seconds_total{mode="iowait"}[5m]))

# ④ 逐核使用率：每颗核一条线，用于发现"单核跑满"
100 * (1 - rate(node_cpu_seconds_total{mode="idle"}[5m]))
```

为什么 ① 里要用 `avg by (instance)`？因为 `node_cpu_seconds_total` 带一个 `cpu="0"`、`cpu="1"` 的标签，**一颗核一条序列**。本文实例是 4 核，直接算会得到 4 个结果（每个 0~1 之间），`avg by (instance)` 把它们平均成"整机空闲率"。若换成 `sum by (instance)` 就是 4 倍，数字直接飙到 400%——这是很常见的翻车点。

②③④ 里的 `steal` 值得解释一下：它表示"虚拟机想跑，但物理机把 CPU 时间借给别人了"，云主机上这个值高，说明**邻居太吵**，你加配置也没用。

### 4.2 磁盘空间与 inode

```promql
# ① 磁盘使用率（%）：只看真实文件系统，排掉 tmpfs / overlay 这些内存盘
100 * (1 - node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs"}
           / node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs"})

# ② 根分区专用：日常最关心的那个
100 * (1 - node_filesystem_avail_bytes{mountpoint="/", fstype!~"tmpfs|overlay"}
           / node_filesystem_size_bytes{mountpoint="/", fstype!~"tmpfs|overlay"})

# ③ inode 使用率（%）：磁盘还有空间但创建不了文件，就是它满了
100 * (1 - node_filesystem_files_free{fstype!~"tmpfs|overlay"}
           / node_filesystem_files{fstype!~"tmpfs|overlay"})

# ④ 文件系统变只读：值为 1 说明已挂成 read-only，通常是硬件或内核报错
node_filesystem_readonly == 1
```

三点补充：

- `avail` 和 `free` 不是一回事。`node_filesystem_free_bytes` 是"物理空闲"，`avail` 是"**非 root 用户实际能用的**"。ext4 默认给 root 留 5%，所以 `free` 归零前 `avail` 就归零了——**算使用率要用 `avail`**，否则你会眼看着 95% 却写不进文件。
- `fstype!~"tmpfs|overlay"` 是正则取反（`!~`）。不加这个过滤，`/run`、`/dev/shm` 这些内存盘会混进来，它们的"使用率"经常是 100%，噪音极大。
- 反过来也要注意"漏网的"。本文实例除了 `/`，还挂着 `/lhcos-data`（类型 `fuse.cosfs`，腾讯云对象存储），它既不是 tmpfs 也不是 overlay，所以会正当地出现在结果里。如果你只关心系统盘，直接用 ② 那条 `mountpoint="/"`，别用 ①。

### 4.3 磁盘性能：忙不忙、多快、多少 IOPS

```promql
# ① 磁盘繁忙度（%）：有 IO 在跑的时间占比，接近 100 就是打满了
#    用"黑名单"排掉回环设备、内存盘、光驱，剩下的都是真盘
100 * rate(node_disk_io_time_seconds_total{device!~"loop.*|ram.*|sr.*"}[5m])

# ② 只看某一块盘：本文实例是 vda（换成你自己的设备名）
100 * rate(node_disk_io_time_seconds_total{device="vda"}[5m])

# ③ 吞吐（MiB/s）：读和写分开看
rate(node_disk_read_bytes_total{device="vda"}[5m]) / 1024 / 1024
rate(node_disk_written_bytes_total{device="vda"}[5m]) / 1024 / 1024

# ④ IOPS：每秒完成多少次读写
rate(node_disk_reads_completed_total{device="vda"}[5m])
rate(node_disk_writes_completed_total{device="vda"}[5m])

# ⑤ 平均每次 IO 的耗时（毫秒）：单次延迟，比吞吐更能反映"卡不卡"
1000 * rate(node_disk_read_time_seconds_total{device="vda"}[5m])
     / rate(node_disk_reads_completed_total{device="vda"}[5m])
```

**为什么这里用"黑名单"而不是"白名单"**：网上很多写法是 `device=~"sd.*|nvme.*"`，看着合理，但在云主机上会**一条数据都查不到**——本文这台机器的系统盘是 `vda`（KVM/VirtIO），既不是 `sd` 开头也不是 `nvme` 开头。白名单一定会漏，黑名单只排掉"肯定不想要的"：

| 模式 | 排掉的东西 | 理由 |
|------|-----------|------|
| `loop.*` | 回环设备（snap、镜像挂载） | 不是真实磁盘，读它没意义 |
| `ram.*` | 内存盘 | 同上 |
| `sr.*` | 光驱 | 本文实例就有一个 `sr0`（QEMU_DVD-ROM） |

另外两个细节：

- 如果用了 LVM / 磁盘加密，还会多出 `dm-0`、`dm-1`。它们是**上层映射**，IO 会被重复计数（物理盘一次、映射层一次），看图时按需排除 `dm-.*`。
- **繁忙度可能超过 100%**（NVMe、多队列并行时一个设备能同时处理多个 IO），别当成 bug。

⑤ 这条式子有除法，如果某一刻没有读操作，分母为 0，结果是 `NaN`（图上线就断了）。想避免可以加个保护：

```promql
# 分母为 0 时用 clamp_min 兜底成 1，避免 NaN 把曲线打断
1000 * rate(node_disk_read_time_seconds_total{device="vda"}[5m])
     / clamp_min(rate(node_disk_reads_completed_total{device="vda"}[5m]), 1)
```

顺带一个直观的校验：本文实例的 `node_disk_io_time_seconds_total{device="vda"}` 是 6310 秒，开机 29.9 天≈258 万秒，也就是这块盘**平均只有 0.24% 的时间在忙**——一台闲置的博客服务器，符合预期。

### 4.4 网络

```promql
# ① 网卡出口带宽（Mbps）：字节/秒 × 8 换成 bit，再除 1e6
8 * rate(node_network_transmit_bytes_total{device="eth0"}[5m]) / 1e6

# ② 网卡入口带宽（Mbps）
8 * rate(node_network_receive_bytes_total{device="eth0"}[5m]) / 1e6

# ③ 所有真实网卡一起看：排掉回环、容器网桥、veth 对
8 * rate(node_network_receive_bytes_total{device!~"lo|veth.*|docker.*|br-.*"}[5m]) / 1e6

# ④ 包速率（pps）：小包攻击时带宽不高但 pps 爆炸，看这个才看得出
rate(node_network_receive_packets_total{device="eth0"}[5m])

# ⑤ 错误包 / 丢包速率：非 0 就要查网线、网卡、交换机
rate(node_network_receive_errs_total{device="eth0"}[5m])
rate(node_network_receive_drop_total{device="eth0"}[5m])
```

`device="eth0"` 是最常见的名字，但**别假设它一定存在**：物理机常见 `ens33`、`enp0s3`，云主机常见 `eth0`、`ens5`，容器里还可能只有 `eth0@if123`。用 4.0 里那条命令先查一遍最稳。

这里有个会算出**负数**的坑：很多人想用 `节点速率 / node_network_speed_bytes` 算"带宽利用率"，但**虚拟网卡的 `speed_bytes` 读不到真实速率**。本文实例的 `eth0` 这个值是 `-125000`（负的！），一除就得到负的利用率。要算占比，就按网卡规格手工写分母（1 Gbps = 10⁹ bit/s），别信这个值：

```promql
# 带宽利用率（%）：按 1 Gbps 网卡手工写分母，稳妥
100 * 8 * rate(node_network_transmit_bytes_total{device="eth0"}[5m]) / 1e9
```

带宽用 `1e6` 还是 `1024*1024`？网络带宽的"兆"按十进制算（1 Mbps = 10⁶ bit/s），所以用 `1e6`；如果你要"MiB/s"这种存储口径，就别乘 8、改成除 `1024^2`。

### 4.5 负载、开机时长、连接数

```promql
# ① 1/5/15 分钟平均负载（原始值，单位是"可运行 + 不可中断的进程数"）
node_load1
node_load5
node_load15

# ② 负载 ÷ 核数：大于 1 才说明真的排队了，跨机型比较必须用这个
node_load1 / on (instance) count by (instance) (node_cpu_seconds_total{mode="idle"})

# ③ 开机时长（天）
(time() - node_boot_time_seconds) / 86400

# ④ TCP 已建立连接数 / TIME_WAIT 数量
node_netstat_Tcp_CurrEstab
node_sockstat_TCP_tw

# ⑤ 文件描述符使用率（%）：句柄泄漏的直观指标
100 * node_filefd_allocated / node_filefd_maximum

# ⑥ 运行中 / 阻塞中的进程数：load 高时用它区分"在算"还是"在等 IO"
node_procs_running
node_procs_blocked

# ⑦ NTP 时间同步状态：1 已同步，0 未同步
node_timex_sync_status

# ⑧ conntrack 表使用率（%）：NAT 场景下满了会拒绝新连接
100 * node_nf_conntrack_entries / node_nf_conntrack_entries_limit

# ⑨ OOM 次数：非 0 说明内核真的杀过进程
node_vmstat_oom_kill
```

⑤ 有个陷阱：`node_filefd_maximum` 取的是 `ulimit -n`，很多机器上它是 `9223372036854775807`（即 unlimited）。本文实例就是这样，`maximum = 9.2e18`，于是这个"使用率"永远是 0.00%，看着像坏了。**这种情况看绝对值（`node_filefd_allocated`）就好，别算百分比**。

② 这条是**向量匹配**的经典例子，值得单独说一句：左边的 `node_load1` 带 `instance` 和 `job` 两个标签，右边的 `count by (instance)` 只有 `instance`，两边标签不一致时默认匹配会失败（结果为空）。加上 `on (instance)` 表示"**只按 instance 对齐**"，除法才成立。后面第六节会专门讲这个机制。

⑦⑧⑨ 在 node_exporter 1.12.1 上都实测存在，且都是排查线上问题的常用项：时间不同步会让 `rate()` 算出诡异的尖刺，conntrack 满了表现为"新连接随机失败"，`oom_kill` 非 0 则是内存真的被压爆了。

## 五、应用指标：QPS、错误率、延迟

机器指标看"活得好不好"，应用指标看"干得好不好"。业界习惯看四个（Google SRE 的"黄金信号"）：**流量、错误、延迟、饱和度**。

下面假设你的应用暴露了 `http_requests_total{method, path, status}` 这个计数器，以及 `http_request_duration_seconds` 这个直方图——**换成你自己的指标名即可，结构完全一样**。

> **重要提醒**：本节所有指标**都不在 node_exporter 里**。node_exporter 只报操作系统层面的数字（CPU、内存、磁盘、网络），它不知道你处理了几个 HTTP 请求。所以在一台只装了 node_exporter 的机器上查 `http_requests_total`，结果一定是空的——这不是表达式的问题。
>
> 先确认它到底存不存在：
>
> ```bash
> # 有输出 => 应用已经暴露了该指标；空 => 该指标不存在，先解决采集
> curl -s http://<exporter地址>:9100/metrics | grep '^http_requests_total'
>
> # 或者在 Prometheus 里直接查指标名列表
> curl -sG http://localhost:9090/api/v1/label/__name__/values \
>   --data-urlencode 'match[]={__name__=~".*http_request.*"}'
> ```
>
> 这些指标来自你自己的服务（Go 用 client_golang、Java 用 Micrometer、Python 用 prometheus_client 埋点），或者来自 Nginx ingress、Envoy、APM 这类中间件。

### 5.1 流量：QPS

```promql
# ① 全局 QPS：所有实例、所有接口加起来
sum(rate(http_requests_total[5m]))

# ② 按接口拆：哪个 path 最热
sum by (path) (rate(http_requests_total[5m]))

# ③ 按状态码拆：2xx / 3xx / 4xx / 5xx 各多少
sum by (status) (rate(http_requests_total[5m]))
```

`sum(rate(...))` 这个组合要理解成"**先算速率，再求和**"，顺序不能反：`rate(sum(...))` 是错的——`sum` 之后只剩一条序列，虽然也能算，但一旦有实例掉线、标签变化，计数器合并会引入假跳变。**先 `rate` 后 `sum`** 是标准写法。

### 5.2 错误：错误率百分比

```promql
# ① 5xx 占比（%）：分母是所有请求
100 * sum(rate(http_requests_total{status=~"5.."}[5m]))
    / sum(rate(http_requests_total[5m]))

# ② 4xx + 5xx 一起算"非成功请求"占比
100 * sum(rate(http_requests_total{status!~"2..|3.."}[5m]))
    / sum(rate(http_requests_total[5m]))
```

如果某段时间**一个请求都没有**，分母为 0，结果是 `NaN`，图表上会出现断线甚至告警误判。两个兜底写法：

```promql
# 写法 A：先过滤掉没有流量的时刻（推荐用于看板）
(100 * sum(rate(http_requests_total{status=~"5.."}[5m]))
      / sum(rate(http_requests_total[5m]))) > 0

# 写法 B：没数据时补 0，让曲线连续（推荐用于告警）
(100 * sum(rate(http_requests_total{status=~"5.."}[5m]))
      / sum(rate(http_requests_total[5m]))) or vector(0)
```

`or vector(0)` 的意思是"左边没结果时，返回一个 0"——这是 PromQL 里最实用的一个小技巧。

### 5.3 延迟：分位数怎么算

延迟不能用平均值看。平均 50ms 可能意味着 99% 的请求 10ms、1% 的请求 4 秒——用户体验早就崩了，平均值却很好看。所以要看**分位数（P99、P95）**。

前提是你的应用暴露的是**直方图（histogram）**，也就是一堆 `_bucket` 序列，每条带一个 `le`（小于等于）标签：

```promql
# P99 延迟（秒）：99% 的请求都快于这个值
histogram_quantile(0.99,
  sum by (le) (rate(http_request_duration_seconds_bucket[5m])))

# P95 / P50 同理，只改第一个参数
histogram_quantile(0.95,
  sum by (le) (rate(http_request_duration_seconds_bucket[5m])))

# 按接口分别算 P99：分组标签必须一起写进 by()，而且 le 不能丢
histogram_quantile(0.99,
  sum by (le, path) (rate(http_request_duration_seconds_bucket[5m])))
```

三个必须记住的点：

1. **`by (le)` 里的 `le` 绝对不能省**。`histogram_quantile` 靠 `le` 把桶排好序再插值，丢了它直接报错。
2. **结果是估算值**，精度取决于桶的划分。桶太粗（比如只有 0.1 / 1 / 10 秒），P99 就只是"落在 1 到 10 秒之间"的粗略插值。
3. **分位数不能求平均**。把十台机器的 P99 加起来除以 10，得到的不是整体的 P99。要算整体，就得**先把桶加起来再算分位数**——上面 `sum by (le)` 干的就是这件事。

如果只想要平均延迟（很多时候够用），用直方图自带的 `_sum` 和 `_count`：

```promql
# 平均延迟（秒）= 总耗时 / 总次数
sum(rate(http_request_duration_seconds_sum[5m]))
  / sum(rate(http_request_duration_seconds_count[5m]))
```

### 5.4 饱和度与 TopK

```promql
# ① 当前正在处理的请求数（gauge，直接取值）
sum(http_requests_in_flight)

# ② 线程池 / 队列积压：持续上涨说明消费不过来
sum(worker_queue_length)

# ③ TopK：流量最大的 5 个实例，排查"谁在打满"
topk(5, sum by (instance) (rate(http_requests_total[5m])))

# ④ 最慢的 5 个接口（P99 排序）
topk(5, histogram_quantile(0.99,
  sum by (le, path) (rate(http_request_duration_seconds_bucket[5m]))))
```

`topk` 有个小脾气：它的结果会随时间**换人**，图上表现为几条线互相"顶替"。如果画的是多实例对比图，用 `topk` 反而不如直接全画出来。

## 六、聚合与标签运算：让结果对得上号

### 6.1 聚合函数一览

| 函数 | 作用 | 典型用法 |
|------|------|---------|
| `sum` | 求和 | `sum(rate(x[5m]))` 算总量 |
| `avg` | 平均 | `avg by (instance) (rate(cpu[5m]))` |
| `min` / `max` | 最小 / 最大 | `max by (instance) (node_load1)` |
| `count` | 计数 | `count(up == 1)` 数存活实例 |
| `quantile` | 分位数（用于 gauge） | `quantile(0.9, node_load1)` |
| `topk` / `bottomk` | 取前 / 后 N | `topk(5, ...)` |
| `stddev` | 标准差 | 判断"是不是只有一台异常" |
| `group` | 只保留标签，值为 1 | 做存在性判断 |
| `count_values` | 按值分组计数 | 统计"多少台机器是同一个版本" |

`by` 和 `without` 是一对反义：

```promql
# by：结果只保留列出的标签
sum by (instance) (rate(node_network_receive_bytes_total[5m]))

# without：结果丢掉列出的标签，其余全保留
sum without (device) (rate(node_network_receive_bytes_total[5m]))
```

### 6.2 二元运算的匹配规则（最容易出错的地方）

两个向量做 `+ - * /` 时，Prometheus 要判断"**哪条和哪条配对**"。默认规则很严格：**所有标签完全一致才配对**，差一个就配不上，结果为空。

三个修饰符解决全部问题：

```promql
# ① on：只按指定标签配对（常用于两边标签不一致）
node_load1 / on (instance) count by (instance) (node_cpu_seconds_total{mode="idle"})

# ② ignoring：忽略某个标签后再配对（常用于一边多了个标签）
sum by (instance) (rate(node_network_receive_bytes_total[5m]))
  / ignoring (device) count by (instance) (node_cpu_seconds_total{mode="idle"})

# ③ group_left：一对多，把右边某个标签"抄"到左边结果上
(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100
  * on (instance) group_left (nodename) node_uname_info
```

③ 是很实用的一招：`node_uname_info` 里有 `nodename`（主机名），把它乘上去，Grafana 图例就能写 `{% raw %}{{nodename}}{% endraw %}` 而不是一串 IP。注意 `group_left` 后面括号里写的是"**要从右边带过来哪些标签**"。

### 6.3 时间偏移：和昨天、上周比

```promql
# ① 和 1 天前同一时刻比：今天的 QPS 是昨天的百分之几
100 * sum(rate(http_requests_total[5m]))
    / sum(rate(http_requests_total[5m] offset 1d))

# ② 和 1 周前比
sum(rate(http_requests_total[5m] offset 1w))

# ③ 过去 1 小时的最大值（区间套区间，叫子查询）
max_over_time(rate(node_cpu_seconds_total{mode="idle"}[5m])[1h:1m])

# ④ 过去 1 小时的平均可用性（%）：up 为 1 表示抓取成功
avg_over_time(up{job="node"}[1h]) * 100
```

`offset` 是"把时间轴整体往回拨"，`@` 是"固定在某个时刻"（`@ end()` 表示对齐到查询结束时间）。排查"昨晚 3 点到底发生了什么"时，`@` 特别好用。

### 6.4 三个救命小函数

```promql
# ① absent：指标彻底消失时报警（比 up == 0 更早发现问题）
absent(up{job="node"})

# ② clamp_min / clamp_max：给结果加上下限，防止负值或除零
clamp_min(100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes), 0)

# ③ changes：gauge 变化次数，用来发现进程重启
changes(process_start_time_seconds[1h]) > 0
```

`absent()` 解决的是"**没数据**"这种最危险的故障：机器直接挂了、exporter 停止上报，`up == 0` 可能压根没有序列可判，而 `absent()` 会在序列消失时返回 1。

## 七、把查询变成规则：录制规则与告警规则

看板上的表达式天天重复算，不如让 Prometheus 定时算好存成新指标，这就是**录制规则（recording rule）**；把表达式加上"持续多久"变成条件，就是**告警规则（alerting rule）**。两者写在同一个文件里。

新建 `/etc/prometheus/rules/rules.yml`（Docker 部署见下一节）：

{% raw %}
```yaml
groups:
  - name: host-and-app                    # 规则组名，随便起，会显示在 Prometheus 界面上
    interval: 30s                         # 每 30 秒算一次；不写则用全局 evaluation_interval
    rules:
      # ============ 一、录制规则：把常用表达式固化成新指标 ============
      # 命名惯例：级别:指标名:运算，冒号分隔，一眼看出聚合维度和算法
      - record: instance:node_memory_utilization:ratio     # 新指标名（0~1 的比例）
        expr: 1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes
                                                           # 与你手写的那条同源，只是不乘 100
      - record: instance:node_cpu_utilization:ratio        # CPU 使用率（0~1）
        expr: 1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))
                                                           # 先按实例平均空闲率，再用 1 减
      - record: instance:node_filesystem_utilization:ratio # 磁盘使用率（0~1）
        expr: 1 - node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"}
                 / node_filesystem_size_bytes{fstype!~"tmpfs|overlay"}
      - record: job:http_requests:rate5m                   # 按 job 汇总的 QPS
        expr: sum by (job) (rate(http_requests_total[5m]))
                                                           # 先 rate 后 sum，顺序不能反

      # ============ 二、告警规则：条件为真且持续 for 时长才真正触发 ============
      - alert: NodeMemoryHigh                              # 告警名，通知里会用到
        expr: 100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) > 85
                                                           # 表达式返回非空且有值 => 条件成立
        for: 10m                                           # 持续 10 分钟才从 pending 变 firing，防抖
        labels:
          severity: warning                                # 自定义标签，Alertmanager 用它做路由
        annotations:
          summary: '内存使用率偏高：{{ $labels.instance }}'   # 标题，$labels 可取任意标签
          description: '当前 {{ $value | printf "%.1f" }}%，已持续 10 分钟超过 85%'
                                                           # $value 是表达式的计算结果

      - alert: NodeFilesystemWillFull                      # 预测型告警：按趋势算"多久会满"
        expr: predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4 * 3600) < 0
                                                           # 用 6 小时数据线性外推 4 小时后是否 <= 0
        for: 5m
        labels:
          severity: critical
        annotations:
          summary: '根分区预计 4 小时内写满：{{ $labels.instance }}'
          description: '按最近 6 小时的增长速度外推，可用空间将在 4 小时内耗尽'

      - alert: NodeFilesystemReadOnly                      # 文件系统变只读，通常要立刻人工介入
        expr: node_filesystem_readonly == 1
        for: 1m
        labels:
          severity: critical
        annotations:
          summary: '文件系统只读：{{ $labels.instance }} {{ $labels.mountpoint }}'

      - alert: HttpErrorRateHigh                           # 应用错误率告警
        expr: 100 * sum(rate(http_requests_total{status=~"5.."}[5m]))
                   / sum(rate(http_requests_total[5m])) > 5
                                                           # 5xx 占比超过 5%
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: '5xx 错误率超过 5%'
          description: '当前 {{ $value | printf "%.2f" }}%，持续 5 分钟'
```
{% endraw %}

然后在 `prometheus.yml` 里把规则文件挂进去（只需两行）：

```yaml
global:
  scrape_interval: 15s          # 抓取间隔：每 15 秒去各 exporter 拉一次数据
  evaluation_interval: 15s      # 规则评估间隔：每 15 秒算一遍告警/录制规则

rule_files:
  - /etc/prometheus/rules/rules.yml   # 规则文件路径（容器内路径）

scrape_configs:
  - job_name: node              # 任务名，会成为该任务所有指标的 job 标签
    static_configs:
      - targets: ['node-exporter:9100']   # 要抓取的目标地址列表
  - job_name: prometheus        # 顺手把 Prometheus 自己也监控起来
    static_configs:
      - targets: ['localhost:9090']
```

改完先校验语法，再重载——**不要直接重启**，`/-/reload` 是热加载：

```bash
# 校验规则文件语法（容器内执行，路径换成你的实际路径）
docker exec prom promtool check rules /etc/prometheus/rules/rules.yml

# 热加载配置（需要启动参数带 --web.enable-lifecycle）
curl -X POST http://localhost:9090/-/reload
```

## 八、动手：5 分钟把上面所有表达式跑一遍

光看不动手，第二天就忘。下面这套 `docker-compose.yml` 起三个容器，`node_exporter` 抓本机指标，`Prometheus` 存算，`Grafana` 画图，一条命令全起来，上一节的所有表达式都能直接验证。

新建一个空目录，放两个文件：

**`prometheus.yml`**

```yaml
global:
  scrape_interval: 15s            # 每 15 秒抓一次；表达式里的 [5m] 就是它的 20 倍，足够稳
  evaluation_interval: 15s        # 每 15 秒算一次规则

rule_files:
  - /etc/prometheus/rules/rules.yml   # 规则文件（可先注释掉，等第七节写好了再打开）

scrape_configs:
  - job_name: node                      # 主机指标任务
    static_configs:
      - targets: ['node-exporter:9100'] # 容器名即主机名，compose 内部自动解析
  - job_name: prometheus                # 自监控任务
    static_configs:
      - targets: ['localhost:9090']     # Prometheus 自己的端口
```

**`docker-compose.yml`**

```yaml
services:
  prometheus:
    image: prom/prometheus:latest            # 官方镜像，生产环境建议锁定具体版本号
    container_name: prom
    ports:
      - "9090:9090"                          # 9090 是 Web UI + 查询接口
    volumes:
      - ./prometheus.yml:/etc/prometheus/prometheus.yml:ro   # 挂配置文件，只读
      - ./rules.yml:/etc/prometheus/rules/rules.yml:ro       # 挂规则文件（没写就先建个空文件）
      - prom-data:/prometheus                # 数据卷，容器删了历史数据还在
    command:
      - --config.file=/etc/prometheus/prometheus.yml          # 指定配置文件
      - --storage.tsdb.retention.time=15d                     # 数据保留 15 天
      - --web.enable-lifecycle                                # 打开 /-/reload 热加载
    restart: unless-stopped

  node-exporter:
    image: prom/node-exporter:latest
    container_name: node-exporter
    ports:
      - "9100:9100"                          # 指标暴露端口，浏览器可直接访问 /metrics
    pid: host                                # 用宿主机的 PID 命名空间，才能看到宿主机进程
    volumes:
      - /:/host:ro,rslave                    # 把宿主机根目录挂进来（只读 + 递归传播）
    command:
      - --path.rootfs=/host                  # 告诉 exporter 从哪里读 proc / sys
    restart: unless-stopped

  grafana:
    image: grafana/grafana:latest
    container_name: grafana
    ports:
      - "3000:3000"                          # Grafana Web 界面
    environment:
      - GF_SECURITY_ADMIN_PASSWORD=admin     # 初始管理员密码，登录后记得改
    restart: unless-stopped

volumes:
  prom-data:                                 # 声明上面用到的具名数据卷
```

启动并验证：

```bash
# 1. 起服务（在 docker-compose.yml 所在目录执行）
docker compose up -d

# 2. 看三个容器是否都 Up
docker compose ps

# 3. 确认抓取目标状态：两个 target 都应是 "health":"up"
curl -s http://localhost:9090/api/v1/targets | head -c 800

# 4. 先查你这台机器的设备名（vda？sda？nvme0n1？），后面所有 device= 都要对上
curl -s http://localhost:9100/metrics | grep '^node_disk_info' | grep -o 'device="[^"]*"' | sort -u

# 5. 直接查"内存使用率"，返回 JSON（-G 让参数拼到 URL 上，--data-urlencode 负责转义）
curl -sG http://localhost:9090/api/v1/query \
  --data-urlencode 'query=100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)'

# 6. 命令行直接跑表达式（比翻网页快，适合脚本里用）
docker exec prom promtool query instant http://localhost:9090 \
  '100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)'
```

打开 `http://localhost:9090/graph`，把本篇文章的任意表达式粘进输入框，切到 **Graph** 页签就能看到曲线；Grafana 在 `http://localhost:3000`（账号 `admin` / 密码 `admin`），数据源填 `http://prometheus:9090` 即可。

> 一个诚实的提醒：在 Windows / macOS 的 Docker Desktop 上，这个 `node_exporter` 看到的是**虚拟机**的指标，不是你真实电脑的。想要真实数据，把 exporter 直接装到宿主机上（二进制或用 `--network=host` 部署）再改 `targets` 地址。

如果某个指标名不确定，别猜，直接翻 exporter 的原始输出：

```bash
# 抓 node_exporter 的全部指标，按关键字过滤（-i 忽略大小写）
curl -s http://localhost:9100/metrics | grep -i memavailable

# 在 Prometheus 里查"有哪些指标名包含 memory"
curl -sG http://localhost:9090/api/v1/label/__name__/values \
  --data-urlencode 'match[]={__name__=~"node_memory.*"}'
```

## 九、常见坑与排错对照表

| 现象 | 原因 | 怎么解 |
|------|------|--------|
| `node_disk_*` 一条数据都没有 | `device` 写成了 `sd.*`/`nvme.*`，而机器上是 `vda`/`xvda` | 用 4.0 的命令查真实设备名；或改成黑名单 `device!~"loop.*\|ram.*\|sr.*"` |
| 磁盘图里混进一堆奇怪设备 | 没排除 `loop0`、`sr0`（光驱）、`dm-0` | 先 `grep '^node_disk_info'` 看清楚再过滤 |
| Swap 使用率没有数据 | 机器没启用 swap，`SwapTotal = 0` 导致除零 | 先查 `node_memory_SwapTotal_bytes > 0`，没 swap 就跳过这条 |
| fd 使用率永远是 0% | `node_filefd_maximum` 是 `9.2e18`（ulimit unlimited） | 看 `node_filefd_allocated` 绝对值，别算百分比 |
| 带宽利用率算出来是负数 | 虚拟网卡 `node_network_speed_bytes` 为负（实测 `-125000`） | 别拿它当分母，按网卡规格手工写 `1e9` |
| 查 `http_requests_total` 是空的 | 这是应用指标，node_exporter 不提供 | 应用自己埋点暴露，或换用 ingress / APM 的指标 |
| 图上一条线都没有 | `rate()` 区间内样本不足 2 个 | 区间放大到抓取间隔的 4 倍以上，如 `[1m]` 起步 |
| 使用率显示 800% | 忘加 `avg by (instance)`，8 个核被加起来了 | CPU 空闲率用 `avg`；求和类才用 `sum` |
| 内存常年 90%+ 但机器很闲 | 用了 `MemFree` 而不是 `MemAvailable` | 换成 `node_memory_MemAvailable_bytes` |
| 磁盘 100% 但还能写 | 用了 `free` 而不是 `avail`（root 预留 5%） | 换成 `node_filesystem_avail_bytes` |
| 二元运算结果为空 | 两边标签不一致，默认匹配失败 | 加 `on(...)` / `ignoring(...)` / `group_left` |
| 错误率曲线突然断开 | 分母为 0，结果是 `NaN` | 套 `> 0` 过滤，或 `or vector(0)` 补零 |
| `histogram_quantile` 报错 | `by()` 里漏了 `le` | 必须 `sum by (le) (...)` |
| P99 比单机 P99 还低 | 把各实例 P99 求了平均 | 先 `sum by (le)` 合并桶，再算分位数 |
| 重启后 QPS 出现巨大尖刺 | 对 `sum` 结果再套 `rate`，计数器合并产生假增量 | 先 `rate` 再 `sum` |
| 告警一直 pending 不触发 | `for` 时长内表达式出过空值/断点 | 检查数据连续性；必要时缩短 `for` |
| 告警"闪断"反复通知 | 阈值卡在临界值，来回穿越 | 用 `for` 防抖，或加 `keep_firing_for` |
| Grafana 区间改了但曲线没变 | 表达式里写死了 `[5m]` | 用 `$__rate_interval` 跟随面板自动调整 |
| 查询超时 / 内存暴涨 | 高基数：标签里塞了用户 ID、请求 ID | 标签只区分"类别"，`by()` 提前降基数 |

再补三个容易被忽略的行为差异：

1. **比较运算默认是"过滤"，不是"返回布尔值"**。`up == 0` 只返回满足条件的序列，其余丢掉；想要 0/1 结果得写 `up == bool 0`。
2. **`rate()` 的时间窗口是"向左看"**。`[5m]` 表示从当前时刻往前 5 分钟，不是"每 5 分钟算一次"。所以它天然是滑动窗口，相邻两次计算会有重叠。
3. **`by` 之后标签就没了**。`sum without (device)` 保留 instance，`sum by (instance)` 只保留 instance——写告警注解时 `{% raw %}{{ $labels.xxx }}{% endraw %}` 取不到标签，八成是被聚合掉了。

## 十、总结：把公式背下来，比背指标名有用

监控指标名成百上千，但表达式套路就那么几个：

| 你想知道 | 模板 | 例子 |
|---------|------|------|
| **占比 / 使用率** | `100 * (1 - 可用 / 总量)` | 内存、磁盘、inode、swap |
| **多核平均使用率** | `100 * (1 - avg by (instance) (rate(空闲[5m])))` | CPU |
| **每秒速率** | `rate(计数器[5m])` | QPS、IOPS、包速率 |
| **每秒字节转带宽** | `8 * rate(字节计数[5m]) / 1e6` | 网卡 Mbps |
| **错误占比** | `100 * sum(rate(错误[5m])) / sum(rate(总数[5m]))` | 5xx 比例 |
| **分位数** | `histogram_quantile(0.99, sum by (le) (rate(_bucket[5m])))` | P99 延迟 |
| **趋势预测** | `predict_linear(可用空间[6h], 4*3600) < 0` | 磁盘将满 |
| **是否在报数** | `absent(指标)` / `up == 0` | 探活 |

一句话口诀：**counter 看 `rate`，gauge 看现值，占比用 `1 - A/B`，分位数先合桶再插值，聚合先 `rate` 后 `sum`。**

最后是纯表达式速查，可以直接复制（不带注释，粘贴即用）：

```promql
# 说明：device 请换成你机器上真实的名字（本文实例是 vda，不是 nvme0n1）
(1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)) * 100
100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])))
sum by (instance, mode) (rate(node_cpu_seconds_total[5m])) * 100
100 * (1 - node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes{fstype!~"tmpfs|overlay"})
100 * (1 - node_filesystem_files_free{fstype!~"tmpfs|overlay"} / node_filesystem_files{fstype!~"tmpfs|overlay"})
100 * rate(node_disk_io_time_seconds_total{device!~"loop.*|ram.*|sr.*"}[5m])
rate(node_disk_read_bytes_total{device="vda"}[5m]) / 1024 / 1024
rate(node_disk_written_bytes_total{device="vda"}[5m]) / 1024 / 1024
rate(node_disk_reads_completed_total{device="vda"}[5m])
8 * rate(node_network_transmit_bytes_total{device="eth0"}[5m]) / 1e6
8 * rate(node_network_receive_bytes_total{device="eth0"}[5m]) / 1e6
rate(node_network_receive_errs_total{device="eth0"}[5m])
rate(node_network_receive_drop_total{device="eth0"}[5m])
node_load1 / on (instance) count by (instance) (node_cpu_seconds_total{mode="idle"})
(time() - node_boot_time_seconds) / 86400
100 * node_filefd_allocated / node_filefd_maximum
100 * node_nf_conntrack_entries / node_nf_conntrack_entries_limit
sum(rate(http_requests_total[5m]))
sum by (path) (rate(http_requests_total[5m]))
100 * sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))
histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket[5m])))
sum(rate(http_request_duration_seconds_sum[5m])) / sum(rate(http_request_duration_seconds_count[5m]))
topk(5, sum by (instance) (rate(http_requests_total[5m])))
predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4 * 3600) < 0
avg_over_time(up{job="node"}[1h]) * 100
absent(up{job="node"})
```

延伸阅读：

- [《VictoriaMetrics 入门：给监控数据找一个又省又快的"大仓库"》]({% post_url 2026-11-23-victoriametrics-guide %})——想把这些查询用在长周期存储上，先搞懂 MetricsQL 与 PromQL 的关系；
- [《CentOS Stream 9 安装 VictoriaMetrics》]({% post_url 2026-10-13-centos-stream-9-victoriametrics-install %})——把 PromQL 换成一个更省资源的执行引擎；
- [《CentOS Stream 9：Prometheus 对接 VictoriaMetrics 长期存储》]({% post_url 2026-10-15-prometheus-victoriametrics-integration %})——用 `remote_write` 把本文的指标留上一年。
