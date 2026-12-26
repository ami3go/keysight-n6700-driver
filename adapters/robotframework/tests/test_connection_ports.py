"""Exercise Robot keyword conversion without opening a socket."""

from unittest import TestCase
from unittest.mock import Mock

from keysight_n6700_robotframework_adapter.adapter import KeysightN6700Library


class ConnectionPorts(TestCase):
    def setUp(self):
        self.lib = KeysightN6700Library()
        self.lib._driver = Mock()
        self.connect = self.lib._driver.connect
        self.connect.return_value = {"identity": {}}

    def test_ethernet_keyword(self):
        self.lib.connect_to_n6700_via_ethernet("localhost", "15125")
        self.assertEqual(self.connect.call_args.kwargs["port"], 15125)
        self.lib.connect_to_n6700_via_ethernet("localhost")
        self.assertEqual(self.connect.call_args.kwargs["port"], 5025)

    def test_generic_keyword(self):
        for kind in ("socket", "tcp", "tcpip", "ethernet"):
            with self.subTest(kind=kind):
                self.lib.connect_to_n6700("localhost", connection_type=kind, port=" 05025 ")
                self.assertEqual(self.connect.call_args.kwargs["port"], 5025)

    def test_leave_invalid_types_for_driver_validation(self):
        for port in (True, 22.5, "22.5", "5_025", "", "9" * 5000):
            self.lib.connect_to_n6700_via_ethernet("localhost", port)
            self.assertIs(self.connect.call_args.kwargs["port"], port)
