"""Render the sum of a delimited integer list."""

from app.parser import parse_numbers


def render_total(text, separator=","):
    return str(sum(parse_numbers(text)))

