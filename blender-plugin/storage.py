from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import unicodedata


DEFAULT_PATTERN = "{scene}_{note}"
TOKENS = re.compile(r"\{(file|scene|note|time)\}")
INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\.|$)", re.I)


def component(text, limit=112):
    text = unicodedata.normalize("NFC", text)
    text = INVALID.sub("_", text).strip().strip(".").strip()
    text = text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", "ignore").rstrip(" .")
    if RESERVED.match(text):
        text = "_" + text
    return text or "未命名"


@dataclass(frozen=True)
class Source:
    blend: str
    scene: str
    multiple_scenes: bool
    frame: int
    time: datetime

    @property
    def project(self):
        return Path(self.blend).stem if self.blend else "未保存工程"

    @property
    def scene_label(self):
        if not self.multiple_scenes and self.scene in {"Scene", "场景"} and self.blend:
            return self.project
        return self.scene

    def folder(self, root):
        if not root:
            base = Path(self.blend).parent if self.blend else Path.home() / "Pictures"
            root = base / "巡检截图"
        folder = Path(root) / component(self.project, 72)
        if self.multiple_scenes:
            folder /= component(self.scene, 64)
        return folder

    def filename(self, pattern, note, override):
        if override.strip():
            name = re.sub(r"\.png$", "", override.strip(), flags=re.I)
        else:
            fields = {
                "file": self.project,
                "scene": self.scene_label,
                "note": note.strip() or "无备注",
                "time": self.time.strftime("%Y%m%d_%H%M%S"),
            }
            name = TOKENS.sub(lambda match: fields[match[1]], pattern.strip() or DEFAULT_PATTERN)
        return component(name)

    def description(self, note, filename):
        return (
            f"{note.strip() or '（无备注）'}\n\n"
            f"截图　{filename}\n"
            f"工程　{self.blend or '（尚未保存）'}\n"
            f"场景　{self.scene}\n"
            f"帧号　{self.frame}\n"
            f"时间　{self.time.isoformat(timespec='seconds')}\n"
        )


def save_pair(source, folder, stem, note, write_png):
    folder.mkdir(parents=True, exist_ok=True)
    index = 1
    while True:
        basename = stem if index == 1 else f"{stem}_{index:02d}"
        index += 1
        png = folder / (basename + ".png")
        txt = folder / (basename + ".txt")
        try:
            image_file = png.open("xb")
        except FileExistsError:
            continue
        owns_txt = False
        try:
            with image_file:
                with txt.open("x", encoding="utf-8-sig") as note_file:
                    owns_txt = True
                    write_png(image_file)
                    note_file.write(source.description(note, png.name))
            return png
        except FileExistsError:
            if owns_txt:
                txt.unlink(missing_ok=True)
                png.unlink(missing_ok=True)
                raise
            png.unlink(missing_ok=True)
        except Exception:
            png.unlink(missing_ok=True)
            if owns_txt:
                txt.unlink(missing_ok=True)
            raise
