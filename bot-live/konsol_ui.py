"""Windows PowerShell 5.1 uyumlu, sifir bagimlilikli temiz canli konsol arayuzu."""

import ctypes
from datetime import datetime
import os
import re
import sys

__all__ = [
    "kisa_ad",
    "gurultu_temizle",
    "baslangic_paneli",
    "arama_basladi",
    "arama_bitti",
    "olay",
    "hata",
    "CanliSohbetYazici",
]

_ANSI_SIFIRLA = "\x1b[0m"
_ANSI_KALIN = "\x1b[1m"
_ANSI_SOLUK = "\x1b[90m"
_ANSI_KIRMIZI = "\x1b[91m"
_ANSI_YESIL = "\x1b[92m"
_ANSI_SARI = "\x1b[93m"
_ANSI_MAVI = "\x1b[94m"
_ANSI_MOR = "\x1b[95m"
_ANSI_CAMGOBEGI = "\x1b[96m"

_ETIKET_RENKLERI = {
    "arac": _ANSI_MAVI,
    "muzik": _ANSI_MOR,
    "hafiza": _ANSI_YESIL,
    "kesildi": _ANSI_SARI,
    "guvenlik": _ANSI_KIRMIZI,
    "sistem": _ANSI_SOLUK,
}

_GURULTU_DESEN = re.compile(r"</?\s*noise\s*>|\[\s*noise\s*\]", flags=re.IGNORECASE)
_NUMARA_EK_DESEN = re.compile(r"\s*-\s*\+?\d[\d\s-]{6,}$")

_WIN_VT_HAZIR: bool | None = None


def _windows_vt100_etkinlestir() -> bool:
    """Windows konsolunda ANSI VT100 islemeyi yalnizca gercek TTY uzerinde etkinlestirir."""
    global _WIN_VT_HAZIR
    if _WIN_VT_HAZIR is not None:
        return _WIN_VT_HAZIR
    if os.name != "nt":
        _WIN_VT_HAZIR = True
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        std_output_handle = -11
        enable_vt = 0x0004
        handle = kernel32.GetStdHandle(std_output_handle)
        if handle in (0, -1):
            _WIN_VT_HAZIR = False
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            _WIN_VT_HAZIR = False
            return False
        if mode.value & enable_vt:
            _WIN_VT_HAZIR = True
            return True
        if kernel32.SetConsoleMode(handle, mode.value | enable_vt):
            _WIN_VT_HAZIR = True
            return True
    except Exception:
        pass
    _WIN_VT_HAZIR = False
    return False


def _renkli_mi(stream=None) -> bool:
    hedef = stream if stream is not None else sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    isatty_fn = getattr(hedef, "isatty", None)
    if not callable(isatty_fn):
        return False
    try:
        if not isatty_fn():
            return False
    except Exception:
        return False
    if os.name == "nt":
        return _windows_vt100_etkinlestir()
    return os.environ.get("TERM", "").lower() != "dumb"


def _boya(metin: str, *kodlar: str, stream=None) -> str:
    if not kodlar or not _renkli_mi(stream):
        return metin
    return "".join(kodlar) + metin + _ANSI_SIFIRLA


def _saat_damgasi() -> str:
    return datetime.now().strftime("%H:%M:%S")


def kisa_ad(isim: str, numara: str) -> str:
    """Sohbet satirlarinda tekrarlanacak kisa ve temiz gorunen adi uretir."""
    temiz_isim = _NUMARA_EK_DESEN.sub("", (isim or "").strip()).strip()
    if temiz_isim:
        ilk_kelime = temiz_isim.split()[0]
        return ilk_kelime[:14]

    temiz_no = (numara or "").strip()
    rakamlar = re.sub(r"\D", "", temiz_no)
    if len(rakamlar) >= 7:
        return f"...{rakamlar[-4:]}"
    if temiz_no:
        return temiz_no[:14]
    return "Arayan"


def gurultu_temizle(metin: str) -> str:
    """Transkriptten <noise> / [noise] etiketlerini temizler; yalnizca gurultu/bosluksa '' doner."""
    if not metin:
        return ""
    temiz = _GURULTU_DESEN.sub("", str(metin))
    temiz = re.sub(r"[ \t]{2,}", " ", temiz)
    if not temiz.strip():
        return ""
    return temiz


def baslangic_paneli(
    port,
    public_url: str,
    ses: str,
    mod: str,
    sessizlik_ms: int,
    muzik_bilgi: str,
    modeller,
    sifre_notu: str = "",
) -> None:
    """Sunucu acilisinda tek parca cerceveli ozet paneli yazdirir."""
    if isinstance(modeller, (list, tuple)):
        model_str = ", ".join(str(m) for m in modeller)
    else:
        model_str = str(modeller or "-")

    cizgi = "=" * 68
    satirlar = [
        f"  Port / URL    : {port} | {public_url or '(PUBLIC_URL tanimsiz)'}",
        f"  Ses / Akis    : {ses} | mod={mod} | sessizlik={sessizlik_ms} ms",
        f"  Bekleme Muzik : {muzik_bilgi}",
        f"  Modeller      : {model_str}",
    ]
    if sifre_notu:
        satirlar.append(f"  Guvenlik      : {sifre_notu}")

    print("", flush=True)
    print(_boya(cizgi, _ANSI_CAMGOBEGI), flush=True)
    print(_boya("  YANKI LIVE  |  Gercek Zamanli Sesli Asistan", _ANSI_KALIN, _ANSI_CAMGOBEGI), flush=True)
    print(_boya(cizgi, _ANSI_CAMGOBEGI), flush=True)
    for satir in satirlar:
        print(satir, flush=True)
    print(_boya(cizgi, _ANSI_CAMGOBEGI), flush=True)


def arama_basladi(
    isim: str,
    numara: str,
    yon: str,
    model: str,
    kayitli: bool,
    not_sayisi: int,
) -> None:
    """Arama basladiginda temiz yatay ayirici ve 2 satirlik baslik yazdirir."""
    cizgi = "-" * 68
    yon_temiz = (yon or "inbound").strip().lower()
    yon_etiket = "Dis Arama" if yon_temiz.startswith("outbound") else "Gelen Arama"

    temiz_isim = (isim or "").strip()
    temiz_no = (numara or "").strip()
    if temiz_isim and temiz_no:
        kisi_str = f"{temiz_isim} ({temiz_no})"
    else:
        kisi_str = temiz_isim or temiz_no or "Bilinmeyen Arayan"

    kayit_etiket = f"Kayitli, {int(not_sayisi)} not" if kayitli else "Yeni Arayan"
    saat = _saat_damgasi()

    print("", flush=True)
    print(_boya(cizgi, _ANSI_SOLUK), flush=True)
    print(
        f"  {_boya(saat, _ANSI_SOLUK)}  {_boya(yon_etiket, _ANSI_KALIN, _ANSI_YESIL)}  "
        f"{_boya(kisi_str, _ANSI_KALIN)}  [{kayit_etiket}]",
        flush=True,
    )
    print(f"  {_boya('Model', _ANSI_SOLUK)}     : {model}", flush=True)
    print(_boya(cizgi, _ANSI_SOLUK), flush=True)


def arama_bitti(
    isim: str,
    numara: str,
    sure_sn: float | None = None,
    maliyet_usd: float | None = None,
    durum: str = "",
) -> None:
    """Arama bittiginde tek satirlik ozet ve kapanis ayirici yazdirir."""
    cizgi = "-" * 68
    ad = kisa_ad(isim, numara)
    parcalar = [f"Arama bitti: {ad}"]
    if durum:
        parcalar.append(f"durum={durum}")
    if sure_sn is not None:
        parcalar.append(f"sure={float(sure_sn):.1f} sn")
    if maliyet_usd is not None:
        parcalar.append(f"maliyet=${float(maliyet_usd):.3f}")

    ozet = " | ".join(parcalar)
    print(f"  {_boya(_saat_damgasi(), _ANSI_SOLUK)}  {_boya(ozet, _ANSI_SOLUK)}", flush=True)
    print(_boya(cizgi, _ANSI_SOLUK), flush=True)


def olay(etiket: str, mesaj: str) -> None:
    """Girintili olay satiri yazdirir: '          * [Etiket] mesaj'."""
    temiz_etiket = (etiket or "Sistem").strip()
    renk = _ETIKET_RENKLERI.get(temiz_etiket.lower(), _ANSI_SOLUK)
    etiket_str = _boya(f"[{temiz_etiket}]", renk)
    print(f"          * {etiket_str} {mesaj}", flush=True)


def hata(mesaj: str) -> None:
    """Temiz hata satiri yazdirir."""
    etiket = _boya("[HATA]", _ANSI_KALIN, _ANSI_KIRMIZI)
    print(f"  {_boya(_saat_damgasi(), _ANSI_SOLUK)}  {etiket} {mesaj}", flush=True)


class CanliSohbetYazici:
    """Canli transkript akislarini zaman damgali, gurultusuz ve hizali sekilde konsola yazar."""

    def __init__(self, arayan_ad: str = "", arayan_no: str = "") -> None:
        self.arayan_ad: str = (arayan_ad or "").strip()
        self.arayan_no: str = (arayan_no or "").strip()
        self.gorunen_ad: str = kisa_ad(self.arayan_ad, self.arayan_no)
        self.aktif_konusan: str | None = None
        self._son_karakter_bosluk: bool = False

    def _etiket_genisligi(self) -> int:
        return max(6, len(self.gorunen_ad), len("Yanki"))

    def satir_kapat(self) -> None:
        if self.aktif_konusan is not None:
            print("", flush=True)
            self.aktif_konusan = None
            self._son_karakter_bosluk = False

    def isim_guncelle(self, yeni_isim: str) -> None:
        temiz = (yeni_isim or "").strip()
        if temiz:
            self.arayan_ad = temiz
            self.gorunen_ad = kisa_ad(self.arayan_ad, self.arayan_no)

    def _konusan_yaz(self, rol: str, parca: str) -> None:
        temiz = gurultu_temizle(parca)
        if not temiz:
            return

        if self.aktif_konusan != rol:
            self.satir_kapat()
            saat = _boya(_saat_damgasi(), _ANSI_SOLUK)
            genislik = self._etiket_genisligi()
            if rol == "yanki":
                etiket = _boya(f"{'Yanki':<{genislik}}", _ANSI_KALIN, _ANSI_CAMGOBEGI)
            else:
                etiket = _boya(f"{self.gorunen_ad:<{genislik}}", _ANSI_KALIN, _ANSI_YESIL)
            print(f"  {saat}  {etiket}: ", end="", flush=True)
            self.aktif_konusan = rol
            self._son_karakter_bosluk = False
            temiz = temiz.lstrip()
            if not temiz:
                return
        elif self._son_karakter_bosluk and temiz.startswith(" "):
            temiz = temiz.lstrip(" ")
            if not temiz:
                return

        print(temiz, end="", flush=True)
        self._son_karakter_bosluk = temiz.endswith(" ")

    def yaz_arayan(self, parca: str) -> None:
        self._konusan_yaz("arayan", parca)

    def yaz_yanki(self, parca: str) -> None:
        self._konusan_yaz("yanki", parca)

    def olay(self, etiket: str, mesaj: str) -> None:
        self.satir_kapat()
        olay(etiket, mesaj)

    def hata(self, mesaj: str) -> None:
        self.satir_kapat()
        hata(mesaj)
