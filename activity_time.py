from datetime import datetime, timedelta, timezone


CHINA_TIME = timezone(timedelta(hours=8))


def event_time(value, fallback):
    """Format a Unix timestamp in seconds or milliseconds in UTC+8."""
    try:
        value = int(value)
        if value >= 100_000_000_000:
            value /= 1000
        if not 946684800 <= value < 4102444800:
            value = fallback
    except (TypeError, ValueError, OverflowError):
        value = fallback
    return datetime.fromtimestamp(value, CHINA_TIME).strftime('%Y-%m-%d %H:%M:%S')
