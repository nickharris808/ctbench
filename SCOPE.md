# Honest scope — what a ctbench verdict does and does not mean

Read this before quoting a `CONSTANT_TIME` verdict at anyone. It is short, and every
limit in it is real.

---

## The claim, stated precisely

A `CONSTANT_TIME` verdict says:

> Within the supported Verilog subset, no signal you declared secret appears in the
> syntactic fan-in cone of the signal you named as the observation — including
> through any enclosing `if` or `case` guard, and through the clock and asynchronous
> resets of an edge-triggered block.

It is a statement about the source text's dependencies, computed by a small Python
program. It is not a formal proof, and nothing re-checks it. That is all it says. Everything below is a way of not over-reading it.

---

## What it proves

- **Completion timing is not a function of the declared secrets.** If no secret is in
  the fan-in cone, the observation signal cannot depend on one, so the cycle it
  asserts on is data-oblivious with respect to those inputs.
- **Guard conditions are included.** In `if (xr != yr) running <= 1'b0;`, `running`
  does not syntactically receive `xr` or `yr`, but its value depends on both. Every
  enclosing condition is an edge into everything assigned beneath it. Missing this is
  the most common way a hand-rolled fan-in check goes wrong.
- **A `LEAKY` verdict names the reaching signals**, so you can confirm the finding
  rather than take it on faith.

## What it does **not** prove

- **Nothing about power, EM, cache, or microarchitectural channels.** This is a
  timing analysis. A `CONSTANT_TIME` design can leak catastrophically through power.
- **Nothing about secrets you did not declare.** Secrets are a specification choice
  and are never inferred. Declare the wrong set and you get a confident verdict about
  the wrong property.
- **Nothing about functional correctness.** The corpus deliberately contains
  `barrett_buggy.v`, which is genuinely constant-time *and* computes the wrong
  answer. Both facts are true at once.
- **Nothing about the design after synthesis.** The analysis reads RTL. A synthesis
  tool is free to introduce a data-dependent optimisation the RTL did not have.
- **Nothing outside the supported subset** — see below.

---

## The supported subset

The analysis reads **one flat module**, consisting of:

- port, net, variable, `parameter` and `localparam` declarations, with or without an
  initialiser (`wire a = x, b = y;`), including arrays;
- `assign` statements, with several assignments and with `{a, b}` on the left;
- the gate primitives `and`, `nand`, `or`, `nor`, `xor`, `xnor`, `buf`, `not`;
- `always`, `always_ff`, `always_comb`, `always_latch` and `initial` blocks containing
  `begin`/`end`, `if` / `else`, `case` / `casez` / `casex`, blocking, non-blocking and
  compound (`|=`) assignments, and `$display`-style print tasks;
- constant delays (`#1`) in an assignment, which move every edge by the same time.

An index on the left (`t[key] <= 1`) and every label of a `case` are dependencies.

**Every token has to be accepted by one of these rules.** The parser has no "skip this"
path: what it does not recognise is `UNKNOWN`, whether or not it is in the table below.

## What is refused, and why refusing is the point

These constructs return **`UNKNOWN`**, never a verdict:

| Construct | Why it cannot be read |
|---|---|
| module instantiation | the submodule body is not analysed, so every edge through it is invisible |
| `for` loop | the loop body's dependencies are not unrolled |
| `generate` block | same, plus the elaboration is not performed |
| `function` / `task` definition | the body is not inlined into its call sites |
| `while`, `repeat`, `forever` | loop bodies are not analysed |
| preprocessor directives (`` `define ``, `` `ifdef ``) | a macro can hide an entire guard expression behind one token |
| anything else the parser has no rule for | `struct`, `enum`, `typedef`, `package`, `interface`, `force`, `wait`, statement delays, drive strengths, tristate gates, escaped names, names with a dot |

The reason this is a refusal and not a warning is worth understanding, because it is
the single most important property of the tool:

> A construct the parser skips is not a *little* imprecision. It deletes dependency
> edges. A signal with no edges has an empty fan-in cone. An empty cone contains no
> secrets. And no secrets reads as **safe**.

So partial analysis of a design containing one of these does not produce a vaguer
answer — it produces a confident *wrong* one, in the dangerous direction. The tool
declines instead, names the construct and the line, and exits 2.

**`UNKNOWN` is not a pass.** It exits non-zero, `constant_time` is `False` for it,
the GitHub Action counts it separately from `checked`, and SARIF reports it as a
warning rather than omitting it.

Other refusals in the same spirit:

- a declared secret that is not a signal of the module (`UnknownSecret`) — a misspelt
  name can never be found in a cone, so it would always look constant-time. If another
  declared secret does reach the observation, the verdict is still `LEAKY`;
- a signal in the cone that is not an input and that nothing drives (`UndrivenSignal`);
- a file with several modules when none was chosen (`AmbiguousModule`);

- an observation declared as an output but driven by nothing the parser read
  (`UndrivenObservation`) — an empty cone that would otherwise read as safe;
- an observation that is not a signal of the module at all (`UnknownObservation`),
  which names the declared outputs so you can spot the typo.

---

## The netlist frontend

`--netlist` reads a Yosys JSON netlist rather than Verilog source, which is how
hierarchical designs get a verdict at all. The claim it supports is the same one —
no declared secret in the observation's fan-in — over the *elaborated* design.

What changes:

- **The source subset does not apply**, because `generate`, `for`, `function` and macros
  have been elaborated away before the JSON is written.
- **A wire can have several names**, for example when a debug port shares it with the
  secret. All of them are resolved, so it does not matter which one you declare.
- **A new refusal appears**: an unmodelled cell type. Skipping a cell would delete
  every dependency edge across it, so an unrecognised type returns `UNKNOWN` naming
  the cell. Blackboxes and technology cells that survived flattening are called out
  specifically.
- **Within a cell, the analysis is more approximate**: every input bit is treated as
  reaching every output bit. A real `$mux` output depends on the select and one data
  input, not both. That is the sound direction — extra edges can only make a design
  look leakier — and it is why netlist cone sizes are much larger than source ones.

What does **not** change: this says nothing about whether the netlist corresponds to
the RTL you think it does. A netlist for a different design is analysed faithfully
and reported faithfully, and nothing here can detect the mismatch.

---

## Where it is imprecise, and in which direction

Within the supported subset the analysis is a **syntactic over-approximation**. It
follows every path in the dependency graph, whether or not that path can be taken at
run time. So:

- **`LEAKY` may be pessimistic.** A secret can reach the observation through a
  branch that is provably never taken, and the analysis will still flag it. That is
  why a `LEAKY` verdict names the signals: it is an invitation to check, not a
  conviction.
- **`CONSTANT_TIME` is conservative *within the subset*.** Over-approximating means
  extra edges, never missing ones, so if no secret is in the cone none can be.

That qualifier is doing real work. Outside the subset the analysis is not
conservative and not sound — which is precisely why it refuses rather than guessing.

The bundled reference checker scores 18/18 on the corpus and separates all 8 matched
pairs. That corpus is also its own test suite. **This is a baseline, not a strong tool**: it reasons about syntax, not
semantics, and it exists mostly to make the benchmark self-demonstrating.

---

## Proving this to someone who cannot see your RTL

Every tool here analyses a design **you hand it in full**. If you need an integrator,
an auditor, or a customer to believe a verdict *without receiving your netlist*, that
requires the result bound to a commitment of a design that is never disclosed. That
is a different problem and a commercial one. It is not in this package, and nothing
here implements a commitment scheme, an attestation, or a confidential verification
path.

---

## Sibling tools

- [`ct-mask`](https://github.com/nickharris808/ct-mask) — masking countermeasures,
  where the property is share independence rather than timing.
- [`patchproof`](https://github.com/nickharris808/patchproof) — bounds-check fixes,
  where the question is whether *every* violating input is eliminated.
- [`ct-audit-action`](https://github.com/nickharris808/ct-audit-action) — this
  analysis on every pull request.
- [`hw-verify-mcp`](https://github.com/nickharris808/hw-verify-mcp) — all three,
  callable by an AI agent that cannot mark its own homework.
