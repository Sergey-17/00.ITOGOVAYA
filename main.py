import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable, List, Optional, Tuple, Union

from dotenv import load_dotenv
import numpy as np
from moviepy.audio.AudioClip import AudioClip
from moviepy.audio.fx import AudioLoop
from moviepy.audio.io.AudioFileClip import AudioFileClip
from moviepy import ImageClip, concatenate_videoclips
from moviepy.config import FFMPEG_BINARY
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from proglog import ProgressBarLogger
import tkinter as tk
from tkinter import filedialog
import customtkinter as ctk


load_dotenv()

WINDOW_STATE_FILE = Path(__file__).resolve().parent / "window_state.json"


def _read_window_state_file() -> dict:
    if not WINDOW_STATE_FILE.is_file():
        return {}
    try:
        data = json.loads(WINDOW_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def load_saved_window_geometry() -> Optional[str]:
    geo = _read_window_state_file().get("geometry")
    if isinstance(geo, str) and "x" in geo.strip():
        return geo.strip()
    return None


def apply_initial_window_geometry(root: ctk.CTk) -> None:
    """Сохранённые размеры или окно почти на всю высоту экрана."""
    saved = load_saved_window_geometry()
    if saved:
        root.geometry(saved)
        return
    root.update_idletasks()
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    w = min(1280, max(900, sw - 48))
    h = max(720, sh - 72)
    x = max(0, (sw - w) // 2)
    y = max(0, min(24, (sh - h) // 4))
    root.geometry(f"{w}x{h}+{x}+{y}")


class GenerationCancelled(Exception):
    """Пользователь нажал «Отмена» во время сборки видео."""


SUPPORTED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
SUPPORTED_AUDIO_EXTENSIONS = {".mp3", ".wav"}

VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920

# Превью в интерфейсе — строго как кадр 1080×1920 (ширина × высота)
COVER_PREVIEW_W = 200
COVER_PREVIEW_H = int(COVER_PREVIEW_W * VIDEO_HEIGHT / VIDEO_WIDTH)
PREVIEW_DISPLAY_W = 340
PREVIEW_DISPLAY_H = int(PREVIEW_DISPLAY_W * VIDEO_HEIGHT / VIDEO_WIDTH)
PREVIEW_SLIDESHOW_COUNT = 4
PREVIEW_SLIDESHOW_FADE_MS = 420
PREVIEW_SLIDESHOW_FADE_STEPS = 12
PREVIEW_SLIDESHOW_DELAY_MIN_S = 0.35
PREVIEW_SLIDESHOW_DELAY_MAX_S = 8.0
PREVIEW_SLIDESHOW_DELAY_DEFAULT_S = 2.5


def load_saved_preview_slideshow_delay_s() -> Optional[float]:
    """Интервал слайдшоу из window_state.json (если сохраняли при выходе)."""
    v = _read_window_state_file().get("preview_slideshow_delay_s")
    if isinstance(v, (int, float)):
        x = float(v)
        return max(
            PREVIEW_SLIDESHOW_DELAY_MIN_S,
            min(PREVIEW_SLIDESHOW_DELAY_MAX_S, x),
        )
    return None


def save_window_state(root: ctk.CTk, preview_slideshow_delay_s: float) -> None:
    """Геометрия окна и задержка слайдшоу — в window_state.json."""
    data = _read_window_state_file()
    data["geometry"] = root.geometry()
    d = float(preview_slideshow_delay_s)
    data["preview_slideshow_delay_s"] = max(
        PREVIEW_SLIDESHOW_DELAY_MIN_S,
        min(PREVIEW_SLIDESHOW_DELAY_MAX_S, d),
    )
    try:
        WINDOW_STATE_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


# Файл с таким именем (без учёта регистра, любое из .jpg/.jpeg/.png) не входит в слайдшоу,
# а после рендера встраивается в MP4 как обложка (attached picture).
COVER_IMAGE_STEM = "обложка"
CAPTION_FILENAME = "надпись.txt"
CAPTION_FONT_SIZE = 44


def list_immediate_subdirs(root: Path) -> List[Path]:
    if not root.exists() or not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def ready_subfolder_mp4_path(subdir: Path) -> Optional[Path]:
    """Готовый ролик в подпапке: файл с тем же именем, что и папка, + .mp4."""
    if not subdir.is_dir():
        return None
    p = subdir / f"{subdir.name}.mp4"
    return p if p.is_file() else None


def slideshow_image_paths(input_dir: Path) -> List[Path]:
    """Пути к кадрам слайдшоу; если обычных фото нет — одна обложка, если есть."""
    try:
        return list_images(input_dir)
    except FileNotFoundError:
        cover = find_cover_image(input_dir)
        return [cover] if cover is not None else []


def write_caption_file(input_dir: Path, text: str) -> None:
    """Сохраняет надпись; пустая строка — удаляет файл."""
    path = input_dir / CAPTION_FILENAME
    stripped = text.strip()
    if not stripped:
        path.unlink(missing_ok=True)
        return
    path.write_text(stripped + "\n", encoding="utf-8")


def _apply_dialog_icon(window: Union[tk.Tk, tk.Toplevel]) -> None:
    for icon_path in (Path("app.ico"), Path("icon.ico"), Path("assets/app.ico")):
        if icon_path.exists():
            try:
                window.iconbitmap(default=str(icon_path.resolve()))
            except Exception:
                pass
            return


def _restore_parent_window_appearance(parent: Union[tk.Tk, ctk.CTk]) -> None:
    """Сбрасывает прозрачность и фокус главного окна после закрытия CTkToplevel.

    На Windows CustomTkinter при смене DPI может временно выставлять -alpha;
    если окно закрыть в этот момент, главное окно иногда остаётся «тусклым».
    """
    try:
        parent.attributes("-alpha", 1.0)
    except tk.TclError:
        pass
    try:
        parent.lift()
        parent.focus_force()
    except tk.TclError:
        pass


def show_styled_alert(
    parent: Union[tk.Tk, ctk.CTk],
    title: str,
    message: str,
    kind: str = "success",
) -> None:
    """Модальное окно в стиле главного окна (customtkinter, те же цвета и типографика)."""
    dialog = ctk.CTkToplevel(parent)
    dialog.title(title)
    dialog.configure(fg_color="#0b1020")
    dialog.transient(parent)
    dialog.grab_set()
    dialog.resizable(False, False)
    _apply_dialog_icon(dialog)

    outer = ctk.CTkFrame(dialog, fg_color="#0f172a", corner_radius=0)
    outer.pack(fill="both", expand=True)

    card = ctk.CTkFrame(outer, fg_color="#111827", corner_radius=14)
    card.pack(fill="both", expand=True, padx=16, pady=16)

    if kind == "error":
        title_color = "#fca5a5"
        message_color = "#fecaca"
        button_fg = "#dc2626"
        button_hover = "#b91c1c"
    else:
        title_color = "#f8fafc"
        message_color = "#bfdbfe"
        button_fg = "#2563eb"
        button_hover = "#1d4ed8"

    ctk.CTkLabel(
        card,
        text=title,
        font=ctk.CTkFont(size=18, weight="bold"),
        text_color=title_color,
    ).pack(anchor="w", padx=20, pady=(18, 8))

    ctk.CTkLabel(
        card,
        text=message,
        font=ctk.CTkFont(size=13),
        text_color=message_color,
        wraplength=400,
        justify="left",
    ).pack(anchor="w", padx=20, pady=(0, 16))

    def close_dialog() -> None:
        try:
            dialog.grab_release()
        except tk.TclError:
            pass
        try:
            dialog.destroy()
        except tk.TclError:
            pass
        parent.after(0, lambda: _restore_parent_window_appearance(parent))
        parent.after(100, lambda: _restore_parent_window_appearance(parent))

    ctk.CTkButton(
        card,
        text="OK",
        width=140,
        height=38,
        command=close_dialog,
        fg_color=button_fg,
        hover_color=button_hover,
        font=ctk.CTkFont(size=14, weight="bold"),
    ).pack(pady=(0, 18))

    dialog.protocol("WM_DELETE_WINDOW", close_dialog)
    dialog.update_idletasks()
    px = parent.winfo_rootx()
    py = parent.winfo_rooty()
    pw = parent.winfo_width()
    ph = parent.winfo_height()
    dw = dialog.winfo_reqwidth()
    dh = dialog.winfo_reqheight()
    x = max(0, px + (pw - dw) // 2)
    y = max(0, py + (ph - dh) // 2)
    dialog.geometry(f"+{x}+{y}")


def open_file_in_os(file_path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(file_path))  # type: ignore[attr-defined]
        return
    if sys.platform == "darwin":
        subprocess.run(["open", str(file_path)], check=False)
        return
    subprocess.run(["xdg-open", str(file_path)], check=False)


def _cover_stem_matches(path: Path) -> bool:
    return path.stem.casefold() == COVER_IMAGE_STEM.casefold()


def find_cover_image(input_dir: Path) -> Optional[Path]:
    if not input_dir.exists() or not input_dir.is_dir():
        return None
    matches = sorted(
        p
        for p in input_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
        and _cover_stem_matches(p)
    )
    return matches[0] if matches else None


def list_images(input_dir: Path) -> List[Path]:
    if not input_dir.exists() or not input_dir.is_dir():
        raise FileNotFoundError(f"Папка не найдена: {input_dir}")
    image_paths = sorted(
        [
            p
            for p in input_dir.iterdir()
            if p.is_file()
            and p.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
            and not _cover_stem_matches(p)
        ]
    )
    if not image_paths:
        raise FileNotFoundError("В папке нет изображений .jpg/.png (кроме обложки)")
    return image_paths


def embed_mp4_attached_cover(mp4_path: Path, cover_jpg_path: Path) -> None:
    """Добавляет JPEG как второй видеопоток с disposition attached_pic (обложка MP4)."""
    ffmpeg_exe = FFMPEG_BINARY
    if ffmpeg_exe == "unset":
        raise RuntimeError(
            "FFmpeg не найден. Укажите полный путь в переменной окружения FFMPEG_BINARY "
            "(см. EnvExample.txt) или установите пакет imageio-ffmpeg."
        )
    fd, tmp_name = tempfile.mkstemp(suffix=".mp4", dir=str(mp4_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(mp4_path),
            "-i",
            str(cover_jpg_path),
            "-map",
            "0",
            "-map",
            "1",
            "-c",
            "copy",
            "-c:v:1",
            "mjpeg",
            "-disposition:v:1",
            "attached_pic",
            str(tmp_path),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Не удалось запустить FFmpeg по пути «{ffmpeg_exe}». "
                "Задайте FFMPEG_BINARY в .env (полный путь к ffmpeg.exe) или установите FFmpeg."
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            if not detail:
                detail = f"код выхода {result.returncode}"
            raise RuntimeError(f"FFmpeg не смог встроить обложку: {detail}")
        os.replace(tmp_path, mp4_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def list_audio_files(input_dir: Path) -> List[Path]:
    if not input_dir.exists() or not input_dir.is_dir():
        return []
    return sorted(
        [
            p
            for p in input_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS
        ]
    )


def resolve_audio_sources(
    input_dir: Path,
    *,
    fixed_audio_path: Optional[Path],
    gui_audio_path: Optional[Path],
    on_folder_auto_audio: Optional[Callable[[Path], None]] = None,
) -> Tuple[Optional[Path], bool]:
    if fixed_audio_path is not None:
        audio_path = fixed_audio_path
        if not audio_path.is_file():
            raise FileNotFoundError(f"Аудиофайл не найден: {audio_path}")
        if audio_path.suffix.lower() not in SUPPORTED_AUDIO_EXTENSIONS:
            raise ValueError(f"Неподдерживаемый формат аудио: {audio_path}")
        return audio_path, True

    g = gui_audio_path
    if (
        g is not None
        and str(g).strip() != ""
        and g.is_file()
        and g.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS
    ):
        return g.resolve(), True

    candidates = list_audio_files(input_dir)
    if candidates:
        chosen = candidates[0]
        if on_folder_auto_audio is not None:
            on_folder_auto_audio(chosen)
        return chosen, True
    return None, False


def load_caption_text(input_dir: Path) -> Optional[str]:
    path = input_dir / CAPTION_FILENAME
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    text = raw.strip()
    return text if text else None


def _load_caption_font(size: int = CAPTION_FONT_SIZE) -> ImageFont.ImageFont:
    """Windows: arial.ttf или segoeui.ttf из каталога Fonts; иначе шрифт по умолчанию PIL."""
    font_dirs: List[Path] = []
    windir = os.environ.get("WINDIR")
    if windir:
        font_dirs.append(Path(windir) / "Fonts")
    if sys.platform == "win32":
        font_dirs.append(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts")
    for font_dir in font_dirs:
        for name in ("arial.ttf", "segoeui.ttf"):
            path = font_dir / name
            if path.is_file():
                try:
                    return ImageFont.truetype(str(path), size=size)
                except OSError:
                    continue
    return ImageFont.load_default()


def _wrap_caption_lines_by_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> List[str]:
    """Перенос по словам, чтобы строки не шире max_width (в пикселях)."""
    lines: List[str] = []
    for paragraph in text.splitlines():
        if not paragraph:
            lines.append("")
            continue
        words = paragraph.split()
        current: List[str] = []
        for word in words:
            trial = " ".join(current + [word])
            bbox = draw.textbbox((0, 0), trial, font=font)
            tw = bbox[2] - bbox[0]
            if tw <= max_width:
                current.append(word)
            else:
                if current:
                    lines.append(" ".join(current))
                    current = [word]
                else:
                    lines.append(word)
        if current:
            lines.append(" ".join(current))
    return lines if lines else [""]


def draw_caption_bottom_right(image: Image.Image, text: str) -> Image.Image:
    """Надпись справа, по вертикали — между серединой кадра и низом (нижний край блока посередине этой зоны)."""
    img = image.copy()
    draw = ImageDraw.Draw(img)
    font = _load_caption_font(CAPTION_FONT_SIZE)
    margin = 24
    line_gap = 8
    max_text_width = max(80, img.width - 2 * margin)

    lines = _wrap_caption_lines_by_width(draw, text, font, max_text_width)

    measured: List[Tuple[str, int, int]] = []
    for line in lines:
        sample = line if line else " "
        bbox = draw.textbbox((0, 0), sample, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        measured.append((line, w, h))

    total_h = sum(h for _, _, h in measured) + line_gap * max(0, len(measured) - 1)
    mid_y = img.height // 2
    bottom_y = img.height - margin
    anchor_bottom = (mid_y + bottom_y) // 2
    y = anchor_bottom - total_h
    y = max(margin, y)
    for line, w, h in measured:
        x = img.width - margin - w
        draw.text(
            (x, y),
            line,
            font=font,
            fill=(255, 255, 255),
            stroke_width=2,
            stroke_fill=(0, 0, 0),
        )
        y += h + line_gap
    return img


def build_vertical_frame(
    image_path: Path,
    width: int,
    height: int,
    bg_mode: str,
    bg_color: Tuple[int, int, int],
) -> Image.Image:
    with Image.open(image_path) as source_image:
        source = source_image.convert("RGB")

    if bg_mode == "blur":
        background = source.resize((width, height), Image.Resampling.LANCZOS)
        background = background.filter(ImageFilter.GaussianBlur(radius=20))
    else:
        background = Image.new("RGB", (width, height), color=bg_color)

    fit_ratio = min(width / source.width, height / source.height)
    fit_w = max(1, int(source.width * fit_ratio))
    fit_h = max(1, int(source.height * fit_ratio))

    foreground = source.resize((fit_w, fit_h), Image.Resampling.LANCZOS)

    x = (width - fit_w) // 2
    y = (height - fit_h) // 2
    background.paste(foreground, (x, y))
    return background


def adapt_audio_to_duration(audio_clip: AudioFileClip, target_duration: float) -> AudioClip:
    if audio_clip.duration >= target_duration:
        return audio_clip.subclipped(0, target_duration)
    return audio_clip.with_effects([AudioLoop(duration=target_duration)])


def resolve_background_mode(mode: str) -> Tuple[str, Tuple[int, int, int]]:
    m = (mode or "black").strip().lower()
    if m == "white":
        return "white", (255, 255, 255)
    if m == "black":
        return "black", (0, 0, 0)
    if m == "blur":
        return "blur", (0, 0, 0)
    return "black", (0, 0, 0)


def background_mode_from_env() -> Tuple[str, Tuple[int, int, int]]:
    raw = os.getenv("BACKGROUND_MODE", "black").strip().lower()
    if raw not in {"black", "white", "blur"}:
        raw = "black"
    return resolve_background_mode(raw)


class TkProgressLogger(ProgressBarLogger):
    def __init__(self, on_progress, cancel_check=None):
        super().__init__()
        self.on_progress = on_progress
        self.cancel_check = cancel_check

    def bars_callback(self, bar, attr, value, old_value=None):
        if self.cancel_check and self.cancel_check():
            raise GenerationCancelled()
        if attr != "index":
            return
        bar_data = self.bars.get(bar, {})
        total = max(1, int(bar_data.get("total", 1)))
        current = int(value)
        percent = max(0.0, min(100.0, (current / total) * 100))
        self.on_progress(percent)

    def message(self, s):  # noqa: D401
        _ = s


def generate_vertical_video_mp4(
    input_dir: Path,
    output_name: str,
    frame_duration: float,
    fps: int,
    *,
    progress_base: float,
    progress_span: float,
    bg_mode: str,
    bg_color: Tuple[int, int, int],
    audio_path: Optional[Path],
    has_audio: bool,
    on_status: Callable[[str], None],
    on_progress_percent: Callable[[float], None],
    cancel_check: Callable[[], bool],
) -> Path:
    def pg(value: float) -> None:
        v = max(0.0, min(100.0, value))
        on_progress_percent((progress_base + (v / 100.0) * progress_span) * 100.0)

    def check() -> None:
        if cancel_check():
            raise GenerationCancelled()

    output_path = input_dir / output_name
    width = VIDEO_WIDTH
    height = VIDEO_HEIGHT

    check()
    caption_text = load_caption_text(input_dir)
    cover_source = find_cover_image(input_dir)
    image_paths = list_images(input_dir)
    if cover_source is not None:
        on_status(f"Найдена обложка: {cover_source.name} (не входит в слайдшоу)")

    image_clips: List[ImageClip] = []
    video: ImageClip | None = None
    try:
        on_status("Подготовка кадров...")
        for idx, img_path in enumerate(image_paths, start=1):
            check()
            prepared_image = build_vertical_frame(
                image_path=img_path,
                width=width,
                height=height,
                bg_mode=bg_mode,
                bg_color=bg_color,
            )
            if caption_text is not None:
                prepared_image = draw_caption_bottom_right(prepared_image, caption_text)
            clip = ImageClip(np.array(prepared_image)).with_duration(frame_duration)
            image_clips.append(clip)
            prep_progress = (idx / len(image_paths)) * 35.0
            pg(prep_progress)

        check()
        on_status("Сборка видео...")
        video = concatenate_videoclips(image_clips, method="compose")

        logger = TkProgressLogger(
            on_progress=lambda p: pg(35.0 + (p * 0.65)),
            cancel_check=cancel_check,
        )
        on_status("Экспорт mp4...")
        if has_audio and audio_path is not None:
            on_status("Подготовка аудио...")
            with AudioFileClip(str(audio_path)) as source_audio:
                final_audio = adapt_audio_to_duration(source_audio, video.duration)
                video = video.with_audio(final_audio)
                video.write_videofile(
                    str(output_path),
                    codec="libx264",
                    audio_codec="aac",
                    fps=fps,
                    logger=logger,
                )
        else:
            on_status("Аудио не найдено — экспорт без звука.")
            video.write_videofile(
                str(output_path),
                codec="libx264",
                audio=False,
                fps=fps,
                logger=logger,
            )

        check()
        if cover_source is not None:
            pg(97.0)
            on_status("Подготовка обложки 1080×1920...")
            prepared_cover = build_vertical_frame(
                image_path=cover_source,
                width=width,
                height=height,
                bg_mode=bg_mode,
                bg_color=bg_color,
            )
            if caption_text is not None:
                prepared_cover = draw_caption_bottom_right(prepared_cover, caption_text)
            cover_fd, cover_tmp = tempfile.mkstemp(suffix=".jpg", dir=str(output_path.parent))
            os.close(cover_fd)
            cover_jpg_path = Path(cover_tmp)
            try:
                prepared_cover.save(cover_jpg_path, format="JPEG", quality=92)
                on_status("Встраивание обложки в mp4 (ffmpeg)...")
                embed_mp4_attached_cover(output_path, cover_jpg_path)
            finally:
                cover_jpg_path.unlink(missing_ok=True)
            pg(100.0)

        on_status(f"Готово: {output_path.name}")
        return output_path
    finally:
        for clip in image_clips:
            try:
                clip.close()
            except Exception:
                pass
        if video is not None:
            try:
                video.close()
            except Exception:
                pass


class VerticalVideoMakerApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        self.root.title("Vertical Video Maker")
        self.root.minsize(880, 640)

        self.input_dir_var = tk.StringVar(value=os.getenv("INPUT_DIR", "my_films"))
        self.audio_path_var = tk.StringVar(value=os.getenv("AUDIO_FILE", ""))
        self.output_name_var = tk.StringVar(
            value=Path(os.getenv("OUTPUT_FILE", "output.mp4")).name
        )
        self.duration_var = tk.StringVar(value=os.getenv("FRAME_DURATION", "4"))
        self.fps_var = tk.StringVar(value=os.getenv("FPS", "30"))
        _bg_mode_raw = os.getenv("BACKGROUND_MODE", "black").strip().lower()
        if _bg_mode_raw not in {"black", "white", "blur"}:
            _bg_mode_raw = "black"
        self.bg_mode_var = tk.StringVar(value=_bg_mode_raw)
        self.preview_after_render_var = tk.BooleanVar(
            value=os.getenv("PREVIEW_AFTER_RENDER", "0").strip() == "1"
        )
        self.appearance_mode_var = tk.StringVar(
            value=os.getenv("APPEARANCE_MODE", "dark").strip().lower()
        )
        self.nested_folders_var = tk.BooleanVar(value=False)

        self.progress_var = tk.DoubleVar(value=0.0)
        self.status_var = tk.StringVar(value="Готово к генерации.")
        self.is_running = False
        self._cancel_requested = False
        self._last_run_cancelled = False
        self.input_widgets = []
        self.cover_preview_ref = None
        self.video_preview_ref = None
        self._current_subdir: Optional[Path] = None
        self._subfolder_entries: List[Tuple[Path, ctk.CTkButton]] = []
        self._caption_load_silent = False
        self._input_trace_after_id: Optional[str] = None
        self._window_resize_after_id: Optional[str] = None
        self._preview_container_resize_after_id: Optional[str] = None
        self._last_video_thumb_dims: Optional[Tuple[int, int]] = None
        self._current_preview_filename: Optional[str] = None
        self._slideshow_after_id: Optional[str] = None
        self._slideshow_token = 0
        self._slideshow_paths: List[Path] = []
        self._slideshow_index = 0
        self._slideshow_sub: Optional[Path] = None
        self._caption_committed: str = ""
        self._slideshow_fade_after_id: Optional[str] = None
        self._slideshow_paused: bool = False
        self._slideshow_last_thumb_pil: Optional[Image.Image] = None
        _d0 = PREVIEW_SLIDESHOW_DELAY_DEFAULT_S
        _delay_raw = os.getenv("PREVIEW_SLIDESHOW_DELAY_S", "").strip()
        if _delay_raw:
            try:
                _d0 = float(_delay_raw)
            except ValueError:
                pass
        _saved_delay = load_saved_preview_slideshow_delay_s()
        if _saved_delay is not None:
            _d0 = _saved_delay
        _d0 = max(
            PREVIEW_SLIDESHOW_DELAY_MIN_S,
            min(PREVIEW_SLIDESHOW_DELAY_MAX_S, _d0),
        )
        self.preview_slideshow_delay_var = tk.DoubleVar(value=_d0)

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self.root.bind("<Configure>", self._on_root_configure)

        self._build_ui()
        self._set_window_icon()
        self._refresh_subfolder_list()
        self.root.after(200, self._startup_check_subfolders)
        self.root.after(300, self._update_window_size_title)

    def _build_ui(self) -> None:
        if self.appearance_mode_var.get() not in {"dark", "light"}:
            self.appearance_mode_var.set("dark")
        ctk.set_appearance_mode(self.appearance_mode_var.get())
        ctk.set_default_color_theme("blue")
        self.root.configure(fg_color="#0b1020")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        wrapper = ctk.CTkFrame(self.root, fg_color="#0f172a", corner_radius=0)
        wrapper.grid(row=0, column=0, sticky="nsew")
        wrapper.columnconfigure(0, weight=1)
        wrapper.rowconfigure(3, weight=1)

        title = ctk.CTkLabel(
            wrapper,
            text="Vertical Video Maker",
            font=ctk.CTkFont(size=28, weight="bold"),
            text_color="#f8fafc",
        )
        title.grid(row=0, column=0, sticky="w", padx=20, pady=(16, 4))
        subtitle = ctk.CTkLabel(
            wrapper,
            text="Создание вертикальных видео (1080 х 1920) из изображений и музыки",
            font=ctk.CTkFont(size=13),
            text_color="#93c5fd",
        )
        subtitle.grid(row=1, column=0, sticky="w", padx=20, pady=(0, 10))

        top_controls = ctk.CTkFrame(wrapper, fg_color="transparent")
        top_controls.grid(row=0, column=0, sticky="e", padx=20, pady=(16, 0))
        ctk.CTkLabel(top_controls, text="Тема", text_color="#93c5fd").grid(
            row=0, column=0, padx=(0, 8)
        )
        self.theme_switch = ctk.CTkSegmentedButton(
            top_controls,
            values=["dark", "light"],
            variable=self.appearance_mode_var,
            command=self.on_theme_change,
            width=140,
            state="disabled",
        )
        self.theme_switch.grid(row=0, column=1)

        source_card = ctk.CTkFrame(wrapper, corner_radius=14, fg_color="#111827")
        source_card.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 10))
        source_card.columnconfigure(1, weight=1)

        ctk.CTkLabel(source_card, text="Источник", font=ctk.CTkFont(size=16, weight="bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=14, pady=(12, 6)
        )
        ctk.CTkLabel(
            source_card,
            text="Папка с подпапками (каждая подпапка — кадры и аудио для своего видео)",
            font=ctk.CTkFont(size=12),
            text_color="#93c5fd",
        ).grid(row=1, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 8))

        input_entry = ctk.CTkEntry(source_card, textvariable=self.input_dir_var, height=34)
        input_entry.grid(row=2, column=1, sticky="ew", padx=8, pady=(0, 12))
        input_btn = ctk.CTkButton(source_card, text="Изменить", width=120, command=self.pick_input_dir)
        input_btn.grid(row=2, column=2, sticky="e", padx=(0, 14), pady=(0, 12))
        ctk.CTkLabel(source_card, text="Путь").grid(row=2, column=0, sticky="w", padx=14, pady=(0, 12))
        input_entry.bind("<Return>", lambda _e: self._refresh_subfolder_list())
        self.input_dir_var.trace_add("write", self._schedule_source_dir_refresh)

        content_frame = ctk.CTkFrame(wrapper, fg_color="transparent")
        content_frame.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 10))
        content_frame.columnconfigure(0, weight=1)
        content_frame.columnconfigure(1, weight=1)
        content_frame.rowconfigure(0, weight=1)

        left_zone = ctk.CTkFrame(content_frame, fg_color="transparent")
        left_zone.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        left_zone.columnconfigure(0, weight=1)
        left_zone.rowconfigure(0, weight=1)

        main_top = ctk.CTkFrame(left_zone, fg_color="transparent")
        main_top.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
        main_top.columnconfigure(0, minsize=200)
        main_top.columnconfigure(1, weight=1)
        main_top.rowconfigure(0, weight=1)

        sub_col = ctk.CTkFrame(main_top, corner_radius=14, fg_color="#111827")
        sub_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=0)
        ctk.CTkLabel(sub_col, text="Подпапки", font=ctk.CTkFont(size=14, weight="bold")).pack(
            anchor="w", padx=12, pady=(12, 6)
        )
        self.subfolder_scroll = ctk.CTkScrollableFrame(sub_col, fg_color="transparent", width=200)
        self.subfolder_scroll.pack(fill="both", expand=True, padx=8, pady=(0, 12))

        center_col = ctk.CTkFrame(main_top, corner_radius=14, fg_color="#111827")
        center_col.grid(row=0, column=1, sticky="nsew", padx=8, pady=0)
        center_col.columnconfigure(0, weight=1)

        ctk.CTkLabel(center_col, text="Обложка", font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=0, column=0, sticky="w", padx=14, pady=(12, 4)
        )
        self.cover_preview_label = ctk.CTkLabel(
            center_col,
            text="Нет файла обложки",
            width=COVER_PREVIEW_W,
            height=COVER_PREVIEW_H,
            fg_color="#0b1222",
            corner_radius=8,
        )
        self.cover_preview_label.grid(row=1, column=0, padx=14, pady=(0, 8))

        self._audio_label_font_ok = ctk.CTkFont(size=13)
        self._audio_label_font_alert = ctk.CTkFont(size=15, weight="bold")
        self.audio_info_label = ctk.CTkLabel(
            center_col,
            text="Аудиофайл (mp3/wav): —",
            text_color="#93c5fd",
            font=self._audio_label_font_ok,
            anchor="w",
            justify="left",
            wraplength=340,
        )
        self.audio_info_label.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 8))

        ctk.CTkLabel(center_col, text="Надпись", font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=3, column=0, sticky="w", padx=14, pady=(4, 4)
        )
        self.caption_textbox = ctk.CTkTextbox(
            center_col,
            height=120,
            corner_radius=8,
            fg_color="#0b1222",
            text_color="#e2e8f0",
            font=ctk.CTkFont(size=13),
        )
        self.caption_textbox.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 6))
        self.caption_textbox._textbox.bind(
            "<<Modified>>", self._on_caption_text_modified
        )

        self.caption_commit_row = ctk.CTkFrame(center_col, fg_color="transparent")
        self.caption_commit_row.grid(row=5, column=0, sticky="ew", padx=14, pady=(0, 14))
        self.caption_commit_row.columnconfigure(0, weight=1)
        self.caption_commit_row.columnconfigure(1, weight=1)
        self.caption_ok_button = ctk.CTkButton(
            self.caption_commit_row,
            text="Ок",
            height=30,
            font=ctk.CTkFont(size=13),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=self._on_caption_commit_ok,
        )
        self.caption_ok_button.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        self.caption_cancel_button = ctk.CTkButton(
            self.caption_commit_row,
            text="Отмена",
            height=30,
            font=ctk.CTkFont(size=13),
            fg_color="#475569",
            hover_color="#64748b",
            command=self._on_caption_commit_cancel,
        )
        self.caption_cancel_button.grid(row=0, column=1, padx=(4, 0), sticky="ew")
        self.caption_commit_row.grid_remove()
        self.caption_ok_button.configure(state="disabled")
        self.caption_cancel_button.configure(state="disabled")

        right_col = ctk.CTkFrame(content_frame, corner_radius=14, fg_color="#111827")
        right_col.grid(row=0, column=1, sticky="nsew", padx=(14, 0), pady=0)
        right_col.columnconfigure(0, weight=1)
        right_col.rowconfigure(1, weight=1)

        self.video_preview_header = ctk.CTkLabel(
            right_col,
            text="Превью 4 картинок",
            font=ctk.CTkFont(size=14, weight="bold"),
            anchor="w",
        )
        self.video_preview_header.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))

        self.preview_container = ctk.CTkFrame(right_col, fg_color="#0b1222", corner_radius=8)
        self.preview_container.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self.preview_container.rowconfigure(0, weight=1)
        self.preview_container.columnconfigure(0, weight=1)
        self.preview_container.bind("<Configure>", self._on_preview_container_configure)

        self.video_preview_label = ctk.CTkLabel(
            self.preview_container,
            text="Нет изображений",
            fg_color="transparent",
        )
        self.video_preview_label.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)

        slideshow_controls = ctk.CTkFrame(right_col, fg_color="transparent")
        slideshow_controls.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 6))
        slideshow_controls.columnconfigure(1, weight=1)
        ctk.CTkLabel(
            slideshow_controls, text="Интервал, с", font=ctk.CTkFont(size=12)
        ).grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.preview_delay_slider = ctk.CTkSlider(
            slideshow_controls,
            from_=PREVIEW_SLIDESHOW_DELAY_MIN_S,
            to=PREVIEW_SLIDESHOW_DELAY_MAX_S,
            variable=self.preview_slideshow_delay_var,
            command=self._on_preview_slideshow_delay_slide,
            height=16,
        )
        self.preview_delay_slider.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.preview_delay_value_label = ctk.CTkLabel(
            slideshow_controls,
            text=self._format_preview_delay_label(),
            width=56,
            font=ctk.CTkFont(size=12),
            anchor="e",
        )
        self.preview_delay_value_label.grid(row=0, column=2, sticky="e")

        self.slideshow_toggle_button = ctk.CTkButton(
            right_col,
            text="Остановка",
            height=32,
            font=ctk.CTkFont(size=13),
            fg_color="#1e3a5f",
            hover_color="#2563eb",
            command=self._on_slideshow_pause_toggle,
        )
        self.slideshow_toggle_button.grid(
            row=3, column=0, sticky="ew", padx=14, pady=(0, 6)
        )

        self.quick_view_button = ctk.CTkButton(
            right_col,
            text="Просмотр ролика",
            height=34,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color="#334155",
            hover_color="#475569",
            command=self.quick_view_video,
            state="disabled",
        )
        self.quick_view_button.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 14))

        params_card = ctk.CTkFrame(left_zone, corner_radius=14, fg_color="#111827")
        params_card.grid(row=1, column=0, sticky="ew", pady=(0, 0))
        params_card.columnconfigure(0, weight=1)
        params_card.columnconfigure(1, weight=1)

        params_left = ctk.CTkFrame(params_card, fg_color="transparent")
        params_left.grid(row=0, column=0, sticky="ew", padx=(0, 8), pady=0)
        params_left.columnconfigure(1, weight=1)

        ctk.CTkFrame(params_card, fg_color="transparent").grid(
            row=0, column=1, sticky="nsew", padx=0, pady=0
        )

        ctk.CTkLabel(params_left, text="Параметры", font=ctk.CTkFont(size=16, weight="bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(12, 8)
        )

        ctk.CTkLabel(params_left, text="Длительность кадра (сек)").grid(
            row=1, column=0, sticky="w", padx=14, pady=6
        )
        duration_entry = ctk.CTkEntry(params_left, textvariable=self.duration_var, height=34)
        duration_entry.grid(row=1, column=1, sticky="ew", padx=(8, 14), pady=6)

        ctk.CTkLabel(params_left, text="FPS (24-60)").grid(row=2, column=0, sticky="w", padx=14, pady=6)
        fps_entry = ctk.CTkEntry(params_left, textvariable=self.fps_var, height=34)
        fps_entry.grid(row=2, column=1, sticky="ew", padx=(8, 14), pady=6)

        ctk.CTkLabel(params_left, text="Фон").grid(row=3, column=0, sticky="w", padx=14, pady=(6, 12))
        bg_menu = ctk.CTkComboBox(
            params_left,
            values=["black", "white", "blur"],
            variable=self.bg_mode_var,
            state="readonly",
            height=34,
            command=self._on_background_mode_changed,
        )
        bg_menu.grid(row=3, column=1, sticky="ew", padx=(8, 14), pady=(6, 12))

        footer_card = ctk.CTkFrame(wrapper, corner_radius=14, fg_color="#111827")
        footer_card.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 16))
        footer_card.columnconfigure(0, weight=1)

        self.progress_bar = ctk.CTkProgressBar(footer_card, height=14)
        self.progress_bar.set(0)
        self.progress_bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))

        status_label = ctk.CTkLabel(
            footer_card,
            textvariable=self.status_var,
            text_color="#bfdbfe",
            anchor="w",
        )
        status_label.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))

        self.nested_folders_checkbox = ctk.CTkCheckBox(
            footer_card,
            text="Генерировать вложенные папки",
            variable=self.nested_folders_var,
        )
        self.nested_folders_checkbox.grid(row=2, column=0, sticky="w", padx=14, pady=(0, 8))

        preview_checkbox = ctk.CTkCheckBox(
            footer_card,
            text="Запустить просмотр после генерации",
            variable=self.preview_after_render_var,
        )
        preview_checkbox.grid(row=3, column=0, sticky="w", padx=14, pady=(0, 12))

        btn_row = ctk.CTkFrame(footer_card, fg_color="transparent")
        btn_row.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 14))
        btn_row.columnconfigure(0, weight=1)

        self.start_button = ctk.CTkButton(
            btn_row,
            text="Сгенерировать видео",
            height=40,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=self._on_generate_or_cancel,
        )
        self.start_button.grid(row=0, column=0, sticky="ew")

        self.input_widgets = [
            input_entry,
            input_btn,
            duration_entry,
            fps_entry,
            bg_menu,
            self.preview_delay_slider,
            self.slideshow_toggle_button,
            self.quick_view_button,
            self.caption_ok_button,
            self.caption_cancel_button,
            self.nested_folders_checkbox,
            preview_checkbox,
        ]

        self._init_nested_folders_checkbox()

    def _on_window_close(self) -> None:
        try:
            save_window_state(
                self.root, float(self.preview_slideshow_delay_var.get())
            )
        finally:
            self.root.destroy()

    def _on_root_configure(self, event: tk.Event) -> None:
        try:
            top = self.root.winfo_toplevel()
        except tk.TclError:
            return
        if event.widget != top:
            return
        if self._window_resize_after_id is not None:
            try:
                self.root.after_cancel(self._window_resize_after_id)
            except Exception:
                pass
        self._window_resize_after_id = self.root.after(100, self._update_window_size_title)

    def _update_window_size_title(self) -> None:
        self._window_resize_after_id = None
        try:
            w = self.root.winfo_width()
            h = self.root.winfo_height()
        except tk.TclError:
            return
        if w < 10 or h < 10:
            return
        fn = self._current_preview_filename
        if fn:
            title = f"Превью 4 картинок — {fn} — окно {w}×{h} px"
        else:
            title = f"Превью 4 картинок — окно {w}×{h} px"
        self.video_preview_header.configure(text=title)

    def _startup_check_subfolders(self) -> None:
        root = Path(self.input_dir_var.get().strip())
        if not root.is_dir():
            return
        if list_immediate_subdirs(root):
            return
        show_styled_alert(
            self.root,
            "Нет подпапок",
            f"В папке «{root}» нет вложенных папок.\n"
            "Список подпапок пуст. Добавьте каталоги с материалами или выберите другую папку "
            "в разделе «Источник».",
            "error",
        )

    def _video_preview_thumb_bounds(self) -> Tuple[int, int]:
        self.root.update_idletasks()
        try:
            w = self.preview_container.winfo_width()
            h = self.preview_container.winfo_height()
        except tk.TclError:
            return (PREVIEW_DISPLAY_W, PREVIEW_DISPLAY_H)
        w = max(60, w - 8)
        h = max(PREVIEW_DISPLAY_H // 4, h - 8)
        tw = min(w, int(h * VIDEO_WIDTH / VIDEO_HEIGHT))
        th = int(tw * VIDEO_HEIGHT / VIDEO_WIDTH)
        if th > h:
            th = h
            tw = max(40, int(th * VIDEO_WIDTH / VIDEO_HEIGHT))
        return max(40, tw), max(71, th)

    def _on_preview_container_configure(self, event: tk.Event) -> None:
        if event.widget is not self.preview_container:
            return
        if self._preview_container_resize_after_id is not None:
            try:
                self.root.after_cancel(self._preview_container_resize_after_id)
            except Exception:
                pass
        self._preview_container_resize_after_id = self.root.after(
            150, self._rescale_slideshow_thumb
        )

    def _rescale_slideshow_thumb(self) -> None:
        self._preview_container_resize_after_id = None
        if not self._slideshow_paths or self._slideshow_sub is None:
            return
        tw, th = self._video_preview_thumb_bounds()
        if tw < 40 or th < 40:
            return
        prev = self._last_video_thumb_dims
        if prev is not None and abs(prev[0] - tw) < 6 and abs(prev[1] - th) < 6:
            return
        self._cancel_slideshow_timer()
        tok = self._slideshow_token
        n = len(self._slideshow_paths)
        idx = self._slideshow_index % n
        self._render_slideshow_frame(self._slideshow_paths[idx], idx + 1, n)
        if self._slideshow_last_thumb_pil is not None and not self._slideshow_paused:
            self._schedule_next_slideshow_step(tok)

    def _init_nested_folders_checkbox(self) -> None:
        self.nested_folders_var.set(False)
        self._update_nested_checkbox_enabled_state()

    def _update_nested_checkbox_enabled_state(self) -> None:
        root = Path(self.input_dir_var.get().strip())
        if list_immediate_subdirs(root):
            self.nested_folders_checkbox.configure(state="normal")
        else:
            self.nested_folders_var.set(False)
            self.nested_folders_checkbox.configure(state="disabled")

    def _schedule_source_dir_refresh(self, *_args: object) -> None:
        if self._input_trace_after_id is not None:
            try:
                self.root.after_cancel(self._input_trace_after_id)
            except Exception:
                pass
        self._input_trace_after_id = self.root.after(450, self._debounced_source_refresh)

    def _debounced_source_refresh(self) -> None:
        self._input_trace_after_id = None
        self._refresh_subfolder_list()

    def _save_caption_for_subfolder(self, subdir: Optional[Path]) -> None:
        if subdir is None or not subdir.is_dir():
            return
        raw = self.caption_textbox.get("1.0", "end")
        try:
            write_caption_file(subdir, raw)
        except OSError:
            pass

    def _caption_ui_normalized(self) -> str:
        return self.caption_textbox.get("1.0", "end").strip()

    def _caption_is_dirty(self) -> bool:
        if not self._current_subdir:
            return False
        return self._caption_ui_normalized() != self._caption_committed

    def _hide_caption_commit_buttons(self) -> None:
        self.caption_commit_row.grid_remove()
        self.caption_ok_button.configure(state="disabled")
        self.caption_cancel_button.configure(state="disabled")

    def _show_caption_commit_buttons(self) -> None:
        self.caption_ok_button.configure(state="normal")
        self.caption_cancel_button.configure(state="normal")
        self.caption_commit_row.grid(row=5, column=0, sticky="ew", padx=14, pady=(0, 14))

    def _caption_mark_clean(self) -> None:
        self._caption_committed = self._caption_ui_normalized()
        try:
            self.caption_textbox._textbox.edit_modified(False)
        except Exception:
            pass
        self._hide_caption_commit_buttons()

    def _on_caption_text_modified(self, _event: object) -> None:
        try:
            tb = self.caption_textbox._textbox
            if not tb.edit_modified():
                return
            tb.edit_modified(False)
        except tk.TclError:
            return
        if self._caption_load_silent:
            return
        if self._caption_is_dirty():
            self._show_caption_commit_buttons()
        else:
            self._hide_caption_commit_buttons()

    def _on_caption_commit_ok(self) -> None:
        if not self._current_subdir:
            return
        self._save_caption_for_subfolder(self._current_subdir)
        self._caption_mark_clean()
        self._refresh_four_images_preview(self._current_subdir)

    def _on_caption_commit_cancel(self) -> None:
        self._caption_load_silent = True
        self.caption_textbox.delete("1.0", "end")
        if self._caption_committed:
            self.caption_textbox.insert("1.0", self._caption_committed)
        try:
            self.caption_textbox._textbox.edit_modified(False)
        except Exception:
            pass
        self._hide_caption_commit_buttons()
        self._caption_load_silent = False

    def _refresh_subfolder_list(self) -> None:
        self._save_caption_for_subfolder(self._current_subdir)
        for w in self.subfolder_scroll.winfo_children():
            w.destroy()
        self._subfolder_entries = []

        root = Path(self.input_dir_var.get().strip())
        self._update_nested_checkbox_enabled_state()

        if not root.is_dir():
            self._current_subdir = None
            self._clear_center_and_right_panels()
            return

        subs = list_immediate_subdirs(root)
        prev_resolved = self._current_subdir.resolve() if self._current_subdir else None

        for sub in subs:
            sub_r = sub.resolve()
            btn = ctk.CTkButton(
                self.subfolder_scroll,
                text=sub.name,
                anchor="w",
                height=32,
                fg_color="transparent",
                border_width=1,
                border_color="#334155",
                command=lambda s=sub_r: self._select_subfolder(s),
            )
            btn.pack(fill="x", pady=3)
            self._subfolder_entries.append((sub_r, btn))

        if not subs:
            self._current_subdir = None
            self._clear_center_and_right_panels()
            return

        if prev_resolved and prev_resolved in {s.resolve() for s in subs}:
            chosen = next(s for s in subs if s.resolve() == prev_resolved)
        else:
            chosen = subs[0]
        self._select_subfolder(chosen.resolve(), skip_save=True)

    def _select_subfolder(self, sub: Path, *, skip_save: bool = False) -> None:
        sub = sub.resolve()
        if not skip_save and self._current_subdir and self._current_subdir.resolve() != sub:
            self._save_caption_for_subfolder(self._current_subdir)
        self._current_subdir = sub
        self.output_name_var.set(f"{sub.name}.mp4")
        self._highlight_subfolder_buttons(sub)
        self._refresh_panels_for_current_subfolder()

    def _highlight_subfolder_buttons(self, active: Path) -> None:
        active_r = active.resolve()
        for path, btn in self._subfolder_entries:
            if path == active_r:
                btn.configure(
                    fg_color="#1e40af",
                    hover_color="#2563eb",
                    border_color="#3b82f6",
                )
            else:
                btn.configure(
                    fg_color="transparent",
                    hover_color=("gray25", "gray25"),
                    border_color="#334155",
                )

    def _clear_center_and_right_panels(self) -> None:
        self._caption_load_silent = True
        self.caption_textbox.delete("1.0", "end")
        self._caption_committed = ""
        try:
            self.caption_textbox._textbox.edit_modified(False)
        except Exception:
            pass
        self._hide_caption_commit_buttons()
        self._caption_load_silent = False
        self.audio_info_label.configure(
            text="Аудиофайл (mp3/wav): —",
            text_color="#93c5fd",
            font=self._audio_label_font_ok,
        )
        self.cover_preview_ref = None
        self._ctk_label_set_image_and_text(
            self.cover_preview_label, None, "Нет подпапки"
        )
        self._set_video_preview_placeholder("Выберите подпапку")
        self._update_quick_view_button_state()

    def _update_quick_view_button_state(self) -> None:
        """«Просмотр ролика» — только если есть {имя_подпапки}.mp4 (и не идёт генерация)."""
        if self.is_running:
            return
        sub = self._current_subdir
        ok = sub is not None and ready_subfolder_mp4_path(sub) is not None
        self.quick_view_button.configure(state="normal" if ok else "disabled")

    def _refresh_panels_for_current_subfolder(self) -> None:
        sub = self._current_subdir
        if not sub:
            self._clear_center_and_right_panels()
            return

        self._autofill_audio_from_subfolder(sub)
        self._refresh_cover_preview(sub)
        self._load_caption_into_ui(sub)
        self._refresh_four_images_preview(sub)
        self._update_quick_view_button_state()

    def _autofill_audio_from_subfolder(self, sub: Path) -> None:
        audio_files = list_audio_files(sub)
        if audio_files:
            self.audio_path_var.set(str(audio_files[0]))
            self.audio_info_label.configure(
                text=f"Аудиофайл (mp3/wav): {audio_files[0].name}",
                text_color="#93c5fd",
                font=self._audio_label_font_ok,
            )
        else:
            self.audio_path_var.set("")
            self.audio_info_label.configure(
                text="Без звука! Файл в папке не найден.",
                text_color="#f87171",
                font=self._audio_label_font_alert,
            )

    def _load_caption_into_ui(self, sub: Path) -> None:
        self._caption_load_silent = True
        self.caption_textbox.delete("1.0", "end")
        cap = load_caption_text(sub)
        if cap:
            self.caption_textbox.insert("1.0", cap)
        self._caption_committed = self._caption_ui_normalized()
        try:
            self.caption_textbox._textbox.edit_modified(False)
        except Exception:
            pass
        self._hide_caption_commit_buttons()
        self._caption_load_silent = False

    def _ctk_label_set_image_and_text(
        self,
        label: ctk.CTkLabel,
        image: Optional[ctk.CTkImage],
        text: str,
    ) -> None:
        """Безопасная смена image+text для CTkLabel.

        В CustomTkinter при image=None метод _update_image не снимает картинку
        с внутреннего tk.Label, и после GC старого CTkImage возникает
        TclError: image \"pyimageN\" doesn't exist (часто после «папка без картинок»).
        """
        if isinstance(label._image, ctk.CTkImage):
            try:
                label._image.remove_configure_callback(label._update_image)
            except Exception:
                pass
        label._image = None
        try:
            label._label.configure(image="")
        except tk.TclError:
            pass
        label.configure(image=image, text=text)

    def _refresh_cover_preview(self, sub: Path) -> None:
        cover = find_cover_image(sub)
        if cover is None:
            self.cover_preview_ref = None
            self._ctk_label_set_image_and_text(
                self.cover_preview_label, None, "Без обложки"
            )
            return
        with Image.open(cover) as img:
            preview_image = img.convert("RGB")
            preview_image.thumbnail(
                (COVER_PREVIEW_W, COVER_PREVIEW_H), Image.Resampling.LANCZOS
            )
            pil_copy = preview_image.copy()
        ctk_image = ctk.CTkImage(
            light_image=pil_copy, dark_image=pil_copy, size=pil_copy.size
        )
        self.cover_preview_ref = ctk_image
        self._ctk_label_set_image_and_text(self.cover_preview_label, ctk_image, "")

    def _cancel_slideshow_timer(self) -> None:
        if self._slideshow_fade_after_id is not None:
            try:
                self.root.after_cancel(self._slideshow_fade_after_id)
            except Exception:
                pass
        self._slideshow_fade_after_id = None
        if self._slideshow_after_id is not None:
            try:
                self.root.after_cancel(self._slideshow_after_id)
            except Exception:
                pass
        self._slideshow_after_id = None

    def _format_preview_delay_label(self) -> str:
        v = float(self.preview_slideshow_delay_var.get())
        return f"{v:.2f} с"

    def _on_preview_slideshow_delay_slide(self, _value: object) -> None:
        if hasattr(self, "preview_delay_value_label"):
            self.preview_delay_value_label.configure(text=self._format_preview_delay_label())

    def _slideshow_delay_ms(self) -> int:
        v = float(self.preview_slideshow_delay_var.get())
        sec = max(
            PREVIEW_SLIDESHOW_DELAY_MIN_S,
            min(PREVIEW_SLIDESHOW_DELAY_MAX_S, v),
        )
        return max(100, min(120_000, int(round(sec * 1000))))

    def _update_slideshow_controls_state(self, active: bool) -> None:
        st = "normal" if active else "disabled"
        self.preview_delay_slider.configure(state=st)
        self.slideshow_toggle_button.configure(state=st)
        if active:
            self.slideshow_toggle_button.configure(
                text=("Запуск" if self._slideshow_paused else "Остановка")
            )

    def _on_slideshow_pause_toggle(self) -> None:
        if not self._slideshow_paths:
            return
        self._slideshow_paused = not self._slideshow_paused
        if self._slideshow_paused:
            if self._slideshow_after_id is not None:
                try:
                    self.root.after_cancel(self._slideshow_after_id)
                except Exception:
                    pass
            self._slideshow_after_id = None
            self.slideshow_toggle_button.configure(text="Запуск")
        else:
            self.slideshow_toggle_button.configure(text="Остановка")
            tok = self._slideshow_token
            self._slideshow_after_id = self.root.after(
                0, lambda t=tok: self._slideshow_step(t)
            )

    def _set_video_preview_placeholder(self, text: str) -> None:
        self._cancel_slideshow_timer()
        self._slideshow_token += 1
        self._slideshow_paths = []
        self._slideshow_sub = None
        self._slideshow_index = 0
        self._slideshow_last_thumb_pil = None
        self._slideshow_paused = False
        self.video_preview_ref = None
        self._ctk_label_set_image_and_text(self.video_preview_label, None, text)
        self._last_video_thumb_dims = None
        self._current_preview_filename = None
        self._update_slideshow_controls_state(False)
        self._update_window_size_title()

    def _read_caption_from_ui(self) -> Optional[str]:
        t = self.caption_textbox.get("1.0", "end").strip()
        return t if t else None

    def _get_slideshow_thumb_pil(self, img_path: Path) -> Optional[Image.Image]:
        try:
            bg_mode, bg_color = self._resolve_background()
        except ValueError:
            bg_mode, bg_color = "black", (0, 0, 0)
        cap = self._read_caption_from_ui()
        try:
            prepared = build_vertical_frame(
                img_path, VIDEO_WIDTH, VIDEO_HEIGHT, bg_mode, bg_color
            )
            if cap:
                prepared = draw_caption_bottom_right(prepared, cap)
        except Exception:
            return None
        tw, th = self._video_preview_thumb_bounds()
        thumb = prepared.copy()
        thumb.thumbnail((tw, th), Image.Resampling.LANCZOS)
        return thumb.convert("RGB")

    def _apply_video_preview_thumb(
        self,
        pil_thumb: Image.Image,
        img_path: Path,
        slide_num: int,
        slide_total: int,
    ) -> None:
        ctk_img = ctk.CTkImage(
            light_image=pil_thumb, dark_image=pil_thumb, size=pil_thumb.size
        )
        self.video_preview_ref = ctk_img
        self._ctk_label_set_image_and_text(self.video_preview_label, ctk_img, "")
        self._last_video_thumb_dims = pil_thumb.size
        self._current_preview_filename = (
            f"{img_path.name}  ({slide_num}/{slide_total})"
        )
        self._update_window_size_title()

    def _render_slideshow_frame(
        self, img_path: Path, slide_num: int, slide_total: int
    ) -> None:
        thumb = self._get_slideshow_thumb_pil(img_path)
        if thumb is None:
            self._cancel_slideshow_timer()
            self._slideshow_last_thumb_pil = None
            self.video_preview_ref = None
            self._ctk_label_set_image_and_text(
                self.video_preview_label, None, "Ошибка кадра"
            )
            self._last_video_thumb_dims = None
            self._current_preview_filename = None
            self._update_window_size_title()
            return
        self._apply_video_preview_thumb(
            thumb, img_path, slide_num, slide_total
        )
        self._slideshow_last_thumb_pil = thumb.copy()

    def _schedule_next_slideshow_step(self, token: int) -> None:
        if token != self._slideshow_token:
            return
        if self._slideshow_paused or not self._slideshow_paths:
            return
        delay_ms = self._slideshow_delay_ms()
        self._slideshow_after_id = self.root.after(
            delay_ms, lambda: self._slideshow_step(token)
        )

    def _run_slideshow_fade_step(
        self,
        token: int,
        step: int,
        pil_old: Image.Image,
        pil_new: Image.Image,
        img_path: Path,
        slide_num: int,
        slide_total: int,
    ) -> None:
        self._slideshow_fade_after_id = None
        if token != self._slideshow_token:
            return
        if self._slideshow_paused:
            self._apply_video_preview_thumb(
                pil_new, img_path, slide_num, slide_total
            )
            self._slideshow_last_thumb_pil = pil_new.copy()
            return
        steps = max(1, PREVIEW_SLIDESHOW_FADE_STEPS)
        if step >= steps:
            self._apply_video_preview_thumb(
                pil_new, img_path, slide_num, slide_total
            )
            self._slideshow_last_thumb_pil = pil_new.copy()
            self._schedule_next_slideshow_step(token)
            return
        t = (step + 1) / float(steps)
        if pil_old.size != pil_new.size:
            pil_new_fit = pil_new.resize(
                pil_old.size, Image.Resampling.LANCZOS
            )
        else:
            pil_new_fit = pil_new
        blended = Image.blend(pil_old, pil_new_fit, t)
        self._apply_video_preview_thumb(
            blended, img_path, slide_num, slide_total
        )
        step_ms = max(
            1, PREVIEW_SLIDESHOW_FADE_MS // steps
        )
        self._slideshow_fade_after_id = self.root.after(
            step_ms,
            lambda: self._run_slideshow_fade_step(
                token,
                step + 1,
                pil_old,
                pil_new,
                img_path,
                slide_num,
                slide_total,
            ),
        )

    def _slideshow_step(self, token: int) -> None:
        self._slideshow_after_id = None
        if token != self._slideshow_token:
            return
        if self._slideshow_paused or not self._slideshow_paths:
            return
        n = len(self._slideshow_paths)
        next_idx = (self._slideshow_index + 1) % n
        img_path = self._slideshow_paths[next_idx]
        pil_next = self._get_slideshow_thumb_pil(img_path)
        if pil_next is None:
            self._slideshow_index = next_idx
            self._render_slideshow_frame(img_path, next_idx + 1, n)
            self._schedule_next_slideshow_step(token)
            return
        pil_old = self._slideshow_last_thumb_pil
        self._slideshow_index = next_idx
        self._current_preview_filename = (
            f"{img_path.name}  ({next_idx + 1}/{n})"
        )
        self._update_window_size_title()
        if (
            pil_old is None
            or pil_old.size != pil_next.size
            or PREVIEW_SLIDESHOW_FADE_MS <= 0
            or PREVIEW_SLIDESHOW_FADE_STEPS <= 0
        ):
            self._apply_video_preview_thumb(
                pil_next, img_path, next_idx + 1, n
            )
            self._slideshow_last_thumb_pil = pil_next.copy()
            self._schedule_next_slideshow_step(token)
            return
        self._run_slideshow_fade_step(
            token,
            0,
            pil_old,
            pil_next,
            img_path,
            next_idx + 1,
            n,
        )

    def _on_background_mode_changed(self, _choice: str) -> None:
        """Сразу перерисовать слайдшоу под новый режим фона (тот же кадр, тот же индекс)."""
        self._refresh_slideshow_after_background_change()

    def _refresh_slideshow_after_background_change(self) -> None:
        if not self._current_subdir or not self._slideshow_paths:
            return
        self._cancel_slideshow_timer()
        tok = self._slideshow_token
        n = len(self._slideshow_paths)
        idx = self._slideshow_index % n
        self._render_slideshow_frame(self._slideshow_paths[idx], idx + 1, n)
        if self._slideshow_last_thumb_pil is not None and not self._slideshow_paused:
            self._schedule_next_slideshow_step(tok)

    def _refresh_four_images_preview(self, sub: Path) -> None:
        self._cancel_slideshow_timer()
        self._slideshow_token += 1
        token = self._slideshow_token
        paths = slideshow_image_paths(sub)[:PREVIEW_SLIDESHOW_COUNT]
        if not paths:
            self._slideshow_sub = None
            self._slideshow_paths = []
            self._slideshow_index = 0
            self._slideshow_last_thumb_pil = None
            self._slideshow_paused = False
            self.video_preview_ref = None
            self._ctk_label_set_image_and_text(
                self.video_preview_label,
                None,
                'Изображений нет! "Кина" не будет :(',
            )
            self._last_video_thumb_dims = None
            self._current_preview_filename = None
            self._update_slideshow_controls_state(False)
            self._update_window_size_title()
            return
        self._slideshow_sub = sub
        self._slideshow_paths = paths
        self._slideshow_index = 0
        self._slideshow_paused = False
        self._slideshow_last_thumb_pil = None
        self._update_slideshow_controls_state(True)
        self._on_preview_slideshow_delay_slide(0.0)
        self._render_slideshow_frame(paths[0], 1, len(paths))
        if self._slideshow_last_thumb_pil is not None:
            self._schedule_next_slideshow_step(token)

    def _set_generation_inputs_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self.input_widgets:
            widget.configure(state=state)
        self.caption_textbox.configure(state=state)
        for _, btn in self._subfolder_entries:
            btn.configure(state=state)
        if enabled:
            self._update_quick_view_button_state()
        else:
            self.quick_view_button.configure(state="disabled")

    def _refresh_video_after_generation(self) -> None:
        if self._current_subdir:
            self._refresh_four_images_preview(self._current_subdir)
            self._update_quick_view_button_state()

    def _set_window_icon(self) -> None:
        _apply_dialog_icon(self.root)

    def on_theme_change(self, selected_mode: str) -> None:
        ctk.set_appearance_mode(selected_mode)

    def pick_input_dir(self) -> None:
        selected = filedialog.askdirectory(title="Выберите папку с подпапками")
        if selected:
            self.input_dir_var.set(selected)
            self._refresh_subfolder_list()

    def quick_view_video(self) -> None:
        sub = self._current_subdir
        if not sub or not sub.is_dir():
            show_styled_alert(self.root, "Просмотр", "Выберите подпапку.", "error")
            return
        mp4 = ready_subfolder_mp4_path(sub)
        if mp4 is not None:
            open_file_in_os(mp4)
            return
        show_styled_alert(
            self.root,
            "Просмотр",
            f"В подпапке нет готового ролика «{sub.name}.mp4». Сначала сгенерируйте видео.",
            "error",
        )

    def _on_generate_or_cancel(self) -> None:
        if self.is_running:
            self.request_cancel_generation()
        else:
            self.start_generation()

    def start_generation(self) -> None:
        if self.is_running:
            return
        self.is_running = True
        self._cancel_requested = False
        self._last_run_cancelled = False
        self._save_caption_for_subfolder(self._current_subdir)
        self._caption_mark_clean()
        self.start_button.configure(
            text="Отменить генерацию",
            fg_color="#b91c1c",
            hover_color="#991b1b",
        )
        self._set_generation_inputs_enabled(False)
        self.progress_var.set(0)
        self._set_progress(0)
        self.status_var.set("Подготовка...")
        worker = threading.Thread(target=self._generate_video_safe, daemon=True)
        worker.start()

    def request_cancel_generation(self) -> None:
        if self.is_running:
            self._cancel_requested = True
            self._set_status("Отмена…")

    def _check_cancel(self) -> None:
        if self._cancel_requested:
            raise GenerationCancelled()

    def _generate_video_safe(self) -> None:
        output_path: Path | List[Path] | None = None
        try:
            output_path = self.generate_video()
            if isinstance(output_path, list):
                n = len(output_path)
                msg = f"Создано видео: {n}."
                self.root.after(
                    0,
                    lambda m=msg: show_styled_alert(self.root, "Готово", m, "success"),
                )
                if self.preview_after_render_var.get() and output_path:
                    open_file_in_os(output_path[-1])
            else:
                self.root.after(
                    0,
                    lambda: show_styled_alert(
                        self.root, "Готово", "Видео успешно создано.", "success"
                    ),
                )
                if self.preview_after_render_var.get() and output_path is not None:
                    open_file_in_os(output_path)
        except GenerationCancelled:
            self._last_run_cancelled = True
            self.root.after(
                0,
                lambda: show_styled_alert(
                    self.root, "Прервано", "Генерация отменена.", "success"
                ),
            )
        except Exception as error:  # noqa: BLE001
            err_text = str(error)
            self.root.after(
                0,
                lambda t=err_text: show_styled_alert(
                    self.root, "Ошибка генерации", t, "error"
                ),
            )
        finally:
            self.root.after(0, self._finish_generation)

    def _finish_generation(self) -> None:
        self.is_running = False
        self._cancel_requested = False
        self.start_button.configure(
            text="Сгенерировать видео",
            fg_color="#2563eb",
            hover_color="#1d4ed8",
        )
        self._set_generation_inputs_enabled(True)
        self._update_nested_checkbox_enabled_state()
        self.root.after(0, self._refresh_video_after_generation)
        if self._last_run_cancelled:
            self.status_var.set("Прервано.")
        else:
            if self.progress_var.get() < 100:
                self.progress_var.set(100)
                self._set_progress(100)
            self.status_var.set("Готово.")

    def _set_status(self, text: str) -> None:
        self.root.after(0, lambda: self.status_var.set(text))

    def _set_progress(self, value: float) -> None:
        clamped = max(0.0, min(100.0, value))
        self.root.after(0, lambda: self.progress_bar.set(clamped / 100.0))

    def _resolve_background(self) -> Tuple[str, Tuple[int, int, int]]:
        return resolve_background_mode(self.bg_mode_var.get())

    def generate_video(self) -> Union[Path, List[Path]]:
        frame_duration = float(self.duration_var.get())
        fps = int(self.fps_var.get())
        if frame_duration <= 0:
            raise ValueError("Длительность кадра должна быть больше 0")
        if fps < 24 or fps > 60:
            raise ValueError("FPS должен быть в диапазоне 24-60")

        if self.nested_folders_var.get():
            parent = Path(self.input_dir_var.get().strip())
            subs = list_immediate_subdirs(parent)
            if not subs:
                raise FileNotFoundError(
                    "В выбранной папке нет подпапок. Снимите галочку «Генерировать вложенные папки» "
                    "или укажите каталог, внутри которого есть подпапки с материалами."
                )
            ui_audio = Path(self.audio_path_var.get().strip())
            fixed_audio: Optional[Path] = None
            if ui_audio.is_file() and ui_audio.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS:
                fixed_audio = ui_audio.resolve()

            results: List[Path] = []
            n = len(subs)
            for i, sub in enumerate(subs):
                self._check_cancel()
                out_name = f"{sub.name}.mp4"
                if not out_name.lower().endswith(".mp4"):
                    out_name = f"{out_name}.mp4"
                self._set_status(f"Папка {i + 1} из {n}: {sub.name}…")
                results.append(
                    self._generate_video_impl(
                        input_dir=sub,
                        output_name=out_name,
                        frame_duration=frame_duration,
                        fps=fps,
                        progress_base=i / n,
                        progress_span=1.0 / n,
                        update_audio_ui=False,
                        fixed_audio_path=fixed_audio,
                    )
                )
            self._set_status(f"Готово: создано {n} видео.")
            return results

        if self._current_subdir is None or not self._current_subdir.is_dir():
            raise ValueError("Выберите подпапку в списке слева.")
        input_dir = self._current_subdir
        output_name = f"{input_dir.name}.mp4"
        self.output_name_var.set(output_name)
        return self._generate_video_impl(
            input_dir=input_dir,
            output_name=output_name,
            frame_duration=frame_duration,
            fps=fps,
            progress_base=0.0,
            progress_span=1.0,
            update_audio_ui=True,
            fixed_audio_path=None,
        )

    def _generate_video_impl(
        self,
        input_dir: Path,
        output_name: str,
        frame_duration: float,
        fps: int,
        *,
        progress_base: float,
        progress_span: float,
        update_audio_ui: bool,
        fixed_audio_path: Optional[Path],
    ) -> Path:
        def on_auto_from_folder(chosen: Path) -> None:
            self.audio_path_var.set(str(chosen))
            self._set_status(f"Автовыбор аудио: {chosen.name}")

        audio_path, has_audio = resolve_audio_sources(
            input_dir,
            fixed_audio_path=fixed_audio_path,
            gui_audio_path=Path(self.audio_path_var.get().strip()),
            on_folder_auto_audio=on_auto_from_folder if update_audio_ui else None,
        )

        self._check_cancel()
        bg_mode, bg_color = self._resolve_background()

        def on_progress_gui(p: float) -> None:
            v = max(0.0, min(100.0, p))
            self._set_progress((progress_base + (v / 100.0) * progress_span) * 100.0)

        return generate_vertical_video_mp4(
            input_dir,
            output_name,
            frame_duration,
            fps,
            progress_base=progress_base,
            progress_span=progress_span,
            bg_mode=bg_mode,
            bg_color=bg_color,
            audio_path=audio_path,
            has_audio=has_audio,
            on_status=self._set_status,
            on_progress_percent=on_progress_gui,
            cancel_check=lambda: self._cancel_requested,
        )


def run_cli_batch(source_root: Path) -> int:
    """Последовательная генерация MP4 по прямым подпапкам source_root; лог — в stdout/stderr."""
    root = source_root.expanduser().resolve()
    if not root.is_dir():
        print(f"Ошибка: не найдена папка «{root}».", file=sys.stderr)
        return 1

    subs = list_immediate_subdirs(root)
    if not subs:
        print(
            "Ошибка: в указанной папке нет вложенных каталогов. "
            "Внутри источника должны быть подпапки с изображениями (и при необходимости аудио).",
            file=sys.stderr,
        )
        return 1

    try:
        frame_duration = float(os.getenv("FRAME_DURATION", "4"))
        fps = int(os.getenv("FPS", "30"))
    except ValueError:
        print(
            "Ошибка: неверные значения FRAME_DURATION или FPS (см. .env / EnvExample.txt).",
            file=sys.stderr,
        )
        return 1

    if frame_duration <= 0:
        print("Ошибка: FRAME_DURATION должен быть больше 0.", file=sys.stderr)
        return 1
    if fps < 24 or fps > 60:
        print("Ошибка: FPS должен быть в диапазоне 24–60.", file=sys.stderr)
        return 1

    bg_mode, bg_color = background_mode_from_env()
    raw_audio = os.getenv("AUDIO_FILE", "").strip()
    fixed_audio: Optional[Path] = None
    if raw_audio:
        ap = Path(raw_audio).expanduser()
        if ap.is_file() and ap.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS:
            fixed_audio = ap.resolve()

    n = len(subs)
    print(f"Источник: {root}", flush=True)
    print(
        f"Подпапок: {n}. Длительность кадра: {frame_duration} с, FPS: {fps}, фон: {bg_mode}.",
        flush=True,
    )
    if fixed_audio:
        print(f"Общее аудио для всех роликов: {fixed_audio}", flush=True)
    else:
        print(
            "Аудио: первый .mp3/.wav из каждой подпапки (если есть), иначе без звука.",
            flush=True,
        )

    ok = 0
    failures = 0
    empty_gui = Path()

    for i, sub in enumerate(subs, start=1):
        prefix = f"[{i}/{n}]"
        last_progress_print = -10.0
        print(f"{prefix} «{sub.name}» — старт", flush=True)

        def on_status(msg: str, pfx: str = prefix) -> None:
            print(f"{pfx} {msg}", flush=True)

        def on_progress_percent(p: float, pfx: str = prefix) -> None:
            nonlocal last_progress_print
            pct = max(0.0, min(100.0, p))
            if pct - last_progress_print >= 4.0 or pct >= 99.0:
                print(f"{pfx} общий прогресс: {pct:.1f}%", flush=True)
                last_progress_print = pct

        try:

            def on_auto(path: Path, pfx: str = prefix) -> None:
                print(f"{pfx} автовыбор аудио: {path.name}", flush=True)

            audio_path, has_audio = resolve_audio_sources(
                sub,
                fixed_audio_path=fixed_audio,
                gui_audio_path=empty_gui,
                on_folder_auto_audio=on_auto if fixed_audio is None else None,
            )
            out_name = f"{sub.name}.mp4"
            if not out_name.lower().endswith(".mp4"):
                out_name = f"{out_name}.mp4"

            result = generate_vertical_video_mp4(
                sub,
                out_name,
                frame_duration,
                fps,
                progress_base=(i - 1) / n,
                progress_span=1.0 / n,
                bg_mode=bg_mode,
                bg_color=bg_color,
                audio_path=audio_path,
                has_audio=has_audio,
                on_status=on_status,
                on_progress_percent=on_progress_percent,
                cancel_check=lambda: False,
            )
            print(f"{prefix} файл: {result}", flush=True)
            ok += 1
        except GenerationCancelled:
            print(f"{prefix} генерация отменена.", file=sys.stderr, flush=True)
            failures += 1
        except Exception as exc:
            print(f"{prefix} ошибка: {exc}", file=sys.stderr, flush=True)
            failures += 1

    print(
        f"Готово. Успешно: {ok}, с ошибками: {failures}, всего подпапок: {n}.",
        flush=True,
    )
    return 0 if failures == 0 else 2


def main() -> None:
    root = ctk.CTk(fg_color="#0b1020")
    apply_initial_window_geometry(root)
    app = VerticalVideoMakerApp(root)
    _ = app
    root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=(
            "Вертикальное видео 1080x1920 из изображений и аудио. "
            "Без аргументов открывается окно. С путём — пакетная обработка подпапок."
        ),
    )
    parser.add_argument(
        "source_dir",
        nargs="?",
        default=None,
        metavar="ПАПКА",
        help=(
            "Папка-источник: обработать все прямые подпапки (в каждой — {имя_папки}.mp4) и завершить работу без GUI."
        ),
    )
    args = parser.parse_args()
    if args.source_dir:
        raise SystemExit(run_cli_batch(Path(args.source_dir)))
    main()
