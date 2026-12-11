"""memgit cloud signup attribution (memgit-cloud PROTOCOL 4c): install channel, version,
an optional heard-from answer and MEMGIT_REF. No network."""
from memgit.cloud import attribution as at


def test_install_channel_from_the_package_path():
    assert at.install_channel("/Users/a/.memgit-npm-venv/lib/python3.12/site-packages/memgit") == "npm"
    assert at.install_channel("/Users/a/.local/pipx/venvs/memgit/lib/python3.12/site-packages/memgit") == "pipx"
    assert at.install_channel("/Users/a/.local/share/uv/tools/memgit/lib/python3.12/site-packages/memgit") == "uv"
    assert at.install_channel("/opt/homebrew/Cellar/memgit/0.20.0/libexec/lib/python3.13/site-packages") == "brew"
    assert at.install_channel("C:\\ProgramData\\chocolatey\\lib\\memgit") == "choco"
    assert at.install_channel("/usr/lib/python3.12/site-packages") == "pip"
    assert at.install_channel("/Users/a/src/memgit") == "source"


def test_collect_keeps_known_answers_and_the_ref(monkeypatch):
    monkeypatch.setenv("MEMGIT_REF", "guide-teams")
    a = at.collect("reddit")
    assert a["heard"] == "reddit" and a["ref"] == "guide-teams" and a["cli_version"] and a["install"]
    monkeypatch.delenv("MEMGIT_REF")
    assert "heard" not in at.collect("telepathy") and "ref" not in at.collect(None)


def test_an_invite_answers_the_question_without_asking():
    assert at.ask(None, "https://app.memgit.dev/join#x") == "teammate-invite"


def test_heard_keys_match_the_server_list():
    assert at.HEARD_KEYS == (
        "search", "ai-assistant", "github", "mcp-directory", "claude-plugin", "package-registry",
        "hacker-news", "reddit", "x", "linkedin", "youtube", "blog-or-newsletter",
        "friend-or-colleague", "teammate-invite", "other",
    )
