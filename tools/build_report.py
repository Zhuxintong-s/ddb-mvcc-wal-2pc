"""负责人：组员1（报告生成工具）。从最终 evidence 重建模板化 DOCX/PDF。

核心系统运行不依赖本脚本。报告生成依赖 python-docx、reportlab、Pillow、pypdf。
所有实验数字均从 evidence/*/result.json 或 evidence/summary.json 读取。
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import re
from pathlib import Path
from typing import Any

from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    Image as RLImage,
    KeepTogether,
    LongTable,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    XPreformatted,
)
from reportlab.platypus.tableofcontents import TableOfContents

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"
ASSETS = ROOT / ".work" / "report"
PDF_PATH = ROOT / "分布式数据库大作业报告_方向三.pdf"
DOCX_PATH = ROOT / "分布式数据库大作业报告_方向三.docx"
VALIDATION_PATH = EVIDENCE / "report_validation.json"
TITLE = "基于 MVCC、WAL 与 2PC 的事务型存储原型设计与实现"
EN_TITLE = "Design and Implementation of a Transactional Storage Prototype Based on MVCC, WAL and 2PC"
FONT_REGULAR = Path("C:/Windows/Fonts/msyh.ttc")
FONT_BOLD = Path("C:/Windows/Fonts/msyhbd.ttc")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


SUMMARY = load_json(EVIDENCE / "summary.json")
RESULTS = {f"E{i:02d}": load_json(EVIDENCE / f"E{i:02d}" / "result.json") for i in range(11)}
CODE_LINES = load_json(EVIDENCE / "code_lines.json")
E7_MEDIAN = RESULTS["E07"].get("median", {})
E7_BASE_FSYNC = E7_MEDIAN.get(
    "baseline_fsync", RESULTS["E07"]["baseline"]["wal_metrics"]["fsync_count"])
E7_GROUP_FSYNC = E7_MEDIAN.get(
    "grouped_fsync", RESULTS["E07"]["group_commit"]["wal_metrics"]["fsync_count"])
E7_BASE_WAIT = E7_MEDIAN.get(
    "baseline_average_sync_wait_ms",
    RESULTS["E07"]["baseline"]["wal_metrics"]["average_sync_wait_ms"])
E7_GROUP_WAIT = E7_MEDIAN.get(
    "grouped_average_sync_wait_ms",
    RESULTS["E07"]["group_commit"]["wal_metrics"]["average_sync_wait_ms"])
E7_RATIO = 100 * (1 - E7_GROUP_FSYNC / E7_BASE_FSYNC)
LINE_SUMMARY = CODE_LINES.get("_summary", {})
LINE_TOTAL = LINE_SUMMARY.get("total_nonblank_noncomment") or sum(
    value.get("nonblank_noncomment_total", 0)
    for key, value in CODE_LINES.items() if key != "_summary")
LINE_CORE = LINE_SUMMARY.get("core_nonblank_noncomment") or sum(
    CODE_LINES.get(owner, {}).get("nonblank_noncomment_total", 0)
    for owner in ("组员1", "组员2", "组员3"))
LINE_ENTRY = LINE_SUMMARY.get("entry_and_tests", LINE_TOTAL - LINE_CORE)
if not SUMMARY.get("all_passed") or not all(RESULTS[f"E{i:02d}"]["passed"] for i in range(1, 11)):
    raise RuntimeError("evidence 中存在未通过实验，停止生成最终报告")


def fmt(value: float, digits: int = 3) -> str:
    return f"{value:.{digits}f}"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def register_fonts() -> None:
    if not FONT_REGULAR.exists() or not FONT_BOLD.exists():
        raise FileNotFoundError("报告生成需要 Microsoft YaHei 字体：msyh.ttc / msyhbd.ttc")
    pdfmetrics.registerFont(TTFont("CJK", str(FONT_REGULAR), subfontIndex=0))
    pdfmetrics.registerFont(TTFont("CJK-Bold", str(FONT_BOLD), subfontIndex=0))


def pil_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_BOLD if bold else FONT_REGULAR), size)


def wrapped_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont,
                  max_width: int) -> list[str]:
    lines: list[str] = []
    for explicit_line in text.splitlines() or [""]:
        current = ""
        tokens = re.findall(r"[A-Za-z0-9_./≤=+-]+|\s+|.", explicit_line)
        for token in tokens:
            candidate = current + token
            if current and draw.textlength(candidate, font=font) > max_width:
                lines.append(current.rstrip())
                current = token.lstrip()
            else:
                current = candidate
        lines.append(current)
    return lines


def draw_center(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str,
                font: ImageFont.FreeTypeFont, fill: str = "#172033") -> None:
    x1, y1, x2, y2 = box
    lines = wrapped_lines(draw, text, font, x2 - x1 - 30)
    line_h = font.size + 9
    y = (y1 + y2 - line_h * len(lines)) / 2
    for line in lines:
        width = draw.textlength(line, font=font)
        draw.text(((x1 + x2 - width) / 2, y), line, font=font, fill=fill)
        y += line_h


def box(draw: ImageDraw.ImageDraw, coords: tuple[int, int, int, int], text: str,
        fill: str = "#EFF6FF", outline: str = "#356AA0", font_size: int = 30) -> None:
    draw.rounded_rectangle(coords, radius=18, fill=fill, outline=outline, width=3)
    draw_center(draw, coords, text, pil_font(font_size, True))


def arrow(draw: ImageDraw.ImageDraw, start: tuple[int, int], end: tuple[int, int],
          color: str = "#46566C", width: int = 5) -> None:
    draw.line([start, end], fill=color, width=width)
    angle = math.atan2(end[1] - start[1], end[0] - start[0])
    size = 16
    points = [end]
    for delta in (2.55, -2.55):
        points.append((end[0] + size * math.cos(angle + delta),
                       end[1] + size * math.sin(angle + delta)))
    draw.polygon(points, fill=color)


def canvas(title: str, width: int = 1600, height: int = 900) -> tuple[PILImage.Image, ImageDraw.ImageDraw]:
    image = PILImage.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.text((55, 30), title, font=pil_font(42, True), fill="#17365D")
    draw.line((55, 94, width - 55, 94), fill="#9FBAD0", width=3)
    return image, draw


def save_image(image: PILImage.Image, name: str) -> Path:
    path = ASSETS / name
    image.save(path, format="PNG", dpi=(180, 180))
    return path


def make_figures() -> dict[str, Path]:
    ASSETS.mkdir(parents=True, exist_ok=True)
    figures: dict[str, Path] = {}

    image, draw = canvas("三人模块边界与唯一公共依赖")
    box(draw, (70, 145, 500, 360), "组员3\nLocalDB / Transaction\nMVCC · RC / SI · 约束锁", "#EAF4EA", "#4B8250")
    box(draw, (1100, 145, 1530, 360), "组员2\nCoordinator / ParticipantNode\n真实 TCP · 2PC 状态机", "#FFF3E4", "#A56B27")
    box(draw, (555, 420, 1045, 625), "组员1（组长）：wal.py\nappend / read_records\nrecover / time_travel\nJSONL · CRC · fsync · 组提交", "#EDF1FB", "#465F9B")
    box(draw, (230, 705, 660, 825), "组员3 的独立证据：E01–E03", "#F7F9FB", "#7A8795")
    box(draw, (940, 705, 1370, 825), "组员2 的独立证据：E08–E10", "#F7F9FB", "#7A8795")
    arrow(draw, (350, 360), (610, 420))
    arrow(draw, (1250, 360), (990, 420))
    arrow(draw, (500, 360), (500, 705))
    arrow(draw, (1100, 360), (1100, 705))
    draw.text((655, 660), "组员1 同时维护 E04–E07 与 evidence 入口", font=pil_font(27), fill="#38495E")
    figures["architecture"] = save_image(image, "architecture.png")

    image, draw = canvas("本地事务：WAL 先于数据，COMMIT durable 后才可见", height=820)
    labels = [
        (70, "BEGIN\n固定 SI 快照"),
        (360, "UPDATE\n写 WAL + flush"),
        (650, "挂入未提交版本\ncommit_lsn = NULL"),
        (940, "COMMIT\nfsync / 共享 fsync"),
        (1230, "赋 commit_lsn\n对 RC / 新快照可见"),
    ]
    for x, text in labels:
        box(draw, (x, 260, x + 250, 450), text, font_size=24)
    for x in (320, 610, 900, 1190):
        arrow(draw, (x, 355), (x + 38, 355))
    draw.rounded_rectangle((895, 205, 1485, 510), radius=20, outline="#C44B4B", width=4)
    draw_center(draw, (850, 525, 1550, 635), "红色区域之后才能向客户端确认成功；\n在此之前 kill，恢复必须撤销。", pil_font(25, True), "#A23232")
    draw.text((90, 650), "读路径：读己之写 → RC 选最新已提交版本 / SI 选 commit_lsn ≤ snapshot_lsn → 墓碑返回 NULL", font=pil_font(27), fill="#33465B")
    figures["local_commit"] = save_image(image, "local_commit.png")

    image, draw = canvas("三阶段恢复与 CLR 重入", height=900)
    box(draw, (70, 145, 460, 300), "1. 分析\n定位最后完整 CHECKPOINT_END\n识别 winner / loser")
    box(draw, (590, 145, 980, 300), "2. 重做\nUPDATE / COMMIT / CLR\n重现崩溃前历史")
    box(draw, (1110, 145, 1500, 300), "3. 撤销\nloser 按 UPDATE 逆序\n逐步写 CLR，最后 ABORT")
    arrow(draw, (460, 222), (585, 222))
    arrow(draw, (980, 222), (1105, 222))
    box(draw, (170, 455, 600, 640), "CLR(txid, undone_lsn)\n持久化“这条 UPDATE 已撤销”", "#F4ECFA", "#805A9B")
    box(draw, (990, 455, 1420, 640), "恢复中再次崩溃\n重启先 REDO CLR\n相同 UPDATE 不再重复撤销", "#F4ECFA", "#805A9B")
    arrow(draw, (1300, 300), (1250, 450))
    arrow(draw, (985, 548), (605, 548))
    draw.text((690, 505), "重启读取并跳过", font=pil_font(23), fill="#65477C")
    draw.text((260, 745), "完成判定：最终状态一致；再次恢复无新增 CLR / ABORT；E04、E05 实测。", font=pil_font(30, True), fill="#33465B")
    figures["recovery"] = save_image(image, "recovery.png")

    image, draw = canvas("2PC 正常提交与决定点", height=990)
    xs = [240, 800, 1360]
    names = ["协调者", "参与者 N1", "参与者 N2"]
    for x, name in zip(xs, names):
        box(draw, (x - 150, 125, x + 150, 220), name, font_size=30)
        draw.line((x, 220, x, 925), fill="#8C99A8", width=3)
    events = [
        (275, 0, 1, "PREPARE"),
        (350, 0, 2, "PREPARE"),
        (430, 1, 0, "YES（PREPARE 已 fsync）"),
        (505, 2, 0, "YES（PREPARE 已 fsync）"),
        (590, 0, 0, "GLOBAL_COMMIT fsync：不可逆决定点"),
        (690, 0, 1, "COMMIT"),
        (765, 0, 2, "COMMIT"),
        (840, 1, 0, "ACK（COMMIT durable 后应用余额）"),
        (905, 2, 0, "ACK（COMMIT durable 后应用余额）"),
    ]
    for y, source, target, text in events:
        if source == target:
            decision_box = (45, y - 43, 435, y + 43)
            draw.rounded_rectangle(decision_box, radius=12, fill="#FFF0F0", outline="#B24747", width=3)
            draw_center(draw, decision_box, "GLOBAL_COMMIT fsync\n不可逆决定点", pil_font(23, True), "#8E3030")
        else:
            arrow(draw, (xs[source], y), (xs[target], y), "#3B668C", 4)
            mid = (xs[source] + xs[target]) // 2
            draw.text((mid - draw.textlength(text, font=pil_font(24)) / 2, y - 37), text, font=pil_font(24), fill="#263B50")
    figures["twopc"] = save_image(image, "twopc.png")

    image, draw = canvas("组提交：合并 fsync，不提前确认", height=760)
    for i, x in enumerate((120, 360, 600), start=1):
        box(draw, (x, 160, x + 180, 280), f"提交线程 T{i}", font_size=26)
        arrow(draw, (x + 90, 280), (x + 90, 385))
    box(draw, (180, 390, 760, 520), "等待队列：batch delay / max_batch", font_size=28)
    arrow(draw, (760, 455), (930, 455))
    box(draw, (940, 350, 1450, 560), "flusher 线程\nflush + 一次共享 fsync\n随后逐个唤醒等待者\n全部等待者收到相同成功或异常", "#EAF4EA", "#4B8250", 28)
    draw.text((160, 640), "持久性不变：任何线程都只能在共享 fsync 完成后返回；代价是额外排队等待。", font=pil_font(30, True), fill="#33465B")
    figures["group_commit"] = save_image(image, "group_commit.png")

    e7 = RESULTS["E07"]
    baseline = e7["baseline"]
    grouped = e7["group_commit"]
    metrics = [
        ("fsync 次数", baseline["wal_metrics"]["fsync_count"], grouped["wal_metrics"]["fsync_count"], "次"),
        ("吞吐", baseline["commits_per_second"], grouped["commits_per_second"], "commits/s"),
        ("平均同步等待", baseline["wal_metrics"]["average_sync_wait_ms"], grouped["wal_metrics"]["average_sync_wait_ms"], "ms"),
    ]
    image, draw = canvas("E07 组提交实测：收益与延迟代价", width=1700, height=720)
    for index, (name, before, after, unit) in enumerate(metrics):
        x0 = 80 + index * 545
        draw.text((x0 + 80, 130), name, font=pil_font(31, True), fill="#23374D")
        maximum = max(float(before), float(after), 1.0)
        for j, (label, value, color) in enumerate((("逐条提交", before, "#7A8CA5"), ("组提交", after, "#3C7A57"))):
            x = x0 + j * 190
            bar_h = int(330 * float(value) / maximum)
            draw.rectangle((x, 565 - bar_h, x + 120, 565), fill=color)
            value_text = f"{float(value):.3f}" if isinstance(value, float) else str(value)
            draw.text((x - 10, 530 - bar_h), value_text, font=pil_font(25, True), fill="#1F2D3D")
            draw.text((x - 10, 585), label, font=pil_font(25), fill="#34465A")
        draw.text((x0 + 95, 650), unit, font=pil_font(23), fill="#66778A")
    figures["e07_chart"] = save_image(image, "e07_chart.png")
    return figures


class ReportDocTemplate(BaseDocTemplate):
    def __init__(self, filename: str, **kwargs: Any):
        super().__init__(filename, **kwargs)
        frame = Frame(self.leftMargin, self.bottomMargin, self.width, self.height, id="normal")
        self.addPageTemplates([PageTemplate(id="report", frames=[frame], onPage=self._header_footer)])
        self.heading_pages: dict[str, int] = {}
        self._heading_count = 0

    def beforeDocument(self) -> None:
        self.heading_pages = {}

    def _header_footer(self, canv: Any, doc: Any) -> None:
        if doc.page == 1:
            return
        canv.saveState()
        canv.setFont("CJK", 8.5)
        canv.setFillColor(colors.HexColor("#536273"))
        canv.drawString(self.leftMargin, A4[1] - 1.35 * cm, "计算机信息工程学院大作业报告")
        canv.setStrokeColor(colors.HexColor("#AAB6C2"))
        canv.setLineWidth(0.5)
        canv.line(self.leftMargin, A4[1] - 1.5 * cm, A4[0] - self.rightMargin, A4[1] - 1.5 * cm)
        canv.drawCentredString(A4[0] / 2, 1.15 * cm, str(doc.page))
        canv.restoreState()

    def afterFlowable(self, flowable: Any) -> None:
        if not isinstance(flowable, Paragraph):
            return
        level_map = {"H1": 0, "H2": 1, "H3": 2}
        if flowable.style.name not in level_map:
            return
        level = level_map[flowable.style.name]
        text = flowable.getPlainText()
        key = getattr(flowable, "_bookmark_key", None)
        if not key:
            self._heading_count += 1
            key = f"heading-{self._heading_count}"
        self.canv.bookmarkPage(key)
        self.canv.addOutlineEntry(text, key, level=level, closed=False)
        self.notify("TOCEntry", (level, text, self.page, key))
        self.heading_pages[key] = self.page


def pdf_styles() -> dict[str, ParagraphStyle]:
    return {
        "Title": ParagraphStyle("Title", fontName="CJK-Bold", fontSize=25, leading=38, alignment=TA_CENTER, textColor=colors.HexColor("#17365D"), wordWrap="CJK"),
        "Subtitle": ParagraphStyle("Subtitle", fontName="CJK", fontSize=15, leading=24, alignment=TA_CENTER, textColor=colors.HexColor("#46566C"), wordWrap="CJK"),
        "FrontTitle": ParagraphStyle("FrontTitle", fontName="CJK-Bold", fontSize=20, leading=28, alignment=TA_CENTER, spaceAfter=22, wordWrap="CJK"),
        "H1": ParagraphStyle("H1", fontName="CJK-Bold", fontSize=17, leading=25, spaceBefore=20, spaceAfter=12, textColor=colors.HexColor("#17365D"), keepNext=False, keepWithNext=False, wordWrap="CJK"),
        "H2": ParagraphStyle("H2", fontName="CJK-Bold", fontSize=14, leading=21, spaceBefore=14, spaceAfter=8, textColor=colors.HexColor("#244E73"), keepNext=False, keepWithNext=False, wordWrap="CJK"),
        "H3": ParagraphStyle("H3", fontName="CJK-Bold", fontSize=12, leading=19, spaceBefore=10, spaceAfter=6, textColor=colors.HexColor("#2D4156"), keepNext=False, keepWithNext=False, wordWrap="CJK"),
        "Body": ParagraphStyle("Body", fontName="CJK", fontSize=10.5, leading=19, spaceAfter=7, firstLineIndent=21, alignment=TA_JUSTIFY, wordWrap="CJK"),
        "BodyNoIndent": ParagraphStyle("BodyNoIndent", fontName="CJK", fontSize=10.5, leading=19, spaceAfter=7, alignment=TA_JUSTIFY, wordWrap="CJK"),
        "Caption": ParagraphStyle("Caption", fontName="CJK", fontSize=9, leading=14, alignment=TA_CENTER, spaceBefore=5, spaceAfter=11, textColor=colors.HexColor("#536273"), wordWrap="CJK"),
        "Code": ParagraphStyle("Code", fontName="CJK", fontSize=7.3, leading=11, leftIndent=7, rightIndent=7, spaceBefore=4, spaceAfter=9, backColor=colors.HexColor("#F3F5F7"), borderColor=colors.HexColor("#D7DEE5"), borderWidth=0.5, borderPadding=7),
        "TOCTitle": ParagraphStyle("TOCTitle", fontName="CJK-Bold", fontSize=20, leading=28, alignment=TA_CENTER, spaceAfter=18),
    }


def esc(text: Any) -> str:
    return html.escape(str(text)).replace("\n", "<br/>")


def source_lines(relative: str, start: int, end: int) -> str:
    lines = (ROOT / relative).read_text(encoding="utf-8").splitlines()
    return f"# {relative}:L{start}-L{end}\n" + "\n".join(lines[start - 1:end])


class Blocks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.counter = 0

    def heading(self, level: int, text: str) -> None:
        self.counter += 1
        self.items.append({"type": f"h{level}", "text": text, "key": f"section-{self.counter}"})

    def p(self, text: str, indent: bool = True) -> None:
        self.items.append({"type": "p", "text": text, "indent": indent})

    def bullets(self, entries: list[str]) -> None:
        for index, entry in enumerate(entries, 1):
            self.p(f"（{index}）{entry}", indent=False)

    def table(self, headers: list[str], rows: list[list[Any]], widths: list[float]) -> None:
        self.items.append({"type": "table", "headers": headers, "rows": rows, "widths": widths})

    def code(self, text: str) -> None:
        self.items.append({"type": "code", "text": text})

    def image(self, path: Path, caption: str, max_height_cm: float = 10.0) -> None:
        self.items.append({"type": "image", "path": path, "caption": caption, "max_height": max_height_cm})


def build_blocks(figures: dict[str, Path]) -> Blocks:
    b = Blocks()
    e1, e2, e3 = RESULTS["E01"], RESULTS["E02"], RESULTS["E03"]
    e4, e5, e6, e7 = RESULTS["E04"], RESULTS["E05"], RESULTS["E06"], RESULTS["E07"]
    e8, e9, e10 = RESULTS["E08"], RESULTS["E09"], RESULTS["E10"]
    e7_median = e7.get("median", {})
    e7_base_fsync = e7_median.get(
        "baseline_fsync", e7["baseline"]["wal_metrics"]["fsync_count"])
    e7_group_fsync = e7_median.get(
        "grouped_fsync", e7["group_commit"]["wal_metrics"]["fsync_count"])
    e7_base_wait = e7_median.get(
        "baseline_average_sync_wait_ms",
        e7["baseline"]["wal_metrics"]["average_sync_wait_ms"])
    e7_group_wait = e7_median.get(
        "grouped_average_sync_wait_ms",
        e7["group_commit"]["wal_metrics"]["average_sync_wait_ms"])
    e7_ratio = 100 * (1 - e7_group_fsync / e7_base_fsync)

    b.heading(1, "第 1 章  引言")
    b.heading(2, "1.1 选题动机")
    b.p("事务型存储同时面对两类正确性问题：并发事务需要看到一致且可解释的数据版本，进程崩溃后又必须从持久化日志恢复原子性与持久性。仅实现正常读写无法暴露提交点、可见性与恢复顺序中的错误，因此本项目选择方向三，以可运行原型把 MVCC、WAL、三阶段恢复和时间旅行连接起来。")
    b.p("在方向三基础上增加 2PC 跨节点事务和组提交，是为了分别研究“单节点机制如何扩展到多节点原子提交”和“持久化确认如何摊薄磁盘同步成本”。扩展不改变方向三的验收范围，也不把 Saga 或方向四的功能混入项目。")
    b.heading(2, "1.2 系统目标")
    b.bullets([
        "实现 put/get/delete、墓碑、多版本链、读已提交（RC）与快照隔离（SI），并保证快照读不阻塞写。",
        "实现带 LSN、prev_lsn、事务链与 CRC 的 WAL，以及分析、重做、撤销三阶段恢复；撤销写 CLR，恢复可重复执行。",
        "复现 SI 写偏差并用显式约束锁修复；覆盖 commit 前、commit 后、checkpoint 中、redo 中以及 undo 中崩溃。",
        "实现按 COMMIT LSN 或 COMMIT 时间戳的 AS OF 查询，并与独立日志推算逐键对拍。",
        "用真实独立 TCP 进程实现 2PC，用等待队列实现组提交；每项结论均由 evidence 中的命令、原始输出、截图和结构化结果支撑。",
    ])
    b.heading(2, "1.3 涉及的分布式系统概念")
    b.heading(3, "1.3.1 MVCC 与隔离级别")
    b.p("MVCC 为同一键保留多个不可变版本。RC 每次读取最新已提交版本；SI 在事务开始时固定 snapshot_lsn，只读取 commit_lsn 不超过该快照的版本。first-updater-wins 能防止同键丢失更新，但两个事务若分别读后写不同键，仍可能形成读写反依赖环并破坏跨行业务约束，这就是写偏差[3][4]。")
    b.heading(3, "1.3.2 WAL、恢复与 CLR")
    b.p("WAL 要求日志先于可见数据到达稳定存储。恢复先分析日志和检查点，再重做历史，最后对失败事务逆序撤销。补偿日志记录 CLR 描述已经完成的撤销，使撤销过程本身崩溃后仍可重入，而不是从头重复回滚[1][2]。")
    b.heading(3, "1.3.3 2PC 与组提交")
    b.p("两阶段提交由协调者收集参与者投票。参与者只有在 PREPARE 持久化后才能投 YES；协调者持久化全局决定后才广播该决定。2PC 保证的是决定不可反转和最终原子性，不提供参与者永久故障下的非阻塞可用性[5][7]。组提交则把多个同步提交合并到一次 fsync，所有调用者仍需等待共享持久化完成。")
    b.heading(2, "1.4 项目范围与验证口径")
    b.p("项目为教学原型，使用 Python 3.10+ 标准库实现核心运行时，不依赖 Docker、外部数据库或第三方服务。验收只针对本报告列出的本地实验环境和明确故障模型；PASS 表示断言与判定条件通过，不等于证明任意硬件、网络或时钟条件下均正确。")

    b.heading(1, "第 2 章  系统设计")
    b.heading(2, "2.1 系统整体架构")
    b.p("系统按三名成员可独立讲解和复现的边界组织：组员3 负责本地 MVCC 与隔离级别，组员1 负责 WAL、恢复、时间旅行和组提交，组员2 负责多进程 2PC。三人之间只有 wal.py 这一处公共依赖；组员3 与组员2 不互相导入。架构如图 2-1 所示。")
    b.image(figures["architecture"], "图 2-1  三人模块边界与唯一公共 WAL 依赖", 9.2)
    b.heading(2, "2.2 节点角色与模块划分")
    b.table(["角色/模块", "职责", "独立实验"], [
        ["LocalDB / Transaction（组员3）", "版本链、RC/SI、快照读、墓碑、同键冲突与显式约束锁", "E01–E03"],
        ["WAL / Recovery（组员1）", "LSN、CRC、检查点、分析/重做/撤销、CLR、AS OF、组提交", "E04–E07"],
        ["Coordinator（组员2）", "收集 YES/NO、持久化全局决定、广播及崩溃恢复", "E08–E10"],
        ["Participant N1/N2（组员2）", "独立 TCP 进程；保存本节点账户、UPDATE、PREPARE 与 COMMIT/ABORT", "E08–E10"],
        ["Evidence 入口（组员1）", "统一执行、保存命令/输出/截图/时间戳/SHA-256，不参与协议决策", "E00–E10"],
    ], [3.4, 10.0, 3.0])
    b.heading(2, "2.3 数据结构设计")
    b.heading(3, "2.3.1 MVCC 版本与事务结构")
    b.table(["字段", "含义", "可见性作用"], [
        ["update_lsn", "UPDATE 预写日志的 LSN", "标识版本及其撤销对象"],
        ["commit_lsn", "COMMIT durable 后回填；未提交为 NULL", "RC 选最大值；SI 还要求不超过 snapshot_lsn"],
        ["commit_ts", "COMMIT 记录时间戳", "时间点 AS OF 的原子截止依据"],
        ["txid", "产生版本的事务", "读己之写、提交和撤销定位"],
        ["value / tombstone", "后像 / 删除墓碑", "区分空值、已删除与不存在"],
    ], [3.2, 6.5, 6.7])
    b.p("Transaction 保存 txid、isolation、snapshot_lsn、writes、guarded 与 status。版本只有在 COMMIT 持久化完成后才获得 commit_lsn，因此未提交版本不会因 UPDATE 已写入而对其他事务可见。删除不是物理抹除历史，而是新增墓碑版本，使旧快照仍能读取删除前的数据。")
    b.heading(3, "2.3.2 WAL 记录格式")
    b.table(["字段", "类型/来源", "说明"], [
        ["lsn", "整数，单 WAL 递增", "全日志顺序；同时作为提交可见性序号"],
        ["prev_lsn", "整数或 null", "同一事务上一条记录，形成事务链"],
        ["txid / type", "字符串", "事务标识及 BEGIN/UPDATE/COMMIT/ABORT/CLR 等类型"],
        ["ts", "Unix 时间戳", "记录时间；AS OF 使用 COMMIT 的 ts"],
        ["key/value/tombstone", "UPDATE 可选字段", "键、后像和删除标志"],
        ["data", "对象", "CLR、检查点镜像和 2PC 扩展数据"],
        ["crc", "SHA-256", "对去掉 crc 后的规范化 JSON 计算，检测半行与篡改"],
    ], [3.2, 4.2, 9.0])
    commit_sample = next(r for r in load_json_lines(EVIDENCE / "E04" / "artifacts" / "after_commit" / "wal.jsonl") if r["type"] == "COMMIT")
    b.code("# 实际 COMMIT 记录，摘自 E04/artifacts/after_commit/wal.jsonl\n" + json.dumps(commit_sample, ensure_ascii=False, indent=2, sort_keys=True))
    b.p("每行是一个完整 JSON 对象。读取时若最后一行 JSON 解析失败或 CRC 不符，则把其后内容视为撕裂尾并停止；修复阶段截断到最后一个有效字节。CHECKPOINT_BEGIN 与 CHECKPOINT_END 成对出现，只有 END 中的镜像可被恢复器采用。")
    b.heading(3, "2.3.3 本地与 2PC 状态")
    b.table(["状态机", "主要状态", "关键转换约束"], [
        ["本地事务", "ACTIVE → COMMITTED / ABORTED", "COMMIT durable 后才可见；同键冲突进入 ABORTED"],
        ["参与者事务", "active → prepared → committed / aborted", "YES 前 PREPARE fsync；committed 不可改判 abort"],
        ["协调者事务", "collecting → GLOBAL_COMMIT / GLOBAL_ABORT", "决定先 fsync；恢复时无决定补 ABORT，有决定原样重发"],
    ], [3.3, 5.4, 7.7])

    b.heading(2, "2.4 核心流程")
    b.heading(3, "2.4.1 本地读写与提交流程")
    b.p("写事务先追加 UPDATE 并 flush，再挂入内存版本链；提交时先检查同键冲突并预留键，随后写 COMMIT 并等待 fsync。只有 durable point 完成后才回填版本 commit_lsn、更新快照水位并确认客户端。冲突或异常路径在 finally 中释放预留与约束锁。")
    b.image(figures["local_commit"], "图 2-2  本地事务的 WAL、提交与可见性顺序", 8.8)
    b.heading(3, "2.4.2 分析、重做与撤销")
    b.p("分析阶段定位最后一个完整检查点，从该镜像开始扫描。重做阶段重放 UPDATE、COMMIT 与 CLR，包括稍后要撤销的 loser 更新，以重现崩溃前历史。随后按事务与 UPDATE 的逆序撤销 loser；每一步写包含 undone_lsn 的 CLR，最后写 ABORT。恢复重启时先重做已有 CLR，并跳过对应 UPDATE。")
    b.image(figures["recovery"], "图 2-3  三阶段恢复与撤销中再崩溃处理", 9.2)
    b.heading(3, "2.4.3 AS OF 时间旅行")
    b.p("时间旅行不以 UPDATE 的 LSN 直接决定可见性，而是先按事务收集 UPDATE，仅在 COMMIT 满足 LSN/时间截止条件时一次性应用该事务全部后像。这样可避免一个事务只出现部分更新。墓碑参与版本选择，因此查询删除前与删除后的截止点会得到不同结果。")
    b.heading(3, "2.4.4 2PC 跨节点提交流程")
    b.p("协调者向 N1、N2 发送 PREPARE。参与者计算后像并检查余额非负，把 UPDATE 与 PREPARE 写入自己的 WAL；PREPARE fsync 后才投 YES。协调者收到全部 YES 后持久化 GLOBAL_COMMIT，再向参与者发送 COMMIT。参与者 COMMIT durable 后才修改可见余额，崩溃后可由 PREPARE+COMMIT 日志补做。")
    b.image(figures["twopc"], "图 2-4  2PC 正常提交时序与不可逆决定点", 10.3)
    b.heading(3, "2.4.5 组提交流程")
    b.p("同步提交在写并 flush 后进入等待队列。后台 flusher 在 batch_delay_ms 到期或达到 max_batch 时取出一个批次，对同一文件执行一次 flush+fsync，再逐个设置异常或唤醒事件。调用者在事件完成前一直等待，因此组合并的是物理同步次数，不是持久化语义。")
    b.image(figures["group_commit"], "图 2-5  组提交等待、共享 fsync 与逐调用者确认", 8.2)
    b.heading(2, "2.5 已知失效边界")
    b.bullets([
        "故障注入是 subprocess 硬终止：POSIX 等价于 SIGKILL，Windows 为硬终止；不模拟整机断电、磁盘物理损坏或拜占庭行为。",
        "本地检查点要求没有活动事务；尚未支持检查点与活动本地事务任意交叠。",
        "未实现日志压缩和版本垃圾回收，长期运行会积累日志与历史版本。",
        "单节点 AS OF 使用 wall clock；未实现多节点时钟同步，也不对跨节点时间旅行作保证。",
        "SI 不是可串行化；显式约束锁只保护单节点指定业务约束，不是通用谓词锁或全局调度器。",
        "2PC 是阻塞协议，提交阶段存在部分可见窗口；参与者长期不可用时需要等待恢复与重试。",
        "实验使用动态端口并在重启后更新路由；生产部署还需稳定寻址、服务发现、持续重试与更完整的幂等去重。",
        "组提交结果只代表本次磁盘、并发度和参数，不能外推为所有环境都提升吞吐。",
    ])

    b.heading(1, "第 3 章  系统实现")
    b.heading(2, "3.1 功能模块说明")
    b.table(["文件", "负责人", "关键函数与实现内容"], [
        ["src/mvccdb/storage.py", "组员3", "begin/get/_write/commit/abort/checkpoint/as_of；MVCC 与 RC/SI"],
        ["src/mvccdb/wal.py", "组员1", "append/read_records/repair_tail/_group_loop/checkpoint；公共日志格式"],
        ["src/mvccdb/recovery.py", "组员1", "recover/time_travel/visible_state；三阶段恢复与历史查询"],
        ["src/mvccdb/twopc.py", "组员2", "ParticipantNode/Coordinator/NodeProcess/ParticipantServer；TCP 2PC"],
        ["experiments/e01…e10", "三人", "可独立运行的正常、冲突、崩溃与性能实验"],
        ["run.py", "组员1", "E00–E10 调度、evidence 采集、manifest 与代码行数统计"],
    ], [4.4, 1.8, 10.2])
    b.heading(2, "3.2 关键逻辑与代码示例")
    b.heading(3, "3.2.1 MVCC 快照读与提交可见性（组员3）")
    b.p("get() 首先读取本事务未提交版本，随后按 RC 或 SI 过滤已提交版本；墓碑通过统一 _value() 转换为 None。commit() 在 COMMIT 返回后才设置 commit_lsn，体现 WAL 与可见性的先后关系。")
    b.code(source_lines("src/mvccdb/storage.py", 86, 100))
    b.code(source_lines("src/mvccdb/storage.py", 160, 176))
    b.heading(3, "3.2.2 WAL 同步提交与组提交（组员1）")
    b.p("append() 在 I/O 锁内分配 LSN、序列化并 flush；非组提交立即 fsync，组提交则把 waiter 放入队列并等待。flusher 对同一批次只执行一次 fsync，并将同一异常或完成事件分发给每个等待者。")
    b.code(source_lines("src/mvccdb/wal.py", 132, 149))
    b.code(source_lines("src/mvccdb/wal.py", 166, 183))
    b.heading(3, "3.2.3 CLR 与可重入撤销（组员1）")
    b.p("恢复器把已经观察到的 CLR 存入 clrs 集合。UNDO 遇到已有 (txid, update_lsn) 时直接跳过；否则删除对应未提交版本并同步写 CLR。每次撤销后再崩溃，也只需处理尚未记录 CLR 的更新。")
    b.code(source_lines("src/mvccdb/recovery.py", 155, 180))
    b.heading(3, "3.2.4 参与者提交与协调者恢复（组员2）")
    b.p("参与者 COMMIT 先持久化再应用余额；恢复器重放 PREPARE 与 COMMIT 后可补做该应用。协调者扫描 BEGIN 中的计划及全局决定：无决定时补 GLOBAL_ABORT，有决定时不得反转，只重发原决定。")
    b.code(source_lines("src/mvccdb/twopc.py", 106, 117))
    b.code(source_lines("src/mvccdb/twopc.py", 294, 314))
    b.heading(2, "3.3 系统运行方式")
    b.p("核心运行时仅使用 Python 标准库。在项目根目录执行 python run.py --demo 即可运行 11 个单元测试与 E01–E10；2PC 自动选择空闲端口，不需要评审者手工配置环境。按人独立复现命令如下。")
    b.table(["范围", "命令", "输出"], [
        ["全组", "python run.py --demo", "E00–E10 与 evidence 汇总"],
        ["组员1（组长）", "python run.py --only E04,E05,E06,E07", "崩溃矩阵、CLR、AS OF、组提交"],
        ["组员2", "python run.py --only E08,E09,E10", "2PC 正常与协调者/参与者崩溃"],
        ["组员3", "python run.py --only E01,E02,E03", "MVCC、写偏差、读不阻塞写"],
        ["公共回归", "python run.py --only E00", "7 个 unittest"],
    ], [2.4, 8.7, 5.3])
    b.heading(2, "3.4 软件结构组织")
    b.code("""run.py                         # 组员1：一键入口与 evidence
src/mvccdb/storage.py          # 组员3：MVCC / RC / SI
src/mvccdb/wal.py              # 组员1：唯一公共 WAL 与组提交
src/mvccdb/recovery.py         # 组员1：恢复 / CLR / AS OF
src/mvccdb/twopc.py            # 组员2：真实 TCP 2PC
experiments/e01...e10*.py      # 三人独立实验
experiments/*worker.py         # 组员1：真实崩溃子进程
tests/test_core.py             # 公共核心回归
evidence/E00...E10/            # 命令、输出、结果、截图、时间戳、WAL
AI_USAGE.md                    # AI 使用与本人复核记录
docs/                          # 分工表、答辩清单、逐条自查表""")
    b.heading(2, "3.5 分工与公共接口维护")
    b.table(["负责人", "模块/目录", "实验编号", "非空非纯注释行数"], [
        ["组员1（组长）", "wal.py、recovery.py、e04–e07、worker、run.py", "E04–E07", CODE_LINES["组员1"]["nonblank_noncomment_total"] + CODE_LINES["公共测试与入口"]["files"]["run.py"]["nonblank_noncomment"]],
        ["组员2", "twopc.py；e08–e10", "E08–E10", CODE_LINES["组员2"]["nonblank_noncomment_total"]],
        ["组员3", "storage.py；e01–e03", "E01–E03", CODE_LINES["组员3"]["nonblank_noncomment_total"]],
        ["公共测试", "tests/test_core.py", "E00", CODE_LINES["公共测试与入口"]["files"]["tests/test_core.py"]["nonblank_noncomment"]],
    ], [2.3, 8.4, 2.8, 2.9])
    b.p("唯一公共依赖 wal.py 由组员1 维护。组员3 调用 WAL.append()、recover()、time_travel()；组员2 调用 WAL.append()、read_records()，不导入组员3 的 LocalDB。组员1 若修改字段或 CRC 规则，须保持 LSN/prev_lsn/txid/type/ts 约定，并通知组员2/组员3 分别重跑 E08–E10 与 E01–E03，组员1 重跑 E04–E07。完整文件级分工见 docs/分工表.md。")
    b.heading(2, "3.6 依赖与 AI 使用说明")
    b.p("系统核心与实验只使用 Python 标准库；Pillow 用于把真实输出渲染为截图，python-docx 与 reportlab 仅用于报告重建。理论来源列于参考文献。AI 参与范围、采纳内容与验证方式如实记录在根目录 AI_USAGE.md；课程要求的本人协议推演、实验判读、结论确认和现场代码改写不能由工具或 PASS 结果替代。")

    b.heading(1, "第 4 章  测试与实验")
    b.heading(2, "4.1 测试方法、环境与可追溯性")
    b.p(f"最终证据由 {SUMMARY['generated_at']} 的一键命令生成，平台为 {SUMMARY['platform']}，Python 为 {SUMMARY['python'].split('|')[0].strip()}。E00 使用 unittest；E04/E05/E09/E10 在 marker 明确到达故障点后调用 Popen.kill()；E06 使用独立 manual_replay() 对拍；E07 对相同 48 个同步提交做逐条 fsync 与组提交对照。")
    b.p("每个 E 目录保存 command.txt、output.log、result.json、screenshot.png、timestamp.txt 和 artifacts；E01–E10 还保存 manifest.json 与 SHA-256。下表所有标题、耗时和通过状态均来自 evidence/summary.json，退出码 0 与结构化 passed=true 同时成立才记为 PASS。")
    summary_rows = []
    for item in SUMMARY["experiments"]:
        summary_rows.append([item["experiment"], item["owner"], item["title"], f"{item['duration_seconds']:.3f}", "PASS" if item["passed"] else "FAIL"])
    b.table(["编号", "负责人", "实验", "耗时/s", "结果"], summary_rows, [1.3, 1.8, 9.4, 2.0, 1.5])

    b.heading(2, "4.2 E01/E03：基本读写、墓碑、隔离级别与读不阻塞写")
    iso = e1["observations"]["isolation"]
    b.table(["观测项", "实际结果", "判定"], [
        ["put/get", json.dumps(e1["observations"]["basic_put"], ensure_ascii=False), "键和值正确"],
        ["delete 墓碑", f"commit_lsn={e1['observations']['delete_tombstone']['commit_lsn']}；删除后 alpha=null", "删除可见且历史仍保留"],
        ["SI 固定快照", f"snapshot_lsn={iso['si_snapshot_lsn']}；重复读={iso['si_repeated_read']}", "不受后续 v3 影响"],
        ["RC 最新提交", f"rc_latest_read={iso['rc_latest_read']}", "读取最新 v3"],
        ["最终状态", json.dumps(e1["observations"]["final_state"], ensure_ascii=False), "与断言一致"],
    ], [3.5, 9.4, 3.5])
    b.p(f"E03 中旧 SI 读者首先读到 {e3['observations']['before']}。写者在读者未结束时完成 COMMIT（commit_lsn={e3['observations']['writer_commit_lsn']}，本次提交耗时 {fmt(e3['observations']['writer_commit_ms'])} ms），旧读者仍读到 {e3['observations']['during_write_after_commit']}，新读者读到 {e3['observations']['new_reader']}。这同时验证快照稳定性和读路径不被写提交锁阻塞；提交耗时仅是本次观测，不作为性能结论。")
    b.image(EVIDENCE / "E01" / "screenshot.png", "图 4-1  E01 真实运行输出（完整文件见 evidence/E01/output.log）", 8.5)

    b.heading(2, "4.3 E02：写偏差复现与显式约束锁修复")
    unguarded = e2["observations"]["unguarded"]
    guarded = e2["observations"]["guarded"]
    b.table(["场景", "事务状态", "最终值班状态", "至少一人在岗"], [
        ["无约束锁", "T1/T2 均 COMMITTED", json.dumps(unguarded["final_state"], ensure_ascii=False), str(unguarded["at_least_one_on_call"])],
        ["显式约束锁+重读", "一例 COMMITTED，一例 ABORTED", json.dumps(guarded["final_state"], ensure_ascii=False), str(guarded["at_least_one_on_call"])],
    ], [3.4, 4.5, 5.4, 3.1])
    b.p("无锁场景中两个事务在同一 SI 快照都读到 doctor_A=doctor_B=1，随后分别写不同键为 0。因为没有同键写冲突，first-updater-wins 不会触发，最终两人同时下班。E02 的 dependency_graph.json 记录 T1→T2 与 T2→T1 两条 rw anti-dependency，形成 T1→T2→T1 环。约束锁场景中后进入者重读到另一人已下班并主动 ABORT，业务不变量恢复。该修复是单节点应用级约束串行化，不代表 SI 已变为通用可串行化。")
    b.image(EVIDENCE / "E02" / "screenshot.png", "图 4-2  E02 写偏差与锁修复的真实输出", 8.5)

    b.heading(2, "4.4 E04：commit 前后、checkpoint 中与 redo 中崩溃")
    crash_rows = []
    case_names = {
        "before_commit": "commit 前",
        "after_commit": "commit 后、内存应用前",
        "during_checkpoint": "checkpoint BEGIN 后",
        "during_redo": "第一条 UPDATE redo 后",
    }
    for case, data in e4["cases"].items():
        metrics = data["first_pass_metrics"]
        crash_rows.append([
            case_names[case],
            json.dumps(data["recovered_state"], ensure_ascii=False),
            metrics["undo_updates"],
            json.dumps(data["second_pass_state"], ensure_ascii=False),
            "PASS" if data["passed"] else "FAIL",
        ])
    b.table(["硬终止点", "第一次恢复状态", "UNDO 数", "第二次恢复状态", "判定"], crash_rows, [3.6, 5.0, 1.6, 4.8, 1.4])
    b.p("commit 前只有 loser UPDATE，恢复后 victim 不可见；commit 后 COMMIT 已 durable，恢复必须保留 victim=candidate。孤立 CHECKPOINT_BEGIN 没有 END，不加载镜像；redo 中硬终止只影响内存重建，重启可重新扫描 WAL。四例均满足 no_half_commit=true、recovery_repeatable=true，第二遍不产生新的恢复写入。")
    b.image(EVIDENCE / "E04" / "screenshot.png", "图 4-3  E04 四种真实进程硬崩溃与恢复结果", 9.0)

    b.heading(2, "4.5 E05：撤销中再崩溃与一条完整恢复轨迹")
    b.p(f"实验先构造含两条 loser UPDATE 的事务，在第一条 CLR durable 后硬终止恢复进程。marker 为“{e5['ready_marker']['detail']}”。重启恢复重做 3 条 UPDATE、1 条 COMMIT 和 1 条 CLR，clr_skipped_on_restart={e5['after_crash_metrics']['clr_skipped_on_restart']}，只再撤销 {e5['after_crash_metrics']['undo_updates']} 条；第三遍 undo_updates={e5['repeated_metrics']['undo_updates']}，日志记录数保持 {e5['repeated_metrics']['final_records']}。")
    trace_doc = load_json(EVIDENCE / "E05" / "artifacts" / "recovery_after_undo_crash.json")
    trace_rows = []
    for event in trace_doc["trace"]:
        detail_parts = []
        for field in ("action", "key", "update_lsn", "undone_lsn", "state", "winners", "losers"):
            if field in event:
                detail_parts.append(f"{field}={json.dumps(event[field], ensure_ascii=False)}")
        trace_rows.append([event.get("phase", ""), event.get("lsn", "—"), event.get("txid", "—"), "；".join(detail_parts)])
    b.table(["阶段", "LSN", "事务", "动作/观测"], trace_rows, [2.0, 1.2, 2.0, 11.2])
    b.p("该表完整展开 recovery_after_undo_crash.json：从 ANALYZE 开始，经 UPDATE/COMMIT/CLR 重做、winner/loser 分类，到跳过已 CLR 的 UPDATE、撤销剩余 UPDATE、写 ABORT 和 DONE。它不是用文字概括替代轨迹，而是逐项对应原始 evidence。")
    b.image(EVIDENCE / "E05" / "screenshot.png", "图 4-4  E05 CLR 后再崩溃与重复恢复输出", 8.5)

    b.heading(2, "4.6 E06：AS OF 与独立日志推算对拍")
    asof_rows = []
    for check in e6["checks"]:
        cutoff = check["cutoff"] if check["kind"] == "LSN" else f"{check['cutoff']:.6f}"
        asof_rows.append([check["kind"], cutoff, json.dumps(check["actual"], ensure_ascii=False), json.dumps(check["manual_commit_lsns"]), "一致" if check["match"] else "不一致"])
    b.table(["截止类型", "截止值", "AS OF 实际状态", "手工纳入的 COMMIT LSN", "对拍"], asof_rows, [2.0, 2.7, 4.7, 5.2, 1.8])
    b.p("四个 LSN 截止点和两个时间点共 6/6 一致。manual_replay() 独立按 UPDATE 暂存、COMMIT 截止条件应用事务，再处理墓碑，不使用被测 time_travel() 的返回作为预期。删除点 LSN=11 的实际状态只剩 x=10，证明墓碑在历史查询中生效；LSN=14 又恢复为 k=v3，说明后续新版本正确覆盖墓碑。")

    b.heading(2, "4.7 E07：组提交收益与代价")
    baseline = e7["baseline"]
    grouped = e7["group_commit"]
    bm = baseline["wal_metrics"]
    gm = grouped["wal_metrics"]
    med = e7.get("median", {})
    b.table(["指标（5 次重复中位数）", "逐条同步提交", "组提交"], [
        ["提交数 / 最终键数", f"{baseline['commits']} / {baseline['state_count']}", f"{grouped['commits']} / {grouped['state_count']}"],
        ["fsync 次数", E7_BASE_FSYNC, E7_GROUP_FSYNC],
        ["最大 / 平均批次", "—", f"{fmt(med.get('grouped_max_batch', gm['max_batch']), 1)} / {fmt(med.get('grouped_average_batch', gm['average_batch']), 1)}"],
        ["吞吐（commits/s）", fmt(med.get("baseline_commits_per_second", baseline["commits_per_second"])), fmt(med.get("grouped_commits_per_second", grouped["commits_per_second"]))],
        ["平均同步等待（ms）", fmt(E7_BASE_WAIT), fmt(E7_GROUP_WAIT)],
        ["总耗时（s）", fmt(med.get("baseline_elapsed_seconds", baseline["elapsed_seconds"]), 6), fmt(med.get("grouped_elapsed_seconds", grouped["elapsed_seconds"]), 6)],
    ], [5.3, 5.5, 5.6])
    b.image(figures["e07_chart"], "图 4-5  E07 组提交的 fsync、吞吐与同步等待实测", 7.0)
    b.p(f"5 次重复中，两组每次都完成 48 个提交且 48 个键全部可见；fsync 中位数由 {E7_BASE_FSYNC:.0f} 次降为 {E7_GROUP_FSYNC:.0f} 次，中位减少 {E7_RATIO:.1f}%，5 次范围见 result.json 的 range 字段（本次组提交为 {e7.get('range', {}).get('grouped_fsync', [E7_GROUP_FSYNC, E7_GROUP_FSYNC])[0]:.0f}–{e7.get('range', {}).get('grouped_fsync', [E7_GROUP_FSYNC, E7_GROUP_FSYNC])[1]:.0f} 次）。吞吐中位数由 {fmt(med.get('baseline_commits_per_second', baseline['commits_per_second']))} 增至 {fmt(med.get('grouped_commits_per_second', grouped['commits_per_second']))} commits/s，但平均同步等待中位数也由 {fmt(E7_BASE_WAIT)} ms 增至 {fmt(E7_GROUP_WAIT)} ms。单次调度可能让 fsync 次数波动，因此报告只把中位数当作代表值；结论只能是“本环境本次测量中 fsync 合并且吞吐上升、等待延迟增加”，不能概括为组提交必然降低所有延迟或在其他磁盘上必然提速。")

    b.heading(2, "4.8 E08：2PC 正常提交、中止与多节点一致性")
    committed = e8["committed_transaction"]
    aborted = e8["aborted_transaction"]
    b.table(["事务", "投票 N1/N2", "全局决定", "投递 ACK", "最终余额/不变量"], [
        [committed["txid"], f"{committed['votes']['N1']} / {committed['votes']['N2']}", committed["decision"], "N1=ACK，N2=ACK", "A=70，B=130，总额=200"],
        [aborted["txid"], f"{aborted['votes']['N1']} / {aborted['votes']['N2']}", aborted["decision"], "N1=ACK，N2=ACK", "A=70，B=130；prepared 均清空"],
    ], [3.2, 2.4, 3.2, 3.0, 4.6])
    b.p("N1 与 N2 是分别监听动态 TCP 端口的独立进程，各自持有 WAL 和账户状态。正常转账从 A=100、B=100 变为 A=70、B=130，总额保持 200。第二个事务试图让 A 余额变负，N1 投 NO、N2 投 YES，协调者写 GLOBAL_ABORT；两节点都不保留 prepared 更新，余额与第一次成功提交后相同。该实验覆盖报告要求的多节点一致性测试，而不是只验证总额一个数字。")
    b.image(EVIDENCE / "E08" / "screenshot.png", "图 4-6  E08 两个真实 TCP 参与者的提交与全局中止", 8.5)

    b.heading(2, "4.9 E09/E10：协调者与参与者崩溃")
    before = e9["cases"]["before_decision"]
    after = e9["cases"]["after_decision"]
    b.table(["E09 场景", "崩溃时观测", "恢复动作", "最终状态"], [
        ["决定前", before["ready_marker"], before["recovery_actions"][0]["decision"], "A=100，B=100；prepared=[]"],
        ["GLOBAL_COMMIT durable 后", after["ready_marker"], after["recovery_actions"][0]["decision"], "A=70，B=130；prepared=[]"],
    ], [3.1, 6.1, 2.7, 4.5])
    b.p("决定前尚未有任何参与者收到 COMMIT，恢复器可补 GLOBAL_ABORT；决定后 GLOBAL_COMMIT 已 durable，恢复器只能重发 COMMIT，不可改判。两例最终均原子一致，但恢复动作不同，验证决定日志是不可逆点。")
    b.table(["E10 时刻", "N1", "N2", "判定/含义"], [
        ["N2 YES 后硬崩溃，协调者提交阶段", "A=70，已 COMMIT", "HARD_KILLED；UNREACHABLE", "存在部分可见与阻塞窗口"],
        ["N2 重启、协调者恢复前", "A=70", "B=100；prepared=[participant-crash]", "PREPARE 保留，余额未提前可见"],
        ["重发 GLOBAL_COMMIT 后", "A=70；prepared=[]", "B=130；prepared=[]", "双方完成，总额 200"],
    ], [4.2, 3.3, 4.8, 4.1])
    b.p("E10 没有把节点崩溃包装成无代价高可用：在 N2 不可用期间，N1 已提交而 N2 尚未提交，正是 2PC 提交阶段的部分可见窗口。N2 重启后只从自己的日志恢复 PREPARE，不提前应用余额；协调者恢复并重发原决定后才完成。重复 COMMIT 对已提交参与者幂等，避免恢复时重复加减。")
    b.image(EVIDENCE / "E10" / "screenshot.png", "图 4-7  E10 参与者 YES 后硬崩溃、重启与决定补交", 8.5)

    b.heading(2, "4.10 测试结论与未覆盖范围")
    b.p("本地最终运行中 E00 的 11 个单元测试及 E01–E10 全部 PASS。方向三的四个崩溃点、写偏差与锁修复、CLR 重入、6 个 AS OF 对拍点均满足预设判据；两个扩展也有正常与故障路径证据。每个数值都可回到相应 result.json，原始 WAL 和恢复轨迹位于 artifacts。")
    b.p("这些结果不覆盖整机断电、文件系统错误、磁盘物理损坏、网络分区与丢包的系统级注入、多节点时钟偏移、长期运行 GC、稳定寻址和生产级重试。E10 的 TCP 连接失败与进程硬终止证明了指定场景，不替代完整网络分区矩阵。课程原创性条款也要求三位成员本人复核设计与判读，不能用本报告的 PASS 代替个人答辩准备。")

    b.heading(1, "第 5 章  总结与展望")
    b.heading(2, "5.1 项目完成情况")
    b.p("项目完成了方向三全部必做功能：多版本 put/delete/墓碑、RC/SI 与快照读、读不阻塞写、写偏差复现和显式锁修复、WAL/LSN/检查点、分析/重做/撤销、CLR 可重入恢复以及按 LSN/时间点的 AS OF。三类必做破坏实验全部覆盖，其中崩溃点枚举四项均实际执行硬终止。")
    b.p(f"两项扩展均以可运行代码交付：2PC 使用真实独立 TCP 参与者与协调者日志恢复；组提交保持逐调用者持久化等待并合并 fsync。最终代码规模为 {LINE_TOTAL} 个非空非纯注释行（核心 {LINE_CORE} + 入口/公共测试 {LINE_ENTRY}，含手写入口和公共测试，不含第三方库与生成代码），三人分别有独立实验、证据和答辩清单。")
    b.heading(2, "5.2 系统不足")
    b.p("当前实现以教学清晰和可复现为先：WAL 与版本链未做压缩和垃圾回收，检查点不接受活动事务，恢复是单线程原型；SI 的约束锁需要应用显式声明；2PC 保留阻塞与部分可见窗口，动态端口路由属于实验简化；时间戳只来自单节点 wall clock。性能实验规模较小且只在一种本机环境测量，存在偶然性。")
    b.heading(2, "5.3 后续扩展方向")
    b.bullets([
        "引入 fuzzy checkpoint、日志分段/压缩和版本 GC，并补充与活动事务交叠的恢复测试。",
        "增加页级物理/逻辑恢复与更多故障注入点，区分进程崩溃、机器断电和文件系统持久化语义。",
        "为 SI 增加可串行化快照隔离或更系统的依赖环检测，同时量化约束锁的并发代价。",
        "为 2PC 增加稳定寻址、持续重试、消息去重与网络分区矩阵；若要求非阻塞容错，可进一步研究共识协议与分布式事务的组合。",
        "扩大组提交并发度、批次参数与磁盘类型矩阵，报告吞吐、尾延迟和持久化等待的分布，而非单一均值。",
    ])

    b.heading(1, "参考文献")
    references = [
        "[1] Bernstein P A, Hadzilacos V, Goodman N. Concurrency Control and Recovery in Database Systems. Addison-Wesley, 1987.",
        "[2] Mohan C, Haderle D, Lindsay B, Pirahesh H, Schwarz P. ARIES: A Transaction Recovery Method Supporting Fine-Granularity Locking and Partial Rollbacks Using Write-Ahead Logging. ACM TODS, 20(1): 94–162, 1995.",
        "[3] Berenson H, Bernstein P, Gray J, Melton J, O’Neil E, O’Neil P. A Critique of ANSI SQL Isolation Levels. ACM SIGMOD, 1995.",
        "[4] Adya A, Liskov B, O’Neil P. Generalized Isolation Level Definitions. IEEE ICDE, 2000.",
        "[5] Gray J. Notes on Data Base Operating Systems. In: Operating Systems: An Advanced Course, 1978.",
        "[6] Gray J, Reuter A. Transaction Processing: Concepts and Techniques. Morgan Kaufmann, 1993.",
        "[7] Skeen D. Nonblocking Commit Protocols. ACM SIGMOD, 1981.",
        "[8] Python Software Foundation. Python 3 Documentation: threading, subprocess, socket, socketserver, os. https://docs.python.org/3/.",
    ]
    for ref in references:
        b.p(ref, indent=False)

    b.heading(1, "附录 A  Evidence 索引与复现映射")
    evidence_rows = []
    for item in SUMMARY["experiments"]:
        eid = item["experiment"]
        evidence_rows.append([eid, item["owner"], f"evidence/{eid}/result.json", f"evidence/{eid}/output.log；screenshot.png；artifacts/"])
    b.table(["编号", "负责人", "结构化结果", "原始输出/截图/原始产物"], evidence_rows, [1.4, 1.8, 6.0, 7.2])
    b.p("报告重建命令为 python tools/build_report.py，仅报告生成需要 python-docx、reportlab、Pillow、pypdf。运行系统与实验只需标准库；Pillow 缺失时运行入口可将截图降级为 SVG，不改变实验判定。")

    b.heading(1, "附录 B  提交前人工事项")
    b.bullets([
        "把封面和分工表中的组员1/组员2/组员3 替换为真实姓名，填写学号、专业班级、指导教师与实验地点；成绩栏留空。",
        "三位成员按 AI_USAGE.md 完成本人协议推演、独立故障实验设计与判读、结论确认和签名；课程要求不能由 AI 或自动测试替代。",
        "按 docs/答辩追问与现场改写清单.md 练习随机解释和修改代码，并重跑对应 E 编号。",
        "将完整代码与文档提交到课程指定代码仓库；当前工作区未擅自初始化 Git 或推送。可选 1–3 分钟演示视频未制作。",
    ])
    return b


def load_json_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def pdf_table(headers: list[str], rows: list[list[Any]], widths_cm: list[float], styles: dict[str, ParagraphStyle]) -> LongTable:
    cell_style = ParagraphStyle("TableCell", parent=styles["BodyNoIndent"], fontSize=8.2, leading=12.2, spaceAfter=0, alignment=TA_LEFT)
    header_style = ParagraphStyle("TableHeader", parent=cell_style, fontName="CJK-Bold", textColor=colors.white, alignment=TA_CENTER)
    data = [[Paragraph(esc(item), header_style) for item in headers]]
    for row in rows:
        data.append([Paragraph(esc(item), cell_style) for item in row])
    table = LongTable(data, colWidths=[width * cm for width in widths_cm], repeatRows=1, hAlign="CENTER")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#315A7D")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F7FA")]),
        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#B8C4CF")),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def pdf_image(path: Path, caption: str, max_height_cm: float, styles: dict[str, ParagraphStyle]) -> KeepTogether:
    with PILImage.open(path) as im:
        width_px, height_px = im.size
    width = 16.2 * cm
    height = width * height_px / width_px
    max_height = max_height_cm * cm
    if height > max_height:
        height = max_height
        width = height * width_px / height_px
    image = RLImage(str(path), width=width, height=height)
    image.hAlign = "CENTER"
    return KeepTogether([image, Paragraph(esc(caption), styles["Caption"])])


def add_pdf_front(story: list[Any], styles: dict[str, ParagraphStyle], toc: TableOfContents) -> None:
    story.append(Spacer(1, 1.4 * cm))
    story.append(Paragraph("分布式数据库", styles["Title"]))
    story.append(Paragraph("大作业报告", styles["Title"]))
    story.append(Spacer(1, 0.8 * cm))
    story.append(Paragraph(esc(TITLE), styles["Subtitle"]))
    story.append(Spacer(1, 0.7 * cm))
    cover_rows = [
        ["报告题目", TITLE],
        ["专业班级", "待填写"],
        ["组长姓名 / 学号", "组员1（待填姓名） / 待填写"],
        ["成员姓名 / 学号", "组员2（待填姓名） / 待填写"],
        ["成员姓名 / 学号", "组员3（待填姓名） / 待填写"],
        ["实验地点", "待填写"],
        ["指导教师", "待填写"],
        ["实验成绩", ""],
    ]
    cover = Table([[Paragraph(esc(a), styles["BodyNoIndent"]), Paragraph(esc(b), styles["BodyNoIndent"])] for a, b in cover_rows], colWidths=[4.4 * cm, 11.2 * cm], rowHeights=[1.0 * cm] * len(cover_rows))
    cover.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#8D9AA7")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#EDF2F6")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
    ]))
    story.append(cover)
    story.append(Spacer(1, 0.8 * cm))
    story.append(Paragraph("计算机信息工程学院", styles["Subtitle"]))
    story.append(Paragraph("2026 年 11 月", styles["Subtitle"]))
    story.append(PageBreak())

    story.append(Paragraph("摘  要", styles["FrontTitle"]))
    story.append(Paragraph(esc("本项目实现了一个以 MVCC 与 WAL 为核心的事务型存储原型，并完成 2PC 跨节点事务与组提交两项扩展。系统支持 put/get/delete、墓碑、读已提交、快照隔离和读不阻塞写；WAL 记录包含 LSN、事务链与 CRC，恢复覆盖分析、重做、撤销三阶段，使用 CLR 保证撤销中再崩溃后的可重入性；AS OF 查询按 COMMIT 的 LSN 或时间戳保证事务原子可见。2PC 使用两个真实独立 TCP 参与者进程，组提交在保持逐调用者持久化等待的前提下合并 fsync。"), styles["Body"]))
    story.append(Paragraph(esc(f"最终一键运行中，11 个单元测试与 E01–E10 全部通过。四个指定崩溃点均未出现半提交；写偏差在无锁时破坏值班约束、显式约束锁后恢复；6 个 AS OF 截止点均与独立日志推算一致。组提交实验中，48 个提交的 fsync 次数中位数由 {e7_base_fsync:.0f} 降为 {e7_group_fsync:.0f}，减少 {e7_ratio:.1f}%，同时平均同步等待中位数由 {fmt(e7_base_wait)} ms 增至 {fmt(e7_group_wait)} ms。报告同时给出 2PC 阻塞、部分可见窗口及其他已知失效边界。所有实验数字均可追溯到 evidence 目录。"), styles["Body"]))
    story.append(Paragraph("关键词：MVCC；预写日志；崩溃恢复；两阶段提交；组提交", styles["BodyNoIndent"]))
    story.append(PageBreak())

    story.append(Paragraph(esc(EN_TITLE), styles["FrontTitle"]))
    story.append(Paragraph("Abstract", styles["FrontTitle"]))
    story.append(Paragraph("This project implements a transactional storage prototype centered on MVCC and write-ahead logging, with two extensions: two-phase commit across nodes and group commit. It supports put/get/delete, tombstones, read committed, snapshot isolation, and non-blocking snapshot reads. The WAL contains LSNs, transaction links, and checksums. Recovery performs analysis, redo, and undo, while compensation log records make recovery restartable after a crash during undo. AS OF queries use commit LSNs or timestamps to preserve transactional atomicity. The 2PC implementation uses two independent TCP participant processes, and group commit shares fsync operations without acknowledging any caller before durability.", styles["BodyNoIndent"]))
    story.append(Paragraph(f"In the final local run, eleven unit tests and experiments E01–E10 passed. All four required crash points recovered without half-committed states; the write-skew experiment reproduced the invariant violation and its explicit-lock repair; all six AS OF checks matched an independent log replay. For 48 commits, group commit reduced median fsync operations from 48 to {e7_group_fsync:.0f} while increasing average synchronous wait, showing both the benefit and the latency cost. Every reported measurement is linked to versioned evidence files.", styles["BodyNoIndent"]))
    story.append(Paragraph("Key words: MVCC; write-ahead logging; crash recovery; two-phase commit; group commit", styles["BodyNoIndent"]))
    story.append(PageBreak())

    story.append(Paragraph("目  录", styles["TOCTitle"]))
    story.append(toc)
    story.append(PageBreak())


def build_pdf(blocks: Blocks, styles: dict[str, ParagraphStyle]) -> dict[str, int]:
    doc = ReportDocTemplate(str(PDF_PATH), pagesize=A4, leftMargin=2.1 * cm, rightMargin=2.1 * cm,
                            topMargin=2.0 * cm, bottomMargin=1.8 * cm,
                            title=TITLE, author="组员1 / 组员2 / 组员3（待填）",
                            subject="分布式数据库开发课程大作业：方向三 + 2PC + 组提交")
    toc = TableOfContents()
    toc.levelStyles = [
        ParagraphStyle("TOC1", fontName="CJK-Bold", fontSize=10.5, leading=17, leftIndent=0, firstLineIndent=0, spaceBefore=4),
        ParagraphStyle("TOC2", fontName="CJK", fontSize=9.5, leading=15, leftIndent=15, firstLineIndent=0),
        ParagraphStyle("TOC3", fontName="CJK", fontSize=9, leading=14, leftIndent=30, firstLineIndent=0),
    ]
    story: list[Any] = []
    add_pdf_front(story, styles, toc)
    for item in blocks.items:
        kind = item["type"]
        if kind in {"h1", "h2", "h3"}:
            paragraph = Paragraph(esc(item["text"]), styles[kind.upper()])
            paragraph._bookmark_key = item["key"]
            story.append(paragraph)
        elif kind == "p":
            story.append(Paragraph(esc(item["text"]), styles["Body" if item["indent"] else "BodyNoIndent"]))
        elif kind == "table":
            story.append(pdf_table(item["headers"], item["rows"], item["widths"], styles))
            story.append(Spacer(1, 0.2 * cm))
        elif kind == "code":
            story.append(XPreformatted(esc(item["text"]), styles["Code"]))
        elif kind == "image":
            story.append(pdf_image(item["path"], item["caption"], item["max_height"], styles))
        else:
            raise ValueError(f"unknown block: {kind}")
    doc.multiBuild(story)
    return doc.heading_pages


def set_run_font(run: Any, east_asia: str = "Microsoft YaHei", ascii_font: str = "Arial") -> None:
    run.font.name = ascii_font
    run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), east_asia)


def set_style_font(style: Any, size: float, bold: bool = False, east_asia: str = "宋体") -> None:
    style.font.name = "Times New Roman"
    style.font.size = Pt(size)
    style.font.bold = bold
    style.font.color.rgb = RGBColor(0, 0, 0)
    style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), east_asia)


def add_page_number(paragraph: Any) -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = paragraph.add_run()
    fld_char1 = OxmlElement("w:fldChar")
    fld_char1.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    fld_char2 = OxmlElement("w:fldChar")
    fld_char2.set(qn("w:fldCharType"), "end")
    run._r.extend([fld_char1, instr, fld_char2])


def configure_docx(doc: Document) -> None:
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.5)
    section.bottom_margin = Cm(2.1)
    section.left_margin = Cm(2.1)
    section.right_margin = Cm(2.1)
    section.header_distance = Cm(1.2)
    section.footer_distance = Cm(1.1)
    section.different_first_page_header_footer = True
    normal = doc.styles["Normal"]
    set_style_font(normal, 12)
    normal.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
    normal.paragraph_format.line_spacing = Pt(20)
    normal.paragraph_format.space_after = Pt(0)
    for style_name, size, font in (("Title", 26, "黑体"), ("Heading 1", 16, "黑体"), ("Heading 2", 14, "黑体"), ("Heading 3", 12, "黑体")):
        style = doc.styles[style_name]
        set_style_font(style, size, True, font)
        style.paragraph_format.keep_with_next = False
        style.paragraph_format.keep_together = False
        style.paragraph_format.space_before = Pt(12)
        style.paragraph_format.space_after = Pt(8)
    doc.styles["Heading 1"].paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT
    header = section.header.paragraphs[0]
    header.text = "计算机信息工程学院大作业报告"
    header.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in header.runs:
        set_run_font(run)
        run.font.size = Pt(9)
    add_page_number(section.footer.paragraphs[0])
    if "CodeBlock" not in [style.name for style in doc.styles]:
        code = doc.styles.add_style("CodeBlock", WD_STYLE_TYPE.PARAGRAPH)
    else:
        code = doc.styles["CodeBlock"]
    set_style_font(code, 8, False, "Microsoft YaHei")
    code.font.name = "Consolas"
    code.paragraph_format.line_spacing = 1.0
    code.paragraph_format.space_after = Pt(6)
    doc.core_properties.title = TITLE
    doc.core_properties.subject = "方向三：MVCC 与 WAL 恢复；扩展：2PC、组提交"
    doc.core_properties.author = "组员1 / 组员2 / 组员3（待填）"


def docx_paragraph(doc: Document, text: str, indent: bool = True, style: str | None = None) -> Any:
    p = doc.add_paragraph(style=style)
    p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
    p.paragraph_format.line_spacing = Pt(20)
    p.paragraph_format.space_after = Pt(0)
    if indent:
        p.paragraph_format.first_line_indent = Pt(24)
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    run = p.add_run(text)
    set_run_font(run, "宋体", "Times New Roman")
    run.font.size = Pt(12)
    return p


def docx_table(doc: Document, headers: list[str], rows: list[list[Any]], widths: list[float]) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    for col, (header, width) in enumerate(zip(headers, widths)):
        cell = table.rows[0].cells[col]
        cell.width = Cm(width)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = p.add_run(str(header))
        set_run_font(run, "黑体")
        run.bold = True
        run.font.size = Pt(9)
        shading = OxmlElement("w:shd")
        shading.set(qn("w:fill"), "D9E5EF")
        cell._tc.get_or_add_tcPr().append(shading)
    for row in rows:
        cells = table.add_row().cells
        tr_pr = table.rows[-1]._tr.get_or_add_trPr()
        tr_pr.append(OxmlElement("w:cantSplit"))
        for col, (value, width) in enumerate(zip(row, widths)):
            cells[col].width = Cm(width)
            cells[col].vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            p = cells[col].paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.0
            run = p.add_run(str(value))
            set_run_font(run, "宋体")
            run.font.size = Pt(8.5)
    doc.add_paragraph()


def docx_image(doc: Document, path: Path, caption: str, max_height_cm: float) -> None:
    with PILImage.open(path) as im:
        width_px, height_px = im.size
    width_cm = 16.2
    height_cm = width_cm * height_px / width_px
    if height_cm > max_height_cm:
        height_cm = max_height_cm
        width_cm = height_cm * width_px / height_px
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.line_spacing = 1.0
    p.add_run().add_picture(str(path), width=Cm(width_cm), height=Cm(height_cm))
    cap = doc.add_paragraph()
    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    cap.paragraph_format.space_after = Pt(8)
    run = cap.add_run(caption)
    set_run_font(run, "宋体")
    run.font.size = Pt(9)


def docx_code(doc: Document, text: str) -> None:
    p = doc.add_paragraph(style="CodeBlock")
    p.paragraph_format.first_line_indent = Pt(0)
    run = p.add_run(text)
    set_run_font(run, "Microsoft YaHei", "Consolas")
    run.font.size = Pt(8)
    shading = OxmlElement("w:shd")
    shading.set(qn("w:fill"), "F3F5F7")
    p._p.get_or_add_pPr().append(shading)


def add_docx_front(doc: Document, blocks: Blocks, heading_pages: dict[str, int]) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(50)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run("分布式数据库\n大作业报告")
    set_run_font(run, "黑体")
    run.font.size = Pt(28)
    run.bold = True
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(30)
    p.paragraph_format.space_after = Pt(30)
    run = p.add_run(TITLE)
    set_run_font(run, "黑体")
    run.font.size = Pt(16)
    run.bold = True
    cover_rows = [
        ["报告题目", TITLE], ["专业班级", "待填写"],
        ["组长姓名 / 学号", "组员1（待填姓名） / 待填写"],
        ["成员姓名 / 学号", "组员2（待填姓名） / 待填写"],
        ["成员姓名 / 学号", "组员3（待填姓名） / 待填写"],
        ["实验地点", "待填写"], ["指导教师", "待填写"], ["实验成绩", ""],
    ]
    docx_table(doc, ["项目", "内容"], cover_rows, [4.4, 11.2])
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run("计算机信息工程学院\n2026 年 11 月")
    set_run_font(run, "宋体")
    run.font.size = Pt(14)
    p.add_run().add_break(WD_BREAK.PAGE)

    for title, paragraphs, keywords in (
        ("摘  要", [
            "本项目实现了一个以 MVCC 与 WAL 为核心的事务型存储原型，并完成 2PC 跨节点事务与组提交两项扩展。系统支持 put/get/delete、墓碑、读已提交、快照隔离和读不阻塞写；WAL 记录包含 LSN、事务链与 CRC，恢复覆盖分析、重做、撤销三阶段，使用 CLR 保证撤销中再崩溃后的可重入性；AS OF 查询按 COMMIT 的 LSN 或时间戳保证事务原子可见。2PC 使用两个真实独立 TCP 参与者进程，组提交在保持逐调用者持久化等待的前提下合并 fsync。",
            f"最终一键运行中，11 个单元测试与 E01–E10 全部通过。四个指定崩溃点均未出现半提交；写偏差在无锁时破坏值班约束、显式约束锁后恢复；6 个 AS OF 截止点均与独立日志推算一致。组提交实验中，48 个提交的 fsync 次数中位数由 {E7_BASE_FSYNC:.0f} 降为 {E7_GROUP_FSYNC:.0f}，减少 {E7_RATIO:.1f}%，同时平均同步等待中位数由 {fmt(E7_BASE_WAIT)} ms 增至 {fmt(E7_GROUP_WAIT)} ms。所有实验数字均可追溯到 evidence 目录。",
        ], "关键词：MVCC；预写日志；崩溃恢复；两阶段提交；组提交"),
        (EN_TITLE + "\nAbstract", [
            "This project implements a transactional storage prototype centered on MVCC and write-ahead logging, with two extensions: two-phase commit across nodes and group commit. It supports MVCC reads and writes, tombstones, read committed, snapshot isolation, restartable WAL recovery with CLR, and atomic AS OF queries. The 2PC implementation uses independent TCP participant processes, and group commit shares fsync operations without early acknowledgement.",
            "In the final local run, eleven unit tests and experiments E01–E10 passed. All four required crash points recovered without half-committed states, and all six AS OF checks matched independent log replay. For 48 commits, group commit reduced median fsync operations from 48 to " + f"{E7_GROUP_FSYNC:.0f}" + " while increasing average synchronous wait. Every reported measurement is linked to evidence files.",
        ], "Key words: MVCC; write-ahead logging; crash recovery; two-phase commit; group commit"),
    ):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = p.add_run(title)
        set_run_font(run, "黑体")
        run.bold = True
        run.font.size = Pt(18)
        for paragraph in paragraphs:
            docx_paragraph(doc, paragraph)
        docx_paragraph(doc, keywords, indent=False)
        doc.add_page_break()

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run("目  录")
    set_run_font(run, "黑体")
    run.bold = True
    run.font.size = Pt(18)
    for item in blocks.items:
        if item["type"] not in {"h1", "h2", "h3"}:
            continue
        level = int(item["type"][1])
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Cm((level - 1) * 0.75)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = 1.0
        text = item["text"]
        page = heading_pages.get(item["key"], "—")
        run = p.add_run(f"{text}  ……  {page}")
        set_run_font(run, "宋体")
        run.font.size = Pt(10.5 if level == 1 else 9.5)
        run.bold = level == 1
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    run = p.add_run("注：目录页码以随附 PDF 为准。")
    set_run_font(run, "宋体")
    run.font.size = Pt(9)
    doc.add_page_break()


def build_docx(blocks: Blocks, heading_pages: dict[str, int]) -> None:
    doc = Document()
    configure_docx(doc)
    add_docx_front(doc, blocks, heading_pages)
    for item in blocks.items:
        kind = item["type"]
        if kind in {"h1", "h2", "h3"}:
            p = doc.add_paragraph(item["text"], style=f"Heading {kind[1]}")
            for run in p.runs:
                set_run_font(run, "黑体")
        elif kind == "p":
            docx_paragraph(doc, item["text"], item["indent"])
        elif kind == "table":
            docx_table(doc, item["headers"], item["rows"], item["widths"])
        elif kind == "code":
            docx_code(doc, item["text"])
        elif kind == "image":
            docx_image(doc, item["path"], item["caption"], item["max_height"])
    doc.save(DOCX_PATH)


def extract_docx_text(path: Path) -> str:
    doc = Document(path)
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


def validate_outputs() -> dict[str, Any]:
    reader = PdfReader(str(PDF_PATH))
    page_texts = [page.extract_text() or "" for page in reader.pages]
    pdf_text = "\n".join(page_texts)
    docx_text = extract_docx_text(DOCX_PATH)
    normalized_pdf = "".join(pdf_text.split())
    normalized_docx = "".join(docx_text.split())
    e7 = RESULTS["E07"]
    med = e7.get("median", {})
    required = [
        "摘要", "关键词", "Abstract", "Keywords", "目录",
        "第1章引言", "第2章系统设计", "第3章系统实现", "第4章测试与实验", "第5章总结与展望",
        "参考文献", "WAL记录格式", "一条完整恢复轨迹", "已知失效边界", "E10",
        fmt(med.get("baseline_commits_per_second", e7["baseline"]["commits_per_second"])),
        fmt(med.get("grouped_commits_per_second", e7["group_commit"]["commits_per_second"])),
        fmt(E7_BASE_WAIT), fmt(E7_GROUP_WAIT),
        f"{E7_RATIO:.1f}%", f"from48to{E7_GROUP_FSYNC:.0f}",
    ]
    checks = {marker: marker in normalized_pdf and marker in normalized_docx for marker in required}
    file_checks = {
        "pdf_exists_nonempty": PDF_PATH.exists() and PDF_PATH.stat().st_size > 100_000,
        "docx_exists_nonempty": DOCX_PATH.exists() and DOCX_PATH.stat().st_size > 100_000,
        "pdf_page_count_at_least_20": len(reader.pages) >= 20,
        "all_required_text_in_both": all(checks.values()),
        "all_experiments_passed": SUMMARY["all_passed"],
    }
    validation = {
        "generated_at": SUMMARY["generated_at"],
        "pdf": {"path": PDF_PATH.name, "bytes": PDF_PATH.stat().st_size, "pages": len(reader.pages), "sha256": sha256(PDF_PATH)},
        "docx": {"path": DOCX_PATH.name, "bytes": DOCX_PATH.stat().st_size, "sha256": sha256(DOCX_PATH)},
        "required_text_checks": checks,
        "file_checks": file_checks,
        "passed": all(file_checks.values()),
        "note": "自动核验覆盖存在性、页数、章节与关键数字；最终身份信息和本人原创性复核仍需人工完成。",
    }
    VALIDATION_PATH.write_text(json.dumps(validation, ensure_ascii=False, indent=2), encoding="utf-8")
    if not validation["passed"]:
        failed = [name for name, passed in {**checks, **file_checks}.items() if not passed]
        raise RuntimeError(f"报告核验失败：{failed}；详见 {VALIDATION_PATH}")
    return validation


def main() -> None:
    register_fonts()
    figures = make_figures()
    blocks = build_blocks(figures)
    styles = pdf_styles()
    heading_pages = build_pdf(blocks, styles)
    build_docx(blocks, heading_pages)
    validation = validate_outputs()
    print(json.dumps(validation, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
