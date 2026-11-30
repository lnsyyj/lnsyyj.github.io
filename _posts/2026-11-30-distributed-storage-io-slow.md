---
layout: post
title: 分布式存储为什么读写慢：从队列深度、IO 栈到 libaio、io_uring 与 SPDK 的完整拆解
description: 用 Little 定律算清队列深度与 IOPS 的关系，逐层走完 Linux IO 栈的每一次拷贝、系统调用与中断，对比 libaio/io_uring/SPDK 的并发模型，并解释 fio 单线程慢多线程快、分布式存储延迟下不去的真正原因；附完整 mermaid 架构图、时序图、IO 栈图与可编译示例。
date: 2026-11-30 00:00:00 +0800
categories: [技术, 存储]
tags: [分布式存储, IO栈, 队列深度, io_uring, SPDK, libaio, fio, blk-mq, Ceph, 性能优化]
---

上一篇讲 NVMe 硬盘时我写过一句话:**AHCI 只有 1 个命令队列、队列深度 32;NVMe 支持 65,535 个队列、每队列 65,535 条命令。** 很多人看完会问:既然硬件队列这么深,为什么我用 fio 单线程一测,还是慢得令人发指?多线程一开,速度立刻翻好几倍?

这篇文章就回答这一个问题,并把它拆成你能动手验证的几层:

- **是分布式软件层并发做得不好吗?** —— 有时是,但更多时候是"你没给它足够的并发"。
- **是没有多线程并发写算法吗?** —— 现代存储系统都有,但算法需要"在飞的 IO"才能发挥。
- **是队列深度不够吗?** —— 大多数时候,是的。而且队列深度在软件层有好几种具体形态。
- **队列深度到底体现在哪?** —— fio 的 `iodepth`、io_uring 的 SQ 环、blk-mq 的 tag、NVMe 的 SQ 环,是同一件事在不同层的投影。

> 一句话结论:**硬件早就准备好并发了,慢通常是因为软件没把请求"同时"送下去。** 单线程 QD=1 时,哪怕盘能跑 100 万 IOPS,你也只能拿到 `1 ÷ 延迟` 这么多——延迟 100 微秒就是 1 万 IOPS,封顶了。

---

## 〇、先建立直觉:一个厨房比喻

把存储系统想成一家餐厅:

| 组件 | 对应现实 |
| --- | --- |
| 你的程序 | 点菜的服务员 |
| 队列深度 | **服务员一次能端几张订单进厨房** |
| CPU / 系统调用 | 服务员跑腿送单 |
| 内核 IO 栈 | 传菜通道 + 厨房调度台 |
| SSD | 厨房里的厨师 |
| 网络(分布式) | 把订单送到分店、再把菜送回来 |

- **单线程 QD=1**:服务员拿一张单子跑到厨房,站在旁边等菜做好,端回去,再跑第二趟。**厨师 90% 时间在等下一张单子。**
- **多线程 / 深队列**:一次端 64 张单子进厨房,厨师不停地做,服务员也不用来回跑。

**关键洞察:单线程慢,不是厨师慢,是"送单的人只有一双脚"。** 提升并发有两种办法:

1. **多雇服务员**(多线程,numjobs);
2. **让一个服务员一次拿更多单**(异步 IO + 队列深度,iodepth)。

前者要付"多个人来回跑"的成本(线程切换、锁),后者才是现代异步 IO 的核心思路。

---

## 一、Linux IO 栈全景:一次读写到底穿过多少层

### 1.1 架构图

```mermaid
flowchart TB
    subgraph APP["① 应用层 · 你的程序"]
        A1["同步 IO<br/>read / write / pread"]
        A2["libaio<br/>io_submit + io_getevents"]
        A3["io_uring<br/>共享内存 SQ / CQ 环"]
        A4["SPDK<br/>用户态 NVMe 驱动<br/>直接操作 PCIe 寄存器"]
    end

    subgraph SYS["② 系统调用边界 · 用户态↔内核态"]
        S1["sys_read / sys_write"]
        S2["io_submit / io_getevents"]
        S3["io_uring_enter<br/>SQPOLL 模式下可省掉"]
        S4["无 syscall · 用户态轮询 doorbell"]
    end

    subgraph VFS["③ VFS 与文件系统层"]
        V1["虚拟文件系统 VFS<br/>统一 file / inode 接口"]
        V2["页缓存 Page Cache<br/>命中就不用下盘"]
        V3["文件系统 ext4 / xfs / btrfs<br/>块号分配、日志"]
    end

    subgraph BLOCK["④ 块层 · blk-mq"]
        B1["软件暂存队列<br/>每个 CPU 一个,每队列一把锁"]
        B2["IO 调度器<br/>none / mq-deadline / kyber / bfq"]
        B3["硬件派发队列<br/>映射到设备的提交队列"]
        B4["tag 管理<br/>每个在飞 IO 一个编号"]
    end

    subgraph DRV["⑤ 设备驱动层 · NVMe 驱动"]
        D1["构造 SQ Entry<br/>写提交队列环"]
        D2["按 doorbell<br/>通知 SSD 有活"]
        D3["中断 / 轮询<br/>收割完成队列 CQ"]
    end

    subgraph DEV["⑥ 硬件层"]
        H1["NVMe SSD<br/>多通道并行<br/>内部还有 GC / FTL"]
    end

    A1 --> S1
    A2 --> S2
    A3 --> S3
    A4 --> S4
    S1 --> V1
    S2 --> V1
    S3 --> V1
    V1 --> V2
    V2 -->|"未命中 / O_DIRECT 绕过"| V3
    V3 --> B1
    B1 --> B2 --> B3
    B3 --> B4
    B4 --> D1 --> D2 --> H1
    H1 --> D3
    D3 -.->|"完成事件向上传递"| A2
    D3 -.-> A3
    S4 -.->|"用户态直接轮询 CQ"| A4
```

### 1.2 每一层在干什么

| 层 | 职责 | 慢在哪里 |
| --- | --- | --- |
| **应用层** | 决定用同步还是异步、队列多深 | QD=1、同步阻塞,是头号原因 |
| **系统调用** | 用户态切到内核态 | 每次切换约几百纳秒到几微秒,百万 IOPS 下压垮 CPU |
| **VFS** | 统一文件接口 | 路径解析、权限检查 |
| **页缓存** | 缓存热点数据 | 命中是加速;未命中多一次拷贝 |
| **文件系统** | 逻辑块号分配、日志 | 元数据更新、日志刷盘 |
| **块层 blk-mq** | 请求合并、排序、派发、tag | 软件队列锁竞争、调度器开销 |
| **驱动层** | 写 NVMe SQ、按门铃、收中断 | 中断风暴、完成处理开销 |
| **SSD 硬件** | 真正读写闪存 | 内部 GC、写放大、颗粒延迟 |

**注意 O_DIRECT**:fio 测试通常加 `--direct=1`,意思是**绕过页缓存**,直接让 IO 落到块设备。这样才能测出盘的真实性能,否则测的是内存速度。

### 1.3 IO 栈图:数据在每一层的形态变化

这是"数据经过每个栈"的逐层视图,重点看**同一次请求在不同层叫什么、被谁处理**:

```mermaid
flowchart LR
    subgraph P1["应用 · 用户态"]
        D["char buf[4096]<br/>你的数据缓冲区"]
    end

    subgraph P2["库 · libc / liburing"]
        S["struct io_uring_sqe<br/>提交队列条目<br/>记录操作码、fd、buf、offset"]
    end

    subgraph P3["内核 · VFS / 文件系统"]
        BIO["struct bio<br/>描述一块连续的内存页<br/>和块设备上的扇区"]
    end

    subgraph P4["内核 · 块层"]
        REQ["struct request<br/>由一个或多个 bio 组成<br/>带 tag、派发时间"]
    end

    subgraph P5["内核 · NVMe 驱动"]
        SQE["NVMe SQ Entry<br/>128 字节的命令<br/>写入设备的提交队列环"]
    end

    subgraph P6["SSD 控制器"]
        NAND["闪存颗粒<br/>FTL 把逻辑块号<br/>翻译成物理页地址"]
    end

    D -->|"① 填充 SQE<br/>放进共享 SQ 环"| S
    S -->|"② 内核取出<br/>构造 bio"| BIO
    BIO -->|"③ 合并 / 排序<br/>打包成 request"| REQ
    REQ -->|"④ 分配 tag<br/>写入硬件队列"| SQE
    SQE -->|"⑤ 按门铃 → DMA 取命令<br/>→ 读写闪存"| NAND
    NAND -->|"⑥ 写 CQ → 中断/轮询<br/>→ 逐层回调 → 填 CQE"| S
```

**这张图最关键的一行是⑤→⑥**:一个 IO 从提交到完成,要走一遍完整的往返,**哪怕数据只有 4KB**。所以延迟不可能低于"往返路径上所有环节之和"。

---

## 二、队列深度:软件层到底是什么

### 2.1 三个层面的"队列"

"队列深度"这个词在不同语境下指不同东西,这是最容易把人搞晕的地方:

| 层面 | 名字 | 谁控制 | 意义 |
| --- | --- | --- | --- |
| **应用层** | fio 的 `iodepth`、io_uring 的 SQ 环深度 | 你 | **你允许同时"在飞"多少个 IO** |
| **内核块层** | blk-mq 的 tag 数量、`/sys/block/xxx/queue/nr_requests` | 内核 | 块层最多同时跟踪多少个请求 |
| **设备层** | NVMe 的 SQ 深度、队列对数 | SSD | 硬件最多同时处理多少条命令 |

**三者是串联关系,短板决定整体。** 你把 fio 的 iodepth 开到 1024,但 NVMe 队列只有 128 深,实际在飞的不会超过 128;反过来,NVMe 有 65535 深,你 iodepth=1,那也只有一个在飞。

**所以"队列深度在软件层体现为":你同时提交了多少个尚未完成的 IO 请求。** 它是一个**应用层可以主动控制的并发度参数**。

### 2.2 Little 定律:把 IOPS 算出来

这是解释"单线程为什么慢"的核心公式:

```text
IOPS = 队列深度(QD) ÷ 平均延迟(Latency, 单位秒)
```

推导很直观:如果系统里始终有 QD 个请求在飞,每个请求平均花 L 秒完成,那每秒就能完成 QD/L 个。

**代入真实数字:**

| 场景 | 延迟 | QD | 理论 IOPS 上限 |
| --- | --- | --- | --- |
| 单线程同步,本地 NVMe | 100 μs | 1 | **10,000** |
| 单线程 libaio,depth=32 | 100 μs | 32 | 320,000 |
| 单线程但分布式(1ms RTT) | 1 ms | 1 | **1,000** |
| 分布式 + QD=64 | 1 ms | 64 | 64,000 |

**看到了吗?延迟越高,队列深度越重要。** 本地 NVMe 延迟 100μs,QD=1 还有 1 万 IOPS;分布式存储一次写要 1ms(网络往返 + 副本),QD=1 就只剩 1000 IOPS——**这就是"分布式存储慢"最本质的算术原因。**

### 2.3 自己算:IOPS 与队列深度换算

```python
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qd_calc.py —— 用 Little 定律在队列深度、延迟、IOPS 之间换算。
用法:
    python qd_calc.py --latency-us 100 --qd 1
    python qd_calc.py --latency-us 1000 --target-iops 100000
"""

import argparse  # 解析命令行参数,不用改代码就能试不同场景


def iops_from_qd(qd, latency_us):
    """已知队列深度和延迟,算能达到多少 IOPS。"""
    return qd / (latency_us / 1_000_000)  # 微秒换算成秒后取倒数


def qd_for_iops(target_iops, latency_us):
    """想达到目标 IOPS,需要多深的队列。"""
    return target_iops * latency_us / 1_000_000


def latency_budget(qd, target_iops):
    """给定并发和目标 IOPS,平均延迟不能超过多少。"""
    return qd / target_iops * 1_000_000


def main():
    p = argparse.ArgumentParser(description="Little 定律换算工具")
    p.add_argument("--latency-us", type=float, default=100.0, help="平均延迟(微秒)")
    p.add_argument("--qd", type=float, default=1.0, help="队列深度")
    p.add_argument("--target-iops", type=float, default=0.0, help="目标 IOPS,给了就算所需 QD")
    a = p.parse_args()

    print("\nLittle 定律换算:IOPS = 队列深度 / 延迟")
    print("-" * 52)

    cur = iops_from_qd(a.qd, a.latency_us)       # 当前配置能跑多少
    print(f"当前 QD={a.qd:g}, 延迟={a.latency_us:g}μs → {cur:,.0f} IOPS")

    if a.target_iops > 0:
        need = qd_for_iops(a.target_iops, a.latency_us)  # 算需要多深队列
        print(f"要达到 {a.target_iops:,.0f} IOPS → 需要 QD ≈ {need:.1f}")
        print(f"也就是说,同一时刻要有 {need:.0f} 个 IO 在飞")

        # 给一个直观判断,避免只给数字不给结论
        if a.qd < need:
            print(f"[瓶颈] 你的 QD 只有 {a.qd:g},差 {need / a.qd:.0f} 倍 —— 盘没问题,是没喂饱")
        else:
            print("[队列够] 瓶颈可能在 CPU、网络或存储后端")

    # 额外输出几个典型深度,方便对照
    print("-" * 52)
    for d in (1, 8, 32, 128):
        print(f"  QD={d:3d} → {iops_from_qd(d, a.latency_us):>10,.0f} IOPS")
    print()


if __name__ == "__main__":
    main()
```

**跑一下:**

```bash
# 场景 1:本地 NVMe,延迟 100μs,单线程 QD=1
python qd_calc.py --latency-us 100 --qd 1
# QD=1 → 10,000 IOPS;QD=32 → 320,000 IOPS

# 场景 2:分布式存储,延迟 1ms(1000μs),目标 10 万 IOPS
python qd_calc.py --latency-us 1000 --target-iops 100000
# 需要 QD ≈ 100 —— 单线程 QD=1 只能拿到 1/100 的性能
```

### 2.4 blk-mq:内核里的两级队列

为什么现代 Linux 能把几十万 IOPS 跑起来?因为 **blk-mq**(多队列块层)把原来"一个队列一把大锁"改成了两级:

```mermaid
flowchart TB
    subgraph CPU["CPU 核心"]
        C0["CPU0"]
        C1["CPU1"]
        C2["CPU2"]
        C3["CPU3"]
    end

    subgraph SQ["软件暂存队列 · 每 CPU 一个,各自有锁"]
        Q0["blk_mq_ctx 0"]
        Q1["blk_mq_ctx 1"]
        Q2["blk_mq_ctx 2"]
        Q3["blk_mq_ctx 3"]
    end

    subgraph HQ["硬件派发队列 · 映射到 NVMe 提交队列"]
        H0["blk_mq_hw_ctx 0"]
        H1["blk_mq_hw_ctx 1"]
    end

    subgraph NVME["NVMe SSD"]
        SQ0["SQ 0 / CQ 0"]
        SQ1["SQ 1 / CQ 1"]
    end

    C0 --> Q0
    C1 --> Q1
    C2 --> Q2
    C3 --> Q3
    Q0 --> H0
    Q1 --> H1
    Q2 --> H0
    Q3 --> H1
    H0 --> SQ0
    H1 --> SQ1
```

**关键点:**

- 每个 CPU 有自己的软件队列和锁,**不需要抢全局锁**;
- 硬件队列数量通常等于设备支持的队列对数,但不超过 CPU 核数;
- 每个在飞请求分配一个 **tag**,driver 用 tag 找到对应的请求对象;
- **tag 用完就必须等**——这就是块层版本的"队列深度上限"。

**单线程的隐藏代价**:一个线程通常只跑在一个 CPU 上,于是只用了 1 个软件队列、1 个硬件队列,**其余队列全闲着**。多线程跨核跑,才能把多队列用起来。这是"多线程快"的第二个原因。

---

## 三、四种 IO 引擎的路径对比

### 3.1 路径图

```mermaid
flowchart LR
    subgraph SYNC["同步 read · 最简单也最慢"]
        S1["应用线程"] -->|"syscall"| S2["内核 VFS→块层→驱动"]
        S2 --> S3["SSD"]
        S3 -.->|"中断唤醒"| S1
        S1 -.->|"阻塞等待,线程不能干别的"| S1
    end

    subgraph AIO["libaio · 异步但每次要系统调用"]
        A1["应用线程"] -->|"io_submit 批量提交"| A2["内核 aio 队列"]
        A2 --> A3["块层→驱动→SSD"]
        A3 -.->|"完成事件"| A4["io_getevents 收割"]
        A4 -.-> A1
    end

    subgraph URING["io_uring · 共享内存环"]
        U1["应用线程"] -->|"写 SQ 环,无需 syscall"| U2["共享 SQ/CQ 环"]
        U2 -->|"内核线程或 io_uring_enter"| U3["块层→驱动→SSD"]
        U3 -.->|"写 CQ 环"| U2
        U2 -.->|"用户态直接读 CQ"| U1
    end

    subgraph SPDK["SPDK · 完全绕开内核"]
        P1["应用线程"] -->|"直接写 NVMe SQ 环"| P2["NVMe SSD"]
        P2 -.->|"用户态轮询 CQ"| P1
    end
```

### 3.2 逐项对比

| 方案 | 系统调用 | 上下文切换 | 中断 | 数据拷贝 | 队列在哪 | 适用场景 |
| --- | --- | --- | --- | --- | --- | --- |
| **同步 read/write** | 每次 IO 一次 | 每次 IO 两次 | 每次 IO 一次 | 内核↔用户 | 无 | 简单程序、低并发 |
| **libaio** | 提交/收割各一次 | 有 | 有 | O_DIRECT 可省 | 内核 aio 队列 | 传统数据库,需 O_DIRECT |
| **io_uring** | SQPOLL 下为 0 | 可为 0 | 可轮询 | registered buffer 可省 | 用户态共享环 | **通用高性能首选** |
| **SPDK** | 0 | 0 | 0(轮询) | 零拷贝 | 用户态直控 NVMe | 极致性能,独占设备 |

**性能数据(公开实验,4K 随机读):**

| 接口 | 打满带宽需要的线程数 | CPU 效率 |
| --- | --- | --- |
| SPDK | **3 个线程** | 最高 |
| io_uring 轮询模式 | 16 个线程 | 中等 |
| libaio / io_uring 中断模式 | 32 个线程仍可能打不满 | 最低 |

另一组实测:同一台机器 4K 随机读、QD=128,**io_uring 的 IOPS 比 libaio 高 20%~40%**;开启 SQPOLL 后差距可拉大到一倍以上。

### 3.3 io_uring 为什么快:三个关键设计

1. **共享内存环(SQ/CQ)**:应用和内核通过两块共享内存通信,提交请求不用进内核。类比:以前每次点菜都要跑到柜台,现在直接在餐桌上的单子上写,厨房自己来看。

2. **SQPOLL**:内核起一个线程专门盯着提交环,应用连 `io_uring_enter` 都不用调。代价是那个核一直在转,要配 idle timeout 省电。

3. **注册缓冲区 / 注册文件**(`IORING_REGISTER_BUFFERS` / `IORING_REGISTER_FILES`):提前把内存和文件描述符登记好,提交时用索引引用,省掉每次的 page pin 和 VFS 查找。有测试显示文件预注册在 Ceph BlueStore 路径上贡献约 8% 的 IOPS 提升。

### 3.4 SPDK 为什么不能 everywhere

SPDK 掀了桌子:**不要内核了**。它在用户态直接映射 NVMe 设备的 PCIe BAR 空间,自己实现驱动,轮询完成队列。

**代价是:**

- **不支持文件系统**——没有页缓存、没有权限检查、没有调度、没有 QoS;
- **独占设备**——内核驱动要解绑,这块盘就不能给别的程序用;
- 编程模型复杂,要自己管内存对齐、大页、轮询线程。

所以 SPDK 适合"我就是要压榨这块 NVMe"的场景(如 DAOS 的 NVMe 层),**不适合通用业务**。

---

## 四、fio 单线程慢、多线程快:七个真实原因

把原因按权重排个序,前两个通常占 80%:

### 4.1 原因一:队列深度不够(Little 定律)

`fio --iodepth=1 --numjobs=1` 意味着**同一时刻只有 1 个 IO 在飞**。SSD 内部有成百上千个并行单元,你只给它一个活,它只能等。

**实测对照:**

| 配置 | IOPS | 延迟 | 说明 |
| --- | --- | --- | --- |
| `iodepth=1, numjobs=1` | **9,030** | 0.11 ms | `1 ÷ 0.00011 ≈ 9090`,完全符合 Little 定律 |
| `iodepth=64, numjobs=4` | **69,000** | 3.0 ms | 最多 256 个在飞,队列接近打满 |

**注意这个反直觉现象:深度加大后延迟从 0.11ms 涨到 3ms,但 IOPS 涨了 7.6 倍。** 这不是"变慢了",是"用延迟换了吞吐"。对数据库这种延迟敏感业务,要找**能打满 IOPS 的最小队列深度**,不是越深越好。

### 4.2 原因二:单线程只用一个 CPU 核心,多队列用不起来

前面讲过 blk-mq 每个 CPU 一个软件队列。单线程绑定在一个核上,其余核的队列空转。多线程一开,内核能把请求分散到多个 hw queue,**SSD 的多个 NVMe 队列才被同时喂饱**。

### 4.3 原因三:系统调用和上下文切换

libaio 每次 `io_submit` / `io_getevents` 都要陷入内核。单线程下,CPU 大量时间花在"用户态↔内核态"的路上,而不是真正发 IO。

### 4.4 原因四:完成处理的中断开销

每个 IO 完成都会触发硬件中断,内核要暂停当前工作去处理。在几十万 IOPS 下,**中断本身就能吃掉一个核**。io_uring 的 IOPOLL 或 SPDK 的轮询模式就是为消除它。

### 4.5 原因五:单线程无法重叠"提交"和"等待"

同步 IO 的循环是:**提交 → 等 → 提交 → 等**,串行。异步 IO 是:**一次性提交 64 个 → 等它们陆续完成 → 再补 64 个**,提交和等待重叠。这是异步的本质收益。

### 4.6 原因六:分布式系统里,网络单连接是瓶颈

本地盘 QD=1 还有 1 万 IOPS,分布式存储 QD=1 只有 1000 IOPS——因为多了一次网络往返(RTT)。

**单线程通常只用一个 TCP 连接**,一条连接的吞吐受限于:

- 拥塞窗口和 RTT(吞吐 ≈ 窗口 / RTT);
- 单个软中断核的处理能力;
- 单连接的顺序处理逻辑。

多线程往往意味着多连接,网络瓶颈随之打开。

### 4.7 原因七:存储端的并发处理能力没被触发

以 Ceph 为例,写入会映射到不同的 PG,再由不同 OSD 处理。**单线程发来的请求可能全落在少数几个 PG 上**,导致部分 OSD 忙死、部分闲死。多线程/多客户端的 IO 更分散,整体吞吐自然更高。

### 4.8 用 fio 复现这个现象

```bash
#!/usr/bin/env bash
# fio_qd_demo.sh —— 三次测试,复现"单线程慢、多线程快"
# 警告:--filename 指向的文件会被覆盖!务必用测试目录里的临时文件。

TESTDIR=/tmp/fio-demo          # 测试目录,可自行修改
mkdir -p "$TESTDIR"            # 目录不存在就创建,保证脚本可重复执行
dd if=/dev/zero of="$TESTDIR/testfile" bs=1M count=4096 status=none  # 预分配 4GB 文件

# 测试 1:同步 IO,单线程 —— 最慢
fio --name=qd1-sync \
    --filename="$TESTDIR/testfile" \
    --rw=randread --bs=4k --direct=1 \
    --ioengine=sync --numjobs=1 --iodepth=1 \
    --size=2G --runtime=20 --time_based --group_reporting

# 测试 2:libaio,单线程深队列 —— 异步的收益
fio --name=qd64-libaio \
    --filename="$TESTDIR/testfile" \
    --rw=randread --bs=4k --direct=1 \
    --ioengine=libaio --numjobs=1 --iodepth=64 \
    --size=2G --runtime=20 --time_based --group_reporting

# 测试 3:libaio,4 线程深队列 —— 多核 + 多队列
fio --name=qd64-x4 \
    --filename="$TESTDIR/testfile" \
    --rw=randread --bs=4k --direct=1 \
    --ioengine=libaio --numjobs=4 --iodepth=64 \
    --size=2G --runtime=20 --time_based --group_reporting

# 测试 4:io_uring,同样 4 线程 —— 省掉系统调用后的额外收益
fio --name=uring-x4 \
    --filename="$TESTDIR/testfile" \
    --rw=randread --bs=4k --direct=1 \
    --ioengine=io_uring --numjobs=4 --iodepth=64 \
    --size=2G --runtime=20 --time_based --group_reporting
```

**怎么看结果:** 重点看 `IOPS`、`clat`(完成延迟)的 99.00th 分位,以及 `cpu` 那一行的 `sys` 占比。**平均延迟会骗人,长尾才是业务卡顿的元凶。**

---

## 五、分布式存储:多层串行化叠加出来的慢

本地盘的慢是"队列没喂饱",分布式存储还多了一堆**每写一次都要走的固定流程**。

### 5.1 一次 Ceph 写请求的时序

```mermaid
sequenceDiagram
    autonumber
    participant APP as 应用客户端
    participant MON as MON 元数据
    participant PRI as 主 OSD
    participant REP as 副本 OSD
    participant WAL as WAL / RocksDB
    participant DISK as 数据盘

    APP->>MON: 查 PG 映射(通常客户端本地算,可忽略)
    MON-->>APP: 返回 acting set(主 OSD + 副本)

    Note over APP,PRI: 网络往返 ①
    APP->>PRI: 发送 4KB 写请求
    PRI->>PRI: 入 op queue,等待调度

    Note over PRI,WAL: 本地提交路径
    PRI->>WAL: 追加写 WAL
    WAL->>DISK: fsync 刷盘(必须,保证崩溃可恢复)
    DISK-->>WAL: 完成
    WAL-->>PRI: WAL 提交完成

    Note over PRI,REP: 网络往返 ② + 副本串行化
    PRI->>REP: 转发写请求
    REP->>WAL: 副本也写自己的 WAL
    WAL->>DISK: 副本 fsync
    DISK-->>REP: 完成
    REP-->>PRI: 副本确认

    Note over PRI,DISK: 事务应用
    PRI->>DISK: 写数据区 + 更新 RocksDB 元数据
    REP->>DISK: 同样写入
    DISK-->>PRI: 完成

    PRI-->>APP: 返回写成功
    Note over APP: 一次 4KB 写<br/>≥2 次网络往返 + 2 次 WAL fsync<br/>延迟轻松到毫秒级
```

### 5.2 分布式慢的六类原因

| 类别 | 具体原因 | 影响 |
| --- | --- | --- |
| **网络往返** | 客户端→主 OSD→副本→返回,每跳 0.1~0.3ms | QD=1 时直接把 IOPS 锁到 1000 以内 |
| **副本放大** | 3 副本 = 3 次 WAL、3 次元数据、3 次网络确认 | 写入量翻三倍,延迟受**最慢副本**拖累 |
| **WAL 串行化** | 每次写必须先追加日志并 fsync | 高并发下形成串行瓶颈,尤其小同步写 |
| **元数据路径** | BlueStore 用 RocksDB(LSM),compaction 周期性抢 CPU | p99 延迟抖动 |
| **数据分布** | PG 数量不足或分布不均,部分 OSD 过载 | 整体吞吐上不去,单盘却显示很忙 |
| **恢复与 GC** | 后台 recovery、scrub、SSD GC 与前台 IO 抢资源 | 延迟毛刺 |

**一个很有价值的观察**:当延迟突增时,先分清是 **commit_latency** 涨还是 **apply_latency** 涨:

- **commit_latency 涨** → WAL 所在盘的问题(盘老化、队列打满);
- **apply_latency 涨** → 数据区写放大或 RocksDB compaction。

这能把排查范围直接砍一半。

### 5.3 "换 NVMe 能不能解决?"

**不能根本解决。** WAL 的串行化提交机制还在,网络往返还在,同步写的本质没变。换 NVMe 只是把"盘的 5ms"降到"盘的 50μs",但**总延迟里网络和软件路径的部分没动**。

这也是为什么 DAOS 这类系统要"掀桌子":用户态驱动 + RDMA 单边操作 + 无元数据服务器 + 客户端算位置,**把路径上所有串行化的东西都拆掉**。仓库里那篇《DAOS 性能全景》讲的就是这个思路。

### 5.4 为什么"分布式软件层并发不好"这个判断常常是错的

用户常问:"是不是他们的库函数没写好多线程?"

**大多数情况不是。** 现代分布式存储的并发模型通常很完善(Ceph 的 op thread、DAOS 的 target 绑核、MinIO 的 goroutine)。真正的问题是:

1. **客户端只发了 1 个 IO**——再好的并发架构也无处发力;
2. **同步调用链**——应用层"发一个等一个",把后端的并发能力浪费掉;
3. **连接数不够**——单连接限制网络并行;
4. **锁粒度或热点 PG**——并发被串行化在某几个点上。

**诊断顺序应该是:先确认客户端把并发发上去了,再怀疑后端。** 很多"存储慢"的工单,真相是 fio 命令里少了 `--iodepth`。

---

## 六、怎么判断慢在哪一层

### 6.1 分层诊断表

| 现象 | 可能的层 | 验证方法 |
| --- | --- | --- |
| fio QD=1 慢,QD=32 快 | **客户端并发不足** | 加大 iodepth 复测 |
| QD 加大后 IOPS 不再涨,延迟飙升 | 设备饱和 | 看 `%util`、设备队列 |
| CPU `sys` 占比很高 | 系统调用 / 内核栈 | `perf top`、换 io_uring |
| 中断 CPU 占比高 | 中断风暴 | `/proc/interrupts`、开 IOPOLL |
| `%util≈100%` 但 `avgqu-sz≈1` | **串行化锁争用**,不是带宽瓶颈 | 查锁、RocksDB write-stall |
| 分布式延迟高但本地盘正常 | 网络 / 副本 / OSD 队列 | `ceph osd perf`、Ping、丢包率 |
| p99 远高于平均值 | GC / compaction / 恢复 | 看长尾、后台任务 |

### 6.2 常用命令

```bash
#!/usr/bin/env bash
# diagnose_io.sh —— 一组常用的 IO 诊断命令,按需取用
# 说明:这些命令只做只读观察,不会改动系统配置

# 1) 看设备的吞吐、延迟、队列深度、利用率
#    avgrq-sz 是平均请求大小,aqu-sz 是平均队列长度,%util 是设备忙碌时间占比
iostat -x 1 5

# 2) 从块层视角看请求在队列里排了多久
#    await=排队+服务时间,svctm=服务时间(新内核可能不显示),util=利用率
iostat -xd 1 5 /dev/nvme0n1

# 3) 查看 NVMe 队列数和调度器
#    如果 nr_requests 很小,块层 tag 会先耗尽,队列深度加不上去
cat /sys/block/nvme0n1/queue/nr_requests
cat /sys/block/nvme0n1/queue/scheduler
cat /sys/block/nvme0n1/device/queue_count

# 4) 看哪些函数吃掉 CPU(sys 高时特别有用)
#    需要 root 和 perf 工具
perf top -g --callsymbols

# 5) 看软中断 CPU 占用(网络或块层完成处理重时,这里会很高)
watch -n 1 'cat /proc/softirqs'

# 6) 跟踪块层请求(blktrace 工具包,采样 10 秒)
#    Q=入队 G=派发 I=完成 C=完成事件,能看到每一层耗时
blktrace -d /dev/nvme0n1 -o /tmp/blktrace -w 10
```

---

## 七、优化清单:从便宜到彻底

按"投入产出比"排序:

### 7.1 零成本:先把并发给足

- fio / 压测:`iodepth` 从 1 提到 32 或 64;
- 应用层:把同步循环改成异步批量提交;
- 数据库:调大并发连接数、IO depth 参数;
- 分布式:增加客户端并发、多连接、多挂载点。

**这是 90% 场景的答案。**

### 7.2 低成本:减少软件路径开销

- 换 `io_uring` 替代 libaio,开启 SQPOLL / IOPOLL;
- 用 registered buffer / registered file 减少 pin 和路径查找;
- `O_DIRECT` 绕过页缓存(适合数据库,不适合小文件高频读);
- 用 `none` 调度器(NVMe 通常默认),避免不必要的排序;
- 绑核 + NUMA 亲和,让 IO 线程和网卡/SSD 在同一 NUMA 节点。

### 7.3 中等成本:网络侧优化

- TCP 改 RDMA(RoCEv2 / InfiniBand),绕过内核网络栈;
- 多连接 + 多队列网卡(RSS),把软中断分散到多核;
- 增大 socket buffer、开启 TFO、调整拥塞控制。

### 7.4 高成本:架构级改造

- 用 SPDK 用户态驱动,完全绕开内核(独占设备);
- 用 DAOS 这类用户态分布式存储:客户端算位置、RDMA 单边读写、无元数据服务器;
- 分离 WAL/DB 到独立高速设备;
- 从强同步副本改成异步复制或纠删码,用一致性换延迟。

### 7.5 一个决策表

| 你的情况 | 优先做什么 |
| --- | --- |
| fio 单线程慢 | 先加 `iodepth`,别急着换硬件 |
| 加了深度还是慢 | 看 CPU sys 占比,考虑换 io_uring |
| 多线程就快 | 并发不够,不是存储的问题 |
| 分布式 QD=1 特别慢 | 网络 RTT 在放大 Little 定律,必须并发 |
| p99 抖动大 | 查 GC / compaction / 后台恢复 |
| 要极致低延迟 | io_uring 轮询 或 SPDK + RDMA |
| 通用业务 | io_uring 是甜点,SPDK 太重 |

---

## 八、一个完整的 io_uring 示例

光讲原理不过瘾,给一个能编译能跑的最小例子:用 io_uring 做 4K 随机读,队列深度 64,批量提交、批量收割。

```c
/* uring_read.c —— io_uring 4K 随机读最小示例
 * 功能:一次提交 64 个读请求,收割完成后再补 64 个,跑 3 秒
 * 编译:gcc -O2 -Wall -D_GNU_SOURCE -o uring_read uring_read.c -luring
 * 运行:sudo ./uring_read /dev/nvme0n1     (请换成你自己的测试设备!)
 * 警告:本例只读不写,但仍请对测试盘操作,不要指向生产数据盘。
 */
#include <stdio.h>      // printf, perror
#include <stdlib.h>     // malloc, free, exit
#include <string.h>     // memset
#include <unistd.h>     // close, sleep
#include <fcntl.h>      // open, O_RDONLY
#include <time.h>       // clock_gettime, CLOCK_MONOTONIC
#include <liburing.h>   // io_uring 的封装库 liburing

#define QD      64          // 队列深度:同时在飞的最大 IO 数
#define BS      4096        // 每次读 4KB
#define SECONDS 3           // 运行时长(秒)

int main(int argc, char *argv[]) {
    struct io_uring ring;                 // io_uring 实例句柄
    int fd;                               // 设备文件描述符
    char *bufs[QD];                       // 每个 IO 一块独立缓冲区
    long completed = 0;                   // 完成的 IO 总数
    struct timespec start, now;           // 计时用

    if (argc != 2) {                      // 必须传一个设备路径
        fprintf(stderr, "用法: %s <设备路径, 如 /dev/nvme0n1>\n", argv[0]);
        return 1;
    }

    fd = open(argv[1], O_RDONLY | O_DIRECT); // O_DIRECT 绕过页缓存,测真实盘速
    if (fd < 0) {                         // O_DIRECT 要求缓冲区地址对齐
        perror("open");                   // 打开失败多半是权限或路径不对
        return 1;
    }

    int ret = io_uring_queue_init(QD, &ring, 0); // 初始化 SQ/CQ 环,深度 QD
    if (ret < 0) {                        // 第三个参数 0 表示不开 SQPOLL
        fprintf(stderr, "io_uring_queue_init: %s\n", strerror(-ret));
        close(fd);                        // 失败时先关文件再退出
        return 1;
    }

    for (int i = 0; i < QD; i++) {        // 为每个并发 IO 分配对齐的缓冲区
        void *p = NULL;                   // 先用 void* 接,匹配 posix_memalign 的签名
        if (posix_memalign(&p, 4096, BS) != 0) { // O_DIRECT 要求 4096 字节对齐
            fprintf(stderr, "posix_memalign 失败\n");
            return 1;
        }
        bufs[i] = p;                      // 再存进 char* 数组,避免指针类型警告
    }

    clock_gettime(CLOCK_MONOTONIC, &start); // 记录开始时间

    while (1) {                           // 主循环:填满 SQ → 收割 CQ → 再填满
        clock_gettime(CLOCK_MONOTONIC, &now);
        if (now.tv_sec - start.tv_sec >= SECONDS) break; // 到 3 秒就退出

        for (int i = 0; i < QD; i++) {    // 一次提交 QD 个请求
            struct io_uring_sqe *sqe = io_uring_get_sqe(&ring); // 取一个空闲 SQE
            if (!sqe) break;              // SQ 满了就先不提交

            long offset = (rand() % 100000) * BS; // 随机读偏移,制造随机负载
            io_uring_prep_read(sqe, fd, bufs[i], BS, offset); // 填充读命令
            io_uring_sqe_set_data(sqe, &bufs[i]); // 挂上用户数据,收割时辨认
        }

        io_uring_submit(&ring);           // 通知内核:SQ 里有新请求,开工

        for (int i = 0; i < QD; i++) {    // 收割最多 QD 个完成事件
            struct io_uring_cqe *cqe;
            if (io_uring_peek_cqe(&ring, &cqe) < 0) break; // 没有完成就跳出
            completed++;                  // 计数加一
            io_uring_cqe_seen(&ring, cqe); // 标记已处理,释放 CQE 槽位
        }
    }

    clock_gettime(CLOCK_MONOTONIC, &now); // 记录结束时间
    double secs = (now.tv_sec - start.tv_sec) +
                  (now.tv_nsec - start.tv_nsec) / 1e9; // 算出总秒数

    printf("完成 IO 数: %ld\n", completed);
    printf("IOPS      : %.0f\n", completed / secs);
    printf("带宽      : %.2f MB/s\n", completed * BS / secs / 1024 / 1024);

    for (int i = 0; i < QD; i++) free(bufs[i]); // 释放对齐缓冲区
    io_uring_queue_exit(&ring);          // 注销 ring,释放内核资源
    close(fd);                           // 关闭设备
    return 0;
}
```

**运行方式:**

```bash
# 1) 安装依赖(Debian/Ubuntu)
sudo apt install -y liburing-dev gcc

# 2) 编译(-D_GNU_SOURCE 让 posix_memalign 等 POSIX 函数可见)
gcc -O2 -Wall -D_GNU_SOURCE -o uring_read uring_read.c -luring

# 3) 运行(务必换成测试设备,可用普通文件代替设备)
sudo ./uring_read /dev/nvme0n1

# 4) 对比:用 fio 跑同样负载,看 IOPS 是否接近
fio --name=compare --filename=/dev/nvme0n1 --rw=randread \
    --bs=4k --direct=1 --ioengine=io_uring --iodepth=64 \
    --numjobs=1 --runtime=3 --time_based --group_reporting
```

**这段代码里体现"队列深度"的地方**:`io_uring_queue_init(QD, ...)` 建了一个 64 深的环,主循环一次填 64 个 SQE、提交一次、再收割。这就是"单线程也能维持 64 个 IO 在飞"的全部秘密。

---

## 九、总结:八句话

1. **IOPS = 队列深度 ÷ 延迟**。单线程 QD=1 时,IOPS 被延迟锁死;本地 NVMe 还有 1 万,分布式 1ms 延迟就只剩 1000。
2. **队列深度在软件层就是"同时有多少个 IO 在飞"**:fio 的 `iodepth`、io_uring 的 SQ 环、blk-mq 的 tag、NVMe 的 SQ,是同一件事的四层投影。
3. **多线程快的第一个原因**:把队列喂饱了;**第二个原因**:跨核使用了 blk-mq 的多个软件/硬件队列。
4. **libaio 有系统调用和中断开销**,io_uring 用共享环 + SQPOLL 把它降到接近零,SPDK 则完全绕开内核但独占设备。
5. **分布式存储的慢,主要是网络往返 + 副本放大 + WAL 串行化**,换 NVMe 只能解决其中一小部分。
6. **"分布式软件并发不好"通常是误判**:先确认客户端把并发发上去了,再怀疑后端。
7. **延迟要看 p99/p99.9,不看平均值**;同样,`%util=100%` 但 `avgqu-sz≈1` 往往是锁争用,不是带宽饱和。
8. **优化顺序**:先把 iodepth 加上去 → 再换 io_uring → 再优化网络 → 最后才考虑 SPDK 或换架构。

最后回到你引用过的那句 AHCI/NVMe 对比:**硬件给了 65,535 级队列,但只有软件把请求同时送下去,这些队列才有意义。** 存储系统里最常见的浪费,不是盘不够快,而是**盘在等活**。

---

*本文技术细节参考 Linux 内核 blk-mq 文档、liburing 手册页及公开性能实验。示例命令中的设备路径请务必替换为测试设备;对裸设备执行写操作会覆盖数据。*
