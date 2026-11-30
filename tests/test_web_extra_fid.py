# -*- coding: utf-8 -*-
"""web 转存分享：把附带 fid 一起打包进分享链接的测试。"""
import asyncio
import inspect
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from core.config import get_web_share_with_fid

WEB_FID = get_web_share_with_fid()


class TestWebExtraFid(unittest.TestCase):
    def test_quark_run_accepts_extra_fid(self):
        from adapters.quark import run
        self.assertIn("extra_fid", inspect.signature(run).parameters)

    def test_web_share_fid_from_config(self):
        # 文件 ID 应来自 .env 配置，且当前确实配置了一个非空 fid
        self.assertTrue(WEB_FID)
        self.assertEqual(get_web_share_with_fid(), WEB_FID)

    def test_get_resource_uses_config_value(self):
        # api_get_resource 调用时应把配置里的 fid 透传进去
        from web import web_app
        with patch.object(web_app, "run_adapter") as ra, \
             patch.object(web_app, "_load_get_history", return_value=[]), \
             patch.object(web_app, "_save_get_history"), \
             patch.object(web_app, "_web_yinliu_pdf_only", return_value=[]):
            ra.return_value = {"code": 200, "share_results": []}
            client = web_app.app.test_client()
            client.post("/api/get-resource", json={
                "url": "https://pan.quark.cn/s/test", "note": "t"})
            self.assertEqual(ra.call_args.kwargs.get("extra_fid"), WEB_FID)

    def test_run_adapter_passes_extra_fid(self):
        from web import web_app
        captured = {}

        def fake_adapter(count, kw, include, exclude, preview_only,
                         selected_items, extra_fid=None):
            captured.update(count=count, kw=kw, include=include,
                            exclude=exclude, preview_only=preview_only,
                            selected_items=selected_items, extra_fid=extra_fid)
            return {"code": 200}

        with patch.dict(web_app.ADAPTERS, {"quark": fake_adapter}):
            web_app.run_adapter("quark", kw=None, include=[], exclude=[],
                                count=1, extra_fid=WEB_FID)
        self.assertEqual(captured.get("extra_fid"), WEB_FID)

    def test_share_fids_include_extra_fid(self):
        """转存条目 + 附带 fid 必须一起进 share_run。"""
        import adapters.quark as q

        captured = {}
        fake_mgr = MagicMock()

        async def fake_run(url, folder_id="0"):
            return {"data": {"save_as": {"save_as_top_fids": ["orig_fid"]}}}

        async def fake_fid_exists(fid):
            return True

        async def fake_share_run(fids, **kwargs):
            captured["fids"] = fids
            return {"title": "t", "share_url": "https://pan.quark.cn/s/abc"}

        fake_mgr.run = fake_run
        fake_mgr.fid_exists = fake_fid_exists
        fake_mgr.share_run = fake_share_run

        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            with patch.object(q, "QuarkPanFileManager", return_value=fake_mgr), \
                 patch.object(q, "load_pushed_records", return_value=(set(), set(), set())), \
                 patch.object(q, "_resolve_fid_to_path", return_value="/自动转存"), \
                 patch.object(q, "log_print"), \
                 patch.object(q, "SHARE_TOTAL_FILE", tmp.name), \
                 patch("core.post_share.send_messages",
                       return_value={"wechat": None, "feishu": None}), \
                 patch("core.post_share.write_feishu_bitable", return_value=None):
                asyncio.run(q._batch_save_and_share(
                    count=1, webhook_url="", kuake_cli="fake", pdf_path=[],
                    quark_cookie="fake",
                    selected_items=[{"url": "https://pan.quark.cn/s/x", "note": "n"}],
                    check_links_arg=False, extra_fid=WEB_FID,
                ))
        finally:
            os.unlink(tmp.name)

        self.assertIn("orig_fid", captured["fids"])
        self.assertIn(WEB_FID, captured["fids"])


if __name__ == "__main__":
    unittest.main()
