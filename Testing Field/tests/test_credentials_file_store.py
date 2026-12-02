"""The private key file that replaces the OS credential store inside the Docker image."""
import os
import stat

from meeting_copilot import credentials


def test_key_file_saves_reads_scopes_and_deletes(tmp_path, monkeypatch):
    path = tmp_path / 'secrets' / 'api-keys.json'
    monkeypatch.setenv('MEETING_COPILOT_KEY_FILE', str(path))
    monkeypatch.delenv('MEETING_COPILOT_KEYRING', raising=False)
    monkeypatch.delenv('MEETING_COPILOT_API_KEY', raising=False)
    monkeypatch.setattr(credentials, '_found', {})

    assert credentials.store_available() and credentials.store_kind() == 'file'
    assert credentials.save_key('MEETING_COPILOT_API_KEY', 'sk-test-1234', 'api.deepseek.com')
    assert credentials.api_key('MEETING_COPILOT_API_KEY', 'api.deepseek.com') == 'sk-test-1234'
    # A key belongs to one host: another provider never receives it.
    assert credentials.api_key('MEETING_COPILOT_API_KEY', 'api.openai.com') is None
    if os.name != 'nt':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    # The environment variable still wins, as on the desktop.
    monkeypatch.setenv('MEETING_COPILOT_API_KEY', 'sk-from-env-5678')
    assert credentials.api_key('MEETING_COPILOT_API_KEY', 'api.deepseek.com') == 'sk-from-env-5678'
    monkeypatch.delenv('MEETING_COPILOT_API_KEY')

    assert credentials.delete_key('MEETING_COPILOT_API_KEY', 'api.deepseek.com')
    assert credentials.stored_key('MEETING_COPILOT_API_KEY', 'api.deepseek.com') is None
    assert 'sk-test-1234' not in path.read_text(encoding='utf-8')


def test_relative_key_file_and_disabled_store_are_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv('MEETING_COPILOT_KEY_FILE', 'relative/keys.json')
    monkeypatch.setenv('MEETING_COPILOT_KEYRING', '0')
    assert credentials.store_kind() is None
    monkeypatch.delenv('MEETING_COPILOT_KEYRING')
    assert credentials.store_kind() in (None, 'os')
