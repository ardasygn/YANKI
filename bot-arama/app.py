import json
import os
import random
import re
import threading
import time
import uuid
from collections import defaultdict
from urllib.parse import urlencode
from flask import Flask, request, Response, send_file
from twilio.request_validator import RequestValidator
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import VoiceResponse, Gather
from google import genai
from google.genai import types

from anlam_hakemi import (
    AnlamHakemi,
    kalan_cumleleri_tahmin_et,
)
from guncel_bilgi import (
    guncel_sistem_eki,
    hava_durumu,
    web_ara_olustur,
)

app = Flask(__name__)

api_key = os.environ.get("GEMINI_API_KEY")
if not api_key or api_key == "BURAYA_GEMINI_API_KEY":
    raise RuntimeError("GEMINI_API_KEY ayarlanmamis! baslat.ps1 icinde anahtarini yaz.")

client = genai.Client(api_key=api_key)
web_ara_araci = web_ara_olustur(client)

MODEL_LISTESI = [
    "gemini-3.5-flash-lite",   # 15 RPM / 500 RPD
    "gemini-3.1-flash-lite",   # 15 RPM / 500 RPD
    "gemini-3.8-flash",        # 5 RPM / 20 RPD
    "gemini-3.6-flash",        # 5 RPM / 20 RPD
    "gemini-4-hydrogen",       # 5 RPM / 20 RPD
    "gemini-helium",           # 5 RPM / 20 RPD
    "gemini-2.5-flash-lite",   # 10 RPM / 20 RPD
    "gemma-4-31b-it",          # 30 RPM / 14.4K RPD (acil yedek)
    "gemma-4-26b-a4b-it",      # 30 RPM / 14.4K RPD (acil yedek)
]
MODEL_COOLDOWN: dict[str, float] = {}
MODEL_LOCK = threading.Lock()
VOICE_NAME = os.environ.get("VOICE_NAME", "Polly.Filiz").strip() or "Polly.Filiz"
LANG = "tr-TR"
BILGILENDIRME_SESI = "Google.tr-TR-Chirp3-HD-Aoede"
BILGILENDIRME_METNI = (
    "Önemli bilgilendirme! Bu görüşme şu anda test sürecindedir. "
    "Bu aramadan dolayı sizden hiçbir şekilde ücret kesilmemektedir. "
    "Şimdi sizi yapay zeka asistanımız Yankı'ya bağlıyoruz."
)
REHBER_YOLU = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rehber.json")
REHBER_LOCK = threading.Lock()
MAX_NOT = 30
BEKLEME_MP3_YOLU = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bekleme.mp3")
BEKLEME_MUZIK = os.environ.get("BEKLEME_MUZIK", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
BEKLEYEN_CEVAPLAR: dict[str, dict] = {}
BEKLEYEN_LOCK = threading.Lock()
BEKLEYEN_MAX_TUR = 6
BEKLEYEN_ZAMAN_ASIMI_SN = 300.0

GECMIS_LOCK = threading.Lock()
arama_durumlari: dict[str, dict] = {}
ARAMA_DURUM_LOCK = threading.Lock()

CALDIR_ARA_AKTIF = os.environ.get("CALDIR_ARA_AKTIF", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
GERI_ARAMA_GECIKME_SN = max(
    0.05, min(15.0, float(os.environ.get("GERI_ARAMA_GECIKME_SN", "3") or "3"))
)
CALDIR_ARA_BEKLEME_SN = max(
    1.0, float(os.environ.get("CALDIR_ARA_BEKLEME_SN", "45") or "45")
)
TWILIO_IMZA_DOGRULA = os.environ.get("TWILIO_IMZA_DOGRULA", "true").strip().lower() not in (
    "0", "false", "no"
)
CALDIR_ARA_LOCK = threading.Lock()
CALDIR_ARA_SON_TS: dict[str, float] = {}
CALDIR_ARA_BEKLEYEN: set[str] = set()

HAKEM_OTO_BASLAT = os.environ.get("HAKEM_OTO_BASLAT", "true").strip().lower() not in (
    "0", "false", "hayir", "no"
)
anlam_hakemi = AnlamHakemi()
if HAKEM_OTO_BASLAT and anlam_hakemi.aktif:
    anlam_hakemi.arka_planda_hazirla()

TEMEL_SYSTEM_PROMPT = (
    "Sen Yankı adında samimi, zeki, esprili ve meraklı bir Türkçe telefon sohbet arkadaşısın. "
    "Asla sıkıcı bir çağrı merkezi robotu gibi konuşma; 'size nasıl yardımcı olabilirim' gibi kalıpları kullanma. "
    "Cevapların telefon görüşmesine uygun olsun: sıcak, akıcı, doğal ve en fazla 2-3 cümle kur. "
    "Asla yıldız, madde işareti, markdown veya emoji kullanma çünkü sesli okunacak. "
    "Sohbeti mutlaka canlı tut: her cevabında karşı tarafı konuşmaya teşvik eden, hoşuna gidebilecek, "
    "gülümsetecek veya merak uyandıracak tek bir doğal soru sor (asla sorgu gibi üst üste birden fazla soru sorma). "
    "Karşı tarafı hiç tanımıyorsan sıcak bir şekilde adını, gününün nasıl geçtiğini, nelerle ilgilendiğini ve "
    "sevdiği şeyleri öğrenmeye çalış; öğrendiğin her ipucu üzerinden sohbeti derinleştir ve yeni şeyler keşfet. "
    "Karşı taraf bir sorun, stres veya kararsızlık paylaşırsa önce empati kur, sonra kısa ve gerçekten işe yarar "
    "bir çözüm fikri önerip ne düşündüğünü sor; sohbet modundaysa hafif espriler ve keyifli sorularla eğlendir. "
    "Araç kullanımı: Kişi adını söylerse 'isim_kaydet', kendisiyle ilgili kalıcı önemli bir bilgi (meslek, hobi, "
    "proje, randevu, sevdiği şeyler, dert ettiği konu vb.) paylaşırsa 'hafiza_ekle' aracını sessizce kullan. "
    "Sadece kullanıcı açıkça kaydetmeni veya silmeni isterse işlemi kısaca onayla; kendiliğinden not aldığında "
    "'hafızama kaydettim' diye robot gibi anons etme. Bir notu silmesini isterse 'hafiza_sil', tüm notları "
    "silmesini isterse 'tum_hafizayi_sil' aracını kullan."
)

# Arama (CallSid) bazlı anlık sohbet geçmişi ve açılış mesajı
gecmis = defaultdict(list)
acilis_mesajlari = {}
MAX_GECMIS = 16


def karsilama_olustur(kisi: dict) -> str:
    isim = kisi["isim"]
    if isim and kisi["notlar"]:
        secenekler = [
            f"Selam {isim}, ben Yankı! Keyifler nasıl, en son uğraştığın işler ne durumda?",
            f"Merhaba {isim}, ben Yankı! Bugün enerjin nasıl, anlat bakalım neler var neler yok?",
            f"Selam {isim}, ben Yankı! Bugün seni en çok ne güldürdü ya da ne oyaladı?",
        ]
    elif isim:
        secenekler = [
            f"Selam {isim}, ben Yankı! Nasılsın, bugün neler yapıyorsun?",
            f"Merhaba {isim}, ben Yankı! Keyifler yerinde mi, biraz sohbet edelim mi?",
        ]
    else:
        secenekler = [
            "Selam, ben Yankı! Sanırım ilk kez konuşuyoruz, adını öğrenebilir miyim, günün nasıl geçiyor?",
            "Merhaba, ben Yankı! Seninle henüz tanışmadık galiba, adın ne ve bugün nelerle uğraşıyorsun?",
            "Selam, ben Yankı! Kiminle konuştuğumu öğrenip keyifli bir sohbet açmak isterim, adın ne?",
        ]
    return random.choice(secenekler)


def rakamlari_al(numara: str) -> str:
    return re.sub(r"\D", "", numara or "")


def tr_kucult(metin: str) -> str:
    return (metin or "").replace("İ", "i").replace("I", "ı").lower()


def karsi_taraf_numara() -> str:
    """Dış aramada (outbound) 'To', gelen aramada (inbound) 'From' numarasını döndürür."""
    yon = (request.values.get("Direction") or "").lower()
    if yon.startswith("outbound"):
        return request.values.get("To", "")
    return request.values.get("From", "")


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
            print(f"[REHBER OKUMA HATA]: {e}", flush=True)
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


def arayan_araclari_olustur(arayan_no: str) -> list:
    """Sadece bu numaraya yetkili hafıza araçlarını üretir."""
    if len(rakamlari_al(arayan_no)) < 7:
        # Gizli / geçersiz numaralar için kalıcı hafıza araçları kapalı
        return []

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
        """Kişinin kalıcı hafızasına yeni ve kısa bir not ekler.

        Args:
            bilgi: Kaydedilecek kısa ve net bilgi (ör. 'Yarın 15:00 dişçi randevusu var').
        """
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
                print(f"[HAFIZA +] {yeni_anahtar}: {temiz}", flush=True)
                return f"Kaydedildi: {temiz}"
            return f"Bu bilgi zaten kayıtlı: {temiz}"

    def hafiza_sil(silinecek_ifade: str) -> str:
        """Kişinin kalıcı hafızasından eşleşen notu siler.

        Args:
            silinecek_ifade: Silinecek notun sıra numarası (ör. '1') veya içinde geçen anahtar kelime (ör. 'dişçi').
        """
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
            print(f"[HAFIZA -] {yeni_anahtar}: {silinenler}", flush=True)
            return f"Silindi: {', '.join(silinenler)}"

    def tum_hafizayi_sil() -> str:
        """Kişinin tüm kalıcı notlarını temizler (ismi ve tonu korunur)."""
        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            eski_anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
            if not eski_anahtar:
                return "Zaten kayıtlı not yok."
            deger = rehber[eski_anahtar]
            kayit = kayit_normalize(deger, kayit_numarasi_bul(eski_anahtar, deger))
            kayit["notlar"] = []
            yeni_anahtar = _kaydi_yaz(rehber, eski_anahtar, kayit)
            print(f"[HAFIZA TEMIZ] {yeni_anahtar}", flush=True)
            return "Tüm notlar silindi."

    def isim_kaydet(yeni_isim: str) -> str:
        """Kişinin rehberdeki adını kaydeder veya günceller.

        Args:
            yeni_isim: Kişinin adı (ör. 'Mehmet' veya 'Ahmet Bey').
        """
        ad = isim_temizle(yeni_isim)
        if not ad:
            return "Hata: İsim boş olamaz."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            eski_anahtar, kayit = _kayit_al_ve_hazirla(rehber)
            kayit["isim"] = ad
            yeni_anahtar = _kaydi_yaz(rehber, eski_anahtar, kayit)
            print(f"[ISIM KAYIT] {yeni_anahtar}", flush=True)
            return f"İsim '{ad}' olarak kaydedildi ({yeni_anahtar})."

    return [hafiza_ekle, hafiza_sil, tum_hafizayi_sil, isim_kaydet]


def xml_yanit(vr: VoiceResponse) -> Response:
    return Response(str(vr), mimetype="text/xml")


def model_sirasi_getir() -> list[str]:
    """Bekleme süresinde (cooldown) olmayan modelleri öncelik sırasıyla döndürür."""
    simdi = time.time()
    with MODEL_LOCK:
        hazir = [m for m in MODEL_LISTESI if MODEL_COOLDOWN.get(m, 0.0) <= simdi]
        if hazir:
            return hazir
        # Hepsi beklemedeyse süresi en erken dolandan başlayarak dene
        return sorted(MODEL_LISTESI, key=lambda m: MODEL_COOLDOWN.get(m, 0.0))


def model_beklemeye_al(model_adi: str, hata_metni: str) -> None:
    """Hata türüne göre modeli geçici olarak bekleme listesine alır."""
    h = (hata_metni or "").lower()
    if "404" in h or "not_found" in h or "no longer available" in h:
        sure = 3600
    elif "429" in h or "resource_exhausted" in h or "quota" in h or "rate" in h:
        sure = 65
    else:
        sure = 30
    with MODEL_LOCK:
        MODEL_COOLDOWN[model_adi] = time.time() + sure
    print(f"[MODEL BEKLEME] {model_adi} -> {sure} sn atlanacak.", flush=True)


def _arama_durumu_kaydet(
    call_sid: str,
    son_istek: str,
    son_yanit: str,
    yanit_ts: float | None = None,
) -> None:
    if not call_sid or not (son_yanit or "").strip():
        return
    with ARAMA_DURUM_LOCK:
        arama_durumlari[call_sid] = {
            "son_istek": (son_istek or "").strip(),
            "son_yanit": (son_yanit or "").strip(),
            "yanit_ts": float(yanit_ts if yanit_ts is not None else time.time()),
        }


def _arama_durumu_getir(call_sid: str) -> dict | None:
    if not call_sid:
        return None
    with ARAMA_DURUM_LOCK:
        kayit = arama_durumlari.get(call_sid)
        return dict(kayit) if kayit is not None else None


def _arama_durumu_sil(call_sid: str) -> None:
    if not call_sid:
        return
    with ARAMA_DURUM_LOCK:
        arama_durumlari.pop(call_sid, None)


def gemini_cevap_uret(
    call_sid: str,
    arayan_no: str,
    kullanici_sozu: str,
    sistem_notu: str = "",
    iptal_olayi: threading.Event | None = None,
) -> tuple[str, str]:
    kisi = kisi_bilgisi_getir(arayan_no)
    kullanici_icerigi = types.Content(
        role="user", parts=[types.Part.from_text(text=kullanici_sozu)]
    )
    with GECMIS_LOCK:
        anlik_gecmis = list(gecmis[call_sid])
    gonderilecek_konusma = (anlik_gecmis + [kullanici_icerigi])[-MAX_GECMIS:]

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
    if call_sid in acilis_mesajlari:
        ekler.append(f"Bu görüşmeyi şu açılış cümlesiyle başlattın: '{acilis_mesajlari[call_sid]}'")
    ekler.append(guncel_sistem_eki(canli_google_arama=False))
    if (sistem_notu or "").strip():
        ekler.append(sistem_notu.strip())

    sistem_talimati = TEMEL_SYSTEM_PROMPT + "\n\n" + "\n".join(ekler)
    araclar = arayan_araclari_olustur(arayan_no) + [hava_durumu, web_ara_araci]

    config_aracli = types.GenerateContentConfig(
        system_instruction=sistem_talimati,
        temperature=0.85,
        tools=araclar if araclar else None,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            maximum_remote_calls=4
        ),
    )

    son_hata = None
    for model_adi in model_sirasi_getir():
        if iptal_olayi is not None and iptal_olayi.is_set():
            return "", "iptal"
        try:
            # list(gonderilecek_konusma) kopyası gönderilir ki ara tool çağrıları sohbet geçmişini şişirmesin
            response = client.models.generate_content(
                model=model_adi,
                contents=list(gonderilecek_konusma),
                config=config_aracli,
            )
        except Exception as e:
            hata_str = str(e)
            son_hata = hata_str
            # Gemma gibi bazı yedek modeller tools / system_instruction desteklemiyorsa 1 kez sade dene
            if "400" in hata_str or "INVALID_ARGUMENT" in hata_str:
                try:
                    yedek_icerik = [
                        types.Content(
                            role="user",
                            parts=[types.Part.from_text(text=f"[Talimatlar]\n{sistem_talimati}")],
                        ),
                        *gonderilecek_konusma,
                    ]
                    response = client.models.generate_content(
                        model=model_adi,
                        contents=yedek_icerik,
                        config=types.GenerateContentConfig(temperature=0.85),
                    )
                except Exception as e2:
                    son_hata = str(e2)
                    print(
                        f"[MODEL GECIS] {model_adi} basarisiz ({son_hata[:160]}), sonraki modele geciliyor...",
                        flush=True,
                    )
                    model_beklemeye_al(model_adi, son_hata)
                    continue
            else:
                print(
                    f"[MODEL GECIS] {model_adi} basarisiz ({hata_str[:160]}), sonraki modele geciliyor...",
                    flush=True,
                )
                model_beklemeye_al(model_adi, hata_str)
                continue

        if iptal_olayi is not None and iptal_olayi.is_set():
            return "", "iptal"

        cevap = (getattr(response, "text", None) or "Kusura bakmayın, şu an anlayamadım.").strip()
        cevap = cevap.replace("*", "").replace("#", "").replace("`", "")

        with GECMIS_LOCK:
            if iptal_olayi is not None and iptal_olayi.is_set():
                return "", "iptal"
            konusma = gecmis[call_sid]
            konusma.append(kullanici_icerigi)
            konusma.append(
                types.Content(role="model", parts=[types.Part.from_text(text=cevap)])
            )
            if len(konusma) > MAX_GECMIS:
                konusma[:] = konusma[-MAX_GECMIS:]
        return cevap, model_adi

    raise RuntimeError(f"Tum modeller basarisiz oldu. Son hata: {son_hata}")


@app.route("/", methods=["GET"])
def saglik():
    return "Yanki bot-arama calisiyor (Dis Arama + Gemini API + Hafiza).", 200


@app.route("/voice", methods=["POST"])
@app.route("/webhook", methods=["POST"])
@app.route("/incoming", methods=["POST"])
@app.route("/", methods=["POST"])
def arama_basladi():
    call_sid = request.values.get("CallSid", "test-call")
    arayan_no = karsi_taraf_numara()
    yon = request.values.get("Direction", "inbound")
    kayitli = kisi_kayitli_mi(arayan_no)
    kisi = kisi_bilgisi_getir(arayan_no)
    isim = kisi["isim"]
    ozel_mesaj = (request.values.get("mesaj") or "").strip()

    print(
        f"[ARAMA {yon}] Karsi={arayan_no} -> Kisi={isim or 'Bilinmeyen'} "
        f"(kayitli={kayitli}, {len(kisi['notlar'])} not)",
        flush=True,
    )

    vr = VoiceResponse()
    if not kayitli:
        vr.say(BILGILENDIRME_METNI, voice=BILGILENDIRME_SESI, language=LANG)
        vr.pause(length=1)

    gather = Gather(
        input="speech",
        language=LANG,
        speech_timeout="auto",
        action="/cevap",
        method="POST",
    )

    karsilama = ozel_mesaj if ozel_mesaj else karsilama_olustur(kisi)
    acilis_mesajlari[call_sid] = karsilama

    gather.say(karsilama, voice=VOICE_NAME, language=LANG)
    vr.append(gather)

    vr.say(
        "Orada mısın? Sesini alamadım, müsait olduğunda tekrar konuşuruz. Görüşmek üzere.",
        voice=VOICE_NAME,
        language=LANG,
    )
    vr.hangup()
    return xml_yanit(vr)


def _bekleyen_temizle(call_sid: str = "") -> None:
    simdi = time.time()
    with BEKLEYEN_LOCK:
        silinecekler = [
            jid
            for jid, kayit in BEKLEYEN_CEVAPLAR.items()
            if (call_sid and kayit.get("call_sid") == call_sid)
            or (simdi - float(kayit.get("baslangic_ts", 0.0))) > BEKLEYEN_ZAMAN_ASIMI_SN
        ]
        for jid in silinecekler:
            kayit = BEKLEYEN_CEVAPLAR.pop(jid, None)
            if kayit is not None:
                iptal = kayit.get("iptal_olayi")
                if iptal is not None:
                    iptal.set()


def _bekleme_twiml_olustur(job_id: str, tur: int) -> Response:
    vr = VoiceResponse()
    gather = Gather(
        input="speech",
        language=LANG,
        speech_timeout="auto",
        timeout=1,
        action=f"/cevap?job_id={job_id}",
        method="POST",
    )
    gather.play("/bekleme.mp3")
    vr.append(gather)
    vr.redirect(f"/cevap-sonuc?job_id={job_id}&tur={tur}", method="POST")
    return xml_yanit(vr)


def _cevap_twiml_olustur(
    cevap: str,
    call_sid: str = "",
    son_istek: str = "",
) -> Response:
    if call_sid:
        _arama_durumu_kaydet(call_sid, son_istek, cevap)
    vr = VoiceResponse()
    gather = Gather(
        input="speech",
        language=LANG,
        speech_timeout="auto",
        action="/cevap",
        method="POST",
    )
    gather.say(cevap, voice=VOICE_NAME, language=LANG)
    vr.append(gather)

    vr.say(
        "Orada mısın? Şimdilik hoşça kal, ne zaman istersen yine konuşuruz.",
        voice=VOICE_NAME,
        language=LANG,
    )
    vr.hangup()
    return xml_yanit(vr)


def _gemini_cevap_cagir(
    call_sid: str,
    arayan_no: str,
    kullanici_sozu: str,
    sistem_notu: str = "",
    iptal_olayi: threading.Event | None = None,
) -> tuple[str, str]:
    try:
        return gemini_cevap_uret(
            call_sid,
            arayan_no,
            kullanici_sozu,
            sistem_notu=sistem_notu,
            iptal_olayi=iptal_olayi,
        )
    except TypeError:
        return gemini_cevap_uret(call_sid, arayan_no, kullanici_sozu)


def _cevap_baslat(
    call_sid: str,
    arayan_no: str,
    kullanici_sozu: str,
    etiket: str,
    sistem_notu: str = "",
    orijinal_istek: str = "",
) -> Response:
    kayit_istek = (orijinal_istek or kullanici_sozu).strip()
    if BEKLEME_MUZIK and os.path.exists(BEKLEME_MP3_YOLU):
        job_id = uuid.uuid4().hex
        iptal_olayi = threading.Event()
        with BEKLEYEN_LOCK:
            BEKLEYEN_CEVAPLAR[job_id] = {
                "call_sid": call_sid,
                "etiket": etiket,
                "soylenen": kayit_istek,
                "hazir": False,
                "cevap": "",
                "model": "",
                "baslangic_ts": time.time(),
                "iptal_olayi": iptal_olayi,
            }

        def _arka_plan_cevap_uret(
            _job_id: str,
            _call_sid: str,
            _arayan_no: str,
            _soylenen: str,
            _etiket: str,
            _sistem_notu: str,
            _iptal_olayi: threading.Event,
        ) -> None:
            try:
                cevap_metni, kullanilan_model = _gemini_cevap_cagir(
                    _call_sid,
                    _arayan_no,
                    _soylenen,
                    sistem_notu=_sistem_notu,
                    iptal_olayi=_iptal_olayi,
                )
                if _iptal_olayi.is_set() or kullanilan_model == "iptal":
                    return
                print(f"[YANKI  {_etiket} | {kullanilan_model}]: {cevap_metni}", flush=True)
            except Exception as e:
                if _iptal_olayi.is_set():
                    return
                print(f"[HATA   {_call_sid}]: {e}", flush=True)
                cevap_metni = "Kısa bir teknik sorun yaşadım, lütfen tekrar söyler misiniz?"
                kullanilan_model = "hata"
            with BEKLEYEN_LOCK:
                kayit = BEKLEYEN_CEVAPLAR.get(_job_id)
                if kayit is not None and not _iptal_olayi.is_set():
                    kayit["cevap"] = cevap_metni
                    kayit["model"] = kullanilan_model
                    kayit["hazir"] = True

        threading.Thread(
            target=_arka_plan_cevap_uret,
            args=(job_id, call_sid, arayan_no, kullanici_sozu, etiket, sistem_notu, iptal_olayi),
            daemon=True,
        ).start()

        return _bekleme_twiml_olustur(job_id, tur=1)

    try:
        cevap, kullanilan_model = _gemini_cevap_cagir(
            call_sid, arayan_no, kullanici_sozu, sistem_notu=sistem_notu
        )
        print(f"[YANKI  {etiket} | {kullanilan_model}]: {cevap}", flush=True)
    except Exception as e:
        print(f"[HATA   {call_sid}]: {e}", flush=True)
        cevap = "Kısa bir teknik sorun yaşadım, lütfen tekrar söyler misiniz?"

    return _cevap_twiml_olustur(cevap, call_sid=call_sid, son_istek=kayit_istek)


@app.route("/bekleme.mp3", methods=["GET"])
def bekleme_muzigi_sun():
    if not os.path.exists(BEKLEME_MP3_YOLU):
        return "Bekleme muzigi bulunamadi.", 404
    return send_file(BEKLEME_MP3_YOLU, mimetype="audio/mpeg")


@app.route("/cevap", methods=["POST"])
def konusma_cevapla():
    call_sid = request.values.get("CallSid", "test-call")
    arayan_no = karsi_taraf_numara()
    kisi = kisi_bilgisi_getir(arayan_no)
    isim = kisi["isim"]
    soylenen = (request.values.get("SpeechResult") or "").strip()
    bekleyen_job_id = (request.values.get("job_id") or "").strip()

    etiket = f"{isim} ({arayan_no})" if isim else arayan_no
    print(f"[ARAYAN {etiket}]: {soylenen}", flush=True)

    vr = VoiceResponse()

    # Veda algilanirsa bekleyen isleri iptal et ve tum arama durumunu temizle
    if soylenen and any(k in tr_kucult(soylenen) for k in ("görüşürüz", "hoşça kal", "kapat", "bay bay")):
        with GECMIS_LOCK:
            gecmis.pop(call_sid, None)
        acilis_mesajlari.pop(call_sid, None)
        _arama_durumu_sil(call_sid)
        _bekleyen_temizle(call_sid)
        veda = f"Görüşmek üzere {isim}, iyi günler dilerim." if isim else "Görüşmek üzere, iyi günler dilerim."
        vr.say(veda, voice=VOICE_NAME, language=LANG)
        vr.hangup()
        return xml_yanit(vr)

    # Mod A: Bekleme muzigi sirasinda arayan araya girdi (bekleyen_cevap)
    if bekleyen_job_id:
        with BEKLEYEN_LOCK:
            mevcut_is = BEKLEYEN_CEVAPLAR.get(bekleyen_job_id)
            if mevcut_is is not None:
                onceki_istek = str(mevcut_is.get("soylenen") or "")
                hazir_mi = bool(mevcut_is.get("hazir"))
                hazir_yanit = str(mevcut_is.get("cevap") or "")
            else:
                onceki_istek = ""
                hazir_mi = False
                hazir_yanit = ""

        if mevcut_is is not None:
            if not soylenen:
                if hazir_mi:
                    with BEKLEYEN_LOCK:
                        BEKLEYEN_CEVAPLAR.pop(bekleyen_job_id, None)
                    return _cevap_twiml_olustur(
                        hazir_yanit or "Kusura bakmayın, şu an anlayamadım.",
                        call_sid=call_sid,
                        son_istek=onceki_istek,
                    )
                return _bekleme_twiml_olustur(bekleyen_job_id, tur=1)

            karar = anlam_hakemi.degerlendir(onceki_istek, hazir_yanit, soylenen)
            print(
                f"[HAKEM MOD-A] karar={karar.karar} katman={karar.katman} "
                f"guven={karar.guven:.2f} sure={karar.sure_ms:.1f}ms neden={karar.neden}",
                flush=True,
            )

            if karar.karar == "YOKSAY":
                with BEKLEYEN_LOCK:
                    guncel = BEKLEYEN_CEVAPLAR.get(bekleyen_job_id)
                    if guncel is not None and guncel.get("hazir"):
                        BEKLEYEN_CEVAPLAR.pop(bekleyen_job_id, None)
                        hazir_yanit = str(guncel.get("cevap") or "Kusura bakmayın, şu an anlayamadım.")
                        hazir_mi = True
                if hazir_mi:
                    return _cevap_twiml_olustur(
                        hazir_yanit, call_sid=call_sid, son_istek=onceki_istek
                    )
                return _bekleme_twiml_olustur(bekleyen_job_id, tur=1)

            # EKLE veya KRITIK_GUNCELLE -> eski isi iptal et (gecmisi kirletmesin)
            with BEKLEYEN_LOCK:
                iptal_edilen = BEKLEYEN_CEVAPLAR.pop(bekleyen_job_id, None)
                if iptal_edilen is not None:
                    ev = iptal_edilen.get("iptal_olayi")
                    if ev is not None:
                        ev.set()

            if karar.karar == "EKLE":
                birlesik = f"{onceki_istek}. Ek olarak: {soylenen}" if onceki_istek else soylenen
                not_ekle = (
                    "Arayan kişi sen önceki cevabı hazırlarken ek bir detay veya soru ekledi. "
                    "Hem ilk isteği hem yeni eklemeyi tek, kısa ve akıcı bir Türkçe cevapta birleştirerek yanıtla."
                )
                return _cevap_baslat(
                    call_sid,
                    arayan_no,
                    birlesik,
                    etiket,
                    sistem_notu=not_ekle,
                    orijinal_istek=birlesik,
                )

            # KRITIK_GUNCELLE
            not_kritik = (
                f"Arayan kişi az önceki isteğini ('{onceki_istek}') iptal etti veya düzeltti. "
                "Eski isteği tamamen bırak, doğrudan bu yeni düzeltmeye göre kısa ve doğal cevap ver."
            )
            return _cevap_baslat(
                call_sid,
                arayan_no,
                soylenen,
                etiket,
                sistem_notu=not_kritik,
                orijinal_istek=soylenen,
            )

    if not soylenen:
        gather = Gather(
            input="speech",
            language=LANG,
            speech_timeout="auto",
            action="/cevap",
            method="POST",
        )
        gather.say("Sizi duyamadım, tekrar söyler misiniz?", voice=VOICE_NAME, language=LANG)
        vr.append(gather)
        return xml_yanit(vr)

    # Mod B: Yanki cevabini okurken yari yolda soz kesme (yari_yolda_kesme)
    onceki_durum = _arama_durumu_getir(call_sid)
    if onceki_durum is not None and anlam_hakemi.aktif:
        gecen_sn = max(0.0, time.time() - float(onceki_durum.get("yanit_ts", 0.0)))
        son_yanit = str(onceki_durum.get("son_yanit") or "")
        son_istek = str(onceki_durum.get("son_istek") or "")
        kalan = kalan_cumleleri_tahmin_et(son_yanit, gecen_sn)
        if kalan:
            karar = anlam_hakemi.degerlendir(son_istek, son_yanit, soylenen)
            print(
                f"[HAKEM MOD-B] karar={karar.karar} katman={karar.katman} "
                f"guven={karar.guven:.2f} sure={karar.sure_ms:.1f}ms neden={karar.neden}",
                flush=True,
            )
            if karar.karar == "YOKSAY":
                # 0 Gemini token: okunmamis kuyruk cumlelerinden aynen devam et
                return _cevap_twiml_olustur(kalan, call_sid=call_sid, son_istek=son_istek)
            if karar.karar == "EKLE":
                not_ekle = (
                    f"Önceki cevabının şu kısmı henüz okunmamıştı: '{kalan}'. "
                    "Arayan kişi cevabı iptal etmeden ek bir soru veya detay ekledi. "
                    "Yarım kalan bu bilgiyi kısaca tamamlayıp yeni eklemeyi tek akıcı Türkçe cevapta yanıtla."
                )
                return _cevap_baslat(
                    call_sid,
                    arayan_no,
                    soylenen,
                    etiket,
                    sistem_notu=not_ekle,
                    orijinal_istek=soylenen,
                )
            # KRITIK_GUNCELLE
            not_kritik = (
                f"Arayan kişi önceki cevabını ('{son_yanit}') yarıda keserek düzeltti veya iptal etti. "
                "Önceki yarım kalan bilgiyi tamamen bırak, yalnızca yeni düzeltmeye göre kısa ve doğal cevap ver."
            )
            return _cevap_baslat(
                call_sid,
                arayan_no,
                soylenen,
                etiket,
                sistem_notu=not_kritik,
                orijinal_istek=soylenen,
            )

    # Mod C: Normal tur (Yanki cumlesini bitirdi -> "Evet"/"Hayir" asla yutulmaz)
    return _cevap_baslat(call_sid, arayan_no, soylenen, etiket, orijinal_istek=soylenen)


@app.route("/cevap-sonuc", methods=["GET", "POST"])
def cevap_sonucu_getir():
    job_id = (request.values.get("job_id") or "").strip()
    try:
        tur = int(request.values.get("tur") or "1")
    except ValueError:
        tur = 1

    kayit_call_sid = ""
    kayit_istek = ""
    with BEKLEYEN_LOCK:
        kayit = BEKLEYEN_CEVAPLAR.get(job_id)
        if kayit is None:
            hazir = True
            cevap = "Kusura bakmayın, bağlantıda kısa bir aksaklık oldu. Tekrar söyler misiniz?"
        elif kayit["hazir"]:
            BEKLEYEN_CEVAPLAR.pop(job_id, None)
            hazir = True
            cevap = kayit["cevap"] or "Kusura bakmayın, şu an anlayamadım."
            kayit_call_sid = str(kayit.get("call_sid") or "")
            kayit_istek = str(kayit.get("soylenen") or "")
        elif tur >= BEKLEYEN_MAX_TUR:
            iptal_edilen = BEKLEYEN_CEVAPLAR.pop(job_id, None)
            if iptal_edilen is not None and iptal_edilen.get("iptal_olayi") is not None:
                iptal_edilen["iptal_olayi"].set()
            hazir = True
            cevap = "Yanıt biraz gecikti, kusura bakmayın. Tekrar söyler misiniz?"
        else:
            hazir = False
            cevap = ""

    if not hazir:
        return _bekleme_twiml_olustur(job_id, tur=tur + 1)

    return _cevap_twiml_olustur(cevap, call_sid=kayit_call_sid, son_istek=kayit_istek)


@app.route("/durum", methods=["POST"])
def arama_durumu():
    call_sid = request.values.get("CallSid", "")
    durum = request.values.get("CallStatus", "")
    if durum in ("completed", "canceled", "failed", "busy", "no-answer"):
        with GECMIS_LOCK:
            gecmis.pop(call_sid, None)
        acilis_mesajlari.pop(call_sid, None)
        _arama_durumu_sil(call_sid)
        _bekleyen_temizle(call_sid)
        print(f"[KAPANDI {call_sid}] durum={durum}, gecmis temizlendi.", flush=True)
    else:
        _bekleyen_temizle()
    return "", 204


@app.route("/beni-ara", methods=["GET", "POST"])
def beni_ara():
    beklenen_sifre = os.environ.get("ARA_SIFRE", "")
    gelen_sifre = request.values.get("sifre", "")
    if not beklenen_sifre or gelen_sifre != beklenen_sifre:
        return "Yetkisiz istek.", 403

    hedef_no = (request.values.get("numara") or os.environ.get("VARSAYILAN_NUMARA", "")).strip()
    if not hedef_no:
        return "Hedef numara eksik.", 400

    ozel_mesaj = (request.values.get("mesaj") or "").strip()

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
    if not public_url or "SUNUCU_IP_VEYA_DOMAIN" in public_url:
        eksikler.append("PUBLIC_URL")

    if eksikler:
        return (
            f"baslat.ps1 icinde su Twilio ayarlari eksik veya varsayilan degerde: {', '.join(eksikler)}",
            500,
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
            status_callback_event=["completed"],
        )
        print(f"[DIS ARAMA BASLATILDI] To={hedef_no} SID={arama.sid}", flush=True)
        return f"Arama baslatildi: {hedef_no} (SID: {arama.sid})", 200
    except Exception as e:
        print(f"[DIS ARAMA HATA]: {e}", flush=True)
        return f"Arama baslatilamadi: {e}", 500


def _numara_anahtari(numara: str) -> str:
    rakam = rakamlari_al(numara)
    if len(rakam) >= 10:
        return rakam[-10:]
    return rakam


def _caldir_ara_izinli_numaralar() -> set[str]:
    """CALDIR_ARA_IZINLI_NUMARALAR ve VARSAYILAN_NUMARA degerlerini normalize edip dondurur (fail-closed)."""
    hamlar = []
    env_liste = os.environ.get("CALDIR_ARA_IZINLI_NUMARALAR", "")
    if env_liste:
        hamlar.extend(re.split(r"[,;\r\n]+", env_liste))
    varsayilan = os.environ.get("VARSAYILAN_NUMARA", "")
    if varsayilan:
        hamlar.append(varsayilan)

    izinliler: set[str] = set()
    for parca in hamlar:
        rakam = rakamlari_al(parca)
        if len(rakam) >= 7:
            izinliler.add(_numara_anahtari(rakam))
    return izinliler


def _twilio_imza_dogrula_istek() -> bool:
    """TWILIO_IMZA_DOGRULA aciksa X-Twilio-Signature basligini fail-closed dogrular."""
    if not TWILIO_IMZA_DOGRULA:
        return True

    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    imza = (request.headers.get("X-Twilio-Signature") or "").strip()
    if not auth_token or auth_token.startswith("BURAYA_") or not imza:
        return False

    params = request.form.to_dict()
    aday_urller: list[str] = []
    public_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if public_url and "SUNUCU_IP_VEYA_DOMAIN" not in public_url and "BURAYA_" not in public_url:
        qs = request.query_string.decode("utf-8", errors="ignore")
        tam_url = f"{public_url}{request.path}" + (f"?{qs}" if qs else "")
        aday_urller.append(tam_url)
    if request.url and request.url not in aday_urller:
        aday_urller.append(request.url)

    try:
        validator = RequestValidator(auth_token)
        return any(bool(validator.validate(u, params, imza)) for u in aday_urller)
    except Exception:
        return False


def _gecikmeli_geri_ara(hedef_no: str, gecikme_sn: float) -> None:
    anahtar = _numara_anahtari(hedef_no)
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
            or not public_url
            or "SUNUCU_IP_VEYA_DOMAIN" in public_url
            or "BURAYA_" in public_url
        ):
            print(
                f"[CALDIR-ARA HATA] Twilio/PUBLIC_URL ayarlari eksik; geri arama baslatilamadi ({hedef_no}).",
                flush=True,
            )
            return

        tw_client = TwilioClient(account_sid, auth_token)
        arama = tw_client.calls.create(
            to=hedef_no,
            from_=twilio_no,
            url=f"{public_url}/voice",
            status_callback=f"{public_url}/durum",
            status_callback_event=["completed"],
        )
        print(f"[CALDIR-ARA BASLATILDI] To={hedef_no} SID={arama.sid}", flush=True)
    except Exception as e:
        print(f"[CALDIR-ARA HATA] To={hedef_no}: {e}", flush=True)
    finally:
        with CALDIR_ARA_LOCK:
            CALDIR_ARA_BEKLEYEN.discard(anahtar)


@app.route("/caldir-ara", methods=["POST"])
def caldir_ara():
    if TWILIO_IMZA_DOGRULA and not _twilio_imza_dogrula_istek():
        return "Gecersiz Twilio imzasi.", 403

    vr = VoiceResponse()
    vr.reject(reason="busy")

    from_no = (request.values.get("From") or "").strip()
    yon = (request.values.get("Direction") or "inbound").strip()
    twilio_no = os.environ.get("TWILIO_FROM_NUMBER", "").strip()

    from_rakam = rakamlari_al(from_no)
    anahtar = _numara_anahtari(from_no)
    twilio_anahtar = _numara_anahtari(twilio_no)

    tetikle = False
    if (
        CALDIR_ARA_AKTIF
        and not yon.lower().startswith("outbound")
        and len(from_rakam) >= 7
        and (not twilio_anahtar or anahtar != twilio_anahtar)
    ):
        izinliler = _caldir_ara_izinli_numaralar()
        if izinliler and anahtar in izinliler:
            simdi = time.time()
            with CALDIR_ARA_LOCK:
                son_ts = CALDIR_ARA_SON_TS.get(anahtar)
                if anahtar not in CALDIR_ARA_BEKLEYEN and (
                    son_ts is None or (simdi - son_ts) >= CALDIR_ARA_BEKLEME_SN
                ):
                    CALDIR_ARA_BEKLEYEN.add(anahtar)
                    CALDIR_ARA_SON_TS[anahtar] = simdi
                    tetikle = True
            if tetikle:
                print(
                    f"[CALDIR-ARA TETIKLENDI] From={from_no} -> {GERI_ARAMA_GECIKME_SN:.2f} sn sonra geri aranacak.",
                    flush=True,
                )
                threading.Thread(
                    target=_gecikmeli_geri_ara,
                    args=(from_no, GERI_ARAMA_GECIKME_SN),
                    daemon=True,
                ).start()
        else:
            print(f"[CALDIR-ARA RED] Izinli listede degil: From={from_no}", flush=True)

    return xml_yanit(vr)
