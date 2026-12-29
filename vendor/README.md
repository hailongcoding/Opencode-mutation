# vendor

Portable toolchain, used first by `..\Computer-Use.cmd` when present (otherwise the
launcher uses a pinned download in `.runtime\tools`, downloads the pinned
build, falls back to an older cached copy, and finally checks `PATH`).

| File | Origin |
| --- | --- |
| `opencode\opencode.exe` | OpenCode v2.5.1, official `opencode-windows-x64.zip` from <https://github.com/anomalyco/opencode/releases> — unmodified, MIT (`opencode\LICENSE`) |
| `uv\uv.exe` | uv 0.11.28, official `uv-x86_64-pc-windows-msvc.zip` from <https://github.com/astral-sh/uv/releases> — unmodified, MIT / Apache-2.0 (`uv\LICENSE-MIT`, `uv\LICENSE-APACHE`) |
| `opencode\opencode` | Linux OpenCode v2.5.1 (`opencode-linux-x64.tar.gz`, `opencode-linux-arm64.tar.gz`, or the `-musl` variant) - unmodified, MIT |
| `uv\uv` | Linux uv 0.11.28 (`uv-x86_64-unknown-linux-gnu.tar.gz` / `aarch64` / `musl`) - unmodified, MIT / Apache-2.0 |

Both are pinned. There is no refresh/update switch. To change them, edit
`$script:OpenCodeVersion` / `$script:UvVersion` in
`..\scripts\Start-ComputerUse.ps1` (and `OPENCODE_VERSION` / `UV_VERSION` in
`..\scripts\launcher_linux.py`), delete the corresponding files here, and run
`..\Computer-Use.cmd -PrepareVendor` (Windows) or
`..\Computer-Use.sh --prepare-vendor` (Linux) to fetch the new pinned pair.

Downloads are checked against the projects' published SHA-256 sums before use.
