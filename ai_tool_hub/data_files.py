"""Reading the files in ai_tool_hub/data: texts the app works with that are not code. catalog/
holds the sample catalog, prompts/ the model's instructions, questions/ the example questions
answered without the model, and vocabulary/ the synonyms and labels used to read text."""
import json
from pathlib import Path

DATA_DIR = Path(__file__).with_name("data")


def read_tsv(name):
    """Lines of a tab-separated file as (first cell, other cells); empty and '#' lines are skipped."""
    entries = []
    for line in (DATA_DIR / name).read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.split("\t") if cell.strip()]
        if cells and not cells[0].startswith("#"):
            entries.append((cells[0], cells[1:]))
    return entries


def read_text(name):
    return (DATA_DIR / name).read_text(encoding="utf-8")


def read_json(name):
    return json.loads(read_text(name))
