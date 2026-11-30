"""Masking of personal data and secrets before text is stored, emailed or sent to the model."""
import re


def _long_number(match):
    # Phone, card and account numbers have at least nine digits; dates and amounts rarely do.
    return "[číslo]" if sum(c.isdigit() for c in match.group()) >= 9 else match.group()


def redact(text):
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]+", "[e-mail]", text)
    text = re.sub(r"(?:gsk_|sk-|postgres(?:ql)?://)\S+", "[skryto]", text, flags=re.I)
    text = re.sub(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,4})?\b", "[účet]", text)  # IBAN
    text = re.sub(r"\b\d{6}/\d{3,4}\b", "[rodné číslo]", text)
    text = re.sub(r"\b(?:\d{1,6}-)?\d{6,10}/\d{4}\b", "[účet]", text)  # Czech account number/bank code
    return re.sub(r"(?<![\w/])\+?\d[\d \-]{7,}\d(?![\w/])", _long_number, text)
