"""모델이 붙이는 꼬리표. 학습(ml/)과 실행(app/)이 같이 쓴다. 바꾸면 다시 학습해야 한다."""

INTENTS = ("substitute", "cancel", "room", "swap", "event", "other")


def bio(*names: str) -> tuple[str, ...]:
    """O + 낱말의 첫 글자(B-)와 나머지 글자(I-)"""
    return ("O", *(f"{head}-{name}" for name in names for head in "BI"))


SENTENCE_TAGS = bio("DATE", "PERIOD", "GROUP", "SUBJECT", "TEACHER", "NEW", "ROOM", "REASON")
CELL_TAGS = bio("DAY", "PERIOD", "GROUP", "SUBJECT", "TEACHER", "ROOM")
