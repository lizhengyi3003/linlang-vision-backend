"""任务二（v1.1）高级视觉、人流去重、大屏指标、聊天审计、标注导出、权重切换与真实 Tornado WebSocket 测试。"""
from __future__ import annotations

import asyncio
import io
import json
import socket
import tempfile
import unittest
import zipfile
from pathlib import Path

import cv2
import numpy as np
import tornado.httpserver
import tornado.websocket
from fastapi.testclient import TestClient
from PIL import Image

from app.application import create_container, create_fastapi_app, create_tornado_app
from app.services.vision_service import DetectionBox, FaceDetection


def make_jpeg(color=(50, 120, 200), size=(240, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG")
    return buf.getvalue()


def make_synthetic_video_bytes(tmp_dir: str) -> bytes:
    """用 OpenCV 生成 12 帧合成 AVI 视频（第 6 帧插入高红画面模拟嫌疑人短时出现）。"""
    path = Path(tmp_dir) / "sample.avi"
    fourcc = cv2.VideoWriter_fourcc(*"MJPG")
    writer = cv2.VideoWriter(str(path), fourcc, 10.0, (160, 120))
    for idx in range(12):
        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        if idx == 5:
            frame[:, :, 2] = 240  # BGR 高红触发命中
        else:
            frame[:, :, 0] = 180
        writer.write(frame)
    writer.release()
    return path.read_bytes()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class AppV11AdvancedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.container = create_container(data_dir_override=self.tmpdir.name)
        self.app = create_fastapi_app(self.container)
        self.client = TestClient(self.app)
        self.assertEqual(
            self.client.post("/api/auth/login", json={"username": "admin", "password": "admin123456"}).status_code,
            200,
        )

    def tearDown(self) -> None:
        self.client.close()
        self.container.shutdown()
        self.tmpdir.cleanup()

    def test_fr03_video_and_camera_plus_fr04_flow_dedup_and_fr08_metrics(self) -> None:
        used_modes: list[str] = []

        def fake_yolo(frame: np.ndarray, tier: str, _ver: str):
            used_modes.append(tier)
            if float(frame[:, :, 2].mean()) > 180:
                return [DetectionBox(label="周sir", confidence=0.95, bbox=(20, 20, 100, 100))]
            return []

        face_a = FaceDetection(
            bbox=(30, 30, 90, 90),
            confidence=0.98,
            keypoints={
                "right_eye": (45, 50),
                "left_eye": (75, 50),
                "nose": (60, 65),
                "right_mouth": (48, 78),
                "left_mouth": (72, 78),
            },
        )
        face_a_moved = FaceDetection(
            bbox=(35, 32, 95, 92),
            confidence=0.97,
            keypoints={
                "right_eye": (50, 52),
                "left_eye": (80, 52),
                "nose": (65, 67),
                "right_mouth": (53, 80),
                "left_mouth": (77, 80),
            },
        )
        face_b = FaceDetection(
            bbox=(150, 40, 210, 100),
            confidence=0.96,
            keypoints={
                "right_eye": (165, 60),
                "left_eye": (195, 60),
                "nose": (180, 75),
                "right_mouth": (168, 88),
                "left_mouth": (192, 88),
            },
        )
        frame_counter = {"n": 0}

        def fake_yunet(_frame: np.ndarray):
            frame_counter["n"] += 1
            if frame_counter["n"] == 1:
                return [face_a]
            if frame_counter["n"] == 2:
                # 同一张脸在 10 分钟内微移动返场 -> 不重复累加人流量
                return [face_a_moved]
            # 出现第二张新脸 + 原脸 -> 在场人数=2，去重人流量=2
            return [face_a_moved, face_b]

        self.container.vision.set_test_detectors(yolo_detector=fake_yolo, yunet_detector=fake_yunet)

        # 1. 视频抽帧比对：非法视频拒绝，合法视频检出短时出现的「周sir」，默认 YOLO11l
        self.assertEqual(
            self.client.post("/api/screening/video", files={"file": ("broken.mp4", b"not-video", "video/mp4")}).status_code,
            400,
        )
        vid_bytes = make_synthetic_video_bytes(self.tmpdir.name)
        r_vid = self.client.post("/api/screening/video", files={"file": ("port_gate.avi", vid_bytes, "video/x-msvideo")})
        self.assertEqual(r_vid.status_code, 200)
        vid_body = r_vid.json()
        self.assertEqual(vid_body["model_tier"], "YOLO11l")
        self.assertGreaterEqual(vid_body["hit_count"], 1)

        # 2. 局域网摄像头实时比对：默认 YOLO11n，检出立即形成抓拍，停止保留结果
        r_cam = self.client.post("/api/screening/camera/start", json={"camera_source": "cam-lane-01", "open_stream": False})
        self.assertEqual(r_cam.status_code, 200)
        cam_task = r_cam.json()
        self.assertEqual(cam_task["model_tier"], "YOLO11n")
        r_f1 = self.client.post(
            f"/api/screening/camera/{cam_task['id']}/frame",
            files={"file": ("f1.jpg", make_jpeg(color=(230, 20, 20)), "image/jpeg")},
        )
        self.assertEqual(r_f1.status_code, 200)
        self.assertIsNotNone(r_f1.json()["hit_item"])
        self.assertEqual(self.client.post(f"/api/screening/camera/{cam_task['id']}/stop").status_code, 200)

        # 3. FR-04 人流统计：YuNet 人脸框 + MediaPipe 去重 + YOLO11n 嫌疑人告警
        r_flow = self.client.post("/api/flow/start", json={"camera_source": "gate-cam-02", "open_stream": False})
        self.assertEqual(r_flow.status_code, 200)
        sid = r_flow.json()["id"]
        t0 = 1_800_000_000.0
        # 第 1 帧：face_a，无嫌疑人 -> 在场=1，10m=1
        p1 = self.client.post(
            f"/api/flow/{sid}/frame",
            params={"observed_at": t0},
            files={"file": ("f1.jpg", make_jpeg(color=(20, 80, 200)), "image/jpeg")},
        ).json()
        self.assertEqual(p1["session"]["current_present"], 1)
        self.assertEqual(p1["session"]["count_10m"], 1)
        self.assertEqual(p1["session"]["alert_count"], 0)

        # 第 2 帧（120 秒后）：同一张脸 face_a_moved -> 在场=1，10m 仍为 1（去重不重复累加）
        p2 = self.client.post(
            f"/api/flow/{sid}/frame",
            params={"observed_at": t0 + 120},
            files={"file": ("f2.jpg", make_jpeg(color=(20, 80, 200)), "image/jpeg")},
        ).json()
        self.assertEqual(p2["session"]["current_present"], 1)
        self.assertEqual(p2["session"]["count_10m"], 1)
        self.assertEqual(p2["session"]["total_entries"], 1)

        # 第 3 帧（240 秒后）：2 张脸 + 检出「周sir」-> 在场=2，10m=2，告警=1
        p3 = self.client.post(
            f"/api/flow/{sid}/frame",
            params={"observed_at": t0 + 240},
            files={"file": ("f3.jpg", make_jpeg(color=(235, 30, 30)), "image/jpeg")},
        ).json()
        self.assertEqual(p3["session"]["current_present"], 2)
        self.assertEqual(p3["session"]["count_10m"], 2)
        self.assertEqual(p3["session"]["count_30m"], 2)
        self.assertEqual(p3["session"]["count_60m"], 2)
        self.assertEqual(p3["session"]["alert_count"], 1)
        self.assertIsNotNone(p3["alert_item"])
        alert_item_id = p3["alert_item"]["id"]

        self.assertEqual(self.client.post(f"/api/flow/{sid}/stop").status_code, 200)

        # 4. FR-05/FR-06 一键推送办通 + 重复推送识别
        push1 = self.client.post(f"/api/screening/items/{alert_item_id}/push-office", json={"note": "一号通道拦截"})
        self.assertEqual(push1.status_code, 200)
        self.assertTrue(push1.json()["item"]["pushed_to_office"])
        self.assertEqual(push1.json()["item"]["push_count"], 1)
        self.assertEqual(push1.json()["office_message"]["msg_type"], "alert")

        push2 = self.client.post(f"/api/screening/items/{alert_item_id}/push-office", json={"note": ""})
        self.assertEqual(push2.status_code, 200)
        self.assertEqual(push2.json()["item"]["push_count"], 2)
        self.assertIn("再次通知 #2", push2.json()["office_message"]["content"])

        # 5. FR-08 数智大屏严格口径校验
        metrics = self.client.get("/api/screen/metrics").json()
        dist = metrics["tasks"]["distribution"]
        self.assertEqual(metrics["tasks"]["total"], sum(dist.values()))
        self.assertEqual(dist["video_file"], 1)
        self.assertEqual(dist["lan_camera"], 1)
        self.assertEqual(dist["camera_flow_alert"], 1)

        comp = metrics["hits"]["composition"]
        self.assertEqual(comp["camera_flow_alerts"], 1)
        self.assertEqual(comp["flow_cumulative_entries"], 2)
        # 命中总数 = 筛查任务命中 + 摄像头人流告警（绝不把人流累计人次加进去！）
        self.assertEqual(metrics["hits"]["total"], comp["screening_task_hits"] + comp["camera_flow_alerts"])
        self.assertEqual(metrics["messages"]["total"], sum(metrics["messages"]["composition"].values()))
        self.assertEqual(metrics["messages"]["composition"]["alert"], 2)

        # 6. FR-11 聊天审计只读检索与留痕
        audit_res = self.client.get("/api/admin/chat-audit", params={"msg_type": "alert", "keyword": "一号通道"}).json()
        self.assertEqual(audit_res["total"], 1)
        audit_logs = self.client.get("/api/admin/audit-logs").json()["logs"]
        self.assertTrue(any(log["action"] == "chat_audit.query" for log in audit_logs))

    def test_fr07_multimodal_fr13_annotations_export_model_switch_and_sys_config(self) -> None:
        # 1. 配置大模型并测试 FR-07 单图 VLM 研判与多图拒绝
        self.assertEqual(
            self.client.put("/api/admin/llm-config", json={
                "api_base": "https://vlm.local/v1",
                "api_key": "sk-vlm-test-0001",
                "model_name": "qwen2.5-vl",
                "system_prompt": "缉私图像研判助手",
            }).status_code,
            200,
        )
        recorded_bodies = []

        def fake_vlm(_ep, _hdr, body):
            recorded_bodies.append(body)
            return {"choices": [{"message": {"content": "画面中目标着装特征明显。"}}]}

        self.container.agent.set_llm_transport(fake_vlm)

        # 多于 1 张图片拒绝
        r_two = self.client.post(
            "/api/agent/ask",
            data={"question": "请分析"},
            files=[
                ("images", ("a.jpg", make_jpeg(), "image/jpeg")),
                ("images", ("b.jpg", make_jpeg(), "image/jpeg")),
            ],
        )
        self.assertEqual(r_two.status_code, 400)

        # 单图 + 文字研判成功，发送 image_url base64 载荷并带人工核验提示
        r_one = self.client.post(
            "/api/agent/ask",
            data={"question": "分析抓拍异常"},
            files=[("images", ("cap.jpg", make_jpeg(), "image/jpeg"))],
        )
        self.assertEqual(r_one.status_code, 200)
        self.assertIn("人工核验", r_one.json()["assistant_message"]["content"])
        user_msg_content = recorded_bodies[0]["messages"][-1]["content"]
        self.assertIsInstance(user_msg_content, list)
        self.assertEqual(user_msg_content[1]["type"], "image_url")
        self.assertTrue(user_msg_content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        # 2. FR-13 数据标注与 YOLO 训练集导出（无样本时拒绝导出）
        self.assertEqual(self.client.post("/api/admin/annotations/export").status_code, 400)

        self.container.vision.set_test_detectors(
            yolo_detector=lambda _f, _t, _v: [DetectionBox(label="周sir", confidence=0.9, bbox=(10, 10, 80, 90))]
        )
        batch = self.client.post(
            "/api/screening/static",
            files=[
                ("files", ("hit1.jpg", make_jpeg(color=(230, 10, 10)), "image/jpeg")),
                ("files", ("fp1.jpg", make_jpeg(color=(200, 10, 10)), "image/jpeg")),
            ],
        ).json()
        item1_id = batch["items"][0]["id"]
        item2_id = batch["items"][1]["id"]

        self.assertEqual(
            self.client.post("/api/admin/annotations", json={"screening_item_id": item1_id, "label": "周sir"}).status_code,
            201,
        )
        self.assertEqual(
            self.client.post("/api/admin/annotations", json={"screening_item_id": item2_id, "label": "false_positive"}).status_code,
            201,
        )

        export_resp = self.client.post("/api/admin/annotations/export")
        self.assertEqual(export_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(export_resp.content)) as zf:
            names = zf.namelist()
            self.assertIn("classes.txt", names)
            self.assertIn("data.yaml", names)
            self.assertIn("manifest.json", names)
            self.assertEqual(zf.read("classes.txt").decode("utf-8").strip(), "周sir")
            label_files = sorted(n for n in names if n.startswith("labels/train/"))
            self.assertEqual(len(label_files), 2)
            # 正样本有 YOLO 归一化坐标行，误报样本为空文件
            self.assertTrue(zf.read(label_files[0]).decode("utf-8").startswith("0 "))
            self.assertEqual(zf.read(label_files[1]).decode("utf-8"), "")

        # 3. FR-13 权重版本管理与切换（不可用权重拒绝切换，有效权重切换后新任务生效、旧历史不变）
        bad_ver = self.client.post(
            "/api/admin/models",
            data={"tier": "YOLO11n", "version_name": "v-missing", "file_path": "data/weights/nonexistent.pt"},
        ).json()
        self.assertEqual(self.client.post(f"/api/admin/models/{bad_ver['id']}/activate", json={}).status_code, 400)

        good_ver = self.client.post(
            "/api/admin/models",
            data={"tier": "YOLO11l", "version_name": "YOLO11l-zhousir-v2"},
            files={"file": ("best_l_v2.pt", b"fake-pt-weights-payload", "application/octet-stream")},
        ).json()
        act_res = self.client.post(f"/api/admin/models/{good_ver['id']}/activate", json={"modes": ["static_image", "video_file"]})
        self.assertEqual(act_res.status_code, 200)
        self.assertEqual(act_res.json()["modes"]["static_image"]["version_name"], "YOLO11l-zhousir-v2")

        # 4. 动态系统名称与图标配置
        sys_res = self.client.post(
            "/api/admin/system-config",
            data={"system_name": "西南口岸缉私筛查平台", "workbench_footer": "口岸工作台", "admin_footer": "口岸合规管控"},
            files={"icon": ("logo.png", make_jpeg(), "image/png")},
        )
        self.assertEqual(sys_res.status_code, 200)
        self.assertEqual(sys_res.json()["system_name"], "西南口岸缉私筛查平台")
        self.assertTrue(sys_res.json()["icon_url"].startswith("/api/files/"))

    def test_tornado_websocket_live_chat_metrics_and_disable_force_disconnect(self) -> None:
        """真实 Tornado WebSocket 集成验证：入群系统提示、实时收发、大屏推送与管理员禁用即踢。"""
        # 创建一个普通关员
        officer_create = self.client.post("/api/admin/users", json={
            "username": "ws_officer",
            "role": "officer",
            "password": "wspassword123",
        }).json()
        officer_id = officer_create["id"]

        admin_token = self.client.post("/api/auth/login", json={"username": "admin", "password": "admin123456"}).json()["token"]
        officer_token = self.client.post("/api/auth/login", json={"username": "ws_officer", "password": "wspassword123"}).json()["token"]

        async def _scenario() -> None:
            port = free_port()
            tornado_app = create_tornado_app(self.container)
            server = tornado.httpserver.HTTPServer(tornado_app)
            server.listen(port, address="127.0.0.1")
            try:
                ws_admin = await tornado.websocket.websocket_connect(f"ws://127.0.0.1:{port}/ws/office?token={admin_token}")
                ws_officer = await tornado.websocket.websocket_connect(f"ws://127.0.0.1:{port}/ws/office?token={officer_token}")
                ws_screen = await tornado.websocket.websocket_connect(f"ws://127.0.0.1:{port}/ws/big-screen?token={admin_token}")

                # 读取数智大屏初始推送
                raw_screen = await asyncio.wait_for(ws_screen.read_message(), timeout=3.0)
                screen_msg = json.loads(raw_screen)
                self.assertEqual(screen_msg["type"], "metrics")
                self.assertEqual(screen_msg["data"]["online"]["by_channel"]["office"], 2)

                # 普通关员通过 WS 发送文本，管理员实时收到
                ws_officer.write_message(json.dumps({"type": "text", "content": "WS实时联调成功"}))
                received_chat = False
                for _ in range(10):
                    raw = await asyncio.wait_for(ws_admin.read_message(), timeout=3.0)
                    parsed = json.loads(raw)
                    if parsed.get("type") == "chat_message" and parsed["data"]["content"] == "WS实时联调成功":
                        received_chat = True
                        break
                self.assertTrue(received_chat)

                # 管理员禁用 ws_officer -> Tornado 立即向其发 force_logout 并断开连接，在线人数降为 1
                self.container.admin.set_user_enabled(
                    self.container.security.get_user_by_token(admin_token),
                    officer_id,
                    False,
                )
                got_kick = False
                for _ in range(10):
                    raw = await asyncio.wait_for(ws_officer.read_message(), timeout=3.0)
                    if raw is None:
                        got_kick = True
                        break
                    parsed = json.loads(raw)
                    if parsed.get("type") == "force_logout":
                        got_kick = True
                        break
                self.assertTrue(got_kick)
                self.assertEqual(self.container.presence.online_snapshot()["by_channel"]["office"], 1)

                ws_admin.close()
                ws_screen.close()
            finally:
                server.stop()

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
