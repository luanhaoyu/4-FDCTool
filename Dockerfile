# 4% 定投策略跟踪与提醒服务（纯 Python 标准库运行，零第三方 pip 依赖）
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    FUND_HOST=0.0.0.0 \
    FUND_PORT=18080

WORKDIR /app

# 复制运行所需代码与默认标的池配置
COPY run_local.py /app/run_local.py
COPY config.json /app/config.json
COPY src/ /app/src/

# 数据目录（账本 data/、快照、估值缓存、密钥 secrets.json 默认持久化位置）
VOLUME ["/app/data"]

EXPOSE 18080

# 支持通过环境变量传入 PUSHPLUS_TOKEN、FUND_ADMIN_PASSWORD；首次启动自动生成随机密码打印到日志
CMD ["python", "-m", "src.webapp", "--base-dir", "/app", "--host", "0.0.0.0", "--port", "18080"]
