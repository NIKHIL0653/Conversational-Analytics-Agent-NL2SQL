"""
Pydantic v2 Structured Output Schemas
---------------------------------------
These schemas are passed directly to Gemini via
  llm.with_structured_output(Schema)

LangChain's with_structured_output() uses the JSON schema derived from the
Pydantic model to instruct Gemini to return structured JSON that is
automatically parsed back into the Pydantic object — no manual JSON parsing.

Three schemas map to the three agent stages:
  1. IntentAssessment  — Stage 1: Is the question clear or ambiguous?
  2. SQLPlan           — Stage 2: What SQL should we run?
  3. ExecutiveReport   — Stage 3: What insight report do we return?
"""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field

# ── Stage 1: Intent Assessment ───────────────────────────────────────────────

class IntentStatus(str, Enum):
    CLEAR = "clear"
    AMBIGUOUS = "ambiguous"
    OUT_OF_SCOPE = "out_of_scope"
    CONVERSATIONAL = "conversational"


class IntentAssessment(BaseModel):
    """
    Returned by the assess_intent node.
    Tells the router which edge to take next.
    """
    status: IntentStatus = Field(
        description=(
            "'clear' if the question maps unambiguously to a SQL query, "
            "'ambiguous' if the question is missing specifics (time range, metric, dimension), "
            "'out_of_scope' if the question cannot be answered from the banking schema."
        )
    )
    reasoning: str = Field(
        description="One-sentence explanation of the intent classification."
    )
    clarifying_questions: list[str] = Field(
        default_factory=list,
        description=(
            "Targeted questions to ask the user when status='ambiguous'. "
            "Max 3, each one specific and actionable."
        ),
    )
    suggested_options: list[str] = Field(
        default_factory=list,
        description=(
            "Quick-reply chip options the UI can display to the user to speed up clarification. "
            "E.g. ['Last 30 days', 'Last quarter', 'YTD 2025']"
        ),
    )
    out_of_scope_message: str = Field(
        default="",
        description="Polite explanation when status='out_of_scope'.",
    )


# ── Stage 2: SQL Generation ──────────────────────────────────────────────────

class SQLPlan(BaseModel):
    """
    Returned by the generate_sql node.
    Contains the SQL to validate and execute.
    """
    sql: str = Field(
        description=(
            "Complete, executable SQL SELECT statement.  "
            "Must only use tables and columns from the provided schema context. "
            "Always include a LIMIT clause."
        )
    )
    explanation: str = Field(
        description="Plain-English explanation of what this SQL computes (1-3 sentences)."
    )
    tables_used: list[str] = Field(
        description="List of table names referenced in the SQL."
    )
    assumptions: list[str] = Field(
        default_factory=list,
        description="Any assumptions made to resolve ambiguity (e.g., 'Assumed 2025 as the year').",
    )


class QueryDecision(BaseModel):
    """
    Combined Stage 1 + Stage 2 structured output.
    Classifies intent AND produces the SQLPlan in a single LLM call when clear.
    """
    status: IntentStatus = Field(
        description=(
            "'clear' if the question can be answered with SQL right now (even if no date "
            "filter was given — default to all-time data), 'ambiguous' ONLY if the core "
            "metric or entity is genuinely unclear, 'out_of_scope' if unrelated to banking."
        )
    )
    reasoning: str = Field(
        description="One-sentence explanation of the intent classification."
    )
    clarifying_questions: list[str] = Field(
        default_factory=list,
        description="Up to 3 targeted clarifying questions when status='ambiguous'.",
    )
    suggested_options: list[str] = Field(
        default_factory=list,
        description="Quick-reply chip options when status='ambiguous'.",
    )
    out_of_scope_message: str = Field(
        default="",
        description="Polite explanation when status='out_of_scope'.",
    )
    sql_plan: SQLPlan | None = Field(
        default=None,
        description="Required when status='clear'. Must be null otherwise.",
    )


# ── Stage 3: Executive Report ─────────────────────────────────────────────────

class ChartType(str, Enum):
    BAR = "bar"
    LINE = "line"
    PIE = "pie"
    NONE = "none"


class ChartSpec(BaseModel):
    """Declarative chart specification for the Streamlit frontend."""
    chart_type: ChartType = Field(description="Chart type to render.")
    x_col: str = Field(default="", description="Column name for the X axis (or labels for pie).")
    y_col: str = Field(default="", description="Column name for the Y axis (or values for pie).")
    title: str = Field(default="", description="Chart title.")


class KeyMetric(BaseModel):
    """A single KPI card shown at the top of the Executive Report."""
    label: str = Field(description="Short metric name, e.g. 'Delinquency Rate'.")
    value: str = Field(description="Formatted metric value, e.g. '12.4%' or '$2.3M'.")
    delta: str = Field(
        default="",
        description="Optional change indicator, e.g. '+1.2 pp vs last quarter'.",
    )


class ExecutiveReport(BaseModel):
    """
    Returned by the synthesize_report node.
    Drives the entire Streamlit Executive Report Card UI.
    """
    headline: str = Field(
        description="One-line executive summary of the finding, e.g. "
                    "'Loan delinquency rose to 12.4% in Q3 2025, led by the South region.'"
    )
    summary: str = Field(
        description="2-4 sentence narrative analysis of the data for a non-technical audience."
    )
    key_metrics: list[KeyMetric] = Field(
        default_factory=list,
        description="2-5 KPI cards to display prominently.",
    )
    chart_spec: ChartSpec = Field(
        description="Specification for the chart to render from the query result data."
    )
    follow_up_questions: list[str] = Field(
        default_factory=list,
        description="2-3 natural follow-up questions the user might want to ask next.",
    )
    sql_explanation: str = Field(
        default="",
        description="Plain-English description of the SQL that was executed.",
    )
