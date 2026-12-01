---
layout: post
title: NUMA 完全指南：架构、数据流、绑核，以及为什么"绑了核反而更慢"
description: 从 SMP 的总线天花板讲到 NUMA 的节点、距离表与跨 socket 数据流,把 first-touch、mempolicy、中断亲和、K8s Topology Manager 一层层拆开,配 11 张架构与时序图、三段可编译可运行的代码和一套真机巡检脚本,让不熟悉硬件的同学也能自己配出正确的绑核方案。
date: 2026-12-01 00:00:00 +0800
categories: [技术, 操作系统]
tags: [NUMA, 内存, 绑核, CPU亲和性, 性能优化, Linux, SMP, UPI, first-touch, K8s]
---

一句话:**NUMA 把"内存访问速度"变成了一个跟位置有关的问题——同一个变量,在这颗核上读要 90 纳秒,在另一颗核上读要 170 纳秒,而编译器不会告诉你这件事。**

先说一个真实到有点气人的场景。同一份程序、同一批数据、同一台双路服务器,只把进程换个方式启动:

```bash
# 方式 A:什么都不做
./server

# 方式 B:绑核 + 绑内存
numactl --cpunodebind=0 --membind=0 ./server
```

方式 B 的吞吐量比 A 高 35%,P99 延迟低一半。而如果只做一半——只绑核、不绑内存:

```bash
# 方式 C:只绑核,内存策略不管
numactl --cpunodebind=0 ./server
```

方式 C 有时候比方式 A **还慢**。这不是玄学。这是 NUMA 的物理结构在惩罚一种"看起来很对"的操作。

这篇文章要把这件事彻底讲清楚:硬件为什么长成这样、一次内存访问在芯片之间怎么走、内存页什么时候被决定放在哪儿、以及绑核到底应该绑几层。最后给三段可以直接编译运行的代码,让你在自己机器上把文中的数字复现出来。

---

## 〇、先建立直觉:一间被隔成两半的办公室

想象一家公司扩张。

**最早是一个大房间(SMP)。** 所有人在同一间屋里,屋子中间放一张公用大桌子(内存),谁要拿资料都走到中间去拿。人少的时候这样最省事——不管谁去拿,路程都一样,这就是"统一内存访问"(Uniform Memory Access)。

人一多,问题来了:桌子只有一张,路只有一条。**十个人同时去拿资料,就开始排队。** 你加人,人均效率反而下降。

**后来改成两间办公室(NUMA)。** 每间屋里放一张自己的资料柜,两间屋之间开一条走廊。现在每个人伸手就能拿到自己屋里柜子的资料——**快**。但要拿隔壁屋柜子里的东西,就得穿过走廊走过去——**慢,而且走廊很窄,大家挤在一起走**。

这就是 NUMA 的全部直觉:

- **本地访问(local)**:CPU 拿自己节点内存的数据。短路径、低延迟、带宽独享。
- **远端访问(remote)**:CPU 拿另一个节点内存的数据。要过互联总线,延迟翻倍,带宽是**所有跨节点流量共享的一根管子**。
- **关键**:数据放在哪个节点,不是操作系统随机决定的,而是**由"第一次碰它的那颗 CPU"决定的**。这就是后文所有的坑的源头。

| | 本地访问 local | 远端访问 remote |
| --- | --- | --- |
| 延迟(双路 DDR5 平台) | 约 90~110 ns | 约 150~190 ns |
| 延迟倍数 | 1.0x | **1.6~2.0x** |
| 单核可用带宽 | 约 15~25 GB/s | 受互联总线限制,通常 8~15 GB/s |
| 带宽是否共享 | 本节点内存控制器独享 | **同一 socket 上所有核共享那条互联** |
| 典型 payload | 数据结构、热点缓存 | 大数据扫描、跨进程管道、网卡 DMA |

> 具体数值随平台(Intel UPI / AMD Infinity Fabric)、代次、内存频率差异很大,表中是**量级**,不是承诺。下文所有数字同理。你真正该记住的是那个"1.6~2 倍"的比例关系。

---

## 一、为什么必须搞出 NUMA:SMP 的天花板

### 1.1 SMP 长什么样

SMP(Symmetric Multiprocessing,对称多处理)的结构简单到可以画成一条横线:

```mermaid
flowchart TB
    subgraph SMP["SMP 时代 · 早期 2~4 路服务器"]
        C0["CPU 0<br/>多个核心"]
        C1["CPU 1<br/>多个核心"]
        C2["CPU 2<br/>多个核心"]
        C3["CPU 3<br/>多个核心"]
        BUS(("共享前端总线<br/>Front Side Bus<br/>所有人排队走这一条"))
        NB["北桥<br/>Northbridge<br/>内存控制器住在这里"]
        MEM[("统一的内存<br/>所有 CPU 距离一样远")]
    end

    C0 --> BUS
    C1 --> BUS
    C2 --> BUS
    C3 --> BUS
    BUS --> NB
    NB --> MEM
```

在这个结构里:

- 所有核心的地位**对称**——这是"对称多处理"的字面意思。
- 所有核心访问任何一块内存,**路径长度和延迟完全一样**。
- 所有核心的访存请求,**必须挤过同一条前端总线**。

第三条就是死因。

### 1.2 算一笔账:总线什么时候撑不住

一颗现代核心跑一个访存密集的循环,单核带宽需求大概是这样涨的:

| 场景 | 单核带宽需求 | 说明 |
| --- | --- | --- |
| 纯计算(数据全在寄存器/L1) | < 1 GB/s | 总线毫无压力 |
| 遍历数组做加法 | 3~8 GB/s | L2/L3 miss 不停往外要数据 |
| 流式 memcpy / 大数组扫描 | 10~20 GB/s | 典型的内存带宽受限程序 |
| 高并发小对象访问(指针追逐) | 带宽不高但延迟敏感 | 每次都要等 100ns |

按每核 12 GB/s 算:

| 核数 | 总需求带宽 | 一根 FSB(约 10~20 GB/s)够不够 |
| --- | --- | --- |
| 4 核 | 48 GB/s | 已经在排队 |
| 8 核 | 96 GB/s | 严重不足 |
| 32 核 | 384 GB/s | 差了 20 倍以上 |

结论很残酷:**共享总线的带宽几乎不随核数增长,而需求是线性增长的。** 堆核心到最后,大家不是在算,是在等总线。

### 1.3 解法一:把内存控制器搬到 CPU 里

2000 年代中后期,两家都做了同一件事:**把内存控制器(IMC,Integrated Memory Controller)从北桥搬进 CPU 内部**,内存条直接插在这颗 CPU 旁边。北桥这个角色基本消失了。

好处是革命性的:

- 每颗 CPU 有了**自己的**内存通道,不再共享那一根总线。
- 内存带宽随 CPU 数量增加而增加——因为物理上就是多套独立的内存控制器。

代价也立刻出现:**内存被物理切成了几块,每块只对附近那颗 CPU 快。** 这就是 NUMA(Non-Uniform Memory Access,非统一内存访问)——名字里的 "non-uniform" 就是字面意思:**访问速度不再统一了**。

### 1.4 解法二:让 CPU 之间连一条专用高速通道

内存分了家,但程序还是那一个程序,线程 A 跑在 CPU 0 上却要读物理上插在 CPU 1 旁边的内存条——这是必然会发生的。所以 CPU 之间必须有一条高速互联,让对方的内存能"被远程借用":

- Intel 叫 **UPI**(Ultra Path Interconnect,早期叫 QPI)
- AMD 叫 **Infinity Fabric**(跨 socket 走 xGMI 链路)

于是结构变成了这样:

```mermaid
flowchart TB
    subgraph S0["Socket 0 · NUMA Node 0"]
        P0["Core 0..N<br/>各自 L1 / L2"]
        L30["共享末级缓存 L3<br/>只属于本 socket"]
        IMC0["内存控制器 IMC 0<br/>4~8 个通道"]
        D0[("内存条组 0<br/>例如 256GB")]
        P0 --> L30
        L30 --> IMC0
        IMC0 --> D0
    end

    subgraph S1["Socket 1 · NUMA Node 1"]
        P1["Core 0..N<br/>各自 L1 / L2"]
        L31["共享末级缓存 L3<br/>只属于本 socket"]
        IMC1["内存控制器 IMC 1<br/>4~8 个通道"]
        D1[("内存条组 1<br/>例如 256GB")]
        P1 --> L31
        L31 --> IMC1
        IMC1 --> D1
    end

    L30 <-->|"UPI / Infinity Fabric<br/>延迟高、带宽共享<br/>这是唯一的跨节点通道"| L31

    style S0 fill:none,stroke:#888
    style S1 fill:none,stroke:#888
```

这张图是整篇文章的地基,请盯着它看十秒。三个要点:

1. **每个 socket 内部是"自己一套"**:核心 → L3 → 内存控制器 → 内存条,一条闭环。走这条闭环叫本地访问。
2. **跨 socket 只有一条路**:L3 与 L3 之间的互联。走这条路叫远端访问。
3. **那条路是共享的**。同一 socket 上 64 个核都要跨节点取数时,它们抢同一条互联,和你一个人跨节点取数是完全不同的体验。

### 1.5 SMP 与 NUMA 的对照

| 维度 | SMP(共享总线) | NUMA(分节点) |
| --- | --- | --- |
| 内存控制器位置 | 北桥,所有 CPU 共享 | 每个 CPU 内部,各管一摊 |
| 访问延迟 | 全部一致 | 本地快、远端慢 |
| 带宽扩展性 | 不随核数增长 | 随 socket 数近似线性增长 |
| 软件复杂度 | 几乎不用管 | **必须管:页放哪、线程跑哪** |
| 典型规模 | 2~4 路,几十核 | 单机 2~8 路,数百核 |
| 现在的地位 | 基本退出服务器市场 | 所有多路服务器、多数新 PC |

> 顺带说:现在很多**单路**服务器和高端桌面 CPU(比如 AMD 的 chiplet 设计)在内部也是 NUMA 的——一颗 CPU 里封装了多个 die,die 之间访问对方的内存同样慢。这就是后面要讲的 "NPS" 和 "SNC"。

### 1.6 名词对齐:Socket / Core / Die / Node 到底谁是谁

小白最容易被这几个词绕晕,先钉死:

| 名词 | 物理含义 | 通俗说法 |
| --- | --- | --- |
| Socket(插槽) | 主板上一个 CPU 插座,插一颗 CPU | "一路"、"一颗 CPU" |
| Core(核心) | CPU 里能独立执行指令的单元 | "一个核",有 L1/L2 |
| Die(裸片) | 一块硅片。一颗 CPU 里可能封了多个 die | "小芯片" |
| NUMA Node | **操作系统看到的一个"内存+CPU"单元**,有自己的内存控制器和内存 | "节点" |
| CCX / CCD | AMD 的术语:4~8 核一组共享 L3(CCX),几个 CCX 组成一个 CCD | "核簇" |
| Tile | Intel 新架构的术语:一颗 CPU 内可含多个 tile | 类似 die |
| Home Agent / CHA | 缓存一致性代理,负责判断某个地址归谁管 | "邮局分拣员" |

**核心关系:一个 Socket 可能包含 1 个或多个 NUMA Node,但一个 NUMA Node 一定属于某一个 Socket。** Node 是软件视角,Socket 是物理视角。为什么一个 Socket 会拆成多个 Node?看下一节。

---

## 二、架构拆解:一个节点里到底有什么

### 2.1 单个节点的内部层级

从一颗核心出发,拿到一个字节,要穿过这些关卡:

```mermaid
flowchart LR
    CORE["CPU 核心<br/>执行指令"] --> L1["L1 数据缓存<br/>32~48KB<br/>约 4 周期"]
    L1 --> L2["L2 缓存<br/>1~2MB 私有<br/>约 14 周期"]
    L2 --> L3["L3 末级缓存<br/>本 socket 所有核共享<br/>32~256MB<br/>约 40~50 周期"]
    L3 --> HA["Home Agent / CHA<br/>地址归属判定 + 一致性<br/>snoop filter"]
    HA --> IMC["内存控制器<br/>把地址翻译成<br/>bank/row/column"]
    IMC --> DRAM[("DRAM 颗粒<br/>约 60~90ns 起")]

    HA -.->|"地址不属于本节点时<br/>改走互联"| UPI["UPI / IF 链路"]
    UPI -.-> REMOTE["对端节点<br/>重复一遍同样的流程"]
```

要点:

- **缓存层级是"漏斗"**。L1 命中 4 个周期,L3 命中 45 个周期,DRAM 要 300 多个周期。差两个数量级。
- **L3 是"本 socket 共享"的**,不是全局共享。CPU 0 上的核要读 CPU 1 的 L3 内容,必须走互联——**即使数据只是被另一颗 CPU 缓存着、并没有真的在内存里**。
- **Home Agent(Intel 叫 CHA / CBo)是分拣员**。它持有 snoop filter(目录),记录"这个地址现在被谁的缓存持有"。它决定了这次访问是本地解决,还是必须出远门。这也是**跨节点访问延迟里很大的一块**。

### 2.2 节点之间怎么连:拓扑与跳数

不是所有"跨节点"都一样贵。距离取决于拓扑:

| 拓扑 | 场景 | 跨节点代价 |
| --- | --- | --- |
| 直连(2 socket) | 最常见双路服务器 | 1 跳,延迟约 +40~80ns |
| 全互联(4 socket,交叉开关) | 大型 4 路 | 1 跳,但链路数量多、成本高 |
| 环 / 网格(4 socket 环形) | 部分 4 路平台 | 可能 2 跳,**两跳延迟接近 2 倍** |
| 片内 die 间(单 socket 多 die) | AMD EPYC、Intel 多 tile | 视封装内互联,通常比跨 socket 便宜 |

这就是为什么同一台"4 路"机器上,node0 访问 node1 和访问 node3 可能不是一个速度。**别用"跨节点就是慢一倍"这种粗糙模型做容量规划,要看距离表。**

### 2.3 ACPI SLIT:距离表怎么读

固件(BIOS/UEFI)会通过 **ACPI SLIT**(System Locality Information Table)告诉操作系统:"节点之间有多远"。Linux 读进来之后,`numactl --hardware` 就能打出来。

一段真实的双路机器输出(数值仅示例):

```text
available: 2 nodes (0-1)
node 0 cpus: 0 1 2 3 ... 47 96 97 ... 143
node 0 size: 257556 MB
node 0 free: 198432 MB
node 1 cpus: 48 49 ... 95 144 145 ... 191
node 1 size: 258048 MB
node 1 free: 231004 MB
node distances:
node   0   1
  0:  10  21
  1:  21  10
```

怎么读:

- `node 0 cpus` 里既有 0~47 也有 96~143 —— 这机器开了超线程,0~95 是物理核,96~191 是它们的兄弟线程。
- `size` 是节点内存总量,注意两个节点**不相等**(257556 vs 258048),因为一部分被固件/内核预留扣掉了。所以任何"每个节点正好一半"的假设都是错的。
- `node distances` 是相对代价。**对角线上的 10 是本地基准值**(不是 10 纳秒,是个无量纲的相对系数),非对角线 21 表示跨节点大约是本地代价的 2.1 倍。
- 有些 4 节点机器会出现 11、12、22、32 这样的组合,表示"同 socket 内跨 node 便宜、跨 socket 贵"。

**这张表是后面所有绑核决策的依据**:它告诉你哪些 CPU 属于一个"便宜的小圈子"。

### 2.4 L3 也是 NUMA 的:CCX、NPS、SNC

前面说"L3 是本 socket 共享",这句话在新硬件上已经不准确了。

**AMD 的路线**:把 CPU 拆成多个 CCD(每个 CCD 含若干 CCX,每个 CCX 4~8 核共享一块 L3),再用 Infinity Fabric 连到一个中央 IOD(含内存控制器)。

```mermaid
flowchart TB
    subgraph PKG["一颗 EPYC 类 CPU(单 socket 内)"]
        subgraph CCD0["CCD 0"]
            CCX0["CCX 0<br/>8 核 + 32MB L3"]
        end
        subgraph CCD1["CCD 1"]
            CCX1["CCX 1<br/>8 核 + 32MB L3"]
        end
        subgraph CCD2["CCD 2"]
            CCX2["CCX 2<br/>8 核 + 32MB L3"]
        end
        IOD["IOD<br/>中央 IO 裸片<br/>内含内存控制器<br/>8 通道 DDR5"]
        CCD0 --> IOD
        CCD1 --> IOD
        CCD2 --> IOD
        IOD --> MEM[("本 socket 内存<br/>物理上被切成 8 个通道")]
    end
```

于是 BIOS 里就出现了 **NPS**(Nodes Per Socket)这个选项:

| NPS 设置 | 操作系统看到几个 node(socket 内) | 特点 | 适合 |
| --- | --- | --- | --- |
| NPS0 / NPS1 | 1 个 | 整个 socket 一个 node,内存全交错 | 通用、省心、虚拟机多 |
| NPS2 | 2 个 | 内存切成两半,各自靠近一半 die | 通用调优 |
| NPS4 | 4 个 | 四等分,**延迟最低、但每个 node 内存小** | HPC、延迟敏感 |

**NPS 越大 = 节点越多 = 本地访问越快,但"邻居变多、每块变小"**。NPS4 下单核内存延迟能比 NPS1 低 10% 以上,代价是 16 个核只分到 1/4 的内存,一旦超出就必须跨节点,反而更慢。

**Intel 的路线**:叫 **SNC**(Sub-NUMA Clustering)。默认一个 socket 一个 node;开启 SNC2 / SNC4 后,按 tile 或按地址范围把 socket 再切成 2 块或 4 块,让 L3 和内存的亲和性更细。逻辑和 NPS 完全对应。

```bash
# 看当前机器被切成了几个 node
ls -d /sys/devices/system/node/node*
numactl --hardware | head -3
```

> **实践建议**:不要一上来就改 NPS/SNC。默认值(NPS1 / SNC 关闭)是厂商调过的"平均最优"。只有当你明确知道自己的负载是延迟敏感型(比如 CFD、风洞、金融定价),并且已经做过基线测量,才考虑调大。改完必须重新测。

### 2.5 三种常见服务器的拓扑形状

| 机器类型 | node 数 | CPU 分布 | 内存分布 | 注意 |
| --- | --- | --- | --- | --- |
| 双路普通服务器 | 2 | 每 CPU 一个 node | 每边一半 | 最常见,也最容易踩坑 |
| 双路 + NPS4 | 8 | 每 socket 4 个 node | 每 node 1/8 | 绑核时必须绑对"哪 1/8" |
| 单路 EPYC | 1~4 | 全在一个 socket | 全在一颗 CPU | 看着像 UMA,其实内部有远近 |
| 四路大型机 | 4 | 每 CPU 一个 node | 每边 1/4 | 距离表不是常数 |
| 开了 SNC2 的 Intel | 4(2 socket × 2) | 每 socket 2 个 | 每 node 1/4 | `lscpu` 的 socket 数仍是 2 |

### 2.6 虚拟机里的 vNUMA

虚拟机默认看到的是"一颗假 CPU + 一块连续内存"(UMA)。这让 vNUMA 消失了,**guest 内部怎么绑核都是假的**——因为物理落点由 hypervisor 决定。

当虚拟机配置的 vCPU 数**超过一个物理 NUMA 节点**的核数时,合理配置的 hypervisor(ESXi、KVM、Hyper-V)会自动暴露 vNUMA:guest 里能看到 2 个或更多 vnode,里面也能用 numactl。

要点:

- **vCPU 数 ≤ 单 node 物理核数** 时,通常不暴露 vNUMA,guest 看到的是 UMA。这是好事(简单),但你也就无法做出更细的优化。
- **vCPU 跨 node 但内存没跟着分**,是最糟的组合:guest 以为内存是均匀的,实际大量远程访问,而且它自己看不到。
- 在 guest 里跑 `numactl --hardware` 如果只看到 1 个 node 却有 64 个 vCPU,大概率是 UMA 暴露,**此时 guest 内的绑核调优收益接近于零**,应该去宿主层做 CPU/内存的 pinning。

---

## 三、一次访存的数据流:钱花在哪里

这一节是全文最硬的部分。看不懂没关系,记住结论就行:**本地访问是"一条流水线",远端访问是"两条流水线 + 一次过路费"。**

### 3.1 本地命中:最短路径

CPU 0 上的线程读一个变量,数据在本地内存:

```mermaid
sequenceDiagram
    autonumber
    participant T as 线程(跑在 CPU0 的核上)
    participant L1 as L1 / L2 私有缓存
    participant L3 as L3(socket 0 共享)
    participant HA as Home Agent / CHA
    participant IMC as 内存控制器
    participant D as DRAM(插在 socket 0 上)

    T->>L1: ① 取指 / 加载,先查 TLB
    Note over L1: TLB 命中 → 有物理地址<br/>TLB 未命中 → 走页表(可能多次访存)
    L1->>L1: ② 查 L1,未命中
    L1->>L3: ③ 查 L2、再查 L3
    L3->>HA: ④ L3 也没有,请求交给分拣员
    HA->>HA: ⑤ 查 snoop filter<br/>确认没有别人缓存着这份数据
    HA->>IMC: ⑥ 地址被判为本节点,发给内存控制器
    IMC->>D: ⑦ 拆成 bank / row / column,发 CAS 命令
    D-->>IMC: ⑧ 数据从颗粒读出(DRAM 本身的延迟占大头)
    IMC-->>HA: ⑨
    HA-->>L3: ⑩ 顺手填进 L3
    L3-->>L1: ⑪ 逐级回填 L2、L1
    L1-->>T: ⑫ 寄存器拿到数据
```

时间都花在哪儿(量级,双路 DDR5):

| 步骤 | 典型耗时 | 占比感觉 |
| --- | --- | --- |
| ① TLB 命中 | 0 ns(并行) | 免费 |
| ② L1 命中 | 1~2 ns | 几乎免费 |
| ③ L2 命中 | 5~7 ns | 很便宜 |
| ④ L3 命中 | 15~20 ns | 还行 |
| ⑤⑥ Home Agent + 判定 | 10~20 ns | 开始有感 |
| ⑦⑧ DRAM 访问 | 60~80 ns | **大头** |
| ⑪⑫ 回填 + 返回 | 5~10 ns | 收尾 |
| **合计(本地 DRAM)** | **约 90~110 ns** | — |

注意一个反直觉的事实:**DRAM 颗粒本身的物理延迟是很难压缩的**(电容充放电 + CAS 时序),这部分谁也优化不了。所以优化的空间全在"能不能不去 DRAM"——也就是缓存命中率,以及"去哪个 DRAM"——也就是 NUMA 亲和。

### 3.2 远端访问:多出来的四步

现在 CPU 0 上的线程读的数据,物理上插在 socket 1:

```mermaid
sequenceDiagram
    autonumber
    participant T as 线程(CPU0 核)
    participant L30 as L3 (socket 0)
    participant HA0 as Home Agent 0<br/>发现地址不归自己管
    participant UPI as UPI / Infinity Fabric
    participant HA1 as Home Agent 1<br/>地址真正的归属者
    participant L31 as L3 (socket 1)
    participant D1 as DRAM (socket 1)

    T->>L30: ① L1/L2/L3 逐级未命中
    L30->>HA0: ② 请求到达本节点分拣员
    HA0->>HA0: ③ 查地址映射表:这段地址属于 node 1
    Note over HA0: 关键分叉点<br/>归自己 → 本地路径(上一张图)<br/>不归自己 → 打包上网
    HA0->>UPI: ④ 封装成互联报文,排队等链路
    Note over UPI: 链路是共享资源<br/>拥塞时这里排队最久
    UPI->>HA1: ⑤ 跨过 socket 边界,到达对端
    HA1->>HA1: ⑥ 查 snoop filter:数据是否已在某核缓存里
    alt 数据被 socket 1 某个核的缓存持有
        HA1->>L31: ⑦a 直接从对端 L3 取(最快)
    else 数据只在内存里
        HA1->>D1: ⑦b 向 socket 1 的内存控制器取数
        D1-->>HA1: ⑧ 从 DRAM 读出
    end
    HA1-->>UPI: ⑨ 沿原路返回
    UPI-->>HA0: ⑩ 再穿一次 socket 边界
    HA0-->>L30: ⑪ 填入本地 L3(下次就本地命中了)
    L30-->>T: ⑫ 返回给核心
```

对比两张图,**远端多了 4 个动作**:

1. **判定"(③)**:Home Agent 要查地址归属。这一步本地也要做,但本地做完就结束了。
2. **打包 + 排队(④)**:互联链路是共享的,报文要排队。**拥塞时这一步没有上限**。
3. **第二次查目录(⑥)**:对端的 Home Agent 还要再判一次数据在不在别人的缓存里。多一次查找,多一份元数据流量。
4. **再次穿越边界(⑩)**:返回路径还要再交一次过路费。

延迟账本:

| 环节 | 本地 | 远端 |
| --- | --- | --- |
| 缓存逐级查找 | 20 ns | 20 ns |
| Home Agent 判定 | 15 ns | 15 ns(本端)+ 15 ns(对端) |
| 互联传输 | 0 | **30~60 ns** |
| DRAM 访问 | 70 ns | 70 ns |
| 回程 | 5 ns | 5 ns |
| **总计** | **~110 ns** | **~155~185 ns** |

**这就是"1.6~2 倍"的来历。** 而如果你的程序是**指针追逐**型(链表、树、哈希表随机访问),每一次访问都是这个延迟,而且延迟无法被并行掩盖——性能直接砍半。

### 3.3 带宽账本:更隐蔽的杀手

延迟只是故事的一半。另一半是带宽,而且更阴险,因为**它在单线程测试里完全看不出来**。

本地内存带宽由本节点自己的内存控制器提供,比如 8 通道 DDR5-4800,理论约 300 GB/s 量级,一台机器两个节点就是两套,互不干扰。

跨节点带宽则**全部挤过那一条(或几条)UPI / xGMI 链路**:

| | 本地带宽 | 跨节点带宽 |
| --- | --- | --- |
| 资源归属 | 本节点内存控制器独享 | **两个 socket 上所有核共享** |
| 单核能拿到 | 15~25 GB/s | 8~15 GB/s |
| 64 核同时抢 | 仍然接近满带宽(受限于内存控制器) | **每核可能只剩 1~2 GB/s** |
| 扩 socket 能提升吗 | 能 | **不能,总管线是固定的** |

这就解释了一个经典现象:**某程序在单路机器上跑得很好,换双路机器反而更慢。** 因为它在双路机器上恰好把一半数据放到了远端节点,于是所有核排队挤那条互联。

**判断方法**:跑带宽测试时同时看 `numastat` 的 `numa_foreign` / `other_node` 指标(见第五章)。如果 `other_node` 的计数在飞涨,带宽就已经被互联卡住了。

### 3.4 写操作:比读更贵

写比读麻烦,因为现代 CPU 的缓存是**写回 + 写分配**的:你要写一个字节,硬件通常得先把整个缓存行(64 字节)读进来(这叫 **RFO**,Read For Ownership),改完再标记为脏。

跨节点写就变成了这样:

1. 本端发 RFO 请求到对端 Home Agent。
2. 对端检查:这个缓存行现在有没有被别人的核持有?如果有,**必须让对方先把脏数据吐出来**(缓存一致性协议)。
3. 数据落到本端缓存,标记脏。
4. 未来某个时刻写回,又要跨一次节点。

所以 **"跨节点写" 的成本 ≈ "跨节点读" + "一致性协商"**,往往比读更慢,而且更容易受拥塞影响。

一个非常常见的隐形跨节点写:**多线程共享的计数器 / 锁变量 / 引用计数**。它们只占几十字节,但因为被两个 node 的核反复抢,每次都要跨节点做一致性协商,能把性能拖垮。这类问题叫 **伪共享(false sharing)的 NUMA 版**,本质是"一行缓存被两个节点的核来回抢"。

```mermaid
flowchart LR
    subgraph N0["Node 0"]
        T0["线程 A<br/>反复 atomic++"]
    end
    subgraph N1["Node 1"]
        T1["线程 B<br/>反复 atomic++"]
    end
    T0 <-->|"同一行缓存<br/>来回争夺所有权<br/>每次大约 150ns 以上"| T1
```

**修法**:让每个节点各写自己的本地副本,最后再汇总(padding + per-node accumulator)。这在 DPDK、Redis 多线程、数据库的 per-CPU 统计里都是标准做法。

---

## 四、内存到底落在哪个节点:first-touch 是第一号坑

### 4.1 结论先放这里

Linux 默认的内存分配策略叫 **first touch**(首次触碰):

> **一个匿名内存页,在它被第一次写入(触发缺页异常)的那一刻,由"当时正在执行的那颗 CPU"决定它落在哪个 NUMA 节点。**

注意三个关键词:

- **第一次写入**:只读不写不会分配物理页(共享的零页)。
- **那一刻**:不是 `malloc` 的时候,不是 `mmap` 的时候,是**真正写进去**的时候。
- **那颗 CPU**:不是"你的进程属于哪个 node",是"这颗线程此刻恰好被调度到哪颗核上"。

这就意味着:**如果你的程序在启动时用单线程初始化了一大块内存,那么这块内存会 100% 落在那一颗核所在的节点上。** 不管后面有多少线程要用它。

### 4.2 一次典型的翻车时序

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度器
    participant M as 主线程
    participant K as 内核(缺页处理)
    participant N0 as Node 0 内存
    participant N1 as Node 1 内存
    participant W1 as 工作线程 1(被调度到 node1)

    M->>S: ① 进程启动,主线程被放到 CPU 0(node0)
    M->>M: ② malloc(64GB) —— 只是虚拟地址,无物理页
    M->>K: ③ memset 初始化前 64GB 数据(逐页写)
    K->>K: ④ 每页触发一次缺页异常
    K->>N0: ⑤ 当前 CPU 在 node0 → 全部页分配到 node0
    Note over N0: 64GB 物理内存全部落在 node0<br/>node1 的内存完全没用上
    M->>S: ⑥ 创建 64 个工作线程
    S->>W1: ⑦ 一部分线程被调度到 node1 的核上
    W1->>N0: ⑧ 访问数据 → 全部是远端访问
    Note over W1,N0: 延迟 1.8 倍<br/>且所有跨节点流量挤一条互联
    W1-->>S: ⑨ 越快越糟:线程跑得越欢,拥塞越严重
```

这个时序图值得反复看。**它解释了为什么"多线程程序在双路机器上不如单路"** —— 内存全在一侧,另一侧的核全在做远程访问,还要交过路费。

而且这个坑极其隐蔽:程序逻辑完全正确,`numactl -H` 看着也正常,只有在 `numastat` 里才能看到 `numa_foreign` 和 `other_node` 在飙升。

### 4.3 五种内存策略

Linux 提供了几种 mempolicy,用 `numactl` 或 `set_mempolicy()` 设置:

| 策略 | numactl 参数 | 行为 | 适合 |
| --- | --- | --- | --- |
| 默认 / 本地 | 不加参数 | first-touch,谁碰谁分配 | 通用,但要求初始化也对齐 |
| 绑定 bind | `--membind=0` | **只**从 node0 分配,不够就失败/回收 | 指定节点独占,严格可控 |
| 优先 preferred | `--preferred=0` | 优先 node0,不够时**溢出**到别的节点 | 想省心又要性能 |
| 交错 interleave | `--interleave=all` | 按页轮流分配到所有节点 | 带宽型负载、不确定谁用 |
| 本地 local | `--localalloc` | 总是在当前 CPU 的节点分配 | 配合绑核使用 |

三句话选型:

- **追求最低延迟**:`--membind` 死绑一个节点,让线程和内存严格同侧。
- **追求最大带宽、且数据大家都要读**:`--interleave=all`,把页打散,让两个内存控制器同时干活。
- **既想省心又不想踩大坑**:`--preferred`,溢出机制保证不会因为节点满而失败。

`bind` 和 `preferred` 的关键差别:**bind 是硬约束,节点满了宁可触发回收甚至 OOM;preferred 是软约束,节点满了自动去借。** 生产环境用 bind 要非常小心,下面第八章会讲这个坑。

### 4.4 三种典型错误写法

**错误一:主线程初始化,多线程消费**

```c
/* 反例:内存全落在主线程所在的 node */
char *buf = malloc(SIZE);
memset(buf, 0, SIZE);          /* ← 此刻只有主线程在跑,全落一个 node */
#pragma omp parallel for
for (int i = 0; i < N; i++)    /* ← 各线程散在两个 node 上 */
    buf[i] = work(buf[i]);
```

**错误二:先分配后绑核**

```bash
numactl --cpunodebind=0 ./app    # 进程启动就绑了 node0
# 但 app 内部 fork 出的子进程 / 线程没继承?
# 更常见的是:绑核生效了,但内存策略是默认的,而初始化发生在绑核之前
```

`numactl` 的绑定会被子进程继承,但**已经被分配并触碰过的页不会迁移**。所以顺序是:先绑,再分配,再触碰。

**错误三:以为 `malloc` 就落位了**

```c
char *p = malloc(1GB);   /* 此时一个物理页都没有 */
/* 用 numastat 看:内存占用几乎不变,因为还没触碰 */
```

虚拟内存是"承诺",物理页是"兑现"。**没写过 = 没分配。**

### 4.5 正确写法:谁用谁初始化

核心原则一句话:**让将来要用这块内存的线程,自己去触碰它。**

```c
/* 正例:每个线程初始化自己负责的那一段 */
#pragma omp parallel
{
    int tid = omp_get_thread_num();
    size_t begin = (size_t)tid * chunk;
    memset(buf + begin, 0, chunk);   /* ← 由本线程触碰,落在本线程所在 node */
}

/* 然后才开始干活 */
#pragma omp parallel
{
    int tid = omp_get_thread_num();
    size_t begin = (size_t)tid * chunk;
    for (size_t i = begin; i < begin + chunk; i++)
        buf[i] = work(buf[i]);
}
```

**这个改动通常只有几行,但收益可以是 30%~100%。** 它是 NUMA 优化里性价比最高的动作,没有之一。

如果不方便改代码,退而求其次:

```bash
# 打散到所有节点,谁都能就近拿到一部分(牺牲一点延迟,换带宽均衡)
numactl --interleave=all ./app
```

或者用 `numa_balancing` 让内核自动迁移(见 4.6)。

### 4.6 auto NUMA balancing:会帮忙,也会帮倒忙

Linux 3.8 之后有个内核特性 `numa_balancing`:定期给页表项"下毒"(把 PTE 改成不可访问),让线程访问时触发一次轻量缺页,内核借此**统计每个页被哪个节点的线程访问得多**,然后把页迁到热点节点。

```bash
# 看是否开启(1 = 开)
cat /proc/sys/kernel/numa_balancing
# 临时关掉
echo 0 > /proc/sys/kernel/numa_balancing
```

它什么时候有用:

- 长时间运行的进程,访问模式稳定(比如常驻服务跑了几天)。
- 你没法改代码,也没法重启绑定。

它什么时候帮倒忙:

- **短生命周期进程**:统计还没收敛就结束了,白付缺页开销。
- **访问模式在两个节点都均匀**:页被来回搬,**迁移成本大于收益**。这叫 "NUMA 抖动"。
- **大页(THP)场景**:迁移 2MB 大页的代价远高于 4KB 页,抖动更痛。
- **延迟已经很高时**:迁移本身要走内存拷贝 + TLB shootdown,是"全局停顿"级别的小事件。

**实践建议**:延迟敏感型服务(交易、实时风控、DPDK)**关掉它**,自己用显式绑定控制;通用后台服务可以留着。

### 4.7 大页、KSM 与 NUMA 的交互

| 机制 | 对 NUMA 的影响 | 要注意什么 |
| --- | --- | --- |
| 透明大页 THP(2MB) | 一次分配 2MB,只能落在一个 node | 页内不会跨节点,但粒度粗,迁移贵 |
| 显式 hugetlbfs 大页 | **必须按节点预先分配** | 每个 node 的 hugepages 是独立池子,配错就分不到 |
| KSM(内存去重) | 可能把两个不同节点的相同页**合并到一处** | 合并后有一方必然远端访问,延迟敏感场景建议关 |
| 内存压缩 zswap | 与 NUMA 无关,但加剧 CPU 开销 | — |
| 页回收 zone reclaim | 本 node 内存紧张时可能触发 | 见第九章第 5 条 |

大页的 per-node 配置长这样:

```bash
# 给 node0 分 1024 个 2MB 大页
echo 1024 > /sys/devices/system/node/node0/hugepages/hugepages-2048kB/nr_hugepages
# 看每个节点分到了多少
grep -H . /sys/devices/system/node/node*/hugepages/hugepages-2048kB/nr_hugepages
```

**如果你的大页全配在 node0,而进程绑在 node1,它会拿不到大页然后退化(或直接失败)。** 这是 DPDK 部署最经典的错误之一。

---

## 五、先把现状看清楚:观测命令与解读

在动手绑之前,必须先会看。**不看就绑,等于闭着眼睛调参。**

### 5.1 第一眼:numactl --hardware

```bash
numactl --hardware
```

输出已在 2.3 节解读过。再补两个细节:

- `node 0 free` 是**当时**的空闲量。一个 node 快满、另一个还很空,是"本地分配失败、开始跨节点"的强信号。
- 如果输出只有 `available: 1 nodes (0)`,说明你的机器是 UMA(或者 vNUMA 没暴露),**后面所有绑核优化对你都没什么用**,可以省下这份心思。

### 5.2 第二眼:lscpu 找物理核与超线程兄弟

`numactl -H` 给出的 CPU 编号是逻辑编号,**不能直接用来判断"哪两个逻辑核是同一个物理核"**。这个信息在 `lscpu -e` 里:

```bash
lscpu -e=CPU,NODE,SOCKET,CORE,ONLINE
```

输出示例(节选):

```text
CPU NODE SOCKET CORE ONLINE
  0    0      0    0    yes
  1    0      0    1    yes
 ...
 48    0      0   48    yes
 ...
 96    0      0    0    yes     ← CORE 0 的兄弟线程
 97    0      0    1    yes     ← CORE 1 的兄弟线程
```

看 `CORE` 列:**CPU 0 和 CPU 96 的 CORE 都是 0,它们共享同一个物理核的 L1/L2。** 这就是超线程兄弟。

也可以直接读 sysfs:

```bash
cat /sys/devices/system/cpu/cpu0/topology/thread_siblings_list
# 输出:0,96
cat /sys/devices/system/cpu/cpu0/topology/core_id
```

**为什么要关心这个**:如果你把两个重负载线程绑到 CPU 0 和 CPU 96 上,它们会抢同一颗物理核的 L1/L2 和执行单元,**性能可能比不绑还差**。绑核的第一原则是:**先绑满物理核,再考虑兄弟线程。**

### 5.3 第三眼:numastat 看落点

```bash
# 全系统的统计
numastat

# 某个进程的
numastat -p $(pgrep myserver)

# 按 node 看内存分布(更直观)
numastat -m
```

`numastat` 输出示例:

```text
                           node0           node1
numa_hit               4812345678      3928374651
numa_miss                 1234567       987654321
numa_foreign              987654321       1234567
interleave_hit             123456         234567
local_node             4798765432      3901234567
other_node               13579246       876543210
```

六个指标的含义(这是理解 NUMA 的关键词汇表):

| 指标 | 含义 | 高了说明什么 |
| --- | --- | --- |
| `numa_hit` | 成功从**本节点**分配的次数 | 正常,越大越好 |
| `numa_miss` | 本想从本节点分配,**失败**了,只好去别的节点 | 本节点内存不足 |
| `numa_foreign` | 本节点被**别人**借走了内存 | 别人在抢你的内存 |
| `local_node` | 在本节点 CPU 上运行,且内存也在本节点 | 理想状态 |
| `other_node` | 在本节点 CPU 上运行,但**内存在对端** | **这是你要消灭的数字** |
| `interleave_hit` | 交错策略命中 | 用了 interleave 才有意义 |

判断口诀:

- **`other_node` 占 `local_node` 的比例 > 5%** → 有明显的跨节点访问,值得优化。
- **`numa_miss` 高** → 本节点内存真的不够了,不是策略问题,是要么加内存要么改绑定。
- **两个节点都 `other_node` 高** → 典型 first-touch 翻车(内存全在一侧,两边都在跨)。

同一份数据还能从 sysfs 直接读:

```bash
cat /sys/devices/system/node/node0/numastat
for f in /sys/devices/system/node/node*/meminfo; do echo "== $f"; grep -E "MemTotal|MemFree" $f; done
```

### 5.4 第四眼:/proc/PID/numa_maps 看每个映射的落点

这个文件比 `numastat` 细,能看到**每一段虚拟内存映射**分别落在哪些节点:

```bash
cat /proc/$(pgrep myserver)/numa_maps | head -20
```

输出片段:

```text
7f2c00000000 default anon=262144 dirty=262144 N0=262144 active=200000
7f3d00000000 default anon=262144 dirty=262144 N0=131072 N1=131072
7f4e00000000 bind:0 anon=131072 dirty=131072 N0=131072
```

怎么读:

- `anon=262144` 是**页数**(4KB 页,所以约 1GB)。
- `N0=262144` 表示这 1GB **全在 node0**。
- `N0=131072 N1=131072` 表示平分。
- `bind:0` 表示这段内存被显式绑定到 node0。
- `default` 表示用默认策略(first-touch)。

**这是定位"哪块内存放错了"最快的工具。** 看到 `default anon=64GB N0=64GB` 而进程有 64 个线程跑满两个 node,基本就能确定是初始化阶段的问题。

### 5.5 第五眼:perf 定位具体是哪个变量在跨节点

如果知道有跨节点访问,但不知道是哪段代码,可以用 `perf` 的 NUMA 相关事件(需要 CPU 支持):

```bash
# 统计跨节点相关的内存事件(不同平台事件名不同,先列出来)
perf list | grep -i -E "numa|remote|offcore|mem_"

# 常见可用事件举例(Intel)
perf stat -e offcore_response.all_requests.llc_miss.remote_dram \
           -e offcore_response.all_requests.llc_miss.local_dram \
           ./app
```

如果平台不支持这些事件,退化为"分段消元法":把程序里的大块内存分配注释掉,一块块试,配合 `numastat -p` 看 `other_node` 怎么变。土,但一定有效。

### 5.6 症状 → 命令对照表

| 你观察到的现象 | 先跑这条 | 大概率的病因 |
| --- | --- | --- |
| 双路机器比单路慢 | `numastat -p PID` | first-touch 翻车,`other_node` 高 |
| 绑核后更慢 | `numastat` + `lscpu -e` | 只绑了核没绑内存,或绑到 HT 兄弟 |
| 延迟毛刺大、抖动 | `cat /proc/sys/kernel/numa_balancing` | 页迁移抖动 |
| 内存明明还剩很多却 OOM | `numactl -H` 看 per-node free | bind 死绑导致单节点耗尽 |
| 网卡吞吐上不去 | `cat /sys/class/net/eth0/device/numa_node` | 中断/队列与网卡不在同一 node |
| 容器里性能不稳 | `cat /sys/fs/cgroup/.../cpuset.mems.effective` | 容器没限制 mems,漂到别的 node |
| 大页申请失败 | `grep . /sys/devices/system/node/node*/hugepages/*/nr_hugepages` | 大页没配在目标节点 |

---

## 六、绑核:从"能用"到"用对"

### 6.1 绑核其实要绑三层

这是全篇最重要的一节。很多"绑核"教程只讲第一层,所以绑完没效果。

```mermaid
flowchart TB
    subgraph L1["第一层 · CPU 亲和性(线程跑在哪)"]
        A1["把线程钉在某些核上<br/>不再被调度器搬来搬去"]
        A1 --> A2["工具:taskset / numactl --physcpubind<br/>sched_setaffinity / cgroup cpuset.cpus"]
    end

    subgraph L2["第二层 · 内存策略(页放在哪)"]
        B1["决定新分配的页落在哪个节点"]
        B1 --> B2["工具:numactl --membind / --preferred<br/>set_mempolicy / numa_alloc_onnode<br/>cgroup cpuset.mems"]
        B2 --> B3["注意:已经落位的页不会自动搬<br/>要靠 migratepages 或 numa_balancing"]
    end

    subgraph L3["第三层 · 中断与 DMA(数据从哪进来)"]
        C1["网卡 / NVMe 的中断在哪个核处理"]
        C1 --> C2["DMA 缓冲区在哪个节点的内存"]
        C2 --> C3["工具:/proc/irq/N/smp_affinity_list<br/>irqbalance 策略 / RSS 队列 / XPS"]
    end

    L1 --> L2 --> L3
    L3 --> R["三层对齐 = 真正的本地访问"]
```

只用第一层,你会得到一个"钉在 node0 上、但一直在读 node1 内存"的进程。**这就是"绑了核反而更慢"的头号原因**:

- 不绑的时候,调度器至少还会把线程挪到数据所在的节点附近(有些情况会);
- 绑死之后,线程只能在原地,每次访问都固定远端,**一点翻盘的机会都没有**。

### 6.2 为什么"只绑核"可能更慢:一个具体的推论

假设进程 A 有 32 个线程,64GB 数据,数据全在 node0(first-touch 导致),机器双路各 48 核。

| 启动方式 | 有效算力 | 有效内存带宽 | 结果 |
| --- | --- | --- | --- |
| 不绑 | 两个 node 都用,一半线程本地、一半远程 | 本地带宽 + 跨节点带宽 | 基线 |
| `--cpunodebind=0` | **只有 node0 的 48 核**(浪费一半) | 全部本地 | 可能变慢:算力砍半 |
| `--cpunodebind=0 --membind=0` | node0 的 48 核 | 全部本地 | **快,但只用了一半机器** |
| `--interleave=all`(不绑核) | 两个 node 都用 | 两个内存控制器都用 | **通常是双路机器的最优解** |
| 改造代码:线程各自初始化本地数据 + 各绑各的 node | 两个 node 都用 | 两套本地带宽 | **最优,但要改代码** |

看懂这张表,你就明白为什么绑核前必须先问一句:**"我到底想让进程用几个节点?"**

### 6.3 四类工具,各管一段

| 工具/机制 | 管什么 | 粒度 | 何时用 |
| --- | --- | --- | --- |
| `taskset` | 只绑 CPU | 进程/线程 | 临时调试,已有 numactl 时可不用 |
| `numactl` | CPU + 内存策略 | 整个进程树 | **最常用,首选** |
| `chrt` / `nice` | 调度优先级(不绑核) | 进程 | 和绑核互补,解决抢占 |
| cgroup `cpuset` | CPU + 内存节点 | 一组进程 | 容器、多租户隔离 |
| `set_mempolicy()` / libnuma | 内存策略 | 线程/进程 | 程序内自适应 |
| `migratepages` | 迁移已分配的页 | 进程的页 | 事后补救 |

### 6.4 命令速查:可以直接抄

```bash
# ========== 查看 ==========
numactl --hardware                    # 拓扑概览
numactl --show                        # 当前 shell/进程的策略
taskset -pc $$                        # 当前进程的 CPU 亲和
numastat -p PID                       # 进程的内存分布
cat /proc/PID/numa_maps               # 每段映射的落点

# ========== 绑定整个进程 ==========
# 最常用:绑一个 node 的 CPU + 只在该 node 分配内存
numactl --cpunodebind=0 --membind=0 ./app

# 指定具体物理核(注意避开 HT 兄弟)+ 优先内存
numactl --physcpubind=0-15 --preferred=0 ./app

# 交错:所有节点轮流分配,最大化带宽
numactl --interleave=all ./app

# 只绑内存不绑 CPU(少见,但有用:让 CPU 自由调度,内存固定在快的那边)
numactl --membind=0 ./app

# ========== 绑定已有进程 ==========
taskset -pc 0-15 PID                  # 改 CPU 亲和
numactl --cpunodebind=0 --membind=0 -- PID   # 注意:numactl 不能改已运行进程的策略
echo 0 > /proc/PID/...                # 没有这个接口

# 已有进程改内存策略:先用 migratepages 把页搬过去
numactl --hardware | grep cpus        # 先确认目标 node 的 CPU 范围
migratepages PID 1 0                  # 把 PID 的页从 node1 搬到 node0
# 注意:migratepages 只搬"当前已分配"的页,新分配的页仍按原策略走

# ========== 验证 ==========
numastat -p PID
cat /proc/PID/numa_maps | head
```

一个容易忽略的点:`numactl` 对**已经运行**的进程无效,它只能在 exec 时生效。要改运行中的进程,只能靠 `taskset`(CPU 部分)+ `migratepages`(页部分),而内存策略本身改不了(除非程序自己调 `set_mempolicy`)。

### 6.5 中断绑核:算清楚那个十六进制掩码

网卡收包靠中断(或轮询)。中断在哪个核上处理,决定了**处理中断的线程和网卡 DMA 缓冲区是不是在同一个节点**。

先找到网卡的中断号:

```bash
grep -E "eth0|ens1f0|mlx5" /proc/interrupts | head
```

输出示例:

```text
 45:  1234567  0  0  0 ...  PCI-MSI 1234567-edge  eth0-TxRx-0
 46:  2345678  0  0  0 ...  PCI-MSI 1234568-edge  eth0-TxRx-1
```

左边 `45`、`46` 是中断号,后面那串数字是**每个 CPU 各自处理了多少次**。如果全挤在 CPU 0 上,说明中断亲和没配好。

然后设置亲和。**推荐用 `smp_affinity_list`(直接写 CPU 编号),别用 `smp_affinity`(十六进制掩码,容易算错)**:

```bash
# 把 45 号中断交给 CPU 4~7 处理
echo 4-7 > /proc/irq/45/smp_affinity_list

# 确认
cat /proc/irq/45/smp_affinity_list

# 老接口(十六进制位掩码),CPU 4~7 = 0xf0
cat /proc/irq/45/smp_affinity
```

十六进制掩码怎么算(面试常考,实际工作中也真的会用到):

| CPU 范围 | 二进制(从高位数) | 十六进制 |
| --- | --- | --- |
| CPU 0 | ...0000 0001 | `1` |
| CPU 0-3 | ...0000 1111 | `f` |
| CPU 4-7 | ...1111 0000 | `f0` |
| CPU 8-15 | ...1111 1111 0000 0000 | `ff00` |
| CPU 0-15 | ...1111 1111 1111 1111 | `ffff` |
| CPU 48 单个 | 第 48 位为 1 | `1000000000000` |

**规律:每 4 个 CPU 对应 1 个十六进制位,CPU 从低位往高位排。** 掩码是按 32 位或 64 位分组显示的,一台 192 核机器会写成 6 段逗号分隔的十六进制,写错一段就全错——所以**能用 list 接口就别用掩码接口**。

还有一个前提:**`irqbalance` 服务会和你的手工设置打架**。要手工绑,先停掉它:

```bash
systemctl stop irqbalance
systemctl disable irqbalance
```

或者保留它,但用它的策略文件 `/etc/sysconfig/irqbalance`(RHEL 系)告诉它"这些中断别动"。

### 6.6 网卡到底插在哪个节点:三步确认

这是绑核方案里最容易搞错、后果最严重的一步。**网卡插在 socket 0 的 PCIe 槽上,但你把它绑给了 socket 1 的核——所有收包都是跨节点的。**

```bash
# 第一步:网卡属于哪个 NUMA 节点(-1 表示未知/不受限)
cat /sys/class/net/eth0/device/numa_node

# 第二步:该 PCIe 设备本地(同节点)的 CPU 列表——这是最准的信息
cat /sys/class/net/eth0/device/local_cpulist

# 第三步:确认网卡的中断都在这些 CPU 上
grep eth0 /proc/interrupts
```

`local_cpulist` 直接给你答案:"这块卡和这些 CPU 是一伙的"。**绑核时优先用这个列表,而不是自己猜 node 号。**

### 6.7 网卡、内存、CPU 不在一个节点会发生什么

```mermaid
sequenceDiagram
    autonumber
    participant NIC as 网卡(插在 socket 0 的 PCIe)
    participant RAM0 as 内存 node0
    participant CPU1 as CPU(绑在 node1)
    participant APP as 应用线程(node1)

    NIC->>RAM0: ① DMA 把收到的包写进 rx 环形缓冲区
    Note over RAM0: 缓冲区由驱动在内核初始化时分配<br/>落在"当时执行初始化的 CPU"的节点<br/>通常就是网卡所在 node0
    NIC->>CPU1: ② 发 MSI-X 中断
    Note over CPU1: 如果中断亲和没设,可能落到任意核<br/>包括远端 node1 的核
    CPU1->>RAM0: ③ 跨节点读描述符(远端访问)
    RAM0-->>CPU1: ④ 数据取回,延迟翻倍
    CPU1->>APP: ⑤ 唤醒应用线程(在 node1)
    APP->>RAM0: ⑥ 应用再跨节点读同一份数据
    Note over NIC,APP: 一个包被跨节点访问了两次<br/>而且所有队列挤同一条互联
```

修法就一句话:**让网卡所在节点的核,处理这个网卡的中断,跑这个网卡的应用线程。**

```bash
# 假设 local_cpulist 是 0-47(node0)
echo 0-7 > /proc/irq/45/smp_affinity_list
echo 0-7 > /proc/irq/46/smp_affinity_list
# 应用也跟着绑
numactl --physcpubind=0-7 --membind=0 ./app
```

### 6.8 多队列网卡的进阶:一个队列一个核

现代网卡有几十个 RX/TX 队列,每个队列有独立的中断。正确做法是**队列和核一一对应**:

```bash
# 看队列数
ethtool -l eth0

# 看每个队列的中断
grep eth0 /proc/interrupts

# 队列 0 中断 45 → CPU 0,队列 1 中断 46 → CPU 1,依此类推
for i in $(seq 0 7); do
  irq=$((45 + i))
  echo $i > /proc/irq/$irq/smp_affinity_list
done

# 再让应用线程和队列一一对应(常见做法:每线程一个队列)
```

如果用了 RPS/RFS(软件层面的收包分散),还要注意 `rps_cpus` 是另一个掩码文件:

```bash
cat /sys/class/net/eth0/queues/rx-0/rps_cpus
```

**但要注意:RPS 在 NUMA 机器上可能有害**——它把包分给"另一个节点"的核处理,凭空制造跨节点访问。延迟敏感场景建议关掉 RPS,用硬件多队列 + 中断亲和。

### 6.9 GPU 与 NVMe 的亲和

**GPU**:`nvidia-smi topo -m` 会打一张矩阵,告诉你哪块 GPU 和哪块网卡之间是 NVLink、哪块 GPU 挂在哪个 CPU 上:

```bash
nvidia-smi topo -m
```

```text
        GPU0    GPU1    NIC0    CPU Affinity    NUMA Affinity
GPU0     X      NV4     NV1     0-47            0
GPU1    NV4      X      NV1     0-47            0
NIC0    NV1     NV1      X
```

`NUMA Affinity` 那列直接告诉你该绑哪个 node。**GPU 训练任务如果 CPU 侧数据加载跑在另一个 node 上,PCIe 传输和内存访问会双重受损。**

**NVMe**:

```bash
# 找盘挂在哪个节点
cat /sys/block/nvme0n1/device/device/numa_node
# 中断也绑到同侧
grep nvme0 /proc/interrupts
```

**中断线程化(threaded IRQ)**:如果中断被内核线程化(`irq/45-eth0-TxRx-0`),可以用 `chrt` 提高它的优先级,避免被普通任务抢占:

```bash
ps -eLo pid,comm,psr,pri | grep irq/
chrt -f -p 90 $(pgrep -f "irq/45-eth0")
```

### 6.10 完整决策流程

```mermaid
flowchart TD
    S["开始:我有一个要优化的进程"] --> Q1{"numactl -H<br/>看到几个 node?"}
    Q1 -->|"只有 1 个"| U["UMA 或 vNUMA 未暴露<br/>绑核收益很小<br/>去查宿主层或别折腾了"]
    Q1 -->|"2 个及以上"| Q2{"进程是否<br/>占满整机?"}

    Q2 -->|"占满整机(如大数据、Web 集群)"| I["用 interleave=all<br/>让两个内存控制器都干活<br/>不要 cpunodebind"]
    Q2 -->|"只占一部分(如单实例数据库)"| Q3{"负载类型?"}

    Q3 -->|"延迟敏感<br/>小对象随机访问"| B["cpunodebind + membind<br/>死绑一个 node<br/>关掉 numa_balancing"]
    Q3 -->|"带宽敏感<br/>大块顺序扫描"| I2["interleave + 不绑核<br/>或按线程均分到各 node"]
    Q3 -->|"混合,说不清"| P["preferred + 绑核<br/>先跑基线再决定"]

    B --> Q4{"有没有网卡/GPU<br/>参与?"}
    I --> Q4
    I2 --> Q4
    P --> Q4

    Q4 -->|"有"| Q5["查 local_cpulist / nvidia-smi topo<br/>把中断和线程都放到同侧"]
    Q4 -->|"没有"| Q6["纯计算:确认内存初始化<br/>由各线程自己完成"]

    Q5 --> V["验证:numastat -p 看 other_node<br/>应接近 0"]
    Q6 --> V
    V --> G["对比基线:吞吐 / P99 延迟<br/>没改善就回滚"]
```

### 6.11 按负载类型选策略

| 负载 | 推荐策略 | 理由 | 典型命令 |
| --- | --- | --- | --- |
| Redis / Memcached 单实例 | 单 node 死绑 | 全内存随机访问,延迟最敏感 | `numactl --cpunodebind=0 --membind=0 redis-server` |
| MySQL / PostgreSQL | 单 node 或 interleave | 缓冲池大,两种都要试 | 见下 |
| 大数据(Spark/Flink) | interleave,不绑核 | 吞吐优先,数据大家都要读 | `numactl --interleave=all` |
| Nginx / 网关 | 多实例,每实例绑一个 node | 天然可复制 | 起 2 个进程各绑一边 |
| DPDK | 严格绑核 + 大页按节点配 + 中断关掉轮询 | 极致延迟 | `--socket-mem 4096,4096 --lcores` |
| Java 服务 | `-XX:+UseNUMA` + 绑核 | JVM 会按 node 分代分配 | `numactl --cpunodebind=0 java -XX:+UseNUMA` |
| HPC / MPI | 每 rank 绑一个核 + 就近内存 | 通信和计算都要对齐 | `numactl --physcpubind=N --membind=N` |
| 容器平台 | cpuset + mems 同时限制 | 避免漂移 | 见第七章 |

**关于 MySQL 的具体建议**(很多人问):

- 如果**单实例、内存小于单 node 容量**:`--cpunodebind=0 --membind=0`,让 buffer pool 和线程全在一侧。
- 如果**单实例、buffer pool 大于单 node 容量**:必然跨节点,这时用 `--interleave=all`,并接受延迟上升换带宽。
- 如果**多实例**:每个实例绑一个 node,是双路机器上最省心的方案。**一台 2×64 核的机器跑 2 个 32 核实例,往往比 1 个 64 核实例吞吐更高**,就是这个原因。

---

## 七、容器与 Kubernetes 里的 NUMA

### 7.1 cpuset 的两个文件必须一起设

cgroup 的 cpuset 控制器有两个关键文件:

- `cpuset.cpus`:这个组能用哪些 **CPU**
- `cpuset.mems`:这个组能用哪些 **内存节点**

**只设 cpus 不设 mems**,容器里的进程会被允许在所有节点分配内存,于是 first-touch 又赢了——容器在 node0 跑,却往 node1 写数据。

```bash
# 手工设一个 cgroup(现代内核用 cgroup v2 路径)
mkdir -p /sys/fs/cgroup/mysvc
echo "0-15" > /sys/fs/cgroup/mysvc/cpuset.cpus
echo "0"    > /sys/fs/cgroup/mysvc/cpuset.mems
echo $$     > /sys/fs/cgroup/mysvc/cgroup.procs
```

验证:

```bash
cat /sys/fs/cgroup/mysvc/cpuset.cpus.effective
cat /sys/fs/cgroup/mysvc/cpuset.mems.effective
```

### 7.2 Docker 的坑

```bash
docker run --cpuset-cpus="0-15" myimage            # ← 只限制了 CPU
docker run --cpuset-cpus="0-15" --cpuset-mems="0" myimage   # ← 这才是对的一对
```

`--cpuset-mems` 这个参数**极少有人写**。默认不写,容器就能用所有节点内存。这是容器化服务在双路机器上性能不稳的常见原因之一。

### 7.3 Kubernetes:CPU Manager + Topology Manager

K8s 层面要两个组件配合:

**CPU Manager**(static 策略):保证"独占核"(exclusive CPU),让容器拿到专属物理核,不被别的 Pod 抢。

**Topology Manager**(single-numa-node 策略):保证"CPU、内存、设备(如 GPU/SR-IOV 网卡)都来自同一个 NUMA 节点"。

kubelet 配置(`/var/lib/kubelet/config.yaml`):

```yaml
cpuManagerPolicy: static
cpuManagerReconcilePeriod: 10s
topologyManagerPolicy: single-numa-node
topologyManagerScope: container
reservedSystemCPUs: "0-1"
kubeReserved:
  cpu: "2"
  memory: "4Gi"
systemReserved:
  cpu: "1"
  memory: "2Gi"
```

四个策略的选择:

| topologyManagerPolicy | 行为 | 适合 |
| --- | --- | --- |
| `none` | 完全不管 | 默认,性能不可控 |
| `best-effort` | 尽量满足,满足不了就放过 | 过渡期 |
| `restricted` | 满足不了就拒绝,但允许非独占 Pod | 推荐 |
| `single-numa-node` | **必须全部资源在一个 node,否则拒绝调度** | 延迟极致敏感 |

### 7.4 一个真正能生效的 Pod 写法

关键:**必须 Guaranteed QoS**(requests == limits),否则 Pod 会掉进共享池,Topology Manager 根本不看它。

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: numa-pinned-app
spec:
  containers:
    - name: app
      image: registry.example.com/app:1.0
      resources:
        requests:
          cpu: "8"
          memory: "16Gi"
        limits:
          cpu: "8"
          memory: "16Gi"
      # 可选:显式声明希望独占的核(需要 static 策略)
      # 一般不用写,K8s 会自动分配
```

验证 Pod 是否真的绑上了:

```bash
# 1. 看 Pod 的 cpuset
kubectl exec numa-pinned-app -- cat /sys/fs/cgroup/cpuset.cpus.effective
kubectl exec numa-pinned-app -- cat /sys/fs/cgroup/cpuset.mems.effective

# 2. 看 Pod 的 QoS 类别,必须是 Guaranteed
kubectl get pod numa-pinned-app -o jsonpath='{.status.qosClass}'

# 3. 看 kubelet 是否把它当独占 Pod
kubectl get pod numa-pinned-app -o yaml | grep -A3 annotations
```

如果 `cpuset.mems.effective` 是 `0-1`(两个节点),说明 NUMA 亲和**没有生效**,尽管 CPU 已经独占。

### 7.5 五个常见失配

| 现象 | 原因 | 修法 |
| --- | --- | --- |
| Pod 有独占核但内存跨节点 | Topology Manager 没开,或没开 single-numa-node | 改 kubelet 配置并重启 |
| 请求 8 核但只拿到 4 核独占 | 节点上没有连续 8 核的空闲 | 减少 requests 或加节点 |
| QoS 是 Burstable | requests ≠ limits(哪怕差 1m) | 严格写相等 |
| GPU Pod 的 CPU 在另一个 node | 设备插件没报拓扑 | 用支持 NUMA 的 device plugin |
| 改了配置不生效 | kubelet 需要重启,且只影响新 Pod | 滚动重建 Pod |

---

## 八、可运行代码:把上面的数字复现出来

三段代码,一段测延迟、一段验 first-touch、一段做巡检。

### 8.1 测量本地 vs 远端的内存延迟

原理:构造一条**指针追逐链**(每个节点的值指向下一个位置,顺序被打乱),让 CPU 完全无法预测和预取,每一步都是真实的缓存缺失。这是业界标准的 "pointer chase" 测延迟方法。

```c
/* latency_probe.c —— 测量每个 NUMA 节点的内存访问延迟
 * 编译:gcc -O2 -o latency_probe latency_probe.c -lnuma
 * 需要:libnuma 开发包 (apt install libnuma-dev / yum install numactl-devel)
 * 运行:./latency_probe          (会在每个节点上各测一次)
 */
#define _GNU_SOURCE
#include <stdio.h>          /* printf 等标准 IO */
#include <stdlib.h>         /* malloc / exit */
#include <stdint.h>         /* uint64_t */
#include <string.h>         /* memset */
#include <time.h>           /* clock_gettime */
#include <numa.h>           /* libnuma: numa_available / numa_alloc_onnode */
#include <numaif.h>         /* NUMA 相关补充定义 */

#define NODES_ELEMS (8UL * 1024 * 1024)   /* 链上有 8M 个指针,共 64MB,远超任何 L3 */
#define STEPS       (4UL * 1024 * 1024)   /* 每次测量走 4M 步 */

/* 返回单调递增的纳秒时间戳,用于计时 */
static double now_ns(void)
{
    struct timespec ts;                       /* 存放秒 + 纳秒 */
    clock_gettime(CLOCK_MONOTONIC, &ts);      /* CLOCK_MONOTONIC 不受系统时间调整影响 */
    return (double)ts.tv_sec * 1e9 + (double)ts.tv_nsec;
}

/* xorshift64:一个极简伪随机数发生器,保证每次运行的洗牌结果可复现 */
static uint64_t rng_state = 0x9E3779B97F4A7C15ULL;

static uint64_t xorshift64(void)
{
    uint64_t x = rng_state;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    rng_state = x;
    return x;
}

int main(void)
{
    if (numa_available() < 0) {               /* 检查内核是否支持 NUMA 接口 */
        fprintf(stderr, "本机不支持 NUMA(或 libnuma 未正确安装)\n");
        return 1;
    }

    int max_node = numa_max_node();           /* 最大节点编号,节点数 = max_node + 1 */
    printf("检测到 %d 个 NUMA 节点(编号 0..%d)\n", max_node + 1, max_node);

    /* perm 与链分开申请:perm 只是构建期的临时数组,测完可释放 */
    size_t *perm = malloc(NODES_ELEMS * sizeof(size_t));
    if (!perm) { perror("malloc perm"); return 1; }

    /* 逐个节点测:分配在本节点 + 线程也绑在本节点,测的是"纯本地延迟" */
    for (int node = 0; node <= max_node; node++) {
        if (numa_bitmask_isbitset(numa_all_nodes_ptr, node) == 0)
            continue;                         /* 该节点可能被内核屏蔽(如内存全坏) */

        /* 把本线程绑到该节点,这样下面测到的既是本地读,也是同节点执行 */
        if (numa_run_on_node(node) != 0) {
            fprintf(stderr, "警告:无法把线程绑定到 node %d\n", node);
        }

        /* 在该节点的内存上分配链表本体,共 64MB */
        size_t *link = numa_alloc_onnode(NODES_ELEMS * sizeof(size_t), node);
        if (!link) { perror("numa_alloc_onnode"); return 1; }

        /* 把 0..N-1 填进 perm,然后做 Fisher-Yates 洗牌 */
        for (size_t i = 0; i < NODES_ELEMS; i++)
            perm[i] = i;
        for (size_t i = NODES_ELEMS - 1; i > 0; i--) {
            size_t j = xorshift64() % (i + 1);   /* 随机选一个 [0, i] 的下标 */
            size_t t = perm[i]; perm[i] = perm[j]; perm[j] = t;  /* 交换 */
        }

        /* 按洗牌顺序串成环:perm[0] -> perm[1] -> ... -> perm[N-1] -> perm[0]
         * 这样从任意一个下标出发都能走满 N 步而不越界,且访问顺序完全随机 */
        for (size_t i = 0; i < NODES_ELEMS; i++)
            link[perm[i]] = perm[(i + 1) % NODES_ELEMS];

        /* 预热:先走一小段,把 TLB 和部分缓存填上,避免把冷启动成本算进去 */
        size_t idx = perm[0];
        for (size_t i = 0; i < 1024; i++)
            idx = link[idx];

        /* 正式开始:依赖链保证每一步都必须等上一步的结果,
         * 编译器无法并行化,也无法预取 —— 每一步都是一次真实的访存 */
        double t0 = now_ns();
        for (size_t i = 0; i < STEPS; i++)
            idx = link[idx];
        double t1 = now_ns();

        /* 用 idx 做一次输出,防止整个循环被优化掉 */
        printf("node %d 本地延迟: %.2f ns/次   (终点下标 %zu)\n",
               node, (t1 - t0) / (double)STEPS, idx);

        numa_free(link, NODES_ELEMS * sizeof(size_t));  /* 释放该节点的内存 */
    }

    free(perm);
    printf("\n提示:上面的数字是 [访问在内存在 node N 上、线程也在 node N] 的延迟。\n");
    printf("要测跨节点延迟,用 numactl 把线程绑在一个节点,再让程序分配在另一个节点。\n");
    return 0;
}
```

怎么测跨节点延迟?两个办法:

只有一个细节要注意:**程序里的 `numa_run_on_node()` 会覆盖外层 `numactl` 的 CPU 绑定**,所以想测跨节点,必须让程序不要自己绑。做法是把这一段注释掉:

```c
        /* 测远端延迟时,把下面这块注释掉,改由外层 numactl 绑定线程 */
        /*
        if (numa_run_on_node(node) != 0) {
            fprintf(stderr, "警告:无法把线程绑定到 node %d\n", node);
        }
        */
```

然后**一次运行就能同时拿到本地和跨节点两个数字**:

```bash
gcc -O2 -o latency_probe latency_probe.c -lnuma

# 线程固定在 node0;程序内部仍然按 node 分配内存
numactl --cpunodebind=0 ./latency_probe
```

此时输出的含义变成:

- `node 0` 那行 = 线程在 node0、内存在 node0 → **本地延迟**
- `node 1` 那行 = 线程在 node0、内存在 node1 → **跨节点延迟**

两个数字直接相除,就是这台机器的"远端/本地"代价比。这个比值才是你该记进性能基线的东西。

**预期输出**(双路 DDR5 机器,量级参考):

```text
node 0 本地延迟: 96.34 ns/次
node 1 本地延迟: 101.27 ns/次
```

跨节点会是 150~190ns。**如果两者差距很小(< 10%)**,说明这台机器的节点距离很近(比如片内多 die),或者 BIOS 里 NPS/SNC 设成了 1,跨节点其实走了同一条片内通路。

### 8.2 验证 first-touch:线程在哪个节点,页就落在哪

```c
/* first_touch.c —— 演示 first-touch 策略
 * 编译:gcc -O2 -pthread -o first_touch first_touch.c -lnuma
 * 运行:./first_touch
 * 观察:另开一个终端执行 numastat -p <这个进程的 PID>
 */
#define _GNU_SOURCE
#include <pthread.h>        /* 线程 */
#include <stdint.h>         /* intptr_t,用于把指针安全地还原成整数 */
#include <stdio.h>          /* printf */
#include <stdlib.h>         /* malloc / getenv */
#include <string.h>         /* memset */
#include <unistd.h>         /* getpid / sleep */
#include <numa.h>           /* numa_run_on_node / numa_max_node */

#define TOTAL (512UL * 1024 * 1024)   /* 总共 512MB,足以明显落在两个节点上 */

static char *g_buf;                   /* 全局缓冲区,所有线程共享指针 */

/* 线程函数:参数是要绑定的节点号 */
static void *worker(void *arg)
{
    long node = (long)(intptr_t)arg;   /* 由 void* 还原成整数(用 intptr_t 才跨平台安全) */

    /* 关键:把"当前这个线程"绑到指定节点。
     * 注意 numa_run_on_node 影响的是调用它的线程,不是整个进程 ——
     * 这正是我们想要的:两个线程各绑一边。 */
    numa_run_on_node((int)node);

    /* 每个线程负责一半:node0 管前半段,node1 管后半段 */
    size_t half = TOTAL / 2;
    char *p = g_buf + (node == 0 ? 0 : half);

    /* 首次写入 —— 这里才真正分配物理页。
     * 当前 CPU 在 node N,所以这 half 字节全部落在 node N。 */
    memset(p, (int)node, half);

    printf("线程(node %ld)已初始化 %zu MB,pid=%d\n", node, half / (1024 * 1024), getpid());
    return NULL;
}

int main(void)
{
    if (numa_available() < 0) {
        fprintf(stderr, "本机不支持 NUMA\n");
        return 1;
    }
    if (numa_max_node() < 1) {
        fprintf(stderr, "只有一个 NUMA 节点,本演示无效(无法体现差异)\n");
        return 1;
    }

    /* 只申请虚拟地址,此时还没有任何物理页 */
    g_buf = malloc(TOTAL);
    if (!g_buf) { perror("malloc"); return 1; }
    printf("malloc(%lu MB) 完成,此时物理内存占用仍接近 0(未触碰)\n",
           TOTAL / (1024 * 1024));

    pthread_t t0, t1;
    pthread_create(&t0, NULL, worker, (void *)0L);   /* 线程 0 绑 node0 */
    pthread_create(&t1, NULL, worker, (void *)1L);   /* 线程 1 绑 node1 */
    pthread_join(t0, NULL);                          /* 等两个线程都完成初始化 */
    pthread_join(t1, NULL);

    printf("\n现在请另开一个终端执行:\n");
    printf("    numastat -p %d\n", getpid());
    printf("预期:node0 和 node1 各有约 256MB,两边大致相等。\n");
    printf("如果全落在一个节点,说明 numa_run_on_node 没生效(检查权限/内核配置)。\n");
    printf("按回车退出...\n");
    getchar();                     /* 挂住进程,给你时间去另一个终端观察 */
    return 0;
}
```

对比实验:把 `numa_run_on_node()` 那两行注释掉再跑一次,会发现**两个节点各落一半**——因为两个线程被调度器随机放到两颗 CPU 上,谁先触碰谁就"顺手"占了。这正是 first-touch 不可控的地方:**不绑的时候,落点是随机的**。

### 8.3 一键巡检:打印拓扑 + 外设归属 + 建议命令

```bash
#!/usr/bin/env bash
# numa_inspect.sh —— 打印 NUMA 拓扑、关键外设归属,并给出绑核建议
# 用法:bash numa_inspect.sh
set -u

echo "========== 1. NUMA 拓扑 =========="
if command -v numactl >/dev/null 2>&1; then
    numactl --hardware                 # 节点数、各节点 CPU、内存、距离表
else
    echo "未安装 numactl,请先:apt install numactl 或 yum install numactl"
fi

echo
echo "========== 2. CPU / 节点 / 物理核映射 =========="
# CORE 列相同的两个 CPU 是超线程兄弟,绑核时别把重负载同时放上去
lscpu -e=CPU,NODE,SOCKET,CORE,ONLINE 2>/dev/null | head -20

echo
echo "========== 3. 网卡的 NUMA 归属 =========="
for d in /sys/class/net/*; do
    dev=$(basename "$d")
    [ "$dev" = "lo" ] && continue                       # 跳过回环
    [ -e "$d/device" ] || continue                      # 跳过虚拟网卡
    node=$(cat "$d/device/numa_node" 2>/dev/null || echo "?")
    cpus=$(cat "$d/device/local_cpulist" 2>/dev/null || echo "?")
    printf "  网卡 %-12s numa_node=%-3s 本地CPU=%s\n" "$dev" "$node" "$cpus"
done

echo
echo "========== 4. NVMe 盘的 NUMA 归属 =========="
for d in /sys/block/nvme*; do
    [ -e "$d" ] || continue
    # 不同内核版本路径略有差异,两个都试一次
    node=$(cat "$d/device/device/numa_node" 2>/dev/null \
        || cat "$d/device/numa_node" 2>/dev/null \
        || echo "?")
    printf "  磁盘 %-14s numa_node=%s\n" "$(basename "$d")" "$node"
done

echo
echo "========== 5. GPU(如果有) =========="
if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi topo -m | head -20      # NIC0 与 GPU 之间的连接类型 + NUMA Affinity
else
    echo "  未检测到 nvidia-smi"
fi

echo
echo "========== 6. 大页分布(跑 DPDK / 数据库时重要) =========="
for f in /sys/devices/system/node/node*/hugepages/hugepages-*/nr_hugepages; do
    [ -e "$f" ] || continue
    printf "  %s = %s\n" "$f" "$(cat "$f")"
done

echo
echo "========== 7. 自动生成建议命令 =========="
if command -v numactl >/dev/null 2>&1; then
    # 取 node0 的 CPU 列表,生成一条"死绑 node0"的命令模板
    node0_cpus=$(numactl --hardware | awk '/^node 0 cpus:/ { $1=""; $2=""; $3=""; print; exit }' | xargs)
    echo "  # 单实例延迟敏感型(死绑 node0):"
    echo "  numactl --cpunodebind=0 --membind=0 ./your_app"
    echo "  # 单实例带宽型(打散到所有节点):"
    echo "  numactl --interleave=all ./your_app"
    echo "  # node0 的 CPU 编号(供 taskset 使用):"
    echo "  $node0_cpus"
fi

echo
echo "========== 8. 当前 shell 的策略 =========="
numactl --show 2>/dev/null || true
```

跑完这份输出,你就能回答三个问题:**我该绑哪几个核?网卡在谁那边?内存该绑哪个节点?**

### 8.4 一个真实的对比实验

在双路机器上,用 8.1 的程序做四组对照(每组的含义见 6.2 的表):

```bash
# 基线:什么都不绑
./server

# 只绑核:线程固定在 node0
numactl --cpunodebind=0 ./server

# 绑核 + 绑内存:全在 node0
numactl --cpunodebind=0 --membind=0 ./server

# 交错:两个节点都用,内存打散
numactl --interleave=all ./server
```

每组跑三次取中位数,同时记 `numastat -p` 的 `other_node` 数值。典型结果会长这样:

| 组别 | 吞吐(相对) | P99 延迟(相对) | other_node |
| --- | --- | --- | --- |
| 基线 | 1.00 | 1.00 | 高 |
| 只绑核 | 0.85~1.10(不稳) | 0.9~1.3(不稳) | **很高** |
| 绑核 + 绑内存 | 1.35 | 0.55 | ≈ 0 |
| interleave | 1.15 | 0.85 | 中 |

**"只绑核"那一行就是本文开头说的现象**:值不稳定,有时候比基线还差。原因在 6.1 已经拆过——线程被钉住了,内存却在别处,连调度器"顺手挪一下"的机会都没了。

---

## 九、反直觉现象与坑清单

这一节是踩过坑之后才会写出来的东西,建议逐条对照自查。

**1. 绑核之后变慢**
最常见:只绑了核没绑内存(见 6.1)。第二常见:绑到了超线程兄弟核上(`lscpu -e` 的 CORE 列相同)。第三常见:把中断从"哪个核都行"变成了"全压在一个核上",那个核成了瓶颈。

**2. 内存很空却 OOM**
因为 OOM 是**按节点**判定的。`--membind=0` 死绑 node0,node0 用满后即使 node1 还有 200GB 空闲,内核也只能在 node0 里疯狂回收,最后 OOM。**用 bind 之前先算容量,或者改用 `--preferred`**(满了会自动溢出)。

**3. `--interleave` 不是万灵药**
交错能最大化带宽,但会让**每个节点各有一半数据**,对延迟敏感的小对象访问是灾难——每次访问有 50% 概率是远端。**interleave 是带宽工具,不是延迟工具。**

**4. NUMA 节点越多越好是错的**
NPS4 下单核延迟最低,但每个节点内存只有 1/4。一旦工作集超过,跨节点访问比例暴涨,总体更慢。**节点数是"局部性 vs 规模"的权衡,不是单调优化。**

**5. `zone_reclaim_mode` 的陷阱**
某些发行版默认开启 `zone_reclaim_mode`,意思是"本节点内存不足时,优先在本节点回收,而不是去借别的节点"。表现为:**明明有大量空闲内存,程序却在疯狂回收、性能骤降**。

```bash
cat /proc/sys/vm/zone_reclaim_mode
echo 0 > /proc/sys/vm/zone_reclaim_mode     # 允许跨节点借用
```

**6. 页迁移会有全局停顿**
`numa_balancing` 迁移页时要拷贝内存 + 让所有相关核的 TLB 失效(shootdown)。大页迁移尤其痛。表现为**延迟毛刺**,而不是平均延迟上升。**查 P99.9 而不是平均值。**

**7. 虚拟机的 vNUMA 是"看不见的墙"**
guest 里绑核,hypervisor 可能把你绑到任意物理核。**只在 guest 里调优,有时完全是心理安慰。** 要么让 hypervisor 做 pinning,要么确认 vNUMA 已正确暴露。

**8. 容器的 `--cpuset-mems` 很少人写**
默认不限制,容器可以任意节点分配。这在"CPU 绑了、内存没绑"的组合里是最隐蔽的一种。

**9. 内存条插错槽 = 自己造 NUMA 问题**
每个内存通道要均衡插条。8 通道只插 4 条且全在一侧,带宽直接砍半,而且和 NUMA 问题混在一起很难查。**先看 `numactl -H` 每个 node 的 size 是否大致相等**,差太多就是插错了。

**10. 巨型页 + 跨节点 = 灾难放大**
2MB 大页跨节点,等于一次跨节点访问搬运 2MB 中的一小块,但迁移和 TLB 成本按 2MB 算。**大页场景一定要显式绑内存。**

**11. 只优化了 CPU,忘了 DMA**
网卡 DMA 写到内存是不经过 CPU 的,但**缓冲区分配在哪个节点由驱动初始化时决定**。中断在一个节点、缓冲区在另一个节点,是延迟型服务的常见病灶。

**12. "NUMA 感知"的库不一定真感知**
`-XX:+UseNUMA`、`numa_alloc` 这些要用对才有用。判断标准很简单:**跑起来之后 `numastat -p` 的内存分布是不是真的散开了**。没散开就是没生效。

---

## 十、总结:七句话 + 一页速查

**七句话**

1. NUMA 的本质是**访问速度跟位置绑定**:本地约 100ns,远端约 170ns,带宽还要共享一条互联。
2. 每个 socket 有自己的内存控制器和内存条,**跨 socket 只有一条共享通道**——这是所有问题的物理根源。
3. 内存落在哪个节点由 **first-touch** 决定:谁第一次写,就落在谁的节点。**没写过就等于没分配。**
4. **绑核要绑三层**:CPU 亲和、内存策略、中断与 DMA。少一层就白干。
5. 只绑核不绑内存,**可能比不绑更慢**——因为线程被钉死在数据对面,连翻盘机会都没有。
6. 延迟敏感用 `--membind` 死绑;带宽敏感用 `--interleave=all`;**先测基线,再改参数。**
7. 优化完必须验证:**`numastat -p` 的 `other_node` 要接近 0**;不为 0 就说明还有跨节点流量。

**一页速查**

| 我想… | 命令 |
| --- | --- |
| 看拓扑 | `numactl --hardware` |
| 看物理核与 HT 兄弟 | `lscpu -e=CPU,NODE,SOCKET,CORE,ONLINE` |
| 看进程的内存分布 | `numastat -p PID` |
| 看每段内存落在哪 | `cat /proc/PID/numa_maps` |
| 看当前策略 | `numactl --show` |
| 死绑一个节点(延迟优先) | `numactl --cpunodebind=0 --membind=0 ./app` |
| 打散到所有节点(带宽优先) | `numactl --interleave=all ./app` |
| 绑具体核 + 优先内存 | `numactl --physcpubind=0-15 --preferred=0 ./app` |
| 改运行中进程的核 | `taskset -pc 0-15 PID` |
| 搬已经分配的页 | `migratepages PID 1 0` |
| 关自动迁移(降抖动) | `echo 0 > /proc/sys/kernel/numa_balancing` |
| 关本节点优先回收 | `echo 0 > /proc/sys/vm/zone_reclaim_mode` |
| 网卡在哪个节点 | `cat /sys/class/net/eth0/device/numa_node` |
| 网卡该配哪些核 | `cat /sys/class/net/eth0/device/local_cpulist` |
| 中断绑核(推荐) | `echo 0-7 > /proc/irq/45/smp_affinity_list` |
| GPU 拓扑 | `nvidia-smi topo -m` |
| 容器绑核 + 绑内存 | `docker run --cpuset-cpus=0-15 --cpuset-mems=0 ...` |
| K8s 严格 NUMA 对齐 | `topologyManagerPolicy: single-numa-node` |

**最后一句忠告**:NUMA 优化是**测量驱动**的。先跑基线、先看 `numastat`、先确认瓶颈到底在延迟还是在带宽,再动手。**没测过的优化,和没做差不多。**

---

## 参考与延伸

- Linux 内核文档:`Documentation/admin-guide/numastat.rst`、`Documentation/admin-guide/cgroup-v2.rst`(cpuset 章节)
- `man numactl`、`man numa`(libnuma API)、`man taskset`
- ACPI 规范第 5 章:System Locality Information Table(SLIT)与 SRAT
- 各厂商服务器调优手册:Intel 的 SNC、AMD 的 NPS 都有官方白皮书,型号不同默认值不同
- Kubernetes 官方文档:CPU Manager Policy、Topology Manager Policy
- 配套阅读:本博客的 [分布式存储读写慢的完整分析](/posts/distributed-storage-io-slow/)(IO 栈与队列深度)、[NVMe 固态硬盘完全指南](/posts/nvme-ssd-guide/)(PCIe 与设备亲和)
