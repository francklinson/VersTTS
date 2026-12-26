#!/usr/bin/env python3
"""基于 TP-LINK 模板生成 Python→CPP 替代工作汇报 PPT（2026-11-15）。

模板：records/presentations/template.pptx（首页/目录页/内容页/尾页四种版式）
用法：.venv/bin/python scripts/make_replacement_ppt.py
输出：records/presentations/python_to_cpp_replacement_20261115.pptx
"""
import copy
import os

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL_PATH = os.path.join(PROJECT_ROOT, "records", "presentations", "template.pptx")
OUT_PATH = os.path.join(PROJECT_ROOT, "records", "presentations",
                        "python_to_cpp_replacement_20261115.pptx")

# 模板配色体系
C_BLUE = RGBColor(0x00, 0x70, 0xC0)     # 模板标题蓝
C_TEXT = RGBColor(0x26, 0x26, 0x26)     # 正文黑
C_DIM = RGBColor(0x59, 0x59, 0x59)      # 次要灰
C_GRAY = RGBColor(0xA6, 0xA6, 0xA6)     # Python 系列灰
C_GREEN = RGBColor(0x00, 0x82, 0x3C)    # 强调绿
C_ORANGE = RGBColor(0xED, 0x7D, 0x31)   # 警示橙
C_LIGHT = RGBColor(0xDE, 0xEB, 0xF7)    # 浅蓝底
FONT = "微软雅黑"


def set_run(r, text=None, size=None, color=None, bold=None, font=FONT):
    """统一设置 run 样式。"""
    if text is not None:
        r.text = text
    r.font.name = font
    # 东亚字体也要设，否则中文回退宋体
    rPr = r._r.get_or_add_rPr()
    ea = rPr.find(qn('a:ea'))
    if ea is None:
        ea = rPr.makeelement(qn('a:ea'), {})
        rPr.append(ea)
    ea.set('typeface', font)
    if size:
        r.font.size = Pt(size)
    if color is not None:
        r.font.color.rgb = color
    if bold is not None:
        r.font.bold = bold


def add_text(slide, x, y, w, h, lines, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP):
    """lines: [(text, size, color, bold), ...] 或字符串（默认 14pt 正文）。"""
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    if isinstance(lines, str):
        lines = [(lines, 14, C_TEXT, False)]
    for i, item in enumerate(lines):
        text = item[0]
        size = item[1] if len(item) > 1 else 14
        color = item[2] if len(item) > 2 else C_TEXT
        bold = item[3] if len(item) > 3 else False
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        p.line_spacing = 1.3
        r = p.add_run()
        set_run(r, text, size, color, bold)
    return tb


def fill_body(slide, items):
    """填充内容页正文占位符 idx=14。
    items: [(text, level, size, color, bold)] level 0→18pt, 1→16pt, 2→14pt, 3→12pt
    """
    ph = next(s for s in slide.placeholders if s.placeholder_format.idx == 14)
    tf = ph.text_frame
    tf.clear()
    for i, item in enumerate(items):
        text, level = item[0], item[1]
        size = item[2] if len(item) > 2 else None
        color = item[3] if len(item) > 3 else None
        bold = item[4] if len(item) > 4 else None
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.level = level
        p.line_spacing = 1.4
        r = p.add_run()
        set_run(r, text, size or [18, 16, 14, 12][min(level, 3)], color or C_TEXT, bold)
    return ph


def clear_body(slide):
    ph = next((s for s in slide.placeholders if s.placeholder_format.idx == 14), None)
    if ph is not None:
        ph.text_frame.clear()


def set_title(slide, text):
    ph = next(s for s in slide.placeholders if s.placeholder_format.idx == 13)
    ph.text_frame.clear()
    p = ph.text_frame.paragraphs[0]
    r = p.add_run()
    set_run(r, text, 24, C_BLUE, True)


def add_table(slide, x, y, w, rows_data, col_widths, header_fill=C_BLUE,
              row_h=0.38, header_h=0.42, font_size=12):
    n_rows, n_cols = len(rows_data), len(rows_data[0])
    tbl_shape = slide.shapes.add_table(n_rows, n_cols, x, y, w, Inches(header_h + (n_rows - 1) * row_h))
    tbl = tbl_shape.table
    # 关闭默认样式的条纹（手动填色）
    tbl.first_row = True
    tbl.horz_banding = False
    for j, cw in enumerate(col_widths):
        tbl.columns[j].width = Inches(cw)
    for i, row in enumerate(rows_data):
        tbl.rows[i].height = Inches(header_h if i == 0 else row_h)
        for j, cell_text in enumerate(row):
            cell = tbl.cell(i, j)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.margin_left = Inches(0.06)
            cell.margin_right = Inches(0.06)
            cell.margin_top = Inches(0.02)
            cell.margin_bottom = Inches(0.02)
            tf = cell.text_frame
            tf.clear()
            p = tf.paragraphs[0]
            p.alignment = PP_ALIGN.CENTER if j == 0 or i == 0 else PP_ALIGN.LEFT
            r = p.add_run()
            if i == 0:
                set_run(r, cell_text, font_size + 0.5, RGBColor(0xFF, 0xFF, 0xFF), True)
                cell.fill.solid()
                cell.fill.fore_color.rgb = header_fill
            else:
                color = C_TEXT
                bold = False
                if isinstance(cell_text, tuple):  # (text, color, bold)
                    cell_text, color, bold = cell_text
                set_run(r, cell_text, font_size, color, bold)
                cell.fill.solid()
                cell.fill.fore_color.rgb = RGBColor(0xFF, 0xFF, 0xFF) if i % 2 else C_LIGHT
    return tbl


def add_bar_chart(slide, x, y, w, h, title, categories, py_vals, cpp_vals,
                  py_name="Python", cpp_name="audio.cpp"):
    cd = CategoryChartData()
    cd.categories = categories
    cd.add_series(py_name, py_vals)
    cd.add_series(cpp_name, cpp_vals)
    gf = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, x, y, w, h, cd)
    ch = gf.chart
    ch.has_title = True
    ch.chart_title.text_frame.clear()
    r = ch.chart_title.text_frame.paragraphs[0].add_run()
    set_run(r, title, 14, C_TEXT, True)
    ch.has_legend = True
    ch.legend.position = XL_LEGEND_POSITION.BOTTOM
    ch.legend.include_in_layout = False
    ch.legend.font.size = Pt(12)
    plot = ch.plots[0]
    plot.gap_width = 60
    for series, color in [(plot.series[0], C_GRAY), (plot.series[1], C_BLUE)]:
        series.format.fill.solid()
        series.format.fill.fore_color.rgb = color
    # 数值轴字号
    ch.value_axis.tick_labels.font.size = Pt(11)
    ch.category_axis.tick_labels.font.size = Pt(11)
    return ch


def delete_slide(prs, slide):
    """彻底删除 slide：从 sldIdLst 移除 + 丢弃演示文稿到该 slide 的关系，
    使保存时不写出该 part（避免 zip 重复条目）。"""
    id_lst = prs.slides._sldIdLst
    for sldId in list(id_lst):
        rid = sldId.get(qn('r:id'))
        if rid and prs.part.related_part(rid) is slide.part:
            id_lst.remove(sldId)
            prs.part.drop_rel(rid)
            return


def move_slide_to_end(prs, slide):
    """把 slide 对应的 sldId 移到 sldIdLst 末尾（关系不动）。"""
    id_lst = prs.slides._sldIdLst
    for sldId in list(id_lst):
        rid = sldId.get(qn('r:id'))
        if rid and prs.part.related_part(rid) is slide.part:
            id_lst.remove(sldId)
            id_lst.append(sldId)
            return


def main():
    prs = Presentation(TPL_PATH)
    master = prs.slide_masters[0]
    layout_cover = master.slide_layouts[0]   # 首页
    layout_body = master.slide_layouts[2]    # 内容页

    # ---- 模板自带 5 页：S1 封面 / S2 目录 / S3 S4 格式建议 / S5 谢谢 ----
    # 不删除任何页（python-pptx 删 part 有 partname 复用坑）：
    # S3/S4 原地改写为前两个内容页，其余内容页追加，谢谢页用 sldIdLst 重排到末尾。
    tpl_slides = list(prs.slides)
    cover, toc, thanks = tpl_slides[0], tpl_slides[1], tpl_slides[4]
    recycled = tpl_slides[2:4]          # 两页格式建议 → 原地改写
    _recycle_pool = list(recycled)      # content_slide 优先从这里取

    # ============ 封面 ============
    for shape in cover.shapes:
        if not shape.has_text_frame:
            continue
        t = shape.text_frame.text
        if "请输入标题" in t:
            shape.text_frame.clear()
            p = shape.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.CENTER
            set_run(p.add_run(), "VersTTS 引擎减负：Python → CPP 替代", 32, C_BLUE, True)
        elif t.strip() == "副标题":
            shape.text_frame.clear()
            p = shape.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.CENTER
            set_run(p.add_run(), "基于 A/B 实测的引擎下架决策：6 个 Python 微服务 → audio.cpp 同源 CPP 版", 18, C_TEXT)
        elif "主讲人" in t:
            shape.text_frame.clear()
            p = shape.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.CENTER
            set_run(p.add_run(), "主讲人：周承浩 ｜ 时间：2026.11.15", 14, C_DIM)

    # ============ 目录 ============
    chapters = ["背景与决策依据", "A/B 评测数据", "替代决策与执行", "收益验证与后续"]
    chapter_boxes = sorted(
        [s for s in toc.shapes if s.has_text_frame and "章节" in s.text_frame.text],
        key=lambda s: s.top)
    for shape, ch in zip(chapter_boxes, chapters):
        shape.text_frame.clear()
        p = shape.text_frame.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        set_run(p.add_run(), ch, 18, C_TEXT, True)

    # ============ 内容页工厂 ============
    def content_slide():
        if _recycle_pool:
            s = _recycle_pool.pop(0)
            # 清空 S3/S4 原有的占位文本（保留占位符本身）
            for ph in s.placeholders:
                if ph.has_text_frame:
                    ph.text_frame.clear()
            return s
        return prs.slides.add_slide(layout_body)

    # ---- C1 背景 ----
    s = content_slide()
    set_title(s, "一、背景：平台双栈并存，Python 侧资源负担过重")
    fill_body(s, [
        ("平台现状", 0, 18, C_BLUE, True),
        ("20+ Python 微服务：每个引擎独立进程、独立 venv / 手工解包依赖（AuK/Breeze/Qwen3 均有）", 1, 15),
        ("audio.cpp 单服务：GGUF 量化（q8）、28 TTS + 9 任务引擎、显存自动轮换（lazy_load + 空闲卸载）", 1, 15),
        ("同源引擎同时存在 Python 版与 CPP 版，前端 60+ 卡片两组展示，用户难以选择", 1, 15),
        ("", 2, 8),
        ("Python 侧痛点", 0, 18, C_ORANGE, True),
        ("AuK bf16 峰值 ~23GB 显存，必须 cpu_offload 才能跑；Fish-Speech 21GB 独占整卡 → 共卡 OOM 常客", 1, 15),
        ("6 个大户引擎权重合计 ~81GB 磁盘（AuK 24G、FireRedTTS3 20G、Qwen3 18G、CosyVoice 9.1G、Breeze 7.2G、Ming3 2.8G）", 1, 15),
        ("决策原则：只下架有 A/B 实测依据的引擎，质量持平或更优才替代", 1, 15, C_BLUE, True),
    ])

    # ---- C2 评测方法 + 赛道A图表 ----
    s = content_slide()
    set_title(s, "二、A/B 评测：赛道 A（随机生成）—— 音质不降反升")
    add_text(s, Inches(0.92), Inches(0.92), Inches(11.6), Inches(0.5),
             "评测方法：10 条文本 × 2 说话人 × 两赛道；赛道 A 用 UTMOS 音质评分，赛道 B 用 TCF（CAM++ 说话人嵌入余弦，与 AudioMOS 同款本地实现）",
             )
    add_bar_chart(s, Inches(0.92), Inches(1.55), Inches(11.4), Inches(4.5),
                  "赛道 A：随机生成 UTMOS（越高越好，黄=Python，蓝=audio.cpp q8）",
                  ["Ming3", "Qwen3", "AuK", "VoxCPM", "FireRed3", "dots*"],
                  (2.33, 2.28, 1.71, 1.97, 2.13, 1.75),
                  (2.79, 2.60, 1.95, 2.04, 2.15, 1.22))
    add_text(s, Inches(0.92), Inches(6.15), Inches(11.6), Inches(0.9),
             [("Ming3 +0.46、Qwen3 +0.32、AuK +0.24 —— q8 量化对扩散/流匹配架构几乎无感知损失", 14, C_GREEN, True),
              ("唯一退化：dots.tts 随机赛道 UTMOS 1.75→1.22（但 WER 0.61→0.09，\"清晰但难听\"）→ 随机赛道保留 Python 版", 13, C_ORANGE)],
             )

    # ---- C3 赛道B图表 ----
    s = content_slide()
    set_title(s, "二、A/B 评测：赛道 B（零样本克隆）—— CPP 版追平全场第一")
    add_bar_chart(s, Inches(0.92), Inches(1.15), Inches(11.4), Inches(4.7),
                  "赛道 B：零样本克隆 TCF 说话人相似度（越高越好）",
                  ["CosyVoice", "Breeze", "FireRed3", "dots", "Fish", "AuK", "Ming3", "VoxCPM"],
                  (0.58, 0.60, 0.77, 0.74, 0.60, 0.75, 0.71, 0.72),
                  (0.82, 0.63, 0.75, 0.73, 0.61, 0.67, 0.59, 0.59))
    add_text(s, Inches(0.92), Inches(6.0), Inches(11.6), Inches(1.0),
             [("CPP CosyVoice3 TCF 0.82 追平主榜全场第一 IndexTTS（0.82），而 RTF 0.12 vs 1.66（14× 快）；FireRed3/dots/Breeze/Fish 差距 ≤0.03 无损", 14, C_GREEN, True),
              ("克隆退化项：VoxCPM 0.72→0.59、AuK 0.75→0.67、Ming3 0.71→0.59（量化损伤音色保真）→ 克隆赛道保留 Python 版", 13, C_ORANGE)],
             )

    # ---- C4 决策三档 ----
    s = content_slide()
    set_title(s, "三、替代决策：三档分类，只动有实测依据的")
    add_text(s, Inches(0.92), Inches(1.0), Inches(11.6), Inches(0.4),
             [("第一档：完全替代（本次执行）—— 质量持平或更优 + 高资源节省", 17, C_GREEN, True)])
    rows = [
        ["Python 引擎", "权重", "质量对比（Python → CPP）", "加速比"],
        ["AuK（随机）", "24G", ("UTMOS 1.71 → 1.95 ↑", C_GREEN, True), "23.3×"],
        ["FireRedTTS3", "20G", "随机 +0.02 ≈ / 克隆 0.77→0.75 ≈", "7.8× / 6.1×"],
        ["Qwen3-TTS", "18G", ("UTMOS 2.28 → 2.60 ↑", C_GREEN, True), "22.8×"],
        ["CosyVoice", "9.1G", ("TCF 0.58 → 0.82 ↑↑（追平主榜第一）", C_GREEN, True), "9.7×"],
        ["Breeze TTS 2", "7.2G", "TCF 0.60 → 0.63 ≈", "5.6×"],
        ["Ming-3.0（随机）", "2.8G", ("UTMOS 2.33 → 2.79 ↑", C_GREEN, True), "6.1×"],
    ]
    add_table(s, Inches(0.92), Inches(1.5), Inches(11.4), rows,
              [2.6, 1.0, 5.6, 2.2], header_fill=C_GREEN)
    add_text(s, Inches(0.92), Inches(4.85), Inches(11.6), Inches(1.9),
             [("第二档：分赛道替代（暂不动）", 15, C_ORANGE, True),
              ("dots.tts 克隆可替代（TCF ≈）随机保留；VoxCPM 随机可替代克隆保留；AuK / Ming3 克隆 Python 版 TCF 更优（0.75 / 0.71），有需求可单独回滚", 13.5, C_TEXT),
              ("第三档：不可替代 / 待补数据", 15, RGBColor(0xC0, 0x00, 0x00), True),
              ("Fish-Speech（CPP 侧是 S2-Pro 不同代不可比，21GB 独占整卡可评估整体下架）；XTTS v2 上游乱码已下架；待补 A/B：VC 5 对同源、Dasheng vs ControlFoley、YuE vs CPP 音乐三件", 13.5, C_TEXT)],
             )

    # ---- C5 执行动作 ----
    s = content_slide()
    set_title(s, "三、执行动作：可回滚的安全下架（提交 62a81fe）")
    fill_body(s, [
        ("① 依赖排查：全仓 grep 权重引用，确认 6 个目录无共享消费者（fcosyvoice / seedvc 等用独立权重），lib/、algorithms/、envs/ 依赖链完整", 1, 15),
        ("② 落档备忘：records/deployment_guides/retired_python_engines_20261115.md —— 每个引擎的 HF repo、hf-mirror 下载命令、start-* 启停步骤、回滚流程", 1, 15),
        ("③ 前端下架：6 张引擎卡 hidden:true（含原因+回滚注释）；SpecialViewMeta 新增 hidden 字段（AuK 特殊视图）；构建产物验证 6/6 生效", 1, 15),
        ("④ 停服务删权重：stop-auk / breeze / cosyvoice / fireredtts3 / qwen3tts / mingtts 六服务进程清零；删 ~81G 权重 + AuK editable 包卸载", 1, 15),
        ("", 2, 8),
        ("代码零删除", 0, 18, C_GREEN, True),
        ("handler、服务脚本、start_server.sh 启停函数全部保留 —— 回滚只需「下载权重 → start-* → 去 hidden」三步，单引擎 30 分钟内可恢复", 1, 15, C_GREEN, True),
    ])

    # ---- C6 收益 ----
    s = content_slide()
    set_title(s, "四、收益：磁盘、显存、运维三线减负")
    rows = [
        ["维度", "下架前", "下架后", "收益"],
        ["磁盘权重", "models/ 181G", "models/ 100G", ("释放 81G", C_GREEN, True)],
        ["显存峰值", "AuK bf16 ~23GB（需 cpu_offload）", "无 >10GB 峰值", ("懒加载不再占满整卡", C_GREEN, True)],
        ["常驻进程", "6 个 supervisor/worker 进程", "0", ("GPU 调度余量大增", C_GREEN, True)],
        ["运维面", "6 套 venv / 手工解包依赖", "audio.cpp 单服务接管", ("依赖面大幅收窄", C_GREEN, True)],
        ["前端", "60+ 卡片两组展示", "单组合并 + 名称首字母排序", ("同源两版自然相邻", C_GREEN, True)],
    ]
    add_table(s, Inches(0.92), Inches(1.15), Inches(11.4), rows,
              [1.8, 3.6, 3.2, 2.8], header_fill=C_BLUE, row_h=0.55, header_h=0.5, font_size=13)

    # ---- C7 冒烟验证 ----
    s = content_slide()
    set_title(s, "四、验证：下架后替代引擎 8/8 冒烟 PASS")
    add_text(s, Inches(0.92), Inches(1.0), Inches(11.6), Inches(0.45),
             "冒烟走主服务完整用户链路（/tasks/submit + 轮询 + ASR 内容校验，乱码会被判 AUDIO_VERIFY_FAILED）")
    rows = [
        ["替代 CPP 引擎", "结果", "耗时", "替代 CPP 引擎", "结果", "耗时"],
        ["CosyVoice3_CPP", "✅ PASS", "18.0s", "Qwen3-TTS_CPP", "✅ PASS", "24.1s"],
        ["Breeze TTS 2_CPP", "✅ PASS", "42.3s", "FireRedTTS3_CPP", "✅ PASS", "54.1s"],
        ["Ming-3.0_CPP", "✅ PASS", "42.1s", "dots.tts_CPP", "✅ PASS", "24.0s"],
        ["AuK_CPP", "✅ PASS", "48.1s", "VoxCPM2_CPP", "✅ PASS", "60.1s"],
    ]
    add_table(s, Inches(0.92), Inches(1.6), Inches(11.4), rows,
              [2.5, 1.4, 1.2, 2.5, 1.4, 1.2], row_h=0.52, header_h=0.46, font_size=13)
    add_text(s, Inches(0.92), Inches(4.6), Inches(11.6), Inches(0.5),
             [("结论：删权重、停服务、前端重组之后，替代链路完好，平台可用引擎能力无损。", 16, C_GREEN, True)])

    # ---- C8 后续 ----
    s = content_slide()
    set_title(s, "四、后续工作")
    fill_body(s, [
        ("扩大替代范围（先补 A/B 数据）", 0, 18, C_BLUE, True),
        ("VC 5 对同源引擎：seedvc / meanvc / vevo / openvoice vs CPP 版（可用 TCF 反向验证）", 1, 15),
        ("音效：Dasheng（13GB 常驻） vs ControlFoley（lazy_load 轮换）；歌曲：YuE vs CPP 音乐三件", 1, 15),
        ("第二档分赛道下架择机执行：dots / VoxCPM / AuK / Ming3 只动随机赛道", 1, 15),
        ("", 2, 8),
        ("其他", 0, 18, C_BLUE, True),
        ("Fish-Speech 评估整体下架：11G 权重 + 21GB 显存，克隆场景已有 IndexTTS / CosyVoice3_CPP 更优选择", 1, 15),
        ("audio.cpp 上游 v0.9.5 升级评估：ZONOS2 / ZONOS3-Mini（中文 + 克隆）、MoE offload（Drama3 22GB → 6.4GB staged）", 1, 15),
        ("天梯榜收录 9 个新任务引擎（VC / 音乐 / 音效）", 1, 15),
    ])

    # ============ 尾页移到最后 ============
    move_slide_to_end(prs, thanks)

    prs.save(OUT_PATH)
    print(f"已生成: {OUT_PATH}")
    print(f"共 {len(prs.slides._sldIdLst)} 页")


if __name__ == "__main__":
    main()
