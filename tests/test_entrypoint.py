import runpy


def test_python_module_serves_on_the_configured_address(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr("app.main.uvicorn.run", fake_run)
    monkeypatch.delenv("HOST", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("ALLOW_PUBLIC_BIND", raising=False)

    runpy.run_module("app", run_name="__main__")

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8000
    app = captured["app"]
    assert hasattr(app, "state")
    app.state.database.close()
