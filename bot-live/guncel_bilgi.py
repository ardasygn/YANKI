"""Guncel tarih/saat, Open-Meteo hava durumu ve Google Arama yardimci modulu."""

from datetime import datetime, timedelta, timezone
import json
import re
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from google.genai import types

__all__ = [
    "TR_SAAT_DILIMI",
    "VARSAYILAN_ARAMA_MODELLERI",
    "turkiye_tarih_saat_metni",
    "guncel_sistem_eki",
    "hava_durumu",
    "web_ara_olustur",
    "google_search_araci",
    "guncel_live_tool_bildirimleri",
]

TR_SAAT_DILIMI = timezone(timedelta(hours=3))

AY_ADLARI = (
    "Ocak",
    "Şubat",
    "Mart",
    "Nisan",
    "Mayıs",
    "Haziran",
    "Temmuz",
    "Ağustos",
    "Eylül",
    "Ekim",
    "Kasım",
    "Aralık",
)

GUN_ADLARI = (
    "Pazartesi",
    "Salı",
    "Çarşamba",
    "Perşembe",
    "Cuma",
    "Cumartesi",
    "Pazar",
)

VARSAYILAN_ARAMA_MODELLERI = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
]

WMO_ACIKLAMALARI: dict[int, str] = {
    0: "açık",
    1: "az bulutlu",
    2: "parçalı bulutlu",
    3: "kapalı",
    45: "sisli",
    48: "sisli",
    51: "hafif çisenti",
    53: "hafif çisenti",
    55: "hafif çisenti",
    56: "hafif çisenti",
    57: "hafif çisenti",
    61: "yağmurlu",
    63: "yağmurlu",
    65: "yağmurlu",
    66: "yağmurlu",
    67: "yağmurlu",
    71: "karlı",
    73: "karlı",
    75: "karlı",
    77: "karlı",
    80: "sağanak yağışlı",
    81: "sağanak yağışlı",
    82: "sağanak yağışlı",
    85: "karlı",
    86: "karlı",
    95: "gök gürültülü fırtınalı",
    96: "gök gürültülü fırtınalı",
    99: "gök gürültülü fırtınalı",
}


def turkiye_tarih_saat_metni() -> str:
    """Turkiye saatine (UTC+3) gore okunakli Turkce tarih ve saat metni dondurur."""
    simdi = datetime.now(TR_SAAT_DILIMI)
    ay = AY_ADLARI[simdi.month - 1]
    gun = GUN_ADLARI[simdi.weekday()]
    return f"{simdi.day} {ay} {simdi.year} {gun}, saat {simdi.strftime('%H:%M')} (Türkiye saati)"


def guncel_sistem_eki(canli_google_arama: bool = True) -> str:
    """Guncel tarih/saat ve canli bilgi araclarini zorunlu kilan sistem talimati eki uretir."""
    tarih_saat = turkiye_tarih_saat_metni()
    if canli_google_arama:
        arama_kurali = (
            "Hava durumu sorulursa 'hava_durumu' aracını, diğer güncel konularda "
            "(futbol skorları, maç sonuçları, haberler, döviz kurları, güncel olaylar) "
            "yerleşik Google Arama aracını mutlaka kullan."
        )
    else:
        arama_kurali = (
            "Hava durumu sorulursa 'hava_durumu' aracını, diğer güncel konularda "
            "(futbol skorları, maç sonuçları, haberler, döviz kurları, güncel olaylar) "
            "'web_ara' aracını mutlaka kullan."
        )
    return (
        f"Şu anki tarih ve saat: {tarih_saat}. "
        "Arayan kişi güncel veya canlı bir bilgi sorduğunda (maç skoru, bugünkü veya yarınki hava durumu, "
        "son dakika haberleri, döviz kuru, güncel olaylar vb.) asla tahmin yürütme ve konuyu geçiştirme. "
        f"{arama_kurali} "
        "Bulduğun sonucu yıldız, madde işareti veya markdown kullanmadan en fazla 1-3 kısa, doğal Türkçe "
        "konuşma cümlesiyle özetle."
    )


def _wmo_aciklama(kod: int | None) -> str:
    if kod is None:
        return "değişken"
    try:
        return WMO_ACIKLAMALARI.get(int(kod), "değişken")
    except (TypeError, ValueError):
        return "değişken"


def _json_get(url: str, timeout: float = 5.0) -> dict:
    istek = Request(url, headers={"User-Agent": "YankiAsistan/1.0 (+https://open-meteo.com)"})
    with urlopen(istek, timeout=timeout) as yanit:
        return json.loads(yanit.read().decode("utf-8"))


def _yuvarla_metin(deger) -> str | None:
    if deger is None:
        return None
    try:
        return str(int(round(float(deger))))
    except (TypeError, ValueError):
        return None


def _gun_etiketi(tarih_str: str, indeks: int) -> str:
    if indeks == 0:
        return "Bugün"
    if indeks == 1:
        return "Yarın"
    try:
        dt = datetime.strptime(tarih_str, "%Y-%m-%d")
        return f"{dt.day} {AY_ADLARI[dt.month - 1]} {GUN_ADLARI[dt.weekday()]}"
    except Exception:
        return tarih_str or f"{indeks + 1}. gün"


def _duz_konusma_metni(metin: str) -> str:
    temiz = (metin or "").replace("*", "").replace("#", "").replace("`", "")
    temiz = re.sub(r"^\s*[-•]\s+", "", temiz, flags=re.MULTILINE)
    temiz = re.sub(r"\s+", " ", temiz).strip()
    return temiz


def hava_durumu(sehir: str, gun_sayisi: int = 3) -> str:
    """Belirtilen şehir için güncel hava durumunu ve günlük tahmini Türkçe konuşma metni olarak döndürür.

    Args:
        sehir: Hava durumu sorulan şehir adı (ör. 'İstanbul', 'Ankara', 'İzmir').
        gun_sayisi: Kaç günlük tahmin getirileceği (1 ile 7 arası, varsayılan 3).
    """
    temiz_sehir = (sehir or "").strip()
    if not temiz_sehir:
        return "Hava durumu için lütfen bir şehir adı belirt."

    try:
        gun = int(gun_sayisi)
    except (TypeError, ValueError):
        gun = 3
    gun = max(1, min(7, gun))

    print(f"[HAVA DURUMU] {temiz_sehir} ({gun} gun)", flush=True)

    try:
        geo_qs = urlencode({"name": temiz_sehir, "count": 1, "language": "tr", "format": "json"})
        geo_url = f"https://geocoding-api.open-meteo.com/v1/search?{geo_qs}"
        geo_veri = _json_get(geo_url, timeout=5.0)
        sonuclar = geo_veri.get("results") or []
        if not sonuclar:
            return f"'{temiz_sehir}' için şehir bilgisi bulunamadı."

        konum = sonuclar[0]
        enlem = konum["latitude"]
        boylam = konum["longitude"]
        sehir_adi = str(konum.get("name") or temiz_sehir).strip()

        tahmin_url = (
            "https://api.open-meteo.com/v1/forecast?"
            f"latitude={enlem}&longitude={boylam}"
            "&current=temperature_2m,apparent_temperature,weather_code,wind_speed_10m"
            "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            f"&timezone=Europe%2FIstanbul&forecast_days={gun}"
        )
        veri = _json_get(tahmin_url, timeout=5.0)
    except (URLError, TimeoutError, OSError, ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"[HAVA DURUMU HATA] {temiz_sehir}: {e}", flush=True)
        return f"{temiz_sehir} için hava durumu bilgisine şu an ulaşılamadı."

    parcalar: list[str] = []

    anlik = veri.get("current") or {}
    if anlik:
        durum = _wmo_aciklama(anlik.get("weather_code"))
        sicaklik = _yuvarla_metin(anlik.get("temperature_2m"))
        hissedilen = _yuvarla_metin(anlik.get("apparent_temperature"))
        ruzgar = _yuvarla_metin(anlik.get("wind_speed_10m"))

        cumle = f"{sehir_adi} için şu an hava {durum}"
        if sicaklik is not None:
            cumle += f", sıcaklık {sicaklik} derece"
            if hissedilen is not None and hissedilen != sicaklik:
                cumle += f", hissedilen {hissedilen} derece"
        if ruzgar is not None:
            cumle += f", rüzgar saatte {ruzgar} kilometre"
        parcalar.append(cumle + ".")

    gunluk = veri.get("daily") or {}
    tarihler = gunluk.get("time") or []
    kodlar = gunluk.get("weather_code") or []
    en_yuksekler = gunluk.get("temperature_2m_max") or []
    en_dusukler = gunluk.get("temperature_2m_min") or []
    yagis_ihtimalleri = gunluk.get("precipitation_probability_max") or []

    gun_adedi = min(gun, len(tarihler))
    for i in range(gun_adedi):
        etiket = _gun_etiketi(str(tarihler[i]), i)
        durum = _wmo_aciklama(kodlar[i] if i < len(kodlar) else None)
        en_dusuk = _yuvarla_metin(en_dusukler[i] if i < len(en_dusukler) else None)
        en_yuksek = _yuvarla_metin(en_yuksekler[i] if i < len(en_yuksekler) else None)
        yagis = _yuvarla_metin(yagis_ihtimalleri[i] if i < len(yagis_ihtimalleri) else None)

        satir = f"{etiket} {durum}"
        if en_dusuk is not None and en_yuksek is not None:
            satir += f", en düşük {en_dusuk} en yüksek {en_yuksek} derece"
        elif en_yuksek is not None:
            satir += f", en yüksek {en_yuksek} derece"
        if yagis is not None and int(yagis) > 0:
            satir += f", yağış ihtimali yüzde {yagis}"
        parcalar.append(satir + ".")

    if not parcalar:
        return f"{sehir_adi} için hava durumu verisi alınamadı."

    return _duz_konusma_metni(" ".join(parcalar))


def web_ara_olustur(genai_client, model_listesi: list[str] | None = None):
    """google-genai otomatik arac cagrisiyla uyumlu `web_ara(sorgu: str) -> str` fonksiyonu uretir."""
    modeller = list(model_listesi) if model_listesi else list(VARSAYILAN_ARAMA_MODELLERI)

    def web_ara(sorgu: str) -> str:
        """Güncel haberler, maç skorları, döviz kurları veya canlı olaylar için internette Google araması yapar.

        Args:
            sorgu: İnternette aranacak güncel soru veya konu (ör. 'Fenerbahçe son maç sonucu' veya 'dolar kuru').
        """
        temiz_sorgu = (sorgu or "").strip()
        if not temiz_sorgu:
            return "Arama yapmak için bir konu veya soru belirtmelisin."

        print(f"[WEB ARA] {temiz_sorgu}", flush=True)
        tarih_saat = turkiye_tarih_saat_metni()
        istek = (
            f"Şu anki tarih ve saat: {tarih_saat}.\n"
            f"Kullanıcının sorusu: {temiz_sorgu}\n"
            "Google arama sonuçlarına dayanarak soruyu yalın, doğal konuşma Türkçesiyle en fazla 2-3 kısa "
            "cümlede yanıtla. Yıldız, madde işareti, başlık veya markdown kullanma."
        )

        son_hata = ""
        for model_adi in modeller:
            try:
                yanit = genai_client.models.generate_content(
                    model=model_adi,
                    contents=istek,
                    config=types.GenerateContentConfig(
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                        temperature=0.2,
                    ),
                )
                ham_metin = (getattr(yanit, "text", None) or "").strip()
                if not ham_metin:
                    adaylar = getattr(yanit, "candidates", None) or []
                    if adaylar:
                        icerik = getattr(adaylar[0], "content", None)
                        parcalar = getattr(icerik, "parts", None) or []
                        ham_metin = " ".join(
                            str(getattr(p, "text", "") or "") for p in parcalar if getattr(p, "text", None)
                        ).strip()
                temiz = _duz_konusma_metni(ham_metin)
                if temiz:
                    return temiz
            except Exception as e:
                son_hata = str(e)
                print(f"[WEB ARA HATA] {model_adi}: {son_hata[:140]}", flush=True)

        if son_hata:
            print(f"[WEB ARA BASARISIZ] {temiz_sorgu}: {son_hata[:140]}", flush=True)
        return "Güncel arama sonucuna şu an ulaşılamadı, birazdan tekrar sorabilirsin."

    return web_ara


def google_search_araci() -> types.Tool:
    """Gemini Live API icin yerlesik Google Arama aracini dondurur."""
    return types.Tool(google_search=types.GoogleSearch())


def guncel_live_tool_bildirimleri() -> list[types.FunctionDeclaration]:
    """Gemini Live API icin `hava_durumu` fonksiyon bildirimini dondurur."""
    return [
        types.FunctionDeclaration(
            name="hava_durumu",
            description="Belirtilen şehir için güncel hava durumunu ve günlük tahmini Türkçe olarak getirir.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "sehir": types.Schema(
                        type=types.Type.STRING,
                        description="Hava durumu sorulan şehir adı (ör. 'İstanbul', 'Ankara', 'İzmir').",
                    ),
                    "gun_sayisi": types.Schema(
                        type=types.Type.INTEGER,
                        description="Kaç günlük tahmin getirileceği (1 ile 7 arası, varsayılan 3).",
                    ),
                },
                required=["sehir"],
            ),
        )
    ]
