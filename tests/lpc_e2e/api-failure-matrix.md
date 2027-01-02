# lpc vs LogicPacks API failure modes (tests/lpc_e2e/test_api_failure_modes.py)

Modes: rate_limited = 429 + Retry-After on every call but /v1/health, /status and lpd's probe (the limiter, all routes); expired = 401 token_expired on every call that needs a sign-in (the key or signature is too old); public routes answer; no_credits = every balance is 0 (account, check, probe, /v1/credits): spending answers 402 (gateway out_of_credits, GPU); no_credits_stale = baseline; partial = health 200, but the routes in outage_paths (default /v1/lpc/account) answer 503: a partial outage; slow = every call but /__fake waits slow_s first (set_mode('slow', slow_s=8) is the 8 s answer)

| mode | command | exit (documented) | s | verdict | what lpc said / problems |
|---|---|---|---|---|---|
| ok | whoami | 0 (0) | 0.14 | pass |  |
| ok | gen_image | 0 (0) | 0.16 | pass |  |
| ok | gpu_prices | 0 (0) | 0.1 | pass |  |
| ok | share | 0 (0) | 0.56 | pass |  |
| ok | spaces_sync | 0 (0) | 0.33 | pass |  |
| ok | spaces_ls | 0 (0) | 0.16 | pass |  |
| rate_limited | whoami | 0 (0) | 0.15 | pass | The account did not answer (the API answered 429): showing what lpc knew last. |
| rate_limited | gen_image | 1 (7) | 6.16 | known (M4 lp/lpc/cmd_gen.py) | no image model you can use here. Add your own key (lp keys add OPENAI_API_KEY, GEMINI_API_KEY, REPLICATE_API_TOKEN or FAL_KEY, or set one in -- exit 1, documented 7; does not say it plainly (wanted /too many/rate.?limit/wait \d+/retry/429/) |
| rate_limited | gpu_prices | 1 (7) | 0.12 | known (M5 lp/gpurent (cmd_prices / lp/lpc/cmd_gpu.py)) | could not get GPU offers:   LogicPacks credits: LogicPacks GPU: Too many requests. Wait 30 s and try again. -- exit 1, documented 7 |
| rate_limited | share | 0 (0) | 0.65 | known (M7 lp/lpc/share.py) | temporary link (trycloudflare), our own links come back when LogicPacks API is online -- does not say it plainly (wanted /too many/rate.?limit/wait \d+/retry/429/); why is null (the person is not told why there is no link of ours) |
| rate_limited | spaces_sync | 1 (7) | 0.38 | known (M15 lp/lpc/cmd_spaces.py) | registry POST /v1/ledgers: 429 Too many requests. Wait 30 s and try again. -- exit 1, documented 7 |
| rate_limited | spaces_ls | 0 (0) | 0.17 | pass |  |
| expired | whoami | 0 (3) | 0.14 | known (M14a lp/lpc/cmd_login.py whoami) | The account refused this computer's key (That LogicPacks key has expired.): run `lpc login --force`. -- exit 0, documented 3 |
| expired | gen_image | 1 (3) | 0.15 | known (M4 lp/lpc/cmd_gen.py) | no image model you can use here. Add your own key (lp keys add OPENAI_API_KEY, GEMINI_API_KEY, REPLICATE_API_TOKEN or FAL_KEY, or set one in -- exit 1, documented 3; does not say it plainly (wanted /expired/sign in again/lpc login/) |
| expired | gpu_prices | 0 (0) | 0.1 | pass |  |
| expired | share | 0 (0) | 0.6 | known (M7 lp/lpc/share.py) | temporary link (trycloudflare), our own links come back when LogicPacks API is online -- does not say it plainly (wanted /expired/sign in again/lpc login/); why is null (the person is not told why there is no link of ours) |
| expired | spaces_sync | 1 (3) | 0.34 | known (M15 lp/lpc/cmd_spaces.py) | registry POST /v1/ledgers: 401 signature expired: sign in again (lpc login) -- exit 1, documented 3 |
| expired | spaces_ls | 0 (0) | 0.17 | pass |  |
| no_credits | whoami | 0 (0) | 0.14 | pass |  |
| no_credits | gen_image | 3 (7) | 0.14 | known (M4 lp/lpc/cmd_gen.py) | No studio credits left on @lpqa_fake (add credits, or use your own key (lp keys add replicate/openai)). / lpc login, or lp keys add OPENAI_A -- exit 3, documented 7 |
| no_credits | gpu_prices | 9 (0) | 0.07 | known (M5 lp/gpurent/providers.py PoolRental.ready) | LogicPacks credits: No gpu credits left on @lpqa_fake (add credits, or use your own Vast key (lp keys add vast)). -- exit 9, documented 0; no GPU offers listed |
| no_credits | share | 0 (0) | 0.65 | pass |  |
| no_credits | spaces_sync | 0 (0) | 0.37 | pass |  |
| no_credits | spaces_ls | 0 (0) | 0.18 | pass |  |
| no_credits_stale | whoami | 0 (0) | 0.17 | pass |  |
| no_credits_stale | gen_image | 1 (7) | 0.21 | known (M4 lp/lpc/cmd_gen.py + lp/studio.py) | Allowance: No AI tokens left. Apply for an AI grant: https://logicpacks.io/access?request=ai More AI: the plan or pay-as-you-go at https://l -- exit 1, documented 7; does not say it plainly (wanted /studio credit/credits? (left/ran out)/out of credits/not enough/) |
| no_credits_stale | gpu_prices | 0 (0) | 0.12 | pass |  |
| no_credits_stale | share | 0 (0) | 0.58 | pass |  |
| no_credits_stale | spaces_sync | 0 (0) | 0.37 | pass |  |
| no_credits_stale | spaces_ls | 0 (0) | 0.18 | pass |  |
| partial | whoami | 0 (0) | 0.17 | pass | The account did not answer (the API answered 503): showing what lpc knew last. |
| partial | gen_image | 0 (0) | 0.18 | pass |  |
| partial | gpu_prices | 0 (0) | 0.13 | pass |  |
| partial | share | 0 (0) | 0.59 | pass |  |
| partial | spaces_sync | 0 (0) | 0.33 | pass |  |
| partial | spaces_ls | 0 (0) | 0.17 | pass |  |
| slow | whoami | 0 (0) | 2.12 | pass | The LogicPacks API is not answering (http://127.0.0.1:63393): showing what lpc knew last; own keys keep working. |
| slow | gen_image | 1 (4) | 6.17 | known (M4 lp/lpc/cmd_gen.py) | no image model you can use here. Add your own key (lp keys add OPENAI_API_KEY, GEMINI_API_KEY, REPLICATE_API_TOKEN or FAL_KEY, or set one in -- exit 1, documented 4; does not say it plainly (wanted /not answering/did not answer/timed? ?out/knew last/unavailable/503/) |
| slow | gpu_prices | 0 (0/4) | 8.14 | pass |  |
| slow | share | 0 (0) | 4.6 | known (M7 lp/lpc/share.py) | temporary link (trycloudflare), our own links come back when LogicPacks API is online -- does not say it plainly (wanted /not answering/did not answer/timed? ?out/knew last/unavailable/503/); why is null (the person is not told why there is no link of ours) |
| slow | spaces_sync | 0 (0/4) | 16.24 | pass |  |
| slow | spaces_ls | 0 (0) | 4.21 | pass |  |

Known product gaps (strict expected failures; owner: what):

- expired / gen_image: M4 lp/lpc/cmd_gen.py: 401 token_expired becomes 'no image model you can use here ... (lp login)' with exit 1; should say the sign-in expired (lpc login) with exit 3
- expired / share: M7 lp/lpc/share.py: a quick tunnel with why null: not told the sign-in expired (lpc login brings our own links back)
- expired / spaces_sync: M15 lp/lpc/cmd_spaces.py: words are right (401 signature expired: sign in again) but exit 1; should be 3 (not_signed_in)
- expired / whoami: M14a lp/lpc/cmd_login.py whoami: an expired key gives exit 0 with signed_in true and a note; the documented code for 'needs lpc login' is 3
- no_credits / gen_image: M4 lp/lpc/cmd_gen.py: 'No studio credits left' (the account route) exits 3 not_signed_in; out of credits is 7 (limit)
- no_credits / gpu_prices: M5 lp/gpurent/providers.py PoolRental.ready: 0 GPU credits makes `gpu prices` fail with exit 9 missing_dependency; prices are public and spend nothing (expected: the offers, exit 0)
- no_credits_stale / gen_image: M4 lp/lpc/cmd_gen.py + lp/studio.py: the gateway's 402 out_of_credits on an image becomes exit 1 'Allowance: No AI tokens left. Apply for an AI grant': wrong credit kind (Studio) and wrong code (7 limit)
- rate_limited / gen_image: M4 lp/lpc/cmd_gen.py: a 429 on /ai/v1/models waits GATEWAY_WAIT (6 s), then says 'no image model you can use here ... sign in (lp login)' with exit 1; should be exit 7 with the Retry-After wait
- rate_limited / gpu_prices: M5 lp/gpurent (cmd_prices / lp/lpc/cmd_gpu.py): the words are right (Too many requests. Wait 30 s) but the exit is 1 (error); a 429 is 7 (limit)
- rate_limited / share: M7 lp/lpc/share.py: falls back to a quick tunnel but why is null: the person is not told the API rate-limited the mint (note says 'when LogicPacks API is online', which it is)
- rate_limited / spaces_sync: M15 lp/lpc/cmd_spaces.py: words are right (429 Too many requests. Wait 30 s) but exit 1; should be 7 (limit)
- slow / gen_image: M4 lp/lpc/cmd_gen.py: the 8 s API ends in exit 1 'no image model you can use here'; should be 4 api_unavailable (the API is not answering)
- slow / share: M7 lp/lpc/share.py: the mint times out (4 s) and a quick tunnel starts, but why is null: not told the API did not answer
