# Contributing

Open an issue before changing a frozen contract or a live Resolve write path.
Ordinary fixes can be submitted directly with focused tests.

Run these checks before a pull request:

```bash
python3 scripts/verify_contract_set.py
python3 -m unittest discover -s tests -p 'test_*.py'
swift test --package-path macos/MontageAgent
zsh -n start_resolve_agent.sh scripts/build_macos_app.sh
```

Swift tests run serially. Do not include media, databases, extracted frames,
model weights, run receipts, local MCP configuration or generated app bundles.

A breaking Mac/Windows interchange change requires a new major contract set.
Do not update `contracts/CONTRACT_SET.json` merely to accept unintended schema
drift.
