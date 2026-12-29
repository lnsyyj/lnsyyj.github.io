import argparse  # 读取命令行参数
import csv  # 输出可用表格软件打开的结果
import json  # 处理接口数据
import math  # 计算向量长度
import subprocess  # 按需调用 Ollama 下载模型
import sys  # 输出诊断信息
import urllib.request  # 调用本地嵌入接口

MODELS = [  # 覆盖目录中可用于文本嵌入的代表尺寸
    "embeddinggemma-biomed:740m",  # 医学模型的文本输入
    "embeddinggemma-2:270m",  # 纯文本轻量版
    "embeddinggemma-2:440m",  # 带视觉组件的版本
    "embeddinggemma-2:570m",  # 带音频组件的版本
    "embeddinggemma-2:740m",  # 完整模态版本
    "nomic-embed-text:v1.5",  # 旧版轻量文本模型
    "qwen3-embedding:0.6b",  # Qwen 轻量版
    "qwen3-embedding:4b",  # Qwen 中等尺寸
    "qwen3-embedding:8b",  # Qwen 大尺寸
    "mxbai-embed-large:335m",  # 英文检索模型
    "bge-m3:567m",  # 多语言模型
    "embeddinggemma:300m",  # Google 文本模型
    "nomic-embed-text-v2-moe",  # 多语言混合专家模型
    "all-minilm:22m",  # MiniLM 小尺寸
    "all-minilm:33m",  # MiniLM 大尺寸
    "snowflake-arctic-embed:22m",  # Arctic 22M
    "snowflake-arctic-embed:33m",  # Arctic 33M
    "snowflake-arctic-embed:110m",  # Arctic 110M
    "snowflake-arctic-embed:137m",  # Arctic 137M
    "snowflake-arctic-embed:335m",  # Arctic 335M
    "paraphrase-multilingual:278m",  # 多语言改写模型
    "snowflake-arctic-embed2:568m",  # Arctic 第二代
    "granite-embedding:30m",  # 英文小模型
    "granite-embedding:278m",  # 多语言模型
    "bge-large:335m",  # 默认英文版本
]  # 结束模型列表

PAIRS = [  # 人工示例标签从 0 到 4，越大越接近
    ("你好", "您好", 4),  # 礼貌程度不同的问候
    ("你好", "早上好", 3),  # 带时间信息的问候
    ("你好", "今天下雨了", 0),  # 不相关句子
    ("你好", "你吃饭了吗", 1),  # 可能用于寒暄
    ("订单已付款", "订单已经支付", 4),  # 支付状态同义
    ("订单已付款", "订单未付款", 0),  # 否定改变状态
    ("退款什么时候到账", "退款多久能收到", 4),  # 同一退款问题
    ("退款什么时候到账", "如何修改收货地址", 0),  # 不同问题
    ("明天上午开会", "会议安排在明天上午", 4),  # 同一时间和事件
    ("明天上午开会", "明天下午开会", 2),  # 时间不同
    ("请关闭空调", "麻烦把空调关掉", 4),  # 同一请求
    ("请关闭空调", "请打开空调", 1),  # 动作相反
]  # 结束句对列表


def ranks(values):  # 将数值转换为名次并处理并列
    order = sorted(range(len(values)), key=values.__getitem__)  # 按值从小到大排序
    result = [0.0] * len(values)  # 为每个原始位置准备名次
    start = 0  # 指向当前并列组的起点
    while start < len(order):  # 遍历所有名次
        end = start + 1  # 从下一位置寻找并列项
        while end < len(order) and values[order[end]] == values[order[start]]:  # 查找相同数值
            end += 1  # 扩大并列组
        rank = (start + 1 + end) / 2  # 使用并列名次的平均值
        for index in order[start:end]:  # 遍历并列组
            result[index] = rank  # 写回原始位置
        start = end  # 移到下一组
    return result  # 返回名次数组


def correlation(a, b):  # 计算两个名次数组的相关系数
    mean_a, mean_b = sum(a) / len(a), sum(b) / len(b)  # 计算平均名次
    numerator = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b))  # 计算协同变化
    denominator = math.sqrt(sum((x - mean_a) ** 2 for x in a) * sum((y - mean_b) ** 2 for y in b))  # 计算归一化系数
    return numerator / denominator if denominator else None  # 常量序列没有相关系数


def cosine(a, b):  # 计算两个向量的余弦相似度
    if len(a) != len(b):  # 确认向量维度相同
        raise ValueError("dimension mismatch")  # 拒绝不匹配的向量
    length = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))  # 计算长度乘积
    if not length:  # 检查是否有零向量
        raise ValueError("zero vector")  # 零向量不能计算余弦
    return sum(x * y for x, y in zip(a, b)) / length  # 返回相似度


def evaluate(model, url):  # 对单个模型运行同一组中文句对
    texts = list(dict.fromkeys(text for a, b, _ in PAIRS for text in (a, b)))  # 去重并保留文本顺序
    payload = json.dumps({"model": model, "input": texts, "truncate": False, "keep_alive": 0}, ensure_ascii=False).encode("utf-8")  # 构造批量请求并在结束后释放模型
    request = urllib.request.Request(url + "/api/embed", data=payload, headers={"Content-Type": "application/json"})  # 创建接口请求
    with urllib.request.urlopen(request, timeout=600) as response:  # 等待模型加载与计算
        vectors = json.load(response)["embeddings"]  # 读取每条文本的向量
    if len(vectors) != len(texts):  # 确认返回数量正确
        raise ValueError("embedding count mismatch")  # 避免错配文本
    lookup = dict(zip(texts, vectors))  # 建立文本到向量的映射
    scores = [cosine(lookup[a], lookup[b]) for a, b, _ in PAIRS]  # 计算各句对分数
    labels = [label for _, _, label in PAIRS]  # 提取人工标签
    rho = correlation(ranks(scores), ranks(labels))  # 计算 Spearman 排名相关系数
    return len(vectors[0]), rho, scores[0]  # 返回维度、相关系数和问候语分数


def main():  # 解析参数并逐个评测模型
    parser = argparse.ArgumentParser()  # 创建参数解析器
    parser.add_argument("--url", default="http://127.0.0.1:11434")  # 设置 Ollama 地址
    parser.add_argument("--models", nargs="+", default=MODELS)  # 允许只选择部分模型
    parser.add_argument("--pull", action="store_true")  # 显式启用下载
    args = parser.parse_args()  # 读取命令行参数
    writer = csv.writer(sys.stdout)  # 将结果写到标准输出
    writer.writerow(["model", "status", "dimension", "spearman", "hello_ninhao", "detail"])  # 输出表头
    for model in args.models:  # 逐个加载模型以减少显存竞争
        try:  # 单个模型失败时继续评测其余模型
            if args.pull:  # 仅在用户指定时下载
                subprocess.run(["ollama", "pull", model], check=True, stdout=sys.stderr)  # 下载指定模型
            dim, rho, hello = evaluate(model, args.url.rstrip("/"))  # 运行中文句对评测
            writer.writerow([model, "ok", dim, "" if rho is None else round(rho, 4), round(hello, 4), ""])  # 输出评测结果
        except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.CalledProcessError) as exc:  # 捕获下载或接口异常
            writer.writerow([model, "error", "", "", "", str(exc)])  # 保留错误供排查


if __name__ == "__main__":  # 仅在直接运行时执行
    main()  # 启动评测
