"""Unit-тесты второго канала Epic Unreal MCP (Этапы 1–4) для ai_agent.py."""
from __future__ import annotations

import base64
import contextvars
import http.server
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest import mock
import uuid
import zipfile


def _load_agent_module():
    env_path = os.environ.get("UE_AI_AGENT_PY_PATH", "").strip()
    repo_root = Path(__file__).resolve().parent.parent
    if env_path:
        agent_path = Path(env_path)
    elif (repo_root / "src" / "python" / "ai_agent.py").is_file():
        agent_path = repo_root / "src" / "python" / "ai_agent.py"
    elif (repo_root / "ai_agent.py").is_file():
        agent_path = repo_root / "ai_agent.py"
    else:
        raise FileNotFoundError(f"Не найден ai_agent.py в {repo_root / 'src' / 'python' / 'ai_agent.py'}")

    spec = importlib.util.spec_from_file_location("ue_ai_agent_under_test", agent_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


agent = _load_agent_module()


class _ThreadedHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class _MockEpicMcpState:
    def __init__(self, meta_mode: bool = True, sse_mode: bool = False):
        self.meta_mode = meta_mode
        self.sse_mode = sse_mode
        self.session_counter = 0
        self.active_session: str | None = None
        self.expire_next_call = False
        self.requests: list[dict] = []
        self.tool_calls: list[dict] = []


def _start_mock_epic_mcp_server(state: _MockEpicMcpState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            req = json.loads(raw)
            state.requests.append(
                {
                    "method": req.get("method"),
                    "session_id": self.headers.get("Mcp-Session-Id"),
                    "params": req.get("params"),
                }
            )
            method = req.get("method")
            req_id = req.get("id")
            sid = self.headers.get("Mcp-Session-Id")

            if method == "initialize":
                state.session_counter += 1
                state.active_session = f"epic-sess-{state.session_counter}"
                body = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {"listChanged": True}},
                        "serverInfo": {"name": "UnrealMCP", "version": "5.8.0"},
                    },
                }
                self._send_rpc(200, body, session_id=state.active_session)
                return

            if method == "notifications/initialized":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                if state.active_session:
                    self.send_header("Mcp-Session-Id", state.active_session)
                self.end_headers()
                return

            if state.expire_next_call and sid == state.active_session:
                state.expire_next_call = False
                err = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Session expired"}}
                raw_err = json.dumps(err).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_err)))
                self.end_headers()
                self.wfile.write(raw_err)
                return

            if sid != state.active_session:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                msg = json.dumps({"error": {"message": "Invalid Mcp-Session-Id"}}).encode("utf-8")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return

            params = req.get("params") or {}
            if method == "tools/list":
                cursor = params.get("cursor")
                if state.meta_mode:
                    if not cursor:
                        result = {
                            "tools": [
                                {"name": "list_toolsets", "description": "List toolsets", "inputSchema": {"type": "object", "properties": {}}},
                                {"name": "describe_toolset", "description": "Describe toolset", "inputSchema": {"type": "object", "properties": {"toolset": {"type": "string"}}, "required": ["toolset"]}},
                            ],
                            "nextCursor": "page-2",
                        }
                    else:
                        result = {
                            "tools": [
                                {
                                    "name": "call_tool",
                                    "description": "Call tool in toolset",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {
                                            "name": {"type": "string"},
                                            "arguments": {"type": "object"},
                                        },
                                        "required": ["name"],
                                    },
                                }
                            ]
                        }
                else:
                    if not cursor:
                        result = {
                            "tools": [
                                {
                                    "name": "NiagaraTools.get_emitters",
                                    "description": "Inspect Niagara emitters",
                                    "annotations": {"readOnlyHint": True},
                                    "inputSchema": {"type": "object", "properties": {"asset": {"type": "string"}}},
                                }
                            ],
                            "nextCursor": "p2",
                        }
                    else:
                        result = {
                            "tools": [
                                {
                                    "name": "NiagaraTools.add_module",
                                    "description": "Add module to emitter",
                                    "annotations": {"readOnlyHint": False},
                                    "inputSchema": {"type": "object", "properties": {"module": {"type": "string"}}},
                                }
                            ]
                        }
                self._send_rpc(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                return

            if method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments") or {}
                state.tool_calls.append({"name": name, "arguments": arguments})
                result = self._handle_tool_call(name, arguments)
                self._send_rpc(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                return

            self._send_rpc(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}})

        def _handle_tool_call(self, name: str, arguments: dict) -> dict:
            if name == "list_toolsets":
                data = [
                    {"name": "BlueprintTools", "description": "Blueprint graph editing"},
                    {"name": "MaterialTools", "description": "Material graph editing"},
                    {"name": "ProgrammaticToolset", "description": "Batch execution"},
                    {"name": "ToolsetRegistry.AgentSkillToolset", "description": "Built-in UE 5.8 skills"},
                ]
                return {"content": [{"type": "text", "text": json.dumps(data)}]}

            if name == "describe_toolset":
                ts = arguments.get("toolset")
                if ts == "BlueprintTools":
                    tools = [
                        {
                            "name": "BlueprintTools.get_nodes",
                            "description": "List graph nodes",
                            "annotations": {"readOnlyHint": True},
                            "inputSchema": {"type": "object", "properties": {"asset_path": {"type": "string"}}},
                        },
                        {
                            "name": "BlueprintTools.add_node",
                            "description": "Add graph node",
                            "annotations": {"readOnlyHint": False},
                            "inputSchema": {"type": "object", "properties": {"node": {"type": "string"}}},
                        },
                    ]
                    return {"content": [{"type": "text", "text": json.dumps({"tools": tools})}]}
                if "AgentSkillToolset" in str(ts):
                    tools = [
                        {
                            "name": "AgentSkillToolset.list_skills",
                            "description": "List skills",
                            "annotations": {"readOnlyHint": True},
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                        {
                            "name": "AgentSkillToolset.read_skill",
                            "description": "Read skill",
                            "annotations": {"readOnlyHint": True},
                            "inputSchema": {"type": "object", "properties": {"skill_name": {"type": "string"}}, "required": ["skill_name"]},
                        },
                    ]
                    return {"content": [{"type": "text", "text": json.dumps({"tools": tools})}]}
                return {"isError": True, "content": [{"type": "text", "text": f"Unknown toolset: {ts}"}]}

            if name == "call_tool":
                inner_name = arguments.get("name")
                inner_args = arguments.get("arguments") or {}
                if inner_name == "AgentSkillToolset.list_skills":
                    return {"content": [{"type": "text", "text": json.dumps({"skills": ["blueprint-editing", "niagara-fx"]})}]}
                if inner_name == "AgentSkillToolset.read_skill":
                    return {"content": [{"type": "text", "text": f"Skill guide for {inner_args.get('skill_name')}"}]}
                if inner_name == "BlueprintTools.add_node":
                    return {
                        "content": [
                            {"type": "text", "text": json.dumps({"added": inner_args.get("node", "Node")})},
                            {"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="},
                        ]
                    }
                return {"content": [{"type": "text", "text": json.dumps({"called": inner_name, "args": inner_args})}]}

            return {"content": [{"type": "text", "text": json.dumps({"direct_called": name, "args": arguments})}]}

        def _send_rpc(self, status: int, body_obj: dict, session_id: str | None = None):
            if state.sse_mode:
                sse = (
                    ": keepalive\n\n"
                    'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
                    f"event: message\ndata: {json.dumps(body_obj)}\n\n"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                if session_id:
                    self.send_header("Mcp-Session-Id", session_id)
                self.end_headers()
                self.wfile.write(sse)
            else:
                raw = json.dumps(body_obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if session_id:
                    self.send_header("Mcp-Session-Id", session_id)
                self.end_headers()
                self.wfile.write(raw)

    srv = _ThreadedHttpServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/mcp"


class _MockGeminiServer:
    def __init__(self, turns: list[list[dict]]):
        self.turns = list(turns)
        self.captured_requests: list[dict] = []
        self.captured_paths: list[str] = []
        self.captured_headers: list[dict[str, str]] = []

    def start(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.captured_requests.append(body)
                parent.captured_paths.append(self.path)
                parent.captured_headers.append({str(k).lower(): str(v) for k, v in self.headers.items()})
                parts = parent.turns.pop(0) if parent.turns else [{"text": "Done"}]
                resp = json.dumps({"candidates": [{"content": {"parts": parts}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1beta"


class EpicMcpChannelTests(unittest.TestCase):
    def setUp(self):
        agent._EPIC_MCP_CLIENTS.clear()

    def test_settings_defaults_and_local_url_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            s = agent.load_settings(base_dir)
            self.assertTrue(s["mcp_channel_bridge"])
            self.assertTrue(s["epic_mcp_enabled"])
            self.assertEqual(s["epic_mcp_url"], "http://127.0.0.1:8000/mcp")
            self.assertFalse(s["epic_mcp_notice_shown"])

            # Existing settings without channel fields get .setdefault values
            (base_dir / "settings.json").write_text(json.dumps({"active_project": "P1"}), encoding="utf-8")
            s2 = agent.load_settings(base_dir)
            self.assertTrue(s2["mcp_channel_bridge"])
            self.assertTrue(s2["epic_mcp_enabled"])
            self.assertEqual(s2["epic_mcp_url"], "http://127.0.0.1:8000/mcp")

        url, host, port = agent.validate_local_epic_mcp_url("http://127.0.0.1:8000/mcp")
        self.assertEqual((url, host, port), ("http://127.0.0.1:8000/mcp", "127.0.0.1", 8000))
        agent.validate_local_epic_mcp_url("http://localhost:8000/mcp")
        agent.validate_local_epic_mcp_url("http://[::1]:8000/mcp")
        with self.assertRaises(ValueError):
            agent.validate_local_epic_mcp_url("http://192.168.1.10:8000/mcp")
        with self.assertRaises(ValueError):
            agent.validate_local_epic_mcp_url("https://example.com/mcp")

    def test_probe_status_and_dual_channel_formatting(self):
        state = _MockEpicMcpState()
        srv, epic_url = _start_mock_epic_mcp_server(state)
        try:
            disabled = agent.probe_epic_mcp_status(epic_url, enabled=False, timeout=0.6)
            self.assertEqual(disabled["status"], "disabled")

            avail = agent.probe_epic_mcp_status(epic_url, enabled=True, timeout=0.6)
            self.assertEqual(avail["status"], "available")
            # Lightweight probe must NOT call initialize!
            self.assertEqual(state.requests, [])
        finally:
            srv.shutdown()
            srv.server_close()

        offline = agent.probe_epic_mcp_status(epic_url, enabled=True, timeout=0.3)
        self.assertEqual(offline["status"], "offline")

        bridge_ok = {"status": "bridge_ready", "protocol": 2, "revision": 4, "port": 51234, "installed": True}
        self.assertEqual(
            agent.format_dual_channel_status(bridge_ok, {"enabled": True, "status": "available", "port": 8000}, 2, 4),
            "UE 5.8: открыт (Мост v2.4 :51234 | Epic MCP :8000)",
        )
        self.assertEqual(
            agent.format_dual_channel_status(bridge_ok, {"enabled": False, "status": "disabled", "port": 8000}, 2, 4),
            "UE 5.8: открыт (Мост v2.4 :51234 | Epic MCP выкл)",
        )
        self.assertEqual(
            agent.format_dual_channel_status({"status": "editor_closed", "installed": True}, {"enabled": True, "status": "offline", "port": 8000}, 2, 4),
            "UE 5.8: закрыт (мост готов)",
        )

    def test_one_time_security_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            epic_info = {"enabled": True, "status": "available", "url": "http://127.0.0.1:8000/mcp", "port": 8000}
            first = agent.maybe_record_epic_security_notice(base_dir, epic_info)
            self.assertIsNotNone(first)
            self.assertIn("127.0.0.1", first)
            second = agent.maybe_record_epic_security_notice(base_dir, epic_info)
            self.assertIsNone(second)

    def test_epic_client_json_pagination_meta_tools_and_session_recovery(self):
        state = _MockEpicMcpState(meta_mode=True, sse_mode=False)
        srv, epic_url = _start_mock_epic_mcp_server(state)
        try:
            client = agent.EpicMcpClient(epic_url)
            tools = client.list_tools()
            self.assertEqual([t["name"] for t in tools], ["list_toolsets", "describe_toolset", "call_tool"])
            # Cached on second call
            self.assertEqual(len(client.list_tools()), 3)
            init_count = sum(1 for r in state.requests if r["method"] == "initialize")
            self.assertEqual(init_count, 1)

            ts_res = client.list_toolsets_summary("Blueprint")
            self.assertTrue(ts_res["ok"])
            self.assertEqual(len(ts_res["data"]), 1)
            self.assertEqual(ts_res["data"][0]["name"], "BlueprintTools")

            desc_res = client.describe_toolset("BlueprintTools")
            self.assertTrue(desc_res["ok"])
            # Tool metadata cached for safety check
            meta_ro = client.get_tool_meta("BlueprintTools.get_nodes")
            self.assertIsNotNone(meta_ro)
            self.assertTrue(meta_ro["annotations"]["readOnlyHint"])

            # Simulate UE restart -> HTTP 404 stale session -> auto re-init + retry
            state.expire_next_call = True
            call_res = client.call_epic_tool("BlueprintTools.add_node", {"node": "Branch"})
            self.assertTrue(call_res["ok"])
            self.assertEqual(call_res["data"]["added"], "Branch")
            self.assertEqual(call_res["image"]["mimeType"], "image/png")
            init_count_after = sum(1 for r in state.requests if r["method"] == "initialize")
            self.assertEqual(init_count_after, 2)

            # Skill reading wrapper
            skills_list = client.read_skill("")
            self.assertTrue(skills_list["ok"])
            self.assertIn("blueprint-editing", skills_list["data"]["skills"])
            skill_doc = client.read_skill("blueprint-editing")
            self.assertTrue(skill_doc["ok"])
            self.assertIn("blueprint-editing", skill_doc["text"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_epic_client_sse_and_direct_tools_mode(self):
        state = _MockEpicMcpState(meta_mode=False, sse_mode=True)
        srv, epic_url = _start_mock_epic_mcp_server(state)
        try:
            client = agent.EpicMcpClient(epic_url)
            summary = client.list_toolsets_summary()
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["mode"], "direct_tools")
            self.assertIn("NiagaraTools", summary["toolsets"])
            self.assertEqual(summary["toolsets"]["NiagaraTools"]["count"], 2)

            desc = client.describe_toolset("NiagaraTools")
            self.assertTrue(desc["ok"])
            self.assertEqual(desc["count"], 2)

            call = client.call_epic_tool("NiagaraTools.get_emitters", {"asset": "/Game/NS_Fire"})
            self.assertTrue(call["ok"])
            self.assertEqual(call["data"]["direct_called"], "NiagaraTools.get_emitters")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_safety_classification_rules(self):
        self.assertTrue(agent.classify_epic_mcp_tool_safety("BlueprintTools.custom", {"annotations": {"readOnlyHint": True}})[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("BlueprintTools.custom", {"annotations": {"readOnlyHint": False}})[0])
        for prefix in ("get_a", "list_a", "find_a", "search_a", "inspect_a", "read_a", "describe_a", "query_a", "check_a", "snapshot", "snapshot_scene"):
            self.assertTrue(agent.classify_epic_mcp_tool_safety(f"SomeToolset.{prefix}")[0], msg=prefix)
        self.assertTrue(agent.classify_epic_mcp_tool_safety("SemanticSearchToolset.semantic_query")[0])
        self.assertTrue(agent.classify_epic_mcp_tool_safety("LogsToolset.get_recent_logs")[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("LogsToolset.clear_logs")[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("BlueprintTools.add_node")[0])
        # ProgrammaticToolset MUST require confirmation even with readOnlyHint or get_ prefix
        self.assertFalse(agent.classify_epic_mcp_tool_safety("ProgrammaticToolset.execute", {"annotations": {"readOnlyHint": True}})[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("ProgrammaticToolset.get_batch")[0])
        # UE 5.8 PascalCase + dotted toolset names
        self.assertTrue(agent.classify_epic_mcp_tool_safety("ToolsetRegistry.AgentSkillToolset.ListSkills")[0])
        self.assertTrue(agent.classify_epic_mcp_tool_safety("ToolsetRegistry.AgentSkillToolset.GetSkills")[0])
        self.assertTrue(agent.classify_epic_mcp_tool_safety("NiagaraToolsets.NiagaraToolset_Assets.GetAssetDiscoveryInfo")[0])
        self.assertTrue(agent.classify_epic_mcp_tool_safety("NiagaraToolsets.NiagaraToolset_Assets.FindNiagaraScripts")[0])
        self.assertTrue(agent.classify_epic_mcp_tool_safety("CustomPlugin.SemanticSearchToolset.QueryGraph")[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("ToolsetRegistry.AgentSkillToolset.CreateSkill")[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("ToolsetRegistry.AgentSkillToolset.UpdateSkill")[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("PCGToolset.PCGToolset.CreateGraph")[0])
        self.assertFalse(agent.classify_epic_mcp_tool_safety("CustomPlugin.ProgrammaticToolset.Run")[0])

    def test_ue58_real_call_tool_schema_and_agent_skills(self):
        captured_calls: list[dict] = []

        class UE58Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                method = req.get("method")
                req_id = req.get("id")
                if method == "initialize":
                    body = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "UnrealMCP", "version": "5.8"}}}
                    self._send(200, body, sid="ue58-sid")
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/list":
                    body = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {"name": "list_toolsets", "inputSchema": {"type": "object", "properties": {}}},
                                {"name": "describe_toolset", "inputSchema": {"type": "object", "properties": {"toolset_name": {"type": "string"}}, "required": ["toolset_name"]}},
                                {
                                    "name": "call_tool",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {
                                            "toolset_name": {"type": "string"},
                                            "tool_name": {"type": "string"},
                                            "arguments": {"type": "object"},
                                        },
                                        "required": ["tool_name"],
                                    },
                                },
                            ]
                        },
                    }
                    self._send(200, body)
                    return
                if method == "tools/call":
                    params = req.get("params") or {}
                    name = params.get("name")
                    arguments = params.get("arguments") or {}
                    if name == "describe_toolset" and arguments.get("toolset_name") == "ToolsetRegistry.AgentSkillToolset":
                        payload = {
                            "name": "ToolsetRegistry.AgentSkillToolset",
                            "version": "1.0",
                            "tools": [
                                {"name": "ToolsetRegistry.AgentSkillToolset.ListSkills", "inputSchema": {"type": "object"}},
                                {
                                    "name": "ToolsetRegistry.AgentSkillToolset.GetSkills",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"skillPaths": {"type": "array", "items": {"type": "string"}}},
                                        "required": ["skillPaths"],
                                    },
                                },
                                {"name": "ToolsetRegistry.AgentSkillToolset.CreateSkill", "inputSchema": {"type": "object"}},
                            ],
                        }
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}})
                        return
                    if name == "call_tool":
                        captured_calls.append(arguments)
                        ts_name = arguments.get("toolset_name")
                        fn_name = arguments.get("tool_name")
                        inner_args = arguments.get("arguments") or {}
                        if ts_name == "ToolsetRegistry.AgentSkillToolset" and fn_name == "ListSkills":
                            self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"returnValue": {"/Game/Skills/PCG.PCG_C": "PCG guide"}})}]}})
                            return
                        if ts_name == "ToolsetRegistry.AgentSkillToolset" and fn_name == "GetSkills":
                            paths = inner_args.get("skillPaths")
                            if not isinstance(paths, list):
                                self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": "skillPaths must be array"}]}})
                                return
                            self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"returnValue": {paths[0]: {"instructions": "Use PCG"}}})}]}})
                            return
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": f"Tool '{ts_name}.{fn_name}' not found"}]}})
                        return

            def _send(self, code: int, obj: dict, sid: str | None = None):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if sid:
                    self.send_header("Mcp-Session-Id", sid)
                self.end_headers()
                self.wfile.write(raw)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), UE58Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            client = agent.EpicMcpClient(f"http://127.0.0.1:{srv.server_address[1]}/mcp")
            list_res = client.read_skill("")
            self.assertTrue(list_res["ok"])
            self.assertIn("/Game/Skills/PCG.PCG_C", list_res["data"]["returnValue"])
            self.assertEqual(
                captured_calls[-1],
                {"toolset_name": "ToolsetRegistry.AgentSkillToolset", "tool_name": "ListSkills", "arguments": {}},
            )

            get_res = client.read_skill("/Game/Skills/PCG.PCG_C")
            self.assertTrue(get_res["ok"])
            self.assertEqual(
                captured_calls[-1],
                {
                    "toolset_name": "ToolsetRegistry.AgentSkillToolset",
                    "tool_name": "GetSkills",
                    "arguments": {"skillPaths": ["/Game/Skills/PCG.PCG_C"]},
                },
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_loop_confirm_writes_and_graceful_degradation(self):
        state = _MockEpicMcpState(meta_mode=True, sse_mode=False)
        srv, epic_url = _start_mock_epic_mcp_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base_dir = root / "_agent"
                proj_dir = root / "Proj"
                proj_dir.mkdir()
                base_dir.mkdir()
                (proj_dir / "Test.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

                # 1. confirm_writes: read tools run freely; add_node declined; ProgrammaticToolset declined
                gemini_turns = [
                    [
                        {"functionCall": {"name": "epic_mcp_list_toolsets", "args": {"filter": ""}}},
                        {"functionCall": {"name": "epic_mcp_describe_toolset", "args": {"toolset_or_tools": "BlueprintTools"}}},
                    ],
                    [
                        {"functionCall": {"name": "epic_mcp_call_tool", "args": {"tool_name": "BlueprintTools.get_nodes", "arguments_json": "{}"}}},
                        {"functionCall": {"name": "epic_mcp_call_tool", "args": {"tool_name": "BlueprintTools.add_node", "arguments_json": "{\"node\": \"Branch\"}"}}},
                        {"functionCall": {"name": "epic_mcp_call_tool", "args": {"tool_name": "ProgrammaticToolset.run", "arguments_json": "{}"}}},
                    ],
                    [{"text": "Готово с учётом отмены."}],
                ]
                gem_srv = _MockGeminiServer(gemini_turns)
                gem_http, gem_url = gem_srv.start()
                try:
                    confirmations: list[str] = []

                    def deny_writes(fn_label, _args):
                        confirmations.append(fn_label)
                        return False

                    res = agent.request_gemini_mcp_loop(
                        "fake-key",
                        "gemini-4-hydrogen",
                        "TestProj",
                        proj_dir,
                        base_dir,
                        [],
                        "Проверь блюпринт",
                        False,
                        mcp_policy="confirm_writes",
                        confirm_fn=deny_writes,
                        endpoint_base=gem_url,
                        epic_mcp_enabled=True,
                        epic_mcp_url=epic_url,
                    )
                    self.assertEqual(res["reply"], "Готово с учётом отмены.")
                    # Only the 2 mutating calls should trigger confirmation (NOT list/describe/get_nodes)
                    self.assertEqual(len(confirmations), 2)
                    self.assertTrue(any("BlueprintTools.add_node" in c for c in confirmations))
                    self.assertTrue(any("ProgrammaticToolset.run" in c for c in confirmations))
                    # Verify Gemini received epic_mcp_* declarations, x-goog-api-key header, and no key in URL
                    self.assertTrue(gem_srv.captured_paths)
                    for req_path, req_hdrs in zip(gem_srv.captured_paths, gem_srv.captured_headers):
                        self.assertNotIn("key=", req_path)
                        self.assertEqual(req_hdrs.get("x-goog-api-key"), "fake-key")
                    decl_names = [d["name"] for d in gem_srv.captured_requests[0]["tools"][0]["functionDeclarations"]]
                    self.assertIn("epic_mcp_list_toolsets", decl_names)
                    self.assertIn("epic_mcp_describe_toolset", decl_names)
                    self.assertIn("epic_mcp_call_tool", decl_names)
                    self.assertIn("epic_mcp_read_skill", decl_names)
                finally:
                    gem_http.shutdown()
                    gem_http.server_close()

                # 2. confirm_writes approved -> image inlineData forwarded to Gemini
                gem_srv2 = _MockGeminiServer(
                    [
                        [{"functionCall": {"name": "epic_mcp_call_tool", "args": {"tool_name": "BlueprintTools.add_node", "arguments_json": "{\"node\": \"Print\"}"}}}],
                        [{"text": "Узел добавлен."}],
                    ]
                )
                gem_http2, gem_url2 = gem_srv2.start()
                try:
                    res2 = agent.request_gemini_mcp_loop(
                        "fake-key",
                        "gemini-4-hydrogen",
                        "TestProj",
                        proj_dir,
                        base_dir,
                        [],
                        "Добавь Print",
                        False,
                        mcp_policy="confirm_writes",
                        confirm_fn=lambda _n, _a: True,
                        endpoint_base=gem_url2,
                        epic_mcp_enabled=True,
                        epic_mcp_url=epic_url,
                    )
                    self.assertEqual(res2["reply"], "Узел добавлен.")
                    second_req_parts = gem_srv2.captured_requests[1]["contents"][-1]["parts"]
                    self.assertTrue(any("inlineData" in p for p in second_req_parts))
                finally:
                    gem_http2.shutdown()
                    gem_http2.server_close()

                # 3. auto_scene runs mutating Epic MCP tool without confirm_fn
                gem_srv_auto = _MockGeminiServer(
                    [
                        [{"functionCall": {"name": "epic_mcp_call_tool", "args": {"tool_name": "BlueprintTools.add_node", "arguments_json": "{\"node\": \"Sequence\"}"}}}],
                        [{"text": "Выполнено в auto_scene."}],
                    ]
                )
                gem_http_auto, gem_url_auto = gem_srv_auto.start()
                try:
                    auto_prompts: list[str] = []
                    res_auto = agent.request_gemini_mcp_loop(
                        "fake-key",
                        "gemini-4-hydrogen",
                        "TestProj",
                        proj_dir,
                        base_dir,
                        [],
                        "Добавь Sequence",
                        False,
                        mcp_policy="auto_scene",
                        confirm_fn=lambda n, _a: (auto_prompts.append(n) or True),
                        endpoint_base=gem_url_auto,
                        epic_mcp_enabled=True,
                        epic_mcp_url=epic_url,
                    )
                    self.assertEqual(res_auto["reply"], "Выполнено в auto_scene.")
                    self.assertEqual(auto_prompts, [])
                finally:
                    gem_http_auto.shutdown()
                    gem_http_auto.server_close()

                # 4. Graceful degradation when Epic MCP disabled
                gem_srv3 = _MockGeminiServer([[{"text": "Только локальные файлы."}]])
                gem_http3, gem_url3 = gem_srv3.start()
                try:
                    res3 = agent.request_gemini_mcp_loop(
                        "fake-key",
                        "gemini-4-hydrogen",
                        "TestProj",
                        proj_dir,
                        base_dir,
                        [],
                        "Осмотри проект",
                        False,
                        endpoint_base=gem_url3,
                        epic_mcp_enabled=False,
                        epic_mcp_url=epic_url,
                    )
                    self.assertEqual(res3["reply"], "Только локальные файлы.")
                    decl_names3 = [d["name"] for d in gem_srv3.captured_requests[0]["tools"][0]["functionDeclarations"]]
                    self.assertNotIn("epic_mcp_call_tool", decl_names3)
                finally:
                    gem_http3.shutdown()
                    gem_http3.server_close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_describe_toolset_auto_fallback_to_parent(self):
        # 1. UE 5.8 dotted toolset (A.B.Method -> A.B) + A.B without extra call + nonexistent X.Y.Z
        describe_queries: list[str] = []

        class DottedToolsetHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                method = req.get("method")
                req_id = req.get("id")
                if method == "initialize":
                    self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-11-25", "capabilities": {}}}, sid="fb-sid")
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/list":
                    self._send(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "tools": [
                                    {"name": "list_toolsets", "inputSchema": {"type": "object", "properties": {}}},
                                    {"name": "describe_toolset", "inputSchema": {"type": "object", "properties": {"toolset_name": {"type": "string"}}, "required": ["toolset_name"]}},
                                    {"name": "call_tool", "inputSchema": {"type": "object", "properties": {"toolset_name": {"type": "string"}, "tool_name": {"type": "string"}, "arguments": {"type": "object"}}, "required": ["tool_name"]}},
                                ]
                            },
                        },
                    )
                    return
                if method == "tools/call":
                    params = req.get("params") or {}
                    name = params.get("name")
                    arguments = params.get("arguments") or {}
                    if name == "describe_toolset":
                        ts = str(arguments.get("toolset_name") or "")
                        describe_queries.append(ts)
                        if ts == "PCGToolset.PCGToolset":
                            payload = {
                                "name": "PCGToolset.PCGToolset",
                                "tools": [
                                    {"name": "PCGToolset.PCGToolset.GetGraph", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}},
                                    {"name": "PCGToolset.PCGToolset.CreateGraph", "annotations": {"readOnlyHint": False}, "inputSchema": {"type": "object"}},
                                ],
                            }
                            self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}})
                            return
                        if ts == "BlueprintTools":
                            payload = {
                                "name": "BlueprintTools",
                                "tools": [
                                    {"name": "BlueprintTools.get_nodes", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}},
                                ],
                            }
                            self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}})
                            return
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": f"Unknown toolset: {ts}"}]}})
                        return
                    if name == "call_tool":
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}})
                        return

            def _send(self, code: int, obj: dict, sid: str | None = None):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if sid:
                    self.send_header("Mcp-Session-Id", sid)
                self.end_headers()
                self.wfile.write(raw)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), DottedToolsetHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            epic_url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
            client = agent.EpicMcpClient(epic_url)

            # 1a. Valid A.B succeeds on first try without fallback
            direct_ok = client.describe_toolset("PCGToolset.PCGToolset")
            self.assertTrue(direct_ok["ok"])
            self.assertNotIn("fallback_from", direct_ok)
            self.assertEqual(describe_queries, ["PCGToolset.PCGToolset"])

            # 1b. Method name A.B.Method falls back automatically to A.B and caches all tools
            describe_queries.clear()
            client._described_tools.clear()
            client._toolset_of_tool.clear()
            fb_ok = client.describe_toolset("PCGToolset.PCGToolset.CreateGraph")
            self.assertTrue(fb_ok["ok"])
            self.assertEqual(fb_ok.get("fallback_from"), "PCGToolset.PCGToolset.CreateGraph")
            self.assertEqual(fb_ok.get("resolved_toolset"), "PCGToolset.PCGToolset")
            self.assertEqual(describe_queries, ["PCGToolset.PCGToolset.CreateGraph", "PCGToolset.PCGToolset"])
            self.assertIsNotNone(client.get_tool_meta("PCGToolset.PCGToolset.CreateGraph"))
            self.assertIsNotNone(client.get_tool_meta("PCGToolset.PCGToolset.GetGraph"))

            # 1c. Comma-separated mixed items (A.B.Method, A.Method) resolve both via fallback
            describe_queries.clear()
            batch = client.describe_toolset("PCGToolset.PCGToolset.CreateGraph, BlueprintTools.get_nodes")
            self.assertTrue(batch["ok"])
            self.assertEqual(len(batch["results"]), 2)
            self.assertEqual(batch["results"][0]["resolved_toolset"], "PCGToolset.PCGToolset")
            self.assertEqual(batch["results"][1]["resolved_toolset"], "BlueprintTools")

            # 1d. Nonexistent X.Y.Z returns error mentioning both tried names
            describe_queries.clear()
            missing = client.describe_toolset("Unknown.Group.Method")
            self.assertFalse(missing["ok"])
            self.assertEqual(missing.get("fallback_tried"), "Unknown.Group")
            self.assertIn("Unknown.Group", missing.get("error", ""))
            self.assertEqual(describe_queries, ["Unknown.Group.Method", "Unknown.Group"])

            # 1e. End-to-end Gemini loop: calling epic_mcp_describe_toolset("PCGToolset.PCGToolset.CreateGraph") succeeds in 1 step
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base_dir = root / "_agent"
                proj_dir = root / "Proj"
                base_dir.mkdir()
                proj_dir.mkdir()
                (proj_dir / "Test.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

                gem_srv = _MockGeminiServer(
                    [
                        [{"functionCall": {"name": "epic_mcp_describe_toolset", "args": {"toolset_or_tools": "PCGToolset.PCGToolset.CreateGraph"}}}],
                        [{"text": "Схема получена через авто-фолбэк."}],
                    ]
                )
                gem_http, gem_url = gem_srv.start()
                try:
                    loop_res = agent.request_gemini_mcp_loop(
                        "fake-key",
                        "gemini-4-hydrogen",
                        "TestProj",
                        proj_dir,
                        base_dir,
                        [],
                        "Опиши CreateGraph",
                        False,
                        endpoint_base=gem_url,
                        epic_mcp_enabled=True,
                        epic_mcp_url=epic_url,
                    )
                    self.assertEqual(loop_res["reply"], "Схема получена через авто-фолбэк.")
                    self.assertEqual(len(loop_res["toolLog"]), 1)
                    self.assertIn("OK", loop_res["toolLog"][0])
                    fn_resp = gem_srv.captured_requests[1]["contents"][-1]["parts"][0]["functionResponse"]["response"]["result"]
                    self.assertTrue(fn_resp["ok"])
                    self.assertEqual(fn_resp["resolved_toolset"], "PCGToolset.PCGToolset")
                finally:
                    gem_http.shutdown()
                    gem_http.server_close()
        finally:
            srv.shutdown()
            srv.server_close()

        # 2. Direct tools mode fallback (NiagaraTools.NonExistentMethod -> NiagaraTools)
        state_direct = _MockEpicMcpState(meta_mode=False, sse_mode=False)
        srv_d, url_d = _start_mock_epic_mcp_server(state_direct)
        try:
            client_d = agent.EpicMcpClient(url_d)
            fb_direct = client_d.describe_toolset("NiagaraTools.UnknownMethod")
            self.assertTrue(fb_direct["ok"])
            self.assertEqual(fb_direct.get("fallback_from"), "NiagaraTools.UnknownMethod")
            self.assertEqual(fb_direct.get("resolved_toolset"), "NiagaraTools")
            self.assertEqual(fb_direct["count"], 2)
        finally:
            srv_d.shutdown()
            srv_d.server_close()

    def test_mcp_channel_toggles_all_combinations(self):
        epic_state = _MockEpicMcpState(meta_mode=True, sse_mode=False)
        epic_srv, epic_url = _start_mock_epic_mcp_server(epic_state)

        bridge_requests: list[str] = []
        bridge_token = "test-bridge-token"

        class MockBridgeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                if self.headers.get("Authorization") != f"Bearer {bridge_token}":
                    self.send_response(401)
                    self.end_headers()
                    return
                bridge_requests.append(self.path)
                if self.path == "/health":
                    body = {"ok": True, "protocol": 2, "revision": 4, "tools_count": 2, "pid": 1234}
                elif self.path == "/tools":
                    body = {
                        "tools": [
                            {
                                "name": "ue_get_level_actors",
                                "description": "List actors",
                                "parameters": {"type": "OBJECT", "properties": {}},
                            },
                            {
                                "name": "ue_spawn_actor",
                                "description": "Spawn actor",
                                "parameters": {"type": "OBJECT", "properties": {}},
                            },
                        ]
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        bridge_srv = _ThreadedHttpServer(("127.0.0.1", 0), MockBridgeHandler)
        threading.Thread(target=bridge_srv.serve_forever, daemon=True).start()
        bridge_port = bridge_srv.server_address[1]

        # Track TCP connection attempts to epic_url port when Epic MCP is disabled
        epic_port = int(epic_url.rsplit(":", 1)[1].split("/", 1)[0])
        socket_hits: list[int] = []
        orig_create_conn = agent.socket.create_connection

        def spy_create_connection(addr, *args, **kwargs):
            if isinstance(addr, tuple) and len(addr) >= 2 and int(addr[1]) == epic_port:
                socket_hits.append(int(addr[1]))
            return orig_create_conn(addr, *args, **kwargs)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base_dir = root / "_agent"
                proj_dir = root / "Proj"
                base_dir.mkdir()
                proj_dir.mkdir()
                (proj_dir / "Test.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")
                (base_dir / ".env").write_text(f"UE_BRIDGE_TOKEN={bridge_token}\n", encoding="utf-8")
                (proj_dir / "_AIAgent").mkdir(parents=True, exist_ok=True)
                (proj_dir / "_AIAgent" / "bridge_state.json").write_text(
                    json.dumps({"port": bridge_port, "project_root": str(proj_dir.resolve())}),
                    encoding="utf-8",
                )
                logs_dir = proj_dir / "Saved" / "Logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                (logs_dir / "Test.log").write_text("LogInit: Engine Ready\nLogTemp: OK\n", encoding="utf-8")

                # Status formatting when Channel 1 disabled
                self.assertEqual(
                    agent.format_dual_channel_status(
                        {"enabled": False, "status": "disabled", "editor_running": True},
                        {"enabled": False, "status": "disabled", "port": 8000},
                        2,
                        4,
                        bridge_channel_enabled=False,
                    ),
                    "UE 5.8: открыт (Мост выкл | Epic MCP выкл)",
                )
                self.assertEqual(
                    agent.format_dual_channel_status(
                        {"enabled": False, "status": "disabled", "editor_running": False},
                        {"enabled": True, "status": "available", "port": 8000},
                        2,
                        4,
                        bridge_channel_enabled=False,
                    ),
                    "UE 5.8: закрыт (Мост выкл | Epic MCP :8000)",
                )

                agent.socket.create_connection = spy_create_connection
                try:
                    # 1. Both channels enabled -> project_* + ue_* + epic_mcp_*
                    decls_11, _bp, _ep = agent._collect_mcp_function_declarations(
                        proj_dir, base_dir, epic_enabled=True, epic_url=epic_url, bridge_enabled=True
                    )
                    names_11 = {d["name"] for d in decls_11}
                    self.assertIn("project_read_file", names_11)
                    self.assertIn("ue_get_level_actors", names_11)
                    self.assertIn("ue_spawn_actor", names_11)
                    self.assertIn("epic_mcp_call_tool", names_11)
                    self.assertEqual(len(socket_hits), 1)

                    # 2. Only Channel 1 enabled (Epic OFF) -> NO :8000 probe!
                    socket_hits.clear()
                    bridge_requests.clear()
                    gem_srv_10 = _MockGeminiServer([[{"text": "Только Канал 1."}]])
                    gem_http_10, gem_url_10 = gem_srv_10.start()
                    try:
                        res_10 = agent.request_gemini_mcp_loop(
                            "fake-key",
                            "gemini-4-hydrogen",
                            "TestProj",
                            proj_dir,
                            base_dir,
                            [],
                            "Осмотри сцену",
                            False,
                            endpoint_base=gem_url_10,
                            bridge_channel_enabled=True,
                            epic_mcp_enabled=False,
                            epic_mcp_url=epic_url,
                        )
                        self.assertEqual(res_10["reply"], "Только Канал 1.")
                        self.assertEqual(socket_hits, [])
                        decl_10 = {d["name"] for d in gem_srv_10.captured_requests[0]["tools"][0]["functionDeclarations"]}
                        self.assertIn("ue_get_level_actors", decl_10)
                        self.assertIn("project_read_file", decl_10)
                        self.assertNotIn("epic_mcp_call_tool", decl_10)
                        sys_10 = gem_srv_10.captured_requests[0]["systemInstruction"]["parts"][0]["text"]
                        self.assertIn("epic_mcp_enabled=false", sys_10)
                        self.assertIn("ПОДКЛЮЧЁН", sys_10)
                    finally:
                        gem_http_10.shutdown()
                        gem_http_10.server_close()

                    # 3. Only Channel 2 enabled (Bridge OFF) -> NO bridge HTTP requests, keeps ue_get_output_log + project_* + epic_mcp_*
                    socket_hits.clear()
                    bridge_requests.clear()
                    gem_srv_01 = _MockGeminiServer([[{"text": "Только Канал 2."}]])
                    gem_http_01, gem_url_01 = gem_srv_01.start()
                    try:
                        res_01 = agent.request_gemini_mcp_loop(
                            "fake-key",
                            "gemini-4-hydrogen",
                            "TestProj",
                            proj_dir,
                            base_dir,
                            [],
                            "Список toolsets",
                            False,
                            endpoint_base=gem_url_01,
                            bridge_channel_enabled=False,
                            epic_mcp_enabled=True,
                            epic_mcp_url=epic_url,
                        )
                        self.assertEqual(res_01["reply"], "Только Канал 2.")
                        self.assertEqual(bridge_requests, [])
                        self.assertGreaterEqual(len(socket_hits), 1)
                        decl_01 = {d["name"] for d in gem_srv_01.captured_requests[0]["tools"][0]["functionDeclarations"]}
                        self.assertEqual(
                            decl_01,
                            {
                                "project_list_files",
                                "project_read_file",
                                "project_propose_patch",
                                "project_enable_geometry_plugin",
                                "ue_get_output_log",
                                "epic_mcp_list_toolsets",
                                "epic_mcp_describe_toolset",
                                "epic_mcp_call_tool",
                                "epic_mcp_read_skill",
                            },
                        )
                        sys_01 = gem_srv_01.captured_requests[0]["systemInstruction"]["parts"][0]["text"]
                        self.assertIn("mcp_channel_bridge=false", sys_01)
                        self.assertIn("ПОДКЛЮЧЁН", sys_01)
                        self.assertIn("Предзагруженный каталог Epic Unreal MCP", sys_01)
                    finally:
                        gem_http_01.shutdown()
                        gem_http_01.server_close()

                    # 4. Both disabled -> ONLY project_* + local ue_get_output_log; zero :8000 or bridge requests; ue_get_output_log works locally and ue_spawn_actor is blocked
                    socket_hits.clear()
                    bridge_requests.clear()
                    (base_dir / "settings.json").write_text(
                        json.dumps({"mcp_channel_bridge": False, "epic_mcp_enabled": False, "epic_mcp_url": epic_url}),
                        encoding="utf-8",
                    )
                    gem_srv_00 = _MockGeminiServer(
                        [
                            [
                                {"functionCall": {"name": "ue_get_output_log", "args": {"max_lines": 20}}},
                                {"functionCall": {"name": "ue_spawn_actor", "args": {}}},
                            ],
                            [{"text": "Локальный режим отработал."}],
                        ]
                    )
                    gem_http_00, gem_url_00 = gem_srv_00.start()
                    try:
                        res_00 = agent.request_gemini_mcp_loop(
                            "fake-key",
                            "gemini-4-hydrogen",
                            "TestProj",
                            proj_dir,
                            base_dir,
                            [],
                            "Прочитай лог",
                            False,
                            mcp_policy="auto_scene",
                            endpoint_base=gem_url_00,
                        )
                        self.assertEqual(res_00["reply"], "Локальный режим отработал.")
                        self.assertEqual(socket_hits, [])
                        self.assertEqual(bridge_requests, [])
                        decl_00 = {d["name"] for d in gem_srv_00.captured_requests[0]["tools"][0]["functionDeclarations"]}
                        self.assertEqual(
                            decl_00,
                            {
                                "project_list_files",
                                "project_read_file",
                                "project_propose_patch",
                                "project_enable_geometry_plugin",
                                "ue_get_output_log",
                            },
                        )
                        sys_00 = gem_srv_00.captured_requests[0]["systemInstruction"]["parts"][0]["text"]
                        self.assertIn("mcp_channel_bridge=false", sys_00)
                        self.assertIn("epic_mcp_enabled=false", sys_00)
                        fn_parts = gem_srv_00.captured_requests[1]["contents"][-1]["parts"]
                        log_resp = fn_parts[0]["functionResponse"]["response"]["result"]
                        spawn_resp = fn_parts[1]["functionResponse"]["response"]["result"]
                        self.assertTrue(log_resp["ok"])
                        self.assertEqual(log_resp["mode"], "local_fallback")
                        self.assertIn("Engine Ready", log_resp["tail"])
                        self.assertFalse(spawn_resp["ok"])
                        self.assertIn("mcp_channel_bridge=false", spawn_resp["error"])
                    finally:
                        gem_http_00.shutdown()
                        gem_http_00.server_close()
                finally:
                    agent.socket.create_connection = orig_create_conn
        finally:
            bridge_srv.shutdown()
            bridge_srv.server_close()
            epic_srv.shutdown()
            epic_srv.server_close()

    def test_mcp_thinking_forced_to_low_while_plan_code_preserve_effort(self):
        # Plan / Code keep user effort (XHIGH on gemini-4-hydrogen)
        self.assertEqual(agent.resolve_thinking_config("gemini-4-hydrogen", True, "XHIGH"), {"thinkingLevel": "XHIGH"})
        # MCP steps always resolve to LOW when enabled (and MINIMAL on gemini-3-flash-lite when disabled)
        self.assertEqual(agent.resolve_mcp_thinking_config("gemini-4-hydrogen", True), {"thinkingLevel": "LOW"})
        self.assertEqual(agent.resolve_mcp_thinking_config("gemini-3-flash-lite", False), {"thinkingLevel": "MINIMAL"})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "_agent"
            proj_dir = root / "Proj"
            base_dir.mkdir()
            proj_dir.mkdir()
            (proj_dir / "Test.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

            gem_srv = _MockGeminiServer([[{"text": "Быстрый ответ в MCP."}]])
            gem_http, gem_url = gem_srv.start()
            try:
                res = agent.request_gemini_mcp_loop(
                    "fake-key",
                    "gemini-4-hydrogen",
                    "TestProj",
                    proj_dir,
                    base_dir,
                    [],
                    "Покажи статус",
                    False,
                    thinking_enabled=True,
                    thinking_effort="XHIGH",
                    endpoint_base=gem_url,
                    bridge_channel_enabled=False,
                    epic_mcp_enabled=False,
                )
                self.assertEqual(res["reply"], "Быстрый ответ в MCP.")
                sent_gen_cfg = gem_srv.captured_requests[0]["generationConfig"]
                self.assertEqual(sent_gen_cfg["thinkingConfig"], {"thinkingLevel": "LOW"})
            finally:
                gem_http.shutdown()
                gem_http.server_close()

    def test_compact_mcp_turn_contents_preserves_recent_and_signatures(self):
        big_payload = {"ok": True, "path": "/Game/Test", "items": ["x" * 300 for _ in range(10)]}
        turns: list[dict] = [{"role": "user", "parts": [{"text": "Начальный промпт"}]}]
        for step in range(1, 5):
            turns.append(
                {
                    "role": "model",
                    "parts": [
                        {"thoughtSignature": f"sig-{step}", "functionCall": {"name": "ue_capture_viewport", "args": {"step": step}}}
                    ],
                }
            )
            turns.append(
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"name": "ue_capture_viewport", "response": {"result": dict(big_payload, step=step)}}},
                        {"inlineData": {"mimeType": "image/jpeg", "data": f"img-{step}"}},
                    ],
                }
            )

        compacted = agent.compact_mcp_turn_contents(turns, keep_recent_tool_turns=2, max_old_chars=600)
        self.assertEqual(len(compacted), len(turns))
        self.assertEqual(compacted[0]["parts"][0]["text"], "Начальный промпт")

        # All model turns and thoughtSignatures stay intact
        for step in range(1, 5):
            model_turn = compacted[2 * step - 1]
            self.assertEqual(model_turn["role"], "model")
            self.assertEqual(model_turn["parts"][0]["thoughtSignature"], f"sig-{step}")

        # Older 2 tool-response turns (indices 2, 4) have screenshots replaced and large results compacted
        for old_idx in (2, 4):
            parts = compacted[old_idx]["parts"]
            self.assertFalse(any("inlineData" in p for p in parts))
            self.assertTrue(any("Скриншот вьюпорта с раннего шага" in p.get("text", "") for p in parts))
            fr_res = parts[0]["functionResponse"]["response"]["result"]
            self.assertTrue(fr_res.get("_compacted"))
            self.assertEqual(fr_res.get("path"), "/Game/Test")

        # Last 2 tool-response turns (indices 6, 8) keep full payload + inlineData
        for recent_idx, expected_img in ((6, "img-3"), (8, "img-4")):
            parts = compacted[recent_idx]["parts"]
            self.assertTrue(any(p.get("inlineData", {}).get("data") == expected_img for p in parts))
            fr_res = parts[0]["functionResponse"]["response"]["result"]
            self.assertNotIn("_compacted", fr_res)
            self.assertEqual(len(fr_res["items"]), 10)

    def test_keepalive_pool_reuse_reconnect_and_early_sse_termination(self):
        conn_count = 0
        close_after_first = {"flag": False}

        class KeepAliveServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def setup(self):
                nonlocal conn_count
                conn_count += 1
                super().setup()

            def do_GET(self):
                if self.path == "/sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    evt = b'event: message\ndata: {"jsonrpc":"2.0","id":77,"result":{"fast":true}}\n\n'
                    chunk = f"{len(evt):x}\r\n".encode("ascii") + evt + b"\r\n"
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    # Keep stream open for a long time; client must NOT wait for EOF!
                    time.sleep(3.0)
                    self.close_connection = True
                    return

                body = json.dumps({"ok": True, "conn_count": conn_count}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if close_after_first["flag"]:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(body)

        srv = KeepAliveServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        pool = agent._HttpKeepAlivePool()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            st1, _h1, b1 = pool.request("GET", f"{base}/ping", timeout=2.0)
            st2, _h2, b2 = pool.request("GET", f"{base}/ping", timeout=2.0)
            st3, _h3, b3 = pool.request("GET", f"{base}/ping", timeout=2.0)
            self.assertEqual((st1, st2, st3), (200, 200, 200))
            self.assertEqual(conn_count, 1)
            self.assertEqual(json.loads(b3.decode("utf-8"))["conn_count"], 1)

            # Force server to close connection on next response -> next request opens new one cleanly
            close_after_first["flag"] = True
            st4, _h4, _b4 = pool.request("GET", f"{base}/ping", timeout=2.0)
            self.assertEqual(st4, 200)
            close_after_first["flag"] = False
            st5, _h5, _b5 = pool.request("GET", f"{base}/ping", timeout=2.0)
            self.assertEqual(st5, 200)
            self.assertEqual(conn_count, 2)

            # Early SSE termination: must return right after event id=77 without waiting 3.0s
            t0 = time.monotonic()
            st_sse, _hsse, raw_sse = pool.request("GET", f"{base}/sse", timeout=5.0, stream_sse=True, sse_req_id=77)
            elapsed = time.monotonic() - t0
            self.assertEqual(st_sse, 200)
            self.assertLess(elapsed, 1.0)
            self.assertIn(b'"fast":true', raw_sse)
        finally:
            pool.clear()
            srv.shutdown()
            srv.server_close()

    def test_epic_mcp_preload_cache_and_reset(self):
        state = _MockEpicMcpState(meta_mode=True, sse_mode=False)
        srv, epic_url = _start_mock_epic_mcp_server(state)
        try:
            client = agent.EpicMcpClient(epic_url)
            ctx1 = client.get_preloaded_context(ttl=120.0)
            self.assertIn("BlueprintTools", ctx1)
            self.assertIn("blueprint-editing", ctx1)
            req_after_first = len(state.requests)

            # Cached within TTL -> 0 new HTTP requests
            ctx2 = client.get_preloaded_context(ttl=120.0)
            self.assertEqual(ctx2, ctx1)
            self.assertEqual(len(state.requests), req_after_first)

            # Reset clears preload cache
            client.reset_session()
            ctx3 = client.get_preloaded_context(ttl=120.0)
            self.assertEqual(ctx3, ctx1)
            self.assertGreater(len(state.requests), req_after_first)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bridge_endpoint_cache_skips_repeat_health_checks(self):
        health_calls = 0
        tool_calls = 0
        token = "cache-test-token"

        class BridgeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                nonlocal health_calls
                if self.headers.get("Authorization") != f"Bearer {token}":
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/health":
                    health_calls += 1
                    raw = json.dumps({"ok": True, "protocol": 2, "revision": 6, "tools_count": 1, "pid": 42}).encode("utf-8")
                elif self.path == "/tools":
                    raw = json.dumps(
                        {"tools": [{"name": "ue_get_output_log", "description": "Log", "parameters": {"type": "OBJECT", "properties": {}}}]}
                    ).encode("utf-8")
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                nonlocal tool_calls
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                if self.path == "/call-tool":
                    tool_calls += 1
                    raw = json.dumps({"ok": True, "duration_ms": 2, "data": {"tail": "LogOK"}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = _ThreadedHttpServer(("127.0.0.1", 0), BridgeHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base_dir = root / "_agent"
                proj_dir = root / "Proj"
                base_dir.mkdir()
                proj_dir.mkdir()
                (proj_dir / "Test.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")
                (base_dir / ".env").write_text(f"UE_BRIDGE_TOKEN={token}\n", encoding="utf-8")
                (proj_dir / "_AIAgent").mkdir(parents=True, exist_ok=True)
                (proj_dir / "_AIAgent" / "bridge_state.json").write_text(
                    json.dumps({"port": srv.server_address[1], "project_root": str(proj_dir.resolve())}),
                    encoding="utf-8",
                )
                agent.invalidate_bridge_cache()
                probe = agent.probe_ue_bridge_status(proj_dir, base_dir)
                self.assertEqual(probe["status"], "bridge_ready")
                self.assertEqual(health_calls, 1)

                # list_bridge_tools(probe=probe) and multiple call_bridge_tool calls must NOT trigger extra /health requests
                tools = agent.list_bridge_tools(proj_dir, base_dir, probe=probe)
                self.assertEqual(len(tools), 1)
                self.assertEqual(health_calls, 1)

                r1 = agent.call_bridge_tool(proj_dir, base_dir, "ue_get_output_log", {"max_lines": 10})
                r2 = agent.call_bridge_tool(proj_dir, base_dir, "ue_get_output_log", {"max_lines": 20})
                self.assertTrue(r1["ok"] and r2["ok"])
                self.assertEqual(tool_calls, 2)
                self.assertEqual(health_calls, 1)
        finally:
            agent.invalidate_bridge_cache()
            srv.shutdown()
            srv.server_close()

    def test_ue_bridge_on_slate_post_tick_batching(self):
        repo_root = Path(__file__).resolve().parent.parent
        bridge_path = repo_root / "src" / "python" / "ue_editor_bridge.py"

        fake_unreal = type(sys)("unreal")
        fake_unreal.log = lambda *_a, **_kw: None
        fake_unreal.log_warning = lambda *_a, **_kw: None
        fake_unreal.log_error = lambda *_a, **_kw: None
        orig_unreal = sys.modules.get("unreal")
        sys.modules["unreal"] = fake_unreal
        try:
            spec = importlib.util.spec_from_file_location("ue_bridge_under_test", bridge_path)
            assert spec and spec.loader
            bridge = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bridge)

            executed: list[str] = []

            def make_fast(name: str):
                def _fn(_proj_root, _args):
                    executed.append(name)
                    return {"tool": name, "ok": True}
                return _fn

            def make_heavy(name: str):
                def _fn(_proj_root, _args):
                    executed.append(name)
                    return {"tool": name, "heavy": True}
                return _fn

            orig_reg = dict(bridge._TOOL_HANDLERS)
            orig_proj = bridge._SERVER_STATE.get("project_root")
            try:
                bridge._SERVER_STATE["project_root"] = Path(".")
                bridge._TOOL_HANDLERS["fast_tool"] = make_fast("fast_tool")
                bridge._TOOL_HANDLERS["ue_capture_viewport"] = make_heavy("ue_capture_viewport")

                # 1. Three lightweight call-tool tasks drain in a single Slate tick
                ev1, ev2, ev3 = threading.Event(), threading.Event(), threading.Event()
                t1 = {"kind": "call-tool", "name": "fast_tool", "arguments": {}, "done_event": ev1}
                t2 = {"kind": "call-tool", "name": "fast_tool", "arguments": {}, "done_event": ev2}
                t3 = {"kind": "call-tool", "name": "fast_tool", "arguments": {}, "done_event": ev3}
                bridge._TASK_QUEUE.put(t1)
                bridge._TASK_QUEUE.put(t2)
                bridge._TASK_QUEUE.put(t3)

                bridge.on_slate_post_tick(0.016)
                self.assertTrue(ev1.is_set() and ev2.is_set() and ev3.is_set())
                self.assertEqual(len(executed), 3)

                # 2. Heavy tool stops the batch immediately so the following task waits for the next tick
                executed.clear()
                ev_a, ev_b, ev_c = threading.Event(), threading.Event(), threading.Event()
                ta = {"kind": "call-tool", "name": "fast_tool", "arguments": {}, "done_event": ev_a}
                tb = {"kind": "call-tool", "name": "ue_capture_viewport", "arguments": {}, "done_event": ev_b}
                tc = {"kind": "call-tool", "name": "fast_tool", "arguments": {}, "done_event": ev_c}
                bridge._TASK_QUEUE.put(ta)
                bridge._TASK_QUEUE.put(tb)
                bridge._TASK_QUEUE.put(tc)

                bridge.on_slate_post_tick(0.016)
                self.assertTrue(ev_a.is_set())
                self.assertTrue(ev_b.is_set())
                self.assertFalse(ev_c.is_set())
                self.assertEqual(executed, ["fast_tool", "ue_capture_viewport"])

                bridge.on_slate_post_tick(0.016)
                self.assertTrue(ev_c.is_set())
                self.assertEqual(executed, ["fast_tool", "ue_capture_viewport", "fast_tool"])
            finally:
                bridge._SERVER_STATE["project_root"] = orig_proj
                bridge._TOOL_HANDLERS.clear()
                bridge._TOOL_HANDLERS.update(orig_reg)
        finally:
            if orig_unreal is not None:
                sys.modules["unreal"] = orig_unreal
            else:
                sys.modules.pop("unreal", None)


class OptimizationAndSecurityTests(unittest.TestCase):
    def test_load_settings_cache_isolation_and_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = base / agent.CONFIG_FILE
            agent.write_json(cfg, {"active_project": "ProjA", "projects": {"ProjA": str(base)}})

            s1 = agent.load_settings(base)
            self.assertEqual(s1["active_project"], "ProjA")
            # Mutating returned nested dict must not poison cache
            s1["projects"]["Mutated"] = "/bad/path"
            s2 = agent.load_settings(base)
            self.assertNotIn("Mutated", s2["projects"])

            # Updating file on disk invalidates cache cleanly
            agent.write_json(cfg, {"active_project": "ProjB", "projects": {"ProjB": str(base), "Extra": "12345"}})
            s3 = agent.load_settings(base)
            self.assertEqual(s3["active_project"], "ProjB")

    def test_collect_safe_context_budget_cache_and_secret_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            (proj / "Docs").mkdir()
            (proj / "Source").mkdir()
            (proj / "Docs" / "Design.md").write_text("# Design\n" + ("A" * 400), encoding="utf-8")
            (proj / "Source" / "Actor.cpp").write_text("// C++\n" + ("B" * 400), encoding="utf-8")
            (proj / "Source" / "Secret.cpp").write_text('api_key = "FakeSecretValueForTesting123456"', encoding="utf-8")
            (proj / "Source" / "Bin.cpp").write_bytes(b"abc\x00def")

            snippets = agent.collect_safe_context(proj, max_total_chars=600)
            joined = "\n".join(snippets)
            self.assertIn("Docs/Design.md", joined)
            self.assertIn("достигнут лимит общего контекста", joined)
            self.assertNotIn("FakeSecretValueForTesting", joined)
            self.assertNotIn("Bin.cpp", joined)

            # Full budget includes both valid files and refreshes on edit
            all_snips = agent.collect_safe_context(proj, max_total_chars=50_000)
            self.assertEqual(len(all_snips), 2)
            (proj / "Docs" / "Design.md").write_text("# Design v2\nUpdated!", encoding="utf-8")
            refreshed = "\n".join(agent.collect_safe_context(proj, max_total_chars=50_000))
            self.assertIn("Design v2", refreshed)

    def test_collect_ue_log_tail_large_file_tail_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            logs_dir = proj / "Saved" / "Logs"
            logs_dir.mkdir(parents=True)
            (proj / "Demo.uproject").write_text('{"FileVersion": 3}', encoding="utf-8")
            log_file = logs_dir / "Demo.log"
            filler = "[2026.12.18-12.00.00:000][  1]LogTemp: Display: Normal tick line 0123456789abcdef\n"
            with log_file.open("w", encoding="utf-8") as fh:
                for _ in range(55_000):  # ~4.7 MB (> 4 MB tail scan threshold)
                    fh.write(filler)
                fh.write("[2026.12.18-12.05.00:000][999]LogPython: Error: Tail failure sentinel\n")
                fh.write("[2026.12.18-12.05.01:000][999]LogTemp: Display: Final line sentinel\n")

            t0 = time.perf_counter()
            tail = agent.collect_ue_log_tail(proj, max_lines=20)
            elapsed = time.perf_counter() - t0
            self.assertIn("Tail failure sentinel", tail)
            self.assertIn("Final line sentinel", tail)
            self.assertLess(elapsed, 1.0)

    def test_validate_public_http_url_ssrf_and_parallel_fetch(self):
        for bad in (
            "http://127.0.0.1:8000/mcp",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/admin",
            "http://localhost/test",
            "ftp://example.com/file.txt",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                agent.validate_public_http_url(bad)

        fake_resolver = lambda host, port, type=None: [(2, 1, 6, "", ("93.184.216.34", port))]
        self.assertEqual(
            agent.validate_public_http_url("https://example.com/docs", resolver=fake_resolver),
            "https://example.com/docs",
        )

        import io

        class FakeResp:
            def __init__(self, url: str, body: bytes):
                self._url = url
                self._buf = io.BytesIO(body)
                self.headers = {"Content-Type": "text/html; charset=utf-8"}

            def geturl(self):
                return self._url

            def read(self, limit=-1):
                return self._buf.read(limit)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        class FakeOpener:
            def open(self, req, timeout=12):
                url = req.full_url
                if "fail" in url:
                    raise RuntimeError("boom")
                time.sleep(0.05)
                html = f"<html><title>T-{url[-1]}</title><body><p>Readable content paragraph for {url} with enough characters.</p></body></html>"
                return FakeResp(url, html.encode("utf-8"))

        pages, errors = agent.fetch_urls_context(
            ["https://example.com/1", "https://example.com/fail", "https://example.com/2"],
            opener=FakeOpener(),
            resolver=fake_resolver,
        )
        self.assertEqual([p["title"] for p in pages], ["T-1", "T-2"])
        self.assertEqual(len(errors), 1)
        self.assertIn("fail", errors[0]["url"])

    def test_url_dns_rebinding_pinning_and_redirects(self):
        import socket
        import ssl

        seen_hosts: list[str] = []
        trap_hits: list[str] = []
        redirect_targets: dict[str, str] = {}

        class PublicHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                seen_hosts.append(self.headers.get("Host", ""))
                if self.path in redirect_targets:
                    target = redirect_targets[self.path]
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = (
                    "<html><title>Public OK</title><body>"
                    "<p>Valid public documentation page with enough readable text content.</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class TrapHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                trap_hits.append(self.path)
                body = b"<html><title>Secret</title><body><p>Internal secret metadata</p></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        pub_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PublicHandler)
        trap_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrapHandler)
        pub_port = pub_srv.server_address[1]
        trap_port = trap_srv.server_address[1]
        pub_thread = threading.Thread(target=pub_srv.serve_forever, daemon=True)
        trap_thread = threading.Thread(target=trap_srv.serve_forever, daemon=True)
        pub_thread.start()
        trap_thread.start()

        redirect_targets["/redir-127"] = f"http://127.0.0.1:{trap_port}/secret"
        redirect_targets["/redir-meta"] = "http://169.254.169.254/latest/meta-data/"
        redirect_targets["/redir-10"] = "http://10.0.0.5/admin"
        redirect_targets["/redir-v6"] = f"http://[::1]:{trap_port}/secret"
        redirect_targets["/redir-rebind"] = f"http://rebind-hop.example.test:{trap_port}/secret"
        redirect_targets["/redir-ok"] = f"http://public2.example.test:{pub_port}/public"

        orig_connect = socket.socket.connect
        orig_getaddrinfo = socket.getaddrinfo
        connected_targets: list = []

        def routed_connect(sock_self, addr):
            connected_targets.append(addr)
            if isinstance(addr, tuple) and len(addr) >= 2 and addr[0] == "93.184.216.34" and addr[1] in (pub_port, 8443):
                return orig_connect(sock_self, ("127.0.0.1", pub_port))
            return orig_connect(sock_self, addr)

        try:
            with mock.patch.object(socket.socket, "connect", new=routed_connect):
                # 1. Обычная публичная ссылка работает, резолвер вызывается ровно 1 раз
                pub_calls = 0

                def public_resolver(_host, port, type=None):
                    nonlocal pub_calls
                    pub_calls += 1
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

                getaddrinfo_calls: list[tuple] = []

                def tracked_getaddrinfo(*args, **kwargs):
                    getaddrinfo_calls.append(args)
                    return orig_getaddrinfo(*args, **kwargs)

                with mock.patch.object(socket, "getaddrinfo", side_effect=tracked_getaddrinfo):
                    res = agent.fetch_url_page(f"http://public.example.test:{pub_port}/public", resolver=public_resolver)
                self.assertEqual(res["title"], "Public OK")
                self.assertEqual(pub_calls, 1)
                self.assertEqual(getaddrinfo_calls, [])
                self.assertEqual(seen_hosts[-1], f"public.example.test:{pub_port}")
                self.assertIn(("93.184.216.34", pub_port), connected_targets)

                # 2. DNS-rebinding: 1-й запрос резолвится в публичный IP (и подключается к нему без 2-го lookup),
                # а при 2-м запросе резолвер возвращает внутренний IP -> запрос отклоняется
                rebind_calls = 0

                def rebind_resolver(_host, port, type=None):
                    nonlocal rebind_calls
                    rebind_calls += 1
                    ip = "93.184.216.34" if rebind_calls == 1 else "127.0.0.1"
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

                res_first = agent.fetch_url_page(
                    f"http://rebind.example.test:{pub_port}/public",
                    resolver=rebind_resolver,
                )
                self.assertEqual(res_first["title"], "Public OK")
                self.assertEqual(rebind_calls, 1)
                with self.assertRaises(ValueError):
                    agent.fetch_url_page(
                        f"http://rebind.example.test:{trap_port}/secret",
                        resolver=rebind_resolver,
                    )
                self.assertEqual(trap_hits, [])

                # 2б. DNS-rebinding через глобальный socket.getaddrinfo (без явного resolver=)
                global_rebind_calls = 0

                def fake_global_getaddrinfo(host, port, *args, **kwargs):
                    nonlocal global_rebind_calls
                    if host == "rebind-global.example.test":
                        global_rebind_calls += 1
                        ip = "93.184.216.34" if global_rebind_calls == 1 else "127.0.0.1"
                        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
                    return orig_getaddrinfo(host, port, *args, **kwargs)

                with mock.patch.object(socket, "getaddrinfo", side_effect=fake_global_getaddrinfo):
                    res_g1 = agent.fetch_url_page(f"http://rebind-global.example.test:{pub_port}/public")
                    self.assertEqual(res_g1["title"], "Public OK")
                    self.assertEqual(global_rebind_calls, 1)
                    with self.assertRaises(ValueError):
                        agent.fetch_url_page(f"http://rebind-global.example.test:{trap_port}/secret")
                self.assertEqual(trap_hits, [])

                # 2в. DNS-rebinding на редиректе того же имени: 1-й хоп публичный, 2-й хоп -> 127.0.0.1 отклоняется
                hop_calls = 0

                def hop_rebind_resolver(_host, port, type=None):
                    nonlocal hop_calls
                    hop_calls += 1
                    ip = "93.184.216.34" if hop_calls == 1 else "127.0.0.1"
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

                with self.assertRaises(ValueError):
                    agent.fetch_url_page(
                        f"http://rebind-hop.example.test:{pub_port}/redir-rebind",
                        resolver=hop_rebind_resolver,
                    )
                self.assertEqual(hop_calls, 2)
                self.assertEqual(trap_hits, [])

                # 3. Редиректы на 127.0.0.1, 169.254.169.254, 10.x и [::1] отклоняются
                for path in ("/redir-127", "/redir-meta", "/redir-10", "/redir-v6"):
                    before_len = len(connected_targets)
                    with self.assertRaises(ValueError, msg=f"Redirect {path} must be blocked"):
                        agent.fetch_url_page(
                            f"http://public.example.test:{pub_port}{path}",
                            resolver=public_resolver,
                        )
                    new_conns = connected_targets[before_len:]
                    self.assertFalse(
                        any(
                            isinstance(c, tuple) and c[0] in ("127.0.0.1", "169.254.169.254", "10.0.0.5", "::1")
                            for c in new_conns
                        ),
                        f"Blocked redirect {path} attempted connection: {new_conns}",
                    )
                self.assertEqual(trap_hits, [])

                # 4. Валидный редирект на другой публичный домен работает
                res_redir = agent.fetch_url_page(
                    f"http://public.example.test:{pub_port}/redir-ok",
                    resolver=public_resolver,
                )
                self.assertEqual(res_redir["title"], "Public OK")
                self.assertEqual(seen_hosts[-1], f"public2.example.test:{pub_port}")

                # 5. HTTPS сохраняет исходный Host и SNI при подключении к закреплённому IP
                sni_hosts: list[str | None] = []

                class FakeSSLContext:
                    verify_mode = ssl.CERT_REQUIRED
                    check_hostname = True
                    post_handshake_auth = None

                    def set_alpn_protocols(self, _protocols):
                        return None

                    def wrap_socket(self, sock, server_hostname=None):
                        sni_hosts.append(server_hostname)
                        return sock

                with mock.patch.object(ssl, "_create_default_https_context", return_value=FakeSSLContext()):
                    res_https = agent.fetch_url_page(
                        "https://docs.example.test:8443/public",
                        resolver=public_resolver,
                    )
                self.assertEqual(res_https["title"], "Public OK")
                self.assertEqual(sni_hosts, ["docs.example.test"])
                self.assertEqual(seen_hosts[-1], "docs.example.test:8443")
                self.assertIn(("93.184.216.34", 8443), connected_targets)
        finally:
            pub_srv.shutdown()
            trap_srv.shutdown()
            pub_srv.server_close()
            trap_srv.server_close()
            pub_thread.join(timeout=2.0)
            trap_thread.join(timeout=2.0)

    def test_sandbox_paths_apply_changes_and_undo_last(self):
        with self.assertRaises(ValueError):
            agent.check_relative_path("../escape.txt")
        with self.assertRaises(ValueError):
            agent.check_relative_path("Source/CON.cpp")
        with self.assertRaises(ValueError):
            agent.check_relative_path("Content/Binary.uasset")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "_agent"
            proj = root / "Proj"
            base_dir.mkdir()
            (proj / "Docs").mkdir(parents=True)
            (proj / "Demo.uproject").write_text('{"FileVersion": 3}', encoding="utf-8")
            note = proj / "Docs" / "Guide.md"
            note.write_text("v1\n", encoding="utf-8")

            job = agent.apply_changes(
                proj,
                base_dir,
                None,
                [
                    {"path": "Docs/Guide.md", "content": "v2\n"},
                    {"path": "Docs/New.md", "content": "created\n"},
                ],
                False,
            )
            self.assertNotEqual(job, "без-изменений")
            self.assertEqual(note.read_text(encoding="utf-8"), "v2\n")
            self.assertTrue((proj / "Docs" / "New.md").is_file())

            restored_job = agent.undo_last(proj)
            self.assertEqual(restored_job, job)
            self.assertEqual(note.read_text(encoding="utf-8"), "v1\n")
            self.assertFalse((proj / "Docs" / "New.md").exists())

    def test_keepalive_pool_parallel_threads_and_embedded_meta(self):
        if agent.UE_BRIDGE_PY_B64.startswith("__") and agent.UE_BRIDGE_PY_B64.endswith("__"):
            repo_root = Path(__file__).resolve().parent.parent
            bridge_bytes = (repo_root / "src" / "python" / "ue_editor_bridge.py").read_bytes()
            orig_b64 = agent.UE_BRIDGE_PY_B64
            agent.UE_BRIDGE_PY_B64 = agent.base64.b64encode(bridge_bytes).decode("ascii")
            agent.get_embedded_bridge_meta.cache_clear()
            try:
                proto, rev = agent.get_embedded_bridge_meta()
            finally:
                agent.UE_BRIDGE_PY_B64 = orig_b64
                agent.get_embedded_bridge_meta.cache_clear()
        else:
            proto, rev = agent.get_embedded_bridge_meta()
        self.assertGreaterEqual(proto, 2)
        self.assertGreaterEqual(rev, 6)

        class EchoHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), EchoHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        pool = agent._HttpKeepAlivePool(max_idle_per_host=2, max_buckets=4)
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/ok"
            with agent.concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                futs = [ex.submit(pool.request, "GET", url, timeout=2.0) for _ in range(8)]
                statuses = [f.result()[0] for f in futs]
            self.assertEqual(statuses, [200] * 8)
        finally:
            pool.clear()
            srv.shutdown()
            srv.server_close()

    def test_ue_bridge_actor_to_dict_token_cache_and_tail_log(self):
        repo_root = Path(__file__).resolve().parent.parent
        bridge_path = repo_root / "src" / "python" / "ue_editor_bridge.py"

        class FakeActorComponent:
            pass

        class FakeVec:
            def __init__(self, x, y, z):
                self.x, self.y, self.z = x, y, z

        class FakeRot:
            def __init__(self, p, y, r):
                self.pitch, self.yaw, self.roll = p, y, r

        class FakeClass:
            def __init__(self, name):
                self._name = name

            def get_name(self):
                return self._name

        class FakeComp:
            def __init__(self, name):
                self._cls = FakeClass(name)

            def get_class(self):
                return self._cls

        class FakeActor:
            def __init__(self):
                self.lookup_classes = []

            def get_actor_location(self):
                return FakeVec(1.2345, 2.0, 3.0)

            def get_actor_rotation(self):
                return FakeRot(0.0, 90.0, 0.0)

            def get_actor_scale3d(self):
                return FakeVec(1.0, 1.0, 1.0)

            def get_name(self):
                return "Actor_0"

            def get_actor_label(self):
                return "TestActor"

            def get_class(self):
                return FakeClass("StaticMeshActor")

            def get_components_by_class(self, cls):
                self.lookup_classes.append(cls)
                if cls is not FakeActorComponent:
                    raise TypeError("Expected ActorComponent class, not object")
                return [FakeComp("StaticMeshComponent")]

        fake_unreal = type(sys)("unreal")
        fake_unreal.ActorComponent = FakeActorComponent
        fake_unreal.log = lambda *_a, **_kw: None
        fake_unreal.log_warning = lambda *_a, **_kw: None
        fake_unreal.log_error = lambda *_a, **_kw: None
        orig_unreal = sys.modules.get("unreal")
        sys.modules["unreal"] = fake_unreal
        try:
            spec = importlib.util.spec_from_file_location("ue_bridge_opt_test", bridge_path)
            assert spec and spec.loader
            bridge = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bridge)

            actor = FakeActor()
            info = bridge._actor_to_dict(actor)
            self.assertEqual(actor.lookup_classes, [FakeActorComponent])
            self.assertEqual(info["components"], ["StaticMeshComponent"])

            with tempfile.TemporaryDirectory() as tmpdir:
                proj = Path(tmpdir)
                meta = proj / "_AIAgent"
                logs_dir = proj / "Saved" / "Logs"
                meta.mkdir()
                logs_dir.mkdir(parents=True)
                env_file = proj / ".env"
                env_file.write_text("UE_BRIDGE_TOKEN=tok-1\n", encoding="utf-8")
                (meta / "bridge_config.json").write_text(
                    json.dumps({"agent_env": str(env_file), "ue_execute_python": False}),
                    encoding="utf-8",
                )
                self.assertEqual(bridge.load_bridge_token(proj), "tok-1")
                env_file.write_text("UE_BRIDGE_TOKEN=tok-2-updated\n", encoding="utf-8")
                self.assertEqual(bridge.load_bridge_token(proj), "tok-2-updated")

                log_file = logs_dir / "BridgeProj.log"
                filler = "[2026.12.18-12.00.00:000]LogTemp: Display: Normal tick line 0123456789abcdef\n"
                with log_file.open("w", encoding="utf-8") as fh:
                    for _ in range(58_000):
                        fh.write(filler)
                    fh.write("[2026.12.18-12.05.00:000]LogTemp: Error: Bridge tail error hit\n")
                out = bridge._tool_ue_get_output_log(proj, {"errors_only": True, "max_lines": 10})
                self.assertTrue(out.get("tail_scan_truncated"))
                self.assertEqual(out["returned"], 1)
                self.assertIn("Bridge tail error hit", out["lines"][0])
        finally:
            if orig_unreal is not None:
                sys.modules["unreal"] = orig_unreal
            else:
                sys.modules.pop("unreal", None)

    def test_probe_epic_mcp_status_prefers_ipv4_for_localhost(self):
        attempts: list[tuple[str, int, float]] = []
        orig_create = agent.socket.create_connection

        class DummySock:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def fake_create(addr, timeout=None, **_kw):
            attempts.append((addr[0], addr[1], float(timeout or 0.0)))
            if addr[0] == "127.0.0.1":
                return DummySock()
            raise OSError("not expected first")

        agent.socket.create_connection = fake_create
        try:
            res = agent.probe_epic_mcp_status("http://localhost:8000/mcp", enabled=True, timeout=0.7)
            self.assertEqual(res["status"], "available")
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0][0], "127.0.0.1")
            self.assertLessEqual(attempts[0][2], 0.35)
        finally:
            agent.socket.create_connection = orig_create

    def test_keepalive_pool_idle_ttl_timeout_and_gemini_sse(self):
        # 1. Idle TTL drops stale connections instead of reusing expired sockets
        pool = agent._HttpKeepAlivePool(max_idle_per_host=2, max_buckets=4, max_idle_age=1.0)
        opened = []

        class FakeConn:
            def __init__(self, idx):
                self.idx = idx
                self.sock = object()
                self.timeout = 10.0
                self.closed = False

            def close(self):
                self.closed = True
                self.sock = None

        pool._open_conn = lambda *_a, **_kw: FakeConn(len(opened)) or opened.append(len(opened))  # type: ignore[assignment]
        created: list[FakeConn] = []

        def make_conn(*_a, **_kw):
            c = FakeConn(len(created))
            created.append(c)
            return c

        pool._open_conn = make_conn  # type: ignore[method-assign]
        bucket = pool._get_bucket(("https", "example.com", 443))
        c0, r0 = pool._acquire_conn(bucket, "https", "example.com", 443, 15.0)
        self.assertFalse(r0)
        with bucket["lock"]:
            bucket["conns"].append((c0, agent.time.monotonic() - 10.0))
        c1, r1 = pool._acquire_conn(bucket, "https", "example.com", 443, 15.0)
        self.assertFalse(r1)
        self.assertIsNot(c1, c0)
        self.assertTrue(c0.closed)

        # 2. TimeoutError on reused connection is NOT retried blindly
        calls = {"count": 0}

        class TimeoutConn:
            sock = object()
            timeout = 10.0

            def request(self, *_a, **_kw):
                calls["count"] += 1
                raise TimeoutError("timed out")

            def close(self):
                pass

        t_pool = agent._HttpKeepAlivePool(max_idle_per_host=2, max_buckets=4, max_idle_age=45.0)
        t_bucket = t_pool._get_bucket(("http", "127.0.0.1", 8123))
        with t_bucket["lock"]:
            t_bucket["conns"].append((TimeoutConn(), agent.time.monotonic()))
        with self.assertRaises(TimeoutError):
            t_pool.request("POST", "http://127.0.0.1:8123/test", body=b"{}", timeout=2.0)
        self.assertEqual(calls["count"], 1)

        # 2b. ConnectionResetError on reused connection retries once with a fresh connection
        reset_calls = {"reused": 0, "fresh": 0}

        class ResetOnceConn:
            sock = object()
            timeout = 10.0

            def request(self, *_a, **_kw):
                reset_calls["reused"] += 1
                raise ConnectionResetError(104, "Connection reset by peer")

            def close(self):
                pass

        class OkResp:
            status = 200
            will_close = False

            def getheaders(self):
                return [("Content-Type", "application/json")]

            def read(self):
                return b'{"ok":true}'

        class FreshOkConn:
            sock = object()
            timeout = 10.0

            def request(self, *_a, **_kw):
                reset_calls["fresh"] += 1

            def getresponse(self):
                return OkResp()

            def close(self):
                pass

        r_pool = agent._HttpKeepAlivePool(max_idle_per_host=2, max_buckets=4, max_idle_age=45.0)
        r_pool._open_conn = lambda *_a, **_kw: FreshOkConn()  # type: ignore[assignment]
        r_bucket = r_pool._get_bucket(("http", "127.0.0.1", 8124))
        with r_bucket["lock"]:
            r_bucket["conns"].append((ResetOnceConn(), agent.time.monotonic()))
        st_retry, _hdrs_retry, raw_retry = r_pool.request(
            "POST", "http://127.0.0.1:8124/test", body=b"{}", timeout=2.0
        )
        self.assertEqual(st_retry, 200)
        self.assertEqual(raw_retry, b'{"ok":true}')
        self.assertEqual(reset_calls, {"reused": 1, "fresh": 1})
        r_pool.clear()

        # 3. SSE streaming aggregates non-thought text and invokes progress callback
        sse_events = [
            {"candidates": [{"content": {"parts": [{"text": "thinking step", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"text": '{"reply":"Привет,'}]}}]},
            {"candidates": [{"content": {"parts": [{"text": ' мир!"}'}]}}]},
        ]

        class SseHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    _ = self.rfile.read(length)
                payload = "".join(f"data: {json.dumps(ev)}\n\n" for ev in sse_events).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), SseHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        s_pool = agent._HttpKeepAlivePool(max_idle_per_host=2, max_buckets=4)
        progress_stages: list[tuple[str, int, int]] = []
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/stream"
            st, _hdrs, raw = s_pool.request(
                "POST",
                url,
                body=b"{}",
                stream_gemini_sse=True,
                on_stream_progress=lambda stg, tc, oc: progress_stages.append((stg, tc, oc)),
            )
            self.assertEqual(st, 200)
            parsed = json.loads(raw.decode("utf-8"))
            self.assertEqual(parsed["candidates"][0]["content"]["parts"][0]["text"], '{"reply":"Привет, мир!"}')
            self.assertTrue(any(s[0] == "thinking" and s[1] > 0 for s in progress_stages))
            self.assertTrue(any(s[0] == "done" and s[2] > 0 for s in progress_stages))
        finally:
            s_pool.clear()
            srv.shutdown()
            srv.server_close()

    def test_unsubstituted_embedded_placeholder_raises_clear_error(self):
        with self.assertRaises(RuntimeError) as ctx_direct:
            agent._decode_embedded_b64("__UE_BRIDGE_PY_B64__", "UE_BRIDGE_PY_B64")
        self.assertIn("соберите архив", str(ctx_direct.exception))

        orig_bridge = agent.UE_BRIDGE_PY_B64
        orig_init = agent.INIT_UNREAL_PY_B64
        agent.UE_BRIDGE_PY_B64 = "__UE_BRIDGE_PY_B64__"
        agent.INIT_UNREAL_PY_B64 = "__INIT_UNREAL_PY_B64__"
        agent.get_embedded_bridge_meta.cache_clear()
        try:
            with self.assertRaises(RuntimeError) as ctx_meta:
                agent.get_embedded_bridge_meta()
            self.assertIn("соберите архив", str(ctx_meta.exception))

            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                proj = base / "Proj"
                proj.mkdir()
                with self.assertRaises(RuntimeError) as ctx_install:
                    agent.install_ue_bridge(proj, base)
                self.assertIn("соберите архив", str(ctx_install.exception))

                with self.assertRaises(RuntimeError) as ctx_gui:
                    agent.launch_gui(base)
                self.assertIn("соберите архив", str(ctx_gui.exception))
        finally:
            agent.UE_BRIDGE_PY_B64 = orig_bridge
            agent.INIT_UNREAL_PY_B64 = orig_init
            agent.get_embedded_bridge_meta.cache_clear()

    def test_app_version_placeholder_resolves_to_dev_from_source(self):
        self.assertEqual(agent._resolve_app_version("__APP_VERSION__"), "dev")
        self.assertEqual(agent._resolve_app_version(""), "dev")
        self.assertEqual(agent._resolve_app_version("1.3.1"), "1.3.1")
        if not os.environ.get("UE_AI_AGENT_PY_PATH", "").strip():
            self.assertEqual(agent.APP_VERSION, "dev")


class OfficeDocumentSecurityTests(unittest.TestCase):
    @staticmethod
    def _build_zip_bytes(entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in entries.items():
                zf.writestr(name, data)
        return buf.getvalue()

    def test_docx_zip_bomb_rejected_fast_without_memory_growth(self):
        # 250 MiB repetitive payload compresses to < 300 KiB without holding 250 MiB in RAM.
        buf = io.BytesIO()
        chunk = b"A" * (1024 * 1024)
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            with zf.open("word/document.xml", "w") as member:
                for _ in range(250):
                    member.write(chunk)
        bomb_bytes = buf.getvalue()
        self.assertLess(len(bomb_bytes), 2 * 1024 * 1024)

        tracemalloc.start()
        t0 = time.monotonic()
        try:
            with self.assertRaises(ValueError) as ctx:
                agent.extract_docx_text(bomb_bytes)
            elapsed = time.monotonic() - t0
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertIn("превышает допустимый размер", str(ctx.exception))
        self.assertLess(elapsed, 1.0)
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_read_zip_member_limited_blocks_spoofed_file_size(self):
        # Simulate a ZIP whose header lies (file_size=100), while the stream yields > MAX_OFFICE_XML_BYTES.
        class _FakeMember(io.RawIOBase):
            def __init__(self, total_bytes: int):
                self._remaining = total_bytes
                self.bytes_read = 0

            def readable(self):
                return True

            def read(self, size: int = -1) -> bytes:
                if self._remaining <= 0 or size == 0:
                    return b""
                n = self._remaining if size < 0 else min(size, self._remaining)
                self._remaining -= n
                self.bytes_read += n
                return b"B" * n

        member_stream = _FakeMember(250 * 1024 * 1024)

        class _FakeZip:
            def getinfo(self, name: str):
                return type("Info", (), {"filename": name, "file_size": 100})()

            def open(self, _info, _mode="r"):
                return member_stream

        with self.assertRaises(ValueError) as ctx:
            agent.read_zip_member_limited(
                _FakeZip(),  # type: ignore[arg-type]
                "word/document.xml",
                max_bytes=agent.MAX_OFFICE_XML_BYTES,
            )
        self.assertIn("превышает допустимый размер", str(ctx.exception))
        # Stopped reading immediately once max_bytes + 1 was reached (not 250 MiB).
        self.assertLessEqual(member_stream.bytes_read, agent.MAX_OFFICE_XML_BYTES + 65536)

    def test_xlsx_total_unpacked_xml_limit_enforced_across_sheets(self):
        # 3 sheets * ~18 MiB each: individually < 20 MiB, total ~54 MiB > 50 MiB total limit.
        buf = io.BytesIO()
        row_chunk = (b'<row r="1"><c r="A1" t="inlineStr"><is><t>' + b"X" * 1000 + b"</t></is></c></row>") * 1000
        # len(row_chunk) ~ 1.05 MB; 17 repeats ~ 17.85 MB (< 20 MiB per sheet, ~53.5 MiB total > 50 MiB).
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/workbook.xml",
                b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
            )
            for idx in range(1, 4):
                with zf.open(f"xl/worksheets/sheet{idx}.xml", "w") as member:
                    member.write(b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')
                    for _ in range(17):
                        member.write(row_chunk)
                    member.write(b"</sheetData></worksheet>")
        with self.assertRaises(ValueError) as ctx:
            agent.extract_xlsx_text(buf.getvalue())
        self.assertIn("превышает", str(ctx.exception))

    def test_docx_and_xlsx_reject_doctype_and_entity(self):
        doctype_doc = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<!DOCTYPE root [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            b"<w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
        )
        docx_bytes = self._build_zip_bytes({"word/document.xml": doctype_doc})
        with self.assertRaises(ValueError) as ctx_docx:
            agent.extract_docx_text(docx_bytes)
        self.assertIn("Небезопасный XML в документе", str(ctx_docx.exception))

        entity_only_doc = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b"<!entity secret 'value'>"
            b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            b"<w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>"
        )
        with self.assertRaises(ValueError) as ctx_ent:
            agent.extract_docx_text(self._build_zip_bytes({"word/document.xml": entity_only_doc}))
        self.assertIn("Небезопасный XML в документе", str(ctx_ent.exception))

        xlsx_doctype_bytes = self._build_zip_bytes(
            {
                "xl/workbook.xml": b'<!DOCTYPE workbook><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
                "xl/worksheets/sheet1.xml": b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>',
            }
        )
        with self.assertRaises(ValueError) as ctx_xlsx:
            agent.extract_xlsx_text(xlsx_doctype_bytes)
        self.assertIn("Небезопасный XML в документе", str(ctx_xlsx.exception))

    def test_valid_docx_and_xlsx_extract_normally(self):
        docx_bytes = self._build_zip_bytes(
            {
                "word/document.xml": (
                    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b"<w:body><w:p><w:r><w:t>UE 5.8 Check</w:t></w:r></w:p></w:body></w:document>"
                )
            }
        )
        self.assertEqual(agent.extract_docx_text(docx_bytes), "UE 5.8 Check")

        xlsx_bytes = self._build_zip_bytes(
            {
                "xl/sharedStrings.xml": b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>Actor</t></si></sst>',
                "xl/_rels/workbook.xml.rels": b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
                "xl/workbook.xml": b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Main" r:id="rId1"/></sheets></workbook>',
                "xl/worksheets/sheet1.xml": b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>42</v></c></row></sheetData></worksheet>',
            }
        )
        self.assertEqual(agent.extract_xlsx_text(xlsx_bytes), "### Лист: Main\nActor | 42")


class GeminiApiKeyHeaderAndMaskingTests(unittest.TestCase):
    def test_mask_api_key_redacts_aiza_query_and_header(self):
        secret = "AIzaSyFakeTestSecretKey1234567890"
        self.assertEqual(agent.mask_api_key(f"Failed for {secret}"), "Failed for AIza***")
        self.assertEqual(
            agent.mask_api_key(f"POST https://generativelanguage.googleapis.com/v1beta/models/m:generateContent?key={secret}&alt=sse"),
            "POST https://generativelanguage.googleapis.com/v1beta/models/m:generateContent?key=***&alt=sse",
        )
        self.assertEqual(
            agent.mask_api_key(f"Header x-goog-api-key: {secret}"),
            "Header x-goog-api-key: ***",
        )
        self.assertEqual(
            agent.mask_api_key("Custom key custom-secret-token-999 failed", api_key="custom-secret-token-999"),
            "Custom key *** failed",
        )

    def test_all_gemini_endpoints_send_header_not_url_key_and_mask_errors(self):
        secret = "AIzaSyMockSecretKeyForHeaderTest98765"
        seen: list[tuple[str, dict[str, str]]] = []
        mode = {"behavior": "ok"}

        class GeminiHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    _ = self.rfile.read(length)
                hdrs = {str(k).lower(): str(v) for k, v in self.headers.items()}
                seen.append((self.path, hdrs))

                if mode["behavior"] == "error_echo":
                    err_payload = json.dumps(
                        {
                            "error": {
                                "code": 400,
                                "message": f"API key not valid: {secret} at ?key={secret}",
                            }
                        }
                    ).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_payload)))
                    self.end_headers()
                    self.wfile.write(err_payload)
                    return

                if ":streamGenerateContent" in self.path:
                    reply_obj = {"reply": "Ок", "planSteps": [], "buildRecommended": False, "changes": []}
                    ev = {"candidates": [{"content": {"parts": [{"text": json.dumps(reply_obj)}]}}]}
                    sse = f"data: {json.dumps(ev)}\n\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return

                if mode["behavior"] == "summary":
                    body_obj = {"candidates": [{"content": {"parts": [{"text": json.dumps({"summaryMarkdown": "# Summary"})}]}}]}
                else:
                    body_obj = {"candidates": [{"content": {"parts": [{"text": "MCP ok"}]}}]}
                raw = json.dumps(body_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), GeminiHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}/v1beta"
        old_proxies = {k: os.environ.pop(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy") if k in os.environ}
        try:
            # 1. request_gemini_chat (keepalive SSE stream with alt=sse)
            res_chat = agent.request_gemini_chat(
                secret,
                "gemini-4-hydrogen",
                "TestProj",
                "plan",
                [],
                "Привет",
                False,
                [],
                endpoint_base=base,
            )
            self.assertEqual(res_chat["reply"], "Ок")
            self.assertIn(":streamGenerateContent?alt=sse", seen[-1][0])
            self.assertNotIn("key=", seen[-1][0])
            self.assertEqual(seen[-1][1].get("x-goog-api-key"), secret)

            # 2. request_gemini_mcp_loop
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base_dir = root / "_agent"
                proj_dir = root / "Proj"
                base_dir.mkdir()
                proj_dir.mkdir()
                (proj_dir / "Test.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")
                res_mcp = agent.request_gemini_mcp_loop(
                    secret,
                    "gemini-4-hydrogen",
                    "TestProj",
                    proj_dir,
                    base_dir,
                    [],
                    "Тест",
                    False,
                    endpoint_base=base,
                    epic_mcp_enabled=False,
                    bridge_channel_enabled=False,
                )
                self.assertEqual(res_mcp["reply"], "MCP ok")
                self.assertIn(":generateContent", seen[-1][0])
                self.assertNotIn("key=", seen[-1][0])
                self.assertEqual(seen[-1][1].get("x-goog-api-key"), secret)

                # 3. request_chat_summary
                mode["behavior"] = "summary"
                summary_md = agent.request_chat_summary(
                    secret,
                    "gemini-4-hydrogen",
                    "TestProj",
                    [{"role": "user", "mode": "plan", "text": "Hi"}],
                    "",
                    endpoint_base=base,
                )
                self.assertEqual(summary_md.strip(), "# Summary")
                self.assertIn(":generateContent", seen[-1][0])
                self.assertNotIn("key=", seen[-1][0])
                self.assertEqual(seen[-1][1].get("x-goog-api-key"), secret)

                # 4. Error responses mask API key in all 3 callers
                mode["behavior"] = "error_echo"
                for fn in (
                    lambda: agent.request_gemini_chat(secret, "gemini-4-hydrogen", "TestProj", "plan", [], "Hi", False, [], endpoint_base=base),
                    lambda: agent.request_gemini_mcp_loop(
                        secret, "gemini-4-hydrogen", "TestProj", proj_dir, base_dir, [], "Hi", False,
                        endpoint_base=base, epic_mcp_enabled=False, bridge_channel_enabled=False,
                    ),
                    lambda: agent.request_chat_summary(secret, "gemini-4-hydrogen", "TestProj", [{"role": "user", "text": "Hi"}], "", endpoint_base=base),
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        fn()
                    msg = str(ctx.exception)
                    self.assertNotIn(secret, msg)
                    self.assertIn("AIza***", msg)
        finally:
            os.environ.update(old_proxies)
            agent._HTTP_KEEPALIVE_POOL.invalidate(base)
            srv.shutdown()
            srv.server_close()

        # 5. _HttpKeepAlivePool URL validation masks key if ever present in URL
        with self.assertRaises(ValueError) as url_ctx:
            agent._HTTP_KEEPALIVE_POOL.request("GET", f"ftp://example.com/test?key={secret}")
        self.assertNotIn(secret, str(url_ctx.exception))
        self.assertIn("?key=***", str(url_ctx.exception))


class LoggingInfrastructureTests(unittest.TestCase):
    """Тесты шага T8-A: инфраструктура логирования, маскирование, ContextVar и замеры времени."""

    def tearDown(self):
        for h in list(agent.logger.handlers):
            agent.logger.removeHandler(h)
            try:
                h.close()
            except OSError:
                pass
        agent._ACTIVE_LOG_PATH = None
        agent._ACTIVE_MASKING_FILTER = None
        agent.logger.setLevel(logging.NOTSET)

    def test_log_path_rotation_and_env_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / "agent_base"
            proj_dir = root / "MyUEProject"
            base_dir.mkdir()
            proj_dir.mkdir()

            # 1. Без активного проекта — agent.log рядом с settings.json
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UE_AI_AGENT_LOG_LEVEL", None)
                no_proj_log = agent.setup_logging(base_dir)
                self.assertEqual(no_proj_log, base_dir / "agent.log")
                self.assertTrue(no_proj_log.is_file())
                self.assertEqual(agent.logger.level, logging.INFO)

                # 2. С активным проектом — <proj>/_AIAgent/Логи/agent.log
                settings = {
                    "active_project": "MyUEProject",
                    "projects": {"MyUEProject": str(proj_dir)},
                }
                (base_dir / "settings.json").write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
                proj_log = agent.setup_logging(base_dir)
                self.assertEqual(proj_log, proj_dir / "_AIAgent" / "Логи" / "agent.log")
                self.assertTrue(proj_log.is_file())

                file_handlers = [h for h in agent.logger.handlers if isinstance(h, agent._SafeRotatingFileHandler)]
                self.assertEqual(len(file_handlers), 1)
                handler = file_handlers[0]
                self.assertEqual(handler.maxBytes, 1024 * 1024)
                self.assertEqual(handler.backupCount, 3)
                self.assertEqual(handler.encoding, "utf-8")

                # На уровне INFO debug-записи не пишутся
                agent.logger.debug("hidden_debug_line")
                agent.logger.info("visible_info_line")
                handler.flush()
                content = proj_log.read_text(encoding="utf-8")
                self.assertNotIn("hidden_debug_line", content)
                self.assertIn("visible_info_line", content)
                self.assertIn("INFO [-] ue_ai_agent: visible_info_line", content)

            # 3. UE_AI_AGENT_LOG_LEVEL=DEBUG включает DEBUG
            with mock.patch.dict(os.environ, {"UE_AI_AGENT_LOG_LEVEL": "DEBUG"}):
                debug_log = agent.setup_logging(base_dir)
                agent.logger.debug("visible_debug_line")
                for h in agent.logger.handlers:
                    h.flush()
                content_dbg = debug_log.read_text(encoding="utf-8")
                self.assertIn("visible_debug_line", content_dbg)

    def test_unwritable_dir_fallback_and_safe_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Блокируем основной путь, подставив обычный файл вместо каталога логов
            blocked_dir = root / "blocked_as_file"
            blocked_dir.write_text("not a directory", encoding="utf-8")
            temp_fallback_dir = root / "temp_fallback"
            temp_fallback_dir.mkdir()

            with mock.patch("tempfile.gettempdir", return_value=str(temp_fallback_dir)):
                chosen = agent.setup_logging(log_dir=blocked_dir)
                self.assertEqual(chosen, temp_fallback_dir / "ue_ai_agent" / "agent.log")
                self.assertTrue(chosen.is_file())
                agent.logger.info("fallback_ok")
                for h in agent.logger.handlers:
                    h.flush()
                self.assertIn("fallback_ok", chosen.read_text(encoding="utf-8"))

            # Когда даже %TEMP% недоступен — подключается NullHandler без исключения
            blocked_temp = root / "blocked_temp_file"
            blocked_temp.write_text("not a dir", encoding="utf-8")
            with mock.patch("tempfile.gettempdir", return_value=str(blocked_temp)):
                chosen_none = agent.setup_logging(log_dir=blocked_dir)
                self.assertIsNone(chosen_none)
                self.assertTrue(any(isinstance(h, logging.NullHandler) for h in agent.logger.handlers))
                agent.logger.error("must_not_raise_with_null_handler")

            # Ошибка PermissionError при ротации (Windows lock) не роняет процесс и продолжает запись
            rollover_log = root / "rollover.log"
            handler = agent._SafeRotatingFileHandler(
                str(rollover_log),
                maxBytes=40,
                backupCount=3,
                encoding="utf-8",
            )
            try:
                with mock.patch.object(
                    logging.handlers.RotatingFileHandler,
                    "doRollover",
                    side_effect=PermissionError("locked by another process"),
                ):
                    handler.emit(
                        logging.LogRecord(
                            "ue_ai_agent",
                            logging.INFO,
                            __file__,
                            1,
                            "first line exceeding forty bytes for rollover trigger",
                            (),
                            None,
                        )
                    )
                    handler.emit(
                        logging.LogRecord(
                            "ue_ai_agent",
                            logging.INFO,
                            __file__,
                            2,
                            "second line written after locked rollover",
                            (),
                            None,
                        )
                    )
                    handler.flush()
                text = rollover_log.read_text(encoding="utf-8")
                self.assertIn("second line written after locked rollover", text)
            finally:
                handler.close()

    def test_masking_message_args_path_and_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "Users" / "SecretUser"
            fake_home.mkdir(parents=True)
            log_dir = root / "logs"
            api_secret = "AIzaSySecretKey1234567890"
            bridge_secret = "bridge-super-secret-token-42"

            log_path = agent.setup_logging(
                log_dir=log_dir,
                bridge_token=bridge_secret,
                home_dir=fake_home,
            )
            self.assertIsNotNone(log_path)

            home_file = fake_home / "Documents" / "UnrealProject" / "Config.ini"
            # 1. В сообщении
            agent.logger.warning(
                f"Direct msg key={api_secret} Bearer {bridge_secret} path={home_file}"
            )
            # 2. В аргументах (str, Path, dict)
            agent.logger.warning(
                "Args secret=%s path=%s meta=%s",
                api_secret,
                home_file,
                {"token": bridge_secret, "home": str(fake_home)},
            )
            # 3. В трейсбеке
            try:
                raise RuntimeError(
                    f"Boom at {home_file} with key={api_secret} and {bridge_secret}"
                )
            except RuntimeError:
                agent.logger.exception("Failure happened")

            for h in agent.logger.handlers:
                h.flush()
            text = log_path.read_text(encoding="utf-8")

            self.assertNotIn(api_secret, text)
            self.assertNotIn(bridge_secret, text)
            self.assertNotIn(str(fake_home), text)
            self.assertNotIn("SecretUser", text)
            self.assertIn("AIza***", text)
            self.assertIn("***", text)
            self.assertIn("~/Documents/UnrealProject/Config.ini", text)
            self.assertIn("RuntimeError", text)

    def test_format_templates_do_not_drop_records_or_trigger_handle_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "spy_agent.log"
            api_secret = "AIzaSyTemplateSecret123456"
            opaque_secret = "opaque-secret-token-xyz-99"
            handle_errors: list[logging.LogRecord] = []

            class _SpyRotatingHandler(agent._SafeRotatingFileHandler):
                def handleError(self, record):  # noqa: N802
                    handle_errors.append(record)

            flt = agent.MaskingFilter(home_dir=root / "home")
            fmt = agent._MaskingFormatter(agent.LOG_FORMAT, mask_fn=flt.mask_text)
            handler = _SpyRotatingHandler(
                str(log_file),
                maxBytes=agent.LOG_MAX_BYTES,
                backupCount=agent.LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setLevel(logging.INFO)
            handler.addFilter(flt)
            handler.setFormatter(fmt)

            for old_h in list(agent.logger.handlers):
                agent.logger.removeHandler(old_h)
                with agent.contextlib.suppress(OSError, ValueError):
                    old_h.close()
            agent.logger.setLevel(logging.INFO)
            agent.logger.propagate = False
            agent.logger.addHandler(handler)

            try:
                agent.logger.warning("URL https://example.com/models?key=%s&alt=sse", opaque_secret)
                agent.logger.warning("Param key=%s", api_secret)
                agent.logger.warning("x-goog-api-key: %s", opaque_secret)
                agent.logger.warning("Bearer %s", opaque_secret)
                agent.logger.info("Normal formatted step=%d tool=%s ratio=50%%", 3, "ue_ping")
                handler.flush()
            finally:
                agent.logger.removeHandler(handler)
                handler.close()

            self.assertEqual(handle_errors, [])
            content = log_file.read_text(encoding="utf-8")
            self.assertIn("URL https://example.com/models?key=***&alt=sse", content)
            self.assertIn("Param key=AIza***", content)
            self.assertIn("x-goog-api-key: ***", content)
            self.assertIn("Bearer ***", content)
            self.assertIn("Normal formatted step=3 tool=ue_ping ratio=50%", content)
            self.assertNotIn(opaque_secret, content)
            self.assertNotIn(api_secret, content)

    def test_home_dir_computed_once_and_bridge_token_default_none(self):
        import inspect

        sig_filter = inspect.signature(agent.MaskingFilter.__init__)
        self.assertIsNone(sig_filter.parameters["bridge_token"].default)
        sig_setup = inspect.signature(agent.setup_logging)
        self.assertIsNone(sig_setup.parameters["bridge_token"].default)

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "Users" / "CachedHome"
            fake_home.mkdir(parents=True)
            with mock.patch("pathlib.Path.home", return_value=fake_home) as home_mock:
                flt = agent.MaskingFilter()
                self.assertEqual(home_mock.call_count, 1)
                for idx in range(5):
                    rec = logging.LogRecord(
                        "ue_ai_agent",
                        logging.INFO,
                        __file__,
                        1,
                        "iter=%d path=%s",
                        (idx, fake_home / "Proj" / "file.txt"),
                        None,
                    )
                    self.assertTrue(flt.filter(rec))
                    self.assertEqual(rec.args, ())
                    self.assertIn("~/Proj/file.txt", rec.msg)
                    self.assertNotIn("CachedHome", rec.msg)
                self.assertEqual(home_mock.call_count, 1)

    def test_malformed_log_calls_never_raise_and_mask_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "malformed_agent.log"
            api_secret = "AIzaSyMalformedSecret987654"
            bridge_secret = "bridge-malformed-token-77"
            handle_errors: list[logging.LogRecord] = []

            class _SpyRotatingHandler(agent._SafeRotatingFileHandler):
                def handleError(self, record):  # noqa: N802
                    handle_errors.append(record)

            class _BadStr:
                def __str__(self):
                    raise RuntimeError(f"boom __str__ {api_secret}")

                def __repr__(self):
                    return f"_BadStr(token={bridge_secret}, key={api_secret})"

            flt = agent.MaskingFilter(bridge_token=bridge_secret, home_dir=root / "home")
            fmt = agent._MaskingFormatter(agent.LOG_FORMAT, mask_fn=flt.mask_text)
            handler = _SpyRotatingHandler(
                str(log_file),
                maxBytes=agent.LOG_MAX_BYTES,
                backupCount=agent.LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setLevel(logging.INFO)
            handler.addFilter(flt)
            handler.setFormatter(fmt)

            for old_h in list(agent.logger.handlers):
                agent.logger.removeHandler(old_h)
                with agent.contextlib.suppress(OSError, ValueError):
                    old_h.close()
            agent.logger.setLevel(logging.INFO)
            agent.logger.propagate = False
            agent.logger.addHandler(handler)

            try:
                # 1. Не хватает аргументов (TypeError)
                agent.logger.info(f"need two %s and %s key={api_secret}", bridge_secret)
                # 2. Неверный тип для %d (TypeError)
                agent.logger.info("count=%d secret=%s", "x", api_secret)
                # 3. Лишний аргумент без плейсхолдеров (TypeError)
                agent.logger.info(f"no placeholders Bearer {bridge_secret}", api_secret)
                # 4. Отсутствующий ключ словаря (KeyError)
                agent.logger.info("%(a)s", {"b": 1, "secret": api_secret, "token": bridge_secret})
                # 5. Падающий __str__ у аргумента и у самого msg
                agent.logger.info("bad obj=%s", _BadStr())
                agent.logger.info(_BadStr())
                handler.flush()
            finally:
                agent.logger.removeHandler(handler)
                handler.close()

            self.assertEqual(handle_errors, [])
            lines = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 6)
            for line in lines:
                self.assertIn("[ошибка форматирования лога]", line)
                self.assertNotIn(api_secret, line)
                self.assertNotIn(bridge_secret, line)

            # Прямая устойчивость _MaskingFormatter.format / formatException (без фильтра)
            bad_rec = logging.LogRecord(
                "ue_ai_agent",
                logging.ERROR,
                __file__,
                1,
                "need two %s and %s",
                (api_secret,),
                None,
            )
            formatted_line = fmt.format(bad_rec)
            self.assertIn("[ошибка форматирования лога]", formatted_line)
            self.assertNotIn(api_secret, formatted_line)

            class _BadExc(Exception):
                def __str__(self):
                    raise RuntimeError(f"exc __str__ failed {api_secret}")

            try:
                raise _BadExc("secret inside exc")
            except _BadExc:
                import sys

                tb_text = fmt.formatException(sys.exc_info())
                self.assertNotIn(api_secret, tb_text)

    def test_request_id_contextvar_and_copy_context_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            log_path = agent.setup_logging(log_dir=log_dir)
            self.assertEqual(agent.get_request_id(), "-")

            agent.logger.info("outside_request")
            errors: list[BaseException] = []

            with agent.request_context("req42abc") as active_id:
                self.assertEqual(active_id, "req42abc")
                self.assertEqual(agent.get_request_id(), "req42abc")
                ctx = contextvars.copy_context()

                def worker():
                    try:
                        agent.logger.info("inside_worker_thread")
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                t = threading.Thread(target=ctx.run, args=(worker,))
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(errors, [])
            self.assertEqual(agent.get_request_id(), "-")
            for h in agent.logger.handlers:
                h.flush()

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any("INFO [-] ue_ai_agent: outside_request" in line for line in lines))
            self.assertTrue(any("INFO [req42abc] ue_ai_agent: inside_worker_thread" in line for line in lines))

    def test_timing_logs_privacy_x_request_id_and_log_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "logs"
            base_dir = root / "base"
            proj_dir = root / "Proj"
            base_dir.mkdir()
            proj_dir.mkdir()
            (proj_dir / "Proj.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

            log_path = agent.setup_logging(log_dir=log_dir)
            secret = "AIzaSyGeminiTimingTest987654"
            bridge_token = "bridge-tok-for-request-id-test"
            seen_bridge_headers: list[dict] = []

            class TimingMockHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, _fmt, *_args):
                    return

                def do_GET(self):
                    if self.path == "/health":
                        body = json.dumps(
                            {"ok": True, "protocol": 2, "revision": 5, "tools_count": 1}
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    if length:
                        self.rfile.read(length)
                    if self.path == "/call-tool":
                        seen_bridge_headers.append(
                            {k.lower(): v for k, v in self.headers.items()}
                        )
                        body = json.dumps({"ok": True, "duration_ms": 12, "data": {"pong": True}}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if ":streamGenerateContent" in self.path:
                        reply_obj = {
                            "reply": "SECRET_MODEL_REPLY_TEXT",
                            "planSteps": [],
                            "buildRecommended": False,
                            "changes": [],
                        }
                        ev = {
                            "candidates": [{"content": {"parts": [{"text": json.dumps(reply_obj)}]}}],
                            "usageMetadata": {
                                "promptTokenCount": 123,
                                "candidatesTokenCount": 45,
                                "thoughtsTokenCount": 67,
                            },
                        }
                        sse = f"data: {json.dumps(ev)}\n\n".encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(sse)))
                        self.end_headers()
                        self.wfile.write(sse)
                        return

                    self.send_response(404)
                    self.end_headers()

            srv = _ThreadedHttpServer(("127.0.0.1", 0), TimingMockHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            port = srv.server_address[1]
            base_url = f"http://127.0.0.1:{port}/v1beta"
            bridge_url = f"http://127.0.0.1:{port}/call-tool"
            old_proxies = {k: os.environ.pop(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy") if k in os.environ}

            # Подготавливаем конфиг моста
            (base_dir / ".env").write_text(f"UE_BRIDGE_TOKEN={bridge_token}\n", encoding="utf-8")
            meta_dir = proj_dir / "_AIAgent"
            meta_dir.mkdir(parents=True)
            (meta_dir / "bridge_state.json").write_text(
                json.dumps({"port": port, "project_root": str(proj_dir.resolve())}),
                encoding="utf-8",
            )
            agent.invalidate_bridge_cache(proj_dir)

            try:
                # 1. Вызов Gemini с request_context: проверка usageMetadata и приватности
                with agent.request_context("gemreq1"):
                    res = agent.request_gemini_chat(
                        secret,
                        "gemini-4-hydrogen",
                        "TestProj",
                        "plan",
                        [],
                        "TOP_SECRET_USER_PROMPT",
                        False,
                        [],
                        endpoint_base=base_url,
                    )
                    self.assertEqual(res["reply"], "SECRET_MODEL_REPLY_TEXT")

                    # 2. Вызов моста внутри request_context передаёт X-Request-Id
                    tool_res = agent.call_bridge_tool(proj_dir, base_dir, "ue_ping", {"a": 1})
                    self.assertTrue(tool_res["ok"])
                    self.assertEqual(seen_bridge_headers[-1].get("x-request-id"), "gemreq1")

                # 3. Вызов моста без request_context работает и не передаёт X-Request-Id
                tool_res_no_id = agent.call_bridge_tool(proj_dir, base_dir, "ue_ping", {"a": 2})
                self.assertTrue(tool_res_no_id["ok"])
                self.assertNotIn("x-request-id", seen_bridge_headers[-1])

                # 4. Предзагрузка Epic MCP логирует время
                mcp_state = _MockEpicMcpState(meta_mode=True, sse_mode=False)
                mcp_srv, mcp_url = _start_mock_epic_mcp_server(mcp_state)
                try:
                    client = agent.EpicMcpClient(mcp_url, timeout=5.0)
                    ctx_text = client.get_preloaded_context()
                    self.assertIn("BlueprintTools", ctx_text)
                finally:
                    agent._HTTP_KEEPALIVE_POOL.invalidate(mcp_url)
                    mcp_srv.shutdown()
                    mcp_srv.server_close()

                # 4b. Проверка статуса моста (не quiet_poll) логирует bridge_probe
                probe_res = agent.probe_ue_bridge_status(proj_dir, base_dir, quiet_poll=False)
                self.assertEqual(probe_res["status"], "bridge_ready")

                # 5. log_once пишет только на первом и N-м повторе
                once_key = f"once_key_{uuid.uuid4().hex}"
                try:
                    self.assertTrue(agent.log_once(once_key, "poll warning %s", "alpha", repeat_every=5))
                    self.assertFalse(agent.log_once(once_key, "poll warning %s", "alpha", repeat_every=5))
                    self.assertFalse(agent.log_once(once_key, "poll warning %s", "alpha", repeat_every=5))
                finally:
                    with agent._LOG_ONCE_LOCK:
                        agent._LOG_ONCE_COUNTS.pop(once_key, None)

                for h in agent.logger.handlers:
                    h.flush()
                log_text = log_path.read_text(encoding="utf-8")

                self.assertIn("[gemreq1]", log_text)
                self.assertIn("gemini_chat", log_text)
                self.assertIn("model=gemini-4-hydrogen", log_text)
                self.assertIn("prompt=123 out=45 thoughts=67", log_text)
                self.assertIn("epic_preload", log_text)
                self.assertIn("bridge_probe", log_text)
                self.assertIn("poll warning alpha", log_text)
                self.assertNotIn("TOP_SECRET_USER_PROMPT", log_text)
                self.assertNotIn("SECRET_MODEL_REPLY_TEXT", log_text)
                self.assertNotIn(secret, log_text)
                self.assertNotIn(bridge_token, log_text)
            finally:
                os.environ.update(old_proxies)
                agent.invalidate_bridge_cache(proj_dir)
                agent._HTTP_KEEPALIVE_POOL.invalidate(base_url)
                agent._HTTP_KEEPALIVE_POOL.invalidate(bridge_url)
                srv.shutdown()
                srv.server_close()


class ExceptionHandlingAuditTests(unittest.TestCase):
    """Тесты шага T8-B: статический AST-контроль и категории A/B/C/D через assertLogs."""

    def tearDown(self):
        for h in list(agent.logger.handlers):
            agent.logger.removeHandler(h)
            try:
                h.close()
            except OSError:
                pass
        agent._ACTIVE_LOG_PATH = None
        agent._ACTIVE_MASKING_FILTER = None
        agent.logger.setLevel(logging.NOTSET)

    def test_ast_no_bare_or_silent_except_in_agent(self):
        import ast

        repo_root = Path(__file__).resolve().parent.parent
        py_files = sorted((repo_root / "src" / "python").glob("*.py"))
        self.assertGreaterEqual(len(py_files), 3)

        # 1. Во всех src/python/*.py нет голого except:, except BaseException, B110/B112 (except Exception/BaseException: pass|continue),
        #    а ue_editor_bridge.py и init_unreal.py не импортируют stdlib logging
        for p in py_files:
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    self.assertIsNotNone(node.type, f"Голый except в {p}:{node.lineno}")
                    tname = ast.unparse(node.type)
                    self.assertNotIn("BaseException", tname, f"BaseException в {p}:{node.lineno}")
                    body = node.body
                    only_pass_or_cont = len(body) == 1 and isinstance(body[0], (ast.Pass, ast.Continue))
                    if only_pass_or_cont and tname in ("Exception", "BaseException", ""):
                        self.fail(f"Тихое подавление B110/B112 в {p}:{node.lineno} (except {tname})")
                if p.name != "ai_agent.py":
                    if isinstance(node, ast.Import):
                        for al in node.names:
                            self.assertNotEqual(al.name, "logging", f"Запрещён import logging в {p}:{node.lineno}")
                    elif isinstance(node, ast.ImportFrom) and node.module == "logging":
                        self.fail(f"Запрещён from logging import ... в {p}:{node.lineno}")

        # 2. В ai_agent.py (и исходнике, и собранном файле):
        #    - нет except Exception/BaseException: pass|continue;
        #    - нет contextlib.suppress(Exception/BaseException);
        #    - любой широкий except Exception (без raise/status_var/messagebox/ошибки-словаря) обязан логировать,
        #      кроме явного списка самозащиты подсистемы логирования (Filter/Formatter не могут вызывать logger).
        logging_self_guard_allowlist = {
            "_safe_obj_text": "Вызов logger внутри безопасного преобразования аргументов лога вызвал бы рекурсию",
            "_safe_fallback_log_message": "Построение резервного сообщения лога при отказе форматирования без рекурсии",
            "MaskingFilter.filter": "Фильтр logging не имеет права логировать сам себя при ошибке форматирования",
            "_MaskingFormatter._apply_mask": "Форматер logging защищает выдачу маски без повторного входа в logger",
            "_MaskingFormatter.format": "Форматер logging при сбое обязан вернуть безопасную строку без рекурсии",
            "_MaskingFormatter.formatException": "Форматер traceback в logging не может вызывать logger при ошибке",
        }

        def _handler_has_action_or_log(body_nodes: list[ast.AST]) -> bool:
            mod = ast.Module(body=body_nodes, type_ignores=[])
            for sub in ast.walk(mod):
                if isinstance(sub, ast.Raise):
                    return True
                if isinstance(sub, ast.Call):
                    fn_src = ast.unparse(sub.func)
                    if (
                        "logger." in fn_src
                        or fn_src.startswith("logger")
                        or fn_src == "log_once"
                        or fn_src.endswith(".log_once")
                        or "messagebox." in fn_src
                        or "status_var.set" in fn_src
                        or "bridge_status_var.set" in fn_src
                    ):
                        return True
                if isinstance(sub, ast.Dict):
                    for k, v in zip(sub.keys, sub.values):
                        if (
                            isinstance(k, ast.Constant)
                            and k.value == "ok"
                            and isinstance(v, ast.Constant)
                            and v.value is False
                        ):
                            return True
            return False

        def _enclosing_qualname(target_node: ast.AST, parents_map: dict[ast.AST, ast.AST]) -> str:
            parts: list[str] = []
            cur = target_node
            while cur in parents_map:
                cur = parents_map[cur]
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    parts.append(cur.name)
            return ".".join(reversed(parts))

        targets = [repo_root / "src" / "python" / "ai_agent.py"]
        agent_file = Path(getattr(agent, "__file__", ""))
        if agent_file.is_file() and agent_file.resolve() != targets[0].resolve():
            targets.append(agent_file)

        for target in targets:
            tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
            parents_map: dict[ast.AST, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents_map[child] = parent

            matched_allowlist: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    is_suppress = (
                        (isinstance(fn, ast.Attribute) and fn.attr == "suppress")
                        or (isinstance(fn, ast.Name) and fn.id == "suppress")
                    )
                    if is_suppress:
                        arg_names = [ast.unparse(a) for a in node.args]
                        if any(a in ("Exception", "BaseException") for a in arg_names):
                            self.fail(
                                f"Запрещённый contextlib.suppress({', '.join(arg_names)}) в {target}:{node.lineno}"
                            )

                if isinstance(node, ast.ExceptHandler):
                    tname = ast.unparse(node.type) if node.type else ""
                    body = node.body
                    only_pass = len(body) == 1 and isinstance(body[0], ast.Pass)
                    only_cont = len(body) == 1 and isinstance(body[0], ast.Continue)
                    if (only_pass or only_cont) and tname in ("Exception", "BaseException", ""):
                        self.fail(f"Тихое подавление в {target}:{node.lineno} (except {tname})")

                    is_broad = node.type is None or (
                        isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
                    ) or (
                        isinstance(node.type, ast.Tuple)
                        and any(isinstance(el, ast.Name) and el.id in ("Exception", "BaseException") for el in node.type.elts)
                    )
                    if is_broad and not _handler_has_action_or_log(body):
                        qname = _enclosing_qualname(node, parents_map)
                        if qname in logging_self_guard_allowlist:
                            matched_allowlist.add(qname)
                        else:
                            self.fail(
                                f"Широкий except {tname or '<bare>'} без logger/raise/UI/error-dict "
                                f"в {target}:{node.lineno} ({qname or '<module>'})"
                            )

            self.assertEqual(
                matched_allowlist,
                set(logging_self_guard_allowlist.keys()),
                f"Устаревшие записи в allowlist для {target}",
            )

    def test_category_a_cleanup_suppresses_concrete_errors_safely(self):
        import ast

        repo_root = Path(__file__).resolve().parent.parent
        tree = ast.parse((repo_root / "src" / "python" / "ai_agent.py").read_text(encoding="utf-8"))
        cleanup_suppress_found = False
        poll_suppress_found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "cleanup_temp_attachment":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.With) and any("suppress" in ast.unparse(item.context_expr) for item in sub.items):
                        cleanup_suppress_found = True
            if isinstance(node, ast.FunctionDef) and node.name == "poll_drops":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.With) and any("suppress" in ast.unparse(item.context_expr) for item in sub.items):
                        poll_suppress_found = True
        self.assertTrue(cleanup_suppress_found)
        self.assertTrue(poll_suppress_found)

    def test_category_b_optional_features_assert_logs_and_preserve_behavior(self):
        # 1. safe_refresh_snapshot пишет warning и не роняет вызывающий код
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(agent, "create_chat_snapshot", side_effect=OSError("disk full")):
                with self.assertLogs(agent.logger, level="WARNING") as cm:
                    agent.safe_refresh_snapshot(root)
                self.assertTrue(any("safe_refresh_snapshot_failed" in m for m in cm.output))

            # 2. build_compact_mcp_context пишет warning при сбое чтения одного файла и продолжает работу
            proj_dir = root / "Proj"
            proj_dir.mkdir()
            (proj_dir / "Proj.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")
            (proj_dir / "AGENTS.md").write_text("# Agents", encoding="utf-8")

            orig_read_text = Path.read_text

            def flaky_read_text(self_path, *args, **kwargs):
                if self_path.name == "AGENTS.md":
                    raise OSError("locked file")
                return orig_read_text(self_path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", autospec=True, side_effect=flaky_read_text):
                with self.assertLogs(agent.logger, level="WARNING") as cm2:
                    ctx_str = agent.build_compact_mcp_context(proj_dir)
                self.assertTrue(any("compact_mcp_context_read_failed" in m and "AGENTS.md" in m for m in cm2.output))
                self.assertIn("Proj.uproject", ctx_str)

        # 3. parse_json_reply при битом JSON пишет warning (без утечки текста) и возвращает reply-словарь
        secret_prose = "TOP_SECRET_MODEL_PROSE {invalid: json}"
        with self.assertLogs(agent.logger, level="WARNING") as cm3:
            parsed = agent.parse_json_reply(secret_prose)
        self.assertEqual(parsed["reply"], secret_prose)
        self.assertTrue(any("parse_json_reply_fallback" in m for m in cm3.output))
        self.assertFalse(any("TOP_SECRET_MODEL_PROSE" in m for m in cm3.output))

        # 4. _parse_mcp_sse_payload при битом SSE-событии пишет warning и возвращает валидное событие
        sse_raw = 'data: {bad json}\n\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'
        with self.assertLogs(agent.logger, level="WARNING") as cm4:
            ev = agent._parse_mcp_sse_payload(sse_raw, req_id=1)
        self.assertEqual(ev["result"]["ok"], True)
        self.assertTrue(any("epic_mcp_sse_event_parse_failed" in m for m in cm4.output))

        # 5. Сбой предзагрузки Epic MCP пишет warning, а запрос к Gemini всё равно уходит и выполняется
        class OkGeminiHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                body = json.dumps({"candidates": [{"content": {"parts": [{"text": "MCP ok after preload fail"}]}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), OkGeminiHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{srv.server_address[1]}/v1beta"
        old_proxies = {k: os.environ.pop(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy") if k in os.environ}
        try:
            with tempfile.TemporaryDirectory() as tmp2:
                root2 = Path(tmp2)
                base_dir = root2 / "_agent"
                proj2 = root2 / "Proj2"
                base_dir.mkdir()
                proj2.mkdir()
                (proj2 / "Proj2.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

                class BrokenPreloadClient:
                    def list_tools(self):
                        return []

                    def get_preloaded_context(self):
                        raise RuntimeError("epic preload crashed")

                with (
                    mock.patch.object(
                        agent,
                        "probe_epic_mcp_status",
                        return_value={"enabled": True, "status": "ready", "url": "http://127.0.0.1:8000/mcp"},
                    ),
                    mock.patch.object(agent, "get_epic_mcp_client", return_value=BrokenPreloadClient()),
                    self.assertLogs(agent.logger, level="WARNING") as cm5,
                ):
                    res = agent.request_gemini_mcp_loop(
                        "AIzaSyTestKey1234567890",
                        "gemini-4-hydrogen",
                        "Proj2",
                        proj2,
                        base_dir,
                        [],
                        "Привет",
                        False,
                        endpoint_base=base_url,
                        epic_mcp_enabled=True,
                        bridge_channel_enabled=False,
                    )
                self.assertEqual(res["reply"], "MCP ok after preload fail")
                self.assertTrue(any("epic_preload_failed" in m or "Epic MCP" in m for m in cm5.output))
        finally:
            os.environ.update(old_proxies)
            agent._HTTP_KEEPALIVE_POOL.invalidate(base_url)
            srv.shutdown()
            srv.server_close()

    def test_category_c_and_d_loops_and_all_failed_assert_logs(self):
        # 1. Категория D в _decode_http_bytes: debug на неудачные кодировки + один warning при полном сбое
        raw_bad = b"\x98\xfe\xff"
        with self.assertLogs(agent.logger, level="DEBUG") as cm_dec:
            decoded = agent._decode_http_bytes(raw_bad, "text/html; charset=unknown-charset-xyz")
        self.assertIsInstance(decoded, str)
        self.assertTrue(any("decode_http_charset_failed enc=unknown-charset-xyz" in m for m in cm_dec.output))
        self.assertTrue(any("WARNING" in m and "decode_http_all_charsets_failed" in m for m in cm_dec.output))

        # 2. Категория D и C в list_project_scripts:
        # 2а. Частичный сбой stat() -> debug + warning со счётом, но рабочий скрипт возвращается
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts_dir = root / "Scripts"
            scripts_dir.mkdir()
            (scripts_dir / "good.py").write_text("print('ok')\n", encoding="utf-8")
            (scripts_dir / "bad.py").write_text("print('bad')\n", encoding="utf-8")

            orig_stat = Path.stat

            def partial_fail_stat(self_path, *args, **kwargs):
                if (
                    kwargs.get("follow_symlinks", True)
                    and self_path.name == "bad.py"
                    and self_path.parent == scripts_dir
                ):
                    raise PermissionError("access denied on bad.py")
                return orig_stat(self_path, *args, **kwargs)

            with mock.patch.object(Path, "stat", autospec=True, side_effect=partial_fail_stat):
                with self.assertLogs(agent.logger, level="DEBUG") as cm_part:
                    scripts = agent.list_project_scripts(root)
            self.assertEqual(scripts, ["Scripts/good.py"])
            self.assertTrue(any("DEBUG" in m and "list_project_scripts_stat_failed file=bad.py" in m for m in cm_part.output))
            self.assertTrue(any("WARNING" in m and "list_project_scripts_partial_failures count=1" in m for m in cm_part.output))

            # 2б. Когда падают ВСЕ элементы -> ошибка категории C (ERROR)
            def all_fail_stat(self_path, *args, **kwargs):
                if (
                    kwargs.get("follow_symlinks", True)
                    and self_path.suffix == ".py"
                    and self_path.parent == scripts_dir
                ):
                    raise PermissionError("access denied on all scripts")
                return orig_stat(self_path, *args, **kwargs)

            with mock.patch.object(Path, "stat", autospec=True, side_effect=all_fail_stat):
                with self.assertLogs(agent.logger, level="ERROR") as cm_all:
                    scripts_empty = agent.list_project_scripts(root)
            self.assertEqual(scripts_empty, [])
            self.assertTrue(any("ERROR" in m and "list_project_scripts_all_failed count=2" in m for m in cm_all.output))

    def test_json_recursion_error_200k_levels_handled_safely(self):
        # 200 000 уровней вложенности вызывают RecursionError в json.loads, а не JSONDecodeError.
        deep_arr = ("[" * 200_000) + ("]" * 200_000)
        deep_obj = ('{"a":' * 200_000) + "1" + ("}" * 200_000)

        # 1. parse_json_reply: оба try/except (прямой json.loads и блок {...})
        with self.assertLogs(agent.logger, level="DEBUG") as cm_arr:
            res_arr = agent.parse_json_reply(deep_arr)
        self.assertEqual(res_arr["reply"], deep_arr)
        self.assertTrue(any("parse_json_reply_direct_failed" in m and "RecursionError" in m for m in cm_arr.output))

        prefixed_obj = "prefix " + deep_obj
        with self.assertLogs(agent.logger, level="WARNING") as cm_obj:
            res_obj = agent.parse_json_reply(prefixed_obj)
        self.assertEqual(res_obj["reply"], prefixed_obj)
        self.assertTrue(any("RecursionError" in m for m in cm_obj.output))

        # 2. _parse_mcp_sse_payload: глубокое событие пропускается с warning, следующее валидное читается
        sse_raw = f"data: {deep_obj}\n\n" + 'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
        with self.assertLogs(agent.logger, level="WARNING") as cm_sse:
            ev = agent._parse_mcp_sse_payload(sse_raw, req_id=7)
        self.assertEqual(ev["result"]["ok"], True)
        self.assertTrue(any("RecursionError" in m and "epic_mcp_sse_event_parse_failed" in m for m in cm_sse.output))

        # 3. _normalize_call_result: глубокий JSON в тексте инструмента перехватывается с debug и возвращается текст
        norm_client = agent.EpicMcpClient(endpoint_url="http://127.0.0.1:8000/mcp")
        with self.assertLogs(agent.logger, level="DEBUG") as cm_norm:
            norm = norm_client._normalize_call_result({"content": [{"type": "text", "text": deep_obj}]})
        self.assertIn("text", norm)
        self.assertTrue(any("RecursionError" in m and "epic_mcp_result_not_json" in m for m in cm_norm.output))

        # 4. EpicMcpClient._send_http при HTTP 400 с глубоким JSON-телом не роняет RecursionError, а поднимает EpicMcpError
        class DeepErrHttpHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                body = deep_obj.encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _ThreadedHttpServer(("127.0.0.1", 0), DeepErrHttpHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        endpoint = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
        old_proxies = {k: os.environ.pop(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy") if k in os.environ}
        try:
            client = agent.EpicMcpClient(endpoint_url=endpoint, timeout=5.0)
            with self.assertLogs(agent.logger, level="DEBUG") as cm_http:
                with self.assertRaises(agent.EpicMcpError) as ctx:
                    client._send_http({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            self.assertEqual(ctx.exception.http_status, 400)
            self.assertTrue(any("epic_mcp_error_body_not_json" in m and "RecursionError" in m for m in cm_http.output))
        finally:
            os.environ.update(old_proxies)
            agent._HTTP_KEEPALIVE_POOL.invalidate(endpoint)
            srv.shutdown()
            srv.server_close()

    def test_t8_b2_replaced_suppress_and_narrowed_handlers_assert_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "GameProj"
            base_dir = root / "agent_dir"
            proj.mkdir()
            base_dir.mkdir()
            (proj / "GameProj.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

            # 1. Сбой обновления локального ue_editor_bridge.py: логируется ERROR и возвращается warning
            local_bridge = base_dir / "ue_editor_bridge.py"
            local_bridge.write_text("BRIDGE_PROTOCOL_VERSION = 1\nBRIDGE_REVISION = 1\n", encoding="utf-8")
            orig_atomic_write = agent.atomic_write

            def fail_local_bridge_write(path_arg, data_arg):
                if Path(path_arg).resolve() == local_bridge.resolve():
                    raise PermissionError("read-only local bridge")
                return orig_atomic_write(path_arg, data_arg)

            fake_bridge_b64 = base64.b64encode(b"BRIDGE_PROTOCOL_VERSION = 2\nBRIDGE_REVISION = 9\n").decode("ascii")
            fake_init_b64 = base64.b64encode(b"import ue_editor_bridge\n").decode("ascii")
            with (
                mock.patch.object(agent, "UE_BRIDGE_PY_B64", fake_bridge_b64),
                mock.patch.object(agent, "INIT_UNREAL_PY_B64", fake_init_b64),
                mock.patch.object(agent, "atomic_write", side_effect=fail_local_bridge_write),
            ):
                with self.assertLogs(agent.logger, level="ERROR") as cm_bridge:
                    inst_res = agent.install_ue_bridge(proj, base_dir)
            self.assertIn("warning", inst_res)
            self.assertIn("ue_editor_bridge.py", inst_res["warning"])
            self.assertTrue((proj / "Content" / "Python" / "ue_editor_bridge.py").is_file())
            self.assertTrue(any("install_ue_bridge_sync_local_failed" in m for m in cm_bridge.output))

            # 2. load_chat_history / check_uproject_plugin_enabled / collect_ue_log_tail / _parse_bridge_meta / read_bridge_state
            hist_dir = proj / agent.META_DIR
            hist_dir.mkdir(parents=True, exist_ok=True)
            (hist_dir / agent.CHAT_HISTORY_FILE).write_text("{broken json", encoding="utf-8")
            with self.assertLogs(agent.logger, level="WARNING") as cm_hist:
                self.assertEqual(agent.load_chat_history(proj), [])
            self.assertTrue(any("load_chat_history_failed" in m for m in cm_hist.output))

            (proj / "GameProj.uproject").write_text("{broken uproject", encoding="utf-8")
            with self.assertLogs(agent.logger, level="WARNING") as cm_uproj:
                self.assertFalse(agent.check_uproject_plugin_enabled(proj, "PythonScriptPlugin"))
            self.assertTrue(any("check_uproject_plugin_read_failed" in m for m in cm_uproj.output))

            log_dir = proj / "Saved" / "Logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_fp = log_dir / "GameProj.log"
            log_fp.write_text("LogTemp: ok\n", encoding="utf-8")
            with mock.patch.object(agent, "_read_tail_log_lines", side_effect=OSError("locked by UE")):
                with self.assertLogs(agent.logger, level="WARNING") as cm_log:
                    self.assertEqual(agent.collect_ue_log_tail(proj), "")
            self.assertTrue(any("collect_ue_log_tail_failed" in m for m in cm_log.output))

            with self.assertLogs(agent.logger, level="DEBUG") as cm_meta:
                self.assertEqual(agent._parse_bridge_meta(None), (1, 1))
            self.assertTrue(any("parse_bridge_meta_failed" in m for m in cm_meta.output))

            (hist_dir / agent.BRIDGE_STATE_FILE).write_text("{broken state", encoding="utf-8")
            with self.assertLogs(agent.logger, level="DEBUG") as cm_state:
                self.assertIsNone(agent.read_bridge_state(proj))
            self.assertTrue(any("read_bridge_state_failed" in m for m in cm_state.output))

        # 3. _read_gemini_sse_response при сбое on_progress пишет warning и не прерывает поток
        agent._LOG_ONCE_COUNTS.pop("sse_on_progress_failed", None)
        sse_stream = io.BytesIO(
            b'data: {"candidates":[{"content":{"parts":[{"text":"SSE hello"}]}}]}\n\n'
            b"data: [DONE]\n\n"
        )

        def broken_on_progress(_stage, _t, _o):
            raise RuntimeError("progress widget destroyed")

        with self.assertLogs(agent.logger, level="WARNING") as cm_prog:
            raw_sse = agent._read_gemini_sse_response(sse_stream, on_progress=broken_on_progress)
        decoded_sse = json.loads(raw_sse.decode("utf-8"))
        self.assertEqual(decoded_sse["candidates"][0]["content"]["parts"][0]["text"], "SSE hello")
        self.assertTrue(any("sse_on_progress_failed" in m for m in cm_prog.output))

        # 4. get_preloaded_context при сбое read_skill("") пишет warning
        fake_client = agent.EpicMcpClient(endpoint_url="http://127.0.0.1:8000/mcp")
        with (
            mock.patch.object(
                fake_client,
                "list_toolsets_summary",
                return_value={"ok": True, "data": [{"name": "actors", "description": "Actors"}]},
            ),
            mock.patch.object(fake_client, "read_skill", side_effect=agent.EpicMcpError("skills disabled")),
            self.assertLogs(agent.logger, level="WARNING") as cm_skills,
        ):
            preloaded = fake_client.get_preloaded_context()
        self.assertIn("actors", preloaded)
        self.assertTrue(any("epic_preload_read_skills_failed" in m for m in cm_skills.output))

        # 5. _collect_mcp_function_declarations при сбое list_bridge_tools пишет warning
        with tempfile.TemporaryDirectory() as tmp3:
            root3 = Path(tmp3)
            with (
                mock.patch.object(
                    agent,
                    "probe_ue_bridge_status",
                    return_value={"enabled": True, "status": "bridge_ready", "protocol": 2},
                ),
                mock.patch.object(agent, "list_bridge_tools", side_effect=OSError("bridge offline")),
                self.assertLogs(agent.logger, level="WARNING") as cm_btools,
            ):
                decls, _bprobe, _eprobe = agent._collect_mcp_function_declarations(
                    root3,
                    root3,
                    epic_enabled=False,
                    bridge_enabled=True,
                )
        self.assertTrue(isinstance(decls, list) and len(decls) > 0)
        self.assertTrue(any("bridge_list_tools_failed" in m for m in cm_btools.output))

        # 6. request_gemini_mcp_loop при сбоях on_step и get_tool_meta пишет warning и доводит цикл до ответа
        class ToolCallThenReplyHandler(http.server.BaseHTTPRequestHandler):
            req_idx = 0

            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                ToolCallThenReplyHandler.req_idx += 1
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if ToolCallThenReplyHandler.req_idx == 1:
                    payload = {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "name": "epic_mcp_call_tool",
                                                "args": {
                                                    "tool_name": "broken_meta_tool",
                                                    "arguments_json": "{}",
                                                },
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                else:
                    payload = {"candidates": [{"content": {"parts": [{"text": "Loop finished"}]}}]}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv2 = _ThreadedHttpServer(("127.0.0.1", 0), ToolCallThenReplyHandler)
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        base_url2 = f"http://127.0.0.1:{srv2.server_address[1]}/v1beta"
        old_proxies = {k: os.environ.pop(k) for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy") if k in os.environ}
        try:
            with tempfile.TemporaryDirectory() as tmp4:
                root4 = Path(tmp4)
                base_dir4 = root4 / "_agent"
                proj4 = root4 / "Proj4"
                base_dir4.mkdir()
                proj4.mkdir()
                (proj4 / "Proj4.uproject").write_text('{"FileVersion": 3, "Plugins": []}', encoding="utf-8")

                class MetaFailClient:
                    def list_tools(self):
                        return [{"name": "broken_meta_tool", "description": "test tool", "inputSchema": {"type": "object"}}]

                    def get_preloaded_context(self):
                        return ""

                    def get_tool_meta(self, _name):
                        raise RuntimeError("meta lookup crashed")

                    def call_epic_tool(self, _name, _args):
                        return {"ok": True, "summary": "done"}

                def broken_on_step(_msg):
                    raise RuntimeError("ui step label gone")

                with (
                    mock.patch.object(
                        agent,
                        "probe_epic_mcp_status",
                        return_value={"enabled": True, "status": "ready", "url": "http://127.0.0.1:8000/mcp"},
                    ),
                    mock.patch.object(agent, "get_epic_mcp_client", return_value=MetaFailClient()),
                    self.assertLogs(agent.logger, level="WARNING") as cm_loop,
                ):
                    res_loop = agent.request_gemini_mcp_loop(
                        "AIzaSyTestKey1234567890",
                        "gemini-4-hydrogen",
                        "Proj4",
                        proj4,
                        base_dir4,
                        [],
                        "Привет",
                        False,
                        on_step=broken_on_step,
                        endpoint_base=base_url2,
                        epic_mcp_enabled=True,
                        bridge_channel_enabled=False,
                    )
                self.assertEqual(res_loop["reply"], "Loop finished")
                self.assertTrue(any("mcp_on_step_failed" in m for m in cm_loop.output))
                self.assertTrue(any("epic_get_tool_meta_failed" in m for m in cm_loop.output))
        finally:
            os.environ.update(old_proxies)
            agent._HTTP_KEEPALIVE_POOL.invalidate(base_url2)
            srv2.shutdown()
            srv2.server_close()

    def test_t8_b3_corrupt_and_encrypted_zip_docx_xlsx_and_no_fallback_traceback(self):
        import struct

        def _make_corrupt_stream_zip(target_name: str, entries: dict[str, bytes]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for nm, payload in entries.items():
                    zf.writestr(nm, payload)
            raw = bytearray(buf.getvalue())
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                info = zf.getinfo(target_name)
                fname_len, extra_len = struct.unpack_from("<HH", raw, info.header_offset + 26)
                data_start = info.header_offset + 30 + fname_len + extra_len
                self.assertGreaterEqual(info.compress_size, 4)
                for pos in range(data_start, data_start + min(8, info.compress_size)):
                    raw[pos] ^= 0xFF
            return bytes(raw)

        def _make_encrypted_flag_zip(target_name: str, entries: dict[str, bytes]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for nm, payload in entries.items():
                    zf.writestr(nm, payload)
            raw = bytearray(buf.getvalue())
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                info = zf.getinfo(target_name)
                # Бит 0x0001 (шифрование) в local file header
                local_flags = struct.unpack_from("<H", raw, info.header_offset + 6)[0]
                struct.pack_into("<H", raw, info.header_offset + 6, local_flags | 0x0001)
            # Бит 0x0001 (шифрование) в central directory header для target_name
            target_bytes = target_name.encode("utf-8")
            idx = 0
            patched_cd = False
            while True:
                cd_pos = raw.find(b"PK\x01\x02", idx)
                if cd_pos < 0:
                    break
                name_len = struct.unpack_from("<H", raw, cd_pos + 28)[0]
                cd_name = bytes(raw[cd_pos + 46 : cd_pos + 46 + name_len])
                if cd_name == target_bytes:
                    cd_flags = struct.unpack_from("<H", raw, cd_pos + 8)[0]
                    struct.pack_into("<H", raw, cd_pos + 8, cd_flags | 0x0001)
                    patched_cd = True
                    break
                idx = cd_pos + 4
            self.assertTrue(patched_cd)
            return bytes(raw)

        # 1. ZIP с повреждённым zlib-потоком: битая запись пропускается (debug), живая читается
        corrupt_zip = _make_corrupt_stream_zip(
            "docs/corrupt.txt",
            {
                "docs/corrupt.txt": b"CorruptDeflatePayload_" * 40,
                "docs/good.txt": b"Good surviving file content",
            },
        )
        with self.assertLogs(agent.logger, level="DEBUG") as cm_czip:
            out_czip = agent.extract_zip_text(corrupt_zip, "corrupt.zip")
        self.assertIn("Good surviving file content", out_czip)
        self.assertIn("пропущено/бинарных: 1", out_czip)
        self.assertTrue(
            any("extract_zip_member_skipped file=docs/corrupt.txt" in m for m in cm_czip.output)
        )

        # 2. ZIP с зашифрованной записью (RuntimeError): зашифрованная пропускается, живая читается
        encrypted_zip = _make_encrypted_flag_zip(
            "docs/secret.txt",
            {
                "docs/secret.txt": b"EncryptedPayload_" * 20,
                "docs/good.txt": b"Readable companion file",
            },
        )
        with self.assertLogs(agent.logger, level="DEBUG") as cm_ezip:
            out_ezip = agent.extract_zip_text(encrypted_zip, "encrypted.zip")
        self.assertIn("Readable companion file", out_ezip)
        self.assertIn("пропущено/бинарных: 1", out_ezip)
        self.assertTrue(
            any(
                "extract_zip_member_skipped file=docs/secret.txt" in m and "RuntimeError" in m
                for m in cm_ezip.output
            )
        )

        # 3. DOCX с повреждённым потоком -> ValueError("Файл повреждён или защищён паролем.")
        corrupt_docx = _make_corrupt_stream_zip(
            "word/document.xml",
            {
                "word/document.xml": (
                    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b"<w:body><w:p><w:r><w:t>" + (b"WordText " * 60) + b"</w:t></w:r></w:p></w:body></w:document>"
                ),
            },
        )
        with self.assertRaises(ValueError) as cm_docx:
            agent.extract_docx_text(corrupt_docx)
        self.assertEqual(str(cm_docx.exception), "Файл повреждён или защищён паролем.")

        # 4. XLSX с повреждённым потоком -> ValueError("Файл повреждён или защищён паролем.")
        corrupt_xlsx = _make_corrupt_stream_zip(
            "xl/worksheets/sheet1.xml",
            {
                "xl/worksheets/sheet1.xml": (
                    b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    b"<sheetData>" + (b'<row r="1"><c r="A1"><v>42</v></c></row>' * 25) + b"</sheetData></worksheet>"
                ),
            },
        )
        with self.assertRaises(ValueError) as cm_xlsx:
            agent.extract_xlsx_text(corrupt_xlsx)
        self.assertEqual(str(cm_xlsx.exception), "Файл повреждён или защищён паролем.")

        # Дополнительно: повреждённые .docx и .xlsx внутри обычного ZIP пропускаются, живой файл читается
        outer_buf = io.BytesIO()
        with zipfile.ZipFile(outer_buf, "w", compression=zipfile.ZIP_DEFLATED) as ozf:
            ozf.writestr("bad.docx", corrupt_docx)
            ozf.writestr("bad.xlsx", corrupt_xlsx)
            ozf.writestr("ok.txt", b"Plain text after broken office docs")
        with self.assertLogs(agent.logger, level="DEBUG") as cm_outer:
            out_outer = agent.extract_zip_text(outer_buf.getvalue(), "mixed.zip")
        self.assertIn("Plain text after broken office docs", out_outer)
        self.assertIn("пропущено/бинарных: 2", out_outer)
        self.assertTrue(any("extract_zip_docx_skipped file=bad.docx" in m for m in cm_outer.output))
        self.assertTrue(any("extract_zip_xlsx_skipped file=bad.xlsx" in m for m in cm_outer.output))

        # 5. parse_json_reply_fallback пишет warning БЕЗ трейсбека (exc_info=False)
        with self.assertLogs(agent.logger, level="WARNING") as cm_json_fb:
            parsed_fb = agent.parse_json_reply("Обычный ответ без JSON {не JSON}")
        self.assertEqual(parsed_fb["reply"], "Обычный ответ без JSON {не JSON}")
        self.assertTrue(any("parse_json_reply_fallback" in m for m in cm_json_fb.output))
        self.assertFalse(any("Traceback" in m for m in cm_json_fb.output))

    def test_t8_c_bridge_and_init_logging_with_fake_unreal(self):
        repo_root = Path(__file__).resolve().parent.parent
        bridge_path = repo_root / "src" / "python" / "ue_editor_bridge.py"
        init_path = repo_root / "src" / "python" / "init_unreal.py"

        info_logs: list[str] = []
        warn_logs: list[str] = []
        err_logs: list[str] = []
        fake_unreal = type(sys)("unreal")
        fake_unreal.log = lambda msg: info_logs.append(str(msg))
        fake_unreal.log_warning = lambda msg: warn_logs.append(str(msg))
        fake_unreal.log_error = lambda msg: err_logs.append(str(msg))
        fake_unreal.register_slate_post_tick_callback = lambda _cb: "fake_tick_handle"
        fake_unreal.unregister_slate_post_tick_callback = lambda _h: None

        orig_unreal = sys.modules.get("unreal")
        orig_env_token = os.environ.get("UE_BRIDGE_TOKEN")
        bridge_token = "T8C_SUPER_SECRET_BRIDGE_TOKEN_987654"
        sys.modules["unreal"] = fake_unreal
        os.environ["UE_BRIDGE_TOKEN"] = bridge_token
        try:
            spec = importlib.util.spec_from_file_location("ue_bridge_t8c_test", bridge_path)
            assert spec and spec.loader
            bridge = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bridge)

            def failing_tool(_root, _args):
                raise RuntimeError("tool_internal_boom_secret_XYZ")

            def ok_tool(_root, args):
                return {"echo_ok": True, "val": args.get("num", 1)}

            bridge._TOOL_HANDLERS["t8c_fail_tool"] = failing_tool
            bridge._TOOL_HANDLERS["t8c_ok_tool"] = ok_tool

            stop_pump = threading.Event()
            with tempfile.TemporaryDirectory() as tmp:
                proj_root = Path(tmp)
                start_info = bridge.start_bridge(project_root=proj_root, port=0, register_tick=True)
                self.assertIsNotNone(start_info)
                port = int(start_info["port"])

                def tick_pump():
                    while not stop_pump.is_set():
                        bridge.on_slate_post_tick(0.016)
                        time.sleep(0.005)

                pump_thread = threading.Thread(target=tick_pump, daemon=True)
                pump_thread.start()
                try:
                    # 1. Запрос с X-Request-Id к падающему инструменту -> ошибка клиенту + unreal.log_warning с X-Request-Id, без токена и аргументов
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        req_body = json.dumps(
                            {
                                "name": "t8c_fail_tool",
                                "arguments": {"secret_arg": "DO_NOT_LOG_ARG_777"},
                            }
                        ).encode("utf-8")
                        conn.request(
                            "POST",
                            "/call-tool",
                            body=req_body,
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {bridge_token}",
                                "X-Request-Id": "req-t8c-err-1",
                            },
                        )
                        resp = conn.getresponse()
                        resp_data = json.loads(resp.read().decode("utf-8"))
                    finally:
                        conn.close()
                    self.assertEqual(resp.status, 500)
                    self.assertFalse(resp_data["ok"])
                    self.assertIn("RuntimeError", resp_data["error"])
                    self.assertTrue(
                        any(
                            "[UE AI Agent]" in m
                            and "req=req-t8c-err-1" in m
                            and "tool=t8c_fail_tool" in m
                            and "ok=False" in m
                            and "duration_ms=" in m
                            for m in warn_logs
                        ),
                        f"Ожидался warn с X-Request-Id, получено: {warn_logs}",
                    )

                    # 2. Запрос БЕЗ X-Request-Id не ломается и пишет req=- в журнал
                    conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn2.request(
                            "POST",
                            "/call-tool",
                            body=json.dumps({"name": "t8c_ok_tool", "arguments": {"num": 42}}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {bridge_token}",
                            },
                        )
                        resp2 = conn2.getresponse()
                        resp2_data = json.loads(resp2.read().decode("utf-8"))
                    finally:
                        conn2.close()
                    self.assertEqual(resp2.status, 200)
                    self.assertTrue(resp2_data["ok"])
                    self.assertEqual(resp2_data["data"]["val"], 42)
                    self.assertTrue(
                        any(
                            "[UE AI Agent]" in m
                            and "req=-" in m
                            and "tool=t8c_ok_tool" in m
                            and "ok=True" in m
                            and "duration_ms=" in m
                            for m in info_logs
                        )
                    )

                    # 3. Многократные неавторизованные запросы логируются через _log_once (один раз за серию)
                    warn_before = len(warn_logs)
                    for _ in range(5):
                        bad_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        try:
                            bad_conn.request("GET", "/health", headers={"X-Request-Id": "req-noauth"})
                            bad_resp = bad_conn.getresponse()
                            bad_resp.read()
                            self.assertEqual(bad_resp.status, 401)
                        finally:
                            bad_conn.close()
                    auth_warns = [m for m in warn_logs[warn_before:] if "auth_rejected" in m]
                    self.assertEqual(len(auth_warns), 1)
                finally:
                    stop_pump.set()
                    pump_thread.join(timeout=2)
                    bridge.stop_bridge()

                # 4. Токен и тело/аргументы ни разу не попали ни в один журнал unreal
                all_logs = "\n".join(info_logs + warn_logs + err_logs)
                self.assertNotIn(bridge_token, all_logs)
                self.assertNotIn("DO_NOT_LOG_ARG_777", all_logs)
                self.assertNotIn("tool_internal_boom_secret_XYZ", all_logs)

                # 5. Сбой внутри on_slate_post_tick не роняет тик редактора и вызывает unreal.log_error
                bridge._TICK_STATE["stopped"] = False
                bridge._SERVER_STATE["project_root"] = None
                bridge._TASK_QUEUE.put({"kind": "call-tool", "name": "t8c_ok_tool", "arguments": {}, "done_event": threading.Event()})
                with mock.patch.object(bridge, "_detect_project_root", side_effect=RuntimeError("tick root failed")):
                    bridge.on_slate_post_tick(0.016)
                self.assertFalse(bridge._TICK_STATE["in_step"])
                self.assertTrue(any("[UE AI Agent]" in m and "on_slate_post_tick" in m for m in err_logs))

            # 6. Вне Unreal (нет модуля unreal) _log печатает в stderr и маскирует Bearer и голый токен из env
            sys.modules.pop("unreal", None)
            stderr_buf = io.StringIO()
            with mock.patch.object(sys, "stderr", stderr_buf):
                bridge._log("warning", f"test fallback Bearer {bridge_token} raw={bridge_token}")
            stderr_out = stderr_buf.getvalue()
            self.assertIn("[UE AI Agent]", stderr_out)
            self.assertIn("Bearer ***", stderr_out)
            self.assertIn("raw=***", stderr_out)
            self.assertNotIn(bridge_token, stderr_out)

            # 6б. _log маскирует токен, загруженный из .env (_KNOWN_BRIDGE_TOKEN), даже без UE_BRIDGE_TOKEN в окружении
            sys.modules["unreal"] = fake_unreal
            os.environ.pop("UE_BRIDGE_TOKEN", None)
            bridge._KNOWN_BRIDGE_TOKEN = ""
            env_file_token = "T8C_ENV_FILE_SECRET_TOKEN_112233"
            with tempfile.TemporaryDirectory() as tmp_env:
                env_proj = Path(tmp_env) / "Proj"
                env_proj.mkdir()
                meta_dir = env_proj / bridge.META_DIR
                meta_dir.mkdir(parents=True)
                env_path = Path(tmp_env) / ".env"
                env_path.write_text(f"UE_BRIDGE_TOKEN={env_file_token}\n", encoding="utf-8")
                (meta_dir / bridge.BRIDGE_CONFIG_FILE).write_text(
                    json.dumps({"agent_env": str(env_path)}),
                    encoding="utf-8",
                )
                loaded_tok = bridge.load_bridge_token(env_proj)
                self.assertEqual(loaded_tok, env_file_token)
                warn_before_secret = len(warn_logs)
                bridge._log("warning", f"raw env leak check token={env_file_token}")
                self.assertTrue(
                    any("token=***" in m and env_file_token not in m for m in warn_logs[warn_before_secret:])
                )

            # 7. init_unreal.py при ошибке start_bridge вызывает unreal.log_warning и не падает
            sys.modules["unreal"] = fake_unreal
            fake_bridge_mod = type(sys)("ue_editor_bridge")

            def fail_start():
                raise RuntimeError("bridge start failed cleanly")

            fake_bridge_mod.start_bridge = fail_start
            orig_bridge_mod = sys.modules.get("ue_editor_bridge")
            sys.modules["ue_editor_bridge"] = fake_bridge_mod
            warn_count_before_init = len(warn_logs)
            try:
                init_spec = importlib.util.spec_from_file_location("init_unreal_t8c_test", init_path)
                assert init_spec and init_spec.loader
                init_mod = importlib.util.module_from_spec(init_spec)
                init_spec.loader.exec_module(init_mod)
            finally:
                if orig_bridge_mod is not None:
                    sys.modules["ue_editor_bridge"] = orig_bridge_mod
                else:
                    sys.modules.pop("ue_editor_bridge", None)
            self.assertTrue(
                any(
                    "[UE AI Agent]" in m and "ue_editor_bridge" in m
                    for m in warn_logs[warn_count_before_init:]
                )
            )
        finally:
            if orig_unreal is not None:
                sys.modules["unreal"] = orig_unreal
            else:
                sys.modules.pop("unreal", None)
            if orig_env_token is not None:
                os.environ["UE_BRIDGE_TOKEN"] = orig_env_token
            else:
                os.environ.pop("UE_BRIDGE_TOKEN", None)

    def test_bridge_revision_hash_guard(self):
        import hashlib
        import re

        baseline_revision = 7
        baseline_sha256 = "b652e20ba3b82f6fe9c7e1038f106679de0faa98da60e16838b66110ae0551df"

        def check_bridge_bytes(raw_bytes: bytes) -> None:
            normalized = raw_bytes.replace(b"\r\n", b"\n")
            digest = hashlib.sha256(normalized).hexdigest()
            m_rev = re.search(rb"^BRIDGE_REVISION\s*=\s*(\d+)", normalized, re.M)
            self.assertIsNotNone(m_rev, "В ue_editor_bridge.py не найдена константа BRIDGE_REVISION")
            rev = int(m_rev.group(1))
            if digest != baseline_sha256:
                self.assertGreater(
                    rev,
                    baseline_revision,
                    f"ue_editor_bridge.py изменён без повышения BRIDGE_REVISION (текущая {rev} <= {baseline_revision})",
                )

        repo_root = Path(__file__).resolve().parent.parent
        bridge_bytes = (repo_root / "src" / "python" / "ue_editor_bridge.py").read_bytes()

        # 1. Текущий файл совпадает с зафиксированной ревизией и хэшем
        check_bridge_bytes(bridge_bytes)

        # 2. Изменение файла без повышения ревизии обязано падать
        changed_same_rev = bridge_bytes + b"\n# unbumped edit\n"
        with self.assertRaises(AssertionError):
            check_bridge_bytes(changed_same_rev)

        # 3. Изменение файла с повышением ревизии принимается
        changed_bumped = re.sub(
            rb"^BRIDGE_REVISION\s*=\s*\d+",
            f"BRIDGE_REVISION = {baseline_revision + 1}".encode("ascii"),
            changed_same_rev,
            count=1,
            flags=re.M,
        )
        check_bridge_bytes(changed_bumped)


if __name__ == "__main__":
    unittest.main()
