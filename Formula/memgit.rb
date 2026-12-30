class Memgit < Formula
  include Language::Python::Virtualenv

  desc "One memory for Claude Code, Cursor and Codex on every machine, versioned"
  homepage "https://memgit.dev"
  url "https://files.pythonhosted.org/packages/source/m/memgit/memgit-0.24.0.tar.gz"
  sha256 "01e2f584d79851093fc32b3a9040a0602a6d68d820c9d5075b7e7ec679236d0d"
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
