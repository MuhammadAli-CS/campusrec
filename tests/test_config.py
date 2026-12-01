from campusrec import config


def test_load_dotenv(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment\nCR_TEST_A=one\nCR_TEST_B = "two words"\nCR_TEST_C=from-file\nCR_TEST_D=\nnot a setting\n')
    monkeypatch.delenv("CR_TEST_D", raising=False)
    monkeypatch.delenv("CR_TEST_A", raising=False)
    monkeypatch.delenv("CR_TEST_B", raising=False)
    monkeypatch.setenv("CR_TEST_C", "from-env")
    config.load_dotenv(env)
    import os
    assert os.environ["CR_TEST_A"] == "one"
    assert os.environ["CR_TEST_B"] == "two words"
    assert os.environ["CR_TEST_C"] == "from-env"  # real environment wins
    assert "CR_TEST_D" not in os.environ          # blank means unset
    for k in ("CR_TEST_A", "CR_TEST_B"):
        monkeypatch.delenv(k)
