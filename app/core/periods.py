"""교시 번호 규칙. 정규는 1~MAX_PERIOD, 방과후는 8~11교시를 두 교시씩 묶어 쓴다 (명세 14장)."""

AFTERSCHOOL_BLOCKS = {1: (8, 9), 2: (10, 11)}  # 방과후1, 방과후2
AFTERSCHOOL_PERIODS = tuple(p for block in AFTERSCHOOL_BLOCKS.values() for p in block)
LAST_PERIOD = AFTERSCHOOL_PERIODS[-1]


def is_afterschool(period: int) -> bool:
    return period in AFTERSCHOOL_PERIODS


def block_of(period: int) -> int | None:
    """그 교시가 들어 있는 방과후 묶음 번호. 정규 교시면 None."""
    return next((n for n, periods in AFTERSCHOOL_BLOCKS.items() if period in periods), None)
