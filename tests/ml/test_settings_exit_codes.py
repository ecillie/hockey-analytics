"""An invalid setting exits 2 naming the field for every ml command."""

from importlib import import_module

import pytest


@pytest.mark.unit
class TestInvalidLogLevel:
    @pytest.mark.parametrize(
        "module",
        (
            "ml.evaluation.gate",
            "ml.evaluation.evaluate_skater_model",
            "ml.training.train_skater_value",
            "ml.features.build_features",
            "ml.features.replacement_level",
            "ml.pipelines.run_pipeline",
            "ml.pipelines.load_player_stats",
            "ml.pipelines.load_salary_cap",
            "ml.pipelines.build_model_dataset",
        ),
    )
    def test_the_command_exits_2_and_names_the_field(self, module, monkeypatch, capsys):
        monkeypatch.setenv("LOG_LEVEL", "bogus")
        assert import_module(module).main(()) == 2
        assert "LOG_LEVEL" in capsys.readouterr().err
