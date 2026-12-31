"""Twilio Media Streams ve Gemini Live API icin ses isleme, mark takibi ve dusuk gecikmeli VAD modulu."""

import array
import audioop
import base64
from collections import deque
import math
import os
import re
import wave

__all__ = [
    "TelefonSesFiltresi",
    "MarkTakipci",
    "YerelKonusmaToplayici",
    "BeklemeMuzigi",
    "mime_rate_coz",
    "twilio_ulaw_to_gemini_pcm16k",
    "gemini_pcm24k_to_twilio_ulaw",
]


class TelefonSesFiltresi:
    """8 kHz telefon sesi icin hafif DSP temizlik: 90 Hz High-Pass + yumusak AGC ve limiter."""

    def __init__(self, sample_rate: int = 8000, cutoff_hz: float = 90.0) -> None:
        rc = 1.0 / (2.0 * math.pi * cutoff_hz)
        dt = 1.0 / float(sample_rate)
        self.alpha = rc / (rc + dt)
        self.prev_x = 0.0
        self.prev_y = 0.0
        self.gain = 1.0

    def isle(self, pcm8k: bytes) -> bytes:
        if len(pcm8k) % 2:
            pcm8k = pcm8k[:-1]
        if not pcm8k:
            return b""

        samples = array.array("h")
        samples.frombytes(pcm8k)

        # 1) 90 Hz 1. derece High-Pass filtre (DC ofset, 50 Hz ugultu, ruzgar/fan sesini keser)
        hpf = array.array("h", [0] * len(samples))
        alpha = self.alpha
        px = self.prev_x
        py = self.prev_y
        for i, x in enumerate(samples):
            y = alpha * (py + x - px)
            px = float(x)
            py = y
            iv = int(y)
            if iv > 32767:
                iv = 32767
            elif iv < -32768:
                iv = -32768
            hpf[i] = iv
        self.prev_x = px
        self.prev_y = py

        # 2) Yumusak AGC + Peak Limiter (sessizlikte / cizirtida kazanc artirmaz)
        hpf_bytes = hpf.tobytes()
        rms = audioop.rms(hpf_bytes, 2)
        if rms > 250:
            hedef_gain = 3200.0 / float(rms)
            if hedef_gain < 0.6:
                hedef_gain = 0.6
            elif hedef_gain > 2.5:
                hedef_gain = 2.5
            self.gain = 0.85 * self.gain + 0.15 * hedef_gain

        gain = self.gain
        out = array.array("h", [0] * len(hpf))
        for i, s in enumerate(hpf):
            v = int(s * gain)
            if v > 32000:
                v = 32000
            elif v < -32000:
                v = -32000
            out[i] = v
        return out.tobytes()


class MarkTakipci:
    """Twilio ses oynatma tamponunu mark olaylariyla takip ederek dogru barge-in saglar."""

    def __init__(self) -> None:
        self.gemini_uretiyor: bool = False
        self.ses_gonderildi_bu_tur: bool = False
        self.bekleyen_marklar: list[str] = []
        self._sayac: int = 0

    def ses_gonderildi(self) -> None:
        """Gemini'den Twilio'ya ses paketi yollandiginda cagirilir."""
        self.gemini_uretiyor = True
        self.ses_gonderildi_bu_tur = True

    def tur_bitti_mark_olustur(self) -> str | None:
        """Gemini turu tamamladiginda Twilio'ya gonderilecek mark adini uretir."""
        self.gemini_uretiyor = False
        if not self.ses_gonderildi_bu_tur:
            return None
        self._sayac += 1
        mark_adi = f"yanki-tur-{self._sayac}"
        self.bekleyen_marklar.append(mark_adi)
        self.ses_gonderildi_bu_tur = False
        return mark_adi

    def mark_onaylandi(self, name: str) -> None:
        """Twilio oynatmanin bittigini bildiren mark olayini yansittiginda cagirilir."""
        if name and name in self.bekleyen_marklar:
            self.bekleyen_marklar.remove(name)

    def temizle(self) -> None:
        """Barge-in / clear sonrasinda tum bekleyen oynatma durumunu sifirlar."""
        self.bekleyen_marklar.clear()
        self.gemini_uretiyor = False
        self.ses_gonderildi_bu_tur = False

    @property
    def caliyor_mu(self) -> bool:
        """Gemini ses uretiyorsa veya Twilio tamponunda onaylanmamis ses varsa True doner."""
        return self.gemini_uretiyor or self.ses_gonderildi_bu_tur or len(self.bekleyen_marklar) > 0


class YerelKonusmaToplayici:
    """Sessizlikte Google'a 0 byte gonderen, konusmada dusuk gecikmeli akisli veya toplu VAD."""

    GECERLI_SOZ_KESME_MODLARI = ("akilli", "siraya_al", "kes", "yoksay")

    def __init__(
        self,
        mod: str = "akisli",
        sessizlik_ms: int = 600,
        taban_esik: int = 450,
        frame_ms: int = 20,
        preroll_ms: int = 300,
        min_konusma_ms: int = 160,
        max_konusma_sn: float = 30.0,
        soz_kesme_modu: str = "akilli",
        soz_kesme_sure_ms: int = 1400,
    ) -> None:
        temiz_mod = (mod or "akisli").strip().lower()
        self.mod = "toplu" if temiz_mod == "toplu" else "akisli"
        temiz_skm = (soz_kesme_modu or "akilli").strip().lower()
        self.soz_kesme_modu = (
            temiz_skm if temiz_skm in self.GECERLI_SOZ_KESME_MODLARI else "akilli"
        )
        self.frame_ms = max(1, int(frame_ms))
        self.taban_esik = int(taban_esik)
        self.sessizlik_limit = max(1, int(sessizlik_ms) // self.frame_ms)
        self.min_konusma_frame = max(1, int(min_konusma_ms) // self.frame_ms)
        self.max_toplam_frame = max(10, int((float(max_konusma_sn) * 1000.0) / self.frame_ms))
        self.kuyruk_frame = max(1, 200 // self.frame_ms)  # Toplu modda sonda ~200 ms nefes payi
        self.barge_in_limit = max(2, 160 // self.frame_ms)  # 8 frame = 160 ms kesintisiz soz kesme
        self.akisli_baslangic_frame = 2  # 40 ms: tek 20 ms hat tiklamasini eler
        self.soz_kesme_sure_ms = max(self.frame_ms, int(soz_kesme_sure_ms))
        self.soz_kesme_frame = max(1, self.soz_kesme_sure_ms // self.frame_ms)
        self.max_kuyruk_oge = 5
        self.max_kuyruk_byte = 20 * 32000  # En fazla ~20 sn @ 16kHz PCM16

        self.preroll: deque[bytes] = deque(maxlen=max(0, int(preroll_ms) // self.frame_ms))
        self.on_tampon: list[bytes] = []
        self.tampon: list[bytes] = []
        self.sira_kuyrugu: list[bytes] = []
        self.konusuyor: bool = False
        self.erteleme_kaydi: bool = False
        self.akis_aktif: bool = False
        self.konusma_frame_sayisi: int = 0
        self.sessiz_frame_sayisi: int = 0
        self.aktif_frame_sayisi: int = 0
        self.ardisik_konusma: int = 0
        self.gurultu_tabani: float = 120.0

    def _sifirla(self) -> None:
        self.on_tampon.clear()
        self.tampon.clear()
        self.konusuyor = False
        self.erteleme_kaydi = False
        self.akis_aktif = False
        self.konusma_frame_sayisi = 0
        self.sessiz_frame_sayisi = 0
        self.aktif_frame_sayisi = 0
        self.ardisik_konusma = 0

    def sifirla(self) -> None:
        """Aktif konusma tamponunu, erteleme durumunu ve sira kuyrugunu sifirlar."""
        self._sifirla()
        self.sira_kuyrugu.clear()

    def _kuyruga_ekle(self, ses: bytes) -> None:
        if not ses:
            return
        self.sira_kuyrugu.append(ses)
        while len(self.sira_kuyrugu) > self.max_kuyruk_oge:
            self.sira_kuyrugu.pop(0)
        toplam = sum(len(b) for b in self.sira_kuyrugu)
        while len(self.sira_kuyrugu) > 1 and toplam > self.max_kuyruk_byte:
            cikan = self.sira_kuyrugu.pop(0)
            toplam -= len(cikan)

    def siradaki_sesi_al(self) -> bytes | None:
        """Kuyrukta bekleyen kisa konusmalari birlestirip dondurur (aktif kayit yoksa)."""
        if not self.sira_kuyrugu or self.konusuyor:
            return None
        birlesik = b"".join(self.sira_kuyrugu)
        self.sira_kuyrugu.clear()
        return birlesik if birlesik else None

    def son_kuyruk_ogesini_cikar(self) -> bytes | None:
        """Kuyruktaki en son eklenen kisa konusmayi cikarip dondurur (bossa None)."""
        if not self.sira_kuyrugu:
            return None
        return self.sira_kuyrugu.pop()

    def _konusmayi_baslat(self) -> list[tuple[str, bytes | None]]:
        self.konusuyor = True
        self.erteleme_kaydi = False
        self.konusma_frame_sayisi = len(self.on_tampon)
        self.aktif_frame_sayisi = len(self.on_tampon)
        self.sessiz_frame_sayisi = 0
        self.ardisik_konusma = 0

        if self.mod == "akisli":
            baslangic_ses = b"".join(self.preroll) + b"".join(self.on_tampon)
            self.preroll.clear()
            self.on_tampon.clear()
            self.akis_aktif = True
            return [("start", baslangic_ses)]

        self.tampon = list(self.preroll) + list(self.on_tampon)
        self.preroll.clear()
        self.on_tampon.clear()
        self.akis_aktif = False
        return []

    def _erteleme_kaydini_baslat(self) -> None:
        self.konusuyor = True
        self.erteleme_kaydi = True
        self.akis_aktif = False
        self.tampon = list(self.preroll) + list(self.on_tampon)
        self.konusma_frame_sayisi = len(self.on_tampon)
        self.aktif_frame_sayisi = len(self.on_tampon)
        self.sessiz_frame_sayisi = 0
        self.ardisik_konusma = 0
        self.preroll.clear()
        self.on_tampon.clear()

    def _ertelemeden_canliya_gec(self) -> list[tuple[str, bytes | None]]:
        self.erteleme_kaydi = False
        kuyruk_parcalari = list(self.sira_kuyrugu)
        self.sira_kuyrugu.clear()

        if self.mod == "akisli":
            birlesik = b"".join(kuyruk_parcalari) + b"".join(self.tampon)
            self.tampon.clear()
            self.akis_aktif = True
            return [("start", birlesik)]

        if kuyruk_parcalari:
            self.tampon = kuyruk_parcalari + self.tampon
        self.akis_aktif = False
        return []

    def besle(self, pcm16k: bytes, rms: int, yanki_caliyor: bool) -> dict:
        """Her ses paketinde {"barge_in": bool, "eylemler": list[tuple[str, bytes | None]]} dondurur."""
        esik = max(self.taban_esik, int(self.gurultu_tabani * 2.5))

        if not self.konusuyor:
            if yanki_caliyor:
                if self.soz_kesme_modu == "yoksay":
                    self.on_tampon.clear()
                    self.ardisik_konusma = 0
                    return {"barge_in": False, "eylemler": []}

                # Yanki calarken hoparlor yankisini ele, gercek soz kesmeye hizli tepki ver
                if rms >= int(esik * 1.4):
                    self.on_tampon.append(pcm16k)
                    self.ardisik_konusma += 1
                    if self.ardisik_konusma >= self.barge_in_limit:
                        if self.soz_kesme_modu == "kes":
                            eylemler = self._konusmayi_baslat()
                            return {"barge_in": True, "eylemler": eylemler}

                        # "akilli" ve "siraya_al": henuz clear/start gondermeden yerelde tamponla
                        self._erteleme_kaydini_baslat()
                        if (
                            self.soz_kesme_modu == "akilli"
                            and self.konusma_frame_sayisi > self.soz_kesme_frame
                        ):
                            eylemler = self._ertelemeden_canliya_gec()
                            return {"barge_in": True, "eylemler": eylemler}
                        return {"barge_in": False, "eylemler": []}
                else:
                    if self.on_tampon:
                        self.preroll.extend(self.on_tampon)
                        self.on_tampon.clear()
                    self.ardisik_konusma = 0
                    self.preroll.append(pcm16k)
                return {"barge_in": False, "eylemler": []}

            # yanki_caliyor=False ve aktif kayit yok: kuyrukta bekleyen kisa soz varsa otomatik bosalt
            eylemler: list[tuple[str, bytes | None]] = []
            if self.sira_kuyrugu:
                siradaki = self.siradaki_sesi_al()
                if siradaki:
                    eylemler.append(("batch", siradaki))

            if rms >= esik:
                self.on_tampon.append(pcm16k)
                self.ardisik_konusma += 1
                if self.mod == "akisli":
                    if self.ardisik_konusma >= self.akisli_baslangic_frame:
                        eylemler.extend(self._konusmayi_baslat())
                    return {"barge_in": False, "eylemler": eylemler}
                # "toplu" modda konusmayi biriktirmeye basla; kisa tiklamalar bitiste elenir
                eylemler.extend(self._konusmayi_baslat())
                return {"barge_in": False, "eylemler": eylemler}

            if self.on_tampon:
                self.preroll.extend(self.on_tampon)
                self.on_tampon.clear()
            self.ardisik_konusma = 0
            self.preroll.append(pcm16k)
            self.gurultu_tabani = max(
                80.0, min(500.0, 0.95 * self.gurultu_tabani + 0.05 * min(rms, 600))
            )
            return {"barge_in": False, "eylemler": eylemler}

        # Erteleme kaydi (Yanki calarken "akilli" veya "siraya_al" modunda yerelde biriktiriliyor)
        if self.erteleme_kaydi:
            self.tampon.append(pcm16k)
            self.aktif_frame_sayisi += 1
            aktif_esik = int(esik * 1.2) if yanki_caliyor else esik
            if rms >= aktif_esik:
                self.konusma_frame_sayisi += 1
                self.sessiz_frame_sayisi = 0
            else:
                self.sessiz_frame_sayisi += 1

            # Durum 3: Arayan henuz konusurken Yanki konusmasini bitirdi -> temizce canliya/topluya gec
            if not yanki_caliyor:
                eylemler = self._ertelemeden_canliya_gec()
                if self.mod == "akisli":
                    if (
                        self.sessiz_frame_sayisi >= self.sessizlik_limit
                        or self.aktif_frame_sayisi >= self.max_toplam_frame
                    ):
                        eylemler.append(("end", None))
                        self._sifirla()
                    return {"barge_in": False, "eylemler": eylemler}

                if (
                    self.sessiz_frame_sayisi >= self.sessizlik_limit
                    or len(self.tampon) >= self.max_toplam_frame
                ):
                    if self.konusma_frame_sayisi >= self.min_konusma_frame:
                        fazla = max(0, self.sessiz_frame_sayisi - self.kuyruk_frame)
                        secilen = self.tampon[:-fazla] if fazla > 0 else list(self.tampon)
                        tum_ses = b"".join(secilen)
                        self._sifirla()
                        return {"barge_in": False, "eylemler": [("batch", tum_ses)]}
                    self._sifirla()
                    return {"barge_in": False, "eylemler": []}
                return {"barge_in": False, "eylemler": []}

            # Durum 1: "akilli" modda > soz_kesme_frame (~3 kelime) asildi -> gercek soz kesme (barge_in)
            if (
                self.soz_kesme_modu == "akilli"
                and self.konusma_frame_sayisi > self.soz_kesme_frame
            ):
                eylemler = self._ertelemeden_canliya_gec()
                return {"barge_in": True, "eylemler": eylemler}

            # Durum 2: Yanki hala calarken kisa konusma bitti -> siraya al, Yanki'yi kesme
            if (
                self.sessiz_frame_sayisi >= self.sessizlik_limit
                or len(self.tampon) >= self.max_toplam_frame
            ):
                if self.konusma_frame_sayisi >= self.min_konusma_frame:
                    fazla = max(0, self.sessiz_frame_sayisi - self.kuyruk_frame)
                    secilen = self.tampon[:-fazla] if fazla > 0 else list(self.tampon)
                    self._kuyruga_ekle(b"".join(secilen))
                    self._sifirla()
                    return {"barge_in": False, "eylemler": [("queued", None)]}
                self._sifirla()
                return {"barge_in": False, "eylemler": []}

            return {"barge_in": False, "eylemler": []}

        # Aktif konusma devam ediyor (canli akis veya toplu kayit)
        self.aktif_frame_sayisi += 1
        if rms >= esik:
            self.konusma_frame_sayisi += 1
            self.sessiz_frame_sayisi = 0
        else:
            self.sessiz_frame_sayisi += 1

        if self.mod == "akisli":
            if self.sessiz_frame_sayisi >= self.sessizlik_limit:
                self._sifirla()
                return {"barge_in": False, "eylemler": [("end", None)]}
            if self.aktif_frame_sayisi >= self.max_toplam_frame:
                eylemler = []
                if rms >= esik:
                    eylemler.append(("chunk", pcm16k))
                eylemler.append(("end", None))
                self._sifirla()
                return {"barge_in": False, "eylemler": eylemler}
            return {"barge_in": False, "eylemler": [("chunk", pcm16k)]}

        # "toplu" mod
        self.tampon.append(pcm16k)
        if self.sessiz_frame_sayisi >= self.sessizlik_limit or len(self.tampon) >= self.max_toplam_frame:
            if self.konusma_frame_sayisi >= self.min_konusma_frame:
                fazla = max(0, self.sessiz_frame_sayisi - self.kuyruk_frame)
                secilen = self.tampon[:-fazla] if fazla > 0 else list(self.tampon)
                tum_ses = b"".join(secilen)
                self._sifirla()
                return {"barge_in": False, "eylemler": [("batch", tum_ses)]}
            # Kisa oksuruk / tiklama -> Google'a 0 byte gonder
            self._sifirla()
            return {"barge_in": False, "eylemler": []}

        return {"barge_in": False, "eylemler": []}

    def flush_zorla(self) -> list[tuple[str, bytes | None]]:
        """Akis kapanirken acik kalan konusmayi sonlandirir."""
        if not self.konusuyor:
            if self.sira_kuyrugu:
                birlesik = b"".join(self.sira_kuyrugu)
                self.sifirla()
                return [("batch", birlesik)] if birlesik else []
            self.sifirla()
            return []

        if self.erteleme_kaydi:
            parcalar = list(self.sira_kuyrugu)
            if self.konusma_frame_sayisi >= self.min_konusma_frame:
                parcalar.extend(self.tampon)
            birlesik = b"".join(parcalar)
            self.sifirla()
            return [("batch", birlesik)] if birlesik else []

        if self.mod == "akisli":
            self._sifirla()
            return [("end", None)]
        if self.konusma_frame_sayisi >= self.min_konusma_frame:
            tum_ses = b"".join(self.tampon)
            self._sifirla()
            return [("batch", tum_ses)]
        self._sifirla()
        return []


def twilio_ulaw_to_gemini_pcm16k(
    ulaw_bytes: bytes,
    state,
    filtre: TelefonSesFiltresi | None = None,
) -> tuple[bytes, object]:
    """Twilio 8kHz u-law sesini istege bagli DSP temizlikle Gemini Live 16kHz PCM16 formatina donusturur."""
    if not ulaw_bytes:
        return b"", state
    pcm8k = audioop.ulaw2lin(ulaw_bytes, 2)
    if filtre is not None:
        pcm8k = filtre.isle(pcm8k)
    if not pcm8k:
        return b"", state
    return audioop.ratecv(pcm8k, 2, 1, 8000, 16000, state)


def mime_rate_coz(mime_type: str | None, varsayilan: int = 24000) -> int:
    """'audio/pcm;rate=24000' gibi MIME dizgisinden ornekleme hizini (8000..48000 Hz) cozer."""
    if not mime_type:
        return varsayilan
    eslesme = re.search(r"rate\s*=\s*(\d+)", str(mime_type), flags=re.IGNORECASE)
    if not eslesme:
        return varsayilan
    try:
        hz = int(eslesme.group(1))
    except (TypeError, ValueError):
        return varsayilan
    return max(8000, min(48000, hz))


def gemini_pcm24k_to_twilio_ulaw(
    pcm24k: bytes,
    state,
    kaynak_hz: int = 24000,
) -> tuple[bytes, object]:
    """Gemini Live PCM16 sesini tek-byte tasima ve dinamik hiz korumasiyla Twilio 8kHz u-law'a cevirir."""
    hz = max(8000, min(48000, int(kaynak_hz or 24000)))

    if isinstance(state, dict) and "ratecv" in state:
        ratecv_state = state.get("ratecv")
        artik = state.get("artik") or b""
        onceki_hz = state.get("hz")
        if onceki_hz != hz:
            ratecv_state = None
            artik = b""
    else:
        ratecv_state = state
        artik = b""

    veri = artik + (pcm24k or b"")
    if len(veri) % 2:
        yeni_artik = veri[-1:]
        veri = veri[:-1]
    else:
        yeni_artik = b""

    if not veri:
        return b"", {"ratecv": ratecv_state, "artik": yeni_artik, "hz": hz}

    if hz == 8000:
        pcm8k = veri
    else:
        pcm8k, ratecv_state = audioop.ratecv(veri, 2, 1, hz, 8000, ratecv_state)

    return audioop.lin2ulaw(pcm8k, 2), {"ratecv": ratecv_state, "artik": yeni_artik, "hz": hz}


class BeklemeMuzigi:
    """Twilio Media Streams icin 8 kHz u-law bekleme muzigini onceden paketleyip bellekte hazirlar."""

    def __init__(self, dosya_yolu: str | None = None, paket_boyutu: int = 160) -> None:
        if dosya_yolu is None:
            dosya_yolu = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bekleme.wav")
        self.dosya_yolu: str = dosya_yolu
        self.paket_boyutu: int = max(20, int(paket_boyutu))
        self.kaynak: str = "sentez"

        ulaw = self._wav_yukle(self.dosya_yolu)
        if ulaw:
            self.kaynak = "wav"
        else:
            ulaw = self._sentez_melodi_uret()
            self.kaynak = "sentez"

        sessiz_byte = audioop.lin2ulaw(b"\x00\x00", 2)
        boyut = self.paket_boyutu
        paketler: list[bytes] = []
        for i in range(0, len(ulaw), boyut):
            parca = ulaw[i : i + boyut]
            if len(parca) < boyut:
                parca = parca + (sessiz_byte * (boyut - len(parca)))
            paketler.append(parca)

        self.paketler: list[bytes] = paketler
        self.b64_paketler: list[str] = [base64.b64encode(p).decode("ascii") for p in paketler]
        self.sure_sn: float = (len(paketler) * boyut) / 8000.0

    @staticmethod
    def _wav_yukle(dosya_yolu: str) -> bytes | None:
        if not dosya_yolu or not os.path.isfile(dosya_yolu):
            return None
        try:
            with wave.open(dosya_yolu, "rb") as wf:
                kanallar = wf.getnchannels()
                ornek_genisligi = wf.getsampwidth()
                ornek_hizi = wf.getframerate()
                ham = wf.readframes(wf.getnframes())
            if not ham:
                return None
            if ornek_genisligi != 2:
                ham = audioop.lin2lin(ham, ornek_genisligi, 2)
            if kanallar == 2:
                ham = audioop.tomono(ham, 2, 0.5, 0.5)
            elif kanallar != 1:
                return None
            if ornek_hizi != 8000:
                ham, _ = audioop.ratecv(ham, 2, 1, ornek_hizi, 8000, None)
            if len(ham) % 2:
                ham = ham[:-1]
            if not ham:
                return None
            return audioop.lin2ulaw(ham, 2)
        except Exception:
            return None

    @staticmethod
    def _sentez_melodi_uret(sure_sn: float = 3.0) -> bytes:
        """WAV dosyasi yoksa yumusak ~3 sn ortam melodisi (8 kHz u-law) sentezler."""
        ornek_hizi = 8000
        toplam_ornek = max(160, int(sure_sn * ornek_hizi))
        notalar = (523.25, 659.25, 783.99, 659.25)  # C5 - E5 - G5 - E5
        nota_ornek = max(1, toplam_ornek // len(notalar))
        ornekler = array.array("h", [0] * toplam_ornek)

        for i in range(toplam_ornek):
            nota_idx = min(len(notalar) - 1, i // nota_ornek)
            yerel = i - (nota_idx * nota_ornek)
            t = i / float(ornek_hizi)
            faz = yerel / float(nota_ornek)
            zarf = math.sin(math.pi * faz) ** 1.4
            frekans = notalar[nota_idx]
            deger = 2200.0 * zarf * (
                0.75 * math.sin(2.0 * math.pi * frekans * t)
                + 0.25 * math.sin(2.0 * math.pi * (frekans * 0.5) * t)
            )
            iv = int(deger)
            if iv > 32000:
                iv = 32000
            elif iv < -32000:
                iv = -32000
            ornekler[i] = iv

        return audioop.lin2ulaw(ornekler.tobytes(), 2)
