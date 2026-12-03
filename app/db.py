"""SQLite 持久层：薄片、图组（staging/active/retired）、图片、圈注、测量。"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .geometry import GeometryError, ImageFootprint, Rect, validate_rotation, validate_scale
from .measurement import (
    JOB_RUNNING,
    JOB_SUCCEEDED,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sections (
    section_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS groups (
    group_id   TEXT PRIMARY KEY,
    section_id TEXT NOT NULL REFERENCES sections(section_id),
    status     TEXT NOT NULL CHECK (status IN ('staging', 'active', 'retired')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    image_id   TEXT PRIMARY KEY,
    group_id   TEXT NOT NULL REFERENCES groups(group_id),
    section_id TEXT NOT NULL,
    filename   TEXT NOT NULL,
    x0         REAL NOT NULL,
    y0         REAL NOT NULL,
    scale      REAL NOT NULL,
    rotation   INTEGER NOT NULL,
    width_px   INTEGER NOT NULL,
    height_px  INTEGER NOT NULL,
    seq        INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS annotations (
    section_id    TEXT NOT NULL REFERENCES sections(section_id),
    annotation_no TEXT NOT NULL,
    x_min         REAL NOT NULL,
    y_min         REAL NOT NULL,
    x_max         REAL NOT NULL,
    y_max         REAL NOT NULL,
    group_id      TEXT NOT NULL,
    image_id      TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (section_id, annotation_no)
);
-- 测量草稿：每个圈注一份当前选片 + 台角；revision 每次资料修改单调 +1。
CREATE TABLE IF NOT EXISTS measurement_sessions (
    section_id     TEXT NOT NULL,
    annotation_no  TEXT NOT NULL,
    group_id       TEXT NOT NULL,
    draft_json     TEXT NOT NULL,
    revision       INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (section_id, annotation_no)
);
-- 测量任务：一次生成尝试，启动时快照 revision 与选片；状态机
-- running -> succeeded / failed / superseded（资料改版后旧任务退回）。
CREATE TABLE IF NOT EXISTS measurement_jobs (
    job_id         TEXT PRIMARY KEY,
    section_id     TEXT NOT NULL,
    annotation_no  TEXT NOT NULL,
    group_id       TEXT NOT NULL,
    revision       INTEGER NOT NULL,
    snapshot_json  TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','superseded')),
    progress_done  INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    error_json     TEXT,
    report_no      TEXT,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_measurement_jobs_session
    ON measurement_jobs(section_id, annotation_no, created_at);
-- 已发布报告：不可变快照，report_no 全局按序 R-0001 ...，按号永远可查。
CREATE TABLE IF NOT EXISTS measurement_reports (
    report_no      TEXT PRIMARY KEY,
    report_seq     INTEGER NOT NULL UNIQUE,
    section_id     TEXT NOT NULL,
    annotation_no  TEXT NOT NULL,
    group_id       TEXT NOT NULL,
    input_revision INTEGER NOT NULL,
    engine         TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    report_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_measurement_reports_session
    ON measurement_reports(section_id, annotation_no, report_seq);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class CoverageError(Exception):
    """启用新图组时存在无法由单张新图裁全的圈注。"""

    def __init__(self, annotation_nos: list[str]):
        self.annotation_nos = annotation_nos
        super().__init__(f"以下圈注无法由单张新图盖全: {annotation_nos}")


class Database:
    def __init__(self, db_path: str | Path, data_dir: str | Path):
        self.db_path = Path(db_path)
        self.data_dir = Path(data_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    # ---------- 薄片 ----------

    def create_section(self, section_id: str | None) -> dict:
        with self._connect() as conn:
            if section_id is None:
                section_id = new_id("sec")
            try:
                conn.execute(
                    "INSERT INTO sections(section_id, created_at) VALUES (?, ?)",
                    (section_id, _now()),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"薄片 {section_id} 已存在") from exc
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / section_id).mkdir(exist_ok=True)
        return {"section_id": section_id}

    def list_sections(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT section_id, created_at FROM sections ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def get_section_detail(self, section_id: str) -> dict | None:
        with self._connect() as conn:
            sec = conn.execute(
                "SELECT section_id, created_at FROM sections WHERE section_id = ?",
                (section_id,),
            ).fetchone()
            if sec is None:
                return None
            groups = conn.execute(
                "SELECT group_id, status, created_at FROM groups WHERE section_id = ? ORDER BY created_at",
                (section_id,),
            ).fetchall()
            annos = conn.execute(
                "SELECT annotation_no, x_min, y_min, x_max, y_max, group_id, image_id "
                "FROM annotations WHERE section_id = ? ORDER BY annotation_no",
                (section_id,),
            ).fetchall()
        return {
            "section_id": sec["section_id"],
            "created_at": sec["created_at"],
            "groups": [dict(r) for r in groups],
            "active_group_id": next((r["group_id"] for r in groups if r["status"] == "active"), None),
            "annotations": [dict(r) for r in annos],
        }

    # ---------- 图组 ----------

    def create_group(self, section_id: str) -> dict:
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sections WHERE section_id = ?", (section_id,)
            ).fetchone()
            if exists is None:
                raise KeyError(f"薄片 {section_id} 不存在")
            group_id = new_id("grp")
            conn.execute(
                "INSERT INTO groups(group_id, section_id, status, created_at) VALUES (?, ?, 'staging', ?)",
                (group_id, section_id, _now()),
            )
        (self.data_dir / section_id / group_id).mkdir(parents=True, exist_ok=True)
        return {"group_id": group_id, "section_id": section_id, "status": "staging"}

    def get_group(self, group_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM groups WHERE group_id = ?", (group_id,)
            ).fetchone()

    def list_images(self, group_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT image_id, group_id, section_id, x0, y0, scale, rotation, "
                "width_px, height_px, seq, filename FROM images WHERE group_id = ? ORDER BY seq",
                (group_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def image_path(self, section_id: str, group_id: str, image_id: str) -> Path:
        return self.data_dir / section_id / group_id / f"{image_id}.png"

    def get_image_in_section(self, section_id: str, image_id: str) -> dict | None:
        """按 image_id 取属于某薄片的图片行（测量复核裁图用）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM images WHERE image_id = ? AND section_id = ?",
                (image_id, section_id),
            ).fetchone()
        return dict(row) if row else None

    def add_image(
        self,
        group_id: str,
        png_bytes: bytes,
        x0: float,
        y0: float,
        scale: float,
        rotation: int,
        width_px: int,
        height_px: int,
    ) -> dict:
        validate_scale(scale)
        validate_rotation(rotation)
        with self._connect() as conn:
            group = conn.execute(
                "SELECT * FROM groups WHERE group_id = ?", (group_id,)
            ).fetchone()
            if group is None:
                raise KeyError(f"图组 {group_id} 不存在")
            if group["status"] == "retired":
                raise ValueError("已退役图组不能再添加图片")
            image_id = new_id("img")
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM images WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            filename = f"{image_id}.png"
            conn.execute(
                "INSERT INTO images(image_id, group_id, section_id, filename, x0, y0, scale, "
                "rotation, width_px, height_px, seq, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    image_id, group_id, group["section_id"], filename,
                    float(x0), float(y0), float(scale), int(rotation),
                    int(width_px), int(height_px), seq_row["m"] + 1, _now(),
                ),
            )
        path = self.image_path(group["section_id"], group_id, image_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png_bytes)
        return {"image_id": image_id, "group_id": group_id, "filename": filename}

    def _footprints(self, conn: sqlite3.Connection, group_id: str) -> list[ImageFootprint]:
        rows = conn.execute(
            "SELECT * FROM images WHERE group_id = ? ORDER BY seq", (group_id,)
        ).fetchall()
        return [
            ImageFootprint(
                x0=r["x0"], y0=r["y0"], scale=r["scale"], rotation=r["rotation"],
                width_px=r["width_px"], height_px=r["height_px"],
            )
            for r in rows
        ]

    def active_group_id(self, conn: sqlite3.Connection, section_id: str) -> str | None:
        row = conn.execute(
            "SELECT group_id FROM groups WHERE section_id = ? AND status = 'active'",
            (section_id,),
        ).fetchone()
        return row["group_id"] if row else None

    def activate_group(self, group_id: str) -> dict:
        """整组换图：核对全部圈注可由单张新图裁全后才切换，否则原样保留。"""
        with self._connect() as conn:
            group = conn.execute(
                "SELECT * FROM groups WHERE group_id = ?", (group_id,)
            ).fetchone()
            if group is None:
                raise KeyError(f"图组 {group_id} 不存在")
            section_id = group["section_id"]
            if group["status"] == "active":
                return {"group_id": group_id, "status": "active", "switched": False}
            if group["status"] == "retired":
                raise ValueError("已退役图组不能重新启用")

            footprints = self._footprints(conn, group_id)
            if not footprints:
                raise ValueError("空图组不能启用")

            anno_rows = conn.execute(
                "SELECT annotation_no, x_min, y_min, x_max, y_max "
                "FROM annotations WHERE section_id = ?",
                (section_id,),
            ).fetchall()
            rects = [
                (r["annotation_no"], Rect(r["x_min"], r["y_min"], r["x_max"], r["y_max"]))
                for r in anno_rows
            ]
            from .geometry import uncovered_annotations

            bad = uncovered_annotations(footprints, rects)
            if bad:
                # 不做任何写入，原 active 组保持不变
                raise CoverageError(bad)

            previous_active = self.active_group_id(conn, section_id)
            conn.execute(
                "UPDATE groups SET status = 'retired' WHERE section_id = ? AND status = 'active'",
                (section_id,),
            )
            conn.execute(
                "UPDATE groups SET status = 'active' WHERE group_id = ?", (group_id,)
            )
        return {
            "group_id": group_id,
            "status": "active",
            "switched": True,
            "previous_group_id": previous_active,
            "checked_annotations": len(rects),
        }

    # ---------- 圈注 ----------

    def add_annotation(
        self, section_id: str, annotation_no: str, rect: Rect,
    ) -> dict:
        with self._connect() as conn:
            sec = conn.execute(
                "SELECT 1 FROM sections WHERE section_id = ?", (section_id,)
            ).fetchone()
            if sec is None:
                raise KeyError(f"薄片 {section_id} 不存在")
            active_id = self.active_group_id(conn, section_id)
            if active_id is None:
                raise RuntimeError("该薄片还没有现用（active）图组，无法登记圈注")
            footprints = self._footprints(conn, active_id)
            from .geometry import choose_best_image

            best = choose_best_image(footprints, rect)
            if best is None:
                raise CoverageError([annotation_no])
            dup = conn.execute(
                "SELECT 1 FROM annotations WHERE section_id = ? AND annotation_no = ?",
                (section_id, annotation_no),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"圈注号 {annotation_no} 在该薄片下已存在")
            # 取命中图片的 image_id（按元数据顺序对应）
            img_rows = conn.execute(
                "SELECT image_id, x0, y0, scale, rotation, width_px, height_px "
                "FROM images WHERE group_id = ? ORDER BY seq",
                (active_id,),
            ).fetchall()
            image_id = None
            for r, fp in zip(img_rows, footprints):
                if fp is best:
                    image_id = r["image_id"]
                    break
            conn.execute(
                "INSERT INTO annotations(section_id, annotation_no, x_min, y_min, x_max, y_max, "
                "group_id, image_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    section_id, annotation_no, rect.x_min, rect.y_min,
                    rect.x_max, rect.y_max, active_id, image_id, _now(),
                ),
            )
        return {
            "section_id": section_id,
            "annotation_no": annotation_no,
            "rect": rect.__dict__,
            "active_group_id": active_id,
            "covered_by_image_id": image_id,
        }

    def list_annotations(self, section_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT annotation_no, x_min, y_min, x_max, y_max, group_id, image_id "
                "FROM annotations WHERE section_id = ? ORDER BY annotation_no",
                (section_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_annotation(self, section_id: str, annotation_no: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM annotations WHERE section_id = ? AND annotation_no = ?",
                (section_id, annotation_no),
            ).fetchone()
            return dict(row) if row else None

    def resolve_crop(
        self, section_id: str, annotation_no: str,
    ) -> tuple[dict, ImageFootprint, dict, tuple[int, int, int, int]]:
        """返回 (圈注行, 命中图片行, 图片元数据 dict, 转正图上的裁剪窗口)。"""
        with self._connect() as conn:
            anno = conn.execute(
                "SELECT * FROM annotations WHERE section_id = ? AND annotation_no = ?",
                (section_id, annotation_no),
            ).fetchone()
            if anno is None:
                raise KeyError(f"圈注 {annotation_no} 不存在")
            active_id = self.active_group_id(conn, section_id)
            if active_id is None:
                raise RuntimeError("该薄片没有现用（active）图组")
            img_rows = conn.execute(
                "SELECT * FROM images WHERE group_id = ? ORDER BY seq", (active_id,)
            ).fetchall()
            footprints = [
                ImageFootprint(
                    x0=r["x0"], y0=r["y0"], scale=r["scale"], rotation=r["rotation"],
                    width_px=r["width_px"], height_px=r["height_px"],
                )
                for r in img_rows
            ]
            target = Rect(anno["x_min"], anno["y_min"], anno["x_max"], anno["y_max"])
            from .geometry import choose_best_image

            best = choose_best_image(footprints, target)
            if best is None:
                # 理论上不可达：登记与启用都已校验盖全
                raise RuntimeError(f"现用图组无法盖全圈注 {annotation_no}（数据异常）")
            window = best.crop_pixel_window(target)
            best_row = next(r for r, fp in zip(img_rows, footprints) if fp is best)
            return dict(anno), best, dict(best_row), window

    # ---------- 正交偏光测量：草稿 / 任务 / 报告 ----------

    @staticmethod
    def _job_dict(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        data = dict(row)
        raw_error = data.pop("error_json", None)
        data["error"] = json.loads(raw_error) if raw_error else None
        data.pop("snapshot_json", None)
        return data

    def recover_interrupted_jobs(self) -> int:
        """服务启动时把残留 running 任务落为 failed（进程退出会杀死线程）。"""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE measurement_jobs SET status='failed', finished_at=?, error_json=? "
                "WHERE status='running'",
                (_now(), json.dumps(
                    {"message": "服务重启，该测量任务中断，请重新生成报告"},
                    ensure_ascii=False,
                )),
            )
            return cur.rowcount

    def save_measurement_draft(
        self,
        section_id: str,
        annotation_no: str,
        group_id: str,
        photos: list[dict],
    ) -> dict:
        """保存（整体替换）测量选片与台角；每次修改 revision +1。

        photos: [{"image_id": str, "stage_angle": int}, ...]，顺序即录入顺序。
        校验圈注 / 图组归属 / 图片属于该图组；photo_no 取图片在组内的 seq。
        """
        if not photos:
            raise ValueError("测量照片列表不能为空")
        with self._connect() as conn:
            anno = conn.execute(
                "SELECT 1 FROM annotations WHERE section_id=? AND annotation_no=?",
                (section_id, annotation_no),
            ).fetchone()
            if anno is None:
                raise KeyError(f"圈注 {annotation_no} 不存在")
            group = conn.execute(
                "SELECT * FROM groups WHERE group_id=?", (group_id,)
            ).fetchone()
            if group is None:
                raise KeyError(f"图组 {group_id} 不存在")
            if group["section_id"] != section_id:
                raise ValueError(f"图组 {group_id} 不属于薄片 {section_id}")

            img_rows = conn.execute(
                "SELECT image_id, seq FROM images WHERE group_id=? ORDER BY seq",
                (group_id,),
            ).fetchall()
            seq_by_image = {r["image_id"]: int(r["seq"]) for r in img_rows}
            if not seq_by_image:
                raise ValueError(f"图组 {group_id} 还没有照片，不能建立测量")

            snapshot: list[dict] = []
            seen: set[str] = set()
            for item in photos:
                image_id = str(item["image_id"]).strip()
                angle = item["stage_angle"]
                if isinstance(angle, bool) or not isinstance(angle, int):
                    raise ValueError(f"台角必须是整数，收到 {angle!r}")
                if not image_id:
                    raise ValueError("image_id 不能为空")
                if image_id not in seq_by_image:
                    raise ValueError(
                        f"照片 {image_id} 不属于图组 {group_id}，测量照片必须来自同一图组",
                    )
                if image_id in seen:
                    raise ValueError(f"照片 {image_id} 在测量列表中重复")
                seen.add(image_id)
                snapshot.append({
                    "image_id": image_id,
                    "photo_no": seq_by_image[image_id],
                    "stage_angle": int(angle),
                })

            now = _now()
            conn.execute(
                "INSERT INTO measurement_sessions("
                "section_id, annotation_no, group_id, draft_json, revision, created_at, updated_at"
                ") VALUES (?,?,?,?,1,?,?) "
                "ON CONFLICT(section_id, annotation_no) DO UPDATE SET "
                "group_id=excluded.group_id, "
                "draft_json=excluded.draft_json, "
                "revision=measurement_sessions.revision + 1, "
                "updated_at=excluded.updated_at",
                (
                    section_id, annotation_no, group_id,
                    json.dumps(snapshot, ensure_ascii=False), now, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM measurement_sessions WHERE section_id=? AND annotation_no=?",
                (section_id, annotation_no),
            ).fetchone()
        return dict(row)

    def get_measurement_session(self, section_id: str, annotation_no: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM measurement_sessions WHERE section_id=? AND annotation_no=?",
                (section_id, annotation_no),
            ).fetchone()
        return dict(row) if row else None

    def measurement_state(self, section_id: str, annotation_no: str) -> dict | None:
        """组装 GET measurement 的完整状态（草稿 / 结论新旧 / 最近任务 / 最新报告）。"""
        with self._connect() as conn:
            sess = conn.execute(
                "SELECT * FROM measurement_sessions WHERE section_id=? AND annotation_no=?",
                (section_id, annotation_no),
            ).fetchone()
            if sess is None:
                return None
            group = conn.execute(
                "SELECT group_id, status FROM groups WHERE group_id=?",
                (sess["group_id"],),
            ).fetchone()
            report_row = conn.execute(
                "SELECT * FROM measurement_reports WHERE section_id=? AND annotation_no=? "
                "ORDER BY report_seq DESC LIMIT 1",
                (section_id, annotation_no),
            ).fetchone()
            job_row = conn.execute(
                "SELECT * FROM measurement_jobs WHERE section_id=? AND annotation_no=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (section_id, annotation_no),
            ).fetchone()
            running_row = conn.execute(
                "SELECT * FROM measurement_jobs WHERE section_id=? AND annotation_no=? "
                "AND status='running' ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (section_id, annotation_no),
            ).fetchone()

        draft_photos = json.loads(sess["draft_json"])
        latest_report = json.loads(report_row["report_json"]) if report_row else None
        if latest_report is None:
            conclusion_state = "no_report"
        elif int(latest_report["input_revision"]) == int(sess["revision"]):
            conclusion_state = "current"
        else:
            conclusion_state = "stale"  # 资料已改，当前结论待重测

        return {
            "section_id": section_id,
            "annotation_no": annotation_no,
            "has_draft": True,
            "group_id": sess["group_id"],
            "group_status": group["status"] if group else None,
            "revision": int(sess["revision"]),
            "draft_photos": draft_photos,
            "conclusion_state": conclusion_state,
            "latest_report": latest_report,
            "latest_job": self._job_dict(job_row),
            "running_job": self._job_dict(running_row),
        }

    def create_measurement_job(
        self, section_id: str, annotation_no: str,
    ) -> tuple[dict, bool]:
        """从当前草稿创建任务。

        若同一 revision 已有 running 任务则复用（防重复提交）；
        资料改版后旧 running 任务 revision 不符，会新建任务，旧任务最终退回。
        返回 (job_dict, 是否新启动线程)。
        """
        with self._connect() as conn:
            sess = conn.execute(
                "SELECT * FROM measurement_sessions WHERE section_id=? AND annotation_no=?",
                (section_id, annotation_no),
            ).fetchone()
            if sess is None:
                raise KeyError("该圈注还没有测量草稿，请先提交照片与台角")
            running = conn.execute(
                "SELECT * FROM measurement_jobs WHERE section_id=? AND annotation_no=? "
                "AND status='running' ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (section_id, annotation_no),
            ).fetchone()
            if running is not None and int(running["revision"]) == int(sess["revision"]):
                return self._job_dict(running), False

            job_id = new_id("job")
            now = _now()
            snapshot = json.loads(sess["draft_json"])
            conn.execute(
                "INSERT INTO measurement_jobs("
                "job_id, section_id, annotation_no, group_id, revision, snapshot_json, "
                "status, progress_done, progress_total, created_at, started_at"
                ") VALUES (?,?,?,?,?,?, 'running', 0, ?, ?, ?)",
                (
                    job_id, section_id, annotation_no, sess["group_id"],
                    int(sess["revision"]), sess["draft_json"],
                    len(snapshot), now, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM measurement_jobs WHERE job_id=?", (job_id,),
            ).fetchone()
        return self._job_dict(row), True

    def get_job(self, job_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM measurement_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return self._job_dict(row)

    def get_job_raw(self, job_id: str) -> dict | None:
        """供后台 runner 使用：保留 snapshot_json 等全部列的普通 dict。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM measurement_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def get_job_row(self, job_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM measurement_jobs WHERE job_id=?", (job_id,)
            ).fetchone()

    def job_is_current(self, job_id: str) -> bool:
        """任务仍在 running 且其快照 revision 等于会话当前 revision。"""
        with self._connect() as conn:
            job = conn.execute(
                "SELECT status, revision, section_id, annotation_no "
                "FROM measurement_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if job is None or job["status"] != JOB_RUNNING:
                return False
            sess = conn.execute(
                "SELECT revision FROM measurement_sessions "
                "WHERE section_id=? AND annotation_no=?",
                (job["section_id"], job["annotation_no"]),
            ).fetchone()
            return sess is not None and int(sess["revision"]) == int(job["revision"])

    def update_job_progress(self, job_id: str, done: int, total: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE measurement_jobs SET progress_done=?, progress_total=? "
                "WHERE job_id=?", (int(done), int(total), job_id),
            )

    def mark_job_superseded(self, job_id: str, message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE measurement_jobs SET status='superseded', finished_at=?, error_json=? "
                "WHERE job_id=? AND status='running'",
                (_now(), json.dumps({"message": message}, ensure_ascii=False), job_id),
            )

    def complete_job_failure(self, job_id: str, error_doc: dict) -> str | None:
        """任务失败落库；若期间草稿已改版则改记 superseded（旧结果退回）。"""
        with self._connect() as conn:
            job = conn.execute(
                "SELECT * FROM measurement_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if job is None or job["status"] != JOB_RUNNING:
                return None
            sess = conn.execute(
                "SELECT revision FROM measurement_sessions "
                "WHERE section_id=? AND annotation_no=?",
                (job["section_id"], job["annotation_no"]),
            ).fetchone()
            now = _now()
            if sess is None or int(sess["revision"]) != int(job["revision"]):
                conn.execute(
                    "UPDATE measurement_jobs SET status='superseded', finished_at=?, "
                    "error_json=? WHERE job_id=?",
                    (now, json.dumps(
                        {"message": "生成期间资料已变更，旧结果退回",
                         "original_error": error_doc},
                        ensure_ascii=False,
                    ), job_id),
                )
                return "superseded"
            conn.execute(
                "UPDATE measurement_jobs SET status='failed', finished_at=?, error_json=? "
                "WHERE job_id=?",
                (now, json.dumps(error_doc, ensure_ascii=False), job_id),
            )
            return "failed"

    def complete_job_success(self, job_id: str, document: dict) -> str | None:
        """计算成功后的 revision CAS：仍为当前版本才发布不可变报告。

        返回 report_no；若任务已终结或资料已改版（旧结果退回）返回 None。
        """
        with self._connect() as conn:
            job = conn.execute(
                "SELECT * FROM measurement_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if job is None or job["status"] != JOB_RUNNING:
                return None
            sess = conn.execute(
                "SELECT revision FROM measurement_sessions "
                "WHERE section_id=? AND annotation_no=?",
                (job["section_id"], job["annotation_no"]),
            ).fetchone()
            now = _now()
            if sess is None or int(sess["revision"]) != int(job["revision"]):
                conn.execute(
                    "UPDATE measurement_jobs SET status='superseded', finished_at=?, "
                    "error_json=? WHERE job_id=?",
                    (now, json.dumps(
                        {"message": "报告生成期间资料已变更，旧结果退回"},
                        ensure_ascii=False,
                    ), job_id),
                )
                return None

            seq_row = conn.execute(
                "SELECT COALESCE(MAX(report_seq), 0) + 1 AS n "
                "FROM measurement_reports",
            ).fetchone()
            seq = int(seq_row["n"])
            report_no = f"R-{seq:04d}"
            document["report_no"] = report_no
            document.setdefault("created_at", now)
            conn.execute(
                "INSERT INTO measurement_reports("
                "report_no, report_seq, section_id, annotation_no, group_id, "
                "input_revision, engine, created_at, report_json"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    report_no, seq, job["section_id"], job["annotation_no"],
                    job["group_id"], int(job["revision"]),
                    document.get("engine", "cross-polar-gray-mean-v1"),
                    document["created_at"],
                    json.dumps(document, ensure_ascii=False),
                ),
            )
            conn.execute(
                "UPDATE measurement_jobs SET status=?, report_no=?, "
                "progress_done=progress_total, finished_at=? WHERE job_id=?",
                (JOB_SUCCEEDED, report_no, now, job_id),
            )
            return report_no

    def list_measurement_reports(
        self, section_id: str, annotation_no: str,
    ) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT report_no, report_seq, section_id, annotation_no, group_id, "
                "input_revision, engine, created_at, report_json "
                "FROM measurement_reports WHERE section_id=? AND annotation_no=? "
                "ORDER BY report_seq DESC",
                (section_id, annotation_no),
            ).fetchall()
        summaries = []
        for row in rows:
            doc = json.loads(row["report_json"])
            summaries.append({
                "report_no": row["report_no"],
                "report_seq": int(row["report_seq"]),
                "section_id": row["section_id"],
                "annotation_no": row["annotation_no"],
                "group_id": row["group_id"],
                "input_revision": int(row["input_revision"]),
                "engine": row["engine"],
                "created_at": row["created_at"],
                "darkest_direction_degs": doc.get("darkest_direction_degs", []),
                "darkest_directions": [
                    {
                        "direction_deg": d["direction_deg"],
                        "mean_gray": d["mean_gray"],
                        "photo_nos": d["photo_nos"],
                    }
                    for d in doc.get("darkest_directions", [])
                ],
            })
        return summaries

    def get_measurement_report(self, report_no: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT report_json FROM measurement_reports WHERE report_no=?",
                (report_no,),
            ).fetchone()
        return json.loads(row["report_json"]) if row else None
