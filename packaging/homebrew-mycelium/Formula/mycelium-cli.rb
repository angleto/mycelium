class MyceliumCli < Formula
  include Language::Python::Virtualenv

  desc "Keyboard-first CLI for Mycelium (tasks, notes, time, calendar)"
  homepage "https://github.com/angleto/homebrew-mycelium"
  # NOTE: this file is a template. The url + sha256 below, and those of the
  # first resource, carry tag and digest placeholders, resolved at release
  # time by either:
  #   - ``bin/render-formula <tag> <cli sdist> <adapters sdist>`` (local smoke
  #     test), or
  #   - the ``mirror-homebrew-mycelium`` GitHub Actions workflow on every
  #     release tag push (canonical publication path).
  # Do not commit a real url/sha256 here; the workflow rewrites them
  # against the tag being released.
  #
  # The source is the CLI's sdist, published as an asset of the tap's own
  # release for the tag: only the CLI, uploaded once, readable whatever the
  # monorepo's visibility. bin/render-formula says why not the monorepo's
  # GitHub archive. There is no ``head``: a HEAD build would have to clone the
  # monorepo, which is exactly the dependency this source removes.
  url "https://github.com/angleto/homebrew-mycelium/releases/download/__TAG__/mycelium_cli-__TAG__.tar.gz"
  sha256 "__SHA256__"
  license "AGPL-3.0-or-later"

  depends_on "python@3.12"
  # ``pydantic-core`` is a Rust extension; brew installs python resources
  # with ``--no-binary :all:`` so we need a toolchain to build it from
  # source. ``rust`` is a build-only dep.
  depends_on "rust" => :build

  # Optional runtime dep used by ``mycelium note voice``. Homebrew formulae
  # cannot declare ``=> :optional`` for runtime since 2020; if the user
  # wants voice recording they ``brew install sox`` themselves. The CLI
  # prints a helpful hint when sox/ffmpeg is missing.

  # The package the CLI reads the agent harnesses with. It is a member of the
  # monorepo released with the CLI and is on no index, so its sdist is an asset
  # of the same release and its digest a placeholder as the CLI's is. poet does
  # not write this block: keep it when the ones below are regenerated.
  resource "agent-harness-adapters" do
    url "https://github.com/angleto/homebrew-mycelium/releases/download/__TAG__/agent_harness_adapters-__TAG__.tar.gz"
    sha256 "__ADAPTERS_SHA256__"
  end

  # Python resources. Regenerate when bumping deps:
  #   uv venv /tmp/poet-env --python 3.12
  #   VIRTUAL_ENV=/tmp/poet-env uv pip install homebrew-pypi-poet 'setuptools<81' \
  #     /path/to/mycelium/cli
  #   /tmp/poet-env/bin/poet --resources typer --also rich --also httpx \
  #     --also platformdirs --also tomli-w --also pydantic
  # then paste the blocks below.
  resource "annotated-doc" do
    url "https://files.pythonhosted.org/packages/57/ba/046ceea27344560984e26a590f90bc7f4a75b06701f653222458922b558c/annotated_doc-0.0.4.tar.gz"
    sha256 "fbcda96e87e9c92ad167c2e53839e57503ecfda18804ea28102353485033faa4"
  end

  resource "annotated-types" do
    url "https://files.pythonhosted.org/packages/ee/67/531ea369ba64dcff5ec9c3402f9f51bf748cec26dde048a2f973a4eea7f5/annotated_types-0.7.0.tar.gz"
    sha256 "aff07c09a53a08bc8cfccb9c85b05f1aa9a2a6f23728d790723543408344ce89"
  end

  resource "anyio" do
    url "https://files.pythonhosted.org/packages/19/14/2c5dd9f512b66549ae92767a9c7b330ae88e1932ca57876909410251fe13/anyio-4.13.0.tar.gz"
    sha256 "334b70e641fd2221c1505b3890c69882fe4a2df910cba14d97019b90b24439dc"
  end

  resource "certifi" do
    url "https://files.pythonhosted.org/packages/f3/ce/ee2ecad540810a79593028e88299baeae54d346cc7a0d94b6199988b89b1/certifi-2026.5.20.tar.gz"
    sha256 "69dea482ab64caa7b9f6aba1c6bf48bb6a5448d1c0f1b17ab42ad8c763a5344d"
  end

  resource "click" do
    url "https://files.pythonhosted.org/packages/9b/98/518d8e5081007684232226f475082b30087d0f585e8457db087298259f49/click-8.4.1.tar.gz"
    sha256 "918b5633eddf6b41c32d4f454bf0de810065c74e3f7dbf8ee5452f8be88d3e96"
  end

  resource "h11" do
    url "https://files.pythonhosted.org/packages/01/ee/02a2c011bdab74c6fb3c75474d40b3052059d95df7e73351460c8588d963/h11-0.16.0.tar.gz"
    sha256 "4e35b956cf45792e4caa5885e69fba00bdbc6ffafbfa020300e549b208ee5ff1"
  end

  resource "httpcore" do
    url "https://files.pythonhosted.org/packages/06/94/82699a10bca87a5556c9c59b5963f2d039dbd239f25bc2a63907a05a14cb/httpcore-1.0.9.tar.gz"
    sha256 "6e34463af53fd2ab5d807f399a9b45ea31c3dfa2276f15a2c3f00afff6e176e8"
  end

  resource "httpx" do
    url "https://files.pythonhosted.org/packages/b1/df/48c586a5fe32a0f01324ee087459e112ebb7224f646c0b5023f5e79e9956/httpx-0.28.1.tar.gz"
    sha256 "75e98c5f16b0f35b567856f597f06ff2270a374470a5c2392242528e3e3e42fc"
  end

  resource "idna" do
    url "https://files.pythonhosted.org/packages/1a/88/bcf9709822fe69d02c2a6a77956c98ce6ea8ca8767a9aadcedc7eb6a2390/idna-3.16.tar.gz"
    sha256 "d7a6da03db833450fca25d2358ac9ff06cd624577a4aea3a596d5c0f77b8e03d"
  end

  resource "markdown-it-py" do
    url "https://files.pythonhosted.org/packages/06/ff/7841249c247aa650a76b9ee4bbaeae59370dc8bfd2f6c01f3630c35eb134/markdown_it_py-4.2.0.tar.gz"
    sha256 "04a21681d6fbb623de53f6f364d352309d4094dd4194040a10fd51833e418d49"
  end

  resource "mdurl" do
    url "https://files.pythonhosted.org/packages/d6/54/cfe61301667036ec958cb99bd3efefba235e65cdeb9c84d24a8293ba1d90/mdurl-0.1.2.tar.gz"
    sha256 "bb413d29f5eea38f31dd4754dd7377d4465116fb207585f97bf925588687c1ba"
  end

  resource "platformdirs" do
    url "https://files.pythonhosted.org/packages/9f/4a/0883b8e3802965322523f0b200ecf33d31f10991d0401162f4b23c698b42/platformdirs-4.9.6.tar.gz"
    sha256 "3bfa75b0ad0db84096ae777218481852c0ebc6c727b3168c1b9e0118e458cf0a"
  end

  resource "pydantic" do
    url "https://files.pythonhosted.org/packages/18/a5/b60d21ac674192f8ab0ba4e9fd860690f9b4a6e51ca5df118733b487d8d6/pydantic-2.13.4.tar.gz"
    sha256 "c40756b57adaa8b1efeeced5c196f3f3b7c435f90e84ea7f443901bec8099ef6"
  end

  resource "pydantic_core" do
    url "https://files.pythonhosted.org/packages/9d/56/921726b776ace8d8f5db44c4ef961006580d91dc52b803c489fafd1aa249/pydantic_core-2.46.4.tar.gz"
    sha256 "62f875393d7f270851f20523dd2e29f082bcc82292d66db2b64ea71f64b6e1c1"
  end

  resource "Pygments" do
    url "https://files.pythonhosted.org/packages/c3/b2/bc9c9196916376152d655522fdcebac55e66de6603a76a02bca1b6414f6c/pygments-2.20.0.tar.gz"
    sha256 "6757cd03768053ff99f3039c1a36d6c0aa0b263438fcab17520b30a303a82b5f"
  end

  resource "rich" do
    url "https://files.pythonhosted.org/packages/c0/8f/0722ca900cc807c13a6a0c696dacf35430f72e0ec571c4275d2371fca3e9/rich-15.0.0.tar.gz"
    sha256 "edd07a4824c6b40189fb7ac9bc4c52536e9780fbbfbddf6f1e2502c31b068c36"
  end

  resource "shellingham" do
    url "https://files.pythonhosted.org/packages/58/15/8b3609fd3830ef7b27b655beb4b4e9c62313a4e8da8c676e142cc210d58e/shellingham-1.5.4.tar.gz"
    sha256 "8dbca0739d487e5bd35ab3ca4b36e11c4078f3a234bfce294b0a0291363404de"
  end

  resource "tomli-w" do
    url "https://files.pythonhosted.org/packages/19/75/241269d1da26b624c0d5e110e8149093c759b7a286138f4efd61a60e75fe/tomli_w-1.2.0.tar.gz"
    sha256 "2dd14fac5a47c27be9cd4c976af5a12d87fb1f0b4512f81d69cce3b35ae25021"
  end

  resource "typer" do
    url "https://files.pythonhosted.org/packages/e4/51/9aed62104cea109b820bbd6c14245af756112017d309da813ef107d42e7e/typer-0.25.1.tar.gz"
    sha256 "9616eb8853a09ffeabab1698952f33c6f29ffdbceb4eaeecf571880e8d7664cc"
  end

  resource "typing-extensions" do
    url "https://files.pythonhosted.org/packages/72/94/1a15dd82efb362ac84269196e94cf00f187f7ed21c242792a923cdb1c61f/typing_extensions-4.15.0.tar.gz"
    sha256 "0cea48d173cc12fa28ecabc3b837ea3cf6f38c6d1136f85cbaaf598984861466"
  end

  resource "typing-inspection" do
    url "https://files.pythonhosted.org/packages/55/e3/70399cb7dd41c10ac53367ae42139cf4b1ca5f36bb3dc6c9d33acdb43655/typing_inspection-0.4.2.tar.gz"
    sha256 "ba561c48a67c5958007083d386c3295464928b01faa735ab8547c5692e87f464"
  end

  def install
    # The sdist is the CLI project itself (pyproject.toml at its root), and its
    # PKG-INFO carries the version hatch-vcs read from the tag, so the build
    # needs no git metadata.
    virtualenv_install_with_resources
    # `mycelium completion <shell>`, not Typer's --show-completion: on zsh the
    # latter writes a script that completes nothing when autoloaded from
    # site-functions, which is where this puts it.
    generate_completions_from_executable(bin/"mycelium", "completion", shells: [:bash, :zsh, :fish])
  end

  def caveats
    <<~EOS
      Optional: install `sox` (or `ffmpeg`) to record voice notes:
        brew install sox

      First run:
        mycelium auth login --base-url https://mycelium.xeno.garden

      Neovim integration:
        https://github.com/angleto/mycelium-nvim
    EOS
  end

  test do
    assert_match "mycelium-cli #{version}", shell_output("#{bin}/mycelium --version")
    # ``mycelium auth status`` exits 1 without a credential; that itself
    # exercises argument parsing + error rendering.
    output = shell_output("#{bin}/mycelium auth status 2>&1", 1)
    assert_match "not logged in", output
    assert_match "loadautofunc", (zsh_completion/"_mycelium").read
  end
end
