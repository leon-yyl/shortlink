# ============ 构建阶段：只负责把依赖装到 /install ============
FROM python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
# --prefix 把包装到独立目录，方便整目录拷到运行阶段，不带编译器
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/


# ============ 运行阶段：只带运行时，不带构建工具 ============
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 非 root 运行：容器逃逸时的影响面小很多，面试也会问
RUN groupadd --system app && useradd --system --gid app --no-create-home app

COPY --from=builder /install /usr/local

WORKDIR /app
COPY --chown=app:app app.py ./

USER app
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"

# workers 固定为 1：prometheus_client 的计数器是进程内内存，
# 多 worker 会导致每个进程各算一份，抓一次只能看到 1/N 的数据。
# 真要上多 worker，得用 prometheus 的 multiprocess 模式 —— 这本身是个好的面试话题。
CMD ["uvicorn", "app:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--proxy-headers", \
     "--forwarded-allow-ips", "*"]
