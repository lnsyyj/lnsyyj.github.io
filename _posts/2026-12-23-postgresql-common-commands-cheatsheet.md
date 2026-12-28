---
layout: post
title: PostgreSQL 常用命令速查：连接、建库建表、增删改查与日常运维
description: 写给零基础用户的 PostgreSQL 常用命令清单，覆盖 psql 连接与元命令、建库建表、增删改查、过滤排序分页、聚合分组、事务与索引、shell 直接查询、免密配置、分页器、备份恢复和权限排障，配架构图、时序图和一段可直接运行的完整 SQL 脚本。
date: 2026-12-23 00:00:00 +0800
categories: [技术, 数据库]
tags: [PostgreSQL, psql, SQL, 数据库, 增删改查, 命令行, 备份恢复]
---

一句话:**用 PostgreSQL 只要分清两条路:反斜杠 `\` 开头的是 psql 自己的"快捷命令"(以回车结束)，其余是发给数据库的 SQL(以分号 `;` 结尾)。**

把 PostgreSQL 想成一家餐厅:psql 是你手里的点餐机，postmaster 是门口接待，每条连接会被分配一个专属服务员(后端进程)，真正去后厨(数据文件)拿菜的是它。先看整体结构:

```mermaid
flowchart TB
    subgraph CLIENT["客户端：psql 或应用程序"]
        PSQL["psql 命令行<br/>反斜杠开头是元命令"]
        APP["应用<br/>JDBC / psycopg 等驱动"]
    end

    subgraph SERVER["PostgreSQL 服务端（默认端口 5432）"]
        PM["postmaster 监听进程<br/>接受连接，为每个连接 fork 一个后端进程"]
        B1["后端进程 backend<br/>执行 SQL、返回结果"]
        B2["后端进程 backend<br/>每条连接独立"]
        BUF["共享缓冲区 shared buffers<br/>缓存表和索引数据页"]
        WAL["WAL 预写日志<br/>修改前先顺序写日志"]
        DATA[("数据文件<br/>$PGDATA/base 等")]
        PM --> B1
        PM --> B2
        B1 --> BUF
        B2 --> BUF
        B1 --> WAL
        BUF --> DATA
        WAL -. "崩溃恢复时重放" .-> DATA
    end

    PSQL -->|"TCP 5432 或本机 Unix socket"| PM
    APP -->|"TCP 5432"| PM
```

一次"连上数据库并查一条 SQL"的过程:

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant P as psql 客户端
    participant M as postmaster
    participant B as 后端进程
    participant D as 缓冲区 / 数据文件
    U->>P: psql -h 127.0.0.1 -U appuser -d mydb
    P->>M: 连接 5432 端口
    M->>B: fork 后端进程，把连接交给它
    P->>B: 发起认证（服务端按 pg_hba.conf 要求校验密码等方式）
    B-->>P: 认证通过
    P-->>U: 出现提示符 mydb=>
    U->>P: SELECT * FROM users LIMIT 10;
    P->>B: 发送 SQL（以分号结束）
    B->>D: 读取 users 表（优先命中 shared buffers）
    D-->>B: 返回数据页
    B-->>P: 返回结果集
    P-->>U: 以表格形式打印
    U->>P: \q 退出
    P->>B: 断开连接
    B-->>M: 后端进程退出
```

---

## 一、连接数据库

psql 的连接参数很好记:

```text
psql -h 主机 -p 端口 -U 用户名 -d 数据库名
```

- `-h` 是 host(主机):Linux / macOS 下不写默认走本机 Unix socket，Windows 下默认连 localhost；写 `-h 127.0.0.1` 或 `-h localhost` 则走 TCP。
- `-p` 是 port(端口)，默认 `5432`。
- `-U` 是 user(用户名)，注意是**大写 U**。
- `-d` 是 database(数据库名)，注意是**小写 d**。
- `-W` 强制先输入密码再连接；不写时由服务端决定是否要密码。

```bash
# 本机用 postgres 用户连接 postgres 库（最常见的首次登录方式）
psql -U postgres -d postgres

# 连接指定主机和端口上的 mydb 库，用户是 appuser（回车后会提示输入密码）
psql -h 127.0.0.1 -p 5432 -U appuser -d mydb

# 一段式连接串：postgresql://用户名@主机:端口/数据库名?参数
psql "postgresql://appuser@127.0.0.1:5432/mydb?sslmode=require"

# 查看 psql 帮助与版本
psql --help
psql --version
```

连上之后，提示符长这样:`mydb=>` 表示普通用户，`mydb=#` 表示超级用户，`mydb->` 表示上一条 SQL 还没写分号、正在等你继续输入。

### 1.1 在 shell 里直接执行 SQL

不想进入交互界面时，用 `-c` 把 SQL 作为参数传给 psql；适合写脚本、放进管道或临时排障:

```bash
# 执行一条查询：SQL 放在双引号里，SQL 内部的字符串用单引号
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "SELECT * FROM users LIMIT 10;"

# -At 去掉表头和边框，只输出数据，方便交给 awk、grep 等命令继续处理
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -At -c "SELECT count(*) FROM users;"

# 同一次会话执行多条 SQL：写多个 -c；ON_ERROR_STOP=1 表示遇到错误立即停止
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -v ON_ERROR_STOP=1 -c "SELECT 1;" -c "SELECT current_database();"

# 执行本地 SQL 文件；脚本里要加 ON_ERROR_STOP=1，出错时返回非零退出码
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -v ON_ERROR_STOP=1 -f pg_basics.sql

# 反斜杠元命令也能通过 -c 执行，整条命令要写在同一行
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "\dt"

# 数据库在 Docker 容器里时，用 docker exec 进容器执行 psql
docker exec -it pg psql -U postgres -d mydb -c "SELECT * FROM users LIMIT 10;"
```

注意两点:

- SQL 外层是双引号时，shell 会展开里面的 `$`、反引号等符号；SQL 里有这些字符时，改用单引号包整条 SQL，或者把 SQL 写进 `.sql` 文件用 `-f` 执行。
- `-c` 里的 SQL 整条写在一行，SQL 本身不需要换行也能执行。

### 1.2 自动输入密码

`psql` 没有“在参数里直接写密码”的选项(`-W` 只是强制弹出密码提示)，也不建议把密码拼进命令历史。常用三种免交互方式:

**方式一：`~/.pgpass` 密码文件(长期推荐)**

```bash
# 每行格式为 主机:端口:数据库:用户名:密码；例如 127.0.0.1:5432:mydb:postgres:your_password
printf '127.0.0.1:5432:mydb:postgres:your_password\n' >> ~/.pgpass

# Linux / macOS 必须收紧权限到 600，否则 libpq 会忽略这个文件
chmod 600 ~/.pgpass
```

密码里如果有 `:` 或 `\`，要写成 `\:` 和 `\\`；主机、库名、用户名可以用 `*` 通配。配置好后，直接执行原来的 `psql` 命令就不会再提示输入密码。

- Windows 默认读取 `%APPDATA%\postgresql\pgpass.conf`；在 Git Bash 里使用 `~/.pgpass` 时，要额外指定 `PGPASSFILE="$HOME/.pgpass"`。
- 容器不会读取宿主机的 `~/.pgpass`，容器内要单独配置，或用下面的环境变量传进去。

**方式二：`PGPASSWORD` 环境变量(临时一次)**

```bash
# 只对当前这条 psql 命令生效；缺点：密码会留在命令历史里
PGPASSWORD='your_password' psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "SELECT 1;"

# 在 Docker 里把 Shell 的 PGPASSWORD 传进容器
docker exec -e PGPASSWORD="$PGPASSWORD" -it pg psql -U postgres -d mydb -c "SELECT 1;"
```

**方式三：`read -s` 先读入密码，再执行(不落盘)**

```bash
# read -s 从终端读密码且不回显；&& 表示读成功后才继续执行 psql
read -s -p "PostgreSQL 密码: " PGPASSWORD && echo && PGPASSWORD="$PGPASSWORD" psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "SELECT 1;"
```

### 1.3 `sslmode` 应该写在哪里

下面这种写法是**错的**:

```bash
# 错误示例：sslmode=require 会被当成数据库名参数，SSL 模式并没有生效
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -v ON_ERROR_STOP=1 "sslmode=require" -c "SELECT 1;"
```

`-v` 是给 psql 设置内部变量，不负责传递连接参数；正确地指定 SSL 模式有两种方式:

```bash
# 方式一：用 PGSSLMODE 环境变量；require 表示必须加密，但不校验服务端证书
PGSSLMODE=require psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "SELECT 1;"

# 方式二：用 key=value 连接串，把主机、端口、用户、库名、sslmode 一起写进去
psql "host=127.0.0.1 port=5432 user=postgres dbname=mydb sslmode=require" -v ON_ERROR_STOP=1 -c "SELECT 1;"
```

如果需要同时校验服务端证书和主机名，应使用 `sslmode=verify-full`，并配置根证书；`require` 只保证链路被加密。

### 1.4 长结果分页：按 `q` 退出分页

查询结果很长时，可以把它交给 `less` 这类分页器；分页器里按 `q` 退出后会恢复进入前的屏幕，看起来结果就“消失”了。`psql -c` 这种 shell 一次性执行默认不经过分页器，所以要自己接管道:

```bash
# 把查询结果交给 less：-R 保留颜色，-S 长行横向滚动不折行，按 q 退出
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "SELECT * FROM users LIMIT 1000;" | less -RS

# 如果希望退出分页后内容仍留在屏幕上，再加上 -X
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb -c "SELECT * FROM users LIMIT 1000;" | less -RSX
```

交互式 `psql` 也可以自动分页。默认只在输出超过一屏时才分页；设置 `pager always` 后，结果再短也会先进分页器:

```bash
# 让 psql 使用 less 作为分页器：写入 ~/.bashrc 或 ~/.zshrc 后重开终端
echo "export PSQL_PAGER='less -RS'" >> ~/.bashrc

# 写入 ~/.psqlrc，让交互式 psql 始终分页；改成 \pset pager on 则只在超出一屏时分页
echo '\pset pager always' >> ~/.psqlrc
```

注意:交互式 `psql` 里按 `q` 只是往 SQL 输入区打了个字母，并不是分页器；只有在分页器里按 `q` 才会退出分页。想退出 `psql` 本身要用 `\q`。Windows 下 psql 的配置文件在 `%APPDATA%\postgresql\psqlrc.conf`，使用 Git Bash 时需确保已安装 `less`。

---

## 二、psql 常用元命令（反斜杠开头）

这些命令是 psql 客户端自己处理的，**不需要分号**，输入完直接回车:

| 命令 | 作用 |
| --- | --- |
| `\l` | 列出所有数据库（`\l+` 附带大小等信息） |
| `\c mydb` | 切换到 `mydb` 数据库 |
| `\conninfo` | 查看当前连接的主机、端口、用户、数据库 |
| `\dt` | 列出当前 schema 下的表（`\dt+` 附带大小） |
| `\d users` | 查看 `users` 表的结构、索引、约束（`\d+ users` 更详细） |
| `\dn` | 列出 schema |
| `\du` | 列出用户/角色及其权限 |
| `\df` | 列出函数 |
| `\x` | 开关竖排显示，列很多时更好读 |
| `\timing` | 开关每条 SQL 的耗时统计 |
| `\i file.sql` | 执行本地 SQL 文件 |
| `\r` | 清空当前还没发出去的多行 SQL |
| `\e` | 用编辑器编写当前 SQL |
| `\?` | 查看所有元命令帮助 |
| `\q` | 退出 psql |

---

## 三、完整 SQL 脚本：建表、增删改查、聚合、事务、索引

下面这段脚本**可以整段复制保存为 `pg_basics.sql`，然后执行 `psql -U postgres -d mydb -f pg_basics.sql`**。它会先删掉旧的演示表再重建，所以**只在自己的测试库里跑**。

```sql
-- ============================================================
-- PostgreSQL 常用命令演示脚本（仅用于测试库）
-- 执行方式：psql -U postgres -d mydb -f pg_basics.sql
-- ============================================================

-- 先删有外键依赖的 orders，再删 users；CASCADE 会连带删除依赖对象
DROP TABLE IF EXISTS orders CASCADE;
DROP TABLE IF EXISTS users CASCADE;

-- 创建用户表：BIGSERIAL 自增主键，NOT NULL 非空，UNIQUE 唯一，CHECK 限制取值范围
CREATE TABLE users (
    id         BIGSERIAL PRIMARY KEY,             -- 自增主键，插入时不用手动给值
    name       TEXT NOT NULL,                     -- 姓名，不能为 NULL
    email      TEXT NOT NULL UNIQUE,              -- 邮箱，非空且全表唯一
    age        INTEGER CHECK (age >= 0),          -- 年龄，可以为 NULL，填了就不能小于 0
    city       TEXT,                              -- 城市，可以为 NULL
    created_at TIMESTAMPTZ NOT NULL DEFAULT now() -- 带时区的创建时间，默认取当前时间
);

-- 创建订单表：user_id 是指向 users.id 的外键
CREATE TABLE orders (
    id         BIGSERIAL PRIMARY KEY,             -- 订单自增主键
    user_id    BIGINT NOT NULL                    -- 下单用户 id，不能为空
               REFERENCES users(id)               -- 外键，必须是 users 表里存在的 id
               ON DELETE CASCADE,                 -- 用户被删除时，该用户的订单一起删除
    amount     NUMERIC(10,2) NOT NULL             -- 订单金额，精确到两位小数
               CHECK (amount > 0),                -- 金额必须大于 0
    created_at TIMESTAMPTZ NOT NULL DEFAULT now() -- 下单时间，默认当前时间
);

-- 插入 3 个用户；ON CONFLICT (email) DO NOTHING 表示邮箱冲突时跳过该行而不是报错
INSERT INTO users (name, email, age, city) VALUES
    ('张三', 'zhangsan@example.com', 28, '北京'), -- 第 1 个用户
    ('李四', 'lisi@example.com',     35, '上海'), -- 第 2 个用户
    ('王五', 'wangwu@example.com',   22, '北京')  -- 第 3 个用户，没有订单
ON CONFLICT (email) DO NOTHING;                   -- 冲突处理子句，必须放在 VALUES 之后

-- 给张三插入一条订单：用子查询按邮箱查出 user_id
INSERT INTO orders (user_id, amount)
SELECT id, 99.50 FROM users WHERE email = 'zhangsan@example.com';

-- 给李四插入一条订单
INSERT INTO orders (user_id, amount)
SELECT id, 120.00 FROM users WHERE email = 'lisi@example.com';

-- 查询全部用户，按 id 从小到大排序
SELECT id, name, email, age, city
FROM users
ORDER BY id;

-- 条件过滤 + 排序 + 分页：WHERE 过滤行，ORDER BY 排序，LIMIT/OFFSET 取一段
SELECT name, age, city
FROM users
WHERE age >= 25 AND city = '北京'  -- 年龄不小于 25，且城市是北京
ORDER BY age DESC                  -- 按年龄从大到小排
LIMIT 10 OFFSET 0;                 -- 取最多 10 行，跳过前 0 行（翻页时改 OFFSET）

-- 模糊查询：ILIKE 不区分大小写，% 匹配任意多个字符（包括 0 个），_ 匹配一个字符
SELECT name, email
FROM users
WHERE email ILIKE '%@example.com';

-- 更新：把张三的年龄加 1；RETURNING 会返回更新后的那一行
UPDATE users
SET age = age + 1
WHERE email = 'zhangsan@example.com'
RETURNING id, name, age;

-- 聚合查询：COUNT 计数、AVG 平均、MIN/MAX 最值
SELECT COUNT(*)              AS user_count, -- 总行数
       ROUND(AVG(age), 1)    AS avg_age,    -- 平均年龄，保留 1 位小数
       MIN(age)              AS min_age,    -- 最小年龄
       MAX(age)              AS max_age     -- 最大年龄
FROM users;

-- 分组聚合：按城市统计人数和平均年龄；HAVING 过滤分组后的结果
SELECT city,
       COUNT(*)            AS user_count, -- 该城市用户数
       ROUND(AVG(age), 1)  AS avg_age     -- 该城市平均年龄
FROM users
WHERE city IS NOT NULL                    -- 先排除没填城市的用户
GROUP BY city                             -- 每个城市算一组
HAVING COUNT(*) >= 2                      -- 只保留人数不少于 2 的城市
ORDER BY user_count DESC;                 -- 人数多的排前面

-- 左连接：每个用户及其订单数、订单总额；没有订单的用户也会显示，订单数为 0
SELECT u.name,
       u.city,
       COUNT(o.id)                 AS order_count,  -- 只统计匹配到的订单行数
       COALESCE(SUM(o.amount), 0)  AS total_amount  -- SUM 在无订单时是 NULL，用 COALESCE 变成 0
FROM users u
LEFT JOIN orders o ON o.user_id = u.id  -- 左表 users 的行全部保留
GROUP BY u.id, u.name, u.city           -- 按用户分组
ORDER BY total_amount DESC;             -- 消费总额高的排前面

-- 删除：删除王五；RETURNING 返回被删掉的那一行，方便确认删对了
DELETE FROM users
WHERE email = 'wangwu@example.com'
RETURNING id, name, email;

-- 建索引：给 users.city 建 B-tree 索引，加速按城市过滤、分组和排序
CREATE INDEX IF NOT EXISTS idx_users_city ON users (city);

-- 查看执行计划：EXPLAIN ANALYZE 会真正执行 SQL，并显示估计行数、实际耗时
EXPLAIN ANALYZE
SELECT * FROM users WHERE city = '北京';

-- 事务：BEGIN 开启，COMMIT 提交，ROLLBACK 回滚；这里演示回滚
BEGIN; -- 开启事务

-- 李四年龄加 1
UPDATE users
SET age = age + 1
WHERE email = 'lisi@example.com';

-- 李四的订单金额加 10
UPDATE orders
SET amount = amount + 10
WHERE user_id = (SELECT id FROM users WHERE email = 'lisi@example.com');

-- 事务内可以先查到修改后的结果
SELECT u.name, u.age, o.amount
FROM users u
JOIN orders o ON o.user_id = u.id
WHERE u.email = 'lisi@example.com';

ROLLBACK; -- 回滚，上面两条 UPDATE 都不生效；把 ROLLBACK 换成 COMMIT 才会真正提交
```

跑完之后可以用元命令确认结果:

- `\dt` 能看到 `users`、`orders` 两张表；
- `\d users` 能看到主键、`email` 唯一约束、`idx_users_city` 索引；
- `\d orders` 能看到指向 `users(id)` 的外键。

---

## 四、常用查询写法速查

| 想做什么 | 写法 | 说明 |
| --- | --- | --- |
| 去掉重复行 | `SELECT DISTINCT city FROM users;` | `DISTINCT` 作用于后面所有列的组合 |
| 区间判断 | `WHERE age BETWEEN 18 AND 30` | 包含 18 和 30 两端 |
| 多选一 | `WHERE city IN ('北京', '上海')` | 等价于多个 `OR` |
| 模糊匹配 | `WHERE name LIKE '张%'` / `ILIKE '%abc%'` | `%` 任意多字符，`_` 单个字符；`ILIKE` 忽略大小写 |
| 判断空值 | `WHERE city IS NULL` / `IS NOT NULL` | 不能写 `= NULL`，那样永远查不到 |
| 空值兜底 | `COALESCE(city, '未填写')` | 第一个非 NULL 的值 |
| 条件表达式 | `SELECT CASE WHEN age >= 18 THEN '成年' ELSE '未成年' END FROM users;` | 类似编程语言里的 if/else |
| 取前 N 行 | `ORDER BY created_at DESC LIMIT 10` | 排序后再取，顺序才确定 |
| 分页 | `ORDER BY id LIMIT 10 OFFSET 20` | 跳过前 20 行取 10 行；页码越大越慢 |
| 查看当前连接 | `SELECT current_database(), current_user;` | 确认自己在哪个库、哪个用户 |
| 查看版本 | `SELECT version();` | 排障时顺手确认版本 |

翻页还有一个更稳的写法(深分页时更快):

```sql
-- 先按 id 排序取前 10 行，记住最大的 id；下一页用 id > 上一页最大 id 继续取
SELECT id, name, email
FROM users
WHERE id > 20        -- 上一次返回的最大 id
ORDER BY id
LIMIT 10;
```

---

## 五、备份、恢复与 CSV 导入导出

### 5.1 逻辑备份与恢复

`pg_dump`、`pg_restore`、`createdb`、`pg_dumpall` 都是**系统命令**，在普通终端里运行，不要在 psql 里输入:

```bash
# 把 mydb 备份成自定义格式（压缩过、可选择性恢复），输出文件 mydb.dump
pg_dump -h 127.0.0.1 -p 5432 -U postgres -d mydb -Fc -f mydb.dump

# 新建一个空库 mydb_new，用来做恢复验证
createdb -h 127.0.0.1 -p 5432 -U postgres mydb_new

# 把 mydb.dump 恢复到 mydb_new（-d 指定目标库）
pg_restore -h 127.0.0.1 -p 5432 -U postgres -d mydb_new mydb.dump

# 也可以备份成纯文本 SQL 文件，方便查看和手工修改
pg_dump -h 127.0.0.1 -p 5432 -U postgres -d mydb -f mydb.sql

# 把纯文本 SQL 文件恢复到 mydb_new
psql -h 127.0.0.1 -p 5432 -U postgres -d mydb_new -f mydb.sql

# 备份整个实例（所有数据库 + 角色等全局对象），需要足够权限
pg_dumpall -h 127.0.0.1 -p 5432 -U postgres -f all.sql
```

### 5.2 在 psql 里用 `\copy` 导入导出 CSV

`\copy` 是 psql 的元命令，读写的是**运行 psql 这台机器**上的文件，不受服务端目录权限限制；和 SQL 的 `COPY` 不同，`\copy` 不需要数据库超级权限。

```sql
-- 建一张临时表（TEMP 表只在当前 psql 会话中存在）
CREATE TEMP TABLE csv_demo (
    id   INTEGER, -- 编号
    name TEXT     -- 姓名
);
-- 插入两行演示数据
INSERT INTO csv_demo (id, name) VALUES (1, '张三'), (2, '李四');
-- 导出查询结果到 psql 客户端当前目录下的 csv_demo.csv（CSV 格式且带表头）
\copy (SELECT id, name FROM csv_demo ORDER BY id) TO 'csv_demo.csv' WITH (FORMAT csv, HEADER true)
-- 清空临时表的数据，准备验证导入
TRUNCATE csv_demo;
-- 从 csv_demo.csv 导入到 csv_demo 表，列顺序要和文件表头对应
\copy csv_demo (id, name) FROM 'csv_demo.csv' WITH (FORMAT csv, HEADER true)
-- 查询确认导入结果
SELECT * FROM csv_demo ORDER BY id;
```

---

## 六、用户权限与日常排障查询

### 6.1 创建用户并授权

把 `mydb` 换成你的库名，并先连到目标库再执行:`psql -U postgres -d mydb`。其中 `GRANT CONNECT ON DATABASE` 是数据库级权限，其余 schema、表、序列的授权都作用于当前连接的数据库:

```sql
-- 创建一个可以登录的角色，密码请换成自己的强密码
CREATE ROLE appuser LOGIN PASSWORD 'replace_with_a_strong_password'; -- 创建用户

-- 允许 appuser 连接 mydb 数据库
GRANT CONNECT ON DATABASE mydb TO appuser; -- 数据库级连接权限

-- 允许使用 public schema（PostgreSQL 15+ 默认收回了 public 的 CREATE 权限，需要显式授权）
GRANT USAGE ON SCHEMA public TO appuser; -- schema 级使用权限

-- 允许对 public schema 下现有的表做增删改查
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO appuser; -- 现有表授权

-- BIGSERIAL 插入新行时会用到序列，序列也要授权
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO appuser; -- 自增序列授权

-- 以后再新建的表，自动把同样的表权限授予 appuser（由执行这条命令的创建者所建对象生效）
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO appuser; -- 未来表权限

-- 以后再新建的序列，也自动授予使用权限
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO appuser; -- 未来序列权限
```

> 常见误会:`GRANT ALL ON DATABASE mydb TO appuser` 只给了数据库级权限（CONNECT、CREATE、TEMPORARY 等），**不代表能读写里面的表**；表权限还要单独用 `GRANT ... ON ... TABLES` 授予。

### 6.2 查看连接、取消慢查询、检查大小

```sql
-- 当前所在的数据库、当前用户和版本信息
SELECT current_database() AS db, current_user AS who, version(); -- 确认身份和环境

-- 查看当前数据库里的连接：pid、用户、来源 IP、状态、开始时间、正在执行的 SQL
SELECT pid, usename, client_addr, state, query_start, query -- 挑出排查需要的列
FROM pg_stat_activity                                       -- 系统视图：每个连接一行
WHERE datname = current_database()                          -- 只看当前数据库
ORDER BY query_start;                                       -- 最早开始的排前面

-- 取消某条正在执行的 SQL（把 12345 换成上一步查到的 pid）
SELECT pg_cancel_backend(12345); -- 请求该后端进程取消当前语句

-- 强制断开某个连接（同样换成查到的 pid）
SELECT pg_terminate_backend(12345); -- 结束该后端进程

-- 查看当前数据库占用大小
SELECT pg_size_pretty(pg_database_size(current_database())); -- 人类可读的大小

-- 查看某张表的总占用（表 + 索引 + TOAST）
SELECT pg_size_pretty(pg_total_relation_size('users')); -- 需要把 users 换成实际表名
```

---

## 七、新手最容易踩的坑

- **忘了写分号**:SQL 不会执行，提示符会从 `mydb=>` 变成 `mydb->`；补一个 `;` 回车即可，不想执行了就输入 `\r` 清空。
- **把元命令和 SQL 搞混**:`\dt` 不加分号，`SELECT ...;` 必须加分号。
- **单引号和双引号**:字符串用单引号 `'张三'`，字符串里的单引号写成两个 `'O''Brien'`；双引号用于区分大小写的标识符，如 `"User"`，普通表名不需要加。
- **用 `= NULL` 判断空值**:`WHERE city = NULL` 永远查不到任何行，必须写 `IS NULL` / `IS NOT NULL`;计算时用 `COALESCE` 兜底。
- **`UPDATE` / `DELETE` 忘了 `WHERE`**:会作用到整张表。执行前先用同样的 `WHERE` 跑一遍 `SELECT`，或者放进 `BEGIN; ...; ROLLBACK;` 里先验证。
- **`DELETE` 和 `TRUNCATE` 混用**:`DELETE` 可以带 `WHERE` 逐行删除，适合删部分数据；`TRUNCATE` 直接清空整表，速度快但会锁住整张表，常用于清空测试数据。
- **深分页用大 `OFFSET`**:`LIMIT 10 OFFSET 1000000` 要扫描并丢掉前面很多行，翻页尽量用"记住上一页最大 id、`WHERE id > 上次最大 id`"的游标方式。
- **把数据拼进 SQL 字符串**:应用代码里用参数化查询(`$1`、`$2` 占位符)，不要自己拼字符串，避免 SQL 注入；改结构或删数据前先做备份。

---

## 八、总结

记住这张"最小命令地图"就够应付 90% 的日常操作:

| 场景 | 关键命令 |
| --- | --- |
| 连接数据库 | `psql -h 主机 -p 端口 -U 用户 -d 库名` |
| shell 里查一次 | `psql ... -c "SQL"` 或 `-f 文件.sql` |
| 自动输入密码 | `~/.pgpass`、`PGPASSWORD`、`read -s` |
| 长结果分页 | 管道接 `less -RS`，或 `\pset pager always` |
| 看库、看表、看结构 | `\l`、`\dt`、`\d 表名`、`\du` |
| 建库、建表、删表 | `CREATE DATABASE`、`CREATE TABLE`、`DROP TABLE ... CASCADE` |
| 增、删、改、查 | `INSERT`、`DELETE`、`UPDATE`、`SELECT` |
| 过滤、排序、分页、聚合 | `WHERE`、`ORDER BY`、`LIMIT/OFFSET`、`GROUP BY ... HAVING` |
| 事务 | `BEGIN; ... COMMIT;` 或 `ROLLBACK;` |
| 看计划、建索引 | `EXPLAIN ANALYZE`、`CREATE INDEX` |
| 备份恢复 | `pg_dump`、`pg_restore`、`psql -f`、`\copy` |
| 排障 | `pg_stat_activity`、`pg_cancel_backend()`、`pg_terminate_backend()` |

需要先在本机或 CentOS Stream 9 上把 PostgreSQL 装起来，可以看这篇[《CentOS Stream 9 安装 PostgreSQL 17》](/posts/centos-stream-9-postgresql-17-install/)。装好后，把第三节那段脚本跑一遍，连接、建表、增删改查、聚合、事务、索引就都动手验证过了。
