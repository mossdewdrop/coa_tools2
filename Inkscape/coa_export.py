#!/usr/bin/env python3
# coding=utf-8

import os
import re
import json
import uuid
import math
import tempfile
import subprocess
import shutil
from collections import OrderedDict

import inkex
from inkex.command import inkscape, ProgramRunError

class BatchExportMetadata(inkex.EffectExtension):
    def add_arguments(self, pars):
        pars.add_argument("--export_path", type=str, default="~/")
        pars.add_argument("--export_name", type=str, default="Actor_Goblin")
        pars.add_argument("--suffix", type=str, default="")
        pars.add_argument("--dpi", type=int, default=96)
        pars.add_argument("--overwrite", type=inkex.Boolean, default=True)

    def find_inkscape_bin(self):
        # 1. 优先尝试环境变量
        bin_path = os.environ.get("INKSCAPE_COMMAND")
        if bin_path and os.path.exists(bin_path):
            return bin_path
            
        # 2. 检查系统 PATH
        bin_path = shutil.which("inkscape")
        if bin_path:
            return bin_path
            
        # 3. 常见系统默认安装路径
        if os.name == 'nt':  # Windows
            paths = [
                r"C:\Program Files\Inkscape\bin\inkscape.exe",
                r"C:\Program Files\Inkscape\inkscape.exe",
                r"C:\Program Files (x86)\Inkscape\bin\inkscape.exe",
                r"C:\Program Files (x86)\Inkscape\inkscape.exe",
            ]
            for p in paths:
                if os.path.exists(p):
                    return p
        else:  # macOS / Linux
            paths = [
                "/Applications/Inkscape.app/Contents/Resources/bin/inkscape",
                "/Applications/Inkscape.app/Contents/MacOS/inkscape",
                "/usr/bin/inkscape",
                "/usr/local/bin/inkscape",
            ]
            for p in paths:
                if os.path.exists(p):
                    return p
                    
        return "inkscape"

    def query_visual_bboxes(self, svg_path, node_ids):
        """
        使用 Inkscape CLI --query-all 批量查询元素的视觉边界框。
        视觉边界框包含描边等渲染效果，与 --export-id 的导出裁剪区域一致。

        返回 dict {node_id: {'x': x, 'y': y, 'width': w, 'height': h}}
        坐标和尺寸单位为 SVG 用户单位（px = user unit/page coordinate）。
        """
        if not node_ids:
            return None
        inkscape_bin = self.find_inkscape_bin()
        # Windows 上优先用 inkscape.com（控制台版本），inkscape.exe 可能在
        # 无 GUI 环境下无法完成查询
        if os.name == 'nt':
            com_path = os.path.join(os.path.dirname(inkscape_bin), 'inkscape.com')
            if os.path.exists(com_path):
                inkscape_bin = com_path

        cmd = [inkscape_bin, svg_path, "--query-all"]

        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        result = subprocess.run(
            cmd, check=True, capture_output=True, text=True, startupinfo=startupinfo
        )

        lookup = set(node_ids)
        results = {}
        for line in result.stdout.strip().split('\n'):
            line = line.strip()
            if not line:
                continue
            # 格式: "id,x,y,w,h"
            parts = line.split(',')
            if len(parts) < 5:
                continue
            qid = parts[0].strip()
            if qid in lookup:
                results[qid] = {
                    'x': float(parts[1]),
                    'y': float(parts[2]),
                    'width': float(parts[3]),
                    'height': float(parts[4]),
                }
                if len(results) == len(node_ids):
                    break

        return results if results and len(results) == len(node_ids) else None

    def is_node_visible(self, node):
        """
        检查节点是否为可见状态。

        Inkscape 在图层面板点击"眼睛图标"隐藏元素时，
        会在 style 中写入 display:none。同时兼容 SVG
        标准属性 visibility 和 display。
        """
        if node is None:
            return False

        # 1. 检查 style 属性中的 display 和 visibility
        style = node.get('style', '')
        if style:
            if re.search(r'display\s*:\s*none', style, re.IGNORECASE):
                return False
            if re.search(r'visibility\s*:\s*(hidden|collapse)', style, re.IGNORECASE):
                return False

        # 2. 检查独立 display 属性
        display = node.get('display', '')
        if display and display.lower() == 'none':
            return False

        # 3. 检查独立 visibility 属性
        visibility = node.get('visibility', '')
        if visibility and visibility.lower() in ('hidden', 'collapse'):
            return False

        return True

    def get_safe_bbox(self, node):
        """
        获取节点在 SVG 根坐标系（用户坐标系）中的几何边界框。
        用于过滤有效导出节点，不使用描边扩展。
        """
        if node is None or not hasattr(node, 'bounding_box'):
            return None
        bbox_attr = node.bounding_box
        if callable(bbox_attr):
            try:
                _parent = node.getparent()
                if _parent is not None and hasattr(_parent, 'composed_transform'):
                    return bbox_attr(_parent.composed_transform())
            except Exception:
                pass
            return bbox_attr()
        return bbox_attr

    def inkscape_command(self, svg_path, *args):
        inkscape_bin = self.find_inkscape_bin()
        if os.name == 'nt':
            com_path = os.path.join(os.path.dirname(inkscape_bin), 'inkscape.com')
            if os.path.exists(com_path):
                inkscape_bin = com_path
        return [inkscape_bin, svg_path] + list(args)

    def measured_bbox(self, svg_path, temp_svg_path, node_id, visual_bboxes):
        """Measure the document Inkscape actually renders, not a transform we redraw."""
        if visual_bboxes and node_id in visual_bboxes:
            return visual_bboxes[node_id]
        result = subprocess.run(
            self.inkscape_command(temp_svg_path, '--query-all'),
            check=True, capture_output=True, text=True,
        )
        for line in result.stdout.splitlines():
            parts = line.split(',')
            if len(parts) == 5 and parts[0].strip() == node_id:
                values = [float(v) for v in parts[1:]]
                return {'x': values[0], 'y': values[1], 'width': values[2], 'height': values[3]}
        raise ValueError('Inkscape did not return a visual bbox for ' + node_id)

    def effect(self):
        # 1. 智能提取选中的元素或活动图层
        selected_elements = []
        if self.svg.selection:
            # 优先从画布选中项中按渲染顺序提取元素
            if hasattr(self.svg.selection, 'rendering_order'):
                selected_elements = list(self.svg.selection.rendering_order())
            elif hasattr(self.svg.selection, 'paint_order'):
                selected_elements = list(self.svg.selection.paint_order())
            else:
                selected_elements = list(self.svg.selection.values())
        else:
            # 若画布无选中，则获取用户在图层面板中选中的当前活动图层
            current_layer = None
            if hasattr(self.svg, 'get_current_layer'):
                current_layer = self.svg.get_current_layer()
            elif hasattr(self, 'current_layer'):
                current_layer = self.current_layer
                
            if current_layer is not None:
                selected_elements = [current_layer]

        if not selected_elements:
            raise inkex.AbortExtension("请先在画布中选择要导出的对象，或者在图层面板中选中目标图层。")

        # 2. 直接使用选中的顶级节点，过滤掉非绘图节点（如根画布 SvgDocumentElement 或元数据 defs）
        final_elements = []
        seen = set()
        for node in selected_elements:
            node_id = node.get_id()
            if node_id not in seen:
                # 跳过不可见的元素（图层面板的"眼睛图标"关闭时）
                if not self.is_node_visible(node):
                    continue
                # 必须拥有能够成功读取的有效 Bounding Box 才是有效导出图形
                if self.get_safe_bbox(node) is not None:
                    final_elements.append(node)
                    seen.add(node_id)

        if not final_elements:
            raise inkex.AbortExtension("未找到任何支持导出的有效渲染对象。请先在画布中选中具体的图形，或在图层面板中选中一个图层（不要选中根画布目录）。")

        # Page 1 is the SVG viewport. Other pages have their own coordinate
        # origin and cannot be exported by --export-id as a page-local bitmap.
        # Use explicit selection, not the first page, as the export contract.
        pages = self.svg.namedview.findall('inkscape:page')
        if len(pages) > 1:
            raise inkex.AbortExtension('暂不支持多页 SVG，请先导出为单页文档。')

        # 翻转排序，使导出顺序从顶层到底层（与 Krita 的 layer-stack 顺序一致）
        final_elements.reverse()

        dpi = int(self.options.dpi)
        if not (1 <= dpi <= 1200):
            raise inkex.AbortExtension('DPI 必须在 1 到 1200 之间。')
        scale = dpi / 96.0

        # 4. 智能决定保存路径
        raw_path = self.options.export_path
        svg_file_path = self.document_path()
        
        if (raw_path == "~/" or not raw_path) and svg_file_path:
            export_path = os.path.dirname(svg_file_path)
        else:
            export_path = os.path.abspath(os.path.expanduser(raw_path or "~/"))

        if not os.path.exists(export_path):
            try:
                os.makedirs(export_path)
            except Exception as e:
                raise inkex.AbortExtension(f"无法创建导出路径: {e}")

        sprites_dir = os.path.join(export_path, "sprites")
        if not os.path.exists(sprites_dir):
            try:
                os.makedirs(sprites_dir)
            except Exception as e:
                raise inkex.AbortExtension(f"无法创建 sprites 文件夹: {e}")

        # 5. 初始化 JSON 元数据结构
        json_data = OrderedDict()
        json_data["name"] = self.options.export_name
        json_data["nodes"] = []

        # 6. 写入临时 SVG 文件并遍历导出
        temp_svg_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as temp_svg:
                self.document.write(temp_svg)
                temp_svg_path = temp_svg.name

            # 批量查询当前文档的视觉边界框。位置与 PNG 使用同一份文档、同一 DPI。
            node_ids = [node.get_id() for node in final_elements]
            visual_bboxes = self.query_visual_bboxes(temp_svg_path, node_ids)
            if visual_bboxes is None:
                raise inkex.AbortExtension('Inkscape 无法查询所选对象的视觉边界。')
            # In this document the SVG viewport is measured in CSS px
            # (96/inch), including unit-suffixed width and height.
            viewport_w = float(self.svg.viewport_width)
            viewport_h = float(self.svg.viewport_height)
            if viewport_w <= 0 or viewport_h <= 0:
                raise inkex.AbortExtension('无法读取 Inkscape 画布的视觉尺寸。')
            page_w, page_h = viewport_w, viewport_h
            output_w, output_h = page_w * scale, page_h * scale
            # The stock COA importer puts PNG pixels, position and offset in
            # one coordinate system. Export both the crop origin and page
            # centre at the selected raster's scale; it needs no DPI logic.
            offset_x, offset_y = -output_w / 2.0, output_h / 2.0
            json_data['coordinate_space'] = 'export-pixel-top-left'
            json_data['document_size'] = [output_w, output_h]
            json_data['export_dpi'] = dpi
            json_data['scale'] = scale
            json_data['canvas_offset'] = [offset_x, offset_y]

            # Every node is rasterised and checked against the same page frame.
            for i, node in enumerate(final_elements):
                node_id = node.get_id()
                
                if hasattr(node, 'label') and node.label:
                    label = node.label
                else:
                    label = node.get("inkscape:label") or node_id

                clean_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', label)
                clean_name = clean_name.replace(" ", "_").lower()
                
                if self.options.suffix:
                    clean_name = f"{clean_name}{self.options.suffix}"

                ext = "png"
                filename = f"{clean_name}.{ext}"
                filepath = os.path.join(sprites_dir, filename)

                # 处理重名文件：先导出到 hash 临时文件，再与已有文件比对内容
                if os.path.exists(filepath):
                    temp_name = f"_tmp_{uuid.uuid4().hex}.png"
                    temp_path = os.path.join(sprites_dir, temp_name)

                    self.export_node(temp_svg_path, temp_path, node_id)
                    self.alpha_fill_png(temp_path)

                    if self._images_match(temp_path, filepath):
                        # Only an exact RGBA match may reuse an existing file.
                        # Otherwise new JSON geometry could silently point at
                        # a stale PNG from another DPI or an older drawing.
                        os.remove(temp_path)
                    else:
                        # 基础文件不同。在已有序号文件中继续查找完全相同的
                        # 旧渲染并复用；只有内容全都不同时才新增文件。
                        counter = 1
                        while True:
                            dedup_name = f"{clean_name}_{counter}.{ext}"
                            dedup_path = os.path.join(sprites_dir, dedup_name)
                            if not os.path.exists(dedup_path):
                                os.rename(temp_path, dedup_path)
                                filename = dedup_name
                                filepath = dedup_path
                                break
                            if self._images_match(temp_path, dedup_path):
                                os.remove(temp_path)
                                filename = dedup_name
                                filepath = dedup_path
                                break
                            counter += 1
                else:
                    # 无重名，正常导出
                    self.export_node(temp_svg_path, filepath, node_id)
                    self.alpha_fill_png(filepath)

                vb = self.measured_bbox(svg_file_path, temp_svg_path, node_id, visual_bboxes)
                if not all(math.isfinite(vb[k]) for k in ('x', 'y', 'width', 'height')) or vb['width'] <= 0 or vb['height'] <= 0:
                    raise ValueError(f'元素 {node_id} 的视觉边界无效: {vb}')
                new_node = OrderedDict()
                new_node["name"] = filename
                new_node["type"] = "SPRITE"
                new_node["node_path"] = filename
                new_node["resource_path"] = f"sprites/{filename}"
                new_node["pivot_offset"] = [0, 0]
                # Inkscape --query-all returns CSS px. Scale that crop origin
                # with the PNG so the stock importer anchors it against the
                # actual exported page centre.
                new_node["offset"] = [offset_x, offset_y]
                new_node["position"] = [vb['x'] * scale, vb['y'] * scale]
                new_node["rotation"] = 0
                new_node["scale"] = [1, 1]
                new_node["opacity"] = [0, 0]
                # 计算对应的 Z-index (顶层最大，底层为 0，与 Krita 完全相同)
                new_node["z"] = len(final_elements) - i - 1
                new_node["tiles_x"] = 1
                new_node["tiles_y"] = 1
                new_node["frame_index"] = 0
                new_node["children"] = []
                new_node["path"] = filename

                from PIL import Image
                with Image.open(filepath) as image:
                    rendered_size = image.size
                expected_size = [int(round(vb['width'] * scale)),
                                 int(round(vb['height'] * scale))]
                if any(abs(actual - expected) > 1 for actual, expected in zip(rendered_size, expected_size)):
                    raise ValueError(f'元素 {node_id} 的 PNG 尺寸 {rendered_size} 与页面坐标不符: {expected_size}')
                # Whole-pixel raster bounds can differ from the vector bbox by < 1px.
                new_node["size"] = list(rendered_size)

                json_data["nodes"].append(new_node)

            # 7. 写入 JSON 元数据文件
            json_path = os.path.join(export_path, f"{self.options.export_name}.json")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(json_data, f, indent="\t")

        except Exception as e:
            raise inkex.AbortExtension(f"导出过程中发生错误: {e}")
        finally:
            if 'temp_path' in locals() and temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            if temp_svg_path and os.path.exists(temp_svg_path):
                try:
                    os.remove(temp_svg_path)
                except Exception:
                    pass

    def alpha_fill_png(self, filepath, threshold=10):
        """Extend visible edge colours into the transparent halo; keep alpha exact."""
        try:
            import numpy as np
            from PIL import Image
            with Image.open(filepath) as source:
                original = source.convert('RGBA')
        except (ImportError, OSError, ValueError):
            return
        rgba = np.array(original)
        alpha_channel = original.getchannel('A')
        mask = alpha_channel.point(lambda value: 255 if value >= threshold else 0)
        mask_array = np.asarray(mask, dtype=bool)
        # A full-size bounding box does not mean the layer is fully opaque:
        # the visible silhouette can touch all four edges while transparent
        # pixels remain inside it. Check the mask itself before returning.
        if not mask_array.any() or mask_array.all():
            return
        # Each pass expands the known region by its previous radius. Keep the
        # colour and coverage arrays separate so transparent RGB cannot seed
        # colour. NumPy does the 8-neighbour propagation in C; two passes
        # reach distance 2, then 4, 8, ... until the margins are filled.
        rgb = rgba[:, :, :3].copy()
        rgb[~mask_array] = 0
        covered = mask_array.copy()
        height, width = mask_array.shape

        def shift_slices(size, offset):
            # Overlap of a shifted axis; empty once the offset clears the array.
            start = max(0, -offset)
            stop = max(start, min(size, size - offset))
            return slice(start, stop), slice(start + offset, stop + offset)

        radius = 1
        while not covered.all():
            old_rgb = rgb.copy()
            old_covered = covered.copy()
            for dy, dx in ((-radius, 0), (radius, 0), (0, -radius), (0, radius),
                           (-radius, -radius), (-radius, radius), (radius, -radius), (radius, radius)):
                # Offset slices so out-of-range neighbours are simply unknown.
                sy, ty = shift_slices(height, dy)
                sx, tx = shift_slices(width, dx)
                src_area = old_covered[sy, sx]
                write = src_area & ~covered[ty, tx]
                if write.any():
                    rgb[ty, tx][write] = old_rgb[sy, sx][write]
                    covered[ty, tx] |= write
            radius *= 2
            if radius > max(height, width):
                break
        result = Image.fromarray(rgb, 'RGB')
        result.putalpha(alpha_channel)
        result.save(filepath, 'PNG')

    def _images_match(self, path1, path2):
        """Whether a new render is pixel-for-pixel identical to an old PNG.

        Deduplication only skips replacing the original when both the size
        and every RGBA sample match. A perceptual hash is not a safe reuse
        test here: different DPI versions of a sprite can hash alike while
        having different pixel dimensions and import geometry.
        """
        try:
            from PIL import Image
            with Image.open(path1) as first, Image.open(path2) as second:
                if first.format != 'PNG' or second.format != 'PNG':
                    return False
                first, second = first.convert('RGBA'), second.convert('RGBA')
                return first.size == second.size and first.tobytes() == second.tobytes()
        except Exception:
            return False

    def export_node(self, svg_file, filepath, node_id):
        kwargs = {
            'export_filename': filepath,
            'export_id': node_id,
            'export_id_only': True,
            'export_type': 'png',
            'export_dpi': str(self.options.dpi),
        }
        if self.options.overwrite:
            kwargs['export_overwrite'] = True

        # Let Inkscape resolve the install path, console binary, and argument
        # quoting. A failed export must fail the extension, not continue with
        # an old bitmap or a missing bitmap and a complete-looking JSON.
        inkscape(svg_file, **kwargs)

if __name__ == "__main__":
    BatchExportMetadata().run()
