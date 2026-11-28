"""외부(Claude, Discord)로 보내기 전에 민감한 값을 가린다.

규칙 구성은 팀 프로젝트(SlotLock)의 monitoring/aiops/redact.py를 참고했다.
"""
import re

_RULES = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"), "[REDACTED_KEY]"),
    (re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\S+"), "[REDACTED_WEBHOOK]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/\-]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:\s/]+:)[^@\s]+@"), r"\1[REDACTED]@"),
    (
        re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|authorization)([\"']?\s*[:=]\s*[\"']?)[^\s\"',;&}]+"),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "[IP]"),
    (re.compile(r"\b[A-Za-z0-9+/_\-]{40,}={0,2}"), "[REDACTED_LONG]"),
]


def redact(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text
