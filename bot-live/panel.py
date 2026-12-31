"""Yanki Live icin tek pencereli interaktif terminal kontrol paneli ve gomulu Uvicorn yoneticisi."""

import os
import re
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import konsol_ui

__all__ = [
    "SES_SECENEKLERI",
    "SOZ_KESME_MODLARI",
    "numara_duzenle",
    "ozet_baslik_metni",
    "dis_arama_tetikle",
    "canli_arama_izle",
    "sunucu_baslat",
    "main",
]

SES_SECENEKLERI = ("Aoede", "Puck", "Charon", "Kore", "Fenrir", "Zephyr")
SOZ_KESME_MODLARI = ("akilli", "siraya_al", "kes", "yoksay")


def numara_duzenle(ham: str) -> str:
    """Bosluk/tireleri temizler; yerel Turkiye numaralarini E.164 (+905XXXXXXXXX) bicimine cevirir."""
    temiz = (ham or "").strip()
    if not temiz:
        return ""

    arti_var = temiz.startswith("+")
    rakamlar = re.sub(r"\D", "", temiz)
    if not rakamlar:
        return ""

    if arti_var:
        return f"+{rakamlar}"

    if rakamlar.startswith("00") and len(rakamlar) > 4:
        return f"+{rakamlar[2:]}"

    if len(rakamlar) == 11 and rakamlar.startswith("05"):
        return f"+90{rakamlar[1:]}"

    if len(rakamlar) == 10 and rakamlar.startswith("5"):
        return f"+90{rakamlar}"

    if len(rakamlar) == 12 and rakamlar.startswith("905"):
        return f"+{rakamlar}"

    return rakamlar


def _acik_kapali(deger: bool) -> str:
    return "ACIK" if bool(deger) else "KAPALI"


def ozet_baslik_metni(ayarlar: dict, ozet: dict, port: int = 6931) -> str:
    """Panel ust bilgi kutusunu duz metin olarak (sifir ham ANSI kodu) uretir."""
    cizgi = "=" * 72
    public_url = str(ayarlar.get("PUBLIC_URL") or "").strip() or "(tanimsiz)"
    ses = str(ayarlar.get("LIVE_VOICE") or "Aoede")
    model = str(ayarlar.get("LIVE_MODEL") or "-")
    mod = str(ayarlar.get("GONDERIM_MODU") or "akisli")
    sessizlik = ayarlar.get("SESSIZLIK_MS", 600)
    esik = ayarlar.get("KONUSMA_ESIK_RMS", 450)
    muzik = _acik_kapali(ayarlar.get("BEKLEME_MUZIK", True))
    filtre = _acik_kapali(ayarlar.get("SES_FILTRE", True))
    tasarruf = _acik_kapali(ayarlar.get("TOKEN_TASARRUF_MODU", True))
    soz_kesme_modu = str(ayarlar.get("SOZ_KESME_MODU") or "akilli")
    soz_kesme_sure_ms = int(ayarlar.get("SOZ_KESME_SURE_MS", 1400) or 1400)
    caldir_ara = _acik_kapali(ayarlar.get("CALDIR_ARA_AKTIF", True))
    geri_gecikme = float(ayarlar.get("GERI_ARAMA_GECIKME_SN", 3.0) or 3.0)
    hakem_durum = _acik_kapali(ayarlar.get("LIVE_ANLAM_HAKEMI", True))

    arama_sayisi = int(ozet.get("gunluk_arama_sayisi", 0) or 0)
    arama_limiti = int(ozet.get("gunluk_arama_limiti", 20) or 20)
    maliyet = float(ozet.get("gunluk_maliyet_usd", 0.0) or 0.0)
    maliyet_tavan = float(ozet.get("gunluk_maliyet_tavani_usd", 3.0) or 3.0)
    izinli_adet = len(ozet.get("izinli_numaralar") or [])
    ret_adet = len(ozet.get("ret_listesi") or [])

    satirlar = [
        cizgi,
        "  YANKI LIVE  |  Tek Pencere Kontrol Paneli",
        cizgi,
        f"  Sunucu    : http://127.0.0.1:{port}  |  Public: {public_url}",
        f"  Ses       : {ses}  |  Model: {model}",
        f"  Akis      : mod={mod} | sessizlik={sessizlik} ms | esik={esik}",
        f"  Ozellik   : muzik={muzik} | filtre={filtre} | tasarruf={tasarruf}",
        f"  Soz Kesme : {soz_kesme_modu} ({soz_kesme_sure_ms}ms) | Hakem={hakem_durum}",
        f"  Caldir-Ara: {caldir_ara} ({geri_gecikme:g} sn)",
        (
            f"  Kota      : {arama_sayisi}/{arama_limiti} arama | "
            f"${maliyet:.3f} / ${maliyet_tavan:.2f} | "
            f"Izinli={izinli_adet} | Ret={ret_adet}"
        ),
        cizgi,
    ]
    return "\n".join(satirlar)


def dis_arama_tetikle(
    port: int,
    sifre: str,
    numara: str,
    mesaj: str = "",
    timeout: float = 15.0,
) -> tuple[bool, int, str]:
    """Yerel /beni-ara ucuna POST istegi atarak tum guvenlik/kota kurallariyla arama baslatir."""
    url = f"http://127.0.0.1:{int(port)}/beni-ara"
    form = {"sifre": str(sifre or ""), "numara": str(numara or "")}
    temiz_mesaj = (mesaj or "").strip()
    if temiz_mesaj:
        form["mesaj"] = temiz_mesaj

    govde = urlencode(form).encode("utf-8")
    istek = Request(
        url,
        data=govde,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urlopen(istek, timeout=timeout) as yanit:
            metin = yanit.read().decode("utf-8", errors="replace").strip()
            kod = int(getattr(yanit, "status", 200) or 200)
            return (200 <= kod < 300), kod, metin
    except HTTPError as e:
        try:
            hata_govde = e.read().decode("utf-8", errors="replace").strip()
        except Exception:
            hata_govde = str(e)
        return False, int(e.code), hata_govde
    except (URLError, TimeoutError, OSError) as e:
        return False, 0, f"Sunucuya baglanilamadi: {e}"


def canli_arama_izle(
    bot_app_mod,
    hedef_numara: str = "",
    hedef_isim: str = "",
    bekleme_sn: float | None = None,
    giden_arama: bool = True,
    bitis_olayi: threading.Event | None = None,
) -> dict:
    """Ayni pencerede canli arama olaylarini (caliyor -> acildi -> bitti) izler."""
    bitti_event = bitis_olayi if bitis_olayi is not None else threading.Event()
    sonuc: dict = {
        "durum": "araniyor" if giden_arama else "dinleniyor",
        "call_sid": "",
        "numara": hedef_numara,
        "isim": hedef_isim,
        "sure_sn": None,
        "maliyet_usd": None,
        "olaylar": [],
        "iptal_edildi": False,
    }

    def _dinle(tur: str, veri: dict) -> None:
        veri = veri or {}
        sonuc["olaylar"].append(tur)
        if veri.get("call_sid"):
            sonuc["call_sid"] = str(veri["call_sid"])
        if veri.get("numara"):
            sonuc["numara"] = str(veri["numara"])
        if veri.get("isim"):
            sonuc["isim"] = str(veri["isim"])

        if tur == "caliyor":
            sonuc["durum"] = "caliyor"
        elif tur == "acildi":
            sonuc["durum"] = "acildi"
        elif tur == "bitti":
            sonuc["durum"] = str(veri.get("durum") or "bitti")
            if veri.get("sure_sn") is not None:
                sonuc["sure_sn"] = veri.get("sure_sn")
            if veri.get("maliyet_usd") is not None:
                sonuc["maliyet_usd"] = veri.get("maliyet_usd")
            if giden_arama:
                bitti_event.set()
        elif tur == "stream_bitti" and not giden_arama:
            sonuc["durum"] = "dinleniyor"

    bot_app_mod.olay_dinleyici_ayarla(_dinle)
    baslangic = time.monotonic()
    try:
        while not bitti_event.is_set():
            if bekleme_sn is not None and (time.monotonic() - baslangic) >= float(bekleme_sn):
                break
            bitti_event.wait(0.2)
    except KeyboardInterrupt:
        sonuc["iptal_edildi"] = True
        konsol_ui.olay("Panel", "Canli izlemeden menuye donuluyor (sunucu calismaya devam eder).")
    finally:
        bot_app_mod.olay_dinleyici_ayarla(None)

    return sonuc


def sunucu_baslat(
    bot_app_mod,
    port: int = 6931,
    bekleme_sn: float = 10.0,
):
    """Uvicorn sunucusunu ayni surecte arka plan daemon thread icinde baslatir."""
    import uvicorn

    bot_app_mod.PANEL_MODU = True
    config = uvicorn.Config(
        bot_app_mod.app,
        host="0.0.0.0",
        port=int(port),
        log_level="warning",
        access_log=False,
        use_colors=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None

    thread = threading.Thread(target=server.run, name="yanki-uvicorn", daemon=True)
    thread.start()

    bitis = time.monotonic() + float(bekleme_sn)
    while time.monotonic() < bitis:
        if getattr(server, "started", False):
            return server, thread
        if not thread.is_alive():
            break
        time.sleep(0.05)

    server.should_exit = True
    raise RuntimeError(f"Uvicorn sunucusu {port} portunda baslatilamadi.")


def _ekran_temizle() -> None:
    isatty_fn = getattr(sys.stdout, "isatty", None)
    if callable(isatty_fn):
        try:
            if not isatty_fn():
                return
        except Exception:
            return
    else:
        return
    if os.name == "nt":
        os.system("cls")
    else:
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()


def _girdi_al(soru: str) -> str:
    try:
        return input(soru).strip()
    except EOFError:
        return ""


def _devam_bekle() -> None:
    try:
        input("\n  Menuye donmek icin Enter'a basin...")
    except (EOFError, KeyboardInterrupt):
        pass


def _evet_mi(cevap: str) -> bool:
    return (cevap or "").strip().lower() in ("e", "evet", "y", "yes")


def _menu_arama_baslat(bot_app_mod, port: int) -> None:
    print("\n--- Arama Baslat ---", flush=True)
    rehber = bot_app_mod.rehber_listele()
    if rehber:
        for i, kisi in enumerate(rehber, start=1):
            ad = kisi.get("isim") or "Isimsiz"
            no = kisi.get("numara") or ""
            not_say = len(kisi.get("notlar") or [])
            print(f"  [{i}] {ad} ({no}) [{not_say} not]", flush=True)
    else:
        print("  (Rehberde kayitli kisi yok)", flush=True)
    print("  [0] Yeni numara yaz", flush=True)

    secim = _girdi_al("\n  Secim (bos = iptal): ")
    if not secim:
        return

    hedef_no = ""
    hedef_isim = ""
    if secim == "0":
        ham_no = _girdi_al("  Telefon numarasi (or. 0537... veya +90537...): ")
        hedef_no = numara_duzenle(ham_no)
        if not hedef_no:
            konsol_ui.hata("Gecersiz veya bos numara.")
            _devam_bekle()
            return
    elif secim.isdigit() and 1 <= int(secim) <= len(rehber):
        secilen = rehber[int(secim) - 1]
        hedef_no = numara_duzenle(str(secilen.get("numara") or ""))
        hedef_isim = str(secilen.get("isim") or "")
    else:
        # Dogrudan numara yazdiysa kolaylik sagla
        deneme = numara_duzenle(secim)
        if len(re.sub(r"\D", "", deneme)) >= 7:
            hedef_no = deneme
        else:
            konsol_ui.hata("Gecersiz secim.")
            _devam_bekle()
            return

    from guvenlik import numara_listede_mi

    politika = bot_app_mod.dis_arama_koruma.politika_getir()
    izinli = politika.get("izinli_numaralar") or []
    ret = politika.get("ret_listesi") or []

    if numara_listede_mi(hedef_no, ret):
        konsol_ui.hata(f"{hedef_no} merkezi ret (DNC) listesinde! Arama engellendi.")
        onay = _girdi_al("  Ret listesinden cikarip devam edeyim mi? (e/h): ")
        if not _evet_mi(onay):
            return
        bot_app_mod.dis_arama_koruma.ret_cikar(hedef_no)
        konsol_ui.olay("Guvenlik", f"{hedef_no} ret listesinden cikarildi.")
        politika = bot_app_mod.dis_arama_koruma.politika_getir()
        izinli = politika.get("izinli_numaralar") or []

    if not numara_listede_mi(hedef_no, izinli):
        onay = _girdi_al(
            "  Bu numara izinli listede degil. Izinli listeye ekleyip arayayim mi? (e/h): "
        )
        if not _evet_mi(onay):
            return
        bot_app_mod.dis_arama_koruma.izinli_ekle(hedef_no)
        konsol_ui.olay("Guvenlik", f"{hedef_no} izinli listeye eklendi.")

    ozel_mesaj = _girdi_al("  Ozel acilis mesaji (bos = varsayilan): ")
    sifre = os.environ.get("ARA_SIFRE", "").strip()

    print("", flush=True)
    konsol_ui.olay("Durum", f"Telefon araniyor... ({hedef_isim or hedef_no})")

    ok, kod, yanit = dis_arama_tetikle(
        port=port,
        sifre=sifre,
        numara=hedef_no,
        mesaj=ozel_mesaj,
    )
    if not ok:
        konsol_ui.hata(f"Arama baslatilamadi (HTTP {kod}): {yanit}")
        _devam_bekle()
        return

    print(f"  Canli Arama Ekrani (menuye donmek icin Ctrl+C) | {yanit}", flush=True)
    canli_arama_izle(
        bot_app_mod,
        hedef_numara=hedef_no,
        hedef_isim=hedef_isim,
        giden_arama=True,
    )
    _devam_bekle()


def _menu_gelen_arama_izle(bot_app_mod) -> None:
    print("\n--- Gelen Arama Canli Izleme ---", flush=True)
    print("  Gelen aramalar bekleniyor... Menuye donmek icin Ctrl+C basin.\n", flush=True)
    canli_arama_izle(bot_app_mod, giden_arama=False)


def _menu_ayarlari_degistir(bot_app_mod) -> None:
    while True:
        a = bot_app_mod.ayarlari_getir()
        print("\n--- Ayarlari Degistir (Canli, yeniden baslatma gerekmez) ---", flush=True)
        print(f"  [1] Ses                  : {a['LIVE_VOICE']}", flush=True)
        print(f"  [2] Bekleme muzigi       : {_acik_kapali(a['BEKLEME_MUZIK'])}", flush=True)
        print(f"  [3] Gonderim modu        : {a['GONDERIM_MODU']}", flush=True)
        print(f"  [4] Sessizlik suresi     : {a['SESSIZLIK_MS']} ms", flush=True)
        print(f"  [5] Ses filtresi         : {_acik_kapali(a['SES_FILTRE'])}", flush=True)
        print(f"  [6] Token tasarruf modu  : {_acik_kapali(a['TOKEN_TASARRUF_MODU'])}", flush=True)
        print(f"  [7] Ses algilama esigi   : {a['KONUSMA_ESIK_RMS']} RMS", flush=True)
        print(f"  [8] Live model           : {a['LIVE_MODEL']}", flush=True)
        print(f"  [9] Varsayilan numara    : {a['VARSAYILAN_NUMARA'] or '(bos)'}", flush=True)
        print(
            f"  [10] Soz kesme modu      : {a.get('SOZ_KESME_MODU', 'akilli')}",
            flush=True,
        )
        print(
            f"  [11] Soz kesme suresi    : {a.get('SOZ_KESME_SURE_MS', 1400)} ms (~3 kelime = 1400ms)",
            flush=True,
        )
        print(
            f"  [12] Caldir-ara geri ara : {_acik_kapali(a.get('CALDIR_ARA_AKTIF', True))} "
            f"({float(a.get('GERI_ARAMA_GECIKME_SN', 3.0) or 3.0):g} sn)",
            flush=True,
        )
        print(
            f"  [13] Lokal anlam hakemi  : {_acik_kapali(a.get('LIVE_ANLAM_HAKEMI', True))}",
            flush=True,
        )
        print("  [0] Ana menuye don", flush=True)

        secim = _girdi_al("\n  Secim: ")
        if secim in ("", "0"):
            return

        if secim == "1":
            print("  Sesler:", ", ".join(f"{i+1}={s}" for i, s in enumerate(SES_SECENEKLERI)), flush=True)
            s = _girdi_al("  Ses no veya ad: ")
            if s.isdigit() and 1 <= int(s) <= len(SES_SECENEKLERI):
                yeni = SES_SECENEKLERI[int(s) - 1]
            else:
                yeni = s
            if yeni:
                bot_app_mod.ayarlari_guncelle(LIVE_VOICE=yeni)
                konsol_ui.olay("Ayar", f"Ses -> {yeni}")
        elif secim == "2":
            yeni = not a["BEKLEME_MUZIK"]
            bot_app_mod.ayarlari_guncelle(BEKLEME_MUZIK=yeni)
            konsol_ui.olay("Ayar", f"Bekleme muzigi -> {_acik_kapali(yeni)}")
        elif secim == "3":
            yeni = "toplu" if a["GONDERIM_MODU"] == "akisli" else "akisli"
            bot_app_mod.ayarlari_guncelle(GONDERIM_MODU=yeni)
            konsol_ui.olay("Ayar", f"Gonderim modu -> {yeni}")
        elif secim == "4":
            deger = _girdi_al("  Yeni sessizlik suresi (ms, or. 600): ")
            if deger.isdigit():
                guncel = bot_app_mod.ayarlari_guncelle(SESSIZLIK_MS=int(deger))
                konsol_ui.olay("Ayar", f"Sessizlik suresi -> {guncel['SESSIZLIK_MS']} ms")
        elif secim == "5":
            yeni = not a["SES_FILTRE"]
            bot_app_mod.ayarlari_guncelle(SES_FILTRE=yeni)
            konsol_ui.olay("Ayar", f"Ses filtresi -> {_acik_kapali(yeni)}")
        elif secim == "6":
            yeni = not a["TOKEN_TASARRUF_MODU"]
            bot_app_mod.ayarlari_guncelle(TOKEN_TASARRUF_MODU=yeni)
            konsol_ui.olay("Ayar", f"Token tasarruf modu -> {_acik_kapali(yeni)}")
        elif secim == "7":
            deger = _girdi_al("  Yeni RMS esigi (or. 450): ")
            if deger.isdigit():
                guncel = bot_app_mod.ayarlari_guncelle(KONUSMA_ESIK_RMS=int(deger))
                konsol_ui.olay("Ayar", f"Ses algilama esigi -> {guncel['KONUSMA_ESIK_RMS']} RMS")
        elif secim == "8":
            modeller = list(getattr(bot_app_mod, "_VARSAYILAN_LIVE_MODELLER", a["LIVE_MODEL_LISTESI"]))
            print("  [0] Varsayilan sira", flush=True)
            for i, m in enumerate(modeller, start=1):
                print(f"  [{i}] {m}", flush=True)
            m_sec = _girdi_al("  Model no veya ad: ")
            if m_sec == "0":
                guncel = bot_app_mod.ayarlari_guncelle(LIVE_MODEL="")
                konsol_ui.olay("Ayar", f"Model -> varsayilan ({guncel['LIVE_MODEL']})")
            elif m_sec.isdigit() and 1 <= int(m_sec) <= len(modeller):
                secilen_m = modeller[int(m_sec) - 1]
                bot_app_mod.ayarlari_guncelle(LIVE_MODEL=secilen_m)
                konsol_ui.olay("Ayar", f"Model -> {secilen_m}")
            elif m_sec:
                bot_app_mod.ayarlari_guncelle(LIVE_MODEL=m_sec)
                konsol_ui.olay("Ayar", f"Model -> {m_sec}")
        elif secim == "9":
            ham = _girdi_al("  Yeni varsayilan numara: ")
            no = numara_duzenle(ham)
            if no:
                bot_app_mod.ayarlari_guncelle(VARSAYILAN_NUMARA=no)
                konsol_ui.olay("Ayar", f"Varsayilan numara -> {no}")
        elif secim == "10":
            print(
                "  Modlar: " + ", ".join(f"{i+1}={m}" for i, m in enumerate(SOZ_KESME_MODLARI)),
                flush=True,
            )
            m_girdi = _girdi_al("  Soz kesme modu no veya ad: ")
            if m_girdi.isdigit() and 1 <= int(m_girdi) <= len(SOZ_KESME_MODLARI):
                yeni_mod = SOZ_KESME_MODLARI[int(m_girdi) - 1]
            else:
                yeni_mod = m_girdi.strip().lower()
            if yeni_mod in SOZ_KESME_MODLARI:
                guncel = bot_app_mod.ayarlari_guncelle(SOZ_KESME_MODU=yeni_mod)
                konsol_ui.olay("Ayar", f"Soz kesme modu -> {guncel.get('SOZ_KESME_MODU', yeni_mod)}")
            elif m_girdi:
                konsol_ui.hata(f"Gecersiz mod. Secenekler: {', '.join(SOZ_KESME_MODLARI)}")
        elif secim == "11":
            deger = _girdi_al("  Yeni soz kesme suresi (ms, ~3 kelime = 1400): ")
            if deger.isdigit():
                guncel = bot_app_mod.ayarlari_guncelle(SOZ_KESME_SURE_MS=int(deger))
                konsol_ui.olay(
                    "Ayar",
                    f"Soz kesme suresi -> {guncel.get('SOZ_KESME_SURE_MS', int(deger))} ms",
                )
        elif secim == "12":
            yeni = not bool(a.get("CALDIR_ARA_AKTIF", True))
            bot_app_mod.ayarlari_guncelle(CALDIR_ARA_AKTIF=yeni)
            konsol_ui.olay("Ayar", f"Caldir-ara geri arama -> {_acik_kapali(yeni)}")
        elif secim == "13":
            yeni = not bool(a.get("LIVE_ANLAM_HAKEMI", True))
            bot_app_mod.ayarlari_guncelle(LIVE_ANLAM_HAKEMI=yeni)
            konsol_ui.olay("Ayar", f"Lokal anlam hakemi -> {_acik_kapali(yeni)}")


def _menu_rehber_ve_listeler(bot_app_mod) -> None:
    while True:
        rehber = bot_app_mod.rehber_listele()
        politika = bot_app_mod.dis_arama_koruma.politika_getir()
        izinli = politika.get("izinli_numaralar") or []
        ret = politika.get("ret_listesi") or []

        print("\n--- Rehber & Izinli / Ret Listesi ---", flush=True)
        print("  Rehber:", flush=True)
        if rehber:
            for k in rehber:
                ton_ek = f" | ton={k['ton']}" if k.get("ton") else ""
                print(
                    f"    - {k.get('isim') or 'Isimsiz'} ({k.get('numara')}) "
                    f"[{len(k.get('notlar') or [])} not]{ton_ek}",
                    flush=True,
                )
        else:
            print("    (bos)", flush=True)

        print(f"  Izinli numaralar : {', '.join(izinli) if izinli else '(bos)'}", flush=True)
        print(f"  Ret (DNC) listesi: {', '.join(ret) if ret else '(bos)'}", flush=True)
        print("", flush=True)
        print("  [1] Rehbere kisi ekle / guncelle", flush=True)
        print("  [2] Izinli listeye numara ekle", flush=True)
        print("  [3] Izinli listeden numara cikar", flush=True)
        print("  [4] Ret (DNC) listesine numara ekle", flush=True)
        print("  [5] Ret (DNC) listesinden numara cikar", flush=True)
        print("  [0] Ana menuye don", flush=True)

        secim = _girdi_al("\n  Secim: ")
        if secim in ("", "0"):
            return

        if secim == "1":
            no = numara_duzenle(_girdi_al("  Numara: "))
            isim = _girdi_al("  Isim: ")
            ton = _girdi_al("  Konusma tonu (bos = varsayilan): ")
            if no and isim:
                kayit = bot_app_mod.rehber_kisi_kaydet(no, isim, ton)
                konsol_ui.olay("Rehber", f"Kaydedildi: {kayit.get('isim')} ({kayit.get('numara')})")
            else:
                konsol_ui.hata("Numara ve isim bos olamaz.")
        elif secim == "2":
            no = numara_duzenle(_girdi_al("  Izinli listeye eklenecek numara: "))
            if no and bot_app_mod.dis_arama_koruma.izinli_ekle(no):
                konsol_ui.olay("Guvenlik", f"Izinli listeye eklendi: {no}")
            else:
                konsol_ui.olay("Guvenlik", "Eklenemedi (gecersiz veya zaten listede).")
        elif secim == "3":
            no = numara_duzenle(_girdi_al("  Izinli listeden cikarilacak numara: "))
            if no and bot_app_mod.dis_arama_koruma.izinli_cikar(no):
                konsol_ui.olay("Guvenlik", f"Izinli listeden cikarildi: {no}")
            else:
                konsol_ui.olay("Guvenlik", "Numara izinli listede bulunamadi.")
        elif secim == "4":
            no = numara_duzenle(_girdi_al("  Ret (DNC) listesine eklenecek numara: "))
            if no and bot_app_mod.dis_arama_koruma.ret_ekle(no):
                konsol_ui.olay("Guvenlik", f"Ret listesine eklendi: {no}")
            else:
                konsol_ui.olay("Guvenlik", "Gecersiz numara.")
        elif secim == "5":
            no = numara_duzenle(_girdi_al("  Ret (DNC) listesinden cikarilacak numara: "))
            if no and bot_app_mod.dis_arama_koruma.ret_cikar(no):
                konsol_ui.olay("Guvenlik", f"Ret listesinden cikarildi: {no}")
            else:
                konsol_ui.olay("Guvenlik", "Numara ret listesinde bulunamadi.")


def _menu_kota_ozeti(bot_app_mod) -> None:
    ozet = bot_app_mod.dis_arama_koruma.durum_ozeti()
    print("\n--- Gunluk Kota & Maliyet Ozeti ---", flush=True)
    print(f"  Tarih                 : {ozet.get('tarih')}", flush=True)
    print(
        f"  Gunluk arama          : {ozet.get('gunluk_arama_sayisi')} / {ozet.get('gunluk_arama_limiti')}",
        flush=True,
    )
    print(
        f"  Gunluk maliyet        : ${float(ozet.get('gunluk_maliyet_usd', 0.0)):.4f} / "
        f"${float(ozet.get('gunluk_maliyet_tavani_usd', 0.0)):.2f}",
        flush=True,
    )
    print(f"  Tekrar arama bekleme  : {ozet.get('tekrar_arama_bekleme_sn')} sn", flush=True)
    print(
        f"  Hiz limitleri         : IP/dk={ozet.get('ip_dakika_limit')} | Genel/saat={ozet.get('genel_saat_limit')}",
        flush=True,
    )
    print(f"  Kayitli arama sayisi  : {ozet.get('kayitli_arama_sayisi')}", flush=True)
    izinli = ozet.get("izinli_numaralar") or []
    ret = ozet.get("ret_listesi") or []
    print(f"  Izinli numaralar      : {', '.join(izinli) if izinli else '(bos)'}", flush=True)
    print(f"  Ret (DNC) listesi     : {', '.join(ret) if ret else '(bos)'}", flush=True)
    _devam_bekle()


def main() -> None:
    import app as bot_app

    port = int(os.environ.get("PORT", "6931") or "6931")
    print(f"Yanki Live sunucusu {port} portunda baslatiliyor...", flush=True)
    server, thread = sunucu_baslat(bot_app, port=port)

    try:
        while True:
            _ekran_temizle()
            ayarlar = bot_app.ayarlari_getir()
            ozet = bot_app.dis_arama_koruma.durum_ozeti()
            print(ozet_baslik_metni(ayarlar, ozet, port=port), flush=True)
            print("  [1] Arama Baslat", flush=True)
            print("  [2] Gelen Arama Canli Izleme", flush=True)
            print("  [3] Ayarlari Degistir (Canli)", flush=True)
            print("  [4] Rehber & Izinli / Ret Listesi", flush=True)
            print("  [5] Gunluk Kota & Maliyet Ozeti", flush=True)
            print("  [0] Cikis", flush=True)

            try:
                secim = _girdi_al("\n  Seciminiz: ")
            except KeyboardInterrupt:
                print("\n  Cikmak icin [0] secin.", flush=True)
                time.sleep(0.5)
                continue

            if secim == "1":
                _menu_arama_baslat(bot_app, port)
            elif secim == "2":
                _menu_gelen_arama_izle(bot_app)
            elif secim == "3":
                _menu_ayarlari_degistir(bot_app)
            elif secim == "4":
                _menu_rehber_ve_listeler(bot_app)
            elif secim == "5":
                _menu_kota_ozeti(bot_app)
            elif secim == "0":
                break
    finally:
        print("\nSunucu kapatiliyor...", flush=True)
        server.should_exit = True
        thread.join(timeout=5.0)
        print("Yanki Live kapatildi.", flush=True)


if __name__ == "__main__":
    main()
