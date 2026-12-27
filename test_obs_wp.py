# -*- coding: utf-8 -*-
"""OBS壁纸屏保 的自动测试。

这些测试只用临时文件和本机 127.0.0.1 上的假 OBS WebSocket 服务，
不会启动 OBS、不会操作 Wallpaper Engine，也不会读写真实的 OBS 配置。
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import pathlib
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

BASE = pathlib.Path(__file__).resolve().parent
MAIN = BASE / "OBS壁纸屏保_v0.0.4.py"
_spec = importlib.util.spec_from_file_location("obs_wp_app", MAIN)
app = importlib.util.module_from_spec(_spec)
sys.modules["obs_wp_app"] = app
_spec.loader.exec_module(app)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FakeObsServer:
    """够用的假 OBS WebSocket 服务：只认 Hello / Identify / Request。"""

    def __init__(self, password="secret", auth_required=True):
        self.password = password
        self.auth_required = auth_required
        self.state = {
            "active": True,
            "error": None,
            "drop_after_response": False,
            "drop_before_response": False,
            "input_kind": "window_capture",
            "input_settings": {"window": "OBSWallpaper-Screensaver:WPEOverlappedWallpaper:wallpaper64.exe"},
        }
        self.requests = []
        self.connections = 0
        self.errors = []
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(0.05)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    # ---- WebSocket 小工具 ----
    @staticmethod
    def _read_exact(conn, n):
        data = b""
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise ConnectionError("closed")
            data += chunk
        return data

    @staticmethod
    def _send_frame(conn, payload, opcode=1):
        first = 0x80 | (opcode & 0x0F)
        n = len(payload)
        if n < 126:
            header = bytes([first, n])
        elif n < 65536:
            header = bytes([first, 126]) + struct.pack("!H", n)
        else:
            header = bytes([first, 127]) + struct.pack("!Q", n)
        conn.sendall(header + payload)

    def _send_json(self, conn, message):
        self._send_frame(conn, json.dumps(message, ensure_ascii=False).encode("utf-8"), 1)

    def _recv_frame(self, conn):
        b1, b2 = self._read_exact(conn, 2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._read_exact(conn, 2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._read_exact(conn, 8))[0]
        mask = self._read_exact(conn, 4) if masked else None
        payload = self._read_exact(conn, n) if n else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    # ---- 服务主循环 ----
    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            try:
                conn.settimeout(1.5)
                self._handle(conn)
            except (ConnectionError, socket.timeout, OSError):
                # 客户端提前离开（例如它发现没带密码就主动断开）是正常情况
                pass
            except Exception as exc:  # noqa: BLE001
                if not self._stop.is_set():
                    self.errors.append(repr(exc))
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn):
        req = b""
        while b"\r\n\r\n" not in req:
            chunk = conn.recv(4096)
            if not chunk:
                raise ConnectionError("closed during http handshake")
            req += chunk
        key = ""
        for line in req.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii"))

        hello = {"op": 0, "d": {"obsWebSocketVersion": "5.7.6", "rpcVersion": 1}}
        if self.auth_required:
            hello["d"]["authentication"] = {"challenge": "challenge-123", "salt": "salt-456"}
        self._send_json(conn, hello)

        opcode, payload = self._recv_frame(conn)
        if opcode != 1:
            return
        identify = json.loads(payload.decode("utf-8"))
        if identify.get("op") != 1:
            return
        if self.auth_required:
            secret = base64.b64encode(
                hashlib.sha256((self.password + "salt-456").encode("utf-8")).digest()
            ).decode("ascii")
            expected = base64.b64encode(
                hashlib.sha256((secret + "challenge-123").encode("utf-8")).digest()
            ).decode("ascii")
            if identify.get("d", {}).get("authentication") != expected:
                self._send_frame(conn, struct.pack("!H", 4009) + b"Authentication failed", 8)
                return
        self._send_json(conn, {"op": 2, "d": {"negotiatedRpcVersion": 1}})

        while not self._stop.is_set():
            try:
                opcode, payload = self._recv_frame(conn)
            except (ConnectionError, socket.timeout, OSError):
                return
            if opcode == 8:
                return
            if opcode != 1:
                continue
            msg = json.loads(payload.decode("utf-8"))
            if msg.get("op") != 6:
                continue
            d = msg.get("d") or {}
            rtype = d.get("requestType", "")
            self.requests.append((rtype, d.get("requestData") or {}))
            if self.state["drop_before_response"]:
                self.state["drop_before_response"] = False
                return
            error = self.state["error"]
            if error is not None:
                code, comment = error
                status = {"result": False, "code": code, "comment": comment}
                response_data = None
            elif rtype == "GetSourceActive":
                active = bool(self.state["active"])
                status = {"result": True, "code": 100}
                response_data = {"videoActive": active, "videoShowing": active}
            elif rtype == "GetInputSettings":
                status = {"result": True, "code": 100}
                response_data = {
                    "inputKind": self.state["input_kind"],
                    "inputSettings": dict(self.state["input_settings"]),
                }
            elif rtype == "SetInputSettings":
                req = d.get("requestData") or {}
                if req.get("overlay"):
                    self.state["input_settings"].update(req.get("inputSettings") or {})
                else:
                    self.state["input_settings"] = dict(req.get("inputSettings") or {})
                status = {"result": True, "code": 100}
                response_data = {}
            else:
                status = {"result": False, "code": 204, "comment": "unknown request"}
                response_data = None
            reply = {
                "op": 7,
                "d": {"requestType": rtype, "requestId": d.get("requestId"),
                      "requestStatus": status},
            }
            if response_data is not None:
                reply["d"]["responseData"] = response_data
            self._send_json(conn, reply)
            if self.state["drop_after_response"]:
                self.state["drop_after_response"] = False
                return

    def close(self):
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


class ConfigTests(unittest.TestCase):
    def test_defaults_are_safe_and_ascii(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "config.json"
            cfg = app.load_config(p)
            raw = p.read_bytes()
            self.assertNotEqual(raw[:3], b"\xef\xbb\xbf")
            self.assertTrue(raw.endswith(b"\n"))
            self.assertIn(b"\n", raw)
            self.assertEqual(cfg["window_title"], "OBSWallpaper-Screensaver")
            self.assertTrue(app.is_valid_window_title(cfg["window_title"]))
            self.assertEqual((cfg["width"], cfg["height"]), (1920, 1080))
            self.assertEqual(cfg["wallpaper"], "")

    def test_legacy_chinese_title_falls_back_to_ascii(self):
        cfg = app.normalize_config({"window_title": "屏保", "width": 1280, "height": 720,
                                    "obs_source_name": "", "poll_interval": 99})
        self.assertEqual(cfg["window_title"], "OBSWallpaper-Screensaver")
        self.assertEqual(cfg["obs_source_name"], "屏保")
        self.assertEqual((cfg["width"], cfg["height"]), (1280, 720))
        self.assertEqual(cfg["poll_interval"], 5.0)

    def test_title_rules(self):
        for good in ("OBSWallpaper-Screensaver", "Screensaver-01", "A_B"):
            self.assertTrue(app.is_valid_window_title(good), good)
        for bad in ("", "屏保", "a:b", " leading", "trailing ", "x" * 81, "tab\there", "a\nb"):
            self.assertFalse(app.is_valid_window_title(bad), repr(bad))

    def test_resolution_rules(self):
        self.assertEqual(app.parse_resolution("1920x1080"), (1920, 1080))
        self.assertEqual(app.parse_resolution("1280X720"), (1280, 720))
        self.assertEqual(app.parse_resolution("2560×1440"), (2560, 1440))
        for bad in ("", "abc", "100x100", "1920", "1920x", "x1080", "9999x1080", "1920x9999"):
            with self.assertRaises(ValueError, msg=bad):
                app.parse_resolution(bad)

    def test_save_roundtrip_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "config.json"
            cfg = app.default_config()
            cfg.update(width=1280, height=720, window_title="我的壁纸", obs_port=4455)
            app.save_config(cfg, p)
            cfg2 = app.load_config(p)
            self.assertEqual(cfg2["window_title"], "OBSWallpaper-Screensaver")
            self.assertEqual((cfg2["width"], cfg2["height"]), (1280, 720))
            self.assertEqual(cfg2["obs_port"], 4455)
            data = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(data["window_title"], "OBSWallpaper-Screensaver")

    def test_window_title_notice_is_clear(self):
        text = "\n".join(app.window_title_notice("OBSWallpaper-Screensaver", "wallpaper64.exe"))
        self.assertIn("窗口标题：OBSWallpaper-Screensaver", text)
        self.assertIn("[wallpaper64.exe]: OBSWallpaper-Screensaver", text)
        self.assertIn("OBS 窗口采集", text)
        self.assertIn("留在后台", text)

    def test_obs_listable_exstyle_removes_toolwindow_and_keeps_noactivate(self):
        # 实测 OBS 33.0.3 的窗口列表会跳过 WS_EX_TOOLWINDOW，因此必须去掉它；
        # 同时保留 WS_EX_NOACTIVATE（不抢焦点），也不要 WS_EX_APPWINDOW（不强制上任务栏）。
        old = app.WS_EX_TOOLWINDOW | app.WS_EX_NOACTIVATE | app.WS_EX_APPWINDOW | 0x00000100
        new = app.obs_listable_exstyle(old)
        self.assertFalse(new & app.WS_EX_TOOLWINDOW)
        self.assertTrue(new & app.WS_EX_NOACTIVATE)
        self.assertFalse(new & app.WS_EX_APPWINDOW)
        self.assertTrue(new & 0x00000100)


class ObsClientTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeObsServer(password="secret", auth_required=True)

    def tearDown(self):
        self.server.close()
        self.assertEqual(self.server.errors, [])

    def test_auth_success_and_get_source_active(self):
        client = app.ObsClient("127.0.0.1", self.server.port, "secret", timeout=2.0)
        client.connect()
        active, raw = client.get_source_active("屏保")
        client.close()
        self.assertTrue(active)
        self.assertEqual(raw, {"videoActive": True, "videoShowing": True})
        self.assertEqual(self.server.requests, [("GetSourceActive", {"sourceName": "屏保"})])

    def test_wrong_password_raises_auth_error(self):
        client = app.ObsClient("127.0.0.1", self.server.port, "wrong", timeout=2.0)
        with self.assertRaises(app.ObsAuthError):
            client.connect()
        self.assertIsNone(client.sock)

    def test_missing_password_raises_auth_error(self):
        client = app.ObsClient("127.0.0.1", self.server.port, "", timeout=2.0)
        with self.assertRaises(app.ObsAuthError):
            client.connect()
        self.assertIsNone(client.sock)

    def test_request_error_is_readable(self):
        self.server.state["error"] = (600, "没有找到“不存在的源”")
        client = app.ObsClient("127.0.0.1", self.server.port, "secret", timeout=2.0)
        client.connect()
        try:
            with self.assertRaises(app.ObsRequestError) as cm:
                client.get_source_active("不存在的源")
            self.assertEqual(cm.exception.code, 600)
            self.assertIn("没有找到", str(cm.exception))
        finally:
            client.close()

    def test_no_password_when_server_does_not_require_it(self):
        other = FakeObsServer(password="", auth_required=False)
        try:
            client = app.ObsClient("127.0.0.1", other.port, "", timeout=2.0)
            client.connect()
            active, _raw = client.get_source_active("x")
            client.close()
            self.assertTrue(active)
            self.assertEqual(other.requests[0][0], "GetSourceActive")
        finally:
            other.close()
            self.assertEqual(other.errors, [])


class FakeWallpaper:
    def __init__(self, exists=False, open_ok=True, leave_on_fail=False):
        self.exists = exists
        self.open_ok = open_ok
        self.leave_on_fail = leave_on_fail
        self.calls = []

    def window_exists(self):
        return self.exists

    def open(self):
        self.calls.append("open")
        if self.open_ok:
            self.exists = True
            return True
        if self.leave_on_fail:
            self.exists = True
        return False

    def close(self):
        self.calls.append("close")
        if self.exists:
            self.exists = False
            return True
        return True

    def patrol(self):
        self.calls.append("patrol")

    def describe(self):
        return "假壁纸窗口"


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t


class FakeTime:
    def __init__(self, clock):
        self._clock = clock

    def monotonic(self):
        return self._clock.t

    def sleep(self, seconds):
        pass


class GuardianTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeObsServer(password="secret", auth_required=True)
        self.out_lines = []
        self.clock = FakeClock()
        self.state = {"running": True}

    def tearDown(self):
        self.server.close()
        self.assertEqual(self.server.errors, [])

    def _proc_snapshot(self):
        rows = [app.ProcInfo(2, "wallpaper64.exe", 0)]
        if self.state["running"]:
            rows.append(app.ProcInfo(100, "obs64.exe", 0))
        return rows

    def _run(self, wallpaper, max_iterations, sleep_fn=None):
        cfg = app.normalize_config({"wallpaper": "x", "obs_source_name": "屏保"})
        with mock.patch.object(app, "WallpaperController", lambda *a, **k: wallpaper), \
                mock.patch.object(app, "get_process_snapshot", self._proc_snapshot), \
                mock.patch.object(app, "resolve_ws_settings", lambda cfg: ("127.0.0.1", self.server.port, "secret")), \
                mock.patch.object(app, "time", FakeTime(self.clock)):
            g = app.Guardian(cfg, {"dir": "fake"}, self.out_lines.append)
            g.wallpaper = wallpaper
            g.poll = 0.5
            g.run(max_iterations=max_iterations, sleep_fn=sleep_fn or (lambda _s: None))
        return "\n".join(self.out_lines)

    def test_active_opens_patrols_and_cleans_up(self):
        wp = FakeWallpaper(exists=False)
        out = self._run(wp, max_iterations=3)
        self.assertEqual(wp.calls, ["open", "patrol", "patrol", "close"])
        self.assertFalse(wp.exists)
        self.assertEqual(self.server.connections, 1)
        self.assertIn("打开壁纸窗口", out)

    def test_inactive_still_opens_and_keeps_window(self):
        # 关键回归：源没被选中/不活动时也必须有窗口，否则 OBS 下拉列表里没东西可选。
        self.server.state["active"] = False
        wp = FakeWallpaper(exists=False)
        out = self._run(wp, max_iterations=2)
        self.assertEqual(wp.calls, ["open", "patrol", "close"])
        self.assertIn("打开壁纸窗口", out)
        self.assertIn("壁纸窗口保持打开", out)
        self.assertEqual(self.server.requests[0], ("GetSourceActive", {"sourceName": "屏保"}))

    def test_active_then_inactive_keeps_window_open(self):
        wp = FakeWallpaper(exists=False)
        slept = {"n": 0}

        def sleep_fn(_s):
            slept["n"] += 1
            if slept["n"] == 1:
                self.server.state["active"] = False

        out = self._run(wp, max_iterations=2, sleep_fn=sleep_fn)
        # 只有测试结束后的 finally 才关窗；中途 active→inactive 不再关窗
        self.assertEqual(wp.calls, ["open", "patrol", "close"])
        self.assertFalse(wp.exists)
        self.assertIn("OBS 正在使用“屏保”源", out)
        self.assertIn("显示黑屏是正常的", out)

    def test_websocket_unavailable_still_opens_and_keeps_window(self):
        # WebSocket 密码不对（连不上/认证失败）时，仍然先把窗口开出来，供 OBS 下拉列表选择。
        wp = FakeWallpaper(exists=False)
        cfg = app.normalize_config({"wallpaper": "x", "obs_source_name": "屏保"})
        with mock.patch.object(app, "WallpaperController", lambda *a, **k: wp), \
                mock.patch.object(app, "get_process_snapshot", self._proc_snapshot), \
                mock.patch.object(app, "resolve_ws_settings", lambda cfg: ("127.0.0.1", self.server.port, "错误密码")), \
                mock.patch.object(app, "time", FakeTime(self.clock)):
            g = app.Guardian(cfg, {"dir": "fake"}, self.out_lines.append)
            g.wallpaper = wp
            g.poll = 0.5
            g.run(max_iterations=2, sleep_fn=lambda _s: None)
        out = "\n".join(self.out_lines)
        self.assertEqual(wp.calls, ["open", "patrol", "close"])
        self.assertIn("暂时连不上/用不了 OBS WebSocket", out)
        self.assertIn("壁纸窗口仍会保持打开", out)
        self.assertEqual(self.server.requests, [])

    def test_obs_not_running_closes_window_without_connecting(self):
        self.state["running"] = False
        wp = FakeWallpaper(exists=True)
        out = self._run(wp, max_iterations=2)
        self.assertEqual(wp.calls, ["close"])
        self.assertEqual(self.server.connections, 0)
        self.assertEqual(self.server.requests, [])
        self.assertIn("OBS 没有在运行", out)

    def test_obs_starts_later_then_opens(self):
        self.state["running"] = False
        wp = FakeWallpaper(exists=False)
        slept = {"n": 0}

        def sleep_fn(_s):
            slept["n"] += 1
            if slept["n"] == 1:
                self.state["running"] = True

        out = self._run(wp, max_iterations=3, sleep_fn=sleep_fn)
        self.assertEqual(wp.calls, ["open", "patrol", "close"])
        self.assertEqual(self.server.connections, 1)
        self.assertIn("已连上 OBS WebSocket", out)

    def test_disconnect_keeps_wallpaper_open_then_reconnects(self):
        self.server.state["drop_after_response"] = True
        wp = FakeWallpaper(exists=False)

        def sleep_fn(_s):
            self.clock.t += 10.0

        out = self._run(wp, max_iterations=4, sleep_fn=sleep_fn)
        self.assertIn("连接断了", out)
        self.assertIn("壁纸窗口保持打开", out)
        self.assertGreaterEqual(self.server.connections, 2)
        # 中途断线没有关窗；只在 max_iterations 结束后的 finally 里关一次
        self.assertEqual(wp.calls.count("close"), 1)
        self.assertEqual(wp.calls.count("open"), 1)
        self.assertEqual(wp.calls[-1], "close")
        self.assertFalse(wp.exists)

    def test_request_error_keeps_window_until_finally(self):
        wp = FakeWallpaper(exists=False)
        slept = {"n": 0}

        def sleep_fn(_s):
            slept["n"] += 1
            if slept["n"] == 1:
                self.server.state["error"] = (600, "没有找到源")

        out = self._run(wp, max_iterations=3, sleep_fn=sleep_fn)
        self.assertIn("查询 OBS 的“屏保”源失败", out)
        self.assertIn("壁纸窗口仍保持打开", out)
        # 第 2 次起查询失败，没有立刻关窗；只有 finally 关一次
        self.assertEqual(wp.calls, ["open", "patrol", "patrol", "close"])
        # 第 1 轮：查状态、读捕获设置、自动切 WGC；第 2、3 轮：只有查询报错
        self.assertEqual(len(self.server.requests), 5)

    def test_open_failure_cleans_partial_window_and_retries(self):
        wp = FakeWallpaper(exists=False, open_ok=False, leave_on_fail=True)

        def sleep_fn(_s):
            self.clock.t += 5.0

        out = self._run(wp, max_iterations=3, sleep_fn=sleep_fn)
        self.assertGreaterEqual(wp.calls.count("open"), 2)
        self.assertEqual(wp.calls.count("close"), wp.calls.count("open"))
        self.assertIn("3 秒后重试", out)
        self.assertFalse(wp.exists)

    def test_first_loop_replaces_stale_window_then_reopens(self):
        wp = FakeWallpaper(exists=True)
        out = self._run(wp, max_iterations=2)
        # 第一次先关旧窗再按当前配置重开，第二次巡逻，finally 收尾
        self.assertEqual(wp.calls, ["close", "open", "patrol", "close"])
        self.assertIn("先关闭，按当前配置重新开始", out)

    def test_auto_mode_is_switched_to_wgc_once(self):
        # 关键回归：OBS 的“自动”会选 BitBlt，抓屏幕外的壁纸是黑屏；守护应自动切到 WGC。
        wp = FakeWallpaper(exists=False)
        out = self._run(wp, max_iterations=3)
        self.assertEqual(self.server.state["input_settings"]["method"], 2)
        self.assertEqual(self.server.state["input_settings"]["window"],
                         "OBSWallpaper-Screensaver:WPEOverlappedWallpaper:wallpaper64.exe")
        sets = [r for r in self.server.requests if r[0] == "SetInputSettings"]
        self.assertEqual(len(sets), 1)
        self.assertEqual(sets[0][1], {
            "inputName": "屏保",
            "inputSettings": {"method": 2},
            "overlay": True,
        })
        self.assertIn("切换为 WGC", out)
        # 同一连接里不重复读/写设置：3 轮各查一次状态，只额外读一次、写一次
        self.assertEqual(len(self.server.requests), 5)

    def test_explicit_bitblt_is_also_switched_to_wgc(self):
        self.server.state["input_settings"]["method"] = 1
        wp = FakeWallpaper(exists=False)
        self._run(wp, max_iterations=1)
        self.assertEqual(self.server.state["input_settings"]["method"], 2)

    def test_already_wgc_does_not_set_again(self):
        self.server.state["input_settings"]["method"] = 2
        wp = FakeWallpaper(exists=False)
        out = self._run(wp, max_iterations=2)
        self.assertFalse([r for r in self.server.requests if r[0] == "SetInputSettings"])
        self.assertNotIn("切换为 WGC", out)
        self.assertEqual(self.server.state["input_settings"]["method"], 2)

    def test_non_window_capture_source_is_not_modified(self):
        self.server.state["input_kind"] = "ffmpeg_source"
        self.server.state["input_settings"] = {"local_file": "x.mp4"}
        wp = FakeWallpaper(exists=False)
        out = self._run(wp, max_iterations=2)
        self.assertEqual(self.server.state["input_settings"], {"local_file": "x.mp4"})
        self.assertFalse([r for r in self.server.requests if r[0] == "SetInputSettings"])
        self.assertNotIn("切换为 WGC", out)
        # 窗口照样打开并保留
        self.assertEqual(wp.calls, ["open", "patrol", "close"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
