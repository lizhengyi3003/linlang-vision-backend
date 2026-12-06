"""VM integration check with isolated data and an in-process Responses test server."""

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import httpx
import numpy as np
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parent.parent


class ResponsesFixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        assert self.path == "/v1/responses"
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["store"] is False
        items = request["input"]
        assert "input_image" not in json.dumps(items)
        if items[-1].get("type") == "function_call_output":
            assert items[-1]["call_id"] == "call_fixture"
            returned = json.loads(items[-1]["output"])
            text = "已收到工具结果。" if "error" not in returned else "工具拒绝了本次请求。"
            output = {"type": "message", "role": "assistant",
                      "content": [{"type": "output_text", "text": text}]}
        else:
            text = items[-1]["content"]
            if "模拟超时" in text:
                time.sleep(20)
                return
            ref = re.search(r"本轮图片引用 ([0-9a-f]{32})", text)
            if ref:
                name = request.get("tool_choice", {}).get("name", "identify_face")
                args = {"image_ref": ref[1]}
                if "无效引用" in text:
                    args = {"image_ref": "0" * 32}
            else:
                name = "search_records"
                args = {"dataset": "subjects", "state": None, "query": "TEST-01"}
                if "无效参数" in text:
                    args["dataset"] = "invalid"
            output = {"type": "function_call", "name": name, "call_id": "call_fixture",
                      "arguments": json.dumps(args)}
        payload = json.dumps({"status": "completed", "output": [output]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def command(env, *args):
    subprocess.run([sys.executable, "-m", "backend.cli", *args],
                   input=env["SMOKE_PASSWORD"] + "\n", encoding="utf-8",
                   cwd=ROOT, env=env, check=True)


def checked(response: httpx.Response, status: int = 200):
    assert response.status_code == status, (
        response.request.method, response.request.url.path, response.status_code,
        response.text[:400],
    )
    if response.content and response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    return None


def wait_for(check, limit=20):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError("expected state did not arrive")


def frame(path: Path) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image is not None, path
    height, width = image.shape[:2]
    scale = min(720 / height, 1280 / width)
    resized = cv2.resize(image, (round(width * scale), round(height * scale)))
    canvas = np.full((720, 1280, 3), 35, dtype=np.uint8)
    top, left = (720 - resized.shape[0]) // 2, (1280 - resized.shape[1]) // 2
    canvas[top:top + resized.shape[0], left:left + resized.shape[1]] = resized
    return canvas


def encode(image: np.ndarray) -> bytes:
    success, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 76])
    assert success
    return data.tobytes()


def publish(ws, data: bytes, duration: float, *, secondary: bytes | None = None):
    started = time.monotonic()
    sent = 0
    while time.monotonic() - started < duration:
        ws.send(secondary if secondary and (sent // 50) % 2 else data)
        assert ws.recv(timeout=2) == "ack"
        sent += 1
        delay = started + 0.2 * sent - time.monotonic()
        if delay > 0:
            time.sleep(delay)


def cartoon(variation: int) -> np.ndarray:
    image = np.full((420, 420, 3), (235, 235, 218), dtype=np.uint8)
    x, y = 210 + variation % 9 - 4, 205 + variation // 9 - 4
    cv2.circle(image, (x, y), 124, (180, 122 + variation % 24, 40), -1, cv2.LINE_AA)
    for offset in (-59, 59):
        cv2.circle(image, (x + offset, y - 25), 34, (255, 245, 230), -1, cv2.LINE_AA)
        cv2.circle(image, (x + offset, y - 25), 15, (35, 40, 54), -1, cv2.LINE_AA)
    cv2.ellipse(image, (x, y + 28), (47, 37), 0, 10, 168, (30, 31, 70), 8, cv2.LINE_AA)
    cv2.rectangle(image, (x - 42, y - 150), (x + 42, y - 101), (30, 174, 238), -1)
    return image


def verify_objects(admin: httpx.Client, duty: httpx.Client, origin: str) -> None:
    wait_for(lambda: checked(admin.get("/api/camera"))["models"]["object"] == "ready", limit=60)
    subject = checked(admin.post("/api/subjects", json={
        "code": "TEST-OBJECT", "label": "Cartoon fixture",
    }), 201)
    path = "/api/subjects/" + subject["id"]
    samples = [("files", (f"cartoon-{i:02}.jpg", encode(cartoon(i)), "image/jpeg")) for i in range(72)]
    for start in (0, 40):
        batch = samples[start:start + 40]
        result = checked(admin.post(path + "/photos/batch", files=batch), 201)
        assert len(result["accepted"]) == len(batch) and not result["errors"], result
    rejected = checked(admin.post(path + "/photos/batch", files=samples[:2]), 201)
    assert len(rejected["errors"]) == 2 and not rejected["accepted"]
    original = checked(admin.get(path))
    assert original["mode"] == "face" and original["photo_limit"] >= 72
    update = checked(admin.put(path, json={"label": "Cartoon fixture", "mode": "object"}))
    assert update["active_revision"] is None
    wait_for(lambda: checked(admin.get(path))["active_revision"] == update["revision"], limit=75)
    detail = checked(admin.get(path))
    assert len(detail["photos"]) == 72 and detail["jobs"][0]["progress"] == 72

    def chat_image(image: np.ndarray):
        attachment = checked(duty.post("/api/attachments", files={
            "file": ("query.jpg", encode(image), "image/jpeg"),
        }), 201)["id"]
        chat = checked(duty.post("/api/chat", json={"question": "识别物体", "image_ref": attachment,
                                                  "mode": "object"}))
        assert chat["results"][0]["tool"] == "identify_object"
        return chat["results"][0]["objects"]

    target = cartoon(100)
    detected = chat_image(target)
    assert any(item.get("code") == "TEST-OBJECT" for item in detected), detected
    other = np.full((420, 420, 3), (205, 214, 232), dtype=np.uint8)
    cv2.fillConvexPoly(other, np.array([[40, 360], [210, 38], [380, 360]], dtype=np.int32),
                      (230, 46, 150))
    assert not any(item.get("code") == "TEST-OBJECT" for item in chat_image(other))
    checked(duty.put("/api/camera/mode", json={"mode": "object"}))
    ws_url = origin.replace("http", "ws") + "/ws/cameras/laptop/ingest"
    cookie = {"Cookie": "port_session=" + duty.cookies["port_session"]}
    with connect(ws_url, origin=origin, additional_headers=cookie) as ws:
        publish(ws, encode(target), 1.4)
        alerts = checked(duty.get("/api/alerts?mode=object"))
        assert alerts and alerts[0]["code"] == "TEST-OBJECT", alerts
        checked(duty.put("/api/camera/mode", json={"mode": "face"}))
        publish(ws, encode(target), 1)
        status = checked(duty.get("/api/camera"))
        assert status["mode"] == "face" and not any(x.get("code") == "TEST-OBJECT" for x in status["detections"])
    print("PASS 72 reference images, deduplication, mode conversion, object tool and live alerts", flush=True)


def verify(origin: str, password: str, images: list[np.ndarray], duration: int, timeout: bool,
           objects: bool) -> str:
    with httpx.Client(base_url=origin, headers={"Origin": origin}, timeout=30) as admin, \
            httpx.Client(base_url=origin, headers={"Origin": origin}) as duty, \
            httpx.Client(base_url=origin, headers={"Origin": origin}) as audit, \
            httpx.Client(base_url=origin, headers={"Origin": origin}) as limited:
        def login(client, username):
            checked(client.post("/api/login", json={"username": username, "password": password}))

        checked(admin.get("/api/subjects"), 401)
        checked(admin.post("/api/login", headers={"Origin": "http://untrusted"}, json={}), 403)
        login(admin, "smoke-admin")
        wait_for(lambda: checked(admin.get("/api/camera"))["vision"] == "ready", limit=90)
        custom = checked(admin.post("/api/roles", json={
            "name": "Smoke custom", "permissions": ["agent.use", "alerts.read", "camera.publish"],
        }), 201)["id"]
        for name, role in (("smoke-duty", "operator"), ("smoke-audit", "auditor"), ("smoke-custom", custom)):
            checked(admin.post("/api/accounts", json={
                "username": name, "password": password, "role_id": role,
            }), 201)
        login(duty, "smoke-duty")
        login(audit, "smoke-audit")
        login(limited, "smoke-custom")
        checked(audit.get("/api/audit"))
        checked(audit.get("/api/camera/frame"), 403)
        checked(audit.get("/api/events/live"), 403)
        checked(audit.get("/api/chat"), 403)
        checked(duty.post("/api/subjects", json={"code": "X", "label": "X"}), 403)
        checked(duty.get("/api/accounts"), 403)
        unauthorized = checked(limited.post("/api/chat", json={"question": "查询档案"}))
        assert unauthorized["results"][0]["error"]
        try:
            with connect(origin.replace("http", "ws") + "/ws/cameras/laptop/ingest",
                         origin=origin, additional_headers={"Cookie": "port_session=" + audit.cookies["port_session"]}):
                raise AssertionError("auditor was allowed to publish")
        except InvalidStatus as exc:
            assert exc.response.status_code == 403
        print("PASS role matrix and SSE/WS access", flush=True)

        subjects = []
        for index, image in enumerate(images[:2], 1):
            record = checked(admin.post("/api/subjects", json={
                "code": f"TEST-0{index}", "label": f"Fixture {index}",
            }), 201)
            path = "/api/subjects/" + record["id"]
            photos = []
            for variation in (0, 8, 16):
                sample = cv2.convertScaleAbs(image, alpha=1, beta=variation)
                photos.append(checked(admin.post(path + "/photos", files={
                    "file": (f"fixture-{variation}.jpg", encode(sample), "image/jpeg"),
                }), 201)["id"])
            def published():
                detail = checked(admin.get(path))
                assert detail["jobs"][0]["state"] != "failed", detail["jobs"][0]
                return detail["active_revision"]
            wait_for(published, limit=40)
            checked(audit.get(path + "/photos/" + photos[-1]), 403)
            subjects.append((path, photos))
        print("PASS CUDA model warm-up and two template publications", flush=True)

        attachment = checked(duty.post("/api/attachments", files={
            "file": ("frame.jpg", encode(images[0]), "image/jpeg"),
        }), 201)["id"]
        checked(admin.post("/api/chat", json={"question": "识别", "image_ref": attachment}), 404)
        identification = checked(duty.post("/api/chat", json={"question": "识别", "image_ref": attachment}))
        assert identification["results"][0]["faces"][0]["code"] == "TEST-01", identification
        bad = checked(duty.post("/api/chat", json={"question": "无效引用", "image_ref": attachment}))
        assert bad["results"][0]["error"]
        bad = checked(duty.post("/api/chat", json={"question": "无效参数"}))
        assert bad["results"][0]["error"]
        lookup = checked(duty.post("/api/chat", json={"question": "查询档案"}))
        assert lookup["results"][0]["records"][0]["code"] == "TEST-01", lookup
        combined = np.full((720, 1280, 3), 35, dtype=np.uint8)
        for side, image in enumerate(images[:2]):
            combined[40:680, side * 640:(side + 1) * 640] = cv2.resize(
                image[:, 280:1000], (640, 640)
            )
        multiple = checked(duty.post("/api/attachments", files={
            "file": ("multiple.jpg", encode(combined), "image/jpeg"),
        }), 201)["id"]
        identified = checked(duty.post("/api/chat", json={"question": "识别合照", "image_ref": multiple}))
        assert {face.get("code") for face in identified["results"][0]["faces"]} == {"TEST-01", "TEST-02"}, identified
        print("PASS Responses tool loop, cross-account reference denial and malformed arguments", flush=True)

        ws_url = origin.replace("http", "ws") + "/ws/cameras/laptop/ingest"
        cookie = {"Cookie": "port_session=" + duty.cookies["port_session"]}
        with connect(ws_url, origin=origin, additional_headers=cookie) as ws:
            publish(ws, encode(images[2]), 1.2)
            assert checked(duty.get("/api/alerts")) == []
            unknown = checked(duty.get("/api/camera"))["faces"]
            assert unknown and unknown[0]["status"] in {"below_threshold", "ambiguous"}, unknown
            publish(ws, encode(images[0]), 1.4)
            candidate = wait_for(lambda: (checked(duty.get("/api/alerts")) or [None])[0])
            assert candidate["code"] == "TEST-01"
            checked(duty.get("/api/camera/frame"))
            shot = checked(duty.post("/api/attachments/snapshot"), 201)["id"]
            identified = checked(duty.post("/api/chat", json={"question": "当前抓拍", "image_ref": shot}))
            assert identified["results"][0]["faces"][0]["code"] == "TEST-01", identified
            checked(audit.get("/api/alerts/" + candidate["id"] + "/image"), 403)
            checked(duty.get("/api/alerts/" + candidate["id"] + "/image"))
            confirmed = checked(duty.put("/api/alerts/" + candidate["id"] + "/review",
                                         json={"state": "confirmed", "note": "fixture"}))
            assert confirmed["state"] == "confirmed"
        wait_for(lambda: checked(duty.get("/api/camera"))["state"] == "offline")
        assert checked(duty.get("/api/alerts?state=confirmed"))[0]["id"] == candidate["id"]
        with connect(ws_url, origin=origin, additional_headers=cookie) as ws:
            publish(ws, encode(images[0]), duration, secondary=encode(images[1]))
        metrics = wait_for(lambda: (state if (state := checked(duty.get("/api/camera")))["state"] == "offline"
                                    and state["last_session"]["duration_s"] >= duration - 0.2 else None))
        session = metrics["last_session"]
        throughput = session["processed"] / session["duration_s"]
        assert throughput >= 4 and session["p95_ms"] <= 1000, session
        print(f"PASS stream {session['duration_s']} s, {session['processed']} analyzed, "
              f"{session['dropped']} dropped, {throughput:.2f} FPS, P95 {session['p95_ms']} ms", flush=True)
        with duty.stream("GET", "/api/events/live") as events:
            assert events.status_code == 200
            line = next(line for line in events.iter_lines() if line.startswith("data: "))
            assert json.loads(line[6:])["counts"]["confirmed"] == 1

        path, photos = subjects[0]
        # A rejected photo is reported alongside successfully processed enrollment photos.
        blank = encode(np.full((720, 1280, 3), 15, dtype=np.uint8))
        bad_photo = checked(admin.post(path + "/photos", files={"file": ("blank.jpg", blank)}), 201)["id"]
        reviewed = wait_for(lambda: (
            job if (job := checked(admin.get(path))["jobs"][0])["state"] == "published" else None
        ))
        assert bad_photo in reviewed["issues"]
        checked(admin.delete(path + "/photos/" + photos[0]), 204)
        detail = checked(admin.get(path))
        assert detail["active_revision"] is None
        wait_for(lambda: checked(admin.get(path))["jobs"][0]["state"] == "failed")
        path2, _ = subjects[1]
        checked(admin.put(path2, json={"label": "Fixture 2", "enabled": False}))
        limited_cookie = {"Cookie": "port_session=" + limited.cookies["port_session"]}
        with limited.stream("GET", "/api/events/live") as events, connect(
            ws_url, origin=origin, additional_headers=limited_cookie,
        ) as connection:
            assert events.status_code == 200
            recent = events.iter_lines()
            next(line for line in recent if line.startswith("data: "))
            updated = checked(admin.put("/api/roles/" + custom, json={
                "name": "Smoke custom", "permissions": ["agent.use"],
            }))
            assert updated["permissions"] == ["agent.use"]
            assert any(line == "event: revoked" for line in recent)
            try:
                connection.recv(timeout=4)
                raise AssertionError("publisher kept access after permission change")
            except ConnectionClosedError as exc:
                assert exc.rcvd and exc.rcvd.code == 4403
        checked(limited.get("/api/alerts"), 403)
        assert checked(duty.get("/api/chat"))
        assert checked(duty.get("/api/camera/history"))
        if timeout:
            checked(admin.post("/api/chat", json={"question": "模拟超时"}), 504)
        print("PASS evidence review, photo removal/rebuild, history, and role change", flush=True)
        if objects:
            verify_objects(admin, duty, origin)
        return path2


def stop(server):
    if server.poll() is None:
        server.terminate()
    try:
        server.wait(timeout=8)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait()


def verify_restart(origin: str, password: str, path: str):
    with httpx.Client(base_url=origin, headers={"Origin": origin}) as admin:
        checked(admin.post("/api/login", json={"username": "smoke-admin", "password": password}))
        assert checked(admin.get(path))["active_revision"]
        assert checked(admin.get("/api/alerts?state=confirmed"))
        assert checked(admin.get("/api/camera/history"))
    print("PASS template, alert, review and camera history survive restart", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("images", type=Path, nargs=3, metavar="IMAGE")
    parser.add_argument("--stream-seconds", type=int, default=8)
    parser.add_argument("--timeout", action="store_true")
    parser.add_argument("--objects", action="store_true")
    args = parser.parse_args()
    if args.stream_seconds < 3:
        parser.error("--stream-seconds must be at least 3")
    images = [frame(path) for path in args.images]
    with tempfile.TemporaryDirectory(prefix="linlan-smoke-") as directory, \
            ThreadingHTTPServer(("127.0.0.1", 0), ResponsesFixture) as relay:
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        with socket.socket() as local:
            local.bind(("127.0.0.1", 0))
            port = local.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        env = {**os.environ, "APP_DATA_DIR": directory, "APP_ORIGINS": origin,
               "OPENAI_BASE_URL": f"http://127.0.0.1:{relay.server_port}/v1",
               "OPENAI_API_KEY": "protocol-fixture", "OPENAI_MODEL": "protocol-fixture",
               "SMOKE_PASSWORD": secrets.token_urlsafe(20)}
        command(env, "bootstrap-admin", "smoke-admin", "--password-stdin")
        with (Path(directory) / "server.log").open("w+", encoding="utf-8") as output:
            def start():
                return subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1",
                     "--port", str(port), "--no-access-log"],
                    cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT,
                )
            server = start()
            try:
                def ready():
                    try:
                        return httpx.get(origin + "/api/me").status_code == 401
                    except httpx.ConnectError:
                        return False
                wait_for(ready)
                path = verify(origin, env["SMOKE_PASSWORD"], images, args.stream_seconds, args.timeout, args.objects)
                stop(server)
                output.seek(0, os.SEEK_END)
                server = start()
                wait_for(ready)
                verify_restart(origin, env["SMOKE_PASSWORD"], path)
            except BaseException:
                output.seek(0)
                print(output.read(), file=sys.stderr)
                raise
            finally:
                stop(server)
                relay.shutdown()
        command(env, "purge-demo", "--confirm")
        print("PASS fresh initialization and demo data purge", flush=True)


if __name__ == "__main__":
    main()
