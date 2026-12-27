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
import os
import pathlib
import re
import shutil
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


def _find_newest_main():
    found = []
    for p in BASE.glob("OBS壁纸屏保_v*.py"):
        m = re.match(r"^OBS壁纸屏保_v(\d+(?:\.\d+)*)\.py$", p.name)
        if m:
            found.append((tuple(int(x) for x in m.group(1).split(".")), p))
    if not found:
        raise RuntimeError("找不到主程序 OBS壁纸屏保_v*.py")
    return max(found)[1]


MAIN = _find_newest_main()
_spec = importlib.util.spec_from_file_location("obs_wp_app", MAIN)
app = importlib.util.module_from_spec(_spec)
sys.modules["obs_wp_app"] = app
_spec.loader.exec_module(app)

try:
    import obs_link
except Exception as _exc:  # pragma: no cover - 正常随包一定存在
    obs_link = None
    _OBS_LINK_IMPORT_ERROR = repr(_exc)
else:
    _OBS_LINK_IMPORT_ERROR = ""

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


class FakeTray:
    """假托盘：pump 到第 exit_on_pump 次时模拟用户点了“退出”。"""

    def __init__(self, exit_on_pump=None):
        self.exit_requested = False
        self.pump_calls = 0
        self.close_calls = 0
        self.hwnd = 12345
        self.exit_on_pump = exit_on_pump

    def pump(self):
        self.pump_calls += 1
        if self.exit_on_pump is not None and self.pump_calls >= self.exit_on_pump:
            self.exit_requested = True

    def close(self):
        self.close_calls += 1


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

    def _run(self, wallpaper, max_iterations, sleep_fn=None,
             exit_when_obs_stops=False, start_grace=20.0, close_grace=600.0,
             use_tray=False, tray_factory=None):
        cfg = app.normalize_config({"wallpaper": "x", "obs_source_name": "屏保"})
        with mock.patch.object(app, "WallpaperController", lambda *a, **k: wallpaper), \
                mock.patch.object(app, "get_process_snapshot", self._proc_snapshot), \
                mock.patch.object(app, "resolve_ws_settings", lambda cfg: ("127.0.0.1", self.server.port, "secret")), \
                mock.patch.object(app, "time", FakeTime(self.clock)):
            g = app.Guardian(cfg, {"dir": "fake"}, self.out_lines.append)
            g.wallpaper = wallpaper
            g.poll = 0.5
            g.run(
                max_iterations=max_iterations, sleep_fn=sleep_fn or (lambda _s: None),
                exit_when_obs_stops=exit_when_obs_stops, start_grace=start_grace,
                close_grace=close_grace, use_tray=use_tray, tray_factory=tray_factory,
            )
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

    # ---- 联动模式（--linked）：OBS 关掉后守护自己收尾退出 ----
    def test_linked_exits_and_closes_window_after_obs_stops(self):
        wp = FakeWallpaper(exists=False)
        slept = {"n": 0}

        def sleep_fn(_seconds):
            slept["n"] += 1
            if slept["n"] == 1:
                self.state["running"] = False

        out = self._run(
            wp, max_iterations=10, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=5.0, close_grace=0.0,
        )
        self.assertEqual(wp.calls, ["open", "close"])
        self.assertFalse(wp.exists)
        self.assertEqual(slept["n"], 1)  # 第二轮发现 OBS 没了就直接退出，不再空转
        self.assertIn("OBS 已退出", out)
        self.assertIn("自动结束", out)

    def test_linked_times_out_if_obs_never_appears(self):
        self.state["running"] = False
        wp = FakeWallpaper(exists=True)

        def sleep_fn(seconds):
            self.clock.t += seconds

        out = self._run(
            wp, max_iterations=20, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=1.0,
        )
        self.assertEqual(wp.calls, ["close"])
        self.assertTrue(wp.calls and wp.calls[-1] == "close")
        self.assertIn("等了 1 秒", out)
        self.assertIn("自动退出", out)
        self.assertNotIn("OBS 已退出", out)

    def test_linked_waits_during_grace_and_runs_when_obs_appears(self):
        self.state["running"] = False
        wp = FakeWallpaper(exists=False)
        slept = {"n": 0}

        def sleep_fn(seconds):
            slept["n"] += 1
            self.clock.t += seconds
            if slept["n"] == 1:
                self.state["running"] = True

        out = self._run(
            wp, max_iterations=2, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=5.0,
        )
        self.assertEqual(wp.calls[0], "open")
        self.assertEqual(wp.calls[-1], "close")
        self.assertNotIn("自动退出", out)
        self.assertNotIn("OBS 已退出", out)

    def test_linked_keeps_tray_then_exits_after_10_minutes_with_1s_polls(self):
        wp = FakeWallpaper(exists=False)
        tray = FakeTray()
        slept = []

        def sleep_fn(seconds):
            slept.append(seconds)
            self.clock.t += seconds
            if len(slept) == 1:
                self.state["running"] = False

        out = self._run(
            wp, max_iterations=700, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=5.0,
            use_tray=True, tray_factory=lambda: tray,
        )
        # 发现 OBS 关闭后立刻收起壁纸窗口；10 分钟内不重开、不退出（托盘还在）。
        self.assertEqual(wp.calls, ["open", "close"])
        self.assertFalse(wp.exists)
        self.assertEqual(slept[0], 0.5)               # 第一轮：OBS 在，正常轮询
        self.assertEqual(slept[1:], [1.0] * 600)      # OBS 关闭后：每秒检查，满 600 秒才退出
        self.assertEqual(tray.close_calls, 1)
        self.assertEqual(tray.pump_calls, 602)        # 602 轮循环每轮都处理托盘消息
        self.assertIn("保留 10 分钟（每秒检查一次）", out)
        self.assertIn("已连续关闭 600 秒（满 10 分钟）", out)
        self.assertIn("自动退出", out)
        self.assertIn("托盘图标一起收起", out)

    def test_linked_resumes_if_obs_returns_during_10_minute_grace(self):
        wp = FakeWallpaper(exists=False)
        tray = FakeTray()
        slept = []
        absent_polls = {"n": 0}

        def sleep_fn(seconds):
            slept.append(seconds)
            self.clock.t += seconds
            if len(slept) == 1:
                self.state["running"] = False
            elif seconds == 1.0:
                absent_polls["n"] += 1
                if absent_polls["n"] == 3:
                    self.state["running"] = True

        out = self._run(
            wp, max_iterations=6, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=5.0,
            use_tray=True, tray_factory=lambda: tray,
        )
        # 第一次关窗只是在 OBS 缺席时收起；OBS 回来后重新开窗并巡逻，最后测试收尾再关一次。
        self.assertEqual(wp.calls, ["open", "close", "open", "patrol", "close"])
        self.assertEqual(absent_polls["n"], 3)
        self.assertEqual(slept[1:4], [1.0, 1.0, 1.0])
        self.assertEqual(tray.close_calls, 1)         # 全程只有一个托盘实例，直到最后收尾才移除
        self.assertIn("OBS 已重新运行", out)
        self.assertNotIn("已连续关闭", out)           # 没有走到超时退出
        self.assertNotIn("托盘图标一起收起", out)
        self.assertIn("壁纸窗口已打开", out)

    def test_tray_exit_closes_wallpaper_immediately_without_touching_obs(self):
        wp = FakeWallpaper(exists=False)
        tray = FakeTray(exit_on_pump=2)
        out = self._run(
            wp, max_iterations=20, exit_when_obs_stops=True, start_grace=5.0,
            use_tray=True, tray_factory=lambda: tray,
        )
        self.assertEqual(wp.calls, ["open", "close"])  # 只做了第一轮，没有继续等 OBS
        self.assertFalse(wp.exists)
        self.assertEqual(tray.pump_calls, 2)
        self.assertEqual(tray.close_calls, 1)
        self.assertEqual(len(self.server.requests), 3)
        self.assertIn("收到托盘退出请求", out)
        self.assertIn("OBS 没有被关闭", out)
        self.assertNotIn("OBS 已退出", out)

    def test_tray_failure_is_non_fatal_and_logged(self):
        wp = FakeWallpaper(exists=False)
        self.out_lines.clear()

        def bad_tray():
            raise OSError("模拟：任务栏不可用")

        out = self._run(wp, max_iterations=1, use_tray=True, tray_factory=bad_tray)
        self.assertEqual(wp.calls, ["open", "close"])
        self.assertIn("托盘图标没能创建", out)
        self.assertIn("模拟：任务栏不可用", out)
        self.assertIn("打开壁纸窗口", out)

    def test_manual_mode_waits_for_obs_without_start_timeout(self):
        # 手动启动时 OBS 还没开：可以一直等（这里每次前进 100 秒，远超联动 20 秒上限）。
        self.state["running"] = False
        wp = FakeWallpaper(exists=False)
        slept = {"n": 0}

        def sleep_fn(seconds):
            slept["n"] += 1
            self.clock.t += 100.0
            if slept["n"] == 2:
                self.state["running"] = True

        out = self._run(
            wp, max_iterations=3, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=None,
            use_tray=True, tray_factory=lambda: FakeTray(),
        )
        # 两次“没看到 OBS”的等待后 OBS 出现，第三轮打开并巡检（轮末还有一次常规轮询间隔）。
        self.assertEqual(slept["n"], 3)
        self.assertEqual(wp.calls, ["open", "close"])
        self.assertNotIn("等了", out)
        self.assertNotIn("自动退出", out)

    def test_manual_mode_auto_exits_after_10_minutes_of_obs_being_closed(self):
        # 手动启动也一样：看到过 OBS 后它关闭，先收起壁纸窗口；保留 10 分钟、每秒检查，超时自动退。
        wp = FakeWallpaper(exists=False)
        tray = FakeTray()
        slept = []

        def sleep_fn(seconds):
            slept.append(seconds)
            self.clock.t += seconds
            if len(slept) == 1:
                self.state["running"] = False

        out = self._run(
            wp, max_iterations=700, sleep_fn=sleep_fn,
            exit_when_obs_stops=True, start_grace=None,
            use_tray=True, tray_factory=lambda: tray,
        )
        self.assertEqual(wp.calls, ["open", "close"])
        self.assertEqual(slept[0], 0.5)
        self.assertEqual(slept[1:], [1.0] * 600)
        self.assertEqual(tray.close_calls, 1)
        self.assertIn("保留 10 分钟（每秒检查一次）", out)
        self.assertIn("已连续关闭 600 秒（满 10 分钟）", out)
        self.assertIn("自动退出", out)
        self.assertIn("托盘图标一起收起", out)

    @unittest.skipUnless(sys.platform == "win32", "Windows named mutex only")
    def test_guardian_mutex_blocks_duplicate_and_releases(self):
        name = f"Local\\OBSWp_Test_{os.getpid()}_{time.time_ns()}"
        h1 = app.acquire_guardian_mutex(name)
        self.assertTrue(h1)
        try:
            self.assertIsNone(app.acquire_guardian_mutex(name))
        finally:
            app.release_guardian_mutex(h1)
        h3 = app.acquire_guardian_mutex(name)
        self.assertTrue(h3)
        app.release_guardian_mutex(h3)


@unittest.skipUnless(sys.platform == "win32", "托盘图标是 Windows API")
class TrayIconTests(unittest.TestCase):
    def test_only_button_up_events_open_the_menu(self):
        tray = app.TrayIcon.__new__(app.TrayIcon)
        tray._taskbar_created_msg = 0
        tray._nid = None
        shown = []
        tray._show_menu = lambda hwnd: shown.append(hwnd)
        # 悬停、按下、双击、右键菜单通知都不能弹菜单，否则会连弹两次或误弹。
        for event in (0x0200, 0x0201, app.WM_LBUTTONDBLCLK, app.WM_CONTEXTMENU):
            self.assertEqual(tray._wndproc(1234, app.TRAY_CALLBACK_MESSAGE, 1, event), 0)
            self.assertEqual(shown, [])
        for event in (app.WM_LBUTTONUP, app.WM_RBUTTONUP):
            self.assertEqual(tray._wndproc(1234, app.TRAY_CALLBACK_MESSAGE, 1, event), 0)
            self.assertEqual(shown[-1], 1234)
        self.assertEqual(shown, [1234, 1234])

    def test_real_tray_icon_create_pump_command_and_close(self):
        tray = app.TrayIcon("OBS壁纸屏保 v0.3.1 自动测试图标")
        try:
            self.assertTrue(tray.hwnd)
            self.assertTrue(tray._icon_added)
            self.assertFalse(tray.exit_requested)
            tray.pump()
            self.assertFalse(tray.exit_requested)
            # 模拟菜单命令消息：只置退出标志，不直接杀进程。
            self.assertTrue(app.user32.PostMessageW(tray.hwnd, app.WM_COMMAND, app.TRAY_EXIT_COMMAND, 0))
            tray.pump()
            self.assertTrue(tray.exit_requested)
        finally:
            tray.close()
        self.assertFalse(tray._icon_added)
        self.assertIsNone(tray.hwnd)
        tray.close()  # 重复清理必须安全
        # 同一进程里可以再次创建（验证窗口类已正确注销、没有残留）
        again = app.TrayIcon("再次创建")
        try:
            self.assertTrue(again.hwnd)
            self.assertTrue(again._icon_added)
        finally:
            again.close()


class MainTrayWiringTests(unittest.TestCase):
    def _invoke(self, argv):
        calls = []

        class FakeGuardian:
            def __init__(self, *args, **kwargs):
                pass

            def run(self, **kwargs):
                calls.append(kwargs)

        cfg = app.normalize_config({"wallpaper": "x", "obs_source_name": "屏保"})
        with mock.patch.object(app, "setup_logging"), \
                mock.patch.object(app, "load_config", return_value=cfg), \
                mock.patch.object(app, "describe_wallpaper", return_value={"title": "x"}), \
                mock.patch.object(app, "_we_for", return_value={"dir": "fake"}), \
                mock.patch.object(app, "acquire_guardian_mutex", return_value=123), \
                mock.patch.object(app, "release_guardian_mutex") as released, \
                mock.patch.object(app, "Guardian", FakeGuardian):
            rc = app.main(argv)
        self.assertEqual(rc, 0)
        released.assert_called_once_with(123)
        return calls

    def test_manual_run_turns_on_tray_and_keeps_waiting(self):
        calls = self._invoke(["--run"])
        self.assertEqual(calls, [{
            "exit_when_obs_stops": True,
            "start_grace": None,
            "close_grace": app.LINKED_STOP_GRACE_SECONDS,
            "use_tray": True,
        }])
        self.assertEqual(app.LINKED_STOP_GRACE_SECONDS, 600.0)
        self.assertEqual(app.LINKED_ABSENT_POLL_SECONDS, 1.0)

    def test_linked_run_turns_on_tray_and_uses_10_minute_grace(self):
        calls = self._invoke(["--linked"])
        self.assertEqual(calls, [{
            "exit_when_obs_stops": True,
            "start_grace": 20.0,
            "close_grace": app.LINKED_STOP_GRACE_SECONDS,
            "use_tray": True,
        }])
        self.assertEqual(app.LINKED_STOP_GRACE_SECONDS, 600.0)
        self.assertEqual(app.LINKED_ABSENT_POLL_SECONDS, 1.0)
        self.assertEqual(app.APP_VERSION, "0.3.1")


@unittest.skipUnless(
    sys.platform == "win32" and obs_link is not None,
    "快捷方式关联测试需要 Windows 和同目录的 obs_link.py" + ("：" + _OBS_LINK_IMPORT_ERROR if _OBS_LINK_IMPORT_ERROR else ""),
)
class ObsLinkTests(unittest.TestCase):
    """快捷方式关联测试只在临时目录里操作，绝不碰真实桌面/任务栏。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="obs_link_unit_"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.dirs = {
            "desktop": self.tmp / "Desktop",
            "taskbar": self.tmp / "TaskBar",
            "start_menu": self.tmp / "Programs",
        }
        for folder in self.dirs.values():
            folder.mkdir(parents=True)
        self.obs_dir = self.tmp / "OBS"
        self.obs_dir.mkdir()
        self.obs_exe = self.obs_dir / "obs64.exe"
        self.obs_exe.write_bytes(b"fake-obs-for-link-test")
        self.pyw_dir = self.tmp / "Python"
        self.pyw_dir.mkdir()
        self.pyw = self.pyw_dir / "pythonw.exe"
        self.pyw.write_bytes(b"fake-pythonw-for-link-test")
        self.py = self.pyw_dir / "python.exe"
        self.py.write_bytes(b"fake-python-for-link-test")
        self.state = self.tmp / "state" / "obs_link_state.json"
        self.backup = self.tmp / "state" / "obs_link_backups"
        self.launcher = BASE / "obs_link.py"
        obs_link.write_shortcut(
            self.dirs["desktop"] / "OBS.lnk", str(self.obs_exe), "--original",
            str(self.obs_dir), f"{self.obs_exe},0", "原版 OBS", 1,
        )
        shutil.copy2(self.dirs["desktop"] / "OBS.lnk", self.dirs["taskbar"] / "OBS.lnk")
        self.orig_desktop = (self.dirs["desktop"] / "OBS.lnk").read_bytes()
        self.orig_taskbar = (self.dirs["taskbar"] / "OBS.lnk").read_bytes()

    def _link(self):
        msgs = []
        rc = obs_link.link_shortcuts(
            str(self.obs_exe), dirs=self.dirs, state_path=self.state,
            backup_dir=self.backup, pythonw=str(self.pyw),
            python=str(self.py), picker_icon=f"{self.obs_exe},0",
            launcher_path=self.launcher, out=lambda *a: msgs.append(" ".join(str(x) for x in a)),
        )
        return rc, "\n".join(msgs)

    def test_link_is_idempotent_and_unlink_restores_original_bytes(self):
        rc, out = self._link()
        self.assertEqual(rc, 0, out)
        paths = [
            self.dirs["desktop"] / "OBS.lnk",
            self.dirs["taskbar"] / "OBS.lnk",
            self.dirs["start_menu"] / "OBS Studio.lnk",
        ]
        infos = obs_link.read_shortcuts(paths)
        self.assertEqual(len(infos), 3)
        for info in infos.values():
            self.assertEqual(info["target"].lower(), str(self.pyw).lower())
            self.assertIn("obs_link.py", info["arguments"])
            self.assertTrue(info["arguments"].endswith("--start"))
            self.assertEqual(info["working_directory"], str(BASE))
            self.assertEqual(info["icon_location"].lower(), f"{self.obs_exe},0".lower())
        desk_info = obs_link.read_shortcuts([paths[0]])[os.path.normcase(os.path.abspath(str(paths[0])))]
        self.assertEqual(desk_info["description"], "原版 OBS")

        state = obs_link._load_state(self.state)
        self.assertIsNotNone(state)
        self.assertEqual(len(state["shortcuts"]), 5)
        self.assertEqual([e["created"] for e in state["shortcuts"]].count(False), 2)
        self.assertEqual([e["created"] for e in state["shortcuts"]].count(True), 3)
        picker_paths = [
            self.dirs["desktop"] / "换壁纸.lnk",
            self.dirs["start_menu"] / "换壁纸.lnk",
        ]
        picker_infos = obs_link.read_shortcuts(picker_paths)
        self.assertEqual(len(picker_infos), 2)
        for path in picker_paths:
            info = picker_infos[os.path.normcase(os.path.abspath(str(path)))]
            self.assertEqual(info["target"].lower(), str(self.py).lower())
            self.assertIn("obs_link.py", info["arguments"])
            self.assertTrue(info["arguments"].endswith("--pick-wallpaper"))
            self.assertNotIn("pythonw.exe", info["arguments"].lower())
            self.assertEqual(info["working_directory"], str(BASE))
            self.assertEqual(info["icon_location"].lower(), f"{self.obs_exe},0".lower())
            self.assertEqual(info["description"], obs_link.PICKER_DESCRIPTION)
        backup_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.backup.glob("*")}
        self.assertEqual(len(backup_hashes), 2)
        self.assertEqual((self.backup / "desktop_0_OBS.lnk.bak").read_bytes(), self.orig_desktop)

        # 再点一次“一键关联”：不重复备份、不重复添加，只刷新到当前程序位置
        rc2, out2 = self._link()
        self.assertEqual(rc2, 0, out2)
        self.assertIn("已经关联过", out2)
        self.assertEqual(len(obs_link._load_state(self.state)["shortcuts"]), 5)
        self.assertEqual(
            {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.backup.glob("*")},
            backup_hashes,
        )
        status_msgs = []
        self.assertEqual(obs_link.status_shortcuts(state_path=self.state, out=status_msgs.append), 0)
        self.assertEqual(sum("正常" in line for line in status_msgs), 5)

        unlink_msgs = []
        rc3 = obs_link.unlink_shortcuts(state_path=self.state, backup_dir=self.backup, launcher_path=self.launcher, out=unlink_msgs.append)
        self.assertEqual(rc3, 0, unlink_msgs)
        self.assertEqual((self.dirs["desktop"] / "OBS.lnk").read_bytes(), self.orig_desktop)
        self.assertEqual((self.dirs["taskbar"] / "OBS.lnk").read_bytes(), self.orig_taskbar)
        self.assertFalse(paths[2].exists())
        self.assertFalse(picker_paths[0].exists())
        self.assertFalse(picker_paths[1].exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.backup.exists())

    def test_picker_does_not_overwrite_foreign_link(self):
        foreign = self.dirs["desktop"] / "换壁纸.lnk"
        obs_link.write_shortcut(
            foreign, r"C:\Windows\System32\notepad.exe", "我的笔记", str(self.tmp), "notepad.exe,0", "别人的快捷方式", 1,
        )
        foreign_bytes = foreign.read_bytes()
        rc, out = self._link()
        self.assertEqual(rc, 0, out)
        # 同名的别人的文件绝对不动；自动改用备用名字。
        self.assertEqual(foreign.read_bytes(), foreign_bytes)
        fallback = self.dirs["desktop"] / "换壁纸 (OBS屏保).lnk"
        self.assertTrue(fallback.exists())
        info = obs_link.read_shortcuts([fallback])[os.path.normcase(os.path.abspath(str(fallback)))]
        self.assertIn("--pick-wallpaper", info["arguments"])
        # 开始菜单没有重名，直接用最好记的名字。
        self.assertTrue((self.dirs["start_menu"] / "换壁纸.lnk").exists())
        msgs = []
        self.assertEqual(obs_link.unlink_shortcuts(state_path=self.state, backup_dir=self.backup, launcher_path=self.launcher, out=msgs.append), 0, msgs)
        self.assertEqual(foreign.read_bytes(), foreign_bytes)
        self.assertFalse(fallback.exists())
        self.assertFalse((self.dirs["start_menu"] / "换壁纸.lnk").exists())

    def test_v010_state_gets_picker_shortcuts_added(self):
        from_old = self._link()
        self.assertEqual(from_old[0], 0, from_old[1])
        state = obs_link._load_state(self.state)
        # 模拟 v0.1.0：记录里只有 3 个 OBS 入口，没有“换壁纸”。
        state["shortcuts"] = [e for e in state["shortcuts"] if e.get("role") != "picker"]
        state["version"] = 1
        state.pop("python", None)
        obs_link._atomic_write_json(self.state, state)
        for folder in ("desktop", "start_menu"):
            (self.dirs[folder] / "换壁纸.lnk").unlink()
        backup_before = {p.name: p.read_bytes() for p in self.backup.glob("*")}
        rc, out = self._link()
        self.assertEqual(rc, 0, out)
        self.assertIn("已经关联过", out)
        new_state = obs_link._load_state(self.state)
        self.assertEqual(len(new_state["shortcuts"]), 5)
        self.assertEqual([e.get("role") for e in new_state["shortcuts"]].count("picker"), 2)
        self.assertEqual({p.name: p.read_bytes() for p in self.backup.glob("*")}, backup_before)
        self.assertTrue((self.dirs["desktop"] / "换壁纸.lnk").exists())
        self.assertTrue((self.dirs["start_menu"] / "换壁纸.lnk").exists())


class ExeShortcutTests(unittest.TestCase):
    """v0.3.0 独立 EXE 模式：快捷方式直接指向 EXE，不依赖 Python；旧关联可平滑升级。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="obs_link_exe_"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.dirs = {
            "desktop": self.tmp / "Desktop",
            "taskbar": self.tmp / "TaskBar",
            "start_menu": self.tmp / "Programs",
        }
        for folder in self.dirs.values():
            folder.mkdir(parents=True)
        self.obs_dir = self.tmp / "OBS"
        self.obs_dir.mkdir()
        self.obs_exe = self.obs_dir / "obs64.exe"
        self.obs_exe.write_bytes(b"fake-obs-for-exe-link-test")
        self.app_dir = self.tmp / "App"
        self.app_dir.mkdir()
        self.console = self.app_dir / obs_link.EXE_CONSOLE_NAME
        self.console.write_bytes(b"fake-console-exe-for-link-test")
        self.background = self.app_dir / obs_link.EXE_BACKGROUND_NAME
        self.background.write_bytes(b"fake-background-exe-for-link-test")
        self.py_dir = self.tmp / "Python"
        self.py_dir.mkdir()
        self.pyw = self.py_dir / "pythonw.exe"
        self.pyw.write_bytes(b"fake-pythonw")
        self.py = self.py_dir / "python.exe"
        self.py.write_bytes(b"fake-python")
        self.state = self.tmp / "state" / "obs_link_state.json"
        self.backup = self.tmp / "state" / "obs_link_backups"
        obs_link.write_shortcut(
            self.dirs["desktop"] / "OBS.lnk", str(self.obs_exe), "--original",
            str(self.obs_dir), f"{self.obs_exe},0", "原版 OBS", 1,
        )
        shutil.copy2(self.dirs["desktop"] / "OBS.lnk", self.dirs["taskbar"] / "OBS.lnk")
        self.orig_desktop = (self.dirs["desktop"] / "OBS.lnk").read_bytes()
        self.orig_taskbar = (self.dirs["taskbar"] / "OBS.lnk").read_bytes()

    def _link_exe(self):
        msgs = []
        rc = obs_link.link_shortcuts(
            str(self.obs_exe), dirs=self.dirs, state_path=self.state, backup_dir=self.backup,
            pythonw=str(self.background), python=str(self.console),
            picker_icon=f"{self.obs_exe},0", launcher_path=self.console,
            out=lambda *a: msgs.append(" ".join(str(x) for x in a)),
        )
        return rc, "\n".join(msgs)

    def _link_python(self):
        msgs = []
        rc = obs_link.link_shortcuts(
            str(self.obs_exe), dirs=self.dirs, state_path=self.state, backup_dir=self.backup,
            pythonw=str(self.pyw), python=str(self.py),
            picker_icon=f"{self.obs_exe},0", launcher_path=BASE / "obs_link.py",
            out=lambda *a: msgs.append(" ".join(str(x) for x in a)),
        )
        return rc, "\n".join(msgs)

    @staticmethod
    def _read(path):
        return obs_link.read_shortcuts([path])[os.path.normcase(os.path.abspath(str(path)))]

    def test_exe_shortcuts_need_no_python_and_unlink_restores(self):
        rc, out = self._link_exe()
        self.assertEqual(rc, 0, out)
        obs_paths = [
            self.dirs["desktop"] / "OBS.lnk",
            self.dirs["taskbar"] / "OBS.lnk",
            self.dirs["start_menu"] / "OBS Studio.lnk",
        ]
        for path in obs_paths:
            info = self._read(path)
            self.assertEqual(info["target"].lower(), str(self.background).lower())
            self.assertEqual(info["arguments"], "--start")
            self.assertEqual(info["working_directory"], str(self.app_dir))
            self.assertNotIn("python", info["target"].lower())
            self.assertNotIn(".py", info["arguments"].lower())
            self.assertEqual(info["icon_location"].lower(), f"{self.obs_exe},0".lower())
        picker_paths = [
            self.dirs["desktop"] / "换壁纸.lnk",
            self.dirs["start_menu"] / "换壁纸.lnk",
        ]
        for path in picker_paths:
            info = self._read(path)
            self.assertEqual(info["target"].lower(), str(self.console).lower())
            self.assertEqual(info["arguments"], "--pick-wallpaper")
            self.assertEqual(info["working_directory"], str(self.app_dir))
            self.assertNotIn("python", info["target"].lower())
            self.assertEqual(info["icon_location"].lower(), f"{self.obs_exe},0".lower())
            self.assertEqual(info["description"], obs_link.PICKER_DESCRIPTION)

        state = obs_link._load_state(self.state)
        self.assertEqual(state["version"], 3)
        self.assertEqual(state["launcher"], str(self.console.resolve()))
        self.assertEqual(len(state["shortcuts"]), 5)
        msgs = []
        self.assertEqual(obs_link.status_shortcuts(state_path=self.state, out=msgs.append), 0)
        self.assertEqual(sum("正常" in line for line in msgs), 5)

        # 后台 EXE 不能拿来当 OBS 入口（那样会弹黑框）；只有「后台」EXE + --start 才算我们的。
        self.assertFalse(obs_link.is_our_link(
            {"target": str(self.console), "arguments": "--start"}, self.console,
        ))
        self.assertTrue(obs_link.is_our_link(
            {"target": str(self.background), "arguments": "--start"}, self.console,
        ))
        self.assertFalse(obs_link.is_our_picker_link(
            {"target": str(self.background), "arguments": "--pick-wallpaper"}, self.console,
        ))

        rc2, out2 = self._link_exe()
        self.assertEqual(rc2, 0, out2)
        self.assertIn("已经关联过", out2)
        self.assertEqual(len(obs_link._load_state(self.state)["shortcuts"]), 5)
        unlink_msgs = []
        rc3 = obs_link.unlink_shortcuts(
            state_path=self.state, backup_dir=self.backup, launcher_path=self.console, out=unlink_msgs.append,
        )
        self.assertEqual(rc3, 0, unlink_msgs)
        self.assertEqual((self.dirs["desktop"] / "OBS.lnk").read_bytes(), self.orig_desktop)
        self.assertEqual((self.dirs["taskbar"] / "OBS.lnk").read_bytes(), self.orig_taskbar)
        self.assertFalse(obs_paths[2].exists())
        self.assertFalse(picker_paths[0].exists())
        self.assertFalse(picker_paths[1].exists())
        self.assertFalse(self.state.exists())

    def test_old_python_shortcuts_upgrade_to_exe_without_rebackup(self):
        rc, out = self._link_python()
        self.assertEqual(rc, 0, out)
        self.assertIn("pythonw.exe", self._read(self.dirs["desktop"] / "OBS.lnk")["target"].lower())
        state = obs_link._load_state(self.state)
        state["version"] = 2  # 模拟 v0.2.0 留下的记录
        obs_link._atomic_write_json(self.state, state)
        backup_before = {p.name: p.read_bytes() for p in self.backup.glob("*")}

        rc2, out2 = self._link_exe()
        self.assertEqual(rc2, 0, out2)
        self.assertIn("已经关联过", out2)
        self.assertEqual(len(obs_link._load_state(self.state)["shortcuts"]), 5)
        self.assertEqual({p.name: p.read_bytes() for p in self.backup.glob("*")}, backup_before)
        self.assertEqual(self._read(self.dirs["desktop"] / "OBS.lnk")["target"].lower(), str(self.background).lower())
        self.assertEqual(self._read(self.dirs["desktop"] / "OBS.lnk")["arguments"], "--start")
        self.assertEqual(self._read(self.dirs["desktop"] / "换壁纸.lnk")["target"].lower(), str(self.console).lower())
        self.assertEqual(self._read(self.dirs["desktop"] / "换壁纸.lnk")["arguments"], "--pick-wallpaper")
        msgs = []
        self.assertEqual(obs_link.status_shortcuts(state_path=self.state, out=msgs.append), 0)

    def test_frozen_entry_uses_bundled_main_and_exe_commands(self):
        fake_main = types.ModuleType("obs_wp_main")
        fake_main.marker = "bundled"
        with mock.patch.dict(sys.modules, {"obs_wp_main": fake_main}), mock.patch.object(obs_link, "IS_FROZEN", True):
            module, main_path = obs_link.load_main_module()
            self.assertIs(module, fake_main)
            self.assertEqual(main_path, pathlib.Path(sys.executable).resolve())
            self.assertEqual(obs_link.pythonw_path().name, obs_link.EXE_BACKGROUND_NAME)
            self.assertEqual(obs_link.python_console_path().name, obs_link.EXE_CONSOLE_NAME)

        # 独立 EXE 版 --start：在本进程直接进入联动守护，不再启动第二个自己。
        # 之前二次启动 PyInstaller 单文件副本会在退出时留下解压目录并弹警告框。
        for running, expect_popen in ((True, 0), (False, 1)):
            with self.subTest(obs_running=running):
                rows = [types.SimpleNamespace(name="obs64.exe")] if running else []
                guard_calls = []
                fake_module = types.SimpleNamespace(
                    load_config=lambda _path: {"obs_path": str(self.obs_exe)},
                    discover_obs=lambda _p: str(self.obs_exe),
                    get_process_snapshot=lambda: rows,
                    OBS_PROCESS_NAMES=("obs64.exe",),
                    main=lambda argv: guard_calls.append(list(argv)) or 7,
                )
                calls = []

                def fake_popen(args, **kwargs):
                    calls.append((list(args), kwargs))
                    return types.SimpleNamespace(pid=7000 + len(calls))

                with mock.patch.object(obs_link, "IS_FROZEN", True):
                    rc = obs_link.start_linked(
                        base_dir=self.tmp, pythonw=str(self.background), popen=fake_popen, module=fake_module,
                    )
                self.assertEqual(rc, 7)
                self.assertEqual(guard_calls, [["--linked"]])
                self.assertEqual(len(calls), expect_popen)  # 只可能拉起 OBS 本身
                if expect_popen:
                    self.assertEqual(calls[0][0], [str(self.obs_exe)])
                log = (self.tmp / "logs" / "联动启动日志.log").read_text(encoding="utf-8")
                self.assertIn("转入联动守护（同一进程）", log)
                self.assertIn("返回码=7", log)


class WallpaperPickerTests(unittest.TestCase):
    """v0.2.0 桌面「换壁纸」的清单选择、筛选和回执等待（不启动 WE/OBS）。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="obs_picker_unit_"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.config_path = self.tmp / "config.json"
        self.entries = [
            app.WallpaperEntry(str(self.tmp / "a" / "project.json"), "星空壁纸", "scene", "scene.json", "steam", "project.json"),
            app.WallpaperEntry(str(self.tmp / "b" / "project.json"), "熔岩火焰", "video", "video.mp4", "local", "project.json"),
            app.WallpaperEntry(str(self.tmp / "c" / "project.json"), "赛博城市", "web", "index.html", "workshop", "project.json"),
        ]
        self.titles = {e.project: e.title for e in self.entries}
        self.out_lines = []

    def _make_cfg(self, wallpaper=None, generation=0):
        cfg = app.normalize_config({"wallpaper": str(wallpaper if wallpaper is not None else self.entries[0].project),
                                    "wallpaper_generation": generation, "obs_source_name": "屏保"})
        app.save_config(cfg, self.config_path)
        return cfg

    def _run(self, cfg, answers, guardian_running=False, sleep_fn=time.sleep, wait_seconds=45.0):
        answers = iter(list(answers))

        def fake_ask(_prompt):
            try:
                return next(answers)
            except StopIteration as exc:
                raise EOFError from exc

        with mock.patch.object(app, "discover_wallpapers", return_value=[app.WallpaperEntry(**e.__dict__) for e in self.entries]), \
                mock.patch.object(app, "describe_wallpaper", side_effect=lambda p: {"title": self.titles.get(str(p), "（未知）")}):
            rc = app.run_wallpaper_picker(
                cfg, config_path=self.config_path, we={"dir": str(self.tmp)}, out=lambda *a: self.out_lines.append(" ".join(str(x) for x in a)),
                ask=fake_ask, poll_interval=0.25, wait_seconds=wait_seconds,
                guardian_running_fn=(lambda: guardian_running) if not callable(guardian_running) else guardian_running,
                sleep_fn=sleep_fn,
            )
        return rc, "\n".join(self.out_lines)

    def test_filter_matches_title_type_and_origin_case_insensitively(self):
        self.assertEqual([e.title for e in app.filter_wallpapers(self.entries, "")], ["星空壁纸", "熔岩火焰", "赛博城市"])
        self.assertEqual([e.title for e in app.filter_wallpapers(self.entries, "火")], ["熔岩火焰"])
        self.assertEqual([e.title for e in app.filter_wallpapers(self.entries, "local 视频")], ["熔岩火焰"])
        self.assertEqual([e.title for e in app.filter_wallpapers(self.entries, "WORKSHOP web")], ["赛博城市"])
        self.assertEqual(app.filter_wallpapers(self.entries, "不存在"), [])

    def test_picker_saves_choice_when_guardian_not_running_and_marks_current(self):
        cfg = self._make_cfg()
        rc, out = self._run(cfg, ["火", "1"], guardian_running=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("★ [场景][steam] 星空壁纸", out)
        self.assertIn("筛选“火”找到 1 张", out)
        self.assertIn("已选择：熔岩火焰（视频）", out)
        self.assertIn("后台守护现在没在运行", out)
        disk = app.load_config(self.config_path)
        self.assertEqual(disk["wallpaper"], self.entries[1].project)
        self.assertEqual(disk["wallpaper_generation"], 1)

        disk = app.load_config(self.config_path)
        self.out_lines.clear()
        rc2, out2 = self._run(disk, ["火", "1"], guardian_running=False)
        self.assertEqual(rc2, 0, out2)
        self.assertIn("当前壁纸：熔岩火焰", out2)
        self.assertIn("★ [视频][local] 熔岩火焰", out2)
        self.assertIn("当前已经在用这张壁纸", out2)
        self.assertEqual(app.load_config(self.config_path)["wallpaper_generation"], 1)

    def test_picker_reports_switched_and_rolled_back_receipts(self):
        cfg = self._make_cfg()
        app.write_switch_status(1, "switched", self.entries[1].project, "ok", self.config_path)
        rc, out = self._run(cfg, ["2"], guardian_running=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("已切换成功", out)
        self.assertEqual(app.load_config(self.config_path)["wallpaper_generation"], 1)
        self.assertEqual(app.load_config(self.config_path)["wallpaper"], self.entries[1].project)

        self.out_lines.clear()
        cfg2 = self._make_cfg(generation=10)
        def fake_read_with_rollback(path=None):
            # 模拟真实守护：发现新壁纸打不开 → 把配置改回旧壁纸、代数加 1，并留下回执。
            current = app.load_config(self.config_path)
            if current["wallpaper_generation"] == 11:
                current["wallpaper"] = self.entries[0].project
                current["wallpaper_generation"] = 12
                app.save_config(current, self.config_path)
            return {"generation": 11, "status": "rolled_back", "wallpaper": self.entries[0].project,
                    "message": "新壁纸打不开", "updated_at": "2026-12-27 00:00:00"}

        with mock.patch.object(app, "read_switch_status", side_effect=fake_read_with_rollback):
            rc2, out2 = self._run(cfg2, ["3"], guardian_running=True)
        self.assertEqual(rc2, 1, out2)
        self.assertIn("换壁纸失败，已自动退回原来的壁纸", out2)
        self.assertIn("原因：新壁纸打不开", out2)
        rolled_back = app.load_config(self.config_path)
        self.assertEqual((rolled_back["wallpaper"], rolled_back["wallpaper_generation"]), (self.entries[0].project, 12))

    def test_picker_reports_queued_and_timeout(self):
        cfg = self._make_cfg()
        app.write_switch_status(1, "queued", self.entries[1].project, "OBS 当前没有运行，下次启动时生效。", self.config_path)
        rc, out = self._run(cfg, ["2"], guardian_running=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("已保存。OBS 当前没有运行", out)

        self.out_lines.clear()
        cfg2 = self._make_cfg(generation=20)
        clock = {"t": 0.0}

        def fake_sleep(seconds):
            clock["t"] += seconds

        with mock.patch.object(app.time, "monotonic", side_effect=lambda: clock["t"]):
            rc2, out2 = self._run(cfg2, ["2"], guardian_running=True, sleep_fn=fake_sleep, wait_seconds=1.0)
        self.assertEqual(rc2, 0, out2)
        self.assertIn("暂时没收到后台守护的回执", out2)


class GuardianHotSwitchTests(unittest.TestCase):
    """v0.2.0 守护热切换：不重启 OBS、不改窗口标题，切换失败退回旧壁纸。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="obs_hot_switch_"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.config_path = self.tmp / "config.json"
        self.old = str(self.tmp / "old" / "project.json")
        self.new = str(self.tmp / "new" / "project.json")
        self.out_lines = []

    def _setup(self, old_open=("ok",), new_open=("ok",), old_close_ok=True, new_close_ok=True, old_exists=True):
        plans = {self.old: list(old_open), self.new: list(new_open)}
        close_ok = {self.old: old_close_ok, self.new: new_close_ok}
        created = []

        class HotWallpaper:
            def __init__(self, we, cfg, out):
                self.cfg = cfg
                self.out = out
                self.path = cfg["wallpaper"]
                self.exists = False
                self.calls = []
                created.append(self)

            def window_exists(self):
                return self.exists

            def open(self):
                self.calls.append("open")
                result = plans.get(self.path, ["ok"]).pop(0)
                if result == "ok":
                    self.exists = True
                    return True
                if result == "leave":
                    self.exists = True
                return False

            def close(self):
                self.calls.append("close")
                if self.exists and not close_ok.get(self.path, True):
                    return False
                self.exists = False
                return True

            def patrol(self):
                self.calls.append("patrol")

            def describe(self):
                return "假壁纸：" + pathlib.Path(self.path).parent.name

        cfg = app.normalize_config({"wallpaper": self.old, "obs_source_name": "屏保", "wallpaper_generation": 0})
        app.save_config(cfg, self.config_path)
        self._patch = mock.patch.object(app, "WallpaperController", HotWallpaper)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.guardian = app.Guardian(cfg, {"dir": "fake"}, lambda *a: self.out_lines.append(" ".join(str(x) for x in a)), config_path=self.config_path)
        self.old_ctrl = self.guardian.wallpaper
        self.old_ctrl.exists = old_exists
        self.created = created
        return self.guardian, self.old_ctrl

    def _disk_request(self, wallpaper):
        disk = app.load_config(self.config_path)
        return app.request_wallpaper_change(disk, wallpaper, self.config_path)

    @staticmethod
    def _procs(we=True):
        rows = [types.SimpleNamespace(name="obs64.exe")]
        if we:
            rows.append(types.SimpleNamespace(name="wallpaper64.exe"))
        return rows

    def _status(self):
        return app.read_switch_status(self.config_path)

    def test_successful_hot_switch_keeps_obs_and_updates_receipt(self):
        guardian, old = self._setup()
        self.assertEqual(self._disk_request(self.new), 1)
        state = guardian._sync_wallpaper_request(True, self._procs())
        self.assertEqual(state, "switched")
        self.assertEqual(old.calls, ["close"])
        self.assertIsNot(guardian.wallpaper, old)
        self.assertEqual(guardian.wallpaper.calls, ["open"])
        self.assertTrue(guardian.wallpaper.exists)
        self.assertEqual(guardian.wallpaper.path, self.new)
        self.assertEqual(guardian.applied_gen, 1)
        self.assertEqual(guardian.cfg["wallpaper"], self.new)
        status = self._status()
        self.assertEqual((status["generation"], status["status"]), (1, "switched"))
        self.assertIn("收到换壁纸请求", "\n".join(self.out_lines))
        # 下一轮不再重复切换。
        self.assertEqual(guardian._sync_wallpaper_request(True, self._procs()), "none")
        self.assertEqual(old.calls, ["close"])

    def test_same_wallpaper_marks_generation_without_reopening(self):
        guardian, old = self._setup()
        self.assertEqual(self._disk_request(self.old), 1)
        self.assertEqual(guardian._sync_wallpaper_request(True, self._procs()), "unchanged")
        self.assertEqual(old.calls, [])
        self.assertEqual(guardian.applied_gen, 1)
        self.assertEqual((self._status()["status"], self._status()["generation"]), ("unchanged", 1))

    def test_failed_open_rolls_back_config_and_reopens_old_wallpaper(self):
        guardian, old = self._setup(new_open=("leave",), old_open=("ok", "ok"))
        self.assertEqual(self._disk_request(self.new), 1)
        state = guardian._sync_wallpaper_request(True, self._procs())
        self.assertEqual(state, "rolled_back")
        self.assertIs(guardian.wallpaper, old)
        self.assertEqual(old.calls, ["close", "open"])
        self.assertTrue(old.exists)
        new_ctrl = next(c for c in self.created if c.path == self.new)
        self.assertEqual(new_ctrl.calls, ["open", "close"])   # 失败后留下的半截新窗口被清理
        self.assertFalse(new_ctrl.exists)
        disk = app.load_config(self.config_path)
        self.assertEqual(disk["wallpaper"], self.old)
        self.assertEqual(disk["wallpaper_generation"], 2)     # 回退后的代数，避免下一轮重复失败
        self.assertEqual(guardian.applied_gen, 2)
        self.assertEqual(guardian.cfg["wallpaper"], self.old)
        status = self._status()
        self.assertEqual((status["generation"], status["status"]), (1, "rolled_back"))
        self.assertIn("已自动退回原来的壁纸", "\n".join(self.out_lines))
        self.assertEqual(guardian._sync_wallpaper_request(True, self._procs()), "none")
        self.assertEqual(old.calls, ["close", "open"])

    def test_old_wallpaper_close_failure_aborts_switch_and_rolls_back_config(self):
        guardian, old = self._setup(old_close_ok=False)
        self.assertEqual(self._disk_request(self.new), 1)
        state = guardian._sync_wallpaper_request(True, self._procs())
        self.assertEqual(state, "rolled_back")
        self.assertIs(guardian.wallpaper, old)
        self.assertEqual(old.calls, ["close"])
        self.assertTrue(old.exists)
        new_ctrl = next(c for c in self.created if c.path == self.new)
        self.assertEqual(new_ctrl.calls, [])
        disk = app.load_config(self.config_path)
        self.assertEqual((disk["wallpaper"], disk["wallpaper_generation"]), (self.old, 2))
        self.assertEqual(self._status()["status"], "rolled_back")
        self.assertIn("没能正常关闭", self._status()["message"])

    def test_queued_when_obs_not_running(self):
        guardian, old = self._setup()
        self.assertEqual(self._disk_request(self.new), 1)
        state = guardian._sync_wallpaper_request(False, [types.SimpleNamespace(name="wallpaper64.exe")])
        self.assertEqual(state, "queued")
        self.assertEqual(old.calls, [])
        self.assertEqual(guardian.wallpaper.path, self.new)
        self.assertEqual(guardian.applied_gen, 1)
        self.assertEqual(guardian.cfg["wallpaper"], self.new)
        self.assertEqual((self._status()["status"], self._status()["generation"]), ("queued", 1))

    def test_waits_for_wallpaper_engine_before_switching(self):
        guardian, old = self._setup()
        self.assertEqual(self._disk_request(self.new), 1)
        state = guardian._sync_wallpaper_request(True, self._procs(we=False))
        self.assertEqual(state, "waiting_we")
        self.assertIs(guardian.wallpaper, old)
        self.assertEqual(old.calls, [])
        self.assertEqual(guardian.applied_gen, 0)
        self.assertIsNone(self._status())
        self.assertEqual(guardian._sync_wallpaper_request(True, self._procs(we=True)), "switched")


@unittest.skipUnless(sys.platform == "win32" and obs_link is not None, "联动启动测试需要 Windows 和 obs_link.py")
class LinkStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="obs_link_start_"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.obs_exe = self.tmp / "OBS" / "obs64.exe"
        self.obs_exe.parent.mkdir()
        self.obs_exe.write_bytes(b"fake")
        self.pyw = self.tmp / "Python" / "pythonw.exe"
        self.pyw.parent.mkdir()
        self.pyw.write_bytes(b"fake")
        self.main_py = self.tmp / "OBS壁纸屏保_v9.9.9.py"
        self.calls = []

        def fake_popen(args, **kwargs):
            self.calls.append((list(args), kwargs))
            return types.SimpleNamespace(pid=9000 + len(self.calls))

        self.fake_popen = fake_popen

    def _module(self, running=False, obs=...):
        rows = [types.SimpleNamespace(name="obs64.exe")] if running else []
        return types.SimpleNamespace(
            load_config=lambda _path: {"obs_path": str(self.obs_exe)},
            discover_obs=(lambda _p: str(self.obs_exe)) if obs is ... else (lambda _p: obs),
            get_process_snapshot=lambda: rows,
            OBS_PROCESS_NAMES=("obs64.exe",),
        )

    def _start(self, module):
        with mock.patch.object(obs_link, "find_main_script", return_value=self.main_py):
            return obs_link.start_linked(
                base_dir=self.tmp, pythonw=str(self.pyw), popen=self.fake_popen, module=module,
            )

    def test_starts_obs_then_background_guardian(self):
        rc = self._start(self._module(running=False))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.calls), 2)
        args0, kw0 = self.calls[0]
        self.assertEqual(args0, [str(self.obs_exe)])
        self.assertEqual(kw0.get("cwd"), str(self.obs_exe.parent))
        args1, kw1 = self.calls[1]
        self.assertEqual(args1, [str(self.pyw), str(self.main_py), "--linked"])
        self.assertEqual(kw1.get("cwd"), str(self.tmp))
        self.assertEqual(kw1.get("creationflags"), obs_link.CREATE_NO_WINDOW)
        self.assertEqual(kw1.get("stdout"), -3)   # subprocess.DEVNULL
        self.assertEqual(kw1.get("stderr"), -3)
        self.assertEqual(kw1.get("stdin"), -3)
        self.assertNotIn("shell", kw1)
        log = (self.tmp / "logs" / "联动启动日志.log").read_text(encoding="utf-8")
        self.assertIn("正在打开 OBS", log)
        self.assertIn("pid=9002", log)

    def test_does_not_launch_second_obs_when_already_running(self):
        rc = self._start(self._module(running=True))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], [str(self.pyw), str(self.main_py), "--linked"])
        log = (self.tmp / "logs" / "联动启动日志.log").read_text(encoding="utf-8")
        self.assertIn("OBS 已经在运行", log)

    def test_missing_obs_is_logged_and_not_launched(self):
        rc = self._start(self._module(obs=None))
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])
        log = (self.tmp / "logs" / "联动启动日志.log").read_text(encoding="utf-8")
        self.assertIn("没找到 OBS", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
