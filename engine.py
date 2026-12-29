"""Raster watermark pipeline shared by preview and batch export."""
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
import math
import os
import re
import tempfile

import pymupdf as fitz
from PIL import Image
from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath
from image_watermarks import ImageWatermark, image_geometry, load_images, oriented_rgba, tiled_rects

SUPPORTED = {'.pdf', '.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tif', '.tiff'}


@dataclass(frozen=True)
class Options:
    text: str = '水印'
    family: str = '微软雅黑'
    size: float = 96
    opacity: int = 25
    angle: int = -30
    color: str = '#969696'
    tiled: bool = True
    columns: int = 4
    rows: int = 3
    dpi: int = 100
    compression: int = 20
    pages: str = ''
    text_enabled: bool = True
    image_watermarks: tuple[ImageWatermark, ...] = ()


def options_from_dict(values):
    if not isinstance(values, dict) or not isinstance(values.get('image_watermarks', []), (list, tuple)):
        raise ValueError('水印设置格式不正确。')
    values = dict(values)
    values['image_watermarks'] = tuple(ImageWatermark(**item) for item in values.get('image_watermarks', []))
    if len({item.uid for item in values['image_watermarks']}) != len(values['image_watermarks']):
        raise ValueError('图片水印标识重复。')
    options = Options(**values)
    if (not all(isinstance(v, str) for v in (options.text, options.family, options.pages, options.color))
            or not re.fullmatch(r'#[0-9a-fA-F]{6}', options.color)
            or type(options.text_enabled) is not bool or type(options.tiled) is not bool
            or type(options.size) not in (float, int) or not 6 <= options.size <= 600):
        raise ValueError('文字水印设置无效。')
    for value, minimum, maximum in (
        (options.opacity, 1, 100), (options.angle, -180, 180),
        (options.columns, 1, 20), (options.rows, 1, 20),
        (options.dpi, 72, 600), (options.compression, 0, 100),
    ):
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError('水印设置超出范围。')
    return options


def validate_options(options, preview_assets=None):
    # No watermark at all is allowed: export then only rasterizes/flattens
    # and compresses (e.g. text disabled and no image watermark enabled).
    return load_images(options.image_watermarks, preview_assets)


class Cancelled(Exception):
    pass


def page_ranges(spec):
    if not spec.strip():
        return []
    spec = spec.replace('，', ',').replace('、', ',').replace('–', '-').replace('—', '-')
    ranges = []
    for part in spec.split(','):
        match = re.fullmatch(r'\s*(\d+)\s*(?:-\s*(\d+)\s*)?', part)
        if not match:
            raise ValueError('页码格式不正确，请使用 1-3,5,8 这样的格式。')
        first = int(match[1])
        last = int(match[2] or first)
        if first < 1 or last < first:
            raise ValueError(f'页码范围无效：{part.strip()}。')
        ranges.append((first, last))
    return ranges


def selected_pages(spec, count):
    ranges = page_ranges(spec)
    if not ranges:
        return list(range(count))
    chosen = set()
    for first, last in ranges:
        if last > count:
            raise ValueError(f'页码超出范围：{last}，此文件共 {count} 页。')
        chosen.update(range(first - 1, last))
    return sorted(chosen)


def png_bytes(image):
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, 'PNG'):
        raise RuntimeError('无法编码页面图片。')
    buffer.close()
    return bytes(data)


def compression_quality(options):
    return round(100 - options.compression * 0.65)


def pdf_image_bytes(image, options):
    rgb = image.convertToFormat(QImage.Format.Format_RGB888)
    if options.compression == 0:
        return png_bytes(rgb)
    pixels = Image.frombytes('RGB', (rgb.width(), rgb.height()), bytes(rgb.bits()),
                             'raw', 'RGB', rgb.bytesPerLine(), 1)
    data = BytesIO()
    pixels.save(data, format='JPEG', quality=compression_quality(options), subsampling=0, optimize=True)
    return data.getvalue()


def pdf_image(page, dpi):
    # Refuse unexpectedly huge rasters before allocating hundreds of MB.
    if math.ceil(page.rect.width * dpi / 72) * math.ceil(page.rect.height * dpi / 72) > 100_000_000:
        raise ValueError('此页面在所选分辨率下过大，请降低 DPI 后重试。')
    pix = page.get_pixmap(dpi=round(dpi), colorspace=fitz.csRGB, alpha=False)
    return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()


def pil_image(image):
    rgba = oriented_rgba(image)
    return QImage(rgba.tobytes(), rgba.width, rgba.height, rgba.width * 4,
                  QImage.Format.Format_RGBA8888).copy()


def rgba_frame(image):
    """Copy straight-alpha pixels into Pillow before the local QImage expires."""
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return Image.frombytes('RGBA', (rgba.width(), rgba.height()), rgba.constBits(),
                           'raw', 'RGBA', rgba.bytesPerLine(), 1)


def watermark(image, options, dpi, image_assets=None):
    result = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(result)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        font = QFont(options.family)
        font.setPixelSize(max(1, round(options.size * dpi / 72)))
        path = QPainterPath()
        for line_number, line in enumerate(options.text.splitlines()):
            path.addText(QPointF(0, line_number * font.pixelSize() * 1.3), font, line)
        bounds = path.boundingRect()
        color = QColor(options.color)
        color.setAlphaF(options.opacity / 100)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        columns = options.columns if options.tiled else 1
        rows = options.rows if options.tiled else 1
        for row in range(rows if options.text_enabled and options.text.strip() else 0):
            for column in range(columns):
                painter.save()
                painter.translate((column + 0.5) * result.width() / columns,
                                  (row + 0.5) * result.height() / rows)
                painter.rotate(options.angle)
                painter.translate(-bounds.center())
                painter.drawPath(path)
                painter.restore()
        assets = load_images(options.image_watermarks) if image_assets is None else image_assets
        # The first list entry is in front, matching the image layer list.
        for mark in reversed(options.image_watermarks):
            if not mark.enabled:
                continue
            picture = assets[mark.uid]
            rects = (tiled_rects(mark, result.width(), result.height(), picture) if mark.tiled else
                     [image_geometry(mark, result.width(), result.height(), picture)])
            for rect in rects:
                painter.save()
                painter.setOpacity(mark.opacity / 100)
                painter.translate(rect.center())
                painter.rotate(mark.rotation)
                painter.drawImage(QRectF(-rect.width()/2,-rect.height()/2,rect.width(),rect.height()), picture)
                painter.restore()
    finally:
        painter.end()
    return result


def _preview_base(source, page_index, pdf_dpi):
    if source.suffix.lower() == '.pdf':
        with fitz.open(source) as doc:
            if doc.needs_pass:
                raise ValueError('此 PDF 需要密码，请先解密后再添加。')
            page = doc[page_index]
            # Preview dpi is chosen independently while retaining physical text size.
            dpi = max(1, min(pdf_dpi, int(1600 * 72 / max(page.rect.width, page.rect.height))))
            return pdf_image(page, dpi), dpi, len(doc)
    with Image.open(source) as original:
        original.seek(page_index)
        image = pil_image(original)
    scale = min(1, 1600 / max(image.width(), image.height()))
    image = image.scaled(max(1, round(image.width() * scale)), max(1, round(image.height() * scale)),
                         Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return image, scale, None


class PreviewCache:
    """Keep only the current unmarked thumbnail, scoped to one window."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.key = self.base = None
        self.allowed = False

    def get(self, source, page_index, pdf_dpi):
        stat = source.stat()
        key = (source, stat.st_ino, stat.st_size, stat.st_mtime_ns, page_index, pdf_dpi)
        if key != self.key:
            self.base = _preview_base(source, page_index, pdf_dpi)
            self.key = key
        return self.base


def preview(source, page_index, options, include_images=True, cache=None):
    source = Path(source)
    pdf_dpi = min(options.dpi, 100) if source.suffix.lower() == '.pdf' else None
    load = cache.get if cache is not None else _preview_base
    image, scale, count = load(source, page_index, pdf_dpi)
    allowed = count is None or page_index in selected_pages(options.pages, count)
    if cache is not None:
        cache.allowed = allowed
    if not allowed:
        return QImage(image)
    if not include_images:
        options = replace(options, image_watermarks=())
    return watermark(image, options, scale if count is not None else options.dpi * scale)


def _frame_count(image, source):
    count = getattr(image, 'n_frames', 1)
    if count > 1 and Path(source).suffix.lower() not in {'.tif', '.tiff'}:
        raise ValueError('暂不支持动态图片，请先转成静态图片；多页 TIFF 可以直接处理。')
    return count


def page_count(source):
    if Path(source).suffix.lower() == '.pdf':
        with fitz.open(source) as doc:
            if doc.needs_pass:
                raise ValueError('此 PDF 需要密码，请先解密后再添加。')
            return len(doc)
    with Image.open(source) as image:
        return _frame_count(image, source)


def unique_destination(folder, source):
    candidate = folder / f'{source.stem}_水印{source.suffix.lower()}'
    counter = 2
    while candidate.exists():
        candidate = folder / f'{source.stem}_水印_{counter}{source.suffix.lower()}'
        counter += 1
    return candidate


def export_file(source, folder, options, progress=lambda done,total: None, cancelled=lambda: False, image_assets=None):
    source, folder = Path(source), Path(folder)
    if image_assets is None:
        image_assets = validate_options(options)
    folder.mkdir(parents=True, exist_ok=True)
    destination = unique_destination(folder, source)
    descriptor, temporary = tempfile.mkstemp(prefix='.watermark-', suffix=source.suffix, dir=folder)
    os.close(descriptor)
    try:
        if source.suffix.lower() == '.pdf':
            with fitz.open(source) as doc, fitz.open() as output:
                if doc.needs_pass:
                    raise ValueError('此 PDF 需要密码，请先解密后再添加。')
                chosen = set(selected_pages(options.pages, len(doc)))
                for index, page in enumerate(doc):
                    if cancelled():
                        raise Cancelled()
                    image = pdf_image(page, options.dpi)
                    if index in chosen:
                        image = watermark(image, options, options.dpi, image_assets)
                    new_page = output.new_page(width=page.rect.width, height=page.rect.height)
                    # Discard the opaque alpha channel so PDF contains no mask/layer.
                    image = image.convertToFormat(QImage.Format.Format_RGB888)
                    new_page.insert_image(new_page.rect, stream=pdf_image_bytes(image, options))
                    progress(index + 1, len(doc))
                if cancelled():
                    raise Cancelled()
                output.set_metadata({'title': source.stem + '（水印已合并）', 'creator': '水印工坊'})
                output.save(temporary, garbage=4, deflate=True)
        else:
            frames = []
            with Image.open(source) as original:
                total = _frame_count(original, source)
                for index in range(total):
                    if cancelled():
                        raise Cancelled()
                    original.seek(index)
                    image = watermark(pil_image(original), options, options.dpi, image_assets)
                    frame = rgba_frame(image)
                    del image
                    if source.suffix.lower() in {'.jpg', '.jpeg', '.bmp'}:
                        background = Image.new('RGB', frame.size, 'white')
                        background.paste(frame, mask=frame.getchannel('A'))
                        frame = background
                    frames.append(frame)
                    progress(index + 1, total)
            if cancelled():
                raise Cancelled()
            kwargs = {'dpi': (options.dpi, options.dpi)}
            if source.suffix.lower() in {'.jpg', '.jpeg'}:
                kwargs.update(quality=compression_quality(options), subsampling=0, optimize=True)
            elif source.suffix.lower() == '.webp':
                kwargs.update(lossless=options.compression == 0, quality=compression_quality(options), method=6)
            elif source.suffix.lower() == '.png':
                kwargs.update(compress_level=9)
            elif source.suffix.lower() in {'.tif', '.tiff'}:
                kwargs.update(compression='tiff_deflate', save_all=True, append_images=frames[1:])
            frames[0].save(temporary, **kwargs)
        if cancelled():
            raise Cancelled()
        # Windows rename fails if another export acquired the same destination.
        os.rename(temporary, destination)
        return destination
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
