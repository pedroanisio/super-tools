# Releasing

`repo` is **vendored inside [super-tools](../../../README.md)** as `tools/repo/`
and run via the `bin/repo` launcher, which builds a release binary on first use.
There is no standalone release pipeline: no crates.io package, no `cargo-dist`
installers, no tagged GitHub release. "Shipping" a change means merging it into
super-tools; users get it the next time `bin/repo` rebuilds.

To build the binary directly:

```bash
cargo build --release --manifest-path tools/repo/Cargo.toml
```

## Versioning Policy

The crate version (`tools/repo/Cargo.toml`) still follows Semantic Versioning as
a compatibility signal. The public interface is:

- command names and flags
- machine-consumable output formats (`--json`)
- `.repo/` file formats
- `_docs/` scanning conventions
- plugin manifest (`plugin.toml`) and dispatch expectations

Bump **patch** for backward-compatible fixes, **minor** for backward-compatible
additions (new commands/flags/fields), and **major** for breaking changes to any
of the above. Record notable changes in [`../CHANGELOG.md`](../CHANGELOG.md).
