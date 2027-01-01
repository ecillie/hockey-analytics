"""External output directories for source and wheel installations."""

from pathlib import Path


def resolve_artifact_directory(configured: Path | None, relative: Path) -> Path:
    if configured:
        return configured
    source_project = Path(__file__).resolve().parents[2]
    if source_project.joinpath("pyproject.toml").is_file():
        return source_project.joinpath(relative)
    return Path.cwd().joinpath("ml", relative)


artifact_directory = resolve_artifact_directory
