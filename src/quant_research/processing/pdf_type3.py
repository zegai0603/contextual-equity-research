"""Finite original Type3 glyph decoding from authenticated embedded font programs.

This module supplies text representation, never issuer or financial authority. The caller
must authenticate both originals and account for nontext paint before claiming coverage.
"""

from __future__ import annotations

import copy
import io
import json
import math
import struct
import sys
import unicodedata
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from fontTools.agl import toUnicode  # type: ignore[import-untyped]
from fontTools.cffLib import CFFFontSet  # type: ignore[import-untyped]
from fontTools.pens.basePen import BasePen  # type: ignore[import-untyped]
from fontTools.ttLib import TTFont  # type: ignore[import-untyped]
from pypdf import PdfReader
from pypdf._cmap import _parse_to_unicode
from pypdf._text_extraction import _layout_mode, mult
from pypdf._text_extraction._layout_mode._fixed_width_page import BTGroup, recurse_to_target_op
from pypdf._text_extraction._layout_mode._text_state_manager import TextStateManager
from pypdf.errors import PdfReadError
from pypdf.generic import (
    BooleanObject,
    ContentStream,
    DecodedStreamObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    StreamObject,
)

GRID = 4096
MAXIMUM_GLYPHS = 50_000
MAXIMUM_FONT_BYTES = 20_000_000
MAXIMUM_GLYPH_OPERATIONS = 50_000
Point = tuple[float, ...]
Operation = tuple[str, Point]


class _GridPen(BasePen):  # type: ignore[misc]
    def __init__(self, glyphs: Any, units: float) -> None:
        super().__init__(glyphs)
        self.scale = math.trunc(GRID / units * 65536) / 65536
        self.ops: list[Operation] = []

    def _grid(self, point: Any) -> Point:
        return tuple(math.floor(float(value) * self.scale + 0.5) for value in point)

    def moveTo(self, point: Any) -> None:
        super().moveTo(self._grid(point))

    def lineTo(self, point: Any) -> None:
        super().lineTo(self._grid(point))

    def curveTo(self, *points: Any) -> None:
        super().curveTo(*(self._grid(point) for point in points))

    def qCurveTo(self, *points: Any) -> None:
        super().qCurveTo(*(self._grid(point) if point is not None else None for point in points))

    def _moveTo(self, point: Any) -> None:
        self.ops.append(("m", tuple(float(value) / GRID for value in point)))

    def _lineTo(self, point: Any) -> None:
        self.ops.append(("l", tuple(float(value) / GRID for value in point)))

    def _curveToOne(self, a: Any, b: Any, c: Any) -> None:
        self.ops.append(("c", tuple(float(value) / GRID for point in (a, b, c) for value in point)))

    def _qCurveToOne(self, a: Any, b: Any) -> None:
        p = tuple(int(value) for value in self._getCurrentPoint())
        a, b = tuple(map(int, a)), tuple(map(int, b))
        self._curveToOne(
            tuple(p[i] + math.trunc(2 * (a[i] - p[i]) / 3) for i in (0, 1)),
            tuple(a[i] + math.trunc((b[i] - a[i]) / 3) for i in (0, 1)),
            b,
        )

    def _closePath(self) -> None:
        self.ops.append(("h", ()))

    def _endPath(self) -> None:
        raise PdfReadError("type3_open_font_outline")


def _closed_paths(ops: list[Operation]) -> list[Operation]:
    result: list[Operation] = []
    start: Point | None = None
    for op, points in ops:
        if op == "m" and start is not None:
            if result[-1] == ("l", start):
                result.pop()
            result.append(("h", ()))
        if op == "m":
            start = points
        elif op == "h":
            if start is None:
                raise PdfReadError("type3_unopened_contour")
            if result and result[-1] == ("l", start):
                result.pop()
            start = None
        elif start is None:
            raise PdfReadError("type3_unopened_contour")
        result.append((op, points))
    if start is not None:
        if result[-1] == ("l", start):
            result.pop()
        result.append(("h", ()))
    merged: list[Operation] = []
    for op, points in result:
        if op == "l" and merged and merged[-1][0] in {"m", "l", "c"}:
            if points == merged[-1][1][-2:]:
                continue
            if len(merged) >= 2 and merged[-1][0] == "l" and merged[-2][0] in {"m", "l", "c"}:
                a, b, c = merged[-2][1][-2:], merged[-1][1], points
                if (a[0] == b[0] == c[0] and (b[1] - a[1]) * (c[1] - b[1]) >= 0) or (
                    a[1] == b[1] == c[1] and (b[0] - a[0]) * (c[0] - b[0]) >= 0
                ):
                    merged.pop()
        merged.append((op, points))
    return merged


def _redundant(a: Point, b: Point, c: Point) -> bool:
    aa, bb, cc = (tuple(round(value * GRID) for value in p) for p in (a, b, c))
    v, w = tuple(cc[i] - aa[i] for i in (0, 1)), tuple(bb[i] - aa[i] for i in (0, 1))
    norm, dot = sum(value * value for value in v), sum(v[i] * w[i] for i in (0, 1))
    return (
        norm > 0
        and 0 < dot < norm
        and all(2 * abs(w[i] * norm - v[i] * dot) < norm for i in (0, 1))
        and all(min(aa[i], cc[i]) <= bb[i] <= max(aa[i], cc[i]) for i in (0, 1))
    )


def _hull(points: list[Point]) -> list[Point]:
    points = sorted(set(points))
    lower: list[Point] = []
    upper: list[Point] = []

    def cross(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    for point in points:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    for point in reversed(points):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return lower[:-1] + upper[:-1] if len(points) > 1 else points


def _interior_overlap(a: list[Point], b: list[Point]) -> bool:
    a, b = _hull(a), _hull(b)
    if len(a) < 3 or len(b) < 2:
        return False
    for polygon in (a, b):
        for p, q in zip(polygon, polygon[1:] + polygon[:1], strict=True):
            axis = q[1] - p[1], p[0] - q[0]
            aa = [sum(v[i] * axis[i] for i in (0, 1)) for v in a]
            bb = [sum(v[i] * axis[i] for i in (0, 1)) for v in b]
            if max(aa) <= min(bb) or max(bb) <= min(aa):
                return False
    return True


def _grid_paths(ops: list[Operation]) -> list[Operation]:
    contours: list[list[Operation]] = []
    current: list[Operation] = []
    start: Point = ()
    end: Point = ()
    for op, points in ops:
        if op == "m":
            current = [(op, points)]
            start = end = points
        elif op == "h":
            if end != start:
                current.append(("l", start))
            contours.append(current)
            current = []
        else:
            current.append((op, points))
            end = points[-2:]
    result: list[Operation] = []
    for ci, contour in enumerate(contours):
        while True:
            changed = False
            for i in range(2, len(contour)):
                if contour[i][0] != "l" or contour[i - 1][0] != "l":
                    continue
                a, b, c = contour[i - 2][1][-2:], contour[i - 1][1], contour[i][1]
                if not _redundant(a, b, c):
                    continue
                if all(op != "c" for op, _ in contour) and len(contour) <= 4:
                    continue
                # A removed vertex cannot cross another edge or a curve's convex hull.
                blocked = any(
                    _interior_overlap(
                        [a, b, c],
                        [other[j - 1][1][-2:]]
                        + [other[j][1][k : k + 2] for k in range(0, len(other[j][1]), 2)],
                    )
                    for cj, other in enumerate(contours)
                    for j in range(1, len(other))
                    if ci != cj or j not in (i - 1, i)
                )
                if not blocked:
                    contour.pop(i - 1)
                    changed = True
                    break
            if not changed:
                break
        if len(contour) > 1 and contour[-1] == ("l", contour[0][1]):
            contour.pop()
        result.extend(contour + [("h", ())])
    return result


def _contours(ops: list[Operation]) -> list[list[Operation]]:
    result: list[list[Operation]] = []
    current: list[Operation] = []
    start: Point = ()
    for op, points in ops:
        if op == "m":
            start = points
        elif op == "h":
            if current:
                if current[-1][1][-2:] != start:
                    current.append(("l", start))
                result.append(current)
                current = []
        else:
            current.append((op, points))
    return result


def _shape_key(ops: list[Operation]) -> tuple[tuple[str, ...], ...]:
    return tuple(sorted(tuple(sorted(op for op, _ in contour)) for contour in _contours(ops)))


def _same_shape(a: list[Operation], b: list[Operation], reverse: bool = False) -> bool:
    aa, bb = _contours(a), _contours(b)
    if len(aa) != len(bb):
        return False
    if reverse:
        bb = [
            [
                (
                    op,
                    points[2:4] + points[:2] + contour[(i - 1) % len(contour)][1][-2:]
                    if op == "c"
                    else contour[(i - 1) % len(contour)][1][-2:],
                )
                for i, (op, points) in reversed(list(enumerate(contour)))
            ]
            for contour in bb
        ]
    used = set()
    for contour in aa:
        matches = [
            i
            for i, other in enumerate(bb)
            if i not in used
            and len(contour) == len(other)
            and any(contour == other[offset:] + other[:offset] for offset in range(len(other)))
        ]
        if not matches:
            return False
        used.add(matches[0])
    return True


def _source_program(
    stream: Any,
    reader: PdfReader,
    *,
    advance: float | None = None,
    font_box: list[float] | None = None,
) -> list[Operation]:
    matrix: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    stack: list[tuple[float, ...]] = []
    ops: list[Operation] = []
    filled = False
    widths = 0

    def point(values: Any) -> Point:
        a, b, c, d, e, f = matrix
        x, y = map(float, values)
        return a * x + c * y + e, b * x + d * y + f

    operations = ContentStream(stream, reader).operations
    if not operations or operations[0][1] != b"d1" or len(operations) > MAXIMUM_GLYPH_OPERATIONS:
        raise PdfReadError("type3_glyph_operation_limit")
    bounds: list[float] = []
    for args, op in operations:
        arities = {
            b"d1": 6,
            b"i": 1,
            b"q": 0,
            b"Q": 0,
            b"cm": 6,
            b"m": 2,
            b"l": 2,
            b"c": 6,
            b"h": 0,
            b"re": 4,
            b"f": 0,
        }
        if op not in arities or len(args) != arities[op]:
            raise PdfReadError("type3_unsupported_glyph_operator")
        if filled and op != b"Q":
            raise PdfReadError("type3_paint_after_fill")
        if any(not math.isfinite(float(value)) for value in args):
            raise PdfReadError("type3_nonfinite_glyph")
        if op == b"q":
            stack.append(matrix)
        elif op == b"Q":
            if not stack:
                raise PdfReadError("type3_graphics_stack")
            matrix = stack.pop()
        elif op == b"cm":
            if len(args) != 6 or list(args[:4]) != [1, 0, 0, 1]:
                raise PdfReadError("type3_unsupported_glyph_transform")
            a, b, c, d, e, f = map(float, args)
            A, B, C, D, E, F = matrix
            matrix = (
                A * a + C * b,
                B * a + D * b,
                A * c + C * d,
                B * c + D * d,
                A * e + C * f + E,
                B * e + D * f + F,
            )
        elif op == b"d1":
            widths += 1
            if widths != 1 or ops or filled or len(args) != 6:
                raise PdfReadError("type3_glyph_metrics")
            if advance is not None and (float(args[0]) != advance or float(args[1]) != 0):
                raise PdfReadError("type3_conflicting_glyph_advance")
            bounds = list(map(float, args[2:]))
        elif op == b"i":
            if len(args) != 1:
                raise PdfReadError("type3_flatness")
        elif op == b"f":
            if filled or not ops:
                raise PdfReadError("type3_glyph_paint")
            filled = True
        elif op in {b"m", b"l"}:
            ops.append((op.decode(), point(args)))
        elif op == b"c":
            ops.append(("c", sum((point(args[i : i + 2]) for i in (0, 2, 4)), ())))
        elif op == b"h":
            ops.append(("h", ()))
        elif op == b"re":
            x, y, w, h = map(float, args)
            ops.extend(
                [
                    ("m", point((x, y))),
                    ("l", point((x + w, y))),
                    ("l", point((x + w, y + h))),
                    ("l", point((x, y + h))),
                    ("h", ()),
                ]
            )
        else:
            raise PdfReadError("type3_unsupported_glyph_operator:" + op.decode())
    if stack or widths != 1 or bool(ops) != filled:
        raise PdfReadError("type3_incomplete_glyph_program")
    if any(not math.isfinite(value) for _, points in ops for value in points):
        raise PdfReadError("type3_nonfinite_glyph")
    for box in (bounds, font_box):
        if box is not None and (
            len(box) != 4
            or any(
                not box[0] <= x <= box[2] or not box[1] <= y <= box[3]
                for _, points in ops
                for x, y in zip(points[::2], points[1::2], strict=True)
            )
        ):
            raise PdfReadError("type3_clipped_glyph_program")
    closed = _closed_paths(ops)
    return _grid_paths([(op, tuple(round(value * GRID) / GRID for value in p)) for op, p in closed])


def font_candidates(
    reader: PdfReader, *, semantics: dict[str, Any] | None = None
) -> dict[Any, list[dict[str, Any]]]:
    """Map exact shapes to every printable semantic candidate, retaining ambiguity."""
    candidates: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    seen = set()
    total_bytes = 0
    glyphs = 0
    for page in reader.pages:
        for ref in cast(Any, page["/Resources"]).get("/Font", {}).values():
            font = ref.get_object()
            desc = font["/DescendantFonts"][0].get_object() if "/DescendantFonts" in font else font
            descriptor = desc.get("/FontDescriptor")
            descriptor = descriptor.get_object() if descriptor else {}
            file = descriptor.get("/FontFile2") or descriptor.get("/FontFile3")
            if not file:
                continue
            raw = file.get_object().get_data()
            digest = sha256(raw).hexdigest()
            identity = digest, ref.idnum
            if identity in seen:
                continue
            seen.add(identity)
            total_bytes += len(raw)
            if total_bytes > MAXIMUM_FONT_BYTES:
                raise PdfReadError("type3_font_byte_limit")
            if "/FontFile2" in descriptor:
                tt = TTFont(io.BytesIO(raw))
                cmap = tt.getBestCmap() or {} if "cmap" in tt else {}
                glyph_set = tt.getGlyphSet()
                units = tt["head"].unitsPerEm
                unicode_map, _ = _parse_to_unicode(font)
                actual = {}
                if font.get("/Subtype") == "/Type0":
                    gid_map = desc.get("/CIDToGIDMap", "/Identity")
                    data = None if gid_map == "/Identity" else gid_map.get_object().get_data()
                    for code, unicode in unicode_map.items():
                        cid = (
                            ord(code)
                            if len(code) == 1
                            else int.from_bytes(code.encode("latin1"), "big")
                        )
                        if data is not None and 2 * cid + 2 > len(data):
                            raise PdfReadError("type3_font_cid_map")
                        gid = (
                            cid
                            if data is None
                            else int.from_bytes(data[2 * cid : 2 * cid + 2], "big")
                        )
                        if gid < len(tt.getGlyphOrder()):
                            actual[unicode] = tt.getGlyphName(gid)
                else:
                    for _, unicode in unicode_map.items():
                        if len(unicode) == 1 and ord(unicode) in cmap:
                            actual[unicode] = cmap[ord(unicode)]
                cmap = {**{chr(code): name for code, name in cmap.items()}, **actual}
                if (
                    semantics
                    and semantics.get("mac_roman") is True
                    and "cmap" in tt
                    and not tt.getBestCmap()
                ):
                    for table in tt["cmap"].tables:
                        if (table.platformID, table.platEncID) == (1, 0):
                            for code, name in table.cmap.items():
                                character = bytes([code]).decode("mac_roman")
                                if character in cmap and cmap[character] != name:
                                    raise PdfReadError("type3_conflicting_font_semantics")
                                cmap[character] = name
            elif file.get_object().get("/Subtype") == "/Type1C":
                cff = CFFFontSet()
                cff.decompile(io.BytesIO(raw), None)
                top = cff.topDictIndex[0]
                matrix = top.FontMatrix
                if (
                    matrix[0] <= 0
                    or matrix[0] != matrix[3]
                    or any(matrix[i] != 0 for i in (1, 2, 4, 5))
                ):
                    raise PdfReadError("type3_counterpart_font_matrix")
                glyph_set, units = top.CharStrings, 1 / matrix[0]
                cmap = {toUnicode(name): name for name in top.charset if toUnicode(name)}
            else:
                continue
            reviewed = {
                row["character"]: row
                for row in (semantics or {}).get("reviewed_glyphs", [])
                if row["font_sha256"] == digest
            }
            for character, row in reviewed.items():
                if character in cmap and cmap[character] != row["glyph"]:
                    raise PdfReadError("type3_conflicting_font_semantics")
                cmap[character] = row["glyph"]
            for character, name in cmap.items():
                if any(unicodedata.category(char).startswith("C") for char in character):
                    continue
                glyphs += 1
                if glyphs > MAXIMUM_GLYPHS:
                    raise PdfReadError("type3_font_glyph_limit")
                pen = _GridPen(glyph_set, units)
                glyph_set[name].draw(pen)
                ops = _grid_paths(_closed_paths(pen.ops))
                advance = round(float(glyph_set[name].width) / units * GRID) / GRID
                if character in reviewed and (
                    reviewed[character]["canonical_path_sha256"] != _digest(ops)
                    or reviewed[character]["advance"] != advance
                ):
                    raise PdfReadError("type3_reviewed_glyph_differs")
                if ops:
                    candidates[_shape_key(ops)].append(
                        {
                            "character": character,
                            "font_sha256": digest,
                            "glyph": name,
                            "ops": ops,
                            "advance": advance,
                        }
                    )
    return candidates


def decode_font(
    font: Any,
    reader: PdfReader,
    candidates: dict[Any, list[dict[str, Any]]],
    *,
    programs: dict[tuple[bytes, float, tuple[float, ...]], tuple[Operation, ...]] | None = None,
    decoded: dict[tuple[bytes, float, tuple[float, ...]], dict[str, Any]] | None = None,
    reviewed_programs: dict[str, Any] | None = None,
) -> dict[int, dict[str, Any]]:
    if font.get("/Subtype") != "/Type3" or list(font.get("/FontMatrix", [])) != [1, 0, 0, 1, 0, 0]:
        raise PdfReadError("type3_original_font_matrix")
    encoding = font.get("/Encoding")
    if hasattr(encoding, "get_object"):
        encoding = encoding.get_object()
    if not isinstance(encoding, dict) or set(encoding) - {"/Type", "/Differences"}:
        raise PdfReadError("type3_original_encoding")
    codes = {}
    index = 0
    for item in encoding.get("/Differences", []):
        if isinstance(item, int):
            index = item
        else:
            if index in codes or not 0 <= index <= 255:
                raise PdfReadError("type3_duplicate_character_code")
            codes[index] = str(item)
            index += 1
    if not codes or len(font["/CharProcs"]) > MAXIMUM_GLYPHS:
        raise PdfReadError("type3_original_glyph_inventory")
    output = {}
    for code, name in codes.items():
        first = int(font["/FirstChar"])
        if not first <= code <= int(font["/LastChar"]) or code - first >= len(font["/Widths"]):
            raise PdfReadError("type3_original_width_inventory")
        width = float(font["/Widths"][code - first])
        if not math.isfinite(width):
            raise PdfReadError("type3_original_width")
        stream = font["/CharProcs"][name]
        box = tuple(map(float, font["/FontBBox"]))
        key = (stream.get_data(), width, box)
        if decoded is not None and key in decoded:
            output[code] = copy.deepcopy(decoded[key])
            continue
        if programs is not None and key in programs:
            ops = list(programs[key])
        else:
            ops = _source_program(stream, reader, advance=width, font_box=list(box))
            if programs is not None:
                programs[key] = tuple(ops)
        if not ops:
            output[code] = {"character": " ", "advance": width, "unpainted": True}
            if decoded is not None:
                decoded[key] = copy.deepcopy(output[code])
            continue
        reviewed = (reviewed_programs or {}).get(sha256(stream.get_data()).hexdigest())
        if reviewed is not None:
            if reviewed["width"] != width or reviewed["bbox"] != list(box):
                raise PdfReadError("type3_reviewed_program_differs")
            matches = []
            characters, advances = {reviewed["character"]}, {reviewed["advance"]}
        else:
            matches = [
                candidate
                for candidate in candidates.get(_shape_key(ops), [])
                if _same_shape(ops, candidate["ops"]) or _same_shape(ops, candidate["ops"], True)
            ]
            characters = {candidate["character"] for candidate in matches}
            advances = {candidate["advance"] for candidate in matches}
        if len(characters) != 1 or len(advances) != 1:
            raise PdfReadError("type3_unresolved_printable_glyph")
        output[code] = {
            "character": characters.pop(),
            "advance": advances.pop(),
            "unpainted": False,
            "paint_sha256": sha256(stream.get_data()).hexdigest(),
            "font_sha256s": sorted({candidate["font_sha256"] for candidate in matches}),
            "paint_bounds": [
                min(p[i] for _, points in ops for p in zip(points[::2], points[1::2], strict=True))
                - 0.5 / GRID
                for i in (0, 1)
            ]
            + [
                max(p[i] for _, points in ops for p in zip(points[::2], points[1::2], strict=True))
                + 0.5 / GRID
                for i in (0, 1)
            ],
        }
        if decoded is not None:
            decoded[key] = copy.deepcopy(output[code])
    return output


class _OriginalLayout(TextStateManager):
    """Use native layout without changing source Widths, advances or content."""

    def __init__(self) -> None:
        super().__init__()
        self.saved_text: list[tuple[float, ...]] = []
        self.clips: list[list[float]] = []
        self.glyph_count = 0
        self.painted_glyphs: list[tuple[list[float], bytes]] = []
        self.reviewed_paints: list[tuple[list[float], int, dict[str, Any]]] = []
        self.text_color = (0.0, 0.0, 0.0)
        self.allow_fully_clipped = False
        self.allow_rotated = False
        self.rotated_glyphs: list[dict[str, Any]] = []
        self.clipped_glyphs: list[dict[str, Any]] = []
        self._effective_stack: Any = None
        self._effective_value: list[float] = []

    @property
    def effective_transform(self) -> list[float]:
        # Pinned native add/reset methods replace the ChainMap. Reuse only the
        # exact current stack, without reassociating any matrix multiplication.
        if self._effective_stack is not self.transform_stack:
            self._effective_value = super().effective_transform
            self._effective_stack = self.transform_stack
        return self._effective_value[:]

    def add_q(self) -> None:
        self.saved_text.append(tuple(getattr(self, key) for key in ("Tc", "Tw", "Tz", "TL", "Ts")))
        super().add_q()

    def remove_q(self) -> Any:
        self._effective_stack = None  # Native remove_q alone mutates .maps in place.
        result = super().remove_q()
        self.Tc, self.Tw, self.Tz, self.TL, self.Ts = self.saved_text.pop()
        return result

    def text_state_params(self, value: bytes | str = "") -> Any:
        obj: Any = super().text_state_params(value)
        if value:
            if (
                not isinstance(value, bytes)
                or len(value) != 1
                or (obj.rotated and not self.allow_rotated)
            ):
                raise PdfReadError("type3_unsupported_text_orientation")
            record = obj.font.source_glyphs[value[0]]
            if obj.font_size <= 0 or obj.Tz <= 0:
                raise PdfReadError("type3_invisible_text_scale")
            # Native layout alters rotated matrices for grouping. Visibility and
            # interpretation always bind the actual source execution instead.
            transform = (
                mult(obj.font_size_matrix(), self.effective_transform)
                if obj.rotated
                else obj.render_transform()
            )
            if not all(math.isfinite(number) for number in transform) or (
                transform[0] * transform[3] - transform[1] * transform[2] == 0
            ):
                raise PdfReadError("type3_singular_text_transform")
            if not record["unpainted"]:
                left, bottom, right, top = record["paint_bounds"]
                corners = [
                    (
                        x * transform[0] + y * transform[2] + transform[4],
                        x * transform[1] + y * transform[3] + transform[5],
                    )
                    for x in (left, right)
                    for y in (bottom, top)
                ]
                bounds = [min(p[i] for p in corners) for i in (0, 1)] + [
                    max(p[i] for p in corners) for i in (0, 1)
                ]
                clipped = any(
                    x < clip[0] or x > clip[2] or y < clip[1] or y > clip[3]
                    for clip in self.clips
                    for x, y in corners
                )
                wholly_outside = any(
                    bounds[2] < clip[0]
                    or bounds[0] > clip[2]
                    or bounds[3] < clip[1]
                    or bounds[1] > clip[3]
                    for clip in self.clips
                )
                if clipped and not (self.allow_fully_clipped and wholly_outside):
                    raise PdfReadError("type3_clipped_text")
                if clipped:
                    self.clipped_glyphs.append(
                        {
                            "paint_sha256": record["paint_sha256"],
                            "character": record["character"],
                            "transform": transform,
                            "bounds": bounds,
                            "clips": copy.deepcopy(self.clips),
                            "color": self.text_color,
                        }
                    )
                    obj.text = ""
                else:
                    self.painted_glyphs.append(
                        (
                            bounds,
                            struct.pack(
                                "!13d", *transform, left, bottom, right, top, *self.text_color
                            )
                            + bytes.fromhex(record["paint_sha256"])
                            + record["character"].encode("utf-8"),
                        )
                    )
            if obj.rotated:
                self.rotated_glyphs.append(
                    {
                        "raw": value.hex(),
                        "transform": self.effective_transform,
                        "paint": transform,
                        "text": record["character"],
                        "rotated": True,
                        "program_sha256": record.get("paint_sha256"),
                        "color": list(self.text_color),
                        "font_bounds": record.get("paint_bounds"),
                        "clips": copy.deepcopy(self.clips),
                    }
                )
                obj.text = ""  # Contributed only after the complete region receipt matches.
            self.glyph_count += 1
            # Only the grouping endpoint changes. Native displacement still uses
            # the original font Widths, raw-code-32 Tw and actual Tj/TJ operators.
            last = obj._decoded_value[-1]
            width = obj.word_tx(value) - obj.word_tx(last)
            width += record["advance"] * obj.font_size * obj.Tz / 100
            obj.displaced_tx = mult([1.0, 0.0, 0.0, 1.0, width, 0.0], obj.transform)[4]
        obj.space_tx = abs(obj.font_size * 0.25 * obj.Tz / 100 * obj.transform[0])
        return obj


def _pdf_values(obj: Any, active: tuple[int, ...] = ()) -> Any:
    if isinstance(obj, IndirectObject):
        if obj.idnum in active or len(active) > 16:
            raise PdfReadError("type3_recursive_paint_metadata")
        return _pdf_values(obj.get_object(), (*active, obj.idnum))
    if isinstance(obj, BooleanObject):
        return obj.value
    if isinstance(obj, NullObject):
        return None
    if isinstance(obj, dict):
        data = {
            str(key): _pdf_values(value, active) for key, value in obj.items() if key != "/Length"
        }
        if isinstance(obj, StreamObject):
            data.update(
                encoded_stream_sha256=sha256(obj._data).hexdigest(), encoded_bytes=len(obj._data)
            )
        return data
    if isinstance(obj, (list, tuple)):
        return [_pdf_values(value, active) for value in obj]
    if isinstance(obj, bytes):
        return {"bytes_hex": obj.hex()}
    if isinstance(obj, (float, int)) and not math.isfinite(obj):
        raise PdfReadError("type3_nonfinite_metadata")
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    raise PdfReadError("type3_unsupported_paint_metadata")


def _digest(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _clip_rectangle(
    path: list[dict[str, Any]], *, empty_move: bool = False, quarter_turn: bool = False
) -> list[float]:
    if (
        empty_move
        and len(path) == 2
        and path[0]["operator"] == "m"
        and path[1]["operator"] == "re"
        and path[0]["operands"] == path[1]["operands"][:2]
        and path[0]["ctm"] == path[1]["ctm"]
    ):
        path = path[1:]
    if len(path) != 1 or path[0]["operator"] != "re":
        raise PdfReadError("type3_unsupported_text_clip")
    x, y, width, height = path[0]["operands"]
    a, b, c, d, e, f = path[0]["ctm"]
    if quarter_turn and a == d == 0 and b and c and width and height:
        points = [
            (xx * a + yy * c + e, xx * b + yy * d + f)
            for xx in (x, x + width)
            for yy in (y, y + height)
        ]
        return [min(p[i] for p in points) for i in (0, 1)] + [
            max(p[i] for p in points) for i in (0, 1)
        ]
    if b or c or not a or not d or not width or not height:
        raise PdfReadError("type3_unsupported_text_clip_transform")
    xx, yy = (x * a + e, (x + width) * a + e), (y * d + f, (y + height) * d + f)
    return [min(xx), min(yy), max(xx), max(yy)]


def _page_visible_box(page: Any) -> list[float]:
    boxes = [list(map(float, box)) for box in (page.mediabox, page.cropbox)]
    if any(
        len(box) != 4
        or not all(math.isfinite(number) for number in box)
        or box[0] >= box[2]
        or box[1] >= box[3]
        for box in boxes
    ):
        raise PdfReadError("type3_invalid_page_box")
    visible = [max(box[i] for box in boxes) for i in (0, 1)] + [
        min(box[i] for box in boxes) for i in (2, 3)
    ]
    if visible[0] >= visible[2] or visible[1] >= visible[3]:
        raise PdfReadError("type3_empty_visible_page")
    return visible


def _overlap_receipt(
    manager: _OriginalLayout,
    path: list[dict[str, Any]],
    state: dict[str, Any],
    stroke: bool,
    receipt: dict[str, Any],
) -> None:
    """Bind glyphs intersecting reviewed paint in either execution order."""
    points: list[tuple[float, float]] = []
    padding = 0.0
    for item in path:
        op, values = item["operator"], item["operands"]
        a, b, c, d, e, f = item["ctm"]
        if op == "re":
            x, y, width, height = values
            vertices = [(xx, yy) for xx in (x, x + width) for yy in (y, y + height)]
        else:
            vertices = list(zip(values[::2], values[1::2], strict=True))
        points.extend((x * a + y * c + e, x * b + y * d + f) for x, y in vertices)
        if stroke:
            width = float(state["graphics"].get("w", [1])[0])
            miter = float(state["graphics"].get("M", [10])[0])
            if width <= 0 or miter < 1:
                raise PdfReadError("type3_unsupported_stroke_envelope")
            padding = max(padding, width * miter * math.hypot(a, b, c, d) / 2)
    if not points or any(not math.isfinite(number) for point in points for number in point):
        raise PdfReadError("type3_invalid_paint_footprint")
    bounds = [min(p[i] for p in points) - padding for i in (0, 1)] + [
        max(p[i] for p in points) + padding for i in (0, 1)
    ]
    receipt["overlapped_prior_glyphs_sha256"] = _glyph_overlap_digest(
        manager.painted_glyphs, bounds
    )
    manager.reviewed_paints.append((bounds, len(manager.painted_glyphs), receipt))


def _glyph_overlap_digest(glyphs: list[tuple[list[float], bytes]], bounds: list[float]) -> str:
    digest = sha256()
    for glyph, geometry in glyphs:
        if not (
            glyph[2] < bounds[0]
            or bounds[2] < glyph[0]
            or glyph[3] < bounds[1]
            or bounds[3] < glyph[1]
        ):
            digest.update(geometry)
    return digest.hexdigest()


def _checked_operations(
    page: Any,
    operations: Any,
    manager: _OriginalLayout,
    inventory: dict[str, list[Any]],
    interpretation: dict[str, Any] | None = None,
) -> Any:
    """Finite opaque-text grammar; unsupported paint is a refusal, never dropped."""
    if page.get("/Annots") or page.get("/Group") or page.rotation or page.get("/UserUnit", 1) != 1:
        raise PdfReadError("type3_unaccounted_page_appearance")
    visible_box = _page_visible_box(page)
    state: dict[str, Any] = {"ctm": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0], "clips": [], "graphics": {}}
    stack: list[dict[str, Any]] = []
    path: list[dict[str, Any]] = []
    pending = None
    in_text = False
    text_ops = {
        b"Tf": 2,
        b"Tm": 6,
        b"Tc": 1,
        b"Tw": 1,
        b"Tz": 1,
        b"TL": 1,
        b"Ts": 1,
        b"Td": 2,
        b"TD": 2,
        b"T*": 0,
    }
    graphics_ops = {b"rg": 3, b"RG": 3, b"w": 1, b"J": 1, b"j": 1, b"M": 1, b"d": 2, b"i": 1}
    path_ops = {b"m": 2, b"l": 2, b"c": 6, b"h": 0, b"re": 4}
    paint_ops = {b"n", b"S", b"f"}
    if interpretation:
        path_ops.update({b"v": 4, b"y": 4})
        paint_ops.update({b"s", b"f*"})
        if interpretation.get("closed_fill_stroke"):
            paint_ops.add(b"b")
    for args, op in operations:
        if op == b"q":
            if args or len(stack) >= 64 or path or pending:
                raise PdfReadError("type3_unsupported_graphics_stack")
            stack.append(copy.deepcopy(state))
        elif op == b"Q":
            if args or not stack or path or pending:
                raise PdfReadError("type3_unsupported_graphics_stack")
            state = stack.pop()
        elif op == b"cm":
            if len(args) != 6 or in_text:
                raise PdfReadError("type3_unsupported_graphics_transform")
            state["ctm"] = mult([float(value) for value in args], state["ctm"])
        elif op in path_ops:
            if in_text or len(args) != path_ops[op]:
                raise PdfReadError("type3_unsupported_paint_path")
            path.append(
                {"operator": op.decode(), "operands": _pdf_values(args), "ctm": state["ctm"][:]}
            )
        elif op in {b"W", b"W*"}:
            if args or pending is not None or not path or in_text:
                raise PdfReadError("type3_unsupported_clip")
            pending = op.decode()
        elif op in paint_ops:
            if args or in_text:
                raise PdfReadError("type3_unsupported_paint")
            if op != b"n":
                receipt = {
                    "page": page.page_number + 1,
                    "operator": op.decode(),
                    "path": copy.deepcopy(path),
                    "state": copy.deepcopy(state),
                    "pending_clip": pending,
                }
                _overlap_receipt(manager, path, state, op in {b"S", b"s", b"b"}, receipt)
                inventory["vectors"].append(receipt)
            if pending is not None:
                state["clips"].append({"rule": pending, "path": copy.deepcopy(path)})
            path, pending = [], None
        elif op in graphics_ops:
            if len(args) != graphics_ops[op]:
                raise PdfReadError("type3_unsupported_graphics_parameters")
            state["graphics"][op.decode()] = _pdf_values(args)
            if interpretation and op in {b"rg", b"RG"}:
                # These operators select DeviceRGB, superseding a prior ICC space.
                state["graphics"].pop("cs" if op == b"rg" else "CS", None)
            if interpretation and op == b"rg":
                state["fill_color"] = {"space": "/DeviceRGB", "components": _pdf_values(args)}
        elif interpretation and op in {b"CS", b"cs"}:
            if len(args) != 1:
                raise PdfReadError("type3_unsupported_color_space")
            space = page["/Resources"]["/ColorSpace"][args[0]]
            if len(space) != 2 or space[0] != "/ICCBased":
                raise PdfReadError("type3_unsupported_color_space")
            profile = space[1].get_object()
            if (
                profile.get("/N") != 3
                or profile.get("/Alternate") != "/DeviceRGB"
                or sha256(profile.get_data()).hexdigest() != interpretation.get("icc_sha256")
            ):
                raise PdfReadError("type3_unreviewed_color_profile")
            state["graphics"][op.decode()] = _pdf_values(space)
            if op == b"cs":
                state["fill_color"] = {
                    "space": interpretation["icc_sha256"],
                    "components": [0, 0, 0],
                }
        elif interpretation and op in {b"SCN", b"scn"}:
            if (
                len(args) != 3
                or any(not 0 <= float(value) <= 1 for value in args)
                or ("cs" if op == b"scn" else "CS") not in state["graphics"]
            ):
                raise PdfReadError("type3_unsupported_color_operands")
            state["graphics"][op.decode()] = _pdf_values(args)
            if op == b"scn":
                state["fill_color"] = {
                    "space": interpretation["icc_sha256"],
                    "components": _pdf_values(args),
                }
        elif op == b"gs":
            if len(args) != 1:
                raise PdfReadError("type3_unsupported_extgstate")
            values = _pdf_values(page["/Resources"]["/ExtGState"][args[0]])
            allowed = {
                "/Type": "/ExtGState",
                "/OP": False,
                "/op": False,
                "/OPM": 1,
                "/SA": False,
                "/SM": 0.02,
            }
            if not isinstance(values, dict) or any(
                key not in allowed or value != allowed[key] for key, value in values.items()
            ):
                raise PdfReadError("type3_unsupported_visibility_state")
            state["graphics"].update(values)
        elif op == b"Do":
            if len(args) != 1 or in_text:
                raise PdfReadError("type3_unsupported_xobject")
            obj = page["/Resources"]["/XObject"][args[0]]
            if obj.get("/Subtype") != "/Image" or obj.get("/SMask") or obj.get("/Mask"):
                raise PdfReadError("type3_unaccounted_nontext_content")
            descriptor = _pdf_values(obj)
            receipt = {
                "page": page.page_number + 1,
                "page_media_box": _pdf_values(page.mediabox),
                "page_crop_box": _pdf_values(page.cropbox),
                "page_rotation": page.rotation,
                "descriptor": descriptor,
                "descriptor_sha256": _digest(descriptor),
                "state": copy.deepcopy(state),
            }
            _overlap_receipt(
                manager,
                [{"operator": "re", "operands": [0, 0, 1, 1], "ctm": state["ctm"]}],
                state,
                False,
                receipt,
            )
            inventory["images"].append(receipt)
        elif op in {b"BT", b"ET"}:
            if args or (op == b"BT") == in_text or path or pending:
                raise PdfReadError("type3_text_object_balance")
            in_text = op == b"BT"
        elif op in text_ops:
            if len(args) != text_ops[op]:
                raise PdfReadError("type3_unsupported_text_parameters")
            if op == b"Tf" and args[0] not in page["/Resources"].get("/Font", {}):
                raise PdfReadError("type3_missing_font")
        elif op == b"Tr":
            # Only ordinary opaque filling is in this interpretation grammar.
            if args != [0]:
                raise PdfReadError("type3_invisible_or_clipping_text")
        elif op in {b"Tj", b"TJ"}:
            if not in_text or len(args) != 1:
                raise PdfReadError("type3_text_outside_object")
            parts = [args[0]] if op == b"Tj" else args[0]
            if not isinstance(parts, list) or any(
                not isinstance(part, (bytes, int, float)) for part in parts
            ):
                raise PdfReadError("type3_unsupported_text_encoding")
            if interpretation and state.get("fill_color", {}).get("space") != interpretation.get(
                "text_color_space", interpretation.get("icc_sha256")
            ):
                raise PdfReadError("type3_unreviewed_text_color_space")
            color = (
                state["fill_color"]["components"]
                if interpretation
                else state["graphics"].get("rg", [0, 0, 0])
            )
            colors = (
                interpretation["text_colors"]
                if interpretation
                else ([0, 0, 0], [0.13725, 0.12157, 0.12549], [0.11765, 0.11765, 0.11765])
            )
            if color not in colors:
                raise PdfReadError("type3_unreviewed_text_color")
            manager.text_color = tuple(color)
            manager.clips = [visible_box] + [
                _clip_rectangle(
                    clip["path"],
                    empty_move=bool(interpretation),
                    quarter_turn=bool(interpretation and interpretation.get("rotation")),
                )
                for clip in state["clips"]
            ]
        else:
            raise PdfReadError("type3_unsupported_page_operator:" + op.decode(errors="replace"))
        _pdf_values(args)  # Reject nonfinite numeric operands before native layout.
        yield args, op
    if stack or in_text or path or pending:
        raise PdfReadError("type3_unclosed_page_state")


def _install_mapping(font: Any, mapping: dict[int, dict[str, Any]]) -> None:
    pairs = [
        f"<{code:02x}> <{row['character'].encode('utf-16-be').hex()}>"
        for code, row in mapping.items()
    ]
    cmap = "1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
    for offset in range(0, len(pairs), 100):
        chunk = pairs[offset : offset + 100]
        cmap += f"{len(chunk)} beginbfchar\n" + "\n".join(chunk) + "\nendbfchar\n"
    stream = DecodedStreamObject()
    stream.set_data(cmap.encode())
    font[NameObject("/ToUnicode")] = stream


def _glyph_operations(operations: Any) -> Any:
    for args, op in operations:
        if op == b"Tj":
            parts = []
            for code in args[0]:
                parts.extend([bytes([code]), 0])
            yield [parts], b"TJ"
        elif op == b"TJ":
            parts = []
            for part in args[0]:
                if isinstance(part, bytes):
                    for index, code in enumerate(part):
                        if index:
                            parts.append(0)
                        parts.append(bytes([code]))
                else:
                    parts.append(part)
            if parts and isinstance(parts[-1], bytes):
                parts.append(0)
            yield [parts], op
        else:
            yield args, op


def _layout_page(
    page: Any,
    mappings: dict[int, Any],
    operations: Any,
    inventory: dict[str, list[Any]],
    *,
    interpretation: dict[str, Any] | None = None,
    text_regions: list[dict[str, Any]] | None = None,
    reviewed_rotated: list[dict[str, Any]] | None = None,
) -> str:
    fonts = page._layout_mode_fonts()
    for key, font in fonts.items():
        source = page["/Resources"]["/Font"][key]
        mapping = mappings[page["/Resources"]["/Font"].raw_get(key).idnum]
        font.character_widths = {key: width * 1000 for key, width in font.character_widths.items()}
        font.space_char = (
            font.encoding.get(32, "\uffff")
            if isinstance(font.encoding, dict)
            else bytes([32]).decode(font.encoding)
        )
        first, last = int(source["/FirstChar"]), int(source["/LastChar"])
        font.space_width = float(source["/Widths"][32 - first]) * 1000 if first <= 32 <= last else 0
        font.source_glyphs = mapping
    manager = _OriginalLayout()
    manager.allow_fully_clipped = bool(interpretation)
    manager.allow_rotated = reviewed_rotated is not None
    manager.clips = [_page_visible_box(page)]
    ops = iter(
        _glyph_operations(_checked_operations(page, operations, manager, inventory, interpretation))
    )
    groups: list[BTGroup] = []
    for args, op in ops:
        if op in (b"BT", b"q"):
            bts, _ = recurse_to_target_op(
                ops, manager, b"ET" if op == b"BT" else b"Q", fonts, False
            )
            groups.extend(bts)
        elif op == b"Tf":
            manager.set_font(fonts[args[0]], args[1])
        else:
            manager.set_state_param(op, args)
    for bounds, start, receipt in manager.reviewed_paints:
        receipt["overlapped_later_glyphs_sha256"] = _glyph_overlap_digest(
            manager.painted_glyphs[start:], bounds
        )
    if reviewed_rotated is not None and manager.rotated_glyphs != reviewed_rotated:
        raise PdfReadError("type3_unreviewed_rotated_text")
    if interpretation:
        inventory.setdefault("clipped", []).extend(
            dict(row, page=page.page_number + 1) for row in manager.clipped_glyphs
        )
    for region in text_regions or []:
        x, y, width, height = region["rectangle"]
        visible = _page_visible_box(page)
        if not (
            width > 0
            and height > 0
            and visible[0] <= x < x + width <= visible[2]
            and visible[1] <= y < y + height <= visible[3]
        ):
            raise PdfReadError("type3_interpreted_text_position")
        lines = region["text"].splitlines()
        for index, line in enumerate(lines):
            groups.append(
                cast(
                    BTGroup,
                    {
                        "tx": x,
                        "ty": y + height - (index + 1) * height / len(lines),
                        "displaced_tx": x + width,
                        "font_size": height / len(lines),
                        "font_height": height / len(lines),
                        "flip_sort": 1,
                        "text": line,
                    },
                )
            )
    if not groups:
        return ""
    minimum = min(row["tx"] for row in groups)
    groups = [
        cast(BTGroup, dict(row, tx=row["tx"] - minimum, displaced_tx=row["displaced_tx"] - minimum))
        for row in sorted(
            groups, key=lambda row: (row["ty"] * row["flip_sort"], -row["tx"]), reverse=True
        )
    ]
    rows = _layout_mode.y_coordinate_groups(groups)
    for y, parts in rows.items():
        merged = cast(BTGroup, dict(parts[0]))
        for part in parts[1:]:
            gap = part["tx"] - merged["displaced_tx"]
            space = abs(part["font_height"]) * 0.25
            merged["text"] += " " * max(0, round(gap / space)) + part["text"]
            merged["displaced_tx"] = part["displaced_tx"]
        rows[y] = [merged]
    return _layout_mode.fixed_width_page(rows, _layout_mode.fixed_char_width(groups), True, 1)


def _reviewed_page_operations(page: Any, reader: PdfReader, grammar: dict[str, Any]) -> Any:
    rotation = grammar.get("rotation")
    if rotation is None:
        return ContentStream(page.get_contents(), reader, "bytes").operations
    if (
        page.rotation != rotation["degrees"]
        or list(page.mediabox) != rotation["media_box"]
        or list(page.cropbox) != rotation["crop_box"]
        or page.get("/Annots")
        or page.get("/Group")
        or page.get("/UserUnit", 1) != 1
    ):
        raise PdfReadError("type3_reviewed_page_geometry_differs")
    _page_visible_box(page)
    page.transfer_rotation_to_content()
    stream = ContentStream(page.get_contents(), reader, "bytes")
    args, operator = stream.operations[1]
    # Native trigonometry produces near-zero residuals at right angles. Check
    # that generated operation before using the exact reviewed orthogonal map.
    if (
        operator != b"cm"
        or len(args) != 6
        or any(
            not math.isfinite(float(a)) or abs(float(a) - b) > 1e-10
            for a, b in zip(args, rotation["matrix"], strict=True)
        )
    ):
        raise PdfReadError("type3_page_rotation_transform_differs")
    stream.operations[1] = ([FloatObject(value) for value in rotation["matrix"]], b"cm")
    page[NameObject("/Contents")] = stream
    return stream.operations


def decode_pages(
    content: bytes, font_content: bytes, *, interpreted_paint: dict[str, Any]
) -> list[str]:
    """Unbounded inner reader; call only inside the existing bounded PDF child."""
    with (
        PdfReader(io.BytesIO(content)) as reader,
        PdfReader(io.BytesIO(font_content)) as font_reader,
    ):
        if not 0 < len(reader.pages) <= 10_000 or not 0 < len(font_reader.pages) <= 10_000:
            raise PdfReadError("type3_page_limit")
        interpretation = None
        if "reviewed_content_sha256" in interpreted_paint:
            with Path(__file__).with_name("reviewed_pdf_pages.json").open("rb") as stream:
                payload = stream.read(1_000_001)
            if len(payload) > 1_000_000:
                raise PdfReadError("type3_interpretation_record_limit")
            records = json.loads(payload)
            interpretation = records.get(interpreted_paint["reviewed_content_sha256"])
            if (
                not isinstance(interpretation, dict)
                or _digest(interpretation) != interpreted_paint["reviewed_content_sha256"]
            ):
                raise PdfReadError("type3_interpretation_record_differs")
        candidates = font_candidates(
            font_reader, semantics=interpretation["semantics"] if interpretation else None
        )
        mappings: dict[int, Any] = {}
        programs: dict[tuple[bytes, float, tuple[float, ...]], tuple[Operation, ...]] = {}
        # Successful records belong only to this reader and fixed candidate set.
        decoded: dict[tuple[bytes, float, tuple[float, ...]], dict[str, Any]] = {}
        output = []
        inventory: dict[str, list[Any]] = {"images": [], "vectors": []}
        for page_number, page in enumerate(reader.pages, 1):
            for ref in cast(Any, page["/Resources"]).get("/Font", {}).values():
                if ref.idnum not in mappings:
                    mappings[ref.idnum] = decode_font(
                        ref.get_object(),
                        reader,
                        candidates,
                        programs=programs,
                        decoded=decoded,
                        reviewed_programs=interpretation.get("source_programs")
                        if interpretation
                        else None,
                    )
                    _install_mapping(ref.get_object(), mappings[ref.idnum])
            operations = _reviewed_page_operations(
                page, reader, interpretation["grammar"] if interpretation else {}
            )
            number = str(page_number)
            image_only = interpretation["image_pages"].get(number) if interpretation else None
            before = {key: len(inventory[key]) for key in ("images", "vectors")}
            text = _layout_page(
                page,
                mappings,
                operations,
                inventory,
                interpretation=interpretation["grammar"] if interpretation else None,
                text_regions=interpretation["text_regions"].get(number, [])
                if interpretation
                else None,
                reviewed_rotated=interpretation["rotated_glyphs"].get(number, [])
                if interpretation and "rotated_glyphs" in interpretation
                else None,
            )
            if image_only is not None:
                if (
                    text.strip()
                    or any(op in {b"Tj", b"TJ"} for _, op in operations)
                    or len(inventory["images"]) - before["images"] != 1
                    or len(inventory["vectors"]) != before["vectors"]
                    or _digest(inventory["images"][-1]) != image_only["paint_sha256"]
                ):
                    raise PdfReadError("type3_image_only_page_differs")
                text = image_only["text"]
            output.append(text)
        observed = {
            "pages": len(reader.pages),
            "images_sha256": _digest(inventory["images"]),
            "vectors_sha256": _digest(inventory["vectors"]),
        }
        if interpretation:
            observed |= {
                "reviewed_content_sha256": _digest(interpretation),
                "clipped_glyphs_sha256": _digest(inventory.get("clipped", [])),
            }
        if observed != interpreted_paint:
            raise PdfReadError("type3_unreviewed_nontext_paint")
        return output


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(2)
    result: list[str] | dict[str, str]
    try:
        sources = []
        for path in sys.argv[1:3]:
            with Path(path).open("rb") as stream:
                raw = stream.read(100_000_001)
            if len(raw) > 100_000_000:
                raise PdfReadError("bounded_pdf_input_limit")
            sources.append(raw)
        with Path(sys.argv[3]).open("rb") as stream:
            paint = json.loads(stream.read(10_001))
        result = decode_pages(*sources, interpreted_paint=paint)
    except (PdfReadError, KeyError, ValueError, TypeError, IndexError) as error:
        result = {
            "failure": str(error)
            if isinstance(error, PdfReadError)
            else "type3_invalid_source_structure"
        }
    sys.stdout.write(json.dumps(result))
