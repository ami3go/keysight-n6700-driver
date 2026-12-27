"""Check Robot channel conversion before dispatch to the driver."""

from unittest import TestCase
from unittest.mock import Mock

from keysight_n6700_robotframework_adapter.adapter import KeysightN6700Library, _as_channels


class ChannelSelection(TestCase):
    def test_invalid_channel_never_switches_an_output(self):
        library = KeysightN6700Library()
        library._driver = Mock()
        library._post_write = Mock()
        for value in (True, False, 1.9, 4.1, float("inf"), None, 0, 5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                library.set_n6700_output(value, True)
        self.assertEqual(library._driver.mock_calls, [])

    def test_empty_and_invalid_selections(self):
        for value in ("", " , ; ", [], [1, 2.5], [2, True], ["1", 1]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _as_channels(value)

    def test_valid_selections_preserve_order(self):
        self.assertEqual(_as_channels(["3", 1.0, 2]), [3, 1, 2])
        self.assertEqual(_as_channels("4, 2; 3"), [4, 2, 3])
        self.assertEqual(_as_channels("all"), [1, 2, 3, 4])
