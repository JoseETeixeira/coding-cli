# Third-party code

Parts of `eventlog/redact.py` come from [ReMe](https://github.com/agentscope-ai/ReMe), commit `2767836`, file `reme/steps/evolve/capture_policy.py`, lines 23 and 29–81.
The [Apache License 2.0](LICENSES/ReMe-Apache-2.0.txt) applies to those parts.
The module lists the changes to the patterns and the additional functions.

The MIT license at the repository root covers the original contributions.
Install external packages separately under their own licenses. The WhatsApp bridge lists its dependencies in `agentscope_hub/whatsapp/package-lock.json`.

The adapted skills `code-review` and `domain-modeling` by Matt Pocock and
`ponytail` by DietrichGebert retain their MIT licenses and copyright notices.
Each directory contains `LICENSE.upstream` and the source revision in `UPSTREAM.json`.
