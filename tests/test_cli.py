"""Tests for the `animeverse` command: start-up failures give exit code 2."""

import dataclasses

import pytest
from mcp.server.mcpserver import MCPServer

from animeverse.config.settings import ConfigError
from animeverse.entrypoints import cli


def test_missing_settings_give_exit_code_2(monkeypatch, caplog):
    def missing():
        raise ConfigError("Missing required setting POSTGRES_PASSWORD.")

    monkeypatch.setattr(cli, "load_database_settings", missing)

    assert cli.main(["import"]) == 2
    assert "POSTGRES_PASSWORD" in caplog.text


def test_unreachable_database_gives_exit_code_2(test_db_settings, caplog):
    unreachable = dataclasses.replace(test_db_settings, port=1)  # nothing listens on port 1

    assert cli.run_import(unreachable) == 2
    assert "Cannot connect to the database" in caplog.text


def test_mcp_wires_the_server_to_the_database_and_runs_it(test_db_settings, monkeypatch):
    ran = []
    monkeypatch.setattr(MCPServer, "run", lambda self: ran.append(self.name))

    assert cli.run_mcp(test_db_settings) == 0
    assert ran == ["animeverse"]


def test_a_command_is_required():
    with pytest.raises(SystemExit):
        cli.main([])


def test_migrate_with_unreachable_database_gives_exit_code_2(test_db_settings, caplog):
    unreachable = dataclasses.replace(test_db_settings, port=1)

    assert cli.run_migrate(unreachable) == 2
    assert "Cannot connect to the database" in caplog.text


def test_serve_without_the_contract_file_gives_exit_code_2(test_db_settings, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("OPENAPI_PATH", str(tmp_path / "missing.yaml"))

    assert cli.run_serve(test_db_settings, port=0, open_browser=False) == 2
    assert "API contract was not found" in caplog.text
