# Postgres + pgvector + Apache AGE.
#
# AGE is here for the MIGRATION CHAIN only. Nothing in the running engine
# speaks Cypher or touches a label table: the graph is public.graph_node and
# public.graph_edge, and migration 0046 drops the extension. But 0001 does
# `CREATE EXTENSION age` and a dozen migrations between there and 0046
# execute Cypher, so a fresh install still has to be able to create it on the
# way to removing it.
#
# The baseline landed in 0.7.0, so a fresh `init-db` no longer touches this:
# an empty database gets `migrations/baseline.sql`, the final schema in one
# script, stamped at the chain's head. That is what makes
# `docs/PLAIN_POSTGRES.md`'s opening claim true and what lets a user run on
# RDS, Cloud SQL, Neon or Supabase, none of which offer AGE.
#
# DO NOT delete the AGE build below on the strength of that. It is now here
# for two readers who still walk the chain. The integration suite is the
# loud one: `tests/integration/conftest.py` runs `alembic upgrade head` from
# base and `downgrade base` after every test, both of which start at 0001,
# so without AGE the whole suite dies on its first fixture and the failure
# looks like a broken image rather than a missing extension. The quiet one
# is every deployment created before 0.7.0, which takes 0001..head exactly
# as it always did. The build goes when the chain does, not before.
#
# Built from pgvector/pgvector:pg16 (multi-arch: amd64 and arm64) rather than
# the apache/age image, which only publishes amd64. PR0a's spike found that
# apache/age under QEMU emulation on Apple Silicon returned traversal
# latencies 25-140x slower than native and produced a false NO-GO; compiling
# AGE from source on a native-arch base avoids that tax on every architecture
# instead of just working around it for local dev.
# Pinned by digest, not by tag. A tag is a moving target and this one is the
# base of the database every customer's facts live in, so "pg16" meaning
# something different next week is not a theoretical supply chain concern.
#
# This digest is the OCI image INDEX, not a single architecture, so the
# multi-arch property the comment above depends on is preserved: amd64 and
# arm64 both resolve from it, and production is arm64 on Graviton.
#
# To move it deliberately:
#   docker buildx imagetools inspect pgvector/pgvector:pg16
FROM pgvector/pgvector:pg16@sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        postgresql-server-dev-16 \
        flex \
        bison \
        libreadline-dev \
        git \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --branch release/PG16/1.5.0 --depth 1 https://github.com/apache/age.git /tmp/age \
    && cd /tmp/age \
    && make PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config \
    && make PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config install \
    && rm -rf /tmp/age
