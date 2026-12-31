# Reverse-engineered free LLM endpoints

Verified 19 December 2026 against live traffic from a headless Chrome capture, then replayed with plain `curl` on this machine. Every command below was run and its real output is quoted. No placeholders except values that are genuinely per-session, marked as such.

## Verdict

| Site | curl-able? | Blocker |
|---|---|---|
| talkai.info | **Yes** | Altcha PBKDF2 proof-of-work, solvable in ~10 ms |
| andisearch.com | **Yes** | None beyond a browser UA |
| api.overchat.ai | **Yes** | None beyond three static headers |
| api.deepai.org | **Yes** | None |
| nottrackai.com / notrack.ai | **Yes** | Browser UA required |
| duck.ai | Partly | Model list yes, chat is a 418 image CAPTCHA |
| chat.z.ai | Partly | Guest JWT yes, completion needs an Aliyun slide captcha |
| chat.qwen.ai | Partly | Model list is public, completions need a login |
| iask.ai | Partly | Phoenix LiveView socket, only pre-answered pages are fetchable |
| gptgo.ai | No | Cloudflare Turnstile token minted in-browser |
| llmplayground.net | No | Guest access disabled server-side |
| chatcompare.ai | No | OAuth PKCE pairing + `ccmcp_` bearer key |
| unlimitedai.org | No | Cloudflare interstitial on every path |
| chatbot.app | No | Firebase / Google SSO |
| freellmplayground.com | No | Not a proxy — signup funnel for LangFast |

---

## talkai.info

Five steps: page for cookies and CSRF, challenge, solve, verify, stream. The proof-of-work is the site's own check and is cheap to satisfy.

```bash
UA="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
J=/tmp/talkai.jar; rm -f $J

PAGE=$(curl -s -c $J -b $J -A "$UA" https://talkai.info/chat/)
CSRF=$(printf '%s' "$PAGE" | grep -o 'name="csrf-token" content="[^"]*"' | head -1 | cut -d'"' -f4)
curl -s -c $J -b $J -A "$UA" https://talkai.info/chat/challenge > /tmp/chal.json
ALTCHA=$(python3 /tmp/solve_altcha.py /tmp/chal.json)

curl -s -c $J -b $J -A "$UA" -H "X-CSRF-TOKEN: $CSRF" -H 'Accept: application/json' \
  -H 'Content-Type: application/json' -X POST "https://talkai.info/chat/verify?lang=en" \
  -d "{\"altcha\":\"$ALTCHA\"}"

curl -s -N -c $J -b $J -A "$UA" -H "X-CSRF-TOKEN: $CSRF" -H 'Accept: application/json' \
  -H 'Content-Type: application/json' -X POST "https://talkai.info/chat/stream" \
  -d "{\"request_id\":\"$(cat /proc/sys/kernel/random/uuid)\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with exactly: pong\"}]}"
```

`/tmp/solve_altcha.py`:

```python
import sys, json, base64, hashlib, struct

ch = json.load(open(sys.argv[1]))
p = ch["parameters"]
nonce, salt, c = bytes.fromhex(p["nonce"]), bytes.fromhex(p["salt"]), 0
while True:
    h = hashlib.pbkdf2_hmac(
        "sha256", nonce + struct.pack(">I", c), salt, p["cost"], p["keyLength"]
    ).hex()
    if h.startswith(p["keyPrefix"]):
        print(
            base64.b64encode(
                json.dumps(
                    {
                        "challenge": {"parameters": p, "signature": ch["signature"]},
                        "solution": {"counter": c, "derivedKey": h, "time": 0},
                    },
                    separators=(",", ":"),
                ).encode()
            ).decode()
        )
        break
    c += 1
```

Real output:

```
{"verified":true}
event: ready
data: {"remaining":9,"attachment_truncated":false,"model_id":"gpt-6-luna","model_name":"GPT-6 Luna","provider":"openai"}

event: delta
data: {"text":"pong"}

event: done
data: {"text":"pong","code":"ok","cost":"0.000004","model_version":null}
```

- Response format: SSE with three named events, `ready` (quota + model), `delta` (`{"text":…}` per chunk), `done` (full text, `code`, `cost`). No `[DONE]` sentinel.
- Session state: `talkai_intl_session` and `XSRF-TOKEN` cookies from the first GET, plus the CSRF meta tag. The verified grant lives in that session and covers later streams until the daily quota runs out (`remaining: 9` per session here).
- Gotchas: the PBKDF2 salt and nonce are **hex-decoded**, and the counter is uint32 **big-endian** appended to the decoded nonce. Any other encoding yields `{"verified":false}`. Missing `X-CSRF-TOKEN` gives Laravel's 419 page.
- Model is server-selected; the request body has no model field. Quota is small — do not loop.

## andisearch.com

```bash
UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36'
TOKEN=$(curl -sS https://andisearch.com/api/token -H "User-Agent: $UA" -H 'Referer: https://andisearch.com/' | sed -E 's/.*"token":"([^"]+)".*/\1/')

curl -sS -X POST https://andisearch.com/api/search \
  -H "User-Agent: $UA" -H 'Referer: https://andisearch.com/' \
  -H 'Content-Type: application/json' -H "X-API-Token: $TOKEN" \
  --data-binary '{"inputTranscript":"What is the capital of France?","sessionId":"0e7c4d3e-8c0b-4c1a-9d1f-6a2b5c8d9e10","requestAttributes":{"compress":"false","maxPayloadSize":"200000"},"sessionAttributes":{}}'
```

Real output: `HTTP 200`, `application/json`, ~40 KB.

```json
{"sessionState":{"dialogAction":{"type":"Close","fulfillmentState":"Fulfilled"},"intent":{"name":"InstantAnswerIntent"},
 "sessionAttributes":{"currentSearchResult":"{\"results_type\":\"Answer\",\"answer\":\"The capital of France is Paris…\",\"answer_metadata\":{\"citations\":[\"https://www.britannica.com/…\"],\"confidence\":0.72}}","searchQuery":"What is the capital of France?","resultCount":"20","format":"json"}},
 "messages":[{"contentType":"PlainText","content":"The capital of France is Paris. Situated in the north-central part of the country, Paris is France's center of commerce and culture."}]}
```

- Answer: `messages[0].content`, or `sessionState.sessionAttributes.currentSearchResult.answer` (a JSON string) when the intent is `ExplainIntent` and no message is returned.
- Session state: `X-API-Token` from the anonymous `/api/token`, format `<32 hex>.<epoch-ms>.<64 hex>`, roughly 12 hours, reusable. `sessionId` and `sessionAttributes` are yours to generate — pass them back for follow-ups.
- Gotchas: the WAF 403s a bare curl UA and a missing Referer. Full result set, news, images and social results ride inside the `currentSearchResult` string.

## api.overchat.ai

```bash
curl -sS -N https://api.overchat.ai/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Device-Platform: web' \
  -H 'X-Device-Uuid: 3f1c9a7e-6b2d-4c8f-9e15-2a4b7d0c8e61' \
  -H 'Origin: https://overchat.ai' \
  -d '{"chatId":"8c2f5b63-1d4e-4a7b-9f30-6e1a2c3b4d50","model":"openai/gpt-4o","messages":[{"role":"user","content":"What is 17 multiplied by 3? Answer with just the number."}],"personaId":"gpt-4o-landing","stream":true}'
```

Real output: `HTTP 201`, `text/event-stream`, 6,310 bytes.

```
data: {"id":"gen-1797661781-tl64ZP3SNg8I6hEywRYu","object":"chat.completion.chunk","created":1797661781,"model":"openai/gpt-6-luna","provider":"Azure","choices":[{"index":0,"delta":{"content":"-character respo","role":"assistant"},"finish_reason":null}]}
data: [DONE]
```

- Response format: OpenAI chunk shape plus `model` and `provider`. Ends with a literal `data: [DONE]`.
- Session state: none. `X-Device-Uuid` is any UUIDv4 you generate; `chatId` is any UUIDv4.
- Gotchas: `X-Device-Platform` and `X-Device-Uuid` are mandatory (403 and 401 when dropped) and `Origin` must be exactly `https://overchat.ai`. `stream: false` is ignored — it is always SSE. The server rewrites the model (a request for `openai/gpt-4o` was served as `openai/gpt-6-luna` on Azure), and `claude-haiku-4-5` fails with a generic completion error.

## api.deepai.org

```bash
curl -sS -X POST "https://api.deepai.org/hacking_is_a_serious_crime" \
  -F 'chatHistory=[{"role":"user","content":"What is 17 multiplied by 3? Answer with just the number."}]'
```

Real output (`text/plain; charset=UTF-8`):

```
51
```

Also verified: `Name the largest planet in the solar system.` → `The largest planet in our solar system is Jupiter.`

- Response format: plain text, non-streaming. The body starts with two newlines before the answer.
- Session state: none. No cookies, and the `api-key: tryit-…` header the browser generates is optional — omitting it still returns 200.
- Gotchas: this undocumented path is what the chat page's own inline JS calls. The documented `api.deepai.org/api/text-generator` is a different product and returns 401 without a paid key.

## nottrackai.com (also answers on notrack.ai)

```bash
curl -sS -N -X POST "https://nottrackai.com/api/dispatch" \
  -A "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36" \
  -H "Content-Type: application/json" \
  --data '{"user_input":"Reply with exactly: pong","mode":"usual","model":"C","persona":"normal","max_turns":1,"chat_id":null,"attachments":[],"via":"button"}'
```

Real output:

```
data: {"type":"chat_meta","chat_id":"06399bb9-2be5-4075-bd7d-8978c4a3b2da","mode":"usual"}
data: {"type":"user","turn":0,"content":"Reply with exactly: pong","message_id":"221f8029-…"}
data: {"type":"thinking","speaker":"C","turn":1}
data: {"type":"busy","why":"load","text":"High demand right now, so replies are a bit slower. With Plus or Pro there's no waiting.","ab":""}
data: {"type":"delta","speaker":"C","turn":1,"chunk":"pong"}
data: {"type":"message","speaker":"C","turn":1,"content":"pong","message_id":"c4e5fc83-…"}
data: {"type":"done"}
```

- Response format: SSE with typed events — `chat_meta`, `user`, `thinking`, `busy`, `delta` (uses `chunk`, not `text`), `message` (final `content`), `done`. No `[DONE]`.
- Session state: none; `chat_id` comes back in `chat_meta` and continues the thread when sent as `chat_id` on a later call.
- Gotchas: the browser UA is load-bearing. Without it the same POST returns `403` with the body `Automated access is not allowed on this endpoint. Use https://notrack.ai/ instead.` Both domains answer identically.

---

## Partially reachable

### duck.ai

The page-load challenge is solvable outside a browser: `GET /duckchat/v1/status` with `x-vqd-accept: 1` returns base64url of an async JS function in the `x-vqd-hash-1` **response header**; running it in a DOM yields `{"server_hashes":[…],"client_hashes":[<UA>,"2750","2921"],"signals":{},"meta":{"v":"4","challenge_id":…}}`, and standard base64 of that JSON is what the site sends back.

`GET /duckchat/v1/models` with that header returns 200 and the full model list. `POST /duckchat/v1/chat` with the same header returns `HTTP 418 {"action":"error","status":418,"type":"ERR_CHALLENGE","overrideCode":"02f8"}` and the UI falls back to a "select all squares containing a duck" image CAPTCHA. Confirmed identical in headful Chrome under Xvfb and in the site's own UI under a fresh automated profile, so this is a human check, not a reproducible signature.

### chat.z.ai

Guest auth works with no credentials at all:

```bash
TOK=$(curl -s https://chat.z.ai/api/v1/auths/ -A "$UA" | python3 -c "import sys,json;print(json.load(sys.stdin)['token'])")
curl -s https://chat.z.ai/api/models -H "Authorization: Bearer $TOK"
```

Returns a 278-character ES256 JWT (no `exp` claim; valid server-side for at least 20 minutes) and `GET /api/models` answers `glm-5.4`, `glm-5.3-flash`, `glm-5.3`. `POST /api/v1/chats/new` also succeeds. The completion endpoint does not:

```
POST /api/v2/chat/completions  →  data: {"data":{"data":{"done":true,"error":{"captcha_error_type":"missing_param","code":"FRONTEND_CAPTCHA_REQUIRED"}}},"type":"chat:completion"}
```

Sending the front end's own `X-Signature` (HMAC-SHA256 over `path|base64(body)|ts`) changes nothing, and in headless Chrome a guest click on the send button mounts `#chat-captcha-element` without firing a completion at all. This matches the note already in `llm4free/llm/zai.py`: the Aliyun slider is solved inside the browser.

### chat.qwen.ai

`GET /api/models` is public and returns the full catalogue. `POST /api/v2/chat/completions` returns an Aliyun WAF interstitial (`<meta name="aliyun_waf_aa">` plus slide-captcha JS), the v1 path 504s, and `auth.qwen.ai/api/v2/auths/` is 401. There is no anonymous chat flow to document.

### iask.ai

Phoenix LiveView. The no-JS form POST redirects to `/q?…`, but that page renders an empty shell and the answer is only painted over the LiveView socket (`/live/websocket`, Phoenix V2 frames). Already-answered questions are fully server-rendered and fetchable with no cookies:

```bash
curl -sS "https://iask.ai/q/capital-of-France-tp398i8"
```

## Not reachable

- **gptgo.ai** — `POST /get_token.php` needs a Cloudflare Turnstile `cf-token` (site key `0x4AAAAAAAQbNyRmImRGo2wK`); with a dummy value it returns the literal string `error token`. The stream itself is `GET /web.php?array_chat=<id>` as an EventSource with OpenAI-shaped chunks.
- **llmplayground.net** — Open WebUI fork. `/api/models` answers anonymously, `/api/chat/completions` is 401, and `POST /api/auth/guest` returns `403 {"detail":"Guest access is disabled"}`.
- **chatcompare.ai** — `/web/api/ask` returns 401 `missing_or_malformed_api_key`. Auth is OAuth PKCE pairing ending in a `ccmcp_` bearer key. The only anonymous endpoint is their rankings feed at `api.brainpingpong.com/public/top-ais`.
- **unlimitedai.org** — Cloudflare "Just a moment…" on `/`, `/api/chat`, `/v1/chat/completions`.
- **chatbot.app** — Next.js front end over a Strapi CMS with Firebase installations and Google SSO; no anonymous completion endpoint in the bundles.
- **freellmplayground.com** — the composer's `onSubmit` is literally `location.href="https://langfa.st/new?utm_source=freellmplayground"`. `POST /api/chat` returns a byte-identical copy of the landing page.

## What this says about the repo

Of the 26 providers in `llm4free/llm/`, 23 drive a real browser through `CDPSession` and only `askmeai.py`, `chatbotchatapp.py` and `gptme.py` are plain HTTP. That ratio now matches what this exercise found: plain-curl targets are the exception, and they survive by leaning on a cheap proof-of-work (talkai), a browser UA check (andisearch, nottrackai), or nothing at all (overchat, deepai).

The two that fit the existing HTTP provider shape best are `talkai.info` (CSRF + PBKDF2 solver, SSE with named events) and `api.overchat.ai` (static device headers, OpenAI-shaped SSE).
