import os
import tempfile
import time
from pathlib import Path

from django.test import SimpleTestCase

from src.fr24_cooldown import Fr24Cooldown


class Fr24CooldownTests(SimpleTestCase):
    def test_拒絕查詢後下一輪會沿用冷卻期到期自動重試(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'cooldown'
            for status in (403, 429):
                with self.subTest(status=status):
                    self.assertTrue(Fr24Cooldown(marker).failure('search', status))
                    next_run = Fr24Cooldown(marker)
                    self.assertGreater(next_run.remaining_seconds(), 0)
                    expired = time.time() - next_run.seconds - 1
                    os.utime(marker, (expired, expired))
                    self.assertEqual(next_run.remaining_seconds(), 0)

    def test_各端點各自計連續失敗(self):
        with tempfile.TemporaryDirectory() as directory:
            cooldown = Fr24Cooldown(Path(directory) / 'cooldown')
            self.assertEqual(cooldown.remaining_seconds(), 0)
            self.assertFalse(cooldown.failure('detail', None))
            cooldown.success('detail')
            for _ in range(2):
                self.assertFalse(cooldown.failure('detail', None))
                cooldown.success('search')
            self.assertTrue(cooldown.failure('detail', None))
            self.assertGreater(cooldown.remaining_seconds(), 0)
