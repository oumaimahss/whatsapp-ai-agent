import os
import tempfile
import ffmpeg
from faster_whisper import WhisperModel

class SpeechToText:
    """
    Transcription offline (CPU) avec faster-whisper.
    - Supporte auto-langue (ou imposer 'fr' / 'en' via param)
    - Convertit OGG/OPUS -> WAV (16kHz mono) via ffmpeg
    """

    def __init__(self, model_size: str = None, device: str = None, compute_type: str = None):
        # Defaults raisonnables pour machine standard
        self.model_size = model_size or os.getenv("WHISPER_MODEL", "small")
        self.device = device or os.getenv("WHISPER_DEVICE", "cpu")           # "cpu" | "cuda"
        self.compute_type = compute_type or os.getenv("WHISPER_COMPUTE", "int8")  # "int8" ok CPU
        # Charge le modèle (premier appel -> téléchargement du modèle)
        self.model = WhisperModel(self.model_size, device=self.device, compute_type=self.compute_type)

    def _to_wav_16k_mono(self, in_path: str) -> str:
        """Convertit n’importe quel audio (ogg/opus, m4a, mp3...) en wav 16kHz mono."""
        fd, wav_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            (
                ffmpeg
                .input(in_path)
                .output(wav_path, ac=1, ar=16000, format="wav", loglevel="error")
                .overwrite_output()
                .run()
            )
            return wav_path
        except ffmpeg.Error as e:
            try:
                os.remove(wav_path)
            except Exception:
                pass
            raise RuntimeError(f"FFmpeg conversion error: {e.stderr.decode('utf-8', errors='ignore')}")

    def transcribe(self, audio_path: str, language: str | None = None, vad: bool = True) -> str:
        """
        Retourne la transcription texte.
        - language: "fr", "en", etc. (None = auto)
        - vad: active un VAD léger (meilleure robustesse)
        """
        # Convertir en wav standard pour éviter les surprises
        wav_path = self._to_wav_16k_mono(audio_path)
        try:
            segments, info = self.model.transcribe(
                wav_path,
                language=language,     # None => auto
                vad_filter=vad,
                beam_size=5,
                best_of=5
            )
            text = "".join(seg.text for seg in segments).strip()
            return text
        finally:
            try:
                os.remove(wav_path)
            except Exception:
                pass
