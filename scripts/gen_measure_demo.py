#!/usr/bin/env python3
"""生成正交偏光测量 /docs 演示用图与场景清单。

场景（薄片坐标 0..1000 μm，X 右、Y 下）：

- 薄片 ``meas-demo``，圈注 ``EXT-01`` = (400,400)..(600,600) μm。
- 图组 ``M``：11 张 500x500 PNG，scale=2 μm/px、rotation=0，
  每张覆盖全片 0..1000；圈注对应裁剪窗口恰为像素 (200,200)..(300,300)。
  裁剪区灰度按正交偏光消光曲线随“真实台角”变化：
      g(φ) = round(20 + 220 * sin²(2*(φ-25°)))，φ = 台角 mod 90
  最暗方向为 25°；台角 25（照片号 4）与 115（照片号 11，折算 25）同方向，
  两张裁剪区都是灰度 20，用于演示“同方向等权平均 + 对应多张照片号”。
- 换帧素材 ``m_25_retake.png``（上传后为照片号 12）：裁剪区灰度 20，
  重测时用它替换照片 4 并把台角改录为 24 -> 新结论出现 24°/25° 并列。
- 图组 ``T`` + 圈注 ``EXT-TIE`` = (100,100)..(300,300)：
  3 张 400x400（scale=2，覆盖 0..800），其中台角 12 与 57 两张裁剪区
  同为灰度 42（最暗并列），台角 35 为灰度 90。
- 图组 ``BAD`` + 圈注 ``EXT-BAD`` = (300,300)..(700,700)：
  bad_full 500x500 盖全；bad_partial 只有 200x200（scale=2 -> 覆盖
  0..400），盖不全该圈注，测量应失败并报照片号 2。

像素本身用受控灰度填充圈注窗口，因此服务端算出的灰度均值可精确核对；
图外区域统一浅灰，方便在 /docs 或看图器里辨认圈注位置。

用法:
    python3 scripts/gen_measure_demo.py [输出目录]   # 默认 demo-images/measure
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw

SECTION_ID = "meas-demo"

# 圈注矩形（μm）
EXT_01 = {"annotation_no": "EXT-01", "x_min": 400, "y_min": 400,
          "x_max": 600, "y_max": 600}
EXT_TIE = {"annotation_no": "EXT-TIE", "x_min": 100, "y_min": 100,
           "x_max": 300, "y_max": 300}
EXT_BAD = {"annotation_no": "EXT-BAD", "x_min": 300, "y_min": 300,
           "x_max": 700, "y_max": 700}

BACKGROUND = (236, 236, 236)


def extinction_gray(direction_deg: int, extinct_at: int = 25) -> int:
    """受控消光曲线：extinct_at 处最暗 20，垂直方向最亮 240。"""
    return int(round(
        20 + 220 * math.sin(math.radians(2 * (direction_deg - extinct_at))) ** 2,
    ))


def make_frame(
    path: Path,
    width: int,
    height: int,
    scale: float,
    x0: float,
    y0: float,
    anno: dict,
    gray: int,
    *,
    label: str | None = None,
) -> None:
    """生成一张照片：圈注对应的像素窗口填 ``gray``，其余浅灰。

    窗口换算与 app/geometry.ImageFootprint.crop_pixel_window 一致
    （本演示坐标全部整除，无取整误差）。
    """
    im = Image.new("RGB", (width, height), BACKGROUND)
    draw = ImageDraw.Draw(im)
    left = round((anno["x_min"] - x0) / scale)
    top = round((anno["y_min"] - y0) / scale)
    right = round((anno["x_max"] - x0) / scale)
    bottom = round((anno["y_max"] - y0) / scale)
    draw.rectangle([left, top, right - 1, bottom - 1], fill=(gray, gray, gray))
    if label:
        # 左上角写文件名简写，便于人工区分帧（位于圈注窗口之外）
        draw.text((6, 6), label, fill=(20, 20, 20))
    im.save(path, format="PNG")


def img_meta(file: str, x0, y0, scale, rotation, w, h) -> dict:
    return {
        "file": file, "x0": x0, "y0": y0, "scale": scale,
        "rotation": rotation, "width_px": w, "height_px": h,
    }


def main(out_dir: str = "demo-images/measure") -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    # ---- M 组：EXT-01 的台角序列（上传顺序即照片号 1..11）----
    m_angles = [0, 10, 20, 25, 30, 40, 50, 60, 70, 80, 115]
    m_images: list[dict] = []
    m_photos: list[list] = []
    for idx, angle in enumerate(m_angles, start=1):
        name = f"m_{angle:03d}.png" if angle != 115 else "m_115.png"
        phi = angle % 90
        gray = extinction_gray(phi)
        make_frame(
            out / name, 500, 500, 2.0, 0.0, 0.0, EXT_01, gray,
            label=f"#{idx} th={angle}",
        )
        m_images.append(img_meta(name, 0.0, 0.0, 2.0, 0, 500, 500))
        m_photos.append([name, angle])

    # 换帧素材：照片号 12；重测时以台角 24 录入，灰度按曲线为 20
    retake_name = "m_25_retake.png"
    retake_angle_new = 24
    retake_gray = extinction_gray(retake_angle_new)  # = 20
    make_frame(
        out / retake_name, 500, 500, 2.0, 0.0, 0.0, EXT_01, retake_gray,
        label="#12 retake th=24",
    )
    m_images.append(img_meta(retake_name, 0.0, 0.0, 2.0, 0, 500, 500))

    # ---- T 组：EXT-TIE 并列最暗 ----
    t_specs = [("t_12.png", 12, 42), ("t_57.png", 57, 42), ("t_35.png", 35, 90)]
    t_images, t_photos = [], []
    for name, angle, gray in t_specs:
        make_frame(out / name, 400, 400, 2.0, 0.0, 0.0, EXT_TIE, gray,
                   label=f"th={angle}")
        t_images.append(img_meta(name, 0.0, 0.0, 2.0, 0, 400, 400))
        t_photos.append([name, angle])

    # ---- BAD 组：EXT-BAD 有一张盖不全 ----
    make_frame(out / "bad_full.png", 500, 500, 2.0, 0.0, 0.0, EXT_BAD, 120,
                label="bad_full")
    bad_full_meta = img_meta("bad_full.png", 0.0, 0.0, 2.0, 0, 500, 500)
    # partial：200x200 @ scale2 覆盖 (0,0)..(400,400)，盖不住 EXT-BAD
    partial = Image.new("RGB", (200, 200), (210, 210, 210))
    d = ImageDraw.Draw(partial)
    d.text((6, 6), "partial", fill=(20, 20, 20))
    partial.save(out / "bad_partial.png", format="PNG")
    bad_partial_meta = img_meta("bad_partial.png", 0.0, 0.0, 2.0, 0, 200, 200)

    manifest = {
        "section_id": SECTION_ID,
        "image_dir": str(out),
        "annotations": [EXT_01, EXT_TIE, EXT_BAD],
        "groups": [
            {"key": "M", "images": m_images},
            {"key": "T", "images": t_images},
            {"key": "BAD", "images": [bad_full_meta, bad_partial_meta]},
        ],
        # 首次测量计划（文件名 -> 录入台角），顺序即照片号
        "plans": [
            {
                "annotation_no": "EXT-01",
                "group_key": "M",
                "photos": m_photos,
                "expect": {
                    "darkest_direction_degs": [25],
                    "darkest_photo_nos": [4, 11],
                    "direction_25_mean_gray": 20.0,
                },
            },
            {
                "annotation_no": "EXT-TIE",
                "group_key": "T",
                "photos": t_photos,
                "expect": {
                    "darkest_direction_degs": [12, 57],
                    "darkest_photo_nos": [1, 2],
                },
            },
            {
                "annotation_no": "EXT-BAD",
                "group_key": "BAD",
                "photos": [["bad_full.png", 0], ["bad_partial.png", 10]],
                "expect_failed_photo_nos": [2],
                "expect_failure_reason": "incomplete",
            },
        ],
        # 换帧 + 改台角后的重测计划：移除 m_025(照片4)，加入 retake(照片12, 台角24)
        "retest": {
            "annotation_no": "EXT-01",
            "group_key": "M",
            "remove_file": "m_025.png",
            "add_file": retake_name,
            "add_stage_angle": retake_angle_new,
            "expect": {
                "darkest_direction_degs": [24, 25],
                "darkest_photo_nos": [11, 12],
            },
        },
    }
    manifest_path = out / "meas_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    print(f"已生成测量演示图到 {out.resolve()}")
    print(f"清单: {manifest_path}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "demo-images/measure")
