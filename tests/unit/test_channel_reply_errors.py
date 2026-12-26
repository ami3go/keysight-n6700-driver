"""Malformed instrument replies must stay inside the driver exception hierarchy."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from keysight_n6700.channel import ElectronicLoadChannel, PowerSupplyChannel
from keysight_n6700.exceptions import DriverMalformedResponseError


class ChannelReplyErrors(TestCase):
    def test_slew_readback(self):
        supply = object.__new__(PowerSupplyChannel)
        supply.channel = 1
        supply._require_slew_support = Mock()
        for raw in ("INVALID", "", "nan", "-1"):
            with self.subTest(raw=raw), self.assertRaises(DriverMalformedResponseError):
                supply._query = Mock(return_value=raw)
                supply._get_slew_rate("voltage")

    def setUp(self):
        load = object.__new__(ElectronicLoadChannel)
        load.channel = 1
        load._require_digitizing = Mock()
        load._validate_digitize_timeout = Mock()
        load._driver = Mock()
        load._acquisition = Mock()
        load._digitize_timing = SimpleNamespace(pretrigger_fill_s=0)
        load._cleanup_failed_digitize = Mock()
        load._refuse_other_threads = Mock()
        load._write = Mock()
        load._query = Mock(return_value="bad status")
        self.load = load

    def test_wait_armed(self):
        with self.assertRaises(DriverMalformedResponseError):
            self.load.wait_digitize_armed()
        self.load._cleanup_failed_digitize.assert_called_once()

    def test_wait_complete(self):
        with self.assertRaises(DriverMalformedResponseError):
            self.load.wait_digitize_complete(1.0)
        self.load._cleanup_failed_digitize.assert_called_once()

    def test_abort(self):
        with self.assertRaises(DriverMalformedResponseError):
            self.load.abort_digitize()
        self.load._acquisition.unknown.assert_called_once()

    def test_integral_scientific_notation(self):
        self.load._query.return_value = "+8.00000E+00"
        self.assertEqual(self.load._digitize_status_mask(), 8)
