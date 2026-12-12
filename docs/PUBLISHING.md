# Publishing to the MCP registry

`server.json` in the repository root is the entry. It is validated against the
published schema; check it after editing:

```bash
python3 -c "import json,jsonschema,urllib.request as u; \
  jsonschema.validate(json.load(open('server.json')), \
  json.load(u.urlopen('https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json'))); \
  print('ok')"
```

Two things about it are easy to get wrong and expensive to get wrong.

**The PyPI package is `echo-mem`, not `echo-memory`.** `echo-memory` on PyPI
belongs to Textstone Labs, a different company shipping a product with the same
name since March 2026. Publishing that identifier would send every installer to
somebody else's SDK.

**`description` has a 100 character limit.** The schema enforces it and the
publish fails rather than truncating.

## Publishing

**Nothing to do. `release.yml` publishes on every tag.** The step runs after
PyPI and after the GitHub Release, authenticating by DNS, and
`scripts/check_registry_is_current.py` runs daily to say so if it ever stops.

This used to be a manual runbook, and the manual step was missed for a month:
the registry served 0.5.3 while PyPI was on 0.5.5, and nothing anywhere said
so.

### Why the name is `com.echo-mem/echo-mem`

It was `io.github.ayushcodes10/echo-mem`, a namespace belonging to a **personal
GitHub account**, so no Actions token could ever claim it and the publish could
not be automated at all. `io.github.echo-mem/*` would have worked today and
broken the next time the repository moves organisation, which has already
happened once. A domain survives that.

Verification is a TXT record on `echo-mem.com`, alongside the SPF and Google
records that were already there:

```
v=MCPv1; k=ed25519; p=<base64 public key>
```

The matching private key is the `MCP_REGISTRY_DNS_KEY` repository secret. To
rotate it, generate a new ed25519 pair, UPSERT the TXT record with **all** of
the apex values rather than only the new one, and replace the secret.

### The ordering that is not obvious

The registry verifies PyPI ownership by finding `mcp-name: com.echo-mem/echo-mem`
in the package description, which is the line at the bottom of `README.md`. It
checks the README of the version **already on PyPI**, not the one in the repo.

So the name cannot be registered until a release carrying that line has reached
PyPI first. That is why the workflow does PyPI, then the GitHub Release, then
the registry, and why the first automated publish is the first release after
the rename.

### When the tag published but the registry step did not

Run the **Registry publish** workflow from the Actions tab. It publishes
whatever version `server.json` names, after checking that PyPI's simple index
already serves it. It cannot republish to PyPI and cannot cut a Release, so it
is safe to press twice.

That workflow has existed since v0.5.6 for exactly this. It did not save 0.7.0
on 2026-12-11, because it carried the same fetch as the step it recovers:
`releases/latest/download/`, no `--fail`, `_amd64` hardcoded. Upstream cut
v1.8.25 with no release assets, the URL 404'd, `curl` wrote the error page
into the archive and the step died at `gzip: stdin: not in gzip format` three
lines later. A recovery path that fails the same way as the thing it recovers
is not a recovery path, and that is the actual defect of that day.

Both now call `scripts/get_mcp_publisher.sh`, which pins the version and
passes `--fail`. Re-running the *tag* still cannot help, because a
tag-triggered run reads its workflow file from the tagged commit, which is why
a dispatchable path has to exist and has to work.

### Doing it by hand, if the workflow is ever the problem

```bash
scripts/get_mcp_publisher.sh   # pinned; MCP_PUBLISHER_VERSION overrides
./mcp-publisher login dns --domain echo-mem.com --private-key <hex>
./mcp-publisher publish
```

### The old listing has to be DELETED first, not deprecated

Retiring `io.github.ayushcodes10/echo-mem` is not tidying up afterwards. It is a
**prerequisite**, because the registry refuses two servers that claim the same
remote URL:

```
400 {"detail":"Failed to publish server","errors":[{"message":"remote URL
https://api.echo-mem.com/mcp is already used by server
io.github.ayushcodes10/echo-mem"}]}
```

That is what the v0.5.6 publish hit. The plan had been to publish the new name
first so the listing was never absent, and the registry does not allow it: the
gap cannot be avoided, only kept short.

**`deprecated` is not enough, and this page said it was.** All four old
versions were set to `deprecated`, and the publish failed again with the same
400 and the same message. A deprecated server still holds its remote URL;
deprecation changes what the registry tells a reader about a version, not what
it reserves. Only `deleted` releases the URL:

```
0.5.3: deprecated -> deleted
...
✓ Successfully published   com.echo-mem/echo-mem@0.5.6
```

`deleted` is the registry's own soft delete and is reversible with
`--status active`, which is what makes it a safe step rather than a last
resort. Done on 2026-10-27; the publish succeeded on the next dispatch.

Two traps in `mcp-publisher status` itself, both of which cost a run:

- **It prompts.** `Continue? [y/N]` on stdin, and with no terminal it dies with
  `failed to read response: EOF`. Pipe `yes y |` into it.
- **The token lives five minutes.** `mcp-publisher login github` writes a JWT to
  `~/.config/mcp-publisher/token.json` whose `exp` is `iat` plus 300 seconds, so
  a login and a separate `status` call minutes later fails with
  `401 ... token has invalid claims: token is expired`. Chain them in one
  command rather than running them as two steps:

```bash
mcp-publisher login github -token "$(gh auth token)" \
  && yes y | mcp-publisher status \
    --status deleted --all-versions \
    --message "Renamed to com.echo-mem/echo-mem" \
    io.github.ayushcodes10/echo-mem
```

**`login github` takes `-token`, so it does not have to be interactive at all.**
The device flow was the reason this needed a human: it prints a URL and a code
and waits, which cannot be chained inside the five second window the token
lives for in practice. `gh auth token` supplies a token for the same personal
account that owns the namespace, which is the thing the login is proving. Two
runs were lost to the device flow before noticing the flag.

The `github` login is still required rather than the DNS key, because that
namespace belongs to a personal account and the domain key cannot speak for it.
Anyone who already has the old name in a config stops resolving once this runs.

Several downstream directories ingest the registry on a schedule, so publishing
here propagates to listings that would otherwise each need a manual submission.
