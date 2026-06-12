"""
Auto File Converter — фоновый сервис для Windows.
Отслеживает переименования файлов в папках профиля и конвертирует
содержимое в соответствии с новым расширением.
"""

import os
import sys
import time
import logging
import subprocess
import threading
from pathlib import Path

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# ---------------------------------------------------------------------------
# Режим запуска: скрипт (тестирование) или упакованный exe
# ---------------------------------------------------------------------------
IS_EXE = getattr(sys, "frozen", False)  # PyInstaller выставляет sys.frozen = True

# ---------------------------------------------------------------------------
# Логирование
#   - скрипт : INFO и выше → терминал (все события, успехи, ошибки)
#   - exe    : WARNING и выше → только ошибки, терминала нет
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.WARNING if IS_EXE else logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------
USERPROFILE = Path(os.environ["USERPROFILE"])

WATCHED_DIRS = {
    USERPROFILE / "Desktop",
    USERPROFILE / "Downloads",
    USERPROFILE / "Documents",
    USERPROFILE / "Pictures",
    USERPROFILE / "Videos",
    USERPROFILE / "Music",
}

IMAGE_FORMATS  = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff", ".ico"}
IMAGE_SRC_PDF  = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff"}  # ico -> pdf не поддерживаем
IMAGE_DST      = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff"}  # форматы для рендера из документов
OFFICE_FORMATS = {".docx", ".doc", ".xlsx", ".xls", ".pdf"}
WORD_FORMATS   = {".docx", ".doc"}
EXCEL_FORMATS  = {".xlsx", ".xls"}
VIDEO_FORMATS  = {".mp4", ".mkv", ".avi", ".mov"}

# Путь к ffmpeg: сначала ищем рядом с exe / в _MEIPASS, затем в PATH
FFMPEG_PATH: str = "ffmpeg"

# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _find_ffmpeg() -> str:
    """
    Возвращает абсолютный путь к ffmpeg.exe.
    Порядок поиска:
      1. рядом с запущенным exe (для PyInstaller --onefile: sys._MEIPASS)
      2. рядом с main.py / exe на диске
      3. системный PATH
    Если не найден — возвращает пустую строку.
    """
    candidates: list[Path] = []

    # PyInstaller распаковывает --add-binary файлы в _MEIPASS
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "ffmpeg.exe")

    # Папка рядом с исполняемым файлом (exe или main.py)
    exe_dir = Path(sys.executable).parent
    candidates.append(exe_dir / "ffmpeg.exe")
    candidates.append(Path(__file__).parent / "ffmpeg.exe")

    for c in candidates:
        if c.exists():
            return str(c)

    # Проверяем PATH
    try:
        result = subprocess.run(
            ["ffmpeg", "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 0:
            return "ffmpeg"
    except FileNotFoundError:
        pass

    return ""


def _in_watched(path: Path) -> bool:
    for watched in WATCHED_DIRS:
        try:
            path.relative_to(watched)
            return True
        except ValueError:
            pass
    return False


def _wait_for_file(path: Path, timeout: float = 15.0) -> bool:
    """
    Ждёт пока файл:
      1. Станет доступен для чтения (не заблокирован другим процессом).
      2. Перестанет меняться в размере — признак того что Windows,
         антивирус и индексатор полностью отпустили файл после перемещения.
    """
    deadline = time.monotonic() + timeout

    # Шаг 1: ждём доступности
    while time.monotonic() < deadline:
        try:
            with open(path, "rb"):
                break
        except (PermissionError, OSError):
            time.sleep(0.2)
    else:
        return False

    # Шаг 2: ждём стабильного размера (два замера с паузой совпадают)
    prev_size = -1
    stable_count = 0
    while time.monotonic() < deadline:
        try:
            size = path.stat().st_size
        except OSError:
            time.sleep(0.2)
            continue
        if size == prev_size:
            stable_count += 1
            if stable_count >= 2:   # два совпадения подряд = файл не меняется
                return True
        else:
            stable_count = 0
        prev_size = size
        time.sleep(0.3)

    return False

# ---------------------------------------------------------------------------
# Модуль: Изображение -> Изображение
# ---------------------------------------------------------------------------

def _convert_inplace_image(dst: Path, src_ext: str, dst_ext: str) -> None:
    from PIL import Image  # type: ignore

    tmp = dst.with_name(dst.stem + ".__tmp__" + dst_ext)

    try:
        with Image.open(dst) as img:
            # --- Сохранение в ICO ---
            if dst_ext == ".ico":
                if img.mode not in ("RGBA", "RGB"):
                    img = img.convert("RGBA")
                ico_sizes = [s for s in (256, 128, 64, 48, 32, 16) if s <= min(img.size)]
                if not ico_sizes:
                    ico_sizes = [min(img.size)]
                img.save(tmp, format="ICO", sizes=[(s, s) for s in ico_sizes])

            # --- Форматы без альфа-канала ---
            elif dst_ext in (".jpg", ".jpeg", ".bmp", ".tiff"):
                if img.mode in ("RGBA", "LA"):
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    bg.paste(img, mask=img.split()[-1])
                    img = bg
                elif img.mode == "P":
                    img = img.convert("RGBA")
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    bg.paste(img, mask=img.split()[-1])
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")

                save_kwargs: dict = {}
                if dst_ext in (".jpg", ".jpeg"):
                    save_kwargs["quality"] = 95
                    save_kwargs["optimize"] = True
                img.save(tmp, **save_kwargs)

            # --- Форматы с поддержкой альфа-канала (PNG, WEBP) ---
            else:
                if img.mode == "P":
                    img = img.convert("RGBA")
                img.save(tmp)

        # Атомарная замена: tmp заменяет dst за один шаг — файл не теряется
        tmp.replace(dst)
        log.info("[Успех] Изображение: *%s -> *%s  (%s)", src_ext, dst_ext, dst.name)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

# ---------------------------------------------------------------------------
# Модуль: Изображение -> PDF
# ---------------------------------------------------------------------------

def _convert_inplace_image_to_pdf(dst: Path, src_ext: str) -> None:
    from PIL import Image  # type: ignore

    tmp = dst.with_name(dst.stem + ".__tmp__.pdf")

    try:
        with Image.open(dst) as img:
            if img.mode in ("RGBA", "LA"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            elif img.mode == "P":
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")

            img.save(tmp, "PDF", resolution=300)

        tmp.replace(dst)
        log.info("[Успех] Изображение -> PDF: %s", dst.name)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

# ---------------------------------------------------------------------------
# Модуль: PDF -> Изображение
# ---------------------------------------------------------------------------

def _convert_pdf_to_image(dst: Path, dst_ext: str) -> None:
    """
    Файл dst имеет расширение изображения, но содержит байты PDF.
    Если PDF однострочный — перезаписываем dst одним изображением.
    Если страниц несколько — сохраняем каждую рядом как
    stem_page1.ext, stem_page2.ext ... и удаляем исходный файл.
    """
    import fitz  # PyMuPDF  # type: ignore

    # Расширение -> формат Pillow для сохранения
    pil_fmt_map = {
        ".jpg": "JPEG", ".jpeg": "JPEG",
        ".png": "PNG", ".bmp": "BMP",
        ".webp": "WEBP", ".tiff": "TIFF",
    }
    pil_fmt = pil_fmt_map.get(dst_ext, "PNG")
    needs_rgb = dst_ext in (".jpg", ".jpeg", ".bmp", ".tiff")

    # DPI рендеринга: 150 достаточно для просмотра, 300 — для печати
    RENDER_DPI = 300
    matrix = fitz.Matrix(RENDER_DPI / 72, RENDER_DPI / 72)

    # Читаем PDF в память — тогда файл на диске не будет заблокирован
    # и мы сможем спокойно удалить/переименовать его после рендера
    pdf_bytes = dst.read_bytes()
    pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        page_count = len(pdf)
        parent     = dst.parent
        stem       = dst.stem

        if page_count == 1:
            pix = pdf[0].get_pixmap(matrix=matrix, alpha=False)
            tmp = dst.with_name(stem + ".__tmp__" + dst_ext)
            _save_pixmap(pix, tmp, pil_fmt, needs_rgb)
        else:
            tmp = None
            for i, page in enumerate(pdf, start=1):
                pix      = page.get_pixmap(matrix=matrix, alpha=False)
                out_path = parent / f"{stem}_page{i}{dst_ext}"
                _save_pixmap(pix, out_path, pil_fmt, needs_rgb)
    finally:
        pdf.close()

    # Файл уже не заблокирован — заменяем атомарно или удаляем
    if page_count == 1:
        tmp.replace(dst)   # атомарно: tmp заменяет dst
        log.info("[Успех] PDF -> изображение: %s", dst.name)
    else:
        dst.unlink()       # многостраничный: оригинал удаляем, страницы уже записаны
        log.info("[Успех] PDF (%d стр.) -> изображения: %s_page*%s", page_count, stem, dst_ext)


def _save_pixmap(pix, path: Path, pil_fmt: str, needs_rgb: bool) -> None:
    """Сохраняет fitz.Pixmap через Pillow (даёт контроль над режимом/качеством)."""
    from PIL import Image  # type: ignore
    import io

    img_bytes = pix.tobytes("png")
    with Image.open(io.BytesIO(img_bytes)) as img:
        if needs_rgb and img.mode != "RGB":
            bg = Image.new("RGB", img.size, (255, 255, 255))
            if img.mode in ("RGBA", "LA"):
                bg.paste(img, mask=img.split()[-1])
            else:
                bg.paste(img)
            img = bg

        save_kwargs: dict = {}
        if pil_fmt == "JPEG":
            save_kwargs["quality"] = 95
            save_kwargs["optimize"] = True

        img.save(path, format=pil_fmt, **save_kwargs)

# ---------------------------------------------------------------------------
# Модуль: Офисные документы (pywin32 / COM)
# ---------------------------------------------------------------------------

_OFFICE_SUPPORTED: set[tuple[str, str]] = {
    (".docx", ".pdf"), (".doc", ".pdf"),
    (".xlsx", ".pdf"), (".xls", ".pdf"),
    (".docx", ".doc"), (".doc", ".docx"),
    (".xlsx", ".xls"), (".xls", ".xlsx"),
}


def _convert_inplace_office(dst: Path, src_ext: str, dst_ext: str) -> None:
    # Проверяем поддерживаемость ДО того как трогаем файл
    if (src_ext, dst_ext) not in _OFFICE_SUPPORTED:
        return

    restored = dst.with_suffix(src_ext)
    _register_rollback(dst, restored)
    _register_rollback(restored, dst)
    dst.rename(restored)

    try:
        if src_ext in (".docx", ".doc") and dst_ext == ".pdf":
            _word_to_pdf(restored, dst)
        elif src_ext in (".xlsx", ".xls") and dst_ext == ".pdf":
            _excel_to_pdf(restored, dst)
        elif src_ext in (".docx", ".doc") and dst_ext in (".docx", ".doc"):
            _word_save_as(restored, dst)
        elif src_ext in (".xlsx", ".xls") and dst_ext in (".xlsx", ".xls"):
            _excel_save_as(restored, dst)
    except Exception:
        if restored.exists() and not dst.exists():
            _register_rollback(restored, dst)
            restored.rename(dst)
        raise
    finally:
        with _rollback_lock:
            _rollback_events.discard((dst, restored))
            _rollback_events.discard((restored, dst))


def _word_to_pdf(src: Path, dst: Path) -> None:
    import win32com.client as win32  # type: ignore

    word = win32.DispatchEx("Word.Application")
    word.Visible = False
    doc = None
    try:
        doc = word.Documents.Open(str(src.resolve()))
        doc.ExportAsFixedFormat(
            OutputFileName=str(dst.resolve()),
            ExportFormat=17,
            OpenAfterExport=False,
            OptimizeFor=0,
        )
    finally:
        if doc:
            doc.Close(False)
        word.Quit()
    src.unlink(missing_ok=True)
    log.info("[Успех] Word -> PDF: %s", dst.name)


def _word_save_as(src: Path, dst: Path) -> None:
    import win32com.client as win32  # type: ignore

    fmt_map = {".docx": 16, ".doc": 0}
    word = win32.DispatchEx("Word.Application")
    word.Visible = False
    doc = None
    try:
        doc = word.Documents.Open(str(src.resolve()))
        doc.SaveAs2(FileName=str(dst.resolve()), FileFormat=fmt_map[dst.suffix.lower()])
    finally:
        if doc:
            doc.Close(False)
        word.Quit()
    src.unlink(missing_ok=True)
    log.info("[Успех] Word: %s -> %s", src.name, dst.name)


def _excel_to_pdf(src: Path, dst: Path) -> None:
    import win32com.client as win32  # type: ignore

    excel = win32.DispatchEx("Excel.Application")
    excel.Visible = False
    excel.DisplayAlerts = False
    wb = None
    try:
        wb = excel.Workbooks.Open(str(src.resolve()))
        wb.ExportAsFixedFormat(
            Type=0,
            Filename=str(dst.resolve()),
            Quality=0,
            IncludeDocProperties=True,
            IgnorePrintAreas=False,
            OpenAfterPublish=False,
        )
    finally:
        if wb:
            wb.Close(False)
        excel.Quit()
    src.unlink(missing_ok=True)
    log.info("[Успех] Excel -> PDF: %s", dst.name)


def _excel_save_as(src: Path, dst: Path) -> None:
    import win32com.client as win32  # type: ignore

    fmt_map = {".xlsx": 51, ".xls": 56}
    excel = win32.DispatchEx("Excel.Application")
    excel.Visible = False
    excel.DisplayAlerts = False
    wb = None
    try:
        wb = excel.Workbooks.Open(str(src.resolve()))
        wb.SaveAs(Filename=str(dst.resolve()), FileFormat=fmt_map[dst.suffix.lower()])
    finally:
        if wb:
            wb.Close(False)
        excel.Quit()
    src.unlink(missing_ok=True)
    log.info("[Успех] Excel: %s -> %s", src.name, dst.name)

# ---------------------------------------------------------------------------
# Модуль: Word / Excel -> Изображение
# ---------------------------------------------------------------------------

def _convert_office_to_image(dst: Path, src_ext: str, dst_ext: str) -> None:
    """
    Двухшаговая конвертация: Word/Excel -> временный PDF -> изображение.
    Многостраничные документы дают файлы stem_page1.ext, stem_page2.ext, ...
    """
    import win32com.client as win32  # type: ignore
    import fitz                       # PyMuPDF  # type: ignore

    restored = dst.with_suffix(src_ext)
    tmp_pdf  = dst.with_name(dst.stem + ".__tmp__.pdf")

    _register_rollback(dst, restored)
    _register_rollback(restored, dst)
    dst.rename(restored)
    log.info("[Шаг 1/3] Файл подготовлен: %s", restored.name)

    try:
        # ── Шаг 1: документ -> временный PDF ──────────────────────────────
        if src_ext in WORD_FORMATS:
            log.info("[Шаг 2/3] Запуск Word для экспорта в PDF...")
            # DispatchEx всегда создаёт новый процесс Word,
            # не переиспользует зависший экземпляр из предыдущего вызова
            word = win32.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0   # wdAlertsNone — не показывать диалоги
            doc = None
            try:
                doc = word.Documents.Open(
                    str(restored.resolve()),
                    ReadOnly=True,
                    AddToRecentFiles=False,
                )
                doc.ExportAsFixedFormat(
                    OutputFileName=str(tmp_pdf.resolve()),
                    ExportFormat=17,
                    OpenAfterExport=False,
                    OptimizeFor=0,
                )
                log.info("[Шаг 2/3] Word экспортировал PDF: %s", tmp_pdf.name)
            finally:
                if doc:
                    doc.Close(False)
                word.Quit()

        elif src_ext in EXCEL_FORMATS:
            log.info("[Шаг 2/3] Запуск Excel для экспорта в PDF...")
            excel = win32.DispatchEx("Excel.Application")
            excel.Visible = False
            excel.DisplayAlerts = False
            wb = None
            try:
                wb = excel.Workbooks.Open(
                    str(restored.resolve()),
                    ReadOnly=True,
                    AddToMru=False,
                )
                wb.ExportAsFixedFormat(
                    Type=0,
                    Filename=str(tmp_pdf.resolve()),
                    Quality=0,
                    IncludeDocProperties=True,
                    IgnorePrintAreas=False,
                    OpenAfterPublish=False,
                )
                log.info("[Шаг 2/3] Excel экспортировал PDF: %s", tmp_pdf.name)
            finally:
                if wb:
                    wb.Close(False)
                excel.Quit()

        # ── Шаг 2: временный PDF -> изображение(я) ────────────────────────
        log.info("[Шаг 3/3] Рендер PDF в изображение...")
        pil_fmt_map = {
            ".jpg": "JPEG", ".jpeg": "JPEG",
            ".png": "PNG",  ".bmp": "BMP",
            ".webp": "WEBP", ".tiff": "TIFF",
        }
        pil_fmt   = pil_fmt_map.get(dst_ext, "PNG")
        needs_rgb = dst_ext in (".jpg", ".jpeg", ".bmp", ".tiff")
        matrix    = fitz.Matrix(300 / 72, 300 / 72)

        pdf_bytes = tmp_pdf.read_bytes()
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            page_count = len(pdf)
            if page_count == 1:
                pix = pdf[0].get_pixmap(matrix=matrix, alpha=False)
                _save_pixmap(pix, dst, pil_fmt, needs_rgb)
                log.info("[Успех] %s -> изображение: %s", src_ext, dst.name)
            else:
                parent, stem = dst.parent, dst.stem
                for i, page in enumerate(pdf, start=1):
                    pix      = page.get_pixmap(matrix=matrix, alpha=False)
                    out_path = parent / f"{stem}_page{i}{dst_ext}"
                    _save_pixmap(pix, out_path, pil_fmt, needs_rgb)
                dst.unlink(missing_ok=True)
                log.info("[Успех] %s (%d стр.) -> изображения: %s_page*%s",
                         src_ext, page_count, stem, dst_ext)
        finally:
            pdf.close()

        restored.unlink(missing_ok=True)

    except Exception:
        tmp_pdf.unlink(missing_ok=True)
        if restored.exists() and not dst.exists():
            _register_rollback(restored, dst)
            restored.rename(dst)
        raise
    finally:
        tmp_pdf.unlink(missing_ok=True)
        # Очищаем записи — иначе они заблокируют следующую конвертацию того же файла
        with _rollback_lock:
            _rollback_events.discard((dst, restored))
            _rollback_events.discard((restored, dst))

# ---------------------------------------------------------------------------
# Модуль: Видео (ffmpeg)
# ---------------------------------------------------------------------------

def _convert_inplace_video(dst: Path, src_ext: str, dst_ext: str) -> None:
    if not FFMPEG_PATH:
        raise RuntimeError(
            "ffmpeg не найден. Положите ffmpeg.exe рядом с программой или добавьте в PATH."
        )

    restored = dst.with_suffix(src_ext)
    _register_rollback(dst, restored)
    _register_rollback(restored, dst)
    dst.rename(restored)

    try:
        if dst_ext == ".mkv":
            cmd = [FFMPEG_PATH, "-y", "-i", str(restored), "-c", "copy", str(dst)]
        else:
            cmd = [
                FFMPEG_PATH, "-y",
                "-i", str(restored),
                "-c:v", "libx264",
                "-preset", "slow",
                "-crf", "18",
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                str(dst),
            ]

        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace")[-600:].strip()
            # 0xC0000135 = DLL не найдены — нужна статическая сборка ffmpeg
            if result.returncode == 3221225781:
                err = (
                    "ffmpeg.exe не может запуститься: отсутствуют DLL-файлы (код 0xC0000135). "
                    "Скачайте статическую сборку ffmpeg с gyan.dev/ffmpeg/builds "
                    "(файл ffmpeg-release-essentials.zip) и замените текущий ffmpeg.exe."
                )
            raise RuntimeError(f"ffmpeg вернул код {result.returncode}:\n{err}")

        restored.unlink(missing_ok=True)
        log.info("[Успех] Видео: *%s -> *%s  (%s)", src_ext, dst_ext, dst.name)

    except Exception:
        if restored.exists() and not dst.exists():
            _register_rollback(restored, dst)
            restored.rename(dst)
        raise
    finally:
        with _rollback_lock:
            _rollback_events.discard((dst, restored))
            _rollback_events.discard((restored, dst))

# ---------------------------------------------------------------------------
# Диспетчер конвертации
# ---------------------------------------------------------------------------

def dispatch(src_path: Path, dst_path: Path) -> None:
    src_ext = src_path.suffix.lower()
    dst_ext = dst_path.suffix.lower()

    if src_ext == dst_ext:
        return

    # Изображение -> PDF
    if src_ext in IMAGE_SRC_PDF and dst_ext == ".pdf":
        _convert_inplace_image_to_pdf(dst_path, src_ext)
        return

    # PDF -> Изображение
    if src_ext == ".pdf" and dst_ext in IMAGE_SRC_PDF:
        _convert_pdf_to_image(dst_path, dst_ext)
        return

    # Изображение -> Изображение
    if src_ext in IMAGE_FORMATS and dst_ext in IMAGE_FORMATS:
        _convert_inplace_image(dst_path, src_ext, dst_ext)
        return

    # Word / Excel -> Изображение
    if src_ext in (WORD_FORMATS | EXCEL_FORMATS) and dst_ext in IMAGE_DST:
        _convert_office_to_image(dst_path, src_ext, dst_ext)
        return

    # Офисные документы (оба расширения должны быть офисными,
    # но не изображениями — иначе .ico/.png могут случайно попасть сюда через .pdf)
    if (src_ext in OFFICE_FORMATS and dst_ext in OFFICE_FORMATS
            and src_ext not in IMAGE_FORMATS and dst_ext not in IMAGE_FORMATS):
        _convert_inplace_office(dst_path, src_ext, dst_ext)
        return

    if src_ext in VIDEO_FORMATS and dst_ext in VIDEO_FORMATS:
        _convert_inplace_video(dst_path, src_ext, dst_ext)
        return

# ---------------------------------------------------------------------------
# Защита от откатных переименований (rollback loop)
# Храним пары (src, dst) которые скрипт сам инициировал как откат,
# чтобы watchdog их не перехватил повторно.
# ---------------------------------------------------------------------------
_rollback_events: set[tuple[Path, Path]] = set()
_rollback_lock   = threading.Lock()


def _register_rollback(src: Path, dst: Path) -> None:
    with _rollback_lock:
        _rollback_events.add((src, dst))


def _consume_rollback(src: Path, dst: Path) -> bool:
    """Возвращает True и удаляет запись, если это откатное переименование."""
    with _rollback_lock:
        key = (src, dst)
        if key in _rollback_events:
            _rollback_events.discard(key)
            return True
    return False

# ---------------------------------------------------------------------------
# Обёртка с обработкой ошибок, вызывается из потока
# ---------------------------------------------------------------------------

def _safe_convert(src_path: Path, dst_path: Path) -> None:
    import pythoncom  # type: ignore
    pythoncom.CoInitialize()
    try:
        time.sleep(0.5)

        if not dst_path.exists():
            log.error("[Ошибка] Файл не найден после переименования: %s", dst_path)
            return

        if not _wait_for_file(dst_path):
            log.error("[Ошибка] Файл заблокирован, пропуск: %s", dst_path)
            return

        try:
            dispatch(src_path, dst_path)
        except Exception as exc:
            log.error("[Ошибка] %s: %s", dst_path.name, exc)
    finally:
        pythoncom.CoUninitialize()

# ---------------------------------------------------------------------------
# Обработчик событий watchdog
# ---------------------------------------------------------------------------

class RenameHandler(FileSystemEventHandler):

    def on_moved(self, event) -> None:
        if event.is_directory:
            return

        src = Path(event.src_path)
        dst = Path(event.dest_path)

        if not _in_watched(dst):
            return

        src_ext = src.suffix.lower()
        dst_ext = dst.suffix.lower()

        if src_ext == dst_ext:
            return

        # Игнорируем temp-файлы Office/Windows и наши собственные промежуточные файлы
        if src_ext == ".tmp" or ".__tmp__" in src.name or ".__tmp__" in dst.name:
            return

        # Если это служебное переименование самого скрипта — игнорируем
        if _consume_rollback(src, dst):
            return

        log.info("[Перехват] %s  ->  %s", src.name, dst.name)
        t = threading.Thread(target=_safe_convert, args=(src, dst), daemon=True)
        t.start()

# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

def _register_autostart() -> None:
    """
    Добавляет exe в автозапуск Windows (HKCU\\...\\Run).
    Срабатывает только при запуске из упакованного exe.
    Если запись уже существует и путь совпадает — ничего не делает.
    """
    if not IS_EXE:
        return

    import winreg

    exe_path = sys.executable          # полный путь к Consul.exe
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    app_name = "Consul"

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path,
                            access=winreg.KEY_SET_VALUE | winreg.KEY_READ) as key:
            # Проверяем, не устарела ли запись (exe мог быть перемещён)
            try:
                current, _ = winreg.QueryValueEx(key, app_name)
                if current == exe_path:
                    return          # уже актуально
            except FileNotFoundError:
                pass                # записи ещё нет — создадим

            winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, exe_path)
            log.info("[Автозапуск] Добавлен в реестр: %s", exe_path)
    except Exception as exc:
        log.warning("[Автозапуск] Не удалось зарегистрировать: %s", exc)


def main() -> None:
    global FFMPEG_PATH

    existing_dirs = [d for d in WATCHED_DIRS if d.exists()]
    if not existing_dirs:
        log.error("Ни одна из папок профиля не найдена. Выход.")
        sys.exit(1)

    # Регистрируем автозапуск (только для exe)
    _register_autostart()

    FFMPEG_PATH = _find_ffmpeg()
    if not FFMPEG_PATH:
        log.warning(
            "[Предупреждение] ffmpeg не найден — конвертация видео недоступна. "
            "Положите ffmpeg.exe рядом с программой для включения."
        )

    if not IS_EXE:
        log.info("=== Consul запущен (режим скрипта) ===")
        for d in sorted(existing_dirs):
            log.info("  Мониторинг: %s", d)
        log.info("  ffmpeg: %s", FFMPEG_PATH or "не найден")
        log.info("Ctrl+C для остановки\n")

    event_handler = RenameHandler()
    observer = Observer()

    for d in existing_dirs:
        observer.schedule(event_handler, str(d), recursive=True)

    observer.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        if not IS_EXE:
            log.info("Остановлен.")
    finally:
        observer.stop()
        observer.join()


if __name__ == "__main__":
    main()