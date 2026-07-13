"""Unit coverage for the configurable Tushare A-share vendor."""

import copy
import os
import unittest
from unittest import mock

import tradingagents.dataflows.config as config_module
import tradingagents.default_config as default_config
from tradingagents.dataflows import interface, tushare
from tradingagents.dataflows.config import set_config


class _Response:
    def __init__(self, fields, items):
        self._body = {"code": 0, "msg": None, "data": {"fields": fields, "items": items}}

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _ErrorResponse(_Response):
    def __init__(self, code, message):
        self._body = {"code": code, "msg": message, "data": None}


class TushareVendorTests(unittest.TestCase):
    def setUp(self):
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)
        tushare._request_cached.cache_clear()

    def tearDown(self):
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)
        tushare._request_cached.cache_clear()

    def test_symbol_normalization(self):
        self.assertEqual(tushare.normalize_tushare_symbol("600519.SS"), "600519.SH")
        self.assertEqual(tushare.normalize_tushare_symbol("000001.SZ"), "000001.SZ")
        self.assertEqual(tushare.normalize_tushare_symbol("688981"), "688981.SH")
        self.assertEqual(tushare.normalize_tushare_symbol("430047"), "430047.BJ")

    @mock.patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token"})
    @mock.patch("tradingagents.dataflows.tushare.requests.post")
    def test_stock_data_normalizes_shape_and_volume(self, post):
        post.return_value = _Response(
            ["ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount"],
            [
                ["600519.SH", "20260710", 1400, 1420, 1390, 1410, 10, 1000],
                ["600519.SH", "20260709", 1390, 1410, 1380, 1400, 20, 2000],
            ],
        )

        result = tushare.get_stock("600519.SS", "2026-07-09", "2026-07-10")

        self.assertIn("600519.SH", result)
        self.assertIn("2026-07-09", result)
        self.assertIn("2000", result)  # 20 lots normalized to 2,000 shares
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["api_name"], "daily")
        self.assertEqual(payload["params"]["ts_code"], "600519.SH")

    def test_router_selects_tushare_without_changing_default(self):
        self.assertEqual(
            config_module.get_config()["data_vendors"]["core_stock_apis"], "yfinance"
        )
        set_config({"data_vendors": {"core_stock_apis": "tushare"}})
        with mock.patch.object(interface, "get_tushare_stock", create=True), mock.patch.dict(
            interface.VENDOR_METHODS,
            {"get_stock_data": {"tushare": lambda *args: "TUSHARE_DATA"}},
            clear=False,
        ):
            result = interface.route_to_vendor(
                "get_stock_data", "600519.SS", "2026-07-01", "2026-07-10"
            )
        self.assertEqual(result, "TUSHARE_DATA")

    @mock.patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token"})
    @mock.patch("tradingagents.dataflows.tushare.requests.post")
    def test_ip_limit_is_classified_as_vendor_rate_limit(self, post):
        post.return_value = _ErrorResponse(40204, "您的IP数量超限，最大数量为5个！")
        with self.assertRaises(tushare.TushareRateLimitError):
            tushare._request("daily", {"ts_code": "600519.SH"})


if __name__ == "__main__":
    unittest.main()
