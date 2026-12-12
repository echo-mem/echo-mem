#!/usr/bin/env bash
#
# Fetch the mcp-publisher binary into the working directory.
#
# PINNED, not `releases/latest/download/`. On 2026-12-11 the registry project
# cut v1.8.25 carrying zero release assets, so `latest/download/` 404'd for
# everybody. `curl -sSL -o` without `--fail` happily wrote the 404 body into
# the archive, and the failure surfaced three lines later as
#
#     gzip: stdin: not in gzip format
#
# which names neither the URL nor the status. The 0.7.0 release published to
# PyPI and cut its GitHub Release and then died there, leaving the registry a
# version behind - the exact drift `scripts/check_registry_is_current.py`
# exists to notice.
#
# Two fixes, because the outage exposed two defects. A pinned version cannot
# be emptied out from under us by somebody else's release, and `--fail` makes
# a bad download say so at the download.
set -euo pipefail

VERSION="${MCP_PUBLISHER_VERSION:-v1.8.24}"

OS=$(uname -s | tr '[:upper:]' '[:lower:]')
case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64 ;;
  arm64|aarch64) ARCH=arm64 ;;
  *) echo "no mcp-publisher build for $(uname -m)" >&2; exit 1 ;;
esac

URL="https://github.com/modelcontextprotocol/registry/releases/download/${VERSION}/mcp-publisher_${OS}_${ARCH}.tar.gz"
echo "fetching $URL"
curl --fail --silent --show-error --location -o mcp-publisher.tar.gz "$URL"
tar xzf mcp-publisher.tar.gz mcp-publisher
chmod +x mcp-publisher
./mcp-publisher --version
