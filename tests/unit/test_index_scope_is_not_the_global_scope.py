"""The global `--scope` and `index <cmd> [scope ...]` wanted one attribute.

A parser defect, so no database and no fixtures: argparse alone decides it,
and argparse alone is what got it wrong.
"""

from __future__ import annotations

import pytest

from echo_memory.cli.main import build_parser

# --------------------------------------------------------------------------
# 1. The global --scope and `index <cmd> [scope ...]` wanted the same attribute
# --------------------------------------------------------------------------
#
# argparse resolves a collision by letting the last writer win, and a
# positional with nargs="*" writes even when nothing was passed. So the global
# flag's value was replaced by [] on every `index` invocation, and the
# positional's value was replaced by "solo" on none - which means the failure
# ran one way only and looked like nothing at all.


@pytest.mark.parametrize("command", ["build", "verify", "prune"])
def test_a_named_scope_survives_the_index_positional(command):
    """`--scope shared index build` must still say shared.

    Before the fix this parsed to `scope=[]`, and the handler reads a falsy
    list as "the operator named no scopes", so it built, verified or pruned
    EVERY scope in the store while the operator had named exactly one.
    """
    args = build_parser().parse_args(["--scope", "shared", "index", command])
    assert args.scope == "shared", (
        f"the global --scope was overwritten by the {command} positional: "
        f"{args.scope!r}"
    )
    assert args.group_ids == []


@pytest.mark.parametrize("command", ["build", "verify", "prune"])
def test_a_positional_group_id_is_not_read_as_the_global_scope(command):
    """And the other direction: `index build solo` names a group id.

    `solo` is a plausible group id and also the global flag's default, so this
    one is invisible rather than wrong-looking: the command silently operated
    on a scope that may not exist instead of the one the flag selects.
    """
    args = build_parser().parse_args(["index", command, "solo"])
    assert args.group_ids == ["solo"]
    assert args.scope == "solo"


def test_the_two_destinations_are_not_the_same_attribute():
    """The guard that outlives both cases above.

    Asserts the ABSENCE of a collision rather than the presence of one
    behaviour, so a future positional added to any `index` subcommand with
    `dest="scope"` fails here rather than in a user's store.
    """
    parser = build_parser()
    args = parser.parse_args(["--scope", "shared", "index", "build", "a", "b"])
    assert args.scope == "shared" and args.group_ids == ["a", "b"]
