import re
from datetime import time


def parse_time_input(value: str) -> time:
    if not value or not value.strip():
        raise ValueError("Time cannot be empty.")

    text = value.strip().lower()

    # Normalize common expressions
    text = text.replace("’", "'")
    text = text.replace("o'clock", "")
    text = text.replace("oclock", "")
    text = text.replace("in the morning", "am")
    text = text.replace("in the afternoon", "pm")
    text = text.replace("in the evening", "pm")
    text = text.replace("in the night", "pm")

    text = re.sub(r"\s+", " ", text).strip()

    # 10 am / 10 pm
    match = re.fullmatch(r"(\d{1,2})\s*(am|pm)", text)

    if match:
        hour = int(match.group(1))
        period = match.group(2)

        if hour < 1 or hour > 12:
            raise ValueError("Invalid hour.")

        if period == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12

        return time(hour, 0)

    # 10:00 am / 10:00 pm
    # 10:00:00 am / 10:00:00 pm
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)",
        text
    )

    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or 0)
        period = match.group(4)

        if hour < 1 or hour > 12:
            raise ValueError("Invalid hour.")

        if minute > 59 or second > 59:
            raise ValueError("Invalid minute or second.")

        if period == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12

        return time(hour, minute, second)

    # 10:00 / 10:00:00 / 9:30
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})(?::(\d{2}))?",
        text
    )

    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or 0)

        if hour > 23 or minute > 59 or second > 59:
            raise ValueError("Invalid time.")

        return time(hour, minute, second)

    # 10 / 9
    match = re.fullmatch(r"(\d{1,2})", text)

    if match:
        hour = int(match.group(1))

        if hour > 23:
            raise ValueError("Invalid hour.")

        return time(hour, 0)

    raise ValueError(
        "Invalid time format. Please provide a time such as 10 AM or 10:00."
    )
