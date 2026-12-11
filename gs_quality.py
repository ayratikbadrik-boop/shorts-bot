# gs_quality.py
"""Хелперы качества: рендер, ресемплинг, громкость, Ken Burns."""
import os, shutil, subprocess, tempfile
import numpy as np
from PIL import Image
from moviepy.editor import VideoClip, AudioFileClip, CompositeAudioClip, concatenate_audioclips

# ---- 1. Lanczos для статики и кадров ----
def lanczos_resize(pil_img: Image.Image, size) -> Image.Image:
    """size = (w, h). Без искажений: если пропорции не совпадают — кроп по центру."""
    tw, th = size
    iw, ih = pil_img.size
    scale = max(tw / iw, th / ih)
    nw, nh = int(iw * scale + 0.5), int(ih * scale + 0.5)
    img = pil_img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - tw) // 2, (nh - th) // 2
    return img.crop((left, top, left + tw, top + th))

def make_resize_fn(clip, size):
    """Для moviepy: заменяет clip.resize на Lanczos-версию."""
    def fl(pic):
        return np.array(lanczos_resize(Image.fromarray(pic), size))
    return clip.fl_image(fl)

# ---- 2. Ken Burns без дрожания (субпиксельный зум через 2x апскейл) ----
def ken_burns(clip, zoom=1.05, pan=(0, 0)):
    """zoom: 1.0..1.10. pan: (dx, dy) в долях кадра за всю сцену."""
    W, H = clip.size
    W2, H2 = W * 2, H * 2  # рендерим в 2x и уменьшаем на финале

    def fl(gf, t):
        frame = gf(t)
        z = 1 + (zoom - 1) * (t / max(clip.duration, 1e-6))
        cur = lanczos_resize(Image.fromarray(frame), (int(W2 * z), int(H2 * z)))
        x = int((cur.width - W2) / 2 + pan[0] * W2 * (t / clip.duration))
        y = int((cur.height - H2) / 2 + pan[1] * H2 * (t / clip.duration))
        x, y = x - x % 2, y - y % 2  # чётные пиксели = нет «дрожи»
        crop = cur.crop((x, y, x + W2, y + H2))
        out = crop.resize((W, H), Image.LANCZOS)
        return np.array(out)

    return clip.fl(fl)

# ---- 3. Финальный рендер с правильными параметрами ffmpeg ----
def render_final(clip, out_path, fps=30, crf=18, preset="slow", target_lufs=-14):
    """Заменяет clip.write_videofile(...). Делает: loudnorm → mux → faststart."""
    if not clip.audio:
        clip.write_videofile(
            out_path, fps=fps, codec="libx264", audio=False,
            preset=preset, threads=os.cpu_count(),
            ffmpeg_params=_x264_params(crf),
        )
        return

    # 1) вытащим аудио во временный wav и нормализуем громкость
    with tempfile.TemporaryDirectory() as td:
        raw_audio = os.path.join(td, "raw.wav")
        norm_audio = os.path.join(td, "norm.wav")
        clip.audio.write_audiofile(raw_audio, codec="pcm_s16le", fps=48000, logger=None)

        subprocess.run([
            "ffmpeg", "-y", "-i", raw_audio,
            "-af", f"loudnorm=I={target_lufs}:TP=-1.0:LRA=11",
            "-ar", "48000", "-ac", "2", norm_audio
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        norm = AudioFileClip(norm_audio)
        video_silent = clip.set_audio(None)

        tmp_video = os.path.join(td, "video_silent.mp4")
        video_silent.write_videofile(
            tmp_video, fps=fps, codec="libx264", audio=False,
            preset=preset, threads=os.cpu_count(),
            ffmpeg_params=_x264_params(crf),
        )

        # 2) финальный mux с AAC 192k и faststart
        subprocess.run([
            "ffmpeg", "-y",
            "-i", tmp_video, "-i", norm_audio,
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            "-movflags", "+faststart",
            out_path,
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def _x264_params(crf):
    return [
        "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-profile:v", "high", "-level", "4.1",
        "-maxrate", "16M", "-bufsize", "32M",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
    ]

# ---- 4. Тишина между фразами и фоновая музыка ----
def add_gaps(audio, gap=0.25):
    """Вставляет паузу после каждого сегмента. audio — list[AudioFileClip]."""
    silence = AudioFileClip  # placeholder, ниже — реальная реализация
    from moviepy.audio.AudioClip import AudioClip
    def make_silence(dur):
        return AudioClip(lambda t: np.zeros((1, 2)), duration=dur, fps=44100)
    parts = []
    for a in audio:
        parts.append(a)
        parts.append(make_silence(gap))
    return concatenate_audioclips(parts)

def mix_music(voice, music_path, music_db=-27):
    """Накладывает фоновую музыку тише голоса, зацикливая до длины."""
    if not music_path or not os.path.exists(music_path):
        return voice
    music = AudioFileClip(music_path).volumex(10 ** (music_db / 20))
    if music.duration < voice.duration:
        n = int(voice.duration / music.duration) + 1
        music = concatenate_audioclips([music] * n)
    music = music.subclip(0, voice.duration)
    return CompositeAudioClip([voice, music])
