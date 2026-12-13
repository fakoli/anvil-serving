# Anvil Memory commands

The owner can preview a personal bank for an exact principal:

```sh
anvil-serving memory bank create --principal PRINCIPAL
```

Review the returned receipt and confirm that exact preview:

```sh
anvil-serving memory bank create --confirm --receipt RECEIPT
```

Confirmation accepts only the receipt and `--confirm`. Inspect an operation
receipt with `anvil-serving memory bank show --receipt RECEIPT`. The owner
commands and access management are described in [Hindsight](../HINDSIGHT.md#owner-commands).
