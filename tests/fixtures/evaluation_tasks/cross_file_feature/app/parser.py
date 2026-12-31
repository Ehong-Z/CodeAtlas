"""Parse a comma-separated integer list."""


def parse_numbers(text, separator=","):
    return [int(part.strip()) for part in text.split(",")]

