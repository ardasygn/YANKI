"""bot-arama ve bot-aranma icin Anlamsal Soz Kesme Hakemi (Katman 0 + gercek ONNX INT8 + Mod A/B/C) test paketi."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

from twilio.request_validator import RequestValidator

BOT_ARAMA_DIR = os.path.dirname(os.path.abspath(__file__))
AITEL_ROOT = os.path.dirname(BOT_ARAMA_DIR)
BOT_ARANMA_DIR = os.path.join(AITEL_ROOT, "bot-aranma")
BOT_LIVE_DIR = os.path.join(AITEL_ROOT, "bot-live")

if BOT_ARAMA_DIR not in sys.path:
    sys.path.insert(0, BOT_ARAMA_DIR)

os.environ.setdefault("GEMINI_API_KEY", "test-dummy-gemini-key-for-hakem-tests")
os.environ["HAKEM_OTO_BASLAT"] = "false"

import anlam_hakemi as hakem_mod  # noqa: E402
from anlam_hakemi import (  # noqa: E402
    AnlamHakemi,
    HakemKarari,
    kalan_cumleleri_tahmin_et,
    tr_kucult,
)


def _varsayilan_test_cache_dir() -> str:
    env_dir = (os.environ.get("HAKEM_CACHE_DIR") or "").strip()
    if env_dir:
        return env_dir
    return tempfile.mkdtemp(prefix="hakem_cache_")


def _bot_modulu_yukle(klasor_adi: str, cache_dir: str):
    bot_yolu = os.path.join(AITEL_ROOT, klasor_adi)
    app_yolu = os.path.join(bot_yolu, "app.py")
    mod_adi = f"_test_hakem_{klasor_adi.replace('-', '_')}_app"

    eski_path = list(sys.path)
    sys.path.insert(0, bot_yolu)
    try:
        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "test-dummy-gemini-key-for-hakem-tests",
                "HAKEM_OTO_BASLAT": "false",
                "HAKEM_CACHE_DIR": cache_dir,
            },
        ):
            spec = importlib.util.spec_from_file_location(mod_adi, app_yolu)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    finally:
        sys.path[:] = eski_path


class TestAnlamHakemiBirimVeOnnx(unittest.TestCase):
    """Katman 0 kurallari, kalan cumle tahmini, yedek fallback ve gercek minilm ONNX INT8 testleri."""

    _onnx_hakem: AnlamHakemi | None = None
    _onnx_cache_dir: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls._onnx_cache_dir = _varsayilan_test_cache_dir()
        cls._onnx_hakem = AnlamHakemi(
            aktif=True,
            model_profil="minilm",
            cpu_threads=2,
            cache_dir=cls._onnx_cache_dir,
            oto_indir=True,
        )
        cls._onnx_hazir = cls._onnx_hakem.hazirla(senkron=True)

    def test_uc_klasorde_byte_birebir_anlam_hakemi_kopyasi(self) -> None:
        y1 = os.path.join(BOT_ARAMA_DIR, "anlam_hakemi.py")
        y2 = os.path.join(BOT_ARANMA_DIR, "anlam_hakemi.py")
        y3 = os.path.join(BOT_LIVE_DIR, "anlam_hakemi.py")
        for y in (y1, y2, y3):
            self.assertTrue(os.path.isfile(y), f"Dosya eksik: {y}")
        with open(y1, "rb") as f1, open(y2, "rb") as f2, open(y3, "rb") as f3:
            b1, b2, b3 = f1.read(), f2.read(), f3.read()
        self.assertEqual(b1, b2, "bot-arama ve bot-aranma anlam_hakemi.py byte-birebir ayni olmali")
        self.assertEqual(b1, b3, "bot-arama ve bot-live anlam_hakemi.py byte-birebir ayni olmali")

    def test_tr_kucult_ve_kalan_cumleleri_tahmin_et(self) -> None:
        self.assertEqual(tr_kucult("İSTANBUL IŞIK"), "istanbul ışık")

        metin = (
            "İstanbul'da şu an hava 18 derece ve parçalı bulutlu. "
            "Yarın öğleden sonra hafif yağmur bekleniyor. "
            "Rüzgar saatte 15 kilometre hızla esecek."
        )
        self.assertEqual(kalan_cumleleri_tahmin_et(metin, 0.05), metin)
        orta = kalan_cumleleri_tahmin_et(metin, 4.0)
        self.assertIn("Yarın öğleden sonra", orta)
        self.assertNotIn("İstanbul'da şu an", orta)
        self.assertEqual(kalan_cumleleri_tahmin_et(metin, 25.0), "")
        self.assertEqual(kalan_cumleleri_tahmin_et("", 1.0), "")

    def test_katman0_deterministik_turkce_kurallar(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hakem_k0_") as td:
            h = AnlamHakemi(aktif=True, cache_dir=td, oto_indir=False)

            # Bos / gurultu -> YOKSAY
            for bos in ("", "   ", "<noise>", "[noise]"):
                k = h.degerlendir("Hava nasıl?", "Hava 18 derece.", bos)
                self.assertEqual(k.karar, "YOKSAY")
                self.assertEqual(k.katman, "katman0")

            # Saf kisa onaylar -> YOKSAY
            for onay in ("Evet", "Hıhı", "Tamam", "Devam et", "Anladım süper", "Sorun değil", "Önemli değil", "Fark etmez"):
                k = h.degerlendir("Hava nasıl?", "Hava 18 derece.", onay)
                self.assertEqual(k.karar, "YOKSAY", f"'{onay}' YOKSAY olmali")
                self.assertEqual(k.katman, "katman0")
                self.assertLess(k.sure_ms, 5.0)

            # Acik duzeltme / iptal -> KRITIK_GUNCELLE
            for kritik in ("Hayır Ankara değil İzmir", "Vazgeçtim iptal et", "Dur dur bekle", "Onu demedim", "Sil onu"):
                k = h.degerlendir("Ankara hava nasıl?", "Ankara 12 derece.", kritik)
                self.assertEqual(k.karar, "KRITIK_GUNCELLE", f"'{kritik}' KRITIK_GUNCELLE olmali")
                self.assertEqual(k.katman, "katman0")

            # Acik ekleme -> EKLE
            for ekle in ("Bir de yarınki havaya bak", "Ayrıca dolar kaç oldu?", "Peki ya İzmir?"):
                k = h.degerlendir("İstanbul hava nasıl?", "İstanbul 18 derece.", ekle)
                self.assertEqual(k.karar, "EKLE", f"'{ekle}' EKLE olmali")
                self.assertEqual(k.katman, "katman0")

            # Istisna: "değil mi?" Katman 0'da KRITIK_GUNCELLE olarak yakalanmaz -> yedek (model yokken EKLE)
            k_istisna = h.degerlendir("Hava nasıl?", "Hava 18 derece.", "Bugün hava güzel değil mi?")
            self.assertNotEqual(k_istisna.katman, "katman0")
            self.assertEqual(k_istisna.karar, "EKLE")

    def test_model_hazir_degilken_guvenli_yedek_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hakem_yedek_") as td:
            h = AnlamHakemi(aktif=True, cache_dir=td, oto_indir=False)
            self.assertFalse(h.hazir_mi)
            self.assertFalse(h.hazirla(senkron=True))
            k = h.degerlendir("İstanbul hava", "18 derece", "Yarın yağmur yağar mı?", katman0_atla=True)
            self.assertIsInstance(k, HakemKarari)
            self.assertEqual(k.katman, "yedek")
            self.assertEqual(k.karar, "EKLE")

    def test_gercek_minilm_onnx_int8_katman1_dogruluk_ve_hiz(self) -> None:
        self.assertTrue(self._onnx_hazir, f"Gercek minilm ONNX yuklenemedi: {self._onnx_hakem.durum_ozeti()}")
        self.assertTrue(self._onnx_hakem.hazir_mi)
        self.assertEqual(self._onnx_hakem.cpu_threads, 2)

        ornekler = [
            # Katman 0'i gecen (dolayli/anlamsal) gercek Turkce ornekler -> Katman 1 ONNX INT8
            ("İstanbul hava nasıl?", "İstanbul 18 derece parçalı bulutlu.", "Çok güzel, harika.", "YOKSAY"),
            ("Maç kaç kaç bitti?", "Maç 2-1 bitti.", "Anladım, teşekkürler.", "YOKSAY"),
            ("İstanbul hava nasıl?", "İstanbul 18 derece parçalı bulutlu.", "Yarın yağmur yağacak mı?", "EKLE"),
            ("İstanbul hava nasıl?", "İstanbul 18 derece parçalı bulutlu.", "Bugün hava güzel değil mi?", "EKLE"),
            ("Dolar kaç TL?", "Dolar 35 TL civarında.", "Euro ne kadar oldu?", "EKLE"),
            ("Ankara'ya bilet bak.", "Ankara seferleri listeleniyor.", "İstemiyorum, İzmir olsun.", "KRITIK_GUNCELLE"),
            ("Yarın 15:00 randevu ekle.", "Randevu kaydediliyor.", "Onu 17:00 yapalım, 15:00 uymuyor.", "KRITIK_GUNCELLE"),
        ]

        sureler = []
        for onceki, yanit, yeni, beklenen in ornekler:
            karar = self._onnx_hakem.degerlendir(onceki, yanit, yeni, katman0_atla=True)
            self.assertEqual(karar.katman, "katman1_onnx")
            self.assertEqual(
                karar.karar,
                beklenen,
                f"ONNX yanlis karar ({yeni!r}): beklenen={beklenen}, gelen={karar.karar}, skorlar={karar.skorlar}",
            )
            sureler.append(karar.sure_ms)

        # Birlesik (Katman 0 + Katman 1) akista acik duzeltme + dolayli duzeltme birlikte %100
        k_acik = self._onnx_hakem.degerlendir(
            "Yarın 15:00 randevu ekle.", "Randevu kaydediliyor.", "Yanlış saat, 17:00 olarak değiştir."
        )
        self.assertEqual(k_acik.karar, "KRITIK_GUNCELLE")
        self.assertEqual(k_acik.katman, "katman0")

        k_dolayli = self._onnx_hakem.degerlendir(
            "Yarın 15:00 randevu ekle.", "Randevu kaydediliyor.", "Onu 17:00 yapalım, 15:00 uymuyor."
        )
        self.assertEqual(k_dolayli.karar, "KRITIK_GUNCELLE")
        self.assertEqual(k_dolayli.katman, "katman1_onnx")

        ort_ms = sum(sureler) / len(sureler)
        self.assertLess(ort_ms, 250.0, f"ONNX ortalama gecikme cok yuksek: {ort_ms:.1f} ms")


class TestBotAramaVeAranmaModABCEntegrasyonu(unittest.TestCase):
    """bot-arama ve bot-aranma uzerinde Mod A, Mod B, Mod C, iptal_olayi gecmis korumasi ve /durum temizligi."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="hakem_bot_test_")
        self.addCleanup(self.tmpdir.cleanup)
        self.rehber_yolu = os.path.join(self.tmpdir.name, "rehber.json")
        with open(self.rehber_yolu, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "Ornek Kullanici-+905001112233": {
                        "isim": "Ornek Kullanici",
                        "numara": "+905001112233",
                        "ton": "Samimi",
                        "notlar": [],
                    }
                },
                f,
                ensure_ascii=False,
            )
        self.cache_dir = _varsayilan_test_cache_dir()

    def _botlari_gez(self):
        for klasor in ("bot-arama", "bot-aranma"):
            mod = _bot_modulu_yukle(klasor, self.cache_dir)
            with mod.GECMIS_LOCK:
                mod.gecmis.clear()
            mod.acilis_mesajlari.clear()
            with mod.BEKLEYEN_LOCK:
                mod.BEKLEYEN_CEVAPLAR.clear()
            with mod.ARAMA_DURUM_LOCK:
                mod.arama_durumlari.clear()
            yield klasor, mod

    def test_mod_a_bekleyen_cevap_yoksay_ekle_kritik(self) -> None:
        for klasor, mod in self._botlari_gez():
            tc = mod.app.test_client()
            cagrilar: list[dict] = []
            kapi1 = threading.Event()
            kapi2 = threading.Event()

            def _sahte_gemini(call_sid, arayan_no, kullanici_sozu, sistem_notu="", iptal_olayi=None):
                idx = len(cagrilar)
                cagrilar.append(
                    {
                        "soz": kullanici_sozu,
                        "sistem_notu": sistem_notu,
                        "iptal_olayi": iptal_olayi,
                    }
                )
                if idx == 0:
                    kapi1.wait(timeout=2.0)
                    if iptal_olayi is not None and iptal_olayi.is_set():
                        return "", "iptal"
                    return "İlk cevap hazır.", "sahte-m1"
                if idx == 1:
                    kapi2.wait(timeout=2.0)
                    if iptal_olayi is not None and iptal_olayi.is_set():
                        return "", "iptal"
                    return "Birleşik ek cevap hazır.", "sahte-m2"
                return "Düzeltilmiş yeni cevap hazır.", "sahte-m3"

            with patch.object(mod, "REHBER_YOLU", self.rehber_yolu), patch.object(
                mod, "gemini_cevap_uret", side_effect=_sahte_gemini
            ), patch.object(mod, "BEKLEME_MUZIK", True):
                # 1) Ilk soru -> bekleyen job baslar ve <Gather action="/cevap?job_id=..."><Play>/bekleme.mp3</Play></Gather> doner
                r1 = tc.post(
                    "/cevap",
                    data={"CallSid": "CA_MA", "From": "+905001112233", "SpeechResult": "İstanbul hava nasıl?"},
                )
                self.assertEqual(r1.status_code, 200)
                xml1 = ElementTree.fromstring(r1.get_data(as_text=True))
                gather1 = xml1.find("Gather")
                self.assertIsNotNone(gather1, f"{klasor} bekleme TwiML'i <Gather> icermeli")
                self.assertEqual(gather1.find("Play").text, "/bekleme.mp3")
                job1 = parse_qs(urlparse(gather1.attrib["action"]).query)["job_id"][0]

                # 2) Mod A - YOKSAY ("Tamam") -> eski job iptal EDILMEZ, beklemeye devam eder
                r_yoksay = tc.post(
                    f"/cevap?job_id={job1}",
                    data={"CallSid": "CA_MA", "From": "+905001112233", "SpeechResult": "Tamam"},
                )
                self.assertEqual(r_yoksay.status_code, 200)
                self.assertEqual(len(cagrilar), 1, f"{klasor} Mod A YOKSAY yeni Gemini cagrisi acmamali")
                self.assertFalse(cagrilar[0]["iptal_olayi"].is_set())
                self.assertIn(f"job_id={job1}", r_yoksay.get_data(as_text=True))

                # 3) Mod A - EKLE ("Bir de yarınki havaya bak") -> job1 iptal edilir, birlesik istek baslar
                r_ekle = tc.post(
                    f"/cevap?job_id={job1}",
                    data={
                        "CallSid": "CA_MA",
                        "From": "+905001112233",
                        "SpeechResult": "Bir de yarınki havaya bak",
                    },
                )
                self.assertEqual(r_ekle.status_code, 200)
                self.assertTrue(cagrilar[0]["iptal_olayi"].is_set(), f"{klasor} EKLE eski isi iptal etmeli")
                kapi1.set()
                son = time.monotonic() + 2.0
                while time.monotonic() < son and len(cagrilar) < 2:
                    time.sleep(0.01)
                self.assertGreaterEqual(len(cagrilar), 2)
                self.assertIn("İstanbul hava nasıl?", cagrilar[1]["soz"])
                self.assertIn("Bir de yarınki havaya bak", cagrilar[1]["soz"])

                xml_ekle = ElementTree.fromstring(r_ekle.get_data(as_text=True))
                job2 = parse_qs(urlparse(xml_ekle.find("Gather").attrib["action"]).query)["job_id"][0]

                # 4) Mod A - KRITIK_GUNCELLE ("Hayır İstanbul değil İzmir") -> job2 iptal edilir, duzeltme baslar
                r_kritik = tc.post(
                    f"/cevap?job_id={job2}",
                    data={
                        "CallSid": "CA_MA",
                        "From": "+905001112233",
                        "SpeechResult": "Hayır İstanbul değil İzmir",
                    },
                )
                self.assertEqual(r_kritik.status_code, 200)
                self.assertTrue(cagrilar[1]["iptal_olayi"].is_set(), f"{klasor} KRITIK eski isi iptal etmeli")
                kapi2.set()
                son = time.monotonic() + 2.0
                while time.monotonic() < son and len(cagrilar) < 3:
                    time.sleep(0.01)
                self.assertEqual(len(cagrilar), 3)
                self.assertEqual(cagrilar[2]["soz"], "Hayır İstanbul değil İzmir")
                self.assertIn("iptal", cagrilar[2]["sistem_notu"].lower())

    def test_mod_b_yari_yolda_kesme_ve_mod_c_normal_tur(self) -> None:
        uzun_yanit = (
            "İstanbul'da şu an hava 18 derece ve parçalı bulutlu. "
            "Yarın öğleden sonra hafif yağmur bekleniyor. "
            "Hafta sonu ise sıcaklıklar tekrar yükselerek 22 dereceyi bulacak."
        )
        for klasor, mod in self._botlari_gez():
            tc = mod.app.test_client()
            cagrilar: list[dict] = []

            def _sahte_gemini(call_sid, arayan_no, kullanici_sozu, sistem_notu="", iptal_olayi=None):
                cagrilar.append({"soz": kullanici_sozu, "sistem_notu": sistem_notu})
                return f"Cevap: {kullanici_sozu}", "sahte-model"

            with patch.object(mod, "REHBER_YOLU", self.rehber_yolu), patch.object(
                mod, "gemini_cevap_uret", side_effect=_sahte_gemini
            ), patch.object(mod, "BEKLEME_MUZIK", False):
                # --- Mod B: Yanki cevabi okurken (3 sn gecmis -> kalan cumleler var) ---
                with mod.ARAMA_DURUM_LOCK:
                    mod.arama_durumlari["CA_MB"] = {
                        "son_istek": "İstanbul hava nasıl?",
                        "son_yanit": uzun_yanit,
                        "yanit_ts": time.time() - 3.5,
                    }

                # Mod B - YOKSAY ("Hıhı devam et") -> 0 Gemini token, kalan cumlelerden devam!
                r_b_yoksay = tc.post(
                    "/cevap",
                    data={"CallSid": "CA_MB", "From": "+905001112233", "SpeechResult": "Hıhı devam et"},
                )
                self.assertEqual(r_b_yoksay.status_code, 200)
                self.assertEqual(len(cagrilar), 0, f"{klasor} Mod B YOKSAY 0 Gemini cagrisi yapmali")
                self.assertIn("Yarın öğleden sonra", r_b_yoksay.get_data(as_text=True))

                # Mod B - EKLE ("Bir de İzmir nasıl?") -> kalan baglami sistem_notu ile gider
                with mod.ARAMA_DURUM_LOCK:
                    mod.arama_durumlari["CA_MB"]["yanit_ts"] = time.time() - 3.5
                    mod.arama_durumlari["CA_MB"]["son_yanit"] = uzun_yanit
                r_b_ekle = tc.post(
                    "/cevap",
                    data={"CallSid": "CA_MB", "From": "+905001112233", "SpeechResult": "Bir de İzmir nasıl?"},
                )
                self.assertEqual(r_b_ekle.status_code, 200)
                self.assertEqual(len(cagrilar), 1)
                self.assertIn("Yarın öğleden sonra", cagrilar[0]["sistem_notu"])

                # Mod B - KRITIK_GUNCELLE ("Hayır boşver Ankara'yı söyle") -> override sistem_notu
                with mod.ARAMA_DURUM_LOCK:
                    mod.arama_durumlari["CA_MB"]["yanit_ts"] = time.time() - 3.5
                    mod.arama_durumlari["CA_MB"]["son_yanit"] = uzun_yanit
                r_b_kritik = tc.post(
                    "/cevap",
                    data={"CallSid": "CA_MB", "From": "+905001112233", "SpeechResult": "Hayır boşver Ankara'yı söyle"},
                )
                self.assertEqual(r_b_kritik.status_code, 200)
                self.assertEqual(len(cagrilar), 2)
                self.assertIn("tamamen bırak", cagrilar[1]["sistem_notu"])

                # --- Mod C: Normal tur (onceki yanit bitmis -> kalan == "") ---
                # "Evet" ve "Hayır" ASLA yutulmadan dogrudan Gemini'ye gitmeli!
                with mod.ARAMA_DURUM_LOCK:
                    mod.arama_durumlari["CA_MB"]["yanit_ts"] = time.time() - 60.0
                r_c_evet = tc.post(
                    "/cevap",
                    data={"CallSid": "CA_MB", "From": "+905001112233", "SpeechResult": "Evet"},
                )
                self.assertEqual(r_c_evet.status_code, 200)
                self.assertEqual(len(cagrilar), 3, f"{klasor} Mod C'de 'Evet' yutulmamali")
                self.assertEqual(cagrilar[2]["soz"], "Evet")

                with mod.ARAMA_DURUM_LOCK:
                    mod.arama_durumlari["CA_MB"]["yanit_ts"] = time.time() - 60.0
                r_c_hayir = tc.post(
                    "/cevap",
                    data={"CallSid": "CA_MB", "From": "+905001112233", "SpeechResult": "Hayır"},
                )
                self.assertEqual(r_c_hayir.status_code, 200)
                self.assertEqual(len(cagrilar), 4, f"{klasor} Mod C'de 'Hayır' yutulmamali")
                self.assertEqual(cagrilar[3]["soz"], "Hayır")

    def test_iptal_olayi_gecmisi_kirletmez_ve_durum_temizligi(self) -> None:
        for klasor, mod in self._botlari_gez():
            iptal_ev = threading.Event()

            def _yavas_gen(model, contents, config):
                iptal_ev.set()  # Yanit donmeden hemen once iptal edildi!
                return SimpleNamespace(text="Eski iptal edilen cevap")

            sahte_client = SimpleNamespace(models=SimpleNamespace(generate_content=_yavas_gen))
            with patch.object(mod, "REHBER_YOLU", self.rehber_yolu), patch.object(
                mod, "client", sahte_client
            ):
                mod.MODEL_COOLDOWN.clear()
                cevap, model = mod.gemini_cevap_uret(
                    "CA_IPTAL", "+905001112233", "Eski soru", iptal_olayi=iptal_ev
                )
                self.assertEqual((cevap, model), ("", "iptal"))
                with mod.GECMIS_LOCK:
                    self.assertEqual(
                        len(mod.gecmis["CA_IPTAL"]),
                        0,
                        f"{klasor} iptal edilen cagri gecmisi kirletmemeli",
                    )

            # /durum temizligi: gecmis, acilis_mesajlari, arama_durumlari ve BEKLEYEN_CEVAPLAR + iptal_olayi
            ev_durum = threading.Event()
            with mod.GECMIS_LOCK:
                mod.gecmis["CA_CLEAN"] = ["dummy"]
            mod.acilis_mesajlari["CA_CLEAN"] = "Selam"
            with mod.ARAMA_DURUM_LOCK:
                mod.arama_durumlari["CA_CLEAN"] = {"son_istek": "a", "son_yanit": "b", "yanit_ts": time.time()}
            with mod.BEKLEYEN_LOCK:
                mod.BEKLEYEN_CEVAPLAR["job_clean"] = {
                    "call_sid": "CA_CLEAN",
                    "etiket": "t",
                    "soylenen": "a",
                    "hazir": False,
                    "cevap": "",
                    "model": "",
                    "baslangic_ts": time.time(),
                    "iptal_olayi": ev_durum,
                }

            tc = mod.app.test_client()
            rd = tc.post("/durum", data={"CallSid": "CA_CLEAN", "CallStatus": "completed"})
            self.assertEqual(rd.status_code, 204)
            self.assertTrue(ev_durum.is_set())
            with mod.GECMIS_LOCK:
                self.assertNotIn("CA_CLEAN", mod.gecmis)
            self.assertNotIn("CA_CLEAN", mod.acilis_mesajlari)
            with mod.ARAMA_DURUM_LOCK:
                self.assertNotIn("CA_CLEAN", mod.arama_durumlari)
            with mod.BEKLEYEN_LOCK:
                self.assertNotIn("job_clean", mod.BEKLEYEN_CEVAPLAR)

    def test_bot_arama_caldir_ara_imza_reject_izin_geri_arama_ve_cooldown(self) -> None:
        mod = _bot_modulu_yukle("bot-arama", self.cache_dir)
        auth_token = "test_bot_arama_auth_token_123456"
        public_url = "https://arama.test.example"
        cagrilar: list[dict] = []

        class _SahteTw:
            def __init__(self, sid, tok):
                self.calls = SimpleNamespace(create=self._create)

            def _create(self, **kwargs):
                cagrilar.append(kwargs)
                return SimpleNamespace(sid=f"CA_ARAMA_CB_{len(cagrilar)}")

        def _imzala(form: dict) -> str:
            return RequestValidator(auth_token).compute_signature(f"{public_url}/caldir-ara", form)

        with mod.CALDIR_ARA_LOCK:
            mod.CALDIR_ARA_SON_TS.clear()
            mod.CALDIR_ARA_BEKLEYEN.clear()

        env_vars = {
            "TWILIO_ACCOUNT_SID": "AC00000000000000000000000000000000",
            "TWILIO_AUTH_TOKEN": auth_token,
            "TWILIO_FROM_NUMBER": "+15005550006",
            "PUBLIC_URL": public_url,
            "VARSAYILAN_NUMARA": "+905001112233",
            "CALDIR_ARA_IZINLI_NUMARALAR": "+905001112233",
        }
        with patch.dict(os.environ, env_vars, clear=False), patch.object(
            mod, "TwilioClient", _SahteTw
        ), patch.object(mod, "TWILIO_IMZA_DOGRULA", True), patch.object(
            mod, "CALDIR_ARA_AKTIF", True
        ), patch.object(mod, "GERI_ARAMA_GECIKME_SN", 0.05), patch.object(
            mod, "CALDIR_ARA_BEKLEME_SN", 45.0
        ):
            tc = mod.app.test_client()
            form_ok = {"From": "+905001112233", "Direction": "inbound", "CallSid": "CA_A1"}

            # 1) Eksik / yanlis imza -> 403
            self.assertEqual(tc.post("/caldir-ara", data=form_ok).status_code, 403)
            self.assertEqual(
                tc.post("/caldir-ara", data=form_ok, headers={"X-Twilio-Signature": "yanlis"}).status_code,
                403,
            )

            # 2) Izinsiz numara -> <Reject reason="busy" /> ve 0 arama
            form_bad = {"From": "+905559998877", "Direction": "inbound", "CallSid": "CA_A2"}
            r_bad = tc.post(
                "/caldir-ara", data=form_bad, headers={"X-Twilio-Signature": _imzala(form_bad)}
            )
            self.assertEqual(r_bad.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_bad.get_data(as_text=True))
            time.sleep(0.1)
            self.assertEqual(len(cagrilar), 0)

            # 3) Izinli numara -> aninda <Reject reason="busy" /> ve 0.05 sn sonra geri arama
            r_ok = tc.post(
                "/caldir-ara", data=form_ok, headers={"X-Twilio-Signature": _imzala(form_ok)}
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_ok.get_data(as_text=True))

            son = time.monotonic() + 1.5
            while time.monotonic() < son and len(cagrilar) < 1:
                time.sleep(0.01)
            self.assertEqual(len(cagrilar), 1)
            self.assertEqual(cagrilar[0]["to"], "+905001112233")
            self.assertEqual(cagrilar[0]["url"], f"{public_url}/voice")

            # 4) Cooldown icinde 2. caldirma -> <Reject reason="busy" />, 0 ek arama
            r_cd = tc.post(
                "/caldir-ara", data=form_ok, headers={"X-Twilio-Signature": _imzala(form_ok)}
            )
            self.assertEqual(r_cd.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_cd.get_data(as_text=True))
            time.sleep(0.12)
            self.assertEqual(len(cagrilar), 1)

    def test_baslat_ps1_hakem_bagimliliklari_ve_ayarlari(self) -> None:
        for klasor in ("bot-arama", "bot-aranma"):
            yol = os.path.join(AITEL_ROOT, klasor, "baslat.ps1")
            with open(yol, "r", encoding="utf-8-sig") as f:
                icerik = f.read()
            self.assertIn("onnxruntime", icerik, f"{klasor}/baslat.ps1 onnxruntime icermeli")
            self.assertIn("tokenizers", icerik, f"{klasor}/baslat.ps1 tokenizers icermeli")
            self.assertIn("numpy", icerik, f"{klasor}/baslat.ps1 numpy icermeli")
            self.assertRegex(icerik, r'\$env:ANLAM_HAKEMI_AKTIF\s*=\s*"true"')
            self.assertRegex(icerik, r'\$env:HAKEM_MODEL\s*=\s*"minilm"')
            self.assertRegex(icerik, r'\$env:HAKEM_CPU_THREADS\s*=\s*"2"')
            if klasor == "bot-arama":
                self.assertRegex(icerik, r'\$env:TWILIO_IMZA_DOGRULA\s*=\s*"true"')
                self.assertRegex(icerik, r'\$env:CALDIR_ARA_AKTIF\s*=\s*"true"')
                self.assertRegex(icerik, r'\$env:GERI_ARAMA_GECIKME_SN\s*=\s*"3"')
                self.assertRegex(icerik, r'\$env:CALDIR_ARA_IZINLI_NUMARALAR\s*=')
                self.assertRegex(icerik, r'\$env:CALDIR_ARA_BEKLEME_SN\s*=\s*"45"')


if __name__ == "__main__":
    unittest.main(verbosity=2)
