# Contributing

Bug reports and small, focused fixes are welcome. For anything larger, open an issue first.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -m "not integration"
ruff check . && ruff format --check .
```

`pytest -m integration` needs the language toolchains and Docker, and skips what is
missing. Some tests time very short commands, so run them without other heavy work.

## What we keep

- **Measure, don't advise.** Reports state numbers and their reliability. They never tell
  the agent what to change.
- **Withhold rather than mislead.** If a number can't be trusted, leave it out and say why.
- **Keep responses small.** Every field costs the caller tokens on every call.

## Contributor agreement

The project is owned by Yasar Ayhan Kaya. The first time you contribute, please agree to
the [CLA](CLA.md) in your pull request. You keep the copyright in your work and allow the
owner to relicense it, including in commercial editions. Merged contributions to this
repository stay available under Apache-2.0. Contributing does not create a right to payment
or a share of the project. Check that your employer lets you contribute.
