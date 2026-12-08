# 谱扬 · 公益旧光盘标签反印和只读备份校勘

潮桥社区影像室由一位档案主管和三名归档志愿者维护。以往在 `潮桥旧盘卡片.csv` 写盘号、标签照片和授权，把读回摘要留在另一份登记里。反印标签、同色不同盘与错配授权会使备份出库记录失真。谱扬比对合成光学指纹、实物盘环、归档许可与独立声明的摘要，向档案接收方签发绑定读回内容的清单。演示仅存合成特征、摘要和凭证号。

## 启动

```bash
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
docker compose port gateway 80
```

Nginx、FastAPI、Python worker、PostgreSQL、Redis 五服务。宿主端口见 `.env.example`。API 定义在 `/openapi.json`。本地安装后端依赖，配置 `PROJECT_ID`、`DATABASE_URL`、`REDIS_URL`、`JWT_SECRET`，再启动 `uvicorn main:app` 与 `python -m core.queue_worker`。业务在 `backend/domain/`，约束在 `backend/migrations/`。MIT License。

主管 `admin / admin-wangxu-demo` 登记授权、独立签清单。志愿者 `operator / operator-wangxu-demo` 录光学标签、反面实物及只读回执。观察员 `viewer / viewer-wangxu-demo` 查询。访问领域接口前从 `/auth/login` 获取 JWT。seed 提供三张合成光盘及三种许可。

## 当班

1. 08:45 查 `DISC-TIDE` 的许可、标签原型及声明摘要。
2. 09:00 登反印图样的感知哈希和六个测量地标。
3. 09:15 运行只比对标记的近邻校勘，区分正/反与同色异盘。
4. 09:30 核验盘面背面 `RING-TIDE` 实物号。
5. 10:00 录离线只读回执及确切摘要。没有反面、标签不匹配、不可归档许可、或摘要错时拒绝。
6. 10:30 由独立主管签发绑定实物和摘要的清单。
7. 10:45 观察者复核签单指纹。

64 位汉明距离占 65%，六地标平均差占 35%，比较每盘原型和镜像，接受距离不超 0.20 且最佳与次佳至少相差 0.055。镜像行反转并逆序到位，枚举 `face`/`mirrored` 对应 `label_metric.py` 和模型迁移。授权枚举在 `catalog.py`。SHA-256 精确匹配独立于光学近似，仅当读回和许可证据齐全才签。

## 下午换台规模校勘（两台各 300 张 ↔ 4955 张原型）

换台后同一批旧盘复拍出现大面积认不回、个别错认。`040_batch_calibration.sql` 与 `domain/calibration.py`、`domain/batch_service.py`、`domain/batch_routes.py` 在原入口之上补齐了规模链路：

1. **原标签入库入口扩容**：`POST /accessions/bulk`（admin，单批 ≤1000，`ON CONFLICT DO NOTHING` 自然键幂等）导入 4955 张原型；单张 `POST /accessions` 与既有 `/accessions/{code}` 查询不变。
2. **两台采集机与标定**：`POST /devices` 登记 `CAM-01`（上午原机/reference）、`CAM-02`（下午换机/field）；`POST /calibration-samples` 收录两张已知盘的新旧读数和掉漆样盘（按 `source_ref` 去重）；`POST /devices/{machine_id}/calibrate` 用稳健 IRLS 拟合六地标的逐坐标仿射校正（掉漆跳变点自动降权），并用“每个标定对都翻转”的位位置恢复指纹通道的系统性极性掩码。标定参数、残差和所用样本落 `capture_devices.calibration`，每条判定绑定 `calibration_digest`。
3. **同批接着收、重试不新增**：`POST /batches` 以 `batch_key` 幂等建批；`POST /batches/{key}/observations` 按 `(batch_key,item_key)` 去重，同键同载荷重放只回原记录，不同载荷 409；`/interrupt`、`/resume`、`/complete` 维护批次状态与已收条目。每条读数至多一条 `observation_matches`（唯一主键），对照/判定只算一次；`POST /batches/{key}/process` 也可经 worker 的 `process_batch` 任务处理 `pending` 条目。
4. **判定与待核**：向量化引擎对全部原型 × `face`/`mirrored` 一次排序（公式与 `label_metric` 完全一致，镜像逐位等价）。满足 `distance≤0.20` 且总 margin 与“不同馆藏号最佳间隔”均 `≥0.055` 才判 `matched`；超带宽判 `unmatched`；薄 margin、同色近邻压近、反印/镜像碰撞、严重掉漆一律 `review` 并入 `review_queue`（每读数唯一一行）。**近邻永远不是签单依据**：只有 `matched` 才能经 `POST /observations/{code}/bridge-evidence` 写入原 `label_inspections`/`label_predictions`，随后仍走原反面孔见证 → `POST /labels/{code}/readbacks` → admin `POST /accessions/{code}/manifests` 全链路与独立性、许可、SHA 精确摘要闸门。
5. **跨台认回原馆藏号**：`physical_key` 把同一实物盘的两台读数归并到 `physical_identity`：双机均 confident 且馆藏号一致为 `agreed` 并写 `canonical_code`；双机一致分不清为 `pending`（待核）；双机都无候选为 `unresolved`；confident 代码不一致为 `conflict` 并把冲突读数追加待核。
6. **可查与性能**：结果预计算并建索引，`GET /batches/{key}/observations`、`GET /observations/{code}`、`GET /identity/{physical_key}`、`GET /identity`、`GET /review-queue`、`GET /calibration/overview` 均为只读查询；已签清单 `GET /manifests/{code}` 与原只读回执 `GET /readbacks/{code}` 永久可查，回执/清单同自然键重试返回原记录、不新增。

### 合成场景一键复跑

场景生成器按任务数字构造确定性数据（种子 `20261208`）：4955 张原型（含 30 对同色近邻、12 组反印镜像碰撞、18 张掉漆盘、约 99 张 restricted）、两台机各 300 张（298 个库内实物 + 2 个库外盘）、5 个标定样本；`truth.json` 保存真值。先按上文 `docker compose up` 起栈并 `seed_demo`（或本地起 PostgreSQL/Redis 后用 `backend` 自带虚拟环境），然后：

```bash
cd backend
python -m scripts.generate_scene --out /workspace/data/scene
python -m scripts.run_scene --base-url http://127.0.0.1:19657
# 经网关时用 http://127.0.0.1:18657 ；网关已放宽 body 到 20m、超时 120s
```

运行器会模拟 CAM-02 收完 4 块（100 张）后中断、`resume`、重发在途块和 CAM-01 首块重试，再完成全部判定、跨台归并、合格盘的反证/回执/独立签单与重试，并做 305 次查询计时。产物在 `artifacts/`：`run_report.json`（含原始未标定基线、标定后逐机准确率、幂等计数、签单计数）、`identity_map.csv`（300 实物双机对照）、`pending_review.csv`（待核清单）、`sla.json`。本次快照结果：原始 CAM-02 仅 4/300 过闸；标定掩码逐位恢复；标定后每机 258 张 `matched` 且与真值零错认，80 张歧义 + 4 张库外入待核；跨台 258 个实物 `agreed`（双机代码与真值全部一致）、40 `pending`、2 `unresolved`；247 份清单/回执签发（11 张 restricted 跳过），8 组重试零新增；查询 p90≈61ms（要求 2.5s）。

测试：`cd backend && python -m pytest tests/`（需要 PostgreSQL；默认使用本地 `wangxu_test` 库，可用 `DATABASE_URL` 覆盖；纯引擎用例无需数据库）。

## 目录结构

```text
├── backend/                 FastAPI 应用、业务处理和后台任务
│   ├── main.py              应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── pytest.ini           测试配置（pythonpath=.）
│   ├── Dockerfile           构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt     Python 运行依赖清单
│   ├── requirements-dev.txt 测试依赖（pytest、httpx）
│   ├── core/                运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py        读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py   登录和身份查询接口
│   │   ├── jobs.py          后台任务入队与状态查询
│   │   └── queue_worker.py  从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/              旧盘馆藏、光学标签比对、读回核验及备份清单
│   │   ├── routes.py        业务 API 的路由入口
│   │   ├── catalog.py       登记旧光盘实物、标签及归档资料
│   │   ├── label_metric.py  比较光盘标签的合成光学指纹（标量契约）
│   │   ├── calibration.py   规模校勘引擎：向量化排序、机器标定、判定策略
│   │   ├── batch_service.py 批次幂等摄入、一次性判定、待核队列、跨台身份归并
│   │   ├── batch_routes.py  设备/标定/批量入库/批次/待核/身份查询 API
│   │   ├── readbacks.py     核对只读备份的读回摘要（回执重试幂等）
│   │   ├── manifests.py     生成绑定物理盘、授权和读回摘要的归档清单（签发重试幂等）
│   │   ├── tasks.py         为 worker 注册本项目的异步任务（含 process_batch）
│   │   └── seed.py          准备业务演示数据
│   ├── migrations/          按编号执行的 PostgreSQL 迁移，覆盖旧盘入库、标签核查、归档清单与规模批次校勘
│   │   ├── 001_core.sql     创建账号、审计事件和任务队列表
│   │   ├── 010_read_only_accession.sql
│   │   ├── 020_label_checks.sql
│   │   ├── 030_archive_manifest.sql
│   │   └── 040_batch_calibration.sql  设备标定、批次/条目、对照判定、待核队列、跨台身份
│   ├── scripts/             演示环境初始化与规模场景脚本
│   │   ├── seed_demo.py     初始化演示账号并导入业务样例
│   │   ├── generate_scene.py 生成 4955 原型 + 两台 300 读数 + 标定样盘的确定性场景
│   │   └── run_scene.py     经 HTTP 入口跑完整校勘、签单、幂等与 SLA 核验并产出 artifacts/
│   └── tests/                pytest 引擎单测与 API/数据库全链路测试
├── data/scene/              generate_scene.py 产出的场景数据（scene.json/truth.json，可重新生成）
├── artifacts/                run_scene.py 产出的报告、身份对照 CSV、待核清单与 SLA 结果
├── gateway/                 Nginx 网关配置
│   └── default.conf         转发 HTTP 请求到 API，限制登录频率，放宽批量请求体
├── .env.example             本地启动所需的环境变量示例
└── docker-compose.yml       编排网关、API、worker、PostgreSQL 与 Redis
```
