"""Local STATEFUL mocks for a project's APIs (Stripe, OpenAI, email, generic REST): `logicpacks mock up|down|reset|state|
seed|logs|tick|wire|unwire`.

One 127.0.0.1 server per project, state in sqlite at .logicpacks/.mock/state.db (git-excluded). Writes persist: change an
order, refresh, it is still changed; a confirmed payment_intent stays succeeded across `lp down` / `lp up`; `lp mock reset`
restores the seed. Every response carries `X-LogicPacks-Mock: 1`. Mock keys look like `sk_test_lpmock_<rand>` /
`sk-lpmock-<rand>`; real keys are refused (and never logged). Nothing here talks to the internet.
"""
MOCK_HEADER = "X-LogicPacks-Mock"
MOCK_KEY_MARK = "lpmock"
