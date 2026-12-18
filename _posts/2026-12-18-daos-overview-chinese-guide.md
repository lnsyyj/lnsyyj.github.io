---
layout: post
title: DAOS 概述：设计原则、多租户存储池、数据集、性能、自愈与软件生态
description: 按 DAOS 官网 Overview 页面原有章节顺序进行的中文转述，涵盖设计原则、多租户存储池、数据集（容器）、Unmatched Performance 性能说明、带自愈的数据保护与客户端软件生态，附原文链接与版权说明。
date: 2026-12-18 00:00:00 +0800
categories: [技术, 存储]
tags: [DAOS, 分布式存储, 存储池, 数据集, 容器, 纠删码, RDMA, IO500, 自愈]
---

> **来源与版权说明**
>
> - 原文：DAOS 官网 "DAOS Overview" 页面（本次对应其中 "Unmatched Performance" 一节）。
> - 原文链接：<https://daos.io/daos-overview#unmatched_performance>
> - 本文按原文各节顺序用中文转述，不添加原文之外的解读与评论；原文版权归 DAOS 项目及 The Linux Foundation 所有。
> - 文中 20μs、100 万 IOPS 等数字均为原文与 IO500 的表述，非本文实测结果。
> - 原文第五节含一张开启纠删码后性能影响的示意图，本文未收录该图。

---

## 〇、概述

原文标题为 **DAOS Overview**，正文按顺序分为以下几个部分:

1. **Design Principles**——设计原则，说明 DAOS 的基本接口、设计原则和版本机制；
2. **Multi-tenant Storage Pooling**——多租户存储池；
3. **Datasets as First-class Citizen**——数据集作为一等公民；
4. **Unmatched Performance**——性能；
5. **Data Protection with Self Healing**——数据保护与自愈；
6. **Rich Software Ecosystem**——软件生态。

下面按同样的顺序逐节转述。

---

## 一、设计原则(Design Principles)

### 1.1 定位与基础接口

原文指出，DAOS 在设计上是独特的，是 **2012 年到 2024 年、历时 12 年研发**的成果。

DAOS 的基础接口是**高性能、可扩展的键值数组存储(key-value-array store)**，由 `libdaos` 库提供。在它之上已经实现了很多数据模型，例如 POSIX 命名空间、HDF5 数据集、Python。

数据存放在**运行于存储节点上的远端 engine** 中；这些 engine 聚合成一个 **DAOS system**，由这个系统提供全局命名空间，供用户访问数据集。

下面的图仅按原文中的概念关系，把客户端库、DAOS system、pool、container 与 engine 的层级画在一起:

```mermaid
flowchart TB
    subgraph CLIENT["客户端"]
        APP["数据模型<br/>POSIX 命名空间 / HDF5 数据集 / Python"]
        LIB["libdaos<br/>键值数组接口"]
        APP --> LIB
    end

    subgraph SYSTEM["DAOS system：提供全局命名空间"]
        POOL["pool<br/>系统管理员管理的预分配存储预留区"]
        CONT["container<br/>用户管理的数据集，可打快照"]
        POOL --> CONT
        subgraph NODES["存储节点"]
            E0["engine"]
            E1["engine"]
            E2["engine"]
        end
        POOL -. "可横跨全部或部分 engine" .-> E0
        POOL -.-> E1
        CONT -. "数据集存放在远端 engine" .-> E2
    end

    LIB <-->|"存储与访问"| E0
    LIB <--> E1
    LIB <--> E2
```

### 1.2 设计原则清单

原文把设计原则分成两栏列出。

**"不做"的七项:**

- 没有同步读-改-写(No synchronous read-modify-write)
- 不加锁(No locking)
- 不跟踪客户端，也不做客户端恢复(No client tracking or client recovery)
- 没有内核代码(No kernel code)
- 没有供应商锁定(No vendor lock-in)
- 没有集中式元数据服务器(No centralized metadata server)
- 没有数据不一致(No data inconsistencies)

**与之对应的七项设计:**

- 版本化、字节粒度的 I/O(Versioned Byte-granular I/Os)
- 多版本并发控制(Multi-version concurrency control)
- 数据在 I/O 完成时即持久化(Data persistent on I/O completion)
- 端到端位于用户态(End-to-end in user space)
- 基于开源软件构建(Built on open-source software)
- 分布式键值数组存储(Distributed key-value-array store)
- 可串行化的分布式事务(Serializable distributed transactions)

### 1.3 版本(epoch)与设计渊源

原文强调，**版本管理是 DAOS 的核心**。系统成员关系、乃至每一次 I/O 操作，都会被打上一个称为 **epoch** 的版本标签。

原文还说明，DAOS 的设计受到以下经验的影响:

- Lustre 文件系统的实践经验；
- Google Spanner 之类的数据库；
- MPI 这类高性能通信中间件所使用的技术。

---

## 二、多租户存储池(Multi-tenant Storage Pooling)

原文对 pool 的说明如下:

- pool 是由**系统管理员**管理的、预先分配好的(fat-provisioned)存储预留区。
- 一个 pool 可以**横跨全部 engine 或其中一部分 engine**，以提供更大的容量和更高的性能。
- pool 上可以设置**细粒度访问控制列表(ACL)**。

原文列出了 pool 的三种使用场景:

| 场景 | 原文说明 |
| --- | --- |
| 单一持久 pool | 一个 pool 覆盖全部空间，以求简单 |
| 每个项目一个 pool | 为每个项目成员设置细粒度访问控制 |
| 每个作业一个临时 pool | 由批处理管理器为每个作业创建，提供类似 burst buffer(突发缓冲区)的隔离 |

---

## 三、数据集作为一等公民(Datasets as First-class Citizen)

原文指出，DAOS 打破了沿用 30 多年的基于文件的管理方式，**原生支持"数据集"这一概念**。

### 3.1 容器(container)是什么

- 在 DAOS 中，数据集被称为 **container**，由**用户**管理。
- container 是**存储的基本单位**，并且可以**打快照**。原文说，这实际上意味着 DAOS 把管理快照的能力提供给了最终用户。
- 每个 container 都有一个**类型(type)**，用来标识它所存储的数据模型，例如一个 POSIX 命名空间，或者一组 Python 对象。

### 3.2 容器与存储池的差别

- 与 pool 不同，container 是**薄分配(thin-provisioned)** 的，共享它所属 pool 中的空间。
- 一个 POSIX container 可以包含**数万亿个文件或目录**，以及 **PB 级**的数据。
- 单个 container 上可以设置**类似 NFSv4 ACL 的细粒度访问控制**。

### 3.3 管理数据集而不是管理零散文件

原文写道:用户不再管理一堆随意堆放的文件，而是管理数据集，同时获得了一个**高级的容器查询接口**;管理数十亿乃至数万亿个文件也因此变得简单。

---

## 四、Unmatched Performance(性能)

### 4.1 原文的性能表述

- 正如在 **IO500** 挑战中所展示的，DAOS 提供的性能水平比其他方案**高出数个数量级**。
- 原文称，DAOS 是**唯一能够做到读延迟低于 20μs、并且单个存储节点超过 100 万 IOPS** 的存储系统。
- engine 采用基于 **future 与 promise 的异步编程模型**，能够以极少的硬件资源支持非常深的队列深度(queue depth)。

### 4.2 数据与元数据的分布

原文指出，文件系统数据(即文件)和元数据(即目录)，都借助底层的键值数组接口分布到**所有 engine** 上；这个接口在设计上就是**完全分布式、去集群化(declustered)** 的。

### 4.3 网络栈与支持的 fabric

- 由于网络栈是灵活的，DAOS 可以运行在 [libfabric](https://ofiwg.github.io/libfabric/) 或 [UCX](https://openucx.org/) 之上，并在有 RDMA 能力时使用 RDMA。
- 这使得 DAOS 能运行在多种 fabric 上，包括:以太网(Ethernet)、RoCE、InfiniBand、OmniPath、Slingshot。

下面这张时序图按原文对读取过程涉及的各层做示意:

```mermaid
sequenceDiagram
    autonumber
    participant App as 应用
    participant Lib as libdaos / libdfs
    participant Net as 网络栈（libfabric 或 UCX）
    participant Eng as 远端 engine
    App->>Lib: 发起读请求
    Lib->>Lib: 通过分布式键值数组接口访问数据
    Lib->>Net: 发送请求
    Net->>Eng: 在网络 fabric 上传输，有 RDMA 时使用 RDMA
    Eng-->>Net: 返回数据
    Net-->>Lib: 返回结果
    Lib-->>App: 返回数据
    Note over Lib,Eng: 文件数据与目录元数据分布到所有 engine
```

---

## 五、数据保护与自愈(Data Protection with Self Healing)

### 5.1 支持的保护方案

- DAOS 支持多种数据保护方案。DAOS 对象可以启用**纠删码**、**多副本**，或者**不做数据保护**。
- 原文说，几乎任何 **Reed-Solomon 纠删码**都受支持，不过经过验证的配置为:**2+1、2+2、4+1、4+2、8+1、8+2、16+1、16+2**。
- 同样地，一个对象可以做 **N 路副本**。

### 5.2 保护方案的选择方式

- 这种灵活性并不以牺牲简单性为代价。
- 用户既可以为每个文件、目录或对象单独微调数据保护方案，也可以在**数据集层面**通过 **redundancy factor(冗余因子)** 参数设置。
- 设置数据集层面的冗余因子后，DAOS 会根据该数据集内所存对象的类型，**自动选择最合适的冗余方案**。

### 5.3 不进行客户端读-改-写

原文说明:

- DAOS **不在客户端执行任何读-改-写(read-modify-write)操作**，以避免**伪共享(false sharing)**问题，以及并发客户端访问同一对象时产生的无谓争用(spurious contention)。
- 使用纠删码时，**整条带写(full-stripe write)** 由客户端完成编码。
- 对纠删码对象的**小 I/O**，会先在 engine 上以**副本**形式存放，之后再在**后台**转换为纠删码。
- 原文提到，其下方有一张图总结了开启纠删码对性能的影响(该图未包含在本文中)。

### 5.4 监控、排除与自愈

- DAOS engine 之间通过 **SWIM 算法**持续互相监控。
- 当某个 engine 失去响应时，它会被**移出系统**，并触发**自愈**，在存活的 engine 上恢复冗余。
- 对象被**打散(declustered)** 到所有 engine 上，因此重建可以调动**所有存活的 engine**，速度非常快。

### 5.5 重新加入与增量重建

- 修复完成后，被移出的 engine 可以**重新加入系统**。
- 如果该 engine 所挂载的存储介质没有损坏(例如没有更换 SSD)，DAOS 只会**增量重建**它被排除期间受影响对象上发生的变化。
- 因此，临时排除(例如短暂网络中断)在重新加入时可以得到平滑处理，不需要通过网络传输大量数据。

### 5.6 云环境中的延迟重建

- 在云环境中，在存活的 engine 上恢复冗余不一定是最佳做法，因为通常很快就能启动新的存储实例。
- 因此，DAOS 支持 **delayed rebuild(延迟重建)**:engine 被排除后，系统会等待新实例加入系统，再触发重建。

```mermaid
sequenceDiagram
    autonumber
    participant E as 存活的 engines
    participant F as 无响应的 engine
    participant H as 自愈流程
    participant A as 被移出的 engine / 新存储实例
    Note over E,F: engine 之间通过 SWIM 算法持续互相监控
    E->>F: 持续监控
    F--xE: 失去响应
    E->>E: 将该 engine 移出系统
    E->>H: 触发自愈，在存活 engines 上恢复冗余
    H->>H: 对象打散在所有 engine 上，所有存活 engine 参与重建
    alt 修复后重新加入，且存储介质未损坏
        A->>E: 被移出的 engine 重新加入系统
        E->>H: 仅增量重建被排除期间受影响对象的变化
    else 云环境：延迟重建
        A->>E: 等待新的存储实例加入系统
        E->>H: 新实例加入后触发重建
    end
```

---

## 六、丰富的软件生态(Rich Software Ecosystem)

- DAOS 在 `libdaos` 之上拥有丰富的开源客户端生态。
- **`libdfs`** 是在 `libdaos` 之上实现 POSIX 命名空间(即文件和目录)的库。
- 原文特别指出一个细节:engine 上**不执行任何 POSIX 专用代码**，engine 只处理键值数组存储操作。
- 关于客户端生态的更多信息，原文指向 [DAOS 用户指南](https://docs.daos.io/latest/user/workflow)。

---

## 七、原文与参考链接

- 原文:DAOS Overview —— <https://daos.io/daos-overview#unmatched_performance>
- DAOS 用户指南工作流:<https://docs.daos.io/latest/user/workflow>
- IO500:<https://io500.org/>
- libfabric:<https://ofiwg.github.io/libfabric/>
- UCX:<https://openucx.org/>
