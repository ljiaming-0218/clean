"""Clean one rendered documentation page and publish it into the Fly_Agent knowledge base."""

__all__ = ["IngestError"]


class IngestError(Exception):
    """An actionable failure that is safe to print in the CLI."""
