"""正交偏光消光测量 API 的端到端与并发自测。

覆盖：
- 台角 mod 90 折算（含负角 / 90 倍数）
- 同方向多张照片等权平均、最暗方向与并列
- 盖不全 / 读不了时列出照片号且不出报告
- 草稿 revision、stale 标记、在途旧任务 superseded 退回
- 已发布报告按号不可变可查、跨进程持久化
- 草稿校验 / 404 / 409 路径
- 旋转 90 时测量裁图仍走既有几何规则
"""
from __future__ import annotations

import io
import time

import pytest
from PIL import Image
from fastapi.testclient import TestClient

from app.geometry import ImageFootprint, Rect
from app.main import create_app
from app.measurement import PhotoInput, evaluate_photos, fold_stage_angle


# ---------------- 辅助 ----------------

def gray_png(gray: int, width: int = 100, height: int = 100) -> bytes:
    im = Image.new("RGB", (width, height), (gray, gray, gray))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path):
    app = create_app(data_dir=str(tmp_path / "data"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def slow_client(tmp_path):
    # 任务开始前停留 0.5s，制造“生成期间换照片 / 改台角”的确定性窗口
    app = create_app(data_dir=str(tmp_path / "data"), measure_delay=0.5)
    with TestClient(app) as c:
        yield c


def new_section(client, sid: str) -> str:
    r = client.post("/api/sections", json={"section_id": sid})
    assert r.status_code == 201, r.text
    return sid


def new_group(client, sid: str) -> str:
    r = client.post(f"/api/sections/{sid}/groups")
    assert r.status_code == 201, r.text
    return r.json()["group_id"]


def upload_gray(
    client, group_id: str, gray: int, *,
    x0: float = 0.0, y0: float = 0.0, scale: float = 1.0,
    rotation: int = 0, width: int = 100, height: int = 100,
) -> dict:
    r = client.post(
        f"/api/groups/{group_id}/images",
        data={"x0": x0, "y0": y0, "scale": scale, "rotation": rotation},
        files={"file": (f"gray_{gray}_{width}x{height}.png",
                        gray_png(gray, width, height), "image/png")},
    )
    assert r.status_code == 201, r.text
    return r.json()


def activate(client, group_id: str) -> None:
    r = client.post(f"/api/groups/{group_id}/activate")
    assert r.status_code == 200, r.text


def add_anno(client, sid: str, no: str, rect: dict) -> None:
    r = client.post(
        f"/api/sections/{sid}/annotations",
        json={"annotation_no": no, **rect},
    )
    assert r.status_code == 201, r.text


def put_draft(client, sid: str, no: str, group_id: str, photos: list[tuple[str, int]]):
    return client.put(
        f"/api/sections/{sid}/annotations/{no}/measurement",
        json={
            "group_id": group_id,
            "photos": [{"image_id": image_id, "stage_angle": angle}
                       for image_id, angle in photos],
        },
    )


def wait_job(client, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/measurement-jobs/{job_id}")
        assert r.status_code == 200, r.text
        job = r.json()
        if job["status"] in ("succeeded", "failed", "superseded"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} 超时未结束")


def run_job(client, sid: str, no: str) -> dict:
    r = client.post(
        f"/api/sections/{sid}/annotations/{no}/measurement/runs",
    )
    assert r.status_code == 202, r.text
    return wait_job(client, r.json()["job_id"])


RECT_INSIDE = {"x_min": 10, "y_min": 10, "x_max": 90, "y_max": 90}


# ---------------- 纯规则 ----------------

def test_fold_stage_angle_mod_90():
    assert fold_stage_angle(0) == 0
    assert fold_stage_angle(89) == 89
    assert fold_stage_angle(90) == 0
    assert fold_stage_angle(91) == 1
    assert fold_stage_angle(180) == 0
    assert fold_stage_angle(359) == 89
    assert fold_stage_angle(115) == 25
    assert fold_stage_angle(-1) == 89
    assert fold_stage_angle(-90) == 0
    assert fold_stage_angle(-100) == 80


def test_measurement_crop_respects_rotation_and_existing_rules():
    """顺时针 90 转正图上的窗口 (5,5,15,15) 对应原图 (x 5..15, y 45..55)。"""
    w, h = 100, 60
    im = Image.new("RGB", (w, h), (200, 200, 200))
    px = im.load()
    for y in range(45, 55):
        for x in range(5, 15):
            px[x, y] = (77, 77, 77)
    buf = io.BytesIO()
    im.save(buf, format="PNG")

    fp = ImageFootprint(x0=10, y0=20, scale=2.0, rotation=90,
                        width_px=w, height_px=h)
    rect = Rect(20.0, -170.0, 40.0, -150.0)
    assert fp.covers(rect)
    assert fp.crop_pixel_window(rect) == (5, 5, 15, 15)

    results = evaluate_photos(rect, [PhotoInput(
        image_id="img_rot", photo_no=1, stage_angle=30,
        footprint=fp, png_bytes=buf.getvalue(),
    )])
    assert len(results) == 1
    result = results[0]
    assert result.crop_window == (5, 5, 15, 15)
    assert (result.crop_width, result.crop_height) == (10, 10)
    assert result.direction_deg == 30
    assert abs(result.gray_mean - 77.0) < 1e-9


# ---------------- 主流程：平均 / 最暗 / 并列 ----------------

def test_happy_path_same_direction_equal_weight(client):
    sid = new_section(client, "m1")
    gid = new_group(client, sid)
    img_100 = upload_gray(client, gid, 100)  # 照片号 1
    img_40 = upload_gray(client, gid, 40)    # 照片号 2
    img_200 = upload_gray(client, gid, 200)  # 照片号 3
    activate(client, gid)
    add_anno(client, sid, "EXT-01", RECT_INSIDE)

    r = put_draft(client, sid, "EXT-01", gid, [
        (img_100["image_id"], 10),    # 折算 10，灰度 100
        (img_40["image_id"], 100),    # 100 mod 90 = 10，灰度 40 -> 同方向等权
        (img_200["image_id"], 50),    # 折算 50，灰度 200
    ])
    assert r.status_code == 200, r.text
    state = r.json()
    assert state["revision"] == 1
    assert state["conclusion_state"] == "no_report"
    assert [p["photo_no"] for p in state["draft_photos"]] == [1, 2, 3]

    job = run_job(client, sid, "EXT-01")
    assert job["status"] == "succeeded", job
    report_no = job["report_no"]
    assert report_no == "R-0001"

    state = client.get(
        f"/api/sections/{sid}/annotations/EXT-01/measurement"
    ).json()
    assert state["conclusion_state"] == "current"
    assert state["latest_report"]["report_no"] == report_no

    report = client.get(
        f"/api/sections/{sid}/annotations/EXT-01/measurement/reports/{report_no}"
    )
    assert report.status_code == 200, report.text
    doc = report.json()
    assert doc["darkest_direction_degs"] == [10]
    darkest = doc["darkest_directions"][0]
    assert darkest["direction_deg"] == 10
    assert darkest["mean_gray"] == 70.0  # (100 + 40) / 2 等权
    assert darkest["photo_nos"] == [1, 2]
    assert doc["darkest_photo_nos"] == [1, 2]

    by_no = {p["photo_no"]: p for p in doc["photos"]}
    assert by_no[1]["stage_angle"] == 10 and by_no[1]["direction_deg"] == 10
    assert by_no[1]["gray_mean"] == 100.0
    assert by_no[2]["stage_angle"] == 100 and by_no[2]["direction_deg"] == 10
    assert by_no[2]["gray_mean"] == 40.0
    assert by_no[3]["stage_angle"] == 50 and by_no[3]["direction_deg"] == 50
    assert by_no[3]["gray_mean"] == 200.0
    # 圈注 (10,10)-(90,90)，scale=1、原点 0 -> 窗口 10,10,90,90，80x80
    assert by_no[1]["crop_window"] == [10, 10, 90, 90]
    assert by_no[1]["crop_size"] == [80, 80]

    dirs = {d["direction_deg"]: d for d in doc["directions"]}
    assert list(dirs) == [10, 50]  # 按方向升序
    assert dirs[50]["mean_gray"] == 200.0 and dirs[50]["photo_nos"] == [3]

    listing = client.get(
        f"/api/sections/{sid}/annotations/EXT-01/measurement/reports"
    ).json()["reports"]
    assert [r["report_no"] for r in listing] == ["R-0001"]
    assert listing[0]["darkest_direction_degs"] == [10]


def test_tie_directions_all_listed(client):
    sid = new_section(client, "m2")
    gid = new_group(client, sid)
    f1 = upload_gray(client, gid, 30)  # 照片1，台角 12 -> 方向 12，最暗
    f2 = upload_gray(client, gid, 30)  # 照片2，台角 57 -> 方向 57，并列最暗
    f3 = upload_gray(client, gid, 90)  # 照片3，台角 35 -> 方向 35，更亮
    activate(client, gid)
    add_anno(client, sid, "EXT-TIE", RECT_INSIDE)

    r = put_draft(client, sid, "EXT-TIE", gid, [
        (f1["image_id"], 12), (f2["image_id"], 57), (f3["image_id"], 35),
    ])
    assert r.status_code == 200, r.text
    job = run_job(client, sid, "EXT-TIE")
    assert job["status"] == "succeeded", job

    doc = client.get(
        f"/api/sections/{sid}/annotations/EXT-TIE/measurement/reports/{job['report_no']}"
    ).json()
    assert doc["darkest_direction_degs"] == [12, 57]
    assert [d["mean_gray"] for d in doc["darkest_directions"]] == [30.0, 30.0]
    assert doc["darkest_photo_nos"] == [1, 2]


# ---------------- 复核裁图 ----------------

def test_measurement_photo_crop_for_review(client):
    sid = new_section(client, "m7")
    gid = new_group(client, sid)
    f1 = upload_gray(client, gid, 100)  # 照片1：整幅灰度 100
    f2 = upload_gray(client, gid, 40)
    activate(client, gid)
    add_anno(client, sid, "EXT-1", RECT_INSIDE)
    assert put_draft(client, sid, "EXT-1", gid, [
        (f1["image_id"], 10), (f2["image_id"], 100),
    ]).status_code == 200
    job = run_job(client, sid, "EXT-1")
    assert job["status"] == "succeeded", job

    url = (f"/api/sections/{sid}/annotations/EXT-1/measurement"
           f"/photos/{f1['image_id']}/crop")
    r = client.get(url)
    assert r.status_code == 200, r.text
    assert r.headers["Content-Type"] == "image/png"
    assert r.headers["X-Photo-No"] == "1"
    assert r.headers["X-Image-Id"] == f1["image_id"]
    assert r.headers["X-Crop-Window-Px"] == "10,10,90,90"
    im = Image.open(io.BytesIO(r.content))
    assert im.size == (80, 80)
    assert im.convert("L").getpixel((0, 0)) == 100

    # 未知照片 / 未知圈注 -> 404
    assert client.get(
        f"/api/sections/{sid}/annotations/EXT-1/measurement/photos/img_nope/crop"
    ).status_code == 404
    assert client.get(
        f"/api/sections/{sid}/annotations/NOPE/measurement/photos/{f1['image_id']}/crop"
    ).status_code == 404


# ---------------- 失败：盖不全 / 读不了 ----------------

def test_coverage_failure_lists_photo_numbers_and_no_report(client):
    sid = new_section(client, "m3")
    gmain = new_group(client, sid)
    upload_gray(client, gmain, 200)
    activate(client, gmain)
    add_anno(client, sid, "EXT-BAD", {"x_min": 30, "y_min": 30, "x_max": 70, "y_max": 70})

    # 另建测量图组：照片1 全盖；照片2 只有 50x50@scale1 -> 覆盖 (0,0)..(50,50)
    gbad = new_group(client, sid)
    ok = upload_gray(client, gbad, 50, width=100, height=100)
    part = upload_gray(client, gbad, 50, width=50, height=50)

    r = put_draft(client, sid, "EXT-BAD", gbad, [
        (ok["image_id"], 0), (part["image_id"], 10),
    ])
    assert r.status_code == 200, r.text

    r = client.post(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement/runs",
    )
    assert r.status_code == 202  # 异步受理
    job = wait_job(client, r.json()["job_id"])
    assert job["status"] == "failed", job
    problems = job["error"]["problems"]
    assert len(problems) == 1
    assert problems[0]["photo_no"] == 2
    assert problems[0]["image_id"] == part["image_id"]
    assert problems[0]["reason"] == "incomplete"

    # 复核裁图端点同样按盖全规则拒绝盖不全的照片；盖全的照片可取裁图
    r_crop_bad = client.get(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement/photos/{part['image_id']}/crop"
    )
    assert r_crop_bad.status_code == 422
    r_crop_ok = client.get(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement/photos/{ok['image_id']}/crop"
    )
    assert r_crop_ok.status_code == 200 and r_crop_ok.headers["X-Photo-No"] == "1"

    listing = client.get(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement/reports"
    ).json()
    assert listing["reports"] == []
    assert client.get(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement/reports/R-0001"
    ).status_code == 404

    state = client.get(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement"
    ).json()
    assert state["conclusion_state"] == "no_report"
    assert state["latest_job"]["status"] == "failed"
    assert state["running_job"] is None


def test_unreadable_photo_reported(client):
    sid = new_section(client, "m4")
    gid = new_group(client, sid)
    f1 = upload_gray(client, gid, 80)
    f2 = upload_gray(client, gid, 80)
    activate(client, gid)
    add_anno(client, sid, "EXT-1", RECT_INSIDE)
    assert put_draft(client, sid, "EXT-1", gid, [
        (f1["image_id"], 0), (f2["image_id"], 10),
    ]).status_code == 200

    # 直接破坏落盘的第 2 张 PNG（上传校验挡不住事后损坏）
    db = client.app.state.db
    bad_path = db.image_path(sid, gid, f2["image_id"])
    bad_path.write_bytes(b"this is not a png file at all")

    job = run_job(client, sid, "EXT-1")
    assert job["status"] == "failed", job
    problems = job["error"]["problems"]
    assert len(problems) == 1
    assert problems[0]["photo_no"] == 2
    assert problems[0]["reason"] == "unreadable"
    assert client.get(
        f"/api/sections/{sid}/annotations/EXT-1/measurement/reports"
    ).json()["reports"] == []


# ---------------- 并发：改版 -> stale + 旧任务退回 + 报告不可变 ----------------

def test_stale_marks_conclusion_and_supersedes_inflight(slow_client):
    c = slow_client
    sid = new_section(c, "m5")
    gid = new_group(c, sid)
    f1 = upload_gray(c, gid, 20)  # 照片1
    f2 = upload_gray(c, gid, 20)  # 照片2
    activate(c, gid)
    add_anno(c, sid, "EXT-1", RECT_INSIDE)

    # 第一版资料：台角 25 与 115（折算同为 25），两张都最暗
    assert put_draft(c, sid, "EXT-1", gid, [
        (f1["image_id"], 25), (f2["image_id"], 115),
    ]).status_code == 200
    job1 = run_job(c, sid, "EXT-1")
    assert job1["status"] == "succeeded", job1
    report_no_1 = job1["report_no"]
    report1_before = c.get(
        f"/api/sections/{sid}/annotations/EXT-1/measurement/reports/{report_no_1}"
    ).json()
    assert report1_before["darkest_direction_degs"] == [25]
    assert report1_before["darkest_photo_nos"] == [1, 2]

    state = c.get(f"/api/sections/{sid}/annotations/EXT-1/measurement").json()
    assert state["conclusion_state"] == "current"
    assert state["revision"] == 1

    # 发起第二版生成（worker 有 0.5s 延迟），随即重复提交应复用同一 job
    r = c.post(f"/api/sections/{sid}/annotations/EXT-1/measurement/runs")
    assert r.status_code == 202
    old_job_id = r.json()["job_id"]
    r2 = c.post(f"/api/sections/{sid}/annotations/EXT-1/measurement/runs")
    assert r2.status_code == 202 and r2.json()["job_id"] == old_job_id

    # 生成期间改台角：照片1 25 -> 16（资料改版 revision 2）
    r = put_draft(c, sid, "EXT-1", gid, [
        (f1["image_id"], 16), (f2["image_id"], 115),
    ])
    assert r.status_code == 200 and r.json()["revision"] == 2

    old_job = wait_job(c, old_job_id)
    assert old_job["status"] == "superseded", old_job
    assert old_job["report_no"] is None  # 旧结果退回，未发布

    state = c.get(f"/api/sections/{sid}/annotations/EXT-1/measurement").json()
    assert state["conclusion_state"] == "stale"  # 旧结论标待重测
    assert state["latest_report"]["report_no"] == report_no_1

    # 按新资料重测：方向 16（照片1）与 25（照片2，115 mod 90）并列最暗
    new_job = run_job(c, sid, "EXT-1")
    assert new_job["status"] == "succeeded", new_job
    report_no_2 = new_job["report_no"]
    assert report_no_2 != report_no_1
    report2 = c.get(
        f"/api/sections/{sid}/annotations/EXT-1/measurement/reports/{report_no_2}"
    ).json()
    assert report2["input_revision"] == 2
    assert report2["darkest_direction_degs"] == [16, 25]
    assert report2["darkest_photo_nos"] == [1, 2]
    by_no = {p["photo_no"]: p for p in report2["photos"]}
    assert by_no[1]["stage_angle"] == 16 and by_no[1]["direction_deg"] == 16
    assert by_no[2]["stage_angle"] == 115 and by_no[2]["direction_deg"] == 25

    state = c.get(f"/api/sections/{sid}/annotations/EXT-1/measurement").json()
    assert state["conclusion_state"] == "current"
    assert state["latest_report"]["report_no"] == report_no_2

    # 旧报告按号仍可查到原数值 / 照片号 / 原始台角，且内容不变
    report1_after = c.get(
        f"/api/sections/{sid}/annotations/EXT-1/measurement/reports/{report_no_1}"
    ).json()
    assert report1_after == report1_before
    old_by_no = {p["photo_no"]: p for p in report1_after["photos"]}
    assert old_by_no[1]["stage_angle"] == 25   # 原始台角
    assert old_by_no[2]["stage_angle"] == 115
    assert report1_after["darkest_direction_degs"] == [25]

    listing = c.get(
        f"/api/sections/{sid}/annotations/EXT-1/measurement/reports"
    ).json()["reports"]
    assert [r["report_no"] for r in listing] == [report_no_2, report_no_1]


# ---------------- 校验与路径 ----------------

def test_draft_validation_and_error_paths(client):
    sid = new_section(client, "m6")
    g1 = new_group(client, sid)
    img_a = upload_gray(client, g1, 10)
    g2 = new_group(client, sid)
    img_b = upload_gray(client, g2, 10)
    activate(client, g1)
    add_anno(client, sid, "EXT-1", RECT_INSIDE)

    base = f"/api/sections/{sid}/annotations/EXT-1/measurement"

    # 尚未保存草稿时 GET 返回空状态（200，而非 404）
    r = client.get(base)
    assert r.status_code == 200, r.text
    empty_state = r.json()
    assert empty_state["has_draft"] is False
    assert empty_state["conclusion_state"] == "no_report"
    assert empty_state["latest_report"] is None

    # 照片不属于所声明图组
    r = put_draft(client, sid, "EXT-1", g1, [(img_b["image_id"], 0)])
    assert r.status_code == 422
    # 未知 image_id
    r = put_draft(client, sid, "EXT-1", g1, [("img_does_not_exist", 0)])
    assert r.status_code == 422
    # 空列表（pydantic）
    r = client.put(base, json={"group_id": g1, "photos": []})
    assert r.status_code == 422
    # 重复照片
    r = client.put(base, json={"group_id": g1, "photos": [
        {"image_id": img_a["image_id"], "stage_angle": 0},
        {"image_id": img_a["image_id"], "stage_angle": 10},
    ]})
    assert r.status_code == 422
    # 非整数台角
    r = client.put(base, json={"group_id": g1, "photos": [
        {"image_id": img_a["image_id"], "stage_angle": 25.5},
    ]})
    assert r.status_code == 422
    r = client.put(base, json={"group_id": g1, "photos": [
        {"image_id": img_a["image_id"], "stage_angle": "25"},
    ]})
    assert r.status_code == 422
    r = client.put(base, json={"group_id": g1, "photos": [
        {"image_id": img_a["image_id"], "stage_angle": True},
    ]})
    assert r.status_code == 422
    # 图组不存在 -> 404
    r = put_draft(client, sid, "EXT-1", "grp_nope", [(img_a["image_id"], 0)])
    assert r.status_code == 404
    # 圈注不存在 -> 404
    r = client.put(
        f"/api/sections/{sid}/annotations/NOPE/measurement",
        json={"group_id": g1, "photos": [{"image_id": img_a["image_id"], "stage_angle": 0}]},
    )
    assert r.status_code == 404
    assert client.get(f"/api/sections/{sid}/annotations/NOPE/measurement").status_code == 404

    # 无草稿直接生成 -> 409
    r = client.post(base + "/runs")
    assert r.status_code == 409

    # 任务 / 报告 404
    assert client.get("/api/measurement-jobs/job_nope").status_code == 404
    assert client.get(base + "/reports/R-9999").status_code == 404
    assert client.get(
        f"/api/sections/{sid}/annotations/NOPE/measurement/reports"
    ).status_code == 404


def test_docs_and_openapi_expose_measurement(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    assert "/api/sections/{section_id}/annotations/{annotation_no}/measurement" in paths
    assert "/api/measurement-jobs/{job_id}" in paths
    assert "/api/sections/{section_id}/annotations/{annotation_no}/measurement/reports/{report_no}" in paths
    assert "/api/sections/{section_id}/annotations/{annotation_no}/measurement/photos/{image_id}/crop" in paths


# ---------------- 持久化与启动恢复 ----------------

def test_reports_persist_across_app_restart(tmp_path):
    data_dir = str(tmp_path / "data")
    app1 = create_app(data_dir=data_dir)
    with TestClient(app1) as c1:
        sid = new_section(c1, "persist")
        gid = new_group(c1, sid)
        f1 = upload_gray(c1, gid, 64)
        activate(c1, gid)
        add_anno(c1, sid, "EXT-1", RECT_INSIDE)
        assert put_draft(c1, sid, "EXT-1", gid, [(f1["image_id"], 20)]).status_code == 200
        job = run_job(c1, sid, "EXT-1")
        assert job["status"] == "succeeded"
        report_no = job["report_no"]

    # 用同一数据目录重建服务（模拟 docker 容器重启 / 重新 up）
    app2 = create_app(data_dir=data_dir)
    with TestClient(app2) as c2:
        r = c2.get(
            f"/api/sections/persist/annotations/EXT-1/measurement/reports/{report_no}"
        )
        assert r.status_code == 200
        doc = r.json()
        assert doc["report_no"] == report_no
        assert doc["photos"][0]["stage_angle"] == 20
        state = c2.get("/api/sections/persist/annotations/EXT-1/measurement").json()
        assert state["conclusion_state"] == "current"
        assert state["latest_report"]["report_no"] == report_no


def test_recover_interrupted_jobs_on_startup(tmp_path):
    from app.db import Database

    db = Database(tmp_path / "d" / "petro.db", tmp_path / "d")
    db.create_section("s1")
    gid = db.create_group("s1")["group_id"]
    now = "2026-01-01T00:00:00+00:00"
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO measurement_sessions(section_id, annotation_no, group_id, "
            "draft_json, revision, created_at, updated_at) VALUES (?,?,?,?,1,?,?)",
            ("s1", "EXT-1", gid, "[]", now, now),
        )
        conn.execute(
            "INSERT INTO measurement_jobs(job_id, section_id, annotation_no, group_id, "
            "revision, snapshot_json, status, progress_done, progress_total, "
            "created_at, started_at) VALUES ('job_dead','s1','EXT-1',?,1,'[]',"
            "'running',0,1,?,?)",
            (gid, now, now),
        )
    n = db.recover_interrupted_jobs()
    assert n == 1
    job = db.get_job("job_dead")
    assert job["status"] == "failed"
    assert "重启" in job["error"]["message"]
