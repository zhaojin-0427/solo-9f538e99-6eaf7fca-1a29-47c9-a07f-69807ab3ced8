"""FastAPI 入口：薄片登记、整组换图、按圈注取图、正交偏光消光测量。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, HTTPException, Path as PathParam, UploadFile
from fastapi.responses import JSONResponse, Response

from . import imaging
from .db import CoverageError, Database
from .geometry import GeometryError, ImageFootprint, Rect
from .measurement import MeasurementRunner
from .schemas import (
    AnnotationOut,
    GroupOut,
    MeasurementDraftIn,
    MeasurementJobOut,
    MeasurementReportOut,
    MeasurementStateOut,
    RectIn,
    RectOut,
    SectionCreate,
)

DB_FILENAME = "petro.db"


def _default_data_dir() -> str:
    # 容器通过 PETRO_DATA_DIR=/data 覆盖；本地默认用工作目录下的 data/
    return os.environ.get("PETRO_DATA_DIR", os.path.join(os.getcwd(), "data"))


def _default_measure_delay() -> float:
    # 仅用于 /docs 演示与自测：任务开始前停留秒数，便于观察“生成期间改资料”。
    return float(os.environ.get("PETRO_MEASURE_DELAY", "0") or 0)


def create_app(data_dir: str | None = None, measure_delay: float | None = None) -> FastAPI:
    data_dir = data_dir or _default_data_dir()
    if measure_delay is None:
        measure_delay = _default_measure_delay()
    db = Database(db_path=os.path.join(data_dir, DB_FILENAME), data_dir=data_dir)
    runner = MeasurementRunner(db, delay=measure_delay)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 上次进程退出时可能有任务停在 running，统一标记中断
        db.recover_interrupted_jobs()
        app.state.db = db
        app.state.measurement_runner = runner
        yield

    app = FastAPI(
        title="薄片圈注取图与正交偏光测量服务",
        version="1.1.0",
        description=(
            "岩样薄片复拍后，学生凭讲义圈注号取同一矿物近照；教师可对圈注发起"
            "正交偏光消光方向测量：同图组、已对齐薄片坐标、曝光相同的照片逐张录入"
            "整数台角，按圈注规则裁图算灰度均值，台角 mod 90 折算后同方向等权平均，"
            "报告最暗方向与对应照片号，并列方向全部列出。\n\n"
            "图片元数据单位：坐标 μm，scale = μm/px，rotation 为顺时针 90 度倍数。\n\n"
            "测量为异步任务：PUT 草稿保存选片/台角，POST runs 获得 job_id 后轮询；"
            "资料一改，当前结论标记 stale（待重测），在途旧任务自动 superseded 退回；"
            "已发布报告按 report_no 永久可查原数值、照片号与原始台角。"
        ),
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.measurement_runner = runner

    # ---------- 异常映射 ----------

    @app.exception_handler(CoverageError)
    async def _coverage_handler(request, exc: CoverageError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": "存在无法由单张现用图盖全的圈注",
                "annotation_nos": exc.annotation_nos,
            },
        )

    @app.exception_handler(GeometryError)
    async def _geometry_handler(request, exc: GeometryError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    # ---------- 健康检查 ----------

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok", "data_dir": str(db.data_dir)}

    # ---------- 薄片 ----------

    @app.post("/api/sections", tags=["sections"], status_code=201)
    def create_section(body: SectionCreate):
        try:
            return db.create_section(body.section_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/sections", tags=["sections"])
    def list_sections():
        return db.list_sections()

    @app.get("/api/sections/{section_id}", tags=["sections"])
    def section_detail(section_id: str = PathParam(..., description="薄片 ID")):
        detail = db.get_section_detail(section_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="薄片不存在")
        return detail

    # ---------- 图组与图片 ----------

    @app.post(
        "/api/sections/{section_id}/groups",
        tags=["groups"], response_model=GroupOut, status_code=201,
    )
    def create_group(section_id: str):
        try:
            return db.create_group(section_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/groups/{group_id}", tags=["groups"])
    def get_group(group_id: str):
        group = db.get_group(group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="图组不存在")
        return dict(group)

    @app.get("/api/groups/{group_id}/images", tags=["groups"])
    def list_group_images(group_id: str):
        if db.get_group(group_id) is None:
            raise HTTPException(status_code=404, detail="图组不存在")
        images = db.list_images(group_id)
        for item in images:
            fp = ImageFootprint(
                x0=item["x0"], y0=item["y0"], scale=item["scale"],
                rotation=item["rotation"], width_px=item["width_px"],
                height_px=item["height_px"],
            ).rect
            item["footprint"] = fp.__dict__
        return images

    @app.post("/api/groups/{group_id}/images", tags=["groups"], status_code=201)
    async def upload_image(
        group_id: str,
        x0: float = Form(..., description="原图左上角薄片 X 坐标（μm）"),
        y0: float = Form(..., description="原图左上角薄片 Y 坐标（μm）"),
        scale: float = Form(..., gt=0, description="每像素微米数 μm/px"),
        rotation: int = Form(..., description="顺时针转正角度，仅 0/90/180/270"),
        file: UploadFile = File(..., description="PNG 图片"),
    ):
        group = db.get_group(group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="图组不存在")
        try:
            from .geometry import validate_rotation, validate_scale

            validate_rotation(rotation)
            validate_scale(scale)
        except GeometryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        png_bytes = await file.read()
        try:
            width, height = imaging.inspect_png(png_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            result = db.add_image(
                group_id, png_bytes, x0=x0, y0=y0, scale=scale,
                rotation=rotation, width_px=width, height_px=height,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        footprint = ImageFootprint(
            x0=x0, y0=y0, scale=scale, rotation=rotation,
            width_px=width, height_px=height,
        ).rect
        result.update(
            x0=x0, y0=y0, scale=scale, rotation=rotation,
            width_px=width, height_px=height, footprint=footprint.__dict__,
        )
        return result

    @app.post("/api/groups/{group_id}/activate", tags=["groups"])
    def activate_group(group_id: str):
        """整组换图：核对全部圈注；有盖不全的圈注则报圈注号并照用原组。"""
        try:
            return db.activate_group(group_id)
        except CoverageError:
            raise  # 交给 exception_handler，返回 422 + annotation_nos
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ---------- 圈注 ----------

    @app.post(
        "/api/sections/{section_id}/annotations",
        tags=["annotations"], response_model=AnnotationOut, status_code=201,
    )
    def add_annotation(section_id: str, body: RectIn):
        try:
            rect = Rect(body.x_min, body.y_min, body.x_max, body.y_max)
            row = db.add_annotation(section_id, body.annotation_no, rect)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CoverageError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return AnnotationOut(
            section_id=row["section_id"],
            annotation_no=row["annotation_no"],
            rect=RectOut(**row["rect"]),
            active_group_id=row["active_group_id"],
            covered_by_image_id=row["covered_by_image_id"],
        )

    @app.get("/api/sections/{section_id}/annotations", tags=["annotations"])
    def list_annotations(section_id: str):
        if db.get_section_detail(section_id) is None:
            raise HTTPException(status_code=404, detail="薄片不存在")
        return db.list_annotations(section_id)

    @app.get(
        "/api/sections/{section_id}/annotations/{annotation_no}/image",
        tags=["annotations"],
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_annotation_image(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(..., description="讲义圈注号"),
    ):
        try:
            anno, footprint, image_row, window = db.resolve_crop(section_id, annotation_no)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        png_path = db.image_path(section_id, image_row["group_id"], image_row["image_id"])
        if not png_path.exists():
            raise HTTPException(status_code=500, detail=f"图片文件丢失: {png_path.name}")
        png_bytes = png_path.read_bytes()
        crop_bytes = imaging.crop_png(png_bytes, image_row["rotation"], window)

        rect = footprint.rect
        headers = {
            "X-Annotation-No": annotation_no,
            "X-Image-Id": image_row["image_id"],
            "X-Group-Id": image_row["group_id"],
            "X-Scale-Um-Per-Px": str(image_row["scale"]),
            "X-Rotation": str(image_row["rotation"]),
            "X-Crop-Window-Px": ",".join(str(v) for v in window),
            "X-Image-Footprint-Um": (
                f"{rect.x_min},{rect.y_min},{rect.x_max},{rect.y_max}"
            ),
            "X-Annotation-Rect-Um": (
                f"{anno['x_min']},{anno['y_min']},{anno['x_max']},{anno['y_max']}"
            ),
        }
        filename = f"{section_id}_{annotation_no}.png"
        headers["Content-Disposition"] = f'inline; filename="{filename}"'
        return Response(content=crop_bytes, media_type="image/png", headers=headers)

    # ---------- 正交偏光消光测量 ----------

    @app.put(
        "/api/sections/{section_id}/annotations/{annotation_no}/measurement",
        tags=["measurement"], response_model=MeasurementStateOut,
        summary="保存测量草稿（选同组照片 + 逐张整数台角，整体替换）",
    )
    def put_measurement(
        section_id: str = PathParam(..., description="薄片 ID"),
        annotation_no: str = PathParam(..., description="讲义圈注号"),
        body: MeasurementDraftIn = ...,
    ):
        """换照片、改台角都走这里；每次保存 revision +1，

        已发布的当前结论随之标记为 stale（待重测），在途旧任务会自动退回。
        """
        if db.get_annotation(section_id, annotation_no) is None:
            raise HTTPException(status_code=404, detail=f"圈注 {annotation_no} 不存在")
        photos = [p.model_dump() for p in body.photos]
        try:
            db.save_measurement_draft(section_id, annotation_no, body.group_id, photos)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return db.measurement_state(section_id, annotation_no)

    @app.get(
        "/api/sections/{section_id}/annotations/{annotation_no}/measurement",
        tags=["measurement"], response_model=MeasurementStateOut,
        summary="查看测量状态：草稿、结论新旧、最近/在跑任务、最新报告",
    )
    def get_measurement(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(...),
    ):
        if db.get_annotation(section_id, annotation_no) is None:
            raise HTTPException(status_code=404, detail=f"圈注 {annotation_no} 不存在")
        state = db.measurement_state(section_id, annotation_no)
        if state is None:
            # 尚无草稿：返回空状态而不是 404，方便 /docs 先看结构再 PUT
            return MeasurementStateOut(
                section_id=section_id,
                annotation_no=annotation_no,
                has_draft=False,
                conclusion_state="no_report",
            )
        return state

    @app.post(
        "/api/sections/{section_id}/annotations/{annotation_no}/measurement/runs",
        tags=["measurement"], response_model=MeasurementJobOut, status_code=202,
        summary="按当前草稿异步生成测量报告（返回 job_id 供轮询）",
    )
    def start_measurement_run(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(...),
    ):
        if db.get_annotation(section_id, annotation_no) is None:
            raise HTTPException(status_code=404, detail=f"圈注 {annotation_no} 不存在")
        try:
            job, started_new = db.create_measurement_job(section_id, annotation_no)
        except KeyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if started_new:
            runner.launch(job["job_id"])
        return job

    @app.get(
        "/api/measurement-jobs/{job_id}",
        tags=["measurement"], response_model=MeasurementJobOut,
        summary="查询测量任务进度 / 结果（succeeded 带 report_no；failed 带问题照片号）",
    )
    def get_measurement_job(job_id: str = PathParam(..., description="任务 ID")):
        job = db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"测量任务 {job_id} 不存在")
        return job

    @app.get(
        "/api/sections/{section_id}/annotations/{annotation_no}/measurement/reports",
        tags=["measurement"],
        summary="列出该圈注已发布的全部测量报告（按号倒序）",
    )
    def list_measurement_reports(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(...),
    ):
        if db.get_annotation(section_id, annotation_no) is None:
            raise HTTPException(status_code=404, detail=f"圈注 {annotation_no} 不存在")
        return {
            "section_id": section_id,
            "annotation_no": annotation_no,
            "reports": db.list_measurement_reports(section_id, annotation_no),
        }

    @app.get(
        "/api/sections/{section_id}/annotations/{annotation_no}/measurement/reports/{report_no}",
        tags=["measurement"], response_model=MeasurementReportOut,
        summary="按报告号查不可变报告：原数值、照片号、原始台角、方向聚合与最暗方向",
    )
    def get_measurement_report(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(...),
        report_no: str = PathParam(..., description="报告号，如 R-0001"),
    ):
        report = db.get_measurement_report(report_no)
        if report is None or report.get("section_id") != section_id \
                or report.get("annotation_no") != annotation_no:
            raise HTTPException(status_code=404, detail=f"测量报告 {report_no} 不存在")
        return report

    @app.get(
        "/api/sections/{section_id}/annotations/{annotation_no}/measurement/photos/{image_id}/crop",
        tags=["measurement"],
        responses={200: {"content": {"image/png": {}}}},
        summary="取某张测量照片按本圈注规则裁出的 PNG（挑照片复核消光）",
    )
    def get_measurement_photo_crop(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(...),
        image_id: str = PathParam(..., description="报告 photos[].image_id"),
    ):
        """与测量计算完全相同的裁图路径：同一圈注矩形、向外取整窗口、转正裁剪。"""
        anno = db.get_annotation(section_id, annotation_no)
        if anno is None:
            raise HTTPException(status_code=404, detail=f"圈注 {annotation_no} 不存在")
        image_row = db.get_image_in_section(section_id, image_id)
        if image_row is None:
            raise HTTPException(status_code=404, detail=f"照片 {image_id} 不属于薄片 {section_id}")

        footprint = ImageFootprint(
            x0=image_row["x0"], y0=image_row["y0"], scale=image_row["scale"],
            rotation=image_row["rotation"], width_px=image_row["width_px"],
            height_px=image_row["height_px"],
        )
        target = Rect(anno["x_min"], anno["y_min"], anno["x_max"], anno["y_max"])
        if not footprint.covers(target):
            raise HTTPException(
                status_code=422,
                detail=f"照片号 {image_row['seq']} 的覆盖范围盖不全圈注 {annotation_no}，"
                       "无法按圈注裁图复核",
            )
        window = footprint.crop_pixel_window(target)
        png_path = db.image_path(section_id, image_row["group_id"], image_id)
        if not png_path.exists():
            raise HTTPException(status_code=500, detail=f"图片文件丢失: {png_path.name}")
        crop_bytes = imaging.crop_png(
            png_path.read_bytes(), image_row["rotation"], window,
        )
        headers = {
            "X-Annotation-No": annotation_no,
            "X-Image-Id": image_id,
            "X-Photo-No": str(image_row["seq"]),
            "X-Group-Id": image_row["group_id"],
            "X-Scale-Um-Per-Px": str(image_row["scale"]),
            "X-Rotation": str(image_row["rotation"]),
            "X-Crop-Window-Px": ",".join(str(v) for v in window),
        }
        filename = f"{section_id}_{annotation_no}_photo{image_row['seq']}.png"
        headers["Content-Disposition"] = f'inline; filename="{filename}"'
        return Response(content=crop_bytes, media_type="image/png", headers=headers)

    return app


app = create_app()
