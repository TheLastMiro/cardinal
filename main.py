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
import json
import requests
from pathlib import Path

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
from PIL import Image
import pillow_heif

# Регистрация поддержки HEIC
pillow_heif.register_heif_opener()

# ---------------------------------------------------------------------------
# Режим запуска: скрипт (тестирование) или упакованный exe
# ---------------------------------------------------------------------------
IS_EXE = getattr(sys, "frozen", False)
VERSION = "1.0.0"
UPDATE_JSON_URL = "https://raw.githubusercontent.com/TheLastMiro/cardinal/main/version.json"

# ---------------------------------------------------------------------------
# Логирование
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

IMAGE_FORMATS  = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff", ".ico", ".heic"}
IMAGE_SRC_PDF  = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff", ".heic"}
IMAGE_DST      = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff"}
OFFICE_FORMATS = {".docx", ".doc", ".xlsx", ".xls", ".pdf"}
WORD_FORMATS   = {".docx", ".doc"}
EXCEL_FORMATS  = {".xlsx", ".xls"}
VIDEO_FORMATS  = {".mp4", ".mkv", ".avi", ".mov"}
AUDIO_FORMATS  = {".mp3", ".wav", ".flac", ".ogg", ".aac", ".m4a"}

FFMPEG_PATH: str = "ffmpeg"

# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _parse_version(v_str):
    """Преобразует строку версии в кортеж чисел для сравнения."""
    try:
        return tuple(map(int, v_str.split(".")))
    except Exception:
        return (0, 0, 0)

def _find_ffmpeg() -> str:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "ffmpeg.exe")

    exe_dir = Path(sys.executable).parent
    candidates.append(exe_dir / "ffmpeg.exe")
    candidates.append(Path(__file__).parent / "ffmpeg.exe")

    for c in candidates:
        if c.exists():
            return str(c)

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
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(path, "rb"):
                break
        except (PermissionError, OSError):
            time.sleep(0.2)
    else:
        return False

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
            if stable_count >= 2:
                return True
        else:
            stable_count = 0
        prev_size = size
        time.sleep(0.3)

    return False

# ---------------------------------------------------------------------------
# Автообновление
# ---------------------------------------------------------------------------

def _check_for_updates():
    """Проверяет обновления в отдельном потоке."""
    if not IS_EXE:
        return

    # Пауза перед первой проверкой, чтобы система успела прогрузиться
    time.sleep(10)

    try:
        response = requests.get(UPDATE_JSON_URL, timeout=30)
        if response.status_code == 200:
            data = response.json()
            latest_version_str = data.get("version", "0.0.0")
            download_url = data.get("url")

            if _parse_version(latest_version_str) > _parse_version(VERSION):
                log.info(f"[Обновление] Найдена новая версия: {latest_version_str}")
                _perform_update(download_url)
    except Exception as e:
        log.error(f"[Обновление] Ошибка при проверке: {e}")


def _perform_update(url):
    """Скачивает обновление и запускает скрипт замены."""
    try:
        exe_path = Path(sys.executable).resolve()
        exe_dir = exe_path.parent
        update_exe = exe_dir / "Consul_update.exe"

        log.info("[Обновление] Скачивание новой версии...")
        response = requests.get(url, stream=True, timeout=60)
        if response.status_code == 200:
            with open(update_exe, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    f.write(chunk)

            log.info("[Обновление] Файл скачан. Подготовка к перезапуску...")

            bat_path = exe_dir / "update.bat"
            # Используем cd /d "%~dp0" для корректных путей и os._exit для закрытия процесса
            bat_content = f"""@echo off
timeout /t 3 /nobreak > nul
cd /d "%~dp0"
:retry
del /f /q "{exe_path.name}"
if exist "{exe_path.name}" (
    timeout /t 1 /nobreak > nul
    goto retry
)
ren "Consul_update.exe" "{exe_path.name}"
start "" "{exe_path.name}"
del "%~f0"
"""
            with open(bat_path, "w", encoding="cp1251") as f:
                f.write(bat_content)

            subprocess.Popen([str(bat_path)], shell=True, creationflags=subprocess.CREATE_NO_WINDOW)
            # Жесткий выход для разблокировки exe
            os._exit(0)
    except Exception as e:
        log.error(f"[Обновление] Ошибка при выполнении обновления: {e}")

# ---------------------------------------------------------------------------
# Модуль: Изображение -> Изображение
# ---------------------------------------------------------------------------

def _convert_inplace_image(dst: Path, src_ext: str, dst_ext: str) -> None:
    tmp = dst.with_name(dst.stem + ".__tmp__" + dst_ext)

    try:
        with Image.open(dst) as img:
            if dst_ext == ".ico":
                if img.mode not in ("RGBA", "RGB"):
                    img = img.convert("RGBA")
                ico_sizes = [s for s in (256, 128, 64, 48, 32, 16) if s <= min(img.size)]
                if not ico_sizes:
                    ico_sizes = [min(img.size)]
                img.save(tmp, format="ICO", sizes=[(s, s) for s in ico_sizes])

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

            else:
                if img.mode == "P":
                    img = img.convert("RGBA")
                img.save(tmp)

        tmp.replace(dst)
        log.info("[Успех] Изображение: *%s -> *%s  (%s)", src_ext, dst_ext, dst.name)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

# ---------------------------------------------------------------------------
# Модуль: Изображение -> PDF
# ---------------------------------------------------------------------------

def _convert_inplace_image_to_pdf(dst: Path, src_ext: str) -> None:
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
    import fitz

    pil_fmt_map = {
        ".jpg": "JPEG", ".jpeg": "JPEG",
        ".png": "PNG", ".bmp": "BMP",
        ".webp": "WEBP", ".tiff": "TIFF",
    }
    pil_fmt = pil_fmt_map.get(dst_ext, "PNG")
    needs_rgb = dst_ext in (".jpg", ".jpeg", ".bmp", ".tiff")

    RENDER_DPI = 300
    matrix = fitz.Matrix(RENDER_DPI / 72, RENDER_DPI / 72)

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

    if page_count == 1:
        tmp.replace(dst)
        log.info("[Успех] PDF -> изображение: %s", dst.name)
    else:
        dst.unlink()
        log.info("[Успех] PDF (%d стр.) -> изображения: %s_page*%s", page_count, stem, dst_ext)


def _save_pixmap(pix, path: Path, pil_fmt: str, needs_rgb: bool) -> None:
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
# Модуль: Офисные документы
# ---------------------------------------------------------------------------

_OFFICE_SUPPORTED: set[tuple[str, str]] = {
    (".docx", ".pdf"), (".doc", ".pdf"),
    (".xlsx", ".pdf"), (".xls", ".pdf"),
    (".docx", ".doc"), (".doc", ".docx"),
    (".xlsx", ".xls"), (".xls", ".xlsx"),
}


def _convert_inplace_office(dst: Path, src_ext: str, dst_ext: str) -> None:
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
    import win32com.client as win32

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
    import win32com.client as win32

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
    import win32com.client as win32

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
    import win32com.client as win32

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
    import win32com.client as win32
    import fitz

    restored = dst.with_suffix(src_ext)
    tmp_pdf  = dst.with_name(dst.stem + ".__tmp__.pdf")

    _register_rollback(dst, restored)
    _register_rollback(restored, dst)
    dst.rename(restored)

    try:
        if src_ext in WORD_FORMATS:
            word = win32.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            doc = None
            try:
                doc = word.Documents.Open(str(restored.resolve()), ReadOnly=True, AddToRecentFiles=False)
                doc.ExportAsFixedFormat(OutputFileName=str(tmp_pdf.resolve()), ExportFormat=17, OpenAfterExport=False, OptimizeFor=0)
            finally:
                if doc:
                    doc.Close(False)
                word.Quit()

        elif src_ext in EXCEL_FORMATS:
            excel = win32.DispatchEx("Excel.Application")
            excel.Visible = False
            excel.DisplayAlerts = False
            wb = None
            try:
                wb = excel.Workbooks.Open(str(restored.resolve()), ReadOnly=True, AddToMru=False)
                wb.ExportAsFixedFormat(Type=0, Filename=str(tmp_pdf.resolve()), Quality=0, IncludeDocProperties=True, IgnorePrintAreas=False, OpenAfterPublish=False)
            finally:
                if wb:
                    wb.Close(False)
                excel.Quit()

        pil_fmt_map = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".bmp": "BMP", ".webp": "WEBP", ".tiff": "TIFF"}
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
            else:
                parent, stem = dst.parent, dst.stem
                for i, page in enumerate(pdf, start=1):
                    pix      = page.get_pixmap(matrix=matrix, alpha=False)
                    out_path = parent / f"{stem}_page{i}{dst_ext}"
                    _save_pixmap(pix, out_path, pil_fmt, needs_rgb)
                dst.unlink(missing_ok=True)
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
        with _rollback_lock:
            _rollback_events.discard((dst, restored))
            _rollback_events.discard((restored, dst))

# ---------------------------------------------------------------------------
# Модуль: Видео (ffmpeg)
# ---------------------------------------------------------------------------

def _convert_inplace_video(dst: Path, src_ext: str, dst_ext: str) -> None:
    if not FFMPEG_PATH:
        raise RuntimeError("ffmpeg не найден.")

    restored = dst.with_suffix(src_ext)
    _register_rollback(dst, restored)
    _register_rollback(restored, dst)
    dst.rename(restored)

    try:
        if dst_ext == ".mkv":
            cmd = [FFMPEG_PATH, "-y", "-i", str(restored), "-c", "copy", str(dst)]
        else:
            cmd = [
                FFMPEG_PATH, "-y", "-i", str(restored),
                "-c:v", "libx264", "-preset", "slow", "-crf", "18",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)
            ]

        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg error: {result.stderr.decode(errors='replace')}")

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
# Модуль: Аудио (ffmpeg)
# ---------------------------------------------------------------------------

def _convert_inplace_audio(dst: Path, src_ext: str, dst_ext: str) -> None:
    if not FFMPEG_PATH:
        raise RuntimeError("ffmpeg не найден.")

    restored = dst.with_suffix(src_ext)
    _register_rollback(dst, restored)
    _register_rollback(restored, dst)
    dst.rename(restored)

    try:
        # -vn убирает видеопоток, если он был (например в mp4 -> mp3)
        cmd = [FFMPEG_PATH, "-y", "-i", str(restored), "-vn", str(dst)]

        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg error: {result.stderr.decode(errors='replace')}")

        restored.unlink(missing_ok=True)
        log.info("[Успех] Аудио: *%s -> *%s  (%s)", src_ext, dst_ext, dst.name)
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

    if src_ext in IMAGE_SRC_PDF and dst_ext == ".pdf":
        _convert_inplace_image_to_pdf(dst_path, src_ext)
        return

    if src_ext == ".pdf" and dst_ext in IMAGE_SRC_PDF:
        _convert_pdf_to_image(dst_path, dst_ext)
        return

    if src_ext in IMAGE_FORMATS and dst_ext in IMAGE_FORMATS:
        _convert_inplace_image(dst_path, src_ext, dst_ext)
        return

    if src_ext in (WORD_FORMATS | EXCEL_FORMATS) and dst_ext in IMAGE_DST:
        _convert_office_to_image(dst_path, src_ext, dst_ext)
        return

    if (src_ext in OFFICE_FORMATS and dst_ext in OFFICE_FORMATS
            and src_ext not in IMAGE_FORMATS and dst_ext not in IMAGE_FORMATS):
        _convert_inplace_office(dst_path, src_ext, dst_ext)
        return

    if src_ext in VIDEO_FORMATS and dst_ext in VIDEO_FORMATS:
        _convert_inplace_video(dst_path, src_ext, dst_ext)
        return

    if src_ext in (AUDIO_FORMATS | VIDEO_FORMATS) and dst_ext in AUDIO_FORMATS:
        _convert_inplace_audio(dst_path, src_ext, dst_ext)
        return

# ---------------------------------------------------------------------------
# Защита от откатных переименований
# ---------------------------------------------------------------------------
_rollback_events: set[tuple[Path, Path]] = set()
_rollback_lock   = threading.Lock()

def _register_rollback(src: Path, dst: Path) -> None:
    with _rollback_lock:
        _rollback_events.add((src, dst))

def _consume_rollback(src: Path, dst: Path) -> bool:
    with _rollback_lock:
        key = (src, dst)
        if key in _rollback_events:
            _rollback_events.discard(key)
            return True
    return False

# ---------------------------------------------------------------------------
# Обёртка
# ---------------------------------------------------------------------------

def _safe_convert(src_path: Path, dst_path: Path) -> None:
    import pythoncom
    pythoncom.CoInitialize()
    try:
        time.sleep(0.5)
        if not dst_path.exists():
            return
        if not _wait_for_file(dst_path):
            return
        try:
            dispatch(src_path, dst_path)
        except Exception as exc:
            log.error("[Ошибка] %s: %s", dst_path.name, exc)
    finally:
        pythoncom.CoUninitialize()

# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------

class RenameHandler(FileSystemEventHandler):
    def on_moved(self, event) -> None:
        if event.is_directory:
            return
        src, dst = Path(event.src_path), Path(event.dest_path)
        if not _in_watched(dst):
            return
        src_ext, dst_ext = src.suffix.lower(), dst.suffix.lower()
        if src_ext == dst_ext or src_ext == ".tmp" or ".__tmp__" in src.name or ".__tmp__" in dst.name:
            return
        if _consume_rollback(src, dst):
            return
        log.info("[Перехват] %s  ->  %s", src.name, dst.name)
        threading.Thread(target=_safe_convert, args=(src, dst), daemon=True).start()

# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

def main() -> None:
    global FFMPEG_PATH
    existing_dirs = [d for d in WATCHED_DIRS if d.exists()]
    if not existing_dirs:
        sys.exit(1)

    # Автообновление
    threading.Thread(target=_check_for_updates, daemon=True).start()

    FFMPEG_PATH = _find_ffmpeg()
    event_handler = RenameHandler()
    observer = Observer()
    for d in existing_dirs:
        observer.schedule(event_handler, str(d), recursive=True)
    observer.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        observer.stop()
        observer.join()

if __name__ == "__main__":
    main()
