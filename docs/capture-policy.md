# Mandatory server-side capture policy

Anvil's SDK redacts before it buffers anything, but the server cannot assume
the SDK was used: the capture API accepts direct HTTP uploads, and a recording
imported from elsewhere was redacted by someone else's rules. This document
describes the second pass the server applies to every event it stores.

Implementation: `server/anvil_server/policy.py`, applied by
`apply_policy()` in `server/anvil_server/events.py`.

## Where it runs

`accept_batch()` applies the policy as its first action, before validation and
before the content hash is computed. Verified imports are the deliberate
exception to that write path: they run the same policy against every event and
reject the archive with `400` if anything would be redacted. Imports never
rewrite an event, because doing so would invalidate the archive's hashes.
Thus no route, worker or helper can store a payload the policy has not seen.

Hashing after redaction matters: a recording's identity must attest to what was
actually stored, not to bytes the server deliberately discarded. Hashing first
would produce a digest that nothing in the system can reproduce.

## It is not configurable

There is no project setting, header or scope that turns the policy off. An
operator who could disable it for one project could be persuaded to disable it
for the project that mattered, and the resulting recording would look exactly
like one that had been cleaned. The SDK's redaction *is* configurable, because
there the author knows what their payloads mean; the server sees arbitrary
projects' data and gets no such context.

## What it removes

The server's rules are deliberately narrower than the SDK's allowlist. An
allowlist is right when you know the shape of your data and wrong when you do
not: applied blindly to another project's payloads it would destroy the
evidence the recording exists to preserve. So the server removes only what is
credential-shaped on any reading.

**Credential-named keys**, matched word-aware rather than by substring —
`token` must not condemn `tokenizer`, and `key` must not condemn `sort_key`.
Keys are split on underscores, hyphens, dots and camelCase boundaries, and a
pair list covers `api key`, `private key`, `secret key` and similar. A word
that *ends* in `password`, `passwd`, `secret` or `token` also names a
credential, so glued environment names such as `PGPASSWORD` and `MYSQLPASSWD`
are caught, while `max_tokens`, `tokenizer`, `secretariat` and `passwordless`
are kept. `key` and `auth` are not used as suffixes, because `monkey` and
`oauth` end in them. `MYSQL_PWD`, where MySQL clients read a password, is
covered as a pair (`mysql pwd`); `pwd` alone is not a credential word, because
`PWD` and `OLDPWD` hold the working directory. A false positive is silent:
nobody discovers the deleted evidence until they need it.

**Credential-shaped values**, regardless of the key holding them: `Bearer`
tokens, `sk-` provider keys, AWS `AKIA`/`ASIA` identifiers, GitHub `gh*_`
tokens, Slack `xox*-` tokens, JWTs and PEM private key blocks. `Basic`
credentials are removed only after an `Authorization` name, because `Basic` is
an ordinary word: `Authorization: Basic dXNl…` becomes
`Authorization: Basic [REDACTED]`, and `Proxy-Authorization` is covered too.
The name may be a quoted subscript: `headers["Authorization"] = "Basic …"`
becomes `headers["Authorization"] = "Basic [REDACTED]"`, while
`headers["Accept"] = "…"` is kept.

**Credentials written next to their name inside a string.** The name is judged
by the same word-aware rule as a key, and only the value is replaced, so the
name stays readable:

- `NAME=value` and `NAME: value` assignments, wherever the credential word sits
  in the name: `client_secret=…` and `AWS_SECRET_ACCESS_KEY=…` become
  `client_secret=[REDACTED]`, while `tokenizer=bpe` and `sort_key=…` are kept.
  Every name in the string is judged, including names inside an innocent
  assignment's value: after the rules in this list have run, a last scan
  reads each name in what they left and replaces the value after every
  credential name. An innocent name such as `https:` or `env:` therefore never
  hides what follows it, so `curl https://h/p?access_token=…&x=1` becomes
  `curl https://h/p?access_token=[REDACTED]&x=1`, `env: DB_PASSWORD=…` becomes
  `env: DB_PASSWORD=[REDACTED]`, and `x=y=DB_PASSWORD=…` and
  `redis://token: …` are caught too. A name inside a credential's own value
  is replaced along with that value. The last scan only replaces more text, so
  it never keeps anything the earlier rules removed.
- A credential's bare value runs to the next space, `,`, `;` or quote, `&`
  included, so `password=abc&defghij` and `access_token=…&page=2` are replaced
  whole: `&page=2` may be part of the password. Only for a credential found
  inside an innocent value does the last scan stop earlier. A query parameter
  (its name follows `?`, `&` or `#`) ends at an `&` that starts another
  parameter, so `https://h/cb?code=…&refresh_token=…&page=2` keeps `code` and
  `page`. A name straight after `://` is URL userinfo and its value ends at
  `@`, so the host is kept. If fewer than 6 characters come before that stop,
  the whole bare value is replaced instead, so
  `https://h/login?password=12345&user=bob` becomes
  `https://h/login?password=[REDACTED]`.
- Quoted values after `=` or `:`, as in shell exports and YAML:
  `export DB_PASSWORD="correct horse battery staple"` becomes
  `export DB_PASSWORD="[REDACTED]"`, and `API_TOKEN='…'` likewise. The quotes
  are kept. Stage 1 ends a double-quoted value at the next `"` on the same
  line, and stage 3 (#496) then reads it again with backslash escapes
  honoured, so an escaped quote does not end it:
  `password: "abc\"defghij"` becomes `password: "[REDACTED]"`. A
  double-quoted value of 6 or more characters after a credential name that
  has no closing quote on its line, or has text glued after its closing
  quote (below), runs to the end of the line: `password: "abcdefgh` becomes
  `password: "[REDACTED]`, and `PASSWORD="abcdefgh\"ijkl"`, which stage 1
  makes `PASSWORD="[REDACTED]"ijkl"`, becomes `PASSWORD="[REDACTED]`.
- Text glued straight after the quote that closes a credential's quoted
  value leaves where the value ends unclear, as in the shell word
  `password='abcdef'ghi`, so the rest of the line is replaced:
  `password='[REDACTED]`. The quote counts as closing the value when a
  blank, the end of the string, the other kind of quote, a `[REDACTED]`
  marker or one of `` , ; : . ! ? ) ] } > | & < \ ` `` follows it, so
  `password: 'abcdef'. Then …` keeps the sentence. Values under 6
  characters before the glued text are kept (`token='ab'cdefgh`).
- A single-quoted value honours `''`, the YAML and SQL escape for one `'`,
  and ends at the first `'` that is not part of such a pair:
  `password: 'it''s …'` becomes `password: '[REDACTED]'`. Its length
  counts each `''` as the one `'` it stands for, so `'it''s'` is 4
  characters long, and a value of up to 4096 such characters that closes is
  replaced up to its closing quote, with the text after it kept. When a
  single-quoted value after a credential name has no such end on its line
  (no closing quote, or 4097 or more characters before it), where it ends
  cannot be told, so the policy fails closed and replaces the rest of the
  line: `password: 'it''s …` followed by a line break becomes
  `password: '[REDACTED]` followed by the line break, and the next line is
  kept. The 6-character floor still applies, counted the same way, so
  `password: 'it''s'` is kept. In stage 3 an apostrophe between a letter
  or digit and a letter (`it's`) does not end a single-quoted value either,
  and a value read through one is replaced when it holds 12 or more
  characters: `password: 'it's a long secret phrase'` becomes
  `password: '[REDACTED]'`, while a short phrase such as
  `token: 'it's here'` (9 characters) is kept. This reading applies to `name: '…'`, to `'name': '…'` in a dict
  repr, and to the scan for names inside other values. It runs in
  stage 2, described below, so it only adds to what the other rules
  replace.
- A credential's value that is itself an assignment with a quoted value,
  such as `api_key: token='…'`, `api_key: k: "…"` or the same inside another
  quoted value (`a='api_key: token='…'`), is replaced with the nested
  assignment: `a='api_key: token='…'` becomes `a='api_key: [REDACTED]`. The
  rule applies after a credential name and its separator. The nested head is
  a run of characters other than blanks, `,`, `;` and quotes that ends in `:`
  or `=`, with at most 4096 characters before that separator, and then at most
  16 spaces or tabs and a `'` or `"`. A single-quoted nested value honours
  `''` as above. It ends at its closing quote when a blank, `,`, `;` or the
  end of the string follows that quote. Otherwise (no closing quote on the
  line, text glued after the closing quote, or more than 4096 characters) its
  end cannot be told, and the rest of the line is replaced. The nested head,
  blanks and value together must be 6 or more characters long, so
  `api_key: k=''` is kept. One exception keeps a base64 value's `=`
  padding from reading as a nested head: when the bare run ends in `=`,
  holds more than `=`, and is followed straight away by a quote that a
  `,`, a closing bracket or the end of the string follows, and the line
  holds an odd number of that quote before the credential name, the quote
  closes the value the name sits in. Only the run is replaced, so
  `{"auth": "token=YWJjZGVmZ2g=", "note": "keep this text"}` keeps its
  `note` field (#496; before, everything after `token=` on the line was
  replaced). A name that is not a credential is not read this
  way: `x='tokenizer: model='bpe large'` and `a='b: c='d e f'` are kept.

The rules run in stages:

0. The nested values above are found in the input, before any rule changes
   it. Nothing is replaced yet.
1. Every rule as it was before `''` became an escape, unchanged and in the
   same order (only the curl rule's encoded blanks were widened, as
   described below), each over the previous rule's output. So this stage's
   output holds every redaction those rules made. Each nested value found
   in stage 0 is followed through these rules by position: text the rules
   keep moves with what they add or remove before it, and a rule's
   replacement that overlaps a nested value is taken into it whole.
   After the last rule, each nested value, as it now stands, is replaced
   with `[REDACTED]` (with nothing, when a `[REDACTED]` already touches it).
   So what these rules rewrite inside a nested value or later on its line
   (another credential, an `sk-` token, URL userinfo) cannot keep it, and
   replacing it cannot hide anything these rules read inside it, such as a
   `curl` word whose line continues, the first line of a private key, or the
   quote that closes a credential's own value.
2. The new readings, over stage 1's output. They only replace more of it
   with `[REDACTED]`, so they can never keep what stage 1 removed. Running
   them between the old rules did keep secrets: a value read with `''` as an
   escape is longer, and could take in the next credential's name, as in
   `{'note': 'abcdef'', 'password': '…'}`. In order:
   1. `'name': '…'` (a dict repr) with `''` as an escape, and with the
      fail-closed rule for a value with no clear end.
   2. `name: '…'` and `name='…'` the same way.
   3. The scan for names inside other values, with `''` as an escape.
3. The #496 readings, over stage 2's output. Like stage 2 they only replace
   more of it, so nothing the earlier stages removed is kept:
   1. The scan for credential names reads a quoted value strictly: a
      double-quoted value honours backslash escapes, a single-quoted value
      honours `''` and apostrophes inside words, text glued after the
      closing quote or a missing closing quote runs the value to the end of
      its line, all as described above.
   2. A name glued to an encoded line break, tab or form feed, or to an
      ANSI colour code, is read without the letters the encoding left at its
      start: in the JSON-encoded string `"line\napi_key=…"` the name is
      `api_key`, not `napi_key`, and the value is replaced. The encodings are
      `\n`, `\r`, `\t`, `\f`, `\v`, `\u0009` to `\u000d`, `\u0020`,
      `\x09` to `\x0d` and `\x20`, and ANSI codes such as ESC `[32m`, raw
      or written as `\u001b[`, `\x1b[`, `\033[` or `\e[`.
   3. The curl commands stage 1 does not read: a `curl` word glued to one
      of those encodings, and an argv list over several lines, described
      under curl's user flag below.
   4. The curl commands written as a YAML flow list (#498), read after
      those, also described under curl's user flag below.
   5. A dict repr's double-quoted value (#498): after a credential name in
      single quotes (`'password': "…"`), the value is read strictly as in
      reading 1, so `{'password': "abc\"defghij"}` becomes
      `{'password': "[REDACTED]"}`.
   6. Prefixed string literals (#524), described below.
   7. URL passwords read to the last `@` before the host (#540), described
      below. This reading runs over the output of every other rule.
   8. URL passwords holding a `/` (#558), described below. This reading
      runs last, over the output of reading 7.

- YAML block scalars: under `password: |` (or `>`, `|-`, `>+` and other
  indicators, optionally followed by a `#` comment), every following line
  that is blank or indented past the column where the name starts is the
  value, and the block is replaced by one indented `[REDACTED]` line. For a
  list item, `- password: |`, the name starts after the dash, so the item's
  sibling keys (`  role: admin` under `- password: |`) end the block and are
  kept. In a nested list item, `- - password: |`, the name starts after the
  last dash (#540). The header and the lines after the block are kept.
- JSON-encoded pairs inside a string value, such as a tool's `arguments`
  string: `"password": "…"` becomes `"password": "[REDACTED]"`. The value
  stays a string; it is not parsed. A JSON document escaped inside a string
  is read the same way: `{\"password\": \"…\"}` becomes
  `{\"password\": \"[REDACTED]\"}`. Its value ends at the first `\"`.
- Python dict reprs, with the name in single quotes and the value in either
  quote: `{'password': 'hunter2 secret'}` becomes
  `{'password': '[REDACTED]'}`. The value ends at the next quote of its kind
  on the same line, and then, in stage 2, a single-quoted one is
  read again as described above (`''` is an escape, and a value with no
  clear end runs to the end of the line). In stage 3 (#498) a double-quoted
  one is read again strictly: backslash escapes are honoured, so
  `{'password': "abc\"defghij"}` becomes `{'password': "[REDACTED]"}`, and
  one of 6 or more characters with no closing quote, or with text glued
  after it, runs to the end of the line: `{'api_key': "abcdefgh\"ij"}`,
  which stage 1 makes `{'api_key': "[REDACTED]"ij"}`, becomes
  `{'api_key': "[REDACTED]`. A value the `Basic` rule already
  reduced (`{'Authorization': 'Basic [REDACTED]'}`) keeps its scheme.
- Python string literals with a prefix (#524), as Python prints bytes
  headers and settings objects: `b'…'`, `rb'…'`, `u'…'`, `r'…'`, `f'…'`.
  A prefix (`b`, `r`, `u`, `f`, `rb`, `br`, `fr`, `rf`, in any letter case)
  right before the quote that opens a credential's value is part of the
  quoting: the prefix and quotes are kept and the value is replaced, so
  `{'token': b'…'}` becomes `{'token': b'[REDACTED]'}`,
  `settings(password=b'…')` becomes `settings(password=b'[REDACTED]')` and
  `{"password": u"…"}` becomes `{"password": u"[REDACTED]"}`. The name may be
  bare before a `:` or `=` (`password=b'…'`), or in quotes before a `:`, as
  a dict repr or JSON writes it, the bytes key `b'password'` included. At
  most 16 blanks may come on either side of the separator. The value is read
  as stage 3's first reading reads a quoted value: backslash escapes in a
  double-quoted value, `''` and apostrophes inside words in a single-quoted
  one, the 6-character floor, and a value with no clear end runs to the end
  of its line. After an Authorization name, a `Basic` credential loses its
  base64 and keeps its scheme, as without a prefix:
  `{b'authorization': b'Basic …'}` becomes
  `{b'authorization': b'Basic [REDACTED]'}`, and so does
  `headers[b"Authorization"] = b"Basic …"`. A byte string with no credential
  name before it (`data=b'…'`, `print(b'…')`), a name that is not a
  credential (`{'tokenizer': b'…'}`) and letters that are not a prefix
  (`x'…'`, `bb'…'`, `ub'…'`) are kept. A bare name glued to an encoded
  line break, tab or ANSI colour code is read as stage 3 reads it without a
  prefix, so `json.dumps("start\napi_key=b'…'")` and
  `\u001b[32mapi_key=b'…'` lose the value too. This reading runs last in
  stage 3 and only replaces more text, so text without such a literal is
  redacted exactly as before. In a dict repr or JSON document encoded inside
  a JSON string and carried in another string, the very last reading of
  stage 3 reads the escaped pair (`\"name\": \"…\"`) with a prefix before
  the value's quote, so `{\"password\": b\"…\"}` becomes
  `{\"password\": b\"[REDACTED]\"}` and, as without a prefix, any non-empty
  value is replaced, an Authorization value whole. Its value ends at the
  next `\"`, which may sit inside a later credential's value, so it runs
  after every other rule, on their output, and can only replace more text:
  it never hides a later credential's name from the rule that reads it. It
  reads on only at a credential's name, so a value after an innocent name
  never hides one. Text without a `\"` skips it. A doubly escaped form
  (`\\\"password\\\": b\\\"…\\\"`) is kept, as it is without a prefix.

  Limits shared with the same text without a prefix, kept by both: a
  single-quoted value holding an escaped `'` (`{'token': b'abc\'123…'}`, as
  Python prints a byte string holding both kinds of quote) is kept when
  fewer than 6 characters come before the escape; a triple-quoted value
  (`password=b"""…"""`) is kept; of adjacent literals
  (`password=b'…' b'…'`) only the first is read; and a quoted subscript name (`headers[b"x-api-key"] = b"…"`) is read only for
  Authorization's `Basic` form.
- The password in URL userinfo: `https://admin:…@db.internal/x` becomes
  `https://admin:[REDACTED]@db.internal/x`. A URL with no password is kept.
  The password runs to the last `@` before the host, as drivers read it
  (#540), so `postgres://admin:P@ss…!@db:5432/app` and
  `redis://:My@Secret#…@cache:6379` lose the whole password and keep the
  host. A password may hold blanks (`https://bob:correct horse …@host/`).
  It never crosses a line break, and one that holds a blank never
  crosses a quote or backtick, so the end of the string a URL is written in
  ends it. What follows `host:` and reads as a port (up to 5 digits and
  then a character that is not a letter, digit or `@`) does not start a
  password with blanks, so `see http://localhost:3000 or mail admin@example.com`
  is kept. This reading runs last, over the output of every other rule,
  because a longer password could take in a later credential's name whose
  value runs past the `@`. On the safe side, a later `@` on the same line,
  within 256 characters and with no `/` or quote before it, ends the
  password instead: `postgres://app:…@db:5432 user=bob@example.com` becomes
  `postgres://app:[REDACTED]@example.com`.
  A password may hold a `/` (#558), as base64 secrets do:
  `postgresql+asyncpg://u:Zx9+/…==@db:5432/anvil` becomes
  `postgresql+asyncpg://u:[REDACTED]@db:5432/anvil`. Such a password holds
  no blank, quote, backtick or `]`, and no `@` before its first `/`. From
  its first `@` after that `/` it runs to the last `@` before the next `/`,
  so `postgres://u:pa/ss@db/users/@alice` keeps `db/users/@alice`. It may
  start with one `/` (`postgres://u:/Kq2w==@db/app`), but not with two,
  which start a URL in a query (`https://a.com?next=https://b.com/@user`),
  and not after a drive letter in a file URL
  (`file://C:/app/node_modules/@babel/core`). What follows `host:` and
  reads as a port and then a path, query or fragment (1 to 5 digits and
  then `/`, `?` or `#`), or an empty port and then a query or fragment,
  does not start it, so `http://host:8080/users/@alice` is kept. The
  reading starts at the first `:` after `://` with no `/`, blank or `@`
  before it, so a URL with no such `:` is kept: an `@` in a path
  (`https://example.com/a@b`, `https://example.com/a:b@c`) or query
  (`http://host/x?u=a@b`) is not read as userinfo. A `:` in a query or
  fragment that comes before any `/` does start it, so
  `https://x.com?u=mailto:a/b@c.com` becomes
  `https://x.com?u=mailto:[REDACTED]@c.com`. On the safe side, an empty
  port or one that is not a number reads as a password too, and so does
  any word between `host:` and a `/` in a URL with an `@` after it:
  `http://host:/a@b`, `http://host:{port}/api/@me`,
  `http://${HOST}:${PORT}/a@b`, `http://host:PORT/img/logo@2x.png`,
  `git+ssh://host:org/repo.git@v1.0`,
  `docker://registry:latest/image@sha256:…` and `s3://bucket:prefix/key@v2`
  each lose the text from the `:` to the `@`. This reading runs last, over
  the output of the reading to the last `@`, so it only replaces more text.

**curl's user flag.** In a curl command, the password in `-u user:password`
is replaced and the user kept: `curl -u admin:… https://x` becomes
`curl -u admin:[REDACTED] https://x`. `-uuser:password`, `--user user:password`,
`--user=user:password` and combined short flags ending in `u` (`-su`, `-sSu`,
`-sSuadmin:…`) are covered. Only curl's flags that take no argument may come
before the `u`, so in `-ou` the `u` is `-o`'s file name and is not a user
flag. An argument without a `:` (`curl -u admin`), or with nothing after it,
names no password and is kept.

A flag counts wherever no letter, digit, `_` or `-` comes right before it, so
quotes, brackets, commas and markup do not hide it: the exec form
`HEALTHCHECK CMD ["curl", "-u", "admin:…"]`, prose such as
`'-u admin:…'` or `(-u admin:…)`, and shell spellings such as
`curl "-u" admin:…` and `curl "--user=admin:…"` are all redacted. The word
`curl` matches in any case (`Curl`, `CURL`). In a JSON-encoded string or a
Python repr, a line break or tab is the two characters `\n`, `\r` or `\t`, so
a word also starts right after one of them: a multi-line script such as
`"cd /app\ncurl -u admin:…"` in tool arguments is redacted. An encoded blank
or continuation between a flag and its argument (`-u\t admin:…`,
`--user \\\n admin:…`) is skipped as a real one is, also when the string
was encoded again, as in JSON arguments that are themselves a JSON string
inside a recorded tool call. Any run of backslashes before the letter counts:
a continuation is 3 backslashes and `n` encoded once, 6 encoded twice and 12
encoded three times (a `command` inside tool-call `arguments` inside a
`tool_calls` list). As an encoded string has
no real line break, its whole value counts as one curl line, so another
command's `-u` on a later encoded line is redacted too, and a password that
ends the encoded line takes the encoded `\n` and the start of the next line
with it. In stage 3, a `curl` word glued to any of the other encodings
stage 3 reads (`\u000a`, `\f`, `\x0c` and the rest listed above) or to an
ANSI colour code (ESC `[32m` then `curl`) counts as well, so
`echo\u000acurl -u admin:…` and a coloured `curl -u admin:…` in terminal
output are redacted.

A command written as an argv list over several lines is read in stage 3 as
one command: a JSON array with `"curl"` as one of its strings runs to the
end of the line of the `]` that closes it, and a YAML block list with `curl`
as an item (`- curl`, `- 'curl'`) runs over the list items that follow it.
The closing `]` is found by skipping the array's strings whole, reading `\"`
as an escaped quote, so a `]` inside an earlier argument (`"-d", "[1,2]"`)
or in the `[REDACTED]` marker an earlier rule wrote (after
`"Authorization: Bearer …"`) does not end the command (#497). In a YAML list
a flag's argument is the next item, so `- curl` / `- -u` / `- admin:…`
becomes `- admin:[REDACTED]`. In a JSON array the argument is read as a
shell word from the quote after the flag, as for the same array on one
line, so `["curl",` / `"-u",` / `"admin:…"]` loses everything after
`admin:` to the end of the line the `]` is on. A JSON array with no `]` is
not read this way. When the array is not a flat list of strings and bare
items (a string left open, or a nested `[` or `{` outside a string before
the closing `]`), the first `]` after `curl` ends the command instead, as
before #497, so a `-u` after a `]` inside an earlier argument of such an
array keeps its password.

A command written as a YAML flow list (#498), on one line or several, is
read in stage 3 too: a bare or single-quoted `curl` item followed by a `,`,
perhaps after blanks (`[curl , -u, admin:…]`), right after the list's `[` or after earlier items of it
(`[curl, -u, admin:…]`, `args: [sudo, 'curl', --user, "admin:…"]`). The
list ends at the `]` that closes it, found as for a JSON array: strings in
double quotes are skipped whole, reading `\"` as an escaped quote, and so is
a `[REDACTED]` marker an earlier rule wrote between items. Only this
reading skips such a marker: a JSON array (above) still ends where it did
before #498. When a nested `[`
or `{`, or a string left open, makes the list ambiguous, the first `]` after
`curl` ends it, as for a JSON array. A flag's argument is the next item,
after the `,`, or the rest of the flag's own item (`-uadmin:…`,
`--user=admin:…`, `"-u admin:…"`). The password runs from the item's first
`:` to the end of the item: a double-quoted item ends at its closing quote,
reading `\"` as an escaped quote, a single-quoted one at a `'` that is not
part of a `''` pair, and a bare one at the next `,`, without the blanks
before it. A quoted item with no closing quote runs to the list's end. The
item's quotes and the items after it are kept:
`[curl, -u, admin:…, https://x]` becomes
`[curl, -u, admin:[REDACTED], https://x]` and
`args: [curl, -u, "admin:…"]` becomes `args: [curl, -u, "admin:[REDACTED]"]`.
A list stage 1 already read on the `curl` word's line keeps stage 1's
result, so `[curl, -uadmin:…]`, where stage 1 reads the word to its end,
becomes `[curl, -uadmin:[REDACTED]`. A `curl` item preceded by prose rather
than a `[` (`use wget, curl, then -u, admin:…`) is not a list, and a `-u`
after the list's `]` is not in it.

The flag counts only on a curl line, and the line rule fails closed:

- A curl command spans from the word `curl` to the next line break that does
  not follow a backslash. A backslash before a line break continues it,
  including between the flag and its argument (`-u \` then `admin:…` on the
  next line). Nothing else ends it: quotes are not tracked, and `;`, `|`,
  `&`, backticks, `)`, sentence ends and words such as `and` or `then` end
  nothing. So a `;` in a quoted header, an `&` in an unquoted URL query
  (`curl https://x/api?a=1&b=2 -u admin:…`), an apostrophe in prose
  (`curl's basic auth`) or a flag described in prose
  (`Try curl https://api and add -u admin:…`) cannot hide a password.
- `-u` means something else to other programs (`docker run -u 1000:1000`).
  A `-u` on a line with no `curl` word, or before the `curl` word on its
  line, is kept. A `-u` of another command later on the same line is
  **redacted**: `curl https://x && docker run -u 1000:[REDACTED]` and
  `I ran curl and then ps -u root:[REDACTED]`. This false positive is
  documented and deliberate. It costs that event its replay eligibility,
  which is cheaper than a leaked password.
- The argument is read as one shell word: bare, quoted
  (`-u 'admin:s3cr3t pass'`), partly quoted (`-u admin:'s3cr3t pass'`) or
  escaped (`-u admin:p\;ss`). The user and password split at the first `:`
  of its text, quoted or not, and the quotes around the password are kept so
  the word stays balanced: `-u "admin:p@ss;w0rd!"` becomes
  `-u "admin:[REDACTED]"`. A bare word ends only at whitespace, so a
  trailing `.` or backtick goes with the password.
- A quote that does not close before the line ends is redacted to the end
  of the line, and no further: `curl -u 'admin:hunter2 and see.` loses
  everything after `admin:` on that line, and the next line is kept.
- Known gap: a quoted argument that spans lines ends the command early,
  because quotes are not tracked. In `curl -d '{` + line break + `…}' -u
  admin:…` the `-u` is on a later line, so its password is kept. Put `-u`
  before a multi-line body, or use a netrc file, to keep it out of captures.

**Credential-named header pairs.** In an object with `name` and `value` keys,
as HTTP headers are often recorded, a credential-named `name` (`Authorization`,
`X-Api-Key`, `Cookie`) has its `value` replaced. `Content-Type` and other
innocent headers are kept.

**Values shorter than 6 characters are kept** in the name-and-value forms
that come from shell exports, configs, YAML and Python reprs (`password: x`,
`TOKEN="abc"`, a YAML block of `short`, `{'password': 'xxx'}`). Short values
after a credential-looking name are far more often flags, placeholders and
enum values (`auth: none`, `token: true`) than secrets, and removing them
would destroy evidence for little protection. The floor is deliberate. For a
YAML block it counts the value's characters only: each line's text without its
indentation, trailing spaces or line break, so `password: |` over the lines
`ab` and `cd` is 4 characters and is kept.

Some forms have no floor, because the context leaves no innocent reading:

- A JSON-encoded pair (`"password": "x"`) and an escaped JSON pair
  (`\"password\": \"x\"`) have any non-empty value removed.
- A URL userinfo password and a curl `-u` password are removed at any length,
  up to 256 characters for the URL password and up to the 4096-character
  bound below for curl.
- `Basic` credentials after `Authorization`: any value of 4 or more base64
  characters on the same line is removed. Only spaces and tabs may follow
  `Basic`, so a bare `Authorization: Basic` at the end of a line leaves the
  next line alone.

**Size and layout limits let some values through.** Each pattern is bounded,
and a value beyond a bound is not fully removed:

- A double-quoted value longer than 4096 characters is kept whole, because
  its closing quote is out of reach. A single-quoted one of 4097 or more
  characters (each `''` counting as one) after a credential name is
  replaced to the end of its line instead. A bare value longer than 4096 characters, and
  a `Basic` credential longer than 4096 base64 characters, lose their first
  4096 characters and keep the rest. So does a curl `-u` password longer
  than 4096 characters, quoted or not, and an unclosed quote in a `-u`
  argument removes at most 4096 characters after the `:`.
- A name longer than 128 characters, or more than 16 spaces or tabs on either
  side of the `=` or `:`, is not recognised as a named assignment.
- A YAML block header indented more than 64 columns (before any list dash),
  after more than 64 list dashes, or with a quoted name such as
  `"db_password": |`, is not recognised, and its block is kept.
- A URL password longer than 256 characters is kept, and so is one that
  holds a blank and starts like a port (`https://bob:123 horse…@host/`).
  A password holding a `/` is kept when it starts like a port and a path
  (`https://bob:1234/x…@host/`), holds a blank, quote, backtick or `]`, or
  has more than 256 characters before its first `/` or between that `/`
  and the next `@`, or starts with `//` (one random base64 password in
  4096). One with more than 256 characters after that `@`, or with an
  `@` before its first `/` (`postgres://u:P@ss/word@db`), keeps the part
  after that `@`. So does one with an `@` and then another `/` before the
  host (`postgres://u:ab/cd@ef/gh@db/app` keeps `ef/gh@db/app`). Read to
  the last `@`, it could not keep the host of
  `postgres://u:pa/ss@db/users/@alice`, and SQLAlchemy's `make_url` reads
  the first URL's password as `ab/cd` and its host as `ef`.
- A URL password that holds a blank and follows a credential assignment
  across a JSON-encoded line break (`PGPASSWORD=…\nDATABASE_URL=postgres://bob:correct horse@db`)
  keeps the part after the blank: the assignment's value takes in the URL's
  scheme and user first.
- An escaped JSON value ends at its first `\"`, so a password holding an
  escaped quote (`\"password\": \"hunter2\\\"secret\"`) keeps the part
  after it. JSON escaped twice (`\\\"password\\\": …`) is not recognised.
- For curl, `--proxy-user`/`-U` is not covered, nor Windows `^` line
  continuation, nor a command recorded as structured data where each word is
  a separate string value (a JSON array `["curl", "-u", "admin:…"]` sent as
  an array, not as text), since each value is read on its own. The same list
  written as text is redacted, on one line or, since #496, as a
  pretty-printed JSON array of strings (with the limit on nested arrays and
  objects above) or a YAML block list, and since #498 as a YAML flow list
  (`[curl, -u, admin:…]`). A flow list nested in another list or holding a
  map (`[curl, [x], -u, admin:…]`) ends at its first `]`, so a flag after
  that keeps its password.
  A curl command inside a JSON-encoded string reads `\"` as an escaped
  quote, so a quoted password holding a space (`-u \"admin:s3cr3t pass\"`)
  keeps the part after the space.

Stages 0 and 2 are skipped where they cannot match, so text that holds no
credential assignment costs what it did before `''` became an escape. That is
most of what an agent records: a server must take an SDK batch of a few
megabytes within the SDK's one-second request timeout. Every credential name
holds `auth`, `token`, `secret`, `pass`, `credential`, `cookie`, `key`,
`bearer` or `pwd` in some letter case, and every nested value and stage-2
reading starts at a name followed by `:` or `=`. Text without both skips
stages 0 and 2. With no nested value to follow, stage 1 runs as plain text
replacements, without tracking positions. Text
with no quote skips stage 0, and text with no `'` skips stage 2's first two
readings. Without a `'`, stage 2's last scan reads values as stage 1's last
rule does, so when that rule replaced nothing and stage 0 found nothing, stage
2 is skipped too. The result is the same either way.

Stage 3 is skipped the same way. Its curl part runs only on text that holds
a `:` and a `curl` word glued to what comes before it or quoted or alone at
the end of its line, as an argv item is. Its flow-list part runs only on
text that holds a `:`, a `[` and a `curl` word with a `,` after it, and its
dict-repr reading only on text that may hold a credential assignment and
holds both kinds of quote. Its prefixed-literal reading (#524) runs only
on text that may hold a credential assignment and holds a `:` or `=`, at
most 16 blanks and a prefix with a quote after it. Its scan for credential names runs
only on text that may hold a credential assignment and holds a quote, a
backslash or an ESC character, and it does not look for the names again:
the last scan of stage 2 (or of stage 1, when stage 2 is skipped and stage 1
changed nothing) notes each name stage 3 may read differently, a credential
name with a quote after it whose value stage 2 did not already read the same
way, or a name glued to an encoding, and stage 3 reads only those. On the
benchmark texts of #491 (a large event, JSON tool arguments, a log line and
a model response) the policy costs within 5% of what it did before #496,
and within 7% of what it did before #498 on those texts and a Python repr
of tool arguments. With the prefixed-literal reading (#524) that benchmark's
realistic mix costs within 2% of what it did before; a workload made only of
Python dict reprs with bytes values costs about 16% more, about 6
microseconds an event.

Stage 1 skips its rules the same way (#500). A rule that reads a name runs
only on text that may hold a credential assignment, the YAML block rule
only on such text with a `|` or `>`, and each token pattern only on text
that holds its fixed start (`sk-`, `AKIA` or `ASIA`, `gh` and its letter
and `_`, `xox`, `eyJ`, `bearer` in any case). The private-key rule needs
`PRIVATE KEY-----`, the Basic rule `author` and `zat` in any case, the curl
rule `curl` in any case and the URL rule `://`. A scan for credential
names, as stage 1's last rule, stage 0, stage 2's last scan and stage 3
make, no longer stops at every name followed by `:` or `=`: it finds the
credential name parts in the text in lower case and reads only the names
that hold one, which are the only names it acts on. A name is a whole run
of name characters, so no name starts inside another, and the scan finds
the same names and resumes at the same places. Text whose lower case is a
different length (it holds a character such as `İ`) is scanned for every
name as before. The result is the same either way: on the #491 corpus, the
strings of both capture-policy test files, 225,000 generated texts over
five seeds and the events of `benchmarks/redaction.py`, `_redact_values`
and `enforce` return exactly what they did before #500, and
`sdk/python/tests/data/capture_policy_frozen.json` keeps a sample of those
outputs as a test. On that benchmark's realistic mix (10 KB messages, JSON
tool arguments, model responses, log lines and shell commands, about 4 MB a
batch) a batch's redaction takes about 55% less time, and every kind of text
takes less.

Every pattern is bounded, so scanning stays linear in the length of the string
however it is crafted. YAML blocks are walked line by line rather than with a
regex, and each scan resumes after the lines it walked. The tests in
`server/tests/test_capture_policy.py` time each pattern on adversarial input
such as long runs of `a="`, unterminated quotes, repeated block headers,
deep indentation, long query strings, many `a=b&` pairs and nested `x=y=z`
chains, and 1 MB runs of repeated `curl -u`, `'password': '`,
`\"password\": \"` and `headers["Authorization"] = "Basic `, unclosed quotes
after `curl`, long runs of backslash-continued lines and of user flags, and
`curl` words on every line, and 1 MB runs of `''` and `'''`, of
`password: 'x''`, of nested assignments such as `a='b: c='` and
`a='api_key: c='`, of unclosed single-quoted values, and of backslashes after
a curl user flag, and 1 MB and 2 MB runs of dict-repr pairs such as
`'n': 'abcdef'', ` and of inputs for stage 2: chained names
(`x=password: api_key: abcdef='`), markers before a quote, nested values
after a marker and separators that cross a line, and 1 MB and 2 MB runs of
nested values: unclosed, closed, glued to more text, holding tokens that
stage 1 replaces, and with nested heads of 4096 characters, and, for
stage 3 (#496), 1 MB and 2 MB runs of escaped double quotes, apostrophes,
contractions, quoted values with glued text, ANSI codes, encoded line breaks
before `curl` and before names, JSON and YAML argv lists, and base64 values
before a closing quote, and (#498) 1 MB and 2 MB runs of YAML flow lists,
open and closed, of flags and items in one list, of single-quoted and
escaped-quote items, of `curl` items after other items, and of dict-repr
values with escaped quotes, glued text and innocent names, and (#524)
512 KB and 1 MB runs of prefixed literals: open, short, glued to more
text, with innocent names, long quoted names, contractions, escaped quotes
and `Basic` credentials, JSON-escaped pairs, open and closed, and names
glued to an encoded break or ANSI code, and (#540) 512 KB and 1 MB runs of
URL passwords that are long, blank, empty, short, all `@` or start like a
port, and of YAML headers and blocks under 40 list dashes, and (#558) 64 KB
and 1 MB runs of URL passwords holding `/`: long, short, long on either side
of the `/` or the `@`, all `@`, port-like, without an `@`, starting with one
or two `/`, and after a drive letter in a file URL. Stage 0 is one
pass over the input: it reads each run of bare characters once however many
names start in it, consumes each nested value it finds, and finds the line
end it needs once per line. Following the nested values through stage 1 walks
each rule's replacements and the nested values once, side by side. Stage 2 is
a fixed number of passes over stage 1's output. A single-quoted value reads
its `''` pairs possessively, so a failed match never backtracks through them,
and a value that runs to the end of its line is consumed with it. The curl
rule finds each curl line's end with one
search for a line break, reads each user flag's argument once, resumes the
flag search after that argument, and looks for the next `curl` only after the
end of the line. The last scan for names inside innocent values
reads each name once: an innocent one resumes the scan after its `=` or `:`, and a value is read only
after a credential name. Stage 3 reads each name stage 2 noted once, reads
at most 4096 characters of its value possessively, and consumes a value it
replaces. Its curl part looks for a JSON array's `]` once and remembers
it, or that there is none, walks a YAML list's lines once, resumes after
each command, and looks for an encoding before a glued `curl` word or name
in a window of 48 characters. The prefixed-literal reading tries each
separator once, reads the name before it in at most 146 characters, and
consumes a value it replaces. The escaped prefixed pair reading, which
needs a `\"` in text that may hold a credential assignment, resumes after
an innocent name at its value's quote, and a value holds no `\"`, so it
reads each value at most twice and consumes one it replaces. The URL
password read to its last `@` starts only at a scheme, reads at most 256
characters of user and 256 of password, and resumes after each password it
replaces. The URL password holding a `/` starts only at a scheme too, reads
at most 256 characters before its `/`, 256 more to its first `@` and 256
after it, and resumes after each password it replaces.

Nesting is walked to a bounded depth. A payload too deep to inspect is
rejected rather than stored unexamined — the policy never stores what it could
not read.

## What it does to what it removes

A removed value is replaced with `[REDACTED]`, never dropped. A dropped field
is indistinguishable from one that was never sent, which turns a redaction into
a silent falsification of the record.

Each removal is recorded as a JSON pointer in the event's `redactions` array,
so a reader can see exactly what was taken and from where. Pointers the client
declared are preserved; the server's are merged with them.

The declared list is stored and exported as is, so it is checked rather than
scrubbed. Every entry must be an RFC 6901 JSON pointer below the root (a
string that starts with `/` and uses `~` only in `~0` and `~1`). An entry
that holds a credential-shaped value is also refused, even if it is a valid
pointer. The event is rejected with `400 invalid_request` rather than stored,
because rewriting the list would falsify what the client said it had removed.
The server does not check that a declared pointer resolves to a field in the
payload, since the field it names may already have been removed before export.

Any event the server redacted loses replay eligibility: `replay_safe` combines
with `and` and is never granted by the server. Replaying a `[REDACTED]`
placeholder would fabricate evidence of an exchange that never happened.

## Errors never quote the payload

`PolicyError` messages describe the rule that failed and never include the
value that triggered it. An error that names what it rejected copies the exact
secret into application logs and into the client's HTTP response — the two
places the policy exists to keep it out of.

## Limits

This is pattern matching. A secret in an unexpected shape, in a field named
nothing in particular, survives until the policy is updated. The canary tests
in `server/tests/test_postgres_integration.py` measure the policy against real
PostgreSQL storage and a real exported archive, but measuring is not proving.
Treat recordings as sensitive regardless, as the
[threat model](threat-model.md) requires.
