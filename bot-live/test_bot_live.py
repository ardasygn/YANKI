"""Kapsamli dogrulama test paketi: guvenlik, tek kullanimlik stream token, dis arama korumasi, mark barge-in ve akisli VAD."""

from __future__ import annotations

import asyncio
import audioop
import base64
import contextlib
import importlib.util
import io
import json
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

from google.genai import types as genai_types
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

# app.py import edilmeden once test ortam degiskenlerini guvenli sekilde hazirla (gercek API/dosya dokunmaz)
_IMPORT_TMPDIR = tempfile.TemporaryDirectory(prefix="bot_live_import_")
os.environ.setdefault("GEMINI_API_KEY", "test-dummy-gemini-key-for-unit-tests")
os.environ.setdefault("TWILIO_ACCOUNT_SID", "AC00000000000000000000000000000000")
os.environ.setdefault("TWILIO_AUTH_TOKEN", "test_twilio_auth_token_1234567890")
os.environ.setdefault("TWILIO_FROM_NUMBER", "+15005550006")
os.environ.setdefault("PUBLIC_URL", "https://test.yanki.example")
os.environ.setdefault("VARSAYILAN_NUMARA", "+905001112233")
os.environ.setdefault("ARA_SIFRE", "TestGucluSifre-2026-XYZ!")
os.environ.setdefault("STREAM_TOKEN_SECRET", "test-stream-token-secret-2026-abcdef123456")
os.environ.setdefault("TWILIO_IMZA_DOGRULA", "true")
os.environ.setdefault("TOKEN_TASARRUF_MODU", "true")
os.environ.setdefault("GONDERIM_MODU", "akisli")
os.environ.setdefault("SESSIZLIK_MS", "600")
os.environ["HAKEM_OTO_BASLAT"] = "false"
os.environ.setdefault("POLITIKA_YOLU", os.path.join(_IMPORT_TMPDIR.name, "politika.json"))
os.environ.setdefault("DIS_ARAMA_DURUM_YOLU", os.path.join(_IMPORT_TMPDIR.name, "dis_arama_durum.json"))

import app as bot_app  # noqa: E402
import guncel_bilgi  # noqa: E402
import konsol_ui  # noqa: E402
import panel as bot_panel  # noqa: E402
from guvenlik import (  # noqa: E402
    DisAramaKoruma,
    StreamTokenYoneticisi,
    twilio_imza_dogrula,
)
from ses_isleyici import (  # noqa: E402
    BeklemeMuzigi,
    MarkTakipci,
    TelefonSesFiltresi,
    YerelKonusmaToplayici,
    gemini_pcm24k_to_twilio_ulaw,
    mime_rate_coz,
    twilio_ulaw_to_gemini_pcm16k,
)


TEST_AUTH_TOKEN = "test_twilio_auth_token_1234567890"
TEST_PUBLIC_URL = "https://test.yanki.example"
TEST_STRONG_PASSWORD = "TestGucluSifre-2026-XYZ!"


def _twilio_imza_uret(url: str, form_params: dict, auth_token: str = TEST_AUTH_TOKEN) -> str:
    return RequestValidator(auth_token).compute_signature(url, form_params)


def _ulaw_sessiz_kare(sample_count: int = 160) -> str:
    """20 ms 8kHz sessiz u-law kare (base64)."""
    pcm = b"\x00\x00" * sample_count
    ulaw = audioop.lin2ulaw(pcm, 2)
    return base64.b64encode(ulaw).decode("ascii")


def _ulaw_konusma_kare(
    sample_count: int = 160,
    freq_hz: float = 500.0,
    amp: int = 14000,
    phase_idx: int = 0,
) -> str:
    """20 ms 8kHz yuksek sesli sinus dalgasi u-law kare (base64)."""
    samples = [
        int(amp * math.sin(2.0 * math.pi * freq_hz * (phase_idx * sample_count + i) / 8000.0))
        for i in range(sample_count)
    ]
    pcm = struct.pack(f"<{sample_count}h", *samples)
    ulaw = audioop.lin2ulaw(pcm, 2)
    return base64.b64encode(ulaw).decode("ascii")


def _pcm24k_ses_parcasi(ms: int = 100, freq_hz: float = 440.0, amp: int = 8000) -> bytes:
    """Gemini 24kHz PCM16 cikti ornegi."""
    n = int(24000 * ms / 1000)
    samples = [int(amp * math.sin(2.0 * math.pi * freq_hz * i / 24000.0)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


class _SahteGeminiOturumu:
    """Gercek Gemini API cagrisi yapmadan send_client_content / send_realtime_input / receive taklit eder."""

    def __init__(self, gelen_mesajlar: list | None = None, gecikme_sn: float = 0.0) -> None:
        self.client_contents: list[dict] = []
        self.realtime_inputs: list[dict] = []
        self.tool_responses: list = []
        self._queue: asyncio.Queue = asyncio.Queue()
        self._baslangic_mesajlari = list(gelen_mesajlar or [])
        self._gecikme_sn = gecikme_sn
        self._baslatildi = False

    async def send_client_content(self, **kwargs) -> None:
        self.client_contents.append(kwargs)
        if not self._baslatildi:
            self._baslatildi = True
            for msg in self._baslangic_mesajlari:
                await self._queue.put(msg)

    async def send_realtime_input(self, **kwargs) -> None:
        self.realtime_inputs.append(kwargs)

    async def send_tool_response(self, **kwargs) -> None:
        self.tool_responses.append(kwargs)

    async def mesaj_ekle(self, msg) -> None:
        await self._queue.put(msg)

    async def receive(self):
        while True:
            msg = await self._queue.get()
            if self._gecikme_sn > 0:
                await asyncio.sleep(self._gecikme_sn)
            yield msg


class _SahteLiveConnectCM:
    def __init__(self, session: _SahteGeminiOturumu, kayit_listesi: list) -> None:
        self._session = session
        self._kayit_listesi = kayit_listesi

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _SahteGenaiClient:
    def __init__(self, session_factory) -> None:
        self.baglanti_kayitlari: list[dict] = []
        self._session_factory = session_factory
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

    def _connect(self, model: str, config):
        session = self._session_factory()
        self.baglanti_kayitlari.append({"model": model, "config": config, "session": session})
        return _SahteLiveConnectCM(session, self.baglanti_kayitlari)


def _sahte_gemini_ses_ve_tur_bitti_mesaji(pcm24k: bytes):
    """Gemini Live server_content: ses parcasi + turn_complete=True."""
    return SimpleNamespace(
        tool_call=None,
        server_content=SimpleNamespace(
            input_transcription=None,
            output_transcription=None,
            interrupted=False,
            model_turn=SimpleNamespace(
                parts=[SimpleNamespace(inline_data=SimpleNamespace(data=pcm24k))]
            ),
            turn_complete=True,
            generation_complete=True,
        ),
    )


class _IzoleAppTestTabani(unittest.TestCase):
    """Her testte gecici dizin kullanarak gercek rehber.json / politika.json dosyalarini korur."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="bot_live_test_")
        self.addCleanup(self.tmpdir.cleanup)

        self.rehber_yolu = os.path.join(self.tmpdir.name, "rehber.json")
        self.politika_yolu = os.path.join(self.tmpdir.name, "politika.json")
        self.durum_yolu = os.path.join(self.tmpdir.name, "dis_arama_durum.json")

        with open(self.rehber_yolu, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "Ornek Kullanici-+905001112233": {
                        "isim": "Ornek Kullanici",
                        "numara": "+905001112233",
                        "ton": "Samimi ve arkadasca konus",
                        "notlar": ["Yazilim gelistirici"],
                    }
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

        with open(self.politika_yolu, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "izinli_numaralar": ["+905001112233", "+905004445566"],
                    "ret_listesi": [],
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

        self.env_patcher = patch.dict(
            os.environ,
            {
                "TWILIO_ACCOUNT_SID": "AC00000000000000000000000000000000",
                "TWILIO_AUTH_TOKEN": TEST_AUTH_TOKEN,
                "TWILIO_FROM_NUMBER": "+15005550006",
                "PUBLIC_URL": TEST_PUBLIC_URL,
                "VARSAYILAN_NUMARA": "+905001112233",
                "ARA_SIFRE": TEST_STRONG_PASSWORD,
                "IZINLI_NUMARALAR": "",
                "RET_LISTESI": "",
            },
            clear=False,
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

        self.token_yoneticisi = StreamTokenYoneticisi(
            secret="test-secret-key-2026-super-strong-0123456789",
            ttl_sn=60.0,
        )
        self.koruma = DisAramaKoruma(
            politika_yolu=self.politika_yolu,
            durum_yolu=self.durum_yolu,
            izinli_numaralar_env="",
            ret_listesi_env="",
            gunluk_arama_limiti=20,
            gunluk_maliyet_tavani_usd=3.0,
            tekrar_arama_bekleme_sn=300,
            ip_dakika_limit=5,
            genel_saat_limit=20,
        )

        patchers = [
            patch.object(bot_app, "REHBER_YOLU", self.rehber_yolu),
            patch.object(bot_app, "TWILIO_IMZA_DOGRULA", True),
            patch.object(bot_app, "TOKEN_TASARRUF_MODU", True),
            patch.object(bot_app, "GONDERIM_MODU", "akisli"),
            patch.object(bot_app, "SESSIZLIK_MS", 600),
            patch.object(bot_app, "KONUSMA_ESIK_RMS", 450),
            patch.object(bot_app, "SOZ_KESME_MODU", "akilli"),
            patch.object(bot_app, "SOZ_KESME_SURE_MS", 1400),
            patch.object(bot_app, "CALDIR_ARA_AKTIF", True),
            patch.object(bot_app, "GERI_ARAMA_GECIKME_SN", 0.05),
            patch.object(bot_app, "LIVE_ANLAM_HAKEMI", False),
            patch.object(bot_app, "SES_FILTRE", True),
            patch.object(bot_app, "token_yoneticisi", self.token_yoneticisi),
            patch.object(bot_app, "dis_arama_koruma", self.koruma),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

        with bot_app.AKTIF_ARAMALAR_LOCK:
            bot_app.AKTIF_ARAMALAR.clear()
            bot_app.BEKLEYEN_GERI_ARAMALAR.clear()

        self.client = TestClient(bot_app.app)


class TestTwilioImzaDogrulama(_IzoleAppTestTabani):
    """Twilio X-Twilio-Signature HMAC-SHA1 dogrulamasi testleri."""

    def test_birim_twilio_imza_dogrula_fail_closed(self) -> None:
        url = f"{TEST_PUBLIC_URL}/voice"
        params = {"From": "+905001112233", "CallSid": "CA123"}
        gecerli_imza = _twilio_imza_uret(url, params)

        self.assertTrue(twilio_imza_dogrula(url, params, gecerli_imza, TEST_AUTH_TOKEN))
        self.assertFalse(twilio_imza_dogrula(url, params, "", TEST_AUTH_TOKEN))
        self.assertFalse(twilio_imza_dogrula(url, params, gecerli_imza, ""))
        self.assertFalse(twilio_imza_dogrula(url, params, "gecersiz-imza", TEST_AUTH_TOKEN))
        self.assertFalse(twilio_imza_dogrula(url + "/baska", params, gecerli_imza, TEST_AUTH_TOKEN))

    def test_voice_eksik_ve_gecersiz_imza_403_gecerli_200(self) -> None:
        form = {"From": "+905001112233", "Direction": "inbound", "CallSid": "CA_VOICE_1"}

        # Eksik imza -> 403
        r_eksik = self.client.post("/voice", data=form)
        self.assertEqual(r_eksik.status_code, 403)

        # Gecersiz imza -> 403
        r_yanlis = self.client.post(
            "/voice",
            data=form,
            headers={"X-Twilio-Signature": "yanlis-hmac-imza"},
        )
        self.assertEqual(r_yanlis.status_code, 403)

        # Diger webhook takma adlari da eksik imzayi 403 ile reddeder
        for yol in ("/webhook", "/incoming", "/"):
            r_alias = self.client.post(yol, data=form)
            self.assertEqual(r_alias.status_code, 403, f"{yol} eksik imzayi 403 ile reddetmeli")

        # Gecerli RequestValidator HMAC-SHA1 imzasi -> 200
        imza = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/voice", form)
        r_ok = self.client.post("/voice", data=form, headers={"X-Twilio-Signature": imza})
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("<Stream", r_ok.text)

    def test_voice_query_paramli_url_imza_dogrulama(self) -> None:
        form = {"To": "+905001112233", "Direction": "outbound-api", "CallSid": "CA_OUT_Q"}
        tam_url = f"{TEST_PUBLIC_URL}/voice?mesaj=Merhaba"
        imza = _twilio_imza_uret(tam_url, form)

        r_ok = self.client.post("/voice?mesaj=Merhaba", data=form, headers={"X-Twilio-Signature": imza})
        self.assertEqual(r_ok.status_code, 200)

        # Query degisirse imza gecersiz -> 403
        r_bad = self.client.post("/voice?mesaj=Baska", data=form, headers={"X-Twilio-Signature": imza})
        self.assertEqual(r_bad.status_code, 403)

    def test_durum_eksik_gecersiz_403_gecerli_204(self) -> None:
        form = {"CallSid": "CA_DURUM_1", "CallStatus": "completed", "CallDuration": "45"}

        self.assertEqual(self.client.post("/durum", data=form).status_code, 403)
        self.assertEqual(
            self.client.post("/durum", data=form, headers={"X-Twilio-Signature": "bad"}).status_code,
            403,
        )

        imza = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/durum", form)
        r_ok = self.client.post("/durum", data=form, headers={"X-Twilio-Signature": imza})
        self.assertEqual(r_ok.status_code, 204)


class TestStreamToken(_IzoleAppTestTabani):
    """Zaman damgali, sifreli, tek kullanimlik stream token testleri."""

    def test_voice_twiml_duz_metin_numara_icermez_ve_token_benzersizdir(self) -> None:
        form = {"From": "+905001112233", "Direction": "inbound", "CallSid": "CA_TOK_1"}
        imza = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/voice", form)

        r1 = self.client.post("/voice", data=form, headers={"X-Twilio-Signature": imza})
        r2 = self.client.post("/voice", data=form, headers={"X-Twilio-Signature": imza})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)

        # Duz metin telefon numarasi TwiML icinde KESINLIKLE gorunmemeli
        for body in (r1.text, r2.text):
            self.assertNotIn("+905001112233", body)
            self.assertNotIn("5001112233", body)
            self.assertNotIn('name="karsi_no"', body)

        def _token_cek(xml_text: str) -> str:
            root = ElementTree.fromstring(xml_text)
            params = root.findall(".//Stream/Parameter")
            isimler = [p.attrib.get("name") for p in params]
            self.assertEqual(isimler, ["stream_token"])
            return params[0].attrib["value"]

        t1 = _token_cek(r1.text)
        t2 = _token_cek(r2.text)
        self.assertTrue(t1)
        self.assertNotEqual(t1, t2, "Ayni payload icin uretilen iki token (zaman damgasi + nonce) farkli olmali")

    def test_birim_token_benzersizlik_bozulma_sure_ve_tekrar_reddi(self) -> None:
        payload = {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA1"}
        t1 = self.token_yoneticisi.uret(payload)
        t2 = self.token_yoneticisi.uret(payload)
        self.assertNotEqual(t1, t2)

        # Bozulmus token
        parcalar = t1.split(".")
        bozuk = f"{parcalar[0]}.{parcalar[1]}.{parcalar[2][:-2]}AA.{parcalar[3]}"
        ok_bozuk, _ = self.token_yoneticisi.dogrula_ve_tuket(bozuk)
        self.assertFalse(ok_bozuk)

        # Ilk kullanim basarili
        ok1, veri1 = self.token_yoneticisi.dogrula_ve_tuket(t1)
        self.assertTrue(ok1)
        self.assertIsInstance(veri1, dict)
        self.assertEqual(veri1["karsi_no"], "+905001112233")

        # Ikinci kullanim (replay) reddedilir
        ok2, mesaj2 = self.token_yoneticisi.dogrula_ve_tuket(t1)
        self.assertFalse(ok2)
        self.assertEqual(mesaj2, "Token daha once kullanildi")

        # Suresi dolmus token reddedilir
        kisa_yonetici = StreamTokenYoneticisi(secret="kisa-ttl-gizli-anahtar-2026", ttl_sn=0.05)
        t_exp = kisa_yonetici.uret(payload)
        time.sleep(0.08)
        ok_exp, _ = kisa_yonetici.dogrula_ve_tuket(t_exp)
        self.assertFalse(ok_exp)

    def _ws_start_ve_1008_bekle(self, custom_params: dict) -> None:
        with self.client.websocket_connect("/media-stream") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "event": "start",
                        "start": {
                            "streamSid": "MZ_RED_TEST",
                            "callSid": "CA_RED_TEST",
                            "customParameters": custom_params,
                        },
                    }
                )
            )
            with self.assertRaises(WebSocketDisconnect) as ctx:
                ws.receive_text()
            self.assertEqual(ctx.exception.code, 1008)

    def test_media_stream_eksik_bozuk_suresi_dolmus_gecerli_ve_tekrar_token(self) -> None:
        # 1) Eksik token -> 1008
        self._ws_start_ve_1008_bekle({})

        # 2) Bozuk/sahte token -> 1008
        gecerli_hazir = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_TAMPER"}
        )
        parcalar = gecerli_hazir.split(".")
        sahte_token = f"{parcalar[0]}.{parcalar[1]}.{parcalar[2]}.tamperedSig"
        self._ws_start_ve_1008_bekle({"stream_token": sahte_token})

        # 3) Suresi dolmus token -> 1008
        kisa_yonetici = StreamTokenYoneticisi(secret="exp-test-secret-2026-xyz", ttl_sn=0.05)
        suresi_dolan = kisa_yonetici.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_EXP"}
        )
        time.sleep(0.08)
        with patch.object(bot_app, "token_yoneticisi", kisa_yonetici):
            self._ws_start_ve_1008_bekle({"stream_token": suresi_dolan})

        # 4) /voice uzerinden alinan gecerli token ilk kez basarili olur ve rehber hafizasini cozer
        form = {"From": "+905001112233", "Direction": "inbound", "CallSid": "CA_VALID_WS"}
        imza = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/voice", form)
        rv = self.client.post("/voice", data=form, headers={"X-Twilio-Signature": imza})
        self.assertEqual(rv.status_code, 200)
        root = ElementTree.fromstring(rv.text)
        stream_token = root.find(".//Stream/Parameter[@name='stream_token']").attrib["value"]

        sahte_genai = _SahteGenaiClient(lambda: _SahteGeminiOturumu())
        with patch.object(bot_app, "genai_client", sahte_genai):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_VALID_1",
                                "callSid": "CA_VALID_WS",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )
                # Stop gondererek temizce sonlandir
                ws.send_text(json.dumps({"event": "stop"}))

            self.assertEqual(len(sahte_genai.baglanti_kayitlari), 1)
            cfg = sahte_genai.baglanti_kayitlari[0]["config"]
            sys_text = cfg.system_instruction.parts[0].text
            self.assertIn("Ornek Kullanici", sys_text)
            self.assertIn("Yazilim gelistirici", sys_text)

            # 5) Ayni token ikinci kez kullanilirsa (replay) -> 1008 ve yeni Gemini oturumu ACILMAZ
            self._ws_start_ve_1008_bekle({"stream_token": stream_token})
            self.assertEqual(len(sahte_genai.baglanti_kayitlari), 1)


class TestDisAramaKorumaVeFaturalama(_IzoleAppTestTabani):
    """/beni-ara, /ret-ekle, /arama-durumu ve /durum fatura/guvenlik kontrolleri."""

    def _sahte_twilio_patch(self):
        cagrilar: list[dict] = []
        sayac = {"n": 0}

        class _SahteTwilioClient:
            def __init__(self, sid, token):
                self.sid = sid
                self.token = token
                self.calls = SimpleNamespace(create=self._create)

            def _create(self, **kwargs):
                sayac["n"] += 1
                call_sid = f"CA_FAKE_{sayac['n']}"
                cagrilar.append({"sid": call_sid, **kwargs})
                return SimpleNamespace(sid=call_sid)

        return patch.object(bot_app, "TwilioClient", _SahteTwilioClient), cagrilar

    def test_zayif_ve_yanlis_sifre_403(self) -> None:
        for kotu_sifre in ("", "yanki-ara-1234", "123456", "kisa123", "YanlisAmaUzunSifre-9999"):
            r = self.client.post("/beni-ara", data={"sifre": kotu_sifre, "numara": "+905001112233"})
            self.assertEqual(r.status_code, 403, f"Sifre '{kotu_sifre}' 403 donmeli")

        # Sunucu sifresi zayifsa bile fail-closed 403 donmeli
        with patch.dict(os.environ, {"ARA_SIFRE": "yanki-ara-1234"}):
            r_weak_env = self.client.post(
                "/beni-ara", data={"sifre": "yanki-ara-1234", "numara": "+905001112233"}
            )
            self.assertEqual(r_weak_env.status_code, 403)

        # /ret-ekle ve /arama-durumu da yanlis sifreyi 403 ile reddetmeli
        self.assertEqual(
            self.client.post("/ret-ekle", data={"sifre": "yanki-ara-1234", "numara": "+905001112233"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/arama-durumu", params={"sifre": "yanlis-sifre-uzun-000"}).status_code,
            403,
        )

    def test_allowlist_ve_ret_listesi_onceligi(self) -> None:
        tw_patch, cagrilar = self._sahte_twilio_patch()
        with tw_patch:
            # Izin listesinde olmayan numara -> 403
            r_yok = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905559998877"},
            )
            self.assertEqual(r_yok.status_code, 403)
            self.assertEqual(len(cagrilar), 0)

            # Izinli numarayi /ret-ekle ile merkezi ret listesine ekle
            r_ret = self.client.post(
                "/ret-ekle",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
            )
            self.assertEqual(r_ret.status_code, 200)
            self.assertTrue(r_ret.json()["ok"])

            # Ret listesindeki numara allowlist'te OLSA BILE 403 ile engellenmeli
            r_engelli = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
            )
            self.assertEqual(r_engelli.status_code, 403)
            self.assertEqual(len(cagrilar), 0)

    def test_anti_redial_bekleme_suresi_429(self) -> None:
        tw_patch, cagrilar = self._sahte_twilio_patch()
        with tw_patch:
            r1 = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(len(cagrilar), 1)

            # Ayni numaraya hemen ikinci arama -> 429 (cooldown)
            r2 = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
            )
            self.assertEqual(r2.status_code, 429)
            self.assertEqual(len(cagrilar), 1)

    def test_ip_ve_genel_hiz_limiti_429(self) -> None:
        dar_koruma = DisAramaKoruma(
            politika_yolu=self.politika_yolu,
            durum_yolu=self.durum_yolu,
            izinli_numaralar_env="",
            ret_listesi_env="",
            gunluk_arama_limiti=50,
            gunluk_maliyet_tavani_usd=50.0,
            tekrar_arama_bekleme_sn=0,
            ip_dakika_limit=2,
            genel_saat_limit=3,
        )
        tw_patch, cagrilar = self._sahte_twilio_patch()
        with patch.object(bot_app, "dis_arama_koruma", dar_koruma), tw_patch:
            # Ayni IP'den ilk 2 istek basarili, 3. istek IP limiti -> 429
            for _ in range(2):
                r = self.client.post(
                    "/beni-ara",
                    data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
                    headers={"x-forwarded-for": "10.0.0.1"},
                )
                self.assertEqual(r.status_code, 200)

            r_ip_limit = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
                headers={"x-forwarded-for": "10.0.0.1"},
            )
            self.assertEqual(r_ip_limit.status_code, 429)

            # Farkli IP'den 3. genel istek basarili, 4. istek genel saatlik limit -> 429
            r_ip2 = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905004445566"},
                headers={"x-forwarded-for": "10.0.0.2"},
            )
            self.assertEqual(r_ip2.status_code, 200)

            r_genel_limit = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905004445566"},
                headers={"x-forwarded-for": "10.0.0.3"},
            )
            self.assertEqual(r_genel_limit.status_code, 429)
            self.assertEqual(len(cagrilar), 3)

    def test_gunluk_kota_ve_maliyet_tavani_ile_durum_guncelleme(self) -> None:
        # 1) Gunluk arama kotasi = 2 testi
        kota_koruma = DisAramaKoruma(
            politika_yolu=self.politika_yolu,
            durum_yolu=os.path.join(self.tmpdir.name, "durum_kota.json"),
            izinli_numaralar_env="",
            ret_listesi_env="",
            gunluk_arama_limiti=2,
            gunluk_maliyet_tavani_usd=10.0,
            tekrar_arama_bekleme_sn=0,
            ip_dakika_limit=10,
            genel_saat_limit=10,
        )
        tw_patch, _ = self._sahte_twilio_patch()
        with patch.object(bot_app, "dis_arama_koruma", kota_koruma), tw_patch:
            self.assertEqual(
                self.client.post("/beni-ara", data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post("/beni-ara", data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905004445566"}).status_code,
                200,
            )
            # 3. arama gunluk kotayi asar -> 429
            self.assertEqual(
                self.client.post("/beni-ara", data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"}).status_code,
                429,
            )

        # 2) Gunluk maliyet tavani = $1.00 + /durum CallDuration ile maliyet guncelleme testi
        maliyet_koruma = DisAramaKoruma(
            politika_yolu=self.politika_yolu,
            durum_yolu=os.path.join(self.tmpdir.name, "durum_maliyet.json"),
            izinli_numaralar_env="",
            ret_listesi_env="",
            gunluk_arama_limiti=20,
            gunluk_maliyet_tavani_usd=1.0,
            tekrar_arama_bekleme_sn=0,
            ip_dakika_limit=10,
            genel_saat_limit=10,
        )
        tw_patch2, cagrilar2 = self._sahte_twilio_patch()
        with patch.object(bot_app, "dis_arama_koruma", maliyet_koruma), tw_patch2:
            r1 = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
            )
            self.assertEqual(r1.status_code, 200)
            call_sid = cagrilar2[0]["sid"]

            # Baslangicta tahmini maliyet = $0.25
            ozet1 = self.client.get("/arama-durumu", params={"sifre": TEST_STRONG_PASSWORD}).json()
            self.assertAlmostEqual(ozet1["gunluk_maliyet_usd"], 0.25, places=4)

            # /durum: CallDuration = 185 sn (4 dk * $0.25 = $1.00) -> tavan doldu!
            durum_form = {
                "CallSid": call_sid,
                "CallStatus": "completed",
                "CallDuration": "185",
            }
            imza = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/durum", durum_form)
            rd = self.client.post("/durum", data=durum_form, headers={"X-Twilio-Signature": imza})
            self.assertEqual(rd.status_code, 204)

            ozet2 = self.client.get("/arama-durumu", params={"sifre": TEST_STRONG_PASSWORD}).json()
            self.assertAlmostEqual(ozet2["gunluk_maliyet_usd"], 1.0, places=4)

            # Yeni arama gunluk maliyet tavanini asar ($1.00 + $0.25 > $1.00) -> 429
            r2 = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905004445566"},
            )
            self.assertEqual(r2.status_code, 429)


class TestMarkBargeIn(_IzoleAppTestTabani):
    """Twilio mark tabanli barge-in duzeltmesi (birim + uc-uca WebSocket)."""

    def test_birim_mark_takipci_yasam_dongusu(self) -> None:
        mt = MarkTakipci()
        self.assertFalse(mt.caliyor_mu)

        mt.ses_gonderildi()
        self.assertTrue(mt.caliyor_mu)

        mark_adi = mt.tur_bitti_mark_olustur()
        self.assertEqual(mark_adi, "yanki-tur-1")
        # Gemini turn_complete dedi AMA Twilio henuz mark yansitmadi -> caliyor_mu HALA True!
        self.assertFalse(mt.gemini_uretiyor)
        self.assertTrue(mt.caliyor_mu)

        # Twilio mark olayini yansittiktan sonra -> caliyor_mu False
        mt.mark_onaylandi(mark_adi)
        self.assertFalse(mt.caliyor_mu)

        # Barge-in temizle() bekleyen marklari sifirlar
        mt.ses_gonderildi()
        mt.tur_bitti_mark_olustur()
        self.assertTrue(mt.caliyor_mu)
        mt.temizle()
        self.assertFalse(mt.caliyor_mu)

    def test_e2e_turn_complete_sonrasi_mark_oncesi_barge_in_clear_gonderir(self) -> None:
        """Gemini ses + turn_complete -> server mark yollar -> mark donmeden konusma -> clear!"""
        sahte_oturum = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_MARK_1"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(
            bot_app, "SOZ_KESME_MODU", "kes"
        ):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_MARK_1",
                                "callSid": "CA_MARK_1",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )

                # Sunucunun Twilio'ya media + mark gondermesini bekle
                alinan_olaylar = []
                mark_adi = None
                for _ in range(10):
                    msg = json.loads(ws.receive_text())
                    alinan_olaylar.append(msg)
                    if msg.get("event") == "mark":
                        mark_adi = msg["mark"]["name"]
                        break

                self.assertIn("media", [m.get("event") for m in alinan_olaylar])
                self.assertIsNotNone(mark_adi, "turn_complete sonrasi server Twilio'ya mark gondermeli")

                # Twilio HENUZ mark yansitmadan arayan yuksek sesle konusmaya basliyor (10 kare = 200 ms)
                for i in range(10):
                    ws.send_text(
                        json.dumps(
                            {
                                "event": "media",
                                "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)},
                            }
                        )
                    )

                # Sunucu caliyor_mu=True oldugunu bildigi icin Twilio'ya {"event": "clear"} gondermeli!
                clear_msg = json.loads(ws.receive_text())
                self.assertEqual(clear_msg.get("event"), "clear")
                self.assertEqual(clear_msg.get("streamSid"), "MZ_MARK_1")

                ws.send_text(json.dumps({"event": "stop"}))

    def test_e2e_mark_onaylandiktan_sonra_caliyor_mu_false_olur(self) -> None:
        """Twilio mark yansittiktan sonra caliyor_mu False olur ve normal konusmada gereksiz clear gitmez."""
        gozlenen_takipci: list[MarkTakipci] = []
        orijinal_cls = bot_app.MarkTakipci

        def _izlenen_mark_takipci():
            inst = orijinal_cls()
            gozlenen_takipci.append(inst)
            return inst

        sahte_oturum = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_MARK_2"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(
            bot_app, "MarkTakipci", side_effect=_izlenen_mark_takipci
        ):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_MARK_2",
                                "callSid": "CA_MARK_2",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )

                mark_adi = None
                for _ in range(10):
                    msg = json.loads(ws.receive_text())
                    if msg.get("event") == "mark":
                        mark_adi = msg["mark"]["name"]
                        break

                self.assertIsNotNone(mark_adi)
                self.assertEqual(len(gozlenen_takipci), 1)
                self.assertTrue(gozlenen_takipci[0].caliyor_mu)

                # Twilio oynatmanin bittigini mark olayiyla bildirir
                ws.send_text(
                    json.dumps(
                        {
                            "event": "mark",
                            "streamSid": "MZ_MARK_2",
                            "mark": {"name": mark_adi},
                        }
                    )
                )
                # Bir sessiz kare yollayarak mark eventinin islenmesini garanti et
                ws.send_text(json.dumps({"event": "media", "media": {"payload": _ulaw_sessiz_kare()}}))
                # Kisa bekleme ile event loop'un mark'i islemesini sagla
                for _ in range(50):
                    if not gozlenen_takipci[0].caliyor_mu:
                        break
                    time.sleep(0.01)

                self.assertFalse(
                    gozlenen_takipci[0].caliyor_mu,
                    "Twilio mark olayini yansittiktan sonra caliyor_mu False olmali",
                )
                ws.send_text(json.dumps({"event": "stop"}))


class TestAkisliStreamingVeSessizlik(_IzoleAppTestTabani):
    """Dusuk gecikmeli akisli mod (600 ms) ve sessizlikte 0 byte token tasarrufu testleri."""

    def test_birim_ses_filtre_ve_codec(self) -> None:
        filtre = TelefonSesFiltresi()
        # Tek byte korumasi (odd byte length)
        cikti_tek = filtre.isle(b"\x01\x02\x03")
        self.assertEqual(len(cikti_tek), 2)
        self.assertEqual(filtre.isle(b"\x01"), b"")

        # Codec donusumleri
        ulaw = base64.b64decode(_ulaw_konusma_kare())
        pcm16k, _ = twilio_ulaw_to_gemini_pcm16k(ulaw, None, filtre)
        self.assertGreater(len(pcm16k), 0)
        ulaw_out, _ = gemini_pcm24k_to_twilio_ulaw(_pcm24k_ses_parcasi(ms=40), None)
        self.assertGreater(len(ulaw_out), 0)

    def test_birim_yerel_toplayici_akisli_ve_toplu(self) -> None:
        sessiz = b"\x00\x00" * 320  # 20 ms 16kHz
        konusma = b"\x10\x20" * 320

        # Akisli mod: varsayilan 600 ms
        t_akisli = YerelKonusmaToplayici(mod="akisli", sessizlik_ms=600, taban_esik=450)
        for _ in range(30):
            s = t_akisli.besle(sessiz, rms=0, yanki_caliyor=False)
            self.assertEqual(s["eylemler"], [])

        # 1. konusma karesi (20 ms tiklama filtresi) -> henuz baslatmaz
        self.assertEqual(t_akisli.besle(konusma, rms=2000, yanki_caliyor=False)["eylemler"], [])
        # 2. konusma karesi (40 ms) -> aninda ("start", bytes)
        s_start = t_akisli.besle(konusma, rms=2000, yanki_caliyor=False)
        self.assertEqual(s_start["eylemler"][0][0], "start")
        # 3. konusma karesi -> aninda ("chunk", bytes)
        s_chunk = t_akisli.besle(konusma, rms=2000, yanki_caliyor=False)
        self.assertEqual(s_chunk["eylemler"][0][0], "chunk")

        # 29 sessiz kare (580 ms) -> henuz end yok; 30. kare (600 ms) -> ("end", None)
        for _ in range(29):
            eyl = t_akisli.besle(sessiz, rms=0, yanki_caliyor=False)["eylemler"]
            self.assertNotIn("end", [e[0] for e in eyl])
        s_end = t_akisli.besle(sessiz, rms=0, yanki_caliyor=False)
        self.assertEqual(s_end["eylemler"], [("end", None)])

        # Toplu mod: 30 sessiz karede 0 byte, konusma bitince tek ("batch", bytes)
        t_toplu = YerelKonusmaToplayici(mod="toplu", sessizlik_ms=600, taban_esik=450)
        for _ in range(30):
            self.assertEqual(t_toplu.besle(sessiz, rms=0, yanki_caliyor=False)["eylemler"], [])
        for _ in range(10):
            self.assertEqual(t_toplu.besle(konusma, rms=2000, yanki_caliyor=False)["eylemler"], [])
        batch_geldi = False
        for _ in range(30):
            eyl = t_toplu.besle(sessiz, rms=0, yanki_caliyor=False)["eylemler"]
            if eyl:
                self.assertEqual(eyl[0][0], "batch")
                self.assertGreater(len(eyl[0][1]), 0)
                batch_geldi = True
        self.assertTrue(batch_geldi)

    def test_e2e_sessizlikte_sifir_cagri_canli_akis_ve_600ms_activity_end(self) -> None:
        sahte_oturum = _SahteGeminiOturumu()
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_STREAM_1"}
        )

        def _bekle_kosul(pred, timeout: float = 2.0) -> bool:
            son = time.monotonic() + timeout
            while time.monotonic() < son:
                if pred():
                    return True
                time.sleep(0.01)
            return pred()

        with patch.object(bot_app, "genai_client", sahte_genai):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_STREAM_1",
                                "callSid": "CA_STREAM_1",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )

                # Acilis direktifinin gonderilmesini bekle
                self.assertTrue(_bekle_kosul(lambda: len(sahte_oturum.client_contents) >= 1))

                # 1) 30 kare sessizlik -> Google'a 0 send_realtime_input cagrisi!
                sessiz_payload = _ulaw_sessiz_kare()
                for _ in range(30):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz_payload}}))

                time.sleep(0.08)
                self.assertEqual(
                    len(sahte_oturum.realtime_inputs),
                    0,
                    "30 kare sessizlikte Google'a hic send_realtime_input yapilmamali",
                )

                # 2) Konusma baslar (6 kare = 120 ms) -> sessizlik bitmeden ANINDA activity_start + audio chunk!
                for i in range(6):
                    ws.send_text(
                        json.dumps(
                            {
                                "event": "media",
                                "media": {"payload": _ulaw_konusma_kare(amp=16000, phase_idx=i)},
                            }
                        )
                    )

                self.assertTrue(
                    _bekle_kosul(
                        lambda: any("activity_start" in x for x in sahte_oturum.realtime_inputs)
                        and sum(1 for x in sahte_oturum.realtime_inputs if "audio" in x) >= 2
                    ),
                    "Akisli modda konusma baslayinca activity_start ve canli audio parcalari aninda gitmeli",
                )
                # Henuz sessizlik baslamadigi icin activity_end gitmemis olmali
                self.assertFalse(
                    any("activity_end" in x for x in sahte_oturum.realtime_inputs),
                    "Konusma surerken erken activity_end gonderilmemeli",
                )

                # 3) 600 ms sessizlik (HPF 1 karelik gecis sonumlemesi dahil 31 kare) -> activity_end hizla gonderilir!
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz_payload}}))

                self.assertTrue(
                    _bekle_kosul(lambda: any("activity_end" in x for x in sahte_oturum.realtime_inputs)),
                    "600 ms sessizlik sonrasinda activity_end gonderilmeli",
                )

                # 4) activity_end sonrasinda ek 20 sessiz karede yeni istek gitmez
                end_sonrasi_sayi = len(sahte_oturum.realtime_inputs)
                for _ in range(20):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz_payload}}))
                time.sleep(0.08)
                self.assertEqual(len(sahte_oturum.realtime_inputs), end_sonrasi_sayi)

                ws.send_text(json.dumps({"event": "stop"}))


class TestGuncelBilgiEntegrasyonu(_IzoleAppTestTabani):
    """guncel_bilgi.py birim testleri ve 3 bot (bot-live, bot-arama, bot-aranma) entegrasyon dogrulamasi."""

    @staticmethod
    def _sahte_urlopen_olustur(geo_veri: dict, forecast_veri: dict):
        istenen_urller: list[str] = []

        class _SahteYanit:
            def __init__(self, veri: dict) -> None:
                self._raw = json.dumps(veri, ensure_ascii=False).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def _fake_urlopen(req, timeout=5.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            istenen_urller.append(url)
            if "geocoding-api.open-meteo.com" in url:
                return _SahteYanit(geo_veri)
            return _SahteYanit(forecast_veri)

        return _fake_urlopen, istenen_urller

    def test_uc_klasorde_ozdes_guncel_bilgi_kopyalari(self) -> None:
        aitel_kok = os.path.dirname(BOT_DIR)
        yollar = [
            os.path.join(aitel_kok, "bot-live", "guncel_bilgi.py"),
            os.path.join(aitel_kok, "bot-arama", "guncel_bilgi.py"),
            os.path.join(aitel_kok, "bot-aranma", "guncel_bilgi.py"),
        ]
        icerikler = []
        for y in yollar:
            self.assertTrue(os.path.isfile(y), f"Dosya eksik: {y}")
            with open(y, "rb") as f:
                icerikler.append(f.read())
        self.assertEqual(icerikler[0], icerikler[1], "bot-live ve bot-arama guncel_bilgi.py ozdes olmali")
        self.assertEqual(icerikler[0], icerikler[2], "bot-live ve bot-aranma guncel_bilgi.py ozdes olmali")

    def test_tarih_saat_ve_sistem_eki(self) -> None:
        tarih = guncel_bilgi.turkiye_tarih_saat_metni()
        self.assertIn("(Türkiye saati)", tarih)
        self.assertRegex(tarih, r"\d{1,2}\s+\S+\s+\d{4}\s+\S+,\s+saat\s+\d{2}:\d{2}")

        ek_canli = guncel_bilgi.guncel_sistem_eki(canli_google_arama=True)
        self.assertIn("hava_durumu", ek_canli)
        self.assertIn("Google Arama", ek_canli)
        self.assertIn("(Türkiye saati)", ek_canli)

        ek_web = guncel_bilgi.guncel_sistem_eki(canli_google_arama=False)
        self.assertIn("hava_durumu", ek_web)
        self.assertIn("web_ara", ek_web)
        self.assertIn("(Türkiye saati)", ek_web)

    def test_hava_durumu_basarili_sinirlama_ve_hata_yedekleri(self) -> None:
        geo = {"results": [{"name": "İstanbul", "latitude": 41.01, "longitude": 28.97}]}
        forecast = {
            "current": {
                "temperature_2m": 18.4,
                "apparent_temperature": 17.1,
                "weather_code": 2,
                "wind_speed_10m": 14.6,
            },
            "daily": {
                "time": ["2026-12-29", "2026-12-30", "2026-12-31"],
                "weather_code": [2, 61, 0],
                "temperature_2m_min": [11.2, 9.8, 8.4],
                "temperature_2m_max": [19.1, 15.0, 16.2],
                "precipitation_probability_max": [20, 80, 0],
            },
        }
        fake_urlopen, urller = self._sahte_urlopen_olustur(geo, forecast)
        with patch.object(guncel_bilgi, "urlopen", side_effect=fake_urlopen):
            ozet = guncel_bilgi.hava_durumu("İstanbul", gun_sayisi=3)
            self.assertIn("İstanbul", ozet)
            self.assertIn("parçalı bulutlu", ozet)
            self.assertIn("yağmurlu", ozet)
            self.assertIn("açık", ozet)
            self.assertNotIn("*", ozet)
            self.assertNotIn("#", ozet)
            self.assertNotIn("`", ozet)
            self.assertTrue(any("forecast_days=3" in u for u in urller))

            # gun_sayisi 1..7 sinirlamasi
            urller.clear()
            guncel_bilgi.hava_durumu("İstanbul", gun_sayisi=99)
            self.assertTrue(any("forecast_days=7" in u for u in urller))
            urller.clear()
            guncel_bilgi.hava_durumu("İstanbul", gun_sayisi=0)
            self.assertTrue(any("forecast_days=1" in u for u in urller))

        # Sehir bulunamadi
        fake_bos, _ = self._sahte_urlopen_olustur({"results": []}, {})
        with patch.object(guncel_bilgi, "urlopen", side_effect=fake_bos):
            self.assertIn("bulunamadı", guncel_bilgi.hava_durumu("BilinmeyenSehirXYZ"))

        # Ag hatasi
        with patch.object(guncel_bilgi, "urlopen", side_effect=URLError("timeout")):
            self.assertIn("ulaşılamadı", guncel_bilgi.hava_durumu("Ankara"))

    def test_web_ara_ve_live_arac_bildirimleri(self) -> None:
        cagrilar: list[dict] = []

        def _fake_generate_content(model, contents, config):
            cagrilar.append({"model": model, "contents": contents, "config": config})
            if len(cagrilar) == 1:
                raise RuntimeError("429 quota")
            return SimpleNamespace(text="**Galatasaray** son macini `2-1` kazandi. #SuperLig")

        sahte_client = SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate_content))
        web_ara = guncel_bilgi.web_ara_olustur(sahte_client, model_listesi=["m1", "m2"])

        # google-genai otomatik arac cagrisi uyumlulugu
        decl = genai_types.FunctionDeclaration.from_callable_with_api_option(callable=web_ara)
        self.assertEqual(decl.name, "web_ara")

        sonuc = web_ara("Galatasaray son maç sonucu")
        self.assertEqual(len(cagrilar), 2)  # m1 hata -> m2 yedek
        self.assertIn("Galatasaray", sonuc)
        self.assertNotIn("*", sonuc)
        self.assertNotIn("#", sonuc)
        self.assertNotIn("`", sonuc)
        self.assertTrue(any(getattr(t, "google_search", None) is not None for t in cagrilar[1]["config"].tools))

        # Live API arac yardimcilari
        gs_tool = guncel_bilgi.google_search_araci()
        self.assertIsNotNone(gs_tool.google_search)
        bildirimler = guncel_bilgi.guncel_live_tool_bildirimleri()
        self.assertEqual([b.name for b in bildirimler], ["hava_durumu"])
        self.assertEqual(bildirimler[0].parameters.required, ["sehir"])

    def test_bot_live_bilinen_ve_anonim_arayan_araclari_ve_hava_durumu_tool_call(self) -> None:
        geo = {"results": [{"name": "Ankara", "latitude": 39.93, "longitude": 32.85}]}
        forecast = {
            "current": {"temperature_2m": 12.0, "apparent_temperature": 11.0, "weather_code": 0, "wind_speed_10m": 8.0},
            "daily": {
                "time": ["2026-12-29", "2026-12-30"],
                "weather_code": [0, 3],
                "temperature_2m_min": [4.0, 5.0],
                "temperature_2m_max": [13.0, 12.0],
                "precipitation_probability_max": [0, 15],
            },
        }
        fake_urlopen, _ = self._sahte_urlopen_olustur(geo, forecast)

        tool_call_msg = SimpleNamespace(
            tool_call=SimpleNamespace(
                function_calls=[
                    SimpleNamespace(
                        id="fc_hava_1",
                        name="hava_durumu",
                        args={"sehir": "Ankara", "gun_sayisi": 2},
                    )
                ]
            ),
            server_content=None,
        )

        # 1) Bilinen arayan (+905001112233): 4 hafiza + hava_durumu + GoogleSearch + live tool_call calismasi
        oturum_bilinen = _SahteGeminiOturumu(gelen_mesajlar=[tool_call_msg])
        sahte_genai = _SahteGenaiClient(lambda: oturum_bilinen)
        token_bilinen = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_LIVE_GUNCEL_1"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(
            guncel_bilgi, "urlopen", side_effect=fake_urlopen
        ):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_GUNCEL_1",
                                "callSid": "CA_LIVE_GUNCEL_1",
                                "customParameters": {"stream_token": token_bilinen},
                            },
                        }
                    )
                )
                son = time.monotonic() + 2.0
                while time.monotonic() < son and not oturum_bilinen.tool_responses:
                    time.sleep(0.01)
                ws.send_text(json.dumps({"event": "stop"}))

        cfg1 = sahte_genai.baglanti_kayitlari[0]["config"]
        sys_txt1 = cfg1.system_instruction.parts[0].text
        self.assertIn("(Türkiye saati)", sys_txt1)
        self.assertIn("hava_durumu", sys_txt1)
        self.assertIn("Google Arama", sys_txt1)
        func_isimleri1 = [
            fd.name for t in cfg1.tools for fd in (t.function_declarations or [])
        ]
        self.assertEqual(
            set(func_isimleri1),
            {"hafiza_ekle", "hafiza_sil", "tum_hafizayi_sil", "isim_kaydet", "hava_durumu"},
        )
        self.assertTrue(any(t.google_search is not None for t in cfg1.tools))
        self.assertEqual(len(oturum_bilinen.tool_responses), 1)
        resp_sonuc = oturum_bilinen.tool_responses[0]["function_responses"][0].response["result"]
        self.assertIn("Ankara", resp_sonuc)
        self.assertIn("açık", resp_sonuc)

        # 2) Anonim / kisa numara (""): hafiza araclari kapali AMA hava_durumu + GoogleSearch AKTIF!
        oturum_anonim = _SahteGeminiOturumu()
        sahte_genai_anon = _SahteGenaiClient(lambda: oturum_anonim)
        token_anonim = self.token_yoneticisi.uret(
            {"karsi_no": "", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_LIVE_GUNCEL_ANON"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai_anon):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_GUNCEL_ANON",
                                "callSid": "CA_LIVE_GUNCEL_ANON",
                                "customParameters": {"stream_token": token_anonim},
                            },
                        }
                    )
                )
                son = time.monotonic() + 2.0
                while time.monotonic() < son and not oturum_anonim.client_contents:
                    time.sleep(0.01)
                ws.send_text(json.dumps({"event": "stop"}))

        cfg2 = sahte_genai_anon.baglanti_kayitlari[0]["config"]
        func_isimleri2 = [
            fd.name for t in cfg2.tools for fd in (t.function_declarations or [])
        ]
        self.assertEqual(func_isimleri2, ["hava_durumu"])
        self.assertTrue(any(t.google_search is not None for t in cfg2.tools))

    def test_bot_arama_ve_bot_aranma_guncel_bilgi_entegrasyonu(self) -> None:
        aitel_kok = os.path.dirname(BOT_DIR)
        for klasor in ("bot-arama", "bot-aranma"):
            bot_yolu = os.path.join(aitel_kok, klasor)
            app_yolu = os.path.join(bot_yolu, "app.py")
            mod_adi = f"_test_{klasor.replace('-', '_')}_app"

            eski_path = list(sys.path)
            sys.path.insert(0, bot_yolu)
            try:
                with patch.dict(os.environ, {"HAKEM_OTO_BASLAT": "false"}):
                    spec = importlib.util.spec_from_file_location(mod_adi, app_yolu)
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
            finally:
                sys.path[:] = eski_path

            cagrilar: list[dict] = []

            def _fake_gen(model, contents, config):
                cagrilar.append({"model": model, "contents": contents, "config": config})
                return SimpleNamespace(text="Bugün hava 18 derece ve parçalı bulutlu.")

            sahte_client = SimpleNamespace(models=SimpleNamespace(generate_content=_fake_gen))

            with patch.object(mod, "REHBER_YOLU", self.rehber_yolu), patch.object(
                mod, "client", sahte_client
            ):
                mod.gecmis.clear()
                mod.MODEL_COOLDOWN.clear()

                # Bilinen arayan -> 4 hafiza + hava_durumu + web_ara
                cevap1, _ = mod.gemini_cevap_uret("CA_B1", "+905001112233", "Bugün hava nasıl?")
                self.assertIn("18 derece", cevap1)
                cfg1 = cagrilar[-1]["config"]
                self.assertIn("(Türkiye saati)", cfg1.system_instruction)
                self.assertIn("hava_durumu", cfg1.system_instruction)
                self.assertIn("web_ara", cfg1.system_instruction)
                isimler1 = [fn.__name__ for fn in cfg1.tools]
                self.assertEqual(
                    isimler1,
                    ["hafiza_ekle", "hafiza_sil", "tum_hafizayi_sil", "isim_kaydet", "hava_durumu", "web_ara"],
                    f"{klasor} bilinen arayan araclari eksik/hatali",
                )

                # Anonim arayan -> yalnizca [hava_durumu, web_ara]
                mod.gemini_cevap_uret("CA_B2", "", "Maç kaç kaç bitti?")
                cfg2 = cagrilar[-1]["config"]
                isimler2 = [fn.__name__ for fn in cfg2.tools]
                self.assertEqual(
                    isimler2,
                    ["hava_durumu", "web_ara"],
                    f"{klasor} anonim arayan icin hava_durumu ve web_ara aktif olmali",
                )


class TestBeklemeMuzigiEntegrasyonu(_IzoleAppTestTabani):
    """Bekleme muzigi ses dosyalari, BeklemeMuzigi sinifi ve 3 bot entegrasyon testleri."""

    def test_ses_dosyalari_ve_bekleme_muzigi_sinifi(self) -> None:
        aitel_kok = os.path.dirname(BOT_DIR)
        wav_yolu = os.path.join(aitel_kok, "bot-live", "bekleme.wav")
        mp3_arama = os.path.join(aitel_kok, "bot-arama", "bekleme.mp3")
        mp3_aranma = os.path.join(aitel_kok, "bot-aranma", "bekleme.mp3")

        self.assertTrue(os.path.isfile(wav_yolu))
        with wave.open(wav_yolu, "rb") as wf:
            self.assertEqual(wf.getframerate(), 8000)
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertGreater(wf.getnframes() / 8000.0, 10.0)

        self.assertTrue(os.path.isfile(mp3_arama))
        self.assertTrue(os.path.isfile(mp3_aranma))
        with open(mp3_arama, "rb") as f1, open(mp3_aranma, "rb") as f2:
            b1, b2 = f1.read(), f2.read()
        self.assertGreater(len(b1), 5000)
        self.assertEqual(b1, b2)

        # Gercek bekleme.wav yuklemesi
        bm_wav = BeklemeMuzigi(dosya_yolu=wav_yolu)
        self.assertEqual(bm_wav.kaynak, "wav")
        self.assertGreater(len(bm_wav.b64_paketler), 100)
        self.assertGreater(bm_wav.sure_sn, 10.0)
        for b64 in bm_wav.b64_paketler[:20]:
            self.assertEqual(len(base64.b64decode(b64)), 160)

        # Eksik dosya -> sentez yedek
        bm_sentez = BeklemeMuzigi(dosya_yolu=os.path.join(self.tmpdir.name, "olmayan.wav"))
        self.assertEqual(bm_sentez.kaynak, "sentez")
        self.assertEqual(len(bm_sentez.b64_paketler), 150)
        self.assertEqual(len(base64.b64decode(bm_sentez.b64_paketler[0])), 160)

    def test_bot_live_konusma_bitince_bekleme_baslar_ve_gemini_sesinde_clear_ile_durur(self) -> None:
        bm = BeklemeMuzigi()
        gozlenen_takipci: list[MarkTakipci] = []
        orijinal_cls = bot_app.MarkTakipci

        def _izlenen_mt():
            inst = orijinal_cls()
            gozlenen_takipci.append(inst)
            return inst

        sahte_oturum = _SahteGeminiOturumu()
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_BEKLEME_1"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(
            bot_app, "bekleme_muzigi", bm
        ), patch.object(bot_app, "MarkTakipci", side_effect=_izlenen_mt):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_BEKLEME_1",
                                "callSid": "CA_BEKLEME_1",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )

                # Konusma (6 kare) + 600 ms sessizlik (31 kare) -> bekleme muzigi ANINDA baslamali
                for i in range(6):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=16000, phase_idx=i)}})
                    )
                sessiz_payload = _ulaw_sessiz_kare()
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz_payload}}))

                # Bekleme muziginin ilk paketi idx=0 ile gelmeli ve mark_takipci.caliyor_mu False kalmali
                ilk_muzik = json.loads(ws.receive_text())
                self.assertEqual(ilk_muzik.get("event"), "media")
                self.assertEqual(ilk_muzik["media"]["payload"], bm.b64_paketler[0])
                self.assertFalse(
                    gozlenen_takipci[0].caliyor_mu,
                    "Bekleme muzigi mark_takipci.caliyor_mu degerini True yapmamali",
                )

                # Gemini gercek ses yanitini gonderir -> once clear, sonra gercek ses + mark gelmeli!
                sahte_oturum._queue.put_nowait(
                    _sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))
                )

                olaylar = []
                clear_goruldu = False
                mark_goruldu = False
                for _ in range(40):
                    msg = json.loads(ws.receive_text())
                    olaylar.append(msg)
                    if msg.get("event") == "clear":
                        clear_goruldu = True
                    if msg.get("event") == "mark":
                        mark_goruldu = True
                        break

                self.assertTrue(clear_goruldu, "Gemini ilk ses paketinden once bekleme muzigi clear ile durdurulmali")
                self.assertTrue(mark_goruldu, "Gemini sesinden sonra mark olayi gonderilmeli")
                clear_idx = next(i for i, m in enumerate(olaylar) if m.get("event") == "clear")
                mark_idx = next(i for i, m in enumerate(olaylar) if m.get("event") == "mark")
                self.assertLess(clear_idx, mark_idx)
                # clear ile mark arasinda Yanki'nin gercek ses paketi (media) olmali
                ara_olaylar = [m.get("event") for m in olaylar[clear_idx + 1 : mark_idx]]
                self.assertIn("media", ara_olaylar)

                ws.send_text(json.dumps({"event": "stop"}))

    def test_bot_live_bekleme_muzigini_arayan_normal_sesle_kesebilir(self) -> None:
        bm = BeklemeMuzigi()
        sahte_oturum = _SahteGeminiOturumu()
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_BEKLEME_2"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(bot_app, "bekleme_muzigi", bm):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_BEKLEME_2",
                                "callSid": "CA_BEKLEME_2",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )

                for i in range(6):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=16000, phase_idx=i)}})
                    )
                sessiz_payload = _ulaw_sessiz_kare()
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz_payload}}))

                # Bekleme muziginin basladigini dogrula
                muzik_msg = json.loads(ws.receive_text())
                self.assertEqual(muzik_msg.get("event"), "media")

                # Arayan yalnizca 3 kare (60 ms - normal konusma esigi, 160 ms barge-in degil!) konusur -> clear gelmeli!
                for i in range(3):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=14000, phase_idx=i)}})
                    )

                clear_geldi = False
                for _ in range(30):
                    msg = json.loads(ws.receive_text())
                    if msg.get("event") == "clear":
                        clear_geldi = True
                        break
                self.assertTrue(clear_geldi, "Arayan tekrar konusunca bekleme muzigi clear ile hemen kesilmeli")

                ws.send_text(json.dumps({"event": "stop"}))

    def test_bot_arama_ve_bot_aranma_bekleme_mp3_ve_cevap_sonuc_akisi(self) -> None:
        aitel_kok = os.path.dirname(BOT_DIR)
        for klasor in ("bot-arama", "bot-aranma"):
            bot_yolu = os.path.join(aitel_kok, klasor)
            app_yolu = os.path.join(bot_yolu, "app.py")
            mod_adi = f"_test_bekleme_{klasor.replace('-', '_')}_app"

            eski_path = list(sys.path)
            sys.path.insert(0, bot_yolu)
            try:
                with patch.dict(os.environ, {"HAKEM_OTO_BASLAT": "false"}):
                    spec = importlib.util.spec_from_file_location(mod_adi, app_yolu)
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
            finally:
                sys.path[:] = eski_path

            tc = mod.app.test_client()

            # 1) GET /bekleme.mp3 -> 200 audio/mpeg
            with tc.get("/bekleme.mp3") as r_mp3:
                self.assertEqual(r_mp3.status_code, 200, f"{klasor} /bekleme.mp3 200 donmeli")
                self.assertIn("audio/mpeg", r_mp3.mimetype)
                self.assertGreater(len(r_mp3.data), 5000)

            with patch.object(mod, "BEKLEME_MP3_YOLU", os.path.join(self.tmpdir.name, "yok.mp3")):
                self.assertEqual(tc.get("/bekleme.mp3").status_code, 404)

            # 2) POST /cevap -> Gemini bitmeden <5 ms icinde <Play>/bekleme.mp3 + <Redirect /cevap-sonuc>
            kapi = threading.Event()

            def _bekleyen_gemini(call_sid, arayan_no, soylenen):
                kapi.wait(timeout=3.0)
                return ("Harika bir soru, hemen cevaplıyorum.", "sahte-model")

            with patch.object(mod, "REHBER_YOLU", self.rehber_yolu), patch.object(
                mod, "gemini_cevap_uret", side_effect=_bekleyen_gemini
            ), patch.object(mod, "BEKLEME_MUZIK", True):
                with mod.BEKLEYEN_LOCK:
                    mod.BEKLEYEN_CEVAPLAR.clear()

                t0 = time.monotonic()
                r_cevap = tc.post(
                    "/cevap",
                    data={
                        "CallSid": "CA_BEKLE_HTTP_1",
                        "From": "+905001112233",
                        "SpeechResult": "Bugün hava nasıl?",
                    },
                )
                gecen = time.monotonic() - t0
                self.assertEqual(r_cevap.status_code, 200)
                self.assertLess(gecen, 0.5, f"{klasor} /cevap Gemini'yi beklemeden hemen donmeli")

                xml1 = ElementTree.fromstring(r_cevap.get_data(as_text=True))
                play1 = xml1.find(".//Play")
                redir1 = xml1.find("Redirect")
                self.assertIsNotNone(play1)
                self.assertEqual(play1.text, "/bekleme.mp3")
                self.assertIsNotNone(redir1)
                self.assertEqual(redir1.attrib.get("method"), "POST")

                parsed = urlparse(redir1.text)
                self.assertEqual(parsed.path, "/cevap-sonuc")
                qs = parse_qs(parsed.query)
                job_id = qs["job_id"][0]
                self.assertEqual(qs["tur"][0], "1")

                # 3) Henuz hazir degilken /cevap-sonuc?tur=1 -> tekrar /bekleme.mp3 + tur=2
                r_tur1 = tc.post(f"/cevap-sonuc?job_id={job_id}&tur=1")
                self.assertEqual(r_tur1.status_code, 200)
                xml2 = ElementTree.fromstring(r_tur1.get_data(as_text=True))
                self.assertEqual(xml2.find(".//Play").text, "/bekleme.mp3")
                self.assertIn(f"job_id={job_id}&tur=2", xml2.find("Redirect").text)

                # 4) Gemini cevabi hazir olunca /cevap-sonuc -> <Gather><Say>cevap</Say></Gather> ve job_id temizlenir
                kapi.set()
                son = time.monotonic() + 2.0
                while time.monotonic() < son:
                    with mod.BEKLEYEN_LOCK:
                        if mod.BEKLEYEN_CEVAPLAR.get(job_id, {}).get("hazir"):
                            break
                    time.sleep(0.01)

                r_hazir = tc.post(f"/cevap-sonuc?job_id={job_id}&tur=2")
                self.assertEqual(r_hazir.status_code, 200)
                metin_hazir = r_hazir.get_data(as_text=True)
                self.assertIn("Harika bir soru, hemen cevaplıyorum.", metin_hazir)
                self.assertIn("<Gather", metin_hazir)
                with mod.BEKLEYEN_LOCK:
                    self.assertNotIn(job_id, mod.BEKLEYEN_CEVAPLAR)

                # 5) Zaman asimi (tur >= 6) ve /durum temizligi
                with mod.BEKLEYEN_LOCK:
                    mod.BEKLEYEN_CEVAPLAR["job_timeout"] = {
                        "call_sid": "CA_TIMEOUT",
                        "etiket": "test",
                        "hazir": False,
                        "cevap": "",
                        "model": "",
                        "baslangic_ts": time.time(),
                    }
                    mod.BEKLEYEN_CEVAPLAR["job_durum"] = {
                        "call_sid": "CA_DURUM_CLEAN",
                        "etiket": "test",
                        "hazir": False,
                        "cevap": "",
                        "model": "",
                        "baslangic_ts": time.time(),
                    }
                    mod.BEKLEYEN_CEVAPLAR["job_stale"] = {
                        "call_sid": "CA_OTHER",
                        "etiket": "test",
                        "hazir": False,
                        "cevap": "",
                        "model": "",
                        "baslangic_ts": time.time() - 400.0,
                    }

                r_to = tc.post("/cevap-sonuc?job_id=job_timeout&tur=6")
                self.assertEqual(r_to.status_code, 200)
                self.assertIn("<Gather", r_to.get_data(as_text=True))
                with mod.BEKLEYEN_LOCK:
                    self.assertNotIn("job_timeout", mod.BEKLEYEN_CEVAPLAR)

                r_durum = tc.post("/durum", data={"CallSid": "CA_DURUM_CLEAN", "CallStatus": "completed"})
                self.assertEqual(r_durum.status_code, 204)
                with mod.BEKLEYEN_LOCK:
                    self.assertNotIn("job_durum", mod.BEKLEYEN_CEVAPLAR)
                    self.assertNotIn("job_stale", mod.BEKLEYEN_CEVAPLAR)


class TestSesKararliligiVeKonsolUI(_IzoleAppTestTabani):
    """Tek-byte tasima, dinamik MIME hizi, yeni nesil model sirasi ve temiz konsol UI testleri."""

    def test_mime_rate_coz_ve_tek_byte_tasima_ile_dinamik_hz(self) -> None:
        self.assertEqual(mime_rate_coz("audio/pcm;rate=24000"), 24000)
        self.assertEqual(mime_rate_coz("audio/pcm; rate=16000"), 16000)
        self.assertEqual(mime_rate_coz("AUDIO/PCM; RATE=8000"), 8000)
        self.assertEqual(mime_rate_coz("audio/pcm;rate=999999"), 48000)
        self.assertEqual(mime_rate_coz("audio/pcm;rate=100"), 8000)
        self.assertEqual(mime_rate_coz(None, 24000), 24000)
        self.assertEqual(mime_rate_coz("audio/pcm", 24000), 24000)

        # Tek-byte sinirindan bolunen 16-bit PCM akisi bolunmemis akisla BIT-BIREBIR ayni u-law uretmeli
        tam_pcm = _pcm24k_ses_parcasi(ms=60, freq_hz=440.0, amp=9000)
        referans_ulaw, _ = gemini_pcm24k_to_twilio_ulaw(tam_pcm, None, kaynak_hz=24000)

        parca1 = tam_pcm[:333]   # tek byte uzunluk!
        parca2 = tam_pcm[333:998]  # yine tek byte siniri!
        parca3 = tam_pcm[998:]
        u1, st = gemini_pcm24k_to_twilio_ulaw(parca1, None, kaynak_hz=24000)
        u2, st = gemini_pcm24k_to_twilio_ulaw(parca2, st, kaynak_hz=24000)
        u3, st = gemini_pcm24k_to_twilio_ulaw(parca3, st, kaynak_hz=24000)
        self.assertEqual(u1 + u2 + u3, referans_ulaw, "Tek-byte tasima bit-birebir ses hizasini korumali")

        # Akis ortasinda kaynak_hz degisimi (24k -> 16k -> 8k) temizce calismali
        u16, st16 = gemini_pcm24k_to_twilio_ulaw(_pcm24k_ses_parcasi(ms=20), st, kaynak_hz=16000)
        self.assertGreater(len(u16), 0)
        self.assertEqual(st16["hz"], 16000)
        u8, st8 = gemini_pcm24k_to_twilio_ulaw(b"\x10\x20" * 160, st16, kaynak_hz=8000)
        self.assertEqual(len(u8), 160)
        self.assertEqual(st8["hz"], 8000)

    def test_live_model_onceligi_ve_audio_mime_rate_entegrasyonu(self) -> None:
        self.assertEqual(
            bot_app._VARSAYILAN_LIVE_MODELLER,
            [
                "gemini-4-live",
                "gemini-3.8-live",
                "gemini-2.5-flash-native-audio-preview-12-2025",
                "gemini-2.5-flash-native-audio-latest",
            ],
        )
        self.assertEqual(
            bot_app.LIVE_MODEL_LISTESI[0],
            bot_app._VARSAYILAN_LIVE_MODELLER[0],
        )

        # 16kHz mime_type ve <noise> transkripti ile E2E ses + temiz konsol testi
        pcm16 = struct.pack("<320h", *([4000, -4000] * 160))
        mesajlar = [
            SimpleNamespace(
                tool_call=None,
                server_content=SimpleNamespace(
                    input_transcription=SimpleNamespace(text="<noise>   "),
                    output_transcription=None,
                    interrupted=False,
                    model_turn=None,
                    turn_complete=False,
                    generation_complete=False,
                ),
            ),
            SimpleNamespace(
                tool_call=None,
                server_content=SimpleNamespace(
                    input_transcription=SimpleNamespace(text="Merhaba <noise> Yanki"),
                    output_transcription=SimpleNamespace(text="Selam Ornek!"),
                    interrupted=False,
                    model_turn=SimpleNamespace(
                        parts=[
                            SimpleNamespace(
                                inline_data=SimpleNamespace(
                                    data=pcm16,
                                    mime_type="audio/pcm;rate=16000",
                                )
                            )
                        ]
                    ),
                    turn_complete=True,
                    generation_complete=True,
                ),
            ),
        ]
        sahte_oturum = _SahteGeminiOturumu(gelen_mesajlar=mesajlar)
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_UI_1"}
        )

        buf = io.StringIO()
        with patch.object(bot_app, "genai_client", sahte_genai), contextlib.redirect_stdout(buf):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_UI_1",
                                "callSid": "CA_UI_1",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )
                media_boyutu = 0
                for _ in range(10):
                    msg = json.loads(ws.receive_text())
                    if msg.get("event") == "media":
                        media_boyutu += len(base64.b64decode(msg["media"]["payload"]))
                    if msg.get("event") == "mark":
                        break
                ws.send_text(json.dumps({"event": "stop"}))

        # 320 sample @ 16kHz -> ~160 sample @ 8kHz u-law (24kHz sanilsaydi ~106 sample olurdu!)
        self.assertGreaterEqual(media_boyutu, 150)
        self.assertEqual(
            sahte_genai.baglanti_kayitlari[0]["model"],
            bot_app.LIVE_MODEL_LISTESI[0],
        )
        cfg = sahte_genai.baglanti_kayitlari[0]["config"]
        self.assertAlmostEqual(cfg.temperature, 0.7, places=2)
        self.assertIsNotNone(cfg.context_window_compression)
        self.assertEqual(cfg.context_window_compression.trigger_tokens, 12000)
        self.assertEqual(cfg.context_window_compression.sliding_window.target_tokens, 8000)
        cikti = buf.getvalue()
        self.assertNotIn("\x1b[", cikti, "TTY olmayan ciktida ham ANSI kodu sizmamali")
        self.assertNotIn("<noise>", cikti)
        self.assertIn("Merhaba Yanki", cikti)
        self.assertIn("Selam Ornek!", cikti)

    def test_el_sikisma_sonrasi_1011_kota_failover(self) -> None:
        """Ilk model live.connect acildiktan sonra ses uretmeden 1011 verirse sonraki calisan modele gecmeli."""

        class _HataVerenOturum(_SahteGeminiOturumu):
            async def receive(self):
                raise RuntimeError("APIError: 1011 None. You exceeded your current quota")
                yield  # pragma: no cover

        oturumlar = [
            _HataVerenOturum(),
            _SahteGeminiOturumu(
                gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
            ),
        ]
        idx = {"n": 0}

        def _fabrika():
            s = oturumlar[idx["n"]]
            idx["n"] += 1
            return s

        sahte_genai = _SahteGenaiClient(_fabrika)
        stream_token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_FAILOVER_1"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_FAILOVER_1",
                                "callSid": "CA_FAILOVER_1",
                                "customParameters": {"stream_token": stream_token},
                            },
                        }
                    )
                )
                mark_geldi = False
                for _ in range(15):
                    msg = json.loads(ws.receive_text())
                    if msg.get("event") == "mark":
                        mark_geldi = True
                        break
                self.assertTrue(mark_geldi, "Ikinci model devreye girip ses + mark gondermeli")
                ws.send_text(json.dumps({"event": "stop"}))

        denenen_modeller = [k["model"] for k in sahte_genai.baglanti_kayitlari]
        self.assertEqual(denenen_modeller, bot_app.LIVE_MODEL_LISTESI[:2])

    def test_konsol_ui_non_tty_duz_metin_ve_gurultu_filtreleme(self) -> None:
        self.assertEqual(konsol_ui.kisa_ad("Ornek Kullanici-+905001112233", "+905001112233"), "Ornek")
        self.assertEqual(konsol_ui.kisa_ad("", "+905001112233"), "...2233")
        self.assertEqual(konsol_ui.gurultu_temizle("<noise>  [noise] "), "")
        self.assertEqual(konsol_ui.gurultu_temizle("Selam <noise> dunya"), "Selam dunya")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            konsol_ui.baslangic_paneli(
                port=6931,
                public_url="https://test.yanki.example",
                ses="Aoede",
                mod="akisli",
                sessizlik_ms=600,
                muzik_bilgi="Acik (wav, 15.3 sn)",
                modeller=["gemini-4-live", "gemini-3.8-live"],
                sifre_notu="ARA_SIFRE aktif (32 karakter)",
            )
            konsol_ui.arama_basladi("Ornek Kullanici", "+905001112233", "inbound", "gemini-4-live", True, 1)
            yazici = konsol_ui.CanliSohbetYazici("Ornek Kullanici", "+905001112233")
            yazici.yaz_arayan("<noise>")
            self.assertIsNone(yazici.aktif_konusan, "Sadece <noise> iceren parca bos satir acmamali")
            yazici.yaz_arayan("Nasilsin ")
            yazici.yaz_arayan("Yanki?")
            yazici.yaz_yanki("Harikayim Ornek!")
            yazici.olay("Arac", "hava_durumu -> 18 derece")
            yazici.satir_kapat()
            konsol_ui.arama_bitti("Ornek Kullanici", "+905001112233", sure_sn=12.3, maliyet_usd=0.25, durum="completed")

        cikti = buf.getvalue()
        self.assertNotIn("\x1b[", cikti)
        self.assertNotIn("<noise>", cikti)
        self.assertIn("Ornek : Nasilsin Yanki?", cikti)
        self.assertIn("Yanki : Harikayim Ornek!", cikti)
        self.assertIn("* [Arac] hava_durumu -> 18 derece", cikti)


class TestPanelVeCanliAyarlar(_IzoleAppTestTabani):
    """Tek pencereli panel (panel.py / panel.ps1), politika yonetimi ve canli ayar API testleri."""

    def test_guvenlik_izinli_ekle_cikar_ve_politika_getir(self) -> None:
        self.assertFalse(self.koruma.izinli_ekle("12345"))  # <7 rakam reddi
        self.assertFalse(self.koruma.izinli_ekle("+905001112233"))  # zaten mevcut
        self.assertTrue(self.koruma.izinli_ekle("+905441112233"))
        self.assertFalse(self.koruma.izinli_ekle("05441112233"))  # son 10 rakam tekillestirme

        pol = self.koruma.politika_getir()
        self.assertIn("+905441112233", pol["izinli_numaralar"])
        self.assertTrue(self.koruma.izinli_cikar("05441112233"))
        self.assertFalse(self.koruma.izinli_cikar("+905441112233"))

        # Env + dosya birlesimi tekillestirilmis donmeli
        env_koruma = DisAramaKoruma(
            politika_yolu=self.politika_yolu,
            durum_yolu=self.durum_yolu,
            izinli_numaralar_env="+905001112233,+905551234567",
            ret_listesi_env="+905559990000",
        )
        pol_env = env_koruma.politika_getir()
        self.assertIn("+905551234567", pol_env["izinli_numaralar"])
        self.assertIn("+905559990000", pol_env["ret_listesi"])
        # +905001112233 tek kopya olmali
        self.assertEqual(
            sum(1 for n in pol_env["izinli_numaralar"] if "5001112233" in n),
            1,
        )

    def test_canli_ayarlar_rehber_ve_olay_kancalari(self) -> None:
        eski_ayarlar = bot_app.ayarlari_getir()
        self.addCleanup(lambda: bot_app.ayarlari_guncelle(
            LIVE_VOICE=eski_ayarlar["LIVE_VOICE"],
            LIVE_MODEL="",
            BEKLEME_MUZIK=eski_ayarlar["BEKLEME_MUZIK"],
            SES_FILTRE=eski_ayarlar["SES_FILTRE"],
            TOKEN_TASARRUF_MODU=eski_ayarlar["TOKEN_TASARRUF_MODU"],
            GONDERIM_MODU=eski_ayarlar["GONDERIM_MODU"],
            SESSIZLIK_MS=eski_ayarlar["SESSIZLIK_MS"],
            KONUSMA_ESIK_RMS=eski_ayarlar["KONUSMA_ESIK_RMS"],
            VARSAYILAN_NUMARA=eski_ayarlar["VARSAYILAN_NUMARA"],
        ))
        self.addCleanup(lambda: bot_app.olay_dinleyici_ayarla(None))

        guncel = bot_app.ayarlari_guncelle(
            LIVE_VOICE="Puck",
            LIVE_MODEL="gemini-2.5-flash-native-audio-latest",
            BEKLEME_MUZIK=False,
            GONDERIM_MODU="toplu",
            SESSIZLIK_MS=750,
            KONUSMA_ESIK_RMS=520,
            VARSAYILAN_NUMARA="+905004445566",
        )
        self.assertEqual(guncel["LIVE_VOICE"], "Puck")
        self.assertEqual(guncel["LIVE_MODEL"], "gemini-2.5-flash-native-audio-latest")
        self.assertEqual(guncel["LIVE_MODEL_LISTESI"][0], "gemini-2.5-flash-native-audio-latest")
        self.assertFalse(guncel["BEKLEME_MUZIK"])
        self.assertEqual(guncel["GONDERIM_MODU"], "toplu")
        self.assertEqual(guncel["SESSIZLIK_MS"], 750)
        self.assertEqual(guncel["KONUSMA_ESIK_RMS"], 520)
        self.assertEqual(guncel["VARSAYILAN_NUMARA"], "+905004445566")

        # Bos LIVE_MODEL varsayilan siraya doner
        varsayilan = bot_app.ayarlari_guncelle(LIVE_MODEL="")
        self.assertEqual(varsayilan["LIVE_MODEL_LISTESI"], list(bot_app._VARSAYILAN_LIVE_MODELLER))

        # Rehber listele ve kaydet (mevcut notlari korur)
        kisiler = bot_app.rehber_listele()
        self.assertEqual(len(kisiler), 1)
        self.assertEqual(kisiler[0]["isim"], "Ornek Kullanici")
        kayit = bot_app.rehber_kisi_kaydet("+905001112233", "Ornek", "Enerjik")
        self.assertEqual(kayit["isim"], "Ornek")
        self.assertEqual(kayit["ton"], "Enerjik")
        self.assertEqual(kayit["notlar"], ["Yazilim gelistirici"])

        # /beni-ara -> /durum (ringing -> in-progress -> completed) olay kancasi
        olaylar: list[tuple[str, dict]] = []
        bot_app.olay_dinleyici_ayarla(lambda tur, veri: olaylar.append((tur, veri)))

        tw_kayitlari: list[dict] = []

        class _SahteTw:
            def __init__(self, sid, tok):
                self.calls = SimpleNamespace(create=self._create)

            def _create(self, **kwargs):
                tw_kayitlari.append(kwargs)
                return SimpleNamespace(sid="CA_HOOK_1")

        with patch.object(bot_app, "TwilioClient", _SahteTw):
            r = self.client.post(
                "/beni-ara",
                data={"sifre": TEST_STRONG_PASSWORD, "numara": "+905001112233"},
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                tw_kayitlari[0]["status_callback_event"],
                ["initiated", "ringing", "answered", "completed"],
            )

        for durum_str, ek in (
            ("ringing", {}),
            ("in-progress", {}),
            ("completed", {"CallDuration": "70"}),
        ):
            form = {"CallSid": "CA_HOOK_1", "CallStatus": durum_str, **ek}
            imza = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/durum", form)
            rd = self.client.post("/durum", data=form, headers={"X-Twilio-Signature": imza})
            self.assertEqual(rd.status_code, 204)

        self.assertEqual([t for t, _ in olaylar], ["arama_baslatildi", "caliyor", "acildi", "bitti"])
        self.assertEqual(olaylar[1][1]["isim"], "Ornek")
        self.assertEqual(olaylar[3][1]["sure_sn"], 70)

    def test_panel_yardimcilari_ve_canli_arama_izle(self) -> None:
        self.assertEqual(bot_panel.numara_duzenle("0500 111 22 33"), "+905001112233")
        self.assertEqual(bot_panel.numara_duzenle("500-111-2233"), "+905001112233")
        self.assertEqual(bot_panel.numara_duzenle("905001112233"), "+905001112233")
        self.assertEqual(bot_panel.numara_duzenle("00905001112233"), "+905001112233")
        self.assertEqual(bot_panel.numara_duzenle("+905001112233"), "+905001112233")
        self.assertEqual(bot_panel.numara_duzenle(""), "")

        baslik = bot_panel.ozet_baslik_metni(
            bot_app.ayarlari_getir(),
            self.koruma.durum_ozeti(),
            port=6931,
        )
        self.assertNotIn("\x1b[", baslik)
        self.assertIn("6931", baslik)
        self.assertIn("YANKI LIVE", baslik)

        # canli_arama_izle: arka plandan caliyor -> acildi -> bitti olaylari gelince temizce sonlanir
        def _olaylari_tetikle():
            time.sleep(0.05)
            bot_app._olay_bildir("caliyor", call_sid="CA_P1", numara="+905001112233", isim="Ornek")
            time.sleep(0.03)
            bot_app._olay_bildir("acildi", call_sid="CA_P1", numara="+905001112233", isim="Ornek")
            time.sleep(0.03)
            bot_app._olay_bildir(
                "bitti",
                call_sid="CA_P1",
                numara="+905001112233",
                isim="Ornek",
                durum="completed",
                sure_sn=25,
                maliyet_usd=0.25,
            )

        t = threading.Thread(target=_olaylari_tetikle, daemon=True)
        t.start()
        izleme = bot_panel.canli_arama_izle(
            bot_app,
            hedef_numara="+905001112233",
            hedef_isim="Ornek",
            bekleme_sn=2.0,
            giden_arama=True,
        )
        t.join(timeout=1.0)
        self.assertEqual(izleme["olaylar"], ["caliyor", "acildi", "bitti"])
        self.assertEqual(izleme["durum"], "completed")
        self.assertEqual(izleme["sure_sn"], 25)
        self.assertIsNone(bot_app.OLAY_DINLEYICI)


class TestSozKesmeModlari(_IzoleAppTestTabani):
    """Akilli esik tabanli siraya alma / soz kesme (akilli, siraya_al, kes, yoksay) E2E ve ayar testleri."""

    @staticmethod
    def _bekle_kosul(pred, timeout: float = 2.0) -> bool:
        son = time.monotonic() + timeout
        while time.monotonic() < son:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def _ws_baslat_ve_mark_bekle(self, ws, stream_sid: str, call_sid: str, token: str) -> str:
        ws.send_text(
            json.dumps(
                {
                    "event": "start",
                    "start": {
                        "streamSid": stream_sid,
                        "callSid": call_sid,
                        "customParameters": {"stream_token": token},
                    },
                }
            )
        )
        for _ in range(15):
            msg = json.loads(ws.receive_text())
            if msg.get("event") == "mark":
                return msg["mark"]["name"]
        self.fail("Sunucu turn_complete sonrasi Twilio'ya mark gondermedi")

    def test_ayarlari_getir_ve_guncelle_soz_kesme(self) -> None:
        eski = bot_app.ayarlari_getir()
        self.addCleanup(
            lambda: bot_app.ayarlari_guncelle(
                SOZ_KESME_MODU=eski["SOZ_KESME_MODU"],
                SOZ_KESME_SURE_MS=eski["SOZ_KESME_SURE_MS"],
            )
        )

        self.assertEqual(eski["SOZ_KESME_MODU"], "akilli")
        self.assertEqual(eski["SOZ_KESME_SURE_MS"], 1400)

        for mod in ("siraya_al", "kes", "yoksay", "akilli"):
            g = bot_app.ayarlari_guncelle(SOZ_KESME_MODU=mod)
            self.assertEqual(g["SOZ_KESME_MODU"], mod)
            self.assertEqual(os.environ.get("SOZ_KESME_MODU"), mod)

        # Gecersiz mod -> "akilli" fallback, <200 ms -> 200 clamp
        g_clamped = bot_app.ayarlari_guncelle(SOZ_KESME_MODU="gecersiz_mod", SOZ_KESME_SURE_MS=50)
        self.assertEqual(g_clamped["SOZ_KESME_MODU"], "akilli")
        self.assertEqual(g_clamped["SOZ_KESME_SURE_MS"], 200)
        self.assertEqual(os.environ.get("SOZ_KESME_SURE_MS"), "200")

        # Panel basligi Soz Kesme mod ve ms bilgisini gostermeli
        baslik = bot_panel.ozet_baslik_metni(
            bot_app.ayarlari_guncelle(SOZ_KESME_MODU="akilli", SOZ_KESME_SURE_MS=1400),
            self.koruma.durum_ozeti(),
            port=6931,
        )
        self.assertIn("akilli (1400ms)", baslik)
        self.assertNotIn("\x1b[", baslik)

    def test_e2e_akilli_kisa_ekleme_siraya_alinir_ve_mark_sonrasi_gonderilir(self) -> None:
        """akilli (1400ms): Yanki konusurken <=1400ms kisa eklemede clear/activity_start yok; mark gelince kuyruk bosalir."""
        sahte_oturum = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_SK_KISA"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(
            bot_app, "BEKLEME_MUZIK", False
        ):
            with self.client.websocket_connect("/media-stream") as ws:
                mark_adi = self._ws_baslat_ve_mark_bekle(ws, "MZ_SK_KISA", "CA_SK_KISA", token)

                # Mark henuz yansitilmadan kisa ekleme: 20 kare konusma (400 ms <= 1400 ms) + 31 kare sessizlik (600 ms)
                for i in range(20):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                sessiz = _ulaw_sessiz_kare()
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))

                time.sleep(0.1)
                # Yanki hala caliyor -> Google'a activity_start/ses gitmemis olmali!
                self.assertEqual(
                    len(sahte_oturum.realtime_inputs),
                    0,
                    "akilli modda kisa ekleme siraya alinmali, Yanki bitmeden Gemini'ye gitmemeli",
                )

                # Twilio oynatmanin bittigini mark ile bildirir -> kuyruktaki ses hemen gonderilmeli!
                ws.send_text(
                    json.dumps(
                        {"event": "mark", "streamSid": "MZ_SK_KISA", "mark": {"name": mark_adi}}
                    )
                )
                self.assertTrue(
                    self._bekle_kosul(
                        lambda: any("activity_start" in x for x in sahte_oturum.realtime_inputs)
                        and any("audio" in x for x in sahte_oturum.realtime_inputs)
                        and any("activity_end" in x for x in sahte_oturum.realtime_inputs)
                    ),
                    "Twilio mark gelince siraya alinan kisa ekleme activity_start + audio + activity_end ile gonderilmeli",
                )

                # 2. tur sesi yollayip yanki-tur-2 mark'ina kadar hicbir 'clear' gelmedigini kara-kutu dogrula
                sahte_oturum._queue.put_nowait(
                    _sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=60))
                )
                kalan_olaylar = []
                for _ in range(15):
                    msg = json.loads(ws.receive_text())
                    kalan_olaylar.append(msg)
                    if msg.get("event") == "mark":
                        break
                self.assertNotIn(
                    "clear",
                    [m.get("event") for m in kalan_olaylar],
                    "akilli kisa eklemede Twilio'ya clear gonderilmemeli",
                )
                ws.send_text(json.dumps({"event": "stop"}))

    def test_e2e_akilli_uzun_soz_kesme_clear_ve_baslangic_sesi_koruma(self) -> None:
        """akilli (1400ms): Yanki konusurken >1400ms konusma clear atar ve baslangic/pre-roll sesini tam gonderir."""
        sahte_oturum = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        sahte_genai = _SahteGenaiClient(lambda: sahte_oturum)
        token = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_SK_UZUN"}
        )

        with patch.object(bot_app, "genai_client", sahte_genai), patch.object(
            bot_app, "BEKLEME_MUZIK", False
        ):
            with self.client.websocket_connect("/media-stream") as ws:
                self._ws_baslat_ve_mark_bekle(ws, "MZ_SK_UZUN", "CA_SK_UZUN", token)

                # 3 kare pre-roll + 75 kare kesintisiz konusma (1500 ms > 1400 ms esigi)
                sessiz = _ulaw_sessiz_kare()
                for _ in range(3):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                for i in range(75):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )

                clear_msg = json.loads(ws.receive_text())
                self.assertEqual(clear_msg.get("event"), "clear")
                self.assertEqual(clear_msg.get("streamSid"), "MZ_SK_UZUN")

                self.assertTrue(
                    self._bekle_kosul(
                        lambda: any("activity_start" in x for x in sahte_oturum.realtime_inputs)
                        and sum(len(x["audio"].data) for x in sahte_oturum.realtime_inputs if "audio" in x) >= 44000
                    ),
                    "Esik asildiginda activity_start ile birlikte baslangic ve pre-roll sesi tam korunarak gonderilmeli",
                )
                ws.send_text(json.dumps({"event": "stop"}))

    def test_e2e_siraya_al_yoksay_ve_kes_modlari(self) -> None:
        """siraya_al (>1400ms bile clear yok, mark ile bosalir), yoksay (sifir cagri), kes (160ms aninda clear)."""
        sessiz = _ulaw_sessiz_kare()

        # 1) siraya_al: 80 kare (1600 ms > 1400 ms) konusmada bile clear YOK, mark gelince kuyruk bosalir
        oturum_sira = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        genai_sira = _SahteGenaiClient(lambda: oturum_sira)
        tok_sira = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_SK_SIRA"}
        )
        with patch.object(bot_app, "genai_client", genai_sira), patch.object(
            bot_app, "SOZ_KESME_MODU", "siraya_al"
        ), patch.object(bot_app, "BEKLEME_MUZIK", False):
            with self.client.websocket_connect("/media-stream") as ws:
                mark_sira = self._ws_baslat_ve_mark_bekle(ws, "MZ_SK_SIRA", "CA_SK_SIRA", tok_sira)
                for i in range(80):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                time.sleep(0.1)
                self.assertEqual(len(oturum_sira.realtime_inputs), 0)

                ws.send_text(
                    json.dumps({"event": "mark", "streamSid": "MZ_SK_SIRA", "mark": {"name": mark_sira}})
                )
                self.assertTrue(
                    self._bekle_kosul(lambda: any("activity_end" in x for x in oturum_sira.realtime_inputs)),
                    "siraya_al modunda mark sonrasi kuyruktaki uzun ses gonderilmeli",
                )
                oturum_sira._queue.put_nowait(
                    _sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=60))
                )
                kalan = []
                for _ in range(15):
                    msg = json.loads(ws.receive_text())
                    kalan.append(msg)
                    if msg.get("event") == "mark":
                        break
                self.assertNotIn("clear", [m.get("event") for m in kalan])
                ws.send_text(json.dumps({"event": "stop"}))

        # 2) yoksay: Yanki konusurken 80 kare konusma tamamen yoksayilir (mark sonrasi da 0 cagri)
        oturum_yoksay = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        genai_yoksay = _SahteGenaiClient(lambda: oturum_yoksay)
        tok_yoksay = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_SK_YOKSAY"}
        )
        with patch.object(bot_app, "genai_client", genai_yoksay), patch.object(
            bot_app, "SOZ_KESME_MODU", "yoksay"
        ), patch.object(bot_app, "BEKLEME_MUZIK", False):
            with self.client.websocket_connect("/media-stream") as ws:
                mark_y = self._ws_baslat_ve_mark_bekle(ws, "MZ_SK_YOKSAY", "CA_SK_YOKSAY", tok_yoksay)
                for i in range(80):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                ws.send_text(
                    json.dumps({"event": "mark", "streamSid": "MZ_SK_YOKSAY", "mark": {"name": mark_y}})
                )
                ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                time.sleep(0.1)
                self.assertEqual(len(oturum_yoksay.realtime_inputs), 0)
                ws.send_text(json.dumps({"event": "stop"}))

        # 3) kes: 10 kare (200 ms >= 160 ms) aninda clear + activity_start
        oturum_kes = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        genai_kes = _SahteGenaiClient(lambda: oturum_kes)
        tok_kes = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_SK_KES"}
        )
        with patch.object(bot_app, "genai_client", genai_kes), patch.object(
            bot_app, "SOZ_KESME_MODU", "kes"
        ), patch.object(bot_app, "BEKLEME_MUZIK", False):
            with self.client.websocket_connect("/media-stream") as ws:
                self._ws_baslat_ve_mark_bekle(ws, "MZ_SK_KES", "CA_SK_KES", tok_kes)
                for i in range(10):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                clear_msg = json.loads(ws.receive_text())
                self.assertEqual(clear_msg.get("event"), "clear")
                self.assertTrue(
                    self._bekle_kosul(lambda: any("activity_start" in x for x in oturum_kes.realtime_inputs))
                )
                ws.send_text(json.dumps({"event": "stop"}))


class TestCaldirAraVeLokalHakem(_IzoleAppTestTabani):
    """bot-live POST /caldir-ara, YerelSTT + AnlamHakemi E2E ve canli ayar testleri."""

    @staticmethod
    def _bekle_kosul(pred, timeout: float = 2.0) -> bool:
        son = time.monotonic() + timeout
        while time.monotonic() < son:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def _ws_baslat_ve_mark_bekle(self, ws, stream_sid: str, call_sid: str, token: str) -> str:
        ws.send_text(
            json.dumps(
                {
                    "event": "start",
                    "start": {
                        "streamSid": stream_sid,
                        "callSid": call_sid,
                        "customParameters": {"stream_token": token},
                    },
                }
            )
        )
        for _ in range(15):
            msg = json.loads(ws.receive_text())
            if msg.get("event") == "mark":
                return msg["mark"]["name"]
        self.fail("Sunucu turn_complete sonrasi Twilio'ya mark gondermedi")

    def test_caldir_ara_imza_reject_izin_dnc_dedupe_ve_kapali(self) -> None:
        cagrilar: list[dict] = []
        olaylar: list[tuple[str, dict]] = []
        bot_app.olay_dinleyici_ayarla(lambda tur, veri: olaylar.append((tur, veri)))
        self.addCleanup(lambda: bot_app.olay_dinleyici_ayarla(None))

        class _SahteTw:
            def __init__(self, sid, tok):
                self.calls = SimpleNamespace(create=self._create)

            def _create(self, **kwargs):
                cagrilar.append(kwargs)
                return SimpleNamespace(sid=f"CA_CB_{len(cagrilar)}")

        form_izinli = {"From": "+905001112233", "Direction": "inbound", "CallSid": "CA_IN_1"}
        imza_izinli = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/caldir-ara", form_izinli)

        # 1) Eksik / gecersiz imza -> 403
        self.assertEqual(self.client.post("/caldir-ara", data=form_izinli).status_code, 403)
        self.assertEqual(
            self.client.post("/caldir-ara", data=form_izinli, headers={"X-Twilio-Signature": "bad"}).status_code,
            403,
        )

        with patch.object(bot_app, "TwilioClient", _SahteTw):
            # 2) CALDIR_ARA_AKTIF=False -> <Reject reason="busy" /> ve 0 arama
            with patch.object(bot_app, "CALDIR_ARA_AKTIF", False):
                r_kapali = self.client.post(
                    "/caldir-ara", data=form_izinli, headers={"X-Twilio-Signature": imza_izinli}
                )
                self.assertEqual(r_kapali.status_code, 200)
                self.assertIn('<Reject reason="busy"', r_kapali.text)
                time.sleep(0.1)
                self.assertEqual(len(cagrilar), 0)

            # 3) Izinsiz numara -> <Reject reason="busy" /> ve 0 arama
            form_yabanci = {"From": "+905559998877", "Direction": "inbound", "CallSid": "CA_IN_2"}
            imza_yabanci = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/caldir-ara", form_yabanci)
            r_yabanci = self.client.post(
                "/caldir-ara", data=form_yabanci, headers={"X-Twilio-Signature": imza_yabanci}
            )
            self.assertEqual(r_yabanci.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_yabanci.text)
            time.sleep(0.1)
            self.assertEqual(len(cagrilar), 0)

            # 4) DNC (ret_listesi) numarasi allowlist'te olsa bile 0 arama
            self.koruma.ret_ekle("+905004445566")
            form_dnc = {"From": "+905004445566", "Direction": "inbound", "CallSid": "CA_IN_3"}
            imza_dnc = _twilio_imza_uret(f"{TEST_PUBLIC_URL}/caldir-ara", form_dnc)
            r_dnc = self.client.post(
                "/caldir-ara", data=form_dnc, headers={"X-Twilio-Signature": imza_dnc}
            )
            self.assertEqual(r_dnc.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_dnc.text)
            time.sleep(0.1)
            self.assertEqual(len(cagrilar), 0)

            # 5) Aktif / bekleyen dedupe -> AKTIF_ARAMALAR icindeyse 0 yeni arama
            with bot_app.AKTIF_ARAMALAR_LOCK:
                bot_app.AKTIF_ARAMALAR["CA_EXISTING"] = ("Ornek", "+905001112233")
            r_aktif = self.client.post(
                "/caldir-ara", data=form_izinli, headers={"X-Twilio-Signature": imza_izinli}
            )
            self.assertEqual(r_aktif.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_aktif.text)
            time.sleep(0.1)
            self.assertEqual(len(cagrilar), 0)
            with bot_app.AKTIF_ARAMALAR_LOCK:
                bot_app.AKTIF_ARAMALAR.clear()

            # 6) Gecerli izinli numara -> aninda <Reject reason="busy" /> ve 0.05s sonra TEK geri arama
            r_ok = self.client.post(
                "/caldir-ara", data=form_izinli, headers={"X-Twilio-Signature": imza_izinli}
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertIn('<Reject reason="busy"', r_ok.text)
            # Hemen ardindan 2. caldirma -> bekleyen/aktif dedupe ile engellenmeli
            r_dup = self.client.post(
                "/caldir-ara", data=form_izinli, headers={"X-Twilio-Signature": imza_izinli}
            )
            self.assertEqual(r_dup.status_code, 200)

            self.assertTrue(self._bekle_kosul(lambda: len(cagrilar) == 1, timeout=1.5))
            time.sleep(0.12)
            self.assertEqual(len(cagrilar), 1, "Ayni numaraya yalnizca tek geri arama yapilmali")
            self.assertEqual(cagrilar[0]["to"], "+905001112233")
            self.assertEqual(cagrilar[0]["url"], f"{TEST_PUBLIC_URL}/voice")
            self.assertEqual(cagrilar[0]["status_callback"], f"{TEST_PUBLIC_URL}/durum")
            self.assertEqual(
                cagrilar[0]["status_callback_event"],
                ["initiated", "ringing", "answered", "completed"],
            )
            self.assertTrue(any(t == "araniyor" for t, _ in olaylar))

    def test_birlestirme_canli_ayarlar_ve_panel_baslik(self) -> None:
        eski = bot_app.ayarlari_getir()
        self.addCleanup(
            lambda: bot_app.ayarlari_guncelle(
                CALDIR_ARA_AKTIF=eski["CALDIR_ARA_AKTIF"],
                GERI_ARAMA_GECIKME_SN=eski["GERI_ARAMA_GECIKME_SN"],
                LIVE_ANLAM_HAKEMI=eski["LIVE_ANLAM_HAKEMI"],
            )
        )

        # _onceki_ve_yeniyi_birlestir: 200ms (6400 B) sessizlik boslugu + soldan 2-byte hizali kesim
        onceki = b"\x01\x02" * 5000
        yeni = b"\x03\x04" * 2000
        self.assertEqual(bot_app._onceki_ve_yeniyi_birlestir(b"", yeni), yeni)
        birlesik = bot_app._onceki_ve_yeniyi_birlestir(onceki, yeni)
        self.assertEqual(len(birlesik), len(onceki) + 6400 + len(yeni))
        self.assertEqual(birlesik[len(onceki) : len(onceki) + 6400], b"\x00" * 6400)
        self.assertTrue(birlesik.endswith(yeni))

        kesik = bot_app._onceki_ve_yeniyi_birlestir(onceki, yeni, max_byte=5001)
        self.assertEqual(len(kesik) % 2, 0)
        self.assertTrue(kesik.endswith(yeni))

        # ayarlari_guncelle clamp ve panel baslik gorunumu
        g1 = bot_app.ayarlari_guncelle(
            CALDIR_ARA_AKTIF=False,
            GERI_ARAMA_GECIKME_SN=0.001,
            LIVE_ANLAM_HAKEMI=True,
        )
        self.assertFalse(g1["CALDIR_ARA_AKTIF"])
        self.assertAlmostEqual(g1["GERI_ARAMA_GECIKME_SN"], 0.05, places=3)
        self.assertTrue(g1["LIVE_ANLAM_HAKEMI"])

        g2 = bot_app.ayarlari_guncelle(
            CALDIR_ARA_AKTIF=True,
            GERI_ARAMA_GECIKME_SN=99.0,
            LIVE_ANLAM_HAKEMI=True,
        )
        self.assertAlmostEqual(g2["GERI_ARAMA_GECIKME_SN"], 15.0, places=2)
        baslik = bot_panel.ozet_baslik_metni(g2, self.koruma.durum_ozeti(), port=6931)
        self.assertIn("Hakem=ACIK", baslik)
        self.assertIn("Caldir-Ara: ACIK (15 sn)", baslik)
        self.assertNotIn("\x1b[", baslik)

    def test_e2e_live_lokal_hakem_yoksay_kritik_ekle_ve_fallback(self) -> None:
        from anlam_hakemi import AnlamHakemi

        sessiz = _ulaw_sessiz_kare()
        hakem_k0 = AnlamHakemi(aktif=True, cache_dir=self.tmpdir.name, oto_indir=False)
        hakem_k0._hazir = True  # Katman 0 + hazir_mi=True

        def _sahte_stt(metin: str, hazir: bool = True):
            return SimpleNamespace(
                hazir_mi=hazir,
                cevir=lambda pcm: (metin, 11.5),
            )

        # 1) YOKSAY ("Hıhı tamam"): 0 clear, mark sonrasi bile 0 activity_start
        oturum_y = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        genai_y = _SahteGenaiClient(lambda: oturum_y)
        tok_y = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_LH_Y"}
        )
        with patch.object(bot_app, "genai_client", genai_y), patch.object(
            bot_app, "LIVE_ANLAM_HAKEMI", True
        ), patch.object(bot_app, "BEKLEME_MUZIK", False), patch.object(
            bot_app, "yerel_stt", _sahte_stt("Hıhı tamam")
        ), patch.object(bot_app, "anlam_hakemi", hakem_k0):
            with self.client.websocket_connect("/media-stream") as ws:
                mark_y = self._ws_baslat_ve_mark_bekle(ws, "MZ_LH_Y", "CA_LH_Y", tok_y)
                for i in range(20):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                time.sleep(0.15)
                ws.send_text(json.dumps({"event": "mark", "streamSid": "MZ_LH_Y", "mark": {"name": mark_y}}))
                time.sleep(0.12)
                self.assertEqual(len(oturum_y.realtime_inputs), 0, "YOKSAY 0 Gemini token harcamali")

                oturum_y._queue.put_nowait(_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=60)))
                olaylar_y = []
                for _ in range(15):
                    m = json.loads(ws.receive_text())
                    olaylar_y.append(m)
                    if m.get("event") == "mark":
                        break
                self.assertNotIn("clear", [m.get("event") for m in olaylar_y])
                ws.send_text(json.dumps({"event": "stop"}))

        # 2) KRITIK_GUNCELLE ("Hayır İstanbul değil İzmir"): kisa sozde aninda clear + son_arayan_pcm + 200ms + parca_pcm
        oturum_k = _SahteGeminiOturumu()
        genai_k = _SahteGenaiClient(lambda: oturum_k)
        tok_k = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_LH_K"}
        )
        with patch.object(bot_app, "genai_client", genai_k), patch.object(
            bot_app, "LIVE_ANLAM_HAKEMI", True
        ), patch.object(bot_app, "BEKLEME_MUZIK", False), patch.object(
            bot_app, "yerel_stt", _sahte_stt("Hayır İstanbul değil İzmir")
        ), patch.object(bot_app, "anlam_hakemi", hakem_k0):
            with self.client.websocket_connect("/media-stream") as ws:
                ws.send_text(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamSid": "MZ_LH_K",
                                "callSid": "CA_LH_K",
                                "customParameters": {"stream_token": tok_k},
                            },
                        }
                    )
                )
                # Once 1. tur konusmasi (son_arayan_pcm dolsun: 15 kare konusma + 31 kare sessizlik)
                for i in range(15):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=16000, phase_idx=i)}})
                    )
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                self.assertTrue(
                    self._bekle_kosul(lambda: any("activity_end" in x for x in oturum_k.realtime_inputs))
                )
                tur1_sonrasi_len = len(oturum_k.realtime_inputs)

                # Yanki cevap vermeye baslar (media + mark)
                oturum_k._queue.put_nowait(_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100)))
                for _ in range(15):
                    if json.loads(ws.receive_text()).get("event") == "mark":
                        break

                # Mark gelmeden arayan kisa bir duzeltme soyler (20 kare = 400 ms <= 1400 ms) + 31 sessiz
                for i in range(20):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))

                # KRITIK_GUNCELLE -> aninda clear + birlesik (onceki + 6400B + yeni) ses!
                clear_msg = json.loads(ws.receive_text())
                self.assertEqual(clear_msg.get("event"), "clear")

                self.assertTrue(
                    self._bekle_kosul(
                        lambda: any("activity_end" in x for x in oturum_k.realtime_inputs[tur1_sonrasi_len:])
                    )
                )
                yeni_gonderilen_ses = b"".join(
                    x["audio"].data for x in oturum_k.realtime_inputs[tur1_sonrasi_len:] if "audio" in x
                )
                # Birlesik ses icinde 200 ms (6400 B) sessiz bosluk + onceki tur + yeni parca olmali
                self.assertIn(b"\x00" * 6400, yeni_gonderilen_ses)
                self.assertGreater(len(yeni_gonderilen_ses), 6400 + 20 * 640)
                ws.send_text(json.dumps({"event": "stop"}))

        # 3) EKLE ("Bir de yarınki havaya bak"): 0 clear, mark gelince onayli_sira_kuyrugu bosalir
        oturum_e = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        genai_e = _SahteGenaiClient(lambda: oturum_e)
        tok_e = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_LH_E"}
        )
        with patch.object(bot_app, "genai_client", genai_e), patch.object(
            bot_app, "LIVE_ANLAM_HAKEMI", True
        ), patch.object(bot_app, "BEKLEME_MUZIK", False), patch.object(
            bot_app, "yerel_stt", _sahte_stt("Bir de yarınki havaya bak")
        ), patch.object(bot_app, "anlam_hakemi", hakem_k0):
            with self.client.websocket_connect("/media-stream") as ws:
                mark_e = self._ws_baslat_ve_mark_bekle(ws, "MZ_LH_E", "CA_LH_E", tok_e)
                for i in range(20):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                time.sleep(0.15)
                self.assertEqual(len(oturum_e.realtime_inputs), 0, "EKLE Yanki bitmeden gonderilmemeli")

                ws.send_text(json.dumps({"event": "mark", "streamSid": "MZ_LH_E", "mark": {"name": mark_e}}))
                self.assertTrue(
                    self._bekle_kosul(lambda: any("activity_end" in x for x in oturum_e.realtime_inputs))
                )
                oturum_e._queue.put_nowait(_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=60)))
                olaylar_e = []
                for _ in range(15):
                    m = json.loads(ws.receive_text())
                    olaylar_e.append(m)
                    if m.get("event") == "mark":
                        break
                self.assertNotIn("clear", [m.get("event") for m in olaylar_e])
                ws.send_text(json.dumps({"event": "stop"}))

        # 4) Fallback (yerel_stt.hazir_mi=False): eski toplayici kuyrugu mark sonrasi normal bosalir
        oturum_fb = _SahteGeminiOturumu(
            gelen_mesajlar=[_sahte_gemini_ses_ve_tur_bitti_mesaji(_pcm24k_ses_parcasi(ms=100))]
        )
        genai_fb = _SahteGenaiClient(lambda: oturum_fb)
        tok_fb = self.token_yoneticisi.uret(
            {"karsi_no": "+905001112233", "yon": "inbound", "ozel_mesaj": "", "call_sid": "CA_LH_FB"}
        )
        with patch.object(bot_app, "genai_client", genai_fb), patch.object(
            bot_app, "LIVE_ANLAM_HAKEMI", True
        ), patch.object(bot_app, "BEKLEME_MUZIK", False), patch.object(
            bot_app, "yerel_stt", _sahte_stt("bos", hazir=False)
        ), patch.object(bot_app, "anlam_hakemi", hakem_k0):
            with self.client.websocket_connect("/media-stream") as ws:
                mark_fb = self._ws_baslat_ve_mark_bekle(ws, "MZ_LH_FB", "CA_LH_FB", tok_fb)
                for i in range(20):
                    ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": _ulaw_konusma_kare(amp=18000, phase_idx=i)}})
                    )
                for _ in range(31):
                    ws.send_text(json.dumps({"event": "media", "media": {"payload": sessiz}}))
                time.sleep(0.1)
                self.assertEqual(len(oturum_fb.realtime_inputs), 0)
                ws.send_text(json.dumps({"event": "mark", "streamSid": "MZ_LH_FB", "mark": {"name": mark_fb}}))
                self.assertTrue(
                    self._bekle_kosul(lambda: any("activity_end" in x for x in oturum_fb.realtime_inputs))
                )
                ws.send_text(json.dumps({"event": "stop"}))

    def test_gercek_yerel_stt_ve_son_kuyruk_ogesi_yardimcisi(self) -> None:
        from yerel_stt import YerelSTT

        # son_kuyruk_ogesini_cikar() birim testi
        top = YerelKonusmaToplayici(mod="akisli", sessizlik_ms=600)
        self.assertIsNone(top.son_kuyruk_ogesini_cikar())
        top.sira_kuyrugu.extend([b"aa", b"bb"])
        self.assertEqual(top.son_kuyruk_ogesini_cikar(), b"bb")
        self.assertEqual(top.son_kuyruk_ogesini_cikar(), b"aa")
        self.assertIsNone(top.son_kuyruk_ogesini_cikar())

        # Offline fallback (oto_indir=False, bos dizin)
        stt_off = YerelSTT(aktif=True, cache_dir=os.path.join(self.tmpdir.name, "yok"), oto_indir=False)
        self.assertFalse(stt_off.hazirla())
        self.assertEqual(stt_off.cevir(b"\x00\x00" * 8000), ("", 0.0))

        # Gercek tiny INT8 modeli (STT_CACHE_DIR ayarliysa scratch cache'ten yukle ve olc)
        stt_cache = (os.environ.get("STT_CACHE_DIR") or "").strip()
        if stt_cache:
            stt = YerelSTT(aktif=True, model_adi="tiny", cpu_threads=2, cache_dir=stt_cache, oto_indir=True)
            self.assertTrue(stt.hazirla(), f"Gercek YerelSTT tiny yuklenemedi: {stt.durum_ozeti()}")
            self.assertTrue(stt.hazir_mi)
            metin, sure_ms = stt.cevir(b"\x00\x00" * 16000)
            self.assertIsInstance(metin, str)
            self.assertGreater(sure_ms, 0.0)
            self.assertLess(sure_ms, 5000.0)


class TestPowerShellScriptVarsayilanlari(unittest.TestCase):
    """baslat.ps1, ara.ps1 ve panel.ps1 guvenli varsayilan deger kontrolleri."""

    def test_baslat_ps1_varsayilanlar_ve_zayif_sifre_yok(self) -> None:
        with open(os.path.join(BOT_DIR, "baslat.ps1"), "r", encoding="utf-8-sig") as f:
            icerik = f.read()

        self.assertRegex(icerik, r'\$env:OTOMATIK_ARA\s*=\s*"false"')
        self.assertRegex(icerik, r'\$env:SESSIZLIK_MS\s*=\s*"600"')
        self.assertRegex(icerik, r'\$env:GONDERIM_MODU\s*=\s*"akisli"')
        self.assertRegex(icerik, r'\$env:SOZ_KESME_MODU\s*=\s*"akilli"')
        self.assertRegex(icerik, r'\$env:SOZ_KESME_SURE_MS\s*=\s*"1400"')
        self.assertRegex(icerik, r'\$env:CALDIR_ARA_AKTIF\s*=\s*"true"')
        self.assertRegex(icerik, r'\$env:GERI_ARAMA_GECIKME_SN\s*=\s*"3"')
        self.assertRegex(icerik, r'\$env:LIVE_ANLAM_HAKEMI\s*=\s*"true"')
        self.assertRegex(icerik, r'\$env:LIVE_STT_MODEL\s*=\s*"tiny"')
        self.assertIn("faster-whisper", icerik)
        self.assertIn("onnxruntime", icerik)
        self.assertRegex(icerik, r'\$env:BEKLEME_MUZIK\s*=\s*"true"')
        self.assertRegex(icerik, r'\$env:LIVE_MODEL\s*=\s*""')
        self.assertIn("--no-access-log --log-level warning --no-use-colors", icerik)
        self.assertNotIn("yanki-ara-1234", icerik)

    def test_panel_ps1_varsayilanlar_ve_zayif_sifre_yok(self) -> None:
        with open(os.path.join(BOT_DIR, "panel.ps1"), "r", encoding="utf-8-sig") as f:
            icerik = f.read()

        self.assertRegex(icerik, r'\$env:TWILIO_IMZA_DOGRULA\s*=\s*"true"')
        self.assertRegex(icerik, r'\$env:SESSIZLIK_MS\s*=\s*"600"')
        self.assertRegex(icerik, r'\$env:GONDERIM_MODU\s*=\s*"akisli"')
        self.assertRegex(icerik, r'\$env:SOZ_KESME_MODU\s*=\s*"akilli"')
        self.assertRegex(icerik, r'\$env:SOZ_KESME_SURE_MS\s*=\s*"1400"')
        self.assertRegex(icerik, r'\$env:CALDIR_ARA_AKTIF\s*=\s*"true"')
        self.assertRegex(icerik, r'\$env:GERI_ARAMA_GECIKME_SN\s*=\s*"3"')
        self.assertRegex(icerik, r'\$env:LIVE_ANLAM_HAKEMI\s*=\s*"true"')
        self.assertRegex(icerik, r'\$env:LIVE_STT_MODEL\s*=\s*"tiny"')
        self.assertIn("faster-whisper", icerik)
        self.assertIn("onnxruntime", icerik)
        self.assertRegex(icerik, r'\$env:BEKLEME_MUZIK\s*=\s*"true"')
        self.assertIn("panel.py", icerik)
        self.assertNotIn("yanki-ara-1234", icerik)

    def test_ara_ps1_sabit_zayif_sifre_yok(self) -> None:
        with open(os.path.join(BOT_DIR, "ara.ps1"), "r", encoding="utf-8-sig") as f:
            icerik = f.read()

        self.assertNotIn("yanki-ara-1234", icerik)
        self.assertRegex(icerik, r'\$Sifre\s*=\s*\$env:ARA_SIFRE')
        self.assertFalse(
            re.search(r'\$Sifre\s*=\s*"[^"]+"', icerik),
            "ara.ps1 icinde sabit kodlanmis sifre olmamali",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
