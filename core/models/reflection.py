from pydantic import BaseModel, Field
from datetime import datetime, timezone
from typing import List, Optional


class ReflectionOutput(BaseModel):
    """Reflection output — deserialized from LLM JSON response"""

    key_insights: List[str] = Field(
        default_factory=list, max_length=64,
        description="Key insights distilled from episodic records",
    )
    user_preferences: List[str] = Field(
        default_factory=list,
        description="User coding style / tool preferences, format: key=value",
    )
    procedural_rules: List[str] = Field(
        default_factory=list,
        description="Executable procedural rules — if-then refactor patterns",
    )
    new_knowledge: List[str] = Field(
        default_factory=list,
        description="Abstract domain or project-specific knowledge",
    )
    importance_scores: dict = Field(
        default_factory=dict,
        description="Importance scores 0-1 for each memory category",
    )
    forget_suggestions: List[str] = Field(
        default_factory=list,
        description="Old memories suggested for weight decay",
    )
    # Recuris absorption #1 (component-attributed reflection): which memory
    # component the reflection attributes its findings to, and whether the
    # failure is a knowledge gap or a missed invocation. Empty string means
    # "not attributed" (backward compatible with older LLM outputs).
    primary_owner: str = Field(
        default="",
        description="Memory component this reflection attributes its findings to: "
                    "knowledge|experience|task|context|user|research|none",
    )
    failure_type: str = Field(
        default="",
        description="Failure kind: knowledge_gap|invocation_miss|none",
    )
    confidence: float = Field(0.7, ge=0, le=1)
    # v1.3.2 (Phase 0): retrieval-trace consumption + gate observability.
    # Defaults keep older/native outputs valid; consumers can inspect what
    # traces informed the reflection and what admission gate decided.
    trace_used: bool = Field(
        default=False,
        description="Whether persisted retrieval traces informed this reflection",
    )
    retrieval_traces: List[dict] = Field(
        default_factory=list,
        description="Compact retrieval traces attached to the reflected records",
    )
    gate: dict = Field(
        default_factory=dict,
        description="Admission gate verdict/observability payload",
    )


class ReflectionRecord(BaseModel):
    """Persisted reflection record"""

    id: str
    user_id: str
    platform: str
    source_episodic_ids: List[str]
    reflection: ReflectionOutput
    meta: dict = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))