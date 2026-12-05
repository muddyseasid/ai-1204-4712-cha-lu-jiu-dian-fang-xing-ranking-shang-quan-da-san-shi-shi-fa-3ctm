> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 差旅酒店房型精排与商圈打散实时房态重排引擎

面向企业商旅出行酒店搜索场景的房态时效精排、校准拒推、商圈集团多样性打散、差旅规则仲裁与对账审计引擎。纯 Python 3.11 标准库实现，内置 SQLite WAL 持久化账本，无需安装任何第三方依赖，原生兼容 Apple Silicon (arm64) 与 Linux (x86_64/arm64) 容器环境。

## 核心架构（7 个物理独立模块）

```text
itinerary_norm  ──▶  rate_freshness  ──▶  booking_scorer  ──▶  calibration_head
     │                     │                    │                      │
     ▼                     ▼                    ▼                      ▼
                                         district_spread  ──▶  policy_capper  ──▶  stay_reconciler
                                                                      │                   │
                                                                      └──── SQLite WAL ───┘
```

| 模块包 | 核心职责 |
|---|---|
| `hotel_offer_rank.itinerary_norm` | 半开入住离店日期窗 `[check_in, check_out)` 解析、职级差标上限匹配、Point-in-Time 历史订房特征回溯 |
| `hotel_offer_rank.rate_freshness` | 实时房态与报价 TTL 时效衰减过滤、Welford 稳健价位偏差标准化（大基准偏移与零方差保护） |
| `hotel_offer_rank.booking_scorer` | 首屏曝光位置倾向（IPS）去偏订房转化估计、多因子异构分数 RRF 校准融合、批查询不变性 |
| `hotel_offer_rank.calibration_head` | 温度缩放转化率校准（降低 ECE）与异常报价/未知房型 OOD 显式拒推标记 |
| `hotel_offer_rank.district_spread` | 商圈与连锁集团滑窗 MMR 多样性重排，抑制同集团高佣金房型刷屏 |
| `hotel_offer_rank.policy_capper` | 差旅协议价/禁订/超标多规则显式优先级裁决（规则顺序无关）、最大余额法价位档坑位守恒分配 |
| `hotel_offer_rank.stay_reconciler` | 策略版本与房态版本追踪、坑位配额守恒核验、实时房态变更对账回执落库 |

## 快速启动

### 本地运行（纯 Python 3.11+）

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 端到端标准演示（加载样本数据并完成精排、重排、裁决与对账）
PYTHONPATH=src python3 -m hotel_offer_rank.cli demo

# 脏数据与退化场景演示（未来预订日志、同价零方差、OOD 异常房型、冲突差旅规则）
PYTHONPATH=src python3 -m hotel_offer_rank.cli degraded

# 本次三项修复的排序入口验收场景（乱序晚到房态单调 + 房型级IPS + 新签零单冷启）
PYTHONPATH=src python3 -m hotel_offer_rank.cli rank --input sample_data/late_arrival_coldstart.json

# 启动 HTTP 服务（默认 0.0.0.0:8000）
PYTHONPATH=src python3 -m hotel_offer_rank.server --host 0.0.0.0 --port 8000
```

### 容器运行

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18212/healthz
curl -s http://127.0.0.1:18212/routes
```

## CLI 子命令

- `demo`：运行标准商旅酒店搜索精排与对账流水线
- `degraded`：运行脏数据与极端退化场景校验
- `update-rates`：写入实时房态与价格快照修订并观察下游重排变化
- `update-policy`：发布新版本差旅策略与规则优先级并验证跨模块版本传播
- `rank`：针对指定商旅搜索请求文件执行单条或批量排序
- `reconcile`：查看或执行账本对账并输出版本变更审计回执

## HTTP 接口

- `GET /healthz`：服务健康检查与账本当前版本状态
- `GET /routes`：列出已注册全部接口路由
- `GET /api/policy/active`：查询当前生效差旅策略版本与规则列表
- `POST /api/policy/update`：发布新差旅策略版本并持久化至 SQLite WAL
- `POST /api/rates/update`：写入实时房态库存与报价更新快照
- `POST /api/rank`：执行单次或批量商旅酒店精排、校准、打散与差标裁决
- `GET /api/reconcile/receipts`：查询对账回执及策略/房态版本变更记录

## 文档索引

- [模块契约与接口规范](docs/SPEC.md)
- [功能模块与工程陷阱登记](docs/DEPTH.md)
