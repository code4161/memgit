class Memgit < Formula
  include Language::Python::Virtualenv

  desc "One memory for Claude Code, Cursor and Codex on every machine, versioned"
  homepage "https://memgit.dev"
  url "https://files.pythonhosted.org/packages/29/c6/6fb49560b2d445512072b33ddddb9d0827b508dc0db4c4a1b7084c5f4beb/memgit-0.24.1.tar.gz"
  sha256 "2b4bec815eec38cf8f4efb4a41e5beacfabcf21497ac907560796e2d114edec4"
  license "MIT"

  depends_on "python@3.12"

  # The compiled wheels name themselves by @rpath, and have no room for a longer path.
  preserve_rpath

  def install
    # venv.pip_install passes --no-deps, which left memgit without click, rich or mcp:
    # it installed and then failed on every command. pip resolves them here instead.
    virtualenv_create(libexec, "python3.12", system_site_packages: false)
    system "python3.12", "-m", "pip", "--python=#{libexec}/bin/python", "install",
           "--disable-pip-version-check", "--no-cache-dir", buildpath
    bin.install_symlink libexec/"bin/memgit"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/memgit --version")
    assert_match "Usage:", shell_output("#{bin}/memgit --help")
    pipe_output("#{bin}/memgit init", "", 0) # no terminal, so it asks nothing
    hello = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",' \
            '"capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'
    assert_match '"serverInfo"', pipe_output("#{bin}/memgit serve", "#{hello}\n")
  end
end
