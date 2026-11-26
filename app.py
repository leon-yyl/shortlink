"""短链服务 —— 运维项目 1 的「被测应用」。

设计原则：业务逻辑刻意保持极简（约 150 行），时间要花在运维上，不是花在写业务上。
但下面的每一个「刻意设计」都是为了让后面 W2~W8 有东西可练：
  - 写库（MySQL）    -> 可造慢查询、连接池耗尽
  - 读缓存（Redis）  -> 可造缓存击穿、Redis 宕机降级
  - /metrics         -> 可配 Prometheus 抓取、算 RED 指标
  - SLOW_QUERY 开关  -> 可一键注入延迟，造「雪崩」故障
  - /healthz /readyz -> 可做容器健康检查与蓝绿发布

运行（本地裸跑，不上容器，先验证代码本身没问题）：
    export DB_DSN='mysql+pymysql://app:ChangeMe123@127.0.0.1:3306/shortlink?charset=utf8mb4'
    export REDIS_URL='redis://127.0.0.1:6379/0'
    pip install -r requirements.txt
    uvicorn app:app --host 0.0.0.0 --port 8000
"""

import logging
import os
import random
import string
import time
from contextlib import asynccontextmanager

import redis
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import QueuePool

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("shortlink")

# ---------------------------------------------------------------- 配置
# 全部来自环境变量（12-Factor），不允许在代码里写死密码
APP_NAME = os.getenv("APP_NAME", "shortlink")
DB_DSN = os.getenv(
    "DB_DSN", "mysql+pymysql://app:app@mysql:3306/shortlink?charset=utf8mb4"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
CODE_LEN = int(os.getenv("CODE_LEN", "7"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))

# 故障注入开关：W7 演练「慢查询 -> 连接池耗尽 -> 雪崩」时打开
SLOW_QUERY = os.getenv("SLOW_QUERY", "false").lower() in ("1", "true", "yes")
SLOW_QUERY_SECONDS = float(os.getenv("SLOW_QUERY_SECONDS", "2"))

# ---------------------------------------------------------------- 指标
# 三层指标体系：
#   服务层 RED  : http_requests_total / http_request_duration_seconds
#   资源层      : db_pool_in_use / db_pool_size / redis_up
#   业务层      : shortlink_created_total / cache_hit_total / cache_miss_total
REQUEST_COUNT = Counter(
    "http_requests_total", "HTTP 请求总数", ["method", "path", "status"]
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
DB_POOL_IN_USE = Gauge("db_pool_in_use", "已借出的数据库连接数")
DB_POOL_SIZE = Gauge("db_pool_size", "连接池大小")
REDIS_UP = Gauge("redis_up", "Redis 是否可达")
CACHE_HIT = Counter("cache_hit_total", "缓存命中次数")
CACHE_MISS = Counter("cache_miss_total", "缓存未命中次数")
SHORTLINK_CREATED = Counter("shortlink_created_total", "创建的短链总数")

# ---------------------------------------------------------------- 连接池
engine = create_engine(
    DB_DSN,
    poolclass=QueuePool,
    pool_size=10,
    max_overflow=10,      # 池上限 20，超过就排队 -> 这就是「连接池耗尽」的点
    pool_pre_ping=True,   # 取连接前先探活，避免拿到被 MySQL 掐掉的死连接
    pool_recycle=1800,
    future=True,
)

r = redis.Redis.from_url(
    REDIS_URL,
    decode_responses=True,
    socket_connect_timeout=2,
    socket_timeout=2,
)

DDL = """
CREATE TABLE IF NOT EXISTS shortlinks (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  code        VARCHAR(16)     NOT NULL,
  url         VARCHAR(2048)   NOT NULL,
  hits        BIGINT UNSIGNED NOT NULL DEFAULT 0,
  created_at  TIMESTAMP       NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def init_db(retries: int = 30, delay: float = 2.0) -> None:
    """容器刚起来时 MySQL 往往还没 ready，必须重试，不要一上来就崩。"""
    last_err: Exception | None = None
    for i in range(1, retries + 1):
        try:
            with engine.begin() as conn:
                conn.execute(text(DDL))
            log.info("数据库初始化完成")
            return
        except Exception as e:  # noqa: BLE001
            last_err = e
            log.warning("数据库未就绪（%d/%d）：%s", i, retries, e)
            time.sleep(delay)
    raise RuntimeError(f"数据库初始化失败：{last_err}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    try:
        r.ping()
        log.info("Redis 连接正常")
    except Exception as e:  # noqa: BLE001
        log.warning("Redis 暂不可用，降级为只读库：%s", e)
    yield
    engine.dispose()
    log.info("已释放连接池，退出")


app = FastAPI(title=APP_NAME, version="0.1.0", lifespan=lifespan)


# ---------------------------------------------------------------- 中间件
@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    """/metrics 本身不计入指标，否则会自己污染自己的数据。"""
    if request.url.path == "/metrics":
        return await call_next(request)

    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
    finally:
        # 用路由模板而不是原始路径，避免 /abc123 这种短码把标签撑爆（高基数）
        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)
        REQUEST_COUNT.labels(request.method, path, str(status_code)).inc()
        REQUEST_LATENCY.labels(request.method, path).observe(
            time.perf_counter() - start
        )
    return response


# ---------------------------------------------------------------- 探针
@app.get("/healthz")
def healthz():
    """存活探针：进程活着就 200。

    刻意不在这里查 DB/Redis —— 依赖抖一下就重启容器，反而放大故障。
    """
    return {"status": "ok", "app": APP_NAME}


@app.get("/readyz")
def readyz():
    """就绪探针：依赖都通才 200。Nginx / 负载均衡用它决定要不要给这台接流量。"""
    db_ok, redis_ok = True, True
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as e:  # noqa: BLE001
        db_ok = False
        log.error("readyz 数据库检查失败：%s", e)
    try:
        r.ping()
    except Exception as e:  # noqa: BLE001
        redis_ok = False
        log.error("readyz Redis 检查失败：%s", e)

    ok = db_ok and redis_ok
    return JSONResponse(
        {"status": "ok" if ok else "degraded", "db": db_ok, "redis": redis_ok},
        status_code=200 if ok else 503,
    )


@app.get("/metrics")
def metrics():
    """抓取时才刷新连接池和 Redis 状态，平时不额外开销。"""
    DB_POOL_IN_USE.set(engine.pool.checkedout())
    DB_POOL_SIZE.set(engine.pool.size())
    try:
        r.ping()
        REDIS_UP.set(1)
    except Exception:  # noqa: BLE001
        REDIS_UP.set(0)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------- 业务
class ShortenIn(BaseModel):
    url: str


def gen_code() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choices(alphabet, k=CODE_LEN))


@app.post("/shorten", status_code=201)
def shorten(body: ShortenIn):
    url = (body.url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url 必须以 http:// 或 https:// 开头")

    for _ in range(5):  # 短码碰撞重试
        code = gen_code()
        try:
            with engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO shortlinks (code, url) VALUES (:code, :url)"),
                    {"code": code, "url": url},
                )
            SHORTLINK_CREATED.inc()
            log.info("创建短链 %s -> %s", code, url)
            return {"code": code, "short_url": f"/{code}"}
        except IntegrityError:
            continue
    raise HTTPException(status_code=500, detail="短码生成失败，请重试")


# 注意：/{code} 必须放在所有固定路径之后，否则会把 /metrics 也吃掉
@app.get("/{code}")
def resolve(code: str):
    # 故障注入：W7 打开 SLOW_QUERY 后，每个请求都卡住，用来造连接池耗尽
    if SLOW_QUERY:
        time.sleep(SLOW_QUERY_SECONDS)

    cache_key = f"link:{code}"
    try:
        cached = r.get(cache_key)
    except Exception as e:  # noqa: BLE001
        log.warning("读取 Redis 失败，降级查库：%s", e)
        cached = None

    if cached:
        CACHE_HIT.inc()
        return RedirectResponse(cached, status_code=302)

    CACHE_MISS.inc()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT url FROM shortlinks WHERE code = :code"), {"code": code}
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="短链不存在")
        conn.execute(
            text("UPDATE shortlinks SET hits = hits + 1 WHERE code = :code"),
            {"code": code},
        )

    try:
        r.setex(cache_key, CACHE_TTL, row[0])
    except Exception as e:  # noqa: BLE001
        log.warning("写入 Redis 失败，不影响本次响应：%s", e)

    return RedirectResponse(row[0], status_code=302)
