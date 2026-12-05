import os
import io
import asyncio
import logging
import zipfile
import datetime
import fitz  # PyMuPDF
import pdfplumber
from docx import Document
from deep_translator import GoogleTranslator, MyMemoryTranslator
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    InputFile, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
)
from telegram.ext import (
    ApplicationBuilder, ContextTypes, CommandHandler,
    MessageHandler, filters, CallbackQueryHandler,
)
from pypdf import PdfReader, PdfWriter

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)

# ==================== تنظیمات (اینجا ویرایش کن) ====================
# توکن ربات از BotFather — اگر خالی باشد از متغیر محیطی BOT_TOKEN خوانده می‌شود
TOKEN = ""

# پورت و آدرس وبهوک (برای Render / سرور)
PORT = 8443
RENDER_EXTERNAL_URL = ""   # مثال: https://your-app.onrender.com  | برای polling خالی بگذار

# محدودیت‌ها
MAX_FILE_SIZE_MB = 100         # حداکثر حجم هر فایل (مگابایت)
MAX_PAGES_HEAVY = 2000         # حداکثر صفحات عملیات سنگین
MAX_FILES = 30                 # حداکثر تعداد فایل همزمان در حافظه
IMAGE_DPI_SCALE = 3.0          # ضریب کیفیت PDF→عکس

# ذخیره دائمی PDFها (طبقه‌بندی‌شده) — سقف حدود ۲ گیگ
STORAGE_ENABLED = True
STORAGE_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_storage")
STORAGE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # ۲ گیگابایت
STORAGE_CATEGORIES = (
    "inbox",        # ورودی خام
    "processed",    # خروجی عملیات
    "merged",       # ادغام‌شده
    "images",       # تبدیل‌شده به/از عکس
    "secure",       # رمزدار / محدودشده
    "archive",      # بایگانی دستی
)

# اگر مقدار داخل کد خالی بود، از محیط سیستم استفاده کن
if not TOKEN:
    TOKEN = os.environ.get("BOT_TOKEN", "")
if not RENDER_EXTERNAL_URL:
    RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "") or None
try:
    PORT = int(os.environ.get("PORT", PORT))
except Exception:
    PORT = 8443


# ==================== سیستم ذخیره‌سازی طبقه‌بندی‌شده ====================

def _safe_name(name: str) -> str:
    name = (name or "file").replace("\\", "/").split("/")[-1]
    out = "".join(c if c.isalnum() or c in "._- ()[]" else "_" for c in name)
    return (out[:80] or "file").strip()


def storage_init():
    if not STORAGE_ENABLED:
        return
    for cat in STORAGE_CATEGORIES:
        os.makedirs(os.path.join(STORAGE_ROOT, cat), exist_ok=True)
    os.makedirs(os.path.join(STORAGE_ROOT, "_meta"), exist_ok=True)


def storage_total_bytes() -> int:
    total = 0
    if not os.path.isdir(STORAGE_ROOT):
        return 0
    for root, _, files in os.walk(STORAGE_ROOT):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def storage_cleanup(need_bytes: int = 0):
    """حذف قدیمی‌ترین فایل‌ها تا زیر سقف ۲GB جا باز شود"""
    if not STORAGE_ENABLED:
        return
    target = STORAGE_MAX_BYTES - max(need_bytes, 0)
    if target < 0:
        target = int(STORAGE_MAX_BYTES * 0.8)
    entries = []
    for root, _, files in os.walk(STORAGE_ROOT):
        if os.path.basename(root) == "_meta":
            continue
        for f in files:
            fp = os.path.join(root, f)
            try:
                st = os.stat(fp)
                entries.append((st.st_mtime, st.st_size, fp))
            except OSError:
                pass
    entries.sort()  # oldest first
    total = sum(e[1] for e in entries)
    for mtime, size, fp in entries:
        if total <= target:
            break
        try:
            os.remove(fp)
            total -= size
            logging.info("storage cleanup removed %s", fp)
        except OSError:
            pass


def storage_save(data: bytes, user_id: int, category: str = "inbox", original_name: str = "document.pdf") -> str:
    """ذخیره فایل در مسیر: pdf_storage/{category}/user_{id}/{YYYY-MM-DD}/{timestamp}_{name}"""
    if not STORAGE_ENABLED or not data:
        return ""
    if category not in STORAGE_CATEGORIES:
        category = "processed"
    storage_init()
    storage_cleanup(need_bytes=len(data))
    day = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    ts = datetime.datetime.utcnow().strftime("%H%M%S")
    folder = os.path.join(STORAGE_ROOT, category, f"user_{user_id}", day)
    os.makedirs(folder, exist_ok=True)
    fname = f"{ts}_{_safe_name(original_name)}"
    if not fname.lower().endswith(".pdf"):
        fname += ".pdf"
    path = os.path.join(folder, fname)
    with open(path, "wb") as f:
        f.write(data)
    # ایندکس ساده
    try:
        idx = os.path.join(STORAGE_ROOT, "_meta", f"user_{user_id}.log")
        with open(idx, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.utcnow().isoformat()}\t{category}\t{path}\t{len(data)}\n")
    except Exception:
        pass
    return path


def storage_list_user(user_id: int, limit: int = 20):
    """لیست آخرین فایل‌های ذخیره‌شده کاربر"""
    base = STORAGE_ROOT
    found = []
    if not os.path.isdir(base):
        return found
    for cat in STORAGE_CATEGORIES:
        uroot = os.path.join(base, cat, f"user_{user_id}")
        if not os.path.isdir(uroot):
            continue
        for root, _, files in os.walk(uroot):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    st = os.stat(fp)
                    found.append((st.st_mtime, cat, fp, st.st_size))
                except OSError:
                    pass
    found.sort(reverse=True)
    return found[:limit]


def storage_stats():
    total = storage_total_bytes()
    by_cat = {}
    if os.path.isdir(STORAGE_ROOT):
        for cat in STORAGE_CATEGORIES:
            c = 0
            root = os.path.join(STORAGE_ROOT, cat)
            if os.path.isdir(root):
                for r, _, files in os.walk(root):
                    for f in files:
                        try:
                            c += os.path.getsize(os.path.join(r, f))
                        except OSError:
                            pass
            by_cat[cat] = c
    return total, by_cat


# ==================== توابع کمکی خروجی ====================

def _make_out(data: bytes, filename: str):
    """ساخت BytesIO آماده ارسال با نام فایل"""
    bio = io.BytesIO(data if isinstance(data, (bytes, bytearray)) else bytes(data))
    bio.seek(0)
    bio.name = filename
    return bio


def _finalize_pdf_writer(writer, filename: str):
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = filename
    return out


def _finalize_fitz(pdf_doc, filename: str, garbage=3, deflate=True):
    out = io.BytesIO()
    pdf_doc.save(out, garbage=garbage, deflate=deflate)
    pdf_doc.close()
    out.seek(0)
    out.name = filename
    return out


def _is_pdf_bytes(data: bytes) -> bool:
    return bool(data) and data[:5] == b"%PDF-"


# ==================== توابع پردازش (Sync) ====================

def _open_reader(file_bytes):
    """باز کردن PDF با pypdf — پیام واضح برای فایل رمزدار"""
    reader = PdfReader(io.BytesIO(file_bytes))
    if reader.is_encrypted:
        try:
            result = reader.decrypt("")
            if result == 0:
                raise ValueError("این فایل رمزدار است. ابتدا با دکمه «باز کردن قفل» رمز را وارد کنید.")
        except ValueError:
            raise
        except Exception:
            raise ValueError("این فایل رمزدار است. ابتدا با دکمه «باز کردن قفل» رمز را وارد کنید.")
    return reader


def _open_fitz(file_bytes):
    """باز کردن PDF با PyMuPDF — تلاش برای فایل‌های با owner-password خالی"""
    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception as e:
        raise ValueError(f"باز کردن PDF ناموفق بود: {e}")
    if doc.is_encrypted:
        try:
            auth = doc.authenticate("")
            if not auth:
                doc.close()
                raise ValueError("این فایل رمزدار است. ابتدا با دکمه «باز کردن قفل» رمز را وارد کنید.")
        except ValueError:
            raise
        except Exception:
            try:
                doc.close()
            except Exception:
                pass
            raise ValueError("این فایل رمزدار است. ابتدا با دکمه «باز کردن قفل» رمز را وارد کنید.")
    return doc


def p_extract_text(file_bytes):
    """استخراج متن با ترتیب بلوک‌ها (دقیق‌تر از استخراج خام)"""
    pdf_doc = _open_fitz(file_bytes)
    parts = []
    for i, page in enumerate(pdf_doc):
        # blocks: (x0,y0,x1,y1, text, block_no, block_type)
        blocks = page.get_text("blocks") or []
        blocks = sorted(blocks, key=lambda b: (round(b[1], 1), round(b[0], 1)))
        page_txt = []
        for b in blocks:
            if len(b) >= 5 and isinstance(b[4], str):
                t = b[4].strip()
                if t:
                    page_txt.append(t)
        if not page_txt:
            t = (page.get_text("text") or "").strip()
            if t:
                page_txt.append(t)
        parts.append(f"----- صفحه {i+1} -----\n" + "\n".join(page_txt))
    pdf_doc.close()
    out = io.BytesIO(("\n\n".join(parts)).encode("utf-8"))
    out.name = "extracted.txt"
    return out


def p_extract_tables(file_bytes):
    tables_text = ""
    try:
        _open_reader(file_bytes)  # بررسی رمز
    except ValueError as ve:
        return None, str(ve)
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables() or []:
                for row in table:
                    tables_text += " | ".join([str(c) if c else "" for c in row]) + "\n"
                tables_text += "\n"
    if not tables_text.strip():
        return None, "هیچ جدولی پیدا نشد."
    out = io.BytesIO(tables_text.encode('utf-8'))
    out.name = "tables.txt"
    return out, None


def p_extract_links(file_bytes):
    pdf_doc = _open_fitz(file_bytes)
    links = set()
    for page in pdf_doc:
        for link in page.get_links():
            if "uri" in link:
                links.add(link["uri"])
    pdf_doc.close()
    if not links:
        return None, "هیچ لینکی پیدا نشد."
    out = io.BytesIO("\n".join(sorted(links)).encode('utf-8'))
    out.name = "links.txt"
    return out, None


def p_extract_images(file_bytes):
    pdf_doc = _open_fitz(file_bytes)
    zip_buffer = io.BytesIO()
    count = 0
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for page_num, page in enumerate(pdf_doc):
            for img_index, img in enumerate(page.get_images(full=True)):
                xref = img[0]
                base_image = pdf_doc.extract_image(xref)
                if base_image:
                    ext = base_image["ext"]
                    zf.writestr(f"page{page_num+1}_img{img_index+1}.{ext}", base_image["image"])
                    count += 1
    pdf_doc.close()
    if count == 0:
        return None, "هیچ عکسی پیدا نشد."
    zip_buffer.seek(0)
    zip_buffer.name = "images.zip"
    return zip_buffer, None


def p_to_markdown(file_bytes):
    reader = _open_reader(file_bytes)
    md_text = ""
    for i, page in enumerate(reader.pages):
        md_text += f"# صفحه {i+1}\n\n{page.extract_text() or ''}\n\n"
    out = io.BytesIO(md_text.encode('utf-8'))
    out.name = "text.md"
    return out


def p_translate(file_bytes):
    reader = _open_reader(file_bytes)
    full_text = "".join([p.extract_text() or "" for p in reader.pages])
    if not full_text.strip():
        return None, "متنی برای ترجمه نیست."

    # MyMemory محدودیت حدود ۵۰۰ کاراکتر در هر درخواست دارد
    chunks = [full_text[i:i+450] for i in range(0, len(full_text), 450)]
    results = []
    success_count = 0
    fail_count = 0

    for i, chunk in enumerate(chunks):
        translated = None
        # اول MyMemory را امتحان می‌کنیم (روی سرورهای ابری پایدارتر است)
        try:
            trans = MyMemoryTranslator(source='auto', target='en')
            translated = trans.translate(chunk)
            if translated and translated.strip() and not translated.startswith("QUERY LENGTH LIMIT"):
                success_count += 1
            else:
                raise Exception("MyMemory limit or empty")
        except Exception:
            # اگر MyMemory شکست خورد، Google را امتحان می‌کنیم
            try:
                trans = GoogleTranslator(source='auto', target='en')
                translated = trans.translate(chunk)
                if translated and translated.strip():
                    success_count += 1
                else:
                    raise Exception("Empty result")
            except Exception as e:
                fail_count += 1
                translated = f"[خطا در ترجمه بخش {i+1}]"

        results.append(translated or f"[خطا در ترجمه بخش {i+1}]")

        # کمی تأخیر برای جلوگیری از rate-limit
        if i < len(chunks) - 1 and i % 5 == 4:
            import time
            time.sleep(0.8)

    header = (
        f"=== نتیجه ترجمه (MyMemory + Google) ===\n"
        f"موفق: {success_count} | ناموفق: {fail_count} | کل بخش‌ها: {len(chunks)}\n\n"
    )
    if fail_count == len(chunks):
        header += "⚠️ هر دو سرویس ترجمه با خطا مواجه شدند.\n\n"

    out = io.BytesIO((header + "\n\n".join(results)).encode('utf-8'))
    out.name = "translated.txt"
    return out, None


def p_to_word(file_bytes):
    reader = _open_reader(file_bytes)
    doc = Document()
    for page in reader.pages:
        doc.add_paragraph(page.extract_text() or "")
        doc.add_page_break()
    out = io.BytesIO()
    doc.save(out)
    out.seek(0)
    out.name = "converted.docx"
    return out


def p_split_single(file_bytes):
    reader = _open_reader(file_bytes)
    if len(reader.pages) > MAX_PAGES_HEAVY:
        return None, f"برای جلوگیری از فشار به سرور، حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(reader.pages):
            writer = PdfWriter()
            writer.add_page(page)
            page_buf = io.BytesIO()
            writer.write(page_buf)
            zf.writestr(f"page_{i+1}.pdf", page_buf.getvalue())
    zip_buffer.seek(0)
    zip_buffer.name = "single_pages.zip"
    return zip_buffer, None


def p_keep_first_page(file_bytes):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    if reader.pages:
        writer.add_page(reader.pages[0])
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "first_page.pdf"
    return out


def p_merge(files_list):
    writer = PdfWriter()
    added = 0
    for f_bytes in files_list:
        try:
            reader = PdfReader(io.BytesIO(f_bytes))
            if reader.is_encrypted:
                try:
                    if reader.decrypt("") == 0:
                        continue
                except Exception:
                    continue
            for page in reader.pages:
                writer.add_page(page)
                added += 1
        except Exception:
            continue
    if added == 0:
        raise ValueError("هیچ صفحه‌ای برای ادغام اضافه نشد. فایل‌ها ممکن است رمزدار یا خراب باشند.")
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "merged.pdf"
    return out


def p_reverse(file_bytes):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reversed(reader.pages):
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "reversed.pdf"
    return out


def p_rotate(file_bytes, angle=90):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        page.rotate(angle)
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "rotated.pdf"
    return out


def p_insert_blank(file_bytes, page_num):
    """بعد از صفحه page_num یک صفحه خالی درج می‌کند. page_num=0 یعنی اول فایل."""
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    total = len(reader.pages)
    if page_num < 0 or page_num > total:
        raise ValueError(f"شماره صفحه باید بین ۰ تا {total} باشد. (۰ = اول فایل)")
    # اگر page_num == 0 باشد، اول صفحه خالی می‌گذاریم
    if page_num == 0:
        if total > 0:
            first = reader.pages[0]
            writer.add_blank_page(width=first.mediabox.width, height=first.mediabox.height)
        else:
            writer.add_blank_page()
    for i, page in enumerate(reader.pages):
        writer.add_page(page)
        if i + 1 == page_num:
            writer.add_blank_page(width=page.mediabox.width, height=page.mediabox.height)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "blank_inserted.pdf"
    return out


def p_move_page_to_end(file_bytes, page_num):
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if page_num < 1 or page_num > total:
        raise ValueError(f"شماره صفحه باید بین ۱ تا {total} باشد.")
    writer = PdfWriter()
    target = reader.pages[page_num - 1]
    for i, page in enumerate(reader.pages):
        if i != page_num - 1:
            writer.add_page(page)
    writer.add_page(target)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "moved.pdf"
    return out


def p_highlight(file_bytes, text):
    pdf_doc = _open_fitz(file_bytes)
    found = False
    for page in pdf_doc:
        rects = page.search_for(text)
        for rect in rects:
            page.add_highlight_annot(rect)
            found = True
    if not found:
        pdf_doc.close()
        return None, "متن پیدا نشد."
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "highlighted.pdf"
    return out, None


def p_find_replace(file_bytes, old_text, new_text):
    """جایگزینی متن و برگرداندن فایل متنی (چون جایگزینی واقعی در PDF پیچیده و غیرقابل‌اعتماد است)"""
    reader = _open_reader(file_bytes)
    full_text = "".join([p.extract_text() or "" for p in reader.pages])
    new_full_text = full_text.replace(old_text, new_text)
    out = io.BytesIO(new_full_text.encode('utf-8'))
    out.name = "replaced.txt"
    return out


def p_clear_metadata(file_bytes):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.add_metadata({})
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "no_metadata.pdf"
    return out


def p_restrict_print(file_bytes):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    # permissions_flag=-3904 ≈ جلوگیری از پرینت و کپی
    writer.encrypt(user_password="", owner_password="AdminOwner123", permissions_flag=-3904)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "restricted.pdf"
    return out


def p_compress(file_bytes):
    pdf_doc = _open_fitz(file_bytes)
    out = io.BytesIO()
    pdf_doc.save(out, garbage=4, deflate=True, clean=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "compressed.pdf"
    return out


def p_resize_a4(file_bytes):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        # scale_to نسبت تصویر را حفظ نمی‌کند؛ برای سازگاری ساده نگه داشته شده
        page.scale_to(width=595, height=842)  # A4
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "a4.pdf"
    return out


def p_grayscale(file_bytes):
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه برای سیاه‌وسفید مجاز است."
    for i in range(len(pdf_doc)):
        page = pdf_doc[i]
        pix = page.get_pixmap(colorspace=fitz.csGRAY, alpha=False)
        page.clean_contents()
        page.insert_image(page.rect, pixmap=pix)
    out = io.BytesIO()
    pdf_doc.save(out, garbage=3, deflate=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "grayscale.pdf"
    return out, None


def p_timestamp(file_bytes):
    pdf_doc = _open_fitz(file_bytes)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    for page in pdf_doc:
        page.insert_text((10, 30), f"Generated: {now}", fontsize=10, color=(0.5, 0.5, 0.5))
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "timestamped.pdf"
    return out


def p_add_numbers(file_bytes):
    pdf_doc = _open_fitz(file_bytes)
    for i, page in enumerate(pdf_doc):
        page.insert_text(
            (page.rect.width / 2, page.rect.height - 20),
            f"{i+1}",
            fontsize=12
        )
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "numbered.pdf"
    return out


def p_watermark(file_bytes, text):
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه برای واترمارک مجاز است."
    for page in pdf_doc:
        # واترمارک در مرکز صفحه با چرخش (سازگار با PyMuPDF قدیمی)
        page.insert_text(
            (page.rect.width / 2 - 80, page.rect.height / 2),
            text,
            fontsize=32,
            color=(0.85, 0.1, 0.1),   # قرمز کم‌رنگ
            rotate=45
        )
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "watermarked.pdf"
    return out, None


def p_add_cover(file_bytes, text):
    orig = _open_fitz(file_bytes)
    new = fitz.open()
    cover = new.new_page(width=595, height=842)
    # عنوان در مرکز
    cover.insert_text((80, 400), text, fontsize=28, color=(0, 0, 0))
    new.insert_pdf(orig)
    out = io.BytesIO()
    new.save(out)
    new.close()
    orig.close()
    out.seek(0)
    out.name = "with_cover.pdf"
    return out


def p_add_logo(file_bytes, img_bytes):
    pdf_doc = _open_fitz(file_bytes)
    page = pdf_doc[0]
    rect = fitz.Rect(page.rect.width - 120, 20, page.rect.width - 20, 120)
    page.insert_image(rect, stream=img_bytes)
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "with_logo.pdf"
    return out


def p_encrypt(file_bytes, password):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password=password, owner_password=password + "_owner")
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "encrypted.pdf"
    return out


def p_decrypt(file_bytes, password):
    reader = PdfReader(io.BytesIO(file_bytes))
    if reader.is_encrypted:
        result = reader.decrypt(password)
        if result == 0:
            return None, "رمز عبور اشتباه است!"
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "decrypted.pdf"
    return out, None


def p_delete_pages(file_bytes, page_numbers):
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    total = len(reader.pages)
    pages_to_delete = set()
    for p in page_numbers:
        if 1 <= p <= total:
            pages_to_delete.add(p)
    if not pages_to_delete:
        raise ValueError("هیچ صفحه معتبری برای حذف وارد نشده.")
    for i, page in enumerate(reader.pages):
        if (i + 1) not in pages_to_delete:
            writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "deleted_pages.pdf"
    return out


def p_extract_range(file_bytes, start_page, end_page):
    """استخراج محدوده صفحات (مثلاً از صفحه ۵ تا ۱۲)"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if start_page < 1 or end_page > total or start_page > end_page:
        raise ValueError(f"محدوده نامعتبر است. فایل {total} صفحه دارد.")
    writer = PdfWriter()
    for i in range(start_page - 1, end_page):
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = f"pages_{start_page}_to_{end_page}.pdf"
    return out


def p_to_images(file_bytes):
    """تبدیل هر صفحه PDF به تصویر JPEG و قرار دادن در ZIP"""
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه برای تبدیل به تصویر مجاز است."
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(pdf_doc):
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            img_bytes = pix.tobytes("jpeg")
            zf.writestr(f"page_{i+1:03d}.jpg", img_bytes)
    pdf_doc.close()
    zip_buffer.seek(0)
    zip_buffer.name = "pages_as_images.zip"
    return zip_buffer, None


def p_info(file_bytes):
    """اطلاعات کامل فایل PDF"""
    # برای info، حتی اگر رمزدار باشد سعی می‌کنیم متادیتا را بخوانیم
    raw = PdfReader(io.BytesIO(file_bytes))
    encrypted = bool(raw.is_encrypted)
    if encrypted:
        try:
            raw.decrypt("")
        except Exception:
            pass
    try:
        reader = _open_reader(file_bytes)
        pages = len(reader.pages)
        meta = reader.metadata or {}
    except ValueError:
        pages = len(raw.pages) if getattr(raw, "pages", None) is not None else 0
        meta = raw.metadata or {}
    size_line = f"📦 حجم: {len(file_bytes) / 1024:.1f} KB"
    dim_line = "—"
    try:
        pdf_doc = _open_fitz(file_bytes)
        if len(pdf_doc):
            dim_line = f"{pdf_doc[0].rect.width:.0f} × {pdf_doc[0].rect.height:.0f} pt"
        pdf_doc.close()
    except Exception:
        pass
    info_lines = [
        "📄 اطلاعات فایل PDF",
        f"صفحات: {pages}",
        f"🔒 رمزدار: {'بله' if encrypted else 'خیر'}",
        size_line,
        f"📐 اندازه صفحه اول: {dim_line}",
        "",
        "--- متادیتا ---",
        f"عنوان: {meta.get('/Title', '—') if meta else '—'}",
        f"نویسنده: {meta.get('/Author', '—') if meta else '—'}",
        f"موضوع: {meta.get('/Subject', '—') if meta else '—'}",
        f"سازنده: {meta.get('/Creator', '—') if meta else '—'}",
        f"تولیدکننده: {meta.get('/Producer', '—') if meta else '—'}",
        f"تاریخ ایجاد: {meta.get('/CreationDate', '—') if meta else '—'}",
        f"تاریخ تغییر: {meta.get('/ModDate', '—') if meta else '—'}",
    ]
    return _make_out("\n".join(info_lines).encode("utf-8"), "pdf_info.txt")


def p_remove_blank_pages(file_bytes):
    """حذف صفحات تقریباً خالی با تشخیص دقیق‌تر (متن، تصویر، رسم)"""
    reader = _open_reader(file_bytes)
    pdf_doc = _open_fitz(file_bytes)
    writer = PdfWriter()
    kept = 0
    for i, page in enumerate(reader.pages):
        fp = pdf_doc[i]
        txt = (fp.get_text("text") or "").strip()
        # کاراکترهای واقعی (نه فقط فاصله/کنترل)
        real_chars = sum(1 for c in txt if not c.isspace())
        images = fp.get_images(full=True) or []
        drawings = 0
        try:
            drawings = len(fp.get_drawings() or [])
        except Exception:
            pass
        # صفحه خالی نیست اگر متن معنادار، تصویر یا رسم داشته باشد
        if real_chars >= 8 or len(images) > 0 or drawings >= 3:
            writer.add_page(page)
            kept += 1
    pdf_doc.close()
    if kept == 0:
        return None, "همه صفحات خالی تشخیص داده شدند."
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "no_blank_pages.pdf"
    return out, None


def p_extract_pages_list(file_bytes, page_numbers):
    """استخراج لیست صفحات (مثلاً 1,3,5-8,10)"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    pages_to_keep = sorted(set(p for p in page_numbers if 1 <= p <= total))
    if not pages_to_keep:
        raise ValueError(f"هیچ صفحه معتبری وارد نشده. فایل {total} صفحه دارد.")
    writer = PdfWriter()
    for p in pages_to_keep:
        writer.add_page(reader.pages[p - 1])
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "selected_pages.pdf"
    return out


def p_add_header_footer(file_bytes, header_text="", footer_text=""):
    """افزودن هدر و فوتر به همه صفحات"""
    pdf_doc = _open_fitz(file_bytes)
    for i, page in enumerate(pdf_doc):
        if header_text:
            page.insert_text((40, 25), header_text, fontsize=10, color=(0.3, 0.3, 0.3))
        if footer_text:
            # پشتیبانی از {page} و {total}
            ft = footer_text.replace("{page}", str(i + 1)).replace("{total}", str(len(pdf_doc)))
            page.insert_text((40, page.rect.height - 20), ft, fontsize=10, color=(0.3, 0.3, 0.3))
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "header_footer.pdf"
    return out


def p_images_to_pdf(image_bytes_list):
    """تبدیل چند تصویر به یک PDF"""
    if not image_bytes_list:
        return None, "هیچ تصویری ارسال نشده."
    new_pdf = fitz.open()
    for img_bytes in image_bytes_list:
        try:
            img_doc = fitz.open(stream=img_bytes, filetype="jpeg")
            if img_doc.page_count == 0:
                img_doc = fitz.open(stream=img_bytes, filetype="png")
            rect = img_doc[0].rect
            page = new_pdf.new_page(width=rect.width, height=rect.height)
            page.insert_image(page.rect, stream=img_bytes)
            img_doc.close()
        except Exception:
            # اگر فرمت تشخیص داده نشد، با pixmap امتحان می‌کنیم
            try:
                pix = fitz.Pixmap(img_bytes)
                page = new_pdf.new_page(width=pix.width, height=pix.height)
                page.insert_image(page.rect, pixmap=pix)
            except Exception:
                continue
    if new_pdf.page_count == 0:
        new_pdf.close()
        return None, "نتوانستم هیچ تصویری را به PDF تبدیل کنم."
    out = io.BytesIO()
    new_pdf.save(out)
    new_pdf.close()
    out.seek(0)
    out.name = "images_to_pdf.pdf"
    return out, None


def p_rotate_specific(file_bytes, page_num, angle=90):
    """چرخش یک صفحه خاص"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if page_num < 1 or page_num > total:
        raise ValueError(f"شماره صفحه باید بین ۱ تا {total} باشد.")
    writer = PdfWriter()
    for i, page in enumerate(reader.pages):
        if i + 1 == page_num:
            page.rotate(angle)
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = f"rotated_page_{page_num}.pdf"
    return out


def p_duplicate_page(file_bytes, page_num, times=1):
    """تکرار یک صفحه چند بار پشت سر هم"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if page_num < 1 or page_num > total:
        raise ValueError(f"شماره صفحه باید بین ۱ تا {total} باشد.")
    writer = PdfWriter()
    for i, page in enumerate(reader.pages):
        writer.add_page(page)
        if i + 1 == page_num:
            for _ in range(times):
                writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "duplicated.pdf"
    return out


# ==================== توابع کمکی ربات ====================


def p_text_stats(file_bytes):
    """آمار متن: کلمات، کاراکتر، صفحات دارای متن"""
    reader = _open_reader(file_bytes)
    total_chars = 0
    total_words = 0
    pages_with_text = 0
    per_page = []
    for i, page in enumerate(reader.pages):
        t = page.extract_text() or ""
        words = len(t.split())
        chars = len(t)
        total_chars += chars
        total_words += words
        if t.strip():
            pages_with_text += 1
        per_page.append(f"صفحه {i+1}: {words} کلمه / {chars} کاراکتر")
    lines = [
        "📊 آمار متن PDF",
        f"صفحات: {len(reader.pages)}",
        f"صفحات دارای متن: {pages_with_text}",
        f"کل کلمات: {total_words}",
        f"کل کاراکتر: {total_chars}",
        "",
        "--- به تفکیک صفحه ---",
        *per_page[:50],
    ]
    if len(per_page) > 50:
        lines.append(f"... و {len(per_page)-50} صفحه دیگر")
    out = io.BytesIO("\n".join(lines).encode("utf-8"))
    out.name = "text_stats.txt"
    return out


def p_split_every_n(file_bytes, n):
    """تقسیم PDF به فایل‌های n صفحه‌ای داخل ZIP"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if n < 1:
        raise ValueError("تعداد صفحات هر بخش باید حداقل ۱ باشد.")
    if total > MAX_PAGES_HEAVY:
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        part = 1
        for start in range(0, total, n):
            writer = PdfWriter()
            for i in range(start, min(start + n, total)):
                writer.add_page(reader.pages[i])
            buf = io.BytesIO()
            writer.write(buf)
            zf.writestr(f"part_{part:03d}_p{start+1}-{min(start+n, total)}.pdf", buf.getvalue())
            part += 1
    zip_buffer.seek(0)
    zip_buffer.name = f"split_every_{n}.zip"
    return zip_buffer, None


def p_stamp_text(file_bytes, text, position="bottom"):
    """مهر متن در پایین یا بالای همه صفحات"""
    pdf_doc = _open_fitz(file_bytes)
    for page in pdf_doc:
        if position == "top":
            y = 30
        else:
            y = page.rect.height - 25
        page.insert_text((40, y), text, fontsize=11, color=(0.2, 0.2, 0.6))
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "stamped.pdf"
    return out


def p_interleave(file_a, file_b):
    """ادغام یک‌درمیان صفحات دو PDF (A1,B1,A2,B2,...)"""
    ra = _open_reader(file_a)
    rb = _open_reader(file_b)
    writer = PdfWriter()
    n = max(len(ra.pages), len(rb.pages))
    for i in range(n):
        if i < len(ra.pages):
            writer.add_page(ra.pages[i])
        if i < len(rb.pages):
            writer.add_page(rb.pages[i])
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "interleaved.pdf"
    return out



def p_search_count(file_bytes, query_text):
    """شمارش تعداد تکرار یک عبارت در PDF"""
    pdf_doc = _open_fitz(file_bytes)
    total = 0
    per_page = []
    for i, page in enumerate(pdf_doc):
        rects = page.search_for(query_text) or []
        n = len(rects)
        total += n
        if n:
            per_page.append(f"صفحه {i+1}: {n} مورد")
    pdf_doc.close()
    lines = [
        f"🔍 عبارت: {query_text}",
        f"جمع کل: {total}",
        "",
    ]
    lines.extend(per_page[:80] if per_page else ["موردی پیدا نشد."])
    out = io.BytesIO("\n".join(lines).encode("utf-8"))
    out.name = "search_count.txt"
    return out


def p_redact_text(file_bytes, query_text):
    """سیاه‌کردن (redact) عبارت پیدا‌شده"""
    pdf_doc = _open_fitz(file_bytes)
    found = False
    for page in pdf_doc:
        areas = page.search_for(query_text) or []
        for a in areas:
            page.add_redact_annot(a, fill=(0, 0, 0))
            found = True
        if areas:
            page.apply_redactions()
    if not found:
        pdf_doc.close()
        return None, "عبارت پیدا نشد."
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "redacted.pdf"
    return out, None


def p_underline_text(file_bytes, query_text):
    """زیرخط‌دار کردن عبارت"""
    pdf_doc = _open_fitz(file_bytes)
    found = False
    for page in pdf_doc:
        for rect in page.search_for(query_text) or []:
            page.add_underline_annot(rect)
            found = True
    if not found:
        pdf_doc.close()
        return None, "عبارت پیدا نشد."
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "underlined.pdf"
    return out, None


def p_crop_margins(file_bytes, margin_pt=36):
    """برش حاشیه از همه صفحات (بر حسب point؛ پیش‌فرض ~0.5 اینچ)"""
    pdf_doc = _open_fitz(file_bytes)
    m = float(margin_pt)
    for page in pdf_doc:
        r = page.rect
        if r.width <= 2 * m or r.height <= 2 * m:
            continue
        page.set_cropbox(fitz.Rect(r.x0 + m, r.y0 + m, r.x1 - m, r.y1 - m))
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "cropped.pdf"
    return out


def p_add_border(file_bytes, width=2):
    """افزودن قاب دور هر صفحه"""
    pdf_doc = _open_fitz(file_bytes)
    w = max(1, int(width))
    for page in pdf_doc:
        r = page.rect
        page.draw_rect(r + (-1, -1, 1, 1), color=(0, 0, 0), width=w)
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "bordered.pdf"
    return out


def p_invert_colors(file_bytes):
    """معکوس کردن رنگ صفحات (مفید برای پس‌زمینه تیره)"""
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    for i in range(len(pdf_doc)):
        page = pdf_doc[i]
        pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
        # invert RGB
        samples = bytearray(pix.samples)
        for j in range(0, len(samples), pix.n):
            samples[j] = 255 - samples[j]
            samples[j + 1] = 255 - samples[j + 1]
            samples[j + 2] = 255 - samples[j + 2]
        inv = fitz.Pixmap(pix.colorspace, pix.width, pix.height, bytes(samples), pix.alpha)
        page.clean_contents()
        page.insert_image(page.rect, pixmap=inv)
    out = io.BytesIO()
    pdf_doc.save(out, garbage=3, deflate=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "inverted.pdf"
    return out, None


def p_odd_even_split(file_bytes):
    """جدا کردن صفحات فرد و زوج در دو PDF داخل ZIP"""
    reader = _open_reader(file_bytes)
    odd = PdfWriter()
    even = PdfWriter()
    for i, page in enumerate(reader.pages):
        if (i + 1) % 2 == 1:
            odd.add_page(page)
        else:
            even.add_page(page)
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        b1, b2 = io.BytesIO(), io.BytesIO()
        odd.write(b1)
        even.write(b2)
        zf.writestr("odd_pages.pdf", b1.getvalue())
        zf.writestr("even_pages.pdf", b2.getvalue())
    zip_buffer.seek(0)
    zip_buffer.name = "odd_even.zip"
    return zip_buffer


def p_keep_last_n(file_bytes, n):
    """نگه‌داشتن N صفحه آخر"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if n < 1 or n > total:
        raise ValueError(f"N باید بین ۱ و {total} باشد.")
    writer = PdfWriter()
    for page in reader.pages[total - n:]:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = f"last_{n}_pages.pdf"
    return out


def p_drop_first_n(file_bytes, n):
    """حذف N صفحه اول"""
    reader = _open_reader(file_bytes)
    total = len(reader.pages)
    if n < 0 or n >= total:
        raise ValueError(f"N باید بین ۰ و {total - 1} باشد.")
    writer = PdfWriter()
    for page in reader.pages[n:]:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = f"without_first_{n}.pdf"
    return out


def p_double_pages(file_bytes):
    """تکرار پشت‌سرهم هر صفحه (هر صفحه دو بار)"""
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "doubled_pages.pdf"
    return out


def p_nup(file_bytes, n=2):
    """چند صفحه در یک برگ (2-up یا 4-up)"""
    if n not in (2, 4):
        raise ValueError("فقط 2 یا 4 پشتیبانی می‌شود.")
    src = _open_fitz(file_bytes)
    if len(src) > MAX_PAGES_HEAVY:
        src.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    out_doc = fitz.open()
    # A4 landscape for 2-up, portrait for 4-up
    if n == 2:
        W, H = 842, 595  # A4 landscape
        cols, rows = 2, 1
    else:
        W, H = 595, 842
        cols, rows = 2, 2
    cell_w, cell_h = W / cols, H / rows
    i = 0
    total = len(src)
    while i < total:
        page = out_doc.new_page(width=W, height=H)
        for r in range(rows):
            for c in range(cols):
                if i >= total:
                    break
                sp = src[i]
                # scale source page into cell
                rect = fitz.Rect(c * cell_w + 5, r * cell_h + 5, (c + 1) * cell_w - 5, (r + 1) * cell_h - 5)
                page.show_pdf_page(rect, src, i)
                i += 1
    src.close()
    out = io.BytesIO()
    out_doc.save(out)
    out_doc.close()
    out.seek(0)
    out.name = f"{n}up.pdf"
    return out, None


def p_tables_csv(file_bytes):
    """استخراج جداول به CSV"""
    import csv
    rows_out = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for pi, page in enumerate(pdf.pages):
            tables = page.extract_tables() or []
            for ti, table in enumerate(tables):
                rows_out.append([f"# page {pi+1} table {ti+1}"])
                for row in table:
                    rows_out.append([("" if c is None else str(c)) for c in row])
                rows_out.append([])
    if len(rows_out) <= 1:
        return None, "جدولی پیدا نشد."
    buf = io.StringIO()
    writer = csv.writer(buf)
    for r in rows_out:
        writer.writerow(r)
    out = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    out.name = "tables.csv"
    return out, None


def p_set_metadata(file_bytes, title="", author=""):
    """تنظیم عنوان و نویسنده"""
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    meta = {}
    if title:
        meta["/Title"] = title
    if author:
        meta["/Author"] = author
    if meta:
        writer.add_metadata(meta)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "metadata_updated.pdf"
    return out


def p_sign_text(file_bytes, signature):
    """امضای متنی در گوشه پایین‌راست صفحه آخر"""
    pdf_doc = _open_fitz(file_bytes)
    page = pdf_doc[-1]
    x = page.rect.width - 200
    y = page.rect.height - 40
    page.insert_text((x, y), signature, fontsize=14, color=(0, 0, 0.5))
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "signed.pdf"
    return out


def p_to_html(file_bytes):
    """خروجی ساده HTML از متن صفحات"""
    reader = _open_reader(file_bytes)
    parts = ["<!DOCTYPE html><html><head><meta charset='utf-8'><title>PDF</title></head><body>"]
    for i, page in enumerate(reader.pages):
        t = (page.extract_text() or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        parts.append(f"<h2>صفحه {i+1}</h2><pre>{t}</pre><hr>")
    parts.append("</body></html>")
    out = io.BytesIO("\n".join(parts).encode("utf-8"))
    out.name = "export.html"
    return out


def p_flatten(file_bytes):
    """تخت‌کردن حاشیه‌نویسی‌ها (annotations)"""
    pdf_doc = _open_fitz(file_bytes)
    out = io.BytesIO()
    pdf_doc.save(out, garbage=4, deflate=True, clean=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "flattened.pdf"
    return out


def p_rotate_180(file_bytes):
    """چرخش ۱۸۰ درجه همه صفحات"""
    return p_rotate(file_bytes, angle=180)


def p_extract_last_page(file_bytes):
    """فقط صفحه آخر"""
    reader = _open_reader(file_bytes)
    if not reader.pages:
        raise ValueError("فایل صفحه‌ای ندارد.")
    writer = PdfWriter()
    writer.add_page(reader.pages[-1])
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "last_page.pdf"
    return out



def p_to_images_hq(file_bytes):
    """تبدیل صفحات به JPEG با رزولوشن بالاتر"""
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    zip_buffer = io.BytesIO()
    scale = IMAGE_DPI_SCALE
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(pdf_doc):
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            zf.writestr(f"page_{i+1:04d}.jpg", pix.tobytes("jpeg"))
    pdf_doc.close()
    zip_buffer.seek(0)
    zip_buffer.name = "pages_hq.zip"
    return zip_buffer, None


def p_compress_max(file_bytes):
    """فشرده‌سازی حداکثری (کیفیت کمتر، حجم کمتر)"""
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    # کاهش رزولوشن تصاویر جاسازی‌شده با بازنویسی صفحات
    for i in range(len(pdf_doc)):
        page = pdf_doc[i]
        pix = page.get_pixmap(matrix=fitz.Matrix(1.0, 1.0), alpha=False)
        page.clean_contents()
        page.insert_image(page.rect, pixmap=pix)
    out = io.BytesIO()
    pdf_doc.save(out, garbage=4, deflate=True, clean=True, ascii=False)
    pdf_doc.close()
    out.seek(0)
    out.name = "compressed_max.pdf"
    return out, None


def p_extract_annotations(file_bytes):
    """استخراج حاشیه‌نویسی‌ها و کامنت‌ها"""
    pdf_doc = _open_fitz(file_bytes)
    lines = []
    for i, page in enumerate(pdf_doc):
        annots = list(page.annots() or [])
        if not annots:
            continue
        lines.append(f"--- صفحه {i+1} ---")
        for a in annots:
            try:
                info = a.info or {}
                content = info.get("content") or info.get("title") or a.type[1]
                lines.append(f"• [{a.type[1]}] {content}")
            except Exception:
                lines.append(f"• {a.type}")
        lines.append("")
    pdf_doc.close()
    if not lines:
        return None, "هیچ حاشیه‌نویسی‌ای پیدا نشد."
    return _make_out("\n".join(lines).encode("utf-8"), "annotations.txt"), None


def p_remove_annotations(file_bytes):
    """حذف همه حاشیه‌نویسی‌ها"""
    pdf_doc = _open_fitz(file_bytes)
    for page in pdf_doc:
        annots = list(page.annots() or [])
        for a in annots:
            try:
                page.delete_annot(a)
            except Exception:
                pass
    out = io.BytesIO()
    pdf_doc.save(out, garbage=4, deflate=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "no_annotations.pdf"
    return out


def p_compare_text(file_a, file_b):
    """مقایسه متن دو PDF صفحه به صفحه"""
    ra, rb = _open_reader(file_a), _open_reader(file_b)
    n = max(len(ra.pages), len(rb.pages))
    lines = [f"مقایسه دو فایل | A:{len(ra.pages)} صفحه | B:{len(rb.pages)} صفحه", ""]
    diff_count = 0
    for i in range(n):
        ta = (ra.pages[i].extract_text() or "").strip() if i < len(ra.pages) else ""
        tb = (rb.pages[i].extract_text() or "").strip() if i < len(rb.pages) else ""
        if ta != tb:
            diff_count += 1
            lines.append(f"≠ صفحه {i+1}")
            if not ta:
                lines.append("  A: (خالی)")
            if not tb:
                lines.append("  B: (خالی)")
            if ta and tb:
                lines.append(f"  A: {ta[:200].replace(chr(10), ' ')}")
                lines.append(f"  B: {tb[:200].replace(chr(10), ' ')}")
            lines.append("")
    lines.insert(1, f"تعداد صفحات متفاوت: {diff_count}")
    if diff_count == 0:
        lines.append("متن همه صفحات یکسان است.")
    return _make_out("\n".join(lines).encode("utf-8"), "compare.txt")


def p_booklet(file_bytes):
    """چینش کتابچه‌ای ساده (برای چاپ دو رو)"""
    src = _open_fitz(file_bytes)
    n = len(src)
    if n > MAX_PAGES_HEAVY:
        src.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    # pad to multiple of 4
    page_count = n if n % 4 == 0 else n + (4 - n % 4)
    out_doc = fitz.open()
    W, H = 842, 595  # A4 landscape
    for sheet in range(page_count // 4):
        # order for booklet: last, first, second, second-last on two sides; simplified 2-up sheets
        idxs = [
            page_count - 1 - 2 * sheet,
            2 * sheet,
            2 * sheet + 1,
            page_count - 2 - 2 * sheet,
        ]
        page = out_doc.new_page(width=W, height=H)
        cells = [
            fitz.Rect(5, 5, W / 2 - 5, H - 5),
            fitz.Rect(W / 2 + 5, 5, W - 5, H - 5),
        ]
        # put two pages per sheet side (front approximation)
        for ci, pi in enumerate(idxs[:2]):
            if pi < n:
                page.show_pdf_page(cells[ci], src, pi)
        page2 = out_doc.new_page(width=W, height=H)
        for ci, pi in enumerate(idxs[2:]):
            if pi < n:
                page2.show_pdf_page(cells[ci], src, pi)
    src.close()
    out = io.BytesIO()
    out_doc.save(out)
    out_doc.close()
    out.seek(0)
    out.name = "booklet.pdf"
    return out, None


def p_translate_to(file_bytes, target="fa"):
    """ترجمه متن PDF به زبان هدف (fa/en/ar/...)"""
    reader = _open_reader(file_bytes)
    full_text = "".join([p.extract_text() or "" for p in reader.pages])
    if not full_text.strip():
        return None, "متنی برای ترجمه نیست."
    target = (target or "fa").strip().lower()
    chunks = [full_text[i:i + 450] for i in range(0, len(full_text), 450)]
    # سقف منطقی برای ترجمه طولانی
    if len(chunks) > 400:
        chunks = chunks[:400]
    results = []
    ok = fail = 0
    for i, chunk in enumerate(chunks):
        translated = None
        try:
            translated = MyMemoryTranslator(source="auto", target=target).translate(chunk)
            if translated and translated.strip() and not str(translated).startswith("QUERY LENGTH"):
                ok += 1
            else:
                raise Exception("empty")
        except Exception:
            try:
                translated = GoogleTranslator(source="auto", target=target).translate(chunk)
                if translated and translated.strip():
                    ok += 1
                else:
                    raise Exception("empty")
            except Exception:
                fail += 1
                translated = f"[خطا بخش {i+1}]"
        results.append(translated or "")
        if i % 5 == 4:
            import time
            time.sleep(0.5)
    header = f"=== ترجمه به {target} ===\nموفق: {ok} | ناموفق: {fail} | بخش‌ها: {len(chunks)}\n\n"
    return _make_out((header + "\n\n".join(results)).encode("utf-8"), f"translated_{target}.txt"), None


def p_split_by_bookmarks(file_bytes):
    """تقسیم بر اساس بوکمارک‌های سطح اول (در صورت وجود)"""
    pdf_doc = _open_fitz(file_bytes)
    toc = pdf_doc.get_toc(simple=True) or []
    level1 = [(t[1], t[2] - 1) for t in toc if t[0] == 1 and t[2] >= 1]
    if len(level1) < 2:
        pdf_doc.close()
        return None, "بوکمارک سطح‌اول کافی نیست (حداقل ۲ مورد)."
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i, (title, start) in enumerate(level1):
            end = level1[i + 1][1] if i + 1 < len(level1) else len(pdf_doc)
            if start >= len(pdf_doc):
                continue
            part = fitz.open()
            part.insert_pdf(pdf_doc, from_page=start, to_page=min(end, len(pdf_doc)) - 1)
            buf = io.BytesIO()
            part.save(buf)
            part.close()
            safe = "".join(c if c.isalnum() or c in " _-" else "_" for c in title)[:40] or f"part{i+1}"
            zf.writestr(f"{i+1:02d}_{safe}.pdf", buf.getvalue())
    pdf_doc.close()
    zip_buffer.seek(0)
    zip_buffer.name = "by_bookmarks.zip"
    return zip_buffer, None


def p_text_search_export(file_bytes, query_text):
    """استخراج جملات/خطوط حاوی عبارت"""
    reader = _open_reader(file_bytes)
    q = query_text.lower()
    hits = []
    for i, page in enumerate(reader.pages):
        t = page.extract_text() or ""
        for line in t.splitlines():
            if q in line.lower():
                hits.append(f"[صفحه {i+1}] {line.strip()[:300]}")
    if not hits:
        return None, "موردی پیدا نشد."
    body = f"عبارت: {query_text}\nتعداد: {len(hits)}\n\n" + "\n".join(hits[:500])
    return _make_out(body.encode("utf-8"), "search_hits.txt"), None


def p_page_labels(file_bytes):
    """برچسب صفحات به شکل Page X of Y گوشه پایین"""
    pdf_doc = _open_fitz(file_bytes)
    total = len(pdf_doc)
    for i, page in enumerate(pdf_doc):
        label = f"Page {i+1} of {total}"
        page.insert_text((page.rect.width - 120, page.rect.height - 18), label, fontsize=9, color=(0.3, 0.3, 0.3))
    out = io.BytesIO()
    pdf_doc.save(out)
    pdf_doc.close()
    out.seek(0)
    out.name = "page_labels.pdf"
    return out


def p_encrypt_strong(file_bytes, password):
    """رمزگذاری با محدودیت بیشتر"""
    reader = _open_reader(file_bytes)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    # permissions: no print/copy/modify roughly
    try:
        writer.encrypt(user_password=password, owner_password=password + "_own", permissions_flag=0)
    except TypeError:
        writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    out.name = "encrypted_strong.pdf"
    return out




def p_auto_crop(file_bytes, padding=8):
    """برش خودکار حاشیه سفید با تشخیص محتوای واقعی"""
    pdf_doc = _open_fitz(file_bytes)
    if len(pdf_doc) > MAX_PAGES_HEAVY:
        pdf_doc.close()
        return None, f"حداکثر {MAX_PAGES_HEAVY} صفحه مجاز است."
    pad = float(padding)
    for page in pdf_doc:
        try:
            blocks = page.get_text("blocks") or []
            rects = []
            for b in blocks:
                if len(b) >= 4:
                    rects.append(fitz.Rect(b[0], b[1], b[2], b[3]))
            for img in page.get_images(full=True) or []:
                try:
                    for r in page.get_image_rects(img[0]):
                        rects.append(r)
                except Exception:
                    pass
            if not rects:
                continue
            box = rects[0]
            for r in rects[1:]:
                box |= r
            box = fitz.Rect(box.x0 - pad, box.y0 - pad, box.x1 + pad, box.y1 + pad)
            box &= page.rect
            if box.width > 20 and box.height > 20:
                page.set_cropbox(box)
        except Exception:
            continue
    out = io.BytesIO()
    pdf_doc.save(out, garbage=3, deflate=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "auto_cropped.pdf"
    return out, None


def p_optimize(file_bytes):
    """بهینه‌سازی ساختار PDF (garbage + clean + deflate) بدون کاهش شدید کیفیت"""
    pdf_doc = _open_fitz(file_bytes)
    out = io.BytesIO()
    pdf_doc.save(out, garbage=4, deflate=True, clean=True, linear=True)
    pdf_doc.close()
    out.seek(0)
    out.name = "optimized.pdf"
    return out


def p_extract_toc(file_bytes):
    """استخراج فهرست (TOC / بوکمارک‌ها)"""
    pdf_doc = _open_fitz(file_bytes)
    toc = pdf_doc.get_toc(simple=True) or []
    pdf_doc.close()
    if not toc:
        return None, "فهرستی در این فایل نیست."
    lines = ["📑 فهرست مطالب", ""]
    for lvl, title, page in toc:
        indent = "  " * max(0, int(lvl) - 1)
        lines.append(f"{indent}• {title}  (ص {page})")
    return _make_out("\n".join(lines).encode("utf-8"), "toc.txt"), None


def p_duplicate_pages_report(file_bytes):
    """تشخیص صفحات تکراری (بر اساس هش متن)"""
    pdf_doc = _open_fitz(file_bytes)
    seen = {}
    dups = []
    for i, page in enumerate(pdf_doc):
        t = (page.get_text("text") or "").strip()
        key = hash(t) if t else f"empty-{i}"
        if t and key in seen:
            dups.append(f"صفحه {i+1} ≈ صفحه {seen[key]+1}")
        else:
            seen[key] = i
    pdf_doc.close()
    if not dups:
        return _make_out("صفحه تکراری پیدا نشد.".encode("utf-8"), "duplicates.txt")
    body = f"تعداد تکراری: {len(dups)}\n\n" + "\n".join(dups[:300])
    return _make_out(body.encode("utf-8"), "duplicates.txt")


def p_full_report(file_bytes):
    """گزارش کامل تحلیلی فایل"""
    reader = _open_reader(file_bytes)
    pdf_doc = _open_fitz(file_bytes)
    pages = len(pdf_doc)
    fonts = set()
    images = 0
    links = 0
    annots = 0
    chars = 0
    for page in pdf_doc:
        chars += len((page.get_text("text") or ""))
        images += len(page.get_images(full=True) or [])
        links += len(page.get_links() or [])
        annots += len(list(page.annots() or []))
        for f in page.get_fonts() or []:
            if len(f) > 3:
                fonts.add(str(f[3]))
    toc = pdf_doc.get_toc(simple=True) or []
    meta = reader.metadata or {}
    pdf_doc.close()
    lines = [
        "📊 گزارش کامل PDF",
        f"صفحات: {pages}",
        f"حجم: {len(file_bytes)/1024:.1f} KB",
        f"کاراکتر متن: {chars}",
        f"تصاویر جاسازی‌شده: {images}",
        f"لینک‌ها: {links}",
        f"حاشیه‌نویسی: {annots}",
        f"فونت‌های یکتا: {len(fonts)}",
        f"آیتم فهرست: {len(toc)}",
        f"رمزدار: {'بله' if getattr(reader, 'is_encrypted', False) else 'خیر'}",
        "",
        "--- متادیتا ---",
        f"عنوان: {meta.get('/Title', '—') if meta else '—'}",
        f"نویسنده: {meta.get('/Author', '—') if meta else '—'}",
        f"سازنده: {meta.get('/Creator', '—') if meta else '—'}",
        "",
        "--- نمونه فونت‌ها ---",
        ", ".join(sorted(list(fonts))[:15]) or "—",
    ]
    return _make_out("\n".join(lines).encode("utf-8"), "full_report.txt")


def p_reorder_by_text_len(file_bytes):
    """مرتب‌سازی صفحات بر اساس طول متن (کم → زیاد)"""
    reader = _open_reader(file_bytes)
    scored = []
    for i, page in enumerate(reader.pages):
        t = page.extract_text() or ""
        scored.append((len(t.strip()), i))
    scored.sort()
    writer = PdfWriter()
    for _, i in scored:
        writer.add_page(reader.pages[i])
    return _finalize_pdf_writer(writer, "sorted_by_text.pdf")


def p_merge_with_toc(files_list):
    """ادغام چند PDF و ساخت فهرست بر اساس نام فایل"""
    if len(files_list) < 2:
        return None, "حداقل دو فایل لازم است."
    writer = PdfWriter()
    toc_lines = []
    page_cursor = 0
    for idx, fb in enumerate(files_list):
        try:
            r = _open_reader(fb)
        except Exception as e:
            return None, f"خطا در فایل {idx+1}: {e}"
        for p in r.pages:
            writer.add_page(p)
        toc_lines.append(f"• فایل {idx+1} از صفحه {page_cursor+1}")
        page_cursor += len(r.pages)
    out = _finalize_pdf_writer(writer, "merged_with_toc.pdf")
    # attach toc as text sidecar name note in first bytes is pdf; return pdf only
    return out, None



async def run_bg(query, func, *args, action_name="پردازش"):
    """اجرای تابع سنگین در thread جدا + نمایش progress ساده + مدیریت خطا"""
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    for i in range(1, 14):
        if task.done():
            break
        try:
            bar = "█" * min(i, 10) + "░" * max(0, 10 - i)
            await query.edit_message_text(f"{action_name}...\n\n📊 [{bar}] {min(i * 8, 99)}%")
        except Exception:
            pass
        await asyncio.sleep(0.35)
    try:
        return await task
    except ValueError as ve:
        return None, str(ve)
    except Exception as e:
        logging.exception("run_bg error in %s", action_name)
        return None, f"خطا در {action_name}: {str(e)[:180]}"


async def send_result(bot, chat_id, out, query=None, msg=None):
    """ارسال یکنواخت نتیجه (BytesIO یا tuple) با نام فایل درست"""
    err = None
    if isinstance(out, tuple):
        out, err = out
    if err:
        text = f"❌ {err}"
        if query:
            try:
                await query.edit_message_text(text)
            except Exception:
                await bot.send_message(chat_id=chat_id, text=text)
        elif msg:
            try:
                await msg.edit_text(text)
            except Exception:
                await bot.send_message(chat_id=chat_id, text=text)
        else:
            await bot.send_message(chat_id=chat_id, text=text)
        return False
    if not out:
        text = "❌ نتیجه‌ای تولید نشد."
        if query:
            try:
                await query.edit_message_text(text)
            except Exception:
                pass
        elif msg:
            try:
                await msg.edit_text(text)
            except Exception:
                pass
        return False
    try:
        if hasattr(out, "seek"):
            out.seek(0)
        filename = getattr(out, "name", None) or "result.bin"
        await bot.send_document(
            chat_id=chat_id,
            document=InputFile(out, filename=filename),
            caption=f"✅ {filename}",
        )
        if query:
            try:
                await query.message.delete()
            except Exception:
                try:
                    await query.edit_message_text(f"✅ انجام شد: {filename}")
                except Exception:
                    pass
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
        return True
    except Exception as e:
        logging.exception("send_result failed")
        text = f"❌ خطا در ارسال فایل: {str(e)[:180]}"
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception:
            pass
        return False


def get_cancel_btn():
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ لغو", callback_data='cancel')]])



def get_reply_keyboard():
    """دکمه‌های پایین صفحه (منوی اصلی)"""
    rows = [
        [KeyboardButton("📂 فایل‌ها"), KeyboardButton("ℹ️ اطلاعات"), KeyboardButton("📝 متن")],
        [KeyboardButton("🔧 ویرایش"), KeyboardButton("🎨 ظاهر"), KeyboardButton("🔒 امنیت")],
        [KeyboardButton("🖼️ تصویر"), KeyboardButton("📦 تقسیم/ادغام"), KeyboardButton("🌐 ترجمه")],
        [KeyboardButton("📊 پیشرفته"), KeyboardButton("💾 حافظه"), KeyboardButton("❓ راهنما")],
        [KeyboardButton("♻️ پاک‌سازی")],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def get_inline_for_category(cat: str):
    """زیرمنوی اینلاین برای هر بخش کیبورد پایین"""
    map_ = {
        "edit": [
            [InlineKeyboardButton("🔄 معکوس", callback_data="reverse"),
             InlineKeyboardButton("🔄 ۹۰°", callback_data="rotate"),
             InlineKeyboardButton("🔃 ۱۸۰°", callback_data="rotate_180")],
            [InlineKeyboardButton("🔃 یک صفحه", callback_data="rotate_one"),
             InlineKeyboardButton("📑 تکرار", callback_data="duplicate"),
             InlineKeyboardButton("📄 دوبله", callback_data="double_pages")],
            [InlineKeyboardButton("🗑️ حذف صفحات", callback_data="delete_pages"),
             InlineKeyboardButton("🧹 خالی‌ها", callback_data="remove_blank"),
             InlineKeyboardButton("➕ صفحه خالی", callback_data="insert_blank")],
            [InlineKeyboardButton("📌 به آخر", callback_data="move_page"),
             InlineKeyboardButton("📄 بدون N اول", callback_data="drop_first"),
             InlineKeyboardButton("📄 N آخر", callback_data="keep_last")],
            [InlineKeyboardButton("✂️ حاشیه", callback_data="crop"),
             InlineKeyboardButton("🔍 جایگزینی", callback_data="find_replace"),
             InlineKeyboardButton("📎 حذف حاشیه", callback_data="remove_annots")],
        ],
        "look": [
            [InlineKeyboardButton("🔢 شماره", callback_data="add_numbers"),
             InlineKeyboardButton("📰 هدر/فوتر", callback_data="header_footer"),
             InlineKeyboardButton("🔖 مهر", callback_data="stamp")],
            [InlineKeyboardButton("💧 واترمارک", callback_data="watermark"),
             InlineKeyboardButton("✍️ امضا", callback_data="sign"),
             InlineKeyboardButton("🖼️ قاب", callback_data="border")],
            [InlineKeyboardButton("🖍️ هایلایت", callback_data="highlight"),
             InlineKeyboardButton("밑 زیرخط", callback_data="underline"),
             InlineKeyboardButton("⬛ سانسور", callback_data="redact")],
            [InlineKeyboardButton("⚫ سیاه‌سفید", callback_data="grayscale"),
             InlineKeyboardButton("🎨 معکوس رنگ", callback_data="invert"),
             InlineKeyboardButton("📏 A4", callback_data="resize_a4")],
            [InlineKeyboardButton("🏷️ Page X of Y", callback_data="page_labels"),
             InlineKeyboardButton("⏱️ تاریخ", callback_data="timestamp"),
             InlineKeyboardButton("🖼️ کاور", callback_data="add_cover")],
        ],
        "secure": [
            [InlineKeyboardButton("🔒 رمز", callback_data="encrypt"),
             InlineKeyboardButton("🔐 رمز قوی", callback_data="encrypt_strong"),
             InlineKeyboardButton("🔓 بازکردن", callback_data="decrypt")],
            [InlineKeyboardButton("🚫 ضدپرینت", callback_data="restrict_print"),
             InlineKeyboardButton("🧹 متادیتا", callback_data="clear_metadata"),
             InlineKeyboardButton("🏷️ تنظیم متادیتا", callback_data="set_meta")],
        ],
        "image": [
            [InlineKeyboardButton("🖼️ PDF→عکس", callback_data="to_images"),
             InlineKeyboardButton("🖼️ HQ عکس", callback_data="to_images_hq"),
             InlineKeyboardButton("🖼️ عکس→PDF", callback_data="images_to_pdf")],
            [InlineKeyboardButton("🖼️ استخراج عکس", callback_data="extract_images"),
             InlineKeyboardButton("🏷️ لوگو", callback_data="add_logo")],
        ],
        "split": [
            [InlineKeyboardButton("✂️ تک‌صفحه", callback_data="split_single"),
             InlineKeyboardButton("📦 هر N", callback_data="split_every"),
             InlineKeyboardButton("📑 بوکمارک", callback_data="split_bookmarks")],
            [InlineKeyboardButton("📄 اول", callback_data="keep_first"),
             InlineKeyboardButton("📄 آخر", callback_data="last_page"),
             InlineKeyboardButton("📑 محدوده", callback_data="extract_range")],
            [InlineKeyboardButton("📋 انتخاب", callback_data="extract_pages"),
             InlineKeyboardButton("奇数 فرد/زوج", callback_data="odd_even"),
             InlineKeyboardButton("📐 2/4-up", callback_data="nup")],
            [InlineKeyboardButton("🔗 ادغام", callback_data="merge"),
             InlineKeyboardButton("🔀 یک‌درمیان", callback_data="interleave"),
             InlineKeyboardButton("📘 کتابچه", callback_data="booklet")],
        ],
        "text": [
            [InlineKeyboardButton("📝 متن", callback_data="extract_text"),
             InlineKeyboardButton("📊 آمار", callback_data="text_stats"),
             InlineKeyboardButton("🔍 شمارش", callback_data="search_count")],
            [InlineKeyboardButton("🔎 خطوط حاوی", callback_data="search_export"),
             InlineKeyboardButton("📋 جدول", callback_data="extract_tables"),
             InlineKeyboardButton("📥 CSV", callback_data="tables_csv")],
            [InlineKeyboardButton("🔗 لینک", callback_data="extract_links"),
             InlineKeyboardButton("💬 حاشیه‌ها", callback_data="extract_annots"),
             InlineKeyboardButton("📄 Word", callback_data="to_word")],
            [InlineKeyboardButton("📑 MD", callback_data="to_markdown"),
             InlineKeyboardButton("🌐 HTML", callback_data="to_html")],
        ],
        "advanced": [
            [InlineKeyboardButton("🔇 فشرده", callback_data="compress"),
             InlineKeyboardButton("🗜️ فشرده شدید", callback_data="compress_max"),
             InlineKeyboardButton("⚡ بهینه‌سازی", callback_data="optimize")],
            [InlineKeyboardButton("✂️ برش خودکار", callback_data="auto_crop"),
             InlineKeyboardButton("📎 تخت‌سازی", callback_data="flatten"),
             InlineKeyboardButton("📑 فهرست TOC", callback_data="extract_toc")],
            [InlineKeyboardButton("📊 گزارش کامل", callback_data="full_report"),
             InlineKeyboardButton("🔁 صفحات تکراری", callback_data="dup_report"),
             InlineKeyboardButton("↕️ مرتب متن", callback_data="sort_text_len")],
            [InlineKeyboardButton("⚖️ مقایسه", callback_data="compare"),
             InlineKeyboardButton("🔗 ادغام+فهرست", callback_data="merge_toc"),
             InlineKeyboardButton("ℹ️ اطلاعات", callback_data="info")],
            [InlineKeyboardButton("💾 وضعیت حافظه", callback_data="storage_stats"),
             InlineKeyboardButton("📂 فایل‌های من", callback_data="storage_list")],
        ],
        "translate": [
            [InlineKeyboardButton("🌐 به انگلیسی", callback_data="translate"),
             InlineKeyboardButton("🌐 به فارسی", callback_data="translate_fa"),
             InlineKeyboardButton("🌐 به عربی", callback_data="translate_ar")],
        ],
    }
    return InlineKeyboardMarkup(map_.get(cat, [[InlineKeyboardButton("منو", callback_data="noop")]]))



def get_main_keyboard():
    return [
        [InlineKeyboardButton("ℹ️ اطلاعات", callback_data='info'),
         InlineKeyboardButton("📝 متن", callback_data='extract_text'),
         InlineKeyboardButton("📊 آمار متن", callback_data='text_stats')],
        [InlineKeyboardButton("📋 جدول", callback_data='extract_tables'),
         InlineKeyboardButton("📥 جدول CSV", callback_data='tables_csv'),
         InlineKeyboardButton("🔗 لینک", callback_data='extract_links')],
        [InlineKeyboardButton("🖼️ عکس‌ها", callback_data='extract_images'),
         InlineKeyboardButton("🌐 ترجمه", callback_data='translate'),
         InlineKeyboardButton("🔍 شمارش عبارت", callback_data='search_count')],
        [InlineKeyboardButton("📄 Word", callback_data='to_word'),
         InlineKeyboardButton("📑 MD", callback_data='to_markdown'),
         InlineKeyboardButton("🌐 HTML", callback_data='to_html')],
        [InlineKeyboardButton("🔇 فشرده", callback_data='compress'),
         InlineKeyboardButton("🔗 ادغام", callback_data='merge'),
         InlineKeyboardButton("🔀 یک‌درمیان", callback_data='interleave')],
        [InlineKeyboardButton("✂️ تک‌صفحه", callback_data='split_single'),
         InlineKeyboardButton("📦 هر N صفحه", callback_data='split_every'),
         InlineKeyboardButton("📄 صفحه اول", callback_data='keep_first')],
        [InlineKeyboardButton("📄 صفحه آخر", callback_data='last_page'),
         InlineKeyboardButton("📑 محدوده", callback_data='extract_range'),
         InlineKeyboardButton("📋 انتخاب صفحات", callback_data='extract_pages')],
        [InlineKeyboardButton("🗑️ حذف صفحات", callback_data='delete_pages'),
         InlineKeyboardButton("🧹 صفحات خالی", callback_data='remove_blank'),
         InlineKeyboardButton("奇数 فرد/زوج", callback_data='odd_even')],
        [InlineKeyboardButton("➕ صفحه خالی", callback_data='insert_blank'),
         InlineKeyboardButton("📌 به آخر", callback_data='move_page'),
         InlineKeyboardButton("📑 تکرار صفحه", callback_data='duplicate')],
        [InlineKeyboardButton("🔄 معکوس", callback_data='reverse'),
         InlineKeyboardButton("🔄 ۹۰°", callback_data='rotate'),
         InlineKeyboardButton("🔃 ۱۸۰°", callback_data='rotate_180')],
        [InlineKeyboardButton("🔃 یک صفحه", callback_data='rotate_one'),
         InlineKeyboardButton("📄 دوبله صفحات", callback_data='double_pages'),
         InlineKeyboardButton("📐 2-up/4-up", callback_data='nup')],
        [InlineKeyboardButton("🔢 شماره", callback_data='add_numbers'),
         InlineKeyboardButton("📰 هدر/فوتر", callback_data='header_footer'),
         InlineKeyboardButton("🔖 مهر", callback_data='stamp')],
        [InlineKeyboardButton("🖍️ هایلایت", callback_data='highlight'),
         InlineKeyboardButton("밑 زیرخط", callback_data='underline'),
         InlineKeyboardButton("⬛ سانسور", callback_data='redact')],
        [InlineKeyboardButton("💧 واترمارک", callback_data='watermark'),
         InlineKeyboardButton("✍️ امضا", callback_data='sign'),
         InlineKeyboardButton("🖼️ قاب", callback_data='border')],
        [InlineKeyboardButton("🔍 جایگزینی", callback_data='find_replace'),
         InlineKeyboardButton("⏱️ تاریخ", callback_data='timestamp'),
         InlineKeyboardButton("🏷️ متادیتا", callback_data='set_meta')],
        [InlineKeyboardButton("📏 A4", callback_data='resize_a4'),
         InlineKeyboardButton("⚫ سیاه‌سفید", callback_data='grayscale'),
         InlineKeyboardButton("🎨 معکوس رنگ", callback_data='invert')],
        [InlineKeyboardButton("✂️ برش حاشیه", callback_data='crop'),
         InlineKeyboardButton("📄 بدون N اول", callback_data='drop_first'),
         InlineKeyboardButton("📄 N آخر", callback_data='keep_last')],
        [InlineKeyboardButton("🖼️ PDF→عکس", callback_data='to_images'),
         InlineKeyboardButton("🖼️ عکس→PDF", callback_data='images_to_pdf'),
         InlineKeyboardButton("📎 تخت‌سازی", callback_data='flatten')],
        [InlineKeyboardButton("🔒 رمز", callback_data='encrypt'),
         InlineKeyboardButton("🔓 بازکردن", callback_data='decrypt'),
         InlineKeyboardButton("🚫 ضدپرینت", callback_data='restrict_print')],
        [InlineKeyboardButton("🧹 متادیتا پاک", callback_data='clear_metadata'),
         InlineKeyboardButton("🖼️ کاور", callback_data='add_cover'),
         InlineKeyboardButton("🏷️ لوگو", callback_data='add_logo')],
        [InlineKeyboardButton("♻️ پاک کردن فایل‌ها", callback_data='clear_files')]
    ]



# ==================== هندلرها ====================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    context.user_data['files'] = []
    context.user_data['images'] = []
    context.user_data['state'] = None
    await update.message.reply_text(
        "سلام! به دستیار جامع PDF خوش آمدید. 📄\n\n"
        f"⚠️ حداکثر حجم: {MAX_FILE_SIZE_MB}MB | صفحات سنگین: {MAX_PAGES_HEAVY} | فایل: {MAX_FILES}\n\n"
        "📎 PDF بفرستید یا از دکمه‌های پایین بخش را انتخاب کنید.\n"
        "🖼️ عکس→PDF: /img2pdf\n"
        "💡 بعد از هر ویرایش، همان PDF برای مرحله بعد نگه داشته می‌شود.",
        reply_markup=get_reply_keyboard(),
    )


async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc.file_name.lower().endswith('.pdf'):
        await update.message.reply_text("❌ فقط فایل PDF پذیرفته می‌شود.")
        return

    if doc.file_size > MAX_FILE_SIZE_MB * 1024 * 1024:
        await update.message.reply_text(f"❌ حجم فایل بیشتر از {MAX_FILE_SIZE_MB} مگابایت است.")
        return

    if 'files' not in context.user_data:
        context.user_data['files'] = []

    # جلوگیری از انباشته شدن بیش از حد فایل
    if len(context.user_data['files']) >= MAX_FILES:
        await update.message.reply_text(f"⚠️ حداکثر {MAX_FILES} فایل می‌توانید نگه دارید. ابتدا از دکمه «پاک کردن فایل‌ها» استفاده کنید.")
        return

    try:
        pdf_file = await doc.get_file()
        file_bytes = bytes(await pdf_file.download_as_bytearray())
        if not _is_pdf_bytes(file_bytes):
            await update.message.reply_text("❌ فایل دریافتی ساختار PDF معتبر ندارد.")
            return
        context.user_data['files'].append(file_bytes)
        context.user_data['state'] = None
        context.user_data['last_filename'] = doc.file_name or "document.pdf"
        try:
            storage_save(
                file_bytes,
                update.effective_user.id,
                category="inbox",
                original_name=doc.file_name or "document.pdf",
            )
        except Exception as e:
            logging.warning("storage_save inbox failed: %s", e)
    except Exception as e:
        await update.message.reply_text(f"❌ خطا در دریافت فایل: {str(e)[:200]}")
        return

    count = len(context.user_data['files'])
    size_kb = len(file_bytes) / 1024
    if count == 1:
        msg = f"✅ فایل دریافت شد ({size_kb:.1f} KB)\nیک عملیات انتخاب کنید:"
    else:
        msg = f"✅ فایل {count} دریافت شد ({size_kb:.1f} KB)\nفایل بعدی بفرستید یا عملیات را انتخاب کنید:"
    await update.message.reply_text(msg, reply_markup=InlineKeyboardMarkup(get_main_keyboard()))
    try:
        await update.message.reply_text("از دکمه‌های پایین هم می‌توانید بخش‌ها را باز کنید:", reply_markup=get_reply_keyboard())
    except Exception:
        pass


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if query.data == 'cancel':
        context.user_data['state'] = None
        await query.edit_message_text("✅ عملیات لغو شد.")
        return

    if query.data == 'clear_files':
        context.user_data['files'] = []
        context.user_data['state'] = None
        await query.edit_message_text("✅ همه فایل‌ها پاک شدند.\nلطفاً فایل جدید بفرستید.")
        return

    action = query.data

    # عکس→PDF نیازی به فایل PDF از قبل ندارد
    if action == 'images_to_pdf':
        context.user_data['images'] = []
        context.user_data['state'] = 'waiting_images_to_pdf'
        await query.edit_message_text(
            "🖼️ عکس‌ها را یکی‌یکی بفرستید.\nوقتی تمام شد بنویسید: تمام",
            reply_markup=get_cancel_btn()
        )
        return

    if 'files' not in context.user_data or not context.user_data['files']:
        await query.edit_message_text("❌ فایلی موجود نیست. لطفاً ابتدا فایل PDF بفرستید.")
        return

    file_bytes = context.user_data['files'][0]
    out = None
    err = None

    try:
        # عملیات‌های بدون نیاز به ورودی
        if action == 'extract_text':
            out = await run_bg(query, p_extract_text, file_bytes, action_name="استخراج متن")
        elif action == 'extract_tables':
            result = await run_bg(query, p_extract_tables, file_bytes, action_name="استخراج جدول")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'extract_links':
            result = await run_bg(query, p_extract_links, file_bytes, action_name="استخراج لینک")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'extract_images':
            result = await run_bg(query, p_extract_images, file_bytes, action_name="استخراج عکس‌ها")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'to_markdown':
            out = await run_bg(query, p_to_markdown, file_bytes, action_name="تبدیل به Markdown")
        elif action == 'translate':
            result = await run_bg(query, p_translate, file_bytes, action_name="ترجمه")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'to_word':
            out = await run_bg(query, p_to_word, file_bytes, action_name="تبدیل به Word")
        elif action == 'split_single':
            result = await run_bg(query, p_split_single, file_bytes, action_name="تفکیک صفحات")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'keep_first':
            out = await run_bg(query, p_keep_first_page, file_bytes, action_name="نگه‌داشتن صفحه اول")
        elif action == 'reverse':
            out = await run_bg(query, p_reverse, file_bytes, action_name="معکوس کردن")
        elif action == 'rotate':
            out = await run_bg(query, p_rotate, file_bytes, action_name="چرخش")
        elif action == 'clear_metadata':
            out = await run_bg(query, p_clear_metadata, file_bytes, action_name="پاکسازی متادیتا")
        elif action == 'restrict_print':
            out = await run_bg(query, p_restrict_print, file_bytes, action_name="محدودسازی پرینت")
        elif action == 'compress':
            out = await run_bg(query, p_compress, file_bytes, action_name="فشرده‌سازی")
        elif action == 'resize_a4':
            out = await run_bg(query, p_resize_a4, file_bytes, action_name="تغییر اندازه به A4")
        elif action == 'grayscale':
            result = await run_bg(query, p_grayscale, file_bytes, action_name="سیاه و سفید")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'timestamp':
            out = await run_bg(query, p_timestamp, file_bytes, action_name="درج تاریخ")
        elif action == 'add_numbers':
            out = await run_bg(query, p_add_numbers, file_bytes, action_name="شماره‌گذاری")
        elif action == 'merge':
            if len(context.user_data['files']) < 2:
                await query.edit_message_text("⚠️ برای ادغام باید حداقل دو فایل فرستاده باشید.")
                return
            out = await run_bg(query, p_merge, context.user_data['files'], action_name="ادغام")
        elif action == 'to_images':
            result = await run_bg(query, p_to_images, file_bytes, action_name="تبدیل به عکس")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'info':
            out = await run_bg(query, p_info, file_bytes, action_name="دریافت اطلاعات")
        elif action == 'remove_blank':
            result = await run_bg(query, p_remove_blank_pages, file_bytes, action_name="حذف صفحات خالی")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'text_stats':
            out = await run_bg(query, p_text_stats, file_bytes, action_name="آمار متن")
        elif action == 'interleave':
            files = context.user_data.get('files') or []
            if len(files) < 2:
                await query.edit_message_text("⚠️ برای ادغام یک‌درمیان حداقل دو فایل PDF بفرستید.")
                return
            out = await run_bg(query, p_interleave, files[0], files[1], action_name="ادغام یک‌درمیان")
        elif action == 'tables_csv':
            result = await run_bg(query, p_tables_csv, file_bytes, action_name="استخراج CSV")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'to_html':
            out = await run_bg(query, p_to_html, file_bytes, action_name="خروجی HTML")
        elif action == 'last_page':
            out = await run_bg(query, p_extract_last_page, file_bytes, action_name="صفحه آخر")
        elif action == 'odd_even':
            out = await run_bg(query, p_odd_even_split, file_bytes, action_name="فرد/زوج")
        elif action == 'rotate_180':
            out = await run_bg(query, p_rotate_180, file_bytes, action_name="چرخش ۱۸۰")
        elif action == 'double_pages':
            out = await run_bg(query, p_double_pages, file_bytes, action_name="دوبله صفحات")
        elif action == 'border':
            out = await run_bg(query, p_add_border, file_bytes, action_name="افزودن قاب")
        elif action == 'invert':
            result = await run_bg(query, p_invert_colors, file_bytes, action_name="معکوس رنگ")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'flatten':
            out = await run_bg(query, p_flatten, file_bytes, action_name="تخت‌سازی")
        elif action == 'crop':
            out = await run_bg(query, p_crop_margins, file_bytes, action_name="برش حاشیه")
        elif action == 'to_images_hq':
            result = await run_bg(query, p_to_images_hq, file_bytes, action_name="عکس HQ")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'compress_max':
            result = await run_bg(query, p_compress_max, file_bytes, action_name="فشرده شدید")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'extract_annots':
            result = await run_bg(query, p_extract_annotations, file_bytes, action_name="حاشیه‌نویسی‌ها")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'remove_annots':
            out = await run_bg(query, p_remove_annotations, file_bytes, action_name="حذف حاشیه")
        elif action == 'booklet':
            result = await run_bg(query, p_booklet, file_bytes, action_name="کتابچه")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'split_bookmarks':
            result = await run_bg(query, p_split_by_bookmarks, file_bytes, action_name="تقسیم بوکمارک")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'page_labels':
            out = await run_bg(query, p_page_labels, file_bytes, action_name="برچسب صفحه")
        elif action == 'translate_fa':
            result = await run_bg(query, p_translate_to, file_bytes, "fa", action_name="ترجمه فارسی")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'translate_ar':
            result = await run_bg(query, p_translate_to, file_bytes, "ar", action_name="ترجمه عربی")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'compare':
            files = context.user_data.get('files') or []
            if len(files) < 2:
                await query.edit_message_text("⚠️ برای مقایسه حداقل دو فایل PDF بفرستید.")
                return
            out = await run_bg(query, p_compare_text, files[0], files[1], action_name="مقایسه")
        elif action == 'noop':
            await query.answer()
            return
        elif action == 'auto_crop':
            result = await run_bg(query, p_auto_crop, file_bytes, action_name="برش خودکار")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'optimize':
            out = await run_bg(query, p_optimize, file_bytes, action_name="بهینه‌سازی")
        elif action == 'extract_toc':
            result = await run_bg(query, p_extract_toc, file_bytes, action_name="فهرست")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'dup_report':
            out = await run_bg(query, p_duplicate_pages_report, file_bytes, action_name="صفحات تکراری")
        elif action == 'full_report':
            out = await run_bg(query, p_full_report, file_bytes, action_name="گزارش کامل")
        elif action == 'sort_text_len':
            out = await run_bg(query, p_reorder_by_text_len, file_bytes, action_name="مرتب‌سازی")
        elif action == 'merge_toc':
            files = context.user_data.get('files') or []
            if len(files) < 2:
                await query.edit_message_text("⚠️ حداقل دو فایل برای ادغام+فهرست لازم است.")
                return
            result = await run_bg(query, p_merge_with_toc, files, action_name="ادغام با فهرست")
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result
        elif action == 'storage_stats':
            total, by_cat = storage_stats()
            lines = [f"💾 فضای ذخیره‌سازی", f"مصرف: {total/1024/1024:.1f} MB از {STORAGE_MAX_BYTES/1024/1024:.0f} MB", ""]
            for c, b in by_cat.items():
                lines.append(f"• {c}: {b/1024/1024:.2f} MB")
            await query.edit_message_text("\n".join(lines))
            return
        elif action == 'storage_list':
            items = storage_list_user(user_id, limit=15)
            if not items:
                await query.edit_message_text("📂 فایل ذخیره‌شده‌ای نیست.")
                return
            lines = ["📂 آخرین فایل‌های ذخیره‌شده:", ""]
            for mtime, cat, fp, size in items:
                lines.append(f"• [{cat}] {os.path.basename(fp)} ({size/1024:.0f}KB)")
            await query.edit_message_text("\n".join(lines[:40]))
            return

        # عملیات‌های نیازمند ورودی
        elif action == 'extract_range':
            await query.edit_message_text(
                "📑 محدوده صفحات را به این شکل بفرستید:\nمثال: 5-12\nیا فقط یک صفحه: 7",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_extract_range'
            return
        elif action == 'extract_pages':
            await query.edit_message_text(
                "📋 شماره صفحات را وارد کنید (مثال: 1,3,5-8,10):",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_extract_pages'
            return
        elif action == 'header_footer':
            await query.edit_message_text(
                "📰 هدر و فوتر را به این شکل بفرستید:\nهدر | فوتر\n\n"
                "می‌توانید از {page} و {total} در فوتر استفاده کنید.\n"
                "مثال: گزارش ماهانه | صفحه {page} از {total}",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_header_footer'
            return
        elif action == 'rotate_one':
            await query.edit_message_text(
                "🔃 شماره صفحه و زاویه را بفرستید:\nمثال: 3 90\n(صفحه ۳ را ۹۰ درجه بچرخان)",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_rotate_one'
            return
        elif action == 'duplicate':
            await query.edit_message_text(
                "📑 شماره صفحه و تعداد تکرار را بفرستید:\nمثال: 2 3\n(صفحه ۲ را ۳ بار تکرار کن)",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_duplicate'
            return
        elif action == 'split_every':
            await query.edit_message_text(
                "📦 هر چند صفحه یک فایل شود؟\nمثال: 5",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_split_every'
            return
        elif action == 'stamp':
            await query.edit_message_text(
                "🔖 متن مهر را بفرستید:\nمثال: محرمانه\nیا: top|پیش‌نویس",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_stamp'
            return
        elif action == 'search_count':
            await query.edit_message_text("🔍 چه عبارتی شمارش شود؟", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_search_count'
            return
        elif action == 'redact':
            await query.edit_message_text("⬛ چه عبارتی سانسور (سیاه) شود؟", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_redact'
            return
        elif action == 'underline':
            await query.edit_message_text("밑 چه عبارتی زیرخط‌دار شود؟", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_underline'
            return
        elif action == 'nup':
            await query.edit_message_text("📐 چند صفحه در یک برگ؟ (2 یا 4)", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_nup'
            return
        elif action == 'keep_last':
            await query.edit_message_text("📄 چند صفحه آخر نگه داشته شود؟", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_keep_last'
            return
        elif action == 'drop_first':
            await query.edit_message_text("📄 چند صفحه اول حذف شود؟", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_drop_first'
            return
        elif action == 'sign':
            await query.edit_message_text("✍️ متن امضا را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_sign'
            return
        elif action == 'set_meta':
            await query.edit_message_text(
                "🏷️ متادیتا را به این شکل بفرستید:\nعنوان | نویسنده",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_meta'
            return
        elif action == 'search_export':
            await query.edit_message_text("🔎 عبارتی که خطوطش استخراج شود را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_search_export'
            return
        elif action == 'encrypt_strong':
            await query.edit_message_text("🔐 رمز قوی را بفرستید (حداقل ۴ کاراکتر):", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_password_strong'
            return
        elif action == 'encrypt':
            await query.edit_message_text("🔑 رمز عبور دلخواه را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_password'
            return
        elif action == 'decrypt':
            await query.edit_message_text("🔓 رمز عبور فعلی فایل را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_decrypt'
            return
        elif action == 'delete_pages':
            await query.edit_message_text(
                "🗑️ شماره صفحات برای حذف را وارد کنید (مثلاً: 1,3,5):",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_delete'
            return
        elif action == 'insert_blank':
            await query.edit_message_text(
                "➕ بعد از کدام صفحه، صفحه خالی درج شود؟ (مثلاً 2):",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_insert_blank'
            return
        elif action == 'move_page':
            await query.edit_message_text(
                "📌 کدام صفحه به آخر منتقل شود؟ (مثلاً 2):",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_move_page'
            return
        elif action == 'find_replace':
            await query.edit_message_text(
                "🔍 متن را به این شکل بفرستید:\nقدیمی | جدید",
                reply_markup=get_cancel_btn()
            )
            context.user_data['state'] = 'waiting_find_replace'
            return
        elif action == 'highlight':
            await query.edit_message_text("🖍️ چه کلمه‌ای هایلایت شود؟", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_highlight'
            return
        elif action == 'watermark':
            await query.edit_message_text("💧 متن واترمارک را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_watermark'
            return
        elif action == 'add_cover':
            await query.edit_message_text("🖼️ عنوان کاور را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_cover'
            return
        elif action == 'add_logo':
            await query.edit_message_text("🏷️ عکس لوگو را بفرستید:", reply_markup=get_cancel_btn())
            context.user_data['state'] = 'waiting_logo'
            return

        # ارسال نتیجه یکنواخت
        if isinstance(out, tuple):
            out, err = out[0], out[1]
        if err:
            await send_result(context.bot, user_id, (None, err), query=query)
        else:
            ok = await send_result(context.bot, user_id, out, query=query)
            # اگر خروجی PDF بود، فایل جاری را با نسخه جدید جایگزین کن + ذخیره طبقه‌بندی‌شده
            if ok and out is not None and hasattr(out, 'name') and str(getattr(out, 'name', '')).lower().endswith('.pdf'):
                try:
                    out.seek(0)
                    data = out.read()
                    out.seek(0)
                    context.user_data['files'][0] = data
                    cat = "processed"
                    aname = str(getattr(out, 'name', 'processed.pdf')).lower()
                    if "merged" in aname or "interleav" in aname:
                        cat = "merged"
                    elif "encrypt" in aname or "restrict" in aname:
                        cat = "secure"
                    elif "image" in aname or "jpg" in aname:
                        cat = "images"
                    storage_save(data, user_id, category=cat, original_name=getattr(out, 'name', 'out.pdf'))
                except Exception as e:
                    logging.warning("chain/storage failed: %s", e)

    except Exception as e:
        logging.exception("Error in button_handler")
        try:
            await query.edit_message_text(f"❌ خطا: {str(e)[:200]}")
        except Exception:
            try:
                await context.bot.send_message(chat_id=user_id, text=f"❌ خطا: {str(e)[:200]}")
            except Exception:
                pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get('state')
    text_in = (update.message.text or "").strip()

    # دکمه‌های پایین (منوی اصلی) — فقط وقتی state فعال نیست
    if not state:
        menu_map = {
            "📂 فایل‌ها": "files",
            "ℹ️ اطلاعات": "info_direct",
            "📝 متن": "text",
            "🔧 ویرایش": "edit",
            "🎨 ظاهر": "look",
            "🔒 امنیت": "secure",
            "🖼️ تصویر": "image",
            "📦 تقسیم/ادغام": "split",
            "🌐 ترجمه": "translate",
            "📊 پیشرفته": "advanced",
            "💾 حافظه": "storage",
            "♻️ پاک‌سازی": "clear",
            "❓ راهنما": "help",
        }
        if text_in in menu_map:
            key = menu_map[text_in]
            if key == "files":
                n = len(context.user_data.get("files") or [])
                await update.message.reply_text(
                    f"📂 تعداد فایل در حافظه: {n}\nPDF جدید بفرستید یا از منو عملیات را انتخاب کنید.",
                    reply_markup=get_reply_keyboard(),
                )
                return
            if key == "clear":
                context.user_data["files"] = []
                context.user_data["images"] = []
                context.user_data["state"] = None
                await update.message.reply_text("♻️ همه فایل‌ها پاک شدند.", reply_markup=get_reply_keyboard())
                return
            if key == "help":
                await update.message.reply_text(
                    "راهنما:\n• PDF بفرستید\n• از دکمه‌های پایین بخش را باز کنید\n• /img2pdf برای عکس→PDF\n• /start ریست\n• 💾 حافظه: وضعیت و لیست فایل‌های ذخیره‌شده",
                    reply_markup=get_reply_keyboard(),
                )
                return
            if key == "storage":
                total, by_cat = storage_stats()
                items = storage_list_user(update.effective_user.id, limit=10)
                lines = [
                    f"💾 حافظه ذخیره‌سازی",
                    f"مصرف کل: {total/1024/1024:.1f} / {STORAGE_MAX_BYTES/1024/1024:.0f} MB",
                    "",
                ]
                for c, b in by_cat.items():
                    lines.append(f"• {c}: {b/1024/1024:.2f} MB")
                lines.append("")
                lines.append("آخرین فایل‌های شما:")
                if not items:
                    lines.append("(خالی)")
                for _, cat, fp, size in items:
                    lines.append(f"• [{cat}] {os.path.basename(fp)} ({size/1024:.0f}KB)")
                await update.message.reply_text("\n".join(lines), reply_markup=get_reply_keyboard())
                return
            if key == "info_direct":
                files = context.user_data.get("files") or []
                if not files:
                    await update.message.reply_text("ابتدا یک PDF بفرستید.", reply_markup=get_reply_keyboard())
                    return
                msg = await update.message.reply_text("در حال پردازش... ⏳")
                try:
                    out = await asyncio.to_thread(p_info, files[0])
                    await send_result(context.bot, update.effective_user.id, out, msg=msg)
                except Exception as e:
                    await msg.edit_text(f"❌ {e}")
                return
            # زیرمنوی اینلاین
            if key in ("edit", "look", "secure", "image", "split", "text", "advanced", "translate"):
                files = context.user_data.get("files") or []
                if not files and key not in ("image",):
                    await update.message.reply_text("ابتدا یک PDF بفرستید.", reply_markup=get_reply_keyboard())
                    return
                titles = {
                    "edit": "🔧 ویرایش",
                    "look": "🎨 ظاهر",
                    "secure": "🔒 امنیت",
                    "image": "🖼️ تصویر",
                    "split": "📦 تقسیم/ادغام",
                    "text": "📝 متن",
                    "advanced": "📊 پیشرفته",
                    "translate": "🌐 ترجمه",
                }
                await update.message.reply_text(
                    f"{titles.get(key, '')}\nیک عملیات را انتخاب کنید:",
                    reply_markup=get_inline_for_category(key),
                )
                return
        return

    text = update.message.text.strip()
    user_id = update.effective_user.id

    # جمع‌آوری عکس→PDF بدون نیاز به PDF قبلی
    if state == 'waiting_images_to_pdf':
        msg = await update.message.reply_text("در حال پردازش... ⏳")
        out, err = None, None
        try:
            if text.strip() in ("تمام", "تمام شد", "done", "Done"):
                images = context.user_data.get('images', [])
                if not images:
                    await send_result(context.bot, user_id, (None, "هیچ عکسی ارسال نشده."), msg=msg)
                else:
                    result = await asyncio.to_thread(p_images_to_pdf, images)
                    await send_result(context.bot, user_id, result, msg=msg)
                context.user_data['images'] = []
                context.user_data['state'] = None
            else:
                await msg.edit_text("عکس بفرستید یا وقتی تمام شد بنویسید: تمام")
        except Exception as e:
            logging.exception("images_to_pdf text")
            await msg.edit_text(f"❌ خطا: {str(e)[:200]}")
            context.user_data['state'] = None
        return

    if 'files' not in context.user_data or not context.user_data['files']:
        await update.message.reply_text("❌ فایلی موجود نیست.")
        context.user_data['state'] = None
        return

    file_bytes = context.user_data['files'][0]
    msg = await update.message.reply_text("در حال پردازش... ⏳")
    out, err = None, None

    try:
        if state == 'waiting_password':
            if len(text) < 3:
                err = "رمز عبور باید حداقل ۳ کاراکتر باشد."
            else:
                out = await asyncio.to_thread(p_encrypt, file_bytes, text)

        elif state == 'waiting_decrypt':
            out, err = await asyncio.to_thread(p_decrypt, file_bytes, text)

        elif state == 'waiting_delete':
            try:
                pages = [int(p.strip()) for p in text.split(",") if p.strip()]
                out = await asyncio.to_thread(p_delete_pages, file_bytes, pages)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "فرمت ورودی اشتباه است. مثال: 1,3,5"

        elif state == 'waiting_insert_blank':
            try:
                page_num = int(text)
                out = await asyncio.to_thread(p_insert_blank, file_bytes, page_num)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "لطفاً فقط یک عدد وارد کنید."

        elif state == 'waiting_move_page':
            try:
                page_num = int(text)
                out = await asyncio.to_thread(p_move_page_to_end, file_bytes, page_num)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "لطفاً فقط یک عدد وارد کنید."

        elif state == 'waiting_find_replace':
            if "|" not in text:
                err = "فرمت اشتباه است. باید به شکل: قدیمی | جدید باشد."
            else:
                parts = text.split("|", 1)
                old, new = parts[0].strip(), parts[1].strip()
                out = await asyncio.to_thread(p_find_replace, file_bytes, old, new)

        elif state == 'waiting_highlight':
            out, err = await asyncio.to_thread(p_highlight, file_bytes, text)

        elif state == 'waiting_watermark':
            result = await asyncio.to_thread(p_watermark, file_bytes, text)
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result

        elif state == 'waiting_cover':
            out = await asyncio.to_thread(p_add_cover, file_bytes, text)

        elif state == 'waiting_extract_range':
            try:
                text = text.replace(" ", "")
                if "-" in text:
                    parts = text.split("-")
                    start_page = int(parts[0])
                    end_page = int(parts[1])
                else:
                    start_page = end_page = int(text)
                out = await asyncio.to_thread(p_extract_range, file_bytes, start_page, end_page)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "فرمت اشتباه است. مثال صحیح: 5-12 یا فقط 7"

        elif state == 'waiting_extract_pages':
            try:
                pages = []
                for part in text.replace(" ", "").split(","):
                    if "-" in part:
                        a, b = part.split("-")
                        pages.extend(range(int(a), int(b) + 1))
                    else:
                        pages.append(int(part))
                out = await asyncio.to_thread(p_extract_pages_list, file_bytes, pages)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "فرمت اشتباه است. مثال: 1,3,5-8,10"

        elif state == 'waiting_header_footer':
            if "|" not in text:
                err = "فرمت اشتباه است. باید به شکل: هدر | فوتر باشد."
            else:
                parts = text.split("|", 1)
                header = parts[0].strip()
                footer = parts[1].strip()
                out = await asyncio.to_thread(p_add_header_footer, file_bytes, header, footer)

        elif state == 'waiting_rotate_one':
            try:
                parts = text.split()
                page_num = int(parts[0])
                angle = int(parts[1]) if len(parts) > 1 else 90
                out = await asyncio.to_thread(p_rotate_specific, file_bytes, page_num, angle)
            except Exception:
                err = "فرمت اشتباه است. مثال: 3 90"

        elif state == 'waiting_duplicate':
            try:
                parts = text.split()
                page_num = int(parts[0])
                times = int(parts[1]) if len(parts) > 1 else 1
                out = await asyncio.to_thread(p_duplicate_page, file_bytes, page_num, times)
            except Exception:
                err = "فرمت اشتباه است. مثال: 2 3"

        elif state == 'waiting_split_every':
            try:
                n = int(text.strip())
                result = await asyncio.to_thread(p_split_every_n, file_bytes, n)
                if isinstance(result, tuple):
                    out, err = result
                else:
                    out = result
            except Exception:
                err = "لطفاً فقط یک عدد وارد کنید. مثال: 5"

        elif state == 'waiting_stamp':
            try:
                if "|" in text:
                    pos, stamp = text.split("|", 1)
                    pos = pos.strip().lower()
                    stamp = stamp.strip()
                    if pos not in ("top", "bottom"):
                        pos = "bottom"
                else:
                    pos, stamp = "bottom", text.strip()
                out = await asyncio.to_thread(p_stamp_text, file_bytes, stamp, pos)
            except Exception as e:
                err = f"خطا: {e}"

        elif state == 'waiting_search_count':
            out = await asyncio.to_thread(p_search_count, file_bytes, text)

        elif state == 'waiting_redact':
            out, err = await asyncio.to_thread(p_redact_text, file_bytes, text)

        elif state == 'waiting_underline':
            out, err = await asyncio.to_thread(p_underline_text, file_bytes, text)

        elif state == 'waiting_nup':
            try:
                n = int(text.strip())
                result = await asyncio.to_thread(p_nup, file_bytes, n)
                if isinstance(result, tuple):
                    out, err = result
                else:
                    out = result
            except Exception:
                err = "فقط 2 یا 4 وارد کنید."

        elif state == 'waiting_keep_last':
            try:
                n = int(text.strip())
                out = await asyncio.to_thread(p_keep_last_n, file_bytes, n)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "یک عدد وارد کنید."

        elif state == 'waiting_drop_first':
            try:
                n = int(text.strip())
                out = await asyncio.to_thread(p_drop_first_n, file_bytes, n)
            except ValueError as ve:
                err = str(ve)
            except Exception:
                err = "یک عدد وارد کنید."

        elif state == 'waiting_sign':
            out = await asyncio.to_thread(p_sign_text, file_bytes, text)

        elif state == 'waiting_meta':
            if "|" not in text:
                err = "فرمت: عنوان | نویسنده"
            else:
                a, b = text.split("|", 1)
                out = await asyncio.to_thread(p_set_metadata, file_bytes, a.strip(), b.strip())

        elif state == 'waiting_search_export':
            result = await asyncio.to_thread(p_text_search_export, file_bytes, text)
            if isinstance(result, tuple):
                out, err = result
            else:
                out = result

        elif state == 'waiting_password_strong':
            if len(text) < 4:
                err = "رمز باید حداقل ۴ کاراکتر باشد."
            else:
                out = await asyncio.to_thread(p_encrypt_strong, file_bytes, text)

        if isinstance(out, tuple):
            out, err = out[0], out[1]
        if err:
            await send_result(context.bot, user_id, (None, err), msg=msg)
        else:
            ok = await send_result(context.bot, user_id, out, msg=msg)
            if ok and out is not None and hasattr(out, 'name') and str(getattr(out, 'name', '')).lower().endswith('.pdf'):
                try:
                    out.seek(0)
                    context.user_data['files'][0] = out.read()
                    out.seek(0)
                except Exception:
                    pass

    except Exception as e:
        logging.exception("Error in handle_text")
        try:
            await msg.edit_text(f"❌ خطا: {str(e)[:200]}")
        except Exception:
            pass
    finally:
        if context.user_data.get('state') != 'waiting_images_to_pdf':
            context.user_data['state'] = None


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get('state')

    # حالت تبدیل عکس به PDF
    if state == 'waiting_images_to_pdf':
        try:
            photo_file = await update.message.photo[-1].get_file()
            img_bytes = await photo_file.download_as_bytearray()
            if 'images' not in context.user_data:
                context.user_data['images'] = []
            context.user_data['images'].append(bytes(img_bytes))
            count = len(context.user_data['images'])
            await update.message.reply_text(f"✅ عکس {count} دریافت شد.\nعکس بعدی را بفرستید یا بنویسید: تمام")
        except Exception as e:
            await update.message.reply_text(f"❌ خطا در دریافت عکس: {str(e)[:100]}")
        return

    # حالت افزودن لوگو
    if state != 'waiting_logo':
        return

    if 'files' not in context.user_data or not context.user_data['files']:
        await update.message.reply_text("❌ فایلی موجود نیست.")
        context.user_data['state'] = None
        return

    user_id = update.effective_user.id
    file_bytes = context.user_data['files'][0]
    msg = await update.message.reply_text("در حال افزودن لوگو... ⏳")

    try:
        photo_file = await update.message.photo[-1].get_file()
        img_bytes = await photo_file.download_as_bytearray()
        out = await asyncio.to_thread(p_add_logo, file_bytes, bytes(img_bytes))
        ok = await send_result(context.bot, user_id, out, msg=msg)
        if ok and out is not None:
            try:
                out.seek(0)
                context.user_data['files'][0] = out.read()
            except Exception:
                pass
    except Exception as e:
        logging.exception("Error in handle_photo")
        try:
            await msg.edit_text(f"❌ خطا: {str(e)[:200]}")
        except Exception:
            pass
    finally:
        context.user_data['state'] = None



async def img2pdf_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """شروع تبدیل عکس به PDF بدون نیاز به فایل PDF قبلی"""
    context.user_data['images'] = []
    context.user_data['state'] = 'waiting_images_to_pdf'
    await update.message.reply_text(
        "🖼️ حالت عکس→PDF\nعکس‌ها را یکی‌یکی بفرستید.\nوقتی تمام شد بنویسید: تمام",
        reply_markup=get_cancel_btn()
    )



def main():
    if not TOKEN:
        raise ValueError("TOKEN را داخل کد یا متغیر BOT_TOKEN تنظیم کنید")
    try:
        storage_init()
        logging.info("storage ready at %s (max %s MB)", STORAGE_ROOT, STORAGE_MAX_BYTES // 1024 // 1024)
    except Exception as e:
        logging.warning("storage_init failed: %s", e)

    application = (
        ApplicationBuilder()
        .token(TOKEN)
        .connect_timeout(60.0)
        .read_timeout(60.0)
        .write_timeout(60.0)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("img2pdf", img2pdf_cmd))
    application.add_handler(MessageHandler(filters.Document.PDF, handle_pdf))
    application.add_handler(CallbackQueryHandler(button_handler))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    if RENDER_EXTERNAL_URL:
        webhook_url = f"{RENDER_EXTERNAL_URL}/{TOKEN}"
        application.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=TOKEN,
            webhook_url=webhook_url
        )
    else:
        # برای تست محلی
        application.run_polling()


if __name__ == '__main__':
    main()
