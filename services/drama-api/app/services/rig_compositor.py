"""Evaluate character-part keyframes and composite their shared transparent canvas."""

import math
from bisect import bisect_right
from collections.abc import Callable
from io import BytesIO

from PIL import Image

from app.models.rig import PartKeyframe, RigRead

Affine = tuple[float, float, float, float, float, float]
IDENTITY: Affine = (1, 0, 0, 0, 1, 0)


def _compose(parent: Affine, child: Affine) -> Affine:
    a, b, c, d, e, f = parent
    g, h, dx, j, k, dy = child
    return (
        a * g + b * j,
        a * h + b * k,
        a * dx + b * dy + c,
        d * g + e * j,
        d * h + e * k,
        d * dx + e * dy + f,
    )


def _inverse(matrix: Affine) -> Affine:
    a, b, c, d, e, f = matrix
    det = a * e - b * d
    return (e / det, -b / det, (b * f - e * c) / det, -d / det, a / det, (d * c - a * f) / det)


def _at(
    keys: list[PartKeyframe], time: float, pivot: tuple[float, float], size: tuple[int, int]
) -> Affine:
    if not keys:
        return IDENTITY
    i = bisect_right(keys, time, key=lambda key: key.time)
    left, right = keys[max(i - 1, 0)], keys[min(i, len(keys) - 1)]
    progress = (time - left.time) / (right.time - left.time) if left != right else 0.0
    # Ease into each keyframe without jumps in movement speed.
    amount = progress * progress * (3 - 2 * progress)
    x = left.x + (right.x - left.x) * amount
    y = left.y + (right.y - left.y) * amount
    degrees = left.rotation + (right.rotation - left.rotation) * amount
    sx = left.scale_x + (right.scale_x - left.scale_x) * amount
    sy = left.scale_y + (right.scale_y - left.scale_y) * amount
    angle = math.radians(degrees)
    cos, sin = math.cos(angle), math.sin(angle)
    a, b, d, e = cos * sx, -sin * sy, sin * sx, cos * sy
    px, py = pivot
    w, h = size
    return (a, b, px + x * w - a * px - b * py, d, e, py + y * h - d * px - e * py)


class PreparedRig:
    def __init__(
        self,
        rig: RigRead,
        motion: dict[str, list[PartKeyframe]],
        target_height: int,
        read_asset: Callable[[str], bytes],
        *,
        flip: bool,
    ):
        self.size = (max(1, round(rig.width * target_height / rig.height)), target_height)
        self.parts = {part.name: part for part in rig.parts}
        self.motion = motion
        self.flip = flip
        self.images: dict[str, Image.Image] = {}
        self.open_images: dict[str, Image.Image] = {}
        self.pivots = {}
        for part in rig.parts:
            with Image.open(BytesIO(read_asset(part.url))) as image:
                self.images[part.name] = image.convert("RGBA").resize(
                    self.size, Image.Resampling.LANCZOS
                )
            if part.mouth_open_url:
                with Image.open(BytesIO(read_asset(part.mouth_open_url))) as image:
                    self.open_images[part.name] = image.convert("RGBA").resize(
                        self.size, Image.Resampling.LANCZOS
                    )
            self.pivots[part.name] = (part.pivot_x * self.size[0], part.pivot_y * self.size[1])
        self.last_pose: tuple[tuple[Affine, ...], bool] | None = None
        self.last_image: Image.Image | None = None

    def frame(self, time: float, *, mouth_open: bool = False) -> Image.Image:
        matrices: dict[str, Affine] = {}

        def matrix_for(name: str) -> Affine:
            if name not in matrices:
                matrix = _at(self.motion.get(name, []), time, self.pivots[name], self.size)
                parent = self.parts[name].parent
                matrices[name] = _compose(matrix_for(parent), matrix) if parent else matrix
            return matrices[name]

        pose = tuple(matrix_for(name) for name in self.parts)
        mouth_open = mouth_open and bool(self.open_images)
        state = (pose, mouth_open)
        if state == self.last_pose and self.last_image is not None:
            return self.last_image

        canvas = Image.new("RGBA", self.size)
        for (name, image), matrix in zip(self.images.items(), pose, strict=True):
            if mouth_open:
                image = self.open_images.get(name, image)
            if matrix != IDENTITY:
                image = image.transform(
                    self.size, Image.Transform.AFFINE, _inverse(matrix), Image.Resampling.BICUBIC
                )
            canvas.alpha_composite(image)
        if self.flip:
            canvas = canvas.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        self.last_pose, self.last_image = state, canvas
        return canvas
