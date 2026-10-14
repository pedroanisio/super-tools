---
title: TSDoc Voice Guide — Full Specification
metadata:
  ulid: 01KM17JDVNJ333TN3R5BGZB5QS
  generated-by:
    model: claude-opus-5-5
    tool: Claude Code
---

# TSDoc Voice Guide — Full Specification

Exact rules and before/after examples for documentation comments in TypeScript
source. The `tsdoc-voice` skill carries the working-memory summary; this file is
the authority when the summary leaves a case open.

Every comment serves two readers: a human reading the source, and the IDE or
documentation tool rendering hover text. A comment is self-sufficient: a reader
with no access to any other document understands what the symbol does. Voice is
imperative. Constraints are kept; coaching aimed at the reader is removed.

## § 1  File headers

- Use plain `//` line comments. A `/** */` block at the top of a file attaches
  to the first declaration and pollutes its hover text.
- Do not use `@module`, `@version`, `@license`, or `@author`. Version and
  license live in the package manifest; authorship lives in version control.
- At most 15 lines, not counting the copyright line.
- Order: copyright line, divider, module name, divider, then 1–3 sentences of
  purpose.
- When the module implements a specification, name and link it once here and
  nowhere else in the file.
- No workflow diagrams, mapping tables, migration guides, or agent protocols.
  They go in a design document that the header links to.

```ts
// Copyright (c) 2026 Example Org. Licensed under MIT.
// ─────────────────────────────────────────────
// Plan Schema
// ─────────────────────────────────────────────
//
// Validate execution plans produced by the planning skill. Implements the
// Plan Format specification (docs/specs/plan-format.md).
```

## § 2  Section dividers

- One line: `// ── § N  Title — purpose ──`. Use `§ N.M` for subsections.
- The purpose clause after the em dash says what the section holds, in a few
  words. A divider without a purpose clause is incomplete.
- Design rationale does not go in the divider. It goes in the TSDoc of the
  schema constant that follows.

```ts
// Before
// ── § 5  Entities ──

// After
// ── § 5  Entity Inventory — domain entities the plan references ──
```

## § 3  Schema constants

- Every exported schema has a `/** */` block.
- Line 1 is a one-sentence summary of what the schema validates, in the
  imperative mood: "Validate…", not "This schema validates…".
- Add `@remarks` only for cross-field refinements, invariants that the shape
  does not show, and forward-compatibility notes. Do not use it to restate the
  fields.
- A non-exported schema gets the summary line and nothing else.

```ts
/**
 * Validate one step of an execution plan.
 *
 * @remarks
 * `dependsOn` must name steps declared earlier in the same plan; the plan-level
 * refinement rejects forward and self references.
 */
export const StepSchema = z.object({
  id: StepIdSchema,
  dependsOn: z.array(StepIdSchema),
});
```

## § 4  Inline field comments

- A self-explanatory field gets no comment. `name: z.string()` needs none.
- A field with a constraint, an enum, or non-obvious semantics gets a short
  `/** */` stating the constraint, not the type.
- Enum values use the compact block: one bullet per value, the value in
  backticks, an em dash, then its meaning.
- A reusable enum is documented once, at its definition. Each usage site links
  to it with `{@link}` instead of repeating the value list.

```ts
/**
 * Lifecycle state of a plan step.
 *
 * - `pending` — not started
 * - `active` — in progress; at most one per plan
 * - `done` — acceptance criteria verified
 */
export const StepStatusSchema = z.enum(["pending", "active", "done"]);

export const StepRecordSchema = z.object({
  /** Current state; see {@link StepStatusSchema}. */
  status: StepStatusSchema,
  /** Wall-clock budget in seconds. Must be positive. */
  budgetSeconds: z.number().int().positive(),
});
```

## § 5  Functions

- The summary starts with a verb in the imperative mood: "Parse and validate…",
  not "This function parses…".
- `@param name - description` for every parameter. The hyphen is required by
  the TSDoc grammar.
- `@returns` says what comes back, linking the type when it is a project type.
- `@throws` once per error type, with the type in `{@link}` and the condition
  that raises it.
- Add `@remarks` only for detection heuristics, error wrapping, or performance
  characteristics a caller would not expect.
- A non-exported function gets the summary line and nothing else.

```ts
/**
 * Parse and validate untrusted input into a mental model.
 *
 * @param input - Value to validate, typically the result of `JSON.parse`.
 * @returns A validated {@link MentalModel}.
 * @throws {@link z.ZodError} If `input` fails schema validation.
 */
export function parseMentalModel(input: unknown): MentalModel {
  return MentalModelSchema.parse(input);
}
```

## § 6  Types

- A `z.infer`, `z.input`, or `z.output` alias gets a one-line `/** */` with a
  role label and a `{@link}` to its source schema.
- Describe the type's role in the system. Do not copy the schema's summary.

```ts
// Before
/** An ADR record with lifecycle and supersession tracking. */
export type ADRRecord = z.infer<typeof ADRRecordSchema>;

// After
/** Validated ADR record, inferred from {@link ADRRecordSchema}. */
export type ADRRecord = z.infer<typeof ADRRecordSchema>;

/** Unvalidated ADR input accepted by {@link ADRRecordSchema}. */
export type ADRRecordInput = z.input<typeof ADRRecordSchema>;
```

## § 7  Formal-model cross-references

- Write the self-sufficient explanation first. Put the formal reference in
  square brackets at the end of the sentence it supports.
- A comment that is only a formal reference is not documentation.

```ts
// Before
/** [Def 3.2.1] Must be >= authority of requestedBy. */

// After
/**
 * Actor who authorized this version transition. Must have authority >=
 * requestedBy. Self-authorization is forbidden [Def 3.2, Ax 2.4].
 */
```

## § 8  What does NOT belong in TSDoc

| Content | Where it goes instead |
|---|---|
| Audience coaching ("the human should…", "lets the reviewer see…") | Delete it; keep any constraint it implied, rewritten as a rule |
| Soft guidance ("should be concrete enough") | A testable constraint ("must name a countable artifact") |
| Workflow diagrams, agent protocols, mapping tables | A design document, linked once from the file header |
| Change history and authorship | Version control |
| Restating the type (`@param id - A string.`) | Nothing; the signature already says it |
| Commented-out code | Delete it; version control keeps it |
| Unfinished-work markers | The issue tracker |

## § 9  Checklist

A file passes review when every item holds:

1. The file header is a `//` comment of at most 15 lines.
2. No `@module`, `@version`, `@license`, or `@author` appears in source.
3. Every exported schema, function, and type has a `/** */` block.
4. Every `/** */` summary is one sentence in the imperative mood.
5. `@remarks` appears only for cross-field refinements, invariants, or
   heuristics.
6. Every exported function has `@param`, `@returns`, and `@throws` as
   applicable.
7. Formal-model references supplement explanations and never replace them.
8. No audience coaching remains.
9. Domain constraints are preserved, rewritten in the imperative voice rather
   than deleted.
10. No design document is embedded in a file header.
11. Internal schemas have at most a summary line.
12. Reusable enums are documented at the definition site and linked from usage
    sites.
13. Every section divider has a purpose clause after the em dash.
14. Every symbol scheduled for removal has `@deprecated` with a `{@link}` to its
    replacement.
15. Every `@example` block is at most 10 lines and includes at least one valid
    input.
16. TSDoc and `ai()` metadata do not contradict each other.

## § 10  `@example` blocks

- Write one when the signature is ambiguous, when the accepted format is not
  obvious from the type, or when a common mistake exists.
- For schemas, write one whenever the schema uses `.refine()`, `.superRefine()`,
  or `.transform()`, since the accepted shape is no longer visible in the type.
- Show at least one valid input that passes parsing.
- At most 10 lines inside the block. No prose inside the code; state results as
  `// => result` comments.
- One `@example` block per symbol.

````ts
/**
 * Validate a closed integer range.
 *
 * @remarks
 * `min` must not exceed `max`.
 *
 * @example
 * ```ts
 * RangeSchema.parse({ min: 1, max: 5 });
 * // => { min: 1, max: 5 }
 * RangeSchema.parse({ min: 5, max: 1 });
 * // => throws ZodError: "min must not exceed max"
 * ```
 */
export const RangeSchema = z
  .object({ min: z.number().int(), max: z.number().int() })
  .refine((r) => r.min <= r.max, { message: "min must not exceed max" });
````

## § 11  `@deprecated`

- Name the replacement with `{@link}`.
- State the version that introduced the deprecation.
- Keep the existing summary and tags. The symbol still has to be understood
  while it remains in use.
- A deprecated enum member cannot carry its own tag. Note it in the enum's
  `@remarks` and mark the value with a trailing `// deprecated` comment.

```ts
/**
 * Validate a version-1 task record.
 *
 * @deprecated Since 0.3.0. Use {@link TaskSchema}, which adds dependency edges.
 */
export const TaskV1Schema = z.object({ id: z.string(), title: z.string() });

/**
 * Delivery channel for a notification.
 *
 * - `email` — SMTP delivery
 * - `sms` — carrier delivery
 * - `pager` — legacy pager gateway
 *
 * @remarks
 * `pager` is deprecated since 0.4.0; use `sms`. Input still accepts it.
 */
export const ChannelSchema = z.enum([
  "email",
  "sms",
  "pager", // deprecated
]);
```

## § 12  `@defaultValue`

- Skip it when `.default()` holds a literal. The code already documents the
  value.
- Use it when the default is computed, imported from a named constant, or
  applied inside `.transform()`.
- For a default applied inside `.transform()`, add the parenthetical
  `(applied inside .transform())`, because the schema shape does not show it.

```ts
export const RetryPolicySchema = z.object({
  /**
   * Attempts before the call is marked failed.
   *
   * @defaultValue {@link DEFAULT_MAX_ATTEMPTS}
   */
  maxAttempts: z.number().int().min(1).default(DEFAULT_MAX_ATTEMPTS),
  /**
   * Status codes that trigger a retry.
   *
   * @defaultValue `[429, 503]` (applied inside .transform())
   */
  retryOn: z.array(z.number().int()).optional(),
});
```

## § 13  `ai()` layer interaction

- TSDoc is the source of truth for what a symbol is: its meaning, constraints,
  and invariants.
- `ai()` metadata is the source of truth for how a language model should
  produce or consume values of that symbol.
- `ai().instruct()` may repeat the TSDoc summary. The duplication is
  intentional, because the two texts serve different readers.
- The two must not contradict each other. When a constraint changes, update
  both in the same change. A TSDoc comment that says "must be positive" next to
  an instruction that allows zero is a defect in both.
- Place each `ai()` call in the same file, directly after the schema constant it
  annotates.

## Appendix A  Standard TSDoc tags

Tags defined by the TSDoc standard, grouped by kind. "Core" tags must be
supported by every TSDoc tool; "Extended" tags are optional for tools but have
standard meaning; "Discretionary" tags have standard syntax and
project-defined meaning.

| Tag | Kind | Level | Use in this project |
|---|---|---|---|
| `@param` | Block | Core | Every parameter of an exported function (§ 5) |
| `@typeParam` | Block | Core | Every type parameter of an exported generic |
| `@returns` | Block | Core | Every exported function that returns a value (§ 5) |
| `@remarks` | Block | Core | Only the cases listed in § 3 and § 5 |
| `@privateRemarks` | Block | Core | Maintainer notes excluded from generated docs |
| `@deprecated` | Block | Core | § 11 |
| `@throws` | Block | Extended | One per error type (§ 5) |
| `@example` | Block | Extended | § 10 |
| `@defaultValue` | Block | Extended | § 12 |
| `@see` | Block | Extended | Related symbols or documents not linked inline |
| `@decorator` | Block | Extended | Not used |
| `@packageDocumentation` | Modifier | Core | Not used; file headers are `//` comments (§ 1) |
| `@public`, `@beta`, `@alpha`, `@experimental`, `@internal` | Modifier | Discretionary | Release stage, when the package publishes API reports |
| `@readonly`, `@override`, `@sealed`, `@virtual`, `@eventProperty` | Modifier | Extended | Only where the TypeScript modifier cannot express it |
| `{@link}` | Inline | Core | Every reference to another symbol |
| `{@label}` | Inline | Core | Not used |
| `{@inheritDoc}` | Inline | Extended | Overrides that keep the base documentation |

Syntax notes:

- The summary is the text before the first block tag. Keep it to one sentence.
- `@param name - description` and `@typeParam T - description` require the
  hyphen.
- `{@link Target}` links a symbol; `{@link Target | text}` sets the link text;
  `{@link https://example.org | text}` links a URL.
- Escape a literal `@`, `{`, or `}` in prose with a backslash, or put it in a
  code span.
- Put code inside `@example` in a fenced block so tools render it as code.
