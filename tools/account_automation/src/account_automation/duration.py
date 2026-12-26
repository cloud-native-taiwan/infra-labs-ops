from dateutil.relativedelta import relativedelta


DURATION_MAP: dict[str, relativedelta] = {
    "兩週": relativedelta(days=14),
    "一個月": relativedelta(months=1),
    "三個月": relativedelta(months=3),
    "六個月": relativedelta(months=6),
}


def parse_duration(raw: str) -> relativedelta:
    normalized = raw.strip()
    try:
        return DURATION_MAP[normalized]
    except KeyError as exc:
        raise ValueError(f"Unknown duration: {raw}") from exc
