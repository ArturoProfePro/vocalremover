"""Быстрые юнит-тесты без запуска моделей (сеть/GPU не нужны)."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np
import soundfile as sf

from vocalremover.audio import encode_audio, mix_stems, render_minus
from vocalremover.bot import JobMeta, UserSettings, UserStore, format_job_caption
from vocalremover.config import (
    MODEL_ALIASES,
    PROFILES,
    ConfigError,
    RenderSettings,
    load_config,
    resolve_settings,
    settings_from_dict,
    validate_settings,
)
from vocalremover.separate import SeparatedStems, _label_is_instrumental, _label_is_vocals, _stem_label, resolve_model_name


class ConfigTests(unittest.TestCase):
    def test_defaults_and_profile_models(self) -> None:
        settings = resolve_settings(RenderSettings())
        self.assertEqual(settings.profile, "balanced")
        self.assertEqual(settings.model, list(PROFILES["balanced"].models))

    def test_profile_overrides(self) -> None:
        balanced = resolve_settings(RenderSettings(profile="balanced"))
        self.assertEqual(balanced.overlap, 2)
        self.assertEqual(balanced.model, ["bs_roformer_vocals_gabox.ckpt"])
        quality = resolve_settings(RenderSettings(profile="quality"))
        self.assertEqual(quality.model, ["mel_band_roformer_instrumental_becruily.ckpt"])

    def test_validation_errors(self) -> None:
        with self.assertRaises(ConfigError):
            validate_settings(RenderSettings(profile="nope"))
        with self.assertRaises(ConfigError):
            validate_settings(RenderSettings(vocal_bleed=101))
        with self.assertRaises(ConfigError):
            validate_settings(RenderSettings(model=["a.ckpt"], ensemble_preset="x"))
        with self.assertRaises(ConfigError):
            validate_settings(RenderSettings(bitrate="320"))

    def test_settings_from_dict_and_override(self) -> None:
        settings = settings_from_dict(
            {
                "profile": "fast",
                "vocal_bleed": 12.5,
                "model": "a.ckpt, b.ckpt",
                "output_dir": "~/tmp/out",
            }
        )
        self.assertEqual(settings.model, ["a.ckpt", "b.ckpt"])
        self.assertEqual(settings.vocal_bleed, 12.5)
        self.assertTrue(str(settings.output_dir).startswith("/"))

    def test_config_file_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text(
                'profile = "quality"\n'
                "vocal_bleed = 15\n"
                "gain_db = -3\n"
                "\n[bot]\n"
                'token = "tok"\n'
                "allowed_users = [1, 2]\n"
                "admin_users = [42, '43']\n"
                'webapp_url = "https://vocalremover-web.vercel.app/"\n',
                encoding="utf-8",
            )
            settings, bot, remote, found = load_config(path)
            self.assertEqual(remote.backend, "local")
            self.assertEqual(bot.admin_users, [42, 43])
            self.assertEqual(bot.webapp_url, "https://vocalremover-web.vercel.app")
            self.assertEqual(found, path)
            self.assertEqual(settings.profile, "quality")
            self.assertEqual(settings.vocal_bleed, 15)
            self.assertEqual(settings.gain_db, -3)
            self.assertEqual(bot.token, "tok")
            self.assertEqual(bot.allowed_users, [1, 2])

    def test_unknown_config_key(self) -> None:
        with self.assertRaises(ConfigError):
            settings_from_dict({"tpyo": 1})

    def test_remote_config_and_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text(
                '[remote]\nbackend = "colab"\nserver_url = "http://127.0.0.1:8791/"\n'
                'admin_token = "adm"\nworker_token = "wrk"\n',
                encoding="utf-8",
            )
            settings, _bot, remote, _ = load_config(path)
            self.assertEqual(remote.backend, "colab")
            self.assertEqual(remote.server_url, "http://127.0.0.1:8791")
            self.assertEqual(remote.admin_token, "adm")
            from vocalremover.remote_client import settings_payload

            payload = settings_payload(settings)
            self.assertEqual(payload["format"], "mp3")
            self.assertEqual(payload["model"], list(PROFILES["balanced"].models))
            self.assertEqual(payload["overlap"], 2)


class SeparateHelpersTests(unittest.TestCase):
    def test_model_alias(self) -> None:
        old = "roformer-model-bs-roformer-vocals-resurrection-by-unwa"
        self.assertIn(old, MODEL_ALIASES)
        self.assertEqual(resolve_model_name(old), MODEL_ALIASES[old])

    def test_stem_labels(self) -> None:
        p = Path("song_(Instrumental)_model.ckpt.wav")
        self.assertEqual(_stem_label(p), "instrumental")
        self.assertTrue(_label_is_instrumental("instrumental"))
        self.assertTrue(_label_is_instrumental("other"))
        self.assertTrue(_label_is_vocals("vocals"))
        self.assertFalse(_label_is_vocals("drums"))


class AudioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        sr = 44100
        n = sr  # 1 секунда
        self.inst = np.full((n, 2), 0.4, dtype=np.float32)
        self.voc = np.full((n, 2), 0.2, dtype=np.float32)
        sf.write(self.dir / "inst.wav", self.inst, sr, subtype="FLOAT")
        sf.write(self.dir / "voc.wav", self.voc, sr, subtype="FLOAT")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mix_stems_bleed_levels(self) -> None:
        out = mix_stems(self.dir / "voc.wav", self.dir / "inst.wav", self.dir / "mix.wav", vocal_bleed=50)
        data, sr = sf.read(out, dtype="float32")
        self.assertEqual(sr, 44100)
        np.testing.assert_allclose(data, np.full_like(data, 0.5), atol=1e-5)

    def test_render_minus_gain_and_format(self) -> None:
        stems = SeparatedStems(
            vocals=self.dir / "voc.wav",
            instrumental=self.dir / "inst.wav",
            outputs=(),
            model_summary="test",
        )
        settings = validate_settings(
            replace(RenderSettings(), format="mp3", bitrate="192k", gain_db=-6, vocal_bleed=0)
        )
        out = render_minus(stems, self.dir / "out.mp3", settings, self.dir)
        self.assertTrue(out.exists())
        self.assertGreater(out.stat().st_size, 1000)

    def test_encode_audio_limiter(self) -> None:
        out = encode_audio(
            self.dir / "inst.wav",
            self.dir / "loud.wav",
            fmt="wav",
            gain_db=12,
            limiter=True,
        )
        data, _ = sf.read(out, dtype="float32")
        self.assertLessEqual(float(np.abs(data).max()), 0.99)


class BotHelpersTests(unittest.TestCase):
    def test_user_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            defaults = UserSettings(profile="balanced")
            store = UserStore(Path(td), defaults)
            store.save(42, UserSettings(profile="fast", vocal_bleed=20, gain_db=-4, bitrate="192k"))
            loaded = store.get(42)
            self.assertEqual(loaded.profile, "fast")
            self.assertEqual(loaded.vocal_bleed, 20)
            self.assertEqual(loaded.gain_db, -4)
            self.assertEqual(loaded.bitrate, "192k")
            # повторное чтение с диска
            store2 = UserStore(Path(td), defaults)
            self.assertEqual(store2.get(42).profile, "fast")
            self.assertEqual(store2.get(7).profile, "balanced")

    def test_caption(self) -> None:
        meta = JobMeta(
            job_id="deadbeef",
            chat_id=1,
            title="Song",
            created_at=0,
            model_summary="model.ckpt",
            profile="balanced",
            vocal_bleed=5,
            gain_db=-2,
            bitrate="320k",
        )
        caption = format_job_caption(meta)
        self.assertIn("Song", caption)
        self.assertIn("5%", caption)
        self.assertIn("-2 dB", caption)


if __name__ == "__main__":
    unittest.main()
