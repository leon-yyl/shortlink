# shortlink —— 运维项目 1 的被测应用

一个刻意做小的短链服务，存在的唯一目的是给运维练习提供「素材」：
有数据库可造慢查询、有缓存可造击穿、有 `/metrics` 可接监控、有开关可注入故障。

> ⚠️ 这不是一个业务项目。面试时**不要说「我写了个短链服务」**，要说「我为一个服务搭了完整的部署、发布、监控、告警和自动化体系」。主角是运维，不是 CRUD。

---

## 1. 先裸跑（不碰 Docker）

先确认代码本身没问题，否则容器一出问题你分不清是代码错还是环境错。

```bash
# 1) 装依赖（Windows 建议在 WSL2 里操作）
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2) 本地起 MySQL 和 Redis（可以先只装这两个容器）
docker run -d --name dev-mysql -p 3306:3306 \
  -e MYSQL_ROOT_PASSWORD=RootChangeMe123 \
  -e MYSQL_DATABASE=shortlink \
  -e MYSQL_USER=app -e MYSQL_PASSWORD=ChangeMe123 \
  mysql:8.0
docker run -d --name dev-redis -p 6379:6379 redis:7-alpine

# 3) 用本机地址跑起来
export DB_DSN='mysql+pymysql://app:ChangeMe123@127.0.0.1:3306/shortlink?charset=utf8mb4'
export REDIS_URL='redis://127.0.0.1:6379/0'
uvicorn app:app --host 0.0.0.0 --port 8000
```

验证四条：

```bash
curl localhost:8000/healthz          # {"status":"ok",...}
curl localhost:8000/readyz           # {"status":"ok","db":true,"redis":true}
curl -X POST localhost:8000/shorten \
     -H 'Content-Type: application/json' \
     -d '{"url":"https://www.aliyun.com"}'    # 201 + code
curl -i localhost:8000/<上面返回的 code>       # 302 + Location
curl localhost:8000/metrics | head -40         # Prometheus 指标
```

---

## 2. 再上容器

```bash
cp .env.example .env        # 改密码
docker compose up -d --build
docker compose ps           # 三个都是 healthy 才算过
```

---

## 3. 刻意设计说明（面试会被问）

| 设计 | 为什么 | 对应能练什么 |
|---|---|---|
| `/healthz` 不查依赖 | 依赖抖动就重启容器会放大故障 | 存活探针 vs 就绪探针的区别 |
| `/readyz` 查依赖，不通返回 503 | 负载均衡据此摘流量 | 蓝绿发布、滚动更新 |
| `SLOW_QUERY=true` 全局 sleep | 一键注入延迟 | W7 造「连接池耗尽 → 雪崩」 |
| `pool_size=10, max_overflow=10` | 上限 20，超出排队 | 观察 `db_pool_in_use` 打满 |
| `/metrics` 不计入自身指标 | 否则自己污染自己 | 指标设计的基本功 |
| 标签用路由模板不用原始路径 | `/abc123` 会把标签基数撑爆 | 高基数（cardinality）问题 |
| `workers=1` | 多进程下计数器各算一份 | prometheus multiprocess 模式 |
| 非 root 用户运行 | 减小容器逃逸影响面 | 容器安全基线 |

---

## 4. 这里明确「不做」什么

- 不做登录鉴权、不做短码自定义、不做统计报表 —— 业务不是重点
- 不写单元测试（W3 的 CI 里做一次 lint 即可，别在这里耗时间）
- 不引入 Celery/消息队列 —— 需要时再说

**时间预算：读懂 + 跑通 2 小时，改造 1 小时。超过就停下来问，别自己加戏。**
