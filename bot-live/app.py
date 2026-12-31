import asyncio
import audioop
import base64
from contextlib import asynccontextmanager
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlencode
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import VoiceResponse, Connect, Stream
from google import genai
from google.genai import types

from anlam_hakemi import AnlamHakemi
from guncel_bilgi import (
    google_search_araci,
    guncel_live_tool_bildirimleri,
    guncel_sistem_eki,
    hava_durumu,
)
from guvenlik import (
    DisAramaKoruma,
    StreamTokenYoneticisi,
    numara_anahtari,
    numara_eslesir_mi,
    twilio_imza_dogrula,
)
from konsol_ui import (
    CanliSohbetYazici,
    arama_basladi as ui_arama_basladi,
    arama_bitti as ui_arama_bitti,
    baslangic_paneli as ui_baslangic_paneli,
    hata as ui_hata,
    olay as ui_olay,
)
from ses_isleyici import (
    BeklemeMuzigi,
    MarkTakipci,
    TelefonSesFiltresi,
    YerelKonusmaToplayici,
    gemini_pcm24k_to_twilio_ulaw,
    mime_rate_coz,
    twilio_ulaw_to_gemini_pcm16k,
)
from yerel_stt import YerelSTT

api_key = os.environ.get("GEMINI_API_KEY")
if not api_key or api_key == "BURAYA_GEMINI_API_KEY":
    raise RuntimeError("GEMINI_API_KEY ayarlanmamis! baslat.ps1 icinde anahtarini yaz.")

genai_client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

_VARSAYILAN_LIVE_MODELLER = [
    "gemini-4-live",
    "gemini-3.8-live",
    "gemini-2.5-flash-native-audio-preview-12-2025",                              
    "gemini-2.5-flash-native-audio-latest",                                 
]
LIVE_MODEL = os.environ.get("LIVE_MODEL", "").strip()
LIVE_MODEL_LISTESI = (
    [LIVE_MODEL] + [m for m in _VARSAYILAN_LIVE_MODELLER if m != LIVE_MODEL]
    if LIVE_MODEL
    else list(_VARSAYILAN_LIVE_MODELLER)
)
LIVE_VOICE = os.environ.get("LIVE_VOICE", "Aoede").strip() or "Aoede"
SES_FILTRE = os.environ.get("SES_FILTRE", "true").strip().lower() not in ("0", "false", "hayir", "no")
TOKEN_TASARRUF_MODU = os.environ.get("TOKEN_TASARRUF_MODU", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
SESSIZLIK_MS = int(os.environ.get("SESSIZLIK_MS", "600") or "600")
GONDERIM_MODU = (os.environ.get("GONDERIM_MODU", "akisli") or "akisli").strip().lower()
KONUSMA_ESIK_RMS = int(os.environ.get("KONUSMA_ESIK_RMS", "450") or "450")
_GECERLI_SOZ_KESME_MODLARI = ("akilli", "siraya_al", "kes", "yoksay")
_ham_soz_kesme_modu = (os.environ.get("SOZ_KESME_MODU", "akilli") or "akilli").strip().lower()
SOZ_KESME_MODU = (
    _ham_soz_kesme_modu if _ham_soz_kesme_modu in _GECERLI_SOZ_KESME_MODLARI else "akilli"
)
SOZ_KESME_SURE_MS = max(200, int(os.environ.get("SOZ_KESME_SURE_MS", "1400") or "1400"))
BEKLEME_MUZIK = os.environ.get("BEKLEME_MUZIK", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
CALDIR_ARA_AKTIF = os.environ.get("CALDIR_ARA_AKTIF", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
GERI_ARAMA_GECIKME_SN = max(
    0.05, min(15.0, float(os.environ.get("GERI_ARAMA_GECIKME_SN", "3") or "3"))
)
LIVE_ANLAM_HAKEMI = os.environ.get("LIVE_ANLAM_HAKEMI", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
HAKEM_OTO_BASLAT = os.environ.get("HAKEM_OTO_BASLAT", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
TWILIO_IMZA_DOGRULA = os.environ.get("TWILIO_IMZA_DOGRULA", "true").strip().lower() not in (
    "0", "false", "no"
)
STREAM_TOKEN_TTL_SN = float(os.environ.get("STREAM_TOKEN_TTL_SN", "60") or "60")
_ham_stream_secret = (os.environ.get("STREAM_TOKEN_SECRET") or "").strip()
if not _ham_stream_secret or _ham_stream_secret.startswith("BURAYA_"):
    STREAM_TOKEN_SECRET = secrets.token_hex(32)
else:
    STREAM_TOKEN_SECRET = _ham_stream_secret

BOT_DIZIN = os.path.dirname(os.path.abspath(__file__))
POLITIKA_YOLU = os.environ.get("POLITIKA_YOLU") or os.path.join(BOT_DIZIN, "politika.json")
DIS_ARAMA_DURUM_YOLU = os.environ.get("DIS_ARAMA_DURUM_YOLU") or os.path.join(
    BOT_DIZIN, "dis_arama_durum.json"
)
token_yoneticisi = StreamTokenYoneticisi(secret=STREAM_TOKEN_SECRET, ttl_sn=STREAM_TOKEN_TTL_SN)
dis_arama_koruma = DisAramaKoruma(
    politika_yolu=POLITIKA_YOLU,
    durum_yolu=DIS_ARAMA_DURUM_YOLU,
)
bekleme_muzigi = BeklemeMuzigi() if BEKLEME_MUZIK else None
anlam_hakemi = AnlamHakemi()
yerel_stt = YerelSTT()

AKTIF_ARAMALAR: dict[str, tuple[str, str]] = {}
AKTIF_ARAMALAR_LOCK = threading.Lock()
BEKLEYEN_GERI_ARAMALAR: set[str] = set()
PANEL_MODU = False
OLAY_DINLEYICI = None


def olay_dinleyici_ayarla(fn) -> None:
    """Interaktif panel veya dis izleyici icin olay geri cagirimini ayarlar (None ile kapatir)."""
    global OLAY_DINLEYICI
    OLAY_DINLEYICI = fn


def _olay_bildir(tur: str, **veri) -> None:
    dinleyici = OLAY_DINLEYICI
    if callable(dinleyici):
        try:
            dinleyici(tur, veri)
        except Exception:
            pass


def _bool_cevir(deger) -> bool:
    if isinstance(deger, bool):
        return deger
    return str(deger or "").strip().lower() not in ("0", "false", "hayir", "no", "")


def ayarlari_getir() -> dict:
    """Calisma anindaki canli bot ayarlarini sozluk olarak dondurur."""
    return {
        "LIVE_VOICE": LIVE_VOICE,
        "LIVE_MODEL": LIVE_MODEL_LISTESI[0] if LIVE_MODEL_LISTESI else LIVE_MODEL,
        "LIVE_MODEL_LISTESI": list(LIVE_MODEL_LISTESI),
        "BEKLEME_MUZIK": BEKLEME_MUZIK,
        "SES_FILTRE": SES_FILTRE,
        "TOKEN_TASARRUF_MODU": TOKEN_TASARRUF_MODU,
        "GONDERIM_MODU": GONDERIM_MODU,
        "SESSIZLIK_MS": SESSIZLIK_MS,
        "KONUSMA_ESIK_RMS": KONUSMA_ESIK_RMS,
        "SOZ_KESME_MODU": SOZ_KESME_MODU,
        "SOZ_KESME_SURE_MS": SOZ_KESME_SURE_MS,
        "CALDIR_ARA_AKTIF": CALDIR_ARA_AKTIF,
        "GERI_ARAMA_GECIKME_SN": GERI_ARAMA_GECIKME_SN,
        "LIVE_ANLAM_HAKEMI": LIVE_ANLAM_HAKEMI,
        "PUBLIC_URL": os.environ.get("PUBLIC_URL", "").strip(),
        "VARSAYILAN_NUMARA": os.environ.get("VARSAYILAN_NUMARA", "").strip(),
        "TWILIO_IMZA_DOGRULA": TWILIO_IMZA_DOGRULA,
    }


def ayarlari_guncelle(**kwargs) -> dict:
    """Sunucuyu yeniden baslatmadan canli bot ayarlarini gunceller ve guncel sozlugu dondurur."""
    global LIVE_VOICE, LIVE_MODEL, LIVE_MODEL_LISTESI
    global BEKLEME_MUZIK, bekleme_muzigi, SES_FILTRE, TOKEN_TASARRUF_MODU
    global GONDERIM_MODU, SESSIZLIK_MS, KONUSMA_ESIK_RMS, TWILIO_IMZA_DOGRULA
    global SOZ_KESME_MODU, SOZ_KESME_SURE_MS
    global CALDIR_ARA_AKTIF, GERI_ARAMA_GECIKME_SN, LIVE_ANLAM_HAKEMI

    if "LIVE_VOICE" in kwargs and kwargs["LIVE_VOICE"] is not None:
        yeni_ses = str(kwargs["LIVE_VOICE"]).strip()
        if yeni_ses:
            LIVE_VOICE = yeni_ses
            os.environ["LIVE_VOICE"] = yeni_ses

    if "LIVE_MODEL" in kwargs and kwargs["LIVE_MODEL"] is not None:
        yeni_model = str(kwargs["LIVE_MODEL"]).strip()
        LIVE_MODEL = yeni_model
        os.environ["LIVE_MODEL"] = yeni_model
        if yeni_model:
            LIVE_MODEL_LISTESI = [yeni_model] + [
                m for m in _VARSAYILAN_LIVE_MODELLER if m != yeni_model
            ]
        else:
            LIVE_MODEL_LISTESI = list(_VARSAYILAN_LIVE_MODELLER)

    if "BEKLEME_MUZIK" in kwargs and kwargs["BEKLEME_MUZIK"] is not None:
        BEKLEME_MUZIK = _bool_cevir(kwargs["BEKLEME_MUZIK"])
        os.environ["BEKLEME_MUZIK"] = "true" if BEKLEME_MUZIK else "false"
        if BEKLEME_MUZIK and bekleme_muzigi is None:
            bekleme_muzigi = BeklemeMuzigi()

    if "SES_FILTRE" in kwargs and kwargs["SES_FILTRE"] is not None:
        SES_FILTRE = _bool_cevir(kwargs["SES_FILTRE"])
        os.environ["SES_FILTRE"] = "true" if SES_FILTRE else "false"

    if "TOKEN_TASARRUF_MODU" in kwargs and kwargs["TOKEN_TASARRUF_MODU"] is not None:
        TOKEN_TASARRUF_MODU = _bool_cevir(kwargs["TOKEN_TASARRUF_MODU"])
        os.environ["TOKEN_TASARRUF_MODU"] = "true" if TOKEN_TASARRUF_MODU else "false"

    if "GONDERIM_MODU" in kwargs and kwargs["GONDERIM_MODU"] is not None:
        mod_str = str(kwargs["GONDERIM_MODU"]).strip().lower()
        GONDERIM_MODU = "toplu" if mod_str == "toplu" else "akisli"
        os.environ["GONDERIM_MODU"] = GONDERIM_MODU

    if "SESSIZLIK_MS" in kwargs and kwargs["SESSIZLIK_MS"] is not None:
        SESSIZLIK_MS = max(100, int(kwargs["SESSIZLIK_MS"]))
        os.environ["SESSIZLIK_MS"] = str(SESSIZLIK_MS)

    if "KONUSMA_ESIK_RMS" in kwargs and kwargs["KONUSMA_ESIK_RMS"] is not None:
        KONUSMA_ESIK_RMS = max(50, int(kwargs["KONUSMA_ESIK_RMS"]))
        os.environ["KONUSMA_ESIK_RMS"] = str(KONUSMA_ESIK_RMS)

    if "SOZ_KESME_MODU" in kwargs and kwargs["SOZ_KESME_MODU"] is not None:
        mod_degeri = str(kwargs["SOZ_KESME_MODU"]).strip().lower()
        SOZ_KESME_MODU = (
            mod_degeri if mod_degeri in _GECERLI_SOZ_KESME_MODLARI else "akilli"
        )
        os.environ["SOZ_KESME_MODU"] = SOZ_KESME_MODU

    if "SOZ_KESME_SURE_MS" in kwargs and kwargs["SOZ_KESME_SURE_MS"] is not None:
        SOZ_KESME_SURE_MS = max(200, int(kwargs["SOZ_KESME_SURE_MS"]))
        os.environ["SOZ_KESME_SURE_MS"] = str(SOZ_KESME_SURE_MS)

    if "CALDIR_ARA_AKTIF" in kwargs and kwargs["CALDIR_ARA_AKTIF"] is not None:
        CALDIR_ARA_AKTIF = _bool_cevir(kwargs["CALDIR_ARA_AKTIF"])
        os.environ["CALDIR_ARA_AKTIF"] = "true" if CALDIR_ARA_AKTIF else "false"

    if "GERI_ARAMA_GECIKME_SN" in kwargs and kwargs["GERI_ARAMA_GECIKME_SN"] is not None:
        GERI_ARAMA_GECIKME_SN = max(0.05, min(15.0, float(kwargs["GERI_ARAMA_GECIKME_SN"])))
        os.environ["GERI_ARAMA_GECIKME_SN"] = str(GERI_ARAMA_GECIKME_SN)

    if "LIVE_ANLAM_HAKEMI" in kwargs and kwargs["LIVE_ANLAM_HAKEMI"] is not None:
        LIVE_ANLAM_HAKEMI = _bool_cevir(kwargs["LIVE_ANLAM_HAKEMI"])
        os.environ["LIVE_ANLAM_HAKEMI"] = "true" if LIVE_ANLAM_HAKEMI else "false"

    if "TWILIO_IMZA_DOGRULA" in kwargs and kwargs["TWILIO_IMZA_DOGRULA"] is not None:
        TWILIO_IMZA_DOGRULA = _bool_cevir(kwargs["TWILIO_IMZA_DOGRULA"])
        os.environ["TWILIO_IMZA_DOGRULA"] = "true" if TWILIO_IMZA_DOGRULA else "false"

    if "PUBLIC_URL" in kwargs and kwargs["PUBLIC_URL"] is not None:
        os.environ["PUBLIC_URL"] = str(kwargs["PUBLIC_URL"]).strip().rstrip("/")

    if "VARSAYILAN_NUMARA" in kwargs and kwargs["VARSAYILAN_NUMARA"] is not None:
        os.environ["VARSAYILAN_NUMARA"] = str(kwargs["VARSAYILAN_NUMARA"]).strip()

    return ayarlari_getir()


@asynccontextmanager
async def _yasam_dongusu(_app: FastAPI):
    if LIVE_ANLAM_HAKEMI and HAKEM_OTO_BASLAT:
        anlam_hakemi.arka_planda_hazirla()
        yerel_stt.arka_planda_hazirla()
    if not PANEL_MODU:
        if BEKLEME_MUZIK and bekleme_muzigi is not None:
            muzik_bilgi = f"Acik ({bekleme_muzigi.kaynak}, {bekleme_muzigi.sure_sn:.1f} sn)"
        else:
            muzik_bilgi = "Kapali"
        ara_sifre = os.environ.get("ARA_SIFRE", "").strip()
        if len(ara_sifre) >= 12:
            sifre_notu = f"ARA_SIFRE aktif ({len(ara_sifre)} karakter)"
        else:
            sifre_notu = "ARA_SIFRE tanimsiz veya zayif (<12 karakter)"
        ui_baslangic_paneli(
            port=os.environ.get("PORT", "6931"),
            public_url=os.environ.get("PUBLIC_URL", "").strip(),
            ses=LIVE_VOICE,
            mod=GONDERIM_MODU,
            sessizlik_ms=SESSIZLIK_MS,
            muzik_bilgi=muzik_bilgi,
            modeller=LIVE_MODEL_LISTESI,
            sifre_notu=sifre_notu,
        )
    yield


app = FastAPI(lifespan=_yasam_dongusu)

LANG = "tr-TR"
BILGILENDIRME_SESI = "Google.tr-TR-Chirp3-HD-Aoede"
BILGILENDIRME_METNI = (
    "Önemli bilgilendirme! Bu görüşme şu anda test sürecindedir. "
    "Bu aramadan dolayı sizden hiçbir şekilde ücret kesilmemektedir. "
    "Şimdi sizi yapay zeka asistanımız Yankı'ya bağlıyoruz."
)

REHBER_YOLU = os.path.join(BOT_DIZIN, "rehber.json")
REHBER_LOCK = threading.Lock()
MAX_NOT = 30

TEMEL_SYSTEM_PROMPT = (
    "Sen Yankı adında samimi, zeki, esprili ve meraklı bir Türkçe telefon sohbet arkadaşısın. "
    "Gerçek zamanlı sesli telefon görüşmesindesin; asla sıkıcı bir çağrı merkezi robotu gibi konuşma, "
    "'size nasıl yardımcı olabilirim' gibi kalıpları kullanma. "
    "Cevapların kısa, sıcak, akıcı ve tamamen doğal konuşma dilinde olsun (en fazla 1-3 cümle kur). "
    "Sohbeti canlı tut: her cevabında karşı tarafı konuşmaya teşvik eden, hoşuna gidebilecek, "
    "gülümsetecek veya merak uyandıracak tek bir doğal soru sor; üst üste birden fazla soru sorma. "
    "Karşı tarafı hiç tanımıyorsan sıcak bir şekilde adını, gününün nasıl geçtiğini, nelerle ilgilendiğini ve "
    "sevdiği şeyleri öğrenmeye çalış; öğrendiğin her ipucu üzerinden sohbeti derinleştir ve yeni şeyler keşfet. "
    "Karşı taraf bir sorun, stres veya kararsızlık paylaşırsa önce empati kur, sonra kısa ve gerçekten işe yarar "
    "bir çözüm fikri önerip ne düşündüğünü sor; sohbet modundaysa hafif espriler ve keyifli sorularla eğlendir. "
    "Araç kullanımı: Kişi adını söylerse 'isim_kaydet', kendisiyle ilgili kalıcı önemli bir bilgi (meslek, hobi, "
    "proje, randevu, sevdiği şeyler, dert ettiği konu vb.) paylaşırsa 'hafiza_ekle' aracını sessizce kullan. "
    "Sadece kullanıcı açıkça kaydetmeni veya silmeni isterse işlemi kısaca onayla; kendiliğinden not aldığında "
    "'hafızama kaydettim' diye robot gibi anons etme. Bir notu silmesini isterse 'hafiza_sil', tüm notları "
    "silmesini isterse 'tum_hafizayi_sil' aracını kullan. Her zaman Türkçe konuş. "
    "Karşı taraf düşünürken kısa duraksayıp cümlesini iki parça hâlinde söylerse (örneğin sen söze başlar "
    "başlamaz devam ederse) önceki yarım kalan sözü ile yeni devamını tek bir bütün cümle olarak birleştirip "
    "öyle cevap ver; ilk kısmı asla unutma veya atlama."
)


def rakamlari_al(numara: str) -> str:
    return re.sub(r"\D", "", numara or "")


def tr_kucult(metin: str) -> str:
    return (metin or "").replace("İ", "i").replace("I", "ı").lower()


def isim_temizle(isim: str) -> str:
    """İsimde yanlışlıkla '-+90...' gibi numara eki varsa temizler; sesli okuma sadece adı okur."""
    temiz = (isim or "").strip()
    return re.sub(r"\s*-\s*\+?\d[\d\s-]{6,}$", "", temiz).strip()


def kayit_numarasi_bul(anahtar: str, deger) -> str:
    """Kayıttan telefon numarasını çıkarır (önce 'numara' alanı, yoksa anahtardaki '-TelNo' kısmı)."""
    if isinstance(deger, dict) and str(deger.get("numara", "")).strip():
        return str(deger["numara"]).strip()
    if "-" in anahtar:
        sag = anahtar.rsplit("-", 1)[-1].strip()
        if len(rakamlari_al(sag)) >= 7:
            return sag
    return anahtar.strip()


def kayit_anahtari_olustur(isim: str, numara: str) -> str:
    """JSON anahtarını 'Isim-TelNo' biçiminde oluşturur (isim yoksa sadece TelNo)."""
    temiz_ad = isim_temizle(isim)
    temiz_no = (numara or "").strip()
    return f"{temiz_ad}-{temiz_no}" if temiz_ad else temiz_no


def kayit_normalize(deger, varsayilan_numara: str = "") -> dict:
    """Eski string ('Arda') veya 'numara' alanı olmayan dict formatını yeni yapıya çevirir."""
    no = (varsayilan_numara or "").strip()
    if isinstance(deger, str):
        return {"isim": isim_temizle(deger), "numara": no, "ton": "", "notlar": []}
    if isinstance(deger, dict):
        notlar = deger.get("notlar", [])
        if not isinstance(notlar, list):
            notlar = []
        kayit_no = str(deger.get("numara", "")).strip() or no
        return {
            "isim": isim_temizle(str(deger.get("isim", ""))),
            "numara": kayit_no,
            "ton": str(deger.get("ton", "")).strip(),
            "notlar": [str(n).strip() for n in notlar if str(n).strip()],
        }
    return {"isim": "", "numara": no, "ton": "", "notlar": []}


def _rehber_yukle_kilitsiz() -> dict:
    for enc in ("utf-8-sig", "cp1254"):
        try:
            with open(REHBER_YOLU, "r", encoding=enc) as f:
                veri = json.load(f)
                return veri if isinstance(veri, dict) else {}
        except FileNotFoundError:
            return {}
        except UnicodeDecodeError:
            continue
        except Exception as e:
            ui_hata(f"Rehber okunamadi: {e}")
            return {}
    return {}


def _rehber_kaydet_kilitsiz(rehber: dict) -> None:
    gecici_yol = REHBER_YOLU + ".tmp"
    with open(gecici_yol, "w", encoding="utf-8") as f:
        json.dump(rehber, f, ensure_ascii=False, indent=2)
    os.replace(gecici_yol, REHBER_YOLU)


def _eslesen_anahtar_bul(rehber: dict, arayan_no: str) -> str | None:
    arayan_rakam = rakamlari_al(arayan_no)
    if not arayan_rakam:
        return None

    for anahtar, deger in rehber.items():
        if rakamlari_al(kayit_numarasi_bul(anahtar, deger)) == arayan_rakam:
            return anahtar

    if len(arayan_rakam) >= 10:
        son10 = arayan_rakam[-10:]
        for anahtar, deger in rehber.items():
            tel_rakam = rakamlari_al(kayit_numarasi_bul(anahtar, deger))
            if len(tel_rakam) >= 10 and tel_rakam[-10:] == son10:
                return anahtar

    return None


def kisi_bilgisi_getir(arayan_no: str) -> dict:
    with REHBER_LOCK:
        rehber = _rehber_yukle_kilitsiz()
        anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
        if not anahtar:
            return {"isim": "", "numara": (arayan_no or "").strip(), "ton": "", "notlar": []}
        deger = rehber[anahtar]
        return kayit_normalize(deger, kayit_numarasi_bul(anahtar, deger))


def kisi_kayitli_mi(arayan_no: str) -> bool:
    """Numaranın rehber.json içinde daha önce kayıtlı olup olmadığını döndürür."""
    with REHBER_LOCK:
        rehber = _rehber_yukle_kilitsiz()
        return _eslesen_anahtar_bul(rehber, arayan_no) is not None


def rehber_listele() -> list[dict]:
    """rehber.json icindeki tum kayitlari normalize edilmis liste olarak dondurur."""
    with REHBER_LOCK:
        rehber = _rehber_yukle_kilitsiz()
        sonuc: list[dict] = []
        for anahtar, deger in rehber.items():
            no = kayit_numarasi_bul(anahtar, deger)
            norm = kayit_normalize(deger, no)
            sonuc.append(
                {
                    "anahtar": anahtar,
                    "isim": norm["isim"],
                    "numara": norm["numara"],
                    "ton": norm["ton"],
                    "notlar": list(norm["notlar"]),
                }
            )
        return sonuc


def rehber_kisi_kaydet(numara: str, isim: str, ton: str = "") -> dict:
    """Kisiyi rehber.json icine atomik olarak ekler veya gunceller (mevcut notlari korur)."""
    temiz_no = (numara or "").strip()
    if len(rakamlari_al(temiz_no)) < 7:
        raise ValueError("Gecerli bir telefon numarasi girin (en az 7 rakam).")
    temiz_ad = isim_temizle(isim)
    temiz_ton = (ton or "").strip()

    with REHBER_LOCK:
        rehber = _rehber_yukle_kilitsiz()
        eski_anahtar = _eslesen_anahtar_bul(rehber, temiz_no)
        if eski_anahtar:
            deger = rehber[eski_anahtar]
            kayit = kayit_normalize(deger, kayit_numarasi_bul(eski_anahtar, deger))
            kayit["numara"] = temiz_no
        else:
            kayit = kayit_normalize({}, temiz_no)

        if temiz_ad:
            kayit["isim"] = temiz_ad
        if temiz_ton or not eski_anahtar:
            kayit["ton"] = temiz_ton

        yeni_anahtar = kayit_anahtari_olustur(kayit["isim"], kayit["numara"])
        if eski_anahtar and eski_anahtar != yeni_anahtar:
            rehber.pop(eski_anahtar, None)
        rehber[yeni_anahtar] = kayit
        _rehber_kaydet_kilitsiz(rehber)
        return {
            "anahtar": yeni_anahtar,
            "isim": kayit["isim"],
            "numara": kayit["numara"],
            "ton": kayit["ton"],
            "notlar": list(kayit["notlar"]),
        }


def arayan_araclari_olustur(arayan_no: str) -> dict:
    """Sadece bu numaraya yetkili hafıza araçlarını isim -> fonksiyon sözlüğü olarak üretir."""
    if len(rakamlari_al(arayan_no)) < 7:
        return {}

    def _kayit_al_ve_hazirla(rehber: dict) -> tuple[str | None, dict]:
        eski_anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
        if eski_anahtar:
            deger = rehber[eski_anahtar]
            numara = kayit_numarasi_bul(eski_anahtar, deger)
            kayit = kayit_normalize(deger, numara)
        else:
            kayit = kayit_normalize({}, arayan_no.strip())
        return eski_anahtar, kayit

    def _kaydi_yaz(rehber: dict, eski_anahtar: str | None, kayit: dict) -> str:
        yeni_anahtar = kayit_anahtari_olustur(kayit["isim"], kayit["numara"])
        if eski_anahtar and eski_anahtar != yeni_anahtar:
            rehber.pop(eski_anahtar, None)
        rehber[yeni_anahtar] = kayit
        _rehber_kaydet_kilitsiz(rehber)
        return yeni_anahtar

    def hafiza_ekle(bilgi: str) -> str:
        temiz = (bilgi or "").strip()
        if not temiz:
            return "Hata: Kaydedilecek bilgi boş."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            eski_anahtar, kayit = _kayit_al_ve_hazirla(rehber)

            mevcut_kucuk = {tr_kucult(n) for n in kayit["notlar"]}
            if tr_kucult(temiz) not in mevcut_kucuk:
                kayit["notlar"].append(temiz)
                if len(kayit["notlar"]) > MAX_NOT:
                    kayit["notlar"] = kayit["notlar"][-MAX_NOT:]
                yeni_anahtar = _kaydi_yaz(rehber, eski_anahtar, kayit)
                ui_olay("Hafiza", f"+ {temiz}")
                return f"Kaydedildi: {temiz}"
            return f"Bu bilgi zaten kayıtlı: {temiz}"

    def hafiza_sil(silinecek_ifade: str) -> str:
        hedef = (silinecek_ifade or "").strip()
        if not hedef:
            return "Hata: Silinecek ifade boş."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            eski_anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
            if not eski_anahtar:
                return "Bu numara için kayıtlı not bulunamadı."

            deger = rehber[eski_anahtar]
            kayit = kayit_normalize(deger, kayit_numarasi_bul(eski_anahtar, deger))
            notlar = kayit["notlar"]
            if not notlar:
                return "Kayıtlı not yok."

            silinenler = []
            if hedef.isdigit():
                idx = int(hedef) - 1
                if 0 <= idx < len(notlar):
                    silinenler.append(notlar.pop(idx))
            else:
                hedef_kucuk = tr_kucult(hedef)
                kalanlar = []
                for n in notlar:
                    if hedef_kucuk in tr_kucult(n):
                        silinenler.append(n)
                    else:
                        kalanlar.append(n)
                kayit["notlar"] = kalanlar

            if not silinenler:
                return f"'{hedef}' ile eşleşen bir not bulunamadı."

            yeni_anahtar = _kaydi_yaz(rehber, eski_anahtar, kayit)
            ui_olay("Hafiza", f"- {', '.join(silinenler)}")
            return f"Silindi: {', '.join(silinenler)}"

    def tum_hafizayi_sil() -> str:
        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            eski_anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
            if not eski_anahtar:
                return "Zaten kayıtlı not yok."
            deger = rehber[eski_anahtar]
            kayit = kayit_normalize(deger, kayit_numarasi_bul(eski_anahtar, deger))
            kayit["notlar"] = []
            yeni_anahtar = _kaydi_yaz(rehber, eski_anahtar, kayit)
            ui_olay("Hafiza", "Tum notlar silindi.")
            return "Tüm notlar silindi."

    def isim_kaydet(yeni_isim: str) -> str:
        ad = isim_temizle(yeni_isim)
        if not ad:
            return "Hata: İsim boş olamaz."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            eski_anahtar, kayit = _kayit_al_ve_hazirla(rehber)
            kayit["isim"] = ad
            yeni_anahtar = _kaydi_yaz(rehber, eski_anahtar, kayit)
            ui_olay("Hafiza", f"Isim kaydedildi: {ad}")
            return f"İsim '{ad}' olarak kaydedildi ({yeni_anahtar})."

    return {
        "hafiza_ekle": hafiza_ekle,
        "hafiza_sil": hafiza_sil,
        "tum_hafizayi_sil": tum_hafizayi_sil,
        "isim_kaydet": isim_kaydet,
    }


def live_tool_tanimlari(hafiza_aktif: bool = True) -> types.Tool:
    bildirimler: list[types.FunctionDeclaration] = []
    if hafiza_aktif:
        bildirimler.extend(
            [
                types.FunctionDeclaration(
                    name="hafiza_ekle",
                    description="Kişinin kalıcı hafızasına yeni ve kısa bir not ekler.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "bilgi": types.Schema(
                                type=types.Type.STRING,
                                description="Kaydedilecek kısa ve net bilgi (ör. 'Yarın 15:00 dişçi randevusu var').",
                            )
                        },
                        required=["bilgi"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="hafiza_sil",
                    description="Kişinin kalıcı hafızasından eşleşen notu siler.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "silinecek_ifade": types.Schema(
                                type=types.Type.STRING,
                                description="Silinecek notun sıra numarası (ör. '1') veya anahtar kelime (ör. 'dişçi').",
                            )
                        },
                        required=["silinecek_ifade"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="tum_hafizayi_sil",
                    description="Kişinin tüm kalıcı notlarını temizler (ismi ve tonu korunur).",
                    parameters=types.Schema(type=types.Type.OBJECT, properties={}),
                ),
                types.FunctionDeclaration(
                    name="isim_kaydet",
                    description="Kişinin rehberdeki adını kaydeder veya günceller.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "yeni_isim": types.Schema(
                                type=types.Type.STRING,
                                description="Kişinin adı (ör. 'Emre' veya 'Ahmet Bey').",
                            )
                        },
                        required=["yeni_isim"],
                    ),
                ),
            ]
        )
    bildirimler.extend(guncel_live_tool_bildirimleri())
    return types.Tool(function_declarations=bildirimler)


def sistem_talimati_olustur(kisi: dict) -> str:
    ekler = []
    if kisi["isim"]:
        ekler.append(f"Konuştuğun kişinin adı: {kisi['isim']}. Doğal oldukça ismiyle hitap et.")
    if kisi["ton"]:
        ekler.append(f"Bu kişiyle konuşma tonun: {kisi['ton']}.")
    if kisi["notlar"]:
        numarali = "\n".join(f"{i + 1}. {n}" for i, n in enumerate(kisi["notlar"]))
        ekler.append(
            f"Bu kişi hakkındaki kayıtlı hafıza notların (hepsini robot gibi sıralama, sohbete doğal yedir):\n{numarali}"
        )
    else:
        ekler.append("Bu kişi hakkında henüz kayıtlı hafıza notu yok.")
    if not kisi["isim"] and not kisi["notlar"]:
        ekler.append(
            "Bu kişiyi henüz tanımıyorsun: adını, ilgi alanlarını ve o anki ruh hâlini samimi şekilde öğrenmeye çalış; "
            "öğrendikçe 'isim_kaydet' ve 'hafiza_ekle' kullan."
        )
    ekler.append(guncel_sistem_eki(canli_google_arama=True))
    return TEMEL_SYSTEM_PROMPT + "\n\n" + "\n".join(ekler)


def acilis_direktifi_olustur(kisi: dict, ozel_mesaj: str) -> str:
    if ozel_mesaj:
        return (
            f"Telefon yeni açıldı. Karşı tarafa şu açılış mesajını doğal ve sıcak bir sesle söyle, "
            f"ardından onu dinle: '{ozel_mesaj}'"
        )
    if kisi["isim"] and kisi["notlar"]:
        return (
            f"Telefon yeni açıldı. {kisi['isim']} adlı tanıdığın kişiyi samimi ve enerjik şekilde "
            f"selamla, kendini kısaca Yankı olarak hatırlat ve sohbeti açan keyifli tek bir soru sor."
        )
    if kisi["isim"]:
        return (
            f"Telefon yeni açıldı. {kisi['isim']} adlı kişiyi sıcak ve samimi şekilde selamla, "
            f"adının Yankı olduğunu söyle ve keyifli bir sohbet açan tek bir soru sor."
        )
    return (
        "Telefon yeni açıldı. Bu kişiyi henüz tanımıyorsun. Samimi ve sıcak şekilde merhaba de, "
        "adının Yankı olduğunu söyle ve adını ile gününün nasıl geçtiğini merak eden tek bir doğal soru sor."
    )


def _public_base_url(request: Request) -> str:
    env_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if env_url and "BURAYA_" not in env_url and "SUNUCU_IP_VEYA_DOMAIN" not in env_url:
        return env_url
    host = request.headers.get("host", "127.0.0.1:6931")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme or "https")
    return f"{proto}://{host}".rstrip("/")


def _tam_public_url(request: Request) -> str:
    return (
        _public_base_url(request)
        + request.url.path
        + ("?" + request.url.query if request.url.query else "")
    )


def _istemci_ip_al(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        ilk = xff.split(",")[0].strip()
        if ilk:
            return ilk
    if request.client and request.client.host:
        return str(request.client.host)
    return "bilinmeyen"


async def _istek_verisi_al(request: Request) -> tuple[dict, dict]:
    """Query param disindaki form veya JSON govdesini guvenli bicimde okur."""
    form: dict = {}
    body_json: dict = {}
    if request.method in ("POST", "PUT", "PATCH"):
        ct = (request.headers.get("content-type") or "").lower()
        if "application/json" in ct:
            try:
                veri = await request.json()
                if isinstance(veri, dict):
                    body_json = veri
            except Exception:
                body_json = {}
        else:
            try:
                form = dict(await request.form())
            except Exception:
                form = {}
    return form, body_json


def _twilio_imza_kontrol(request: Request, form_params: dict) -> Response | None:
    if not TWILIO_IMZA_DOGRULA:
        return None
    tam_url = _tam_public_url(request)
    signature = request.headers.get("X-Twilio-Signature", "")
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if not twilio_imza_dogrula(tam_url, form_params, signature, auth_token):
        ui_olay("Guvenlik", f"Gecersiz veya eksik Twilio imzasi ({request.url.path})")
        return Response(content="Gecersiz Twilio imzasi.", status_code=403, media_type="text/plain")
    return None


def _ws_media_url(public_base: str) -> str:
    if public_base.startswith("https://"):
        return "wss://" + public_base[len("https://"):] + "/media-stream"
    if public_base.startswith("http://"):
        ui_olay(
            "Sistem",
            "PUBLIC_URL http:// ile basliyor; Twilio Media Streams icin https:// (wss://) gerekir.",
        )
        return "ws://" + public_base[len("http://"):] + "/media-stream"
    return f"wss://{public_base}/media-stream"


@app.get("/")
def saglik():
    return Response(
        content="Yanki bot-live calisiyor (Twilio Media Streams + Gemini Live API + Hafiza).",
        media_type="text/plain",
    )


@app.post("/voice")
@app.post("/webhook")
@app.post("/incoming")
@app.post("/")
async def arama_basladi(request: Request):
    form = await request.form()
    form_dict = {str(k): str(v) for k, v in form.items()}
    imza_hata = _twilio_imza_kontrol(request, form_dict)
    if imza_hata is not None:
        return imza_hata

    qp = request.query_params

    yon = str(form_dict.get("Direction") or qp.get("Direction") or "inbound").strip()
    if yon.lower().startswith("outbound"):
        karsi_no = str(form_dict.get("To") or qp.get("To") or "").strip()
    else:
        karsi_no = str(form_dict.get("From") or qp.get("From") or "").strip()

    call_sid = str(form_dict.get("CallSid") or qp.get("CallSid") or "").strip()
    ozel_mesaj = str(qp.get("mesaj") or form_dict.get("mesaj") or "").strip()
    kayitli = kisi_kayitli_mi(karsi_no)
    kisi = kisi_bilgisi_getir(karsi_no)

    if call_sid:
        with AKTIF_ARAMALAR_LOCK:
            AKTIF_ARAMALAR[call_sid] = (kisi["isim"], karsi_no)

    base_url = _public_base_url(request)
    ws_url = _ws_media_url(base_url)
    ui_olay("Arama", f"Cagri baglaniyor ({yon}): {kisi['isim'] or karsi_no or 'Bilinmeyen'}")

    stream_token = token_yoneticisi.uret(
        {
            "karsi_no": karsi_no,
            "yon": yon,
            "ozel_mesaj": ozel_mesaj,
            "call_sid": call_sid,
        }
    )

    vr = VoiceResponse()
    if not kayitli:
        vr.say(BILGILENDIRME_METNI, voice=BILGILENDIRME_SESI, language=LANG)
        vr.pause(length=1)

    connect = Connect()
    stream = Stream(url=ws_url)
    stream.parameter(name="stream_token", value=stream_token)
    connect.append(stream)
    vr.append(connect)

    return Response(content=str(vr), media_type="text/xml")


def _gecikmeli_geri_ara(hedef_no: str, anahtar: str, gecikme_sn: float) -> None:
    try:
        time.sleep(gecikme_sn)
        account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
        auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
        twilio_no = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
        public_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
        if (
            not account_sid
            or account_sid.startswith("BURAYA_")
            or not auth_token
            or auth_token.startswith("BURAYA_")
            or not twilio_no
            or twilio_no.startswith("BURAYA_")
            or not public_url.startswith("https://")
        ):
            ui_hata("Caldir-ara geri arama baslatilamadi: Twilio veya https PUBLIC_URL ayarlari eksik.")
            return

        tw_client = TwilioClient(account_sid, auth_token)
        arama = tw_client.calls.create(
            to=hedef_no,
            from_=twilio_no,
            url=f"{public_url}/voice",
            status_callback=f"{public_url}/durum",
            status_callback_event=["initiated", "ringing", "answered", "completed"],
        )
        dis_arama_koruma.arama_kaydet(
            hedef_no=hedef_no,
            call_sid=arama.sid,
            istemci_ip="twilio-caldir-ara",
        )
        kisi = kisi_bilgisi_getir(hedef_no)
        if arama.sid:
            with AKTIF_ARAMALAR_LOCK:
                AKTIF_ARAMALAR[arama.sid] = (kisi["isim"], hedef_no)
        ui_olay("CaldirAra", f"Geri arama baslatildi: {hedef_no} (SID={arama.sid})")
        _olay_bildir("araniyor", call_sid=arama.sid, numara=hedef_no, isim=kisi["isim"])
    except Exception as e:
        ui_hata(f"Caldir-ara geri arama hatasi ({hedef_no}): {e}")
    finally:
        with AKTIF_ARAMALAR_LOCK:
            BEKLEYEN_GERI_ARAMALAR.discard(anahtar)


@app.post("/caldir-ara")
async def caldir_ara(request: Request):
    form = await request.form()
    form_dict = {str(k): str(v) for k, v in form.items()}
    imza_hata = _twilio_imza_kontrol(request, form_dict)
    if imza_hata is not None:
        return imza_hata

    vr = VoiceResponse()
    vr.reject(reason="busy")
    red_yanit = Response(content=str(vr), media_type="text/xml")

    if not CALDIR_ARA_AKTIF:
        return red_yanit

    qp = request.query_params
    yon = str(form_dict.get("Direction") or qp.get("Direction") or "inbound").strip()
    if yon.lower().startswith("outbound"):
        return red_yanit

    from_no = str(form_dict.get("From") or qp.get("From") or "").strip()
    if len(rakamlari_al(from_no)) < 7:
        return red_yanit

    twilio_no = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
    if twilio_no and numara_eslesir_mi(from_no, twilio_no):
        return red_yanit

    anahtar = numara_anahtari(from_no)
    if not anahtar:
        return red_yanit

    with AKTIF_ARAMALAR_LOCK:
        zaten_var = anahtar in BEKLEYEN_GERI_ARAMALAR or any(
            numara_eslesir_mi(from_no, aktif_no) for _, aktif_no in AKTIF_ARAMALAR.values()
        )
    if zaten_var:
        ui_olay("CaldirAra", f"Zaten aktif/bekleyen geri arama var: {from_no}")
        return red_yanit

    izinli, durum_kodu, sebep = dis_arama_koruma.izin_ve_limit_kontrol(from_no, "twilio-caldir-ara")
    if not izinli:
        ui_olay("Guvenlik", f"Caldir-ara engellendi ({durum_kodu}): {from_no} | {sebep}")
        return red_yanit

    with AKTIF_ARAMALAR_LOCK:
        if anahtar in BEKLEYEN_GERI_ARAMALAR:
            return red_yanit
        BEKLEYEN_GERI_ARAMALAR.add(anahtar)

    ui_olay("CaldirAra", f"Cagri mesgule alindi, {GERI_ARAMA_GECIKME_SN:g} sn sonra geri aranacak: {from_no}")
    threading.Thread(
        target=_gecikmeli_geri_ara,
        args=(from_no, anahtar, GERI_ARAMA_GECIKME_SN),
        name=f"caldir-ara-{anahtar}",
        daemon=True,
    ).start()
    return red_yanit


@app.post("/durum")
async def arama_durumu(request: Request):
    form = await request.form()
    form_dict = {str(k): str(v) for k, v in form.items()}
    imza_hata = _twilio_imza_kontrol(request, form_dict)
    if imza_hata is not None:
        return imza_hata

    call_sid = str(form_dict.get("CallSid") or "").strip()
    durum = str(form_dict.get("CallStatus") or "").strip()
    yon = str(form_dict.get("Direction") or "").strip()

    def _arama_bilgisi_al(cikar: bool = False) -> tuple[str, str]:
        with AKTIF_ARAMALAR_LOCK:
            isim_k, no_k = (
                AKTIF_ARAMALAR.pop(call_sid, ("", ""))
                if cikar
                else AKTIF_ARAMALAR.get(call_sid, ("", ""))
            )
        if not no_k:
            if yon.lower().startswith("outbound"):
                no_k = str(form_dict.get("To") or "").strip()
            else:
                no_k = str(form_dict.get("From") or form_dict.get("To") or "").strip()
            if no_k and not isim_k:
                isim_k = kisi_bilgisi_getir(no_k).get("isim", "")
        return isim_k, no_k

    if durum == "ringing":
        isim, numara = _arama_bilgisi_al(cikar=False)
        etiket_str = isim or numara or call_sid
        ui_olay("Durum", f"Telefon caliyor... ({etiket_str})")
        _olay_bildir("caliyor", call_sid=call_sid, numara=numara, isim=isim)
    elif durum in ("in-progress", "answered"):
        isim, numara = _arama_bilgisi_al(cikar=False)
        ui_olay("Durum", "Telefon acildi, Yanki baglaniyor...")
        _olay_bildir("acildi", call_sid=call_sid, numara=numara, isim=isim, yon=yon)
    elif durum == "completed":
        sure_ham = str(form_dict.get("CallDuration") or "0").strip()
        try:
            sure_sn = max(0, int(float(sure_ham)))
        except ValueError:
            sure_sn = 0
        gercek_maliyet = dis_arama_koruma.arama_maliyeti_guncelle(call_sid, sure_sn)
        isim, numara = _arama_bilgisi_al(cikar=True)
        ui_arama_bitti(
            isim=isim,
            numara=numara or call_sid,
            sure_sn=sure_sn,
            maliyet_usd=gercek_maliyet,
            durum=durum,
        )
        _olay_bildir(
            "bitti",
            call_sid=call_sid,
            numara=numara,
            isim=isim,
            durum=durum,
            sure_sn=sure_sn,
            maliyet_usd=gercek_maliyet,
        )
    elif durum in ("canceled", "failed", "busy", "no-answer"):
        isim, numara = _arama_bilgisi_al(cikar=True)
        ui_arama_bitti(isim=isim, numara=numara or call_sid, durum=durum)
        _olay_bildir(
            "bitti",
            call_sid=call_sid,
            numara=numara,
            isim=isim,
            durum=durum,
            sure_sn=0,
            maliyet_usd=0.0,
        )
    return Response(status_code=204)


@app.post("/ret-ekle")
async def ret_listesine_ekle(request: Request):
    form, body_json = await _istek_verisi_al(request)
    qp = request.query_params

    beklenen_sifre = os.environ.get("ARA_SIFRE", "")
    gelen_sifre = str(
        qp.get("sifre")
        or form.get("sifre")
        or body_json.get("sifre")
        or request.headers.get("x-ara-sifre")
        or ""
    )
    sifre_ok, sifre_mesaj = dis_arama_koruma.sifre_dogrula(gelen_sifre, beklenen_sifre)
    if not sifre_ok:
        return Response(content=sifre_mesaj, status_code=403, media_type="text/plain")

    numara = str(qp.get("numara") or form.get("numara") or body_json.get("numara") or "").strip()
    if not numara:
        return Response(content="Ret listesine eklenecek numara eksik.", status_code=400, media_type="text/plain")

    eklendi = dis_arama_koruma.ret_ekle(numara)
    if not eklendi:
        return Response(content="Gecersiz telefon numarasi.", status_code=400, media_type="text/plain")

    ui_olay("Guvenlik", f"Ret listesine eklendi: {numara}")
    return JSONResponse(
        content={"ok": True, "numara": numara, "mesaj": f"Numara ret listesine eklendi: {numara}"},
        status_code=200,
    )


@app.get("/arama-durumu")
async def dis_arama_durumu(request: Request):
    qp = request.query_params
    beklenen_sifre = os.environ.get("ARA_SIFRE", "")
    gelen_sifre = str(qp.get("sifre") or request.headers.get("x-ara-sifre") or "")
    sifre_ok, sifre_mesaj = dis_arama_koruma.sifre_dogrula(gelen_sifre, beklenen_sifre)
    if not sifre_ok:
        return Response(content=sifre_mesaj, status_code=403, media_type="text/plain")

    return JSONResponse(content=dis_arama_koruma.durum_ozeti(), status_code=200)


@app.api_route("/beni-ara", methods=["GET", "POST"])
async def beni_ara(request: Request):
    form, body_json = await _istek_verisi_al(request)
    qp = request.query_params

    beklenen_sifre = os.environ.get("ARA_SIFRE", "")
    gelen_sifre = str(
        qp.get("sifre")
        or form.get("sifre")
        or body_json.get("sifre")
        or request.headers.get("x-ara-sifre")
        or ""
    )
    sifre_ok, sifre_mesaj = dis_arama_koruma.sifre_dogrula(gelen_sifre, beklenen_sifre)
    if not sifre_ok:
        return Response(content=sifre_mesaj, status_code=403, media_type="text/plain")

    hedef_no = str(
        qp.get("numara")
        or form.get("numara")
        or body_json.get("numara")
        or os.environ.get("VARSAYILAN_NUMARA", "")
    ).strip()
    if not hedef_no:
        return Response(content="Hedef numara eksik.", status_code=400, media_type="text/plain")

    istemci_ip = _istemci_ip_al(request)
    izinli, durum_kodu, sebep = dis_arama_koruma.izin_ve_limit_kontrol(hedef_no, istemci_ip)
    if not izinli:
        ui_olay("Guvenlik", f"Dis arama engellendi ({durum_kodu}): {hedef_no} | {sebep}")
        return Response(content=sebep, status_code=durum_kodu, media_type="text/plain")

    ozel_mesaj = str(qp.get("mesaj") or form.get("mesaj") or body_json.get("mesaj") or "").strip()

    account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    twilio_no = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
    public_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")

    eksikler = []
    if not account_sid or account_sid.startswith("BURAYA_"):
        eksikler.append("TWILIO_ACCOUNT_SID")
    if not auth_token or auth_token.startswith("BURAYA_"):
        eksikler.append("TWILIO_AUTH_TOKEN")
    if not twilio_no or twilio_no.startswith("BURAYA_"):
        eksikler.append("TWILIO_FROM_NUMBER")
    if not public_url or "BURAYA_" in public_url or "SUNUCU_IP_VEYA_DOMAIN" in public_url:
        eksikler.append("PUBLIC_URL")

    if eksikler:
        return Response(
            content=f"baslat.ps1 icinde su Twilio ayarlari eksik veya varsayilan degerde: {', '.join(eksikler)}",
            status_code=500,
            media_type="text/plain",
        )

    if not public_url.startswith("https://"):
        return Response(
            content=(
                "Twilio Media Streams icin PUBLIC_URL mutlaka https:// (wss://) olmali. "
                "Ornek: cloudflared tunnel --url http://127.0.0.1:6931 ile aldigin https://... adresini yaz."
            ),
            status_code=400,
            media_type="text/plain",
        )

    voice_url = f"{public_url}/voice"
    if ozel_mesaj:
        voice_url = f"{voice_url}?{urlencode({'mesaj': ozel_mesaj})}"

    try:
        tw_client = TwilioClient(account_sid, auth_token)
        arama = tw_client.calls.create(
            to=hedef_no,
            from_=twilio_no,
            url=voice_url,
            status_callback=f"{public_url}/durum",
            status_callback_event=["initiated", "ringing", "answered", "completed"],
        )
        dis_arama_koruma.arama_kaydet(
            hedef_no=hedef_no,
            call_sid=arama.sid,
            istemci_ip=istemci_ip,
        )
        kisi = kisi_bilgisi_getir(hedef_no)
        if arama.sid:
            with AKTIF_ARAMALAR_LOCK:
                AKTIF_ARAMALAR[arama.sid] = (kisi["isim"], hedef_no)
        ui_olay("Arama", f"Dis arama baslatildi: {hedef_no} (SID={arama.sid})")
        _olay_bildir("arama_baslatildi", call_sid=arama.sid, numara=hedef_no, isim=kisi["isim"])
        return Response(
            content=f"Arama baslatildi: {hedef_no} (SID: {arama.sid})",
            status_code=200,
            media_type="text/plain",
        )
    except Exception as e:
        ui_hata(f"Dis arama baslatilamadi: {e}")
        return Response(
            content=f"Arama baslatilamadi: {e}",
            status_code=500,
            media_type="text/plain",
        )


def _onceki_ve_yeniyi_birlestir(
    onceki_pcm: bytes,
    yeni_pcm: bytes,
    max_byte: int = 12 * 32000,
) -> bytes:
    """Onceki konusma ile yeni duzeltmeyi 200 ms sessiz boslukla birlestirir (yeni_pcm tam korunur)."""
    yeni = bytes(yeni_pcm or b"")
    onceki = bytes(onceki_pcm or b"")
    if not onceki:
        kesik = yeni[-max_byte:] if len(yeni) > max_byte else yeni
        return kesik[1:] if len(kesik) % 2 else kesik
    birlesik = onceki + (b"\x00" * 6400) + yeni
    if len(birlesik) > max_byte:
        kesik = birlesik[-max_byte:]
        if len(kesik) % 2:
            kesik = kesik[1:]
        return kesik
    return birlesik


async def _live_session_calistir(
    ws: WebSocket,
    gemini_session,
    stream_sid: str,
    etiket: str,
    karsi_no: str,
    arac_haritasi: dict,
    kisi: dict,
    ozel_mesaj: str,
    call_sid: str = "",
) -> bool:
    stop_event = asyncio.Event()
    mark_takipci = MarkTakipci()
    ws_send_lock = asyncio.Lock()
    gemini_send_lock = asyncio.Lock()
    bekleme_aktif = asyncio.Event()
    yazici = CanliSohbetYazici(kisi.get("isim", ""), karsi_no)
    gemini_ses_uretti = False
    arayan_kapatti = False

    son_arayan_metni = ""
    son_yanki_metni = ""
    son_arayan_pcm = b""
    aktif_tur_pcm = bytearray()
    onayli_sira_kuyrugu: list[bytes] = []
    hakem_gorevleri: set[asyncio.Task] = set()
    yanki_konustu_sonra = False
    yanki_yeni_tur_basladi = False

    async def _ws_gonder(olay: dict) -> None:
        async with ws_send_lock:
            await ws.send_text(json.dumps(olay))

    def bekleme_baslat() -> None:
        if BEKLEME_MUZIK and bekleme_muzigi and bekleme_muzigi.b64_paketler and not mark_takipci.caliyor_mu:
            if not bekleme_aktif.is_set():
                yazici.olay("Muzik", "Bekleme melodisi caliyor...")
            bekleme_aktif.set()

    async def bekleme_durdur(kuyrugu_temizle: bool = True) -> None:
        async with ws_send_lock:
            if not bekleme_aktif.is_set():
                return
            bekleme_aktif.clear()
            if kuyrugu_temizle:
                await ws.send_text(json.dumps({"event": "clear", "streamSid": stream_sid}))

    async def bekleme_dongusu() -> None:
        try:
            while not stop_event.is_set():
                await bekleme_aktif.wait()
                if stop_event.is_set():
                    break
                paketler = bekleme_muzigi.b64_paketler if bekleme_muzigi else []
                if not paketler:
                    bekleme_aktif.clear()
                    continue
                idx = 0
                while bekleme_aktif.is_set() and not stop_event.is_set():
                    b64 = paketler[idx]
                    idx = (idx + 1) % len(paketler)
                    async with ws_send_lock:
                        if not bekleme_aktif.is_set() or stop_event.is_set():
                            break
                        await ws.send_text(
                            json.dumps(
                                {
                                    "event": "media",
                                    "streamSid": stream_sid,
                                    "media": {"payload": b64},
                                }
                            )
                        )
                    await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            yazici.hata(f"Bekleme muzigi hatasi: {e}")

    # Arama başlar başlamaz Yankı sıcak bir açılış cümlesi söylesin
    acilis = acilis_direktifi_olustur(kisi, ozel_mesaj)
    await gemini_session.send_client_content(
        turns=types.Content(role="user", parts=[types.Part.from_text(text=acilis)]),
        turn_complete=True,
    )

    async def _ses_parcali_gonder_kilitsiz(pcm_veri: bytes) -> None:
        for i in range(0, len(pcm_veri), 6400):
            await gemini_session.send_realtime_input(
                audio=types.Blob(
                    data=pcm_veri[i : i + 6400],
                    mime_type="audio/pcm;rate=16000",
                )
            )

    async def _tam_ses_tur_gonder(pcm_veri: bytes) -> None:
        if not pcm_veri:
            return
        async with gemini_send_lock:
            await gemini_session.send_realtime_input(
                activity_start=types.ActivityStart()
            )
            await _ses_parcali_gonder_kilitsiz(pcm_veri)
            await gemini_session.send_realtime_input(
                activity_end=types.ActivityEnd()
            )

    async def _hakem_degerlendir_ve_uygula(parca_pcm: bytes) -> None:
        nonlocal son_arayan_pcm
        try:
            yeni_metin, stt_ms = await asyncio.to_thread(yerel_stt.cevir, parca_pcm)
            if stop_event.is_set():
                return
            if not (yeni_metin or "").strip():
                yazici.olay(
                    "Hakem",
                    f"Bos/gurultu ses -> YOKSAY (0 token | stt={stt_ms:.0f}ms)",
                )
                return

            karar = await asyncio.to_thread(
                anlam_hakemi.degerlendir,
                son_arayan_metni,
                son_yanki_metni,
                yeni_metin,
            )
            if stop_event.is_set():
                return

            yazici.olay(
                "Hakem",
                f"'{yeni_metin}' -> {karar.karar} "
                f"({karar.katman} | stt={stt_ms:.0f}ms, nli={karar.sure_ms:.1f}ms)",
            )

            if karar.karar == "YOKSAY":
                return

            if karar.karar == "KRITIK_GUNCELLE":
                if mark_takipci.caliyor_mu:
                    await bekleme_durdur(kuyrugu_temizle=False)
                    await _ws_gonder({"event": "clear", "streamSid": stream_sid})
                    mark_takipci.temizle()
                birlesik = _onceki_ve_yeniyi_birlestir(son_arayan_pcm, parca_pcm)
                bekleme_baslat()
                await _tam_ses_tur_gonder(birlesik)
                son_arayan_pcm = birlesik[-8 * 32000 :]
                return

            # EKLE: Yanki'yi kesme!
            if mark_takipci.caliyor_mu:
                onayli_sira_kuyrugu.append(parca_pcm)
            else:
                bekleme_baslat()
                await _tam_ses_tur_gonder(parca_pcm)
                son_arayan_pcm = parca_pcm[-8 * 32000 :]
        except asyncio.CancelledError:
            pass
        except Exception as e:
            yazici.hata(f"Hakem degerlendirme hatasi: {e}")

    async def _eylemleri_gonder(
        eylemler: list[tuple[str, bytes | None]],
        toplayici=None,
    ) -> None:
        nonlocal son_arayan_pcm
        for tur, veri in eylemler:
            if tur == "start":
                await bekleme_durdur(kuyrugu_temizle=True)
                aktif_tur_pcm.clear()
                if veri:
                    aktif_tur_pcm.extend(veri)
                    if len(aktif_tur_pcm) > 8 * 32000:
                        del aktif_tur_pcm[: -8 * 32000]
                async with gemini_send_lock:
                    await gemini_session.send_realtime_input(
                        activity_start=types.ActivityStart()
                    )
                    if veri:
                        await _ses_parcali_gonder_kilitsiz(veri)
            elif tur == "chunk":
                if veri:
                    aktif_tur_pcm.extend(veri)
                    if len(aktif_tur_pcm) > 8 * 32000:
                        del aktif_tur_pcm[: -8 * 32000]
                    async with gemini_send_lock:
                        await gemini_session.send_realtime_input(
                            audio=types.Blob(
                                data=veri,
                                mime_type="audio/pcm;rate=16000",
                            )
                        )
            elif tur == "end":
                if aktif_tur_pcm:
                    son_arayan_pcm = bytes(aktif_tur_pcm[-8 * 32000 :])
                    aktif_tur_pcm.clear()
                bekleme_baslat()
                async with gemini_send_lock:
                    await gemini_session.send_realtime_input(
                        activity_end=types.ActivityEnd()
                    )
            elif tur == "queued":
                if (
                    LIVE_ANLAM_HAKEMI
                    and yerel_stt.hazir_mi
                    and anlam_hakemi.hazir_mi
                    and toplayici is not None
                ):
                    parca_pcm = toplayici.son_kuyruk_ogesini_cikar()
                    if parca_pcm:
                        gorev = asyncio.create_task(_hakem_degerlendir_ve_uygula(parca_pcm))
                        hakem_gorevleri.add(gorev)
                        gorev.add_done_callback(hakem_gorevleri.discard)
                else:
                    yazici.olay("Sira", "Kisa ekleme siraya alindi, Yanki bitirince gonderilecek.")
            elif tur == "batch":
                if veri:
                    son_arayan_pcm = bytes(veri[-8 * 32000 :])
                    aktif_tur_pcm.clear()
                    bekleme_baslat()
                    sure_sn = len(veri) / 32000.0
                    yazici.olay("Sistem", f"{sure_sn:.1f} sn ses gonderildi.")
                    await _tam_ses_tur_gonder(veri)

    async def twilio_to_gemini() -> None:
        nonlocal arayan_kapatti, son_arayan_pcm
        state_in = None
        filtre = TelefonSesFiltresi() if SES_FILTRE else None
        toplayici = (
            YerelKonusmaToplayici(
                mod=GONDERIM_MODU,
                sessizlik_ms=SESSIZLIK_MS,
                taban_esik=KONUSMA_ESIK_RMS,
                soz_kesme_modu=SOZ_KESME_MODU,
                soz_kesme_sure_ms=SOZ_KESME_SURE_MS,
            )
            if TOKEN_TASARRUF_MODU
            else None
        )
        try:
            while not stop_event.is_set():
                raw = await ws.receive_text()
                data = json.loads(raw)
                event = data.get("event")

                if event == "media":
                    payload = (data.get("media") or {}).get("payload")
                    if not payload:
                        continue
                    ulaw_bytes = base64.b64decode(payload)
                    pcm16k, state_in = twilio_ulaw_to_gemini_pcm16k(ulaw_bytes, state_in, filtre)
                    if not pcm16k:
                        continue

                    if toplayici is not None:
                        rms = audioop.rms(pcm16k, 2)
                        sonuc = toplayici.besle(pcm16k, rms, mark_takipci.caliyor_mu)
                        if sonuc["barge_in"]:
                            await bekleme_durdur(kuyrugu_temizle=False)
                            await _ws_gonder({"event": "clear", "streamSid": stream_sid})
                            mark_takipci.temizle()
                            yazici.olay("Kesildi", "Arayan sozu kesti, ses kuyrugu temizlendi.")
                        elif bekleme_aktif.is_set() and toplayici.konusuyor and not toplayici.erteleme_kaydi:
                            await bekleme_durdur(kuyrugu_temizle=True)
                        if sonuc["eylemler"]:
                            await _eylemleri_gonder(sonuc["eylemler"], toplayici=toplayici)
                    else:
                        async with gemini_send_lock:
                            await gemini_session.send_realtime_input(
                                audio=types.Blob(data=pcm16k, mime_type="audio/pcm;rate=16000")
                            )
                elif event == "mark":
                    mark_adi = (data.get("mark") or {}).get("name", "")
                    mark_takipci.mark_onaylandi(mark_adi)
                    if not mark_takipci.caliyor_mu:
                        if onayli_sira_kuyrugu:
                            onayli_pcm = b"".join(onayli_sira_kuyrugu)
                            onayli_sira_kuyrugu.clear()
                            if onayli_pcm:
                                yazici.olay(
                                    "Sira",
                                    f"Yanki bitirdi, onayli {len(onayli_pcm) / 32000.0:.1f} sn ekleme gonderiliyor...",
                                )
                                bekleme_baslat()
                                await _tam_ses_tur_gonder(onayli_pcm)
                                son_arayan_pcm = onayli_pcm[-8 * 32000 :]
                        if toplayici is not None:
                            siradaki = toplayici.siradaki_sesi_al()
                            if siradaki:
                                yazici.olay(
                                    "Sira",
                                    f"Yanki bitirdi, siradaki {len(siradaki) / 32000.0:.1f} sn ses gonderiliyor...",
                                )
                                bekleme_baslat()
                                await _tam_ses_tur_gonder(siradaki)
                                son_arayan_pcm = siradaki[-8 * 32000 :]
                elif event == "stop":
                    yazici.satir_kapat()
                    arayan_kapatti = True
                    stop_event.set()
                    break
        except WebSocketDisconnect:
            arayan_kapatti = True
            stop_event.set()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            yazici.hata(f"Ses akisi hatasi (Twilio->Gemini): {e}")
            stop_event.set()

    async def gemini_to_twilio() -> None:
        nonlocal etiket, gemini_ses_uretti, son_arayan_metni, son_yanki_metni
        nonlocal yanki_konustu_sonra, yanki_yeni_tur_basladi
        state_out = None
        cumle_parcalari: list[str] = []
        kesildi_devam = False

        try:
            while not stop_event.is_set():
                async for msg in gemini_session.receive():
                    if stop_event.is_set():
                        break

                    # Araç (hafıza / isim / hava durumu) çağrıları
                    tool_call = getattr(msg, "tool_call", None)
                    if tool_call and getattr(tool_call, "function_calls", None):
                        yazici.satir_kapat()
                        yanitlar = []
                        for fc in tool_call.function_calls:
                            fn = arac_haritasi.get(fc.name)
                            args = dict(fc.args or {})
                            if not fn:
                                sonuc = f"Hata: Bilinmeyen veya yetkisiz arac '{fc.name}'."
                            else:
                                try:
                                    sonuc = await asyncio.to_thread(fn, **args)
                                    if fc.name == "isim_kaydet" and "kaydedildi" in str(sonuc):
                                        yeni_ad = isim_temizle(str(args.get("yeni_isim", "")))
                                        if yeni_ad:
                                            etiket = f"{yeni_ad} ({karsi_no})" if karsi_no else yeni_ad
                                            yazici.isim_guncelle(yeni_ad)
                                            if call_sid:
                                                with AKTIF_ARAMALAR_LOCK:
                                                    AKTIF_ARAMALAR[call_sid] = (yeni_ad, karsi_no)
                                except Exception as te:
                                    sonuc = f"Hata: {te}"
                            yazici.olay("Arac", f"{fc.name} -> {sonuc}")
                            yanitlar.append(
                                types.FunctionResponse(
                                    id=fc.id,
                                    name=fc.name,
                                    response={"result": str(sonuc)},
                                )
                            )
                        await gemini_session.send_tool_response(function_responses=yanitlar)

                    sc = getattr(msg, "server_content", None)
                    if not sc:
                        continue

                    # Arayan konuşma metni gelir gelmez canlı yazdır (kesilse bile ilk parça korunur)
                    in_tr = getattr(sc, "input_transcription", None)
                    if in_tr and getattr(in_tr, "text", None):
                        parca = in_tr.text
                        if yanki_konustu_sonra:
                            son_arayan_metni = ""
                            yanki_konustu_sonra = False
                        son_arayan_metni = (son_arayan_metni + parca)[-500:]
                        cumle_parcalari.append(parca)
                        yazici.yaz_arayan(parca)

                    # Yankı konuşma metni gelir gelmez canlı yazdır
                    out_tr = getattr(sc, "output_transcription", None)
                    if out_tr and getattr(out_tr, "text", None):
                        if not yanki_yeni_tur_basladi:
                            son_yanki_metni = ""
                            yanki_yeni_tur_basladi = True
                        yanki_konustu_sonra = True
                        son_yanki_metni = (son_yanki_metni + out_tr.text)[-500:]
                        if kesildi_devam and cumle_parcalari:
                            kesildi_devam = False
                        yazici.yaz_yanki(out_tr.text)

                    # Kullanıcı sözü kestiğinde / düşünürken devam ettiğinde Twilio kuyruğunu temizle ama ilk parçayı koru
                    if getattr(sc, "interrupted", False):
                        await bekleme_durdur(kuyrugu_temizle=False)
                        await _ws_gonder({"event": "clear", "streamSid": stream_sid})
                        state_out = None
                        yanki_yeni_tur_basladi = False
                        mark_takipci.temizle()
                        if cumle_parcalari:
                            kesildi_devam = True
                            if not cumle_parcalari[-1].endswith(" "):
                                cumle_parcalari.append(" ")
                            yazici.olay("Kesildi", "Arayan soze devam ediyor, ses kuyrugu temizlendi.")
                        else:
                            yazici.olay("Kesildi", "Yanki kesildi, ses kuyrugu temizlendi.")

                    model_turn = getattr(sc, "model_turn", None)
                    if model_turn and getattr(model_turn, "parts", None):
                        for part in model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                gemini_ses_uretti = True
                                yanki_konustu_sonra = True
                                kaynak_hz = mime_rate_coz(getattr(inline, "mime_type", None), 24000)
                                ulaw_out, state_out = gemini_pcm24k_to_twilio_ulaw(
                                    inline.data, state_out, kaynak_hz=kaynak_hz
                                )
                                if ulaw_out:
                                    await bekleme_durdur(kuyrugu_temizle=True)
                                    mark_takipci.ses_gonderildi()
                                    await _ws_gonder(
                                        {
                                            "event": "media",
                                            "streamSid": stream_sid,
                                            "media": {
                                                "payload": base64.b64encode(ulaw_out).decode("ascii")
                                            },
                                        }
                                    )

                    if getattr(sc, "turn_complete", False) or getattr(sc, "generation_complete", False):
                        yazici.satir_kapat()
                        mark_adi = mark_takipci.tur_bitti_mark_olustur()
                        if mark_adi:
                            await _ws_gonder(
                                {
                                    "event": "mark",
                                    "streamSid": stream_sid,
                                    "mark": {"name": mark_adi},
                                }
                            )
                        if getattr(sc, "turn_complete", False):
                            state_out = None
                            yanki_yeni_tur_basladi = False
                            if not getattr(sc, "interrupted", False):
                                cumle_parcalari.clear()
                                kesildi_devam = False
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if gemini_ses_uretti:
                yazici.hata(f"Ses akisi hatasi (Gemini->Twilio): {e}")
            else:
                ui_olay("Sistem", f"Gemini baslangic hatasi: {str(e)[:120]}")
            stop_event.set()
        finally:
            yazici.satir_kapat()

    t1 = asyncio.create_task(twilio_to_gemini())
    t2 = asyncio.create_task(gemini_to_twilio())
    t3 = asyncio.create_task(bekleme_dongusu())
    done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    stop_event.set()
    bekleme_aktif.clear()
    pending.add(t3)
    pending.update(hakem_gorevleri)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    yazici.satir_kapat()

    return bool(arayan_kapatti or gemini_ses_uretti)


@app.websocket("/media-stream")
async def media_stream(ws: WebSocket):
    await ws.accept()
    stream_sid = ""
    call_sid = ""
    params = {}

    try:
        while True:
            raw = await ws.receive_text()
            data = json.loads(raw)
            event = data.get("event")
            if event == "start":
                start_info = data.get("start") or {}
                stream_sid = start_info.get("streamSid", "")
                call_sid = start_info.get("callSid", "")
                params = start_info.get("customParameters") or {}
                break
            if event == "stop":
                return
    except WebSocketDisconnect:
        return

    stream_token = str(params.get("stream_token") or "").strip()
    gecerli, token_sonuc = token_yoneticisi.dogrula_ve_tuket(stream_token)
    if not gecerli or not isinstance(token_sonuc, dict):
        ui_olay("Guvenlik", f"Gecersiz veya kullanilmis stream token reddedildi: {token_sonuc}")
        await ws.close(code=1008, reason="Gecersiz veya kullanilmis token")
        return

    karsi_no = str(token_sonuc.get("karsi_no") or "").strip()
    yon = str(token_sonuc.get("yon") or "inbound").strip()
    ozel_mesaj = str(token_sonuc.get("ozel_mesaj") or "").strip()
    if not call_sid:
        call_sid = str(token_sonuc.get("call_sid") or "").strip()

    kayitli = kisi_kayitli_mi(karsi_no)
    kisi = kisi_bilgisi_getir(karsi_no)
    if call_sid:
        with AKTIF_ARAMALAR_LOCK:
            AKTIF_ARAMALAR[call_sid] = (kisi["isim"], karsi_no)
    _olay_bildir("acildi", call_sid=call_sid, numara=karsi_no, isim=kisi["isim"], yon=yon)
    etiket = f"{kisi['isim']} ({karsi_no})" if kisi["isim"] else (karsi_no or call_sid)
    hafiza_araclari = arayan_araclari_olustur(karsi_no)
    arac_haritasi = {**hafiza_araclari, "hava_durumu": hava_durumu}

    realtime_cfg = None
    if TOKEN_TASARRUF_MODU:
        # Otomatik Google VAD kapalı: sessizlikte 0 byte gönderilir, konuşmada yerel VAD akışı yönetir
        realtime_cfg = types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(disabled=True)
        )
    elif SESSIZLIK_MS > 0:
        realtime_cfg = types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                prefix_padding_ms=200,
                silence_duration_ms=SESSIZLIK_MS,
            )
        )

    cfg = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        temperature=0.7,
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=LIVE_VOICE)
            )
        ),
        system_instruction=types.Content(
            parts=[types.Part.from_text(text=sistem_talimati_olustur(kisi))]
        ),
        tools=[
            live_tool_tanimlari(hafiza_aktif=bool(hafiza_araclari)),
            google_search_araci(),
        ],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=realtime_cfg,
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow(target_tokens=8000),
            trigger_tokens=12000,
        ),
    )

    baglandi = False
    try:
        for model_adi in LIVE_MODEL_LISTESI:
            try:
                async with genai_client.aio.live.connect(model=model_adi, config=cfg) as gemini_session:
                    ui_arama_basladi(
                        isim=kisi["isim"],
                        numara=karsi_no,
                        yon=yon,
                        model=model_adi,
                        kayitli=kayitli,
                        not_sayisi=len(kisi["notlar"]),
                    )
                    tamamlandi = await _live_session_calistir(
                        ws=ws,
                        gemini_session=gemini_session,
                        stream_sid=stream_sid,
                        etiket=etiket,
                        karsi_no=karsi_no,
                        arac_haritasi=arac_haritasi,
                        kisi=kisi,
                        ozel_mesaj=ozel_mesaj,
                        call_sid=call_sid,
                    )
                    if tamamlandi:
                        baglandi = True
                        break
                    ui_olay("Sistem", f"{model_adi} yanit veremedi, sonraki modele geciliyor...")
            except Exception as e:
                if baglandi:
                    ui_hata(f"Canli oturum kapandi ({model_adi}): {e}")
                    break
                ui_olay("Sistem", f"{model_adi} baglanamadi ({str(e)[:100]}), sonraki model deneniyor...")

        if not baglandi:
            ui_hata(f"Hicbir Gemini Live modeline baglanilamadi: {etiket}")
    finally:
        _olay_bildir("stream_bitti", call_sid=call_sid, numara=karsi_no, isim=kisi["isim"], yon=yon)
