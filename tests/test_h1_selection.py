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
            patch.object(h1_client, "unfunded_lte_node", return_value="poland"),
            patch.object(h1_client, "block_unfunded_lte") as block,
            patch.object(h1_client, "_request", return_value={"client": {"uuid": "test"}}) as request,
        ):
            await h1_client.create_vpn_client(42, 30, 3)
        self.assertEqual(request.await_args.kwargs["json_body"]["inbound_ids"], ["ib_a", "ib_d"])
        self.assertNotIn("bs", request.await_args.kwargs["json_body"]["channels"])
        block.assert_awaited_once_with("tg_42", "test", "poland")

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

    async def test_lte_block_accepts_provider_details_without_an_inbound_field(self):
        normal = {"uuid": "test", "channels": ["main", "reality"]}
        with (
            patch.object(h1_client, "get_client_replica", side_effect=[
                None, {"uuid": "test", "channels": ["main", "reality", "bs"]}, normal,
            ]),
            patch.object(h1_client.asyncio, "sleep") as delay,
            patch.object(h1_client, "_request") as request,
        ):
            await h1_client.block_unfunded_lte("tg_42", "test", "poland")
        request.assert_awaited_once_with("PATCH", "/fed/lproxy/poland/clients/tg_42",
                                         json_body={"channels": ["main", "reality"], "inbound_ids": []})
        delay.assert_awaited_once_with(1)
