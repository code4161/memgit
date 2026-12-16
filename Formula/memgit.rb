class Memgit < Formula
  include Language::Python::Virtualenv

  desc "One memory for Claude Code, Cursor and Codex on every machine, versioned"
  homepage "https://memgit.dev"
  url "https://files.pythonhosted.org/packages/source/m/memgit/memgit-0.22.1.tar.gz"
  sha256 "e402292af34078e903b48c8d1a7b80fa0a598ceba678d356855dd112100e23d9"
  license "MIT"

  depends_on "python@3.12"

  def install
    venv = virtualenv_create(libexec, "python3.12")
    venv.pip_install buildpath
    bin.install_symlink venv.root/"bin/memgit"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/memgit --version")
    assert_match "Usage:", shell_output("#{bin}/memgit --help")
  end
end
