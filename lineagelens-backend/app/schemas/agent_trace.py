"""Agent Trace interchange format — cursor/agent-trace spec v0.1.0."""
from __future__ import annotations
from pydantic import BaseModel
SPEC_VERSION = "0.1.0"
SCHEMA_VERSION = "lineagelens-agent-trace/1"
class AgentTraceVcs(BaseModel):
    type: str
    revision: str
class AgentTraceTool(BaseModel):
    name: str | None = None
    version: str | None = None
class AgentTraceContributor(BaseModel):
    type: str
    model_id: str | None = None
class AgentTraceRelatedResource(BaseModel):
    type: str
    url: str
class AgentTraceRange(BaseModel):
    start_line: int
    end_line: int
    content_hash: str | None = None
    contributor: AgentTraceContributor | None = None
class AgentTraceConversation(BaseModel):
    url: str | None = None
    contributor: AgentTraceContributor | None = None
    ranges: list[AgentTraceRange]
    related: list[AgentTraceRelatedResource] | None = None
class AgentTraceFile(BaseModel):
    path: str
    conversations: list[AgentTraceConversation]
class AgentTraceDocument(BaseModel):
    """One Agent Trace document per the cursor/agent-trace spec v0.1.0."""
    version: str = SPEC_VERSION
    id: str
    timestamp: str
    vcs: AgentTraceVcs | None = None
    tool: AgentTraceTool | None = None
    files: list[AgentTraceFile]
    metadata: dict | None = None
AgentTraceRecord = AgentTraceDocument
