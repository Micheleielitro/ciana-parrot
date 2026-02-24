"""Gemini CLI bridge - browse projects/conversations and run Gemini CLI from Telegram."""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

from ...config import AppConfig
from ...events import (
    TextEvent,
    ThinkingEvent,
    ToolCallEvent,
    extract_tool_result_text,
    summarize_tool_input,
)
from ...store import JsonStore

logger = logging.getLogger(__name__)


@dataclass
class GeminiResponse:
    """Parsed response from Gemini CLI."""
    events: list = field(default_factory=list)
    error: str = ""


@dataclass
class ConversationInfo:
    session_id: str
    first_message: str
    timestamp: datetime
    message_count: int
    git_branch: str = ""


@dataclass
class ProjectInfo:
    encoded_name: str
    real_path: str
    display_name: str
    conversation_count: int
    last_activity: Optional[datetime] = None


@dataclass
class UserSession:
    mode: str = "ciana"
    active_project: Optional[str] = None
    active_project_path: Optional[str] = None
    active_session_id: Optional[str] = None


class GeminiBridge:
    """Manages Gemini CLI interactions, via host bridge."""

    def __init__(self, config: AppConfig):
        g = config.gemini_cli
        self._gemini_path = g.gemini_path
        self._projects_dir = Path(os.path.expanduser(g.projects_dir))
        self._timeout = g.timeout
        self._approval_mode = g.approval_mode
        self._bridge_url = g.bridge_url
        self._bridge_token = g.bridge_token
        self._store = JsonStore(g.state_file)
        self._user_states: dict[str, UserSession] = {}
        self._restore_states()

    def get_user_state(self, user_id: str) -> UserSession:
        if user_id not in self._user_states:
            self._user_states[user_id] = UserSession()
        return self._user_states[user_id]

    def is_gemini_mode(self, user_id: str) -> bool:
        state = self._user_states.get(user_id)
        return state is not None and state.mode == "gemini"

    def exit_mode(self, user_id: str) -> None:
        if user_id in self._user_states:
            self._user_states[user_id] = UserSession()
        self._store.delete(user_id)

    def list_projects(self) -> list[ProjectInfo]:
        """Scan ~/.gemini/projects/ and return project info."""
        if not self._projects_dir.exists():
            return []

        projects = []
        # Check both the project dir and any potential tmp projects
        search_dirs = [self._projects_dir]
        if (self._projects_dir.parent / "tmp").exists():
            search_dirs.append(self._projects_dir.parent / "tmp")

        p_map = {}
        for d in search_dirs:
            for p_dir in d.iterdir():
                if not p_dir.is_dir() or p_dir.name == "bin":
                    continue
                
                # Gemini chat files are usually in 'chats' or root of project dir
                chat_dir = p_dir / "chats" if (p_dir / "chats").exists() else p_dir
                json_files = sorted(chat_dir.glob("*.json"), 
                                   key=lambda f: f.stat().st_mtime, reverse=True)
                
                # Filter out system files
                json_files = [f for f in json_files if f.name not in ("logs.json", "settings.json", "state.json")]
                
                if not json_files:
                    if p_dir.name not in p_map:
                        p_map[p_dir.name] = ProjectInfo(p_dir.name, p_dir.name, p_dir.name, 0)
                    continue

                real_path = self._peek_cwd(json_files[0])
                display_name = Path(real_path).name if real_path else p_dir.name
                last_activity = datetime.fromtimestamp(
                    json_files[0].stat().st_mtime, tz=timezone.utc
                )

                if p_dir.name not in p_map or last_activity > (p_map[p_dir.name].last_activity or datetime.min.replace(tzinfo=timezone.utc)):
                    p_map[p_dir.name] = ProjectInfo(
                        encoded_name=p_dir.name,
                        real_path=real_path or p_dir.name,
                        display_name=display_name,
                        conversation_count=len(json_files),
                        last_activity=last_activity,
                    )

        res = [p for p in p_map.values() if not (len(p.encoded_name) > 30 and all(c in "0123456789abcdef" for c in p.encoded_name.lower()))]
        return sorted(res, key=lambda x: x.last_activity or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    def list_conversations(self, project_encoded: str) -> list[ConversationInfo]:
        """Parse JSON files for a project and return conversation metadata."""
        paths = [
            self._projects_dir / project_encoded,
            self._projects_dir / project_encoded / "chats",
            self._projects_dir.parent / "tmp" / project_encoded,
            self._projects_dir.parent / "tmp" / project_encoded / "chats"
        ]
        
        conversations = []
        seen = set()
        for p in paths:
            if not p.exists(): continue
            for f in p.glob("*.json"):
                if f.name in ("logs.json", "settings.json", "state.json"): continue
                info = self._parse_conversation(f)
                if info and info.session_id not in seen:
                    conversations.append(info)
                    seen.add(info.session_id)

        conversations.sort(key=lambda c: c.timestamp, reverse=True)
        return conversations

    def activate_session(self, user_id: str, project_encoded: str,
                         project_path: str, session_id: Optional[str] = None) -> None:
        """Set user into Gemini mode."""
        state = self.get_user_state(user_id)
        state.mode = "gemini"
        state.active_project = project_encoded
        state.active_project_path = project_path
        state.active_session_id = session_id
        self._persist_user(user_id)

    async def send_message(self, user_id: str, text: str) -> GeminiResponse:
        """Send a message to Gemini CLI via bridge."""
        state = self.get_user_state(user_id)
        cmd = [self._gemini_path, "--output-format", "stream-json"]
        if state.active_session_id:
            cmd.extend(["--resume", state.active_session_id])
        if self._approval_mode:
            cmd.extend(["--approval-mode", self._approval_mode])
        cmd.extend(["-p", text])

        cwd = state.active_project_path
        # Map Docker paths to real Host paths for Windows
        if cwd == "desktop" or (cwd and "tmp/desktop" in cwd):
            cwd = "C:\\Users\\Intel\\Desktop"
        elif cwd and "tmp/ciana-parrot-for-gemini" in cwd:
            cwd = "C:\\Users\\Intel\\Desktop\\ciana-parrot-for-gemini"
        elif cwd and cwd.startswith("/app/.gemini/tmp/"):
            project_name = cwd.split("/")[-1]
            cwd = f"C:\\Users\\Intel\\.gemini\\tmp\\{project_name}"
        
        headers = {"Authorization": f"Bearer {self._bridge_token}"} if self._bridge_token else {}

        try:
            async with httpx.AsyncClient(timeout=None) as client:
                resp = await client.post(
                    f"{self._bridge_url}/execute",
                    json={"cmd": cmd, "cwd": cwd, "timeout": self._timeout},
                    headers=headers,
                )
            if not resp.is_success:
                return GeminiResponse(error=f"Bridge error: {resp.status_code}")
            
            data = resp.json()
            stdout = data.get("stdout", "")
            return self._parse_gemini_json_response(stdout, prompt=text)
        except Exception as e:
            logger.exception("Gemini bridge request failed")
            return GeminiResponse(error=str(e))

    async def check_available(self) -> tuple[bool, str]:
        """Check if Gemini bridge is reachable."""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(f"{self._bridge_url}/health")
                if r.is_success:
                    return True, r.json().get("gemini", "OK")
            return False, "Err"
        except:
            return False, "Offline"

    def _parse_gemini_json_response(self, raw: str, prompt: str = "") -> GeminiResponse:
        """Robust NDJSON parser for Gemini CLI format matching gemini_zio_2.json."""
        events = []
        tools_map = {} # tool_id -> ToolCallEvent
        current_text_event = None

        if not raw:
            return GeminiResponse(events=[TextEvent(text="(no output)")])
        
        for line in raw.splitlines():
            line = line.strip()
            if not (line.startswith('{') and line.endswith('}')):
                continue
            try:
                obj = json.loads(line)
                m_type = obj.get("type", "")
                
                # 1. Assistant Text / Deltas
                if m_type == "message" and obj.get("role") == "assistant":
                    content = obj.get("content") or ""
                    if content:
                        if current_text_event:
                            current_text_event.text += content
                        else:
                            current_text_event = TextEvent(text=content)
                            events.append(current_text_event)
                
                # 2. Thinking
                elif m_type == "message" and obj.get("thoughts"):
                    thoughts = obj.get("thoughts")
                    txt = "\n".join(t.get("description", "") for t in thoughts) if isinstance(thoughts, list) else str(thoughts)
                    if txt:
                        events.append(ThinkingEvent(text=txt))
                
                # 3. Tool Use
                elif m_type == "tool_use":
                    current_text_event = None # Break text accumulation on tool use
                    t_name = obj.get("tool_name") or "tool"
                    t_id = obj.get("tool_id", "gm")
                    params = obj.get("parameters") or {}
                    summary = summarize_tool_input(t_name, params)
                    ev = ToolCallEvent(t_id, t_name, summary, "", False)
                    tools_map[t_id] = ev
                    events.append(ev)

                # 4. Tool Results
                elif m_type == "tool_result":
                    t_id = obj.get("tool_id", "gm")
                    output = obj.get("output") or ""
                    is_err = obj.get("status") == "error"
                    if t_id in tools_map:
                        tools_map[t_id].result_text = str(output)
                        tools_map[t_id].is_error = is_err
                    else:
                        events.append(ToolCallEvent(t_id, "result", "Completed", str(output), is_err))

            except:
                continue
        
        # Post-process: strip prompt echo from the very first text event if present
        if events and isinstance(events[0], TextEvent) and prompt:
            if events[0].text.startswith(prompt):
                events[0].text = events[0].text[len(prompt):].lstrip()
            
        return GeminiResponse(events=events if events else [TextEvent(text="(empty)")])

    def _peek_cwd(self, path: Path) -> str:
        try:
            with open(path) as f:
                data = json.load(f)
                return data.get("cwd") or ""
        except:
            return ""

    def _parse_conversation(self, path: Path) -> Optional[ConversationInfo]:
        try:
            with open(path) as f:
                data = json.load(f)
                messages = data.get("messages", [])
                first = next((m.get("content", "") for m in messages if m.get("type") == "user" or m.get("role") == "user"), "")
                if isinstance(first, list):
                    first = " ".join(b.get("text", "") for b in first if isinstance(b, dict))
                
                ts_str = data.get("startTime") or data.get("timestamp") or ""
                if ts_str:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                else:
                    ts = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                    
                return ConversationInfo(
                    session_id=data.get("sessionId", path.stem),
                    first_message=str(first)[:100],
                    timestamp=ts,
                    message_count=len(messages)
                )
        except:
            return None

    def _restore_states(self) -> None:
        for uid, s in self._store.all().items():
            self._user_states[uid] = UserSession(**s)

    def _persist_user(self, user_id: str) -> None:
        state = self._user_states.get(user_id)
        if state and state.mode == "gemini":
            self._store.set(user_id, vars(state))
