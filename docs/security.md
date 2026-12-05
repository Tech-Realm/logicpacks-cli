# Security

What lp promises: a key VALUE is never in a command line, a log, the registry, a ticket, git, or a markdown file.

- **Vault.** Values are encrypted on disk (`~/.logicpacks/vault.bin`: AES-256-GCM from the `cryptography` library, key derived
  with HKDF-SHA256; see SECURITY-CRYPTO.md).
  The master key is in the OS keychain (macOS Keychain, Windows Credential Manager, libsecret on Linux; a 0600 file only when none exists).
  `keys.json` holds names, masked hints, hosts and packs only.
- **Input.** `lp key add` reads from a hidden prompt or stdin, never from arguments.
- **Use.** Programs get `lp_sealed_*` placeholders. keyd (127.0.0.1 only) swaps them only for hosts the key allows, and only for
  sessions that `lp run` opened; responses are scrubbed (raw, URL-encoded and base64 forms). Control calls need a secret from
  `~/.logicpacks/keyd.json` (0600).
- **Scanning.** `lp scan` (and the pre-commit hook, `lp push`, `lp pack lint`) refuse secret-looking values. The registry scans every
  request body and query with the same rules and answers 422 on a hit. Values are shown masked (`sk-…f3Q`).
- **Identity.** `lp login` makes an Ed25519 key per machine (sealed in the vault); every registry request is signed
  (method, path, time, body hash; 5 minute window). Reviews and key invites are signed with it too.
- **Teammates.** A shared key is used through the owner's keyd only. The registry issues signed tickets (15 minutes at most); the
  owner's keyd checks signature, expiry, revocations, its own grant record, hosts, packs and rate before injecting.
  Revoke, unshare and `lp key kill` take effect on the next request.
- **Registry.** Stores handles, public keys, space/pack metadata, pack files you push (secret-scanned), invites, grants and
  masked key metadata. Never values. Logs hold method, path, status and time only.
- **Known limits.** `--inject` exposes real values to the child process (logged and flagged). A teammate's request content is
  visible to the owner's keyd while it is forwarded. Anyone with your OS account can use your keys through keyd.
