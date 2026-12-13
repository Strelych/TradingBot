import server


def test_panel_auth(tmp_path, monkeypatch):
    header = server.credential(tmp_path)
    assert header == server.credential(tmp_path)
    assert (tmp_path / ".panel-password").stat().st_mode & 0o077 == 0
    monkeypatch.setattr(server, "state", server.BotState())
    server.state.auth = header
    assert server.authorized({"authorization": header})
    assert not server.authorized({})
    assert not server.same_origin({"host": "panel", "origin": "https://other"})
