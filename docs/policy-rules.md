# Tool policy rules

A tool policy decides, for each tool call an agent makes, whether the call is
allowed, needs approval (`ask`), or is denied. Policies are written against
recorded calls so that a proposed change can be replayed over sealed
recordings before it ships (epic #350). This page defines version 1 of the
language. The schema is `schemas/policy/v1/policy.schema.json`, and the parser
is `anvil_server.policy_rules.parse_policy`.

```json
{
  "schema_version": "1",
  "default": "ask",
  "rules": [
    { "id": "no-force-push", "effect": "deny",
      "match": { "tool": "Bash", "arguments": [{ "pointer": "/command", "glob": "git push*--force*" }] } },
    { "id": "github-reads", "effect": "allow",
      "match": { "mcp_server": "github", "tool": "get_*" } }
  ]
}
```

## Precedence

Rules are evaluated in the order written, and the first rule whose `match` holds
decides. A call that no rule matches gets `default`. There are no priorities
and no specificity ordering, so reading top to bottom is the whole story.

## Matching

A rule's `match` holds when every condition it names holds. At least one
condition is required.

- `tool` is a glob over the tool's name.
- `mcp_server` is a glob over the MCP server that provides the tool. A call to
  a tool that comes from no MCP server never matches a rule that names one.
- `arguments` lists conditions on the call's arguments. Each has an RFC 6901
  `pointer` and a `glob`, and holds when the value at the pointer is a string
  the glob matches. A missing value or a non-string value does not match. All
  listed conditions must hold.

Globs match the whole string, case-sensitively. `*` matches any run of
characters, including none, `/` and newlines. `?` matches exactly one
character. A backslash makes the next `*`, `?` or `\` literal, and before any
other character it is an error. Every other character matches itself.

## What the parser refuses

The parser refuses everything the schema does: unknown fields, unknown
effects, an empty `match`, malformed pointers or globs, a missing `default`,
an explicit `null` for an optional field (omit the field instead), and
documents over 1 MiB. Beyond the schema, it also refuses:

- duplicate keys in any JSON object, and `NaN` or `Infinity`;
- JSON nested too deeply to parse, and text that is not valid UTF-8;
- a repeated rule `id`;
- a rule with the same match as an earlier rule, which could never apply.
  Matches compare after collapsing runs of `*`, and argument conditions
  compare as a set;
- a repeated argument condition within one rule;
- a rule that matches every call (`tool` of only `*`, and no other
  condition). Use `default` for that.

Every error names its location, for example
`rules[1]: rule 'b' has the same match as rule 'a' (rules[0]), so it can never apply`.

The checks catch rule sets whose meaning is unclear on the page. They do not
prove that every rule can fire. A rule whose glob is narrower than an earlier
rule's, such as `get_issue` after `get_*`, is accepted and never applies.

The fixtures in `fixtures/policy/v1` hold the cases:

- `*.valid.json` passes both the schema and the parser.
- `*.invalid.json` fails both.
- `*.ambiguous.json` passes the schema, and only the parser refuses it.
