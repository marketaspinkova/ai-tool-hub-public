"""Compatibility entry point for local credential generation."""

from runpy import run_module


if __name__ == "__main__":
    run_module("ai_tool_hub.access", run_name="__main__")
