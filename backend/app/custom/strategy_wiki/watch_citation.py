"""Check that a Douyin proposal quotes actionable transcript text."""

import re

_STAMP = r"(\d{2}):([0-5]\d)"
_RANGE = re.compile(rf"{_STAMP}\s*[-–—至]\s*{_STAMP}")
_SEGMENT = re.compile(rf"^{_STAMP}[ \t]+(\S.*)$", re.MULTILINE)
_SUBJECT = re.compile(r"股票|指数基金|仓位|建仓|加仓|减仓|成交|滑点|止损|止盈|回撤|均线|换手|量能|选股|估值|回测|止跌")
_ACTION = re.compile(r"达到|高于|低于|大于|不超过|超过|先|当|若|才|等到|缩小|扩大|控制|验证|比较|过滤|触发|分批|降低|提高|止损|退出")
_SENTENCE_END = re.compile(r"""[。！？.!?][”’"」』）)]*$""")


def cited_text(transcript: str, locator: str, *, complete: bool = False) -> str | None:
    bounds = _RANGE.fullmatch(locator.strip())
    segments = [(int(m) * 60 + int(s), line) for m, s, line in _SEGMENT.findall(transcript)]
    if bounds is None or not segments:
        return None
    sm, ss, em, es = map(int, bounds.groups())
    start, end = sm * 60 + ss, em * 60 + es
    if not start < end <= min(max(point for point, _ in segments) + 15, 900):
        return None
    indices = [index for index, (point, _) in enumerate(segments) if start <= point <= end]
    if not indices:
        return None
    if complete and (
        segments[0][0] != start
        or len(indices) != len(segments)
        or len(segments) != sum(bool(line.strip()) for line in transcript.splitlines())
    ):
        return None
    return "\n".join(segments[index][1] for index in indices)


def verifies_excerpt(citation: str, excerpt: str, claims: str) -> bool:
    source = " ".join(citation.split())
    return bool(
        source == " ".join(excerpt.split()) == " ".join(claims.split())
        and sum(char.isalnum() for char in source) >= 8
        and _SENTENCE_END.search(source)
        and _SUBJECT.search(source)
        and _ACTION.search(source)
    )
