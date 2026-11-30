"""所有推播預設靜音 (PUSH_SILENT, 2026-12-01)。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radar.notify import notifier  # noqa: E402


class PushSilentTests(unittest.TestCase):
    def _send(self, env):
        with patch.dict(os.environ, env, clear=False), \
             patch.object(notifier, "_send_message_inner", return_value=(True, "已送出")) as inner, \
             patch.object(notifier, "_record_push_safe"):
            notifier.send_message("hello", disable_notification=False, count_as_push=False)
        return inner.call_args.args[3]  # disable_notification

    def test_default_is_silent(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PUSH_SILENT", None)
            self.assertTrue(self._send({}))

    def test_can_turn_sound_back_on(self):
        with patch.object(notifier, "_tpe_now_str", return_value="12:00"):
            # 避開 02~06 安靜時段的強制靜音
            import datetime as dt
            class _D(dt.datetime):
                @classmethod
                def utcnow(cls):
                    return dt.datetime(2026, 12, 1, 4, 0)
            with patch.object(dt, "datetime", _D):
                self.assertFalse(self._send({"PUSH_SILENT": "0"}))


if __name__ == "__main__":
    unittest.main()
