"""正交偏光消光方向测量的纯计算核心与后台任务执行器。

业务规则（对应任务要求）：

1. 测量对象是某张圈注 ``(section_id, annotation_no)``，候选照片必须来自
   **同一个图组**，且该组照片都已按几何元数据对齐到薄片坐标；选片时由教师
   保证它们曝光相同。
2. 每张照片逐张录入**整数台角** ``stage_angle``（度）。
3. 严格按既有圈注取图规则（``geometry.ImageFootprint.crop_pixel_window`` 的
   向外取整窗口 + ``imaging`` 转正裁剪）从每张照片裁出圈注区域，计算灰度均值。
   灰度定义：裁剪区转 PIL ``L`` 模式（Rec.601 亮度）后全部像素的算术平均。
4. 台角按正交偏光消光每 90° 重复的物理事实折算到 ``[0, 90)``：
   ``direction_deg = stage_angle % 90``（负角也得到非负折算角）。
5. 同一折算方向的多张照片**等权平均**（每张照片一个灰度均值，权重相同）。
6. 灰度均值最小的方向即最暗方向；均值差不超过 :data:`TIE_ABS_TOL` 的方向
   视为并列，全部返回。
7. 任一张选中照片盖不全圈注或 PNG 读不了，收集照片号后抛
   :class:`MeasurementUnavailable`，本次不出报告。

并发语义：草稿带单调 ``revision``；每次换照片 / 改台角都让 revision +1。
后台任务启动时快照当时的 revision 与选片；计算过程中与落库前两次核对，
若 revision 已变（或任务已被取代），旧任务标记 ``superseded`` 并退回结果，
绝不发布报告。已发布报告是不可变快照，按 ``report_no`` 永远可查原数值、
照片号与原始台角。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Sequence

from PIL import ImageStat

from . import imaging
from .geometry import ImageFootprint, Rect

ENGINE = "cross-polar-gray-mean-v1"

# 方向并列判定容差（灰阶，0..255）。8-bit 图像经 ImageStat 直方图求均值，
# 浮点误差远小于 1e-9；完全相同的受控灰度会得到精确相等的均值。
TIE_ABS_TOL = 1e-9

# 任务状态机
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"
JOB_SUPERSEDED = "superseded"
TERMINAL_JOB_STATUSES = (JOB_SUCCEEDED, JOB_FAILED, JOB_SUPERSEDED)

# 问题原因
PROBLEM_INCOMPLETE = "incomplete"      # 照片盖不全圈注
PROBLEM_UNREADABLE = "unreadable"    # PNG 损坏 / 解码 / 裁剪失败
PROBLEM_MISSING_FILE = "missing_file"  # 落盘文件缺失


class JobSuperseded(Exception):
    """任务生成期间草稿资料已变更，旧结果应退回。"""


class MeasurementUnavailable(Exception):
    """存在盖不全或读不了的照片；携带全部问题照片，本次不出报告。"""

    def __init__(self, problems: list[dict]):
        self.problems = problems
        nos = [p.get("photo_no") for p in problems]
        super().__init__(f"测量无法完成，问题照片号: {nos}")


def fold_stage_angle(stage_angle: int) -> int:
    """把任意整数台角折算到 0 <= deg < 90（Python 取模对负角同样非负）。"""
    return int(stage_angle) % 90


def crop_gray_mean(
    png_bytes: bytes, rotation: int, window: tuple[int, int, int, int]
) -> float:
    """按既有转正/裁剪规则裁出窗口，返回裁剪区灰度均值（0..255）。"""
    im = imaging.upright_image(png_bytes, rotation)
    cropped = im.crop(window)
    gray = cropped.convert("L")
    return float(ImageStat.Stat(gray).mean[0])


@dataclass(frozen=True)
class PhotoInput:
    """一张待测量照片的运行时输入。"""

    image_id: str
    photo_no: int  # 图组内上传序号 seq，即面向教师的“照片号”
    stage_angle: int  # 录入的原始整数台角
    footprint: ImageFootprint
    png_bytes: bytes | None = None
    read_error: str | None = None  # 文件缺失/读取失败时的原因


@dataclass(frozen=True)
class PhotoResult:
    image_id: str
    photo_no: int
    stage_angle: int
    direction_deg: int
    gray_mean: float
    crop_window: tuple[int, int, int, int]
    crop_width: int
    crop_height: int

    def to_dict(self) -> dict:
        return {
            "image_id": self.image_id,
            "photo_no": self.photo_no,
            "stage_angle": self.stage_angle,
            "direction_deg": self.direction_deg,
            "gray_mean": round(self.gray_mean, 6),
            "crop_window": list(self.crop_window),
            "crop_size": [self.crop_width, self.crop_height],
        }


def _problem(
    photo: PhotoInput, reason: str, detail: str,
) -> dict:
    return {
        "photo_no": photo.photo_no,
        "image_id": photo.image_id,
        "reason": reason,
        "detail": detail,
    }


def evaluate_photos(
    rect: Rect,
    photos: Sequence[PhotoInput],
    *,
    on_progress: Callable[[int, int], None] | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> list[PhotoResult]:
    """逐张按圈注规则裁图并计算灰度均值。

    任何一张照片盖不全 / 读不了都会收集到 problems 并在最后抛出
    :class:`MeasurementUnavailable`（即使其余照片已算出也不产出报告）。
    """
    total = len(photos)
    results: list[PhotoResult] = []
    problems: list[dict] = []
    done = 0

    for photo in photos:
        if should_abort is not None and should_abort():
            raise JobSuperseded("生成期间测量资料已变更，旧任务中止")
        try:
            if photo.read_error is not None:
                problems.append(_problem(photo, PROBLEM_UNREADABLE, photo.read_error))
            elif photo.png_bytes is None:
                problems.append(_problem(
                    photo, PROBLEM_MISSING_FILE, "图片文件不存在或未能读取字节",
                ))
            elif not photo.footprint.covers(rect):
                problems.append(_problem(
                    photo,
                    PROBLEM_INCOMPLETE,
                    f"照片转正后覆盖 {photo.footprint.rect.__dict__}，"
                    f"不能整块盖全圈注 {rect.__dict__}",
                ))
            else:
                window = photo.footprint.crop_pixel_window(rect)
                mean = crop_gray_mean(
                    photo.png_bytes, photo.footprint.rotation, window,
                )
                results.append(PhotoResult(
                    image_id=photo.image_id,
                    photo_no=photo.photo_no,
                    stage_angle=int(photo.stage_angle),
                    direction_deg=fold_stage_angle(photo.stage_angle),
                    gray_mean=mean,
                    crop_window=window,
                    crop_width=window[2] - window[0],
                    crop_height=window[3] - window[1],
                ))
        except JobSuperseded:
            raise
        except Exception as exc:  # 解码 / 裁剪等任何失败都归为“读不了”
            problems.append(_problem(
                photo, PROBLEM_UNREADABLE, f"PNG 读取或灰度计算失败: {exc}",
            ))
        finally:
            done += 1
            if on_progress is not None:
                on_progress(done, total)

    if problems:
        raise MeasurementUnavailable(problems)
    return results


def aggregate_directions(results: Sequence[PhotoResult]) -> dict:
    """按折算方向分组，组内照片等权平均，找出最暗方向（含并列）。"""
    buckets: dict[int, list[PhotoResult]] = {}
    for item in results:
        buckets.setdefault(item.direction_deg, []).append(item)

    directions: list[dict] = []
    for deg in sorted(buckets):
        members = buckets[deg]
        mean_gray = sum(item.gray_mean for item in members) / len(members)
        directions.append({
            "direction_deg": deg,
            "mean_gray": mean_gray,
            "photos": members,
            "photo_nos": [m.photo_no for m in members],
            "image_ids": [m.image_id for m in members],
        })

    darkest_mean = min(d["mean_gray"] for d in directions)
    darkest = [
        d for d in directions
        if abs(d["mean_gray"] - darkest_mean) <= TIE_ABS_TOL
    ]
    return {
        "directions": directions,
        "darkest_directions": darkest,
        "darkest_mean": darkest_mean,
    }


def direction_to_dict(direction: dict) -> dict:
    return {
        "direction_deg": direction["direction_deg"],
        "mean_gray": round(direction["mean_gray"], 6),
        "photo_nos": list(direction["photo_nos"]),
        "image_ids": list(direction["image_ids"]),
        "photos": [p.to_dict() for p in direction["photos"]],
    }


def build_report_document(
    *,
    section_id: str,
    annotation_no: str,
    group_id: str,
    input_revision: int,
    results: Sequence[PhotoResult],
    aggregated: dict,
    created_at: str | None = None,
) -> dict:
    """组装不可变报告文档（report_no 由持久层分配后回填）。"""
    darkest = aggregated["darkest_directions"]
    return {
        "engine": ENGINE,
        "section_id": section_id,
        "annotation_no": annotation_no,
        "group_id": group_id,
        "input_revision": int(input_revision),
        "created_at": created_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "angle_rule": "direction_deg = stage_angle mod 90，取值 0 <= direction_deg < 90",
        "gray_rule": "按圈注既有向外取整规则从每张照片裁图，裁剪区转 L(Rec.601) 后像素灰度算术平均",
        "equal_weight_rule": "同一折算方向内每张照片的灰度均值等权平均",
        "tie_tolerance": TIE_ABS_TOL,
        "photos": [p.to_dict() for p in results],
        "directions": [direction_to_dict(d) for d in aggregated["directions"]],
        "darkest_directions": [direction_to_dict(d) for d in darkest],
        "darkest_direction_degs": [d["direction_deg"] for d in darkest],
        "darkest_photo_nos": sorted({
            no for d in darkest for no in d["photo_nos"]
        }),
    }


class MeasurementRunner:
    """后台执行测量任务；每个 job 一个守护线程，进程内调度。

    单容器 / 单 uvicorn worker 部署下足够；任务状态与报告都落 SQLite，
    线程只负责读图与计算，结束时用 revision CAS 决定发布还是退回。
    """

    def __init__(self, db, delay: float = 0.0):
        self.db = db
        # 仅用于演示 / 测试：让任务在开始计算前停留若干秒，
        # 以便人工或测试在“生成期间”换照片、改台角。生产默认 0。
        self.delay = max(0.0, float(delay))

    def launch(self, job_id: str) -> None:
        thread = threading.Thread(
            target=self._safe_run,
            args=(job_id,),
            name=f"measurement-{job_id[:16]}",
            daemon=True,
        )
        thread.start()

    def _safe_run(self, job_id: str) -> None:
        try:
            self._run(job_id)
        except Exception as exc:  # 兜底：线程异常不能静默丢失
            try:
                self.db.complete_job_failure(
                    job_id,
                    {"message": f"测量任务内部错误: {exc!r}"},
                )
            except Exception:
                pass

    def _run(self, job_id: str) -> None:
        job = self.db.get_job_raw(job_id)
        if job is None or job["status"] != JOB_RUNNING:
            return

        if self.delay > 0:
            time.sleep(self.delay)
            if not self.db.job_is_current(job_id):
                self.db.mark_job_superseded(
                    job_id, "生成等待期间测量资料已变更，旧结果退回",
                )
                return

        snapshot = json.loads(job["snapshot_json"])
        section_id = job["section_id"]
        annotation_no = job["annotation_no"]
        group_id = job["group_id"]
        revision = job["revision"]

        anno = self.db.get_annotation(section_id, annotation_no)
        if anno is None:
            self.db.complete_job_failure(
                job_id, {"message": f"圈注 {annotation_no} 不存在"},
            )
            return
        rect = Rect(
            anno["x_min"], anno["y_min"], anno["x_max"], anno["y_max"],
        )

        img_rows = self.db.list_images(group_id)
        images_by_id = {row["image_id"]: row for row in img_rows}

        photo_inputs: list[PhotoInput] = []
        for item in snapshot:
            image_id = item["image_id"]
            row = images_by_id.get(image_id)
            if row is None:
                photo_inputs.append(PhotoInput(
                    image_id=image_id,
                    photo_no=int(item.get("photo_no", 0)),
                    stage_angle=int(item["stage_angle"]),
                    footprint=ImageFootprint(0, 0, 1.0, 0, 1, 1),
                    png_bytes=None,
                    read_error=f"图片 {image_id} 不在图组 {group_id} 中",
                ))
                continue
            footprint = ImageFootprint(
                x0=row["x0"], y0=row["y0"], scale=row["scale"],
                rotation=row["rotation"], width_px=row["width_px"],
                height_px=row["height_px"],
            )
            png_path = self.db.image_path(section_id, group_id, image_id)
            try:
                png_bytes = png_path.read_bytes()
                read_error = None
            except OSError as exc:
                png_bytes = None
                read_error = f"图片文件读取失败: {exc}"
            photo_inputs.append(PhotoInput(
                image_id=image_id,
                photo_no=int(row["seq"]),
                stage_angle=int(item["stage_angle"]),
                footprint=footprint,
                png_bytes=png_bytes,
                read_error=read_error,
            ))

        def _progress(done: int, total: int) -> None:
            self.db.update_job_progress(job_id, done, total)

        def _abort() -> bool:
            return not self.db.job_is_current(job_id)

        try:
            results = evaluate_photos(
                rect, photo_inputs,
                on_progress=_progress, should_abort=_abort,
            )
        except JobSuperseded:
            self.db.mark_job_superseded(
                job_id, "生成期间测量资料已变更，旧结果退回",
            )
            return
        except MeasurementUnavailable as exc:
            self.db.complete_job_failure(job_id, {
                "message": "存在盖不全或读不了的照片，本次不出报告",
                "problems": exc.problems,
            })
            return

        aggregated = aggregate_directions(results)
        document = build_report_document(
            section_id=section_id,
            annotation_no=annotation_no,
            group_id=group_id,
            input_revision=revision,
            results=results,
            aggregated=aggregated,
        )
        report_no = self.db.complete_job_success(job_id, document)
        if report_no is None:
            # 落库 CAS 失败：任务期间草稿已改版，结果已被退回。
            return
