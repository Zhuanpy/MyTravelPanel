"""
公开页面缩略图：首次访问时生成 WebP 小图并存盘，之后由 nginx 直接发静态文件

缩略图存放在 static/uploads/thumbs/<宽度>/<原路径>.webp，可随时整个删除，会自动重建；
原图不改动，点开大图和打印仍用原图。
"""
import mimetypes
import os
import uuid

from flask import current_app, url_for

mimetypes.add_type('image/webp', '.webp')  # 部分 Windows Python 不认识 webp

# 只允许固定宽度，避免被人用任意尺寸刷满磁盘
THUMB_WIDTHS = (480, 640, 960)
THUMB_ROOT = 'uploads/thumbs'
_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp')


def _normalize(path):
    """转成相对 static 的路径；不是 uploads 下的图片则返回 None"""
    path = str(path or '').replace('\\', '/').lstrip('/')
    if path.startswith('static/'):
        path = path[7:]
    if not path.startswith('uploads/') or path.startswith(THUMB_ROOT + '/'):
        return None
    if '..' in path.split('/') or not path.lower().endswith(_IMAGE_EXTS):
        return None
    return path


def _paths(path, width):
    """返回 (原图磁盘路径, 缩略图磁盘路径, 缩略图相对路径)"""
    rel = f'{THUMB_ROOT}/{width}/{path[len("uploads/"):]}.webp'
    static = current_app.static_folder
    return os.path.join(static, path), os.path.join(static, rel), rel


def _is_fresh(src, dst):
    try:
        return os.path.getmtime(dst) >= os.path.getmtime(src)
    except OSError:
        return False


def thumb_url(path, width=480):
    """模板用：缩略图已存在就给静态地址，否则给会现场生成的地址；不适用时退回原图"""
    original = current_app.jinja_env.filters['image_url'](path)
    rel_src = _normalize(path)
    if not rel_src or width not in THUMB_WIDTHS:
        return original
    src, dst, rel = _paths(rel_src, width)
    if _is_fresh(src, dst):
        return url_for('static', filename=rel)
    if not os.path.isfile(src):
        return original
    return url_for('public.thumbnail', width=width, path=rel_src)


def ensure_thumb(path, width):
    """生成缩略图，返回相对 static 的路径；原图不存在或参数不合法返回 None，图片损坏则抛异常"""
    from PIL import Image, ImageOps

    path = _normalize(path)
    if not path or width not in THUMB_WIDTHS:
        return None
    src, dst, rel = _paths(path, width)
    if not os.path.isfile(src):
        return None
    if _is_fresh(src, dst):
        return rel

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = f'{dst}.{uuid.uuid4().hex}.tmp'
    try:
        with Image.open(src) as img:
            img.draft('RGB', (width * 2, width * 2))  # JPEG 按缩小比例解码，省 CPU
            img = ImageOps.exif_transpose(img)
            img = img.convert('RGBA' if img.mode in ('RGBA', 'LA', 'P') else 'RGB')
            if img.width > width:
                img = img.resize((width, max(1, round(img.height * width / img.width))), Image.Resampling.LANCZOS)
            img.save(tmp, 'WEBP', quality=75)
        os.replace(tmp, dst)  # 原子替换，多个请求同时生成也不会读到半张图
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return rel
