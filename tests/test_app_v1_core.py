"""任务一（v1.0）核心业务链路自动化测试：覆盖 FR-01, FR-02, FR-03(静态), FR-05, FR-06, FR-07(文字), FR-09, FR-10, FR-12。"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from app.application import create_container, create_fastapi_app
from app.config import load_settings
from app.controllers.ws_handlers import allowed_ws_origin
from app.services.vision_service import DetectionBox


def make_image_bytes(fmt: str = "JPEG", color: tuple[int, int, int] = (40, 100, 180), size=(160, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format=fmt)
    return buf.getvalue()


class AppV1CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.container = create_container(data_dir_override=self.tmpdir.name)
        self.app = create_fastapi_app(self.container)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()
        self.container.shutdown()
        self.tmpdir.cleanup()

    def _login(self, client: TestClient, username: str, password: str):
        return client.post("/api/auth/login", json={"username": username, "password": password})

    def test_public_ws_origin_cookie_and_html_csp_contract(self) -> None:
        with patch.dict(os.environ, {
            "APP_ORIGINS": "https://vision.example.com,https://VISION.example.com/",
            "WS_PUBLIC_BASE": "wss://vision.example.com",
            "SESSION_COOKIE_SECURE": "1",
        }, clear=False):
            settings = load_settings(data_dir_override=self.tmpdir.name)
            self.assertEqual(settings.app_origins, ("https://vision.example.com",))
            self.assertEqual(settings.ws_public_base, "wss://vision.example.com")
            self.assertTrue(settings.session_cookie_secure)
            self.assertTrue(allowed_ws_origin("https://vision.example.com", settings))
            self.assertFalse(allowed_ws_origin("https://evil.example.com", settings))

            container = create_container(data_dir_override=self.tmpdir.name)
            app = create_fastapi_app(container)
            client = TestClient(app, base_url="https://vision.example.com")
            try:
                login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123456"})
                self.assertEqual(login.status_code, 200)
                self.assertIn("Secure", login.headers["set-cookie"])
                html = client.get("/")
                self.assertEqual(html.status_code, 200)
                csp = html.headers["content-security-policy"]
                self.assertIn("script-src 'self' 'nonce-", csp)
                self.assertNotIn("unsafe-inline", csp.split("script-src", 1)[1].split(";", 1)[0])
                self.assertNotIn("unsafe-eval", csp)
                self.assertRegex(html.text, r'<script nonce="[A-Za-z0-9_-]+"')
            finally:
                client.close()
                container.shutdown()

    def test_fr01_fr09_fr10_auth_roles_and_admin_user_lifecycle(self) -> None:
        # 未登录访问工作台重定向到 /login，访问 API 返回 401
        r_unauth = self.client.get("/", follow_redirects=False)
        self.assertEqual(r_unauth.status_code, 302)
        self.assertEqual(r_unauth.headers["location"], "/login")
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

        # 默认管理员登录
        r_login = self._login(self.client, "admin", "admin123456")
        self.assertEqual(r_login.status_code, 200)
        admin_id = r_login.json()["id"]

        # FR-02 工作台首页：管理员可见账号管理与管理端入口
        home_html = self.client.get("/").text
        self.assertIn("账号管理", home_html)
        self.assertIn("进入管理端", home_html)

        # FR-10 新增普通关员 + 用户名唯一校验
        r_create = self.client.post("/api/admin/users", json={
            "username": "officer01",
            "role": "officer",
            "password": "password123",
        })
        self.assertEqual(r_create.status_code, 201)
        officer_id = r_create.json()["id"]
        self.assertTrue(r_create.json()["enabled"])

        r_dup = self.client.post("/api/admin/users", json={
            "username": "officer01",
            "role": "officer",
            "password": "password123",
        })
        self.assertEqual(r_dup.status_code, 400)

        # 模糊搜索与角色/状态筛选
        listed = self.client.get("/api/admin/users", params={"keyword": "off", "role": "officer", "status": "enabled"}).json()
        self.assertEqual(len(listed["users"]), 1)
        self.assertEqual(listed["users"][0]["username"], "officer01")

        # 当前管理员不可禁用自己，也不可重置自己密码
        self.assertEqual(
            self.client.put(f"/api/admin/users/{admin_id}/status", json={"enabled": False}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/api/admin/users/{admin_id}/reset-password", json={"password": "newpassword123"}).status_code,
            400,
        )

        # FR-09 管理端概览账号总数恒等校验
        overview = self.client.get("/api/admin/overview").json()
        acc = overview["accounts"]
        self.assertEqual(acc["total"], 2)
        self.assertEqual(acc["total"], acc["enabled"] + acc["disabled"])
        self.assertEqual(acc["total"], acc["admin"] + acc["officer"])

        # 普通关员登录、权限隔离、管理员禁用后会话立刻失效
        officer_client = TestClient(self.app)
        try:
            self.assertEqual(self._login(officer_client, "officer01", "password123").status_code, 200)
            officer_home = officer_client.get("/").text
            self.assertNotIn('href="/admin/users"', officer_home)
            self.assertEqual(officer_client.get("/admin").status_code, 403)
            self.assertEqual(officer_client.get("/api/admin/users").status_code, 403)
            self.assertEqual(officer_client.get("/api/admin/chat-audit").status_code, 403)
            self.assertEqual(officer_client.get("/api/admin/llm-config").status_code, 403)

            # 管理员禁用普通关员 -> 其已登录会话立即失效且不能再登录
            r_dis = self.client.put(f"/api/admin/users/{officer_id}/status", json={"enabled": False})
            self.assertEqual(r_dis.status_code, 200)
            self.assertEqual(officer_client.get("/api/auth/me").status_code, 401)
            self.assertEqual(self._login(officer_client, "officer01", "password123").status_code, 401)

            # 管理员重置密码并重新启用 -> 可用新密码登录，旧会话不会自动恢复
            self.assertEqual(
                self.client.post(f"/api/admin/users/{officer_id}/reset-password", json={"password": "resetpass999"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.put(f"/api/admin/users/{officer_id}/status", json={"enabled": True}).status_code,
                200,
            )
            self.assertEqual(self._login(officer_client, "officer01", "password123").status_code, 401)
            self.assertEqual(self._login(officer_client, "officer01", "resetpass999").status_code, 200)
            # 退出后会话立即失效
            self.assertEqual(officer_client.post("/api/auth/logout").status_code, 200)
            self.assertEqual(officer_client.get("/api/auth/me").status_code, 401)
        finally:
            officer_client.close()

    def test_fr03_static_batch_and_fr05_history(self) -> None:
        self.assertEqual(self._login(self.client, "admin", "admin123456").status_code, 200)

        seen_tiers: list[str] = []

        def fake_yolo(frame: np.ndarray, tier: str, _version: str):
            seen_tiers.append(tier)
            # 红色图片触发命中「周sir」，蓝色图片未命中
            mean_r = float(frame[:, :, 2].mean())
            if mean_r > 180:
                return [DetectionBox(label="周sir", confidence=0.92, bbox=(10, 12, 90, 100))]
            return []

        self.container.vision.set_test_detectors(yolo_detector=fake_yolo)

        # 超过 20 张拒绝
        too_many = [("files", (f"img_{i}.jpg", make_image_bytes(), "image/jpeg")) for i in range(21)]
        self.assertEqual(self.client.post("/api/screening/static", files=too_many).status_code, 400)

        # 混合合格图（1 命中 + 1 未命中）与不合格文件（空文件 + 错误扩展名）：单张失败不影响其余合格图
        files = [
            ("files", ("suspect.jpg", make_image_bytes("JPEG", color=(230, 30, 30)), "image/jpeg")),
            ("files", ("normal.png", make_image_bytes("PNG", color=(20, 40, 220)), "image/png")),
            ("files", ("bad.txt", b"not-an-image", "text/plain")),
            ("files", ("empty.jpg", b"", "image/jpeg")),
        ]
        res = self.client.post("/api/screening/static", files=files)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["model_tier"], "YOLO11l")
        self.assertEqual(seen_tiers, ["YOLO11l", "YOLO11l"])
        self.assertEqual(body["processed_items"], 4)
        self.assertEqual(body["hit_count"], 1)
        statuses = [it["status"] for it in body["items"]]
        self.assertEqual(statuses, ["hit", "miss", "failed", "failed"])

        # FR-02 首页最近命中摘要 & FR-05 筛查历史
        recent = self.client.get("/api/screening/recent-hits").json()["items"]
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["status"], "hit")

        hist = self.client.get("/api/screening/history", params={"task_type": "static_image", "hit_filter": "hit"}).json()
        self.assertEqual(len(hist["items"]), 1)
        hit_item = hist["items"][0]
        self.assertTrue(hit_item["annotated_url"].startswith("/api/files/"))
        self.assertFalse(hit_item["capture_missing"])

        # 模拟原图丢失：历史记录仍保留元数据并标记原图不可用
        rel_path = hit_item["annotated_url"].replace("/api/files/", "")
        (self.container.settings.data_dir / rel_path).unlink()
        hist_missing = self.client.get("/api/screening/history", params={"hit_filter": "hit"}).json()
        self.assertTrue(hist_missing["items"][0]["capture_missing"])

    def test_fr06_office_fr07_agent_and_fr12_llm_config(self) -> None:
        self.assertEqual(self._login(self.client, "admin", "admin123456").status_code, 200)

        # FR-06 缉私办通：空文本拒绝，文本/表情/图片（保留原文件名）正常落库
        self.assertEqual(
            self.client.post("/api/office/messages", json={"msg_type": "text", "content": "   "}).status_code,
            400,
        )
        m_text = self.client.post("/api/office/messages", json={"msg_type": "text", "content": "旅检通道核查通知"}).json()
        self.assertEqual(m_text["msg_type"], "text")
        m_emoji = self.client.post("/api/office/messages", json={"msg_type": "emoji", "content": "🚨"}).json()
        self.assertEqual(m_emoji["msg_type"], "emoji")
        m_img = self.client.post(
            "/api/office/messages/image",
            files={"file": ("bay_camera_03.png", make_image_bytes("PNG"), "image/png")},
        ).json()
        self.assertEqual(m_img["file_name"], "bay_camera_03.png")
        self.assertTrue(m_img["file_url"].startswith("/api/files/"))

        # FR-12 大模型配置：首次未填密钥拒绝，保存后掩码回显且审计无明文密钥
        self.assertEqual(
            self.client.put("/api/admin/llm-config", json={
                "api_base": "https://mock-llm.local/v1",
                "api_key": "",
                "model_name": "customs-vlm-1",
                "system_prompt": "新口径提示词",
            }).status_code,
            400,
        )
        secret_key = "sk-secret-customs-987654321"
        saved = self.client.put("/api/admin/llm-config", json={
            "api_base": "https://mock-llm.local/v1",
            "api_key": secret_key,
            "model_name": "customs-vlm-1",
            "system_prompt": "口径V1：严格按海关缉私流程研判",
        })
        self.assertEqual(saved.status_code, 200)
        cfg = saved.json()
        self.assertNotIn(secret_key, cfg["api_key_masked"])
        self.assertTrue(cfg["api_key_masked"].endswith("4321"))

        # 审计日志中严禁出现完整明文密钥
        logs = self.client.get("/api/admin/audit-logs").json()["logs"]
        self.assertNotIn(secret_key, str(logs))

        # 留空密钥更新提示词 -> 原密钥保持不变，新提示词即时生效
        self.assertEqual(
            self.client.put("/api/admin/llm-config", json={
                "api_base": "https://mock-llm.local/v1",
                "api_key": "",
                "model_name": "customs-vlm-1",
                "system_prompt": "口径V2：重点关注水客频次与随身特征",
            }).status_code,
            200,
        )

        # FR-07 缉私智能体文字问答：验证实时使用新配置、附带人工核验提示、清空会话不影响办通
        captured_calls = []

        def fake_llm(endpoint: str, headers: dict, body: dict):
            captured_calls.append((endpoint, headers, body))
            return {"choices": [{"message": {"content": "建议结合通关录像复核随身包裹特征。"}}]}

        self.container.agent.set_llm_transport(fake_llm)
        ask_res = self.client.post("/api/agent/ask", data={"question": "如何复核疑似水客携带特征？"})
        self.assertEqual(ask_res.status_code, 200)
        ans = ask_res.json()["assistant_message"]["content"]
        self.assertIn("人工核验", ans)
        self.assertEqual(captured_calls[0][0], "https://mock-llm.local/v1/chat/completions")
        self.assertEqual(captured_calls[0][1]["Authorization"], f"Bearer {secret_key}")
        self.assertIn("口径V2", captured_calls[0][2]["messages"][0]["content"])

        # 清空智能体会话后，智能体历史为空，但办通消息仍在
        self.assertEqual(self.client.delete("/api/agent/history").status_code, 200)
        self.assertEqual(self.client.get("/api/agent/history").json()["messages"], [])
        self.assertEqual(len(self.client.get("/api/office/messages").json()["messages"]), 3)

    def test_all_html_pages_render_and_static_assets_serve(self) -> None:
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.get("/static/vendor/bootstrap.min.css").status_code, 200)
        self.assertEqual(self.client.get("/static/vendor/bootstrap.bundle.min.js").status_code, 200)
        self.assertEqual(self.client.get("/static/css/base.css").status_code, 200)
        self.assertEqual(self.client.get("/static/js/base.js").status_code, 200)

        self.assertEqual(self._login(self.client, "admin", "admin123456").status_code, 200)
        for path in (
            "/",
            "/big-screen",
            "/admin",
            "/admin/overview",
            "/admin/users",
            "/admin/chat-audit",
            "/admin/llm-config",
            "/admin/annotations",
            "/api/health",
        ):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, f"{path} failed with {r.status_code}")


if __name__ == "__main__":
    unittest.main()
