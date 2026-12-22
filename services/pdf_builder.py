import io
from pathlib import Path
import re
import tempfile
from xml.sax.saxutils import escape

from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer

from services.assets_manager import FONTS_DIR

_FONTS_REGISTERED = False

CREAM_BG = colors.HexColor("#FDF9F0")
GOLD_BORDER = colors.HexColor("#C79D4B")
LIGHT_GOLD = colors.HexColor("#E8D8B5")
DARK_INK = colors.HexColor("#2D241E")
MUTED_INK = colors.HexColor("#7B6854")
ACCENT_RED = colors.HexColor("#8C2D19")
LINK_COLOR = colors.HexColor("#6B4C2A")


def _register_fonts() -> None:
    global _FONTS_REGISTERED
    if _FONTS_REGISTERED:
        return

    regular = FONTS_DIR / "DejaVuSerif.ttf"
    bold = FONTS_DIR / "DejaVuSerif-Bold.ttf"
    italic = FONTS_DIR / "DejaVuSerif-Italic.ttf"

    if not regular.exists():
        raise FileNotFoundError(
            f"Не найден шрифт {regular}. Поместите DejaVuSerif*.ttf в папку assets/fonts/."
        )

    pdfmetrics.registerFont(TTFont("FairySerif", str(regular)))
    pdfmetrics.registerFont(TTFont("FairySerif-Bold", str(bold if bold.exists() else regular)))
    pdfmetrics.registerFont(TTFont("FairySerif-Italic", str(italic if italic.exists() else regular)))
    _FONTS_REGISTERED = True


def _safe_filename(title: str, child_name: str) -> str:
    raw = f"Skazka_{child_name}_{title}".strip()
    safe = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_\-\s]", "", raw)
    safe = re.sub(r"\s+", "_", safe)[:64].strip("_")
    return f"{safe or 'Skazka'}.pdf"


def _normalize_link(bot_link: str) -> tuple[str, str]:
    """Возвращает (короткий текст для отображения, полный URL для клика)."""
    raw = (bot_link or "https://clck.ru/3XnJyR").strip()
    if raw.startswith(("http://", "https://")):
        url = raw
        display = re.sub(r"^https?://", "", raw).rstrip("/")
    else:
        url = f"https://{raw}"
        display = raw.rstrip("/")
    return display, url


def _prepare_compressed_image(image_path: Path, max_px: int = 1000) -> tuple[io.BytesIO, int, int]:
    """Оптимизирует иллюстрацию в JPEG, чтобы PDF весил ~250–450 КБ."""
    with PILImage.open(image_path) as img:
        if img.mode in ("RGBA", "LA", "P"):
            bg = PILImage.new("RGB", img.size, (253, 249, 240))
            rgba = img.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[-1])
            rgb = bg
        else:
            rgb = img.convert("RGB")

        w, h = rgb.size
        if max(w, h) > max_px:
            rgb.thumbnail((max_px, max_px), PILImage.Resampling.LANCZOS)
            w, h = rgb.size

        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=80, optimize=True)
        buf.seek(0)
        return buf, w, h


def build_tale_pdf(
    title: str,
    tale_text: str,
    child_name: str,
    image_path: Path | None,
    bot_link: str = "https://clck.ru/3XnJyR",
) -> Path:
    """Создаёт оформленную A4 PDF-книжку и возвращает путь к временному файлу."""
    _register_fonts()

    tmp_dir = Path(tempfile.mkdtemp(prefix="skazki_pdf_"))
    output_path = tmp_dir / _safe_filename(title, child_name)

    page_w, page_h = A4
    display_link, full_url = _normalize_link(bot_link)

    def draw_page_decor(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(CREAM_BG)
        canvas.rect(0, 0, page_w, page_h, stroke=0, fill=1)

        canvas.setStrokeColor(GOLD_BORDER)
        canvas.setLineWidth(1.2)
        canvas.rect(12 * mm, 12 * mm, page_w - 24 * mm, page_h - 24 * mm, stroke=1, fill=0)

        canvas.setStrokeColor(LIGHT_GOLD)
        canvas.setLineWidth(0.6)
        canvas.rect(14.5 * mm, 14.5 * mm, page_w - 29 * mm, page_h - 29 * mm, stroke=1, fill=0)

        # Нижний колонтитул: название бота + кликабельная ссылка
        footer_y = 16.5 * mm
        prefix = "Бот «Сказки и байки» • "
        canvas.setFont("FairySerif-Italic", 8.8)
        canvas.setFillColor(MUTED_INK)
        canvas.drawString(20 * mm, footer_y, prefix)

        prefix_w = canvas.stringWidth(prefix, "FairySerif-Italic", 8.8)
        link_x = 20 * mm + prefix_w
        link_w = canvas.stringWidth(display_link, "FairySerif-Italic", 8.8)

        canvas.setFillColor(LINK_COLOR)
        canvas.drawString(link_x, footer_y, display_link)
        canvas.setStrokeColor(LINK_COLOR)
        canvas.setLineWidth(0.4)
        canvas.line(link_x, footer_y - 1.2, link_x + link_w, footer_y - 1.2)
        canvas.linkURL(
            full_url,
            (link_x, footer_y - 2, link_x + link_w, footer_y + 9),
            relative=0,
        )

        canvas.setFillColor(MUTED_INK)
        canvas.drawRightString(page_w - 20 * mm, footer_y, f"— {doc.page} —")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        leftMargin=22 * mm,
        rightMargin=22 * mm,
        topMargin=22 * mm,
        bottomMargin=24 * mm,
        title=title,
        author="Сказки и байки",
    )

    subtitle_style = ParagraphStyle(
        "Subtitle",
        fontName="FairySerif-Italic",
        fontSize=11,
        leading=15,
        alignment=TA_CENTER,
        textColor=MUTED_INK,
        spaceAfter=4,
    )
    title_style = ParagraphStyle(
        "Title",
        fontName="FairySerif-Bold",
        fontSize=19,
        leading=25,
        alignment=TA_CENTER,
        textColor=ACCENT_RED,
        spaceAfter=8,
    )
    ornament_style = ParagraphStyle(
        "Ornament",
        fontName="FairySerif",
        fontSize=11,
        leading=14,
        alignment=TA_CENTER,
        textColor=GOLD_BORDER,
        spaceAfter=10,
    )
    body_style = ParagraphStyle(
        "Body",
        fontName="FairySerif",
        fontSize=11.8,
        leading=18.2,
        alignment=TA_JUSTIFY,
        firstLineIndent=18,
        textColor=DARK_INK,
        spaceAfter=7,
    )

    story = [
        Paragraph(f"Персональная русская сказка • Главный герой: {escape(child_name)}", subtitle_style),
        Paragraph(escape(title), title_style),
        Paragraph("—  ♦  —", ornament_style),
    ]

    if image_path and image_path.is_file():
        img_buf, img_w, img_h = _prepare_compressed_image(image_path)
        max_w = page_w - 48 * mm
        max_h = 88 * mm
        scale = min(max_w / img_w, max_h / img_h)
        draw_w = img_w * scale
        draw_h = img_h * scale
        story.append(Image(img_buf, width=draw_w, height=draw_h))
        story.append(Spacer(1, 7 * mm))

    paragraphs = [p.strip() for p in tale_text.split("\n") if p.strip()]
    for para in paragraphs:
        story.append(Paragraph(escape(para), body_style))

    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph("—  ♦  Конец сказки  ♦  —", ornament_style))

    doc.build(story, onFirstPage=draw_page_decor, onLaterPages=draw_page_decor)
    return output_path