#!/usr/bin/env python3
"""正交偏光测量端到端冒烟：用真实 HTTP 复刻 /docs 的完整演示流程。

流程：
  1. 生成/读取 demo-images/measure/meas_manifest.json（受控灰度演示图）
  2. 建薄片 meas-demo、M/T/BAD 三个图组并上传全部照片、启用 M 组
  3. 登记 EXT-01 / EXT-TIE / EXT-BAD 三个圈注（均由 active 的 M 组盖全）
  4. EXT-01：11 张台角序列 -> 报告最暗方向 25°、照片号 [4,11]
  5. EXT-TIE：两方向等灰度并列 -> 报告 [12°, 57°]、照片号 [1,2]
  6. EXT-BAD：BAD 组含盖不全照片 -> 任务 failed 且点名照片号 2，无报告
  7. 换帧（m_025 -> m_25_retake #12）并改台角（25 -> 24）：
     状态变 stale -> 重测 -> 新报告 [24°,25°]、照片号 [11,12]；
     旧报告 R-0001 按号仍可查且原数值/原台角不变
  8. /docs 与 openapi.json 暴露 measurement 接口

用法:
    python3 scripts/smoke_measure.py [BASE_URL] [IMG_DIR]
默认 BASE=http://127.0.0.1:8013，IMG_DIR=demo-images/measure（相对仓库根）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "BASE", "http://127.0.0.1:8013",
)
IMG_DIR = Path(sys.argv[2]) if len(sys.argv) > 2 else REPO_ROOT / "demo-images" / "measure"

pass_count = 0
fail_count = 0


def check(cond: bool, label: str, detail: object = "") -> None:
    global pass_count, fail_count
    if cond:
        pass_count += 1
        print(f"  OK: {label}")
    else:
        fail_count += 1
        print(f"  FAIL: {label} -> {detail}")


def request(method: str, path: str, body=None, files=None, data=None):
    url = BASE.rstrip("/") + path
    headers = {}
    payload = None
    if files is not None:
        # 简易 multipart：字段 + 单文件
        boundary = "----smokemeasure7f3a9c"
        lines = []
        for key, value in (data or {}).items():
            lines.append(f"--{boundary}".encode())
            lines.append(
                f'Content-Disposition: form-data; name="{key}"'.encode())
            lines.append(b"")
            lines.append(str(value).encode())
        for key, (filename, content, ctype) in files.items():
            lines.append(f"--{boundary}".encode())
            lines.append(
                f'Content-Disposition: form-data; name="{key}"; '
                f'filename="{filename}"'.encode())
            lines.append(f"Content-Type: {ctype}".encode())
            lines.append(b"")
            lines.append(content)
        lines.append(f"--{boundary}--".encode())
        lines.append(b"")
        payload = b"\r\n".join(lines)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = raw[:200]
    return status, parsed


def get_raw(path: str):
    """GET 二进制响应，返回 (status, headers(HTTPMessage), bytes)。"""
    req = urllib.request.Request(BASE.rstrip("/") + path, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def wait_job(job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        status, job = request("GET", f"/api/measurement-jobs/{job_id}")
        assert status == 200, (status, job)
        last = job
        if job["status"] in ("succeeded", "failed", "superseded"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} 超时: {last}")


def post_run(sid: str, no: str) -> dict:
    status, job = request("POST", f"/api/sections/{sid}/annotations/{no}/measurement/runs")
    check(status == 202, f"发起测量 {no} -> 202", (status, job))
    return wait_job(job["job_id"])


def main() -> int:
    manifest_path = IMG_DIR / "meas_manifest.json"
    if not manifest_path.exists():
        print(f"== 清单不存在，先生成演示图到 {IMG_DIR} ==")
        subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "gen_measure_demo.py"), str(IMG_DIR)],
            check=True,
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sid = manifest["section_id"]

    print(f"== 0. 健康检查与 /docs（{BASE}）==")
    status, health = request("GET", "/health")
    check(status == 200 and health.get("status") == "ok", "健康检查 200", (status, health))
    status, _ = request("GET", "/docs")
    check(status == 200, "/docs 可访问", status)
    status, spec = request("GET", "/openapi.json")
    check(status == 200 and "/api/measurement-jobs/{job_id}" in spec["paths"],
          "openapi 含 measurement 路由", status)

    print("== 1. 建薄片 ==")
    status, body = request("POST", "/api/sections", {"section_id": sid})
    check(status == 201, f"建薄片 {sid} -> 201", (status, body))

    print("== 2. 建 M/T/BAD 图组并上传照片 ==")
    group_ids: dict[str, str] = {}
    image_ids: dict[str, dict[str, str]] = {}  # group_key -> {filename: image_id}
    for group in manifest["groups"]:
        key = group["key"]
        status, g = request("POST", f"/api/sections/{sid}/groups")
        check(status == 201, f"建图组 {key} -> 201", (status, g))
        gid = g["group_id"]
        group_ids[key] = gid
        image_ids[key] = {}
        for meta in group["images"]:
            png_path = IMG_DIR / meta["file"]
            check(png_path.exists(), f"演示图存在 {meta['file']}", png_path)
            png_bytes = png_path.read_bytes()
            status, up = request(
                "POST",
                f"/api/groups/{gid}/images",
                files={"file": (meta["file"], png_bytes, "image/png")},
                data={
                    "x0": meta["x0"], "y0": meta["y0"],
                    "scale": meta["scale"], "rotation": meta["rotation"],
                },
            )
            check(status == 201, f"上传 {key}/{meta['file']} -> 201", (status, up))
            image_ids[key][meta["file"]] = up["image_id"]

    print("== 3. 启用 M 组并登记三个圈注 ==")
    status, act = request("POST", f"/api/groups/{group_ids['M']}/activate")
    check(status == 200 and act.get("switched") is True, "启用 M 组", (status, act))
    for anno in manifest["annotations"]:
        payload = {k: anno[k] for k in
                   ("annotation_no", "x_min", "y_min", "x_max", "y_max")}
        status, body = request(
            "POST", f"/api/sections/{sid}/annotations", payload)
        check(status == 201, f"登记圈注 {anno['annotation_no']} -> 201", (status, body))

    print("== 4. EXT-01 首次测量（11 张台角序列）==")
    plan1 = next(p for p in manifest["plans"] if p["annotation_no"] == "EXT-01")
    gid_m = group_ids["M"]
    photos1 = [
        {"image_id": image_ids["M"][fname], "stage_angle": angle}
        for fname, angle in plan1["photos"]
    ]
    status, state = request(
        "PUT", f"/api/sections/{sid}/annotations/EXT-01/measurement",
        {"group_id": gid_m, "photos": photos1},
    )
    check(status == 200 and state["revision"] == 1, "保存 EXT-01 草稿 rev1",
          (status, state))
    job1 = post_run(sid, "EXT-01")
    check(job1["status"] == "succeeded", "EXT-01 任务成功", job1)
    report_no_1 = job1.get("report_no")
    check(bool(report_no_1), "生成报告号", job1)
    status, report1 = request(
        "GET", f"/api/sections/{sid}/annotations/EXT-01/measurement/reports/{report_no_1}")
    check(status == 200, f"按号查报告 {report_no_1}", status)
    exp1 = plan1["expect"]
    check(report1["darkest_direction_degs"] == exp1["darkest_direction_degs"],
          f"EXT-01 最暗方向 {exp1['darkest_direction_degs']}",
          report1["darkest_direction_degs"])
    check(report1["darkest_photo_nos"] == exp1["darkest_photo_nos"],
          f"EXT-01 对应照片号 {exp1['darkest_photo_nos']}",
          report1["darkest_photo_nos"])
    d25 = next(d for d in report1["directions"] if d["direction_deg"] == 25)
    check(abs(d25["mean_gray"] - exp1["direction_25_mean_gray"]) < 1e-6,
          f"25° 方向等权均值 = {exp1['direction_25_mean_gray']}", d25["mean_gray"])
    print("  --- EXT-01 报告摘要 ---")
    print("  " + json.dumps({
        "report_no": report1["report_no"],
        "darkest_direction_degs": report1["darkest_direction_degs"],
        "darkest_photo_nos": report1["darkest_photo_nos"],
        "directions": [
            {"deg": d["direction_deg"], "mean": d["mean_gray"], "photos": d["photo_nos"]}
            for d in report1["directions"]
        ],
    }, ensure_ascii=False))

    # 挑最暗照片 #4 走复核裁图端点（与测量同一裁图路径）
    p4 = next(p for p in report1["photos"] if p["photo_no"] == 4)
    cstatus, cheaders, cpng = get_raw(
        f"/api/sections/{sid}/annotations/EXT-01/measurement"
        f"/photos/{p4['image_id']}/crop")
    check(cstatus == 200 and cpng.startswith(b"\x89PNG\r\n\x1a\n"),
          "最暗照片 #4 复核裁图返回 PNG", cstatus)
    check(cheaders.get("X-Photo-No") == "4", "复核裁图响应头 X-Photo-No=4",
          cheaders.get("X-Photo-No"))
    check(cheaders.get("X-Crop-Window-Px") == "200,200,300,300",
          "EXT-01/M 组复核裁图窗口 200,200,300,300",
          cheaders.get("X-Crop-Window-Px"))

    print("== 5. EXT-TIE 并列最暗 ==")
    plan_t = next(p for p in manifest["plans"] if p["annotation_no"] == "EXT-TIE")
    photos_t = [
        {"image_id": image_ids["T"][fname], "stage_angle": angle}
        for fname, angle in plan_t["photos"]
    ]
    status, _ = request(
        "PUT", f"/api/sections/{sid}/annotations/EXT-TIE/measurement",
        {"group_id": group_ids["T"], "photos": photos_t})
    check(status == 200, "保存 EXT-TIE 草稿", status)
    job_t = post_run(sid, "EXT-TIE")
    check(job_t["status"] == "succeeded", "EXT-TIE 任务成功", job_t)
    _, report_t = request(
        "GET",
        f"/api/sections/{sid}/annotations/EXT-TIE/measurement/reports/{job_t['report_no']}")
    exp_t = plan_t["expect"]
    check(report_t["darkest_direction_degs"] == exp_t["darkest_direction_degs"],
          f"EXT-TIE 并列方向 {exp_t['darkest_direction_degs']}",
          report_t["darkest_direction_degs"])
    check(report_t["darkest_photo_nos"] == exp_t["darkest_photo_nos"],
          f"EXT-TIE 并列照片号 {exp_t['darkest_photo_nos']}",
          report_t["darkest_photo_nos"])

    print("== 6. EXT-BAD 盖不全：点名照片号且不出报告 ==")
    plan_b = next(p for p in manifest["plans"] if p["annotation_no"] == "EXT-BAD")
    photos_b = [
        {"image_id": image_ids["BAD"][fname], "stage_angle": angle}
        for fname, angle in plan_b["photos"]
    ]
    status, _ = request(
        "PUT", f"/api/sections/{sid}/annotations/EXT-BAD/measurement",
        {"group_id": group_ids["BAD"], "photos": photos_b})
    check(status == 200, "保存 EXT-BAD 草稿", status)
    status, run_resp = request(
        "POST", f"/api/sections/{sid}/annotations/EXT-BAD/measurement/runs")
    job_b = wait_job(run_resp["job_id"])
    check(job_b["status"] == "failed", "EXT-BAD 任务 failed", job_b["status"])
    problems = (job_b.get("error") or {}).get("problems", [])
    bad_nos = sorted(p["photo_no"] for p in problems)
    check(bad_nos == plan_b["expect_failed_photo_nos"],
          f"问题照片号 {plan_b['expect_failed_photo_nos']}", bad_nos)
    check(all(p["reason"] == plan_b["expect_failure_reason"] for p in problems),
          "问题原因为盖不全 incomplete", problems)
    status_c, _, _ = get_raw(
        f"/api/sections/{sid}/annotations/EXT-BAD/measurement"
        f"/photos/{image_ids['BAD']['bad_partial.png']}/crop")
    check(status_c == 422, "盖不全照片的复核裁图同样 422", status_c)
    status, listing_b = request(
        "GET", f"/api/sections/{sid}/annotations/EXT-BAD/measurement/reports")
    check(listing_b["reports"] == [], "EXT-BAD 没有发布报告", listing_b)
    print("  问题明细: " + json.dumps(problems, ensure_ascii=False))

    print("== 7. 换帧 + 改台角后的重测与历史报告不可变 ==")
    retest = manifest["retest"]
    new_photo_files = [
        [fname, angle] for fname, angle in plan1["photos"]
        if fname != retest["remove_file"]
    ]
    new_photo_files.append([retest["add_file"], retest["add_stage_angle"]])
    photos_r = [
        {"image_id": image_ids["M"][fname], "stage_angle": angle}
        for fname, angle in new_photo_files
    ]
    status, state_r = request(
        "PUT", f"/api/sections/{sid}/annotations/EXT-01/measurement",
        {"group_id": gid_m, "photos": photos_r})
    check(status == 200 and state_r["revision"] == 2,
          "换帧/改角后草稿 revision=2", (status, state_r.get("revision")))
    check(state_r["conclusion_state"] == "stale",
          "旧结论标记 stale（待重测）", state_r["conclusion_state"])

    job_r = post_run(sid, "EXT-01")
    check(job_r["status"] == "succeeded", "重测任务成功", job_r)
    report_no_2 = job_r["report_no"]
    check(report_no_2 != report_no_1, "重测生成新报告号", (report_no_1, report_no_2))
    _, report2 = request(
        "GET", f"/api/sections/{sid}/annotations/EXT-01/measurement/reports/{report_no_2}")
    exp_r = retest["expect"]
    check(report2["darkest_direction_degs"] == exp_r["darkest_direction_degs"],
          f"重测最暗方向 {exp_r['darkest_direction_degs']}",
          report2["darkest_direction_degs"])
    check(report2["darkest_photo_nos"] == exp_r["darkest_photo_nos"],
          f"重测照片号 {exp_r['darkest_photo_nos']}",
          report2["darkest_photo_nos"])
    by_no = {p["photo_no"]: p for p in report2["photos"]}
    check(12 in by_no and by_no[12]["stage_angle"] == retest["add_stage_angle"],
          "新帧照片号 12 携带新台角 24", by_no.get(12))

    # 旧报告原样可查
    status, old_again = request(
        "GET", f"/api/sections/{sid}/annotations/EXT-01/measurement/reports/{report_no_1}")
    check(status == 200, f"旧报告 {report_no_1} 仍可按号查询", status)
    old_by_no = {p["photo_no"]: p for p in old_again["photos"]}
    check(old_again["darkest_direction_degs"] == [25],
          "旧报告结论保持 25°", old_again["darkest_direction_degs"])
    check(old_by_no[4]["stage_angle"] == 25 and old_by_no[4]["image_id"]
          == image_ids["M"]["m_025.png"],
          "旧报告保留原照片号 4 / 原台角 25 / 原 image_id",
          old_by_no.get(4))
    check(12 not in old_by_no, "旧报告不含换入的新帧", sorted(old_by_no))

    status, listing = request(
        "GET", f"/api/sections/{sid}/annotations/EXT-01/measurement/reports")
    nos = [r["report_no"] for r in listing["reports"]]
    check(nos == [report_no_2, report_no_1],
          "EXT-01 报告列表按新到旧含两份", nos)

    state_final_status, state_final = request(
        "GET", f"/api/sections/{sid}/annotations/EXT-01/measurement")
    check(state_final["conclusion_state"] == "current",
          "重测后结论恢复 current", state_final["conclusion_state"])

    print()
    print(f"PASS={pass_count} FAIL={fail_count}")
    print(f"服务: {BASE}  /docs: {BASE}/docs")
    return 1 if fail_count else 0


if __name__ == "__main__":
    sys.exit(main())
