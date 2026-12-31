"""bot-live icin hafif lokal Turkce STT (faster-whisper CTranslate2 INT8 CPU, sifir PyTorch/ffmpeg)."""

import os
import re
import threading
import time

__all__ = [
    "GECERLI_STT_MODELLERI",
    "YerelSTT",
]

GECERLI_STT_MODELLERI = ("tiny", "base")


def _bool_env(ad: str, varsayilan: bool) -> bool:
    ham = os.environ.get(ad)
    if ham is None or not str(ham).strip():
        return varsayilan
    return str(ham).strip().lower() not in ("0", "false", "hayir", "no")


def _int_env(ad: str, varsayilan: int) -> int:
    ham = os.environ.get(ad)
    if ham is None or not str(ham).strip():
        return varsayilan
    try:
        return int(ham)
    except (TypeError, ValueError):
        return varsayilan


class YerelSTT:
    """16 kHz PCM16 sesini gecici dosya/ffmpeg olmadan CTranslate2 INT8 ile Turkce metne cevirir."""

    def __init__(
        self,
        aktif: bool | None = None,
        model_adi: str | None = None,
        cpu_threads: int | None = None,
        cache_dir: str | None = None,
        oto_indir: bool | None = None,
    ) -> None:
        self.aktif: bool = _bool_env("LIVE_STT_AKTIF", True) if aktif is None else bool(aktif)

        ham_model = (
            model_adi if model_adi is not None else os.environ.get("LIVE_STT_MODEL", "tiny")
        )
        temiz_model = (ham_model or "tiny").strip().lower()
        self.model_adi: str = temiz_model if temiz_model in GECERLI_STT_MODELLERI else "tiny"

        ham_threads = (
            cpu_threads if cpu_threads is not None else _int_env("HAKEM_CPU_THREADS", 2)
        )
        self.cpu_threads: int = max(1, min(4, int(ham_threads)))

        if cache_dir is not None:
            self.cache_dir: str = str(cache_dir)
        else:
            env_cache = (os.environ.get("STT_CACHE_DIR") or "").strip()
            self.cache_dir = env_cache or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), ".stt_model"
            )

        self.oto_indir: bool = (
            _bool_env("STT_OTO_INDIR", True) if oto_indir is None else bool(oto_indir)
        )

        self._yukleme_lock = threading.Lock()
        self._cikarim_lock = threading.Lock()
        self._arka_plan_basladi = False
        self._hazir = False
        self._son_hata = ""
        self._model = None
        self._np = None

    @property
    def hazir_mi(self) -> bool:
        return self._hazir

    def durum_ozeti(self) -> dict:
        return {
            "aktif": self.aktif,
            "hazir": self._hazir,
            "model_adi": self.model_adi,
            "cpu_threads": self.cpu_threads,
            "cache_dir": self.cache_dir,
            "oto_indir": self.oto_indir,
            "son_hata": self._son_hata,
        }

    def arka_planda_hazirla(self) -> None:
        """Sunucu acilisini bloklamadan STT modelini tek bir daemon thread icinde hazirlar."""
        if not self.aktif or self._hazir:
            return
        with self._yukleme_lock:
            if self._arka_plan_basladi or self._hazir:
                return
            self._arka_plan_basladi = True

        def _calistir() -> None:
            try:
                self.hazirla()
            except Exception as e:
                self._son_hata = str(e)
                print(f"[STT HATA] Arka plan yukleme basarisiz: {e}", flush=True)

        t = threading.Thread(target=_calistir, name="yerel-stt-yukle", daemon=True)
        t.start()

    def hazirla(self) -> bool:
        """faster-whisper INT8 CPU modelini yukler; basarisiz olursa False doner."""
        if not self.aktif:
            return False
        with self._yukleme_lock:
            if self._hazir:
                return True
            try:
                from faster_whisper import WhisperModel
                import numpy as np
            except ImportError as e:
                self._son_hata = f"Eksik bagimlilik: {e}"
                return False

            try:
                if self.oto_indir:
                    os.makedirs(self.cache_dir, exist_ok=True)
                elif not os.path.isdir(self.cache_dir):
                    self._son_hata = f"STT model dizini yok ve oto_indir kapali: {self.cache_dir}"
                    return False

                model = WhisperModel(
                    self.model_adi,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=self.cpu_threads,
                    num_workers=1,
                    download_root=self.cache_dir,
                    local_files_only=not self.oto_indir,
                )
                self._model = model
                self._np = np
                self._hazir = True
                self._son_hata = ""
                print(
                    f"[STT HAZIR] model={self.model_adi} int8 threads={self.cpu_threads}",
                    flush=True,
                )
                return True
            except Exception as e:
                self._son_hata = str(e)
                print(f"[STT HATA] Model yuklenemedi ({self.model_adi}): {e}", flush=True)
                return False

    def cevir(self, pcm16k: bytes) -> tuple[str, float]:
        """16 kHz mono PCM16 sesini Turkce metne cevirir -> (temiz_metin, sure_ms)."""
        if not self.aktif or not self._hazir or self._model is None or self._np is None:
            return "", 0.0
        if not pcm16k or len(pcm16k) < 2:
            return "", 0.0

        t0 = time.perf_counter()
        try:
            veri = pcm16k[:-1] if (len(pcm16k) % 2) else pcm16k
            if not veri:
                return "", 0.0

            audio = self._np.frombuffer(veri, dtype=self._np.int16).astype(self._np.float32) / 32768.0
            with self._cikarim_lock:
                segments, _info = self._model.transcribe(
                    audio,
                    language="tr",
                    beam_size=1,
                    best_of=1,
                    vad_filter=False,
                    condition_on_previous_text=False,
                    without_timestamps=True,
                )
                parcalar = [
                    s.text.strip()
                    for s in segments
                    if getattr(s, "text", None) and s.text.strip()
                ]

            metin = re.sub(r"\s+", " ", " ".join(parcalar)).strip()
            sure_ms = (time.perf_counter() - t0) * 1000.0
            return metin, sure_ms
        except Exception as e:
            self._son_hata = str(e)
            return "", 0.0
