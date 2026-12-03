# 薄片圈注取图与正交偏光消光测量服务

岩样薄片复拍后，学生凭讲义上的**圈注号**仍能取到同一块矿物的近照；
教师做正交偏光实验时，可对圈注发起**消光方向测量**：选同一图组里已对齐
薄片坐标、曝光相同的照片，逐张录入整数台角，按现有圈注规则裁图算灰度均值，
折算台角后等权平均，找出最暗的已拍方向并复核消光。

- FastAPI 提供薄片登记 / 换图 / 取图 / 消光测量接口（交互式文档：`/docs`）
- SQLite 保存圈注、图组与在用（active）图组、测量草稿 / 任务 / 不可变报告；
  PNG 文件落盘到数据目录
- 每张 PNG 登记三件几何信息：
  - 原图左上角在薄片坐标系中的微米坐标 `(x0, y0)`（X 向右、Y 向下，单位 μm）
  - 每像素微米数 `scale`（μm/px，越小分辨率越高）
  - 顺时针转正角度 `rotation`，仅允许 0 / 90 / 180 / 270 度
- 教师按薄片坐标登记矩形圈注，**必须有一张现用图能整块盖全**，否则拒绝登记
- 按圈注号取图：在能盖全的现用图中选 `scale` 最小（分辨率最高）的一张，
  转正后按圈注边界**向外取整**裁 PNG
- 整组换图：新图先以 staging 图组上传，期间登记 / 取图照常走原 active 组；
  启用新组时核对当时全部圈注，任一圈注无法从单张新图裁全，就返回圈注号
  并继续照用原组
- **消光测量（v1.1 新增）**：
  - `PUT .../annotations/{no}/measurement` 保存草稿：指定**同一图组**与
    `[{image_id, stage_angle(整数)}]`（换照片、改台角都走它，每次 revision +1）
  - `POST .../measurement/runs` 异步生成，返回 `job_id`；
    `GET /api/measurement-jobs/{job_id}` 轮询
  - 每张照片按圈注既有裁图规则（同一份 `crop_pixel_window` 向外取整 + 转正）
    裁图，计算裁剪区灰度均值（PIL `L` / Rec.601，全部像素算术平均）
  - 台角折算 `direction_deg = stage_angle mod 90`（`[0, 90)`，负角同样成立）；
    同一折算方向内每张照片**等权平均**；灰度均值最小的方向为最暗方向，
    均值差 ≤ 1e-9 视为并列，**并列方向全部列出**，并给出对应照片号
    （图组内上传序号 `seq`）与 `image_id`、原始台角
  - 任一张选中照片**盖不全**或 PNG **读不了**：任务 `failed`，`error.problems`
    逐项给出照片号 / image_id / 原因（`incomplete` / `unreadable`），**本次不出报告**
  - 生成期间可继续换照片、改台角；资料一改动，当前结论 `conclusion_state`
    立即变 `stale`（待重测），在途旧任务在计算间隙与落库前做 revision CAS，
    标记 `superseded` 并退回结果，绝不发布
  - 已发布报告是不可变快照：`GET .../measurement/reports/{report_no}`
    （报告号全局顺序 `R-0001`…）永远可查原数值、每张照片号与原始台角；
    报告列表按新到旧列出该圈注全部报告
  - 复核消光专用裁图：`GET .../measurement/photos/{image_id}/crop`
    对报告中任一照片按同一圈注规则返回裁好的 PNG（响应头带 `X-Photo-No`、
    裁剪窗口），盖不全的照片返回 422，方便教师直接挑最暗照片复核

## 目录

```
app/
  main.py            FastAPI 路由（取图 + measurement 七个端点）
  db.py              SQLite 持久层（含测量草稿/任务/报告三张表与 CAS）
  geometry.py        薄片坐标 / 像素 / 转正几何、向外取整窗口、选图
  imaging.py         PNG 校验、顺时针转正、裁剪、灰度（Pillow）
  measurement.py     台角折算、灰度均值、方向聚合、并列判定、后台任务执行器
  schemas.py         Pydantic 请求 / 响应模型
tests/
  test_api.py         既有取图 / 换组几何端到端自测（9 项）
  test_measurement.py 测量规则 / 复核裁图 / 并发退回 / 报告不可变 / 持久化自测（12 项）
scripts/
  gen_demo_images.py      生成 A/B/C 取图演示图
  gen_measure_demo.py    生成消光测量受控灰度序列图 + meas_manifest.json
  smoke.sh               取图流程 curl 冒烟（20 项）
  smoke_measure.py/.sh   测量全流程 HTTP 冒烟（81 项断言）
Dockerfile
docker-compose.yml
conftest.py          保证直接 `pytest` 时可导入 app 包
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务： http://localhost:8000   交互文档： http://localhost:8000/docs
# SQLite 与 PNG 持久化在命名卷 petro-data -> /data
```

容器内启动命令与本地自测一致（`uvicorn app.main:app --host 0.0.0.0 --port 8000`），
测量功能只用 Pillow + 标准库，`requirements.txt` 无需新增依赖。

### 生成期间换资料的竞态演示（可选）

服务端支持环境变量 `PETRO_MEASURE_DELAY`（秒，默认 0），让每个测量任务在开始
计算前停留，便于在 `/docs` 或脚本里人工制造“生成中改资料”的窗口：

```bash
PETRO_MEASURE_DELAY=1.2 docker compose up --build   # 或本地：
PETRO_DATA_DIR=/tmp/petro-race PETRO_MEASURE_DELAY=1.2 \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8014
```

## /docs 演示流程（取图，原有）

```bash
python scripts/gen_demo_images.py demo-images
```

然后在 `/docs` 依次：建薄片 → 建 A 组并上传 `demo-images/` 两张图（坐标见
`demo-images/manifest.json`）→ activate → 登记 M-01 / M-02 →
`GET .../annotations/M-01/image` 取裁图（响应头带命中图片、scale、裁剪窗口）
→ 建 B 组复拍并 activate 验证整组替换 → C 组盖不全被 422 拒绝且原组不动。

一键冒烟（先启动服务在 8012）：`BASE=http://127.0.0.1:8012 bash scripts/smoke.sh demo-images`。

## /docs 演示流程（消光测量 + 换帧重测）

```bash
# 1. 生成受控演示图到 demo-images/measure/（17 张 PNG + meas_manifest.json）
python3 scripts/gen_measure_demo.py demo-images/measure

# 2. 启动服务（Docker Compose 或本地 uvicorn，端口 8000 / 8013 均可）
docker compose up --build
# 或：python3 -m uvicorn app.main:app --port 8013

# 3. 一键 HTTP 全流程冒烟（自动建数据、上传、测量、失败、换帧重测、查旧报告）
python3 scripts/smoke_measure.py http://127.0.0.1:8013
#   或：bash scripts/smoke_measure.sh http://127.0.0.1:8013
```

在 `/docs` 的 **measurement** 分组里手动演示同一流程：

1. `POST /api/sections`，body `{"section_id":"meas-demo"}`
2. 按 `demo-images/measure/meas_manifest.json` 建 M / T / BAD 三个图组，
   逐张 `POST /api/groups/{group_id}/images` 上传（表单坐标照清单），
   然后 `POST /api/groups/M/activate`
3. 登记三个圈注：`EXT-01`=(400,400,600,600)、`EXT-TIE`=(100,100,300,300)、
   `EXT-BAD`=(300,300,700,700)
4. `PUT /api/sections/meas-demo/annotations/EXT-01/measurement`，
   body 选 M 组 11 张照片并填台角
   `[0,10,20,25,30,40,50,60,70,80,115]`（image_id 用上一步上传返回值）
5. `POST .../measurement/runs` → 拿 `job_id` →
   `GET /api/measurement-jobs/{job_id}` 轮询到 `succeeded`，
   响应里 `report_no=R-0001`；`GET .../measurement/reports/R-0001` 看报告：
   **最暗方向 25°，对应照片号 [4, 11]**（台角 25 与 115 折算同为 25，
   两张等权均值 20.0）。想肉眼复核最暗照片，取报告 `photos` 中照片 4 的
   `image_id` 调 `GET .../measurement/photos/{image_id}/crop`，
   得到与测量完全同窗口（`X-Crop-Window-Px: 200,200,300,300`）的 100×100 PNG
6. `EXT-TIE` 选 T 组三张、台角 `[12,57,35]`：报告最暗方向并列
   **[12°, 57°]，照片号 [1, 2]**
7. `EXT-BAD` 选 BAD 组 `bad_full`（台角 0）+ `bad_partial`（台角 10）：
   任务 `failed`，`error.problems` 点名**照片号 2 / incomplete**，
   报告列表为空——本次不出报告
8. **换帧重测**：对 EXT-01 再 `PUT` 草稿，移除 `m_025`（照片 4）、
   加入已上传的 `m_25_retake`（照片 12）并把它的台角录为 **24**；
   此时 `GET .../measurement` 显示 `revision=2`、
   `conclusion_state="stale"`（待重测）。再 POST runs：
   新报告最暗方向 **[24°, 25°]，照片号 [11, 12]**；
   而 `GET .../reports/R-0001` 仍是原结论 25°、照片 4、原始台角 25
9. 竞态：用 `PETRO_MEASURE_DELAY=1.2` 启动，POST runs 后立即 PUT 改台角，
   轮询旧 `job_id` 会看到 `superseded`（“旧结果退回”），且不产生报告

演示图灰度是按已知消光曲线 `g(φ)=round(20+220·sin²(2(φ−25°)))` 受控填充
圈注窗口的，所以服务端实测均值与设计值逐位一致（见文末实测记录）。

## 本地自测

```bash
pip install -r requirements.txt pytest httpx
pytest -q            # 21 项：既有 9 + 测量 12（根 conftest.py 保证可导入 app）
```

也可以直接跑两套 HTTP 冒烟（需先启动服务）：

```bash
BASE=http://127.0.0.1:8012 bash scripts/smoke.sh demo-images
python3 scripts/smoke_measure.py http://127.0.0.1:8013
```

## 交付说明：功能 / 实测结果 / 待补项

### 本次做成的功能

- 圈注级测量 API 全套 7 个端点（草稿读写、异步发起、任务查询、报告列表 / 按号查询、
  测量照片复核裁图），OpenAPI 分组 `measurement`，`/docs` 可直接试。
- 严格复用既有圈注裁剪几何与转正 / 裁图代码路径；灰度均值、mod 90 折算、
  同方向等权平均、最暗方向与并列全部按规则实现并单测覆盖。
- 异步任务 + revision 乐观并发：改资料即 `stale`；在途旧任务协作式中止 +
  落库 CAS 双保险，状态 `running/succeeded/failed/superseded` 全留痕；
  服务重启把残留 running 任务置 failed。
- 报告不可变快照（含原台角、照片号、image_id、裁剪窗口、逐张均值、聚合过程），
  全局 `R-0001` 顺序号按号可查，跨进程 / 容器重启持久化（SQLite + 卷）。
- 盖不全 / 读不了逐照片点名并拒绝出报告；新增 12 项 pytest 与 81 断言 HTTP 冒烟、
  受控演示图生成器和 README / `/docs` 文案。

### 实测结果（本沙箱内真实执行）

- `pytest -q`（含控制台 `pytest`）：**21 passed**（原有 9 项无回归，
  新增 12 项含 0.5s 延迟的竞态退回测试、复核裁图、跨重启持久化测试）。
- 用容器同款命令 `uvicorn app.main:app` 直起服务（沙箱无 docker 二进制 /
  daemon / socket，无 root，**未能实际 `docker compose up --build`**；
  compose YAML 已解析校验、Dockerfile 仅依赖现有 requirements 且
  `COPY app ./app` 含全部新模块，启动命令与已验证进程完全一致）：
  - `scripts/smoke_measure.py` 对最终代码起的 :8016：**PASS=81 FAIL=0**
    （经 `scripts/smoke_measure.sh` 包装器同样通过）；新增的复核裁图断言
    验证最暗照片 #4 返回 PNG、`X-Photo-No: 4`、窗口 `200,200,300,300`，
    盖不全照片裁图 422。
  - 同流程在加复核端点前的 :8013 首轮为 **PASS=77 FAIL=0**。实测报告
    `R-0001`（EXT-01）各方向均值与受控设计逐位一致：
    0°→149.0(照片1)、10°→75.0(2)、20°→27.0(3)、**25°→20.0(照片4=台角25
    与照片11=台角115 等权)**、30°→27.0(5)、40°→75.0(6)、50°→149.0(7)、
    60°→214.0(8)、70°→240.0(9)、80°→214.0(10)；最暗 `[25°]` 照片 `[4,11]`。
  - EXT-TIE 实测并列 `[12°,57°]`，均值均 42.0，照片 `[1,2]`。
  - EXT-BAD 任务 failed，问题照片号 `[2]` / `incomplete`（落库明细含覆盖矩形），
    报告列表为空。
  - 换帧（#4→#12）+ 改台角（25→24）后 revision=2、状态 stale；重测
    新报告最暗 `[24°,25°]` 照片 `[11,12]`；`R-0001` 复查原方向 25°、
    照片4原台角 25 / 原 image_id 不变，报告列表含两份。
  - `PETRO_MEASURE_DELAY=1.2` 的 :8014 上实测竞态（真实 HTTP + 线程 + SQLite）：
    首次报告 R-0005 后发起 rev1 旧任务，0.2s 后 PUT 把照片1台角 25→16，
    状态立即 `stale`；旧任务 `job_8425…` 轮询为 `superseded`
    （“生成等待期间测量资料已变更，旧结果退回”，无 report_no）；
    重测 R-0006 得 `[16°]`，R-0005 原台角 25 不变。SQLite 落库中另一次
    实验的在途 rev1 任务 `job_ab49…` 同样为 `superseded`。
  - 原有 `scripts/smoke.sh` against :8012：**PASS=20 FAIL=0**，
    取图 / 旋转几何 / 整组换组 / 盖不全拒绝全部保持通过。

### 待补项 / 已知边界

- 沙箱内没有 Docker / 无 root，未真正构建镜像与 `docker compose up`；
  交付环境需跑一次 `docker compose up --build` 做最终确认（应用运行方式与
  已验证的 uvicorn 命令一致，数据卷与健康检查沿用原配置）。
- “曝光相同”目前是选片前置约束（由教师 / 调用方保证同一图组内选片）；
  图片元数据未新增曝光字段，如需服务端强制校验可再给 images 加
  `exposure` 标签并在草稿校验中比对。
- 后台任务为单进程守护线程 + SQLite，适合单容器 / 单 worker 的教学规模；
  多 uvicorn worker 或多副本部署时需要把任务队列外置（如 Celery / Redis）
  并加任务认领锁。
- 灰度采用 PIL `L`（Rec.601）全裁剪区算术平均；若后续要做圈注内的
  环形 / 矿物掩膜加权或去除边缘向外取整带来的少量邻域像素，需要再加
  掩膜与统计口径选项。
- 暂未提供测量报告的导出（PDF/CSV）与前端页面；当前通过 `/docs` 与
  JSON API 演示，报告结构已包含全部复核所需原始数据。
