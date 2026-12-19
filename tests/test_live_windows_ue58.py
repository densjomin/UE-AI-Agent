"""Живые тесты GUI (Tkinter на Windows) и реального редактора Unreal Engine 5.8.

Запуск на Windows:
1) Только автотесты компоновки и переключателей в реальном окне Tkinter (безопасная временная папка):
   python tests/test_live_windows_ue58.py

2) Полная живая проверка окна Tkinter + открытого редактора UE 5.8 с вашим реальным проектом:
   python tests/test_live_windows_ue58.py --live-ue --project-dir "D:\\Path\\To\\YourUEProject" --agent-dir "C:\\Tools\\UE_AI_Agent"

3) Опционально — со сквозным read-only запросом в Gemini API (если в .env есть GEMINI_API_KEY):
   python tests/test_live_windows_ue58.py --live-ue --project-dir "D:\\Path\\To\\YourUEProject" --agent-dir "C:\\Tools\\UE_AI_Agent" --with-gemini
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest


def _load_agent_module():
    env_path = os.environ.get("UE_AI_AGENT_PY_PATH", "").strip()
    agent_dir = os.environ.get("UE_LIVE_AGENT_DIR", "").strip()
    repo_root = Path(__file__).resolve().parent.parent
    cleanup_path: Path | None = None

    if env_path:
        agent_path = Path(env_path)
    elif agent_dir and (Path(agent_dir) / "ai_agent.py").is_file():
        agent_path = Path(agent_dir) / "ai_agent.py"
    elif (repo_root / "ai_agent.py").is_file():
        agent_path = repo_root / "ai_agent.py"
    else:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8")
        tmp_path = Path(tmp.name)
        tmp.close()
        res = subprocess.run(
            [
                "npx",
                "--yes",
                "tsx",
                "-e",
                "import { buildStandaloneAgentPy } from './src/utils/desktopAgentBundle.ts'; process.stdout.write(buildStandaloneAgentPy());",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        tmp_path.write_text(res.stdout, encoding="utf-8")
        agent_path = tmp_path
        cleanup_path = tmp_path

    try:
        spec = importlib.util.spec_from_file_location("ue_ai_agent_live_test", agent_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if cleanup_path is not None:
            cleanup_path.unlink(missing_ok=True)


agent = _load_agent_module()


def _check_tk_display_available() -> tuple[bool, str]:
    try:
        import tkinter as tk
    except Exception as exc:
        return False, f"tkinter не установлен: {exc}"
    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.update_idletasks()
        probe.destroy()
        return True, "ok"
    except Exception as exc:
        return False, f"графический дисплей недоступен ({exc})"


def _widget_bbox(widget) -> tuple[int, int, int, int]:
    return (
        int(widget.winfo_rootx()),
        int(widget.winfo_rooty()),
        int(widget.winfo_width()),
        int(widget.winfo_height()),
    )


def _walk_widgets(widget) -> list:
    out = [widget]
    for child in widget.winfo_children():
        out.extend(_walk_widgets(child))
    return out


def _start_dummy_epic_port():
    class _ThreadedTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    class _DummyHandler(socketserver.BaseRequestHandler):
        def handle(self):
            return

    srv = _ThreadedTCP(("127.0.0.1", 0), _DummyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/mcp", int(srv.server_address[1])


class LiveTkinterChannelLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ok, reason = _check_tk_display_available()
        if not ok:
            raise unittest.SkipTest(f"Пропуск GUI-тестов Tkinter: {reason}")

    def test_tkinter_layout_no_clipping_channel_toggles_and_persistence(self):
        srv, epic_url, epic_port = _start_dummy_epic_port()
        socket_hits: list[int] = []
        orig_create_conn = agent.socket.create_connection

        def spy_create_connection(addr, *args, **kwargs):
            if isinstance(addr, tuple) and len(addr) >= 2 and int(addr[1]) == epic_port:
                socket_hits.append(int(addr[1]))
            return orig_create_conn(addr, *args, **kwargs)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root_tmp = Path(tmp)
                base_dir = root_tmp / "_agent_cfg"
                proj_dir = root_tmp / "DummyUEProject"
                base_dir.mkdir(parents=True, exist_ok=True)
                proj_dir.mkdir(parents=True, exist_ok=True)
                (proj_dir / "Dummy.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

                agent.write_json(
                    base_dir / "settings.json",
                    {
                        "schema": 1,
                        "active_project": "Dummy",
                        "projects": {"Dummy": str(proj_dir)},
                        "engine": None,
                        "model": "gemini-4-hydrogen",
                        "thinking_enabled": True,
                        "thinking_effort": "MEDIUM",
                        "url_read_enabled": True,
                        "auto_run_scripts": False,
                        "ue_execute_python": False,
                        "keep_ue_open_after_script": False,
                        "mcp_policy": "confirm_writes",
                        "mcp_max_steps": 15,
                        "mcp_channel_bridge": True,
                        "epic_mcp_enabled": True,
                        "epic_mcp_url": epic_url,
                        "epic_mcp_notice_shown": True,
                    },
                )

                errors_run1: list[BaseException] = []
                agent.socket.create_connection = spy_create_connection
                try:
                    def verify_run1(ctx: dict):
                        root = ctx["root"]
                        try:
                            # 1. Проверка компоновки при минимальном размере окна 820x620
                            root.geometry("820x620+40+40")
                            root.update_idletasks()
                            root.update()

                            win_x, win_y, win_w, win_h = _widget_bbox(root)
                            self.assertGreaterEqual(win_w, 820)
                            self.assertGreaterEqual(win_h, 620)

                            chk1 = ctx["mcp_bridge_chk"]
                            chk2 = ctx["epic_mcp_chk"]
                            mode_row = ctx["mode_row"]
                            channels_row = ctx["mcp_channels_row"]
                            hint_row = ctx["mode_hint_row"]
                            install_btn = ctx["install_bridge_btn"]
                            ask_btn = ctx["ask_btn"]

                            for name, wdg in (
                                ("Канал 1: Мост UE", chk1),
                                ("Канал 2: Epic MCP", chk2),
                                ("Строка режимов", mode_row),
                                ("Строка каналов", channels_row),
                                ("Строка подсказки", hint_row),
                                ("Установить мост UE", install_btn),
                                ("Отправить", ask_btn),
                            ):
                                self.assertTrue(bool(wdg.winfo_ismapped()), f"{name} не отображается в окне")
                                x, y, w, h = _widget_bbox(wdg)
                                self.assertGreater(w, 0, f"{name} имеет нулевую ширину")
                                self.assertGreater(h, 0, f"{name} имеет нулевую высоту")
                                self.assertGreaterEqual(x, win_x, f"{name} выходит за левый край окна")
                                self.assertGreaterEqual(y, win_y, f"{name} выходит за верхний край окна")
                                self.assertLessEqual(x + w, win_x + win_w + 2, f"{name} обрезан справа при 820px")
                                self.assertLessEqual(y + h, win_y + win_h + 2, f"{name} обрезан снизу при 620px")

                            # 2. Галочки в одной строке, без наложения, между mode_row и mode_hint_row
                            x1, y1, w1, h1 = _widget_bbox(chk1)
                            x2, y2, w2, h2 = _widget_bbox(chk2)
                            _mx, my, _mw, mh = _widget_bbox(mode_row)
                            _hx, hy, _hw, _hh = _widget_bbox(hint_row)

                            self.assertLessEqual(x1 + w1, x2 + 1, "Галочки каналов перекрываются по горизонтали")
                            self.assertLessEqual(abs(y1 - y2), 6, "Галочки каналов разъехались по вертикали")
                            self.assertGreaterEqual(y1, my + mh - 2, "Строка каналов наехала на строку режимов")
                            self.assertLessEqual(y1 + h1, hy + 2, "Строка каналов наехала на строку подсказки")

                            # Проверка строки статуса UE 5.8 и кнопок в ue_opts_row (без наложений)
                            ue_row_children = [w for w in ctx["ue_opts_row"].winfo_children() if w.winfo_ismapped()]
                            status_lbl = next(
                                (w for w in ue_row_children if str(w.cget("textvariable") or "") == str(ctx["bridge_status_var"])),
                                None,
                            )
                            self.assertIsNotNone(status_lbl, "Индикатор статуса UE 5.8 не найден в ue_opts_row")
                            sx, _sy, sw, _sh = _widget_bbox(status_lbl)
                            ix, _iy, _iw, _ih = _widget_bbox(install_btn)
                            self.assertLessEqual(sx + sw, ix + 2, "Статус каналов перекрывает кнопку «Установить мост UE»")

                            def _wait_ui(predicate, timeout_s: float = 2.0):
                                deadline = time.monotonic() + timeout_s
                                while time.monotonic() < deadline:
                                    root.update()
                                    if predicate():
                                        return True
                                    time.sleep(0.01)
                                return bool(predicate())

                            # 3. Проверка 4 комбинаций галочек, сохранения в settings.json и отсутствия опроса :8000
                            self.assertTrue(ctx["mcp_bridge_var"].get())
                            self.assertTrue(ctx["epic_mcp_var"].get())
                            self.assertTrue(_wait_ui(lambda: len(socket_hits) >= 1), "При включённом Канале 2 порт должен опрашиваться")

                            # Выключаем Канал 2 (Epic MCP)
                            socket_hits.clear()
                            chk2.invoke()
                            root.update()
                            self.assertFalse(ctx["epic_mcp_var"].get())
                            self.assertIn("Epic MCP выкл", ctx["bridge_status_var"].get())
                            saved = agent.read_json(base_dir / "settings.json")
                            self.assertTrue(saved["mcp_channel_bridge"])
                            self.assertFalse(saved["epic_mcp_enabled"])
                            _wait_ui(lambda: False, timeout_s=0.15)
                            self.assertEqual(socket_hits, [], "При снятой галочке Канала 2 порт не должен опрашиваться")

                            # Повторный ручной refresh не должен трогать :8000
                            ctx["refresh_bridge_status"]()
                            root.update()
                            self.assertEqual(socket_hits, [])

                            # Выключаем Канал 1 (Мост UE)
                            chk1.invoke()
                            root.update()
                            self.assertFalse(ctx["mcp_bridge_var"].get())
                            self.assertIn("Мост выкл", ctx["bridge_status_var"].get())
                            self.assertIn("Epic MCP выкл", ctx["bridge_status_var"].get())
                            saved2 = agent.read_json(base_dir / "settings.json")
                            self.assertFalse(saved2["mcp_channel_bridge"])
                            self.assertFalse(saved2["epic_mcp_enabled"])

                            # Включаем Канал 2 обратно (Канал 1 остаётся выкл)
                            chk2.invoke()
                            root.update()
                            self.assertTrue(ctx["epic_mcp_var"].get())
                            self.assertTrue(_wait_ui(lambda: len(socket_hits) >= 1), "После включения Канала 2 фон должен опросить порт")
                            saved3 = agent.read_json(base_dir / "settings.json")
                            self.assertFalse(saved3["mcp_channel_bridge"])
                            self.assertTrue(saved3["epic_mcp_enabled"])

                            # Проверяем блокировку галочек в set_busy(True) / разблокировку в set_busy(False)
                            ctx["set_busy"](True, cancellable=True)
                            root.update_idletasks()
                            self.assertTrue(chk1.instate(["disabled"]))
                            self.assertTrue(chk2.instate(["disabled"]))
                            ctx["set_busy"](False)
                            root.update_idletasks()
                            self.assertTrue(chk1.instate(["!disabled"]))
                            self.assertTrue(chk2.instate(["!disabled"]))
                        except BaseException as exc:
                            errors_run1.append(exc)
                        finally:
                            root.destroy()

                    agent.launch_gui(base_dir, on_ready=verify_run1)
                    if errors_run1:
                        raise errors_run1[0]

                    # 4. Повторное открытие окна — восстановление состояния галочек из settings.json
                    errors_run2: list[BaseException] = []

                    def verify_run2(ctx: dict):
                        root = ctx["root"]
                        try:
                            root.update_idletasks()
                            self.assertFalse(ctx["mcp_bridge_var"].get(), "Канал 1 должен восстановиться как False")
                            self.assertTrue(ctx["epic_mcp_var"].get(), "Канал 2 должен восстановиться как True")
                            self.assertIn("Мост выкл", ctx["bridge_status_var"].get())
                        except BaseException as exc:
                            errors_run2.append(exc)
                        finally:
                            root.destroy()

                    agent.launch_gui(base_dir, on_ready=verify_run2)
                    if errors_run2:
                        raise errors_run2[0]
                finally:
                    agent.socket.create_connection = orig_create_conn
        finally:
            srv.shutdown()
            srv.server_close()


class LiveUE58RealProjectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw_proj = os.environ.get("UE_LIVE_PROJECT_DIR", "").strip()
        if not raw_proj:
            raise unittest.SkipTest(
                "Пропуск живых тестов UE 5.8: укажите --live-ue и --project-dir (или UE_LIVE_PROJECT_DIR)."
            )
        cls.proj_dir = Path(raw_proj).expanduser().resolve()
        if not cls.proj_dir.is_dir() or not list(cls.proj_dir.glob("*.uproject")):
            raise unittest.SkipTest(f"В папке проекта не найден *.uproject: {cls.proj_dir}")

        raw_agent_dir = os.environ.get("UE_LIVE_AGENT_DIR", "").strip()
        if raw_agent_dir:
            cls.agent_dir = Path(raw_agent_dir).expanduser().resolve()
        else:
            cls.agent_dir = Path(__file__).resolve().parent.parent

        cls.epic_url = os.environ.get("UE_LIVE_EPIC_URL", agent.EPIC_MCP_DEFAULT_URL).strip() or agent.EPIC_MCP_DEFAULT_URL

    def test_live_channel1_bridge_tools(self):
        probe = agent.probe_ue_bridge_status(self.proj_dir, self.agent_dir)
        self.assertEqual(
            probe.get("status"),
            "bridge_ready",
            f"Канал 1 (Мост UE) не готов: {probe}. Откройте проект в UE 5.8 и установите мост.",
        )
        self.assertGreaterEqual(int(probe.get("protocol") or 1), 2)

        tools = agent.list_bridge_tools(self.proj_dir, self.agent_dir)
        names = {t["name"] for t in tools}
        self.assertIn("ue_get_level_actors", names)
        self.assertIn("ue_capture_viewport", names)
        self.assertIn("ue_get_output_log", names)

        actors_res = agent.call_bridge_tool(self.proj_dir, self.agent_dir, "ue_get_level_actors", {"limit": 10})
        self.assertTrue(actors_res.get("ok"), f"ue_get_level_actors failed: {actors_res}")

        shot_res = agent.call_bridge_tool(self.proj_dir, self.agent_dir, "ue_capture_viewport", {})
        self.assertTrue(shot_res.get("ok"), f"ue_capture_viewport failed: {shot_res}")
        self.assertIn("image", shot_res)
        self.assertTrue(shot_res["image"].get("data"))

        log_res = agent.call_bridge_tool(self.proj_dir, self.agent_dir, "ue_get_output_log", {"max_lines": 20})
        self.assertTrue(log_res.get("ok"), f"ue_get_output_log failed: {log_res}")

    def test_live_channel2_epic_mcp(self):
        epic_probe = agent.probe_epic_mcp_status(self.epic_url, enabled=True, timeout=1.0)
        self.assertEqual(
            epic_probe.get("status"),
            "available",
            f"Канал 2 (Epic MCP {self.epic_url}) недоступен: {epic_probe}. Включите плагины Unreal MCP / Toolset Registry.",
        )
        client = agent.EpicMcpClient(self.epic_url)
        summary = client.list_toolsets_summary()
        self.assertTrue(summary.get("ok"), f"epic_mcp_list_toolsets failed: {summary}")

        skills = client.read_skill("")
        self.assertTrue(skills.get("ok"), f"epic_mcp_read_skill('') failed: {skills}")

    def test_live_four_channel_combinations_and_no_8000_probe(self):
        _clean_url, _host, epic_port = agent.validate_local_epic_mcp_url(self.epic_url)
        socket_hits: list[int] = []
        orig_create_conn = agent.socket.create_connection

        def spy_create_connection(addr, *args, **kwargs):
            if isinstance(addr, tuple) and len(addr) >= 2 and int(addr[1]) == epic_port:
                socket_hits.append(int(addr[1]))
            return orig_create_conn(addr, *args, **kwargs)

        agent.socket.create_connection = spy_create_connection
        try:
            # 1. Оба канала
            decls_11, b11, e11 = agent._collect_mcp_function_declarations(
                self.proj_dir, self.agent_dir, epic_enabled=True, epic_url=self.epic_url, bridge_enabled=True
            )
            names_11 = {d["name"] for d in decls_11}
            self.assertEqual(b11.get("status"), "bridge_ready")
            self.assertEqual(e11.get("status"), "available")
            self.assertIn("ue_get_level_actors", names_11)
            self.assertIn("epic_mcp_call_tool", names_11)

            # 2. Только Канал 1 (Epic выкл -> 0 попыток к :8000)
            socket_hits.clear()
            decls_10, _b10, e10 = agent._collect_mcp_function_declarations(
                self.proj_dir, self.agent_dir, epic_enabled=False, epic_url=self.epic_url, bridge_enabled=True
            )
            names_10 = {d["name"] for d in decls_10}
            self.assertEqual(socket_hits, [])
            self.assertEqual(e10.get("status"), "disabled")
            self.assertIn("ue_get_level_actors", names_10)
            self.assertNotIn("epic_mcp_call_tool", names_10)

            # 3. Только Канал 2 (Мост выкл)
            socket_hits.clear()
            decls_01, b01, e01 = agent._collect_mcp_function_declarations(
                self.proj_dir, self.agent_dir, epic_enabled=True, epic_url=self.epic_url, bridge_enabled=False
            )
            names_01 = {d["name"] for d in decls_01}
            self.assertEqual(b01.get("status"), "disabled")
            self.assertEqual(e01.get("status"), "available")
            self.assertIn("ue_get_output_log", names_01)
            self.assertNotIn("ue_get_level_actors", names_01)
            self.assertIn("epic_mcp_call_tool", names_01)

            # 4. Оба выключены (только локальные project_* + ue_get_output_log, 0 попыток к :8000)
            socket_hits.clear()
            decls_00, b00, e00 = agent._collect_mcp_function_declarations(
                self.proj_dir, self.agent_dir, epic_enabled=False, epic_url=self.epic_url, bridge_enabled=False
            )
            names_00 = {d["name"] for d in decls_00}
            self.assertEqual(socket_hits, [])
            self.assertEqual(b00.get("status"), "disabled")
            self.assertEqual(e00.get("status"), "disabled")
            self.assertEqual(
                names_00,
                {
                    "project_list_files",
                    "project_read_file",
                    "project_propose_patch",
                    "project_enable_geometry_plugin",
                    "ue_get_output_log",
                },
            )

            # Локальное чтение Saved/Logs работает даже при обоих выключенных каналах
            local_tail = agent.collect_ue_log_tail(self.proj_dir, max_lines=20)
            self.assertTrue(bool(local_tail.strip()), "Локальный лог Saved/Logs пуст или не найден")
        finally:
            agent.socket.create_connection = orig_create_conn

    def test_optional_live_gemini_readonly_with_both_channels_off(self):
        if os.environ.get("UE_LIVE_RUN_GEMINI", "").strip() != "1":
            raise unittest.SkipTest("Пропуск live Gemini теста (передайте --with-gemini для запуска).")
        api_key = agent.load_gemini_key(self.agent_dir)
        cur = agent.load_settings(self.agent_dir)
        model = str(cur.get("model") or "gemini-4-hydrogen")
        res = agent.request_gemini_mcp_loop(
            api_key,
            model,
            self.proj_dir.name,
            self.proj_dir,
            self.agent_dir,
            [],
            "Прочитай последние 15 строк лога через ue_get_output_log и кратко перечисли их, ничего не изменяя.",
            False,
            thinking_enabled=False,
            mcp_policy="confirm_writes",
            max_steps=4,
            confirm_fn=lambda _n, _a: False,
            bridge_channel_enabled=False,
            epic_mcp_enabled=False,
            epic_mcp_url=self.epic_url,
        )
        self.assertTrue(bool(res.get("reply", "").strip()))
        self.assertTrue(any("ue_get_output_log" in line for line in (res.get("toolLog") or [])))


def _parse_cli_and_run() -> None:
    parser = argparse.ArgumentParser(description="Живые тесты Tkinter (Windows) и Unreal Engine 5.8")
    parser.add_argument("--live-ue", action="store_true", help="Запустить тесты на живом открытом редакторе UE 5.8")
    parser.add_argument("--project-dir", default="", help="Путь к папке реального проекта UE 5.8 (где лежит *.uproject)")
    parser.add_argument("--agent-dir", default="", help="Путь к папке с ai_agent.py и .env (UE_BRIDGE_TOKEN / GEMINI_API_KEY)")
    parser.add_argument("--epic-url", default="", help="Локальный URL Epic MCP (по умолчанию http://127.0.0.1:8000/mcp)")
    parser.add_argument("--with-gemini", action="store_true", help="Дополнительно выполнить 1 безопасный read-only запрос к Gemini API")
    args, remaining = parser.parse_args()

    if args.live_ue and args.project_dir:
        os.environ["UE_LIVE_PROJECT_DIR"] = args.project_dir
    if args.agent_dir:
        os.environ["UE_LIVE_AGENT_DIR"] = args.agent_dir
    if args.epic_url:
        os.environ["UE_LIVE_EPIC_URL"] = args.epic_url
    if args.with_gemini:
        os.environ["UE_LIVE_RUN_GEMINI"] = "1"

    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)


if __name__ == "__main__":
    _parse_cli_and_run()
