import unittest
from unittest.mock import patch

import h1_client


class InboundSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_uses_enabled_vless_inbounds_returned_by_panel(self):
        inbounds = [
            {"id": "ib_a", "protocol": "vless", "enabled": True},
            {"id": "ib_b", "protocol": "vless", "enabled": False},
            {"id": "ib_c", "protocol": "trojan", "enabled": True},
            {"inbound_id": "ib_d", "protocol": "vless", "enable": True},
        ]
        with (
            patch.object(h1_client, "H1_INBOUND_ID", ""),
            patch.object(h1_client, "get_inbounds", return_value=inbounds),
            patch.object(h1_client, "get_client", return_value=None),
            patch.object(h1_client, "_request", return_value={"client": {}}) as request,
        ):
            await h1_client.create_vpn_client(42, 30, 3)
        self.assertEqual(request.await_args.kwargs["json_body"]["inbound_ids"], ["ib_a", "ib_d"])

    async def test_stale_override_fails_before_create(self):
        with (
            patch.object(h1_client, "H1_INBOUND_ID", "old"),
            patch.object(h1_client, "get_inbounds", return_value=[]),
            patch.object(h1_client, "get_client", return_value=None),
            patch.object(h1_client, "_request") as request,
        ):
            with self.assertRaises(h1_client.H1APIError):
                await h1_client.create_vpn_client(42, 30, 3)
        request.assert_not_awaited()
