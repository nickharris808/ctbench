"""Code the parser does not understand must never look like code that is not there.

The reader used to search for the statements it knew and refuse a list of constructs it
knew it could not follow. Anything on neither list was skipped without a word, together
with the dependencies it created, and the design came back CONSTANT_TIME. Most of the
designs in `CASES` did that in version 1.1. In each one the secret decides `done`.

Each is also checked with a public input in the secret's place. Without that, a checker
that refuses everything would pass this file.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from ctbench.cli import main
from ctbench.cone import (
    CONSTANT_TIME,
    LEAKY,
    UNKNOWN,
    AmbiguousModule,
    UndrivenSignal,
    UnknownSecret,
    analyse,
    check,
    check_netlist,
    parse,
    verdict_for,
)
from ctbench.netlist import parse_netlist

PORTS = "module m(input clk, input [3:0] sec, input [3:0] pub, output {}done);\n"
W, R = PORTS.format(""), PORTS.format("reg ")

# name: (source with S where the secret goes, verdict for the leaky form)
CASES = {
    "concatenation on the left": (W + "wire t, u; assign {t, u} = S[1:0]; assign done = t;", LEAKY),
    "second name in a declaration": (W + "wire u = 1'b0, t = S[0]; assign done = t;", LEAKY),
    "second assignment in an assign": (
        W + "wire t, u; assign u = 1'b0, t = S[0]; assign done = t;", LEAKY),
    "secret as the clock": (R + "always @(posedge S[0]) done <= 1'b1;", LEAKY),
    "secret in a list of edges": (
        R + "initial done = 0; always @(posedge clk or posedge S[0]) done <= ~done;",
        LEAKY),
    "write index": (
        W + "reg [15:0] t; initial t = 0; always @(posedge clk) t[S] <= ~t[S];"
        " assign done = t[0];", LEAKY),
    "case label": (
        R + "always @(*) case (pub) S: done = 1'b1; default: done = 1'b0; endcase", LEAKY),
    "label of an earlier case arm": (
        R + "always @(*) case (pub) S: done = 1'b0; 4'd1: done = 1'b1; default: done = 1'b0; endcase", LEAKY),
    "always_ff": (W + "reg t; always_ff @(posedge clk) t <= S[0]; assign done = t;", LEAKY),
    "always_comb": (W + "logic t; always_comb t = S[0]; assign done = t;", LEAKY),
    "always_latch": (W + "logic t; always_latch if (clk) t = S[0]; assign done = t;", LEAKY),
    "gate primitive": (W + "wire t; and g1(t, S[0], S[1]); assign done = t;", LEAKY),
    "unnamed gate, second instance": (
        W + "wire t, u; not (u, pub[0]), (t, S[0]); assign done = t;", LEAKY),
    "gate with two outputs": (W + "wire t, u; buf (u, t, S[0]); assign done = t;", LEAKY),
    "assign with a delay": (W + "wire t; assign #1 t = S[0]; assign done = t;", LEAKY),
    "compound assignment": (
        R + "always_ff @(posedge clk) begin done = 1'b0; done |= S[0]; end", LEAKY),
    "wide memory element": (
        W + "reg [3:0] b [0:1]; always @(posedge clk) b[0] <= S; assign done = b[0][2];", LEAKY),
    "two packed dimensions": (
        W + "logic [1:0][3:0] b; assign b[1] = S; assign done = b[1][2];", LEAKY),
    "code between two comment markers": (
        W + "wire t; // see /* below\nassign t = S[0];\n// */\nassign done = t;", LEAKY),
    "code after a string holding a comment marker": (
        W + 'wire t; localparam C = "//"; assign t = S[0]; assign done = t;', LEAKY),
    "an incomplete sensitivity list": (
        R + "reg n; initial n = 0; always @(S) begin n = ~n; done = n; end", LEAKY),
    # The rest are refused rather than read. What matters is that nothing is dropped.
    "instance after another statement": (
        W + "wire t; sub u1(.a(S), .y(t)); assign done = t;", UNKNOWN),
    "instance split over lines": (
        W + "wire t;\nsub\nu1\n(.a(S), .y(t));\nassign done = t;", UNKNOWN),
    "assign with a strength": (
        W + "wire t; assign (strong0, strong1) t = S[0]; assign done = t;", UNKNOWN),
    "tristate gate": (W + "wire t; bufif1 (t, pub[0], S[0]); assign done = t;", UNKNOWN),
    "do loop": (
        R + "integer i; always @(*) begin done = 0; i = 0;"
        " do begin i = i + 1; done = ~done; end while (i < S); end", UNKNOWN),
    "force": (R + "always @(posedge clk) force done = S[0];", UNKNOWN),
    "escaped name": (W + "wire \\t+1 ; assign \\t+1 = S[0]; assign done = \\t+1 ;", UNKNOWN),
    "struct": (
        W + "struct packed {logic a;} t; assign t.a = S[0]; assign done = t.a;", UNKNOWN),
}


# Synthesis ignores or rejects these. The leak is there in simulation only.
SIMULATION_ONLY = {"an incomplete sensitivity list", "secret in a list of edges"}


def src(name: str, signal: str) -> str:
    return CASES[name][0].replace("S", signal).replace("signalS", signal) + "\nendmodule\n"


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_leak_through_it_is_found_or_refused(name):
    v = check(src(name, "sec"), "done", ["sec"])
    assert v.status != CONSTANT_TIME, "a leaky design was passed"
    assert v.status == CASES[name][1], v.reason


@pytest.mark.parametrize("name", sorted(n for n in CASES if CASES[n][1] == LEAKY))
def test_the_same_construct_is_read_when_the_secret_stays_out(name):
    v = check(src(name, "pub"), "done", ["sec"])
    assert v.status == CONSTANT_TIME, v.reason


@pytest.mark.skipif(shutil.which("yosys") is None, reason="yosys is not installed")
@pytest.mark.parametrize("name", sorted(
    n for n in CASES if CASES[n][1] == LEAKY and n not in SIMULATION_ONLY))
def test_yosys_agrees_about_which_is_which(name, tmp_path):
    """The labels above are not only our own opinion."""
    for signal, want in (("sec", LEAKY), ("pub", CONSTANT_TIME)):
        (tmp_path / "m.v").write_text(src(name, signal))
        out = tmp_path / "m.json"
        subprocess.run(
            ["yosys", "-q", "-p", f"read_verilog -sv {tmp_path / 'm.v'}; hierarchy -top m; "
             f"proc; flatten; memory_map; opt_clean; write_json {out}"],
            check=True, capture_output=True)
        v = check_netlist(out, "done", ["sec"])
        # Yosys may reduce the clean form to a bare wire, which has no cells to check.
        assert v.status == want or (want == CONSTANT_TIME and v.status == UNKNOWN), v.reason


# ---------------------------------------------------------------------------
# Names that are not there, and signals nothing drives.
# ---------------------------------------------------------------------------

LEAK = W + "assign done = sec[0];\nendmodule\n"


@pytest.mark.parametrize("secrets", [["secret_typo"], ["pub", "secret_typo"], []])
def test_a_secret_that_is_not_in_the_design_is_not_a_pass(secrets):
    with pytest.raises(UnknownSecret):
        analyse(LEAK, "done", secrets)
    assert check(LEAK, "done", secrets).status == UNKNOWN


def test_a_leak_is_still_reported_when_another_secret_is_misspelt():
    assert check(LEAK, "done", ["sec", "secret_typo"]).reaching == ["sec"]


def test_a_cone_that_ends_at_an_undriven_signal_is_not_a_pass():
    with pytest.raises(UndrivenSignal, match="'t'"):
        analyse(W + "wire t; assign done = t;\nendmodule", "done", ["sec"])


def test_several_modules_and_no_choice_is_not_a_pass():
    """The first module used to be taken, whatever the file was really about."""
    two = ("module a(input sec, output done); assign done = 1'b0; endmodule\n"
           "module b(input sec, output done); assign done = sec; endmodule\n")
    with pytest.raises(AmbiguousModule):
        analyse(two, "done", ["sec"])
    assert analyse(two, "done", ["sec"], "b").status == LEAKY


def test_a_submodule_can_be_checked_in_a_file_that_also_instantiates_it():
    """The refusal message has always recommended this; it did not work."""
    f = ("module child(input sec, output done); assign done = sec; endmodule\n"
         "module top(input sec, output done);\n  child u(.sec(sec), .done(done));\nendmodule\n")
    assert check(f, "done", ["sec"], "child").status == LEAKY
    assert check(f, "done", ["sec"], "top").status == UNKNOWN


def test_text_outside_a_module_is_not_ignored():
    assert check("bind m sub u(.*);\n" + LEAK, "done", ["pub"]).status == UNKNOWN


def test_deep_nesting_refuses_instead_of_crashing():
    deep = R + "always @(*) " + "if (pub[0]) " * 20000 + "done = sec[0];\nendmodule"
    assert check(deep, "done", ["sec"]).status in (LEAKY, UNKNOWN)


# ---------------------------------------------------------------------------
# One wire, several names, in a netlist.
# ---------------------------------------------------------------------------

BUF = {"type": "$_BUF_", "port_directions": {"A": "input", "Y": "output"}}


def netlist(ports: dict, nets: dict | None = None, a: int = 2) -> dict:
    return {"modules": {"m": {"ports": ports, "netnames": nets or {},
                              "cells": {"c": {**BUF, "connections": {"A": [a], "Y": [9]}}}}}}


def port(direction: str, *bits, **extra) -> dict:
    return {"direction": direction, "bits": list(bits), **extra}


def test_a_secret_that_shares_its_wire_with_an_output_is_found():
    """`dbg = key` gives both ports one bit id, and the graph kept only the name `dbg`."""
    d = netlist({"key": port("input", 2), "done": port("output", 9), "dbg": port("output", 2)})
    assert verdict_for(parse_netlist(d), "done", ["key"]).status == LEAKY


def test_a_secret_named_by_an_internal_net_is_found():
    d = netlist({"key": port("input", 2), "done": port("output", 9)}, {"key_i": {"bits": [2]}})
    assert verdict_for(parse_netlist(d), "done", ["key_i"]).status == LEAKY


def test_a_bit_of_a_port_whose_range_does_not_start_at_zero():
    """`input [5:4] key`: bit id 2 is key[4], not key[0]."""
    d = netlist({"key": port("input", 2, 3, offset=4), "done": port("output", 9)})
    assert verdict_for(parse_netlist(d), "done", ["key[4]"]).status == LEAKY
    assert verdict_for(parse_netlist(d), "done", ["key[5]"]).status == CONSTANT_TIME
    up = netlist({"key": port("input", 2, 3, offset=4, upto=1), "done": port("output", 9)})
    assert verdict_for(parse_netlist(up), "done", ["key[5]"]).status == LEAKY


def test_a_wide_output_nothing_drives_is_not_a_pass():
    d = netlist({"key": port("input", 2), "x": port("output", 9), "done": port("output", 5, 6)})
    with pytest.raises(UndrivenSignal):
        verdict_for(parse_netlist(d), "done", ["key"])


# ---------------------------------------------------------------------------
# The command line.
# ---------------------------------------------------------------------------

def test_no_files_is_not_a_pass():
    assert main(["check", "--secret", "key"]) == 2


def test_an_unreadable_file_exits_2(tmp_path, capsys):
    (tmp_path / "b.v").write_bytes(b"\xff\xfe\x00 module")
    assert main(["check", str(tmp_path / "b.v"), "--secret", "key"]) == 2
    assert '"verdict": "UNKNOWN"' in capsys.readouterr().out


def test_a_missing_path_is_not_replaced_by_a_fixture_of_the_same_name():
    with pytest.raises(SystemExit, match="no such file"):
        main(["check", "rtl/ct_mul.v"])


def test_a_leaky_submodule_result_parses_alone():
    assert parse(LEAK).deps["done"] == {"sec"}
