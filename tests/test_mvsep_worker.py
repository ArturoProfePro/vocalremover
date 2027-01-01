"""Быстрые тесты MVSEP-воркера без сети и GPU."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REMOTE_DIR = Path(__file__).resolve().parents[1] / "remote"
if str(REMOTE_DIR) not in sys.path:
    sys.path.insert(0, str(REMOTE_DIR))

import mvsep_worker as mw  # noqa: E402


class MvsepWorkerTests(unittest.TestCase):
    def test_profile_models(self) -> None:
        for name in ("fast", "balanced", "quality"):
            model = mw.PROFILE_MODELS[name]
            self.assertEqual(model["sep_type"], "40")
            self.assertIn(model["add_opt1"], {"81", "171"})

    def test_pick_stems_variants(self) -> None:
        pairs = [
            [
                {"type": "Vocals", "url": "u1", "download": "x_vocals.flac"},
                {"type": "Instrum", "url": "u2", "download": "x_instrum.flac"},
            ],
            [
                {"type": "Vocals", "url": "u1", "download": "x_vocals.flac"},
                {"type": "Other", "url": "u2", "download": "x_other.flac"},
            ],
        ]
        for files in pairs:
            vocals, inst = mw._pick_stems(files)
            self.assertEqual(vocals["url"], "u1")
            self.assertEqual(inst["url"], "u2")

    def test_pick_stems_ignores_fullness(self) -> None:
        files = [
            {"type": "Vocals fullness level 1", "url": "u1", "download": "v_fullness.flac"},
            {"type": "Instrumental fullness level 1", "url": "u2", "download": "i_fullness.flac"},
            {"type": "Instrumental", "url": "u3", "download": "x_instrumental.flac"},
            {"type": "Vocals", "url": "u4", "download": "x_vocals.flac"},
        ]
        vocals, inst = mw._pick_stems(files)
        self.assertEqual(vocals["url"], "u4")
        self.assertEqual(inst["url"], "u3")


if __name__ == "__main__":
    unittest.main()
