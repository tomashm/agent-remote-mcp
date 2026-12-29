"""Local evidence for the coordinator. Only fixed labels can leave this module."""

import re
from datetime import datetime

# Labels describe what the reply mentions, not independently verified changes.
TOPICS = {
    "edits": r"edited|updated|changed|modified|implemented|fixed|endret|oppdatert|fikset|implementert",
    "tests passed": r"tests? (?:all )?passed|all tests green|tester besto|tester bestått|testene (?:er grønne|besto)",
    "tests failed": r"tests? (?:failed|failing)|failing tests?|tester feilet|testene feilet",
    "tests": r"tests?|testing|tested|testet|tester|testene|pytest",
    "authentication": r"auth|authentication|oauth|login|innlogging",
    "database": r"database|sql|sqlite|migrations?|migrering\w*",
    "notifications": r"notifications?|alerts?|pushvars\w*|varsl\w*|varsel",
    "delivery": r"delivery|inbox|receipts?|levering\w*|innboks\w*|kvittering\w*",
    "coordinator": r"coordinator|chief|stabssjef\w*",
    "configuration": r"config\w*|settings|konfig\w*|innstilling\w*",
    "terminal": r"cmux|herdr|terminal\w*",
    "API": r"api|endpoints?|endepunkt\w*|mcp",
    "interface": r"ui|frontend|layout|grensesnitt\w*",
    "documentation": r"docs|readme|documentation|dokumentasjon\w*",
    "deployment": r"deploy\w*|rollout|rolled out|rullet ut|utrulling\w*|production|produksjon",
    "version control": r"commit\w*|pushed|pushet|merge\w*|rebase",
    "blocker": r"blocked|stuck|conflict\w*|blokkert|konflikt\w*|står fast",
}
PRIVATE = re.compile(
    r"(?i)\b(?:privat\w*|confidential|konfidensiel\w*|secret\w*|password\w*|passord\w*|"
    r"token\w*|bearer|credentials?|api[_ -]?key|fork(?:ed|svar)?)\b"
)
FILE = re.compile(r"(?<![\w./-])(?:[\w.-]+/)*[\w.-]+\.[a-zA-Z][a-zA-Z0-9]{0,9}\b")


def summarize(report: dict, created: float) -> tuple[str, set[str]]:
    if (
        report.get("state") != "idle"
        or report.get("one_shot")
        or report.get("private")
        or report.get("route") == "fork"
        or not report.get("replies")
    ):
        return "", set()
    reply = report["replies"][-1]
    if reply.get("source") is not None or reply.get("private") or reply.get("truncated"):
        return "", set()
    if reply.get("time"):
        at = datetime.fromisoformat(reply["time"]).timestamp()
        if not -2 <= created - at <= 120:
            return "", set()
    text = " ".join(reply["text"].split())
    if PRIVATE.search(text):
        return "", set()
    labels = [
        name
        for name, pattern in TOPICS.items()
        if re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE)
    ]
    if "tests" in labels and ("tests passed" in labels or "tests failed" in labels):
        labels.remove("tests")
    # Keep only local comparison keys. File names must never enter a prompt or the log.
    files = (
        {m.group() for m in FILE.finditer(text) if "/" in m.group()} if "edits" in labels else set()
    )
    return ", ".join(labels[:6]), files
