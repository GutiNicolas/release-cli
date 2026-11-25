# Spike: Windows GUI exe cross-compiled on macOS

Task [T-01](tasks/T-01.md). Findings only; T-04 implements what is proven here.

**Status:** path A (`x86_64-pc-windows-msvc` with `cargo-xwin`) builds a PE32+ GUI exe. The check on a real Windows
PC is pending (see "Result per path"). Path B was not needed so far.

## Host and tools

| Item | Value |
|---|---|
| Host | macOS 27.2.1, arm64 (Apple Silicon) |
| `rustc -V` | `rustc 1.100.0 (0ef1bc386 2026-11-09)` |
| `cargo -V` | `cargo 1.100.0 (3acc79c0c 2026-11-05)` |
| rustup | 1.29.3, installed with Homebrew (`/opt/homebrew/bin/rustup`), toolchain `stable-aarch64-apple-darwin` |
| cargo-xwin | 0.24.1 (`cargo-xwin-xwin 0.24.1`), uses the `xwin` crate 0.10.0 as a library |
| eframe / egui | 0.37.0 (`default-features = false, features = ["glow", "default_fonts"]`) |
| mingw-w64 | 14.0.0_3 (already installed from Homebrew, not used by path A) |
| System `clang` | Apple clang 21.0.0 (no `clang-cl`, no `lld-link` on PATH; neither was needed, see below) |

## Install commands that were run

`cargo` and `rustc` are **not on PATH** on this Mac: `~/.cargo/bin` did not exist and the Homebrew rustup only puts its
proxies in `/opt/homebrew/opt/rustup/bin`. The toolchain binaries live in
`~/.rustup/toolchains/stable-aarch64-apple-darwin/bin`. Every command below ran with:

```bash
export PATH="$HOME/.rustup/toolchains/stable-aarch64-apple-darwin/bin:$HOME/.cargo/bin:$PATH"
```

1. `rustup target add x86_64-pc-windows-msvc x86_64-pc-windows-gnu` was **not run**: `rustup show` already listed
   `x86_64-pc-windows-msvc` and `x86_64-pc-windows-gnu` as installed targets (done before this task). T-04 must
   still check for the target with `rustup target list --installed` and tell the user to run
   `rustup target add <triple>` when it is missing.
2. `cargo install --locked cargo-xwin` (about 2 minutes, installs `~/.cargo/bin/cargo-xwin`).
3. `cargo new --bin acme-window --edition 2024`, then edited as described below, then `cargo generate-lockfile`.

Nothing else was installed. No `brew install` was needed for path A.

## The throwaway app

Built outside the repo (scratchpad). `Cargo.toml`:

```toml
[package]
name = "acme-window"
version = "0.1.0"
edition = "2024"

[dependencies]
eframe = { version = "0.37.0", default-features = false, features = ["glow", "default_fonts"] }
```

`src/main.rs` (eframe 0.37 renamed the `App::update` entry point to `App::ui`; code written for older eframe fails
with `method update is not a member of trait eframe::App`):

```rust
#![windows_subsystem = "windows"]

use eframe::egui;

fn main() -> eframe::Result {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default().with_inner_size([320.0, 120.0]),
        ..Default::default()
    };
    eframe::run_native("acme-window", options, Box::new(|_cc| Ok(Box::new(App))))
}

struct App;

impl eframe::App for App {
    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        ui.label(format!("acme-window v{}", env!("CARGO_PKG_VERSION")));
    }
}
```

`Cargo.lock` was generated and kept (223 packages), so `--locked` works.

## Path A: msvc with cargo-xwin

Build command, run in the app directory:

```bash
cargo xwin build --release --locked --target x86_64-pc-windows-msvc
```

- Exit 0. Output `target/x86_64-pc-windows-msvc/release/acme-window.exe`.
- `file`: `PE32+ executable (GUI) x86-64, for MS Windows`.
- Size: 5,863,424 bytes (5.6 MB). A clean build takes about 20 s once the SDK is cached (after the first run).
- No Windows linker or `clang-cl` was needed: the dependency tree of eframe with `glow` has no C code on this target,
  and Rust links `x86_64-pc-windows-msvc` with its bundled `rust-lld`. A crate with C sources (`cc` crate) would need
  `clang-cl` (cargo-xwin's default `--cross-compiler`, env `XWIN_CROSS_COMPILER`); this spike does not cover that.

### Licence step and first-run download

- cargo-xwin has **no licence prompt and no accept flag**. Its README states: "By using this software you are
  consented to accept the license at https://go.microsoft.com/fwlink/?LinkId=2086102". The first `cargo xwin build`
  silently downloads the Microsoft CRT and Windows SDK. (The standalone `xwin` tool does prompt, and has
  `--accept-license` / `XWIN_ACCEPT_LICENSE`; cargo-xwin does not use that path.)
- In this spike the user was asked first and accepted the licence themselves in chat before the first build ran.
- Cache: `~/Library/Caches/cargo-xwin` (1.1 GB after the first build, subdirectory `xwin` with `crt`, `sdk`, `DONE`).
  Later builds reuse it and need no network for the SDK.
- Defaults that matter: `--xwin-arch` is `x86_64 aarch64`, `--xwin-version` 17. Env vars `XWIN_ARCH`,
  `XWIN_VERSION`, `XWIN_CACHE_DIR` and others are read from the environment, so none is required.

### Reproducibility

A second build of the same commit gives a **different sha256**. Three clean builds (`cargo clean` before each) of the
same source, path and lockfile:

```
257d1a97060f06eab5b9de0736be5dce2492dde064d1084973b91bfaa1eeee6e   build 1 (the exe given to the user)
c3c7c540b5204924d4124349e1ffaa6153033e389597974b74873a651b12c3ba   build 2
c0602536289e8b180e89ec739c924843ca3f3b1442ed9c776d05301491e0c349   build 3
```

Same size; build 1 vs 2 differ in 10 bytes: the PE header `TimeDateStamp` and the debug directory (its timestamp and
the `RSDS` PDB GUID that lld writes). Setting `RUSTFLAGS="-C link-arg=/Brepro"` did **not** make it reproducible
(two builds, `f0de05c5…` and `77edf8e1…`, 20 bytes differ), and I did not dig further. Consequence for T-04: do not
promise a stable sha256 for the Windows `.exe` or for a `.zip` that contains it. The `.zip` itself can still be built
with fixed timestamps; only the embedded exe varies. A `checksums` file written after the build stays correct for that
build.

### Result per path

| Path | Build | Window check on a real Windows PC |
|---|---|---|
| A: `x86_64-pc-windows-msvc` + cargo-xwin | passes (above) | PENDING: the user has not run it yet |
| B: `x86_64-pc-windows-gnu` + mingw-w64 | not tried | not tried |

Wine was not used as evidence (glow needs OpenGL; rejected in the task).

## What T-04's toolchain checks must look for

For an msvc triple off Windows (`x86_64-pc-windows-msvc`, `aarch64-pc-windows-msvc`):

1. `cargo` on PATH (or resolvable). Here it is not on PATH by default: the message should say so and mention
   `~/.cargo/bin` and the rustup proxies.
2. The target in `rustup target list --installed`; fix: `rustup target add <triple>`.
3. The `cargo-xwin` binary (found as `cargo xwin --version`; fix: `cargo install --locked cargo-xwin`).
4. Licence: cargo-xwin downloads the Microsoft CRT and Windows SDK (about 1.1 GB, cached in
   `~/Library/Caches/cargo-xwin`) on its first build and treats use as acceptance of the Microsoft licence. T-04
   must never pass anything on the user's behalf; it should say that the first build downloads the SDK under that
   licence and let the user run `cargo xwin` once themselves, or confirm before the first build.
5. No other env var is required. No linker setting in `.cargo/config.toml` is needed.

Build command to use: `cargo xwin build --release --locked --target <triple>` (same flags as a native build).

For `x86_64-pc-windows-gnu` (path B, **unproven**): `x86_64-w64-mingw32-gcc` on PATH (Homebrew `mingw-w64`) and the
`x86_64-pc-windows-gnu` rustup target; build `cargo build --release --locked --target x86_64-pc-windows-gnu`. The
linker for gnu is not configured by default on macOS and would need
`CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER=x86_64-w64-mingw32-gcc` or a `.cargo/config.toml` entry; not verified here.
