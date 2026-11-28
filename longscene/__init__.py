"""longscene: длинные сцены (~3 мин) из коротких клипов по сценарию.

Пайплайн: shots.json -> plan -> keyframes (flux.2-klein-4b, ворота одобрения) -> clips
(ИИ-видео wan-2.2-fast только для динамичных кадров, остальное — FFmpeg Ken Burns) -> assemble.
Состояние — manifest.json (атомарная запись, продолжение с места остановки).
"""

__version__ = "1.0.0"
