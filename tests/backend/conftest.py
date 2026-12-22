"""Explicit fixture plugins for backend concept tests."""

pytest_plugins = (
    "app.util.observability.tests.fixtures",
    "app.api.tests.fixtures",
    "app.ScriptingFiles.FullDataScript.roster_status.tests.fixtures",
    "app.ingestor.pipeline.tests.fixtures",
    "app.ScriptingFiles.FullDataScript.contracts.tests.fixtures",
)
