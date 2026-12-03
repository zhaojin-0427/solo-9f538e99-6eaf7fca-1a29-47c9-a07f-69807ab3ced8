"""Pydantic 请求 / 响应模型。坐标单位均为 μm。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


class SectionCreate(BaseModel):
    section_id: str | None = Field(default=None, description="留空则自动生成")


class RectIn(BaseModel):
    annotation_no: str = Field(..., min_length=1, description="讲义圈注号，薄片内唯一")
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @field_validator("annotation_no")
    @classmethod
    def _strip_no(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("annotation_no 不能为空")
        return v

    @model_validator(mode="after")
    def _check_order(self) -> "RectIn":
        if self.x_max < self.x_min or self.y_max < self.y_min:
            raise ValueError("矩形要求 x_max >= x_min 且 y_max >= y_min")
        return self


class RectOut(BaseModel):
    x_min: float
    y_min: float
    x_max: float
    y_max: float


class AnnotationOut(BaseModel):
    section_id: str
    annotation_no: str
    rect: RectOut
    active_group_id: str
    covered_by_image_id: str | None


class GroupOut(BaseModel):
    group_id: str
    section_id: str
    status: str


class ImageOut(BaseModel):
    image_id: str
    group_id: str
    filename: str
    x0: float | None = None
    y0: float | None = None
    scale: float | None = None
    rotation: int | None = None
    width_px: int | None = None
    height_px: int | None = None
    footprint: RectOut | None = None


# ---------------- 正交偏光消光测量 ----------------

class MeasurePhotoIn(BaseModel):
    """一张待测照片及其录入的整数台角。"""

    image_id: str = Field(..., min_length=1, description="图组内图片 ID")
    stage_angle: int = Field(
        ..., description="整数台角（度，任意整数；服务端按 mod 90 折算到 [0,90)）",
    )

    @field_validator("image_id")
    @classmethod
    def _strip_image_id(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("image_id 不能为空")
        return v

    @field_validator("stage_angle", mode="before")
    @classmethod
    def _integer_angle(cls, v) -> int:
        # 台角必须是 JSON 整数：拒绝布尔、字符串、浮点（含 25.0 / 25.5）
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"台角必须是整数，收到 {v!r}")
        return v


class MeasurementDraftIn(BaseModel):
    """测量草稿：同一图组内的选片 + 逐张台角（整体替换）。"""

    group_id: str = Field(..., min_length=1, description="所有候选照片必须属于该图组")
    photos: list[MeasurePhotoIn] = Field(..., min_length=1)

    @field_validator("group_id")
    @classmethod
    def _strip_group_id(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("group_id 不能为空")
        return v

    @model_validator(mode="after")
    def _no_duplicate_photos(self) -> "MeasurementDraftIn":
        ids = [p.image_id for p in self.photos]
        if len(set(ids)) != len(ids):
            raise ValueError("同一张照片在测量列表中只能出现一次")
        return self


class MeasureDraftPhotoOut(BaseModel):
    image_id: str
    photo_no: int
    stage_angle: int


class MeasurePhotoOut(BaseModel):
    image_id: str
    photo_no: int
    stage_angle: int
    direction_deg: int
    gray_mean: float
    crop_window: list[int]
    crop_size: list[int]


class DirectionOut(BaseModel):
    direction_deg: int
    mean_gray: float
    photo_nos: list[int]
    image_ids: list[str]
    photos: list[MeasurePhotoOut]


class MeasurementReportOut(BaseModel):
    report_no: str
    engine: str
    section_id: str
    annotation_no: str
    group_id: str
    input_revision: int
    created_at: str
    angle_rule: str
    gray_rule: str
    equal_weight_rule: str
    tie_tolerance: float
    photos: list[MeasurePhotoOut]
    directions: list[DirectionOut]
    darkest_directions: list[DirectionOut]
    darkest_direction_degs: list[int]
    darkest_photo_nos: list[int]


class MeasurementJobOut(BaseModel):
    job_id: str
    section_id: str
    annotation_no: str
    group_id: str
    revision: int
    status: str
    progress_done: int
    progress_total: int
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    report_no: str | None = None
    error: dict | None = None


class MeasurementStateOut(BaseModel):
    section_id: str
    annotation_no: str
    has_draft: bool
    group_id: str | None = None
    group_status: str | None = None
    revision: int | None = None
    draft_photos: list[MeasureDraftPhotoOut] = []
    # no_report：从未发布；current：最新报告与草稿同 revision；stale：资料已改，待重测
    conclusion_state: str
    latest_report: MeasurementReportOut | None = None
    latest_job: MeasurementJobOut | None = None
    running_job: MeasurementJobOut | None = None


class MeasurementReportSummaryOut(BaseModel):
    report_no: str
    report_seq: int
    section_id: str
    annotation_no: str
    group_id: str
    input_revision: int
    engine: str
    created_at: str
    darkest_direction_degs: list[int]
    darkest_directions: list[dict]
