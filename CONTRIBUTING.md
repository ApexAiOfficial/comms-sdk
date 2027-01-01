# Contributing

Thank you for looking. Bug reports, clearer documentation and small fixes are welcome.

- **A bug or an idea:** open an issue. Leave out keys, tokens and customers' data.
- **A security problem:** write to support@apexaiofficial.com ([SECURITY.md](SECURITY.md)).
- **The service itself** (your workspace, the console, a new API operation): write to
  support@apexaiofficial.com. This repository holds only the Python client for
  Comms Bot.

## Set up

Python 3.11 or newer.

```console
git clone https://github.com/ApexAiOfficial/comms-sdk
cd comms-sdk
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-dev.txt
```

## Check your change

These are the checks CI runs:

```console
python tools/generate.py --check   # the generated code matches the contract
python tools/docs.py --check       # the README's tables match the code
ruff check . && ruff format --check .
mypy
pytest
python tools/check_package.py      # builds the package, tests it, installs it
python tools/mutate.py             # breaks each guard and expects a test to fail
```

The tests need no key and no network: they run against a local server that checks every request and
answer against the API contract.

## Good to know

- `models.py`, `_operations.py` and `_methods.py` are generated from
  `contracts/api-v1.openapi.json`. Change `tools/generate.py`, then run it; never edit them by hand.
  Where a text of the contract is wrong, `CORRECTIONS` there corrects the docstring. The contract file
  stays as it was published.
- The contract does not name scopes. `contracts/SCOPES.json` is a copy of the ones the API guide
  publishes, and the tests hold `scopes.py` to it. With a new contract, compare it with the guide first.
- The tables between `<!-- generated -->` markers in the README come from `tools/docs.py`.
- A new guard (a check that keeps a key safe or a message from being sent twice) comes with a test
  and a mutant in `tools/mutants.json`.
- The client depends on `httpx` and `pydantic` only, and stays that way.
- No helper may hide an approval, repeat a request that could act twice, or guess a state the API
  did not give.

By contributing you agree that your work is licensed under [Apache-2.0](LICENSE).
