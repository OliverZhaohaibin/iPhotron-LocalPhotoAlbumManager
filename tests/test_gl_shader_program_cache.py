from unittest.mock import Mock

import pytest
from iPhoto.gui.ui.widgets import gl_shader_manager as module
from iPhoto.gui.shader_data import program_shader_source


@pytest.mark.parametrize("cache_link_succeeds", [True, False])
def test_cacheable_program_link_and_fresh_source_fallback(monkeypatch, cache_link_succeeds):
    cached, ordinary = Mock(), Mock()
    cached.link.return_value = cache_link_succeeds
    ordinary.link.return_value = True
    constructor = Mock(side_effect=[cached, ordinary])
    monkeypatch.setattr(module, "QOpenGLShaderProgram", constructor)
    monkeypatch.setattr(module, "cached_programs_enabled", lambda: True)
    manager = module.ShaderManager(Mock())
    result = manager._create_program("vertex", "fragment", "main")
    assert result is (cached if cache_link_succeeds else ordinary)
    assert cached.addCacheableShaderFromSourceCode.call_count == 2
    cached.addShaderFromSourceCode.assert_not_called()
    if not cache_link_succeeds:
        cached.removeAllShaders.assert_called_once()
        cached.deleteLater.assert_called_once()
        assert ordinary.addShaderFromSourceCode.call_count == 2


def test_both_compile_paths_keep_diagnostics_and_fail(monkeypatch, caplog):
    program = Mock()
    program.link.return_value = False
    program.log.return_value = "driver compiler diagnostic"
    monkeypatch.setattr(module, "QOpenGLShaderProgram", Mock(return_value=program))
    monkeypatch.setattr(module, "cached_programs_enabled", lambda: True)
    with pytest.raises(RuntimeError, match="main"):
        module.ShaderManager(Mock())._create_program("v", "f", "main")
    assert "driver compiler diagnostic" in caplog.text
    assert program.link.call_count == 2


def test_shader_namespace_only_affects_benchmark_process(monkeypatch):
    monkeypatch.setenv("IPHOTO_PREVIEW_SHADER_CACHE_NAMESPACE", "isolated-suite")
    monkeypatch.delenv("IPHOTO_PREVIEW_BENCHMARK_PLAN", raising=False)
    assert program_shader_source("source") == "source"
    monkeypatch.setenv("IPHOTO_PREVIEW_BENCHMARK_PLAN", "/isolated/plan.json")
    source = program_shader_source("source")
    assert source.startswith("source\n//") and source == program_shader_source("source")
    monkeypatch.setenv("IPHOTO_PREVIEW_SHADER_CACHE_NAMESPACE", "other-suite")
    assert program_shader_source("source") != source
