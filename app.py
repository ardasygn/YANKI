import json
import os
import re
import threading
from collections import defaultdict
from flask import Flask, request, Response
from twilio.twiml.voice_response import VoiceResponse, Gather
from google import genai
from google.genai import types

app = Flask(__name__)

api_key = os.environ.get("GEMINI_API_KEY")
if not api_key or api_key == "BURAYA_GEMINI_API_KEY":
    raise RuntimeError("GEMINI_API_KEY ayarlanmamis! baslat.ps1 icinde anahtarini yaz.")

client = genai.Client(api_key=api_key)

MODEL_NAME = "gemini-3.5-flash-lite"
VOICE_NAME = "Polly.Filiz"
LANG = "tr-TR"
REHBER_YOLU = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rehber.json")
REHBER_LOCK = threading.Lock()
MAX_NOT = 30

TEMEL_SYSTEM_PROMPT = (
    "Sen Yankı adında Türkçe konuşan bir telefon asistanısın. "
    "Cevapların telefon görüşmesine uygun olsun: kısa, doğal ve en fazla 2-3 cümle kur. "
    "Asla yıldız, madde işareti, markdown veya emoji kullanma çünkü sesli okunacak. "
    "Kullanıcı bir şeyi aklında tutmanı, kaydetmeni, hatırlamanı isterse veya kendisiyle ilgili "
    "kalıcı önemli bir bilgi (randevu, tercih, hatırlatma vb.) verirse 'hafiza_ekle' aracını kullan. "
    "Bir notu silmeni veya unutmanı isterse 'hafiza_sil' aracını, tüm hafızasını silmeni isterse "
    "'tum_hafizayi_sil' aracını kullan. Adını söylerse veya değiştirmek isterse 'isim_kaydet' aracını kullan. "
    "Araç çağrısı yaptıktan sonra işlemi kullanıcıya kısa ve doğal şekilde onayla."
)

# Arama (CallSid) bazlı anlık sohbet geçmişi
gecmis = defaultdict(list)
MAX_GECMIS = 16


def rakamlari_al(numara: str) -> str:
    return re.sub(r"\D", "", numara or "")


def tr_kucult(metin: str) -> str:
    return (metin or "").replace("İ", "i").replace("I", "ı").lower()


def kayit_normalize(deger) -> dict:
    """Eski string formatını ('Arda') yeni dict formatına çevirir."""
    if isinstance(deger, str):
        return {"isim": deger.strip(), "ton": "", "notlar": []}
    if isinstance(deger, dict):
        notlar = deger.get("notlar", [])
        if not isinstance(notlar, list):
            notlar = []
        return {
            "isim": str(deger.get("isim", "")).strip(),
            "ton": str(deger.get("ton", "")).strip(),
            "notlar": [str(n).strip() for n in notlar if str(n).strip()],
        }
    return {"isim": "", "ton": "", "notlar": []}


def _rehber_yukle_kilitsiz() -> dict:
    try:
        with open(REHBER_YOLU, "r", encoding="utf-8") as f:
            veri = json.load(f)
            return veri if isinstance(veri, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[REHBER OKUMA HATA]: {e}", flush=True)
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

    for tel in rehber.keys():
        if rakamlari_al(tel) == arayan_rakam:
            return tel

    if len(arayan_rakam) >= 10:
        son10 = arayan_rakam[-10:]
        for tel in rehber.keys():
            tel_rakam = rakamlari_al(tel)
            if len(tel_rakam) >= 10 and tel_rakam[-10:] == son10:
                return tel

    return None


def kisi_bilgisi_getir(arayan_no: str) -> dict:
    with REHBER_LOCK:
        rehber = _rehber_yukle_kilitsiz()
        anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
        if not anahtar:
            return {"isim": "", "ton": "", "notlar": []}
        return kayit_normalize(rehber[anahtar])


def arayan_araclari_olustur(arayan_no: str) -> list:
    """Sadece bu arayan numaraya yetkili hafıza araçlarını üretir."""
    if len(rakamlari_al(arayan_no)) < 7:
        # Gizli / geçersiz numaralar için kalıcı hafıza araçları kapalı
        return []

    def _kayit_al_ve_hazirla(rehber: dict) -> tuple[str, dict]:
        anahtar = _eslesen_anahtar_bul(rehber, arayan_no) or arayan_no.strip()
        kayit = kayit_normalize(rehber.get(anahtar))
        return anahtar, kayit

    def hafiza_ekle(bilgi: str) -> str:
        """Arayan kişinin kalıcı hafızasına yeni ve kısa bir not ekler.

        Args:
            bilgi: Kaydedilecek kısa ve net bilgi (ör. 'Yarın 15:00 dişçi randevusu var').
        """
        temiz = (bilgi or "").strip()
        if not temiz:
            return "Hata: Kaydedilecek bilgi boş."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            anahtar, kayit = _kayit_al_ve_hazirla(rehber)

            mevcut_kucuk = {tr_kucult(n) for n in kayit["notlar"]}
            if tr_kucult(temiz) not in mevcut_kucuk:
                kayit["notlar"].append(temiz)
                if len(kayit["notlar"]) > MAX_NOT:
                    kayit["notlar"] = kayit["notlar"][-MAX_NOT:]
                rehber[anahtar] = kayit
                _rehber_kaydet_kilitsiz(rehber)
                print(f"[HAFIZA +] {anahtar}: {temiz}", flush=True)
                return f"Kaydedildi: {temiz}"
            return f"Bu bilgi zaten kayıtlı: {temiz}"

    def hafiza_sil(silinecek_ifade: str) -> str:
        """Arayan kişinin kalıcı hafızasından eşleşen notu siler.

        Args:
            silinecek_ifade: Silinecek notun sıra numarası (ör. '1') veya içinde geçen anahtar kelime (ör. 'dişçi').
        """
        hedef = (silinecek_ifade or "").strip()
        if not hedef:
            return "Hata: Silinecek ifade boş."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
            if not anahtar:
                return "Bu numara için kayıtlı not bulunamadı."

            kayit = kayit_normalize(rehber[anahtar])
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

            rehber[anahtar] = kayit
            _rehber_kaydet_kilitsiz(rehber)
            print(f"[HAFIZA -] {anahtar}: {silinenler}", flush=True)
            return f"Silindi: {', '.join(silinenler)}"

    def tum_hafizayi_sil() -> str:
        """Arayan kişinin tüm kalıcı notlarını temizler (ismi ve tonu korunur)."""
        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            anahtar = _eslesen_anahtar_bul(rehber, arayan_no)
            if not anahtar:
                return "Zaten kayıtlı not yok."
            kayit = kayit_normalize(rehber[anahtar])
            kayit["notlar"] = []
            rehber[anahtar] = kayit
            _rehber_kaydet_kilitsiz(rehber)
            print(f"[HAFIZA TEMIZ] {anahtar}", flush=True)
            return "Tüm notlar silindi."

    def isim_kaydet(yeni_isim: str) -> str:
        """Arayan kişinin rehberdeki adını kaydeder veya günceller.

        Args:
            yeni_isim: Kişinin adı (ör. 'Mehmet' veya 'Ahmet Bey').
        """
        ad = (yeni_isim or "").strip()
        if not ad:
            return "Hata: İsim boş olamaz."

        with REHBER_LOCK:
            rehber = _rehber_yukle_kilitsiz()
            anahtar, kayit = _kayit_al_ve_hazirla(rehber)
            kayit["isim"] = ad
            rehber[anahtar] = kayit
            _rehber_kaydet_kilitsiz(rehber)
            print(f"[ISIM KAYIT] {anahtar} -> {ad}", flush=True)
            return f"İsim '{ad}' olarak kaydedildi."

    return [hafiza_ekle, hafiza_sil, tum_hafizayi_sil, isim_kaydet]


def xml_yanit(vr: VoiceResponse) -> Response:
    return Response(str(vr), mimetype="text/xml")


def gemini_cevap_uret(call_sid: str, arayan_no: str, kullanici_sozu: str) -> str:
    kisi = kisi_bilgisi_getir(arayan_no)
    konusma = gecmis[call_sid]
    konusma.append(
        types.Content(role="user", parts=[types.Part.from_text(text=kullanici_sozu)])
    )
    if len(konusma) > MAX_GECMIS:
        konusma[:] = konusma[-MAX_GECMIS:]

    ekler = []
    if kisi["isim"]:
        ekler.append(f"Arayan kişinin adı: {kisi['isim']}. Doğal oldukça ismiyle hitap et.")
    if kisi["ton"]:
        ekler.append(f"Bu kişiyle konuşma tonun: {kisi['ton']}.")
    if kisi["notlar"]:
        numarali = "\n".join(f"{i + 1}. {n}" for i, n in enumerate(kisi["notlar"]))
        ekler.append(f"Bu kişi hakkındaki kayıtlı hafıza notların:\n{numarali}")
    else:
        ekler.append("Bu kişi hakkında henüz kayıtlı hafıza notu yok.")

    sistem_talimati = TEMEL_SYSTEM_PROMPT + "\n\n" + "\n".join(ekler)
    araclar = arayan_araclari_olustur(arayan_no)

    config = types.GenerateContentConfig(
        system_instruction=sistem_talimati,
        tools=araclar if araclar else None,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            maximum_remote_calls=4
        ),
    )

    # list(konusma) kopyası gönderilir ki ara tool çağrıları sohbet geçmişini şişirmesin
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=list(konusma),
        config=config,
    )

    cevap = (response.text or "Kusura bakmayın, şu an anlayamadım.").strip()
    cevap = cevap.replace("*", "").replace("#", "").replace("`", "")

    konusma.append(
        types.Content(role="model", parts=[types.Part.from_text(text=cevap)])
    )
    return cevap


@app.route("/", methods=["GET"])
def saglik():
    return "Yanki sesli botu calisiyor (Gemini API + Hafiza).", 200


@app.route("/voice", methods=["POST"])
@app.route("/webhook", methods=["POST"])
@app.route("/incoming", methods=["POST"])
@app.route("/", methods=["POST"])
def arama_basladi():
    arayan_no = request.values.get("From", "")
    kisi = kisi_bilgisi_getir(arayan_no)
    isim = kisi["isim"]

    print(f"[ARAMA] From={arayan_no} -> Kisi={isim or 'Bilinmeyen'} ({len(kisi['notlar'])} not)", flush=True)

    vr = VoiceResponse()
    gather = Gather(
        input="speech",
        language=LANG,
        speech_timeout="auto",
        action="/cevap",
        method="POST",
    )

    if isim:
        karsilama = f"Merhaba {isim}, ben Yankı. Dinliyorum, nasıl yardımcı olabilirim?"
    else:
        karsilama = "Merhaba, ben Yankı. Dinliyorum, nasıl yardımcı olabilirim?"

    gather.say(karsilama, voice=VOICE_NAME, language=LANG)
    vr.append(gather)

    vr.say("Sesinizi alamadım, lütfen tekrar deneyin. Görüşmek üzere.", voice=VOICE_NAME, language=LANG)
    vr.hangup()
    return xml_yanit(vr)


@app.route("/cevap", methods=["POST"])
def konusma_cevapla():
    call_sid = request.values.get("CallSid", "test-call")
    arayan_no = request.values.get("From", "")
    kisi = kisi_bilgisi_getir(arayan_no)
    isim = kisi["isim"]
    soylenen = (request.values.get("SpeechResult") or "").strip()

    etiket = f"{isim} ({arayan_no})" if isim else arayan_no
    print(f"[ARAYAN {etiket}]: {soylenen}", flush=True)

    vr = VoiceResponse()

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

    if any(k in tr_kucult(soylenen) for k in ("görüşürüz", "hoşça kal", "kapat", "bay bay")):
        gecmis.pop(call_sid, None)
        veda = f"Görüşmek üzere {isim}, iyi günler dilerim." if isim else "Görüşmek üzere, iyi günler dilerim."
        vr.say(veda, voice=VOICE_NAME, language=LANG)
        vr.hangup()
        return xml_yanit(vr)

    try:
        cevap = gemini_cevap_uret(call_sid, arayan_no, soylenen)
        print(f"[YANKI  {etiket}]: {cevap}", flush=True)
    except Exception as e:
        print(f"[HATA   {call_sid}]: {e}", flush=True)
        cevap = "Kısa bir teknik sorun yaşadım, lütfen tekrar söyler misiniz?"

    gather = Gather(
        input="speech",
        language=LANG,
        speech_timeout="auto",
        action="/cevap",
        method="POST",
    )
    gather.say(cevap, voice=VOICE_NAME, language=LANG)
    vr.append(gather)

    vr.say("Hattasınız mı? Başka bir şey sormak istemiyorsanız görüşmek üzere.", voice=VOICE_NAME, language=LANG)
    vr.hangup()
    return xml_yanit(vr)


@app.route("/durum", methods=["POST"])
def arama_durumu():
    call_sid = request.values.get("CallSid", "")
    durum = request.values.get("CallStatus", "")
    if durum in ("completed", "canceled", "failed", "busy", "no-answer"):
        gecmis.pop(call_sid, None)
        print(f"[KAPANDI {call_sid}] durum={durum}, gecmis temizlendi.", flush=True)
    return "", 204